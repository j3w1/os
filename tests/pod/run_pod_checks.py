#!/usr/bin/env python3
"""Strict hosted runner for carried Pod checks inside j3w1/os.

Fails closed on any missing, extra, empty, skipped, failing, expected-failing,
duplicate or substituted Pod test or substituted/missing kit/lib/pod package.
Runs static checks, parallel test suites and the clean-home installed smoke trial.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

# Checked-in expected Pod test inventory (never derived dynamically from what happens to exist on disk).
EXPECTED_MODULES: dict[str, tuple[str, ...]] = {
    "core": (
        "test_accept",
        "test_capacity",
        "test_cleanup",
        "test_cli",
        "test_config_edit",
        "test_coordinator_refusal",
        "test_delegated",
        "test_dispatch",
        "test_edges",
        "test_ending",
        "test_first_review",
        "test_folder",
        "test_follow_up",
        "test_gate",
        "test_log",
        "test_now",
        "test_open",
        "test_overlays",
        "test_owner",
        "test_pin_record",
        "test_proof",
        "test_ready_check",
        "test_results",
        "test_review_cap",
        "test_route_skips",
        "test_routefile",
        "test_wait",
        "test_withheld",
    ),
    "models": (
        "test_cli",
        "test_edit",
        "test_registry",
    ),
    "install": (
        "test_bundle_install",
        "test_bundle_parity",
        "test_documents",
        "test_installer",
        "test_maintenance",
        "test_os_consumers",
        "test_pod_ci_gate",
        "test_skill_validation",
        "test_source_audit",
        "test_workflow",
    ),
}

# Checked-in per-module (exact_count, sha256_of_sorted_executed_test_ids).
# Rejects both count drops and equal-count substitutions (e.g. replacing a 1-test module with a 1-test stub).
EXPECTED_MODULE_DIGESTS: dict[str, tuple[int, str]] = {
    "core.test_accept": (50, "be5559c1dc9166285c0b6e2eb8c017e724be668a362875e3d1aeb88f5cc5ecaa"),
    "core.test_capacity": (24, "4157a0d7d80830dc5b33aeb6b69de5b97a85c65181d90465124d50daa8375225"),
    "core.test_cleanup": (22, "943d0d396f5c722e7a01a727c8d94693cc91edc9b8a3170f911c377b5dac40e5"),
    "core.test_cli": (23, "433c470bdfc6d785bca2e3a2a36ba1afd707586dfce542730dd8241992dc1025"),
    "core.test_config_edit": (19, "720c84e07991df6db73b90c05f06f516e9bfa07fa0df645a20463f4b3a6c1991"),
    "core.test_coordinator_refusal": (6, "5934a0b890c24da46829736a7f3dd61a7335a463831a29afaee001265cbf4061"),
    "core.test_delegated": (26, "92bf42eda15d824348b8262138373ba4fdf091145772c8926bb94d5fa63ce341"),
    "core.test_dispatch": (123, "c350dcab09b0bf684470efe34c85ddd72d1e2430008eecb172c69da827824bba"),
    "core.test_edges": (38, "04701f0ece5bae260b9c38401ded39c051c1d79d33bcae7bd184ffb41f13510c"),
    "core.test_ending": (83, "3e5b4be6d9f041414f6e295c23711d632fb87209eab36c5c26c918e616306def"),
    "core.test_first_review": (27, "5107b3d891032b8a6149442bac7244c514cd36e45048eb8353bf7628162bddd1"),
    "core.test_folder": (36, "89b3cb041f80c90453ba9acfccfa40133105571479290cd08e2403901def6cfb"),
    "core.test_follow_up": (39, "b231322880e82520e070d430e7a4aa0e821f2a66092782206af9b3d6388521e2"),
    "core.test_gate": (103, "d16e06e30d3b9ab17b85c00de3bfb5179050068ec211274aa9c1dd3003fd1d46"),
    "core.test_log": (9, "39fa860ce8640d1254cf4a2f77bab575c428b8807edcb2271b9d7eb29254fec0"),
    "core.test_now": (19, "7d8fdb5685228bc79fcfbd3c25739816c688bfef31290264b250d047086b8e57"),
    "core.test_open": (10, "6f8259bfd742f6ef1c62bbbf67fb1804aa24dd007d04ba42cb01bab7eeb4751d"),
    "core.test_overlays": (39, "3dbcde0aeba6ad8f6618574b0180f12a093ef01cf026ab39667c5d85c3138d52"),
    "core.test_owner": (36, "f7b22a37b5488676e6ce27d57a02c2932c18b05e2f2f3e00685af7ceb7dbf459"),
    "core.test_pin_record": (10, "e5ab6544266e83da026025af797f25f8e6ec7ec89a1c82cebc37c0d559a1dbca"),
    "core.test_proof": (72, "0b0909084b0813d28586d0364697fae0795298072b2b55b6142cf12c23096778"),
    "core.test_ready_check": (12, "bb954a68d80c46ddff7afc7bb971d85b12c5c72d9a8a7219d9301bc858402269"),
    "core.test_results": (21, "1a966d0a41e4b7f10b8fc075cd1fea098d4576c9f22f1c03711eaeaafce9f9cb"),
    "core.test_review_cap": (75, "5dac368a45c0ed9a7d548a3bafae4d5ce0e7a5d3d95526a7f818893ce0fc7846"),
    "core.test_route_skips": (13, "09ed5f76b35b2e8c2772cad2fa88d2755a642fd17d0d99ef9fc927e6bc906c3e"),
    "core.test_routefile": (38, "a65aa28e4399924ef2a6d9ca6787a74a003a7ed606d2711a56505afce7030cca"),
    "core.test_wait": (11, "34c69eefc3e771b3eda131dec5730707e3bb71126446e028845d985c86e69257"),
    "core.test_withheld": (10, "3d8ef2cf79a55178e802c13e05d93cc25cb54cbf83a68bd6ee5ac2e0adc79484"),
    "models.test_cli": (52, "a8cb2f91b055b0360c2564bf5642c9c580b30917e71753019812d44553e40da3"),
    "models.test_edit": (23, "72ebb9826a9e476cae1a4f69790e9227909dd91851e3f4805e229aeccd11f09d"),
    "models.test_registry": (10, "d8c2def3f07a79da8f748a952680a9f94d88e82b6dfec973f8c57dc52d32c113"),
    "install.test_bundle_install": (5, "ef51d81a8d2e6ece152e201e4c12433a49eb724b26cc8aadcc0217a968742419"),
    "install.test_bundle_parity": (4, "38779cb0d73c040c27e2446951e8bbd44cfac67bd828066be6a618b7024234a6"),
    "install.test_documents": (1, "6c01f0ab7ebaea2463bc4b926a877e743b77071f1def368dd4f63eb3fbd8eb37"),
    "install.test_installer": (9, "b8e1940a2da1dfeb275dc9de479171f23c57ebe35733089b8ac35ad49dac3532"),
    "install.test_maintenance": (5, "2fc7e56fcf73505830ff4c27fdbbc38637fc8783bb44420aac81ee9c587ae757"),
    "install.test_os_consumers": (3, "7bb8067b6025d467bf104d31538f4e8be65a10e4f36b4242f74a433c2ec0aa54"),
    "install.test_pod_ci_gate": (7, "bcd1aa0c42d961fb8d0bb5f89af2557ba6bca890a473d87bfcf5cba8087ce463"),
    "install.test_skill_validation": (9, "1fd7df2829eee26781adf993a0905bb296f32500e6a29d7ec3e783d4225d7f19"),
    "install.test_source_audit": (14, "18db0c3506ac04765cc00a8ccbde231430394c834065f45516ff7ef1a7d14dc4"),
    "install.test_workflow": (5, "5b02b88a62cdb782ef28e6ea37086b65674bb56493f6db049930c7a1493f76f0"),
}

# Exact expected test counts per suite (core 994 and models 85 match j3w1/pod@27b88a53;
# install = 62 after removing separate-repo standalone installer tests from test_installer.py).
EXPECTED_COUNTS: dict[str, int] = {
    "core": 994,
    "models": 85,
    "install": 62,
}

# Slowest core modules start first so a long module never forms a late tail across 4 workers.
SLOW_FIRST: tuple[str, ...] = (
    "core:test_dispatch",
    "core:test_gate",
    "core:test_cli",
    "core:test_accept",
    "core:test_overlays",
    "install:test_installer",
    "core:test_cleanup",
    "core:test_ending",
    "core:test_routefile",
    "core:test_review_cap",
    "core:test_delegated",
    "core:test_capacity",
)

_WORKER_SCRIPT = r"""
import hashlib, io, json, pathlib, sys, time, unittest

module_name = sys.argv[1]
expected_pod_dir = pathlib.Path(sys.argv[2]).resolve()
report_path = pathlib.Path(sys.argv[3])

class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed_ids = []

    def startTest(self, test):
        super().startTest(test)
        self.executed_ids.append(test.id())

def _walk_ids(suite):
    ids = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids.extend(_walk_ids(item))
        else:
            ids.append(item.id())
    return ids

def _pod_origin():
    import pod
    pod_file = getattr(pod, "__file__", None)
    if not pod_file:
        raise RuntimeError("pod package has no __file__")
    resolved = pathlib.Path(pod_file).resolve()
    if resolved.parent != expected_pod_dir:
        raise RuntimeError(f"Pod module origin mismatch: imported {resolved} instead of {expected_pod_dir}")
    return str(resolved)

t0 = time.monotonic()
try:
    origin_before = _pod_origin()
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromName(module_name)
    planned_ids = _walk_ids(suite)
    planned = len(planned_ids)
    stream = io.StringIO()
    runner = unittest.TextTestRunner(stream=stream, verbosity=1, resultclass=RecordingResult)
    result = runner.run(suite)
    origin_after = _pod_origin()
    if origin_after != origin_before:
        raise RuntimeError(f"Pod module origin changed during test run: {origin_before} -> {origin_after}")
    executed_ids = result.executed_ids
    seen = set()
    duplicate_ids = sorted({tid for tid in executed_ids if tid in seen or seen.add(tid)})
    sorted_executed = sorted(executed_ids)
    ids_digest = hashlib.sha256("\n".join(sorted_executed).encode("utf-8")).hexdigest()
    failures = [test.id() for test, _ in result.failures]
    errors = [test.id() for test, _ in result.errors]
    skipped = [{"id": test.id(), "reason": reason} for test, reason in result.skipped]
    expected_failures = [test.id() for test, _ in result.expectedFailures]
    unexpected = [test.id() for test in result.unexpectedSuccesses]
    ok = (
        planned > 0
        and result.testsRun == planned
        and sorted_executed == sorted(planned_ids)
        and not duplicate_ids
        and not failures
        and not errors
        and not skipped
        and not expected_failures
        and not unexpected
    )
    payload = {
        "ok": ok,
        "module": module_name,
        "planned": planned,
        "tests_run": result.testsRun,
        "ids_digest": ids_digest,
        "duplicate_ids": duplicate_ids,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "expected_failures": expected_failures,
        "unexpected_successes": unexpected,
        "pod_file": origin_after,
        "elapsed": round(time.monotonic() - t0, 3),
        "output": stream.getvalue() if not ok else "",
    }
except Exception as exc:
    payload = {
        "ok": False,
        "module": module_name,
        "planned": 0,
        "tests_run": 0,
        "ids_digest": "",
        "duplicate_ids": [],
        "failures": [],
        "errors": [f"{type(exc).__name__}: {exc}"],
        "skipped": [],
        "expected_failures": [],
        "unexpected_successes": [],
        "pod_file": None,
        "elapsed": round(time.monotonic() - t0, 3),
        "output": f"{type(exc).__name__}: {exc}\n",
    }
report_path.write_text(json.dumps(payload), encoding="utf-8")
raise SystemExit(0 if payload["ok"] else 1)
"""


def _scrubbed_env(*, home: Path, pythonpath: list[str]) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("POD_", "XDG_"))
        and k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ORCA_TERMINAL_HANDLE", "PYTHONPATH")
    }
    env["HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["DISABLE_TELEMETRY"] = "1"
    env["DO_NOT_TRACK"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return env


def _verify_package_present(repo: Path) -> Path:
    pod_dir = repo / "kit/lib/pod"
    init_py = pod_dir / "__init__.py"
    if pod_dir.is_symlink() or not pod_dir.is_dir() or init_py.is_symlink() or not init_py.is_file():
        raise SystemExit(f"FAIL: kit/lib/pod package is missing or redirected at {pod_dir}")
    return pod_dir.resolve()


def _verify_inventory(repo: Path, suites: tuple[str, ...]) -> list[tuple[str, str]]:
    tests_root = repo / "tests/pod/tests"
    if not tests_root.is_dir():
        raise SystemExit(f"FAIL: missing Pod test root {tests_root}")
    if set(suites) == set(EXPECTED_MODULES):
        found_suites = sorted(p.name for p in tests_root.iterdir() if p.is_dir() and any(p.glob("test_*.py")))
        if found_suites != sorted(EXPECTED_MODULES):
            raise SystemExit(f"FAIL: Pod test suites mismatch: found {found_suites}, expected {sorted(EXPECTED_MODULES)}")
    work: list[tuple[str, str]] = []
    for suite in suites:
        suite_dir = tests_root / suite
        if not suite_dir.is_dir():
            raise SystemExit(f"FAIL: missing Pod suite directory {suite_dir}")
        on_disk = tuple(sorted(p.stem for p in suite_dir.glob("test_*.py")))
        expected = EXPECTED_MODULES[suite]
        missing = sorted(set(expected) - set(on_disk))
        extra = sorted(set(on_disk) - set(expected))
        if missing or extra:
            raise SystemExit(f"FAIL: Pod suite '{suite}' inventory mismatch: missing={missing}, extra={extra}")
        for mod in expected:
            key = f"{suite}.{mod}"
            if key not in EXPECTED_MODULE_DIGESTS:
                raise SystemExit(f"FAIL: missing checked-in test ID digest for {key}")
            work.append((suite, mod))
    return work


def _run_static_checks(repo: Path, pod_dir: Path) -> None:
    t0 = time.monotonic()
    # 1. Source audit over kit/lib/pod and tests/pod.
    audit_cmd = [sys.executable, "-IB", str(repo / "tests/pod/tools/source_audit.py"), str(repo)]
    audit = subprocess.run(audit_cmd, cwd=repo, capture_output=True, text=True, timeout=60)
    if audit.returncode != 0:
        raise SystemExit(f"FAIL: Pod source_audit failed (exit {audit.returncode}):\n{audit.stdout}{audit.stderr}")

    # 2. Skill validation proving origin == kit/lib/pod.
    validate_code = (
        "import pathlib, pod, pod.skill_validation, sys\n"
        "expected = pathlib.Path(sys.argv[1]).resolve()\n"
        "actual = pathlib.Path(pod.__file__).resolve()\n"
        "if actual.parent != expected:\n"
        "    raise SystemExit(f'Pod module origin mismatch: {actual} != {expected}')\n"
        "raise SystemExit(pod.skill_validation.main())\n"
    )
    incoming = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    val_env = _scrubbed_env(home=repo, pythonpath=[*incoming, str(repo / "kit/lib")])
    val = subprocess.run(
        [sys.executable, "-B", "-s", "-c", validate_code, str(pod_dir)],
        cwd=repo, env=val_env, capture_output=True, text=True, timeout=60,
    )
    if val.returncode != 0 or "Skill is valid!" not in val.stdout:
        raise SystemExit(f"FAIL: Pod skill_validation failed (exit {val.returncode}):\n{val.stdout}{val.stderr}")

    # 3. Bytecode compile check for kit/lib/pod and tests/pod, keeping caches strictly in temp dir.
    with tempfile.TemporaryDirectory(prefix="pod-pycache-") as cache_dir:
        comp = subprocess.run(
            [sys.executable, "-I", "-X", f"pycache_prefix={cache_dir}",
             "-m", "compileall", "-q", str(repo / "kit/lib/pod"), str(repo / "tests/pod")],
            cwd=repo, capture_output=True, text=True, timeout=60,
        )
        if comp.returncode != 0:
            raise SystemExit(f"FAIL: compileall failed (exit {comp.returncode}):\n{comp.stdout}{comp.stderr}")

    print(f"PASS static checks ({time.monotonic() - t0:.1f}s): {audit.stdout.strip()} | {val.stdout.strip()}")


def _run_module(repo: Path, pod_dir: Path, suite: str, mod: str, incoming_pythonpath: list[str]) -> tuple[str, str, dict]:
    fq_name = f"tests.{suite}.{mod}"
    with tempfile.TemporaryDirectory(prefix=f"pod-mod-{suite}-{mod}-") as tmp:
        tmp_path = Path(tmp)
        home = tmp_path / "home"
        home.mkdir()
        report_path = tmp_path / "report.json"
        env = _scrubbed_env(
            home=home,
            pythonpath=[*incoming_pythonpath, str(repo / "tests/pod"), str(repo / "kit/lib")],
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-s", "-c", _WORKER_SCRIPT, fq_name, str(pod_dir), str(report_path)],
            cwd=repo / "tests/pod", env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=300,
        )
        if not report_path.is_file():
            return suite, mod, {
                "ok": False, "module": fq_name, "planned": 0, "tests_run": 0, "ids_digest": "",
                "duplicate_ids": [], "failures": [], "errors": [f"worker exited {proc.returncode} without report"],
                "skipped": [], "expected_failures": [], "unexpected_successes": [],
                "pod_file": None, "elapsed": 0.0, "output": proc.stdout + proc.stderr,
            }
        data = json.loads(report_path.read_text(encoding="utf-8"))
        if proc.returncode != 0:
            data["ok"] = False
            if proc.stderr and proc.stderr not in data.get("output", ""):
                data["output"] = (data.get("output", "") + "\n" + proc.stderr).strip()
        return suite, mod, data


def _build_smoke_release(repo: Path, pod_dir: Path, target: Path, os_version: str) -> None:
    """Create a synthetic verified OS release tree for offline om_pod_install.place() smoke testing."""
    target.mkdir(parents=True, exist_ok=True)
    dst_pod = target / "lib/pod"
    shutil.copytree(pod_dir, dst_pod, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    os.chmod(dst_pod / "scripts/pod.py", 0o755)
    for item in dst_pod.rglob("*"):
        if item.is_file() and item != dst_pod / "scripts/pod.py":
            os.chmod(item, 0o644)
    (target / "VERSION").write_text(os_version + "\n", encoding="ascii")
    os.chmod(target / "VERSION", 0o644)
    release_doc = {
        "schema_version": 1,
        "version": os_version,
        "source_commit": "a" * 40,
        "source_tree": "b" * 40,
        "manifest_digest": "c" * 64,
    }
    (target / "release.json").write_text(json.dumps(release_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(target / "release.json", 0o644)
    manifest = {
        p.relative_to(target).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(target.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }
    (target / "source-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(target / "source-manifest.json", 0o644)


def _run_clean_smoke(repo: Path, pod_dir: Path) -> None:
    t0 = time.monotonic()
    expected_version = (repo / "VERSION").read_text(encoding="ascii").strip()
    with tempfile.TemporaryDirectory(prefix="pod-smoke-") as tmp:
        root = Path(tmp)
        rel_root = root / "os-release"
        _build_smoke_release(repo, pod_dir, rel_root, expected_version)
        smoke = root / "install-home"
        home = smoke / "home"
        for sub in (home, home / "tmp", smoke / "claude", smoke / "codex"):
            sub.mkdir(parents=True, exist_ok=True)
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "TMPDIR": str(home / "tmp"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "CLAUDE_CONFIG_DIR": str(smoke / "claude"),
            "CODEX_HOME": str(smoke / "codex"),
            "SHELL": "/bin/bash",
            "DISABLE_TELEMETRY": "1",
            "DO_NOT_TRACK": "1",
        }
        incoming = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
        val_env = _scrubbed_env(home=home, pythonpath=[*incoming, str(repo / "kit/lib")])
        place_code = (
            "import json, pathlib, sys\n"
            "import om_pod_install\n"
            "env = json.loads(sys.argv[3])\n"
            "res = om_pod_install.place(pathlib.Path(sys.argv[1]), home=pathlib.Path(sys.argv[2]), env=env)\n"
            "print(json.dumps({'action': res['action'], 'version': res['version'], 'schema': res['receipt']['schema']}))\n"
        )
        placed = subprocess.run(
            [sys.executable, "-B", "-s", "-c", place_code, str(rel_root), str(home), json.dumps(clean_env)],
            env=val_env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        if placed.returncode != 0:
            raise SystemExit(f"FAIL: clean smoke OS placement failed (exit {placed.returncode}):\n{placed.stdout}{placed.stderr}")
        placed_doc = json.loads(placed.stdout)
        if (placed_doc.get("action") != "installed"
                or placed_doc.get("version") != expected_version
                or placed_doc.get("schema") != "os-pod-install/v1"):
            raise SystemExit(f"FAIL: clean smoke OS placement unexpected result: {placed_doc!r}")

        # Verify placed skill matches kit/lib/pod byte-for-byte except OS-stamped VERSION, and passes validate_skill.
        installed_skill = home / ".agents/skills/pod"
        val_code = (
            "import pathlib, pod, pod.bundle, pod.skill_validation, sys\n"
            "src, dst, exp_ver = pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2]).resolve(), sys.argv[3]\n"
            "assert pathlib.Path(pod.__file__).resolve().parent == src\n"
            "pod.skill_validation.validate_skill(dst)\n"
            "src_files, dst_files = pod.bundle.files(src), pod.bundle.files(dst)\n"
            "assert dst_files == src_files, f'file list mismatch: {dst_files} != {src_files}'\n"
            "for rel in dst_files:\n"
            "    assert not (dst / rel).is_symlink(), f'symlink in placed bundle: {rel}'\n"
            "    if rel == 'VERSION':\n"
            "        assert (dst / rel).read_text(encoding='ascii') == exp_ver + '\\n'\n"
            "    else:\n"
            "        assert (dst / rel).read_bytes() == (src / rel).read_bytes(), f'bytes differ: {rel}'\n"
            "print('Installed skill matches the OS bundle!')\n"
        )
        val = subprocess.run(
            [sys.executable, "-B", "-s", "-c", val_code, str(pod_dir), str(installed_skill), expected_version],
            env=val_env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        if val.returncode != 0 or "Installed skill matches the OS bundle!" not in val.stdout:
            raise SystemExit(f"FAIL: clean smoke bundle parity failed:\n{val.stdout}{val.stderr}")

        launcher = home / ".local/bin/pod"

        def pod_cmd(*args: str) -> str:
            res = subprocess.run(
                [str(launcher), *args], env=clean_env, cwd=home,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
            )
            if res.returncode != 0:
                raise SystemExit(f"FAIL: clean smoke `pod {' '.join(args)}` failed (exit {res.returncode}):\n{res.stdout}{res.stderr}")
            return res.stdout

        ver = pod_cmd("--version").strip()
        if ver != expected_version:
            raise SystemExit(f"FAIL: clean smoke version mismatch: got {ver!r}, expected {expected_version!r}")
        help_out = pod_cmd("--help")
        if "update" not in help_out:
            raise SystemExit(f"FAIL: clean smoke `pod --help` missing expected commands:\n{help_out[:400]}")
        cfg = json.loads(pod_cmd("config", "--json"))
        if cfg.get("status") != "ok" or not cfg.get("enabled") or not cfg.get("profiles"):
            raise SystemExit(f"FAIL: clean smoke `pod config --json` returned empty/invalid config: {cfg}")
        doc = json.loads(pod_cmd("doctor", "--json"))
        inst_doc = doc.get("installation", {})
        if (doc.get("version") != expected_version or inst_doc.get("healthy") is not True
                or inst_doc.get("managed_by") != "os" or inst_doc.get("receipt_schema") != "os-pod-install/v1"
                or inst_doc.get("runtime_lock") is not True):
            raise SystemExit(f"FAIL: clean smoke `pod doctor --json` unhealthy: {doc}")
        models_out = pod_cmd("models")
        if "Registry:" not in models_out:
            raise SystemExit(f"FAIL: clean smoke `pod models` unexpected output:\n{models_out[:400]}")
        status_out = json.loads(pod_cmd("status", "--all", "--json"))
        if (not isinstance(status_out, dict)
                or status_out.get("schema") != "pod-objectives/v1"
                or status_out.get("objectives") != []
                or status_out.get("coordinator_refusals") != []):
            raise SystemExit(f"FAIL: clean smoke `pod status --all --json` unexpected envelope: {status_out!r}")
        upd = subprocess.run(
            [str(launcher), "update"], env=clean_env, cwd=home,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        if (upd.returncode != 2 or "managed by OS" not in upd.stderr
                or "sudo omctl host update apply" not in upd.stderr or "install.sh" in upd.stderr):
            raise SystemExit(f"FAIL: clean smoke `pod update` did not refuse cleanly (exit {upd.returncode}):\n{upd.stdout}{upd.stderr}")

    print(f"PASS clean installed smoke ({time.monotonic() - t0:.1f}s): OS-supplied Pod {expected_version}, parity verified")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run carried Pod checks inside j3w1/os.")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--suites", default="core,models,install")
    parser.add_argument("--skip-static", action="store_true")
    parser.add_argument("--skip-smoke", action="store_true")
    args = parser.parse_args(argv)

    t_start = time.monotonic()
    repo = args.repo.resolve()
    suites = tuple(s.strip() for s in args.suites.split(",") if s.strip())
    if not suites or any(s not in EXPECTED_MODULES for s in suites):
        raise SystemExit(f"FAIL: unknown Pod suite selection: {suites}")

    pod_dir = _verify_package_present(repo)
    work = _verify_inventory(repo, suites)

    if not args.skip_static:
        _run_static_checks(repo, pod_dir)

    priority = {key: idx for idx, key in enumerate(SLOW_FIRST)}
    work.sort(key=lambda item: (priority.get(f"{item[0]}:{item[1]}", len(SLOW_FIRST)), item[0], item[1]))
    incoming_pythonpath = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]

    results: dict[str, dict[str, dict]] = {suite: {} for suite in suites}
    t_tests = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [
            pool.submit(_run_module, repo, pod_dir, suite, mod, incoming_pythonpath)
            for suite, mod in work
        ]
        for future in as_completed(futures):
            suite, mod, data = future.result()
            results[suite][mod] = data

    failed_reports: list[dict] = []
    total_tests = 0
    expected_init = str((pod_dir / "__init__.py").resolve())
    for suite in suites:
        suite_tests = 0
        suite_skips = 0
        for mod in EXPECTED_MODULES[suite]:
            key = f"{suite}.{mod}"
            want_count, want_digest = EXPECTED_MODULE_DIGESTS[key]
            row = results[suite].get(mod)
            if not row:
                failed_reports.append({"module": f"tests.{suite}.{mod}", "output": "missing module report"})
                continue
            suite_tests += row["tests_run"]
            suite_skips += len(row["skipped"])
            digest_bad = row.get("ids_digest") != want_digest
            count_bad = row["tests_run"] != want_count
            if (not row["ok"] or row["pod_file"] != expected_init or row["tests_run"] < 1
                    or row["skipped"] or row.get("expected_failures") or row.get("duplicate_ids")
                    or digest_bad or count_bad):
                if digest_bad:
                    row["digest_mismatch"] = f"{row.get('ids_digest')!r} != {want_digest!r}"
                if count_bad:
                    row["count_mismatch"] = f"{row['tests_run']} != {want_count}"
                failed_reports.append(row)
        total_tests += suite_tests
        print(f"SUITE {suite}: {len(EXPECTED_MODULES[suite])} modules, {suite_tests} tests, {suite_skips} skipped")
        if suite_tests != EXPECTED_COUNTS[suite]:
            failed_reports.append({
                "module": f"suite:{suite}",
                "output": f"Suite '{suite}' ran {suite_tests} tests; expected exactly {EXPECTED_COUNTS[suite]}.",
            })

    if failed_reports:
        for row in failed_reports:
            print(f"\n===== FAIL {row.get('module')} =====")
            if row.get("skipped"):
                print(f"Skipped tests (forbidden): {row['skipped']}")
            if row.get("expected_failures"):
                print(f"Expected failures (forbidden): {row['expected_failures']}")
            if row.get("duplicate_ids"):
                print(f"Duplicate test IDs (forbidden): {row['duplicate_ids']}")
            if row.get("digest_mismatch"):
                print(f"Module test ID digest mismatch: {row['digest_mismatch']}")
            if row.get("count_mismatch"):
                print(f"Module test count mismatch: {row['count_mismatch']}")
            if row.get("failures"):
                print(f"Failures: {row['failures']}")
            if row.get("errors"):
                print(f"Errors: {row['errors']}")
            if row.get("pod_file") and row["pod_file"] != expected_init:
                print(f"Pod module origin mismatch: {row['pod_file']} != {expected_init}")
            if row.get("output"):
                print(row["output"])
        raise SystemExit(1)

    print(f"PASS Pod suites ({time.monotonic() - t_tests:.1f}s): {len(work)} modules, {total_tests} tests, 0 skipped; origin={pod_dir}")

    if not args.skip_smoke:
        _run_clean_smoke(repo, pod_dir)

    print(f"PASS all Pod checks in {time.monotonic() - t_start:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
