"""Tests for OS Watch reporting unread mail in replaced seat mailboxes (#176)."""
from __future__ import annotations

import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_admin_store as st
import ce_monitor as mon
from ce_roles_thin import RoleRecords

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
        self.store = st.Store(self.tmp / 'admin')
        self.monitor = mon.Monitor(root=self.tmp / 'monitor', store=self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def _run_round(self, native: FakeNative, role_rows: list[dict], watch: dict, *,
                   quiet: set[str] | None = None, director_run: str | None = 'run_dir_live0001') -> list[tuple[str, dict]]:
        queued: list[tuple[str, dict]] = []

        def save(bucket, key, row=None, mark=None):
            if bucket == 'rows' and row is not None:
                watch['rows'][key] = row
                queued.append((key, row))
            mark_names = [mark] if isinstance(mark, str) else list(mark or ())
            for name in mark_names:
                watch['seen'][name] = NOW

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
                'run': 'run_lead_new001',
                'terminal': 'term_lead_new001',
                'runtime_history': [
                    {'prior': {'run': 'run_lead_old001', 'terminal': 'term_lead_old001'}, 'kind': 'bring-back'},
                ],
            },
        ]
        native = FakeNative({
            'run:run_lead_old001': {
                'ok': True,
                'result': {
                    'messages': [
                        _msg('msg_1', handled=False, created_at=NOW - 1800),
                        _msg('msg_2', handled=False, created_at=NOW - 600),
                        _msg('msg_3', handled=True, created_at=NOW - 3600),
                    ],
                },
            },
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(len(first), 1)
        _key, mail = first[0]
        self.assertEqual(mail['to'], 'run:run_lead_new001')
        self.assertIn('run:run_lead_old001', mail['body'])
        self.assertIn('2', mail['body'])
        self.assertIn('30m', mail['body'])
        self.assertIn('orca orchestration inbox --terminal run:run_lead_old001', mail['body'])
        for forbidden in ('TOP SECRET SUBJECT', 'PRIVATE BODY CONTENT', 'PRIVATE SENDER'):
            self.assertNotIn(forbidden, mail['body'])
            self.assertNotIn(forbidden, mail['subject'])
        self.assertTrue(all(call[:2] == ('orchestration', 'inbox') for call in native.calls))

        # Second round with the same unread messages reports nothing again (c2).
        second = self._run_round(native, role_rows, watch)
        self.assertEqual(second, [])

        # Third round with one newly arrived unread message reports only that new message (c2).
        native.responses['run:run_lead_old001']['result']['messages'].append(
            _msg('msg_4', handled=False, created_at=NOW - 120)
        )
        third = self._run_round(native, role_rows, watch)
        self.assertEqual(len(third), 1)
        self.assertIn('1', third[0][1]['body'])
        self.assertIn('2m', third[0][1]['body'])

    def test_live_seat_moved_to_new_run_reports_old_run_never_live_terminal(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead_new002',
                'terminal': 'term_lead_same01',
                'runtime_history': [
                    {
                        'kind': 'reestablish',
                        'reason': 'replaced_missing_run',
                        'previous': {'run': 'run_lead_prev002', 'terminal': 'term_lead_same01'},
                    },
                ],
            },
        ]
        native = FakeNative({
            'run:run_lead_prev002': {'ok': True, 'result': {'messages': [_msg('msg_prev_1', created_at=NOW - 7200)]}},
            'term_lead_same01': {'ok': True, 'result': {'messages': [_msg('msg_live_term', created_at=NOW - 300)]}},
            'run:run_lead_new002': {'ok': True, 'result': {'messages': [_msg('msg_live_run', created_at=NOW - 300)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        queued = self._run_round(native, role_rows, watch)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1]['to'], 'run:run_lead_new002')
        self.assertIn('run:run_lead_prev002', queued[0][1]['body'])
        self.assertIn('2h', queued[0][1]['body'])
        queried = {call[3] for call in native.calls}
        self.assertNotIn('term_lead_same01', queried)
        self.assertNotIn('run:run_lead_new002', queried)

    def test_living_seat_mailbox_never_reported_even_if_in_another_history(self):
        role_rows = [
            {
                'role': 'director',
                'project': None,
                'state': 'running',
                'run': 'run_dir_live0001',
                'terminal': 'term_dir_live0001',
                'runtime_history': [],
            },
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead_live003',
                'terminal': 'term_lead_live003',
                'runtime_history': [
                    {'prior': {'run': 'run_dir_live0001', 'terminal': 'term_dir_live0001'}},
                ],
            },
        ]
        native = FakeNative({
            'run:run_dir_live0001': {'ok': True, 'result': {'messages': [_msg('msg_dir_1')]}},
            'term_dir_live0001': {'ok': True, 'result': {'messages': [_msg('msg_dir_2')]}},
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
                'run': 'run_ana_old0001',
                'terminal': 'term_ana_old0001',
                'runtime_history': [
                    {'prior': {'run': 'run_ana_prev001', 'terminal': 'term_ana_prev001'}},
                ],
            },
        ]
        native = FakeNative({
            'run:run_ana_prev001': {'ok': True, 'result': {'messages': [_msg('msg_ana_1', created_at=NOW - 900)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        queued = self._run_round(native, role_rows, watch, director_run='run_dir_live0001')
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1]['to'], 'run:run_dir_live0001')
        self.assertIn('run:run_ana_prev001', queued[0][1]['body'])

    def test_unreadable_mailbox_and_200_or_more_cap(self):
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead_new004',
                'terminal': 'term_lead_new004',
                'runtime_history': [
                    {'prior': {'run': 'run_lead_unrd01'}},
                    {'prior': {'run': 'run_lead_full01'}},
                ],
            },
        ]
        many = [_msg(f'msg_cap_{i}', handled=False, created_at=NOW - 3600) for i in range(200)]
        native = FakeNative({
            'run:run_lead_unrd01': {'ok': False, 'error': 'timeout'},
            'run:run_lead_full01': {'ok': True, 'result': {'messages': many}},
        })
        watch = {'rows': {}, 'seen': {}}

        first = self._run_round(native, role_rows, watch)
        self.assertEqual(len(first), 2)
        by_body = {mail['body']: mail for _, mail in first}
        unrd = next(m for b, m in by_body.items() if 'run:run_lead_unrd01' in b)
        full = next(m for b, m in by_body.items() if 'run:run_lead_full01' in b)
        self.assertIn('could not be read', unrd['body'])
        self.assertIn('200 or more', full['body'])

        # Neither unreadable nor 200-cap mailbox repeats on the next round.
        second = self._run_round(native, role_rows, watch)
        self.assertEqual(second, [])

    def test_watch_json_preserves_replaced_mail_marks(self):
        def add_marks(watch):
            watch['seen']['replaced-mail:msg:run:run_old001:msg_1'] = NOW
            watch['seen']['replaced-mail:unreadable:run:run_old002'] = NOW
            watch['seen']['replaced-mail-dropped:run:run_old003:abc'] = NOW

        mon.watch_change(self.store, add_marks, NOW)
        seen = mon.watch_change(self.store, lambda w: dict(w['seen']), NOW)
        self.assertIn('replaced-mail:msg:run:run_old001:msg_1', seen)
        self.assertIn('replaced-mail:unreadable:run:run_old002', seen)
        self.assertIn('replaced-mail-dropped:run:run_old003:abc', seen)

    def test_rotation_reaches_last_mailbox_beyond_per_pass_limit(self):
        # 18 replaced mailboxes (> READY_WAKE_LIST=15); newest-first order puts run_rot_0000 last.
        history = [{'prior': {'run': f'run_rot_{i:04d}'}} for i in range(18)]
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead_cur018',
                'terminal': 'term_lead_cur018',
                'runtime_history': history,
            },
        ]
        # Realistic `--full --json` shape with integer `read: 0` and ISO `created_at`.
        native = FakeNative({
            'run:run_rot_0000': {
                'ok': True,
                'result': {
                    'messages': [
                        {
                            'id': 'msg_last_01',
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
        self.assertTrue(all('--full' in call for call in native.calls))

        second = self._run_round(native, role_rows, watch)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0][1]['to'], 'run:run_lead_cur018')
        self.assertIn('run:run_rot_0000', second[0][1]['body'])
        self.assertNotIn('HIDDEN SUBJECT', second[0][1]['body'])
        self.assertNotIn('HIDDEN BODY', second[0][1]['body'])

    def test_total_budget_caps_pass_and_continues_on_next_round(self):
        history = [{'prior': {'run': f'run_bud_{i:04d}'}} for i in range(4)]
        role_rows = [
            {
                'role': 'lead',
                'project': 'os',
                'state': 'running',
                'run': 'run_lead_bud001',
                'terminal': 'term_lead_bud001',
                'runtime_history': history,
            },
        ]
        native = FakeNative({
            'run:run_bud_0000': {'ok': True, 'result': {'messages': [_msg('msg_bud_last', created_at=NOW - 600)]}},
        })
        watch = {'rows': {}, 'seen': {}}

        # Fake monotonic clock: budget is 10s, each check costs 6s -> only 2 checks fit in pass 1.
        ticks = iter([0.0, 0.0, 6.0, 12.0, 12.0, 12.0, 18.0, 24.0])
        with patch.object(mon.time, 'monotonic', side_effect=lambda: next(ticks, 24.0)):
            first = self._run_round(native, role_rows, watch)
            self.assertEqual(first, [])
            self.assertEqual(len(native.calls), 2)

            second = self._run_round(native, role_rows, watch)
            self.assertEqual(len(second), 1)
            self.assertIn('run:run_bud_0000', second[0][1]['body'])


if __name__ == '__main__':
    unittest.main()
