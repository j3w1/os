"""Red-first regression tests for configured owner name in coordinator switch words (os#2)."""
from __future__ import annotations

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


if __name__ == '__main__':
    unittest.main()
