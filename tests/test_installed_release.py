"""The installed-release reads the release tools, Watch and the coordinator restart share.

The clean and idle checks decide whether a release-cut folder may be removed, so they run against real
temporary Git repositories. Never touches live worktrees, Pod, Orca or GitHub.
"""
from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

import support  # noqa: F401 - puts kit/lib on the path

import om_auto_install as auto_install
import om_installed_release as release

class InstalledReleaseTests(unittest.TestCase):
    def test_only_a_whole_release_record_is_read(self):
        good = {'version': '5.0.589', 'source_commit': 'a' * 40, 'source_tree': 'b' * 40}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'release.json'
            path.write_text(json.dumps(good))
            self.assertEqual(release.read_installed_release(path), good)
            for bad in ({**good, 'version': '5.0'}, {**good, 'source_commit': 'main'}, {**good, 'source_tree': 'x'}, []):
                with self.subTest(bad), self.assertRaises(release.SweepRefused):
                    path.write_text(json.dumps(bad))
                    release.read_installed_release(path)

    def test_issue_references_come_from_this_version_and_repository(self):
        self.assertEqual(release.release_issue_references(
            'j3w1/os', '5.0.2', '## 5.0.2\n- One (#12)\n\n## 5.0.1\n- Old (#11)\n',
            'Release 5.0.2: more (#13), j3w1/pod#14'), {12, 13})


def _clear_inputs(**overrides) -> auto_install.InstallInputs:
    base = dict(
        stage='pre_download',
        admin_state={'mode': 'normal', 'installs': {'state': 'on', 'since': 1_700_000_000.0, 'by': 'owner-ssh'}},
        store_foreign=False,
        hold_active=False,
        cut_origin_verified=True,
        archive_verified=True,
        layout_compatible=True,
        installed_version='5.0.589',
        target_version='5.0.590',
        failed_versions=(),
        reversed_versions=(),
        disk_space_ok=True,
        hand_edited_files=(),
        requires_reboot=False,
        irreversible_layout_change=False,
        requires_spending=False,
        changes_passwords=False,
        risks_data_loss=False,
        changed_files={'kit/lib/om_install.py': 'sha-a', 'README.md': 'sha-b'},
        protected_files=('kit/lib/om_install.py',),
        deep_reviewed_files={'kit/lib/om_install.py': 'sha-a'},
        install_in_progress=False,
        cut_in_progress=False,
        hermes_backup_in_progress=False,
        maintenance_in_progress=False,
        reboot_in_progress=False,
        recovery_in_progress=False,
        neighbour_blocker=None,
        browser_busy=False,
        hermes_restart_needed=False,
    )
    base.update(overrides)
    return auto_install.InstallInputs(**base)


class AutoInstallDecisionTests(unittest.TestCase):
    def test_clear_inputs_allow_install_in_both_stages_and_surface_restart_notes(self):
        for stage in ('pre_download', 'in_lock'):
            decision = auto_install.decide(_clear_inputs(stage=stage))
            self.assertEqual(decision.action, 'install')
            self.assertTrue(decision.allow_install)
            self.assertEqual(decision.reasons, ())
            self.assertFalse(decision.defer_browser_restart)
            self.assertFalse(decision.restart_hermes)

        noted = auto_install.decide(_clear_inputs(browser_busy=True, hermes_restart_needed=True))
        self.assertEqual(noted.action, 'install')
        self.assertTrue(noted.defer_browser_restart)
        self.assertTrue(noted.restart_hermes)

        era_upgrade = auto_install.decide(_clear_inputs(installed_version='5.0.630', target_version='0.6.643'))
        self.assertEqual(era_upgrade.action, 'install')
        self.assertEqual(era_upgrade.reasons, ())

    def test_all_unknown_inputs_refuse_and_return_every_unknown_reason(self):
        decision = auto_install.decide(auto_install.InstallInputs())
        self.assertEqual(decision.action, 'refuse')
        self.assertFalse(decision.allow_install)
        codes = set(decision.codes())
        self.assertGreaterEqual(len(codes), 25)
        for expected in (
            'stage_unknown', 'store_foreign_unknown', 'setting_unknown', 'hold_unknown',
            'origin_unknown', 'archive_unknown', 'layout_unknown', 'disk_space_unknown',
            'installed_version_unknown', 'target_version_unknown',
            'failed_versions_unknown', 'reversed_versions_unknown',
            'hand_edits_unknown', 'reboot_unknown', 'irreversible_layout_unknown',
            'spending_unknown', 'password_change_unknown', 'data_loss_unknown',
            'changed_files_unknown', 'protected_files_unknown', 'deep_review_unknown',
            'install_in_progress_unknown', 'cut_in_progress_unknown',
            'hermes_backup_unknown', 'maintenance_unknown',
            'reboot_in_progress_unknown', 'recovery_unknown',
            'neighbour_unknown', 'browser_state_unknown', 'hermes_state_unknown',
        ):
            self.assertIn(expected, codes)

    def test_invalid_inputs_object_refuses(self):
        for bad in (None, {}, 'inputs'):
            with self.subTest(bad=bad):
                decision = auto_install.decide(bad)
                self.assertEqual(decision.action, 'refuse')
                self.assertEqual(decision.codes(), ('inputs_invalid',))

    def test_single_refusal_conditions(self):
        cases = [
            ('after_exchange', {'stage': 'after_exchange'}, 'after_exchange'),
            ('bad_stage', {'stage': 'later'}, 'stage_unknown'),
            ('store_foreign', {'store_foreign': True}, 'store_foreign'),
            ('setting_missing', {'admin_state': None}, 'setting_unknown'),
            ('setting_off', {'admin_state': {'mode': 'normal', 'installs': {'state': 'off'}}}, 'setting_off'),
            ('setting_absent', {'admin_state': {'mode': 'normal'}}, 'setting_off'),
            ('setting_invalid', {'admin_state': {'mode': 'normal', 'installs': {'state': 'on', 'since': -1}}}, 'setting_off'),
            ('stop_pre_download', {'stage': 'pre_download', 'admin_state': {'mode': 'stopped', 'installs': {'state': 'on'}}}, 'stop_active'),
            ('stop_in_lock', {'stage': 'in_lock', 'hold_active': True}, 'hold_active'),
            ('mode_invalid', {'admin_state': {'mode': 'weird', 'installs': {'state': 'on'}}}, 'mode_unknown'),
            ('origin_unverified', {'cut_origin_verified': False}, 'origin_unverified'),
            ('archive_unverified', {'archive_verified': False}, 'archive_unverified'),
            ('layout_incompatible', {'layout_compatible': False}, 'layout_incompatible'),
            ('low_disk_space', {'disk_space_ok': False}, 'low_disk_space'),
            ('same_version', {'target_version': '5.0.589'}, 'not_newer'),
            ('older_version', {'target_version': '5.0.588'}, 'not_newer'),
            ('legacy_era_downgrade', {'installed_version': '0.6.643', 'target_version': '5.0.630'}, 'not_newer'),
            ('bad_target_version', {'target_version': '5.0.590\n'}, 'target_version_unknown'),
            ('bad_installed_version', {'installed_version': '05.0.1'}, 'installed_version_unknown'),
            ('failed_version', {'failed_versions': ('5.0.590',)}, 'version_already_failed'),
            ('failed_version_v_prefixed_invalid', {'failed_versions': ('v5.0.590',)}, 'failed_versions_unknown'),
            ('failed_version_malformed_entry', {'failed_versions': ('not-a-version',)}, 'failed_versions_unknown'),
            ('reversed_version', {'reversed_versions': {'5.0.590'}}, 'version_manually_reversed'),
            ('reversed_version_v_prefixed_invalid', {'reversed_versions': {'v5.0.590'}}, 'reversed_versions_unknown'),
            ('reversed_version_malformed_entry', {'reversed_versions': ['5.0']}, 'reversed_versions_unknown'),
            ('non_bool_int', {'cut_origin_verified': 1}, 'origin_unknown'),
            ('non_bool_zero', {'hold_active': 0}, 'hold_unknown'),
            ('empty_neighbour_str', {'neighbour_blocker': '   '}, 'neighbour_unknown'),
        ]
        for label, overrides, expected_code in cases:
            with self.subTest(label=label):
                decision = auto_install.decide(_clear_inputs(**overrides))
                self.assertEqual(decision.action, 'refuse')
                self.assertEqual(decision.codes(), (expected_code,))

    def test_single_card_conditions_and_exact_deep_review_coverage(self):
        cases = [
            ('hand_edited', {'hand_edited_files': ('etc/om/AGENTS.md',)}, 'hand_edited_files'),
            ('reboot', {'requires_reboot': True}, 'reboot_required'),
            ('irreversible_layout', {'irreversible_layout_change': True}, 'irreversible_layout'),
            ('spending', {'requires_spending': True}, 'spending_required'),
            ('passwords', {'changes_passwords': True}, 'password_change'),
            ('data_loss', {'risks_data_loss': True}, 'data_loss_risk'),
            ('missing_deep_review', {'deep_reviewed_files': {}}, 'uncovered_protected_files'),
            ('mismatched_digest', {'deep_reviewed_files': {'kit/lib/om_install.py': 'sha-old'}}, 'uncovered_protected_files'),
            ('protected_not_in_changed', {'protected_files': ('kit/lib/om_install.py', 'kit/lib/om_release.py')}, 'uncovered_protected_files'),
        ]
        for label, overrides, expected_code in cases:
            with self.subTest(label=label):
                decision = auto_install.decide(_clear_inputs(**overrides))
                self.assertEqual(decision.action, 'card')
                self.assertEqual(decision.codes(), (expected_code,))
        mismatch = auto_install.decide(_clear_inputs(
            protected_files=('kit/lib/om_install.py', 'kit/lib/om_release.py'),
            changed_files={'kit/lib/om_install.py': 'sha-a', 'kit/lib/om_release.py': 'sha-r'},
            deep_reviewed_files={'kit/lib/om_install.py': 'sha-a'},
        ))
        self.assertEqual(mismatch.action, 'card')
        self.assertIn('kit/lib/om_release.py', mismatch.reasons[0].message)
        self.assertNotIn('kit/lib/om_install.py', mismatch.reasons[0].message)

    def test_single_defer_conditions(self):
        cases = [
            ('install_in_progress', {'install_in_progress': True}, 'install_in_progress'),
            ('cut_in_progress', {'cut_in_progress': True}, 'cut_in_progress'),
            ('hermes_backup', {'hermes_backup_in_progress': True}, 'hermes_backup_in_progress'),
            ('maintenance', {'maintenance_in_progress': True}, 'maintenance_in_progress'),
            ('reboot_in_progress', {'reboot_in_progress': True}, 'reboot_in_progress'),
            ('recovery', {'recovery_in_progress': True}, 'recovery_in_progress'),
            ('neighbour_busy', {'neighbour_blocker': 'Neighbour blocked restart. Active job.'}, 'neighbour_busy'),
        ]
        for label, overrides, expected_code in cases:
            with self.subTest(label=label):
                decision = auto_install.decide(_clear_inputs(**overrides))
                self.assertEqual(decision.action, 'defer')
                self.assertEqual(decision.codes(), (expected_code,))

    def test_all_reasons_returned_and_precedence_refuse_over_card_over_defer(self):
        combined_refuse = auto_install.decide(_clear_inputs(
            admin_state={'mode': 'stopped', 'installs': {'state': 'off'}},
            deep_reviewed_files={},
            cut_in_progress=True,
        ))
        self.assertEqual(combined_refuse.action, 'refuse')
        self.assertEqual(set(combined_refuse.codes()),
                         {'stop_active', 'setting_off', 'uncovered_protected_files', 'cut_in_progress'})

        combined_card = auto_install.decide(_clear_inputs(
            deep_reviewed_files={},
            cut_in_progress=True,
        ))
        self.assertEqual(combined_card.action, 'card')
        self.assertEqual(set(combined_card.codes()), {'uncovered_protected_files', 'cut_in_progress'})


if __name__ == '__main__':
    unittest.main()
