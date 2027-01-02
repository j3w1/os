"""The installed-release reads the release tools, Watch and the coordinator restart share.

The clean and idle checks decide whether a release-cut folder may be removed, so they run against real
temporary Git repositories. Never touches live worktrees, Pod, Orca or GitHub.
"""
from __future__ import annotations

import json
import pathlib
import tempfile
import inspect
import subprocess
import unittest
from unittest.mock import patch

import support  # noqa: F401 - puts kit/lib on the path

import om_auto_install as auto_install
import om_auto_install_proof as auto_proof
from pod import proof as pod_proof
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



class AutoInstallProofTests(unittest.TestCase):
    def _git(self, repo, *args):
        cfg = ['-c', 'commit.gpgsign=false', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid']
        return subprocess.run(['git', *cfg, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    def _commit(self, repo, files, msg='commit'):
        for rel, body in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding='utf-8')
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-qm', msg)
        return self._git(repo, 'rev-parse', 'HEAD')

    def _write_log(self, obj_dir, obj_id, entries):
        obj_dir.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({'n': idx + 1, **row}) for idx, row in enumerate(entries)]
        (obj_dir / f'{obj_id}.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def test_pod_proof_covered_signature_is_pinned(self):
        params = list(inspect.signature(pod_proof._covered).parameters)
        self.assertEqual(params, ['cwd', 'state', 'candidate', 'current', 'final_tree', 'trees', 'deep_sources'])

    def test_collect_proof_delivered_deep_review_earlier_head_words_and_uncovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo = root / 'repo'
            obj_dir = root / 'objectives'
            repo.mkdir()
            self._git(repo, 'init', '-q')
            installed = self._commit(repo, {'kit/lib/a.py': 'v0\n', 'kit/lib/b.py': 'v0\n', 'kit/lib/c.py': 'v0\n'}, 'base')

            # PR 1: reviewed on earlier head, then delivered at merge_1 (deep review covers a.py).
            pr1_head = self._commit(repo, {'kit/lib/a.py': 'v1\n'}, 'pr1')
            self._write_log(obj_dir, 'obj-pr1', [
                {'kind': 'objective', 'id': 'obj-pr1', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'review', 'reviewer': 'a1', 'commit': pr1_head, 'paths': ['kit/lib/a.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm1', 'merged': True, 'merge_commit': pr1_head},
            ])

            # PR 2: reviewed with owner --words exception on b.py, delivered at pr2_head.
            pr2_head = self._commit(repo, {'kit/lib/b.py': 'v1\n'}, 'pr2')
            self._write_log(obj_dir, 'obj-pr2', [
                {'kind': 'objective', 'id': 'obj-pr2', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-fast',
                 'explicit_route': True, 'route': 'claude/claude-opus-5-6/high',
                 'effective': 'claude/claude-opus-5-6/high',
                 'review_exception': {'kind': 'words', 'words': 'owner approved route'}},
                {'kind': 'review', 'reviewer': 'a1', 'commit': pr2_head, 'paths': ['kit/lib/b.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm2', 'merged': True, 'merge_commit': pr2_head},
            ])

            # PR 3: touches c.py with NO delivered objective; plus an undelivered deep-review log and a damaged log.
            target = self._commit(repo, {'kit/lib/c.py': 'v1\n'}, 'pr3-no-obj')
            self._write_log(obj_dir, 'obj-undelivered', [
                {'kind': 'objective', 'id': 'obj-undelivered', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'review', 'reviewer': 'a1', 'commit': target, 'paths': ['kit/lib/c.py'], 'verdict': 'pass', 'findings': []},
            ])
            (obj_dir / 'obj-damaged.jsonl').write_text('{not-json\n', encoding='utf-8')

            result = auto_proof._collect_proof(repo, installed, target, ['kit/lib/a.py', 'kit/lib/b.py', 'kit/lib/c.py'],
                                               objectives_dir=obj_dir)
            self.assertIsNotNone(result)
            self.assertEqual(set(result['covered']), {'kit/lib/a.py', 'kit/lib/b.py'})
            self.assertEqual(set(result['uncovered']), {'kit/lib/c.py'})
            self.assertEqual(result['waived_or_words'], {'kit/lib/b.py': 'words'})
            self.assertTrue(any('obj-damaged.jsonl' in p for p in result['problems']))
            self.assertTrue(any('kit/lib/c.py' in p for p in result['problems']))
            self.assertIsNotNone(auto_proof.validate_proof(result, installed, target, ['kit/lib/a.py', 'kit/lib/b.py', 'kit/lib/c.py']))

            # Missing local target commit -> None (never fetches).
            self.assertIsNone(auto_proof._collect_proof(repo, installed, 'f' * 40, ['kit/lib/a.py'], objectives_dir=obj_dir))

    def test_last_pr_touching_file_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, obj_dir = root / 'repo', root / 'objectives'
            repo.mkdir()
            self._git(repo, 'init', '-q')
            installed = self._commit(repo, {'kit/lib/a.py': 'v0\n'}, 'base')
            c1 = self._commit(repo, {'kit/lib/a.py': 'v1\n'}, 'pr1')
            self._write_log(obj_dir, 'obj-1', [
                {'kind': 'objective', 'id': 'obj-1', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'review', 'reviewer': 'a1', 'commit': c1, 'paths': ['kit/lib/a.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm1', 'merged': True, 'merge_commit': c1},
            ])
            c2 = self._commit(repo, {'kit/lib/a.py': 'v2\n'}, 'pr2-fast-only')
            self._write_log(obj_dir, 'obj-2', [
                {'kind': 'objective', 'id': 'obj-2', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-fast'},
                {'kind': 'review', 'reviewer': 'a1', 'commit': c2, 'paths': ['kit/lib/a.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm2', 'merged': True, 'merge_commit': c2},
            ])
            result = auto_proof._collect_proof(repo, installed, c2, ['kit/lib/a.py'], objectives_dir=obj_dir)
            self.assertEqual(result['covered'], {})
            self.assertEqual(set(result['uncovered']), {'kit/lib/a.py'})

    def test_root_side_uses_as_owner_installed_lib_and_rejects_invalid_replies(self):
        inst_sha, tgt_sha, blob = 'a' * 40, 'b' * 40, 'c' * 40
        good = {'installed_commit': inst_sha, 'target_commit': tgt_sha,
                'covered': {'kit/lib/a.py': blob}, 'uncovered': {}, 'waived_or_words': {}, 'problems': []}
        seen_cmd = []

        def fake_run(cmd, **kw):
            seen_cmd.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(good).encode('utf-8'), stderr=b'')

        with patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: ['AS_OWNER', *argv]):
            out = auto_proof.read_deep_review_proof('/tmp/repo', inst_sha, tgt_sha, ['kit/lib/a.py'], runner=fake_run)
        self.assertEqual(out, good)
        self.assertEqual(seen_cmd[0][0], 'AS_OWNER')
        self.assertIn(auto_proof.INSTALLED_LIB, seen_cmd[0][4])

        # Reject wrong commit, missing file, overlap, oversize, non-zero exit, and duplicate JSON keys.
        for bad_payload in (
            {**good, 'target_commit': 'd' * 40},
            {**good, 'covered': {}, 'uncovered': {}},
            {**good, 'uncovered': {'kit/lib/a.py': blob}},
            {**good, 'waived_or_words': {'kit/lib/a.py': 'other'}},
        ):
            self.assertIsNone(auto_proof.validate_proof(bad_payload, inst_sha, tgt_sha, ['kit/lib/a.py']))

        def oversize(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, stdout=b' ' * (auto_proof.MAX_OUTPUT + 1), stderr=b'')
        self.assertIsNone(auto_proof.read_deep_review_proof('/tmp/repo', inst_sha, tgt_sha, ['kit/lib/a.py'], runner=oversize))

        def dup_json(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"a":1,"a":2}', stderr=b'')
        self.assertIsNone(auto_proof.read_deep_review_proof('/tmp/repo', inst_sha, tgt_sha, ['kit/lib/a.py'], runner=dup_json))

if __name__ == '__main__':
    unittest.main()
