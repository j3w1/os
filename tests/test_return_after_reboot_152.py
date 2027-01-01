"""#152 (Returned agents wait for a nudge after a reboot): regression tests. Mocked: no live Orca."""
import support  # noqa: F401

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import om_admin_store as st  # noqa: E402
import om_coordinator_launch as coord  # noqa: E402
import om_orca  # noqa: E402
import om_orca_restart as restart  # noqa: E402
import om_orca_resume as resume  # noqa: E402
import om_orca_status_prune as saved  # noqa: E402
import om_roles_thin as roles  # noqa: E402
import om_seat_report  # noqa: E402
from test_codex_gemini_analysts_1305 import FreshAnalystDesk, GEMINI_ROUTE  # noqa: E402
from test_coordinator_recovery_1166 import _fake_proc  # noqa: E402
from test_restart_replays_1304 import sleep_as_orca_said  # noqa: E402
from test_seat_report import ANALYST_ROOT, CoordinatorRegistry, OrcaRuns, RT1  # noqa: E402
from test_seats_return_1304 import LATER_START, START, ServiceCase, outcome, seat  # noqa: E402


class DirectorMailAndWakeTests(ServiceCase):
    """c1 & c2: recovery mails the Director once with --type handoff; wake_waiting_mail wakes returned seats once."""

    def test_recovery_mails_director_once_with_back_and_held_seats(self):
        sent = []
        roles.RoleRecords(self.store).change(
            'director', 'os', lambda _r: None,
            create={'role': 'director', 'project': 'os', 'state': 'running', 'run': 'run_dir'},
        )

        class _FakeNative:
            def __init__(self, *_a, **_kw):
                pass

            def orca(self, *words, write=False, **kw):
                sent.append(words)
                return {'ok': True, 'result': {'message': {'id': 'msg_1'}}}

        director = {'role': 'director', 'project': 'os', 'code': 'fenced_session_resumed', 'terminal': 'term_dir',
                    'run': 'run_dir', 'fenced': True, 'associated': True, 'seconds': 2}
        held = {'label': 'coordinator os/issue-152', 'status': 'held', 'code': 'coordinator_session_unproved',
                'message': 'No saved session.', 'seconds': 0}
        first = {'status': 'completed', 'resumed': [director], 'owed': [],
                 'analysts': {'ok': True, 'items': [], 'errors': []},
                 'coordinators': {'ok': False, 'items': [held], 'errors': []}}
        # Real _mail_director_change with a stand-in Orca Native proves the full path + --type handoff.
        with patch('om_admin_fam_pod.Native', _FakeNative):
            self.assertFalse(self.serve(first))
            self.assertEqual(len(sent), 1)
            self.assertIn('--type', sent[0])
            self.assertEqual(sent[0][sent[0].index('--type') + 1], 'handoff')
            body = sent[0][sent[0].index('--body') + 1]
            self.assertIn('Director', body)
            self.assertIn('coordinator os/issue-152', body)
            self.assertIn('coordinator_session_unproved', body)
            # A second pass with no change sends no second Director mail.
            self.assertFalse(self.serve(first))
            self.assertEqual(len(sent), 1)

    def test_director_not_mailed_prematurely_when_director_held_and_recovery_still_waiting(self):
        mails = []
        waiting_dir = {'role': 'director', 'project': 'os', 'code': 'rebind_process_unverified',
                       'message': 'Still starting.', 'seconds': 1}
        still_waiting = {'status': 'waiting', 'resumed': [], 'owed': [waiting_dir],
                         'waiting_seats': [{'role': 'director', 'project': 'os'}],
                         'analysts': {'ok': True, 'items': [], 'errors': []},
                         'coordinators': {'ok': True, 'items': [], 'errors': []}}
        with patch.object(restart, '_mail_director_change',
                          side_effect=lambda store, subj, body, rk: (mails.append((subj, body, rk)), True)[1]):
            self.assertFalse(self.serve(still_waiting))
        self.assertEqual(mails, [])

    def test_mail_director_change_sends_handoff_to_wake_director(self):
        sent = []
        roles.RoleRecords(self.store).change(
            'director', 'os', lambda _r: None,
            create={'role': 'director', 'project': 'os', 'state': 'running', 'run': 'run_dir'},
        )

        class _FakeNative:
            def __init__(self, *_a, **_kw):
                pass

            def orca(self, *words, write=False, **kw):
                sent.append(words)
                return {'ok': True, 'result': {'message': {'id': 'msg_1'}}}

        with patch('om_admin_fam_pod.Native', _FakeNative):
            self.assertTrue(restart._mail_director_change(self.store, 'Done', 'All back.', 'rk-1'))
        self.assertEqual(len(sent), 1)
        self.assertIn('--type', sent[0])
        self.assertEqual(sent[0][sent[0].index('--type') + 1], 'handoff')


class WakeMailTests(unittest.TestCase):
    """c2, Comment 1 (idle seat without mail), and surviving-process age guard."""

    def setUp(self):
        self.desk = OrcaRuns(None, RT1)
        self.mail = []
        self.desk.before['orchestration', 'check'] = lambda _w: self.desk.reply(messages=list(self.mail))
        self.desk.before['orchestration', 'send'] = lambda _w: self.desk.reply(message={'id': 'msg_1'})

    def _sends(self):
        return [words for words in self.desk.calls if words[:2] == ('orchestration', 'send')]

    def test_wake_waiting_mail_sends_handoff_for_waiting_mail(self):
        self.mail = [{'id': 'msg_0'}]
        self.assertEqual(roles.wake_waiting_mail(self.desk, 'run_dir', 'term_new', RT1), '')
        sent = self._sends()
        self.assertEqual(len(sent), 1)
        self.assertIn('--type', sent[0])
        self.assertEqual(sent[0][sent[0].index('--type') + 1], 'handoff')

    def test_returned_seat_without_mail_gets_one_handoff_and_second_pass_sends_none(self):
        self.mail = []
        self.assertEqual(roles.wake_waiting_mail(self.desk, 'run_dir', 'term_new', RT1, always=True), '')
        sent = self._sends()
        self.assertEqual(len(sent), 1)
        self.assertIn('--type', sent[0])
        self.assertEqual(sent[0][sent[0].index('--type') + 1], 'handoff')
        # Second pass sees the seat already live (always=False) with no unread mail: sends none.
        self.assertEqual(roles.wake_waiting_mail(self.desk, 'run_dir', 'term_new', RT1, always=False), '')
        self.assertEqual(len(self._sends()), 1)

    def test_seat_with_process_older_than_orca_start_gets_no_wake_mail(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            _fake_proc(proc, 500, uid=os.getuid(), cmdline=['orca-serve'], start_ticks=5000)
            _fake_proc(proc, 100, uid=os.getuid(), cmdline=['claude'], start_ticks=1000)
            _fake_proc(proc, 600, uid=os.getuid(), cmdline=['claude'], start_ticks=6000)
            fake_service = lambda: {'ActiveState': 'active', 'MainPID': '500'}
            self.mail = [{'id': 'msg_wait'}]
            # Older live process (1000 < 5000) survived an Orca update: no wake mail.
            self.assertEqual(
                roles.wake_waiting_mail(self.desk, 'run_dir', 'term_old', RT1, always=False,
                                        process={'pid': 100, 'start_ticks': '1000'}, proc=proc, service=fake_service),
                '',
            )
            self.assertEqual(self._sends(), [])
            # Newer live process (6000 > 5000) started after Orca: gets wake mail.
            self.assertEqual(
                roles.wake_waiting_mail(self.desk, 'run_dir', 'term_new', RT1, always=False,
                                        process={'pid': 600, 'start_ticks': '6000'}, proc=proc, service=fake_service),
                '',
            )
            self.assertEqual(len(self._sends()), 1)
            # Unreadable Orca/process age fails open: the seat IS woken.
            self.assertEqual(
                roles.wake_waiting_mail(self.desk, 'run_dir', 'term_unknown', RT1, always=False,
                                        process={'pid': 100, 'start_ticks': '1000'}, proc=proc, service=lambda: {}),
                '',
            )
            self.assertEqual(len(self._sends()), 2)


class RoleTabTitleTests(unittest.TestCase):
    """c3: empty shell titled like the folder no longer holds Analyst, Lead, or Director; real prefix still holds."""

    def _row(self, handle, title, *, worktree='/w/seat', ws='ws-1'):
        return {'handle': handle, 'worktreePath': worktree, 'worktreeId': ws, 'tabId': 'tab-' + handle,
                'leafId': 'leaf-' + handle, 'connected': False, 'agentIdentity': None, 'title': title}

    def test_empty_shell_titled_like_folder_is_foreign_for_analyst_lead_and_director(self):
        cases = (
            ('analyst', ('ce-dev-analysts', 'os-analyst', 'analyst')),
            ('lead', ('om-lead', 'orca-lead', 'lead')),
            ('director', ('director', 'os-director', '★ Director')),
        )
        with patch.object(saved, 'owner_saved_panes', return_value={'conversations': {}}):
            for role, titles in cases:
                for title in titles:
                    with self.subTest(role=role, title=title):
                        row = self._row('term_shell', title)
                        tabs = roles._RoleTabs({'role': role, 'worktree': '/w/seat', 'workspace_id': 'ws-1',
                                                'terminal': 'term_own', 'pane_key': 'tab-own:leaf-own'})
                        self.assertEqual([r['handle'] for r in tabs.others([row])], ['term_shell'])
                        tabs.require_known([row])  # must not raise role_tab_unproved

    def test_unproved_tab_beginning_with_real_seat_title_still_holds(self):
        cases = (
            ('analyst', 'Analyst │ neon/high'),
            ('lead', 'Lead │ os · opus/med'),
            ('director', 'Director │ opus/med'),
        )
        with patch.object(saved, 'owner_saved_panes', return_value={'conversations': {}}):
            for role, title in cases:
                with self.subTest(role=role, title=title):
                    row = self._row('term_unclear', title)
                    tabs = roles._RoleTabs({'role': role, 'worktree': '/w/seat', 'workspace_id': 'ws-1',
                                            'terminal': 'term_own', 'pane_key': 'tab-own:leaf-own'})
                    with self.assertRaises(roles.RoleProblem) as held:
                        tabs.require_known([row])
                    self.assertEqual(held.exception.code, 'role_tab_unproved')


class GeminiAnalystWithEmptyShellTests(FreshAnalystDesk):
    """c3 & c4: Gemini Analyst starts fresh beside an empty folder-named shell without holding."""

    def test_gemini_analyst_starts_fresh_beside_empty_folder_named_shell(self):
        self.set_seat(GEMINI_ROUTE)
        sleep_as_orca_said(self.desk, 'term_lab')
        shell = self.desk.pane('term_spare', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], tabId='tab-spare',
                               leafId='leaf-spare', incarnationId='inc-spare', ptyId='pty-spare',
                               title='ce-dev-analysts', agentIdentity=None)
        sleep_as_orca_said(self.desk, shell['handle'])
        out = self.base.recover()
        self.assertTrue(out['ok'], out)
        item = out['items'][0]
        self.assertFresh(item)
        self.assertIn(shell['handle'], self.desk.panes)


class LateMailboxTests(unittest.TestCase):
    """Comment 1 (Late mailbox): with three missing seats, each is joined to its Run as soon as it answers, Director first."""

    def test_three_missing_seats_first_joined_as_soon_as_it_answers(self):
        events = []

        class _LaunchOrca(OrcaRuns):
            def __init__(self, registry):
                super().__init__(registry, RT1)
                self.ready = set()
                self.counter = 0

            def orca(self, *words, write=False, **options):
                if words[:2] == ('terminal', 'create'):
                    self.counter += 1
                    wt = words[words.index('--worktree') + 1].removeprefix('path:')
                    handle = f'term_new-{self.counter}'
                    events.append(('create', wt, handle))
                    pane = self.pane(handle, wt, tabId=f'tab-new-{self.counter}', leafId=f'leaf-new-{self.counter}',
                                     incarnationId=f'inc-new-{self.counter}', ptyId=f'pty-new-{self.counter}',
                                     agentIdentity=None)
                    return self.reply(terminal=pane)
                if words[:2] == ('terminal', 'wait'):
                    handle = words[words.index('--terminal') + 1]
                    events.append(('wait', handle))
                    self.ready.add(handle)
                    if handle in self.panes:
                        self.panes[handle]['agentIdentity'] = 'claude'
                    return self.reply(wait={'condition': 'tui-idle', 'satisfied': True})
                if words[:2] == ('orchestration', 'run-use'):
                    rid = words[words.index('--id') + 1]
                    handle = words[words.index('--from') + 1]
                    events.append(('run-use', rid, handle))
                reply = super().orca(*words, write=write, **options)
                if words[:2] == ('terminal', 'list') and reply.get('ok') and '--include-visual-layouts' in words:
                    reply['result']['visualLayouts'] = [
                        {'worktreePath': row['worktreePath'],
                         'root': {'type': 'group', 'tabs': [{'tabId': row['tabId']}]}}
                        for row in reply['result'].get('terminals') or ()
                    ]
                return reply

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            proc.mkdir()
            store = st.Store(base / 'admin', anchor=base / 'anchor')
            store.init()
            registry = CoordinatorRegistry(base)
            orca = _LaunchOrca(registry)
            records = roles.RoleRecords(store)
            seats = (
                ('director', 'os', '/w/dir', 'run_dir', '11111111-1111-1111-1111-111111111111'),
                ('lead', 'os', '/w/os', 'run_os', '22222222-2222-2222-2222-222222222222'),
                ('lead', 'pod', '/w/pod', 'run_pod', '33333333-3333-3333-3333-333333333333'),
            )
            places = {}
            for role, proj, wt, rid, sess in seats:
                places[(role, proj)] = {'role': role, 'project': proj, 'worktree': wt, 'branch': f'orca/{proj}'}
                old_handle = f'term_old-{proj}-{role}'
                orca.run(rid, holder=old_handle, generation=1)
                registry.register(rid, old_handle)
                records.change(role, proj, lambda _r: None, create={
                    'role': role, 'project': proj, 'state': 'running', 'host': 'local', 'worktree': wt,
                    'branch': f'orca/{proj}', 'terminal': old_handle, 'incarnation': f'inc-old-{rid}',
                    'pane_key': f'tab-old-{rid}:leaf-old-{rid}', 'orca_runtime': 'rt-prev',
                    'boot_id': '00000000-0000-0000-0000-000000000001', 'run': rid, 'run_generation': 1,
                    'provider_session': sess, 'status_nonce': 'a' * 32,
                    'requested_route': {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'},
                    'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'},
                })

            def fake_provider(adapter, runtime, existing, draft, route, **_kw):
                handle = draft['terminal']
                if handle not in orca.ready:
                    raise roles._rebind_hold('process_unverified', 'Provider has not answered yet.')
                pane = {key: orca.panes[handle][key] for key in roles._REBIND_PANE_KEYS}
                return pane, 'inst', {'pid': 900, 'start_ticks': '900'}

            with (registry.reader(),
                  patch.object(roles.st, 'boot_id', return_value='00000000-0000-0000-0000-000000000002'),
                  patch.object(roles, 'placement', side_effect=lambda r, p=None: places[(r, p or 'os')]),
                  patch.object(roles, '_director_branch_problem', return_value=None),
                  patch.object(roles, '_reconcile_process_observation', return_value=None),
                  patch.object(roles, 'standing_role_process', return_value=None),
                  patch.object(roles, '_bring_back_session', side_effect=lambda rec, *_a, **_k: rec['provider_session']),
                  patch.object(roles, '_brought_back_provider', side_effect=fake_provider),
                  patch.object(roles, 'standing_role_readback',
                               side_effect=lambda _a, rec, **_k: {'fenced': True, 'associated': True}),
                  patch.object(roles, 'recovered_role_proof',
                               return_value={'fenced': True, 'associated': True}),
                  patch.object(roles, '_refresh_lead_sidebar', side_effect=lambda _a, r, **_k: r),
                  patch.object(roles, '_prove_session_absent', return_value=True),
                  patch.object(roles, 'wake_waiting_mail', return_value=''),
                  patch.object(saved, 'owner_saved_panes', return_value={'conversations': {}}),
                  patch.object(resume, 'check_no_restored_role_session', return_value=None)):
                out = roles.recover_standing_roles(store, orca, proc=proc, effect_check=lambda: None,
                                                   fence_in_place=True, start=START)
            self.assertTrue(out['ok'], out)
            self.assertEqual([i['status'] for i in out['items']], ['back', 'back', 'back'])
            # Director must be joined to run_dir BEFORE os lead is even created!
            dir_join = next(i for i, e in enumerate(events) if e[:2] == ('run-use', 'run_dir'))
            os_create = next(i for i, e in enumerate(events) if e[:2] == ('create', '/w/os'))
            os_join = next(i for i, e in enumerate(events) if e[:2] == ('run-use', 'run_os'))
            pod_create = next(i for i, e in enumerate(events) if e[:2] == ('create', '/w/pod'))
            self.assertLess(dir_join, os_create)
            self.assertLess(os_join, pod_create)


class PermanentHoldAndDeadlineTests(ServiceCase):
    """Comments 2 & 3 + lead in-pass deadline and permanent-hold rules."""

    def test_permanent_hold_ends_after_first_pass_and_sends_report(self):
        unproved = seat('coordinator_session_unproved', name='coordinator os/issue-3')
        with patch.object(restart, '_mail_director_change', return_value=True):
            self.assertFalse(self.serve(outcome(unproved)))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(self.sent), 1)

    def test_permanent_and_retryable_hold_retries_only_retryable_and_skips_permanent(self):
        seen_skips = []
        perm = seat('coordinator_session_unproved', name='coordinator os/issue-3')
        retryable = seat('seat_mid_turn', waiting=True, name='coordinator os/issue-9')
        back = seat(name='coordinator os/issue-9')

        def attempt(store, *, start, retry, skip_labels=frozenset(), **_kw):
            seen_skips.append(set(skip_labels))
            self.calls.append((start, retry))
            if len(self.calls) == 1:
                return outcome(perm, retryable)
            return outcome(perm, back)

        with patch.object(restart, '_mail_director_change', return_value=True):
            ok = restart.return_seats(self.store, START, attempt=attempt, setting=lambda: False,
                                      notify=lambda s, ref, summary: (self.sent.append((ref, summary)), {'state': 'sent'})[1],
                                      sleep=self.sleep, clock=lambda: self.now)
        self.assertFalse(ok)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(seen_skips[0], set())
        self.assertIn('coordinator os/issue-3', seen_skips[1])
        self.assertEqual(len(self.sent), 1)
        # A subsequent sweep call still seeds permanent_labels from prior owed seats.
        seen_skips.clear()
        with patch.object(restart, '_mail_director_change', return_value=True):
            restart.return_seats(self.store, START, attempt=attempt, setting=lambda: False,
                                 notify=lambda s, ref, summary: {'state': 'sent'},
                                 sleep=self.sleep, clock=lambda: self.now)
        self.assertIn('coordinator os/issue-3', seen_skips[0])

    def test_slow_pass_honors_in_pass_deadline_and_names_unreached_seats_in_report(self):
        now = [0.0]
        mailed = []
        records = roles.RoleRecords(self.store)
        for role, proj in (('director', 'os'), ('lead', 'os'), ('lead', 'pod')):
            records.change(role, proj, lambda _r: None, create={
                'role': role, 'project': proj, 'state': 'running', 'host': 'local',
                'worktree': f'/w/{role}-{proj}', 'terminal': f'term_{role}-{proj}', 'run': f'run_{role}-{proj}',
            })

        def slow_recover(store, adapter, *, only=None, **_kw):
            now[0] += 1000.0  # First seat consumes the entire budget!
            return {'ok': True, 'items': [{'role': only[0], 'project': only[1],
                                           'label': roles.label(*only), 'status': 'back', 'code': 'reconciled_live',
                                           'fenced': True, 'associated': True}]}

        with (patch.object(resume, '_check_boot_effect_fence', return_value=1),
              patch.object(roles, 'recover_standing_roles', side_effect=slow_recover),
              patch.object(coord, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}),
              patch.object(coord, 'relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}),
              patch.object(coord, 'recover_restored_coordinators', return_value={'ok': True, 'items': [], 'errors': []}),
              patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 0}),
              patch.object(restart, '_mail_director_change',
                           side_effect=lambda s, subj, body, rk: (mailed.append(body), True)[1]),
              patch('om_orca_resume.time.monotonic', side_effect=lambda: now[0]),
              patch('om_orca_restart.time.monotonic', side_effect=lambda: now[0])):
            ok = restart.return_seats(
                self.store, START,
                attempt=lambda s, *, start, retry, deadline=None, skip_labels=frozenset(), **_k: resume.resume_boot_owed(
                    s, native=OrcaRuns(None, RT1), retry=retry, start=start, use_management_lock=False,
                    manifest_root=self.store.root / 'orca-resume', deadline=deadline, skip_labels=skip_labels),
                setting=lambda: False,
                notify=lambda s, ref, summary: (self.sent.append((ref, summary)), {'state': 'sent'})[1],
                sleep=self.sleep, clock=lambda: now[0],
            )
        self.assertFalse(ok)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(mailed), 1)
        self.assertIn('recovery_time_limit', mailed[0])
        self.assertIn('os lead', mailed[0])
        self.assertIn('pod lead', mailed[0])


class RecoveryStatusVisibilityTests(ServiceCase):
    """c5: while recovery runs, its state can be seen in the ordinary status."""

    def test_recovery_status_visible_in_seat_report_and_orca_status_while_running(self):
        self.store.update_state(lambda state: state.__setitem__('orca_start', {
            'boot_id': restart.st.boot_id(), 'start': START, 'status': 'running', 'running': True,
            'pass': 2, 'again': True, 'at': 1000.0, 'since': 820.0,
            'seats': {'Director': {'status': 'back', 'code': 'reconciled_live', 'seconds': 1}},
            'owed': [{'label': 'pod lead', 'code': 'rebind_process_unverified'}], 'errors': [],
        }))
        svc = lambda: {'ActiveState': 'active', 'InvocationID': START}
        line = restart.recovery_status(self.store, service=svc, clock=lambda: 1000.0)
        self.assertIsNotNone(line)
        self.assertIn('running', line.lower())
        self.assertIn('2/10', line)
        self.assertIn('1 back', line)
        self.assertIn('1 owed', line)
        # Ordinary seat report prints it under Seats after the Orca start.
        text = om_seat_report.format_report({'counts': {}, 'sources': {}, 'seats': [], 'seat_return': line})
        self.assertIn('Seats after the Orca start: ' + line, text)
        # Ordinary host orca status exposes it too.
        with (patch.object(om_orca.os, 'geteuid', return_value=0),
              patch.object(st, 'Store', return_value=self.store),
              patch.object(restart, '_service', svc),
              patch.object(restart.time, 'time', return_value=1000.0)):
            status = om_orca.seat_recovery_status()
        self.assertIn('running', status['line'].lower())
        self.assertIn('2/10', status['line'])
        # A crashed try 2 (status='waiting', running=True) is caught by service_gap after BUDGET_S.
        self.store.update_state(lambda state: state['orca_start'].update(status='waiting', running=True, at=1000.0))
        gap = restart.recovery_status(self.store, service=svc, clock=lambda: 1001.0 + restart.BUDGET_S)
        self.assertIn('stopped before it was done', gap)


if __name__ == '__main__':
    unittest.main()
