"""Hosted isolated-home proofs for #469: offline placement, ownership refusal, and active-caller deferral."""
from __future__ import annotations

import ast
import contextlib
import fcntl
import hashlib
import io
import json
import os
import pathlib
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401
import importlib.util
from support import ROOT

import om_fallback_drill
import om_install
import om_inventory
import om_machine_update
import om_pod_install
import om_toolchain

FROZEN_OLD_INSTALLER = ROOT / 'tests/fixtures/pod-023-installer.py'
FROZEN_OLD_INSTALLER_SHA256 = '92bc38842326d35cda211c7e4f7bb68b785116b638bcdf032936db29fac85e5e'
SAMPLE_COMMIT = 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2'
SAMPLE_TREE = '1234567890abcdef1234567890abcdef12345678'
SAMPLE_MANIFEST_DIGEST = 'b' * 64


def _scrubbed_env(home: pathlib.Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        'PATH': '/usr/bin:/bin',
        'HOME': str(home),
        'SHELL': '/bin/sh',
        'LANG': 'C.UTF-8',
        'NO_COLOR': '1',
        'PYTHONDONTWRITEBYTECODE': '1',
    }
    if extra:
        env.update(extra)
    return env


def _build_verified_installed_release(
    root: pathlib.Path,
    *,
    version: str = '0.6.645',
    commit: str = SAMPLE_COMMIT,
    tree: str = SAMPLE_TREE,
    manifest_digest: str = SAMPLE_MANIFEST_DIGEST,
    pod_source: pathlib.Path | None = None,
    pod_edits: dict[str, bytes] | None = None,
) -> pathlib.Path:
    """Create a disposable installed OS tree (`release.json` + `source-manifest.json` + `VERSION` + `lib/pod`)."""
    root.mkdir(parents=True, exist_ok=True)
    src = ROOT / 'kit/lib/pod' if pod_source is None else pod_source
    dst_pod = root / 'lib/pod'
    shutil.copytree(src, dst_pod, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
    for rel, data in (pod_edits or {}).items():
        target = dst_pod / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    os.chmod(dst_pod / 'scripts/pod.py', 0o755)
    for item in dst_pod.rglob('*'):
        if item.is_file() and item != dst_pod / 'scripts/pod.py':
            os.chmod(item, 0o644)
    (root / 'VERSION').write_text(version + '\n', encoding='ascii')
    os.chmod(root / 'VERSION', 0o644)
    release_doc = {
        'schema_version': 1,
        'version': version,
        'source_commit': commit,
        'source_tree': tree,
        'manifest_digest': manifest_digest,
    }
    (root / 'release.json').write_text(json.dumps(release_doc, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.chmod(root / 'release.json', 0o644)
    manifest = {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob('*'))
        if p.is_file() and '__pycache__' not in p.parts
    }
    (root / 'source-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    os.chmod(root / 'source-manifest.json', 0o644)
    return root


def _load_frozen_installer():
    raw = FROZEN_OLD_INSTALLER.read_bytes()
    if hashlib.sha256(raw).hexdigest() != FROZEN_OLD_INSTALLER_SHA256:
        raise AssertionError('Frozen 27b88a53 old installer fixture digest mismatch')
    spec = importlib.util.spec_from_file_location('frozen_pod_installer_023', FROZEN_OLD_INSTALLER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _place_standalone_v1(home: pathlib.Path, *, version: str = '0.23.115', bundle_src: pathlib.Path | None = None) -> dict:
    """Place a verified standalone `pod-install/v1` fixture in an isolated home (no network, no npx)."""
    old_mod = _load_frozen_installer()
    src = ROOT / 'kit/lib/pod' if bundle_src is None else bundle_src
    canonical = home / '.agents/skills/pod'
    shutil.copytree(src, canonical, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    (canonical / 'VERSION').write_text(version + '\n', encoding='ascii')
    os.chmod(canonical / 'scripts/pod.py', 0o755)
    claude_link = home / '.claude/skills/pod'
    claude_link.parent.mkdir(parents=True, exist_ok=True)
    claude_link.symlink_to(os.path.relpath(canonical, claude_link.parent), target_is_directory=True)
    launcher = home / '.local/bin/pod'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    py = pathlib.Path(getattr(sys, '_base_executable', None) or sys.executable)
    launcher_bytes = old_mod._launcher_template(py, canonical)
    launcher.write_bytes(launcher_bytes)
    os.chmod(launcher, 0o755)
    digest = old_mod.bundle_digest(canonical)
    launcher_digest = hashlib.sha256(launcher_bytes).hexdigest()
    receipt_file = home / '.local/share/pod/install.json'
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        'schema': 'pod-install/v1',
        'status': 'installed',
        'previous': None,
        'target': {'version': version, 'digest': digest},
        'launcher': str(launcher),
        'launcher_digest': launcher_digest,
        'updated_at': '2027-01-01T00:00:00+00:00',
    }
    receipt_file.write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    return {
        'canonical': canonical,
        'claude_link': claude_link,
        'launcher': launcher,
        'receipt': receipt_file,
        'digest': digest,
        'launcher_digest': launcher_digest,
    }


def _snapshot_tree(root: pathlib.Path) -> list[tuple[str, str, bytes | str]]:
    """Capture every path, type and content/link-target under `root` for byte-equality assertions."""
    rows = []
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        for name in dirs + files:
            p = pathlib.Path(base) / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                rows.append((rel, 'link', os.readlink(p)))
            elif p.is_dir():
                rows.append((rel, 'dir', b''))
            else:
                rows.append((rel, 'file', p.read_bytes()))
    return sorted(rows)


class PodInstallPoD1Tests(unittest.TestCase):
    """PoD#1: Offline fresh, upgrade, repeat and repair; all observers agree; activation stays off."""

    def test_activation_is_off_and_nothing_in_os_calls_place_or_imports_pod(self):
        pod_dir = (ROOT / 'kit/lib/pod').resolve()
        self_file = (ROOT / 'kit/lib/om_pod_install.py').resolve()
        callers = []
        pod_importers = []
        for path in sorted((ROOT / 'kit/lib').rglob('*.py')) + [p for p in sorted((ROOT / 'kit/bin').iterdir()) if p.is_file()]:
            if '__pycache__' in path.parts or path.resolve().is_relative_to(pod_dir):
                continue
            text = path.read_text(encoding='utf-8')
            if path.suffix != '.py' and not (text.splitlines()[:1] and 'python' in text.splitlines()[0]):
                continue
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(a.name == 'pod' or a.name.startswith('pod.') for a in node.names):
                    pod_importers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module == 'pod' or (node.module or '').startswith('pod.')):
                    pod_importers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
                if path.resolve() != self_file and isinstance(node, ast.Call):
                    fn = node.func
                    if isinstance(fn, ast.Attribute) and fn.attr == 'place' and isinstance(fn.value, ast.Name) and 'pod_install' in fn.value.id:
                        callers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
                    elif isinstance(fn, ast.Name) and fn.id == 'place' and 'om_pod_install' in text:
                        callers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
        self.assertEqual(pod_importers, [], 'OS must not import pod directly: ' + ', '.join(pod_importers))
        self.assertEqual(callers, [], 'Nothing in OS may call om_pod_install.place() yet: ' + ', '.join(callers))

    def test_fresh_repeat_upgrade_and_repair_offline_and_all_observers_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            rel1 = _build_verified_installed_release(root / 'os-rel-1', version='0.6.645')
            t0 = time.monotonic()
            res1 = om_pod_install.place(rel1, home=home, env=env)
            self.assertLess(time.monotonic() - t0, 10.0, 'placement must never deadlock against itself')
            self.assertEqual(res1['action'], 'installed')
            self.assertEqual(res1['version'], '0.6.645')
            self.assertEqual(res1['preferences'], 'created')
            self.assertEqual(len(res1['files']), 39)
            self.assertEqual(res1['receipt']['schema'], 'os-pod-install/v1')
            self.assertEqual(res1['receipt']['managed_by'], 'os')
            self.assertEqual(res1['receipt']['os_release']['commit'], SAMPLE_COMMIT)
            self.assertEqual(res1['lock_boundaries']['order'], ('install_lock', 'runtime_lock'))

            # Seed user preferences, routes, approvals and objective job records to verify preservation.
            cfg_file = home / '.config/pod/config.yaml'
            custom_cfg = (
                'schema: pod/v2\n'
                'routes:\n'
                '  antigravity/gemini-4-neon/high: enabled\n'
                '  codex/gpt-6.3-astra/high: enabled\n'
                'preferred: antigravity/gemini-4-neon/high\n'
                'pinned: null\n'
                'merge_authorization: coordinator\n'
                'profiles:\n'
                '  review-deep: review codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n'
            )
            cfg_file.write_text(custom_cfg, encoding='utf-8')
            job_log = home / '.local/state/pod/objectives/example/issue-9.jsonl'
            job_log.parent.mkdir(parents=True)
            job_log.write_text('{"n":0,"kind":"objective","id":"issue-9"}\n', encoding='utf-8')

            # Launcher, real profile read, doctor, inventory, machine version and receipt all agree.
            launcher = home / '.local/bin/pod'
            ver = subprocess.run([str(launcher), '--version'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual((ver.returncode, ver.stdout.strip()), (0, '0.6.645'), ver.stderr)

            cfg = subprocess.run([str(launcher), 'config', '--json'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(cfg.returncode, 0, cfg.stderr)
            cfg_data = json.loads(cfg.stdout)
            self.assertEqual(cfg_data['status'], 'ok')
            self.assertEqual(cfg_data['preferred'], 'antigravity/gemini-4-neon/high')
            self.assertEqual(cfg_data['merge_authorization'], 'coordinator')

            with patch.dict(os.environ, env, clear=True), patch.object(om_fallback_drill.c, 'HOME', home):
                drill = om_fallback_drill._read_pod_config()
            self.assertEqual(drill.get('status'), 'ok', drill)
            self.assertEqual(drill.get('preferred'), 'antigravity/gemini-4-neon/high')

            doc_proc = subprocess.run([str(launcher), 'doctor', '--json'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(doc_proc.returncode, 0, doc_proc.stderr)
            doc = json.loads(doc_proc.stdout)
            self.assertEqual(doc['version'], '0.6.645')
            self.assertEqual(doc['bundle']['digest'], res1['bundle_digest'])
            self.assertTrue(doc['installation']['healthy'], doc['installation'])
            self.assertEqual(doc['installation']['managed_by'], 'os')
            self.assertEqual(doc['installation']['receipt_version'], '0.6.645')
            self.assertTrue(doc['installation']['runtime_lock'])

            # Inventory, toolchain observe/compare and machine lock agree.
            self.assertIn('pod', om_inventory.TOOLS)
            lock_file = root / 'toolchain-lock.json'
            lock_file.write_text(json.dumps({'schema_version': 1, 'versions': {'pod': '0.23.115'}}), encoding='utf-8')
            with (patch.object(om_toolchain, 'HOME', home),
                  patch.object(om_machine_update, 'LOCK', lock_file)):
                obs = om_toolchain.observe('pod')
                self.assertEqual(obs['state'], 'present')
                self.assertEqual(obs['value'], '0.6.645')
                self.assertEqual(obs['bundle_digest'], res1['bundle_digest'])
                self.assertEqual(obs['managed_by'], 'os')
                self.assertTrue(om_machine_update.record_tool_version('pod', obs['value']))
                self.assertEqual(json.loads(lock_file.read_text())['versions']['pod'], '0.6.645')
                rows = {r['tool']: r for r in om_toolchain.compare(ROOT / 'kit', installed_kit='0.6.645', observed={'pod': obs})}
                self.assertEqual(rows['pod']['installed'], '0.6.645')
                self.assertEqual(rows['pod']['reviewed'], 'managed by OS')
                self.assertEqual(rows['pod']['verdict'], om_toolchain.CURRENT)

            # Repeat placement is idempotent.
            rep = om_pod_install.place(rel1, home=home, env=env)
            self.assertEqual(rep['action'], 'current')
            self.assertEqual(cfg_file.read_text(encoding='utf-8'), custom_cfg)
            self.assertEqual(job_log.read_text(encoding='utf-8'), '{"n":0,"kind":"objective","id":"issue-9"}\n')

            # Upgrade to a newer OS release updates version & receipt while preserving preferences and jobs.
            rel2 = _build_verified_installed_release(root / 'os-rel-2', version='0.6.646', commit='c' * 40, tree='d' * 40)
            upg = om_pod_install.place(rel2, home=home, env=env)
            self.assertEqual(upg['action'], 'upgraded')
            self.assertEqual(upg['version'], '0.6.646')
            self.assertEqual(upg['previous']['version'], '0.6.645')
            self.assertEqual(cfg_file.read_text(encoding='utf-8'), custom_cfg)
            self.assertEqual(job_log.read_text(encoding='utf-8'), '{"n":0,"kind":"objective","id":"issue-9"}\n')

            # Repair damaged owned placement (missing bundle file + missing launcher + missing claude link).
            (home / '.agents/skills/pod/bundle.py').unlink()
            (home / '.local/bin/pod').unlink()
            (home / '.claude/skills/pod').unlink()
            repaired = om_pod_install.place(rel2, home=home, env=env)
            self.assertEqual(repaired['action'], 'repaired')
            self.assertEqual(repaired['version'], '0.6.646')
            self.assertTrue((home / '.agents/skills/pod/bundle.py').is_file())
            self.assertTrue((home / '.claude/skills/pod').is_symlink())
            self.assertTrue((home / '.local/bin/pod').is_file())
            self.assertEqual(cfg_file.read_text(encoding='utf-8'), custom_cfg)

    def test_upgrade_from_verified_standalone_v1_and_unswitched_path_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            unswitched = root / 'unswitched-home'
            unswitched.mkdir()
            old = _place_standalone_v1(unswitched, version='0.23.115')
            u_env = _scrubbed_env(unswitched)
            # Ordinary unswitched home still runs original standalone installation.
            ver = subprocess.run([str(old['launcher']), '--version'], cwd=unswitched, env=u_env, capture_output=True, text=True, timeout=15)
            self.assertEqual((ver.returncode, ver.stdout.strip()), (0, '0.23.115'), ver.stderr)
            with patch.object(om_toolchain, 'HOME', unswitched):
                obs = om_toolchain.observe('pod')
            self.assertEqual(obs['value'], '0.23.115')
            self.assertNotIn('managed_by', obs)

            # Upgrading a verified standalone v1 home transitions cleanly to os-pod-install/v1.
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.650')
            upg = om_pod_install.place(rel, home=unswitched, env=u_env)
            self.assertEqual(upg['action'], 'upgraded')
            self.assertEqual(upg['version'], '0.6.650')
            self.assertEqual(upg['previous'], {'version': '0.23.115', 'digest': old['digest'], 'schema': 'pod-install/v1'})
            self.assertEqual(upg['receipt']['schema'], 'os-pod-install/v1')


class PodInstallPoD2Tests(unittest.TestCase):
    """PoD#2: Under managed ownership, bootstrap, missing repair, repin and both Pod update entry points refuse."""

    def test_managed_ownership_blocks_bootstrap_missing_repin_and_both_update_entry_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.651')
            om_pod_install.place(rel, home=home, env=env)
            before = _snapshot_tree(home)
            pin = json.loads((ROOT / 'kit/templates/toolchain.json').read_text(encoding='utf-8'))

            # 1. Separate-repo fetcher (`install_pod`) is removed; OS bootstrap/missing placement uses verified OS tree offline.
            self.assertFalse(hasattr(om_machine_update, 'install_pod'))
            with (patch.object(om_machine_update, 'HOME', home),
                  patch.object(om_machine_update, 'run', side_effect=AssertionError('must not run external fetcher'))):
                cur_res = om_machine_update.place_pod_from_os(rel, home=home, env=env)
                self.assertEqual(cur_res['action'], 'current')

            # Even if skill discovery is absent, missing-tool repair restores Pod offline from the OS release without network.
            shutil.rmtree(home / '.agents/skills/pod')
            (home / '.claude/skills/pod').unlink()
            with (patch.object(om_machine_update, 'HOME', home),
                  patch.object(om_machine_update, 'run', side_effect=AssertionError('must not run external fetcher'))):
                rep_res = om_machine_update.place_pod_from_os(rel, home=home, env=env)
                self.assertEqual(rep_res['action'], 'repaired')
            self.assertTrue((home / '.agents/skills/pod/SKILL.md').is_file())
            self.assertTrue((home / '.claude/skills/pod').is_symlink())
            before = _snapshot_tree(home)

            # 2. Pin inspection never fetches or repins Pod under managed ownership.
            with (patch.object(om_toolchain, 'HOME', home),
                  patch.object(om_toolchain, 'published_pod_pin') as mock_pub,
                  patch.object(om_toolchain, 'observations', return_value={
                      tool: (om_toolchain.observe('pod') if tool == 'pod'
                             else om_toolchain.seen(om_inventory.pin_value(pin, d['pin']) if tool != 'hermes'
                                                    else om_toolchain.hermes_identity(pin), 'metadata'))
                      for tool, d in om_inventory.TOOLS.items()
                  })):
                observed, newer, older, errors = om_toolchain.inspect_pins(pin)
                mock_pub.assert_not_called()
                self.assertFalse(any(p['path'][0] == 'pod' for p in newer + older))
                self.assertFalse(any(e.startswith('pod:') for e in errors), errors)
                report = {r['tool']: r for r in om_toolchain.pin_report(pin, observed, newer, older, errors)}
                self.assertEqual(report['pod']['state'], 'skipped')
                self.assertIn('managed by OS', report['pod']['reason'])

            # 3. Both Pod update entry points refuse without fetching or modifying anything, pointing to OS.
            launcher = home / '.local/bin/pod'
            # Entry point A: `pod update` through launcher (`scripts/pod.py` -> `installer.main(["--update"])`).
            u1 = subprocess.run([str(launcher), 'update'], cwd=home, env={**env, 'POD_INSTALL_SOURCE': 'http://127.0.0.1:1/nope.tar.gz'},
                                capture_output=True, text=True, timeout=15)
            self.assertEqual(u1.returncode, 2, u1.stdout + u1.stderr)
            self.assertIn('managed by OS', u1.stderr)
            self.assertIn('sudo omctl host update apply', u1.stderr)
            self.assertNotIn('install.sh', u1.stderr)

            # Entry point B: `pod.cli.main(["update"])` -> `maintenance.update([])` -> `installer.main(["--update"])`.
            u2 = subprocess.run(
                [sys.executable, '-IB', '-c',
                 'import sys; sys.path.insert(0, sys.argv[1]); from pod import cli; raise SystemExit(cli.main(["update"]))',
                 str(home / '.agents/skills')],
                cwd=home, env={**env, 'POD_INSTALL_SOURCE': 'http://127.0.0.1:1/nope.tar.gz'},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(u2.returncode, 2, u2.stdout + u2.stderr)
            self.assertIn('managed by OS', u2.stderr)
            self.assertIn('sudo omctl host update apply', u2.stderr)
            self.assertNotIn('install.sh', u2.stderr)

            # Entry point C: `scripts/pod.py __install <stage>` refuses under managed ownership too.
            stage = root / 'stage'
            shutil.copytree(home / '.agents/skills/pod', stage / 'skills/pod')
            u3 = subprocess.run([sys.executable, '-I', str(home / '.agents/skills/pod/scripts/pod.py'), '__install', str(stage)],
                                cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(u3.returncode, 2, u3.stdout + u3.stderr)
            self.assertIn('managed by OS', u3.stderr)
            self.assertIn('sudo omctl host update apply', u3.stderr)
            self.assertNotIn('install.sh', u3.stderr)
            self.assertEqual(_snapshot_tree(home), before)

            # 4. Repair advice on damaged managed placement points to OS, never install.sh.
            skill_md = home / '.agents/skills/pod/SKILL.md'
            skill_md.write_bytes(skill_md.read_bytes() + b'\n# damaged\n')
            doc_tampered = subprocess.run([str(launcher), 'doctor', '--json'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(doc_tampered.returncode, 0, doc_tampered.stderr)
            doc_t = json.loads(doc_tampered.stdout)['installation']
            self.assertFalse(doc_t['healthy'])
            self.assertIn('sudo omctl host update apply', doc_t['next'])
            self.assertNotIn('install.sh', doc_t['next'])

            (home / '.agents/skills/pod/errors.py').unlink()
            doc_bad = subprocess.run([str(launcher), 'doctor', '--json'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(doc_bad.returncode, 2, doc_bad.stdout + doc_bad.stderr)
            self.assertIn('sudo omctl host update apply', doc_bad.stdout + doc_bad.stderr)
            self.assertNotIn('install.sh', doc_bad.stdout + doc_bad.stderr)


class PodInstallPoD3Tests(unittest.TestCase):
    """PoD#3: Reject tampered/incomplete inputs, redirected/foreign paths, and paused old installer under lock."""

    def test_rejects_altered_incomplete_release_inputs_and_cut_archive_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)

            # Cut archive form (RELEASE.json + SHA256SUMS, no release.json/source-manifest.json) is refused.
            cut_dir = root / 'cut-release'
            cut_dir.mkdir()
            (cut_dir / 'RELEASE.json').write_text('{"schema_version":1}\n', encoding='utf-8')
            (cut_dir / 'SHA256SUMS').write_text('', encoding='utf-8')
            with self.assertRaises(om_pod_install.PodInstallError):
                om_pod_install.place(cut_dir, home=home, env=env)

            # Tampered bundle file fails manifest verification.
            tampered = _build_verified_installed_release(root / 'tampered')
            (tampered / 'lib/pod/errors.py').write_bytes(b'# tampered\n')
            with self.assertRaises(om_pod_install.PodInstallError):
                om_pod_install.place(tampered, home=home, env=env)

            # Incomplete release identity (missing source_commit) fails.
            incomplete = _build_verified_installed_release(root / 'incomplete', commit='')
            with self.assertRaises(om_pod_install.PodInstallError):
                om_pod_install.place(incomplete, home=home, env=env)

            # Real unsafe modes fail: group/world-writable scripts/pod.py and executable non-script file.
            bad_write = _build_verified_installed_release(root / 'bad-write')
            os.chmod(bad_write / 'lib/pod/scripts/pod.py', 0o666)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Unsafe or unexpected mode'):
                om_pod_install.place(bad_write, home=home, env=env)

            bad_exec = _build_verified_installed_release(root / 'bad-exec')
            os.chmod(bad_exec / 'lib/pod/errors.py', 0o755)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Unsafe or unexpected mode'):
                om_pod_install.place(bad_exec, home=home, env=env)

            # Symlinked release root fails.
            valid = _build_verified_installed_release(root / 'valid')
            linked = root / 'linked-rel'
            linked.symlink_to(valid, target_is_directory=True)
            with self.assertRaises(om_pod_install.PodInstallError):
                om_pod_install.place(linked, home=home, env=env)
            self.assertEqual(_snapshot_tree(home), [])

    def test_rejects_redirected_paths_foreign_files_and_unverified_standalone_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel = _build_verified_installed_release(root / 'rel')

            # Redirected data directory.
            h1 = root / 'h1'
            h1.mkdir()
            outside = root / 'outside'
            outside.mkdir()
            (h1 / '.local/share').mkdir(parents=True)
            (h1 / '.local/share/pod').symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'redirected'):
                om_pod_install.place(rel, home=h1, env=_scrubbed_env(h1))

            # Unowned canonical directory without receipt.
            h2 = root / 'h2'
            (h2 / '.agents/skills/pod').mkdir(parents=True)
            (h2 / '.agents/skills/pod/SKILL.md').write_text('foreign\n', encoding='utf-8')
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'unowned|foreign'):
                om_pod_install.place(rel, home=h2, env=_scrubbed_env(h2))

            # Foreign launcher.
            h3 = root / 'h3'
            (h3 / '.local/bin').mkdir(parents=True)
            (h3 / '.local/bin/pod').write_text('#!/bin/sh\necho foreign\n', encoding='utf-8')
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'foreign'):
                om_pod_install.place(rel, home=h3, env=_scrubbed_env(h3))

            # Foreign extra file inside an owned placement is rejected on repair.
            h4 = root / 'h4'
            h4.mkdir()
            om_pod_install.place(rel, home=h4, env=_scrubbed_env(h4))
            (h4 / '.agents/skills/pod/foreign.txt').write_text('unowned\n', encoding='utf-8')
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'foreign'):
                om_pod_install.place(rel, home=h4, env=_scrubbed_env(h4))

            # Root invocation is strictly refused (owner-only placement; 1D invokes via as_owner).
            h_root = root / 'h-root'
            h_root.mkdir()
            with patch.object(os, 'geteuid', return_value=0):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'owner, never as root'):
                    om_pod_install.place(rel, home=h_root, env=_scrubbed_env(h_root))
            self.assertEqual(_snapshot_tree(h_root), [])

            # Redirected ancestor outside home (XDG_DATA_HOME via symlinked ancestor) is refused.
            h_ext = root / 'h-ext'
            h_ext.mkdir()
            real_ext = root / 'real-ext'
            real_ext.mkdir()
            link_ext = root / 'link-ext'
            link_ext.symlink_to(real_ext, target_is_directory=True)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'redirected'):
                om_pod_install.place(rel, home=h_ext, env=_scrubbed_env(h_ext, {'XDG_DATA_HOME': str(link_ext / 'share')}))

            # Symlinked repo directory under objectives/<repo> is refused.
            h_symobj = root / 'h-symobj'
            h_symobj.mkdir()
            ext_repo = root / 'ext-repo'
            ext_repo.mkdir()
            (ext_repo / 'issue-1.jsonl').write_text('{"n":0}\n', encoding='utf-8')
            (h_symobj / '.local/state/pod/objectives').mkdir(parents=True)
            (h_symobj / '.local/state/pod/objectives/evil').symlink_to(ext_repo, target_is_directory=True)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'redirected'):
                om_pod_install.place(rel, home=h_symobj, env=_scrubbed_env(h_symobj))

            # Damaged standalone v1 placement cannot be repaired as owned.
            h5 = root / 'h5'
            h5.mkdir()
            _place_standalone_v1(h5)
            (h5 / '.agents/skills/pod/errors.py').write_text('# modified\n', encoding='utf-8')
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'only verified owned'):
                om_pod_install.place(rel, home=h5, env=_scrubbed_env(h5))

    def _run_paused_old_installer(
        self, home: pathlib.Path, stage: pathlib.Path, bin_dir: pathlib.Path, *, switch_release: pathlib.Path | None,
    ) -> tuple[subprocess.CompletedProcess, pathlib.Path, list]:
        """Run actual frozen 27b88a53 installer paused at `Preflight ready`, optionally switching ownership before resume."""
        npx_marker = home.parent / ('npx-ran-' + home.name)
        stub_npx = bin_dir / 'npx'
        stub_npx.write_text(
            '#!/usr/bin/env python3\n'
            'import os, pathlib, shutil, sys\n'
            'pathlib.Path(os.environ["TEST_NPX_MARKER"]).write_text("ran")\n'
            'args = sys.argv[1:]\n'
            'src = pathlib.Path(args[args.index("add") + 1]) / "skills/pod"\n'
            'dst = pathlib.Path(os.environ["HOME"]) / ".agents/skills/pod"\n'
            'if dst.exists(): shutil.rmtree(dst)\n'
            'shutil.copytree(src, dst)\n'
            'cl = pathlib.Path(os.environ["HOME"]) / ".claude/skills/pod"\n'
            'cl.parent.mkdir(parents=True, exist_ok=True)\n'
            'if cl.is_symlink(): cl.unlink()\n'
            'cl.symlink_to(os.path.relpath(dst, cl.parent), target_is_directory=True)\n',
            encoding='utf-8',
        )
        os.chmod(stub_npx, 0o755)
        stub_node = bin_dir / 'node'
        stub_node.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        os.chmod(stub_node, 0o755)
        env = _scrubbed_env(home, {
            'PATH': f'{bin_dir}:/usr/bin:/bin',
            'TEST_NPX_MARKER': str(npx_marker),
        })
        driver = (
            'import importlib.util, pathlib, sys\n'
            'spec = importlib.util.spec_from_file_location("old_inst", sys.argv[1])\n'
            'mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n'
            'orig_say = mod._say\n'
            'def hooked_say(msg):\n'
            '    orig_say(msg)\n'
            '    if msg == "Preflight ready":\n'
            '        print("PAUSED_AFTER_PREFLIGHT", flush=True)\n'
            '        sys.stdin.readline()\n'
            'mod._say = hooked_say\n'
            'raise SystemExit(mod.main([sys.argv[2]]))\n'
        )
        proc = subprocess.Popen(
            [sys.executable, '-IB', '-c', driver, str(FROZEN_OLD_INSTALLER), str(stage)],
            cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        try:
            seen_pause = False
            seen_out = b''
            fd = proc.stdout.fileno()
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], max(0.05, deadline - time.monotonic()))
                if not ready:
                    break
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                seen_out += chunk
                if b'\nPAUSED_AFTER_PREFLIGHT\n' in b'\n' + seen_out:
                    seen_pause = True
                    break
            if not seen_pause:
                if proc.poll() is None:
                    proc.kill()
                _, err_b = proc.communicate(timeout=5)
                self.fail('old installer did not reach post-preflight pause: '
                          + seen_out.decode('utf-8', 'replace') + err_b.decode('utf-8', 'replace'))
            if switch_release is not None:
                om_pod_install.place(switch_release, home=home, env=_scrubbed_env(home))
            before = _snapshot_tree(home)
            proc.stdin.write(b'RESUME\n')
            proc.stdin.flush()
            proc.stdin.close()
            out_b, err_b = proc.communicate(timeout=30)
            out = (seen_out + out_b).decode('utf-8', 'replace')
            err = err_b.decode('utf-8', 'replace')
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        result = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        return result, npx_marker, before

    def test_paused_old_installer_red_control_and_os_ownership_refusal_under_lock(self):
        self.assertEqual(hashlib.sha256(FROZEN_OLD_INSTALLER.read_bytes()).hexdigest(), FROZEN_OLD_INSTALLER_SHA256)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            stage = root / 'old-stage'
            shutil.copytree(ROOT / 'kit/lib/pod', stage / 'skills/pod', ignore=shutil.ignore_patterns('__pycache__'))
            (stage / 'skills/pod/installer.py').write_bytes(FROZEN_OLD_INSTALLER.read_bytes())
            (stage / 'skills/pod/__init__.py').write_text(
                '"""Pod: bounded local policy helpers."""\nfrom pathlib import Path\nimport re\n'
                'def _version() -> str:\n    t = Path(__file__).with_name("VERSION").read_text(encoding="ascii").strip()\n'
                '    return t if re.fullmatch(r"\\d+\\.\\d+\\.\\d+", t) else "unknown"\n__version__ = _version()\n',
                encoding='utf-8',
            )
            (stage / 'skills/pod/VERSION').write_text('0.23.116\n', encoding='ascii')

            # Red control: WITHOUT ownership change, the paused old installer resumes, runs npx, and overwrites.
            ctrl_home = root / 'ctrl'
            ctrl_home.mkdir()
            _place_standalone_v1(ctrl_home, version='0.23.115')
            ctrl_res, ctrl_npx, _ = self._run_paused_old_installer(ctrl_home, stage, bin_dir, switch_release=None)
            self.assertEqual(ctrl_res.returncode, 0, ctrl_res.stdout + ctrl_res.stderr)
            self.assertTrue(ctrl_npx.exists(), 'red control must prove paused old installer overwrites without OS marker')
            self.assertEqual((ctrl_home / '.agents/skills/pod/VERSION').read_text(encoding='ascii').strip(), '0.23.116')

            # Proof: WITH ownership switched to os-pod-install/v1 while paused after preflight, old installer refuses under its lock.
            os_home = root / 'os-owned'
            os_home.mkdir()
            _place_standalone_v1(os_home, version='0.23.115')
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.652')
            res, os_npx, before = self._run_paused_old_installer(os_home, stage, bin_dir, switch_release=rel)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn('unsupported schema', res.stderr)
            self.assertFalse(os_npx.exists(), 'npx must never run after OS takes ownership')
            self.assertEqual(_snapshot_tree(os_home), before)

            # Discovery-absent proof: removing skill directories leaves receipt intact and old installer still refuses.
            shutil.rmtree(os_home / '.agents/skills/pod')
            (os_home / '.claude/skills/pod').unlink()
            before_absent = _snapshot_tree(os_home)
            env_abs = _scrubbed_env(os_home, {'PATH': f'{bin_dir}:/usr/bin:/bin', 'TEST_NPX_MARKER': str(root / 'npx-abs')})
            abs_res = subprocess.run(
                [sys.executable, '-IB', str(FROZEN_OLD_INSTALLER), str(stage)],
                cwd=os_home, env=env_abs, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(abs_res.returncode, 1, abs_res.stdout + abs_res.stderr)
            self.assertIn('unsupported schema', abs_res.stderr)
            self.assertFalse((root / 'npx-abs').exists())
            self.assertFalse((os_home / '.agents/skills/pod').exists())
            self.assertEqual(_snapshot_tree(os_home), before_absent)


class PodInstallPoD4Tests(unittest.TestCase):
    """PoD#4 + Conditions 1–3: Defer conflicting replacement, protect before first import, fail closed on uncertainty."""

    def test_defer_on_already_running_old_command_and_managed_command_and_direct_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel1 = _build_verified_installed_release(root / 'rel1', version='0.6.660')
            rel2 = _build_verified_installed_release(root / 'rel2', version='0.6.661', commit='e' * 40, tree='f' * 40)

            # 1. Already-running old standalone command (no .runtime.lock) -> defer, change nothing, succeed after exit.
            h_old = root / 'h-old'
            h_old.mkdir()
            old = _place_standalone_v1(h_old, version='0.23.115')
            before_old = _snapshot_tree(h_old)
            old_cmd = subprocess.Popen(
                [sys.executable, '-I', '-c', 'import sys; print("READY", flush=True); sys.stdin.readline()', str(old['canonical'] / 'scripts/pod.py')],
                cwd=h_old, env=_scrubbed_env(h_old), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(old_cmd.stdout.readline().strip(), 'READY')
                with self.assertRaises(om_pod_install.PodInstallDeferred):
                    om_pod_install.place(rel1, home=h_old, env=_scrubbed_env(h_old))
                self.assertEqual(_snapshot_tree(h_old), before_old)
                self.assertFalse((h_old / '.local/share/pod/.runtime.lock').exists())
            finally:
                old_cmd.stdin.write('GO\n')
                old_cmd.stdin.flush()
                old_cmd.communicate(timeout=10)
            upg = om_pod_install.place(rel1, home=h_old, env=_scrubbed_env(h_old))
            self.assertEqual(upg['action'], 'upgraded')

            # 2. Direct Python import (with NO Pod path in argv!) holds .runtime.lock shared -> defer, succeed after exit.
            before_dir = _snapshot_tree(h_old)
            direct = subprocess.Popen(
                [sys.executable, '-IB', '-c',
                 'import os, sys; sys.path.insert(0, os.environ["IMPORT_PARENT"]); import pod; print("IMPORTED", flush=True); sys.stdin.readline()'],
                cwd=root, env=_scrubbed_env(h_old, {'IMPORT_PARENT': str(h_old / '.agents/skills')}),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(direct.stdout.readline().strip(), 'IMPORTED')
                with self.assertRaises(om_pod_install.PodInstallDeferred):
                    om_pod_install.place(rel2, home=h_old, env=_scrubbed_env(h_old))
                self.assertEqual(_snapshot_tree(h_old), before_dir)
            finally:
                direct.stdin.write('GO\n')
                direct.stdin.flush()
                direct.communicate(timeout=10)
            upg2 = om_pod_install.place(rel2, home=h_old, env=_scrubbed_env(h_old))
            self.assertEqual(upg2['action'], 'upgraded')
            self.assertEqual(upg2['version'], '0.6.661')

            # 3. Held Pod objective log lock -> read-only probe defers without creating files or holding lock.
            obj_log = h_old / '.local/state/pod/objectives/example/issue-1.jsonl'
            obj_log.parent.mkdir(parents=True)
            obj_log.write_text('{"n":0}\n', encoding='utf-8')
            rel3 = _build_verified_installed_release(root / 'rel3', version='0.6.662', commit='1' * 40, tree='2' * 40)
            before_obj = _snapshot_tree(h_old)
            fd = os.open(obj_log, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(om_pod_install.PodInstallDeferred):
                    om_pod_install.place(rel3, home=h_old, env=_scrubbed_env(h_old))
                self.assertEqual(_snapshot_tree(h_old), before_obj)
            finally:
                os.close(fd)
            self.assertEqual(om_pod_install.place(rel3, home=h_old, env=_scrubbed_env(h_old))['version'], '0.6.662')

    def test_callers_protected_before_first_import_with_bounded_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            rel = _build_verified_installed_release(root / 'rel', version='0.6.670')
            fake_proc = root / 'proc'
            fake_proc.mkdir()
            om_pod_install.place(rel, home=home, env=env, proc_root=fake_proc)
            rt_lock = home / '.local/share/pod/.runtime.lock'

            # Case A: Exclusive lock held briefly -> launcher and direct-import drill wait, then see post-swap bytes.
            fd = os.open(rt_lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                launcher_proc = subprocess.Popen(
                    [str(home / '.local/bin/pod'), '--version'],
                    cwd=home, env=_scrubbed_env(home, {'POD_RUNTIME_LOCK_WAIT_S': '3.0'}),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                drill_proc = subprocess.Popen(
                    [sys.executable, '-IB', '-c', om_fallback_drill.POD_DRILL_CONFIG, str(home / '.agents/skills')],
                    cwd=home, env=_scrubbed_env(home, {'POD_RUNTIME_LOCK_WAIT_S': '3.0'}),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                time.sleep(0.2)
                self.assertIsNone(launcher_proc.poll(), 'launcher must wait on exclusive .runtime.lock')
                self.assertIsNone(drill_proc.poll(), 'direct importer must wait before first import')
                (home / '.agents/skills/pod/VERSION').write_text('0.6.671\n', encoding='ascii')
            finally:
                os.close(fd)
            l_out, l_err = launcher_proc.communicate(timeout=10)
            d_out, d_err = drill_proc.communicate(timeout=10)
            self.assertEqual((launcher_proc.returncode, l_out.strip()), (0, '0.6.671'), l_err)
            self.assertEqual(drill_proc.returncode, 0, d_err)
            self.assertEqual(json.loads(d_out)['status'], 'ok')

            # Case B: Exclusive lock held past bounded wait -> callers exit cleanly with plain sentence (never hang, never import).
            fd = os.open(rt_lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                short_env = _scrubbed_env(home, {'POD_RUNTIME_LOCK_WAIT_S': '0.15'})
                t0 = time.monotonic()
                l_to = subprocess.run([str(home / '.local/bin/pod'), '--version'], cwd=home, env=short_env,
                                      capture_output=True, text=True, timeout=5)
                self.assertLess(time.monotonic() - t0, 3.0)
                self.assertEqual(l_to.returncode, 2)
                self.assertIn('Pod is being updated or repaired by OS', l_to.stderr)

                imp_to = subprocess.run(
                    [sys.executable, '-IB', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import pod', str(home / '.agents/skills')],
                    cwd=home, env=short_env, capture_output=True, text=True, timeout=5,
                )
                self.assertNotEqual(imp_to.returncode, 0)
                self.assertIn('Pod is being updated or repaired by OS', imp_to.stderr)

                drill_to = subprocess.run(
                    [sys.executable, '-IB', '-c', om_fallback_drill.POD_DRILL_CONFIG, str(home / '.agents/skills')],
                    cwd=home, env=short_env, capture_output=True, text=True, timeout=5,
                )
                self.assertNotEqual(drill_to.returncode, 0)
                self.assertIn('Pod is being updated or repaired by OS', drill_to.stderr)
            finally:
                os.close(fd)

    def test_proc_probe_ignores_non_owner_and_non_pod_unreadable_but_defers_on_owner_pod_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            rel = _build_verified_installed_release(root / 'rel', version='0.6.680')
            uid = os.geteuid()

            # Build fake /proc with (a) non-Pod owner process `ssh-agent` whose `fd` is unreadable (chmod 000).
            fake_proc = root / 'proc-ok'
            p_agent = fake_proc / '424242'
            (p_agent / 'fd').mkdir(parents=True)
            (p_agent / 'cmdline').write_bytes(b'/usr/bin/ssh-agent\x00-D\x00')
            (p_agent / 'comm').write_text('ssh-agent\n', encoding='utf-8')
            (p_agent / 'maps').write_text('', encoding='utf-8')
            os.chmod(p_agent / 'fd', 0o000)
            try:
                # Zombie owner Pod-candidate (`stat` state Z, empty cmdline, unreadable `fd`) MUST NOT block placement.
                p_zombie = fake_proc / '424243'
                (p_zombie / 'fd').mkdir(parents=True)
                (p_zombie / 'cmdline').write_bytes(b'')
                (p_zombie / 'comm').write_text('python3\n', encoding='utf-8')
                (p_zombie / 'stat').write_text('424243 (python3) Z 1 1 1 0 -1\n', encoding='utf-8')
                os.chmod(p_zombie / 'fd', 0o000)
                try:
                    # Non-Pod owner process + zombie Pod-candidate with unreadable fd MUST NOT block placement.
                    res = om_pod_install.place(rel, home=home, env=_scrubbed_env(home), owner_uid=uid, proc_root=fake_proc)
                    self.assertEqual(res['action'], 'installed')
                finally:
                    os.chmod(p_zombie / 'fd', 0o700)

                # Different-UID process with unreadable cmdline MUST NOT block placement either.
                rel2 = _build_verified_installed_release(root / 'rel2', version='0.6.681', commit='9' * 40, tree='8' * 40)
                fake_other = root / 'proc-other'
                p_other = fake_other / '515151'
                p_other.mkdir(parents=True)
                (p_other / 'cmdline').write_bytes(b'secret\x00')
                os.chmod(p_other / 'cmdline', 0o000)
                try:
                    res2 = om_pod_install.place(rel2, home=home, env=_scrubbed_env(home), owner_uid=uid + 99999, proc_root=fake_other)
                    self.assertEqual(res2['action'], 'upgraded')
                finally:
                    os.chmod(p_other / 'cmdline', 0o600)

                # Owner Pod-candidate (`python3`) with unreadable `fd` MUST count as uncertain and change nothing!
                rel3 = _build_verified_installed_release(root / 'rel3', version='0.6.682', commit='7' * 40, tree='6' * 40)
                fake_uncertain = root / 'proc-uncertain'
                p_py = fake_uncertain / '616161'
                (p_py / 'fd').mkdir(parents=True)
                (p_py / 'cmdline').write_bytes(b'/usr/bin/python3\x00-c\x00pass\x00')
                (p_py / 'comm').write_text('python3\n', encoding='utf-8')
                (p_py / 'stat').write_text('616161 (python3) S 1 1 1 0 -1\n', encoding='utf-8')
                (p_py / 'maps').write_text('', encoding='utf-8')
                os.chmod(p_py / 'fd', 0o000)
                before = _snapshot_tree(home)
                try:
                    with self.assertRaisesRegex(om_pod_install.PodInstallDeferred, 'Uncertain handoff'):
                        om_pod_install.place(rel3, home=home, env=_scrubbed_env(home), owner_uid=uid, proc_root=fake_uncertain)
                    self.assertEqual(_snapshot_tree(home), before)
                finally:
                    os.chmod(p_py / 'fd', 0o700)
            finally:
                os.chmod(p_agent / 'fd', 0o700)

    def test_real_om_install_modes_os_dev_claude_symlink_and_upgrade_across_file_removal(self):
        """Regression proofs for a1.1 (real om_install 0o644 scripts/pod.py), a1.2 (~/.claude symlink + c.env_values),
        a1.3 (OS-managed upgrade removing a Pod bundle file), a1.4 (first-placement active reader without .runtime.lock),
        and a1.5 (FIFO and NaN wait safety on .runtime.lock)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            # a1.1: Build a real installed OS tree using om_install._sync_source('dev') (writes scripts/pod.py at 0o644).
            src_kit = root / 'src-kit'
            shutil.copytree(ROOT / 'kit/lib/pod', src_kit / 'lib/pod', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            dest = root / 'installed-om'
            bindir = root / 'usr-local-bin'
            bindir.mkdir()
            doc = {'schema_version': 1, 'version': '0.6.690', 'source_commit': SAMPLE_COMMIT,
                   'source_tree': SAMPLE_TREE, 'manifest_digest': SAMPLE_MANIFEST_DIGEST}
            with (patch.object(om_install, 'KIT', src_kit),
                  patch.object(om_install, 'DEST', dest),
                  patch.object(om_install, 'ROLLBACK', root / 'rollback'),
                  patch.object(om_install, 'BINDIR', bindir),
                  patch.object(om_install, 'policy_sources', return_value={}),
                  patch.object(om_install, 'require_docker_free_kit', return_value=None),
                  patch.object(om_install, 'release_document', return_value=doc)):
                om_install._sync_source('dev')
            self.assertEqual(stat.S_IMODE((dest / 'lib/pod/scripts/pod.py').lstat().st_mode), 0o644)

            # a1.2: Simulated real OS dev home where ~/.claude -> .local/state/claude; env=None pulls c.env_values().
            home = root / 'dev-home'
            (home / '.local/state/claude').mkdir(parents=True)
            (home / '.claude').symlink_to('.local/state/claude', target_is_directory=True)
            with (patch.object(om_pod_install.c, 'HOME', home),
                  patch.dict(os.environ, {'HOME': str(home), 'PATH': '/usr/bin:/bin'}, clear=True)):
                res = om_pod_install.place(dest)
                self.assertEqual(res['action'], 'installed')
                self.assertEqual(res['version'], '0.6.690')
                self.assertEqual(stat.S_IMODE((home / '.agents/skills/pod/scripts/pod.py').lstat().st_mode), 0o755)
                self.assertEqual(res['paths']['claude_link'], str(home / '.local/state/claude/skills/pod'))
                self.assertTrue((home / '.local/state/claude/skills/pod').is_symlink())
                # Disagreeing CLAUDE_CONFIG_DIR or XDG_DATA_HOME is refused rather than silently overridden.
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'disagrees with OS value'):
                    om_pod_install.place(dest, env={'CLAUDE_CONFIG_DIR': str(home / '.other-claude')})
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'disagrees with OS value'):
                    om_pod_install.place(dest, env={'XDG_DATA_HOME': str(home / '.other-share')})

            # a1.3: Healthy OS-managed upgrade across a Pod bundle file removal succeeds cleanly.
            h_rm = root / 'h-rm'
            h_rm.mkdir()
            env_rm = _scrubbed_env(h_rm)
            rel_plus = _build_verified_installed_release(
                root / 'rel-plus', version='0.6.691',
                pod_edits={'obsolete_helper.py': b'"""Temporary helper removed in next release."""\n'},
            )
            rel_minus = _build_verified_installed_release(
                root / 'rel-minus', version='0.6.692', commit='2' * 40, tree='3' * 40,
            )
            r1 = om_pod_install.place(rel_plus, home=h_rm, env=env_rm)
            self.assertEqual(r1['action'], 'installed')
            self.assertTrue((h_rm / '.agents/skills/pod/obsolete_helper.py').is_file())
            r2 = om_pod_install.place(rel_minus, home=h_rm, env=env_rm)
            self.assertEqual(r2['action'], 'upgraded')
            self.assertEqual(r2['version'], '0.6.692')
            self.assertFalse((h_rm / '.agents/skills/pod/obsolete_helper.py').exists())

            # a1.4: Very first placement where a reader has an open file inside canonical and no .runtime.lock exists yet.
            h_first = root / 'h-first'
            h_first.mkdir()
            old = _place_standalone_v1(h_first, version='0.23.115')
            before_first = _snapshot_tree(h_first)
            reader = subprocess.Popen(
                [sys.executable, '-IB', '-c',
                 'import os, sys; f = open(os.environ["POD_READ_FILE"], "rb"); print("OPEN", flush=True); sys.stdin.readline(); f.close()'],
                cwd=root, env=_scrubbed_env(h_first, {'POD_READ_FILE': str(old['canonical'] / 'SKILL.md')}),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(reader.stdout.readline().strip(), 'OPEN')
                with self.assertRaises(om_pod_install.PodInstallDeferred):
                    om_pod_install.place(rel_minus, home=h_first, env=_scrubbed_env(h_first))
                self.assertEqual(_snapshot_tree(h_first), before_first)
                self.assertFalse((h_first / '.local/share/pod/.runtime.lock').exists())
            finally:
                reader.stdin.write('DONE\n')
                reader.stdin.flush()
                reader.communicate(timeout=10)
            self.assertEqual(om_pod_install.place(rel_minus, home=h_first, env=_scrubbed_env(h_first))['action'], 'upgraded')

            # a1.5: FIFO at .runtime.lock fails immediately (no open() hang) and NaN wait falls back to finite timeout.
            rt_lock = h_rm / '.local/share/pod/.runtime.lock'
            fd = os.open(rt_lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                t0 = time.monotonic()
                nan_res = subprocess.run(
                    [str(h_rm / '.local/bin/pod'), '--version'],
                    cwd=h_rm, env=_scrubbed_env(h_rm, {'POD_RUNTIME_LOCK_WAIT_S': 'nan'}),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertLess(time.monotonic() - t0, 8.0)
                self.assertEqual(nan_res.returncode, 2)
                self.assertIn('Pod is being updated or repaired by OS', nan_res.stderr)
            finally:
                os.close(fd)

            rt_lock.unlink()
            os.mkfifo(rt_lock)
            fifo_l = subprocess.run([str(h_rm / '.local/bin/pod'), '--version'], cwd=h_rm, env=env_rm,
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(fifo_l.returncode, 2)
            self.assertIn('not a regular file', fifo_l.stderr)
            fifo_d = subprocess.run(
                [sys.executable, '-IB', '-c', om_fallback_drill.POD_DRILL_CONFIG, str(h_rm / '.agents/skills')],
                cwd=h_rm, env=env_rm, capture_output=True, text=True, timeout=5,
            )
            self.assertNotEqual(fifo_d.returncode, 0)
            self.assertIn('not a regular file', fifo_d.stderr)


class _InterruptStop(BaseException):
    pass


class PodSnapshotAndRestoreA1aTests(unittest.TestCase):
    """#494 PR A1a: prior Pod snapshot, solo-group guard, receipt-schema order, later-edit guard and offline restore."""

    def test_a1b_pod_install_helpers_and_cli_have_no_os_callers_yet(self):
        import om_release_lane
        self.assertFalse(om_release_lane.POD_PLACE_ENABLED, 'POD_PLACE_ENABLED must stay False until explicit activation')
        pod_dir = (ROOT / 'kit/lib/pod').resolve()
        allowed = {
            (ROOT / 'kit/lib/om_pod_install.py').resolve(),
            (ROOT / 'kit/lib/om_release_lane.py').resolve(),
            (ROOT / 'kit/lib/om_machine_update.py').resolve(),
        }
        watched = {'place', 'snapshot_prior', 'restore_prior', 'place_as_owner', 'restore_as_owner', 'main'}
        callers = []
        for path in sorted((ROOT / 'kit/lib').rglob('*.py')) + [p for p in sorted((ROOT / 'kit/bin').iterdir()) if p.is_file()]:
            if '__pycache__' in path.parts or path.resolve().is_relative_to(pod_dir) or path.resolve() in allowed:
                continue
            text = path.read_text(encoding='utf-8')
            if path.suffix != '.py' and not (text.splitlines()[:1] and 'python' in text.splitlines()[0]):
                continue
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    if isinstance(fn, ast.Attribute) and fn.attr in watched and 'om_pod_install' in text:
                        callers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
                    elif isinstance(fn, ast.Name) and fn.id in watched and 'om_pod_install' in text:
                        callers.append(f'{path.relative_to(ROOT)}:{node.lineno}')
        self.assertEqual(callers, [], 'Only dormant om_release_lane may wire om_pod_install helpers: ' + ', '.join(callers))
        cli_hits = []
        for base in (ROOT / 'kit', ROOT / '.github/workflows'):
            if not base.is_dir():
                continue
            for path in sorted(base.rglob('*')):
                if not path.is_file() or '__pycache__' in path.parts or path.resolve().is_relative_to(pod_dir) or path.resolve() in allowed:
                    continue
                try:
                    raw = path.read_text(encoding='utf-8')
                except UnicodeError:
                    continue
                is_lib_py = path.suffix == '.py' and path.resolve().is_relative_to((ROOT / 'kit/lib').resolve())
                if is_lib_py:
                    if any(tok in raw for tok in ('om_pod_install.py', '-m om_pod_install', 'om_pod_install.main')):
                        cli_hits.append(str(path.relative_to(ROOT)))
                elif 'om_pod_install' in raw:
                    cli_hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(cli_hits, [], 'No other kit file or workflow may invoke om_pod_install as a program: ' + ', '.join(cli_hits))
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            rel = _build_verified_installed_release(root / 'rel', version='0.6.714')
            before = _snapshot_tree(home)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = om_pod_install.main(['place', json.dumps({'release_root': str(rel), 'home': str(home)})])
            out = json.loads(buf.getvalue())
            self.assertEqual((rc, out['action'], out['written']), (2, 'error', False))
            self.assertEqual(_snapshot_tree(home), before)

    def test_receipt_order_key_compares_by_schema_never_version_number(self):
        legacy = {'schema': 'pod-install/v1', 'target': {'version': '0.23.115', 'digest': 'a' * 64}}
        os_managed = {'schema': 'os-pod-install/v1', 'managed_by': 'os', 'target': {'version': '0.6.700', 'digest': 'b' * 64}}
        self.assertLess(om_pod_install.receipt_order_key(None), om_pod_install.receipt_order_key(legacy))
        self.assertLess(om_pod_install.receipt_order_key(legacy), om_pod_install.receipt_order_key(os_managed))
        with self.assertRaises(om_pod_install.PodInstallError):
            om_pod_install.receipt_order_key({'schema': 'pod-install/v99'})
        with self.assertRaises(om_pod_install.PodInstallError):
            om_pod_install.receipt_order_key({'schema': 'os-pod-install/v1', 'managed_by': 'other'})

    def test_snapshot_upgrade_and_offline_restore_standalone_023_to_06x_and_back_preserves_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            old = _place_standalone_v1(home, version='0.23.115')
            prior_receipt_bytes = old['receipt'].read_bytes()
            prior_launcher_bytes = old['launcher'].read_bytes()
            prior_link_target = os.readlink(old['claude_link'])

            cfg_file = home / '.config/pod/config.yaml'
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_v1 = 'schema: pod/v2\npreferred: antigravity/gemini-4-neon/high\n'
            cfg_file.write_text(cfg_v1, encoding='utf-8')
            job_log = home / '.local/state/pod/objectives/example/issue-494.jsonl'
            job_log.parent.mkdir(parents=True, exist_ok=True)
            job_log.write_text('{"n":0,"kind":"objective","id":"issue-494"}\n', encoding='utf-8')

            snap_dir = root / 'rollback/pod-tx1'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env, machine_lock_version='0.23.115')
            self.assertTrue(snap['present'])
            self.assertEqual(snap['receipt_schema'], 'pod-install/v1')
            self.assertEqual(snap['version'], '0.23.115')
            self.assertEqual(snap['machine_lock_version'], '0.23.115')
            self.assertEqual(snap['bundle_digest'], old['digest'])
            self.assertEqual(snap['launcher_sha256'], old['launcher_digest'])
            self.assertEqual(snap['claude_link_target'], prior_link_target)
            self.assertEqual(stat.S_IMODE(snap_dir.lstat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((snap_dir / 'snapshot.json').lstat().st_mode), 0o600)

            # Upgrade old (0.23.115) -> new (0.6.700), then simulate later user edits to settings and job logs.
            rel_new = _build_verified_installed_release(root / 'os-rel-new', version='0.6.700')
            upg = om_pod_install.place(rel_new, home=home, env=env)
            self.assertEqual(upg['action'], 'upgraded')
            self.assertEqual(upg['version'], '0.6.700')
            cfg_v2 = cfg_v1 + 'merge_authorization: coordinator\n'
            cfg_file.write_text(cfg_v2, encoding='utf-8')
            job_v2 = job_log.read_text(encoding='utf-8') + '{"n":1,"kind":"fact","fact":"note","text":"later work"}\n'
            job_log.write_text(job_v2, encoding='utf-8')

            # Delete candidate release tree completely so offline restore cannot rely on it.
            shutil.rmtree(rel_new)
            restored = om_pod_install.restore_prior(
                snap_dir, home=home, env=env,
                expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={upg['bundle_digest']},
                allowed_current_launchers={upg['launcher_digest']},
            )
            self.assertEqual(restored['action'], 'restored')
            self.assertEqual(restored['version'], '0.23.115')
            self.assertEqual(restored['receipt_schema'], 'pod-install/v1')
            self.assertEqual(old['receipt'].read_bytes(), prior_receipt_bytes)
            self.assertEqual(old['launcher'].read_bytes(), prior_launcher_bytes)
            self.assertEqual(os.readlink(old['claude_link']), prior_link_target)
            self.assertEqual(cfg_file.read_text(encoding='utf-8'), cfg_v2)
            self.assertEqual(job_log.read_text(encoding='utf-8'), job_v2)

            ver = subprocess.run([str(old['launcher']), '--version'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual((ver.returncode, ver.stdout.strip()), (0, '0.23.115'), ver.stderr)

            # Repeated recovery is idempotent and leaves every byte untouched.
            before_repeat = _snapshot_tree(home)
            repeat = om_pod_install.restore_prior(
                snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'],
            )
            self.assertEqual(repeat['action'], 'already_restored')
            self.assertEqual(_snapshot_tree(home), before_repeat)

            # Forward again: old -> new -> old -> new.
            rel_again = _build_verified_installed_release(root / 'os-rel-again', version='0.6.700')
            upg2 = om_pod_install.place(rel_again, home=home, env=env)
            self.assertEqual(upg2['action'], 'upgraded')
            self.assertEqual(upg2['version'], '0.6.700')
            self.assertEqual(cfg_file.read_text(encoding='utf-8'), cfg_v2)
            self.assertEqual(job_log.read_text(encoding='utf-8'), job_v2)

    def test_snapshot_and_restore_absent_prior_removes_only_owned_files_and_keeps_user_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            snap_dir = root / 'rollback/pod-empty'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
            self.assertFalse(snap['present'])

            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.701')
            res = om_pod_install.place(rel, home=home, env=env)
            self.assertEqual(res['action'], 'installed')
            cfg_file = home / '.config/pod/config.yaml'
            cfg_before = cfg_file.read_text(encoding='utf-8')
            job_log = home / '.local/state/pod/objectives/example/job-1.jsonl'
            job_log.parent.mkdir(parents=True, exist_ok=True)
            job_log.write_text('{"n":0}\n', encoding='utf-8')

            restored = om_pod_install.restore_prior(
                snap_dir, home=home, env=env,
                expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={res['bundle_digest']},
                allowed_current_launchers={res['launcher_digest']},
            )
            self.assertEqual(restored['action'], 'restored')
            for rel_path in ('.agents/skills/pod', '.claude/skills/pod', '.local/bin/pod', '.local/share/pod/install.json'):
                self.assertFalse((home / rel_path).exists() or (home / rel_path).is_symlink(), rel_path)
            self.assertEqual(cfg_file.read_text(encoding='utf-8'), cfg_before)
            self.assertEqual(job_log.read_text(encoding='utf-8'), '{"n":0}\n')
            again = om_pod_install.restore_prior(snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'])
            self.assertEqual(again['action'], 'already_restored')

    def test_restore_interrupt_every_write_point_and_prior_receipt_only_written_last(self):
        points = (
            'before_installing_receipt', 'after_installing_receipt', 'after_bundle_swap',
            'after_link_write', 'after_launcher_write', 'before_final_receipt',
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.702')
            for point in points:
                home = root / f'h-{point}'
                home.mkdir()
                env = _scrubbed_env(home)
                old = _place_standalone_v1(home, version='0.23.115')
                prior_receipt = old['receipt'].read_bytes()
                snap_dir = root / f'snap-{point}'
                snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
                upg = om_pod_install.place(rel, home=home, env=env)

                def _trip(step, stop_at=point):
                    if step == stop_at:
                        raise _InterruptStop(step)

                with self.assertRaises(_InterruptStop):
                    om_pod_install.restore_prior(
                        snap_dir, home=home, env=env,
                        expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                        allowed_current_digests={upg['bundle_digest']},
                        allowed_current_launchers={upg['launcher_digest']},
                        interrupt_hook=_trip,
                    )
                # Prior receipt must NEVER be restored before the complete matching installation is written.
                self.assertNotEqual(old['receipt'].read_bytes(), prior_receipt, point)
                if point == 'before_final_receipt':
                    self.assertEqual(om_pod_install.read_receipt(old['receipt'])['status'], 'installing')
                    self.assertEqual(om_pod_install._optional_digest(old['canonical']), old['digest'])
                    self.assertEqual(old['launcher'].read_bytes(), (snap_dir / 'launcher').read_bytes())

                # Resuming restore_prior completes cleanly and restores exact prior receipt.
                resumed = om_pod_install.restore_prior(
                    snap_dir, home=home, env=env,
                    expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                    allowed_current_digests={upg['bundle_digest']},
                    allowed_current_launchers={upg['launcher_digest']},
                )
                self.assertEqual(resumed['action'], 'restored', point)
                self.assertEqual(old['receipt'].read_bytes(), prior_receipt, point)

            # Verification failure before final receipt aborts without restoring prior receipt.
            h_fail = root / 'h-fail'
            h_fail.mkdir()
            env_f = _scrubbed_env(h_fail)
            old_f = _place_standalone_v1(h_fail, version='0.23.115')
            prior_f = old_f['receipt'].read_bytes()
            snap_f = om_pod_install.snapshot_prior(root / 'snap-fail', home=h_fail, env=env_f)
            upg_f = om_pod_install.place(rel, home=h_fail, env=env_f)
            with patch.object(om_pod_install, '_artifacts_match', return_value=False):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'verification failed'):
                    om_pod_install.restore_prior(
                        root / 'snap-fail', home=h_fail, env=env_f,
                        allowed_current_digests={upg_f['bundle_digest']},
                        allowed_current_launchers={upg_f['launcher_digest']},
                    )
            self.assertNotEqual(old_f['receipt'].read_bytes(), prior_f)
            self.assertEqual(om_pod_install.read_receipt(old_f['receipt'])['status'], 'installing')

    def test_later_edits_tampered_snapshot_and_root_solo_group_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.703')

            # 1. Later edits to bundle, launcher, link, or receipt refuse without mutating home.
            for kind in ('bundle', 'launcher', 'link', 'receipt'):
                home = root / f'edit-{kind}'
                home.mkdir()
                env = _scrubbed_env(home)
                _place_standalone_v1(home, version='0.23.115')
                snap_dir = root / f'snap-{kind}'
                snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
                upg = om_pod_install.place(rel, home=home, env=env)
                if kind == 'bundle':
                    (home / '.agents/skills/pod/SKILL.md').write_bytes(b'# owner later edit\n')
                elif kind == 'launcher':
                    (home / '.local/bin/pod').write_bytes(b'#!/bin/sh\necho custom\n')
                elif kind == 'link':
                    (home / '.claude/skills/pod').unlink()
                    (home / '.claude/skills/pod').symlink_to(root, target_is_directory=True)
                elif kind == 'receipt':
                    rec = json.loads((home / '.local/share/pod/install.json').read_text(encoding='utf-8'))
                    rec['target']['digest'] = '9' * 64
                    (home / '.local/share/pod/install.json').write_text(json.dumps(rec), encoding='utf-8')
                before = _snapshot_tree(home)
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Later edit'):
                    om_pod_install.restore_prior(
                        snap_dir, home=home, env=env,
                        expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                        allowed_current_digests={upg['bundle_digest']},
                        allowed_current_launchers={upg['launcher_digest']},
                    )
                self.assertEqual(_snapshot_tree(home), before, kind)

            # 2. Tampered snapshot, extra entry, world-readable mode, or root restore are refused.
            h_bad = root / 'h-bad'
            h_bad.mkdir()
            env_b = _scrubbed_env(h_bad)
            _place_standalone_v1(h_bad, version='0.23.115')
            snap_bad = root / 'snap-bad'
            snap = om_pod_install.snapshot_prior(snap_bad, home=h_bad, env=env_b)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'manifest digest'):
                om_pod_install.verify_snapshot(snap_bad, expected_manifest_sha256='0' * 64)
            (snap_bad / 'extra.txt').write_text('smuggled\n', encoding='utf-8')
            os.chmod(snap_bad / 'extra.txt', 0o600)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'unexpected'):
                om_pod_install.verify_snapshot(snap_bad)
            (snap_bad / 'extra.txt').unlink()
            os.chmod(snap_bad, 0o755)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Unsafe'):
                om_pod_install.verify_snapshot(snap_bad)
            os.chmod(snap_bad, 0o700)
            with patch.object(os, 'geteuid', return_value=0):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'owner, never as root'):
                    om_pod_install.restore_prior(snap_bad, home=h_bad, env=env_b)

            # 3. Root snapshot enforces solo owner group for 0750/0640 and refuses shared groups.
            solo_uid, solo_gid = 1000, os.getgid()
            solo_pw = SimpleNamespace(pw_name='owner1', pw_uid=solo_uid, pw_gid=solo_gid)
            other_pw = SimpleNamespace(pw_name='other', pw_uid=solo_uid + 1, pw_gid=solo_gid + 777)
            shared_pw = SimpleNamespace(pw_name='other', pw_uid=solo_uid + 1, pw_gid=solo_gid)
            solo_gr = SimpleNamespace(gr_name='owner1', gr_gid=solo_gid, gr_mem=[])
            shared_gr = SimpleNamespace(gr_name='owner1', gr_gid=solo_gid, gr_mem=['other'])

            chown_calls = []
            snap_root = root / 'snap-root'
            with (patch.object(os, 'geteuid', return_value=0),
                  patch.object(os, 'chown', side_effect=lambda p, u, g: chown_calls.append((pathlib.Path(p), u, g))),
                  patch.object(om_pod_install.pwd, 'getpwuid', return_value=solo_pw),
                  patch.object(om_pod_install.pwd, 'getpwall', return_value=[solo_pw, other_pw]),
                  patch.object(om_pod_install.grp, 'getgrgid', return_value=solo_gr)):
                om_pod_install.snapshot_prior(snap_root, home=h_bad, env=env_b, owner_uid=solo_uid, owner_gid=solo_gid)
            self.assertTrue(chown_calls and all(u == 0 and g == solo_gid for _, u, g in chown_calls))
            self.assertEqual(stat.S_IMODE(snap_root.lstat().st_mode), 0o750)
            self.assertEqual(stat.S_IMODE((snap_root / 'snapshot.json').lstat().st_mode), 0o640)

            with (patch.object(om_pod_install.pwd, 'getpwuid', return_value=solo_pw),
                  patch.object(om_pod_install.pwd, 'getpwall', return_value=[solo_pw, other_pw]),
                  patch.object(om_pod_install.grp, 'getgrgid', return_value=solo_gr)):
                verified = om_pod_install.verify_snapshot(snap_root, expected_owner_uid=solo_uid)
                self.assertTrue(verified['meta']['present'])

            # Shared via gr_mem -> refused on both snapshot_prior and verify_snapshot.
            with (patch.object(os, 'geteuid', return_value=0),
                  patch.object(om_pod_install.pwd, 'getpwuid', return_value=solo_pw),
                  patch.object(om_pod_install.pwd, 'getpwall', return_value=[solo_pw, other_pw]),
                  patch.object(om_pod_install.grp, 'getgrgid', return_value=shared_gr)):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'not solo owner group'):
                    om_pod_install.snapshot_prior(root / 'snap-shared-1', home=h_bad, env=env_b, owner_uid=solo_uid, owner_gid=solo_gid)
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'not solo owner group'):
                    om_pod_install.verify_snapshot(snap_root, expected_owner_uid=solo_uid)

            # Shared via another user's primary pw_gid -> refused too.
            with (patch.object(os, 'geteuid', return_value=0),
                  patch.object(om_pod_install.pwd, 'getpwuid', return_value=solo_pw),
                  patch.object(om_pod_install.pwd, 'getpwall', return_value=[solo_pw, shared_pw]),
                  patch.object(om_pod_install.grp, 'getgrgid', return_value=solo_gr)):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'not solo owner group'):
                    om_pod_install.snapshot_prior(root / 'snap-shared-2', home=h_bad, env=env_b, owner_uid=solo_uid, owner_gid=solo_gid)

            # Empty group that owner does NOT belong to (a1.4) -> refused on both snapshot_prior and verify_snapshot.
            foreign_pw = SimpleNamespace(pw_name='owner1', pw_uid=solo_uid, pw_gid=solo_gid + 888)
            with (patch.object(os, 'geteuid', return_value=0),
                  patch.object(om_pod_install.pwd, 'getpwuid', return_value=foreign_pw),
                  patch.object(om_pod_install.pwd, 'getpwall', return_value=[foreign_pw, other_pw]),
                  patch.object(om_pod_install.grp, 'getgrgid', return_value=solo_gr)):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'not solo owner group'):
                    om_pod_install.snapshot_prior(root / 'snap-nonmember', home=h_bad, env=env_b, owner_uid=solo_uid, owner_gid=solo_gid)
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'not solo owner group'):
                    om_pod_install.verify_snapshot(snap_root, expected_owner_uid=solo_uid)

            # Relative path, symlink ancestor, setuid bit, and non-executable launcher checks (a1.6, a1.7).
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'invalid, redirected'):
                om_pod_install.snapshot_prior(pathlib.Path('relative-snap'), home=h_bad, env=env_b)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Unsafe prior Pod snapshot path'):
                om_pod_install.verify_snapshot(pathlib.Path('relative-snap'))
            link_parent = root / 'snap-parent-link'
            link_parent.symlink_to(root, target_is_directory=True)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'invalid, redirected'):
                om_pod_install.snapshot_prior(link_parent / 'snap-via-link', home=h_bad, env=env_b)
            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Unsafe prior Pod snapshot path'):
                om_pod_install.verify_snapshot(link_parent / 'snap-bad')
            os.chmod(snap_bad / 'launcher', 0o4600)
            try:
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Unsafe'):
                    om_pod_install.verify_snapshot(snap_bad)
            finally:
                os.chmod(snap_bad / 'launcher', 0o600)
            paths_bad = om_pod_install.resolve_paths(h_bad, env=env_b)
            self.assertTrue(om_pod_install._artifacts_match(
                paths_bad, snap['bundle_digest'], snap['claude_link_target'], snap['launcher_sha256']))
            os.chmod(paths_bad['launcher'], 0o644)
            self.assertFalse(om_pod_install._artifacts_match(
                paths_bad, snap['bundle_digest'], snap['claude_link_target'], snap['launcher_sha256']))
            os.chmod(paths_bad['launcher'], 0o755)

    def test_restore_defers_on_busy_pod_caller_without_mutating_or_killing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            _place_standalone_v1(home, version='0.23.115')
            snap_dir = root / 'snap-busy'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.704')
            upg = om_pod_install.place(rel, home=home, env=env)
            before = _snapshot_tree(home)

            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c',
                 'import os, sys; sys.path.insert(0, os.environ["IMPORT_PARENT"]); import pod; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=root, env=_scrubbed_env(home, {'IMPORT_PARENT': str(home / '.agents/skills')}),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                with self.assertRaises(om_pod_install.PodInstallDeferred):
                    om_pod_install.restore_prior(
                        snap_dir, home=home, env=env,
                        expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                        allowed_current_digests={upg['bundle_digest']},
                        allowed_current_launchers={upg['launcher_digest']},
                    )
                self.assertIsNone(holder.poll(), 'restore_prior must never terminate or signal an active Pod caller')
                self.assertEqual(_snapshot_tree(home), before)
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            restored = om_pod_install.restore_prior(
                snap_dir, home=home, env=env,
                expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={upg['bundle_digest']},
                allowed_current_launchers={upg['launcher_digest']},
            )
            self.assertEqual(restored['action'], 'restored')
            self.assertEqual(restored['version'], '0.23.115')

    def test_absent_prior_restore_interrupt_every_point_keeps_receipt_until_all_removed(self):
        points = (
            'before_installing_receipt', 'after_installing_receipt', 'after_bundle_swap',
            'after_link_write', 'after_launcher_write', 'before_final_receipt',
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.705')
            for point in points:
                home = root / f'abs-{point}'
                home.mkdir()
                env = _scrubbed_env(home)
                snap_dir = root / f'snap-abs-{point}'
                snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
                placed = om_pod_install.place(rel, home=home, env=env)
                cfg = home / '.config/pod/config.yaml'
                cfg_before = cfg.read_text(encoding='utf-8')
                paths = om_pod_install.resolve_paths(home, env=env)

                def _trip(step, stop_at=point):
                    if step == stop_at:
                        raise _InterruptStop(step)

                with self.assertRaises(_InterruptStop):
                    om_pod_install.restore_prior(
                        snap_dir, home=home, env=env,
                        expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                        allowed_current_digests={placed['bundle_digest']},
                        allowed_current_launchers={placed['launcher_digest']},
                        interrupt_hook=_trip,
                    )
                self.assertTrue(paths['receipt'].exists(), point)
                if point != 'before_installing_receipt':
                    rec = om_pod_install.read_receipt(paths['receipt'])
                    self.assertEqual(rec['status'], 'installing', point)
                    self.assertTrue(rec.get('restoring'), point)
                if point == 'after_bundle_swap':
                    self.assertFalse(paths['canonical'].exists() or paths['canonical'].is_symlink())
                if point == 'before_final_receipt':
                    for key in ('canonical', 'claude_link', 'launcher'):
                        self.assertFalse(paths[key].exists() or paths[key].is_symlink(), key)

                resumed = om_pod_install.restore_prior(
                    snap_dir, home=home, env=env,
                    expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                    allowed_current_digests={placed['bundle_digest']},
                    allowed_current_launchers={placed['launcher_digest']},
                )
                self.assertEqual(resumed['action'], 'restored', point)
                for key in ('canonical', 'claude_link', 'launcher', 'receipt'):
                    self.assertFalse(paths[key].exists() or paths[key].is_symlink(), (point, key))
                self.assertEqual(cfg.read_text(encoding='utf-8'), cfg_before, point)

            # Removal verification failure must leave the installing receipt intact.
            h_vfail = root / 'abs-vfail'
            h_vfail.mkdir()
            env_v = _scrubbed_env(h_vfail)
            snap_v = om_pod_install.snapshot_prior(root / 'snap-abs-vfail', home=h_vfail, env=env_v)
            placed_v = om_pod_install.place(rel, home=h_vfail, env=env_v)
            paths_v = om_pod_install.resolve_paths(h_vfail, env=env_v)

            def _recreate_launcher(step):
                if step == 'after_launcher_write':
                    paths_v['launcher'].write_bytes(b'#!/bin/sh\necho leftover\n')

            with self.assertRaisesRegex(om_pod_install.PodInstallError, 'removal verification failed'):
                om_pod_install.restore_prior(
                    root / 'snap-abs-vfail', home=h_vfail, env=env_v,
                    expected_manifest_sha256=snap_v['snapshot_manifest_sha256'],
                    allowed_current_digests={placed_v['bundle_digest']},
                    allowed_current_launchers={placed_v['launcher_digest']},
                    interrupt_hook=_recreate_launcher,
                )
            self.assertEqual(om_pod_install.read_receipt(paths_v['receipt'])['status'], 'installing')

    def test_interrupted_restore_then_forward_place_never_creates_absent_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.706')

            # Case 1: present prior (standalone -> OS -> interrupted restore -> forward place), config intentionally absent.
            h1 = root / 'h-present'
            h1.mkdir()
            env1 = _scrubbed_env(h1)
            _place_standalone_v1(h1, version='0.23.115')
            snap1 = om_pod_install.snapshot_prior(root / 'snap1', home=h1, env=env1)
            upg1 = om_pod_install.place(rel, home=h1, env=env1)
            cfg1 = h1 / '.config/pod/config.yaml'
            self.assertFalse(cfg1.exists())
            with self.assertRaises(_InterruptStop):
                om_pod_install.restore_prior(
                    root / 'snap1', home=h1, env=env1,
                    expected_manifest_sha256=snap1['snapshot_manifest_sha256'],
                    allowed_current_digests={upg1['bundle_digest']},
                    allowed_current_launchers={upg1['launcher_digest']},
                    interrupt_hook=lambda s: (_ for _ in ()).throw(_InterruptStop(s)) if s == 'after_installing_receipt' else None,
                )
            rec1 = om_pod_install.read_receipt(h1 / '.local/share/pod/install.json')
            self.assertTrue(rec1.get('restoring'))
            self.assertIsNotNone(rec1.get('previous'))
            repaired1 = om_pod_install.place(rel, home=h1, env=env1)
            self.assertEqual(repaired1['preferences'], 'absent')
            self.assertFalse(cfg1.exists())

            # Case 2: absent prior -> OS -> user deletes config.yaml -> interrupted restore -> interrupted place -> place.
            h2 = root / 'h-absent'
            h2.mkdir()
            env2 = _scrubbed_env(h2)
            snap2 = om_pod_install.snapshot_prior(root / 'snap2', home=h2, env=env2)
            placed2 = om_pod_install.place(rel, home=h2, env=env2)
            cfg2 = h2 / '.config/pod/config.yaml'
            cfg2.unlink()
            with self.assertRaises(_InterruptStop):
                om_pod_install.restore_prior(
                    root / 'snap2', home=h2, env=env2,
                    expected_manifest_sha256=snap2['snapshot_manifest_sha256'],
                    allowed_current_digests={placed2['bundle_digest']},
                    allowed_current_launchers={placed2['launcher_digest']},
                    interrupt_hook=lambda s: (_ for _ in ()).throw(_InterruptStop(s)) if s == 'after_installing_receipt' else None,
                )
            with self.assertRaises(_InterruptStop):
                om_pod_install.place(
                    rel, home=h2, env=env2,
                    interrupt_hook=lambda s: (_ for _ in ()).throw(_InterruptStop(s)) if s == 'after_installing_receipt' else None,
                )
            repaired2 = om_pod_install.place(rel, home=h2, env=env2)
            self.assertEqual(repaired2['preferences'], 'absent')
            self.assertFalse(cfg2.exists())

    def test_snapshot_prior_refuses_concurrent_receipt_or_link_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            old = _place_standalone_v1(home, version='0.23.115')

            # Concurrent receipt change during bundle walk must abort snapshot cleanly.
            orig_walk = om_pod_install._walk_pod_tree

            def _walk_mutating_receipt(*args, **kwargs):
                res = orig_walk(*args, **kwargs)
                doc = json.loads(old['receipt'].read_text(encoding='utf-8'))
                doc['updated_at'] = '2026-01-01T00:00:00Z'
                old['receipt'].write_text(json.dumps(doc, sort_keys=True) + '\n', encoding='utf-8')
                return res

            snap_r = root / 'snap-race-receipt'
            with patch.object(om_pod_install, '_walk_pod_tree', side_effect=_walk_mutating_receipt):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'changed during snapshot'):
                    om_pod_install.snapshot_prior(snap_r, home=home, env=env)
            self.assertFalse(snap_r.exists())

            # Concurrent claude_link rewrite after link read (during launcher read) must abort snapshot cleanly.
            orig_read = om_pod_install._read_regular_nofollow
            mutated = {'done': False}

            def _read_mutating_link(path, *args, **kwargs):
                data = orig_read(path, *args, **kwargs)
                if path == old['launcher'] and not mutated['done']:
                    mutated['done'] = True
                    old['claude_link'].unlink()
                    old['claude_link'].symlink_to(root / 'elsewhere', target_is_directory=True)
                return data

            snap_l = root / 'snap-race-link'
            with patch.object(om_pod_install, '_read_regular_nofollow', side_effect=_read_mutating_link):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'changed during snapshot'):
                    om_pod_install.snapshot_prior(snap_l, home=home, env=env)
            self.assertFalse(snap_l.exists())

    def test_snapshot_and_restore_os_managed_v1_to_v1_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            rel_a = _build_verified_installed_release(
                root / 'os-rel-a', version='0.6.707', commit='a' * 40, tree='b' * 40,
                manifest_digest='c' * 64, pod_edits={'VERSION': b'0.6.707\n'},
            )
            rel_b = _build_verified_installed_release(
                root / 'os-rel-b', version='0.6.708', commit='d' * 40, tree='e' * 40,
                manifest_digest='f' * 64, pod_edits={'VERSION': b'0.6.708\n'},
            )
            placed_a = om_pod_install.place(rel_a, home=home, env=env)
            paths = om_pod_install.resolve_paths(home, env=env)
            prior_receipt = paths['receipt'].read_bytes()
            snap_dir = root / 'snap-os-a'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env, machine_lock_version='0.6.707')
            self.assertEqual(snap['receipt_schema'], 'os-pod-install/v1')
            self.assertEqual(snap['os_release']['version'], '0.6.707')

            placed_b = om_pod_install.place(rel_b, home=home, env=env)
            self.assertEqual(placed_b['action'], 'upgraded')
            shutil.rmtree(rel_b)

            restored = om_pod_install.restore_prior(
                snap_dir, home=home, env=env,
                expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={placed_b['bundle_digest']},
                allowed_current_launchers={placed_b['launcher_digest']},
            )
            self.assertEqual(restored['action'], 'restored')
            self.assertEqual(restored['version'], '0.6.707')
            self.assertEqual(restored['receipt_schema'], 'os-pod-install/v1')
            self.assertEqual(paths['receipt'].read_bytes(), prior_receipt)
            self.assertEqual(om_pod_install._optional_digest(paths['canonical']), placed_a['bundle_digest'])
            ver = subprocess.run([str(paths['launcher']), '--version'], cwd=home, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual((ver.returncode, ver.stdout.strip()), (0, '0.6.707'), ver.stderr)


class PodAttemptAndAsOwnerA1bTests(unittest.TestCase):
    """#494 PR A1b: attempt identity, under-lock superseded guard, structured deferral, and root as_owner handshake."""

    def test_attempt_identity_and_under_lock_superseded_guard_zero_writes(self):
        aid1, aid2 = om_pod_install.new_attempt_id(), om_pod_install.new_attempt_id()
        self.assertEqual(len(aid1), 32)
        self.assertNotEqual(aid1, aid2)
        for bad in (
            {'transaction_id': 'bad/tx', 'attempt_id': aid1, 'phase': 'place'},
            {'transaction_id': 'tx-1', 'attempt_id': 'short', 'phase': 'place'},
            {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'restore'},
            {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place', 'expected_receipt_sha256': 'not-hex'},
            {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place', 'expected_receipt_schema': 'bogus/v1'},
            {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place', 'current_release_root': 'relative/path'},
        ):
            with self.assertRaises(om_pod_install.PodInstallError):
                om_pod_install._validate_attempt(bad, 'place')

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            old = _place_standalone_v1(home, version='0.23.115')
            snap_dir = root / 'snap-old'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
            rel_old = _build_verified_installed_release(root / 'releases/0.6.709', version='0.6.709', commit='1' * 40, tree='2' * 40, manifest_digest='3' * 64)
            rel_new = _build_verified_installed_release(root / 'releases/0.6.710', version='0.6.710', commit='4' * 40, tree='5' * 40, manifest_digest='6' * 64)
            current_link = root / 'CURRENT'
            current_link.symlink_to(rel_old, target_is_directory=True)
            v_new = om_pod_install.verify_release_source(rel_new)

            # 1. Late place retry sees CURRENT already returned to 0.6.709 -> superseded, zero Pod artifact writes.
            lock_names = {'.local/share/pod/.install.lock', '.local/share/pod/.runtime.lock'}
            non_lock = lambda tree: [row for row in tree if row[0] not in lock_names]
            before = non_lock(_snapshot_tree(home))
            att_os = {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place',
                      'expected_os_release': v_new['os_release'], 'current_release_root': str(current_link)}
            res_os = om_pod_install.place(rel_new, home=home, env=env, attempt=att_os)
            self.assertEqual((res_os['action'], res_os['written'], res_os['attempt_id']), ('superseded', False, aid1))
            self.assertEqual(non_lock(_snapshot_tree(home)), before)

            # 2. Receipt sha256 or schema mismatch -> superseded, zero writes.
            att_sha = {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place', 'expected_receipt_sha256': '0' * 64}
            res_sha = om_pod_install.place(rel_new, home=home, env=env, attempt=att_sha)
            self.assertEqual((res_sha['action'], res_sha['written']), ('superseded', False))
            att_sch = {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place', 'expected_receipt_schema': 'os-pod-install/v1'}
            res_sch = om_pod_install.place(rel_new, home=home, env=env, attempt=att_sch)
            self.assertEqual((res_sch['action'], res_sch['written']), ('superseded', False))
            self.assertEqual(non_lock(_snapshot_tree(home)), before)

            # 3. Matching attempt succeeds, then stale retry of attempt 1 returns superseded (never 'current').
            current_link.unlink()
            current_link.symlink_to(rel_new, target_is_directory=True)
            att_ok = {'transaction_id': 'tx-1', 'attempt_id': aid1, 'phase': 'place',
                      'expected_os_release': v_new['os_release'], 'current_release_root': str(current_link),
                      'expected_receipt_sha256': snap['receipt_sha256'], 'expected_receipt_schema': 'pod-install/v1'}
            placed = om_pod_install.place(rel_new, home=home, env=env, attempt=att_ok)
            self.assertEqual(placed['action'], 'upgraded')
            after_place = _snapshot_tree(home)
            stale = om_pod_install.place(rel_new, home=home, env=env, attempt=att_ok, guard_check=lambda _a: 'tx-1 moved to attempt 2')
            self.assertEqual((stale['action'], stale['written']), ('superseded', False))
            self.assertEqual(_snapshot_tree(home), after_place)

            # 4. Superseded restore retry even after Pod moved to a third release returns superseded (not Later edit).
            rel_third = _build_verified_installed_release(
                root / 'releases/0.6.711', version='0.6.711', commit='7' * 40, tree='8' * 40,
                manifest_digest='9' * 64, pod_edits={'VERSION': b'0.6.711\n'},
            )
            om_pod_install.place(rel_third, home=home, env=env)
            after_third = _snapshot_tree(home)
            att_res = {'transaction_id': 'tx-1', 'attempt_id': aid2, 'phase': 'restore'}
            sup_res = om_pod_install.restore_prior(
                snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={placed['bundle_digest']}, allowed_current_launchers={placed['launcher_digest']},
                attempt=att_res, guard_check=lambda _a: 'tx-2 superseded tx-1 restore',
            )
            self.assertEqual((sup_res['action'], sup_res['written'], sup_res['phase']), ('superseded', False, 'restore'))
            self.assertEqual(_snapshot_tree(home), after_third)

    def test_structured_busy_deferral_place_and_restore_never_kill_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            _place_standalone_v1(home, version='0.23.115')
            snap_dir = root / 'snap-busy'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.712')

            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=home / '.agents/skills/pod', env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                with self.assertRaises(om_pod_install.PodInstallDeferred) as place_ctx:
                    om_pod_install.place(rel, home=home, env=env, next_try='lane-retry-hook')
                d1 = place_ctx.exception.to_dict()
                self.assertEqual((d1['action'], d1['state'], d1['written'], d1['next_try']), ('deferred', 'Pod not placed yet', False, 'lane-retry-hook'))
                self.assertEqual((d1['blocker']['kind'], d1['blocker']['pid']), ('process', holder.pid))
                self.assertIsNone(holder.poll())
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            upg = om_pod_install.place(rel, home=home, env=env)
            paths = om_pod_install.resolve_paths(home, env=env)
            rt_fd = os.open(paths['runtime_lock'], os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(rt_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(om_pod_install.PodInstallDeferred) as res_ctx:
                    om_pod_install.restore_prior(
                        snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                        allowed_current_digests={upg['bundle_digest']}, allowed_current_launchers={upg['launcher_digest']},
                        next_try='return-retry-trigger',
                    )
                d2 = res_ctx.exception.to_dict()
                self.assertEqual((d2['action'], d2['state'], d2['written'], d2['next_try']), ('deferred', 'OS is back, Pod not yet', False, 'return-retry-trigger'))
                self.assertEqual((d2['blocker']['kind'], d2['blocker']['name']), ('lock', '.runtime.lock'))
            finally:
                os.close(rt_fd)

    def test_as_owner_pipe_handshake_place_restore_busy_superseded_and_root_wrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            old = _place_standalone_v1(home, version='0.23.115')
            snap_dir = root / 'snap-owner'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
            rel = _build_verified_installed_release(root / 'os-rel', version='0.6.713')
            paths = om_pod_install.resolve_paths(home, env=env)

            # 1. place_as_owner runs full subprocess + two-pipe handshake and holds both locks during guard_check.
            lock_observed = []

            def _verify_locks_held(att):
                for key in ('install_lock', 'runtime_lock'):
                    fd = os.open(paths[key], os.O_RDWR)
                    try:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lock_observed.append(key)
                    finally:
                        os.close(fd)
                return None

            att_p = {'transaction_id': 'tx-pipe', 'attempt_id': om_pod_install.new_attempt_id(), 'phase': 'place'}
            placed = om_pod_install.place_as_owner(rel, home=home, env=env, attempt=att_p, guard_check=_verify_locks_held)
            self.assertEqual(placed['action'], 'upgraded')
            self.assertEqual(lock_observed, ['install_lock', 'runtime_lock'])

            # 2. restore_as_owner with live host Pod-dir process defers via parent host /proc scan ('OS is back, Pod not yet').
            before_busy = _snapshot_tree(home)
            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=home / '.agents/skills/pod', env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                att_r = {'transaction_id': 'tx-pipe', 'attempt_id': om_pod_install.new_attempt_id(), 'phase': 'restore'}
                with self.assertRaises(om_pod_install.PodInstallDeferred) as ctx:
                    om_pod_install.restore_as_owner(
                        snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                        allowed_current_digests={placed['bundle_digest']}, allowed_current_launchers={placed['launcher_digest']},
                        attempt=att_r, next_try='host-return-retry',
                    )
                self.assertEqual((ctx.exception.state, ctx.exception.blocker['kind'], ctx.exception.blocker['pid'], ctx.exception.next_try),
                                 ('OS is back, Pod not yet', 'process', holder.pid, 'host-return-retry'))
                self.assertIsNone(holder.poll())
                self.assertEqual(_snapshot_tree(home), before_busy)
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            # 3. Superseded guard_check in parent aborts restore_as_owner with zero writes.
            att_sup = {'transaction_id': 'tx-pipe', 'attempt_id': om_pod_install.new_attempt_id(), 'phase': 'restore'}
            sup = om_pod_install.restore_as_owner(
                snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={placed['bundle_digest']}, allowed_current_launchers={placed['launcher_digest']},
                attempt=att_sup, guard_check=lambda _a: 'superseded in lane record',
            )
            self.assertEqual((sup['action'], sup['written']), ('superseded', False))
            self.assertEqual(_snapshot_tree(home), before_busy)

            # 4. Live restore_as_owner succeeds cleanly after caller exited.
            att_r2 = {'transaction_id': 'tx-pipe', 'attempt_id': om_pod_install.new_attempt_id(), 'phase': 'restore'}
            restored = om_pod_install.restore_as_owner(
                snap_dir, home=home, env=env, expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                allowed_current_digests={placed['bundle_digest']}, allowed_current_launchers={placed['launcher_digest']},
                attempt=att_r2,
            )
            self.assertEqual((restored['action'], restored['version']), ('restored', '0.23.115'))
            self.assertEqual(old['receipt'].read_bytes(), (snap_dir / 'receipt.json').read_bytes())

            # 5. Root invocation wraps CLI through om_core.as_owner (unshare + setpriv --no-new-privs).
            seen_cmd = []

            def _capture_popen(cmd, *args, **kwargs):
                seen_cmd.extend(cmd)
                raise OSError('stop-before-exec')

            with (patch.object(os, 'geteuid', return_value=0),
                  patch.object(om_pod_install.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(subprocess, 'Popen', side_effect=_capture_popen)):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'Failed to launch'):
                    om_pod_install.place_as_owner(rel, home=home, env=env, attempt=att_p)
            self.assertEqual(seen_cmd[0], '/usr/bin/unshare')
            self.assertIn('--mount-proc', seen_cmd)
            self.assertIn('/usr/bin/setpriv', seen_cmd)
            self.assertIn('--no-new-privs', seen_cmd)
            self.assertEqual(seen_cmd[-4], 'place')
            self.assertTrue(seen_cmd[-2].isdigit() and seen_cmd[-1].isdigit())

            # 6. CLI and as_owner wrappers reject missing attempt, bad JSON, unknown keys, disallowed env, bad paths, unpaired fds.
            with self.assertRaises(om_pod_install.PodInstallError):
                om_pod_install.place_as_owner(rel, home=home, env=env)
            for bad_argv in (
                ['place'],
                ['place', '{bad'],
                ['place', json.dumps({'release_root': str(rel)})],
                ['restore', json.dumps({'snapshot_dir': str(snap_dir)})],
                ['place', json.dumps({'release_root': str(rel), 'attempt': att_p, 'unknown': 1})],
                ['place', json.dumps({'release_root': str(rel), 'attempt': att_p, 'env': {'PATH': '/tmp'}})],
                ['place', json.dumps({'release_root': str(rel), 'attempt': att_p, 'home': 123})],
                ['place', json.dumps({'release_root': str(rel), 'attempt': att_p}), '3'],
                ['place', json.dumps({'release_root': str(rel), 'attempt': att_p}), '2', '3'],
                ['place', json.dumps({'release_root': str(rel), 'attempt': att_p}), 'x', '4'],
            ):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = om_pod_install.main(bad_argv)
                self.assertEqual(rc, 2, bad_argv)
                self.assertEqual(json.loads(buf.getvalue())['action'], 'error')

    def test_a2_advisories_oserror_wrapped_as_pod_install_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            _place_standalone_v1(home, version='0.23.115')
            snap_dir = root / 'snap-oserr'
            om_pod_install.snapshot_prior(snap_dir, home=home, env=env)
            with patch.object(pathlib.Path, 'iterdir', side_effect=PermissionError('denied')):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'unreadable'):
                    om_pod_install.verify_snapshot(snap_dir)
            with patch.object(os, 'walk', side_effect=PermissionError('walk denied')):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'unreadable'):
                    om_pod_install.verify_snapshot(snap_dir)
            with patch.object(os, 'readlink', side_effect=PermissionError('link denied')):
                with self.assertRaisesRegex(om_pod_install.PodInstallError, 'unreadable'):
                    om_pod_install.snapshot_prior(root / 'snap-link-fail', home=home, env=env)
            self.assertFalse((root / 'snap-link-fail').exists())

    def test_519_prewrite_refusal_class_code_postwrite_downgrade_and_live_digest_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            home.mkdir()
            env = _scrubbed_env(home)
            _place_standalone_v1(home, version='0.23.115')
            rel = _build_verified_installed_release(
                root / 'rel-new', version='0.6.910', commit='a' * 40, tree='1' * 40,
                manifest_digest='2' * 64, pod_edits={'VERSION': b'0.6.910\n'},
            )
            snap_dir = root / 'snap-prior'
            snap = om_pod_install.snapshot_prior(snap_dir, home=home, env=env)

            # 1. Direct pre-write refusal raises PodInstallPrewriteRefusal with a closed code.
            att_p = {'transaction_id': '1' * 32, 'attempt_id': om_pod_install.new_attempt_id(), 'phase': 'place'}
            placed = om_pod_install.place(rel, home=home, env=env, attempt=att_p)
            self.assertEqual(placed['action'], 'upgraded')

            # live_matches_known_copy recognises full candidate and full prior, and rejects half-written state.
            self.assertEqual(
                om_pod_install.live_matches_known_copy(
                    snap_dir, home=home, env=env,
                    expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                    candidate_bundle_digest=placed['bundle_digest'],
                    candidate_launcher_digest=placed['launcher_digest'],
                ),
                'candidate',
            )
            # Half-written receipt (status='installing') must not match either copy.
            receipt_path = home / '.local/share/pod/install.json'
            orig_receipt = receipt_path.read_bytes()
            interim_doc = json.loads(orig_receipt.decode('utf-8'))
            interim_doc['status'] = 'installing'
            receipt_path.write_text(json.dumps(interim_doc), encoding='utf-8')
            self.assertIsNone(
                om_pod_install.live_matches_known_copy(
                    snap_dir, home=home, env=env,
                    expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                    candidate_bundle_digest=placed['bundle_digest'],
                    candidate_launcher_digest=placed['launcher_digest'],
                ),
            )
            receipt_path.write_bytes(orig_receipt)

            # 2. Pre-write refusal (later edit) preserves class + code both directly and across as_owner subprocess.
            (home / '.agents/skills/pod/SKILL.md').write_bytes(b'# manual owner edit\n')
            att_r = {'transaction_id': '1' * 32, 'attempt_id': om_pod_install.new_attempt_id(), 'phase': 'restore'}
            with self.assertRaises(om_pod_install.PodInstallPrewriteRefusal) as ctx_direct:
                om_pod_install.restore_prior(
                    snap_dir, home=home, env=env,
                    expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                    allowed_current_digests={placed['bundle_digest']},
                    allowed_current_launchers={placed['launcher_digest']},
                    attempt=att_r,
                )
            self.assertEqual(ctx_direct.exception.code, 'later_edit')
            self.assertIn(ctx_direct.exception.code, om_pod_install.PREWRITE_REFUSAL_CODES)

            with self.assertRaises(om_pod_install.PodInstallPrewriteRefusal) as ctx_owner:
                om_pod_install.restore_as_owner(
                    snap_dir, home=home, env=env,
                    expected_manifest_sha256=snap['snapshot_manifest_sha256'],
                    allowed_current_digests={placed['bundle_digest']},
                    allowed_current_launchers={placed['launcher_digest']},
                    attempt=att_r,
                )
            self.assertEqual(ctx_owner.exception.code, 'later_edit')

            # 3. Altered refusal sentence still raises PodInstallPrewriteRefusal via main() JSON boundary.
            buf = io.StringIO()
            path_env = {k: v for k, v in env.items() if k in om_pod_install._PATH_ENV_KEYS}
            with (patch.object(om_pod_install, 'restore_prior',
                               side_effect=om_pod_install.PodInstallPrewriteRefusal('completely different words', code='later_edit')),
                  contextlib.redirect_stdout(buf)):
                rc = om_pod_install.main(['restore', json.dumps({'snapshot_dir': str(snap_dir), 'home': str(home), 'env': path_env, 'attempt': att_r})])
            self.assertEqual(rc, 2)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload['prewrite'])
            self.assertEqual(payload['code'], 'later_edit')

            # 4. Counter-test: the EXACT same PodInstallPrewriteRefusal raised AFTER the first live write
            # (after_installing_receipt) is downgraded to plain PodInstallError (never pre-write).
            home2 = root / 'home2'
            home2.mkdir()
            env2 = _scrubbed_env(home2)
            _place_standalone_v1(home2, version='0.23.115')
            snap2_dir = root / 'snap-prior-2'
            snap2 = om_pod_install.snapshot_prior(snap2_dir, home=home2, env=env2)
            self.assertEqual(
                om_pod_install.live_matches_known_copy(
                    snap2_dir, home=home2, env=env2,
                    expected_manifest_sha256=snap2['snapshot_manifest_sha256'],
                ),
                'prior',
            )

            def _refuse_after_first_write(step: str) -> None:
                if step == 'after_installing_receipt':
                    raise om_pod_install.PodInstallPrewriteRefusal(
                        'Later edit detected in Pod bundle; holding for reconciliation',
                        code='later_edit',
                    )

            with self.assertRaises(om_pod_install.PodInstallError) as ctx_post:
                om_pod_install.place(rel, home=home2, env=env2, interrupt_hook=_refuse_after_first_write)
            self.assertNotIsInstance(ctx_post.exception, om_pod_install.PodInstallPrewriteRefusal)

    def test_c2_fresh_machine_install_pinned_and_missing_supply_working_pod_offline(self):
        """#530 c2: fresh machine gets a working Pod from the OS release alone without separate Pod repo access."""
        import om_kit, om_orca_update
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel = _build_verified_installed_release(root / 'installed-os', version='0.6.721')

            # 1. Fresh-machine bootstrap (`install_pinned`) places a working OS-supplied Pod offline.
            home1 = root / 'fresh-home'
            home1.mkdir()
            opt_orca = root / 'opt-orca'
            (opt_orca / 'current').mkdir(parents=True)
            lock1 = root / 'lock1.json'
            with (patch.object(om_kit, 'INSTALLED', rel),
                  patch.object(om_machine_update, 'HOME', home1),
                  patch.object(om_machine_update, 'LOCK', lock1),
                  patch.object(om_machine_update, 'capture', return_value=(3, 'inactive')),
                  patch.object(om_machine_update, '_install_user_tools'),
                  patch.object(om_machine_update, 'package_versions', return_value={}),
                  patch.object(om_machine_update, '_verified_versions', return_value={'pod': {'installed': '0.6.721'}}),
                  patch.object(om_machine_update, 'run', side_effect=AssertionError('must not access network or git')),
                  patch('om_hold.assert_no_hold'),
                  patch.object(om_orca_update, 'ROOT', opt_orca),
                  patch.object(om_orca_update, 'management', lambda: contextlib.nullcontext()),
                  patch.object(om_orca_update, 'lifecycle_guard'),
                  contextlib.redirect_stdout(io.StringIO())):
                om_machine_update.install_pinned(ROOT / 'kit')

            env1 = _scrubbed_env(home1)
            ver = subprocess.run([str(home1 / '.local/bin/pod'), '--version'], cwd=home1, env=env1,
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertEqual(ver.stdout.strip(), '0.6.721')
            doc = subprocess.run([str(home1 / '.local/bin/pod'), 'doctor', '--json'], cwd=home1, env=env1,
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(doc.returncode, 0, doc.stderr)
            payload = json.loads(doc.stdout)
            self.assertEqual(payload['version'], '0.6.721')
            self.assertTrue(payload['installation']['healthy'], payload['installation'])
            self.assertEqual(payload['installation']['managed_by'], 'os')
            self.assertEqual(payload['installation']['receipt_version'], '0.6.721')
            self.assertTrue(payload['installation']['runtime_lock'])

            # 2. `apply_missing` when only Pod is missing places working Pod offline even with DNS unhealthy.
            home2 = root / 'missing-home'
            home2.mkdir()
            lock2 = root / 'lock2.json'
            lock2.write_text(json.dumps({'schema_version': 1, 'versions': {'pod': None}}), encoding='utf-8')
            with (patch.object(om_kit, 'INSTALLED', rel),
                  patch.object(om_machine_update, 'HOME', home2),
                  patch.object(om_machine_update, 'LOCK', lock2),
                  patch.object(om_machine_update, 'missing_components', return_value={
                      'packages': [], 'targets': [], 'package_blocked': None,
                      'tools': ['pod'], 'conflicts': [], 'not_inspectable': [],
                  }),
                  patch.object(om_machine_update, 'run', side_effect=AssertionError('must not access network or git')),
                  patch('om_network.query', return_value={'healthy': False}),
                  patch('om_hold.assert_no_hold'),
                  patch.object(om_toolchain, 'HOME', home2),
                  contextlib.redirect_stdout(io.StringIO())):
                rc = om_machine_update.apply_missing(ROOT / 'kit', 'dev')
            self.assertEqual(rc, 0)
            env2 = _scrubbed_env(home2)
            ver2 = subprocess.run([str(home2 / '.local/bin/pod'), '--version'], cwd=home2, env=env2,
                                  capture_output=True, text=True, timeout=15)
            self.assertEqual(ver2.returncode, 0, ver2.stderr)
            self.assertEqual(ver2.stdout.strip(), '0.6.721')
            self.assertEqual(json.loads(lock2.read_text(encoding='utf-8'))['versions']['pod'], '0.6.721')


if __name__ == '__main__':
    unittest.main()
