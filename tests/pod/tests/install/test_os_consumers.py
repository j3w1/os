"""Real OS consumer proofs against kit/lib/pod: verified module origin, meaningful output, fail on missing package."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.support import OS_ROOT, POD_IMPORT_PARENT, POD_PACKAGE_ROOT, PodCase


def _ensure_os_lib_on_path() -> None:
    lib_str = str(POD_IMPORT_PARENT)
    if lib_str not in sys.path:
        sys.path.insert(0, lib_str)


class RealOsConsumerTests(PodCase):
    def test_om_pod_reads_uses_real_kit_lib_pod_and_fails_when_package_missing(self):
        _ensure_os_lib_on_path()
        import om_pod_reads as r
        import pod
        from pod import commands as pod_commands, gitio as pod_gitio, state as pod_state

        self.assertEqual(Path(pod.__file__).resolve().parent, POD_PACKAGE_ROOT.resolve())
        entries = [
            {
                "n": 0, "at": "2026-11-27T10:00:00Z", "kind": "objective", "id": "issue-590",
                "repository": "j3w1/os", "worktree": "/work/wt",
                "branch": "orca/wt", "run": "run_ok", "target": "main",
                "source": {"kind": "issue", "repository": "j3w1/os", "number": 590, "title": "Consumer check"},
            },
            {
                "n": 1, "at": "2026-11-27T10:01:00Z", "kind": "assignment", "id": "a1",
                "role": "implement", "profile": "build-deep", "title": "First",
                "task": "task_1", "dispatch": "ctx_1",
                "route": "codex/gpt-6.2-sol/high", "effective": "codex/gpt-6.2-sol/high",
            },
            {
                "n": 2, "at": "2026-11-27T10:02:00Z", "kind": "assignment", "id": "a2",
                "role": "review", "profile": "review-deep", "title": "Second",
                "task": "task_2", "dispatch": "ctx_2",
                "route": "codex/gpt-6.2-sol/high", "effective": "codex/gpt-6.2-sol/high",
            },
            {
                "n": 3, "at": "2026-11-27T10:03:00Z", "kind": "fact", "fact": "result",
                "assignment": "a2", "role": "review", "decision": "read", "outcome": "succeeded",
            },
        ]
        folded = pod_state.fold(entries)
        fake_root = Path("/nonexistent")
        with (
            patch.object(pod_gitio, "commit", return_value="a" * 40),
            patch.object(pod_commands.log, "every", return_value=()),
            patch.object(pod_commands.routefile, "load", return_value=pod_commands.routefile.Preferences(fake_root)),
        ):
            view = pod_commands.view(fake_root, folded, target=fake_root / f"{folded.id}.jsonl", remote=False, gate=False)
        view["assignment_records"], view["events"] = pod_commands._assignment_records(folded)
        self.assertTrue(view["assignment_records"])

        row = r.Row(
            objective="issue-590", repository="j3w1/os", worktree="/work/wt",
            branch="orca/wt", run="run_ok", pr=None, target="main",
            opened="2026-11-27T10:00:00Z",
            unaccepted=(("a1", "task_1", "ctx_1"), ("a2", "task_2", "ctx_2")),
        )
        res = r.assignment_roles_result(row, view)
        self.assertTrue(res.ok)
        self.assertEqual(set(res.roles), {"a1"})
        self.assertEqual(res.evidence["a1"], r.AssignmentEvidence("positive", "ok"))
        self.assertEqual(res.evidence["a2"], r.AssignmentEvidence("absent", "accepted"))

        # Negative control: running OS's own test_pod_reads formatter test with kit/lib/pod absent must fail
        # (never falling back to canned sample data).
        missing_root = self.tmp / "missing-pod-os-root"
        missing_root.mkdir()
        probe_code = (
            "import pathlib, sys, unittest\n"
            "from unittest.mock import patch\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import support, test_pod_reads\n"
            "case = test_pod_reads.ObjectiveDeliveryAndUnacceptedTests("
            "'test_a15_1_pod0237_same_fold_typed_contract_in_memory_formatter_and_pre_typed_distinction')\n"
            "result = unittest.TestResult()\n"
            "with patch.object(support, 'ROOT', pathlib.Path(sys.argv[2])):\n"
            "    case.run(result)\n"
            "if result.wasSuccessful():\n"
            "    raise SystemExit('formatter unexpectedly passed with kit/lib/pod missing')\n"
            "details = '\\n'.join(tb for _, tb in result.failures + result.errors)\n"
            "assert 'kit/lib/pod is missing' in details, details\n"
        )
        probe = subprocess.run(
            [sys.executable, "-IB", "-c", probe_code, str(OS_ROOT / "tests"), str(missing_root)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)

    def test_om_fallback_drill_uses_real_kit_lib_pod_and_fails_when_package_missing(self):
        _ensure_os_lib_on_path()
        import om_fallback_drill as drill
        import om_pod_reads as pod_reads

        home = self.tmp / "drill-home"
        config_dir = home / ".config/pod"
        config_dir.mkdir(parents=True)
        (config_dir / "config.yaml").write_text(
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  claude/claude-opus-5-6/medium: enabled\n"
            "profiles:\n"
            "  review-fast: review codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium\n"
            "  scout-fast: investigate antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n",
            encoding="utf-8",
        )
        probe_script = (
            "import json, pathlib, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import pod\n"
            "assert pathlib.Path(pod.__file__).resolve().parent == pathlib.Path(sys.argv[2]).resolve(), pod.__file__\n"
            + drill.POD_DRILL_CONFIG
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "POD_CONFIG_HOME": str(config_dir),
        }
        proc = subprocess.run(
            [sys.executable, "-IB", "-c", probe_script, str(POD_IMPORT_PARENT), str(POD_PACKAGE_ROOT)],
            cwd=home, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = pod_reads.successful_status(proc.returncode, proc.stdout.encode("utf-8"))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["status"], "ok")
        self.assertIn("antigravity/gemini-4-neon/medium", parsed["enabled"])
        self.assertIn("review-fast", parsed["profiles"])
        self.assertIn("claude/claude-opus-5-6/medium", parsed["anthropic_routes"])

        tiers, projected = drill._coordinator_chains()
        now = 1797190900
        pool = lambda remaining: {"state": "ok", "available": True, "updated_at": now,
                                  "weekly": {"used_percent": 100 - remaining, "resets_at": now + 3600}}
        snapshot = {"ok": True, "pools": {
            "codex": pool(90), "agy-claude": pool(50), "agy-gemini": pool(75), "claude-max": pool(40),
        }}
        with patch.object(drill.quota, "POD_CONFIG_DEFAULT", config_dir / "config.yaml"):
            report = drill.build_report(
                parsed, snapshot,
                tiers=tiers, complex_projected=projected, now=now, history={},
            )
        self.assertTrue(report["observed_codex"]["available"], report["observed_codex"])
        self.assertTrue(any(row["landing"] is not None for row in report["scenarios"][0]["roles"]),
                        report["scenarios"][0]["roles"])

        # Negative control: missing package yields empty unreadable config, never sample data.
        missing_home = self.tmp / "no-pod-home"
        missing_home.mkdir()
        with patch.object(drill.c, "HOME", missing_home), patch.dict(os.environ, {"HOME": str(missing_home)}, clear=False):
            missing_cfg = drill._read_pod_config()
        self.assertEqual(missing_cfg, {})
        missing_report = drill.build_report(
            missing_cfg, {"ok": True, "pools": {}},
            tiers=tiers, complex_projected=projected, now=1797190900, history={},
        )
        self.assertFalse(missing_report["observed_codex"]["available"])
        self.assertIn("pod_config_unreadable", missing_report["observed_codex"]["reasons"])

    def test_om_toolchain_verifies_real_kit_lib_pod_and_fails_when_package_missing(self):
        _ensure_os_lib_on_path()
        import om_toolchain as tc
        from pod import installer as pod_installer

        expected_version = (POD_PACKAGE_ROOT / "VERSION").read_text(encoding="ascii").strip()
        expected_digest = pod_installer.bundle_digest(POD_PACKAGE_ROOT)
        home = (self.tmp / "tc-home").resolve()
        placed = home / ".agents/skills/pod"
        shutil.copytree(POD_PACKAGE_ROOT, placed, ignore=shutil.ignore_patterns("__pycache__"))
        receipt = home / ".local/share/pod/install.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({
            "schema": "pod-install/v1",
            "status": "installed",
            "target": {"version": expected_version, "digest": expected_digest},
        }), encoding="utf-8")

        with patch.object(tc, "HOME", home):
            material = tc.pod_material()
        self.assertEqual(material["version"], expected_version)
        self.assertEqual(material["bundle_digest"], expected_digest)
        self.assertEqual(len(material["blobs"]), 39)
        expected_version_blob = hashlib.sha1(
            b"blob " + str(len((POD_PACKAGE_ROOT / "VERSION").read_bytes())).encode() + b"\0"
            + (POD_PACKAGE_ROOT / "VERSION").read_bytes()
        ).hexdigest()
        self.assertEqual(material["blobs"]["skills/pod/VERSION"], expected_version_blob)

        # Negative controls: tampered or missing Pod package must fail, never substitute sample data.
        (placed / "bundle.py").unlink()
        with patch.object(tc, "HOME", home), self.assertRaises(ValueError):
            tc.pod_material()
        shutil.rmtree(placed)
        with patch.object(tc, "HOME", home), self.assertRaises((OSError, ValueError)):
            tc.pod_material()
