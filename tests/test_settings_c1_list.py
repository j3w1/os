"""Guard the c1 all-modules-minus-EXCLUDED second-settings check and main-only hosted leg.

Mocked: no network or live host state; inspects repository files and git HEAD~1.
"""
import support  # noqa: F401  (kit/lib on sys.path; owner guard)

import ast
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import om_settings
from support import ROOT, tool

C1 = tool('c1-second-settings')
GROUPS = tool('ci-groups')


def _parse_literal_assignment(source: str, name: str):
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    return None


def _check_grow_only(previous: set[str], current: set[str], existing: set[str]) -> list[str]:
    """Return any still-existing modules from `previous` that were dropped from `current`."""
    return sorted((previous & existing) - current)


class C1SecondSettingsListTests(unittest.TestCase):
    def test_every_test_module_is_enrolled_or_named_in_excluded_with_reason(self):
        C1.check_modules(ROOT)
        existing = {p.stem for p in (ROOT / 'tests').glob('test_*.py')}
        enrolled = set(C1.enrolled_modules(root=ROOT))
        excluded = set(C1.EXCLUDED)
        self.assertEqual(enrolled & excluded, set())
        self.assertEqual(enrolled | excluded, existing)
        for name, reason in C1.EXCLUDED.items():
            self.assertTrue(isinstance(reason, str) and reason.strip(), f'Missing reason for {name}')
        p1 = set(C1.enrolled_modules(part=1, root=ROOT))
        p2 = set(C1.enrolled_modules(part=2, root=ROOT))
        self.assertEqual(p1 & p2, set())
        self.assertEqual(p1 | p2, enrolled)

    def test_excluded_list_never_grows_and_enrolled_modules_never_drop(self):
        # Parent commit must exist (main.yml uses fetch-depth: 2); a shallow clone without HEAD~1 fails loudly.
        parent = subprocess.run(
            ['git', 'rev-parse', '--verify', 'HEAD~1'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            parent.returncode,
            0,
            f'HEAD~1 unavailable (shallow checkout would disable grow-only guard): {parent.stderr}',
        )
        existed = subprocess.run(
            ['git', 'cat-file', '-e', 'HEAD~1:tools/c1-second-settings.py'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if existed.returncode != 0:
            return
        proc = subprocess.run(
            ['git', 'show', 'HEAD~1:tools/c1-second-settings.py'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f'git show HEAD~1 failed: {proc.stderr}')
        existing = {p.stem for p in (ROOT / 'tests').glob('test_*.py')}
        current_enrolled = set(C1.enrolled_modules(root=ROOT))
        prev_excluded = _parse_literal_assignment(proc.stdout, 'EXCLUDED')
        if prev_excluded is not None:
            added_exclusions = sorted(set(C1.EXCLUDED) - set(prev_excluded))
            self.assertEqual(
                added_exclusions,
                [],
                f'c1 EXCLUDED list may only shrink; newly excluded since HEAD~1: {added_exclusions}',
            )
            return
        prev_modules = _parse_literal_assignment(proc.stdout, 'MODULES')
        if prev_modules is not None:
            dropped = _check_grow_only(set(prev_modules), current_enrolled, existing)
            self.assertEqual(
                dropped,
                [],
                f'c1 enrolled modules may only grow; existing modules dropped since HEAD~1: {dropped}',
            )

    def test_equal_count_module_swap_is_caught_by_grow_only_guard(self):
        existing = {'test_a', 'test_b', 'test_c'}
        previous = {'test_a', 'test_b'}
        swapped = {'test_a', 'test_c'}
        self.assertEqual(_check_grow_only(previous, swapped, existing), ['test_b'])
        self.assertEqual(_check_grow_only(previous, {'test_a', 'test_b', 'test_c'}, existing), [])

    def test_both_second_settings_variants_are_valid_and_non_default(self):
        for variant, expected_gw in (('no-gateway', False), ('with-gateway', True)):
            with self.subTest(variant=variant):
                raw = C1.render_settings(variant)
                data = tomllib.loads(raw)
                self.assertEqual(data['gateway']['enabled'], expected_gw)
                self.assertEqual(data['owner_name'], 'alex')
                self.assertEqual(data['github_user'], 'alex-dev')
                self.assertEqual(data['machine_name'], 'anvil')
                self.assertNotIn(data['machine_name'], om_settings.INVENTED_VALUES)
                if hasattr(om_settings, '_check_step1_compatibility'):
                    with patch.object(om_settings, '_check_step1_compatibility', lambda d: []):
                        parsed = om_settings.validate(data)
                else:
                    parsed = om_settings.validate(data)
                om_settings.check_not_invented(parsed)
                self.assertEqual(parsed['gateway']['enabled'], expected_gw)
                self.assertEqual(parsed['owner_name'], 'alex')
                self.assertEqual(parsed['github_user'], 'alex-dev')

    def test_main_workflow_defines_main_only_second_settings_leg_for_both_variants(self):
        workflow = (ROOT / '.github/workflows/main.yml').read_text(encoding='utf-8')
        # Check fetch-depth: 2 on the shared &checkout anchor specifically.
        checkout_match = re.search(r'- &checkout\n((?:        [^\n]*\n)+)', workflow)
        self.assertIsNotNone(checkout_match, '&checkout anchor not found in main.yml')
        self.assertIn('fetch-depth: 2', checkout_match.group(1))
        # Scope job checks strictly to the second_settings job block (stopping at any subsequent job key).
        marker = '\n  second_settings:\n'
        self.assertIn(marker, workflow)
        after = workflow.split(marker, 1)[1]
        next_job = re.search(r'\n  [A-Za-z0-9_-]+:\n', after)
        block = after[:next_job.start()] if next_job else after
        self.assertIn("github.event_name == 'push' || github.event_name == 'workflow_dispatch'", block)
        self.assertIn('needs: coverage', block)
        self.assertIn('variant: [no-gateway, with-gateway]', block)
        self.assertIn('part: [1, 2]', block)
        self.assertIn('tools/c1-second-settings.py run', block)
        self.assertIn('--part', block)
        self.assertIn('--baseline-planned', block)
        self.assertIn('--baseline-skipped', block)

    def test_shared_by_name_coverage_allows_baseline_skips_and_rejects_missing_or_extra_skips(self):
        planned = ['test_a.T.test_1', 'test_a.T.test_2', 'test_a.T.test_setup_skipped']
        started = ['test_a.T.test_1', 'test_a.T.test_2']
        skips = [{'id': 'test_a.T.test_setup_skipped', 'reason': 'unshare disallowed'}]
        normal_planned = [*planned, 'test_other.T.test_9']
        ran, whole, skipped_ids = GROUPS.verify_test_coverage(
            planned, started, skips,
            baseline_skipped={'test_a.T.test_setup_skipped'},
            baseline_planned=normal_planned,
            modules=('test_a',),
        )
        self.assertEqual(ran, ['test_a.T.test_1', 'test_a.T.test_2'])
        self.assertEqual(whole, {'test_a.T.test_setup_skipped'})
        self.assertEqual(skipped_ids, ['test_a.T.test_setup_skipped'])

        # Missing test (neither started nor skipped) fails and names the missing test.
        with self.assertRaisesRegex(SystemExit, 'test_a.T.test_2'):
            GROUPS.verify_test_coverage(planned, ['test_a.T.test_1'], skips,
                                        baseline_skipped={'test_a.T.test_setup_skipped'})

        # A test omitted from BOTH variant planned and started lists fails against normal baseline_planned.
        with self.assertRaisesRegex(SystemExit, 'test_a.T.test_2'):
            GROUPS.verify_test_coverage(
                ['test_a.T.test_1', 'test_a.T.test_setup_skipped'],
                ['test_a.T.test_1'],
                skips,
                baseline_skipped={'test_a.T.test_setup_skipped'},
                baseline_planned=normal_planned,
                modules=('test_a',),
            )

        # A skip present only under second settings (absent from normal baseline) fails and names it.
        with self.assertRaisesRegex(SystemExit, 'test_a.T.test_setup_skipped'):
            GROUPS.verify_test_coverage(planned, started, skips, baseline_skipped=set())

    def test_sitecustomize_keeps_second_settings_for_ordinary_modules_and_fails_loudly_when_broken(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            (tmp / 'sitecustomize.py').write_text(C1._SITECUSTOMIZE, encoding='utf-8')
            settings_path = tmp / 'settings.toml'
            settings_path.write_text(C1.render_settings('no-gateway'), encoding='utf-8')
            os.chmod(settings_path, 0o644)

            env = dict(os.environ)
            env['OM_C1_SETTINGS_FILE'] = str(settings_path)
            env['OM_C1_REPO_ROOT'] = str(ROOT)
            env['PYTHONPATH'] = str(tmp)

            # 1) Ordinary module sees owner_name == 'alex'; patching SETTINGS_PATH delegates to _real_load_core;
            #    corrupting _path while SETTINGS_PATH == _path fails loudly with SettingsError (no fallback).
            probe = (
                'import pathlib, om_settings\n'
                'assert om_settings.core_snapshot()["owner_name"] == "alex"\n'
                'assert om_settings.load_core()["owner_name"] == "alex"\n'
                'orig = om_settings.SETTINGS_PATH\n'
                'om_settings._REAL_SETTINGS_READ = False\n'
                'om_settings.SETTINGS_PATH = orig.parent / "missing.toml"\n'
                'delegated = om_settings.load_core()\n'
                'assert delegated["owner_name"] != "alex"\n'
                'assert om_settings._REAL_SETTINGS_READ is True\n'
                'om_settings.SETTINGS_PATH = orig\n'
                'orig.write_text("not = [valid toml", encoding="utf-8")\n'
                'try:\n'
                '    om_settings.load_core()\n'
                'except om_settings.SettingsError:\n'
                '    print("OK")\n'
                'else:\n'
                '    raise SystemExit("expected SettingsError for broken second settings file")\n'
            )
            proc = subprocess.run([sys.executable, '-c', probe], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f'stdout={proc.stdout!r} stderr={proc.stderr!r}')
            self.assertEqual(proc.stdout.strip(), 'OK')

            # 2) Startup with a broken OM_C1_SETTINGS_FILE exits 97 immediately rather than falling back.
            broken = subprocess.run(
                [sys.executable, '-c', 'print("should-not-run")'],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(broken.returncode, 97, f'stdout={broken.stdout!r} stderr={broken.stderr!r}')
            self.assertNotIn('should-not-run', broken.stdout)


if __name__ == '__main__':
    unittest.main()
