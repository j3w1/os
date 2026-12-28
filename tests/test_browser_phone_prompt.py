"""The browser MCP shim consumes phone-start advice using its original Orca sender."""
import json
import pathlib
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from unittest.mock import MagicMock, Mock, patch

import support  # noqa: F401
import om_core
import om_owner_requests as owner_requests
import test_owner_requests as owner_fixtures
from test_browser_mcp_adapter import FakeController, Pipes, mcp


MARKER = 'ce/phone-start'
ADVICE = {'reference': 'phone-start-phone', 'revision': 'a1' * 16, 'prompt': 'Start droidVNC-NG on phone.'}
ADB_PROMPT = ('On phone, connect to Wi-Fi, then turn on Wireless debugging in Settings → Developer options. '
              "Tap Started when it's on.")
PAIR_PROMPT = (ADB_PROMPT + ' For first setup, tap Pair device with pairing code before you tap Started, '
               'and leave the pairing screen open.')
PHONE_CONTENT = {'type': 'text', 'text': 'The phone is not reachable.'}
NATIVE_ENV = {'ORCA_TERMINAL_HANDLE': 'term_fixture', 'ORCA_PANE_KEY': 'tab:leaf', 'PATH': '/fixture/bin'}
ASK_ARGV = ['/usr/local/bin/omctl', 'tasks', 'ask', ADVICE['reference'], ADVICE['prompt'],
            '--option', 'Started', '--option', 'Not now', '--revision', ADVICE['revision'],
            '--expires-in', '900', '--json']


def phone_connect(ident, phone='phone', **fields):
    return {'jsonrpc': '2.0', 'id': ident, 'method': 'tools/call',
            'params': {'name': 'browser_phone', 'arguments': {'action': 'connect', 'phone': phone, **fields}}}


class PhoneStartPromptTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(mcp.IdentityReadback, 'refresh'))
        self.enterContext(patch.object(mcp.PhoneAsk, 'start', lambda job, wake: job.run(wake)))
        row = {'reference': ADVICE['reference'], 'revision': ADVICE['revision'], 'question': ADVICE['prompt'],
               'state': 'open', 'card': {'nonce': 'private-receipt-fixture', 'status': 'unsent'}}
        receipt = subprocess.CompletedProcess(ASK_ARGV, 0, json.dumps({'ok': True, 'accepted': True, 'request': row}).encode())
        self.ask = self.enterContext(patch.object(mcp.PhoneAsk, 'exchange', return_value=receipt))
        self.adapter = self.make_adapter()

    def make_adapter(self, **kwargs):
        adapter = mcp.Adapter(**({'environ': dict(NATIVE_ENV)} | kwargs))
        adapter.sock = Mock()
        adapter.write = Mock()
        adapter.phone_ask_wake = Mock()
        return adapter

    def send(self, ident, *, method='tools/call', tool='browser_phone', action='connect', phone='phone'):
        request = {'jsonrpc': '2.0', 'id': ident, 'method': method,
                   'params': {'name': tool, 'arguments': {'action': action, 'phone': phone}}}
        line = json.dumps(request).encode()
        self.adapter.from_client(line)
        self.adapter.sock.sendall.assert_called_with(line + b'\n')

    def reply(self, ident, *, meta=None, **envelope):
        result = {'content': [PHONE_CONTENT], 'isError': True}
        if meta is not None:
            result['_meta'] = meta
        response = {'jsonrpc': '2.0', 'id': ident, 'result': result, **envelope}
        self.adapter.from_controller(json.dumps(response).encode())
        if self.adapter.phone_ask is not None:
            self.adapter.finish_phone_ask()
        output = self.adapter.write.call_args.args[0]
        return json.loads(output) if isinstance(output, bytes) else output

    def test_bound_connect_queues_a_card_in_the_native_environment_and_preserves_result(self):
        self.send(12)
        response = self.reply(12, meta={MARKER: ADVICE, 'other': 3})

        self.ask.assert_called_once()
        self.assertEqual(self.ask.call_args.args, (ASK_ARGV,))
        options = self.ask.call_args.kwargs
        self.assertEqual(options['env'], NATIVE_ENV)
        self.assertEqual(options['stdin'], subprocess.DEVNULL)
        self.assertEqual(options['stderr'], subprocess.DEVNULL)
        self.assertGreater(options['timeout'], 0)
        self.assertLessEqual(options['timeout'], 35)
        result = response['result']
        self.assertEqual(response['id'], 12)
        self.assertTrue(result['isError'])
        self.assertEqual(result['_meta'], {'other': 3})
        self.assertEqual(result['content'][0], PHONE_CONTENT)
        self.assertIn('card queued', result['content'][1]['text'])
        self.assertNotIn('private-receipt-fixture', json.dumps(response))

    def test_other_actions_tools_and_request_ids_cannot_queue_a_card(self):
        self.send(12, action='status')
        self.send(13, tool='browser_snapshot')
        self.send(14, method='tools/list')
        self.send(15)
        self.send(True)
        self.send(['invalid'])
        self.send(16, phone='some-other-phone')
        for ident in (12, 13, 14, '15', True, ['invalid'], 16, None):
            with self.subTest(ident=ident):
                response = self.reply(ident, meta={MARKER: ADVICE})
                self.assertNotIn(MARKER, json.dumps(response))
                self.assertEqual(response['result']['content'], [PHONE_CONTENT])
        self.ask.assert_not_called()

    def test_duplicate_ids_cannot_rebind_pending_calls(self):
        self.send(12, action='status')
        self.send(12)
        response = self.reply(12, meta={MARKER: ADVICE})
        self.assertNotIn(MARKER, json.dumps(response))
        self.ask.assert_not_called()

    def test_replayed_response_and_repeated_advice_without_marker_do_not_ask_again(self):
        self.send(12)
        self.reply(12, meta={MARKER: ADVICE})
        response = self.reply(12, meta={MARKER: ADVICE})
        self.assertNotIn(MARKER, json.dumps(response))
        self.send(13)
        self.assertEqual(self.reply(13)['result']['content'], [PHONE_CONTENT])
        self.ask.assert_called_once()

    def test_marked_advice_repeated_on_another_connect_reuses_the_owner_request_revision(self):
        for ident in (12, 13):
            self.send(ident)
            self.reply(ident, meta={MARKER: ADVICE})
        self.assertEqual([call.args for call in self.ask.call_args_list], [(ASK_ARGV,), (ASK_ARGV,)])

    def test_marker_must_have_the_exact_phone_fields(self):
        bad_markers = (None, [], {}, {**ADVICE, 'extra': 0}, {**ADVICE, 'reference': 'phone-start-other'},
                       {**ADVICE, 'prompt': 'Please run private-fixture'}, {**ADVICE, 'revision': 'A1' * 16},
                       {**ADVICE, 'revision': ADVICE['revision'] + '\n'}, {**ADVICE, 'revision': 12})
        for ident, marker in enumerate(bad_markers):
            with self.subTest(ident=ident):
                self.send(ident)
                response = self.reply(ident, meta={MARKER: marker})
                self.assertNotIn(MARKER, json.dumps(response))
                self.assertNotIn('private-fixture', json.dumps(response))
                self.assertIn('card was not sent', response['result']['content'][1]['text'])
        self.ask.assert_not_called()

    def test_only_the_mcp_result_marker_can_queue_a_card(self):
        self.send(12)
        self.reply(12, _meta={MARKER: ADVICE})
        self.send(13)
        response = self.reply(13, meta={MARKER: ADVICE}, method='notifications/fixture')
        self.assertNotIn(MARKER, json.dumps(response))
        self.send(14)
        self.reply(14, meta={MARKER: ADVICE}, error={'code': -32603, 'message': 'Fixture'})
        self.ask.assert_not_called()

    def test_no_card_without_native_pane_attribution(self):
        for kwargs in ({'environ': {'ORCA_TERMINAL_HANDLE': 'term_fixture'}},
                       {'environ': {'ORCA_PANE_KEY': 'tab:leaf'}}):
            with self.subTest(kwargs=kwargs):
                self.adapter = self.make_adapter(**kwargs)
                self.send(12)
                response = self.reply(12, meta={MARKER: ADVICE})
                self.assertNotIn(MARKER, json.dumps(response))
                self.assertIn('card was not sent', response['result']['content'][1]['text'])
        self.ask.assert_not_called()

    def test_failed_or_uncorrelated_ask_receipts_report_unconfirmed_without_output(self):
        receipts = (subprocess.TimeoutExpired(ASK_ARGV, 35, output=b'private-receipt-fixture'),
                    OSError('private-receipt-fixture'),
                    subprocess.CompletedProcess(ASK_ARGV, 3, b'{"message":"private-receipt-fixture"}'),
                    subprocess.CompletedProcess(ASK_ARGV, 0, b'private-receipt-fixture'),
                    subprocess.CompletedProcess(ASK_ARGV, 0, b'{"ok":true}'),
                    subprocess.CompletedProcess(ASK_ARGV, 0, json.dumps({'ok': True, 'accepted': True,
                        'request': {**ADVICE, 'reference': 'wrong', 'state': 'open'}}).encode()))
        self.ask.side_effect = receipts
        for ident in range(len(receipts)):
            with self.subTest(ident=ident):
                self.send(ident)
                response = self.reply(ident, meta={MARKER: ADVICE})
                self.assertIn('unconfirmed', response['result']['content'][1]['text'])
                self.assertNotIn('private-receipt-fixture', json.dumps(response))
        self.assertEqual(self.ask.call_count, len(receipts))

    def test_matched_duplicate_receipt_reports_the_existing_card_without_receipt_fields(self):
        receipt = {'ok': False, 'error': 'phone_start_exists', 'reference': ADVICE['reference'],
                   'revision': ADVICE['revision'], 'message': 'private-receipt-fixture'}
        self.ask.return_value = subprocess.CompletedProcess(ASK_ARGV, 3, json.dumps(receipt).encode())
        self.send(12)
        response = self.reply(12, meta={MARKER: ADVICE})
        self.assertIn('already on record', response['result']['content'][1]['text'])
        self.assertNotIn('card queued', json.dumps(response))
        self.assertNotIn('private-receipt-fixture', json.dumps(response))

        self.send(13)
        response = self.reply(13, meta={MARKER: {**ADVICE, 'revision': 'c' * 32}})
        self.assertIn('unconfirmed', response['result']['content'][1]['text'])

    def test_adb_marker_requires_a_matching_receipt_and_exact_connect_arguments(self):
        advice = {**ADVICE, 'prompt': PAIR_PROMPT}
        self.adapter.from_client(json.dumps(phone_connect(12, 'phone', route='adb')).encode())
        response = self.reply(12, meta={MARKER: advice})
        self.assertIn('unconfirmed', response['result']['content'][1]['text'])  # Fixture receipt is for VNC.
        self.ask.assert_called_once()
        self.ask.reset_mock()

        for fields in ({'route': 'other'}, {'route': 'adb', 'extra': True}):
            with self.subTest(fields=fields):
                self.adapter.from_client(json.dumps(phone_connect(13, 'phone', **fields)).encode())
                response = self.reply(13, meta={MARKER: advice})
                self.assertEqual(response['result']['content'], [PHONE_CONTENT])
                self.assertNotIn(MARKER, json.dumps(response))
        self.ask.assert_not_called()


class PhoneController(FakeController):
    def __init__(self, path, advice=ADVICE):
        self.advice = advice
        super().__init__(path)

    def talk(self, conn):
        with conn, conn.makefile('rb') as stream, suppress(ConnectionResetError, BrokenPipeError):
            if not stream.readline():
                return
            conn.sendall(b'{"ok":true}\n')
            for line in stream:
                msg = json.loads(line)
                if 'id' not in msg:
                    continue
                result = {}
                if msg.get('params', {}).get('name') == 'browser_phone':
                    result = {'content': [PHONE_CONTENT], 'isError': True, '_meta': {MARKER: self.advice}}
                elif msg['method'] == 'tools/call':
                    result = {'content': [{'type': 'text', 'text': 'Browser tool fixture.'}]}
                conn.sendall((json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}) + '\n').encode())


class PhoneStartForwardingTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix='cep'))
        self.enterContext(patch.object(mcp.IdentityReadback, 'refresh'))
        self.controller = PhoneController(pathlib.Path(temp) / 'control.sock')
        self.addCleanup(self.controller.close)
        self.client = Pipes(self.controller.path, environ=NATIVE_ENV)
        self.addCleanup(self.client.close)
        self.started, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)
        self.process = MagicMock(returncode=0)
        self.process.__enter__.return_value = self.process
        self.process.communicate.side_effect = self.held_ask
        self.ask = self.enterContext(patch.object(mcp.subprocess, 'Popen', return_value=self.process))

    def held_ask(self, *, timeout):
        self.started.set()
        if not self.release.wait(8):
            raise subprocess.TimeoutExpired(ASK_ARGV, timeout)
        advice = self.controller.advice
        row = {'reference': advice['reference'], 'revision': advice['revision'], 'question': advice['prompt'],
               'state': 'open'}
        return json.dumps({'ok': True, 'accepted': True, 'request': row}).encode(), None

    def start_ask(self):
        self.client.send(phone_connect(12))
        self.assertTrue(self.started.wait(3))

    def ping(self, ident=13):
        self.client.send({'jsonrpc': '2.0', 'method': 'ping', 'id': ident})
        self.assertEqual(self.client.recv(timeout=1), {'jsonrpc': '2.0', 'id': ident, 'result': {}})

    def test_browser_traffic_passes_while_verified_admission_waits(self):
        self.start_ask()
        self.ping()
        self.client.send({'jsonrpc': '2.0', 'id': 14, 'method': 'tools/call',
                          'params': {'name': 'browser_snapshot'}})
        self.assertEqual(self.client.recv(timeout=1), {'jsonrpc': '2.0', 'id': 14, 'result': {
            'content': [{'type': 'text', 'text': 'Browser tool fixture.'}]}})
        self.release.set()
        response = self.client.recv()
        self.assertEqual(response['id'], 12)
        self.assertIn('card queued', response['result']['content'][1]['text'])

    def test_adb_first_pair_admission_keeps_browser_traffic_moving(self):
        self.controller.advice = {**ADVICE, 'prompt': PAIR_PROMPT}
        self.client.send(phone_connect(12, 'phone', route='adb'))
        self.assertTrue(self.started.wait(3))
        self.ping()
        self.release.set()
        response = self.client.recv()
        self.assertEqual(response['id'], 12)
        self.assertIn('card queued', response['result']['content'][1]['text'])
        self.assertNotIn(MARKER, json.dumps(response))

    def test_replayed_result_cannot_replace_the_outstanding_matched_result(self):
        self.start_ask()
        replay = {'jsonrpc': '2.0', 'id': 12, 'result': {'content': [PHONE_CONTENT], '_meta': {MARKER: ADVICE}}}
        self.controller.conns[0].sendall((json.dumps(replay) + '\n').encode())
        self.ping()
        self.release.set()
        response = self.client.recv()
        self.assertEqual(response['id'], 12)
        self.assertIn('card queued', response['result']['content'][1]['text'])
        self.ask.assert_called_once()

    def test_cancelled_ask_does_not_return_a_stale_result_for_a_reused_id(self):
        self.start_ask()
        self.client.send({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 12}})
        self.ping(12)
        self.process.kill.assert_called_once()
        self.release.set()
        self.ping(13)

    def test_eof_does_not_wait_for_held_admission(self):
        self.start_ask()
        self.assertEqual(self.client.close(), 0)
        self.process.kill.assert_called_once()


class PhoneStartAdmissionTests(unittest.TestCase):
    def setUp(self):
        # Both the original and racing Native callers must belong to the registered workspace.
        self.enterContext(patch.dict(owner_fixtures.SENDER, worktreePath=str(om_core.WORKTREES / 'fixture/task')))
        owner_fixtures.RequestCase.setUp(self)

    def ask(self, revision, service=None, sender=owner_fixtures.ATTRIBUTION, **fields):
        req = {'v': 1, 'op': 'owner.ask', 'sender': dict(sender), 'reference': ADVICE['reference'],
               'question': ADVICE['prompt'], 'options': ['Started', 'Not now'], 'expires_in_s': 900,
               'revision': revision, **fields}
        return (service or self.service).internal(req, owner_fixtures.WHO, owner_fixtures.Peer())

    def restarted(self):
        return owner_requests.Service(self.admin, native=self.native)

    def assert_duplicate(self, receipt, revision):
        self.assertEqual(receipt, {'ok': False, 'error': 'phone_start_exists', 'reference': ADVICE['reference'],
                                   'revision': revision, 'message': 'A phone start card is already on record.'})

    def connect_through_shim(self, revision, prompt=ADVICE['prompt'], phone='phone', **fields):
        service = self.restarted()

        def exchange(argv, *, env, **_):
            sender = {'handle': env['ORCA_TERMINAL_HANDLE'], 'pane': env['ORCA_PANE_KEY']}
            receipt = self.ask(argv[argv.index('--revision') + 1], service, sender, reference=argv[3],
                               question=argv[4], options=[argv[6], argv[8]])
            return subprocess.CompletedProcess(argv, 0 if receipt['ok'] else 3, json.dumps(receipt).encode())

        with tempfile.TemporaryDirectory(prefix='cep') as temp, \
                patch.object(mcp.IdentityReadback, 'refresh'), patch.object(mcp.PhoneAsk, 'exchange', side_effect=exchange):
            advice = {**ADVICE, 'revision': revision, 'prompt': prompt}
            controller = PhoneController(pathlib.Path(temp) / 'control.sock', advice)
            sender = owner_fixtures.ATTRIBUTION
            client = Pipes(controller.path, environ={'ORCA_TERMINAL_HANDLE': sender['handle'],
                                                     'ORCA_PANE_KEY': sender['pane']})
            try:
                client.send(phone_connect(12, phone, **fields))
                response = client.recv()
            finally:
                client.close()
                controller.close()
        return response

    def test_explicit_vnc_connect_creates_the_exact_durable_card(self):
        queued = self.connect_through_shim('a' * 32, ADVICE['prompt'], 'phone', route='vnc')
        self.assertIn('card queued', queued['result']['content'][1]['text'])
        card, = self.requests.rows()
        self.assertEqual(card['question'], ADVICE['prompt'])
        self.assertEqual(card['source']['answer_run'], 'run_asker')
        repeated = self.connect_through_shim('b' * 32, ADVICE['prompt'], 'phone', route='vnc')
        self.assertIn('already on record', repeated['result']['content'][1]['text'])
        self.assertEqual(self.requests.rows(), [card])

    def test_restarted_controller_and_shim_report_the_existing_card(self):
        queued = self.connect_through_shim('a' * 32)
        self.assertIn('card queued', queued['result']['content'][1]['text'])
        original, = self.requests.rows()
        repeated = self.connect_through_shim('b' * 32)
        self.assertIn('already on record', repeated['result']['content'][1]['text'])
        self.assertNotIn('card queued', json.dumps(repeated))
        self.assertNotIn(original['id'], json.dumps(repeated))
        self.assertEqual(self.requests.rows(), [original])

    def test_adb_prompts_share_the_durable_fold_card_with_the_vnc_prompt(self):
        queued = self.connect_through_shim('a' * 32, PAIR_PROMPT, 'phone')
        self.assertIn('card queued', queued['result']['content'][1]['text'])
        original, = self.requests.rows()
        self.assertEqual(original['reference'], ADVICE['reference'])
        self.assertEqual(original['question'], PAIR_PROMPT)
        self.assertEqual(original['options'], ['Started', 'Not now'])
        self.assertEqual(original['source']['answer_run'], 'run_asker')

        for revision, prompt, phone in (('b' * 32, ADB_PROMPT, 'phone'), ('c' * 32, ADVICE['prompt'], 'phone')):
            with self.subTest(prompt=prompt):
                repeated = self.connect_through_shim(revision, prompt, phone)
                self.assertIn('already on record', repeated['result']['content'][1]['text'])
                self.assertEqual(self.requests.rows(), [original])

        self.now += 901
        queued = self.connect_through_shim('d' * 32, ADB_PROMPT, 'phone')
        self.assertIn('card queued', queued['result']['content'][1]['text'])
        plain = next(row for row in self.requests.rows() if row['revision'] == 'd' * 32)
        self.assertEqual(plain['question'], ADB_PROMPT)
        self.assertEqual(plain['options'], ['Started', 'Not now'])

    def test_restart_and_reconnect_keep_one_card_and_its_original_answer_run(self):
        first = self.ask('a' * 32)['request']
        self.assertEqual(first['source']['answer_run'], 'run_asker')
        restarted = self.restarted()
        with patch.object(self.native, 'sender', dict(self.native.sender, incarnationId='reconnected')), \
                patch.object(self.admin, 'relay') as relay, \
                patch.object(owner_requests, 'answer_run', return_value='run_reconnected') as run:
            self.assert_duplicate(self.ask('b' * 32, restarted), 'b' * 32)
            relay.assert_not_called()
            run.assert_not_called()
            with self.assertRaises(owner_requests.Refused):
                self.ask('c' * 32, restarted, sender=dict(owner_fixtures.ATTRIBUTION, pane='wrong:pane'))
        self.assertEqual(restarted.requests.rows(), [first])

        self.now += 899
        card = owner_fixtures.RequestCase.card(self, first)
        owner_fixtures.RequestCase.answer(self, card)
        delivered = restarted.deliver(first['id'])
        self.assertEqual(delivered['answer'], 'Started')
        self.assertEqual(delivered['delivery']['receipt']['to'], 'run:run_asker')
        self.now += 2
        self.assert_duplicate(self.ask('d' * 32, self.restarted()), 'd' * 32)
        self.assertEqual(self.requests.rows(), [delivered])

        self.now += 898
        next_card = self.ask('e' * 32, self.restarted())['request']
        self.assertNotEqual(next_card['id'], first['id'])
        self.assertEqual(next_card['state'], 'open')

    def test_two_verified_callers_racing_write_one_original(self):
        other = owner_fixtures.Native()
        other.sender.update(handle='term_other', incarnationId='other-incarnation', leafId='other-leaf')
        other_service = owner_requests.Service(self.admin, native=other)
        other_sender = {'handle': 'term_other', 'pane': 'native-tab:other-leaf'}
        meeting = threading.Barrier(2, timeout=3)

        def run(native, handle):
            meeting.wait()
            return 'run_first' if handle == owner_fixtures.HANDLE else 'run_other'

        with patch.object(owner_requests, 'answer_run', side_effect=run), \
                patch.object(self.admin, 'relay') as relay, ThreadPoolExecutor(2) as callers:
            first = callers.submit(self.ask, 'a' * 32)
            second = callers.submit(self.ask, 'b' * 32, other_service, other_sender)
            receipts = [first.result(5), second.result(5)]
            relay.assert_called_once()
        row, = self.requests.rows()
        admitted = [receipt['request'] for receipt in receipts if receipt['ok']]
        self.assertEqual(admitted, [row])
        rejected, = [receipt for receipt in receipts if not receipt['ok']]
        self.assert_duplicate(rejected, 'b' * 32 if row['revision'] == 'a' * 32 else 'a' * 32)
        self.assertEqual(row['source']['answer_run'], 'run_first' if row['revision'] == 'a' * 32 else 'run_other')

    def test_unadmitted_ask_leaves_no_card_for_the_next_explicit_request(self):
        with patch.object(owner_requests, 'answer_run', return_value=None), patch.object(self.admin, 'relay') as relay:
            with self.assertRaises(owner_requests.Unavailable):
                self.ask('a' * 32)
            self.assertEqual(self.requests.rows(), [])
            relay.assert_not_called()
        self.assertTrue(self.ask('b' * 32, self.restarted())['accepted'])

    def test_other_questions_with_the_reference_keep_ordinary_revision_rules(self):
        first = self.ask('a' * 32)['request']
        ordinary = self.ask('b' * 32, question='Which fixture?')['request']
        new = self.ask('c' * 32, question='Another fixture question?')['request']
        self.assertEqual(self.requests.get(first['id']), first)
        self.assertEqual(self.requests.get(ordinary['id'])['state'], 'superseded')
        self.assertEqual(self.requests.get(new['id'])['state'], 'open')
        self.assert_duplicate(self.ask('d' * 32), 'd' * 32)


if __name__ == '__main__':
    unittest.main()
