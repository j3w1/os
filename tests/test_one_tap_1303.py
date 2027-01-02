"""#1303 (One tap: packages and reboot): mocked regression tests for R1-R7 and lead conditions a-d.

All fixtures are synthetic/mocked; nothing touches live Orca, Telegram, or systemd reboot.
"""
import support  # noqa: F401

import contextlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))

import om_admin as adm  # noqa: E402
import om_admin_capabilities as caps  # noqa: E402
import om_admin_exec as admin_exec  # noqa: E402
import om_admin_fam_dev as dev_fam  # noqa: E402
import om_admin_store as st  # noqa: E402
import om_decisions as decisions  # noqa: E402
import om_monitor as monitor  # noqa: E402
import om_orca_maintenance as om  # noqa: E402
import om_orca_restart as restart  # noqa: E402
import om_orca_resume as orca_resume  # noqa: E402
import om_seat_report as seat_report  # noqa: E402
import om_telegram_relay as telegram  # noqa: E402

SHA40 = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64
PLAN_DIGEST = 'sha256:' + 'c' * 64
BOOT_A = '11111111-2222-3333-4444-555555555555'
BOOT_B = '66666666-7777-8888-9999-aaaaaaaaaaaa'
START_INV = 'a' * 32


def setUpModule():
    directory = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(patch('om_neighbour.LIST', pathlib.Path(directory) / 'neighbour.json'))


def _row(handle, *, incarnation='inc-1', agent='claude', worktree='/home/j3w1/dev/os',
         conversation='conv-1', sleeping=False):
    return {
        'handle': handle,
        'incarnation': None if sleeping else incarnation,
        'agent': agent,
        'worktree': worktree,
        'conversation': conversation,
        'sleeping': sleeping,
    }


def _make_store(tmp):
    base = pathlib.Path(tmp)
    store = st.Store(base / 'admin', anchor=base / 'anchor')
    store.init()
    store.update_state(lambda s: s.update(setup={'at': '2026-12-25T00:00:00Z'}, mode='normal', epoch=1))
    return store


def _idle_orca_reader(*words, **kw):
    return {'ok': True, 'result': {'wait': {'satisfied': True}}}


class TestOneTapCapabilityAndCard(unittest.TestCase):
    """R2: No new operation; dev.system.maintain with reboot:true uses DRAINED card & locks."""

    def test_system_maintain_reboot_capability_and_locks(self):
        cap = caps.get('dev.system.maintain')
        out = cap.validate({'plan_digest': PLAN_DIGEST, 'reboot': True})
        self.assertTrue(out['reboot'])
        self.assertIn('orca', cap.locks_for(out))
        self.assertIn('pkg:dev', cap.locks_for(out))
        self.assertNotIn('orca', cap.locks_for({'plan_digest': PLAN_DIGEST}))
        with self.assertRaises(caps.Invalid):
            cap.validate({'plan_digest': PLAN_DIGEST, 'only': ['claude'], 'reboot': True})

    def test_system_maintain_reboot_is_drain_confirm_and_renders_card(self):
        self.assertTrue(decisions.is_drain_operation('dev.system.maintain', {'plan_digest': PLAN_DIGEST, 'reboot': True}))
        self.assertFalse(decisions.is_drain_operation('dev.system.maintain', {'plan_digest': PLAN_DIGEST}))
        value = {
            'type': 'confirm',
            'capability': 'dev.system.maintain',
            'args': {'plan_digest': PLAN_DIGEST, 'reboot': True},
            'effect': decisions.confirm_row('dev.system.maintain', {'plan_digest': PLAN_DIGEST, 'reboot': True})[1],
            'reason': 'Weekly packages and reboot if needed',
            'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir1',
                         'terminal': 'term_dir1', 'worktree': '/home/j3w1/dev/os'},
            'binding': {
                'down': False, 'runtime': 'rt-1', 'count': 1, 'names': ['Director'], 'digest': DIGEST,
                'rows': [_row('term_dir1')],
            },
            'plan_digest': PLAN_DIGEST,
        }
        decisions.validate(value)
        row = {
            'id': 'oq-' + '1' * 24,
            'kind': 'decision',
            'decision_origin': 'owner-card',
            'state': 'open',
            'decision': value,
            'restart_facts': {'packages': 12, 'new_kernel': False},
        }
        self.assertTrue(decisions.is_drain_confirm(row))
        rendered = telegram.Relay._update_restart_card_html(row)
        self.assertIn('Update dev', rendered)
        self.assertIn('only if', rendered.lower())
        self.assertIn('Director', rendered)


class TestPoD1ExactRowComparison(unittest.TestCase):
    """PoD#1 (R3 + lead condition d): sealed rows, ignore titles, closed fine, new/replaced/woken/shell->agent/missing-incarnation refuse."""

    def setUp(self):
        self.sealed = [
            _row('term_1', incarnation='inc-1', agent='claude', worktree='/wt/a', conversation='c-1'),
            _row('term_2', incarnation='inc-2', agent=None, worktree='/wt/b', conversation=None),
            _row('term_3', incarnation=None, agent='claude', worktree='/wt/c', conversation='c-3', sleeping=True),
        ]

    def test_renamed_and_closed_tabs_pass(self):
        # Titles are not even in rows; closing term_2 passes cleanly.
        live = [
            _row('term_1', incarnation='inc-1', agent='claude', worktree='/wt/a', conversation='c-1'),
            _row('term_3', incarnation=None, agent='claude', worktree='/wt/c', conversation='c-3', sleeping=True),
        ]
        self.assertIsNone(om.compare_drain_rows(self.sealed, live))

    def test_new_tab_stops_run(self):
        live = [*self.sealed, _row('term_new', incarnation='inc-9', agent='claude', worktree='/wt/z', conversation='c-z')]
        err = om.compare_drain_rows(self.sealed, live)
        self.assertIsNotNone(err)
        self.assertIn('new', err.lower())

    def test_replaced_tab_stops_run(self):
        live = [
            _row('term_1', incarnation='inc-REPLACED', agent='claude', worktree='/wt/a', conversation='c-1'),
            self.sealed[1],
            self.sealed[2],
        ]
        err = om.compare_drain_rows(self.sealed, live)
        self.assertIsNotNone(err)
        self.assertIn('replaced', err.lower())

    def test_woken_tab_stops_run(self):
        live = [
            self.sealed[0],
            self.sealed[1],
            _row('term_3', incarnation='inc-3-awake', agent='claude', worktree='/wt/c', conversation='c-3', sleeping=False),
        ]
        err = om.compare_drain_rows(self.sealed, live)
        self.assertIsNotNone(err)
        self.assertIn('woken', err.lower())

    def test_agent_started_in_listed_shell_stops_run(self):
        live = [
            self.sealed[0],
            _row('term_2', incarnation='inc-2', agent='claude', worktree='/wt/b', conversation='c-new'),
            self.sealed[2],
        ]
        err = om.compare_drain_rows(self.sealed, live)
        self.assertIsNotNone(err)
        self.assertIn('shell', err.lower())

    def test_awake_row_without_incarnation_counts_as_new_condition_d(self):
        live = [
            _row('term_1', incarnation='', agent='claude', worktree='/wt/a', conversation='c-1', sleeping=False),
            self.sealed[1],
            self.sealed[2],
        ]
        err = om.compare_drain_rows(self.sealed, live)
        self.assertIsNotNone(err)
        self.assertIn('new', err.lower())

    def test_reboot_r3_3_requires_conversation_or_worktree_on_card(self):
        # Even if handle/incarnation somehow matched, a changed worktree and unknown conversation fails R3.3.
        live = [
            _row('term_1', incarnation='inc-1', agent='claude', worktree='/wt/UNLISTED', conversation='c-UNLISTED'),
            self.sealed[1],
            self.sealed[2],
        ]
        err = om.compare_drain_rows(self.sealed, live, require_reboot_lineage=True)
        self.assertIsNotNone(err)


class TestPoD2ApprovalValidity45MinAndBoot(unittest.TestCase):
    """PoD#2 (R4): 20m packages still allow reboot; >45m or different boot or stopped admin reboots nothing."""

    def test_20_minutes_passes_45_minutes_and_other_boot_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            op_id = 'op-111111111111'
            store.create({'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'running',
                          'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
            # 20 minutes (1200s): allowed
            self.assertIsNone(om.check_one_tap_continuation(
                store, op_id, started_at=1000.0, boot_id=BOOT_A, now=2200.0, current_boot=BOOT_A))
            # 45 minutes + 1s (2701s): refused
            err_45 = om.check_one_tap_continuation(
                store, op_id, started_at=1000.0, boot_id=BOOT_A, now=3701.0, current_boot=BOOT_A)
            self.assertIsNotNone(err_45)
            self.assertIn('45', err_45)
            # Different boot: refused
            err_boot = om.check_one_tap_continuation(
                store, op_id, started_at=1000.0, boot_id=BOOT_A, now=1500.0, current_boot=BOOT_B)
            self.assertIsNotNone(err_boot)
            self.assertIn('boot', err_boot.lower())
            # Administration stopped: refused
            store.update_state(lambda s: s.__setitem__('mode', 'stopped'))
            err_stop = om.check_one_tap_continuation(
                store, op_id, started_at=1000.0, boot_id=BOOT_A, now=1500.0, current_boot=BOOT_A)
            self.assertIsNotNone(err_stop)


class TestPoD4PreCardChecksAndThreeLeads(unittest.TestCase):
    """PoD#4 (R1) + 4-1303-one-tap.md Test 2: existing pause, implement hold, blocked Hermes, /model drift, Dec 25 three leads."""

    def test_preflight_catches_existing_pause_implement_hermes_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            with patch.object(om, '_pod_holds', return_value=({}, {'claude': {'owner': om.POD_MAINT_OWNER, 'until': '2099-01-01T00:00:00Z'}})), \
                 patch.object(om, '_maint_pod_hold_record', return_value={'op': 'op-old123456789'}), \
                 patch.object(om, '_read_pod_implement_hold', return_value='Pod implement hold active (testing)'), \
                 patch.object(om, '_check_hermes_blocked', return_value='Hermes owner chat active'), \
                 patch.object(seat_report, 'check_seats_startable', return_value={
                     'unstartable': [{'seat': 'lead:pod', 'reason': 'missing_session_evidence', 'detail': 'no session'}],
                     'model_drifted': [{'seat': 'lead:theme', 'detail': 'switched with /model'}],
                 }):
                res = om.preflight_drain_window(store, now=1000.0)
            self.assertFalse(res['ok'])
            codes = {b['code'] for b in res['blockers']}
            self.assertIn('existing_pod_hold', codes)
            self.assertIn('seat_unstartable', codes)
            notice_codes = {n['code'] for n in res['notices']}
            self.assertIn('pod_implement_hold', notice_codes)
            self.assertIn('hermes_blocked', notice_codes)
            self.assertIn('model_drifted', notice_codes)

    def test_dec25_three_leads_named_by_read_only_startability_check(self):
        """Three leads with Dec 25 unstartable records are each named by check_seats_startable."""
        fake_report = {
            'seats': [
                {'kind': 'role', 'seat': 'director', 'label': 'Director', 'status': 'BACK', 'launch_settings': 'verified'},
                {'kind': 'role', 'seat': 'lead:pod', 'label': 'pod lead', 'status': 'HELD',
                 'reason': 'missing_session_evidence', 'detail': 'no session recorded'},
                {'kind': 'role', 'seat': 'lead:theme', 'label': 'theme lead', 'status': 'HELD',
                 'reason': 'role_start_unfinished', 'detail': 'leftover starting state'},
                {'kind': 'role', 'seat': 'lead:project.example.com', 'label': 'project.example.com lead', 'status': 'UNKNOWN',
                 'reason': 'rebind_pane_changed', 'detail': 'split tab cannot be closed'},
                {'kind': 'role', 'seat': 'lead:os', 'label': 'os lead', 'status': 'DRIFTED',
                 'launch_settings': 'drifted', 'reason': 'claude_launch_settings_drifted', 'detail': 'model switched'},
            ],
            'errors': [],
        }
        with patch.object(seat_report, 'build_report', return_value=fake_report):
            out = seat_report.check_seats_startable()
        unstartable_seats = {item['seat'] for item in out['unstartable']}
        self.assertEqual(unstartable_seats, {'lead:pod', 'lead:theme', 'lead:project.example.com'})
        drifted_seats = {item['seat'] for item in out['model_drifted']}
        self.assertEqual(drifted_seats, {'lead:os'})


class TestPoD3AndPoD5EndToEndAndEveryExit(unittest.TestCase):
    """PoD#3 (R6, R7, conditions a-d) & PoD#5 (changed package input refuses before anything stops)."""

    def setUp(self):
        self.enterContext(patch('om_admin_fam_pod.Native.pod_objectives', return_value=[]))      # The reboot saves no coordinator here.

    def _base_step(self, op_id='op-222222222222', *, reboot_expected=True):
        return {
            'op': op_id,
            'args': {'plan_digest': PLAN_DIGEST, 'reboot': True},
            'facts': {
                'scope': 'system',
                'installed': {'version': '5.0.611', 'commit': SHA40},
                'upgrades': 5,
                'plan_digest': PLAN_DIGEST,
                'selected': {'resolved': {}, 'packages': {'snapshot': 'snap-1'}, 'recipes': {}},
                'only': None,
                'reboot': True,
                'reboot_expected': reboot_expected,
                'boot_id': BOOT_A,
                'drain_digest': DIGEST,
            },
        }

    def test_pod5_tampered_package_input_refused_before_anything_stops(self):
        step = self._base_step()
        hold_mock = Mock()
        with patch.object(dev_fam, 'installed_identity', return_value={'version': '5.0.611', 'commit': SHA40}), \
             patch.object(dev_fam, '_protected', return_value={'path': '/tmp/prot'}), \
             patch('om_maintenance_inputs.load_plan', return_value={'plan': {'selected': step['facts']['selected']}}), \
             patch('om_maintenance_inputs.verify', side_effect=ValueError('package SHA-256 mismatch')), \
             patch.object(om, '_acquire_maint_pod_hold', hold_mock):
            with self.assertRaises(admin_exec.StepError) as ctx:
                dev_fam.system_maintain(step)
        self.assertEqual(ctx.exception.code, 'plan_changed')
        hold_mock.assert_not_called()

    def test_condition_b_no_reboot_needed_holds_nobody_sends_no_save(self):
        step = self._base_step(reboot_expected=False)
        hold_mock = Mock()
        mail_mock = Mock()
        reboot_mock = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            state_data = {'attempt': 'att', 'operation': step['op'], 'phase': 'accepted', 'scope': 'system',
                          'step_seconds': {'pre_pacman_s': 10, 'pacman_s': 24, 'user_tools_s': 5, 'hermes_s': 2, 'verify_s': 3}}
            with patch.object(dev_fam, 'installed_identity', return_value={'version': '5.0.611', 'commit': SHA40}), \
                 patch.object(dev_fam, '_protected', return_value={'path': tmp}), \
                 patch('om_maintenance_inputs.load_plan', return_value={'plan': {'selected': step['facts']['selected']}}), \
                 patch('om_maintenance_inputs.verify', return_value=None), \
                 patch('secrets.token_hex', return_value='att'), \
                 patch.object(dev_fam, '_apply_from', return_value=(0, 'ok')), \
                 patch.object(dev_fam, '_json', side_effect=[state_data, {}]), \
                 patch('om_core.reboot_pending', return_value=False), \
                 patch.object(dev_fam, '_reboot_store', return_value=store), \
                 patch.object(om, '_acquire_maint_pod_hold', hold_mock), \
                 patch.object(om, 'send_window_mail', mail_mock), \
                 patch.object(dev_fam, '_run', reboot_mock):
                res = dev_fam.system_maintain(step)
        self.assertIn('no reboot', res['verdict'].lower())
        self.assertFalse(res['data']['rebooted'])
        hold_mock.assert_not_called()
        mail_mock.assert_not_called()
        reboot_mock.assert_not_called()

    def test_condition_a_dead_run_45m_and_other_boot_release_own_holds(self):
        """Release the drain hold on a dead run, after 45 minutes, or on a new boot without reboot."""
        for case in ('dead_run', 'expired_45m', 'boot_without_reboot'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                store = _make_store(tmp)
                op_id = 'op-333333333333'
                store.create({'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1,
                              'state': 'failed' if case == 'dead_run' else 'running',
                              'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
                store.update_state(lambda s: s.__setitem__('one_tap_window', {
                    'op_id': op_id, 'boot_id': BOOT_A, 'started_at': 1000.0, 'reboot_dispatched': False,
                    'saved_runs': ['run_dir1'], 'unanswered_save_seats': [],
                }))
                now = 3800.0 if case == 'expired_45m' else 1200.0
                cur_boot = BOOT_B if case == 'boot_without_reboot' else BOOT_A
                release_holds_mock = Mock(return_value=[])
                mail_mock = Mock(return_value={'sent': ['run_dir1'], 'failed': []})
                with patch.object(om, 'release_holds', release_holds_mock), \
                     patch.object(om, 'send_window_mail', mail_mock), \
                     patch('om_core.boot_id', return_value=cur_boot):
                    out = om.reconcile_one_tap_holds(
                        store, read=Mock(), clock=lambda: now, in_step=False)
                self.assertTrue(out['released'])
                release_holds_mock.assert_called_once()
                self.assertIsNone(store.state().get('one_tap_window'))
                if case != 'boot_without_reboot':
                    mail_mock.assert_called_once()

                store.update_state(lambda s: s.__setitem__('one_tap_window', {
                    'op_id': op_id, 'boot_id': BOOT_A, 'started_at': 1000.0, 'reboot_dispatched': False,
                    'saved_runs': [], 'unanswered_save_seats': [],
                }))
                with patch.object(om, 'release_holds', return_value=[]), \
                     patch('om_core.boot_id', return_value=cur_boot):
                    out2 = om.reconcile_one_tap_holds(
                        store, read=Mock(), clock=lambda: now, in_step=True)
                self.assertTrue(out2['released'])

    def test_condition_c_save_now_2min_timeout_proceeds_and_names_unanswered_never_cuts_install(self):
        """Busy ordinary seat after 2m does not stop run & is named; an active install stops run."""
        # Case 1: ordinary seat still busy after 2m -> proceeds and names it
        t = [0.0]

        def clock():
            return t[0]

        def sleep(dt):
            t[0] += dt

        mail_calls = []

        def fake_send(store, runs, kind, **kw):
            mail_calls.append((list(runs), kind))
            return {'sent': list(runs), 'failed': []}

        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            with patch.object(om, 'send_window_mail', side_effect=fake_send):
                res = om.wait_for_seats_to_save(
                    store,
                    op_id='op-444444444444',
                    seats=[{'run': 'run_lead1', 'label': 'pod lead', 'handle': 'term_l1'}],
                    check_never_cut=lambda: None,
                    check_seat_idle=lambda seat: False,
                    clock=clock, sleep=sleep, timeout_s=120.0, poll_s=30.0,
                )
        self.assertTrue(res['ok'])
        self.assertEqual(res['unanswered'], ['pod lead'])
        # Mail sent ONCE only (never repeated, never typed into tab)
        self.assertEqual(len(mail_calls), 1)
        self.assertEqual(mail_calls[0], (['run_lead1'], 'save_now'))

        # Case 2: an active install still blocks the run after the save deadline.
        t[0] = 0.0
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            with patch.object(om, 'send_window_mail', side_effect=fake_send):
                res_cut = om.wait_for_seats_to_save(
                    store,
                    op_id='op-555555555555',
                    seats=[{'run': 'run_lead1', 'label': 'pod lead', 'handle': 'term_l1'}],
                    check_never_cut=lambda: 'Package install in progress',
                    check_seat_idle=lambda seat: True,
                    clock=clock, sleep=sleep, timeout_s=120.0, poll_s=30.0,
                )
        self.assertFalse(res_cut['ok'])
        self.assertIn('Package install', res_cut['blocker'])

    def test_condition_b_need_shows_after_packages_holds_saves_and_reboots_even_after_20m(self):
        """Condition (b) + PoD#2: reboot_expected=False, packages take 20m, reboot_pending() becomes True -> holds, saves, reboots."""
        step = self._base_step(op_id='op-999999999999', reboot_expected=False)
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            store.create({'id': step['op'], 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'running',
                          'args': {'plan_digest': PLAN_DIGEST, 'reboot': True},
                          'drain_card': {'id': 'oq-' + '2' * 24, 'binding': {'down': False, 'runtime': 'rt-1', 'rows': [_row('term_dir1')], 'digest': DIGEST}}})
            state_data = {'attempt': 'att', 'operation': step['op'], 'phase': 'accepted', 'scope': 'system',
                          'step_seconds': {'pre_pacman_s': 12.0, 'pacman_s': 24.0, 'user_tools_s': 6.0, 'hermes_s': 2.0, 'verify_s': 3.0}}
            # Simulate packages taking 20 minutes (1200s): started_at=1000, now=2200
            times = iter([1000.0, 2200.0, 2205.0, 2210.0, 2215.0])
            mail_calls = []

            with contextlib.ExitStack() as stack:
                for p in (
                    patch.object(dev_fam, 'installed_identity', return_value={'version': '5.0.611', 'commit': SHA40}),
                    patch.object(dev_fam, '_protected', return_value={'path': tmp}),
                    patch('om_maintenance_inputs.load_plan', return_value={'plan': {'selected': step['facts']['selected']}}),
                    patch('om_maintenance_inputs.verify', return_value=None),
                    patch('secrets.token_hex', return_value='att'),
                    patch.object(dev_fam, '_apply_from', return_value=(0, 'ok')),
                    patch.object(dev_fam, '_json', side_effect=[state_data, {}]),
                    patch('om_core.reboot_pending', return_value=True),
                    patch('om_core.boot_id', return_value=BOOT_A),
                    patch.object(dev_fam, '_reboot_store', return_value=store),
                    patch('time.time', side_effect=lambda: next(times, 2220.0)),
                    patch.object(om, 'owner_reader', return_value=_idle_orca_reader),
                    patch.object(om, '_acquire_maint_pod_hold', return_value={}),
                    patch.object(om, '_live_window_seats', return_value=[{'run': 'run_dir1', 'label': 'Director', 'handle': 'term_dir1'}]),
                    patch.object(om, 'send_window_mail', side_effect=lambda s, r, k, **kw: (mail_calls.append((r, k)), {'sent': r, 'failed': []})[1]),
                    patch.object(om, '_check_never_cut', return_value=None),
                    patch.object(om, 'drain_census', return_value={'down': False, 'runtime': 'rt-1', 'count': 1, 'names': ['Director'], 'rows': [_row('term_dir1')], 'digest': DIGEST}),
                ):
                    stack.enter_context(p)
                disp_mock = stack.enter_context(patch('om_admin_exec.dispatch'))
                run_mock = stack.enter_context(patch.object(dev_fam, '_run', return_value=subprocess.CompletedProcess(['systemctl', 'reboot'], 0, '', '')))
                res = dev_fam.system_maintain(step)
            self.assertTrue(res['data']['rebooted'])
            self.assertEqual(res['data']['step_seconds']['pacman_s'], 24.0)
            self.assertIn('save_s', res['data']['step_seconds'])
            self.assertEqual(mail_calls, [(['run_dir1'], 'save_now')])
            disp_mock.assert_called_once_with(dev_fam.REBOOT_EFFECT)
            run_mock.assert_called_once()
            self.assertTrue(store.state()['one_tap_window']['reboot_dispatched'])

    def test_pod3_every_non_reboot_exit_releases_holds_and_sends_free_go_on(self):
        """PoD#3: R3 mismatch, R4 >45m, never-cut, and systemctl reboot failure each release own holds & send free_go_on."""
        for mode in ('r3_mismatch', 'r4_45m', 'systemctl_fail'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                store = _make_store(tmp)
                op_id = 'op-aaaa11112222'
                store.create({'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'running',
                              'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
                mails = []

                def fake_mail(s, runs, kind, **kw):
                    mails.append((list(runs), kind))
                    return {'sent': list(runs), 'failed': []}

                if mode in ('r3_mismatch', 'r4_45m'):
                    clocks = iter([1010.0, 3800.0 if mode == 'r4_45m' else 1020.0, 1025.0])
                    live_rows = [_row('term_dir1'), _row('term_NEW', incarnation='inc-new')] if mode == 'r3_mismatch' else [_row('term_dir1')]
                    with patch.object(om, 'send_window_mail', side_effect=fake_mail), \
                         patch.object(om, 'release_holds', return_value=[]) as rel_mock, \
                         patch.object(om, 'drain_census', return_value={'down': False, 'runtime': 'rt-1', 'rows': live_rows}), \
                         patch('om_core.boot_id', return_value=BOOT_A):
                        res = om.begin_one_tap_reboot_window(
                            store, op_id=op_id, boot_id=BOOT_A, started_at=1000.0, sealed_rows=[_row('term_dir1')],
                            read=Mock(), acquire_hold=Mock(),
                            check_never_cut=lambda: None, check_seat_idle=lambda _: True,
                            seats=[{'run': 'run_dir1', 'label': 'Director', 'handle': 'term_dir1'}],
                            clock=lambda: next(clocks, 1030.0), wait_clock=lambda: 0.0, sleep=lambda _: None,
                        )
                    self.assertFalse(res['ok'])
                    self.assertEqual(mails, [(['run_dir1'], 'save_now'), (['run_dir1'], 'free_go_on')])
                    rel_mock.assert_called_once()
                    self.assertIsNone(store.state().get('one_tap_window'))
                else:
                    # systemctl reboot returns non-zero -> releases holds & sends free_go_on
                    step = self._base_step(op_id=op_id, reboot_expected=True)
                    store.update(op_id, lambda o: o.__setitem__('drain_card', {'id': 'oq-' + '3' * 24, 'binding': {'down': False, 'runtime': 'rt-1', 'rows': [_row('term_dir1')], 'digest': DIGEST}}))
                    state_data = {'attempt': 'att', 'operation': op_id, 'phase': 'accepted', 'scope': 'system'}
                    with contextlib.ExitStack() as stack:
                        for p in (
                            patch.object(dev_fam, 'installed_identity', return_value={'version': '5.0.611', 'commit': SHA40}),
                            patch.object(dev_fam, '_protected', return_value={'path': tmp}),
                            patch('om_maintenance_inputs.load_plan', return_value={'plan': {'selected': step['facts']['selected']}}),
                            patch('om_maintenance_inputs.verify', return_value=None),
                            patch('secrets.token_hex', return_value='att'),
                            patch.object(dev_fam, '_apply_from', return_value=(0, 'ok')),
                            patch.object(dev_fam, '_json', side_effect=[state_data, {}]),
                            patch('om_core.reboot_pending', return_value=True),
                            patch('om_core.boot_id', return_value=BOOT_A),
                            patch.object(dev_fam, '_reboot_store', return_value=store),
                            patch.object(om, 'owner_reader', return_value=_idle_orca_reader),
                            patch.object(om, '_acquire_maint_pod_hold', return_value={}),
                            patch.object(om, '_live_window_seats', return_value=[{'run': 'run_dir1', 'label': 'Director', 'handle': 'term_dir1'}]),
                            patch.object(om, 'send_window_mail', side_effect=fake_mail),
                            patch.object(om, '_check_never_cut', return_value=None),
                            patch.object(om, 'drain_census', return_value={'down': False, 'runtime': 'rt-1', 'rows': [_row('term_dir1')], 'digest': DIGEST}),
                            patch('om_admin_exec.dispatch'),
                            patch.object(dev_fam, '_run', return_value=subprocess.CompletedProcess(['systemctl', 'reboot'], 1, '', 'dbus down')),
                        ):
                            stack.enter_context(p)
                        rel_mock = stack.enter_context(patch.object(om, 'release_holds', return_value=[]))
                        with self.assertRaises(admin_exec.StepError) as ctx:
                            dev_fam.system_maintain(step)
                    self.assertEqual(ctx.exception.code, 'reboot')
                    self.assertEqual(mails, [(['run_dir1'], 'save_now'), (['run_dir1'], 'free_go_on')])
                    rel_mock.assert_called_once()
                    self.assertIsNone(store.state().get('one_tap_window'))

    def test_condition_c_result_message_names_unanswered_save_seats(self):
        msg = om.format_owner_restart_result(
            {'ok': True, 'roles': {'items': [{'label': 'Director', 'status': 'back', 'code': 'reconciled_live', 'seconds': 2}]},
             'analysts': {'items': []}, 'coordinators': {'items': []},
             '_restart_context': {'unanswered_save_seats': ['theme lead', 'pod lead']}},
            action='reboot', elapsed_minutes=8,
        )
        self.assertIn('theme lead', msg)
        self.assertIn('pod lead', msg)

    def test_recovery_releases_hold_before_coordinators_and_sends_free_go_on(self):
        """Post-boot recovery calls before_coordinators hold release once and mails 'free, go on' to recovered seats."""
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            store.update_state(lambda s: s.__setitem__('one_tap_window', {
                'op_id': 'op-777777777777', 'boot_id': BOOT_A, 'started_at': 1000.0,
                'reboot_dispatched': True,
                'saved_runs': ['run_dir1'], 'unanswered_save_seats': ['theme lead'],
            }))
            order = []

            def fake_attempt(st_obj, *, start, retry, before_coordinators=None, **_kw):
                order.append('roles')
                if callable(before_coordinators):
                    before_coordinators()
                order.append('coordinators')
                return {
                    'status': 'completed',
                    'resumed': [{'role': 'director', 'project': None, 'run': 'run_dir1', 'terminal': 'term_dir1',
                                 'code': 'reconciled_live', 'fenced': True, 'associated': True, 'seconds': 2}],
                    'owed': [],
                    'analysts': {'ok': True, 'items': [], 'errors': []},
                    'coordinators': {'ok': True, 'items': [], 'errors': []},
                }

            free_mail = Mock(return_value={'sent': ['run_dir1'], 'failed': []})
            with patch.object(om, 'reconcile_one_tap_holds', side_effect=lambda *a, **k: (order.append('release_hold'), {'released': True})[1]), \
                 patch.object(om, 'send_window_mail', free_mail):
                ok = restart.return_seats(
                    store, START_INV, attempt=fake_attempt, setting=lambda: False,
                    notify=lambda s, ref, summ: {'state': 'sent', 'message_id': 42},
                    sleep=lambda _: None, clock=lambda: 100.0, wall_clock=lambda: 1200.0,
                )
        self.assertTrue(ok)
        self.assertEqual(order, ['roles', 'release_hold', 'coordinators'])
        free_mail.assert_called_once()
        self.assertEqual(free_mail.call_args[0][2], 'free_go_on')

    def test_watch_refuses_coordinator_start_while_maint_hold_active(self):
        """Test 4 (4-1303-one-tap.md): While the hold is on, Watch starts no coordinator."""
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            store.update_state(lambda s: s.__setitem__('one_tap_window', {
                'op_id': 'op-888888888888', 'boot_id': BOOT_A, 'started_at': 1000.0,
                'reboot_dispatched': False,
                'saved_runs': [], 'unanswered_save_seats': [],
            }))
            mon = monitor.Monitor.__new__(monitor.Monitor)
            mon.store = store
            mon._watch_control_active = Mock(return_value=(True, 'ok'))
            res = mon._watch_restart_next(1, [])
        self.assertFalse(res.get('ok'))
        self.assertEqual(res.get('code'), 'maint_drain_hold_active')


class TestA1ContractRegressions(unittest.TestCase):
    """Real-contract regression tests for every a1.1-a1.12 review finding."""

    def test_a1_2_check_never_cut_refuses_release_and_pacman_transactions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dev_fam, '_transaction', return_value={}) as tx, \
                patch.object(dev_fam, 'PACMAN_LOCK', pathlib.Path(tmp) / 'pacman.lck'):
            self.assertIsNone(om._check_never_cut())
            tx.return_value = {'status': 'running', 'phase': 'install'}
            self.assertEqual(om._check_never_cut(), 'release transaction running (install)')
            tx.return_value = {}
            dev_fam.PACMAN_LOCK.touch()
            self.assertEqual(om._check_never_cut(), 'pacman transaction lock held')

    def test_a1_3_reconciler_keeps_window_on_release_failure_and_does_not_race_post_boot_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            op_id = 'op-c3c3c3c3c3c3'
            store.create({'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'failed',
                          'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
            store.update_state(lambda s: s.__setitem__('one_tap_window', {
                'op_id': op_id, 'boot_id': BOOT_A, 'started_at': 1000.0, 'reboot_dispatched': False,
                'saved_runs': [], 'unanswered_save_seats': [],
            }))
            # Failed pod hold release must NOT pop one_tap_window
            with patch.object(om, 'release_holds', return_value=[{'op': 'maint-pod-hold', 'failed': ['claude']}]), \
                 patch('om_core.boot_id', return_value=BOOT_A):
                res = om.reconcile_one_tap_holds(store, read=Mock(), clock=lambda: 1100.0)
            self.assertFalse(res['released'])
            self.assertEqual(res['reason'], 'release_failed')
            self.assertIsNotNone(store.state().get('one_tap_window'))

            # Post-boot race: reboot_dispatched=True on new boot BEFORE return_seats finishes -> sweep must wait
            store.update_state(lambda s: s['one_tap_window'].update(reboot_dispatched=True, unanswered_save_seats=['pod lead']))
            with patch.object(om, 'release_holds', return_value=[]) as rel_mock, \
                 patch('om_core.boot_id', return_value=BOOT_B):
                res_wait = om.reconcile_one_tap_holds(store, read=Mock(), clock=lambda: 1300.0)
            self.assertFalse(res_wait['released'])
            self.assertEqual(res_wait['reason'], 'waiting_for_recovery')
            rel_mock.assert_not_called()
            self.assertEqual(store.state()['one_tap_window']['unanswered_save_seats'], ['pod lead'])

    def test_a1_4_default_seat_idle_probes_orca_and_live_window_seats_includes_coordinators_and_analysts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            # _live_window_seats merges RoleRecords + build_report coordinators & analysts
            fake_report = {'seats': [
                {'kind': 'director', 'label': 'Director', 'run': 'run_dir1', 'handle': 'term_dir1', 'status': 'BACK'},
                {'kind': 'coordinator', 'label': 'coordinator pod/issue-9', 'run': 'run_coord1', 'handle': 'term_c1', 'status': 'BACK'},
                {'kind': 'analyst', 'label': 'analyst theme/study', 'run': 'run_ana1', 'handle': 'term_a1', 'status': 'BACK'},
            ]}
            with patch('om_roles_thin.RoleRecords.rows', return_value=[
                {'role': 'director', 'state': 'running', 'run': 'run_dir1', 'terminal': 'term_dir1'},
            ]), patch.object(seat_report, 'build_report', return_value=fake_report):
                seats = om._live_window_seats(store)
            self.assertEqual({s['run'] for s in seats}, {'run_dir1', 'run_coord1', 'run_ana1'})

            # Default check_seat_idle probes terminal wait --for tui-idle and tracks unanswered busy seat
            op_id = 'op-d4d4d4d4d4d4'
            store.create({'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'running',
                          'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
            t = [0.0]
            waits = []

            def fake_reader(*words, **kw):
                waits.append(words)
                return {'ok': True, 'result': {'wait': {'satisfied': False}}}

            with patch.object(om, 'send_window_mail', return_value={'sent': ['run_coord1'], 'failed': []}), \
                 patch.object(om, 'drain_census', return_value={'down': False, 'runtime': 'rt-1', 'rows': [_row('term_c1')]}), \
                 patch('om_core.boot_id', return_value=BOOT_A):
                res = om.begin_one_tap_reboot_window(
                    store, op_id=op_id, boot_id=BOOT_A, started_at=1000.0, sealed_rows=[_row('term_c1')],
                    drain_binding={'down': False, 'runtime': 'rt-1', 'rows': [_row('term_c1')]},
                    read=fake_reader, acquire_hold=Mock(),
                    check_never_cut=lambda: None,
                    seats=[{'run': 'run_coord1', 'label': 'coordinator pod/issue-9', 'handle': 'term_c1'}],
                    clock=lambda: 1010.0, wait_clock=lambda: t[0],
                    sleep=lambda dt: t.__setitem__(0, t[0] + dt), save_timeout_s=10.0,
                )
            self.assertTrue(res['ok'])
            self.assertEqual(res['unanswered_save_seats'], ['coordinator pod/issue-9'])
            self.assertTrue(any('tui-idle' in w for w in waits))

    def test_a1_5_boot_role_item_keeps_run_and_retry_sweep_mails_only_newly_recovered_seats(self):
        role_item = orca_resume._boot_role_item(
            {'role': 'director', 'project': None, 'run': 'run_dir1', 'terminal': 'term_dir1',
             'code': 'reconciled_live', 'fenced': True, 'associated': True}, owed=False)
        self.assertEqual(role_item.get('run'), 'run_dir1')

        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            store.update_state(lambda s: s.__setitem__('one_tap_window', {
                'op_id': 'op-e5e5e5e5e5e5', 'boot_id': BOOT_A, 'started_at': 1000.0,
                'reboot_dispatched': True,
                'saved_runs': ['run_dir1', 'run_coord1', 'run_held1'],
                'saved_by_label': {'analyst theme/study': 'run_ana1'},
                'unanswered_save_seats': ['pod lead'],
            }))
            mailed = []
            # Pass 1: Director + Analyst back, Coordinator still held (real resume_boot_owed shape)
            resumed_dir = [{'role': 'director', 'project': None, 'run': 'run_dir1', 'terminal': 'term_dir1',
                            'code': 'reconciled_live', 'fenced': True, 'associated': True}]
            pass1 = {
                'status': 'incomplete',
                'resumed': resumed_dir, 'owed': [],
                'analysts': {'ok': True, 'items': [
                    {'label': 'analyst theme/study', 'status': 'back', 'code': 'fenced_session_resumed', 'fenced': True, 'associated': True},
                ], 'errors': []},
                'coordinators': {'ok': False, 'items': [
                    {'label': 'coordinator pod/x', 'status': 'held', 'code': 'seat_mid_turn', 'run': 'run_held1', 'waiting': True},
                ], 'errors': []},
            }
            pass2 = {
                'status': 'completed',
                'resumed': resumed_dir, 'owed': [], 'analysts': pass1['analysts'],
                'coordinators': {'ok': True, 'items': [
                    {'label': 'coordinator pod/x', 'status': 'back', 'code': 'reconciled_live', 'run': 'run_held1', 'fenced': True, 'associated': True},
                ], 'errors': []},
            }
            with patch.object(om, 'reconcile_one_tap_holds', return_value={'released': True}), \
                 patch.object(om, 'send_window_mail', side_effect=lambda s, r, k, **kw: (mailed.append(list(r)), {'sent': list(r), 'failed': []})[1]):
                restart.return_seats(store, START_INV, attempt=lambda *a, **k: pass1, setting=lambda: False,
                                     notify=lambda s, ref, summ: {'state': 'sent', 'message_id': 11},
                                     sleep=lambda _: None, clock=lambda: 100.0, wall_clock=lambda: 1200.0)
                # Pass 1 mailed Director + Analyst ONLY (never the held coordinator)
                self.assertEqual(mailed, [['run_dir1', 'run_ana1']])
                # Pass 2 (retry sweep after one_tap_window already popped): mails ONLY the newly recovered coordinator
                restart.return_seats(store, START_INV, attempt=lambda *a, **k: pass2, setting=lambda: False,
                                     notify=lambda s, ref, summ: {'state': 'sent', 'message_id': 11},
                                     sleep=lambda _: None, clock=lambda: 200.0, wall_clock=lambda: 1260.0)
                self.assertEqual(mailed, [['run_dir1', 'run_ana1'], ['run_held1']])

    def test_a1_6_condition_b_card_does_not_place_active_drain_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            with patch.object(adm, 'read_policy', return_value=dict(adm.POLICY_DEFAULT)):
                admin = adm.Admin(store=store, registered={})
            open_maint_card = {
                'id': 'oq-' + '4' * 24, 'kind': 'decision', 'decision_origin': 'owner-card',
                'state': 'open', 'epoch': 1, 'card': {'status': 'sent'},
                'decision': {'type': 'confirm', 'capability': 'dev.system.maintain',
                             'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}},
            }
            with patch('om_owner_requests.Requests._rows', return_value=[open_maint_card]):
                self.assertIsNone(admin._active_drain_hold(store.state()))

    def test_a1_7_readback_system_maintain_never_certifies_failed_or_undispatched_reboot(self):
        base_op = {
            'id': 'op-f7f7f7f7f7f7', 'capability': 'dev.system.maintain',
            'args': {'plan_digest': PLAN_DIGEST, 'reboot': True},
            'plan': {'facts': {'boot_id': BOOT_A}},
            'steps': [{'n': 1, 'state': 'running', 'started_at': '2026-12-25T10:00:00Z'}],
            'history': [{'state': 'running', 'boot_id': BOOT_A, 'at': '2026-12-25T10:00:00Z'}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            # Failed packages + manual reboot to BOOT_B -> 'failed' (NEVER 'succeeded')
            failed_state = {'operation': base_op['id'], 'scope': 'system', 'phase': 'failed', 'updated_at': '2026-12-25T10:05:00Z'}
            with patch.object(dev_fam, '_json', return_value=failed_state), \
                 patch('om_core.boot_id', return_value=BOOT_B), \
                 patch.object(dev_fam, '_reboot_store', return_value=store):
                self.assertEqual(dev_fam.readback_system_maintain(base_op), 'failed')
            # Accepted packages + crash before _dispatch_reboot + manual reboot -> None (NEVER 'succeeded')
            ok_state = {'operation': base_op['id'], 'scope': 'system', 'phase': 'accepted', 'updated_at': '2026-12-25T10:05:00Z'}
            with patch.object(dev_fam, '_json', return_value=ok_state), \
                 patch('om_core.boot_id', return_value=BOOT_B), \
                 patch.object(dev_fam, '_reboot_store', return_value=store):
                self.assertIsNone(dev_fam.readback_system_maintain(base_op))
            # Accepted packages + explicit REBOOT_EFFECT dispatch + new boot -> 'succeeded'
            dispatched_op = dict(base_op, steps=[{'n': 1, 'state': 'unknown', 'started_at': '2026-12-25T10:00:00Z', 'dispatch': {'effect': dev_fam.REBOOT_EFFECT}}])
            with patch.object(dev_fam, '_json', return_value=ok_state), \
                 patch('om_core.boot_id', return_value=BOOT_B), \
                 patch.object(dev_fam, '_reboot_store', return_value=store):
                self.assertEqual(dev_fam.readback_system_maintain(dispatched_op), 'succeeded')

    def test_a1_8_initial_boot_mismatch_orca_down_and_plain_shell_lineage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            op_id = 'op-8888aaaa1111'
            store.create({'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'running',
                          'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
            acq = Mock()
            # Initial boot mismatch refuses BEFORE acquiring holds
            with patch('om_core.boot_id', return_value=BOOT_B):
                res = om.begin_one_tap_reboot_window(
                    store, op_id=op_id, boot_id=BOOT_A, started_at=1000.0, sealed_rows=[],
                    read=Mock(), acquire_hold=acq, clock=lambda: 1010.0)
            self.assertFalse(res['ok'])
            self.assertEqual(res['code'], 'r4_expired')
            acq.assert_not_called()

            # Orca crashed (live['down']==True) refuses via drain_census_mismatch
            with patch('om_core.boot_id', return_value=BOOT_A), \
                 patch.object(om, 'release_holds', return_value=[]), \
                 patch.object(om, 'drain_census', return_value={'down': True, 'runtime': None, 'rows': [], 'digest': 'sha256:' + '0' * 64}):
                res_down = om.begin_one_tap_reboot_window(
                    store, op_id=op_id, boot_id=BOOT_A, started_at=1000.0, sealed_rows=[_row('term_dir1')],
                    drain_binding={'down': False, 'runtime': 'rt-1', 'rows': [_row('term_dir1')], 'digest': DIGEST},
                    read=Mock(), acquire_hold=Mock(),
                    check_never_cut=lambda: None, check_seat_idle=lambda _: True,
                    seats=[], clock=lambda: 1010.0, wait_clock=lambda: 0.0, sleep=lambda _: None)
            self.assertFalse(res_down['ok'])
            self.assertEqual(res_down['code'], 'drain_sessions_changed')

        # Unchanged plain shell with worktree=None, conversation=None passes R3.3
        shell = {'handle': 'term_sh', 'incarnation': 'inc-sh', 'agent': None, 'worktree': None, 'conversation': None, 'sleeping': False}
        self.assertIsNone(om.compare_drain_rows([shell], [dict(shell)], require_reboot_lineage=True))

    def test_a1_9_r1_preflight_fails_closed_on_incomplete_report_and_exceptions(self):
        # Real build_report shape: failed source + ok=False/complete=False -> check_seats_startable ok=False
        failed_report = {
            'ok': False, 'complete': False, 'seats': [],
            'sources': {'terminals': {'ok': False, 'code': 'orca_unavailable', 'detail': 'Orca down'}},
        }
        with patch.object(seat_report, 'build_report', return_value=failed_report):
            sr = seat_report.check_seats_startable()
        self.assertFalse(sr['ok'])
        self.assertTrue(sr['errors'])

        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            with patch.object(om, '_pod_holds', return_value=({}, {})), \
                 patch.object(om, '_maint_pod_hold_record', return_value=None), \
                 patch.object(om, '_read_pod_implement_hold', return_value=None), \
                 patch.object(seat_report, 'check_seats_startable', side_effect=RuntimeError('boom')):
                pre = om.preflight_drain_window(store, now=1000.0)
            self.assertFalse(pre['ok'])
            self.assertIn('seat_check_unavailable', {b['code'] for b in pre['blockers']})

    def test_a1_10_and_12_system_action_kind_and_restart_card_facts(self):
        msg = om.format_owner_restart_result(
            {'ok': True, 'roles': {'items': [{'label': 'Director', 'status': 'back', 'code': 'reconciled_live',
                                              'fenced': True, 'associated': True, 'seconds': 2}]},
             'analysts': {'items': []}, 'coordinators': {'items': []}},
            action='system', elapsed_minutes=6,
        )
        self.assertIn('dev is updated', msg)
        with patch('om_maintenance_inputs.load_plan', return_value={'plan': {'upgrades': ['linux 6.12.1', 'git 2.47']}}):
            facts = om.restart_card_facts(None, {'type': 'confirm', 'capability': 'dev.system.maintain',
                                                 'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}})
        self.assertEqual(facts.get('packages'), 2)
        self.assertTrue(facts.get('new_kernel'))

    def test_a2_2_effect_binding_one_tap_45m_window_narrow_bounds(self):
        t0 = 1_700_000_000.0
        now_box = [t0 + 16 * 60]
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            card_id = 'oq-' + '5' * 24
            op_id = 'op-2222bbbb3333'
            binding = {'down': False, 'runtime': 'rt-1', 'count': 1, 'names': ['Director'], 'digest': DIGEST, 'rows': [_row('term_dir1')]}
            args = {'plan_digest': PLAN_DIGEST, 'reboot': True}
            plan = {'capability': 'dev.system.maintain', 'args': args, 'facts': {'scope': 'system', 'reboot': True, 'boot_id': BOOT_A}}
            op_plan_digest = adm.plan_digest(plan)
            decision_val = {
                'type': 'confirm', 'capability': 'dev.system.maintain', 'args': args,
                'effect': decisions.confirm_row('dev.system.maintain', args)[1],
                'reason': 'One-tap update',
                'proposer': {'role': 'director', 'project': 'os', 'run': 'run_dir1',
                             'terminal': 'term_dir1', 'worktree': '/home/j3w1/dev/os'},
                'binding': binding, 'plan_digest': op_plan_digest,
            }
            card_row = {
                'id': card_id, 'kind': 'decision', 'decision_origin': 'owner-card', 'state': 'answered', 'epoch': 1,
                'created_at': t0, 'answered_at': t0 + 10.0, 'answer': 'Approve',
                'answer_source': {'date': t0 + 10.0}, 'confirm_operation': op_id,
                'card': {'status': 'sent', 'owner': '12345', 'sent_at': t0 + 1.0, 'message_date': t0 + 1.0},
                'decision': decision_val,
            }
            op_base = {
                'id': op_id, 'capability': 'dev.system.maintain', 'epoch': 1, 'state': 'running',
                'initiator': {'kind': 'owner-card'}, 'source': {'kind': 'owner-card', 'id': card_id},
                'client_ref': 'card:' + card_id, 'args': args, 'plan': plan, 'plan_digest': op_plan_digest,
                'drain_card': {'id': card_id, 'binding': binding},
                'steps': [{'n': 1, 'state': 'running'}],
            }
            cap = caps.get('dev.system.maintain')
            with patch.object(adm, 'read_policy', return_value=dict(adm.POLICY_DEFAULT, owner={'login': 'j3w1', 'github_id': 4242})), \
                 patch.object(adm, 'owner_telegram_id', return_value='12345'), \
                 patch.object(decisions, 'authentic', return_value=True), \
                 patch('om_owner_requests.Requests.get', return_value=card_row):
                admin = adm.Admin(store=store, registered={}, wall=lambda: now_box[0])
                # 16 min running -> goes on
                admin.effect_binding(op_base, cap)
                # 46 min running -> refused (card_stale)
                now_box[0] = t0 + 46 * 60
                with self.assertRaises(adm.Refusal) as c46:
                    admin.effect_binding(op_base, cap)
                self.assertEqual(c46.exception.code, 'card_stale')
                # 16 min not yet started (planned / no steps) -> refused (card_stale)
                now_box[0] = t0 + 16 * 60
                with self.assertRaises(adm.Refusal) as cplan:
                    admin.effect_binding(dict(op_base, state='planned', steps=[]), cap)
                self.assertEqual(cplan.exception.code, 'card_stale')
                # Other plan digest -> refused (card_changed)
                with self.assertRaises(adm.Refusal) as cdig:
                    admin.effect_binding(dict(op_base, plan_digest='sha256:' + 'f' * 64), cap)
                self.assertEqual(cdig.exception.code, 'card_changed')
                # Cancel at 16 min -> refused (stopped)
                with self.assertRaises(adm.Refusal) as ccan:
                    admin.effect_binding(dict(op_base, cancel={'by': 'owner'}), cap)
                self.assertEqual(ccan.exception.code, 'stopped')
                # Stop at 16 min -> refused (stopped)
                store.update_state(lambda s: s.__setitem__('mode', 'stopped'))
                with self.assertRaises(adm.Refusal) as cstop:
                    admin.effect_binding(op_base, cap)
                self.assertEqual(cstop.exception.code, 'stopped')

    def test_back_by_uses_twice_measured_clamped_5_to_20_while_suppress_stays_20m(self):
        t0 = 1_700_000_000.0
        for measured, expected_min in ((4, 8), (2, 5), (15, 20), (None, 20)):
            with self.subTest(measured=measured), tempfile.TemporaryDirectory() as tmp:
                store = _make_store(tmp)
                om.record_restart_progress(store, message_id=99, action='system', started_at=t0, op_id='op-b1b1b1b1b1b1')
                om._refresh_restart_progress(store, 'op-b1b1b1b1b1b1', now=t0)
                if measured is not None:
                    store.update_state(lambda s: s.__setitem__('last_restart_minutes', {'system': measured}))
                seen_back_by = []
                with patch.object(om, 'update_restart_progress', side_effect=lambda *a, **kw: (seen_back_by.append(kw.get('back_by')), {'ok': True})[1]):
                    ok = om._emit_restart_progress(store, 'op-b1b1b1b1b1b1', title='Restarting dev', steps=['✅ Done'],
                                                   back_by_ts=t0 + om.RESTART_SUPPRESS_MAX_S, kind='reboot', admin=Mock())
                self.assertTrue(ok)
                self.assertEqual(seen_back_by, [om._china_hhmm(t0 + expected_min * 60)])
                # Alert quiet time stays 20 minutes
                self.assertEqual(store.state()['restart_progress']['suppress_until'], t0 + om.RESTART_SUPPRESS_MAX_S)

    def test_a2_3_and_a2_5_clear_non_restarting_progress_and_busy_recovery_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            op_id = 'op-d5d5d5d5d5d5'
            om.record_restart_progress(store, message_id=77, action='system', started_at=1000.0, op_id=op_id)
            with patch.object(adm, 'read_policy', return_value=dict(adm.POLICY_DEFAULT)):
                admin = adm.Admin(store=store, registered={})
            admin._clear_non_restarting_progress({'id': op_id, 'capability': 'dev.system.maintain', 'state': 'failed', 'steps': []})
            self.assertIsNone(store.state().get('restart_progress'))

            # a2.5: orca_start status='busy' keeps one_tap_window waiting for recovery
            store.update_state(lambda s: (
                s.__setitem__('one_tap_window', {'op_id': op_id, 'boot_id': BOOT_A, 'started_at': 1000.0, 'reboot_dispatched': True}),
                s.__setitem__('orca_start', {'boot_id': BOOT_B, 'status': 'busy'}),
            ))
            with patch('om_core.boot_id', return_value=BOOT_B):
                res = om.reconcile_one_tap_holds(store, read=Mock(), clock=lambda: 1200.0)
            self.assertFalse(res['released'])
            self.assertEqual(res['reason'], 'waiting_for_recovery')

    def test_a5_1_and_a5_2_restart_suppression_and_no_duplicate_announcement_for_system_reboot(self):
        # a5.1: _RESTART_UNITS_BY_ACTION['system'] and restart_window_suppression for action='system'
        self.assertEqual(monitor._RESTART_UNITS_BY_ACTION.get('system'), monitor._RESTART_UNITS_BY_ACTION['reboot'])
        t0 = 1_700_000_000.0
        op_id = 'op-a5a5a5a5a5a5'
        op_run = {'id': op_id, 'capability': 'dev.system.maintain', 'state': 'running',
                  'args': {'plan_digest': PLAN_DIGEST, 'reboot': True}, 'plan': {'facts': {'boot_id': BOOT_A}}}
        # Before reboot dispatch (restarting_at=None during packages): no suppression
        ctx_pkg = {'now': t0 + 60, 'restart_op': op_run,
                   'restart_progress': {'op': op_id, 'action': 'system', 'started_at': t0, 'suppress_until': t0 + 1200, 'pre_boot_id': BOOT_A}}
        self.assertIsNone(monitor.restart_window_suppression(ctx_pkg))
        # After reboot dispatch / settled succeeded on new boot before result sent: suppresses reboot units
        op_ok = dict(op_run, state='succeeded')
        ctx_reboot = {'now': t0 + 120, 'restart_op': op_ok,
                      'restart_progress': {'op': op_id, 'action': 'system', 'started_at': t0, 'restarting_at': t0 + 90,
                                           'suppress_until': t0 + 1290, 'pre_boot_id': BOOT_A},
                      'orca_start': {'boot_id': BOOT_A, 'sent': 'old', 'at': t0 + 100}}
        sup = monitor.restart_window_suppression(ctx_reboot)
        self.assertIsNotNone(sup)
        self.assertIn('orca/', sup[0])
        # Once new boot sent its seat-recovery result: suppression releases immediately
        ctx_done = dict(ctx_reboot, orca_start={'boot_id': BOOT_B, 'sent': 'new-digest', 'at': t0 + 115})
        self.assertIsNone(monitor.restart_window_suppression(ctx_done))

        # a5.2: announcement() returns None for rebooted dev.system.maintain(reboot=True) succeeded,
        # but still announces non-rebooted (rebooted=False) and failed runs.
        base_op = {'id': op_id, 'capability': 'dev.system.maintain', 'state': 'succeeded', 'notices': True,
                   'initiator': {'kind': 'owner-card'}, 'args': {'plan_digest': PLAN_DIGEST, 'reboot': True},
                   'verdict': 'packages updated and reboot requested', 'steps': [{'n': 1, 'native': {'rebooted': True}}]}
        self.assertIsNone(adm.announcement(base_op))
        no_reboot_op = dict(base_op, verdict='no reboot needed', steps=[{'n': 1, 'native': {'rebooted': False}}])
        self.assertIsNotNone(adm.announcement(no_reboot_op))
        failed_op = dict(base_op, state='failed', verdict='install failed', steps=[{'n': 1}])
        self.assertIsNotNone(adm.announcement(failed_op))


class TestPodImplementHold479(unittest.TestCase):
    """#479: _read_pod_implement_hold reads `pod config --json` and reports unreadable/unexpected answers."""

    @staticmethod
    def _pod_config_payload(*, status='ok', role_holds=()):
        return {
            'path': '/home/j3w1/.config/pod/config.yaml',
            'capabilities': {'folder_no_delivery': True},
            'status': status,
            'enabled': ['antigravity/gemini-4-neon/medium'],
            'preferred': None,
            'pinned': None,
            'merge_authorization': 'coordinator',
            'review_cap': 2,
            'review_auto_round': True,
            'review_agents': ['codex', 'antigravity', 'claude'],
            'paused_agents': [],
            'soft_drained_agents': [],
            'role_holds': list(role_holds),
            'max_active_workers': 24,
            'max_active_workers_by_role': {'implement': 16, 'review': 8},
            'default_profiles': {'implement': 'build-fast', 'review': 'review-fast', 'investigate': 'scout'},
            'profiles': {},
            'authorization_verifier': 'configured',
        }

    def _run_preflight_with_subprocess(self, run_mock):
        with tempfile.TemporaryDirectory() as tmp:
            store = _make_store(tmp)
            with patch.object(om.os, 'geteuid', return_value=om.os.getuid() or 1), \
                 patch.object(om.subprocess, 'run', run_mock), \
                 patch.object(om, '_pod_holds', return_value=({}, {})), \
                 patch.object(om, '_maint_pod_hold_record', return_value=None), \
                 patch.object(om, '_check_hermes_blocked', return_value=None), \
                 patch.object(seat_report, 'check_seats_startable', return_value={
                     'ok': True, 'unstartable': [], 'errors': [], 'model_drifted': [], 'inactive': [],
                 }):
                return om.preflight_drain_window(store, now=1000.0)

    def test_c1_hold_appears_and_no_hold_omits_notice_using_real_command_words(self):
        import om_core
        import om_hermes_broker as hb

        held_payload = self._pod_config_payload(
            role_holds=[{'role': 'implement', 'owner': 'j3w1', 'reason': 'maintenance freeze'}],
        )
        run_held = Mock(return_value=subprocess.CompletedProcess(
            args=[om_core.pod_bin(), 'config', '--json'],
            returncode=0,
            stdout=json.dumps(held_payload),
            stderr='',
        ))
        res_held = self._run_preflight_with_subprocess(run_held)
        self.assertTrue(res_held['ok'])
        self.assertEqual(run_held.call_args.args[0], [om_core.pod_bin(), 'config', '--json'])
        self.assertNotIn('models', run_held.call_args.args[0])
        hold_notices = [n for n in res_held['notices'] if n['code'] == 'pod_implement_hold']
        self.assertEqual(len(hold_notices), 1)
        self.assertIn('held by j3w1: maintenance freeze', hold_notices[0]['detail'])

        # Without an implement hold (empty role_holds or only a review hold): no notice.
        for holds in ([], [{'role': 'review', 'owner': 'j3w1', 'reason': 'review pause'}]):
            run_clear = Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'],
                returncode=0,
                stdout=json.dumps(self._pod_config_payload(role_holds=holds)),
                stderr='',
            ))
            res_clear = self._run_preflight_with_subprocess(run_clear)
            self.assertTrue(res_clear['ok'])
            self.assertEqual(run_clear.call_args.args[0], [om_core.pod_bin(), 'config', '--json'])
            self.assertEqual([n for n in res_clear['notices'] if n['code'] == 'pod_implement_hold'], [])

        # Root execution uses confined owner_unit with hb.pod_command('config', '--json') and kind='observe'.
        owner_unit_mock = Mock(return_value=(0, json.dumps(held_payload).encode('utf-8'), b''))
        with patch.object(om.os, 'geteuid', return_value=0), \
             patch.object(hb, 'owner_unit', owner_unit_mock):
            detail = om._read_pod_implement_hold()
        self.assertIsNotNone(detail)
        self.assertIn('held by j3w1: maintenance freeze', detail)
        argv = owner_unit_mock.call_args.args[0]
        self.assertEqual(argv, hb.pod_command('config', '--json'))
        self.assertEqual(argv[-2:], ['config', '--json'])
        self.assertNotIn('models', argv)
        self.assertEqual(owner_unit_mock.call_args.kwargs.get('kind'), 'observe')

    def test_c2_error_timeout_and_unexpected_answers_report_could_not_be_read(self):
        import om_core
        import om_hermes_broker as hb
        import om_pod_reads

        cases = [
            ('nonzero_exit', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=2, stdout='', stderr='boom'))),
            ('timeout', Mock(side_effect=subprocess.TimeoutExpired(
                cmd=[om_core.pod_bin(), 'config', '--json'], timeout=15))),
            ('os_error', Mock(side_effect=OSError('pod missing'))),
            ('empty_stdout', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0, stdout='', stderr=''))),
            ('malformed_json', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0, stdout='{bad json', stderr=''))),
            ('duplicate_key', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0,
                stdout='{"status":"ok","role_holds":[],"role_holds":[]}', stderr=''))),
            ('non_object_json', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0, stdout='[]', stderr=''))),
            ('status_invalid', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0,
                stdout=json.dumps(self._pod_config_payload(status='invalid', role_holds=[])), stderr=''))),
            ('status_absent', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0,
                stdout=json.dumps(self._pod_config_payload(status='absent', role_holds=[])), stderr=''))),
            ('missing_role_holds', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0,
                stdout=json.dumps({'status': 'ok'}), stderr=''))),
            ('malformed_role_hold_entry', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0,
                stdout=json.dumps(self._pod_config_payload(role_holds=[{'role': 'implement'}])), stderr=''))),
            ('oversized_output', Mock(return_value=subprocess.CompletedProcess(
                args=[om_core.pod_bin(), 'config', '--json'], returncode=0,
                stdout='{"status":"ok","role_holds":[],"pad":"' + ('a' * om_pod_reads.LIMIT) + '"}', stderr=''))),
        ]
        for label, run_mock in cases:
            with self.subTest(case=label):
                res = self._run_preflight_with_subprocess(run_mock)
                self.assertTrue(res['ok'])
                hold_notices = [n for n in res['notices'] if n['code'] == 'pod_implement_hold']
                self.assertEqual(len(hold_notices), 1, label)
                self.assertIn('could not be read', hold_notices[0]['detail'].lower(), label)

        # Root execution errors/timeouts also report "could not be read".
        for label, exc in (
            ('root_timeout', subprocess.TimeoutExpired(cmd=['pod', 'config', '--json'], timeout=15)),
            ('root_cleanup_unknown', hb.ReadCleanupUnknown('unit-1')),
            ('root_refusal', hb.Refusal('denied', 'denied')),
        ):
            with self.subTest(case=label), \
                 patch.object(om.os, 'geteuid', return_value=0), \
                 patch.object(hb, 'owner_unit', side_effect=exc):
                detail = om._read_pod_implement_hold()
                self.assertIsNotNone(detail, label)
                self.assertIn('could not be read', detail.lower(), label)


if __name__ == '__main__':
    unittest.main()
