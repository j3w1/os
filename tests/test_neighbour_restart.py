"""One-tap restart decisions over a real, private Unix socket. No live operations."""
import support  # noqa: F401

import contextlib
import json
from pathlib import Path
import socket
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import om_admin_fam_dev as dev
import om_neighbour as own
import om_orca_maintenance as window
import om_orca_update as update
import om_secrets_broker as broker


UNIT = 'example-controller.service'
GROUP = '/example.slice/' + UNIT
ENTRY = dict(unit=UNIT, cgroup=GROUP, units=[UNIT, 'example-desk.service'])
QUESTION = b'{"v":1,"op":"restart_check"}\n'
IDLE = b'{"restart_ok":true,"reasons":[]}\n'
BUSY = b'{"restart_ok":false,"reasons":["sending an order"]}\n'


class Restart(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(own, 'LIST', self.root / 'neighbour.json'))
        own.LIST.touch()
        self.enterContext(patch('om_admin_fam_pod.Native.pod_objectives', return_value=[]))      # The reboot saves no coordinator here.
        self.entry = dict(ENTRY, restart_socket=str(self.root / 'controller.sock'))
        # Only substitute the root-owned file read and synthetic /proc facts. Keep
        # schema validation, kernel socket credentials and process pinning real.
        self.read = self.enterContext(patch('om_secrets.protected_json', return_value=self.entry))
        self.peer = self.enterContext(patch.object(broker, 'facts', return_value={
            'mode': broker.api.MODE_NEIGHBOUR, 'cgroup': '0::' + GROUP,
            'euid': 1024, 'no_new_privileges': 1}))
        self.store = Mock(root=None)
        self.state = {'mode': 'normal', 'epoch': 1}
        self.store.state.return_value = self.state
        self.store.update_state.side_effect = lambda fn: fn(self.state)
        self.binding = {'down': False, 'runtime': 'runtime', 'rows': [], 'digest': 'sha256:' + 'b' * 64}
        self.store.read.return_value = {'state': 'running', 'epoch': 1, 'drain_card': {'binding': self.binding}}
        self.requests = []

    def serve(self, *answers):
        requests = self.requests

        class Controller(socketserver.StreamRequestHandler):
            timeout = 2

            def handle(self):
                line = self.rfile.readline(128)
                if line:
                    requests.append(line)
                    answer = answers[len(requests) - 1]
                    self.wfile.write(answer() if callable(answer) else answer)

        server = self.enterContext(socketserver.UnixStreamServer(self.entry['restart_socket'], Controller))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def preflight(self):
        with (patch.object(window, '_pod_holds', return_value=({}, {})),
              patch.object(window, '_read_pod_implement_hold', return_value=None),
              patch('om_seat_report.check_seats_startable', return_value={'ok': True})):
            return window.preflight_drain_window(self.store)

    def refused(self, reason):
        result = self.preflight()
        self.assertFalse(result['ok'], result)
        self.assertIn(reason, result['blockers'][0]['detail'].lower())

    def test_running_before_card(self):
        self.serve(BUSY)
        self.refused('sending an order')
        self.assertEqual(self.requests, [QUESTION])

    def test_unclear_before_card(self):
        answers = [b'{"restart_ok":1,"reasons":[]}\n', b'{"restart_ok":true}\n',
                   b'{"restart_ok":true,"reasons":["working"]}\n',
                   b'{"restart_ok":true,"reasons":[],"extra":0}\n',
                   b'{"restart_ok":false,"restart_ok":true,"reasons":[]}\n',
                   IDLE + IDLE, IDLE.rstrip(), b' ' * 4096 + IDLE, b'\xff\n']
        self.serve(*answers)
        for answer in answers:
            with self.subTest(answer=answer[:60]):
                self.refused('unclear')
        self.assertEqual(self.requests, [QUESTION] * len(answers))

    def test_old_neighbour_and_bounded_text(self):
        self.serve(b'{"error":"unknown question"}\n',
                   json.dumps(dict(restart_ok=False, reasons=['busy\n\x1b' + 'x' * 600])).encode() + b'\n')
        self.refused('unknown question')
        detail = self.preflight()['blockers'][0]['detail']
        self.assertIn('busy', detail)
        self.assertTrue(detail.isprintable())
        self.assertLessEqual(len(detail), 240)

    def test_no_answer_before_card(self):
        self.serve(b'')
        self.refused('no answer')

    def test_newline_ends_reply_without_eof(self):
        import om_neighbour_restart as restart
        import om_peer

        reader, controller = socket.socketpair()
        with reader, controller:
            reader.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            with contextlib.closing(om_peer.Peer(reader, broker.facts)) as peer:
                exchange = restart._Exchange(reader, restart.time.monotonic() + 2)
                controller.sendall(IDLE)
                self.assertEqual(om_peer.receive(exchange, peer, restart.MAX_REPLY), IDLE)
                controller.sendall(IDLE + b'{')
                with self.assertRaises(om_peer.Refusal):
                    om_peer.receive(exchange, peer, restart.MAX_REPLY)

    def test_idle_reply_at_deadline_is_too_late(self):
        with patch('om_neighbour_restart.time') as clock:
            clock.monotonic.return_value = 50

            def late_reply():
                clock.monotonic.return_value = 65
                return IDLE

            self.serve(late_reply)
            self.refused('15 seconds')
            self.assertEqual(self.requests, [QUESTION])

    def test_missing_connection_and_legacy_list(self):
        self.refused('connect')
        self.entry.pop('restart_socket')
        self.assertTrue(own.listed(GROUP))
        self.refused('restart_socket')
        self.entry['restart_socket'] = '../wrong'
        self.refused('list')
        self.read.side_effect = PermissionError()
        self.refused('list')

    def test_wrong_peer_cannot_approve(self):
        self.serve(IDLE)
        self.peer.return_value['mode'] = broker.api.MODE_ORCA
        self.refused('peer')
        self.peer.return_value.update(mode=broker.api.MODE_NEIGHBOUR, cgroup=GROUP + '/child')
        self.refused('peer')
        self.assertEqual(self.requests, [])

    def maintain(self, *, apply=None):
        """From package acceptance through the actual window to a mocked systemctl."""
        installed = {'version': '1', 'commit': 'a' * 40}
        selected = {'resolved': {}, 'packages': {'snapshot': 'snap'}, 'recipes': {}}
        step = {'op': 'op-123456789abc', 'facts': dict(installed=installed, selected=selected,
                plan_digest='sha256:' + 'c' * 64, reboot=True, boot_id='boot')}
        accepted = dict(attempt='attempt', operation=step['op'], phase='accepted', scope='system')
        with (patch.object(dev, 'installed_identity', return_value=installed),
              patch.object(dev, '_protected', return_value={'path': str(self.root)}),
              patch('om_maintenance_inputs.load_plan', return_value={'plan': {'selected': selected}}),
              patch('om_maintenance_inputs.verify'), patch('secrets.token_hex', return_value='attempt'),
              patch.object(dev, '_apply_from', return_value=(0, 'ok'), side_effect=apply),
              patch.object(dev, '_json', side_effect=[accepted, {}]),
              patch('om_core.reboot_pending', return_value=True), patch('om_core.boot_id', return_value='boot'),
              patch.object(dev, '_reboot_store', return_value=self.store),
              patch.object(window, 'owner_reader', return_value=Mock(return_value={
                  'ok': True, 'result': {'wait': {'satisfied': True}}})),
              patch.object(window, '_acquire_maint_pod_hold'),
              patch.object(window, '_live_window_seats', return_value=[
                  {'run': 'run_one', 'label': 'Director', 'handle': 'term_one'}]),
              patch.object(window, 'send_window_mail') as self.mail,
              patch.object(window, '_check_never_cut', return_value=None) as self.never_cut,
              patch.object(window, 'drain_census', return_value=self.binding) as self.census,
              patch.object(window, 'release_holds', return_value=[]) as self.release,
              patch('om_admin_exec.dispatch') as self.dispatch,
              patch.object(dev, '_run', return_value=Mock(returncode=0)) as self.run_command):
            return dev.system_maintain(step)

    def test_running_after_save_releases_seats_and_prevents_dispatch(self):
        before_reply = []

        def after_save():
            before_reply.append((self.mail.call_args.args[2], self.census.called))
            return BUSY

        self.serve(IDLE, after_save)
        self.assertTrue(self.preflight()['ok'])
        with self.assertRaisesRegex(dev.StepError, 'sending an order'):
            self.maintain()
        self.assertEqual(self.requests, [QUESTION, QUESTION])
        self.assertEqual(before_reply, [('save_now', True)])
        self.dispatch.assert_not_called()
        self.run_command.assert_not_called()
        self.release.assert_called_once()
        self.assertNotIn('one_tap_window', self.state)
        self.assertEqual([call.args[2] for call in self.mail.call_args_list], ['save_now', 'free_go_on'])

    def test_recheck_reads_the_current_list(self):
        self.serve(IDLE)
        self.assertTrue(self.preflight()['ok'])
        self.entry.pop('restart_socket')
        with self.assertRaisesRegex(dev.StepError, 'restart_socket'):
            self.maintain()
        self.dispatch.assert_not_called()
        self.release.assert_called_once()

    def assert_late_refusal(self, reply, reason, *, apply=None):
        self.serve(IDLE, reply)
        self.assertTrue(self.preflight()['ok'])
        with self.assertRaisesRegex(dev.StepError, reason):
            self.maintain(apply=apply)
        self.assertEqual(self.requests, [QUESTION, QUESTION])
        self.dispatch.assert_not_called()
        self.run_command.assert_not_called()
        self.release.assert_called_once()
        self.assertNotIn('one_tap_window', self.state)
        self.assertNotIn('last_one_tap_reboot', self.state)
        self.assertEqual(self.mail.call_args.args[2], 'free_go_on')

    def test_administration_stops_during_reply(self):
        def stop():
            self.state.update(mode='stopped', epoch=2)
            return IDLE

        self.assert_late_refusal(stop, 'Administration stopped')

    def test_window_expires_during_reply(self):
        with patch('time.time', return_value=1000) as clock:
            def packages(*args, **kwargs):
                clock.return_value += 45 * 60 - 5
                return 0, 'ok'

            def reply():
                clock.return_value += 10
                return IDLE

            self.assert_late_refusal(reply, '45 minutes', apply=packages)

    def test_package_lock_appears_during_reply(self):
        def reply():
            self.never_cut.return_value = 'pacman transaction lock held'
            return IDLE

        self.assert_late_refusal(reply, 'pacman transaction lock')

    def test_work_starts_during_progress_edit(self):
        self.store.root = self.root
        window.record_restart_progress(self.store, message_id=42, action='system',
                                       op_id='op-123456789abc', pre_boot_id='boot')
        edits = []

        def relay(request):
            edits.append((request['op'], request['message_id'], self.census.called, self.dispatch.called))
            return {'ok': True}

        with (patch('om_admin._relay_control', side_effect=relay),
              patch('om_core.config', return_value={'repos': []}),
              patch('om_admin.POLICY', self.root / 'policy.json')):
            self.assert_late_refusal(lambda: BUSY if edits else IDLE, 'sending an order')
        self.assertEqual(edits, [('notice.edit', 42, False, False)])
        self.assertNotIn('restart_progress', self.state)

    def test_idle_at_both_checks(self):
        self.serve(IDLE, IDLE)
        self.assertTrue(self.preflight()['ok'])
        self.assertTrue(self.maintain()['data']['rebooted'])
        self.run_command.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.assertEqual(self.requests, [QUESTION, QUESTION])

    def test_no_neighbour(self):
        own.LIST.unlink()
        self.assertTrue(self.preflight()['ok'])
        self.assertTrue(self.maintain()['data']['rebooted'])
        self.run_command.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.read.assert_not_called()

    def test_orca_only_does_not_ask_even_with_a_neighbour(self):
        self.serve(BUSY)
        with (patch.object(update, '_transaction', return_value={'action': 'current'}) as transaction,
              patch.object(update, 'update_progress', return_value=contextlib.nullcontext({})),
              patch.object(update, 'governed_vendor_source', return_value=contextlib.nullcontext()),
              patch('om_orca_resume.batch', return_value=contextlib.nullcontext())):
            update._transact(None, None, allow_pending=True)
        transaction.assert_called_once()
        self.read.assert_not_called()
        self.assertEqual(self.requests, [])


import test_confirm_cards as _confirm_cards


class CardRebootNeighbourTests(_confirm_cards.CardCase):
    """Plain card reboots (`dev.reboot`, including `/os_recover` Reboot) over a real private Unix socket."""

    def setUp(self):
        import om_admin as adm
        import om_admin_capabilities as caps
        import om_neighbour_restart as nr
        import om_owner_requests as owner_requests

        real_planner = adm.families.planner
        super().setUp()
        self.adm = adm
        self.caps = caps
        self.nr = nr
        self.owner_requests = owner_requests
        self.uid = 9500
        self.rec_mid = 600
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(own, 'LIST', self.root / 'neighbour.json'))
        own.LIST.touch()
        self.entry = dict(ENTRY, restart_socket=str(self.root / 'controller.sock'))
        self.read = self.enterContext(patch('om_secrets.protected_json', return_value=self.entry))
        self.peer = self.enterContext(patch.object(broker, 'facts', return_value={
            'mode': broker.api.MODE_NEIGHBOUR, 'cgroup': '0::' + GROUP,
            'euid': 1024, 'no_new_privileges': 1}))
        self.enterContext(patch.object(adm.families, 'planner', side_effect=real_planner))
        self.enterContext(patch('om_admin_fam_pod.Native.pod_objectives', return_value=[]))
        self.enterContext(patch.object(dev, 'PACMAN_LOCK', self.root / 'no.lck'))
        self.enterContext(patch.object(dev, '_transaction', return_value={}))
        self.enterContext(patch.object(dev, '_json', return_value={}))
        self.enterContext(patch('om_seat_report.build_report', return_value={
            'schema': 'ce-seat-report/v1', 'read_only': True, 'ok': True, 'complete': True,
            'runtime': 'rt-recover-1',
            'counts': {'BACK': 0, 'OWED': 1, 'DUPLICATE': 0, 'TWIN': 0, 'HELD': 0, 'CLOSED': 0, 'UNKNOWN': 0},
            'sources': {k: {'ok': True, 'code': None, 'detail': None}
                        for k in ('roles', 'terminals', 'worktrees', 'pod', 'analysts')},
            'seats': [{'kind': 'director', 'seat': 'director', 'label': 'Director', 'status': 'OWED',
                       'reason': None, 'handle': None}],
        }))
        self.socket_requests = []
        self._server = None
        self._thread = None

    def serve(self, *answers):
        self._stop_server()
        Path(self.entry['restart_socket']).unlink(missing_ok=True)
        self.socket_requests.clear()
        requests = self.socket_requests

        class Controller(socketserver.StreamRequestHandler):
            timeout = 2

            def handle(self):
                line = self.rfile.readline(128)
                if line:
                    requests.append(line)
                    answer = answers[len(requests) - 1]
                    self.wfile.write(answer() if callable(answer) else answer)

        server = socketserver.UnixStreamServer(self.entry['restart_socket'], Controller)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self._server, self._thread = server, thread
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        if self._server is not None:
            self._server.shutdown()
            self._thread.join()
            self._server.server_close()
            self._server = None
            self._thread = None

    def _step_for(self, op):
        return {'op': op['id'], 'n': 1, 'capability': 'dev.reboot', 'args': op['args'],
                'facts': op['plan']['facts']}

    def _run_reboot(self, op, *, read=None):
        with (patch('om_admin_exec.dispatch') as disp,
              patch.object(dev, '_run', return_value=Mock(returncode=0)) as run_cmd):
            res = dev.reboot(self._step_for(op), store=self.store, read=read)
            return res, disp, run_cmd

    def _open_recover(self):
        self.uid += 1
        opened = self.as_relay({
            'v': 1, 'op': 'relay.recover.open', 'update_id': self.uid,
            'from_id': _confirm_cards.OWNER, 'chat_id': _confirm_cards.OWNER, 'message_id': self.uid + 10,
            'received_at': '2026-12-03T10:00:00Z',
        })
        self.rec_mid += 1
        self.as_relay({
            'v': 1, 'op': 'relay.recover.bind',
            'id': opened['card']['id'], 'nonce': opened['card']['nonce'],
            'status': 'sent', 'message_id': self.rec_mid,
            'message_date': int(self.now), 'owner': _confirm_cards.OWNER,
        })
        opened['message_id'] = self.rec_mid
        opened['message_date'] = int(self.now)
        return opened

    def _propose_recover(self, opened, action='reboot'):
        self.uid += 1
        return self.as_relay({
            'v': 1, 'op': 'relay.recover.propose',
            'nonce': opened['card']['nonce'], 'action': action,
            'owner': _confirm_cards.OWNER, 'chat': _confirm_cards.OWNER,
            'message_id': opened['message_id'], 'card_date': opened['message_date'],
            'update_id': self.uid, 'observed_at': int(self.now),
        })

    def _approve_and_deliver_recover(self, card_id):
        row = self.shown(card_id)
        mid = row['card']['message_id']
        self.uid += 1
        ans = self.requests.answer(
            nonce=row['card']['nonce'], message_id=mid, owner=_confirm_cards.OWNER, chat=_confirm_cards.OWNER,
            option=0, card_date=int(self.now),
            source={'kind': 'telegram', 'update_id': self.uid, 'message_id': mid, 'date': int(self.now)},
        )
        return self.deliver(ans['id'])

    def test_card_reboot_running_before_card_refuses_with_reason(self):
        self.serve(BUSY, BUSY)
        with self.assertRaisesRegex(self.adm.Refusal, 'sending an order'):
            self.propose('dev.reboot', {}, client_ref='reb-busy-1')
        with self.assertRaisesRegex(self.adm.Refusal, 'sending an order'):
            self.propose('dev.reboot', {'consequence': self.nr.NO_ANSWER_CONSEQUENCE}, client_ref='reb-busy-2')
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.socket_requests, [QUESTION, QUESTION])

    def test_card_reboot_running_only_right_before_reboot_refuses_with_reason(self):
        self.serve(IDLE, BUSY)
        prop = self.propose('dev.reboot', {}, client_ref='reb-late-busy')
        done = self.deliver(self.tap(self.shown(prop['card']))['id'])
        op = self.store.read(done['confirm_operation'])
        self.admin.effect_binding(op, self.caps.get('dev.reboot'), replan=True)
        with (patch('om_admin_exec.dispatch') as disp,
              patch.object(dev, '_run', return_value=Mock(returncode=0)) as run_cmd):
            with self.assertRaisesRegex(dev.StepError, 'sending an order') as cm:
                dev.reboot(self._step_for(op), store=self.store)
            self.assertEqual((cm.exception.code, cm.exception.definite), ('busy', True))
            disp.assert_not_called()
            run_cmd.assert_not_called()
        self.assertEqual(self.socket_requests, [QUESTION, QUESTION])
        self.assertNotIn('restart_progress', self.store.state())

    def test_card_reboot_no_answer_and_unclear_require_exact_sentence_and_separate_other_work(self):
        import re
        exact = self.nr.NO_ANSWER_CONSEQUENCE
        # 1) No answer: plain card, other-work consequence, and ad-hoc neighbour wording all refuse and print exact line.
        self.serve(b'', b'', b'', b'', b'')
        for ref, args in (
            ('reb-na-plain', {}),
            ('reb-na-other', {'consequence': 'The running CI job restarts later.'}),
            ('reb-na-adhoc', {'consequence': 'The neighbour did not answer, reboot anyway.'}),
        ):
            with self.subTest(ref=ref), self.assertRaisesRegex(self.adm.Refusal, re.escape(exact)):
                self.propose('dev.reboot', args, client_ref=ref)
        self.assertEqual(self.cards(), [])

        # Exact sentence opens the second card, shows the risk on Telegram, and reboots when still no answer.
        import om_telegram_relay as relay_mod
        prop = self.propose('dev.reboot', {'consequence': exact}, client_ref='reb-na-exact')
        row = self.shown(prop['card'])
        self.assertIn(exact, row['question'])
        tg_second = relay_mod.Relay._update_restart_card_html(row)
        self.assertIn(exact, tg_second)
        self.assertNotIn('Everything comes back by itself.', tg_second)
        done = self.deliver(self.tap(row)['id'])
        op = self.store.read(done['confirm_operation'])
        self.admin.effect_binding(op, self.caps.get('dev.reboot'), replan=True)
        res, disp, run_cmd = self._run_reboot(op)
        self.assertEqual(res['native'], {'requested': True})
        disp.assert_called_once_with(dev.REBOOT_EFFECT)
        run_cmd.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.store.update(op['id'], lambda o: o.update(state='succeeded'))

        # 2) Unclear right before reboot after an idle pre-card check stops the reboot.
        unclear = b'{"restart_ok":true}\n'
        self.serve(IDLE, unclear)
        prop_late = self.propose('dev.reboot', {}, client_ref='reb-unclear-late')
        op_late = self.store.read(self.deliver(self.tap(self.shown(prop_late['card']))['id'])['confirm_operation'])
        with (patch('om_admin_exec.dispatch') as disp,
              patch.object(dev, '_run', return_value=Mock(returncode=0)) as run_cmd):
            with self.assertRaisesRegex(dev.StepError, '(?i)unclear'):
                dev.reboot(self._step_for(op_late), store=self.store)
            disp.assert_not_called()
            run_cmd.assert_not_called()
        self.store.update(op_late['id'], lambda o: o.update(state='failed'))

        # 3) Unclear before card + another running OS op: exact sentence alone does NOT cover the other op; both needed.
        other = self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'args': {},
                                   'state': 'running', 'steps': []})
        self.serve(b'{"error":"unknown"}\n', unclear, unclear)
        with self.assertRaisesRegex(self.adm.Refusal, other['id']):
            self.propose('dev.reboot', {'consequence': exact}, client_ref='reb-both-missing-other')
        with self.assertRaisesRegex(self.adm.Refusal, re.escape(exact)):
            self.propose('dev.reboot', {'consequence': 'The comment restarts later.'}, client_ref='reb-both-missing-na')
        prop_both = self.propose('dev.reboot', {'consequence': exact + '; The comment restarts later.'},
                                 client_ref='reb-both-ok')
        op_both = self.store.read(self.deliver(self.tap(self.shown(prop_both['card']))['id'])['confirm_operation'])
        res, disp, run_cmd = self._run_reboot(op_both)
        self.assertEqual(res['native'], {'requested': True})
        disp.assert_called_once_with(dev.REBOOT_EFFECT)
        run_cmd.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.store.update(other['id'], lambda o: o.update(state='succeeded'))

        # 4) Long unclear neighbour error (180 chars) never truncates NO_ANSWER_CONSEQUENCE in propose_card.
        long_unclear = json.dumps({'error': 'x' * 180}).encode() + b'\n'
        self.serve(long_unclear)
        with self.assertRaisesRegex(self.adm.Refusal, re.escape(exact)):
            self.propose('dev.reboot', {}, client_ref='reb-long-unclear')

    def test_second_card_cannot_be_chosen_in_away_mode_or_without_owner_tap(self):
        exact = self.nr.NO_ANSWER_CONSEQUENCE
        self.serve(b'')
        prop = self.propose('dev.reboot', {'consequence': exact}, client_ref='reb-afk-proof')
        row = self.shown(prop['card'])
        # Even well past POD_AFK_DELAY, neither AFK applier can choose any confirmation card.
        later = self.now + self.owner_requests.POD_AFK_DELAY + 60
        self.assertIsNone(self.owner_requests.ordinary_afk_choice(row, epoch=row['epoch'], now=later))
        self.assertIsNone(self.owner_requests.pod_afk_card(row, epoch=row['epoch'], now=later))
        # No agent can admit dev.reboot with the fixed sentence via standing delegation without j3w1's tap.
        with self.assertRaisesRegex(self.adm.Refusal, 'confirmation|confirm|card'):
            self.send({
                'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                'capability': 'dev.reboot', 'args': {'consequence': exact},
                'client_ref': 'reb-no-card', 'authority': {'duty': 'director-standing-delegation'},
            })

    def test_second_card_tapped_still_stops_on_clear_running_answer_right_before_reboot(self):
        self.serve(b'', BUSY)
        prop = self.propose('dev.reboot', {'consequence': self.nr.NO_ANSWER_CONSEQUENCE}, client_ref='reb-2nd-busy')
        done = self.deliver(self.tap(self.shown(prop['card']))['id'])
        op = self.store.read(done['confirm_operation'])
        self.admin.effect_binding(op, self.caps.get('dev.reboot'), replan=True)
        with (patch('om_admin_exec.dispatch') as disp,
              patch.object(dev, '_run', return_value=Mock(returncode=0)) as run_cmd):
            with self.assertRaisesRegex(dev.StepError, 'sending an order') as cm:
                dev.reboot(self._step_for(op), store=self.store)
            self.assertEqual((cm.exception.code, cm.exception.definite), ('busy', True))
            disp.assert_not_called()
            run_cmd.assert_not_called()
        self.assertEqual(self.socket_requests, [QUESTION, QUESTION])

    def test_recover_reboot_follows_neighbour_rules_and_refuses_no_answer_plainly(self):
        idle_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': ['shell'], 'terminals': 1, 'automations': []}
        opened = self._open_recover()

        with (patch.object(window, 'broker_reader', return_value=lambda *w: {'ok': True, 'result': {}}),
              patch.object(window, 'owner_reader', return_value=lambda *w: {'ok': True, 'result': {}}),
              patch.object(window, 'inventory', return_value=idle_inv)):
            # 1) Running before card -> refused with reason.
            self.serve(BUSY)
            with self.assertRaisesRegex(self.adm.Refusal, 'sending an order') as cm:
                self._propose_recover(opened)
            self.assertEqual(cm.exception.code, 'busy')

            # 2) No answer, unclear, and long unclear before card -> plain refusal keeping full guidance within 180 chars.
            long_unclear = json.dumps({'error': 'x' * 180}).encode() + b'\n'
            self.serve(b'', b'{"restart_ok":true}\n', long_unclear)
            for label in ('no-answer', 'unclear', 'long-unclear'):
                with self.subTest(label=label):
                    with self.assertRaises(self.adm.Refusal) as cm:
                        self._propose_recover(opened)
                    self.assertEqual(cm.exception.code, 'busy')
                    self.assertIn('Ask for a reboot card to continue without a neighbour answer.', str(cm.exception)[:180])

            # 3) Idle before card, running or no-answer right before reboot -> refused, no reboot.
            for label, late_reply, pattern in (
                ('late-running', BUSY, 'sending an order'),
                ('late-no-answer', b'', '(?i)no answer'),
            ):
                with self.subTest(label=label):
                    self.serve(IDLE, late_reply)
                    prop = self._propose_recover(opened)
                    op = self.store.read(self._approve_and_deliver_recover(prop['card'])['confirm_operation'])
                    with (patch('om_admin_exec.dispatch') as disp,
                          patch.object(dev, '_run', return_value=Mock(returncode=0)) as run_cmd):
                        with self.assertRaisesRegex(dev.StepError, pattern):
                            dev.reboot(self._step_for(op), store=self.store)
                        disp.assert_not_called()
                        run_cmd.assert_not_called()
                    self.store.update(op['id'], lambda o: o.update(state='failed'))

            # 4) Idle both times -> reboots with two neighbour asks.
            self.serve(IDLE, IDLE)
            prop_idle = self._propose_recover(opened)
            op_idle = self.store.read(self._approve_and_deliver_recover(prop_idle['card'])['confirm_operation'])
            res, disp, run_cmd = self._run_reboot(op_idle)
            self.assertEqual(res['native'], {'requested': True})
            disp.assert_called_once_with(dev.REBOOT_EFFECT)
            run_cmd.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
            self.assertEqual(self.socket_requests, [QUESTION, QUESTION])
            self.store.update(op_idle['id'], lambda o: o.update(state='succeeded'))

            # 5) No neighbour list -> reboots as today.
            own.LIST.unlink()
            self.read.reset_mock()
            prop_none = self._propose_recover(opened)
            op_none = self.store.read(self._approve_and_deliver_recover(prop_none['card'])['confirm_operation'])
            res, disp, run_cmd = self._run_reboot(op_none)
            self.assertEqual(res['native'], {'requested': True})
            run_cmd.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
            self.read.assert_not_called()

    def test_card_reboot_idle_both_times_and_no_neighbour_work_as_today(self):
        import om_telegram_relay as relay_mod
        self.serve(IDLE, IDLE)
        prop = self.propose('dev.reboot', {}, client_ref='reb-idle-1')
        row = self.shown(prop['card'])
        self.assertEqual(
            relay_mod.Relay._update_restart_card_html(row),
            '🔄 <b>Restart dev?</b>\n\n' + _confirm_cards.REASON + '\nEverything comes back by itself.',
        )
        op = self.store.read(self.deliver(self.tap(row)['id'])['confirm_operation'])
        res, disp, run_cmd = self._run_reboot(op)
        self.assertEqual(res['native'], {'requested': True})
        disp.assert_called_once_with(dev.REBOOT_EFFECT)
        run_cmd.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.assertEqual(self.socket_requests, [QUESTION, QUESTION])
        self.store.update(op['id'], lambda o: o.update(state='succeeded'))

        own.LIST.unlink()
        self.read.reset_mock()
        prop_none = self.propose('dev.reboot', {}, client_ref='reb-none-1')
        op_none = self.store.read(self.deliver(self.tap(self.shown(prop_none['card']))['id'])['confirm_operation'])
        res, disp, run_cmd = self._run_reboot(op_none)
        self.assertEqual(res['native'], {'requested': True})
        run_cmd.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.read.assert_not_called()

    def test_card_reboot_rechecks_stop_and_local_blockers_after_neighbour_reply(self):
        lock = self.root / 'no.lck'
        created = []
        current_op = []
        cases = (
            ('pacman', lambda: lock.write_text(''), lambda: lock.unlink(missing_ok=True), 'pacman'),
            ('live-op', lambda: created.append(self.store.create({
                'capability': 'dev.tests.run', 'class': 'O', 'args': {}, 'state': 'running', 'steps': []})['id']),
             lambda: self.store.update(created[-1], lambda o: o.update(state='succeeded')), 'Live work is running'),
            ('cancel', lambda: self.store.update(current_op[-1], lambda o: o.update(
                cancel={'reason': 'owner cancelled'}, state='cancel-requested')),
             lambda: None, 'Administration stopped or operation ended'),
            ('terminal', lambda: self.store.update(current_op[-1], lambda o: o.update(state='failed')),
             lambda: None, 'Administration stopped or operation ended'),
            ('stop-resume-epoch', lambda: self.store.update_state(lambda s: s.update(mode='normal', epoch=s['epoch'] + 1)),
             lambda: self.store.update_state(lambda s: s.update(mode='normal', epoch=s['epoch'] - 1)),
             'Administration stopped or operation ended'),
            ('stop', lambda: self.store.update_state(lambda s: s.update(mode='stopped', epoch=s['epoch'] + 1)),
             lambda: None, 'Administration stopped or operation ended'),
        )
        for name, mutate, cleanup, pattern in cases:
            with self.subTest(name=name):
                self.serve(IDLE, lambda m=mutate: (m(), IDLE)[1])
                prop = self.propose('dev.reboot', {}, client_ref='reb-after-' + name)
                op = self.store.read(self.deliver(self.tap(self.shown(prop['card']))['id'])['confirm_operation'])
                current_op.append(op['id'])
                try:
                    with (patch('om_admin_exec.dispatch') as disp,
                          patch.object(dev, '_run', return_value=Mock(returncode=0)) as run_cmd):
                        with self.assertRaisesRegex(dev.StepError, pattern):
                            dev.reboot(self._step_for(op), store=self.store)
                        disp.assert_not_called()
                        run_cmd.assert_not_called()
                finally:
                    cleanup()
                    self.store.update(op['id'], lambda o: o.update(state='failed'))


if __name__ == '__main__':
    unittest.main()
