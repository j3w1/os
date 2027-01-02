"""Tests for carried pod.installer helpers and unconditional OS-only install/update refusal."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pod import installer, routefile
from tests.install.install_support import BUNDLE, VERSION, fixture_skill


class OsOnlyRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"),
            "CLAUDE_CONFIG_DIR": str(self.home / "claude"),
            "CODEX_HOME": str(self.home / "codex"),
            "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def test_installer_source_has_no_separate_repo_download_or_npx_paths(self):
        source = (BUNDLE / "installer.py").read_text(encoding="utf-8")
        for forbidden in ("SOURCE =", "REINSTALL =", "SKILLS_CLI", "urllib", "npx", "codeload.github.com", "install.sh"):
            self.assertNotIn(forbidden, source)
        self.assertFalse(hasattr(installer, "SOURCE"))
        self.assertFalse(hasattr(installer, "REINSTALL"))
        self.assertFalse(hasattr(installer, "SKILLS_CLI"))

    def test_install_and_update_and_main_refuse_unconditionally_across_all_receipt_states(self):
        receipt_file = self.home / "data/pod/install.json"
        stage = self.root / "stage"
        stage.mkdir()
        states = (
            ("absent", None),
            ("standalone", json.dumps({
                "schema": "pod-install/v1", "status": "installed", "previous": None,
                "target": {"version": "0.23.115", "digest": "a" * 64},
                "launcher": str(self.home / ".local/bin/pod"), "launcher_digest": "b" * 64,
            })),
            ("os_managed", json.dumps({
                "schema": "os-pod-install/v1", "managed_by": "os", "status": "installed", "previous": None,
                "target": {"version": "0.6.700", "digest": "a" * 64},
                "os_release": {"version": "0.6.700", "commit": "1" * 40, "tree": "2" * 40, "manifest_digest": "3" * 64},
                "launcher": str(self.home / ".local/bin/pod"), "launcher_digest": "b" * 64,
            })),
            ("damaged", "{not json"),
        )
        for label, content in states:
            with self.subTest(receipt=label):
                if content is None:
                    receipt_file.unlink(missing_ok=True)
                else:
                    receipt_file.parent.mkdir(parents=True, exist_ok=True)
                    receipt_file.write_text(content, encoding="utf-8")
                before = receipt_file.read_bytes() if receipt_file.exists() else None
                with patch.dict(os.environ, self.env, clear=True):
                    with self.assertRaises(installer.InstallError) as ctx_i:
                        installer.install(stage)
                    self.assertEqual(ctx_i.exception.code, 2)
                    self.assertIn(installer.OS_REPAIR, str(ctx_i.exception))
                    with self.assertRaises(installer.InstallError) as ctx_u:
                        installer.update()
                    self.assertEqual(ctx_u.exception.code, 2)
                    self.assertIn(installer.OS_REPAIR, str(ctx_u.exception))
                    for argv in (["--update"], [str(stage)], []):
                        out, err = StringIO(), StringIO()
                        with redirect_stdout(out), redirect_stderr(err):
                            rc = installer.main(argv)
                        self.assertEqual(rc, 2)
                        self.assertEqual(out.getvalue(), "")
                        self.assertIn("managed by OS", err.getvalue())
                        self.assertIn(installer.OS_REPAIR, err.getvalue())
                        self.assertNotIn("install.sh", err.getvalue())
                        self.assertIn("Exit code: 2", err.getvalue())
                after = receipt_file.read_bytes() if receipt_file.exists() else None
                self.assertEqual(after, before)

    def test_launcher_script_install_and_update_refuse_and_missing_installer_is_clean(self):
        skill = fixture_skill(self.root / "placed")
        stage = self.root / "stage"
        stage.mkdir()
        for args in (("update",), ("__install", str(stage))):
            res = subprocess.run(
                [sys.executable, "-I", str(skill / "scripts/pod.py"), *args],
                cwd=self.home, env=self.env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("managed by OS", res.stderr)
            self.assertIn(installer.OS_REPAIR, res.stderr)
            self.assertNotIn("install.sh", res.stderr)

        receipt_file = self.home / "data/pod/install.json"
        receipt_file.parent.mkdir(parents=True, exist_ok=True)
        receipt_file.write_text(json.dumps({
            "schema": "os-pod-install/v1", "managed_by": "os", "status": "installing", "previous": None,
            "target": {"version": VERSION, "digest": "a" * 64},
            "os_release": {"version": VERSION, "commit": "1" * 40, "tree": "2" * 40, "manifest_digest": "3" * 64},
        }), encoding="utf-8")
        gate = subprocess.run(
            [sys.executable, "-I", str(skill / "scripts/pod.py"), "doctor", "--json"],
            cwd=self.home, env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(gate.returncode, 2)
        self.assertEqual(json.loads(gate.stdout)["error"]["code"], "install_incomplete")

        (skill / "installer.py").unlink()
        for args in (("doctor", "--json"), ("doctor",)):
            missing = subprocess.run(
                [sys.executable, "-I", str(skill / "scripts/pod.py"), *args],
                cwd=self.home, env=self.env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertNotIn("Traceback", missing.stderr)
            shown = missing.stdout if "--json" in args else missing.stderr
            self.assertIn("incomplete (missing installer.py)", shown)
            self.assertIn("sudo omctl host update apply", shown)
            self.assertNotIn("install.sh", shown)
            if "--json" in args:
                self.assertEqual(json.loads(missing.stdout)["error"]["code"], "bundle_incomplete")


class InstallerHelperTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_bundle_files_digest_and_optional_digest(self):
        skill = fixture_skill(self.root / "pod")
        names = installer.bundle_files(skill)
        self.assertIn("SKILL.md", names)
        self.assertIn("VERSION", names)
        self.assertIn("installer.py", names)
        digest = installer.bundle_digest(skill)
        self.assertEqual(len(digest), 64)
        self.assertEqual(installer.optional_digest(skill), digest)
        self.assertIsNone(installer.optional_digest(self.root / "absent"))
        (skill / "SKILL.md").unlink()
        with self.assertRaises(installer.InstallError):
            installer.bundle_digest(skill)
        self.assertIsNone(installer.optional_digest(skill))

    def test_read_receipt_and_is_os_managed_validation(self):
        rf = self.root / "install.json"
        self.assertIsNone(installer.read_receipt(rf))
        self.assertFalse(installer.is_os_managed(rf))

        os_rec = {
            "schema": "os-pod-install/v1", "managed_by": "os", "status": "installed", "previous": None,
            "target": {"version": "0.6.700", "digest": "a" * 64},
            "os_release": {"version": "0.6.700", "commit": "1" * 40, "tree": "2" * 40, "manifest_digest": "3" * 64},
        }
        rf.write_text(json.dumps(os_rec), encoding="utf-8")
        self.assertEqual(installer.read_receipt(rf), os_rec)
        self.assertTrue(installer.is_os_managed(rf))

        standalone = {
            "schema": "pod-install/v1", "status": "installed", "previous": None,
            "target": {"version": "0.23.115", "digest": "a" * 64},
        }
        rf.write_text(json.dumps(standalone), encoding="utf-8")
        self.assertEqual(installer.read_receipt(rf), standalone)
        self.assertFalse(installer.is_os_managed(rf))

        for bad in ("{bad json", json.dumps({"schema": "other/v1"}), json.dumps({**os_rec, "os_release": {}})):
            rf.write_text(bad, encoding="utf-8")
            with self.assertRaises(installer.InstallError):
                installer.read_receipt(rf)

        link = self.root / "link.json"
        link.symlink_to(rf)
        with self.assertRaisesRegex(installer.InstallError, "redirected"):
            installer.read_receipt(link)
        self.assertFalse(installer.is_os_managed(link))

    def test_launcher_owned_and_duplicates_and_paths_validation(self):
        launcher = self.root / "pod"
        self.assertEqual(installer.launcher_owned(launcher, set()), {"owned": False, "reason": "missing"})
        data = b"#!/bin/sh\n# os-pod-launcher/v1\n"
        launcher.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(installer.launcher_owned(launcher, {digest}), {"owned": True, "reason": "owned"})
        self.assertEqual(installer.launcher_owned(launcher, {"0" * 64}), {"owned": False, "reason": "foreign"})
        link = self.root / "pod-link"
        link.symlink_to(launcher)
        self.assertEqual(installer.launcher_owned(link, {digest}), {"owned": False, "reason": "symlink"})

        home = self.root / "home"
        canonical = home / ".agents/skills/pod"
        canonical.mkdir(parents=True)
        dup = home / "codex/skills/pod"
        dup.mkdir(parents=True)
        claude_link = home / "claude/skills/pod"
        claude_link.parent.mkdir(parents=True)
        claude_link.symlink_to(canonical)
        places = {"home": home, "canonical": canonical, "claude": home / "claude", "codex": home / "codex"}
        self.assertEqual(installer.duplicates(places), [str(dup)])

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": "relative/path"}, clear=True):
            with self.assertRaisesRegex(installer.InstallError, "absolute directory"):
                installer._paths()


class DefaultPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def _bundle_with_registry(self, name: str, raw: bytes) -> Path:
        dest = self.root / name
        (dest / "models").mkdir(parents=True)
        (dest / "models/registry.json").write_bytes(raw)
        return dest

    def test_shipped_registry_writes_profiles_review_agents_and_antigravity_without_ultra(self):
        cfg = self.root / "config.yaml"
        cfg.write_bytes(installer.default_preferences(BUNDLE))
        loaded = routefile.load(cfg)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        enabled = set(loaded.enabled())
        self.assertIn("antigravity/gemini-4-neon/high", enabled)
        self.assertIn("antigravity/claude-opus-5-5/high", enabled)
        self.assertIn("antigravity/claude-sonnet-5-5/high", enabled)
        for effort in ("low", "medium", "high", "xhigh", "max"):
            self.assertIn(f"codex/gpt-6.3-astra/{effort}", enabled)
        self.assertNotIn("codex/gpt-6.3-astra/ultra", enabled)
        self.assertEqual(loaded.review_agents, ["codex", "antigravity", "claude"])
        self.assertEqual(loaded.default_profiles,
                         {"implement": "build-fast", "review": "review-fast", "investigate": "scout"})
        self.assertEqual(set(loaded.profiles),
                         {"scout-fast", "scout", "scout-deep", "build-fast", "build-deep",
                          "ui-light", "ui-design", "review-fast", "review-deep"})
        self.assertTrue(loaded.profiles["scout"].mcp)
        self.assertTrue(loaded.profiles["scout-deep"].mcp)
        self.assertFalse(loaded.profiles["scout-fast"].mcp)

    def test_include_routes_false_and_unreadable_registry_fallback(self):
        no_routes = installer.default_preferences(BUNDLE, include_routes=False).decode("utf-8")
        self.assertIn("routes: {}\n", no_routes)
        bad = self._bundle_with_registry("bad", b"not json")
        self.assertEqual(
            installer.default_preferences(bad).decode("utf-8"),
            "schema: pod/v2\nroutes: {}\npreferred: null\npinned: null\nmerge_authorization: person\n",
        )

    def test_skips_mismatched_default_profiles_unknown_scope_and_quotes_yaml_literals(self):
        for name, registry, expect in (
            ("mismatched", {
                "schema": "pod-registry/v1",
                "models": [{"id": "model-a", "name": "Model A", "agent": "codex",
                            "provider": "OpenAI", "pool": "codex", "efforts": ["high", "ultra"]}],
                "defaults": {"schema": "pod/v2", "profiles": {"rev": "review codex/model-a/high"},
                             "default_profiles": {"implement": "rev"}},
            }, ("ok", ["codex/model-a/high"], {}, None)),
            ("valid-scope", {
                "schema": "pod-registry/v1",
                "models": [{"id": "model-a", "name": "Model A", "agent": "codex",
                            "provider": "OpenAI", "pool": "codex", "efforts": ["high"]}],
                "defaults": {"schema": "pod/v2", "profiles": {"look": "investigate+mcp:full codex/model-a/high"},
                             "default_profiles": {"investigate": "look"}},
            }, ("ok", ["codex/model-a/high"], {"investigate": "look"}, "full")),
            ("unknown-scope", {
                "schema": "pod-registry/v1",
                "models": [{"id": "model-a", "name": "Model A", "agent": "codex",
                            "provider": "OpenAI", "pool": "codex", "efforts": ["high"]}],
                "defaults": {"schema": "pod/v2", "profiles": {"look": "investigate+mcp:admin codex/model-a/high"},
                             "default_profiles": {"investigate": "look"}},
            }, ("ok", ["codex/model-a/high"], {}, "empty")),
            ("yaml-literal", {
                "schema": "pod-registry/v1",
                "models": [{"id": "model-a", "name": "Model A", "agent": "codex",
                            "provider": "OpenAI", "pool": "codex", "efforts": ["high"]}],
                "defaults": {"schema": "pod/v2", "profiles": {"true": "implement codex/model-a/high"},
                             "default_profiles": {"implement": "true"}},
            }, ("ok", ["codex/model-a/high"], {"implement": "true"}, "quoted")),
        ):
            with self.subTest(case=name):
                bundle_dir = self._bundle_with_registry(name, json.dumps(registry).encode())
                cfg = self.root / f"{name}.yaml"
                raw = installer.default_preferences(bundle_dir)
                cfg.write_bytes(raw)
                loaded = routefile.load(cfg)
                self.assertEqual((loaded.status, loaded.enabled(), loaded.default_profiles), expect[:3])
                if expect[3] == "full":
                    self.assertEqual(loaded.profiles["look"].browser_scope, "full")
                elif expect[3] == "empty":
                    self.assertEqual(loaded.profiles, {})
                elif expect[3] == "quoted":
                    self.assertIn("  implement: 'true'\n", raw.decode("utf-8"))
