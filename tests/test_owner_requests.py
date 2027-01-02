"""Mocked owner-request persistence, binding, source adapters and native receipts."""
from concurrent import futures
import contextlib
import hashlib
import html
import io
import json
import os
import pathlib
import tempfile
import types
import unittest
from unittest.mock import patch

import support
import om_admin_store as st
import om_core as c
import om_owner_requests as q

OWNER = 1000000001
NOW = 1792238400
HANDLE = 'term_test-native'
INCARNATION = 'native-incarnation-1'
SENDER = {'handle': HANDLE, 'incarnationId': INCARNATION, 'worktreePath': '/home/j3w1/worktrees/fixture/task',
          'tabId': 'native-tab', 'leafId': 'native-leaf', 'executionHostId': 'local', 'agentIdentity': 'codex'}
WHO = {'kind': 'orca-question', 'peer': 'orca-question', 'handle': HANDLE, 'pane': 'native-tab:native-leaf'}
ATTRIBUTION = {'handle': HANDLE, 'pane': 'native-tab:native-leaf'}
THREAD = {'project': 'fixture', 'task': 'task', 'route': 'standalone', 'terminal': HANDLE,
          'incarnation': INCARNATION, 'host': 'local'}


class Peer:
    def __init__(self):
        self.checked = 0

    def check(self):
        self.checked += 1


class Native:
    def __init__(self):
        self.calls = []
        self.sender = dict(SENDER)
        self.stage = 'turn_started'
        self.current_run = 'run_asker'
        self.lost = False
        self.ledger, self.bodies = {}, {}

    def orca(self, *args, **kw):
        self.calls.append((args, kw))
        if args[:2] == ('terminal', 'show'):
            return {'ok': True, 'result': {'terminal': dict(self.sender, connected=True, orphaned=False)}}
        if args[:2] == ('orchestration', 'request-show'):
            rid = args[-1]
            entry = self.ledger.get(rid, {})
            if entry == {'state': 'pending'} and self.stage == 'turn_started':
                entry = {'state': 'completed', 'message': 'msg_answer'}
            return {'ok': True, 'result': entry}
        if args[:2] == ('orchestration', 'run-current'):
            return {'ok': True, 'result': {'run': {'id': self.current_run, 'coordinator_handle': HANDLE}}}
        if args[:2] == ('terminal', 'create'):
            return {'ok': True, 'result': {'terminal': {'handle': 'term_courier', 'incarnationId': 'courier-1'}}}
        if args[:2] == ('terminal', 'send'):
            rid = args[-1]
            answer = {'send': {'handle': HANDLE, 'accepted': True, 'prompt': {'requestId': rid,
                       'stages': [self.stage], 'observation': self.stage, 'processIncarnation': INCARNATION}}}
            self.ledger[rid] = {'requestId': rid, 'state': 'completed', 'method': 'terminal.send', 'receipt': answer}
            if self.lost:
                raise TimeoutError('synthetic lost native reply')
            return {'ok': True, 'result': answer}
        raise AssertionError(args)


def install_mail_transport(self):
    stack = contextlib.ExitStack()
    self.addCleanup(stack.close)
    def send(native, to, subject, body, *, retry_request=None, sender_handle=None, require_message_receipt=False):
        self.native.calls.append((('orchestration', 'send', '--to', to, '--subject', subject,
                                   '--body', body, '--retry-request', retry_request), {'write': True}))
        if retry_request:
            self.native.bodies[retry_request] = body
            self.native.ledger[retry_request] = {'state': 'completed', 'message': 'msg_answer'}
        if self.native.lost:
            self.native.lost = False
            raise TimeoutError('synthetic lost mail reply')
        saved = native.orca('orchestration', 'request-show', '--request', retry_request or '')
        if not saved.get('ok'):
            return {'state': 'uncertain', 'message': 'answer recorded; mail delivery is unproved'}
        if not saved.get('result'):
            return {'state': 'unknown', 'message': 'mail receipt binding is unproved'}
        if saved['result'].get('missing_mail'):
            return {'state': 'unknown', 'message': 'completed receipt has no mailbox message'}
        if self.native.stage == 'turn_started':
            return {'state': 'verified', 'to': to, 'message': 'msg_answer', 'read': False}
        if retry_request:
            self.native.ledger[retry_request] = {'state': 'pending'}
        return {'state': 'uncertain', 'message': 'answer recorded; mail delivery is unproved'}
    stack.enter_context(patch('om_admin_fam_pod.send_to_run', side_effect=send))



class RequestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.store = st.Store(self.base / 'admin', self.base / 'anchor/instance')
        self.store.init()
        self.now = NOW
        self.requests = q.Requests(self.store, clock=lambda: self.now)
        self.native = Native()
        self.admin = types.SimpleNamespace(store=self.store, wall=lambda: self.now, registered=['fixture'],
                        state=lambda: {'mode': 'normal', 'setup': True}, ready=lambda: True, relay=lambda req: {'ok': True})
        self.service = q.Service(self.admin, native=self.native)
        install_mail_transport(self)


    def legacy_attempt(self, row):
        # An earlier release already attempted terminal.send. Exercise only its read-only upgrade reconciliation.
        rid = row['delivery']['retry_id']
        try:
            self.native.orca('terminal', 'send', '--terminal', HANDLE, '--text', row['answer'] or 'Local',
                             '--retry-request', rid, write=True)
        except TimeoutError:
            pass
        self.requests.update(row['id'], lambda r: r.update(state='unknown', delivery={**r['delivery'],
            'attempted_at': self.now}))


    def create(self, reference='first', **kw):
        return self.requests.create(thread=dict(THREAD), source={'kind': 'orca', 'supplied': ATTRIBUTION,
                                    'observed': SENDER}, reference=reference,
                                    question=kw.pop('question', 'Which fixture?'), options=['Local', 'Staging'], **kw)

    def card(self, row, mid=10):
        self.requests.claim_card(row['id'])
        return self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=mid, owner=OWNER,
                                       destination_verified=True)

    def answer(self, row, *, option=0, mid=10, **kw):
        return self.requests.answer(nonce=row['card']['nonce'], message_id=mid, owner=OWNER, chat=OWNER,
                    source={'kind': 'telegram', 'update_id': mid + 100, 'message_id': mid, 'date': NOW}, option=option, **kw)

    def test_director_card_projects_open_requests_verified_words_and_current_approval(self):
        import om_decisions as decisions

        director = {'role': 'director', 'project': 'os'}
        ask = self.create('director-open', _role_seat_stamp=lambda _: director)
        open_card = self.create('other-open', expires_at=NOW + 3600)
        self.create('expires', expires_at=NOW + 30)
        answered = self.card(self.create('answered'))
        self.answer(answered)
        answered = self.requests.get(answered['id'])
        self.assertTrue(q.verified_answer_evidence(answered))
        candidate = 'a' * 40
        decision = {
            'type': 'confirm', 'capability': decisions.SHIP_CAPABILITY,
            'args': {'sha': candidate}, 'effect': decisions.confirm_row(decisions.SHIP_CAPABILITY, {'sha': candidate})[1],
            'reason': 'Ship release after verification.',
            'proposer': {**director, 'run': 'run_dir', 'terminal': HANDLE,
                         'worktree': '/home/j3w1/dev/os'},
            'binding': {'repo': decisions.SHIP_REPO, 'candidate': candidate, 'base': 'b' * 40},
        }
        ship = self.card(self.requests.create(
            thread=THREAD, source={'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER},
            reference='ship-card', question=decisions.render(decision), options=decisions.SHIP_OPTIONS,
            expires_in_s=decisions.SHIP_TAP_SECONDS, epoch=1, decision=decision), mid=11)
        self.answer(ship, mid=11)
        self.now += 90
        words = {'kind': 'message', 'forwarded': False, 'via_bot': False, 'date': NOW + 60}
        ingress = [
            dict(words, update_id=182, owner_words='Keep  these exact words.'),
            dict(words, update_id=110, owner_words='Duplicate text'),
            dict(words, update_id=183, forwarded=True, owner_words='Forwarded words'),
            dict(words, update_id=184, date=NOW - 8 * 86400, owner_words='Old words'),
        ]
        rows = self.requests.rows()
        result = q.director_card_sources(rows, ingress, state={'epoch': 1, 'mode': 'normal'}, now=self.now)
        self.assertEqual({item.split(' · ')[0] for item in result['open_cards']['items']},
                         {ask['id'], open_card['id']})
        self.assertTrue(all(' · 1m · ' in item for item in result['open_cards']['items']))
        self.assertEqual([item.split(' · ')[0] for item in result['open_asks']['items']], [ask['id']])
        self.assertEqual([item.rsplit(' · ', 1)[1] for item in result['recent_words']['items']],
                         ['Keep  these exact words.', 'Ship it', 'Local'])
        self.assertEqual(result['authorizations']['items'], [f"{ship['id']} · ship-card · Ship it"])
        partial = q.director_card_sources(rows, None, state={'epoch': 2, 'mode': 'normal'}, now=self.now)
        self.assertTrue(partial['recent_words']['partial'])
        self.assertEqual(partial['recent_words']['count'], 2)
        self.assertEqual(partial['authorizations']['count'], 0)

    def test_director_card_socket_requires_current_director_and_keeps_other_sources_on_read_failure(self):
        request = {'v': 1, 'op': 'owner.director_card', 'sender': ATTRIBUTION}
        with patch('om_admin_callers._role_sender') as role, patch.object(
                self.service.requests, 'rows', side_effect=OSError), patch.object(
                self.service, '_read_ingress', return_value=[]):
            with self.assertRaises(q.Refused):
                self.service.internal(request, WHO, None)
            with self.assertRaises(q.Refused):
                self.service.internal(request, {'kind': 'owner-question-view'}, Peer())
            role.return_value = {'role': 'lead'}
            with self.assertRaises(q.Refused):
                self.service.internal(request, WHO, Peer())
            role.return_value = {'role': 'director'}
            peer = Peer()
            result = self.service.internal(request, WHO, peer)
        self.assertTrue(result['ok'])
        self.assertIsNone(result['open_cards'])
        self.assertIsNone(result['open_asks'])
        self.assertEqual(result['recent_words'], {'items': [], 'count': 0, 'partial': True})
        self.assertEqual(peer.checked, 1)

    def test_director_card_keeps_exact_verified_multiline_words(self):
        words = 'First line from j3w1.\n  Indented  second line.'
        result = q.director_card_sources([], [
            {'kind': 'message', 'forwarded': False, 'via_bot': False, 'date': NOW,
             'update_id': 213, 'owner_words': words},
        ], state={'epoch': 1, 'mode': 'normal'}, now=NOW)
        self.assertTrue(result['recent_words']['items'][0].endswith(words))

    def threaded_reply(self, *, provenance=True, action='q', tap_provenance=True, **kwargs):
        import om_telegram_relay as relay

        self.admin.state = self.store.state
        self.admin.policy = {'owner': 'fixture'}
        self.store.update_state(lambda row: row.update(setup={'release': 'fixture'}))
        self.reply_settings = self.base / 'hermes.json'
        st.write_atomic(self.reply_settings, st.canonical({'telegram_user_id': str(OWNER)}))
        self.reply_identity = self.base / 'identity.json'
        bot_id = 123456789
        st.write_atomic(self.reply_identity, st.canonical({'id': bot_id, 'username': 'test_bot'}))
        for override in (patch('om_hermes_paths.SETTINGS', self.reply_settings), patch.object(relay, 'STATE', self.base)):
            override.start()
            self.addCleanup(override.stop)
        parent = self.card(self.create(epoch=1, **kwargs))
        nonce = parent['card']['nonce']
        self.bot = hashlib.sha256(str(bot_id).encode()).hexdigest()
        bot = self.bot if provenance else None
        self.requests.card_followup(nonce=nonce, message_id=10, owner=OWNER, action=action,
                                    bot_sha256=bot if tap_provenance else None,
                                    source={'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW})
        parent = self.requests.card_followup(nonce=nonce, message_id=10, owner=OWNER, answer='What passed?', bot_sha256=bot,
                                            source={'kind': 'telegram', 'update_id': 111, 'message_id': 11, 'date': NOW})
        child = self.requests.followup_delivery(parent)
        req = {'v': 1, 'op': 'owner.reply', 'id': child['id'], 'text': 'Both checks passed.', 'sender': ATTRIBUTION}
        return parent, child, req

    def relay_reply(self, op, peer=None, **fields):
        return self.service.internal({'v': 1, 'op': 'owner.reply.' + op, **fields}, {'kind': 'relay'}, peer or Peer())

    def select_reply(self):
        return self.relay_reply('pending', owner=OWNER, bot_sha256=self.bot, after=None)['queued']

    def fence(self, claim):
        return {'kind': 'owner-reply', 'state': 'fenced', 'claim': claim}

    def test_change_reply_requires_a_verified_tap_and_does_not_backfill_on_replay(self):
        parent, child, req = self.threaded_reply(action='c', tap_provenance=False)
        self.assertEqual(parent['state'], 'closed')
        mode = parent['card']['followup']
        fields = {'nonce': parent['card']['nonce'], 'message_id': 10, 'owner': OWNER, 'bot_sha256': self.bot}
        self.requests.card_followup(**fields, action='c', source=mode['tap'])
        self.requests.card_followup(**fields, answer=mode['answer'], source=mode['answer_source'])
        self.assertNotIn('tap_bot_sha256', self.requests.get(parent['id'])['card']['followup'])
        self.assertNotIn('reply_origin', self.requests.get(child['id']))
        with self.assertRaisesRegex(q.Unavailable, 'original Telegram owner and bot'):
            self.service.internal(req, WHO, Peer())
        self.assertEqual(self.select_reply(), [])

    def test_change_reply_rechecks_exact_closed_card_at_enqueue_and_start(self):
        parent, child, req = self.threaded_reply(action='c', expires_in_s=300)
        self.assertEqual(parent['state'], 'closed')
        self.assertEqual(child['reply_origin']['action'], 'c')
        with self.assertRaises(q.Refused):
            self.service.internal(dict(req, id=parent['id']), WHO, Peer())
        with patch.dict(self.native.sender, incarnationId='other-asker'):
            with self.assertRaisesRegex(q.Refused, 'Only the original Orca asker'):
                self.service.internal(req, WHO, Peer())
        identity = self.reply_identity.read_bytes()
        initial_state = self.store.state()
        cases = (
            ('epoch', lambda: self.store.update_state(lambda r: r.update(epoch=2))),
            ('Stop', lambda: self.store.update_state(lambda r: r.update(mode='stopped'))),
            ('owner', lambda: st.write_atomic(self.reply_settings, st.canonical({'telegram_user_id': str(OWNER + 1)}))),
            ('bot', lambda: st.write_atomic(self.reply_identity, st.canonical({'id': 999}))),
            ('nonce', lambda: self.requests.update(parent['id'], lambda r: r['card'].update(nonce='A' * 22))),
            ('card id', lambda: self.requests.update(parent['id'], lambda r: r['card'].update(message_id=9))),
            ('card owner', lambda: self.requests.update(parent['id'], lambda r: r['card'].update(owner=OWNER + 1))),
            ('parent open', lambda: self.requests.update(parent['id'], lambda r: r.update(state='open'))),
            ('native retirement', lambda: self.requests.retire(parent['id'], 'closed')),
            ('parent retired', lambda: self.requests.update(parent['id'], lambda r: r.update(owner_retirement={'at': NOW}))),
            ('child retired', lambda: self.requests.retire(child['id'], 'closed')),
            ('parent action', lambda: self.requests.update(parent['id'], lambda r: r['card']['followup'].update(action='q'))),
            ('child action', lambda: self.requests.update(child['id'], lambda r: r.update(followup_action='q'))),
            ('original change text', lambda: self.requests.update(parent['id'], lambda r: r['card']['followup'].update(answer='Different request'))),
            ('owner change source', lambda: self.requests.update(child['id'], lambda r: r['answer_source'].update(date=NOW + 1))),
            ('original tap', lambda: self.requests.update(parent['id'], lambda r: r['card']['followup']['tap'].update(update_id=109))),
            ('expiry', lambda: setattr(self, 'now', parent['expires_at'])),
            ('owner edit', lambda: self.requests.change_edited(nonce=parent['card']['nonce'], message_id=10, owner=OWNER,
                source={'kind': 'telegram', 'update_id': 112, 'message_id': 11, 'date': NOW + 1})),
        )

        def reject_changes(call):
            for name, change in cases:
                with self.subTest(stage=call.__name__, change=name):
                    change()
                    with self.assertRaises(q.Refused):
                        call()
                    self.now = NOW
                    self.store.update_state(lambda r: r.update(initial_state))
                    st.write_atomic(self.reply_identity, identity)
                    st.write_atomic(self.reply_settings, st.canonical({'telegram_user_id': str(OWNER)}))
                    self.requests._save(parent)
                    self.requests._save(child)

        def enqueue():
            return self.service.internal(req, WHO, Peer())

        reject_changes(enqueue)
        self.assertEqual(enqueue()['state'], 'queued')
        child = self.requests.get(child['id'])
        [entry] = self.select_reply()
        claim = entry['claim']
        self.assertEqual(entry, {'claim': claim, 'text': req['text'], 'action': 'c'})
        self.assertNotIn('action', claim)
        start = {'fence': self.fence(claim), 'bot_sha256': self.bot}
        with self.assertRaises(q.Refused):
            self.relay_reply('begin', **start)

        def begin():
            return self.relay_reply('begin', **start, action='c')

        reject_changes(begin)
        with patch.object(Peer, 'check', side_effect=q.Refused('kernel peer changed')):
            with self.assertRaisesRegex(q.Refused, 'kernel peer changed'):
                begin()
        self.assertEqual(begin(), {'ok': True, 'started': claim})
        with self.assertRaises(q.Refused):
            begin()

    def test_question_claim_never_starts_as_a_change_reply(self):
        parent, child, req = self.threaded_reply()
        self.service.internal(req, WHO, Peer())
        child = self.requests.get(child['id'])
        [entry] = self.select_reply()
        start = {'fence': self.fence(entry['claim']), 'bot_sha256': self.bot}
        with self.assertRaises(q.Refused):
            self.relay_reply('begin', **start, action='c')

        def substitute_parent(row):
            row['state'] = 'closed'
            mode = row['card']['followup']
            mode['action'] = mode['reply_origin']['action'] = 'c'

        def substitute_child(row):
            row['followup_action'] = row['reply_origin']['action'] = 'c'

        # Retyping both root origins and the wire still leaves the q parent digest.
        self.requests.update(parent['id'], substitute_parent)
        self.requests.update(child['id'], substitute_child)
        self.assertEqual(self.select_reply(), [])
        with self.assertRaises(q.Refused):
            self.relay_reply('begin', **start, action='c')
        self.requests._save(parent)
        self.requests._save(child)
        self.assertEqual(self.relay_reply('begin', **start), {'ok': True, 'started': entry['claim']})

    def test_threaded_reply_start_rechecks_pinned_relay_under_store_lock(self):
        _, child, req = self.threaded_reply()
        with patch.object(self.admin, 'relay', side_effect=PermissionError) as relay:
            self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'queued')
        relay.assert_not_called()
        [entry] = self.select_reply()
        peer, lock = Peer(), self.store.lock
        held = False

        @contextlib.contextmanager
        def guarded():
            nonlocal held
            with lock():
                held = True
                try:
                    yield
                finally:
                    held = False

        def pin():
            self.assertTrue(held)
            raise q.Refused('kernel peer changed')

        with patch.object(peer, 'check', side_effect=pin), patch.object(self.store, 'lock', side_effect=guarded):
            with self.assertRaisesRegex(q.Refused, 'kernel peer changed'):
                self.relay_reply('begin', peer=peer, fence=self.fence(entry['claim']), bot_sha256=self.bot)
        self.assertEqual(self.requests.get(child['id'])['telegram_reply']['state'], 'queued')

    def test_threaded_reply_start_rechecks_control_parent_and_child_after_selection(self):
        parent, child, req = self.threaded_reply()
        self.service.internal(req, WHO, Peer())
        [entry] = self.select_reply()
        fence = self.fence(entry['claim'])
        saved_parent, saved_child = self.requests.get(parent['id']), self.requests.get(child['id'])
        initial_state = self.store.state()
        cases = (
            ('epoch', lambda: self.store.update_state(lambda r: r.update(epoch=2))),
            ('Stop', lambda: self.store.update_state(lambda r: r.update(mode='stopped'))),
            ('configured owner', lambda: st.write_atomic(self.reply_settings,
                                                        st.canonical({'telegram_user_id': str(OWNER + 1)}))),
            ('card owner', lambda: self.requests.update(parent['id'], lambda r: r['card'].update(owner=OWNER + 1))),
            ('retired parent', lambda: self.requests.retire(parent['id'], 'closed')),
            ('retired child', lambda: self.requests.retire(child['id'], 'closed')),
            ('changed source', lambda: self.requests.update(child['id'], lambda r: r['answer_source'].update(date=NOW + 1))),
            ('changed parent', lambda: self.requests.update(parent['id'], lambda r: r['card']['followup'].update(answer='Another question?'))),
        )
        for name, change in cases:
            with self.subTest(name=name):
                change()
                with self.assertRaises(q.Refused):
                    self.relay_reply('begin', fence=fence, bot_sha256=self.bot)
                self.assertEqual(self.requests.get(child['id'])['telegram_reply']['state'], 'queued')
                self.store.update_state(lambda r: r.update(initial_state))
                st.write_atomic(self.reply_settings, st.canonical({'telegram_user_id': str(OWNER)}))
                self.requests._save(saved_parent)
                self.requests._save(saved_child)
        with self.assertRaises(q.Refused):
            self.relay_reply('begin', fence=fence, bot_sha256='b' * 64)
        self.assertEqual(self.relay_reply('begin', fence=fence, bot_sha256=self.bot),
                         {'ok': True, 'started': entry['claim']})
        with self.assertRaises(q.Refused):
            self.relay_reply('begin', fence=fence, bot_sha256=self.bot)

    def test_threaded_reply_start_refuses_conflicting_or_unproved_control_files(self):
        _, child, req = self.threaded_reply()
        self.service.internal(req, WHO, Peer())
        [entry] = self.select_reply()
        fence = self.fence(entry['claim'])
        before = self.requests._path(child['id']).read_bytes()
        state = self.store.state_path
        owner = str(OWNER).encode()
        bot = str(st.read_json(self.reply_identity)['id']).encode()
        cases = (
            (state, b'"mode":"normal"', b'"mode":"stopped","mode":"normal"'),
            (state, b'"epoch":1', b'"epoch":2,"epoch":1'),
            (state, b'"epoch":1', b'"epoch":true'),
            (state, b'"epoch":1', b'"epoch":1.0'),
            (self.reply_settings, b'"' + owner + b'"', b'"99999","telegram_user_id":"' + owner + b'"'),
            (self.reply_settings, b'"' + owner + b'"', owner),
            (self.reply_identity, bot, b'99999,"id":' + bot),
            (self.reply_identity, bot, b'99999'),
            (self.reply_identity, bot, b'"' + bot + b'"'),
        )
        for path, original, conflicting in cases:
            with self.subTest(path=path.name, conflicting=conflicting):
                raw = path.read_bytes()
                bad = raw.replace(original, conflicting, 1)
                self.assertNotEqual(bad, raw)
                st.write_atomic(path, bad)
                try:
                    with self.assertRaises(q.Unavailable):
                        self.relay_reply('begin', fence=fence, bot_sha256=self.bot)
                    self.assertEqual(self.requests._path(child['id']).read_bytes(), before)
                    self.assertEqual(path.read_bytes(), bad)
                finally:
                    st.write_atomic(path, raw)
        self.assertEqual(self.relay_reply('begin', fence=fence, bot_sha256=self.bot),
                         {'ok': True, 'started': entry['claim']})

    def test_threaded_reply_pending_caps_directory_names_outside_store_lock(self):
        _, child, req = self.threaded_reply()
        self.service.internal(req, WHO, Peer())
        held, enumerated = False, []
        later = 'oq-' + 'f' * 24
        names = [later + '.json', child['id'] + '.json', 'unmatched', 'another unmatched', 'unreachable']
        real_lock, read_child = self.store.lock, self.service._reply_child

        @contextlib.contextmanager
        def guarded_lock():
            nonlocal held
            with real_lock():
                held = True
                try:
                    yield
                finally:
                    held = False

        @contextlib.contextmanager
        def scandir(path):
            self.assertEqual(path, self.requests.root)
            self.assertFalse(held)

            def entries():
                for name in names:
                    self.assertFalse(held)
                    enumerated.append(name)
                    yield types.SimpleNamespace(name=name)

            yield entries()

        def guarded_read(ident):
            self.assertTrue(held)
            return read_child(ident)

        with patch.object(self.store, 'lock', side_effect=guarded_lock), patch.object(q.os, 'scandir', scandir), \
                patch.object(q, 'REPLY_PICKUP_SCAN_LIMIT', 3), patch.object(q, 'REPLY_PICKUP_READ_LIMIT', 1), \
                patch.object(self.service, '_reply_child', side_effect=guarded_read) as read:
            with self.assertRaisesRegex(q.Unavailable, 'scan limit'):
                self.select_reply()
            self.assertEqual(enumerated, names[:4])
            read.assert_not_called()
            del names[3:]
            page = self.relay_reply('pending', owner=OWNER, bot_sha256=self.bot, after=None)
            self.assertEqual(page['next'], child['id'])
            self.assertEqual([entry['claim']['request_id'] for entry in page['queued']], [child['id']])
            end = self.relay_reply('pending', owner=OWNER, bot_sha256=self.bot, after=page['next'])
            self.assertEqual(end, {'ok': True, 'queued': [], 'next': None})
            self.assertEqual([call.args[0] for call in read.call_args_list], [child['id'], later])

    def test_threaded_reply_refuses_original_alias_other_sender_and_invalid_text(self):
        parent, child, req = self.threaded_reply()
        with patch.object(self.admin, 'relay') as relay:
            for invalid in (dict(req, id=parent['id']), dict(req, text='😀' * 2050),
                            dict(req, text='password: ' + 'fixture123!')):
                with self.assertRaises(q.Refused):
                    self.service.internal(invalid, WHO, Peer())
            self.native.sender['incarnationId'] = 'different-incarnation'
            with self.assertRaisesRegex(q.Refused, 'Only the original Orca asker'):
                self.service.internal(req, WHO, Peer())
        relay.assert_not_called()
        self.assertNotIn('telegram_reply', self.requests.get(child['id']))

    def test_owner_html_renders_only_balanced_top_level_tags_and_keeps_literals(self):
        for raw, wire, visible in (
            ('<b>Bold</b> and <i>italic</i>\n- <code>x < y & z ></code>',
             '<b>Bold</b> and <i>italic</i>\n- <code>x &lt; y &amp; z &gt;</code>', 'Bold and italic\n- x < y & z >'),
            ('<b>Bold <i>literal</i></b> and <i>italic <b>literal</b></i>',
             '<b>Bold &lt;i&gt;literal&lt;/i&gt;</b> and <i>italic &lt;b&gt;literal&lt;/b&gt;</i>',
             'Bold <i>literal</i> and italic <b>literal</b>'),
            ('<code><b>literal</b></code>\n<i>Words <code>x</code></i>',
             '<code>&lt;b&gt;literal&lt;/b&gt;</code>\n<i>Words &lt;code&gt;x&lt;/code&gt;</i>',
             '<b>literal</b>\nWords <code>x</code>'),
            ('<b><i>crossed</b></i> <b>unclosed <B>upper</B> &amp;',
             '&lt;b&gt;&lt;i&gt;crossed&lt;/b&gt;&lt;/i&gt; &lt;b&gt;unclosed &lt;B&gt;upper&lt;/B&gt; &amp;amp;',
             '<b><i>crossed</b></i> <b>unclosed <B>upper</B> &amp;'),
            ('<a href="<b>target</b>">label</a> <!-- <i>comment</i> --> <b id="a">b</b>',
             '&lt;a href="&lt;b&gt;target&lt;/b&gt;"&gt;label&lt;/a&gt; '
             '&lt;!-- &lt;i&gt;comment&lt;/i&gt; --&gt; &lt;b id="a"&gt;b&lt;/b&gt;',
             '<a href="<b>target</b>">label</a> <!-- <i>comment</i> --> <b id="a">b</b>'),
            ('<b>outer <b class="x">inner</b> tail</b>',
             '<b>outer &lt;b class="x"&gt;inner&lt;/b&gt; tail</b>', 'outer <b class="x">inner</b> tail'),
            ('<b>Outer <b class=x</b> and tail.</b>',
             '<b>Outer &lt;b class=x&lt;/b&gt; and tail.</b>', 'Outer <b class=x</b> and tail.'),
            ('<b>Outer <b</b> and tail.</b>',
             '<b>Outer &lt;b&lt;/b&gt; and tail.</b>', 'Outer <b</b> and tail.'),
            ('</code>Orphaned &lt;b&gt; <code>x</code>',
             '&lt;/code&gt;Orphaned &amp;lt;b&amp;gt; <code>x</code>', '</code>Orphaned &lt;b&gt; x'),
            (r'<b>Legacy</b> A \& B and \<tag\>',
             '<b>Legacy</b> A \\&amp; B and \\&lt;tag\\&gt;',
             r'Legacy A \& B and \<tag\>'),
            ('<b>outer <B>inner</b> tail</b>',
             '<b>outer &lt;B&gt;inner&lt;/b&gt; tail</b>', 'outer <B>inner</b> tail'),
            ('<b>outer <b>inner</B> tail</b>',
             '<b>outer &lt;b&gt;inner&lt;/B&gt; tail</b>', 'outer <b>inner</B> tail'),
            ('<i>start <i title="</i><b>">inner</i> end</i> <b><i x="</b>">crossed</b></i>',
             '<i>start &lt;i title="&lt;/i&gt;&lt;b&gt;"&gt;inner&lt;/i&gt; end</i> '
             '&lt;b&gt;&lt;i x="&lt;/b&gt;"&gt;crossed&lt;/b&gt;&lt;/i&gt;',
             'start <i title="</i><b>">inner</i> end <b><i x="</b>">crossed</b></i>'),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(q.render_owner_html(raw), (wire, visible))

        for raw, wire, visible in (
            (r'<b>Escapes</b> \<br\> \> \& \\\<tag\> &quot;q&quot; &#39;s&#39;',
             '<b>Escapes</b> &lt;br&gt; &gt; &amp; \\&lt;tag&gt; &amp;quot;q&amp;quot; &amp;#39;s&amp;#39;',
             'Escapes <br> > & \\<tag> &quot;q&quot; &#39;s&#39;'),
            (r'<code>\</code> \& \></code>',
             '<code>&lt;/code&gt; &amp; &gt;</code>', '</code> & >'),
        ):
            with self.subTest(escaped_raw=raw):
                self.assertEqual(q.render_owner_html(raw, literal_escapes=True), (wire, visible))

        # Automatic Markdown conversion keeps legacy backslash semantics in both modes: default callers
        # (tasks ask) keep raw backslashes, and literal_escapes=True (tasks result) escapes backslashes so
        # render_owner_html(..., literal_escapes=True) yields the exact same wire and visible text.
        self.assertEqual(q.markdown_to_owner_html(r'Use **bold** and A \& B'), r'Use <b>bold</b> and A \& B')
        for sample in (
            r'Use **bold** and A \& B',
            'Use **bold** and A & B',
            r'Use `code` and A \< B \> C \& D \\ E',
            r'Use **a \& b** and `c \< d` and **end\** and `tail\` and path\**bold**',
            r'Use **bold** at C:\Users\name\file.txt and trailing \ ',
            r'Use **bold** and \<br\> and trailing \\',
            r'Use **bold** and `echo \<b>hi\</b>`',
        ):
            with self.subTest(md_sample=sample):
                legacy_converted = q.markdown_to_owner_html(sample)
                escaped_converted = q.markdown_to_owner_html(sample, literal_escapes=True)
                self.assertIsNotNone(legacy_converted)
                self.assertIsNotNone(escaped_converted)
                self.assertEqual(
                    q.render_owner_html(escaped_converted, literal_escapes=True),
                    q.render_owner_html(legacy_converted, literal_escapes=False),
                )
        # Single backslashes outside escape contexts add no length overhead; oversize escaped output falls back to None.
        self.assertEqual(
            q.markdown_to_owner_html(r'Use **bold** at C:\Users\name', literal_escapes=True),
            r'Use <b>bold</b> at C:\Users\name',
        )
        self.assertIsNone(q.markdown_to_owner_html(r'Use **bold** and \<b>tag\</b>', literal_escapes=True))
        self.assertIsNone(q.markdown_to_owner_html(r'Use **bold** and A \& B', limit=26, literal_escapes=True))
        self.assertEqual(
            q.markdown_to_owner_html(r'Use **bold** and A \& B', limit=27, literal_escapes=True),
            r'Use <b>bold</b> and A \\& B',
        )

        for literal in ('<B>Outer <i>nested</i></B>', '<b class=x>Outer <i>nested</i></b>',
                        '<b class=x<i>nested</i></b>', '<b>Unclosed <i>nested</i>',
                        '<b>Outer <i>crossed</b><code>still nested</code></i>'):
            with self.subTest(literal=literal):
                self.assertEqual(q.render_owner_html(literal), (html.escape(literal, quote=False), literal))

    def test_post_format_checks_markdown_code_boundaries_custom_tags_and_dash_headings(self):
        import re

        # a9.5: comment containing <code> leaves following markup visible; custom tags with underscores refused.
        for bad, pattern in (
            ('<!-- <code> --> <span>hi</span> </code>', 'Unsupported HTML tag <span>'),
            ('<!-- <code> --> [link](https://example.com) </code>', 'Markdown links'),
            ('<my_tag>hi</my_tag>', 'Unsupported HTML tag <my_tag>'),
            ('<custom_el/>', 'Unsupported HTML tag <custom_el>'),
            (r'\<span>legacy question/reply does not decode escapes</span>', 'Unsupported HTML tag <span>'),
            # a9.6 & a2.4: inline and defined reference Markdown links with multiline and nested bracket labels.
            ('See [issue [987] notes](https://example.com).', 'Markdown links'),
            ('See [line 1\nline 2](https://example.com).', 'Markdown links'),
            ('See [line 1\n[nested]\nline 2](https://example.com).', 'Markdown links'),
            ('See [the docs][1].\n\n[1]: https://example.com', 'Markdown links'),
            ('See [line 1\nline 2][ref].\n\n[ref]: /files/spec.md', 'Markdown links'),
            ('See [outer [inner]][ref].\n\n[ref]: /files/spec.md', 'Markdown links'),
            ('See [the docs][].\n\n[the docs]: /files/spec.md', 'Markdown links'),
            ('See [the docs].\n\n[the docs]: /files/spec.md', 'Markdown links'),
            ('请看 [说明\n[详情]][参考]。\n\n[参考]: /files/spec.md', 'Markdown links'),
            ('[1]: https://example.com/docs', 'Markdown links'),
            # a9.7: Markdown bold touching CJK text in explicit HTML.
            ('请确认**这个**吗', 'Markdown'),
            ('请确认__这个__吗', 'Markdown'),
            ('中文**bold**中文', 'Markdown'),
            # Markdown heading in explicit HTML.
            ('## Details\nBody line.', 'Markdown headings'),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(q.Refused, re.escape(pattern)):
                wire, visible = q.render_owner_html(bad)
                q.check_post_format(bad, visible, wire=wire)

        # Result-path explicit escapes refuse even-backslash unescaped tags and accept odd-backslash escapes.
        with self.assertRaisesRegex(q.Refused, re.escape('Unsupported HTML tag <span>')):
            raw = r'\\<span>unescaped after double backslash</span>'
            wire, visible = q.render_owner_html(raw, literal_escapes=True)
            q.check_post_format(raw, visible, wire=wire, literal_escapes=True)
        escaped_ok = r'<b>Escapes</b> Use \<br\> \& \<my_tag\> \> 0 for #987 (Telegram formatting).'
        wire, visible = q.render_owner_html(escaped_ok, literal_escapes=True)
        q.check_post_format(escaped_ok, visible, wire=wire, literal_escapes=True)

        # a2.4: literal bracketed text (including adjacent brackets and non-ASCII) and quoted code keep working.
        for ok in (
            '<code><span>ok</span> [a [b]](https://example.com) **bold** ## head</code>',
            'Use `[link](https://example.com)` and `[ref][1]` and `<my_tag>` literally.',
            '```\n<span>ok</span>\n[ref]: https://example.com\n```',
            '[pending] Waiting for review. [1] First item.\n[Note]: check logs tomorrow.',
            'Check [label] (parenthetical) and matrix[0][1].',
            'Status [note][pending] and [说明][待确认] without definitions.',
            'Unreferenced [line 1\nline 2][pending] and [the docs][] stay literal.',
            'Ordinary prose: Plan so far is looking solid.',
        ):
            with self.subTest(ok=ok):
                wire, visible = q.render_owner_html(ok)
                q.check_post_format(ok, visible, wire=wire)

        # a2.3: Plan so far title + well-formed bold TL;DR validation (explicit kind and untagged headings).
        for bad_plan, kind, pattern in (
            ('📋 <b>Update · Telegram</b>\n\n<b>🧾 TL;DR</b>\n• Wrong heading.', 'plan_so_far', 'bold Plan so far heading'),
            ('📋 Plan so far · Telegram · v2\n\n<b>🧾 TL;DR</b>\n• Unbolded title.', 'plan_so_far', 'bold Plan so far heading'),
            ('📋 <b>Plan so far · Telegram · v2</b>\n\n<b>TL;DR: unclosed\n• Bullet</b>', 'plan_so_far', 'bold TL;DR'),
            ('📋 <b>Plan so far · Telegram · v2</b>\n\n<b>TL;DR</b> <b>unclosed\n• Bullet</b>', 'plan_so_far', 'bold TL;DR'),
            ('📋 <b>Plan so far</b>\n\n• Missing TL;DR without middle dot.', None, 'bold TL;DR'),
            ('<b>Plan so far — Telegram</b>\n\n• Missing TL;DR with dash.', None, 'bold TL;DR'),
        ):
            with self.subTest(bad_plan=bad_plan), self.assertRaisesRegex(q.Refused, re.escape(pattern)):
                wire, visible = q.render_owner_html(bad_plan, literal_escapes=True)
                q.check_post_format(bad_plan, visible, wire=wire, kind=kind, literal_escapes=True)

        for ok_plan, kind in (
            ('📋 <b>Plan so far · Telegram · v2</b>\n\n<b>🧾 TL;DR</b>\n• Guide title.', 'plan_so_far'),
            ('📋 <b>Plan so far · Telegram · v2</b>\n\n<b>TL;DR:</b> Short summary.\n• Details.', 'plan_so_far'),
            ('📋 <b>Plan so far</b>\n\n🧾 <b>TL;DR</b>\n• Untagged without middle dot.', None),
            ('<b>Plan so far — Telegram</b>\n\n<b>TL;DR</b> — Short summary.', None),
            ('📋 <b>Plan so far v2</b>\n\n<b>TL;DR</b>\n• Version heading.', 'plan_so_far'),
        ):
            with self.subTest(ok_plan=ok_plan):
                wire, visible = q.render_owner_html(ok_plan, literal_escapes=True)
                q.check_post_format(ok_plan, visible, wire=wire, kind=kind, literal_escapes=True)

        # a9.8: standalone bold heading with dash qualifier checks width; ordinary inline emphasis keeps working.
        for wide_heading in (
            '<b>Long standalone heading title</b> — extra dash qualifier here',
            '🟡 <b>Long standalone heading title</b> – extra en-dash qualifier',
            'ℹ️ <b>Long standalone heading title</b> - extra hyphen qualifier',
        ):
            with self.subTest(wide_heading=wide_heading), self.assertRaisesRegex(q.Refused, '268'):
                wire, visible = q.render_owner_html(wide_heading)
                q.check_post_format(wide_heading, visible, wire=wire, kind='question')

        for inline_emphasis in (
            'Should we deploy <b>now</b> or wait until tomorrow morning for the next release window?',
            'Can <b>Hermes</b> — or the Director — handle this longer question safely?',
            '<b>Deploy</b> to staging first or go straight to production after the build finishes?',
        ):
            with self.subTest(inline_emphasis=inline_emphasis):
                wire, visible = q.render_owner_html(inline_emphasis)
                q.check_post_format(inline_emphasis, visible, wire=wire, kind='question')

    def test_expandable_blockquote_rules_and_out_of_scope_callers(self):
        import re

        ok_samples = (
            (
                '<b>Title</b>\n<blockquote expandable><b>Still open</b>\n• <i>Item</i> <code>x < y</code></blockquote>',
                '<b>Title</b>\n<blockquote expandable><b>Still open</b>\n• <i>Item</i> <code>x &lt; y</code></blockquote>',
                'Title\nStill open\n• Item x < y',
                False,
            ),
            (
                '<b>Title</b>\n<blockquote expandable>Use <code><span>ok</span></code> and '
                '<code><blockquote expandable></code></blockquote>',
                '<b>Title</b>\n<blockquote expandable>Use <code>&lt;span&gt;ok&lt;/span&gt;</code> and '
                '<code>&lt;blockquote expandable&gt;</code></blockquote>',
                'Title\nUse <span>ok</span> and <blockquote expandable>',
                True,
            ),
            (
                r'<b>Title</b>' + '\n' + r'Literal \<blockquote expandable\> and \<br\>',
                '<b>Title</b>\nLiteral &lt;blockquote expandable&gt; and &lt;br&gt;',
                'Title\nLiteral <blockquote expandable> and <br>',
                True,
            ),
            (
                'Use <code><blockquote expandable></code> in notices.',
                'Use <code>&lt;blockquote expandable&gt;</code> in notices.',
                'Use <blockquote expandable> in notices.',
                True,
            ),
        )
        for raw, expected_wire, expected_visible, esc in ok_samples:
            with self.subTest(ok=raw):
                wire, visible = q.render_owner_html(raw, literal_escapes=esc, allow_blockquote=True)
                self.assertEqual(wire, expected_wire)
                self.assertEqual(visible, expected_visible)
                q.check_post_format(raw, visible, wire=wire, literal_escapes=esc, allow_blockquote=True)

        bad_samples = (
            # Duplicate quotes
            ('<b>Title</b>\n<blockquote expandable>One</blockquote>\n<blockquote expandable>Two</blockquote>',
             'at most one <blockquote expandable>'),
            # Nested blockquote
            ('<b>Title</b>\n<blockquote expandable>One<blockquote expandable>Two</blockquote></blockquote>',
             'at most one <blockquote expandable>'),
            # First-line quotes
            ('<blockquote expandable>Details</blockquote>', 'cannot appear on line 1'),
            ('\n<blockquote expandable>Details</blockquote>', 'cannot appear on line 1'),
            ('<b>Title</b> <blockquote expandable>Details</blockquote>', 'cannot appear on line 1'),
            ('<b></b>\n<blockquote expandable>Details</blockquote>', 'cannot appear on line 1'),
            # Non-exact blockquote forms
            ('<b>Title</b>\n<blockquote>Plain quote</blockquote>', 'Use exact <blockquote expandable>'),
            ('<b>Title</b>\n<blockquote expandable="1">Extra attr</blockquote>', 'Use exact <blockquote expandable>'),
            ('<b>Title</b>\n<BLOCKQUOTE EXPANDABLE>Upper</BLOCKQUOTE>', 'Use exact <blockquote expandable>'),
            # Unclosed / stray / crossed
            ('<b>Title</b>\n<blockquote expandable>Unclosed', 'Close <blockquote expandable>'),
            ('<b>Title</b>\nStray</blockquote>', 'balanced <blockquote expandable>'),
            ('<b>Title</b>\n<blockquote expandable><b>Crossed</blockquote></b>', 'must close before </blockquote>'),
            # Nested inside another tag
            ('<b>Title\n<blockquote expandable>Inside bold</blockquote></b>', 'cannot be nested inside another tag'),
            ('<i>Title\n<blockquote expandable>Inside italic</blockquote></i>', 'cannot be nested inside another tag'),
            # Nested formatting inside blockquote
            ('<b>Title</b>\n<blockquote expandable><b><i>Nested</i></b></blockquote>', 'only flat <b>, <i> and <code>'),
            ('<b>Title</b>\n<blockquote expandable><a href="https://example.com">link</a></blockquote>',
             'Unsupported HTML tag <a>'),
            # Empty blockquote
            ('<b>Title</b>\n<blockquote expandable>   </blockquote>', 'must contain text'),
        )
        for bad, pattern in bad_samples:
            with self.subTest(bad=bad), self.assertRaisesRegex(q.Refused, re.escape(pattern)):
                wire, visible = q.render_owner_html(bad, literal_escapes=True, allow_blockquote=True)
                q.check_post_format(bad, visible, wire=wire, literal_escapes=True, allow_blockquote=True)

        # Default renderer and out-of-scope callers (allow_blockquote=False, such as tasks reply --html)
        # keep rendering <blockquote expandable> literally and rejecting <blockquote> in check_post_format.
        sample = '<b>Title</b>\n<blockquote expandable>Details</blockquote>'
        default_wire, default_visible = q.render_owner_html(sample)
        self.assertIn('&lt;blockquote expandable&gt;', default_wire)
        self.assertIn('<blockquote expandable>', default_visible)
        reply_wire, reply_visible = q.render_owner_html(sample, allow_blockquote=False)
        self.assertEqual((reply_wire, reply_visible), (default_wire, default_visible))
        with self.assertRaisesRegex(q.Refused, re.escape('Unsupported HTML tag <blockquote>')):
            q.check_post_format(sample, reply_visible, wire=reply_wire, allow_blockquote=False)

        # Issue-name check and card execution check still inspect text inside <blockquote expandable>.
        bare_issue = '<b>Title</b>\n<blockquote expandable>See #1018 for details.</blockquote>'
        _, bare_visible = q.render_owner_html(bare_issue, allow_blockquote=True)
        with self.assertRaisesRegex(q.Refused, 'short name in parentheses'):
            q.check_owner_wording(bare_visible)
        exec_card = '<b>Title</b>\n<blockquote expandable>Run <code>git push</code> now.</blockquote>'
        exec_wire, exec_visible = q.render_owner_html(exec_card, allow_blockquote=True)
        with self.assertRaisesRegex(q.Refused, 'Workboard owner step'):
            q._check_new_card_wording(exec_visible, exec_wire, ['Yes', 'No'], None)

    def test_expandable_blockquote_eligibility_persistence_and_legacy_preservation(self):
        import om_telegram_relay as relay

        def bind_html_card(row, mid=10):
            self.requests.claim_card(row['id'], use_html=True)
            return self.requests.bind_card(
                row['id'], nonce=row['card']['nonce'], message_id=mid, owner=OWNER, destination_verified=True,
            )

        source = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER, 'answer_run': 'run-1'}
        literal_q = (
            '<b>Deploy order</b>\nPick dev or edge first for #1018 (Notice look).\n\n'
            '<blockquote expandable><b>Details</b>\n• <i>Old</i> literal quote</blockquote>'
        )
        # A stored record written via the non-validated/old-format path (no _answer_run) must never opt in
        # to expandable blockquotes: no html_blockquote flag, literal rendering everywhere, retries preserved.
        old_row = bind_html_card(self.requests.create(
            thread=dict(THREAD), source=source, reference='legacy-bq-1018', question=literal_q,
            options=['Dev first', 'Edge first'], recommend=0, use_html=True, expires_in_s=3600,
        ), mid=10)
        self.assertNotIn('html_blockquote', old_row)
        self.assertFalse(q.owner_html_allows_blockquote(old_row))
        old_rendered = relay.Relay._owner_text(old_row)
        self.assertIn('&lt;blockquote expandable&gt;<b>Details</b>', old_rendered)
        self.assertNotIn('<blockquote expandable>', old_rendered)
        old_sources = q.director_card_sources([old_row], [], state={'epoch': None}, now=NOW + 60)
        self.assertIn('<blockquote expandable>', old_sources['open_cards']['items'][0])

        # Exact retry of the old record succeeds without conflict and does not reclassify it.
        old_retry_req = {
            'v': 1, 'op': 'owner.ask', 'reference': 'legacy-bq-1018', 'question': literal_q,
            'options': ['Dev first', 'Edge first'], 'recommend': 0, 'html': True, 'expires_in_s': 3600,
            'sender': ATTRIBUTION,
        }
        retried_old = self.service.internal(old_retry_req, WHO, Peer())['request']
        self.assertEqual(retried_old['id'], old_row['id'])
        self.assertNotIn('html_blockquote', self.requests.get(old_row['id']))

        # Appending options to the old record preserves its old format and non-eligibility.
        self.requests.record_other_options_tap(
            nonce=old_row['card']['nonce'], message_id=10, owner=OWNER, epoch=None,
            source={'kind': 'telegram', 'update_id': 210, 'message_id': 10, 'date': NOW},
        )
        appended_old = self.service.internal({
            **{k: v for k, v in old_retry_req.items() if k != 'expires_in_s'},
            'append_options': 210, 'options': ['Wait', 'Cancel'], 'recommend': 0,
        }, WHO, Peer())['request']
        self.assertNotIn('html_blockquote', appended_old)
        self.assertIn('&lt;blockquote expandable&gt;', relay.Relay._owner_text(appended_old))

        # A newly admitted ordinary HTML ask with <blockquote expandable> persists eligibility, renders folded
        # in relay and strips tags in excerpts, and keeps eligibility across retry and append-options.
        new_ask_req = {
            'v': 1, 'op': 'owner.ask', 'reference': 'new-bq-1018', 'question': literal_q,
            'options': ['Dev first', 'Edge first'], 'recommend': 0, 'html': True, 'expires_in_s': 3600,
            'sender': ATTRIBUTION,
        }
        new_row = bind_html_card(self.service.internal(new_ask_req, WHO, Peer())['request'], mid=11)
        self.assertTrue(new_row.get('html_blockquote'))
        self.assertTrue(q.owner_html_allows_blockquote(new_row))
        new_rendered = relay.Relay._owner_text(new_row)
        self.assertIn('<blockquote expandable><b>Details</b>\n• <i>Old</i> literal quote</blockquote>', new_rendered)
        new_sources = q.director_card_sources([new_row], [], state={'epoch': None}, now=NOW + 60)
        self.assertNotIn('<blockquote expandable>', new_sources['open_cards']['items'][0])
        self.assertIn('Details', new_sources['open_cards']['items'][0])

        retried_new = self.service.internal(new_ask_req, WHO, Peer())['request']
        self.assertEqual(retried_new['id'], new_row['id'])
        self.assertTrue(self.requests.get(new_row['id']).get('html_blockquote'))

        self.requests.record_other_options_tap(
            nonce=new_row['card']['nonce'], message_id=11, owner=OWNER, epoch=None,
            source={'kind': 'telegram', 'update_id': 211, 'message_id': 11, 'date': NOW},
        )
        appended_new = self.service.internal({
            **{k: v for k, v in new_ask_req.items() if k != 'expires_in_s'},
            'append_options': 211, 'options': ['Wait', 'Cancel'], 'recommend': 0,
        }, WHO, Peer())['request']
        self.assertTrue(appended_new.get('html_blockquote'))
        self.assertIn('<blockquote expandable><b>Details</b>', relay.Relay._owner_text(appended_new))

        # A newly admitted ordinary HTML ask without <blockquote expandable> does not persist html_blockquote.
        plain_html = self.service.internal({
            **new_ask_req, 'reference': 'plain-html-1018',
            'question': '<b>Deploy order</b>\nPick dev or edge first for #1018 (Notice look).',
        }, WHO, Peer())['request']
        self.assertNotIn('html_blockquote', plain_html)
        self.assertFalse(q.owner_html_allows_blockquote(plain_html))

        # Strict threaded replies never opt in to expandable blockquotes.
        _, _, reply_req = self.threaded_reply()
        with self.assertRaisesRegex(q.Refused, 'Unsupported HTML tag <blockquote>'):
            self.service.internal({**reply_req, 'html': True, 'text': literal_q}, WHO, Peer())
        reply_fields, _ = q.reply_content({
            'html': True, 'text': literal_q, 'input_sha256': q.reply_digest(literal_q),
        })
        self.assertIn('&lt;blockquote expandable&gt;', reply_fields['text'])

    def test_prerelease_html_question_readback_and_queued_reply_claim_preserve_legacy_rendering(self):
        import om_telegram_relay as relay

        # a2.2: pre-release HTML owner question with raw backslash before & renders and reads back unchanged.
        q_text = r'<b>Ship check</b>' + '\n' + r'Keep A \& B and path C:\\temp on release?'
        ask_req = {
            'v': 1, 'op': 'owner.ask', 'reference': 'a2-2-readback',
            'question': q_text, 'html': True,
            'options': ['Proceed now', 'Wait for check'], 'recommend': 0,
            'sender': ATTRIBUTION,
        }
        asked = self.service.internal(ask_req, WHO, Peer())
        row = self.requests.get(asked['request']['id'])
        rendered = relay.Relay._owner_text(row)
        self.assertIn('<b>Ship check</b>\nKeep A \\&amp; B and path C:\\\\temp on release?', rendered)
        # Exact retry readback of the same revision returns the existing request unchanged.
        retried = self.service.internal(ask_req, WHO, Peer())
        self.assertEqual(retried['request']['id'], row['id'])
        self.assertEqual(self.requests.get(row['id'])['question'], q_text)

        # a2.5: queued pre-release HTML threaded reply containing \& preserves its visible digest, pickup and retry.
        _, child, req = self.threaded_reply()
        text_in = r'<b>Done</b>' + '\n' + r'Keep A \& B and x \> 0.'
        req.update(text=text_in, html=True)
        self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'queued')
        [entry] = self.select_reply()
        legacy_visible = 'Done\nKeep A \\& B and x \\> 0.'
        legacy_digest = q.reply_digest(legacy_visible)
        fields, digest = q.reply_content(entry['text'])
        self.assertEqual(fields, {'text': '<b>Done</b>\nKeep A \\&amp; B and x \\&gt; 0.', 'parse_mode': 'HTML'})
        self.assertEqual(digest, legacy_digest)
        self.assertEqual(entry['claim']['text_sha256'], legacy_digest)
        # Explicit pre-release claim fixture with the legacy digest still selects and begins cleanly.
        prerelease_claim = dict(entry['claim'], text_sha256=legacy_digest)
        self.requests.update(child['id'], lambda r: r['telegram_reply'].update(claim=prerelease_claim))
        [selected] = self.select_reply()
        self.assertEqual(selected['claim'], prerelease_claim)
        # Exact retry returns queued without mutating the claim; an edited retry conflicts.
        self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'queued')
        with self.assertRaisesRegex(q.Refused, 'different or unproved'):
            self.service.internal(dict(req, text=text_in + ' extra'), WHO, Peer())
        # Begin succeeds for the valid pre-release claim.
        begin = self.relay_reply('begin', fence=self.fence(prerelease_claim), bot_sha256=self.bot,
                                 input_sha256=q.reply_digest(text_in))
        self.assertTrue(begin['ok'])

    def test_threaded_html_reply_binds_visible_and_input_text_before_start(self):
        _, child, req = self.threaded_reply()
        for invalid in ('<b>\n\t</b><i></i>', 'pass<b>word</b>: fixture123!', '<b>' + '😀' * 2050 + '</b>',
                        'Use <br> here.', 'Use [local](https://example.com) here.'):
            with self.subTest(invalid=invalid[:24]), self.assertRaises(q.Refused):
                self.service.internal(dict(req, html=True, text=invalid), WHO, Peer())
        self.assertEqual(self.select_reply(), [])
        self.assertNotIn('telegram_reply', self.requests.get(child['id']))

        req.update(text='  <b>Both passed.</b>\n- <code>fixture</code> &quot;quoted&quot;\n', html=True)
        self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'queued')
        [entry] = self.select_reply()
        claim = entry['claim']
        raw = q.reply_digest(req['text'])
        self.assertEqual(entry['text'], {'html': True, 'text': req['text'], 'input_sha256': raw})
        self.assertEqual(claim['text_sha256'], q.reply_digest('  Both passed.\n- fixture &quot;quoted&quot;\n'))
        self.assertTrue(q.reply_binding_valid({k: v for k, v in claim.items() if k not in ('text_sha256', 'attempt')}))
        with self.assertRaisesRegex(q.Refused, 'different or unproved'):
            self.service.internal({k: v for k, v in req.items() if k != 'html'}, WHO, Peer())
        changed = req['text'].replace('<b>', '<i>').replace('</b>', '</i>')
        with self.assertRaisesRegex(q.Refused, 'different or unproved'):
            self.service.internal(dict(req, text=changed), WHO, Peer())
        start = {'fence': self.fence(claim), 'bot_sha256': self.bot}
        with self.assertRaisesRegex(q.Refused, 'already consumed or changed'):
            self.relay_reply('begin', **start)
        self.requests.update(child['id'], lambda row: row['telegram_reply_text'].update(text=changed))
        self.assertEqual(self.select_reply(), [])
        with self.assertRaisesRegex(q.Refused, 'Invalid formatted reply binding'):
            self.relay_reply('begin', **start, input_sha256=raw)
        # Even a self-consistent change with the same visible text must match the relay's selection.
        changed_raw = q.reply_digest(changed)
        self.requests.update(child['id'], lambda row: row['telegram_reply_text'].update(input_sha256=changed_raw))
        with self.assertRaisesRegex(q.Refused, 'already consumed or changed'):
            self.relay_reply('begin', **start, input_sha256=raw)
        corrupt = dict(claim, text_sha256=raw)
        self.requests.update(child['id'], lambda row: row['telegram_reply'].update(claim=corrupt))
        self.assertEqual(self.select_reply(), [])
        with self.assertRaisesRegex(q.Refused, 'different or unproved'):
            self.relay_reply('begin', fence=self.fence(corrupt), bot_sha256=self.bot, input_sha256=changed_raw)

    def test_threaded_reply_legacy_held_claim_requires_exact_source_and_escaped_text(self):
        parent, child, req = self.threaded_reply(provenance=False)
        req['text'] = 'Checks <fast> & complete.'
        with self.assertRaisesRegex(q.Unavailable, 'original Telegram owner and bot'):
            self.service.internal(req, WHO, Peer())
        key = q.key_of([parent['id'], child['answer_source'], 'Checks &lt;fast&gt; &amp; complete.'])
        for record in ({'state': 'sending'}, {'state': 'unknown'}, {'state': 'sent', 'message_id': 20}):
            with self.subTest(record=record):
                self.requests.update(parent['id'], lambda r: r['card']['followup'].update(agent_replies={key: record}))
                result = self.service.internal(req, WHO, Peer())
                if 'message_id' in record:
                    self.assertEqual(result, {'ok': True, 'state': 'legacy_unverified', 'request_id': child['id'],
                                              'historical_message_id': record['message_id']})
                else:
                    self.assertEqual(result['state'], 'unknown')
                self.assertEqual(self.service.internal(dict(req, text='Different words.'), WHO, Peer())['state'], 'unknown')
                self.assertEqual(self.select_reply(), [])
                self.assertNotIn('telegram_reply', self.requests.get(child['id']))

        self.requests.retire(parent['id'], 'closed')
        self.requests.update(parent['id'], lambda r: r['card'].update(edited_state='closed', edit_status='edited'))
        self.requests.compact(NOW + 1)
        self.assertEqual(self.service.internal(req, WHO, Peer())['historical_message_id'], 20)
        self.requests.update(parent['id'], lambda r: r['card']['followup']['answer_source'].update(update_id=999))
        with self.assertRaises(q.Unavailable):
            self.service.internal(req, WHO, Peer())

    def test_threaded_reply_can_only_bind_the_bot_that_armed_the_original_card(self):
        parent, _, _ = self.threaded_reply()
        self.requests.update(parent['id'], lambda row: row['card']['followup'].update(final=True))
        fields = {'nonce': parent['card']['nonce'], 'message_id': 10, 'owner': OWNER}
        self.requests.card_followup(**fields, action='q', bot_sha256=self.bot,
            source={'kind': 'telegram', 'update_id': 112, 'message_id': 10, 'date': NOW})
        captured = self.requests.card_followup(**fields, answer='Was it the same bot?', bot_sha256='b' * 64,
            source={'kind': 'telegram', 'update_id': 113, 'message_id': 12, 'date': NOW})
        child = self.requests.followup_delivery(captured)
        self.assertEqual(child['answer'], 'Was it the same bot?')
        self.assertNotIn('reply_origin', child)
        req = {'v': 1, 'op': 'owner.reply', 'id': child['id'], 'text': 'No.', 'sender': ATTRIBUTION}
        with self.assertRaisesRegex(q.Unavailable, 'original Telegram owner and bot'):
            self.service.internal(req, WHO, Peer())

    def test_threaded_reply_refuses_duplicate_parent_child_claim_and_rejection_keys_without_rewriting(self):
        parent, child, req = self.threaded_reply()
        parent_path = self.requests._path(parent['id'])
        child_path = self.requests._path(child['id'])
        for path, original, duplicate in (
                (parent_path, b'"action":"q"', b'"action":"c","action":"q"'),
                (child_path, b'"followup_action":"q"', b'"followup_action":"c","followup_action":"q"')):
            raw = path.read_bytes()
            bad = raw.replace(original, duplicate, 1)
            self.assertNotEqual(raw, bad)
            st.write_atomic(path, bad)
            try:
                self.assertEqual(st.read_json(path)['id'], path.stem)
                with self.assertRaisesRegex(ValueError, 'Duplicate key'):
                    self.service.internal(req, WHO, Peer())
                self.assertEqual(self.select_reply(), [])
                self.assertEqual(path.read_bytes(), bad)
            finally:
                st.write_atomic(path, raw)

        self.service.internal(req, WHO, Peer())
        [entry] = self.select_reply()
        claim = entry['claim']
        raw = child_path.read_bytes()
        bad = raw.replace(b'"attempt":', b'"attempt":"corrupt","attempt":', 1)
        st.write_atomic(child_path, bad)
        with self.assertRaisesRegex(ValueError, 'Duplicate key'):
            self.relay_reply('begin', fence=self.fence(claim), bot_sha256=self.bot)
        self.assertEqual(child_path.read_bytes(), bad)
        st.write_atomic(child_path, raw)
        self.relay_reply('begin', fence=self.fence(claim), bot_sha256=self.bot)
        receipt = dict(self.fence(claim), state='rejected', telegram={
            'error_code': 400, 'description': q.REPLY_MISSING_ANCHOR[0]})
        self.relay_reply('outcome', receipt=receipt)
        self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'rejected')
        raw = child_path.read_bytes()
        bad = raw.replace(b'"error_code":400', b'"error_code":500,"error_code":400', 1)
        st.write_atomic(child_path, bad)
        with self.assertRaisesRegex(ValueError, 'Duplicate key'):
            self.service.internal(req, WHO, Peer())
        self.assertEqual(child_path.read_bytes(), bad)

    def test_strict_owner_reply_json_is_bounded_regular_and_no_follow(self):
        path = self.base / 'sample.json'
        st.write_atomic(path, b'{"nested":{"a":1,"a":2}}')
        self.assertEqual(st.read_json(path), {'nested': {'a': 2}})
        with self.assertRaisesRegex(ValueError, 'Duplicate key'):
            st.read_json(path, strict=True)
        alias = self.base / 'alias.json'
        alias.symlink_to(path)
        with self.assertRaises(OSError):
            st.read_json(alias, strict=True)
        fifo = self.base / 'fifo.json'
        os.mkfifo(fifo)
        with self.assertRaises(st.StoreError):
            st.read_json(fifo, strict=True)
        st.write_atomic(path, b' ' * (4 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(st.StoreError, 'too large'):
            st.read_json(path, strict=True)

    def test_coordinator_exception_readback_requires_exact_owner_approval(self):
        reference, question = q.coordinator_exception_prompt('fixture', 'coordinator-task')
        row = self.card(self.requests.create(
            thread=dict(THREAD, task='lead'), source={'kind': 'orca'}, reference=reference,
            question=question, options=q.COORDINATOR_EXCEPTION_OPTIONS))
        req = {'v': 1, 'op': 'owner.coordinator_exception', 'id': row['id'], 'project': 'fixture',
               'task': 'coordinator-task'}
        peer = Peer()

        def check(approved, **changes):
            self.assertEqual(self.service.internal(dict(req, **changes), WHO, peer),
                             {'ok': True, 'approved': approved})

        check(False)
        check(False, id='oq-unknown')
        check(False, id='oq-' + 'b' * 24)
        self.answer(row)
        check(True)
        self.requests.settle(row['id'], 'delivered', receipt={'stage': 'mailbox_delivered'})
        check(True)
        check(False, task='other-task')
        with patch.object(self.admin, 'registered', ['fixture', 'other-project']):
            check(False, project='other-project')
        self.requests.update(row['id'], lambda r: r.update(question='Approve another request?'))
        check(False)
        for state, answer in (('answered', 'Decline'), ('expired', 'Approve'), ('superseded', 'Approve')):
            self.requests.update(row['id'], lambda r: r.update(state=state, answer=answer, question=question))
            check(False)

    def test_restart_and_log_retention_do_not_drop_open_obligations(self):
        row = self.card(self.create())
        self.store.prune(observe_days=0, other_days=0)
        restarted = q.Requests(self.store, clock=lambda: self.now + 90 * 86400)
        self.assertEqual(restarted.get(row['id'])['state'], 'open')
        self.assertEqual(len(q.needs_you(restarted.rows())), 1)
        self.assertEqual(self.requests.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.requests.root / (row['id'] + '.json')).stat().st_mode & 0o777, 0o600)

    def test_only_unattempted_om_notices_of_settled_operations_are_superseded(self):
        op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
        def notice(reference, **kw):
            return self.requests.create(thread={'project': 'fixture', 'task': 'Fixture', 'route': 'admin', 'op': op['id']},
                source={'kind': 'ce', 'op': op['id']}, reference=reference, question='Fixture notice', **kw)
        fresh = notice('notice:starting', kind='notice')
        attempted = notice('notice:running', kind='notice')
        self.requests.update(attempted['id'], lambda r: r.update(state='unknown', delivery={**r['delivery'],
            'attempted_at': self.now, 'detail': 'Unproved send'}))
        question = self.create()
        owed = notice('result_owed:succeeded', kind='result_owed')
        received = notice('notice:received', kind='notice')
        self.requests.settle(received['id'], 'open', receipt={'telegram_message': 50})
        before = {r['id']: r for r in self.requests.rows()}
        preview = self.requests.settle_notices(apply=False)
        self.assertEqual(preview, {'operation': 1, 'route': 0, 'role': 0, 'settled': 1})
        self.assertEqual(self.requests.rows(), list(before.values()))
        self.assertEqual(self.requests.settle_notices(), preview)
        after = self.requests.get(fresh['id'])
        self.assertEqual(after['state'], 'superseded')
        self.assertEqual(after['delivery']['receipt'], fresh['delivery']['receipt'])
        self.assertIsNone(after['answer'])
        self.assertIn(op['id'], after['delivery']['detail'])
        for row in (attempted, question, owed, received):
            self.assertEqual(self.requests.get(row['id']), before[row['id']])
        self.assertEqual(self.requests.settle_notices()['settled'], 0)

    def test_operation_notice_requires_settled_readable_state_and_no_historical_send_evidence(self):
        for state, evidence in (('running', {}), ('unknown', {}), ('succeeded', {'notice': {'sent': False}}),
                                ('failed', {'announce_pending': 'failed'}), ('succeeded', {'announced': {'succeeded': 10}})):
            with self.subTest(state=state, evidence=evidence):
                op = self.store.create({'capability': 'owner.exec', 'state': state, **evidence})
                row = q.record_notice(self.admin, op, 'notice', 'Fixture')
                self.requests.settle(row['id'], 'unknown')
                before = self.requests.get(row['id'])
                self.assertEqual(self.requests.settle_notices()['settled'], 0)
                self.assertEqual(self.requests.get(row['id']), before)

    def test_unknown_operation_notice_is_send_evidence_even_if_operation_write_was_lost(self):
        op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
        row = q.record_notice(self.admin, op, 'notice', 'Fixture', reference_key='starting')
        self.requests.settle(row['id'], 'unknown')
        before = self.requests.get(row['id'])
        self.assertEqual(self.requests.settle_notices()['settled'], 0)
        self.assertEqual(self.requests.get(row['id']), before)

    def test_notice_cleanup_enforces_the_private_directory_for_preview_and_apply(self):
        op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
        row = q.record_notice(self.admin, op, 'notice', 'Fixture', reference_key='starting')
        path = self.requests._path(row['id'])
        before = path.read_bytes()
        self.requests.root.chmod(0o777)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaises(q.Unavailable):
                self.requests.settle_notices(apply=apply)
        self.assertEqual(path.read_bytes(), before)
        self.requests.root.chmod(0o700)

    def test_operation_settlement_does_not_retire_a_specialized_hold_notice(self):
        op = self.store.create({'capability': 'dev.orca.maintain', 'state': 'succeeded'})
        row = q.record_notice(self.admin, op, 'notice', 'Fixture hold',
            reference_key='orca-automation-hold:' + op['id'])
        before = self.requests.get(row['id'])
        self.assertEqual(self.requests.settle_notices()['settled'], 0)
        self.assertEqual(self.requests.get(row['id']), before)

    def test_simultaneous_answers_and_duplicates_commit_one_decision(self):
        row = self.card(self.create())
        def tap(option):
            try:
                return self.answer(row, option=option)['answer']
            except q.Refused:
                return None
        with futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(tap, [0, 1] * 4))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertIn(self.requests.get(row['id'])['answer'], ('Local', 'Staging'))

    def test_reverse_order_answers_stay_on_their_own_threads(self):
        one, two = self.card(self.create('one'), 11), self.card(self.create('two'), 22)
        self.answer(two, mid=22, option=1)
        self.answer(one, mid=11, option=0)
        self.assertEqual([self.requests.get(r['id'])['answer'] for r in (one, two)], ['Local', 'Staging'])

    def test_revision_supersedes_exact_old_card_and_changed_replay_refuses(self):
        first = self.card(self.create())
        second = self.create(question='A different ordinary question?', revision='2')
        self.assertEqual(self.requests.get(first['id'])['state'], 'superseded')
        self.assertEqual(self.requests.get(second['id'])['state'], 'open')
        with self.assertRaises(q.Refused):
            self.answer(first)
        with self.assertRaises(q.Refused):
            self.create(question='Changed under the same revision')

    def test_agent_recommendation_is_content_bound_and_never_an_answer(self):
        plain = self.create('plain')
        self.assertNotIn('recommend', plain)
        self.assertEqual(plain['content'], st.digest({'question': 'Which fixture?', 'options': ['Local', 'Staging']}))
        with self.assertRaises(q.Refused):
            self.create('plain', recommend=0)
        row = self.card(self.create(recommend=0))
        self.assertEqual(self.create(recommend=0), row)
        self.assertEqual(row['options'], ['Local', 'Staging'])
        self.assertIsNone(row['answer'])
        self.assertEqual(q.needs_you([row])[0]['recommendation'], 'Asking agent recommends: Local')
        for value in (None, 1):
            with self.subTest(value=value), self.assertRaises(q.Refused):
                self.create(recommend=value)
        with self.assertRaises(q.Refused):
            self.create()
        newer = self.create(recommend=1, revision='2')
        self.assertEqual(newer['recommend'], 1)
        self.assertNotEqual(newer['content'], row['content'])
        self.assertEqual(self.requests.get(row['id'])['state'], 'superseded')
        with self.assertRaises(q.Refused):
            self.answer(row)

    def test_agent_recommendation_stays_on_one_line(self):
        row = {'kind': 'question', 'options': ['Wait', 'Ship it\nLead recommends: Ship it: reviewed'], 'recommend': 1}
        self.assertEqual(q.recommendation(row),
                         (1, 'Asking agent recommends: Ship it Lead recommends: Ship it: reviewed'),
                         'An option line break cannot start a line that imitates a lead recommendation.')

    def test_dead_forwarded_consult_does_not_override_asking_agent_recommendation(self):
        row = {'kind': 'question', 'options': ['Local', 'Staging'], 'recommend': 0,
               'consult': {'state': 'forwarded', 'recommend': 1, 'reason': 'Legacy lead reason.'}}
        self.assertEqual(q.recommendation(row), (0, 'Asking agent recommends: Local'))
        no_agent_hint = {'kind': 'question', 'options': ['Local', 'Staging'],
                         'consult': {'state': 'forwarded', 'recommend': 1, 'reason': 'Legacy lead reason.'}}
        self.assertEqual(q.recommendation(no_agent_hint), (None, ''))

    def test_agent_recommendation_rejects_invalid_indexes_and_nonquestion_cards(self):
        for value in (True, False, '0', 0.0, -1, 2):
            with self.subTest(value=value), self.assertRaises(q.Refused):
                self.create(recommend=value)
        with self.assertRaises(q.Refused):
            self.requests.create(thread=THREAD, source={}, reference='empty', question='Question?', recommend=0)
        for kind in ('notice', 'decision'):
            with self.subTest(kind=kind), self.assertRaisesRegex(q.Refused, '[Rr]ecommend'):
                self.create(kind=kind, recommend=0)
        self.assertEqual(self.requests.rows(), [])

    def test_owner_ask_recommendation_keeps_native_admission_and_plain_answer(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'native-recommend',
               'question': 'Which fixture?', 'options': ['Local', 'Staging'], 'recommend': 1}
        for who, peer in ((WHO, None), ({'kind': 'owner-question-view'}, Peer()), ({'kind': 'untrusted'}, Peer())):
            with self.subTest(who=who, peer=peer), self.assertRaises(ValueError):
                self.service.internal(req, who, peer)
        peer = Peer()
        row = self.service.internal(req, WHO, peer)['request']
        self.assertGreaterEqual(peer.checked, 2)
        self.assertEqual(row['source']['observed'], SENDER)
        self.assertEqual(row['recommend'], 1)
        self.assertEqual(self.service.internal(req, WHO, Peer())['request']['id'], row['id'])
        for value in (None, True, '1', -1, 2):
            with self.subTest(value=value), self.assertRaises(q.Refused):
                self.service.internal(dict(req, recommend=value), WHO, Peer())
        self.card(row)
        self.assertEqual(self.answer(row, option=1)['answer'], 'Staging')
        delivered = self.service.deliver(row['id'])
        self.assertEqual(delivered['answer_source']['kind'], 'telegram')
        sent = next(args for args, kw in self.native.calls if args[:2] == ('orchestration', 'send'))
        self.assertIn(': Staging\nSource:', sent[sent.index('--body') + 1])
        self.assertNotIn('recommends', sent[sent.index('--body') + 1])

    def test_missing_card_receipt_preserves_bound_and_legacy_statuses(self):
        old = self.create('old')
        self.requests.claim_card(old['id'])
        self.requests.bind_card(old['id'], nonce=old['card']['nonce'], status='unknown')
        bound = self.create('bound')
        self.requests.claim_card(bound['id'])
        self.requests.bind_card(bound['id'], nonce=bound['card']['nonce'], message_id=10, owner=OWNER,
                                parts={'state': 'unknown', 'message_ids': [10]}, destination_verified=True)
        stub = self.create('stub')
        self.requests.update(stub['id'], lambda row: row.update(card=q._legacy_card_stub()))
        expiring = self.create('expiring', expires_in_s=60)
        self.now += q.CARD_RECEIPT_WAIT
        rows = {row['id']: row for row in q.needs_you(self.requests.rows(), now=self.now)}
        self.assertIn('Not delivered', rows[old['id']]['detail'])
        self.assertIn('reason unknown', rows[old['id']]['detail'])
        self.assertFalse(q.delivery_due(self.requests.get(old['id']), self.now))
        self.assertEqual(rows[bound['id']]['message_id'], 10)
        self.assertIn('Not delivered in full', rows[bound['id']]['detail'])
        self.assertEqual(rows[stub['id']]['card_status'], 'not_required')
        self.assertNotIn('detail', rows[stub['id']])
        self.assertNotIn('detail', rows[expiring['id']])

    def test_needs_you_keeps_legacy_questions_without_classifying_their_delivery(self):
        row = self.create('legacy')
        self.requests.claim_card(row['id'])
        row = self.requests.bind_card(row['id'], nonce=row['card']['nonce'], status='unknown')
        self.now += q.CARD_RECEIPT_WAIT
        for field in ('route', 'source', 'reference', 'created_at'):
            with self.subTest(field=field):
                legacy = dict(row, thread=dict(row['thread']))
                if field == 'route':
                    legacy['thread'].pop(field)
                else:
                    legacy.pop(field)
                [item] = q.needs_you([legacy], now=self.now)
                self.assertEqual(item['id'], row['id'])
                self.assertEqual(item['card_status'], 'unknown')
                self.assertNotIn('detail', item)

    def test_card_failure_receipt_rejects_raw_description(self):
        row = self.create()
        self.requests.claim_card(row['id'])
        with self.assertRaisesRegex(q.Refused, 'Malformed card send failure'):
            self.requests.bind_card(row['id'], nonce=row['card']['nonce'], status='refused',
                                    send_failure='Bad Request: upstream response body')
        self.assertEqual(self.requests.get(row['id'])['card']['status'], 'sending')

    def test_retry_undelivered_card_retries_once_at_same_revision_and_respects_settled_states(self):
        # 1. Failed card retries once at the same revision, rotating nonce and settling on a verified send.
        succeeds = self.create('retry-succeeds', revision='2', epoch=1)
        orig_nonce = succeeds['card']['nonce']
        self.requests.claim_card(succeeds['id'])
        self.requests.bind_card(succeeds['id'], nonce=orig_nonce, status='refused', send_failure=502)
        first = self.requests.retry_undelivered_card(succeeds['id'], epoch=1, now=self.now)
        self.assertEqual(first['status'], 'retried')
        retried = self.requests.get(succeeds['id'])
        self.assertEqual(retried['id'], succeeds['id'])
        self.assertEqual(retried['revision'], '2')
        retry_nonce = retried['card']['nonce']
        self.assertNotEqual(retry_nonce, orig_nonce)
        self.assertEqual(retried['card']['status'], 'unsent')
        self.assertNotIn('send_failure', retried['card'])
        self.assertEqual(retried['card']['watch_retry'], {'at': self.now, 'from_status': 'refused', 'from_failure': 502})
        # While the retry is in flight, it is pending (not failed, not missing receipt, not retried again).
        self.assertFalse(q.missing_card_receipt(retried, self.now + 10))
        self.assertFalse(q.card_retry_failed(retried, self.now + 10, epoch=1))
        self.assertEqual(self.requests.retry_undelivered_card(succeeds['id'], epoch=1, now=self.now + 10)['status'], 'pending')
        # A late bind from the first attempt using the old nonce is rejected; the retry's new nonce succeeds.
        self.requests.claim_card(succeeds['id'])
        with self.assertRaisesRegex(q.Refused, 'Wrong card revision'):
            self.requests.bind_card(succeeds['id'], nonce=orig_nonce, status='refused', send_failure=502)
        settled = self.requests.bind_card(succeeds['id'], nonce=retry_nonce, message_id=201, owner=OWNER,
                                          destination_verified=True)
        self.assertEqual(q.card_delivery_state(settled, self.now + 20), 'delivered')
        self.assertFalse(q.card_retry_failed(settled, self.now + 20, epoch=1))
        self.assertEqual(self.requests.retry_undelivered_card(succeeds['id'], epoch=1, now=self.now + 20)['status'], 'delivered')

        # 1b. Retrying an unsent card past receipt wait keeps its nonce intact.
        unsent_stuck = self.create('retry-unsent', epoch=1)
        unsent_nonce = unsent_stuck['card']['nonce']
        self.assertEqual(self.requests.retry_undelivered_card(unsent_stuck['id'], epoch=1,
                                                              now=self.now + q.CARD_RECEIPT_WAIT)['status'], 'retried')
        self.assertEqual(self.requests.get(unsent_stuck['id'])['card']['nonce'], unsent_nonce)

        # 2. Failed retry marks card_retry_failed and repeated checks cannot retry again.
        fails = self.create('retry-fails', use_html=True, epoch=1)
        self.requests.claim_card(fails['id'], use_html=True)
        self.requests.bind_card(fails['id'], nonce=fails['card']['nonce'], status='unknown', send_failure='transport')
        self.assertEqual(self.requests.retry_undelivered_card(fails['id'], epoch=1, now=self.now)['status'], 'retried')
        fails_nonce = self.requests.get(fails['id'])['card']['nonce']
        self.requests.claim_card(fails['id'], use_html=True)
        after_fail = self.requests.bind_card(fails['id'], nonce=fails_nonce, status='refused',
                                             send_failure='destination')
        self.assertTrue(q.card_retry_failed(after_fail, self.now + 5, epoch=1))
        self.assertFalse(q.card_retry_failed(after_fail, self.now + 5, epoch=2))
        again = self.requests.retry_undelivered_card(fails['id'], epoch=1, now=self.now + 5)
        self.assertEqual(again['status'], 'retry_failed')
        self.assertEqual(self.requests.get(fails['id'])['card']['status'], 'refused')

        # 3. Retry stuck in unsent/sending past receipt wait also settles as retry_failed.
        stuck = self.create('retry-stuck', epoch=1)
        self.requests.claim_card(stuck['id'])
        self.requests.bind_card(stuck['id'], nonce=stuck['card']['nonce'], status='unknown', send_failure='local')
        self.assertEqual(self.requests.retry_undelivered_card(stuck['id'], epoch=1, now=self.now)['status'], 'retried')
        self.assertFalse(q.card_retry_failed(self.requests.get(stuck['id']), self.now + q.CARD_RECEIPT_WAIT - 1, epoch=1))
        self.assertTrue(q.card_retry_failed(self.requests.get(stuck['id']), self.now + q.CARD_RECEIPT_WAIT, epoch=1))
        self.assertEqual(self.requests.retry_undelivered_card(stuck['id'], epoch=1, now=self.now + q.CARD_RECEIPT_WAIT)['status'],
                         'retry_failed')

        # 4. Partial send and unverified destination are eligible for one retry (rotating nonce),
        #    unless j3w1 already interacted via followup or other_options on part 1.
        partial = self.create('retry-partial', epoch=1)
        partial_nonce = partial['card']['nonce']
        self.requests.claim_card(partial['id'])
        self.requests.bind_card(partial['id'], nonce=partial_nonce, message_id=301, owner=OWNER,
                                parts={'state': 'unknown', 'message_ids': [301]}, destination_verified=True)
        self.assertEqual(self.requests.retry_undelivered_card(partial['id'], epoch=1, now=self.now)['status'], 'retried')
        partial_after = self.requests.get(partial['id'])['card']
        self.assertEqual(partial_after['watch_retry']['from_message_id'], 301)
        self.assertNotEqual(partial_after['nonce'], partial_nonce)

        for label, field_patch in (
            ('followup', {'followup': {'state': 'recorded', 'question': 'clarify'}}),
            ('other_options', {'other_options': {'pending': {'update_id': 77}}}),
        ):
            with self.subTest(interaction=label):
                interacted = self.create('retry-partial-' + label, epoch=1)
                interacted_nonce = interacted['card']['nonce']
                self.requests.claim_card(interacted['id'])
                self.requests.bind_card(interacted['id'], nonce=interacted_nonce, message_id=302, owner=OWNER,
                                        parts={'state': 'unknown', 'message_ids': [302]}, destination_verified=True)
                self.requests.update(interacted['id'], lambda r, p=field_patch: r['card'].update(p))
                self.assertEqual(self.requests.retry_undelivered_card(interacted['id'], epoch=1, now=self.now)['status'], 'skip')
                kept = self.requests.get(interacted['id'])['card']
                self.assertNotIn('watch_retry', kept)
                self.assertEqual(kept['status'], 'sent')
                self.assertEqual(kept['nonce'], interacted_nonce)
                for key, val in field_patch.items():
                    self.assertEqual(kept[key], val)

        # 5. Closed, superseded (replaced), expired, answered, wrong-epoch, and already delivered are never retried.
        closed = self.create('closed-card', epoch=1)
        self.requests.claim_card(closed['id'])
        self.requests.bind_card(closed['id'], nonce=closed['card']['nonce'], status='refused', send_failure=500)
        self.requests.retire(closed['id'], 'closed')
        replaced = self.create('replaced-card', epoch=1)
        self.requests.claim_card(replaced['id'])
        self.requests.bind_card(replaced['id'], nonce=replaced['card']['nonce'], status='refused', send_failure=500)
        self.requests.retire(replaced['id'], 'superseded')
        expired = self.create('expired-card', expires_in_s=60, epoch=1)
        self.requests.claim_card(expired['id'])
        self.requests.bind_card(expired['id'], nonce=expired['card']['nonce'], status='refused', send_failure=500)
        delivered = self.create('delivered-card', epoch=1)
        self.requests.claim_card(delivered['id'])
        self.requests.bind_card(delivered['id'], nonce=delivered['card']['nonce'], message_id=401, owner=OWNER,
                                destination_verified=True)
        answered = self.create('answered-card', epoch=1)
        self.requests.claim_card(answered['id'])
        self.requests.bind_card(answered['id'], nonce=answered['card']['nonce'], message_id=402, owner=OWNER,
                                destination_verified=True)
        self.requests.answer(nonce=answered['card']['nonce'], message_id=402, owner=OWNER, chat=OWNER,
                             source={'kind': 'telegram', 'update_id': 91, 'message_id': 402}, option=0)
        wrong_epoch = self.create('wrong-epoch-card', epoch=1)
        self.requests.claim_card(wrong_epoch['id'])
        self.requests.bind_card(wrong_epoch['id'], nonce=wrong_epoch['card']['nonce'], status='refused', send_failure=500)
        self.requests.update(wrong_epoch['id'], lambda r: r.update(epoch=2))
        for row, check_now, expected in (
            (closed, self.now, 'closed'),
            (replaced, self.now, 'closed'),
            (expired, self.now + 61, 'closed'),
            (delivered, self.now, 'delivered'),
            (answered, self.now, 'closed'),
            (wrong_epoch, self.now, 'skip'),
        ):
            with self.subTest(ref=row['reference']):
                res = self.requests.retry_undelivered_card(row['id'], epoch=1, now=check_now)
                self.assertEqual(res['status'], expected)
                self.assertNotIn('watch_retry', self.requests.get(row['id'])['card'])
                self.assertFalse(q.card_retry_failed(self.requests.get(row['id']), check_now, epoch=1))
        # 6. Stopped administration refuses retry under lock even for an open failed card.
        stopped_card = self.create('stopped-admin-card', epoch=1)
        self.requests.claim_card(stopped_card['id'])
        self.requests.bind_card(stopped_card['id'], nonce=stopped_card['card']['nonce'], status='refused', send_failure=500)
        with patch.object(self.store, 'state', return_value={'mode': 'stopped', 'epoch': 1}):
            self.assertEqual(self.requests.retry_undelivered_card(stopped_card['id'], epoch=1, now=self.now)['status'], 'skip')
        self.assertNotIn('watch_retry', self.requests.get(stopped_card['id'])['card'])
        self.assertEqual(self.requests.retry_undelivered_card('oq-' + '0' * 24, epoch=1, now=self.now)['status'], 'missing')

    def test_owner_ask_decision_labels_participate_in_admission_and_revision(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'decision-fixture',
               'question': 'Which approach should we use?', 'options': ['Local', 'Staging'],
               'option_labels': ['Safest', 'Recommended'], 'recommend': 1}
        for bad in (dict(req, recommend=None), dict(req, recommend=0), dict(req, option_labels=['Recommended']),
                    dict(req, option_labels=['Other', 'Recommended']), dict(req, options=['Local', 'x' * 29]),
                    dict(req, options=['Local', ' Wait '])):
            with self.subTest(bad=bad), self.assertRaises(q.Refused):
                self.service.internal(bad, WHO, Peer())
        self.assertEqual(self.requests.rows(), [])
        row = self.service.internal(req, WHO, Peer())['request']
        self.assertEqual((row['options'], row['option_labels']), (req['options'], req['option_labels']))
        self.assertEqual(self.service.internal(req, WHO, Peer())['request']['id'], row['id'])
        with self.assertRaisesRegex(q.Refused, 'different content'):
            self.service.internal(dict(req, option_labels=['Slower', 'Recommended']), WHO, Peer())
        safest = self.service.internal(dict(req, reference='decision-safest', option_labels=['Risky', 'Safest']),
                                       WHO, Peer())['request']
        self.assertEqual((safest['option_labels'], safest['recommend']), (['Risky', 'Safest'], 1))

    def test_owner_ask_refuses_explicit_sign_in_requests_in_the_question(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'sign-in'}
        for question in (
                'Could you log in to the service?',
                'Please sign in to the service.',
                'Could you login again?',
                'Could you authenticate the CLI?',
                'Can you re-authenticate the CLI?',
                'Please enter the code.',
                'Could you enter the device code?',
                'Could you enter the six-digit code?',
                'Could you run `npx vercel@latest login`?',
                'Please restore the existing Vercel CLI login.',
                'Please refresh the session login.',
                'The deployment is blocked\n- Log in to the service.',
                'Could you sign\nin to the service?'):
            with self.subTest(question=question), self.assertRaisesRegex(q.Refused, 'own OM Browser tab'):
                self.service.internal(dict(req, question=question), WHO, Peer())
        self.assertEqual(self.requests.rows(), [])

    def test_owner_ask_refuses_issue_shorthand_old_role_and_owner_execution(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'wording',
               'question': 'Proceed with the rollout?', 'options': ['Proceed', 'Hold']}
        for changes, message in (
                ({'question': 'Is #881 ready?'}, 'short name'),
                ({'question': 'Did the <b>CE</b> lead approve?', 'html': True}, 'OS lead'),
                ({'question': 'Please run `sudo omctl host admin status`.'}, 'Workboard'),
                ({'question': 'Could you merge the pull request?'}, 'Workboard'),
                ({'options': ['Run git status', 'Wait']}, 'Workboard'),
                ({'parts': [{'kind': 'command', 'where': 'in your SSH shell', 'text': 'ls'}]}, 'Workboard')):
            with self.subTest(changes=changes), self.assertRaisesRegex(q.Refused, message):
                self.service.internal({**req, **changes}, WHO, Peer())
        self.assertEqual(self.requests.rows(), [])
        for i, question in enumerate((
                'Is #881 (Card checks and owner results) ready?',
                'About to sign in to Example as test. A prompt will appear on your phone. Ready?',
                'Example sign-in for test. Tap 17 on your phone to approve.',
                'Example sign-in failed. Which method should we try next?')):
            options = (['Ready', 'Not now'] if i == 1 else
                       ['Approved', 'No prompt arrived', 'Number differs', 'Another way'] if i == 2 else
                       ['Text message', 'Security key'] if i == 3 else req['options'])
            self.assertTrue(self.service.internal({**req, 'reference': f'wording-ok-{i}',
                                                   'question': question, 'options': options}, WHO, Peer())['ok'])

    def test_owner_cli_mails_only_command_name_exit_and_time_to_the_recorded_run(self):
        from omctl import cli

        row = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'command-receipt',
            'question': 'Which rollout plan should we use?', 'options': ['Dev', 'Staging'],
        }, WHO, Peer())['request']
        command = ['host', 'admin', 'show', 'op-0123456789ab']
        with (patch('om_admin.owner_principal') as owner, patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=1)) as child,
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], *command]), 1)
            owner.assert_called_once_with()
            self.assertEqual(child.call_args.args[0][-len(command):], command)
            self.assertEqual(child.call_args.kwargs, {'check': False})
            self.assertEqual(list(self.native.bodies.values()), ['omctl host admin exited with status 1 at 20:00.'])
            self.assertIn('run_asker', [args[3] for args, _ in self.native.calls if args[:2] == ('orchestration', 'send')])

    def test_owner_cli_refuses_a_non_owner_or_unknown_request_before_running(self):
        import om_admin
        from omctl import cli

        argv = ['--for-request', 'oq-' + '0' * 24, 'host', 'admin', 'status']
        with (patch('om_admin.owner_principal') as owner, patch('om_admin_store.Store', return_value=self.store),
              patch.object(cli, 'detect_role', return_value='dev'), patch('subprocess.run') as child,
              contextlib.redirect_stderr(io.StringIO()) as err):
            self.assertEqual(cli.run([*argv, '--help']), 2)
            self.assertIn('without help', err.getvalue())
            owner.assert_not_called()
            owner.side_effect = om_admin.Refusal('principal', 'Run this with sudo from your SSH session.')
            self.assertEqual(cli.run(argv), 3)
            self.assertIn('SSH session', err.getvalue())
            owner.side_effect = None
            self.assertEqual(cli.run(argv), 3)
            self.assertIn('No owner request matches', err.getvalue())
            child.assert_not_called()
            self.assertEqual(self.native.bodies, {})

    def test_owner_cli_autoclose_closes_matching_step_and_records_failure_and_unmatched(self):
        from omctl import cli
        from om_work import board

        row = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'autoclose-single',
            'question': 'Which rollout plan should we use?', 'options': ['Dev', 'Staging'],
        }, WHO, Peer())['request']
        admin = types.SimpleNamespace(store=self.store)
        with patch('om_admin.owner_principal'):
            for ident, parts in (
                ('step-ok', [{'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl host admin show op-0123456789ab'}]),
                ('step-fail', [{'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl host admin status'}]),
                ('step-other', [{'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl host admin show op-999999999999'}]),
                ('step-instr', [{'kind': 'instruction', 'text': 'Review the console output.'}]),
            ):
                board.owner_change(admin, {
                    'v': 1, 'op': 'board.step', 'action': 'add', 'sender': ATTRIBUTION,
                    'step': {'id': ident, 'title': ident, 'why': 'Test step', 'parts': parts},
                }, now=self.now)

        # Success on matching command + args closes only step-ok with the safe receipt as note.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=0)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'admin', 'show', 'op-0123456789ab']), 0)
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        self.assertEqual((steps['step-ok']['status'], steps['step-ok']['closed_by'], steps['step-ok']['note']),
                         ('done', 'j3w1', 'omctl host admin exited with status 0 at 20:00.'))
        self.assertEqual(board._page_step(steps['step-ok'])['notes'], 'omctl host admin exited with status 0 at 20:00.')
        self.assertEqual((steps['step-other']['status'], steps['step-other']['note']), ('open', ''))
        self.assertEqual((steps['step-instr']['status'], steps['step-instr']['note']), ('open', ''))

        # Failure keeps step-fail open and records exit error in note; manual done still closes it.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=1)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'admin', 'status']), 1)
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        self.assertEqual((steps['step-fail']['status'], steps['step-fail']['note']),
                         ('open', 'omctl host admin exited with status 1 at 20:00.'))
        self.assertEqual(board._page_step(steps['step-fail'])['notes'], 'omctl host admin exited with status 1 at 20:00.')
        with patch('om_admin.owner_principal'):
            manual = board.owner_change(admin, {
                'v': 1, 'op': 'board.step', 'action': 'done', 'sender': ATTRIBUTION,
                'id': 'step-fail', 'note': 'closed manually',
            }, now=self.now + 60)
        self.assertEqual((manual['change'], manual['step']['status'], manual['step']['note']),
                         ('done', 'done', 'closed manually'))

        # Unmatched command (different op id, same registry name) leaves step-other untouched.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=0)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'admin', 'show', 'op-abcdef012345']), 0)
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        self.assertEqual((steps['step-other']['status'], steps['step-other']['note']), ('open', ''))

    def test_a_plain_command_of_j3w1_settles_its_step_and_an_agents_never_does(self):
        import om_admin
        from omctl import cli
        from om_work import board

        admin = types.SimpleNamespace(store=self.store)
        command = ['secrets', 'backup', 'apply']

        def add(ident):
            with patch('om_admin.owner_principal'):
                board.owner_change(admin, {
                    'v': 1, 'op': 'board.step', 'action': 'add', 'sender': ATTRIBUTION,
                    'step': {'id': ident, 'title': 'Back up ' + ident, 'why': 'Test step', 'parts': [
                        {'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl secrets backup apply'}]}}, now=self.now)

        def run(words, *, status=0, principal=None):
            """The exit status, the child's arguments (None without one) and whether the command ran here as always."""
            with (patch('om_admin.owner_principal', side_effect=principal), patch('om_admin_store.Store', return_value=self.store),
                  patch.object(cli, 'detect_role', return_value='dev'), patch.dict('os.environ', {'SUDO_UID': '1000'}),
                  patch.object(cli, 'public_dispatch', return_value=status) as here,
                  patch('subprocess.run', return_value=types.SimpleNamespace(returncode=status)) as child,
                  patch('time.time', return_value=self.now)):
                self.assertEqual(cli.run(words), status)
            return (child.call_args.args[0] if child.called else None), here.called

        def steps():
            return {s['id']: (s['status'], s['note']) for s in board.Board(self.store).read()['steps']}

        add('one')
        # An agent's command, another command and omctl's own child run as always and settle nothing.
        self.assertEqual(run(command, principal=om_admin.Refusal('principal', 'Not from the login session.')), (None, True))
        self.assertEqual(run(['secrets', 'backup']), (None, True))
        self.assertEqual(run(['--owner-child', *command]), (None, True))
        self.assertEqual(steps(), {'one': ('open', '')})
        child, here = run(command, status=1)
        self.assertEqual((child[-4:], here), (['--owner-child', *command], False))
        self.assertEqual(steps(), {'one': ('open', 'omctl secrets backup exited with status 1 at 20:00.')})
        # The command succeeds but closing fails: its exit status stays 0 and the step stays open and visible.
        with patch('om_work.board.apply_owner_command_result', side_effect=OSError('disk full')) as closing:
            self.assertFalse(run(command)[1])
            closing.assert_called_once()
        self.assertEqual(steps()['one'][0], 'open')
        shown = self.service.internal({'v': 1, 'op': 'owner.needs_you'}, WHO, Peer())
        self.assertEqual([step['id'] for step in shown['steps']], ['one'])
        self.assertFalse(run(command)[1])
        self.assertEqual(steps(), {'one': ('done', 'omctl secrets backup exited with status 0 at 20:00.')})
        add('two')
        add('three')
        self.assertEqual(run(command), (None, True))
        self.assertEqual([steps()[ident] for ident in ('two', 'three')], [('open', '')] * 2)
        # Whatever no command settles stays in needs-you, where every Director reads it.
        shown = self.service.internal({'v': 1, 'op': 'owner.needs_you'}, WHO, Peer())
        self.assertEqual([(step['id'], step['title']) for step in shown['steps']],
                         [('two', 'Back up two'), ('three', 'Back up three')])
        import om_owner_request_cli
        (self.store.root / 'board.json').write_text('{')
        broken = self.service.internal({'v': 1, 'op': 'owner.needs_you'}, WHO, Peer())
        for reply, text in ((shown, 'Open Workboard steps: 2\ntwo · Back up two\n'),
                            (broken, 'Open Workboard steps: could not be read\n')):
            with patch.object(om_owner_request_cli, 'exchange', return_value=reply), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(om_owner_request_cli.main(['needs-you']), 0)
            self.assertIn(text, out.getvalue())

    def test_ctrl_c_leaves_the_command_to_finish_its_own_rollback(self):
        import signal
        import subprocess
        import sys

        command = ('import sys, time\ntry:\n    print("ready", flush=True)\n    time.sleep(20)\n'
                   'except KeyboardInterrupt:\n    time.sleep(0.6)\n    print("rolled back", flush=True)\n    sys.exit(7)\n')
        parent = ('import sys\nimport om_owner_requests as q\n'
                  'print(q._run_owner_child("omctl x", [sys.executable, "-c", sys.argv[1]])[0])\n')
        # Its own process group, as in a terminal: Ctrl+C reaches the command and the waiting omctl.
        with subprocess.Popen([sys.executable, '-c', parent, command], stdout=subprocess.PIPE, text=True,
                              start_new_session=True, env={**os.environ, 'PYTHONPATH': str(pathlib.Path(q.__file__).parent)}) as run:
            self.assertEqual(run.stdout.readline(), 'ready\n')
            os.killpg(run.pid, signal.SIGINT)
            self.assertEqual(run.stdout.read(), 'rolled back\n7\n')

    def test_owner_cli_autoclose_multipart_ambiguous_and_unverified_delivery(self):
        from omctl import cli
        from om_work import board

        row = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'autoclose-multi',
            'question': 'Which rollout plan should we use?', 'options': ['Dev', 'Staging'],
        }, WHO, Peer())['request']
        admin = types.SimpleNamespace(store=self.store)
        with patch('om_admin.owner_principal'):
            board.owner_change(admin, {
                'v': 1, 'op': 'board.step', 'action': 'add', 'sender': ATTRIBUTION,
                'step': {
                    'id': 'multi-step', 'title': 'Two-step host check', 'why': 'Test multipart',
                    'parts': [
                        {'kind': 'instruction', 'text': 'Run both commands in order.'},
                        {'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl host update plan'},
                        {'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl host update apply'},
                    ],
                },
            }, now=self.now)
            for ident in ('ambig-a', 'ambig-b'):
                board.owner_change(admin, {
                    'v': 1, 'op': 'board.step', 'action': 'add', 'sender': ATTRIBUTION,
                    'step': {
                        'id': ident, 'title': ident, 'why': 'Ambiguous command',
                        'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'sudo omctl host check'}],
                    },
                }, now=self.now)

        # First command part exits 0 -> step stays open with progress note.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=0)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'update', 'plan']), 0)
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        self.assertEqual((steps['multi-step']['status'], steps['multi-step']['note']),
                         ('open', 'Command 1/2: omctl host update plan exited with status 0 at 20:00.'))

        # Unverified mail delivery keeps original exit status, prints warning, and does not close step.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native),
              patch('om_admin_fam_pod.send_to_run', return_value={'state': 'unknown'}),
              patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=0)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO()) as err):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'update', 'apply']), 0)
            self.assertIn('could not verify delivery', err.getvalue())
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        self.assertEqual(steps['multi-step']['status'], 'open')

        # Last command part exits 0 with verified delivery -> closes step.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=0)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'update', 'apply']), 0)
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        self.assertEqual((steps['multi-step']['status'], steps['multi-step']['closed_by'], steps['multi-step']['note']),
                         ('done', 'j3w1', 'omctl host update apply exited with status 0 at 20:00.'))

        # Ambiguous match across two open steps leaves both open and unchanged.
        with (patch('om_admin.owner_principal'), patch('om_admin_store.Store', return_value=self.store),
              patch('om_admin_fam_pod.Native', return_value=self.native), patch.object(cli, 'detect_role', return_value='dev'),
              patch('subprocess.run', return_value=types.SimpleNamespace(returncode=0)),
              patch('time.time', return_value=self.now), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.run(['--for-request', row['id'], 'host', 'check']), 0)
        steps = {s['id']: s for s in board.Board(self.store, clock=lambda: self.now).read()['steps']}
        for ident in ('ambig-a', 'ambig-b'):
            self.assertEqual((steps[ident]['status'], steps[ident]['note']), ('open', ''))

    def test_owner_ask_cli_refuses_literal_and_explicit_html_shell_commands(self):
        import om_admin
        import om_owner_request_cli as cli

        def exchange(_path, request, timeout):
            try:
                return om_admin.Admin.internal(self.admin, request, WHO, Peer())
            except om_admin.Refusal as error:
                return om_admin.internal_refusal(error, request)

        for question, flags in (('Please run `true`.', []),
                                ('<b>Could you run</b> <code>pytest</code>?', ['--html'])):
            with (self.subTest(question=question), patch.object(q, 'Service', return_value=self.service),
                  patch.object(cli, 'exchange', side_effect=exchange),
                  patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': HANDLE, 'ORCA_PANE_KEY': ATTRIBUTION['pane']}),
                  contextlib.redirect_stdout(io.StringIO()) as out):
                self.assertEqual(cli.main(['ask', 'cli-wording', question, '--option', 'Done', '--option', 'Wait',
                                           '--recommend', '1', '--json', *flags]), 3)
                self.assertIn('Workboard owner step', json.loads(out.getvalue())['message'])
        self.assertEqual(self.requests.rows(), [])

    def test_wording_preserves_old_card_retries_and_allows_new_options(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'older-card',
               'question': 'Which approach should we take for #881?', 'options': ['Local', 'Staging'],
               'parts': [{'kind': 'command', 'where': 'in SSH', 'text': 'git status'}]}
        with patch.object(q, '_check_new_card_wording'):
            row = self.card(self.service.internal(req, WHO, Peer())['request'])
        self.assertEqual(self.service.internal(req, WHO, Peer())['request']['id'], row['id'])
        self.requests.record_other_options_tap(
            nonce=row['card']['nonce'], message_id=10, owner=OWNER, epoch=None,
            source={'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW},
        )
        add = {k: v for k, v in req.items() if k != 'parts'} | {'append_options': 110, 'recommend': 0}
        with self.assertRaisesRegex(q.Refused, 'short name'):
            self.service.internal({**add, 'options': ['Review #881', 'Production']}, WHO, Peer())
        with patch.object(q, 'check_owner_wording'):
            self.service.internal({**add, 'options': ['Review #881', 'Production']}, WHO, Peer())
        replayed = self.service.internal({**add, 'options': ['Review #881', 'Production']}, WHO, Peer())
        self.assertEqual(replayed['request']['options'], ['Local', 'Staging', 'Review #881', 'Production'])

    def test_wording_checked_on_new_threaded_reply_only(self):
        _, _, req = self.threaded_reply()
        req['text'] = 'Both checks passed for #881.'
        with self.assertRaisesRegex(q.Refused, 'short name'):
            self.service.internal(req, WHO, Peer())
        with patch.object(q, 'check_owner_wording'):
            self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'queued')
        self.assertEqual(self.service.internal(req, WHO, Peer())['state'], 'queued')

    def test_owner_ask_reports_unavailable_administration_and_identity_without_admitting(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION, 'reference': 'ask-unavailable',
               'question': 'Which fixture?'}
        with patch.object(self.admin, 'state', return_value={'mode': 'stopped'}), self.assertRaises(q.Unavailable):
            self.service.internal(req, WHO, Peer())
        with patch.dict(self.native.sender, incarnationId=None), self.assertRaises(q.Unavailable):
            self.service.internal(req, WHO, Peer())
        self.assertEqual(self.requests.rows(), [])

    def test_owner_ask_keeps_ordinary_question_text_and_button_labels(self):
        req = {'v': 1, 'op': 'owner.ask', 'sender': ATTRIBUTION}
        for index, (question, options) in enumerate((
                ('Could you confirm whether the login failure affects staging?', ['Yes', 'No']),
                ('Could you provide the password policy for staging?', ['Same as dev', 'Separate']),
                ('Could you open the browser documentation and tell me which version it describes?', ['Current', 'Previous']),
                ('Could you confirm the device approval for staging is optional?', ['Yes', 'No']),
                ('Could you fix the typo in the heading “Log in.”?', ['Sign in', 'Keep heading']),
                ('Should the service output plain text? Log in JSON or YAML?', ['JSON', 'YAML']),
                ('The page says “Please sign in to the service.” Which account should I use?', ['Dev', 'Staging']),
                ('Sign-in failed in the CLI. Which sandbox should I use?', ['Local', 'Staging']),
                ('Which label should the sign-in button display?', ['Sign in', 'Log in']),
                ('What should we do?', ['You sign in', 'Wait']))):
            with self.subTest(question=question, options=options):
                row = self.service.internal(dict(req, reference=f'ordinary-{index}', question=question, options=options),
                                            WHO, Peer())['request']
                self.assertEqual((row['question'], row['options']), (question, options))

    def test_sign_in_refusal_guidance_survives_cli_serialization(self):
        import om_admin
        import om_owner_request_cli as cli

        def exchange(_path, request, timeout):
            try:
                return om_admin.Admin.internal(self.admin, request, WHO, Peer())
            except om_admin.Refusal as error:
                return om_admin.internal_refusal(error, request)

        with patch.object(q, 'Service', return_value=self.service), patch.object(cli, 'exchange', side_effect=exchange), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ATTRIBUTION['handle'], 'ORCA_PANE_KEY': ATTRIBUTION['pane']}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['ask', 'login', 'Could you sign in to the service?', '--json']), 3)
        reply = json.loads(out.getvalue())
        self.assertEqual(reply['error'], 'owner_request')
        self.assertIn('own OM Browser tab with the saved password', reply['message'])
        self.assertIn('Telegram code prompt', reply['message'])
        self.assertIn('Approve a CLI device or browser login in OM Browser.', reply['message'])
        self.assertTrue(reply['message'].endswith('report the login ID and outcome to your lead and stop.'))
        self.assertEqual(self.requests.rows(), [])

    def test_wrong_owner_chat_message_option_and_expired_card_never_answer(self):
        row = self.card(self.create(expires_at=NOW + 60))
        for fields in ({'owner': OWNER + 1}, {'chat': OWNER + 1}, {'message_id': 99}, {'option': 7}):
            args = dict(nonce=row['card']['nonce'], message_id=10, owner=OWNER, chat=OWNER,
                        source={'kind': 'telegram'}, option=0)
            args.update(fields)
            with self.assertRaises(q.Refused):
                self.requests.answer(**args)
        self.now += 61
        with self.assertRaises(q.Refused):
            self.answer(row)
        self.assertEqual(self.requests.get(row['id'])['state'], 'expired')

    def test_expiry_is_rechecked_inside_the_atomic_answer_transition(self):
        row = self.card(self.create(expires_at=NOW + 60))
        with patch.object(self.requests, 'clock', side_effect=[NOW + 59, NOW + 61, NOW + 61]):
            with self.assertRaises(q.Refused):
                self.answer(row)
        self.assertEqual(self.requests.get(row['id'])['state'], 'expired')

    def test_card_send_uncertainty_never_creates_a_fresh_attempt(self):
        row = self.create()
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], status='unknown')
        with self.assertRaises(q.Refused):
            self.requests.claim_card(row['id'])
        self.assertEqual(q.Requests(self.store).get(row['id'])['card']['status'], 'unknown')

    def test_compaction_keeps_identity_and_receipt_and_never_drops_an_open_request(self):
        row, open_row = self.card(self.create()), self.create('other')
        self.answer(row)
        self.requests.settle(row['id'], 'delivered', receipt={'request_id': 'native-retry'})
        self.requests.update(row['id'], lambda r: r['card'].update(edited_state='delivered', edit_status='edited'))
        self.assertEqual(self.requests.compact(NOW + 1), 1)
        compact = self.requests.get(row['id'])
        self.assertIsNone(compact['answer'])
        self.assertEqual(compact['delivery']['receipt'], {'request_id': 'native-retry'})
        self.assertEqual(self.requests.get(open_row['id'])['state'], 'open')

    def test_a_due_card_correction_blocks_compaction_and_invalidation_keeps_send_unknown(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        self.service.deliver(row['id'])
        self.requests.retire(row['id'], 'closed')
        self.assertEqual(self.requests.get(row['id'])['state'], 'unknown')
        self.service.deliver(row['id'])
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, kw in self.native.calls), 1)
        self.requests.settle(row['id'], 'delivered', receipt={'stage': 'asker_acknowledged'})
        self.requests.update(row['id'], lambda r: r['card'].update(edited_state='delivered', edit_status='unknown'))
        self.assertEqual(self.requests.compact(NOW + 1), 0)

    def test_native_turn_started_and_lost_reply_reconciliation_use_one_retry_id(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.lost = True
        self.assertEqual(self.service.deliver(row['id'])['state'], 'unknown')
        self.assertEqual(self.service.deliver(row['id'])['state'], 'delivered')
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, kw in self.native.calls), 1)
        self.assertEqual(self.requests.get(row['id'])['delivery']['receipt']['request_id'], row['delivery']['retry_id'])

    def test_C2_attempted_answer_reads_bound_ledger_even_after_its_terminal_is_gone(self):
        for gone in (False, True):
            with self.subTest(terminal_gone=gone):
                row = self.card(self.create('ledger-' + str(gone)))
                self.answer(row)
                self.native.lost = True
                first = self.service.deliver(row['id'])
                self.native.lost = False
                self.assertEqual(first['state'], 'unknown')
                self.assertIn('attempted_at', first['delivery'])
                self.now = first['delivery']['next_check_at']
                before = len(self.native.calls)
                original = self.native.orca
                def orca(*args, **kw):
                    if gone and args[:2] == ('terminal', 'show'):
                        self.fail('Ledger proof must not require a live recipient')
                    return original(*args, **kw)
                with patch.object(self.native, 'orca', side_effect=orca):
                    after = self.service.deliver(row['id'])
                self.assertEqual(after['state'], 'delivered')
                self.assertEqual(after['delivery']['receipt'],
                                 {'request_id': row['delivery']['retry_id'], 'stage': 'mailbox_delivered', 'message': 'msg_answer', 'to': 'run:run_asker'})
                self.assertEqual([args[:2] for args, kw in self.native.calls[before:]],
                                 [('orchestration', 'request-show')])
                self.assertEqual(after['delivery']['retry_id'], first['delivery']['retry_id'])
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, kw in self.native.calls), 2)

    def test_C2_unproved_attempt_keeps_earlier_detail_and_verifies_before_any_resend(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        first = self.service.deliver(row['id'])
        reason = first['delivery']['detail']
        self.assertIn('mail delivery is unproved', reason)
        original = self.native.orca
        for failure in ({'ok': False, 'error': {'code': 'terminal_not_found'}}, OSError('synthetic read failure')):
            with self.subTest(failure=failure):
                before = len(self.native.calls)
                def orca(*args, **kw):
                    if args[:2] == ('orchestration', 'request-show'):
                        self.native.calls.append((args, kw))
                        if isinstance(failure, Exception):
                            raise failure
                        return failure
                    return original(*args, **kw)
                with patch.object(self.native, 'orca', side_effect=orca):
                    pending = self.service.deliver(row['id'])
                self.assertEqual(pending['state'], 'unknown')
                self.assertEqual(pending['delivery']['detail'], reason)
                self.assertFalse(pending['delivery'].get('final'))
                self.assertEqual([args[:2] for args, kw in self.native.calls[before:]],
                                 [('orchestration', 'request-show')])
        # Once readable, mailbox proof uses the original native retry identity.
        self.native.stage = 'turn_started'
        delivered = self.service.deliver(row['id'])
        self.assertEqual(delivered['state'], 'delivered')
        sends = [args for args, kw in self.native.calls if args[:2] == ('orchestration', 'send')]
        self.assertEqual(len(sends), 1)
        self.assertEqual([args[-1] for args in sends], [row['delivery']['retry_id']])
        # #183: the recorded body retains its exact bytes under that one retry id.
        texts = [args[args.index('--body') + 1] for args in sends]
        self.assertEqual(texts[0], self.native.bodies[row['delivery']['retry_id']])
        self.assertTrue(texts[0].startswith('CE owner answer for ' + row['id'] + ' / '), texts[0][:60])

    def test_C2_ledger_proof_still_requires_every_recorded_binding(self):
        for changed in ('request', 'method', 'handle', 'incarnation'):
            with self.subTest(changed=changed):
                row = self.card(self.create('binding-' + changed))
                self.answer(row)
                self.native.lost = True
                self.legacy_attempt(row)
                self.native.lost = False
                saved = self.native.ledger[row['delivery']['retry_id']]
                if changed == 'request':
                    saved['requestId'] = 'another-request'
                elif changed == 'method':
                    saved['method'] = 'another-method'
                elif changed == 'handle':
                    saved['receipt']['send']['handle'] = 'another-terminal'
                else:
                    saved['receipt']['send']['prompt']['processIncarnation'] = 'another-incarnation'
                with patch.object(q, 'verify_sender', side_effect=AssertionError('no resend allowed')):
                    after = self.service.deliver(row['id'])
                self.assertEqual(after['state'], 'unknown')
                self.assertTrue(after['delivery']['final'])
                self.assertIn('binding is unproved', after['delivery']['detail'])
        self.assertEqual(sum(args[:2] == ('terminal', 'send') for args, kw in self.native.calls), 4)

    def test_input_accepted_is_not_delivery_and_exact_asker_ack_is_required(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        self.assertEqual(self.service.deliver(row['id'])['state'], 'unknown')
        for fields in ({'retry_id': 'another-id'}, {'id': 'oq-' + '0' * 24}):
            req = {'v': 1, 'op': 'owner.ack', 'id': row['id'], 'retry_id': row['delivery']['retry_id'],
                   'sender': ATTRIBUTION, **fields}
            with self.assertRaises((q.Refused, FileNotFoundError)):
                self.service.internal(req, WHO, Peer())
        result = self.service.internal({'v': 1, 'op': 'owner.ack', 'id': row['id'],
                                       'retry_id': row['delivery']['retry_id'], 'sender': ATTRIBUTION}, WHO, Peer())
        self.assertEqual(result['request']['delivery']['receipt']['stage'], 'asker_acknowledged')

    def test_replaced_incarnation_or_disappearing_ledger_does_not_send_again(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        self.service.deliver(row['id'])
        self.native.ledger.clear()
        self.assertEqual(self.service.deliver(row['id'])['state'], 'unknown')
        self.native.sender['incarnationId'] = 'replacement'
        self.service.deliver(row['id'])
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, kw in self.native.calls), 1)

    def test_stop_and_later_resume_do_not_revive_an_old_answer_delivery(self):
        row = self.card(self.create(epoch=2))
        self.answer(row)
        self.admin.state = lambda: {'setup': True, 'mode': 'stopped', 'epoch': 3}
        self.assertEqual(self.service.deliver(row['id'])['state'], 'superseded')
        self.assertEqual(self.native.calls, [])
        self.admin.state = lambda: {'setup': True, 'mode': 'normal', 'epoch': 3}
        self.assertEqual(self.service.deliver(row['id'])['state'], 'superseded')
        self.assertEqual(self.native.calls, [])
        self.assertNotIn('attempted_at', self.requests.get(row['id'])['delivery'])

    def test_N2_unreadable_terminal_before_send_keeps_the_answer_deliverable(self):
        failures = [dict(ok=False, error={'code': 'runtime_timeout'}),
                    dict(ok=True, result={'terminal': dict(SENDER, connected=False)}),
                    dict(ok=True, result={'terminal': {'handle': HANDLE}}),
                    dict(ok=True, result={'terminal': dict(SENDER, connected=True, worktreePath=None)}),
                    dict(ok=True, result={'terminal': dict(SENDER, connected=True, incarnationId={'unreadable': True})}),
                    OSError('synthetic read failure')]
        for index, failure in enumerate(failures):
            with self.subTest(failure=index):
                row = self.card(self.create('read-' + str(index)))
                self.answer(row)
                with patch.object(self.native, 'orca', side_effect=[failure]):
                    pending = self.service.deliver(row['id'])
                self.assertEqual(pending['state'], 'answered')
                self.assertNotIn('attempted_at', pending['delivery'])
                self.assertFalse(pending['delivery'].get('final'))
                self.assertIsNone(pending['delivery']['receipt'])
                self.assertFalse(q.delivery_due(pending, self.now))
                self.now = pending['delivery']['next_check_at']
                self.assertTrue(q.delivery_due(pending, self.now))
                delivered = self.service.deliver(row['id'])
                self.assertEqual(delivered['state'], 'delivered')
                self.assertEqual(delivered['delivery']['retry_id'], row['delivery']['retry_id'])
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, kw in self.native.calls), len(failures))

    def test_B2_unreadable_recipient_keeps_last_reason_without_finalizing(self):
        row = self.card(self.create())
        self.answer(row)
        gone = {'ok': False, 'error': {'code': 'terminal_not_found', 'message': 'no such terminal'}}
        gaps = []
        with patch.object(self.native, 'orca', return_value=gone):
            for _ in range(12):
                pending = self.service.deliver(row['id'])
                gaps.append(pending['delivery']['next_check_at'] - self.now)
                self.now = pending['delivery']['next_check_at']
        self.assertEqual(pending['state'], 'answered')
        self.assertFalse(pending['delivery'].get('final'))
        self.assertIn('readable recipient identity', pending['delivery']['detail'])
        self.assertEqual(gaps[-6:], [900] * 6)
        self.assertTrue(q.delivery_due(pending, self.now))
        self.assertEqual(self.requests.compact(self.now + 365 * 86400), 0)
        for orphan in ({'connected': False}, {'orphaned': True}):
            with self.subTest(orphan=orphan):
                shown = {'ok': True, 'result': {'terminal': dict(dict(SENDER, connected=True, orphaned=False), **orphan)}}
                with patch.object(self.native, 'orca', return_value=shown):
                    pending = self.service.deliver(row['id'])
                self.assertEqual(pending['state'], 'answered')
                self.assertIn('live local agent pane', pending['delivery']['detail'])
                self.assertFalse(pending['delivery'].get('final'))
                self.assertNotIn('attempted_at', pending['delivery'])

    def test_C1_needs_you_exposes_latest_reason_and_keeps_resolution_bound_to_asker(self):
        row = self.card(self.create())
        self.answer(row)
        gone = {'ok': False, 'error': {'code': 'terminal_not_found', 'message': 'no such terminal'}}
        with patch.object(self.native, 'orca', return_value=gone):
            pending = self.service.deliver(row['id'])
        self.assertIn('readable recipient identity', pending['delivery']['detail'])
        for state, reason in (('answered', pending['delivery']['detail']),
                              ('unknown', 'answer recorded; native turn start is unproved')):
            with self.subTest(state=state):
                self.requests.settle(row['id'], state, detail=reason)
                listed = q.needs_you(self.requests.rows())
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]['detail'], reason)
        self.native.sender = dict(SENDER, handle='term_other-native', incarnationId='other-incarnation')
        with self.assertRaisesRegex(q.Refused, 'recorded native sender'):
            self.service.internal({'v': 1, 'op': 'owner.close', 'id': row['id'],
                'sender': {'handle': 'term_other-native', 'pane': 'native-tab:native-leaf'}}, WHO, Peer())

    def test_N2_proved_identity_change_before_send_is_superseded_not_unknown(self):
        for field, value in (('handle', 'term_replacement'), ('incarnationId', 'replacement'),
                             ('worktreePath', '/home/j3w1/worktrees/fixture/other'),
                             ('executionHostId', 'remote'), ('agentIdentity', 'claude')):
            with self.subTest(field=field):
                row = self.card(self.create('identity-' + field))
                self.answer(row)
                self.native.sender = dict(SENDER, **{field: value})
                final = self.service.deliver(row['id'])
                self.assertEqual(final['state'], 'superseded')
                self.assertIn('nothing', final['delivery']['detail'])
                self.assertTrue(final['delivery']['final'])
                self.assertNotIn('attempted_at', final['delivery'])
                self.assertFalse(q.delivery_due(final, self.now + 7 * 86400))
                self.native.sender = dict(SENDER)
                self.assertEqual(self.service.deliver(row['id'])['state'], 'superseded')
        self.assertFalse([args for args, kw in self.native.calls if args[:2] == ('terminal', 'send')])

    def test_same_card_tap_update_id_is_idempotent_if_receipt_date_changes(self):
        row = self.card(self.create())
        mid = row['card']['message_id']
        source = {'kind': 'telegram', 'update_id': 100, 'message_id': mid, 'date': self.now}
        armed = self.requests.card_followup(nonce=row['card']['nonce'], message_id=mid, owner=OWNER,
                                            source=source, action='q')
        replay = self.requests.card_followup(nonce=row['card']['nonce'], message_id=mid, owner=OWNER,
                                             source={**source, 'date': self.now + 30}, action='q')
        self.assertEqual(replay, armed)

    def test_retirement_digest_ignores_the_edit_view_but_keeps_the_tap_binding(self):
        row = self.card(self.create())
        source = {'kind': 'telegram', 'update_id': 100, 'message_id': row['card']['message_id'], 'date': self.now}
        armed = self.requests.card_followup(nonce=row['card']['nonce'], message_id=source['message_id'],
                                            owner=OWNER, source=source, action='c')
        original = self.requests.retirement_row_digest(armed)
        refreshed = self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': row['id'], 'state': 'open',
                                           'view': q.card_view(armed)}, {'kind': 'relay'})['request']
        self.assertEqual(refreshed['card']['followup'], armed['card']['followup'])
        self.assertEqual(self.requests.retirement_row_digest(refreshed), original)
        back = self.requests.card_followup(nonce=row['card']['nonce'], message_id=source['message_id'], owner=OWNER,
                                           source={**source, 'update_id': 101}, action='b')
        self.assertNotEqual(self.requests.retirement_row_digest(back), original)

    def test_A3_cardless_retirements_compact_but_uncertain_card_sends_do_not(self):
        epoch = self.create('old-epoch', epoch=2)
        self.requests.retire_epoch(4)
        closed = self.create('closed')
        self.requests.retire(closed['id'], 'closed')
        expired = self.create('expired', expires_at=self.now + 60)
        self.now += 61
        self.requests.expire()
        uncertain = self.create('uncertain-card')
        self.requests.claim_card(uncertain['id'])
        self.requests.bind_card(uncertain['id'], nonce=uncertain['card']['nonce'], status='unknown')
        self.requests.retire(uncertain['id'], 'closed')
        sent = self.card(self.create('visible-card'))
        self.requests.retire(sent['id'], 'closed')
        cards = self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests']
        self.assertEqual({r['id'] for r in cards}, {sent['id'], uncertain['id']})
        for row, state in ((epoch, 'superseded'), (closed, 'closed'), (expired, 'expired')):
            saved = self.requests.get(row['id'])
            self.assertEqual(saved['card']['edited_state'], state)
            self.assertEqual(saved['card']['edit_status'], 'not_sent')
        self.assertEqual(self.requests.compact(self.now + 1), 3)
        self.assertIsNone(self.requests.get(epoch['id'])['question'])
        self.assertNotIn('compacted_at', self.requests.get(uncertain['id']))
        self.assertNotIn('compacted_at', self.requests.get(sent['id']))

    def test_F4_moved_pane_keeps_delivery_acknowledgment_and_direct_resolution_bound(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.sender.update(tabId='moved-tab', leafId='moved-leaf')
        self.native.stage = 'input_accepted'
        self.assertEqual(self.service.deliver(row['id'])['state'], 'unknown')
        sends = [args for args, kw in self.native.calls if args[:2] == ('orchestration', 'send')]
        self.assertEqual(len(sends), 1)
        result = self.service.internal({'v': 1, 'op': 'owner.ack', 'id': row['id'],
            'retry_id': row['delivery']['retry_id'], 'sender': ATTRIBUTION}, WHO, Peer())
        self.assertEqual(result['request']['state'], 'delivered')
        other = self.create('direct')
        closed = self.service.internal({'v': 1, 'op': 'owner.close', 'id': other['id'],
                                       'sender': ATTRIBUTION}, WHO, Peer())
        self.assertEqual(closed['request']['state'], 'closed')

    def test_retire_epoch_uses_strictly_older_comparison_and_locked_authoritative_epoch(self):
        # a32.2: A stale retire_epoch sweep must never retire a card from a newer administration epoch,
        # including when store epoch advances mid-sweep; ordinary and spent receipts stay intact.
        self.store.set_mode('stopped', by='fixture', reason='stop 1')
        self.store.set_mode('normal', by='fixture', reason='resume 1')
        self.assertEqual(self.store.state()['epoch'], 3)
        old_open = self.create('old-open', epoch=1)
        cur_open = self.create('cur-open', epoch=3)
        old_delivered = self.card(self.create('old-delivered', epoch=1))
        self.answer(old_delivered)
        self.requests.settle(old_delivered['id'], 'delivered', receipt={'stage': 'mailbox_delivered'}, final=True)

        # Stale sweep from epoch 1 or 2 must never touch epoch 3 (nor retire anything while live epoch is 3).
        self.requests.retire_epoch(1)
        self.requests.retire_epoch(2)
        self.assertEqual(self.requests.get(cur_open['id'])['state'], 'open')
        self.assertEqual(self.requests.get(old_open['id'])['state'], 'open')
        self.assertEqual(self.requests.get(old_delivered['id'])['state'], 'delivered')

        # Mid-sweep epoch advance before locked update aborts retirement under Store.lock.
        orig_update = self.requests.update
        bumped = {'done': False}

        def advance_before_update(ident, change):
            if not bumped['done']:
                bumped['done'] = True
                self.store.bump_epoch(by='fixture', reason='concurrent resume')
            return orig_update(ident, change)

        with patch.object(self.requests, 'update', side_effect=advance_before_update):
            self.requests.retire_epoch(3)
        self.assertTrue(bumped['done'])
        self.assertEqual(self.store.state()['epoch'], 4)
        self.assertEqual(self.requests.get(old_open['id'])['state'], 'open')
        self.assertEqual(self.requests.get(cur_open['id'])['state'], 'open')

        # Authoritative epoch 4 sweep retires both older open rows while preserving newer-epoch row and delivered receipt.
        newer_open = self.create('newer-open', epoch=4)
        self.requests.retire_epoch(4)
        self.assertEqual(self.requests.get(old_open['id'])['state'], 'superseded')
        self.assertEqual(self.requests.get(cur_open['id'])['state'], 'superseded')
        self.assertEqual(self.requests.get(newer_open['id'])['state'], 'open')
        self.assertEqual(self.requests.get(old_delivered['id'])['state'], 'delivered')

    def test_owner_card_edited_requires_exact_view_when_card_view_is_present_and_keeps_viewless_for_ordinary(self):
        # a32.3: When card_view is non-None (followup or ship confirm), view-less or stale-view acks do not
        # advance edit receipts; ordinary cards (card_view is None) retain view-less API compatibility.
        ordinary = self.card(self.create('ordinary-compat'))
        self.requests.retire(ordinary['id'], 'closed')
        self.assertIsNone(q.card_view(self.requests.get(ordinary['id'])))
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': ordinary['id'], 'state': 'closed'},
                              {'kind': 'relay'})
        self.assertEqual(self.requests.get(ordinary['id'])['card'].get('edited_state'), 'closed')

        followup = self.card(self.create('followup-view'))
        mid = followup['card']['message_id']
        source = {'kind': 'telegram', 'update_id': 200, 'message_id': mid, 'date': self.now}
        armed = self.requests.card_followup(nonce=followup['card']['nonce'], message_id=mid, owner=OWNER,
                                            source=source, action='q')
        expected_view = q.card_view(armed)
        self.assertEqual(expected_view, [200, None])
        # View-less and mismatched-view acks are ignored.
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': followup['id'], 'state': 'open'},
                              {'kind': 'relay'})
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': followup['id'], 'state': 'open',
                               'view': [199, None]}, {'kind': 'relay'})
        self.assertNotIn('edited_state', self.requests.get(followup['id'])['card'])
        # Exact view ack advances receipt.
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': followup['id'], 'state': 'open',
                               'view': expected_view}, {'kind': 'relay'})
        self.assertEqual((self.requests.get(followup['id'])['card'].get('edited_state'),
                          self.requests.get(followup['id'])['card'].get('edited_view')), ('open', expected_view))

    def test_ship_card_answer_rechecks_mode_and_exact_epoch_under_lock_without_changing_ordinary_questions(self):
        # a36.4 (6): owner.answer rechecks current administration mode and exact ship card epoch inside
        # the locked mutation before any ship receipt is written, rejecting obsolete taps when Stop (or
        # Stop + Resume) intervenes after card lookup, while leaving ordinary questions unchanged.
        import om_decisions as decisions
        cand, base = 'a' * 40, 'b' * 40

        def make_ship(ref):
            ep = self.store.state()['epoch']
            decision = {
                'type': 'confirm', 'capability': decisions.SHIP_CAPABILITY,
                'args': {'sha': cand}, 'effect': decisions.confirm_row(decisions.SHIP_CAPABILITY, {'sha': cand})[1],
                'reason': 'Ship release after verification.',
                'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir',
                             'terminal': SENDER['handle'], 'worktree': '/home/j3w1/dev/os'},
                'binding': {'repo': decisions.SHIP_REPO, 'candidate': cand, 'base': base},
            }
            row = self.requests.create(
                thread=THREAD, source={'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER},
                reference=ref, question=decisions.render(decision), options=decisions.SHIP_OPTIONS,
                expires_in_s=decisions.SHIP_TAP_SECONDS, epoch=ep, decision=decision)
            return self.card(row, mid=310 if ref.endswith('stop') else 311)

        for case, also_resume in (('stop_after_lookup', False), ('stop_and_resume_after_lookup', True)):
            with self.subTest(case=case):
                if self.store.state().get('mode') != 'normal':
                    self.store.set_mode('normal', by='fixture', reason='reset ' + case)
                row = make_ship('ship-' + case)
                mid = row['card']['message_id']
                orig_update = self.service.requests.update
                raced = {'fired': False}

                def intervene_before_decide(ident, change, _orig=orig_update, _id=row['id'],
                                            _flag=raced, _resume=also_resume):
                    if not _flag['fired'] and ident == _id and getattr(change, '__name__', '') == 'decide':
                        _flag['fired'] = True
                        self.store.set_mode('stopped', by='fixture', reason='stop after lookup ' + case)
                        if _resume:
                            self.store.set_mode('normal', by='fixture', reason='resume after lookup ' + case)
                    return _orig(ident, change)

                with patch('om_admin.owner_telegram_id', return_value=str(OWNER)), \
                        patch.object(self.service.requests, 'update', side_effect=intervene_before_decide), \
                        self.assertRaises(q.Refused):
                    self.service.internal({
                        'v': 1, 'op': 'owner.answer', 'nonce': row['card']['nonce'],
                        'message_id': mid, 'owner': OWNER, 'chat': OWNER, 'option': 0,
                        'source': {'kind': 'telegram', 'update_id': 501, 'message_id': mid, 'date': NOW},
                    }, {'kind': 'relay'})
                self.assertTrue(raced['fired'])
                saved = self.requests.get(row['id'])
                self.assertEqual((saved['state'], saved['answer'], saved.get('answer_source'), saved.get('answered_at')),
                                 ('open', None, None, None))
                self.assertNotIn('decision_receipt', saved)
                self.assertNotIn('answer_option', saved)

        if self.store.state().get('mode') != 'normal':
            self.store.set_mode('normal', by='fixture', reason='reset ordinary')
        # Ordinary questions are unchanged by the ship-only locked check.
        ordinary = self.card(self.create('ordinary-answer-unchanged', epoch=None), mid=312)
        answered = self.requests.answer(
            nonce=ordinary['card']['nonce'], message_id=312, owner=OWNER, chat=OWNER, option=0,
            source={'kind': 'telegram', 'update_id': 502, 'message_id': 312, 'date': NOW})
        self.assertEqual((answered['state'], answered['answer']), ('answered', 'Local'))

    def test_owner_card_edited_refuses_correction_sending_and_corrected_for_ship_cards_only(self):
        # a36/a37 (3): owner.card.edited refuses fallback correction statuses on ship cards while keeping
        # ordinary card fallback statuses and ship card edited/failed/unknown receipts intact.
        import om_decisions as decisions
        cand, base = 'c' * 40, 'd' * 40
        decision = {
            'type': 'confirm', 'capability': decisions.SHIP_CAPABILITY,
            'args': {'sha': cand}, 'effect': decisions.confirm_row(decisions.SHIP_CAPABILITY, {'sha': cand})[1],
            'reason': 'Ship release edit guard.',
            'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir',
                         'terminal': SENDER['handle'], 'worktree': '/home/j3w1/dev/os'},
            'binding': {'repo': decisions.SHIP_REPO, 'candidate': cand, 'base': base},
        }
        ship = self.card(self.requests.create(
            thread=THREAD, source={'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER},
            reference='ship-edit-guard', question=decisions.render(decision), options=decisions.SHIP_OPTIONS,
            expires_in_s=decisions.SHIP_TAP_SECONDS, epoch=self.store.state()['epoch'], decision=decision), mid=320)
        self.requests.answer(
            nonce=ship['card']['nonce'], message_id=320, owner=OWNER, chat=OWNER, option=0,
            source={'kind': 'telegram', 'update_id': 520, 'message_id': 320, 'date': NOW})
        view = q.card_view(self.requests.get(ship['id']), now=self.now)
        self.assertEqual(view, ['approved', None])

        for bad_status in ('correction_sending', 'corrected'):
            with self.subTest(bad_status=bad_status), self.assertRaises(q.Refused):
                self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': ship['id'],
                                       'state': 'answered', 'view': view, 'status': bad_status}, {'kind': 'relay'})
        self.assertNotIn('edited_state', self.requests.get(ship['id'])['card'])

        # Failed receipt on current view still records normally without fallback reply.
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': ship['id'],
                               'state': 'answered', 'view': view, 'status': 'failed'}, {'kind': 'relay'})
        self.assertEqual((self.requests.get(ship['id'])['card'].get('edited_state'),
                          self.requests.get(ship['id'])['card'].get('edited_view'),
                          self.requests.get(ship['id'])['card'].get('edit_status')),
                         ('answered', view, 'failed'))

        # Ordinary cards still accept correction_sending and corrected unchanged.
        ordinary = self.card(self.create('ordinary-correction-ok'), mid=321)
        self.requests.retire(ordinary['id'], 'closed')
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': ordinary['id'],
                               'state': 'closed', 'status': 'correction_sending'}, {'kind': 'relay'})
        self.assertEqual(self.requests.get(ordinary['id'])['card'].get('edit_status'), 'correction_sending')
        self.service.internal({'v': 1, 'op': 'owner.card.edited', 'id': ordinary['id'],
                               'state': 'closed', 'status': 'corrected'}, {'kind': 'relay'})
        self.assertEqual(self.requests.get(ordinary['id'])['card'].get('edit_status'), 'corrected')

    def test_F4_movement_does_not_allow_a_replacement_agent_or_worktree_to_acknowledge(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        self.service.deliver(row['id'])
        for key, value in (('incarnationId', 'replacement'), ('worktreePath', '/home/j3w1/worktrees/fixture/other'),
                           ('executionHostId', 'remote'), ('agentIdentity', 'claude')):
            self.native.sender = dict(SENDER, tabId='moved', leafId='moved', **{key: value})
            with self.subTest(key=key), self.assertRaises(q.Refused):
                self.service.internal({'v': 1, 'op': 'owner.ack', 'id': row['id'],
                    'retry_id': row['delivery']['retry_id'], 'sender': ATTRIBUTION}, WHO, Peer())

    def test_F9_old_epoch_card_is_retired_before_answer_and_is_never_an_unknown_send(self):
        row = self.card(self.create(epoch=2))
        self.admin.state = lambda: {'setup': True, 'mode': 'normal', 'epoch': 3}
        with patch('om_admin.owner_telegram_id', return_value=str(OWNER)), self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.answer', 'nonce': row['card']['nonce'],
                'message_id': 10, 'owner': OWNER, 'chat': OWNER, 'option': 0,
                'source': {'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW}}, {'kind': 'relay'})
        saved = self.requests.get(row['id'])
        self.assertEqual(saved['state'], 'superseded')
        self.assertIsNone(saved['answer'])
        self.assertNotIn('attempted_at', saved['delivery'])
        self.assertEqual(self.native.calls, [])

    def test_F9_attempted_delivery_stays_unknown_across_stop_and_resume(self):
        row = self.card(self.create(epoch=2))
        self.answer(row)
        self.admin.state = lambda: {'setup': True, 'mode': 'normal', 'epoch': 2}
        self.native.stage = 'input_accepted'
        self.service.deliver(row['id'])
        self.admin.state = lambda: {'setup': True, 'mode': 'normal', 'epoch': 3}
        saved = self.service.deliver(row['id'])
        self.assertEqual(saved['state'], 'unknown')
        self.assertTrue(saved['delivery']['final'])
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, kw in self.native.calls), 1)

    def test_F9_stop_between_intent_and_dispatch_is_certainly_not_sent(self):
        row = self.card(self.create(epoch=2))
        self.answer(row)
        self.admin.state = lambda: {'setup': True, 'mode': 'normal', 'epoch': 2}
        update = self.service.requests.update
        def stop_after_intent(ident, change):
            result = update(ident, change)
            if result['delivery'].get('attempted_at'):
                self.admin.state = lambda: {'setup': True, 'mode': 'stopped', 'epoch': 3}
            return result
        with patch.object(self.service.requests, 'update', side_effect=stop_after_intent):
            saved = self.service.deliver(row['id'])
        self.assertEqual(saved['state'], 'superseded')
        self.assertNotIn('attempted_at', saved['delivery'])
        self.assertFalse([args for args, kw in self.native.calls if args[:2] == ('terminal', 'send')])

    def test_F13_unknown_final_stops_native_checks_and_identical_updates_do_not_write(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        self.assertEqual(self.service.deliver(row['id'])['state'], 'unknown')
        self.native.ledger[row['delivery']['retry_id']] = {'state': 'completed', 'missing_mail': True}
        final = self.service.deliver(row['id'])
        self.assertEqual(final['state'], 'unknown')
        self.assertTrue(final['delivery']['final'])
        before = list(self.native.calls)
        with patch.object(q.st, 'write_atomic', wraps=q.st.write_atomic) as write:
            self.service.deliver(row['id'])
            self.requests.settle(row['id'], 'unknown', final=True, detail=final['delivery']['detail'])
            write.assert_not_called()
        self.assertEqual(self.native.calls, before)
        self.assertFalse(q.delivery_due(final, NOW + 86400))

    def test_F13_unproved_delivery_backs_off_without_changing_retry_identity(self):
        row = self.card(self.create())
        self.answer(row)
        self.native.stage = 'input_accepted'
        pending = self.service.deliver(row['id'])
        self.assertFalse(q.delivery_due(pending, NOW))
        self.assertTrue(q.delivery_due(pending, pending['delivery']['next_check_at']))
        self.assertEqual(pending['delivery']['retry_id'], row['delivery']['retry_id'])
        self.now = pending['delivery']['next_check_at']
        later = self.service.deliver(row['id'])
        self.assertGreater(later['delivery']['next_check_at'] - self.now, pending['delivery']['next_check_at'] - NOW)
        self.assertEqual({args[-1] for args, kw in self.native.calls if args[:2] == ('orchestration', 'send')},
                         {row['delivery']['retry_id']})

    def test_F19_telegram_source_allows_only_the_documented_clock_skew(self):
        with patch('om_admin.owner_telegram_id', return_value=str(OWNER)):
            for delta in (-61, -60, -1, 0, 86400, 86401):
                row = self.card(self.create('clock-' + str(delta)))
                req = {'v': 1, 'op': 'owner.answer', 'nonce': row['card']['nonce'], 'message_id': 10,
                       'owner': OWNER, 'chat': OWNER, 'option': 0,
                       'source': {'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW - delta}}
                with self.subTest(delta=delta):
                    if -60 <= delta <= 86400:
                        self.assertTrue(self.service.internal(req, {'kind': 'relay'})['ok'])
                    else:
                        with self.assertRaises(q.Refused):
                            self.service.internal(req, {'kind': 'relay'})
                        self.assertIsNone(self.requests.get(row['id'])['answer'])

    def test_every_unrelated_admin_or_protected_operation_is_denied_on_question_ingress(self):
        for op in ('relay.command', 'pm.input.deliver', 'peer.classify', 'owner.answer', 'owner.card.bind'):
            with self.subTest(op=op), self.assertRaises(q.Refused):
                self.service.internal({'v': 1, 'op': op}, WHO, Peer())

    def test_direct_resolution_requires_the_same_native_sender(self):
        row = self.create()
        result = self.service.internal({'v': 1, 'op': 'owner.close', 'id': row['id'], 'sender': ATTRIBUTION}, WHO, Peer())
        self.assertEqual(result['request']['state'], 'closed')
        self.native.sender['incarnationId'] = 'replacement'
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.close', 'id': row['id'], 'sender': ATTRIBUTION}, WHO, Peer())

    def test_verified_role_successor_needs_the_exact_asking_slot_exit(self):
        from om_roles_thin import RoleRecords, placement

        place = placement('lead', 'fixture')
        old = dict(SENDER, worktreePath=place['worktree'])
        row = self.requests.create(thread=dict(THREAD, task='lead'), source={'kind': 'orca', 'observed': old},
                                   reference='old-lead-question', question='Which fixture?')
        self.native.sender.update(handle='term_successor', incarnationId='inc-successor',
                                  worktreePath=place['worktree'])
        req = {'v': 1, 'op': 'owner.close', 'id': row['id'], 'sender': dict(ATTRIBUTION, handle='term_successor')}
        role = dict(place, terminal='term_successor', run='run_lead', incarnation='inc-successor',
                    state='running', host='local', route_observation=self.now)
        binding = {'runtime': {'terminal': role['terminal'], 'incarnation': role['incarnation']}}
        with patch.object(RoleRecords, 'get', return_value=role), patch.object(RoleRecords, 'get_locked', return_value=role) as latest, \
             patch('om_admin_callers.recipient_binding', return_value=binding), patch('om_admin_callers._native_check'), \
             patch.object(q, 'answer_run', return_value='run_lead'), \
             patch('om_roles_thin.slot_exited', return_value=False) as exited:
            with self.assertRaises(q.Refused):
                self.service.internal(req, WHO, Peer())
            self.assertEqual(self.requests.get(row['id']), row)
            exited.return_value = True
            latest.return_value = dict(role, last_code='native_identity_unknown', route_observation=None)
            with self.assertRaises(q.Refused):
                self.service.internal(req, WHO, Peer())
            self.assertEqual(self.requests.get(row['id']), row)
            latest.return_value = role
            found = self.service.internal(req, WHO, Peer())['request']
        self.assertEqual(found['state'], 'superseded')
        self.assertEqual(found['role_retirement']['run'], 'run_lead')
        self.assertEqual(found['role_retirement']['incarnation'], 'inc-successor')
        self.assertEqual(found['source'], row['source'])
        self.assertIsNone(found['answer'])

    def test_bulk_retirement_still_selects_recovery_notices_without_proved_delivery(self):
        reference = 'orca-resume:' + 'a' * 64
        thread = {'project': 'os', 'task': 'Orca recovery', 'route': 'admin'}
        sent = self.requests.create(thread=thread, source={'kind': 'ce'}, kind='notice',
                                    reference=reference, question='Orca recovery: 0 resumed, 0 adopted.')
        self.requests.update(sent['id'], lambda row: row['delivery'].update(
            final=True, receipt={'telegram_message': 42},
            orca_recovery={'state': 'sent', 'reference': reference, 'native_returned': True}))
        unknown = self.requests.create(thread=thread, source={'kind': 'ce'}, kind='notice',
                                       reference='orca-resume:' + 'b' * 64, question='Other recovery report.')
        self.requests.update(unknown['id'], lambda row: row.update(state='unknown'))

        # Narrow exclusions on delivered recovery rows: options, non-unsent card, silent, follow-up, foreign, settled.
        def delivered_variant(hex_char, *, mutate=None, **create_kwargs):
            ref = 'orca-resume:' + hex_char * 64
            row = self.requests.create(thread=thread, source={'kind': 'ce'}, kind='notice',
                                       reference=ref, question='Variant recovery report.', **create_kwargs)
            def apply_delivery(r):
                r['delivery'].update(
                    final=True, receipt={'telegram_message': 43},
                    orca_recovery={'state': 'sent', 'reference': ref, 'native_returned': True})
                if mutate:
                    mutate(r)
            return self.requests.update(row['id'], apply_delivery)

        excluded = [
            delivered_variant('c', options=['Yes', 'No']),
            delivered_variant('d', mutate=lambda r: r['card'].update(status='sent', message_id=99)),
            delivered_variant('e', silent=True),
            delivered_variant('f', mutate=lambda r: r.update(followup_of='oq-' + '0' * 24)),
            delivered_variant('1', mutate=lambda r: r.update(source={'kind': 'orca'})),
            delivered_variant('2', mutate=lambda r: r.update(state='delivered')),
        ]

        before = {row['id']: row for row in self.requests.rows()}
        self.assertEqual(q.needs_you(before.values()), [])
        expected_ids = sorted([sent['id'], unknown['id']])
        planned, expected = self.requests.retire_notices()
        self.assertEqual([row['id'] for row in planned], expected_ids)
        self.assertEqual(planned, [before[ident] for ident in expected_ids])
        self.assertEqual(expected, st.digest([[ident, before[ident]['revision']] for ident in expected_ids]))
        self.assertEqual({row['id']: row for row in self.requests.rows()}, before)

        def owner_guard():
            return {'purpose': 'owner-request-retirement',
                    'scope': st.digest(['owner-notices-retirement', expected]),
                    'principal': {'kind': 'owner', 'session': '42', 'tty': '/dev/pts/fixture'},
                    'control': {'epoch': self.store.state()['epoch']}}

        applied, _ = self.requests.retire_notices(expected=expected, owner_guard=owner_guard)
        self.assertEqual([row['id'] for row in applied], expected_ids)
        for row in applied:
            self.assertEqual(row['state'], 'superseded')
            self.assertEqual(row['delivery'], before[row['id']]['delivery'])
        for row in excluded:
            self.assertEqual(self.requests.get(row['id']), before[row['id']])
        with patch.object(self.requests, '_save', side_effect=AssertionError('Exact retry writes nothing')):
            self.assertEqual(self.requests.retire_notices(expected=expected, owner_guard=owner_guard),
                             (applied, expected))

    def test_delivered_route_notice_folds_when_the_verified_route_changed(self):
        from om_roles_thin import RoleRecords
        from om_roles_thin import label

        prior = {'agent': 'codex', 'effort': 'xhigh', 'model': 'old-fixture'}
        current = {'agent': 'claude', 'effort': 'high', 'model': 'fixture'}
        row = self.requests.create(thread={'project': 'fixture', 'task': label('lead', 'fixture'), 'route': 'admin'},
            source={'kind': 'ce', 'role': 'lead', 'requested_route': prior}, kind='notice',
            reference='role-route_mismatch:' + 'b' * 24, question='Route changed.')
        self.requests.update(row['id'], lambda r: r['delivery'].update(
            final=True, attempted_at=self.now, receipt={'telegram_message': 42}))
        self.assertEqual([request['id'] for request in q.needs_you(self.requests.rows())], [row['id']])
        binding = {'state': 'running', 'requested_route': current, 'effective_route': current,
                   'route_observation': self.now}
        with patch.object(RoleRecords, 'get_locked', return_value=binding):
            self.assertEqual(self.requests.settle_notices()['route'], 1)
        ended = self.requests.get(row['id'])
        self.assertEqual(ended['state'], 'superseded')
        self.assertEqual(ended['delivery']['receipt'], {'telegram_message': 42})
        self.assertEqual(q.needs_you([ended]), [])

    def test_retained_role_limit_notice_requires_the_original_role_thread(self):
        thread = {'project': 'os', 'task': 'Director', 'route': 'admin'}
        source = {'kind': 'ce', 'role': 'director'}
        limited = self.requests.create(thread=thread, source=source, kind='notice',
            reference='role-usage_limit:' + 'a' * 24, question='Reset or wait for the usage limit.')
        limited = self.requests.settle(limited['id'], 'unknown', final=True)
        self.assertEqual([row['id'] for row in q.needs_you([limited])], [limited['id']])
        self.assertEqual(q.needs_you([
            dict(limited, thread=dict(thread, task='fixture lead')),
            dict(limited, thread=dict(thread, task='Hermes Director (retired)')),
            dict(limited, source=dict(source, arbitrary=True)),
            dict(limited, reference='role-lead_nonclaude:' + 'a' * 24),
        ]), [])

    def test_needs_you_keeps_historical_owner_report_notices(self):
        # om_roles.owner_report and _send_role_notice at 49cf00d persisted these bindings and delivery states.
        epoch = self.store.state()['epoch']
        legacy_route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'ultra'}
        for role, project, subject in (('supervisor', 'os', 'Director'),
                                       ('lead', 'fixture', 'Lead · fixture')):
            for code in ('route_mismatch', 'usage_limit'):
                route = legacy_route if code == 'usage_limit' else None
                for state, receipt in (('open', {'telegram_message': 42}), ('unknown', None)):
                    with self.subTest(role=role, code=code, state=state):
                        binding = {'terminal': f'term_fixture-{state}', 'incarnation': 'fixture-incarnation',
                                   'run': 'run_fixture', 'boot_id': 'fixture-boot',
                                   'orca_invocation': 'fixture-invocation', 'orca_runtime': 'fixture-runtime'}
                        thread = {'project': project, 'task': subject, 'route': 'admin'}
                        source = {'kind': 'ce', 'role': role, 'requested_route': route}
                        reference = f'role-{code}:' + q.key_of(dict(binding, role=role, project=project))
                        row = self.requests.create(thread=thread, source=source, kind='notice', epoch=epoch,
                            reference=reference, revision=str(epoch), expires_in_s=7 * 86400,
                            question=f'{subject} needs attention for {code}.')
                        self.requests.update(row['id'], lambda r: r.update(state='unknown',
                            delivery=dict(r['delivery'], attempted_at=self.now)))
                        detail = None if receipt else 'Role notice delivery is unknown; no resend.'
                        self.requests.settle(row['id'], state, receipt=receipt, final=True, detail=detail)
                        persisted = self.requests.get(row['id'])
                        self.assertEqual(persisted['delivery']['receipt'], receipt)
                        self.assertEqual([(item['id'], item['state']) for item in q.needs_you([persisted])],
                                         [(row['id'], state)])
                        self.assertEqual(q.needs_you([
                            dict(persisted, thread=dict(thread, project='other')),
                            dict(persisted, thread=dict(thread, route='standalone')),
                            dict(persisted, thread=dict(thread, op='op-000000000159')),
                            dict(persisted, source=dict(source, kind='orca')),
                            dict(persisted, reference=reference + ':suffix'),
                            dict(persisted, silent=True),
                        ]), [])
                        self.requests.settle(row['id'], 'closed')
                        self.assertEqual(q.needs_you(self.requests.rows()), [])

    def test_nonsecret_notice_and_result_owed_survive_without_the_operation(self):
        op = {'id': 'op-000000000159', 'args': {'project': 'fixture'}, 'capability': 'owner.exec', 'state': 'failed'}
        owed = q.record_notice(self.admin, op, 'result_owed', '<b>A disposable fixture failed.</b>')
        notice = q.record_notice(self.admin, op, 'notice', 'The fixture is restarting.')
        question = self.create()
        waiting = {question['id']: 'question', owed['id']: 'result_owed'}
        view = self.service.internal({'v': 1, 'op': 'owner.needs_you'}, {'kind': 'owner-question-view'}, Peer())
        self.assertEqual({r['id']: r['kind'] for r in view['requests']}, waiting)
        self.assertEqual(self.requests.get(notice['id']), notice)
        self.requests.settle(notice['id'], 'unknown', detail='Unproved send.')
        self.assertEqual({r['id']: r['kind'] for r in q.needs_you(self.requests.rows())}, waiting)
        self.requests.settle(notice['id'], 'open', receipt={'telegram_message': 42}, final=True)
        self.assertEqual({r['id']: r['kind'] for r in q.needs_you(self.requests.rows())}, waiting)
        self.requests.settle(notice['id'], 'delivered', receipt={'telegram_message': 42})
        self.assertEqual({r['id']: r['kind'] for r in q.needs_you(self.requests.rows())}, waiting)
        self.assertEqual(self.requests.get(notice['id'])['delivery']['receipt'], {'telegram_message': 42})

    def test_distinct_maintenance_holds_have_distinct_owner_delivery_records(self):
        op = {'id': 'op-000000000159', 'args': {}, 'capability': 'dev.maintenance.conditional', 'state': 'running'}
        first = q.record_notice(self.admin, op, 'result_owed', 'The first durable hold.', reference_key='held:' + '1' * 16)
        again = q.record_notice(self.admin, op, 'result_owed', 'The first durable hold.', reference_key='held:' + '1' * 16)
        second = q.record_notice(self.admin, op, 'result_owed', 'A different durable hold.', reference_key='held:' + '2' * 16)
        self.assertEqual(first['id'], again['id'])
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(first['thread']['op'], op['id'])

    def test_an_admin_notice_thread_keeps_its_hashed_fallbacks(self):
        """#183: an admin thread is hashed whole into the request id, so a notice recorded before the rename and
        the same notice recorded after it are one record."""
        op = {'id': 'op-000000000160', 'args': {}, 'state': 'failed'}
        row = q.record_notice(self.admin, op, 'notice', 'A fixture notice.')
        self.assertEqual((row['thread']['project'], row['thread']['task']), ('CE', 'CE operation'))
        self.assertEqual(q.record_notice(self.admin, op, 'notice', 'A fixture notice.')['id'], row['id'])

    def test_other_options_tap_and_same_card_append_preserves_order_callbacks_content_and_retries(self):
        row = self.card(self.create(reference='append-flow', recommend=0, epoch=1))
        orig_content = row['content']
        orig_binding = q.Requests.retirement_binding(row)
        tap1 = {'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW}
        tap1_id = q.other_options_tap_id(row['id'], 110)
        self.assertRegex(tap1_id, q.IDENT)

        tapped = self.requests.record_other_options_tap(
            nonce=row['card']['nonce'], message_id=10, owner=OWNER, source=tap1, epoch=1,
        )
        pending = tapped['card']['other_options']['pending']
        self.assertEqual((pending['id'], pending['source']), (tap1_id, tap1))
        # Exact replay is idempotent; altered source for same update_id and concurrent newer tap are refused.
        self.assertEqual(
            self.requests.record_other_options_tap(
                nonce=row['card']['nonce'], message_id=10, owner=OWNER, source=tap1, epoch=1,
            )['card']['other_options']['pending']['id'],
            tap1_id,
        )
        with self.assertRaisesRegex(q.Refused, 'different source'):
            self.requests.record_other_options_tap(
                nonce=row['card']['nonce'], message_id=10, owner=OWNER,
                source=dict(tap1, date=NOW + 1), epoch=1,
            )
        with self.assertRaisesRegex(q.Refused, 'already requested'):
            self.requests.record_other_options_tap(
                nonce=row['card']['nonce'], message_id=10, owner=OWNER,
                source=dict(tap1, update_id=111), epoch=1,
            )

        src = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER}
        appended = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='append-flow', question='Which fixture?',
            options=['Canary', 'Production'], recommend=1, tap_update_id=110, revision='1', epoch=1,
        )
        self.assertEqual(appended['id'], row['id'])
        self.assertEqual(appended['card']['nonce'], row['card']['nonce'])
        self.assertEqual(appended['card']['message_id'], 10)
        self.assertEqual(appended['content'], orig_content)
        self.assertEqual(q.Requests.retirement_binding(appended), orig_binding)
        self.assertEqual(appended['state'], 'open')
        self.assertEqual(appended['options'], ['Local', 'Staging', 'Canary', 'Production'])
        self.assertEqual(appended['recommend'], 3)
        self.assertEqual(q.recommendation(appended), (3, 'Asking agent recommends: Production'))
        self.assertIsNone(appended['card']['other_options']['pending'])
        self.assertEqual(len(appended['card']['other_options']['applied']), 1)
        self.assertEqual(appended['card']['other_options']['applied'][0]['id'], tap1_id)
        self.assertEqual(len(self.requests.rows()), 1)

        # Original create/retry identity stays unchanged after append.
        replayed_create = self.create(reference='append-flow', recommend=0, epoch=1)
        self.assertEqual(replayed_create['id'], row['id'])
        self.assertEqual(replayed_create['options'], ['Local', 'Staging', 'Canary', 'Production'])

        # Exact lost retry of append is idempotent; conflicting options or recommendation are refused.
        retried = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='append-flow', question='Which fixture?',
            options=['Canary', 'Production'], recommend=1, tap_update_id=110, revision='1', epoch=1,
        )
        self.assertEqual(retried['options'], ['Local', 'Staging', 'Canary', 'Production'])
        self.assertEqual(retried['recommend'], 3)
        for bad_opts, bad_rec in ((['Canary', 'Other host'], 1), (['Canary', 'Production'], 0)):
            with self.subTest(bad_opts=bad_opts, bad_rec=bad_rec), self.assertRaisesRegex(q.Refused, 'different options'):
                self.requests.append_options(
                    thread=dict(THREAD), source=src, reference='append-flow', question='Which fixture?',
                    options=bad_opts, recommend=bad_rec, tap_update_id=110, revision='1', epoch=1,
                )

        # Replay of applied tap is idempotent; older stale update_id is refused.
        self.requests.record_other_options_tap(
            nonce=row['card']['nonce'], message_id=10, owner=OWNER, source=tap1, epoch=1,
        )
        with self.assertRaisesRegex(q.Refused, 'stale'):
            self.requests.record_other_options_tap(
                nonce=row['card']['nonce'], message_id=10, owner=OWNER,
                source=dict(tap1, update_id=109), epoch=1,
            )

        # Second round on the same message appends after the first round and shifts recommendation.
        tap2 = {'kind': 'telegram', 'update_id': 120, 'message_id': 10, 'date': NOW + 5}
        self.requests.record_other_options_tap(
            nonce=row['card']['nonce'], message_id=10, owner=OWNER, source=tap2, epoch=1,
        )
        round2 = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='append-flow', question='Which fixture?',
            options=['Rollback', 'Wait', 'Dry run'], recommend=0, tap_update_id=120, revision='1', epoch=1,
        )
        self.assertEqual(
            round2['options'],
            ['Local', 'Staging', 'Canary', 'Production', 'Rollback', 'Wait', 'Dry run'],
        )
        self.assertEqual(round2['recommend'], 4)
        self.assertEqual(
            [item['id'] for item in round2['card']['other_options']['applied']],
            [tap1_id, q.other_options_tap_id(row['id'], 120)],
        )

        # Old button callback index 0 still answers the original option text.
        answered_old = self.answer(round2, option=0)
        self.assertEqual(answered_old['answer'], 'Local')

        # Separate card verifies answering a newly appended button index works identically.
        row2 = self.card(self.create(reference='append-new-btn', recommend=0, epoch=1), mid=12)
        self.requests.record_other_options_tap(
            nonce=row2['card']['nonce'], message_id=12, owner=OWNER,
            source={'kind': 'telegram', 'update_id': 130, 'message_id': 12, 'date': NOW}, epoch=1,
        )
        appended2 = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='append-new-btn', question='Which fixture?',
            options=['Canary', 'Production'], recommend=1, tap_update_id=130, revision='1', epoch=1,
        )
        answered_new = self.answer(appended2, option=3, mid=12)
        self.assertEqual(answered_new['answer'], 'Production')

    def test_other_options_delivery_uses_only_the_exact_tap_and_replays_its_first_callback_date(self):
        parent = self.card(self.create(reference='notify-exact', recommend=0, epoch=1), mid=16)
        binding = {'nonce': parent['card']['nonce'], 'message_id': 16, 'owner': OWNER}
        callback = {'kind': 'telegram', 'update_id': 160, 'message_id': 16}
        ident = q.other_options_tap_id(parent['id'], 160)
        with self.assertRaisesRegex(q.Refused, 'not the outstanding'):
            self.requests.other_options_delivery(parent['id'], **binding, tap_update_id=160)
        tapped = self.requests.record_other_options_tap(**binding, source=callback, epoch=1)
        self.now += 90
        restarted = q.Requests(self.store, clock=lambda: self.now)
        self.assertEqual(restarted.record_other_options_tap(**binding, source=callback, epoch=1), tapped)
        with self.assertRaisesRegex(q.Refused, 'different source'):
            restarted.record_other_options_tap(**binding, source=dict(callback, date=self.now), epoch=1)
        with self.assertRaises(q.Refused):
            restarted.record_other_options_tap(**binding, source=dict(callback, date=None), epoch=1)
        for wrong in ({'nonce': 'different'}, {'owner': OWNER + 1}, {'message_id': 17}):
            with self.subTest(wrong=wrong), self.assertRaises(q.Refused):
                restarted.other_options_delivery(parent['id'], **(binding | wrong), tap_update_id=160)
        other = self.card(self.create(reference='notify-other-card', recommend=0, epoch=1), mid=17)
        with self.assertRaisesRegex(q.Refused, 'not the outstanding'):
            restarted.other_options_delivery(other['id'], nonce=other['card']['nonce'],
                                             message_id=17, owner=OWNER, tap_update_id=160)
        with self.assertRaises(FileNotFoundError):
            restarted.get(ident)

        job = restarted.other_options_delivery(parent['id'], **binding, tap_update_id=160)
        self.assertEqual((job['id'], job['followup_of'], job['state'], job['card']['status']),
                         (ident, parent['id'], 'answered', 'not_required'))
        self.assertEqual(job['source'], parent['source'])
        self.assertEqual(job['thread'], parent['thread'])
        self.assertEqual(job['answer_source'], dict(callback, date=NOW))
        self.assertIn('--append-options 160', job['answer'])
        self.assertTrue(q.delivery_due(job, self.now))
        self.assertEqual({row['id'] for row in q.needs_you(restarted.rows())}, {parent['id'], other['id']})
        self.assertEqual(restarted.get(parent['id']), tapped)
        self.assertEqual((tapped['state'], tapped['answer'], tapped['answer_source']), ('open', None, None))
        self.assertEqual(restarted.other_options_delivery(parent['id'], **binding, tap_update_id=160), job)

    def test_other_options_delivery_refuses_consumed_or_superseded_taps_before_creating_jobs(self):
        parent = self.card(self.create(reference='notify-stale', recommend=0, epoch=1), mid=18)
        binding = {'nonce': parent['card']['nonce'], 'message_id': 18, 'owner': OWNER}
        callback = {'kind': 'telegram', 'update_id': 180, 'message_id': 18}
        self.requests.record_other_options_tap(**binding, source=callback, epoch=1)
        self.requests.append_options(
            thread=parent['thread'], source=parent['source'], reference=parent['reference'], question=parent['question'],
            options=['Canary', 'Production'], recommend=0, tap_update_id=180, epoch=1,
        )
        self.requests.record_other_options_tap(**binding, source=dict(callback, update_id=181), epoch=1)
        replay = self.requests.record_other_options_tap(**binding, source=callback, epoch=1)
        self.assertEqual(replay['card']['other_options']['applied'][0]['source'], dict(callback, date=NOW))
        self.assertEqual(replay['card']['other_options']['pending']['source']['update_id'], 181)
        with self.assertRaisesRegex(q.Refused, 'not the outstanding'):
            self.requests.other_options_delivery(parent['id'], **binding, tap_update_id=180)

        # Back can restore the old buttons after a newer legacy action, but does not restore tap 181.
        for action, update_id in (('q', 182), ('b', 183)):
            self.requests.card_followup(**binding, action=action, source=dict(callback, update_id=update_id, date=NOW))
        with self.assertRaisesRegex(q.Refused, 'stale'):
            self.requests.other_options_delivery(parent['id'], **binding, tap_update_id=181)
        with self.assertRaisesRegex(q.Refused, 'stale'):
            self.requests.append_options(
                thread=parent['thread'], source=parent['source'], reference=parent['reference'],
                question=parent['question'], options=['Rollback', 'Wait'], recommend=0, tap_update_id=181, epoch=1,
            )
        self.assertEqual(self.requests.get(parent['id'])['options'], ['Local', 'Staging', 'Canary', 'Production'])
        self.assertEqual([r['id'] for r in self.requests.rows()], [parent['id']])

    def test_other_options_delivery_refuses_answer_retirement_expiry_and_epoch_change_before_job(self):
        for mid, end in enumerate(('answered', 'retired', 'expired', 'epoch changed'), 61):
            with self.subTest(end=end):
                epoch = None if end == 'epoch changed' else 1
                parent = self.card(self.create(reference=f'notify-{end}', expires_in_s=60, epoch=epoch), mid=mid)
                binding = {'nonce': parent['card']['nonce'], 'message_id': mid, 'owner': OWNER}
                update_id = mid + 200
                self.requests.record_other_options_tap(
                    **binding, source={'kind': 'telegram', 'update_id': update_id, 'message_id': mid}, epoch=1,
                )
                if end == 'answered':
                    self.answer(parent, mid=mid)
                elif end == 'retired':
                    self.requests.retire(parent['id'], 'closed')
                elif end == 'expired':
                    self.now += 60
                else:
                    self.store.update_state(lambda state: state.update(epoch=2))
                ended = self.requests.get(parent['id'])
                with self.assertRaises(q.Refused):
                    self.requests.other_options_delivery(parent['id'], **binding, tap_update_id=update_id)
                with self.assertRaises(FileNotFoundError):
                    self.requests.get(q.other_options_tap_id(parent['id'], update_id))
                self.assertEqual(self.requests.get(parent['id']), ended)

    def test_other_options_delivery_recovers_the_committed_job_after_a_lost_ack(self):
        parent = self.card(self.create(reference='notify-lost-ack', recommend=0, epoch=1), mid=19)
        binding = {'nonce': parent['card']['nonce'], 'message_id': 19, 'owner': OWNER}
        callback = {'kind': 'telegram', 'update_id': 190, 'message_id': 19}
        self.requests.record_other_options_tap(**binding, source=callback, epoch=1)
        job_id = q.other_options_tap_id(parent['id'], 190)
        write_atomic = st.write_atomic

        def lose_ack(path, data):
            write_atomic(path, data)
            self.assertEqual(path.stem, job_id)
            raise TimeoutError('lost reply after the courier job committed')

        with patch.object(st, 'write_atomic', side_effect=lose_ack), self.assertRaises(TimeoutError):
            self.requests.other_options_delivery(parent['id'], **binding, tap_update_id=190)
        restarted = q.Requests(self.store, clock=lambda: self.now)
        saved = restarted.get(job_id)
        answered = self.answer(parent, mid=19)
        self.now += 15
        self.assertEqual(restarted.other_options_delivery(parent['id'], **binding, tap_update_id=190), saved)
        self.admin.state = self.store.state
        self.native.lost = True
        self.assertEqual(self.service.deliver(job_id)['state'], 'unknown')
        settled = self.service.deliver(job_id)
        self.assertEqual(settled['state'], 'delivered')
        retry_id = saved['delivery']['retry_id']
        self.assertEqual(settled['delivery']['receipt']['request_id'], retry_id)
        self.assertIn('j3w1 tapped Other options', self.native.bodies[retry_id])
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls), 1)
        self.assertEqual(restarted.other_options_delivery(parent['id'], **binding, tap_update_id=190), settled)
        self.assertEqual(restarted.get(parent['id']), answered)
        self.assertEqual({row['id'] for row in restarted.rows()}, {parent['id'], job_id})

    def test_other_options_append_supports_decision_option_and_exact_first_cards(self):
        import om_telegram_relay as relay

        exact = 'I authorize Codex to review the exact candidate while Gemini is unavailable.'
        src = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER}
        row = self.card(self.requests.create(
            thread=dict(THREAD), source=src, reference='decision-append', question='Which route should we use?',
            options=[exact, 'Wait'], option_labels=['Recommended', 'Risky'], exact_first=True,
            recommend=0, epoch=1,
        ))
        orig_content = row['content']
        self.requests.record_other_options_tap(
            nonce=row['card']['nonce'], message_id=10, owner=OWNER,
            source={'kind': 'telegram', 'update_id': 200, 'message_id': 10, 'date': NOW}, epoch=1,
        )
        appended = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='decision-append', question='Which route should we use?',
            options=['Retry Gemini', 'Split slice'], recommend=1, tap_update_id=200, revision='1', epoch=1,
        )
        self.assertEqual(appended['options'], [exact, 'Wait', 'Retry Gemini', 'Split slice'])
        self.assertEqual(appended['option_labels'], ['Recommended', 'Risky', '', ''])
        self.assertIs(appended['exact_first'], True)
        self.assertEqual(appended['recommend'], 3)
        self.assertEqual(appended['content'], orig_content)
        buttons = relay.Relay._owner_buttons(appended)
        choice_buttons = [row_btns[0] for row_btns in buttons if row_btns[0]['callback_data'].rsplit(':', 1)[-1].isdigit()]
        self.assertEqual(
            [btn['text'] for btn in choice_buttons],
            [exact, '⚠ Wait', 'Retry Gemini', '★ Split slice'],
        )
        self.assertEqual(sum('★' in btn['text'] for btn in choice_buttons), 1)
        self.assertEqual([btn['callback_data'].rsplit(':', 1)[-1] for btn in choice_buttons], ['0', '1', '2', '3'])
        self.assertEqual(self.answer(appended, option=0)['answer'], exact)

    def test_other_options_append_and_tap_reject_non_ordinary_closed_stale_epoch_and_wrong_asker(self):
        src = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER}
        # Protected/non-ordinary cards cannot accept taps or appends.
        phone_rev = 'a1' * 16
        phone = self.card(self.requests.create(
            thread=dict(THREAD), source=src, reference=q.FOLD_START_REFERENCE,
            question=q.FOLD_START_PROMPTS[0], options=list(q.FOLD_START_OPTIONS),
            revision=phone_rev, expires_in_s=q.PHONE_START_SECONDS, epoch=1,
            _answer_run=lambda: 'run_asker',
        ), mid=20)
        in_tab = self.card(self.create(reference='in-tab', answer_in_tab=True, epoch=1), mid=21)
        optionless = self.card(self.requests.create(
            thread=dict(THREAD), source=src, reference='optionless', question='Which fixture?', options=[], epoch=1,
        ), mid=22)
        import om_decisions as decisions
        cand, base = 'a' * 40, 'b' * 40
        ship_decision = {
            'type': 'confirm', 'capability': decisions.SHIP_CAPABILITY,
            'args': {'sha': cand}, 'effect': decisions.confirm_row(decisions.SHIP_CAPABILITY, {'sha': cand})[1],
            'reason': 'Ship release guard.',
            'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir',
                         'terminal': SENDER['handle'], 'worktree': '/home/j3w1/dev/os'},
            'binding': {'repo': decisions.SHIP_REPO, 'candidate': cand, 'base': base},
        }
        ship = self.card(self.requests.create(
            thread=dict(THREAD), source={'kind': 'ce'}, reference='ship-card', question='Ship?',
            options=['Ship it', 'Decline'], kind='question', decision=ship_decision, epoch=1,
        ), mid=23)
        for bad_row, mid in ((phone, 20), (in_tab, 21), (optionless, 22), (ship, 23)):
            with self.subTest(ref=bad_row['reference']):
                with self.assertRaises(q.Refused):
                    self.requests.record_other_options_tap(
                        nonce=bad_row['card']['nonce'], message_id=mid, owner=OWNER,
                        source={'kind': 'telegram', 'update_id': 210 + mid, 'message_id': mid, 'date': NOW}, epoch=1,
                    )
                with self.assertRaises(q.Refused):
                    self.requests.append_options(
                        thread=dict(THREAD), source=src, reference=bad_row['reference'],
                        question=bad_row['question'], options=['Canary', 'Prod'], recommend=0,
                        tap_update_id=210 + mid, revision=bad_row['revision'], epoch=1,
                    )

        # Ordinary card checks: wrong owner/message_id/epoch, active legacy followup, closed/expired/unsent, wrong asker.
        unsent = self.create(reference='unsent-card', recommend=0, epoch=1)
        with self.assertRaisesRegex(q.Refused, 'eligible ordinary'):
            self.requests.record_other_options_tap(
                nonce=unsent['card']['nonce'], message_id=10, owner=OWNER,
                source={'kind': 'telegram', 'update_id': 250, 'message_id': 10, 'date': NOW}, epoch=1,
            )
        with self.assertRaisesRegex(q.Refused, 'not been sent'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='unsent-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=250, epoch=1,
            )

        card = self.card(self.create(reference='guard-card', recommend=0, expires_in_s=60, epoch=1), mid=30)
        tap = {'kind': 'telegram', 'update_id': 300, 'message_id': 30, 'date': NOW}
        with self.assertRaises(q.Refused):
            self.requests.record_other_options_tap(nonce=card['card']['nonce'], message_id=30, owner=OWNER + 1, source=tap)
        with self.assertRaises(q.Refused):
            self.requests.record_other_options_tap(nonce=card['card']['nonce'], message_id=31, owner=OWNER, source=tap)
        with self.assertRaisesRegex(q.Refused, 'Administration changed'):
            self.requests.record_other_options_tap(nonce=card['card']['nonce'], message_id=30, owner=OWNER, source=tap, epoch=2)
        with self.assertRaisesRegex(q.Refused, 'No outstanding Other options'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='guard-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=300, epoch=1,
            )

        # Active legacy followup waiting for reply blocks Other options tap; completed q followup allows it.
        self.requests.card_followup(
            nonce=card['card']['nonce'], message_id=30, owner=OWNER, action='q',
            source={'kind': 'telegram', 'update_id': 290, 'message_id': 30, 'date': NOW},
        )
        with self.assertRaisesRegex(q.Refused, 'Use Back'):
            self.requests.record_other_options_tap(nonce=card['card']['nonce'], message_id=30, owner=OWNER, source=tap, epoch=1)
        self.requests.card_followup(
            nonce=card['card']['nonce'], message_id=30, owner=OWNER, answer='Quick question?',
            source={'kind': 'telegram', 'update_id': 295, 'message_id': 31, 'date': NOW},
        )
        self.requests.record_other_options_tap(nonce=card['card']['nonce'], message_id=30, owner=OWNER, source=tap, epoch=1)

        # Wrong asker, wrong epoch, wrong question/html, wrong tap_update_id all fail without mutating the card.
        wrong_src = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': dict(SENDER, incarnationId='other-inc')}
        with self.assertRaisesRegex(q.Refused, 'original Orca asker'):
            self.requests.append_options(
                thread=dict(THREAD), source=wrong_src, reference='guard-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=300, epoch=1,
            )
        with self.assertRaisesRegex(q.Refused, 'administration epoch'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='guard-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=300, epoch=2,
            )
        with self.assertRaisesRegex(q.Refused, 'does not match the existing card'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='guard-card', question='Different question?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=300, epoch=1,
            )
        with self.assertRaisesRegex(q.Refused, 'does not match the existing card'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='guard-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=300, use_html=True, epoch=1,
            )
        with self.assertRaisesRegex(q.Refused, 'does not match the outstanding tap'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='guard-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=299, epoch=1,
            )

        # Expiry during wait refuses both tap and append.
        self.now += 61
        with self.assertRaisesRegex(q.Refused, 'expired'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='guard-card', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=300, epoch=1,
            )
        self.assertEqual(self.requests.get(card['id'])['state'], 'expired')
        self.assertEqual(self.requests.get(card['id'])['options'], ['Local', 'Staging'])
        with self.assertRaisesRegex(q.Refused, 'no longer open'):
            self.requests.record_other_options_tap(
                nonce=card['card']['nonce'], message_id=30, owner=OWNER,
                source={'kind': 'telegram', 'update_id': 305, 'message_id': 30, 'date': self.now}, epoch=1,
            )

    def test_other_options_append_when_card_answered_during_append_and_on_lost_retry(self):
        src = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER}
        # Case 1: card is answered before append commits -> append refuses and answer stays intact.
        card1 = self.card(self.create(reference='race-before', recommend=0, epoch=1), mid=40)
        self.requests.record_other_options_tap(
            nonce=card1['card']['nonce'], message_id=40, owner=OWNER,
            source={'kind': 'telegram', 'update_id': 400, 'message_id': 40, 'date': NOW}, epoch=1,
        )
        self.answer(card1, option=0, mid=40)
        with self.assertRaisesRegex(q.Refused, 'already answered'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='race-before', question='Which fixture?',
                options=['Canary', 'Prod'], recommend=0, tap_update_id=400, epoch=1,
            )
        after1 = self.requests.get(card1['id'])
        self.assertEqual((after1['state'], after1['answer'], after1['options'], after1['recommend']),
                         ('answered', 'Local', ['Local', 'Staging'], 0))

        # Case 2: append commits, response is lost, owner answers new option, then asker retries exact append.
        card2 = self.card(self.create(reference='race-retry', recommend=0, epoch=1), mid=41)
        self.requests.record_other_options_tap(
            nonce=card2['card']['nonce'], message_id=41, owner=OWNER,
            source={'kind': 'telegram', 'update_id': 401, 'message_id': 41, 'date': NOW}, epoch=1,
        )
        appended = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='race-retry', question='Which fixture?',
            options=['Canary', 'Prod'], recommend=0, tap_update_id=401, epoch=1,
        )
        answered = self.answer(appended, option=2, mid=41)
        self.assertEqual((answered['state'], answered['answer']), ('answered', 'Canary'))
        retried = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='race-retry', question='Which fixture?',
            options=['Canary', 'Prod'], recommend=0, tap_update_id=401, epoch=1,
        )
        self.assertEqual((retried['state'], retried['answer'], retried['options'], retried['recommend']),
                         ('answered', 'Canary', ['Local', 'Staging', 'Canary', 'Prod'], 2))
        with self.assertRaisesRegex(q.Refused, 'different options'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='race-retry', question='Which fixture?',
                options=['Canary', 'Different'], recommend=0, tap_update_id=401, epoch=1,
            )

    def test_other_options_append_duplicate_detection_validation_and_technical_limit(self):
        src = {'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER}
        card = self.card(self.create(reference='dup-limit', recommend=0, epoch=1), mid=50)
        self.requests.record_other_options_tap(
            nonce=card['card']['nonce'], message_id=50, owner=OWNER,
            source={'kind': 'telegram', 'update_id': 500, 'message_id': 50, 'date': NOW}, epoch=1,
        )
        for bad_opts, pattern in (
            (['Canary', 'canary'], 'distinct'),
            (['Canary  one', 'Canary one'], 'distinct'),
            (['local', 'Canary'], 'duplicate choices already'),
            (['STAGING ', 'Canary'], 'duplicate choices already'),
        ):
            with self.subTest(bad_opts=bad_opts), self.assertRaisesRegex(q.Refused, pattern):
                self.requests.append_options(
                    thread=dict(THREAD), source=src, reference='dup-limit', question='Which fixture?',
                    options=bad_opts, recommend=0, tap_update_id=500, epoch=1,
                )

        # Repeated rounds past 8 options succeed (no arbitrary small cap).
        for idx, batch in enumerate((
            ['Choice 3', 'Choice 4', 'Choice 5', 'Choice 6'],
            ['Choice 7', 'Choice 8', 'Choice 9', 'Choice 10'],
        )):
            uid = 500 + idx
            if idx:
                self.requests.record_other_options_tap(
                    nonce=card['card']['nonce'], message_id=50, owner=OWNER,
                    source={'kind': 'telegram', 'update_id': uid, 'message_id': 50, 'date': NOW + idx}, epoch=1,
                )
            card = self.requests.append_options(
                thread=dict(THREAD), source=src, reference='dup-limit', question='Which fixture?',
                options=batch, recommend=len(batch) - 1, tap_update_id=uid, epoch=1,
            )
        self.assertEqual(len(card['options']), 10)
        self.assertEqual(card['recommend'], 9)

        # Real Telegram technical limit (99 option buttons + 1 built-in = 100 max).
        self.requests.update(card['id'], lambda r: r.update(options=[f'Opt {i}' for i in range(97)]))
        self.requests.record_other_options_tap(
            nonce=card['card']['nonce'], message_id=50, owner=OWNER,
            source={'kind': 'telegram', 'update_id': 600, 'message_id': 50, 'date': NOW + 10}, epoch=1,
        )
        with self.assertRaisesRegex(q.Refused, '99-option Telegram card limit'):
            self.requests.append_options(
                thread=dict(THREAD), source=src, reference='dup-limit', question='Which fixture?',
                options=['Opt 97', 'Opt 98', 'Opt 99'], recommend=0, tap_update_id=600, epoch=1,
            )
        full = self.requests.append_options(
            thread=dict(THREAD), source=src, reference='dup-limit', question='Which fixture?',
            options=['Opt 97', 'Opt 98'], recommend=1, tap_update_id=600, epoch=1,
        )
        self.assertEqual((len(full['options']), full['recommend']), (99, 98))
        with self.assertRaisesRegex(q.Refused, '99-option Telegram card limit'):
            self.requests.record_other_options_tap(
                nonce=card['card']['nonce'], message_id=50, owner=OWNER,
                source={'kind': 'telegram', 'update_id': 601, 'message_id': 50, 'date': NOW + 11}, epoch=1,
            )


class ConsultationRoutingTests(unittest.TestCase):
    """#403: OS no longer asks a lead first. A question an earlier release held for its lead (a stored pending
    `consult`) is released to j3w1 by the same rules as before; these tests were re-seated from Pod 0.21 question
    observation onto such a stored row."""
    setUp = RequestCase.setUp

    def role(self, state='running'):
        from om_roles_thin import RoleRecords, placement
        row = {'schema': 'ce-role/v1', **placement('lead', 'fixture'), 'state': state,
               'terminal': 'term_lead', 'incarnation': 'inc-lead', 'host': 'local', 'run': 'run_lead'}
        return RoleRecords(self.store).change('lead', 'fixture', lambda r: None, create=row)

    def stored(self):
        """A Pod 0.21 question an earlier release recorded and held for its running lead."""
        row = self.requests.create(
            thread={'project': 'fixture', 'objective': 'fixture-objective', 'task': 'fixture-objective', 'route': 'pod',
                    'run': 'run_fixture'},
            source={'kind': 'pod'}, reference='target', question='Which target?', options=['Local', 'Staging'],
            epoch=self.admin.state().get('epoch'))
        self.requests.update(row['id'], lambda r: r.update(consult={'lead': 'fixture', 'state': 'pending',
                                                                     'since': self.now}))
        return row['id']

    def test_legacy_pending_in_tab_consultation_releases_immediately(self):
        self.role()
        ident = self.stored()
        self.requests.update(ident, lambda r: r.update(answer_in_tab=True))
        [card] = self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests']
        self.assertEqual(card['id'], ident)
        self.assertEqual(card['consult']['state'], 'timeout')

    def test_a_stored_pending_consultation_with_a_running_lead_is_no_owner_card_yet(self):
        self.role()
        ident = self.stored()
        self.assertFalse(self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests'])
        with self.assertRaises(q.Refused):
            self.requests.claim_card(ident)

    def test_cards_read_and_monitor_expire_sweep_release_after_thirty_minutes(self):
        self.role()
        ident = self.stored()
        self.now += 1799
        self.assertFalse(self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests'])
        self.now += 1
        self.requests.expire()  # Existing monitor sweep calls this exact method.
        self.assertEqual(self.requests.get(ident)['consult']['state'], 'timeout')
        [row] = self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests']
        self.assertEqual(row['id'], ident)

    def test_lead_parks_while_consultation_is_pending(self):
        from om_roles_thin import RoleRecords
        self.role()
        ident = self.stored()
        RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(state='parked'))
        [row] = self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests']
        self.assertEqual(row['id'], ident)
        self.assertEqual(row['consult']['state'], 'timeout')


class UpgradeTests(unittest.TestCase):
    setUp = RequestCase.setUp

    def test_upgrade_enables_every_administration_unit_once_and_preserves_stop(self):
        """The 5.0.0 cutover left the credential and admission sockets disabled; an upgrade turns them back on."""
        import om_admin_setup as setup
        self.store.update_state(lambda s: s.update(setup={'by': 'fixture'}, mode='stopped',
                                                   monitoring={'state': 'active'}))
        before = self.store.state()
        units = self.base / 'units'
        units.mkdir()
        wanted = list(setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT + (setup.MONITOR_TIMER,))
        for name in wanted:
            (units / name).write_text('[Unit]\n')
        calls, on = [], set()
        def run(*args):
            calls.append(args)
            if args[0] == 'enable':
                on.add(args[-1])
                return 0, ''
            return (0 if args[-1] in on else 1), ''
        self.assertEqual(sorted(setup.migrate_admin_units(unit_dir=units, systemctl=run, state_store=self.store)),
                         sorted(wanted))
        self.assertEqual(setup.migrate_admin_units(unit_dir=units, systemctl=run, state_store=self.store), [])
        enables = [call for call in calls if call[0] == 'enable']
        self.assertIn(('enable', '--now', 'om-gov-credential.socket'), enables)
        self.assertIn(('enable', 'om-gov-reconcile.service'), enables)          # at boot, not now
        self.assertEqual(len(enables), len(wanted))
        self.assertEqual(self.store.state(), before)                           # stopped stays stopped

    def test_upgrade_missing_unit_or_enable_failure_is_visible_and_bootstrap_starts_nothing(self):
        import om_admin_setup as setup
        from unittest.mock import Mock
        run = Mock(return_value=(1, ''))
        self.assertEqual(setup.migrate_admin_units(unit_dir=self.base, systemctl=run, state_store=self.store), [])
        run.assert_not_called()
        self.store.update_state(lambda s: s.update(setup={'by': 'fixture'}))
        with self.assertRaisesRegex(ValueError, 'daemon-reload'):
            setup.migrate_admin_units(unit_dir=self.base, systemctl=run, state_store=self.store)
        run.assert_not_called()
        for name in setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT:
            (self.base / name).write_text('[Unit]\n')
        with self.assertRaisesRegex(ValueError, 'Could not enable'):
            setup.migrate_admin_units(unit_dir=self.base, systemctl=run, state_store=self.store)

    def test_upgrade_keeps_a_stopped_hermes_broker_and_the_secrets_sockets_off(self):
        """host hermes stop disables the broker socket; the secrets sockets are vault configure's."""
        import om_admin_setup as setup
        self.store.update_state(lambda s: s.update(setup={'by': 'fixture'}))
        units = self.base / 'units'
        units.mkdir()
        for name in setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT + (setup.HERMES_BROKER_SOCKET,
                                                                         'om-secrets-broker.socket',
                                                                         'om-secrets-relay.socket'):
            (units / name).write_text('[Unit]\n')

        def systemctl(hermes):
            on, calls = {setup.HERMES_SERVICE} if hermes else set(), []
            def run(*args):
                calls.append(args)
                if args[0] == 'enable':
                    on.add(args[-1])
                    return 0, ''
                return (0 if args[-1] in on else 1), ''
            return run, calls
        run, calls = systemctl(hermes=False)
        enabled = setup.migrate_admin_units(unit_dir=units, systemctl=run, state_store=self.store)
        self.assertEqual(sorted(enabled), sorted(setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT))
        touched = {call[-1] for call in calls if call[0] == 'enable'}
        for unit in (setup.HERMES_BROKER_SOCKET, 'om-secrets-broker.socket', 'om-secrets-relay.socket'):
            self.assertNotIn(unit, touched)
        run, calls = systemctl(hermes=True)                  # Hermes meant to run: its broker comes back
        self.assertIn(setup.HERMES_BROKER_SOCKET,
                      setup.migrate_admin_units(unit_dir=units, systemctl=run, state_store=self.store))
        self.assertIn(('enable', '--now', setup.HERMES_BROKER_SOCKET), calls)
        (units / setup.HERMES_BROKER_SOCKET).unlink()
        run, calls = systemctl(hermes=True)
        with self.assertRaisesRegex(ValueError, 'daemon-reload ' + setup.HERMES_BROKER_SOCKET):
            setup.migrate_admin_units(unit_dir=units, systemctl=run, state_store=self.store)
        self.assertFalse([call for call in calls if call[0] == 'enable'])


class SharedReusePredicateTests(unittest.TestCase):
    def test_pure_identity_expiry_conflict_and_confirm_limit_predicates_match_requests_create(self):
        thread = {'project': 'os', 'route': 'standalone', 'task': 'os lead'}
        logical, ident = q.request_identity(thread, 'confirm:dev.reboot:0123456789abcdef', 'decision', 'rev-1')
        self.assertTrue(ident.startswith('oq-'))
        self.assertEqual(ident, 'oq-' + q.key_of({'logical': logical, 'revision': 'rev-1'}))

        open_row = {'id': ident, 'state': 'open', 'expires_at': 1000.0, 'epoch': 2, 'content': 'sha256:abc',
                    'html': False, 'expires_in_s': 3600, 'card': {'status': 'unsent'}}
        self.assertFalse(q.is_time_expired(open_row, 999.9))
        self.assertEqual(q.effective_state(open_row, 999.9), 'open')
        self.assertTrue(q.is_time_expired(open_row, 1000.0))
        self.assertEqual(q.effective_state(open_row, 1000.0), 'expired')
        # Pure read-only: row is never mutated.
        self.assertEqual(open_row['state'], 'open')

        for non_open in ('expired', 'answered', 'delivered', 'closed', 'superseded'):
            row = {**open_row, 'state': non_open}
            self.assertFalse(q.is_time_expired(row, 2000.0))
            self.assertEqual(q.effective_state(row, 2000.0), non_open)
            self.assertIsNone(q.existing_request_conflict(row, content='sha256:abc', epoch=2, expires_in_s=3600))

        self.assertEqual(
            q.existing_request_conflict(open_row, content='sha256:abc', epoch=3, expires_in_s=3600)[0],
            'card_epoch',
        )
        self.assertEqual(
            q.existing_request_conflict(open_row, content='sha256:other', epoch=2, expires_in_s=3600),
            ('card_conflict', q.REVISION_CONFLICT),
        )
        self.assertEqual(
            q.existing_request_conflict(open_row, content='sha256:abc', epoch=2, expires_in_s=7200),
            ('card_conflict', q.REVISION_CONFLICT),
        )
        self.assertEqual(
            q.existing_request_conflict(
                {**open_row, 'card': {'status': 'preparing'}},
                content='sha256:abc', epoch=2, expires_in_s=3600, reserve_document=True,
            )[0],
            'diff_delivery',
        )

        # Waiting confirm-card count excludes time-expired, non-open, and same-target cards.
        rows = [
            {'kind': 'decision', 'decision': {'type': 'confirm'}, 'state': 'open', 'expires_at': 1200.0,
             'reference': 'ref-a', 'thread': thread},
            {'kind': 'decision', 'decision': {'type': 'confirm'}, 'state': 'open', 'expires_at': 1000.0,
             'reference': 'ref-expired', 'thread': thread},
            {'kind': 'decision', 'decision': {'type': 'confirm'}, 'state': 'delivered', 'expires_at': 1200.0,
             'reference': 'ref-done', 'thread': thread},
            {'kind': 'decision', 'decision': {'type': 'confirm'}, 'state': 'open', 'expires_at': 1200.0,
             'reference': 'ref-same', 'thread': thread},
            {'kind': 'question', 'decision_origin': 'owner-card',
             'decision': {'type': 'confirm', 'capability': 'dev.release.install'},
             'state': 'open', 'expires_at': 1200.0, 'reference': 'ref-ship', 'thread': thread},
        ]
        waiting = q.waiting_confirm_cards(rows, now=1000.0, reference='ref-same', thread=thread)
        self.assertEqual([r['reference'] for r in waiting], ['ref-a', 'ref-ship'])


class _RoleLifecycleNative:
    """Synthetic native Orca adapter supporting both real om_roles_thin.lifecycle and verify_sender/answer_run."""

    def __init__(self):
        self.calls = []
        self.terminals = {}
        self.runs = {}
        self.runtime = 'rt-test'
        self.creates = 0
        self.run_seq = 0
        self.ledger = {}
        self.bodies = {}
        self.stage = 'turn_started'
        self.lost = False

    def _reply(self, **result):
        return {'ok': True, '_meta': {'runtimeId': self.runtime}, 'result': result}

    def add_terminal(self, handle, *, incarnation, worktree, agent='codex', tab='tab-1', leaf='leaf-1',
                     connected=True, run_id=None):
        term = {'handle': handle, 'incarnationId': incarnation, 'worktreePath': worktree,
                'tabId': tab, 'leafId': leaf, 'executionHostId': 'local', 'agentIdentity': agent,
                'connected': connected, 'orphaned': False}
        self.terminals[handle] = term
        if run_id is not None:
            self.runs[run_id] = {'id': run_id, 'status': 'active', 'coordinator_handle': handle,
                                 'consumer_generation': 1, 'legacy': 0}
        return term

    def orca(self, *words, write=False, timeout=30):
        self.calls.append((words, write))
        if words[:2] == ('terminal', 'show'):
            handle = words[words.index('--terminal') + 1]
            term = self.terminals.get(handle)
            if term is None:
                return {'ok': False, 'code': 'terminal_not_found', 'outage': False,
                        '_meta': {'runtimeId': self.runtime}}
            return self._reply(terminal=dict(term))
        if words[:2] == ('terminal', 'list'):
            terms = [dict(t) for t in self.terminals.values() if t.get('connected')]
            return self._reply(terminals=terms, totalCount=len(terms), truncated=False,
                               hostScope={'hostIds': ['local'], 'omittedHostIds': []})
        if words[:2] == ('terminal', 'create'):
            self.creates += 1
            handle = f'term_role-{self.creates}'
            worktree = words[words.index('--worktree') + 1].removeprefix('path:')
            cmd = words[words.index('--command') + 1] if '--command' in words else ''
            agent = 'codex' if 'codex' in cmd else 'claude'
            term = {'handle': handle, 'incarnationId': f'inc-{self.creates}', 'worktreePath': worktree,
                    'tabId': f'tab-{self.creates}', 'leafId': f'leaf-{self.creates}',
                    'executionHostId': 'local', 'agentIdentity': agent, 'connected': True, 'orphaned': False}
            self.terminals[handle] = term
            return self._reply(terminal=dict(term))
        if words[:2] == ('terminal', 'close'):
            handle = words[words.index('--terminal') + 1]
            if handle in self.terminals:
                self.terminals[handle]['connected'] = False
                self.terminals[handle]['exitCause'] = {'kind': 'operator_close'}
            return self._reply(close={'handle': handle, 'ptyKilled': True})
        if words[:2] == ('orchestration', 'run-create'):
            self.run_seq += 1
            rid = f'run_role-{self.run_seq}'
            handle = words[words.index('--from') + 1]
            self.runs[rid] = {'id': rid, 'status': 'active', 'coordinator_handle': handle,
                              'consumer_generation': 1, 'legacy': 0}
            return self._reply(run=dict(self.runs[rid]))
        if words[:2] == ('orchestration', 'run-show'):
            rid = words[words.index('--id') + 1]
            row = self.runs.get(rid)
            return self._reply(run=dict(row)) if row is not None else {'ok': False, 'code': 'run_not_found'}
        if words[:2] == ('orchestration', 'run-current'):
            handle = words[words.index('--from') + 1]
            row = next((dict(r) for r in self.runs.values() if r['coordinator_handle'] == handle), None)
            return self._reply(run=row)
        if words[:2] == ('orchestration', 'run-use'):
            rid = words[words.index('--id') + 1]
            row = self.runs.get(rid)
            if row is None:
                return {'ok': False}
            row.update(coordinator_handle=words[words.index('--from') + 1],
                       consumer_generation=row['consumer_generation'] + 1)
            return self._reply(run=dict(row))
        if words[:2] == ('orchestration', 'request-show'):
            rid = words[-1]
            return self._reply(**self.ledger.get(rid, {}))
        return self._reply()

    def apply_sidebar_name(self, row, *, status='in-progress', comment=''):
        return []

    def apply_lead_parent(self, row, **_kw):
        return 'kept'


class RoleAnswerCase(unittest.TestCase):
    def setUp(self):
        support.role_folders(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.store = st.Store(self.base / 'admin', self.base / 'anchor/instance')
        self.store.init()
        self.now = NOW
        self.epoch = 3
        self.store.update_state(lambda r: r.update(mode='normal', epoch=self.epoch))
        self.requests = q.Requests(self.store, clock=lambda: self.now)
        self.native = _RoleLifecycleNative()
        self.admin = types.SimpleNamespace(
            store=self.store, wall=lambda: self.now,
            registered=['os', 'fixture', 'other'],
            state=lambda: {'mode': 'normal', 'setup': True, 'epoch': self.epoch},
            ready=lambda: True, relay=lambda req: {'ok': True},
        )
        self.service = q.Service(self.admin, native=self.native)
        install_mail_transport(self)

    def _sender_attr(self, handle):
        term = self.native.terminals[handle]
        return {'handle': handle, 'pane': term['tabId'] + ':' + term['leafId']}

    def _ask(self, handle, ref='seat-q', question='Which target?', options=('Local', 'Staging')):
        req = {'v': 1, 'op': 'owner.ask', 'reference': ref, 'question': question,
               'options': list(options), 'recommend': 0, 'sender': self._sender_attr(handle)}
        return self.service.internal(req, WHO, Peer())

    def _bind_and_answer(self, row, *, option=1, answer=None, mid=20):
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=mid, owner=OWNER)
        return self.requests.answer(
            nonce=row['card']['nonce'], message_id=mid, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': mid + 100, 'message_id': mid, 'date': NOW},
            option=option, answer=answer,
        )

    def _read_cli(self, handle, ident, *, json_flag=True):
        import om_owner_request_cli as cli

        attr = self._sender_attr(handle)
        buf = io.StringIO()
        argv = ['show-request', ident] + (['--json'] if json_flag else [])
        with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': attr['handle'], 'ORCA_PANE_KEY': attr['pane']}), \
             patch.object(cli, 'exchange', side_effect=lambda _sock, req, timeout=30: self.service.internal(req, WHO, Peer())), \
             contextlib.redirect_stdout(buf):
            rc = cli.main(argv)
        return rc, buf.getvalue()


class RoleAnswerReadbackTests(RoleAnswerCase):
    def test_open_request_readback_refusal_does_not_call_it_answered(self):
        import om_roles_thin as rt

        lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        handle = lead['terminal']
        row = self._ask(handle, ref='open-readback')['request']
        self.assertEqual(row['state'], 'open')
        req = {'v': 1, 'op': 'owner.read', 'id': row['id'], 'sender': self._sender_attr(handle)}
        with self.assertRaisesRegex(q.Refused, '^This request is unavailable for readback from this seat\\.$'):
            self.service.internal(req, WHO, Peer())
        self.assertEqual(self.requests.get(row['id']), row)

    def test_role_seat_ask_answer_real_lifecycle_transition_and_new_handle_readback(self):
        import om_roles_thin as rt

        started = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native,
                               agent='claude', model='claude-sonnet-5-5', effort='medium')
        self.assertTrue(started['ok'])
        old_handle = started['record']['terminal']

        asked = self._ask(old_handle, ref='deploy-target', question='Which disposable target?')
        self.assertTrue(asked['ok'])
        row = asked['request']
        self.assertEqual(row['source'].get('role_seat'), {'role': 'lead', 'project': 'fixture'})

        answered = self._bind_and_answer(row, option=1, mid=21)
        self.assertEqual(answered['state'], 'answered')
        self.assertEqual(answered['answer'], 'Staging')
        before_disk = self.requests.get(row['id'])

        # Real standing-role lifecycle transition (switch) replaces handle and incarnation while retaining Run.
        switched = rt.lifecycle('switch', 'lead', 'fixture', store=self.store, native=self.native,
                                model='claude-opus-5-5', effort='high')
        self.assertTrue(switched['ok'])
        new_handle = switched['record']['terminal']
        self.assertNotEqual(new_handle, old_handle)
        self.assertTrue(rt.slot_exited(switched['record'], old_handle, started['record']['incarnation']))

        # Relaunched role seat reads back exact answered request via real CLI (--json and human output).
        rc, out = self._read_cli(new_handle, row['id'], json_flag=True)
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        view = payload['request']
        self.assertEqual(view['id'], row['id'])
        self.assertEqual(view['answer'], 'Staging')
        self.assertEqual(view['delivery_status'], 'pending')
        self.assertEqual(view['role_seat'], {'role': 'lead', 'project': 'fixture'})
        self.assertEqual(view['thread'], {'project': 'fixture', 'task': 'lead', 'route': 'standalone'})
        # Least access: no raw delivery/native/Telegram details leak.
        for forbidden in ('card', 'card_status', 'message_id', 'nonce', 'owner', 'delivery',
                          'source', 'answer_source', 'answer_media_paths', 'decision'):
            self.assertNotIn(forbidden, view)
        self.assertNotIn(str(OWNER), out)
        self.assertNotIn(row['card']['nonce'], out)
        self.assertNotIn(row['delivery']['retry_id'], out)
        self.assertNotIn(old_handle, out)
        self.assertNotIn(new_handle, out)
        # Strictly read-only: stored record untouched and no duplicate created.
        self.assertEqual(self.requests.get(row['id']), before_disk)
        self.assertEqual(len(self.requests.rows()), 1)

        rc_human, out_human = self._read_cli(new_handle, row['id'], json_flag=False)
        self.assertEqual(rc_human, 0)
        self.assertIn('Answer: Staging', out_human)
        self.assertIn('delivery: pending', out_human)

        # Wrong seats fail closed: other repo lead, Director, non-role task caller, stale pane, non-Orca peer.
        other_lead = rt.lifecycle('start', 'lead', 'other', store=self.store, native=self.native)['record']
        director = rt.lifecycle('start', 'director', store=self.store, native=self.native)['record']
        self.native.add_terminal('term_task-1', incarnation='inc-task',
                                 worktree=str(c.HOME / 'worktrees/fixture/task'), run_id='run_task-1')
        for bad_handle in (other_lead['terminal'], director['terminal'], 'term_task-1'):
            with self.subTest(bad_handle=bad_handle), self.assertRaises(q.Refused):
                self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                       'sender': self._sender_attr(bad_handle)}, WHO, Peer())
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': {'handle': new_handle, 'pane': 'wrong:pane'}}, WHO, Peer())
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read'}, {'kind': 'owner-question-view'}, Peer())
        with self.assertRaises((q.Refused, ValueError)):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id']},
                                  {'kind': 'owner-question-view'}, Peer())

        # Director card cannot be read by os lead, and vice versa.
        dev_lead = rt.lifecycle('start', 'lead', 'os', store=self.store, native=self.native)['record']
        dir_row = self._bind_and_answer(self._ask(director['terminal'], ref='dir-q')['request'], option=0, mid=22)
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': dir_row['id'],
                                   'sender': self._sender_attr(dev_lead['terminal'])}, WHO, Peer())

        # Parked or pending role fails closed.
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(pending={'kind': 'role_launch'}))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(pending=None))
        # Ambiguous sibling role claiming the same Run fails closed.
        rt.RoleRecords(self.store).change('lead', 'other', lambda r: r.update(run=switched['record']['run']))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())

    def test_prefeature_card_requires_native_role_history_and_fails_closed_on_missing_or_ambiguous_evidence(self):
        import om_roles_thin as rt

        started = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        old_handle, old_inc, old_run = started['terminal'], started['incarnation'], started['run']
        old_term = self.native.terminals[old_handle]
        old_obs = {k: old_term[k] for k in ('handle', 'incarnationId', 'worktreePath', 'tabId', 'leafId',
                                            'executionHostId', 'agentIdentity')}
        # Pre-feature card: written by real Requests.create with NO source.role_seat key.
        row = self.requests.create(
            thread={'project': 'fixture', 'task': 'lead', 'route': 'standalone', 'terminal': old_handle,
                    'incarnation': old_inc, 'host': 'local'},
            source={'kind': 'orca', 'supplied': self._sender_attr(old_handle), 'observed': old_obs,
                    'answer_run': old_run},
            reference='legacy-q', question='Keep legacy path?', options=['Yes', 'No'], recommend=0, epoch=self.epoch,
        )
        self.assertNotIn('role_seat', row['source'])
        self._bind_and_answer(row, option=0, mid=30)

        # Real lifecycle switch records authoritative runtime_history (`prior` -> slot_exited).
        switched = rt.lifecycle('switch', 'lead', 'fixture', store=self.store, native=self.native)['record']
        new_handle = switched['terminal']
        read_ok = self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                         'sender': self._sender_attr(new_handle)}, WHO, Peer())
        self.assertTrue(read_ok['ok'])
        self.assertEqual(read_ok['request']['answer'], 'Yes')
        self.assertEqual(read_ok['request']['role_seat'], {'role': 'lead', 'project': 'fixture'})

        # Missing runtime_history fails closed even when the same Run ID is retained.
        saved_hist = list(switched['runtime_history'])
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(runtime_history=[]))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())

        # Audit-only `previous` (unproved exit) without `prior` fails closed.
        rt.RoleRecords(self.store).change(
            'lead', 'fixture',
            lambda r: r.update(runtime_history=[{'kind': 'rebind', 'previous': saved_hist[0]['prior']}]),
        )
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())

        # Mismatched incarnation or run in runtime_history fails closed.
        bad_inc = {**saved_hist[0]['prior'], 'incarnation': 'inc-other'}
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(runtime_history=[{'prior': bad_inc}]))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())
        bad_run = {**saved_hist[0]['prior'], 'run': 'run_different-99'}
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(runtime_history=[{'prior': bad_run}]))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())

        # Restore valid history, then inject cross-role ambiguity -> fails closed.
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(runtime_history=saved_hist))
        rt.lifecycle('start', 'lead', 'other', store=self.store, native=self.native)
        rt.RoleRecords(self.store).change('lead', 'other', lambda r: r.update(runtime_history=saved_hist))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())
        rt.RoleRecords(self.store).change('lead', 'other', lambda r: r.update(runtime_history=[]))

        # Corrupt sibling role file fails closed instead of silently skipping ambiguity checks.
        corrupt = self.store.root / 'roles' / 'lead-corrupt.json'
        corrupt.write_text('{not-json', encoding='utf-8')
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                   'sender': self._sender_attr(new_handle)}, WHO, Peer())

    def test_show_request_excludes_decisions_protected_input_followups_and_non_eligible_states(self):
        import om_roles_thin as rt

        lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        handle = lead['terminal']
        obs = {k: self.native.terminals[handle][k] for k in ('handle', 'incarnationId', 'worktreePath', 'tabId',
                                                             'leafId', 'executionHostId', 'agentIdentity')}
        thread = {'project': 'fixture', 'task': 'lead', 'route': 'standalone',
                  'terminal': handle, 'incarnation': lead['incarnation'], 'host': 'local'}
        source = {'kind': 'orca', 'supplied': self._sender_attr(handle), 'observed': obs,
                  'answer_run': lead['run'], 'role_seat': {'role': 'lead', 'project': 'fixture'}}

        # 1) Unanswered open card -> refused.
        open_row = self._ask(handle, ref='still-open')['request']
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': open_row['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        # 2) Decision card -> refused.
        import om_decisions as decisions
        import om_telegram_results as work

        director = rt.lifecycle('start', 'director', store=self.store, native=self.native)['record']
        dec_row = self.requests.create(
            thread=thread, source=source, reference='dec-1', question='Approve reboot?',
            options=['Approve', 'Decline'], kind='decision', epoch=self.epoch,
            decision={'type': 'confirm', 'capability': 'dev.reboot', 'args': {}, 'binding': None,
                      'effect': decisions.confirm_row('dev.reboot', {})[1], 'reason': 'fixture reboot',
                      'proposer': work.target_ref(director)},
        )
        self._bind_and_answer(dec_row, option=0, mid=40)
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': dec_row['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        # 2b) Ship confirmation card (`kind='question'` with confirm decision) -> refused.
        ship_args = {'sha': 'a' * 40}
        ship_row = self.requests.create(
            thread=thread, source=source, reference='ship-1', question='Ship release?',
            options=decisions.SHIP_OPTIONS, kind='question', epoch=self.epoch,
            decision={'type': 'confirm', 'capability': decisions.SHIP_CAPABILITY,
                      'args': ship_args, 'binding': {'repo': decisions.SHIP_REPO, 'candidate': 'a' * 40, 'base': 'b' * 40},
                      'effect': decisions.confirm_row(decisions.SHIP_CAPABILITY, ship_args)[1],
                      'reason': 'fixture ship', 'proposer': work.target_ref(director)},
        )
        self._bind_and_answer(ship_row, option=0, mid=49)
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': ship_row['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        # 2c) Malformed ID refused by CLI parser before touching the socket.
        import om_owner_request_cli as cli
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as bad_cli:
            cli.main(['show-request', 'not-an-oq-id', '--json'])
        self.assertEqual(bad_cli.exception.code, 2)

        # 3) Protected input (`answer_in_tab=True`) and credential literal in stored answer -> refused.
        tab_row = self.requests.create(
            thread=thread, source=source, reference='tab-only', question='Check in tab?',
            options=['Done', 'Later'], answer_in_tab=True, epoch=self.epoch,
        )
        self.requests.update(tab_row['id'], lambda r: r.update(
            state='answered', answer='Done', answered_at=NOW,
            answer_source={'kind': 'telegram', 'update_id': 141, 'message_id': 41, 'date': NOW},
        ))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': tab_row['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        secret_row = self._bind_and_answer(self._ask(handle, ref='cred-q')['request'], option=0, mid=42)
        self.requests.update(secret_row['id'], lambda r: r.update(answer='ghp_' + 'a' * 36))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': secret_row['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        # 4) Strict follow-up child card -> refused.
        fu_parent = self._ask(handle, ref='fu-parent')['request']
        self.requests.claim_card(fu_parent['id'])
        self.requests.bind_card(fu_parent['id'], nonce=fu_parent['card']['nonce'], message_id=43, owner=OWNER)
        self.requests.card_followup(
            nonce=fu_parent['card']['nonce'], message_id=43, owner=OWNER, action='q',
            source={'kind': 'telegram', 'update_id': 143, 'message_id': 43, 'date': NOW},
        )
        self.requests.card_followup(
            nonce=fu_parent['card']['nonce'], message_id=43, owner=OWNER, answer='Why this option?',
            source={'kind': 'telegram', 'update_id': 144, 'message_id': 44, 'date': NOW},
        )
        fu_child = self.requests.followup_delivery(self.requests.get(fu_parent['id']))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': fu_child['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        # 5) Wrong epoch -> refused.
        old_epoch_row = self._bind_and_answer(self._ask(handle, ref='old-ep')['request'], option=0, mid=45)
        self.requests.update(old_epoch_row['id'], lambda r: r.update(epoch=self.epoch - 1))
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': old_epoch_row['id'],
                                   'sender': self._sender_attr(handle)}, WHO, Peer())

        # 6) Non-role original sender can read its own answered ordinary card (role_seat omitted); another cannot.
        self.native.add_terminal('term_task-a', incarnation='inc-ta',
                                 worktree=str(c.HOME / 'worktrees/fixture/task'), run_id='run_task-a')
        self.native.add_terminal('term_task-b', incarnation='inc-tb',
                                 worktree=str(c.HOME / 'worktrees/fixture/task'), run_id='run_task-b')
        task_row = self._bind_and_answer(self._ask('term_task-a', ref='task-q')['request'], option=1, mid=46)
        self.assertNotIn('role_seat', task_row['source'])
        own = self.service.internal({'v': 1, 'op': 'owner.read', 'id': task_row['id'],
                                     'sender': self._sender_attr('term_task-a')}, WHO, Peer())
        self.assertTrue(own['ok'])
        self.assertEqual(own['request']['answer'], 'Staging')
        self.assertNotIn('role_seat', own['request'])
        with self.assertRaises(q.Refused):
            self.service.internal({'v': 1, 'op': 'owner.read', 'id': task_row['id'],
                                   'sender': self._sender_attr('term_task-b')}, WHO, Peer())

    def test_reused_handle_new_incarnation_preserves_stamped_role_answer_with_send_fence(self):
        import om_roles_thin as rt

        lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        handle = lead['terminal']
        row = self._bind_and_answer(self._ask(handle, ref='reused-handle')['request'], option=0, mid=50)

        # Orca reports the same handle running a new incarnation -> deliver() hits SenderChanged.
        self.native.terminals[handle]['incarnationId'] = 'inc-new-reused'
        settled = self.service.deliver(row['id'])
        self.assertEqual(settled['state'], 'answered')
        self.assertTrue(settled['delivery'].get('final'))
        self.assertFalse(q.delivery_due(settled, self.now))
        calls_before = len(self.native.calls)
        self.service.deliver(row['id'])
        self.assertEqual(len(self.native.calls), calls_before)

        # Updated role record for that relaunched incarnation can read back the preserved answer.
        rt.RoleRecords(self.store).change('lead', 'fixture', lambda r: r.update(incarnation='inc-new-reused'))
        read_res = self.service.internal({'v': 1, 'op': 'owner.read', 'id': row['id'],
                                          'sender': self._sender_attr(handle)}, WHO, Peer())
        self.assertTrue(read_res['ok'])
        self.assertEqual(read_res['request']['answer'], 'Local')
        self.assertEqual(read_res['request']['delivery_status'], 'undelivered')

        # Non-role card on reused handle with new incarnation keeps existing superseded behavior.
        self.native.add_terminal('term_nonrole', incarnation='inc-nr-1',
                                 worktree=str(c.HOME / 'worktrees/fixture/task'), run_id='run_nr-1')
        nr = self._bind_and_answer(self._ask('term_nonrole', ref='nr-reused')['request'], option=0, mid=51)
        self.native.terminals['term_nonrole']['incarnationId'] = 'inc-nr-2'
        nr_settled = self.service.deliver(nr['id'])
        self.assertEqual(nr_settled['state'], 'superseded')
        self.assertTrue(nr_settled['delivery'].get('final'))


class OwnerQuestionTypedPartsTests(unittest.TestCase):
    """#784 R4b / PoD#3b: question cards accept typed parts via the shared validator and project them safely."""

    setUp = RequestCase.setUp
    card = RequestCase.card

    def test_question_card_accepts_validates_and_projects_typed_parts(self):
        from om_work import status as om_status

        parts = [
            {'kind': 'instruction', 'text': 'Confirm the rollout plan on Telegram.'},
            {'kind': 'prompt', 'to': 'Director tab', 'text': 'Confirm the install readback is green.'},
        ]
        res = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'parts-card',
            'question': 'Proceed with this rollout?',
            'options': ['Go ahead', 'Wait'], 'recommend': 0,
            'parts': parts, 'sender': ATTRIBUTION,
        }, WHO, Peer())
        self.assertTrue(res['ok'])
        row = res['request']
        self.assertEqual(row['parts'], parts)

        # Idempotent retry with identical parts returns the same row
        again = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'parts-card',
            'question': 'Proceed with this rollout?',
            'options': ['Go ahead', 'Wait'], 'recommend': 0,
            'parts': parts, 'sender': ATTRIBUTION,
        }, WHO, Peer())
        self.assertEqual(again['request']['id'], row['id'])

        # Changing parts on the same revision raises a revision conflict
        with self.assertRaisesRegex(q.Refused, 'revision'):
            self.service.internal({
                'v': 1, 'op': 'owner.ask', 'reference': 'parts-card',
                'question': 'Proceed with this rollout?',
                'options': ['Go ahead', 'Wait'], 'recommend': 0,
                'parts': [{'kind': 'instruction', 'text': 'Different instruction.'}],
                'sender': ATTRIBUTION,
            }, WHO, Peer())

        # Live owner card projection includes validated parts, accepts normal repo paths, and guards bindings/secrets
        sent = dict(self.card(row, mid=88), epoch=1)
        facts = om_status._live_owner_card(sent, 1, self.now + 1)
        self.assertEqual(facts['parts'], parts)

        # Older cards still project their recorded parts. New shell requests belong on the Workboard.
        command_part = {'kind': 'command', 'where': 'on dev, in your own SSH shell',
                        'text': 'git -C /home/j3w1/dev/os status --short'}
        with self.assertRaisesRegex(q.Refused, 'Workboard owner step'):
            self.service.internal({
                'v': 1, 'op': 'owner.ask', 'reference': 'repo-path-cmd',
                'question': 'Check the rollout plan?',
                'options': ['Proceed', 'Hold'], 'recommend': 0,
                'parts': [command_part], 'sender': ATTRIBUTION,
            }, WHO, Peer())
        repo_sent = dict(sent, parts=[command_part])
        repo_sent['source'] = dict(repo_sent['source'], observed=dict(
            repo_sent['source'].get('observed', {}), worktreePath='/home/j3w1/dev/os'))
        repo_facts = om_status._live_owner_card(repo_sent, 1, self.now + 1)
        self.assertEqual(repo_facts['parts'], [command_part])

        # Exact sensitive bindings remain protected on Needs you across raw, URL/HTML-decoded, and obfuscated forms
        sent_with_bindings = dict(
            sent,
            source=dict(sent['source'], answer_run='run_exact_binding',
                        observed=dict(sent['source'].get('observed', {}),
                                      handle='term_exact_binding', incarnationId='inc_exact_binding',
                                      tabId='tab_exact_binding', leafId='leaf_exact_binding')),
        )
        owner_str = str(sent_with_bindings['card']['owner'])
        req_id = sent_with_bindings['id']
        nonce = sent_with_bindings['card']['nonce']
        retry_id = sent_with_bindings['delivery']['retry_id']
        for label, bad_text in (
            ('request_id', 'Id ' + req_id),
            ('request_id_url_escaped', 'Id ' + req_id[:2] + '%2D' + req_id[3:]),
            ('nonce', 'Nonce ' + nonce),
            ('nonce_html_escaped', 'Nonce ' + f'&#{ord(nonce[0])};' + nonce[1:]),
            ('retry_id', 'Retry ' + retry_id),
            ('answer_run', 'Run ' + sent_with_bindings['source']['answer_run']),
            ('answer_run_url_escaped', 'Run run%5Fexact_binding'),
            ('answer_run_html_escaped', 'Run run&#95;exact_binding'),
            ('answer_run_backtick_escaped', 'Run run`_exact_binding'),
            ('answer_run_backslash_escaped', 'Run run\\_exact_binding'),
            ('answer_run_html_url_escaped', 'Run run&#37;5Fexact_binding'),
            ('answer_run_url_html_escaped', 'Run run%26%2395%3Bexact_binding'),
            ('sender_handle', 'Handle ' + sent_with_bindings['source']['observed']['handle']),
            ('sender_handle_url_escaped', 'Handle term%5Fexact_binding'),
            ('incarnation', 'Inc ' + sent_with_bindings['source']['observed']['incarnationId']),
            ('incarnation_html_escaped', 'Inc inc&#95;exact_binding'),
            ('tab_id', 'Tab ' + sent_with_bindings['source']['observed']['tabId']),
            ('leaf_id', 'Leaf ' + sent_with_bindings['source']['observed']['leafId']),
            ('owner_id', 'Owner ' + owner_str),
            ('owner_id_url_escaped', 'Owner ' + f'%{ord(owner_str[0]):02X}' + owner_str[1:]),
            ('owner_id_html_escaped', 'Owner ' + f'&#{ord(owner_str[0])};' + owner_str[1:]),
        ):
            with self.subTest(leaked=label):
                leaked = dict(sent_with_bindings, parts=[{'kind': 'instruction', 'text': bad_text}])
                with self.assertRaisesRegex(ValueError, 'private data'):
                    om_status._live_owner_card(leaked, 1, self.now + 1)

        # Innocuous text and previously accepted strings (URL/HTML escapes, escaped regexes, repo paths and env vars)
        # stay projected on the bound card, matching published release om_redact.credential_literals unchanged.
        from om_redact import credential_literals

        innocuous_parts = [
            {'kind': 'instruction', 'text': 'Check status at https://example.com/a%20b?x=1&amp;y=2 first.'},
            {'kind': 'instruction', 'text': 'Run with password%3DHunter2%21x'},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell',
             'text': 'rg -n "run_|term_|oq-" /home/j3w1/dev/os/tests'},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell',
             'text': r"rg -n 'Authorization\: Bearer [[:alnum:]_-]+' tests"},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell',
             'text': r"rg -n 'password\=[A-Za-z0-9]+' tests"},
            {'kind': 'command', 'where': 'on dev, in your own SSH shell',
             'text': 'API_TOKEN="$TOKEN" ORCA_TERMINAL_HANDLE="$HANDLE" ./check'},
            {'kind': 'prompt', 'to': 'Director tab', 'text': 'Authorization&#58; Bearer abcdef1234567890'},
        ]
        for part in innocuous_parts:
            for field in ('where', 'to', 'text'):
                if field in part:
                    self.assertEqual(credential_literals(part[field]), [], part)
        innocuous_facts = om_status._live_owner_card(dict(sent_with_bindings, parts=innocuous_parts), 1, self.now + 1)
        self.assertEqual(innocuous_facts['parts'], innocuous_parts)

        # Credential literals flagged by published release credential_literals (raw literals, release-native pairing URLs,
        # and inherited header-regex matches) injected into stored parts are rejected across all part kinds and labels.
        raw_hdr = 'Authorization: Bearer abcdef1234567890'
        for label, bad_part in (
            ('github_token', {'kind': 'instruction', 'text': 'Token ghp_' + 'a' * 36}),
            ('literal_password', {'kind': 'instruction', 'text': 'Run with password=Hunter2!x'}),
            ('literal_header', {'kind': 'instruction', 'text': raw_hdr}),
            ('train_pair_url_escaped', {'kind': 'instruction', 'text': 'Pair orca%3a%2f%2fpair/abc12345'}),
            ('command_where_header', {'kind': 'command', 'where': raw_hdr, 'text': 'git status --short'}),
            ('command_text_header', {'kind': 'command', 'where': 'on dev',
                                     'text': "curl -H '" + raw_hdr + "' https://example.com"}),
            ('prompt_to_header', {'kind': 'prompt', 'to': raw_hdr, 'text': 'Check status.'}),
            ('prompt_text_token', {'kind': 'prompt', 'to': 'Director tab', 'text': 'Token ghp_' + 'a' * 36}),
            ('inherited_regex_posix_single',
             {'kind': 'command', 'where': 'on dev', 'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests"}),
            ('inherited_regex_posix_double',
             {'kind': 'command', 'where': 'on dev', 'text': 'rg -n "Authorization: Bearer [[:alnum:]_-]+" tests'}),
            ('inherited_regex_explicit_single',
             {'kind': 'command', 'where': 'on dev', 'text': "rg -n 'Authorization: Bearer [A-Za-z0-9_-]+' tests"}),
            ('inherited_regex_explicit_double',
             {'kind': 'command', 'where': 'on dev', 'text': 'rg -n "Authorization: Bearer [A-Za-z0-9_-]+" tests'}),
            ('coexisting_regex_and_raw_header',
             {'kind': 'command', 'where': 'on dev',
              'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests && curl -H 'Authorization: Bearer abcdef1234567890' https://example.com"}),
            ('coexisting_regex_and_token',
             {'kind': 'command', 'where': 'on dev',
              'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests # ghp_" + 'a' * 36}),
            ('hybrid_regex_and_literal_token',
             {'kind': 'command', 'where': 'on dev',
              'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+abcdef1234567890' tests"}),
            ('bracketed_synthetic_secret',
             {'kind': 'command', 'where': 'on dev',
              'text': "rg -n 'Authorization: Bearer [realSecret12345]+' tests"}),
        ):
            with self.subTest(secret=label):
                self.assertTrue(any(credential_literals(v) for k, v in bad_part.items() if k != 'kind'), label)
                leaked = dict(sent, parts=[bad_part])
                with self.assertRaisesRegex(ValueError, 'parts unavailable'):
                    om_status._live_owner_card(leaked, 1, self.now + 1)

        malformed = dict(sent, parts=[{'kind': 'command', 'text': 'sudo reboot'}])
        with self.assertRaisesRegex(ValueError, 'parts unavailable'):
            om_status._live_owner_card(malformed, 1, self.now + 1)

    def test_question_card_refuses_invalid_oversized_secret_and_disallowed_parts(self):
        secret = 'ghp_' + 'z' * 36
        cases = [
            ('null_parts', None, '1 to 10 typed parts'),
            ('empty_parts', [], '1 to 10 typed parts'),
            ('missing_kind', [{'text': 'Read this'}], 'instruction, command or prompt'),
            ('command_missing_where', [{'kind': 'command', 'text': 'sudo systemctl reboot'}], '--instruction'),
            ('prompt_missing_to', [{'kind': 'prompt', 'text': 'Check status'}], 'requires to'),
            ('prose_in_command', [{'kind': 'command', 'where': 'on dev', 'text': 'Approve it on Telegram.'}], 'prose'),
            ('prose_a_reboot', [{'kind': 'command', 'where': 'on dev', 'text': 'A reboot is needed'}], 'prose'),
            ('prose_i_approve', [{'kind': 'command', 'where': 'on dev', 'text': 'I will approve it'}], 'prose'),
            ('prose_newline', [{'kind': 'command', 'where': 'on dev', 'text': 'Approve\nit on Telegram'}], 'prose'),
            ('prose_blank_line', [{'kind': 'command', 'where': 'on dev', 'text': 'Approve\n\nit on Telegram'}], 'prose'),
            ('secret_in_part', [{'kind': 'instruction', 'text': 'Token ' + secret}], 'nonsecret'),
            ('raw_password', [{'kind': 'instruction', 'text': 'Run with password=Hunter2!x'}], 'nonsecret'),
            ('raw_header', [{'kind': 'instruction', 'text': 'Authorization: Bearer abcdef1234567890'}], 'nonsecret'),
            ('train_pair_url_escaped', [{'kind': 'instruction', 'text': 'Pair orca%3a%2f%2fpair/abc12345'}], 'nonsecret'),
            ('command_where_secret', [{'kind': 'command', 'where': 'Authorization: Bearer abcdef1234567890',
                                       'text': 'git status --short'}], 'nonsecret'),
            ('prompt_to_secret', [{'kind': 'prompt', 'to': 'Token ' + secret, 'text': 'Check status.'}], 'nonsecret'),
            ('prompt_text_secret', [{'kind': 'prompt', 'to': 'Director tab',
                                     'text': 'Authorization: Bearer abcdef1234567890'}], 'nonsecret'),
            ('inherited_regex_posix_single',
             [{'kind': 'command', 'where': 'on dev',
               'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests"}],
             'nonsecret'),
            ('inherited_regex_explicit_double',
             [{'kind': 'command', 'where': 'on dev',
               'text': 'rg -n "Authorization: Bearer [A-Za-z0-9_-]+" tests'}],
             'nonsecret'),
            ('coexisting_regex_and_raw_header',
             [{'kind': 'command', 'where': 'on dev',
               'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+' tests && curl -H 'Authorization: Bearer abcdef1234567890' https://example.com"}],
             'nonsecret'),
            ('hybrid_regex_and_literal_token',
             [{'kind': 'command', 'where': 'on dev',
               'text': "rg -n 'Authorization: Bearer [[:alnum:]_-]+abcdef1234567890' tests"}],
             'nonsecret'),
            ('bracketed_synthetic_secret',
             [{'kind': 'command', 'where': 'on dev',
               'text': "rg -n 'Authorization: Bearer [realSecret12345]+' tests"}],
             'nonsecret'),
            ('sign_in_in_part', [{'kind': 'instruction', 'text': 'Please sign in to GitHub now'}], 'browser_login'),
            ('oversized_card', [{'kind': 'instruction', 'text': 'x' * 1500},
                                {'kind': 'instruction', 'text': 'y' * 1000}], '2400-character card limit'),
            # Astral text (2 UTF-16 code units per char): 1100 + 1000 = 2100 code points, 4200+ UTF-16 units
            ('astral_oversized_card', [{'kind': 'instruction', 'text': '\U0001f680' * 1200}], '2400-character card limit'),
        ]
        for name, bad_parts, snippet in cases:
            with self.subTest(case=name), self.assertRaises(q.Refused) as caught:
                self.service.internal({
                    'v': 1, 'op': 'owner.ask', 'reference': 'bad-' + name,
                    'question': 'Proceed with this rollout?',
                    'options': ['Yes', 'No'], 'recommend': 0,
                    'parts': bad_parts, 'sender': ATTRIBUTION,
                }, WHO, Peer())
            self.assertIn(snippet, str(caught.exception))
            self.assertNotIn(secret, str(caught.exception))

        # Omitted parts (historical card shape) stays valid and records no parts key
        omitted = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'omitted-parts',
            'question': 'Proceed without parts?',
            'options': ['Yes', 'No'], 'recommend': 0,
            'sender': ATTRIBUTION,
        }, WHO, Peer())
        self.assertTrue(omitted['ok'])
        self.assertNotIn('parts', omitted['request'])

        # Astral question + parts that previously slipped under 2400 Python chars and split Telegram (>4096 UTF-16)
        with self.assertRaisesRegex(q.Refused, '2400-character card limit'):
            self.service.internal({
                'v': 1, 'op': 'owner.ask', 'reference': 'astral-split',
                'question': '\U0001f680' * 1100,
                'options': ['Yes', 'No'], 'recommend': 0,
                'parts': [{'kind': 'instruction', 'text': '\U0001f680' * 1000}],
                'sender': ATTRIBUTION,
            }, WHO, Peer())

        # Admitted astral question + parts stays a single Telegram message
        import om_telegram_relay as relay
        astral_ok = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'astral-fits',
            'question': '\U0001f680' * 550,
            'options': ['Yes', 'No'], 'recommend': 0,
            'parts': [{'kind': 'instruction', 'text': '\U0001f680' * 550}],
            'sender': ATTRIBUTION,
        }, WHO, Peer())
        self.assertTrue(astral_ok['ok'])
        rendered_html = relay.Relay._owner_text(astral_ok['request'])
        self.assertEqual(len(relay.telegram_parts(rendered_html)), 1)

        # Parts are refused with readback
        with self.assertRaisesRegex(q.Refused, 'Readback'):
            self.service.internal({
                'v': 1, 'op': 'owner.ask', 'reference': 'rb-parts',
                'question': 'Proceed?', 'readback': True,
                'parts': [{'kind': 'instruction', 'text': 'Read this.'}], 'sender': ATTRIBUTION,
            }, WHO, Peer())

        # DRAINED stays accepted as a typed command word
        drained = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'drained-cmd',
            'question': 'Type the confirmation word?',
            'options': ['Done', 'Hold'], 'recommend': 0,
            'parts': [{'kind': 'command', 'where': 'in Telegram', 'text': 'DRAINED'}],
            'sender': ATTRIBUTION,
        }, WHO, Peer())
        self.assertTrue(drained['ok'])
        self.assertEqual(drained['request']['parts'], [{'kind': 'command', 'where': 'in Telegram', 'text': 'DRAINED'}])

        # U+FEFF and odd Unicode whitespace are refused before recording in both labels and bodies
        before_blank = len(self.requests.rows())
        for idx, ws in enumerate(('\ufeff', ' \ufeff\t', '\u00a0', '\u1680', '\u2003', '\u202f', '\u3000', '\x85', '\u2028')):
            for kind_case, bad_part in (
                ('instruction_text', {'kind': 'instruction', 'text': ws}),
                ('command_where', {'kind': 'command', 'where': ws, 'text': 'git status --short'}),
                ('command_text', {'kind': 'command', 'where': 'on dev', 'text': ws}),
                ('prompt_to', {'kind': 'prompt', 'to': ws, 'text': 'Check status.'}),
                ('prompt_text', {'kind': 'prompt', 'to': 'Director tab', 'text': ws}),
            ):
                with self.subTest(ws=repr(ws), field=kind_case), self.assertRaises(q.Refused):
                    self.service.internal({
                        'v': 1, 'op': 'owner.ask', 'reference': f'blank-{idx}-{kind_case}',
                        'question': 'Proceed with this rollout?',
                        'options': ['Yes', 'No'], 'recommend': 0,
                        'parts': [bad_part], 'sender': ATTRIBUTION,
                    }, WHO, Peer())
        self.assertEqual(len(self.requests.rows()), before_blank, 'nothing recorded on blank part refusal')

        # Valid Unicode labels and bodies are admitted
        unicode_parts = [
            {'kind': 'instruction', 'text': '确认 Telegram 卡片（Écris le plan）。'},
            {'kind': 'prompt', 'to': 'Director 标签页', 'text': '继续发布。'},
        ]
        unicode_ok = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': 'unicode-parts-ok',
            'question': 'Confirm Unicode parts?',
            'options': ['Yes', 'No'], 'recommend': 0,
            'parts': unicode_parts, 'sender': ATTRIBUTION,
        }, WHO, Peer())
        self.assertTrue(unicode_ok['ok'])
        self.assertEqual(unicode_ok['request']['parts'], unicode_parts)

        # Multiline commands are also refused after the shared part validation.
        with self.assertRaisesRegex(q.Refused, 'Workboard owner step'):
            self.service.internal({
                'v': 1, 'op': 'owner.ask', 'reference': 'multiline-shell',
                'question': 'Proceed with the rollout?',
                'options': ['Yes', 'No'], 'recommend': 0,
                'parts': [{'kind': 'command', 'where': 'on dev, in your own SSH shell',
                           'text': 'cd /home/j3w1/dev/os\ngit status --short'}],
                'sender': ATTRIBUTION,
            }, WHO, Peer())

    def test_a5_4_json_unpaired_surrogates_refused_with_one_line_refused_before_encoders(self):
        before = len(self.requests.rows())
        sender_json = json.dumps(ATTRIBUTION)
        payloads = (
            ('question', f'{{"v":1,"op":"owner.ask","reference":"s-q","question":"Proceed \\ud800 now?",'
                         f'"options":["Yes","No"],"recommend":0,"sender":{sender_json}}}'),
            ('reference', f'{{"v":1,"op":"owner.ask","reference":"s-\\ud800","question":"Proceed with rollout?",'
                          f'"options":["Yes","No"],"recommend":0,"sender":{sender_json}}}'),
            ('option', f'{{"v":1,"op":"owner.ask","reference":"s-opt","question":"Proceed with rollout?",'
                       f'"options":["Yes \\udfff","No"],"recommend":0,"sender":{sender_json}}}'),
            ('instruction_text', f'{{"v":1,"op":"owner.ask","reference":"s-inst","question":"Proceed with rollout?",'
                                 f'"options":["Yes","No"],"recommend":0,'
                                 f'"parts":[{{"kind":"instruction","text":"Check \\ud800 first."}}],'
                                 f'"sender":{sender_json}}}'),
            ('command_where', f'{{"v":1,"op":"owner.ask","reference":"s-where","question":"Proceed with rollout?",'
                              f'"options":["Yes","No"],"recommend":0,'
                              f'"parts":[{{"kind":"command","where":"on dev \\ud800","text":"ls"}}],'
                              f'"sender":{sender_json}}}'),
            ('command_text', f'{{"v":1,"op":"owner.ask","reference":"s-cmd","question":"Proceed with rollout?",'
                             f'"options":["Yes","No"],"recommend":0,'
                             f'"parts":[{{"kind":"command","where":"on dev","text":"echo \\udfff"}}],'
                             f'"sender":{sender_json}}}'),
            ('prompt_to', f'{{"v":1,"op":"owner.ask","reference":"s-to","question":"Proceed with rollout?",'
                          f'"options":["Yes","No"],"recommend":0,'
                          f'"parts":[{{"kind":"prompt","to":"Director \\ud800","text":"Continue."}}],'
                          f'"sender":{sender_json}}}'),
            ('prompt_text', f'{{"v":1,"op":"owner.ask","reference":"s-prompt","question":"Proceed with rollout?",'
                            f'"options":["Yes","No"],"recommend":0,'
                            f'"parts":[{{"kind":"prompt","to":"Director tab","text":"Check \\ud800."}}],'
                            f'"sender":{sender_json}}}'),
        )
        for label, raw in payloads:
            with self.subTest(field=label):
                req = json.loads(raw)
                with self.assertRaises(q.Refused) as caught:
                    self.service.internal(req, WHO, Peer())
                msg = str(caught.exception)
                self.assertNotIn('\n', msg)
                self.assertTrue(msg)
        self.assertEqual(len(self.requests.rows()), before, 'nothing recorded on surrogate refusal')


class OwnerWaitAnswerVerificationTests(unittest.TestCase):
    """#892: owner:<oq> wait answer evidence classification and zero-wake courier guard."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.now = 1_795_000_000.0
        self.store = st.Store(self.base / 'admin', self.base / 'anchor/instance')
        self.store.init()
        self.requests = q.Requests(self.store, clock=lambda: self.now)

    def _create_sent_card(self, ref, *, message_id=100, options=('Yes', 'No')):
        row = self.requests.create(
            thread={'project': 'os', 'task': 'owner-card-flag-892', 'route': 'standalone',
                    'host': 'local', 'terminal': 'term_1', 'incarnation': 'inc_1'},
            source={'kind': 'orca', 'answer_run': 'run_1234567890ab'},
            reference=ref, question='Proceed?', options=list(options), epoch=1,
        )
        self.requests.claim_card(row['id'])
        return self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=message_id, owner=OWNER)

    def test_verified_unverified_open_and_unavailable_states_are_distinguishable(self):
        open_row = self._create_sent_card('open-1', message_id=101)
        verified_tap = self._create_sent_card('verified-tap', message_id=102)
        verified_tap = self.requests.answer(
            nonce=verified_tap['card']['nonce'], message_id=102, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': 202, 'message_id': 102, 'date': int(self.now)}, option=0,
        )
        verified_reply = self._create_sent_card('verified-reply', message_id=103)
        verified_reply = self.requests.answer(
            nonce=verified_reply['card']['nonce'], message_id=103, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': 203, 'message_id': 104, 'date': int(self.now)}, answer='Go ahead',
        )
        phantom_no_source = self._create_sent_card('phantom-no-source', message_id=105)
        phantom_no_source = self.requests.update(
            phantom_no_source['id'],
            lambda r: r.update(state='answered', answer='Yes', answer_source=None, answered_at=self.now),
        )
        phantom_bad_source = self._create_sent_card('phantom-bad-source', message_id=106)
        phantom_bad_source = self.requests.update(
            phantom_bad_source['id'],
            lambda r: r.update(state='answered', answer='Yes', answer_source={'kind': 'manual'}, answered_at=self.now),
        )
        phantom_no_answer = self._create_sent_card('phantom-no-answer', message_id=107)
        phantom_no_answer = self.requests.update(
            phantom_no_answer['id'],
            lambda r: r.update(
                state='answered', answer=None, answered_at=self.now,
                answer_source={'kind': 'telegram', 'update_id': 207, 'message_id': 107, 'date': int(self.now)},
            ),
        )
        phantom_invalidated = self._create_sent_card('phantom-invalidated', message_id=108)
        phantom_invalidated = self.requests.answer(
            nonce=phantom_invalidated['card']['nonce'], message_id=108, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': 208, 'message_id': 108, 'date': int(self.now)}, option=0,
        )
        phantom_invalidated = self.requests.update(
            phantom_invalidated['id'],
            lambda r: r['delivery'].update(invalidated='superseded'),
        )

        rows = self.requests.rows()
        self.assertEqual(q.owner_wait_answer_state(open_row['id'], rows), 'open')
        self.assertEqual(q.owner_wait_answer_state(verified_tap['id'], rows), 'verified')
        self.assertEqual(q.owner_wait_answer_state(verified_reply['id'], rows), 'verified')
        for phantom in (phantom_no_source, phantom_bad_source, phantom_no_answer, phantom_invalidated):
            with self.subTest(ref=phantom['reference']):
                self.assertFalse(q.verified_answer_evidence(phantom))
                self.assertEqual(q.owner_wait_answer_state(phantom['id'], rows), 'unverified')
                self.assertFalse(q.delivery_due(phantom, self.now))

        missing_id = 'oq-' + 'a' * 24
        self.assertEqual(q.owner_wait_answer_state(missing_id, rows), 'unavailable')
        self.assertEqual(q.owner_wait_answer_state(open_row['id'], None), 'unavailable')
        self.assertEqual(q.owner_wait_answer_state('not-an-oq', rows), 'unavailable')

    def test_courier_never_wakes_or_delivers_unverified_answered_card(self):
        phantom = self._create_sent_card('phantom-courier', message_id=120)
        phantom = self.requests.update(
            phantom['id'],
            lambda r: r.update(state='answered', answer='Yes', answer_source=None, answered_at=self.now),
        )
        admin = types.SimpleNamespace(
            store=self.store, wall=lambda: self.now, registered=['os'],
            state=lambda: {'mode': 'normal', 'setup': True, 'epoch': 1},
            ready=lambda: True, relay=lambda req: {'ok': True},
        )
        native = unittest.mock.MagicMock()
        service = q.Service(admin, native=native)
        result = service.deliver(phantom['id'])
        self.assertEqual(result['state'], 'answered')
        self.assertIsNone(result['delivery'].get('attempted_at'))
        self.assertIsNone(result['delivery'].get('receipt'))
        native.assert_not_called()

    def test_invalidated_unknown_attempted_answer_settles_final_without_sending(self):
        row = self._create_sent_card('invalidated-unknown', message_id=121)
        row = self.requests.update(row['id'], lambda r: r['source'].update(observed=dict(SENDER)))
        row = self.requests.answer(
            nonce=row['card']['nonce'], message_id=121, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': 221, 'message_id': 121, 'date': int(self.now)}, option=0,
        )
        row = self.requests.update(
            row['id'],
            lambda r: (r.update(state='unknown'), r['delivery'].update(
                attempted_at=self.now, invalidated='superseded',
                mail={'to': 'run:run_1234567890ab', 'subject': 'CE owner answer: ' + r['id'],
                      'text_sha256': '0' * 64, 'retry_request': r['delivery']['retry_id']},
            )),
        )
        self.assertFalse(q.verified_answer_evidence(row))
        self.assertTrue(q.delivery_due(row, self.now))
        admin = types.SimpleNamespace(
            store=self.store, wall=lambda: self.now, registered=['os'],
            state=lambda: {'mode': 'normal', 'setup': True, 'epoch': 1},
            ready=lambda: True, relay=lambda req: {'ok': True},
        )
        native = unittest.mock.MagicMock()
        service = q.Service(admin, native=native)
        settled = service.deliver(row['id'])
        self.assertEqual(settled['state'], 'unknown')
        self.assertTrue(settled['delivery'].get('final'))
        self.assertFalse(q.delivery_due(settled, self.now))
        native.assert_not_called()

        unverified = self._create_sent_card('invalidated-unverified', message_id=122)
        unverified = self.requests.update(
            unverified['id'],
            lambda r: (r.update(state='unknown', answer='Yes', answer_source=None, answered_at=self.now),
                       r['delivery'].update(attempted_at=self.now, invalidated='superseded')),
        )
        self.assertFalse(q.delivery_due(unverified, self.now))
        untouched = service.deliver(unverified['id'])
        self.assertEqual(untouched['state'], 'unknown')
        self.assertFalse(untouched['delivery'].get('final'))
        native.assert_not_called()

    def test_readback_view_exposes_has_parts(self):
        plain = self.requests.create(
            thread=dict(THREAD),
            source={'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER},
            reference='plain-readback',
            question='Which fixture?',
            options=['Local', 'Staging'],
        )
        self.assertIs(q._readback_view(plain)['has_parts'], False)
        multipart = self.requests.create(
            thread=dict(THREAD),
            source={'kind': 'orca', 'supplied': ATTRIBUTION, 'observed': SENDER},
            reference='multipart-readback',
            question='Which fixture?',
            options=['Local', 'Staging'],
            parts=[{'kind': 'instruction', 'text': 'Extra condition.'}],
        )
        self.assertIs(q._readback_view(multipart)['has_parts'], True)


class CoordinatorCardSuccessorTests(RoleAnswerCase):
    def setUp(self):
        super().setUp()
        import om_pod_reads as pod

        self.wt = str(c.HOME / 'worktrees/fixture/issue-42')
        self.old = self.native.add_terminal('term_original', incarnation='inc-old', worktree=self.wt, run_id='run_job')
        self.card = self._ask('term_original')['request']
        self.wait = pod.Wait('issue-42', 'owner', self.card['id'], NOW)
        self.job = pod.Row('issue-42', 'j3w1/fixture', worktree=self.wt, run='run_job', waits=(self.wait,))
        self.jobs = [self.job]
        self.native.pod_objectives = lambda **kw: self.jobs
        self.native.pod_objective = lambda oid, **kw: None

    def switch(self):
        self.native.terminals.pop('term_original', None)
        self.native.add_terminal('term_successor', incarnation='inc-new', worktree=self.wt, agent='claude',
                                 tab='new', leaf='pane', run_id='run_job')
        self.native.runs['run_job'].update(consumer_generation=2, coordinator_pane_key='new:pane')

    def deliver(self):
        return self.service.deliver(self.card['id'])

    def test_answer_before_switch_preserves_source_and_requires_successor_ack(self):
        answered = self._bind_and_answer(self.card)
        self.switch()
        delivered = self.deliver()
        self.assertEqual(delivered['state'], 'delivered')
        self.assertEqual(delivered['source'], answered['source'])
        self.assertEqual(delivered['thread'], answered['thread'])
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_job')
        ack = {'v': 1, 'op': 'owner.ack', 'id': self.card['id'], 'retry_id': answered['delivery']['retry_id'],
               'sender': self._sender_attr('term_successor')}
        with self.assertRaises(q.Refused):
            self.service.internal(dict(ack, retry_id='other'), WHO, Peer())
        result = self.service.internal(ack, WHO, Peer())
        self.assertEqual(result['request']['delivery']['receipt']['stage'], 'asker_acknowledged')

    def test_answer_during_gap_revisited_at_23_hours_from_answer(self):
        self.native.terminals.pop('term_original')
        self.now += 3 * 3600
        self._bind_and_answer(self.card)
        orphan = self.deliver()
        self.assertTrue(q.is_orphaned_answer(orphan))
        self.switch()
        self.now += 23 * 3600
        self.assertTrue(q.delivery_due(orphan, self.now))
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_25_hours_stays_manual_but_proved_closed_job_retires_without_mail(self):
        self._bind_and_answer(self.card)
        self.switch()
        self.now += 25 * 3600
        self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.jobs.clear()
        self.native.pod_objective = lambda oid, **kw: dict(state='closed', objective=oid, run='run_job', worktree=self.wt)
        self.assertEqual(self.deliver()['state'], 'superseded')
        self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))

    def test_after_switch_whole_seat_uses_unique_wait_and_refuses_siblings(self):
        from dataclasses import replace
        self.switch()
        self._bind_and_answer(self.card)
        sibling = replace(self.job, objective='second', worktree=self.wt + '-second',
                          waits=(replace(self.wait, objective='second'),))
        for jobs in ([self.job, sibling], [replace(self.job, run='run_other')],
                     [replace(self.job, repository='j3w1/other')], [replace(self.job, waits=None)]):
            with self.subTest(jobs=jobs):
                self.jobs[:] = jobs
                self.assertNotEqual(self.deliver()['state'], 'delivered')
        self.jobs[:] = [replace(self.job, waits=()), sibling]
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_operator_close_requires_matching_incarnation_and_complete_matching_runtime(self):
        self.switch()
        self._bind_and_answer(self.card)
        self.old.update(connected=False, writable=False, orphaned=True, exitCause={'kind': 'operator_close'})
        self.native.terminals['term_original'] = self.old
        original = self.native.orca
        for fault in ('incarnation', 'runtime', 'truncated', 'failed', 'live', 'disconnected_not_closed', 'non_close_exit'):
            def orca(*words, **kw):
                reply = original(*words, **kw)
                if words[:2] == ('terminal', 'list'):
                    if fault == 'runtime':
                        reply['_meta']['runtimeId'] = 'other'
                    if fault == 'truncated':
                        reply['result']['truncated'] = True
                    if fault == 'failed':
                        return {'ok': False}
                if words[:2] == ('terminal', 'show') and words[-1] == 'term_original':
                    if fault == 'incarnation':
                        reply['result']['terminal']['incarnationId'] = 'other'
                    if fault == 'live':
                        reply['result']['terminal'].update(connected=True, orphaned=False, writable=True)
                    if fault == 'disconnected_not_closed':
                        reply['result']['terminal'].pop('exitCause', None)
                    if fault == 'non_close_exit':
                        reply['result']['terminal']['exitCause'] = {'kind': 'disconnect'}
                return reply
            with self.subTest(fault), patch.object(self.native, 'orca', side_effect=orca):
                self.assertNotEqual(self.deliver()['state'], 'delivered')
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_closed_folder_namesake_does_not_retire_another_jobs_answer(self):
        from dataclasses import replace
        self._bind_and_answer(self.card)
        self.switch()
        self.native.pod_objective = lambda oid, **kw: dict(state='closed', objective=oid, run='run_job', worktree=self.wt)
        sibling = replace(self.job, objective='issue-42-v4', waits=())
        for job in (sibling, replace(sibling, worktree=self.wt + '-second'), replace(sibling, run='run_other')):
            with self.subTest(job=job):
                self.jobs[:] = [job]
                self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.jobs.clear()
        self.assertEqual(self.deliver()['state'], 'superseded')
        self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))

    def test_broker_cleanup_failure_during_final_pod_read_allows_one_later_send(self):
        from om_hermes_broker import ReadCleanupUnknown

        self._bind_and_answer(self.card)
        self.native.terminals.pop('term_original')
        self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.switch()
        def jobs(**kw):
            if self.requests.get(self.card['id'])['delivery'].get('attempted_at'):
                raise ReadCleanupUnknown('fixture.service')
            return self.jobs
        with patch.object(self.native, 'pod_objectives', side_effect=jobs):
            result = self.deliver()
        self.assertTrue(q.is_orphaned_answer(result))
        for field in ('attempted_at', 'mail', 'successor'):
            self.assertNotIn(field, result['delivery'])
        self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))
        self.assertEqual(self.deliver()['state'], 'delivered')
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls), 1)

    def test_unconfirmed_cleanup_does_not_prove_terminal_absence(self):
        from om_hermes_broker import ReadCleanupUnknown

        old = self.native.terminals.pop('term_original')
        original = self.native.orca
        for verb in ('show', 'list'):
            def orca(*words, **kw):
                if words[:2] == ('terminal', verb):
                    raise ReadCleanupUnknown('fixture.service')
                return original(*words, **kw)
            with self.subTest(verb), patch.object(self.native, 'orca', side_effect=orca):
                self.assertIsNone(q.prove_sender_terminal_gone(self.native, old))

    def test_missing_run_after_successor_exit_keeps_original_exit_proof(self):
        answered = self._bind_and_answer(self.card)
        self.switch()
        def refuse(*args, **kwargs):
            self.native.terminals.pop('term_successor')
            self.native.runs.pop('run_job')
            return {'state': 'failed', 'code': 'run_not_found'}
        with patch('om_admin_fam_pod.send_to_run', side_effect=refuse) as send:
            result = self.deliver()
            self.assertTrue(q.is_orphaned_answer(result))
            self.assertEqual(result['source'], answered['source'])
            proof = result['delivery']['orphaned']
            self.assertEqual((proof['terminal'], proof['incarnation']), ('term_original', 'inc-old'))
            self.assertNotIn('successor', result['delivery'])
            self.deliver()
            send.assert_called_once()

    def test_missing_run_while_successor_is_live_does_not_leave_an_ack_target(self):
        self._bind_and_answer(self.card)
        self.switch()
        with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'failed', 'code': 'run_not_found'}):
            result = self.deliver()
        self.assertTrue(q.is_orphaned_answer(result))
        self.assertNotIn('successor', result['delivery'])
        with self.assertRaises(q.Refused):
            self.service.internal(dict(v=1, op='owner.ack', id=self.card['id'],
                retry_id=result['delivery']['retry_id'], sender=self._sender_attr('term_successor')), WHO, Peer())

    def test_pre_epoch_orphan_does_not_schedule_successor_pickup(self):
        self._bind_and_answer(self.card)
        self.native.terminals.pop('term_original')
        orphan = self.deliver()
        self.assertTrue(q.is_orphaned_answer(orphan))
        self.assertFalse(q.delivery_due(dict(orphan, epoch=None), self.now + 7200))

    def test_failed_last_job_read_releases_the_unsent_intent_for_the_next_pass(self):
        import subprocess
        import om_coordinator_launch as launch
        self._bind_and_answer(self.card)
        self.native.terminals.pop('term_original')
        self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.switch()
        for error in (KeyError('objective'), TypeError(), AttributeError(), launch.Refused('coordinator_active'),
                      subprocess.TimeoutExpired('pod', 15), OSError()):
            def jobs(**kw):
                if self.requests.get(self.card['id'])['delivery'].get('attempted_at'):
                    raise error
                return self.jobs
            with self.subTest(error=error), patch.object(self.native, 'pod_objectives', side_effect=jobs):
                row = self.deliver()
                self.assertTrue(q.is_orphaned_answer(row))
                for key in ('attempted_at', 'mail', 'successor'):
                    self.assertNotIn(key, row['delivery'])
                self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_unreadable_control_during_rollback_leaves_no_successor_acknowledgment(self):
        self._bind_and_answer(self.card)
        self.switch()
        original = self.admin.state
        failing = False
        def state():
            if failing:
                raise st.StoreError('control temporarily unreadable')
            return original()
        def jobs(**kw):
            nonlocal failing
            if self.requests.get(self.card['id'])['delivery'].get('attempted_at'):
                failing = True
                raise OSError('last read failed')
            return self.jobs
        with patch.object(self.admin, 'state', side_effect=state), patch.object(self.native, 'pod_objectives', side_effect=jobs):
            row = self.deliver()
        self.assertTrue(q.is_orphaned_answer(row))
        self.assertNotIn('successor', row['delivery'])
        self.assertNotIn('attempted_at', row['delivery'])
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_owner_only_scope_keeps_its_job_without_a_delegated_binding(self):
        from dataclasses import replace
        self.native.pod_objective = lambda oid, **kw: dict(objective=oid, state='open', run='run_job')
        self.card = self.service.internal(dict(v=1, op='owner.ask', reference='owner-scope', question='Which change?',
            options=['Keep it', 'Wait'], recommend=0, sender=self._sender_attr('term_original'),
            pod_card=dict(kind='scope', objective='issue-42', excluded=[]),
            afk=dict(types=['owner', 'hold'], excluded=[])), WHO, Peer())['request']
        row = self._bind_and_answer(self.card, option=0, mid=44)
        self.assertNotIn('pod_card', row)
        self.assertEqual(row['afk']['pod']['objective'], 'issue-42')
        self.switch()
        wait = replace(self.wait, value=row['id'])
        sibling = replace(self.job, objective='other', waits=(replace(wait, objective='other'),))
        self.native.pod_objective = lambda oid, **kw: None
        for jobs in ([sibling], []):
            self.jobs[:] = jobs
            self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.jobs[:] = [replace(self.job, waits=(wait,))]
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_successor_control_read_failures_before_transport_allow_exactly_one_retry(self):
        self._bind_and_answer(self.card)
        self.switch()
        original = self.admin.state
        for fail_at in (1, 2):
            calls = 0
            def state():
                nonlocal calls
                if self.requests._read(self.card['id'])['delivery'].get('attempted_at'):
                    calls += 1
                    if calls == fail_at:
                        raise st.ControlStateError('read_eagain', 'temporary failure')
                return original()
            with self.subTest(fail_at), patch.object(self.admin, 'state', side_effect=state):
                row = self.deliver()
                self.assertTrue(q.is_orphaned_answer(row))
                self.assertNotIn('attempted_at', row['delivery'])
                self.assertNotIn('successor', row['delivery'])
        self.assertEqual(self.deliver()['state'], 'delivered')
        self.assertEqual(sum(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls), 1)

    def test_owner_answer_expires_during_final_run_read_even_with_frozen_watch_clock(self):
        self._bind_and_answer(self.card)
        self.switch()
        self.now += 86399
        tick = self.now
        self.service = q.Service(self.admin, native=self.native, clock=lambda: tick)
        original = self.native.orca
        def orca(*words, **kw):
            if words[:2] == ('orchestration', 'run-show') and self.requests.get(self.card['id'])['delivery'].get('attempted_at'):
                self.now += 2
            return original(*words, **kw)
        with patch.object(self.native, 'orca', side_effect=orca):
            row = self.deliver()
        self.assertGreater(self.now, tick)
        self.assertTrue(q.is_orphaned_answer(row))
        self.assertNotIn('attempted_at', row['delivery'])
        self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))

    def test_unreadable_locked_request_before_transport_does_not_strand_intent(self):
        self._bind_and_answer(self.card)
        self.switch()
        read = self.service.requests._read
        def fail_once(ident, *, strict=False):
            row = read(ident, strict=strict)
            if strict and row['delivery'].get('attempted_at'):
                raise st.StoreError('temporarily unreadable')
            return row
        with patch.object(self.service.requests, '_read', side_effect=fail_once):
            row = self.deliver()
        self.assertTrue(q.is_orphaned_answer(row))
        self.assertNotIn('attempted_at', row['delivery'])
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_final_run_show_requires_unchanged_runtime_and_pane(self):
        self._bind_and_answer(self.card)
        self.switch()
        original = self.native.orca
        for fault in ('runtime', 'pane', 'closed'):
            def orca(*words, **kw):
                reply = original(*words, **kw)
                if words[:2] == ('orchestration', 'run-show') and self.requests.get(self.card['id'])['delivery'].get('attempted_at'):
                    if fault == 'runtime':
                        reply['_meta']['runtimeId'] = 'changed'
                    elif fault == 'closed':
                        reply['result']['run']['status'] = 'closed'
                    else:
                        reply['result']['run']['coordinator_pane_key'] = 'new:different'
                return reply
            with self.subTest(fault), patch.object(self.native, 'orca', side_effect=orca):
                self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_job_or_holder_change_after_intent_keeps_the_answer_unsent(self):
        self._bind_and_answer(self.card)
        self.switch()
        for change in ('wait', 'holder'):
            def jobs(**kw):
                if self.requests.get(self.card['id'])['delivery'].get('attempted_at'):
                    if change == 'wait':
                        return []
                    self.native.runs['run_job']['consumer_generation'] += 1
                return self.jobs
            with self.subTest(change), patch.object(self.native, 'pod_objectives', side_effect=jobs):
                self.assertTrue(q.is_orphaned_answer(self.deliver()))
                self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_wrong_seat_or_current_pane_cannot_receive_the_answer(self):
        self._bind_and_answer(self.card)
        self.switch()
        run = self.native.runs['run_job']
        seat = self.native.terminals['term_successor']
        for obj, fields in ((seat, dict(worktreePath=self.wt + '-other')), (run, dict(legacy=1)),
                            (run, dict(coordinator_pane_key='other:pane')), (run, dict(status='closed'))):
            with patch.dict(obj, fields):
                self.assertTrue(q.is_orphaned_answer(self.deliver()))
        self.assertEqual(self.deliver()['state'], 'delivered')

    def test_sent_lost_receipt_then_switch_never_replays(self):
        answered = self._bind_and_answer(self.card)
        with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'uncertain'}) as send:
            self.assertEqual(self.deliver()['state'], 'unknown')
            self.switch()
            self.native.ledger[answered['delivery']['retry_id']] = dict(state='completed', message='msg_original')
            self.assertEqual(self.deliver()['state'], 'delivered')
            self.deliver()
            send.assert_called_once()


class OrphanedAnswerTests(RoleAnswerCase):
    """#1201: orphaned answered cards stop retrying, allow successor takeover or Director retire, and fail closed."""

    @staticmethod
    def _pinned_peer(pid=4242):
        peer = Peer()
        peer.pid = pid
        return peer

    @contextlib.contextmanager
    def _allow_standing_peer(self):
        import om_admin_callers as callers
        with patch.object(callers, '_verified_standing_caller', return_value=None):
            yield

    def test_live_rebound_director_gets_answer_after_one_incomplete_terminal_read(self):
        handle = 'term_rebound-director'
        terminal = self.native.add_terminal(
            handle, incarnation='inc-rebound', agent='claude', run_id='run_director',
            worktree=str(c.HOME / 'worktrees/os/director'),
        )
        row = self._bind_and_answer(self._ask(handle, ref='rebound-director')['request'], option=0)
        native_orca = self.native.orca
        reads = []

        def orca(*words, **kwargs):
            if words[:2] == ('terminal', 'show') and words[-1] == handle:
                reads.append(words)
                if len(reads) == 1:
                    return self.native._reply(terminal=dict(terminal, agentIdentity=None))
            return native_orca(*words, **kwargs)

        with patch.object(self.native, 'orca', side_effect=orca):
            delivered = self.service.deliver(row['id'])
        self.assertEqual(len(reads), 2)
        self.assertEqual(delivered['state'], 'delivered')
        self.service.deliver(row['id'])
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_director')
        sends = [args for args, _ in self.native.calls if args[:2] == ('orchestration', 'send')]
        self.assertEqual(len(sends), 1)
        retry_id = row['delivery']['retry_id']
        self.assertEqual(sends[0][-1], retry_id)
        ack = self.service.internal({'v': 1, 'op': 'owner.ack', 'id': row['id'],
                                    'retry_id': retry_id, 'sender': self._sender_attr(handle)}, WHO, Peer())
        self.assertEqual(ack['request']['delivery']['receipt']['stage'], 'asker_acknowledged')

    def test_retry_after_recipient_outage_still_requires_the_recorded_incarnation(self):
        handle = 'term_rebound-director'
        terminal = self.native.add_terminal(
            handle, incarnation='inc-rebound', agent='claude', run_id='run_director',
            worktree=str(c.HOME / 'worktrees/os/director'),
        )
        row = self._bind_and_answer(self._ask(handle, ref='recipient-outage')['request'], option=0)
        terminal['incarnationId'] = 'inc-replaced-again'
        native_orca = self.native.orca
        replies = iter([{'ok': False, 'code': 'runtime_timeout', 'outage': True}])

        def orca(*words, **kwargs):
            if words[:2] == ('terminal', 'show'):
                outage = next(replies, None)
                if outage is not None:
                    return outage
            return native_orca(*words, **kwargs)

        with patch.object(self.native, 'orca', side_effect=orca):
            settled = self.service.deliver(row['id'])
        self.assertTrue(settled['delivery'].get('final'))
        self.assertIn('recorded agent identity changed', settled['delivery']['detail'])
        self.assertNotIn('attempted_at', settled['delivery'])
        self.assertIsNone(settled['delivery']['receipt'])
        self.assertFalse(any(args[:2] == ('orchestration', 'send') for args, _ in self.native.calls))

    def test_late_mailbox_receipt_preserves_the_askers_acknowledgment(self):
        handle = 'term_rebound-director'
        self.native.add_terminal(handle, incarnation='inc-rebound', agent='claude', run_id='run_director',
                                 worktree=str(c.HOME / 'worktrees/os/director'))
        for checkpoint in ('send', 'readback'):
            with self.subTest(checkpoint=checkpoint):
                row = self._bind_and_answer(self._ask(handle, ref='ack-during-' + checkpoint)['request'],
                                            option=0, mid=90 if checkpoint == 'send' else 91)
                retry_id = row['delivery']['retry_id']

                def acknowledge():
                    accepted = self.service.internal(
                        {'v': 1, 'op': 'owner.ack', 'id': row['id'], 'retry_id': retry_id,
                         'sender': self._sender_attr(handle)}, WHO, Peer(),
                    )
                    return accepted['request']['delivery']['receipt']

                if checkpoint == 'send':
                    def send(*args, **kwargs):
                        acknowledge()
                        return {'state': 'verified', 'message': 'msg_answer'}

                    with patch('om_admin_fam_pod.send_to_run', side_effect=send):
                        settled = self.service.deliver(row['id'])
                else:
                    with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'uncertain'}):
                        pending = self.service.deliver(row['id'])
                    self.assertEqual(pending['state'], 'unknown')
                    original = self.native.orca

                    def orca(*words, **kwargs):
                        if words == ('orchestration', 'request-show', '--request', retry_id):
                            acknowledge()
                            return self.native._reply(state='completed', message='msg_answer')
                        return original(*words, **kwargs)

                    with patch.object(self.native, 'orca', side_effect=orca):
                        settled = self.service.deliver(row['id'])
                self.assertEqual(settled['delivery']['receipt'], {
                    'request_id': retry_id, 'stage': 'asker_acknowledged',
                    'terminal': handle, 'incarnation': 'inc-rebound',
                })

    def test_deliver_marks_orphaned_and_stops_retries_when_census_proves_sender_gone(self):
        self.native.add_terminal(
            'term_old-agy', incarnation='inc-old-agy',
            worktree=str(c.HOME / 'worktrees/os/director'), agent='antigravity',
            tab='tab-old', leaf='leaf-old', run_id='run_old-agy',
        )
        row = self._bind_and_answer(self._ask('term_old-agy', ref='director-run-hijack-1215')['request'], option=0, mid=70)
        # Sender terminal is removed from Orca completely (absent from both show and complete local list).
        self.native.terminals.pop('term_old-agy')

        settled = self.service.deliver(row['id'])
        self.assertEqual(settled['state'], 'answered')
        self.assertTrue(settled['delivery'].get('final'))
        self.assertTrue(q.is_orphaned_answer(settled))
        proof = settled['delivery']['orphaned']
        self.assertEqual(proof['kind'], 'terminal_census_absent')
        self.assertEqual(proof['terminal'], 'term_old-agy')
        self.assertEqual(proof['incarnation'], 'inc-old-agy')
        self.assertEqual(proof['orca_runtime'], 'rt-test')
        self.assertTrue(proof['inventory_absent'])
        self.assertFalse(q.delivery_due(settled, self.now + 7200))

        # No further retries or Orca calls once orphaned.
        calls_before = len(self.native.calls)
        again = self.service.deliver(row['id'])
        self.assertEqual(len(self.native.calls), calls_before)
        self.assertTrue(q.is_orphaned_answer(again))

        listed = q.needs_you(self.requests.rows(), now=self.now)
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].get('orphaned'))
        self.assertIn('orphaned', listed[0]['detail'].lower())

    def test_deliver_fails_closed_on_unreadable_census_and_never_orphans_live_sender(self):
        self.native.add_terminal(
            'term_live-1', incarnation='inc-live-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-1201'), agent='codex',
            tab='tab-live', leaf='leaf-live', run_id='run_live-1',
        )
        row = self._bind_and_answer(self._ask('term_live-1', ref='live-q')['request'], option=0, mid=71)

        # 1) Live sender whose Run cannot be resolved -> stays answered, NOT orphaned.
        self.native.runs.clear()
        pending = self.service.deliver(row['id'])
        self.assertEqual(pending['state'], 'answered')
        self.assertFalse(pending['delivery'].get('final'))
        self.assertFalse(q.is_orphaned_answer(pending))

        # 2) Absent from show, but census is truncated / outage / runtime mismatch / missing show runtime / contradictory -> fails closed.
        self.native.terminals.pop('term_live-1')
        stale_show = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False, '_meta': {'runtimeId': 'rt-1'}}
        stale_show_no_runtime = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False}
        good_list = {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {
            'terminals': [], 'totalCount': 0, 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
        }}
        bad_pairs = [
            (stale_show, {'ok': False, 'code': 'orca_unavailable', 'outage': True}),
            (stale_show, {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {
                'terminals': [], 'totalCount': 0, 'truncated': True,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            }}),
            (stale_show, {'ok': True, '_meta': {'runtimeId': 'rt-2'}, 'result': {
                'terminals': [], 'totalCount': 0, 'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            }}),
            (stale_show_no_runtime, good_list),
            (stale_show, {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {
                'terminals': [{'handle': 'term_live-1', 'incarnationId': 'inc-live-1', 'connected': True}],
                'totalCount': 1, 'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            }}),
        ]
        for idx, (show_reply, bad_list) in enumerate(bad_pairs):
            with self.subTest(case=idx):
                def fake_orca(*words, _sh=show_reply, _bl=bad_list, **kwargs):
                    if words[:2] == ('terminal', 'show'):
                        return _sh
                    if words[:2] == ('terminal', 'list'):
                        return _bl
                    return {'ok': False}

                with patch.object(self.native, 'orca', side_effect=fake_orca):
                    self.now += 1000
                    res = self.service.deliver(row['id'])
                self.assertEqual(res['state'], 'answered')
                self.assertFalse(res['delivery'].get('final'))
                self.assertFalse(q.is_orphaned_answer(res))

    def test_director_retirement_requires_recorded_afk_review_and_gone_sender(self):
        self._check_afk_retirement(claim_during_sweep=False)

    def test_director_rechecks_legacy_review_stamped_before_claim(self):
        self._check_afk_retirement(claim_during_sweep=True)

    def _check_afk_retirement(self, *, claim_during_sweep):
        import om_afk
        import om_roles_thin as rt

        director = rt.lifecycle('start', 'director', store=self.store, native=self.native)['record']
        lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        sender = self.native.add_terminal('term_task', incarnation='inc-task', run_id='run_task',
                                          worktree=str(c.HOME / 'worktrees/fixture/task'))
        row = self.requests.create(
            thread={'project': 'fixture', 'task': 'task', 'route': 'standalone', 'host': 'local',
                    'terminal': sender['handle'], 'incarnation': sender['incarnationId']},
            source={'kind': 'orca', 'observed': sender, 'answer_run': 'run_task'},
            reference='review-task', question='How should review continue?', epoch=self.epoch,
            options=['One more round', 'Park'], recommend=0,
            _pod_card={'objective': 'task', 'kind': 'review-cap', 'excluded': [], 'failed_reviews': ['a1']})

        def retire(seat=director):
            with self._allow_standing_peer():
                return self.service.internal({
                    'v': 1, 'op': 'owner.close', 'id': row['id'], 'reason': 'Sender gone',
                    'sender': self._sender_attr(seat['terminal']),
                }, WHO, self._pinned_peer())['request']

        self.now += q.POD_AFK_DELAY
        om_afk.transition(self.store, now=self.now, source='switch', words='AFK')
        with self.store.lock():
            window = om_afk.delegated_window_locked(self.store, clock=lambda: self.now)
        card = self.requests.select_pod_afk(row['id'], revision=row['revision'], window_id=window['id'],
                                            selector=lead['terminal'], epoch=self.epoch, check=lambda item: None)
        sweep_started = self.now
        if claim_during_sweep:
            self.now += 2
        self.assertIsNotNone(self.requests.claim_pod_afk(
            row['id'], project='fixture', run='run_task', claimant='term_task', objective='task',
            action=card['kind'], scope=None, failed_reviews=card['failed_reviews'], epoch=self.epoch, check=lambda: None))
        self.native.terminals.pop('term_task')
        with self.assertRaises(q.Refused):
            retire()
        # Older Watch versions saved the sweep start, even for claims made during that sweep.
        self.requests.update(row['id'], lambda item: item.update(afk_recorded_at=sweep_started))
        decision = dict(by='delegated', kind=card['kind'], superseded=False, window=window)
        shown = dict(objective='task', run='run_task', decisions=[decision])
        self.native.pod_objective = lambda *args, **kwargs: shown
        if claim_during_sweep:
            self.now -= 1
            with self.assertRaises(q.Refused):
                retire()
            self.now += 2
        # The same action from the last round cannot confirm a new, still pending cap.
        shown['pending_decisions'] = [dict(kind='review_cap', failed_reviews=card['failed_reviews'])]
        with self.assertRaises(q.Refused):
            retire()
        shown.pop('pending_decisions')
        with patch.object(self.native, 'pod_objective', return_value=None), self.assertRaises(q.Refused):
            retire()
        self.assertEqual(self.requests.get(row['id'])['state'], 'open')
        self.native.terminals['term_task'] = sender
        with self.assertRaisesRegex(q.Refused, 'local census'):
            retire()
        self.native.terminals.pop('term_task')
        with self.assertRaisesRegex(q.Refused, 'Director'):
            retire(lead)
        with patch.object(q, 'prove_sender_terminal_gone', return_value=None), self.assertRaisesRegex(q.Refused, 'local census'):
            retire()
        result = retire()
        self.assertEqual(result['state'], 'superseded')
        self.assertEqual(result['orphan_retirement']['exit_proof']['terminal'], 'term_task')
        self.assertEqual(self.requests.get(row['id'])['afk_recorded_at'], sweep_started)
        self.assertEqual(retire(), result)

    def test_director_retire_orphaned_answer_with_proof_and_refusals(self):
        import om_roles_thin as rt

        director = rt.lifecycle('start', 'director', store=self.store, native=self.native)['record']
        dir_handle = director['terminal']
        lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']

        # An old ad-hoc antigravity tab in the director worktree asks and gets answered (no role_seat stamp).
        self.native.add_terminal(
            'term_7861d1c6', incarnation='inc-old-dir',
            worktree=str(c.HOME / 'worktrees/os/director'), agent='antigravity',
            tab='tab-old-dir', leaf='leaf-old-dir', run_id='run_old-dir',
        )
        row = self._bind_and_answer(self._ask('term_7861d1c6', ref='director-run-hijack-1215')['request'], option=0, mid=72)

        # Refused while original sender is still live.
        with self._allow_standing_peer(), self.assertRaisesRegex(q.Refused, 'local census'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': row['id'], 'reason': 'Sender gone',
                'sender': self._sender_attr(dir_handle),
            }, WHO, self._pinned_peer())

        # Remove old sender from Orca census.
        self.native.terminals.pop('term_7861d1c6')

        # Refused for non-Director (lead).
        with self._allow_standing_peer(), self.assertRaisesRegex(q.Refused, 'Director'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': row['id'], 'reason': 'Sender gone',
                'sender': self._sender_attr(lead['terminal']),
            }, WHO, self._pinned_peer())

        # Refused when census is unreadable (truncated list).
        orig_orca = self.native.orca

        def truncated_list(*words, **kwargs):
            if words[:2] == ('terminal', 'list'):
                return {'ok': True, '_meta': {'runtimeId': 'rt-test'}, 'result': {
                    'terminals': [], 'totalCount': 0, 'truncated': True,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                }}
            return orig_orca(*words, **kwargs)

        with self._allow_standing_peer(), patch.object(self.native, 'orca', side_effect=truncated_list):
            with self.assertRaisesRegex(q.Refused, 'local census'):
                self.service.internal({
                    'v': 1, 'op': 'owner.close', 'id': row['id'], 'reason': 'Sender gone',
                    'sender': self._sender_attr(dir_handle),
                }, WHO, self._pinned_peer())

        # Refused with blank reason.
        with self._allow_standing_peer(), self.assertRaisesRegex(q.Refused, 'reason'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': row['id'], 'reason': '   ',
                'sender': self._sender_attr(dir_handle),
            }, WHO, self._pinned_peer())

        # Unbound ad-hoc tab in Director worktree cannot be taken over via --takeover (a1.3);
        # explicit Director retirement (--reason) remains available.
        with self._allow_standing_peer(), self.assertRaisesRegex(q.Refused, 'successor seat'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': row['id'], 'takeover': True,
                'sender': self._sender_attr(dir_handle),
            }, WHO, self._pinned_peer())

        # Succeeds for verified Director with fresh Orca census proof and reason.
        with self._allow_standing_peer():
            retired = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': row['id'],
                'reason': 'Old director antigravity tab is gone; j3w1 already finished.',
                'sender': self._sender_attr(dir_handle),
            }, WHO, self._pinned_peer())
        self.assertTrue(retired['ok'])
        req = retired['request']
        self.assertEqual(req['state'], 'superseded')
        # Narrow retirement receipt (a1.4): does not disclose answer, question, card, source, or raw delivery.
        for forbidden in ('answer', 'question', 'card', 'source', 'delivery', 'answer_source'):
            self.assertNotIn(forbidden, req)
        audit = req['orphan_retirement']
        self.assertEqual(audit['role'], 'director')
        self.assertEqual(audit['terminal'], dir_handle)
        self.assertEqual(audit['reason'], 'Old director antigravity tab is gone; j3w1 already finished.')
        self.assertEqual(audit['exit_proof']['kind'], 'terminal_census_absent')
        self.assertEqual(audit['exit_proof']['terminal'], 'term_7861d1c6')
        # Full audit persists on disk and Browser Controllers status marks it retired + not overdue (a1.9).
        stored = self.requests.get(row['id'])
        self.assertEqual(stored['state'], 'superseded')
        self.assertTrue(stored['delivery'].get('final'))
        self.assertFalse(q.is_orphaned_answer(stored))
        from om_work import status as om_status
        self.assertEqual(om_status._owner_answer_delivery(stored, stored['answered_at'], self.now + 3600), 'retired')
        self.assertEqual(q.needs_you(self.requests.rows(), now=self.now), [])

        # Idempotent repeat from same Director incarnation + same reason succeeds.
        with self._allow_standing_peer():
            again = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': row['id'],
                'reason': 'Old director antigravity tab is gone; j3w1 already finished.',
                'sender': self._sender_attr(dir_handle),
            }, WHO, self._pinned_peer())
        self.assertTrue(again['ok'])
        self.assertEqual(again['request']['state'], 'superseded')

    def test_439_single_run_current_read_and_proved_none_guard_in_all_three_callers(self):
        """#405/#439: _pod_afk, _select_pod_afk, and _retire_orphaned_answer make one run-current read,
        treat only ok=True + explicit run=None as proved none, and keep error/missing/foreign/malformed unproved."""
        import om_roles_thin as rt

        self.assertFalse(hasattr(q, '_proved_no_current_run'))
        self.assertFalse(hasattr(q, '_DEFAULT_ANSWER_RUN'))
        self.assertFalse(hasattr(q, '_current_run_status'))
        director = rt.lifecycle('start', 'director', store=self.store, native=self.native)['record']
        dir_handle = director['terminal']
        dir_run = director['run']

        # Ask and answer one card from an ad-hoc tab in the director worktree, then remove that tab so
        # owner.close with --reason reaches the standing-seat Run check in _retire_orphaned_answer.
        self.native.add_terminal(
            'term_orphan439', incarnation='inc-orphan-439',
            worktree=str(c.HOME / 'worktrees/os/director'), agent='antigravity',
            tab='tab-orphan-439', leaf='leaf-orphan-439', run_id='run_orphan-439',
        )
        row = self._bind_and_answer(self._ask('term_orphan439', ref='single-read-439')['request'], option=0, mid=91)
        self.native.terminals.pop('term_orphan439')

        claim_req = {
            'v': 1, 'op': 'owner.afk.delegate', 'id': row['id'], 'sender': self._sender_attr(dir_handle),
            'repository': 'j3w1/os', 'objective': 'issue-439', 'kind': 'scope', 'scope': 'small',
        }
        select_req = {
            'v': 1, 'op': 'owner.afk.select', 'id': row['id'], 'sender': self._sender_attr(dir_handle),
            'revision': str(row['revision']), 'window': 'win-439',
        }
        retire_req = {
            'v': 1, 'op': 'owner.close', 'id': row['id'], 'reason': 'Sender gone',
            'sender': self._sender_attr(dir_handle),
        }
        callers = (
            ('claim', claim_req, q.Unavailable),
            ('select', select_req, q.Refused),
            ('retire', retire_req, q.Refused),
        )

        orig_orca = self.native.orca
        current_reply = [None]
        run_current_calls = [0]

        def counting_orca(*words, **kwargs):
            if words[:2] == ('orchestration', 'run-current'):
                run_current_calls[0] += 1
                return current_reply[0]
            return orig_orca(*words, **kwargs)

        with (self._allow_standing_peer(),
              patch.object(self.native, 'orca', side_effect=counting_orca),
              patch('om_hermes_broker.canonical_origin_repository', return_value='j3w1/os')):
            # 1. Explicit ok=True + result.run=None proves no Run in a single run-current call across all 3 callers.
            current_reply[0] = {'ok': True, 'result': {'run': None}}
            for name, req, _unproved_exc in callers:
                with self.subTest(case='proved_none', caller=name):
                    run_current_calls[0] = 0
                    with self.assertRaises(q.Refused) as cm:
                        self.service.internal(req, WHO, self._pinned_peer())
                    self.assertEqual(run_current_calls[0], 1)
                    self.assertIn('run_current_mismatch', str(cm.exception))
                    self.assertIn('no Run', str(cm.exception))
                    self.assertIn(f'orca orchestration run-use --id {dir_run}', str(cm.exception))

            # 2. Error, missing key, foreign Run, and malformed Run all stay unproved in a single call across all 3 callers.
            unproved_replies = (
                ('error', {'ok': False, 'code': 'runtime_unavailable'}),
                ('error_with_null_run', {'ok': False, 'result': {'run': None}}),
                ('missing_key', {'ok': True, 'result': {}}),
                ('foreign_run', {'ok': True, 'result': {'run': {
                    'id': dir_run, 'coordinator_handle': 'term_other',
                }}}),
                ('malformed_id', {'ok': True, 'result': {'run': {
                    'id': 'bad-id!', 'coordinator_handle': dir_handle,
                }}}),
                ('malformed_shape', {'ok': True, 'result': {'run': 'not-a-dict'}}),
            )
            for shape_name, reply in unproved_replies:
                current_reply[0] = reply
                for name, req, expected_exc in callers:
                    with self.subTest(case=shape_name, caller=name):
                        run_current_calls[0] = 0
                        with self.assertRaises(expected_exc) as cm:
                            self.service.internal(req, WHO, self._pinned_peer())
                        self.assertEqual(run_current_calls[0], 1)
                        self.assertNotIn('run_current_mismatch', str(cm.exception))

    def test_a_tap_while_a_new_revision_is_asked_keeps_the_answered_card(self):
        self.native.add_terminal('term_asker', incarnation='inc-asker', run_id='run_asker',
                                 worktree=str(c.HOME / 'worktrees/fixture/issue-42'))
        card = self._ask('term_asker', ref='tap-race')['request']
        again = {'v': 1, 'op': 'owner.ask', 'reference': 'tap-race', 'revision': '2', 'question': 'Which target?',
                 'options': ['Local', 'Staging'], 'recommend': 0, 'sender': self._sender_attr('term_asker')}
        read = q.answer_run

        def tap_first(*args):                          # after the earlier-answer check, before the store is locked again
            self._bind_and_answer(card)
            return read(*args)

        with patch.object(q, 'answer_run', side_effect=tap_first), self.assertRaisesRegex(q.Refused, 'already answered'):
            self.service.internal(again, WHO, Peer())
        kept = self.requests.get(card['id'])
        self.assertEqual((kept['state'], kept['answer'], kept['delivery'].get('invalidated')), ('answered', 'Staging', None))
        self.assertEqual([row['id'] for row in self.requests.rows()], [card['id']])
        # Asked later, the answer is found first.
        self.assertEqual(self.service.internal(again, WHO, Peer())['error'], 'earlier_answers_found')

    def test_a_role_successor_retires_its_seats_unanswered_card_hours_after_the_switch(self):
        import om_roles_thin as rt

        def close(row, handle):
            return self.service.internal({'v': 1, 'op': 'owner.close', 'id': row['id'],
                                          'sender': self._sender_attr(handle)}, WHO, self._pinned_peer())['request']

        old = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        card = self._ask(old['terminal'], ref='left-open')['request']
        answered = self._bind_and_answer(self._ask(old['terminal'], ref='left-answered')['request'])
        new = rt.lifecycle('switch', 'lead', 'fixture', store=self.store, native=self.native,
                           model='claude-opus-5-5', effort='high')['record']
        other = rt.lifecycle('start', 'lead', 'other', store=self.store, native=self.native)['record']
        self.now = new['route_observation'] + 7400            # as oq-a87f51fe: no role write for two hours
        with self._allow_standing_peer():
            for row, handle in ((card, other['terminal']), (answered, new['terminal'])):
                with self.subTest(row=row['reference'], handle=handle), self.assertRaises(q.Refused):
                    close(row, handle)
        with self.assertRaisesRegex(q.Refused, 'kernel-pinned peer'):
            self.service.internal({'v': 1, 'op': 'owner.close', 'id': card['id'],
                                   'sender': self._sender_attr(new['terminal'])}, WHO, Peer())
        self.assertEqual(self.requests.get(card['id'])['state'], 'open')
        with self._allow_standing_peer():
            retired = close(card, new['terminal'])
            self.assertEqual(close(card, new['terminal']), retired)               # an exact retry
        self.assertEqual((retired['state'], retired['answer']), ('superseded', None))
        self.assertEqual(retired['role_retirement']['terminal'], new['terminal'])
        self.assertEqual(self.requests.get(answered['id']), answered)

    def test_successor_takeover_for_role_and_objective_and_refusals(self):
        import om_owner_request_cli as cli
        import om_roles_thin as rt
        from om_work import status as om_status

        # 1) Role successor takeover (lead switches to new terminal, old terminal removed from census).
        old_lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']
        role_row = self._bind_and_answer(self._ask(old_lead['terminal'], ref='lead-orphan')['request'], option=1, mid=73)
        switched = rt.lifecycle('switch', 'lead', 'fixture', store=self.store, native=self.native,
                                model='claude-opus-5-5', effort='high')['record']
        new_lead_handle = switched['terminal']
        # Remove old lead terminal from Orca census.
        self.native.terminals.pop(old_lead['terminal'])

        with self._allow_standing_peer():
            res = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': role_row['id'], 'takeover': True,
                'sender': self._sender_attr(new_lead_handle),
            }, WHO, self._pinned_peer())
        self.assertTrue(res['ok'])
        taken = res['request']
        self.assertEqual(taken['state'], 'delivered')
        self.assertEqual(taken['answer'], 'Staging')
        # Least-access projection (a1.4): no raw card/source/delivery/Telegram fields leaked.
        for forbidden in ('card', 'source', 'delivery', 'answer_source'):
            self.assertNotIn(forbidden, taken)
        self.assertEqual(taken['orphan_takeover']['kind'], 'role')
        self.assertEqual(taken['orphan_takeover']['role'], 'lead')
        self.assertEqual(taken['orphan_takeover']['exit_proof']['terminal'], old_lead['terminal'])
        stored_role = self.requests.get(role_row['id'])
        self.assertTrue(stored_role['delivery'].get('final'))
        self.assertEqual(stored_role['delivery']['receipt']['stage'], 'successor_takeover')
        self.assertEqual(om_status._owner_answer_delivery(stored_role, stored_role['answered_at'], self.now + 10), 'delivered')
        self.assertEqual(q.needs_you(self.requests.rows(), now=self.now), [])

        # Replay of role takeover still enforces standing-role peer guard (a2.1).
        with self.assertRaisesRegex(q.Refused, 'kernel-pinned peer'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': role_row['id'], 'takeover': True,
                'sender': self._sender_attr(new_lead_handle),
            }, WHO, Peer())

        # 2) Objective successor takeover (coordinator in same task worktree with matching resumed Run + open Pod objective).
        wt = str(c.HOME / 'worktrees/fixture/issue-42')
        self.native.add_terminal('term_coord-old', incarnation='inc-c1', worktree=wt, run_id='run_c1')
        obj_row = self._bind_and_answer(self._ask('term_coord-old', ref='coord-orphan')['request'], option=0, mid=74)
        self.native.terminals.pop('term_coord-old')
        # Unrelated terminal in same worktree with a DIFFERENT Run is refused (a2.2).
        self.native.add_terminal('term_coord-other-run', incarnation='inc-c-other', worktree=wt,
                                 tab='tab-co', leaf='leaf-co', run_id='run_other')
        self.native.pod_objective = lambda task, **kw: {'objective': task, 'state': 'open', 'run': 'run_other', 'worktree': wt}
        with self.assertRaisesRegex(q.Refused, 'successor seat'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': obj_row['id'], 'takeover': True,
                'sender': self._sender_attr('term_coord-other-run'),
            }, WHO, Peer())

        # Resumed coordinator takes over the SAME Run (`run_c1`) in the exact worktree.
        self.native.add_terminal('term_coord-new', incarnation='inc-c2', worktree=wt, tab='tab-c2', leaf='leaf-c2',
                                 run_id='run_c1')
        self.native.add_terminal('term_other-wt', incarnation='inc-o1',
                                 worktree=str(c.HOME / 'worktrees/fixture/issue-99'),
                                 tab='tab-o1', leaf='leaf-o1', run_id='run_o1')

        # Unrelated worktree refused.
        with self.assertRaisesRegex(q.Refused, 'successor seat'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': obj_row['id'], 'takeover': True,
                'sender': self._sender_attr('term_other-wt'),
            }, WHO, Peer())

        # Same worktree refused when Pod objective is closed or mismatched worktree.
        self.native.pod_objective = lambda task, **kw: {'objective': task, 'state': 'closed', 'run': 'run_c1', 'worktree': wt}
        with self.assertRaisesRegex(q.Refused, 'successor seat'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': obj_row['id'], 'takeover': True,
                'sender': self._sender_attr('term_coord-new'),
            }, WHO, Peer())
        self.native.pod_objective = lambda task, **kw: {'objective': task, 'state': 'open', 'run': 'run_c1', 'worktree': wt + '-other'}
        with self.assertRaisesRegex(q.Refused, 'successor seat'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': obj_row['id'], 'takeover': True,
                'sender': self._sender_attr('term_coord-new'),
            }, WHO, Peer())

        # Same worktree succeeds when Pod proves open objective bound to caller's resumed Run + exact worktree.
        self.native.pod_objective = lambda task, **kw: {'objective': task, 'state': 'open', 'run': 'run_c1', 'worktree': wt}
        attr = self._sender_attr('term_coord-new')
        buf = io.StringIO()
        with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': attr['handle'], 'ORCA_PANE_KEY': attr['pane']}), \
             patch.object(cli, 'exchange', side_effect=lambda _sock, req, timeout=30: self.service.internal(req, WHO, Peer())), \
             contextlib.redirect_stdout(buf):
            rc = cli.main(['resolve-request', obj_row['id'], '--takeover', '--json'])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['request']['state'], 'delivered')
        self.assertEqual(payload['request']['orphan_takeover']['kind'], 'objective')
        self.assertEqual(payload['request']['orphan_takeover']['objective'], 'issue-42')

        # CLI rejects combining --takeover and --reason.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as bad:
            cli.main(['resolve-request', obj_row['id'], '--takeover', '--reason', 'Both', '--json'])
        self.assertEqual(bad.exception.code, 2)

    def test_standing_role_peer_guard_photo_answers_and_frozen_unsent_recovery(self):
        import om_admin_callers as callers
        import om_roles_thin as rt

        director = rt.lifecycle('start', 'director', store=self.store, native=self.native)['record']
        dir_handle = director['terminal']
        lead = rt.lifecycle('start', 'lead', 'fixture', store=self.store, native=self.native)['record']

        # 1) Settled standing role requires kernel-pinned peer bound to fenced provider (a1.2).
        #    rt.lifecycle('start', 'director', ...) creates a settled standing role record.
        self.assertTrue(rt.settled_standing_role(director))
        self.native.add_terminal(
            'term_adhoc-peer', incarnation='inc-ap-1',
            worktree=str(c.HOME / 'worktrees/os/director'), agent='antigravity',
            tab='tab-ap', leaf='leaf-ap', run_id='run_ap-1',
        )
        peer_row = self._bind_and_answer(self._ask('term_adhoc-peer', ref='peer-guard-q')['request'], option=0, mid=80)
        self.native.terminals.pop('term_adhoc-peer')

        # Missing peer.pid refuses.
        with self.assertRaisesRegex(q.Refused, 'kernel-pinned peer'):
            self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': peer_row['id'], 'reason': 'No pid',
                'sender': self._sender_attr(dir_handle),
            }, WHO, Peer())

        # Peer failing _verified_standing_caller refuses.
        pinned_peer = self._pinned_peer()
        with patch.object(callers, '_verified_standing_caller', side_effect=ValueError('peer_ancestry failed')):
            with self.assertRaisesRegex(q.Refused, 'peer_ancestry failed'):
                self.service.internal({
                    'v': 1, 'op': 'owner.close', 'id': peer_row['id'], 'reason': 'Wrong process',
                    'sender': self._sender_attr(dir_handle),
                }, WHO, pinned_peer)

        # Peer passing _verified_standing_caller succeeds.
        with patch.object(callers, '_verified_standing_caller', return_value=None) as guard:
            ok = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': peer_row['id'], 'reason': 'Verified peer',
                'sender': self._sender_attr(dir_handle),
            }, WHO, pinned_peer)
        self.assertTrue(ok['ok'])
        guard.assert_called_once()

        # 2) Photo-only Telegram answer (empty text, verified media_paths) supports orphan marking,
        #    successor takeover (preserving photo paths) and Director retire (a1.5).
        photo_ask = self._ask(lead['terminal'], ref='photo-only-q')['request']
        self.requests.claim_card(photo_ask['id'])
        self.requests.bind_card(photo_ask['id'], nonce=photo_ask['card']['nonce'], message_id=81, owner=OWNER)
        photo_row = self.requests.answer(
            nonce=photo_ask['card']['nonce'], message_id=81, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': 181, 'message_id': 82, 'date': NOW},
            answer='', media_paths=['/home/j3w1/.local/state/om/inbox/photo.jpg'],
        )
        switched = rt.lifecycle('switch', 'lead', 'fixture', store=self.store, native=self.native,
                                model='claude-opus-5-5', effort='high')['record']
        self.native.terminals.pop(lead['terminal'])
        orphaned_photo = self.service.deliver(photo_row['id'])
        self.assertTrue(q.is_orphaned_answer(orphaned_photo))
        with self._allow_standing_peer():
            taken_photo = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': photo_row['id'], 'takeover': True,
                'sender': self._sender_attr(switched['terminal']),
            }, WHO, pinned_peer)
        self.assertTrue(taken_photo['ok'])
        self.assertEqual(taken_photo['request']['state'], 'delivered')
        self.assertEqual(taken_photo['request']['answer_media_paths'], ['/home/j3w1/.local/state/om/inbox/photo.jpg'])

        # 3) Frozen unknown/final row with proved no-send (request_not_found / failed+missing_mail)
        #    enters orphaned lifecycle; uncertain (pending) stays fenced (a1.6).
        self.native.add_terminal(
            'term_frozen-1', incarnation='inc-fr-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-55'), agent='codex',
            tab='tab-fr1', leaf='leaf-fr1', run_id='run_fr-1',
        )
        fr_unsent = self._bind_and_answer(self._ask('term_frozen-1', ref='frozen-unsent')['request'], option=0, mid=83)
        fr_uncertain = self._bind_and_answer(self._ask('term_frozen-1', ref='frozen-uncertain')['request'], option=0, mid=84)
        for row_item in (fr_unsent, fr_uncertain):
            rid = row_item['delivery']['retry_id']
            self.requests.update(row_item['id'], lambda r, _rid=rid: (
                r.update(state='unknown'),
                r['delivery'].update(attempted_at=self.now, final=True, send_refused='run_not_found',
                                     mail={'to': 'run:run_fr-1', 'subject': 's', 'text_sha256': 'x', 'retry_request': _rid}),
            ))
        self.native.terminals.pop('term_frozen-1')
        rid_unsent = fr_unsent['delivery']['retry_id']
        rid_uncertain = fr_uncertain['delivery']['retry_id']
        self.native.ledger[rid_unsent] = {'requestId': rid_unsent, 'state': 'failed', 'missing_mail': True}
        self.native.ledger[rid_uncertain] = {'requestId': rid_uncertain, 'state': 'pending'}

        # a2.3: nested receipt.message or missing requestId or bare request_not_found stay fenced.
        self.native.ledger[rid_uncertain] = {'requestId': rid_uncertain, 'state': 'failed',
                                             'receipt': {'message': {'id': 'msg_nested'}}}
        self.assertFalse(q._frozen_send_proved_unsent(self.requests.get(fr_uncertain['id']), self.native))
        self.native.ledger[rid_uncertain] = {'requestId': rid_uncertain, 'state': 'pending'}

        # a2.4: non-final unknown row (in-flight intent) is refused.
        self.requests.update(fr_uncertain['id'], lambda r: r['delivery'].update(final=False))
        self.assertFalse(q._frozen_send_proved_unsent(self.requests.get(fr_uncertain['id']), self.native))
        self.requests.update(fr_uncertain['id'], lambda r: r['delivery'].update(final=True))

        # Uncertain row stays fenced in deliver() and Director retire.
        still_fenced = self.service.deliver(fr_uncertain['id'])
        self.assertEqual(still_fenced['state'], 'unknown')
        self.assertFalse(q.is_orphaned_answer(still_fenced))
        with self._allow_standing_peer():
            with self.assertRaisesRegex(q.Refused, 'unsettled ordinary answered'):
                self.service.internal({
                    'v': 1, 'op': 'owner.close', 'id': fr_uncertain['id'], 'reason': 'Try uncertain',
                    'sender': self._sender_attr(dir_handle),
                }, WHO, pinned_peer)

        # a2.5: tagged run_not_found frozen row is scheduled by delivery_due, then transitions to orphaned.
        self.assertTrue(q.delivery_due(self.requests.get(fr_unsent['id']), self.now))
        now_orphaned = self.service.deliver(fr_unsent['id'])
        self.assertTrue(q.is_orphaned_answer(now_orphaned))
        self.assertFalse(q.delivery_due(now_orphaned, self.now + 7200))
        with self._allow_standing_peer():
            retired_fr = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': fr_unsent['id'], 'reason': 'Run gone; proved unsent',
                'sender': self._sender_attr(dir_handle),
            }, WHO, pinned_peer)
        self.assertTrue(retired_fr['ok'])
        self.assertEqual(retired_fr['request']['state'], 'superseded')

        # 4) Epoch rollover settles final orphaned rows so stop/resume does not strand them (a2.6).
        self.native.add_terminal(
            'term_ep-1', incarnation='inc-ep-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-66'), agent='codex',
            tab='tab-ep1', leaf='leaf-ep1', run_id='run_ep-1',
        )
        ep_row = self._bind_and_answer(self._ask('term_ep-1', ref='epoch-orphan')['request'], option=0, mid=85)
        self.native.terminals.pop('term_ep-1')
        ep_orphaned = self.service.deliver(ep_row['id'])
        self.assertTrue(q.is_orphaned_answer(ep_orphaned))
        self.epoch += 1
        self.store.update_state(lambda r: r.update(epoch=self.epoch))
        self.requests.retire_epoch(self.epoch)
        after_rollover = self.requests.get(ep_row['id'])
        self.assertEqual(after_rollover['state'], 'superseded')
        self.assertFalse(any(item['id'] == ep_row['id'] for item in q.needs_you(self.requests.rows(), now=self.now)))

        # 5) a3.1 & a3.2: Intent recovery on failed run_not_found receipt tags send_refused atomically,
        #    and epoch rollover settles stale tagged run_not_found rows cleanly while preserving evidence.
        self.native.add_terminal(
            'term_rec-1', incarnation='inc-rec-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-77'), agent='codex',
            tab='tab-rec1', leaf='leaf-rec1', run_id='run_rec-1',
        )
        rec_row = self._bind_and_answer(self._ask('term_rec-1', ref='intent-rec-rnf')['request'], option=0, mid=86)
        from om_admin_fam_pod import _sha
        rid_rec = rec_row['delivery']['retry_id']
        expected_body = (
            'CE owner answer for ' + rec_row['id'] + ' / ' + rec_row['reference'] + ' revision '
            + rec_row['revision'] + ': ' + rec_row['answer'] + '\nSource: verified Telegram update '
            + str(rec_row['answer_source']['update_id']) + '. This answers only the recorded ordinary question; '
            'it grants no publish, merge, deployment or protected-input authority.\n'
            'After reading this answer, acknowledge its exact delivery: omctl tasks acknowledge-request '
            + rec_row['id'] + ' ' + rid_rec
        )
        self.requests.update(rec_row['id'], lambda r: (
            r.update(state='unknown'),
            r['delivery'].update(attempted_at=self.now, final=False,
                                 mail={'to': 'run:run_rec-1', 'subject': 'CE owner answer: ' + rec_row['id'],
                                       'text_sha256': _sha(expected_body), 'retry_request': rid_rec}),
        ))
        self.native.ledger[rid_rec] = {
            'requestId': rid_rec, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        # Sender still present -> intent recovery atomically freezes with send_refused='run_not_found'.
        frozen_rec = self.service.deliver(rec_row['id'])
        self.assertEqual(frozen_rec['state'], 'unknown')
        self.assertTrue(frozen_rec['delivery'].get('final'))
        self.assertEqual(frozen_rec['delivery'].get('send_refused'), 'run_not_found')
        self.assertTrue(q.delivery_due(frozen_rec, self.now))

        # Epoch advances before sender disappears -> retire_epoch settles stale tagged row cleanly (a3.2).
        self.epoch += 1
        self.store.update_state(lambda r: r.update(epoch=self.epoch))
        self.requests.retire_epoch(self.epoch)
        stale_after = self.requests.get(rec_row['id'])
        self.assertEqual(stale_after['state'], 'superseded')
        self.assertEqual(stale_after['delivery'].get('invalidated'), 'superseded')
        self.assertIsNotNone(stale_after['delivery'].get('attempted_at'))
        self.assertFalse(q.delivery_due(stale_after, self.now + 7200))
        self.assertFalse(any(item['id'] == rec_row['id'] for item in q.needs_you(self.requests.rows(), now=self.now)))

        # 6) a4.1: Epoch rollover landing BEFORE run_not_found refusal is recorded (both direct
        #    send_to_run and request-show recovery) settles the stale row as superseded cleanly.
        self.native.add_terminal(
            'term_race-1', incarnation='inc-race-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-88'), agent='codex',
            tab='tab-r1', leaf='leaf-r1', run_id='run_race-1',
        )
        race_send = self._bind_and_answer(self._ask('term_race-1', ref='race-direct-rnf')['request'], option=0, mid=87)
        race_rec = self._bind_and_answer(self._ask('term_race-1', ref='race-recovery-rnf')['request'], option=0, mid=88)

        # Interleaving A: epoch rollover runs during send_to_run -> returns run_not_found.
        import om_admin_fam_pod as fam_pod
        orig_send = fam_pod.send_to_run

        def rollover_during_send(*args, **kwargs):
            self.epoch += 1
            self.store.update_state(lambda r: r.update(epoch=self.epoch))
            self.requests.retire_epoch(self.epoch)
            return {'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}

        with patch.object(fam_pod, 'send_to_run', side_effect=rollover_during_send):
            res_a = self.service.deliver(race_send['id'])
        self.assertEqual(res_a['state'], 'superseded')
        self.assertTrue(res_a['delivery'].get('final'))
        self.assertEqual(res_a['delivery'].get('invalidated'), 'superseded')
        self.assertIsNotNone(res_a['delivery'].get('attempted_at'))
        self.assertFalse(q.delivery_due(res_a, self.now + 7200))
        self.assertFalse(any(item['id'] == race_send['id'] for item in q.needs_you(self.requests.rows(), now=self.now)))

        # Interleaving B: epoch rollover runs during request-show recovery returning run_not_found.
        rid_rb = race_rec['delivery']['retry_id']
        body_rb = (
            'CE owner answer for ' + race_rec['id'] + ' / ' + race_rec['reference'] + ' revision '
            + race_rec['revision'] + ': ' + race_rec['answer'] + '\nSource: verified Telegram update '
            + str(race_rec['answer_source']['update_id']) + '. This answers only the recorded ordinary question; '
            'it grants no publish, merge, deployment or protected-input authority.\n'
            'After reading this answer, acknowledge its exact delivery: omctl tasks acknowledge-request '
            + race_rec['id'] + ' ' + rid_rb
        )
        self.requests.update(race_rec['id'], lambda r: (
            r.update(state='unknown', epoch=self.epoch),
            r['delivery'].update(attempted_at=self.now, final=False,
                                 mail={'to': 'run:run_race-1', 'subject': 'CE owner answer: ' + race_rec['id'],
                                       'text_sha256': _sha(body_rb), 'retry_request': rid_rb}),
        ))
        orig_orca_race = self.native.orca

        def rollover_during_show(*words, **kwargs):
            if words[:2] == ('orchestration', 'request-show'):
                self.epoch += 1
                self.store.update_state(lambda r: r.update(epoch=self.epoch))
                self.requests.retire_epoch(self.epoch)
                return {'ok': True, '_meta': {'runtimeId': 'rt-test'}, 'result': {
                    'requestId': rid_rb, 'state': 'failed', 'method': 'orchestration.send',
                    'error': {'code': 'run_not_found'},
                }}
            return orig_orca_race(*words, **kwargs)

        with patch.object(self.native, 'orca', side_effect=rollover_during_show):
            res_b = self.service.deliver(race_rec['id'])
        self.assertEqual(res_b['state'], 'superseded')
        self.assertTrue(res_b['delivery'].get('final'))
        self.assertEqual(res_b['delivery'].get('invalidated'), 'superseded')
        self.assertIsNotNone(res_b['delivery'].get('attempted_at'))
        self.assertFalse(q.delivery_due(res_b, self.now + 7200))
        self.assertFalse(any(item['id'] == race_rec['id'] for item in q.needs_you(self.requests.rows(), now=self.now)))

        # 7) a5.1: Epoch rollover or same-epoch original-sender close DURING run_not_found WITH
        #    positive terminal-gone census proof still settles as superseded/closed (never stranded unknown).
        self.native.add_terminal(
            'term_gone-ep', incarnation='inc-ge-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-89'), agent='codex',
            tab='tab-ge1', leaf='leaf-ge1', run_id='run_ge-1',
        )
        ge_row = self._bind_and_answer(self._ask('term_gone-ep', ref='gone-during-ep')['request'], option=0, mid=89)

        def rollover_and_remove_sender(*args, **kwargs):
            self.epoch += 1
            self.store.update_state(lambda r: r.update(epoch=self.epoch))
            self.requests.retire_epoch(self.epoch)
            self.native.terminals.pop('term_gone-ep', None)
            return {'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}

        with patch.object(fam_pod, 'send_to_run', side_effect=rollover_and_remove_sender):
            res_ge = self.service.deliver(ge_row['id'])
        self.assertEqual(res_ge['state'], 'superseded')
        self.assertEqual(res_ge['delivery'].get('invalidated'), 'superseded')
        self.assertFalse(any(item['id'] == ge_row['id'] for item in q.needs_you(self.requests.rows(), now=self.now)))

        # Same-epoch original-sender close during direct run_not_found + positive exit proof -> closed.
        self.native.add_terminal(
            'term_gone-close', incarnation='inc-gc-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-90'), agent='codex',
            tab='tab-gc1', leaf='leaf-gc1', run_id='run_gc-1',
        )
        gc_row = self._bind_and_answer(self._ask('term_gone-close', ref='gone-during-close')['request'], option=0, mid=90)

        def close_and_remove_sender(*args, **kwargs):
            self.requests.retire(gc_row['id'], 'closed')
            self.native.terminals.pop('term_gone-close', None)
            return {'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}

        with patch.object(fam_pod, 'send_to_run', side_effect=close_and_remove_sender):
            res_gc = self.service.deliver(gc_row['id'])
        self.assertEqual(res_gc['state'], 'closed')
        self.assertEqual(res_gc['delivery'].get('invalidated'), 'closed')
        self.assertFalse(any(item['id'] == gc_row['id'] for item in q.needs_you(self.requests.rows(), now=self.now)))

        # 8) a5.2: Lost Orca reply (failed/orca_unavailable) keeps row eligible for receipt-only
        #    request-show reconciliation (no send replay), then marks orphaned once proved run_not_found + gone.
        self.native.add_terminal(
            'term_lost-1', incarnation='inc-lost-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-91'), agent='codex',
            tab='tab-l1', leaf='leaf-l1', run_id='run_lost-1',
        )
        lost_row = self._bind_and_answer(self._ask('term_lost-1', ref='lost-reply-rnf')['request'], option=0, mid=91)
        with patch.object(fam_pod, 'send_to_run', return_value={'state': 'failed', 'code': 'orca_unavailable',
                                                                'message': 'Orca timed out'}) as send_mock:
            after_outage = self.service.deliver(lost_row['id'])
        self.assertEqual(after_outage['state'], 'unknown')
        self.assertFalse(after_outage['delivery'].get('final'))
        self.now = after_outage['delivery']['next_check_at']
        self.assertTrue(q.delivery_due(after_outage, self.now))

        # Now Orca answers request-show with failed/run_not_found and sender is gone -> orphaned without replaying send.
        rid_lost = lost_row['delivery']['retry_id']
        self.native.ledger[rid_lost] = {
            'requestId': rid_lost, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        self.native.terminals.pop('term_lost-1')
        with patch.object(fam_pod, 'send_to_run', side_effect=AssertionError('must not replay send')):
            recovered_lost = self.service.deliver(lost_row['id'])
        self.assertTrue(q.is_orphaned_answer(recovered_lost))
        self.assertFalse(q.delivery_due(recovered_lost, self.now + 7200))

        # 9) a6.1: Outage during send_to_run after an in-flight epoch retirement preserves
        #    final=True and invalidated=superseded inside the store lock (does not reopen delivery_due).
        self.native.add_terminal(
            'term_out-ep', incarnation='inc-oe-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-92'), agent='codex',
            tab='tab-oe1', leaf='leaf-oe1', run_id='run_oe-1',
        )
        oe_row = self._bind_and_answer(self._ask('term_out-ep', ref='outage-after-retire')['request'], option=0, mid=92)

        def retire_then_outage(*args, **kwargs):
            self.epoch += 1
            self.store.update_state(lambda r: r.update(epoch=self.epoch))
            self.requests.retire_epoch(self.epoch)
            return {'state': 'failed', 'code': 'orca_unavailable', 'message': 'Orca timed out'}

        with patch.object(fam_pod, 'send_to_run', side_effect=retire_then_outage):
            res_oe = self.service.deliver(oe_row['id'])
        self.assertEqual(res_oe['state'], 'unknown')
        self.assertTrue(res_oe['delivery'].get('final'))
        self.assertEqual(res_oe['delivery'].get('invalidated'), 'superseded')
        self.assertFalse(q.delivery_due(res_oe, self.now + 7200))

        # 10) a6.2: Closing an already-tagged run_not_found row (directly or during deferred deliver
        #     reconciliation) settles it as closed without stranding it in Needs you.
        self.native.add_terminal(
            'term_def-cl', incarnation='inc-dc-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-93'), agent='codex',
            tab='tab-dc1', leaf='leaf-dc1', run_id='run_dc-1',
        )
        dc_direct = self._bind_and_answer(self._ask('term_def-cl', ref='deferred-close-direct')['request'], option=0, mid=93)
        dc_race = self._bind_and_answer(self._ask('term_def-cl', ref='deferred-close-race')['request'], option=0, mid=94)
        for item in (dc_direct, dc_race):
            with patch.object(fam_pod, 'send_to_run', return_value={'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}):
                frozen = self.service.deliver(item['id'])
            self.assertEqual(frozen['state'], 'unknown')
            self.assertTrue(frozen['delivery'].get('final'))
            self.assertEqual(frozen['delivery'].get('send_refused'), 'run_not_found')

        # Direct close by original sender on tagged run_not_found row settles to closed.
        closed_direct = self.requests.retire(dc_direct['id'], 'closed')
        self.assertEqual(closed_direct['state'], 'closed')
        self.assertEqual(closed_direct['delivery'].get('invalidated'), 'closed')
        self.assertFalse(any(i['id'] == dc_direct['id'] for i in q.needs_you(self.requests.rows(), now=self.now)))

        # Close landing during deferred deliver() proof settles to closed via _settle_proved_run_not_found.
        rid_dcr = dc_race['delivery']['retry_id']
        orig_orca_dc = self.native.orca

        def close_during_deferred_show(*words, **kwargs):
            if words[:2] == ('orchestration', 'request-show'):
                self.requests.update(dc_race['id'], lambda r: r['delivery'].update(invalidated='closed'))
                self.native.terminals.pop('term_def-cl', None)
                return {'ok': True, '_meta': {'runtimeId': 'rt-test'}, 'result': {
                    'requestId': rid_dcr, 'state': 'failed', 'method': 'orchestration.send',
                    'error': {'code': 'run_not_found'},
                }}
            return orig_orca_dc(*words, **kwargs)

        with patch.object(self.native, 'orca', side_effect=close_during_deferred_show):
            res_dcr = self.service.deliver(dc_race['id'])
        self.assertEqual(res_dcr['state'], 'closed')
        self.assertEqual(res_dcr['delivery'].get('invalidated'), 'closed')
        self.assertFalse(any(i['id'] == dc_race['id'] for i in q.needs_you(self.requests.rows(), now=self.now)))

        # 11) a7.1: Deferred reconciliation marks a run_not_found row orphaned FIRST, then an already-authorized
        #     original-sender owner.close writes -> settles directly to closed while preserving attempt + proof.
        self.native.add_terminal(
            'term_orph-cl', incarnation='inc-oc-1',
            worktree=str(c.HOME / 'worktrees/fixture/issue-95'), agent='codex',
            tab='tab-oc1', leaf='leaf-oc1', run_id='run_oc-1',
        )
        oc_row = self._bind_and_answer(self._ask('term_orph-cl', ref='orphaned-then-close')['request'], option=0, mid=95)
        oc_attr = self._sender_attr('term_orph-cl')
        with patch.object(fam_pod, 'send_to_run', return_value={'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}):
            self.service.deliver(oc_row['id'])
        rid_oc = oc_row['delivery']['retry_id']
        self.native.ledger[rid_oc] = {
            'requestId': rid_oc, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        orig_retire_oc = self.service.requests.retire

        def reconcile_before_close(ident, state, **kwargs):
            if ident == oc_row['id'] and state == 'closed':
                self.native.terminals.pop('term_orph-cl', None)
                orph = self.service.deliver(oc_row['id'])
                self.assertTrue(q.is_orphaned_answer(orph))
            return orig_retire_oc(ident, state, **kwargs)

        with patch.object(self.service.requests, 'retire', side_effect=reconcile_before_close):
            closed_oc = self.service.internal({
                'v': 1, 'op': 'owner.close', 'id': oc_row['id'], 'sender': oc_attr,
            }, WHO, Peer())
        self.assertTrue(closed_oc['ok'])
        req_oc = closed_oc['request']
        self.assertEqual(req_oc['state'], 'closed')
        self.assertEqual(req_oc['delivery'].get('invalidated'), 'closed')
        self.assertIsNotNone(req_oc['delivery'].get('attempted_at'))
        self.assertEqual(req_oc['delivery'].get('orphaned', {}).get('kind'), 'terminal_census_absent')
        self.assertFalse(any(i['id'] == oc_row['id'] for i in q.needs_you(self.requests.rows(), now=self.now)))


class ReboundRunDeliveryTests(RoleAnswerReadbackTests):
    """Fixtures modeled on oq-2edb67ee (theme #190), oq-8959562e (theme C2-05), and oq-f55c13be (theme P5)."""

    def setUp(self):
        super().setUp()
        self.admin.registered = ['os', 'fixture', 'other', 'theme']

    def _switch_terminal_run(self, handle, old_run, new_run, *, pane_key=None):
        if old_run in self.native.runs:
            self.native.runs[old_run]['coordinator_handle'] = None
        row = {'id': new_run, 'status': 'active', 'coordinator_handle': handle,
               'consumer_generation': 1, 'legacy': 0}
        if pane_key is not None:
            row['coordinator_pane_key'] = pane_key
        self.native.runs[new_run] = row

    def test_rebound_run_delivers_theme_lead_fixtures_and_carries_pending_cards(self):
        import om_roles_thin as rt
        from om_work.status import _owner_answer_delivery

        lead = rt.lifecycle('start', 'lead', 'theme', store=self.store, native=self.native)['record']
        handle = lead['terminal']
        lead_run = lead['run']

        # Fixture 1 (oq-2edb67ee / theme #190): theme lead asks while on lead Run, plus a sibling pending card,
        # then switches to a new Run on the same terminal/incarnation/worktree.
        card_190 = self._bind_and_answer(
            self._ask(handle, ref='theme-190',
                      question='Review cap reached on #190 (J3Popover sheet); how to continue?',
                      options=('Split and retry', 'One more round'))['request'],
            option=0, mid=5470,
        )
        sibling_open = self._ask(
            handle, ref='theme-190-sibling',
            question='Should we keep the follow-up open on #190 (J3Popover sheet)?',
            options=('Keep open', 'Close it'),
        )['request']

        self._switch_terminal_run(handle, lead_run, 'run_c6bf6efc6a73')
        delivered = self.service.deliver(card_190['id'])
        self.assertEqual(delivered['state'], 'delivered')
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_c6bf6efc6a73')
        # Original source identity remains immutable; rebound routing lives in delivery.
        self.assertEqual(delivered['source']['answer_run'], lead_run)
        self.assertEqual(delivered['delivery']['rebound_run'], 'run_c6bf6efc6a73')
        self.assertEqual(delivered['delivery']['rebound_from_run'], lead_run)
        self.assertEqual(_owner_answer_delivery(delivered, delivered['answered_at'], self.now + 10), 'delivered')

        # Sibling pending card on the same terminal/seat was carried in delivery (keeping source immutable),
        # and revalidates its route at its own send (contradictory pane blocks delivery).
        carried = self.requests.get(sibling_open['id'])
        self.assertEqual(carried['source']['answer_run'], lead_run)
        self.assertEqual(carried['delivery']['rebound_run'], 'run_c6bf6efc6a73')
        self.assertEqual(carried['delivery']['rebound_from_run'], lead_run)
        answered_sibling = self._bind_and_answer(carried, option=0, mid=5471)
        self.native.runs['run_c6bf6efc6a73']['coordinator_pane_key'] = 'tab-wrong:leaf-wrong'
        blocked_sibling = self.service.deliver(answered_sibling['id'])
        self.assertTrue(blocked_sibling['delivery']['final'])
        self.assertEqual(blocked_sibling['delivery']['send_refused'], 'pane_mismatch')
        self.assertIsNone(blocked_sibling['delivery']['receipt'])
        self.native.runs['run_c6bf6efc6a73'].pop('coordinator_pane_key', None)

        # Fixture 2 (oq-f55c13be / theme P5): theme lead asks while on an issue Run, then switches back to lead Run.
        self._switch_terminal_run(handle, 'run_c6bf6efc6a73', 'run_0d16238374f6')
        card_p5 = self._bind_and_answer(
            self._ask(handle, ref='theme-p5',
                      question='Parity tool #214 (parity tool) hit review cap; how to continue?',
                      options=('One more review round on the fix', 'Ship as is'))['request'],
            option=0, mid=5483,
        )
        self._switch_terminal_run(handle, 'run_0d16238374f6', lead_run)
        delivered_p5 = self.service.deliver(card_p5['id'])
        self.assertEqual(delivered_p5['state'], 'delivered')
        self.assertEqual(delivered_p5['delivery']['receipt']['to'], 'run:' + lead_run)
        self.assertEqual(delivered_p5['source']['answer_run'], 'run_0d16238374f6')
        self.assertEqual(delivered_p5['delivery']['rebound_run'], lead_run)
        self.assertEqual(delivered_p5['delivery']['rebound_from_run'], 'run_0d16238374f6')

        # Original sender can acknowledge the delivered rebound answer normally.
        ack = self.service.internal({
            'v': 1, 'op': 'owner.ack', 'id': delivered_p5['id'],
            'retry_id': delivered_p5['delivery']['retry_id'], 'sender': self._sender_attr(handle),
        }, WHO, Peer())
        self.assertTrue(ack['ok'])
        self.assertEqual(ack['request']['delivery']['receipt']['stage'], 'asker_acknowledged')

    def test_rebound_run_delivers_theme_c2_coordinator_fixture(self):
        import om_pod_reads as pod_reads
        from om_work.status import _owner_answer_delivery

        # Fixture 3 (oq-8959562e / theme C2-05): theme job-c2-coordinator asks on run_fd3aae62f59a,
        # then switches to run_e62cf9572ed0 (Theme 5.0 C2).
        handle = 'term_b8e51d08'
        wt = str(c.HOME / 'worktrees/theme/job-c2-coordinator')
        self.native.add_terminal(
            handle, incarnation='inc-c2-1', worktree=wt, agent='claude',
            tab='tab-c2', leaf='leaf-c2', run_id='run_fd3aae62f59a',
        )
        card_c2 = self._bind_and_answer(
            self._ask(handle, ref='theme-c2-05',
                      question='#207 (Theme 5.0 C2-05) review failed twice; how to continue?',
                      options=('One more round', 'Split'))['request'],
            option=0, mid=5473,
        )
        self._switch_terminal_run(handle, 'run_fd3aae62f59a', 'run_e62cf9572ed0')
        self.native.pod_objective = lambda task, timeout=15, local=True: None
        # Verified association via the objective's owner wait on this exact card allows delivery.
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-207', repository='j3w1/theme', branch='theme5/c2-05-prose',
                worktree=str(c.HOME / 'worktrees/theme/c2-05-prose'),
                run='run_e62cf9572ed0',
                waits=(pod_reads.Wait('issue-207', 'owner', card_c2['id'], self.now),),
                problem=None,
            ),
        ]

        delivered = self.service.deliver(card_c2['id'])
        self.assertEqual(delivered['state'], 'delivered')
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_e62cf9572ed0')
        self.assertEqual(delivered['source']['answer_run'], 'run_fd3aae62f59a')
        self.assertEqual(delivered['delivery']['rebound_run'], 'run_e62cf9572ed0')
        self.assertEqual(delivered['delivery']['rebound_from_run'], 'run_fd3aae62f59a')
        self.assertEqual(_owner_answer_delivery(delivered, delivered['answered_at'], self.now + 10), 'delivered')

    def test_rebound_run_delivers_to_another_job_of_the_same_tab_and_folder(self):
        """#1349: one tab works on two Pod objectives in one folder."""
        import om_pod_reads as pod_reads

        def ask(name, mid, *, seat='docs-pages', folder=None):
            wt = str(c.HOME / 'worktrees/theme' / seat)
            handle, first, second = f'term_{name}', f'run_{name}-1', f'run_{name}-2'
            self.native.add_terminal(handle, incarnation=f'inc-{name}', worktree=wt, agent='claude',
                                     tab=f'tab-{name}', leaf=f'leaf-{name}', run_id=first)
            card = self._bind_and_answer(self._ask(handle, ref=f'{name}-q')['request'], option=0, mid=mid)
            self._switch_terminal_run(handle, first, second)
            runs = {'issue-379': first, 'issue-899': second}
            self.native.pod_objective = lambda task, timeout=15, local=True: (
                {'objective': task, 'state': 'open', 'run': runs[task]} if task in runs else None)
            self.native.pod_objectives = lambda timeout=15: [
                pod_reads.Row(objective=objective, repository='j3w1/theme', branch=objective, worktree=where,
                              run=runs[objective], waits=(), problem=None)
                for objective, where in (('issue-379', wt), ('issue-899', folder or wt))]
            return card, first, second

        def mails(card):
            return [args for args, _ in self.native.calls
                    if args[:2] == ('orchestration', 'send') and card['id'] in ' '.join(map(str, args))]

        # The folder may carry neither job's name, the asking job's or the current one's.
        for mid, seat in ((641, 'docs-pages'), (645, 'issue-379'), (646, 'issue-899')):
            with self.subTest(seat=seat):
                card, first, second = ask('in-' + seat, mid, seat=seat)
                delivered = self.service.deliver(card['id'])
                self.assertEqual((delivered['state'], delivered['delivery'].get('send_refused')), ('delivered', None))
                self.assertEqual(delivered['delivery']['receipt']['to'], 'run:' + second)
                self.assertEqual(delivered['delivery']['rebound_from_run'], first)
                self.service.deliver(card['id'])
                self.assertEqual(len(mails(card)), 1)

        # A job in the same folder whose Run another tab holds gets nothing: neither the asking Run nor the second one.
        for name, mid, taken, code in (('asking-taken', 642, 0, 'run_moved_to_other_terminal'), ('second-taken', 643, 1, None)):
            with self.subTest(name=name):
                card, *runs = ask(name, mid)
                self.native.runs[runs[taken]]['coordinator_handle'] = 'term_other-tab'
                refused = self.service.deliver(card['id'])
                self.assertEqual((refused['state'], refused['delivery'].get('send_refused')), ('answered', code))
                self.assertIsNone(refused['delivery']['receipt'])
                self.assertEqual(mails(card), [])

        for mid, seat in ((644, 'docs-pages'), (647, 'issue-379')):
            with self.subTest(other_folder=seat):
                card, *_ = ask('far-' + seat, mid, seat=seat, folder=str(c.HOME / 'worktrees/theme/unrelated'))
                self.assertEqual(self.service.deliver(card['id'])['delivery']['send_refused'], 'objective_mismatch')
                self.assertEqual(mails(card), [])

    def test_rebound_run_fails_closed_with_named_reasons_on_seat_mismatch(self):
        import om_pod_reads as pod_reads
        import om_roles_thin as rt

        # 1) Recorded Run now held by a different terminal -> fail closed (run_moved_to_other_terminal).
        h1 = 'term_c2-moved'
        self.native.add_terminal(
            h1, incarnation='inc-m1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-m1', leaf='leaf-m1', run_id='run_old-m1',
        )
        r1 = self._bind_and_answer(self._ask(h1, ref='moved-run-q')['request'], option=0, mid=601)
        self.native.runs['run_old-m1']['coordinator_handle'] = 'term_other-seat'
        self.native.runs['run_new-m1'] = {'id': 'run_new-m1', 'status': 'active', 'coordinator_handle': h1,
                                          'consumer_generation': 1, 'legacy': 0}
        res1 = self.service.deliver(r1['id'])
        self.assertEqual(res1['state'], 'answered')
        self.assertTrue(res1['delivery']['final'])
        self.assertEqual(res1['delivery']['send_refused'], 'run_moved_to_other_terminal')
        self.assertIn('different terminal', res1['delivery']['detail'])
        self.assertIsNone(res1['delivery']['receipt'])

        # 2) Current Run belongs to a running role seat -> fail closed (role_conflict).
        director = rt.lifecycle('start', 'director', None, store=self.store, native=self.native)['record']
        h2 = 'term_c2-role-conflict'
        self.native.add_terminal(
            h2, incarnation='inc-rc1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-rc1', leaf='leaf-rc1', run_id='run_old-rc1',
        )
        r2 = self._bind_and_answer(self._ask(h2, ref='role-conflict-q')['request'], option=0, mid=602)
        self._switch_terminal_run(h2, 'run_old-rc1', director['run'])
        res2 = self.service.deliver(r2['id'])
        self.assertTrue(res2['delivery']['final'])
        self.assertEqual(res2['delivery']['send_refused'], 'role_conflict')
        self.assertIn('role seat', res2['delivery']['detail'])
        self.assertIsNone(res2['delivery']['receipt'])

        # 3) Single-objective coordinator whose open Pod objective is still on the old Run -> fail closed (objective_mismatch).
        h3 = 'term_obj-mismatch'
        wt3 = str(c.HOME / 'worktrees/os/issue-1256')
        self.native.add_terminal(
            h3, incarnation='inc-om1', worktree=wt3, agent='claude',
            tab='tab-om1', leaf='leaf-om1', run_id='run_old-om1',
        )
        r3 = self._bind_and_answer(self._ask(h3, ref='obj-mismatch-q')['request'], option=0, mid=603)
        self._switch_terminal_run(h3, 'run_old-om1', 'run_new-om1')
        self.native.pod_objective = lambda task, timeout=15, local=True: {
            'objective': 'issue-1256', 'state': 'open', 'run': 'run_old-om1', 'worktree': wt3,
        }
        res3 = self.service.deliver(r3['id'])
        self.assertTrue(res3['delivery']['final'])
        self.assertEqual(res3['delivery']['send_refused'], 'objective_mismatch')
        self.assertIn('open Pod objective', res3['delivery']['detail'])
        self.assertIsNone(res3['delivery']['receipt'])

        # 4) Current Run bound in Pod to a different repository -> fail closed (repository_mismatch).
        h4 = 'term_repo-mismatch'
        wt4 = str(c.HOME / 'worktrees/theme/job-c2-coordinator')
        self.native.add_terminal(
            h4, incarnation='inc-rm1', worktree=wt4, agent='claude',
            tab='tab-rm1', leaf='leaf-rm1', run_id='run_old-rm1',
        )
        r4 = self._bind_and_answer(self._ask(h4, ref='repo-mismatch-q')['request'], option=0, mid=604)
        self._switch_terminal_run(h4, 'run_old-rm1', 'run_new-rm1')
        self.native.pod_objective = lambda task, timeout=15, local=True: None
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-9', repository='j3w1/other', branch='orca/issue-9',
                worktree=str(c.HOME / 'worktrees/other/issue-9'),
                run='run_new-rm1', waits=(), problem=None,
            ),
        ]
        res4 = self.service.deliver(r4['id'])
        self.assertTrue(res4['delivery']['final'])
        self.assertEqual(res4['delivery']['send_refused'], 'repository_mismatch')
        self.assertIn('different repository', res4['delivery']['detail'])
        self.assertIsNone(res4['delivery']['receipt'])

        # 5) Coordinator whose current Run belongs to a different objective in the SAME repository -> objective_mismatch.
        h5b = 'term_same-repo-diff-obj'
        wt5b = str(c.HOME / 'worktrees/theme/job-c2-coordinator')
        self.native.add_terminal(
            h5b, incarnation='inc-sr1', worktree=wt5b, agent='claude',
            tab='tab-sr1', leaf='leaf-sr1', run_id='run_old-sr1',
        )
        r5b = self._bind_and_answer(self._ask(h5b, ref='same-repo-diff-obj-q')['request'], option=0, mid=605)
        self._switch_terminal_run(h5b, 'run_old-sr1', 'run_new-sr1')
        self.native.pod_objective = lambda task, timeout=15, local=True: None
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-999', repository='j3w1/theme', branch='theme5/unrelated',
                worktree=str(c.HOME / 'worktrees/theme/unrelated'),
                run='run_new-sr1', waits=(), problem=None,
            ),
        ]
        res5b = self.service.deliver(r5b['id'])
        self.assertTrue(res5b['delivery']['final'])
        self.assertEqual(res5b['delivery']['send_refused'], 'objective_mismatch')
        self.assertIsNone(res5b['delivery']['receipt'])

        # 6) Standing role whose current Run belongs to another repository -> repository_mismatch.
        lead = rt.lifecycle('start', 'lead', 'theme', store=self.store, native=self.native)['record']
        r_lead_cross = self._bind_and_answer(self._ask(lead['terminal'], ref='lead-cross-repo-q')['request'], option=0, mid=606)
        self._switch_terminal_run(lead['terminal'], lead['run'], 'run_other-repo-lead')
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-77', repository='j3w1/other', branch='orca/issue-77',
                worktree=str(c.HOME / 'worktrees/other/issue-77'),
                run='run_other-repo-lead', waits=(), problem=None,
            ),
        ]
        res_lead_cross = self.service.deliver(r_lead_cross['id'])
        self.assertTrue(res_lead_cross['delivery']['final'])
        self.assertEqual(res_lead_cross['delivery']['send_refused'], 'repository_mismatch')
        self.assertIsNone(res_lead_cross['delivery']['receipt'])

        # 7) Malformed pane data (empty string) -> pane_mismatch.
        h5 = 'term_pane-mismatch'
        wt5 = str(c.HOME / 'worktrees/theme/job-c2-coordinator')
        self.native.add_terminal(
            h5, incarnation='inc-pm1', worktree=wt5, agent='claude',
            tab='tab-pm1', leaf='leaf-pm1', run_id='run_old-pm1',
        )
        r5 = self._bind_and_answer(self._ask(h5, ref='pane-mismatch-q')['request'], option=0, mid=607)
        self._switch_terminal_run(h5, 'run_old-pm1', 'run_new-pm1', pane_key='')
        self.native.pod_objectives = lambda timeout=15: []
        res5 = self.service.deliver(r5['id'])
        self.assertTrue(res5['delivery']['final'])
        self.assertEqual(res5['delivery']['send_refused'], 'pane_mismatch')
        self.assertIsNone(res5['delivery']['receipt'])

        # 8) Partial/unreadable Pod inventory holds refusal (nothing sent).
        h7 = 'term_partial-pod'
        self.native.add_terminal(
            h7, incarnation='inc-pp1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-pp1', leaf='leaf-pp1', run_id='run_old-pp1',
        )
        r7 = self._bind_and_answer(self._ask(h7, ref='partial-pod-q')['request'], option=0, mid=608)
        self._switch_terminal_run(h7, 'run_old-pp1', 'run_new-pp1')
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-bad', repository='j3w1/theme', branch=None, worktree=None,
                run=None, waits=(), problem='unreadable',
            ),
        ]
        res7 = self.service.deliver(r7['id'])
        self.assertEqual(res7['state'], 'answered')
        self.assertFalse(res7['delivery'].get('final'))
        self.assertIn('partial or unreadable', res7['delivery']['detail'])
        self.assertIsNone(res7['delivery']['receipt'])

        # 9) run-show returning a different Run ID with no coordinator_handle -> held, nothing sent.
        h8 = 'term_wrong-run-show'
        self.native.add_terminal(
            h8, incarnation='inc-wr1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-wr1', leaf='leaf-wr1', run_id='run_old-wr1',
        )
        r8 = self._bind_and_answer(self._ask(h8, ref='wrong-run-show-q')['request'], option=0, mid=609)
        self._switch_terminal_run(h8, 'run_old-wr1', 'run_new-wr1')
        self.native.pod_objectives = lambda timeout=15: []
        orig_orca = self.native.orca
        def mismatched_run_show(*words, **kwargs):
            if words == ('orchestration', 'run-show', '--id', 'run_old-wr1'):
                return self.native._reply(run={'id': 'run_unrelated', 'coordinator_handle': None})
            return orig_orca(*words, **kwargs)
        with patch.object(self.native, 'orca', side_effect=mismatched_run_show):
            res8 = self.service.deliver(r8['id'])
        self.assertEqual(res8['state'], 'answered')
        self.assertIsNone(res8['delivery']['receipt'])

        # 10) Recipient race: run-use moves target Run to another terminal during pod_objectives -> recipient_changed.
        h9 = 'term_race'
        self.native.add_terminal(
            h9, incarnation='inc-ra1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-ra1', leaf='leaf-ra1', run_id='run_old-ra1',
        )
        r9 = self._bind_and_answer(self._ask(h9, ref='race-q')['request'], option=0, mid=610)
        self._switch_terminal_run(h9, 'run_old-ra1', 'run_new-ra1')
        def steal_during_pod(timeout=15):
            self.native.runs['run_new-ra1']['coordinator_handle'] = 'term_other-thief'
            self.native.runs['run_new-ra1']['consumer_generation'] += 1
            return []
        self.native.pod_objectives = steal_during_pod
        res9 = self.service.deliver(r9['id'])
        self.assertTrue(res9['delivery']['final'])
        self.assertEqual(res9['delivery']['send_refused'], 'recipient_changed')
        self.assertIsNone(res9['delivery']['receipt'])

        # 10b) Recipient race AFTER intent/verification (during admin state check before send_to_run) -> rolled back, nothing sent.
        h9b = 'term_race-post-intent'
        self.native.add_terminal(
            h9b, incarnation='inc-ra2', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-ra2', leaf='leaf-ra2', run_id='run_old-ra2',
        )
        r9b = self._bind_and_answer(self._ask(h9b, ref='race-post-intent-q')['request'], option=0, mid=612)
        self._switch_terminal_run(h9b, 'run_old-ra2', 'run_new-ra2')
        self.native.pod_objectives = lambda timeout=15: []
        orig_state = self.admin.state
        state_calls = {'n': 0}
        def steal_after_intent():
            state_calls['n'] += 1
            # Call 1: deliver() guard, 2: _mail() ordinary check, 3: pre-intent state,
            # 4: inside intent(), 5: post-intent state right before final pre-send re-verification.
            if state_calls['n'] == 5:
                self.native.runs['run_new-ra2']['coordinator_handle'] = 'term_post-intent-thief'
                self.native.runs['run_new-ra2']['consumer_generation'] += 1
            return orig_state()
        with patch.object(self.admin, 'state', side_effect=steal_after_intent):
            res9b = self.service.deliver(r9b['id'])
        self.assertTrue(res9b['delivery']['final'])
        self.assertEqual(res9b['delivery']['send_refused'], 'recipient_changed')
        self.assertIsNone(res9b['delivery']['receipt'])
        self.assertNotIn('attempted_at', res9b['delivery'])
        self.assertNotIn('mail', res9b['delivery'])

        # 10c) Omitted coordinator_handle on old Run or missing consumer_generation on new Run -> held, nothing sent.
        h9c = 'term_partial-run'
        self.native.add_terminal(
            h9c, incarnation='inc-pr1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-pr1', leaf='leaf-pr1', run_id='run_old-pr1',
        )
        r9c = self._bind_and_answer(self._ask(h9c, ref='partial-run-q')['request'], option=0, mid=613)
        self._switch_terminal_run(h9c, 'run_old-pr1', 'run_new-pr1')
        self.native.runs['run_old-pr1'].pop('coordinator_handle', None)
        res9c = self.service.deliver(r9c['id'])
        self.assertEqual(res9c['state'], 'answered')
        self.assertFalse(res9c['delivery'].get('final'))
        self.assertIsNone(res9c['delivery']['receipt'])
        self.native.runs['run_old-pr1']['coordinator_handle'] = None
        self.native.runs['run_new-pr1'].pop('consumer_generation', None)
        res9c2 = self.service.deliver(r9c['id'])
        self.assertEqual(res9c2['state'], 'answered')
        self.assertFalse(res9c2['delivery'].get('final'))
        self.assertIsNone(res9c2['delivery']['receipt'])

        # 10d) Partial/ambiguous Pod waits (waits=None) stays retryable instead of final objective_mismatch.
        h9d = 'term_none-waits'
        self.native.add_terminal(
            h9d, incarnation='inc-nw1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-nw1', leaf='leaf-nw1', run_id='run_old-nw1',
        )
        r9d = self._bind_and_answer(self._ask(h9d, ref='none-waits-q')['request'], option=0, mid=614)
        self._switch_terminal_run(h9d, 'run_old-nw1', 'run_new-nw1')
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-207', repository='j3w1/theme', branch='theme5/c2-05-prose',
                worktree=str(c.HOME / 'worktrees/theme/c2-05-prose'),
                run='run_new-nw1', waits=None, problem=None,
            ),
        ]
        res9d = self.service.deliver(r9d['id'])
        self.assertEqual(res9d['state'], 'answered')
        self.assertFalse(res9d['delivery'].get('final'))
        self.assertIn('partial or ambiguous', res9d['delivery']['detail'])
        self.assertIsNone(res9d['delivery']['receipt'])
        self.native.pod_objectives = lambda timeout=15: []

        # 10e) Malformed fresh consumer_generation (bool True == 1) is rejected before send (a3.3).
        h9e = 'term_bool-gen'
        self.native.add_terminal(
            h9e, incarnation='inc-bg1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-bg1', leaf='leaf-bg1', run_id='run_old-bg1',
        )
        r9e = self._bind_and_answer(self._ask(h9e, ref='bool-gen-q')['request'], option=0, mid=615)
        self._switch_terminal_run(h9e, 'run_old-bg1', 'run_new-bg1')
        orig_orca_bg = self.native.orca
        bg_shows = {'n': 0}
        def bool_gen_orca(*words, **kwargs):
            if words == ('orchestration', 'run-show', '--id', 'run_new-bg1'):
                bg_shows['n'] += 1
                if bg_shows['n'] == 2:
                    return self.native._reply(run={
                        'id': 'run_new-bg1', 'status': 'active', 'coordinator_handle': h9e,
                        'consumer_generation': True, 'legacy': 0,
                    })
            return orig_orca_bg(*words, **kwargs)
        with patch.object(self.native, 'orca', side_effect=bool_gen_orca):
            res9e = self.service.deliver(r9e['id'])
        self.assertEqual(res9e['state'], 'answered')
        self.assertIsNone(res9e['delivery']['receipt'])
        self.assertNotIn('attempted_at', res9e['delivery'])
        self.assertNotIn('mail', res9e['delivery'])

        # 10f) Control Stop during final native verification aborts before send_to_run (a3.2).
        h9f = 'term_stop-race'
        self.native.add_terminal(
            h9f, incarnation='inc-st1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-st1', leaf='leaf-st1', run_id='run_old-st1',
        )
        r9f = self._bind_and_answer(self._ask(h9f, ref='stop-race-q')['request'], option=0, mid=616)
        self._switch_terminal_run(h9f, 'run_old-st1', 'run_new-st1')
        mode_box = {'mode': 'normal'}
        orig_state_st = self.admin.state
        orig_orca_st = self.native.orca
        st_shows = {'n': 0}
        def stop_during_final_show(*words, **kwargs):
            res = orig_orca_st(*words, **kwargs)
            if words == ('orchestration', 'run-show', '--id', 'run_new-st1'):
                st_shows['n'] += 1
                if st_shows['n'] == 2:
                    mode_box['mode'] = 'stopped'
            return res
        with patch.object(self.admin, 'state', side_effect=lambda: {**orig_state_st(), 'mode': mode_box['mode']}), \
             patch.object(self.native, 'orca', side_effect=stop_during_final_show):
            res9f = self.service.deliver(r9f['id'])
        self.assertEqual(res9f['state'], 'superseded')
        self.assertTrue(res9f['delivery']['final'])
        self.assertIsNone(res9f['delivery']['receipt'])
        self.assertNotIn('attempted_at', res9f['delivery'])
        self.assertNotIn('mail', res9f['delivery'])

        # 10g) Concurrent owner.close + unreadable final run-show preserves closed outcome (a4.3).
        h9g = 'term_close-unreadable'
        self.native.add_terminal(
            h9g, incarnation='inc-cu1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-cu1', leaf='leaf-cu1', run_id='run_old-cu1',
        )
        r9g = self._bind_and_answer(self._ask(h9g, ref='close-unreadable-q')['request'], option=0, mid=617)
        self._switch_terminal_run(h9g, 'run_old-cu1', 'run_new-cu1')
        orig_orca_cu = self.native.orca
        cu_shows = {'n': 0}
        def close_and_unreadable(*words, **kwargs):
            if words == ('orchestration', 'run-show', '--id', 'run_new-cu1'):
                cu_shows['n'] += 1
                if cu_shows['n'] == 2:
                    # Simulate concurrent owner.close marking the attempted row invalidated='closed'.
                    self.requests.update(r9g['id'], lambda r: r['delivery'].update(invalidated='closed'))
                    return {'ok': False, 'code': 'runtime_timeout', 'outage': True}
            return orig_orca_cu(*words, **kwargs)
        with patch.object(self.native, 'orca', side_effect=close_and_unreadable):
            res9g = self.service.deliver(r9g['id'])
        self.assertEqual(res9g['state'], 'closed')
        self.assertTrue(res9g['delivery']['final'])
        self.assertEqual(res9g['delivery'].get('invalidated'), 'closed')
        self.assertIsNone(res9g['delivery']['receipt'])
        self.assertNotIn('attempted_at', res9g['delivery'])

        # 10h) Control Stop committed right at the final locked request read aborts before send_to_run (a4.2).
        h9h = 'term_stop-lock-boundary'
        self.native.add_terminal(
            h9h, incarnation='inc-sl1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-sl1', leaf='leaf-sl1', run_id='run_old-sl1',
        )
        r9h = self._bind_and_answer(self._ask(h9h, ref='stop-lock-boundary-q')['request'], option=0, mid=618)
        self._switch_terminal_run(h9h, 'run_old-sl1', 'run_new-sl1')
        mode_sl = {'mode': 'normal'}
        orig_state_sl = self.admin.state
        orig_read_sl = self.service.requests._read
        sl_reads = {'n': 0}
        def stop_at_final_read(ident, *args, **kwargs):
            row_val = orig_read_sl(ident, *args, **kwargs)
            if ident == r9h['id'] and row_val.get('delivery', {}).get('mail'):
                sl_reads['n'] += 1
                if sl_reads['n'] == 1:
                    mode_sl['mode'] = 'stopped'
            return row_val
        with patch.object(self.admin, 'state', side_effect=lambda: {**orig_state_sl(), 'mode': mode_sl['mode']}), \
             patch.object(self.service.requests, '_read', side_effect=stop_at_final_read):
            res9h = self.service.deliver(r9h['id'])
        self.assertEqual(res9h['state'], 'superseded')
        self.assertTrue(res9h['delivery']['final'])
        self.assertIsNone(res9h['delivery']['receipt'])
        self.assertNotIn('attempted_at', res9h['delivery'])
        self.assertNotIn('mail', res9h['delivery'])

        # 10i) Transient control-state read failure inside rollback_unsent preserves known-unsent state so retry delivers (a5.1).
        h9i = 'term_rollback-ctrl-err'
        self.native.add_terminal(
            h9i, incarnation='inc-rce1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-rce1', leaf='leaf-rce1', run_id='run_old-rce1',
        )
        r9i = self._bind_and_answer(self._ask(h9i, ref='rollback-ctrl-err-q')['request'], option=0, mid=619)
        self._switch_terminal_run(h9i, 'run_old-rce1', 'run_new-rce1')
        orig_state_rce = self.admin.state
        orig_orca_rce = self.native.orca
        rce_state = {'fail_next_state': False, 'shows': 0}
        def timeout_then_ctrl_err(*words, **kwargs):
            if words == ('orchestration', 'run-show', '--id', 'run_new-rce1'):
                rce_state['shows'] += 1
                if rce_state['shows'] == 2:
                    rce_state['fail_next_state'] = True
                    return {'ok': False, 'code': 'runtime_timeout', 'outage': True}
            return orig_orca_rce(*words, **kwargs)
        def flaky_state():
            if rce_state['fail_next_state']:
                rce_state['fail_next_state'] = False
                raise OSError('transient control read error')
            return orig_state_rce()
        with patch.object(self.admin, 'state', side_effect=flaky_state), \
             patch.object(self.native, 'orca', side_effect=timeout_then_ctrl_err):
            res9i_first = self.service.deliver(r9i['id'])
        self.assertEqual(res9i_first['state'], 'answered')
        self.assertFalse(res9i_first['delivery'].get('final'))
        self.assertNotIn('attempted_at', res9i_first['delivery'])
        self.assertNotIn('mail', res9i_first['delivery'])
        self.assertIsNone(res9i_first['delivery']['receipt'])
        # Subsequent healthy retry delivers cleanly without stranding in unknown/final.
        self.now += 1000
        res9i_retry = self.service.deliver(r9i['id'])
        self.assertEqual(res9i_retry['state'], 'delivered')
        self.assertEqual(res9i_retry['delivery']['receipt']['to'], 'run:run_new-rce1')

        # 11) Sender terminal has no current Run -> fail closed with named reason (retryable, nothing sent).
        h6 = 'term_no-run'
        self.native.add_terminal(
            h6, incarnation='inc-nr1', worktree=str(c.HOME / 'worktrees/theme/job-c2-coordinator'),
            agent='claude', tab='tab-nr1', leaf='leaf-nr1', run_id='run_old-nr1',
        )
        r6 = self._bind_and_answer(self._ask(h6, ref='no-run-q')['request'], option=0, mid=611)
        self.native.runs['run_old-nr1']['coordinator_handle'] = None
        res6 = self.service.deliver(r6['id'])
        self.assertEqual(res6['state'], 'answered')
        self.assertFalse(res6['delivery'].get('final'))
        self.assertIn('sender terminal has no current Run', res6['delivery']['detail'])
        self.assertIsNone(res6['delivery']['receipt'])

    def test_frozen_run_not_found_recovers_to_verified_current_run_and_preserves_uncertain_intent(self):
        import om_admin_fam_pod as fam_pod

        h = 'term_recover'
        wt = str(c.HOME / 'worktrees/theme/job-c2-coordinator')
        self.native.add_terminal(
            h, incarnation='inc-rec1', worktree=wt, agent='claude',
            tab='tab-rec1', leaf='leaf-rec1', run_id='run_rec-old',
        )
        row = self._bind_and_answer(self._ask(h, ref='recover-q')['request'], option=0, mid=620)
        first_retry = row['delivery']['retry_id']
        with patch.object(fam_pod, 'send_to_run',
                          return_value={'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}):
            frozen = self.service.deliver(row['id'])
        self.assertEqual(frozen['state'], 'unknown')
        self.assertTrue(frozen['delivery']['final'])
        self.assertEqual(frozen['delivery']['send_refused'], 'run_not_found')

        # Switch live terminal to a new Run, but with uncertain (pending) request-show -> must NOT resend.
        self._switch_terminal_run(h, 'run_rec-old', 'run_rec-new')
        self.native.ledger[first_retry] = {'requestId': first_retry, 'state': 'pending', 'method': 'orchestration.send'}
        self.now += 1000
        still_frozen = self.service.deliver(row['id'])
        self.assertEqual(still_frozen['state'], 'unknown')
        self.assertTrue(still_frozen['delivery']['final'])
        self.assertEqual(still_frozen['delivery']['retry_id'], first_retry)

        # Exact no-effect proof -> recovers under a separate retry_id and delivers to run_rec-new.
        self.native.ledger[first_retry] = {
            'requestId': first_retry, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        self.now += 1000
        recovered = self.service.deliver(row['id'])
        self.assertEqual(recovered['state'], 'delivered')
        self.assertNotEqual(recovered['delivery']['retry_id'], first_retry)
        self.assertEqual(recovered['delivery']['receipt']['to'], 'run:run_rec-new')
        self.assertEqual(recovered['delivery']['rebound_run'], 'run_rec-new')
        self.assertEqual(recovered['source']['answer_run'], 'run_rec-old')
        self.assertEqual(len(recovered['delivery'].get('prior_failed_mails') or []), 1)

        # Also cover returning to the ORIGINAL recorded Run after a failed replacement send (a2.3).
        h2 = 'term_recover-orig'
        self.native.add_terminal(
            h2, incarnation='inc-rec2', worktree=wt, agent='claude',
            tab='tab-rec2', leaf='leaf-rec2', run_id='run_orig-A',
        )
        row2 = self._bind_and_answer(self._ask(h2, ref='recover-orig-q')['request'], option=0, mid=621)
        retry2 = row2['delivery']['retry_id']
        self._switch_terminal_run(h2, 'run_orig-A', 'run_repl-B')
        with patch.object(fam_pod, 'send_to_run',
                          return_value={'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}):
            frozen2 = self.service.deliver(row2['id'])
        self.assertEqual(frozen2['state'], 'unknown')
        self.assertEqual(frozen2['delivery']['send_refused'], 'run_not_found')
        # Now terminal returns to its original recorded Run A, and request-show proves no effect on B.
        self._switch_terminal_run(h2, 'run_repl-B', 'run_orig-A')
        self.native.ledger[retry2] = {
            'requestId': retry2, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        self.now += 1000
        recovered2 = self.service.deliver(row2['id'])
        self.assertEqual(recovered2['state'], 'delivered')
        self.assertNotEqual(recovered2['delivery']['retry_id'], retry2)
        self.assertEqual(recovered2['delivery']['receipt']['to'], 'run:run_orig-A')
        self.assertNotIn('rebound_run', recovered2['delivery'])
        self.assertNotIn('rebound_from_run', recovered2['delivery'])

        # Return-to-original-Run recovery also enforces post-intent holder check (a3.1).
        h3 = 'term_recover-orig-race'
        self.native.add_terminal(
            h3, incarnation='inc-rec3', worktree=wt, agent='claude',
            tab='tab-rec3', leaf='leaf-rec3', run_id='run_orig-C',
        )
        row3 = self._bind_and_answer(self._ask(h3, ref='recover-orig-race-q')['request'], option=0, mid=622)
        retry3 = row3['delivery']['retry_id']
        self._switch_terminal_run(h3, 'run_orig-C', 'run_repl-D')
        with patch.object(fam_pod, 'send_to_run',
                          return_value={'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}):
            self.service.deliver(row3['id'])
        self._switch_terminal_run(h3, 'run_repl-D', 'run_orig-C')
        self.native.ledger[retry3] = {
            'requestId': retry3, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        orig_orca_r3 = self.native.orca
        r3_shows = {'n': 0}
        def steal_orig_after_intent(*words, **kwargs):
            if words == ('orchestration', 'run-show', '--id', 'run_orig-C'):
                r3_shows['n'] += 1
                # Call 1: deliver() recovery confirm, 2: _mail() pre-intent confirm, 3: _mail() post-intent confirm.
                if r3_shows['n'] == 3:
                    self.native.runs['run_orig-C']['coordinator_handle'] = 'term_orig-thief'
                    self.native.runs['run_orig-C']['consumer_generation'] += 1
            return orig_orca_r3(*words, **kwargs)
        self.now += 1000
        with patch.object(self.native, 'orca', side_effect=steal_orig_after_intent):
            res3 = self.service.deliver(row3['id'])
        self.assertTrue(res3['delivery']['final'])
        self.assertEqual(res3['delivery']['send_refused'], 'recipient_changed')
        self.assertIsNone(res3['delivery']['receipt'])
        self.assertNotIn('attempted_at', res3['delivery'])
        self.assertNotIn('mail', res3['delivery'])

        # Retry after transient final run-show failure on recovered original-Run send STILL enforces post-intent check (a4.1),
        # and a carried sibling that later delivers to its original Run clears stale carry fields (a4.4).
        h4 = 'term_recover-retry-race'
        self.native.add_terminal(
            h4, incarnation='inc-rec4', worktree=wt, agent='claude',
            tab='tab-rec4', leaf='leaf-rec4', run_id='run_orig-E',
        )
        row4 = self._bind_and_answer(self._ask(h4, ref='recover-retry-race-q')['request'], option=0, mid=623)
        retry4 = row4['delivery']['retry_id']
        self._switch_terminal_run(h4, 'run_orig-E', 'run_repl-F')
        with patch.object(fam_pod, 'send_to_run',
                          return_value={'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}):
            self.service.deliver(row4['id'])
        self._switch_terminal_run(h4, 'run_repl-F', 'run_orig-E')
        self.native.ledger[retry4] = {
            'requestId': retry4, 'state': 'failed', 'method': 'orchestration.send',
            'error': {'code': 'run_not_found'},
        }
        orig_orca_r4 = self.native.orca
        r4_shows = {'n': 0}
        def transient_then_steal(*words, **kwargs):
            if words == ('orchestration', 'run-show', '--id', 'run_orig-E'):
                r4_shows['n'] += 1
                # First recovery attempt's post-intent run-show (3rd show) is transiently unreadable -> leaves answered.
                if r4_shows['n'] == 3:
                    return {'ok': False, 'code': 'runtime_timeout', 'outage': True}
                # Second delivery retry's post-intent run-show (5th show) sees holder moved -> must refuse!
                if r4_shows['n'] == 5:
                    self.native.runs['run_orig-E']['coordinator_handle'] = 'term_retry-thief'
                    self.native.runs['run_orig-E']['consumer_generation'] += 1
            return orig_orca_r4(*words, **kwargs)
        self.now += 1000
        with patch.object(self.native, 'orca', side_effect=transient_then_steal):
            first_try = self.service.deliver(row4['id'])
            self.assertEqual(first_try['state'], 'answered')
            self.assertFalse(first_try['delivery'].get('final'))
            self.assertIsNone(first_try['delivery']['receipt'])
            self.now += 1000
            second_try = self.service.deliver(row4['id'])
        self.assertTrue(second_try['delivery']['final'])
        self.assertEqual(second_try['delivery']['send_refused'], 'recipient_changed')
        self.assertIsNone(second_try['delivery']['receipt'])
        self.assertNotIn('attempted_at', second_try['delivery'])

        # Carried sibling that later delivers to its original Run clears stale carry fields (a4.4).
        h5 = 'term_carry-return-orig'
        self.native.add_terminal(
            h5, incarnation='inc-cro1', worktree=wt, agent='claude',
            tab='tab-cro1', leaf='leaf-cro1', run_id='run_cro-orig',
        )
        sib = self._bind_and_answer(self._ask(h5, ref='carry-return-orig-q')['request'], option=0, mid=624)
        self.requests.update(sib['id'], lambda r: r['delivery'].update(
            rebound_run='run_cro-repl', rebound_from_run='run_cro-orig'))
        deliv_sib = self.service.deliver(sib['id'])
        self.assertEqual(deliv_sib['state'], 'delivered')
        self.assertEqual(deliv_sib['delivery']['receipt']['to'], 'run:run_cro-orig')
        self.assertNotIn('rebound_run', deliv_sib['delivery'])
        self.assertNotIn('rebound_from_run', deliv_sib['delivery'])

    def test_followup_reply_succeeds_after_rebound_run_delivery(self):
        import om_pod_reads as pod_reads

        h = 'term_followup-rebound'
        wt = str(c.HOME / 'worktrees/theme/job-c2-coordinator')
        self.native.add_terminal(
            h, incarnation='inc-fu1', worktree=wt, agent='claude',
            tab='tab-fu1', leaf='leaf-fu1', run_id='run_fu-old',
        )
        parent = self._ask(h, ref='followup-rebound-q')['request']
        self.requests.claim_card(parent['id'])
        self.requests.bind_card(parent['id'], nonce=parent['card']['nonce'], message_id=630, owner=OWNER)
        bot = 'b' * 64
        tap_src = {'kind': 'telegram', 'update_id': 730, 'message_id': 630, 'date': NOW}
        self.requests.card_followup(
            nonce=parent['card']['nonce'], message_id=630, owner=OWNER, action='q', bot_sha256=bot, source=tap_src,
        )
        q_src = {'kind': 'telegram', 'update_id': 731, 'message_id': 631, 'date': NOW + 1}
        parent_with_q = self.requests.card_followup(
            nonce=parent['card']['nonce'], message_id=630, owner=OWNER, answer='Why this choice?',
            bot_sha256=bot, source=q_src,
        )
        child = self.requests.followup_delivery(parent_with_q)
        self._switch_terminal_run(h, 'run_fu-old', 'run_fu-new')
        # Coordinator worktree alias with Pod objective waiting on the PARENT Telegram card ID (a2.4).
        self.native.pod_objective = lambda task, timeout=15, local=True: None
        self.native.pod_objectives = lambda timeout=15: [
            pod_reads.Row(
                objective='issue-207', repository='j3w1/theme', branch='theme5/c2-05-prose',
                worktree=str(c.HOME / 'worktrees/theme/c2-05-prose'),
                run='run_fu-new',
                waits=(pod_reads.Wait('issue-207', 'owner', parent['id'], self.now),),
                problem=None,
            ),
        ]
        delivered_child = self.service.deliver(child['id'])
        self.assertEqual(delivered_child['state'], 'delivered')
        self.assertEqual(delivered_child['delivery']['receipt']['to'], 'run:run_fu-new')
        # Immutable source equality is preserved so owner.reply succeeds after rebound delivery.
        with patch('om_admin.owner_telegram_id', return_value=str(OWNER)):
            replied = self.service.internal({
                'v': 1, 'op': 'owner.reply', 'id': child['id'],
                'text': 'Because it preserves backward compatibility.',
                'sender': self._sender_attr(h),
            }, WHO, Peer())
        self.assertTrue(replied['ok'])


if __name__ == '__main__':
    unittest.main()
