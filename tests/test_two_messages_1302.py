"""#1302 (Two messages) Slice 1: mocked tests for cards, progress, result, two-part repair, C1/P1, HERMES/--check.

All fixtures are synthetic/sanitized; nothing touches live Telegram, Orca, or j3w1's chat.
"""
import support  # noqa: F401

import asyncio
import contextlib
import html
import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))

import ce_admin as adm  # noqa: E402
import ce_admin_store as st  # noqa: E402
import ce_decisions as decisions  # noqa: E402
import ce_orca_maintenance as om  # noqa: E402
import ce_orca_restart as restart  # noqa: E402
import ce_owner_requests as owner_requests  # noqa: E402
import ce_telegram_relay as telegram  # noqa: E402
import ce_telegram_results as tr  # noqa: E402

START = 'a' * 32
LATER_START = 'b' * 32
FORBIDDEN_IN_TELEGRAM = (
    'term_',
    'sha256:',
    'op-',
    'analyst_session_unproved',
    'seat_mid_turn',
    'Operation:',
    'sudo omctl',
)


def _seat(label, status='back', code='reconciled_live', **extra):
    row = {'label': label, 'status': status, 'code': code, 'seconds': 2, 'fenced': True, 'associated': True}
    row.update(extra)
    return row


def _role_resumed(role, project=None, handle='term_role1', *, fenced=True, associated=True):
    return {'role': role, 'project': project, 'terminal': handle, 'fenced': fenced, 'associated': associated, 'seconds': 2}


def _role_owed(role, project=None, code='seat_mid_turn', waiting=False):
    row = {'role': role, 'project': project, 'code': code, 'message': 'waiting'}
    return dict(row, waiting=True) if waiting else row


def _dec24_synthetic_census():
    """Synthetic 62-session census matching the Dec 24 shape:
    1 Director, 5 leads, 26 coordinators, 4 Analysts, 1 sleeping tab,
    3 workers (2 with open tasks), 22 plain shells.
    """
    terminals = []
    roles = []
    workers = []
    objectives = []

    def add_term(handle, title, worktree, agent='claude'):
        terminals.append({
            'handle': handle, 'title': title, 'worktreePath': worktree,
            'agentIdentity': agent, 'connected': True, 'orphaned': False,
            'incarnationId': 'inc-' + handle, 'executionHostId': 'local',
            'worktreeId': 'wt-' + handle, 'ptyId': 'pty-' + handle,
            'tabId': 'tab-' + handle, 'leafId': 'leaf-' + handle,
        })

    # 1 Director
    add_term('term_dir1', 'Pod coordinator', '/home/j3w1/worktrees/os/director')
    roles.append({'role': 'director', 'project': 'os', 'state': 'running',
                  'worktree': '/home/j3w1/worktrees/os/director', 'terminal': 'term_dir1'})
    # 5 leads
    for i, proj in enumerate(('os', 'pod', 'theme', 'website', 'demo-client'), 1):
        h = f'term_lead{i}'
        wt = f'/home/j3w1/worktrees/{proj}/lead'
        add_term(h, 'Pod coordinator', wt)
        roles.append({'role': 'lead', 'project': proj, 'state': 'running', 'worktree': wt, 'terminal': h})
    # 26 coordinators
    for i in range(1, 27):
        h = f'term_coord{i}'
        wt = f'/home/j3w1/worktrees/os/issue-{900 + i}'
        add_term(h, f'Coordinator issue-{900 + i}', wt)
        objectives.append({'objective': f'issue-{900 + i}', 'worktree': wt, 'terminal': h, 'state': 'open'})
    # 4 Analysts
    for i, topic in enumerate(('restart-recovery', 'j3w1-os', 'monitoring', 'releases'), 1):
        h = f'term_ana{i}'
        wt = '/home/j3w1/.local/share/ce-dev-analysts'
        add_term(h, f'Analyst {topic}', wt)
        roles.append({'role': 'analyst', 'topic': topic, 'state': 'running', 'worktree': wt, 'terminal': h})
    # One sleeping tab keeps the same census size.
    add_term('term_idle1', 'bash', '/home/j3w1/dev/idle', agent=None)
    terminals[-1]['connected'] = False
    # 3 workers (2 with open tasks: #585 (End session), p5-598)
    add_term('term_wrk1', 'Worker 1', '/home/j3w1/worktrees/theme/issue-585')
    workers.append({'agentTerminalHandle': 'term_wrk1', 'state': 'active', 'title': '#585 (End session)',
                    'projection': {'liveness': {'verdict': 'live'}}})
    add_term('term_wrk2', 'Worker 2', '/home/j3w1/worktrees/pod/p5-598')
    workers.append({'agentTerminalHandle': 'term_wrk2', 'state': 'active', 'title': 'p5-598',
                    'projection': {'liveness': {'verdict': 'live'}}})
    add_term('term_wrk3', 'Worker 3', '/home/j3w1/worktrees/os/idle-worker')
    workers.append({'agentTerminalHandle': 'term_wrk3', 'state': 'idle', 'title': '',
                    'projection': {'liveness': {'verdict': 'live'}}})
    # 22 plain shells
    for i in range(1, 23):
        add_term(f'term_sh{i}', f'bash {i}', f'/home/j3w1/dev/repo-{i}', agent=None)

    return terminals, roles, workers, objectives


class _FakeTelegramApi:
    """Minimal Bot API double recording sendMessage, editMessageText, and deleteMessage."""

    def __init__(self, *, send_fails=False, delete_fails=False):
        self.next_id = 100
        self.calls = []
        self.send_fails = send_fails
        self.delete_fails = delete_fails

    def __call__(self, method, params, timeout=None):
        self.calls.append((method, dict(params)))
        if method == 'sendMessage':
            if self.send_fails:
                raise telegram.ApiError(429, 'Too Many Requests')
            self.next_id += 1
            return {
                'message_id': self.next_id,
                'date': 1798200000,
                'chat': {'id': params['chat_id'], 'type': 'private'},
                'from': {'id': 999, 'is_bot': True},
                'text': telegram._TelegramHTML(params['text']).text,
            }
        if method == 'editMessageText':
            return {
                'message_id': params['message_id'],
                'chat': {'id': params['chat_id'], 'type': 'private'},
                'text': telegram._TelegramHTML(params['text']).text,
            }
        if method == 'deleteMessage':
            if self.delete_fails:
                raise telegram.ApiError(500, 'delete failed')
            return True
        raise AssertionError(f'unexpected Telegram API call: {method}')


def _make_relay(tmp: pathlib.Path, api):
    r = telegram.Relay(
        bot_token='123456:' + 'A' * 35, client_token='123456:' + 'B' * 43, owner_id=12345, hermes_uid=1000,
        state_dir=tmp, control_path=tmp / 'control.sock', admission_path=tmp / 'admission.sock',
        clock=lambda: 1798200000.0, spawn=lambda fn: fn(),
    )
    r._token_bot_id = 123456
    r._identity_state = 'verified'
    r._api = api
    return r


class TwoMessagesCardAndFoldoutTests(unittest.TestCase):
    """PoD#1, PoD#3, and R1/R4: role classification, fold-out, Workboard overflow (fail-closed)."""

    def test_dec24_classification_counts_exact_kinds_and_names_open_workers(self):
        terminals, roles, workers, objectives = _dec24_synthetic_census()
        classified = om.classify_drain_sessions(
            terminals, roles=roles, workers=workers, objectives=objectives,
        )
        counts = classified['counts']
        self.assertEqual(counts['director'], 1)
        self.assertEqual(counts['lead'], 5)
        self.assertEqual(counts['coordinator'], 26)
        self.assertEqual(counts['analyst'], 4)
        self.assertEqual(counts['sleeping'], 1)
        self.assertEqual(counts['worker'], 3)
        self.assertEqual(counts['shell'], 22)
        self.assertEqual(counts['workers_open'], ['#585 (End session)', 'p5-598'])
        self.assertEqual(len(classified['names']), 62)

    def test_62_sessions_fit_in_one_card_with_foldout_and_buttons_and_no_forbidden_tokens(self):
        terminals, roles, workers, objectives = _dec24_synthetic_census()
        classified = om.classify_drain_sessions(
            terminals, roles=roles, workers=workers, objectives=objectives,
        )
        names = classified['names']
        digest = st.digest({'down': False, 'runtime': 'rt-dec24', 'invocation': START, 'sessions': names})
        decision = {
            'type': 'confirm',
            'capability': 'dev.orca.maintain',
            'args': {'action': 'update', 'drain': True, 'target': 'latest'},
            'effect': decisions.confirm_row('dev.orca.maintain', {'action': 'update', 'drain': True, 'target': 'latest'})[1],
            'reason': 'Update Orca.',
            'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir',
                         'terminal': 'term_dir1', 'worktree': '/home/j3w1/worktrees/os/director'},
            'binding': {'down': False, 'runtime': 'rt-dec24', 'count': 62, 'names': names, 'digest': digest},
        }
        row = {
            'id': 'oq-' + '1' * 24, 'kind': 'decision', 'state': 'open', 'decision_origin': 'owner-card',
            'decision': decision, 'question': decisions.confirm_text(decision),
            'options': ['Approve', 'Decline'], 'thread': {'project': 'os', 'task': 'Director', 'route': 'admin'},
            'created_at': 1798200000, 'expires_at': 1798200900,
            'card': {'nonce': 'A' * 22, 'status': 'unsent'}, 'delivery': {},
        }
        text = telegram.Relay._owner_text(row)
        parts = telegram.telegram_parts(text)
        self.assertEqual(len(parts), 1, '62 sessions must fit in one message with a fold-out, never part 1/2')
        self.assertLessEqual(telegram._utf16_len(telegram._TelegramHTML(text).text), 4096)
        self.assertIn('<blockquote expandable><b>Show all 62 names</b>', text)
        self.assertIn('Update Orca.', text)
        self.assertIn('62', text)
        for name in names:
            self.assertIn(html.escape(name), text)
        for forbidden in FORBIDDEN_IN_TELEGRAM:
            self.assertNotIn(forbidden, text)
        buttons = telegram.Relay._owner_buttons(row)
        flat = [btn['text'] for line in buttons for btn in line]
        self.assertIn('DRAINED', flat)
        self.assertIn('Not now', flat)

    def test_100_sessions_overflow_writes_workboard_list_fail_closed_and_serves_all_names(self):
        names = [f'Coordinator os/issue-{1000 + i} (long synthetic title for overflow check {i:03d})'
                 for i in range(1, 101)]
        digest = st.digest({'down': False, 'runtime': 'rt-100', 'invocation': START, 'sessions': names})
        binding = {'down': False, 'runtime': 'rt-100', 'count': 100, 'names': names, 'digest': digest}
        decision = {
            'type': 'confirm',
            'capability': 'dev.orca.maintain',
            'args': {'action': 'restart', 'drain': True},
            'effect': decisions.confirm_row('dev.orca.maintain', {'action': 'restart', 'drain': True})[1],
            'reason': 'Restart Orca.',
            'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir',
                         'terminal': 'term_dir1', 'worktree': '/home/j3w1/worktrees/os/director'},
            'binding': binding,
        }
        ident = 'oq-' + '2' * 24
        row = {
            'id': ident, 'kind': 'decision', 'state': 'open', 'decision_origin': 'owner-card',
            'decision': decision, 'question': decisions.confirm_text(decision),
            'options': ['Approve', 'Decline'], 'thread': {'project': 'os', 'task': 'Director', 'route': 'admin'},
            'created_at': 1798200000, 'expires_at': 1798200900,
            'card': {'nonce': 'B' * 22, 'status': 'unsent'}, 'delivery': {},
        }
        card_id = owner_requests.workboard_card_id(ident)
        self.assertTrue(om.drain_names_need_workboard(row))

        # 1) Fail-closed: if the Workboard list write fails, publish raises and no card may go out.
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = pathlib.Path(tmp) / 'not-a-dir'
            bad_dir.write_text('file')
            with self.assertRaises(OSError):
                om.publish_drain_list(card_id, binding, directory=bad_dir)

        # 2) Succeeds: writes atomically, verifies readback of exact digest and all 100 names,
        #    and renders 1 Telegram message linking to /steps/card-<hash>/names (never part 1/2).
        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = pathlib.Path(tmp)
            om.publish_drain_list(card_id, binding, directory=pub_dir)
            loaded = om.read_drain_list(card_id, directory=pub_dir)
            self.assertEqual(loaded['names'], names)
            self.assertEqual(loaded['digest'], digest)
            self.assertEqual(loaded['count'], 100)

            text = telegram.Relay._owner_text(row)
            self.assertEqual(len(telegram.telegram_parts(text)), 1)
            self.assertLessEqual(telegram._utf16_len(telegram._TelegramHTML(text).text), 4096)
            self.assertIn('All names: Workboard', text)
            self.assertIn(f'/steps/card-{card_id}/names', text)
            self.assertNotIn('Card part', text)
            for forbidden in FORBIDDEN_IN_TELEGRAM:
                self.assertNotIn(forbidden, text)

            # 3) Workboard HTML renderer includes every single one of the 100 names.
            import ce_browser_ui.server as ui_server
            body = ui_server.render_drain_list_html(loaded)
            for name in names:
                self.assertIn(html.escape(name), body)


class TwoPartCardEditBugTests(unittest.TestCase):
    """PoD#2: Three edits of a two-part card send zero extra Telegram messages."""

    def test_three_changes_of_a_two_part_card_send_no_extra_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            long_q = 'Question\n\n' + '\n'.join(f'Line {i}: ' + 'word ' * 16 for i in range(60))
            row = {
                'id': 'oq-' + '3' * 24, 'kind': 'question', 'state': 'open', 'html': False,
                'question': long_q, 'options': ['Yes', 'No'],
                'thread': {'project': 'os', 'task': 'issue-1302', 'route': 'standalone'},
                'created_at': 1798200000, 'expires_at': None,
                'card': {'nonce': 'C' * 22, 'status': 'unsent'}, 'delivery': {},
            }
            # Initial delivery sends 2+ parts.
            parts = telegram.telegram_parts(relay._owner_text(row))
            self.assertGreaterEqual(len(parts), 2)
            sent_ids = relay._send_ce_parts(parts, {'inline_keyboard': relay._owner_buttons(row)}, owner_card=True)
            self.assertEqual(len(sent_ids), len(parts))
            row['card'].update(status='sent', message_id=sent_ids[0], owner=12345,
                               parts={'message_ids': list(sent_ids), 'state': 'sent'})
            initial_sends = sum(1 for m, _ in api.calls if m == 'sendMessage')

            # Three edits across state/view changes must edit in place and send ZERO new messages.
            with patch.object(relay, '_admission', return_value={'ok': True}):
                row['card']['other_options'] = {'pending': True}
                relay._edit_owner_card(row, ('other', 1))
                row['card']['followup'] = {'action': 'q', 'state': 'answered', 'answer_source': {'update_id': 7}}
                relay._edit_owner_card(row, ('q', 2))
                row['card']['followup']['state'] = 'delivered'
                relay._edit_owner_card(row, ('q', 3))

            after_sends = sum(1 for m, _ in api.calls if m == 'sendMessage')
            edits = [p for m, p in api.calls if m == 'editMessageText']
            self.assertEqual(after_sends, initial_sends, 'Edits of a two-part card must never send extra messages')
            self.assertGreaterEqual(len(edits), 3)

    def test_multipart_edit_grows_once_and_shrinks_without_leaving_stale_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            make_q = lambda n: 'Question\n\n' + '\n'.join(f'Line {i}: ' + 'word ' * 16 for i in range(n))
            row = {
                'id': 'oq-' + '4' * 24, 'kind': 'question', 'state': 'open', 'html': False,
                'question': make_q(60), 'options': ['Yes', 'No'],
                'thread': {'project': 'os', 'task': 'issue-1302', 'route': 'standalone'},
                'created_at': 1798200000, 'expires_at': None,
                'card': {'nonce': 'D' * 22, 'status': 'unsent'}, 'delivery': {},
            }
            parts2 = telegram.telegram_parts(relay._owner_text(row))
            self.assertEqual(len(parts2), 2)
            sent_ids = relay._send_ce_parts(parts2, {'inline_keyboard': relay._owner_buttons(row)}, owner_card=True)
            row['card'].update(status='sent', message_id=sent_ids[0], owner=12345,
                               parts={'message_ids': list(sent_ids), 'state': 'sent'})
            sends_before_grow = sum(1 for m, _ in api.calls if m == 'sendMessage')

            # Grow 2 -> 3 parts: part 2 edited in place, part 3 sent ONCE.
            with patch.object(relay, '_admission', return_value={'ok': True}):
                row['question'] = make_q(110)
                parts3 = telegram.telegram_parts(relay._owner_text(row))
                self.assertEqual(len(parts3), 3)
                relay._edit_owner_card(row, ('grow', 1))
                self.assertEqual(sum(1 for m, _ in api.calls if m == 'sendMessage'), sends_before_grow + 1)
                # Another edit at 3 parts sends ZERO new messages.
                relay._edit_owner_card(row, ('grow', 2))
                self.assertEqual(sum(1 for m, _ in api.calls if m == 'sendMessage'), sends_before_grow + 1)

                # Shrink 3 -> 1 part: both stale continuation parts are deleted, zero new sends.
                row['question'] = 'Short updated question.'
                self.assertEqual(len(telegram.telegram_parts(relay._owner_text(row))), 1)
                relay._edit_owner_card(row, ('shrink', 3))
            self.assertEqual(sum(1 for m, _ in api.calls if m == 'sendMessage'), sends_before_grow + 1)
            deleted_ids = [p['message_id'] for m, p in api.calls if m == 'deleteMessage']
            self.assertEqual(len(deleted_ids), 2)
            self.assertIn(sent_ids[1], deleted_ids)
            # Further edit at 1 part deletes nothing more and sends nothing.
            with patch.object(relay, '_admission', return_value={'ok': True}):
                relay._edit_owner_card(row, ('shrink', 4))
            self.assertEqual(len([p for m, p in api.calls if m == 'deleteMessage']), 2)

    def test_a1_6_multipart_growth_persists_across_restart_and_failed_shrink_delete_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            api = _FakeTelegramApi()
            relay = _make_relay(state_dir, api)
            make_q = lambda n: 'Question\n\n' + '\n'.join(f'Line {i}: ' + 'word ' * 16 for i in range(n))
            row = {
                'id': 'oq-' + '5' * 24, 'kind': 'question', 'state': 'open', 'html': False,
                'question': make_q(60), 'options': ['Yes', 'No'],
                'thread': {'project': 'os', 'task': 'issue-1302', 'route': 'standalone'},
                'created_at': 1798200000, 'expires_at': None,
                'card': {'nonce': 'E' * 22, 'status': 'unsent'}, 'delivery': {},
            }
            parts2 = telegram.telegram_parts(relay._owner_text(row))
            sent_ids = relay._send_ce_parts(parts2, {'inline_keyboard': relay._owner_buttons(row)}, owner_card=True)
            row['card'].update(status='sent', message_id=sent_ids[0], owner=12345,
                               parts={'message_ids': list(sent_ids), 'state': 'sent'})
            with patch.object(relay, '_admission', return_value={'ok': True}):
                row['question'] = make_q(110)
                relay._edit_owner_card(row, ('grow', 1))
            sends_after_grow = sum(1 for m, _ in api.calls if m == 'sendMessage')

            # Reload a fresh Relay instance from state_dir (simulating relay restart); card.parts still has 2 IDs,
            # but persisted notices.json has all 3 IDs -> edit sends ZERO duplicate parts.
            relay2 = _make_relay(state_dir, api)
            relay2._load()
            with patch.object(relay2, '_admission', return_value={'ok': True}):
                relay2._edit_owner_card(row, ('grow', 2))
            self.assertEqual(sum(1 for m, _ in api.calls if m == 'sendMessage'), sends_after_grow)

            # Shrink 3 -> 1 when deleteMessage fails transiently: stale IDs are retained and deleted on retry.
            api.delete_fails = True
            with patch.object(relay2, '_admission', return_value={'ok': True}):
                row['question'] = 'Short again.'
                relay2._edit_owner_card(row, ('shrink', 3))
            self.assertEqual(len(relay2._notice_parts[f"owner-card-parts:{row['id']}"]['messages']), 3)
            api.delete_fails = False
            with patch.object(relay2, '_admission', return_value={'ok': True}):
                relay2._edit_owner_card(row, ('shrink', 4))
            self.assertEqual(len(relay2._notice_parts[f"owner-card-parts:{row['id']}"]['messages']), 1)

    def test_a1_6_deleted_or_live_progress_card_never_resends_or_overwrites_on_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            mid = relay._send_ce('🔄 <b>Restarting dev</b>\n\n⏳ Restarting, back by 21:40')['message_id']
            row = {
                'id': 'oq-' + '6' * 24, 'kind': 'decision', 'state': 'delivered', 'answer': 'Approve',
                'decision': {'type': 'confirm', 'capability': 'dev.reboot', 'args': {}},
                'question': 'Reboot dev.', 'options': ['Approve', 'Decline'],
                'thread': {'project': 'os', 'task': 'Director', 'route': 'admin'},
                'created_at': 1798200000, 'expires_at': 1798200900,
                'card': {'nonce': 'F' * 22, 'status': 'sent', 'message_id': mid, 'owner': 12345}, 'delivery': {},
            }
            # 1) Live progress already active: delivered edit must NOT overwrite it back to 'Starting...'.
            edits_before = len([c for c in api.calls if c[0] == 'editMessageText'])
            with patch.object(relay, '_admission', return_value={'ok': True}):
                relay._edit_owner_card(row, ('delivered', 1))
            self.assertEqual(len([c for c in api.calls if c[0] == 'editMessageText']), edits_before)

            # 2) Progress already deleted by recovery: 'message to edit not found' must NOT resend 'Starting...'.
            relay._mark_progress(mid, False)
            sends_before = len([c for c in api.calls if c[0] == 'sendMessage'])

            def api_missing(method, params, timeout=None):
                if method == 'editMessageText':
                    raise telegram.ApiError(400, 'Bad Request: message to edit not found')
                return api(method, params, timeout=timeout)

            relay._api = api_missing
            with patch.object(relay, '_admission', return_value={'ok': True}):
                relay._edit_owner_card(row, ('delivered', 2))
            self.assertEqual(len([c for c in api.calls if c[0] == 'sendMessage']), sends_before)

    def test_a1_7_workboard_drain_list_route_csp_hash_and_cross_site_refusal(self):
        import ce_browser_ui.server as ui_server
        import ce_browser_ui.web as ui_web

        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = pathlib.Path(tmp)
            card_id = 'a' * 64
            names = ['Director', 'os lead']
            binding = {'down': False, 'runtime': 'rt-csp', 'count': 2, 'names': names, 'digest': 'sha256:' + '1' * 64}
            om.publish_drain_list(card_id, binding, directory=pub_dir)

            app = object.__new__(ui_server.App)
            app.instance = ui_server.instances.MAIN
            app.sessions = Mock()
            app.sessions.find.return_value = object()
            app.only = Mock()
            app.may_start_session = Mock(return_value=False)

            class _FakeReq:
                def __init__(self, sec_fetch_site):
                    self.method = 'GET'
                    self.path = f'/steps/card-{card_id}/names'
                    self.origin = 'https://dev.example.com'
                    self._headers = {'sec-fetch-site': sec_fetch_site}

                def header(self, name):
                    return self._headers.get(name.lower(), '')

            settings = {'origin': 'https://dev.example.com'}
            # 1) Cross-site request with existing session cookie and may_start_session=False -> 403!
            with self.assertRaises(ui_web.HTTPError) as ctx:
                asyncio.run(app.route(_FakeReq('cross-site'), Mock(), settings, 'j3w1'))
            self.assertEqual(ctx.exception.status, 403)

            # 2) Same-origin request -> 200 with CSP style-src containing the exact inline <style> sha256 hash!
            sent_capture = {}

            async def fake_send(writer, status, headers, body, head_only=False):
                sent_capture.update(status=status, headers=dict(headers), body=body.decode('utf-8'))

            with (patch.object(om, 'DRAIN_LIST_DIR', pub_dir),
                  patch.object(ui_web, 'send', side_effect=fake_send)):
                rc = asyncio.run(app.route(_FakeReq('same-origin'), Mock(), settings, 'j3w1'))
            self.assertEqual(rc, 200)
            csp = sent_capture['headers']['Content-Security-Policy']
            self.assertIn(ui_server._DRAIN_LIST_STYLE_HASH, csp)
            self.assertIn('Director', sent_capture['body'])
            self.assertIn('a terminal opened in the last moment before the stop may also end', sent_capture['body'])

    def test_notice_delete_refuses_cards_results_answered_foreign_unknown_and_second_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            open_card = relay._send_ce(
                '🔄 <b>Restart Orca?</b>\n\nEverything comes back by itself.',
                markup={'inline_keyboard': [[{'text': 'DRAINED', 'callback_data': 'x:0'}]]},
            )['message_id']
            answered_card = relay._send_ce('ℹ️ <b>Not now</b>\n\nNothing ran.')['message_id']
            progress_mid = relay._send_ce('🔄 <b>Updating dev</b>\n\n⏳ Restarting')['message_id']
            result_mid = relay._send_ce('✅ <b>dev is updated</b>\n\nAll 2 seats are back.')['message_id']

            # Refusal cases:
            bad_cases = [
                ('open card', {'message_id': open_card, 'result_message_id': result_mid}),
                ('result message', {'message_id': result_mid, 'result_message_id': answered_card}),
                ('answered non-progress card', {'message_id': answered_card, 'result_message_id': result_mid}),
                ('foreign / unknown id', {'message_id': 999999, 'result_message_id': result_mid}),
                ('unknown result id', {'message_id': progress_mid, 'result_message_id': 888888}),
                ('result equals progress', {'message_id': progress_mid, 'result_message_id': progress_mid}),
                ('result is progress', {'message_id': progress_mid, 'result_message_id': progress_mid}),
            ]
            for label, payload in bad_cases:
                with self.subTest(label=label):
                    rep = relay.control_request({'v': 1, 'op': 'notice.delete', **payload})
                    self.assertFalse(rep['ok'], f'{label} must be refused: {rep}')
            self.assertEqual([p for m, p in api.calls if m == 'deleteMessage'], [])

            # Valid delete succeeds once, and a second call for the same progress message is refused.
            ok_rep = relay.control_request({'v': 1, 'op': 'notice.delete',
                                            'message_id': progress_mid, 'result_message_id': result_mid})
            self.assertTrue(ok_rep['ok'])
            self.assertEqual([p['message_id'] for m, p in api.calls if m == 'deleteMessage'], [progress_mid])
            second = relay.control_request({'v': 1, 'op': 'notice.delete',
                                            'message_id': progress_mid, 'result_message_id': result_mid})
            self.assertFalse(second['ok'], 'second delete call for the same progress message must be refused')


class ProgressAndOneResultLifecycleTests(unittest.TestCase):
    """R2, R3, Tests 2-4, 6, 8: progress edit in place, new result with sound, delete progress, crash safety."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = pathlib.Path(temp.name)
        self.store = st.Store(base / 'admin', anchor=base / 'anchor')
        self.store.init()
        self.boot = self.enterContext(patch.object(restart.st, 'boot_id', return_value='boot-1302'))

    def test_result_sends_with_sound_saves_id_then_deletes_progress_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            # Send initial card/progress message so relay owns it.
            card_msg = relay._send_ce('🔄 <b>Updating dev</b>\n\n✅ Everything saved\n⏳ Restarting, back by 21:40')
            progress_mid = card_msg['message_id']

            # Progress edit uses editMessageText (silent) on the same message.
            edit_reply = relay.control_request({
                'v': 1, 'op': 'notice.edit', 'message_id': progress_mid,
                'text_html': '🔄 <b>Updating dev</b>\n\n✅ Everything saved\n✅ Packages updated\n⏳ Restarting, back by 21:40\n\nNothing by then? The machine did not start.',
            })
            self.assertTrue(edit_reply['ok'])

            # Store progress message id & pre-stop seats before recovery runs.
            om.record_restart_progress(self.store, message_id=progress_mid, action='update',
                                       started_at=1798200000.0, pre_stop_seats=['Director', 'os lead'])

            order = []
            orig_control = relay.control_request

            def traced_relay(req):
                order.append(req['op'])
                return orig_control(req)

            out = {
                'status': 'completed',
                'resumed': [_role_resumed('director', handle='term_d1'),
                            _role_resumed('lead', 'os', handle='term_l1')],
                'owed': [],
                'analysts': {'ok': True, 'items': [], 'errors': []},
                'coordinators': {'ok': True, 'items': [], 'errors': []},
            }
            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', pathlib.Path(tmp) / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=traced_relay)):
                ok = restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False,
                    sleep=lambda _: None,
                    clock=lambda: 100.0,
                    wall_clock=lambda: 1798200660.0,
                )
            self.assertTrue(ok)
            self.assertEqual(order, ['notice.send', 'notice.delete'])
            sends = [p for m, p in api.calls if m == 'sendMessage']
            deletes = [p for m, p in api.calls if m == 'deleteMessage']
            # Second sendMessage is the result (with sound: no disable_notification=True).
            self.assertEqual(len(sends), 2)
            self.assertFalse(sends[-1].get('disable_notification', False))
            self.assertIn('✅ <b>dev is updated</b>', sends[-1]['text'])
            self.assertIn('All 2 seats are back. It took 11 minutes.', sends[-1]['text'])
            self.assertEqual(len(deletes), 1)
            self.assertEqual(deletes[0]['message_id'], progress_mid)
            saved = restart.start_result(self.store, START)
            self.assertEqual(saved['result_message_id'], 102)
            self.assertTrue(saved['progress_deleted'])

    def test_killed_after_result_sent_and_before_progress_deleted_sends_no_second_result_and_deletes_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi(delete_fails=True)
            relay = _make_relay(pathlib.Path(tmp), api)
            progress_mid = relay._send_ce('🔄 <b>Updating dev</b>\n\n⏳ Restarting')['message_id']
            om.record_restart_progress(self.store, message_id=progress_mid, action='update',
                                       started_at=1798200000.0, pre_stop_seats=['Director'])
            out = {
                'status': 'completed',
                'resumed': [_role_resumed('director', handle='term_d1')],
                'owed': [],
                'analysts': {'ok': True, 'items': [], 'errors': []},
                'coordinators': {'ok': True, 'items': [], 'errors': []},
            }
            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', pathlib.Path(tmp) / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=relay.control_request)):
                ok_first = restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False, sleep=lambda _: None,
                    clock=lambda: 100.0, wall_clock=lambda: 1798200120.0,
                )
                # A failed delete is NOT an error for the recovery, while scheduling the next pass to finish deletion.
                self.assertTrue(ok_first)
                saved = restart.start_result(self.store, START)
                self.assertEqual(saved['errors'], [])
                self.assertTrue(saved['result_message_id'])
                self.assertFalse(saved['progress_deleted'])
                self.assertTrue(saved['again'])
                sends_after_first = sum(1 for m, _ in api.calls if m == 'sendMessage')

                # Next pass after delete recovers: NO second result, and progress message is deleted.
                api.delete_fails = False
                ok_second = restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False, sleep=lambda _: None,
                    clock=lambda: 200.0, wall_clock=lambda: 1798200180.0,
                )
            self.assertTrue(ok_second)
            self.assertEqual(sum(1 for m, _ in api.calls if m == 'sendMessage'), sends_after_first)
            self.assertTrue(restart.start_result(self.store, START)['progress_deleted'])
            self.assertEqual(sum(1 for m, p in api.calls if m == 'deleteMessage' and p['message_id'] == progress_mid), 2)

    def test_result_cannot_be_sent_keeps_progress_message_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi(send_fails=False)
            relay = _make_relay(pathlib.Path(tmp), api)
            progress_mid = relay._send_ce('🔄 <b>Updating dev</b>\n\n⏳ Restarting')['message_id']
            om.record_restart_progress(self.store, message_id=progress_mid, action='update',
                                       started_at=1798200000.0, pre_stop_seats=['Director'])
            out = {
                'status': 'completed',
                'resumed': [_role_resumed('director', handle='term_d1')],
                'owed': [],
                'analysts': {'ok': True, 'items': [], 'errors': []},
                'coordinators': {'ok': True, 'items': [], 'errors': []},
            }
            api.send_fails = True
            now = [1798200100.0]

            def advance(s):
                now[0] += s

            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', pathlib.Path(tmp) / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=relay.control_request)):
                restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False, sleep=advance, clock=lambda: now[0],
                )
                # Progress message was NEVER deleted while result failed to send.
                self.assertEqual([p for m, p in api.calls if m == 'deleteMessage'], [])
                self.assertTrue(restart.start_result(self.store, START)['again'])

                # Now Telegram recovers: retry sends the result and deletes progress.
                api.send_fails = False
                restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False, sleep=advance, clock=lambda: now[0],
                )
            self.assertEqual(len([p for m, p in api.calls if m == 'deleteMessage']), 1)
            self.assertTrue(restart.start_result(self.store, START)['progress_deleted'])

    def test_tick_only_when_every_prestop_seat_is_back_and_closed_plans_never_count_missing(self):
        # 1) All pre-stop seats back + a closed plan in items -> still green tick!
        summary_ok = {
            'ok': True,
            'roles': {'ok': True, 'items': [_seat('Director'), _seat('Lead os')], 'errors': []},
            'analysts': {'ok': True, 'items': [_seat('Analyst old-plan', status='closed', code='plan_closed')], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        txt_ok = om.format_owner_restart_result(summary_ok, action='update', elapsed_minutes=11,
                                                pre_stop_seats=['Director', 'Lead os'])
        self.assertTrue(txt_ok.startswith('✅ <b>dev is updated</b>'))
        self.assertIn('All 2 seats are back. It took 11 minutes.', txt_ok)

        # 2) Unproved seat (missing fenced/associated) MUST NOT get a green tick.
        summary_unfenced = {
            'ok': True,
            'roles': {'ok': True, 'items': [{'label': 'Director', 'status': 'back', 'code': 'resumed', 'fenced': False, 'associated': True}], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        txt_unfenced = om.format_owner_restart_result(summary_unfenced, action='update', pre_stop_seats=['Director'])
        self.assertFalse(txt_unfenced.startswith('✅'))
        self.assertTrue(txt_unfenced.startswith('⚠️ <b>'))

        # 3) Dec 24 replay: 0 seats back -> NO tick!
        summary_none = {
            'ok': False,
            'roles': {'ok': True, 'items': [_seat('Director', status='held', code='not_running'),
                                            _seat('os lead', status='held', code='not_running')], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        txt_miss = om.format_owner_restart_result(summary_none, action='update',
                                                  pre_stop_seats=['Director', 'os lead'])
        self.assertFalse(txt_miss.startswith('✅'))
        self.assertTrue(txt_miss.startswith('⚠️ <b>'))
        self.assertIn('2 seats are missing', txt_miss)
        self.assertIn('The dev lead is repairing them.', txt_miss)
        self.assertNotIn('not proved back', txt_miss)
        self.assertEqual(txt_miss, '⚠️ <b>dev is updated, 2 missing</b>\n\n2 seats are missing. The dev lead is repairing them.')
        for forbidden in FORBIDDEN_IN_TELEGRAM:
            self.assertNotIn(forbidden, txt_miss)

        # 4) Round 2 Dec 25 22:17 reboot shape: 11 back, 16 held where 10 are finished/old records not pre-stop
        #    and 6 are truly missing pre-stop seats -> result says 6 missing, NEVER 16!
        pre_stop_17 = ['Director', *[f'Seat {i}' for i in range(1, 17)]]
        back_11 = [_seat(label) for label in pre_stop_17[:11]]
        missing_6 = [_seat(label, status='held', code='not_running') for label in pre_stop_17[11:]]
        stale_10 = [_seat(f'Finished Analyst {i}', status='held', code='plan_closed') for i in range(1, 6)] + [
            _seat(f'Old Record {i}', status='held', code='not_running') for i in range(1, 6)
        ]
        summary_r2 = {
            'ok': False,
            'roles': {'ok': True, 'items': back_11, 'errors': []},
            'analysts': {'ok': False, 'items': stale_10, 'errors': []},
            'coordinators': {'ok': False, 'items': missing_6, 'errors': []},
        }
        txt_r2 = om.format_owner_restart_result(summary_r2, action='reboot', pre_stop_seats=pre_stop_17)
        self.assertFalse(txt_r2.startswith('✅'))
        self.assertIn('6 missing', txt_r2)
        self.assertNotIn('16 missing', txt_r2)

        # 5) Pre-stop seats known, but recovery returned zero items -> NEVER empty and NEVER ticks!
        empty_summary = {
            'ok': True,
            'roles': {'ok': True, 'items': [], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        txt_empty = om.format_owner_restart_result(empty_summary, action='reboot',
                                                   pre_stop_seats=['Director', 'pod lead'])
        self.assertFalse(txt_empty.startswith('✅'))
        self.assertIn('2 seats are missing', txt_empty)
        self.assertNotIn('not proved back', txt_empty)

        # 6) a1.4: nativeChatResumeWorkOnRestart enabled (itself=True) -> NEVER ticks or claims 0 seats!
        self_resume_summary = {
            'ok': True,
            'orca_self_resume': True,
            'note': 'Orca setting nativeChatResumeWorkOnRestart is on, so OS started nothing.',
            'roles': {'ok': True, 'items': [], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        txt_self = om.format_owner_restart_result(self_resume_summary, action='restart')
        self.assertFalse(txt_self.startswith('✅'))
        self.assertNotIn('No seats were running', txt_self)
        self.assertIn('Orca is set to restore seats itself', txt_self)

        # 7) a1.4: 0 pre-stop seats on a real update/reboot emits verb result (never empty string).
        for act, expected_head in (('update', '✅ <b>dev is updated</b>'), ('reboot', '✅ <b>dev is back</b>')):
            txt_zero = om.format_owner_restart_result(empty_summary, action=act, pre_stop_seats=[])
            self.assertTrue(txt_zero.startswith(expected_head), txt_zero)
            self.assertIn('No seats were running before the stop.', txt_zero)

        # 8) a1.4: duplicate seen on try 1 and cleared on try 2 (saw_duplicate / note) -> NEVER ticks!
        dup_cleared = {
            'ok': True,
            'saw_duplicate': True,
            'note': 'Director: Process 400 still belongs to it.',
            'roles': {'ok': True, 'items': [_seat('Director')], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        txt_dup = om.format_owner_restart_result(dup_cleared, action='restart', pre_stop_seats=['Director'])
        self.assertFalse(txt_dup.startswith('✅'))
        self.assertIn('seen twice', txt_dup)

    def test_a1_5_definite_delete_refusal_clears_progress_and_stops_retrying(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            # An untracked message ID produces a definite client refusal from notice.delete.
            untracked_mid = relay._send_ce('ℹ️ <b>Already gone</b>')['message_id']
            om.record_restart_progress(self.store, message_id=untracked_mid, action='reboot',
                                       started_at=1798200000.0, pre_stop_seats=['Director'])
            out = {
                'status': 'completed',
                'resumed': [_role_resumed('director', handle='term_d1')],
                'owed': [],
                'analysts': {'ok': True, 'items': [], 'errors': []},
                'coordinators': {'ok': True, 'items': [], 'errors': []},
            }
            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', pathlib.Path(tmp) / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=relay.control_request)):
                ok = restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False, sleep=lambda _: None,
                    clock=lambda: 100.0, wall_clock=lambda: 1798200120.0,
                )
            self.assertTrue(ok)
            saved = restart.start_result(self.store, START)
            self.assertTrue(saved['progress_deleted'])
            self.assertFalse(saved['again'])
            self.assertNotIn('restart_progress', self.store.state())

    def test_later_seat_change_mails_director_only_for_prestop_seats_never_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeTelegramApi()
            relay = _make_relay(pathlib.Path(tmp), api)
            progress_mid = relay._send_ce('🔄 <b>Restarting Orca</b>\n\n⏳ Restarting')['message_id']
            # a1.3: Pass 1 deletes progress_mid AND pops restart_progress; pre_stop_seats must still be carried!
            om.record_restart_progress(self.store, message_id=progress_mid, action='restart',
                                       started_at=1798200000.0, pre_stop_seats=['Director', 'pod lead'])
            tg_sent = []
            director_mails = []

            def fake_notify(store, reference, summary):
                tg_sent.append(summary)
                res_mid = relay._send_ce('⚠️ <b>Orca is restarted, 1 seat is missing</b>\n\nThe dev lead is repairing them.')['message_id']
                return {'state': 'sent', 'message_id': res_mid}

            def fake_mail(store, subject, body, retry_key):
                director_mails.append((subject, body, retry_key))
                return True

            held_lead = {'status': 'completed',
                         'resumed': [_role_resumed('director', handle='term_d1')],
                         'owed': [_role_owed('lead', 'pod', code='seat_mid_turn', waiting=True)],
                         'analysts': {'ok': True, 'items': [], 'errors': []},
                         'coordinators': {'ok': True, 'items': [], 'errors': []}}
            new_coord_only = {'status': 'completed',
                              'resumed': held_lead['resumed'],
                              'owed': held_lead['owed'],
                              'analysts': held_lead['analysts'],
                              'coordinators': {'ok': True, 'items': [_seat('Coordinator new/issue-999', handle='term_c99')], 'errors': []}}
            lead_back = {'status': 'completed',
                         'resumed': [_role_resumed('director', handle='term_d1'), _role_resumed('lead', 'pod', handle='term_lp1')],
                         'owed': [],
                         'analysts': {'ok': True, 'items': [], 'errors': []},
                         'coordinators': new_coord_only['coordinators']}

            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', pathlib.Path(tmp) / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=relay.control_request),
                  patch.object(restart, '_mail_director_change', side_effect=fake_mail)):
                # Pass 1: sends 1 Telegram result, deletes progress_mid, pops restart_progress, 1 initial Director mail.
                restart.return_seats(self.store, START, attempt=lambda *a, **kw: held_lead,
                                     setting=lambda: False, notify=fake_notify, sleep=lambda _: None, clock=lambda: 100.0)
                self.assertEqual((len(tg_sent), len(director_mails)), (1, 1))
                self.assertNotIn('restart_progress', self.store.state())
                self.assertEqual(restart.start_result(self.store, START)['pre_stop_seats'], ['Director', 'pod lead'])
                # Pass 2: a brand-new coordinator (not pre-stop) appears -> 0 extra Telegram, 0 extra Director mails.
                restart.return_seats(self.store, START, attempt=lambda *a, **kw: new_coord_only,
                                     setting=lambda: False, notify=fake_notify, sleep=lambda _: None, clock=lambda: 200.0)
                self.assertEqual((len(tg_sent), len(director_mails)), (1, 1))
                # Pass 3: pod lead (pre-stop) comes back -> 0 extra Telegram, 1 Director update mail!
                restart.return_seats(self.store, START, attempt=lambda *a, **kw: lead_back,
                                     setting=lambda: False, notify=fake_notify, sleep=lambda _: None, clock=lambda: 300.0)
                self.assertEqual((len(tg_sent), len(director_mails)), (1, 2))
                self.assertIn('pod lead', director_mails[1][1])
                # Pass 4: unchanged -> 0 extra Director mails.
                restart.return_seats(self.store, START, attempt=lambda *a, **kw: lead_back,
                                     setting=lambda: False, notify=fake_notify, sleep=lambda _: None, clock=lambda: 400.0)
                self.assertEqual((len(tg_sent), len(director_mails)), (1, 2))

    def test_no_duplicate_delivered_announcement_for_succeeded_update_restart_reboot_but_failures_always_tell_j3w1(self):
        # Actions that restart Orca suppress duplicate Delivered announcement on success, never on failure/unknown.
        for cap_id, args in (('dev.orca.maintain', {'action': 'update', 'drain': True, 'target': 'latest'}),
                             ('dev.orca.maintain', {'action': 'restart', 'drain': False}),
                             ('dev.reboot', {})):
            base = {'id': 'op-1234567890ab', 'capability': cap_id, 'args': args,
                    'initiator': {'kind': 'owner-card'}, 'notices': True, 'verdict': 'done'}
            self.assertIsNone(adm.announcement(dict(base, state='succeeded')),
                              f'{cap_id} {args} succeeded must not send a separate Delivered message')
            self.assertIsNotNone(adm.announcement(dict(base, state='failed', verdict='package failed')),
                                 f'{cap_id} failed MUST still alert j3w1')
            self.assertIsNotNone(adm.announcement(dict(base, state='unknown', verdict=None)),
                                 f'{cap_id} unknown MUST still alert j3w1')
        # a1.1 & a2.2: Actions that keep Orca running (including update when already current) MUST keep their announcement!
        for cap_id, args, extra in (
            ('dev.system.maintain', {}, {}),
            ('dev.orca.maintain', {'action': 'drain'}, {}),
            ('dev.orca.maintain', {'action': 'resume'}, {}),
            ('dev.orca.maintain', {'action': 'update', 'drain': True, 'target': 'latest'},
             {'steps': [{'state': 'succeeded', 'native': {'action': 'current', 'version': '1.5.0'}}]}),
        ):
            base = {'id': 'op-1234567890ab', 'capability': cap_id, 'args': args,
                    'initiator': {'kind': 'owner-card'}, 'notices': True, 'verdict': 'done', **extra}
            self.assertIsNotNone(adm.announcement(dict(base, state='succeeded')),
                                 f'{cap_id} {args} does not restart Orca and MUST keep its completion notice')

        # If an interrupted earlier update rolled back first (restarting Orca) before seeing 'current', keep suppression.
        rollback_current = {
            'id': 'op-1234567890ab', 'capability': 'dev.orca.maintain',
            'args': {'action': 'update', 'drain': True, 'target': 'latest'},
            'initiator': {'kind': 'owner-card'}, 'notices': True, 'verdict': 'done', 'state': 'succeeded',
            'steps': [{'state': 'succeeded', 'native': {'action': 'current', 'version': '1.5.0', 'recovered_first': True}}],
        }
        self.assertIsNone(adm.announcement(rollback_current))

    def test_a2_2_already_current_update_clears_restart_progress(self):
        op = self.store.create({
            'capability': 'dev.orca.maintain', 'args': {'action': 'update', 'target': 'latest'},
            'initiator': {'kind': 'owner-card', 'peer': 'owner'}, 'source': {'kind': 'owner-card', 'id': 'oq-' + '9' * 24},
            'client_ref': 'card:oq-' + '9' * 24, 'epoch': 1, 'plan_digest': 'sha256:' + '1' * 64,
            'plan': {'facts': {'action': 'update', 'target': 'latest'}},
        })
        op_id = op['id']
        for st_name in ('planned', 'starting', 'running'):
            self.store.update(op_id, lambda o, s=st_name: o.update(state=s))
        om.record_restart_progress(self.store, message_id=777, action='update', op_id=op_id)
        step = {'op': op_id, 'n': 1, 'capability': 'dev.orca.maintain',
                'args': {'action': 'update', 'target': 'latest'}, 'plan_digest': op['plan_digest'],
                'facts': {'action': 'update', 'target': 'latest'}}
        with (patch.object(om, 'interrupted', return_value=False),
              patch.object(om, 'already', return_value='1.5.0'),
              patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            res = om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertEqual(res['native'], {'action': 'current', 'version': '1.5.0'})
        self.assertNotIn('restart_progress', self.store.state())

    def test_a1_3_pre_stop_seat_labels_reads_running_roles_live_pod_coordinators_and_open_analysts(self):
        import ce_coordinator_launch as launch
        import ce_pod_reads
        import ce_roles_thin as rt
        import ce_seat_report as sr
        from ce_admin_fam_pod import Native

        self.assertEqual(om.pre_stop_seat_labels(self.store, drain_binding={'down': False, 'count': 0}), [])
        fake_rows = [
            {'role': 'director', 'project': 'os', 'state': 'running'},
            {'role': 'lead', 'project': 'pod', 'state': 'running'},
            {'role': 'lead', 'project': 'old-repo', 'state': 'retired'},
            {'role': 'lead', 'project': 'parked-repo', 'state': 'parked'},
        ]
        inspected_ok = {'ok': True, 'code': None, 'detail': None, 'rows': fake_rows, 'errors': []}
        analysts_wt = str(launch.analysts_root())
        proj_uuid = '11111111-1111-1111-1111-111111111111'
        # Native.pod_objectives() returns ce_pod_reads.Row objects for open objectives only (no 'state' field).
        fake_objectives = [
            # Multi-objective live Run -> collapsed to one seat via _coordinator_home
            ce_pod_reads.Row(objective='issue-1302', repository='j3w1/os', worktree='/wt/1302', run='run_live1'),
            ce_pod_reads.Row(objective='issue-1304', repository='j3w1/os', worktree='/wt/1302', run='run_live1'),
            # Ended Run waiting for release/drop -> omitted (matches _recover_coordinator returning False)
            ce_pod_reads.Row(objective='issue-ended', repository='j3w1/os', worktree='/wt/ended', run='run_ended1'),
            # Missing Run (run_not_found) -> included (recovery emits a held item)
            ce_pod_reads.Row(objective='issue-lost', repository='j3w1/os', worktree='/wt/lost', run='run_gone1'),
            # Folder Analyst objectives
            ce_pod_reads.Row(objective='obj-open-plan', repository=f'folder-{proj_uuid}', worktree=analysts_wt),
            ce_pod_reads.Row(objective='obj-plan-closed', repository=f'folder-{proj_uuid}', worktree=analysts_wt),
        ]
        # Real .analyst records have NO 'state' key; closure comes from analyst_plan_closed() & Pod open objective rows.
        fake_analysts = [
            {'studied_repo': 'os', 'task_slug': 'restart-plan',
             'objective': 'obj-open-plan', 'analysts_project_id': proj_uuid},
            {'studied_repo': 'os', 'task_slug': 'closed-plan-md',
             'objective': 'obj-plan-closed', 'analysts_project_id': proj_uuid},
            {'studied_repo': 'os', 'task_slug': 'closed-pod-obj',
             'objective': 'obj-pod-closed', 'analysts_project_id': proj_uuid},
        ]
        run_states = {
            'run_live1': {'state': 'live', 'code': None, 'runtime': 'rt-1', 'coordinator_handle': 'term_live1'},
            'run_ended1': {'state': 'ended', 'code': 'run_ended', 'runtime': 'rt-1', 'coordinator_handle': None},
            'run_gone1': {'state': 'ended', 'code': 'run_not_found', 'runtime': 'rt-1', 'coordinator_handle': None},
        }
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value=inspected_ok),
              patch.object(Native, 'pod_objectives', return_value=fake_objectives),
              patch.object(sr, '_read_run', side_effect=lambda g, rid, exp, cache: run_states[rid]),
              patch.object(launch, '_coordinator_home', side_effect=lambda jobs, rid, h: (jobs[0], jobs[0].worktree)),
              patch.object(launch, 'scan_folder_analyst_records', return_value={'ok': True, 'records': fake_analysts}),
              patch.object(launch, 'analyst_plan_closed', side_effect=lambda rec: rec['task_slug'] == 'closed-plan-md')):
            labels = om.pre_stop_seat_labels(self.store)
        self.assertEqual(labels, [
            'Director',
            'analyst os/restart-plan',
            'coordinator os/issue-1302',
            'coordinator os/issue-lost',
            'pod lead',
        ])
        # same_seat sibling matching in format_owner_restart_result() and _pre_stop_snapshot():
        same_seat_summary = {
            'ok': True,
            'roles': {'items': [{'label': 'Director', 'status': 'back', 'fenced': True, 'associated': True}]},
            'coordinators': {'items': [{
                'label': 'coordinator os/issue-1304',
                'same_seat': ['issue-1302'],
                'status': 'back', 'fenced': True, 'associated': True,
            }]},
        }
        res_html = om.format_owner_restart_result(
            same_seat_summary, action='restart', elapsed_minutes=2,
            pre_stop_seats=['Director', 'coordinator os/issue-1302'],
        )
        self.assertIn('✅ <b>Orca is restarted</b>', res_html)
        self.assertIn('All 2 seats are back.', res_html)
        import ce_orca_resume
        snap = restart._pre_stop_snapshot(
            ce_orca_resume.recovery_items(same_seat_summary), ['Director', 'coordinator os/issue-1302']
        )
        self.assertEqual(len(snap), 2)
        # Corrupt roles, unreadable Pod rows, unreadable Orca runs, or unreadable analyst records must fail safe to None.
        with patch.object(rt.RoleRecords, 'inspect_rows', return_value={'ok': False, 'rows': [], 'errors': [{'code': 'bad'}]}):
            self.assertIsNone(om.pre_stop_seat_labels(self.store))
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value=inspected_ok),
              patch.object(Native, 'pod_objectives', side_effect=OSError('pod unreachable'))):
            self.assertIsNone(om.pre_stop_seat_labels(self.store))
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value=inspected_ok),
              patch.object(Native, 'pod_objectives', return_value=[
                  *fake_objectives,
                  ce_pod_reads.Row(objective='issue-bad', repository='j3w1--os', problem='log_unreadable'),
              ])):
            self.assertIsNone(om.pre_stop_seat_labels(self.store))
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value=inspected_ok),
              patch.object(Native, 'pod_objectives', return_value=fake_objectives),
              patch.object(sr, '_read_run', return_value={'state': 'unreadable', 'code': 'orca_unavailable'})):
            self.assertIsNone(om.pre_stop_seat_labels(self.store))
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value=inspected_ok),
              patch.object(Native, 'pod_objectives', return_value=fake_objectives),
              patch.object(sr, '_read_run', side_effect=lambda g, rid, exp, cache: run_states[rid]),
              patch.object(launch, '_coordinator_home', side_effect=lambda jobs, rid, h: (jobs[0], jobs[0].worktree)),
              patch.object(launch, 'scan_folder_analyst_records', return_value={'ok': False, 'records': []})):
            self.assertIsNone(om.pre_stop_seat_labels(self.store))

    def test_a3_2_and_a3_3_admit_card_records_restart_progress_before_start_and_skips_duplicates(self):
        import ce_admin as adm

        admin = adm.Admin(store=self.store, registered=['os'], wall=lambda: 1700000000.0)
        cap = adm.caps.get('dev.reboot')
        card = {
            'id': 'oq-' + '7' * 24, 'kind': 'confirm', 'state': 'answered', 'answer': 'Approve', 'epoch': 1,
            'card': {'message_id': 919}, 'answer_source': {'update_id': 42}, 'decision': {},
        }
        source = {'kind': 'owner-card', 'id': card['id'], 'update_id': 42, 'message_id': 919}
        who = {'kind': 'owner-card', 'peer': 'owner', 'unit': None, 'scope': None}
        seen_in_start = []

        def fake_start(op, c_cap, ephemeral=None, **kw):
            # restart_progress MUST already be persisted BEFORE _start launches the background unit!
            rp = self.store.state().get('restart_progress')
            seen_in_start.append(rp)
            return {'op': admin.view(op), 'run': 'started'}

        def before_start(admitted_op):
            om.record_restart_progress(
                self.store, message_id=919, action='reboot', started_at=1700000000.0,
                pre_stop_seats=['Director', 'pod lead'], op_id=admitted_op['id'],
            )

        with (patch.object(admin, 'card_guard', return_value=None),
              patch.object(admin, '_notice', side_effect=lambda op, c_cap: op),
              patch.object(admin, '_start', side_effect=fake_start),
              patch.object(admin, 'plan', return_value={'facts': {}})):
            reply1 = admin._admit(cap, {}, who, source, 'card:' + card['id'], card=card, before_start=before_start)
            self.assertEqual(len(seen_in_start), 1)
            self.assertIsInstance(seen_in_start[0], dict)
            self.assertEqual(seen_in_start[0]['message_id'], 919)
            self.assertEqual(seen_in_start[0]['op'], reply1['op']['id'])
            self.assertEqual(seen_in_start[0]['pre_stop_seats'], ['Director', 'pod lead'])

            # Already-current settled update clears restart_progress via announce() and duplicate retry does NOT rewrite it
            op_id = reply1['op']['id']
            for st_name in ('starting', 'running'):
                self.store.update(op_id, lambda o, s=st_name: o.update(state=s))
            self.store.update(op_id, lambda o: o.update(state='failed', verdict='reboot refused'))
            with patch.object(admin, 'relay', return_value={'ok': True, 'message_id': 920}):
                admin.announce(self.store.read(op_id))
            self.assertNotIn('restart_progress', self.store.state())

            # Duplicate retry on a settled already-current update MUST NOT call before_start or rewrite restart_progress
            cur_card = {
                'id': 'oq-' + '5' * 24, 'kind': 'confirm', 'state': 'answered', 'answer': 'Approve', 'epoch': 1,
                'card': {'message_id': 922}, 'answer_source': {'update_id': 43}, 'decision': {},
            }
            cur_source = {'kind': 'owner-card', 'id': cur_card['id'], 'update_id': 43, 'message_id': 922}
            cur_cap = adm.caps.get('dev.orca.maintain')
            cur_args = {'action': 'update', 'target': 'latest'}
            reply_cur = admin._admit(cur_cap, cur_args, who, cur_source, 'card:' + cur_card['id'],
                                     card=cur_card, before_start=before_start)
            op_cur_id = reply_cur['op']['id']
            for st_name in ('starting', 'running'):
                self.store.update(op_cur_id, lambda o, s=st_name: o.update(state=s))
            self.store.update(op_cur_id, lambda o: o.update(
                state='succeeded', verdict='already current',
                steps=[{'state': 'succeeded', 'native': {'action': 'current', 'version': '1.5.0'}}],
            ))
            with patch.object(admin, 'relay', return_value={'ok': True, 'message_id': 923}):
                admin.announce(self.store.read(op_cur_id))
            self.assertNotIn('restart_progress', self.store.state())
            reply2 = admin._admit(cur_cap, cur_args, who, cur_source, 'card:' + cur_card['id'],
                                  card=cur_card, before_start=before_start)
            self.assertTrue(reply2.get('duplicate'), f'expected duplicate reply, got: {reply2}')
            self.assertNotIn('restart_progress', self.store.state())

        # Also verify _not_started clears restart_progress for an untouched planned op
        op2 = self.store.create({
            'capability': 'dev.reboot', 'args': {}, 'initiator': who,
            'source': source, 'client_ref': 'card:oq-' + '6' * 24, 'epoch': 1,
            'plan_digest': 'sha256:' + '3' * 64, 'plan': {'facts': {}},
        })
        self.store.update(op2['id'], lambda o: o.update(state='planned'))
        om.record_restart_progress(self.store, message_id=921, action='reboot', op_id=op2['id'])
        self.assertTrue(admin._not_started(self.store.read(op2['id']), adm.Refusal('refused', 'not allowed')))
        self.assertNotIn('restart_progress', self.store.state())

    def test_a3_4_maintain_step_clears_restart_progress_on_all_pre_stop_failure_exits(self):
        import time
        from ce_admin_exec import StepError

        def make_op_and_step(args, *, drain_digest=None):
            facts = dict(args)
            extra = {}
            if drain_digest:
                facts['drain_digest'] = drain_digest
                extra['drain_card'] = {'id': 'oq-' + '8' * 24, 'binding': {'digest': drain_digest}}
            op = self.store.create({
                'capability': 'dev.orca.maintain', 'args': args,
                'initiator': {'kind': 'owner-card', 'peer': 'owner'},
                'source': {'kind': 'owner-card', 'id': 'oq-' + '8' * 24},
                'client_ref': 'card:' + str(time.time_ns()), 'epoch': 1,
                'plan_digest': 'sha256:' + '2' * 64, 'plan': {'facts': facts}, **extra,
            })
            op_id = op['id']
            for st_name in ('planned', 'starting', 'running'):
                self.store.update(op_id, lambda o, s=st_name: o.update(state=s))
            om.record_restart_progress(self.store, message_id=888, action=args['action'], op_id=op_id)
            step = {'op': op_id, 'n': 1, 'capability': 'dev.orca.maintain', 'args': args,
                    'plan_digest': op['plan_digest'], 'facts': facts}
            return op_id, step

        # 1. interrupted_recovery_required
        _, step = make_op_and_step({'action': 'update', 'drain': True, 'target': 'latest'}, drain_digest='sha256:' + 'a' * 64)
        with (patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch.object(om, 'interrupted', return_value=True),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            with self.assertRaises(StepError) as ctx:
                om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertEqual(ctx.exception.code, 'interrupted_recovery_required')
        self.assertNotIn('restart_progress', self.store.state())

        # 2. _record_hold failure
        _, step = make_op_and_step({'action': 'restart'})
        with (patch.object(om, 'inventory', return_value={'automations': [], 'active': [], 'runs': [], 'complete': True}),
              patch.object(om, 'describe', return_value='idle'),
              patch.object(om, 'progress'),
              patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch('ce_admin_exec.dispatch'),
              patch.object(om, 'adoptable', return_value=([], 0.0, [])),
              patch.object(om, '_record_hold', side_effect=OSError('disk full')),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            with self.assertRaises(StepError) as ctx:
                om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertEqual(ctx.exception.code, 'hold')
        self.assertNotIn('restart_progress', self.store.state())

        # 3. PauseFailed (pause_failed=True skips outer compensation)
        _, step = make_op_and_step({'action': 'restart'})
        with (patch.object(om, 'inventory', return_value={'automations': [{'id': 'a1', 'name': 'auto1'}], 'active': [], 'runs': [], 'complete': True}),
              patch.object(om, 'describe', return_value='idle'),
              patch.object(om, 'progress'),
              patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch('ce_admin_exec.dispatch'),
              patch.object(om, 'adoptable', return_value=([], 0.0, [])),
              patch.object(om, '_record_hold'),
              patch.object(om, 'mark_adopted'),
              patch.object(om, 'pause', side_effect=om.PauseFailed('could not pause', still=[])),
              patch.object(om, '_keep_adopted'),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            with self.assertRaises(StepError) as ctx:
                om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertEqual(ctx.exception.code, 'hold')
        self.assertNotIn('restart_progress', self.store.state())

        # 4. recovered with restarted=False raising StepError before stop
        _, step = make_op_and_step({'action': 'update', 'target': 'latest'})
        with (patch.object(om, 'interrupted', side_effect=[True, False]),
              patch.object(om, 'inventory', return_value={'automations': [], 'active': [], 'runs': [], 'complete': True}),
              patch.object(om, 'describe', return_value='idle'),
              patch.object(om, 'progress'),
              patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch('ce_admin_exec.dispatch'),
              patch.object(om, 'adoptable', return_value=([], 0.0, [])),
              patch.object(om, '_record_hold'),
              patch.object(om, 'mark_adopted'),
              patch.object(om, 'pause', return_value=[]),
              patch.object(om, 'recover', return_value={'restarted': False, 'version': '1.5.0'}),
              patch.object(om, 'update', side_effect=StepError('update_failed', 'staging error', definite=True)),
              patch.object(om, '_give_back', return_value={'enabled': [], 'left': [], 'failed': []}),
              patch.object(om, '_window_end'),
              patch.object(om, '_service', return_value={'InvocationID': 'inv-1'}),
              patch.object(om, '_unchanged', return_value=True),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            with self.assertRaises(StepError):
                om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertNotIn('restart_progress', self.store.state())

        # 5. a4.3: verify_drain_stop / census / mark_adopted pre-hold exits all clear restart_progress
        _, step = make_op_and_step({'action': 'update', 'drain': True, 'target': 'latest'}, drain_digest='sha256:' + 'b' * 64)
        with (patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch.object(om, 'interrupted', return_value=False),
              patch.object(om, 'already', return_value=None),
              patch.object(om, 'drain_census', side_effect=om.DrainCensusError('sessions changed')),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            with self.assertRaises(StepError):
                om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertNotIn('restart_progress', self.store.state())

        _, step = make_op_and_step({'action': 'restart'})
        with (patch.object(om, 'inventory', return_value={'automations': [], 'active': [], 'runs': [], 'complete': True}),
              patch.object(om, 'describe', return_value='idle'),
              patch.object(om, 'progress'),
              patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch('ce_admin_exec.dispatch'),
              patch.object(om, 'adoptable', return_value=([], 0.0, [])),
              patch.object(om, '_record_hold'),
              patch.object(om, 'mark_adopted', side_effect=OSError('mark failed')),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None))):
            with self.assertRaises(OSError):
                om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store, sleep=lambda _: None)
        self.assertNotIn('restart_progress', self.store.state())

    def test_a4_2_cancel_start_waiting_and_safely_stopped_clear_restart_progress(self):
        import ce_admin as adm

        admin = adm.Admin(store=self.store, registered=['os'], wall=lambda: 1700000000.0)
        who = {'kind': 'owner-card', 'peer': 'owner', 'unit': None, 'scope': None}
        source = {'kind': 'owner-card', 'id': 'oq-' + '1' * 24, 'update_id': 1, 'message_id': 701}

        # 1. cancel() on a planned dev.reboot -> state='interrupted' clears restart_progress
        op1 = self.store.create({
            'capability': 'dev.reboot', 'args': {}, 'initiator': who, 'source': source,
            'client_ref': 'card:a42-cancel', 'epoch': 1, 'plan_digest': 'sha256:' + '1' * 64, 'plan': {'facts': {}},
        })
        self.store.update(op1['id'], lambda o: o.update(state='planned'))
        om.record_restart_progress(self.store, message_id=701, action='reboot', op_id=op1['id'])
        admin.cancel(op1['id'], {'kind': 'owner'})
        self.assertEqual(self.store.read(op1['id'])['state'], 'interrupted')
        self.assertNotIn('restart_progress', self.store.state())

        # 2. start_waiting() interrupting a waiting op on epoch change clears restart_progress
        op2 = self.store.create({
            'capability': 'dev.orca.maintain', 'args': {'action': 'restart'}, 'initiator': who, 'source': source,
            'client_ref': 'card:a42-wait', 'epoch': 1, 'plan_digest': 'sha256:' + '2' * 64, 'plan': {'facts': {'action': 'restart'}},
        })
        self.store.update(op2['id'], lambda o: o.update(state='planned', waiting_on=['op-other']))
        om.record_restart_progress(self.store, message_id=702, action='restart', op_id=op2['id'])
        self.store.update_state(lambda s: s.update(epoch=2))
        admin.start_waiting()
        self.assertEqual(self.store.read(op2['id'])['state'], 'interrupted')
        self.assertNotIn('restart_progress', self.store.state())

        # 3. safely-stopped op settled via announce() clears restart_progress
        op3 = self.store.create({
            'capability': 'dev.reboot', 'args': {}, 'initiator': who, 'source': source,
            'client_ref': 'card:a42-safe', 'epoch': 2, 'plan_digest': 'sha256:' + '3' * 64, 'plan': {'facts': {}},
        })
        for st_name in ('planned', 'starting', 'running', 'cancel-requested', 'safely-stopped'):
            self.store.update(op3['id'], lambda o, s=st_name: o.update(state=s))
        om.record_restart_progress(self.store, message_id=703, action='reboot', op_id=op3['id'])
        with patch.object(admin, 'relay', return_value={'ok': True, 'message_id': 704}):
            admin.announce(self.store.read(op3['id']))
        self.assertNotIn('restart_progress', self.store.state())

    def test_a4_4_and_a4_6_same_seat_director_mail_and_bounded_pre_stop_timeout(self):
        # a4.4: return_seats Director mail matches same_seat shifted primary objective in changed_summary
        om.record_restart_progress(
            self.store, message_id=444, action='restart', started_at=1000.0,
            pre_stop_seats=['coordinator os/issue-1302'],
        )
        p1 = {
            'status': 'completed',
            'coordinators': {'items': [{
                'label': 'coordinator os/issue-1304', 'same_seat': ['issue-1302'],
                'status': 'held', 'code': 'seat_mid_turn', 'fenced': True, 'associated': True,
            }]},
        }
        p2 = {
            'status': 'completed',
            'coordinators': {'items': [{
                'label': 'coordinator os/issue-1304', 'same_seat': ['issue-1302'],
                'status': 'back', 'code': 'resumed', 'fenced': True, 'associated': True,
            }]},
        }
        mailed = []
        with (patch.object(restart, '_delete_progress_message', return_value='deleted'),
              patch.object(restart, '_mail_director_change',
                           side_effect=lambda st, subj, body, rk: (mailed.append(body), True)[1])):
            restart.return_seats(self.store, START, attempt=lambda *a, **kw: p1, setting=lambda: False,
                                 notify=lambda s, summary, op_id=None: {'state': 'sent', 'message_id': 445},
                                 sleep=lambda _: None, wall_clock=lambda: 1120.0)
            self.assertEqual(len(mailed), 1)
            restart.return_seats(self.store, START, attempt=lambda *a, **kw: p2, setting=lambda: False,
                                 notify=lambda s, summary, op_id=None: {'state': 'sent', 'message_id': 445},
                                 sleep=lambda _: None, wall_clock=lambda: 1180.0)
        self.assertEqual(len(mailed), 2)
        self.assertIn('coordinator os/issue-1304', mailed[1])
        self.assertEqual(self.store.state()['orca_start']['director_notified_sig'],
                         self.store.state()['orca_start']['pre_stop_sig'])

        # a4.6: _BoundedNative clamps timeout and returns orca_unavailable when deadline is exceeded
        seen_timeouts = []

        class _FakeInner:
            def orca(self, *words, **kw):
                seen_timeouts.append(kw.get('timeout'))
                return {'ok': True}

        import time
        bn = om._BoundedNative(_FakeInner(), time.monotonic() + 2.0)
        self.assertEqual(bn.orca('orchestration', 'run-show', timeout=90)['ok'], True)
        self.assertTrue(0.5 <= seen_timeouts[0] <= 2.1)
        expired_bn = om._BoundedNative(_FakeInner(), time.monotonic() - 1.0)
        self.assertEqual(expired_bn.orca('orchestration', 'run-show')['code'], 'orca_unavailable')


class C1DeletionAndHermesCheckTests(unittest.TestCase):
    """C1/P1 deletion, main() exit code, and PoD#5 (HERMES.md + tasks result --check)."""

    def test_c1_and_p1_functions_are_removed_and_run_keeps_ready_wait(self):
        for gone in ('_terminal_inventory', '_terminals', '_seat', '_missing',
                     '_standing_label', '_owed_standing', '_matched_standing_index',
                     'render', 'read_report'):
            self.assertFalse(hasattr(restart, gone), f'{gone} must be deleted (C1/P1)')
        called = []
        ready = Mock()
        svc = lambda: {'ActiveState': 'active', 'InvocationID': START, 'ControlGroup': '/orca', 'MainPID': '50'}
        self.assertIsNone(restart.run(service=svc, ready=ready, on_ready=lambda: called.append(True)))
        ready.assert_called_once_with(START)
        self.assertEqual(called, [True])

    def test_main_does_not_exit_1_for_held_seats_only_for_service_errors(self):
        with (patch.object(restart, 'run', side_effect=lambda *a, on_ready=None, **kw: on_ready()),
              patch.object(restart, '_trigger_ready_recovery', return_value=False)):
            self.assertEqual(restart.main(), 0)
        down = Mock()
        with (patch.object(restart, 'run', side_effect=ValueError('orca not ready')),
              patch.object(restart, '_notify_orca_down', down)):
            self.assertEqual(restart.main(), 1)
        down.assert_called_once()

    def test_notify_orca_down_alerts_j3w1_and_deletes_progress_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', anchor=base / 'anchor')
            store.init()
            store.update_state(lambda s: s.__setitem__('setup', {'at': 1798200000, 'by': 'owner'}))
            api = _FakeTelegramApi()
            relay_dir = base / 'relay'
            relay_dir.mkdir()
            relay = _make_relay(relay_dir, api)
            progress_mid = relay._send_ce('🔄 <b>Updating dev</b>\n\n⏳ Restarting')['message_id']
            om.record_restart_progress(store, message_id=progress_mid, action='update')
            with (patch.object(restart.st, 'boot_id', return_value='boot-down-1'),
                  patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', base / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=relay.control_request)):
                rep = restart._notify_orca_down(store)
            self.assertEqual(rep['state'], 'sent')
            sends = [p['text'] for m, p in api.calls if m == 'sendMessage']
            self.assertIn('❌ <b>Orca did not start</b>', sends[-1])
            self.assertEqual([p['message_id'] for m, p in api.calls if m == 'deleteMessage'], [progress_mid])

    def test_hermes_doc_lists_both_messages_and_tasks_result_check_accepts_them(self):
        hermes = (ROOT / 'docs/agents/HERMES.md').read_text(encoding='utf-8')
        self.assertIn('Update or restart card', hermes)
        self.assertIn('Update or restart result', hermes)

        samples = [
            '🔄 <b>Update and restart dev?</b>\n\n19 packages and a new kernel. About 12 minutes.\nEverything comes back by itself.\n\n🛑 This stops 62 sessions.\n\n<blockquote expandable><b>Show all 62 names</b>\nDirector\nLead os</blockquote>',
            '🔄 <b>Updating dev</b>\n\n✅ Everything saved\n✅ Packages updated\n⏳ Restarting, back by 21:40\n\nNothing by then? The machine did not start.',
            om.format_owner_restart_result(
                {'ok': True, 'roles': {'ok': True, 'items': [_seat('Director'), _seat('Lead os')], 'errors': []},
                 'analysts': {'ok': True, 'items': [], 'errors': []},
                 'coordinators': {'ok': True, 'items': [], 'errors': []}},
                action='update', elapsed_minutes=11, pre_stop_seats=['Director', 'Lead os'],
            ),
            om.format_owner_restart_result(
                {'ok': False, 'roles': {'ok': True, 'items': [_seat('Director', status='held', code='not_running'),
                                                              _seat('Lead pod', status='held', code='not_running')], 'errors': []},
                 'analysts': {'ok': True, 'items': [], 'errors': []},
                 'coordinators': {'ok': True, 'items': [], 'errors': []}},
                action='update', pre_stop_seats=['Director', 'Lead pod'],
            ),
        ]
        for sample in samples:
            checked = tr.check_result_draft(sample, use_html=True)
            self.assertTrue(checked['ok'], f'tasks result --check refused: {checked}')
            self.assertEqual(checked['fixes'], [])

    def test_approved_question_what_line_uses_real_values_and_never_guesses(self):
        base_row = lambda decision: {
            'id': 'oq-' + '9' * 24, 'kind': 'decision', 'state': 'open', 'decision_origin': 'owner-card',
            'decision': decision, 'question': 'confirm', 'options': ['Approve', 'Decline'],
            'thread': {'project': 'os', 'task': 'Director', 'route': 'admin'},
            'created_at': 1798200000, 'expires_at': 1798200900,
            'card': {'nonce': 'A' * 22, 'status': 'unsent'}, 'delivery': {},
        }
        # 1) Real structured packages + kernel + minutes
        r1 = telegram.Relay._owner_text(base_row({
            'type': 'confirm', 'capability': 'dev.reboot', 'args': {},
            'details': {'packages': 19, 'new_kernel': True, 'estimated_minutes': 12},
            'reason': '', 'binding': None,
        }))
        self.assertIn('19 packages and a new kernel. About 12 minutes.\nEverything comes back by itself.', r1)

        # 2) Orca-only update with real target_version + minutes
        r2 = telegram.Relay._owner_text(base_row({
            'type': 'confirm', 'capability': 'dev.orca.maintain', 'args': {'action': 'update', 'drain': True, 'target': 'latest'},
            'details': {'target_version': '1.5.2', 'estimated_minutes': 2},
            'reason': '', 'binding': {'down': False, 'count': 1, 'names': ['Director'], 'digest': 'sha256:' + '0' * 64},
        }))
        self.assertIn('🔄 <b>Update and restart Orca?</b>\n\nOrca 1.5.2. About 2 minutes.\nEverything comes back by itself.', r2)

        # 3) Orca-only update with version known, minutes unknown -> leave out minutes, never guess!
        r3 = telegram.Relay._owner_text(base_row({
            'type': 'confirm', 'capability': 'dev.orca.maintain', 'args': {'action': 'update', 'drain': True, 'target': 'latest'},
            'details': {'target_version': '1.5.2'},
            'reason': '', 'binding': {'down': False, 'count': 1, 'names': ['Director'], 'digest': 'sha256:' + '0' * 64},
        }))
        self.assertIn('Orca 1.5.2.\nEverything comes back by itself.', r3)
        self.assertNotIn('About ', r3)
        self.assertNotIn('minute', r3)

        # 4) Clean plain reason shown when structured fields absent; command/code reason filtered out
        r4 = telegram.Relay._owner_text(base_row({
            'type': 'confirm', 'capability': 'dev.reboot', 'args': {},
            'reason': 'Kernel 6.18.61 is installed; 6.18.60 runs.', 'binding': None,
        }))
        self.assertIn('Kernel 6.18.61 is installed; 6.18.60 runs.\nEverything comes back by itself.', r4)
        r5 = telegram.Relay._owner_text(base_row({
            'type': 'confirm', 'capability': 'dev.reboot', 'args': {},
            'reason': 'Owner requested host reboot via /ce_recover.', 'binding': None,
        }))
        self.assertIn('Restarts dev. Everything comes back by itself.', r5)
        self.assertNotIn('/ce_recover', r5)


class RestartWindowAlertSuppressionTests(unittest.TestCase):
    """PoD#4 / R5: alert suppression during update/restart/reboot with <=20m cap and dead-run release."""

    def setUp(self):
        self.enterContext(patch('ce_admin_fam_pod.Native.pod_objectives', return_value=[]))      # The reboot saves no coordinator here.
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.store = st.Store(root / 'store', anchor=root / 'anchor')
        self.store.init()

    def test_disk_security_backup_money_edge_and_failed_steps_alert_at_once_while_restarted_units_wait(self):
        import ce_monitor as mon

        started = 1798200000.0
        ctx = {
            'now': started + 120.0,
            'restart_progress': {
                'action': 'update',
                'started_at': started,
                'suppress_until': started + 1200.0,
                'units': ['ce-custom.service'],
            },
        }
        # Findings that MUST go out at once (never suppressed by restart window):
        immediate = [
            mon.finding('dev', 'disk:/', 'FAIL', '98% full', source='disk-statvfs'),
            mon.finding('dev', 'disk:/home', 'FAIL', '95% full', source='disk-statvfs'),
            mon.finding('dev', 'inodes:/tmp', 'FAIL', '99% full', source='host check'),
            mon.finding('dev', 'disk-forecast:/', 'WARN', 'full in 2h', source='disk-forecast'),
            mon.finding('dev', 'firewall', 'FAIL', 'nftables missing', source='host check'),
            mon.finding('dev', 'sshd-policy', 'FAIL', 'drift', source='host check'),
            mon.finding('secrets', 'infisical-sign-in', 'FAIL', 'token expired', source='secrets'),
            mon.finding('relay', 'custody', 'FAIL', 'token mismatch', source='relay status'),
            mon.finding('relay', 'token', 'FAIL', 'rejected', source='relay status'),
            mon.finding('dev', 'backup:daily', 'FAIL', 'backup failed', source='backup'),
            mon.finding('backup', 'nightly', 'FAIL', 'backup failed', source='backup'),
            mon.finding('money', 'budget', 'FAIL', 'spend cap', source='money'),
            mon.finding('billing', 'invoice:123', 'FAIL', 'payment check', source='billing'),
            mon.finding('edge', 'reachable', 'FAIL', 'edge down', source='edge'),
            mon.finding('admin', 'op:op-1234567890ab', 'WARN', 'step failed', source='operation store'),
            mon.finding('admin', 'store', 'FAIL', 'foreign store', source='operation store'),
            mon.finding('monitor', 'watch', 'WARN', 'mail dropped', source='watch'),
            mon.finding('dev', 'failed-unit:unrelated.service', 'FAIL', 'listed', source='host check'),
            # An Orca update does NOT restart Hermes or Relay unless explicitly listed in units
            mon.finding('hermes', 'gateway', 'FAIL', 'stopped', source='hermes'),
            mon.finding('relay', 'service', 'FAIL', 'stopped', source='relay status'),
            # Prefix-spoof guard: must NOT match ce-custom.service-other
            mon.finding('dev', 'failed-unit:ce-custom.service-other', 'FAIL', 'listed', source='host check'),
        ]
        # Findings that MUST wait during the active Orca update window (real installed unit names):
        waiting = [
            mon.finding('orca', 'service', 'FAIL', 'inactive', source='host check'),
            mon.finding('orca', 'ipc', 'FAIL', 'unreachable', source='host check'),
            mon.finding('orca', 'role-exited:abc', 'WARN', 'seat exited', source='exited'),
            mon.finding('dev', 'failed-unit:orca-serve.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-orca-restart-report.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-custom.service', 'FAIL', 'listed', source='host check'),
        ]
        judged = {f['key']: f for f in mon.judge(immediate + waiting, ctx)}
        for item in immediate:
            row = judged[item['key']]
            self.assertIsNone(row['suppressed'], f"{item['key']} MUST go out at once during restart window")
            self.assertEqual(row['effective'], item['level'])
        for item in waiting:
            row = judged[item['key']]
            self.assertEqual(row['effective'], 'MAINTENANCE', f"{item['key']} MUST wait during restart window")
            self.assertEqual((row['suppressed'] or {}).get('reason'), 'restart-window')

        # a8.1: During a full reboot, real reboot units and coalesced dependents wait while security/disk/backup alert at once:
        reboot_ctx = {
            'now': started + 120.0,
            'restart_progress': {'action': 'reboot', 'started_at': started, 'suppress_until': started + 1200.0},
        }
        reboot_wait = [
            mon.finding('hermes', 'gateway', 'FAIL', 'rebooting', source='hermes'),
            mon.finding('hermes', 'listeners', 'FAIL', 'rebooting', source='host check'),
            mon.finding('relay', 'service', 'FAIL', 'rebooting', source='relay status'),
            mon.finding('relay', 'upstream', 'FAIL', 'rebooting', source='relay status'),
            mon.finding('tailnet', 'service', 'FAIL', 'rebooting', source='host check'),
            mon.finding('tailnet', 'address', 'FAIL', 'rebooting', source='host check'),
            mon.finding('tailnet', 'state', 'FAIL', 'rebooting', source='host check'),
            mon.finding('dev', 'failed-unit:ce-hermes.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-telegram-relay.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-browser.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-orca-restart-report.service', 'FAIL', 'listed', source='host check'),
        ]
        reboot_now = [
            mon.finding('dev', 'disk:/', 'FAIL', '98% full', source='disk-statvfs'),
            mon.finding('relay', 'custody', 'FAIL', 'token mismatch', source='relay status'),
            mon.finding('relay', 'identity', 'FAIL', 'bot changed', source='relay status'),
            mon.finding('relay', 'token', 'FAIL', 'rejected', source='relay status'),
            mon.finding('dev', 'failed-unit:ce-backup-daily.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:unrelated.service', 'FAIL', 'listed', source='host check'),
        ]
        reboot_judged = {f['key']: f for f in mon.judge(reboot_wait + reboot_now, reboot_ctx)}
        for item in reboot_wait:
            self.assertEqual(reboot_judged[item['key']]['effective'], 'MAINTENANCE', f'{item["key"]} must wait on reboot')
        for item in reboot_now:
            self.assertIsNone(reboot_judged[item['key']]['suppressed'], f'{item["key"]} must alert at once on reboot')

    def test_a8_2_held_locks_and_plan_locks_never_bypass_r5_never_suppress_or_orca_narrowing(self):
        import ce_core as c
        import ce_monitor as mon

        started = 1798200000.0
        scopes = mon.lock_scopes()
        # 1. Held c.LOCKS['orca'] during Orca update suppresses ONLY Orca, never Hermes/Relay/security/unrelated units
        orca_lock_ctx = {
            'now': started + 60.0,
            'lock_scopes': scopes,
            'held': {c.LOCKS['orca']},
            'ops': [{'id': 'op-orca12345678', 'capability': 'dev.orca.maintain', 'state': 'running',
                     'progress': {'phase': 'restarting'}, 'plan': {'locks': ['orca']}}],
            'restart_progress': {'action': 'update', 'started_at': started, 'suppress_until': started + 1200.0,
                                 'op': 'op-orca12345678'},
            'restart_op': {'id': 'op-orca12345678', 'capability': 'dev.orca.maintain', 'state': 'running',
                           'progress': {'phase': 'restarting'}},
        }
        judged = {f['key']: f for f in mon.judge([
            mon.finding('orca', 'service', 'FAIL', 'down', source='host check'),
            mon.finding('dev', 'failed-unit:orca-serve.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-orca-restart-report.service', 'FAIL', 'listed', source='host check'),
            mon.finding('hermes', 'gateway', 'FAIL', 'down', source='hermes'),
            mon.finding('relay', 'service', 'FAIL', 'down', source='relay status'),
            mon.finding('relay', 'custody', 'FAIL', 'mismatch', source='relay status'),
            mon.finding('dev', 'failed-unit:ce-backup-daily.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:unrelated.service', 'FAIL', 'listed', source='host check'),
        ], orca_lock_ctx)}
        self.assertEqual(judged['orca/service']['effective'], 'MAINTENANCE')
        self.assertEqual(judged['dev/failed-unit:orca-serve.service']['effective'], 'MAINTENANCE')
        self.assertEqual(judged['dev/failed-unit:ce-orca-restart-report.service']['effective'], 'MAINTENANCE')
        for must_alert in ('hermes/gateway', 'relay/service', 'relay/custody',
                           'dev/failed-unit:ce-backup-daily.service', 'dev/failed-unit:unrelated.service'):
            self.assertIsNone(judged[must_alert]['suppressed'], f'{must_alert} must NOT be hidden by c.LOCKS[orca]')

        # 2. dev.reboot with plan.locks=['release:dev'] uses reboot allowlist, never hiding security/backup/unrelated
        reboot_op = {'id': 'op-rebt12345678', 'capability': 'dev.reboot', 'state': 'running',
                     'plan': {'locks': ['release:dev'], 'facts': {'boot_id': 'boot-old'}}}
        reboot_op_ctx = {
            'now': started + 60.0, 'lock_scopes': scopes, 'held': set(), 'ops': [reboot_op],
            'restart_progress': {'action': 'reboot', 'started_at': started, 'suppress_until': started + 1200.0,
                                 'op': reboot_op['id'], 'pre_boot_id': 'boot-old'},
            'restart_op': reboot_op,
        }
        rj = {f['key']: f for f in mon.judge([
            mon.finding('relay', 'custody', 'FAIL', 'mismatch', source='relay status'),
            mon.finding('dev', 'failed-unit:ce-backup-daily.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:unrelated.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'failed-unit:ce-hermes.service', 'FAIL', 'listed', source='host check'),
        ], reboot_op_ctx)}
        self.assertIsNone(rj['relay/custody']['suppressed'])
        self.assertIsNone(rj['dev/failed-unit:ce-backup-daily.service']['suppressed'])
        self.assertIsNone(rj['dev/failed-unit:unrelated.service']['suppressed'])
        self.assertEqual(rj['dev/failed-unit:ce-hermes.service']['effective'], 'MAINTENANCE')

        # 3. Held release lock still never suppresses security/backup/disk, while edge:nginx op still covers edge/nginx-config
        rel_ctx = {
            'now': started + 60.0, 'lock_scopes': scopes, 'held': {c.LOCKS['release']},
            'ops': [{'id': 'op-edge12345678', 'capability': 'edge.nginx.reload', 'state': 'running',
                     'plan': {'locks': ['edge:nginx']}}],
        }
        lj = {f['key']: f for f in mon.judge([
            mon.finding('relay', 'custody', 'FAIL', 'mismatch', source='relay status'),
            mon.finding('dev', 'failed-unit:ce-backup-daily.service', 'FAIL', 'listed', source='host check'),
            mon.finding('dev', 'disk:/', 'FAIL', '99% full', source='disk-statvfs'),
            mon.finding('edge', 'nginx-config', 'FAIL', 'reloading', source='host check'),
        ], rel_ctx)}
        self.assertIsNone(lj['relay/custody']['suppressed'])
        self.assertIsNone(lj['dev/failed-unit:ce-backup-daily.service']['suppressed'])
        self.assertIsNone(lj['dev/disk:/']['suppressed'])
        self.assertEqual(lj['edge/nginx-config']['effective'], 'MAINTENANCE')

    def test_stored_end_time_capped_at_20_min_and_dead_or_finished_run_releases_wait(self):
        import ce_monitor as mon

        started = 1798200000.0
        # record_restart_progress clamps suppress_until to <= started_at + 20 min
        rec = om.record_restart_progress(self.store, message_id=501, action='update',
                                         started_at=started, suppress_s=9999)
        self.assertEqual(rec['suppress_until'], started + 1200.0)

        unit_f = mon.finding('dev', 'failed-unit:orca-serve.service', 'FAIL', 'listed', source='host check')
        # Even if a stale/tampered record sets suppress_until 2 hours out, hard 20-min cap releases wait:
        tampered_ctx = {
            'now': started + 1200.0,
            'restart_progress': {'action': 'update', 'started_at': started, 'suppress_until': started + 7200.0},
        }
        judged = mon.judge([unit_f], tampered_ctx)[0]
        self.assertIsNone(judged['suppressed'])
        self.assertEqual(judged['effective'], 'FAIL')

        # a8.3: Stale retry of pre-stop Orca start updating orca_start.at does NOT release prematurely:
        stale_inv_ctx = {
            'now': started + 60.0,
            'restart_progress': {'action': 'update', 'started_at': started, 'suppress_until': started + 1200.0,
                                 'pre_orca_invocation': 'inv-old'},
            'orca_start': {'sent': 'sha256:old', 'at': started + 30.0, 'start': 'inv-old', 'boot_id': 'boot-1'},
        }
        self.assertEqual(mon.judge([unit_f], stale_inv_ctx)[0]['effective'], 'MAINTENANCE')

        # New Orca start invocation with sent != None DOES release immediately:
        new_inv_ctx = dict(stale_inv_ctx, orca_start={'sent': 'sha256:new', 'at': started + 45.0,
                                                      'start': 'inv-new', 'boot_id': 'boot-1'})
        self.assertIsNone(mon.judge([unit_f], new_inv_ctx)[0]['suppressed'])

        # Same for reboot: old boot_id retry does NOT release; new boot_id DOES release:
        stale_boot_ctx = {
            'now': started + 60.0,
            'restart_progress': {'action': 'reboot', 'started_at': started, 'suppress_until': started + 1200.0,
                                 'pre_boot_id': 'boot-old'},
            'orca_start': {'sent': 'sha256:old', 'at': started + 20.0, 'start': 'inv-old', 'boot_id': 'boot-old'},
        }
        self.assertEqual(mon.judge([unit_f], stale_boot_ctx)[0]['effective'], 'MAINTENANCE')
        new_boot_ctx = dict(stale_boot_ctx, orca_start={'sent': 'sha256:new', 'at': started + 50.0,
                                                        'start': 'inv-new', 'boot_id': 'boot-new'})
        self.assertIsNone(mon.judge([unit_f], new_boot_ctx)[0]['suppressed'])

        # a8.4: Long pre-stop wait (>20 min) refreshed via _refresh_restart_progress anchors 20-min cap to restarting_at:
        om.record_restart_progress(self.store, message_id=502, action='update', started_at=started, op_id='op-wait12345678')
        om._refresh_restart_progress(self.store, 'op-wait12345678', now=started + 1800.0, before_invocation='inv-before')
        refreshed = self.store.state()['restart_progress']
        self.assertEqual(refreshed['restarting_at'], started + 1800.0)
        self.assertEqual(refreshed['suppress_until'], started + 3000.0)
        self.assertEqual(refreshed['pre_orca_invocation'], 'inv-before')
        post_wait_ctx = {
            'now': started + 2000.0,
            'restart_progress': refreshed,
            'restart_op': {'id': 'op-wait12345678', 'capability': 'dev.orca.maintain', 'state': 'running',
                           'progress': {'phase': 'restarting', 'before': 'inv-before'}},
        }
        self.assertEqual(mon.judge([unit_f], post_wait_ctx)[0]['effective'], 'MAINTENANCE')
        self.assertIsNone(mon.judge([unit_f], dict(post_wait_ctx, now=started + 3000.0))[0]['suppressed'])

        # Dead/failed/cancelled/requested/unknown/None op states (a8.5 fail-closed allowlist) release wait immediately:
        for bad_state in ('requested', 'planned', 'failed', 'unknown', 'expired',
                          'rejected', 'interrupted', 'safely-stopped', None, 'unexpected'):
            dead_ctx = {
                'now': started + 60.0,
                'restart_progress': {'action': 'restart', 'started_at': started, 'suppress_until': started + 1200.0,
                                     'op': 'op-dead12345678'},
                'restart_op': {'id': 'op-dead12345678', 'capability': 'dev.orca.maintain', 'state': bad_state},
            }
            self.assertIsNone(mon.judge([unit_f], dead_ctx)[0]['suppressed'], f'{bad_state} must release wait')

        missing_op_ctx = {
            'now': started + 60.0,
            'restart_progress': {'action': 'restart', 'started_at': started, 'suppress_until': started + 1200.0,
                                 'op': 'op-gone12345678'},
            'restart_op': None,
        }
        self.assertIsNone(mon.judge([unit_f], missing_op_ctx)[0]['suppressed'])

        # Pre-stop holding/waiting phase or None phase must NOT suppress yet:
        for pre_phase in ('holding', 'waiting', None):
            holding_ctx = {
                'now': started + 60.0,
                'restart_progress': {'action': 'restart', 'started_at': started, 'suppress_until': started + 1200.0,
                                     'op': 'op-hold12345678'},
                'restart_op': {'id': 'op-hold12345678', 'capability': 'dev.orca.maintain',
                               'state': 'running', 'progress': {'phase': pre_phase}},
            }
            self.assertIsNone(mon.judge([unit_f], holding_ctx)[0]['suppressed'])

    def test_monitor_context_integrates_store_restart_progress_and_dead_op_release(self):
        import ce_monitor as mon

        started = 1798200000.0
        op = self.store.create({
            'capability': 'dev.orca.maintain', 'args': {'action': 'restart'},
            'initiator': {'kind': 'owner-card', 'peer': 'owner'},
            'source': {'kind': 'owner-card', 'id': 'oq-' + '1' * 24},
            'client_ref': 'card:r5-ctx', 'epoch': 1, 'plan_digest': 'sha256:' + '5' * 64,
            'plan': {'facts': {'action': 'restart'}},
        })
        for st_name in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=st_name: o.update(state=s))
        self.store.update(op['id'], lambda o: o.update(progress={'phase': 'restarting'}))
        om.record_restart_progress(self.store, message_id=601, action='restart',
                                   started_at=started, op_id=op['id'])

        monitor = mon.Monitor(root=pathlib.Path(self.tmp.name) / 'mon', store=self.store,
                              held=lambda _: set(), clock=lambda: started + 60.0)
        empty_state = {'investigations': {}}
        disk_f = mon.finding('dev', 'disk:/', 'FAIL', '99% full', source='disk-statvfs')
        unit_f = mon.finding('dev', 'failed-unit:orca-serve.service', 'FAIL', 'listed', source='host check')

        # Active restarting op -> disk alerts at once, restarted unit waits
        ctx_active = monitor.context(self.store.state(), {}, empty_state, now=started + 60.0)
        judged = {f['key']: f for f in mon.judge([disk_f, unit_f], ctx_active)}
        self.assertIsNone(judged['dev/disk:/']['suppressed'])
        self.assertEqual(judged['dev/failed-unit:orca-serve.service']['effective'], 'MAINTENANCE')

        # Run dies (transitions to failed) -> wait releases immediately even before 20 min
        self.store.update(op['id'], lambda o: o.update(state='failed', verdict='unit died'))
        ctx_dead = monitor.context(self.store.state(), {}, empty_state, now=started + 90.0)
        judged_dead = {f['key']: f for f in mon.judge([disk_f, unit_f], ctx_dead)}
        self.assertIsNone(judged_dead['dev/failed-unit:orca-serve.service']['suppressed'])
        self.assertEqual(judged_dead['dev/failed-unit:orca-serve.service']['effective'], 'FAIL')

        # Even if op succeeded and recovery service died without clearing restart_progress, 20-min deadline releases it
        op2 = self.store.create({
            'capability': 'dev.reboot', 'args': {},
            'initiator': {'kind': 'owner-card', 'peer': 'owner'},
            'source': {'kind': 'owner-card', 'id': 'oq-' + '2' * 24},
            'client_ref': 'card:r5-reboot', 'epoch': 1, 'plan_digest': 'sha256:' + '6' * 64,
            'plan': {'facts': {}},
        })
        for st_name in ('planned', 'starting', 'running', 'succeeded'):
            self.store.update(op2['id'], lambda o, s=st_name: o.update(state=s))
        om.record_restart_progress(self.store, message_id=602, action='reboot',
                                   started_at=started, op_id=op2['id'])
        ctx_before = monitor.context(self.store.state(), {}, empty_state, now=started + 300.0)
        self.assertEqual(mon.judge([unit_f], ctx_before)[0]['effective'], 'MAINTENANCE')
        ctx_after = monitor.context(self.store.state(), {}, empty_state, now=started + 1201.0)
        self.assertIsNone(mon.judge([unit_f], ctx_after)[0]['suppressed'])

    def test_neon_fenced_fresh_session_counts_as_back_while_fresh_claude_stays_warning(self):
        # 3 Claude seats back + 2 Neon seats back (fenced_fresh_session with fenced=True & associated=True) -> green tick!
        claude_back = [
            _seat('Director', handle='term_d1', status='back', code='already_live'),
            _seat('os lead', handle='term_l1', status='back', code='already_live'),
            _seat('pod lead', handle='term_l2', status='back', code='already_live'),
        ]
        neon_back = [
            _seat('Coordinator issue-1302', handle='term_n1', status='fresh', code='fenced_fresh_session'),
            _seat('Coordinator issue-1304', handle='term_n2', status='fresh', code='fenced_fresh_session'),
        ]
        summary_ok = {
            'ok': True,
            'roles': {'ok': True, 'items': claude_back, 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': neon_back, 'errors': []},
        }
        txt_ok = om.format_owner_restart_result(summary_ok, action='update', elapsed_minutes=4)
        self.assertEqual(txt_ok, '✅ <b>dev is updated</b>\n\nAll 5 seats are back. It took 4 minutes.')

        # 1 Claude seat came back fresh (not fenced_fresh_session) -> MUST stay a warning!
        claude_fresh = _seat('Coordinator issue-999', handle='term_c9', status='fresh', code='launched_fresh')
        summary_claude_fresh = {
            'ok': True,
            'roles': {'ok': True, 'items': claude_back, 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [neon_back[0], claude_fresh], 'errors': []},
        }
        txt_warn = om.format_owner_restart_result(summary_claude_fresh, action='update')
        self.assertTrue(txt_warn.startswith('⚠️ <b>dev is updated, needs a check</b>'), txt_warn)
        self.assertIn('1 seat started fresh instead of returning to the old session.', txt_warn)

        # Neon fenced_fresh_session WITHOUT associated=True or fenced=True MUST NOT count as back!
        neon_unassoc = dict(_seat('Coordinator issue-1302', handle='term_n1', status='fresh',
                                  code='fenced_fresh_session'), associated=False)
        summary_unassoc = {
            'ok': True,
            'roles': {'ok': True, 'items': claude_back, 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [neon_unassoc], 'errors': []},
        }
        txt_unassoc = om.format_owner_restart_result(summary_unassoc, action='update')
        self.assertFalse(txt_unassoc.startswith('✅'), txt_unassoc)
        self.assertIn('Settings could not be checked', txt_unassoc)

        neon_unproved = {'label': 'Coordinator issue-1302', 'handle': 'term_n1',
                         'status': 'fresh', 'code': 'fenced_fresh_session'}
        summary_unproved = {
            'ok': True,
            'roles': {'ok': True, 'items': claude_back, 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [neon_unproved], 'errors': []},
        }
        txt_unproved = om.format_owner_restart_result(summary_unproved, action='update')
        self.assertFalse(txt_unproved.startswith('✅'), txt_unproved)

    def test_progress_message_wired_before_stop_for_orca_and_reboot_and_failing_edit_never_stops_run(self):
        import ce_admin_fam_dev as fam_dev

        # 'The machine did not start.' only for reboot; 'Orca did not start.' for Orca step.
        reboot_html = om.format_restart_progress('Restarting dev', ['✅ Everything saved'],
                                                 back_by='21:40', kind='reboot')
        self.assertIn('Nothing by then? The machine did not start.', reboot_html)
        self.assertNotIn('Orca did not start.', reboot_html)
        orca_html = om.format_restart_progress('Updating Orca', ['✅ Everything saved'],
                                               back_by='21:40', kind='orca')
        self.assertIn('Nothing by then? Orca did not start.', orca_html)
        self.assertNotIn('The machine did not start.', orca_html)

        # 1) dev.orca.maintain (restart) calls update_restart_progress before the stop with kind='orca' and back_by.
        op = self.store.create({
            'capability': 'dev.orca.maintain', 'args': {'action': 'restart'},
            'initiator': {'kind': 'owner-card', 'peer': 'owner'},
            'source': {'kind': 'owner-card', 'id': 'oq-' + '7' * 24},
            'client_ref': 'card:prog-orca', 'epoch': 1, 'plan_digest': 'sha256:' + '7' * 64,
            'plan': {'facts': {'action': 'restart'}},
        })
        op_id = op['id']
        for st_name in ('planned', 'starting', 'running'):
            self.store.update(op_id, lambda o, s=st_name: o.update(state=s))
        om.record_restart_progress(self.store, message_id=8801, action='restart',
                                   started_at=1798200000.0, op_id=op_id)
        calls = []

        def fake_update_progress(store, admin, *, message_id, title, steps, back_by=None, kind='reboot'):
            calls.append({'message_id': message_id, 'title': title, 'steps': list(steps),
                          'back_by': back_by, 'kind': kind})
            raise OSError('relay temporarily unreachable')  # Failing edit MUST NOT stop the run!

        idle_inv = {'down': False, 'active': [], 'working': [], 'automations': [], 'pending': []}
        step = {'op': op_id, 'n': 1, 'capability': 'dev.orca.maintain',
                'args': {'action': 'restart'}, 'plan_digest': op['plan_digest'],
                'facts': {'action': 'restart'}}
        with (patch.object(om, 'interrupted', return_value=False),
              patch.object(om, 'root_binding', return_value={}),
              patch.object(om, 'live'),
              patch.object(om, 'inventory', return_value=idle_inv),
              patch.object(om, 'safe', return_value=True),
              patch.object(om, 'describe', return_value='idle'),
              patch.object(om, 'pause', return_value=[]),
              patch.object(om, '_service', return_value={'InvocationID': 'a' * 32}),
              patch.object(om, '_journal_id', return_value='j1'),
              patch.object(om, 'restart', side_effect=lambda gate: (gate.check(), {'action': 'restart', 'version': '2.13.4'})[1]),
              patch.object(om, '_window_end'),
              patch.object(om, '_recovery', return_value='verified'),
              patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'PASS'}),
              patch.object(om, 'accepted', return_value=True),
              patch.object(om, 'release_holds', return_value=[]),
              patch.object(om, 'update_restart_progress', side_effect=fake_update_progress),
              patch.object(adm.c, 'config', return_value={'repos': []}),
              patch.object(adm, 'POLICY', pathlib.Path(self.tmp.name) / 'policy.json'),
              patch('ce_orca_window.lifecycle', return_value=Mock(crossed=False, wait_budget=None, status_prune=None))):
            res = om.maintain_step(step, read=lambda *w: {'ok': True}, store=self.store,
                                   sleep=lambda _: None, clock=lambda: 1798200000.0)
        self.assertEqual(res['native']['action'], 'restart')
        pre_stop_calls = [c for c in calls if c['back_by'] is not None]
        self.assertTrue(pre_stop_calls, f'Expected update_restart_progress with back_by before stop, got {calls}')
        self.assertEqual(pre_stop_calls[0]['message_id'], 8801)
        self.assertEqual(pre_stop_calls[0]['kind'], 'orca')
        self.assertEqual(pre_stop_calls[0]['title'], 'Restarting Orca')

        # 2) dev.reboot calls update_restart_progress before systemctl reboot with kind='reboot' and back_by;
        #    a failing edit still runs systemctl reboot.
        self.store.update(op_id, lambda o: o.update(state='succeeded'))
        op_r = self.store.create({
            'capability': 'dev.reboot', 'args': {},
            'initiator': {'kind': 'owner-card', 'peer': 'owner'},
            'source': {'kind': 'owner-card', 'id': 'oq-' + '8' * 24},
            'client_ref': 'card:prog-reboot', 'epoch': 1, 'plan_digest': 'sha256:' + '8' * 64,
            'plan': {'facts': {}},
        })
        om.record_restart_progress(self.store, message_id=8802, action='reboot',
                                   started_at=1798200000.0, op_id=op_r['id'])
        reboot_calls = []
        cmd_calls = []

        def fake_reboot_prog(store, admin, *, message_id, title, steps, back_by=None, kind='reboot'):
            reboot_calls.append({'message_id': message_id, 'title': title, 'steps': list(steps),
                                 'back_by': back_by, 'kind': kind})
            raise OSError('relay down before reboot')

        with (patch('ce_admin_exec.dispatch'),
              patch.object(fam_dev, '_run', side_effect=lambda argv, **kw: (cmd_calls.append(argv), Mock(returncode=0, stdout='', stderr=''))[1]),
              patch.object(om, 'update_restart_progress', side_effect=fake_reboot_prog),
              patch.object(adm.c, 'config', return_value={'repos': []}),
              patch.object(adm, 'POLICY', pathlib.Path(self.tmp.name) / 'policy.json')):
            res_r = fam_dev.reboot({'op': op_r['id'], 'args': {}, 'facts': {}}, store=self.store)
        self.assertEqual(res_r['verdict'], 'reboot requested')
        self.assertEqual(cmd_calls, [['systemctl', 'reboot']])
        self.assertEqual(len(reboot_calls), 1)
        self.assertEqual(reboot_calls[0]['message_id'], 8802)
        self.assertEqual(reboot_calls[0]['kind'], 'reboot')
        self.assertEqual(reboot_calls[0]['title'], 'Restarting dev')
        self.assertIsNotNone(reboot_calls[0]['back_by'])

    def test_all_result_variants_pass_tasks_result_check_and_never_fold_under_ce_dev_notice(self):
        import ce_telegram_results as tr

        with tempfile.TemporaryDirectory() as tmp:
            relay = _make_relay(pathlib.Path(tmp), _FakeTelegramApi())
            ok_sum = {'ok': True, 'roles': {'ok': True, 'items': [_seat('Director')], 'errors': []},
                      'analysts': {'ok': True, 'items': [], 'errors': []},
                      'coordinators': {'ok': True, 'items': [], 'errors': []}}
            miss_sum = {'ok': False, 'roles': {'ok': True, 'items': [_seat('Director', status='held', code='not_running'),
                                                                     _seat('pod lead', status='held', code='not_running')],
                                               'errors': []},
                        'analysts': {'ok': True, 'items': [], 'errors': []},
                        'coordinators': {'ok': True, 'items': [], 'errors': []}}
            check_sum = {'ok': True, 'roles': {'ok': True, 'items': [_seat('Director', status='fresh', code='launched_fresh')],
                                               'errors': []},
                         'analysts': {'ok': True, 'items': [], 'errors': []},
                         'coordinators': {'ok': True, 'items': [], 'errors': []}}
            for action in ('update', 'restart', 'reboot'):
                for summary, kwargs in (
                    (ok_sum, {'elapsed_minutes': 5}),
                    (miss_sum, {}),
                    (check_sum, {}),
                    (ok_sum, {'orca_down': True}),
                ):
                    msg = om.format_owner_restart_result(summary, action=action, **kwargs)
                    tr.check_result_draft(msg, use_html=True)
                    rendered = relay._notice_html(msg)
                    self.assertNotIn('OS · Notice', rendered, f'Heading folded for {action}: {msg!r}')

    def test_measured_restart_minutes_and_orca_versions_flow_and_relay_edit_keeps_progress_tracked(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            api = _FakeTelegramApi()
            relay = _make_relay(tmp_path, api)
            # 1) Relay notice.edit accepts format_restart_progress(..., kind='orca') and keeps mid in _progress_messages.
            prog_mid = relay._send_ce('🔄 <b>Updating Orca</b>\n\n⏳ Starting...')['message_id']
            relay._mark_progress(prog_mid, True)
            prog_html = om.format_restart_progress('Updating Orca', ['✅ Everything saved', '✅ Update ready'],
                                                   back_by='01:35', kind='orca')
            edit_res = relay.control_request({'v': 1, 'op': 'notice.edit', 'message_id': prog_mid, 'text_html': prog_html})
            self.assertTrue(edit_res.get('ok'), edit_res)
            self.assertIn(prog_mid, relay._progress_messages)
            # 2) Completing a real restart saves measured minutes into store.state()['last_restart_minutes'].
            om.record_restart_progress(self.store, message_id=prog_mid, action='update',
                                       started_at=1798200000.0, pre_stop_seats=['Director'])
            out = {
                'status': 'completed',
                'resumed': [_role_resumed('director', handle='term_d1')],
                'owed': [],
                'analysts': {'ok': True, 'items': [], 'errors': []},
                'coordinators': {'ok': True, 'items': [], 'errors': []},
            }
            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', tmp_path / 'policy.json'),
                  patch.object(adm, '_relay_control', side_effect=relay.control_request)):
                ok = restart.return_seats(
                    self.store, START,
                    attempt=lambda s, *, start, retry, **_kw: out,
                    setting=lambda: False, sleep=lambda _: None,
                    clock=lambda: 100.0, wall_clock=lambda: 1798200240.0,  # 4 measured minutes
                )
            self.assertTrue(ok)
            self.assertEqual((self.store.state().get('last_restart_minutes') or {}).get('update'), 4)
            # 3) restart_card_facts combines real versions (vX.Y.Z) + real measured minutes (never guesses!).
            ver_file = tmp_path / 'VERSION'
            ver_file.write_text('v1.4.321\n')
            tc_file = tmp_path / 'toolchain.json'
            tc_file.write_text('{"orca": "v1.4.322"}\n')
            decision = {
                'type': 'confirm', 'capability': 'dev.orca.maintain',
                'args': {'action': 'update', 'drain': True, 'target': 'reviewed'},
                'reason': 'Update Orca to reviewed release',
                'binding': {'down': False, 'runtime': '/opt/orca/v1.4.321', 'count': 2,
                            'names': ['Director', 'pod lead'], 'digest': 'sha256:' + 'a' * 64},
            }
            facts = om.restart_card_facts(self.store, decision, orca_version_path=ver_file, toolchain_path=tc_file)
            self.assertEqual(facts, {'measured_minutes': 4, 'current_version': 'v1.4.321', 'target_version': 'v1.4.322'})
            row = {'id': 'oq-' + '1' * 24, 'state': 'open', 'decision': decision, 'restart_facts': facts}
            card_html = telegram.Relay._update_restart_card_html(row)
            self.assertIn('Orca v1.4.321 to v1.4.322. About 4 minutes.', card_html)
            # Without measured_minutes, minutes are omitted (NEVER guessed!).
            row_no_min = {'id': 'oq-' + '2' * 24, 'state': 'open', 'decision': decision,
                          'restart_facts': {'current_version': 'v1.4.321', 'target_version': 'v1.4.322'}}
            card_no_min = telegram.Relay._update_restart_card_html(row_no_min)
            self.assertIn('Orca v1.4.321 to v1.4.322.', card_no_min)
            self.assertNotIn('minute', card_no_min.lower())
            # Two versions in decision['reason'] alone also render cleanly.
            dec_reason = dict(decision, args={'action': 'update', 'drain': True, 'target': 'latest'},
                              reason='Update Orca v1.4.321 to v1.4.322')
            card_reason = telegram.Relay._update_restart_card_html({'id': 'oq-' + '3' * 24, 'state': 'open', 'decision': dec_reason})
            self.assertIn('Orca v1.4.321 to v1.4.322.', card_reason)

    def test_edit_owner_card_uncertain_owner_card_parts_receipt_sends_nothing_and_preserves_uncertainty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)

            # 1) Pre-existing uncertain receipt under owner-card-parts:<id> -> sends nothing, status unknown.
            api1 = _FakeTelegramApi()
            (tmp_path / 'r1').mkdir()
            relay1 = _make_relay(tmp_path / 'r1', api1)
            ident1 = 'oq-' + 'a1b2c3d4' * 3
            row1 = {
                'id': ident1, 'kind': 'question', 'state': 'open',
                'question': 'Long card:\n' + ('detail line ' * 420),
                'options': ['Approve', 'Decline'],
                'thread': {'project': 'os', 'task': 'issue-1302', 'issue': 1302},
                'delivery': {}, 'card': {'nonce': 'b' * 16, 'message_id': 901},
            }
            relay1._notice_parts[f'owner-card-parts:{ident1}'] = {
                'since': 1700000000.0, 'fingerprint': '', 'messages': [901], 'uncertain': True, 'layout': 2,
            }
            admissions1 = []
            relay1._admission = lambda req, **kw: (admissions1.append(req) or {'ok': True})
            relay1._edit_owner_card(row1, None)
            self.assertEqual([c for c in api1.calls if c[0] == 'sendMessage'], [])
            self.assertEqual(admissions1[-1]['status'], 'unknown')

            # 2) Non-open state: Unreachable and 5xx ApiError while sending a new continuation part MUST keep
            #    uncertain=True (never overwritten to False), then a second edit sends nothing and reports unknown.
            for label, exc in (
                ('unreachable', telegram.Unreachable('timeout')),
                ('api502', telegram.ApiError(502, 'Bad Gateway')),
            ):
                api2 = _FakeTelegramApi()
                d2 = tmp_path / f'r2_{label}'
                d2.mkdir()
                relay2 = _make_relay(d2, api2)
                ident2 = 'oq-' + ('c' if label == 'unreachable' else 'd') * 24
                part_key = f'owner-card-parts:{ident2}'
                relay2._notice_parts[part_key] = {
                    'since': 1700000000.0, 'fingerprint': '', 'messages': [910, 911], 'uncertain': False, 'layout': 2,
                }
                row2 = {
                    'id': ident2, 'kind': 'question', 'state': 'answered', 'answer': 'Approve',
                    'question': 'Long settled card',
                    'options': ['Approve', 'Decline'],
                    'thread': {'project': 'os', 'task': 'issue-1302', 'issue': 1302},
                    'delivery': {}, 'card': {'nonce': 'c' * 16, 'message_id': 910, 'parts': {'message_ids': [910, 911]}},
                }
                three_parts = [('part1', ()), ('ℹ️ <b>Part 2 of 3</b>\nbody2', ()), ('ℹ️ <b>Part 3 of 3</b>\nbody3', ())]
                admissions2 = []
                send_attempts = []
                relay2._admission = lambda req, **kw: (admissions2.append(req) or {'ok': True})

                def failing_send_ce(text_html, **kw):
                    send_attempts.append(text_html)
                    raise exc

                with (patch.object(relay2, '_notice_layout', return_value=('full', three_parts)),
                      patch.object(relay2, '_send_ce', side_effect=failing_send_ce)):
                    relay2._edit_owner_card(row2, None)
                    self.assertEqual(len(send_attempts), 1, label)
                    self.assertTrue(relay2._notice_parts[part_key]['uncertain'], f'{label}: uncertain flag overwritten!')
                    self.assertEqual(admissions2[-1]['status'], 'unknown', label)

                    # Second edit MUST send nothing and report unknown.
                    relay2._edit_owner_card(row2, None)
                    self.assertEqual(len(send_attempts), 1, f'{label}: second edit resent uncertain part!')
                    self.assertEqual(admissions2[-1]['status'], 'unknown', label)

            # 3) Open state: Unreachable while sending a new continuation part saves uncertain=True;
            #    second edit sends nothing and reports unknown.
            api3 = _FakeTelegramApi()
            (tmp_path / 'r3_open').mkdir()
            relay3 = _make_relay(tmp_path / 'r3_open', api3)
            ident3 = 'oq-' + 'e' * 24
            part_key3 = f'owner-card-parts:{ident3}'
            relay3._notice_parts[part_key3] = {
                'since': 1700000000.0, 'fingerprint': '', 'messages': [920, 921], 'uncertain': False, 'layout': 2,
            }
            row3 = {
                'id': ident3, 'kind': 'question', 'state': 'open',
                'question': 'Long open card',
                'options': ['Approve', 'Decline'],
                'thread': {'project': 'os', 'task': 'issue-1302', 'issue': 1302},
                'delivery': {}, 'card': {'nonce': 'e' * 16, 'message_id': 920, 'parts': {'message_ids': [920, 921]}},
            }
            three_parts3 = [('part1', ()), ('ℹ️ <b>Part 2 of 3</b>\nbody2', ()), ('ℹ️ <b>Part 3 of 3</b>\nbody3', ())]
            admissions3 = []
            send_attempts3 = []
            relay3._admission = lambda req, **kw: (admissions3.append(req) or {'ok': True})
            with (patch.object(relay3, '_notice_layout', return_value=('full', three_parts3)),
                  patch.object(relay3, '_send_ce', side_effect=lambda *a, **kw: (send_attempts3.append(a), (_ for _ in ()).throw(telegram.Unreachable('timeout'))))):
                relay3._edit_owner_card(row3, None)
                self.assertEqual(len(send_attempts3), 1)
                self.assertTrue(relay3._notice_parts[part_key3]['uncertain'])
                relay3._edit_owner_card(row3, None)
                self.assertEqual(len(send_attempts3), 1)
                self.assertEqual(admissions3[-1]['status'], 'unknown')

    def test_a11_1_to_a11_5_claim_restart_facts_confirm_refused_reedit_and_advisories(self):
        import ce_admin_fam_dev as fam_dev

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)

            # a11.1: owner.card.claim attaches dynamic restart_facts on open update/restart/reboot cards
            # (both drain and non-drain paths) without persisting restart_facts to disk.
            self.store.update_state(lambda s: s.__setitem__('last_restart_minutes', {'reboot': 9, 'update': 4}))
            reqs = owner_requests.Requests(self.store, clock=lambda: 1798200000.0)
            proposer = {'role': 'director', 'project': 'os', 'run': 'run_dir1',
                        'terminal': 'term_d1', 'worktree': '/home/j3w1/worktrees/os/director'}
            reboot_dec = {
                'type': 'confirm', 'capability': 'dev.reboot', 'args': {},
                'effect': decisions.confirm_row('dev.reboot', {})[1],
                'reason': 'Kernel update', 'proposer': proposer, 'binding': None,
            }
            created = reqs.create(
                thread={'project': 'os', 'task': 'Director', 'route': 'admin'},
                source={'kind': 'ce'}, reference='confirm:dev.reboot:test', revision='r1',
                kind='decision', decision=reboot_dec, question='confirm', options=['Approve', 'Decline'],
                expires_in_s=3600, epoch=1,
            )
            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', tmp_path / 'policy.json')):
                svc = owner_requests.Service(adm.Admin(store=self.store), clock=lambda: 1798200000.0)
                claim_reply = svc.internal({'v': 1, 'op': 'owner.card.claim', 'id': created['id']},
                                           {'kind': 'relay', 'peer': 'relay'})
            self.assertTrue(claim_reply['ok'])
            self.assertEqual(claim_reply['request'].get('restart_facts'), {'measured_minutes': 9})
            self.assertNotIn('restart_facts', reqs.get(created['id']))

            # Drain confirm path in owner.card.claim also attaches restart_facts.
            drain_args = {'action': 'update', 'drain': True, 'target': 'reviewed'}
            drain_dec = {
                'type': 'confirm', 'capability': 'dev.orca.maintain', 'args': drain_args,
                'effect': decisions.confirm_row('dev.orca.maintain', drain_args)[1],
                'reason': 'Update Orca v1.4.321 to v1.4.322', 'proposer': proposer,
                'binding': {'down': False, 'runtime': '/opt/orca/v1.4.321', 'count': 1,
                            'names': ['Director'], 'digest': 'sha256:' + 'a' * 64},
                'plan_digest': 'sha256:' + 'b' * 64,
            }
            drain_created = reqs.create(
                thread={'project': 'os', 'task': 'Director', 'route': 'admin'},
                source={'kind': 'ce'}, reference='confirm:dev.orca.maintain:drain-test', revision='r1',
                kind='decision', decision=drain_dec, question='confirm', options=['Approve', 'Decline'],
                expires_in_s=3600, epoch=1,
            )
            with (patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', tmp_path / 'policy.json'),
                  patch.object(om, 'claim_pod_drain_card', return_value=reqs.get(drain_created['id']))):
                svc = owner_requests.Service(adm.Admin(store=self.store), clock=lambda: 1798200000.0)
                drain_claim = svc.internal({'v': 1, 'op': 'owner.card.claim', 'id': drain_created['id']},
                                           {'kind': 'relay', 'peer': 'relay'})
            self.assertTrue(drain_claim['ok'])
            self.assertEqual(drain_claim['request'].get('restart_facts'), {'measured_minutes': 4})

            # a11.2: confirm_refused on an approved update/restart card MUST re-edit the card from Starting...
            # to 'Nothing ran' and clear mid from _progress_messages.
            api = _FakeTelegramApi()
            (tmp_path / 'relay').mkdir()
            relay = _make_relay(tmp_path / 'relay', api)
            mid = relay._send_ce('🔄 <b>Updating Orca</b>\n\n⏳ Starting...')['message_id']
            relay._mark_progress(mid, True)
            self.assertIn(mid, relay._progress_messages)
            refused_row = {
                'id': 'oq-' + 'f' * 24, 'kind': 'decision', 'state': 'delivered', 'answer': 'Approve',
                'confirm_refused': 'card_changed: live Orca sessions changed since the drain card was issued.',
                'decision': drain_dec, 'options': ['Approve', 'Decline'],
                'thread': {'project': 'os', 'task': 'Director', 'route': 'admin'},
                'delivery': {}, 'card': {'nonce': 'f' * 16, 'message_id': mid},
            }
            admissions = []
            relay._admission = lambda req, **kw: (admissions.append(req) or {'ok': True})
            relay._edit_owner_card(refused_row, None)
            edits = [p for m, p in api.calls if m == 'editMessageText' and p.get('message_id') == mid]
            self.assertTrue(edits, 'confirm_refused card was skipped and left stuck on Starting...')
            self.assertIn('Nothing ran', edits[-1]['text'])
            self.assertNotIn(mid, relay._progress_messages)
            self.assertEqual(admissions[-1]['status'], 'edited')

            # a11.3: cur_ver already set + reason names both cur_ver and target_ver -> extracts target_ver!
            what_two = telegram.Relay._update_restart_what_line(
                'dev.orca.maintain', {'action': 'update', 'drain': True, 'target': 'latest'},
                {'reason': 'Update Orca v1.4.321 to v1.4.322'},
                restart_facts={'current_version': 'v1.4.321', 'measured_minutes': 4},
            )
            self.assertEqual(what_two, 'Orca v1.4.321 to v1.4.322. About 4 minutes.')

            # a11.4: card.parts.state == 'unknown' treats continuation parts as uncertain (sends nothing).
            api_u = _FakeTelegramApi()
            (tmp_path / 'relay_u').mkdir()
            relay_u = _make_relay(tmp_path / 'relay_u', api_u)
            row_u = {
                'id': 'oq-' + '9' * 24, 'kind': 'question', 'state': 'open',
                'question': 'Long card:\n' + ('detail line ' * 420),
                'options': ['Approve', 'Decline'],
                'thread': {'project': 'os', 'task': 'issue-1302', 'issue': 1302},
                'delivery': {}, 'card': {'nonce': '9' * 16, 'message_id': 950,
                                         'parts': {'state': 'unknown', 'message_ids': [950]}},
            }
            adm_u = []
            relay_u._admission = lambda req, **kw: (adm_u.append(req) or {'ok': True})
            relay_u._edit_owner_card(row_u, None)
            self.assertEqual([c for c in api_u.calls if c[0] == 'sendMessage'], [])
            self.assertEqual(adm_u[-1]['status'], 'unknown')

            # a11.5: dev.reboot refreshes restart_progress.suppress_until before systemctl reboot.
            op_r = self.store.create({
                'capability': 'dev.reboot', 'args': {},
                'initiator': {'kind': 'owner-card', 'peer': 'owner'},
                'source': {'kind': 'owner-card', 'id': 'oq-' + '7' * 24},
                'client_ref': 'card:a11-5-reboot', 'epoch': 1, 'plan_digest': 'sha256:' + '7' * 64,
                'plan': {'facts': {}},
            })
            om.record_restart_progress(self.store, message_id=9901, action='reboot',
                                       started_at=1798200000.0, op_id=op_r['id'])
            with (patch('ce_admin_exec.dispatch'),
                  patch.object(fam_dev, '_run', return_value=Mock(returncode=0, stdout='', stderr='')),
                  patch('time.time', return_value=1798200600.0),
                  patch.object(om, 'update_restart_progress', return_value={'ok': True}),
                  patch.object(adm.c, 'config', return_value={'repos': []}),
                  patch.object(adm, 'POLICY', tmp_path / 'policy.json')):
                fam_dev.reboot({'op': op_r['id'], 'args': {}, 'facts': {}}, store=self.store)
            rp_after = self.store.state()['restart_progress']
            self.assertEqual(rp_after['restarting_at'], 1798200600.0)
            self.assertEqual(rp_after['suppress_until'], 1798200600.0 + om.RESTART_SUPPRESS_MAX_S)


if __name__ == '__main__':
    unittest.main()
