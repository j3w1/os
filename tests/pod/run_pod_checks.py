#!/usr/bin/env python3
"""Strict hosted runner for carried Pod checks inside j3w1/os.

Fails closed on any missing, extra, empty, skipped, failing or substituted Pod test
or substituted/missing kit/lib/pod package. Runs static checks, parallel test suites
and the clean-home installed smoke trial.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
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

# Exact expected test counts per suite (core 994 and models 85 match j3w1/pod@27b88a53;
# install = 87 - 4 doc tests - 4 standalone workflow tests + 5 OS workflow + 3 consumer + 6 CI gate = 93).
EXPECTED_COUNTS: dict[str, int] = {
    "core": 994,
    "models": 85,
    "install": 93,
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
import io, json, pathlib, sys, time, unittest

module_name = sys.argv[1]
expected_pod_dir = pathlib.Path(sys.argv[2]).resolve()
report_path = pathlib.Path(sys.argv[3])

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
    planned = suite.countTestCases()
    stream = io.StringIO()
    runner = unittest.TextTestRunner(stream=stream, verbosity=1)
    result = runner.run(suite)
    origin_after = _pod_origin()
    if origin_after != origin_before:
        raise RuntimeError(f"Pod module origin changed during test run: {origin_before} -> {origin_after}")
    failures = [test.id() for test, _ in result.failures]
    errors = [test.id() for test, _ in result.errors]
    skipped = [{"id": test.id(), "reason": reason} for test, reason in result.skipped]
    unexpected = [test.id() for test in result.unexpectedSuccesses]
    ok = (
        planned > 0
        and result.testsRun == planned
        and not failures
        and not errors
        and not skipped
        and not unexpected
    )
    payload = {
        "ok": ok,
        "module": module_name,
        "planned": planned,
        "tests_run": result.testsRun,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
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
        "failures": [],
        "errors": [f"{type(exc).__name__}: {exc}"],
        "skipped": [],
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

    # 3. Bytecode compile check for kit/lib/pod and tests/pod (cache in temp dir).
    with tempfile.TemporaryDirectory(prefix="pod-pycache-") as cache_dir:
        comp_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="0", PYTHONPYCACHEPREFIX=cache_dir)
        comp = subprocess.run(
            [sys.executable, "-IB", "-m", "compileall", "-q", str(repo / "kit/lib/pod"), str(repo / "tests/pod")],
            cwd=repo, env=comp_env, capture_output=True, text=True, timeout=60,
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
                "ok": False, "module": fq_name, "planned": 0, "tests_run": 0,
                "failures": [], "errors": [f"worker exited {proc.returncode} without report"],
                "skipped": [], "unexpected_successes": [], "pod_file": None, "elapsed": 0.0,
                "output": proc.stdout + proc.stderr,
            }
        data = json.loads(report_path.read_text(encoding="utf-8"))
        if proc.returncode != 0:
            data["ok"] = False
            if proc.stderr and proc.stderr not in data.get("output", ""):
                data["output"] = (data.get("output", "") + "\n" + proc.stderr).strip()
        return suite, mod, data


def _build_smoke_archive(repo: Path, target: Path) -> None:
    bundle = repo / "kit/lib/pod"
    install_sh = repo / "tests/pod/fixtures/install.sh"
    with tarfile.open(target, "w:gz") as archive:
        archive.add(install_sh, arcname="pod-source/install.sh", recursive=False)
        archive.add(bundle / "VERSION", arcname="pod-source/VERSION", recursive=False)
        for directory, subdirs, files in os.walk(bundle):
            subdirs[:] = sorted(name for name in subdirs if name != "__pycache__")
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo")):
                    continue
                path = Path(directory) / name
                rel = path.relative_to(bundle).as_posix()
                archive.add(path, arcname=f"pod-source/skills/pod/{rel}", recursive=False)


def _run_clean_smoke(repo: Path, pod_dir: Path) -> None:
    t0 = time.monotonic()
    expected_version = (pod_dir / "VERSION").read_text(encoding="ascii").strip()
    install_sh = repo / "tests/pod/fixtures/install.sh"
    with tempfile.TemporaryDirectory(prefix="pod-smoke-") as tmp:
        root = Path(tmp)
        archive = root / "pod-source.tar.gz"
        _build_smoke_archive(repo, archive)
        smoke = root / "install-home"
        home = smoke / "home"
        for sub in (home, home / "tmp", home / "npm-cache", smoke / "claude", smoke / "codex"):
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
            "npm_config_cache": str(home / "npm-cache"),
            "SHELL": "/bin/bash",
            "DISABLE_TELEMETRY": "1",
            "DO_NOT_TRACK": "1",
        }
        install_env = dict(clean_env, POD_INSTALL_SOURCE=archive.as_uri())
        inst = subprocess.run(
            ["sh", str(install_sh)], env=install_env, cwd=home,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
        )
        if inst.returncode != 0:
            raise SystemExit(f"FAIL: clean smoke install failed (exit {inst.returncode}):\n{inst.stdout}{inst.stderr}")

        # Verify installed skill matches kit/lib/pod byte-for-byte.
        installed_skill = home / ".agents/skills/pod"
        incoming = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
        val_env = _scrubbed_env(home=home, pythonpath=[*incoming, str(repo / "kit/lib")])
        val_code = (
            "import pathlib, pod, pod.skill_validation, sys\n"
            "assert pathlib.Path(pod.__file__).resolve().parent == pathlib.Path(sys.argv[1]).resolve()\n"
            "raise SystemExit(pod.skill_validation.main(['--installed', sys.argv[2]]))\n"
        )
        val = subprocess.run(
            [sys.executable, "-B", "-s", "-c", val_code, str(pod_dir), str(installed_skill)],
            env=val_env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        if val.returncode != 0 or "Installed skill matches the bundle!" not in val.stdout:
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
        cfg = json.loads(pod_cmd("config", "--json"))
        if cfg.get("status") != "ok" or not cfg.get("enabled") or not cfg.get("profiles"):
            raise SystemExit(f"FAIL: clean smoke `pod config --json` returned empty/invalid config: {cfg}")
        doc = json.loads(pod_cmd("doctor", "--json"))
        if doc.get("version") != expected_version or doc.get("installation", {}).get("healthy") is not True:
            raise SystemExit(f"FAIL: clean smoke `pod doctor --json` unhealthy: {doc}")
        models_out = pod_cmd("models")
        if "Registry:" not in models_out:
            raise SystemExit(f"FAIL: clean smoke `pod models` unexpected output:\n{models_out[:400]}")
        status_out = json.loads(pod_cmd("status", "--all", "--json"))
        if not isinstance(status_out, (dict, list)):
            raise SystemExit(f"FAIL: clean smoke `pod status --all --json` invalid: {status_out!r}")

    print(f"PASS clean installed smoke ({time.monotonic() - t0:.1f}s): Pod {expected_version}, parity verified")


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
            row = results[suite].get(mod)
            if not row:
                failed_reports.append({"module": f"tests.{suite}.{mod}", "output": "missing module report"})
                continue
            suite_tests += row["tests_run"]
            suite_skips += len(row["skipped"])
            if not row["ok"] or row["pod_file"] != expected_init or row["tests_run"] < 1 or row["skipped"]:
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
