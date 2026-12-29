"""Tests for OS Watch reporting unread mail in replaced seat mailboxes (#176)."""
from __future__ import annotations

import copy
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_admin_fam_pod as fam_pod
import om_admin_store as st
import om_monitor as mon
from om_roles_thin import RoleRecords

NOW = 1_798_400_000.0


class FakeNative:
    """Read-only Orca inbox stand-in that records every command invoked."""

    def __init__(self, responses: dict[str, dict]):
        self.responses = responses
        self.calls: list[tuple[str, ...]] = []

    def orca(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if len(args) >= 4 and args[0] == 'orchestration' and args[1] == 'inbox' and args[2] == '--terminal':
            mailbox = args[3]
            return self.responses.get(mailbox, {'ok': True, 'result': {'messages': []}})
        raise AssertionError(f'Unexpected orca call: {args!r}')


def _letter(to_run: str, subject: str, body: str, ref: str = 'ref') -> dict:
    return {
        'state': 'sending',
        'to': 'run:' + to_run,
        'subject': subject,
        'body': body,
        'ref': ref,
        'epoch': 1,
        'checked': NOW,
        'reads': 0,
        'send': {},
    }


def _msg(msg_id: str, *, handled: bool = False, created_at: float = NOW - 1800,
         subject: str = 'TOP SECRET SUBJECT', body: str = 'PRIVATE BODY CONTENT',
         sender: str = 'PRIVATE SENDER') -> dict:
    return {
        'id': msg_id,
        'handled': handled,
        'createdAt': created_at,
        'subject': subject,
        'body': body,
        'from': sender,
    }


class ReplacedSeatMailWatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()
        self.monitor = mon.Monitor(root=self.tmp / 'monitor', store=self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_save(self, watch: dict, queued: list[tuple[str, dict]]):
        def save(section, key, value=None, mark=None, stale_marks=(), *, before_replace=None):
            previous = watch[section].pop(key, None)
            if value is not None:
                watch[section][key] = copy.deepcopy(value)
                if section == 'rows':
                    queued.append((key, watch[section][key]))
            if previous and mark == key and key.startswith('replaced-mail:'):
                for item in previous.get('replaced_mail_marks', ()):
                    watch['seen'][item] = NOW
            mark_names = [mark] if isinstance(mark, str) else list(mark or ())
            for name in mark_names:
                watch['seen'][name] = NOW

        return save

    def _run_round(self, native: FakeNative, role_rows: list[dict], watch: dict, *,
                   quiet: set[str] | None = None,
                   director_run: str | None = 'run_dir-live0001') -> list[tuple[str, dict]]:
        queued: list[tuple[str, dict]] = []
        save = self._make_save(watch, queued)
        with patch.object(RoleRecords, 'inspect_rows', return_value={'ok': True, 'rows': role_rows}), \
             patch.object(self.monitor, '_director_mail_runs', return_value=(director_run, director_run)):
            self.monitor.replaced_seat_mail_watch(native, watch, save, _letter, quiet or set(), now=NOW)
        return queued

    def test_replaced_seat_unread_mail_reported_once_without_mail_text(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-new001',
                'terminal': 'term_lead-new001',
                'runtime_history': [
                    {'prior': {'run': 'run_lead-old001', 'terminal': 'term_lead-old001'}, 'kind': 'bring-back'},
                ],
            },
        ]
        native = FakeNative({
            'run:run_lead-old001': {
                'ok': True,
                'result': {
                    'messages': [
                        _msg('msg-1', handled=False, created_at=NOW - 1800),
                        _msg('msg-2', handled=False, created_at=NOW - 600),
                        _msg('msg-3', handled=True, created_at=NOW - 3600),
                    ],
                },
            },
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(len(first), 1)
        key, mail = first[0]
        self.assertEqual(mail['to'], 'run:run_lead-new001')
        self.assertEqual(mail['mark'], key)
        self.assertIn('run:run_lead-old001', mail['body'])
        self.assertIn('2', mail['body'])
        self.assertIn('30m', mail['body'])
        self.assertIn('orca orchestration inbox --terminal run:run_lead-old001', mail['body'])
        for forbidden in ('TOP SECRET SUBJECT', 'PRIVATE BODY CONTENT', 'PRIVATE SENDER'):
            self.assertNotIn(forbidden, mail['body'])
            self.assertNotIn(forbidden, mail['subject'])
        self.assertTrue(all(call[:2] == ('orchestration', 'inbox') for call in native.calls))

        # Second round while still queued reports nothing again (c2).
        second = self._run_round(native, role_rows, watch)
        self.assertEqual(second, [])

        # Confirm delivery through watch_mail -> marks batch and msg IDs in watch['seen'].
        save = self._make_save(watch, [])
        with patch.object(fam_pod, 'send_to_run', return_value={'state': 'verified', 'message': 'msg-delivered-1'}):
            sent = self.monitor.watch_mail(native, key, mail, save, False, lambda _r: False)
        self.assertTrue(sent)
        self.assertNotIn(key, watch['rows'])
        self.assertIn('replaced-mail:msg:run:run_lead-old001:msg-1', watch['seen'])
        self.assertIn('replaced-mail:msg:run:run_lead-old001:msg-2', watch['seen'])

        # Third round with the same unread messages reports nothing again after delivery (c2).
        third = self._run_round(native, role_rows, watch)
        self.assertEqual(third, [])

        # Fourth round with one newly arrived unread message reports only that new message (c2).
        native.responses['run:run_lead-old001']['result']['messages'].append(
            _msg('msg-4', handled=False, created_at=NOW - 120)
        )
        fourth = self._run_round(native, role_rows, watch)
        self.assertEqual(len(fourth), 1)
        self.assertIn('1', fourth[0][1]['body'])
        self.assertIn('2m', fourth[0][1]['body'])

    def test_a1_1_unreadable_alert_marks_on_delivery_and_never_resends(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-unrdcur',
                'terminal': 'term_lead-unrdcur',
                'runtime_history': [
                    {'prior': {'run': 'run_lead-unrdold'}},
                ],
            },
        ]
        native = FakeNative({
            'run:run_lead-unrdold': {'ok': False, 'error': 'timeout'},
        })
        watch = {'rows': {}, 'seen': {}}

        self.assertEqual(self._run_round(native, role_rows, watch), [])
        self.assertEqual(self._run_round(native, role_rows, watch), [])
        first = self._run_round(native, role_rows, watch)
        self.assertEqual(len(first), 1)
        key, mail = first[0]
        self.assertEqual(mail.get('mark'), key)
        self.assertIn('could not be read', mail['body'])

        save = self._make_save(watch, [])
        with patch.object(fam_pod, 'send_to_run', return_value={'state': 'verified', 'message': 'msg-delivered-1'}):
            sent = self.monitor.watch_mail(native, key, mail, save, False, lambda _r: False)
        self.assertTrue(sent)
        self.assertNotIn(key, watch['rows'])
        self.assertIn(key, watch['seen'])

        # Next pass must not re-queue the already-delivered unreadable alert.
        second = self._run_round(native, role_rows, watch)
        self.assertEqual(second, [])

    def test_a1_2_dropped_batch_does_not_suppress_unread_messages(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-dropcur',
                'terminal': 'term_lead-dropcur',
                'runtime_history': [
                    {'prior': {'run': 'run_lead-dropold'}},
                ],
            },
        ]
        native = FakeNative({
            'run:run_lead-dropold': {'ok': True, 'result': {'messages': [_msg('msg-drop-1', created_at=NOW - 900)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(len(first), 1)
        key, mail = first[0]
        # Queueing must NOT mark msg IDs in watch['seen'] before delivery.
        self.assertNotIn('replaced-mail:msg:run:run_lead-dropold:msg-drop-1', watch['seen'])

        # Dropping before delivery (e.g. recipient went quiet/stopped) must leave msg IDs unmarked.
        save = self._make_save(watch, [])
        sent = self.monitor.watch_mail(native, key, mail, save, True, lambda _r: True)
        self.assertFalse(sent)
        self.assertNotIn(key, watch['rows'])
        self.assertNotIn(key, watch['seen'])
        self.assertNotIn('replaced-mail:msg:run:run_lead-dropold:msg-drop-1', watch['seen'])

        # Next pass re-queues the unread message so it is never silently lost.
        second = self._run_round(native, role_rows, watch)
        self.assertEqual(len(second), 1)
        self.assertIn('run:run_lead-dropold', second[0][1]['body'])

    def test_live_seat_moved_to_new_run_reports_old_run_never_live_terminal(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-new002',
                'terminal': 'term_lead-same01',
                'runtime_history': [
                    {
                        'kind': 'reestablish',
                        'reason': 'replaced_missing_run',
                        'previous': {'run': 'run_lead-prev002', 'terminal': 'term_lead-same01'},
                    },
                ],
            },
        ]
        native = FakeNative({
            'run:run_lead-prev002': {'ok': True, 'result': {'messages': [_msg('msg-prev-1', created_at=NOW - 7200)]}},
            'term_lead-same01': {'ok': True, 'result': {'messages': [_msg('msg-live-term', created_at=NOW - 300)]}},
            'run:run_lead-new002': {'ok': True, 'result': {'messages': [_msg('msg-live-run', created_at=NOW - 300)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        queued = self._run_round(native, role_rows, watch)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1]['to'], 'run:run_lead-new002')
        self.assertIn('run:run_lead-prev002', queued[0][1]['body'])
        self.assertIn('2h', queued[0][1]['body'])
        queried = {call[3] for call in native.calls}
        self.assertNotIn('term_lead-same01', queried)
        self.assertNotIn('run:run_lead-new002', queried)

    def test_living_seat_mailbox_never_reported_even_if_in_another_history(self):
        role_rows = [
            {
                'role': 'director',
                'project': None,
                'state': 'running',
                'run': 'run_dir-live0001',
                'terminal': 'term_dir-live0001',
                'runtime_history': [],
            },
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-live003',
                'terminal': 'term_lead-live003',
                'runtime_history': [
                    {'prior': {'run': 'run_dir-live0001', 'terminal': 'term_dir-live0001'}},
                ],
            },
        ]
        native = FakeNative({
            'run:run_dir-live0001': {'ok': True, 'result': {'messages': [_msg('msg-dir-1')]}},
            'term_dir-live0001': {'ok': True, 'result': {'messages': [_msg('msg-dir-2')]}},
        })
        watch = {'rows': {}, 'seen': {}}

        queued = self._run_round(native, role_rows, watch)
        self.assertEqual(queued, [])
        self.assertEqual(native.calls, [])

    def test_without_living_seat_falls_back_to_director(self):
        role_rows = [
            {
                'role': 'analyst',
                'project': 'os',
                'state': 'stopped',
                'run': 'run_ana-old0001',
                'terminal': 'term_ana-old0001',
                'runtime_history': [
                    {'prior': {'run': 'run_ana-prev001', 'terminal': 'term_ana-prev001'}},
                ],
            },
        ]
        native = FakeNative({
            'run:run_ana-prev001': {'ok': True, 'result': {'messages': [_msg('msg-ana-1', created_at=NOW - 900)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        queued = self._run_round(native, role_rows, watch, director_run='run_dir-live0001')
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1]['to'], 'run:run_dir-live0001')
        self.assertIn('run:run_ana-prev001', queued[0][1]['body'])

    def test_unreadable_mailbox_and_200_or_more_cap(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-new004',
                'terminal': 'term_lead-new004',
                'runtime_history': [
                    {'prior': {'run': 'run_lead-unrd01'}},
                    {'prior': {'run': 'run_lead-full01'}},
                ],
            },
        ]
        many = [_msg(f'msg-cap-{i}', handled=False, created_at=NOW - 3600) for i in range(200)]
        native = FakeNative({
            'run:run_lead-unrd01': {'ok': False, 'error': 'timeout'},
            'run:run_lead-full01': {'ok': True, 'result': {'messages': many}},
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(len(first), 1)
        full = first[0][1]
        self.assertIn('run:run_lead-full01', full['body'])
        self.assertEqual(self._run_round(native, role_rows, watch), [])
        third = self._run_round(native, role_rows, watch)
        self.assertEqual(len(third), 1)
        unrd = third[0][1]
        self.assertIn('run:run_lead-unrd01', unrd['body'])
        self.assertIn('could not be read', unrd['body'])
        self.assertIn('200 or more', full['body'])

        second = self._run_round(native, role_rows, watch)
        self.assertEqual(second, [])

    def test_success_resets_streak_and_rearms_delivered_alert_with_named_reason(self):
        box = 'run:run_former'
        roles = [dict(role='lead', state='running', run='run_current',
                      runtime_history=[{'prior': {'run': 'run_former'}}])]
        watch = {'rows': {}, 'seen': {}}
        native = FakeNative({})
        for fault, reason in (({'ok': False, 'code': 'orca_timeout'}, 'time'),
                              ({'ok': False, 'code': 'orca_unavailable'}, 'Orca'),
                              ({'ok': True, 'result': {}}, 'unknown form')):
            native.responses[box] = fault
            self.assertEqual(self._run_round(native, roles, watch), [])
            native.responses.clear()
            self.assertEqual(self._run_round(native, roles, watch), [])
            native.responses[box] = fault
            self.assertEqual(self._run_round(native, roles, watch), [])
            self.assertEqual(self._run_round(native, roles, watch), [])
            (key, row), = self._run_round(native, roles, watch)
            self.assertIn(reason, row['body'])
            self._make_save(watch, [])('rows', key, mark=key)
            self.assertEqual(self._run_round(native, roles, watch), [])
            native.responses.clear()
            self.assertEqual(self._run_round(native, roles, watch), [])

    def test_short_budget_defers_run_before_next_pass_without_counting_failure(self):
        roles = [dict(role='lead', state='running', run='run_current',
                      runtime_history=[{'prior': {'run': r}} for r in ('run_next', 'run_first')])]
        native = FakeNative({'run:run_next': {'ok': False, 'code': 'orca_timeout'}})
        watch = {'rows': {}, 'seen': {}}
        with patch.object(mon.time, 'monotonic', side_effect=[0, 0, 9.5]):
            self.assertEqual(self._run_round(native, roles, watch), [])
        self.assertEqual([args[3] for args in native.calls], ['run:run_first'])
        watch = mon.watch_change(self.store, copy.deepcopy)
        self.assertEqual(self._run_round(native, roles, watch), [])
        self.assertEqual(native.calls[1][3], 'run:run_next')
        self.assertEqual(self._run_round(native, roles, watch), [])
        self.assertEqual(len(self._run_round(native, roles, watch)), 1)

    def test_two_reads_per_pass_are_fair_across_runs_and_terminals(self):
        for count in (1, 16):
            watch = {'rows': {}, 'seen': {}}
            native = FakeNative({})
            history = [{'prior': {'run': f'run_old{i}'}} for i in range(count)]
            history += [{'prior': {'terminal': f'term_old{i}'}} for i in range(3)]
            roles = [dict(role='lead', state='running', run='run_current', runtime_history=history)]
            for _ in range(count + 4):
                with patch.object(mon.time, 'monotonic', side_effect=[0, 0, 4.5, 9]):
                    self._run_round(native, roles, watch)
            boxes = [args[3] for args in native.calls]
            self.assertEqual(len(set(boxes)), count + 3)
            self.assertTrue(all(boxes.count(b) >= 2 for b in set(boxes)), boxes)

    def test_lost_failure_alert_receipt_does_not_obscure_a_later_episode(self):
        watch = {'rows': {}, 'seen': {}}
        roles = [dict(role='lead', state='running', run='run_current',
                      runtime_history=[{'prior': {'run': 'run_prior'}}])]
        native = FakeNative({'run:run_prior': {'ok': False, 'code': 'orca_timeout'}})
        def fail_three():
            self.assertEqual(self._run_round(native, roles, watch), [])
            self.assertEqual(self._run_round(native, roles, watch), [])
            (key, row), = self._run_round(native, roles, watch)
            return key, row
        key, first = fail_three()
        save = self._make_save(watch, [])
        with patch.object(fam_pod, 'send_to_run', return_value={'state': 'failed', 'code': 'operation_unknown'}), \
                patch.object(self.monitor, 'answer_alert_receipt', return_value=None):
            self.assertIsNone(self.monitor.watch_mail(native, key, first, save, False, lambda _: False))
            self.assertEqual(self._run_round(native, roles, watch), [])
            self.assertEqual(watch['rows'][key]['ref'], first['ref'])
        native.responses.clear()
        with patch.object(self.monitor, 'answer_alert_receipt', return_value=True):
            self._run_round(native, roles, watch)
            if key in watch['rows']:
                self.monitor.watch_mail(native, key, watch['rows'][key], save, False, lambda _: False)
        native.responses['run:run_prior'] = {'ok': False, 'code': 'orca_timeout'}
        _, later = fail_three()
        self.assertNotEqual(first['ref'], later['ref'])

    def test_only_proved_removal_forgets_a_delivered_episode(self):
        watch = {'rows': {}, 'seen': {}}
        native = FakeNative({'run:run_prior': {'ok': False, 'code': 'orca_timeout'}})
        roles = [dict(role='lead', state='running', run='run_current',
                      runtime_history=[{'prior': {'run': 'run_prior'}}])]
        for _ in range(3):
            self._run_round(native, roles, watch)
        key, = watch['rows']
        save = self._make_save(watch, [])
        save('rows', key, mark=key)
        with patch.object(self.monitor, '_director_mail_runs', return_value=('run_dir', 'run_dir')), \
                patch.object(RoleRecords, 'inspect_rows') as inventory:
            inventory.return_value = {'ok': False, 'rows': []}
            self.monitor.replaced_seat_mail_watch(native, watch, save, _letter, set(), now=NOW, former_coordinators={})
            self.assertIn(key, watch['seen'])
            inventory.return_value = {'ok': True, 'rows': []}
            self.monitor.replaced_seat_mail_watch(native, watch, save, _letter, set(), now=NOW, former_coordinators={})
            self.assertNotIn(key, watch['seen'])
            self.assertNotIn('run:run_prior', watch['replaced_mail_reads'])

    def test_watch_json_preserves_replaced_mail_marks(self):
        def add_marks(watch):
            watch['seen']['replaced-mail:msg:run:run_old001:msg-1'] = NOW
            watch['seen']['replaced-mail:unreadable:run:run_old002'] = NOW
            watch['seen']['replaced-mail-dropped:run:run_old003:abc'] = NOW

        mon.watch_change(self.store, add_marks, NOW)
        seen = mon.watch_change(self.store, lambda w: dict(w['seen']), NOW)
        self.assertIn('replaced-mail:msg:run:run_old001:msg-1', seen)
        self.assertIn('replaced-mail:unreadable:run:run_old002', seen)
        self.assertIn('replaced-mail-dropped:run:run_old003:abc', seen)

    def test_rotation_checks_runs_first_and_rotates_tabs_to_last_mailbox(self):
        # 2 former Runs + 18 former terminal handles (> READY_WAKE_LIST=15).
        # Runs are checked first in every pass; terminal handles rotate so term_rot-0000 (last) is reached on pass 2.
        history = [{'prior': {'terminal': f'term_rot-{i:04d}'}} for i in range(18)]
        history.append({'prior': {'run': 'run_rot-first1'}})
        history.append({'prior': {'run': 'run_rot-first2'}})
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-cur018',
                'terminal': 'term_lead-cur018',
                'runtime_history': history,
            },
        ]
        # Realistic `--full --json` shape with integer `read: 0` and ISO `created_at`.
        native = FakeNative({
            'term_rot-0000': {
                'ok': True,
                'result': {
                    'messages': [
                        {
                            'id': 'msg-last-01',
                            'read': 0,
                            'created_at': '2026-12-27T19:00:00Z',
                            'subject': 'HIDDEN SUBJECT',
                            'body': 'HIDDEN BODY',
                        },
                    ],
                },
            },
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(first, [])
        self.assertEqual(len(native.calls), mon.READY_WAKE_LIST)
        self.assertEqual([call[3] for call in native.calls[:2]], ['run:run_rot-first2', 'run:run_rot-first1'])
        self.assertTrue(all('--full' in call for call in native.calls))

        second = self._run_round(native, role_rows, watch)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0][1]['to'], 'run:run_lead-cur018')
        self.assertIn('term_rot-0000', second[0][1]['body'])
        self.assertNotIn('HIDDEN SUBJECT', second[0][1]['body'])
        self.assertNotIn('HIDDEN BODY', second[0][1]['body'])

    def test_total_budget_caps_pass_and_continues_on_next_round(self):
        history = [{'prior': {'terminal': f'term_bud-{i:04d}'}} for i in range(4)]
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-bud001',
                'terminal': 'term_lead-bud001',
                'runtime_history': history,
            },
        ]
        native = FakeNative({
            'term_bud-0000': {'ok': True, 'result': {'messages': [_msg('msg-bud-last', created_at=NOW - 600)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        ticks = iter([0.0, 0.0, 6.0, 12.0, 12.0, 12.0, 18.0, 24.0])
        with patch.object(mon.time, 'monotonic', side_effect=lambda: next(ticks, 24.0)):
            first = self._run_round(native, role_rows, watch)
            self.assertEqual(first, [])
            self.assertEqual(len(native.calls), 2)

            second = self._run_round(native, role_rows, watch)
            self.assertEqual(len(second), 1)
            self.assertIn('term_bud-0000', second[0][1]['body'])

    def test_a2_2_many_former_runs_rotate_without_starving_later_runs_or_tabs(self):
        # 16 former Runs (>= READY_WAKE_LIST=15) plus 2 former terminal handles.
        # Pass 1 checks 14 runs + 1 tab; pass 2 rotates to reach the remaining 2 runs (including run_many-0000)
        # and the second tab (term_many-0000).
        history = [{'prior': {'run': f'run_many-{i:04d}'}} for i in range(16)]
        history.append({'prior': {'terminal': 'term_many-0000'}})
        history.append({'prior': {'terminal': 'term_many-0001'}})
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead-manycur',
                'terminal': 'term_lead-manycur',
                'runtime_history': history,
            },
        ]
        native = FakeNative({
            'run:run_many-0000': {'ok': True, 'result': {'messages': [_msg('msg-many-run', created_at=NOW - 600)]}},
            'term_many-0000': {'ok': True, 'result': {'messages': [_msg('msg-many-tab', created_at=NOW - 300)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(first, [])
        self.assertEqual(len(native.calls), mon.READY_WAKE_LIST)
        self.assertEqual(native.calls[-1][3], 'term_many-0001')

        second = self._run_round(native, role_rows, watch)
        self.assertEqual(len(second), 2)
        bodies = ' '.join(mail['body'] for _, mail in second)
        self.assertIn('run:run_many-0000', bodies)
        self.assertIn('term_many-0000', bodies)


if __name__ == '__main__':
    unittest.main()
