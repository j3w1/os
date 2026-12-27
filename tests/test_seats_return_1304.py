"""#1304 (Seats come back by themselves): mocked tests. Nothing here reads or writes a live seat, tab or Orca."""
import support  # noqa: F401

import contextlib
import hashlib
import html
import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))

import om_admin_store as st  # noqa: E402
import om_core  # noqa: E402
import om_orca  # noqa: E402
import om_orca_restart as restart  # noqa: E402
import om_orca_resume  # noqa: E402
import om_orca_status_prune as saved  # noqa: E402
import om_roles_thin as roles  # noqa: E402
from test_coordinator_recovery_1166 import _fake_proc  # noqa: E402
from test_seat_report import OrcaRuns  # noqa: E402


class RestartSettingTests(unittest.TestCase):
    """R4.1: Orca's own nativeChatResumeWorkOnRestart, from the database Orca loads."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.profile = pathlib.Path(temp.name) / 'profile-state.db'
        self.profile.with_suffix('.db.authority').write_bytes(b'sqlite\n')
        with contextlib.closing(sqlite3.connect(self.profile)) as db, db:
            db.executescript('''
                PRAGMA user_version = 3;
                CREATE TABLE profile_state_documents (domain TEXT PRIMARY KEY, payload TEXT,
                    domain_version INTEGER, revision INTEGER, content_hash TEXT);
                CREATE TABLE profile_state_document_parts_meta (domain TEXT PRIMARY KEY,
                    domain_version INTEGER, legacy_revision INTEGER, content_hash TEXT);
                CREATE TABLE profile_state_document_parts (domain TEXT, part_key TEXT, ordinal INTEGER,
                    payload TEXT, content_hash TEXT);
            ''')
        # The JSON file Orca left behind says the opposite, so a reader of that file fails here.
        self.stale = self.profile.with_name('orca-data.json')
        self.enterContext(patch.object(om_orca, 'profile_path', return_value=self.stale))
        self.enterContext(patch.object(om_core, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.enterContext(patch.object(saved, '_as_owner', support.SAVED_PROFILE_SEAM))
        self.enterContext(patch.object(saved.os, 'geteuid', return_value=0))
        run = saved.subprocess.run

        def owner_child(argv, **kwargs):
            self.assertEqual((kwargs.pop('user'), kwargs.pop('group'), kwargs.pop('extra_groups')),
                             (os.getuid(), os.getgid(), ()))
            return run(argv, **kwargs)

        self.enterContext(patch.object(saved.subprocess, 'run', side_effect=owner_child))

    def store(self, settings, *, digest=None):
        payload = json.dumps(settings, separators=(',', ':'))
        with contextlib.closing(sqlite3.connect(self.profile)) as db, db:
            db.execute("INSERT OR REPLACE INTO profile_state_documents VALUES ('settings', ?, 1, 7, ?)",
                       (payload, digest or hashlib.sha256(payload.encode()).hexdigest()))
        self.stale.write_text(json.dumps({'settings': {saved.RESTART_SETTING: not settings.get(saved.RESTART_SETTING)}}))

    def test_on_off_and_absent_come_from_the_database(self):
        for settings, expected in (({saved.RESTART_SETTING: True}, True), ({saved.RESTART_SETTING: False}, False),
                                   ({'theme': 'dark'}, False)):
            with self.subTest(settings=settings):
                self.store(settings)
                self.assertIs(saved.orca_resumes_work(), expected)

    def test_the_saved_panes_come_from_the_same_owner_child(self):
        leaf = {'type': 'leaf', 'leafId': 'leaf-1'}
        session = {'tabsByWorktree': {'repo::/w': [{'id': 'tab-1'}]}, 'terminalLayoutsByTabId': {'tab-1': {'root': leaf}},
                   'terminalTopologyRevisionByRepoId': {'repo': 7},
                   'sleepingAgentSessionsByPaneKey': {'tab-1:leaf-1': {'providerSession': {'id': SESSION}}, 'tab-2:x': {}}}
        with contextlib.closing(sqlite3.connect(self.profile)) as db, db:
            for domain, doc in (('workspaceSession', session), ('workspaceSessionsByHostId', {})):
                payload = json.dumps(doc)
                db.execute('INSERT INTO profile_state_documents VALUES (?, ?, 1, 1, ?)',
                           (domain, payload, hashlib.sha256(payload.encode()).hexdigest()))
        panes = saved.owner_saved_panes()
        self.assertEqual(panes, {'tabs': {'tab-1': ('repo::/w', ['leaf-1'])}, 'revisions': {'repo': 7},
                                 'conversations': {'tab-1:leaf-1': SESSION, 'tab-2:x': None}})
        row = {'worktreeId': 'repo::/w', 'tabId': 'tab-1', 'leafId': 'leaf-1'}
        self.assertEqual(saved.saved_single_pane(panes, {'topologyRevisions': {'repo::/w': 7}}, row), '')
        self.profile.unlink()
        with self.assertRaises(ValueError):
            saved.owner_saved_panes()

    def test_anything_unproved_is_unreadable_never_off(self):
        self.store({saved.RESTART_SETTING: 'yes'})
        self.assertIsNone(saved.orca_resumes_work())
        self.store({saved.RESTART_SETTING: False}, digest='0' * 64)
        self.assertIsNone(saved.orca_resumes_work())
        self.store({saved.RESTART_SETTING: False})
        self.assertIs(saved.orca_resumes_work(), False)
        self.profile.with_suffix('.db.authority').write_bytes(b'legacy\n')
        self.assertIsNone(saved.orca_resumes_work())
        self.profile.unlink()
        self.assertIsNone(saved.orca_resumes_work())


START, LATER_START = '1' * 32, '2' * 32


def seat(code=None, *, waiting=False, name='Lead demo'):
    """One Analyst-shaped seat row: back without a code, else held with it."""
    row = {'label': name, 'status': 'held' if code else 'back', 'code': code or 'reconciled_live', 'seconds': 3}
    return dict(row, waiting=True) if waiting else row


def outcome(*seats, status='completed', **extra):
    return {'status': status, 'resumed': [], 'owed': [], 'analysts': {'ok': True, 'items': list(seats), 'errors': []},
            **extra}


class ServiceCase(unittest.TestCase):
    """return_seats over scripted passes, with a fake clock, relay and Orca setting."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = pathlib.Path(temp.name)
        self.store = st.Store(base / 'admin', anchor=base / 'anchor')
        self.store.init()
        self.now, self.sleeps, self.calls, self.sent = 0.0, [], [], []
        self.boot = self.enterContext(patch.object(restart.st, 'boot_id', return_value='boot-a'))
        self.setting = False
        self.relay = ['sent']

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def serve(self, *outcomes, start=START, cost=1):
        """Run the service over these pass outcomes; the last one repeats."""
        script = list(outcomes)

        def attempt(store, *, start, retry, **_kw):
            self.calls.append((start, retry))
            self.now += cost
            out = script.pop(0) if len(script) > 1 else script[0]
            if isinstance(out, BaseException):
                raise out
            return out

        def notify(store, reference, summary):
            self.sent.append((reference, summary))
            return {'state': self.relay.pop(0) if len(self.relay) > 1 else self.relay[0]}

        return restart.return_seats(self.store, start, attempt=attempt, setting=lambda: self.setting, notify=notify,
                                    sleep=self.sleep, clock=lambda: self.now)

    def saved(self, start=START):
        return restart.start_result(self.store, start)


class ServiceTests(ServiceCase):
    """R4: one automatic start per Orca start, inside om-orca-restart-report.service."""

    def test_a_finished_pass_is_one_try_one_message_and_one_saved_result(self):
        self.assertTrue(self.serve(outcome(seat())))
        self.assertEqual((self.calls, self.sleeps, len(self.sent)), ([(START, False)], [], 1))
        self.assertEqual((self.saved()['again'], self.saved()['owed']), (False, []))
        self.assertIsNone(self.saved(LATER_START))

    def test_a_killed_try_leaves_the_outcome_of_every_seat_it_settled(self):
        import om_orca_resume as resume

        def killed(_store, *, on_item, **_options):
            on_item({'label': 'Director', 'status': 'back', 'code': 'already_live', 'seconds': 2.5, 'message': 'x'})
            raise KeyboardInterrupt

        with patch.object(resume, 'resume_boot_owed', killed), self.assertRaises(KeyboardInterrupt):
            restart.return_seats(self.store, START, setting=lambda: False, notify=None, sleep=self.sleep,
                                 clock=lambda: self.now)
        self.assertEqual((self.saved()['again'], self.saved()['seats']), (
            True, {'Director': {'status': 'back', 'code': 'already_live', 'seconds': 2.5}}))

    def test_an_owed_seat_gets_ten_tries_twenty_seconds_apart_then_an_error(self):
        self.assertFalse(self.serve(outcome(seat('close_unverified'))))
        self.assertEqual((len(self.calls), self.sleeps), (10, [20] * 9))
        self.assertEqual([row['code'] for row in self.saved()['owed']], ['close_unverified'])
        self.assertEqual(len(self.sent), 1)

    def test_busy_uses_up_no_try_but_not_more_than_the_time_limit(self):
        self.assertTrue(self.serve(*[outcome(status='busy')] * 12, outcome(seat())))
        self.assertEqual(len(self.calls), 13)
        self.calls.clear()
        self.assertFalse(self.serve(outcome(status='busy'), start=LATER_START))
        self.assertLess(self.now, 2 * 900)
        self.assertGreater(len(self.calls), 10)
        self.assertTrue(self.saved(LATER_START)['again'])

    def test_waiting_for_a_tab_that_is_starting_uses_up_no_try(self):
        self.assertTrue(self.serve(*[outcome(seat('terminal_list_incomplete', waiting=True))] * 12, outcome(seat())))
        self.assertEqual(len(self.calls), 13)

    def test_a_failed_try_is_named_and_the_next_one_still_runs(self):
        self.assertTrue(self.serve(ValueError('no list'), outcome(seat())))
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.serve(ValueError('no list'), start=LATER_START))
        self.assertIn('ValueError', self.sent[-1][1]['error'])

    def test_orca_doing_it_itself_starts_nothing_and_says_so(self):
        self.setting = True
        self.assertTrue(self.serve(outcome(seat())))
        self.assertEqual(self.calls, [])
        self.assertIn('nativeChatResumeWorkOnRestart is on', self.sent[0][1]['note'])
        self.assertFalse(self.saved()['again'])

    def test_an_unreadable_setting_starts_the_seats_and_is_named(self):
        self.setting = None
        self.assertTrue(self.serve(outcome(seat())))
        self.assertEqual(len(self.calls), 1)
        self.assertIn('nativeChatResumeWorkOnRestart could not be read', self.sent[0][1]['note'])

    def test_a_second_process_stays_named_when_a_later_try_finds_the_seat_back(self):
        twice = dict(seat('conversation_runs_twice'), message='Process 400 still belongs to it.')
        self.assertTrue(self.serve(outcome(twice), outcome(seat())))
        self.assertIn('Lead demo: Process 400', self.sent[0][1]['note'])

    def test_a_second_orca_start_in_the_same_boot_recovers_again(self):
        self.serve(outcome(seat()))
        self.serve(outcome(seat()), start=LATER_START)
        self.assertEqual([start for start, _ in self.calls], [START, LATER_START])
        self.assertNotEqual(self.sent[0][0], self.sent[1][0])

    def test_a_reboot_never_reuses_a_result(self):
        self.serve(outcome(seat()))
        self.boot.return_value = 'boot-b'
        self.assertIsNone(self.saved())

    def test_progress_survives_a_service_killed_between_tries(self):
        with patch.object(self, 'sleep', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.serve(outcome(seat('seat_mid_turn', waiting=True)))
        self.assertTrue(self.saved()['again'])
        self.assertEqual(self.sent, [])

    def test_the_message_is_repeated_until_the_relay_answers_and_then_never_again(self):
        self.relay = ['unknown', 'unknown', 'sent']
        held = outcome(seat('seat_mid_turn', waiting=True))
        self.serve(held)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(len({reference for reference, _ in self.sent}), 1)
        self.serve(held)                                   # the sweep asked again: one try, nothing new to say
        self.assertEqual((len(self.calls), len(self.sent)), (11, 3))
        self.assertTrue(self.serve(outcome(seat())))        # A later change is work and a saved row, never a message.
        self.assertEqual((len(self.calls), len(self.sent), self.saved()['owed']), (12, 3, []))

    def test_ten_passes_with_changing_seats_are_one_message(self):
        """Dec 25: j3w1 got about ten long reports, because every coordinator that started or ended changed the text."""
        passes = [outcome(seat('seat_mid_turn', waiting=True), *(dict(seat(), label=f'Coordinator {n}') for n in range(count)))
                  for count in range(10)]
        for number, out in enumerate(passes, 1):
            with contextlib.redirect_stdout(io.StringIO()) as journal:
                self.assertFalse(self.serve(out))
            self.assertEqual((len(self.sent), self.saved()['again']), (1, True))
            self.assertEqual(journal.getvalue().count('seat "'), number)
        self.assertEqual(len(self.calls), 10 + 9)           # The recovery itself asks as often as before.
        self.serve(outcome(seat()), start=LATER_START)
        self.assertEqual((len(self.sent), len({reference for reference, _ in self.sent})), (2, 2))

    def test_a_message_that_never_went_out_is_tried_again_by_the_next_pass(self):
        self.relay = ['unknown']
        self.assertFalse(self.serve(outcome(seat())))
        self.assertEqual((self.saved()['sent'], self.saved()['again']), (None, True))
        tries, self.relay = len(self.sent), ['sent']
        self.assertTrue(self.serve(outcome(dict(seat(), label='Another seat'))))
        self.assertEqual((len(self.sent), len({reference for reference, _ in self.sent})), (tries + 1, 1))
        self.assertTrue(self.saved()['sent'])
        self.serve(outcome(seat('seat_mid_turn', waiting=True)))
        self.assertEqual(len(self.sent), tries + 1)

    def real_notice(self, *replies):
        """The real notice code over a relay that, like the real one, keeps one message per key."""
        import om_admin
        from om_owner_requests import Requests
        base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = om_admin.st.Store(base / 'admin', base / 'anchor')
        store.init()
        replies, bubbles, keys = list(replies), {}, []

        def relay(request):
            keys.append(request['dedupe_key'])
            reply = replies.pop(0) if replies else 'sent'
            if reply == 'refused':
                raise OSError('relay is down')
            if reply == 'fenced':       # Telegram timed out: perhaps sent. The relay keeps this key shut for a day.
                return {'ok': False, 'sent': None, 'message_ids': [], 'error': 'Telegram notice delivery is uncertain'}
            bubbles.setdefault(request['dedupe_key'], request['text_html'])
            return None if reply == 'unclear' else {'ok': True, 'message_id': 42}

        self.enterContext(patch.object(om_admin.c, 'config', return_value={'repos': []}))
        self.enterContext(patch.object(om_admin, 'POLICY', base / 'policy.json'))
        self.enterContext(patch.object(om_admin, '_relay_control', side_effect=relay))

        def say(*seats):
            return restart._notify(store, START[:12], dict(outcome(*seats), ok=all(
                row['status'] == 'back' for row in seats)))['state']
        return say, bubbles, keys, lambda: Requests(store).rows()

    def test_a_report_that_never_went_out_says_what_is_true_when_it_does(self):
        """Review a1.1: the stored text of the failed try was sent again, although the seats had come back since."""
        import om_telegram_relay as telegram

        say, bubbles, keys, rows = self.real_notice('refused', 'refused')
        held, back = seat('seat_mid_turn', waiting=True), seat()
        self.assertEqual([say(held), say(held), say(back)], ['unknown', 'unknown', 'sent'])
        (text,), (row,) = bubbles.values(), rows()
        self.assertIn('✅ <b>Orca is restarted</b>', text)
        self.assertIn('All 1 seat is back.', text)
        self.assertNotIn('missing', text)
        self.assertNotIn('⚠️', text)
        self.assertNotIn('seat_mid_turn', text)
        self.assertEqual((row['question'], row['state']), (telegram._TelegramHTML(text).text, 'closed'))
        self.assertEqual((say(held), len(bubbles), len(keys), len(set(keys))), ('sent', 1, 3, 1))

    def test_an_unclear_delivery_is_never_a_second_message(self):
        say, bubbles, keys, rows = self.real_notice('unclear')
        self.assertEqual([say(seat('seat_mid_turn', waiting=True)), say(seat())], ['unknown', 'sent'])
        self.assertEqual((len(bubbles), len(keys), len(set(keys)), len(rows())), (1, 2, 1, 1))

    def test_an_answer_that_telegram_left_unclear_ends_the_tries(self):
        """Review a2.1: every sweep tried again, and after a day the relay would have sent a second message."""
        say, bubbles, keys, rows = self.real_notice('fenced')
        held = seat('seat_mid_turn', waiting=True)
        self.assertEqual([say(held), say(held), say(seat())], ['unclear'] * 3)
        self.assertEqual((bubbles, len(keys)), ({}, 1))
        self.assertEqual([row['state'] for row in rows()], ['unknown'])     # It stays in what needs j3w1.

    def test_the_service_names_an_unclear_message_once_and_sends_no_other(self):
        self.relay = ['unclear']
        with contextlib.redirect_stdout(io.StringIO()) as journal:
            self.assertTrue(self.serve(outcome(seat())))
            self.serve(outcome(seat('seat_mid_turn', waiting=True)))
        self.assertEqual((len(self.sent), journal.getvalue().count('perhaps delivered')), (1, 1))
        self.serve(outcome(seat()), start=LATER_START)
        self.assertEqual(len(self.sent), 2)

    def test_a_pass_with_nothing_to_say_leaves_the_message_to_a_later_one(self):
        self.relay = ['skipped', 'sent']
        self.serve(outcome())
        self.assertIsNone(self.saved()['sent'])
        self.serve(outcome(seat()))
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.saved()['sent'])

    def test_the_hand_command_settles_what_the_sweep_would_ask_for(self):
        self.serve(outcome(seat('seat_mid_turn', waiting=True)))
        restart.record_pass(START, outcome(seat()), self.store)
        self.assertEqual((self.saved()['again'], self.saved()['owed']), (False, []))

    def test_one_journal_line_per_seat(self):
        import io
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.serve(outcome(seat(), seat('session_mismatch', name='coordinator demo/issue-9')))
        lines = [line for line in out.getvalue().splitlines() if line.startswith('seat ')]
        self.assertEqual(lines, ['seat "Lead demo" back reconciled_live 3 s',
                                 'seat "coordinator demo/issue-9" held session_mismatch 3 s'])


class SweepTests(ServiceCase):
    """R4.5: the sweep starts the service, at most once per sweep, and never recovers by itself."""

    COMMAND = [['systemctl', 'start', '--no-block', 'om-orca-restart-report.service']]

    def wake(self, start=START, active='active', older=False):
        started = []
        out = restart.wake_owed(self.store, service=lambda: {'ActiveState': active, 'InvocationID': start},
                                runner=lambda argv: started.append(argv), older=lambda start: older)
        return out, started

    def test_the_first_install_over_live_seats_saves_a_baseline_and_nothing_else(self):
        out, started = self.wake(older=True)
        self.assertEqual((started, self.calls, self.sent), ([], [], []))
        self.assertEqual((out['status'], self.saved()['proved']), ('baseline', True))
        self.assertEqual(self.wake(older=True)[1], [])       # and the next sweep stays quiet as well
        self.assertEqual(self.wake(LATER_START)[1], self.COMMAND)

    def test_a_start_newer_than_the_install_without_a_result_is_recovered(self):
        self.assertEqual(self.wake(older=False)[1], self.COMMAND)
        self.assertIsNone(self.saved())

    def test_an_unproved_age_is_a_baseline_the_health_check_names(self):
        self.assertIsNone(restart.baseline_row(self.store))
        self.assertEqual(self.wake(older=True)[1], [])
        self.assertEqual(restart.baseline_row(self.store)[0], 'INFO')
        out, started = self.wake(LATER_START, older=None)
        self.assertEqual((out['status'], out['proved'], started), ('baseline', False, []))
        level, check, detail = restart.baseline_row(self.store)
        self.assertEqual((level, check), ('WARN', 'orca-seats-return'))
        self.assertIn('nothing was started', detail)
        self.assertIn('sudo omctl host orca resume-owed apply', detail)

    def test_the_seat_report_says_when_the_service_did_not_run_and_what_to_do(self):
        import om_seat_report

        gap = lambda start=START, active='active', at=0: restart.service_gap(
            self.store, service=lambda: {'ActiveState': active, 'InvocationID': start}, clock=lambda: at)
        self.assertIn('has no result for this Orca start', gap())
        self.assertIsNone(gap(active='inactive'))
        self.store.update_state(lambda state: state.__setitem__('orca_start', {
            'boot_id': restart.st.boot_id(), 'start': START, 'status': 'running', 'again': True, 'at': 1000}))
        self.assertIsNone(gap(at=1000 + restart.BUDGET_S))
        self.assertIn('stopped before it was done', gap(at=1001 + restart.BUDGET_S))
        self.serve(outcome(seat()))
        self.assertIsNone(gap(at=10 ** 10))
        self.assertIn('has no result', gap(LATER_START))
        report = {'counts': {}, 'sources': {}, 'seats': [], 'seat_return': gap(LATER_START)}
        text = om_seat_report.format_report(report)
        self.assertIn('Seats after the Orca start: om-orca-restart-report.service has no result', text)
        self.assertIn('sudo omctl host orca resume-owed apply', text)

    def test_seats_owed_after_an_orca_rollback_come_back(self):
        """The rollback starts the earlier Orca again: a new start without a result, whatever the update's own said."""
        self.serve(outcome(seat('coordinator_session_live_elsewhere')))
        self.assertFalse(self.saved()['again'])
        self.assertEqual(self.wake(LATER_START)[1], self.COMMAND)
        self.assertTrue(self.serve(outcome(seat()), start=LATER_START))
        self.assertEqual((self.calls[-1], self.saved(LATER_START)['owed']), ((LATER_START, False), []))

    def test_the_age_compares_this_very_start_with_the_installed_release(self):
        release = pathlib.Path(self.store.root) / 'release.json'
        release.write_text('{}')
        os.utime(release, (1000, 1000))
        facts = lambda at, start=START: lambda argv: (0, f'InvocationID={start}\nActiveEnterTimestamp={at}')
        for reply, expected in ((facts('@999'), True), (facts('@1001'), False), (facts('@999', LATER_START), None),
                                (facts(''), None), (facts('Wed 2026-12-23 14:44:04'), None),
                                (lambda argv: (1, ''), None)):
            self.assertIs(restart.older_than_release(START, release=release, capture=reply), expected)
        release.unlink()
        self.assertIsNone(restart.older_than_release(START, release=release, capture=facts('@999')))

    def test_a_service_killed_in_its_first_try_is_never_taken_for_a_baseline(self):
        with self.assertRaises(KeyboardInterrupt):
            self.serve(KeyboardInterrupt())
        self.assertEqual(self.wake(older=True)[1], self.COMMAND)

    def test_only_a_missing_result_or_a_seat_that_can_pass_starts_the_service(self):
        self.assertEqual(self.wake()[1], self.COMMAND)
        self.serve(outcome(seat('session_mismatch')))
        self.assertEqual(self.wake()[1], [])                # refused for good: no endless tries
        self.assertEqual(self.wake(LATER_START)[1], self.COMMAND)
        self.serve(outcome(seat('unsent_composer_text', waiting=True)), start=LATER_START)
        self.assertEqual(self.wake(LATER_START)[1], self.COMMAND)
        self.assertEqual(self.wake(LATER_START, active='activating')[1], [])


SESSION = 'aaaaaaaa-1304-4000-8000-000000000001'


def asleep(pane):
    """A tab Orca reopened without waking it, as `terminal list` answered for all 47 of them on Dec 24."""
    pane.update(connected=False, writable=False, ptyId=None, incarnationId=None, orphaned=False, verdict='exited',
                lastOutputAt=None, preview='')
    pane.pop('agentIdentity', None)
    return pane


ROUTE = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}
SESSION_CHECK = om_orca_resume.check_no_restored_role_session  # The bench replaces it.


class SleepingOrca(OrcaRuns):
    """Orca 1.4.321: `terminal show` calls the same sleeping tab `unverifiable`, where the list says `exited`."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.on_close = None

    def orca(self, *words, write=False, **options):
        if words[:2] == ('terminal', 'close') and write:
            self.calls.append(words)
            if self.on_close:
                return self.on_close(words)
            self.panes.pop(words[words.index('--terminal') + 1])
            return self.reply(close={})
        reply = super().orca(*words, write=write, **options)
        if words[:2] == ('terminal', 'show') and reply.get('ok'):
            pane = reply['result']['terminal']
            if pane.get('verdict') == 'exited':
                pane.update(verdict='unverifiable', paneRuntimeId=-1, rendererGraphEpoch=0)
        return reply

    def closed(self):
        return [words[words.index('--terminal') + 1] for words in self.calls if words[:2] == ('terminal', 'close')]


class DeadTabTests(unittest.TestCase):
    """R2: OS's own proof that a seat's old tab is dead, and nothing closed without all of it."""

    TAB, OTHER = 'term_old-seat', 'term_auxiliary-desk'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.proc = pathlib.Path(temp.name) / 'proc'
        self.proc.mkdir()
        self.enterContext(patch.object(roles.c, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.orca = SleepingOrca(None, 'rt-1304')
        self.tab = asleep(self.orca.pane(self.TAB, '/w/seat', tabId='tab-seat', leafId='leaf-seat'))
        asleep(self.orca.pane(self.OTHER, '/w/auxiliary', tabId='tab-auxiliary', leafId='leaf-auxiliary'))
        self.enterContext(patch.object(saved, '_as_owner', side_effect=lambda what: self.orca.saved_profile(what)))
        self.checks = []
        self.process(100, environ=['ORCA_TERMINAL_HANDLE=' + self.OTHER, 'ORCA_PANE_KEY=tab-auxiliary:leaf-auxiliary'])

    def process(self, pid, *, cmdline=('-zsh',), environ=('HOME=/w',), fds=None, exe='/usr/bin/true'):
        path = _fake_proc(self.proc, pid, uid=os.getuid(), cmdline=list(cmdline), fds=fds)
        (path / 'environ').write_bytes(b''.join(word.encode() + b'\0' for word in environ))
        for name, target in (('cwd', '/w'), ('exe', exe)):
            (path / name).symlink_to(target)
        return path

    def close(self, **kwargs):
        rows, runtime = roles.recovery_inventory(self.orca)
        pane = next(row for row in rows if row['handle'] == self.TAB)
        return roles.close_dead_tab(self.orca, pane, runtime, session=SESSION, proc=self.proc,
                                    effect_check=lambda: self.checks.append(1), **kwargs)

    def refused(self, code, **kwargs):
        with self.assertRaises(roles.RoleProblem) as held:
            self.close(**kwargs)
        self.assertEqual((held.exception.code, self.orca.closed()), (code, []))
        return held.exception

    def test_the_real_answers_of_a_sleeping_tab_close_it_and_only_it(self):
        self.assertEqual(self.close(), 'closed')
        self.assertEqual((self.orca.closed(), list(self.orca.panes)), ([self.TAB], [self.OTHER]))
        self.assertTrue(self.checks)

    def test_a_process_of_the_tab_or_its_conversation_keeps_it_open(self):
        for name, facts in (('handle', {'environ': ['ORCA_TERMINAL_HANDLE=' + self.TAB]}),
                            ('pane key', {'environ': ['ORCA_PANE_KEY=tab-seat:leaf-seat']}),
                            ('conversation', {'cmdline': ['/usr/bin/claude', '--resume', SESSION]})):
            with self.subTest(name), tempfile.TemporaryDirectory() as temp:
                self.proc = pathlib.Path(temp)
                self.process(200, **facts)
                self.assertEqual(self.refused('tab_process_alive').outcome, 'waiting')

    def test_only_a_provider_holds_the_conversation_not_a_process_that_names_it(self):
        """Dec 24: 23 of 59 live conversations were named by the seat's own shells, and none by a second provider."""
        import om_coordinator_launch as coordinators

        output = f'/tmp/{SESSION}/tasks/a.output'
        cases = (('shell', False, ['/usr/bin/zsh', '-c', 'orca agent list | grep ' + SESSION], {}),
                 ('long shell', False, ['/usr/bin/zsh', '-c', 'x' * 20000 + SESSION], {}),
                 ('grep', False, ['grep', 'claude', SESSION], {}),
                 ('OS', False, ['/usr/bin/python3', '/usr/local/bin/omctl', 'tasks', SESSION], {}),
                 ('output file', False, ['-zsh'], {'fds': {'1': output}}),
                 ('server output', False, ['node', 'server.js'], {'fds': {'1': output}}),
                 ('claude', True, ['claude', '--resume', SESSION], {}),
                 ('codex', True, ['/x/codex'], {'fds': {'7': f'/x/sessions/rollout-1-{SESSION}.jsonl'}}),
                 ('codex launcher', True, ['node', '/x/bin/codex.js', 'resume', SESSION], {}))
        for name, holds, cmdline, options in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as temp:
                self.proc = pathlib.Path(temp)
                self.process(200, cmdline=cmdline, **options)
                record = {'host': 'local', 'boot_id': '0' * 8 + '-1111-4111-8111-111111111111', 'terminal': 'term_gone',
                          'incarnation': 'inc', 'provider_session': SESSION, 'effective_route': ROUTE}
                with patch.object(st, 'boot_id', return_value=record['boot_id']):
                    self.assertIs(roles._prove_session_absent(record, proc=self.proc), not holds)
                self.assertIs(coordinators._prove_coordinator_session_absent('/w/seat', SESSION, proc=self.proc), not holds)
                self.orca.panes[self.TAB] = self.tab
                self.orca.calls.clear()
                if holds:
                    self.refused('tab_process_alive')
                else:
                    self.assertEqual(self.close(), 'closed')

    def test_claudes_search_tool_is_no_holder_but_a_second_claude_beside_it_is(self):
        """Both are the same file and children of the same parent. Only the name they run under differs."""
        import om_coordinator_launch as coordinators

        program = self.proc.parent / 'claude/versions/2.1.357'
        program.parent.mkdir(parents=True)
        program.touch()
        self.process(200, cmdline=['ugrep', '-G', SESSION], exe=program)
        self.assertTrue(coordinators._prove_coordinator_session_absent('/w/seat', SESSION, proc=self.proc))
        second = self.process(201, cmdline=[str(program.parent.parent / 'claude'), '--resume', SESSION], exe=program)
        self.assertFalse(coordinators._prove_coordinator_session_absent('/w/seat', SESSION, proc=self.proc))
        self.refused('tab_process_alive')
        shutil.rmtree(second)
        self.assertEqual(self.close(), 'closed')

    def test_a_process_that_ends_while_it_is_read_is_gone_only_after_a_second_read(self):
        import om_coordinator_launch as coordinators

        real = roles.runs_provider

        def checks():
            yield 'coordinator', lambda: coordinators._prove_coordinator_session_absent('/w/seat', SESSION, proc=self.proc)
            yield 'close', lambda: self.close() == 'closed'

        for name, check in checks():
            for ends in (False, True):
                with self.subTest(name, ends=ends):
                    path, reads = self.process(200, cmdline=['claude', '--resume', SESSION]), []

                    def read(entry, **options):
                        reads.append(1)
                        if len(reads) > 1:
                            return real(entry, **options)
                        if ends:
                            shutil.rmtree(path)
                        raise FileNotFoundError(entry)

                    with patch.object(roles, 'runs_provider', side_effect=read):
                        if ends or name == 'coordinator':
                            self.assertIs(check(), ends)
                        else:
                            self.refused('tab_process_alive')
                    shutil.rmtree(path, ignore_errors=True)

    def test_an_unreadable_process_counts_as_alive(self):
        (self.process(200) / 'environ').unlink()
        self.assertEqual(self.refused('tab_process_unverified').outcome, 'waiting')

    def test_a_tab_that_is_just_starting_is_never_closed(self):
        """Its shell runs, or Orca starts it and only the list says so: `show` calls both tabs unverifiable."""
        self.process(200, cmdline=['-zsh'], environ=['ORCA_TERMINAL_HANDLE=' + self.TAB, 'ORCA_PANE_KEY=tab-seat:leaf-seat'])
        self.refused('tab_process_alive')
        self.proc = self.proc.with_name('later')
        self.proc.mkdir()
        lists = []

        def starting(_words):
            lists.append(1)
            if len(lists) == 3:       # after the process proof: no process and no PTY yet
                self.tab.update(verdict='unverifiable')

        self.orca.before['terminal', 'list'] = starting
        self.refused('terminal_list_incomplete')
        self.assertEqual(len(lists), 3)

    def starts_during(self, words, count):
        """Orca starts the tab while it answers the `count`th such read, and still says so only in its list."""
        seen = []

        def read(_words):
            seen.append(1)
            if len(seen) == count:
                self.tab.update(verdict='unverifiable')

        self.orca.before[words] = read

    def test_a_tab_that_starts_during_the_last_show_is_never_closed(self):
        self.starts_during(('terminal', 'show'), 2)
        self.refused('terminal_list_incomplete')

    def test_a_tab_that_starts_during_the_second_proof_of_the_live_seat_is_never_closed(self):
        live, proofs = self.live_seat(self.HOLDER), []

        def proved():
            proofs.append(1)
            if len(proofs) == 2:
                self.tab.update(verdict='unverifiable')
            return self.HOLDER

        self.refused('terminal_list_incomplete', live_seat=(live[0], proved))
        self.assertEqual(len(proofs), 2)

    def test_a_layout_that_changes_after_the_saved_panes_matched_closes_nothing(self):
        live, proofs = self.live_seat(self.HOLDER), []

        def proved():
            proofs.append(1)
            self.orca.revision += len(proofs) == 2
            return self.HOLDER

        self.refused('rebind_pane_changed', live_seat=(live[0], proved))

    def test_another_seat_that_is_starting_blocks_nothing_but_a_short_page_does(self):
        self.orca.panes[self.OTHER].update(verdict='unverifiable')
        rows = [dict(row) for row in self.orca.panes.values()]
        pane = next(row for row in rows if row['handle'] == self.TAB)

        def close():
            return roles.close_dead_tab(self.orca, pane, 'rt-1304', session=SESSION, proc=self.proc,
                                        effect_check=lambda: None)

        whole = self.orca.reply
        for fields in ({'truncated': True}, {'totalCount': 3}):
            with self.subTest(fields), patch.object(self.orca, 'reply', side_effect=lambda **result: whole(
                    **dict(result, **fields if 'terminals' in result else {}))):
                with self.assertRaises(roles.RoleProblem) as held:
                    close()
                self.assertEqual((held.exception.code, self.orca.closed()), ('terminal_list_incomplete', []))
        self.assertEqual(close(), 'closed')
        self.assertEqual(self.orca.closed(), [self.TAB])

    def wakes_at_the_close(self):
        def close(words):
            self.orca.panes.pop(self.TAB)
            self.process(400, cmdline=['/usr/bin/claude', '--resume', SESSION])
            return self.orca.reply(close={})

        self.orca.on_close = close

    def test_a_tab_that_wakes_at_the_close_is_found_after_it(self):
        self.wakes_at_the_close()
        with self.assertRaises(roles.RoleProblem) as held:
            self.close()
        self.assertEqual((held.exception.outcome, held.exception.code), ('waiting', 'tab_process_alive'))

    def test_a_second_process_of_a_live_seat_is_named_after_the_close(self):
        self.wakes_at_the_close()
        told = []
        with self.assertRaises(roles.RoleProblem) as held:
            self.close(live_seat=self.live_seat(self.HOLDER), closed=told.append)
        self.assertEqual((held.exception.code, told), ('conversation_runs_twice', [self.TAB]))
        self.assertIn('Process 400', held.exception.message)

    def test_a_tab_someone_opened_is_never_closed(self):
        shows = []

        def clicked(_words):
            shows.append(1)
            if len(shows) == 2:
                self.tab.update(connected=True, writable=True, ptyId='pty-1', incarnationId='inc-1')

        self.orca.before['terminal', 'show'] = clicked
        self.refused('rebind_pane_changed')
        woken = []
        shows.clear()
        asleep(self.tab)
        self.assertEqual(self.close(allow_woken=True, woken_out=woken), 'woken')
        self.assertEqual((self.orca.closed(), woken[0]['handle']), ([], self.TAB))

    def test_a_split_tab_is_never_closed(self):
        asleep(self.orca.pane('term_half', '/w/seat', tabId='tab-seat', leafId='leaf-2'))
        self.refused('rebind_pane_changed')

    def test_a_saved_pane_that_the_list_omits_keeps_the_tab_open(self):
        self.orca.saved['tab-seat'] = ['leaf-hidden']
        self.assertIn('another pane', self.refused('tab_saved_panes_unverified').message)
        self.orca.saved.clear()
        self.orca.revision = 8
        self.assertIn('topology revision', self.refused('tab_saved_panes_unverified').message)
        self.orca.revision = 7
        with patch.object(saved, '_as_owner', side_effect=ValueError('unreadable')):
            self.assertEqual(self.refused('tab_saved_panes_unverified').outcome, 'waiting')

    def live_seat(self, *processes):
        """The seat already runs its conversation in another pane; `processes` are its proofs, one per question."""
        self.orca.pane('term_live-seat', '/w/seat', tabId='tab-live', leafId='leaf-live')
        self.process(300, cmdline=['/usr/bin/claude', '--resume', SESSION], environ=['ORCA_TERMINAL_HANDLE=term_live-seat'])
        answers = list(processes)
        return 'term_live-seat', lambda: answers.pop(0) if len(answers) > 1 else answers[0]

    HOLDER = {'pid': 300, 'start_ticks': '12345'}

    def test_a_live_seat_loses_only_its_old_sleeping_tab(self):
        self.assertEqual(self.close(live_seat=self.live_seat(self.HOLDER)), 'closed')
        self.assertEqual((self.orca.closed(), sorted(self.orca.panes)), ([self.TAB], [self.OTHER, 'term_live-seat']))

    def test_a_second_holder_or_a_process_of_the_old_tab_keeps_it_open(self):
        live = self.live_seat(self.HOLDER)
        for name, facts in (('conversation', {'cmdline': ['/usr/bin/claude', '--resume', SESSION]}),
                            ('handle', {'environ': ['ORCA_TERMINAL_HANDLE=' + self.TAB]}),
                            ('pane key', {'environ': ['ORCA_PANE_KEY=tab-seat:leaf-seat']})):
            with self.subTest(name):
                path = self.process(301, **facts)
                self.refused('tab_process_alive', live_seat=live)
                shutil.rmtree(path)
        self.refused('tab_process_alive', live_seat=(live[0], lambda: dict(self.HOLDER, start_ticks='1')))

    def test_a_holder_that_dies_or_changes_between_the_proofs_closes_nothing(self):
        live = self.live_seat(self.HOLDER, dict(self.HOLDER, start_ticks='99'))
        self.refused('rebind_pane_changed', live_seat=live)

        def died(first=[True]):
            if first.pop() if first else False:
                return self.HOLDER
            raise roles.RoleProblem('held', 'rebind_process_unverified', 'It ended.')

        self.refused('rebind_process_unverified', live_seat=(live[0], died))
        self.orca.panes[live[0]].update(connected=False)
        self.refused('rebind_pane_changed', live_seat=(live[0], lambda: self.HOLDER))

    def test_a_refused_close_is_named(self):
        for answer in (lambda words: self.orca.refuse('terminal_close_refused'), lambda words: self.orca.reply(close={})):
            self.orca.on_close = answer
            with self.subTest(answer=answer), self.assertRaises(roles.RoleProblem):
                self.close()
            self.assertIn(self.TAB, self.orca.panes)


class SavedPaneProofTests(unittest.TestCase):
    """The proof before a tab close, read from a real saved-session database. It names leaves Orca's listing omits."""

    TERM = {'handle': 'term_1', 'tabId': 'tab_1', 'leafId': 'leaf_1', 'worktreeId': 'repo::/fixture/w1'}

    def setUp(self):
        profile = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'profiles' / 'local'
        profile.mkdir(parents=True)
        (profile / 'orca-data.json').write_text('{}')
        self.db = profile / 'profile-state.db'
        self.db.with_suffix('.db.authority').write_text('sqlite\n')
        self.enterContext(patch('om_orca.PROFILES', profile.parent))
        self.enterContext(patch('om_orca.PROFILE_INDEX', profile.parent / 'missing.json'))

    def save(self, root, *, hosts=None, revision=7):
        tabs = {'tabsByWorktree': {self.TERM['worktreeId']: [{'id': 'tab_1'}]}}
        session = dict(tabs, terminalTopologyRevisionByRepoId={'repo': revision},
                       terminalLayoutsByTabId={'tab_1': {'root': root}})
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                PRAGMA user_version = 3;
                CREATE TABLE IF NOT EXISTS profile_state_documents (domain TEXT PRIMARY KEY, payload TEXT,
                    domain_version INTEGER, revision INTEGER, content_hash TEXT);
                CREATE TABLE IF NOT EXISTS profile_state_document_parts_meta (domain TEXT PRIMARY KEY,
                    domain_version INTEGER, legacy_revision INTEGER, content_hash TEXT);
            """)
            for domain, doc in (('workspaceSession', session),
                                ('workspaceSessionsByHostId', {'other': tabs} if hosts else {})):
                payload = json.dumps(doc)
                db.execute('REPLACE INTO profile_state_documents VALUES (?, ?, 1, 1, ?)',
                           (domain, payload, hashlib.sha256(payload.encode()).hexdigest()))

    def problem(self, revision=7, **fields):
        try:
            return saved.saved_single_pane(saved.saved_panes(), {'topologyRevisions': {self.TERM['worktreeId']: revision}},
                                           dict(self.TERM, **fields))
        except (OSError, ValueError, sqlite3.Error) as error:
            return f'unavailable ({type(error).__name__})'

    def test_only_the_one_saved_pane_is_proved(self):
        def leaf(name):
            return {'type': 'leaf', 'leafId': name}

        def split(first, second):
            return {'type': 'split', 'direction': 'horizontal', 'first': first, 'second': second}

        self.save(leaf('leaf_1'))
        self.assertEqual(self.problem(), '')
        self.assertIn('another pane', self.problem(leafId='leaf_other'))
        self.assertIn('another pane', self.problem(tabId='tab_other'))
        for root in (split(leaf('leaf_1'), leaf('leaf_hidden')), split(split(leaf('a'), leaf('leaf_1')), leaf('b')),
                     leaf('leaf_other'), None):
            with self.subTest(root=root):
                self.save(root)
                self.assertIn('another pane', self.problem())

    def test_the_listing_must_have_the_saved_topology_revision(self):
        self.save({'type': 'leaf', 'leafId': 'leaf_1'})
        for revision in (8, None, True):
            self.assertIn('topology revision', self.problem(revision))

    def test_unproved_saved_session_is_never_a_proof(self):
        good = {'type': 'leaf', 'leafId': 'leaf_1'}
        for root in ({'type': 'split', 'first': good}, {'type': 'leaf'}, {'type': 'new-kind'}):
            with self.subTest(root=root):
                self.save(root)
                self.assertIn('unavailable', self.problem())
        self.save(good, hosts=True)     # The same tab is saved for another host too.
        self.assertIn('unavailable', self.problem())
        self.save(good)
        self.db.with_suffix('.db.authority').unlink()
        self.assertIn('unavailable', self.problem())
        self.db.unlink()
        self.assertIn('unavailable', self.problem())


class OneRouteTests(unittest.TestCase):
    """R1.1 and R3: a role comes back by one route, and no tab but its own is ever closed or used for it."""

    SEATS = (('director', None), ('lead', 'pod'))

    def bench(self, role, project):
        import om_orca_resume as resume
        import test_seat_recovery_663 as before

        base = before.CarriedStandingRoles1165Tests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.store, self.records = base.store, roles.RoleRecords(base.store)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.proc = pathlib.Path(temp.name)
        self.record = dict(before.director_record_1165(), **roles.placement(role, project))
        self.record.update(boot_id='0' * 8 + before.BOOT_1165[8:], terminal='term_old', orca_runtime=before.BOOT_1165,
                           pane_key='tab-seat:leaf-seat')
        self.records.change(role, project, lambda row: None, create=self.record)
        self.seat, self.started = (role, project or 'os'), []
        self.orca = SleepingOrca(base.registry, before.RUNTIME_1165)
        self.orca.run('run_dir', 'term_old', 1)
        self.own = asleep(self.orca.pane('term_new', self.record['worktree'], tabId='tab-seat', leafId='leaf-seat'))

        def start(*_args, **_options):
            self.started.append(self.orca.closed())
            return self.record

        proof = {'fenced': True, 'associated': True}
        for context in (patch.object(roles.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                        patch.object(saved, '_as_owner', side_effect=lambda what: self.orca.saved_profile(what)),
                        patch.object(roles, '_reconcile_process_observation', return_value=None),
                        patch.object(roles, '_retained_session_file', return_value=True),
                        patch.object(resume, 'check_no_restored_role_session'),
                        patch.object(roles, '_refresh_lead_sidebar', side_effect=lambda _adapter, result, **_: result),
                        patch.object(roles, '_launch_role', side_effect=start),
                        patch.object(roles, 'standing_role_readback', return_value=proof),
                        patch.object(roles, 'recovered_role_proof', side_effect=lambda *_a, **_k: dict(proof))):
            context.start()
            self.addCleanup(context.stop)

    def recover(self):
        out = roles.recover_standing_roles(self.store, self.orca, proc=self.proc, effect_check=lambda: None,
                                           fence_in_place=True, only=self.seat, start=START)
        return out['items'][0] if out['items'] else out

    def others(self, worktree):
        """The tabs that must stay open, each alone in its tab except the two split ones, whatever they are called."""
        def tab(name, **changes):
            return self.orca.pane('term_' + name, worktree, **dict(dict(
                tabId='tab-' + name, leafId='leaf-' + name, incarnationId='inc-' + name, ptyId='pty-' + name), **changes))

        return {
            'live tab': [tab('live')],
            'plain shell': [tab('shell', agentIdentity=None, title='zsh')],
            'sleeping plain shell': [asleep(tab('shell-asleep', title='zsh'))],
            'coordinator': [tab('coordinator', agentIdentity='antigravity', title='Coordinator │ neon/med')],
            'worker': [tab('worker', workerId='wrk_1', taskId='task_1')],
            'worker in a split': [tab('split', workerId='wrk_2'), asleep(tab('split-dead', tabId='tab-split'))],
            'live Analyst': [tab('analyst', title='Analyst │ opus/high')],
            'Background task': [asleep(tab('auxiliary', title='Task │ opus/med'))],
        }

    def test_no_tab_outside_the_seat_is_ever_closed(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                others = self.others('/w/elsewhere')
                starting = others['coordinator'][0]
                starting.update(incarnationId=None)  # Orca is still starting this one: the whole recovery waits for it.
                held = self.recover()
                self.assertEqual((held['status'], held['waiting'], self.orca.closed(), self.started), ('held', True, [], []))
                starting.update(incarnationId='inc-coordinator')
                item = self.recover()
                self.assertEqual((item['status'], item['code']), ('back', 'fenced_session_resumed'))
                self.assertEqual((self.orca.closed(), self.started), (['term_new'], [['term_new']]))
                self.assertEqual(set(self.orca.panes), {row['handle'] for rows in others.values() for row in rows})

    def test_a_role_whose_lost_start_was_cleared_comes_back_once(self):
        """R1.11: reconcile saves an exit proof for the closed tab. The next Orca start still brings the role back."""
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                proof = {'kind': 'terminal_close', 'binding': roles.runtime_binding(self.record)}
                self.records.change(role, project, lambda row: row.update(exit_proof=proof))
                item = self.recover()
                self.assertEqual((item['status'], item['code']), ('back', 'fenced_session_resumed'), item)
                self.assertEqual((self.orca.closed(), self.started), (['term_new'], [['term_new']]))

    def beside(self, role, project, *names):
        """The seat's bench with only these tabs beside its own, and the conversations Orca saved for them."""
        self.bench(role, project)
        everything = self.others(self.record['worktree'])
        for other in [row['handle'] for name, rows in everything.items() if name not in names for row in rows]:
            self.orca.panes.pop(other)
        rows = [row for name in names for row in everything[name]]
        self.orca.conversations.update({f"{row['tabId']}:{row['leafId']}": 'another-conversation' for row in rows
                                        if row.get('agentIdentity')})
        return {row['handle'] for row in rows}

    def test_a_seat_comes_back_beside_tabs_that_are_proved_not_its_own_and_leaves_them_alone(self):
        """j3w1 may open a shell in the Director's worktree: the Director still comes back, in a tab of its own."""
        kinds = ('live tab', 'plain shell', 'sleeping plain shell', 'coordinator', 'worker', 'worker in a split',
                 'live Analyst', 'Background task')
        for role, project in self.SEATS:
            for names in (*((kind,) for kind in kinds), ('sleeping plain shell', 'worker in a split'), kinds):
                with self.subTest(role=role, names=names):
                    others = self.beside(role, project, *names)
                    item = self.recover()
                    self.assertEqual((item['status'], item['code']), ('back', 'fenced_session_resumed'), item)
                    self.assertEqual((self.orca.closed(), self.started), (['term_new'], [['term_new']]))
                    self.assertEqual(set(self.orca.panes), others)
                    self.assertFalse([words for words in self.orca.calls if words[:2] == ('terminal', 'send')])

    def test_a_seat_without_a_tab_never_starts_inside_the_shell_beside_it(self):
        others = self.beside('director', None, 'plain shell')
        self.orca.panes.pop('term_new')
        self.assertEqual((self.recover()['status'], self.started, set(self.orca.panes)), ('back', [[]], others))
        self.assertFalse([words for words in self.orca.calls if words[:2] == ('terminal', 'send')])

    def test_the_checks_of_the_real_start_see_only_tabs_that_could_be_the_seats_own(self):
        """`_launch_role` refuses any second tab, any live pane and any saved agent session in the role's worktree."""
        for known in (True, False):
            with self.subTest(known=known):
                others = self.beside('director', None, 'live tab', 'plain shell', 'Background task')
                if not known:
                    self.orca.conversations.pop('tab-live:leaf-live')
                self.orca.panes.pop('term_new')
                worktree, answer = self.record['worktree'], self.orca.orca

                def orca(*words, **options):
                    if words[:2] == ('agent', 'list'):
                        return self.orca.reply(agents=[{'paneKey': 'tab-live:leaf-live', 'kind': 'terminal', 'state': 'working',
                                                        'hostId': 'local', 'orcaSessionId': 'orca-1'}], truncated=False,
                                               totalCount=1,
                                               hostScope={'hostIds': ['local'], 'omittedHostIds': []})
                    reply = answer(*words, **options)
                    if words[:2] == ('terminal', 'list'):
                        first, *rest = [{'tabId': row['tabId']} for row in reply['result']['terminals']]
                        reply['result']['visualLayouts'] = [{'worktreePath': worktree, 'root': {
                            'type': 'split', 'first': {'type': 'group', 'tabs': [first]},
                            'second': {'type': 'group', 'tabs': rest}}}]
                    return reply

                self.orca.orca = orca
                view, runtime = roles._RoleTabs(self.record).view(self.orca), self.orca.runtime
                seen = {'term_live'} - ({'term_live'} if known else set())
                rows, tabs = roles._role_tabs(view, runtime, worktree)
                self.assertEqual(({row['handle'] for row in rows}, tabs), (seen, {'tab-live'} if seen else set()))
                for name, call in (('session', lambda: SESSION_CHECK(view, worktree)), ('Run', lambda: roles._retained_run(
                        view, self.record, runtime=runtime, bring_back=True))):
                    if known:
                        call()
                    else:
                        self.assertRaises(roles.RoleProblem, call)
                self.assertEqual(len(answer('terminal', 'list')['result']['terminals']), len(others))

    def test_a_tab_that_opens_during_the_recovery_is_never_hidden(self):
        """The role's own new tab has no provider and no saved conversation for a moment, like a plain shell."""
        self.beside('director', None, 'plain shell')
        view = roles._RoleTabs(self.record).view(self.orca)
        listed = lambda: {row['handle'] for row in view.orca('terminal', 'list')['result']['terminals']}
        self.assertEqual(listed(), {'term_new'})
        self.orca.pane('term_started', self.record['worktree'], tabId='tab-started', leafId='leaf-started',
                       incarnationId='inc-started', ptyId='pty-started', agentIdentity=None, title='')
        self.assertEqual(listed(), {'term_new', 'term_started'})

    def test_a_tab_that_may_be_the_seats_own_is_named_before_anything_happens(self):
        for role, project in self.SEATS:
            title = 'Director │ opus/med' if role == 'director' else 'Lead │ pod · opus/med'
            for name, change in (('sleeping, with the title of the seat', {'title': title}),
                                 ('a shell with the title of the seat', {'title': title, 'agentIdentity': None}),
                                 ('a provider whose conversation Orca did not save', {})):
                with self.subTest(role=role, tab=name):
                    self.bench(role, project)
                    tab = self.orca.pane('term_unclear', self.record['worktree'], **dict(dict(
                        tabId='tab-unclear', leafId='leaf-unclear', incarnationId='inc-u', ptyId='pty-u'), **change))
                    if name.startswith('sleeping'):
                        asleep(tab)
                    held = self.recover()
                    self.assertEqual((held['status'], held['code'], self.orca.closed(), self.started),
                                     ('held', 'role_tab_unproved', [], []))
                    self.assertIn('term_unclear', held['message'])

    def test_a_pane_split_off_beside_the_seats_own_keeps_the_tab_open(self):
        self.bench('director', None)
        asleep(self.orca.pane('term_half', self.record['worktree'], tabId='tab-seat', leafId='leaf-half'))
        self.assertEqual((self.recover()['status'], self.orca.closed(), self.started), ('held', [], []))

    def test_an_outdated_pane_key_is_healed_by_the_conversation_orca_saved_for_the_pane(self):
        """Dec 24: four of five leads still named the pane from before their last model switch."""
        for conversation, code, closed in ((None, 'role_tab_unproved', []), ('own', 'fenced_session_resumed', ['term_new']),
                                           ('another-conversation', 'fenced_session_resumed', [])):
            with self.subTest(conversation=conversation):
                self.bench('lead', 'pod')
                self.own.update(title='Lead │ pod · opus/med')
                self.records.change('lead', 'pod', lambda row: row.update(pane_key='tab-gone:leaf-gone'))
                self.orca.conversations['tab-seat:leaf-seat'] = (
                    self.record['provider_session'] if conversation == 'own' else conversation)
                self.assertEqual((self.recover()['code'], self.orca.closed()), (code, closed))

    def test_unreadable_saved_panes_or_role_records_close_and_start_nothing(self):
        self.bench('lead', 'pod')
        self.records.change('lead', 'pod', lambda row: row.update(pane_key='tab-gone:leaf-gone'))
        with patch.object(saved, '_as_owner', side_effect=ValueError('unknown profile database version')):
            held = self.recover()
        self.assertEqual((held['code'], held['waiting']), ('tab_saved_panes_unverified', True))
        with patch.object(roles.RoleRecords, 'inspect_rows', return_value={'ok': False, 'rows': [], 'errors': ['unreadable']}):
            self.assertIs(self.recover()['ok'], False)
        self.assertEqual((self.orca.closed(), self.started), ([], []))

    def test_administration_that_stops_at_any_read_closes_and_starts_nothing_after_it(self):
        from om_admin import Refusal

        for role, project in self.SEATS:
            self.bench(role, project)
            self.recover()
            reads = len(self.orca.calls)
            for stop in range(1, reads):
                with self.subTest(role=role, stop=stop):
                    self.bench(role, project)
                    seen = []

                    def authority():
                        if len(self.orca.calls) >= stop:
                            seen.append(len(self.orca.calls))
                            raise Refusal('administration_stopped', 'Administration is stopped.')

                    out = roles.recover_standing_roles(self.store, self.orca, proc=self.proc, effect_check=authority,
                                                       fence_in_place=True, only=self.seat)
                    writes = [n for n, words in enumerate(self.orca.calls, 1) if words[:2] == ('terminal', 'close')]
                    if seen:
                        self.assertEqual((out['fenced'], self.started), ('administration_stopped', []))
                    self.assertTrue(all(n <= stop for n in writes), (stop, writes))

    def test_a_start_that_fails_after_the_close_stays_owed_and_the_next_pass_starts_it(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                launch, fails = roles._launch_role, [True]

                def start(*words, **options):
                    if fails.pop() if fails else False:
                        raise roles.RoleProblem('held', 'role_create_refused', 'Orca refused the new tab.')
                    return launch(*words, **options)

                with patch.object(roles, '_launch_role', start):
                    first = self.recover()
                    self.assertEqual((first['status'], first['code'], self.orca.closed(), self.started),
                                     ('held', 'role_create_refused', ['term_new'], []), first)
                    self.assertTrue(first['label'] and first['message'])
                    self.assertEqual((self.recover()['status'], self.orca.closed(), len(self.started)), ('back', ['term_new'], 1))

    def test_a_start_attempt_of_an_earlier_orca_or_boot_expires_once_its_process_is_gone(self):
        import test_seat_recovery_663 as before

        def process(environ=b'', ticks='42'):
            path = self.proc / '77'
            path.mkdir()
            (path / 'stat').write_text('77 (claude) S 1 2 3 4 5 ' + '0 ' * 13 + ticks)
            (path / 'cwd').symlink_to('/')
            (path / 'exe').touch()
            (path / 'cmdline').write_bytes(b'claude\0')
            (path / 'environ').write_bytes(environ + b'A=1\0')
            (path / 'fd').mkdir()

        old, named = before.BOOT_1165, dict(pid=77, start_ticks='42')
        for name, changes, alive, back in (
                ('exit done', dict(runtime=old, provider_process=named), None, True),
                ('its number was reused', dict(runtime=old, provider_process=named), dict(ticks='43'), True),
                ('still leaving', dict(runtime=old, provider_process=named), {}, False),
                ('launch gone', dict(runtime=old, stage='launching'), None, True),
                ('launch alive', dict(runtime=old, stage='launching'), dict(environ=b'ORCA_TERMINAL_HANDLE=term_mid\0'), False),
                ('earlier boot', dict(runtime=old, stage='launching', boot_id='0' * 8 + old[8:]), None, True),
                ('this Orca start', dict(provider_process=named), {}, False)):
            for role, project in self.SEATS:
                with self.subTest(name, role=role):
                    self.bench(role, project)
                    self.orca.panes.clear()
                    pending = dict(dict(kind='fence_in_place', stage='exiting', attempt='a' * 24, boot_id=roles.st.boot_id(),
                                        runtime=before.RUNTIME_1165, terminal='term_mid', incarnation='inc-mid', pty='pty-mid',
                                        pane_key='tab-mid:leaf-mid', status_nonce=self.record['status_nonce']), **changes)
                    self.records.change(role, project, lambda row: row.update(pending=pending))
                    if alive is not None:
                        process(**alive)
                    item = roles.recover_standing_roles(
                        self.store, self.orca, proc=self.proc, effect_check=lambda: None, fence_in_place=True,
                        only=self.seat)['items'][0]
                    self.assertEqual((item['status'], len(self.started)), ('back', 1) if back else ('held', 0), item)
                    kept = self.records.get(role, project).get('pending')
                    self.assertEqual(kept, None if back else pending)
                    self.assertTrue(back or item['waiting'], item)      # The sweep looks again once that process is gone.

    def whole_pass(self, **options):
        """The service's own pass over this seat, which finds Orca's current runtime by itself."""
        import om_coordinator_launch as cl
        import om_orca_resume as resume

        real, idle = roles.recover_standing_roles, {'ok': True, 'state': 'ran', 'items': [], 'errors': []}
        with tempfile.TemporaryDirectory() as manifests, \
                patch.object(roles, 'recover_standing_roles', lambda *a, **k: real(*a, **k, proc=self.proc)), \
                patch.object(cl, 'relink_restored_analysts', return_value=dict(idle)), \
                patch('om_coordinator_launch.recover_restored_coordinators', return_value=dict(idle)):
            return resume.resume_boot_owed(self.store, native=self.orca, manifest_root=manifests, use_management_lock=False,
                                           start=START, **options)

    def test_the_whole_pass_frees_an_old_start_attempt_of_the_director_and_of_a_lead(self):
        import test_seat_recovery_663 as before

        for name, boot in (('earlier Orca start', None), ('earlier boot', '0' * 8 + before.BOOT_1165[8:])):
            for retry in (False, True):
                for role, project in self.SEATS:
                    with self.subTest(name, role=role, retry=retry):
                        self.bench(role, project)
                        self.orca.panes.clear()
                        pending = dict(kind='fence_in_place', stage='launching', attempt='a' * 24,
                                       boot_id=boot or roles.st.boot_id(), runtime=before.BOOT_1165, terminal='term_mid',
                                       incarnation='inc-mid', pty='pty-mid', pane_key='tab-mid:leaf-mid',
                                       status_nonce=self.record['status_nonce'])
                        self.records.change(role, project, lambda row: row.update(pending=pending))
                        out = self.whole_pass(retry=retry)
                        self.assertEqual((len(self.started), out['owed'], self.records.get(role, project).get('pending')),
                                         (1, [], None), out)

    def test_a_seat_that_waits_again_after_its_old_attempt_ended_still_comes_back(self):
        """Three passes in a row: the attempt's process lives, then its old tab is still held, then both are gone."""
        import test_seat_recovery_663 as before

        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                pending = dict(kind='fence_in_place', stage='launching', attempt='a' * 24, boot_id=roles.st.boot_id(),
                               runtime=before.BOOT_1165, terminal='term_mid', incarnation='inc-mid', pty='pty-mid',
                               pane_key='tab-mid:leaf-mid', status_nonce=self.record['status_nonce'])
                self.records.change(role, project, lambda row: row.update(pending=pending))
                path = _fake_proc(self.proc, 77, uid=os.getuid(), cmdline=['claude'])
                (path / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_mid\0')
                for name, target in (('cwd', '/'), ('exe', '/usr/bin/true')):
                    (path / name).symlink_to(target)
                first = self.whole_pass()
                self.assertEqual([row['code'] for row in first['owed']], ['rebind_attempt_changed'], first)
                shutil.rmtree(path)
                held = roles.RoleProblem('waiting', 'tab_process_alive', 'A process still has it.')
                with patch.object(roles, 'close_dead_tab', side_effect=held):
                    second = self.whole_pass(retry=True)
                self.assertEqual([row['code'] for row in second['owed']], ['tab_process_alive'], second)
                self.assertIsNone(self.records.get(role, project).get('pending'))
                for held in (first, second):
                    self.assertTrue(restart._pass_result(START, held, None)[0]['again'], held)
                third = self.whole_pass(retry=True)
                self.assertEqual((third['owed'], len(self.started)), ([], 1), third)

    def test_an_unexpected_error_of_one_role_is_held_and_named_and_the_pass_goes_on(self):
        self.bench('lead', 'pod')
        with patch.object(roles, '_reconcile_reopened', side_effect=KeyError('odd')):
            out = self.whole_pass()
        self.assertEqual([row['code'] for row in out['owed']], ['role_recovery_error'], out)
        self.assertIn('KeyError', out['owed'][0]['message'])
        self.assertEqual(out['coordinators']['state'], 'ran')

    def test_mail_that_waited_brings_one_mail_to_the_roles_own_run(self):
        for role, project in self.SEATS:
            for waiting in ([], [{'id': 'msg_0'}]):
                with self.subTest(role=role, waiting=len(waiting)):
                    self.bench(role, project)
                    self.orca.before.update({
                        ('orchestration', 'check'): lambda _, waiting=waiting: self.orca.reply(messages=waiting),
                        ('orchestration', 'send'): lambda _: self.orca.reply(message={'id': 'msg_1'})})
                    item = self.recover()
                    self.assertEqual(item['status'], 'back', item)
                    sent = [words[words.index('--to') + 1] for words in self.orca.calls
                            if words[:2] == ('orchestration', 'send')]
                    self.assertEqual((sent, item.get('message')), (['run:' + self.record['run']], None))
                    if not waiting:
                        with patch.object(roles, '_reconcile_reopened',
                                          return_value={'ok': True, 'code': 'reconciled_live', 'record': self.record}):
                            again = self.recover()
                        self.assertEqual(again['status'], 'back', again)
                        sent_after = [words[words.index('--to') + 1] for words in self.orca.calls
                                      if words[:2] == ('orchestration', 'send')]
                        self.assertEqual(sent_after, sent)

    def test_an_unproved_close_starts_nothing(self):
        def stays(_words):
            return self.orca.reply(close={})

        def unread(_words):
            self.orca.before['terminal', 'list'] = lambda _: self.orca.refuse('timeout')
            return self.orca.reply(close={})

        def short(_words):
            self.orca.before['terminal', 'list'] = lambda _: self.orca.reply(
                terminals=[], totalCount=1, truncated=True, hostScope={'hostIds': ['local'], 'omittedHostIds': []})
            return self.orca.reply(close={})

        for name, answer in (('still listed', stays), ('no answer', unread), ('short page', short)):
            with self.subTest(name):
                self.bench('director', None)
                self.orca.on_close = answer
                self.assertEqual((self.recover()['status'], self.started), ('held', []))
                self.assertEqual(self.orca.closed(), ['term_new'])

    def test_an_unknown_connection_state_closes_and_starts_nothing(self):
        for unknown in (None, 'maybe'):
            with self.subTest(unknown=unknown):
                self.bench('director', None)
                self.own.update(connected=unknown)
                held = self.recover()
                self.assertEqual((held['code'], self.orca.closed(), self.started), ('terminal_list_incomplete', [], []))

    def test_a_conversation_that_still_runs_is_never_started_twice(self):
        for role, project in self.SEATS:
            for twin in (False, True):
                with self.subTest(role=role, twin=twin):
                    self.bench(role, project)
                    session = self.record['provider_session']
                    if twin:  # Orca opened a second tab for the same conversation, and that one runs.
                        self.orca.pane('term_twin', self.record['worktree'], tabId='tab-twin', leafId='leaf-twin')
                        self.orca.conversations['tab-twin:leaf-twin'] = session
                    path = _fake_proc(self.proc, 200, uid=os.getuid(), cmdline=['claude', '--resume', session])
                    (path / 'environ').write_bytes(b'HOME=/w\0')
                    (path / 'cwd').symlink_to('/w')
                    (path / 'exe').symlink_to('/usr/bin/true')
                    held = self.recover()
                    self.assertEqual((held['status'], held['code'], held['waiting']), ('held', 'tab_process_alive', True))
                    self.assertEqual((self.orca.closed(), self.started), ([], []))

    def test_a_seat_without_its_settings_that_is_working_waits_untouched(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                self.own.update(connected=True, writable=True, verdict='live', incarnationId='inc-2', ptyId='pty-2',
                                agentIdentity='claude')
                argv = ['claude', '--resume', self.record['provider_session']]
                with patch.object(roles, '_fence_pane', return_value=dict(self.own)), \
                        patch.object(roles, '_reopened_provider', return_value=({'pid': 1, 'start_ticks': '1'}, argv)), \
                        patch.object(roles, 'require_exit_session'), patch.object(roles, '_pane_turn_idle', return_value=False):
                    held = self.recover()
                self.assertEqual((held['code'], held['waiting']), ('seat_mid_turn', True))
                self.assertEqual((self.orca.closed(), self.started), ([], []))
                self.assertFalse([words for words in self.orca.calls if words[:2] == ('terminal', 'send')])


class RecoveryPassTests(unittest.TestCase):
    """R1.9 and R4: one pass over the saved roles, for the service and for the hand command."""

    def setUp(self):
        import test_seat_recovery_663 as before

        self.before = before
        self.base = before.CarriedStandingRoles1165Tests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def lead(self, project):
        records = roles.RoleRecords(self.base.store)
        records.change('lead', project, lambda row: None,
                       create=dict(self.before.director_record_1165(), **roles.placement('lead', project)))

    def recovered(self, desk, **options):
        """The roles a pass sends through the one route, in order, and how many of them ran at the same time."""
        asked, running, most = [], [], []

        def recover(_store, _adapter, *, only, **_options):
            running.append(only)
            most.append(len(running))
            asked.append(only)
            running.pop()
            return {'items': [dict(role=only[0], project=only[1], status='held', code='seat_mid_turn', waiting=True)]}

        with patch.object(roles, 'recover_standing_roles', side_effect=recover):
            self.base.run_desk(desk, **options)
        return asked, max(most, default=0)

    def test_the_director_comes_first_then_the_leads_one_by_one_and_one_failure_stops_none(self):
        desk = self.base.desk()
        self.lead('pod')
        self.lead('os')
        asked, at_once = self.recovered(desk, start=START)
        self.assertEqual(asked[0], ('director', 'os'))
        self.assertEqual((sorted(asked[1:]), at_once), ([('lead', 'os'), ('lead', 'pod')], 1))

    def full_pass(self, analysts, coordinators, **options):
        """One pass whose Analyst and coordinator steps are these functions."""
        import om_coordinator_launch as cl

        def role(_store, _adapter, *, only, **_options):
            return {'items': [dict(role=only[0], project=only[1], status='back', code='already_live', fenced=True,
                                   associated=True)]}

        desk = self.base.desk()
        with patch.object(roles, 'recover_standing_roles', side_effect=role), \
                patch.object(cl, 'relink_restored_analysts', side_effect=analysts), \
                patch('om_coordinator_launch.recover_restored_coordinators', side_effect=coordinators):
            return self.base.run_desk(desk, start=START, **options)

    def test_coordinators_come_back_beside_the_analysts_after_the_roles(self):
        both = threading.Barrier(2)

        def analysts(**_options):
            both.wait(timeout=5)        # Passes only while the coordinators run too.
            return {'ok': True, 'items': [], 'errors': []}

        def coordinators(*_args, **_options):
            both.wait(timeout=5)
            return {'ok': True, 'state': 'ran', 'items': [], 'errors': []}

        out = self.full_pass(analysts, coordinators)
        self.assertEqual((out['status'], out['coordinators']['state']), ('completed', 'ran'), out)

    def test_no_pass_sends_a_message_of_its_own(self):
        for options in ({}, {'retry': True}):
            self.recovered(self.base.desk(), start=START, **options)
            self.base.notice.assert_not_called()
    def test_what_a_pass_began_with_reaches_the_next_one_whatever_ends_it(self):
        """A pass that saves no result of its own, or an empty one, must not forget which seat's tab it closed."""
        incomplete = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete', 'detail': 'busy'}]}
        whole, seen = {'ok': True, 'items': [], 'errors': []}, []

        def first(_native, *, note_begun, **_options):
            note_begun('run_waiting')
            raise OSError('Orca went away.')

        def later(_native, *, begun, note_begun, **_options):
            seen.append(set(begun))
            if seen[1:]:
                note_begun('run_waiting', back=True)
            return {'ok': False, 'state': 'failed', 'items': [], 'errors': ['worktree_inventory_unavailable']}

        self.full_pass(lambda **_options: incomplete, first)
        for _ in range(3):
            self.full_pass(lambda **_options: whole, later, retry=True)
        self.assertEqual(seen, [{'run_waiting'}, {'run_waiting'}, set()])

    def test_two_starts_at_the_same_second_bring_each_seat_back_once(self):
        """PoD#3: the service and a second start share the management lock, so the later one touches no seat."""
        import om_core
        import om_orca_update

        desk, asked, second = self.base.desk(), [], []
        path = str(pathlib.Path(self.base.store.root) / 'management.lock')
        run = lambda: self.base.resume.resume_boot_owed(
            self.base.store, native=types.SimpleNamespace(orca=desk.orca, call=lambda *_a, **_k: (0, b'{"ok": true, "results": []}', b'')),
            manifest_root=self.base.manifests, start=START)

        def recover(_store, _adapter, *, only, **_options):
            asked.append(only)
            if not second:
                second.append(None)
                second[0] = run()
            return {'items': [dict(role=only[0], project=only[1], status='back', code='already_live', fenced=True,
                                   associated=True)]}

        with patch.object(om_orca_update, 'management', lambda: om_core.lock(path, timeout=0)), \
                patch.object(roles, 'recover_standing_roles', side_effect=recover):
            first = run()
        self.assertEqual((second[0]['status'], second[0]['reason']), ('busy', 'management_lock_busy'))
        self.assertEqual((first['status'], asked), ('completed', [('director', 'os')]))

    def test_an_analyst_step_that_fails_or_waits_never_costs_the_coordinators(self):
        item = {'label': 'coordinator x/issue-1', 'objective': 'issue-1', 'status': 'back', 'code': 'fenced_in_place',
                'fenced': True, 'associated': True, 'handle': 'term_c-1'}
        ran = {'ok': True, 'state': 'ran', 'items': [item], 'errors': []}
        starting = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete', 'detail': 'A tab starts.'}]}
        for name, analysts in (('starting', lambda **_o: starting), ('broken', Mock(side_effect=OSError('gone')))):
            with self.subTest(name):
                self.setUp()
                out = self.full_pass(analysts, lambda *_a, **_o: ran)
                self.assertEqual(out['coordinators']['items'], [item], out)

    def test_every_settled_seat_is_told_at_once_with_its_seconds(self):
        told = []

        def analysts(*, on_item, **_options):
            on_item({'label': 'analyst x/y', 'status': 'back', 'code': 'already_live', 'seconds': 2.0})
            return {'ok': True, 'items': [], 'errors': []}

        def coordinators(*_args, on_item, **_options):
            on_item({'label': 'coordinator x/issue-1', 'status': 'held', 'code': 'seat_mid_turn', 'seconds': 3.0})
            return {'ok': True, 'state': 'ran', 'items': [], 'errors': []}

        self.full_pass(analysts, coordinators, on_item=told.append)
        self.assertEqual(sorted((item['label'], item['status']) for item in told), [
            ('Director', 'back'), ('analyst x/y', 'back'), ('coordinator x/issue-1', 'held')])
        self.assertTrue(all(isinstance(item['seconds'], float) for item in told))

    def test_a_second_orca_start_of_one_boot_looks_at_every_role_again_without_any_analyst(self):
        """On 5.0.578 the receipt was per boot, so this answered `noop`."""
        desk = self.base.desk()
        self.base.state['boot_resume'] = {'boot_id': self.before.BOOT_1165, 'start': START, 'completed': True,
                                          'pending_full_recovery': False, 'resumed': [], 'owed': []}
        self.assertEqual(self.recovered(desk, start=START)[0], [])
        self.assertEqual(self.recovered(desk, start=LATER_START)[0], [('director', 'os')])

    def test_an_old_window_record_stops_no_recovery(self):
        desk = self.base.desk()
        self.base.sealed('term_dir-old')
        with patch.object(self.base.resume, 'manifest_binding_state', return_value='bound'):
            self.assertEqual(self.recovered(desk, start=START)[0], [('director', 'os')])

    def test_a_pass_over_live_seats_writes_closes_and_starts_nothing(self):
        """The hand command may be run at any time, also while everything works."""
        for options in ({'start': START}, {'retry': True}):
            with self.subTest(options):
                self.setUp()
                desk = self.base.desk(self.before.DIRECTOR_HANDLE_1165)
                desk.runs['run_dir']['consumer_generation'] = 1
                self.base.registry.register('run_dir', self.before.DIRECTOR_HANDLE_1165)
                others = OneRouteTests.others(types.SimpleNamespace(orca=desk), '/w/elsewhere')
                writes, answer = [], desk.orca

                def orca(*words, write=False, **rest):
                    if write:
                        writes.append(words)
                    return answer(*words, write=write, **rest)

                desk.orca = orca
                seat = lambda: {key: roles.RoleRecords(self.base.store).get('director').get(key) for key in (
                    'state', 'terminal', 'incarnation', 'pane_key', 'run', 'run_generation', 'provider_session',
                    'status_nonce', 'effective_route', 'pending')}
                before = seat()
                with patch.object(roles, '_launch_role') as start:
                    out = self.base.run_desk(desk, **options)
                self.assertEqual([row['role'] for row in out['resumed']], ['director'], out['owed'])
                self.assertEqual((writes, out['owed']), ([], []))
                start.assert_not_called()
                self.assertEqual(seat(), before)  # Only what the pass saw of its live process is saved beside it.
                self.assertEqual(len(desk.panes), 1 + sum(len(rows) for rows in others.values()))


if __name__ == '__main__':
    unittest.main()
