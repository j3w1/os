"""Read-only fallback scenarios and launch evidence."""

import support  # noqa: F401
import copy
import io
import json
import unittest

import ce_fallback_drill as drill
import ce_pod_reads as pod

NOW = 1797190900
NEON = 'antigravity/gemini-4-neon/medium'
SONNET = 'antigravity/claude-sonnet-5-5/medium'
HYDROGEN = 'antigravity/gemini-4-hydrogen/medium'
SOL = 'codex/gpt-6.2-sol/medium'


def pool(remaining):
    return {'state': 'ok', 'available': True, 'updated_at': NOW,
            'weekly': {'used_percent': 100 - remaining, 'resets_at': NOW + 3600}}


class FallbackDrillTests(unittest.TestCase):
    def test_coordinator_history_keeps_reservations_and_skips_ambiguous_launches(self):
        import os
        import pathlib
        import tempfile
        from unittest.mock import patch
        from test_coordinator_recovery_1166 import _binding, write_receipt

        with tempfile.TemporaryDirectory() as tmp, patch.object(drill.c, 'HOME', pathlib.Path(tmp)), \
                patch.object(drill.c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(drill.roles, 'CLAUDE_STATUS_DIR', pathlib.Path(tmp) / 'status'):
            wt = pathlib.Path(tmp) / 'worktrees/os/issue-393'
            wt.mkdir(parents=True)
            neon, astra, opus = self.tiers['standard']
            sol = dict(astra, model='gpt-6.2-sol')

            def launch(handle, route, **bound):
                return write_receipt(wt, _binding(handle, str(wt)), route, **bound)

            with patch.object(drill.roles, 'coordinator_route_tier', return_value=None):
                launch('term_reserved', astra, reserved_tier='complex')
                for step in (neon, sol, opus):
                    launch('term_' + step['agent'], step)
                unknown = launch('term_unknown', astra)
            history, complete = drill._coordinator_history(unknown.stat().st_mtime + 1)
            self.assertFalse(complete)
            self.assertIn(('coordinator-complex', drill._label(astra)), history)
            self.assertNotIn(('coordinator-standard', drill._label(astra)), history)
            for step in (neon, sol, opus):
                self.assertIn(('coordinator-standard', drill._label(step)), history)

    def setUp(self):
        self.tiers, self.projected = drill._coordinator_chains()
        self.config = {
            'status': 'ok', 'path': str(drill.quota.POD_CONFIG_DEFAULT),
            'preferred': None, 'pinned': None, 'paused_agents': [], 'soft_drained_agents': [],
            'enabled': [SONNET, HYDROGEN] + [drill._label(route) for chain in self.tiers.values() for route in chain],
            'profiles': {name: {'role': 'investigate', 'routes': [SONNET, SOL, HYDROGEN]}
                         for name in drill.PROFILES},
        }
        self.snapshot = {'ok': True, 'pools': {
            'codex': dict(pool(0), extra_usage={'enabled': True, 'balance': 10}),
            'agy-claude': pool(50), 'agy-gemini': pool(75), 'claude-max': pool(40),
        }}

    def report(self, claude_reading=None):
        return drill.build_report(self.config, self.snapshot, tiers=self.tiers,
                                  complex_projected=self.projected, now=NOW,
                                  history={('scout-fast', HYDROGEN): NOW - 60},
                                  claude_reading=claude_reading)

    def test_scenarios_leave_inputs_intact_and_report_live_zero_separately(self):
        before = copy.deepcopy((self.config, self.snapshot))
        report = self.report()
        self.assertEqual((self.config, self.snapshot), before)
        self.assertEqual(report['observed_codex']['weekly'], 0)
        self.assertTrue(report['observed_codex']['available'])
        expected = {'coordinator-standard', 'coordinator-complex', *drill.PROFILES}
        standard, both = ({row['role']: row for row in scenario['roles']}
                          for scenario in report['scenarios'])
        self.assertEqual(set(standard), expected)
        self.assertEqual(set(both), expected)
        self.assertEqual(standard['coordinator-standard']['landing']['route'], NEON)
        self.assertEqual(standard['coordinator-complex']['landing']['route'], 'antigravity/gemini-4-neon/high')
        self.assertEqual(standard['scout-fast']['landing']['route'], SONNET)
        self.assertEqual(both['scout-fast']['landing']['route'], HYDROGEN)
        self.assertIsNotNone(both['scout-fast']['landing']['last_launch'])

    def test_disabled_route_and_live_hold_preserve_reason_and_landing(self):
        self.config['paused_agents'] = ['agy-claude']
        self.config['enabled'].remove(NEON)
        by_role = {row['role']: row for row in self.report()['scenarios'][0]['roles']}
        self.assertEqual(by_role['scout-fast']['first_after_simulated_outage']['reasons'], ['pod_paused'])
        self.assertEqual(by_role['scout-fast']['landing']['route'], HYDROGEN)
        standard = by_role['coordinator-standard']
        self.assertEqual(standard['first_after_simulated_outage']['reasons'], ['route_disabled'])
        self.assertEqual(standard['landing']['route'], 'claude/claude-opus-5-6/medium')

    def test_claude_quota_never_holds_other_providers(self):
        expected = [[row['landing'] for row in scenario['roles']] for scenario in self.report()['scenarios']]
        for remaining in (15, 1, 0):
            self.snapshot['pools']['claude-max'] = pool(remaining)
            with self.subTest(remaining=remaining):
                self.assertEqual([[row['landing'] for row in scenario['roles']]
                                  for scenario in self.report()['scenarios']], expected)

    def test_codex_outage_with_held_gemini_uses_claude_until_it_is_empty(self):
        self.config['paused_agents'] = ['agy-gemini']
        self.config['profiles']['scout-fast']['routes'] = [SOL, 'claude/claude-opus-5-5/medium']
        self.config['enabled'].append('claude/claude-opus-5-5/medium')
        for remaining in (15, 10, 1, 0):
            self.snapshot['pools']['claude-max'] = pool(remaining)
            rows = {row['role']: row for row in self.report()['scenarios'][0]['roles']}
            with self.subTest(remaining=remaining):
                if remaining:
                    self.assertEqual(rows['coordinator-standard']['landing']['route'], 'claude/claude-opus-5-6/medium')
                    self.assertEqual(rows['scout-fast']['landing']['route'], 'claude/claude-opus-5-5/medium')
                else:
                    self.assertIsNone(rows['coordinator-standard']['landing'])
                    self.assertEqual(rows['scout-fast']['first_after_simulated_outage']['reasons'],
                                     ['claude_quota_exhausted'])

    def test_pin_holds_when_its_provider_is_simulated_unavailable(self):
        self.config['enabled'].append(SOL)
        self.config['pinned'] = SOL
        for scenario in self.report()['scenarios']:
            workers = [row for row in scenario['roles'] if row['role'] in drill.PROFILES]
            self.assertTrue(all(row['reason'] == 'no_route_in_scenario' for row in workers))
        self.assertEqual(self.config['pinned'], SOL)

    def test_anthropic_review_pin_blocks_and_normal_chain_defers_it(self):
        self.config['profiles']['review-fast'] = {'role': 'review', 'routes': [SONNET, NEON]}
        self.config['anthropic_routes'] = [SONNET]
        row = next(row for row in self.report()['scenarios'][0]['roles'] if row['role'] == 'review-fast')
        self.assertEqual(row['landing']['route'], NEON)
        self.config['pinned'] = SONNET
        row = next(row for row in self.report()['scenarios'][0]['roles'] if row['role'] == 'review-fast')
        self.assertIsNone(row['landing'])
        self.assertIn('reviewer_agent_not_allowed', row['first_after_simulated_outage']['reasons'])

    def test_stale_codex_and_missing_claude_window_hold_only_their_own_steps(self):
        self.snapshot['pools']['codex']['updated_at'] = NOW - 601
        del self.snapshot['pools']['claude-max']
        report = self.report()
        self.assertIsNone(report['observed_codex']['weekly'])
        self.assertEqual(report['observed_codex']['credits'], 'unknown')
        rows = {row['role']: row for row in report['scenarios'][0]['roles']}
        self.assertEqual(rows['coordinator-standard']['landing']['route'], NEON)
        self.config['paused_agents'] = ['agy-gemini']
        rows = {row['role']: row for row in self.report()['scenarios'][0]['roles']}
        self.assertIsNone(rows['coordinator-standard']['landing'])
        step = drill.quota.assess_coordinator_step(self.tiers['standard'][2], quota_snapshot=self.snapshot, now=NOW)
        self.assertEqual(step['reasons'], ['claude_quota_unreadable'])

    def test_claude_week_whose_reset_passed_counts_as_just_reset(self):
        # #1297: minutes after the weekly reset the last reading still named the old week, and every start refused.
        quota, route = drill.quota, self.tiers['standard'][2]
        spent = {'used_percent': 100.0, 'resets_at': NOW - 5, 'expired': True}

        def step(**change):
            self.snapshot['pools']['claude-max'] = {**pool(0), 'available': False, 'state': 'expired',
                                                    'code': 'window_expired', 'weekly': spent, **change}
            return quota.assess_coordinator_step(route, quota_snapshot=self.snapshot, now=NOW)['reasons']

        self.assertEqual(step(), [])
        info = quota._claude_weekly_from_sources(None, self.snapshot, NOW)
        self.assertEqual((info['stage'], info['remaining_percent'], info['resets_at']), ('healthy', 100.0, None))
        for change in ({'stale': True}, {'updated_at': NOW - 601}, {'code': 'window_missing'},
                       {'weekly': dict(spent, used_percent=None)}, {'weekly': dict(spent, resets_at=float('nan'))}):
            with self.subTest(change=change):
                self.assertEqual(step(**change), ['claude_quota_unreadable'])
        self.assertEqual(step(available=True, state='ok', code=None,
                              weekly=dict(spent, resets_at=NOW + 5, expired=False)), ['claude_quota_exhausted'])

        def direct(resets_at, observed_at=NOW - 5):
            return quota.assess_claude({'reading': {'observed_at': observed_at, 'windows': {
                'seven_day': {'used_percentage': 100.0, 'resets_at': resets_at}}}}, now=NOW)['stage']

        self.assertEqual([direct(NOW - 1), direct(NOW + 1), direct(NOW - 1, NOW - 601)],
                         ['healthy', 'hard_handoff', 'unknown'])

    def test_direct_claude_reading_cannot_replace_shared_coordinator_snapshot(self):
        self.snapshot = {'ok': False, 'code': 'timeout'}
        expected = 'coordinator_quota_unreadable'
        for remaining in (40, 1):
            claude = {'state': 'ok', 'received_at': NOW,
                      'windows': {'seven_day': pool(remaining)['weekly']}}
            selector = drill.quota.select_coordinator_route(quota_snapshot=self.snapshot,
                                                           claude_reading=claude, now=NOW)
            self.assertEqual(selector['code'], expected)
            for scenario in self.report(claude)['scenarios']:
                for row in scenario['roles'][:2]:
                    self.assertIsNone(row['landing'])
                    self.assertEqual(row['first_after_simulated_outage']['reasons'][0], expected)

    def test_history_requires_confirmed_effective_dispatch(self):
        entries = [
            {'kind': 'objective', 'id': 'issue-1084', 'at': '2026-12-13T00:00:00Z'},
            {'kind': 'assignment', 'id': 'a1', 'profile': 'scout-fast', 'route': SONNET},
            {'kind': 'assignment', 'id': 'a1', 'dispatch': 'dispatch_1', 'effective': HYDROGEN,
             'at': '2026-12-13T00:10:00Z'},
            {'kind': 'assignment', 'id': 'a2', 'profile': 'scout-fast', 'route': HYDROGEN,
             'dispatch': 'dispatch_2', 'at': '2026-12-13T00:30:00Z'},
            {'kind': 'assignment', 'id': 'a3', 'profile': 'scout-fast', 'route': HYDROGEN,
             'dispatch': 'dispatch_3', 'effective_seen': True, 'at': '2026-12-13T00:45:00Z'},
            {'kind': 'assignment', 'id': 'a3', 'void': True},
            {'kind': 'assignment', 'id': 'a4', 'profile': 'scout-fast', 'route': HYDROGEN,
             'dispatch': 'dispatch_4', 'effective_seen': True, 'at': '2026-12-13T01:00:00Z'},
            {'kind': 'fact', 'fact': 'result', 'assignment': 'a4', 'decision': 'refused',
             'refusal': 'provider_refusal'},
            {'kind': 'assignment', 'id': 'a5', 'profile': 'scout-fast', 'route': HYDROGEN,
             'follows': 'a4', 'dispatch': 'dispatch_5', 'effective_seen': True, 'at': '2026-12-13T01:10:00Z'},
        ]
        data = ''.join(json.dumps(row) + '\n' for row in entries).encode()
        observed = pod.fold_objective_stream(io.BytesIO(data), include_launches=True)
        self.assertEqual(observed['launches'], [
            {'profile': 'scout-fast', 'route': HYDROGEN, 'at': '2026-12-13T00:10:00Z'},
            {'profile': 'scout-fast', 'route': HYDROGEN, 'at': '2026-12-13T01:00:00Z'},
        ])
        self.assertNotIn('launches', pod.fold_objective_stream(io.BytesIO(data)))


if __name__ == '__main__':
    unittest.main()
