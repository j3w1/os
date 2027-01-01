"""OS hosted CI and Cut wiring for Pod checks (replaces standalone Pod workflow checks)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import runpy
import unittest

from tests.support import OS_ROOT, POD_TEST_ROOT


def _load_runner():
    path = POD_TEST_ROOT / "run_pod_checks.py"
    spec = importlib.util.spec_from_file_location("pod_ci_runner_check", path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Could not load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OsWorkflowWiringTests(unittest.TestCase):
    def setUp(self):
        self.main_yml = (OS_ROOT / ".github/workflows/main.yml").read_text(encoding="utf-8")
        self.pr_yml = (OS_ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
        self.build_release = runpy.run_path(str(OS_ROOT / "tools/build-release.py"))
        self.ci_groups = runpy.run_path(str(OS_ROOT / "tools/ci-groups.py"))

    def test_main_workflow_runs_required_pod_checks_job(self):
        # Dedicated `pod:` job named `Pod checks` runs unconditionally (no `if:` skip) on Main and PRs.
        match = re.search(r"^  pod:\n(?P<body>(?:    .*\n|\n)*)", self.main_yml, re.MULTILINE)
        self.assertIsNotNone(match, "Missing `pod` job in .github/workflows/main.yml")
        body = match.group("body")
        self.assertIn("    name: Pod checks\n", body)
        self.assertNotRegex(body, re.compile(r"^    if:", re.MULTILINE),
                            "Pod checks job must never be conditionally skipped")
        self.assertIn("python3 -B tests/pod/run_pod_checks.py", body)
        self.assertIn("zsh", body)

    def test_pr_aggregate_requires_checks_workflow_including_pod_checks(self):
        self.assertIn("uses: ./.github/workflows/main.yml", self.pr_yml)
        self.assertIn("name: PR checks passed", self.pr_yml)
        self.assertIn('CHECKS: ${{ needs.checks.result }}', self.pr_yml)
        self.assertIn('test "$CHECKS" = success', self.pr_yml)

    def test_cut_requires_pod_checks_job(self):
        groups = self.ci_groups["GROUPS"]
        full_jobs = [
            {"name": "static", "status": "completed", "conclusion": "success"},
            *({"name": name, "status": "completed", "conclusion": "success"} for name in groups),
            {"name": "Pod checks", "status": "completed", "conclusion": "success"},
            {"name": "Check the full test inventory", "status": "completed", "conclusion": "success"},
        ]
        is_full = self.build_release["is_full_green_run"]
        self.assertTrue(is_full(full_jobs))
        without_pod = [job for job in full_jobs if job["name"] != "Pod checks"]
        self.assertFalse(is_full(without_pod))
        for bad_conclusion in ("failure", "skipped", "cancelled"):
            with self.subTest(conclusion=bad_conclusion):
                altered = without_pod + [{"name": "Pod checks", "status": "completed", "conclusion": bad_conclusion}]
                self.assertFalse(is_full(altered))
        substituted = without_pod + [{"name": "Other checks", "status": "completed", "conclusion": "success"}]
        self.assertFalse(is_full(substituted))

    def test_every_pod_test_directory_and_module_matches_checked_in_inventory(self):
        runner = _load_runner()
        tests_root = POD_TEST_ROOT / "tests"
        found_dirs = sorted(p.name for p in tests_root.iterdir() if p.is_dir() and any(p.glob("test_*.py")))
        self.assertEqual(found_dirs, sorted(runner.EXPECTED_MODULES))
        for suite, expected in runner.EXPECTED_MODULES.items():
            on_disk = tuple(sorted(p.stem for p in (tests_root / suite).glob("test_*.py")))
            self.assertEqual(on_disk, expected, f"Suite {suite} module inventory mismatch")

    def test_os_test_discovery_neither_collects_nor_rejects_nested_pod_tests(self):
        os_runner = runpy.run_path(str(OS_ROOT / "tools/run-tests.py"))
        discovered = set(os_runner["modules"]())
        # None of the nested tests/pod/tests/** modules are collected as top-level OS modules.
        self.assertFalse(any("pod/tests" in name for name in discovered))
        self.assertNotIn("test_accept", discovered)
        self.assertNotIn("test_bundle_parity", discovered)
        # OS group ownership check remains clean with tests/pod/** present.
        self.ci_groups["check_groups"](self.ci_groups["GROUPS"], discovered)
