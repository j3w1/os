"""The Telegram relay and Hermes's rows wired to the real secrets broker (PES #149 W9).

The first integration (test_pm_integration) wired the CLI, the broker, the store, the engines and the controller. It
left two seams faked on each side; this module wires both.

1. **The relay and the broker** (contract section 5). An agent's pm.propose reaches the real broker, whose real
   relay_control and om_telegram_relay.control send confirm.request with its sealed memory file to the real relay's
   control socket. The relay sends the message to a fake Telegram and checks Telegram's copy exactly. The owner's
   reply goes through the relay's real interception, its request record and its broker client (SCM_CREDENTIALS on
   every message) to the broker's relay socket. There each connection is one instance of the real broker in relay
   mode (receive, handle, answer, then the deferred follow-up sync) against the real store and FakeInfisical.
2. **Hermes's rows and the broker** (contract section 7). Each row is admitted by the real admission (om_admin.Admin)
   and runs as its root step (om_admin_exec.main, in this process, as systemd-run --wait --pipe would). The row
   (om_admin_fam_owner) sends om_pm_api.call requests to the real broker, which classifies the step from its kernel
   facts as principal hermes. Values travel only by the ephemeral path, and secrets.reveal goes through the real relay.

Fake only:
- each context's kernel facts (test_pm_integration's Kernel), read by the real om_secrets_broker.facts,
  om_context.classify and om_pm_api.principal;
- the broker's main socket: a socketpair per request, as test_pm_integration has it;
- the listener of the broker's relay socket: a unix socket in a temporary folder whose server is this test's uid, so
  the relay's broker_uids names it, and SO_PASSCRED on as the broker sets it;
- Telegram (fake_telegram), Infisical (test_password_manager's FakeInfisical), and the owner reading an import file
  (the bytes om_delivery would read are the file's);
- the gateway's fresh idle runtime and recorded logical-user counts, through the relay's synthetic custody probes.

Every test ends with a value scan of everything CE keeps or says that is not a value's route (PoD#18):
- the broker's answers other than value answers, the store folder except store.json, the audit and every broker error;
- the relay's state files and log, and every Telegram call and message except an open confirmation or a reveal;
- for the rows, the whole admin state tree, the step instructions, the stored results, every launch argv, the journal
  and the step's stderr.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import contextlib
import copy
import functools
import hashlib
import http.client
import json
import os
import pathlib
import socket
import tempfile
import threading
import types
import unittest
import urllib.parse
from unittest.mock import patch

import om_admin as adm
import om_admin_fam_owner as fam
import om_password_manager as pm
import om_pm_api as api
import om_secrets as s
import om_secrets_broker as b
import om_telegram_relay as r
import test_admin
import test_admin_capabilities_pm as tacp
import test_pm_integration as tpi
from fake_telegram import FakeTelegram
from test_pm_integration import (CSV1, CSV2, CSV3, CSV_NOTE, DEV, EXAMPLE, EXAMPLE_NAME, NOTE2, PROD, PW1, PW2, PW3, PW4,
                                 SEED, VALUES)
from test_telegram_relay import CLIENT, HERMES_UID, OWNER, TOKEN

#: The real ones, before test_pm_integration's wiring replaces relay_control with its recorder.
RELAY_CONTROL = pm.relay_control
RELAY_CLIENT = r.control
OTHER = '/web/other-test/user2/'
OTHER_NAME = 'OTHER_TEST_USER2'
#: Contexts that are not the relay, each refused on the relay socket.
NOT_RELAY = ('owner', 'admin_agent', 'orca_agent', 'coding_worker', 'hermes', 'controller', 'browser', 'om-hermes')


# ---------- the parts: the broker, its relay socket, the relay ----------

class BrokerSide(tpi.Wiring):
    """test_pm_integration's wiring as a part of a test rather than its base class: the real broker, store and engines
    in a temporary state folder with a clock the test moves, FakeInfisical, the kernel facts and the main socket. The
    test case gives the assertions and cleanups. `who` is the context om_secrets.exchange connects from."""

    def __init__(self, case):
        self.case = case
        self.wire()

    def __getattr__(self, name):
        if name == 'case':
            raise AttributeError(name)
        return getattr(self.case, name)

    def adopt_example(self):
        """One synced prod account adopted from Infisical, with a TOTP seed and a note (test_pm_integration.Case)."""
        adopted = self.server.account(('web', 'example-test', 'user1'), password=PW1, totp=SEED, label='Example',
                                      origins=['https://example.test'], username='user1', note='adopted note')
        pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=self.store())
        self.server.calls.clear()
        return adopted

    def add_password(self, value, account=EXAMPLE_NAME, who='owner'):
        out = self.json_ok('password', 'add', PROD, account, '--stdin', 'apply', who=who, stdin=value.encode('utf-8'))
        return out['entry']

    def remote(self, path, key='PASSWORD'):
        stored = self.server.stored(path.rstrip('/'), key)
        return None if stored is None else pm.decode(stored)

    def proposal(self, proposal_id):
        return self.body()['proposals'][proposal_id]

    def get_value(self, ref, entry=None, field='PASSWORD'):
        """The owner's read of a value (pm.get by account and field), to compare with what a row did."""
        request = {'operation': 'pm.get', 'alias': PROD, 'account': ref, 'field': field}
        if entry:
            request['entry'] = entry
        return self.call(request, who='owner')['value']


class RelaySocket:
    """/run/om-secrets/relay.sock as systemd serves it (Accept=yes): each connection is one instance of the real broker
    in relay mode (BrokerSide.serve_one: SO_PASSCRED on, receive, handle, answer, then the deferred work). The
    connector's kernel facts are those of `who`: the relay, unless a test says otherwise."""

    def __init__(self, case, side, path):
        self.side, self.path, self.who = side, pathlib.Path(path), 'relay'
        self.accepted = self.served = 0
        self.cond = threading.Condition()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen(8)
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        case.addCleanup(self.stop)

    def loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self.cond:
                self.accepted += 1
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
                conn.settimeout(10)
                self.side.serve_one(conn, self.who, b.RELAY)
            finally:
                with self.cond:
                    self.served += 1
                    self.cond.notify_all()

    def settle(self):
        """Wait until every accepted connection was served, its deferred follow-up included."""
        with self.cond:
            if not self.cond.wait_for(lambda: self.served == self.accepted, 60):
                self.side.crashes.append('the relay socket did not finish')

    def stop(self):
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.thread.join(10)


class RelaySide:
    """The real relay: its control socket (the broker's confirm.request and Hermes's secret.send reach it through the
    real om_telegram_relay.control), a fake Telegram, and its broker client to RelaySocket. One clock for Telegram,
    the relay and the broker; `skew` moves the relay's alone."""

    def __init__(self, case, side):
        tmp = tempfile.TemporaryDirectory(prefix='cerl')
        case.addCleanup(tmp.cleanup)
        self.case, self.side, self.base, self.skew = case, side, pathlib.Path(tmp.name), 0.0
        self.state = self.base / 'state'
        self.state.mkdir()
        self.logs = []
        self.native_counts = {}
        self.handovers = []
        self.fake = FakeTelegram(TOKEN, clock=self.clock).start()
        case.addCleanup(self.fake.stop)
        self.socket = RelaySocket(case, side, self.base / 'pm-relay.sock')
        self.relay = r.Relay(bot_token=TOKEN, client_token=CLIENT, owner_id=OWNER, hermes_uid=HERMES_UID,
                             state_dir=self.state, upstream=self.fake.base, port=0,
                             control_path=self.base / 'control.sock', admission_path=self.base / 'admission.sock',
                             control_uids=(os.getuid(),), clock=self.clock, sleep=lambda seconds: None,
                             peer_lookup=lambda client, server: HERMES_UID, long_poll=0, short_wait=0,
                             log=self.logs.append, control_gid=lambda: os.getgid(), busy_mode='queue',
                             runtime_probe=lambda: {'state': 'ok', 'busy': False, 'pid': 111, 'start_time': 222,
                                 'started_at': self.clock() - 10, 'activity_age_s': 0},
                             confirm_probe=lambda messages: {'ok': True, 'store': {'state': 'ok', 'counts': {
                                 str(row['message_id']): self.native_counts.get(row['message_id'], 0)
                                 for row in messages}}},
                             spawn=lambda work: work(), broker_path=self.socket.path, broker_uids=(os.getuid(),))
        self.relay.start(poll=False)
        case.addCleanup(self.relay.stop)
        admission = self.relay._admission
        def admit(request, **kwargs):
            if request.get('op') == 'relay.work':
                if request.get('action') == 'lookup':
                    return {'ok': True, 'bound': False}  # no task-thread records in this Password Manager fixture
                if request.get('action') == 'prefix' and request.get('default_director') is True:
                    self.handovers.append(request)
                    return {'ok': True, 'handled': True, 'delivered': True, 'default_director': True,
                            'state': 'delivered', 'message': f'msg_{len(self.handovers)}',
                            'target': 'the Director'}
            return admission(request, **kwargs)
        case.enterContext(patch.object(self.relay, '_admission', side_effect=admit))
        case.enterContext(patch.object(pm, 'relay_control', RELAY_CONTROL))
        case.enterContext(patch.object(r, 'control', functools.partial(RELAY_CLIENT, path=self.relay.control_path)))

    def clock(self):
        return self.side.now[0] + self.skew

    # -- what CE sent, and the owner's answer --

    def records(self):
        return {k[len('broker:'):]: v for k, v in self.relay._auth.items() if k.startswith('broker:')}

    def record(self, proposal_id):
        return self.relay._auth['broker:' + proposal_id]

    def message(self, proposal_id):
        """The confirmation as it sits in the owner's chat (a copy)."""
        return copy.deepcopy(self.fake.messages[(OWNER, self.record(proposal_id)['prompt'])])

    def answer(self, text, prompt, **extra):
        """The owner's reply to `prompt` in the DM, as the relay polls it; every broker instance it reached has finished
        (its follow-up sync included) when this returns."""
        update = self.fake.reply(OWNER, text, prompt, **extra)
        self.relay.poll_once()
        self.socket.settle()
        return update

    def send_again(self, record):
        """The relay's own broker client sending a recorded decision again: the exact pm.confirm it builds."""
        outcome = self.relay._to_broker(record)
        self.socket.settle()
        return outcome

    def notices(self):
        return [c.fields['text'] for c in self.fake.called('sendMessage') if not r._confirm_shaped(c.fields['text'])]

    def offered(self, offset=0):
        """What Hermes's getUpdates gets from the relay's facade."""
        body = urllib.parse.urlencode({'offset': offset, 'timeout': 0}).encode()
        conn = http.client.HTTPConnection('127.0.0.1', self.relay.port, timeout=15)
        try:
            conn.putrequest('POST', '/bot' + CLIENT + '/getUpdates', skip_host=True, skip_accept_encoding=True)
            conn.putheader('Host', '127.0.0.1:' + str(self.relay.port))
            conn.putheader('Content-Type', 'application/x-www-form-urlencoded')
            conn.putheader('Content-Length', str(len(body)))
            conn.endheaders(body)
            doc = json.loads(conn.getresponse().read())
        finally:
            conn.close()
        self.case.assertTrue(doc['ok'], doc)
        return doc['result']

    def confirm(self, update):
        """A synthetic native user record, separate from the facade's acknowledgement."""
        mid = update['message']['message_id']
        self.native_counts[mid] = self.native_counts.get(mid, 0) + 1
        self.relay.tick_held()

    # -- the scan --

    def scan(self, *, shown=()):
        """No value in the relay's state files or log, or in any Telegram call or message but a confirmation and a
        reveal themselves (`shown`: the message ids of those still in the chat with their values)."""
        side = self.side
        for path in sorted(self.state.rglob('*')):
            if path.is_file():
                side.assert_clean(path.read_bytes(), "the relay's " + path.name)
        side.assert_clean('\n'.join(self.logs), "the relay's log")
        for call in self.fake.calls:
            text = call.fields.get('text') if isinstance(call.fields, dict) else None
            shows_values = call.method == 'sendMessage' and (
                r._confirm_shaped(text) or (isinstance(text, str) and text.endswith(r.SECRET_TAIL)))
            if call.method == 'getUpdates' or shows_values:
                continue
            side.assert_clean(json.dumps(call.fields, default=str, ensure_ascii=False), 'Telegram ' + call.method)
        for (_, mid), message in self.fake.messages.items():
            if mid not in shown:
                # A message under another carries Telegram's copy of it (reply_to_message), not CE's text.
                side.assert_clean(json.dumps({k: v for k, v in message.items() if k != 'reply_to_message'},
                                             ensure_ascii=False), 'message %d' % mid)


def code_values(message):
    """The values a confirmation shows: its code entities, as Telegram counts them."""
    return [r._utf16_slice(message['text'], e['offset'], e['length']) for e in message.get('entities') or ()
            if e.get('type') == 'code']


# ======================================================================================================
# 1. The relay and the broker: an agent's proposal, CE's Telegram message, the owner's reply (R4, OD14, PoD#5)
# ======================================================================================================

class RelayCase(unittest.TestCase):
    """An adopted prod account (synced, three entries: e1 the Default), and the real relay in front of the broker."""

    def setUp(self):
        self.side = BrokerSide(self)
        self.tg = RelaySide(self, self.side)
        self.adopted = self.side.adopt_example()
        self.e1 = self.side.account(EXAMPLE)['default']
        self.e2 = self.side.add_password(PW2)
        self.e3 = self.side.add_password(PW3)

    def propose(self, who, *argv):
        """An agent's Default change as the CLI submits it, without waiting: the proposal id."""
        code, out, err = self.side.cli(*argv, '--wait', '0', '--json', 'apply', who=who)
        self.assertEqual(code, 4, err)                     # 4: pending, the owner has not answered
        return json.loads(out)['proposal']['id']

    def scan(self, *, shown=()):
        self.side.scan(value_commands=('get', 'default', 'password'))
        self.tg.scan(shown=shown)


class TelegramConfirmation(RelayCase):
    def test_the_owners_yes_to_ces_message_applies_the_change_and_the_marked_account_syncs(self):
        side, tg = self.side, self.tg
        seen = {}

        def owner_reads_and_confirms():
            [proposal_id] = tg.records()
            seen.update(id=proposal_id, prompt=tg.message(proposal_id))
            seen['update'] = tg.answer('YES', seen['prompt'])
        side.ticks.append(owner_reads_and_confirms)
        code, out, err = side.cli('default', PROD, EXAMPLE_NAME, self.e2, 'apply', who='orca_agent')
        self.assertEqual((code, err), (0, ''))
        proposal_id, prompt, update = seen['id'], seen['prompt'], seen['update']
        # The agent's own chat: the account and both passwords, labelled (OD14).
        self.assertIn('Account: Example — https://example.test, user user1 (' + EXAMPLE + ')', out)
        self.assertIn('old (current Default): ' + json.dumps(PW1, ensure_ascii=False), out)
        self.assertIn('new (proposed Default): ' + PW2 + '\n', out)
        self.assertIn('Outcome: applied. The owner confirmed in Telegram at ', out)
        # CE's channel: the same account and the same two values, exact and copyable, CE's fixed first and last lines,
        # plain text with no buttons and no force_reply.
        lines = prompt['text'].split('\n')
        self.assertEqual((lines[0], lines[-1]), (r.CONFIRM_HEAD, r.CONFIRM_TAIL))
        self.assertEqual(lines[1:5], ['An Orca agent asks to make another saved password the Default.',
                                      'Account: Example', 'Site: https://example.test', 'Username: user1'])
        self.assertEqual(code_values(prompt), [PW1, PW2])
        self.assertNotIn('reply_markup', prompt)
        self.assertNotIn('has_protected_content', prompt)
        [sent] = [c for c in tg.fake.called('sendMessage') if r._confirm_shaped(c.fields.get('text'))]
        self.assertFalse({'parse_mode', 'protect_content', 'reply_markup'} & set(sent.fields))
        # The relay's record binds exactly what the broker proposed, and the broker kept Telegram's message id.
        proposal, record = side.proposal(proposal_id), tg.record(proposal_id)
        self.assertEqual(record['binding'], {'account': self.adopted['id'], 'old_entry': self.e1, 'new_entry': self.e2,
                                             'nonce': proposal['nonce']})
        self.assertEqual((record['alias'], proposal['telegram']), (PROD, {'message_id': prompt['message_id']}))
        # The broker recorded the relay's decision with Telegram's ids, changed the Default, and the marked account
        # followed after the relay had its answer.
        self.assertEqual((proposal['state'], proposal['decided']['channel'], proposal['decided']['decision']),
                         ('applied', 'telegram', 'confirm'))
        self.assertEqual(proposal['decided']['evidence'], {'update_id': update['update_id'],
                                                           'prompt_message_id': prompt['message_id'],
                                                           'reply_message_id': update['message']['message_id']})
        self.assertEqual(side.account(EXAMPLE)['default'], self.e2)
        self.assertEqual(side.remote(EXAMPLE), PW2)
        self.assertEqual((proposal['sync']['outcome'], side.account(EXAMPLE)['sync']['state']), ('updated', 'synced'))
        self.assertIn('Sync to Infisical: updated', out)
        # The message says what happened without either value, the reply is gone, and Hermes saw none of it.
        closed = tg.fake.messages[(OWNER, prompt['message_id'])]
        self.assertEqual(closed['text'], r.confirm_closed_text(record['labels'], 'applied', proposal_id, sync=True))
        self.assertNotIn('entities', closed)
        self.assertIn((OWNER, update['message']['message_id']), tg.fake.deleted)
        self.assertEqual((record['state'], record['outcome']), ('consumed', 'applied'))
        self.assertEqual(tg.notices(), [], 'an applied change needs no notice')
        self.assertEqual(tg.offered(), [])
        # The audit: the agent's proposal, the relay's confirmation on Telegram with its evidence, the follow-up sync.
        [proposed] = side.audit(op='pm.propose')
        self.assertEqual((proposed['principal'], proposed['entries'], proposed['proposal']),
                         ('orca_agent', [self.e1, self.e2], proposal_id))
        [confirmed] = side.audit(op='pm.confirm')
        self.assertEqual((confirmed['principal'], confirmed['channel'], confirmed['outcome'], confirmed['evidence']),
                         ('relay', 'telegram', 'ok', proposal['decided']['evidence']))
        self.assertEqual(confirmed['unit'], 'om-telegram-relay.service')
        followup = side.audit(op='pm.sync', proposal=proposal_id)
        self.assertEqual([(e['action'], e['outcome']) for e in followup], [('present', 'updated')])
        self.scan()

    def test_a_follow_up_sync_that_fails_leaves_the_confirmed_change_and_reports_the_failure(self):
        side, tg = self.side, self.tg
        proposal_id = self.propose('orca_agent', 'default', PROD, EXAMPLE_NAME, self.e3)
        side.server.fault(lambda m, r, q, body: m in ('POST', 'PATCH'), 'status:429')
        tg.answer('yes', tg.message(proposal_id))
        proposal = side.proposal(proposal_id)
        self.assertEqual((proposal['state'], proposal['sync']['outcome']), ('applied', 'rate_limited'))
        self.assertEqual((side.account(EXAMPLE)['default'], side.account(EXAMPLE)['sync']['state']), (self.e3, 'failed'))
        self.assertEqual(side.remote(EXAMPLE), PW1, 'Infisical still has the old Default')
        self.assertEqual(tg.record(proposal_id)['outcome'], 'applied', 'the owner was told what the broker answered')
        code, out, _ = side.cli('proposal', 'wait', PROD, proposal_id, who='orca_agent')
        self.assertIn('Outcome: applied.', out)
        self.assertIn('rate_limited', out)
        # The next sync of the marked account catches up.
        retried = side.json_ok('sync', 'now', PROD, 'example.test', '--json', 'apply', who='orca_agent')
        self.assertEqual(retried['results'][0]['outcome'], 'updated')
        self.assertEqual(side.remote(EXAMPLE), PW3)
        self.scan()

    def test_no_declines_and_nothing_changes(self):
        side, tg = self.side, self.tg
        code, out, _ = side.cli('password', 'add', PROD, EXAMPLE_NAME, '--stdin', '--default', '--wait', '0', '--json',
                                'apply', who='coding_worker', stdin=PW4.encode('utf-8'))
        self.assertEqual(code, 4)
        proposed = json.loads(out)
        proposal_id = proposed['proposal']['id']
        self.assertEqual((proposed['old']['value'], proposed['new']['value']), (PW1, PW4))
        prompt = tg.message(proposal_id)
        self.assertEqual(code_values(prompt), [PW1, PW4])
        self.assertIn('A coding worker asks to add a new password and make it the Default.', prompt['text'])
        update = tg.answer(' No ', prompt)
        proposal = side.proposal(proposal_id)
        self.assertEqual((proposal['state'], proposal['decided']['decision']), ('declined', 'decline'))
        self.assertEqual(side.account(EXAMPLE)['default'], self.e1)
        self.assertEqual(side.remote(EXAMPLE), PW1, 'Infisical keeps the Default it had')
        code, out, _ = side.cli('proposal', 'wait', PROD, proposal_id, who='coding_worker')
        self.assertEqual(code, 5)
        self.assertIn('Outcome: declined. The owner declined; nothing changed.', out)
        closed = tg.fake.messages[(OWNER, prompt['message_id'])]
        self.assertEqual(closed['text'], r.confirm_closed_text(tg.record(proposal_id)['labels'], 'declined',
                                                               proposal_id))
        self.assertIn((OWNER, update['message']['message_id']), tg.fake.deleted)
        self.assertEqual(tg.notices(), [])
        self.assertEqual([(e['principal'], e['action'], e['outcome']) for e in side.audit(op='pm.confirm')],
                         [('relay', 'decline', 'ok')])
        self.assertEqual(side.audit(op='pm.sync'), [], 'nothing to follow')
        self.scan()

    def test_an_expired_request_decides_nothing_by_either_clock(self):
        side, tg = self.side, self.tg
        # The relay's clock: the message closes at its expiry, and a late YES never reaches the broker.
        proposal_id = self.propose('admin_agent', 'default', PROD, EXAMPLE_NAME, self.e3)
        prompt = tg.message(proposal_id)
        side.advance(api.PROPOSAL_EXPIRY_S + 1)
        tg.relay.tick_auth()
        labels = tg.record(proposal_id)['labels']
        self.assertEqual(tg.fake.messages[(OWNER, prompt['message_id'])]['text'],
                         r.confirm_closed_text(labels, 'expired', proposal_id))
        asked = tg.socket.accepted
        late = tg.answer('yes', prompt)
        self.assertEqual(tg.socket.accepted, asked, 'the broker is never asked')
        self.assertEqual(tg.notices()[-1].split(' OS deleted')[0], r.NOT_USED['expired'])
        self.assertIn((OWNER, late['message']['message_id']), tg.fake.deleted)
        self.assertEqual(side.cli('proposal', 'wait', PROD, proposal_id, who='admin_agent')[0], 6)
        self.assertEqual(side.json_ok('proposal', 'show', PROD, proposal_id, '--json', code=6)['state'], 'expired')
        # The broker's clock: the relay still shows the request, the broker has expired it; the YES is refused there.
        proposal_id = self.propose('orca_agent', 'default', PROD, EXAMPLE_NAME, self.e2)
        prompt = tg.message(proposal_id)
        tg.skew = -10.0
        side.advance(api.PROPOSAL_EXPIRY_S + 1)
        tg.answer('yes', prompt)
        self.assertEqual(tg.record(proposal_id)['outcome'], 'expired')
        self.assertEqual(side.proposal(proposal_id)['state'], 'expired')
        self.assertEqual(tg.notices()[-1].split(' OS deleted')[0], r.CONFIRM_OUTCOMES['expired'])
        self.assertEqual(tg.fake.messages[(OWNER, prompt['message_id'])]['text'],
                         r.confirm_closed_text(tg.record(proposal_id)['labels'], 'expired', proposal_id))
        self.assertEqual(side.account(EXAMPLE)['default'], self.e1)
        self.assertEqual([(e['action'], e['outcome']) for e in side.audit(op='pm.confirm')],
                         [('confirm', 'proposal_expired')])
        self.scan()

    def test_a_stale_proposal_is_refused_when_the_default_or_its_entry_changed_meanwhile(self):
        side, tg = self.side, self.tg
        # The owner changed the Default directly while the agent's proposal waited.
        proposal_id = self.propose('orca_agent', 'default', PROD, EXAMPLE_NAME, self.e2)
        side.json_ok('default', PROD, EXAMPLE_NAME, self.e3, 'apply')
        tg.answer('yes', tg.message(proposal_id))
        self.assertEqual((side.proposal(proposal_id)['state'], tg.record(proposal_id)['outcome']), ('stale', 'stale'))
        self.assertEqual(side.account(EXAMPLE)['default'], self.e3, "the owner's change stands")
        self.assertEqual(tg.notices()[-1].split(' OS deleted')[0], r.CONFIRM_OUTCOMES['stale'])
        self.assertEqual(side.cli('proposal', 'wait', PROD, proposal_id, who='orca_agent')[0], 7)
        # The proposed entry was removed meanwhile (an agent may remove an entry that is not the Default).
        proposal_id = self.propose('coding_worker', 'default', PROD, EXAMPLE_NAME, self.e2)
        side.json_ok('password', 'remove', PROD, EXAMPLE_NAME, self.e2, 'apply', who='orca_agent')
        tg.answer('y', tg.message(proposal_id))
        self.assertEqual((side.proposal(proposal_id)['state'], tg.record(proposal_id)['outcome']), ('stale', 'stale'))
        self.assertEqual(side.account(EXAMPLE)['default'], self.e3)
        self.assertEqual(side.remote(EXAMPLE), PW3, 'only the owner\'s own change was synced')
        self.assertEqual([(e['principal'], e['outcome']) for e in side.audit(op='pm.confirm')],
                         [('relay', 'proposal_stale')] * 2)
        self.scan()

    def test_a_confirmation_is_used_once_however_it_comes_again(self):
        side, tg = self.side, self.tg
        proposal_id = self.propose('orca_agent', 'default', PROD, EXAMPLE_NAME, self.e2)
        prompt = tg.message(proposal_id)
        update = tg.answer('yes', prompt)
        self.assertEqual(side.proposal(proposal_id)['state'], 'applied')
        revision, writes = side.account(EXAMPLE)['revision'], len(side.server.calls)
        asked = tg.socket.accepted
        # Telegram delivers the same update again: already decided, never used twice.
        with tg.fake.cond:
            tg.fake.queue.append((tg.clock(), copy.deepcopy(update)))
        tg.relay.poll_once()
        # A second reply to the same message: the request had its answer.
        second = tg.answer('YES', prompt)
        self.assertEqual(tg.socket.accepted, asked, 'neither reached the broker')
        self.assertIn((OWNER, second['message']['message_id']), tg.fake.deleted)
        self.assertEqual(tg.notices()[-1].split(' OS deleted')[0], r.NOT_USED['late'])
        # The relay's own client sending the recorded decision again: the broker refuses it as used.
        self.assertEqual(tg.send_again(tg.record(proposal_id)), ('used', None))
        self.assertEqual((side.account(EXAMPLE)['revision'], len(side.server.calls)), (revision, writes))
        self.assertEqual([(e['action'], e['outcome']) for e in side.audit(op='pm.confirm')],
                         [('confirm', 'ok'), ('confirm', 'proposal_used')])
        self.assertEqual(tg.offered(), [])
        self.scan()

    def test_a_reply_decides_only_the_message_it_answers(self):
        side, tg = self.side, self.tg
        side.json_ok('account', 'add', PROD, OTHER, '--label', 'Other', '--username', 'user2', '--origin',
                     'https://other.example.test', '--with-password', '--stdin', 'apply', stdin=CSV1.encode('utf-8'))
        other_old = side.account(OTHER)['default']
        other_new = side.add_password(CSV2, OTHER_NAME)
        mine = self.propose('orca_agent', 'default', PROD, EXAMPLE_NAME, self.e2)
        theirs = self.propose('orca_agent', 'default', PROD, OTHER_NAME, other_new)
        mine_prompt, theirs_prompt = tg.message(mine), tg.message(theirs)
        self.assertEqual(code_values(theirs_prompt), [CSV1, CSV2])
        # A YES to the other account's message decides that one only.
        tg.answer('yes', theirs_prompt)
        self.assertEqual((side.proposal(theirs)['state'], side.proposal(mine)['state']), ('applied', 'pending'))
        self.assertEqual((side.account(OTHER)['default'], side.account(EXAMPLE)['default']), (other_new, self.e1))
        # Both messages go to the Director as text. Neither answers a Password Manager prompt.
        asked = tg.socket.accepted
        plain = tg.fake.message(OWNER, 'yes')
        notice = tg.relay.control_request({'v': 1, 'op': 'notice.send', 'text_html': 'Shall I go on?'})
        reply = tg.fake.reply(OWNER, 'yes', tg.fake.messages[(OWNER, notice['message_id'])])
        tg.relay.poll_once()
        handovers = [request['ingress']['message'] for request in tg.handovers]
        self.assertEqual(
            [(row['update_id'], row['message_id'], row['owner_words']) for row in handovers],
            [(plain['update_id'], plain['message']['message_id'], 'yes'),
             (reply['update_id'], reply['message']['message_id'], 'yes')],
        )
        self.assertIs(tg.handovers[1]['reply_bot'], True)
        self.assertIn('Shall I go on?', tg.handovers[1]['reply_quote'])
        self.assertEqual(tg.offered(), [])
        self.assertEqual(tg.relay._held, {})
        self.assertEqual((tg.socket.accepted, side.proposal(mine)['state']), (asked, 'pending'))
        # The broker binds a decision to CE's own message: a record naming the other message, or the other
        # proposal's nonce, is refused by the broker.
        for name, change in (('another message', {'prompt': theirs_prompt['message_id'], 'update_id': 1,
                                                  'reply': 2, 'decision': 'confirm'}),
                             ('another nonce', {'binding': dict(tg.record(mine)['binding'],
                                                                nonce=tg.record(theirs)['binding']['nonce']),
                                                'prompt': mine_prompt['message_id'], 'update_id': 1, 'reply': 2,
                                                'decision': 'confirm'})):
            with self.subTest(name):
                forged = dict(copy.deepcopy(tg.record(mine)), **change)
                self.assertEqual(tg.send_again(forged), ('refused', None))
        self.assertEqual(side.proposal(mine)['state'], 'pending')
        # The owner's YES to this account's own message decides it.
        tg.answer('YES', mine_prompt)
        self.assertEqual(len(tg.handovers), 2, 'the protected reply takes precedence over Director delivery')
        self.assertEqual((side.proposal(mine)['state'], side.account(EXAMPLE)['default']), ('applied', self.e2))
        self.assertEqual([e['id'] for e in side.account(OTHER)['history']], [other_old, other_new])
        self.assertEqual([e['outcome'] for e in side.audit(op='pm.confirm')],
                         ['ok', 'binding_mismatch', 'binding_mismatch', 'ok'])
        self.scan()

    def test_a_dev_fixture_proposal_is_bound_to_its_own_alias(self):
        side, tg = self.side, self.tg
        local = '/web/localhost-8080/user1/'
        side.json_ok('account', 'add', DEV, local, '--label', 'Local', '--username', 'user1', '--origin',
                     'http://localhost:8080', '--with-password', '--stdin', 'apply', stdin=CSV3.encode('utf-8'))
        first = side.account(local, 'dev')['default']
        second = side.json_ok('password', 'add', DEV, local, '--stdin', 'apply', stdin=CSV2.encode('utf-8'))['entry']
        proposal_id = self.propose('orca_agent', 'default', DEV, local, second)
        record = tg.record(proposal_id)
        self.assertEqual((record['alias'], code_values(tg.message(proposal_id))), (DEV, [CSV3, CSV2]))
        # The same decision under the other alias names no proposal there: the broker refuses it.
        forged = dict(copy.deepcopy(record), alias=PROD, update_id=1, reply=2, decision='confirm')
        self.assertEqual(tg.send_again(forged), ('refused', None))
        self.assertEqual(side.proposal(proposal_id)['state'], 'pending')
        tg.answer('yes', tg.message(proposal_id))
        self.assertEqual((side.proposal(proposal_id)['state'], side.account(local, 'dev')['default']),
                         ('applied', second))
        self.assertEqual([e['id'] for e in side.account(local, 'dev')['history']], [first, second])
        self.assertEqual(side.account(EXAMPLE)['default'], self.e1, 'prod is untouched')
        self.assertEqual([(e['partition'], e['outcome']) for e in side.audit(op='pm.confirm')],
                         [('prod', 'absent'), ('dev', 'ok')])
        self.assertEqual(side.server.calls, [], 'an unmarked fixture syncs nowhere')
        self.scan()


class RelaySocketPrincipals(RelayCase):
    def confirm_request(self, proposal_id, **change):
        record = self.tg.record(proposal_id)
        request = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal_id, 'decision': 'confirm',
                   'channel': 'telegram', 'binding': dict(record['binding']),
                   'evidence': {'update_id': 1, 'prompt_message_id': record['prompt'], 'reply_message_id': 2}}
        request.update(change)
        return json.dumps(request).encode('utf-8')

    def test_only_the_relay_records_a_telegram_confirmation_and_only_on_its_own_socket(self):
        side, tg = self.side, self.tg
        proposal_id = self.propose('orca_agent', 'default', PROD, EXAMPLE_NAME, self.e2)
        record = copy.deepcopy(tg.record(proposal_id))
        record.update(update_id=1, reply=2, decision='confirm')
        # Every other context on the relay socket, sending the exact confirmation the relay would: refused from the
        # kernel facts, before the request is read.
        for who in NOT_RELAY:
            with self.subTest(who=who):
                tg.socket.who = who
                self.assertEqual(tg.send_again(record), ('refused', None))
        tg.socket.who = 'relay'
        self.assertEqual(side.proposal(proposal_id)['state'], 'pending')
        # The relay on the main broker socket: refused from the kernel facts too, whatever it asks.
        for payload in (self.confirm_request(proposal_id), json.dumps({'operation': 'pm.tree', 'alias': PROD}).encode()):
            with self.subTest(main_socket=json.loads(payload)['operation']):
                self.assertEqual(s.broker_answer(side.converse(payload, 'relay', b.BROKER)), {'ok': False})
        # The relay on its socket asking anything but a Telegram confirmation: refused, and audited as its refusal.
        for payload in (json.dumps({'operation': 'pm.tree', 'alias': PROD}).encode(),
                        json.dumps({'operation': 'pm.get', 'alias': PROD, 'name': EXAMPLE_NAME + '_PASSWORD'}).encode(),
                        self.confirm_request(proposal_id, channel='ui')):
            with self.subTest(relay_socket=payload[:40]):
                self.assertEqual(s.broker_answer(side.converse(payload, 'relay', b.RELAY)),
                                 {'ok': False, 'code': 'refused'})
        # Behind the kernel facts, admission keeps each principal to its socket: a peer whose facts passed on one
        # socket, presented on the other, is refused too.
        for who, kind, socket_kind in (('relay', b.RELAY, b.BROKER), ('orca_agent', b.BROKER, b.RELAY)):
            with self.subTest(who=who, on=socket_kind):
                peer = types.SimpleNamespace(kind=socket_kind, initial=tpi.Connector(side.kernel, who, kind).initial,
                                             check=lambda: None)
                with self.assertRaises(s.Coded) as refused:
                    b.handle(json.loads(self.confirm_request(proposal_id)), peer, [])
                self.assertEqual(refused.exception.code, 'refused')
        self.assertEqual(side.proposal(proposal_id)['state'], 'pending')
        self.assertEqual(side.account(EXAMPLE)['default'], self.e1)
        # The relay, on its own socket, with the owner's reply: applied.
        tg.answer('yes', tg.message(proposal_id))
        self.assertEqual((side.proposal(proposal_id)['state'], side.account(EXAMPLE)['default']), ('applied', self.e2))
        refusals = [(e['principal'], e['op'], e['outcome']) for e in side.audit() if e['outcome'] == 'refused']
        self.assertEqual(refusals, [('relay', 'pm.tree', 'refused'), ('relay', 'pm.get', 'refused'),
                                    ('relay', 'pm.confirm', 'refused'), ('relay', 'pm.confirm', 'refused'),
                                    ('orca_agent', 'pm.confirm', 'refused')])
        self.scan()


# ======================================================================================================
# 2. Hermes's rows and the broker: every row through admission to the real broker as principal hermes (R8, R11)
# ======================================================================================================

class Steps(tacp.StepRunner):
    """test_admin_capabilities_pm's step runner (om_admin_exec.main in this process, as systemd-run runs a root step)
    with the step's kernel facts: the broker sees its connector as om-govr-<op>-<n>.service in om-gov.slice, uid 0,
    NoNewPrivileges 1."""

    def run(self, op_id, n, stdin_fd, *, piped=True):
        unit = adm.GOVR + op_id[3:] + '-' + str(n) + '.service'
        with patch.dict(tpi.CONTEXTS, hermes=('0::/om.slice/om-gov.slice/' + unit, 0, 1)):
            return super().run(op_id, n, stdin_fd, piped=piped)


class RowsCase(tacp.Case):
    """test_admin_capabilities_pm's harness (rows admitted by om_admin.Admin, root steps run by its step runner, the
    record scan) with the real broker in place of its FakeBroker, and the real relay for what reaches Telegram. The
    store: the adopted prod account (synced, a TOTP seed, a note) with a second entry."""

    def setUp(self):
        test_admin.AdminCase.setUp(self)        # not tacp.Case.setUp: no FakeBroker
        self.set_up()
        self.results_seen, self.refs = [], iter(range(1, 10_000))
        self.runner = self.admin.runner = Steps(self)
        self.side = BrokerSide(self)
        self.side.who = 'hermes'
        self.tg = RelaySide(self, self.side)
        self.adopted = self.side.adopt_example()
        self.e1 = self.side.account(EXAMPLE)['default']
        self.e2 = self.side.add_password(PW2)

    def ok(self, cid, args=None, ephemeral=None):
        """A row that succeeded: its admission reply and its stored result."""
        reply = self.row(cid, args, ephemeral)
        op = self.store.read(reply['op']['id'])
        result = reply.get('result') or self.admin.result(op['id'], 1)
        self.assertEqual(op['state'], 'succeeded', (cid, result))
        self.assertTrue(result['ok'], result)
        return reply, result

    def failed(self, cid, args=None, ephemeral=None):
        reply = self.row(cid, args, ephemeral)
        op = self.store.read(reply['op']['id'])
        result = reply.get('result') or self.admin.result(op['id'], 1)
        self.assertEqual(op['state'], 'failed', (cid, result))
        return reply, result

    def hermes_audit(self, op_id):
        """The broker's audit entries for one Hermes operation: its label, and its step's unit."""
        entries = self.side.audit(label=op_id)
        self.assertTrue(entries, 'the operation is in the audit')
        self.assertEqual({(e['principal'], e['unit']) for e in entries},
                         {('hermes', adm.GOVR + op_id[3:] + '-1.service')})
        return entries

    def clean(self, *also, shown=()):
        """The value scan: every admin record and what Hermes sees besides `ephemeral` (`also`), the broker side and
        the relay side."""
        records = self.records() + json.dumps(also, ensure_ascii=False)
        self.side.assert_clean(records, 'an admin record')
        for value in VALUES:
            for form in tacp.encodings(value):
                self.assertNotIn(form, records, 'a value reached an admin record')
        for op in self.store.list():
            self.assertNotIn('ephemeral', op.get('args') or {})
        self.side.scan()
        self.tg.scan(shown=shown)


def visible(reply):
    """An admission reply without its ephemeral output: what any record of it may hold."""
    return {k: v for k, v in reply.items() if k != 'ephemeral'}


class HermesReads(RowsCase):
    def test_tree_search_and_show_name_accounts_and_entries_without_values(self):
        tree, result = self.ok('secrets.pm.tree')
        [row] = result['data']['accounts']
        self.assertEqual((row['id'], row['path'], row['default'], [e['id'] for e in row['history']], row['has_note']),
                         (self.adopted['id'], EXAMPLE, self.e1, [self.e1, self.e2], True))
        self.assertEqual(result['native'], {'alias': PROD, 'accounts': 1, 'complete': True})
        self.assertEqual(result['data']['source']['store'], 'local')
        found, result = self.ok('secrets.pm.search', {'query': 'ADOPTED NOTE'})
        self.assertEqual(([a['id'] for a in result['data']['accounts']], result['data']['matched']),
                         ([self.adopted['id']], {self.adopted['id']: ['note']}))
        self.assertTrue(result['data']['accounts'][0]['has_note'])
        self.assertNotIn('ephemeral', found)
        shown, result = self.ok('secrets.pm.show', {'account': EXAMPLE.rstrip('/')})
        self.assertEqual((result['native']['id'], result['native']['entries'], result['native']['default']),
                         (self.adopted['id'], 2, self.e1))
        self.assertEqual([e['op'] for e in result['data']['recent']][:1], ['pm.write'], 'its recent audit')
        absent, result = self.failed('secrets.pm.show', {'account': '/web/none-here/user1/'})
        self.assertEqual(result['code'], 'absent')
        self.assertEqual(self.side.audit(op='pm.tree'), [], 'successful metadata reads are quiet (QUIET_OPS)')
        self.clean(tree, found, shown, absent)

    def test_a_value_comes_back_once_to_the_waiting_caller_and_its_read_is_audited(self):
        reply, result = self.ok('secrets.pm.value', {'account': EXAMPLE, 'field': 'PASSWORD'})
        self.assertEqual(reply['ephemeral'], {'value': PW1}, 'exact: edge spaces, quotes, ${}, RTL kept')
        self.assertEqual(result['native'], {'account_id': self.adopted['id'], 'field': 'PASSWORD', 'entry': self.e1,
                                            'default': True, 'alias': PROD, 'account': EXAMPLE})
        self.assertEqual(result['ephemeral'], 'returned once to the waiting caller; not kept')
        entry, result = self.ok('secrets.pm.value', {'account': self.adopted['id'], 'field': 'PASSWORD',
                                                     'entry': self.e2})
        self.assertEqual((entry['ephemeral'], result['native']['default']), ({'value': PW2}, False))
        seed, _ = self.ok('secrets.pm.value', {'account': EXAMPLE, 'field': 'TOTP_SEED'})
        self.assertEqual(seed['ephemeral'], {'value': SEED})
        reads = [(e['action'], e.get('entries')) for op in (reply, entry, seed)
                 for e in self.hermes_audit(op['op']['id'])]
        self.assertEqual(reads, [('PASSWORD', [self.e1]), ('PASSWORD', [self.e2]), ('TOTP_SEED', None)])
        self.clean(visible(reply), visible(entry), visible(seed))

    def test_audit_and_removed_items_are_the_brokers_own(self):
        self.side.json_ok('password', 'remove', PROD, EXAMPLE_NAME, self.e2, 'apply', who='owner')
        audit, result = self.ok('secrets.pm.audit', {'account': EXAMPLE, 'limit': 5})
        own = self.side.call({'operation': 'pm.audit', 'alias': PROD, 'account': self.adopted['id'], 'limit': 5},
                             who='owner')
        self.assertEqual(result['data']['entries'], own['entries'])
        self.assertEqual((result['data']['entries'][0]['action'], result['native']['entries']),
                         ('remove_entry', len(own['entries'])))
        removed, result = self.ok('secrets.pm.removed')
        [item] = result['data']['items']
        self.assertEqual((item['kind'], item['entry']['id'], item['account']['id'], item['removed_by']),
                         ('entry', self.e2, self.adopted['id'], {'principal': 'owner'}))
        self.clean(audit, removed)


class HermesWrites(RowsCase):
    def test_an_entry_from_an_ephemeral_input_joins_the_history_and_never_the_default(self):
        reply, result = self.ok('secrets.pm.entry.add', {'alias': PROD, 'account': EXAMPLE}, {'value': PW3})
        entry = result['native']['entry']
        self.assertEqual((result['native']['action'], result['native']['default']), ('add_entry', self.e1))
        self.assertIn('the Default is unchanged', result['verdict'])
        account = self.side.account(EXAMPLE)
        self.assertEqual((account['default'], account['history'][-1]['value'], account['history'][-1]['added_by']),
                         (self.e1, PW3, {'source': 'hermes', 'principal': 'hermes', 'label': reply['op']['id']}))
        self.assertEqual(self.side.remote(EXAMPLE), PW1, 'a history entry is never synced')
        # The same value again is refused definitely, without a value anywhere.
        again, result = self.failed('secrets.pm.entry.add', {'alias': PROD, 'account': EXAMPLE}, {'value': PW3})
        self.assertEqual(result['code'], 'duplicate_value')
        # A new account's first password is its Default (no Default change).
        self.ok('secrets.pm.account.add', {'alias': PROD, 'account': OTHER, 'label': 'Other', 'username': 'user2',
                                           'origins': ['https://other.example.test']})
        first, result = self.ok('secrets.pm.entry.add', {'alias': PROD, 'account': OTHER}, {'value': PW4})
        self.assertEqual(self.side.account(OTHER)['default'], result['native']['entry'])
        self.assertIn('as its Default (its first password)', result['verdict'])
        writes = [(e['action'], e['outcome']) for op in (reply, again, first) for e in self.hermes_audit(op['op']['id'])]
        self.assertEqual(writes, [('set', 'confirmation_required'), ('add_entry', 'ok'),
                                  ('set', 'confirmation_required'), ('add_entry', 'duplicate_value'), ('set', 'ok')])
        self.assertEqual(self.side.get_value(EXAMPLE, entry), PW3)
        self.clean(reply, again, first)

    def test_an_entry_is_removed_and_restored_and_an_account_moves_with_its_infisical_copy(self):
        removed, result = self.ok('secrets.pm.entry.remove', {'alias': PROD, 'account': EXAMPLE, 'entry': self.e2})
        self.assertEqual(result['native']['action'], 'remove_entry')
        self.assertEqual([e['id'] for e in self.side.account(EXAMPLE)['history']], [self.e1])
        _, listed = self.ok('secrets.pm.removed')
        [item] = listed['data']['items']
        restored, result = self.ok('secrets.pm.restore', {'alias': PROD, 'item': item['item']})
        self.assertEqual(result['native']['kind'], 'entry')
        account = self.side.account(EXAMPLE)
        self.assertEqual((account['default'], [e['id'] for e in account['history']]), (self.e1, [self.e1, self.e2]))
        self.assertEqual(self.side.get_value(EXAMPLE, self.e2), PW2, 'back exactly, as a history entry')
        # The synced account moves; its Infisical copy follows and the old place keeps only what sync does not manage.
        moved, result = self.ok('secrets.pm.account.move', {'alias': PROD, 'account': EXAMPLE,
                                                            'to': '/web/example-test/user1-new'})
        to = '/web/example-test/user1-new/'
        self.assertEqual((result['native']['to'], result['native']['sync']['outcome']), (to, 'updated'))
        self.assertIn('path', result['native']['sync']['changed']['fields'])
        self.assertEqual((self.side.remote(to), self.side.remote(EXAMPLE)), (PW1, None))
        self.assertEqual(self.side.server.stored(EXAMPLE.rstrip('/'), 'TOTP_SEED'), pm.encode(SEED))
        self.assertEqual(self.side.account(to)['id'], self.adopted['id'])
        actions = [(e['op'], e.get('action'), e['outcome']) for op in (removed, restored, moved)
                   for e in self.hermes_audit(op['op']['id'])]
        self.assertEqual(actions, [('pm.write', 'remove_entry', 'ok'), ('pm.write', 'restore', 'ok'),
                                   ('pm.sync', 'present', 'updated'), ('pm.write', 'move_account', 'ok')])
        self.clean(removed, restored, moved)

    def test_a_synced_account_is_unsynced_removed_and_restored_with_its_own_default(self):
        removed, result = self.ok('secrets.pm.account.remove', {'alias': PROD, 'account': EXAMPLE})
        self.assertEqual((result['native']['action'], result['native']['sync']['outcome']),
                         ('remove_account', 'removed'))
        self.assertEqual((self.side.remote(EXAMPLE), self.side.remote(EXAMPLE, 'ACCOUNT')), (None, None))
        self.assertEqual(self.side.server.stored(EXAMPLE.rstrip('/'), 'TOTP_SEED'), pm.encode(SEED),
                         'a key sync does not manage stays')
        self.assertEqual(self.side.json_ok('tree', PROD, '--json', who='owner')['accounts'], [])
        _, listed = self.ok('secrets.pm.removed')
        [item] = listed['data']['items']
        self.assertEqual((item['kind'], item['account']['path'], item['removed_by']),
                         ('account', EXAMPLE, {'principal': 'hermes', 'label': removed['op']['id']}))
        restored, result = self.ok('secrets.pm.restore', {'alias': PROD, 'item': item['item']})
        self.assertEqual(result['native']['kind'], 'account')
        account = self.side.account(EXAMPLE)
        self.assertEqual((account['id'], account['default'], [e['id'] for e in account['history']]),
                         (self.adopted['id'], self.e1, [self.e1, self.e2]))
        self.assertFalse(account['sync']['marked'], 'a restored account is synced again only when asked')
        self.assertEqual([(e['op'], e.get('action'), e['outcome']) for op in (removed, restored)
                          for e in self.hermes_audit(op['op']['id'])],
                         [('pm.sync', 'absent', 'removed'), ('pm.write', 'remove_account', 'ok'),
                          ('pm.write', 'restore', 'ok')], 'pm.removed, a metadata read, is quiet')
        self.clean(removed, restored)

    def test_a_note_from_an_ephemeral_input_is_stored_exactly_and_cleared(self):
        reply, result = self.ok('secrets.pm.note', {'alias': PROD, 'account': EXAMPLE}, {'note': NOTE2})
        self.assertEqual((result['native']['action'], result['native']['cleared']), ('note', False))
        self.assertEqual(self.side.call({'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'NOTE'},
                                        who='owner')['value'], NOTE2)
        read, _ = self.ok('secrets.pm.value', {'account': EXAMPLE, 'field': 'NOTE'})
        self.assertEqual(read['ephemeral'], {'value': NOTE2})
        cleared, result = self.ok('secrets.pm.note', {'alias': PROD, 'account': EXAMPLE, 'clear': True})
        self.assertEqual(self.side.account(EXAMPLE)['note'], '')
        self.assertEqual([e['action'] for e in self.hermes_audit(cleared['op']['id'])], ['present', 'note'])
        self.clean(reply, visible(read), cleared)

    def test_hermes_never_changes_the_default_directly(self):
        removal, result = self.failed('secrets.pm.field.remove', {'alias': PROD, 'account': EXAMPLE,
                                                                  'field': 'PASSWORD'})
        self.assertEqual(result['code'], 'confirmation_required')
        self.assertIn('Propose it with secrets.pm.default.propose kind remove_default', result['verdict'])
        entry, result = self.failed('secrets.pm.entry.remove', {'alias': PROD, 'account': EXAMPLE, 'entry': self.e1})
        self.assertEqual(result['code'], 'confirmation_required')
        self.assertIn('That entry is the Default', result['verdict'])
        account = self.side.account(EXAMPLE)
        self.assertEqual((account['default'], [e['id'] for e in account['history']]), (self.e1, [self.e1, self.e2]))
        self.assertEqual([e['outcome'] for op in (removal, entry) for e in self.hermes_audit(op['op']['id'])],
                         ['confirmation_required', 'confirmation_required'])
        self.clean(removal, entry)


class HermesMetadata(RowsCase):
    """The 4.4 rows keep their syntax against the real broker: account metadata, the TOTP seed, the dev fixtures."""

    def test_the_44_rows_add_edit_and_clear_metadata_and_the_seed(self):
        router = '/home/router/admin/'
        added, result = self.ok('secrets.pm.account.add', {
            'alias': PROD, 'account': router, 'label': 'Router', 'service': 'router', 'username': 'admin',
            'site': 'the router in the hall', 'origins': ['https://router.example.test', 'http://192.168.99.1'],
            'login_url': 'http://192.168.99.1/login', 'auth': 'password', 'totp_auto': True})
        self.assertEqual((result['native']['action'], result['native']['account']), ('add_account', router))
        account = self.side.account(router)
        self.assertEqual({k: account[k] for k in ('label', 'service', 'username', 'site', 'origins', 'login_url',
                                                  'auth', 'default')},
                         {'label': 'Router', 'service': 'router', 'username': 'admin', 'site': 'the router in the hall',
                          'origins': ['https://router.example.test', 'http://192.168.99.1'],
                          'login_url': 'http://192.168.99.1/login', 'auth': 'password', 'default': None})
        self.assertTrue(account['totp']['auto'])
        edited, result = self.ok('secrets.pm.account.edit', {'alias': PROD, 'account': router, 'username': 'admin2',
                                                             'clear': ['login_url', 'site']})
        account = self.side.account(router)
        self.assertEqual((account['username'], account['login_url'], account['site'], account['revision']),
                         ('admin2', None, '', result['native']['revision']))
        exists, result = self.failed('secrets.pm.account.add', {'alias': PROD, 'account': router, 'label': 'Again'})
        self.assertEqual(result['code'], 'exists')
        # Reads of the 4.4 fields, then the seed removed (a TOTP seed is no Default).
        username, _ = self.ok('secrets.pm.value', {'account': router, 'field': 'USERNAME'})
        self.assertEqual(username['ephemeral'], {'value': 'admin2'})
        record, _ = self.ok('secrets.pm.value', {'account': EXAMPLE, 'field': 'ACCOUNT'})
        self.assertEqual(json.loads(record['ephemeral']['value'])['id'], self.adopted['id'])
        seedless, result = self.ok('secrets.pm.field.remove', {'alias': PROD, 'account': EXAMPLE, 'field': 'TOTP_SEED'})
        self.assertIsNone(self.side.account(EXAMPLE)['totp']['seed'])
        self.assertEqual(self.side.account(EXAMPLE)['default'], self.e1)
        # The dev fixtures are their own partition.
        dev, result = self.ok('secrets.pm.account.add', {'alias': DEV, 'account': '/dev/localhost/user1/',
                                                         'label': 'Local', 'origins': ['http://localhost:8080']})
        _, tree = self.ok('secrets.pm.tree', {'alias': DEV})
        self.assertEqual([a['path'] for a in tree['data']['accounts']], ['/dev/localhost/user1/'])
        self.assertEqual(tree['data']['source']['partition'], 'dev')
        self.assertEqual([(e['op'], e.get('action'), e['outcome']) for op in (added, edited, exists, seedless, dev)
                          for e in self.hermes_audit(op['op']['id'])],
                         [('pm.write', 'add_account', 'ok'), ('pm.write', 'meta', 'ok'), ('pm.write', 'add_account', 'exists'),
                          ('pm.write', 'remove_field', 'ok'), ('pm.write', 'add_account', 'ok')])
        self.clean(added, edited, exists, visible(username), visible(record), seedless, dev)


class HermesDefault(RowsCase):
    """The owner's R11 conversation (PoD#12) on fixtures: the reveal, the proposal with the labelled plaintext, the
    owner's answer in CE's Telegram message, the status row and the sync it reports."""

    def test_ui_fallback_reports_the_passwords_page_and_a_rate_limit_is_a_definite_refusal(self):
        side = self.side
        before = side.account(EXAMPLE)
        for delivery in (OSError(111, 'synthetic relay down'), {'ok': False, 'error': 'too_long', 'sent': False}):
            with self.subTest(delivery=str(delivery)):
                failure = {'side_effect': delivery} if isinstance(delivery, Exception) else {'return_value': delivery}
                with patch.object(pm, 'relay_control', **failure):
                    reply, result = self.ok('secrets.pm.default.propose', {'alias': PROD, 'account': EXAMPLE,
                                                                          'kind': 'add_default'}, {'value': PW4})
                self.assertEqual(result['native']['channels'], ['ui'])
                self.assertIn('Open the Passwords page', result['verdict'])
                self.assertNotIn('Telegram', result['verdict'])
                self.assertEqual(reply['ephemeral']['new']['value'], PW4)
                self.assertEqual(side.account(EXAMPLE), before)
                self.assertEqual(side.proposal(result['native']['proposal'])['state'], 'pending')
                side.advance(api.PROPOSAL_EXPIRY_S)
                self.clean(visible(reply))
        with patch.object(pm, 'relay_control', return_value={'ok': False, 'error': 'rate_limited', 'sent': False}):
            reply, result = self.failed('secrets.pm.default.propose', {'alias': PROD, 'account': EXAMPLE,
                                                                      'kind': 'add_default'}, {'value': PW4})
        self.assertEqual(result['code'], 'rate_limited')
        self.assertNotIn('ephemeral', reply)
        self.assertEqual(side.account(EXAMPLE), before)
        self.assertFalse([p for p in side.body()['proposals'].values() if p['state'] == 'pending'])
        self.clean(reply)

    def test_reveal_then_propose_then_the_owner_confirms_in_telegram_and_the_status_row_reports_the_sync(self):
        side, tg = self.side, self.tg
        # "Which is my default password, and my second one?" CE sends each to the DM, exactly; Hermes never has it.
        sent = []
        for entry in (None, self.e2):
            args = {'alias': PROD, 'name': EXAMPLE_NAME + '_PASSWORD', **({'entry': entry} if entry else {})}
            reply, result = self.ok('secrets.reveal', args)
            message = tg.fake.messages[(OWNER, result['native']['message_id'])]
            self.assertEqual(code_values(message), [PW2 if entry else PW1])
            self.assertTrue(message['text'].endswith(r.SECRET_TAIL))
            self.assertEqual((result['native']['exact'], result['native']['entry'], result['native']['default']),
                             (True, entry or self.e1, entry is None))
            self.assertNotIn('ephemeral', reply)
            sent.append(message['message_id'])
        # "Make the second one my Default": proposed; the old and new values come back once, labelled.
        proposed, result = self.ok('secrets.pm.default.propose', {'alias': PROD, 'account': EXAMPLE, 'kind': 'switch',
                                                                  'entry': self.e2})
        self.assertEqual(proposed['ephemeral'], {'old': {'label': 'old (current Default)', 'value': PW1},
                                                 'new': {'label': 'new (proposed Default)', 'value': PW2}})
        proposal_id = result['native']['proposal']
        self.assertEqual((result['native']['state'], result['native']['old_entry'], result['native']['new_entry']),
                         ('pending', self.e1, self.e2))
        self.assertEqual(result['native']['channels'], ['telegram', 'ui'])
        self.assertIn('Telegram and the private UI', result['verdict'])
        self.assertEqual(side.account(EXAMPLE)['default'], self.e1, 'nothing changes before the owner confirms')
        prompt = tg.message(proposal_id)
        self.assertEqual(code_values(prompt), [PW1, PW2], "CE's channel shows the same values")
        self.assertIn('Hermes asks to make another saved password the Default.', prompt['text'])
        # The owner answers in CE's message while the status row waits.
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            if side.proposal(proposal_id)['state'] == 'pending':
                tg.answer('Yes', prompt)
        with patch('time.sleep', side_effect=sleep), patch('time.monotonic', side_effect=lambda: clock[0]):
            status, result = self.ok('secrets.pm.proposal', {'proposal': proposal_id, 'wait_seconds': 30})
        self.assertEqual((result['native']['state'], result['native']['decided']['channel']), ('applied', 'telegram'))
        self.assertEqual(result['native']['sync']['outcome'], 'updated', 'exactly one of unchanged, added, updated')
        self.assertEqual(side.account(EXAMPLE)['default'], self.e2)
        self.assertEqual(side.remote(EXAMPLE), PW2)
        # The Default the reveal and the value row use is the new one now.
        value, _ = self.ok('secrets.pm.value', {'account': EXAMPLE, 'field': 'PASSWORD'})
        self.assertEqual(value['ephemeral'], {'value': PW2})
        # The audit names Hermes's operations and the owner's channel.
        [propose] = self.hermes_audit(proposed['op']['id'])
        self.assertEqual((propose['op'], propose['proposal'], propose['entries']),
                         ('pm.propose', proposal_id, [self.e1, self.e2]))
        [confirm] = side.audit(op='pm.confirm')
        self.assertEqual((confirm['principal'], confirm['channel'], confirm['proposal']),
                         ('relay', 'telegram', proposal_id))
        self.assertEqual(tg.offered(), [])
        self.clean(visible(proposed), status, visible(value), shown=sent)

    def test_removing_the_default_is_proposed_confirmed_in_telegram_and_undone_by_a_restore(self):
        side, tg = self.side, self.tg
        proposed, result = self.ok('secrets.pm.default.propose', {'alias': PROD, 'account': EXAMPLE,
                                                                  'kind': 'remove_default', 'successor': self.e2})
        self.assertEqual(proposed['ephemeral'], {'old': {'label': 'old (current Default)', 'value': PW1},
                                                 'new': {'label': 'new (proposed Default)', 'value': PW2}})
        proposal_id = result['native']['proposal']
        prompt = tg.message(proposal_id)
        self.assertIn('Hermes asks to remove the Default password.', prompt['text'])
        tg.answer('yes', prompt)
        account = side.account(EXAMPLE)
        self.assertEqual((account['default'], [e['id'] for e in account['history']]), (self.e2, [self.e2]))
        self.assertEqual(side.remote(EXAMPLE), PW2, 'the marked account followed')
        _, removed = self.ok('secrets.pm.removed')
        [item] = removed['data']['items']
        self.assertEqual((item['kind'], item['entry']['id'], item['removed_by']),
                         ('entry', self.e1, {'principal': 'hermes', 'label': proposed['op']['id']}),
                         'removed by its proposer, on the owner\'s confirmation')
        restored, _ = self.ok('secrets.pm.restore', {'alias': PROD, 'item': item['item']})
        account = side.account(EXAMPLE)
        self.assertEqual((account['default'], [e['id'] for e in account['history']]), (self.e2, [self.e2, self.e1]),
                         'back as a history entry, never the Default')
        self.assertEqual(side.get_value(EXAMPLE, self.e1), PW1)
        self.clean(visible(proposed), restored)

    def test_a_declined_proposal_reports_its_outcome_and_a_second_proposal_waits_for_the_first(self):
        side, tg = self.side, self.tg
        proposed, result = self.ok('secrets.pm.default.propose', {'alias': PROD, 'account': EXAMPLE,
                                                                  'kind': 'add_default'}, {'value': PW4})
        proposal_id = result['native']['proposal']
        self.assertEqual(proposed['ephemeral']['new'], {'label': 'new (proposed Default)', 'value': PW4})
        self.assertEqual(code_values(tg.message(proposal_id)), [PW1, PW4])
        again, result = self.failed('secrets.pm.default.propose', {'alias': PROD, 'account': EXAMPLE,
                                                                   'kind': 'switch', 'entry': self.e2})
        self.assertEqual(result['code'], 'proposal_pending')
        self.assertNotIn('ephemeral', again)
        tg.answer('no', tg.message(proposal_id))
        status, result = self.ok('secrets.pm.proposal', {'proposal': proposal_id})
        self.assertEqual((result['native']['state'], result['native']['decided']['decision']), ('declined', 'decline'))
        self.assertEqual(side.account(EXAMPLE)['default'], self.e1)
        self.clean(visible(proposed), again, status)


class HermesSync(RowsCase):
    SITES = tpi.Sync.SITES

    def setUp(self):
        super().setUp()
        for n, (path, label, origin) in enumerate(self.SITES):
            self.side.json_ok('account', 'add', PROD, path, '--label', label, '--origin', origin, '--username',
                              path.split('/')[3], '--with-password', '--stdin', 'apply', who='owner',
                              stdin=('P@ss-%d sntl-pw1 %s' % (n, label)).encode('utf-8'))
        self.ids = {path: self.side.account(path)['id'] for path, _, _ in self.SITES}

    def test_on_now_and_off_for_one_site(self):
        github = '/web/github-com/dev1/'
        on, result = self.ok('secrets.pm.sync', {'alias': PROD, 'action': 'on', 'names': ['github']})
        self.assertEqual([(r['path'], r['outcome']) for r in result['data']['results']], [(github, 'added')])
        self.assertEqual(self.side.remote(github), self.side.get_value(github))
        now, result = self.ok('secrets.pm.sync', {'alias': PROD, 'action': 'now', 'names': ['github']})
        self.assertEqual(result['data']['counts'], {'unchanged': 1})
        off, result = self.ok('secrets.pm.sync', {'alias': PROD, 'action': 'off', 'names': ['github']})
        self.assertEqual([(r['outcome'], r['marked']) for r in result['data']['results']], [('removed', False)])
        self.assertIsNone(self.side.remote(github))
        unmarked, result = self.ok('secrets.pm.sync', {'alias': PROD, 'action': 'now', 'names': ['github']})
        self.assertEqual([r['outcome'] for r in result['data']['results']], ['refused'], 'an unmarked account')
        self.assertEqual([(e['op'], e.get('action'), e['outcome']) for e in self.hermes_audit(on['op']['id'])],
                         [('pm.resolve', None, 'ok'), ('pm.sync', 'present', 'added'), ('pm.sync', 'on', 'ok')])
        self.clean(on, now, off, unmarked)

    def test_a_bulk_request_gives_one_result_per_account_and_names_ambiguity_and_absence(self):
        names = ['github', 'vercel', 'neon', 'unifi', 'google', 'example', 'nosuchsite']
        self.side.server.fault(lambda m, r, q, body: 'neon-tech' in json.dumps([q, body]), 'status:429')
        reply, result = self.ok('secrets.pm.sync', {'alias': PROD, 'action': 'on', 'names': names})
        data = result['data']
        self.assertEqual({row['name']: row['status'] for row in data['resolution']},
                         {'github': 'ok', 'vercel': 'ok', 'neon': 'ok', 'unifi': 'ok', 'google': 'ok',
                          'example': 'ambiguous', 'nosuchsite': 'not_found'})
        self.assertEqual(len(next(row for row in data['resolution'] if row['name'] == 'example')['accounts']), 2)
        self.assertEqual({row['path']: row['outcome'] for row in data['results']},
                         {'/web/github-com/dev1/': 'added', '/web/vercel-com/dev1/': 'added',
                          '/web/neon-tech/dev1/': 'rate_limited', '/web/unifi/admin/': 'added',
                          '/web/google-com/dev1/': 'added'})
        self.assertEqual(data['counts'], {'added': 4, 'rate_limited': 1})
        for words in ('5 accounts', 'ambiguous: example', 'not found: nosuchsite'):
            self.assertIn(words, result['verdict'])
        for path in ('/web/github-com/dev1/', '/web/unifi/admin/', '/web/google-com/dev1/'):
            self.assertEqual(self.side.remote(path), self.side.get_value(path))
        self.assertIsNone(self.side.remote('/web/neon-tech/dev1/'))
        self.assertEqual(self.side.account('/web/neon-tech/dev1/')['sync']['state'], 'failed', 'marked, to try again')
        retry, result = self.ok('secrets.pm.sync', {'alias': PROD, 'action': 'now', 'names': ['neon']})
        self.assertEqual(result['data']['counts'], {'added': 1})
        self.clean(reply, retry)


class HermesImport(RowsCase):
    def owner_reads(self, data):
        """The owner's file as om_delivery reads it in the owner's confinement: the real read_as_owner, with the bytes
        the owner's read prints."""
        real = fam.read_as_owner

        class Read:
            returncode, stdout, stderr = 0, data, b''
        return patch.object(fam, 'read_as_owner',
                            side_effect=lambda path, **kw: real(path, run=lambda argv, **k: Read, **kw))

    def test_a_file_the_owner_names_is_previewed_then_applied_exactly(self):
        data = tpi.edge_csv([('Example', 'https://example.test/login', 'user1', CSV1, ''),
                             ('Multi', 'https://multi.example.test', 'user3', CSV2, CSV_NOTE),
                             ('Multi', 'https://multi.example.test/other', 'user3', CSV3, ''),
                             ('Router', 'http://192.168.99.1', 'admin', PW4, '')])
        data += b'Bad,"https://bad.example.test,user6,x\r\n'
        digest = hashlib.sha256(data).hexdigest()
        args = {'alias': PROD, 'path': '~/archive/Microsoft Edge Passwords.csv'}
        generation = self.side.store().load()['generation']
        with self.owner_reads(data):
            preview, result = self.ok('secrets.pm.import', dict(args, mode='preview'))
        self.assertEqual(preview['ephemeral'], {'csv_sha256': digest})
        counts = result['native']['counts']
        self.assertEqual({k: counts[k] for k in ('records', 'rows_valid', 'rows_refused', 'accounts_new',
                                                  'accounts_updated', 'entries_new', 'provisional_defaults')},
                         {'records': 5, 'rows_valid': 4, 'rows_refused': 1, 'accounts_new': 2, 'accounts_updated': 1,
                          'entries_new': 4, 'provisional_defaults': 1})
        self.assertEqual(result['data']['refused'], [{'row': 6, 'reason': 'bad_quoting'}])
        self.assertEqual(self.side.store().load()['generation'], generation, 'a preview writes nothing')
        with self.owner_reads(data):
            applied, result = self.ok('secrets.pm.import', dict(args, mode='apply'),
                                      {'preview_sha256': preview['ephemeral']['csv_sha256']})
        self.assertEqual((result['native']['counts']['entries_new'], self.side.store().load()['generation']),
                         (4, generation + 1))
        multi = self.side.account('/web/multi-example-test/user3/')
        self.assertEqual(([e['value'] for e in multi['history']], multi['default_confirmed'], multi['note']),
                         ([CSV2, CSV3], False, CSV_NOTE))
        self.assertEqual(multi['history'][0]['added_by'], {'source': 'import', 'principal': 'hermes'})
        self.assertEqual(self.side.get_value('/web/192-168-99-1/admin/'), PW4)
        example = self.side.account(EXAMPLE)
        self.assertEqual((example['default'], example['history'][-1]['value']), (self.e1, CSV1),
                         'an existing account gains an entry, never a new Default')
        self.assertEqual([(e['action'], e['counts']['entries_new']) for op in (preview, applied)
                          for e in self.hermes_audit(op['op']['id'])], [('preview', 4), ('apply', 4)])
        records = self.records()
        self.assertNotIn(digest, records, 'nothing derived from the file is recorded')
        self.clean(visible(preview), applied)

    def test_a_file_that_changed_since_its_preview_imports_nothing(self):
        data = tpi.edge_csv([('Multi', 'https://multi.example.test', 'user3', CSV2, '')])
        with self.owner_reads(data):
            preview, _ = self.ok('secrets.pm.import', {'alias': PROD, 'path': '~/archive/e.csv', 'mode': 'preview'})
        generation = self.side.store().load()['generation']
        with self.owner_reads(data + b'More,https://more.example.test,u,' + CSV3.encode() + b',\r\n'):
            changed, result = self.failed('secrets.pm.import', {'alias': PROD, 'path': '~/archive/e.csv',
                                                                 'mode': 'apply'},
                                          {'preview_sha256': preview['ephemeral']['csv_sha256']})
        self.assertEqual(result['code'], 'conflict')
        self.assertIn('changed since its preview', result['verdict'])
        self.assertEqual(self.side.store().load()['generation'], generation)
        self.assertEqual(self.side.audit(op='pm.import', action='apply'), [], 'refused before anything was sent')
        self.clean(visible(preview), changed)


if __name__ == '__main__':
    unittest.main()
