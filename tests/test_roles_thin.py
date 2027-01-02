"""Tests for lean standing-role lifecycle `om_roles_thin.py` (R4, FB-9, R1-R5)."""
from __future__ import annotations

import support  # noqa: F401
import contextlib
import copy
import errno
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import om_admin as adm  # noqa: E402
import om_admin_store as st  # noqa: E402
import om_hermes_broker as broker  # noqa: E402
import om_lead_asks as asks  # noqa: E402
import om_lead_mail as mail  # noqa: E402
import om_roles_thin as rt  # noqa: E402
import om_telegram_results as tr  # noqa: E402
from om_owner_requests import Refused  # noqa: E402
from fake_telegram import render  # noqa: E402
from test_seat_report import CoordinatorRegistry, OrcaRuns, _start_real_role  # noqa: E402


def release_run_holder(run, handle):
    """Closing the holder's tab frees its Run and raises the generation by one, as Orca 1.4.317 does (#1287)."""
    if run.get('coordinator_handle') == handle:
        run.update(coordinator_handle=None, consumer_generation=run['consumer_generation'] + 1)


class FakeNative(rt.Native):
    def __init__(self, project='os', *, live=True, fail_run_bind=False):
        super().__init__(project)
        self.live = live
        self.fail_run_bind = fail_run_bind
        self.calls = []
        self.sidebar_calls = []
        self.runs = {}
        self.next_run_id = 'run_real-orca-001'
        self.runtime = 'rt-test'
        self.pane = None
        self.creates = 0

    def reply(self, **result):
        return {'ok': True, '_meta': {'runtimeId': self.runtime}, 'result': result}

    def orca(self, *words, write=False, timeout=30):
        self.calls.append((words, write))
        if words[:2] == ('terminal', 'show'):
            handle = words[words.index('--terminal') + 1]
            if self.pane and self.pane['handle'] == handle:
                return self.reply(terminal=dict(self.pane, connected=self.live,
                                                exitCause=None if self.live else {'kind': 'exited'}))
            return {'ok': False, 'code': 'terminal_handle_stale', 'outage': False}
        if words[:2] == ('terminal', 'list'):
            terminals = [dict(self.pane, connected=True)] if self.live and self.pane else []
            layouts = [{'worktreePath': row['worktreePath'], 'root': {'type': 'group', 'tabs': [{'tabId': row['tabId']}]}}
                       for row in terminals]
            return self.reply(terminals=terminals, totalCount=len(terminals), truncated=False,
                              hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                              **({'visualLayouts': layouts} if '--include-visual-layouts' in words else {}))
        if words[:2] == ('terminal', 'create'):
            self.live = True
            self.creates += 1
            handle = 'term_role1234' if self.creates == 1 else f'term_role1234-{self.creates}'
            worktree = words[words.index('--worktree') + 1].removeprefix('path:')
            self.pane = dict(handle=handle, incarnationId=f'inc-{self.creates}', worktreePath=worktree,
                             executionHostId='local', connected=True, orphaned=False,
                             tabId=f'tab-{self.creates}', leafId=f'leaf-{self.creates}')
            return self.reply(terminal=self.pane)
        if words[:2] == ('terminal', 'rename') and not self.live:
            return {'ok': False}                  # real Orca refuses to rename a closed terminal
        if words[:2] == ('terminal', 'close'):
            self.live = False
            handle = words[words.index('--terminal') + 1]
            for row in self.runs.values():
                release_run_holder(row, handle)
            return self.reply(close={'handle': handle, 'ptyKilled': True})
        if words[:2] == ('orchestration', 'run-show'):
            rid = words[words.index('--id') + 1]
            row = self.runs.get(rid)
            return self.reply(run=dict(row)) if row is not None else {'ok': False}
        if words[:2] == ('orchestration', 'run-current'):
            handle = words[words.index('--from') + 1]
            return self.reply(run=next((dict(row) for row in self.runs.values() if row['coordinator_handle'] == handle), None))
        if words[:2] == ('orchestration', 'run-use'):
            if self.fail_run_bind:
                return {'ok': False}
            rid = words[words.index('--id') + 1]
            if rid in self.runs:
                row = self.runs[rid]
                row.update(coordinator_handle=words[words.index('--from') + 1],
                           consumer_generation=row['consumer_generation'] + 1)
                return self.reply(run=dict(row))
            return {'ok': False}
        if words[:2] == ('orchestration', 'run-create'):
            if self.fail_run_bind:
                return {'ok': False, 'outage': False, 'code': 'invalid_argument',
                        '_meta': {'runtimeId': self.runtime}}
            rid = self.next_run_id
            self.runs[rid] = dict(id=rid, status='active', coordinator_handle=words[words.index('--from') + 1],
                                  consumer_generation=1, legacy=0)
            return self.reply(run=dict(self.runs[rid]))
        return {'ok': True, 'result': {}}

    def apply_sidebar_name(self, row, *, status='in-progress', comment='', name_only=False):
        self.sidebar_calls.append((row['role'], row['worktree'], status, comment))
        return [('sidebar', row['role'], status)]


class LeadMailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = pathlib.Path(temp.name)
        self.addCleanup(patch.stopall)
        patch.object(mail.core, 'HOME', home).start()
        patch.object(mail.core, 'VAR', home / 'var').start()
        patch.object(mail.core, 'uidgid', return_value=(os.getuid(), os.getgid())).start()
        self.env = {'ORCA_TERMINAL_HANDLE': 'term_lead', 'ORCA_PANE_KEY': 'tab:leaf'}
        self.session = '22222222-2222-2222-2222-222222222222'
        self.worktree = str(home / 'worktrees/os/lead')
        self.binding = {'terminal': 'term_lead', 'pane_key': 'tab:leaf', 'run': 'run_lead',
                        'run_generation': 2, 'provider_session': self.session, 'worktree': self.worktree,
                        'orca_runtime': 'runtime', 'provider_process': {'pid': 42, 'start_ticks': '1'}}
        self.run = {'id': 'run_lead', 'legacy': 0, 'coordinator_handle': 'term_lead',
                    'consumer_generation': 2}
        self.messages = [self.question(0, sender='term_director'), self.question(1)]
        self.orca = patch.object(mail, '_orca', side_effect=self.native).start()
        self.record = patch.object(mail, '_binding', return_value=self.binding).start()
        self.process = patch.object(rt, 'provider_process', return_value=self.binding['provider_process']).start()

    @staticmethod
    def question(number, sender='term_coordinator'):
        return {'id': 'msg_' + str(number), 'type': 'question', 'from_handle': sender, 'run_id': 'run_lead',
                'to_handle': 'run:run_lead', 'subject': f'Question #{number + 873}', 'body': 'Ask body',
                'created_at': '2026-12-13T01:00:00Z', 'read': 0}

    def native(self, *words):
        if words == ('run-current', '--from', 'term_lead'):
            return 'runtime', {'run': self.run}
        if words == ('inbox', '--terminal', 'run:run_lead', '--limit', '1000'):
            return 'runtime', {'messages': self.history}
        self.assertEqual(words, ('check', '--terminal', 'term_lead', '--run', 'run_lead', '--peek'))
        return 'runtime', {'runId': 'run_lead', 'messages': self.messages}

    def hook(self, event='PostToolBatch', *, env=None, output=None, **extra):
        data = dict(hook_event_name=event, session_id=self.session, cwd=self.worktree)
        data.update(extra)
        output = io.StringIO() if output is None else output
        self.assertEqual(mail.hook_main(stdin=io.StringIO(json.dumps(data)), stdout=output,
                                        environ=self.env if env is None else env), 0)
        return (json.loads(output.getvalue())['hookSpecificOutput']['additionalContext']
                if output.getvalue() else '')

    def test_exact_wake_and_post_batch_show_each_unread_id_once_until_compact_or_resume(self):
        wake = 'You have 2 orchestration messages. Run `orca orchestration check --run run_lead --terminal term_lead`.'
        self.assertEqual(self.hook('UserPromptSubmit', prompt='Please check ' + wake), '')
        self.assertEqual(self.hook('UserPromptSubmit', prompt=wake + '\n'), '')
        self.orca.assert_not_called()
        context = self.hook('UserPromptSubmit', prompt=wake)
        self.assertIn('msg_0 · term_director · #873', context)
        self.assertIn('msg_1 · term_coordinator · #874', context)
        self.assertLess(context.index('msg_0'), context.index('msg_1'))
        self.assertEqual(self.hook(), '')
        self.messages.pop(0)  # Independently handled by the normal Orca check.
        self.assertIn('msg_1', self.hook('SessionStart', source='compact'))
        self.assertIn('msg_1', self.hook('SessionStart', source='resume'))
        self.assertEqual(self.messages[0]['read'], 0)

    def test_out_of_scope_events_and_ambiguous_binding_never_peek(self):
        self.assertEqual(self.hook(env=dict(self.env, OM_OWNER_SESSION='1')), '')
        self.assertEqual(self.hook(cwd='/another/project'), '')
        self.assertEqual(self.hook(agent_id=None), '')
        self.assertEqual(self.hook(env=dict(self.env, ORCA_TERMINAL_HANDLE='term_worker')), '')
        self.assertEqual(self.hook(session_id='33333333-3333-3333-3333-333333333333'), '')
        self.process.return_value = {'pid': 84, 'start_ticks': '1'}  # Inherited environment in a child.
        self.assertEqual(self.hook(), '')
        self.orca.assert_not_called()
        self.process.return_value = self.binding['provider_process']
        self.run['consumer_generation'] += 1
        self.assertEqual(self.hook(), '')
        self.orca.assert_called_once_with('run-current', '--from', 'term_lead')

    def test_parallel_events_share_dedup_state(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            contexts = list(pool.map(lambda _: self.hook(), range(2)))
        self.assertEqual(sum(context.count('msg_0') for context in contexts), 1)

    def test_keeps_native_fifo_and_reports_unread_overflow(self):
        self.messages[:] = [self.question(index) for index in range(53)]
        context = self.hook()
        self.assertIn('msg_49', context)
        self.assertNotIn('msg_50', context)
        self.assertIn('3 more unread Orca messages', context)
        self.assertEqual([row['read'] for row in self.messages], [0] * 53)

    def test_native_preview_limit_counts_overflow_when_history_reaches_the_oldest_unread(self):
        self.history = [dict(self.question(index), delivery_contract='current_delivery') for index in range(130)]
        self.messages = self.history[:100]
        self.assertIn('80 more unread Orca messages', self.hook())
        self.history = self.history[1:]
        self.assertIn('At least 50 more unread Orca messages', self.hook())

    def test_output_failure_can_show_the_same_unread_mail_at_the_next_event(self):
        class BrokenOutput(io.StringIO):
            def write(self, text):
                raise BrokenPipeError

        before = [dict(row) for row in self.messages]
        self.assertEqual(self.hook(output=BrokenOutput()), '')
        self.assertEqual(self.messages, before)
        self.assertIn('msg_0', self.hook())

    def test_wake_without_open_lead_asks_has_no_empty_context(self):
        self.messages = [dict(self.question(0), type='merge_ready')]
        wake = 'You have 1 orchestration message. Run `orca orchestration check --run run_lead --terminal term_lead`.'
        with patch.object(asks, 'read', return_value=[]):
            self.assertEqual(self.hook('UserPromptSubmit', prompt=wake), '')

    def test_stop_blocks_once_and_records_only_unanswered_prompted_ids(self):
        now = time.time()
        rows = [
            dict(id='msg_0', sender='term_director', issue=1075, state='open', sent=now - 500,
                 delivered=now - 130, read=True),
            dict(id='msg_1', sender='term_coordinator', issue=1076, state='open', sent=now - 500,
                 delivered=None, read=True),
            dict(id='msg_2', sender='term_other', issue=1077, state='open', sent=now - 500,
                 delivered=now - 140, read=True),
        ]
        folder = mail.core.HOME / '.cache/om/lead-mail/run_lead'
        folder.mkdir(mode=0o700, parents=True)
        (folder / 'asks.json').write_text(json.dumps({'shown': {'msg_1': now - 100}}))

        def stop(active, message=''):
            out = io.StringIO()
            data = dict(hook_event_name='Stop', session_id=self.session, cwd=self.worktree,
                        stop_hook_active=active, last_assistant_message=message)
            mail.hook_main(stdin=io.StringIO(json.dumps(data)), stdout=out, environ=self.env)
            return json.loads(out.getvalue()) if out.getvalue() else {}

        with patch.object(asks, 'read', return_value=rows):
            self.binding['recent_cards'] = ['oq-0123456789abcdef', 'oq-fedcba9876543210']
            self.assertEqual(stop(False, 'Waiting on oq-fedcba9876543210.'), {})
            reply = stop(False, None)
            self.assertEqual(reply['decision'], 'block')
            self.assertIn('msg_0', reply['reason'])
            self.assertIn('msg_2', reply['reason'])
            self.assertNotIn('msg_1', reply['reason'])
            rows[0]['state'] = 'answered'
            self.assertEqual(stop(True), {})
            record = json.loads((folder / 'asks.json').read_text())
            self.assertNotIn('prompted', record)
            self.assertEqual(set(record['misses']), {'msg_2'})

    def test_stop_names_an_ask_from_a_seat_without_a_run_only_once(self):
        now = time.time()
        rows = [dict(id=ident, sender=ident.replace('msg', 'term'), issue=1317, state='open', sent=now - 500,
                     delivered=now - 130, read=True, has_run=has_run)
                for ident, has_run in (('msg_gone', False), ('msg_live', True))]

        def stop(active):
            out = io.StringIO()
            data = dict(hook_event_name='Stop', session_id=self.session, cwd=self.worktree, stop_hook_active=active)
            mail.hook_main(stdin=io.StringIO(json.dumps(data)), stdout=out, environ=self.env)
            return out.getvalue()

        with patch.object(asks, 'read', return_value=rows):
            first = stop(False)
            self.assertIn('msg_gone', first)
            self.assertIn('msg_live', first)
            self.assertEqual(stop(True), '')
            later = stop(False)
            self.assertNotIn('msg_gone', later)
            self.assertIn('msg_live', later)
            rows.pop()
            self.assertEqual(stop(True) + stop(False), '')
        self.assertEqual([row['id'] for row in asks.unanswered(rows)], ['msg_gone'])   # still in the lead's list

    def test_only_dev_claude_lead_gets_preview_launch_settings(self):
        lead = dict(self.binding, role='lead', project='os', status_nonce='a' * 32,
                    branch='os/lead', requested_route=rt.ROUTES['lead'])
        settings = rt.provider_launch_projection(lead)['settings']
        self.assertEqual(settings['hooks'], mail.hook_settings())
        self.assertIn('statusLine', settings)
        self.assertNotIn('advisorModel', settings)
        self.assertNotIn('hooks', rt.provider_launch_projection(dict(lead, project='pod'))['settings'])
        codex = dict(lead, requested_route={'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'})
        self.assertNotIn('hooks', rt.provider_launch_projection(codex)['settings'])

    def test_conflicting_role_record_with_the_same_run_refuses_binding(self):
        lead = dict(self.binding, role='lead', project='os', state='running', host='local',
                    branch=rt.placement('lead', 'os')['branch'], boot_id=self.session,
                    status_nonce='a' * 32, effective_route=rt.ROUTES['lead'], requested_route=rt.ROUTES['lead'])
        director = dict(lead, role='director', terminal='term_director')
        records = Mock()
        with patch.object(st, 'boot_id', return_value=self.session):
            records.inspect_rows.return_value = {'ok': True, 'rows': [lead]}
            self.assertEqual(mail.role_binding(records)['run'], 'run_lead')
            records.inspect_rows.return_value['rows'].append(director)
            self.assertIsNone(mail.role_binding(records))

    def test_missing_hook_observation_expires_when_a_launch_changes_the_process(self):
        lead = dict(self.binding, role='lead', project='os', state='running', host='local',
                    branch=rt.placement('lead', 'os')['branch'], boot_id=self.session,
                    status_nonce='a' * 32, effective_route=rt.ROUTES['lead'], requested_route=rt.ROUTES['lead'])
        lead['lead_mail_hook_missing'] = st.digest(rt.runtime_binding(lead))
        records = Mock()
        records.inspect_rows.return_value = {'ok': True, 'rows': [lead]}
        with patch.object(st, 'boot_id', return_value=self.session):
            self.assertIs(mail.role_binding(records)['lead_mail_hook_missing'], True)
            lead['provider_process'] = {'pid': 42, 'start_ticks': '2'}
            self.assertIs(mail.role_binding(records)['lead_mail_hook_missing'], False)

    def test_stop_binding_only_exempts_a_recent_open_card_sent_by_the_lead(self):
        now = 1797150000
        admin = Mock()
        admin.store.root = mail.core.HOME
        admin.wall.return_value = now
        recent = {'id': 'oq-current', 'created_at': now - 30, 'state': 'open',
                  'source': {'answer_run': 'run_lead'}, 'card': {'status': 'sent'}}
        req = {'v': 1, 'op': 'roles.status', 'role': 'lead', 'project': 'os'}
        rows = [dict(recent, id='oq-draft', card={'status': 'preparing'}),
                dict(recent, id='oq-old', created_at=now - 121),
                dict(recent, id='oq-other', source={'answer_run': 'run_other'}),
                dict(recent, id='oq-earlier', created_at=now - 55), recent]
        with (patch.object(mail, 'role_binding', side_effect=lambda records: dict(self.binding)),
              patch('om_owner_requests.Requests') as requests):
            requests.return_value._rows.return_value = rows
            peek = rt.status_internal(admin, dict(req, view='mail-peek'), {})
            requests.assert_not_called()
            self.assertNotIn('recent_cards', peek['binding'])
            stop = rt.status_internal(admin, dict(req, view='mail-stop'), {})
        self.assertEqual(stop['binding']['recent_cards'], ['oq-earlier', recent['id']])

    def _valid_lead_row(self):
        return dict(self.binding, role='lead', project='os', state='running', host='local',
                    branch=rt.placement('lead', 'os')['branch'], boot_id=self.session,
                    status_nonce='a' * 32, effective_route=rt.ROUTES['lead'], requested_route=rt.ROUTES['lead'])

    def test_role_binding_reason_reports_each_early_exit_code(self):
        lead = self._valid_lead_row()
        records = Mock()
        codex_route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        other_boot = '33333333-3333-3333-3333-333333333333'
        director = dict(lead, role='director', terminal='term_director')
        cases = [
            ('no_inventory', {'ok': False, 'rows': []}),
            ('lead_rows=0', {'ok': True, 'rows': []}),
            ('lead_rows=2', {'ok': True, 'rows': [lead, dict(lead, run='run_lead2')]}),
            ('not_running', {'ok': True, 'rows': [dict(lead, state='parked')]}),
            ('not_settled', {'ok': True, 'rows': [dict(lead, pending={'op': 'reconcile'})]}),
            ('exit_proof', {'ok': True, 'rows': [dict(lead, exit_proof={'code': 'exited'})]}),
            ('route_not_claude', {'ok': True, 'rows': [dict(lead, effective_route=codex_route,
                                                            requested_route=codex_route, status_nonce=None)]}),
            ('boot_mismatch', {'ok': True, 'rows': [dict(lead, boot_id=other_boot)]}),
            ('identity_shared', {'ok': True, 'rows': [lead, director]}),
        ]
        with patch.object(st, 'boot_id', return_value=self.session):
            records.inspect_rows.return_value = {'ok': True, 'rows': [lead]}
            binding, reason = mail.role_binding_reason(records)
            self.assertEqual(binding['run'], 'run_lead')
            self.assertIsNone(reason)
            for expected, inventory in cases:
                with self.subTest(expected=expected):
                    records.inspect_rows.return_value = inventory
                    binding, reason = mail.role_binding_reason(records)
                    self.assertIsNone(binding)
                    self.assertEqual(reason, expected)

    def test_status_internal_and_hook_log_rate_limit_early_exit_reasons(self):
        now = 1797200000.0
        admin = Mock()
        admin.store.root = mail.core.HOME
        admin.wall.return_value = now
        req = {'v': 1, 'op': 'roles.status', 'role': 'lead', 'project': 'os', 'view': 'mail-peek'}
        lead = self._valid_lead_row()
        lead['state'] = 'parked'
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value={'ok': True, 'rows': [lead]}),
              patch.object(st, 'boot_id', return_value=self.session)):
            reply = rt.status_internal(admin, req, {})
        self.assertEqual(reply, {'ok': True, 'binding': None, 'reason': 'not_running'})

        # Rate limit: 3 repeated exits within an hour log once; another reason logs once; after 1h logs again.
        current_time = [now]
        self.record.side_effect = lambda *, stop=False, with_reason=False: (
            (None, 'not_running') if with_reason else None)

        def fake_now(tz=None):
            return mail.dt.datetime.fromtimestamp(current_time[0], tz or mail.CHINA)

        with patch.object(mail, 'dt', types.SimpleNamespace(
                datetime=types.SimpleNamespace(now=fake_now, fromisoformat=mail.dt.datetime.fromisoformat,
                                               fromtimestamp=mail.dt.datetime.fromtimestamp),
                timezone=mail.dt.timezone, timedelta=mail.dt.timedelta)):
            for step in range(3):
                current_time[0] = now + step * 60
                self.assertEqual(self.hook(), '')
            self.record.side_effect = lambda *, stop=False, with_reason=False: (
                (None, 'boot_mismatch') if with_reason else None)
            current_time[0] = now + 180
            self.assertEqual(self.hook(), '')
            self.record.side_effect = lambda *, stop=False, with_reason=False: (
                (None, 'not_running') if with_reason else None)
            current_time[0] = now + 3601
            self.assertEqual(self.hook(), '')

        log_lines = (mail.core.HOME / '.cache/om/lead-mail/hook.log').read_text().splitlines()
        self.assertEqual(len(log_lines), 3)
        self.assertIn('event=PostToolBatch reason=not_running', log_lines[0])
        self.assertIn('event=PostToolBatch reason=boot_mismatch', log_lines[1])
        self.assertIn('event=PostToolBatch reason=not_running', log_lines[2])

    def test_run_generation_drift_logs_reason_and_reports_degraded_hook_health(self):
        now = 1797200000.0
        current_time = [now]

        def fake_now(tz=None):
            return mail.dt.datetime.fromtimestamp(current_time[0], tz or mail.CHINA)

        with patch.object(mail, 'dt', types.SimpleNamespace(
                datetime=types.SimpleNamespace(now=fake_now, fromisoformat=mail.dt.datetime.fromisoformat,
                                               fromtimestamp=mail.dt.datetime.fromtimestamp),
                timezone=mail.dt.timezone, timedelta=mail.dt.timedelta)):
            # 1 healthy peek, then run-use increments consumer_generation without reconcile -> 4 early exits.
            self.assertIn('msg_0', self.hook())
            self.run['consumer_generation'] += 1
            for step in range(1, 5):
                current_time[0] = now + step * 30
                self.assertEqual(self.hook(), '')

        health = mail.hook_health(now + 150)
        self.assertIsNotNone(health)
        self.assertEqual(health['batches'], 5)
        self.assertEqual(health['peeks'], 1)
        self.assertAlmostEqual(health['ratio'], 0.2)
        self.assertEqual(health['dominant_reason'], 'run_generation_mismatch')
        self.assertTrue(health['degraded'])
        log_lines = (mail.core.HOME / '.cache/om/lead-mail/hook.log').read_text().splitlines()
        self.assertEqual(len(log_lines), 1)
        self.assertIn('reason=run_generation_mismatch', log_lines[0])

    def test_hook_health_window_boundaries_and_missing_telemetry(self):
        now = 1797200000.0
        self.assertIsNone(mail.hook_health(now))
        # Exact 1-hour boundary: events 3601s ago (60m01s, within a 5m bucket of cutoff) are excluded.
        for offset in (3601, 3602, 3610, 3660):
            mail._record_hook_event('PostToolBatch', reason='not_running', now=now - offset)
        mail._record_hook_event('PostToolBatch', peeked=True, now=now - 3600)
        mail._record_hook_event('PostToolBatch', peeked=True, now=now - 300)
        mail._record_hook_event('PostToolBatch', reason='boot_mismatch', now=now - 120)
        mail._record_hook_event('PostToolBatch', reason='boot_mismatch', now=now - 60)
        health = mail.hook_health(now)
        self.assertEqual(health['batches'], 4)
        self.assertEqual(health['peeks'], 2)
        self.assertAlmostEqual(health['ratio'], 0.5)
        self.assertEqual(health['reasons'], {'boot_mismatch': 2})
        self.assertFalse(health['degraded'])
        # One more early exit pushes ratio to 2/5 (0.4 < 0.5) -> degraded.
        mail._record_hook_event('PostToolBatch', reason='boot_mismatch', now=now - 30)
        health = mail.hook_health(now)
        self.assertEqual(health['batches'], 5)
        self.assertEqual(health['peeks'], 2)
        self.assertEqual(health['dominant_reason'], 'boot_mismatch')
        self.assertTrue(health['degraded'])

    def test_malformed_or_old_telemetry_repairs_without_failing_hook(self):
        folder = mail.core.HOME / '.cache/om/lead-mail'
        folder.mkdir(mode=0o700, parents=True)
        for bad in (
            {'buckets': {'1': {'batches': 1, 'peeks': 0, 'reasons': ['not_a_dict']}}, 'last_logged': ['bad']},
            {'events': 'not_a_list', 'last_logged': {'x': 'bad'}},
            ['top_level_list'],
        ):
            with self.subTest(bad=bad):
                (folder / 'telemetry.json').write_text(json.dumps(bad))
                os.chmod(folder / 'telemetry.json', 0o600)
                self.assertIsNone(mail.hook_health())
                self.assertIn('msg_0', self.hook())
                self.messages.insert(0, self.question(99))
                self.messages.pop(0)
                health = mail.hook_health()
                self.assertIsNotNone(health)
                self.assertEqual(health['batches'], 1)
                self.assertEqual(health['peeks'], 1)
                # Reset seen so next subtest can observe hook output again.
                run_dir = folder / 'run_lead'
                for path in run_dir.glob('*.json'):
                    path.unlink()
        # Overflowing integers (e.g. 10**400) in events or last_logged never raise OverflowError.
        (folder / 'telemetry.json').write_text(
            json.dumps({'events': [[10**400, 'not_running']], 'last_logged': {'not_running': 10**400}}))
        os.chmod(folder / 'telemetry.json', 0o600)
        self.assertEqual(mail._valid_events([[10**400, 'not_running']], 0, 100), [])
        health = mail.hook_health()
        self.assertIsNotNone(health)
        self.assertEqual(health['batches'], 0)
        self.assertIn('msg_0', self.hook())
        repaired = mail.hook_health()
        self.assertEqual(repaired['batches'], 1)
        self.assertEqual(repaired['peeks'], 1)

    def test_hook_logs_every_native_and_hook_mismatch_reason_code(self):
        wake_other = 'You have 1 orchestration message. Run `orca orchestration check --run run_other --terminal term_lead`.'
        cases = [
            ('no_provider_process', lambda: self.process.__setattr__('return_value', None),
             lambda: self.hook()),
            ('binding_unavailable', lambda: self.record.__setattr__('return_value', None),
             lambda: self.hook()),
            ('terminal_mismatch', lambda: None,
             lambda: self.hook(env=dict(self.env, ORCA_TERMINAL_HANDLE='term_other'))),
            ('pane_mismatch', lambda: None,
             lambda: self.hook(env=dict(self.env, ORCA_PANE_KEY='other:pane'))),
            ('worktree_mismatch', lambda: self.binding.__setitem__('worktree', '/other/worktree'),
             lambda: self.hook()),
            ('session_mismatch', lambda: None,
             lambda: self.hook(session_id='33333333-3333-3333-3333-333333333333')),
            ('process_mismatch', lambda: self.process.__setattr__('return_value', {'pid': 99, 'start_ticks': '9'}),
             lambda: self.hook()),
            ('invalid_run', lambda: self.binding.__setitem__('run', 'bad-run-id'),
             lambda: self.hook()),
            ('wake_run_mismatch', lambda: None,
             lambda: self.hook('UserPromptSubmit', prompt=wake_other)),
            ('runtime_mismatch', lambda: self.binding.__setitem__('orca_runtime', 'other-runtime'),
             lambda: self.hook()),
            ('generation_invalid', lambda: self.binding.__setitem__('run_generation', 'not-int'),
             lambda: self.hook()),
            ('native_run_mismatch', lambda: self.run.__setitem__('id', 'run_other'),
             lambda: self.hook()),
            ('native_terminal_mismatch', lambda: self.run.__setitem__('coordinator_handle', 'term_other'),
             lambda: self.hook()),
            ('native_pane_mismatch', lambda: self.run.__setitem__('coordinator_pane_key', 'other:pane'),
             lambda: self.hook()),
            ('peek_mismatch', lambda: self.orca.__setattr__(
                'side_effect',
                lambda *w: ('runtime', {'run': self.run}) if w[0] == 'run-current'
                else ('runtime', {'runId': 'run_wrong', 'messages': []})),
             lambda: self.hook()),
            ('orca_error', lambda: self.orca.__setattr__(
                'side_effect', subprocess.CalledProcessError(1, ['orca'])),
             lambda: self.hook()),
            ('hook_error', lambda: self.orca.__setattr__('side_effect', ValueError('boom')),
             lambda: self.hook()),
        ]
        for expected, setup_fn, invoke_fn in cases:
            with self.subTest(reason=expected):
                self.binding = {'terminal': 'term_lead', 'pane_key': 'tab:leaf', 'run': 'run_lead',
                                'run_generation': 2, 'provider_session': self.session, 'worktree': self.worktree,
                                'orca_runtime': 'runtime', 'provider_process': {'pid': 42, 'start_ticks': '1'}}
                self.run = {'id': 'run_lead', 'legacy': 0, 'coordinator_handle': 'term_lead',
                            'consumer_generation': 2}
                self.record.side_effect = None
                self.record.return_value = self.binding
                self.process.return_value = self.binding['provider_process']
                self.orca.side_effect = self.native
                setup_fn()
                self.assertEqual(invoke_fn(), '')
                log_text = (mail.core.HOME / '.cache/om/lead-mail/hook.log').read_text()
                self.assertIn(f'reason={expected}', log_text)
        # Also verify socket_error from _binding(with_reason=True) when exchange raises OSError.
        patch.stopall()
        with patch('om_telegram_relay.exchange', side_effect=OSError('down')):
            self.assertEqual(mail._binding(with_reason=True), (None, 'socket_error'))


class LeadAsksTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE runs(id, coordinator_handle, legacy);
            CREATE TABLE run_coordinator_handles(run_id, terminal_handle);
            CREATE TABLE messages(id, run_id, to_handle, from_handle, type, subject, body, created_at,
                                  delivered_at, read, delivery_contract, reply_to, thread_id, sequence);
            INSERT INTO runs VALUES ('run_lead','term_lead',0), ('run_seat','term_seat',0),
                                    ('run_director','term_director',0), ('run_other','term_other',0);
            INSERT INTO run_coordinator_handles VALUES ('run_lead','term_old_lead');
        """)

    def message(self, ident, *, sender='term_seat', run='run_lead', kind='question', subject='#1075 Review',
                body='Do we need a review?', reply=None, thread=None, delivery=None, read=0):
        self.db.execute('INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            ident, run, 'run:' + run, sender, kind, subject, body, '2026-12-23 01:00:00',
            delivery, read, 'current_delivery', reply, thread, self.db.total_changes))

    def projection(self):
        return {row['id']: row for row in asks.project(self.db, 'run_lead', 'run_director')}

    def test_only_direct_reply_from_lead_or_director_to_asking_run_closes(self):
        self.message('ask', thread='root')
        self.message('nested', sender='term_lead', run='run_seat', kind='status', reply='root', thread='root')
        self.message('wrong_dest', sender='term_lead', run='run_other', kind='status', reply='ask', thread='root')
        self.message('wrong_actor', sender='term_other', run='run_seat', kind='status', reply='ask', thread='root')
        self.message('unlinked', sender='term_lead', run='run_seat', kind='status', body='Answer to ask')
        self.assertEqual(self.projection()['ask']['state'], 'open')
        self.message('held', sender='term_old_lead', run='run_seat', kind='status', reply='ask', thread='root',
                     body='Held: waiting for train #1071 to ship')
        self.assertEqual(self.projection()['ask']['state'], 'held')
        self.message('deep', sender='term_director', run='run_seat', kind='status', reply='held', thread='root')
        self.assertEqual(self.projection()['ask']['state'], 'held')
        self.message('final', sender='term_director', run='run_seat', kind='status', reply='ask', thread='root')
        self.assertEqual(self.projection()['ask']['state'], 'answered')

    def test_only_the_mail_type_decides_what_is_an_ask(self):
        self.message('card', body='Owner card oq-0123456789abcdef. The options are hold and ship.')
        self.message('lead_answer', reply='earlier')
        self.message('candidate', kind='merge_ready')
        self.message('status', kind='status')
        self.message('card_fyi', kind='status', body='FYI: owner card oq-0123456789abcdef. May I go on?')
        self.message('director_status', sender='term_director', kind='status', subject='Ask: report the gate findings')
        self.message('director', sender='term_director')
        self.message('seat')
        self.assertEqual(set(self.projection()), {'card', 'director', 'seat'})
        self.assertTrue(self.projection()['director']['director'])
        self.assertEqual(self.projection()['seat']['state'], 'open')

    def test_direct_reply_to_a_seat_without_a_run_answers_its_question(self):
        self.message('ask', sender='term_no_run')
        self.message('other', sender='term_no_run')
        self.message('bound')
        self.assertEqual({ident: row['has_run'] for ident, row in self.projection().items()},
                         {'ask': False, 'other': False, 'bound': True})
        self.db.execute("DELETE FROM messages WHERE id = 'bound'")
        for ident, sender, body in (('stranger', 'term_other', 'Yes.'), ('held', 'term_lead', 'Held: until the install'),
                                    ('answer', 'term_lead', 'Yes.')):
            # Orca writes the reply to the asker's terminal under the lead's own Run.
            self.message(ident, sender=sender, kind='status', reply='ask', thread='ask', body=body)
            self.db.execute("UPDATE messages SET to_handle = 'term_no_run' WHERE id = ?", (ident,))
            self.assertEqual(self.projection()['ask']['state'],
                             {'stranger': 'open', 'held': 'held', 'answer': 'answered'}[ident])
        rows = list(self.projection().values())
        self.assertEqual([row['id'] for row in asks.unanswered(rows)], ['other'])
        self.assertEqual([row['id'] for row in asks.overdue(rows, {}, rows[0]['sent'] + 1200)], ['other'])

    def test_failed_tab_read_does_not_revive_old_direct_questions_in_reminders(self):
        self.message('former', sender='term_closed', read=1)
        self.message('waiting', sender='term_sleeping', read=1)
        self.message('new', sender='term_new')
        self.message('still_open', read=1)
        self.db.commit()
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'mail.db'
        with contextlib.closing(sqlite3.connect(path)) as disk:
            self.db.backup(disk)
        tabs = {'term_sleeping', 'term_new'}
        with patch.object(asks, '_live_terminals', side_effect=[tabs, None, tabs]):
            for expected in ({'waiting', 'new', 'still_open'}, {'new', 'still_open'}, {'waiting', 'new', 'still_open'}):
                rows = asks.read('run_lead', db=path)
                now = rows[0]['sent'] + 1800
                self.assertEqual({r['id'] for r in asks.unanswered(rows)}, expected)
                self.assertEqual({r['id'] for r in asks.overdue(rows, {}, now)}, expected)
                output = io.StringIO()
                mail._stop({'stop_hook_active': False}, {'provider_session': 'demo'}, output, rows,
                           {'shown': {r['id']: r['sent'] for r in rows}}, now)
                self.assertNotIn('former', output.getvalue())
                self.assertIn('still_open', output.getvalue())

    def test_question_from_gone_tab_without_a_run_is_settled_without_hiding_asleep_or_unread_senders(self):
        self.message('gone_open', sender='term_gone_1')
        self.message('gone_held', sender='term_gone_2')
        self.message('held_reply', sender='term_lead', kind='status', reply='gone_held', thread='gone_held',
                     body='Held: waiting on release')
        self.db.execute("UPDATE messages SET to_handle = 'term_gone_2' WHERE id = 'held_reply'")
        self.message('asleep', sender='term_asleep')
        self.message('with_run', sender='term_seat')

        # Unreadable terminal state (None) never hides any question.
        unreadable = {row['id']: row for row in asks.project(self.db, 'run_lead', 'run_director', live_terminals=None)}
        self.assertEqual({k: v['state'] for k, v in unreadable.items()},
                         {'gone_open': 'open', 'gone_held': 'held', 'asleep': 'open', 'with_run': 'open'})

        # Complete terminal inventory: gone tabs without a Run are settled; asleep tab and Run-backed seat stay open.
        projected = {row['id']: row for row in asks.project(
            self.db, 'run_lead', 'run_director', live_terminals={'term_asleep'})}
        self.assertEqual({k: v['state'] for k, v in projected.items()},
                         {'gone_open': 'settled', 'gone_held': 'settled', 'asleep': 'open', 'with_run': 'open'})
        rows = list(projected.values())
        self.assertEqual({row['id'] for row in asks.unanswered(rows)}, {'asleep', 'with_run'})
        self.assertEqual({row['id'] for row in asks.overdue(rows, {}, rows[0]['sent'] + 1200)}, {'asleep', 'with_run'})

        # End-to-end read(): uses Orca's complete local terminal inventory, preserving disconnected/asleep tabs
        # and failing closed on incomplete or unreadable responses.
        self.db.commit()
        db_path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'orchestration.db'
        with contextlib.closing(sqlite3.connect(db_path)) as disk:
            self.db.backup(disk)

        def fake_inventory(*, terminals, truncated=False, ok=True, omitted=()):
            payload = {
                'ok': ok,
                'result': {
                    'terminals': terminals,
                    'totalCount': len(terminals),
                    'truncated': truncated,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': list(omitted)},
                },
            }
            return subprocess.CompletedProcess(['orca-ide'], 0, stdout=json.dumps(payload).encode(), stderr=b'')

        asleep_tab = {'handle': 'term_asleep', 'connected': False, 'ptyId': None, 'incarnationId': None,
                      'writable': False, 'verdict': None}
        with patch.object(asks.os, 'geteuid', return_value=os.getuid()):
            with patch.object(asks.subprocess, 'run', return_value=fake_inventory(terminals=[asleep_tab])):
                by_id = {row['id']: row['state'] for row in asks.read('run_lead', 'run_director', db=db_path)}
            self.assertEqual(by_id, {'gone_open': 'settled', 'gone_held': 'settled',
                                     'asleep': 'open', 'with_run': 'open'})
            for reply in (fake_inventory(terminals=[asleep_tab], truncated=True),
                          fake_inventory(terminals=[asleep_tab], ok=False),
                          fake_inventory(terminals=[asleep_tab], omitted=['peer-1'])):
                with self.subTest(reply=reply.stdout), patch.object(asks.subprocess, 'run', return_value=reply):
                    by_id = {row['id']: row['state'] for row in asks.read('run_lead', 'run_director', db=db_path)}
                self.assertEqual(by_id, {'gone_open': 'open', 'gone_held': 'held',
                                         'asleep': 'open', 'with_run': 'open'})
            with patch.object(asks.subprocess, 'run', side_effect=OSError('orca down')):
                by_id = {row['id']: row['state'] for row in asks.read('run_lead', 'run_director', db=db_path)}
            self.assertEqual(by_id, {'gone_open': 'open', 'gone_held': 'held',
                                     'asleep': 'open', 'with_run': 'open'})

        # Root callers (such as Monitor) read the same complete inventory through Native.orca.
        root_reply = json.loads(fake_inventory(terminals=[asleep_tab]).stdout)
        with patch.object(asks.os, 'geteuid', return_value=0), \
                patch('om_admin_fam_pod.Native') as native_cls:
            native_cls.return_value.orca.return_value = root_reply
            by_id = {row['id']: row['state'] for row in asks.read('run_lead', 'run_director', db=db_path)}
            self.assertEqual(by_id, {'gone_open': 'settled', 'gone_held': 'settled',
                                     'asleep': 'open', 'with_run': 'open'})
            native_cls.return_value.orca.assert_called_once()

        # When every open ask belongs to a Run, read() does not invoke Orca at all.
        with patch.object(asks.os, 'geteuid', return_value=os.getuid()):
            with contextlib.closing(sqlite3.connect(db_path)) as disk:
                disk.execute("DELETE FROM messages WHERE id != 'with_run'")
                disk.commit()
            with patch.object(asks.subprocess, 'run') as run_mock:
                by_id = {row['id']: row['state'] for row in asks.read('run_lead', 'run_director', db=db_path)}
            run_mock.assert_not_called()
            self.assertEqual(by_id, {'with_run': 'open'})

    def test_deadline_uses_first_exposure_or_send_time_when_unknown(self):
        self.message('queued')
        self.message('unknown', read=1)
        self.message('shown')
        self.message('delivered', delivery='2026-12-23 01:03:00')
        rows = self.projection()
        sent = rows['queued']['sent']
        shown = {'shown': sent + 240, 'delivered': sent + 300}
        self.assertEqual(asks.due_at(rows['queued'], shown), sent + 1200)
        self.assertEqual(asks.due_at(rows['unknown'], shown), sent + 1200)
        self.assertEqual(asks.due_at(rows['shown'], shown), sent + 840)
        self.assertEqual(asks.due_at(rows['delivered'], shown), sent + 780)

    def test_overdue_starts_at_the_deadline_and_never_routes_director_asks_back(self):
        self.message('seat')
        self.message('director', sender='term_director')
        rows = list(self.projection().values())
        sent = rows[0]['sent']
        self.assertEqual(asks.overdue(rows, {}, sent + 1199), [])
        self.assertEqual([row['id'] for row in asks.overdue(rows, {}, sent + 1200)], ['seat'])

        # The Watch send fence uses the same projection, after the queued ask may have changed.
        self.message('answer', sender='term_lead', run='run_seat', kind='status', reply='seat', thread='seat')
        latest = asks.project(self.db, 'run_lead', 'run_director', ask_id='seat')
        self.assertEqual(latest[0]['state'], 'answered')
        self.assertEqual(asks.overdue(latest, {}, sent + 1200), [])

    def test_listing_is_chronological_and_retains_terminal_reply_ambiguity(self):
        self.message('oldest')
        self.message('old')
        self.db.execute(
            "INSERT INTO messages VALUES ('old_answer', 'run_lead', 'term_seat', 'term_lead', 'status', "
            "'Answer', 'Direct answer to the terminal', '2026-12-23 01:01:00', NULL, 1, 'current_delivery', "
            "'oldest', 'oldest', 99)")
        projected = list(self.projection().values())
        body = asks.listing(projected, projected[0]['sent'] + 1200, {})
        self.assertLess(body.index('- oldest'), body.index('- old ·'))
        self.assertIn('1 replay ambiguous (original form)', body)


class OnlyQuestionsAreAsksTests(unittest.TestCase):
    """#1317: replay of the kinds of mail the lead's Run held on Dec 24."""
    setUp = LeadAsksTests.setUp
    message = LeadAsksTests.message
    projection = LeadAsksTests.projection

    def at(self, ident, created, **values):
        self.message(ident, **values)
        self.db.execute('UPDATE messages SET created_at = ? WHERE id = ?', (created, ident))

    def test_replay_keeps_only_unanswered_questions_since_the_start_date(self):
        self.at('status_mark', '2026-12-23 01:00:00', kind='status', body='Merged. May I continue? Decision needed.')
        self.at('status_ask', '2026-12-23 01:00:00', kind='status', sender='term_director', subject='Ask: check')
        self.at('old', '2026-12-21 15:59:59')
        self.at('first', '2026-12-21 16:00:00')
        self.at('answered', '2026-12-23 01:00:00')
        self.at('held', '2026-12-23 01:00:00')
        self.at('open', '2026-12-23 01:00:00', body='Decision: ship or hold')
        self.at('r1', '2026-12-23 02:00:00', sender='term_lead', run='run_seat', kind='status', reply='answered',
                thread='answered', body='Yes.')
        self.at('r2', '2026-12-23 02:00:00', sender='term_lead', run='run_seat', kind='status', reply='held',
                thread='held', body='Held: until the install')
        rows = list(self.projection().values())
        self.assertEqual({row['id'] for row in asks.unanswered(rows)}, {'first', 'held', 'open'})
        sent = self.projection()['open']['sent']
        self.assertEqual({row['id'] for row in asks.overdue(rows, {}, sent + 1199)}, {'first'})
        self.assertEqual({row['id'] for row in asks.overdue(rows, {}, sent + 1200)}, {'first', 'held', 'open'})


class RolesThinCarryForwardTests(unittest.TestCase):
    def test_ff2_director_state_card_hooks_and_no_advisor(self):
        # No standing launch names an advisor, whatever an old record holds (#1289).
        director = {
            'role': 'director',
            'project': 'os',
            'worktree': '/home/j3w1/worktrees/os/director',
            'branch': rt.DIRECTOR_BRANCH,
            'title': 'Director',
            'requested_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            'provider_session': '11111111-1111-1111-1111-111111111111',
            'status_nonce': 'a' * 32,
            'boot_id': 'boot-1',
        }
        proj = rt.provider_launch_projection(director)
        self.assertNotIn('advisorModel', proj['settings'])
        hooks = proj['settings'].get('hooks') or {}
        self.assertIn('PreCompact', hooks)
        self.assertIn('SessionStart', hooks)
        argv = rt.provider_argv(director)
        self.assertNotIn('--advisor', argv)
        settings_json = json.loads(argv[argv.index('--settings') + 1])
        self.assertNotIn('advisorModel', settings_json)
        self.assertIn('PreCompact', settings_json['hooks'])
        self.assertIn('SessionStart', settings_json['hooks'])

        # os Lead at Opus/medium, old record with the advisor on
        dev_lead = {
            'role': 'lead',
            'project': 'os',
            'worktree': '/home/j3w1/worktrees/os/lead',
            'branch': 'os/lead',
            'title': 'Lead',
            'advisor_enabled': True,
            'requested_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            'provider_session': '22222222-2222-2222-2222-222222222222',
            'status_nonce': 'b' * 32,
            'boot_id': 'boot-1',
        }
        dev_argv = rt.provider_argv(dev_lead)
        self.assertNotIn('--advisor', dev_argv)
        self.assertNotIn('advisorModel', json.loads(dev_argv[dev_argv.index('--settings') + 1]))

        # Small-repo Lead at Sonnet/medium, old record with the advisor on
        small_lead = dict(
            dev_lead,
            project='pod',
            worktree='/home/j3w1/worktrees/pod/lead',
            requested_route={'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'},
        )
        small_argv = rt.provider_argv(small_lead)
        self.assertNotIn('--advisor', small_argv)
        self.assertNotIn('advisorModel', json.loads(small_argv[small_argv.index('--settings') + 1]))

        # Old record with the advisor off
        disabled_lead = dict(small_lead, advisor_enabled=False)
        disabled_argv = rt.provider_argv(disabled_lead)
        self.assertNotIn('advisorModel', json.loads(disabled_argv[disabled_argv.index('--settings') + 1]))

        # Old record naming an advisor model
        override_lead = dict(small_lead, advisor_model='claude-fable-5-2')
        override_argv = rt.provider_argv(override_lead)
        self.assertNotIn('advisorModel', json.loads(override_argv[override_argv.index('--settings') + 1]))

    def test_pes874_autocompact_330k_scoped_to_director_dev_and_pod_leads_on_claude(self):
        import om_admin_fam_pod as fam_pod
        import om_orca_proc as orca_proc

        self.assertEqual(rt.CLAUDE_AUTOCOMPACT_WINDOW, '330k')
        self.assertIn('--autocompact', orca_proc.PROVIDER_FLAGS['claude'])
        self.assertNotIn('--autocompact', orca_proc.PROVIDER_FLAGS['codex'])
        self.assertNotIn('--autocompact', orca_proc.PROVIDER_FLAGS['hermes'])

        base = {
            'branch': 'os/lead',
            'title': 'Lead',
            'provider_session': '11111111-1111-1111-1111-111111111111',
            'status_nonce': 'a' * 32,
            'boot_id': 'boot-1',
        }
        claude_opus = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}
        claude_sonnet = {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'}
        codex_route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}

        # Scoped Claude seats include --autocompact 330k.
        self.assertEqual(rt.claude_autocompact_window('director', None, claude_opus), '330k')
        scoped = (
            dict(base, role='director', project='os', branch=rt.DIRECTOR_BRANCH,
                 title='Director', worktree='/home/j3w1/worktrees/os/director',
                 requested_route=claude_opus),
            dict(base, role='lead', project='os',
                 worktree='/home/j3w1/worktrees/os/lead', requested_route=claude_opus),
            dict(base, role='lead', project='pod',
                 worktree='/home/j3w1/worktrees/pod/lead', requested_route=claude_opus),
            dict(base, role='lead', project='pod',
                 worktree='/home/j3w1/worktrees/pod/lead', requested_route=claude_sonnet),
        )
        for row in scoped:
            with self.subTest(role=row['role'], project=row['project'], model=row['requested_route']['model']):
                argv = rt.provider_argv(row)
                idx = argv.index('--autocompact')
                self.assertEqual(argv[idx + 1], '330k')
                cmd = rt._role_launch_command(row)
                self.assertIn('--autocompact 330k', cmd)

        # Other standing leads and Codex routes stay unchanged (no --autocompact).
        unchanged = (
            dict(base, role='lead', project='theme',
                 worktree='/home/j3w1/worktrees/theme/lead', requested_route=claude_sonnet),
            dict(base, role='lead', project='sample-repo',
                 worktree='/home/j3w1/worktrees/sample-repo/lead', requested_route=claude_opus),
            dict(base, role='director', project='os', branch=rt.DIRECTOR_BRANCH,
                 title='Director', worktree='/home/j3w1/worktrees/os/director',
                 requested_route=codex_route),
            dict(base, role='lead', project='os',
                 worktree='/home/j3w1/worktrees/os/lead', requested_route=codex_route),
            dict(base, role='lead', project='pod',
                 worktree='/home/j3w1/worktrees/pod/lead', requested_route=codex_route),
        )
        for row in unchanged:
            with self.subTest(role=row['role'], project=row['project'], agent=row['requested_route']['agent']):
                argv = rt.provider_argv(row)
                self.assertNotIn('--autocompact', argv)

        # Non-standing roles stay unchanged.
        for role in ('coordinator', 'analyst', 'designer', 'worker'):
            self.assertIsNone(rt.claude_autocompact_window(role, 'os', claude_opus))
            self.assertIsNone(rt.claude_autocompact_window(role, 'pod', claude_opus))
        coord_spec = fam_pod.coordinator_launch_spec(
            {'requested': claude_opus},
            {'coordinator': 'claude', 'project': 'os', 'task': 'demo',
             'worktree': '/home/j3w1/worktrees/os/demo', 'title': 'Demo',
             'status_nonce': 'c' * 32, 'requested_provider_session': base['provider_session']},
        )
        self.assertNotIn('--autocompact', coord_spec['argv'])

    def test_orca_proc_provider_flags_allow_claude_autocompact_only(self):
        import om_orca_proc as orca_proc

        session = '11111111-1111-1111-1111-111111111111'
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            proc = root / 'proc'
            fake_claude = root / 'claude'
            fake_claude.write_text('#!/bin/sh\n')
            fake_claude.chmod(0o755)
            worktree = root / 'wt'
            worktree.mkdir()
            session_file = root / 'projects' / 'wt' / f'{session}.jsonl'
            session_file.parent.mkdir(parents=True)
            session_file.write_text('{}\n')
            session_file.chmod(0o600)
            pdir = proc / '41'
            (pdir / 'fd').mkdir(parents=True)
            (pdir / 'exe').symlink_to(fake_claude)
            (pdir / 'cwd').symlink_to(worktree)
            (pdir / 'fd' / '3').symlink_to(session_file)
            (pdir / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_autocompact\0')
            (pdir / 'stat').write_text('41 (claude) S 1 41 41 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 555 0 0\n')

            item = {'agent': 'claude', 'handle': 'term_autocompact', 'worktree': str(worktree)}
            extra = ('--strict-mcp-config', '--mcp-config', '--disallowed-tools')
            with (patch.object(rt, 'agent_executable', return_value=str(fake_claude)),
                  patch.object(orca_proc.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(orca_proc, '_start', return_value=555)):
                for argv, expect_flag in (
                    ([str(fake_claude), '--model', 'claude-opus-5-5', '--effort', 'medium',
                      '--resume', session, '--autocompact', '330k', '--settings', '{}',
                      *rt.role_mcp_flags('director', 'claude')], True),
                    ([str(fake_claude), '--model', 'claude-opus-5-5', '--effort', 'medium',
                      '--resume', session, '--autocompact=330k', '--settings', '{}',
                      *rt.role_mcp_flags('director', 'claude')], True),
                    ([str(fake_claude), '--model', 'claude-opus-5-5', '--effort', 'medium',
                      '--resume', session, '--settings', '{}',
                      *rt.role_mcp_flags('director', 'claude')], False),
                ):
                    with self.subTest(argv=argv):
                        (pdir / 'cmdline').write_bytes(os.fsencode('\0'.join(argv) + '\0'))
                        found = orca_proc.Native.process(
                            item, processes={'41': 555}, proc=proc,
                            check_session=lambda _cand: True, extra_flags=extra,
                        )
                        self.assertEqual(found['session'], session)
                        self.assertEqual('--autocompact' in found['provider_flags'], expect_flag)

                bad_argv = [str(fake_claude), '--model', 'claude-opus-5-5', '--effort', 'medium',
                            '--resume', session, '--autocompact', '330k', '--unknown-flag', '1',
                            '--settings', '{}', *rt.role_mcp_flags('director', 'claude')]
                (pdir / 'cmdline').write_bytes(os.fsencode('\0'.join(bad_argv) + '\0'))
                with self.assertRaises(orca_proc.Hold):
                    orca_proc.Native.process(
                        item, processes={'41': 555}, proc=proc,
                        check_session=lambda _cand: True, extra_flags=extra,
                    )

                # Codex accepts its own flags and still rejects --autocompact.
                codex_ok = [str(fake_claude), '--model', 'gpt-6.2-sol', 'resume', session]
                codex_bad = [str(fake_claude), '--model', 'gpt-6.2-sol', '--autocompact', '330k',
                             'resume', session]
                with patch('om_coordinator_launch.codex_runtime_paths', return_value=(fake_claude, fake_claude)):
                    (pdir / 'cmdline').write_bytes(os.fsencode('\0'.join(codex_ok) + '\0'))
                    found_codex = orca_proc.Native.process(
                        {'agent': 'codex', 'handle': 'term_autocompact', 'worktree': str(worktree)},
                        processes={'41': 555}, proc=proc, check_session=lambda _cand: True,
                    )
                    self.assertEqual(found_codex['session'], session)
                    (pdir / 'cmdline').write_bytes(os.fsencode('\0'.join(codex_bad) + '\0'))
                    with self.assertRaises(orca_proc.Hold):
                        orca_proc.Native.process(
                            {'agent': 'codex', 'handle': 'term_autocompact', 'worktree': str(worktree)},
                            processes={'41': 555}, proc=proc, check_session=lambda _cand: True,
                        )

    def test_hq2_role_mcp_flags_director_lead_and_no_mcp(self):
        dir_claude = rt.role_mcp_flags('director', 'claude')
        self.assertIn('--strict-mcp-config', dir_claude)
        cfg = json.loads(dir_claude[dir_claude.index('--mcp-config') + 1])
        self.assertEqual(cfg, {'mcpServers': {}})
        disallowed = dir_claude[dir_claude.index('--disallowed-tools') + 1]
        self.assertIn('mcp__om-browser', disallowed)
        self.assertEqual(disallowed, 'mcp__om-browser')

        dir_codex = rt.role_mcp_flags('director', 'codex')
        self.assertEqual(dir_codex, [
            '--config', 'mcp_servers.om-browser.enabled=false',
        ])

        lead_claude = rt.role_mcp_flags('lead', 'claude')
        self.assertIn(rt.EMPTY_CLAUDE_MCP_CONFIG, lead_claude)
        self.assertNotIn('OM_BROWSER_LAZY_TOOLS', ' '.join(lead_claude))
        lead_codex = rt.role_mcp_flags('lead', 'codex')
        self.assertEqual(lead_codex, [
            '--config', 'mcp_servers.om-browser.enabled=false',
        ])

        no_mcp = rt.role_mcp_flags('director', 'claude', mcp=False)
        self.assertIn(rt.EMPTY_CLAUDE_MCP_CONFIG, no_mcp)
        self.assertNotIn('OM_BROWSER_LAZY_TOOLS', ' '.join(no_mcp))

    def test_orca_pane_identity_proves_live_pane_and_refuses_mismatches_and_duplicates(self):
        session = '6e839a47-8a72-46ba-bedc-9fe639edee25'
        other = '22222222-2222-4222-8222-222222222222'
        worktree = '/home/j3w1/worktrees/os/chat-reselect-886'
        run_id = 'run_3e5a4155d224'
        terminal = {
            'handle': 'term_3a048b58-d130-4c40-8c0e-3736c211689e',
            'incarnationId': '9670480f-2cef-4aa4-902f-9f9c704af3be',
            'worktreeId': 'repo::' + worktree,
            'worktreePath': worktree,
            'tabId': 'tab-1',
            'leafId': 'leaf-1',
            'executionHostId': 'local',
            'agentIdentity': 'antigravity',
            'connected': True,
            'orphaned': False,
        }
        agent_row = {
            'orcaSessionId': session,
            'kind': 'terminal',
            'agent': 'antigravity',
            'worktreeId': 'repo::' + worktree,
            'hostId': 'local',
            'paneKey': 'tab-1:leaf-1',
        }
        state = {
            'agents': [dict(agent_row)],
            'truncated': False,
            'run': {'id': run_id, 'coordinator_handle': terminal['handle']},
            'terminals': [dict(terminal)],
            'workers': [],
        }

        def read(*words):
            if words[:2] == ('agent', 'list'):
                return {'ok': True, 'result': {'agents': state['agents'], 'truncated': state['truncated']}}
            if words[:2] == ('orchestration', 'run-show'):
                return {'ok': True, 'result': {'run': state['run']}}
            if words[:2] == ('terminal', 'list'):
                return {'ok': True, 'result': {'terminals': state['terminals'], 'truncated': False}}
            if words[:2] == ('orchestration', 'worker-list'):
                return {'ok': True, 'result': {'workers': state['workers']}}
            raise AssertionError(words)

        # 1. Idle Neon pane proved purely from Orca records (no /proc exe, argv, or fd inspection).
        proved = rt.orca_pane_identity(
            read, terminal,
            expected_agent='antigravity', expected_worktree=worktree, expected_run=run_id,
            check_unique_objective=True,
        )
        self.assertEqual({
            'handle': terminal['handle'], 'agent': 'antigravity', 'session': session,
            'worktree': worktree, 'pane_key': 'tab-1:leaf-1', 'run': run_id,
        }, proved)

        # 2. Foreign session refused.
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal, expected_session=other)
        self.assertEqual('foreign_uuid', err.exception.reason)

        # 3. Wrong worktree refused (terminal or agent row).
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal, expected_worktree='/home/j3w1/worktrees/os/other')
        self.assertEqual('worktree_mismatch', err.exception.reason)

        # 4. Wrong Run refused.
        state['run'] = {'id': run_id, 'coordinator_handle': 'term_other'}
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal, expected_run=run_id)
        self.assertEqual('run_mismatch', err.exception.reason)
        state['run'] = {'id': run_id, 'coordinator_handle': terminal['handle']}

        # 5. Dead / disconnected / orphaned / non-local pane refused.
        for bad in ({'connected': False}, {'orphaned': True}, {'executionHostId': 'remote'}):
            with self.subTest(bad=bad), self.assertRaises(rt.RecordError) as err:
                rt.orca_pane_identity(read, {**terminal, **bad})
            self.assertEqual('pane_dead', err.exception.reason)

        # 6. Second live pane sharing the same conversation (orcaSessionId) refused.
        state['agents'] = [dict(agent_row), {**agent_row, 'paneKey': 'tab-2:leaf-2'}]
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal)
        self.assertEqual('duplicate_session', err.exception.reason)
        state['agents'] = [dict(agent_row)]

        # 7. Second live unsupervised agent pane in the same objective worktree refused;
        #    unsupervised 'retained' or 'reclaimable' worker rows still refused; active supervised worker allowed.
        second_pane = {**terminal, 'handle': 'term_second', 'tabId': 'tab-2', 'leafId': 'leaf-2'}
        state['terminals'] = [dict(terminal), second_pane]
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal, expected_run=run_id, check_unique_objective=True)
        self.assertEqual('duplicate_objective', err.exception.reason)
        for bad_state in ('retained', 'reclaimable', 'release_pending', 'released', None):
            state['workers'] = [{'agentTerminalHandle': 'term_second', 'terminalState': bad_state}]
            with self.subTest(terminalState=bad_state), self.assertRaises(rt.RecordError) as err:
                rt.orca_pane_identity(read, terminal, expected_run=run_id, check_unique_objective=True)
            self.assertEqual('duplicate_objective', err.exception.reason)
        state['workers'] = [{'agentTerminalHandle': 'term_second', 'terminalState': 'active'}]
        self.assertEqual(session, rt.orca_pane_identity(
            read, terminal, expected_run=run_id, check_unique_objective=True,
        )['session'])
        # Paginated/truncated worker-list fails closed as orca_unavailable.
        orig_read = read
        def paged_read(*words):
            if words[:2] == ('orchestration', 'worker-list'):
                return {'ok': True, 'result': {'workers': state['workers'], 'page': {'hasMore': True, 'nextCursor': 'c2'}}}
            return orig_read(*words)
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(paged_read, terminal, expected_run=run_id, check_unique_objective=True)
        self.assertEqual('orca_unavailable', err.exception.reason)
        state['terminals'] = [dict(terminal)]
        state['workers'] = []

        # 8. Truncated agent list or row missing kind/agent refused.
        state['truncated'] = True
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal)
        self.assertEqual('orca_unavailable', err.exception.reason)
        state['truncated'] = False
        state['agents'] = [{k: v for k, v in agent_row.items() if k != 'kind'}]
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal)
        self.assertEqual('no_session', err.exception.reason)
        state['agents'] = [{k: v for k, v in agent_row.items() if k != 'agent'}]
        with self.assertRaises(rt.RecordError) as err:
            rt.orca_pane_identity(read, terminal)
        self.assertEqual('agent_mismatch', err.exception.reason)

    def test_om_seat_browser_policy_and_claude_fences(self):
        off = ('none', ())
        expected = {
            'director': (off, True),
            'lead': (off, True),
            'coordinator': (off, True),
            'analyst': (off, False),
            'hermes': (('full', None), False),
            'owner': (('full', None), False),
        }
        self.assertEqual(set(rt.ROLE_BROWSER_POLICY), set(expected))
        for role, (main, strict) in expected.items():
            with self.subTest(role=role):
                policy = rt.ROLE_BROWSER_POLICY[role]
                self.assertEqual(policy['servers'].get('om-browser', off), main)
                self.assertEqual(policy['servers'], {} if main == off else {'om-browser': main})
                self.assertEqual(rt.browser_server_env(role, 'om-browser'), {'OM_BROWSER_SCOPE': main[0]})
                self.assertEqual(rt.role_browser_env(role),
                                 {'OM_BROWSER_SCOPE': main[0], 'OM_BROWSER_ROLE': role.capitalize()})
                self.assertEqual('--strict-mcp-config' in rt.role_mcp_flags(role, 'claude'), strict)
        self.assertEqual(rt.ROLE_BROWSER_POLICY['analyst']['claude_fences'], ('--settings',))

    def test_lazy_tools_for_full_access_and_scope_refusal_for_restricted_seats(self):
        from importlib import machinery, util
        from om_browser_ctl import policy as browser_policy

        adapter_path = support.ROOT / 'kit/bin/om-browser-mcp'
        loader = machinery.SourceFileLoader('om_browser_mcp_roles_regression', str(adapter_path))
        spec = util.spec_from_loader(loader.name, loader)
        mcp = util.module_from_spec(spec)
        loader.exec_module(mcp)

        full_tools = (
            [dict(tool) for tool in browser_policy.OM_TOOLS]
            + [dict(browser_policy.PHONE_TOOL)]
            + [{'name': name} for name in sorted(browser_policy.ENGINE_TOOLS)]
        )

        def filter_names(env: dict[str, str]) -> list[str]:
            with patch.object(mcp.IdentityReadback, 'refresh'):
                adapter = mcp.Adapter(path='/dev/null', environ=env, instance=mcp.instances.MAIN)
            return [tool['name'] for tool in adapter._filter_tools_list(full_tools)]

        self.assertEqual(filter_names({'OM_BROWSER_SCOPE': 'none', 'OM_BROWSER_LAZY_TOOLS': '0'}), [])

        for seat in ('hermes', 'owner'):
            for server in ('om-browser',):
                env = rt.browser_server_env(seat, server)
                self.assertEqual(env, {'OM_BROWSER_SCOPE': 'full'})
                self.assertEqual(filter_names(env), ['browser_status', 'browser_guide', 'browser_activate_tools'])
        for seat in ('lead', 'coordinator', 'analyst', 'director'):
            server = 'om-browser'
            env = rt.browser_server_env(seat, server)
            self.assertEqual(env, {'OM_BROWSER_SCOPE': 'none'})
            self.assertEqual(filter_names(env), [])

    def test_director_and_lead_launch_with_strict_empty_config_even_with_user_servers(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, HOME=folder):
            user = pathlib.Path(folder) / '.claude.json'
            user.write_text(json.dumps({'mcpServers': {'foreign': {'command': 'fixture'}}}))
            for role in ('director', 'lead'):
                flags = rt.role_mcp_flags(role, 'claude')
                self.assertEqual(flags, ['--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                                         '--disallowed-tools', 'mcp__om-browser'])
                self.assertIn('foreign', json.loads(user.read_text())['mcpServers'])
                self.assertEqual(rt.role_mcp_flags(role, 'codex'),
                                 ['--config', 'mcp_servers.om-browser.enabled=false'])

    def test_r3_antigravity_standing_roles_refused_fail_closed(self):
        for role, project in (('director', 'os'), ('lead', 'os')):
            row = {
                'role': role,
                'project': project,
                'worktree': f'/home/j3w1/worktrees/{project}/{role}',
                'branch': rt.DIRECTOR_BRANCH if role == 'director' else 'os/lead',
                'title': 'Director' if role == 'director' else 'Lead',
                'requested_route': {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'},
            }
            with self.assertRaises(rt.RoleProblem) as ctx:
                rt.provider_argv(row)
            self.assertEqual(ctx.exception.code, 'mcp_scope_unenforceable')

    def test_agy_display_never_misroutes_to_codex(self):
        called = []
        route, session = rt.read_antigravity_display(lambda *a, **kw: called.append(a), 'term_agy1')
        self.assertEqual((route, session), (None, None))
        self.assertEqual(called, [])

    def test_claude_and_codex_display_parsers_and_rate_limits(self):
        codex_screen = [
            '› hello',
            'gpt-6.2-sol high · 11111111-2222-3333-4444-555555555555 · 5h 90% left · weekly 40% left',
        ]
        route, sess = rt.codex_footer(codex_screen)
        self.assertEqual(route, {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'})
        self.assertEqual(sess, '11111111-2222-3333-4444-555555555555')
        usage = rt.codex_usage(codex_screen)
        self.assertEqual(usage['windows']['weekly']['remaining_percent_rounded'], 40)

        claude_screen = [
            '──────────────',
            '❯ ready',
            '──────────────',
            'Opus 5.5 · medium',
        ]
        croute, csess = rt.claude_display(claude_screen)
        self.assertEqual(croute, {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'})
        self.assertIsNone(csess)

        future = time.time() + 3600
        limits = rt.status_rate_limits({'seven_day': {'used_percentage': 55.0, 'resets_at': future}})
        self.assertIn('seven_day', limits)
        obs = rt.usage_observation({'seven_day': {'used_percentage': 100.0, 'resets_at': future}}, time.time())
        self.assertEqual(obs['state'], 'window_exhausted')

    def test_a_truncated_screen_still_gives_its_footer_only_while_it_is_the_current_bottom(self):
        tail = ['• earlier work', '› Ask Codex to do anything',
                'gpt-6.2-sol high · 11111111-2222-3333-4444-555555555555 · weekly 40% left']
        handle = 'term_codex1'

        def frame(**kw):
            base = {'handle': handle, 'status': 'running', 'tail': tail, 'truncated': True, 'limited': False,
                    'oldestCursor': '0', 'nextCursor': '2', 'latestCursor': '2', 'source': 'screen'}
            base.update(kw)
            return base

        def reader(shown):
            return lambda *args, **kw: {'ok': True, 'result': {'terminal': shown}}
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        # Orca cut the oldest rows of a long screen: the footer is the live bottom row, so both readers take it
        self.assertEqual(rt.read_codex_display(reader(frame()), handle)[0], route)
        self.assertEqual(rt.read_codex_footer(reader(frame()), handle),
                         (route, '11111111-2222-3333-4444-555555555555'))
        # any other truncated frame may miss the footer: refused as before
        for other in (frame(nextCursor='1'), frame(limited=True), frame(source='buffer'), frame(latestCursor=None),
                      frame(latestCursor='', nextCursor='')):
            self.assertEqual(rt.read_codex_display(reader(other), handle), (None, None), other)
            self.assertEqual(rt.read_codex_footer(reader(other), handle), (None, None), other)
        self.assertFalse(rt.complete_display_screen(frame(handle='term_other'), handle))
        self.assertFalse(rt.complete_display_screen(frame(tail=[]), handle))


class RolesThinLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.folders = support.role_folders(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = st.Store(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_release_census_holds_during_direct_first_launch(self):
        from om_admin_callers import release_seat_admission

        native = FakeNative(live=False)
        reports = []
        orca = native.orca

        def observe(*words, **kwargs):
            if words[:2] == ('terminal', 'create'):
                self.assertFalse(native.live)
                reports.append(release_seat_admission(types.SimpleNamespace(store=self.store)))
            if words[:2] == ('orchestration', 'run-create'):
                self.assertTrue(native.live)
                reports.append(release_seat_admission(types.SimpleNamespace(store=self.store)))
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=observe):
            result = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        held = {'ok': True, 'inventory_complete': False,
                'seats': [{'seat': 'pod lead', 'passed': False, 'reason': 'seat_unsettled'}]}
        self.assertEqual(reports, [held, held])
        self.assertTrue(result['ok'])
        self.assertEqual(result['record']['state'], 'running')
        self.assertIsNone(result['record']['pending'])

    def test_direct_first_launch_retains_intent_after_unconfirmed_close(self):
        native = FakeNative(live=False, fail_run_bind=True)
        orca = native.orca

        def unconfirmed_close(*words, **kwargs):
            if words[:2] == ('terminal', 'close'):
                return {'ok': False, 'outage': True}
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=unconfirmed_close):
            with self.assertRaisesRegex(rt.RoleProblem, 'did not bind a Run'):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            held = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        pending = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)['pending']
        self.assertEqual(pending['route']['agent'], 'claude')
        self.assertEqual(pending['pane']['terminal'], 'term_role1234')
        self.assertEqual(pending['runtime'], native.runtime)
        self.assertEqual(held['code'], 'role_launch_pending')
        self.assertEqual(native.creates, 1)

    def test_direct_first_launch_reconcile_requires_workspace_and_session_absence(self):
        from om_admin_callers import release_seat_admission

        native = FakeNative(live=False, fail_run_bind=True)
        orca = native.orca

        def reply(*words, **kwargs):
            if words[:2] == ('terminal', 'close'):
                return {'ok': False, 'outage': True}
            if (words[:2] == ('terminal', 'show') and native.runtime != 'rt-test'
                    and words[words.index('--terminal') + 1] == 'term_role1234'):
                return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                        '_meta': {'runtimeId': native.runtime}}
            if words[:2] == ('terminal', 'list') and '--include-visual-layouts' in words:
                result = orca(*words, **kwargs)
                result['result']['visualLayouts'] = [{
                    'worktreePath': native.pane['worktreePath'],
                    'root': {'type': 'group', 'tabs': [{'tabId': native.pane['tabId']}]},
                }] if native.live else []
                return result
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=reply):
            with self.assertRaisesRegex(rt.RoleProblem, 'did not bind a Run'):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            native.runtime = 'rt-new'
            native.pane.update(handle='term_reattached', incarnationId='inc-reattached')
            with patch.object(rt, '_prove_session_absent', return_value=False) as prove:
                held = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native)
                self.assertEqual(held['code'], 'role_launch_pending')
                self.assertFalse(release_seat_admission(types.SimpleNamespace(store=self.store))['inventory_complete'])
                prove.assert_not_called()

                native.live = False
                self.assertEqual(rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native)['code'],
                                 'role_launch_pending')
                checked = prove.call_args.args[0]
                self.assertEqual(checked['terminal'], 'term_role1234')
                self.assertEqual(checked['provider_session'], held['record']['pending']['provider_session'])
                prove.return_value = True
                result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native)
        self.assertIsNone(result['record']['pending'])
        self.assertTrue(release_seat_admission(types.SimpleNamespace(store=self.store))['inventory_complete'])

    def test_direct_first_launch_confirmed_close_clears_intent_after_a_competing_write(self):
        native = FakeNative(live=False)
        orca = native.orca

        def migrate_after_create(*words, **kwargs):
            reply = orca(*words, **kwargs)
            if words[:2] == ('terminal', 'create'):
                rt.RoleRecords(self.store).change('lead', 'pod', lambda row: row.update(advisor_enabled=True))
            return reply

        with patch.object(native, 'orca', side_effect=migrate_after_create):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(failure.exception.code, 'role_record_changed')
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertTrue(record['advisor_enabled'])
        self.assertIsNone(record['pending'])
        self.assertIsNone(record.get('run'))
        self.assertFalse(native.live)
        self.assertTrue(rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)['ok'])

    def test_direct_first_launch_keeps_native_run_recovery_request(self):
        native = FakeNative(live=False)
        orca = native.orca
        request = '11111111-1111-4111-8111-111111111111'

        def unresolved_run(*words, **kwargs):
            if words[:2] == ('orchestration', 'run-create'):
                return {'ok': False, 'code': 'runtime_timeout', 'outage': True, 'run_request': request}
            if words[:2] == ('terminal', 'close'):
                return {'ok': False, 'outage': True}
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=unresolved_run):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertEqual(failure.exception.outcome, 'unknown')
        self.assertEqual(record['pending']['run_request'], request)

    def test_direct_first_launch_does_not_close_a_pane_with_an_uncertain_run(self):
        native = FakeNative(live=False)
        orca = native.orca
        request = '11111111-1111-4111-8111-111111111111'

        def unresolved_run(*words, **kwargs):
            if words[:2] == ('orchestration', 'run-create'):
                return {'ok': False, 'code': 'runtime_timeout', 'outage': True, 'run_request': request}
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=unresolved_run):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertEqual(failure.exception.outcome, 'unknown')
        self.assertEqual(record['pending']['run_request'], request)
        self.assertFalse(any(words[:2] == ('terminal', 'close') for words, _ in native.calls))
        self.assertTrue(native.live)

    def test_direct_first_launch_publishes_bound_run_after_a_competing_write(self):
        native = FakeNative(live=False)
        orca = native.orca

        def migrate_after_bind(*words, **kwargs):
            reply = orca(*words, **kwargs)
            if words[:2] == ('orchestration', 'run-create'):
                rt.RoleRecords(self.store).change('lead', 'pod', lambda row: row.update(advisor_enabled=True))
            return reply

        with patch.object(native, 'orca', side_effect=migrate_after_bind):
            result = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        record = result['record']
        self.assertEqual(record['run'], native.next_run_id)
        self.assertEqual(native.runs[record['run']]['coordinator_handle'], record['terminal'])
        self.assertTrue(record['advisor_enabled'])
        self.assertIsNone(record['pending'])
        self.assertTrue(native.live)

    def test_definite_first_create_refusal_releases_intent_after_a_competing_write(self):
        native = FakeNative(live=False)
        orca = native.orca

        def refuse_create(*words, **kwargs):
            if words[:2] == ('terminal', 'create'):
                rt.RoleRecords(self.store).change('lead', 'pod', lambda row: row.update(advisor_enabled=True))
                return {'ok': False, 'outage': False, 'code': 'invalid_argument'}
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=refuse_create):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(failure.exception.code, 'launch_failed')
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertTrue(record['advisor_enabled'])
        self.assertIsNone(record['pending'])
        self.assertFalse(native.live)
        self.assertTrue(rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)['ok'])

    def test_first_resume_retries_fresh_when_failed_launch_left_no_session(self):
        import shlex

        native = FakeNative(live=False, fail_run_bind=True)
        with self.assertRaises(rt.RoleProblem):
            rt.lifecycle('resume', 'lead', 'pod', store=self.store, native=native)
        native.fail_run_bind = False
        self.assertTrue(rt.lifecycle('resume', 'lead', 'pod', store=self.store, native=native)['ok'])
        creates = [words for words, write in native.calls if write and words[:2] == ('terminal', 'create')]
        self.assertEqual(len(creates), 2)
        for words in creates:
            args = shlex.split(words[words.index('--command') + 1])
            self.assertIn('--session-id', args)
            self.assertNotIn('--resume', args)

    def test_direct_first_launch_recovers_missing_and_cross_boot_pane_receipts(self):
        from om_admin_callers import release_seat_admission

        old_boot = '11111111-1111-4111-8111-111111111111'
        new_boot = '22222222-2222-4222-8222-222222222222'
        for project, receipt, runtime_changed in (('pod', False, False), ('demo-app', True, False),
                                                  ('theme', False, True)):
            with self.subTest(receipt=receipt, runtime_changed=runtime_changed):
                native = FakeNative(live=False, fail_run_bind=True)
                orca = native.orca

                def reply(*words, **kwargs):
                    if words[:2] == ('terminal', 'create') and not receipt:
                        if runtime_changed:
                            native.runtime = 'rt-during-create'
                        return {'ok': False, 'outage': True, 'code': 'runtime_timeout'}
                    if words[:2] == ('terminal', 'close'):
                        return {'ok': False, 'outage': True}
                    if words[:2] == ('terminal', 'show'):
                        return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                                '_meta': {'runtimeId': native.runtime}}
                    result = orca(*words, **kwargs)
                    if words[:2] == ('terminal', 'list') and '--include-visual-layouts' in words:
                        result['result']['visualLayouts'] = []
                    return result

                records = rt.RoleRecords(self.store)
                with (patch.object(native, 'orca', side_effect=reply),
                      patch.object(rt.st, 'boot_id', return_value=old_boot) as boot,
                      patch.object(rt, '_scan_owner_processes', return_value=[]) as scan):
                    with self.assertRaises(rt.RoleProblem):
                        rt.lifecycle('start', 'lead', project, store=self.store, native=native)
                    before = records.get('lead', project, include_unstarted=True)
                    native.live = False
                    held = rt.lifecycle('reconcile', 'lead', project, store=self.store, native=native)
                    self.assertEqual(held['code'], 'role_launch_pending')
                    scan.assert_not_called()
                    native.runtime = 'rt-replacement'
                    boot.return_value = new_boot if receipt else old_boot
                    scan.return_value = [{'holds_session': True, 'holds_handle': False}]
                    held = rt.lifecycle('reconcile', 'lead', project, store=self.store, native=native)
                    self.assertEqual(held['code'], 'role_launch_pending')
                    self.assertFalse(release_seat_admission(types.SimpleNamespace(store=self.store))['inventory_complete'])
                    scan.return_value = []
                    settled = rt.lifecycle('reconcile', 'lead', project, store=self.store, native=native)
                self.assertIsNone(settled['record']['pending'])
                self.assertEqual(scan.call_args.kwargs['session'], before['pending']['provider_session'])
                history = settled['record']['runtime_history'][-1]
                self.assertEqual(history['pending_runtime'], 'rt-during-create' if runtime_changed else 'rt-test')
                self.assertEqual(history['pending_dispatch_runtime'], 'rt-test')
                self.assertEqual(history['pending_boot_id'], old_boot)

    def test_first_launch_failed_run_bind_does_not_close_replacement_incarnation(self):
        native = FakeNative(live=False, fail_run_bind=True)
        orca = native.orca

        def replace_after_bind(*words, **kwargs):
            reply = orca(*words, **kwargs)
            if words[:2] == ('orchestration', 'run-create'):
                native.pane.update(incarnationId='replacement-incarnation')
            return reply

        with patch.object(native, 'orca', side_effect=replace_after_bind):
            with self.assertRaises(rt.RoleProblem):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertTrue(native.live)
        self.assertFalse(any(words[:2] == ('terminal', 'close') for words, _ in native.calls))
        self.assertEqual(record['pending']['pane']['incarnation'], 'inc-1')

    def test_owner_reconcile_reports_success_after_settling_first_launch(self):
        native = FakeNative(live=False, fail_run_bind=True)
        orca = native.orca

        def reply(*words, **kwargs):
            if words[:2] == ('terminal', 'close'):
                return {'ok': False, 'outage': True}
            if words[:2] == ('terminal', 'show') and native.runtime == 'rt-after':
                return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                        '_meta': {'runtimeId': native.runtime}}
            result = orca(*words, **kwargs)
            if '--include-visual-layouts' in words:
                result['result']['visualLayouts'] = []
            return result

        with (patch.object(native, 'orca', side_effect=reply),
              patch.object(rt.st, 'Store', return_value=self.store),
              patch.object(rt, 'Native', return_value=native),
              patch.object(rt, '_scan_owner_processes', return_value=[]),
              contextlib.redirect_stdout(io.StringIO()) as stdout):
            with self.assertRaises(rt.RoleProblem):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            native.live = False
            native.runtime = 'rt-after'
            code = rt.main(['lead', 'pod', 'reconcile', '--json', 'apply'])
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result['code'], 'first_launch_settled')
        self.assertIn('Start the seat again', result['message'])
        self.assertIsNone(result['record']['pending'])
        self.assertEqual(result['record']['runtime_history'][-1]['kind'], 'pending_abandoned')

    def test_owner_start_reports_unknown_when_created_pane_receipt_is_lost(self):
        native = FakeNative(live=False)
        orca = native.orca

        def drop_create_receipt(*words, **kwargs):
            result = orca(*words, **kwargs)
            if words[:2] == ('terminal', 'create'):
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout'}
            return result

        with (patch.object(native, 'orca', side_effect=drop_create_receipt),
              patch.object(rt.st, 'Store', return_value=self.store),
              patch.object(rt, 'Native', return_value=native),
              contextlib.redirect_stdout(io.StringIO()) as stdout):
            code = rt.main(['lead', 'pod', 'start', '--json', 'apply'])
        result = json.loads(stdout.getvalue())
        pending = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)['pending']
        self.assertEqual(code, 1)
        self.assertTrue(native.live)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(result['record']['pending'], pending)
        self.assertEqual(pending['runtime'], native.runtime)

    def test_lost_successful_run_create_cannot_create_duplicate_on_retry(self):
        native = FakeNative(live=False)
        call = native.orca
        request = '11111111-1111-4111-8111-111111111111'

        def lose_run_reply(*words, **kwargs):
            if words[:2] == ('orchestration', 'request-show'):
                self.assertEqual(words[words.index('--request') + 1], request)
                return native.reply(requestId=request, method='orchestration.runCreate', state='completed')
            if words[:2] == ('orchestration', 'run-create') and '--retry-request' in words:
                self.assertEqual(words[words.index('--retry-request') + 1], request)
                return native.reply(run=native.runs['run_real-orca-001'])
            reply = call(*words, **kwargs)
            if words[:2] == ('orchestration', 'run-create'):
                native.next_run_id = 'run_would_be_duplicate'
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout', 'run_request': request}
            return reply

        with patch.object(native, 'orca', side_effect=lose_run_reply):
            with self.assertRaises(rt.RoleProblem) as problem:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            retry = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(list(native.runs), ['run_real-orca-001'])
        self.assertEqual(problem.exception.outcome, 'unknown')
        self.assertEqual(retry['code'], 'role_launch_pending')
        self.assertTrue(native.live)
        with (patch.object(native, 'orca', side_effect=lose_run_reply),
              patch.object(rt, 'standing_role_process',
                           return_value={'process': {'pid': 700, 'start_ticks': '11'},
                                         'handle': native.pane['handle']})):
            recovered = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertEqual(recovered['code'], 'first_launch_recovered')
        self.assertEqual(recovered['record']['run'], 'run_real-orca-001')
        self.assertEqual(list(native.runs), ['run_real-orca-001'])

    def test_owner_reconcile_settles_when_runtime_changes_between_reads(self):
        native = FakeNative(live=False, fail_run_bind=True)
        call = native.orca
        settling = False

        def change_runtime(*words, **kwargs):
            if words[:2] == ('terminal', 'close'):
                return {'ok': False, 'outage': True}
            if words[:2] == ('terminal', 'show') and native.runtime == 'rt-after':
                return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                        '_meta': {'runtimeId': native.runtime}}
            reply = call(*words, **kwargs)
            if '--include-visual-layouts' in words:
                reply['result']['visualLayouts'] = []
            if settling and words[:2] == ('terminal', 'list'):
                native.runtime = 'rt-after'
            return reply

        with (patch.object(native, 'orca', side_effect=change_runtime),
              patch.object(rt.st, 'Store', return_value=self.store),
              patch.object(rt, 'Native', return_value=native),
              patch.object(rt, '_scan_owner_processes', return_value=[]),
              contextlib.redirect_stdout(io.StringIO()) as output):
            with self.assertRaises(rt.RoleProblem):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            native.live = False
            settling = True
            code = rt.main(['lead', 'pod', 'reconcile', '--json', 'apply'])
        result = json.loads(output.getvalue())
        self.assertTrue(result['ok'] or result['outcome'] == 'held')
        self.assertEqual(code, 0 if result['record']['pending'] is None else 1)
        self.assertNotEqual(result['code'], 'rebind_record_unverified')

    def test_lost_create_remains_unknown_when_receipt_write_fails(self):
        native = FakeNative(live=False)
        call, write = native.orca, rt.st.write_atomic

        def lose_create_reply(*words, **kwargs):
            reply = call(*words, **kwargs)
            if words[:2] == ('terminal', 'create'):
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout'}
            return reply

        def fail_receipt(path, content, *args, **kwargs):
            row = json.loads(content)
            if (row.get('pending') or {}).get('runtime'):
                raise OSError('fixture receipt write failed')
            return write(path, content, *args, **kwargs)

        with (patch.object(native, 'orca', side_effect=lose_create_reply),
              patch.object(rt.st, 'write_atomic', side_effect=fail_receipt)):
            with self.assertRaises(rt.RoleProblem) as problem:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            status = rt.lifecycle('status', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(problem.exception.outcome, 'unknown')
        self.assertIsNotNone(problem.exception.record['pending'])
        self.assertEqual(status['native_state'], 'unknown')

    def test_first_launch_cannot_publish_a_run_from_a_displaced_runtime(self):
        native = FakeNative(live=False)
        call = native.orca

        def end_pane_after_bind(*words, **kwargs):
            reply = call(*words, **kwargs)
            if words[:2] == ('orchestration', 'run-create'):
                native.live = False
                native.runtime = 'rt-after'
            return reply

        with patch.object(native, 'orca', side_effect=end_pane_after_bind):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertEqual(failure.exception.outcome, 'unknown')
        self.assertNotEqual(record['state'], 'running')
        self.assertIsNotNone(record['pending'])

    def test_owner_reconcile_recovers_proved_run_after_publication_write_fails(self):
        native = FakeNative(live=False)
        write = rt.st.write_atomic

        def fail_running_publication(path, content, *args, **kwargs):
            if json.loads(content).get('state') == 'running':
                raise OSError('fixture publication write failed')
            return write(path, content, *args, **kwargs)

        with patch.object(rt.st, 'write_atomic', side_effect=fail_running_publication):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(failure.exception.outcome, 'unknown')
        pending = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)['pending']
        self.assertIn(native.next_run_id, json.dumps(pending))
        with (patch.object(rt.st, 'Store', return_value=self.store),
              patch.object(rt, 'Native', return_value=native),
              patch.object(rt, 'standing_role_process',
                           return_value={'process': {'pid': 700, 'start_ticks': '11'},
                                         'handle': native.pane['handle']}),
              contextlib.redirect_stdout(io.StringIO()) as output):
            code = rt.main(['lead', 'pod', 'reconcile', '--json', 'apply'])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result['record']['run'], native.next_run_id)
        self.assertIsNone(result['record']['pending'])
        self.assertEqual(len(native.runs), 1)

    def test_first_launch_rechecks_the_pane_after_reading_an_unbound_run(self):
        for project, at_close in (('pod', False), ('demo-app', True)):
            with self.subTest(at_close=at_close):
                native = FakeNative(live=False, fail_run_bind=at_close)
                call = native.orca
                run_dispatched = False

                def replace_during_run_read(*words, **kwargs):
                    nonlocal run_dispatched
                    reply = call(*words, **kwargs)
                    if words[:2] == ('orchestration', 'run-create'):
                        run_dispatched = True
                    if words[:2] == ('orchestration', 'run-current') and run_dispatched == at_close:
                        native.pane['incarnationId'] = 'inc-replacement'
                    return reply

                with patch.object(native, 'orca', side_effect=replace_during_run_read):
                    with self.assertRaises(rt.RoleProblem) as failure:
                        rt.lifecycle('start', 'lead', project, store=self.store, native=native)
                pending = rt.RoleRecords(self.store).get('lead', project, include_unstarted=True)['pending']
                self.assertEqual(failure.exception.outcome, 'unknown')
                self.assertEqual(run_dispatched, at_close)
                self.assertIs(pending['run_dispatched'], at_close)
                self.assertEqual(pending['pane']['incarnation'], 'inc-1')
                self.assertFalse(any(words[:2] == ('terminal', 'close') for words, _ in native.calls))
                self.assertTrue(native.live)

    def test_first_launch_does_not_adopt_a_run_unrelated_to_saved_request(self):
        native = FakeNative(live=False)
        call = native.orca
        request = '11111111-1111-4111-8111-111111111111'
        original = {'id': native.next_run_id, 'coordinator_handle': 'term_role1234',
                    'consumer_generation': 1, 'legacy': 0}
        replacement = dict(original, id='run_unrelated')

        def lose_reply(*words, **kwargs):
            if words[:2] == ('orchestration', 'request-show'):
                return native.reply(requestId=request, method='orchestration.runCreate', state='completed')
            if words[:2] == ('orchestration', 'run-create'):
                if '--retry-request' in words:
                    self.assertEqual(words[words.index('--retry-request') + 1], request)
                    return native.reply(run=original)
                native.runs[replacement['id']] = replacement
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout', 'run_request': request}
            return call(*words, **kwargs)

        with (patch.object(native, 'orca', side_effect=lose_reply),
              patch.object(rt, 'standing_role_process',
                           return_value={'process': {'pid': 700, 'start_ticks': '11'}})):
            with self.assertRaises(rt.RoleProblem):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertFalse(result['ok'])
        self.assertEqual(result['record']['pending']['run_request'], request)
        self.assertIsNone(result['record'].get('run'))
        stored = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertEqual(result['record']['pending'], stored['pending'])
        self.assertEqual(stored['pending']['run_receipt']['id'], original['id'])

    def test_first_launch_holds_a_lost_unkeyed_run_reply_despite_a_current_run(self):
        native = FakeNative(live=False)
        call = native.orca

        def lose_reply(*words, **kwargs):
            reply = call(*words, **kwargs)
            if words[:2] == ('orchestration', 'run-create'):
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout'}
            return reply

        with patch.object(native, 'orca', side_effect=lose_reply):
            with self.assertRaises(rt.RoleProblem):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertEqual(result['code'], 'role_launch_pending')
        self.assertIsNone(result['record']['pending'].get('run_receipt'))
        self.assertIsNone(result['record'].get('run'))
        self.assertEqual(len(native.runs), 1)

    def test_first_launch_reconciles_saved_run_receipt_after_runtime_replacement(self):
        native = FakeNative(live=False)
        call, write = native.orca, rt.st.write_atomic

        def record_pty(*words, **kwargs):
            reply = call(*words, **kwargs)
            if words[:2] == ('terminal', 'create'):
                native.pane['ptyId'] = 'pty-1'
            return reply

        def fail_publication(path, content, *args, **kwargs):
            if json.loads(content).get('state') == 'running':
                raise OSError('fixture publication write failed')
            return write(path, content, *args, **kwargs)

        with (patch.object(rt.st, 'write_atomic', side_effect=fail_publication),
              patch.object(native, 'orca', side_effect=record_pty)):
            with self.assertRaises(rt.RoleProblem):
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        original_handle = native.pane['handle']
        native.runtime = 'rt-replacement'
        native.pane.update(handle='term_reattached', incarnationId='inc-reattached', ptyId='pty-replacement',
                           agentIdentity='claude', worktreeId='repo::role')
        native.runs[native.next_run_id].update(coordinator_handle=native.pane['handle'], consumer_generation=2)
        with patch.object(rt, 'standing_role_process', return_value={
                'process': {'pid': 700, 'start_ticks': '11'}, 'handle': original_handle}):
            held = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
            self.assertFalse(held['ok'])
            self.assertEqual(held['record']['pending']['pane']['pty_id'], 'pty-1')
            native.pane['ptyId'] = 'pty-1'
            result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertTrue(result['ok'])
        self.assertEqual(result['record']['run'], native.next_run_id)
        self.assertEqual(result['record']['terminal'], 'term_reattached')
        self.assertEqual(result['record']['run_generation'], 2)
        self.assertIsNone(result['record']['pending'])

    def test_first_launch_reconcile_proves_same_runtime_close_after_lost_reply(self):
        native = FakeNative(live=False, fail_run_bind=True)
        call = native.orca

        def lose_close_reply(*words, **kwargs):
            if words[:2] == ('terminal', 'show') and not native.live:
                return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                        '_meta': {'runtimeId': native.runtime}}
            reply = call(*words, **kwargs)
            if words[:2] == ('terminal', 'close'):
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout'}
            if '--include-visual-layouts' in words:
                reply['result']['visualLayouts'] = []
            return reply

        with (patch.object(native, 'orca', side_effect=lose_close_reply),
              patch.object(rt, '_scan_owner_processes', return_value=[])):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertEqual(failure.exception.outcome, 'unknown')
        self.assertTrue(failure.exception.record['pending']['run_refused'])
        self.assertEqual(result['code'], 'first_launch_settled')
        self.assertIsNone(result['record']['pending'])

    def test_1343_a_start_without_its_folder_saves_nothing_and_asks_orca_nothing(self):
        self.folders.stop()  # This one reads the real folder.
        records = rt.RoleRecords(self.store)
        with tempfile.TemporaryDirectory() as temp, patch.object(rt.c, 'HOME', pathlib.Path(temp)):
            native = FakeNative('demo-radio', live=False)
            refused = rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)
            self.assertEqual((refused['ok'], refused['code']), (False, 'role_worktree_missing'))
            self.assertIn('omctl tasks add demo-radio lead origin/main --branch os/demo-radio-lead apply', refused['message'])
            self.assertEqual(native.calls, [])
            self.assertIsNone(records.get('lead', 'demo-radio', include_unstarted=True))
            parked = dict(rt.placement('lead', 'demo-radio'), state='parked', host='local', run='run_radio-1',
                          terminal='term_radio-1')
            before = records.change('lead', 'demo-radio', lambda row: None, create=parked)
            again = rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)
            self.assertEqual((again['code'], native.calls), ('role_worktree_missing', []))
            self.assertEqual(records.get('lead', 'demo-radio'), before)
            records.change('lead', 'demo-radio', lambda row: row.update(run=None, terminal=None, state='unstarted'))
            (pathlib.Path(temp) / 'worktrees/demo-radio/lead').mkdir(parents=True)
            self.assertTrue(rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)['ok'])

    def test_first_start_refuses_wrong_worktree_branch_without_creating_terminal(self):
        self.folders.stop()
        records = rt.RoleRecords(self.store)
        with tempfile.TemporaryDirectory() as temp, patch.object(rt.c, 'HOME', pathlib.Path(temp)):
            dir_wt = pathlib.Path(temp) / 'worktrees/os/director'
            lead_wt = pathlib.Path(temp) / 'worktrees/pod/lead'
            subprocess.run(['git', 'init', '-q', '-b', 'orca/ce-director', str(dir_wt)], check=True)
            subprocess.run(['git', 'init', '-q', '-b', 'om/lead-work', str(lead_wt)], check=True)

            dir_native = FakeNative('os', live=False)
            dir_res = rt.lifecycle('start', 'director', store=self.store, native=dir_native)
            self.assertEqual((dir_res['ok'], dir_res['outcome'], dir_res['code']), (False, 'held', 'worktree_unverified'))
            self.assertEqual(dir_native.calls, [])
            self.assertIsNone(records.get('director', include_unstarted=True))

            # Lead folders stay on their existing behaviour and are not blocked when standing on another branch.
            lead_native = FakeNative('pod', live=False)
            lead_res = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=lead_native)
            self.assertTrue(lead_res['ok'], lead_res)

            subprocess.run(['git', '-C', str(dir_wt), 'symbolic-ref', 'HEAD', 'refs/heads/os/director'], check=True)
            started = rt.lifecycle('start', 'director', store=self.store, native=dir_native)
            self.assertTrue(started['ok'], started)
            self.assertEqual(started['record']['branch'], 'os/director')

    def test_pre_switch_pending_director_first_launch_held_on_reconcile_and_bring_back(self):
        self.folders.stop()
        records = rt.RoleRecords(self.store)
        with tempfile.TemporaryDirectory() as temp, patch.object(rt.c, 'HOME', pathlib.Path(temp)):
            dir_wt = pathlib.Path(temp) / 'worktrees/os/director'
            subprocess.run(['git', 'init', '-q', '-b', 'os/director', str(dir_wt)], check=True)
            pending = {
                'kind': 'role_launch', 'action': 'start', 'first_launch': True,
                'attempt': 'b' * 32, 'route': rt.default_route('director'),
                'boot_id': rt.st.boot_id(), 'provider_session': '11111111-2222-4333-8444-555555555555',
                'session_reuse': {'mode': 'fresh', 'session': '11111111-2222-4333-8444-555555555555'},
                'dispatch_runtime': 'rt-old', 'runtime': 'rt-old', 'run_dispatched': True,
                'pane': {'terminal': 'term_pre1', 'incarnation': 'inc-pre', 'orca_runtime': 'rt-old',
                         'worktree': str(dir_wt)},
                'run_receipt': {'id': 'run_pre1', 'generation': 1, 'runtime': 'rt-old', 'terminal': 'term_pre1'},
            }
            pre_switch = dict(rt.placement('director'), branch='orca/ce-director', state='unstarted',
                              host='local', run=None, terminal=None, pending=pending)
            before = copy.deepcopy(records.change('director', None, lambda row: None, create=pre_switch))

            native = FakeNative('os', live=False)
            for action, kwargs in (('reconcile', {'rebind': True}), ('bring-back', {})):
                with self.subTest(action=action):
                    res = rt.lifecycle(action, 'director', store=self.store, native=native, **kwargs)
                    self.assertEqual((res['ok'], res['outcome'], res['code']),
                                     (False, 'held', 'role_binding_unverified'), res)
                    self.assertEqual(native.calls, [])
                    self.assertEqual(records.get('director', include_unstarted=True), before)

            status = rt.lifecycle('status', 'director', store=self.store, native=native)
            self.assertEqual(status['code'], 'role_launch_pending')

    def test_failed_director_first_publication_then_branch_switch_held_on_reconcile_and_bring_back(self):
        self.folders.stop()
        records = rt.RoleRecords(self.store)
        write = rt.st.write_atomic

        def fail_publication(path, content, *args, **kwargs):
            if json.loads(content).get('state') == 'running':
                raise OSError('fixture publication write failed')
            return write(path, content, *args, **kwargs)

        with tempfile.TemporaryDirectory() as temp, patch.object(rt.c, 'HOME', pathlib.Path(temp)):
            dir_wt = pathlib.Path(temp) / 'worktrees/os/director'
            subprocess.run(['git', 'init', '-q', '-b', 'os/director', str(dir_wt)], check=True)
            native = FakeNative('os', live=False)
            with patch.object(rt.st, 'write_atomic', side_effect=fail_publication):
                with self.assertRaises(rt.RoleProblem):
                    rt.lifecycle('start', 'director', store=self.store, native=native)
            saved = records.get('director', include_unstarted=True)
            self.assertEqual(saved['branch'], 'os/director')
            self.assertTrue(saved['pending']['run_dispatched'])
            self.assertIn('run_receipt', saved['pending'])

            subprocess.run(['git', '-C', str(dir_wt), 'symbolic-ref', 'HEAD', 'refs/heads/orca/ce-director'], check=True)
            before = copy.deepcopy(saved)
            native.calls.clear()
            for action, kwargs in (('reconcile', {'rebind': True}), ('bring-back', {})):
                with self.subTest(action=action):
                    res = rt.lifecycle(action, 'director', store=self.store, native=native, **kwargs)
                    self.assertEqual((res['ok'], res['outcome'], res['code']),
                                     (False, 'held', 'worktree_unverified'), res)
                    self.assertEqual(native.calls, [])
                    self.assertEqual(records.get('director', include_unstarted=True), before)

            status = rt.lifecycle('status', 'director', store=self.store, native=native)
            self.assertEqual(status['code'], 'role_launch_pending')

    def test_pre_switch_saved_director_record_is_held_and_branch_preserved(self):
        self.folders.stop()
        records = rt.RoleRecords(self.store)
        with tempfile.TemporaryDirectory() as temp, patch.object(rt.c, 'HOME', pathlib.Path(temp)):
            dir_wt = pathlib.Path(temp) / 'worktrees/os/director'
            subprocess.run(['git', 'init', '-q', '-b', 'os/director', str(dir_wt)], check=True)

            pre_switch = dict(rt.placement('director'), branch='orca/ce-director', state='unstarted',
                              host='local', run=None, terminal=None)
            records.change('director', None, lambda row: None, create=pre_switch)
            native = FakeNative('os', live=False)
            retry = rt.lifecycle('start', 'director', store=self.store, native=native)
            self.assertEqual((retry['ok'], retry['outcome'], retry['code']), (False, 'held', 'role_binding_unverified'))
            self.assertEqual(native.calls, [])
            self.assertEqual(records.get('director', include_unstarted=True)['branch'], 'orca/ce-director')

            parked = records.change('director', None, lambda row: row.update(
                state='parked', run='run_pre_1', terminal='term_pre_1', orca_runtime='rt-old'))
            resumed = rt.lifecycle('resume', 'director', store=self.store, native=native)
            self.assertEqual((resumed['ok'], resumed['outcome'], resumed['code']),
                             (False, 'held', 'role_binding_unverified'))
            self.assertEqual(native.calls, [])
            self.assertEqual(records.get('director', include_unstarted=True)['branch'], 'orca/ce-director')

            with self.assertRaises(rt.RoleProblem) as direct:
                rt._launch_role('resume', 'director', 'os', records, native, parked,
                                rt.placement('director'), rt.default_route('director'))
            self.assertEqual((direct.exception.outcome, direct.exception.code), ('held', 'role_binding_unverified'))
            self.assertEqual(native.calls, [])

    def stuck_first_launch(self, *, pane=False):
        """A first start whose create reply was lost (demo-radio, Dec 24), or whose pane was gone before its Run request."""
        native = FakeNative('demo-radio', live=False)
        call = native.orca

        def reply(*words, **kwargs):
            if words[:2] == ('terminal', 'create') and not pane:
                native.calls.append((words, True))
                return {'ok': False, 'outage': True, 'code': 'runtime_timeout'}
            if words[:2] == ('terminal', 'show') and pane and native.pane:
                native.live = False
            return call(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=reply), self.assertRaises(rt.RoleProblem) as failure:
            rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)
        self.assertEqual(failure.exception.outcome, 'unknown')
        record = rt.RoleRecords(self.store).get('lead', 'demo-radio', include_unstarted=True)
        self.assertEqual('pane' in record['pending'], pane)
        self.assertNotIn('run_dispatched', record['pending'])
        self.assertEqual(record['pending']['runtime'], native.runtime)
        native.calls.clear()
        return native, record

    def reconcile_after(self, native, seconds, scan=()):
        """Reconcile this many seconds after the last write of the stuck start: (result, the session scans)."""
        saved = rt.RoleRecords(self.store).get('lead', 'demo-radio', include_unstarted=True)
        with (patch.object(rt.time, 'time', return_value=saved['updated_at'] + seconds),
              patch.object(rt, '_scan_owner_processes', side_effect=scan or None, return_value=[]) as scans):
            result = rt.lifecycle('reconcile', 'lead', 'demo-radio', store=self.store, native=native, rebind=True)
        self.assertFalse([words for words, write in native.calls if write])
        return result, scans

    def test_1343_a_stuck_first_start_is_cleared_on_the_same_orca(self):
        for pane in (False, True):
            with self.subTest(pane=pane):
                native, record = self.stuck_first_launch(pane=pane)
                result, scans = self.reconcile_after(native, 121)
                self.assertEqual((result['ok'], result['code']), (True, 'first_launch_settled'), result)
                self.assertIsNone(result['record']['pending'])
                history = result['record']['runtime_history'][-1]
                self.assertEqual((history['reason'], history['pending_attempt']),
                                 ('unsent_run_pane_absent', record['pending']['attempt']))
                self.assertGreaterEqual(scans.call_count, 2)
                self.assertEqual({call.kwargs['session'] for call in scans.call_args_list},
                                 {record['pending']['provider_session']})
                self.assertTrue(rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)['ok'])
                rt.RoleRecords(self.store).change('lead', 'demo-radio', lambda row: (row.clear(), row.update(
                    rt.placement('lead', 'demo-radio'), state='unstarted')))

    def test_1343_a_stuck_first_start_stays_pending_while_any_proof_is_missing(self):
        running = [{'holds_session': True, 'holds_handle': False}]
        tab = dict(handle='term_late', incarnationId='inc-late', tabId='tab-late', leafId='leaf-late',
                   worktreePath=rt.placement('lead', 'demo-radio')['worktree'], executionHostId='local', orphaned=False)
        native, record = self.stuck_first_launch()
        call = native.orca

        def short(*words, **kwargs):
            reply = call(*words, **kwargs)
            if words[:2] == ('terminal', 'list'):
                reply['result'].update(totalCount=9, truncated=True)
            return reply

        def kept(wording, seconds=121, scan=()):
            result, scans = self.reconcile_after(native, seconds, scan)
            self.assertEqual((result['ok'], result['record']), (False, record), result)
            self.assertIn(wording, result['message'])
            return result, scans

        result, scans = kept('Run reconcile again in two minutes', seconds=120)
        self.assertEqual(result['code'], 'role_launch_pending')
        scans.assert_not_called()
        native.pane, native.live = tab, True
        self.assertEqual(kept('A tab is still open')[0]['code'], 'role_launch_pending')
        native.pane, native.live = None, False
        for scan in ([running], [[], running], [OSError('unreadable')]):
            self.assertEqual(kept('may still be running', scan=scan)[0]['code'], 'role_launch_pending')
        with patch.object(native, 'orca', side_effect=short):
            kept('complete terminal inventory')
        # Once the Run request may have left, only the request itself settles the start, however long ago it was.
        record = rt.RoleRecords(self.store).change('lead', 'demo-radio',
                                                   lambda row: row['pending'].update(run_dispatched=True))
        kept('still pending', seconds=3600)

    def test_1343_a_first_start_stopped_before_any_reply_is_cleared_after_the_same_wait(self):
        native, _ = self.stuck_first_launch()
        records = rt.RoleRecords(self.store)
        records.change('lead', 'demo-radio', lambda row: row['pending'].pop('runtime'))
        held = self.reconcile_after(native, 120)[0]
        self.assertEqual(held['code'], 'role_launch_pending')
        self.assertIn('Run reconcile again in two minutes', held['message'])
        self.assertEqual(self.reconcile_after(native, 121)[0]['code'], 'first_launch_settled')

    def test_1343_a_create_that_may_still_be_answered_is_never_cleared(self):
        """Review a1.1: Orca's create may take 90 seconds to answer. Clearing it earlier let a second lead start."""
        native, during = FakeNative('demo-radio', live=False), []
        call = native.orca

        def slow(*words, **kwargs):
            if words[:2] == ('terminal', 'create') and not during:
                for seconds in (45, 75, 91):
                    during.append(self.reconcile_after(native, seconds)[0]['code'])
                    during.append(rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)['code'])
            return call(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=slow):
            started = rt.lifecycle('start', 'lead', 'demo-radio', store=self.store, native=native)
        self.assertEqual(during, ['role_launch_pending'] * 6)
        self.assertEqual((started['ok'], native.creates), (True, 1))
        self.assertGreater(rt.ROLE_CREATE_SETTLE_SECONDS, 30 + broker.OWNER_UNIT_COLLECTION_SECONDS)

    def test_first_launch_reconcile_settles_saved_run_that_ended_after_restart(self):
        native = FakeNative(live=False)
        call, write = native.orca, rt.st.write_atomic

        def fail_publication(path, content, *args, **kwargs):
            if json.loads(content).get('state') == 'running':
                raise OSError('fixture publication write failed')
            return write(path, content, *args, **kwargs)

        def reply(*words, **kwargs):
            if words[:2] == ('terminal', 'show') and not native.live:
                return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                        '_meta': {'runtimeId': native.runtime}}
            result = call(*words, **kwargs)
            if '--include-visual-layouts' in words:
                result['result']['visualLayouts'] = []
            return result

        with patch.object(native, 'orca', side_effect=reply):
            with patch.object(rt.st, 'write_atomic', side_effect=fail_publication):
                with self.assertRaises(rt.RoleProblem):
                    rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
            native.runtime, native.live = 'rt-replacement', False
            native.runs[native.next_run_id]['status'] = 'closed'
            with patch.object(rt, '_scan_owner_processes', return_value=[]):
                result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertEqual(result['code'], 'first_launch_settled')
        self.assertIsNone(result['record']['pending'])

    def test_first_launch_recovery_holds_wrong_run_pane_or_provider(self):
        for project, wrong_pane in (('pod', True), ('demo-app', False)):
            with self.subTest(wrong_pane=wrong_pane):
                native = FakeNative(live=False)
                write = rt.st.write_atomic

                def fail_publication(path, content, *args, **kwargs):
                    if json.loads(content).get('state') == 'running':
                        raise OSError('fixture publication write failed')
                    return write(path, content, *args, **kwargs)

                with patch.object(rt.st, 'write_atomic', side_effect=fail_publication):
                    with self.assertRaises(rt.RoleProblem):
                        rt.lifecycle('start', 'lead', project, store=self.store, native=native)
                handle = native.pane['handle']
                if wrong_pane:
                    native.runs[native.next_run_id]['coordinator_pane_key'] = 'another-tab:another-leaf'
                else:
                    handle = 'term_elsewhere'
                with patch.object(rt, 'standing_role_process', return_value={
                        'process': {'pid': 700, 'start_ticks': '11'}, 'handle': handle}):
                    held = rt.lifecycle('reconcile', 'lead', project, store=self.store, native=native, rebind=True)
                self.assertFalse(held['ok'])
                self.assertIsNotNone(held['record']['pending'])
                self.assertIsNone(held['record'].get('run'))

    def test_first_launch_proves_ended_run_in_either_runtime(self):
        for project, restarted in (('pod', False), ('demo-app', True)):
            with self.subTest(restarted=restarted):
                native = FakeNative(live=False)
                call, write = native.orca, rt.st.write_atomic

                def fail_publication(path, content, *args, **kwargs):
                    if json.loads(content).get('state') == 'running':
                        raise OSError('fixture publication write failed')
                    return write(path, content, *args, **kwargs)

                def reply(*words, **kwargs):
                    if words[:2] == ('terminal', 'show') and not native.live:
                        return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                                '_meta': {'runtimeId': native.runtime}}
                    result = call(*words, **kwargs)
                    if '--include-visual-layouts' in words:
                        result['result']['visualLayouts'] = []
                    return result

                with patch.object(native, 'orca', side_effect=reply):
                    with patch.object(rt.st, 'write_atomic', side_effect=fail_publication):
                        with self.assertRaises(rt.RoleProblem):
                            rt.lifecycle('start', 'lead', project, store=self.store, native=native)
                    native.live = False
                    if restarted:
                        native.runtime = 'rt-replacement'
                        native.runs[native.next_run_id]['ended_at'] = 'ended-fixture'
                    else:
                        native.runs[native.next_run_id]['status'] = 'closed'
                    with patch.object(rt, '_scan_owner_processes', return_value=[]):
                        result = rt.lifecycle('reconcile', 'lead', project, store=self.store, native=native, rebind=True)
                self.assertEqual(result['code'], 'first_launch_settled')
                self.assertIsNone(result['record']['pending'])

    def test_first_launch_storage_hold_reports_receipt_saved_by_replay(self):
        for project, second_read in (('pod', False), ('demo-app', True)):
            with self.subTest(second_read=second_read):
                native = FakeNative(live=False)
                call, write = native.orca, rt.st.write_atomic
                request = '11111111-1111-4111-8111-111111111111'
                request_reads = 0

                def lost_reply(*words, **kwargs):
                    nonlocal request_reads
                    if words[:2] == ('orchestration', 'request-show'):
                        request_reads += 1
                        state = 'in_progress' if second_read and request_reads == 1 else 'completed'
                        return native.reply(requestId=request, method='orchestration.runCreate', state=state)
                    if words[:2] == ('orchestration', 'run-create'):
                        if '--retry-request' in words:
                            return native.reply(run=native.runs[native.next_run_id])
                        call(*words, **kwargs)
                        return {'ok': False, 'outage': True, 'code': 'runtime_timeout', 'run_request': request}
                    return call(*words, **kwargs)

                def fail_publication(path, content, *args, **kwargs):
                    if json.loads(content).get('state') == 'running':
                        raise OSError('fixture publication write failed')
                    return write(path, content, *args, **kwargs)

                with (patch.object(native, 'orca', side_effect=lost_reply),
                      patch.object(rt.st, 'write_atomic', side_effect=fail_publication)):
                    with self.assertRaises(rt.RoleProblem):
                        rt.lifecycle('start', 'lead', project, store=self.store, native=native)
                    with patch.object(rt, 'standing_role_process', return_value={
                            'process': {'pid': 700, 'start_ticks': '11'}, 'handle': native.pane['handle']}):
                        result = rt.lifecycle('reconcile', 'lead', project, store=self.store, native=native,
                                              rebind=True)
                stored = rt.RoleRecords(self.store).get('lead', project, include_unstarted=True)
                self.assertEqual(result['code'], 'rebind_record_unavailable')
                self.assertEqual(result['record']['pending'], stored['pending'])
                self.assertEqual(stored['pending']['run_receipt']['id'], native.next_run_id)
                self.assertEqual(request_reads, 2 if second_read else 1)

    def test_first_launch_checks_an_explicit_pane_key_with_no_tab_or_leaf_fields(self):
        native = FakeNative(live=False)
        call = native.orca

        def partial_pane(*words, **kwargs):
            reply = call(*words, **kwargs)
            if words[:2] == ('terminal', 'create'):
                native.pane.pop('tabId')
                native.pane.pop('leafId')
                native.pane['paneKey'] = 'tab:leaf'
            if words[:2] == ('orchestration', 'run-create'):
                native.runs[native.next_run_id]['coordinator_pane_key'] = 'unrelated:leaf'
            return reply

        with patch.object(native, 'orca', side_effect=partial_pane):
            with self.assertRaises(rt.RoleProblem) as failure:
                rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(failure.exception.outcome, 'unknown')
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertIsNotNone(record['pending'])
        self.assertIsNone(record.get('run'))

    def test_r1_start_binds_real_orca_run_and_never_fabricates_on_failure(self):
        native = FakeNative(live=False)
        res = rt.lifecycle('start', 'director', store=self.store, native=native,
                           agent='claude', model='claude-opus-5-5', effort='medium')
        self.assertTrue(res['ok'])
        self.assertEqual(res['record']['run'], 'run_real-orca-001')
        self.assertTrue(any(w[:2] == ('orchestration', 'run-create') for w, _ in native.calls))
        # Claude launch strips inherited prompt-suggestion override via env -u
        create_call = next(w for w, _ in native.calls if w[:2] == ('terminal', 'create'))
        cmd_arg = create_call[create_call.index('--command') + 1]
        self.assertIn('CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION', cmd_arg)

        # Resume/switch reattaches existing Run via run-use
        switched = rt.lifecycle('switch', 'director', store=self.store, native=native,
                                agent='codex', model='gpt-6.2-sol', effort='high')
        self.assertEqual(switched['record']['run'], 'run_real-orca-001')
        self.assertTrue(any(w[:2] == ('orchestration', 'run-use') for w, _ in native.calls))

        # A confirmed close clears the pending launch without publishing a live role.
        failing_native = FakeNative(live=False, fail_run_bind=True)
        with self.assertRaises(rt.RoleProblem) as ctx:
            rt.lifecycle('start', 'lead', 'pod', store=self.store, native=failing_native)
        self.assertEqual(ctx.exception.code, 'run_bind_failed')
        record = rt.RoleRecords(self.store).get('lead', 'pod', include_unstarted=True)
        self.assertEqual(record['state'], 'unstarted')
        self.assertEqual([record.get(key) for key in ('pending', 'terminal', 'run')], [None, None, None])
        self.assertIn((('terminal', 'close', '--terminal', 'term_role1234'), True), failing_native.calls)
        self.assertFalse(failing_native.live)

    def test_first_run_for_parked_reservation_uses_the_existing_start_path(self):
        rt.RoleRecords(self.store).change('director', None, lambda row: row.update(advisor_enabled=False), create=dict(
            rt.placement('director', None), schema=rt.SCHEMA, state='unstarted'))
        native = FakeNative(live=False)
        reservation = rt.lifecycle('park', 'director', store=self.store, native=native)['record']
        orca = native.orca

        def observe(*words, **kwargs):
            record = rt.RoleRecords(self.store).get('director')
            if words[:2] != ('terminal', 'list'):
                self.assertEqual(
                    {k: v for k, v in record.items() if k not in ('pending', 'updated_at')},
                    {k: v for k, v in reservation.items() if k not in ('pending', 'updated_at')})
                self.assertEqual(record['pending']['kind'], 'role_launch')
                self.assertEqual(record['pending']['route'], rt.admitted_route(reservation))
            else:
                self.assertEqual(record, reservation)
            return orca(*words, **kwargs)

        with patch.object(native, 'orca', side_effect=observe):
            result = rt.lifecycle('start', 'director', store=self.store, native=native)
        self.assertEqual(result['code'], 'started')
        self.assertFalse(result['record']['advisor_enabled'])
        self.assertEqual(native.calls[0], (('terminal', 'list', '--limit', '1000', '--environment', 'local'), False))
        create, bind = [call for call in native.calls if call[1]]
        self.assertEqual(create[0][:2], ('terminal', 'create'))
        self.assertEqual(bind, (('orchestration', 'run-create', '--from', result['record']['terminal'],
                                 '--objective', 'Director'), True))

    def test_r2_binding_generation_tracks_positive_ends_and_retired_stubs_are_gone(self):
        for retired in ('validate_boot_child', 'boot_due', 'boot_restore', 'legacy_director_branch', 'DIRECTOR_RETIRED',
                        'same_role_binding'):
            self.assertFalse(hasattr(rt, retired))

        # binding_generation returns positive_ends for role mutations and 0 for status/non-role caps
        self.assertEqual(rt.binding_generation(self.store, 'dev.roles.start', {'role': 'director'}), 0)
        rt.RoleRecords(self.store).change(
            'director', None, lambda r: r.update(positive_ends=3),
            create=dict(rt.placement('director'), schema=rt.SCHEMA, state='parked', positive_ends=3),
        )
        self.assertEqual(rt.binding_generation(self.store, 'dev.roles.start', {'role': 'director'}), 3)
        self.assertEqual(rt.binding_generation(self.store, 'dev.roles.status', {'role': 'director'}), 0)
        self.assertEqual(rt.binding_generation(self.store, 'dev.host.check', {}), 0)

    def test_r3_lifecycle_refuses_antigravity_for_standing_roles(self):
        native = FakeNative(live=False)
        with self.assertRaises(rt.RoleProblem) as ctx:
            rt.lifecycle('start', 'director', store=self.store, native=native,
                         agent='antigravity', model='gemini-4-neon', effort='high')
        self.assertEqual(ctx.exception.code, 'mcp_scope_unenforceable')
        self.assertEqual(native.calls, [])

    def test_the_real_sidebar_naming_sets_the_board_status_and_renames_the_role_tab(self):
        class RealNaming(FakeNative):
            apply_sidebar_name = rt.Native.apply_sidebar_name
        native = RealNaming(project='project.example.com', live=False)
        res = rt.lifecycle('start', 'lead', 'project.example.com', store=self.store, native=native,
                           agent='claude', model='claude-sonnet-5-5', effort='medium')
        self.assertEqual(res['code'], 'started')
        worktree = res['record']['worktree']
        writes = [words for words, write in native.calls if write and words[:2] in (('worktree', 'set'),
                                                                                    ('terminal', 'rename'))]
        self.assertEqual(writes, [
            ('worktree', 'set', '--worktree', worktree, '--display-name', '◆ Lead · project.example.com', '--comment', '',
             '--workspace-status', 'in-progress'),
            ('terminal', 'rename', '--terminal', 'term_role1234', '--title', 'Lead │ project.example.com · sonnet/med')])
        native.calls.clear()
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            rt.lifecycle('park', 'lead', 'project.example.com', store=self.store, native=native)
        written = [words for words, write in native.calls if write]
        self.assertIn(('worktree', 'set', '--worktree', worktree, '--display-name', '◆ Lead · project.example.com', '--comment', 'parked',
                       '--workspace-status', 'todo'), written)
        self.assertFalse([words for words in written if words[:2] == ('terminal', 'rename')])   # its tab is closed
        self.assertEqual(err.getvalue(), '')

        def refusing(*words, write=False, timeout=30):
            native.calls.append((words, write))
            return {'ok': False} if words[:2] == ('worktree', 'set') else FakeNative.orca(native, *words, write=write)
        native.orca = refusing
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            res = rt.lifecycle('start', 'lead', 'project.example.com', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-5', effort='medium')
        self.assertEqual(res['record']['state'], 'running')                # naming is best effort
        self.assertIn('warning: the Orca name of lead project.example.com was not applied: ValueError: Orca refused '
                      'worktree set.', err.getvalue())

    def test_start_idempotent_status_park_retire_and_sidebar_naming(self):
        native = FakeNative(live=False)
        res = rt.lifecycle('start', 'director', store=self.store, native=native,
                           agent='claude', model='claude-opus-5-5', effort='medium')
        self.assertTrue(res['ok'])
        self.assertEqual(res['code'], 'started')
        self.assertEqual(res['record']['state'], 'running')
        self.assertEqual(native.sidebar_calls[-1][2], 'in-progress')

        again = rt.lifecycle('start', 'director', store=self.store, native=native,
                             agent='claude', model='claude-opus-5-5', effort='medium')
        self.assertEqual(again['code'], 'already_running')
        creates = [call for call in native.calls if call[0][:2] == ('terminal', 'create')]
        self.assertEqual(len(creates), 1)

        with patch.object(rt, 'standing_role_process', return_value={'process': {'pid': 201, 'start_ticks': '550'}}):
            st_res = rt.lifecycle('status', 'director', store=self.store, native=native)
        self.assertEqual(st_res['native_state'], 'live')

        parked = rt.lifecycle('park', 'director', store=self.store, native=native)
        self.assertEqual(parked['record']['state'], 'parked')
        self.assertTrue(rt.slot_exited(parked['record'], 'term_role1234', 'inc-1'))
        self.assertEqual(native.sidebar_calls[-1][2], 'todo')

        rec = rt.lifecycle('reconcile', 'director', store=self.store, native=native)
        self.assertEqual(rec['code'], 'reconciled_exited')

        with patch.object(rt, '_prove_session_absent', return_value=True):
            switched = rt.lifecycle('switch', 'director', store=self.store, native=native,
                                    agent='codex', model='gpt-6.2-sol', effort='high')
        self.assertTrue(switched['ok'], switched)
        self.assertEqual(switched['effective_route'],
                         {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'})

        retired = rt.lifecycle('retire', 'director', store=self.store, native=native)
        self.assertEqual(retired['record']['state'], 'retired')
        self.assertTrue(rt.slot_exited(retired['record'], 'term_role1234', 'inc-1'))
        self.assertEqual(native.sidebar_calls[-1][2], 'completed')
        self.assertEqual(rt.RoleRecords(self.store).reserved(), [])

    def test_retire_preserves_the_role_until_orca_proves_exit(self):
        native = FakeNative()
        rt.lifecycle('start', 'director', store=self.store, native=native)
        records = rt.RoleRecords(self.store)
        before = records.change('director', None, lambda row: row.update(
            pending={'kind': 'fixture'}, runtime_history=[{'kind': 'park', 'prior': {'terminal': 'term_old'}}]))
        role_file = records.root / 'director.json'
        saved = st.canonical(before)
        handle = before['terminal']
        show = ('terminal', 'show', '--terminal', handle)
        close = ('terminal', 'close', '--terminal', handle)
        live = native.orca(*show)
        stopped = {'ok': True, 'result': {'close': {'handle': handle, 'ptyKilled': True}}}
        unavailable = {'ok': False, 'code': 'runtime_timeout', 'outage': True}
        refused = {'ok': False, 'code': 'terminal_tab_pinned', 'outage': False}
        wrong_incarnation = {'ok': True, 'result': {'terminal': {'handle': handle, 'incarnationId': 'other',
                                                                'connected': True}}}
        disconnected = {'ok': True, 'result': {'terminal': dict(live['result']['terminal'], connected=False)}}
        for label, replies, outcome in (
            ('refused', [live, refused], 'held'),
            ('stop uncertain', [live, {'ok': False, 'code': 'terminal_stop_unverifiable', 'outage': False}],
             'unknown'),
            ('stop reports live', [live, {'ok': False, 'code': 'terminal_stop_live', 'outage': False}], 'held'),
            ('close times out', [live, subprocess.TimeoutExpired('mock close', 30)], 'unknown'),
            ('runtime error', [live, {'ok': False, 'code': 'internal_error', 'outage': False}], 'unknown'),
            ('no reply', [live, None], 'unknown'),
            ('no receipt', [live, {'ok': True, 'result': {}}], 'unknown'),
            ('malformed receipt', [live, {'ok': True, 'result': {'close': ['closed']}}], 'unknown'),
            ('wrong receipt handle', [live, {'ok': True, 'result': {'close': {'handle': 'term_other', 'ptyKilled': True}}}],
             'unknown'),
            ('close without PTY stop', [live, {'ok': True, 'result': {'close': {'handle': handle, 'ptyKilled': False}}}],
             'unknown'),
            ('close claimed but live', [live, stopped, live], 'held'),
            ('close claimed but disconnected', [live, stopped, disconnected], 'unknown'),
            ('close claimed but unreadable', [live, stopped, unavailable], 'unknown'),
            ('initial read unavailable', [unavailable], 'unknown'),
            ('initial identity mismatch', [wrong_incarnation], 'unknown'),
        ):
            with self.subTest(label=label), patch.object(native, 'orca', side_effect=replies) as orca:
                st.write_atomic(role_file, saved)
                native.sidebar_calls.clear()
                result = rt.lifecycle('retire', 'director', store=self.store, native=native)
                self.assertFalse(result['ok'])
                self.assertEqual(result['outcome'], outcome)
                current = records.get('director')
                self.assertEqual(result['record'], current)
                self.assertEqual('retire_close' in current, len(replies) > 1 and replies[1] is not refused)
                self.assertEqual({key: value for key, value in current.items() if key != 'retire_close'},
                                 dict(before, updated_at=current['updated_at']))
                if len(replies) == 1:
                    self.assertEqual(role_file.read_bytes(), saved)
                self.assertEqual(native.sidebar_calls, [])
                commands = [(call.args, call.kwargs.get('write', False)) for call in orca.call_args_list]
                self.assertEqual(commands, [(show, False), (close, True), (show, False)][:len(replies)])

    def test_retire_retry_requires_exact_exit_evidence_after_unverified_close(self):
        for close_reply, missing_code in (
            ({'ok': False, 'code': 'terminal_stop_unverifiable', 'outage': False}, 'terminal_handle_stale'),
            (KeyboardInterrupt(), 'terminal_not_found'),
        ):
            with self.subTest(close_reply=close_reply), tempfile.TemporaryDirectory() as tmp:
                store = st.Store(pathlib.Path(tmp))
                native = FakeNative()
                before = rt.lifecycle('start', 'director', store=store, native=native)['record']
                handle = before['terminal']
                show = ('terminal', 'show', '--terminal', handle)
                live = native.orca(*show)
                native.sidebar_calls.clear()

                with patch.object(native, 'orca', side_effect=[live, close_reply]):
                    if isinstance(close_reply, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            rt.lifecycle('retire', 'director', store=store, native=native)
                    else:
                        first = rt.lifecycle('retire', 'director', store=store, native=native)
                        self.assertEqual((first['outcome'], first['code']), ('unknown', 'terminal_close_unverified'))

                reopened_store = st.Store(store.root)
                records = rt.RoleRecords(reopened_store)
                missing = {'ok': False, 'code': missing_code, 'outage': False}
                with (patch.object(native, 'orca', return_value=missing) as orca,
                      patch.object(rt, '_prove_session_absent', return_value=False)):
                    retry = rt.lifecycle('retire', 'director', store=reopened_store, native=native)
                orca.assert_called_once_with(*show)
                self.assertEqual((retry['outcome'], retry['code']), ('unknown', 'terminal_close_unverified'))
                current = records.get('director')
                self.assertEqual(records.reserved(), [current])
                self.assertEqual(current['state'], 'running')
                self.assertEqual(current.get('runtime_history'), before.get('runtime_history'))
                self.assertEqual(native.sidebar_calls, [])

                refused = {'ok': False, 'code': 'terminal_tab_pinned', 'outage': False}
                with patch.object(native, 'orca', side_effect=[live, refused]):
                    retry = rt.lifecycle('retire', 'director', store=reopened_store, native=native)
                self.assertEqual((retry['outcome'], retry['code']), ('held', 'terminal_close_refused'))
                current = records.get('director')
                with (patch.object(native, 'orca', return_value=missing),
                      patch.object(rt, '_prove_session_absent', return_value=False)):
                    retry = rt.lifecycle('retire', 'director', store=reopened_store, native=native)
                self.assertEqual((retry['outcome'], retry['code']), ('unknown', 'terminal_close_unverified'))

                terminal = dict(live['result']['terminal'], connected=False, exitCause={'kind': 'exited'})
                wrong_exit = {'ok': True, 'result': {'terminal': dict(terminal, incarnationId='other')}}
                with patch.object(native, 'orca', return_value=wrong_exit):
                    self.assertFalse(rt.lifecycle('retire', 'director', store=reopened_store, native=native)['ok'])
                self.assertEqual(records.get('director'), current)
                self.assertEqual(native.sidebar_calls, [])

                with patch.object(native, 'orca', return_value={'ok': True, 'result': {'terminal': terminal}}) as orca:
                    retired = rt.lifecycle('retire', 'director', store=reopened_store, native=native)
                orca.assert_called_once_with(*show)
                self.assertTrue(retired['ok'])
                self.assertNotIn('retire_close', retired['record'])
                self.assertTrue(rt.slot_exited(retired['record'], handle, before['incarnation']))
                self.assertEqual(records.reserved(), [])
                self.assertEqual([call[2] for call in native.sidebar_calls], ['completed'])

    def test_retire_sidebar_does_not_overwrite_a_newly_published_start(self):
        native = FakeNative()
        rt.lifecycle('start', 'director', store=self.store, native=native)
        native.sidebar_calls.clear()
        change = rt.RoleRecords.change
        orca = native.orca
        replacement = 'term_replacement'

        def create_replacement(*words, **kwargs):
            reply = orca(*words, **kwargs)
            if words[:2] == ('terminal', 'create'):
                reply['result']['terminal'].update(handle=replacement, incarnationId='inc-2')
            return reply

        def start_after_retire_save(records, role, project, mutate, **kwargs):
            saved = change(records, role, project, mutate, **kwargs)
            if saved['state'] == 'retired' and not saved.get('pending'):
                with patch.object(native, 'orca', side_effect=create_replacement):
                    rt.lifecycle('start', role, project, store=self.store, native=native)
            return saved

        with patch.object(rt.RoleRecords, 'change', start_after_retire_save):
            retired = rt.lifecycle('retire', 'director', store=self.store, native=native)

        self.assertTrue(retired['ok'])
        current = rt.RoleRecords(self.store).get('director')
        self.assertEqual((current['state'], current['terminal'], current['incarnation']), ('running', replacement, 'inc-2'))
        self.assertEqual([call[2] for call in native.sidebar_calls], ['in-progress'])

    def test_retire_an_already_ended_terminal_without_a_close(self):
        native = FakeNative()
        started = rt.lifecycle('start', 'director', store=self.store, native=native)
        native.live = False
        native.calls.clear()
        unlocked_writes = []
        apply_sidebar = native.apply_sidebar_name

        def sidebar(row, **kwargs):
            try:
                with self.store.lock(_blocking=False):
                    unlocked_writes.append(kwargs['status'])
            except BlockingIOError:
                pass
            return apply_sidebar(row, **kwargs)

        with patch.object(native, 'apply_sidebar_name', side_effect=sidebar):
            result = rt.lifecycle('retire', 'director', store=self.store, native=native)
        self.assertTrue(result['ok'])
        self.assertEqual(result['record']['state'], 'retired')
        self.assertEqual(native.calls, [(('terminal', 'show', '--terminal', started['record']['terminal']), False)])
        self.assertEqual(native.sidebar_calls[-1][2], 'completed')
        self.assertEqual(unlocked_writes, [])

    def test_retire_admin_front_reports_a_refused_or_unknown_close(self):
        self.store = st.Store(self.store.root, self.store.root / 'anchor' / 'instance')
        self.store.init()
        native = FakeNative()
        started = rt.lifecycle('start', 'director', store=self.store, native=native)
        shown = native.orca('terminal', 'show', '--terminal', started['record']['terminal'])
        admin = types.SimpleNamespace(store=self.store)
        for reply, outcome, state in (
            ({'ok': False, 'code': 'terminal_tab_pinned', 'outage': False}, 'held', 'failed'),
            ({'ok': False, 'code': 'orca_unavailable', 'outage': True}, 'unknown', 'unknown'),
        ):
            with self.subTest(outcome=outcome):
                op = self.store.create({'capability': 'dev.roles.retire', 'state': 'starting'})
                with patch.object(rt, 'Native', return_value=native), \
                        patch.object(native, 'orca', side_effect=[shown, reply]):
                    result = rt._front_role(op, {'role': 'director'}, {}, admin=admin)
                self.assertFalse(result['ok'])
                self.assertEqual(result['role_result']['outcome'], outcome)
                settled = self.store.read(op['id'])
                self.assertEqual(settled['state'], state)
                self.assertEqual(settled['role_result'], result['role_result'])
                self.assertEqual(settled['failure']['code'], result['role_result']['code'])
                self.assertTrue(settled['failure']['message'])

    def test_reestablish_admin_front_records_role_pane_conflict_and_other_role_problem(self):
        import om_admin
        import om_admin_cli as acli
        home = pathlib.Path(self.tmp.name) / 'home'
        self.enterContext(patch.object(rt.c, 'HOME', home))
        self.enterContext(patch.object(om_admin, 'POLICY', home / 'admin.json'))
        self.store = st.Store(self.store.root, self.store.root / 'anchor' / 'instance')
        self.store.init()
        admin = om_admin.Admin(self.store, registered=('os',))
        native = FakeNative(project='os')
        started = rt.lifecycle('start', 'lead', 'os', store=self.store, native=native)
        retired = rt.lifecycle('retire', 'lead', 'os', store=self.store, native=native)
        self.assertTrue(retired['ok'])
        worktree = started['record']['worktree']
        run_id = started['record']['run']

        # Case 1: role_pane_conflict — a foreign connected pane occupies the reserved lead worktree.
        native.live = True
        native.pane = {
            'handle': 'term_intruder', 'connected': True, 'worktreePath': worktree,
            'executionHostId': 'local', 'orphaned': False,
            'tabId': 'tab-intruder', 'leafId': 'leaf-intruder', 'incarnationId': 'inc-intruder',
        }
        op_conflict = self.store.create({'capability': 'dev.roles.reestablish', 'state': 'starting',
                                         'args': {'role': 'lead', 'project': 'os'}})
        with patch.object(rt, 'Native', return_value=native):
            res_conflict = rt._front_role(op_conflict, {'role': 'lead', 'project': 'os'}, {}, admin=admin)
        self.assertFalse(res_conflict['ok'])
        settled_conflict = self.store.read(op_conflict['id'])
        self.assertEqual(settled_conflict['state'], 'failed')
        self.assertEqual(settled_conflict['failure'], {
            'code': 'role_pane_conflict',
            'message': 'A live or unproved pane occupies the role or its previous handle.',
        })
        self.assertEqual(settled_conflict['verdict'], settled_conflict['failure']['message'])
        self.assertEqual(admin.view(settled_conflict)['failure'], settled_conflict['failure'])
        self.assertEqual(acli.row(settled_conflict)['failure'], settled_conflict['failure'])
        self.assertIn('role_pane_conflict', '\n'.join(acli.show_lines(settled_conflict)))

        # Case 2: a second RoleProblem — run_generation_changed.
        native.live = False
        native.pane = None
        native.runs[run_id]['consumer_generation'] = int(started['record']['run_generation']) - 1
        op_gen = self.store.create({'capability': 'dev.roles.reestablish', 'state': 'starting',
                                    'args': {'role': 'lead', 'project': 'os'}})
        with patch.object(rt, 'Native', return_value=native):
            res_gen = rt._front_role(op_gen, {'role': 'lead', 'project': 'os'}, {}, admin=admin)
        self.assertFalse(res_gen['ok'])
        settled_gen = self.store.read(op_gen['id'])
        self.assertEqual(settled_gen['state'], 'failed')
        self.assertEqual(settled_gen['failure'], {
            'code': 'run_generation_changed',
            'message': 'The retained Run generation changed.',
        })
        self.assertEqual(settled_gen['verdict'], settled_gen['failure']['message'])
        self.assertEqual(admin.view(settled_gen)['failure'], settled_gen['failure'])

        # Case 3: batch dev.roles.switch also records typed failure code, message and non-empty verdict.
        targets = [{'role': 'lead', 'project': 'os', 'action': 'bring-back'}]
        op_switch = self.store.create({'capability': 'dev.roles.switch', 'state': 'starting',
                                       'args': {'targets': targets}, 'epoch': self.store.state()['epoch']})
        with patch.object(rt, 'Native', return_value=native), \
                patch.object(admin, 'effect_binding', return_value=None):
            res_switch = rt._front_role(op_switch, {'targets': targets}, {}, admin=admin)
        self.assertFalse(res_switch['ok'])
        settled_switch = self.store.read(op_switch['id'])
        self.assertEqual(settled_switch['state'], 'failed')
        self.assertEqual(settled_switch['failure']['code'], settled_switch['role_result']['results'][0]['code'])
        self.assertTrue(settled_switch['failure']['code'])
        self.assertTrue(settled_switch['failure']['message'])
        self.assertTrue(settled_switch['verdict'])

    def test_unsupported_route_and_unknown_role_refused(self):
        with self.assertRaises(rt.RoleProblem) as ctx:
            rt.provider_argv({'role': 'director', 'requested_route': {'agent': 'hermes', 'model': 'x', 'effort': 'low'}})
        self.assertEqual(ctx.exception.code, 'unsupported_route')
        with self.assertRaises(rt.RecordError):
            rt.identity('supervisor')

    def test_option_a_defaults_and_small_repo_lead_routes(self):
        opus_med = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}
        sonnet_med = {'agent': 'claude', 'model': 'claude-sonnet-5-6', 'effort': 'medium'}
        self.assertEqual(rt.OPUS_LEAD_REPOS, frozenset({'os', 'pod'}))
        self.assertFalse(hasattr(rt, 'SMALL_REPOS'))
        self.assertEqual(rt.default_route('director'), opus_med)
        for repo in ('os', 'pod'):
            self.assertEqual(rt.default_route('lead', repo), opus_med)
            self.assertEqual(rt.admitted_route({'role': 'lead', 'project': repo}), opus_med)
        for repo in ('demo-app', 'theme', 'demo-intake', 'unknown-future-repo',
                     'demo-client', 'example.com', 'example-orders', 'sample-site', 'sample-docs', None):
            self.assertEqual(rt.default_route('lead', repo), sonnet_med)
            self.assertEqual(rt.admitted_route({'role': 'lead', 'project': repo}), sonnet_med)
        self.assertIn('immutable mid-session', rt.PROMPT_CACHE_PREFIX_RULE)

    def test_explicit_lead_route_changes_stay_on_claude(self):
        codex = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        existing = {'role': 'lead', 'project': 'pod', 'requested_route': codex}
        self.assertEqual(rt._route_from_options('lead', existing=existing), codex)
        with self.assertRaisesRegex(rt.RoleProblem, 'Repository leads use Claude'):
            rt._route_from_options('lead', existing=existing, effort='medium')

    def test_lead_switch_and_park_close_the_pane_without_sending_a_message(self):
        native = FakeNative(project='pod', live=False)
        started = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native)
        for action in ('switch', 'park'):
            with self.subTest(action=action):
                native.calls.clear()
                result = rt.lifecycle(action, 'lead', 'pod', store=self.store, native=native)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['record']['run'], started['record']['run'])
                writes = [words[:2] for words, write in native.calls if write]
                expected = [('terminal', 'close')]
                if action == 'switch':
                    expected += [('terminal', 'create'), ('orchestration', 'run-use')]
                    self.assertEqual(result['effective_route'], started['effective_route'])
                    self.assertNotEqual(result['record']['provider_session'], started['record']['provider_session'])
                self.assertEqual(writes, expected)

    def test_lead_start_switch_and_resume_titles_and_route_preservation(self):
        class RealNaming(FakeNative):
            apply_sidebar_name = rt.Native.apply_sidebar_name

        def title_calls(native):
            creates = [w[w.index('--title') + 1] for w, write in native.calls if write and w[:2] == ('terminal', 'create')]
            renames = [w[w.index('--title') + 1] for w, write in native.calls if write and w[:2] == ('terminal', 'rename')]
            return creates, renames

        # Director launch_title uses the shared bar renderer with no description.
        self.assertEqual(rt.launch_title({'role': 'director', 'project': 'os'}), 'Director │ opus/med')
        self.assertEqual(
            rt.launch_title({'role': 'director', 'project': 'os',
                             'requested_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}}),
            'Director │ sol/high',
        )

        # 1. Start: pod defaults to Opus/med; demo-app defaults to Sonnet/med; theme preserves explicit route.
        pod_native = RealNaming(project='pod', live=False)
        pod_start = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=pod_native)
        self.assertEqual(pod_start['effective_route'], rt.ROUTES['lead'])
        self.assertEqual(title_calls(pod_native), (['Lead │ pod · opus/med'], ['Lead │ pod · opus/med']))
        create = next(w for w, write in pod_native.calls if write and w[:2] == ('terminal', 'create'))
        command = create[create.index('--command') + 1]
        self.assertIn('OM_BROWSER_SCOPE=none', command)
        self.assertIn('OM_BROWSER_ROLE=Lead', command)

        meta_native = RealNaming(project='demo-app', live=False)
        meta_start = rt.lifecycle('start', 'lead', 'demo-app', store=self.store, native=meta_native)
        self.assertEqual(meta_start['effective_route'], rt.SMALL_REPO_LEAD_ROUTE)
        self.assertEqual(title_calls(meta_native), (['Lead │ demo-app · sonnet/med'], ['Lead │ demo-app · sonnet/med']))

        theme_native = RealNaming(project='theme', live=False)
        theme_start = rt.lifecycle('start', 'lead', 'theme', store=self.store, native=theme_native,
                                   agent='claude', model='claude-opus-5-5', effort='high')
        self.assertEqual(theme_start['effective_route'], {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'})
        self.assertEqual(title_calls(theme_native), (['Lead │ theme · opus/high'], ['Lead │ theme · opus/high']))

        # 2. Switch: explicit route applied on both initial terminal create and sidebar rename.
        meta_native.calls.clear()
        meta_switch = rt.lifecycle('switch', 'lead', 'demo-app', store=self.store, native=meta_native,
                                   model='claude-opus-5-5', effort='high')
        self.assertEqual(meta_switch['effective_route'], {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'})
        self.assertEqual(title_calls(meta_native), (['Lead │ demo-app · opus/high'], ['Lead │ demo-app · opus/high']))

        pod_native.calls.clear()
        pod_switch = rt.lifecycle('switch', 'lead', 'pod', store=self.store, native=pod_native,
                                  agent='claude', model='claude-sonnet-5-6', effort='medium')
        self.assertEqual(pod_switch['effective_route'], rt.SMALL_REPO_LEAD_ROUTE)
        self.assertEqual(title_calls(pod_native), (['Lead │ pod · sonnet/med'], ['Lead │ pod · sonnet/med']))

        # 3. Resume: parked leads preserve their existing actual route on create and sidebar rename.
        rt.lifecycle('park', 'lead', 'demo-app', store=self.store, native=meta_native)
        meta_native.calls.clear()
        with patch.object(rt, 'standing_role_process', return_value=None):
            meta_resume = rt.lifecycle('resume', 'lead', 'demo-app', store=self.store, native=meta_native)
        self.assertEqual(meta_resume['code'], 'started')
        self.assertEqual(meta_resume['effective_route'], {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'})
        self.assertEqual(title_calls(meta_native), (['Lead │ demo-app · opus/high'], ['Lead │ demo-app · opus/high']))

        rt.lifecycle('park', 'lead', 'pod', store=self.store, native=pod_native)
        pod_native.calls.clear()
        with patch.object(rt, 'standing_role_process', return_value=None):
            pod_resume = rt.lifecycle('resume', 'lead', 'pod', store=self.store, native=pod_native)
        self.assertEqual(pod_resume['code'], 'started')
        self.assertEqual(pod_resume['effective_route'], rt.SMALL_REPO_LEAD_ROUTE)
        self.assertEqual(title_calls(pod_native), (['Lead │ pod · sonnet/med'], ['Lead │ pod · sonnet/med']))

        # Already-running resume reuses the live terminal without a new create and refreshes sidebar title.
        meta_native.calls.clear()
        with (patch.object(rt, 'standing_role_process', return_value=None),
              patch.object(rt, '_inspect_live_role_pane', return_value=('live_provider', {'pid': 200, 'start_ticks': '550'}))):
            meta_again = rt.lifecycle('resume', 'lead', 'demo-app', store=self.store, native=meta_native)
        self.assertEqual(meta_again['code'], 'already_running')
        self.assertEqual(title_calls(meta_native), ([], ['Lead │ demo-app · opus/high']))
        self.assertTrue(rt._is_legacy_role_title('lead', 'Lead │ opus/high │ demo-app',
                                                 meta_resume['effective_route'], project='demo-app'))
        self.assertTrue(rt._is_legacy_role_title('lead', 'Lead │ opus/high',
                                                 meta_resume['effective_route'], project='demo-app'))
        self.assertFalse(rt._is_legacy_role_title('lead', 'Lead │ opus/high │ custom',
                                                  meta_resume['effective_route'], project='demo-app'))

        # 4. Director start, switch, already-running legacy normalize, canonical keep, and custom-title preservation.
        class TitledNative(RealNaming):
            def __init__(self, *a, current_title=None, **kw):
                super().__init__(*a, **kw)
                self.current_title = current_title

            def orca(self, *words, write=False, timeout=30):
                reply = super().orca(*words, write=write, timeout=timeout)
                if words[:2] == ('terminal', 'show') and reply.get('ok') and self.current_title is not None:
                    reply['result']['terminal']['title'] = self.current_title
                return reply

        dir_native = TitledNative(project='os', live=False)
        dir_start = rt.lifecycle('start', 'director', store=self.store, native=dir_native)
        self.assertEqual(dir_start['code'], 'started')
        self.assertEqual(title_calls(dir_native), (['Director │ opus/med'], ['Director │ opus/med']))

        # Already-running Director with old default 'Director' or 'Director · opus/med' normalizes to bar title.
        for legacy in ('Director', 'Director · opus/med'):
            dir_native.calls.clear()
            dir_native.current_title = legacy
            with (patch.object(rt, 'standing_role_process', return_value=None),
                  patch.object(rt, '_inspect_live_role_pane', return_value=('live_provider', {'pid': 201, 'start_ticks': '550'}))):
                again = rt.lifecycle('resume', 'director', store=self.store, native=dir_native)
            self.assertEqual(again['code'], 'already_running')
            self.assertEqual(title_calls(dir_native), ([], ['Director │ opus/med']))

        # Already-running Director with canonical title or custom title is NOT renamed.
        for kept in ('Director │ opus/med', 'My Custom Director Tab'):
            dir_native.calls.clear()
            dir_native.current_title = kept
            with (patch.object(rt, 'standing_role_process', return_value=None),
                  patch.object(rt, '_inspect_live_role_pane', return_value=('live_provider', {'pid': 201, 'start_ticks': '550'}))):
                again = rt.lifecycle('resume', 'director', store=self.store, native=dir_native)
            self.assertEqual(again['code'], 'already_running')
            self.assertEqual(title_calls(dir_native), ([], []))

        # Director switch applies new route in both terminal create and sidebar rename.
        dir_native.calls.clear()
        dir_native.current_title = None
        dir_switch = rt.lifecycle('switch', 'director', store=self.store, native=dir_native,
                                  agent='codex', model='gpt-6.2-sol', effort='high')
        self.assertEqual(dir_switch['effective_route'], {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'})
        self.assertEqual(title_calls(dir_native), (['Director │ sol/high'], ['Director │ sol/high']))

    def test_cli_refuses_the_retired_advisor_option_and_keeps_plan_mode(self):
        for argv in (['director', 'status', '--advisor', 'off'], ['lead', 'pod', 'status', '--advisor=on']):
            with self.subTest(argv=argv), patch('sys.stderr', io.StringIO()) as err:
                with self.assertRaises(SystemExit) as refused:
                    rt.main(argv)
                self.assertEqual(refused.exception.code, 2)
                self.assertIn('unrecognized arguments', err.getvalue())
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            rc = rt.main(['director', 'start', '--json'])
        self.assertEqual(rc, 0)
        plan = json.loads(buf.getvalue())
        self.assertTrue(plan['plan'])
        self.assertEqual(plan['action'], 'start')


class RunWriterNative(rt.Native):
    """Local Orca receipts and state for the standing role writer."""

    runtime = 'rt-test'
    request = '11111111-1111-4111-8111-111111111111'

    def __init__(self, record, *, live=False):
        super().__init__(record['project'])
        self.calls = []
        self.old = dict(handle=record['terminal'], incarnationId=record['incarnation'],
                        connected=True, orphaned=False, worktreePath=record['worktree'], executionHostId='local',
                        agentIdentity=record['requested_route']['agent'], worktreeId='workspace-id',
                        ptyId='pty-old', tabId='tab-old', leafId='leaf-old')
        self.new = dict(self.old, handle='term_new-role', incarnationId='inc-new',
                        ptyId='pty-new', tabId='tab-new', leafId='leaf-new')
        self.branch = record['branch']
        self.session = record.get('provider_session')
        self.agent_sessions = None
        self.panes = {self.old['handle']: self.old} if live else {}
        self.run = dict(id=record['run'], coordinator_handle=record['terminal'], consumer_generation=3, legacy=0)
        self.overrides = {}

    def reply(self, **result):
        return {'ok': True, '_meta': {'runtimeId': self.runtime}, 'result': result}

    def orca(self, *words, write=False, timeout=30):
        command = words[:2]
        self.calls.append((words, write))
        if command in self.overrides:
            return self.overrides[command](words)
        if command == ('terminal', 'show'):
            return self.reply(terminal=self.panes.get(words[words.index('--terminal') + 1]))
        if command == ('terminal', 'list'):
            names = {pane['tabId'] for pane in self.panes.values()}
            layout = {'worktreePath': self.old['worktreePath'], 'worktreeId': self.old['worktreeId'],
                      'root': {'type': 'group', 'tabs': [{'tabId': tab} for tab in sorted(names)]}}
            return self.reply(terminals=list(self.panes.values()), totalCount=len(self.panes), truncated=False,
                              hostScope={'hostIds': ['local'], 'omittedHostIds': []}, visualLayouts=[layout])
        if command == ('agent', 'list'):
            if self.agent_sessions is not None:
                return self.reply(agents=list(self.agent_sessions), truncated=False)
            agents = []
            for idx, pane in enumerate(self.panes.values()):
                if pane.get('connected') and not pane.get('orphaned') and pane.get('agentIdentity') and self.session:
                    sid = pane.get('orcaSessionId') or (
                        self.session if idx == 0 else f'77777777-7777-4777-8777-{idx:012d}'
                    )
                    agents.append({
                        'orcaSessionId': sid,
                        'kind': 'terminal',
                        'agent': pane['agentIdentity'],
                        'worktreeId': pane.get('worktreeId', ''),
                        'hostId': pane.get('executionHostId', 'local'),
                        'paneKey': f"{pane['tabId']}:{pane['leafId']}",
                    })
            return self.reply(agents=agents, truncated=False)
        if command == ('worktree', 'show'):
            return self.reply(worktree={'path': self.old['worktreePath'], 'id': self.old['worktreeId'],
                                       'branch': self.branch, 'hostId': 'local', 'instanceId': 'workspace-instance',
                                       'isMainWorktree': False})
        if command == ('terminal', 'create'):
            self.panes[self.new['handle']] = self.new
            return self.reply(terminal=self.new)
        if command == ('terminal', 'close'):
            handle = words[words.index('--terminal') + 1]
            self.panes.pop(handle)
            release_run_holder(self.run, handle)
            return self.reply(close={'handle': handle, 'ptyKilled': True})
        if command == ('orchestration', 'run-show'):
            return self.reply(run=dict(self.run))
        if command == ('orchestration', 'run-current'):
            return self.reply(run=dict(self.run) if self.run['coordinator_handle'] == words[words.index('--from') + 1]
                              else None)
        if command == ('orchestration', 'run-use'):
            self.run.update(coordinator_handle=self.new['handle'], consumer_generation=self.run['consumer_generation'] + 1)
            return self.reply(run=dict(self.run))
        return self.reply()

    def mutations(self):
        return [words[:2] for words, write in self.calls if write and words[:2] in (
            ('terminal', 'create'), ('terminal', 'close'), ('orchestration', 'run-create'), ('orchestration', 'run-use'))]


class RunsProviderTests(unittest.TestCase):
    def test_only_a_provider_program_counts_and_an_unreadable_process_raises(self):
        # #1297/#1304: one rule for "is this process an agent", used by the restart card and by a seat's bring-back.
        claude = '/home/j3w1/.local/share/claude/versions/2.1.357'
        with tempfile.TemporaryDirectory() as directory:
            for number, (exe, words, in_argv, expected) in enumerate((
                    (claude, ['claude', '--resume', 'x'], True, True), (claude + ' (deleted)', ['claude'], False, True),
                    (claude, ['renamed'], False, True), (claude, [], False, True),
                    (claude, ['ugrep', '-r', 'x'], True, False), (claude, ['/usr/bin/rg', 'x'], True, False),
                    (claude, ['bfs'], False, False), ('/usr/bin/node', ['node', 'x.js', 'x'], True, True),
                    ('/usr/bin/node', ['node', 'x.js'], False, False),
                    ('/usr/bin/node', ['node', '/opt/codex.js'], False, True), ('/usr/bin/codex', ['codex'], False, True),
                    ('/home/j3w1/.local/share/agy/versions/1/agy', ['agy'], False, True),
                    ('/usr/bin/bash', ['bash', '/opt/launch-agy'], False, True),
                    ('/usr/bin/bash', ['bash', '-c', 'echo x'], True, False), ('/usr/bin/grep', ['grep', 'x'], True, False))):
                with self.subTest(exe=exe, words=words, in_argv=in_argv):
                    path = pathlib.Path(directory) / str(number)
                    path.mkdir()
                    os.symlink(exe, path / 'exe')
                    (path / 'cmdline').write_bytes(b''.join(word.encode() + b'\0' for word in words))
                    self.assertIs(rt.runs_provider(path, in_argv=in_argv), expected)
            (path / 'cmdline').unlink()
            for missing in (path, pathlib.Path(directory) / 'gone'):
                with self.assertRaises(OSError):
                    rt.runs_provider(missing, in_argv=False)


class RunWriterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = st.Store(pathlib.Path(tmp.name))
        self.records = rt.RoleRecords(self.store)
        route = rt.default_route('director')
        self.record = self.records.change('director', None, lambda row: None, create=dict(
            rt.placement('director'), schema=rt.SCHEMA, state='running', terminal='term_old-role',
            incarnation='inc-old', run='run_retained', run_generation=3, host='local', boot_id=st.boot_id(),
            orca_runtime=RunWriterNative.runtime, requested_route=route, effective_route=route))

    def apply(self, native, action='bring-back'):
        return rt.lifecycle(action, 'director', store=self.store, native=native)

    def test_park_preserves_the_role_when_a_live_terminal_close_is_not_proved(self):
        for code, outcome, expected in (('terminal_stop_live', 'held', 'terminal_still_live'),
                                         ('runtime_timeout', 'unknown', 'terminal_close_unverified')):
            with self.subTest(code=code):
                native = RunWriterNative(self.record, live=True)
                native.overrides[('terminal', 'close')] = lambda _: {'ok': False, 'code': code, 'outage': False}
                result = self.apply(native, 'park')
                self.assertEqual((result['outcome'], result['code']), (outcome, expected))
                self.assertEqual(self.records.get('director'), self.record)
                self.assertEqual(native.mutations(), [('terminal', 'close')])

    def test_park_and_reconcile_hold_when_a_competing_writer_changes_the_record(self):
        for action, live in (('park', False), ('reconcile', False), ('reconcile', True)):
            with self.subTest(action=action, live=live):
                self.records.change('director', None, lambda row: row.update(advisor_enabled=True))
                native = RunWriterNative(self.record, live=live)

                def show(_):
                    self.records.change('director', None, lambda row: row.update(advisor_enabled=False))
                    return native.reply(terminal=native.old if live else None)

                native.overrides[('terminal', 'show')] = show
                result = self.apply(native, action)
                self.assertEqual((result['outcome'], result['code']), ('held', 'role_record_changed'))
                self.assertEqual(result['record'], self.records.get('director'))
                self.assertEqual(result['record']['state'], 'running')
                self.assertFalse(result['record']['advisor_enabled'])
                self.assertFalse(any(write for _, write in native.calls))

    def test_bring_back_refuses_a_missing_provider_session_even_with_an_empty_process_tree(self):
        native = RunWriterNative(self.record)
        absent = rt._prove_session_absent
        with (tempfile.TemporaryDirectory() as proc,
              patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
              patch.object(rt, '_prove_session_absent',
                           side_effect=lambda row, **kw: absent(row, proc=pathlib.Path(proc), **kw))):
            result = self.apply(native)
        self.assertEqual((result['outcome'], result['code']), ('held', 'rebind_process_unverified'))
        self.assertEqual(native.mutations(), [])
        self.assertEqual(self.records.get('director'), self.record)

    # The Run writer cases below supply a successful census to exercise the separate Run gate.
    @patch.object(rt, '_prove_session_absent', return_value=True)
    def test_retain_only_unbound_or_proved_absent_holder(self, _absent):
        native = RunWriterNative(self.record, live=True)
        native.old['incarnationId'] = 'inc-reused'
        self.assertEqual(self.apply(native)['code'], 'role_pane_conflict')
        self.assertEqual(native.mutations(), [])
        native.panes.clear()
        native.run['consumer_generation'] = 4
        self.assertEqual(self.apply(native)['code'], 'run_generation_changed')
        self.assertEqual(native.mutations(), [])
        native.run['consumer_generation'] = 3
        result = self.apply(native)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['run'], self.record['run'])
        self.assertEqual(result['record']['run_generation'], 4)
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    @patch.object(rt, '_prove_session_absent', return_value=True)
    def test_retained_run_drift_after_create_holds_created_pane(self, _absent):
        native = RunWriterNative(self.record)

        def created(_):
            native.panes[native.new['handle']] = native.new
            native.run['coordinator_handle'] = 'term_foreign'
            return native.reply(terminal=native.new)

        native.overrides[('terminal', 'create')] = created
        self.assertEqual(self.apply(native)['outcome'], 'held')
        self.assertEqual(native.mutations(), [('terminal', 'create')])
        self.assertEqual(self.records.get('director')['pending']['pane']['terminal'], native.new['handle'])
        self.assertEqual(self.apply(native, 'start')['code'], 'role_launch_pending')
        self.assertEqual(native.mutations(), [('terminal', 'create')])

    def test_stale_claim_holds_if_native_vacancy_is_unproved(self):
        partial = RunWriterNative(self.record)
        partial.overrides[('terminal', 'list')] = lambda _: partial.reply(
            terminals=[], totalCount=0, truncated=True,
            hostScope={'hostIds': ['local'], 'omittedHostIds': []},
        )
        occupied = RunWriterNative(self.record)
        occupied.panes['term_unexplained'] = dict(
            occupied.new, handle='term_unexplained', incarnationId='inc-unexplained',
        )
        for native, reason in ((partial, 'rebind_inventory_unavailable'), (occupied, 'role_pane_conflict')):
            with self.subTest(reason=reason):
                result = self.apply(native)
                self.assertEqual((result['outcome'], result['code']), ('held', reason))
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('director'), self.record)

    def test_retired_run_or_non_reestablish_cannot_fall_back_to_create(self):
        native = RunWriterNative(self.record)
        native.run['status'] = 'retired'
        self.assertEqual(self.apply(native)['code'], 'run_unverified')
        self.assertEqual(self.apply(native, 'reestablish')['code'], 'run_unverified')
        native.overrides[('orchestration', 'run-show')] = lambda _: {
            'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}
        self.assertEqual(self.apply(native)['code'], 'run_not_found')
        native.panes[native.old['handle']] = native.old
        self.assertEqual(self.apply(native, 'reestablish')['code'], 'role_pane_conflict')
        self.assertEqual(native.mutations(), [])

    def test_reestablish_missing_run_on_vacant_workspace_creates_fresh_fenced_run(self):
        # 1) Missing runtimeId on run_not_found holds with zero mutations.
        no_rt = RunWriterNative(self.record)
        no_rt.overrides[('orchestration', 'run-show')] = lambda _: {'ok': False, 'code': 'run_not_found'}
        self.assertEqual((self.apply(no_rt, 'reestablish')['outcome'],
                          self.apply(no_rt, 'reestablish')['code']), ('held', 'run_runtime_unverified'))
        self.assertEqual(no_rt.mutations(), [])

        # 2) Truncated inventory on run_not_found holds with zero mutations.
        partial = RunWriterNative(self.record)
        partial.overrides[('orchestration', 'run-show')] = lambda _: {
            'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': partial.runtime}}
        partial.overrides[('terminal', 'list')] = lambda _: partial.reply(
            terminals=[], totalCount=0, truncated=True,
            hostScope={'hostIds': ['local'], 'omittedHostIds': []},
        )
        res_partial = self.apply(partial, 'reestablish')
        self.assertEqual((res_partial['outcome'], res_partial['code']), ('held', 'rebind_inventory_unavailable'))
        self.assertEqual(partial.mutations(), [])

        # 3) Proven vacant workspace + live-runtime run_not_found creates a fresh fenced pane + Run.
        native = RunWriterNative(self.record)
        created_runs = {}

        def run_show(words):
            rid = words[words.index('--id') + 1]
            if rid in created_runs:
                return native.reply(run=dict(created_runs[rid]))
            return {'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}

        def run_current(words):
            handle = words[words.index('--from') + 1]
            matched = next((r for r in created_runs.values() if r['coordinator_handle'] == handle), None)
            return native.reply(run=dict(matched) if matched else None)

        def run_create(words):
            handle = words[words.index('--from') + 1]
            row = {'id': 'run_replacement001', 'coordinator_handle': handle, 'consumer_generation': 1, 'legacy': 0}
            created_runs[row['id']] = row
            return native.reply(run=dict(row))

        native.overrides[('orchestration', 'run-show')] = run_show
        native.overrides[('orchestration', 'run-current')] = run_current
        native.overrides[('orchestration', 'run-create')] = run_create
        result = self.apply(native, 'reestablish')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['run'], 'run_replacement001')
        self.assertEqual(result['record']['run_generation'], 1)
        self.assertEqual(result['record']['terminal'], native.new['handle'])
        self.assertIsNone(result['record']['pending'])
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-create')])

        # 4) Readback mismatch after run-create fails closed as unknown/run_create_unverified, never publishing running.
        bad = RunWriterNative(self.record)
        self.records.change('director', None, lambda r: r.update(self.record))
        bad.overrides[('orchestration', 'run-show')] = lambda words: (
            bad.reply(run={'id': 'run_badreadback', 'coordinator_handle': 'term_foreign',
                           'consumer_generation': 1, 'legacy': 0})
            if words[words.index('--id') + 1] == 'run_badreadback'
            else {'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': bad.runtime}}
        )
        bad.overrides[('orchestration', 'run-current')] = lambda _: bad.reply(run=None)
        bad.overrides[('orchestration', 'run-create')] = lambda words: bad.reply(
            run={'id': 'run_badreadback', 'coordinator_handle': words[words.index('--from') + 1],
                 'consumer_generation': 1, 'legacy': 0})
        res_bad = self.apply(bad, 'reestablish')
        self.assertEqual((res_bad['outcome'], res_bad['code']), ('unknown', 'run_create_unverified'))
        saved_bad = self.records.get('director')
        self.assertEqual(saved_bad['state'], 'starting')
        self.assertIsNotNone(saved_bad['pending'])
        self.assertEqual(saved_bad['run'], self.record['run'])

    @patch.object(rt, '_prove_session_absent', return_value=True)
    def test_unknown_use_replays_only_the_exact_reported_request(self, _absent):
        native = RunWriterNative(self.record)
        receipt = dict(native.run, coordinator_handle=native.new['handle'], consumer_generation=4)

        def use(words):
            if '--retry-request' in words:
                self.assertEqual(words[words.index('--retry-request') + 1], native.request)
                self.assertEqual(self.records.get('director')['pending']['run_request'], native.request)
                return native.reply(run=receipt)
            native.run.update(receipt)
            return {'ok': False, 'code': 'runtime_timeout', 'run_request': native.request}

        native.overrides[('orchestration', 'run-use')] = use
        native.overrides[('orchestration', 'request-show')] = lambda _: native.reply(
            requestId=native.request, method='orchestration.runUse', state='completed')
        result = self.apply(native)
        self.assertTrue(result['ok'], result)
        self.assertIsNone(result['record']['pending'])
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use'),
                                              ('orchestration', 'run-use')])

    @patch.object(rt, '_prove_session_absent', return_value=True)
    def test_unresolved_use_preserves_pane_and_pending_request(self, _absent):
        native = RunWriterNative(self.record)
        native.overrides[('orchestration', 'run-use')] = lambda _: {
            'ok': False, 'code': 'runtime_timeout', 'run_request': native.request}
        native.overrides[('orchestration', 'request-show')] = lambda _: dict(native.reply(
            requestId=native.request, method='orchestration.runUse', state='completed'),
            _meta={'runtimeId': 'another-runtime'})
        result = self.apply(native)
        self.assertEqual((result['outcome'], result['code']), ('unknown', 'run_use_unverified'))
        self.assertEqual(result['record']['pending']['run_request'], native.request)
        self.assertIn(native.new['handle'], native.panes)
        self.assertEqual(self.apply(native, 'bring-back')['code'], 'role_launch_pending')
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_pending_native_request_refuses_duplicate_create(self):
        native = RunWriterNative(self.record)
        self.records.change('lead', 'pod', lambda row: None, create=dict(
            rt.placement('lead', 'pod'), state='starting', pending={'run_request': native.request}))
        for action in ('start', 'bring-back'):
            result = rt.lifecycle(action, 'lead', 'pod', store=self.store, native=native)
            self.assertEqual(result['code'], 'role_launch_pending')
            self.assertEqual(result['record']['pending']['run_request'], native.request)
        self.assertEqual(native.calls, [])

    def test_switch_requires_exact_pane_positive_close_and_exit_readback(self):
        native = RunWriterNative(self.record, live=True)
        native.overrides[('terminal', 'show')] = lambda _: native.reply(terminal=dict(native.old, incarnationId='wrong'))
        self.assertEqual(self.apply(native, 'switch')['outcome'], 'held')
        self.assertEqual(native.mutations(), [])
        del native.overrides[('terminal', 'show')]
        native.overrides[('terminal', 'close')] = lambda _: {'ok': False, 'code': 'terminal_tab_pinned'}
        self.assertEqual(self.apply(native, 'switch')['outcome'], 'held')
        native.overrides[('terminal', 'close')] = lambda _: {'ok': False, 'code': 'orca_unavailable'}
        self.assertEqual(self.apply(native, 'switch')['outcome'], 'unknown')
        self.assertEqual(self.apply(native, 'switch')['outcome'], 'held')
        self.assertEqual(native.mutations(), [('terminal', 'close'), ('terminal', 'close')])

    def test_switch_does_not_treat_close_receipt_or_park_history_as_exit(self):
        self.record = self.records.change('director', None, lambda row: row.update(
            runtime_history=[{'kind': 'park', 'prior': rt.runtime_binding(row)}]))
        native = RunWriterNative(self.record)
        self.assertEqual(self.apply(native, 'switch')['outcome'], 'held')
        self.assertEqual(native.mutations(), [])
        native.panes[native.old['handle']] = native.old
        native.overrides[('terminal', 'close')] = lambda _: native.reply(close={
            'handle': native.old['handle'], 'ptyKilled': True})
        self.assertEqual(self.apply(native, 'switch')['code'], 'switch_exit_unverified')
        self.assertEqual(native.mutations(), [('terminal', 'close')])

    def test_switch_keeps_pending_when_dispatched_close_reports_a_live_pane(self):
        native = RunWriterNative(self.record, live=True)
        native.overrides[('terminal', 'close')] = lambda _: {'ok': False, 'code': 'terminal_stop_live'}
        result = self.apply(native, 'switch')
        self.assertEqual((result['outcome'], result['code']), ('held', 'terminal_still_live'))
        pending = self.records.get('director')['pending']
        self.assertEqual(pending['previous'], rt.runtime_binding(self.record))
        native.panes.clear()
        self.assertEqual(self.apply(native)['code'], 'role_launch_pending')
        self.assertEqual(self.records.get('director')['pending'], pending)
        self.assertEqual(native.mutations(), [('terminal', 'close')])

    def test_switch_cli_returns_nonzero_for_a_held_or_unknown_result(self):
        for bad_incarnation, outcome in ((True, 'held'), (False, 'unknown')):
            with self.subTest(outcome=outcome):
                native = RunWriterNative(self.record, live=True)
                if bad_incarnation:
                    native.old['incarnationId'] = 'inc-other'
                else:
                    native.overrides[('terminal', 'close')] = lambda _: {'ok': False, 'code': 'runtime_timeout'}
                out = io.StringIO()
                with (patch.object(rt.st, 'Store', return_value=self.store), patch.object(rt, 'Native', return_value=native),
                      patch('sys.stdout', out)):
                    rc = rt.main(['director', 'switch', '--json', 'apply'])
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(out.getvalue())['outcome'], outcome)
                self.assertNotIn(('terminal', 'create'), native.mutations())

    def test_switch_rebinds_after_positive_close(self):
        native = RunWriterNative(self.record, live=True)
        result = self.apply(native, 'switch')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['runtime_history'][-1]['exit']['kind'], 'terminal_close')
        self.assertEqual(native.mutations(), [('terminal', 'close'), ('terminal', 'create'), ('orchestration', 'run-use')])

    def test_switch_saves_the_new_tab_pane_key(self):
        # #1296: the record kept the closed tab's key, so the mail hook skipped the new tab as pane_mismatch.
        self.record = self.records.change(self.record['role'], self.record['project'],
                                          lambda row: row.update(pane_key='tab-old:leaf-old'))
        result = self.apply(RunWriterNative(self.record, live=True), 'switch')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.records.get(self.record['role'], self.record['project'])['pane_key'], 'tab-new:leaf-new')

    def test_changed_boot_proves_exit_only_when_seat_is_clear(self):
        self.record = self.records.change('director', None, lambda row: row.update(boot_id=RunWriterNative.request))
        native = RunWriterNative(self.record, live=True)
        self.assertEqual(self.apply(native, 'switch')['outcome'], 'held')
        self.assertEqual(native.mutations(), [])
        native.panes.clear()
        result = self.apply(native, 'switch')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['runtime_history'][-1]['exit']['kind'], 'changed_boot')
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])


class RoleRebindTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = st.Store(pathlib.Path(tmp.name))
        self.records = rt.RoleRecords(self.store)
        self.role, self.project = 'director', 'os'
        place = rt.placement(self.role, self.project)
        self.route = rt.default_route(self.role, self.project)
        self.session = '11111111-1111-1111-1111-111111111111'
        self.old = self.records.change(self.role, self.project, lambda row: None, create={
            **place, 'state': 'parked', 'host': 'local', 'boot_id': 'boot-test', 'terminal': 'term_old',
            'incarnation': 'inc-old', 'orca_runtime': 'runtime-new', 'run': 'run_retained',
            'requested_route': self.route, 'effective_route': self.route, 'provider_session': self.session,
            'provider_process': {'pid': 1234, 'start_ticks': '200'},
            'status_nonce': '1' * 32, 'session_reuse': {'mode': 'started'},
            'runtime_history': [{'kind': 'park', 'prior': {'terminal': 'term_earlier'}}],
        })
        self.pane = {'handle': 'term_reopened', 'incarnationId': 'inc-real', 'executionHostId': 'local',
                     'worktreePath': place['worktree'], 'worktreeId': 'workspace-id', 'ptyId': 'pty-reopened',
                     'agentIdentity': 'claude', 'connected': True, 'orphaned': False,
                     'tabId': 'tab-real', 'leafId': 'leaf-real'}
        self.panes = [self.pane]
        self.process = {'pid': 4242, 'start_ticks': '550'}
        self.arguments = ['/path/claude', '--resume', self.session,
                          '--model', self.route['model'], '--effort', self.route['effort'],
                          '--settings', '{}', *rt.role_mcp_flags(self.role, 'claude')]
        self.run = {'id': 'run_retained', 'legacy': 0, 'consumer_generation': 3,
                    'coordinator_handle': self.old['terminal']}
        self.current = None
        self.bind_updates = True
        self.runtime = 'runtime-new'
        self.truncated = False
        self.screen = None
        self.calls = []
        self.native = rt.Native(self.project, orca_fn=self.orca)
        stat = patch.object(rt, 'process_stat', side_effect=FileNotFoundError)
        self.old_process_stat = stat.start()
        self.addCleanup(stat.stop)

    def orca(self, *words, write=False, timeout=30):
        self.calls.append((words, write))
        terminal = words[words.index('--terminal') + 1] if '--terminal' in words else None
        match words[:2]:
            case ('terminal', 'list'):
                tabs = sorted({p['tabId'] for p in self.panes})
                layout = {'worktreePath': self.old['worktree'],
                          'root': {'type': 'group', 'tabs': [{'tabId': tab} for tab in tabs]}}
                result = {'terminals': self.panes, 'totalCount': len(self.panes), 'truncated': self.truncated,
                          'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}, 'visualLayouts': [layout]}
            case ('terminal', 'show'):
                if terminal == self.old['terminal'] and not any(p['handle'] == terminal for p in self.panes):
                    return {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                            '_meta': {'runtimeId': self.runtime}}
                result = {'terminal': next((p for p in self.panes if p['handle'] == terminal), None)}
            case ('terminal', 'read'):
                result = {'terminal': self.screen}
            case ('worktree', 'show'):
                result = {'worktree': {'path': self.old['worktree'], 'id': self.pane['worktreeId'],
                                       'branch': 'refs/heads/' + self.old['branch'], 'hostId': 'local',
                                       'instanceId': 'workspace-instance', 'isMainWorktree': False}}
            case ('orchestration', 'run-show'):
                result = {'run': dict(self.run)}
            case ('orchestration', 'run-current'):
                result = {'run': self.current}
            case ('orchestration', 'run-use'):
                if self.bind_updates:
                    self.run = dict(self.run, coordinator_handle=words[words.index('--from') + 1])
                    self.current = dict(self.run)
                result = {'run': {'id': self.run['id']}}
            case _:
                self.fail(f'Unexpected native request: {words[:2]}')
        return {'ok': True, 'result': result, '_meta': {'runtimeId': self.runtime}}

    def reconcile(self, *, expected_scope_exception=None):
        with (patch.object(rt.st, 'boot_id', return_value='boot-test'),
              patch.object(rt, '_reopened_provider', return_value=(self.process, self.arguments)) as provider):
            result = rt.lifecycle('reconcile', self.role, self.project, store=self.store, native=self.native,
                                  rebind=True)
        if expected_scope_exception is not None:
            self.assertEqual(provider.call_count, 2)
            for call in provider.call_args_list:
                self.assertEqual(call.kwargs, {'role': self.role, 'allow_missing_scope': expected_scope_exception})
        return result

    def assert_held(self, code, *, writes=0):
        result = self.reconcile()
        self.assertFalse(result['ok'])
        self.assertEqual(result['outcome'], 'held')
        self.assertEqual(result['code'], code)
        self.assertTrue(result['message'])
        self.assertEqual(self.records.get(self.role, self.project), self.old)
        self.assertEqual(sum(write for _, write in self.calls), writes)
        return result

    def test_director_launch_observes_managed_and_plain_claude_arguments(self):
        record = dict(self.old, state='running')
        managed = rt.provider_argv(record)
        plain = [managed[0]]
        missing_both = ['--settings with the Director state-card hooks', '--autocompact 330k']
        for arguments, missing in (
                (managed, []),
                (plain, missing_both),
                ([*plain, '--continue', '--verbose'], missing_both),
                ([*managed, '--verbose'], []),
                ([*plain, '--', '--autocompact=330k'], missing_both),
                ([*plain, '--settings={}', '--autocompact=330k'], ['--settings with the Director state-card hooks']),
                ([*managed[:managed.index('--autocompact')], *managed[managed.index('--settings'):]],
                 ['--autocompact 330k'])):
            with (self.subTest(missing=missing),
                  patch.object(self.records, 'get', return_value=record),
                  patch.object(rt.st, 'boot_id', return_value=record['boot_id']),
                  patch.object(rt, '_reopened_provider', return_value=(self.process, arguments)) as provider):
                self.pane['agentIdentity'] = None if arguments == plain else 'claude'
                observation = rt.director_launch_observation(self.records, self.native)
                self.assertEqual(observation, {'process': ('boot-test', 4242, '550'),
                                               'run': 'run_retained', 'missing': missing})
                self.assertEqual(provider.call_args.args[0]['agentIdentity'], 'claude')
                self.assertEqual(provider.call_args.kwargs, {'role': 'director', 'allow_unfenced': True})
        self.assertFalse(any(write for _, write in self.calls))

    def test_reopened_dev_lead_records_missing_mail_hooks(self):
        self.configure_reopened_lead()
        result = self.reconcile()
        self.assertEqual(result['code'], 'reconciled_rebound', result)
        self.assertTrue(result['record']['lead_mail_hook_missing'])
        argv = rt.provider_argv(result['record'])
        self.assertTrue(mail.launch_has_hooks(argv))

    def test_exact_reopen_rebinds_real_incarnation_and_passes_result_caller_check(self):
        from om_admin_callers import CallerFlow, _role_sender, _native_check, recipient_binding

        result = self.reconcile(expected_scope_exception=False)
        self.assertEqual(result['code'], 'reconciled_rebound')
        row = self.records.get(self.role, self.project)
        self.assertEqual((row['terminal'], row['incarnation'], row['orca_runtime'], row['state']),
                         (self.pane['handle'], self.pane['incarnationId'], self.runtime, 'running'))
        for key in ('provider_session', 'run', 'requested_route', 'effective_route', 'worktree', 'branch',
                    'status_nonce', 'session_reuse'):
            self.assertEqual(row[key], self.old[key])
        self.assertEqual(row['provider_process'], self.process)
        self.assertEqual(row['runtime_history'][:-1], self.old['runtime_history'])
        self.assertEqual(row['runtime_history'][-1]['kind'], 'rebind')
        self.assertTrue(rt.slot_exited(row, self.old['terminal'], self.old['incarnation']))
        self.assertTrue(rt.run_terminal_exited(row, self.old['run'], self.old['terminal']))
        admin = types.SimpleNamespace(store=self.store, registered=(self.project,))
        flow = CallerFlow(admin, native=self.native, roles=self.records)
        sender = {'handle': self.pane['handle'], 'pane': 'tab-real:leaf-real'}
        peer = types.SimpleNamespace(check=lambda: None)
        target = _role_sender(flow, {'sender': sender}, peer)
        self.assertEqual((target['run'], target['terminal']), (self.old['run'], self.pane['handle']))
        _native_check(admin, recipient_binding(admin, target, flow=flow), flow=flow, sender=sender, peer=peer)
        with patch('om_admin_callers.CallerFlow', return_value=flow):
            result = tr.work_internal(admin, {'v': 1, 'op': 'work.result', 'sender': sender,
                                               'id': 'tg-723', 'text': 'Reconcile passed.'},
                                      {'kind': 'orca-question'}, peer=peer)
        self.assertTrue(result['recorded'])
        self.assertEqual([words[:2] for words, write in self.calls if write], [('orchestration', 'run-use')])
        self.assertEqual(self.reconcile()['code'], 'reconciled_live')
        self.assertEqual(self.records.get(self.role, self.project), row)

    def test_two_connected_panes_refuse(self):
        self.panes.append(dict(self.pane, handle='term_second', incarnationId='inc-second'))
        self.assert_held('rebind_ambiguous')

    def configure_reopened_lead(self):
        self.role = 'lead'
        place = rt.placement(self.role, self.project)
        route = rt.default_route(self.role, self.project)
        self.old = self.records.change(self.role, self.project, lambda row: None, create={
            **self.old, **place, 'state': 'running', 'requested_route': route, 'effective_route': route,
        })
        self.pane.update(worktreePath=place['worktree'])
        self.arguments = ['/path/claude', '--resume', self.session, '--model', route['model'],
                          '--effort', route['effort'], '--settings', '{}', *rt.role_mcp_flags('lead', 'claude')]

    def test_reopened_lead_passes_typed_operation_caller_binding(self):
        from om_admin_callers import CallerFlow, operation_internal

        self.configure_reopened_lead()
        self.pane['paneKey'] = None
        self.arguments[2] = '22222222-2222-2222-2222-222222222222'
        self.assert_held('rebind_session_mismatch')
        self.arguments[2] = self.session
        self.current = dict(self.run, id='run_other', coordinator_handle=self.pane['handle'])
        self.assert_held('rebind_run_conflict')
        admin = types.SimpleNamespace(store=self.store, registered=(self.project,), ctx={}, refresh_policy=lambda: None)
        flow = CallerFlow(admin, native=self.native, roles=self.records)
        sender = {'handle': self.pane['handle'], 'pane': 'tab-real:leaf-real'}
        peer = types.SimpleNamespace(check=lambda: None)
        request = {'v': 1, 'op': 'operation.request', 'sender': sender, 'capability': 'admin.resolve',
                   'args': {'op': 'op-0123456789ab', 'outcome': 'failed', 'evidence': 'Fixture operation failed.'},
                   'client_ref': 'lead-reopened', 'authority': {'card': 'Fixture settlement.'}}
        who = {'kind': 'orca-question'}
        with patch('om_admin_callers.propose_card', return_value={'fixture': True}) as propose:
            with self.assertRaisesRegex(Refused, 'not a verified current role terminal'):
                operation_internal(admin, request, who, peer=peer, flow=flow)
            propose.assert_not_called()
            self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=4)
            self.current = dict(self.run)
            result = self.reconcile(expected_scope_exception=True)
            self.assertEqual(result['code'], 'reconciled_rebound', result)
            history = result['record']['runtime_history'][-1]
            self.assertEqual(history['reason'], 'retained_provider_session')
            self.assertEqual((history['prior']['terminal'], history['prior']['run']),
                             (self.old['terminal'], self.old['run']))
            self.assertEqual((history['current']['terminal'], history['current']['run']),
                             (self.pane['handle'], self.old['run']))
            self.assertEqual(operation_internal(admin, request, who, peer=peer, flow=flow),
                             {'ok': True, 'result': {'fixture': True}})
            propose.assert_called_once()
        self.assertFalse(any(write and words[:2] != ('worktree', 'set') for words, write in self.calls))

    def configure_legacy_pending_lead(self, *, saved_generation=6):
        self.configure_reopened_lead()
        self.old = self.records.change(self.role, self.project, lambda row: row.update(
            state='running', run_generation=saved_generation, pending={
                'kind': 'role_launch', 'action': 'bring-back', 'attempt': 'e' * 32,
                'previous': rt.runtime_binding(row), 'runtime': self.runtime, 'run': row['run'],
                'run_generation': saved_generation,
                'pane': {'terminal': self.pane['handle'], 'incarnation': self.pane['incarnationId'],
                         'worktree': row['worktree'], 'orca_runtime': self.runtime},
            }))

    def test_legacy_pending_lead_reconciles_same_pane_at_later_generation(self):
        # Director legacy pending bring-back stays restricted to saved + 1.
        self.old = self.records.change(self.role, self.project, lambda row: row.update(
            state='running', run_generation=6, pending={
                'kind': 'role_launch', 'action': 'bring-back', 'attempt': 'e' * 32,
                'previous': rt.runtime_binding(row), 'runtime': self.runtime, 'run': row['run'],
                'run_generation': 6,
                'pane': {'terminal': self.pane['handle'], 'incarnation': self.pane['incarnationId'],
                         'worktree': row['worktree'], 'orca_runtime': self.runtime},
            }))
        self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=8)
        self.current = dict(self.run)
        with patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.session}):
            director_held = self.assert_held('rebind_run_conflict')
        self.assertIn('7', director_held['message'])

        # Pending exact lead pane at saved + 2 succeeds and records observed generation.
        self.configure_legacy_pending_lead(saved_generation=6)
        with patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.session}):
            # Generation equal to saved (not strictly later) still holds.
            self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=6)
            self.current = dict(self.run)
            same_gen_held = self.assert_held('rebind_run_conflict')
            self.assertIn('generation=6', same_gen_held['message'])

            # Conflicting coordinator_pane_key still holds.
            self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=8,
                            coordinator_pane_key='other-tab:other-leaf')
            self.current = dict(self.run)
            pane_key_held = self.assert_held('rebind_run_conflict')
            self.assertIn('pane_key mismatch', pane_key_held['message'])
            self.run.pop('coordinator_pane_key')

            # Mid-reconcile generation drift between initial read and final readback holds.
            self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=8)
            self.current = dict(self.run)
            run_shows = 0

            def drifting_orca(*words, **kwargs):
                nonlocal run_shows
                if words[:2] == ('orchestration', 'run-show'):
                    run_shows += 1
                    if run_shows >= 3:
                        self.run['consumer_generation'] = 9
                        self.current = dict(self.run)
                return self.orca(*words, **kwargs)

            self.native._orca_fn = drifting_orca
            drift_held = self.assert_held('rebind_run_conflict')
            self.assertIn('initial=term_reopened@8', drift_held['message'])
            self.assertIn('observed=term_reopened@9', drift_held['message'])
            self.native._orca_fn = self.orca

            # Fresh consistent readback at saved + 2 succeeds and persists generation 8.
            self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=8)
            self.current = dict(self.run)
            result = self.reconcile(expected_scope_exception=False)
        self.assertEqual(result['code'], 'reconciled_rebound', result)
        row = self.records.get(self.role, self.project)
        self.assertEqual((row['terminal'], row['incarnation'], row['state'], row['run_generation']),
                         (self.pane['handle'], self.pane['incarnationId'], 'running', 8))
        self.assertIsNone(row['pending'])
        self.assertEqual(row['status_nonce'], 'e' * 32)
        self.assertFalse(any(write and words[:2] != ('worktree', 'set') for words, write in self.calls))

    def test_legacy_pending_lead_holds_when_different_pane_holds_run(self):
        self.configure_legacy_pending_lead(saved_generation=6)
        self.run.update(coordinator_handle='term_foreign', consumer_generation=8)
        self.current = None
        with patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.session}):
            held = self.assert_held('rebind_run_conflict')
        self.assertIn('term_foreign', held['message'])
        self.assertIn(self.pane['handle'], held['message'])
        self.assertEqual(held['record'], self.old)
        self.assertIsNotNone(self.records.get(self.role, self.project)['pending'])

    def test_legacy_pending_lead_holds_when_old_pane_still_connected(self):
        self.configure_legacy_pending_lead(saved_generation=6)
        self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=8)
        self.current = dict(self.run)
        old_connected = dict(self.pane, handle=self.old['terminal'], incarnationId=self.old['incarnation'],
                             connected=True)
        with patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.session}):
            # Case 1: old pane is listed and connected in complete local inventory.
            self.panes = [old_connected, self.pane]
            held_listed = self.assert_held('rebind_record_unverified')
            self.assertEqual(held_listed['record'], self.old)
            self.assertIsNotNone(self.records.get(self.role, self.project)['pending'])

            # Case 2: old pane omitted from list, but terminal show reports it connected (not stale).
            self.panes = [self.pane]

            def old_not_stale(*words, **kwargs):
                if words[:2] == ('terminal', 'show') and self.old['terminal'] in words:
                    return {'ok': True, 'result': {'terminal': old_connected},
                            '_meta': {'runtimeId': self.runtime}}
                return self.orca(*words, **kwargs)

            self.native._orca_fn = old_not_stale
            held_stale = self.assert_held('rebind_old_pane_unverified')
            self.assertIn('stale', held_stale['message'])
            self.assertEqual(held_stale['record'], self.old)
            self.assertIsNotNone(self.records.get(self.role, self.project)['pending'])

            # Case 3: old pane reappears connected during final readback before commit.
            def old_reappears(*words, **kwargs):
                if words[:2] == ('orchestration', 'run-current'):
                    self.panes = [old_connected, self.pane]
                return self.orca(*words, **kwargs)

            self.native._orca_fn = old_reappears
            held_reappear = self.assert_held('rebind_pane_changed')
            self.assertEqual(held_reappear['record'], self.old)
            self.assertIsNotNone(self.records.get(self.role, self.project)['pending'])
            self.native._orca_fn = self.orca

    def test_owner_reconciles_legacy_pending_bring_back_with_exact_fenced_pane(self):
        self.assert_legacy_pending_bring_back()

    def test_legacy_pending_lead_bring_back_requires_scope_evidence(self):
        self.configure_reopened_lead()
        self.assert_legacy_pending_bring_back()

    def assert_legacy_pending_bring_back(self):
        self.old = self.records.change(self.role, self.project, lambda row: row.update(
            state='running', pending={
                'kind': 'role_launch', 'action': 'bring-back', 'attempt': 'e' * 32,
                'previous': rt.runtime_binding(row), 'runtime': self.runtime, 'run': row['run'],
                'run_generation': 3,
                'pane': {'terminal': self.pane['handle'], 'incarnation': self.pane['incarnationId'],
                         'worktree': row['worktree'], 'orca_runtime': self.runtime},
            }))
        self.run['coordinator_handle'] = None
        with patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.session}):
            self.assert_held('rebind_run_unbound')
            self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=4)
            self.current = dict(self.run)
            result = self.reconcile(expected_scope_exception=False)
        self.assertEqual(result['code'], 'reconciled_rebound', result)
        self.assertEqual(result['record']['run_generation'], 4)
        self.assertIsNone(result['record']['pending'])
        self.assertEqual(result['record']['status_nonce'], 'e' * 32)
        self.assertFalse(any(write and words[:2] != ('worktree', 'set') for words, write in self.calls))

    def test_owner_reconciles_pre_attempt_bring_back_receipt_after_lost_run_use(self):
        self.old = self.records.change(self.role, self.project, lambda row: row.update(
            state='starting', pending={
                'kind': 'role_launch', 'action': 'bring-back', 'runtime': self.runtime,
                'run': row['run'], 'run_generation': 3, 'previous': rt.runtime_binding(row),
                'pane': {'terminal': self.pane['handle'], 'incarnation': self.pane['incarnationId'],
                         'worktree': row['worktree'], 'orca_runtime': self.runtime},
            }))
        nonce = 'b' * 32
        settings_index = self.arguments.index('--settings') + 1
        settings = rt.statusline_settings(dict(self.old, status_nonce=nonce))
        self.run.update(coordinator_handle=self.pane['handle'], consumer_generation=4)
        self.current = dict(self.run)
        sample = {'schema': 1, 'observed_at': time.time() - 0.01, 'session_id': self.session}
        with patch.object(rt, 'read_status_file', return_value=sample) as read_sample:
            for command in (settings['statusLine']['command'] + ' extra', None, 1, [], {}):
                with self.subTest(command=command):
                    wrong_callback = dict(settings['statusLine'], command=command)
                    self.arguments[settings_index] = json.dumps(dict(settings, statusLine=wrong_callback))
                    self.assert_held('rebind_launch_unverified')
            read_sample.assert_not_called()
            settings['statusLine']['refreshInterval'] = 1
            self.arguments[settings_index] = json.dumps(settings)
            result = self.reconcile()
        self.assertTrue(result['ok'], result)
        self.assertIsNone(result['record']['pending'])
        self.assertEqual(result['record']['status_nonce'], nonce)
        self.assertGreater(read_sample.call_count, 0)
        self.assertTrue(all(call.args == (rt.status_path(self.project, nonce, rt.status_task(self.old)),)
                            for call in read_sample.call_args_list))
        self.assertFalse(any(write for _, write in self.calls))

    def test_different_provider_session_refuses(self):
        self.arguments[2] = '22222222-2222-2222-2222-222222222222'
        self.assert_held('rebind_session_mismatch')

    def test_different_worktree_refuses(self):
        self.panes = [dict(self.pane, worktreePath=self.pane['worktreePath'] + '-elsewhere')]
        self.assert_held('rebind_no_candidate')

    def test_incomplete_inventory_does_not_prove_exit(self):
        self.truncated = True
        self.assert_held('rebind_inventory_unavailable')

    def test_disconnected_recorded_handle_does_not_prove_exit(self):
        self.panes.append(dict(self.pane, handle=self.old['terminal'], incarnationId=self.old['incarnation'],
                               connected=False))
        self.assert_held('rebind_old_pane_unverified')

    def test_rebind_skips_exited_processless_restored_rows(self):
        self.configure_reopened_lead()
        dead_empty = {
            'handle': 'term_dead-restored-1', 'ptyId': None, 'incarnationId': None,
            'orphaned': False, 'worktreeId': 'repo::/home/j3w1/worktrees/os/old-seat',
            'worktreePath': '', 'branch': '', 'tabId': 'tab-dead-1', 'leafId': 'leaf-dead-1',
            'title': 'Coordinator', 'connected': False, 'writable': False,
            'lastOutputAt': None, 'preview': '', 'executionHostId': 'local', 'verdict': 'exited',
        }
        dead_old = dict(dead_empty, handle=self.old['terminal'], worktreePath=self.old['worktree'],
                        tabId='tab-dead-old', leafId='leaf-dead-old')
        self.panes = [dead_empty, dead_old, self.pane]
        result = self.reconcile()
        self.assertEqual(result['code'], 'reconciled_rebound', result)
        row = self.records.get(self.role, self.project)
        self.assertEqual((row['terminal'], row['incarnation'], row['state']),
                         (self.pane['handle'], self.pane['incarnationId'], 'running'))

    def test_rebind_malformed_connected_or_active_row_still_holds_inventory_unavailable(self):
        self.configure_reopened_lead()
        dead_empty = {
            'handle': 'term_dead-restored-2', 'ptyId': None, 'incarnationId': None,
            'orphaned': False, 'worktreeId': 'repo::/old', 'worktreePath': '', 'branch': '',
            'tabId': 'tab-dead-2', 'leafId': 'leaf-dead-2', 'connected': False,
            'writable': False, 'executionHostId': 'local', 'verdict': 'exited',
        }
        cases = (
            ('connected_empty_worktree', dict(self.pane, handle='term_bad-wt', worktreePath='')),
            ('connected_null_incarnation', dict(self.pane, handle='term_bad-inc', incarnationId=None)),
            ('connected_empty_host', dict(self.pane, handle='term_bad-host', executionHostId='')),
            ('disconnected_with_pty_empty_worktree', dict(self.pane, handle='term_disc-pty',
                                                          connected=False, worktreePath='')),
            ('processless_live_verdict', dict(dead_empty, handle='term_bad-verdict', verdict='live')),
            ('processless_bad_handle', dict(dead_empty, handle='not-a-term-handle')),
            ('processless_duplicate_handle', dict(dead_empty, handle=self.pane['handle'])),
        )
        for name, bad_row in cases:
            with self.subTest(case=name):
                self.panes = [dead_empty, self.pane, bad_row]
                self.assert_held('rebind_inventory_unavailable')

    def test_connected_parked_or_retired_record_holds(self):
        self.panes = [dict(self.pane, handle=self.old['terminal'], incarnationId=self.old['incarnation'])]
        for state in ('parked', 'retired'):
            with self.subTest(state=state):
                self.old = self.records.change(self.role, self.project, lambda row: row.update(state=state))
                self.assert_held('rebind_record_unverified')

    def test_uncertain_retirement_holds_rebind(self):
        self.records.change(self.role, self.project, lambda row: row.update(state='running'))
        old_pane = dict(self.pane, handle=self.old['terminal'], incarnationId=self.old['incarnation'])
        with patch.object(self.native, 'orca', side_effect=[
            {'ok': True, 'result': {'terminal': old_pane}},
            {'ok': False, 'code': 'runtime_timeout', 'outage': True},
        ]):
            retired = rt.lifecycle('retire', self.role, self.project, store=self.store, native=self.native)
        self.assertEqual(retired['code'], 'terminal_close_unverified')
        self.old = retired['record']
        self.assertIn('retire_close', self.old)
        for panes in ([old_pane], [self.pane]):
            with self.subTest(handle=panes[0]['handle']):
                self.panes = panes
                self.assert_held('rebind_retirement_unverified')
        self.assertEqual(self.calls, [])

    def test_old_provider_still_running_holds(self):
        self.old_process_stat.side_effect = None
        self.old_process_stat.return_value = self.old['provider_process']
        self.assert_held('rebind_old_process_unverified')

    def test_rebind_without_old_provider_identity_does_not_certify_exit(self):
        self.old = self.records.change(self.role, self.project, lambda row: row.pop('provider_process'))
        result = self.reconcile()
        self.assertEqual(result['code'], 'reconciled_rebound')
        row = result['record']
        self.assertEqual(row['runtime_history'][-1]['previous'], rt.runtime_binding(self.old))
        self.assertFalse(rt.slot_exited(row, self.old['terminal'], self.old['incarnation']))
        self.assertFalse(rt.run_terminal_exited(row, self.old['run'], self.old['terminal']))

    def test_unfenced_claude_cannot_bind_run(self):
        self.arguments = self.arguments[:self.arguments.index('--strict-mcp-config')]
        self.assert_held('rebind_launch_unverified')

    def test_different_claude_mcp_configuration_cannot_bind_run(self):
        self.arguments[self.arguments.index('--mcp-config') + 1] = '{"mcpServers":{"foreign":{}}}'
        self.assert_held('rebind_launch_unverified')

    def test_director_claude_rebind_accepts_only_the_strict_empty_configuration(self):
        mcp_idx = self.arguments.index('--mcp-config') + 1
        dis_idx = self.arguments.index('--disallowed-tools') + 1
        base_disallowed = self.arguments[dis_idx]
        exact = rt.EMPTY_CLAUDE_MCP_CONFIG
        self.assertEqual(self.arguments[mcp_idx], exact)
        self.assertEqual(base_disallowed, 'mcp__om-browser')
        bad_configs = [
            '{}', '{"mcpServers":null}', '{"mcpServers":[]}', '{"mcpServers":{},"extra":true}',
            '{"mcpServers":{"foreign":{}}}', '{"mcpServers":{"om-browser":{}}}',
            '{"mcpServers":{"om-browser":{"env":{"OM_BROWSER_SCOPE":"full"}}}}',
        ]
        for candidate in bad_configs:
            with self.subTest(cfg=candidate):
                self.arguments[mcp_idx] = candidate
                self.arguments[dis_idx] = base_disallowed
                self.assert_held('rebind_launch_unverified')

        self.arguments[mcp_idx] = exact
        for weakened in ('mcp__other', 'mcp__om-browser__browser_click', 'mcp__om-browser,mcp__extra'):
            with self.subTest(weakened=weakened):
                self.arguments[dis_idx] = weakened
                self.assert_held('rebind_launch_unverified')
        self.arguments[dis_idx] = base_disallowed
        self.assertEqual(self.reconcile()['code'], 'reconciled_rebound')

    def test_adopted_rebind_accepts_claude_autocompact_and_preserves_fences(self):
        # Director with --autocompact 330k and --autocompact=330k rebinds cleanly.
        for extra in (['--autocompact', '330k'], ['--autocompact=330k']):
            with self.subTest(director_extra=extra):
                self.setUp()
                self.arguments = ['/path/claude', '--resume', self.session,
                                  '--model', self.route['model'], '--effort', self.route['effort'],
                                  *extra, '--settings', '{}', *rt.role_mcp_flags('director', 'claude')]
                self.assertEqual(self.reconcile()['code'], 'reconciled_rebound')

        # os and pod leads with --autocompact 330k and pre-release (no flag) both rebind cleanly.
        for project in ('os', 'pod'):
            for extra in (['--autocompact', '330k'], []):
                with self.subTest(lead_project=project, extra=extra):
                    self.setUp()
                    self.role, self.project = 'lead', project
                    place = rt.placement(self.role, self.project)
                    self.route = rt.default_route(self.role, self.project)
                    self.old = self.records.change(self.role, self.project, lambda row: None, create={
                        **place, 'state': 'parked', 'host': 'local', 'boot_id': 'boot-test', 'terminal': 'term_old',
                        'incarnation': 'inc-old', 'orca_runtime': 'runtime-new', 'run': 'run_retained',
                        'requested_route': self.route, 'effective_route': self.route, 'provider_session': self.session,
                        'provider_process': {'pid': 1234, 'start_ticks': '200'},
                        'status_nonce': '1' * 32, 'session_reuse': {'mode': 'started'},
                        'runtime_history': [],
                    })
                    self.pane = dict(self.pane, worktreePath=place['worktree'])
                    self.panes = [self.pane]
                    self.arguments = ['/path/claude', '--resume', self.session,
                                      '--model', self.route['model'], '--effort', self.route['effort'],
                                      *extra, '--settings', '{}', *rt.role_mcp_flags('lead', 'claude')]
                    self.assertEqual(self.reconcile(expected_scope_exception=True)['code'], 'reconciled_rebound')

        # Malformed or duplicate --autocompact holds without writes; MCP fence still enforced with --autocompact.
        self.setUp()
        base = ['/path/claude', '--resume', self.session,
                '--model', self.route['model'], '--effort', self.route['effort'],
                '--settings', '{}', *rt.role_mcp_flags('director', 'claude')]
        for bad_args, expected_code in (
            ([*base, '--autocompact'], 'rebind_session_unavailable'),
            (['/path/claude', '--resume', self.session, '--autocompact', '--model', self.route['model'],
              '--effort', self.route['effort'], '--settings', '{}', *rt.role_mcp_flags('director', 'claude')],
             'rebind_session_unavailable'),
            ([*base[:5], '--autocompact', '330k', '--autocompact', '330k', *base[5:]], 'rebind_session_unavailable'),
            (['/path/claude', '--resume', self.session, '--model', self.route['model'],
              '--effort', self.route['effort'], '--autocompact', '330k', '--settings', '{}'],
             'rebind_launch_unverified'),
        ):
            with self.subTest(bad_args=bad_args):
                self.arguments = bad_args
                self.assert_held(expected_code)

        # Codex never accepts --autocompact in _rebind_invocation.
        self.configure_codex_restore()
        self.arguments = [*self.arguments[:-2], '--autocompact', '330k', *self.arguments[-2:]]
        self.assert_held('rebind_session_unavailable')

    def test_lead_rebind_rejects_added_mcp_servers(self):
        self.role, self.project = 'lead', 'sample-repo'
        place = rt.placement(self.role, self.project)
        self.route = rt.default_route(self.role, self.project)
        self.old = self.records.change(self.role, self.project, lambda row: None, create={
            **place, 'state': 'parked', 'host': 'local', 'boot_id': 'boot-test', 'terminal': 'term_old',
            'incarnation': 'inc-old', 'orca_runtime': 'runtime-old', 'run': 'run_retained',
            'requested_route': self.route, 'effective_route': self.route, 'provider_session': self.session,
            'provider_process': {'pid': 1234, 'start_ticks': '200'},
            'status_nonce': '1' * 32, 'session_reuse': {'mode': 'started'},
            'runtime_history': [],
        })
        self.pane = dict(self.pane, worktreePath=place['worktree'])
        self.panes = [self.pane]
        for cfg in ('{"mcpServers":{"foreign":{}}}', '{"mcpServers":{"om-browser":{}}}'):
            with self.subTest(claude_cfg=cfg):
                self.arguments = ['/path/claude', '--resume', self.session,
                                  '--model', self.route['model'], '--effort', self.route['effort'],
                                  '--settings', '{}', '--strict-mcp-config',
                                  '--mcp-config', cfg,
                                  '--disallowed-tools', 'mcp__om-browser']
                self.assert_held('rebind_launch_unverified')

        self.configure_codex_restore()
        self.arguments = ['/path/codex', '--no-daemon', '-c', 'model_reasoning_effort="medium"',
                          *rt.role_mcp_flags('lead', 'codex'),
                          '--config', 'mcp_servers.om-browser.env.OM_BROWSER_LAZY_TOOLS="0"',
                          'resume', self.session]
        self.assert_held('rebind_launch_unverified')

    def test_missing_model_proof_refuses(self):
        del self.arguments[3:5]
        self.assert_held('rebind_route_unavailable')

    def test_different_model_refuses(self):
        self.arguments[4] = 'claude-sonnet-5-5'
        self.assert_held('rebind_route_mismatch')

    def test_exact_status_callback_can_prove_missing_claude_model(self):
        del self.arguments[3:5]
        self.arguments[self.arguments.index('--settings') + 1] = json.dumps(rt.statusline_settings(self.old))
        sample = {'schema': 1, 'observed_at': 99.5, 'session_id': self.session, 'model': self.route['model']}
        with (patch.object(rt, 'read_status_file', return_value=sample),
              patch.object(rt.time, 'time', return_value=100),
              patch.object(rt.time, 'clock_gettime', return_value=10),
              patch.object(rt.os, 'sysconf', return_value=100)):
            self.assertEqual(self.reconcile()['code'], 'reconciled_rebound')

    def test_status_from_before_process_start_cannot_prove_missing_model(self):
        del self.arguments[3:5]
        self.arguments[self.arguments.index('--settings') + 1] = json.dumps(rt.statusline_settings(self.old))
        sample = {'schema': 1, 'observed_at': 89.5, 'session_id': self.session, 'model': self.route['model']}
        with (patch.object(rt, 'read_status_file', return_value=sample),
              patch.object(rt.time, 'time', return_value=100),
              patch.object(rt.time, 'clock_gettime', return_value=10),
              patch.object(rt.os, 'sysconf', return_value=100)):
            self.assert_held('rebind_route_unavailable')

    def configure_codex_restore(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        self.old = self.records.change(self.role, self.project, lambda row: row.update(
            requested_route=route, effective_route=route))
        self.pane['agentIdentity'] = 'codex'
        flags = rt.role_mcp_flags(self.role, 'codex')
        flags[0] = '-c'
        self.arguments = ['/path/codex', '--no-daemon', '-c', 'model_reasoning_effort="medium"',
                          *flags, 'resume', self.session]
        self.screen = {'handle': self.pane['handle'], 'tail': ['›', 'gpt-6.2-sol medium · ' + self.session]}

    def test_codex_resume_and_matching_footer_rebind(self):
        self.configure_codex_restore()
        self.assertEqual(self.reconcile()['code'], 'reconciled_rebound')

    def test_codex_unfenced_resume_cannot_bind_run(self):
        self.configure_codex_restore()
        self.arguments = ['/path/codex', 'resume', self.session]
        self.assert_held('rebind_launch_unverified')

    def test_codex_footer_must_match_the_retained_session_and_route(self):
        self.configure_codex_restore()
        for footer, code in (('gpt-6.2-sol high · ' + self.session, 'route_mismatch'),
                             ('gpt-6.2-sol medium · 22222222-2222-2222-2222-222222222222', 'session_mismatch')):
            with self.subTest(code=code):
                self.screen['tail'] = ['›', footer]
                self.assert_held('rebind_' + code)

    def test_codex_rejects_resuming_or_forking_with_ambiguous_arguments(self):
        self.configure_codex_restore()
        fenced = self.arguments[:-2]
        for suffix in (['--config', 'resume', self.session], ['fork', self.session],
                       ['resume', self.session, '--fork'], ['resume', self.session, 'resume', self.session]):
            with self.subTest(suffix=suffix):
                self.arguments = [*fenced, *suffix]
                self.assert_held('rebind_session_unavailable')

    def test_codex_mcp_override_cannot_bind_run(self):
        self.configure_codex_restore()
        self.arguments += ['-c', 'mcp_servers.om-browser.enabled=true']
        self.assert_held('rebind_launch_unverified')

    def test_director_codex_rebind_accepts_only_the_disabled_browser(self):
        self.configure_codex_restore()
        flags = rt.role_mcp_flags('director', 'codex')
        self.assertEqual(flags, ['--config', 'mcp_servers.om-browser.enabled=false'])

        base = ['/path/codex', '--no-daemon', '-c', 'model_reasoning_effort="medium"']
        bad_flag_sets = [
            [], ['--config', 'mcp_servers.om-browser.enabled=true'],
            ['--config', 'mcp_servers.om-browser.enabled="false"'],
            ['--config', 'mcp_servers.om-browser.enabled=0'],
            [*flags, *flags],
            [*flags, '--config', 'mcp_servers.om-browser.enabled=true'],
            [*flags, '--config', 'mcp_servers.om-browser.env.OM_BROWSER_LAZY_TOOLS="0"'],
            [*flags, '--config', 'mcp_servers.om-browser.env.OM_BROWSER_SCOPE="full"'],
            [*flags, '--config', 'mcp_servers.om-browser.enabled_tools=["browser_click"]'],
            [*flags, '--config', 'mcp_servers.foreign.enabled=true'],
        ]
        for candidate in bad_flag_sets:
            with self.subTest(flags=candidate):
                self.arguments = [*base, *candidate, 'resume', self.session]
                self.assert_held('rebind_launch_unverified')

        self.arguments = [*base, *flags, 'resume', self.session]
        self.assertEqual(self.reconcile()['code'], 'reconciled_rebound')

    def test_foreign_run_binding_refuses(self):
        self.current = dict(self.run, id='run_other', coordinator_handle=self.pane['handle'])
        self.assert_held('rebind_run_conflict')

    def test_stale_current_run_does_not_authorize_run_use(self):
        self.current = dict(self.run)
        self.assert_held('rebind_run_conflict')

    def test_existing_exact_run_binding_needs_no_native_write(self):
        self.run['coordinator_handle'] = self.pane['handle']
        self.current = dict(self.run)
        self.assertEqual(self.reconcile()['code'], 'reconciled_rebound')
        self.assertFalse(any(write for _, write in self.calls))

    def test_a_run_that_claims_the_pane_after_its_first_check_is_never_detached(self):
        """#1178 a9.1 on the legacy bind: the Run and the pane are read again right at the write."""
        other = dict(self.run, id='run_other', coordinator_handle=self.pane['handle'])

        def claimed(*words, **kwargs):
            # The pane inventory is the last thing this path reads before its write.
            if words[:2] == ('terminal', 'list') and any(call[:2] == ('orchestration', 'run-current') for call, _ in self.calls):
                self.current = other
            return self.orca(*words, **kwargs)

        for checked in (False, True):
            with self.subTest(checked=checked):
                self.current = None
                self.calls.clear()
                self.native._orca_fn = claimed
                if not checked:
                    self.assert_held('rebind_run_conflict')
                    continue
                with (patch.object(rt.st, 'boot_id', return_value='boot-test'),
                      patch.object(rt, '_reopened_provider', return_value=(self.process, self.arguments))):
                    result = rt.lifecycle('reconcile', self.role, self.project, store=self.store, native=self.native,
                                          rebind=True, effect_check=lambda: None)
                self.assertEqual((result['code'], [words for words, write in self.calls if write]), ('rebind_run_conflict', []))

    def test_run_use_echo_does_not_prove_binding(self):
        self.bind_updates = False
        self.assert_held('rebind_run_unverified', writes=1)

    def test_mixed_runtime_never_binds(self):
        def changing_runtime(*words, **kwargs):
            result = self.orca(*words, **kwargs)
            if words[:2] == ('worktree', 'show'):
                result['_meta']['runtimeId'] = 'another-runtime'
            return result

        self.native._orca_fn = changing_runtime
        self.assert_held('rebind_runtime_changed')

    def test_old_pane_reappearing_during_discovery_prevents_run_use(self):
        def changing_inventory(*words, **kwargs):
            if words[:2] == ('orchestration', 'run-current'):
                self.panes.append(dict(self.pane, handle=self.old['terminal'], incarnationId=self.old['incarnation']))
            return self.orca(*words, **kwargs)

        self.native._orca_fn = changing_inventory
        self.assert_held('rebind_pane_changed')

    def test_role_record_change_during_run_readback_prevents_adoption(self):
        def changing_record(*words, **kwargs):
            reply = self.orca(*words, **kwargs)
            if words[:2] == ('orchestration', 'run-use'):
                self.old = self.records.change(self.role, self.project, lambda row: row.update(state='retired'))
            return reply

        self.native._orca_fn = changing_record
        self.assert_held('rebind_record_changed', writes=1)

    def test_only_explicit_cli_apply_enters_rebind(self):
        with (patch.object(rt.st, 'Store', return_value=self.store),
              patch.object(rt.st, 'boot_id', return_value='boot-test'),
              patch.object(rt, 'Native', return_value=self.native),
              patch.object(rt, '_reopened_provider', return_value=(self.process, self.arguments)),
              patch('sys.stdout', new_callable=io.StringIO) as output):
            args = ['director', 'reconcile', '--json']
            self.assertEqual(rt.main(args), 0)
            self.assertTrue(json.loads(output.getvalue())['plan'])
            self.assertEqual(self.calls, [])
            output.seek(0)
            output.truncate()
            self.assertEqual(rt.main([*args, 'apply']), 0)
            self.assertEqual(json.loads(output.getvalue())['code'], 'reconciled_rebound')


class ReopenedProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = pathlib.Path(tmp.name) / 'proc'
        self.proc.mkdir()
        self.cwd = pathlib.Path(tmp.name) / 'worktree'
        self.cwd.mkdir()
        self.claude = pathlib.Path(tmp.name) / 'claude'
        self.claude.touch()
        self.role = 'lead'
        self.pane = {'handle': 'term_reopened', 'tabId': 'tab-real', 'leafId': 'leaf-real',
                     'worktreePath': str(self.cwd), 'agentIdentity': 'claude'}
        self.args = [str(self.claude), '--resume', '11111111-1111-1111-1111-111111111111',
                     '--model', 'claude-opus-5-5', '--effort', 'medium']
        self.process(100, 1, tty=0)
        self.process(200, 100)

    def process(self, pid, parent, *, tty=42):
        path = self.proc / str(pid)
        path.mkdir()
        (path / 'stat').write_text(f'{pid} (name) S {parent} {pid} {pid} {tty} {pid}' + ' 0' * 13 + ' 550')
        (path / 'cgroup').write_text('0::/om.slice/om-workloads.slice/orca-serve.service\n')
        (path / 'cwd').symlink_to(self.cwd, target_is_directory=True)
        (path / 'exe').symlink_to(self.claude)
        (path / 'cmdline').write_bytes(b'\0'.join(os.fsencode(arg) for arg in self.args) + b'\0')
        (path / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_reopened\0ORCA_PANE_KEY=tab-real:leaf-real\0'
                                      b'OM_BROWSER_SCOPE=none\0')
        return path

    def prove(self, *, allow_missing_scope=False):
        with (patch.object(rt, 'agent_executable', return_value=str(self.claude)),
              patch.object(rt, 'orca_service_group_before', return_value=(100, '/om.slice/om-workloads.slice/orca-serve.service')),
              patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid()))):
            return rt._reopened_provider(self.pane, role=self.role, allow_missing_scope=allow_missing_scope,
                                         proc=self.proc)

    def test_kernel_process_joins_exact_native_pane(self):
        self.assertEqual(self.prove(), ({'pid': 200, 'start_ticks': '550'}, self.args))

    def test_reopened_scope_none_lead_may_omit_scope(self):
        environ = self.proc / '200' / 'environ'
        pane_keys = environ.read_bytes().removesuffix(b'OM_BROWSER_SCOPE=none\0')
        environ.write_bytes(pane_keys)
        self.assertEqual(self.prove(allow_missing_scope=True), ({'pid': 200, 'start_ticks': '550'}, self.args))
        for suffix in (b'OM_BROWSER_SCOPE=\0', b'OM_BROWSER_SCOPE=full\0', b'OM_OWNER_SESSION=1\0',
                       b'OM_BROWSER_SCOPE=none\0OM_BROWSER_SCOPE=none\0',
                       b'OM_OWNER_SESSION=0\0OM_OWNER_SESSION=0\0'):
            with self.subTest(suffix=suffix):
                environ.write_bytes(pane_keys + suffix)
                with self.assertRaises(rt.RoleProblem) as error:
                    self.prove(allow_missing_scope=True)
                self.assertEqual(error.exception.code, 'rebind_launch_unverified')
    def test_scope_bearing_roles_cannot_omit_scope(self):
        environ = self.proc / '200' / 'environ'
        pane_keys = environ.read_bytes().removesuffix(b'OM_BROWSER_SCOPE=none\0')
        environ.write_bytes(pane_keys)
        for role in ('director', 'hermes'):
            with self.subTest(role=role):
                self.role = role
                with self.assertRaises(rt.RoleProblem) as error:
                    self.prove(allow_missing_scope=True)
                self.assertEqual(error.exception.code, 'rebind_launch_unverified')
        self.role = 'lead'
        policy = dict(rt.ROLE_BROWSER_POLICY['lead'], servers={'other': ('full', ('example',))})
        with patch.dict(rt.ROLE_BROWSER_POLICY, {'lead': policy}):
            with self.assertRaises(rt.RoleProblem) as error:
                self.prove(allow_missing_scope=True)
            self.assertEqual(error.exception.code, 'rebind_launch_unverified')

    def test_browser_scope_and_owner_session_must_prove_standing_launch(self):
        environ = self.proc / '200' / 'environ'
        pane_keys = environ.read_bytes().removesuffix(b'OM_BROWSER_SCOPE=none\0')
        for suffix in (b'', b'OM_BROWSER_SCOPE=full\0', b'OM_BROWSER_SCOPE=none\0OM_BROWSER_SCOPE=none\0',
                       b'OM_BROWSER_SCOPE=none\0OM_OWNER_SESSION=1\0',
                       b'OM_BROWSER_SCOPE=none\0OM_OWNER_SESSION=0\0OM_OWNER_SESSION=0\0'):
            with self.subTest(suffix=suffix):
                environ.write_bytes(pane_keys + suffix)
                with self.assertRaises(rt.RoleProblem) as error:
                    self.prove()
                self.assertEqual(error.exception.code, 'rebind_launch_unverified')

    def test_coordinator_launch_refusals_hold(self):
        (self.proc / '200' / 'cmdline').write_bytes(b'a' * 16385)
        with self.assertRaises(rt.RoleProblem) as error:
            self.prove()
        self.assertEqual(error.exception.code, 'rebind_process_unverified')

        self.pane['agentIdentity'] = 'codex'  # The fixture executable cannot resolve as Codex.
        with self.assertRaises(rt.RoleProblem) as error:
            self.prove()
        self.assertEqual(error.exception.code, 'rebind_process_unverified')

    def test_process_exiting_during_proc_scan_does_not_hide_live_provider(self):
        exiting = self.process(300, 100)
        real_readlink = os.readlink

        def process_readlink(path):
            if path == exiting / 'cwd':
                stat_path = exiting / 'stat'
                stat_path.write_text(stat_path.read_text().replace(') S ', ') Z '))
                raise ProcessLookupError()
            return real_readlink(path)

        with patch.object(rt.os, 'readlink', side_effect=process_readlink):
            self.assertEqual(self.prove(), ({'pid': 200, 'start_ticks': '550'}, self.args))

    def test_two_provider_processes_on_same_pane_refuse(self):
        self.process(300, 100)
        with self.assertRaises(rt.RoleProblem) as error:
            self.prove()
        self.assertEqual(error.exception.code, 'rebind_process_unverified')

    def test_copied_pane_keys_outside_orca_ancestry_refuse(self):
        cg_path = self.proc / '200' / 'cgroup'
        for bad in ('0::/user.slice/session-1.scope\n',
                    '0::/om.slice/om-workloads.slice/orca-serve.service/child\n',
                    None):
            with self.subTest(bad=bad):
                if bad is None:
                    cg_path.unlink(missing_ok=True)
                else:
                    cg_path.write_text(bad)
                with self.assertRaises(rt.RoleProblem) as error:
                    self.prove()
                self.assertEqual(error.exception.code, 'rebind_process_unverified')


class TelegramResultsEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = st.Store(pathlib.Path(self.tmp.name) / 'admin')
        self.store.root.mkdir(parents=True, exist_ok=True)
        self.admin = types.SimpleNamespace(store=self.store, registered=['os', 'pod'])

    def tearDown(self):
        self.tmp.cleanup()

    def test_r4_end_to_end_work_result_to_pending_results_to_receipt_via_real_role_sender(self):
        """N1/R4: exercise real om_admin_callers._role_sender for BOTH Director ('director') and Lead ('lead')."""
        import om_admin_callers as callers

        peer = types.SimpleNamespace(check=lambda: None)
        who = {'kind': 'orca-question'}
        records = rt.RoleRecords(self.store)
        dir_row = dict(
            rt.placement('director'), schema=rt.SCHEMA, state='running',
            terminal='term_dir-real', run='run_dir-real', incarnation='inc-dir', host='local',
            requested_route=dict(rt.ROUTES['director']), effective_route=dict(rt.ROUTES['director']),
        )
        lead_row = dict(
            rt.placement('lead', 'pod'), schema=rt.SCHEMA, state='running',
            terminal='term_lead-pod', run='run_lead-pod', incarnation='inc-lead', host='local',
            requested_route=dict(rt.ROUTES['lead']), effective_route=dict(rt.ROUTES['lead']),
        )
        records.change('director', None, lambda r: None, create=dir_row)
        records.change('lead', 'pod', lambda r: None, create=lead_row)

        terminals = {
            'term_dir-real': {'handle': 'term_dir-real', 'incarnationId': 'inc-dir', 'executionHostId': 'local',
                              'agentIdentity': 'claude', 'worktreePath': dir_row['worktree'],
                              'tabId': 'tab-d', 'leafId': 'leaf-d', 'connected': True, 'orphaned': False},
            'term_lead-pod': {'handle': 'term_lead-pod', 'incarnationId': 'inc-lead', 'executionHostId': 'local',
                              'agentIdentity': 'claude', 'worktreePath': lead_row['worktree'],
                              'tabId': 'tab-l', 'leafId': 'leaf-l', 'connected': True, 'orphaned': False},
            'term_stranger': {'handle': 'term_stranger', 'incarnationId': 'inc-s', 'executionHostId': 'local',
                              'agentIdentity': 'claude', 'worktreePath': '/tmp/other',
                              'tabId': 'tab-s', 'leafId': 'leaf-s', 'connected': True, 'orphaned': False},
        }
        runs = {'run_dir-real': 'term_dir-real', 'run_lead-pod': 'term_lead-pod'}

        class RealSenderNative:
            def orca(self, *args, **kw):
                if args[:2] == ('terminal', 'show'):
                    t = terminals.get(args[-1])
                    return {'ok': t is not None, 'result': {'terminal': t}}
                if args[:2] == ('orchestration', 'run-show'):
                    return {'ok': True, 'result': {'run': {'id': args[-1], 'coordinator_handle': runs.get(args[-1])}}}
                raise AssertionError(args)

        self.admin._caller_flow = callers.CallerFlow(self.admin, roles=records, native=RealSenderNative())

        # Missing peer or wrong channel refused before role verification
        with self.assertRaises(Refused):
            tr.work_internal(self.admin, {'v': 1, 'op': 'work.result', 'sender': {'handle': 'term_dir-real', 'pane': 'tab-d:leaf-d'},
                                          'id': 'tg-1', 'text': 'hi'}, who, peer=None)
        with self.assertRaises(Refused):
            tr.work_internal(self.admin, {'v': 1, 'op': 'work.result', 'sender': {'handle': 'term_dir-real', 'pane': 'tab-d:leaf-d'},
                                          'id': 'tg-1', 'text': 'hi'}, {'kind': 'relay'}, peer=peer)

        # Exercise REAL _role_sender (with fake Native only): non-role stranger refused; Director & Lead accepted
        with patch('om_admin_callers.CallerFlow', return_value=self.admin._caller_flow):
            with self.assertRaises(Refused):
                tr.work_internal(self.admin, {'v': 1, 'op': 'work.result', 'sender': {'handle': 'term_stranger', 'pane': 'tab-s:leaf-s'},
                                              'id': 'tg-1', 'text': 'hi'}, who, peer=peer)

            # 1. Verified Director records result through REAL _role_sender -> relay pickup -> receipt
            rec_dir = tr.work_internal(
                self.admin,
                {'v': 1, 'op': 'work.result', 'sender': {'handle': 'term_dir-real', 'pane': 'tab-d:leaf-d'},
                 'id': 'tg-9001', 'text': 'Build <code><passed></code> & verified.', 'html': True,
                 'reply_to': 42, 'ack_message': 43},
                who, peer=peer,
            )
            self.assertTrue(rec_dir['ok'])
            self.assertTrue(rec_dir['recorded'])

            # 2. Verified repository Lead ('lead' role) ALSO records result through REAL _role_sender!
            rec_lead = tr.work_internal(
                self.admin,
                {'v': 1, 'op': 'work.result', 'sender': {'handle': 'term_lead-pod', 'pane': 'tab-l:leaf-l'},
                 'id': 'tg-9002', 'text': 'Pod PR merged cleanly.', 'reply_to': 44, 'dedupe_key': 'lead:pod:9002'},
                who, peer=peer,
            )
            self.assertTrue(rec_lead['ok'])
            self.assertTrue(rec_lead['recorded'])
            self.assertEqual(rec_lead['dedupe_key'], 'lead:pod:9002')

            # Invalid dedupe_key refused
            with self.assertRaises(Refused):
                tr.work_internal(
                    self.admin,
                    {'v': 1, 'op': 'work.result', 'sender': {'handle': 'term_lead-pod', 'pane': 'tab-l:leaf-l'},
                     'id': 'tg-9003', 'text': 'bad key', 'dedupe_key': 'bad key with spaces'},
                    who, peer=peer,
                )

        pending = tr.relay_work(self.admin, {'v': 1, 'op': 'relay.work', 'action': 'pending-results'}, {'kind': 'relay'})
        self.assertEqual([item['id'] for item in pending['results']], ['tg-9001', 'tg-9002'])
        self.assertEqual(pending['results'][0]['text_html'], 'Build <code>&lt;passed&gt;</code> &amp; verified.')
        self.assertEqual(render(pending['results'][0]['text_html'], 'HTML')[0], 'Build <passed> & verified.')
        self.assertEqual(pending['results'][0]['reply_to'], 42)
        self.assertEqual(pending['results'][0]['ack_message'], 43)
        self.assertEqual(pending['results'][1]['text_html'], 'Pod PR merged cleanly.')

        # lookup and reply-proof return real stored facts
        looked = tr.relay_work(self.admin, {'v': 1, 'op': 'relay.work', 'action': 'lookup', 'id': 'tg-9002'}, {'kind': 'relay'})
        self.assertTrue(looked['found'])
        proof = tr.relay_work(self.admin, {'v': 1, 'op': 'relay.work', 'action': 'reply-proof', 'updates': [[100, 42], [101, 44], [102, 999]]}, {'kind': 'relay'})
        self.assertEqual(proof['updates'], [[100, 42], [101, 44]])

        for rid, mid in (('tg-9001', 43), ('tg-9002', 45)):
            ack = tr.relay_work(
                self.admin,
                {'v': 1, 'op': 'relay.work', 'action': 'result-receipt', 'id': rid, 'state': 'sent', 'message_id': mid},
                {'kind': 'relay'},
            )
            self.assertTrue(ack['ok'])
            self.assertTrue(ack['recorded'])

        after = tr.relay_work(self.admin, {'v': 1, 'op': 'relay.work', 'action': 'pending-results'}, {'kind': 'relay'})
        self.assertEqual(after['results'], [])

    def test_r5_handover_when_target_role_not_running_fails_truthfully_and_cleans_media(self):
        # No running role records -> must return state='failed' & 'Not delivered' (never 'Handover recorded')
        out = tr._direct_handover(self.admin, summary='Check nginx', words='Check nginx')
        self.assertFalse(out['delivered'])
        self.assertEqual(out['state'], 'failed')
        self.assertEqual(out['reason'], 'role_not_running')
        self.assertIn('Not delivered', out['reply_html'])
        self.assertNotIn('Handover recorded', out['reply_html'])

        # Media inbox file is cleaned up when handover cannot be delivered
        import fcntl
        inbox = pathlib.Path(self.tmp.name) / 'inbox'
        inbox.mkdir(mode=0o750)
        self.admin.media_inbox = inbox
        data = b'hello media'
        digest = __import__('hashlib').sha256(data).hexdigest()
        mfd = os.memfd_create('media', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            os.write(mfd, data)
            os.lseek(mfd, 0, os.SEEK_SET)
            fcntl.fcntl(mfd, fcntl.F_ADD_SEALS,
                        fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE)
            res = tr.relay_work(
                self.admin,
                {'v': 1, 'op': 'relay.work', 'action': 'handover', 'update_id': 77,
                 'media': {'kind': 'document', 'filename': 'note.txt', 'mime_type': 'text/plain', 'size': len(data), 'sha256': digest}},
                {'kind': 'relay'}, fds=(mfd,),
            )
        finally:
            os.close(mfd)
        self.assertEqual(res['state'], 'failed')
        self.assertNotIn('media_path', res)
        self.assertEqual(list(inbox.iterdir()), [])

    def test_coordinator_and_orchestrator_handover_routing_and_director_fallback(self):
        import om_admin_fam_pod as fam_pod
        import om_core as c
        from om_pod_reads import Row

        self.admin.registered = ('os', 'demo')
        for words in (
            'To the coordinator of os#123:\nCheck the logs',
            'To the operator of os#123:\nCheck the logs',
            'To the orchestrator of os#123:\nCheck the logs',
            f'To the orchestrator of {c.OWNER}/os#123: Check the logs',
        ):
            with self.subTest(words=words):
                self.assertEqual(tr.prefix_addressee(words, self.admin.registered), ('coordinator', 'os#123'))
        for rejected in (
            'To the orchestration of os#123:\nCheck the logs',
            'To the ce-operator of os#123:\nCheck the logs',
            'To the orchestrator of other/os#123:\nCheck the logs',
            'To the orchestrator of unknown#123:\nCheck the logs',
        ):
            with self.subTest(rejected=rejected):
                self.assertIsNone(tr.prefix_addressee(rejected, self.admin.registered))

        row123 = Row(
            objective='issue-123', repository=f'{c.OWNER}/os', worktree='/home/j3w1/worktrees/os/issue-123',
            branch='om/issue-123', run='run_coord123', target='main', opened='2027-01-01T00:00:00Z',
        )
        sent = []

        class FakeNative:
            def __init__(self, project):
                self.project = project

            def pod_objectives(self):
                return [row123]

            def orca(self, *args, **kwargs):
                if args[:3] == ('orchestration', 'run-show', '--id'):
                    return {'ok': True, 'result': {'run': {'id': args[3], 'coordinator_handle': 'term_c123'}}}
                if args[:3] == ('terminal', 'show', '--terminal'):
                    return {'ok': True, 'result': {'terminal': {'handle': args[3], 'connected': True}}}
                return {'ok': False, 'code': 'unexpected'}

        def fake_send(_native, to_run, subject, body, **_kw):
            sent.append((to_run, subject, body))
            return {'state': 'verified', 'message': 'msg_123'}

        with patch.object(fam_pod, 'Native', FakeNative), patch.object(fam_pod, 'send_to_run', fake_send):
            for role_word in ('coordinator', 'operator', 'orchestrator'):
                words = f'To the {role_word} of os#123:\nPlease check the logs'
                out = tr._direct_handover(self.admin, summary='Check logs', words=words)
                self.assertTrue(out['delivered'])
                self.assertEqual(out['run'], 'run_coord123')
                self.assertEqual(out['target'], 'the os#123 coordinator')
                self.assertEqual(sent[-1][0], 'run_coord123')
                self.assertEqual(sent[-1][2], words)

        class EmptyNative(FakeNative):
            def pod_objectives(self):
                return []

        sent.clear()
        with patch.object(fam_pod, 'Native', EmptyNative), \
                patch.object(fam_pod, 'send_to_run', fake_send), \
                patch.object(tr, '_target_role_run', return_value=('run_dir', 'os')):
            words = 'To the orchestrator of os#123:\nPlease check the logs\nSecond exact line'
            out = tr._direct_handover(self.admin, summary='Check logs', words=words)
            self.assertTrue(out['delivered'])
            self.assertEqual(out['run'], 'run_dir')
            self.assertEqual(out['target'], 'the Director')
            self.assertEqual(sent[-1][0], 'run_dir')
            first_line, rest = sent[-1][2].split('\n', 1)
            self.assertTrue(first_line.startswith('OS could not verify the named recipient (os#123 coordinator):'))
            self.assertEqual(rest, words)

        # Part job alone ("issue-123-part2"), two parts on one Run, two parts on different Runs, and #42 vs issue-421.
        part1 = Row(
            objective='issue-123-part1', repository=f'{c.OWNER}/os', worktree='/home/j3w1/worktrees/os/issue-123-part1',
            branch='om/issue-123-part1', run='run_coord123', target='main', opened='2027-01-01T00:00:00Z',
        )
        part2_same = Row(
            objective='issue-123-part2', repository=f'{c.OWNER}/os', worktree='/home/j3w1/worktrees/os/issue-123-part2',
            branch='om/issue-123-part2', run='run_coord123', target='main', opened='2027-01-01T00:01:00Z',
        )
        part2_other = Row(
            objective='issue-123-piece-0', repository=f'{c.OWNER}/os', worktree='/home/j3w1/worktrees/os/issue-123-piece-0',
            branch='om/issue-123-piece-0', run='run_coord999', target='main', opened='2027-01-01T00:01:00Z',
        )
        issue421 = Row(
            objective='issue-421', repository=f'{c.OWNER}/os', worktree='/home/j3w1/worktrees/os/issue-421',
            branch='om/issue-421', run='run_coord421', target='main', opened='2027-01-01T00:00:00Z',
        )

        def make_native(rows_to_return):
            class RowsNative(FakeNative):
                def pod_objectives(self):
                    return list(rows_to_return)
            return RowsNative

        # 1. Part job alone -> routed to its Run
        sent.clear()
        with patch.object(fam_pod, 'Native', make_native([part2_same])), patch.object(fam_pod, 'send_to_run', fake_send):
            words = 'To the orchestrator of os#123:\nContinue part 2'
            out = tr._direct_handover(self.admin, summary='Part 2', words=words)
            self.assertTrue(out['delivered'])
            self.assertEqual(out['run'], 'run_coord123')
            self.assertEqual(sent[-1][0], 'run_coord123')
            self.assertEqual(sent[-1][2], words)

        # 2. Two parts on one Run -> routed to that shared Run
        sent.clear()
        with patch.object(fam_pod, 'Native', make_native([part1, part2_same])), patch.object(fam_pod, 'send_to_run', fake_send):
            words = 'To the coordinator of os#123:\nBoth parts share a Run'
            out = tr._direct_handover(self.admin, summary='Shared run', words=words)
            self.assertTrue(out['delivered'])
            self.assertEqual(out['run'], 'run_coord123')
            self.assertEqual(sent[-1][0], 'run_coord123')
            self.assertEqual(sent[-1][2], words)

        # 3. Two parts on different Runs -> falls back to Director with unchanged original words below the note
        sent.clear()
        with patch.object(fam_pod, 'Native', make_native([part1, part2_other])), \
                patch.object(fam_pod, 'send_to_run', fake_send), \
                patch.object(tr, '_target_role_run', return_value=('run_dir', 'os')):
            words = 'To the orchestrator of os#123:\nWhich part?'
            out = tr._direct_handover(self.admin, summary='Ambiguous', words=words)
            self.assertTrue(out['delivered'])
            self.assertEqual(out['run'], 'run_dir')
            self.assertEqual(out['target'], 'the Director')
            first_line, rest = sent[-1][2].split('\n', 1)
            self.assertIn('multiple open Pod objectives match os#123', first_line)
            self.assertEqual(rest, words)

        # 4. #42 against issue-421 -> never matches issue-421, falls back to Director
        sent.clear()
        with patch.object(fam_pod, 'Native', make_native([issue421])), \
                patch.object(fam_pod, 'send_to_run', fake_send), \
                patch.object(tr, '_target_role_run', return_value=('run_dir', 'os')):
            words = 'To the orchestrator of os#42:\nNot 421'
            out = tr._direct_handover(self.admin, summary='Not 421', words=words)
            self.assertTrue(out['delivered'])
            self.assertEqual(out['run'], 'run_dir')
            self.assertEqual(out['target'], 'the Director')
            first_line, rest = sent[-1][2].split('\n', 1)
            self.assertIn('no open Pod objective for os#42', first_line)
            self.assertEqual(rest, words)

        # 5. a1.3: multi-line / trailing-period verification reason collapses to one clean line
        class BrokenPodNative(FakeNative):
            def pod_objectives(self):
                import om_pod_reads
                raise om_pod_reads.Problem('pod_unreadable', 'line one\nline two.')

        sent.clear()
        with patch.object(fam_pod, 'Native', BrokenPodNative), \
                patch.object(fam_pod, 'send_to_run', fake_send), \
                patch.object(tr, '_target_role_run', return_value=('run_dir', 'os')):
            words = 'To the orchestrator of os#123:\nCheck status'
            out = tr._direct_handover(self.admin, summary='Check', words=words)
            self.assertTrue(out['delivered'])
            first_line, rest = sent[-1][2].split('\n', 1)
            self.assertNotIn('\n', first_line)
            self.assertTrue(first_line.endswith('line one line two.'))
            self.assertFalse(first_line.endswith('..'))
            self.assertEqual(rest, words)

        # 6. a1.1: prior_attempt=True recovers Director fallback receipt (with message_id footer) and returns target='the Director'
        words = 'To the orchestrator of os#123:\nRetry check'
        sent.clear()
        with patch.object(fam_pod, 'Native', EmptyNative), \
                patch.object(fam_pod, 'send_to_run', fake_send), \
                patch.object(tr, '_target_role_run', return_value=('run_dir', 'os')):
            first = tr._direct_handover(
                self.admin, summary='Retry check', words=words, update_id=88, message_id=77,
                retry_request='req_fallback_123', prefix=True,
            )
            self.assertTrue(first['delivered'])
            self.assertEqual(first['target'], 'the Director')
            delivered_body = sent[-1][2]
            self.assertIn('Telegram message ID: 77.', delivered_body)

        class FallbackReceiptNative(FakeNative):
            def orca(self, *args, **kwargs):
                if args[:3] == ('orchestration', 'request-show', '--request'):
                    return {
                        'ok': True,
                        'result': {
                            'requestId': 'req_fallback_123',
                            'method': 'orchestration.send',
                            'state': 'completed',
                            'receipt': {
                                'message': {
                                    'id': 'msg_fallback',
                                    'from_handle': fam_pod.SERVICE_SENDER,
                                    'to_handle': 'run:run_dir',
                                    'run_id': 'run_dir',
                                    'subject': 'CE owner handover (tg:88)',
                                    'body': delivered_body,
                                }
                            },
                        },
                    }
                return super().orca(*args, **kwargs)

        with patch.object(fam_pod, 'Native', FallbackReceiptNative):
            recovered = tr._direct_handover(
                self.admin, summary='Retry check', words=words, update_id=88, message_id=77,
                retry_request='req_fallback_123', prior_attempt=True, prefix=True,
            )
            self.assertTrue(recovered['delivered'])
            self.assertEqual(recovered['run'], 'run_dir')
            self.assertEqual(recovered['target'], 'the Director')
            self.assertEqual(recovered['message'], 'msg_fallback')

        # 7. a1.4: relay_work action='prefix', default_director=True, positive message_id routes both coordinator and fallback
        import hashlib
        words_prefix = 'To the orchestrator of os#123:\nCheck relay prefix'
        req_prefix = {
            'v': 1, 'op': 'relay.work', 'action': 'prefix', 'default_director': True, 'identity': 'ok',
            'update_id': 91, 'message_id': 92, 'owner_words': words_prefix,
            'ingress': {
                'ok': True,
                'message': {
                    'kind': 'message', 'update_id': 91, 'message_id': 92, 'date': 1_798_850_000,
                    'forwarded': False, 'via_bot': False,
                    'owner_words': words_prefix,
                    'text_sha256': hashlib.sha256(words_prefix.encode()).hexdigest(),
                },
            },
        }
        sent.clear()
        with patch.object(fam_pod, 'Native', FakeNative), patch.object(fam_pod, 'send_to_run', fake_send):
            res_ok = tr.relay_work(self.admin, req_prefix, {'kind': 'relay'})
            self.assertTrue(res_ok['delivered'])
            self.assertEqual(res_ok['run'], 'run_coord123')
            self.assertEqual(res_ok['target'], 'the os#123 coordinator')
            self.assertEqual(sent[-1][2], words_prefix)

        sent.clear()
        with patch.object(fam_pod, 'Native', EmptyNative), \
                patch.object(fam_pod, 'send_to_run', fake_send), \
                patch.object(tr, '_target_role_run', return_value=('run_dir', 'os')):
            res_fb = tr.relay_work(self.admin, req_prefix, {'kind': 'relay'})
            self.assertTrue(res_fb['delivered'])
            self.assertEqual(res_fb['run'], 'run_dir')
            self.assertEqual(res_fb['target'], 'the Director')
            self.assertIn('OS could not verify the named recipient (os#123 coordinator):', sent[-1][2])
            self.assertIn('Telegram message ID: 92.', sent[-1][2])

    def test_write_status_file_preserves_default_off_behavior_and_runs_optional_rollback_under_held_lock(self):
        import om_core as c
        import fcntl

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target = root / 'status' / 'receipt.coordinator'
            target.parent.mkdir(mode=0o700)

            # 1. Existing callers (default-off rollback=None, with and without publish) keep identical behavior.
            with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                rt.write_status_file(target, b'{"ok":true}')
            self.assertEqual(target.read_bytes(), b'{"ok":true}')
            target.unlink()

            def publish(directory, temp):
                os.link(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.unlink(temp, dir_fd=directory)

            with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                rt.write_status_file(target, b'{"published":true}', publish=publish)
            self.assertEqual(target.read_bytes(), b'{"published":true}')
            target.unlink()

            # 2. On post-publish directory fsync failure with rollback=None, existing behavior leaves no callback call.
            real_fsync = os.fsync
            fsync_count = [0]

            def fail_dir_fsync(fd):
                fsync_count[0] += 1
                if fsync_count[0] == 2:
                    raise OSError('dir fsync boom')
                return real_fsync(fd)

            with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('os.fsync', side_effect=fail_dir_fsync):
                with self.assertRaises(OSError):
                    rt.write_status_file(target, b'{"default_off":true}', publish=publish)
            self.assertTrue(target.exists())
            target.unlink()

            # 3. With rollback provided, rollback runs BEFORE flock is released on directory fsync failure!
            fsync_count[0] = 0
            lock_contested_during_rollback = []

            def rollback(directory):
                probe = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lock_contested_during_rollback.append(False)
                    except BlockingIOError:
                        lock_contested_during_rollback.append(True)
                finally:
                    os.close(probe)
                os.unlink(target.name, dir_fd=directory)

            with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('os.fsync', side_effect=fail_dir_fsync):
                with self.assertRaises(OSError):
                    rt.write_status_file(target, b'{"ok":true}', publish=publish, rollback=rollback)
            self.assertEqual(lock_contested_during_rollback, [True])
            self.assertFalse(target.exists())

            # 4. On os.link success + temp unlink failure (one-shot and persistent), rollback runs under the
            #    held lock before directory close, and persistent temp unlink failure never leaks the lock fd.
            for persistent in (False, True):
                unlink_attempts = [0]
                rollback_events = []
                real_unlink = os.unlink

                def fail_temp_unlink(name, *a, **kw):
                    if str(name).startswith('.' + target.stem + '.'):
                        unlink_attempts[0] += 1
                        if persistent or unlink_attempts[0] == 1:
                            raise OSError('temp unlink boom')
                    return real_unlink(name, *a, **kw)

                def link_publish(directory, temp):
                    os.link(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory)
                    os.unlink(temp, dir_fd=directory)

                def link_rollback(directory):
                    probe = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        try:
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            rollback_events.append('unlocked')
                        except BlockingIOError:
                            rollback_events.append('locked')
                    finally:
                        os.close(probe)
                    info = os.stat(target.name, dir_fd=directory, follow_symlinks=False)
                    rollback_events.append(info.st_nlink)
                    real_unlink(target.name, dir_fd=directory)

                with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                        patch('os.unlink', side_effect=fail_temp_unlink):
                    with self.assertRaises(OSError):
                        rt.write_status_file(target, b'{"ok":true}', publish=link_publish, rollback=link_rollback)
                self.assertEqual(rollback_events, ['locked', 2], persistent)
                self.assertFalse(target.exists(), persistent)
                # Directory lock must be released cleanly even on persistent temp unlink failure.
                probe = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe)
                for leftover in target.parent.iterdir():
                    leftover.unlink()

            # 4b. Default rollback=None (Designer path) preserves exact partial-link cleanup retry in finally:
            #     when os.link succeeds and os.unlink(temp) fails once, finally retries temp unlink cleanly.
            designer_temp_unlinks = [0]
            real_unlink = os.unlink

            def fail_designer_temp_once(name, *a, **kw):
                if str(name).startswith('.' + target.stem + '.'):
                    designer_temp_unlinks[0] += 1
                    if designer_temp_unlinks[0] == 1:
                        raise OSError('transient temp unlink boom')
                return real_unlink(name, *a, **kw)

            def designer_partial_publish(directory, temp):
                os.link(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.unlink(temp, dir_fd=directory)

            with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('os.unlink', side_effect=fail_designer_temp_once):
                with self.assertRaises(OSError):
                    rt.write_status_file(target, b'{"designer_retry":true}', publish=designer_partial_publish)
            self.assertEqual(designer_temp_unlinks[0], 2, 'default rollback=None must retry temp unlink in finally')
            self.assertEqual(list(target.parent.iterdir()), [target])
            self.assertEqual(os.stat(target, follow_symlinks=False).st_nlink, 1)
            with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                self.assertEqual(rt.read_status_file(target), {'designer_retry': True})
            target.unlink()

            # 5. Opt-in keep_staging_until_synced=True:
            #    (a) failed temp unlink AND failed destination rollback preserves staging temp (nlink==2 unreadable),
            #    (b) simultaneous directory fsync failure AND failed destination rollback preserves staging temp
            #        (nlink==2 unreadable) on BOTH new-link and stale-replacement paths!
            for rb_mode in ('raise', 'return_false'):
                temp_unlink_calls = [0]
                dest_unlink_calls = [0]
                real_unlink = os.unlink

                def fail_temp_once_and_dest(name, *a, **kw):
                    if str(name).startswith('.' + target.stem + '.'):
                        temp_unlink_calls[0] += 1
                        if temp_unlink_calls[0] == 1:
                            raise OSError('initial temp unlink boom')
                        return real_unlink(name, *a, **kw)
                    if str(name) == target.name:
                        dest_unlink_calls[0] += 1
                        raise OSError('dest rollback unlink boom')
                    return real_unlink(name, *a, **kw)

                def partial_link_publish(directory, temp):
                    os.link(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory)

                def failing_rollback(directory):
                    try:
                        os.unlink(target.name, dir_fd=directory)
                    except OSError:
                        if rb_mode == 'raise':
                            raise
                        return False
                    return True

                with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                        patch('os.unlink', side_effect=fail_temp_once_and_dest):
                    with self.assertRaises(OSError):
                        rt.write_status_file(
                            target, b'{"never_readable":true}',
                            publish=partial_link_publish, rollback=failing_rollback,
                            keep_staging_until_synced=True,
                        )
                self.assertEqual(temp_unlink_calls[0], 1, (rb_mode, 'finally must not unlink staging'))
                self.assertEqual(dest_unlink_calls[0], 1, rb_mode)
                self.assertTrue(target.exists(), rb_mode)
                self.assertEqual(os.stat(target, follow_symlinks=False).st_nlink, 2, rb_mode)
                with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                    with self.assertRaises(rt.RecordError):
                        rt.read_status_file(target)
                probe = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe)
                for leftover in list(target.parent.iterdir()):
                    leftover.unlink()

            for pub_mode in ('new', 'replace'):
                if pub_mode == 'replace':
                    target.write_bytes(b'{"stale":true}')
                    target.chmod(0o600)
                fsync_count[0] = 0
                dest_unlink_calls = [0]
                real_unlink = os.unlink

                def fail_dest_rollback(name, *a, **kw):
                    if str(name) == target.name:
                        dest_unlink_calls[0] += 1
                        raise OSError('dest rollback unlink boom')
                    return real_unlink(name, *a, **kw)

                def staged_publish(directory, temp, _mode=pub_mode):
                    if _mode == 'new':
                        os.link(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory)
                    else:
                        stage = '.' + target.stem + '.replace.test'
                        os.link(temp, stage, src_dir_fd=directory, dst_dir_fd=directory)
                        os.replace(stage, target.name, src_dir_fd=directory, dst_dir_fd=directory)

                with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                        patch('os.fsync', side_effect=fail_dir_fsync), \
                        patch('os.unlink', side_effect=fail_dest_rollback):
                    with self.assertRaises(OSError):
                        rt.write_status_file(
                            target, b'{"fsync_and_unlink_failed":true}',
                            publish=staged_publish,
                            rollback=lambda directory: os.unlink(target.name, dir_fd=directory),
                            keep_staging_until_synced=True,
                        )
                self.assertEqual(dest_unlink_calls[0], 1, pub_mode)
                self.assertTrue(target.exists(), pub_mode)
                self.assertEqual(os.stat(target, follow_symlinks=False).st_nlink, 2, pub_mode)
                with patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                    with self.assertRaises(rt.RecordError):
                        rt.read_status_file(target)
                probe = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe)
                for leftover in list(target.parent.iterdir()):
                    leftover.unlink()


class LeadParentTests(unittest.TestCase):
    """#654 item 6: lead start sets ★ Director as the lead's Orca parent across repositories, proved by readback.
    Orca is faked; the lifecycle, naming and parenting code is the real one."""
    REPO = 'aaaaaaaa-1111-4222-8333-444444444444'
    OTHER = 'bbbbbbbb-1111-4222-8333-444444444444'

    def setUp(self):
        self.folders = support.role_folders(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = st.Store(pathlib.Path(self.tmp.name))
        self.director = rt.placement('director')['worktree']
        self.lead = rt.placement('lead', 'pod')['worktree']
        self.dir_row = {'id': self.REPO + '::' + self.director, 'instanceId': 'inst-dir', 'path': self.director,
                        'hostId': 'local', 'isMainWorktree': False, 'repoId': self.REPO}
        self.lead_row = {'id': self.OTHER + '::' + self.lead, 'instanceId': 'inst-lead', 'path': self.lead,
                         'hostId': 'local', 'isMainWorktree': False, 'repoId': self.OTHER}

    def native(self, *, accept=True):
        test = self

        class Parenting(FakeNative):
            apply_sidebar_name = rt.Native.apply_sidebar_name

            def orca(self, *words, write=False, timeout=30):
                if words[:2] == ('worktree', 'show'):
                    self.calls.append((words, write))
                    selector = words[-1]
                    row = (test.dir_row if selector == rt.lead_parent()
                           else test.lead_row if selector in ('path:' + test.lead, 'id:' + test.lead_row['id'])
                           else getattr(test, 'other_row', None)
                           if getattr(test, 'other_row', None) and selector == 'id:' + test.other_row['id']
                           else None)
                    if row is not None:
                        return {'ok': True, 'result': {'worktree': dict(row)}}
                    return {'ok': False, 'error': {'code': 'selector_not_found'}, 'result': {}}
                if words[:2] == ('worktree', 'set') and '--parent-worktree' in words:
                    self.calls.append((words, write))
                    if accept:
                        test.parent_lead()
                    return {'ok': True, 'result': {}}
                return FakeNative.orca(self, *words, write=write, timeout=timeout)
        return Parenting(project='pod', live=False)

    def parent_lead(self, parent=None):
        parent = parent or self.dir_row
        self.lead_row.update(parentWorktreeId=parent['id'], lineage={
            'worktreeId': self.lead_row['id'], 'worktreeInstanceId': 'inst-lead',
            'parentWorktreeId': parent['id'], 'parentWorktreeInstanceId': parent['instanceId']},
            workspaceLineage={'childWorkspaceKey': 'worktree:' + self.lead_row['id'], 'childInstanceId': 'inst-lead',
                              'parentWorkspaceKey': 'worktree:' + parent['id'],
                              'parentInstanceId': parent['instanceId']})

    def start(self, native):
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            res = rt.lifecycle('start', 'lead', 'pod', store=self.store, native=native,
                               agent='claude', model='claude-opus-5-5', effort='medium')
        return res, err.getvalue()

    def parent_sets(self, native):
        return [w for w, write in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w]

    def test_lead_start_parents_the_lead_under_the_director_in_another_repository(self):
        native = self.native()
        res, err = self.start(native)
        self.assertEqual(res['code'], 'started')
        self.assertEqual(err, '')
        self.assertEqual(self.parent_sets(native), [
            ('worktree', 'set', '--worktree', 'id:' + self.lead_row['id'], '--parent-worktree', 'id:' + self.dir_row['id'])])
        self.assertEqual([w[-1] for w, _ in native.calls if w[:2] == ('worktree', 'show')],
                         ['path:' + os.path.join(os.path.dirname(self.lead), 'director'),
                          rt.lead_parent(), 'path:' + self.lead, 'id:' + self.lead_row['id'], 'id:' + self.lead_row['id']])
        parent_set, = self.parent_sets(native)
        child_read = ('worktree', 'show', '--worktree', 'id:' + self.lead_row['id'])
        index = native.calls.index((parent_set, True))
        self.assertEqual(native.calls[index - 1:index + 2], [(child_read, False), (parent_set, True), (child_read, False)])
        self.assertIn(('worktree', 'set', '--worktree', self.lead, '--display-name', '◆ Lead · pod', '--comment', '',
                       '--workspace-status', 'in-progress'), [w for w, _ in native.calls])   # item 4: name re-applied

    def test_an_already_parented_lead_is_kept_and_a_running_lead_is_rechecked(self):
        self.parent_lead()
        native = self.native()
        res, err = self.start(native)
        self.assertEqual((res['code'], err, self.parent_sets(native)), ('started', '', []))
        native.calls.clear()
        res, err = self.start(native)                      # already running: name and parent are checked again
        self.assertEqual(res['code'], 'already_running')
        self.assertEqual(self.parent_sets(native), [])
        self.assertIn(rt.lead_parent(), [w[-1] for w, _ in native.calls if w[:2] == ('worktree', 'show')])

    def test_reconcile_parents_a_lead_after_the_director_appears_and_renames_legacy_title(self):
        director = self.dir_row
        self.dir_row = None
        native = self.native()
        started, err = self.start(native)
        self.assertEqual(started['code'], 'started')
        self.assertIn('did not prove the exact local worktree', err)
        self.assertEqual(self.parent_sets(native), [])

        self.dir_row = director
        native.pane['title'] = '◆ Lead'
        native.calls.clear()
        result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual(result['sidebar_parent'], 'set to ★ Director')
        self.assertEqual(self.lead_row['parentWorktreeId'], director['id'])
        writes = [words for words, write in native.calls if write]
        self.assertIn(('worktree', 'set', '--worktree', self.lead, '--display-name', '◆ Lead · pod'), writes)
        self.assertIn(('terminal', 'rename', '--terminal', native.pane['handle'],
                       '--title', 'Lead │ pod · opus/med'), writes)

    def test_sweep_retries_a_missing_lead_link_without_reparenting_an_existing_link(self):
        director = self.dir_row
        self.dir_row = None
        native = self.native()
        self.assertEqual(self.start(native)[0]['code'], 'started')
        self.dir_row = director
        inventory = [{'path': self.lead, 'host_id': 'local', 'is_main': False, 'is_archived': False,
                      'parent_worktree_id': None}]
        with patch('om_admin_fam_pod.worktree_inventory_snapshot', return_value=(inventory, 'runtime', None)):
            self.assertEqual(rt.repair_missing_sidebar_parents(self.store, native=native),
                             ['pod lead parent set to ★ Director.'])
            self.assertEqual(rt.repair_missing_sidebar_parents(self.store, native=native), [])
        self.assertEqual(len(self.parent_sets(native)), 1)

    def test_sweep_repairs_only_a_task_with_the_exact_start_ready_receipt(self):
        from unittest.mock import Mock

        lead = rt.placement('lead', 'os')['worktree']
        task = str(pathlib.Path(lead).with_name('issue-1032'))
        other = str(pathlib.Path(lead).with_name('issue-1033'))
        child = {'path': task, 'id': 'task-id', 'instance_id': 'task-instance', 'host_id': 'local',
                 'is_main': False, 'is_archived': False, 'parent_worktree_id': None,
                 'raw': {'displayName': 'Sidebar placement'}}
        pane = {'handle': 'term_task1032', 'incarnationId': 'inc-1032', 'worktreePath': task,
                'worktreeId': child['id'], 'executionHostId': 'local', 'orphaned': False}
        receipt = {'issue': 1032, 'state': 'launched', 'worktree': task, 'terminal_handle': pane['handle'],
                   'incarnation_id': pane['incarnationId']}
        adapter = Mock(spec=rt.Native)
        adapter.terminal_live.return_value = pane
        adapter.apply_missing_parent.return_value = 'set'
        leads = [{'role': 'lead', 'project': 'os', 'worktree': lead}]
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value={'rows': leads}),
              patch('om_admin_fam_pod.worktree_inventory_snapshot',
                    return_value=([child, dict(child, path=other)], 'runtime', None)),
              patch('om_start_ready._read_state_records_readonly', return_value=[receipt])):
            self.assertEqual(rt.repair_missing_sidebar_parents(self.store, native=adapter),
                             ['Sidebar placement parent set to os lead.'])
            adapter.apply_missing_parent.assert_called_once_with(
                task, lead, child_id='task-id', child_instance='task-instance')
            adapter.apply_missing_parent.reset_mock()
            pane['incarnationId'] = 'different'
            self.assertEqual(rt.repair_missing_sidebar_parents(self.store, native=adapter), [])
            adapter.apply_missing_parent.assert_not_called()

    def test_another_parent_is_reported_never_replaced(self):
        self.other_row = {'id': self.OTHER + '::/home/j3w1/worktrees/pod/other', 'instanceId': 'inst-other'}
        self.parent_lead(self.other_row)
        native = self.native()
        res, err = self.start(native)
        self.assertEqual(res['record']['state'], 'running')          # best effort; the start stands
        self.assertEqual(self.parent_sets(native), [])
        self.assertIn('warning: the Orca parent of lead pod was not applied: ValueError: The worktree has another '
                      'Orca parent', err)

    def test_unproved_rows_or_a_failed_readback_are_reported(self):
        for label, breakage in (('main director', lambda: self.dir_row.update(isMainWorktree=True)),
                                ('remote lead', lambda: self.lead_row.update(hostId='laptop-2')),
                                ('no instance', lambda: self.dir_row.pop('instanceId')),
                                ('wrong path', lambda: self.lead_row.update(path='/elsewhere'))):
            with self.subTest(label):
                self.setUp()
                breakage()
                native = self.native()
                res, err = self.start(native)
                self.assertEqual(res['code'], 'started')
                self.assertEqual(self.parent_sets(native), [])
                self.assertIn('Orca did not prove the exact local worktree', err)
        self.setUp()
        native = self.native(accept=False)
        res, err = self.start(native)
        self.assertEqual(len(self.parent_sets(native)), 1)
        self.assertIn('Orca readback does not show the expected parent.', err)

    def test_only_a_lead_in_its_reserved_worktree_is_parented(self):
        native = self.native()
        with self.assertRaises(ValueError):
            native.apply_lead_parent({'role': 'director', 'project': 'os', 'worktree': self.director})
        with self.assertRaises(ValueError):
            native.apply_lead_parent({'role': 'lead', 'project': 'pod', 'worktree': '/home/j3w1/worktrees/pod/x'})
        self.assertEqual(native.calls, [])
        director = self.native()
        rt.lifecycle('start', 'director', store=self.store, native=director,
                     agent='claude', model='claude-opus-5-5', effort='medium')
        self.assertEqual(self.parent_sets(director), [])

    def test_inspect_rows_distinguishes_empty_unreadable_and_corrupt(self):
        records = rt.RoleRecords(self.store)
        empty = records.inspect_rows()
        self.assertTrue(empty['ok'])
        self.assertEqual(empty['rows'], [])

        with patch.object(os, 'listdir', side_effect=PermissionError('denied')):
            denied = records.inspect_rows()
        self.assertFalse(denied['ok'])
        self.assertEqual(denied['code'], 'roles_unreadable')

        records.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (records.root / 'lead-pod.json').write_text('{bad', encoding='utf-8')
        corrupt = records.inspect_rows()
        self.assertFalse(corrupt['ok'])
        self.assertEqual(corrupt['errors'][0]['code'], 'role_record_unreadable')


class DevLeadPlaceTests(unittest.TestCase):
    """#1353: the os lead is always first under the Director. Orca sorts by manualOrder, else sortOrder."""
    REPO = 'bc8ee9ad-99a2-443f-9b23-8f0d10d3203e'

    def setUp(self):
        self.folders = support.role_folders(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        (pathlib.Path(self.tmp.name) / 'store').mkdir()
        self.store = st.Store(pathlib.Path(self.tmp.name) / 'store')
        self.lead = rt.placement('lead', 'os')['worktree']
        self.director_id = self.REPO + '::' + rt.placement('director')['worktree']
        self.lead_id = self.REPO + '::' + self.lead
        self.rows = [self.row(self.director_id, None, sort=1),
                     self.row(self.lead_id, self.director_id, manual=1797752791085, sort=1794472467398),
                     self.row('pod::/home/j3w1/worktrees/pod/lead', self.director_id, manual=1797752747085, sort=5)]
        self.writes, self.answer, self.orca_moves = [], None, True
        self.orca_root = pathlib.Path(self.tmp.name) / 'orca'
        self.orca_root.mkdir()
        self.version('v1.4.321')

    def version(self, text):
        (self.orca_root / 'VERSION').write_text(text + '\n')

    @staticmethod
    def row(ident, parent, *, manual=None, sort=0):
        return {'id': ident, 'instance_id': 'inst', 'host_id': 'local', 'path': ident.split('::')[1], 'is_main': False,
                'is_archived': False, 'parent_worktree_id': parent, 'raw': {'manualOrder': manual, 'sortOrder': sort}}

    def new_lead(self, **place):
        self.rows.append(self.row('radio::/home/j3w1/worktrees/demo-radio/lead', self.director_id, **place))

    def sweep(self, trees=True):
        def set_place(runtime, worktree, order):
            self.writes.append((runtime, worktree, order))
            if self.answer is None and self.orca_moves:
                next(row for row in self.rows if row['id'] == worktree)['raw']['manualOrder'] = order
            return self.answer

        adapter = Mock(spec=rt.Native)
        adapter.set_dev_lead_place.side_effect = set_place
        leads = [{'role': 'lead', 'project': 'os', 'worktree': self.lead}]
        with (patch.object(rt.RoleRecords, 'inspect_rows', return_value={'rows': leads}),
              patch.object(rt.c, 'ORCA_ROOT', self.orca_root),
              patch('om_admin_fam_pod.worktree_inventory_snapshot',
                    side_effect=lambda native: (copy.deepcopy(self.rows) if trees else None, 'rt-1', None))):
            return rt.repair_missing_sidebar_parents(self.store, native=adapter)

    def test_a_new_lead_without_a_place_no_longer_stands_above_the_dev_lead(self):
        self.new_lead(sort=1798106376324)
        others = copy.deepcopy([row for row in self.rows if row['id'] != self.lead_id])
        self.assertEqual(self.sweep(), ['os lead set first under ★ Director.'])
        self.assertEqual(self.writes, [('rt-1', self.lead_id, 1798106376325)])
        self.assertEqual([row for row in self.rows if row['id'] != self.lead_id], others)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(len(self.writes), 1)

    def test_nothing_is_written_while_the_dev_lead_is_first(self):
        self.new_lead(sort=1797752791084)
        self.rows.append(self.row('x::/home/j3w1/worktrees/x/elsewhere', 'another-parent', sort=1798106376324))
        self.assertEqual((self.sweep(), self.writes), ([], []))

    def test_an_equal_place_and_one_set_by_hand_are_corrected(self):
        for place in ({'manual': 1797752791085}, {'manual': 1799000000000.5, 'sort': 3}):
            with self.subTest(place):
                del self.rows[3:]
                self.rows[1]['raw']['manualOrder'] = 1797752791085
                self.writes.clear()
                self.new_lead(**place)
                self.assertEqual(self.sweep(), ['os lead set first under ★ Director.'])
                self.assertGreater(self.writes[0][2], place['manual'])
                self.assertEqual((self.sweep(), len(self.writes)), ([], 1))

    def test_nothing_is_written_when_orcas_list_does_not_prove_the_place(self):
        self.new_lead(sort=1798106376324)
        whole = copy.deepcopy(self.rows)
        self.assertEqual((self.sweep(trees=False), self.writes), ([], []))
        for index, change in ((0, {'path': '/elsewhere'}), (1, {'parent_worktree_id': 'another'}), (1, {'is_main': True}),
                              (1, {'host_id': 'other'}), (3, {'raw': {}})):
            with self.subTest(change):
                self.rows = copy.deepcopy(whole)
                self.rows[index].update(change)
                self.assertEqual((self.sweep(), self.writes), ([], []))

    def test_a_refusal_is_said_once_for_each_answer_and_orca_version(self):
        self.new_lead(sort=1798106376324)
        line = 'os lead could not be set first under ★ Director ({}).'
        self.answer = 'invalid_params'
        self.assertEqual([self.sweep(), self.sweep()], [[line.format('invalid_params')], []])
        self.answer, self.orca_moves = None, False         # Orca says yes and the place stays.
        self.assertEqual([self.sweep(), self.sweep()], [[line.format('not_first')], []])
        self.version('v1.4.322')
        self.assertEqual([self.sweep(), self.sweep()], [[line.format('not_first')], []])
        self.orca_moves = True
        self.assertEqual(self.sweep(), ['os lead set first under ★ Director.'])
        self.rows[1]['raw']['manualOrder'], self.orca_moves = 1, False
        self.assertEqual(self.sweep(), [line.format('not_first')])

    def test_the_call_can_write_only_the_place_of_the_dev_lead_and_never_shows_the_token(self):
        import socket
        import threading

        import om_orca_names as names
        home, token = pathlib.Path(self.tmp.name) / 'h', 'private-token-1353'
        folder = home / '.config/orca'
        folder.mkdir(parents=True)
        folder.chmod(0o700)
        endpoint = folder / 'o-1-ab.sock'
        meta = folder / 'orca-runtime.json'
        meta.write_text(json.dumps({'runtimeId': 'rt-1', 'pid': os.getpid(), 'authToken': token,
                                    'transports': [{'kind': 'unix', 'endpoint': str(endpoint)}]}))
        meta.chmod(0o600)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(endpoint))
        endpoint.chmod(0o600)
        server.listen(4)
        received, replies = [], [{'ok': True, 'result': {}},
                                 {'ok': False, 'error': {'code': 'invalid_params', 'message': token}}]

        def serve():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                with connection, connection.makefile('rb') as stream:
                    line = stream.readline()
                    if line:
                        received.append(json.loads(line))
                        connection.sendall((json.dumps({'id': received[-1]['id'], '_meta': {'runtimeId': 'rt-1'},
                                                        **replies[len(received) - 1]}) + '\n').encode())
        threading.Thread(target=serve, daemon=True).start()
        read_text = pathlib.Path.read_text
        cgroup = '0::/om.slice/om-workloads.slice/orca-serve.service\n'
        lead = self.REPO + '::' + str(home / 'worktrees/os/lead')

        def run(worktree, order='1798106376325', what='dev-lead-place'):
            with (patch.object(pathlib.Path, 'home', return_value=home),
                  patch.object(pathlib.Path, 'read_text', lambda path, *a, **k: cgroup if path.name == 'cgroup'
                               else read_text(path, *a, **k)),
                  patch.object(sys, 'argv', ['x', what, 'rt-1', worktree, order]),
                  patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', out)):
                names._main()
            self.assertNotIn(token, out.getvalue())
            return json.loads(out.getvalue())['code']

        self.assertIsNone(run(lead))
        self.assertEqual([(m['method'], m['params']) for m in received],
                         [('worktree.set', {'worktree': 'id:' + lead, 'manualOrder': 1798106376325})])
        self.assertEqual(run(lead), 'invalid_params')
        for worktree, order in ((lead + '2', '5'), (lead.replace('os', 'pod'), '5'), ('all', '5'),
                                ('path:' + lead, '5'), (lead, '0'), (lead, '-4')):
            self.assertEqual(run(worktree, order), 'WitnessRefused')
        with self.assertRaises(SystemExit):
            run(lead, what='name')
        with patch.object(rt.c, 'uidgid', return_value=(os.getuid(), os.getgid())):
            self.assertEqual(names.set_dev_lead_place('rt-1', 'all', 5), 'WitnessRefused')     # the real child
        self.assertEqual(len(received), 2)


class DirectorSeatRecovery764Tests(unittest.TestCase):
    """Regression tests for #764: shell-only pane resume/bring-back and stale-handle retire recovery."""

    BOOT = 'aaaaaaaa-1111-4111-8111-111111111111'
    SESSION = '11111111-2222-4333-8444-555555555555'

    def setUp(self):
        self.folders = support.role_folders(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.store = st.Store(self.root / 'store', self.root / 'anchor' / 'instance')
        self.store.init()
        self.records = rt.RoleRecords(self.store)
        self.registry = CoordinatorRegistry(self.root)
        self.enterContext(self.registry.reader())
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.claude = self.root / 'claude'
        self.claude.touch()
        self.shell_bin = next(p for p in (pathlib.Path('/usr/bin/zsh'), pathlib.Path('/usr/bin/bash'),
                                          pathlib.Path('/bin/sh')) if p.exists())
        self.route = rt.default_route('director')
        self.place = rt.placement('director')
        self.record = self.records.change('director', None, lambda row: None, create=dict(
            self.place, schema=rt.SCHEMA, state='running', terminal='term_old-role',
            incarnation='inc-old', run='run_retained', run_generation=3, host='local', boot_id=self.BOOT,
            orca_runtime=RunWriterNative.runtime, requested_route=self.route, effective_route=self.route,
            provider_session=self.SESSION, requested_provider_session=self.SESSION,
            status_nonce='a' * 32, provider_process=None,
        ))
        self.add_proc(100, 1, exe=self.shell_bin, cmdline=['/usr/bin/orca-serve'], environ=[], tty=0,
                      cwd=self.root)

    def add_proc(self, pid, parent, *, exe, cmdline, environ, cwd=None, tty=42, group=None, session=None,
                 foreground=None, state='S', start_ticks='550', fds=None, children=b'', threads=1):
        path = self.proc / str(pid)
        path.mkdir()
        grp = pid if group is None else group
        sess = pid if session is None else session
        fg = grp if foreground is None else foreground
        (path / 'stat').write_text(
            f'{pid} (proc) {state} {parent} {grp} {sess} {tty} {fg}' + ' 0' * 11 + f' {threads} 0 {start_ticks}'
        )
        (path / 'cgroup').write_text('0::/om.slice/om-workloads.slice/orca-serve.service\n')
        (path / 'cwd').symlink_to(cwd or self.place['worktree'], target_is_directory=True)
        (path / 'exe').symlink_to(exe)
        (path / 'cmdline').write_bytes(b'\0'.join(os.fsencode(arg) for arg in cmdline) + b'\0')
        (path / 'environ').write_bytes(b'\0'.join(os.fsencode(w) for w in environ) + (b'\0' if environ else b''))
        fd_dir = path / 'fd'
        fd_dir.mkdir()
        for idx, target in enumerate(fds or ()):
            (fd_dir / str(idx + 3)).symlink_to(target)
        task_dir = path / 'task' / str(pid)
        task_dir.mkdir(parents=True)
        (task_dir / 'children').write_bytes(children)
        return path

    def exiting_thread_group(self, pid, *, start_ticks='550'):
        leader = self.add_proc(pid, 100, exe=self.shell_bin, cmdline=[], environ=[], tty=0, state='Z', threads=2,
                               start_ticks=start_ticks)
        worker = leader / 'task' / str(pid + 1)
        worker.mkdir()
        stat = leader / 'stat'
        fields = stat.read_text().split()
        (worker / 'stat').write_text(' '.join([str(pid + 1), '(worker)', 'S', *fields[3:]]))

        def finish(_delay):
            (worker / 'stat').unlink()
            worker.rmdir()
            stat.write_text(' '.join([*fields[:-3], '1', *fields[-2:]]))

        return leader, finish

    def fenced_claude_argv(self, *, flag='--resume', session=None, route=None):
        route = route or self.route
        return [
            str(self.claude), '--model', route['model'], '--effort', route['effort'],
            '--name', rt.launch_title(self.record), flag, session or self.SESSION,
            '--settings', '{}', *rt.role_mcp_flags('director', 'claude'),
        ]

    def pane_env(self, *, handle='term_old-role', pane_key='tab-old:leaf-old', scope='none', extra=()):
        env = []
        if handle is not None:
            env.append(f'ORCA_TERMINAL_HANDLE={handle}')
        if pane_key is not None:
            env.append(f'ORCA_PANE_KEY={pane_key}')
        if scope is not None:
            env.append(f'OM_BROWSER_SCOPE={scope}')
        env.extend(extra)
        return env

    def host_patches(self):
        real_inspect = rt._inspect_live_role_pane
        real_absent = rt._prove_session_absent
        real_stale = rt._retire_stale_absence_proof
        real_standing = rt.standing_role_process
        real_reconcile = rt._reconcile_fenced_role

        def inspect_with_proc(adapter, runtime, pane, record, route, *, proc=None, **kwargs):
            return real_inspect(adapter, runtime, pane, record, route, proc=self.proc, **kwargs)

        def absent_with_proc(record, *, proc=None, **options):
            return real_absent(record, proc=self.proc, **options)

        def stale_with_proc(adapter, row, binding, shown, *, proc=None):
            return real_stale(adapter, row, binding, shown, proc=self.proc)

        return (
            patch.object(rt.st, 'boot_id', return_value=self.BOOT),
            patch.object(rt, 'agent_executable', return_value=str(self.claude)),
            patch.object(rt, 'orca_service_group_before', return_value=(100, '/om.slice/om-workloads.slice/orca-serve.service')),
            patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
            patch.object(rt, '_inspect_live_role_pane', side_effect=inspect_with_proc),
            patch.object(rt, '_prove_session_absent', side_effect=absent_with_proc),
            patch.object(rt, '_retire_stale_absence_proof', side_effect=stale_with_proc),
            patch.object(rt, 'standing_role_process', side_effect=lambda row, *, proc=None, **options:
                         real_standing(row, proc=self.proc, **options)),
            patch.object(rt, '_reconcile_fenced_role', side_effect=lambda *args, **options:
                         real_reconcile(*args, **{**options, 'proc': self.proc})),
        )

    def add_fenced_role(self, record, pid, pane, *, session=None, start_ticks='550'):
        argv = rt.provider_argv(dict(record, session_reuse={
            'mode': 'resumed', 'session': session or record['provider_session'],
        }))
        return self.add_proc(pid, 100, exe=self.claude, cmdline=argv,
                             environ=self.pane_env(handle=pane['handle'],
                                                   pane_key=pane['tabId'] + ':' + pane['leafId']),
                             cwd=record['worktree'], start_ticks=start_ticks)

    def run_action(self, action, native, **kwargs):
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            return rt.lifecycle(action, 'director', store=self.store, native=native, **kwargs)

    # ---------- #1287: a role switch on Orca 1.4.317 ----------

    NEXT = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}

    def closing_native(self, record=None, *, live=True):
        """Orca 1.4.317: a closed tab leaves the list, and `terminal show` still answers it with its exit cause."""
        native = RunWriterNative(record or self.record, live=live)
        native.closed = {} if live else {native.old['handle']: 'operator_close'}

        def show(words):
            handle = words[words.index('--terminal') + 1]
            if handle in native.panes:
                return native.reply(terminal=native.panes[handle])
            if handle in native.closed:
                known = native.old if handle == native.old['handle'] else native.new
                return native.reply(terminal=dict(known, connected=False, orphaned=True,
                                                  exitCause={'kind': native.closed[handle]}))
            return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                    '_meta': {'runtimeId': native.runtime}}

        def close(words):
            handle = words[words.index('--terminal') + 1]
            native.panes.pop(handle)
            native.closed[handle] = 'operator_close'
            release_run_holder(native.run, handle)
            return native.reply(close={'handle': handle, 'ptyKilled': True})

        native.overrides[('terminal', 'show')] = show
        native.overrides[('terminal', 'close')] = close
        return native

    def switch(self, native, **kwargs):
        return self.run_action('switch', native, **{**self.NEXT, **kwargs})

    def assert_switched(self, native, result, generation):
        self.assertTrue(result['ok'], result)
        saved = self.records.get('director')
        self.assertEqual((saved['state'], saved['pending'], saved['terminal'], saved['run'], saved['run_generation'],
                          saved['effective_route']),
                         ('running', None, native.new['handle'], 'run_retained', generation, self.NEXT))
        self.assertEqual(native.run['consumer_generation'], generation)
        self.assertNotEqual(saved['provider_session'], self.SESSION)

    def stuck_switch(self, native, **pending):
        """The Director record of 21 Dec: the switch closed its tab, then refused the Run it had itself freed."""
        attempt = {'kind': 'role_launch', 'action': 'switch', 'runtime': native.runtime,
                   'previous': rt.runtime_binding(self.record), 'attempt': 'b' * 32,
                   'provider_session': '99999999-2222-4333-8444-555555555555', 'route': self.NEXT,
                   'run': 'run_retained', 'run_generation': 3,
                   'close': {'handle': 'term_old-role', 'runtime': native.runtime, 'ptyKilled': True},
                   'exit': {'kind': 'terminal_close', 'runtime': native.runtime, 'handle': 'term_old-role'}, **pending}
        native.run.update(coordinator_handle=None, consumer_generation=4)
        return self.records.change('director', None, lambda row: row.update(pending=attempt))

    def assert_kept(self, native, before, result, wording=None):
        self.assertFalse(result['ok'], result)
        self.assertEqual(self.records.get('director'), before)
        self.assertEqual(native.mutations(), [])
        if wording:
            self.assertIn(wording, result['message'])

    def test_1287_switch_uses_the_generation_raised_by_its_own_close(self):
        native = self.closing_native()
        self.assert_switched(native, self.switch(native), 5)
        self.assertEqual(native.mutations(), [('terminal', 'close'), ('terminal', 'create'), ('orchestration', 'run-use')])

    def test_1287_switch_still_accepts_an_unchanged_generation(self):
        native = self.closing_native()
        with patch(__name__ + '.release_run_holder', lambda run, handle: None):
            self.assert_switched(native, self.switch(native), 4)

    def test_1287_switch_refuses_any_other_run_change_during_its_own_close(self):
        for name, change in (('two higher', {'coordinator_handle': None, 'consumer_generation': 5}),
                             ('lower', {'coordinator_handle': None, 'consumer_generation': 2}),
                             ('taken', {'coordinator_handle': 'term_other', 'consumer_generation': 4})):
            with self.subTest(name):
                self.records.change('director', None, lambda row: row.update(pending=None))
                native = self.closing_native()
                with patch(__name__ + '.release_run_holder', lambda run, handle, change=change: run.update(change)):
                    result = self.switch(native)
                self.assertFalse(result['ok'], result)
                self.assertEqual(native.mutations(), [('terminal', 'close')])
                self.assertIsNotNone(self.records.get('director')['pending'])

    def ended_tab(self):
        native = self.closing_native()
        native.old.update(connected=False, writable=False, exitCause={'kind': 'exited'})
        return native

    def test_bring_back_resumes_after_exit_with_the_old_tab_still_listed(self):
        native = self.ended_tab()
        result = self.run_action('bring-back', native)
        self.assertTrue(result['ok'], result)
        saved = self.records.get('director')
        self.assertEqual((saved['terminal'], saved['run'], saved['run_generation'], saved['provider_session']),
                         (native.new['handle'], self.record['run'], 4, self.SESSION))
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_bring_back_accepts_exit_seen_only_in_terminal_show(self):
        native = self.closing_native(live=False)
        native.closed[self.record['terminal']] = 'exited'
        native.run.update(coordinator_handle=None, consumer_generation=9)
        with patch.object(rt, '_retained_session_file', return_value=True):
            result = self.run_action('bring-back', native)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['run_generation'], 10)
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_bring_back_refuses_exit_with_a_live_provider(self):
        native = self.ended_tab()
        self.add_proc(305, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                      environ=self.pane_env(), tty=0, cwd=self.root)
        self.assert_kept(native, self.record, self.run_action('bring-back', native))

    def test_bring_back_refuses_exit_with_unreadable_process_evidence(self):
        native = self.ended_tab()
        process = self.add_proc(306, 1, exe=self.claude, cmdline=['claude'], environ=[], tty=0, cwd=self.root)
        (process / 'environ').unlink()
        self.assert_kept(native, self.record, self.run_action('bring-back', native))

    def test_bring_back_refuses_exit_with_another_run_holder(self):
        native = self.ended_tab()
        native.run.update(coordinator_handle='term_other')
        result = self.run_action('bring-back', native)
        self.assert_kept(native, self.record, result)
        self.assertEqual(result['code'], 'run_holder_unverified')

    def test_bring_back_requires_an_exact_exit_even_when_the_run_is_free(self):
        for change in (dict(exitCause=None), dict(incarnationId='inc-other'), dict(orphaned=True)):
            with self.subTest(change):
                native = self.ended_tab()
                native.old.update(change)
                native.run.update(coordinator_handle=None)
                self.assert_kept(native, self.record, self.run_action('bring-back', native))

    def test_bring_back_rechecks_exit_before_taking_the_run(self):
        native = self.ended_tab()

        def create(_words):
            native.panes[native.new['handle']] = native.new
            native.old.pop('exitCause')
            return native.reply(terminal=native.new)

        native.overrides['terminal', 'create'] = create
        result = self.run_action('bring-back', native)
        self.assertFalse(result['ok'], result)
        self.assertEqual(native.mutations(), [('terminal', 'create')])
        self.assertEqual(native.run['coordinator_handle'], self.record['terminal'])

    def test_bring_back_after_start_and_process_repair_with_no_observation(self):
        rec, native, reconcile = self._started_lead_repair_1388()
        self.assertEqual(reconcile()['state'], 'succeeded')
        saved = self.records.get('lead', 'os')
        self.assertEqual(saved['provider_process']['pid'], 331)
        self.assertIsNone(saved.get('session_observation'))
        shutil.rmtree(self.proc / '331')
        native.old.update(connected=False, writable=False, exitCause={'kind': 'exited'})
        read_process = rt._rebind_live_process
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_rebind_live_process',
                                             side_effect=lambda pid, **kw: read_process(pid, proc=self.proc)))
            result = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['provider_session'], rec['provider_session'])
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_parked_bring_back_card_detects_session_holder_before_create(self):
        native = self.ended_tab()
        parked = self.run_action('park', native)['record']
        self.assertEqual(parked['exit_proof']['kind'], 'terminal_exited')
        show = native.overrides['terminal', 'show']
        reads = 0

        def resume_elsewhere(words):
            nonlocal reads
            reads += 1
            if reads == 2:  # The guarded read immediately before creation.
                self.add_proc(305, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                              environ=[], tty=0, cwd=self.root)
            return show(words)

        native.overrides['terminal', 'show'] = resume_elsewhere
        with patch.object(rt, '_retained_session_file', return_value=True):
            result = self.run_action('bring-back', native, card_check=lambda: None,
                                     card_target=rt.switch_card_binding(parked, action='bring-back'))
        self.assertEqual(result['code'], 'rebind_process_unverified', result)
        self.assertEqual(native.mutations(), [])
        self.assertIsNone(self.records.get('director')['pending'])

    def test_parked_card_rechecks_session_holder_after_the_tab_disappears(self):
        self.assert_parked_card_rechecks_absent_tab(unreadable=False)

    def test_parked_card_refuses_unreadable_process_after_the_tab_disappears(self):
        self.assert_parked_card_rechecks_absent_tab(unreadable=True)

    def assert_parked_card_rechecks_absent_tab(self, *, unreadable):
        native = self.ended_tab()
        parked = self.run_action('park', native)['record']
        self.assertEqual(parked['exit_proof']['kind'], 'terminal_exited')
        native.panes.clear()
        release_run_holder(native.run, parked['terminal'])
        reads = 0

        def show_run(_words):
            nonlocal reads
            reads += 1
            if reads == 3:  # Runtime read, launch snapshot, then guarded pre-create read.
                process = self.add_proc(305, 1, exe=self.claude, cwd=self.root, tty=0, environ=[],
                                        cmdline=['claude'] if unreadable else ['claude', '--resume', self.SESSION])
                if unreadable:
                    (process / 'environ').unlink()
            return native.reply(run=dict(native.run))

        native.overrides['orchestration', 'run-show'] = show_run
        with (patch.object(rt, '_retained_session_file', return_value=True),
              patch.object(rt, '_reopened_provider', side_effect=AssertionError('Unexpected provider launch'))):
            result = self.run_action('bring-back', native, card_check=lambda: None,
                                     card_target=rt.switch_card_binding(parked, action='bring-back'))
        self.assertEqual(reads, 3)
        self.assertEqual(result['code'], 'rebind_process_unverified', result)
        self.assertEqual(native.mutations(), [])
        self.assertIsNone(self.records.get('director')['pending'])

    def test_bring_back_holds_when_initial_run_runtime_is_unreadable(self):
        native = self.ended_tab()
        native.run.update(coordinator_handle=None)
        def show_run(_words):
            return {} if read.call_count == 1 else native.reply(run=dict(native.run))

        read = Mock(side_effect=show_run)
        native.overrides['orchestration', 'run-show'] = read
        self.assert_kept(native, self.record, self.run_action('bring-back', native))

    def test_card_after_switch_resumes_only_the_new_session(self):
        import shlex

        native = RunWriterNative(self.record, live=True)

        def card(record, suffix):
            pane = native.panes[record['terminal']]
            native.new = dict(native.new, handle='term_' + suffix, incarnationId='inc-' + suffix,
                              tabId='tab-' + suffix, leafId='leaf-' + suffix, ptyId='pty-' + suffix)
            pane.update(connected=False, writable=False, exitCause={'kind': 'exited'})
            argv = []

            def create(words):
                cmd = shlex.split(words[words.index('--command') + 1])
                argv.extend(cmd[cmd.index(str(self.claude)):])
                native.panes[native.new['handle']] = native.new
                return native.reply(terminal=native.new)

            with (patch.dict(native.overrides, {('terminal', 'create'): create}),
                  patch.object(rt, '_retained_session_file', return_value=True),
                  patch.object(rt, '_reopened_provider', return_value=({'pid': 201, 'start_ticks': '550'}, argv)),
                  patch.object(rt, '_rebind_claude_status', return_value={'session_id': record['provider_session']})):
                result = self.run_action('bring-back', native, card_check=lambda: None,
                                         card_target=rt.switch_card_binding(record, action='bring-back'))
            self.assertTrue(result['ok'], result)
            return result['record']

        first = card(self.record, 'first')
        self.assertEqual(first['session_observation']['id'], self.SESSION)
        native.new = dict(native.new, handle='term_switch', incarnationId='inc-switch',
                          tabId='tab-switch', leafId='leaf-switch', ptyId='pty-switch')
        switched = self.switch(native)
        self.assertTrue(switched['ok'], switched)
        fresh = switched['record']
        self.assertNotEqual(fresh['provider_session'], self.SESSION)
        self.assertIsNone(fresh.get('session_observation'))
        self.assertEqual(card(fresh, 'second')['session_observation']['id'], fresh['provider_session'])

    def test_1287_switch_after_a_normal_exit_accepts_a_free_run_at_a_later_generation(self):
        for cause in ('operator_close', 'exited'):
            with self.subTest(cause):
                self.records.change('director', None, lambda row: row.update(self.record))
                native = self.closing_native(live=False)
                native.closed['term_old-role'] = cause
                native.run.update(coordinator_handle=None, consumer_generation=9)
                self.assert_switched(native, self.switch(native), 10)
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_1287_switch_after_an_exit_refuses_without_every_proof(self):
        def intruder(native):
            native.panes['term_hand'] = dict(native.new, handle='term_hand')

        def alive(native):
            self.add_proc(305, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION], environ=[], tty=0,
                          cwd=self.root)
        before = self.records.get('director')
        for name, change in (
                ('Run taken', lambda native: native.run.update(coordinator_handle='term_other')),
                ('Run lower', lambda native: native.run.update(consumer_generation=2)),
                ('tab open', intruder),
                ('tab not proved closed', lambda native: native.closed.update({'term_old-role': 'unknown'})),
                ('session running', alive)):
            with self.subTest(name):
                native = self.closing_native(live=False)
                native.run.update(coordinator_handle=None, consumer_generation=9)
                change(native)
                self.assert_kept(native, before, self.switch(native))

    def test_1287_reconcile_clears_the_failed_switch_and_the_next_switch_goes_straight_to_the_new_model(self):
        native = self.closing_native(live=False)
        self.stuck_switch(native)
        cleared = self.run_action('reconcile', native, rebind=True, effect_check=lambda: None)
        self.assertTrue(cleared['ok'], cleared)
        self.assertEqual(cleared['code'], 'failed_switch_cleared')
        self.assertEqual(native.mutations(), [])
        saved = self.records.get('director')
        self.assertEqual((saved['state'], saved['pending'], saved['run_generation']), ('parked', None, 3))
        self.assertEqual(saved['runtime_history'][-1]['reason'], 'failed_switch_cleared')
        self.records.change('director', None, lambda row: row.update(advisor_enabled=False))
        self.assert_switched(native, self.switch(native), 5)
        self.assertIs(self.records.get('director')['advisor_enabled'], False)

    def test_1289_a_record_with_any_old_advisor_choice_switches(self):
        for old in ({}, {'advisor_enabled': True}, {'advisor_enabled': False, 'advisor_choice': 'j3w1'}):
            with self.subTest(old=old):
                self.records.change('director', None, lambda row: (row.clear(), row.update(self.record, **old)))
                self.assertEqual({key: value for key, value in self.records.get('director').items()
                                  if key.startswith('advisor')}, old)
                native = self.closing_native()
                self.assert_switched(native, self.switch(native), 5)
                create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
                self.assertNotIn('advisor', ' '.join(create).lower())

    def test_1287_reconcile_keeps_the_failed_switch_until_every_proof_is_made(self):
        def alive(pid, session):
            return lambda native: self.add_proc(pid, 1, exe=self.claude, cmdline=['claude', '--session-id', session],
                                                environ=[], tty=0, cwd=self.root)
        for name, change, wording in (
                ('hand-opened tab', lambda native: native.panes.update(term_hand=dict(native.new, handle='term_hand')),
                 'A tab is still open'),
                ('Run taken', lambda native: native.run.update(coordinator_handle='term_other'), 'holds the Run'),
                ('close unproved', lambda native: native.closed.clear() or native.closed.update({'term_old-role': 'x'}),
                 'is closed'),
                ('new session running', alive(305, '99999999-2222-4333-8444-555555555555'), 'session it was starting'),
                ('old session running', alive(306, self.SESSION), 'outgoing role session')):
            with self.subTest(name):
                native = self.closing_native(live=False)
                before = self.stuck_switch(native)
                change(native)
                self.assert_kept(native, before, self.run_action('reconcile', native, rebind=True), wording)

    def test_1287_a_lost_create_reply_stays_unknown_until_the_same_proof_is_made(self):
        native = self.closing_native()
        native.overrides[('terminal', 'create')] = lambda words: {}
        lost = self.switch(native)
        self.assertEqual((lost['outcome'], lost['code']), ('unknown', 'role_create_unverified'))
        pending = self.records.get('director')['pending']
        self.assertEqual(pending['run_generation'], 4)
        self.assertNotIn('pane', pending)
        native.calls.clear()
        self.assert_kept(native, self.records.get('director'), self.run_action('reconcile', native),
                         'may still be opening')
        self.records.change('director', None, lambda row: row['pending'].update(create_sent=time.time() - 121))
        native.panes[native.new['handle']] = native.new
        self.assert_kept(native, self.records.get('director'), self.run_action('reconcile', native), 'A tab is still open')
        native.panes.clear()
        self.assertEqual(self.run_action('reconcile', native)['code'], 'failed_switch_cleared')
        self.assertEqual(native.mutations(), [])

    @staticmethod
    def ago(seconds):
        """What runs inside happened that long ago: the real writers save the time themselves."""
        return patch.object(rt.time, 'time', return_value=time.time() - seconds)

    def lost_start(self, action, *, state='running', age=121):
        """A start whose create reply is lost, two minutes later. Orca made no tab."""
        self.records.change('director', None, lambda row: (row.clear(), row.update(self.record, state=state)))
        native = self.closing_native(live=False)
        if action == 'bring-back':
            native.closed.clear()                                   # After an Orca start the old handle is stale.
        native.overrides[('terminal', 'create')] = lambda words: {}
        with self.ago(age):
            lost = self.run_action(action, native)
        self.assertEqual((lost['outcome'], lost['code']), ('unknown', 'role_create_unverified'), lost)
        del native.overrides[('terminal', 'create')]
        native.calls.clear()
        return native, self.records.get('director')

    def test_1304_a_start_with_a_lost_create_reply_is_cleared_and_then_starts_once(self):
        """R1.11: only a switch had a way out. Every other start stayed blocked until Orca itself restarted."""
        for action in ('start', 'resume', 'bring-back', 'reestablish'):
            for state in ('running', 'parked', 'retired'):
                with self.subTest(action=action, state=state):
                    native, before = self.lost_start(action, state=state)
                    self.assertFalse(self.run_action(action, native)['ok'])
                    self.assertEqual(native.mutations(), [])
                    cleared = self.run_action('reconcile', native, rebind=True)
                    self.assertEqual((cleared['ok'], cleared['code']), (True, 'failed_start_cleared'), cleared)
                    self.assertIn(f'Run the {action} again', cleared['message'])
                    saved = self.records.get('director')
                    # A parked role is skipped after an Orca start, so the state must stay what it was.
                    self.assertEqual((saved['state'], saved['pending'], saved['run']), (state, None, before['run']))
                    self.assertEqual(saved['runtime_history'][-1]['pending_action'], action)
                    self.assertEqual(native.mutations(), [])
                    self.assertTrue(self.run_action(action, native)['ok'])
                    self.assertEqual([words for words in native.mutations() if words == ('terminal', 'create')],
                                     [('terminal', 'create')])
                    self.assertEqual(self.run_action('start', native)['code'], 'already_running')
                    self.assertEqual(native.mutations().count(('terminal', 'create')), 1)

    def test_1304_a_cleared_role_is_treated_like_one_whose_start_never_failed(self):
        """Only its exit proof and its history are new, and they change nothing for the recovery (a2.1)."""
        def recovery(record, runtime, boot):
            self.records.change('director', None, lambda row: (row.clear(), row.update(record)))
            native = self.closing_native(live=False)
            native.closed.clear()
            native.runtime = runtime
            with contextlib.ExitStack() as stack:
                for context in (*self.host_patches(), patch.object(rt.st, 'boot_id', return_value=boot),
                                patch.object(rt, '_bring_back_session', return_value=self.SESSION)):
                    stack.enter_context(context)
                item, = rt.recover_standing_roles(self.store, native, proc=self.proc, effect_check=lambda: None,
                                                  fence_in_place=True)['items']
            return item['status'], item['code'], native.mutations()

        for action in ('start', 'resume', 'bring-back', 'reestablish'):
            for state in ('running', 'parked', 'retired'):
                with self.subTest(action=action, state=state):
                    native, _ = self.lost_start(action, state=state)
                    self.assertEqual(self.run_action('reconcile', native, rebind=True)['code'], 'failed_start_cleared')
                    cleared, plain = self.records.get('director'), dict(self.record, state=state)
                    new = {'exit_proof', 'runtime_history', 'updated_at'}
                    self.assertEqual({key: value for key, value in cleared.items() if key not in new},
                                     {key: value for key, value in dict(plain, pending=None).items() if key not in new})
                    for runtime, boot in ((native.runtime, plain['boot_id']), ('runtime-next', plain['boot_id']),
                                          ('runtime-next', 'cccccccc-1111-4111-8111-111111111111')):
                        self.assertEqual(recovery(cleared, runtime, boot), recovery(plain, runtime, boot), (runtime, boot))

    def test_1304_a_bring_back_lost_after_a_reboot_is_cleared_and_leaves_the_seat_to_the_next_try(self):
        self.record = self.records.change('director', None, lambda row: row.update(
            state='retired', boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime'))
        native = self.closing_native(live=False)
        native.closed.clear()
        native.overrides[('terminal', 'create')] = lambda words: {}
        with patch.object(rt, '_bring_back_session', return_value=self.SESSION), self.ago(121):
            lost = self.run_action('bring-back', native, card_check=lambda: None,
                                   card_target=rt.switch_card_binding(self.record, action='bring-back'))
        self.assertEqual(lost['code'], 'role_create_unverified', lost)
        native.calls.clear()
        before = self.records.get('director')
        proc = self.add_proc(308, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION], environ=[], tty=0,
                             cwd=self.root)
        self.assert_kept(native, before, self.run_action('reconcile', native, rebind=True), 'session')
        shutil.rmtree(proc)
        cleared = self.run_action('reconcile', native, rebind=True)
        self.assertEqual((cleared['ok'], cleared['code']), (True, 'failed_start_cleared'), cleared)
        saved = self.records.get('director')
        self.assertEqual((saved['state'], saved['pending'], saved['boot_id']), ('retired', None, self.record['boot_id']))
        self.assertEqual(native.mutations(), [])

    def test_1304_a_close_that_a_reboot_interrupted_can_be_retired_and_then_brought_back(self):
        """R1.11: the proof asked for the old boot, so every action on this role stayed blocked for good."""
        record = dict(self.record, boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime')
        record['retire_close'] = {'binding': rt.runtime_binding(record), 'attempt': 'b' * 32}
        for name in ('session runs', 'tab restored', 'gone'):
            with self.subTest(name):
                self.records.change('director', None, lambda row: (row.clear(), row.update(record)))
                native = self.closing_native(live=False)
                native.closed.clear()
                self.assertEqual(self.run_action('bring-back', native)['code'], 'role_operation_pending')
                if name == 'session runs':
                    proc = self.add_proc(309, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                                         environ=[], tty=0, cwd=self.root)
                elif name == 'tab restored':
                    native.panes[native.new['handle']] = native.new
                result = self.run_action('retire', native)
                self.assertEqual(native.mutations(), [])
                if name != 'gone':
                    self.assertEqual((result['ok'], result['code']), (False, 'terminal_close_unverified'), result)
                    self.assertIn('retire_close', self.records.get('director'))
                    if name == 'session runs':
                        shutil.rmtree(proc)
                    continue
                self.assertEqual((result['ok'], result['code']), (True, 'retired'), result)
                self.assertNotIn('retire_close', self.records.get('director'))
                self.assertTrue(self.run_action('bring-back', native)['ok'])
                self.assertEqual(native.mutations().count(('terminal', 'create')), 1)

    def test_1304_a_lost_start_stays_pending_while_any_proof_is_missing(self):
        late = lambda native: native.panes.update({native.new['handle']: native.new})
        old = lambda native: native.panes.update({native.old['handle']: native.old})
        process = lambda native: self.add_proc(307, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                                               environ=[], tty=0, cwd=self.root)
        for name, change, wording in (
                ('the new tab came late', late, 'A tab is still open'),
                ('the old tab is back', old, 'still lists the outgoing role tab'),
                ('the Run is taken', lambda native: native.run.update(coordinator_handle='term_other'), 'holds the Run'),
                ('two minutes are not over', None, 'in two minutes'),
                ('the session runs', process, 'session')):
            with self.subTest(name):
                native, _ = self.lost_start('start', age=121 if change else 60)
                if change:
                    change(native)
                self.assert_kept(native, self.records.get('director'),
                                 self.run_action('reconcile', native, rebind=True), wording)

    def test_1304_a_start_that_saved_its_tab_stays_pending_on_this_orca(self):
        """Its role is already `starting`. Clearing only the attempt would leave a role that nothing can start (a2.1)."""
        for action in ('start', 'resume', 'bring-back', 'reestablish'):
            with self.subTest(action):
                self.records.change('director', None, lambda row: (row.clear(), row.update(self.record)))
                native = self.closing_native(live=False)
                if action == 'bring-back':
                    native.closed.clear()
                show, broken = native.overrides[('terminal', 'show')], [True]

                def failing(words):
                    if broken and native.new['handle'] in words:
                        return {}
                    return show(words)

                native.overrides[('terminal', 'show')] = failing
                with self.ago(121):
                    self.assertFalse(self.run_action(action, native)['ok'])
                broken.clear()
                native.calls.clear()
                before = self.records.get('director')
                self.assertEqual((before['state'], before['pending']['pane']['terminal']),
                                 ('starting', native.new['handle']))
                native.panes.pop(native.new['handle'], None)
                native.closed[native.new['handle']] = 'operator_close'
                self.assertNotEqual(self.run_action('reconcile', native, rebind=True)['code'], 'failed_start_cleared')
                self.assertEqual((self.records.get('director'), native.mutations()), (before, []))
                native.runtime = 'runtime-next'                       # Orca restarts.
                native.closed.clear()
                if action in ('start', 'reestablish'):                # It restored the tab. A person closes it first.
                    native.panes[native.new['handle']] = native.new
                    self.assertFalse(self.run_action('bring-back', native)['ok'])
                    self.assertEqual(native.mutations(), [])
                    native.panes.pop(native.new['handle'])
                again = self.run_action('bring-back', native)
                self.assertTrue(again['ok'], again)
                self.assertEqual(native.mutations().count(('terminal', 'create')), 1)

    def test_1304_a_switch_whose_run_names_the_closed_tab_needs_a_bring_back_after_the_next_orca_start(self):
        """The guide says so. On this Orca start the Run still names the old tab, so the switch stays pending."""
        self.records.change('director', None, lambda row: (row.clear(), row.update(self.record)))
        native = self.closing_native(live=False)
        native.run.update(coordinator_handle=native.old['handle'])
        native.overrides[('terminal', 'create')] = lambda words: {}
        with self.ago(121):
            self.assertEqual(self.switch(native)['code'], 'role_create_unverified')
        del native.overrides[('terminal', 'create')]
        native.calls.clear()
        before = self.records.get('director')
        self.assert_kept(native, before, self.run_action('reconcile', native, rebind=True), 'Another seat holds the Run')
        native.runtime = 'runtime-next'                               # Orca restarts and restores no tab.
        native.closed.clear()
        self.assertEqual((self.switch(native)['code'], native.mutations()), ('role_launch_pending', []))
        again = self.run_action('bring-back', native)
        self.assertTrue(again['ok'], again)
        self.assertEqual(native.mutations().count(('terminal', 'create')), 1)

    def test_1304_a_bring_back_whose_old_tab_orca_still_shows_as_closed_can_run_again(self):
        """a1.6: Orca keeps answering for a closed tab. The saved exit proof was not used, so the next try was refused."""
        for state in ('parked', 'retired'):
            with self.subTest(state):
                native, _ = self.lost_start('bring-back', state=state)
                native.closed[native.old['handle']] = 'operator_close'
                cleared = self.run_action('reconcile', native, rebind=True)
                self.assertEqual(cleared['code'], 'failed_start_cleared', cleared)
                self.assertEqual(self.records.get('director')['exit_proof']['kind'], 'terminal_close')
                again = self.run_action('bring-back', native)
                self.assertTrue(again['ok'], again)
                self.assertEqual(native.mutations().count(('terminal', 'create')), 1)

    def test_1304_a_switch_lost_after_a_reboot_is_cleared_and_then_switches_once(self):
        """a1.4: its role record is from the boot before, so the same-boot rule could never match."""
        self.record = self.records.change('director', None, lambda row: row.update(
            boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime'))
        native = self.closing_native(live=False)
        native.closed.clear()
        native.overrides[('terminal', 'create')] = lambda words: {}
        with self.ago(121):
            self.assertEqual(self.switch(native)['code'], 'role_create_unverified')
        del native.overrides[('terminal', 'create')]
        native.calls.clear()
        before = self.records.get('director')
        proc = self.add_proc(310, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION], environ=[], tty=0,
                             cwd=self.root)
        self.assert_kept(native, before, self.run_action('reconcile', native, rebind=True), 'session')
        shutil.rmtree(proc)
        cleared = self.run_action('reconcile', native, rebind=True)
        self.assertEqual((cleared['ok'], cleared['code']), (True, 'failed_switch_cleared'), cleared)
        self.assertTrue(self.switch(native)['ok'])
        self.assertEqual(native.mutations().count(('terminal', 'create')), 1)

    def test_owner_adopts_idle_director_and_lead_without_orca_layout(self):
        for role in ('director', 'lead'):
            with self.subTest(role=role):
                project = 'os'
                place = rt.placement(role, project)
                record = dict(self.record, **place)
                if role == 'lead':
                    self.records.change(role, project, lambda row: None, create=record)
                native = Mock()
                native.orca.return_value = {'ok': False}
                read_stat = rt.process_stat
                with (
                    patch.object(rt, '_adoption_caller', create=True,
                                 return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_owner-tab'})),
                    patch.object(rt.st, 'boot_id', return_value=self.BOOT),
                    patch.object(rt.os, 'getcwd', return_value=place['worktree']),
                    patch.object(rt, 'agent_executable', return_value=str(self.claude)),
                    patch.object(rt, '_retained_session_file', create=True, return_value=True),
                    patch.object(rt, '_exec_adopted_role', create=True) as launch,
                    patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
                    patch.object(rt, 'process_stat', side_effect=lambda pid, **kw: (
                        {'pid': pid, 'start_ticks': '654'} if pid == os.getpid() else read_stat(pid, **kw))),
                ):
                    rt._adopt_this_tab(self.records, native, role, project, proc=self.proc)
                updated = self.records.get(role, project)
                self.assertEqual(updated['terminal'], 'term_owner-tab')
                self.assertEqual(updated['provider_process'], {'pid': os.getpid(), 'start_ticks': '654'})
                self.assertIsNone(updated['pane_key'])
                self.assertEqual(updated['runtime_history'][-1]['authority'], 'owner sudo')
                launch.assert_called_once()

    def test_owner_adoption_refuses_live_role_elsewhere_even_when_orca_is_unavailable(self):
        self.add_proc(222, 100, exe=self.claude, cmdline=self.fenced_claude_argv(),
                      environ=self.pane_env(), tty=55)
        with (
            patch.object(rt, '_adoption_caller', create=True,
                         return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_owner-tab'})),
            patch.object(rt.st, 'boot_id', return_value=self.BOOT),
            patch.object(rt.os, 'getcwd', return_value=self.place['worktree']),
            patch.object(rt, 'agent_executable', return_value=str(self.claude)),
            patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
        ):
            native = Mock()
            with self.assertRaisesRegex(rt.RoleProblem, 'Another live process'):
                rt._adopt_this_tab(self.records, native, 'director', 'os', proc=self.proc)
        self.assertEqual(self.records.get('director'), self.record)
        native.orca.assert_not_called()

    def test_owner_adoption_refuses_a_noninteractive_caller(self):
        with (
            patch.object(rt.os, 'geteuid', return_value=0),
            patch.object(rt.c, 'uidgid', return_value=(1000, 1000)),
            patch.dict(rt.os.environ, {'SUDO_UID': '1000'}),
            patch.object(rt.os, 'isatty', return_value=False),
        ):
            with self.assertRaisesRegex(rt.RoleProblem, 'inside the role tab'):
                rt._adoption_caller(self.proc)

    def test_owner_adopts_the_fenced_process_already_in_the_same_tab(self):
        argv = rt.provider_argv(dict(self.record, session_reuse={'mode': 'resumed', 'session': self.SESSION}))
        self.add_proc(222, 100, exe=self.claude, cmdline=argv, environ=self.pane_env())
        with (
            patch.object(rt, '_adoption_caller',
                         return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_owner-tab'})),
            patch.object(rt.st, 'boot_id', return_value=self.BOOT),
            patch.object(rt.os, 'getcwd', return_value=self.place['worktree']),
            patch.object(rt, 'agent_executable', return_value=str(self.claude)),
            patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
            patch.object(rt, '_exec_adopted_role') as launch,
        ):
            native = Mock()
            native.orca.return_value = {'ok': False}
            updated = rt._adopt_this_tab(self.records, native, 'director', 'os', proc=self.proc)
        self.assertEqual(updated['provider_process'], {'pid': 222, 'start_ticks': '550'})
        self.assertEqual(updated['terminal'], 'term_owner-tab')
        launch.assert_not_called()

    def test_owner_adoption_keeps_the_existing_run_holder_when_orca_disagrees(self):
        native = RunWriterNative(self.record)
        native.panes[native.new['handle']] = native.new
        native.run['coordinator_handle'] = 'term_foreign'
        self.add_fenced_role(self.record, 222, native.new)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_adoption_caller', return_value=(
                {'tty': 42}, {'ORCA_TERMINAL_HANDLE': native.new['handle']},
            )))
            stack.enter_context(patch.object(rt.os, 'getcwd', return_value=self.place['worktree']))
            with self.assertLogs('om_roles_thin', level='WARNING') as logs:
                updated = rt._adopt_this_tab(self.records, native, 'director', 'os', proc=self.proc)
        self.assertEqual(updated['terminal'], native.new['handle'])
        self.assertEqual(native.run['coordinator_handle'], 'term_foreign')
        self.assertIn('orca orchestration run-use --id run_retained', ' '.join(logs.output))
        self.assertEqual(native.mutations(), [])

    def test_fenced_reconcile_uses_process_proof_when_orca_layout_conflicts(self):
        argv = rt.provider_argv(dict(self.record, session_reuse={'mode': 'resumed', 'session': self.SESSION}))
        self.add_proc(222, 100, exe=self.claude, cmdline=argv,
                      environ=self.pane_env(handle='term_restored', pane_key='old-tab:old-leaf'))
        native = Mock()
        native.orca.side_effect = [
            {'ok': True, '_meta': {'runtimeId': 'rt-new'}, 'result': {'terminal': {
                'handle': 'term_restored', 'tabId': 'new-tab', 'leafId': 'new-leaf', 'incarnationId': 'different',
                'executionHostId': 'local', 'worktreePath': self.place['worktree']}}},
            {'ok': True, '_meta': {'runtimeId': 'rt-new'}, 'result': {'run': {
                'id': 'run_retained', 'legacy': 0, 'consumer_generation': 3, 'coordinator_handle': 'term_other'}}},
        ]
        with (patch.object(rt.st, 'boot_id', return_value=self.BOOT),
              patch.object(rt, 'agent_executable', return_value=str(self.claude)),
              patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid()))):
            with self.assertLogs('om_roles_thin', level='WARNING') as logs:
                result = rt._reconcile_reopened(self.records, native, self.record, self.place, proc=self.proc)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['provider_process'], {'pid': 222, 'start_ticks': '550'})
        self.assertEqual(result['record']['terminal'], 'term_restored')
        self.assertIn('Run holder', ' '.join(logs.output))
        self.assertIn('tabId/leafId', ' '.join(logs.output))
        self.assertTrue(all(not call.kwargs.get('write') for call in native.orca.call_args_list))

    def test_standing_census_reports_expired_budget(self):
        native = RunWriterNative(self.record, live=True)
        self.add_fenced_role(self.record, 222, native.old)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, deadline=time.monotonic())
        self.assertEqual(held.exception.code, 'rebind_process_unverified')
        self.assertEqual(held.exception.conflict, 'pid=unknown field=inventory cause=timeout')

    def test_director_report_counts_bundled_search_and_shared_pod_run_once(self):
        import om_seat_report as report
        from om_admin_fam_pod import Native
        from test_seat_report import MockTransport, _pod_row, _run_reply, _term

        run, pid = 'run_b22a26203390', 2715419
        record = self.records.change('director', None, lambda row: row.update(
            run=run, provider_process={'pid': pid, 'start_ticks': '550'}))
        pane = RunWriterNative(record).old
        wt = record['worktree']
        self.registry.register(run, pane['handle'])
        transport = MockTransport(
            terminals=[_term(pane['handle'], pane['incarnationId'], wt, tab_id=pane['tabId'], leaf_id=pane['leafId'])],
            runs={run: _run_reply(run, pane['handle'], gen=record['run_generation'], pane_key='tab-old:leaf-old')},
            objectives_payload={'schema': 'pod-objectives/v1', 'objectives': [
                _pod_row('director-jobs', 'j3w1/os', wt, run, branch='orca/ce-director'),
            ]},
        )
        self.add_fenced_role(record, pid, pane)
        self.add_proc(pid + 1, pid, exe=self.shell_bin, cmdline=['zsh', '-c', 'grep needle README.md'],
                      environ=[], tty=0)
        self.add_proc(pid + 2, pid + 1, exe=self.shell_bin, cmdline=['_'], environ=[], tty=0, session=pid + 1)
        applet = self.add_proc(pid + 3, pid + 2, exe=self.claude, tty=0, session=pid + 1, environ=[], cmdline=[
            'ugrep', '-G', '--ignore-files', '--hidden', '-I', '--encoding=UTF-8', '--exclude-dir=.git',
            'needle', 'README.md',
        ])
        (applet / 'fd/0').symlink_to('/dev/null')
        python = self.root / 'bin' / 'python3'
        python.parent.mkdir()
        python.touch()
        self.add_proc(pid + 4, pid, exe=python, session=pid, environ=[], cmdline=[
            'python3', '-I', '/usr/local/lib/om/bin/om-browser-mcp', '--instance', 'main',
        ])

        def seat_report():
            result = report.build_report(store=self.store, native=Native('os', run=transport),
                                         analyst_status_root=self.root / 'analysts')
            return {row['seat']: row for row in result['seats']}

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            census = rt._scan_owner_processes
            stack.enter_context(patch.object(rt, '_scan_owner_processes', side_effect=lambda **options:
                                            sorted(census(**options), key=lambda entry: entry['row']['pid'])))
            seats = seat_report()
            director = seats['director']
            self.assertEqual((director['status'], director.get('launch_settings')), ('BACK', 'verified'), director)
            self.assertNotIn('coordinator:j3w1/os:director-jobs', seats)
            self.assertEqual(director['jobs'], ['director-jobs'])

            # A non-descendant applet or a transcript holder still blocks admission.
            process_stat = applet / 'stat'
            original_stat = process_stat.read_text()
            process_stat.write_text(original_stat.replace(f' S {pid + 2} ', ' S 100 '))
            self.assertEqual(seat_report()['director']['reason'], 'role_session_live_elsewhere')
            process_stat.write_text(original_stat)
            transcript = applet / 'fd/3'
            transcript.symlink_to(self.root / (self.SESSION + '.jsonl'))
            self.assertEqual(seat_report()['director']['reason'], 'role_session_live_elsewhere')
            transcript.unlink()

            competitor = self.add_fenced_role(record, pid + 5, pane)
            stat_file = competitor / 'stat'
            stat_file.write_text(stat_file.read_text().replace(' S 100 ', f' S {pid} '))
            duplicate = seat_report()['director']
            self.assertEqual((duplicate['status'], duplicate['winner'], duplicate['reason']),
                             ('DUPLICATE', None, 'role_process_duplicate'))

    def test_standing_census_rechecks_a_candidate_that_exits_during_provider_proof(self):
        pid = 222
        record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': pid, 'start_ticks': '550'}))
        self.add_fenced_role(record, pid, RunWriterNative(record).old)
        prove_provider = rt.provider_process

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            for gone in (True, False):
                with self.subTest(gone=gone):
                    candidate = self.add_proc(pid + 1, pid, exe=self.claude, tty=0,
                                              cmdline=['ugrep', 'fixture'], environ=[])

                    def raced(process, *, proc):
                        if process != pid + 1:
                            return prove_provider(process, proc=proc)
                        if gone:
                            shutil.rmtree(candidate)
                        raise FileNotFoundError()

                    with patch.object(rt, 'provider_process', side_effect=raced):
                        if gone:
                            observed = rt.standing_role_process(record)
                            self.assertEqual(record['provider_process'], observed['process'])
                        else:
                            with self.assertRaises(rt.RoleProblem) as held:
                                rt.standing_role_process(record)
                            self.assertEqual('rebind_process_unverified', held.exception.code)
                            self.assertEqual(f'pid={pid + 1} field=threads cause=live_threads',
                                             held.exception.conflict)

    def test_standing_seat_ignores_its_nested_tool_shell_but_refuses_an_unrelated_holder(self):
        record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': 222, 'start_ticks': '550'}))
        native = RunWriterNative(record, live=True)
        output = self.root / self.SESSION / 'tasks' / 'x.output'
        output.parent.mkdir(parents=True)
        output.touch()
        for pid, parent, argv in (
            (223, 222, ['zsh', '-c', 'sudo omctl tasks roles director status']),
            (224, 223, ['sudo', 'omctl', 'tasks', 'roles', 'director', 'status']),
            (225, 224, ['python3', 'omctl', 'tasks', 'roles', 'director', 'status']),
        ):
            entry = self.add_proc(pid, parent, exe=self.shell_bin, cmdline=argv, environ=[], tty=0)
            for fd in ('1', '2'):
                (entry / 'fd' / fd).symlink_to(output)
        provider = self.add_fenced_role(record, 222, native.old)
        cmdline = provider / 'cmdline'
        argv = cmdline.read_bytes()
        self.assertIn(b'"refreshInterval": 10', argv)
        cmdline.write_bytes(argv.replace(b'"refreshInterval": 10', b'"refreshInterval": 1'))
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            observed = rt.standing_role_process(record, proc=self.proc)
            self.assertEqual(observed['process'], record['provider_process'])

            self.add_proc(226, 100, exe=self.shell_bin, cmdline=['zsh', '-c', f'cat {output}'],
                          environ=[], fds=[output], tty=0)
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(record, proc=self.proc)
            self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
            self.assertEqual(held.exception.conflict, f'pid=226 exe={self.shell_bin.name}')

    def test_standing_seat_excludes_its_census_tree_but_keeps_argv_session_claims(self):
        native = RunWriterNative(self.record, live=True)
        self.add_fenced_role(self.record, 222, native.old)
        output = self.root / self.SESSION / 'tasks' / 'x.output'
        output.parent.mkdir(parents=True)
        output.touch()
        self.add_proc(226, 100, exe=self.shell_bin, cmdline=['python3', 'omctl'], environ=[], fds=[output], tty=0)
        helper = self.add_proc(227, 226, exe=self.shell_bin, cmdline=['sh'], environ=[], fds=[output], tty=0)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt.os, 'getpid', return_value=226))
            self.assertEqual(rt.standing_role_process(self.record, proc=self.proc)['process'],
                             {'pid': 222, 'start_ticks': '550'})
            (helper / 'cmdline').write_bytes(b'helper\0--session\0' + self.SESSION.encode() + b'\0')
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'role_session_live_elsewhere')

    def test_claude_lead_census_distinguishes_other_tabs_from_role_claims(self):
        from om_admin_callers import operation_internal, release_seat_admission
        import om_coordinator_launch as launch
        import om_orca_names
        from om_owner_requests import Refused

        self.records.change('director', None, lambda row: row.update(state='parked'))
        place = rt.placement('lead', 'os')
        route = rt.default_route('lead', 'os')
        process = {'pid': 222, 'start_ticks': '550'}
        record = self.records.change('lead', 'os', lambda row: None, create=dict(
            self.record, **{**place, 'requested_route': route, 'effective_route': route,
                            'provider_process': process}))
        native = RunWriterNative(record, live=True)
        codex = self.root / 'codex-package' / 'codex'
        codex.parent.mkdir()
        codex.touch()
        builder_root = self.add_proc(211, 100, exe=self.shell_bin, cmdline=['zsh'], environ=[], tty=51)
        self.add_proc(213, 100, exe=self.shell_bin, cmdline=['zsh'], environ=[], tty=52)
        helper = self.add_proc(221, 211, exe=codex, cmdline=['codex'], cwd=place['worktree'], tty=51, session=211,
                               environ=self.pane_env(handle='term_builder', pane_key='builder:leaf'))
        self.add_fenced_role(record, 222, native.old)
        self.add_proc(223, 213, exe=codex, cmdline=['codex'], cwd=place['worktree'], tty=52, session=213,
                      environ=self.pane_env(handle='term_reviewer', pane_key='reviewer:leaf'))
        self.add_proc(224, 222, exe=self.shell_bin, cmdline=['omctl'], environ=[], cwd=place['worktree'], tty=0)
        admin = types.SimpleNamespace(store=self.store, registered=['os'])
        peer = types.SimpleNamespace(pid=224, check=Mock())
        request = {'v': 1, 'op': 'operation.capabilities',
                   'sender': {'handle': record['terminal'], 'pane': 'tab-old:leaf-old'}}
        who = {'kind': 'orca-question'}
        process_stat, descendant = rt.process_stat, rt.descendant
        panes = {'worktrees': [{'worktreeId': 'theme::' + place['worktree'], 'sessions': [
            {'pid': 211, 'paneKey': 'builder:leaf'},
            {'pid': 213, 'paneKey': 'reviewer:leaf'},
        ]}]}

        with contextlib.ExitStack() as stack:
            for host_patch in self.host_patches():
                stack.enter_context(host_patch)
            stack.enter_context(patch.object(launch, 'codex_runtime_paths', return_value=(codex, codex)))
            native_read = stack.enter_context(patch.object(om_orca_names, 'orca', return_value=panes))
            stack.enter_context(patch.object(rt, 'process_stat', side_effect=lambda pid, *, proc=self.proc,
                                            **kwargs: process_stat(pid, proc=proc, **kwargs)))
            stack.enter_context(patch.object(rt, 'descendant', side_effect=lambda pid, ancestor, *, proc=self.proc:
                                            descendant(pid, ancestor, proc=proc)))
            # Model both clients with different host PTY numbers.
            helper_stat = helper / 'stat'
            original_stat = helper_stat.read_text()
            root_stat = builder_root / 'stat'
            original_root = root_stat.read_text()
            for client, tty in (('laptop-1', 51), ('laptop-2', 34870)):
                with self.subTest(client=client):
                    helper_stat.write_text(original_stat.replace(' 51 ', f' {tty} ', 1))
                    root_stat.write_text(original_root.replace(' 51 ', f' {tty} ', 1))
                    accepted = release_seat_admission(admin, peer=peer)
                    self.assertEqual(accepted['seats'], [{'seat': 'os lead', 'passed': True}])
                    self.assertTrue(operation_internal(admin, request, who, peer)['capabilities'])
                    result = rt.lifecycle('reconcile', 'lead', 'os',
                                          store=self.store, native=native, rebind=True)
                    self.assertEqual(result['code'], 'reconciled_live', result)

            record = self.records.get('lead', 'os')
            for field, claim in (
                ('cmdline', b'codex\0resume\0' + self.SESSION.encode() + b'\0'),
                ('stat', helper_stat.read_text().replace(' 34870 ', ' 42 ', 1).encode()),
                ('environ', b'ORCA_TERMINAL_HANDLE=term_fabricated\0ORCA_PANE_KEY=fabricated:leaf\0'),
                ('environ', b'ORCA_TERMINAL_HANDLE=term_old-role\0ORCA_PANE_KEY=builder:leaf\0'),
                ('environ', b'ORCA_TERMINAL_HANDLE=term_builder\0ORCA_PANE_KEY=tab-old:leaf-old\0'),
                ('environ', (b'ORCA_TERMINAL_HANDLE=term_builder\0ORCA_PANE_KEY=builder:leaf\0'
                             + os.fsencode(rt.ROLE_LAUNCH_NONCE) + b'=nonce\0')),
            ):
                with self.subTest(field=field, claim=claim):
                    path = helper / field
                    saved = path.read_bytes()
                    path.write_bytes(claim)
                    try:
                        with self.assertRaises(rt.RoleProblem) as held:
                            rt.standing_role_process(record, proc=self.proc)
                        self.assertIn(held.exception.code, ('role_session_live_elsewhere', 'role_process_duplicate'))
                        self.assertEqual(held.exception.conflict, 'pid=221 exe=codex')
                    finally:
                        path.write_bytes(saved)

            def changed_environment(*_args, **_kwargs):
                with (helper / 'environ').open('ab') as stream:
                    stream.write(os.fsencode(rt.ROLE_LAUNCH_NONCE) + b'=nonce\0')
                return panes

            with patch.object(native_read, 'side_effect', changed_environment):
                with self.assertRaises(rt.RoleProblem) as held:
                    rt.standing_role_process(record, proc=self.proc)
                self.assertEqual(held.exception.conflict, 'pid=221 exe=codex')
            (helper / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_builder\0ORCA_PANE_KEY=builder:leaf\0')

            descriptor = helper / 'fd/3'
            descriptor.symlink_to(self.root / (self.SESSION + '.jsonl'))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(record, proc=self.proc)
            self.assertEqual(held.exception.conflict, 'pid=221 exe=codex')
            descriptor.unlink()

            self.add_fenced_role(record, 225, native.new)
            with self.assertRaisesRegex(rt.RoleProblem, 'Another live process holds this role') as held:
                rt.standing_role_process(record, proc=self.proc)
            self.assertEqual(held.exception.code, 'role_process_duplicate')
            denied = release_seat_admission(admin, peer=peer)
            self.assertEqual(denied['seats'], [
                {'seat': 'os lead', 'passed': False, 'reason': 'provider_conflict'},
            ])
            with self.assertRaisesRegex(Refused, 'sole live OS provider'):
                operation_internal(admin, request, who, peer)
            result = rt.lifecycle('reconcile', 'lead', 'os',
                                  store=self.store, native=native, rebind=True)
            self.assertEqual(result['code'], 'role_process_duplicate', result)

    def test_release_census_accepts_installer_from_lead_and_keeps_other_claims(self):
        from om_admin_callers import release_seat_admission

        place = rt.placement('lead', 'os')
        route = rt.default_route('lead', 'os')
        self.records.change('director', None, lambda row: row.update(state='parked'))
        record = self.records.change('lead', 'os', lambda row: None, create=dict(
            self.record, **{**place, 'requested_route': route, 'effective_route': route,
                            'provider_process': {'pid': 222, 'start_ticks': '550'}}))
        self.add_fenced_role(record, 222, RunWriterNative(record).old)
        self.add_proc(223, 222, exe=self.shell_bin, cmdline=['sudo', 'omctl', 'host', 'update', 'apply', self.SESSION],
                      environ=[], cwd=place['worktree'], tty=0)
        self.add_proc(224, 223, exe=self.shell_bin, cmdline=['python3', 'omctl'], environ=[], tty=0)
        self.add_proc(225, 224, exe=self.shell_bin, cmdline=['helper', self.SESSION], environ=[], tty=0)
        exiting = self.add_proc(226, 224, exe=self.shell_bin, cmdline=['helper'], environ=[], tty=0)
        read = rt._cmdline_holds_session

        def unreadable(path, *args, **kwargs):
            if path == exiting / 'cmdline':
                raise ValueError('helper command line disappeared while exiting')
            return read(path, *args, **kwargs)

        def exit_helper(_delay):
            stat_path = exiting / 'stat'
            stat_path.write_text(stat_path.read_text().replace('(proc) S', '(proc) Z'))

        admin = types.SimpleNamespace(store=self.store, registered=['os'])
        peer = types.SimpleNamespace(pid=224, check=Mock())
        with contextlib.ExitStack() as stack:
            for host_patch in self.host_patches():
                stack.enter_context(host_patch)
            process_stat = rt.process_stat
            stack.enter_context(patch.object(rt, 'process_stat', side_effect=lambda pid, *, proc=self.proc,
                                            **kwargs: process_stat(pid, proc=proc, **kwargs)))
            stack.enter_context(patch.object(rt, '_cmdline_holds_session', side_effect=unreadable))
            stack.enter_context(patch.object(rt.time, 'sleep', side_effect=exit_helper))
            accepted = release_seat_admission(admin, peer=peer)
            self.assertEqual(accepted['seats'], [{'seat': 'os lead', 'passed': True}])
            transcript = self.root / 'transcript-alias'
            transcript.touch()
            info = transcript.stat()
            inherited_fd = self.proc / '225/fd/9'
            inherited_fd.symlink_to(transcript)
            with patch.object(rt, '_known_session_identities', return_value={(info.st_dev, info.st_ino)}):
                held = release_seat_admission(admin, peer=peer)
            self.assertEqual(held['seats'], [
                {'seat': 'os lead', 'passed': False, 'reason': 'provider_conflict'}])
            inherited_fd.unlink()
            self.add_proc(227, 100, exe=self.shell_bin, cmdline=['helper', self.SESSION], environ=[], tty=0)
            unrelated = release_seat_admission(admin, peer=peer)
            self.assertEqual(unrelated['seats'], [
                {'seat': 'os lead', 'passed': False, 'reason': 'provider_conflict'}])
            (self.proc / '227/cmdline').write_bytes(b'helper\0')
            duplicate = self.add_fenced_role(record, 228, RunWriterNative(record).old)
            stat_path = duplicate / 'stat'
            stat_path.write_text(stat_path.read_text().replace('(proc) S 100 ', '(proc) S 224 ', 1))
            duplicate_result = release_seat_admission(admin, peer=peer)
            self.assertEqual(duplicate_result['seats'], [
                {'seat': 'os lead', 'passed': False, 'reason': 'provider_conflict'}])
        self.assertEqual(self.records.get('lead', 'os'), record)

    def test_release_census_accepts_stdin_only_filters_in_the_installer_shell(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        shell = self.add_proc(223, 222, exe='/usr/bin/sh', cmdline=['sh', '-c', 'install pipeline'], environ=[])
        self.add_proc(224, 223, exe=self.shell_bin, cmdline=['sudo', 'omctl'], environ=[], group=223, session=222)
        self.add_proc(225, 224, exe=self.shell_bin, cmdline=['omctl'], environ=[], tty=0)
        grep = self.add_proc(226, 223, exe='/usr/bin/grep',
                             cmdline=['grep', '-E', self.SESSION], environ=[], group=223, session=222)
        cut = self.add_proc(227, 223, exe='/usr/bin/cut', cmdline=['cut', '-c1-150'],
                            environ=[], group=223, session=222)
        (grep / 'fd/0').symlink_to('pipe:[140]')
        (grep / 'fd/1').symlink_to('pipe:[141]')
        (cut / 'fd/0').symlink_to('pipe:[141]')
        output = self.root / self.SESSION / 'tasks' / 'x.output'
        (cut / 'fd/1').symlink_to(output)
        installer = {'pid': 225, 'start_ticks': '550', 'output_pipe': [1, 140]}

        writable_endpoints = {grep / 'fd/1'}

        def pipe_identity(path, *, writable):
            target = os.readlink(path)
            if target.startswith('pipe:[') and (path in writable_endpoints) == writable:
                return [1, int(target[6:-1])]
            return None

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch('om_owner_requests.output_pipe_identity', side_effect=pipe_identity))
            observed = rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            self.assertEqual(observed['process'], {'pid': 222, 'start_ticks': '550'})
            filter_proof = rt._installer_output_filter

            def late_transcript(entry, *args, **kwargs):
                accepted = filter_proof(entry, *args, **kwargs)
                if accepted and entry['row']['pid'] == 226:
                    (grep / 'fd/9').symlink_to(self.root / (self.SESSION + '.jsonl'))
                return accepted

            with patch.object(rt, '_installer_output_filter', side_effect=late_transcript):
                with self.assertRaises(rt.RoleProblem) as held:
                    rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            self.assertEqual(held.exception.conflict, 'pid=226 exe=other')
            (grep / 'fd/9').unlink()
            with self.assertRaises(rt.RoleProblem):
                rt.standing_role_process(self.record, proc=self.proc)
            for filename, replacement in (
                ('stat', (grep / 'stat').read_text().replace('S 223 223 222 ', 'S 223 999 222 ').encode()),
                ('cmdline', (grep / 'cmdline').read_bytes() + os.fsencode(output) + b'\0'),
            ):
                with self.subTest(filename=filename):
                    path = grep / filename
                    initial = path.read_bytes()
                    path.write_bytes(replacement)
                    with self.assertRaises(rt.RoleProblem) as held:
                        rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
                    self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
                    path.write_bytes(initial)
            (grep / 'fd/0').unlink()
            (grep / 'fd/0').symlink_to('pipe:[999]')
            with self.assertRaises(rt.RoleProblem):
                rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            (grep / 'fd/0').unlink()
            (grep / 'fd/0').symlink_to('pipe:[140]')
            (cut / 'fd/9').symlink_to(self.root / (self.SESSION + '.jsonl'))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            self.assertEqual(held.exception.conflict, 'pid=227 exe=other')
            (cut / 'fd/9').unlink()
            (shell / 'exe').unlink()
            (shell / 'exe').symlink_to('/usr/bin/cat')
            with self.assertRaises(rt.RoleProblem):
                rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            (shell / 'exe').unlink()
            (shell / 'exe').symlink_to('/usr/bin/sh')
            (grep / 'fd/0').unlink()
            (grep / 'fd/0').symlink_to(output)
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
            (grep / 'fd/0').unlink()
            (grep / 'fd/0').symlink_to('pipe:[140]')
            (grep / 'cmdline').write_bytes(b'grep\0-E\0Seat admission\0')
            (grep / 'cwd').unlink()
            (grep / 'cwd').symlink_to(self.root)
            decisions = []

            def record_proof(entry, entries, *args, **kwargs):
                allowed = filter_proof(entry, entries, *args, **kwargs)
                if entry['row']['pid'] == 227:
                    upstream = next(candidate for candidate in entries if candidate['row']['pid'] == 226)
                    self.assertIsNone(upstream['exe_id'])
                    decisions.append(allowed)
                return allowed

            with patch.object(rt, '_installer_output_filter', side_effect=record_proof):
                rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
                writable_endpoints.clear()
                rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
            self.assertEqual(decisions, [True, False])
            writable_endpoints.add(grep / 'fd/1')

            descriptors = rt._session_descriptor_claim
            transcript_fd = grep / 'fd/9'
            executable = grep / 'exe'
            for transition in ('new_transcript', 'exec'):
                with self.subTest(upstream_transition=transition):
                    observations = []

                    def transition_during_proof(path, *args, **kwargs):
                        if path != grep:
                            return descriptors(path, *args, **kwargs)
                        observations.append(path)
                        final = len(observations) == 2
                        if final and transition == 'new_transcript':
                            transcript_fd.symlink_to(self.root / (self.SESSION + '.jsonl'))
                        result = descriptors(path, *args, **kwargs)
                        if final and transition == 'exec':
                            executable.unlink()
                            executable.symlink_to(self.claude)
                        return result

                    with patch.object(rt, '_session_descriptor_claim', side_effect=transition_during_proof):
                        with self.assertRaises(rt.RoleProblem) as held:
                            rt.standing_role_process(self.record, proc=self.proc, installer_process=installer)
                    self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
                    self.assertEqual(held.exception.conflict.split()[0], 'pid=226')
                    transcript_fd.unlink(missing_ok=True)
                    executable.unlink()
                    executable.symlink_to('/usr/bin/grep')

    def test_release_census_proves_claude_ugrep_behind_the_seats_zsh_wrapper(self):
        system_bin = pathlib.Path('/usr/bin')
        fixture_bin = self.root / 'bin'
        fixture_bin.mkdir()
        binaries = {system_bin / name: fixture_bin / name for name in ('sh', 'bash', 'zsh', 'grep', 'cut')}
        for executable in binaries.values():
            executable.touch()
        zsh = binaries[system_bin / 'zsh']
        sh = binaries[system_bin / 'sh']
        cut_bin = binaries[system_bin / 'cut']
        orca_exe = self.proc / '100/exe'
        orca_exe.unlink()
        orca_exe.symlink_to(sh)
        host_stat = pathlib.Path.stat

        def fixture_stat(path, *args, **kwargs):
            return host_stat(binaries.get(path, path), *args, **kwargs)

        process = {'pid': 222, 'start_ticks': '550'}
        record = self.records.change('director', None, lambda row: row.update(provider_process=process))
        provider = self.add_fenced_role(record, 222, RunWriterNative(record).old)
        self.add_proc(223, 222, exe=zsh, cmdline=['zsh', '-c', 'install pipeline'], environ=[])
        self.add_proc(224, 223, exe=sh, cmdline=['sudo', 'omctl'], environ=[], group=223, session=222)
        self.add_proc(225, 224, exe=sh, cmdline=['omctl'], environ=[], tty=0)
        outer = self.add_proc(229, 223, exe=zsh, cmdline=['zsh', '-c', 'grep function'], environ=[],
                              group=223, session=222, children=b'226 ')
        wrapper = self.add_proc(226, 229, exe=zsh, cmdline=['zsh'], environ=[],
                                group=223, session=222, children=b'228')
        cut = self.add_proc(227, 223, exe=cut_bin, cmdline=['cut', '-c1-140'], environ=[],
                            group=223, session=222)
        applet = self.add_proc(228, 226, exe=self.claude, environ=[], group=223, session=222, cmdline=[
            'ugrep', '-G', '--ignore-files', '--hidden', '-I', '--encoding=UTF-8', '--exclude-dir=.git',
            '--exclude-dir=.svn', '--exclude-dir=.hg', '--exclude-dir=.bzr', '--exclude-dir=.jj',
            '--exclude-dir=.sl', '-E', 'Seat admission|Update complete|Controller restart PENDING|REFUSED',
        ])
        pipes = {outer / 'fd/0': (140, False), outer / 'fd/1': (141, True),
                 wrapper / 'fd/0': (140, False), wrapper / 'fd/1': (141, True),
                 applet / 'fd/0': (140, False), applet / 'fd/1': (141, True), cut / 'fd/0': (141, False)}
        output = self.root / self.SESSION / 'tasks' / 'x.output'
        (cut / 'fd/1').symlink_to(output)
        installer = {'pid': 225, 'start_ticks': '550', 'output_pipe': [1, 140]}

        def pipe_identity(path, *, writable):
            identity = pipes.get(path)
            return [1, identity[0]] if identity and identity[1] == writable else None

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(pathlib.Path, 'stat', fixture_stat))
            stack.enter_context(patch('om_owner_requests.output_pipe_identity', side_effect=pipe_identity))
            self.assertEqual(rt.standing_role_process(record, proc=self.proc, installer_process=installer)['process'],
                             process)
            with self.assertRaises(rt.RoleProblem):
                rt.standing_role_process(record, proc=self.proc)

            argv = applet / 'cmdline'
            initial = argv.read_bytes()
            other_version = self.claude.with_name('another-claude-version')
            other_version.touch()
            original_proof = rt._installer_output_filter
            cut_proofs = []

            def record_cut_proof(entry, *args, **kwargs):
                allowed = original_proof(entry, *args, **kwargs)
                if entry['row']['pid'] == 227:
                    cut_proofs.append(allowed)
                return allowed

            with patch.object(rt, '_installer_output_filter', side_effect=record_cut_proof):
                rt.standing_role_process(record, proc=self.proc, installer_process=installer)
                pipes[cut / 'fd/0'] = (999, False)
                rt.standing_role_process(record, proc=self.proc, installer_process=installer)
            pipes[cut / 'fd/0'] = (141, False)
            self.assertEqual(cut_proofs, [True, False])

            def provider_exec_after_applet(entry, *args, **kwargs):
                allowed = original_proof(entry, *args, **kwargs)
                if allowed and entry['row']['pid'] == 228:
                    (provider / 'exe').unlink()
                    (provider / 'exe').symlink_to(other_version)
                return allowed

            with patch.object(rt, '_installer_output_filter', side_effect=provider_exec_after_applet):
                with self.assertRaises(rt.RoleProblem) as held:
                    rt.standing_role_process(record, proc=self.proc, installer_process=installer)
            self.assertEqual(held.exception.conflict.split()[0], 'pid=222')
            (provider / 'exe').unlink()
            (provider / 'exe').symlink_to(self.claude)

            for fd in ('0', '1'):
                with self.subTest(changed_inner_descriptor=fd):
                    inner_fd, outer_fd = wrapper / 'fd' / fd, outer / 'fd' / fd
                    original = pipes[outer_fd]
                    fake = (999, original[1])
                    pipes[outer_fd] = fake
                    seen = []

                    def changing_descriptor(path, *, writable):
                        if path == inner_fd:
                            seen.append(path)
                            if len(seen) % 2 == 0:
                                return [1, fake[0]]
                        return pipe_identity(path, writable=writable)

                    with patch('om_owner_requests.output_pipe_identity', side_effect=changing_descriptor):
                        with self.assertRaises(rt.RoleProblem) as held:
                            rt.standing_role_process(record, proc=self.proc, installer_process=installer)
                    self.assertEqual(held.exception.conflict.split()[0], 'pid=228')
                    pipes[outer_fd] = original

            original_classifier = rt._installed_stdin_filter
            outer_input = outer / 'fd/0'

            def change_after_initial_pair(entry, *args, **kwargs):
                if entry['row']['pid'] != 228:
                    return original_proof(entry, *args, **kwargs)
                samples = []

                def wrapped_classifier(*classifier_args, **classifier_kwargs):
                    result = original_classifier(*classifier_args, **classifier_kwargs)
                    samples.append(result)
                    if len(samples) == 2:
                        pipes[outer_input] = (999, False)
                    return result

                with patch.object(rt, '_installed_stdin_filter', side_effect=wrapped_classifier):
                    return original_proof(entry, *args, **kwargs)

            with patch.object(rt, '_installer_output_filter', side_effect=change_after_initial_pair):
                with self.assertRaises(rt.RoleProblem) as held:
                    rt.standing_role_process(record, proc=self.proc, installer_process=installer)
            self.assertEqual(held.exception.conflict.split()[0], 'pid=228')
            pipes[outer_input] = (140, False)

            for bad_claim in ('foreign_pipe', 'filenames', 'untrusted_wrapper', 'additional_child',
                              'outer_wrong_pipe', 'outer_additional_child', 'transcript',
                              'different_provider_executable'):
                with self.subTest(bad_claim=bad_claim):
                    if bad_claim == 'foreign_pipe':
                        pipes[applet / 'fd/0'] = (999, False)
                    if bad_claim == 'filenames':
                        argv.write_bytes(initial + b'input.txt\0')
                    if bad_claim == 'untrusted_wrapper':
                        (wrapper / 'exe').unlink()
                        (wrapper / 'exe').symlink_to(sh)
                    if bad_claim == 'additional_child':
                        (wrapper / 'task/226/children').write_bytes(b'228 999')
                    if bad_claim == 'outer_wrong_pipe':
                        pipes[outer / 'fd/1'] = (999, True)
                    if bad_claim == 'outer_additional_child':
                        (outer / 'task/229/children').write_bytes(b'226 999')
                    if bad_claim == 'transcript':
                        (applet / 'fd/8').symlink_to(self.root / (self.SESSION + '.jsonl'))
                    if bad_claim == 'different_provider_executable':
                        (applet / 'exe').unlink()
                        (applet / 'exe').symlink_to(other_version)
                    with self.assertRaises(rt.RoleProblem) as held:
                        rt.standing_role_process(record, proc=self.proc, installer_process=installer)
                    self.assertEqual(held.exception.conflict.split()[0], 'pid=228')
                    pipes[applet / 'fd/0'] = (140, False)
                    argv.write_bytes(initial)
                    (wrapper / 'exe').unlink()
                    (wrapper / 'exe').symlink_to(zsh)
                    (wrapper / 'task/226/children').write_bytes(b'228')
                    pipes[outer / 'fd/1'] = (141, True)
                    (outer / 'task/229/children').write_bytes(b'226 ')
                    (applet / 'fd/8').unlink(missing_ok=True)
                    (applet / 'exe').unlink()
                    (applet / 'exe').symlink_to(self.claude)

            applet_stat = applet / 'stat'
            applet_stat.write_text(applet_stat.read_text().replace('S 226 223 ', 'S 223 223 ', 1))
            self.assertEqual(rt.standing_role_process(record, proc=self.proc, installer_process=installer)['process'],
                             process)
            del pipes[applet / 'fd/1']
            (applet / 'fd/1').symlink_to(output)
            self.assertEqual(rt.standing_role_process(record, proc=self.proc, installer_process=installer)['process'],
                             process)

    def test_claude_ugrep_proof_requires_only_stdin_options_and_one_pattern(self):
        options = ['ugrep', '-G', '--ignore-files', '--hidden', '--encoding=UTF-8', '--exclude-dir=.git']
        for safe in ([], ['-I'], ['--color=auto'], ['--line-buffered'], ['--no-config'], ['--exclude-dir=vendor']):
            with self.subTest(safe=safe):
                self.assertTrue(rt._claude_ugrep_arguments([*options, '-E', *safe, 'Seat admission']))
        for unsafe in (['-f', 'patterns'], ['--config=options'], ['--filter=command'],
                       ['--recursive'], ['--exclude-dir', 'vendor'], ['--', 'file', 'second']):
            with self.subTest(unsafe=unsafe):
                self.assertFalse(rt._claude_ugrep_arguments([*options, '-E', *unsafe, 'Seat admission']))

    def test_release_census_holds_when_exiting_installer_leader_has_live_threads(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        self.add_proc(224, 222, exe=self.shell_bin, cmdline=['omctl'], environ=[], tty=0)
        helper = self.add_proc(226, 224, exe=self.shell_bin, cmdline=['helper'], environ=[], tty=0, threads=2)
        read = rt._cmdline_holds_session

        def unreadable(path, *args, **kwargs):
            if path == helper / 'cmdline':
                raise ValueError('fixture exiting leader has no argv')
            return read(path, *args, **kwargs)

        def leader_exits(_delay):
            stat_path = helper / 'stat'
            stat_path.write_text(stat_path.read_text().replace('(proc) S', '(proc) Z'))
            worker = helper / 'task' / '227'
            worker.mkdir(exist_ok=True)

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_cmdline_holds_session', side_effect=unreadable))
            stack.enter_context(patch.object(rt.time, 'sleep', side_effect=leader_exits))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc,
                                         installer_process={'pid': 224, 'start_ticks': '550'})
        self.assertEqual(held.exception.code, 'rebind_process_unverified')
        self.assertEqual(held.exception.conflict, 'pid=226 field=threads cause=live_threads')

    def test_standing_census_rechecks_unreadable_argv_with_exact_exit_proof(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        helper = self.add_proc(226, 100, exe=self.shell_bin, cmdline=['short-lived'], environ=[], tty=0)
        read = rt._cmdline_holds_session
        stat_path = helper / 'stat'
        live_stat = stat_path.read_text()
        process = {'pid': 222, 'start_ticks': '550'}

        def unreadable(path, *args, **kwargs):
            if path == helper / 'cmdline':
                raise ValueError('fixture argv disappeared while exiting')
            return read(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_cmdline_holds_session', side_effect=unreadable))
            for exit_case, cause in (
                ('same_instance', None),
                ('recycled_pid', 'identity_changed'),
                ('live_threads', 'live_threads'),
                ('still_running', 'unreadable'),
            ):
                with self.subTest(exit_case=exit_case):
                    stat_path.write_text(live_stat)

                    def transition(_delay):
                        if exit_case == 'still_running':
                            return
                        fields = live_stat.split()
                        fields[2] = 'Z'
                        if exit_case == 'recycled_pid':
                            fields[-1] = '551'
                        if exit_case == 'live_threads':
                            fields[-3] = '2'
                            (helper / 'task' / '227').mkdir(exist_ok=True)
                        stat_path.write_text(' '.join(fields))

                    with patch.object(rt.time, 'sleep', side_effect=transition):
                        if cause is None:
                            observed = rt.standing_role_process(self.record, proc=self.proc)
                            self.assertEqual(observed['process'], process)
                        else:
                            with self.assertRaises(rt.RoleProblem) as held:
                                rt.standing_role_process(self.record, proc=self.proc)
                            self.assertEqual(held.exception.code, 'rebind_process_unverified')
                            self.assertTrue(held.exception.conflict.endswith('cause=' + cause))

    def test_release_preserves_the_provider_pin_when_census_cannot_read_live_argv(self):
        from om_admin_callers import release_seat_admission

        process = {'pid': 222, 'start_ticks': '550'}
        record = self.records.change('director', None, lambda row: row.update(provider_process=process))
        self.add_fenced_role(record, 222, RunWriterNative(record).old)
        other = self.add_proc(226, 100, exe=self.shell_bin, cmdline=['short-lived'], environ=[], tty=0)
        read = rt._cmdline_holds_session

        def unreadable(path, *args, **kwargs):
            if path == other / 'cmdline':
                raise ValueError('live process argv is unavailable')
            return read(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_cmdline_holds_session', side_effect=unreadable))
            result = release_seat_admission(types.SimpleNamespace(store=self.store))
        self.assertEqual(result['seats'], [
            {'seat': 'Director', 'passed': False, 'reason': 'process_argv_unreadable'}])
        self.assertEqual(self.records.get('director', None)['provider_process'], process)

    def test_argv_retry_holds_when_the_live_owner_proc_directory_changes_uid(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        helper = self.add_proc(226, 100, exe=self.shell_bin, cmdline=['short-lived'], environ=[], tty=0)
        cmdline = rt._cmdline_holds_session
        live_process = rt._rebind_live_process
        rechecked = []

        def unreadable(path, *args, **kwargs):
            if path == helper / 'cmdline':
                raise ValueError('live owner argv cannot be read')
            return cmdline(path, *args, **kwargs)

        def changed_proc_owner(pid, **kwargs):
            row = live_process(pid, **kwargs)
            if pid == 226 and row:
                rechecked.append(row)
                return {**row, 'uid': os.geteuid() + 1}
            return row

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_cmdline_holds_session', side_effect=unreadable))
            stack.enter_context(patch.object(rt, '_rebind_live_process', side_effect=changed_proc_owner))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc)
        self.assertTrue(rechecked)
        self.assertEqual(held.exception.code, 'rebind_process_unverified')
        self.assertEqual(held.exception.conflict, 'pid=226 comm=unknown unit=orca-serve.service field=argv cause=unreadable')

    def test_census_exit_proof_rejects_pid_reuse_during_task_listing(self):
        from om_admin_fam_pod import LauncherScan

        process = self.add_proc(226, 100, exe=self.shell_bin, cmdline=[], environ=[], state='Z')
        raw = (process / 'stat').read_text()
        iterdir = pathlib.Path.iterdir

        def recycled(path):
            if path == process / 'task':
                replacement = raw.replace('(proc) Z', '(proc) S').rsplit(' ', 1)[0] + ' 551'
                (process / 'stat').write_text(replacement)
            return iterdir(path)

        with patch.object(pathlib.Path, 'iterdir', recycled):
            with self.assertRaises(rt.RecordError):
                rt._verify_census_exit(226, '550', proc=self.proc, budget=LauncherScan())

    def test_release_census_holds_if_classified_installer_helper_execs_a_provider(self):
        native = RunWriterNative(self.record)
        self.add_fenced_role(self.record, 222, native.old)
        self.add_proc(224, 222, exe=self.shell_bin, cmdline=['omctl'], environ=[], tty=0)
        helper = self.add_proc(225, 224, exe=self.shell_bin, cmdline=['helper', self.SESSION], environ=[], tty=0)
        lineage = rt._installer_lineage

        def exec_provider(process, installer, **kwargs):
            result = lineage(process, installer, **kwargs)
            if result and process['pid'] == 225:
                exe = helper / 'exe'
                exe.unlink()
                exe.symlink_to(self.claude)
                (helper / 'cmdline').write_bytes(b'\0'.join(map(os.fsencode, rt.provider_argv(self.record))) + b'\0')
            return result

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_installer_lineage', side_effect=exec_provider))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc,
                                         installer_process={'pid': 224, 'start_ticks': '550'})
        self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
        self.assertEqual(held.exception.conflict, 'pid=225 exe=claude')

    def test_release_census_holds_if_installer_helper_execs_during_final_descriptor_read(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        self.add_proc(224, 222, exe=self.shell_bin, cmdline=['omctl'], environ=[], tty=0)
        helper = self.add_proc(225, 224, exe=self.shell_bin, cmdline=['helper', self.SESSION], environ=[], tty=0)
        descriptors = rt._session_descriptor_claim
        observations = []

        def exec_after_initial_census(path, *args, **kwargs):
            result = descriptors(path, *args, **kwargs)
            if path == helper:
                observations.append(path)
                if len(observations) == 2:
                    executable = helper / 'exe'
                    executable.unlink()
                    executable.symlink_to(self.claude)
            return result

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_session_descriptor_claim', side_effect=exec_after_initial_census))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc,
                                         installer_process={'pid': 224, 'start_ticks': '550'})
        self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
        self.assertEqual(held.exception.conflict, 'pid=225 exe=claude')

    def test_348_unreadable_owner_process_refusal_names_comm_and_unit_within_broker_limit(self):
        import om_hermes_broker as broker

        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        denied = self.add_proc(231, 1, exe=self.shell_bin, cmdline=['sandbox'], environ=[], tty=0)
        (denied / 'comm').write_text('chromium-sandbo\n')
        (denied / 'cgroup').write_text('0::/system.slice/orca-serve.service\n')
        real_readlink = os.readlink

        def deny_cwd(path, *args, **kwargs):
            if str(path) == str(denied / 'cwd'):
                raise PermissionError(13, 'Permission denied', str(path))
            return real_readlink(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt.time, 'sleep'))
            stack.enter_context(patch.object(os, 'readlink', side_effect=deny_cwd))
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertEqual(
                held.exception.conflict,
                'pid=231 comm=chromium-sandbo unit=orca-serve.service field=cwd cause=permission_denied',
            )

            # comm with spaces, "=" and newline is sanitized to [A-Za-z0-9._-]{1,15}
            (denied / 'comm').write_text('bad name=x\nmore\n')
            with self.assertRaises(rt.RoleProblem) as held_bad:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(
                held_bad.exception.conflict,
                'pid=231 comm=bad_name_x_more unit=orca-serve.service field=cwd cause=permission_denied',
            )

            # Unreadable/missing comm and cgroup fall back to unknown and keep the same refusal
            (denied / 'comm').unlink()
            (denied / 'cgroup').unlink()
            with self.assertRaises(rt.RoleProblem) as held_unk:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(
                held_unk.exception.conflict,
                'pid=231 comm=unknown unit=unknown field=cwd cause=permission_denied',
            )

        # STANDING_CENSUS_DETAIL still accepts old format without comm/unit, and STANDING_CENSUS_TIMEOUT is unchanged
        self.assertIsNotNone(rt.STANDING_CENSUS_DETAIL.fullmatch('pid=231 field=cwd cause=permission_denied'))
        self.assertEqual(rt.STANDING_CENSUS_TIMEOUT, 'pid=unknown field=inventory cause=timeout')

        # Longest possible 128-byte line passes through om_hermes_broker (triggers second look and preserves conflict)
        max_detail = 'pid=9999999999 comm=123456789012345 unit=12345678901234567890 field=inventory cause=permission_denied'
        max_stdout = f'rebind_process_unverified {max_detail}\n'.encode('ascii')
        self.assertEqual(len(max_stdout), 128)
        self.assertIsNotNone(rt.STANDING_CENSUS_DETAIL.fullmatch(max_detail))
        manager = {'pid': 730, 'start_ticks': '65'}
        proof = {'process': {'pid': 600, 'start_ticks': '62'}, 'pane_key': 'tab:leaf'}
        with (patch.object(rt, 'settled_standing_role', return_value=True),
              patch.object(broker, '_standing_user_manager', side_effect=[None, manager]),
              patch.object(broker, '_standing_ssh_sessions', side_effect=[{}, {}]),
              patch.object(broker, '_role_provider_observation', side_effect=[
                  (1, max_stdout, b''),
                  (0, json.dumps(proof).encode(), b''),
              ]) as observe):
            self.assertEqual(broker.standing_role_read({}, timeout=4), proof)
            self.assertEqual(observe.call_count, 2)
        with (patch.object(rt, 'settled_standing_role', return_value=True),
              patch.object(broker, '_standing_user_manager', side_effect=[manager, manager]),
              patch.object(broker, '_standing_ssh_sessions', side_effect=[{}, {}]),
              patch.object(broker, '_role_provider_observation', return_value=(1, max_stdout, b''))):
            with self.assertRaises(broker.Refusal) as br:
                broker.standing_role_read({}, timeout=4)
            self.assertEqual(br.exception.conflict, max_detail)

    def test_348_diagnostic_deadline_keeps_census_detail_and_outer_timeout(self):
        import om_admin_fam_pod as pod_fam

        denied = self.add_proc(231, 1, exe=self.shell_bin, cmdline=['helper'], environ=[], tty=0)
        (denied / 'comm').write_text('helper\n')
        readlink, read_text = os.readlink, pathlib.Path.read_text
        read_proc = rt._read_bounded_proc_text

        def deny_cwd(path, *args, **kwargs):
            if path == denied / 'cwd':
                raise PermissionError('denied')
            return readlink(path, *args, **kwargs)

        def read_comm(path, *args, **kwargs):
            nonlocal diagnosing, now
            text = read_text(path, *args, **kwargs)
            if path == denied / 'comm':
                diagnosing = True
                if field == 'comm':
                    now = budget.deadline
            return text

        def read_group(path, *args, **kwargs):
            nonlocal now
            text = read_proc(path, *args, **kwargs)
            if diagnosing and field == 'cgroup' and path == denied / 'cgroup':
                now = budget.deadline
            return text

        for field in ('comm', 'cgroup'):
            for outer in (False, True):
                with self.subTest(field=field, outer=outer), contextlib.ExitStack() as stack:
                    now, diagnosing = 0.0, False
                    budget = pod_fam.LauncherScan(clock=lambda: now)
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(pod_fam, 'LauncherScan', return_value=budget))
                    stack.enter_context(patch.object(os, 'readlink', side_effect=deny_cwd))
                    stack.enter_context(patch.object(pathlib.Path, 'read_text', read_comm))
                    stack.enter_context(patch.object(rt, '_read_bounded_proc_text', side_effect=read_group))
                    if outer:
                        with self.assertRaises(rt.RoleProblem) as held:
                            rt.standing_role_process(self.record, proc=self.proc)
                        self.assertEqual((held.exception.code, held.exception.conflict),
                                         ('rebind_process_unverified', rt.STANDING_CENSUS_TIMEOUT))
                    else:
                        with self.assertRaises(rt.RecordError) as error:
                            rt._scan_owner_processes(proc=self.proc, budget=budget, session=self.SESSION,
                                                     session_identities=set())
                        self.assertEqual(error.exception.census,
                                         'pid=231 comm=unknown unit=unknown field=cwd cause=permission_denied')
                    self.assertEqual(now, budget.deadline)

    def test_348_refusal_drops_names_when_process_disappears_or_pid_is_reused_during_read(self):
        from om_admin_fam_pod import LauncherScan

        denied = self.add_proc(231, 1, exe=self.shell_bin, cmdline=['helper'], environ=[], tty=0)
        original = (denied / 'stat').read_text()
        read_text = pathlib.Path.read_text
        readlink = os.readlink

        def deny_cwd(path, *args, **kwargs):
            if path == denied / 'cwd':
                raise PermissionError('denied')
            return readlink(path, *args, **kwargs)

        def change_process(path, *args, **kwargs):
            if path == denied / 'comm':
                if gone:
                    (denied / 'stat').unlink()
                    raise FileNotFoundError()
                (denied / 'stat').write_text(original.rsplit(' ', 1)[0] + ' 551')
                return 'replacement\n'
            return read_text(path, *args, **kwargs)

        for gone in (True, False):
            (denied / 'stat').write_text(original)
            with self.subTest(gone=gone):
                with (patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
                      patch.object(os, 'readlink', side_effect=deny_cwd),
                      patch.object(pathlib.Path, 'read_text', change_process),
                      self.assertRaises(rt.RecordError) as held):
                    rt._scan_owner_processes(proc=self.proc, budget=LauncherScan(), session=self.SESSION,
                                             session_identities=set())
                self.assertEqual(held.exception.census,
                                 'pid=231 comm=unknown unit=unknown field=cwd cause=permission_denied')

    def test_348_bare_transcript_requires_exact_own_filename_and_descent(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        name = self.SESSION + '.jsonl'
        other = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee.jsonl'
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            helper = self.add_proc(225, 222, exe=self.shell_bin, cmdline=['zsh', name], environ=[], tty=0)
            with self.subTest(case='own basename'):
                self.assertEqual(rt.standing_role_process(self.record, proc=self.proc)['process']['pid'], 222)

            # The scanner found our ID, but the helper may change argv before the executable and path recheck.
            original = rt._standing_path_reference

            def changed_session(entry, session, *, budget):
                (helper / 'cmdline').write_bytes(b'zsh\0' + os.fsencode(other) + b'\0')
                return original(entry, session, budget=budget)

            with self.subTest(case='different session at recheck'), \
                    patch.object(rt, '_standing_path_reference', changed_session):
                with self.assertRaises(rt.RoleProblem) as held:
                    rt.standing_role_process(self.record, proc=self.proc)
                self.assertEqual(held.exception.code, 'role_session_live_elsewhere')

            for word in ('prefix-' + name, name + '.bak', name + ' ' + other):
                with self.subTest(word=word):
                    (helper / 'cmdline').write_bytes(b'zsh\0' + os.fsencode(word) + b'\0')
                    with self.assertRaises(rt.RoleProblem) as held:
                        rt.standing_role_process(self.record, proc=self.proc)
                    self.assertEqual(held.exception.code, 'role_session_live_elsewhere')

            shutil.rmtree(helper)
            self.add_proc(226, 1, exe=self.shell_bin, cmdline=['zsh', name], environ=[], tty=0)
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'role_session_live_elsewhere')
            self.assertEqual(held.exception.conflict, f'pid=226 exe={self.shell_bin.name}')

    def test_348_standing_path_reference_allows_own_shell_jsonl_and_refuses_suffix_outside_or_second_agent(self):
        jsonl_arg = f'/home/j3w1/.claude/projects/x/{self.SESSION}.jsonl'

        # 1. Seat's own descendant shell reading SESSION-ID.jsonl -> allowed
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        helper = self.add_proc(225, 222, exe=self.shell_bin, cmdline=['zsh', jsonl_arg], environ=[], tty=0)
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            self.assertEqual(rt.standing_role_process(self.record, proc=self.proc)['process']['pid'], 222)

            # 2. Trailing suffix (/ID.jsonl.sh) -> still refused
            (helper / 'cmdline').write_bytes(b'\0'.join(map(os.fsencode, ['zsh', jsonl_arg + '.sh'])) + b'\0')
            with self.assertRaises(rt.RoleProblem) as held_suffix:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held_suffix.exception.code, 'role_session_live_elsewhere')

            # Only the exact extension at the end of the argument qualifies.
            for word in (jsonl_arg.removesuffix('.jsonl') + '.JSONL', jsonl_arg + '\n',
                         f'cat {jsonl_arg} {self.SESSION}'):
                with self.subTest(word=word):
                    (helper / 'cmdline').write_bytes(b'zsh\0' + os.fsencode(word) + b'\0')
                    with self.assertRaises(rt.RoleProblem) as refused:
                        rt.standing_role_process(self.record, proc=self.proc)
                    self.assertEqual(refused.exception.code, 'role_session_live_elsewhere')

            # 3. Shell outside the seat's descent with the exact SESSION-ID.jsonl -> still refused
            shutil.rmtree(helper)
            outside = self.add_proc(226, 1, exe=self.shell_bin, cmdline=['zsh', jsonl_arg], environ=[], tty=0)
            with self.assertRaises(rt.RoleProblem) as held_out:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held_out.exception.code, 'role_session_live_elsewhere')

            # 4. Second agent on the same session -> still refused
            shutil.rmtree(outside)
            self.add_proc(227, 1, exe=self.claude, cmdline=rt.provider_argv(self.record), environ=[], tty=0)
            iterdir = pathlib.Path.iterdir
            for first_pid, expected in ((222, 'role_process_duplicate'), (227, 'role_session_live_elsewhere')):
                with self.subTest(first_pid=first_pid):
                    def order_inventory(path):
                        entries = iterdir(path)
                        return iter(sorted(entries, reverse=first_pid == 227)) if path == self.proc else entries

                    with patch.object(pathlib.Path, 'iterdir', order_inventory), self.assertRaises(rt.RoleProblem) as held_agent:
                        rt.standing_role_process(self.record, proc=self.proc)
                    self.assertEqual(held_agent.exception.code, expected)
                    self.assertEqual(held_agent.exception.conflict, 'pid=227 exe=claude')

    def test_lead_reconcile_uses_bounded_observer_when_restricted_census_cannot_read_cwd(self):
        import fcntl
        import om_hermes_broker as broker

        place = rt.placement('lead', 'pod')
        route = rt.default_route('lead', 'pod')
        record = self.records.change('lead', 'pod', lambda row: None, create=dict(
            self.record, **{**place, 'requested_route': route, 'effective_route': route,
                            'pane_key': 'tab-old:leaf-old',
                            'provider_process': {'pid': 211, 'start_ticks': '450'}}))
        native = RunWriterNative(record, live=True)
        self.add_fenced_role(record, 222, native.old)
        unrelated = self.add_proc(230, 100, exe=self.shell_bin, cmdline=['browser-display'],
                                  environ=[], cwd=self.root, tty=0)
        readlink, reconcile = os.readlink, rt._reconcile_fenced_role
        in_owner_observer = False

        def restricted_readlink(path, *args, **kwargs):
            if path == unrelated / 'cwd' and not in_owner_observer:
                raise PermissionError('fixture restricted browser cwd')
            return readlink(path, *args, **kwargs)

        def observe(_argv, stdin, timeout):
            nonlocal in_owner_observer
            with self.store.lock_path.open('rb') as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            row = json.loads(stdin)
            self.assertEqual((row['terminal'], row['pane_key']), (record['terminal'], record['pane_key']))
            in_owner_observer = True
            try:
                found = rt.standing_role_process(row, proc=self.proc, deadline=time.monotonic() + timeout)
            finally:
                in_owner_observer = False
            return 0, json.dumps({key: found[key] for key in ('process', 'pane_key', 'handle')}).encode(), b''

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(os, 'readlink', side_effect=restricted_readlink))
            stack.enter_context(patch.object(broker, '_standing_user_manager', return_value=None))
            stack.enter_context(patch.object(broker, '_standing_ssh_sessions', return_value={}))
            observer = stack.enter_context(patch.object(broker, '_role_provider_observation', side_effect=observe))
            stack.enter_context(patch.object(rt, '_reconcile_fenced_role', side_effect=lambda *args, **kwargs:
                                            reconcile(*args, **{**kwargs, 'proc': self.proc})))
            result = rt.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['provider_process'], {'pid': 222, 'start_ticks': '550'})
        self.assertEqual(observer.call_count, 2)
        self.assertEqual(self.records.get('lead', 'pod'), result['record'])

    def test_lead_reconcile_holds_bounded_timeout_and_keeps_cleanup_unknown(self):
        import om_hermes_broker as broker

        for timeout_at, cleanup_unknown in ((1, False), (2, False), (1, True)):
            with self.subTest(timeout_at=timeout_at, cleanup_unknown=cleanup_unknown):
                if timeout_at == 2 or cleanup_unknown:
                    self.setUp()
                record, _ = self._make_lead_record_923()
                native = RunWriterNative(record, live=True)
                native.runtime = record['orca_runtime']
                self.add_fenced_role(record, 222, native.old)
                reply = {'process': {'pid': 222, 'start_ticks': '550'}, 'handle': native.old['handle'],
                         'pane_key': 'tab-old:leaf-old'}

                def restricted(*args, **kwargs):
                    try:
                        raise PermissionError('fixture restricted unrelated cwd')
                    except PermissionError:
                        raise rt.RoleProblem('held', 'rebind_process_unverified', 'Local census refused.') from None

                def observe(*args, **kwargs):
                    if owner.call_count == timeout_at:
                        if cleanup_unknown:
                            raise broker.ReadCleanupUnknown('om-fixture')
                        raise subprocess.TimeoutExpired('fixture bounded observer', 1)
                    return 0, json.dumps(reply).encode(), b''

                with contextlib.ExitStack() as stack:
                    for context in self.host_patches():
                        stack.enter_context(context)
                    stack.enter_context(patch.object(rt, 'standing_role_process', side_effect=restricted))
                    stack.enter_context(patch.object(broker, '_standing_user_manager', return_value=None))
                    stack.enter_context(patch.object(broker, '_standing_ssh_sessions', return_value={}))
                    owner = stack.enter_context(patch.object(broker, '_role_provider_observation', side_effect=observe))
                    result = rt.lifecycle('reconcile', 'lead', 'os', store=self.store,
                                          native=native, rebind=True)
                expected = 'read_cleanup_unknown' if cleanup_unknown else 'rebind_process_unverified'
                self.assertEqual((result['outcome'], result['code']), ('held', expected))
                self.assertIn('could not be confirmed stopped' if cleanup_unknown else 'timed out', result['message'])
                self.assertEqual(self.records.get('lead', 'os'), record)
                self.assertEqual(owner.call_count, timeout_at)

    def test_pending_lead_resume_recovery_uses_bounded_observer(self):
        import om_hermes_broker as broker

        record, place = self._make_lead_record_923(state='parked')
        native = RunWriterNative(record)
        native.runtime = record['orca_runtime']
        native.run['consumer_generation'] = record['run_generation']
        native.overrides[('orchestration', 'run-use')] = lambda _: {'ok': False, 'code': 'runtime_timeout'}
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            attempted = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        pending = attempted['record']['pending']
        self.assertEqual(pending['action'], 'resume')
        self.assertEqual(pending['pane']['terminal'], native.new['handle'])

        restored, pane = self._restored_native_923(record, new_handle='term_restored', holder=None,
                                                    generation=record['run_generation'])
        restored.runtime = 'rt-after-interruption'

        def show(words):
            handle = words[words.index('--terminal') + 1]
            return restored.reply(terminal=pane) if handle == pane['handle'] else {
                'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                '_meta': {'runtimeId': restored.runtime},
            }

        restored.overrides[('terminal', 'show')] = show
        self.add_fenced_role(dict(record, status_nonce=pending['attempt']), 222, pane)
        unrelated = self.add_proc(230, 100, exe=self.shell_bin, cmdline=['browser-display'],
                                  environ=[], cwd=self.root, tty=0)
        readlink = os.readlink
        in_owner_observer = False

        def restricted_readlink(path, *args, **kwargs):
            if path == unrelated / 'cwd' and not in_owner_observer:
                raise PermissionError('fixture unrelated restricted cwd')
            return readlink(path, *args, **kwargs)

        def observe(_argv, stdin, timeout):
            nonlocal in_owner_observer
            row = json.loads(stdin)
            in_owner_observer = True
            try:
                found = rt.standing_role_process(row, proc=self.proc, deadline=time.monotonic() + timeout)
            finally:
                in_owner_observer = False
            return 0, json.dumps({key: found[key] for key in ('process', 'pane_key', 'handle')}).encode(), b''

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(os, 'readlink', side_effect=restricted_readlink))
            stack.enter_context(patch.object(broker, '_standing_user_manager', return_value=None))
            stack.enter_context(patch.object(broker, '_standing_ssh_sessions', return_value={}))
            owner = stack.enter_context(patch.object(broker, '_role_provider_observation', side_effect=observe))
            recovered = rt._reconcile_reopened(self.records, restored, attempted['record'], place, proc=self.proc)
        self.assertTrue(recovered['ok'], recovered)
        self.assertEqual(recovered['record']['status_nonce'], pending['attempt'])
        self.assertEqual(recovered['record']['terminal'], pane['handle'])
        self.assertIsNone(recovered['record']['pending'])
        self.assertEqual(owner.call_count, 2)

    def _machine_scope_fixture(self):
        native = RunWriterNative(self.record, live=True)
        native.run['consumer_generation'] = self.record['run_generation']
        self.registry.register(self.record['run'], self.record['terminal'])
        self.add_fenced_role(self.record, 222, native.old)
        helper = self.add_proc(231, 230, exe=self.shell_bin, cmdline=['(sd-pam)'], environ=[], cwd=self.root, tty=0)
        (helper / 'cgroup').write_text('0::/machine.slice/machine-test\\x2dguest.scope/payload.slice/init.scope\n')
        (helper / 'status').write_text('Name:\t(sd-pam)\nNSpid:\t231\t17\n')
        (self.proc / 'self/ns').mkdir(parents=True)
        (self.proc / 'self/ns/pid').symlink_to('pid:[100]')
        (helper / 'ns').mkdir()
        (helper / 'ns/pid').symlink_to('pid:[200]')
        denied = {helper / 'cwd'}
        readlink = os.readlink

        def restricted(path, *args, **kwargs):
            if path in denied:
                raise PermissionError('Unreadable process field')
            return readlink(path, *args, **kwargs)

        self.enterContext(patch.object(os, 'readlink', side_effect=restricted))
        return native, helper, denied

    def test_director_reconciles_with_same_uid_machine_guest(self):
        native, helper, denied = self._machine_scope_fixture()
        # The kernel still reports nested PIDs when both links are protected.
        denied.add(helper / 'ns/pid')
        result = self._front_reconcile_1388(self.record, native)
        self.assertEqual(result['code'], 'reconciled_live', result)
        self.assertEqual(result['record']['provider_process'], {'pid': 222, 'start_ticks': '550'})

    def test_machine_scope_root_with_readable_guest_namespace(self):
        _, helper, _ = self._machine_scope_fixture()
        (helper / 'cgroup').write_text('0::/machine.slice/machine-guest.scope\n')
        for fixture in self.host_patches():
            self.enterContext(fixture)
        self.assertEqual(rt.standing_role_process(self.record, proc=self.proc)['process']['pid'], 222)

    def test_machine_scope_and_nested_pid_namespace_are_both_required(self):
        _, helper, denied = self._machine_scope_fixture()
        for fixture in self.host_patches():
            self.enterContext(fixture)
        self.enterContext(patch.object(rt.time, 'sleep'))

        def refused():
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertRegex(held.exception.conflict,
                             r'^pid=231 comm=unknown unit=[A-Za-z0-9._-]{1,20} field=cwd cause=permission_denied$')

        original = (helper / 'cgroup').read_text()
        for scope in ('/user.slice/user-1000.slice/sandbox.scope', '/user.slice/machine-test.scope',
                      '/machine.slice/other.scope', '/machine.slice/machine-test.scope.extra',
                      '/machine.slice/machine-.scope', '/machine.slice/machine-test.scope/../init.scope'):
            with self.subTest(scope=scope):
                (helper / 'cgroup').write_text(f'0::{scope}\n')
                refused()
        (helper / 'cgroup').write_text(original)
        link = helper / 'ns/pid'
        link.unlink()
        link.symlink_to('pid:[100]')
        refused()  # Readable host namespace contradicts nested NSpid.
        link.unlink()
        refused()  # Missing link, distinct from a permission denial.
        (self.proc / 'self/ns/pid').unlink()
        refused()
        denied.add(link)
        (helper / 'status').write_text('NSpid:\t231\n')
        refused()  # Host process in the machine scope.
        (helper / 'status').unlink()
        refused()  # Neither namespace source is available.

    def test_machine_guest_exits_during_census(self):
        _, helper, _ = self._machine_scope_fixture()
        for fixture in self.host_patches():
            self.enterContext(fixture)
        read = rt._read_bounded_proc_text

        def exit_during_read(path, *args, **kwargs):
            if path == helper / 'cgroup':
                shutil.rmtree(helper)
            return read(path, *args, **kwargs)

        with patch.object(rt, '_read_bounded_proc_text', side_effect=exit_during_read):
            proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertFalse(helper.exists())
        self.assertEqual(proof['process']['pid'], 222)

    def test_standing_census_passes_unreadable_cwd_only_for_verified_user_manager_processes(self):
        import om_hermes_broker as broker

        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        manager = self.add_proc(230, 1, exe=self.shell_bin, cmdline=['/usr/lib/systemd/systemd', '--user'],
                                environ=[], cwd=self.root, tty=0)
        uid = os.geteuid()
        unit = f'0::/user.slice/user-{uid}.slice/user@{uid}.service/init.scope\n'
        (manager / 'cgroup').write_text(unit)
        identity = {'pid': 230, 'start_ticks': '550'}
        readlink = os.readlink

        def deny_manager_cwd(path, *args, **kwargs):
            if path in (manager / 'cwd', self.proc / '231/cwd', self.proc / '232/cwd', self.proc / '241/cwd'):
                raise PermissionError('Fixture manager cwd is unreadable')
            return readlink(path, *args, **kwargs)

        def assert_held(pin, pid=230, sessions=None, *, comm='unknown'):
            with self.assertRaises(rt.RoleProblem) as held:
                rt.standing_role_process(self.record, proc=self.proc, user_manager=pin, ssh_sessions=sessions)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertRegex(held.exception.conflict,
                             rf'^pid={pid} comm={comm} unit=[A-Za-z0-9._-]{{1,20}} field=cwd cause=permission_denied$')

        def stat_change(path, index, value):
            words = (path / 'stat').read_text().split()
            words[index] = str(value)
            return ' '.join(words)

        def rejects_each(path, evidence, **kwargs):
            for label, file, data in evidence:
                with self.subTest(mismatch=label):
                    source = path / file
                    saved = source.read_bytes()
                    try:
                        source.write_bytes(data.encode())
                        comm = 'lookalike' if file == 'comm' else ('_sd-pam_' if path == pam else 'sshd-session')
                        assert_held(identity, int(path.name), comm=comm, **kwargs)
                    finally:
                        source.write_bytes(saved)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt.os, 'readlink', side_effect=deny_manager_cwd))
            stack.enter_context(patch.object(rt.time, 'sleep'))
            proof = rt.standing_role_process(self.record, proc=self.proc, user_manager=identity)
            self.assertEqual(proof['process']['pid'], 222)
            assert_held(None)
            assert_held(dict(identity, start_ticks='551'))

            (manager / 'cgroup').write_text('0::/fixture\n')
            assert_held(identity)
            (manager / 'cgroup').write_text(unit)
            (manager / 'cmdline').write_bytes(f'claude\0--resume\0{self.SESSION}\0'.encode())
            assert_held(identity)
            (manager / 'cmdline').write_bytes(b'/usr/lib/systemd/systemd\0--user\0')

            pam = self.add_proc(231, 230, exe=self.shell_bin, cmdline=['(sd-pam)'], environ=[],
                                cwd=self.root, tty=0, session=230, group=230, start_ticks='551')
            (pam / 'cgroup').write_text(unit)
            (pam / 'comm').write_text('(sd-pam)\n')
            proof = rt.standing_role_process(self.record, proc=self.proc, user_manager=identity)
            self.assertEqual(proof['process']['pid'], 222)
            rejects_each(pam, (
                ('PAM comm', 'comm', 'lookalike\n'),
                ('PAM argv', 'cmdline', 'lookalike\0'),
                ('PAM parent', 'stat', stat_change(pam, 3, 100)),
                ('PAM group', 'stat', stat_change(pam, 4, 231)),
                ('PAM session', 'stat', stat_change(pam, 5, 231)),
                ('PAM start ordering', 'stat', stat_change(pam, -1, 550)),
                ('PAM scope', 'cgroup', '0::/fixture\n'),
            ))

            child = self.add_proc(232, 230, exe=self.shell_bin, cmdline=['(sd-pam)'], environ=[],
                                  cwd=self.root, tty=0, start_ticks='552')
            (child / 'cgroup').write_text(unit)
            (child / 'comm').write_text('(sd-pam)\n')
            assert_held(identity, 232, comm='_sd-pam_')
            shutil.rmtree(child)

            stub = self.add_proc(241, 240, exe=self.shell_bin, cmdline=[f'sshd-session: {rt.c.OWNER}@pts/2'],
                                 environ=[], cwd=self.root, tty=0, session=240, group=240, start_ticks='554')
            with (stub / 'cmdline').open('ab') as stream:
                stream.write(b'\0' * 6)
            (stub / 'comm').write_text('sshd-session\n')
            (stub / 'cgroup').write_text(f'0::/user.slice/user-{uid}.slice/session-9.scope\n')
            leader = {'pid': 240, 'uid': 0, 'start_ticks': '553', 'session': 240, 'group': 240}
            sessions = {'240': {'start_ticks': '553', 'scope': 'session-9.scope'}}
            stat = rt.process_stat
            with patch.object(rt, 'process_stat', side_effect=lambda pid, **kw: (
                    leader if pid == 240 else stat(pid, **kw))):
                proof = rt.standing_role_process(self.record, proc=self.proc, user_manager=identity,
                                                 ssh_sessions=sessions)
                self.assertEqual(proof['process']['pid'], 222)
                assert_held(identity, 241, comm='sshd-session')   # A session name and process title are insufficient.
                rejects_each(stub, (
                    ('SSH scope', 'cgroup', f'0::/user.slice/user-{uid}.slice/session-10.scope\n'),
                    ('SSH comm', 'comm', 'lookalike\n'),
                    ('SSH title', 'cmdline', 'sshd-session: lookalike\0'),
                    ('SSH parent', 'stat', stat_change(stub, 3, 100)),
                    ('SSH group', 'stat', stat_change(stub, 4, 241)),
                    ('SSH session', 'stat', stat_change(stub, 5, 241)),
                    ('SSH start ordering', 'stat', stat_change(stub, -1, 552)),
                ), sessions=sessions)
                assert_held(identity, 241, {'240': {'start_ticks': '555', 'scope': 'session-9.scope'}},
                            comm='sshd-session')
                original_title = (stub / 'cmdline').read_bytes()
                (stub / 'comm').write_text('sshd\n')
                (stub / 'cmdline').write_bytes(f'sshd: {rt.c.OWNER}@pts/2\0'.encode())
                try:
                    assert_held(identity, 241, sessions, comm='sshd')
                finally:
                    (stub / 'comm').write_text('sshd-session\n')
                    (stub / 'cmdline').write_bytes(original_title)

                # The login chain exists by the first owner scan, but PID1's pins
                # arrived just after the first read. Exercise both complete scans.
                calls = []

                def observe(_argv, stdin, timeout):
                    row = json.loads(stdin)
                    pin, ssh = row.pop('user_manager'), row.pop('ssh_sessions')
                    calls.append((pin, ssh, timeout))
                    try:
                        found = rt.standing_role_process(
                            row, proc=self.proc, deadline=time.monotonic() + timeout,
                            user_manager=pin, ssh_sessions=ssh,
                        )
                    except rt.RoleProblem as problem:
                        self.assertEqual(problem.code, 'rebind_process_unverified')
                        self.assertTrue(str(problem.conflict).endswith('cause=permission_denied'))
                        return 1, f'{problem.code} {problem.conflict}\n'.encode(), b''
                    return 0, json.dumps({key: found[key] for key in ('process', 'pane_key')}).encode(), b''

                with patch.object(broker, '_role_provider_observation', side_effect=observe):
                    with (patch.object(broker, '_standing_user_manager', side_effect=[None, identity]),
                          patch.object(broker, '_standing_ssh_sessions', side_effect=[{}, sessions])):
                        self.assertEqual(broker.standing_role_read(self.record, timeout=4)['process']['pid'], 222)
                    self.assertEqual([(pin, ssh) for pin, ssh, _ in calls], [(None, {}), (identity, sessions)])
                    self.assertLessEqual(calls[1][2], calls[0][2])
                    calls.clear()
                    with (patch.object(broker, '_standing_user_manager', return_value=None),
                          patch.object(broker, '_standing_ssh_sessions', return_value={}),
                          self.assertRaises(broker.Refusal)):
                        broker.standing_role_read(self.record, timeout=4)
                    self.assertEqual(len(calls), 1)

                leader['uid'] = uid or 1
                with self.assertRaises(rt.RoleProblem) as held:
                    rt.standing_role_process(self.record, proc=self.proc, user_manager=identity,
                                             ssh_sessions=sessions)
                self.assertRegex(held.exception.conflict,
                                 r'^pid=241 comm=sshd-session unit=[A-Za-z0-9._-]{1,20} field=cwd cause=permission_denied$')

    def test_standing_role_process_honors_bounded_scan_seconds_without_weakening_process_cap(self):
        import om_admin_fam_pod as pod_fam

        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        seen_budgets = []
        real_scan = pod_fam.LauncherScan

        def capture_scan(*args, **kwargs):
            budget = real_scan(*args, **kwargs)
            seen_budgets.append(budget)
            return budget

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(pod_fam, 'LauncherScan', side_effect=capture_scan))
            now = time.monotonic()
            proof = rt.standing_role_process(self.record, proc=self.proc, deadline=now + 20, scan_seconds=20)
            self.assertEqual(proof['process']['pid'], 222)
            self.assertGreater(seen_budgets[-1].deadline - now, 10)
            self.assertEqual(seen_budgets[-1].maximum, pod_fam.LAUNCHER_SCAN_PROCESSES)
            with self.assertRaises(ValueError):
                rt.standing_role_process(self.record, proc=self.proc, scan_seconds=31)

    def test_standing_census_omits_metadata_only_after_ruling_out_a_competitor(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        other = self.add_proc(230, 100, exe=self.shell_bin, cmdline=['sh'], environ=[],
                              cwd=self.root, tty=0)
        original = rt._read_bounded_nul_words

        def denied(path, *args, **kwargs):
            if path == other / 'environ':
                raise PermissionError('fixture path must stay out of diagnostics')
            return original(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt, '_read_bounded_nul_words', side_effect=denied))
            stack.enter_context(patch.object(rt.time, 'sleep'))

            (other / 'exe').unlink()
            self.assertEqual(rt.standing_role_process(self.record, proc=self.proc)['process']['pid'], 222)
            (other / 'exe').symlink_to(self.shell_bin)
            for claim in ('argv', 'fd', 'cwd', 'unreadable fd'):
                with self.subTest(claim=claim):
                    if claim == 'argv':
                        (other / 'cmdline').write_bytes(f'sh\0--session\0{self.SESSION}\0'.encode())
                    elif claim == 'fd':
                        (other / 'fd/3').symlink_to(self.root / f'{self.SESSION}.jsonl')
                    elif claim == 'cwd':
                        (other / 'cwd').unlink()
                        (other / 'cwd').symlink_to(self.record['worktree'])
                    else:
                        (other / 'fd').rmdir()

                    with self.assertRaises(rt.RoleProblem) as held:
                        rt.standing_role_process(self.record, proc=self.proc)
                    self.assertEqual(held.exception.code, 'rebind_process_unverified')
                    field = 'fd cause=unreadable' if claim == 'unreadable fd' else 'environ cause=permission_denied'
                    self.assertEqual(held.exception.conflict, f'pid=230 comm=unknown unit=orca-serve.service field={field}')
                    (other / 'cmdline').write_bytes(b'sh\0')
                    (other / 'fd/3').unlink(missing_ok=True)
                    (other / 'cwd').unlink()
                    (other / 'cwd').symlink_to(self.root)

    def test_standing_seat_tolerates_transient_process_read_errors(self):
        native = RunWriterNative(self.record, live=True)
        self.add_fenced_role(self.record, 222, native.old)
        transient = self.add_proc(228, 100, exe=self.shell_bin, cmdline=['sh'], environ=[], tty=0)
        departing = self.add_proc(229, 100, exe=self.shell_bin, cmdline=['sh'], environ=[], tty=0)
        read_words = rt._read_bounded_nul_words
        failures = []

        def read(path, *args, **kwargs):
            if path == transient / 'environ' and failures.count(path) < 2:
                failures.append(path)
                raise PermissionError('Transient fixture permission error')
            if path == departing / 'environ':
                stat = departing / 'stat'
                stat.write_text(stat.read_text().replace('(proc) S', '(proc) Z'))
                failures.append(path)
                raise PermissionError('Fixture process exited')
            return read_words(path, *args, **kwargs)

        def still_unreadable(path, *args, **kwargs):
            if path == transient / 'environ':
                raise PermissionError('Persistent fixture permission error')
            return read_words(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_read_bounded_nul_words', side_effect=read))
            with patch.object(rt.time, 'sleep') as recheck:
                proof = rt.standing_role_process(self.record, proc=self.proc)
            recheck.assert_called_once()
            with (patch.object(rt, '_read_bounded_nul_words', side_effect=still_unreadable),
                  patch.object(rt.time, 'sleep') as recheck,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(recheck.call_count, rt._STANDING_CENSUS_RETRIES)
        self.assertEqual(proof['process'], {'pid': 222, 'start_ticks': '550'})
        self.assertEqual(failures.count(transient / 'environ'), 2)
        self.assertEqual(failures.count(departing / 'environ'), 1)
        self.assertEqual(held.exception.code, 'rebind_process_unverified')
        self.assertRegex(held.exception.conflict,
                         r'^pid=228 comm=unknown unit=[A-Za-z0-9._-]{1,20} field=environ cause=permission_denied$')

    def test_standing_callers_recheck_a_dead_leader_with_live_threads(self):
        import om_admin_callers as callers

        for role, pid in (('director', 222), ('lead', 232)):
            with self.subTest(role=role):
                self.setUp()
                project = 'os'
                place = rt.placement(role, project)
                provider = {'pid': pid, 'start_ticks': '550'}
                record = self.records.change(role, project, lambda row: row.update(provider_process=provider),
                                             create=dict(self.record, **place, terminal='term_lead-fixture'))
                native = RunWriterNative(record, live=True)
                self.add_fenced_role(record, pid, native.old)
                self.add_proc(pid + 1, pid, exe=self.shell_bin, cmdline=['omctl', 'tasks', 'result'],
                              environ=[], tty=0)
                leader, finish = self.exiting_thread_group(250)
                flow = callers.CallerFlow(types.SimpleNamespace(store=self.store, registered=[project]))
                peer = types.SimpleNamespace(pid=pid + 1, check=lambda: None)
                request = {'sender': {'handle': record['terminal'], 'pane': 'tab-old:leaf-old'}}
                descendant = rt.descendant
                with contextlib.ExitStack() as stack:
                    for fixture in self.host_patches():
                        stack.enter_context(fixture)
                    stack.enter_context(patch.object(rt, 'descendant',
                        side_effect=lambda child, parent, **_: descendant(child, parent, proc=self.proc)))
                    with (patch.object(rt.time, 'sleep') as defer,
                          self.assertLogs('om_admin_callers', level='WARNING') as journal,
                          self.assertRaises(Refused) as held):
                        callers._role_sender(flow, request, peer)
                    self.assertEqual(defer.call_count, rt._STANDING_CENSUS_RETRIES)
                    self.assertEqual(getattr(held.exception, 'release_seat_reason', None), 'process_census_unverified')
                    self.assertTrue(any(
                        'reason=rebind_process_unverified pid=250 field=threads cause=live_threads' in line
                        for line in journal.output
                    ), journal.output)
                    with patch.object(rt.time, 'sleep', side_effect=finish) as defer:
                        caller = callers._role_sender(flow, request, peer)
                    defer.assert_called_once()
                self.assertEqual(caller['role'], role)
                self.assertTrue(leader.exists())

    def test_standing_census_ignores_an_ending_process_that_carries_nothing_of_the_seat(self):
        """#1335: under load an unrelated exit outlasts the retries. Its surviving thread tells what it carries."""
        record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': 222, 'start_ticks': '550'}))
        pane = RunWriterNative(record).old
        self.add_fenced_role(record, 222, pane)
        leader, _ = self.exiting_thread_group(250)
        thread = leader / 'task' / '251'
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        handle, pane_key = 'ORCA_TERMINAL_HANDLE=' + pane['handle'], 'ORCA_PANE_KEY=tab-old:leaf-old'

        def observe(*, environ=(b'PATH=/usr/bin', b'ORCA_TERMINAL_HANDLE=term_other'), argv=b'git\0status\0', cwd=elsewhere,
                    fd=None, spoil=None):
            shutil.rmtree(thread)
            (thread / 'fd').mkdir(parents=True)
            (thread / 'cwd').symlink_to(cwd)
            (thread / 'cmdline').write_bytes(argv)
            (thread / 'environ').write_bytes(b''.join(word + b'\0' for word in environ))
            if fd is not None:
                (thread / 'fd/3').symlink_to(fd)
            if spoil is not None:
                spoil()
            with patch.object(rt.time, 'sleep') as slept:
                try:
                    return rt.standing_role_process(record, proc=self.proc)['process']
                finally:
                    self.assertEqual(slept.call_count, rt._STANDING_CENSUS_RETRIES)

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            self.assertEqual(observe(), record['provider_process'])
            for name, options in {
                'handle': {'environ': (handle.encode(),)}, 'pane': {'environ': (pane_key.encode(),)},
                'session in argv': {'argv': b'claude\0--resume\0' + self.SESSION.encode() + b'\0'},
                'session transcript': {'fd': self.root / (self.SESSION + '.jsonl')},
                'seat worktree': {'cwd': record['worktree']},
                'empty environment': {'environ': ()}, 'empty argv': {'argv': b''},
                'unreadable environment': {'spoil': lambda: ((thread / 'environ').unlink(), (thread / 'environ').mkdir())},
                'no readable thread': {'spoil': lambda: (thread / 'environ').unlink()},
            }.items():
                with self.subTest(name), self.assertRaises(rt.RoleProblem) as held:
                    observe(**options)
                self.assertEqual((held.exception.code, held.exception.conflict),
                                 ('rebind_process_unverified', 'pid=250 field=threads cause=live_threads'))

    def test_a_real_ending_process_still_shows_what_it_carries(self):
        from om_admin_fam_pod import LauncherScan

        code = ('import ctypes, threading, time\nthreading.Thread(target=time.sleep, args=(30,)).start()\n'
                'ctypes.CDLL(None).pthread_exit(None)')
        for handle, clear in (('term_other', True), ('term_seat', False)):
            with self.subTest(handle=handle):
                child = subprocess.Popen([sys.executable, '-c', code], cwd=self.root,
                                         env={'ORCA_TERMINAL_HANDLE': handle, 'PATH': '/usr/bin'})
                try:
                    path = pathlib.Path('/proc') / str(child.pid)
                    fields, deadline = [], time.monotonic() + 20
                    while fields[:1] != ['Z'] and time.monotonic() < deadline:
                        time.sleep(0.02)
                        fields = (path / 'stat').read_text().rpartition(')')[2].split()
                    self.assertEqual(fields[0], 'Z')
                    self.assertEqual(rt._exiting_group_is_unrelated(
                        path, child.pid, fields[19], budget=LauncherScan(), session=self.SESSION, session_identities=set(),
                        worktree='/nonexistent', seat_words={'ORCA_TERMINAL_HANDLE=term_seat'}), clear)
                finally:
                    child.kill()
                    child.wait()

    def test_deferred_dead_group_refuses_a_reused_or_unreadable_pid(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        for failure, pid in (('reused', 250), ('unreadable', 260), ('malformed', 270),
                             ('invalid start ticks', 280), ('reaped', 290), ('mismatched PID', 300)):
            with self.subTest(failure=failure):
                start_ticks = 'not-a-start-time' if failure == 'invalid start ticks' else '550'
                leader, finish = self.exiting_thread_group(pid, start_ticks=start_ticks)
                stat = leader / 'stat'

                def race(delay):
                    finish(delay)
                    if failure == 'reused':
                        raw = stat.read_text()
                        stat.write_text(raw.rpartition(' ')[0] + ' 999')
                    elif failure == 'malformed':
                        stat.write_text('')
                    elif failure == 'reaped':
                        shutil.rmtree(leader)
                    elif failure == 'unreadable':
                        stat.unlink()
                    elif failure == 'mismatched PID':
                        stat.write_text(f'{pid + 2} ' + stat.read_text().partition(' ')[2])

                with contextlib.ExitStack() as stack:
                    for fixture in self.host_patches():
                        stack.enter_context(fixture)
                    stack.enter_context(patch.object(rt.time, 'sleep', side_effect=race))
                    if failure == 'reaped':
                        self.assertEqual(rt.standing_role_process(self.record, proc=self.proc)['process']['pid'], 222)
                    else:
                        with self.assertRaises(rt.RoleProblem) as held:
                            rt.standing_role_process(self.record, proc=self.proc)
                        self.assertEqual(held.exception.code, 'rebind_process_unverified')
                if leader.exists():
                    shutil.rmtree(leader)

    def test_standing_census_survives_vanishing_unrelated_pid_races(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        expected = {'pid': 222, 'start_ticks': '550'}

        # 1. Unrelated PID vanishes with ESRCH (ProcessLookupError) during stat / read_details.
        vanishing = self.add_proc(251, 100, exe=self.shell_bin, cmdline=['short-lived'],
                                  environ=[], cwd=self.root, tty=0)
        read_text = pathlib.Path.read_text
        esrch_hits = [0]

        def esrch_stat(path, *args, **kwargs):
            if path == vanishing / 'stat' and esrch_hits[0] < 2:
                esrch_hits[0] += 1
                if esrch_hits[0] == 2:
                    # Vanish right as process_stat reads stat (Linux procfs returns ESRCH).
                    shutil.rmtree(vanishing)
                raise ProcessLookupError(errno.ESRCH, 'No such process')
            return read_text(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(pathlib.Path, 'read_text', esrch_stat))
            proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(esrch_hits[0], 2)

        # 2. Unrelated PID exits between /proc listing and cmdline/cwd read with ESRCH on recheck.
        vanishing_cwd = self.add_proc(252, 100, exe=self.shell_bin, cmdline=['short-lived'],
                                      environ=[], cwd=self.root, tty=0)
        readlink = os.readlink
        cwd_hits = [0]

        def vanish_on_cwd(path, *args, **kwargs):
            if path == vanishing_cwd / 'cwd' and cwd_hits[0] == 0:
                cwd_hits[0] += 1
                shutil.rmtree(vanishing_cwd)
                raise ProcessLookupError(errno.ESRCH, 'No such process')
            return readlink(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt.os, 'readlink', side_effect=vanish_on_cwd))
            proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(cwd_hits[0], 1)

        # 3. Non-owner zombie with live threads never fails the owner's census even if stat races.
        foreign, _ = self.exiting_thread_group(253)
        path_stat = pathlib.Path.stat
        foreign_uid = os.geteuid() + 1

        def stat_with_foreign(path, *args, **kwargs):
            info = path_stat(path, *args, **kwargs)
            if path == foreign:
                return types.SimpleNamespace(st_mode=info.st_mode, st_uid=foreign_uid,
                                             st_dev=info.st_dev, st_ino=info.st_ino)
            return info

        def foreign_esrch(path, *args, **kwargs):
            if path == foreign / 'stat':
                raise ProcessLookupError(errno.ESRCH, 'No such process')
            return read_text(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(pathlib.Path, 'stat', stat_with_foreign))
            stack.enter_context(patch.object(pathlib.Path, 'read_text', foreign_esrch))
            proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        shutil.rmtree(foreign)

        # 4. Short-lived worktree helper changes transiently during post-scan provider_process check.
        worktree_tool = self.add_proc(254, 100, exe=self.shell_bin, cmdline=['git', 'status'],
                                      environ=[], tty=0)
        real_provider = rt.provider_process
        changed_once = [0]

        def flaky_provider(pid, *, proc=self.proc):
            if pid == 254 and changed_once[0] == 0:
                changed_once[0] += 1
                shutil.rmtree(worktree_tool)
                raise rt.RecordError('The exact native provider executable/process changed.')
            return real_provider(pid, proc=proc)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt, 'provider_process', side_effect=flaky_provider))
            stack.enter_context(patch.object(rt.time, 'sleep'))
            proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(changed_once[0], 1)

    def test_standing_census_retries_transient_unreadable_unrelated_pids(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        expected = {'pid': 222, 'start_ticks': '550'}

        # 1. Transient cwd permission_denied on unrelated PID across 2 scans, clearing on attempt 3.
        non_dumpable = self.add_proc(261, 100, exe=self.shell_bin, cmdline=['short-lived'],
                                     environ=[], cwd=self.root, tty=0)
        readlink = os.readlink
        cwd_denials = [0]

        def transient_cwd(path, *args, **kwargs):
            if path == non_dumpable / 'cwd' and cwd_denials[0] < 4:
                cwd_denials[0] += 1
                raise PermissionError(errno.EACCES, 'Transient non-dumpable unrelated cwd')
            return readlink(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt.os, 'readlink', side_effect=transient_cwd))
            with patch.object(rt.time, 'sleep') as sleeps:
                proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(cwd_denials[0], 4)
        self.assertEqual(sleeps.call_count, 2)
        shutil.rmtree(non_dumpable)

        # 2. Transient argv unreadable on unrelated exiting PID clearing on 2nd bounded sleep.
        exiting_argv = self.add_proc(262, 100, exe=self.shell_bin, cmdline=['short-lived'],
                                     environ=[], cwd=self.root, tty=0)
        cmdline_read = rt._cmdline_holds_session
        argv_sleeps = [0]

        def unreadable_argv(path, *args, **kwargs):
            if path == exiting_argv / 'cmdline':
                raise ValueError('Empty process command line.')
            return cmdline_read(path, *args, **kwargs)

        def exit_on_second_sleep(_delay):
            argv_sleeps[0] += 1
            if argv_sleeps[0] >= 2 and exiting_argv.exists():
                stat_path = exiting_argv / 'stat'
                stat_path.write_text(stat_path.read_text().replace('(proc) S', '(proc) Z'))

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt, '_cmdline_holds_session', side_effect=unreadable_argv))
            with patch.object(rt.time, 'sleep', side_effect=exit_on_second_sleep) as sleeps:
                proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(sleeps.call_count, 2)
        shutil.rmtree(exiting_argv)

        # 3. Unrelated live PID transitions to Z with live worker thread mid-scan during cwd read,
        #    then finishes during the deferred exiting grace sleep.
        mid_exit = self.add_proc(263, 100, exe=self.shell_bin, cmdline=['worker-host'],
                                 environ=[], cwd=self.root, tty=0, threads=2)
        worker = mid_exit / 'task' / '264'
        worker.mkdir()
        mid_stat = mid_exit / 'stat'
        mid_fields = mid_stat.read_text().split()
        (worker / 'stat').write_text(' '.join(['264', '(worker)', 'S', *mid_fields[3:]]))
        mid_triggered = [False]

        def become_zombie_on_cwd(path, *args, **kwargs):
            if path == mid_exit / 'cwd' and not mid_triggered[0]:
                mid_triggered[0] = True
                mid_stat.write_text(mid_stat.read_text().replace('(proc) S', '(proc) Z'))
                raise FileNotFoundError(errno.ENOENT, 'Exiting process cwd gone')
            return readlink(path, *args, **kwargs)

        def finish_mid_worker(_delay):
            if worker.exists():
                (worker / 'stat').unlink()
                worker.rmdir()
                fields = mid_stat.read_text().split()
                fields[-3] = '1'
                mid_stat.write_text(' '.join(fields))

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt.os, 'readlink', side_effect=become_zombie_on_cwd))
            with patch.object(rt.time, 'sleep', side_effect=finish_mid_worker) as sleeps:
                proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertTrue(mid_triggered[0])
        sleeps.assert_called_once()
        shutil.rmtree(mid_exit)

        # 4. Dead leader whose live worker thread finishes on the 2nd bounded sleep succeeds.
        slow_leader, finish_slow = self.exiting_thread_group(265)
        slow_sleeps = [0]

        def finish_on_second_sleep(delay):
            slow_sleeps[0] += 1
            if slow_sleeps[0] >= 2:
                finish_slow(delay)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            with patch.object(rt.time, 'sleep', side_effect=finish_on_second_sleep) as sleeps:
                proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(sleeps.call_count, 2)
        shutil.rmtree(slow_leader)

    def test_standing_census_target_pid_transient_accepted_and_persistent_refused(self):
        target = self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        expected = {'pid': 222, 'start_ticks': '550'}
        readlink = os.readlink
        cmdline_read = rt._cmdline_holds_session

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)

            # 1. Transient cwd permission_denied on target role's own PID clears on retry -> accepted.
            cwd_denials = [0]

            def transient_target_cwd(path, *args, **kwargs):
                if path == target / 'cwd' and cwd_denials[0] < 4:
                    cwd_denials[0] += 1
                    raise PermissionError(errno.EACCES, 'Transient target cwd denial')
                return readlink(path, *args, **kwargs)

            with (patch.object(rt.os, 'readlink', side_effect=transient_target_cwd),
                  patch.object(rt.time, 'sleep') as sleeps):
                proof = rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(proof['process'], expected)
            self.assertEqual(cwd_denials[0], 4)
            self.assertEqual(sleeps.call_count, 2)

            # 2. Transient argv unreadable on target role's own PID clears on retry -> accepted.
            argv_sleeps = [0]

            def transient_target_argv(path, *args, **kwargs):
                if path == target / 'cmdline' and argv_sleeps[0] < 2:
                    raise ValueError('Empty process command line.')
                return cmdline_read(path, *args, **kwargs)

            def count_argv_sleep(_delay):
                argv_sleeps[0] += 1

            with (patch.object(rt, '_cmdline_holds_session', side_effect=transient_target_argv),
                  patch.object(rt.time, 'sleep', side_effect=count_argv_sleep) as sleeps):
                proof = rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(proof['process'], expected)
            self.assertEqual(sleeps.call_count, 2)

            # 3. Persistent cwd permission_denied on target role's own PID -> refused fail-closed.
            def persistent_target_cwd(path, *args, **kwargs):
                if path == target / 'cwd':
                    raise PermissionError(errno.EACCES, 'Persistent target cwd denial')
                return readlink(path, *args, **kwargs)

            with (patch.object(rt.os, 'readlink', side_effect=persistent_target_cwd),
                  patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertRegex(held.exception.conflict,
                             r'^pid=222 comm=unknown unit=[A-Za-z0-9._-]{1,20} field=cwd cause=permission_denied$')
            self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)

            # 4. Persistent argv unreadable on target role's own PID -> refused fail-closed.
            def persistent_target_argv(path, *args, **kwargs):
                if path == target / 'cmdline':
                    raise ValueError('Empty process command line.')
                return cmdline_read(path, *args, **kwargs)

            with (patch.object(rt, '_cmdline_holds_session', side_effect=persistent_target_argv),
                  patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertEqual(held.exception.conflict, 'pid=222 comm=unknown unit=orca-serve.service field=argv cause=unreadable')
            self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)

    def test_standing_census_retries_ended_and_refuses_unreadable_seat_or_spoofed_processes(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        expected = {'pid': 222, 'start_ticks': '550'}
        owner_uid = os.getuid()
        foreign_uid = 0 if owner_uid != 0 else 65534
        readlink = os.readlink

        # 1. Ended process: a short-lived unreadable process that exits during the bounded retry clears cleanly.
        short_lived = self.add_proc(271, 1, exe=self.shell_bin, cmdline=['short-lived'],
                                    environ=[], cwd=self.root, tty=0)
        (short_lived / 'status').write_text(f'Name:\tshort\nUid:\t{owner_uid}\t{owner_uid}\t{owner_uid}\t{owner_uid}\n')

        def deny_short_cwd(path, *args, **kwargs):
            if path == short_lived / 'cwd':
                raise PermissionError(errno.EACCES, 'Short-lived unreadable cwd')
            return readlink(path, *args, **kwargs)

        def finish_short(_delay):
            shutil.rmtree(short_lived, ignore_errors=True)

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)
            stack.enter_context(patch.object(rt.os, 'readlink', side_effect=deny_short_cwd))
            with patch.object(rt.time, 'sleep', side_effect=finish_short) as sleeps:
                proof = rt.standing_role_process(self.record, proc=self.proc)
        self.assertEqual(proof['process'], expected)
        self.assertEqual(sleeps.call_count, 1)

        # 2. Unreadable processes that could belong to the seat still refuse (even with provider_process=None):
        #    owner non-dumpable, seat sudo, seat sudo child, unreadable ancestor, malformed/non-UTF-8/CR-spoofed status,
        #    and reparented root helpers adopted by PID 1 inside seat/owner cgroups or with unreadable cgroups.
        (self.proc / '222' / 'status').write_text(
            f'Name:\tclaude\nUid:\t{owner_uid}\t{owner_uid}\t{owner_uid}\t{owner_uid}\n'
        )
        foreign_cg = '0::/system.slice/foreign.service\n'
        cases = (
            ('owner_nondumpable', 273, 1, foreign_cg,
             f'Name:\town\nUid:\t{owner_uid}\t{owner_uid}\t{owner_uid}\t{owner_uid}\n'.encode()),
            ('seat_sudo', 274, 222, foreign_cg,
             f'Name:\tsudo\nUid:\t{owner_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
            ('seat_sudo_child', 275, 222, foreign_cg,
             f'Name:\tchild\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
            ('unreadable_ancestor', 279, 281, foreign_cg,
             f'Name:\torphan\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
            ('malformed_status', 282, 1, foreign_cg,
             f'Name:\tbad\nUid:junk\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
            ('non_utf8_status', 283, 1, foreign_cg,
             b'Name:\t\xff\xfe\n' + f'Uid:\t{owner_uid}\t{owner_uid}\t{owner_uid}\t{owner_uid}\n'.encode()),
            ('cr_uid_spoof', 284, 1, foreign_cg,
             f'Name:\t\rUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'
             f'Uid:\t{owner_uid}\t{owner_uid}\t{owner_uid}\t{owner_uid}\n'.encode()),
            ('reparented_in_seat_cgroup', 285, 1, '0::/om.slice/om-workloads.slice/orca-serve.service\n',
             f'Name:\thelper\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
            ('reparented_in_owner_slice', 286, 1, f'0::/user.slice/user-{owner_uid}.slice/session-1.scope\n',
             f'Name:\thelper\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
            ('unreadable_cgroup', 287, 1, None,
             f'Name:\thelper\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'.encode()),
        )
        for label, pid, parent, cgroup_text, status_bytes in cases:
            with self.subTest(case=label):
                held_proc = self.add_proc(pid, parent, exe=self.shell_bin, cmdline=[label],
                                          environ=[], cwd=self.root, tty=0)
                if cgroup_text is None:
                    (held_proc / 'cgroup').unlink(missing_ok=True)
                else:
                    (held_proc / 'cgroup').write_text(cgroup_text)
                (held_proc / 'status').write_bytes(status_bytes)
                try:
                    def deny_held_cwd(path, *args, **kwargs):
                        if path == held_proc / 'cwd':
                            raise PermissionError(errno.EACCES, f'{label} unreadable cwd')
                        return readlink(path, *args, **kwargs)

                    with contextlib.ExitStack() as stack:
                        for fixture in self.host_patches():
                            stack.enter_context(fixture)
                        stack.enter_context(patch.object(rt.os, 'readlink', side_effect=deny_held_cwd))
                        with (patch.object(rt.time, 'sleep') as sleeps,
                              self.assertRaises(rt.RoleProblem) as held):
                            rt.standing_role_process(self.record, proc=self.proc)
                    self.assertEqual(held.exception.code, 'rebind_process_unverified')
                    self.assertRegex(held.exception.conflict,
                                     rf'^pid={pid} comm=unknown unit=[A-Za-z0-9._-]{{1,20}} field=cwd cause=permission_denied$')
                    self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)
                finally:
                    shutil.rmtree(held_proc, ignore_errors=True)

        # 3. Multiple unreadable owner processes share the scan-level retry cap (never sleeping per process).
        p1 = self.add_proc(276, 1, exe=self.shell_bin, cmdline=['u1'], environ=[], cwd=self.root, tty=0)
        p2 = self.add_proc(277, 1, exe=self.shell_bin, cmdline=['u2'], environ=[], cwd=self.root, tty=0)
        for p in (p1, p2):
            (p / 'status').write_text(f'Name:\tu\nUid:\t{owner_uid}\t{owner_uid}\t{owner_uid}\t{owner_uid}\n')
        try:
            def deny_both_cwd(path, *args, **kwargs):
                if path in (p1 / 'cwd', p2 / 'cwd'):
                    raise PermissionError(errno.EACCES, 'unreadable cwd')
                return readlink(path, *args, **kwargs)

            with contextlib.ExitStack() as stack:
                for fixture in self.host_patches():
                    stack.enter_context(fixture)
                stack.enter_context(patch.object(rt.os, 'readlink', side_effect=deny_both_cwd))
                with (patch.object(rt.time, 'sleep') as sleeps,
                      self.assertRaises(rt.RoleProblem) as held):
                    rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)
        finally:
            shutil.rmtree(p1, ignore_errors=True)
            shutil.rmtree(p2, ignore_errors=True)

    def test_standing_census_skips_provably_foreign_process_and_refuses_reused_pid(self):
        self.add_fenced_role(self.record, 222, RunWriterNative(self.record).old)
        expected = {'pid': 222, 'start_ticks': '550'}
        owner_uid = os.getuid()
        foreign_uid = 0 if owner_uid != 0 else 65534
        readlink = os.readlink

        # 1. Provably foreign process (2-hop lineage 1 -> 280 -> 272, all 4 UIDs != owner, foreign cgroup).
        foreign_parent = self.add_proc(280, 1, exe=self.shell_bin, cmdline=['foreign-daemon'],
                                       environ=[], cwd=self.root, tty=0)
        (foreign_parent / 'cgroup').write_text('0::/system.slice/foreign.service\n')
        (foreign_parent / 'status').write_text(
            f'Name:\tdaemon\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'
        )
        foreign = self.add_proc(272, 280, exe=self.shell_bin, cmdline=['foreign-helper'],
                                environ=[], cwd=self.root, tty=0)
        (foreign / 'cgroup').write_text('0::/system.slice/foreign.service\n')
        (foreign / 'status').write_text(
            f'Name:\tforeign\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'
        )
        try:
            def deny_foreign_cwd(path, *args, **kwargs):
                if path == foreign / 'cwd':
                    raise PermissionError(errno.EACCES, 'Foreign unreadable cwd')
                return readlink(path, *args, **kwargs)

            with contextlib.ExitStack() as stack:
                for fixture in self.host_patches():
                    stack.enter_context(fixture)
                stack.enter_context(patch.object(rt.os, 'readlink', side_effect=deny_foreign_cwd))
                with patch.object(rt.time, 'sleep') as sleeps:
                    proof = rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(proof['process'], expected)
            sleeps.assert_not_called()
        finally:
            shutil.rmtree(foreign, ignore_errors=True)
            shutil.rmtree(foreign_parent, ignore_errors=True)

        # 2. Reused PID: start_ticks mutates INSIDE _provably_foreign_process (during status read, after still_owned).
        reused = self.add_proc(278, 1, exe=self.shell_bin, cmdline=['reused'],
                               environ=[], cwd=self.root, tty=0, start_ticks='550')
        (reused / 'cgroup').write_text('0::/system.slice/foreign.service\n')
        (reused / 'status').write_text(
            f'Name:\treused\nUid:\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\t{foreign_uid}\n'
        )
        real_bounded = rt._read_bounded_proc_text
        try:
            def deny_reused_cwd(path, *args, **kwargs):
                if path == reused / 'cwd':
                    raise PermissionError(errno.EACCES, 'Reused PID cwd')
                return readlink(path, *args, **kwargs)

            def swap_start_ticks_during_status(path, *args, **kwargs):
                out = real_bounded(path, *args, **kwargs)
                if path == reused / 'status':
                    stat_path = reused / 'stat'
                    stat_path.write_text(stat_path.read_text().rsplit(' ', 1)[0] + ' 999')
                return out

            with contextlib.ExitStack() as stack:
                for fixture in self.host_patches():
                    stack.enter_context(fixture)
                stack.enter_context(patch.object(rt.os, 'readlink', side_effect=deny_reused_cwd))
                stack.enter_context(patch.object(rt, '_read_bounded_proc_text', side_effect=swap_start_ticks_during_status))
                with (patch.object(rt.time, 'sleep'),
                      self.assertRaises(rt.RoleProblem) as held):
                    rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertEqual(held.exception.conflict, 'pid=278 field=cwd cause=identity_changed')
        finally:
            shutil.rmtree(reused, ignore_errors=True)

    def test_standing_census_still_refuses_persistent_and_target_role_failures(self):
        native = RunWriterNative(self.record)
        target = self.add_fenced_role(self.record, 222, native.old)
        readlink = os.readlink
        cmdline_read = rt._cmdline_holds_session

        with contextlib.ExitStack() as stack:
            for fixture in self.host_patches():
                stack.enter_context(fixture)

            # 1. Target role PID with persistent unreadable argv still refuses fail-closed.
            def deny_target_argv(path, *args, **kwargs):
                if path == target / 'cmdline':
                    raise ValueError('Empty process command line.')
                return cmdline_read(path, *args, **kwargs)

            with (patch.object(rt, '_cmdline_holds_session', side_effect=deny_target_argv),
                  patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertEqual(held.exception.conflict, 'pid=222 comm=unknown unit=orca-serve.service field=argv cause=unreadable')
            self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)

            # 2. Target role PID with persistent cwd permission_denied still refuses fail-closed.
            def deny_target_cwd(path, *args, **kwargs):
                if path == target / 'cwd':
                    raise PermissionError(errno.EACCES, 'Target cwd unreadable')
                return readlink(path, *args, **kwargs)

            with (patch.object(rt.os, 'readlink', side_effect=deny_target_cwd),
                  patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertRegex(held.exception.conflict,
                             r'^pid=222 comm=unknown unit=[A-Za-z0-9._-]{1,20} field=cwd cause=permission_denied$')
            self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)

            # 3. Persistent unrelated cwd permission_denied still refuses fail-closed after bounded retries.
            unrelated = self.add_proc(270, 100, exe=self.shell_bin, cmdline=['other'],
                                      environ=[], cwd=self.root, tty=0)

            def deny_unrelated_cwd(path, *args, **kwargs):
                if path == unrelated / 'cwd':
                    raise PermissionError(errno.EACCES, 'Persistent unrelated cwd denied')
                return readlink(path, *args, **kwargs)

            with (patch.object(rt.os, 'readlink', side_effect=deny_unrelated_cwd),
                  patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertRegex(held.exception.conflict,
                             r'^pid=270 comm=unknown unit=[A-Za-z0-9._-]{1,20} field=cwd cause=permission_denied$')
            self.assertEqual(sleeps.call_count, rt._STANDING_CENSUS_RETRIES)

            # 3b. Restricted root reader (euid != owner) delegates PermissionError immediately with 0 sleeps.
            non_owner_euid = 0 if os.getuid() != 0 else 1
            with (patch.object(rt.os, 'geteuid', return_value=non_owner_euid),
                  patch.object(rt.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(rt.os, 'readlink', side_effect=deny_unrelated_cwd),
                  patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'rebind_process_unverified')
            self.assertRegex(held.exception.conflict,
                             r'^pid=270 comm=unknown unit=[A-Za-z0-9._-]{1,20} field=cwd cause=permission_denied$')
            cause = held.exception.__context__
            while cause is not None and not isinstance(cause, PermissionError):
                cause = cause.__context__
            self.assertIsInstance(cause, PermissionError)
            sleeps.assert_not_called()
            shutil.rmtree(unrelated)

            # 4. Duplicate matching role process still refuses immediately with zero retries.
            duplicate = self.add_fenced_role(self.record, 271, native.old)
            with (patch.object(rt.time, 'sleep') as sleeps,
                  self.assertRaises(rt.RoleProblem) as held):
                rt.standing_role_process(self.record, proc=self.proc)
            self.assertEqual(held.exception.code, 'role_process_duplicate')
            sleeps.assert_not_called()
            shutil.rmtree(duplicate)

            # 5. Vanished target role PID proves no provider (returns None, never matches unrelated PID).
            self.add_proc(272, 100, exe=self.shell_bin, cmdline=['unrelated'],
                          environ=[], cwd=self.root, tty=0)
            shutil.rmtree(target)
            self.assertIsNone(rt.standing_role_process(self.record, proc=self.proc))

    def test_result_accepts_same_seat_tool_shell_session_paths(self):
        import om_admin_callers as callers

        record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': 222, 'start_ticks': '550'}))
        native = RunWriterNative(record, live=True)
        output = self.root / self.SESSION / 'tasks' / 'x.output'
        output.parent.mkdir(parents=True)
        output.touch()
        self.add_fenced_role(record, 222, native.old)
        self.add_proc(223, 222, exe=self.shell_bin, cmdline=['zsh', '-c', 'true'],
                      environ=[], fds=[output], tty=0)
        self.add_proc(224, 223, exe=self.shell_bin, cmdline=['omctl', 'tasks', 'result'], environ=[], tty=0)
        scratch = self.root / self.SESSION / 'scratchpad'
        sibling = self.add_proc(225, 222, exe=self.shell_bin, cmdline=['zsh', '-c', f'ls {scratch}'],
                                environ=[], tty=0)
        admin = types.SimpleNamespace(store=self.store, registered=['os'])
        peer = types.SimpleNamespace(pid=224, check=lambda: None)
        request = {'v': 1, 'op': 'work.result', 'id': 'tg-9001', 'text': 'The role check passed.',
                   'sender': {'handle': record['terminal'], 'pane': 'tab-old:leaf-old'}}
        descendant = rt.descendant
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, 'descendant',
                              side_effect=lambda pid, parent, **_: descendant(pid, parent, proc=self.proc)))
            result = tr.work_internal(admin, request, {'kind': 'orca-question'}, peer)
            self.assertTrue(result['recorded'], result)

            (sibling / 'cmdline').write_bytes(f'zsh\0-c\0tool --resume {self.SESSION}; ls {scratch}\0'.encode())
            with self.assertRaises(Refused):
                callers._role_sender(callers.CallerFlow(admin), request, peer)

    def test_fenced_reconcile_without_incarnation_refuses_to_close_a_reappearing_handle(self):
        native = RunWriterNative(self.record, live=True)
        native.old.pop('incarnationId')
        self.add_fenced_role(self.record, 222, native.old)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            reconciled = rt._reconcile_reopened(self.records, native, self.record, self.place, proc=self.proc)
            self.assertTrue(reconciled['ok'], reconciled)
            self.assertIsNone(reconciled['record']['incarnation'])
            native.old['incarnationId'] = 'unproved-after-reconcile'
            for action in ('park', 'retire'):
                refused = rt.lifecycle(action, 'director', store=self.store, native=native)
                self.assertFalse(refused['ok'], refused)
                self.assertEqual(refused['code'], 'terminal_state_unknown')
            self.assertEqual(native.mutations(), [])

    def test_first_fenced_launch_can_call_from_a_peer_without_pane_key(self):
        import shlex
        from om_admin_callers import CallerFlow, _role_sender

        store = st.Store(self.root / 'first-store', self.root / 'first-anchor' / 'instance')
        store.init()
        native = FakeNative(live=False)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            first = rt.lifecycle('start', 'director', store=store, native=native)
            record = first['record']
            self.assertIsNone(record['provider_process'])
            create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
            command = shlex.split(create[create.index('--command') + 1])
            self.add_proc(222, 100, exe=self.claude, cmdline=command[command.index(str(self.claude)):],
                          environ=self.pane_env(handle=record['terminal'], pane_key=None))
            flow = CallerFlow(types.SimpleNamespace(store=store, registered=[]), native=native)
            peer = types.SimpleNamespace(pid=223, check=Mock())
            with (patch.object(rt, 'descendant', side_effect=lambda pid, parent: (pid, parent) == (223, 222)),
                  self.assertLogs('om_admin_callers', level='WARNING') as logs):
                caller = _role_sender(flow, {'sender': {'handle': record['terminal'], 'pane': None}}, peer)
            self.assertEqual(caller['terminal'], record['terminal'])
            self.assertIn('paneKey missing', ' '.join(logs.output))

    def test_first_lead_admission_skips_an_unsettled_director(self):
        import shlex
        from om_admin_callers import CallerFlow, _role_sender

        class RefusingClose(FakeNative):
            def orca(self, *words, write=False, timeout=30):
                if words[:2] == ('terminal', 'close'):
                    return {'ok': False, 'outage': False, 'code': 'terminal_stop_live'}
                return super().orca(*words, write=write, timeout=timeout)

        class LeadNative(FakeNative):
            def orca(self, *words, write=False, timeout=30):
                reply = super().orca(*words, write=write, timeout=timeout)
                if words[:2] == ('terminal', 'create'):
                    reply['result']['terminal']['handle'] = 'term_first-lead'
                return reply

        store = st.Store(self.root / 'first-lead-store', self.root / 'first-lead-anchor' / 'instance')
        store.init()
        director = RefusingClose(live=False)
        native = LeadNative(project='pod', live=False)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            rt.lifecycle('start', 'director', store=store, native=director)
            retired = rt.lifecycle('retire', 'director', store=store, native=director)
            self.assertFalse(retired['ok'])
            self.assertTrue(rt.RoleRecords(store).get('director')['retire_close'])
            role = rt.lifecycle('start', 'lead', 'pod', store=store, native=native)['record']
            handle = role['terminal']
            create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
            argv = shlex.split(create[create.index('--command') + 1])
            self.add_proc(222, 100, exe=self.claude, cmdline=argv[argv.index(str(self.claude)):],
                          environ=self.pane_env(handle=handle, pane_key=None), cwd=role['worktree'])
            flow = CallerFlow(types.SimpleNamespace(store=store, registered=['pod']), native=native)
            peer = types.SimpleNamespace(pid=223, check=Mock())
            with (patch.object(rt, 'descendant', side_effect=lambda pid, parent: (pid, parent) == (223, 222)),
                  self.assertLogs('om_admin_callers', level='WARNING')):
                caller = _role_sender(flow, {'sender': {'handle': handle, 'pane': None}}, peer)
        self.assertEqual((caller['role'], caller['terminal']), ('lead', handle))

    def test_interrupted_resume_keeps_the_new_launch_nonce_when_orca_loses_its_pane(self):
        import shlex

        record = self.records.change('director', None, lambda row: row.update(state='parked'))
        native = RunWriterNative(record)
        native.run['coordinator_handle'] = None
        native.overrides[('terminal', 'show')] = lambda _: {'ok': False, 'code': 'runtime_timeout', 'outage': True}

        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            lost = rt.lifecycle('resume', 'director', store=self.store, native=native)
            self.assertFalse(lost['ok'], lost)
            pending = self.records.get('director')['pending']
            self.assertEqual(pending['action'], 'resume')
            self.assertNotEqual(pending['attempt'], record['status_nonce'])
            create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
            command = shlex.split(create[create.index('--command') + 1])
            self.add_proc(224, 100, exe=self.claude, cmdline=command[command.index(str(self.claude)):],
                          environ=self.pane_env(handle=native.new['handle'], pane_key=None))
            native.runtime = 'rt-restarted'
            native.panes.clear()
            native.overrides[('terminal', 'show')] = lambda _: {
                'ok': False, 'code': 'terminal_handle_stale', 'outage': False, '_meta': {'runtimeId': native.runtime},
            }
            native.calls.clear()
            recovered = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
        self.assertTrue(recovered['ok'], recovered)
        self.assertEqual(recovered['record']['status_nonce'], pending['attempt'])
        self.assertEqual(recovered['record']['provider_process'], {'pid': 224, 'start_ticks': '550'})
        self.assertIsNone(recovered['record']['pending'])
        self.assertEqual(native.mutations(), [])

    def test_interrupted_cold_boot_bring_back_recovers_the_launch_from_the_new_boot(self):
        import shlex

        old_boot = 'bbbbbbbb-1111-4111-8111-111111111111'
        record = self.records.change('director', None, lambda row: row.update(
            state='retired', boot_id=old_boot, orca_runtime='previous-runtime'))
        native = RunWriterNative(record)
        native.overrides[('terminal', 'show')] = lambda _: {'ok': False, 'code': 'runtime_timeout', 'outage': True}
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            stack.enter_context(patch.object(rt, '_bring_back_session', return_value=self.SESSION))
            lost = rt.lifecycle('bring-back', 'director', store=self.store, native=native, card_check=lambda: None,
                                card_target=rt.switch_card_binding(record, action='bring-back'))
            self.assertFalse(lost['ok'], lost)
            interrupted = self.records.get('director')
            self.assertEqual(interrupted['boot_id'], old_boot)
            pending = interrupted['pending']
            self.assertEqual(pending['boot_id'], self.BOOT)
            create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
            argv = shlex.split(create[create.index('--command') + 1])
            self.add_proc(225, 100, exe=self.claude, cmdline=argv[argv.index(str(self.claude)):],
                          environ=self.pane_env(handle=native.new['handle'], pane_key=None))
            native.runtime = 'rt-restarted'
            native.panes.clear()
            native.overrides[('terminal', 'show')] = lambda _: {
                'ok': False, 'code': 'terminal_handle_stale', 'outage': False, '_meta': {'runtimeId': native.runtime},
            }
            native.calls.clear()
            recovered = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
        self.assertTrue(recovered['ok'], recovered)
        self.assertEqual(recovered['record']['boot_id'], self.BOOT)
        self.assertEqual(recovered['record']['status_nonce'], pending['attempt'])
        self.assertEqual(recovered['record']['provider_process'], {'pid': 225, 'start_ticks': '550'})
        self.assertIsNone(recovered['record']['pending'])
        self.assertEqual(native.mutations(), [])

    def test_new_codex_role_proves_its_om_launch_without_orca_layout(self):
        import shlex

        codex = self.root / 'codex'
        codex.touch()
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        record = dict(self.record, requested_route=route, effective_route=route, session_reuse={'mode': 'started'})
        with (patch.object(rt, 'agent_executable', side_effect=lambda agent: str(codex if agent == 'codex' else self.claude)),
              patch('om_coordinator_launch.codex_runtime_paths', return_value=(codex, codex)),
              patch.object(rt.st, 'boot_id', return_value=self.BOOT),
              patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid()))):
            command = shlex.split(rt._role_launch_command(record))
            inherited = [word for word in command[1:command.index(str(codex))] if '=' in word]
            proc = self.add_proc(226, 100, exe=codex, cmdline=rt.provider_argv(record), environ=inherited)
            proved = rt.standing_role_process(record, proc=self.proc)
            self.assertEqual(proved['process'], {'pid': 226, 'start_ticks': '550'})
            self.assertIsNone(proved['pane_key'])
            (proc / 'environ').write_bytes(b'OM_BROWSER_SCOPE=none\0')
            with self.assertRaisesRegex(rt.RoleProblem, 'adopt-this-tab'):
                rt.standing_role_process(record, proc=self.proc)

    def test_legacy_codex_without_a_nonce_reconciles_without_taking_the_run(self):
        codex = self.root / 'codex'
        codex.touch()
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        record = self.records.change('director', None, lambda row: row.update(
            requested_route=route, effective_route=route, status_nonce=None,
            provider_process={'pid': 399, 'start_ticks': '549'},
            session_reuse={'mode': 'resumed', 'session': self.SESSION}))
        native = RunWriterNative(record)
        native.panes[native.new['handle']] = native.new
        native.run['coordinator_handle'] = None
        with (patch.object(rt, 'agent_executable', side_effect=lambda agent: str(codex if agent == 'codex' else self.claude)),
              patch('om_coordinator_launch.codex_runtime_paths', return_value=(codex, codex)),
              patch.object(rt.st, 'boot_id', return_value=self.BOOT),
              patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid()))):
            self.add_proc(227, 100, exe=codex, cmdline=rt.provider_argv(record),
                          environ=self.pane_env(handle=native.new['handle'], pane_key=None))
            adopted = rt._reconcile_reopened(self.records, native, record, self.place, proc=self.proc)
        self.assertTrue(adopted['ok'], adopted)
        self.assertIn('Orca Run holder missing or different', adopted['warnings'])
        self.assertEqual(adopted['record']['provider_process'], {'pid': 227, 'start_ticks': '550'})
        self.assertEqual(native.mutations(), [])
    def test_director_relaunch_prepares_only_a_fenced_exec_for_the_bound_shell(self):
        import shlex

        self.record = self.records.change('director', None, lambda row: row.update(
            orca_runtime='previous-runtime', run_generation=8,
            provider_process={'pid': 399, 'start_ticks': '549'}))
        for condition, expected in (
                ('ready', None),
                ('generation ahead', None),
                ('run holder null', None),
                ('no operator shell', 'rebind_caller_unverified'),
                ('foreign workspace', 'rebind_caller_unverified'),
                ('wrong pane key', None),
                ('previous handle not stale', None),
                ('extra tab', None),
                ('reconstructed #961 read-back hold', None),
                ('another holder', None),
                ('wrong generation', None),
                ('shell has another child', 'role_pane_occupied'),
                ('caller changed', 'rebind_binding_changed'),
                ('retired by lifecycle', 'rebind_record_unverified'),
                ('Claude still present', 'rebind_launch_unverified')):
            with self.subTest(condition=condition), contextlib.ExitStack() as stack:
                for context in self.host_patches():
                    stack.enter_context(context)
                native = RunWriterNative(self.record)
                pane = native.new.copy()
                if condition == 'foreign workspace':
                    pane['worktreePath'] += '-other'
                native.panes[pane['handle']] = pane
                native.run.update(coordinator_handle=pane['handle'], consumer_generation=9)
                if condition == 'generation ahead':
                    native.run['consumer_generation'] = 10
                if condition == 'reconstructed #961 read-back hold':
                    # The PES records generation 10, a null pane key and the hold
                    # message. The paired Orca replies are reconstructed: the first
                    # pair must pass to reach the confirmed check, where a null
                    # run-current reply can produce the reported hold.
                    native.run.update(consumer_generation=10, coordinator_pane_key=None)
                    current_replies = iter((native.reply(run=dict(native.run)), native.reply(run=None)))

                    def run_current(words):
                        self.assertEqual(words[words.index('--from') + 1], pane['handle'])
                        return next(current_replies)

                    native.overrides[('orchestration', 'run-current')] = run_current
                if condition == 'run holder null':
                    native.run['coordinator_handle'] = None
                if condition == 'another holder':
                    native.run['coordinator_handle'] = 'term_foreign'
                if condition == 'wrong generation':
                    native.run['consumer_generation'] = 7
                pane_key = pane['tabId'] + ':' + pane['leafId']
                env = self.pane_env(handle=pane['handle'], pane_key='other:leaf' if condition == 'wrong pane key'
                                    else pane_key, scope=None)
                if not (self.proc / '200').exists():
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=env, children=b'201')
                shell = self.proc / '200'
                (shell / 'environ').write_bytes(b'\0'.join(os.fsencode(word) for word in env) + b'\0')
                if condition == 'foreign workspace':
                    (shell / 'cwd').unlink()
                    (shell / 'cwd').symlink_to(self.root)
                else:
                    (shell / 'cwd').unlink()
                    (shell / 'cwd').symlink_to(self.place['worktree'])
                children = b'201 202' if condition == 'shell has another child' else b'201'
                (shell / 'task' / '200' / 'children').write_bytes(children)
                if condition == 'Claude still present':
                    self.add_proc(300, 200, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                                  environ=env, session=200, foreground=200)
                caller = rt.process_stat(200, proc=self.proc, include_session=True), 201
                caller_reads = stack.enter_context(patch.object(rt, '_relaunch_caller', return_value=caller))
                if condition == 'no operator shell':
                    caller_reads.side_effect = rt._rebind_hold('caller_unverified', 'Use the Director shell.')
                if condition == 'caller changed':
                    caller_reads.side_effect = [caller, (caller[0], 202)]
                stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))
                original_orca = native.orca

                def orca(*words, **kwargs):
                    if words[:2] == ('terminal', 'show') and self.record['terminal'] in words:
                        if condition == 'previous handle not stale':
                            return native.reply(terminal=dict(native.old, connected=False))
                        return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                                '_meta': {'runtimeId': native.runtime}}
                    answer = original_orca(*words, **kwargs)
                    if condition == 'extra tab' and '--include-visual-layouts' in words:
                        answer['result']['visualLayouts'][0]['root']['tabs'].append({'tabId': 'loose-tab'})
                    return answer

                native.orca = orca
                expected_record = self.record
                if condition == 'retired by lifecycle':
                    retired = self.run_action('retire', native)
                    self.assertTrue(retired['ok'], retired)
                    self.assertEqual(retired['record']['state'], 'retired')
                    expected_record = retired['record']
                    native.calls.clear()

                    def restore_record():
                        def restore(row):
                            row.clear()
                            row.update(self.record)

                        self.record = self.records.change('director', None, restore)

                    stack.callback(restore_record)
                if expected:
                    with self.assertRaises(rt.RoleProblem) as held:
                        rt._director_relaunch_command(self.records, native, proc=self.proc)
                    self.assertEqual(held.exception.code, expected)
                else:
                    argv = shlex.split(rt._director_relaunch_command(self.records, native, proc=self.proc))
                    self.assertEqual(argv[:2], ['exec', '/usr/bin/env'])
                    self.assertIn('OM_OWNER_SESSION', argv)
                    self.assertIn('OM_BROWSER_ROLE=Director', argv)
                    self.assertIn('OM_BROWSER_SCOPE=none', argv)
                    self.assertIn('ORCA_TERMINAL_HANDLE=' + pane['handle'], argv)
                    self.assertEqual(argv[argv.index('--resume') + 1], self.SESSION)
                    self.assertEqual(argv[argv.index('--autocompact') + 1], rt.CLAUDE_AUTOCOMPACT_WINDOW)
                    self.assertEqual(json.loads(argv[argv.index('--mcp-config') + 1]), {'mcpServers': {}})
                    self.assertIn('--strict-mcp-config', argv)
                self.assertFalse(any(write for _, write in native.calls))
                self.assertEqual(self.records.get('director'), expected_record)

    def test_director_relaunch_accepts_the_verified_idle_recorded_or_restored_pane(self):
        import shlex

        for condition, expected in (
                ('exited', None),
                ('recorded provider alive', 'role_session_live_elsewhere'),
                ('manual provider alive', 'rebind_launch_unverified'),
                ('manual provider wrong effort', 'rebind_route_mismatch'),
                ('foreign pane', None),
                ('unbound Run', None),
                ('restored retained Run', None),
                ('restored null pane key', None),
                ('restored empty pane key', None),
                ('restored contradictory readback key', None),
                ('restored foreign Run', None),
                ('restored foreign holder', None),
                ('restored missing PID with empty current', None),
                ('restored missing PID with bound Run', None),
                ('restored recorded provider alive', 'role_session_live_elsewhere')):
            with self.subTest(condition=condition), contextlib.ExitStack() as stack:
                self.setUp()
                restored = condition.startswith('restored ')
                runtime = 'previous-runtime' if restored else RunWriterNative.runtime
                process = None if 'missing PID' in condition else {'pid': 300, 'start_ticks': '550'}
                self.record = self.records.change('director', None, lambda row: row.update(
                    orca_runtime=runtime, provider_process=process))
                native = RunWriterNative(self.record)
                pane = native.new if restored or condition == 'foreign pane' else native.old
                native.panes[pane['handle']] = pane
                if restored:
                    pane.pop('agentIdentity')  # The restored pane is an idle shell.
                    if condition in ('restored null pane key', 'restored contradictory readback key'):
                        pane['paneKey'] = None
                    if condition == 'restored empty pane key':
                        pane['paneKey'] = ''
                    shown = dict(pane, paneKey='other:leaf') if condition == 'restored contradictory readback key' else pane
                    native.overrides[('terminal', 'show')] = lambda words: (
                        native.reply(terminal=shown) if pane['handle'] in words else
                        {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                         '_meta': {'runtimeId': native.runtime}})
                    if condition == 'restored foreign holder':
                        native.run['coordinator_handle'] = 'term_foreign'
                    if condition.endswith('bound Run'):
                        native.run['coordinator_handle'] = pane['handle']
                    current = dict(native.run)
                    if condition == 'restored foreign Run':
                        current['id'] = 'run_foreign'
                    if condition.endswith('empty current'):
                        current = None
                    native.overrides[('orchestration', 'run-current')] = lambda words: native.reply(run=current)
                if condition == 'unbound Run':
                    native.run['coordinator_handle'] = None
                pane_key = pane['tabId'] + ':' + pane['leafId']
                env = self.pane_env(handle=pane['handle'], pane_key=pane_key, scope=None)
                self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=env, children=b'201')
                if condition.endswith('recorded provider alive'):
                    self.add_proc(300, 1, exe=self.claude, cmdline=['claude'], environ=[], tty=0)
                if condition == 'manual provider alive':
                    self.add_proc(301, 200, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                                  environ=env, session=200, foreground=200)
                if condition == 'manual provider wrong effort':
                    wrong_route = dict(self.route, effort='high')
                    self.add_proc(301, 200, exe=self.claude, cmdline=self.fenced_claude_argv(route=wrong_route),
                                  environ=self.pane_env(), session=200, foreground=301)
                caller = rt.process_stat(200, proc=self.proc, include_session=True), 201
                for context in self.host_patches():
                    stack.enter_context(context)
                stack.enter_context(patch.object(rt, '_relaunch_caller', return_value=caller))
                stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))

                if expected:
                    with self.assertRaises(rt.RoleProblem) as held:
                        rt._director_relaunch_command(self.records, native, proc=self.proc)
                    self.assertEqual(held.exception.code, expected)
                    if condition == 'manual provider alive':
                        self.assertIn('sudo omctl tasks roles director adopt-this-tab', held.exception.message)
                else:
                    argv = shlex.split(rt._director_relaunch_command(self.records, native, proc=self.proc))
                    self.assertIn('ORCA_TERMINAL_HANDLE=' + pane['handle'], argv)
                    self.assertEqual(argv[argv.index('--resume') + 1], self.SESSION)
                    self.assertEqual(argv[argv.index('--autocompact') + 1], '330k')
                    self.assertIn('hooks', json.loads(argv[argv.index('--settings') + 1]))
                self.assertFalse(any(write for _, write in native.calls))
                self.assertEqual(self.records.get('director'), self.record)

    def test_explicit_director_reconcile_pins_only_the_fenced_same_pane_relaunch(self):
        record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': 300, 'start_ticks': '550'}))
        native = RunWriterNative(record, live=True)
        process = {'pid': 301, 'start_ticks': '551'}
        path = self.add_fenced_role(record, process['pid'], native.old, start_ticks=process['start_ticks'])
        argv = (path / 'cmdline').read_bytes()
        (path / 'cmdline').write_bytes(b'claude\0')
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)

            def reconcile():
                return rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True,
                                    director_relaunch=True)

            held = reconcile()
            self.assertEqual(held['code'], 'rebind_launch_unverified')
            self.assertEqual(self.records.get('director'), record)
            (path / 'cmdline').write_bytes(argv)
            native.run['coordinator_handle'] = None
            adopted = reconcile()
            self.assertIn('Orca Run holder missing or different', adopted['warnings'])
            native.run['coordinator_handle'] = record['terminal']
            verified = reconcile()
        self.assertEqual(adopted['code'], 'reconciled_rebound')
        self.assertEqual(adopted['record']['provider_process'], process)
        self.assertEqual(adopted['record']['provider_session'], self.SESSION)
        self.assertEqual(adopted['record']['runtime_history'][-1]['prior']['provider_process'],
                         record['provider_process'])
        self.assertEqual(verified['code'], 'reconciled_live')
        self.assertFalse(any(write for _, write in native.calls))

    def test_explicit_director_reconcile_claims_the_retained_run_after_restart(self):
        record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': 300, 'start_ticks': '550'}, orca_runtime='prior-runtime'))
        native = RunWriterNative(record)
        native.panes[native.new['handle']] = native.new
        native.run['coordinator_handle'] = 'term_foreign'
        process = {'pid': 301, 'start_ticks': '551'}
        self.add_fenced_role(record, process['pid'], native.new, start_ticks=process['start_ticks'])
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)

            def reconcile():
                return rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True,
                                    director_relaunch=True)

            warned = reconcile()
            self.assertTrue(warned['ok'], warned)
            self.assertIn('Orca Run holder missing or different', warned['warnings'])
            self.assertEqual(native.mutations(), [])
            self.records.change('director', None, lambda row: (row.clear(), row.update(record)))
            native.run.update(coordinator_handle=native.new['handle'], consumer_generation=record['run_generation'] + 1)
            adopted = reconcile()
        self.assertEqual(adopted['code'], 'reconciled_rebound')
        self.assertEqual(adopted['record']['provider_process'], process)
        self.assertEqual(adopted['record']['provider_session'], self.SESSION)
        self.assertEqual(adopted['record']['terminal'], native.new['handle'])
        self.assertEqual(adopted['record']['run_generation'], record['run_generation'] + 1)
        self.assertEqual(native.mutations(), [])

    def test_director_relaunch_run_reads_use_recorded_orca_reply_shapes(self):
        from om_admin_fam_pod import Native as PodNative

        native = RunWriterNative(self.record)
        native.run.update(coordinator_handle=native.new['handle'], consumer_generation=10, coordinator_pane_key=None)
        # These compact and full shapes were captured after the held attempts.
        # IDs and timestamps are fixture values. The unbound replies are reconstructed.
        compact_current = {'ok': True, 'result': {'runId': self.record['run'], 'objective': 'Director'}}
        removed_work = {
            'coverage': 'complete', 'recordedSince': '2026-01-01T00:00:00Z', 'tasks': 0,
            'dispatches': 0, 'workers': 0, 'terminals': 0, 'activeWorkersAtRemoval': 0, 'lastRemovedAt': None,
        }
        compact_show = {'ok': True, 'result': dict(compact_current['result'], removedWork=removed_work)}
        full_run = dict(native.run, objective='Director',
                        created_at='2026-01-01T00:00:00Z', updated_at='2026-01-01T00:01:00Z')
        full_show = dict(native.reply(run=full_run, removedWork=removed_work), id='test-show')
        full_current = dict(native.reply(run=full_run), id='test-current')
        no_holder_show = dict(native.reply(run=dict(full_run, coordinator_handle=None), removedWork=removed_work),
                              id='test-show')
        no_holder_current = dict(native.reply(run=None), id='test-current')
        previous_holder_show = dict(native.reply(
            run=dict(full_run, coordinator_handle=self.record['terminal']), removedWork=removed_work), id='test-show')

        for case, replies, expected, holder_state in (
                ('compact show', [compact_show], 'rebind_native_unavailable', None),
                ('compact current', [full_show, compact_current], 'rebind_native_unavailable', None),
                ('full pair', [full_show, full_current], None, None),
                ('full pair with no holder', [no_holder_show, no_holder_current], 'rebind_run_unverified', 'unbound'),
                ('full pair with previous holder', [previous_holder_show, no_holder_current],
                 'rebind_run_unverified', 'previous pane')):
            with self.subTest(case=case):
                responses = [(0, json.dumps(reply).encode(), b'') for reply in replies]
                args = rt.Native(), native.runtime, self.record, native.new
                with patch.object(PodNative, 'call', side_effect=responses) as transport:
                    if expected:
                        with self.assertRaises(rt.RoleProblem) as held:
                            rt._rebind_run(*args, confirmed=True)
                        self.assertEqual(held.exception.code, expected)
                        if holder_state:
                            self.assertEqual(
                                held.exception.detail,
                                f'Run holder: {holder_state}. Replacement pane: no Run. Run generation: 10.',
                            )
                    else:
                        self.assertEqual(rt._rebind_run(*args, confirmed=True), 10)
                calls = [call.args[0] for call in transport.call_args_list]
                commands = ['run-show', 'run-current'][:len(replies)]
                self.assertEqual([argv[2] for argv in calls], commands)
                for argv in calls:
                    self.assertIn('--full', argv)
                if len(replies) == 2:
                    self.assertEqual(calls[-1][calls[-1].index('--from') + 1], native.new['handle'])

    def test_director_relaunch_prints_pane_reconcile_guidance_on_stderr(self):
        args = ['director', 'relaunch-in-pane', 'apply']
        for command, outcome in (('exec claude', 0), (rt._rebind_hold('ambiguous', 'Extra pane.'), 1)):
            with (self.subTest(outcome=outcome),
                  patch.object(rt, '_director_relaunch_command',
                               side_effect=command if isinstance(command, Exception) else None,
                               return_value=command),
                  contextlib.redirect_stdout(io.StringIO()) as stdout,
                  contextlib.redirect_stderr(io.StringIO()) as stderr):
                self.assertEqual(rt.main(args), outcome)
                if outcome == 0:
                    self.assertEqual(stdout.getvalue(), 'exec claude\n')
                    self.assertIn('inside the relaunched Director pane', stderr.getvalue())
                    self.assertIn('sudo omctl tasks roles director reconcile apply --json', stderr.getvalue())
                else:
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertEqual(stderr.getvalue(), 'Director relaunch held. Extra pane.\n')

    def test_director_relaunch_caller_requires_sudo(self):
        with patch.object(rt.os, 'geteuid', return_value=1000):
            with self.assertRaises(rt.RoleProblem) as held:
                rt._relaunch_caller(self.proc)
        self.assertEqual(held.exception.code, 'rebind_caller_unverified')

    def test_director_relaunch_caller_requires_the_foreground_shell_to_read_the_pipe(self):
        from types import SimpleNamespace

        shell, outer, inner, launcher = 200, 201, 202, 203
        self.add_proc(shell, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=[], children=b'201')
        for pid, child in ((outer, inner), (inner, launcher)):
            self.add_proc(pid, pid - 1, exe=self.shell_bin, cmdline=['sudo'], environ=[],
                          children=str(child).encode())
        shell_fd = self.proc / str(shell) / 'fd' / '11'
        fifo = self.root / 'substitution'
        os.mkfifo(fifo)
        shell_fd.symlink_to(fifo)
        fdinfo = self.proc / str(shell) / 'fdinfo'
        fdinfo.mkdir()
        (fdinfo / '11').write_text('flags:\t00\n')
        process_rows = {
            shell: dict(pid=shell, parent=100, uid=1000, tty=42, group=shell, session=shell, foreground=shell),
            outer: dict(pid=outer, parent=shell, uid=0, tty=42, group=shell, session=shell, foreground=shell),
            inner: dict(pid=inner, parent=outer, uid=0, tty=43, group=inner, session=inner, foreground=inner),
            launcher: dict(pid=launcher, parent=inner, uid=0, tty=43, group=launcher, session=inner, foreground=inner),
        }
        sudo = SimpleNamespace(st_uid=0, st_mode=0o4755, st_dev=11, st_ino=22)
        sudo_paths = {pathlib.Path('/usr/bin/sudo'), self.proc / str(outer) / 'exe', self.proc / str(inner) / 'exe'}
        stat = pathlib.Path.stat

        def path_stat(path, *args, **kwargs):
            return sudo if path in sudo_paths else stat(path, *args, **kwargs)

        with (patch.object(rt.os, 'geteuid', return_value=0), patch.object(rt.os, 'getpid', return_value=launcher),
              patch.object(rt.os, 'fstat', return_value=fifo.stat()),
              patch.object(rt.c, 'uidgid', return_value=(1000, 1000)),
              patch.object(rt, 'process_stat', side_effect=lambda pid, **_: process_rows[pid]),
              patch.object(pathlib.Path, 'stat', path_stat)):
            self.assertEqual(rt._relaunch_caller(self.proc), (process_rows[shell], outer))
            for flags in (os.O_WRONLY, os.O_PATH):
                (fdinfo / '11').write_text(f'flags:\t{flags:o}\n')
                with self.assertRaises(rt.RoleProblem) as held:
                    rt._relaunch_caller(self.proc)
                self.assertEqual(held.exception.code, 'rebind_caller_unverified')
            (fdinfo / '11').write_text('flags:\t00\n')
            (self.proc / str(shell) / 'task' / str(shell) / 'children').write_bytes(b'201 299')
            with self.assertRaises(rt.RoleProblem) as held:
                rt._relaunch_caller(self.proc)
            self.assertEqual(held.exception.code, 'rebind_caller_unverified')

    def test_session_census_checks_oversized_owner_argv_without_truncating(self):
        session = 'abcdefab-2222-4333-8444-555555555555'
        record = dict(self.record, provider_session=session, requested_provider_session=session)
        path = self.add_proc(305, 1, exe=self.shell_bin, cmdline=['node', '-e', 'x' * 70000],
                             environ=[], tty=0, cwd=self.root)
        cmdline = path / 'cmdline'
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            self.assertTrue(rt._prove_session_absent(record))

            prefix = b'node\0-e\0'
            padding = b'x' * (65536 - len(prefix) - 9)
            cmdline.write_bytes(prefix + padding + session.upper().encode('ascii') + b'\0')
            self.assertFalse(rt._prove_session_absent(record))

            cmdline.write_bytes(b'')
            self.assertFalse(rt._prove_session_absent(record))

    def test_live_fenced_provider_returns_already_running_with_no_writes(self):
        self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                      tty=42, group=200, session=200, foreground=201, children=b'201')
        argv = rt.provider_argv(dict(self.record, session_reuse={'mode': 'resumed', 'session': self.SESSION}))
        self.add_proc(201, 200, exe=self.claude, cmdline=argv,
                      environ=self.pane_env(scope='none'), tty=42, group=201, session=200, foreground=201)
        self.record = self.records.change('director', None, lambda row: row.update(
            provider_process={'pid': 201, 'start_ticks': '550'}, pane_key='tab-old:leaf-old'))
        for action in ('resume', 'bring-back'):
            with self.subTest(action=action):
                native = RunWriterNative(self.record, live=True)
                result = self.run_action(action, native)
                self.assertTrue(result['ok'], result)
                self.assertEqual((result['code'], result['native_state']), ('already_running', 'live'))
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('director'), self.record)

        # Typed admin front dev.roles.resume also verifies the live fenced provider.
        native = RunWriterNative(self.record, live=True)
        admin = types.SimpleNamespace(store=self.store)
        op = self.store.create({'capability': 'dev.roles.resume', 'state': 'starting'})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, 'Native', return_value=native))
            front = rt._front_role(op, {'role': 'director'}, {}, admin=admin)
        self.assertTrue(front['ok'])
        self.assertEqual(front['role_result']['code'], 'already_running')
        self.assertEqual(native.mutations(), [])

    def test_shell_only_pane_with_positive_absence_relaunches_fenced_via_resume_bring_back_and_front(self):
        import shlex
        self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                      tty=42, group=200, session=200, foreground=200)
        for mode in ('resume', 'bring-back', 'front-resume', 'cli-resume'):
            with self.subTest(mode=mode):
                self.records.change('director', None, lambda row: (row.clear(), row.update(self.record)))
                native = RunWriterNative(self.record, live=True)
                if mode in ('resume', 'bring-back'):
                    result = self.run_action(mode, native)
                elif mode == 'front-resume':
                    admin = types.SimpleNamespace(store=self.store)
                    op = self.store.create({'capability': 'dev.roles.resume', 'state': 'starting'})
                    with contextlib.ExitStack() as stack:
                        for ctx in self.host_patches():
                            stack.enter_context(ctx)
                        stack.enter_context(patch.object(rt, 'Native', return_value=native))
                        front = rt._front_role(op, {'role': 'director'}, {}, admin=admin)
                    self.assertTrue(front['ok'], front)
                    result = front['role_result']
                else:
                    buf = io.StringIO()
                    with contextlib.ExitStack() as stack:
                        for ctx in self.host_patches():
                            stack.enter_context(ctx)
                        stack.enter_context(patch.object(rt.st, 'Store', return_value=self.store))
                        stack.enter_context(patch.object(rt, 'Native', return_value=native))
                        stack.enter_context(patch('sys.stdout', buf))
                        rc = rt.main(['director', 'resume', '--json', 'apply'])
                    self.assertEqual(rc, 0)
                    result = json.loads(buf.getvalue())

                self.assertTrue(result['ok'], result)
                self.assertEqual((result['code'], result['native_state']), ('started', 'live'))
                self.assertEqual(native.mutations(), [('terminal', 'close'), ('terminal', 'create'),
                                                      ('orchestration', 'run-use')])
                create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
                cmd = shlex.split(create[create.index('--command') + 1])
                self.assertIn('OM_BROWSER_SCOPE=none', cmd)
                self.assertIn('--strict-mcp-config', cmd)
                self.assertIn('--mcp-config', cmd)
                self.assertIn('--disallowed-tools', cmd)
                self.assertIn('--settings', cmd)
                self.assertEqual(cmd[cmd.index('--resume') + 1], self.SESSION)
                self.assertEqual(cmd[cmd.index('--model') + 1], self.route['model'])
                self.assertEqual(cmd[cmd.index('--effort') + 1], self.route['effort'])
                saved = self.records.get('director')
                self.assertEqual((saved['terminal'], saved['run'], saved['run_generation'], saved['provider_session']),
                                 (native.new['handle'], self.record['run'], 5, self.SESSION))
                self.assertEqual(saved['runtime_history'][-1]['exit']['kind'], 'terminal_close')

    def test_restored_director_adopts_generation_9_only_with_fences_and_one_tab(self):
        self.record = self.records.change('director', None, lambda row: row.update(
            orca_runtime='previous-runtime', run_generation=8))
        native = RunWriterNative(self.record)
        self.assertEqual(self.run_action('resume', native)['code'], 'rebind_operator_recovery_required')
        self.assertEqual(native.mutations(), [])
        native.panes[native.old['handle']] = dict(native.old, connected=False)
        self.assertEqual(self.run_action('resume', native)['code'], 'rebind_old_pane_unverified')
        native.panes.clear()
        restored = dict(native.old, handle='term_restored-role', incarnationId='inc-restored',
                        ptyId='pty-restored', tabId='tab-restored', leafId='leaf-restored')
        handle = restored['handle']
        native.panes[handle] = restored
        native.run.update(coordinator_handle=handle, consumer_generation=9)
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': native.runtime}}

        def show(words):
            shown_handle = words[words.index('--terminal') + 1]
            return stale if shown_handle == self.record['terminal'] else native.reply(terminal=native.panes[shown_handle])

        native.overrides[('terminal', 'show')] = show
        env = self.pane_env(handle=handle, pane_key='tab-restored:leaf-restored', scope=None)
        provider = self.add_proc(201, 100, exe=self.claude, cmdline=rt.provider_argv(dict(self.record, session_reuse={
                                     'mode': 'resumed', 'session': '99999999-2222-4333-8444-555555555555'})),
                                 environ=[*env, 'OM_BROWSER_SCOPE=none'], tty=42, foreground=201)
        reopened_provider = rt._reopened_provider

        def inspect(pane, **checks):
            return reopened_provider(pane, **checks, proc=self.proc)

        with patch.object(rt, '_reopened_provider', side_effect=inspect):
            # Different provider session on a restored pane must still be refused with zero mutations.
            wrong_session = '99999999-2222-4333-8444-555555555555'
            before_rec = self.records.change('director', None, lambda r: r.update(orca_session_id=self.SESSION))
            native.session = wrong_session
            refused = self.run_action('bring-back', native)
            self.assertEqual(refused['code'], 'rebind_session_mismatch')
            self.assertEqual(native.mutations(), [])
            self.assertEqual(self.records.get('director'), before_rec)
            native.session = self.SESSION
            self.record = self.records.change('director', None, lambda r: r.pop('orca_session_id', None))

            # Wrong MCP flags on a restored pane must still be refused with rebind_launch_unverified.
            (provider / 'cmdline').write_bytes(b'\0'.join(
                os.fsencode(w) for w in ['claude', '--resume', self.SESSION, '--strict-mcp-config',
                                         '--mcp-config', rt.EMPTY_CLAUDE_MCP_CONFIG]) + b'\0')
            refused_mcp = self.run_action('bring-back', native)
            self.assertEqual(refused_mcp['code'], 'rebind_launch_unverified')
            self.assertEqual(native.mutations(), [])
            self.assertEqual(self.records.get('director'), self.record)

            (provider / 'stat').write_text((provider / 'stat').read_text().replace('(proc) S', '(proc) Z'))
            draft = rt._role_launch_record('bring-back', self.record, self.place, self.route,
                                           self.SESSION, self.record['status_nonce'])
            self.add_fenced_role(draft, 202, restored)
            args = rt.provider_argv(draft)
            self.assertEqual(json.loads(args[args.index('--mcp-config') + 1]), {'mcpServers': {}})

            native.run['consumer_generation'] = 7
            warned = self.run_action('bring-back', native)
            self.assertTrue(warned['ok'], warned)
            self.assertIn('Orca Run generation missing, invalid or older than recorded', warned['warnings'])
            self.assertEqual(warned['record']['run_generation'], 8)
            self.records.change('director', None, lambda row: (row.clear(), row.update(self.record)))
            native.run['consumer_generation'] = 9
            card_check = unittest.mock.Mock()
            result = self.run_action('bring-back', native, card_check=card_check,
                                     card_target=rt.switch_card_binding(self.record, action='bring-back'))
            self.assertEqual(card_check.call_count, 2)

        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['run_generation'], 9)
        self.assertEqual(result['record']['terminal'], handle)
        self.assertEqual(result['record']['provider_session'], self.SESSION)
        self.assertEqual(native.mutations(), [])
        self.assertFalse(any(write for _, write in native.calls))
        self.assertEqual(list(native.panes), [handle])

    def test_resume_cannot_create_a_pane_if_orca_restarts_after_the_initial_probe(self):
        native = RunWriterNative(self.record)
        native.run['coordinator_handle'] = None
        runtimes = iter((native.runtime, 'new-runtime'))

        def restarted(_):
            native.runtime = next(runtimes)
            return native.reply(run=dict(native.run))

        native.overrides[('orchestration', 'run-show')] = restarted
        self.assertEqual(self.run_action('resume', native)['code'], 'run_runtime_unverified')
        self.assertEqual(native.mutations(), [])

    def test_resume_cannot_create_when_the_record_lacks_a_saved_runtime(self):
        self.record = self.records.change('director', None, lambda row: row.pop('orca_runtime'))
        native = RunWriterNative(self.record)
        run_replies = iter(({'ok': False, 'code': 'runtime_timeout'}, native.reply(run=native.run)))
        native.overrides[('orchestration', 'run-show')] = lambda _: next(run_replies)
        self.assertEqual(self.run_action('resume', native)['code'], 'run_runtime_unverified')
        self.assertEqual(native.mutations(), [])

    def test_confirmed_cold_boot_bring_back_admits_and_pins_the_new_runtime(self):
        import shlex

        self.record = self.records.change('director', None, lambda row: row.update(
            state='retired', boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime'))
        native = RunWriterNative(self.record)
        native.new['paneKey'] = None
        argv = []

        def create(words):
            cmd = shlex.split(words[words.index('--command') + 1])
            argv.extend(cmd[cmd.index(str(self.claude)):])
            native.panes[native.new['handle']] = native.new
            return native.reply(terminal=native.new)

        native.overrides[('terminal', 'create')] = create
        with (patch.object(rt, '_bring_back_session', return_value=self.SESSION),
              patch.object(rt, '_reopened_provider', return_value=({'pid': 201, 'start_ticks': '550'}, argv)),
              patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.SESSION})):
            result = self.run_action('bring-back', native, card_check=lambda: None,
                                     card_target=rt.switch_card_binding(self.record, action='bring-back'))
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['record']['orca_runtime'], native.runtime)
        self.assertEqual(result['record']['provider_session'], self.SESSION)
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_a_bring_back_after_an_orca_start_saves_the_pane_key_of_the_live_tab(self):
        """#1304 R1.5: four of six seats kept the key of their closed tab after the restart of Dec 24."""
        self.record = self.records.change('director', None, lambda row: row.update(pane_key='tab-old:leaf-old'))
        self.test_confirmed_cold_boot_bring_back_admits_and_pins_the_new_runtime()
        row = self.records.get('director', None)
        self.assertEqual((row['terminal'], row['pane_key']), ('term_new-role', 'tab-new:leaf-new'))

    def test_the_reconcile_preview_names_what_apply_then_changes_and_writes_nothing(self):
        """#1304 R1.5: terminal, incarnation and session were right after the restart of Dec 24; the pane key was not."""
        native = RunWriterNative(self.record, live=True)
        pane = native.old
        key, process = f"{pane['tabId']}:{pane['leafId']}", {'pid': 201, 'start_ticks': '550'}
        self.record = self.records.change('director', None, lambda row: row.update(
            state='running', pending=None, pane_key='tab-gone:leaf-gone', orca_runtime=native.runtime,
            provider_process=process, run_generation=3))
        seen = {'process': process, 'handle': pane['handle'], 'pane_key': key}

        def preview(*words):
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                self.assertEqual(rt.main(['director', 'reconcile', *words]), 0)
            return said.getvalue()

        with (patch.object(rt.st, 'boot_id', return_value=self.record['boot_id']), patch.object(rt.st, 'Store', return_value=self.store),
              patch.object(rt, 'Native', return_value=native), patch.object(rt, '_check_role_process'),
              patch.object(rt, 'standing_role_process', return_value=seen) as observed):
            changes = [{'field': 'pane_key', 'old': 'tab-gone:leaf-gone', 'new': key}]
            plan = json.loads(preview('--json'))
            self.assertEqual((plan['plan'], plan['changes'], plan['run_returned']), (True, changes, False))
            self.assertIn(f'  pane_key: tab-gone:leaf-gone -> {key}\n', preview())
            self.assertEqual((native.mutations(), self.records.get('director', None)), ([], self.record))
            applied = rt._reconcile_fenced_role(self.records, native, self.record, effect_check=None)
            self.assertEqual(applied['code'], 'reconciled_live', applied)
            row = self.records.get('director', None)
            self.assertEqual([{'field': name, 'old': self.record.get(name), 'new': row.get(name)}
                              for name in rt.RECONCILE_FIELDS if row.get(name) != self.record.get(name)], changes)
            self.assertIn('No field would change.', preview())
            with patch.dict(native.run, coordinator_handle='term_gone'):
                self.assertIn('Apply also tries to give it back.', preview())
            with patch.object(rt.RoleRecords, 'get', side_effect=PermissionError):
                self.assertIn('needs sudo', preview())
            observed.return_value = None
            plan = json.loads(preview('--json'))
            self.assertEqual((plan['changes'], plan['changes_unread'].split(':')[0]), (None, 'rebind_process_unverified'))
            self.records.change('director', None, lambda row: row.update(pending={'kind': 'role_launch'}))
            self.assertIn('only apply can tell', preview())
        self.assertEqual(native.mutations(), [])

    def test_confirmed_cold_boot_bring_back_holds_on_leftovers_or_runtime_drift(self):
        self.record = self.records.change('director', None, lambda row: row.update(
            state='retired', boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime'))
        target = rt.switch_card_binding(self.record, action='bring-back')
        for condition, expected in (
                ('disconnected pane', 'rebind_ambiguous'), ('layout-only tab', 'rebind_ambiguous'),
                ('tab appeared during authorization', 'rebind_ambiguous'),
                ('runtime changed during authorization', 'run_runtime_unverified')):
            with self.subTest(condition=condition):
                native = RunWriterNative(self.record)
                leftover = dict(native.new, connected=False)
                if condition == 'disconnected pane':
                    native.panes[leftover['handle']] = leftover
                original_orca = native.orca

                def list_with_layout(*words, **kwargs):
                    reply = original_orca(*words, **kwargs)
                    if words[:2] == ('terminal', 'list') and '--include-visual-layouts' in words:
                        reply['result']['visualLayouts'][0]['root']['tabs'].append({'tabId': 'saved-tab'})
                    return reply

                if condition == 'layout-only tab':
                    native.orca = list_with_layout
                checks = 0

                def authorize():
                    nonlocal checks
                    checks += 1
                    if checks == 2:
                        if condition == 'runtime changed during authorization':
                            native.runtime = 'new-runtime'
                        if condition == 'tab appeared during authorization':
                            native.orca = list_with_layout

                with patch.object(rt, '_bring_back_session', return_value=self.SESSION):
                    result = self.run_action('bring-back', native, card_check=authorize, card_target=target)
                self.assertEqual((result['outcome'], result['code']), ('held', expected), result)
                self.assertEqual(native.mutations(), [])
                self.assertIsNone(result['record'].get('pending'))

    def test_bare_unfenced_claude_resume_refuses_and_reports_without_writes(self):
        self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                      tty=42, group=200, session=200, foreground=201, children=b'201')
        # Bare `claude --resume <session>` without OS fences or OM_BROWSER_SCOPE.
        self.add_proc(201, 200, exe=self.claude, cmdline=[str(self.claude), '--resume', self.SESSION],
                      environ=self.pane_env(scope=None), tty=42, group=201, session=200, foreground=201)
        for action in ('resume', 'bring-back'):
            with self.subTest(action=action, variant='no_scope_no_flags'):
                native = RunWriterNative(self.record, live=True)
                result = self.run_action(action, native)
                self.assertEqual((result['outcome'], result['code']), ('held', 'rebind_launch_unverified'))
                self.assertIn('unfenced', result['message'].lower())
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('director'), self.record)

        # Even with inherited OM_BROWSER_SCOPE=none, missing MCP/settings flags still refuses.
        (self.proc / '201' / 'environ').write_bytes(b'\0'.join(os.fsencode(w) for w in self.pane_env(scope='none')) + b'\0')
        for action in ('resume', 'bring-back'):
            with self.subTest(action=action, variant='with_scope_no_mcp_flags'):
                native = RunWriterNative(self.record, live=True)
                result = self.run_action(action, native)
                self.assertEqual((result['outcome'], result['code']), ('held', 'rebind_launch_unverified'))
                self.assertEqual(native.mutations(), [])

    def test_foreign_session_busy_shell_session_elsewhere_and_unreadable_proc_hold_without_writes(self):
        cases = (
            'foreign_session', 'wrong_route', 'backgrounded_provider', 'shell_script',
            'shell_with_child', 'session_live_elsewhere_cmdline', 'session_live_elsewhere_fd',
            'recorded_pid_live', 'unreadable_owner_proc', 'missing_orca_main', 'toctou_before_close',
        )
        for case in cases:
            with self.subTest(case=case):
                for entry in list(self.proc.iterdir()):
                    if entry.name != '100':
                        import shutil
                        shutil.rmtree(entry)
                rec = dict(self.record)
                if case == 'recorded_pid_live':
                    rec['provider_process'] = {'pid': 350, 'start_ticks': '777'}
                    self.add_proc(350, 1, exe=self.claude, cmdline=[str(self.claude)], environ=[],
                                  tty=0, start_ticks='777', cwd=self.root)
                self.records.change('director', None, lambda row: (row.clear(), row.update(rec)))
                native = RunWriterNative(rec, live=True)

                if case == 'foreign_session':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=201, children=b'201')
                    self.add_proc(201, 200, exe=self.claude,
                                  cmdline=self.fenced_claude_argv(session='99999999-2222-4333-8444-555555555555'),
                                  environ=self.pane_env(scope='none'), tty=42, group=201, session=200, foreground=201)
                    expected_code = 'rebind_session_mismatch'
                elif case == 'wrong_route':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=201, children=b'201')
                    self.add_proc(201, 200, exe=self.claude,
                                  cmdline=self.fenced_claude_argv(route={'agent': 'claude', 'model': 'claude-sonnet-5-5',
                                                                         'effort': 'medium'}),
                                  environ=self.pane_env(scope='none'), tty=42, group=201, session=200, foreground=201)
                    expected_code = 'rebind_route_mismatch'
                elif case == 'backgrounded_provider':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200, children=b'201')
                    self.add_proc(201, 200, exe=self.claude, cmdline=[str(self.claude), '--resume', self.SESSION],
                                  environ=self.pane_env(scope=None), tty=42, group=201, session=200, foreground=200)
                    expected_code = 'rebind_launch_unverified'
                elif case == 'shell_script':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['zsh', '-c', 'sleep 60'],
                                  environ=self.pane_env(scope=None), tty=42, group=200, session=200, foreground=200)
                    expected_code = 'role_pane_occupied'
                elif case == 'shell_with_child':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200, children=b'250')
                    expected_code = 'role_pane_occupied'
                elif case == 'session_live_elsewhere_cmdline':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200)
                    self.add_proc(305, 1, exe=self.claude, cmdline=[str(self.claude), '--resume', self.SESSION],
                                  environ=[], tty=99, group=305, session=305, foreground=305, cwd=self.root)
                    expected_code = 'role_session_live_elsewhere'
                elif case == 'session_live_elsewhere_fd':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200)
                    rollout = self.root / f'rollout-2026-{self.SESSION}.jsonl'
                    rollout.touch()
                    self.add_proc(306, 1, exe=self.shell_bin, cmdline=['codex'], environ=[], tty=99,
                                  group=306, session=306, foreground=306, cwd=self.root, fds=[rollout])
                    expected_code = 'role_session_live_elsewhere'
                elif case == 'recorded_pid_live':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200)
                    expected_code = 'role_session_live_elsewhere'
                elif case == 'unreadable_owner_proc':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200)
                    bad = self.add_proc(310, 1, exe=self.shell_bin, cmdline=['-zsh'], environ=[], tty=0, cwd=self.root)
                    (bad / 'cmdline').unlink()
                    (bad / 'cmdline').mkdir()
                    expected_code = 'rebind_process_unverified'
                elif case == 'missing_orca_main':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200)
                    expected_code = 'provider_process_unverified'
                elif case == 'toctou_before_close':
                    self.add_proc(200, 100, exe=self.shell_bin, cmdline=['-zsh'], environ=self.pane_env(scope=None),
                                  tty=42, group=200, session=200, foreground=200)
                    calls = [0]
                    real_show = native.orca

                    def spawn_on_second_show(*words, write=False, timeout=30):
                        if words[:2] == ('terminal', 'show'):
                            calls[0] += 1
                            if calls[0] == 2:
                                self.add_proc(201, 200, exe=self.claude,
                                              cmdline=[str(self.claude), '--resume', self.SESSION],
                                              environ=self.pane_env(scope=None), tty=42, group=201,
                                              session=200, foreground=201)
                        return real_show(*words, write=write, timeout=timeout)

                    native.orca = spawn_on_second_show
                    expected_code = 'role_provider_unfenced'

                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    if case == 'missing_orca_main':
                        stack.enter_context(patch.object(rt, 'orca_service_group_before', return_value=None))
                    result = rt.lifecycle('resume', 'director', store=self.store, native=native)
                self.assertEqual((result['outcome'], result['code']), ('held', expected_code), result)
                self.assertEqual(native.mutations(), [])
                saved = self.records.get('director')
                self.assertIsNone(saved.get('pending'))
                self.assertEqual(saved['terminal'], rec['terminal'])

    def test_retire_records_exact_disconnected_unwritable_terminal_with_no_owner(self):
        for prior_close in (None, {'binding': rt.runtime_binding(self.record), 'attempt': 'b' * 32}):
            with self.subTest(prior_close=prior_close is not None):
                self.records.change('director', None, lambda row: (
                    row.clear(), row.update(self.record, retire_close=prior_close)))
                native = RunWriterNative(self.record, live=True)
                native.old.update(connected=False, writable=False)

                result = self.run_action('retire', native)

                self.assertEqual(result['code'], 'retired', result)
                self.assertEqual(native.mutations(), [])
                saved = self.records.get('director')
                self.assertNotIn('retire_close', saved)
                proof = saved['exit_proof']
                self.assertEqual(proof['kind'], 'terminal_disconnected_no_owner')
                self.assertEqual(proof['binding'], rt.runtime_binding(self.record))
                self.assertTrue(proof['readback']['provider_absent'])
                self.assertEqual(saved['runtime_history'][-1]['exit'], proof)

    def test_retire_disconnected_terminal_holds_on_unverified_exit(self):
        for case in ('connected', 'writable', 'writable_operator_close', 'missing_writable',
                     'other_incarnation', 'other_runtime',
                     'live_session', 'live_handle', 'live_pid', 'unreadable'):
            with self.subTest(case=case):
                record = dict(self.record)
                native = RunWriterNative(record, live=True)
                native.old.update(connected=False, writable=False)
                process = None
                expected = 'terminal_state_unknown'
                if case == 'connected':
                    native.old['connected'] = True
                    native.overrides[('terminal', 'close')] = lambda _: {
                        'ok': False, 'code': 'terminal_stop_live', 'outage': False}
                    expected = 'terminal_still_live'
                elif case in ('writable', 'writable_operator_close'):
                    native.old['writable'] = True
                    if case == 'writable_operator_close':
                        native.old['exitCause'] = {'kind': 'operator_close'}
                        record['retire_close'] = {'binding': rt.runtime_binding(record), 'attempt': 'b' * 32}
                elif case == 'missing_writable':
                    del native.old['writable']
                elif case == 'other_incarnation':
                    native.old['incarnationId'] = 'inc-other'
                elif case == 'other_runtime':
                    native.runtime = 'rt-other'
                else:
                    argv = ['claude', '--resume', self.SESSION] if case == 'live_session' else ['claude']
                    environ = self.pane_env(scope=None) if case == 'live_handle' else []
                    process = self.add_proc(305, 1, exe=self.claude, cmdline=argv, environ=environ,
                                            tty=0, cwd=self.root)
                    if case == 'live_pid':
                        record['provider_process'] = {'pid': 305, 'start_ticks': '550'}
                    elif case == 'unreadable':
                        (process / 'cmdline').unlink()
                        (process / 'cmdline').mkdir()
                self.records.change('director', None, lambda row: (row.clear(), row.update(record)))
                try:
                    result = self.run_action('retire', native)
                    self.assertEqual(result['code'], expected, result)
                    saved = self.records.get('director')
                    self.assertEqual(saved['state'], 'running')
                    self.assertNotIn('exit_proof', saved)
                    if case != 'connected':
                        self.assertEqual(native.mutations(), [])
                finally:
                    if process is not None:
                        shutil.rmtree(process)

    def test_unverified_retire_then_stale_handle_with_positive_absence_clears_marker_and_unblocks_reestablish(self):
        native = RunWriterNative(self.record, live=True)
        # Step 1: Retire close becomes unverified (e.g. post-close show reports disconnected without exitCause).
        disconnected = dict(native.old, connected=False)
        show_replies = [native.reply(terminal=native.old), native.reply(terminal=disconnected)]
        native.overrides[('terminal', 'show')] = lambda _: show_replies.pop(0)
        first = self.run_action('retire', native)
        self.assertEqual((first['outcome'], first['code']), ('unknown', 'terminal_close_unverified'))
        stuck = self.records.get('director')
        self.assertEqual(stuck['state'], 'running')
        self.assertIn('retire_close', stuck)
        self.assertEqual(stuck['retire_close']['binding'], rt.runtime_binding(self.record))

        # Step 2: Reestablish is held while retire_close remains set.
        held = self.run_action('reestablish', native)
        self.assertEqual((held['outcome'], held['code']), ('held', 'role_operation_pending'))

        # Step 3: Tab is gone (terminal_handle_stale + absent from complete inventory + positive /proc absence).
        native.panes.clear()
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False, 'message': 'handle expired'}
        native.overrides[('terminal', 'show')] = lambda _: stale
        native.calls.clear()
        retried = self.run_action('retire', native)
        self.assertTrue(retried['ok'], retried)
        self.assertEqual((retried['code'], retried['native_state']), ('retired', 'absent'))
        self.assertEqual(native.mutations(), [])  # No second close!
        retired = self.records.get('director')
        self.assertEqual(retired['state'], 'retired')
        self.assertNotIn('retire_close', retired)
        proof = retired['exit_proof']
        self.assertEqual(proof['kind'], 'terminal_stale_absent')
        self.assertEqual(proof['binding'], rt.runtime_binding(self.record))
        self.assertEqual(proof['readback']['terminal_show'], stale)
        self.assertEqual(proof['readback']['orca_runtime'], native.runtime)
        self.assertTrue(proof['readback']['inventory_absent'])
        self.assertTrue(proof['readback']['provider_absent'])
        self.assertEqual(proof['readback']['session'], self.SESSION)
        self.assertEqual(retired['runtime_history'][-1]['exit'], proof)

        # Step 4: Reestablish is no longer held by retire_close and binds the retained Run.
        del native.overrides[('terminal', 'show')]
        reestablished = self.run_action('reestablish', native)
        self.assertTrue(reestablished['ok'], reestablished)
        self.assertEqual(reestablished['code'], 'started')
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
        self.assertEqual(reestablished['record']['run'], self.record['run'])

    def test_retire_retry_settles_an_exact_operator_close_and_unblocks_reestablish(self):
        native = RunWriterNative(self.record, live=True)
        disconnected = dict(native.old, connected=False)
        show_replies = [native.reply(terminal=native.old), native.reply(terminal=disconnected)]
        native.overrides[('terminal', 'show')] = lambda _: show_replies.pop(0)
        self.assertEqual(self.run_action('retire', native)['code'], 'terminal_close_unverified')
        self.assertEqual(self.run_action('reestablish', native)['code'], 'role_operation_pending')
        stuck = self.records.get('director')
        closed = dict(disconnected, title='Director │ opus/med', exitCause={'kind': 'operator_close'})
        self.assertIsNone(rt._terminal_exit_kind(closed))
        native.calls.clear()

        native.overrides[('terminal', 'show')] = lambda _: native.reply(terminal=dict(closed, incarnationId='inc-other'))
        self.assertEqual(self.run_action('retire', native)['code'], 'terminal_state_unknown')
        self.assertEqual(self.records.get('director'), stuck)

        native.overrides[('terminal', 'show')] = lambda _: native.reply(terminal=closed)
        live = self.add_proc(305, 1, exe=self.claude, cmdline=['claude', '--resume', self.SESSION],
                             environ=[], tty=0, cwd=self.root)
        self.assertEqual(self.run_action('retire', native)['code'], 'terminal_state_unknown')
        self.assertEqual(self.records.get('director'), stuck)
        self.assertEqual(native.mutations(), [])
        (live / 'stat').write_text((live / 'stat').read_text().replace('(proc) S', '(proc) Z'))

        self.assertEqual(self.run_action('retire', native)['code'], 'retired')
        self.assertEqual(native.mutations(), [])
        retired = self.records.get('director')
        self.assertNotIn('retire_close', retired)
        self.assertEqual(retired['exit_proof']['kind'], 'terminal_operator_close')
        self.assertEqual(retired['exit_proof']['binding'], rt.runtime_binding(self.record))

        del native.overrides[('terminal', 'show')]
        reestablished = self.run_action('reestablish', native)
        self.assertEqual(reestablished['code'], 'started')
        self.assertEqual(reestablished['record']['run'], self.record['run'])

    def test_reestablish_proves_the_real_create_reply_with_terminal_show(self):
        native = RunWriterNative(self.record)
        self.records.change('director', None, lambda row: row.update(state='retired'))

        def create(_):
            native.panes[native.new['handle']] = native.new
            return native.reply(terminal={key: native.new[key] for key in
                                          ('handle', 'incarnationId', 'leafId', 'ptyId', 'tabId',
                                           'worktreeId', 'executionHostId')})

        native.overrides[('terminal', 'create')] = create
        result = self.run_action('reestablish', native)
        self.assertEqual(result['code'], 'started', result)
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_owner_reconcile_finishes_the_saved_director_reestablish_without_a_second_pane(self):
        native = RunWriterNative(self.record)
        native.run['coordinator_handle'] = None
        native.panes[native.new['handle']] = native.new
        prior = rt.runtime_binding(self.record)
        nonce = 'd' * 32
        pending = {'kind': 'role_launch', 'action': 'reestablish', 'runtime': native.runtime,
                   'run': self.record['run'], 'run_generation': 3, 'previous': prior, 'attempt': nonce,
                   'pane': {'terminal': native.new['handle'], 'incarnation': native.new['incarnationId'],
                            'orca_runtime': native.runtime, 'worktree': self.place['worktree']}}
        retired = self.records.change('director', None, lambda row: row.update(
            state='retired', pending=pending, exit_proof={
                'kind': 'terminal_operator_close', 'binding': prior,
                'readback': {'exit_cause': 'operator_close', 'provider_absent': True},
            }))
        session = 'bbbbbbbb-2222-4333-8444-555555555555'
        process = {'pid': 201, 'start_ticks': '550'}
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            draft = rt._role_launch_record('reestablish', retired, self.place, self.route, session, nonce)
            argv = rt.provider_argv(draft)
            self.assertEqual(argv[argv.index('--autocompact') + 1], '330k')
            evidence = stack.enter_context(patch.object(rt, '_reopened_provider', return_value=(process, argv)))
            governed = rt.lifecycle('reconcile', 'director', store=self.store, native=native)
            self.assertEqual(governed['code'], 'role_launch_pending')
            evidence.return_value = process, argv[:-1]
            held = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
            self.assertFalse(held['ok'])
            self.assertEqual(self.records.get('director'), retired)
            self.assertEqual(native.mutations(), [])
            # Tampered --autocompact window must fail exact argv check and preserve retired/pending state.
            tampered = list(argv)
            tampered[tampered.index('--autocompact') + 1] = '1000k'
            evidence.return_value = process, tampered
            tampered_res = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
            self.assertEqual(tampered_res['code'], 'rebind_launch_unverified')
            self.assertEqual(self.records.get('director'), retired)
            self.assertEqual(native.mutations(), [])
            evidence.return_value = process, argv
            native.new['ptyId'] = 'pty-other'
            self.records.change('director', None, lambda row: row['pending']['pane'].update(
                create_claims={'ptyId': 'pty-new'}))
            mismatch = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
            self.assertEqual(mismatch['code'], 'rebind_pane_unverified')
            self.assertEqual(native.mutations(), [])
            native.new['ptyId'] = 'pty-new'

            def lose_run_use_reply(_):
                native.run.update(coordinator_handle=native.new['handle'], consumer_generation=4)
                return {'ok': False, 'code': 'runtime_timeout'}

            native.overrides[('orchestration', 'run-use')] = lose_run_use_reply
            uncertain = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
            self.assertEqual((uncertain['outcome'], uncertain['code']), ('unknown', 'run_use_unverified'))
            self.assertTrue(self.records.get('director')['pending']['run_use'])
            restored = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)

        self.assertEqual(restored['code'], 'reconciled_reestablish', restored)
        self.assertEqual(native.mutations(), [('orchestration', 'run-use')])
        self.assertIsNone(restored['record']['pending'])
        self.assertEqual(restored['record']['provider_session'], session)
        self.assertEqual(restored['record']['provider_process'], process)

    def test_a_held_preflight_never_counts_as_a_sent_run_use(self):
        """#1178 a9.2: the last pane read fails, so nothing was sent and the healthy retry sends it."""
        def unread_at(native, number):
            seen = []

            def current(words):
                seen.append(1)
                if len(seen) == number:
                    return {'ok': False, 'code': 'runtime_unavailable'}
                held = native.run['coordinator_handle'] == words[words.index('--from') + 1]
                return native.reply(run=dict(native.run) if held else None)

            native.overrides[('orchestration', 'run-current')] = current

        with self.subTest('bring-back'):
            self.record = self.records.change('director', None, lambda row: row.update(
                state='retired', boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime'))
            native, argv = RunWriterNative(self.record), []
            unread_at(native, 2)

            def create(words):
                import shlex
                command = shlex.split(words[words.index('--command') + 1])
                argv.extend(command[command.index(str(self.claude)):])
                native.panes[native.new['handle']] = native.new
                return native.reply(terminal=native.new)

            native.overrides[('terminal', 'create')] = create
            with (patch.object(rt, '_bring_back_session', return_value=self.SESSION),
                  patch.object(rt, '_reopened_provider', return_value=({'pid': 201, 'start_ticks': '550'}, argv)),
                  patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.SESSION})):
                held = self.run_action('bring-back', native, card_check=lambda: None,
                                       card_target=rt.switch_card_binding(self.record, action='bring-back'))
                self.assertEqual((held['outcome'], native.mutations()), ('held', [('terminal', 'create')]), held)
                self.assertNotIn('run_use', self.records.get('director')['pending'])
                back = self.run_action('reconcile', native, rebind=True)
            self.assertTrue(back['ok'], back)
            self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
            self.assertIsNone(self.records.get('director')['pending'])

        with self.subTest('pending Director'):
            self.setUp()
            native = RunWriterNative(self.record)
            native.run['coordinator_handle'] = None
            native.panes[native.new['handle']] = native.new
            prior, nonce, session = rt.runtime_binding(self.record), 'd' * 32, 'bbbbbbbb-2222-4333-8444-555555555555'
            retired = self.records.change('director', None, lambda row: row.update(
                state='retired', pending={
                    'kind': 'role_launch', 'action': 'reestablish', 'runtime': native.runtime, 'run': self.record['run'],
                    'run_generation': 3, 'previous': prior, 'attempt': nonce,
                    'pane': {'terminal': native.new['handle'], 'incarnation': native.new['incarnationId'],
                             'orca_runtime': native.runtime, 'worktree': self.place['worktree']}},
                exit_proof={'kind': 'terminal_operator_close', 'binding': prior,
                            'readback': {'exit_cause': 'operator_close', 'provider_absent': True}}))
            unread_at(native, 2)
            with contextlib.ExitStack() as stack:
                for ctx in self.host_patches():
                    stack.enter_context(ctx)
                argv = rt.provider_argv(rt._role_launch_record('reestablish', retired, self.place, self.route, session, nonce))
                stack.enter_context(patch.object(rt, '_reopened_provider', return_value=({'pid': 201, 'start_ticks': '550'}, argv)))
                held = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
                self.assertEqual((held['outcome'], native.mutations()), ('held', []), held)
                self.assertNotIn('run_use', self.records.get('director')['pending'])
                back = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
            self.assertEqual((back['code'], native.mutations()), ('reconciled_reestablish', [('orchestration', 'run-use')]))

    def test_boot_presentation_writes_ask_for_their_authority_again(self):
        """#1178 a9.11: a stop after a launch, or before an already running role is named, leaves Orca's names alone."""
        from om_admin import Refusal

        stopped = []

        def effect_check():
            if stopped:
                raise Refusal('administration_stopped', 'Stopped.')

        names = lambda native: [words[:2] for words, write in native.calls if write and words[:2] in (
            ('worktree', 'set'), ('terminal', 'rename'))]
        with patch('sys.stderr', new_callable=io.StringIO):
            with self.subTest('launched'):
                native = self.closing_native(live=False)
                native.closed.clear()      # Orca forgot its old tab, so it is started in a new one.
                with (patch.object(rt, '_bring_back_session', return_value=self.SESSION),
                      patch.object(rt, '_launch_role', side_effect=lambda *_a, **_k: stopped.append(1) or self.records.change(
                        'director', None, lambda row: row.update(state='running', boot_id=self.BOOT)))):
                    result = self.run_action('bring-back', native, effect_check=effect_check)
                self.assertEqual((result['code'], names(native)), ('started', []), result)
            with self.subTest('already running'):
                self.setUp()
                stopped.clear()
                native = RunWriterNative(self.record, live=True)
                native.overrides[('terminal', 'show')] = lambda _words: stopped.append(1) or native.reply(terminal=native.old)
                with patch.object(rt, '_inspect_live_role_pane', return_value=('live_provider', None)):
                    with contextlib.ExitStack() as stack:
                        for ctx in self.host_patches()[:4]:
                            stack.enter_context(ctx)
                        stack.enter_context(patch.object(rt, 'settled_standing_role', return_value=False))
                        result = rt.lifecycle('bring-back', 'director', store=self.store, native=native,
                                              effect_check=effect_check)
                self.assertEqual((result['code'], names(native)), ('already_running', []), result)

    def test_bring_back_waits_for_agent_identity_within_budget_and_fails_if_unproved_or_changed(self):
        """#109 point 1: wait up to 15s for Orca to name agentIdentity on the freshly created pane; fail if never proved or changed."""
        import shlex

        def run_case(on_list):
            self.setUp()
            self.record = self.records.change('director', None, lambda row: row.update(
                state='retired', boot_id='bbbbbbbb-1111-4111-8111-111111111111', orca_runtime='previous-runtime'))
            native, argv = RunWriterNative(self.record), []
            created = [False]
            list_after_create = [0]
            now = [100.0]
            sleeps = []

            def fake_sleep(dt):
                sleeps.append(dt)
                now[0] += dt

            def create(words):
                command = shlex.split(words[words.index('--command') + 1])
                argv.extend(command[command.index(str(self.claude)):])
                native.new['agentIdentity'] = None
                native.panes[native.new['handle']] = native.new
                created[0] = True
                return native.reply(terminal=native.new)

            def term_list(words):
                if created[0]:
                    list_after_create[0] += 1
                    on_list(native, list_after_create[0])
                terminals = list(native.panes.values())
                layouts = [{'worktreePath': row['worktreePath'],
                            'root': {'type': 'group', 'tabs': [{'tabId': row['tabId']}]}}
                           for row in terminals]
                return native.reply(terminals=terminals, totalCount=len(terminals),
                                    truncated=False, hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                                    **({'visualLayouts': layouts} if '--include-visual-layouts' in words else {}))

            native.overrides[('terminal', 'create')] = create
            native.overrides[('terminal', 'list')] = term_list
            with (patch.object(rt, '_bring_back_session', return_value=self.SESSION),
                  patch.object(rt, '_reopened_provider', return_value=({'pid': 201, 'start_ticks': '550'}, argv)),
                  patch.object(rt, '_rebind_claude_status', return_value={'session_id': self.SESSION}),
                  patch.object(rt.time, 'monotonic', side_effect=lambda: now[0]),
                  patch.object(rt.time, 'sleep', side_effect=fake_sleep)):
                result = self.run_action('bring-back', native, card_check=lambda: None,
                                         card_target=rt.switch_card_binding(self.record, action='bring-back'))
            return result, native, sleeps

        with self.subTest('identity appears on third read'):
            def appear_third(native, n):
                if n >= 3:
                    native.new['agentIdentity'] = 'claude'

            res, native, sleeps = run_case(appear_third)
            self.assertTrue(res['ok'], res)
            self.assertEqual(len(sleeps), 2)
            self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
            self.assertIsNone(self.records.get('director')['pending'])

        with self.subTest('identity never appears'):
            res, native, sleeps = run_case(lambda _n, _k: None)
            self.assertEqual((res['outcome'], res['code']), ('held', 'rebind_pane_unverified'), res)
            self.assertEqual(native.mutations(), [('terminal', 'create')])
            self.assertGreaterEqual(sum(sleeps), rt.BRING_BACK_SETTLE_S)

        with self.subTest('wrong non-empty agentIdentity ends immediately'):
            def wrong_agent(native, _n):
                native.new['agentIdentity'] = 'codex'

            res, native, sleeps = run_case(wrong_agent)
            self.assertEqual((res['outcome'], res['code']), ('held', 'rebind_pane_unverified'), res)
            self.assertEqual(sleeps, [])
            self.assertEqual(native.mutations(), [('terminal', 'create')])

    def test_bring_back_session_names_exact_observation_mismatch_and_change_clears_stale_observation(self):
        """#109 point 2: refuse outdated session_observation with exact mismatch + next step; clear stale obs on session change."""
        place = rt.placement('lead', 'os')
        route = rt.default_route('lead', 'os')
        other_session = '22222222-2222-4222-8222-222222222222'
        base = {
            'state': 'parked', 'host': 'local', 'worktree': place['worktree'], 'branch': place['branch'],
            'terminal': 'term_lead-1', 'incarnation': 'inc-1', 'orca_runtime': 'rt-1',
            'requested_route': route, 'effective_route': route,
            'provider_session': self.SESSION, 'requested_provider_session': self.SESSION,
        }
        with self.subTest('mismatched session id'):
            rec = dict(base, session_observation={'id': other_session, 'source': 'provider_process',
                                                  'terminal': 'term_lead-1', 'incarnation': 'inc-1'})
            with self.assertRaises(rt.RoleProblem) as ctx:
                rt._bring_back_session(rec, place, route)
            self.assertEqual(ctx.exception.code, 'retained_binding_unproved')
            self.assertIn(other_session, ctx.exception.message)
            self.assertIn('omctl tasks roles lead os reconcile apply', ctx.exception.message)

        with self.subTest('mismatched terminal/incarnation'):
            rec = dict(base, session_observation={'id': self.SESSION, 'source': 'provider_process',
                                                  'terminal': 'term_old-gone', 'incarnation': 'inc-old'})
            with self.assertRaises(rt.RoleProblem) as ctx:
                rt._bring_back_session(rec, place, route)
            self.assertEqual(ctx.exception.code, 'retained_binding_unproved')
            self.assertIn('term_old-gone', ctx.exception.message)
            self.assertIn('omctl tasks roles lead os reconcile apply', ctx.exception.message)

        with self.subTest('change_locked clears stale session_observation when provider_session changes'):
            self.records.change('director', None, lambda row: row.update(
                provider_session=self.SESSION,
                session_observation={'id': self.SESSION, 'source': 'provider_process',
                                     'terminal': row['terminal'], 'incarnation': row['incarnation']},
            ))
            updated = self.records.change('director', None, lambda row: row.update(provider_session=other_session))
            self.assertNotIn('session_observation', updated)
            # Updating provider_session alongside a matching session_observation preserves it.
            with_obs = self.records.change('director', None, lambda row: row.update(
                provider_session=self.SESSION,
                session_observation={'id': self.SESSION, 'source': 'provider_process',
                                     'terminal': row['terminal'], 'incarnation': row['incarnation']},
            ))
            self.assertEqual(with_obs['session_observation']['id'], self.SESSION)

    def test_owner_reconcile_pending_director_reestablish_accepts_only_writer_argvs(self):
        foreign_flags = [
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{"foreign":{}}}',
            '--disallowed-tools', 'mcp__om-browser',
        ]
        writer_flags = rt.role_mcp_flags('director', 'claude')
        self.assertNotEqual(foreign_flags, writer_flags)

        for include_autocompact in (True, False):
            with self.subTest(include_autocompact=include_autocompact):
                self.setUp()
                native = RunWriterNative(self.record)
                native.run['coordinator_handle'] = None
                native.panes[native.new['handle']] = native.new
                prior = rt.runtime_binding(self.record)
                nonce = 'e' * 32
                pending = {'kind': 'role_launch', 'action': 'reestablish', 'runtime': native.runtime,
                           'run': self.record['run'], 'run_generation': 3, 'previous': prior, 'attempt': nonce,
                           'pane': {'terminal': native.new['handle'], 'incarnation': native.new['incarnationId'],
                                    'orca_runtime': native.runtime, 'worktree': self.place['worktree']}}
                retired = self.records.change('director', None, lambda row: row.update(
                    state='retired', pending=pending, exit_proof={
                        'kind': 'terminal_operator_close', 'binding': prior,
                        'readback': {'exit_cause': 'operator_close', 'provider_absent': True},
                    }))
                session = 'cccccccc-2222-4333-8444-555555555555'
                process = {'pid': 202, 'start_ticks': '551'}
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    draft = rt._role_launch_record('reestablish', retired, self.place, self.route, session, nonce)
                    projection = rt.provider_launch_projection(draft)
                    foreign_argv = [
                        rt.agent_executable('claude'),
                        *rt._claude_provider_args(draft, projection, include_autocompact=include_autocompact,
                                                  mcp_flags=foreign_flags),
                    ]
                    writer_argv = [
                        rt.agent_executable('claude'),
                        *rt._claude_provider_args(draft, projection, include_autocompact=include_autocompact,
                                                  mcp_flags=writer_flags,
                                                  status_interval=10 if include_autocompact else 1),
                    ]
                    accepted = rt._accepted_pending_director_argvs(draft)
                    self.assertEqual(len(accepted), 4)
                    self.assertIn(writer_argv[1:], accepted)
                    self.assertNotIn(foreign_argv[1:], accepted)
                    if include_autocompact:
                        self.assertEqual(writer_argv, rt.provider_argv(draft))
                        self.assertEqual(writer_argv[writer_argv.index('--autocompact') + 1], '330k')
                    else:
                        self.assertNotIn('--autocompact', writer_argv)
                        self.assertNotIn('--autocompact', foreign_argv)

                    with self.assertRaises(rt.RoleProblem):
                        rt._rebind_invocation('director', 'claude', foreign_argv)

                    # An extra server refuses recovery without changing the record or native state.
                    evidence = stack.enter_context(
                        patch.object(rt, '_reopened_provider', return_value=(process, foreign_argv)))
                    refused = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
                    self.assertEqual((refused['outcome'], refused['code']), ('held', 'rebind_launch_unverified'))
                    self.assertEqual(self.records.get('director'), retired)
                    self.assertEqual(native.mutations(), [])

                    # Unfenced invocation still refuses and preserves pending/retired state.
                    unfenced = writer_argv[:writer_argv.index('--strict-mcp-config')]
                    evidence.return_value = process, unfenced
                    held = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
                    self.assertEqual((held['outcome'], held['code']), ('held', 'rebind_launch_unverified'))
                    self.assertEqual(self.records.get('director'), retired)
                    self.assertEqual(native.mutations(), [])

                    # Both exact writer forms recover cleanly.
                    evidence.return_value = process, writer_argv
                    restored = rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)

                self.assertEqual(restored['code'], 'reconciled_reestablish', restored)
                self.assertEqual(native.mutations(), [('orchestration', 'run-use')])
                self.assertIsNone(restored['record']['pending'])
                self.assertEqual(restored['record']['provider_session'], session)
                self.assertEqual(restored['record']['provider_process'], process)

    def test_retire_stale_retry_holds_on_live_unknown_mismatched_or_incomplete_evidence(self):
        attempt = {'binding': rt.runtime_binding(self.record), 'attempt': 'b' * 32}
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False}
        cases = (
            'live_session_cmdline', 'live_session_fd', 'live_handle_env', 'live_recorded_pid',
            'unreadable_proc', 'missing_session', 'malformed_pid', 'truncated_inventory',
            'still_in_inventory', 'terminal_not_found', 'runtime_timeout',
            'mismatched_binding', 'concurrent_marker_change',
        )
        for case in cases:
            with self.subTest(case=case):
                for entry in list(self.proc.iterdir()):
                    if entry.name != '100':
                        import shutil
                        shutil.rmtree(entry)
                rec = dict(self.record, retire_close=dict(attempt))
                if case == 'live_recorded_pid':
                    rec['provider_process'] = {'pid': 350, 'start_ticks': '888'}
                    rec['retire_close'] = {'binding': rt.runtime_binding(rec), 'attempt': 'b' * 32}
                    self.add_proc(350, 1, exe=self.claude, cmdline=[str(self.claude)], environ=[],
                                  tty=0, start_ticks='888', cwd=self.root)
                elif case == 'missing_session':
                    rec['provider_session'] = None
                    rec['requested_provider_session'] = None
                    rec['retire_close'] = {'binding': rt.runtime_binding(rec), 'attempt': 'b' * 32}
                elif case == 'malformed_pid':
                    rec['provider_process'] = {'pid': 'bad'}
                    rec['retire_close'] = {'binding': rt.runtime_binding(rec), 'attempt': 'b' * 32}
                elif case == 'mismatched_binding':
                    rec['retire_close'] = {'binding': dict(rt.runtime_binding(rec), incarnation='other-inc'),
                                           'attempt': 'b' * 32}
                self.records.change('director', None, lambda row: (row.clear(), row.update(rec)))
                native = RunWriterNative(rec, live=case == 'still_in_inventory')
                native.overrides[('terminal', 'show')] = lambda _: (
                    {'ok': False, 'code': 'terminal_not_found', 'outage': False} if case == 'terminal_not_found'
                    else {'ok': False, 'code': 'runtime_timeout', 'outage': True} if case == 'runtime_timeout'
                    else stale
                )
                if case == 'live_session_cmdline':
                    self.add_proc(301, 1, exe=self.claude, cmdline=[str(self.claude), '--resume', self.SESSION],
                                  environ=[], tty=0, cwd=self.root)
                elif case == 'live_session_fd':
                    rollout = self.root / f'rollout-2026-{self.SESSION}.jsonl'
                    rollout.touch()
                    self.add_proc(302, 1, exe=self.shell_bin, cmdline=['codex'], environ=[], tty=0,
                                  cwd=self.root, fds=[rollout])
                elif case == 'live_handle_env':
                    self.add_proc(303, 1, exe=self.shell_bin, cmdline=['-zsh'],
                                  environ=[f'ORCA_TERMINAL_HANDLE={rec["terminal"]}'], tty=0, cwd=self.root)
                elif case == 'unreadable_proc':
                    bad = self.add_proc(304, 1, exe=self.shell_bin, cmdline=['-zsh'], environ=[], tty=0, cwd=self.root)
                    (bad / 'cmdline').unlink()
                    (bad / 'cmdline').mkdir()
                elif case == 'truncated_inventory':
                    native.overrides[('terminal', 'list')] = lambda _: native.reply(
                        terminals=[], totalCount=0, truncated=True,
                        hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                    )
                elif case == 'concurrent_marker_change':
                    other_marker = {'binding': rt.runtime_binding(rec), 'attempt': 'c' * 32}

                    def mutate_on_list(_):
                        self.records.change('director', None, lambda row: row.update(retire_close=other_marker))
                        return native.reply(terminals=[], totalCount=0, truncated=False,
                                            hostScope={'hostIds': ['local'], 'omittedHostIds': []})

                    native.overrides[('terminal', 'list')] = mutate_on_list

                result = self.run_action('retire', native)
                self.assertFalse(result['ok'], result)
                self.assertEqual(native.mutations(), [])
                saved = self.records.get('director')
                self.assertEqual(saved['state'], 'running')
                self.assertIn('retire_close', saved)
                if case == 'mismatched_binding':
                    self.assertEqual((result['outcome'], result['code']), ('held', 'retire_close_binding_mismatch'))
                    self.assertEqual(native.calls, [])
                elif case == 'concurrent_marker_change':
                    self.assertEqual((result['outcome'], result['code']), ('held', 'role_record_changed'))
                    self.assertEqual(saved['retire_close']['attempt'], 'c' * 32)
                elif case == 'runtime_timeout':
                    self.assertEqual((result['outcome'], result['code']), ('unknown', 'terminal_state_unknown'))
                else:
                    self.assertEqual((result['outcome'], result['code']), ('unknown', 'terminal_close_unverified'))


    def _make_lead_record_923(self, *, state='running', run_generation=6):
        place = rt.placement('lead', 'os')
        route = dict(rt.ROUTES['lead'])
        row = {
            'schema': 'ce-role/v1',
            'role': 'lead',
            'project': 'os',
            'title': 'Lead: os',
            'worktree': place['worktree'],
            'branch': place['branch'],
            'host': 'local',
            'boot_id': self.BOOT,
            'orca_runtime': 'previous-runtime',
            'terminal': 'term_ba62c2ce',
            'incarnation': 'inc-old-lead',
            'run': 'run_16e085292d3e',
            'run_generation': run_generation,
            'state': state,
            'pending': None,
            'retire_close': None,
            'session_conflict': None,
            'requested_route': route,
            'effective_route': route,
            'provider_session': self.SESSION,
            'requested_provider_session': self.SESSION,
            'provider_process': None,
            'status_nonce': 'b' * 32,
            'parent': None,
            'runtime_history': [],
            'updated_at': 1.0,
        }
        self.records.change('lead', 'os', lambda r: (r.clear(), r.update(row)), create=row)
        return self.records.get('lead', 'os'), place

    def _restored_native_923(self, record, *, new_handle='term_bb684d8e', holder=None, generation=7):
        native = RunWriterNative(record)
        native.panes.clear()
        restored = dict(
            native.old,
            handle=new_handle,
            incarnationId='inc-restored-' + new_handle,
            ptyId='pty-restored-' + new_handle,
            tabId='tab-restored-' + new_handle,
            leafId='leaf-restored-' + new_handle,
            worktreePath=record['worktree'],
            connected=True,
            orphaned=False,
        )
        native.panes[new_handle] = restored
        pane_key = restored['tabId'] + ':' + restored['leafId']
        native.run.update(
            coordinator_handle=holder,
            coordinator_pane_key=(pane_key if holder == new_handle else None),
            consumer_generation=generation,
        )
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': native.runtime}}

        def show(words):
            shown_handle = words[words.index('--terminal') + 1]
            return stale if shown_handle == record['terminal'] else native.reply(terminal=native.panes[shown_handle])

        native.overrides[('terminal', 'show')] = show
        native.overrides[('orchestration', 'run-use')] = lambda words: (
            native.run.update(
                coordinator_handle=words[words.index('--from') + 1],
                coordinator_pane_key=pane_key,
                consumer_generation=native.run['consumer_generation'] + 1,
            ) or native.reply(run=dict(native.run))
        )
        return native, restored

    def test_c1_unfenced_restored_lead_refuses_both_retained_and_foreign_session(self):
        rec, place = self._make_lead_record_923(run_generation=6)
        native, restored = self._restored_native_923(rec, holder='term_bb684d8e', generation=7)
        handle = restored['handle']
        pane_key = restored['tabId'] + ':' + restored['leafId']
        env = self.pane_env(handle=handle, pane_key=pane_key, scope=None)
        other_session = '99999999-2222-4333-8444-555555555555'
        prov = self.add_proc(301, 100, exe=self.claude, cmdline=['claude', '--resume', other_session],
                             environ=env, tty=42, foreground=301, cwd=place['worktree'])
        orig_reopened = rt._reopened_provider

        def inspect(pane, **checks):
            return orig_reopened(pane, **checks, proc=self.proc)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
            # Different Orca session on an unfenced restored lead must be refused.
            rec_with_orca = dict(rec, orca_session_id=self.SESSION)
            native.session = other_session
            refused = rt._reconcile_reopened(self.records, native, rec_with_orca, place)
            self.assertFalse(refused['ok'])
            self.assertEqual(refused['code'], 'rebind_launch_unverified')
            self.assertEqual(self.records.get('lead', 'os')['terminal'], 'term_ba62c2ce')

            # The same provider session still needs the OS launch fences.
            native.session = self.SESSION
            (prov / 'cmdline').write_bytes(b'\0'.join(
                os.fsencode(w) for w in ['claude', '--resume', self.SESSION]) + b'\0')
            refused = rt._reconcile_reopened(self.records, native, rec, place)
            self.assertFalse(refused['ok'])
            self.assertEqual(refused['code'], 'rebind_launch_unverified')
            self.assertIn('adopt-this-tab', refused['message'])
            self.assertEqual(self.records.get('lead', 'os')['terminal'], 'term_ba62c2ce')

    def test_c4_run_generation_ahead_and_retired_lead_and_null_holder_adopted(self):
        # 1) Retired-by-accident lead whose Run generation moved ahead (6 -> 8): re-adopted without relaunch.
        rec, place = self._make_lead_record_923(state='retired', run_generation=6)
        native, restored = self._restored_native_923(rec, new_handle='term_a6a3ee2b', holder='term_a6a3ee2b', generation=8)
        pane_key = restored['tabId'] + ':' + restored['leafId']
        env = self.pane_env(handle=restored['handle'], pane_key=pane_key, scope=None)
        self.add_fenced_role(rec, 302, restored)
        orig_reopened = rt._reopened_provider

        def inspect(pane, **checks):
            return orig_reopened(pane, **checks, proc=self.proc)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
            adopted = rt._reconcile_reopened(self.records, native, rec, place)
            self.assertTrue(adopted['ok'], adopted)
            self.assertEqual(adopted['code'], 'reconciled_rebound')
            saved = self.records.get('lead', 'os')
            self.assertEqual(saved['state'], 'running')
            self.assertEqual(saved['terminal'], 'term_a6a3ee2b')
            self.assertEqual(saved['run_generation'], 8)

        # 2) Director with Run holder null (dropped on restart): reconcile binds via run-use and adopts!
        dir_rec = self.records.change('director', None, lambda r: r.update(
            orca_runtime='previous-runtime', run_generation=9))
        dir_native, dir_restored = self._restored_native_923(dir_rec, new_handle='term_dirnew', holder=None, generation=9)
        dir_pk = dir_restored['tabId'] + ':' + dir_restored['leafId']
        dir_rec = self.records.change('director', None, lambda row: row.update(
            provider_session='22222222-2222-4222-8222-222222222222',
            requested_provider_session='22222222-2222-4222-8222-222222222222'))
        self.add_fenced_role(dir_rec, 303, dir_restored)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
            dir_adopted = rt._reconcile_reopened(self.records, dir_native, dir_rec, self.place)
            self.assertTrue(dir_adopted['ok'], dir_adopted)
            self.assertEqual(dir_adopted['code'], 'reconciled_rebound')
            dir_saved = self.records.get('director')
            self.assertEqual(dir_saved['terminal'], 'term_dirnew')
            self.assertEqual(dir_saved['run_generation'], 9)
            self.assertIsNone(dir_native.run['coordinator_handle'])
            self.assertEqual(dir_native.mutations(), [])
            self.assertIn('Orca Run holder missing or different', dir_adopted['warnings'])

            # c5: After adoption, _role_sender verifies both the Director and the lead.
            from types import SimpleNamespace
            import om_admin_callers as callers
            fake_admin = SimpleNamespace(store=self.store, registered=['os'])
            fake_peer = SimpleNamespace(check=lambda: None, pid=303)
            dir_flow = callers.CallerFlow(fake_admin, roles=self.records, native=dir_native)
            with patch('om_owner_requests.verify_sender',
                       return_value={'handle': 'term_dirnew', 'worktreePath': self.place['worktree']}):
                verified_dir = callers._role_sender(
                    dir_flow, {'sender': {'handle': 'term_dirnew', 'pane': dir_pk}}, fake_peer)
            self.assertEqual(verified_dir['role'], 'director')
            self.assertEqual(verified_dir['terminal'], 'term_dirnew')

            fake_peer.pid = 302
            lead_flow = callers.CallerFlow(fake_admin, roles=self.records, native=native)
            with patch('om_owner_requests.verify_sender',
                       return_value={'handle': 'term_a6a3ee2b', 'worktreePath': place['worktree']}):
                verified_lead = callers._role_sender(
                    lead_flow, {'sender': {'handle': 'term_a6a3ee2b', 'pane': pane_key}}, fake_peer)
            self.assertEqual(verified_lead['role'], 'lead')
            self.assertEqual(verified_lead['terminal'], 'term_a6a3ee2b')

    def test_c_auto_recover_standing_roles_brings_director_and_lead_back(self):
        lead_rec, lead_place = self._make_lead_record_923(run_generation=6)
        lead_rec = self.records.change('lead', 'os', lambda row: row.update(
            provider_session='22222222-2222-4222-8222-222222222222',
            requested_provider_session='22222222-2222-4222-8222-222222222222'))
        dir_rec = self.records.change('director', None, lambda r: r.update(
            orca_runtime='previous-runtime', run_generation=9))
        native, dir_restored = self._restored_native_923(dir_rec, new_handle='term_dir923', holder=None, generation=9)
        lead_restored = dict(
            dir_restored,
            handle='term_lead923',
            incarnationId='inc-lead923',
            ptyId='pty-lead923',
            tabId='tab-lead923',
            leafId='leaf-lead923',
            worktreeId='repo::' + lead_place['worktree'],
            worktreePath=lead_place['worktree'],
        )
        native.panes['term_lead923'] = lead_restored
        runs = {
            dir_rec['run']: dict(native.run, id=dir_rec['run'], coordinator_handle='term_dir923',
                                 coordinator_pane_key=dir_restored['tabId'] + ':' + dir_restored['leafId'],
                                 consumer_generation=9),
            lead_rec['run']: dict(native.run, id=lead_rec['run'], coordinator_handle='term_lead923',
                                  coordinator_pane_key='tab-lead923:leaf-lead923', consumer_generation=7),
        }
        orig_orca = native.orca

        def multi_orca(*words, **kwargs):
            if words[:2] == ('terminal', 'show'):
                h = words[words.index('--terminal') + 1]
                if h in (dir_rec['terminal'], lead_rec['terminal']):
                    return {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                            '_meta': {'runtimeId': native.runtime}}
                return native.reply(terminal=native.panes[h])
            if words[:2] == ('terminal', 'list'):
                return native.reply(
                    terminals=list(native.panes.values()),
                    totalCount=len(native.panes),
                    truncated=False,
                    hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                    visualLayouts=[
                        {'worktreePath': self.place['worktree'], 'worktreeId': dir_restored['worktreeId'],
                         'root': {'type': 'group', 'tabs': [{'tabId': dir_restored['tabId']}]}},
                        {'worktreePath': lead_place['worktree'], 'worktreeId': lead_restored['worktreeId'],
                         'root': {'type': 'group', 'tabs': [{'tabId': lead_restored['tabId']}]}},
                    ],
                )
            if words[:2] == ('worktree', 'show'):
                sel = words[words.index('--worktree') + 1]
                if lead_place['worktree'] in sel:
                    return native.reply(worktree={
                        'path': lead_place['worktree'], 'id': lead_restored['worktreeId'],
                        'branch': lead_rec['branch'], 'hostId': 'local', 'instanceId': 'inst-lead',
                        'isMainWorktree': False,
                    })
                return native.reply(worktree={
                    'path': self.place['worktree'], 'id': dir_restored['worktreeId'],
                    'branch': dir_rec['branch'], 'hostId': 'local', 'instanceId': 'inst-dir',
                    'isMainWorktree': False,
                })
            if words[:2] == ('orchestration', 'run-show'):
                rid = words[words.index('--id') + 1]
                return native.reply(run=dict(runs[rid]))
            if words[:2] == ('orchestration', 'run-current'):
                h = words[words.index('--from') + 1]
                found = next((dict(r) for r in runs.values() if r['coordinator_handle'] == h), None)
                return native.reply(run=found)
            if words[:2] == ('orchestration', 'run-use'):
                rid = words[words.index('--id') + 1]
                h = words[words.index('--from') + 1]
                p = native.panes[h]
                runs[rid]['coordinator_handle'] = h
                runs[rid]['coordinator_pane_key'] = p['tabId'] + ':' + p['leafId']
                runs[rid]['consumer_generation'] += 1
                return native.reply(run=dict(runs[rid]))
            if words[:2] == ('worktree', 'list'):
                return native.reply(worktrees=[
                    {'id': 'repo::' + self.place['worktree'], 'instanceId': 'inst-dir',
                     'path': self.place['worktree'], 'branch': dir_rec['branch'], 'executionHostId': 'local'},
                    {'id': 'repo::' + lead_place['worktree'], 'instanceId': 'inst-lead',
                     'path': lead_place['worktree'], 'branch': lead_rec['branch'], 'executionHostId': 'local'},
                ])
            return orig_orca(*words, **kwargs)

        native.orca = multi_orca
        self.registry.register(dir_rec['run'], 'term_dir923')
        self.registry.register(lead_rec['run'], 'term_lead923')
        self.add_fenced_role(dir_rec, 310, dir_restored)
        self.add_fenced_role(lead_rec, 311, lead_restored)
        orig_reopened = rt._reopened_provider

        def inspect(pane, **checks):
            return orig_reopened(pane, **checks, proc=self.proc)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
            res = rt.recover_standing_roles(self.store, native, proc=self.proc)
            self.assertTrue(res['ok'], res)
            by_role = {(i['role'], i['project']): i for i in res['items']}
            self.assertEqual(by_role[('director', 'os')]['status'], 'back')
            self.assertEqual(by_role[('director', 'os')]['handle'], 'term_dir923')
            self.assertEqual(by_role[('lead', 'os')]['status'], 'back')
            self.assertEqual(by_role[('lead', 'os')]['handle'], 'term_lead923')
            self.assertEqual(native.mutations(), [])

    def test_c1_c4_fail_closed_owner_session_live_prior_and_older_unbound_generation(self):
        rec, place = self._make_lead_record_923(run_generation=6)
        # An older unbound Run warns while the fenced provider reconciles without a Run transfer.
        native_old_gen, restored = self._restored_native_923(rec, new_handle='term_oldgen', holder=None, generation=5)
        pk = restored['tabId'] + ':' + restored['leafId']
        prov = self.add_fenced_role(rec, 320, restored)
        env = self.pane_env(handle=restored['handle'], pane_key=pk)
        orig_reopened = rt._reopened_provider

        def inspect(pane, **checks):
            return orig_reopened(pane, **checks, proc=self.proc)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
            res_old = rt._reconcile_reopened(self.records, native_old_gen, rec, place)
            self.assertTrue(res_old['ok'], res_old)
            self.assertIn('Orca Run generation missing, invalid or older than recorded', res_old['warnings'])
            self.records.change('lead', 'os', lambda row: (row.clear(), row.update(rec)))
            self.assertEqual(native_old_gen.mutations(), [])

            # 2) OM_OWNER_SESSION=1 on cross-runtime unfenced pane must still be refused!
            (prov / 'environ').write_bytes(b'\0'.join(
                os.fsencode(w) for w in [*env, 'OM_OWNER_SESSION=1']) + b'\0')
            native_owner, _ = self._restored_native_923(rec, new_handle='term_oldgen', holder='term_oldgen', generation=7)
            res_owner = rt._reconcile_reopened(self.records, native_owner, rec, place)
            self.assertEqual(res_owner['code'], 'rebind_launch_unverified')
            self.assertEqual(native_owner.mutations(), [])

            # 3) Live prior provider_process must still be refused on cross-runtime unfenced adoption!
            (prov / 'environ').write_bytes(b'\0'.join(os.fsencode(w) for w in env) + b'\0')
            self.add_proc(321, 1, exe=self.claude, cmdline=['claude'], environ=[],
                          tty=0, start_ticks='999', cwd=place['worktree'])
            rec_with_proc = self.records.change('lead', 'os',
                                                lambda r: r.update(provider_process={'pid': 321, 'start_ticks': '999'}))
            iterdir = pathlib.Path.iterdir
            for prior_first, code in ((True, 'role_session_live_elsewhere'), (False, 'role_process_duplicate')):
                with self.subTest(prior_first=prior_first):
                    def order_inventory(path):
                        entries = iterdir(path)
                        return iter(sorted(entries, reverse=prior_first)) if path == self.proc else entries

                    with patch.object(pathlib.Path, 'iterdir', order_inventory):
                        res_live = rt._reconcile_reopened(self.records, native_owner, rec_with_proc, place)
                    self.assertEqual(res_live['code'], code)
                    self.assertEqual(self.records.get('lead', 'os'), rec_with_proc)
                    self.assertEqual(native_owner.mutations(), [])

            # 4) Codex unfenced with wrong agentIdentity in Orca record must be refused!
            codex_route = {'agent': 'codex', 'model': 'gpt-5.4', 'effort': 'high'}
            with self.assertRaises(rt.RoleProblem) as cm:
                rt._rebind_provider_route(
                    native_owner, native_owner.runtime, restored,
                    ['codex', 'resume', self.SESSION],
                    {'pid': 320, 'start_ticks': '1'},
                    dict(rec, effective_route=codex_route), codex_route,
                    resumed=False, allow_unfenced=True,
                )
            self.assertEqual(cm.exception.code, 'rebind_session_unavailable')

    def test_reopen_refuses_unfenced_and_duplicate_providers_with_orca_sessions(self):
        """Native conversation readback cannot replace standing-role process proof."""
        rec, place = self._make_lead_record_923(run_generation=6)
        native, restored = self._restored_native_923(rec, new_handle='term_lead-plug', holder='term_lead-plug', generation=7)
        pk = restored['tabId'] + ':' + restored['leafId']
        env = self.pane_env(handle=restored['handle'], pane_key=pk, scope=None)
        # Arbitrary changed launch shape (wrapper, extra unknown flags) with no saved orca_session_id and no session proof fails closed.
        bare_argv = ['claude', '--plugin-dir', '/any/wrapper/plugin', '--some-new-flag', 'val']
        live_lead_argv = [*bare_argv, '--resume', self.SESSION]
        prov = self.add_proc(330, 100, exe=self.claude, cmdline=bare_argv,
                             environ=env, tty=47, foreground=330, cwd=place['worktree'])
        orig_reopened = rt._reopened_provider

        def inspect(pane, **checks):
            return orig_reopened(pane, **checks, proc=self.proc)

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))

            # Same-runtime unfenced invocation is still refused by _rebind_invocation.
            with self.assertRaises(rt.RoleProblem) as cm:
                rt._rebind_invocation('lead', 'claude', live_lead_argv)
            self.assertEqual(cm.exception.code, 'rebind_session_unavailable')

            # Unproved bare invocation with no persisted orca_session_id fails closed.
            res_unproved = rt._reconcile_reopened(self.records, native, rec, place)
            self.assertEqual(res_unproved['code'], 'rebind_launch_unverified')

            # Foreign Orca session is refused.
            native.session = '99999999-2222-4333-8444-555555555555'
            res_foreign = rt._reconcile_reopened(self.records, native, dict(rec, orca_session_id=self.SESSION), place)
            self.assertEqual(res_foreign['code'], 'rebind_launch_unverified')

            # One fenced provider reconciles even with redundant Orca layout rows.
            native.session = self.SESSION
            (prov / 'stat').write_text((prov / 'stat').read_text().replace('(proc) S', '(proc) Z'))
            self.add_fenced_role(rec, 331, restored)
            native.agent_sessions = [
                {'orcaSessionId': self.SESSION, 'kind': 'terminal', 'agent': 'claude',
                 'worktreeId': restored['worktreeId'], 'hostId': 'local', 'paneKey': key}
                for key in (pk, 'other-tab:other-leaf')
            ]
            adopted = rt._reconcile_reopened(self.records, native, rec, place)
            self.assertTrue(adopted['ok'], adopted)
            self.assertEqual(adopted['code'], 'reconciled_rebound')
            saved_lead = self.records.get('lead', 'os')
            self.assertEqual(saved_lead['terminal'], 'term_lead-plug')

            self.add_fenced_role(saved_lead, 332, restored)
            refused = rt._reconcile_reopened(self.records, native, saved_lead, place)
            self.assertEqual(refused['code'], 'role_process_duplicate')
            self.assertEqual(self.records.get('lead', 'os'), saved_lead)

    def test_932_reconcile_abandons_dead_runtime_pending_and_adopts_resumed_pane(self):
        for variant, extra, live_pane, pid in (
                ('legacy', {}, 'term_90be69fe', 340),
                ('modern', {'run_holder': 'term_ba62c2ce', 'boot_id': rt.st.boot_id()}, 'term_90be69ff', 341),
        ):
            with self.subTest(variant=variant):
                self.setUp()
                rec, place = self._make_lead_record_923(state='starting', run_generation=6)
                old_rt = '957790e0'
                pending_pane = 'term_ed061661'
                pending = {
                    'kind': 'role_launch', 'action': 'bring-back', 'runtime': old_rt,
                    'run': rec['run'], 'run_generation': 6, 'previous': rt.runtime_binding(rec),
                    'attempt': 'c' * 32, 'route': rec['effective_route'],
                    'pane': {'terminal': pending_pane, 'incarnation': 'inc-pending-old',
                             'orca_runtime': old_rt, 'worktree': place['worktree']},
                    **extra,
                }
                rec = self.records.change('lead', 'os', lambda r: r.update(
                    orca_runtime=old_rt, pending=pending, runtime_history=[]))
                native, restored = self._restored_native_923(rec, new_handle=live_pane, holder=None, generation=6)
                native.runtime = 'rt-14302'
                stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                         '_meta': {'runtimeId': native.runtime}}

                def show(words):
                    shown = words[words.index('--terminal') + 1]
                    if shown in (rec['terminal'], pending_pane):
                        return stale
                    return native.reply(terminal=native.panes[shown])

                native.overrides[('terminal', 'show')] = show
                self.add_fenced_role(rec, pid, restored)
                orig_reopened = rt._reopened_provider

                def inspect(pane, **checks):
                    return orig_reopened(pane, **checks, proc=self.proc)

                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
                    res = rt.lifecycle('reconcile', 'lead', 'os',
                                       store=self.store, native=native, rebind=True)
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['code'], 'reconciled_rebound')
                saved = self.records.get('lead', 'os')
                self.assertEqual(saved['state'], 'running')
                self.assertIsNone(saved['pending'])
                self.assertEqual(saved['terminal'], live_pane)
                self.assertEqual(saved['orca_runtime'], 'rt-14302')
                abandoned = [e for e in saved['runtime_history'] if e.get('kind') == 'pending_abandoned']
                self.assertEqual(len(abandoned), 1, saved['runtime_history'])
                self.assertEqual(abandoned[0]['reason'], 'orca_runtime_gone')
                self.assertEqual(abandoned[0]['pending_runtime'], old_rt)
                self.assertEqual(abandoned[0]['live_runtime'], 'rt-14302')
                self.assertEqual(abandoned[0]['pending_terminal'], pending_pane)
                self.assertNotIn('prior', abandoned[0])

    def test_932_bring_back_abandons_dead_runtime_pending_and_launches_fenced_pane(self):
        import shlex

        rec, place = self._make_lead_record_923(state='starting', run_generation=6)
        old_rt = '957790e0'
        pending_pane = 'term_ed061661'
        pending = {
            'kind': 'role_launch', 'action': 'bring-back', 'runtime': old_rt,
            'run': rec['run'], 'run_generation': 6, 'previous': rt.runtime_binding(rec),
            'attempt': 'd' * 32, 'route': rec['effective_route'],
            'pane': {'terminal': pending_pane, 'incarnation': 'inc-pending-old',
                     'orca_runtime': old_rt, 'worktree': place['worktree']},
        }
        rec = self.records.change('lead', 'os', lambda r: r.update(
            orca_runtime=old_rt, pending=pending, runtime_history=[]))
        native = RunWriterNative(rec)
        native.runtime = 'rt-14302'
        native.panes.clear()
        native.run.update(coordinator_handle=None, consumer_generation=6)
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': native.runtime}}

        def show(words):
            shown = words[words.index('--terminal') + 1]
            if shown in (rec['terminal'], pending_pane):
                return stale
            return native.reply(terminal=native.panes[shown])

        native.overrides[('terminal', 'show')] = show
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)
        self.assertTrue(res['ok'], res)
        self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
        create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
        cmd = shlex.split(create[create.index('--command') + 1])
        self.assertIn('OM_BROWSER_SCOPE=none', cmd)
        self.assertIn('--strict-mcp-config', cmd)
        self.assertIn('--mcp-config', cmd)
        self.assertIn('--settings', cmd)
        self.assertEqual(cmd[cmd.index('--resume') + 1], self.SESSION)
        saved = self.records.get('lead', 'os')
        self.assertEqual(saved['state'], 'running')
        self.assertIsNone(saved['pending'])
        self.assertEqual(saved['orca_runtime'], 'rt-14302')
        self.assertEqual(saved['terminal'], native.new['handle'])
        self.assertEqual(saved['run_generation'], 7)
        abandoned = [e for e in saved['runtime_history'] if e.get('kind') == 'pending_abandoned']
        self.assertEqual(len(abandoned), 1, saved['runtime_history'])
        self.assertEqual(abandoned[0]['reason'], 'orca_runtime_gone')
        self.assertEqual(abandoned[0]['pending_runtime'], old_rt)
        self.assertEqual(abandoned[0]['live_runtime'], 'rt-14302')
        self.assertEqual(abandoned[0]['pending_terminal'], pending_pane)

    def test_932_live_runtime_pending_is_never_abandoned(self):
        rec, place = self._make_lead_record_923(state='starting', run_generation=6)
        same_rt = '957790e0'
        pending_pane = 'term_ed061661'
        live_pane = 'term_90be69fe'
        pending = {
            'kind': 'role_launch', 'action': 'bring-back', 'runtime': same_rt,
            'run': rec['run'], 'run_generation': 6, 'previous': rt.runtime_binding(rec),
            'attempt': 'e' * 32, 'route': rec['effective_route'],
            'pane': {'terminal': pending_pane, 'incarnation': 'inc-pending-live',
                     'orca_runtime': same_rt, 'worktree': place['worktree']},
        }
        rec = self.records.change('lead', 'os', lambda r: r.update(
            orca_runtime=same_rt, pending=pending, runtime_history=[]))

        # 1) reconcile with a different live pane on the SAME live runtime holds rebind_pending_unverified.
        native, _ = self._restored_native_923(rec, new_handle=live_pane, holder=None, generation=6)
        native.runtime = same_rt
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': same_rt}}
        native.overrides[('terminal', 'show')] = lambda words: (
            stale if words[words.index('--terminal') + 1] in (rec['terminal'], pending_pane)
            else native.reply(terminal=native.panes[words[words.index('--terminal') + 1]])
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            held_reconcile = rt.lifecycle('reconcile', 'lead', 'os',
                                          store=self.store, native=native, rebind=True)
        self.assertFalse(held_reconcile['ok'])
        self.assertEqual(held_reconcile['code'], 'rebind_pending_unverified')
        self.assertEqual(self.records.get('lead', 'os')['pending'], pending)
        self.assertEqual(self.records.get('lead', 'os')['runtime_history'], [])
        self.assertEqual(native.mutations(), [])

        # 2) bring-back with no pane on the SAME live runtime holds role_launch_pending.
        empty_native = RunWriterNative(rec)
        empty_native.runtime = same_rt
        empty_native.panes.clear()
        empty_native.overrides[('terminal', 'show')] = lambda _: stale
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            held_bb = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=empty_native)
        self.assertFalse(held_bb['ok'])
        self.assertEqual(held_bb['code'], 'role_launch_pending')
        self.assertEqual(self.records.get('lead', 'os')['pending'], pending)
        self.assertEqual(self.records.get('lead', 'os')['runtime_history'], [])
        self.assertEqual(empty_native.mutations(), [])

    def test_932_dead_runtime_pending_not_abandoned_without_stale_pane_proof(self):
        rec, place = self._make_lead_record_923(state='starting', run_generation=6)
        old_rt = '957790e0'
        pending_pane = 'term_ed061661'
        pending = {
            'kind': 'role_launch', 'action': 'bring-back', 'runtime': old_rt,
            'run': rec['run'], 'run_generation': 6, 'previous': rt.runtime_binding(rec),
            'attempt': 'f' * 32, 'route': rec['effective_route'],
            'pane': {'terminal': pending_pane, 'incarnation': 'inc-pending-old',
                     'orca_runtime': old_rt, 'worktree': place['worktree']},
        }
        rec = self.records.change('lead', 'os', lambda r: r.update(
            orca_runtime=old_rt, pending=pending, runtime_history=[]))
        native = RunWriterNative(rec)
        native.runtime = 'rt-14302'
        native.panes.clear()
        native.overrides[('terminal', 'show')] = lambda _: {
            'ok': False, 'code': 'orca_unavailable', 'outage': True, '_meta': {'runtimeId': native.runtime}}
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            held = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)
        self.assertFalse(held['ok'])
        self.assertEqual(held['code'], 'role_launch_pending')
        self.assertEqual(self.records.get('lead', 'os')['pending'], pending)
        self.assertEqual(self.records.get('lead', 'os')['runtime_history'], [])
        self.assertEqual(native.mutations(), [])

    def test_939_hand_resumed_pane_without_saved_run_generation_adopts(self):
        for idx, (label, gen_update) in enumerate((('absent', lambda r: r.pop('run_generation', None)),
                                                   ('none', lambda r: r.update(run_generation=None)))):
            with self.subTest(saved_generation=label):
                self.setUp()
                rec, place = self._make_lead_record_923(state='running', run_generation=6)
                rec = self.records.change('lead', 'os', gen_update)
                self.assertIsNone(rec.get('run_generation'))
                handle = f'term_939adopt{idx}'
                native, restored = self._restored_native_923(
                    rec, new_handle=handle, holder=None, generation=3,
                )
                self.add_fenced_role(rec, 330 + idx, restored)
                orig_reopened = rt._reopened_provider

                def inspect(pane, **checks):
                    return orig_reopened(pane, **checks, proc=self.proc)

                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_reopened_provider', side_effect=inspect))
                    res = rt.lifecycle('reconcile', 'lead', 'os',
                                       store=self.store, native=native, rebind=True)
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['code'], 'reconciled_rebound')
                saved = self.records.get('lead', 'os')
                self.assertEqual(saved['terminal'], handle)
                self.assertIsNone(saved.get('run_generation'))
                self.assertEqual(saved['orca_runtime'], native.runtime)
                self.assertEqual(native.mutations(), [])
                self.assertIn('Orca Run holder missing or different', res['warnings'])

    def test_939_malformed_run_generation_session_mismatch_and_already_back(self):
        for bad_gen in ('bogus', -1, True):
            with self.subTest(bad_gen=bad_gen):
                self.setUp()
                rec, _ = self._make_lead_record_923(state='running', run_generation=bad_gen)
                native, restored = self._restored_native_923(rec, new_handle='term_939warn', holder=None, generation=3)
                self.add_fenced_role(rec, 331, restored)
                with contextlib.ExitStack() as stack:
                    for context in self.host_patches():
                        stack.enter_context(context)
                    result = rt.lifecycle('reconcile', 'lead', 'os',
                                          store=self.store, native=native, rebind=True)
                self.assertTrue(result['ok'], result)
                self.assertIn('Orca Run generation missing, invalid or older than recorded', result['warnings'])
                self.assertEqual(native.mutations(), [])

        self.setUp()
        rec, _ = self._make_lead_record_923(state='running', run_generation=None)
        native, restored = self._restored_native_923(rec, new_handle='term_939hold', holder=None, generation=3)
        self.add_fenced_role(rec, 331, restored, session='22222222-2222-4222-8222-222222222222')
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            held_sess = rt.lifecycle('reconcile', 'lead', 'os',
                                     store=self.store, native=native, rebind=True)
        self.assertFalse(held_sess['ok'])
        self.assertEqual(held_sess['code'], 'rebind_session_mismatch')
        self.assertEqual(native.mutations(), [])

        self.setUp()
        rec_back, _ = self._make_lead_record_923(state='running', run_generation=6)
        rec_back = self.records.change('lead', 'os',
                                       lambda row: row.update(provider_process={'pid': 331, 'start_ticks': '550'}))
        back_native = RunWriterNative(rec_back, live=True)
        back_native.runtime = rec_back['orca_runtime']
        self.add_fenced_role(rec_back, 331, back_native.old)
        with contextlib.ExitStack() as stack:
            for context in self.host_patches():
                stack.enter_context(context)
            res_back = rt.lifecycle('reconcile', 'lead', 'os',
                                    store=self.store, native=back_native, rebind=True)
        self.assertTrue(res_back['ok'], res_back)
        self.assertEqual(res_back['code'], 'reconciled_live')
        self.assertEqual(back_native.mutations(), [])

    def _front_reconcile_1388(self, record, native):
        args = {'role': record['role'], 'project': record['project']}
        admin = types.SimpleNamespace(store=self.store, effect_binding=Mock())
        op = self.store.create({'capability': 'dev.roles.reconcile', 'args': args, 'state': 'starting'})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, 'Native', return_value=native))
            result = rt._front_role(op, args, {}, admin=admin)['role_result']
        self.assertEqual(native.mutations(), [])
        return result

    def _typed_repair_1388(self, rec):
        native = RunWriterNative(rec, live=True)
        native.runtime = rec['orca_runtime']
        native.run['consumer_generation'] = rec['run_generation']
        self.registry.register(rec['run'], rec['terminal'])
        admin = adm.Admin(store=self.store, registered=[rec['project']])

        def reconcile():
            op = self.store.create(dict(capability='dev.roles.reconcile', state='starting',
                                        initiator={'kind': 'typed-caller', 'role': 'director'},
                                        args={'role': 'lead', 'project': rec['project']}))
            with contextlib.ExitStack() as stack:
                for ctx in self.host_patches():
                    stack.enter_context(ctx)
                stack.enter_context(patch.object(rt, 'Native', return_value=native))
                stack.enter_context(patch.object(adm, 'Admin', return_value=admin))
                authority = stack.enter_context(patch.object(admin, 'effect_binding'))
                result = admin.run_front(op['id'])
            saved = self.store.read(op['id'])
            self.assertEqual(saved['role_result'], result['role_result'])
            self.assertEqual(native.mutations(), [])
            if result['ok']:
                self.assertEqual(authority.call_count, 3)  # plan, claim, guarded record write
            return saved

        return native, reconcile

    def _started_lead_repair_1388(self):
        with patch.object(st, 'boot_id', return_value=self.BOOT):
            rec = _start_real_role(self.store, 'lead', 'os', handle='term_lead', inc='inc-old',
                                   run_id='run_lead')
        native, reconcile = self._typed_repair_1388(rec)
        self.add_proc(331, 100, exe=self.claude, cmdline=rt.provider_argv(rec), cwd=rec['worktree'],
                      environ=self.pane_env(handle=rec['terminal']))
        return rec, native, reconcile

    def test_367_managed_process_repair_warns_that_lead_placement_was_deferred(self):
        rec, native, reconcile = self._started_lead_repair_1388()
        result = reconcile()
        self.assertEqual(result['state'], 'succeeded', result['role_result'])
        self.assertEqual(self.records.get('lead', rec['project'])['provider_process']['pid'], 331)
        self.assertEqual(native.mutations(), [])
        warnings = result['role_result'].get('warnings', [])
        self.assertTrue(any('lead os' in w and 'parent' in w and 'process repair' in w for w in warnings), warnings)

    def test_1388_typed_repair_refuses_conflicting_fresh_status_before_writing(self):
        with patch.object(rt, 'CLAUDE_STATUS_DIR', self.root / 'status'):
            rec, _, reconcile = self._started_lead_repair_1388()
            rt.statusline_main([rec['project'], rec['status_nonce']], stream=io.StringIO(json.dumps({
                'session_id': self.SESSION,
            })))
            refused = reconcile()
        self.assertEqual(refused['state'], 'failed')
        self.assertIn('rebind_session_mismatch', refused['role_result']['message'])
        self.assertEqual(self.records.get('lead', rec['project']), rec)

    def test_1388_typed_repair_never_refuses_after_publication(self):
        rec, native, reconcile = self._started_lead_repair_1388()
        current = Mock(side_effect=[native.reply(run=native.run), subprocess.TimeoutExpired('run-current', 5)])
        native.overrides[('orchestration', 'run-current')] = current
        result = reconcile()
        self.assertEqual(self.records.get('lead', rec['project'])['provider_process'], {'pid': 331, 'start_ticks': '550'})
        self.assertEqual(result['state'], 'succeeded', result['role_result']['message'])
        current.assert_called_once()

    def test_1388_director_operation_distinguishes_task_output_from_a_competing_process(self):
        rec, _ = self._make_lead_record_923()
        native, reconcile = self._typed_repair_1388(rec)
        self.add_fenced_role(rec, 331, native.old)
        self.add_proc(332, 331, exe=self.shell_bin, cmdline=['bash'], environ=[], tty=0,
                      fds=[self.root / self.SESSION / 'tasks' / 'job.output'])
        other = self.add_fenced_role(rec, 333, native.new)
        refused = reconcile()
        self.assertEqual(refused['state'], 'failed')
        self.assertIn('role_process_duplicate', refused['role_result']['message'])
        self.assertNotIn(self.SESSION, refused['role_result']['message'])
        self.assertEqual(self.records.get('lead', rec['project']), rec)
        shutil.rmtree(other)
        self.assertEqual(reconcile()['state'], 'succeeded')
        saved = self.records.get('lead', rec['project'])
        self.assertEqual(saved, dict(rec, updated_at=saved['updated_at'],
                                     provider_process={'pid': 331, 'start_ticks': '550'}))

    def test_1388_front_fills_only_the_missing_process_for_exact_live_lead_and_director(self):
        for role in ('lead', 'director'):
            with self.subTest(role=role):
                if role == 'director':
                    self.setUp()
                rec = self._make_lead_record_923()[0] if role == 'lead' else self.record
                native = RunWriterNative(rec, live=True)
                native.runtime = rec['orca_runtime']
                native.run['consumer_generation'] = rec['run_generation']
                provider = self.add_fenced_role(rec, 331, native.old)
                self.registry.register(rec['run'], rec['terminal'])
                result = self._front_reconcile_1388(rec, native)
                self.assertEqual(result['code'], 'reconciled_live', result)
                saved = self.records.get(role, rec['project'])
                self.assertEqual(saved, dict(rec, updated_at=saved['updated_at'],
                                             provider_process={'pid': 331, 'start_ticks': '550'}))
                self.assertEqual(result['record'], saved)
                (provider / 'cmdline').write_bytes(b'other\0')
                self.assertTrue(self._front_reconcile_1388(saved, native)['ok'])
                self.assertEqual(self.records.get(role, rec['project']), saved)

    def test_1388_front_refuses_missing_foreign_and_wrong_run_without_writing(self):
        rec, _ = self._make_lead_record_923()
        native = RunWriterNative(rec, live=True)
        native.runtime = rec['orca_runtime']
        native.run['consumer_generation'] = rec['run_generation']
        for case in ('missing', 'wrong_run', 'wrong_session'):
            with self.subTest(case=case):
                if case == 'wrong_run':
                    provider = self.add_fenced_role(rec, 331, native.old)
                    native.run['id'] = 'run_other'
                elif case == 'wrong_session':
                    native.run['id'] = rec['run']
                    args = (provider / 'cmdline').read_bytes()
                    (provider / 'cmdline').write_bytes(args.replace(self.SESSION.encode(), b'22222222-2222-4222-8222-222222222222'))
                result = self._front_reconcile_1388(rec, native)
                self.assertFalse(result['ok'])
                self.assertEqual(result['code'], 'rebind_process_unverified')
                self.assertEqual(self.records.get('lead', rec['project']), rec)

    def test_1388_same_runtime_legacy_reconcile_compares_the_whole_record(self):
        rec, place = self._make_lead_record_923()
        native = RunWriterNative(rec, live=True)
        native.runtime = rec['orca_runtime']
        native.run['consumer_generation'] = rec['run_generation']
        self.add_fenced_role(rec, 331, native.old)
        rec = self.records.change('lead', rec['project'], lambda row: row.pop('status_nonce'))
        self.assertFalse(rt.settled_standing_role(rec))
        def race(words):
            self.records.change('lead', rec['project'], lambda row: row.update(advisor_enabled=True))
            return native.reply(run=native.run)
        native.overrides[('orchestration', 'run-current')] = race
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            result = rt._reconcile_reopened(self.records, native, rec, place, proc=self.proc)
            self.assertEqual(result['code'], 'role_record_changed', result)
            latest = self.records.get('lead', rec['project'])
            self.assertTrue(latest['advisor_enabled'])
            self.assertIsNone(latest['provider_process'])
            native.overrides.clear()
            result = rt._reconcile_reopened(self.records, native, latest, place, proc=self.proc)
            self.assertEqual(result['code'], 'reconciled_live', result)
            self.assertEqual(result['record']['provider_process'], {'pid': 331, 'start_ticks': '550'})
            self.assertEqual(native.mutations(), [])

    def test_1388_full_same_runtime_repair_never_rebinds_the_director(self):
        rec = self.record
        self.registry.register(rec['run'], rec['terminal'])
        native = RunWriterNative(rec, live=True)
        self.add_fenced_role(rec, 331, native.old)
        native.run['consumer_generation'] = rec['run_generation'] + 1
        result = self.run_action('reconcile', native, rebind=True)
        self.assertEqual(result['code'], 'rebind_process_unverified', result)
        self.assertEqual(self.records.get('director'), rec)
        native.run['consumer_generation'] = rec['run_generation']
        result = self.run_action('reconcile', native, rebind=True)
        saved = self.records.get('director')
        self.assertEqual(result['code'], 'reconciled_live', result)
        self.assertEqual(saved, dict(rec, updated_at=saved['updated_at'],
                                     provider_process={'pid': 331, 'start_ticks': '550'}))
        self.assertEqual(native.mutations(), [])

    def test_1388_unconfirmed_current_run_cannot_fill_a_settled_process(self):
        rec = self.record
        native = RunWriterNative(rec, live=True)
        self.registry.register(rec['run'], rec['terminal'])
        self.add_fenced_role(rec, 331, native.old)
        native.overrides[('orchestration', 'run-current')] = lambda _: native.reply(run=None)
        result = self.run_action('reconcile', native, rebind=True)
        self.assertFalse(result['associated'])
        self.assertEqual(self.records.get('director'), rec)

    def test_1388_front_never_fills_a_stale_run_generation(self):
        rec, _ = self._make_lead_record_923()
        native = RunWriterNative(rec, live=True)
        native.runtime = rec['orca_runtime']
        native.run['consumer_generation'] = rec['run_generation'] + 2
        self.add_fenced_role(rec, 331, native.old)
        result = self._front_reconcile_1388(rec, native)
        self.assertEqual(result['code'], 'rebind_process_unverified', result)
        self.assertEqual(self.records.get('lead', rec['project']), rec)

    def test_1388_same_runtime_terminal_only_records_keep_the_old_live_result(self):
        rec = self.records.change('director', None, lambda row: (row.pop('provider_session'),
                                                                row.pop('provider_process')))
        native = RunWriterNative(rec, live=True)
        result = self.run_action('reconcile', native, rebind=True)
        self.assertEqual(result['code'], 'reconciled_live', result)
        self.assertEqual(self.records.get('director'), rec)
        self.assertEqual(native.mutations(), [])

    def test_965_reconcile_same_live_pane_advances_run_generation(self):
        """#965: reconciling a live lead pane whose Run generation advanced after resume + run-use updates run_generation."""
        rec, _ = self._make_lead_record_923(state='running', run_generation=6)
        rec = self.records.change('lead', 'os',
                                  lambda row: row.update(provider_process={'pid': 331, 'start_ticks': '550'}))
        native = RunWriterNative(rec, live=True)
        self.add_fenced_role(rec, 331, native.old)
        native.runtime = rec['orca_runtime']
        native.run.update(
            coordinator_handle=rec['terminal'],
            coordinator_pane_key=f"{native.old['tabId']}:{native.old['leafId']}",
            consumer_generation=8,
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res = rt.lifecycle('reconcile', 'lead', 'os',
                               store=self.store, native=native, rebind=True)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['code'], 'reconciled_live')
        self.assertEqual(res['record']['run_generation'], 8)
        self.assertEqual(self.records.get('lead', 'os')['run_generation'], 8)
        self.assertEqual(native.mutations(), [])

        # Detached Run (holder=None) or wrong holder does not advance run_generation.
        for holder in (None, 'term_other'):
            native.run.update(coordinator_handle=holder, consumer_generation=10)
            with contextlib.ExitStack() as stack:
                for ctx in self.host_patches():
                    stack.enter_context(ctx)
                res_unchanged = rt.lifecycle('reconcile', 'lead', 'os',
                                             store=self.store, native=native, rebind=True)
            self.assertTrue(res_unchanged['ok'], res_unchanged)
            self.assertEqual(res_unchanged['code'], 'reconciled_live')
            self.assertEqual(self.records.get('lead', 'os')['run_generation'], 8)
            self.assertEqual(native.mutations(), [])

    def test_939_missing_run_reestablish_creates_fresh_fenced_run(self):
        import shlex

        rec, place = self._make_lead_record_923(state='parked', run_generation=6)
        native = RunWriterNative(rec, live=False)
        native.runtime = 'rt-939-live'
        native.panes.clear()
        created_runs = {}

        def run_show(words):
            rid = words[words.index('--id') + 1]
            if rid in created_runs:
                return native.reply(run=dict(created_runs[rid]))
            return {'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}

        def run_current(words):
            handle = words[words.index('--from') + 1]
            matched = next((r for r in created_runs.values() if r['coordinator_handle'] == handle), None)
            return native.reply(run=dict(matched) if matched else None)

        def run_create(words):
            handle = words[words.index('--from') + 1]
            row = {'id': 'run_fresh939', 'coordinator_handle': handle, 'consumer_generation': 1, 'legacy': 0}
            created_runs[row['id']] = row
            return native.reply(run=dict(row))

        native.overrides[('orchestration', 'run-show')] = run_show
        native.overrides[('orchestration', 'run-current')] = run_current
        native.overrides[('orchestration', 'run-create')] = run_create

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res = rt.lifecycle('reestablish', 'lead', 'os', store=self.store, native=native)
        self.assertTrue(res['ok'], res)
        self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-create')])
        create_call = next(w for w, write in native.calls if write and w[:2] == ('terminal', 'create'))
        cmd = shlex.split(create_call[create_call.index('--command') + 1])
        self.assertIn('OM_BROWSER_SCOPE=none', cmd)
        self.assertIn('--strict-mcp-config', cmd)
        self.assertIn('--mcp-config', cmd)
        self.assertIn('--settings', cmd)
        saved = self.records.get('lead', 'os')
        self.assertEqual(saved['state'], 'running')
        self.assertIsNone(saved['pending'])
        self.assertEqual(saved['run'], 'run_fresh939')
        self.assertEqual(saved['run_generation'], 1)
        self.assertEqual(saved['terminal'], native.new['handle'])
        self.assertEqual(saved['orca_runtime'], 'rt-939-live')
        replaced = [e for e in saved.get('runtime_history', []) if e.get('reason') == 'replaced_missing_run']
        self.assertEqual(len(replaced), 1)
        self.assertEqual(replaced[0]['previous']['run'], rec['run'])
        self.assertEqual(replaced[0]['current']['run'], 'run_fresh939')

    def test_364_missing_run_with_occupied_workspace_gives_only_inspection_advice(self):
        rec, _ = self._make_lead_record_923(state='parked')
        native, pane = self._restored_native_923(rec)
        pane['agentIdentity'] = None
        native.overrides[('orchestration', 'run-show')] = lambda words: {
            'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            for action in ('resume', 'bring-back'):
                result = rt.lifecycle(action, 'lead', 'os', store=self.store, native=native)
                self.assertEqual((result['outcome'], result['code']), ('held', 'run_not_found'), result)
                self.assertIn('Inspect', result['message'])
                self.assertNotIn('reestablish', result['message'])
                self.assertEqual(native.mutations(), [])

    def test_364_parked_lead_never_recommends_taking_another_tabs_run(self):
        rec, _ = self._make_lead_record_923(state='parked')
        native = RunWriterNative(rec)
        native.run.update(coordinator_handle='term_elsewhere', consumer_generation=7)
        native.overrides[('terminal', 'show')] = lambda words: {
            'ok': False, 'code': 'terminal_handle_stale', 'outage': False, '_meta': {'runtimeId': native.runtime}}
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            for boot in (self.BOOT, '11111111-1111-4111-8111-111111111111'):
                self.records.change('lead', 'os', lambda row: row.update(boot_id=boot))
                for action in ('resume', 'bring-back'):
                    with self.subTest(boot=boot, action=action):
                        result = rt.lifecycle(action, 'lead', 'os', store=self.store, native=native)
                        self.assertEqual((result['outcome'], result['code']), ('held', 'run_holder_unverified'), result)
                        self.assertIn('term_elsewhere', result['message'])
                        self.assertNotIn('bring-back', result['message'])
                        self.assertNotIn('reestablish', result['message'])
                        self.assertEqual(native.mutations(), [])

    def test_364_cross_boot_resume_never_adopts_a_parked_lead_tab(self):
        self._make_lead_record_923(state='parked')
        rec = self.records.change('lead', 'os', lambda row: row.update(
            boot_id='11111111-1111-4111-8111-111111111111', orca_runtime='rt-364-old'))
        record_path = self.records._path('lead', 'os')
        before = record_path.read_bytes()
        for case in ('connected', 'old handle', 'disconnected'):
            with self.subTest(case=case), contextlib.ExitStack() as stack:
                for ctx in self.host_patches():
                    stack.enter_context(ctx)
                native, pane = self._restored_native_923(rec)
                if case == 'old handle':
                    native.panes = {rec['terminal']: native.old}
                elif case == 'disconnected':
                    pane['connected'] = False
                reconcile = stack.enter_context(patch.object(rt, '_reconcile_reopened', wraps=rt._reconcile_reopened))
                result = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
                self.assertEqual((result['ok'], result['outcome']), (False, 'held'), result)
                reconcile.assert_not_called()
                self.assertEqual(native.mutations(), [])
                self.assertEqual(record_path.read_bytes(), before)
                self.assertIn('inspect the tab', result['message'].lower())

    def test_364_parked_lead_resume_and_bring_back_name_reestablish_when_run_gone_and_bring_back_when_live(self):
        rec, _ = self._make_lead_record_923(state='parked', run_generation=6)
        rec = self.records.change('lead', 'os', lambda row: row.update(orca_runtime='rt-364-old'))
        native = RunWriterNative(rec, live=False)
        native.runtime = 'rt-364-new'
        native.panes.clear()

        # Case 1: Run is positively gone (run_not_found with verified runtime) on another Orca runtime:
        # bring-back still holds run_not_found naming reestablish (resume is covered by test_524_*).
        native.overrides[('orchestration', 'run-show')] = lambda words: {
            'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime},
        }
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            for action in ('bring-back',):
                res = rt.lifecycle(action, 'lead', 'os', store=self.store, native=native)
                self.assertEqual((res['ok'], res['outcome'], res['code']), (False, 'held', 'run_not_found'), res)
                self.assertIn('reestablish', res['message'])
                self.assertIn('not continued', res['message'])
        self.assertEqual(native.mutations(), [])

        # Case 1b (a1.1): run_not_found when terminal inventory is unavailable or on a different runtime -> stays unknown, never names reestablish
        for inv_reply in (
            {'ok': False, 'code': 'orca_unavailable', 'outage': True},
            {'ok': True, '_meta': {'runtimeId': 'rt-364-other'},
             'result': {'terminals': [], 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}},
        ):
            native.overrides[('terminal', 'list')] = lambda words, r=inv_reply: dict(r)
            with contextlib.ExitStack() as stack:
                for ctx in self.host_patches():
                    stack.enter_context(ctx)
                for action in ('resume', 'bring-back'):
                    res_inv = rt.lifecycle(action, 'lead', 'os', store=self.store, native=native)
                    self.assertEqual((res_inv['ok'], res_inv['outcome']), (False, 'held'), res_inv)
                    self.assertNotEqual(res_inv['code'], 'run_not_found', res_inv)
                    self.assertNotIn('reestablish', res_inv['message'])
        native.overrides.pop(('terminal', 'list'), None)
        self.assertEqual(native.mutations(), [])

        # Case 2: Outage stays unknown for both resume and bring-back; untagged run_not_found still holds for bring-back
        for bad_reply, actions in (
            ({'ok': False, 'code': 'orca_unavailable', 'outage': True}, ('resume', 'bring-back')),
            ({'ok': False, 'code': 'run_not_found'}, ('bring-back',)),
        ):
            native.overrides[('orchestration', 'run-show')] = lambda words, r=bad_reply: dict(r)
            with contextlib.ExitStack() as stack:
                for ctx in self.host_patches():
                    stack.enter_context(ctx)
                for action in actions:
                    res = rt.lifecycle(action, 'lead', 'os', store=self.store, native=native)
                    self.assertEqual((res['ok'], res['outcome']), (False, 'held'), res)
                    self.assertNotEqual(res['code'], 'run_not_found', res)
                    self.assertNotIn('reestablish', res['message'])
        self.assertEqual(native.mutations(), [])

        # Case 3: Run still exists after a new Orca start -> resume distinguishes it and names bring-back
        native.overrides[('orchestration', 'run-show')] = lambda words: native.reply(
            run={'id': rec['run'], 'coordinator_handle': None, 'consumer_generation': 6, 'legacy': 0})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_live = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_live['ok'], res_live['outcome'], res_live['code']),
                         (False, 'held', 'rebind_operator_recovery_required'), res_live)
        self.assertIn('bring-back', res_live['message'])
        self.assertNotIn('reestablish', res_live['message'])
        self.assertEqual(native.mutations(), [])

        # Case 3b (a1.4): Retired Run on new Orca start -> does NOT advise bring-back, holds as run_unverified
        native.overrides[('orchestration', 'run-show')] = lambda words: native.reply(
            run={'id': rec['run'], 'coordinator_handle': None, 'consumer_generation': 6, 'legacy': 0, 'status': 'retired'})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_retired = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_retired['ok'], res_retired['outcome'], res_retired['code']),
                         (False, 'held', 'run_unverified'), res_retired)
        self.assertNotIn('bring-back', res_retired['message'])
        self.assertNotIn('reestablish', res_retired['message'])
        self.assertEqual(native.mutations(), [])

        # Case 3c (a1.2): Cross-boot (server reboot) parked-lead resume diagnoses both missing Run and surviving active Run,
        # and each advised command succeeds in that exact state.
        prior_boot = '11111111-1111-4111-8111-111111111111'
        self.records.change('lead', 'os', lambda row: row.update(boot_id=prior_boot, orca_runtime='rt-364-old'))
        # 3c-i: Cross-boot surviving active Run -> resume names bring-back, and bring-back succeeds in that exact state
        # run-use, run-show and run-current must all see the same change of holder.
        del native.overrides[('orchestration', 'run-show')]
        native.run.update(coordinator_handle=None, consumer_generation=rec['run_generation'])
        native.overrides[('terminal', 'show')] = lambda words: (
            {'ok': False, 'code': 'terminal_handle_stale', 'outage': False, '_meta': {'runtimeId': native.runtime}}
            if words[words.index('--terminal') + 1] == rec['terminal']
            else native.reply(terminal=dict(native.panes[words[words.index('--terminal') + 1]]))
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_reboot_live = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
            self.assertEqual((res_reboot_live['ok'], res_reboot_live['code']),
                             (False, 'rebind_operator_recovery_required'), res_reboot_live)
            self.assertIn('bring-back', res_reboot_live['message'])
            self.assertEqual(native.mutations(), [])
            res_bb = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)
            self.assertTrue(res_bb['ok'], res_bb)
        # 3c-ii: Cross-boot missing Run -> resume names reestablish, and reestablish succeeds in that exact state
        # Start from the parked record again, without the pane and session from bring-back.
        parked = self.records.change('lead', 'os', lambda row: (row.clear(), row.update(rec, boot_id=prior_boot)))
        native = RunWriterNative(parked, live=False)
        native.runtime = 'rt-364-new'
        created_runs = {}
        native.overrides[('orchestration', 'run-show')] = lambda words: (
            native.reply(run=dict(created_runs[words[words.index('--id') + 1]]))
            if words[words.index('--id') + 1] in created_runs
            else {'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}
        )
        native.overrides[('orchestration', 'run-current')] = lambda words: native.reply(
            run=next((dict(r) for r in created_runs.values()
                      if r['coordinator_handle'] == words[words.index('--from') + 1]), None)
        )
        native.overrides[('orchestration', 'run-create')] = lambda words: (
            created_runs.setdefault('run_fresh364', {
                'id': 'run_fresh364', 'coordinator_handle': words[words.index('--from') + 1],
                'consumer_generation': 1, 'legacy': 0,
            }) and native.reply(run=dict(created_runs['run_fresh364']))
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_reboot_gone = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
            self.assertEqual((res_reboot_gone['ok'], res_reboot_gone['code']), (True, 'started'), res_reboot_gone)
            self.assertEqual(
                res_reboot_gone['message'],
                'Started fresh: the old work list was gone, so the old conversation does not continue.',
            )
            self.assertEqual(res_reboot_gone['record']['run'], 'run_fresh364')
            self.assertNotEqual(res_reboot_gone['record']['provider_session'], parked['provider_session'])

        # Case 4: ADMIN.md describes reestablish accurately (parked or retired, fresh session) and its command works
        admin_doc = (pathlib.Path(__file__).resolve().parents[1] / 'docs' / 'run' / 'ADMIN.md').read_text(encoding='utf-8')
        self.assertNotIn('A missing retained Run holds the launch, including `reestablish`.', admin_doc)
        self.assertNotIn('`reestablish` requires explicit retirement', admin_doc)
        self.assertIn('old conversation is not continued', admin_doc)
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            rc = rt.main(['lead', 'os', 'reestablish', '--json'])
        self.assertEqual(rc, 0)
        plan = json.loads(out.getvalue())
        self.assertEqual((plan['ok'], plan['plan'], plan['role'], plan['project'], plan['action']),
                         (True, True, 'lead', 'os', 'reestablish'))

    def _fixture_missing_run_524(self, answer_key: str) -> dict:
        from om_admin_fam_pod import parse_orca
        fixture = json.loads(
            (pathlib.Path(__file__).resolve().parents[1] / 'tests' / 'fixtures' / 'orca-orchestration-1.4.251.json')
            .read_text(encoding='utf-8')
        )
        ans = fixture['orca_1_4_251']['answers'][answer_key]
        return parse_orca(ans['rc'], json.dumps(ans['stdout']).encode('utf-8'), b'', orchestration=True)

    def _parked_lead_524(self, *, same_boot: bool = True, with_exit_proof: bool = True):
        rec, place = self._make_lead_record_923(state='parked', run_generation=6)
        updates = {'orca_runtime': 'rt-524-old'}
        if not same_boot:
            updates['boot_id'] = '11111111-1111-4111-8111-111111111111'
        rec = self.records.change('lead', 'os', lambda row: row.update(updates))
        if with_exit_proof:
            proof = {'kind': 'terminal_close', 'binding': rt.runtime_binding(rec)}
            rec = self.records.change('lead', 'os', lambda row: row.update(exit_proof=proof))
        return rec, place

    def _missing_run_native_524(self, rec, missing_reply: dict, *, runtime: str = 'rt-524-live', new_run_id: str = 'run_fresh524'):
        native = RunWriterNative(rec, live=False)
        native.runtime = runtime
        native.panes.clear()
        created_runs = {}

        def run_show(words):
            rid = words[words.index('--id') + 1]
            if rid in created_runs:
                return native.reply(run=dict(created_runs[rid]))
            reply = dict(missing_reply)
            if '_meta' in reply:
                reply['_meta'] = {'runtimeId': native.runtime}
            return reply

        def run_current(words):
            handle = words[words.index('--from') + 1]
            matched = next((r for r in created_runs.values() if r['coordinator_handle'] == handle), None)
            return native.reply(run=dict(matched) if matched else None)

        def run_create(words):
            handle = words[words.index('--from') + 1]
            row = {'id': new_run_id, 'coordinator_handle': handle, 'consumer_generation': 1, 'legacy': 0}
            created_runs[new_run_id] = row
            return native.reply(run=dict(row))

        native.overrides[('orchestration', 'run-show')] = run_show
        native.overrides[('orchestration', 'run-current')] = run_current
        native.overrides[('orchestration', 'run-create')] = run_create
        return native, created_runs

    def test_524_parked_lead_resume_missing_run_uses_real_fixture_shapes_and_other_roles_still_hold(self):
        untagged = self._fixture_missing_run_524('run-show-missing')
        tagged = self._fixture_missing_run_524('run-show-missing-full')
        self.assertNotIn('_meta', untagged)
        self.assertEqual((untagged['ok'], untagged['code']), (False, 'run_not_found'))
        self.assertEqual((tagged['ok'], tagged['code']), (False, 'run_not_found'))

        # 1) Parked lead resume succeeds in one request for both untagged and tagged real fixture replies,
        # on both same-boot (with exit proof) and cross-boot.
        for label_case, reply_shape, same_boot in (
            ('untagged-same-boot', untagged, True),
            ('untagged-cross-boot', untagged, False),
            ('tagged-same-boot', tagged, True),
        ):
            with self.subTest(case=label_case):
                rec, _ = self._parked_lead_524(same_boot=same_boot, with_exit_proof=True)
                native, _ = self._missing_run_native_524(rec, reply_shape, new_run_id='run_fresh524a')
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    res = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
                self.assertEqual((res['ok'], res['code']), (True, 'started'), res)
                self.assertEqual(
                    res['message'],
                    'Started fresh: the old work list was gone, so the old conversation does not continue.',
                )
                self.assertEqual(res['record']['run'], 'run_fresh524a')
                self.assertNotEqual(res['record']['provider_session'], rec['provider_session'])
                self.assertEqual(res['record']['session_reuse'], {'mode': 'started'})
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-create')])

        # 2) Opt-in guard: bring-back and Director still hold run_runtime_unverified on the same untagged reply.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        bb_native, _ = self._missing_run_native_524(rec, untagged)
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_bb = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=bb_native)
        self.assertEqual((res_bb['ok'], res_bb['outcome'], res_bb['code']),
                         (False, 'held', 'run_runtime_unverified'), res_bb)
        self.assertEqual(bb_native.mutations(), [])

        dir_rec = dict(rec, role='director', project='os', worktree=rt.placement('director')['worktree'],
                       branch=rt.placement('director')['branch'], title='Director')
        self.records.change('director', None, lambda r: (r.clear(), r.update(dir_rec)), create=dir_rec)
        dir_native, _ = self._missing_run_native_524(dir_rec, untagged)
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_dir = rt.lifecycle('reestablish', 'director', None, store=self.store, native=dir_native)
        self.assertEqual((res_dir['ok'], res_dir['outcome'], res_dir['code']),
                         (False, 'held', 'run_runtime_unverified'), res_dir)
        self.assertEqual(dir_native.mutations(), [])

    def test_524_parked_lead_resume_existing_run_continues_old_conversation(self):
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native = RunWriterNative(rec, live=False)
        native.runtime = rec['orca_runtime']
        native.panes.clear()
        native.run.update(coordinator_handle=None, consumer_generation=rec['run_generation'])
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res['ok'], res['code']), (True, 'started'), res)
        self.assertEqual(res['message'], 'Continued the old conversation.')
        self.assertEqual(res['record']['run'], rec['run'])
        self.assertEqual(res['record']['provider_session'], rec['provider_session'])
        self.assertEqual(res['record']['session_reuse'], {'mode': 'resumed', 'session': rec['provider_session']})
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_524_parked_lead_resume_holds_on_unclear_runtime_change_live_pane_retired_and_unproved_exit(self):
        untagged = self._fixture_missing_run_524('run-show-missing')

        # 1) Runtime changes between before-inventory and after-inventory -> holds with retry guidance.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native, _ = self._missing_run_native_524(rec, untagged, runtime='rt-524-a')
        list_calls = 0
        orig_orca = native.orca

        def list_flip(*words, **kwargs):
            nonlocal list_calls
            if words[:2] == ('terminal', 'list'):
                list_calls += 1
                if list_calls == 2:
                    native.runtime = 'rt-524-b'
            return orig_orca(*words, **kwargs)

        native.orca = list_flip
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_rt = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_rt['ok'], res_rt['outcome'], res_rt['code']),
                         (False, 'held', 'rebind_runtime_changed'), res_rt)
        self.assertIn('send the same request again', res_rt['message'].lower())
        self.assertEqual(native.mutations(), [])

        # 2) Run appears on the second reading -> holds with retry guidance.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native, _ = self._missing_run_native_524(rec, untagged)
        show_calls = 0

        def show_reappears(words):
            nonlocal show_calls
            show_calls += 1
            if show_calls == 1:
                return dict(untagged)
            return native.reply(run={'id': rec['run'], 'coordinator_handle': None,
                                     'consumer_generation': rec['run_generation'], 'legacy': 0})

        native.overrides[('orchestration', 'run-show')] = show_reappears
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_reappear = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_reappear['ok'], res_reappear['outcome'], res_reappear['code']),
                         (False, 'held', 'run_binding_changed'), res_reappear)
        self.assertIn('send the same request again', res_reappear['message'].lower())
        self.assertEqual(native.mutations(), [])

        # 3) Unclear error reply -> starts nothing and names reason.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native, _ = self._missing_run_native_524(rec, {'ok': False, 'code': 'internal_error', 'outage': False})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_err = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_err['ok'], res_err['outcome']), (False, 'held'), res_err)
        self.assertTrue(res_err['message'])
        self.assertEqual(native.mutations(), [])

        # 4) Live pane in the lead worktree -> holds with inspection advice and zero mutations.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native, _ = self._missing_run_native_524(rec, untagged)
        native.panes[native.new['handle']] = dict(native.new, connected=True)
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_live = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_live['ok'], res_live['outcome'], res_live['code']),
                         (False, 'held', 'run_not_found'), res_live)
        self.assertIn('Inspect', res_live['message'])
        self.assertEqual(native.mutations(), [])

        # 5) Retired Run -> nothing starts, sentence names what to do next (without bring-back/reestablish).
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native = RunWriterNative(rec, live=False)
        native.runtime = rec['orca_runtime']
        native.panes.clear()
        native.overrides[('orchestration', 'run-show')] = lambda words: native.reply(
            run={'id': rec['run'], 'coordinator_handle': None, 'consumer_generation': 6,
                 'legacy': 0, 'status': 'retired'})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_ret = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_ret['ok'], res_ret['outcome'], res_ret['code']),
                         (False, 'held', 'run_unverified'), res_ret)
        self.assertIn('reconcile or retire', res_ret['message'].lower())
        self.assertNotIn('bring-back', res_ret['message'])
        self.assertNotIn('reestablish', res_ret['message'])
        self.assertEqual(native.mutations(), [])

        # 6) Unproved exit of old session on same boot -> holds retained_exit_unproved.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=False)
        native, _ = self._missing_run_native_524(rec, untagged)
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_exit = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_exit['ok'], res_exit['outcome'], res_exit['code']),
                         (False, 'held', 'retained_exit_unproved'), res_exit)
        self.assertEqual(native.mutations(), [])

        # 7) Session absence re-checked right before launch (first check passes, second check before create fails).
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native, _ = self._missing_run_native_524(rec, untagged)
        absence_checks = iter((True, False))
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_prove_session_absent', side_effect=lambda *a, **kw: next(absence_checks)))
            res_abs = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_abs['ok'], res_abs['outcome'], res_abs['code']),
                         (False, 'held', 'rebind_process_unverified'), res_abs)
        self.assertEqual(native.mutations(), [])

    def test_524_host_command_and_dev_roles_resume_behave_same_and_route_choice_keeps_card(self):
        import om_decisions as dec
        untagged = self._fixture_missing_run_524('run-show-missing')

        # 1) Host CLI and dev.roles.resume both start fresh on missing Run with identical message.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        cli_native, _ = self._missing_run_native_524(rec, untagged, new_run_id='run_cli524')
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, 'Native', return_value=cli_native))
            stack.enter_context(patch.object(st, 'Store', return_value=self.store))
            out = io.StringIO()
            with patch('sys.stdout', out):
                rc = rt.main(['lead', 'os', 'resume', '--json', 'apply'])
        self.assertEqual(rc, 0)
        cli_res = json.loads(out.getvalue())
        self.assertEqual((cli_res['ok'], cli_res['action'], cli_res['code']), (True, 'resume', 'started'))
        self.assertEqual(
            cli_res['message'],
            'Started fresh: the old work list was gone, so the old conversation does not continue.',
        )

        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        cap_native, _ = self._missing_run_native_524(rec, untagged, new_run_id='run_cap524')
        admin = adm.Admin(store=self.store, registered=['os'], runner=lambda argv, **kw: (0, b'', b''))
        op = self.store.create({'capability': 'dev.roles.resume', 'args': {'role': 'lead', 'project': 'os'}, 'state': 'starting'})
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, 'Native', return_value=cap_native))
            cap_out = rt._front_role(op, {'role': 'lead', 'project': 'os'}, {}, admin=admin)
        self.assertTrue(cap_out['ok'])
        self.assertEqual(cap_out['role_result']['message'], cli_res['message'])
        self.assertEqual(cap_out['op']['verdict'], cli_res['message'])

        # 2) Chosen model, effort or agent on dev.roles.resume still requires its confirmation card.
        self.assertIsNone(dec.confirm_row('dev.roles.resume', {'role': 'lead', 'project': 'os'}))
        for extra in ({'model': 'claude-opus-5-6'}, {'effort': 'high'},
                      {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'}):
            with self.subTest(extra=extra):
                self.assertIsNotNone(dec.confirm_row('dev.roles.resume', {'role': 'lead', 'project': 'os', **extra}))

    def test_524_never_two_sessions_or_runs_on_lost_reply_repeat_or_interruption(self):
        untagged = self._fixture_missing_run_524('run-show-missing')

        # (a) Lost reply on run-create replays exact run_request -> 1 terminal create, 1 Run.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        native, created_runs = self._missing_run_native_524(rec, untagged, new_run_id='run_replay524')

        def run_create_lost(words):
            handle = words[words.index('--from') + 1]
            row = {'id': 'run_replay524', 'coordinator_handle': handle, 'consumer_generation': 1, 'legacy': 0}
            if '--retry-request' in words:
                self.assertEqual(words[words.index('--retry-request') + 1], native.request)
                return native.reply(run=dict(row))
            created_runs['run_replay524'] = row
            return {'ok': False, 'code': 'runtime_timeout', 'run_request': native.request}

        native.overrides[('orchestration', 'run-create')] = run_create_lost
        native.overrides[('orchestration', 'request-show')] = lambda words: native.reply(
            requestId=native.request, method='orchestration.runCreate', state='completed',
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_lost = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=native)
        self.assertEqual((res_lost['ok'], res_lost['code']), (True, 'started'), res_lost)
        self.assertEqual(res_lost['record']['run'], 'run_replay524')
        self.assertEqual(len([m for m in native.mutations() if m == ('terminal', 'create')]), 1)

        # (b) Repeated request after fresh start: dev.roles.resume (same client_ref) returns same result,
        # and host command returns already_running; neither starts a second session or Run.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        rep_native, _ = self._missing_run_native_524(rec, untagged, new_run_id='run_rep524')
        self.store.update_state(lambda s: s.update(setup={'release': '4.0.0', 'by': 'owner-ssh'}, mode='normal'))
        policy_path = self.store.root / 'admin.json'
        policy_path.write_text(json.dumps({'owner': {'login': 'j3w1', 'github_id': 1000001}}), encoding='utf-8')
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-524.scope'}
        req = {'v': 3, 'capability': 'dev.roles.resume', 'args': {'role': 'lead', 'project': 'os'},
               'client_ref': 'resume-524-repeat'}
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(adm, 'POLICY', policy_path))
            admin = adm.Admin(store=self.store, registered=['os'], runner=lambda argv, **kw: (0, b'', b''))
            stack.enter_context(patch.object(rt, 'Native', return_value=rep_native))
            stack.enter_context(patch.object(adm, 'Admin', return_value=admin))
            first = admin.request(req, owner)
            ran = admin.run_front(first['op']['id'])
            self.assertTrue(ran['ok'], ran)
            self.assertEqual(
                ran['role_result']['message'],
                'Started fresh: the old work list was gone, so the old conversation does not continue.',
            )
            second = admin.request(req, owner)
            self.assertTrue(second.get('duplicate'), second)
            self.assertEqual(second['op']['id'], first['op']['id'])
            self.assertEqual(second['op']['verdict'], ran['role_result']['message'])
            self.assertEqual(self.store.read(second['op']['id'])['role_result'], ran['role_result'])

            # Host command repeated on the now-running lead returns already_running with zero new creates.
            stack.enter_context(patch.object(st, 'Store', return_value=self.store))
            stack.enter_context(patch.object(rt, '_inspect_live_role_pane',
                                             return_value=('live_provider', {'pid': 300, 'start_ticks': '700'})))
            out = io.StringIO()
            with patch('sys.stdout', out):
                rc = rt.main(['lead', 'os', 'resume', '--json', 'apply'])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(out.getvalue())
        self.assertEqual((cli_rep['ok'], cli_rep['code']), (True, 'already_running'), cli_rep)
        self.assertEqual(len([m for m in rep_native.mutations() if m == ('terminal', 'create')]), 1)
        self.assertEqual(len([m for m in rep_native.mutations() if m == ('orchestration', 'run-create')]), 1)

        # (c) Interruption between terminal create and run-create leaves pending; repeat holds role_launch_pending.
        rec, _ = self._parked_lead_524(same_boot=True, with_exit_proof=True)
        int_native, _ = self._missing_run_native_524(rec, untagged, new_run_id='run_int524')
        int_native.overrides[('orchestration', 'run-create')] = lambda _: {'ok': False, 'code': 'runtime_timeout'}
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res_int = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=int_native)
            self.assertEqual((res_int['ok'], res_int['outcome'], res_int['code']),
                             (False, 'unknown', 'run_create_unverified'), res_int)
            self.assertIsNotNone(self.records.get('lead', 'os')['pending'])
            res_again = rt.lifecycle('resume', 'lead', 'os', store=self.store, native=int_native)
            self.assertEqual((res_again['ok'], res_again['outcome'], res_again['code']),
                             (False, 'held', 'role_launch_pending'), res_again)
        self.assertEqual(len([m for m in int_native.mutations() if m == ('terminal', 'create')]), 1)
        self.assertEqual(len([m for m in int_native.mutations() if m == ('orchestration', 'run-create')]), 1)

    def test_939_missing_run_fail_closed_for_occupied_non_reestablish_and_bad_create(self):
        rec, _ = self._make_lead_record_923(state='parked', run_generation=6)
        native = RunWriterNative(rec, live=False)
        native.runtime = 'rt-939-live'
        native.panes.clear()
        missing = {'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': native.runtime}}
        native.overrides[('orchestration', 'run-show')] = lambda _: missing
        native.overrides[('orchestration', 'run-current')] = lambda _: native.reply(run=None)
        native.overrides[('terminal', 'show')] = lambda words: (
            stale if words[words.index('--terminal') + 1] == rec['terminal']
            else native.reply(terminal=native.panes.get(words[words.index('--terminal') + 1]))
        )

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            # 1) Non-reestablish ('bring-back') still holds run_not_found with zero mutations.
            res_bb = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)
            self.assertEqual((res_bb['outcome'], res_bb['code']), ('held', 'run_not_found'))
            self.assertEqual(native.mutations(), [])

            # 2) Occupied workspace on reestablish still holds role_pane_conflict with zero mutations.
            native.panes[native.old['handle']] = native.old
            res_occ = rt.lifecycle('reestablish', 'lead', 'os', store=self.store, native=native)
            self.assertEqual((res_occ['outcome'], res_occ['code']), ('held', 'role_pane_conflict'))
            self.assertEqual(native.mutations(), [])

            # 3) Unverified run-create holds as unknown/run_create_unverified with pending preserved.
            native.panes.clear()
            native.overrides[('orchestration', 'run-create')] = lambda _: {'ok': False, 'code': 'runtime_timeout'}
            res_bad = rt.lifecycle('reestablish', 'lead', 'os', store=self.store, native=native)
            self.assertEqual((res_bad['outcome'], res_bad['code']), ('unknown', 'run_create_unverified'))
            self.assertIsNotNone(self.records.get('lead', 'os')['pending'])

    def test_939_missing_run_reestablish_replays_exact_run_create_request(self):
        rec, _ = self._make_lead_record_923(state='parked', run_generation=6)
        native = RunWriterNative(rec, live=False)
        native.runtime = 'rt-939-live'
        native.panes.clear()
        created = {}

        def run_show(words):
            rid = words[words.index('--id') + 1]
            if rid in created:
                return native.reply(run=dict(created[rid]))
            return {'ok': False, 'code': 'run_not_found', '_meta': {'runtimeId': native.runtime}}

        def run_current(words):
            handle = words[words.index('--from') + 1]
            matched = next((r for r in created.values() if r['coordinator_handle'] == handle), None)
            return native.reply(run=dict(matched) if matched else None)

        def run_create(words):
            handle = words[words.index('--from') + 1]
            row = {'id': 'run_replay939', 'coordinator_handle': handle, 'consumer_generation': 1, 'legacy': 0}
            if '--retry-request' in words:
                self.assertEqual(words[words.index('--retry-request') + 1], native.request)
                self.assertEqual(self.records.get('lead', 'os')['pending']['run_request'], native.request)
                return native.reply(run=dict(row))
            created[row['id']] = row
            return {'ok': False, 'code': 'runtime_timeout', 'run_request': native.request}

        native.overrides[('orchestration', 'run-show')] = run_show
        native.overrides[('orchestration', 'run-current')] = run_current
        native.overrides[('orchestration', 'run-create')] = run_create
        native.overrides[('orchestration', 'request-show')] = lambda _: native.reply(
            requestId=native.request, method='orchestration.runCreate', state='completed')

        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            res = rt.lifecycle('reestablish', 'lead', 'os', store=self.store, native=native)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['record']['run'], 'run_replay939')
        self.assertIsNone(res['record']['pending'])
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-create'),
                                              ('orchestration', 'run-create')])

    def test_1147_bring_back_running_lead_vanished_pane_resumes_same_run_no_card(self):
        import shlex

        for mode in ('cross_runtime', 'same_runtime', 'cross_boot'):
            with self.subTest(mode=mode):
                rec, _ = self._make_lead_record_923(state='running', run_generation=61)
                if mode == 'cross_runtime':
                    rec = self.records.change('lead', 'os', lambda r: r.update(
                        orca_runtime='rt-old-1147', boot_id=self.BOOT, runtime_history=[]))
                    live_rt = 'rt-new-1147'
                    show_code = 'terminal_handle_stale'
                elif mode == 'same_runtime':
                    rec = self.records.change('lead', 'os', lambda r: r.update(
                        orca_runtime='rt-same-1147', boot_id=self.BOOT, runtime_history=[]))
                    live_rt = 'rt-same-1147'
                    show_code = 'terminal_not_found'
                else:
                    rec = self.records.change('lead', 'os', lambda r: r.update(
                        orca_runtime='rt-prev-boot-1147',
                        boot_id='bbbbbbbb-1111-4111-8111-111111111111',
                        runtime_history=[]))
                    live_rt = 'rt-new-boot-1147'
                    show_code = 'terminal_handle_stale'

                native = RunWriterNative(rec, live=False)
                native.runtime = live_rt
                native.panes.clear()
                native.run.update(coordinator_handle=rec['terminal'], consumer_generation=61)
                absent = {'ok': False, 'code': show_code, 'outage': False,
                          '_meta': {'runtimeId': native.runtime}}
                native.overrides[('terminal', 'show')] = lambda words, _abs=absent, _rec=rec, _nat=native: (
                    _abs if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1]))
                )
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))
                    res = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)

                self.assertTrue(res['ok'], res)
                self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
                create = next(w for w, write in native.calls if write and w[:2] == ('terminal', 'create'))
                cmd = shlex.split(create[create.index('--command') + 1])
                self.assertIn('--resume', cmd)
                self.assertEqual(cmd[cmd.index('--resume') + 1], self.SESSION)
                self.assertNotIn('--session-id', cmd)
                saved = self.records.get('lead', 'os')
                self.assertEqual(saved['state'], 'running')
                self.assertEqual(saved['run'], rec['run'])
                self.assertEqual(saved['run_generation'], 62)
                self.assertEqual(saved['terminal'], native.new['handle'])
                self.assertEqual(saved['orca_runtime'], live_rt)
                self.assertEqual(saved['boot_id'], self.BOOT)
                self.assertEqual(saved['provider_session'], self.SESSION)
                self.assertEqual(saved['session_reuse'], {'mode': 'resumed', 'session': self.SESSION})

    def test_1289_a_record_with_any_old_advisor_choice_is_brought_back(self):
        for old in ({}, {'advisor_enabled': True}, {'advisor_enabled': False, 'advisor_choice': 'j3w1'}):
            with self.subTest(old=old):
                self._make_lead_record_923(state='running', run_generation=61)

                def older(row):
                    for key in [key for key in row if key.startswith('advisor')]:
                        del row[key]
                    row.update(old, orca_runtime='rt-same-1289', boot_id=self.BOOT, runtime_history=[])
                rec = self.records.change('lead', 'os', older)
                native = RunWriterNative(rec, live=False)
                native.runtime = rec['orca_runtime']
                native.panes.clear()
                native.run.update(coordinator_handle=rec['terminal'], consumer_generation=61)
                absent = {'ok': False, 'code': 'terminal_not_found', 'outage': False,
                          '_meta': {'runtimeId': native.runtime}}
                native.overrides[('terminal', 'show')] = lambda words, _rec=rec, _nat=native, _abs=absent: (
                    _abs if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1])))
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))
                    res = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)
                self.assertTrue(res['ok'], res)
                create = next(words for words, write in native.calls if write and words[:2] == ('terminal', 'create'))
                self.assertIn('--resume ' + self.SESSION, create[create.index('--command') + 1])
                self.assertNotIn('advisor', ' '.join(create).lower())

    def test_1147_bring_back_running_lead_vanished_pane_reestablishes_when_session_unresumable(self):
        import shlex

        for mode in ('cross_runtime', 'same_runtime'):
            with self.subTest(mode=mode):
                rec, _ = self._make_lead_record_923(state='running', run_generation=61)
                if mode == 'cross_runtime':
                    rec = self.records.change('lead', 'os', lambda r: r.update(
                        orca_runtime='rt-old-1147', boot_id=self.BOOT, runtime_history=[]))
                    live_rt = 'rt-new-1147'
                    show_code = 'terminal_handle_stale'
                else:
                    rec = self.records.change('lead', 'os', lambda r: r.update(
                        orca_runtime='rt-same-1147', boot_id=self.BOOT, runtime_history=[]))
                    live_rt = 'rt-same-1147'
                    show_code = 'terminal_not_found'

                native = RunWriterNative(rec, live=False)
                native.runtime = live_rt
                native.panes.clear()
                native.run.update(coordinator_handle=rec['terminal'], consumer_generation=61)
                absent = {'ok': False, 'code': show_code, 'outage': False,
                          '_meta': {'runtimeId': native.runtime}}
                native.overrides[('terminal', 'show')] = lambda words, _abs=absent, _rec=rec, _nat=native: (
                    _abs if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1]))
                )
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_retained_session_file', return_value=False))
                    res = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)

                self.assertTrue(res['ok'], res)
                self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
                create = next(w for w, write in native.calls if write and w[:2] == ('terminal', 'create'))
                cmd = shlex.split(create[create.index('--command') + 1])
                self.assertIn('--session-id', cmd)
                self.assertNotIn('--resume', cmd)
                new_session = cmd[cmd.index('--session-id') + 1]
                self.assertNotEqual(new_session, self.SESSION)
                saved = self.records.get('lead', 'os')
                self.assertEqual(saved['state'], 'running')
                self.assertEqual(saved['run'], rec['run'])
                self.assertEqual(saved['run_generation'], 62)
                self.assertEqual(saved['provider_session'], new_session)
                self.assertEqual(saved['session_reuse'], {'mode': 'started'})
                self.assertEqual(saved['runtime_history'][-1]['reason'], 'vanished_pane_reestablished')

    def test_1147_bring_back_running_lead_vanished_pane_fails_closed_when_unproved(self):
        for case, expected_code in (
            ('incomplete_inventory', 'rebind_inventory_unavailable'),
            ('show_outage', 'rebind_old_pane_unverified'),
            ('process_not_absent', 'rebind_process_unverified'),
            ('same_runtime_occupied', 'role_pane_conflict'),
        ):
            with self.subTest(case=case):
                rec, place = self._make_lead_record_923(state='running', run_generation=61)
                rec = self.records.change('lead', 'os', lambda r: r.update(
                    orca_runtime='rt-same-1147', boot_id=self.BOOT, runtime_history=[]))
                native = RunWriterNative(rec, live=False)
                native.runtime = 'rt-same-1147'
                native.panes.clear()
                native.run.update(coordinator_handle=rec['terminal'], consumer_generation=61)
                absent = {'ok': False, 'code': 'terminal_not_found', 'outage': False,
                          '_meta': {'runtimeId': native.runtime}}
                if case == 'show_outage':
                    absent = {'ok': False, 'code': 'orca_unavailable', 'outage': True,
                              '_meta': {'runtimeId': native.runtime}}
                if case == 'same_runtime_occupied':
                    foreign = dict(native.new, handle='term_foreign1147', incarnationId='inc-foreign-1147',
                                   worktreePath=place['worktree'], connected=True)
                    native.panes[foreign['handle']] = foreign
                if case == 'incomplete_inventory':
                    native.overrides[('terminal', 'list')] = lambda _: native.reply(
                        terminals=[], totalCount=1, truncated=True,
                        hostScope={'hostIds': ['local'], 'omittedHostIds': []})
                native.overrides[('terminal', 'show')] = lambda words, _abs=absent, _rec=rec, _nat=native: (
                    _abs if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1]))
                )
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    if case == 'process_not_absent':
                        stack.enter_context(patch.object(rt, '_prove_session_absent', return_value=False))
                    res = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)

                self.assertFalse(res['ok'], res)
                self.assertEqual((res['outcome'], res['code']), ('held', expected_code), res)
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('lead', 'os'), rec)

    def test_1147_bring_back_running_lead_ignores_exited_processless_ghost_tab_in_layout(self):
        rec, place = self._make_lead_record_923(state='running', run_generation=61)
        rec = self.records.change('lead', 'os', lambda r: r.update(
            orca_runtime='rt-old-1147', boot_id=self.BOOT, runtime_history=[]))
        native = RunWriterNative(rec, live=False)
        native.runtime = 'rt-new-1147'
        native.panes.clear()
        native.run.update(coordinator_handle=rec['terminal'], consumer_generation=61)
        ghost_row = {
            'handle': 'term_d085403e-8340-4cfc-9211-693ebdc3c792',
            'ptyId': None,
            'incarnationId': None,
            'orphaned': False,
            'worktreeId': 'repo::' + place['worktree'],
            'worktreePath': place['worktree'],
            'branch': 'refs/heads/os/lead',
            'tabId': '6361dd51-43ba-4e3c-830e-a9b32e716a44',
            'leafId': '495cb026-a53e-438e-b211-497ee43ae465',
            'connected': False,
            'writable': False,
            'executionHostId': 'local',
            'verdict': 'exited',
        }
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': native.runtime}}
        native.overrides[('terminal', 'show')] = lambda words: (
            stale if words[words.index('--terminal') + 1] == rec['terminal']
            else native.reply(terminal=native.panes.get(words[words.index('--terminal') + 1]))
        )
        native.overrides[('terminal', 'list')] = lambda _words: native.reply(
            terminals=[ghost_row, *native.panes.values()],
            totalCount=1 + len(native.panes),
            truncated=False,
            hostScope={'hostIds': ['local'], 'omittedHostIds': []},
            visualLayouts=[{
                'worktreePath': place['worktree'],
                'worktreeId': 'repo::' + place['worktree'],
                'root': {
                    'type': 'group',
                    'tabs': [{'tabId': ghost_row['tabId']}, *({'tabId': p['tabId']} for p in native.panes.values())],
                },
            }],
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))
            res = rt.lifecycle('bring-back', 'lead', 'os', store=self.store, native=native)

        self.assertTrue(res['ok'], res)
        self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
        saved = self.records.get('lead', 'os')
        self.assertEqual(saved['run'], rec['run'])
        self.assertEqual(saved['run_generation'], 62)
        self.assertEqual(saved['terminal'], native.new['handle'])

    def _make_theme_lead_record_660(self, *, state='retired', run_generation=5, boot_id=None,
                                    orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a'):
        """Reduced copy of the captured Dec 16 theme lead record (bb-theme.json)."""
        place = rt.placement('lead', 'theme')
        route = {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'}
        session = 'b9720722-5c5e-458f-851d-f589be0456e4'
        terminal = 'term_100f2771-7a32-456a-a557-576ccf88916c'
        incarnation = '68d9def1-c551-4adb-b6c3-329fc2244c04'
        row = {
            'schema': 'ce-role/v1',
            'role': 'lead',
            'project': 'theme',
            'title': 'Lead',
            'worktree': place['worktree'],
            'branch': place['branch'],
            'host': 'local',
            'boot_id': boot_id or self.BOOT,
            'orca_runtime': orca_runtime,
            'terminal': terminal,
            'incarnation': incarnation,
            'pane_key': '53eed6f1-cf10-48e1-916a-fcd686ca29f1:4601a269-44bc-40c2-aeb2-c62fa835246b',
            'run': 'run_934e2f578bd1',
            'run_generation': run_generation,
            'state': state,
            'pending': None,
            'retire_close': None,
            'session_conflict': None,
            'requested_route': route,
            'effective_route': route,
            'provider_session': session,
            'requested_provider_session': session,
            'provider_process': {'pid': 236365, 'start_ticks': '379466'},
            'session_observation': {
                'id': session,
                'source': 'provider_process',
                'terminal': terminal,
                'incarnation': incarnation,
            },
            'session_reuse': {'mode': 'resumed', 'session': session},
            'status_nonce': '695900c0157e43a58de7a600c2bf54f8',
            'parent': 'path:/home/j3w1/worktrees/os/director',
            'runtime_history': [],
            'updated_at': 1.0,
        }
        saved = self.records.change('lead', 'theme', lambda r: r.update(row), create=row)
        return saved, place

    def test_660_bring_back_retired_theme_lead_with_run_generation_drift_resumes_same_session(self):
        import shlex

        for mode in ('cross_runtime', 'same_runtime', 'cross_boot'):
            with self.subTest(mode=mode):
                if mode == 'cross_runtime':
                    rec, _ = self._make_theme_lead_record_660(
                        state='retired', run_generation=5, boot_id=self.BOOT,
                        orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                    )
                    live_rt = '99999999-aaaa-4bbb-8ccc-dddddddddddd'
                    show_code = 'terminal_handle_stale'
                elif mode == 'same_runtime':
                    rec, _ = self._make_theme_lead_record_660(
                        state='retired', run_generation=5, boot_id=self.BOOT,
                        orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                    )
                    live_rt = '4b88f93e-f3f9-48f4-bff3-175d889ec98a'
                    show_code = 'terminal_not_found'
                else:
                    rec, _ = self._make_theme_lead_record_660(
                        state='retired', run_generation=5,
                        boot_id='283ebc2f-ba70-4deb-ba6c-8b87c3f0981d',
                        orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                    )
                    live_rt = '99999999-aaaa-4bbb-8ccc-eeeeeeeeeeee'
                    show_code = 'terminal_handle_stale'

                native = RunWriterNative(rec, live=False)
                native.runtime = live_rt
                native.panes.clear()
                # Live Run drifted ahead of the recorded generation (5 -> 7) after run-use.
                native.run.update(coordinator_handle=None, consumer_generation=7)
                absent = {'ok': False, 'code': show_code, 'outage': False,
                          '_meta': {'runtimeId': native.runtime}}
                native.overrides[('terminal', 'show')] = lambda words, _abs=absent, _rec=rec, _nat=native: (
                    _abs if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1]))
                )
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))
                    res = rt.lifecycle('bring-back', 'lead', 'theme', store=self.store, native=native)

                self.assertTrue(res['ok'], res)
                self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
                create = next(w for w, write in native.calls if write and w[:2] == ('terminal', 'create'))
                cmd = shlex.split(create[create.index('--command') + 1])
                self.assertIn('--resume', cmd)
                self.assertEqual(cmd[cmd.index('--resume') + 1], rec['provider_session'])
                self.assertNotIn('--session-id', cmd)
                self.assertIn('--settings', cmd)
                saved = self.records.get('lead', 'theme')
                self.assertEqual(saved['state'], 'running')
                self.assertEqual(saved['run'], rec['run'])
                self.assertEqual(saved['run_generation'], 8)
                self.assertEqual(saved['terminal'], native.new['handle'])
                self.assertEqual(saved['orca_runtime'], live_rt)
                self.assertEqual(saved['boot_id'], self.BOOT)
                self.assertEqual(saved['provider_session'], rec['provider_session'])
                self.assertEqual(saved['session_reuse'], {'mode': 'resumed', 'session': rec['provider_session']})

    def test_660_bring_back_running_lead_vanished_after_orca_restart_with_run_generation_drift(self):
        import shlex

        rec, _ = self._make_theme_lead_record_660(
            state='running', run_generation=5, boot_id=self.BOOT,
            orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
        )
        native = RunWriterNative(rec, live=False)
        native.runtime = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        native.panes.clear()
        native.run.update(coordinator_handle=rec['terminal'], consumer_generation=7)
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                 '_meta': {'runtimeId': native.runtime}}
        native.overrides[('terminal', 'show')] = lambda words: (
            stale if words[words.index('--terminal') + 1] == rec['terminal']
            else native.reply(terminal=native.panes.get(words[words.index('--terminal') + 1]))
        )
        with contextlib.ExitStack() as stack:
            for ctx in self.host_patches():
                stack.enter_context(ctx)
            stack.enter_context(patch.object(rt, '_retained_session_file', return_value=True))
            res = rt.lifecycle('bring-back', 'lead', 'theme', store=self.store, native=native)

        self.assertTrue(res['ok'], res)
        self.assertEqual((res['code'], res['native_state']), ('started', 'live'))
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
        create = next(w for w, write in native.calls if write and w[:2] == ('terminal', 'create'))
        cmd = shlex.split(create[create.index('--command') + 1])
        self.assertIn('--resume', cmd)
        self.assertEqual(cmd[cmd.index('--resume') + 1], rec['provider_session'])
        saved = self.records.get('lead', 'theme')
        self.assertEqual(saved['state'], 'running')
        self.assertEqual(saved['run_generation'], 8)
        self.assertEqual(saved['provider_session'], rec['provider_session'])

    def test_660_bring_back_fails_closed_on_unsafe_drift_holder_session_or_unfenced_tab(self):
        for case, expected_code in (
            ('generation_regressed', 'run_generation_changed'),
            ('foreign_holder', 'run_holder_unverified'),
            ('stale_handle_unproved', 'rebind_old_pane_unverified'),
            ('process_still_live', 'rebind_process_unverified'),
            ('unfenced_reopened_tab', 'rebind_pane_conflict'),
        ):
            with self.subTest(case=case):
                rec, place = self._make_theme_lead_record_660(
                    state='retired', run_generation=5, boot_id=self.BOOT,
                    orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                )
                native = RunWriterNative(rec, live=False)
                native.runtime = '99999999-aaaa-4bbb-8ccc-ffffffffffff'
                native.panes.clear()
                native.run.update(coordinator_handle=None, consumer_generation=7)
                show_reply = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False,
                              '_meta': {'runtimeId': native.runtime}}
                if case == 'generation_regressed':
                    native.run['consumer_generation'] = 4
                elif case == 'foreign_holder':
                    native.run['coordinator_handle'] = 'term_foreign-660'
                elif case == 'stale_handle_unproved':
                    show_reply = {'ok': False, 'code': 'orca_unavailable', 'outage': True,
                                  '_meta': {'runtimeId': native.runtime}}
                elif case == 'unfenced_reopened_tab':
                    unfenced = dict(native.new, handle='term_reopened-660', incarnationId='inc-reopened-660',
                                    worktreePath=place['worktree'], connected=True, agentIdentity='claude')
                    native.panes[unfenced['handle']] = unfenced
                native.overrides[('terminal', 'show')] = lambda words, _sr=show_reply, _rec=rec, _nat=native: (
                    _sr if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1]))
                )
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(
                        rt, '_retained_session_file', return_value=(case != 'missing_session_file')))
                    if case == 'process_still_live':
                        stack.enter_context(patch.object(rt, '_prove_session_absent', return_value=False))
                    res = rt.lifecycle('bring-back', 'lead', 'theme', store=self.store, native=native)

                self.assertFalse(res['ok'], res)
                self.assertEqual((res['outcome'], res['code']), ('held', expected_code), res)
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('lead', 'theme'), rec)

    def test_660_reconcile_retired_record_with_no_process_updates_run_generation_and_holds_unsafe_cases(self):
        for mode in ('same_boot', 'cross_boot'):
            with self.subTest(mode=mode):
                rec, _ = self._make_theme_lead_record_660(
                    state='retired', run_generation=5,
                    boot_id=self.BOOT if mode == 'same_boot' else '283ebc2f-ba70-4deb-ba6c-8b87c3f0981d',
                    orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                )
                native = RunWriterNative(rec, live=False)
                native.runtime = '99999999-aaaa-4bbb-8ccc-111111111111'
                native.panes.clear()
                native.run.update(coordinator_handle=None, consumer_generation=7)
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    res = rt.lifecycle('reconcile', 'lead', 'theme', store=self.store, native=native, rebind=True)
                    self.assertTrue(res['ok'], res)
                    self.assertEqual((res['code'], res['native_state']), ('reconciled_retired', 'absent'))
                    saved = self.records.get('lead', 'theme')
                    self.assertEqual(saved['state'], 'retired')
                    self.assertEqual(saved['run_generation'], 7)
                    self.assertEqual(saved['terminal'], rec['terminal'])
                    self.assertEqual(saved['provider_session'], rec['provider_session'])
                    self.assertEqual(saved['orca_runtime'], rec['orca_runtime'])
                    self.assertEqual(saved['boot_id'], rec['boot_id'])
                    self.assertEqual(native.mutations(), [])
                    # Idempotent on repeat reconcile.
                    again = rt.lifecycle('reconcile', 'lead', 'theme', store=self.store, native=native, rebind=True)
                    self.assertTrue(again['ok'], again)
                    self.assertEqual((again['code'], again['native_state']), ('reconciled_retired', 'absent'))
                    self.assertEqual(self.records.get('lead', 'theme'), saved)

        for case, expected_code in (
            ('generation_regressed', 'rebind_run_conflict'),
            ('foreign_holder', 'rebind_run_conflict'),
            ('unfenced_reopened_tab', 'rebind_pane_conflict'),
            ('process_still_live', 'rebind_process_unverified'),
        ):
            with self.subTest(case=case):
                rec, place = self._make_theme_lead_record_660(
                    state='retired', run_generation=5, boot_id=self.BOOT,
                    orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                )
                native = RunWriterNative(rec, live=False)
                native.runtime = '99999999-aaaa-4bbb-8ccc-222222222222'
                native.panes.clear()
                native.run.update(coordinator_handle=None, consumer_generation=7)
                if case == 'generation_regressed':
                    native.run['consumer_generation'] = 4
                elif case == 'foreign_holder':
                    native.run['coordinator_handle'] = 'term_foreign-660'
                elif case == 'unfenced_reopened_tab':
                    unfenced = dict(native.new, handle='term_reopened-660', incarnationId='inc-reopened-660',
                                    worktreePath=place['worktree'], connected=True, agentIdentity='claude')
                    native.panes[unfenced['handle']] = unfenced
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    if case == 'process_still_live':
                        stack.enter_context(patch.object(rt, '_prove_session_absent', return_value=False))
                    res = rt.lifecycle('reconcile', 'lead', 'theme', store=self.store, native=native, rebind=True)

                self.assertFalse(res['ok'], res)
                self.assertEqual((res['outcome'], res['code']), ('held', expected_code), res)
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('lead', 'theme'), rec)

    def test_660_a1_2_bring_back_retired_rechecks_session_absence_before_create(self):
        for mode in ('cross_runtime', 'same_runtime'):
            with self.subTest(mode=mode):
                rec, _ = self._make_theme_lead_record_660(
                    state='retired', run_generation=5, boot_id=self.BOOT,
                    orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                )
                live_rt = ('99999999-aaaa-4bbb-8ccc-333333333333' if mode == 'cross_runtime'
                           else '4b88f93e-f3f9-48f4-bff3-175d889ec98a')
                show_code = 'terminal_handle_stale' if mode == 'cross_runtime' else 'terminal_not_found'
                native = RunWriterNative(rec, live=False)
                native.runtime = live_rt
                native.panes.clear()
                native.run.update(coordinator_handle=None, consumer_generation=7)
                absent = {'ok': False, 'code': show_code, 'outage': False,
                          '_meta': {'runtimeId': native.runtime}}
                native.overrides[('terminal', 'show')] = lambda words, _abs=absent, _rec=rec, _nat=native: (
                    _abs if words[words.index('--terminal') + 1] == _rec['terminal']
                    else _nat.reply(terminal=_nat.panes.get(words[words.index('--terminal') + 1]))
                )
                # Initial census in lifecycle() passes; recheck inside _launch_role before create sees a live session.
                checks = iter([True, True, False])
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    stack.enter_context(patch.object(rt, '_prove_session_absent', side_effect=lambda *a, **kw: next(checks, False)))
                    res = rt.lifecycle('bring-back', 'lead', 'theme', store=self.store, native=native)

                self.assertFalse(res['ok'], res)
                self.assertEqual((res['outcome'], res['code']), ('held', 'rebind_process_unverified'), res)
                self.assertEqual(native.mutations(), [])
                saved = self.records.get('lead', 'theme')
                self.assertEqual(saved['state'], 'retired')
                self.assertIsNone(saved['pending'])

    def test_660_a1_3_reconcile_retired_revalidates_evidence_under_guard(self):
        for case, expected_code in (
            ('run_transferred', 'rebind_run_conflict'),
            ('generation_changed', 'rebind_run_conflict'),
            ('pane_appeared', 'rebind_pane_conflict'),
            ('session_started', 'rebind_process_unverified'),
        ):
            with self.subTest(case=case):
                rec, place = self._make_theme_lead_record_660(
                    state='retired', run_generation=5, boot_id=self.BOOT,
                    orca_runtime='4b88f93e-f3f9-48f4-bff3-175d889ec98a',
                )
                native = RunWriterNative(rec, live=False)
                native.runtime = '99999999-aaaa-4bbb-8ccc-444444444444'
                native.panes.clear()
                native.run.update(coordinator_handle=None, consumer_generation=7)
                run_calls = [0]
                list_calls = [0]

                def run_show(_words, _case=case, _nat=native, _calls=run_calls):
                    _calls[0] += 1
                    if _calls[0] == 2:
                        if _case == 'run_transferred':
                            _nat.run['coordinator_handle'] = 'term_foreign-race'
                        elif _case == 'generation_changed':
                            _nat.run['consumer_generation'] = 8
                    return _nat.reply(run=dict(_nat.run))

                def term_list(_words, _case=case, _nat=native, _place=place, _calls=list_calls):
                    _calls[0] += 1
                    if _calls[0] == 2 and _case == 'pane_appeared':
                        live = dict(_nat.new, handle='term_race-pane', incarnationId='inc-race-pane',
                                    worktreePath=_place['worktree'], connected=True, agentIdentity='claude')
                        _nat.panes[live['handle']] = live
                    return _nat.reply(terminals=list(_nat.panes.values()),
                                      totalCount=len(_nat.panes), truncated=False,
                                      hostScope={'hostIds': ['local'], 'omittedHostIds': []})

                native.overrides[('orchestration', 'run-show')] = run_show
                native.overrides[('terminal', 'list')] = term_list
                absent_checks = iter([True, False]) if case == 'session_started' else None
                with contextlib.ExitStack() as stack:
                    for ctx in self.host_patches():
                        stack.enter_context(ctx)
                    if absent_checks is not None:
                        stack.enter_context(patch.object(
                            rt, '_prove_session_absent', side_effect=lambda *a, **kw: next(absent_checks, False)))
                    res = rt.lifecycle('reconcile', 'lead', 'theme', store=self.store, native=native, rebind=True)

                self.assertFalse(res['ok'], res)
                self.assertEqual((res['outcome'], res['code']), ('held', expected_code), res)
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.records.get('lead', 'theme'), rec)


class StandingRoleReadback1165Tests(unittest.TestCase):
    """#1165 Part 1a: a standing role is BACK only when its live launch, pane and retained Run are all proved."""

    BOOT = '12345678-1234-4234-8234-123456789abc'
    HANDLE, RUN = 'term_role1165', 'run_role1165'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.store = st.Store(self.root / 'store', self.root / 'anchor' / 'instance')
        self.store.init()
        self.records = rt.RoleRecords(self.store)
        self.registry = CoordinatorRegistry(self.root)
        self.enterContext(self.registry.reader())
        self.enterContext(patch.object(rt.st, 'boot_id', return_value=self.BOOT))
        self.enterContext(patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid())))

    def role(self, role='director', project=None, **changes):
        route = rt.default_route(role, project)
        session = '11111111-2222-4333-8444-555555555555'
        row = dict(rt.placement(role, project), schema=rt.SCHEMA, state='running', host='local', boot_id=self.BOOT,
                   requested_route=route, effective_route=route, terminal=self.HANDLE, incarnation='inc-1',
                   pane_key='tab1:leaf1', run=self.RUN, run_generation=4, orca_runtime='rt-1165',
                   provider_session=session, requested_provider_session=session, status_nonce='a' * 32, pending=None)
        row.update(changes)
        return self.records.change(role, project, lambda _row: None, create=row)

    def observed(self, record, **changes):
        return dict({'process': {'pid': 912, 'start_ticks': '12'}, 'handle': self.HANDLE, 'pane_key': 'tab1:leaf1',
                     'argv': rt.provider_argv(record), 'scope': ['none']}, **changes)

    def native(self, record, *, pane=(), shown=(), current=(), runtime='rt-1165'):
        """Orca as it answers for one role. `current=None` is no Run; a string is an Orca error code."""
        bound = {'id': self.RUN, 'objective': 'Role', 'coordinator_handle': self.HANDLE, 'consumer_generation': 4,
                 'legacy': 0}
        rows = {
            ('terminal', 'show'): ('terminal', dict({
                'handle': self.HANDLE, 'incarnationId': 'inc-1', 'connected': True, 'orphaned': False,
                'executionHostId': 'local', 'worktreePath': record['worktree'], 'tabId': 'tab1', 'leafId': 'leaf1',
                'agentIdentity': 'claude'}, **dict(pane))),
            ('orchestration', 'run-show'): ('run', shown if isinstance(shown, str) else dict(bound, **dict(shown))),
            ('orchestration', 'run-current'): (
                'run', current if current is None or isinstance(current, str) else dict(bound, **dict(current))),
        }

        def orca(*words, write=False, timeout=30):
            if words[:2] not in rows:
                raise AssertionError(f'A readback must only read: {words}')
            field, row = rows[words[:2]]
            if isinstance(row, str):
                return {'ok': False, 'code': row, '_meta': {'runtimeId': runtime}}
            return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {field: row}}

        return types.SimpleNamespace(orca=Mock(side_effect=orca))

    def recover(self, record, native, *, observed=None, **kwargs):
        with patch.object(rt, 'standing_role_process', return_value=observed or self.observed(record)):
            result = rt.recover_standing_roles(self.store, native, **kwargs)
        self.assertTrue(all(not call.kwargs.get('write') for call in native.orca.call_args_list))
        return result['ok'], result['items'][0]

    def test_director_is_back_only_when_pane_and_run_agree_from_both_sides(self):
        record = self.role()
        self.registry.register(self.RUN, self.HANDLE)
        ok, item = self.recover(record, self.native(record))
        self.assertEqual((ok, item['status'], item['fenced'], item['associated']), (True, 'back', True, True), item)
        for native, code in (
            ({'shown': {'coordinator_handle': None}}, 'run_holder_missing'),
            ({'shown': {'coordinator_handle': 'term_other'}}, 'run_holder_mismatch'),
            ({'shown': {'consumer_generation': 3}}, 'run_generation_older'),
            ({'shown': 'runtime_unavailable'}, 'run_unreadable'),
            ({'current': None}, 'run_current_mismatch'),
            ({'current': {'id': 'run_other'}}, 'run_current_mismatch'),
            ({'current': {'consumer_generation': 5}}, 'run_current_mismatch'),
            ({'current': 'runtime_unavailable'}, 'run_current_unverified'),
            ({'pane': {'connected': False}}, 'terminal_disconnected'),
            ({'pane': {'worktreePath': '/elsewhere'}}, 'terminal_worktree_mismatch'),
            ({'pane': {'paneKey': 'other-tab:other-leaf'}}, 'terminal_pane_mismatch'),
            ({'pane': {'tabId': None}}, 'terminal_pane_mismatch'),
            ({'pane': {'incarnationId': 'inc-2'}}, 'terminal_incarnation_mismatch'),
        ):
            with self.subTest(native=native):
                ok, item = self.recover(record, self.native(record, **native))
                self.assertEqual((ok, item['status'], item['code'], item['fenced'], item['associated']),
                                 (False, 'held', code, True, False), item)
                self.assertTrue(item['message'])
                self.assertIn('roles director reconcile', item['fallback'])
                self.assertEqual(self.records.get('director')['incarnation'], 'inc-1')

    def test_unregistered_or_unreadable_coordinator_handle_is_held(self):
        record = self.role()
        self.registry.register(self.RUN, 'term_old-director')
        _, item = self.recover(record, self.native(record))
        self.assertEqual((item['status'], item['code']), ('held', 'run_handle_unregistered'))
        self.registry.path.unlink()
        _, item = self.recover(record, self.native(record))
        self.assertEqual((item['status'], item['code']), ('held', 'run_handles_unverified'))

    def test_director_catalog_names_each_missing_part(self):
        record = self.role()
        argv = rt.provider_argv(record)
        self.assertEqual(rt.director_catalog_gaps(record, argv), [])

        def without(flag, value=True):
            at = argv.index(flag)
            return argv[:at] + argv[at + 1 + value:]

        def changed(flag, change):
            at = argv.index(flag) + 1
            return argv[:at] + [change(argv[at])] + argv[at + 1:]

        for live, named in (
            (without('--strict-mcp-config', False), '--strict-mcp-config'),
            (without('--mcp-config'), '--mcp-config'),
            (changed('--mcp-config', lambda _: '{"mcpServers":{"foreign":{}}}'), '--mcp-config'),
            (changed('--mcp-config', lambda _: '{}'), '--mcp-config'),
            (without('--disallowed-tools'), '--disallowed-tools'),
            (changed('--disallowed-tools', lambda _: 'mcp__other'), '--disallowed-tools'),
            (changed('--settings', lambda _: '{}'), 'hooks'),
            (without('--autocompact'), '--autocompact'),
            (['claude'], '--mcp-config'),
        ):
            with self.subTest(named=named):
                self.assertIn(named, ' '.join(rt.director_catalog_gaps(record, live)))

    def test_director_without_its_catalog_is_held_even_when_associated(self):
        record = self.role()
        self.registry.register(self.RUN, self.HANDLE)
        argv = [word.replace('mcp__om-browser', 'mcp__other') for word in rt.provider_argv(record)]
        _, item = self.recover(record, self.native(record), observed=self.observed(record, argv=argv))
        self.assertEqual((item['status'], item['code'], item['fenced'], item['associated']),
                         ('held', 'director_catalog_unverified', False, True))
        self.assertIn('--disallowed-tools', item['message'])

    def test_manual_reconcile_always_reports_both_proofs(self):
        record = self.role()
        with patch.object(rt, 'standing_role_process', return_value=self.observed(record)):
            reconcile = lambda native: rt.lifecycle('reconcile', 'director', store=self.store, native=native, rebind=True)
            held = reconcile(self.native(record, current=None))
            self.registry.register(self.RUN, self.HANDLE)
            back = reconcile(self.native(record))
        self.assertEqual((held['ok'], held['fenced'], held['associated'], held['unproved']['code']),
                         (True, True, False, 'run_current_mismatch'))
        self.assertEqual((back['ok'], back['fenced'], back['associated']), (True, True, True))
        self.assertNotIn('unproved', back)

    def test_a_provider_that_does_not_name_its_terminal_and_pane_is_never_associated(self):
        """#1178 a2.1: neither the readback nor a manual reconcile fills a missing live link from the record."""
        record = self.role()
        self.registry.register(self.RUN, self.HANDLE)
        for missing in ({'handle': None, 'pane_key': None}, {'handle': None}, {'pane_key': None}):
            with self.subTest(missing=missing), \
                 patch.object(rt, 'standing_role_process', return_value=self.observed(record, **missing)):
                for proof in (rt.standing_role_readback(self.native(record), record),
                              rt.lifecycle('reconcile', 'director', store=self.store, native=self.native(record), rebind=True)):
                    self.assertEqual((proof['fenced'], proof['associated'], proof['unproved']['code']),
                                     (True, False, 'terminal_unlinked'), proof)

    def test_owner_observation_without_a_terminal_handle_is_held_not_an_error(self):
        """#1178 a2.1: the broker accepts an observation with only `process` and `pane_key`."""
        import om_hermes_broker as broker

        record = self.role('lead', 'pod')
        self.registry.register(self.RUN, self.HANDLE)
        denied = rt.RoleProblem('held', 'rebind_process_unverified', 'The process could not be read.')
        denied.__context__ = PermissionError(errno.EACCES, 'denied')
        for seen in ({'pane_key': 'tab1:leaf1'}, {}):
            with self.subTest(seen=seen), \
                 patch.object(rt, 'standing_role_process', side_effect=denied), \
                 patch.object(rt, 'process_stat', return_value={'uid': os.geteuid(), 'start_ticks': '12'}), \
                 patch.object(broker, 'standing_role_read',
                              return_value=dict(seen, process={'pid': 912, 'start_ticks': '12'})):
                proof = rt.standing_role_readback(self.native(record), record)
                self.assertEqual((proof['associated'], proof['unproved']['code']), (False, 'terminal_unlinked'))

    def test_held_manual_reconcile_of_a_settled_role_reports_the_failed_proof(self):
        """#1178 a2.6: a really started Director with no live process, or an unreadable one."""
        started = _start_real_role(self.store, 'director', 'os', handle=self.HANDLE, inc='inc-1', run_id=self.RUN)
        self.assertTrue(rt.settled_standing_role(started))
        conflict = rt.RoleProblem('held', 'role_process_duplicate', 'Two live providers hold this role.')
        for process, code in (({'return_value': None}, 'rebind_process_unverified'),
                              ({'side_effect': conflict}, 'role_process_duplicate')):
            with self.subTest(code=code), patch.object(rt, 'standing_role_process', **process):
                held = rt.lifecycle('reconcile', 'director', store=self.store, native=self.native(started), rebind=True)
                self.assertEqual((held['ok'], held['outcome'], held['code']), (False, 'held', code))
                self.assertEqual((held['fenced'], held['associated']), (False, False))
                self.assertEqual(held['unproved'], {'code': code, 'message': held['message']})

    def test_readback_changes_nothing_and_needs_a_live_settled_role(self):
        record = self.role()
        self.registry.register(self.RUN, self.HANDLE)
        native = self.native(record)
        with patch.object(rt, 'standing_role_process', return_value=self.observed(record)), \
             patch.object(rt.RoleRecords, 'change_locked', side_effect=AssertionError('A readback never writes.')):
            self.assertEqual(rt.standing_role_readback(native, record), {'fenced': True, 'associated': True})
            for stale in (None, dict(record, state='parked'), dict(record, boot_id='0' * 8 + record['boot_id'][8:]),
                          dict(record, pending={'action': 'resume'})):
                self.assertEqual(rt.standing_role_readback(native, stale)['unproved']['code'], 'role_record_unsettled')
            for changed, code in ((dict(record, terminal='term_saved'), 'terminal_record_mismatch'),
                                  (dict(record, orca_runtime='rt-before'), 'terminal_runtime_mismatch')):
                self.assertEqual(rt.standing_role_readback(native, changed)['unproved']['code'], code)
        with patch.object(rt, 'standing_role_process', return_value=None):
            proof = rt.standing_role_readback(native, record)
        self.assertEqual((proof['fenced'], proof['associated'], proof['unproved']['code']),
                         (False, False, 'rebind_process_unverified'))

    def test_restored_lead_without_its_own_proof_is_read_back(self):
        record = self.role('lead', 'pod')
        with patch.object(rt, '_reconcile_reopened', return_value={'ok': True, 'code': 'reconciled_rebound', 'record': record}):
            _, item = self.recover(record, self.native(record, shown={'coordinator_handle': None}))
            self.assertEqual((item['status'], item['code']), ('held', 'run_holder_missing'))
            self.registry.register(self.RUN, self.HANDLE)
            _, item = self.recover(record, self.native(record))
            self.assertEqual((item['status'], item['code'], item['associated']), ('back', 'reconciled_rebound', True))

    def test_lead_readback_uses_the_owner_observation_when_this_service_may_not_read_the_process(self):
        import om_hermes_broker as broker

        record = self.role('lead', 'pod')
        self.registry.register(self.RUN, self.HANDLE)
        denied = rt.RoleProblem('held', 'rebind_process_unverified', 'The process could not be read.')
        denied.__context__ = PermissionError(errno.EACCES, 'denied')
        live = {'uid': os.geteuid(), 'start_ticks': '12'}
        for seen, stat_row, expected in (
            (self.observed(record), live, {'fenced': True, 'associated': True}),
            (None, live, 'rebind_process_unverified'),
            (self.observed(record), dict(live, start_ticks='99'), 'rebind_process_unverified'),
        ):
            with self.subTest(expected=expected, stat_row=stat_row), \
                 patch.object(rt, 'standing_role_process', side_effect=denied), \
                 patch.object(rt, 'process_stat', return_value=stat_row), \
                 patch.object(broker, 'standing_role_read', return_value=seen) as owner_read:
                proof = rt.standing_role_readback(self.native(record), record)
                self.assertEqual(proof if isinstance(expected, dict) else proof['unproved']['code'], expected)
                owner_read.assert_called_once()

    def test_parked_and_retired_roles_are_skipped_even_when_a_pane_occupies_their_worktree(self):
        for state in ('parked', 'retired'):
            with self.subTest(state=state):
                record = self.role('lead', 'pod', state=state) if state == 'parked' else self.records.change(
                    'lead', 'pod', lambda row: row.update(state='retired'))
                inventory = {self.HANDLE: {'connected': True, 'worktreePath': record['worktree'], 'agentIdentity': 'claude'}}
                with patch.object(rt, '_rebind_inventory', return_value=(inventory, 'rt-1165')), \
                     patch.object(rt, '_reconcile_reopened', side_effect=AssertionError('never adopted')):
                    ok, item = self.recover(record, self.native(record))
                self.assertEqual((ok, item['status'], item['code']), (True, 'skipped', state))

    def test_unsupported_provider_is_never_adopted(self):
        with self.assertRaises(rt.RoleProblem) as held:
            rt._reopened_provider({'agentIdentity': 'unknown-agent', 'worktreePath': '/tmp/x'}, role='director')
        self.assertEqual(held.exception.code, 'rebind_launch_unverified')

    def test_coordinator_handles_are_unknown_when_the_database_cannot_answer(self):
        self.registry.register(self.RUN, self.HANDLE, 'term_before')
        self.assertEqual(rt.run_coordinator_handles(self.RUN), {self.HANDLE, 'term_before'})
        self.assertEqual(rt.run_coordinator_handles('run_other'), frozenset())
        empty = self.root / 'empty.db'
        sqlite3.connect(empty).close()
        self.assertIsNone(rt.run_coordinator_handles(self.RUN, db=empty))
        self.assertIsNone(rt.run_coordinator_handles(self.RUN, db=self.root / 'absent.db'))

    def test_root_leaves_new_status_folders_and_files_with_their_owner(self):
        base = self.root / 'status'
        base.mkdir(mode=0o700)
        given = []
        with patch.object(rt.c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
             patch.object(rt.os, 'geteuid', return_value=0), \
             patch.object(rt.os, 'fchown', side_effect=lambda fd, uid, gid: given.append(
                 (os.readlink(f'/proc/self/fd/{fd}'), uid, gid))):
            for _ in range(2):
                os.close(rt.status_directory(base / 'new', create=True))
            rt.write_status_file(base / 'new' / 'card.json', b'{}')
        self.assertEqual(given[0], (str(base / 'new'), os.getuid(), os.getgid()))
        self.assertEqual(len(given), 2, given)
        self.assertTrue(given[1][0].startswith(str(base / 'new') + '/'))



class RetainedRunReassociation1165Tests(unittest.TestCase):
    """#1165 Part 1b: a role that is back in its pane gets its retained Run back, and never at another seat's cost."""

    BOOT, RUNTIME = '12345678-1234-4234-8234-123456789abc', 'rt-after'
    HANDLE, FORMER, RUN = 'term_role-new', 'term_role-old', 'run_role1165'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.store = st.Store(self.root / 'store', self.root / 'anchor' / 'instance')
        self.store.init()
        self.records = rt.RoleRecords(self.store)
        self.registry = CoordinatorRegistry(self.root)
        for context in (self.registry.reader(), patch.object(rt.st, 'boot_id', return_value=self.BOOT),
                        patch.object(rt.c, 'uidgid', return_value=(os.geteuid(), os.getegid()))):
            self.enterContext(context)
        route, session = rt.default_route('director'), '11111111-2222-4333-8444-555555555555'
        former = dict(rt.placement('director'), role='director', project='os', host='local', run=self.RUN,
                      terminal=self.FORMER, incarnation='inc-0')
        self.record = self.records.change('director', None, lambda _row: None, create=dict(
            rt.placement('director'), schema=rt.SCHEMA, state='running', host='local', boot_id=self.BOOT,
            requested_route=route, effective_route=route, terminal=self.HANDLE, incarnation='inc-1',
            pane_key='tab1:leaf1', run=self.RUN, run_generation=4, orca_runtime=self.RUNTIME,
            provider_session=session, requested_provider_session=session, status_nonce='a' * 32, pending=None,
            runtime_history=[{'kind': 'rebind', 'prior': former, 'current': {}}]))
        self.orca = OrcaRuns(self.registry, self.RUNTIME)
        self.orca.pane(self.HANDLE, self.record['worktree'])
        self.observed = {'process': {'pid': 912, 'start_ticks': '12'}, 'handle': self.HANDLE,
                         'pane_key': 'tab1:leaf1', 'argv': rt.provider_argv(self.record), 'scope': ['none']}
        self.process = self.enterContext(patch.object(rt, 'standing_role_process',
                                                      side_effect=lambda *_a, **_kw: copy.deepcopy(self.observed)))

    def recover(self, effect_check=lambda: None):
        result = rt.recover_standing_roles(self.store, self.orca, effect_check=effect_check)
        return result['items'][0]

    def bound(self):
        self.assertEqual(self.orca.uses(), [('orchestration', 'run-use', '--id', self.RUN, '--from', self.HANDLE,
                                             '--environment', 'local')])
        run = self.orca.runs[self.RUN]
        self.assertEqual((run['coordinator_handle'], run['coordinator_pane_key']), (self.HANDLE, 'tab1:leaf1'))
        self.assertIn(self.HANDLE, rt.run_coordinator_handles(self.RUN))
        self.assertEqual(self.records.get('director')['run_generation'], run['consumer_generation'])

    def untouched(self, item, code):
        self.assertEqual((item['status'], item['code'], item['fenced'], item['associated']),
                         ('held', code, True, False), item)
        self.assertEqual(self.orca.uses(), [])

    def test_a_role_back_in_a_new_pane_takes_its_run_from_its_proved_stale_terminal(self):
        for holder in (None, self.FORMER):
            with self.subTest(holder=holder):
                self.setUp()
                self.orca.run(self.RUN, holder)
                item = self.recover()
                self.assertEqual((item['status'], item['fenced'], item['associated']), ('back', True, True), item)
                self.bound()

    def test_a_disconnected_row_of_the_exact_former_terminal_also_proves_it_stale(self):
        self.orca.run(self.RUN, self.FORMER)
        former = self.orca.pane(self.FORMER, self.record['worktree'], incarnationId='inc-0', connected=False, tabId='tab0')
        self.assertEqual(self.recover()['status'], 'back')
        self.bound()
        for change in ({'incarnationId': 'inc-other'}, {'worktreePath': '/elsewhere'}, {'connected': None}, {'connected': True}):
            with self.subTest(change=change):
                self.setUp()
                self.orca.run(self.RUN, self.FORMER)
                self.orca.panes[self.FORMER] = dict(former, **change)
                self.untouched(self.recover(), 'run_holder_mismatch')

    def test_the_current_holder_is_registered_when_only_its_membership_is_missing(self):
        self.orca.run(self.RUN, self.HANDLE, pane_key='tab1:leaf1')
        self.registry.register(self.RUN, self.FORMER)
        self.assertEqual(self.recover()['status'], 'back')
        self.bound()

    def test_a_pane_on_another_run_is_never_detached_from_it(self):
        self.orca.run(self.RUN, self.FORMER)
        other = dict(self.orca.run('run_other', self.HANDLE, pane_key='tab1:leaf1'))
        item = self.recover()
        self.untouched(item, 'run_holder_mismatch')
        self.assertIn('another Run', item['message'])
        self.assertEqual(self.orca.runs['run_other'], other)

    def test_standing_seat_returns_from_closed_objective_run_and_stays_on_open_objective_run(self):
        """#405 c3: seat repair returns a standing seat from a closed objective Run, never from an open one."""
        home = self.root / 'home'
        obj_dir = home / '.local' / 'state' / 'pod' / 'objectives' / 'j3w1--os'
        obj_dir.mkdir(parents=True)

        def write_log(name, entries):
            path = obj_dir / f'{name}.jsonl'
            path.write_text(''.join(json.dumps(entry) + '\n' for entry in entries), encoding='utf-8')
            return path

        def seat_on_objective(obj_run):
            self.setUp()
            # Register obj_run first so run-current returns obj_run while standing Run still names HANDLE.
            self.orca.run(obj_run, self.HANDLE, pane_key='tab1:leaf1')
            self.orca.run(self.RUN, self.HANDLE, pane_key='tab1:leaf1')
            self.registry.register(self.RUN, self.HANDLE)

        open_entries = [
            {'kind': 'objective', 'id': 'issue-901', 'repository': 'j3w1/os',
             'worktree': self.record['worktree'], 'run': 'run_obj-open', 'at': '2027-01-02T00:00:00Z'},
            {'kind': 'criterion', 'id': 'c1', 'state': 'open', 'at': '2027-01-02T00:00:01Z'},
        ]
        log_path = write_log('issue-901', open_entries)
        clean_env = {k: v for k, v in os.environ.items() if k not in ('POD_STATE_HOME', 'XDG_STATE_HOME')}
        with patch.object(rt.c, 'HOME', home), patch.dict(os.environ, clean_env, clear=True):
            # 1. Open objective: seat stays where it is, zero run-use calls.
            seat_on_objective('run_obj-open')
            self.untouched(self.recover(), 'run_current_mismatch')
            self.assertEqual(self.orca.runs['run_obj-open']['coordinator_handle'], self.HANDLE)

            # 2. Closed objective (dropped): seat repair returns seat to its standing Run.
            write_log('issue-901', [
                *open_entries,
                {'kind': 'objective', 'dropped': True, 'at': '2027-01-02T00:05:00Z'},
            ])
            seat_on_objective('run_obj-open')
            item = self.recover()
            self.assertEqual((item['status'], item['fenced'], item['associated']), ('back', True, True), item)
            self.bound()

            # 3. Closed objective (merged): seat repair also returns seat to its standing Run.
            log_path.unlink()
            write_log('issue-902', [
                {'kind': 'objective', 'id': 'issue-902', 'repository': 'j3w1/os',
                 'worktree': self.record['worktree'], 'run': 'run_obj-merged', 'at': '2027-01-02T00:00:00Z'},
                {'kind': 'criterion', 'id': 'c1', 'state': 'met', 'at': '2027-01-02T00:04:00Z'},
                {'kind': 'effect', 'id': 'e1', 'effect': 'merge', 'phase': 'intent', 'at': '2027-01-02T00:04:30Z'},
                {'kind': 'effect', 'id': 'e1', 'effect': 'merge', 'phase': 'outcome', 'merged': True,
                 'at': '2027-01-02T00:05:00Z'},
            ])
            seat_on_objective('run_obj-merged')
            item = self.recover()
            self.assertEqual((item['status'], item['fenced'], item['associated']), ('back', True, True), item)
            self.bound()

            # 4. Regression for a1.2: a clean Orca run-use refusal holds without setting bind_unproved,
            # so a subsequent recovery pass can still succeed.
            seat_on_objective('run_obj-merged')
            self.orca.before[('orchestration', 'run-use')] = lambda _: self.orca.refuse('run_use_denied')
            refused_item = self.recover()
            self.assertEqual((refused_item['status'], refused_item['code'], refused_item.get('bind_unproved')),
                             ('held', 'run_current_mismatch', None), refused_item)
            self.assertIn('run_use_denied', refused_item['message'])
            del self.orca.before[('orchestration', 'run-use')]
            retry_item = self.recover()
            self.assertEqual((retry_item['status'], retry_item['fenced'], retry_item['associated']),
                             ('back', True, True), retry_item)

            # 5. Regression for a1.3: a standing Run naming this handle with a different pane key stays held.
            seat_on_objective('run_obj-merged')
            self.orca.runs[self.RUN]['coordinator_pane_key'] = 'tab9:leaf9'
            self.untouched(self.recover(), 'run_current_mismatch')

            # 6. Malformed Pod log in objectives dir fails closed: seat stays where it is.
            (obj_dir / 'bad-log.jsonl').write_text('{not-json\n', encoding='utf-8')
            seat_on_objective('run_obj-merged')
            self.untouched(self.recover(), 'run_current_mismatch')

    def test_a_reply_without_its_run_field_is_unread_not_unbound(self):
        self.orca.run(self.RUN, None)
        for reply in (lambda _: self.orca.reply(), lambda _: self.orca.refuse('runtime_unavailable'),
                      lambda _: dict(self.orca.reply(run=None), _meta={'runtimeId': 'rt-other'})):
            self.orca.before[('orchestration', 'run-current')] = reply
            self.untouched(self.recover(), 'run_holder_missing')

    def test_only_a_terminal_the_role_had_before_may_lose_the_run(self):
        self.orca.run(self.RUN, 'term_stranger')
        self.untouched(self.recover(), 'run_holder_mismatch')

    def test_an_unread_former_terminal_is_not_stale(self):
        self.orca.run(self.RUN, self.FORMER)
        show = lambda words: self.orca.refuse('runtime_unavailable') if self.FORMER in words else None
        self.orca.before[('terminal', 'show')] = show
        self.untouched(self.recover(), 'run_holder_mismatch')

    def test_a_pane_without_its_exact_layout_or_incarnation_gets_no_run(self):
        for change in ({'tabId': None}, {'leafId': 'leaf2'}, {'paneKey': 'tab9:leaf9'}, {'incarnationId': 'inc-2'},
                       {'connected': False}, {'worktreePath': '/elsewhere'}):
            with self.subTest(change=change):
                self.setUp()
                self.orca.run(self.RUN, None)
                self.orca.panes[self.HANDLE].update(change)
                item = self.recover()
                self.assertEqual((item['status'], self.orca.uses()), ('held', []), item)

    def test_either_side_moving_before_the_effect_stops_it(self):
        """#1165 a4.1: the target moves while the Run is read, or the Run moves while the target is read."""
        def on_call(command, number, change):
            seen = []

            def hook(_words):
                seen.append(1)
                if len(seen) == number:
                    change()
            self.orca.before[command] = hook

        take = lambda: self.orca.run('run_other', self.HANDLE)
        give = lambda: self.orca.runs[self.RUN].update(coordinator_handle='term_rival', consumer_generation=9)
        # The role's own proof reads run-show once. Then each side is read before the write and again at it.
        for command, number, change in ((('orchestration', 'run-show'), 2, take), (('orchestration', 'run-current'), 1, give),
                                        (('orchestration', 'run-current'), 2, give)):
            with self.subTest(command=command, number=number):
                self.setUp()
                self.orca.run(self.RUN, None)
                on_call(command, number, change)
                self.assertEqual((self.recover()['status'], self.orca.uses()), ('held', []))

    def test_a_run_that_claims_the_pane_during_the_last_source_reads_stays_on_it(self):
        """#1178 a9.1: run-create or run-use can land on the pane while the Run or its stale holder is read."""
        for command, number in ((('orchestration', 'run-show'), 3), (('terminal', 'show'), 2)):
            with self.subTest(command=command):
                self.setUp()
                self.orca.run(self.RUN, self.FORMER)
                seen = []

                def claim(words):
                    if command[0] == 'orchestration' or self.FORMER in words:
                        seen.append(1)
                        if len(seen) == number:
                            self.orca.run('run_other', self.HANDLE, pane_key='tab1:leaf1')

                self.orca.before[command] = claim
                item = self.recover()
                self.assertEqual((item['status'], self.orca.uses(), len(seen) >= number), ('held', [], True), item)
                self.assertEqual(self.orca.runs['run_other']['coordinator_handle'], self.HANDLE)

    def test_an_unreadable_registry_is_never_taken_for_a_missing_registration(self):
        """#1178 a9.13: nothing says the pane is unregistered, so no Run use is sent."""
        self.orca.run(self.RUN, self.HANDLE, pane_key='tab1:leaf1')
        seat = rt.RunSeat(self.HANDLE, 'inc-1', 'tab1:leaf1', self.record['worktree'], self.RUNTIME)
        with patch.object(rt, 'run_coordinator_handles', return_value=None), self.assertRaises(rt.RoleProblem) as held:
            rt.reassociate_run(self.orca, seat, self.RUN, former=[], generation=4, guard=contextlib.nullcontext)
        self.assertEqual((held.exception.outcome, held.exception.code, self.orca.uses()),
                         ('held', 'rebind_run_handles_unverified', []))

    def test_the_process_the_record_and_the_authority_are_checked_again_at_the_effect(self):
        from om_admin import Refusal

        def replaced():
            self.observed = dict(self.observed, process={'pid': 913, 'start_ticks': '13'})

        def parked():
            self.records.change('director', None, lambda row: row.update(state='parked'))

        for change in (replaced, parked):
            with self.subTest(change=change.__name__):
                self.setUp()
                self.orca.run(self.RUN, None)
                self.orca.before[('orchestration', 'run-current')] = lambda _words, change=change: change()
                self.assertEqual((self.recover()['status'], self.orca.uses()), ('held', []))
        self.setUp()
        self.orca.run(self.RUN, None)
        stopped = []

        def effect_check():
            if stopped:
                raise Refusal('administration_stopped', 'Stopped.')

        self.orca.before[('orchestration', 'run-current')] = lambda _words: stopped.append(1)
        self.assertEqual((self.recover(effect_check)['status'], self.orca.uses()), ('held', []))

    def test_a_lost_reply_is_settled_by_readback_and_an_unproved_bind_stays_held(self):
        self.orca.run(self.RUN, None)

        def lost(words):
            self.orca.use(self.RUN, self.HANDLE)
            raise subprocess.TimeoutExpired('orca', 5)

        self.orca.before[('orchestration', 'run-use')] = lost
        self.assertEqual(self.recover()['status'], 'back')
        self.setUp()
        self.orca.run(self.RUN, self.HANDLE, pane_key='tab1:leaf1')
        self.orca.before[('orchestration', 'run-use')] = lambda _: self.orca.reply(run=dict(self.orca.runs[self.RUN]))
        item = self.recover()
        self.assertEqual((item['status'], item['code'], item['bind_unproved']), ('held', 'run_handle_unregistered', True))

    def test_without_an_effect_check_recovery_only_reads(self):
        self.orca.run(self.RUN, None)
        self.untouched(self.recover(effect_check=None), 'run_holder_missing')

    def test_the_reconcile_command_gives_the_run_back_and_a_plain_reconcile_only_reports(self):
        self.orca.run(self.RUN, self.FORMER)
        result = rt.lifecycle('reconcile', 'director', store=self.store, native=self.orca, rebind=True)
        self.assertEqual((result['unproved']['code'], self.orca.uses()), ('run_holder_mismatch', []))
        with patch('builtins.print') as out, patch.object(rt.st, 'Store', return_value=self.store), \
                patch.object(rt, 'Native', return_value=self.orca):
            self.assertEqual(rt.main(['director', 'reconcile', '--json', 'apply']), 0)
        result = json.loads(out.call_args.args[0])
        self.assertEqual((result['ok'], result['fenced'], result['associated'], result['warnings']), (True, True, True, []))
        self.assertNotIn('unproved', result)
        self.assertEqual(result['record'], self.records.get('director'))
        self.bound()

    def test_bring_back_never_takes_a_pane_that_joined_another_run_while_the_source_was_read(self):
        """#1165 a4.1 and a11.10, on the launcher's own bind."""
        existing = dict(self.record, terminal=self.FORMER, incarnation='inc-0')
        draft = dict(self.record)
        self.orca.run(self.RUN, self.FORMER)
        self.orca.before[('terminal', 'list')] = lambda _words: self.orca.run('run_other', self.HANDLE) and None
        with self.assertRaises(rt.RoleProblem) as held:
            rt._bind_run(self.orca, existing, draft, (self.RUNTIME, (self.FORMER, 4)), Mock())
        self.assertEqual((held.exception.outcome, held.exception.code), ('held', 'run_conflict'))
        self.assertEqual(self.orca.uses(), [])

    def test_a_recovery_pass_writes_the_name_of_a_lead_only_when_it_differs(self):
        row = {'role': 'lead', 'project': 'pod', 'state': 'running', 'worktree': '/w/pod/lead', 'terminal': None,
               'effective_route': rt.ROUTES['lead']}
        for shown, writes in (('◆ Lead · pod', 0), ('lead', 1), (None, 1)):
            with self.subTest(shown=shown):
                calls = []

                def orca(*words, write=False, timeout=30):
                    calls.append((words[:2], write))
                    return {'ok': write or shown is not None, 'result': {'worktree': {'displayName': shown}}}
                rt.Native('pod', orca_fn=orca).apply_sidebar_name(row, name_only=True)
                self.assertEqual([words for words, write in calls if write], [('worktree', 'set')] * writes)

    def test_every_sidebar_write_asks_for_its_authority_again(self):
        """#1165 a4.7: a stop between the parent and the name leaves the name alone and keeps the adoption."""
        from om_admin import Refusal

        writes, allowed = [], [None]

        class Sidebar(rt.Native):
            def apply_lead_parent(self, row, **_kw):
                self.orca('worktree', 'set', '--parent-worktree', 'id:director', write=True)
                return 'set'

            def apply_sidebar_name(self, row, **_names):
                self.orca('worktree', 'set', '--display-name', 'Lead', write=True)

        native = Sidebar('pod', orca_fn=lambda *words, write=False, timeout=30: writes.append(words) or {'ok': True})

        def effect_check():
            if not allowed:
                raise Refusal('administration_stopped', 'Stopped.')
            allowed.pop()

        result = {'ok': True, 'native_state': 'live', 'record': {'role': 'lead', 'project': 'pod', 'terminal': None}}
        with patch('sys.stderr', new_callable=io.StringIO):
            out = rt._refresh_lead_sidebar(native, result, effect_check=effect_check)
        self.assertEqual([words[2] for words in writes], ['--parent-worktree'])
        self.assertEqual((out['ok'], out['sidebar_parent']), (True, 'set to ★ Director'))

    def test_director_starts_on_os_director_branch_and_no_other_role_uses_it(self):
        self.assertEqual(rt.DIRECTOR_BRANCH, 'os/director')
        dir_place = rt.placement('director')
        lead_place = rt.placement('lead', 'os')
        self.assertEqual(dir_place['branch'], 'os/director')
        self.assertNotEqual(lead_place['branch'], 'os/director')

        def make_adapter(pane, branch):
            class Adapter:
                def orca(self, *words, timeout=30):
                    if words[:2] == ('worktree', 'show'):
                        return {
                            'ok': True, '_meta': {'runtimeId': 'rt-1'},
                            'result': {'worktree': {
                                'id': pane['worktreeId'], 'path': pane['worktreePath'], 'hostId': 'local',
                                'isMainWorktree': False, 'branch': branch, 'instanceId': 'inst-1',
                            }},
                        }
                    if words[:2] == ('terminal', 'show'):
                        return {
                            'ok': True, '_meta': {'runtimeId': 'rt-1'},
                            'result': {'terminal': dict(pane, connected=True, orphaned=False)},
                        }
                    raise AssertionError(f'unexpected call: {words}')
            return Adapter()

        dir_pane = {'handle': 'term_dir_os', 'incarnationId': 'inc-dir', 'worktreeId': 'wid-dir',
                    'worktreePath': dir_place['worktree'], 'tabId': 'tab-d', 'leafId': 'leaf-d'}
        lead_pane = {'handle': 'term_lead_os', 'incarnationId': 'inc-lead', 'worktreeId': 'wid-lead',
                     'worktreePath': lead_place['worktree'], 'tabId': 'tab-l', 'leafId': 'leaf-l'}

        self.assertEqual(rt._rebind_endpoint(make_adapter(dir_pane, 'os/director'), 'rt-1', dir_pane, dir_place['branch']), 'inst-1')
        with self.assertRaises(rt.RoleProblem) as old_dir:
            rt._rebind_endpoint(make_adapter(dir_pane, 'orca/ce-director'), 'rt-1', dir_pane, dir_place['branch'])
        self.assertEqual(old_dir.exception.code, 'rebind_worktree_unverified')
        with self.assertRaises(rt.RoleProblem) as lead_held:
            rt._rebind_endpoint(make_adapter(lead_pane, 'os/director'), 'rt-1', lead_pane, lead_place['branch'])
        self.assertEqual(lead_held.exception.code, 'rebind_worktree_unverified')

    def test_director_auto_recovery_holds_on_wrong_branch_or_pre_switch_record_without_creating_terminal(self):
        with patch.object(rt.c, 'HOME', self.root):
            dir_wt = self.root / 'worktrees/os/director'
            subprocess.run(['git', 'init', '-q', '-b', 'orca/ce-director', str(dir_wt)], check=True)
            self.records.change('director', None, lambda row: row.update(worktree=str(dir_wt), branch='os/director'))
            self.orca.panes.clear()
            self.observed = None
            self.orca.calls.clear()

            out = rt.recover_standing_roles(self.store, self.orca, effect_check=lambda: None, fence_in_place=True)
            item = out['items'][0]
            self.assertEqual((item['status'], item['code']), ('held', 'worktree_unverified'), item)
            self.assertEqual(self.orca.calls, [])

            with self.assertRaises(rt.RoleProblem) as direct:
                rt.fence_in_place_standing_role(self.records, self.orca, self.records.get('director'),
                                                effect_check=lambda: None)
            self.assertEqual((direct.exception.outcome, direct.exception.code), ('held', 'worktree_unverified'))
            self.assertEqual(self.orca.calls, [])

            subprocess.run(['git', '-C', str(dir_wt), 'symbolic-ref', 'HEAD', 'refs/heads/os/director'], check=True)
            self.records.change('director', None, lambda row: row.update(branch='orca/ce-director'))
            out = rt.recover_standing_roles(self.store, self.orca, effect_check=lambda: None, fence_in_place=True)
            item = out['items'][0]
            self.assertEqual((item['status'], item['code']), ('held', 'role_binding_unverified'), item)
            self.assertEqual(self.orca.calls, [])
            self.assertEqual(self.records.get('director')['branch'], 'orca/ce-director')

            # Leads keep main's recovery behaviour even when their local checkout stands on another branch.
            lead_wt = self.root / 'worktrees/pod/lead'
            subprocess.run(['git', 'init', '-q', '-b', 'om/lead-work', str(lead_wt)], check=True)
            lead_handle, lead_run = 'term_lead-new', 'run_lead1165'
            lead_route = rt.default_route('lead', 'pod')
            lead_session = '22222222-3333-4444-8555-666666666666'
            lead_rec = self.records.change('lead', 'pod', lambda _row: None, create=dict(
                rt.placement('lead', 'pod'), schema=rt.SCHEMA, state='running', host='local', boot_id=self.BOOT,
                requested_route=lead_route, effective_route=lead_route, terminal=lead_handle, incarnation='inc-2',
                pane_key='tab2:leaf2', run=lead_run, run_generation=4, orca_runtime=self.RUNTIME,
                provider_session=lead_session, requested_provider_session=lead_session, status_nonce='c' * 32,
                pending=None, runtime_history=[]))
            self.orca.pane(lead_handle, str(lead_wt), incarnationId='inc-2', ptyId='pty-2',
                           tabId='tab2', leafId='leaf2', worktreeId='wt-2')
            self.orca.run(lead_run, lead_handle, generation=4, pane_key='tab2:leaf2')
            self.registry.register(lead_run, lead_handle)
            self.observed = {'process': {'pid': 913, 'start_ticks': '13'}, 'handle': lead_handle,
                             'pane_key': 'tab2:leaf2', 'argv': rt.provider_argv(lead_rec), 'scope': ['none']}
            with (patch.object(rt, '_reconcile_process_observation',
                               side_effect=lambda *_a, **_kw: copy.deepcopy(self.observed)),
                  patch.object(rt, 'process_stat',
                               return_value={'uid': os.geteuid(), 'start_ticks': '13'}),
                  patch.object(rt, '_refresh_lead_sidebar', side_effect=lambda _a, res, **_kw: res)):
                lead_out = rt.recover_standing_roles(self.store, self.orca, effect_check=lambda: None,
                                                     fence_in_place=True, only=('lead', 'pod'))
            self.assertEqual(lead_out['items'][0]['status'], 'back', lead_out['items'][0])

    def test_director_manual_relaunch_and_adopt_hold_on_wrong_branch(self):
        with patch.object(rt.c, 'HOME', self.root):
            dir_wt = self.root / 'worktrees/os/director'
            subprocess.run(['git', 'init', '-q', '-b', 'orca/ce-director', str(dir_wt)], check=True)
            self.records.change('director', None, lambda row: row.update(worktree=str(dir_wt), branch='os/director'))
            before = copy.deepcopy(self.records.get('director'))
            self.orca.calls.clear()

            with patch.object(rt, '_relaunch_caller', return_value=({'pid': 100, 'tty': 42}, 101)):
                with self.assertRaises(rt.RoleProblem) as relaunch_held:
                    rt._director_relaunch_command(self.records, self.orca)
            self.assertEqual((relaunch_held.exception.outcome, relaunch_held.exception.code),
                             ('held', 'worktree_unverified'))
            self.assertEqual(self.orca.calls, [])
            self.assertEqual(self.records.get('director'), before)

            with (patch.object(rt, '_adoption_caller',
                               return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_owner-tab'})),
                  patch.object(rt.os, 'getcwd', return_value=str(dir_wt)),
                  patch.object(rt, '_exec_adopted_role') as exec_mock):
                with self.assertRaises(rt.RoleProblem) as adopt_held:
                    rt._adopt_this_tab(self.records, self.orca, 'director', 'os')
            self.assertEqual((adopt_held.exception.outcome, adopt_held.exception.code),
                             ('held', 'worktree_unverified'))
            exec_mock.assert_not_called()
            self.assertEqual(self.orca.calls, [])
            self.assertEqual(self.records.get('director'), before)


class ProjectDirectorSidebarParentTests(unittest.TestCase):
    """#329: a project with its own registered, protected director worktree holds its lead in the sidebar."""

    OS_REPO = '11111111-1111-4111-8111-111111111111'
    ACME_REPO = '22222222-2222-4222-8222-222222222222'
    BETA_REPO = '33333333-3333-4333-8333-333333333333'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        admin_dir = self.home / 'admin'
        admin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.store = st.Store(admin_dir)
        self.repos = {'os': {}, 'acme': {}, 'beta': {}, 'pod': {}}
        self.global_dir = self.home / 'worktrees/os/director'
        self.acme_dir = self.home / 'worktrees/acme/director'
        self.acme_lead = self.home / 'worktrees/acme/lead'
        self.beta_lead = self.home / 'worktrees/beta/lead'
        self.global_dir_row = {
            'id': self.OS_REPO + '::' + str(self.global_dir),
            'worktreeId': self.OS_REPO + '::' + str(self.global_dir),
            'instanceId': 'inst-os-dir', 'worktreeInstanceId': 'inst-os-dir',
            'path': str(self.global_dir), 'hostId': 'local', 'isMainWorktree': False,
            'isArchived': False, 'displayName': '★ Director', 'parentWorktreeId': None,
        }
        self.acme_dir_row = {
            'id': self.ACME_REPO + '::' + str(self.acme_dir),
            'worktreeId': self.ACME_REPO + '::' + str(self.acme_dir),
            'instanceId': 'inst-acme-dir', 'worktreeInstanceId': 'inst-acme-dir',
            'path': str(self.acme_dir), 'hostId': 'local', 'isMainWorktree': False,
            'isArchived': False, 'displayName': 'Custom Project Boss', 'parentWorktreeId': None,
        }
        self.acme_lead_row = {
            'id': self.ACME_REPO + '::' + str(self.acme_lead),
            'worktreeId': self.ACME_REPO + '::' + str(self.acme_lead),
            'instanceId': 'inst-acme-lead', 'worktreeInstanceId': 'inst-acme-lead',
            'path': str(self.acme_lead), 'hostId': 'local', 'isMainWorktree': False,
            'isArchived': False, 'displayName': '◆ Lead · acme', 'parentWorktreeId': None,
            'address': {'worktree': 'identity:acme-lead'},
        }
        self.beta_lead_row = {
            'id': self.BETA_REPO + '::' + str(self.beta_lead),
            'worktreeId': self.BETA_REPO + '::' + str(self.beta_lead),
            'instanceId': 'inst-beta-lead', 'worktreeInstanceId': 'inst-beta-lead',
            'path': str(self.beta_lead), 'hostId': 'local', 'isMainWorktree': False,
            'isArchived': False, 'displayName': '◆ Lead · beta', 'parentWorktreeId': None,
            'address': {'worktree': 'identity:beta-lead'},
        }

    def _init_repo(self, repo: str) -> pathlib.Path:
        repo_dir = self.home / 'dev' / repo
        if not (repo_dir / '.git').exists():
            repo_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo_dir)], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'config', 'user.email', 'test@example.com'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'config', 'user.name', 'Test'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        return repo_dir

    def _make_linked_worktree(self, wt_path: pathlib.Path, branch: str, *, owner_repo: str | None = None):
        repo = owner_repo or wt_path.parent.name
        repo_dir = self._init_repo(repo)
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', '-C', str(repo_dir), 'worktree', 'prune'], check=True)
        cmd = ['git', '-C', str(repo_dir), 'worktree', 'add', '-q']
        if branch == 'main':
            cmd += ['--detach', str(wt_path), 'HEAD']
            subprocess.run(cmd, check=True)
            subprocess.run(['git', '-C', str(wt_path), 'checkout', '-q', '-B', 'tmp-non-director'], check=True)
        else:
            cmd += ['-B', branch, str(wt_path), 'HEAD']
            subprocess.run(cmd, check=True)

    def _set_parent(self, child_row, parent_row):
        child_row.update(
            parentWorktreeId=parent_row['id'],
            parentWorktreeInstanceId=parent_row['instanceId'],
            lineage={
                'worktreeId': child_row['id'], 'worktreeInstanceId': child_row['instanceId'],
                'parentWorktreeId': parent_row['id'], 'parentWorktreeInstanceId': parent_row['instanceId'],
            },
            workspaceLineage={
                'childWorkspaceKey': 'worktree:' + child_row['id'], 'childInstanceId': child_row['instanceId'],
                'parentWorkspaceKey': 'worktree:' + parent_row['id'], 'parentInstanceId': parent_row['instanceId'],
            },
        )

    def _native(self, project, rows_by_path, *, absent_error='selector_not_found', runtime_id=None):
        test = self

        class Parenting(FakeNative):
            apply_sidebar_name = rt.Native.apply_sidebar_name

            def orca(self, *words, write=False, timeout=30):
                if words[:2] == ('worktree', 'show'):
                    self.calls.append((words, write))
                    sel = words[-1]
                    row = None
                    for item in rows_by_path.values():
                        if item is not None and sel in ('path:' + item['path'], 'id:' + item['id']):
                            row = item
                            break
                    meta = {'_meta': {'runtimeId': runtime_id}} if runtime_id else {}
                    if row is not None:
                        return {'ok': True, 'result': {'worktree': dict(row)}, **meta}
                    err = {'code': absent_error}
                    if absent_error == 'selector_not_found' and runtime_id:
                        err['data'] = {'selector': sel}
                    return {'ok': False, 'error': err, 'result': {}, **meta}
                if words[:2] == ('worktree', 'set') and '--parent-worktree' in words:
                    self.calls.append((words, write))
                    child_sel = words[words.index('--worktree') + 1]
                    parent_sel = words[words.index('--parent-worktree') + 1]
                    child = next((r for r in rows_by_path.values() if r and child_sel == 'id:' + r['id']), None)
                    parent = next((r for r in rows_by_path.values() if r and parent_sel == 'id:' + r['id']), None)
                    if child and parent:
                        test._set_parent(child, parent)
                    return {'ok': True, 'result': {}}
                return FakeNative.orca(self, *words, write=write, timeout=timeout)

        return Parenting(project=project, live=False)

    def _cfg_patch(self):
        return (
            patch.object(rt.c, 'HOME', self.home),
            patch.object(rt.c, 'config', return_value={'repos': self.repos}),
        )

    def test_every_project_without_own_director_matches_global_director_exactly(self):
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            expected = 'path:' + str(self.global_dir)
            self.assertEqual(rt.lead_parent(), expected)
            for project in ('os', 'beta', 'pod'):
                self.assertEqual(rt.lead_parent(project), expected)
                self.assertEqual(rt.placement('lead', project)['parent'], expected)

    def test_lead_start_reconcile_sweep_presentation_worktree_and_projects_check_use_project_director(self):
        import om_cleanup_state as cs
        import om_project_contract as contract
        import om_worktree as wt

        self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_dir): self.acme_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            expected_sel = 'path:' + str(self.acme_dir)
            self.assertEqual(rt.lead_parent('acme'), expected_sel)
            self.assertEqual(rt.placement('lead', 'acme')['parent'], expected_sel)

            # Lead start parents under acme's own Director (not os/director)
            native = self._native('acme', rows)
            res = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res['code'], 'started')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])

            # om_cleanup_state.presentation_records uses the same answer
            with patch.object(cs.c, 'config', return_value={'repos': self.repos}):
                pres = cs.presentation_records('acme', store=self.store)['records']
            lead_rec = next(r for r in pres if r.get('role') == 'lead')
            self.assertEqual(lead_rec['parent'], expected_sel)

            # omctl tasks add (standing_lead=True) uses lead_parent('acme')
            with (patch.object(wt, 'caller_context', return_value='owner shell'),
                  patch('om_orca_names.validate_parent',
                        side_effect=lambda proj, sel, expected_path=None: 'id:' + expected_path) as vp):
                parent_sel, _ = wt.default_parent('acme', standing_lead=True)
            self.assertEqual(parent_sel, 'id:' + str(self.acme_dir))
            vp.assert_called_once_with('acme', expected_sel, expected_path=str(self.acme_dir))

            # New tasks of acme still sit under acme/lead
            with (patch.object(wt, 'caller_context', return_value='owner shell'),
                  patch.object(wt, 'project_lead', return_value=str(self.acme_lead)),
                  patch('om_orca_names.validate_parent',
                        side_effect=lambda proj, sel, expected_path=None: 'id:' + expected_path)):
                task_parent, _ = wt.default_parent('acme', standing_lead=False)
            self.assertEqual(task_parent, 'id:' + str(self.acme_lead))

            # Monitoring sweep repairs a missing lead parent to acme/director
            self.acme_lead_row.update(parentWorktreeId=None, parentWorktreeInstanceId=None, lineage={}, workspaceLineage={})
            inv = [
                {'path': str(self.acme_dir), 'host_id': 'local', 'is_main': False,
                 'is_archived': False, 'parent_worktree_id': None},
                {'path': str(self.acme_lead), 'host_id': 'local', 'is_main': False,
                 'is_archived': False, 'parent_worktree_id': None},
            ]
            with patch('om_admin_fam_pod.worktree_inventory_snapshot', return_value=(inv, 'runtime', None)):
                repaired = rt.repair_missing_sidebar_parents(self.store, native=native)
            self.assertEqual(repaired, ['acme lead parent set to acme Director.'])
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])

            # omctl projects check (sidebar_placement): accepts alternate Director title, clean for acme + beta + task
            self._set_parent(self.beta_lead_row, self.global_dir_row)
            acme_task = {
                'id': self.ACME_REPO + '::' + str(self.home / 'worktrees/acme/issue-1'),
                'worktreeId': self.ACME_REPO + '::' + str(self.home / 'worktrees/acme/issue-1'),
                'instanceId': 'inst-acme-task', 'worktreeInstanceId': 'inst-acme-task',
                'path': str(self.home / 'worktrees/acme/issue-1'), 'hostId': 'local',
                'isMainWorktree': False, 'isArchived': False, 'displayName': 'Short job #1',
                'parentWorktreeId': self.acme_lead_row['id'], 'parentWorktreeInstanceId': 'inst-acme-lead',
            }
            trees = [self.global_dir_row, self.acme_dir_row, self.acme_lead_row, acme_task, self.beta_lead_row]
            self.assertEqual(list(contract.sidebar_placement(trees, self.repos, home=self.home)), [])

    def test_start_refuses_to_parent_lead_when_stale_project_director_row_remains(self):
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_dir): self.acme_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            native = self._native('acme', rows)
            with patch('sys.stderr', new_callable=io.StringIO) as err1:
                res1 = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                                    agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res1['code'], 'started')
            self.assertIn('missing or not a plain directory', err1.getvalue())
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertEqual([w for w, _ in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w], [])

            # Already-running start recheck also warns and makes zero parent writes
            native.calls.clear()
            with patch('sys.stderr', new_callable=io.StringIO) as err2:
                res2 = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                                    agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res2['code'], 'already_running')
            self.assertIn('missing or not a plain directory', err2.getvalue())
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertEqual([w for w, _ in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w], [])

    def test_reconcile_moves_lead_both_ways_between_directors_only_and_keeps_other_parents(self):
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            # Start acme lead while project Director is truly absent (selector_not_found) -> parented under os/director
            native = self._native('acme', rows, runtime_id='rt-1')
            res = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res['code'], 'started')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            # Now create acme's protected Director -> reconcile moves lead from os/director to acme/director
            self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
            rows[str(self.acme_dir)] = self.acme_dir_row
            rec1 = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(rec1['sidebar_parent'], 'set to acme Director')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])

            # Cleanly remove acme's Director (disk + Orca): outage/ambiguous lookup refuses reverse move (a2.1/a2.3)
            shutil.rmtree(self.acme_dir)
            rows[str(self.acme_dir)] = None
            outage_native = self._native('acme', rows, absent_error='unavailable', runtime_id='rt-1')
            outage_native.live = True
            outage_native.pane = native.pane
            outage_native.runs = native.runs
            with patch('sys.stderr', new_callable=io.StringIO) as err_outage:
                rec_outage = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=outage_native)
            self.assertNotIn('sidebar_parent', rec_outage)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])
            self.assertIn('did not prove whether acme Director exists', err_outage.getvalue())
            # Also verify apply_missing_parent refuses reverse move on outage when probe is bypassed via trees=[]
            with self.assertRaises(ValueError):
                outage_native.apply_lead_parent(
                    {'role': 'lead', 'project': 'acme', 'worktree': str(self.acme_lead)},
                    allow_director_move=True, trees=[])
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])

            # Incomplete successful worktree show reply (e.g. worktree={}) also fails closed (a3.2)
            orig_orca = native.orca

            def partial_orca(*words, write=False, timeout=30):
                if words[:2] == ('worktree', 'show') and words[-1] == 'path:' + str(self.acme_dir):
                    return {'ok': True, 'result': {'worktree': {}}}
                return orig_orca(*words, write=write, timeout=timeout)

            with patch.object(native, 'orca', side_effect=partial_orca), \
                 patch('sys.stderr', new_callable=io.StringIO) as err_partial:
                rec_partial = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_partial)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])
            self.assertIn('did not prove whether acme Director exists', err_partial.getvalue())

            # Typed selector_not_found proves clean removal -> reconcile moves lead back to os/director
            rec2 = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(rec2['sidebar_parent'], 'set to ★ Director')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            # Replaced Director instance (lineage parentWorktreeInstanceId mismatch) is NOT overwritten
            self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
            rows[str(self.acme_dir)] = self.acme_dir_row
            self.global_dir_row['instanceId'] = 'inst-os-dir-replaced'
            with patch('sys.stderr', new_callable=io.StringIO) as err_inst:
                rec_inst = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_inst)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])
            self.assertIn('The worktree has another Orca parent', err_inst.getvalue())
            self.global_dir_row['instanceId'] = 'inst-os-dir'

            # Arbitrary other parent is reported and NOT replaced by reconcile
            other_row = {'id': self.ACME_REPO + '::' + str(self.home / 'worktrees/acme/other'),
                         'instanceId': 'inst-other', 'path': str(self.home / 'worktrees/acme/other')}
            rows[other_row['path']] = other_row
            self._set_parent(self.acme_lead_row, other_row)
            with patch('sys.stderr', new_callable=io.StringIO) as err:
                rec3 = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec3)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], other_row['id'])
            self.assertIn('The worktree has another Orca parent', err.getvalue())

    def test_reconcile_preview_names_lead_and_proposed_sidebar_parent_without_moving(self):
        """#405 c1: reconcile preview names the lead row and its proposed sidebar parent without moving it."""
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        boot = '12345678-1234-4234-8234-123456789abc'
        process = {'pid': 301, 'start_ticks': '700'}
        with self._cfg_patch()[0], self._cfg_patch()[1], patch.object(rt.st, 'boot_id', return_value=boot):
            native = self._native('acme', rows, runtime_id='rt-1')
            res = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res['code'], 'started')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            rec = rt.RoleRecords(self.store).change('lead', 'acme', lambda row: row.update(
                state='running', pending=None, boot_id=boot, orca_runtime='rt-1',
                pane_key='tab-1:leaf-1', incarnation='inc-1', provider_process=process, run_generation=1))
            native.pane.update(handle=rec['terminal'], incarnationId='inc-1', tabId='tab-1', leafId='leaf-1',
                               connected=True, orphaned=False, executionHostId='local',
                               worktreePath=rec['worktree'])
            native.runs[rec['run']] = {
                'id': rec['run'], 'legacy': 0, 'coordinator_handle': rec['terminal'],
                'consumer_generation': 1, 'coordinator_pane_key': 'tab-1:leaf-1',
            }

            # Create acme's protected Director so reconcile apply will move acme lead under acme Director.
            self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
            rows[str(self.acme_dir)] = self.acme_dir_row
            seen = {'process': process, 'handle': rec['terminal'], 'pane_key': 'tab-1:leaf-1'}
            orig_orca = native.orca

            def with_terminal_and_run(*words, write=False, timeout=30):
                if words[:2] == ('terminal', 'show'):
                    native.calls.append((words, write))
                    return {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {'terminal': dict(native.pane)}}
                if words[:2] in (('orchestration', 'run-show'), ('orchestration', 'run-current')):
                    native.calls.append((words, write))
                    return {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {'run': dict(native.runs[rec['run']])}}
                return orig_orca(*words, write=write, timeout=timeout)

            def run_reconcile(*words):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(rt.main(['lead', 'acme', 'reconcile', *words]), 0)
                return out.getvalue()

            with (patch.object(native, 'orca', side_effect=with_terminal_and_run),
                  patch.object(rt.st, 'Store', return_value=self.store),
                  patch.object(rt, 'Native', return_value=native),
                  patch.object(rt, '_reconcile_process_observation', return_value=seen),
                  patch.object(rt, '_check_role_process'),
                  patch.object(rt, 'run_coordinator_handles', return_value=frozenset({rec['terminal']}))):
                native.calls.clear()
                plan = json.loads(run_reconcile('--json'))
                text = run_reconcile()
                self.assertEqual(plan['changes'], [])
                self.assertEqual(plan['sidebar_parent'], {
                    'lead': 'acme lead',
                    'worktree': str(self.acme_lead),
                    'parent': 'acme Director',
                    'parent_worktree': str(self.acme_dir),
                })
                self.assertIn('acme lead', text)
                self.assertIn('acme Director', text)
                # Preview did not move the lead row or issue any write.
                self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])
                self.assertEqual([w for w, is_write in native.calls if is_write], [])

                # Running CLI reconcile apply (rebind=True, reassociate=True) moves acme lead under acme Director.
                applied = json.loads(run_reconcile('--json', 'apply'))
                self.assertEqual(applied['sidebar_parent'], 'set to acme Director')
                self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])

                # Follow-up preview reports no sidebar parent move.
                after = json.loads(run_reconcile('--json'))
                self.assertNotIn('sidebar_parent', after)
                self.assertNotIn('sidebar_parent_unread', after)

                # Unreadable sidebar parent is reported explicitly, never as "No field would change."
                with patch.object(native, 'preview_lead_parent',
                                  side_effect=ValueError('Orca did not prove whether acme Director exists.')):
                    unread_plan = json.loads(run_reconcile('--json'))
                    unread_text = run_reconcile()
                self.assertNotIn('sidebar_parent', unread_plan)
                self.assertEqual(unread_plan['sidebar_parent_unread'],
                                 'Orca did not prove whether acme Director exists.')
                self.assertIn('Sidebar parent: could not be read: Orca did not prove whether acme Director exists.',
                              unread_text)
                self.assertNotIn('No field would change.', unread_text)

                # Empty or whitespace-only exception text still yields a non-empty sidebar_parent_unread (#405/#439),
                # and retired FOOTER_CONTRACT_VERSIONS is absent from om_roles_thin (#439).
                self.assertFalse(hasattr(rt, 'FOOTER_CONTRACT_VERSIONS'))
                for exc, expected in ((RuntimeError(), 'RuntimeError'), (ValueError('   '), 'ValueError')):
                    with self.subTest(exc=expected), patch.object(native, 'preview_lead_parent', side_effect=exc):
                        empty_plan = json.loads(run_reconcile('--json'))
                        empty_text = run_reconcile()
                    self.assertEqual(empty_plan['sidebar_parent_unread'], expected)
                    self.assertIn(f'Sidebar parent: could not be read: {expected}', empty_text)
                    self.assertNotIn('No field would change.', empty_text)

    def test_dead_parent_counts_as_missing_and_unapplied_placement_warns_in_reconcile(self):
        import om_admin_fam_pod as fam

        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        dead_dir = self.home / 'worktrees/old-dir/director'
        dead_row = {'id': self.OS_REPO + '::' + str(dead_dir), 'instanceId': 'inst-dead-dir', 'path': str(dead_dir)}

        # Real Orca selector_not_found envelope preserves _meta.runtimeId and error.data.selector
        raw_envelope = json.dumps({
            'id': '8370495c-17c6-4639-866b-77ac886e1b25',
            'ok': False,
            'error': {'code': 'selector_not_found', 'message': 'selector_not_found',
                      'data': {'selector': 'id:' + dead_row['id']}},
            '_meta': {'runtimeId': 'rt-live-1'},
        }).encode()
        parsed = fam.parse_orca(1, raw_envelope, b'')
        self.assertEqual(parsed.get('_meta'), {'runtimeId': 'rt-live-1'})
        self.assertEqual(parsed.get('selector'), 'id:' + dead_row['id'])

        with self._cfg_patch()[0], self._cfg_patch()[1]:
            # Start lead with no parent -> parented under ★ Director
            native = self._native('acme', rows, runtime_id='rt-live-1')
            res = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res['code'], 'started')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            # No parent on reconcile -> set to ★ Director with no warnings
            self.acme_lead_row.update(parentWorktreeId=None, parentWorktreeInstanceId=None, lineage={}, workspaceLineage={})
            rec_none = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(rec_none.get('sidebar_parent'), 'set to ★ Director')
            self.assertEqual(rec_none.get('warnings') or [], [])
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            # Dead parent (Dec 28 shape: parentWorktreeId empty, stale lineage/workspaceLineage, absent in Orca & on disk)
            self._set_parent(self.acme_lead_row, dead_row)
            self.acme_lead_row['parentWorktreeId'] = None
            self.acme_lead_row['parentWorktreeInstanceId'] = None
            rec_dead_empty = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(rec_dead_empty.get('sidebar_parent'), 'set to ★ Director')
            self.assertEqual(rec_dead_empty.get('warnings') or [], [])
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            # Dead parent (non-empty parentWorktreeId pointing at deleted worktree)
            self._set_parent(self.acme_lead_row, dead_row)
            rec_dead_id = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(rec_dead_id.get('sidebar_parent'), 'set to ★ Director')
            self.assertEqual(rec_dead_id.get('warnings') or [], [])
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])

            # Living other parent -> never replaced, and warning with seat + reason in reconcile warnings
            other_row = {'id': self.ACME_REPO + '::' + str(self.home / 'worktrees/acme/other'),
                         'instanceId': 'inst-other', 'path': str(self.home / 'worktrees/acme/other'),
                         'hostId': 'local', 'isMainWorktree': False, 'isArchived': False}
            rows[other_row['path']] = other_row
            self._set_parent(self.acme_lead_row, other_row)
            with patch('sys.stderr', new_callable=io.StringIO):
                rec_living = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_living)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], other_row['id'])
            self.assertTrue(any('lead acme' in w and 'another Orca parent' in w for w in rec_living.get('warnings') or []),
                            rec_living.get('warnings'))

            # Orca not readable during saved-ID dead-parent probe -> untouched, truthful warning (not "another Orca parent")
            self._set_parent(self.acme_lead_row, dead_row)
            self.acme_lead_row['parentWorktreeId'] = None
            native.calls.clear()
            orig_orca = native.orca

            def dead_id_outage(*words, write=False, timeout=30):
                if words[:2] == ('worktree', 'show') and words[-1] == 'id:' + dead_row['id']:
                    native.calls.append((words, write))
                    return {'ok': False, 'error': {'code': 'runtime_unavailable'}, 'result': {}}
                return orig_orca(*words, write=write, timeout=timeout)

            with patch.object(native, 'orca', side_effect=dead_id_outage), \
                 patch('sys.stderr', new_callable=io.StringIO):
                rec_outage = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_outage)
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertIn(('worktree', 'show', '--worktree', 'id:' + dead_row['id']), [w for w, _ in native.calls])
            self.assertEqual([w for w, _ in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w], [])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w for w in rec_outage.get('warnings') or []),
                            rec_outage.get('warnings'))
            self.assertFalse(any('another Orca parent' in w for w in rec_outage.get('warnings') or []),
                             rec_outage.get('warnings'))

    def test_dead_parent_refuses_different_runtime_other_host_or_unreadable_path_with_warning(self):
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        dead_dir = self.home / 'worktrees/old-dir/director'
        dead_row = {'id': self.OS_REPO + '::' + str(dead_dir), 'instanceId': 'inst-dead-dir', 'path': str(dead_dir)}

        with self._cfg_patch()[0], self._cfg_patch()[1]:
            native = self._native('acme', rows, runtime_id='rt-live-1')
            res = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res['code'], 'started')

            # Different runtimeId on selector_not_found probe -> unknown, untouched, truthful warning
            self._set_parent(self.acme_lead_row, dead_row)
            self.acme_lead_row['parentWorktreeId'] = None
            orig_orca = native.orca

            def other_runtime_orca(*words, write=False, timeout=30):
                reply = orig_orca(*words, write=write, timeout=timeout)
                if words[:2] == ('worktree', 'show') and words[-1] == 'id:' + dead_row['id']:
                    reply = dict(reply, _meta={'runtimeId': 'rt-other-2'})
                return reply

            with patch.object(native, 'orca', side_effect=other_runtime_orca), \
                 patch('sys.stderr', new_callable=io.StringIO):
                rec_rt = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_rt)
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w for w in rec_rt.get('warnings') or []),
                            rec_rt.get('warnings'))

            # Mismatched selector in selector_not_found reply -> unknown, untouched, truthful warning
            def wrong_selector_orca(*words, write=False, timeout=30):
                reply = orig_orca(*words, write=write, timeout=timeout)
                if words[:2] == ('worktree', 'show') and words[-1] == 'id:' + dead_row['id']:
                    reply = {'ok': False, 'error': {'code': 'selector_not_found', 'data': {'selector': 'id:other'}},
                             'result': {}, '_meta': {'runtimeId': 'rt-live-1'}}
                return reply

            with patch.object(native, 'orca', side_effect=wrong_selector_orca), \
                 patch('sys.stderr', new_callable=io.StringIO):
                rec_sel = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_sel)
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w for w in rec_sel.get('warnings') or []),
                            rec_sel.get('warnings'))

            # Remote parentHostId -> unknown, untouched, truthful warning
            self._set_parent(self.acme_lead_row, dead_row)
            self.acme_lead_row['parentWorktreeId'] = None
            self.acme_lead_row['lineage']['parentHostId'] = 'remote-box'
            with patch('sys.stderr', new_callable=io.StringIO):
                rec_host = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_host)
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w for w in rec_host.get('warnings') or []),
                            rec_host.get('warnings'))

            # Saved id without a readable local path -> unknown, untouched, truthful warning
            opaque_row = {'id': 'opaque-remote-parent-id', 'instanceId': 'inst-opaque', 'path': ''}
            self._set_parent(self.acme_lead_row, opaque_row)
            self.acme_lead_row['parentWorktreeId'] = None
            with patch('sys.stderr', new_callable=io.StringIO):
                rec_opaque = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_opaque)
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w for w in rec_opaque.get('warnings') or []),
                            rec_opaque.get('warnings'))

            # lstat PermissionError and NotADirectoryError on saved parent path -> unknown, untouched, warning (only FileNotFoundError proves absence)
            real_lstat = os.lstat
            for exc_cls in (PermissionError, NotADirectoryError):
                self._set_parent(self.acme_lead_row, dead_row)
                self.acme_lead_row['parentWorktreeId'] = None
                native.calls.clear()

                def failing_lstat(path, _exc=exc_cls, *args, **kwargs):
                    if str(path) == str(dead_dir):
                        raise _exc(f'blocked {path}')
                    return real_lstat(path, *args, **kwargs)

                with patch('os.lstat', side_effect=failing_lstat), \
                     patch('sys.stderr', new_callable=io.StringIO):
                    rec_lstat = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
                self.assertNotIn('sidebar_parent', rec_lstat)
                self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
                self.assertEqual([w for w, _ in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w], [])
                self.assertTrue(any('lead acme' in w and exc_cls.__name__ in w for w in rec_lstat.get('warnings') or []),
                                rec_lstat.get('warnings'))

            # No Orca runtime on child show -> unknown, untouched, truthful warning
            no_rt_native = self._native('acme', rows)
            no_rt_native.live = True
            no_rt_native.pane = native.pane
            no_rt_native.runs = native.runs
            self._set_parent(self.acme_lead_row, dead_row)
            with patch('sys.stderr', new_callable=io.StringIO):
                rec_no_rt = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=no_rt_native)
            self.assertNotIn('sidebar_parent', rec_no_rt)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], dead_row['id'])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w and 'runtime unverified' in w
                                for w in rec_no_rt.get('warnings') or []), rec_no_rt.get('warnings'))

            # Folder still exists on disk even though Orca says selector_not_found -> untouched, truthful warning
            dead_dir.mkdir(parents=True, exist_ok=True)
            self._set_parent(self.acme_lead_row, dead_row)
            self.acme_lead_row['parentWorktreeId'] = None
            with patch('sys.stderr', new_callable=io.StringIO):
                rec_disk = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_disk)
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])
            self.assertTrue(any('lead acme' in w and 'could not be proved absent' in w and 'its folder still exists' in w
                                for w in rec_disk.get('warnings') or []), rec_disk.get('warnings'))

    def test_367_reconcile_preserves_a_parent_assigned_during_live_director_or_empty_link_lookup(self):
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {str(self.global_dir): self.global_dir_row, str(self.acme_lead): self.acme_lead_row,
                str(self.beta_lead): self.beta_lead_row}
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            native = self._native('acme', rows, runtime_id='rt-live-1')
            started = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                                   agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(started['code'], 'started')
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])
            self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
            rows[str(self.acme_dir)] = self.acme_dir_row
            original = native.orca
            for lookup in (self.global_dir, self.acme_lead):
                with self.subTest(lookup=lookup):
                    if lookup == self.acme_lead:
                        self.acme_lead_row.update(parentWorktreeId=None, parentWorktreeInstanceId=None,
                                                  lineage={}, workspaceLineage={})
                    native.calls.clear()

                    def concurrent_parent(*words, write=False, timeout=30):
                        reply = original(*words, write=write, timeout=timeout)
                        if words[:2] == ('worktree', 'show') and words[-1] == 'path:' + str(lookup):
                            self.assertTrue(reply['ok'])
                            self._set_parent(self.acme_lead_row, self.beta_lead_row)
                        return reply

                    with patch.object(native, 'orca', side_effect=concurrent_parent):
                        result = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
                    self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.beta_lead_row['id'])
                    self.assertFalse(any('--parent-worktree' in words for words, _ in native.calls))
                    self.assertNotIn('sidebar_parent', result)
                    self.assertTrue(any('lead acme' in w and 'parent changed' in w
                                        for w in result.get('warnings', [])), result)

    def test_dead_parent_rereads_child_before_set_and_refuses_parent_set_in_meantime(self):
        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        rows = {
            str(self.global_dir): self.global_dir_row,
            str(self.acme_lead): self.acme_lead_row,
        }
        dead_dir = self.home / 'worktrees/old-dir/director'
        dead_row = {'id': self.OS_REPO + '::' + str(dead_dir), 'instanceId': 'inst-dead-dir', 'path': str(dead_dir)}
        raced_row = {'id': self.ACME_REPO + '::' + str(self.home / 'worktrees/acme/raced'),
                     'instanceId': 'inst-raced', 'path': str(self.home / 'worktrees/acme/raced'),
                     'hostId': 'local', 'isMainWorktree': False, 'isArchived': False}

        with self._cfg_patch()[0], self._cfg_patch()[1]:
            native = self._native('acme', rows, runtime_id='rt-live-1')
            res = rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                               agent='claude', model='claude-sonnet-5-6', effort='medium')
            self.assertEqual(res['code'], 'started')

            # Race 1: general dead-parent path
            self._set_parent(self.acme_lead_row, dead_row)
            self.acme_lead_row['parentWorktreeId'] = None
            native.calls.clear()
            orig_orca = native.orca

            def race_orca(*words, write=False, timeout=30):
                reply = orig_orca(*words, write=write, timeout=timeout)
                # Right after the dead-parent probe answers selector_not_found, another caller sets a living parent.
                if words[:2] == ('worktree', 'show') and words[-1] == 'id:' + dead_row['id']:
                    rows[raced_row['path']] = raced_row
                    self._set_parent(self.acme_lead_row, raced_row)
                return reply

            with patch.object(native, 'orca', side_effect=race_orca), \
                 patch('sys.stderr', new_callable=io.StringIO):
                rec_race = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_race)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], raced_row['id'])
            self.assertEqual([w for w, _ in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w], [])
            self.assertTrue(any('lead acme' in w for w in rec_race.get('warnings') or []), rec_race.get('warnings'))

            # Race 2: removed project Director path also goes through dead-parent id/runtime/reread guards (a1.1)
            self._set_parent(self.acme_lead_row, self.acme_dir_row)
            native.calls.clear()

            def race_proj_dir_orca(*words, write=False, timeout=30):
                reply = orig_orca(*words, write=write, timeout=timeout)
                if words[:2] == ('worktree', 'show') and words[-1] == 'id:' + self.acme_dir_row['id']:
                    rows[raced_row['path']] = raced_row
                    self._set_parent(self.acme_lead_row, raced_row)
                return reply

            with patch.object(native, 'orca', side_effect=race_proj_dir_orca), \
                 patch('sys.stderr', new_callable=io.StringIO):
                rec_proj_race = rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertNotIn('sidebar_parent', rec_proj_race)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], raced_row['id'])
            self.assertEqual([w for w, _ in native.calls if w[:2] == ('worktree', 'set') and '--parent-worktree' in w], [])
            self.assertTrue(any('lead acme' in w for w in rec_proj_race.get('warnings') or []), rec_proj_race.get('warnings'))

    def test_doubtful_or_unprotected_project_director_is_reported_and_lead_is_not_moved(self):
        import om_project_contract as contract

        self._make_linked_worktree(self.acme_lead, 'orca/ce-lead')
        self._set_parent(self.acme_lead_row, self.global_dir_row)
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            # Case 1: wrong branch on acme/director -> exactly ONE warning in full sidebar_placement, no repair
            self._make_linked_worktree(self.acme_dir, 'main')
            info = rt.resolve_lead_parent('acme', home=self.home, repos=self.repos)
            self.assertIsNotNone(info['problem'])
            trees = [self.global_dir_row, self.acme_dir_row, self.acme_lead_row]
            findings = list(contract.sidebar_placement(trees, self.repos, home=self.home))
            self.assertEqual(len(findings), 1, findings)
            self.assertEqual(findings[0].repairable_by, '')
            self.assertIn('not moved', findings[0].detail.lower())
            # Also emits one warning when only the doubtful director row exists without a lead row
            dir_only = list(contract.sidebar_placement([self.global_dir_row, self.acme_dir_row], self.repos, home=self.home))
            self.assertEqual(len(dir_only), 1, dir_only)
            self.assertEqual(dir_only[0].repairable_by, '')

            # Reconcile does not move the lead when project Director is doubtful
            rows = {str(self.global_dir): self.global_dir_row, str(self.acme_dir): self.acme_dir_row,
                    str(self.acme_lead): self.acme_lead_row}
            native = self._native('acme', rows)
            rt.lifecycle('start', 'lead', 'acme', store=self.store, native=native,
                         agent='claude', model='claude-sonnet-5-6', effort='medium')
            with patch('sys.stderr', new_callable=io.StringIO) as err:
                rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.global_dir_row['id'])
            self.assertIn('reserved Director branch', err.getvalue())

            # Case 2: foreign-repository worktree (beta worktree on orca/ce-director at acme/director) is refused
            shutil.rmtree(self.acme_dir)
            self._make_linked_worktree(self.acme_dir, 'orca/ce-director', owner_repo='beta')
            foreign_info = rt.resolve_lead_parent('acme', home=self.home, repos=self.repos)
            self.assertIsNotNone(foreign_info['problem'])
            self.assertIn('does not belong to acme', foreign_info['problem'])

            # Case 3: checkout disappeared while stale local Orca row remains -> check, reconcile, and sweep all hold
            shutil.rmtree(self.acme_dir)
            stale_findings = list(contract.sidebar_placement([self.global_dir_row, self.acme_dir_row, self.acme_lead_row],
                                                             self.repos, home=self.home))
            self.assertEqual(len(stale_findings), 1, stale_findings)
            self.assertEqual(stale_findings[0].repairable_by, '')
            self._set_parent(self.acme_lead_row, self.acme_dir_row)
            with patch('sys.stderr', new_callable=io.StringIO) as err_stale:
                rt.lifecycle('reconcile', 'lead', 'acme', store=self.store, native=native)
            self.assertEqual(self.acme_lead_row['parentWorktreeId'], self.acme_dir_row['id'])
            self.assertIn('missing or not a plain directory', err_stale.getvalue())
            # Sweep also withholds repair when stale Orca row exists
            self.acme_lead_row.update(parentWorktreeId=None, parentWorktreeInstanceId=None, lineage={}, workspaceLineage={})
            inv = [
                {'path': str(self.acme_dir), 'host_id': 'local', 'is_main': False, 'is_archived': False, 'parent_worktree_id': None},
                {'path': str(self.acme_lead), 'host_id': 'local', 'is_main': False, 'is_archived': False, 'parent_worktree_id': None},
            ]
            with (patch('om_admin_fam_pod.worktree_inventory_snapshot', return_value=(inv, 'runtime', None)),
                  patch('sys.stderr', new_callable=io.StringIO)):
                self.assertEqual(rt.repair_missing_sidebar_parents(self.store, native=native), [])
            self.assertIsNone(self.acme_lead_row['parentWorktreeId'])

            # Case 4: symlink at acme/director
            target = self.home / 'outside'
            target.mkdir()
            self.acme_dir.symlink_to(target)
            self.assertIsNotNone(rt.resolve_lead_parent('acme', home=self.home, repos=self.repos)['problem'])
            self.acme_dir.unlink()

            # Case 5: missing in Orca inventory while present on disk
            self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
            missing_info = rt.resolve_lead_parent('acme', home=self.home,
                                                  trees=[self.global_dir_row, self.acme_lead_row], repos=self.repos)
            self.assertIsNotNone(missing_info['problem'])

            # Case 6 (a2.4): relative gitdir back-reference (worktree.useRelativePaths=true) is accepted
            shutil.rmtree(self.acme_dir)
            acme_repo = self._init_repo('acme')
            subprocess.run(['git', '-C', str(acme_repo), 'worktree', 'prune'], check=True)
            subprocess.run(['git', '-C', str(acme_repo), 'config', 'worktree.useRelativePaths', 'true'], check=True)
            subprocess.run(['git', '-C', str(acme_repo), 'worktree', 'add', '-q', '-B', 'orca/ce-director',
                            str(self.acme_dir), 'HEAD'], check=True)
            rel_info = rt.resolve_lead_parent('acme', home=self.home,
                                              trees=[self.global_dir_row, self.acme_dir_row, self.acme_lead_row],
                                              repos=self.repos)
            self.assertIsNone(rel_info['problem'])
            self.assertEqual(rel_info['path'], str(self.acme_dir))

            # Case 7 (a2.2): om_worktree.default_parent(..., standing_lead=True) fails closed on outage/stale row
            # and falls back to os/director only on typed selector_not_found
            import om_orca_names as names
            import om_worktree as wt
            shutil.rmtree(self.acme_dir)
            with (patch.object(wt, 'caller_context', return_value='owner shell'),
                  patch('om_orca_names.validate_parent',
                        side_effect=lambda proj, sel, expected_path=None: 'id:' + expected_path)):
                with self.assertRaises(ValueError):
                    wt.default_parent('acme', standing_lead=True,
                                      native=lambda *a, **_k: (_ for _ in ()).throw(names.MetadataError('down', 'unavailable')))
                with self.assertRaises(ValueError):
                    wt.default_parent('acme', standing_lead=True,
                                      native=lambda *a, **_k: {'worktree': dict(self.acme_dir_row)})
                with self.assertRaises(ValueError):
                    wt.default_parent('acme', standing_lead=True,
                                      native=lambda *a, **_k: {'worktree': {}})
                with self.assertRaises(ValueError):
                    wt.default_parent('acme', standing_lead=True,
                                      native=lambda *a, **_k: {'worktree': {**self.acme_dir_row, 'path': '/other'}})
                sel_ok, _ = wt.default_parent(
                    'acme', standing_lead=True,
                    native=lambda *a, **_k: (_ for _ in ()).throw(names.MetadataError('absent', 'selector_not_found')))
                self.assertEqual(sel_ok, 'id:' + str(self.global_dir))

    def test_roles_mail_routes_rights_and_orca_guide_sentence(self):
        import om_coordinator_launch as launch

        self._make_linked_worktree(self.acme_dir, 'orca/ce-director')
        with self._cfg_patch()[0], self._cfg_patch()[1]:
            place = rt.placement('lead', 'acme')
            self.assertEqual((place['role'], place['project'], place['branch']), ('lead', 'acme', 'os/acme-lead'))
            self.assertEqual(rt.default_route('lead', 'acme'), rt.SMALL_REPO_LEAD_ROUTE)
            # _verify_standing_parent still proves the lead regardless of sidebar parent
            fake_rows = [{'role': 'lead', 'project': 'acme', 'worktree': str(self.acme_lead),
                          'state': 'running', 'terminal': 'term_11111111-1111-4111-8111-111111111111',
                          'parent': 'path:' + str(self.acme_dir)}]
            fake_term = {'handle': 'term_11111111-1111-4111-8111-111111111111',
                         'worktreePath': str(self.acme_lead), 'worktreeId': self.acme_lead_row['id'],
                         'executionHostId': 'local', 'connected': True, 'orphaned': False,
                         'tabId': 'tab-1', 'leafId': 'leaf-1', 'incarnationId': 'inc-1'}
            with patch.object(launch, '_local_call', return_value={'terminal': fake_term}):
                matched = launch._verify_standing_parent(
                    place, object(), self.acme_lead_row['id'], standing_reader=lambda _p: fake_rows)
            self.assertEqual(matched['terminal'], fake_term['handle'])

        orca_guide = ' '.join((pathlib.Path(__file__).resolve().parents[1] / 'docs/agents/ORCA.md').read_text().split())
        self.assertIn('When a registered project has its own registered, protected `director` worktree, '
                      'its lead sits under that Director instead of ★ Director; '
                      'roles, mail routes and rights stay unchanged.', orca_guide)


class SingleSeatRestartWithoutCardTests(unittest.TestCase):
    """Hosted tests for #161: single idle seat same-conversation restart without a card."""

    RUNTIME = 'rt-restart-161'
    BOOT_ID = '11111111-1111-4111-8111-111111111111'
    SESSION = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
    OLD_HANDLE = 'term_old11111'
    NEW_HANDLE = 'term_new22222'
    RUN_ID = 'run_161000000001'
    ROUTE = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.store = st.Store(self.root / 'admin', self.root / 'anchor/instance')
        self.store.init()
        self.records = rt.RoleRecords(self.store)
        self.worktree = self.root / 'worktrees/pod/lead'
        self.worktree.mkdir(parents=True)
        self.place = {'role': 'lead', 'project': 'pod', 'worktree': str(self.worktree), 'branch': 'os/pod-lead'}
        self.old_proc = {'pid': 4100, 'start_ticks': '12345'}
        self.new_proc = {'pid': 4200, 'start_ticks': '67890'}
        self.existing = self.records.change('lead', 'pod', lambda _row: None, create={
            'schema': rt.SCHEMA,
            **self.place,
            'state': 'running',
            'host': 'local',
            'boot_id': self.BOOT_ID,
            'orca_runtime': self.RUNTIME,
            'terminal': self.OLD_HANDLE,
            'incarnation': 'inc-old-1',
            'pane_key': 'tab-old:leaf-old',
            'run': self.RUN_ID,
            'run_generation': 5,
            'provider_session': self.SESSION,
            'requested_provider_session': self.SESSION,
            'requested_route': dict(self.ROUTE),
            'effective_route': dict(self.ROUTE),
            'provider_process': dict(self.old_proc),
            'status_nonce': 'a' * 32,
            'session_observation': {
                'id': self.SESSION, 'source': 'provider_process',
                'terminal': self.OLD_HANDLE, 'incarnation': 'inc-old-1',
            },
            'pending': None,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def _make_pane(self, handle, incarnation, tab_id, leaf_id, *, worktree=None, agent_wait=None, draft='', pending_input=None):
        pane = {
            'handle': handle,
            'incarnationId': incarnation,
            'worktreePath': worktree or str(self.worktree),
            'worktreeId': 'wt-pod-lead',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'tabId': tab_id,
            'leafId': leaf_id,
            'paneKey': f'{tab_id}:{leaf_id}',
            'ptyId': f'pty-{handle}',
            'agentIdentity': 'claude',
            'draft': draft,
            'pendingInput': pending_input,
        }
        if agent_wait is not None:
            pane['agentWait'] = agent_wait
        return pane

    def _make_screen(self, handle, *, prompt_line='❯', busy=False, draft='', pending_input=None):
        return {
            'handle': handle,
            'source': 'screen',
            'limited': False,
            'truncated': False,
            'status': 'running',
            'busy': busy,
            'draft': draft,
            'pendingInput': pending_input,
            'tail': ['─' * 40, prompt_line, '─' * 40, '? for shortcuts'],
        }

    def _make_native(self, *, wait_reply=None, screen_reply=None, extra_panes=(),
                     old_agent_wait=None, old_draft='', before_second_show=None):
        outer = self

        class RestartNative(rt.Native):
            def __init__(self):
                super().__init__('pod')
                self.calls = []
                self.closed = []
                self.created_commands = []
                self.show_count = 0
                self.old_closed = False
                self.panes = {
                    outer.OLD_HANDLE: outer._make_pane(
                        outer.OLD_HANDLE, 'inc-old-1', 'tab-old', 'leaf-old',
                        agent_wait=old_agent_wait, draft=old_draft,
                    ),
                }
                for extra in extra_panes:
                    self.panes[extra['handle']] = extra
                self.run = {
                    'id': outer.RUN_ID,
                    'status': 'active',
                    'legacy': 0,
                    'coordinator_handle': outer.OLD_HANDLE,
                    'coordinator_pane_key': 'tab-old:leaf-old',
                    'consumer_generation': 5,
                }
                self.wait_reply = wait_reply
                self.screen_reply = screen_reply

            def _reply(self, **result):
                return {'ok': True, '_meta': {'runtimeId': outer.RUNTIME}, 'result': result}

            def orca(self, *words, write=False, timeout=30):
                self.calls.append((words, write))
                if words[:2] == ('terminal', 'show'):
                    handle = words[words.index('--terminal') + 1]
                    if handle == outer.OLD_HANDLE:
                        self.show_count += 1
                        if before_second_show is not None and self.show_count == 2:
                            before_second_show(self)
                    pane = self.panes.get(handle)
                    if pane is None:
                        return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale',
                                '_meta': {'runtimeId': outer.RUNTIME}}
                    return self._reply(terminal=dict(pane))
                if words[:2] == ('terminal', 'list'):
                    by_wt = {}
                    for p in self.panes.values():
                        by_wt.setdefault(p['worktreePath'], []).append({'tabId': p['tabId']})
                    layouts = [{'worktreePath': wt, 'root': {'type': 'group', 'tabs': tabs}}
                               for wt, tabs in by_wt.items()]
                    return self._reply(
                        terminals=[dict(p) for p in self.panes.values()],
                        visualLayouts=layouts,
                        hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                        totalCount=len(self.panes),
                        truncated=False,
                    )
                if words[:2] == ('terminal', 'wait'):
                    if self.wait_reply is not None:
                        return self.wait_reply
                    return self._reply(wait={'satisfied': True, 'blockedReason': None})
                if words[:2] == ('terminal', 'read'):
                    if self.screen_reply is not None:
                        return self.screen_reply
                    handle = words[words.index('--terminal') + 1]
                    return self._reply(terminal=outer._make_screen(handle))
                if words[:2] == ('terminal', 'close'):
                    handle = words[words.index('--terminal') + 1]
                    self.closed.append(handle)
                    self.panes.pop(handle, None)
                    self.old_closed = True
                    release_run_holder(self.run, handle)
                    if self.run.get('coordinator_handle') is None:
                        self.run['coordinator_pane_key'] = None
                    return self._reply(close={'handle': handle, 'ptyKilled': True, 'ptyStopVerdict': None, 'closeMode': 'pane'})
                if words[:2] == ('terminal', 'create'):
                    cmd = words[words.index('--command') + 1]
                    self.created_commands.append(cmd)
                    new_pane = outer._make_pane(outer.NEW_HANDLE, 'inc-new-2', 'tab-new', 'leaf-new')
                    self.panes[outer.NEW_HANDLE] = new_pane
                    return self._reply(terminal=dict(new_pane))
                if words[:2] == ('orchestration', 'run-show'):
                    return self._reply(run=dict(self.run))
                if words[:2] == ('orchestration', 'run-current'):
                    flag = '--from' if '--from' in words else '--terminal'
                    handle = words[words.index(flag) + 1] if flag in words else None
                    cur = dict(self.run) if handle and self.run.get('coordinator_handle') == handle else None
                    return self._reply(run=cur)
                if words[:2] == ('orchestration', 'run-use'):
                    flag = '--from' if '--from' in words else '--terminal'
                    handle = words[words.index(flag) + 1]
                    pane = self.panes[handle]
                    self.run['coordinator_handle'] = handle
                    self.run['coordinator_pane_key'] = pane['paneKey']
                    self.run['consumer_generation'] += 1
                    return self._reply(run=dict(self.run))
                return self._reply()

        return RestartNative()

    def _scope_check(self, args, *, switch_on: bool, operation=None, locked=False):
        import om_admin_callers as callers
        import om_admin_capabilities as caps

        state = {'mode': 'normal', 'epoch': 1}
        if switch_on:
            state['single_seat_restart'] = {'state': 'on', 'since': 1_700_000_000.0, 'by': 'owner-card'}
        admin = types.SimpleNamespace(state=lambda: state, store=self.store)
        cap = caps.get('dev.roles.switch')
        proof = {
            'caller': {'role': 'director', 'target': {'role': 'director', 'project': 'os'}},
            'authority': {'duty': callers.DIRECTOR_DUTY},
        }
        callers._scope(admin, cap, args, proof, operation=operation, locked=locked)

    def _run_restart(self, native, *, inspect_side_effect=None, bg_side_effect=None,
                     card_check=None, operation_id=None, sidebar_side_effect=None):
        def default_inspect(_adapter, _runtime, pane, _record, _route, **_kw):
            return 'live_provider', dict(self.old_proc)

        def fake_brought_back(adapter, _runtime, _existing, _draft, _route, **_kw):
            pane = adapter.panes[self.NEW_HANDLE]
            return {key: pane[key] for key in rt._REBIND_PANE_KEYS}, 'inst-new', dict(self.new_proc)

        with (
            patch.object(rt, 'placement', return_value=dict(self.place)),
            patch.object(st, 'boot_id', return_value=self.BOOT_ID),
            patch.object(rt, '_retained_session_file', return_value=self.root / 'session.jsonl'),
            patch.object(rt, '_inspect_live_role_pane', side_effect=inspect_side_effect or default_inspect),
            patch.object(rt, '_require_no_background_work', side_effect=bg_side_effect or (lambda *_a, **_kw: None)),
            patch.object(rt, '_prove_session_absent', side_effect=lambda *_a, **_kw: native.old_closed),
            patch.object(rt, '_rebind_prior_exited', side_effect=lambda *_a, **_kw: native.old_closed),
            patch.object(rt, '_brought_back_provider', side_effect=fake_brought_back),
            patch.object(rt, '_sidebar_best_effort', side_effect=sidebar_side_effect),
            patch.object(rt, '_lead_parent_best_effort'),
        ):
            return rt.lifecycle('restart', 'lead', 'pod', store=self.store, native=native,
                                card_check=card_check, operation_id=operation_id)

    def test_c1_single_idle_seat_restarts_without_card_when_switch_on(self):
        import om_decisions as decisions

        args = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'restart'}]}
        self.assertTrue(decisions.is_single_seat_restart('dev.roles.switch', args))
        # Standing delegation admits without a confirmation card when the switch is ON.
        self._scope_check(args, switch_on=True)
        op = self.store.create_unique({
            'capability': 'dev.roles.switch', 'args': args, 'state': 'running',
            'initiator': {'kind': 'typed-caller'}, 'client_ref': 'c1-restart-pod',
            'request_digest': st.digest({'args': args, 'ref': 'c1-restart-pod'}),
        })[0]
        auth_checks = []

        def check_authority():
            auth_checks.append(1)
            self._scope_check(args, switch_on=True, operation=op, locked=True)

        # Exercise post-publish writes_checked calling check_authority after runtime_history records kind='restart' (a1.4).
        def sidebar_probe(presented, _saved, **_kw):
            presented.orca('worktree', 'set', write=True)

        native = self._make_native()
        result = self._run_restart(native, card_check=check_authority, operation_id=op['id'],
                                   sidebar_side_effect=sidebar_probe)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['code'], 'started')
        self.assertGreaterEqual(len(auth_checks), 3)
        self.assertIn('Session-only wakes cannot be read from outside', result['message'])
        self.assertEqual(native.closed, [self.OLD_HANDLE])
        self.assertEqual(len(native.created_commands), 1)
        cmd = native.created_commands[0]
        self.assertIn('--resume', cmd)
        self.assertIn(self.SESSION, cmd)
        self.assertIn(self.ROUTE['model'], cmd)
        self.assertIn(self.ROUTE['effort'], cmd)
        saved = self.records.get('lead', 'pod')
        self.assertEqual(saved['state'], 'running')
        self.assertEqual(saved['terminal'], self.NEW_HANDLE)
        self.assertEqual(saved['provider_session'], self.SESSION)
        self.assertEqual(saved['effective_route'], self.ROUTE)
        self.assertEqual(saved['requested_route'], self.ROUTE)
        self.assertEqual(saved['runtime_history'][-1]['kind'], 'restart')
        self.assertEqual(saved['runtime_history'][-1]['operation'], op['id'])

    def test_c2_switch_off_refuses_standing_duty_and_routes_to_card(self):
        import om_admin_callers as callers
        import om_decisions as decisions

        args = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'restart'}]}
        with self.assertRaises(callers.Refused) as err:
            self._scope_check(args, switch_on=False)
        self.assertEqual(
            str(err.exception),
            'That enumerated standing duty does not authorize this caller, operation and exact scope. '
            "This operation needs j3w1's approval: request a confirmation card with authority.card.",
        )
        listed = decisions.confirm_row('dev.roles.switch', args)
        self.assertEqual(
            listed,
            (decisions.DAY,
             'Replace each listed role on its chosen or retained route after verifying the old session '
             'and shell have exited. A role with uncertain proof stays held.'),
        )

    def test_c2_director_restart_stays_on_card(self):
        import om_admin_callers as callers
        import om_decisions as decisions

        args = {'targets': [{'role': 'director', 'action': 'restart'}]}
        self.assertFalse(decisions.is_single_seat_restart('dev.roles.switch', args))
        with self.assertRaises(callers.Refused) as err:
            self._scope_check(args, switch_on=True)
        self.assertIn('confirmation card', str(err.exception))
        self.assertIsNotNone(decisions.confirm_row('dev.roles.switch', args))

    def test_c2_background_work_and_unreadable_children_refuse_and_restart_nothing(self):
        proc = self.root / 'proc'
        pdir = proc / str(self.old_proc['pid']) / 'task' / str(self.old_proc['pid'])
        pdir.mkdir(parents=True)
        children_file = pdir / 'children'
        children_file.write_bytes(b'')
        stats = {
            self.old_proc['pid']: {'pid': self.old_proc['pid'], 'start_ticks': self.old_proc['start_ticks']},
            4150: {'pid': 4150, 'start_ticks': '55555', 'parent': self.old_proc['pid']},
        }
        (proc / '4150' / 'task' / '4150').mkdir(parents=True)
        (proc / '4150' / 'task' / '4150' / 'children').write_bytes(b'')

        orig_bg = rt._require_no_background_work
        with patch.object(rt, 'process_stat', side_effect=lambda pid, **_kw: stats[pid]):
            # 0) Non-str (int) start_ticks fails closed (a1.1 regression); real decimal str passes.
            with self.assertRaises(rt.RoleProblem) as bad_ticks:
                orig_bg({'pid': self.old_proc['pid'], 'start_ticks': 12345}, self.ROUTE, self.SESSION, proc=proc)
            self.assertEqual(bad_ticks.exception.code, 'background_work_unverified')
            # 1) Zero children -> passes with real decimal str start_ticks.
            orig_bg(self.old_proc, self.ROUTE, self.SESSION, proc=proc)

            # 2) Running background child (non-idle) -> holds with seat_background_work and closes nothing.
            children_file.write_bytes(b'4150')
            native_bg = self._make_native()
            with patch.object(rt, '_idle_claude_service', return_value=False):
                res_bg = self._run_restart(
                    native_bg,
                    bg_side_effect=lambda p, r, s: orig_bg(p, r, s, proc=proc),
                )
            self.assertFalse(res_bg['ok'])
            self.assertEqual(res_bg['outcome'], 'held')
            self.assertEqual(res_bg['code'], 'seat_background_work')
            self.assertEqual(native_bg.closed, [])

            # 3) Normal idle Claude service child -> allowed for Claude, refused for Codex.
            with patch.object(rt, '_idle_claude_service', return_value=True):
                orig_bg(self.old_proc, self.ROUTE, self.SESSION, proc=proc)
                with self.assertRaises(rt.RoleProblem) as codex_err:
                    orig_bg(
                        self.old_proc, {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'},
                        self.SESSION, proc=proc,
                    )
                self.assertEqual(codex_err.exception.code, 'seat_background_work')

            # 4) Unreadable /proc task dir -> holds with background_work_unverified and closes nothing.
            shutil.rmtree(proc / str(self.old_proc['pid']))
            native_unr = self._make_native()
            res_unr = self._run_restart(
                native_unr,
                bg_side_effect=lambda p, r, s: orig_bg(p, r, s, proc=proc),
            )
            self.assertFalse(res_unr['ok'])
            self.assertEqual(res_unr['outcome'], 'held')
            self.assertEqual(res_unr['code'], 'background_work_unverified')
            self.assertEqual(native_unr.closed, [])

    def test_c2_pending_restart_and_10min_cooldown_route_to_card(self):
        import om_admin_callers as callers

        pod_args = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'restart'}]}
        os_args = {'targets': [{'role': 'lead', 'project': 'os', 'action': 'restart'}]}

        # 1) A second restart (even for another seat) while one is pending goes to the card.
        pending_op = self.store.create_unique({
            'capability': 'dev.roles.switch', 'args': os_args, 'state': 'running',
            'initiator': {'kind': 'typed-caller'}, 'client_ref': 'restart-os-1',
            'request_digest': st.digest({'args': os_args, 'ref': 'restart-os-1'}),
        })[0]
        self.assertEqual(pending_op['state'], 'running')
        with self.assertRaises(callers.Refused) as err_pending:
            self._scope_check(pod_args, switch_on=True)
        self.assertIn('confirmation card', str(err_pending.exception))

        # Mark the other seat's op succeeded -> pod is now allowed (different seat).
        self.store.update(pending_op['id'], lambda row: row.update(state='succeeded'))
        self._scope_check(pod_args, switch_on=True)

        # 2) Same seat restarted again within 10 minutes goes to the card.
        recent_op = self.store.create_unique({
            'capability': 'dev.roles.switch', 'args': pod_args, 'state': 'running',
            'initiator': {'kind': 'typed-caller'}, 'client_ref': 'restart-pod-1',
            'request_digest': st.digest({'args': pod_args, 'ref': 'restart-pod-1'}),
        })[0]
        self.store.update(recent_op['id'], lambda row: row.update(state='succeeded'))
        with self.assertRaises(callers.Refused) as err_cool:
            self._scope_check(pod_args, switch_on=True)
        self.assertIn('confirmation card', str(err_cool.exception))

        # 3) After >10 minutes have passed, same seat is allowed again.
        old_iso = '2020-01-01T00:00:00+00:00'
        aged = self.store.read(recent_op['id'])
        aged.update(created_at=old_iso, updated_at=old_iso)
        st.write_atomic(self.store.path_of(recent_op['id']), st.canonical(aged))
        self._scope_check(pod_args, switch_on=True)
        # 4) Pending Director restart or multi-seat restart also blocks cardless restart, and effected multi-seat
        # restart triggers the 10-minute cooldown for the same lead (a1.3 regression).
        dir_args = {'targets': [{'role': 'director', 'action': 'restart'}]}
        dir_op = self.store.create_unique({
            'capability': 'dev.roles.switch', 'args': dir_args, 'state': 'running',
            'initiator': {'kind': 'owner-card'}, 'client_ref': 'restart-dir-1',
            'request_digest': st.digest({'args': dir_args, 'ref': 'restart-dir-1'}),
        })[0]
        with self.assertRaises(callers.Refused) as err_dir:
            self._scope_check(pod_args, switch_on=True)
        self.assertIn('confirmation card', str(err_dir.exception))
        self.store.update(dir_op['id'], lambda row: row.update(state='succeeded'))

        multi_args = {'targets': [{'role': 'lead', 'project': 'os', 'action': 'restart'},
                                  {'role': 'lead', 'project': 'pod', 'action': 'restart'}]}
        multi_op = self.store.create_unique({
            'capability': 'dev.roles.switch', 'args': multi_args, 'state': 'running',
            'initiator': {'kind': 'owner-card'}, 'client_ref': 'restart-multi-1',
            'request_digest': st.digest({'args': multi_args, 'ref': 'restart-multi-1'}),
        })[0]
        with self.assertRaises(callers.Refused) as err_mp:
            self._scope_check(pod_args, switch_on=True)
        self.assertIn('confirmation card', str(err_mp.exception))
        self.store.update(multi_op['id'], lambda row: row.update(state='succeeded'))
        with self.assertRaises(callers.Refused) as err_mc:
            self._scope_check(pod_args, switch_on=True)
        self.assertIn('confirmation card', str(err_mc.exception))
        aged_multi = self.store.read(multi_op['id'])
        aged_multi.update(created_at=old_iso, updated_at=old_iso)
        st.write_atomic(self.store.path_of(multi_op['id']), st.canonical(aged_multi))
        self._scope_check(pod_args, switch_on=True)

        # Runtime history restart within 10 minutes also triggers cooldown.
        self.records.change('lead', 'pod', lambda row: row.update(
            runtime_history=[{'kind': 'restart', 'observed_at': time.time() - 60}]))
        with self.assertRaises(callers.Refused) as err_hist:
            self._scope_check(pod_args, switch_on=True)
        self.assertIn('confirmation card', str(err_hist.exception))

    def test_c2_unreadable_idle_state_refuses_and_restarts_nothing(self):
        native = self._make_native(wait_reply={'ok': False, 'code': 'outage', '_meta': {'runtimeId': self.RUNTIME}})
        result = self._run_restart(native)
        self.assertFalse(result['ok'])
        self.assertEqual(result['outcome'], 'held')
        self.assertEqual(result['code'], 'idle_state_unverified')
        self.assertEqual(native.closed, [])
        self.assertEqual(native.created_commands, [])

    def test_c2_unreadable_input_state_refuses_and_restarts_nothing(self):
        native = self._make_native(screen_reply={'ok': False, 'code': 'outage', '_meta': {'runtimeId': self.RUNTIME}})
        result = self._run_restart(native)
        self.assertFalse(result['ok'])
        self.assertEqual(result['outcome'], 'held')
        self.assertEqual(result['code'], 'composer_state_unverified')
        self.assertEqual(native.closed, [])
        self.assertEqual(native.created_commands, [])

    def test_c2_non_empty_input_refuses_and_restarts_nothing(self):
        screen = {'ok': True, '_meta': {'runtimeId': self.RUNTIME},
                  'result': {'terminal': self._make_screen(self.OLD_HANDLE, prompt_line='❯ unsent text')}}
        native = self._make_native(screen_reply=screen)
        result = self._run_restart(native)
        self.assertFalse(result['ok'])
        self.assertEqual(result['outcome'], 'held')
        self.assertEqual(result['code'], 'unsent_composer_text')
        self.assertEqual(native.closed, [])
        self.assertEqual(native.created_commands, [])

    def test_c2_busy_turn_refuses_and_restarts_nothing(self):
        for label, kwargs in (
            ('tui_idle_unsatisfied', {'wait_reply': {'ok': True, '_meta': {'runtimeId': self.RUNTIME},
                                                     'result': {'wait': {'satisfied': False, 'blockedReason': None}}}}),
            ('agent_wait_running', {'old_agent_wait': {'state': 'running'}}),
        ):
            with self.subTest(case=label):
                native = self._make_native(**kwargs)
                result = self._run_restart(native)
                self.assertFalse(result['ok'])
                self.assertEqual(result['outcome'], 'held')
                self.assertEqual(result['code'], 'seat_mid_turn')
                self.assertEqual(native.closed, [])
                self.assertEqual(native.created_commands, [])

    def test_c2_model_or_effort_change_refused_or_routed_to_card(self):
        import om_admin_callers as callers
        import om_admin_capabilities as caps
        import om_decisions as decisions

        # Route override on restart is refused by argument validation and is never cardless.
        restart_with_effort = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'restart', 'effort': 'high'}]}
        self.assertFalse(decisions.is_single_seat_restart('dev.roles.switch', restart_with_effort))
        with self.assertRaises(caps.Invalid):
            rt.check_args('dev.roles.switch', restart_with_effort, {'projects': ('os', 'pod')})
        # Model/effort change via switch routes to a confirmation card even with the switch ON.
        switch_with_effort = {'targets': [{'role': 'lead', 'project': 'pod', 'effort': 'high'}]}
        with self.assertRaises(callers.Refused) as err:
            self._scope_check(switch_with_effort, switch_on=True)
        self.assertIn('confirmation card', str(err.exception))
        self.assertIsNotNone(decisions.confirm_row('dev.roles.switch', switch_with_effort))

    def test_c2_new_conversation_routed_to_card(self):
        import om_admin_callers as callers
        import om_decisions as decisions

        fresh = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        self.assertFalse(decisions.is_single_seat_restart('dev.roles.switch', fresh))
        with self.assertRaises(callers.Refused) as err:
            self._scope_check(fresh, switch_on=True)
        self.assertIn('confirmation card', str(err.exception))
        self.assertIsNotNone(decisions.confirm_row('dev.roles.switch', fresh))

    def test_c2_multiple_seats_routed_to_card(self):
        import om_admin_callers as callers
        import om_decisions as decisions

        multi = {'targets': [
            {'role': 'lead', 'project': 'pod', 'action': 'restart'},
            {'role': 'lead', 'project': 'os', 'action': 'restart'},
        ]}
        self.assertFalse(decisions.is_single_seat_restart('dev.roles.switch', multi))
        with self.assertRaises(callers.Refused) as err:
            self._scope_check(multi, switch_on=True)
        self.assertIn('confirmation card', str(err.exception))
        self.assertIsNotNone(decisions.confirm_row('dev.roles.switch', multi))

    def test_c3_wrong_seat_duplicate_seat_and_toctou_guards_unchanged(self):
        # 1) Duplicate tab in reserved workspace is refused with role_pane_conflict.
        dup = self._make_pane('term_dup33333', 'inc-dup', 'tab-dup', 'leaf-dup')
        native_dup = self._make_native(extra_panes=(dup,))
        res_dup = self._run_restart(native_dup)
        self.assertFalse(res_dup['ok'])
        self.assertEqual(res_dup['code'], 'role_pane_conflict')
        self.assertEqual(native_dup.closed, [])

        # 2) Wrong/foreign provider in pane is refused without closing anything.
        def foreign_provider(*_a, **_kw):
            raise rt.RoleProblem('held', 'role_pane_conflict', 'Foreign provider in reserved role pane.')

        native_wrong = self._make_native()
        res_wrong = self._run_restart(native_wrong, inspect_side_effect=foreign_provider)
        self.assertFalse(res_wrong['ok'])
        self.assertEqual(res_wrong['code'], 'role_pane_conflict')
        self.assertEqual(native_wrong.closed, [])

        # 3) TOCTOU: unsent text appears right before close -> held, nothing closed, pending cleared.
        def add_draft_before_close(n):
            n.panes[self.OLD_HANDLE]['draft'] = 'typed right before close'

        native_toctou = self._make_native(before_second_show=add_draft_before_close)
        res_toctou = self._run_restart(native_toctou)
        self.assertFalse(res_toctou['ok'])
        self.assertEqual(res_toctou['code'], 'unsent_composer_text')
        self.assertEqual(native_toctou.closed, [])
        self.assertIsNone(self.records.get('lead', 'pod').get('pending'))

        # 4) TOCTOU: provider PID/start_ticks changes right before close -> held with role_pane_changed.
        inspect_calls = []

        def changed_provider(*_a, **_kw):
            inspect_calls.append(1)
            return 'live_provider', (dict(self.old_proc) if len(inspect_calls) == 1
                                     else {'pid': self.old_proc['pid'], 'start_ticks': '12444'})

        native_pid = self._make_native()
        res_pid = self._run_restart(native_pid, inspect_side_effect=changed_provider)
        self.assertFalse(res_pid['ok'])
        self.assertEqual(res_pid['code'], 'role_pane_changed')
        self.assertEqual(native_pid.closed, [])
        self.assertIsNone(self.records.get('lead', 'pod').get('pending'))


if __name__ == '__main__':
    unittest.main()
