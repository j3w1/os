"""Negative controls: missing, skipped, failing, replaced or substituted Pod checks fail PR checks and Cut."""

from __future__ import annotations

from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import unittest

from tests.support import OS_ROOT, POD_PACKAGE_ROOT, POD_TEST_ROOT, PodCase

RUNNER = POD_TEST_ROOT / "run_pod_checks.py"


class PodCiGateNegativeControlTests(PodCase):
    def _make_disposable_repo(self) -> Path:
        repo = self.tmp / "repo"
        shutil.copytree(POD_PACKAGE_ROOT, repo / "kit/lib/pod", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(POD_TEST_ROOT / "tests/models", repo / "tests/pod/tests/models",
                        ignore=shutil.ignore_patterns("__pycache__"))
        (repo / "tests/pod/tests/__init__.py").write_text("", encoding="utf-8")
        shutil.copy2(POD_TEST_ROOT / "tests/support.py", repo / "tests/pod/tests/support.py")
        shutil.copy2(RUNNER, repo / "tests/pod/run_pod_checks.py")
        return repo

    def _run_gate(self, repo: Path, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {"PATH": "/usr/bin:/bin"}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-B", str(repo / "tests/pod/run_pod_checks.py"),
             "--repo", str(repo), "--suites", "models", "--skip-static", "--skip-smoke", "--jobs", "2"],
            env=env, cwd=repo, capture_output=True, text=True, timeout=60,
        )

    def _cut_jobs(self) -> list[dict[str, str]]:
        groups = runpy.run_path(str(OS_ROOT / "tools/ci-groups.py"))["GROUPS"]
        return [
            {"name": "static", "status": "completed", "conclusion": "success"},
            *({"name": name, "status": "completed", "conclusion": "success"} for name in groups),
            {"name": "Pod checks", "status": "completed", "conclusion": "success"},
            {"name": "Check the full test inventory", "status": "completed", "conclusion": "success"},
        ]

    def test_unmodified_copy_passes_with_verified_kit_lib_pod_origin(self):
        repo = self._make_disposable_repo()
        res = self._run_gate(repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("models: 3 modules, 85 tests, 0 skipped", res.stdout)
        self.assertIn(str((repo / "kit/lib/pod").resolve()), res.stdout)

    def test_missing_test_module_blocks_runner_and_cut(self):
        repo = self._make_disposable_repo()
        (repo / "tests/pod/tests/models/test_registry.py").unlink()
        res = self._run_gate(repo)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("test_registry", res.stdout + res.stderr)

        build_release = runpy.run_path(str(OS_ROOT / "tools/build-release.py"))
        jobs = [j for j in self._cut_jobs() if j["name"] != "Pod checks"]
        self.assertFalse(build_release["is_full_green_run"](jobs))

    def test_skipped_test_blocks_runner_and_cut(self):
        repo = self._make_disposable_repo()
        target = repo / "tests/pod/tests/models/test_registry.py"
        target.write_text(
            target.read_text(encoding="utf-8")
            + "\nclass DeliberateSkip(unittest.TestCase):\n"
            + "    @unittest.skip('deliberate negative control')\n"
            + "    def test_deliberate_skip(self):\n"
            + "        pass\n",
            encoding="utf-8",
        )
        res = self._run_gate(repo)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("skipped", (res.stdout + res.stderr).lower())

        build_release = runpy.run_path(str(OS_ROOT / "tools/build-release.py"))
        jobs = [dict(j, conclusion="skipped") if j["name"] == "Pod checks" else j for j in self._cut_jobs()]
        self.assertFalse(build_release["is_full_green_run"](jobs))

    def test_failing_test_blocks_runner_and_cut(self):
        repo = self._make_disposable_repo()
        target = repo / "tests/pod/tests/models/test_registry.py"
        target.write_text(
            target.read_text(encoding="utf-8")
            + "\nclass DeliberateFailure(unittest.TestCase):\n"
            + "    def test_deliberate_failure(self):\n"
            + "        self.fail('deliberate negative control')\n",
            encoding="utf-8",
        )
        res = self._run_gate(repo)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("test_deliberate_failure", res.stdout + res.stderr)

        build_release = runpy.run_path(str(OS_ROOT / "tools/build-release.py"))
        jobs = [dict(j, conclusion="failure") if j["name"] == "Pod checks" else j for j in self._cut_jobs()]
        self.assertFalse(build_release["is_full_green_run"](jobs))

    def test_replaced_or_stubbed_test_module_blocks_runner_and_cut(self):
        for label, body in (
            ("empty_module", "import unittest\n"),
            ("one_test_stub", "import unittest\nclass Stub(unittest.TestCase):\n    def test_stub(self): pass\n"),
        ):
            with self.subTest(case=label):
                repo = self._make_disposable_repo()
                (repo / "tests/pod/tests/models/test_registry.py").write_text(body, encoding="utf-8")
                res = self._run_gate(repo)
                self.assertNotEqual(res.returncode, 0, res.stdout)
                shutil.rmtree(repo)

        build_release = runpy.run_path(str(OS_ROOT / "tools/build-release.py"))
        jobs = [dict(j, name="Substituted checks") if j["name"] == "Pod checks" else j for j in self._cut_jobs()]
        self.assertFalse(build_release["is_full_green_run"](jobs))

    def test_substituted_or_missing_pod_package_blocks_runner(self):
        # 1. Substituted imposter `pod` earlier on PYTHONPATH must fail origin verification.
        repo = self._make_disposable_repo()
        imposter_parent = self.tmp / "imposter-site"
        shutil.copytree(POD_PACKAGE_ROOT, imposter_parent / "pod", ignore=shutil.ignore_patterns("__pycache__"))
        res = self._run_gate(repo, extra_env={"PYTHONPATH": str(imposter_parent)})
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("origin", (res.stdout + res.stderr).lower())

        # 2. Missing kit/lib/pod must fail immediately.
        shutil.rmtree(repo / "kit/lib/pod")
        missing = self._run_gate(repo)
        self.assertNotEqual(missing.returncode, 0, missing.stdout)
        self.assertIn("kit/lib/pod", missing.stdout + missing.stderr)
