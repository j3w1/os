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


class UnattendedInstallerC1bTests(unittest.TestCase):
    def test_blocked_versions_file_missing_damaged_foreign_writable_and_lifecycle(self):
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

            # 3. Damaged JSON -> None.
            p.write_text('{bad json', encoding='utf-8')
            self.assertIsNone(rj.read_blocked_versions(p, expected_uid=uid))

            # 4. Foreign owner -> None.
            p.write_text('{}', encoding='utf-8')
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
            # Success settle never removes a 'failed' or 'reversed' entry.
            rj.settle_blocked_version('0.6.11', succeeded=True, path=p, expected_uid=uid)
            self.assertIn('0.6.11', rj.read_blocked_versions(p, expected_uid=uid)['failed'])

            # 7. Reversed version recorded on return to older version.
            rj.record_blocked_version('0.6.12', status='reversed', commit='c' * 40, path=p, expected_uid=uid)
            self.assertIn('0.6.12', rj.read_blocked_versions(p, expected_uid=uid)['reversed'])

            # 8. Mode+oid strings from om_auto_install_proof are accepted by om_auto_install._is_digest_map.
            self.assertTrue(ai._is_digest_map({'kit/lib/a.py': '100644 ' + 'a' * 40}))
            self.assertFalse(ai._is_digest_map({'kit/lib/a.py': 'bad value with spaces'}))

    def test_start_unattended_notice_dedup_frozen_mode_and_proof_handling(self):
        import om_admin_store as st
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.set_installs('on', by='owner-card', reason='test', now=st.INSTALLS_ON_EARLIEST)
            blocked = root / 'blocked.json'
            notices = root / 'notices.json'
            uid = os.getuid()
            blob = '100644 ' + '1' * 40
            good_proof = {
                'ok': True, 'timed_out': False, 'risk_empty': False,
                'protected': ('kit/lib/a.py',),
                'changed_blobs': {'kit/lib/a.py': blob},
                'reviewed_blobs': {'kit/lib/a.py': blob},
                'waived_or_words': {},
                'problems': ('unrelated damaged log in other-job',),
            }

            # Missing blocked file -> refused; notice deduplicated on second call.
            with patch.object(rj, '_active', return_value=[]):
                r1 = rj.start_unattended('a' * 40, version='0.6.20', base_commit='b' * 40, base_version='0.6.19',
                                         store=store, blocked_path=blocked, notice_path=notices, expected_uid=uid,
                                         proof_data=good_proof, safe_swap_ready=True, submit_fn=lambda j: None)
                self.assertEqual(r1['action'], 'refuse')
                self.assertTrue(r1['notify'])
                r2 = rj.start_unattended('a' * 40, version='0.6.20', base_commit='b' * 40, base_version='0.6.19',
                                         store=store, blocked_path=blocked, notice_path=notices, expected_uid=uid,
                                         proof_data=good_proof, safe_swap_ready=True, submit_fn=lambda j: None)
                self.assertEqual(r2['action'], 'refuse')
                self.assertFalse(r2['notify'])

                # Program files changed but risk tool named none -> refused with notice.
                rj.ensure_blocked_versions_file(blocked)
                empty_risk = rj.collect_unattended_proof('b' * 40, 'a' * 40, changed_paths=('kit/lib/a.py',),
                                                         risk_runner=lambda paths: ())
                self.assertTrue(empty_risk['risk_empty'])

                # Missing proof (e.g. deleted protected file -> reader returns None) -> plain 'no proof' refusal.
                missing_proof = rj.collect_unattended_proof('b' * 40, 'a' * 40, changed_paths=('kit/lib/a.py',),
                                                            risk_runner=lambda paths: ('kit/lib/a.py',),
                                                            proof_reader=lambda *a, **k: None)
                r_noproof = rj.start_unattended('a' * 40, version='0.6.21', base_commit='b' * 40, base_version='0.6.19',
                                                store=store, blocked_path=blocked, notice_path=notices, expected_uid=uid,
                                                proof_data=missing_proof, safe_swap_ready=True, submit_fn=lambda j: None)
                self.assertEqual(r_noproof['action'], 'refuse')
                self.assertTrue(any('no proof' in msg for _, msg in r_noproof['reasons']))

                # Unrelated damaged-log problem is surfaced in proof_problems, does NOT refuse; job carries mode='unattended'.
                submitted = []
                with patch.object(rj, '_queue', side_effect=lambda k, c, r, **d: {'id': 'job-1', 'commit': c, 'run': r, **d}):
                    r_ok = rj.start_unattended('a' * 40, version='0.6.20', base_commit='b' * 40, base_version='0.6.19',
                                               store=store, blocked_path=blocked, notice_path=notices, expected_uid=uid,
                                               proof_data=good_proof, safe_swap_ready=True, submit_fn=submitted.append)
                self.assertEqual(r_ok['action'], 'install')
                self.assertEqual(r_ok['mode'], 'unattended')
                self.assertEqual(submitted[0]['mode'], 'unattended')
                self.assertEqual(r_ok['proof_problems'], ('unrelated damaged log in other-job',))

    def test_verify_in_lock_timeout_stop_last_and_started_settlement(self):
        import om_admin_store as st
        import om_release as rel
        import om_release_jobs as rj

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.set_installs('on', by='owner-card', reason='test', now=st.INSTALLS_ON_EARLIEST)
            blocked = root / 'blocked.json'
            rj.ensure_blocked_versions_file(blocked)
            uid = os.getuid()
            blob = '100644 ' + '2' * 40
            good_proof = {
                'ok': True, 'timed_out': False, 'risk_empty': False,
                'protected': ('kit/lib/a.py',),
                'changed_blobs': {'kit/lib/a.py': blob},
                'reviewed_blobs': {'kit/lib/a.py': blob},
                'waived_or_words': {}, 'problems': (),
            }

            # Missing safe-swap lane -> refused before exchange.
            with self.assertRaises(rel.ControlStopError):
                rj.verify_in_lock(target_version='0.6.20', target_commit='a' * 40, base_version='0.6.19',
                                  base_commit='b' * 40, lane_prepared=None, store=store,
                                  blocked_path=blocked, expected_uid=uid, proof_data=good_proof)

            # Over-limit in-lock proof -> refused before exchange.
            with self.assertRaises(rel.ControlStopError):
                rj.verify_in_lock(target_version='0.6.20', target_commit='a' * 40, base_version='0.6.19',
                                  base_commit='b' * 40, lane_prepared=({'id': 'lane-1'},), store=store,
                                  blocked_path=blocked, expected_uid=uid,
                                  proof_data={'ok': False, 'timed_out': True, 'problems': ('timeout',)})

            # Live Stop read as very last step before exchange: refuses and cleans up 'started'.
            with self.assertRaises(rel.ControlStopError):
                rj.verify_in_lock(target_version='0.6.20', target_commit='a' * 40, base_version='0.6.19',
                                  base_commit='b' * 40, lane_prepared=({'id': 'lane-1'},), store=store,
                                  blocked_path=blocked, expected_uid=uid, proof_data=good_proof,
                                  live_stop_reader=lambda: ('stopped', True))
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['failed'], ())

            # Passing in-lock check writes 'started' before exchange.
            rj.verify_in_lock(target_version='0.6.20', target_commit='a' * 40, base_version='0.6.19',
                              base_commit='b' * 40, lane_prepared=({'id': 'lane-1'},), store=store,
                              blocked_path=blocked, expected_uid=uid, proof_data=good_proof)
            self.assertEqual(rj.read_blocked_versions(blocked, expected_uid=uid)['entries']['0.6.20']['status'], 'started')

    def test_nothing_in_kit_calls_start_unattended_and_ordinary_apply_default_is_false(self):
        import inspect
        import om_release as rel

        kit_root = pathlib.Path(__file__).resolve().parents[1] / 'kit'
        callers = []
        for py in kit_root.rglob('*.py'):
            text = py.read_text(encoding='utf-8')
            for i, line in enumerate(text.splitlines(), 1):
                if 'start_unattended(' in line and not line.lstrip().startswith('def '):
                    callers.append(f'{py.relative_to(kit_root)}:{i}')
        self.assertEqual(callers, [])
        self.assertIs(inspect.signature(rel.apply).parameters['unattended'].default, False)


if __name__ == '__main__':
    unittest.main()
