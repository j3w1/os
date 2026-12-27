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

import ce_admin_fam_dev as dev
import ce_neighbour as own
import ce_orca_maintenance as window
import ce_orca_update as update
import ce_secrets_broker as broker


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
        self.enterContext(patch('ce_admin_fam_pod.Native.pod_objectives', return_value=[]))      # The reboot saves no coordinator here.
        self.entry = dict(ENTRY, restart_socket=str(self.root / 'controller.sock'))
        # Only substitute the root-owned file read and synthetic /proc facts. Keep
        # schema validation, kernel socket credentials and process pinning real.
        self.read = self.enterContext(patch('ce_secrets.protected_json', return_value=self.entry))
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
              patch('ce_seat_report.check_seats_startable', return_value={'ok': True})):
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
        import ce_neighbour_restart as restart
        import ce_peer

        reader, controller = socket.socketpair()
        with reader, controller:
            reader.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            with contextlib.closing(ce_peer.Peer(reader, broker.facts)) as peer:
                exchange = restart._Exchange(reader, restart.time.monotonic() + 2)
                controller.sendall(IDLE)
                self.assertEqual(ce_peer.receive(exchange, peer, restart.MAX_REPLY), IDLE)
                controller.sendall(IDLE + b'{')
                with self.assertRaises(ce_peer.Refusal):
                    ce_peer.receive(exchange, peer, restart.MAX_REPLY)

    def test_idle_reply_at_deadline_is_too_late(self):
        with patch('ce_neighbour_restart.time') as clock:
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
              patch('ce_maintenance_inputs.load_plan', return_value={'plan': {'selected': selected}}),
              patch('ce_maintenance_inputs.verify'), patch('secrets.token_hex', return_value='attempt'),
              patch.object(dev, '_apply_from', return_value=(0, 'ok'), side_effect=apply),
              patch.object(dev, '_json', side_effect=[accepted, {}]),
              patch('ce_core.reboot_pending', return_value=True), patch('ce_core.boot_id', return_value='boot'),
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
              patch('ce_admin_exec.dispatch') as self.dispatch,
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

        with (patch('ce_admin._relay_control', side_effect=relay),
              patch('ce_core.config', return_value={'repos': []}),
              patch('ce_admin.POLICY', self.root / 'policy.json')):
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
              patch('ce_orca_resume.batch', return_value=contextlib.nullcontext())):
            update._transact(None, None, allow_pending=True)
        transaction.assert_called_once()
        self.read.assert_not_called()
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
