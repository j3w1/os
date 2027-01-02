"""The installed-release reads the release tools, Watch and the coordinator restart share.

The clean and idle checks decide whether a release-cut folder may be removed, so they run against real
temporary Git repositories. Never touches live worktrees, Pod, Orca or GitHub.
"""
from __future__ import annotations

import json
import os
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

    def _commit(self, repo, files, msg='commit', chmods=None):
        for rel, body in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding='utf-8')
        for rel, mode in (chmods or {}).items():
            (repo / rel).chmod(mode)
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-qm', msg)
        return self._git(repo, 'rev-parse', 'HEAD')

    def _write_log(self, obj_dir, obj_id, entries):
        obj_dir.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({'n': idx + 1, 'at': '2027-01-02T00:00:00Z', **row}) for idx, row in enumerate(entries)]
        (obj_dir / f'{obj_id}.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def _setup_repo_and_pod(self, root):
        import shutil
        repo = root / 'repo'
        repo.mkdir()
        self._git(repo, 'init', '-q')
        self._git(repo, 'remote', 'add', 'origin', 'https://github.com/j3w1/os.git')
        lib_dir = root / 'installed-lib'
        lib_dir.mkdir(mode=0o755)
        shutil.copytree(support.ROOT / 'kit/lib/pod', lib_dir / 'pod', ignore=shutil.ignore_patterns('__pycache__'))
        for p in [lib_dir, lib_dir / 'pod', *(lib_dir / 'pod').rglob('*')]:
            p.chmod(0o755 if p.is_dir() else 0o644)
        state_home = root / 'state'
        obj_dir = state_home / 'pod' / 'objectives' / 'j3w1--os'
        obj_dir.mkdir(parents=True)
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(root), 'XDG_STATE_HOME': str(state_home),
               'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8'}
        return repo, lib_dir, obj_dir, env

    def test_pod_proof_covered_signature_is_pinned(self):
        params = list(inspect.signature(pod_proof._covered).parameters)
        self.assertEqual(params, ['cwd', 'state', 'candidate', 'current', 'final_tree', 'trees', 'deep_sources'])

    def test_real_isolated_child_all_coverage_and_failure_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, lib_dir, obj_dir, env = self._setup_repo_and_pod(root)
            base_files = {f'kit/lib/{name}.py': 'v0\n' for name in (
                'covered', 'changed', 'open_find', 'open_coexist', 'fast_only',
                'carried_ok', 'carried_missing', 'carried_words', 'carried_open',
                'waived_line', 'no_obj', 'words_ok')}
            installed = self._commit(repo, base_files, 'base')

            # 1. Covered by review-deep
            c1 = self._commit(repo, {'kit/lib/covered.py': 'v1\n'}, 'pr1')
            self._write_log(obj_dir, 'obj-covered', [
                {'kind': 'objective', 'id': 'obj-covered', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c1, 'paths': ['kit/lib/covered.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm1'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm1', 'merged': True, 'merge_commit': c1},
            ])

            # 2. Mode changed after review-deep -> uncovered (mode+oid preserved!)
            c2_rev = self._commit(repo, {'kit/lib/changed.py': 'v1\n'}, 'pr2-rev')
            c2_merge = self._commit(repo, {}, 'pr2-chmod', chmods={'kit/lib/changed.py': 0o755})
            self._write_log(obj_dir, 'obj-changed', [
                {'kind': 'objective', 'id': 'obj-changed', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c2_rev, 'paths': ['kit/lib/changed.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm2'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm2', 'merged': True, 'merge_commit': c2_merge},
            ])

            # 3. Open required finding -> uncovered
            c3 = self._commit(repo, {'kit/lib/open_find.py': 'v1\n'}, 'pr3')
            self._write_log(obj_dir, 'obj-open-find', [
                {'kind': 'objective', 'id': 'obj-open-find', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c3, 'paths': ['kit/lib/open_find.py'], 'verdict': 'fail',
                 'findings': [{'id': 'a1.1', 'path': 'kit/lib/open_find.py', 'required': True, 'text': 'bug'}]},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm3'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm3', 'merged': True, 'merge_commit': c3},
            ])

            # 4. review-fast only -> uncovered
            c4 = self._commit(repo, {'kit/lib/fast_only.py': 'v1\n'}, 'pr4')
            self._write_log(obj_dir, 'obj-fast-only', [
                {'kind': 'objective', 'id': 'obj-fast-only', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-fast'},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c4, 'paths': ['kit/lib/fast_only.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm4'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm4', 'merged': True, 'merge_commit': c4},
            ])

            # 5. Carried review WITH valid deep source log -> covered
            c5 = self._commit(repo, {'kit/lib/carried_ok.py': 'v1\n'}, 'pr5')
            self._write_log(obj_dir, 'obj-source-ok', [
                {'kind': 'objective', 'id': 'obj-source-ok', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c5, 'paths': ['kit/lib/carried_ok.py'], 'verdict': 'pass', 'findings': []},
            ])
            self._write_log(obj_dir, 'obj-carried-ok', [
                {'kind': 'objective', 'id': 'obj-carried-ok', 'target': 'main'},
                {'kind': 'fact', 'fact': 'review', 'carried': 'obj-source-ok', 'commit': c5, 'paths': ['kit/lib/carried_ok.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm5'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm5', 'merged': True, 'merge_commit': c5},
            ])

            # 6. Carried review WITHOUT source log -> uncovered
            c6 = self._commit(repo, {'kit/lib/carried_missing.py': 'v1\n'}, 'pr6')
            self._write_log(obj_dir, 'obj-carried-missing', [
                {'kind': 'objective', 'id': 'obj-carried-missing', 'target': 'main'},
                {'kind': 'fact', 'fact': 'review', 'carried': 'obj-gone', 'commit': c6, 'paths': ['kit/lib/carried_missing.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm6'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm6', 'merged': True, 'merge_commit': c6},
            ])

            # 7. Owner --words exception -> covered AND surfaced in waived_or_words
            c7 = self._commit(repo, {'kit/lib/words_ok.py': 'v1\n'}, 'pr7')
            self._write_log(obj_dir, 'obj-words', [
                {'kind': 'objective', 'id': 'obj-words', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-fast',
                 'explicit_route': True, 'route': 'claude/claude-opus-5-6/high',
                 'effective': 'claude/claude-opus-5-6/high',
                 'review_exception': {'kind': 'words', 'words': 'owner approved route'}},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7, 'paths': ['kit/lib/words_ok.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm7'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm7', 'merged': True, 'merge_commit': c7},
            ])

            # 7b. Passing deep review coexisting with an open required finding on same file -> uncovered (a1.1)
            c7b = self._commit(repo, {'kit/lib/open_coexist.py': 'v1\n'}, 'pr7b')
            self._write_log(obj_dir, 'obj-open-coexist', [
                {'kind': 'objective', 'id': 'obj-open-coexist', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7b, 'paths': ['kit/lib/open_coexist.py'],
                 'verdict': 'pass', 'findings': []},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7b, 'paths': ['kit/lib/open_coexist.py'],
                 'verdict': 'fail', 'findings': [{'id': 'a2.1', 'path': 'kit/lib/open_coexist.py:1', 'required': True, 'text': 'still open'}]},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm7b'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm7b', 'merged': True, 'merge_commit': c7b},
            ])

            # 7c. Waived finding with path:line location -> covered and surfaced as 'waiver' (a1.2)
            c7c = self._commit(repo, {'kit/lib/waived_line.py': 'v1\n'}, 'pr7c')
            self._write_log(obj_dir, 'obj-waived-line', [
                {'kind': 'objective', 'id': 'obj-waived-line', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7c, 'paths': ['kit/lib/waived_line.py'],
                 'verdict': 'fail', 'findings': [{'id': 'a1.1', 'path': 'kit/lib/waived_line.py:1', 'required': True, 'text': 'waived'}]},
                {'kind': 'fact', 'fact': 'waiver', 'finding': 'a1.1', 'why': 'owner waived', 'words': 'waive it'},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7c, 'paths': ['kit/lib/waived_line.py'],
                 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm7c'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm7c', 'merged': True, 'merge_commit': c7c},
            ])

            # 7d. Carried review backed by owner --words in source objective -> covered + surfaced as 'words' (a1.2)
            c7d = self._commit(repo, {'kit/lib/carried_words.py': 'v1\n'}, 'pr7d')
            self._write_log(obj_dir, 'obj-src-words', [
                {'kind': 'objective', 'id': 'obj-src-words', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-fast',
                 'explicit_route': True, 'route': 'claude/claude-opus-5-6/high', 'effective': 'claude/claude-opus-5-6/high',
                 'review_exception': {'kind': 'words', 'words': 'owner approved route'}},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7d, 'paths': ['kit/lib/carried_words.py'],
                 'verdict': 'pass', 'findings': []},
            ])
            self._write_log(obj_dir, 'obj-carried-words', [
                {'kind': 'objective', 'id': 'obj-carried-words', 'target': 'main'},
                {'kind': 'fact', 'fact': 'review', 'carried': 'obj-src-words', 'commit': c7d,
                 'paths': ['kit/lib/carried_words.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm7d'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm7d', 'merged': True, 'merge_commit': c7d},
            ])

            # 7e. Carried review whose source objective has an open required finding -> uncovered (a1.1)
            c7e = self._commit(repo, {'kit/lib/carried_open.py': 'v1\n'}, 'pr7e')
            self._write_log(obj_dir, 'obj-src-open', [
                {'kind': 'objective', 'id': 'obj-src-open', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7e, 'paths': ['kit/lib/carried_open.py'],
                 'verdict': 'pass', 'findings': []},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c7e, 'paths': ['kit/lib/carried_open.py'],
                 'verdict': 'fail', 'findings': [{'id': 'a2.1', 'path': None, 'required': True, 'text': 'file-less blocker'}]},
            ])
            self._write_log(obj_dir, 'obj-carried-open', [
                {'kind': 'objective', 'id': 'obj-carried-open', 'target': 'main'},
                {'kind': 'fact', 'fact': 'review', 'carried': 'obj-src-open', 'commit': c7e,
                 'paths': ['kit/lib/carried_open.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'm7e'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'm7e', 'merged': True, 'merge_commit': c7e},
            ])

            # 8. Merge commit without objective + damaged log
            target = self._commit(repo, {'kit/lib/no_obj.py': 'v1\n'}, 'pr8-no-obj')
            (obj_dir / 'obj-damaged.jsonl').write_text('{not-json\n', encoding='utf-8')

            protected = list(base_files)
            with patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: argv):
                out = auto_proof.read_deep_review_proof(
                    repo, installed, target, protected, lib_dir=str(lib_dir), expected_uid=os.getuid(), env=env)
            self.assertIsNotNone(out)
            self.assertEqual(set(out['covered']), {
                'kit/lib/covered.py', 'kit/lib/carried_ok.py', 'kit/lib/words_ok.py',
                'kit/lib/waived_line.py', 'kit/lib/carried_words.py'})
            self.assertEqual(set(out['uncovered']), {
                'kit/lib/changed.py', 'kit/lib/open_find.py', 'kit/lib/open_coexist.py', 'kit/lib/fast_only.py',
                'kit/lib/carried_missing.py', 'kit/lib/carried_open.py', 'kit/lib/no_obj.py'})
            self.assertTrue(out['uncovered']['kit/lib/changed.py'].startswith('100755 '))
            self.assertEqual(out['waived_or_words'], {
                'kit/lib/words_ok.py': 'words', 'kit/lib/waived_line.py': 'waiver', 'kit/lib/carried_words.py': 'words'})
            self.assertTrue(any('obj-damaged.jsonl' in p for p in out['problems']))
            self.assertTrue(any('kit/lib/no_obj.py' in p for p in out['problems']))

            # Missing local target commit -> None (never fetches).
            with patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: argv):
                self.assertIsNone(auto_proof.read_deep_review_proof(
                    repo, installed, 'f' * 40, ['kit/lib/covered.py'], lib_dir=str(lib_dir), expected_uid=os.getuid(), env=env))

            # World-writable Pod file -> refused before child starts.
            (lib_dir / 'pod' / '__init__.py').chmod(0o666)
            self.assertFalse(auto_proof._pod_tree_trusted(lib_dir, os.getuid()))
            with patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: argv):
                self.assertIsNone(auto_proof.read_deep_review_proof(
                    repo, installed, target, ['kit/lib/covered.py'], lib_dir=str(lib_dir), expected_uid=os.getuid(), env=env))

    def test_later_foreign_change_stays_proven_while_content_change_and_open_finding_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo, lib_dir, obj_dir, env = self._setup_repo_and_pod(root)
            installed = self._commit(repo, {
                'kit/lib/om_secrets.py': 's0\n',
                'kit/lib/om_release.py': 'r0\n',
                'kit/lib/later_changed.py': 'l0\n',
                'kit/lib/open_at_merge.py': 'o0\n',
            }, 'base')

            # 1. Job A (issue-480 squash-merge shape): a1 on branch fails with a1.1 on om_secrets.py;
            #    a2 passes and marks a1.1 fixed via om_release.py; squash-merged to main at c1_merge.
            self._git(repo, 'checkout', '-q', '-b', 'feat-a')
            c1_a1 = self._commit(repo, {'kit/lib/om_secrets.py': 's1\n', 'kit/lib/om_release.py': 'r1\n'}, 'jobA-a1')
            self._git(repo, 'checkout', '-q', '-')
            c1_merge = self._commit(repo, {'kit/lib/om_secrets.py': 's1\n', 'kit/lib/om_release.py': 'r2\n'}, 'jobA-merge')
            self._write_log(obj_dir, 'obj-job-a', [
                {'kind': 'objective', 'id': 'obj-job-a', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c1_a1,
                 'paths': ['kit/lib/om_secrets.py', 'kit/lib/om_release.py'], 'verdict': 'fail',
                 'findings': [{'id': 'a1.1', 'path': 'kit/lib/om_secrets.py', 'required': True, 'text': 'fix via release'}]},
                {'kind': 'assignment', 'id': 'a2', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a2', 'commit': c1_merge,
                 'paths': ['kit/lib/om_secrets.py', 'kit/lib/om_release.py'], 'verdict': 'pass', 'findings': [],
                 'marks': [{'finding': 'a1.1', 'fixed': True, 'files': ['kit/lib/om_release.py']}]},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'ma'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'ma', 'merged': True, 'merge_commit': c1_merge},
            ])

            # 2. Job B (later foreign job): changes om_release.py (NOT om_secrets.py) with its own passing review-deep.
            c2_merge = self._commit(repo, {'kit/lib/om_release.py': 'r3\n'}, 'jobB-merge')
            self._write_log(obj_dir, 'obj-job-b', [
                {'kind': 'objective', 'id': 'obj-job-b', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c2_merge,
                 'paths': ['kit/lib/om_release.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'mb'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'mb', 'merged': True, 'merge_commit': c2_merge},
            ])

            # 3. File reviewed & merged, then content changed later without an objective -> NOT proven.
            c3_merge = self._commit(repo, {'kit/lib/later_changed.py': 'l1\n'}, 'jobC-merge')
            self._write_log(obj_dir, 'obj-job-c', [
                {'kind': 'objective', 'id': 'obj-job-c', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c3_merge,
                 'paths': ['kit/lib/later_changed.py'], 'verdict': 'pass', 'findings': []},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'mc'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'mc', 'merged': True, 'merge_commit': c3_merge},
            ])

            # 4. Finding still open at merge -> NOT proven.
            c4_merge = self._commit(repo, {'kit/lib/open_at_merge.py': 'o1\n'}, 'jobD-merge')
            self._write_log(obj_dir, 'obj-job-d', [
                {'kind': 'objective', 'id': 'obj-job-d', 'target': 'main'},
                {'kind': 'assignment', 'id': 'a1', 'role': 'review', 'profile': 'review-deep',
                 'route': 'antigravity/gemini-4-neon/high', 'effective': 'antigravity/gemini-4-neon/high',
                 'profile_routes': ['antigravity/gemini-4-neon/high']},
                {'kind': 'fact', 'fact': 'review', 'reviewer': 'a1', 'commit': c4_merge,
                 'paths': ['kit/lib/open_at_merge.py'], 'verdict': 'fail',
                 'findings': [{'id': 'a1.1', 'path': 'kit/lib/open_at_merge.py', 'required': True, 'text': 'open at merge'}]},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'intent', 'id': 'md'},
                {'kind': 'effect', 'effect': 'merge', 'phase': 'outcome', 'id': 'md', 'merged': True, 'merge_commit': c4_merge},
            ])

            # Later unreviewed edit to later_changed.py makes target content differ.
            target = self._commit(repo, {'kit/lib/later_changed.py': 'l2\n'}, 'unreviewed-edit')

            protected = ['kit/lib/om_secrets.py', 'kit/lib/om_release.py',
                         'kit/lib/later_changed.py', 'kit/lib/open_at_merge.py']
            with patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: argv):
                out = auto_proof.read_deep_review_proof(
                    repo, installed, target, protected, lib_dir=str(lib_dir), expected_uid=os.getuid(), env=env)
            self.assertIsNotNone(out)
            self.assertEqual(set(out['covered']), {'kit/lib/om_secrets.py', 'kit/lib/om_release.py'})
            self.assertEqual(set(out['uncovered']), {'kit/lib/later_changed.py', 'kit/lib/open_at_merge.py'})

    def test_root_side_validates_bounds_and_rejects_bad_replies(self):
        inst_sha, tgt_sha, blob = 'a' * 40, 'b' * 40, '100644 ' + 'c' * 40
        good = {'installed_commit': inst_sha, 'target_commit': tgt_sha,
                'covered': {'kit/lib/a.py': blob}, 'uncovered': {}, 'waived_or_words': {}, 'problems': []}
        for bad_payload in (
            {**good, 'target_commit': 'd' * 40},
            {**good, 'covered': {'kit/lib/a.py': 'c' * 40}},  # bare oid without mode rejected
            {**good, 'covered': {}, 'uncovered': {}},
            {**good, 'uncovered': {'kit/lib/a.py': blob}},
            {**good, 'waived_or_words': {'kit/lib/a.py': 'other'}},
        ):
            self.assertIsNone(auto_proof.validate_proof(bad_payload, inst_sha, tgt_sha, ['kit/lib/a.py']))

        with patch.object(auto_proof, '_pod_tree_trusted', return_value=True), \
                patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: argv):
            oversize = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b' ' * (auto_proof.MAX_OUTPUT + 1), stderr=b'')
            self.assertIsNone(auto_proof.read_deep_review_proof('/tmp/repo', inst_sha, tgt_sha, ['kit/lib/a.py'], runner=oversize))
            dup_raw = (json.dumps(good)[:-1] + ',"problems":[]}').encode('utf-8')
            dup_json = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=dup_raw, stderr=b'')
            self.assertIsNone(auto_proof.read_deep_review_proof('/tmp/repo', inst_sha, tgt_sha, ['kit/lib/a.py'], runner=dup_json))
            deep_raw = (b'[' * 5000) + (b']' * 5000)
            deep_json = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=deep_raw, stderr=b'')
            self.assertIsNone(auto_proof.read_deep_review_proof('/tmp/repo', inst_sha, tgt_sha, ['kit/lib/a.py'], runner=deep_json))
        self.assertFalse(auto_proof._pod_tree_trusted(pathlib.Path('relative/lib'), os.getuid()))


class UnattendedInstallerC1b1Tests(unittest.TestCase):
    def test_blocked_versions_file_missing_damaged_invalid_keys_foreign_writable_and_lifecycle(self):
        import om_release_jobs as rj
        import om_auto_install as ai

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            p = root / 'release-blocked-versions.json'
            uid = os.getuid()

            # 1. Missing file -> None (refuses unattended install, NOT "none blocked").
            self.assertIsNone(rj.read_blocked_versions(p, expected_uid=uid))

            # 2. Ordinary install creates empty file; valid empty file reads cleanly.
            rj.ensure_blocked_versions_file(p)
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['failed'], ())
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['reversed'], ())

            # 3. Damaged JSON or invalid/non-canonical version keys -> None; record & settle refuse invalid/v-prefixed versions.
            p.write_text('{bad json', encoding='utf-8')
            self.assertIsNone(rj.read_blocked_versions(p, expected_uid=uid))
            for bad_ver in ('not-a-version', 'v0.6.10', '0.06.10'):
                p.write_text(json.dumps({bad_ver: {'status': 'failed'}}), encoding='utf-8')
                self.assertIsNone(rj.read_blocked_versions(p, expected_uid=uid))
            p.write_text('{}', encoding='utf-8')
            for bad_ver in ('not-a-version', 'v0.6.10', '0.06.10', '', None):
                with self.assertRaises(ValueError):
                    rj.record_blocked_version(bad_ver, status='failed', path=p, expected_uid=uid)
                with self.assertRaises(ValueError):
                    rj.settle_blocked_version(bad_ver, succeeded=False, path=p, expected_uid=uid)

            # 4. Foreign owner -> None.
            self.assertIsNone(rj.read_blocked_versions(p, expected_uid=uid + 1))

            # 5. Group/world writable mode -> None; symlink -> None.
            os.chmod(p, 0o664)
            self.assertIsNone(rj.read_blocked_versions(p, expected_uid=uid))
            os.chmod(p, 0o644)
            link = root / 'link.json'
            link.symlink_to(p)
            self.assertIsNone(rj.read_blocked_versions(link, expected_uid=uid))

            # 6. Pre-exchange 'started' blocks retries (simulates crash/power cut), settles to removed on success or 'failed' on error.
            rj.record_blocked_version('0.6.10', status='started', commit='a' * 40, path=p, expected_uid=uid)
            self.assertIn('0.6.10', rj.read_blocked_versions(p, expected_uid=uid)['failed'])
            rj.settle_blocked_version('0.6.10', succeeded=True, path=p, expected_uid=uid)
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['failed'], ())

            rj.record_blocked_version('0.6.11', status='started', commit='b' * 40, path=p, expected_uid=uid)
            rj.settle_blocked_version('0.6.11', succeeded=False, commit='b' * 40, reason='boom', path=p, expected_uid=uid)
            self.assertIn('0.6.11', rj.read_blocked_versions(p, expected_uid=uid)['failed'])
            rj.settle_blocked_version('0.6.11', succeeded=True, path=p, expected_uid=uid)
            self.assertIn('0.6.11', rj.read_blocked_versions(p, expected_uid=uid)['failed'])

            # 7. Reversed version recorded on return to older version; failure settle never downgrades reversed to failed.
            rj.record_blocked_version('0.6.12', status='reversed', commit='c' * 40, path=p, expected_uid=uid)
            self.assertIn('0.6.12', rj.read_blocked_versions(p, expected_uid=uid)['reversed'])
            rj.settle_blocked_version('0.6.12', succeeded=False, commit='c' * 40, reason='err', path=p, expected_uid=uid)
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['entries']['0.6.12']['status'], 'reversed')

            # 8. Mode+oid strings from om_auto_install_proof are accepted by om_auto_install._is_digest_map.
            self.assertTrue(ai._is_digest_map({'kit/lib/a.py': '100644 ' + 'a' * 40}))
            self.assertFalse(ai._is_digest_map({'kit/lib/a.py': 'bad value with spaces'}))

    def test_notice_dedup_and_bounded_owner_proof_collector(self):
        import om_auto_install as ai
        import om_auto_install_proof as auto_proof
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            notices = pathlib.Path(tmp) / 'notices.json'
            self.assertTrue(rj.record_auto_notice('0.6.20', 'blocked', 'refused', path=notices))
            self.assertFalse(rj.record_auto_notice('0.6.20', 'blocked', 'refused', path=notices))
            self.assertTrue(rj.record_auto_notice('0.6.20', 'other', 'refused', path=notices))

            # Non-40-hex or non-string commits rejected immediately without TypeError.
            self.assertFalse(rj.collect_unattended_proof('HEAD', 'a' * 40)['ok'])
            self.assertFalse(rj.collect_unattended_proof(ai.UNKNOWN, 'a' * 40)['ok'])

            # Symlink/executable/deletion on a LIGHT path (README.md) is promoted to protected; non-NUL stdout fails closed.
            sym_out = b':100644 120000 ' + (b'1' * 40) + b' ' + (b'2' * 40) + b' T\0README.md\0'
            with patch.object(rj.core, 'as_owner', side_effect=lambda argv: argv):
                seen_prot = []
                def cap_reader(repo, inst, tgt, prot, *, timeout=None):
                    seen_prot.append(prot)
                    return {'installed_commit': inst, 'target_commit': tgt,
                            'covered': {p: '120000 ' + '2' * 40 for p in prot}, 'uncovered': {},
                            'waived_or_words': {}, 'problems': []}
                sym_res = rj.collect_unattended_proof(
                    'b' * 40, 'a' * 40, repo_dir=pathlib.Path(tmp),
                    git_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=sym_out, stderr=b''),
                    proof_reader=cap_reader)
                self.assertTrue(sym_res['ok'])
                self.assertEqual(seen_prot, [('README.md',)])
                bad_nul = rj.collect_unattended_proof(
                    'b' * 40, 'a' * 40, repo_dir=pathlib.Path(tmp),
                    git_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=sym_out[:-1], stderr=b''),
                    proof_reader=cap_reader)
                self.assertFalse(bad_nul['ok'])

            # Light-only change (static CSS) does NOT falsely trigger risk_empty=True.
            light_res = rj.collect_unattended_proof(
                'b' * 40, 'a' * 40, changed_paths=('kit/browser/ui/static/app.css',),
                proof_reader=lambda r, i, t, p, *, timeout=None: {
                    'installed_commit': i, 'target_commit': t, 'covered': {}, 'uncovered': {},
                    'waived_or_words': {}, 'problems': []})
            self.assertTrue(light_res['ok'])
            self.assertFalse(light_res['risk_empty'])

            # Owner-run git diff with --raw -z --no-renames and timeout propagation to proof reader.
            seen_git, seen_timeouts = [], []
            raw_out = b':100644 100644 ' + (b'1' * 40) + b' ' + (b'2' * 40) + b' M\0kit/lib/a.py\0'
            def fake_git(cmd, **kw):
                seen_git.append((cmd, kw))
                return subprocess.CompletedProcess(cmd, 0, stdout=raw_out, stderr=b'')
            blob = '100644 ' + '2' * 40
            def fake_reader(repo, inst, tgt, prot, *, timeout=None):
                seen_timeouts.append(timeout)
                return {'installed_commit': inst, 'target_commit': tgt,
                        'covered': {'kit/lib/a.py': blob}, 'uncovered': {},
                        'waived_or_words': {}, 'problems': ['unrelated damaged log']}
            with patch.object(rj.core, 'as_owner', side_effect=lambda argv: ['AS_OWNER', *argv]):
                out = rj.collect_unattended_proof('b' * 40, 'a' * 40, repo_dir=pathlib.Path(tmp),
                                                  timeout=12.0, git_runner=fake_git, proof_reader=fake_reader)
            self.assertTrue(out['ok'])
            self.assertEqual(seen_git[0][0][0], 'AS_OWNER')
            self.assertIn('--no-renames', seen_git[0][0])
            self.assertEqual(out['changed_blobs'], {'kit/lib/a.py': blob})
            self.assertEqual(out['reviewed_blobs'], {'kit/lib/a.py': blob})
            self.assertEqual(out['problems'], ('unrelated damaged log',))
            self.assertTrue(0 < seen_timeouts[0] <= 12.0)

            # Program files changed but risk tool names none -> risk_empty=True.
            empty_risk = rj.collect_unattended_proof('b' * 40, 'a' * 40, changed_paths=('kit/lib/a.py',),
                                                     risk_runner=lambda paths: ())
            self.assertTrue(empty_risk['risk_empty'])

            # Missing proof -> plain '(no proof)' refusal in om_auto_install.decide.
            no_proof = rj.collect_unattended_proof('b' * 40, 'a' * 40, changed_paths=('kit/lib/a.py',),
                                                   risk_runner=lambda paths: ('kit/lib/a.py',),
                                                   proof_reader=lambda *a, **k: None)
            self.assertFalse(no_proof['ok'])
            dec = ai.decide(ai.InstallInputs(stage='in_lock', deep_reviewed_files=ai.UNKNOWN))
            self.assertTrue(any('no proof' in r.message for r in dec.reasons))

            # om_auto_install_proof.read_deep_review_proof keeps old default timeout, clamps >TIMEOUT, and rejects <=0/NaN.
            seen_runner_timeouts = []
            def timeout_runner(cmd, **kw):
                seen_runner_timeouts.append(kw['timeout'])
                return subprocess.CompletedProcess(cmd, 1, stdout=b'', stderr=b'')
            with patch.object(auto_proof, '_pod_tree_trusted', return_value=True), \
                    patch.object(auto_proof.c, 'as_owner', side_effect=lambda argv: argv):
                env = {'PATH': '/usr/bin'}
                self.assertIsNone(auto_proof.read_deep_review_proof(tmp, 'b' * 40, 'a' * 40, ['kit/lib/a.py'], runner=timeout_runner, env=env))
                self.assertIsNone(auto_proof.read_deep_review_proof(tmp, 'b' * 40, 'a' * 40, ['kit/lib/a.py'], runner=timeout_runner, env=env, timeout=auto_proof.TIMEOUT + 100))
                self.assertIsNone(auto_proof.read_deep_review_proof(tmp, 'b' * 40, 'a' * 40, ['kit/lib/a.py'], runner=timeout_runner, env=env, timeout=0))
                self.assertIsNone(auto_proof.read_deep_review_proof(tmp, 'b' * 40, 'a' * 40, ['kit/lib/a.py'], runner=timeout_runner, env=env, timeout=float('nan')))
            self.assertEqual(seen_runner_timeouts, [auto_proof.TIMEOUT, auto_proof.TIMEOUT])


class OrdinaryBlockedVersionsC1b2aTests(unittest.TestCase):
    def test_reconcile_ordinary_and_started_reversed_and_settle_return_value(self):
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            p = root / 'release-blocked-versions.json'
            uid = os.getuid()

            # Missing record -> creates empty file and reports plain sentence naming the path.
            msg = rj.reconcile_ordinary_blocked_versions('0.6.10', '0.6.11', path=p, expected_uid=uid)
            self.assertIn(str(p), msg)
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['entries'], {})

            # Downgrade records prior version as 'reversed'; record_blocked_version('started') refuses to overwrite it.
            self.assertIsNone(rj.reconcile_ordinary_blocked_versions('0.6.11', '0.6.10', prior_commit='a' * 40, path=p, expected_uid=uid))
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['entries']['0.6.11']['status'], 'reversed')
            with self.assertRaises(ValueError):
                rj.record_blocked_version('0.6.11', status='started', commit='a' * 40, path=p, expected_uid=uid)

            # Successful hand-started install frees any entry ('started', 'failed', 'reversed') for exact target only.
            rj.record_blocked_version('0.6.12', status='failed', path=p, expected_uid=uid)
            rj.record_blocked_version('0.6.13', status='started', path=p, expected_uid=uid)
            rj.reconcile_ordinary_blocked_versions('0.6.10', '0.6.11', path=p, expected_uid=uid)
            entries = rj.read_blocked_versions(p, expected_uid=uid)['entries']
            self.assertNotIn('0.6.11', entries)
            self.assertEqual(entries['0.6.12']['status'], 'failed')
            self.assertEqual(entries['0.6.13']['status'], 'started')
            rj.reconcile_ordinary_blocked_versions('0.6.11', '0.6.12', path=p, expected_uid=uid)
            rj.reconcile_ordinary_blocked_versions('0.6.12', '0.6.13', path=p, expected_uid=uid)
            self.assertEqual(rj.read_blocked_versions(p, expected_uid=uid)['entries'], {})

            # Damaged or untrusted record: reconcile never raises, leaves file untouched, names file; settle returns False.
            p.write_text('{corrupt', encoding='utf-8')
            warn = rj.reconcile_ordinary_blocked_versions('0.6.13', '0.6.14', path=p, expected_uid=uid)
            self.assertIn(str(p), warn)
            self.assertEqual(p.read_text(encoding='utf-8'), '{corrupt')
            self.assertFalse(rj.settle_blocked_version('0.6.14', succeeded=False, path=p, expected_uid=uid))

            # Call-time path=None resolution and True return on readable ledger.
            p2 = root / 'call-time-blocked.json'
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', p2):
                rj.ensure_blocked_versions_file()
                rj.record_blocked_version('0.6.15', status='started', commit='f' * 40, expected_uid=uid)
                self.assertTrue(rj.settle_blocked_version('0.6.15', succeeded=True, expected_uid=uid))
                self.assertEqual(rj.read_blocked_versions(expected_uid=uid)['entries'], {})

    def test_real_ordinary_apply_creates_reconciles_and_never_fails_on_damaged_record(self):
        import contextlib, io
        import om_kit
        import om_release
        import om_release_jobs as rj
        import om_release_lane as lane
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            # 1. Ordinary apply with missing record creates it and succeeds; records source_commit on downgrade.
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.17.0', 'source_commit': 'a' * 40}), \
                    Harness(a_plan([SOURCE_CHANGE])) as harness:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = om_release.apply('dev')
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(harness.record.read_text())['status'], 'complete')
                self.assertIn(str(blocked), buf.getvalue())
            # Prior 2.17.0 > target 2.16.0 -> 2.17.0 recorded as 'reversed' with its source_commit.
            rev = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.17.0']
            self.assertEqual(rev['status'], 'reversed')
            self.assertEqual(rev['commit'], 'a' * 40)

            # 2. Successful hand-started apply frees the exact target version while leaving other entries intact.
            rj.record_blocked_version('2.16.0', status='failed', path=blocked, expected_uid=uid)
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.0', 'source_commit': 'c' * 40}), \
                    Harness(a_plan([SOURCE_CHANGE])):
                self.assertEqual(om_release.apply('dev'), 0)
            entries = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']
            self.assertNotIn('2.16.0', entries)
            self.assertEqual(entries['2.17.0']['status'], 'reversed')

            # 3. Deferred-verdict detached apply does NOT prematurely reconcile blocked versions.
            rj.record_blocked_version('2.16.0', status='started', commit='b' * 40, path=blocked, expected_uid=uid)
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.17.0', 'source_commit': 'd' * 40}), \
                    patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1'}), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(om_release, '_read_control_stop', return_value=('normal', None)), \
                    patch.object(lane, 'check_previous'), \
                    patch.object(lane, 'highest_attempted', return_value=None), \
                    patch.object(lane, 'prepare', return_value=None), \
                    Harness(a_plan([SOURCE_CHANGE])):
                self.assertEqual(om_release.apply('dev'), 0)
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.16.0']['status'], 'started')

            # 4. Damaged blocked-versions record never fails an ordinary hand-started apply.
            blocked.write_text('{damaged', encoding='utf-8')
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': 'b' * 40}), \
                    Harness(a_plan([SOURCE_CHANGE])):
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc2 = om_release.apply('dev')
                self.assertEqual(rc2, 0)
                self.assertIn(str(blocked), buf2.getvalue())
            self.assertEqual(blocked.read_text(encoding='utf-8'), '{damaged')

    def test_recovery_and_failed_restored_blocked_versions_paths(self):
        import contextlib, io
        import om_hold
        import om_install as inst
        import om_kit
        import om_release
        import om_release_jobs as rj
        import om_release_lane as lane
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)
            rj.record_blocked_version('2.16.0', status='failed', path=blocked, expected_uid=uid)

            # 1. recovery('dev') frees target version and records prior source_commit as 'reversed' on downgrade.
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(inst, 'require_docker_free_kit'), \
                    patch.object(om_hold, 'assert_no_hold'), \
                    patch.object(inst, 'verified_source', return_value=True), \
                    patch.object(om_release, 'require_host'), \
                    patch.object(om_release, 'transaction_lock', lambda role: contextlib.nullcontext()), \
                    patch.object(inst, 'sync_source'), \
                    patch.object(inst, 'write_completions'), \
                    patch.object(om_kit, 'integrity', return_value=([], False)), \
                    patch.object(om_release, 'browser_controller_restarts', return_value={}), \
                    patch.object(om_kit, 'installed_release', side_effect=[
                        {'state': 'ok', 'version': '2.17.0', 'source_commit': 'e' * 40},
                        {'state': 'ok', 'version': '2.16.0', 'source_commit': 'f' * 40},
                    ]):
                self.assertEqual(om_release.recovery('dev'), 0)
            entries = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']
            self.assertNotIn('2.16.0', entries)
            self.assertEqual(entries['2.17.0']['status'], 'reversed')
            self.assertEqual(entries['2.17.0']['commit'], 'e' * 40)

            # 2. FAILED_RESTORED in apply('dev') settles failed version, and handles unreadable ledger + OSError.
            def trigger_recover(tx, *, code, role, lane_prepared=None, pending_recover=None):
                if pending_recover is not None:
                    pending_recover.append({'recovery': 'restore_intent_recorded'})
                return False

            restored = {'status': 'FAILED_RESTORED', 'record': {'prior': {'version': '2.15.1'}}}
            protected = {'origin': 'checkout', 'commit': '9' * 40}
            lock_calls = []

            @contextlib.contextmanager
            def counting_lock(role):
                lock_calls.append(role)
                yield

            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '1' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_release, '_should_write_sweep_ready_in_apply', side_effect=trigger_recover), \
                    patch.object(lane, 'run_pending_recover', return_value=restored), \
                    Harness(a_plan([SOURCE_CHANGE])):
                with patch.object(om_release, 'transaction_lock', counting_lock):
                    self.assertEqual(om_release.apply('dev'), 1)
            failed_entry = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.16.0']
            self.assertEqual(failed_entry['status'], 'failed')
            self.assertEqual(failed_entry['commit'], '9' * 40)
            self.assertEqual(failed_entry['reason'], 'automatic_return')
            self.assertEqual(lock_calls, ['dev', 'dev'])

            # Unreadable ledger on FAILED_RESTORED prints notice and still returns 1 without crashing.
            blocked.write_text('{bad', encoding='utf-8')
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '1' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_release, '_should_write_sweep_ready_in_apply', side_effect=trigger_recover), \
                    patch.object(lane, 'run_pending_recover', return_value=restored), \
                    Harness(a_plan([SOURCE_CHANGE])):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(om_release.apply('dev'), 1)
                self.assertIn('remains unsettled', buf.getvalue())

            # OSError during settle_blocked_version on FAILED_RESTORED prints notice and returns 1 cleanly.
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '1' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_release, '_should_write_sweep_ready_in_apply', side_effect=trigger_recover), \
                    patch.object(lane, 'run_pending_recover', return_value=restored), \
                    patch.object(rj, 'settle_blocked_version', side_effect=OSError('ENOSPC')), \
                    Harness(a_plan([SOURCE_CHANGE])):
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    self.assertEqual(om_release.apply('dev'), 1)
                self.assertIn('could not be updated', buf2.getvalue())


class DetachedAndLaneBlockedVersionsC1b2b1Tests(unittest.TestCase):
    def _cap_job_context(self, blocked, *, settled, run_recover=None):
        import contextlib, types
        import om_release
        import om_release_jobs as rj
        import om_release_lane as lane

        tx = types.SimpleNamespace(
            id='tx-1', from_version='2.17.0', to_version='2.16.0',
            source_commit='b' * 40, seat_admission_peer=None,
            rollback_retention=None, installed_release_changed=False,
            completed_at='2027-01-01T00:00:00+08:00', install_receipt_at=None,
        )
        tx_raw = {
            'id': 'tx-1', 'to_version': '2.16.0', 'source_commit': 'b' * 40,
            'completed_at': '2027-01-01T00:00:00+08:00',
        }
        job = {
            'id': 'job-1', 'kind': 'install', 'commit': 'b' * 40, 'run': 'run_test',
            'transaction': 'tx-1', 'step': 'check',
            'prior_version': '2.17.0', 'prior_commit': 'a' * 40,
        }
        lane_rec = {
            'transaction_id': 'tx-1', 'status': 'ACCEPT',
            'candidate': {'version': '2.16.0', 'commit': 'b' * 40},
        }
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked))
        stack.enter_context(patch.object(rj, '_save'))
        stack.enter_context(patch.object(rj, 'management_lock', contextlib.nullcontext))
        stack.enter_context(patch.object(rj, '_completed_transaction', return_value={'id': 'tx-1'}))
        stack.enter_context(patch.object(rj.core, 'atomic'))
        stack.enter_context(patch.object(om_release, 'read_release_receipt', return_value=tx_raw))
        stack.enter_context(patch.object(om_release, '_seat_admission_peer', return_value={'pid': 1}))
        stack.enter_context(patch.object(om_release.Transaction, 'load', return_value=tx))
        stack.enter_context(patch.object(om_release, 'record_rollback_retention'))
        stack.enter_context(patch.object(om_release, 'write_sweep_ready'))
        stack.enter_context(patch.object(lane, 'INSTALL_LANE_ENABLED', True))
        stack.enter_context(patch.object(lane, 'load', return_value=lane_rec))
        stack.enter_context(patch.object(lane, 'evaluate_and_settle', return_value=settled))
        if run_recover is not None:
            stack.enter_context(patch.object(lane, 'run_pending_recover', return_value=run_recover))
        return stack, job

    def test_detached_job_verdict_success_reconciles_with_lane_on(self):
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)
            rj.record_blocked_version('2.16.0', status='failed', path=blocked, expected_uid=uid)
            stack, job = self._cap_job_context(blocked, settled={'status': 'COMPLETE', 'reason': '', 'record': {}})
            with stack:
                self.assertEqual(rj._check_capabilities(job), 0)
            entries = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']
            self.assertNotIn('2.16.0', entries)
            self.assertEqual(entries['2.17.0']['status'], 'reversed')
            self.assertEqual(entries['2.17.0']['commit'], 'a' * 40)

            # reconcile_ordinary_blocked_versions catches ValueError/TypeError and never raises.
            msg = rj.reconcile_ordinary_blocked_versions('2.17.0', '2.16.0', path=123, expected_uid=uid)
            self.assertIn('could not be updated', msg)

    def test_detached_job_verdict_automatic_return_marks_failed_with_lane_on(self):
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)
            stack, job = self._cap_job_context(
                blocked,
                settled={'status': 'RESTORE', 'recovery': 'restore_intent_recorded',
                         'record': {'candidate': {'version': '2.16.0'}}},
                run_recover={'status': 'FAILED_RESTORED', 'reason': ''},
            )
            with stack:
                self.assertEqual(rj._check_capabilities(job), 1)
            entry = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.16.0']
            self.assertEqual(entry['status'], 'failed')
            self.assertEqual(entry['commit'], 'b' * 40)
            self.assertEqual(entry['reason'], 'automatic_return')

    def test_lane_recover_and_boot_resume_mark_failed_with_lane_on(self):
        import contextlib
        import om_core
        import om_kit
        import om_release
        import om_release_jobs as rj
        import om_release_lane as lane

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            blocked = root / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)
            kit_dir = root / 'kit'
            (kit_dir / 'lib').mkdir(parents=True)
            (kit_dir / 'lib/om_release_lane.py').write_bytes(b'# runner')
            runner_sha = lane.digest(b'# runner')

            # 1. Manual lane.recover() settling FAILED_RESTORED marks candidate failed.
            rec1 = {
                'transaction_id': 'tx-rec', 'status': 'RESTORE',
                'prior': {'version': '2.15.1', 'commit': '1' * 40, 'manifest_sha256': '2' * 64},
                'candidate': {'version': '2.16.0', 'commit': 'c' * 40, 'manifest_sha256': '3' * 64},
                'restore': {'state': 'restored_unaccepted', 'step': 'aliases', 'runner_sha256': runner_sha},
            }
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(lane, 'ROOT_UID', uid), \
                    patch.object(os, 'geteuid', return_value=0), \
                    patch.object(lane, '_runner_record', return_value=(rec1, '', None)), \
                    patch.object(lane, '_require_live_settings', return_value=True), \
                    patch.object(lane, 'recovery_step', return_value='restored_unaccepted'), \
                    patch.object(lane, 'identity', return_value=rec1['prior']), \
                    patch.object(lane, '_checkpoint'), \
                    patch.object(lane, '_aliases'), \
                    patch.object(lane, '_restart_units'), \
                    patch.object(lane, 'save'), \
                    patch.object(om_kit, 'integrity', return_value=([], False)), \
                    patch.object(om_core, 'require_host'), \
                    patch.object(om_release, 'transaction_lock', lambda role: contextlib.nullcontext()):
                res1 = lane.recover('tx-rec', kit=kit_dir)
            self.assertEqual(res1['status'], 'FAILED_RESTORED')
            e1 = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.16.0']
            self.assertEqual(e1['status'], 'failed')
            self.assertEqual(e1['commit'], 'c' * 40)
            self.assertEqual(e1['reason'], 'lane_return')

            # 2. lane.boot_resume() settling FAILED_RESTORED via pod_restore resume marks candidate failed.
            rec2 = {
                'transaction_id': 'tx-boot', 'status': 'RESTORE',
                'prior': {'version': '2.16.0', 'commit': 'c' * 40},
                'candidate': {'version': '2.17.0', 'commit': 'd' * 40},
                'restore': {'state': 'restored_unaccepted', 'step': 'pod_restore'},
                'pod': {'state': 'waiting_restore', 'phase': 'restore'},
            }
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(lane, 'BOOT_RESUME_ENABLED', True), \
                    patch.object(lane, 'POD_PLACE_ENABLED', True), \
                    patch.object(lane, 'ROOT_UID', uid), \
                    patch.object(os, 'geteuid', return_value=0), \
                    patch.object(lane, 'read_record', return_value=('good', rec2)), \
                    patch.object(lane, '_require_live_settings', return_value=True), \
                    patch.object(lane, 'restore_pod', return_value={'pod': {'state': 'restored'}, 'pod_result': {}}), \
                    patch.object(lane, 'pod_status', return_value={}), \
                    patch.object(lane, 'save'), \
                    patch.object(om_core, 'require_host'), \
                    patch.object(om_release, 'transaction_lock', lambda role: contextlib.nullcontext()):
                res2 = lane.boot_resume()
            self.assertEqual(res2['status'], 'FAILED_RESTORED')
            e2 = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.17.0']
            self.assertEqual(e2['status'], 'failed')
            self.assertEqual(e2['commit'], 'd' * 40)
            self.assertEqual(e2['reason'], 'lane_return')

            # 3. FAILED settles with reason='lane_failed'; damaged ledger never fails lane._finish.
            rec_f = {'transaction_id': 'tx-fail', 'status': 'RESTORE',
                     'candidate': {'version': '2.18.0', 'commit': 'e' * 40}}
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'ROOT_UID', uid), \
                    patch.object(lane, 'save'):
                res_f = lane._finish(rec_f, 'FAILED', 'restore_failed')
            self.assertEqual(res_f['status'], 'FAILED')
            ef = rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.18.0']
            self.assertEqual(ef['status'], 'failed')
            self.assertEqual(ef['commit'], 'e' * 40)
            self.assertEqual(ef['reason'], 'lane_failed')

            blocked.write_text('{corrupt', encoding='utf-8')
            rec3 = {'transaction_id': 'tx-dmg', 'status': 'RESTORE',
                    'candidate': {'version': '2.19.0', 'commit': 'f' * 40}}
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'ROOT_UID', uid), \
                    patch.object(lane, 'save'):
                res3 = lane._finish(rec3, 'FAILED_RESTORED', '')
            self.assertEqual(res3['status'], 'FAILED_RESTORED')


class UnattendedLockAndGateC1b2b2Tests(unittest.TestCase):
    class _FakeStore:
        def __init__(self, *, mode='normal', installs='off', foreign=False, ops=(), corrupt=False):
            self._mode = mode
            self._installs = installs
            self._foreign = foreign
            self._ops = list(ops)
            self._corrupt = corrupt

        def foreign(self):
            return self._foreign

        def list(self, states=None, *, strict=False):
            if self._corrupt and strict:
                import om_admin_store as st
                raise st.StoreError('corrupt op record')
            if states is None:
                return list(self._ops)
            return [o for o in self._ops if o.get('state', 'running') in states]

        def state(self):
            import om_admin_store as st
            out = {'mode': self._mode}
            if self._installs == 'on':
                out['installs'] = {'state': 'on', 'since': st.INSTALLS_ON_EARLIEST, 'by': 'owner-card'}
            return out

    def _good_facts(self):
        return {
            'hold_active': False, 'cut_origin_verified': True, 'archive_verified': True,
            'layout_compatible': True, 'disk_space_ok': True, 'hand_edited_files': (),
            'requires_reboot': False, 'irreversible_layout_change': False,
            'requires_spending': False, 'changes_passwords': False, 'risks_data_loss': False,
            'install_in_progress': False, 'cut_in_progress': False,
            'hermes_backup_in_progress': False, 'maintenance_in_progress': False,
            'reboot_in_progress': False, 'recovery_in_progress': False,
            'neighbour_blocker': None, 'browser_busy': False, 'hermes_restart_needed': False,
        }

    def _good_proof(self):
        return {
            'ok': True,
            'protected': ('kit/lib/om_release.py',),
            'changed_blobs': {'kit/lib/om_release.py': '100644 ' + 'a' * 40},
            'reviewed_blobs': {'kit/lib/om_release.py': '100644 ' + 'a' * 40},
        }

    def test_own_lock_refuses_off_and_before_jan11_with_install_lane_enabled_true(self):
        import om_admin_store as st
        import om_release
        import om_release_jobs as rj
        import om_release_lane as lane

        after = st.INSTALLS_ON_EARLIEST + 60
        before = st.INSTALLS_ON_EARLIEST - 60
        with patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                patch.object(os, 'geteuid', return_value=0):
            # Default installs=off refused even after Jan 11 and with INSTALL_LANE_ENABLED=True.
            off_store = self._FakeStore(installs='off')
            self.assertEqual(rj.check_unattended_lock(now=after, store=off_store), (False, 'unattended_installs_off'))
            res = rj.start_unattended('0.6.20', 'a' * 40, 'run_test', pre_proof=self._good_proof(),
                                      installed_version='0.6.19', facts=self._good_facts(),
                                      now=after, store=off_store)
            self.assertFalse(res['ok'])
            self.assertEqual(res['code'], 'unattended_installs_off')

            # Before Jan 11 refused even if store had installs=on and INSTALL_LANE_ENABLED=True.
            on_store = self._FakeStore(installs='on')
            self.assertEqual(rj.check_unattended_lock(now=before, store=on_store), (False, 'unattended_before_earliest'))
            res2 = rj.start_unattended('0.6.20', 'a' * 40, 'run_test', pre_proof=self._good_proof(),
                                       installed_version='0.6.19', facts=self._good_facts(),
                                       now=before, store=on_store)
            self.assertFalse(res2['ok'])
            self.assertEqual(res2['code'], 'unattended_before_earliest')

            # Foreign store and stopped mode refused.
            self.assertEqual(rj.check_unattended_lock(now=after, store=self._FakeStore(installs='on', foreign=True)),
                             (False, 'unattended_store_foreign'))
            self.assertEqual(rj.check_unattended_lock(now=after, store=self._FakeStore(mode='stopped', installs='on')),
                             (False, 'unattended_stopped'))

            # om_release.apply('dev', unattended=True) enforces the own lock even with INSTALL_LANE_ENABLED=True.
            with patch.object(st, 'Store', return_value=off_store), \
                    patch.object(rj.time, 'time', return_value=after):
                with self.assertRaisesRegex(ValueError, 'unattended_installs_off'):
                    om_release.apply('dev', unattended=True)
            with patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj.time, 'time', return_value=before):
                with self.assertRaisesRegex(ValueError, 'unattended_before_earliest'):
                    om_release.apply('dev', unattended=True)

    def test_no_caller_of_start_unattended_in_kit(self):
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        kit_root = repo_root / 'kit'
        hits = []
        for path in kit_root.rglob('*'):
            if not path.is_file() or '__pycache__' in path.parts or path.name == 'om_release_jobs.py':
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except UnicodeDecodeError:
                continue
            if 'start_unattended' in text:
                hits.append(str(path.relative_to(repo_root)))
        self.assertEqual(hits, [])

    def test_hand_typed_unattended_refused_and_job_binding_verified(self):
        import om_kit
        import om_release_jobs as rj
        from omctl.model import Refused

        commit = 'b' * 40
        jid = f"{commit}-{'1' * 32}"
        good_job = {'id': jid, 'state': 'running', 'mode': 'unattended', 'commit': commit, 'version': '0.6.20'}

        with tempfile.TemporaryDirectory() as tmp:
            good_cg = pathlib.Path(tmp) / 'good-cgroup'
            good_cg.write_text('0::/system.slice/om-release-install.service\n', encoding='utf-8')
            bad_cg = pathlib.Path(tmp) / 'bad-cgroup'
            bad_cg.write_text('0::/user.slice/user-1000.slice\n', encoding='utf-8')

            # Hand-typed (no OM_DETACHED_RELEASE=1) is refused.
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError):
                    rj.verify_unattended_job(commit, '0.6.20', cgroup_path=good_cg)

            # Missing INVOCATION_ID or wrong cgroup is refused.
            with patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1', 'OM_RELEASE_JOB_ID': jid}, clear=True):
                with self.assertRaises(ValueError):
                    rj.verify_unattended_job(commit, '0.6.20', active=jid, cgroup_path=good_cg)
            with patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1', 'OM_RELEASE_JOB_ID': jid, 'INVOCATION_ID': 'inv1'}, clear=True):
                with self.assertRaises(ValueError):
                    rj.verify_unattended_job(commit, '0.6.20', active=jid, cgroup_path=bad_cg)
                with patch.object(rj, '_read', return_value=good_job):
                    with self.assertRaises(ValueError):
                        rj.verify_unattended_job(commit, '0.6.20', active='other-job', cgroup_path=good_cg)
                    self.assertEqual(rj.verify_unattended_job(commit, '0.6.20', active=jid, cgroup_path=good_cg), good_job)
                    with self.assertRaises(ValueError):
                        rj.verify_unattended_job('c' * 40, '0.6.20', active=jid, cgroup_path=good_cg)
                    with self.assertRaises(ValueError):
                        rj.verify_unattended_job(commit, '0.6.21', active=jid, cgroup_path=good_cg)
                with patch.object(rj, '_read', return_value={**good_job, 'id': 'wrong'}):
                    with self.assertRaises(ValueError):
                        rj.verify_unattended_job(commit, '0.6.20', active=jid, cgroup_path=good_cg)
                with patch.object(rj, '_read', return_value={**good_job, 'mode': 'ordinary'}):
                    with self.assertRaises(ValueError):
                        rj.verify_unattended_job(commit, '0.6.20', active=jid, cgroup_path=good_cg)
                with patch.object(rj, '_read', return_value={**good_job, 'state': 'queued'}):
                    with self.assertRaises(ValueError):
                        rj.verify_unattended_job(commit, '0.6.20', active=jid, cgroup_path=good_cg)

        # om_kit.update_main rejects hand-typed and incompatible --unattended invocations up front.
        import omctl.cli as omctl_cli
        with patch.object(omctl_cli, 'detect_role', return_value='dev'):
            for argv in (
                ['plan', '--unattended'],
                ['apply', '--unattended', '--check-only'],
                ['apply', '--unattended', '--detach', '--no-pull', '--commit', commit, '--yes'],
                ['apply', '--unattended', '--pull', '--commit', commit, '--yes'],
                ['apply', '--unattended', '--no-pull', '--commit', commit, '--yes'],
            ):
                with self.assertRaises(Refused):
                    om_kit.update_main(argv)

    def test_start_unattended_queues_and_install_forwards_flag_and_import_error(self):
        import contextlib, sys
        import om_admin_store as st
        import om_release_jobs as rj

        after = st.INSTALLS_ON_EARLIEST + 60
        on_store = self._FakeStore(installs='on')
        commit = 'a' * 40
        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)
            queued = {}

            def fake_queue(kind, c, run, **kw):
                queued.update(kind=kind, commit=c, run=run, **kw)
                return queued

            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(os, 'geteuid', return_value=0), \
                    patch.object(rj, 'read_blocked_versions', return_value={'failed': (), 'reversed': (), 'entries': {}}), \
                    patch.object(rj, '_admission', lambda kind: contextlib.nullcontext()), \
                    patch.object(rj, '_active', return_value=None), \
                    patch.object(rj, '_queue', side_effect=fake_queue), \
                    patch.object(rj, '_submit', side_effect=lambda j: {'ok': True, 'job': j}):
                res = rj.start_unattended('0.6.20', commit, 'run_test', pre_proof=self._good_proof(),
                                          installed_version='0.6.19', facts=self._good_facts(),
                                          now=after, store=on_store)
            self.assertTrue(res['ok'])
            self.assertEqual(queued['mode'], 'unattended')
            self.assertEqual(queued['version'], '0.6.20')
            self.assertEqual(queued['release_facts'], {k: self._good_facts()[k] for k in rj.RELEASE_FACT_KEYS})

            # _install forwards --unattended when job['mode'] == 'unattended'.
            seen_argv = []

            def fake_exec(job, step, argv, env=None):
                seen_argv.extend(argv)
                return 1

            with patch.object(rj, '_completed_transaction', return_value=None), \
                    patch.object(rj, '_execute', side_effect=fake_exec), \
                    patch.object(rj, '_install_failure'):
                rj._install({'id': f"{commit}-{'1' * 32}", 'commit': commit, 'mode': 'unattended'})
            self.assertIn('--unattended', seen_argv)

            # reconcile_ordinary_blocked_versions catches ImportError and formats resolved path.
            with patch.dict(sys.modules, {'om_auto_install': None}):
                msg = rj.reconcile_ordinary_blocked_versions('0.6.19', '0.6.20', path=blocked, expected_uid=uid)
            self.assertIn(str(blocked), msg)

    def test_real_unattended_apply_in_lock_and_before_exchange(self):
        import om_admin_store as st
        import om_core
        import om_kit
        import om_neighbour_restart as nr
        import om_release
        import om_release_jobs as rj
        import om_release_lane as lane
        from test_release_transaction import Harness, SOURCE_CHANGE, a_plan

        after = st.INSTALLS_ON_EARLIEST + 60
        on_store = self._FakeStore(installs='on')
        proof = self._good_proof()
        commit = 'a' * 40
        rel_facts = {k: self._good_facts()[k] for k in rj.RELEASE_FACT_KEYS}
        job = {'id': f"{commit}-{'1' * 32}", 'mode': 'unattended', 'state': 'running',
               'commit': commit, 'version': '2.16.0', 'pre_proof': proof, 'release_facts': rel_facts}
        protected = {'origin': 'github-release', 'state': 'verified', 'commit': commit}

        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)

            # 1. With INSTALL_LANE_ENABLED=False and all live readers clear, apply(unattended=True) passes
            # before_exchange to sync_source, records 'started', and does NOT run reconcile_ordinary_blocked_versions.
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    patch.object(om_kit, 'release_matches', return_value=True), \
                    Harness(a_plan([SOURCE_CHANGE])) as h:
                rc = om_release.apply('dev', unattended=True)
                self.assertEqual(rc, 0)
                self.assertIn('before_exchange', h.mocks['sync_source'].call_args.kwargs)
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['2.16.0']['status'], 'started')

            # 2. If own lock flips off before exchange, before_exchange clears 'started' and raises ControlStopError.
            rj.settle_blocked_version('2.16.0', succeeded=True, path=blocked, expected_uid=uid)
            lock_results = iter([(True, ''), (True, ''), (False, 'unattended_stopped')])
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj, 'check_unattended_lock', side_effect=lambda **kw: next(lock_results)), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE])) as h2:
                with self.assertRaises(om_release.ControlStopError):
                    om_release.apply('dev', unattended=True)
                h2.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

            # 3. Hand-edited GENERATED_CONFIG conflict is refused in lock without writing 'started'.
            conflict = om_release.Change(om_release.GENERATED_CONFIG, '/etc/om/AGENTS.md', 'conflict', 'hand-edited')
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE, conflict])) as h3:
                with self.assertRaisesRegex(ValueError, 'refused in lock'):
                    om_release.apply('dev', unattended=True)
                h3.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

            # 4. Job record without release_facts refuses fail-closed with nothing changed and no 'started' left.
            job_no_facts = {k: v for k, v in job.items() if k != 'release_facts'}
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job_no_facts), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE])) as h4:
                with self.assertRaisesRegex(ValueError, 'refused in lock'):
                    om_release.apply('dev', unattended=True)
                h4.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

            # 5. Dynamic fact turning true between pre-lock and in-lock (real dev.system.maintain op in store) refuses cleanly.
            busy_store = self._FakeStore(installs='on', ops=[{'id': 'op-1', 'capability': 'dev.system.maintain', 'state': 'running'}])
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=busy_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE])) as h5:
                with self.assertRaisesRegex(ValueError, 'refused in lock'):
                    om_release.apply('dev', unattended=True)
                h5.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

            # 6. Unreadable live reader (strict=True StoreError on corrupt op, or reboot_pending OSError) refuses.
            corrupt_store = self._FakeStore(installs='on', corrupt=True)
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=corrupt_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE])) as h6a:
                with self.assertRaisesRegex(ValueError, 'refused in lock'):
                    om_release.apply('dev', unattended=True)
                h6a.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', side_effect=OSError('unreadable')), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_release, '_read_unattended_cut_in_progress', return_value=False), \
                    patch.object(om_release, '_read_unattended_hermes_backup_busy', return_value=False), \
                    patch.object(om_release, '_read_unattended_browser_busy', return_value=False), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE])) as h6:
                with self.assertRaisesRegex(ValueError, 'refused in lock'):
                    om_release.apply('dev', unattended=True)
                h6.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

            # Default unpatched open-for-C2 readers (cut/backup/browser) return UNKNOWN and refuse fail-closed.
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                    patch.object(st, 'Store', return_value=on_store), \
                    patch.object(rj.time, 'time', return_value=after), \
                    patch.object(rj, 'verify_unattended_job', return_value=job), \
                    patch.object(rj, 'collect_unattended_proof', return_value=proof), \
                    patch.object(om_core, 'reboot_pending', return_value=False), \
                    patch.object(nr, 'restart_blocker', return_value=None), \
                    patch.object(om_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.15.1', 'source_commit': '9' * 40}), \
                    patch.object(om_kit, 'protected_identity', return_value=protected), \
                    patch.object(om_kit, 'require_release_base'), \
                    Harness(a_plan([SOURCE_CHANGE])) as h7:
                with self.assertRaisesRegex(ValueError, 'refused in lock'):
                    om_release.apply('dev', unattended=True)
                h7.mocks['sync_source'].assert_not_called()
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

    def test_verify_unattended_in_lock_proof_comparison_and_pre_exchange_clear(self):
        import contextlib, io
        import om_admin_store as st
        import om_release
        import om_release_jobs as rj

        after = st.INSTALLS_ON_EARLIEST + 60
        on_store = self._FakeStore(installs='on')
        proof = self._good_proof()
        job = {'pre_proof': proof}

        with tempfile.TemporaryDirectory() as tmp:
            blocked = pathlib.Path(tmp) / 'release-blocked-versions.json'
            uid = os.getuid()
            rj.ensure_blocked_versions_file(blocked)
            with patch.object(rj, 'BLOCKED_VERSIONS_PATH', blocked):
                # Mismatched proof between pre-lock and in-lock is refused without writing 'started'.
                altered = {**proof, 'changed_blobs': {'kit/lib/om_release.py': '100644 ' + 'f' * 40}}
                with self.assertRaisesRegex(ValueError, 'proof missing or changed'):
                    rj.verify_unattended_in_lock(
                        job, installed_version='0.6.19', target_version='0.6.20',
                        target_commit='a' * 40, in_proof=altered, facts=self._good_facts(),
                        now=after, store=on_store)
                self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

                # Matching proof records 'started'.
                rj.verify_unattended_in_lock(
                    job, installed_version='0.6.19', target_version='0.6.20',
                    target_commit='a' * 40, in_proof=proof, facts=self._good_facts(),
                    now=after, store=on_store)
                self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['0.6.20']['status'], 'started')

                # Pre-exchange refusal clears 'started' and raises ControlStopError.
                with patch.object(rj, 'check_unattended_lock', return_value=(False, 'unattended_stopped')):
                    with self.assertRaises(om_release.ControlStopError):
                        om_release._unattended_pre_exchange_check('0.6.20', 'a' * 40)
                self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries'], {})

                # If 'started' cannot be cleared (damaged ledger), reports warning and still raises ControlStopError.
                blocked.write_text('{corrupt', encoding='utf-8')
                buf = io.StringIO()
                with patch.object(rj, 'check_unattended_lock', return_value=(False, 'unattended_stopped')), \
                        contextlib.redirect_stdout(buf):
                    with self.assertRaises(om_release.ControlStopError):
                        om_release._unattended_pre_exchange_check('0.6.20', 'a' * 40)
                self.assertIn('stays blocked', buf.getvalue())


class SpecialChangesC2aTests(unittest.TestCase):
    def test_repo_special_changes_file_and_review_risk_protection(self):
        import om_auto_install as ai
        import om_release_jobs as rj
        import om_review_risk as rr

        repo_root = pathlib.Path(__file__).resolve().parents[1]
        sc_path = repo_root / 'kit/special-changes.json'
        self.assertTrue(sc_path.is_file())
        parsed = ai.parse_special_changes(sc_path.read_text(encoding='utf-8'))
        self.assertIsNotNone(parsed)

        # Five facts live in one place, shared with RELEASE_FACT_KEYS.
        self.assertEqual(rj.RELEASE_FACT_KEYS, ai.RELEASE_FACT_KEYS)
        self.assertEqual(rj.SPECIAL_CHANGE_FACTS, ai.SPECIAL_CHANGE_FACTS)

        # om_review_risk names kit/special-changes.json when it changes.
        roles_text = (repo_root / 'docs/agents/ROLES.md').read_text(encoding='utf-8')
        patterns = rr.risk_paths(roles_text)
        self.assertEqual(rr.matching_paths(['kit/special-changes.json'], patterns), ['kit/special-changes.json'])
        self.assertFalse(rr.is_light('kit/special-changes.json'))

    def test_parse_and_compare_special_changes_strict_validation(self):
        import om_auto_install as ai

        base_raw = json.dumps({'schema_version': 1, 'entries': [
            {'id': '2027-01-a', 'fact': 'requires_reboot', 'summary': 'Kernel update needs a reboot.'},
        ]})
        next_raw = json.dumps({'schema_version': 1, 'entries': [
            {'id': '2027-01-a', 'fact': 'requires_reboot', 'summary': 'Kernel update needs a reboot.'},
            {'id': '2027-01-b', 'fact': 'changes_passwords', 'summary': 'Rotates relay signing key.'},
        ]})
        base = ai.parse_special_changes(base_raw)
        nxt = ai.parse_special_changes(next_raw)
        self.assertIsNotNone(base)
        self.assertIsNotNone(nxt)

        # Only the new entry (2027-01-b) flips its fact to True; older installed entry stays False.
        facts, new_entries = ai.compare_special_changes(base, nxt)
        self.assertEqual(facts, {
            'requires_reboot': False, 'irreversible_layout_change': False,
            'requires_spending': False, 'changes_passwords': True, 'risks_data_loss': False,
        })
        self.assertEqual([e['id'] for e in new_entries], ['2027-01-b'])

        # Removed or edited installed entry -> all UNKNOWN.
        removed = ai.parse_special_changes(json.dumps({'schema_version': 1, 'entries': []}))
        edited = ai.parse_special_changes(json.dumps({'schema_version': 1, 'entries': [
            {'id': '2027-01-a', 'fact': 'requires_reboot', 'summary': 'Altered text.'},
        ]}))
        for bad_target in (removed, edited, None):
            f_bad, n_bad = ai.compare_special_changes(base, bad_target)
            self.assertTrue(all(v is ai.UNKNOWN for v in f_bad.values()))
            self.assertEqual(n_bad, ())

        # Reject malformed JSON, duplicate keys, duplicate ids, bad fact, control chars, >200 char summary.
        for bad_raw in (
            '{corrupt',
            '{"schema_version": 1, "schema_version": 1, "entries": []}',
            json.dumps({'schema_version': 2, 'entries': []}),
            json.dumps({'schema_version': 1, 'entries': [
                {'id': 'a', 'fact': 'requires_reboot', 'summary': 'ok'},
                {'id': 'a', 'fact': 'requires_reboot', 'summary': 'dup'},
            ]}),
            json.dumps({'schema_version': 1, 'entries': [
                {'id': 'a', 'fact': 'unknown_fact', 'summary': 'ok'},
            ]}),
            json.dumps({'schema_version': 1, 'entries': [
                {'id': 'a', 'fact': 'requires_reboot', 'summary': 'line1\nline2'},
            ]}),
            json.dumps({'schema_version': 1, 'entries': [
                {'id': 'a', 'fact': 'requires_reboot', 'summary': 'x' * 201},
            ]}),
        ):
            self.assertIsNone(ai.parse_special_changes(bad_raw), bad_raw)

    def test_read_release_facts_verified_archive_only_and_layout_measurement(self):
        import om_auto_install as ai
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            inst_root = root / 'installed'
            tgt_root = root / 'archive'
            other_root = root / 'checkout'
            (inst_root / 'lib').mkdir(parents=True)
            (tgt_root / 'kit/lib').mkdir(parents=True)
            (other_root / 'kit/lib').mkdir(parents=True)
            (inst_root / 'lib/om_release.py').write_text("INSTALL_LAYOUT = 'om-v2'\n", encoding='utf-8')
            (tgt_root / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om-v2'\n", encoding='utf-8')
            (tgt_root / 'kit/special-changes.json').write_text('{"schema_version": 1, "entries": []}\n', encoding='utf-8')
            verified = {'origin': 'github-release', 'state': 'verified', 'commit': 'a' * 40, 'path': str(tgt_root)}

            # Installed release without special-changes.json -> 5 special facts UNKNOWN (first one installed by hand).
            facts_missing, _ = rj.read_release_facts(inst_root, tgt_root, target_record=verified)
            self.assertTrue(facts_missing['layout_compatible'])
            for k in ai.SPECIAL_CHANGE_FACTS:
                self.assertIs(facts_missing[k], ai.UNKNOWN)

            # With installed special-changes.json present -> all 6 facts clean booleans.
            (inst_root / 'special-changes.json').write_text('{"schema_version": 1, "entries": []}\n', encoding='utf-8')
            facts_ok, new_e = rj.read_release_facts(inst_root, tgt_root, target_record=verified)
            self.assertEqual(facts_ok, {
                'layout_compatible': True, 'requires_reboot': False, 'irreversible_layout_change': False,
                'requires_spending': False, 'changes_passwords': False, 'risks_data_loss': False,
            })
            self.assertEqual(new_e, ())

            # Checkout, unverified, missing path, relative path, mismatched path, or symlink target -> all 6 facts UNKNOWN.
            link_tgt = root / 'archive-link'
            link_tgt.symlink_to(tgt_root)
            for bad_rec in (
                None,
                {'origin': 'checkout', 'state': 'verified', 'path': str(tgt_root)},
                {'origin': 'github-release', 'state': 'unverified', 'path': str(tgt_root)},
                {'origin': 'github-release', 'state': 'verified'},
                {'origin': 'github-release', 'state': 'verified', 'path': 'relative/archive'},
                {'origin': 'github-release', 'state': 'verified', 'path': str(other_root)},
                {'origin': 'github-release', 'state': 'verified', 'path': str(link_tgt)},
            ):
                f_unv, _ = rj.read_release_facts(inst_root, tgt_root, target_record=bad_rec)
                self.assertTrue(all(v is ai.UNKNOWN for v in f_unv.values()), bad_rec)
            f_link, _ = rj.read_release_facts(inst_root, link_tgt, target_record=verified)
            self.assertTrue(all(v is ai.UNKNOWN for v in f_link.values()))

            # Layout mismatch measured directly -> layout_compatible=False; non-ASCII or indented -> None / UNKNOWN.
            self.assertIsNone(ai.parse_install_layout(b"INSTALL_LAYOUT = '\xff'\n"))
            self.assertIsNone(ai.parse_install_layout(b"  INSTALL_LAYOUT = 'om-v2'\n"))
            (tgt_root / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om-v3'\n", encoding='utf-8')
            facts_lay, _ = rj.read_release_facts(inst_root, tgt_root, target_record=verified)
            self.assertFalse(facts_lay['layout_compatible'])

            # End-to-end: installed empty list vs target with one new entry per fact -> True for that fact only + entry returned.
            (tgt_root / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om-v2'\n", encoding='utf-8')
            for idx, fact in enumerate(ai.SPECIAL_CHANGE_FACTS):
                entry = {'id': f'2027-01-{idx}', 'fact': fact, 'summary': f'Needs hand install for {fact}.'}
                (tgt_root / 'kit/special-changes.json').write_text(
                    json.dumps({'schema_version': 1, 'entries': [entry]}) + '\n', encoding='utf-8')
                f_new, ret_entries = rj.read_release_facts(inst_root, tgt_root, target_record=verified)
                expected = {'layout_compatible': True, **{k: (k == fact) for k in ai.SPECIAL_CHANGE_FACTS}}
                self.assertEqual(f_new, expected)
                self.assertEqual(ret_entries, (entry,))


if __name__ == '__main__':
    unittest.main()
