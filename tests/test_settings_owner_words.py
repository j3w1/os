"""Red-first regression tests for configured owner name in coordinator switch words (os#2)."""
from __future__ import annotations

import contextlib
import io
import pathlib
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_coordinator_launch as launch
import om_core
import om_settings


def _snap(owner_name: str) -> dict[str, str]:
    return {
        'machine_name': 'anvil',
        'owner_name': owner_name,
        'linux_user': 'alex',
        'home': '/srv/alex',
        'github_user': 'alex-dev',
    }


class CoordinatorSwitchOwnerWordsTests(unittest.TestCase):
    def setUp(self):
        self.worktree = str(om_core.HOME / 'worktrees' / 'os' / 'issue-1095')

    def test_configured_owner_name_and_word_owner_accepted(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap('Alex')):
            for verb in ('approved', 'confirmed', 'authorized'):
                with self.subTest(verb=verb):
                    self.assertTrue(
                        launch._is_valid_switch_clause(
                            f'Alex {verb} switching coordinator to astra high for #1095',
                            None,
                            worktree=self.worktree,
                        )
                    )
            self.assertTrue(
                launch._is_valid_switch_clause(
                    'alex approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )
            self.assertTrue(
                launch._is_valid_switch_clause(
                    'owner approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )

    def test_other_name_and_builtin_name_rejected(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap('Alex')):
            self.assertFalse(
                launch._is_valid_switch_clause(
                    'bob approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )
            self.assertFalse(
                launch._is_valid_switch_clause(
                    'j3w1 approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )

    def test_special_chars_in_owner_name_are_escaped(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap('alex.v-1')):
            self.assertTrue(
                launch._is_valid_switch_clause(
                    'alex.v-1 approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )
            self.assertFalse(
                launch._is_valid_switch_clause(
                    'alexXv-1 approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )
            self.assertFalse(
                launch._is_valid_switch_clause(
                    'alex.v_1 approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )
            self.assertFalse(
                launch._is_valid_switch_clause(
                    'j3w1 approved switching coordinator to astra high for #1095',
                    None,
                    worktree=self.worktree,
                )
            )


class CoordinatorLaunchConfiguredSettingsTextsTests(unittest.TestCase):
    def test_designer_brief_header_uses_configured_owner_and_keeps_theme(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap('Alex')):
            header = launch._designer_permanent_brief_header()
        self.assertIn('Use another theme only when Alex names it.', header)
        self.assertNotIn('when j3w1 names it', header)
        self.assertIn('[j3w1 Theme](https://claude.ai/artifact/AcZdVeyAGUPwQCNfQQa2dX)', header)
        self.assertIn('The j3w1 theme is dark only and has no light mode.', header)
        self.assertIsInstance(launch.DESIGNER_PERMANENT_BRIEF_HEADER, str)
        self.assertTrue(launch.DESIGNER_PERMANENT_BRIEF_HEADER)

    def test_refusal_hints_and_print_refusal_use_configured_settings(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap('Alex')):
            ev = launch._refusal_hint('coordinator_owner_evidence_required')
            root_hint = launch._refusal_hint('analyst_root_invalid')
            ws_hint = launch._refusal_hint('analyst_workspace_invalid')
            self.assertIn('from Alex.', ev)
            self.assertNotIn('j3w1', ev)
            self.assertIn('/srv/alex/.local/share/ce-dev-analysts', root_hint)
            self.assertIn('owned by alex', root_hint)
            self.assertNotIn('j3w1', root_hint)
            self.assertIn('/srv/alex/.local/share/ce-dev-analysts', ws_hint)
            self.assertNotIn('j3w1', ws_hint)
            self.assertEqual(launch._refusal_hint('coordinator_active'), launch.REFUSAL_HINTS['coordinator_active'])

            keys = list(launch.REFUSAL_HINTS)
            self.assertEqual(
                keys[keys.index('coordinator_owner_evidence_required'):keys.index('analyst_workspace_invalid') + 1],
                [
                    'coordinator_owner_evidence_required',
                    'coordinator_owner_evidence_invalid',
                    'coordinator_run_standing',
                    'coordinator_owner_card_unverified',
                    'seat_browser_scope_fixed',
                    'analyst_root_invalid',
                    'analyst_workspace_invalid',
                ],
            )

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                launch._print_refusal('analyst_root_invalid')
            printed = err.getvalue()
            self.assertIn('/srv/alex/.local/share/ce-dev-analysts', printed)
            self.assertIn('owned by alex', printed)
            self.assertNotIn('j3w1', printed)

    def test_resume_coordinator_out_of_chain_refusals_use_configured_owner(self):
        wt = pathlib.Path(om_core.HOME / 'worktrees' / 'os' / 'issue-1095')
        pane = {
            'terminal': {'handle': 'term_1', 'tabId': 'tab1', 'leafId': 'leaf1'},
            'is_holder': True,
            'idle': True,
            'booting': False,
            'agent': 'antigravity',
            'route': {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'},
            'placement': {'worktreeId': 'wt_1', 'tabId': 'tab1', 'leafId': 'leaf1'},
        }
        status = {'objective': 'issue-1095', 'state': 'open', 'run': 'run_1095', 'coordinator_refusals': []}
        with (
            patch.object(om_settings, 'core_snapshot', return_value=_snap('Alex')),
            patch.object(launch, '_normalize_coordinator_worktree', return_value=wt),
            patch.object(launch, 'direct_worktree', return_value=('os', 'issue-1095')),
            patch.object(launch, '_is_registered_repo', return_value=True),
            patch.object(launch, '_verify_pod_route_enabled', return_value=None),
            patch.object(launch, '_coordinator_worktree_lock', return_value=contextlib.nullcontext()),
            patch.object(launch, '_read_open_coordinator_run',
                         return_value=({'id': 'run_1095', 'tasks': [], 'dispatches': []}, 'term_1', 'tab1:leaf1')),
            patch.object(launch, '_worktree_coordinator_panes', return_value=([pane], [])),
            patch.object(launch, '_valid_coordinator_placement', return_value=True),
            patch.object(launch, 'coordinator_terminal_binding', return_value={'tabId': 'tab1', 'leafId': 'leaf1'}),
            patch.object(launch, '_shared_run_switch_warning', return_value=''),
            patch.object(launch, '_route_switch_finished_dispatches', return_value=[]),
            patch.object(launch, '_route_switch_has_pending_pod_work', return_value=False),
            patch.object(launch, '_seat_pending_pod_work', return_value=False),
            patch.object(launch, 'reserved_role_worktree_reason', return_value=None),
            patch.object(launch, '_coordinator_objective_tier_inputs', return_value=('standard', ())),
            patch.object(launch, '_require_coordinator_complex_label', return_value=None),
        ):
            common = dict(
                route='codex/gpt-6.2-sol/high',
                native=object(),
                pod_status_reader=lambda _: status,
                pod_config_reader=lambda: {'agents': {}, 'models': {}},
                lead_verifier=lambda _: 'run_lead_dev',
            )
            with self.assertRaises(launch.Refused) as no_ev:
                launch.resume_coordinator(wt, **common)
            self.assertEqual(no_ev.exception.code, 'coordinator_owner_evidence_required')
            self.assertIn('from Alex.', no_ev.exception.detail)
            self.assertNotIn('j3w1', no_ev.exception.detail)

            def _bad_card(*_args, **_kwargs):
                raise launch.Refused('coordinator_owner_card_unverified', detail='bad card.')

            with self.assertRaises(launch.Refused) as bad_card:
                launch.resume_coordinator(
                    wt,
                    owner_card='oq-' + 'a' * 24,
                    owner_card_verifier=_bad_card,
                    **common,
                )
            self.assertEqual(bad_card.exception.code, 'coordinator_owner_card_unverified')
            self.assertIn('Alex must have answered it', bad_card.exception.detail)
            self.assertNotIn('j3w1', bad_card.exception.detail)

    def test_close_analyst_cli_usage_uses_configured_owner(self):
        err = io.StringIO()
        with (
            patch.object(om_settings, 'core_snapshot', return_value=_snap('Alex')),
            contextlib.redirect_stderr(err),
        ):
            rc = launch._close_analyst_cli([])
        self.assertEqual(rc, launch.USAGE)
        self.assertIn("--words 'Alex authorization'", err.getvalue())
        self.assertNotIn('j3w1', err.getvalue())


if __name__ == '__main__':
    unittest.main()
