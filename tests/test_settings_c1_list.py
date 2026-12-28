"""Guard the grow-only c1 second-settings module list and main-only hosted leg.

Mocked: no network or live host state; inspects repository files and git HEAD~1 when available.
"""
import support  # noqa: F401  (kit/lib on sys.path; owner guard)

import ast
import subprocess
import tomllib
import unittest
from unittest.mock import patch

import om_settings
from support import ROOT, tool

C1 = tool('c1-second-settings')
GROUPS = tool('ci-groups')

# Minimum count of verified modules; only ever increases as more groups pass under c1.
FLOOR_COUNT = 144


def _parse_modules_from_source(source: str) -> tuple[str, ...]:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == 'MODULES':
            return tuple(ast.literal_eval(node.value))
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == 'MODULES':
                    return tuple(ast.literal_eval(node.value))
    raise AssertionError('MODULES assignment not found in tools/c1-second-settings.py')


def _check_grow_only(previous: set[str], current: set[str], existing: set[str]) -> list[str]:
    """Return any still-existing modules from `previous` that were dropped from `current`."""
    return sorted((previous & existing) - current)


class C1SecondSettingsListTests(unittest.TestCase):
    def test_module_list_is_sorted_unique_valid_and_owned_in_ci_groups(self):
        C1.check_modules(ROOT)
        self.assertGreaterEqual(len(C1.MODULES), FLOOR_COUNT)
        grouped = {m for mods in GROUPS.GROUPS.values() for m in mods}
        missing_group = sorted(set(C1.MODULES) - grouped)
        self.assertEqual(missing_group, [], f'Modules missing from tools/ci-groups.py: {missing_group}')

    def test_module_list_never_drops_an_existing_module_from_previous_commit(self):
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
            # First commit introducing tools/c1-second-settings.py.
            return
        proc = subprocess.run(
            ['git', 'show', 'HEAD~1:tools/c1-second-settings.py'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f'git show HEAD~1 failed: {proc.stderr}')
        previous = set(_parse_modules_from_source(proc.stdout))
        existing = {p.stem for p in (ROOT / 'tests').glob('test_*.py')}
        dropped = _check_grow_only(previous, set(C1.MODULES), existing)
        self.assertEqual(
            dropped,
            [],
            f'c1 module list may only grow; existing modules dropped since HEAD~1: {dropped}',
        )

    def test_equal_count_module_swap_is_caught_by_grow_only_guard(self):
        existing = {'test_a', 'test_b', 'test_c'}
        previous = {'test_a', 'test_b'}
        swapped = {'test_a', 'test_c'}  # Same count (2), but test_b dropped!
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
        self.assertIn('fetch-depth: 2', workflow)
        marker = '\n  second_settings:\n'
        self.assertIn(marker, workflow)
        block = workflow.split(marker, 1)[1]
        self.assertIn("github.event_name == 'push' || github.event_name == 'workflow_dispatch'", block)
        self.assertIn('needs: coverage', block)
        self.assertIn('variant: [no-gateway, with-gateway]', block)
        self.assertIn('tools/c1-second-settings.py run', block)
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


if __name__ == '__main__':
    unittest.main()
