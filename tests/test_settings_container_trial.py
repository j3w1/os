"""Regression tests for second-owner container trial tooling and safety guards (os#2 c1)."""
from __future__ import annotations

import support  # noqa: F401
from support import ROOT

import hashlib
import importlib.util
import json
import pathlib
import tarfile
import tempfile
import unittest


def _load_build_release():
    path = ROOT / 'tools' / 'build-release.py'
    spec = importlib.util.spec_from_file_location('build_release_mod', path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_fake_archive(
    dest: pathlib.Path,
    *,
    version: str = '0.6.630',
    commit: str = 'a' * 40,
    tree: str = 'b' * 40,
    settings_py_text: str | None = None,
) -> pathlib.Path:
    if settings_py_text is None:
        settings_py_text = (ROOT / 'kit' / 'lib' / 'om_settings.py').read_text(encoding='utf-8')
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp) / f'os-{version}'
        (root / 'kit' / 'lib').mkdir(parents=True)
        (root / 'VERSION').write_text(version + '\n', encoding='utf-8')
        meta = {'schema_version': 1, 'version': version, 'commit': commit, 'tree': tree}
        (root / 'RELEASE.json').write_text(json.dumps(meta, sort_keys=True) + '\n', encoding='utf-8')
        (root / 'kit' / 'lib' / 'om_settings.py').write_text(settings_py_text, encoding='utf-8')
        sums = root / 'SHA256SUMS'
        lines = []
        for p in sorted(root.rglob('*')):
            if p == sums or not p.is_file():
                continue
            lines.append(f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(root).as_posix()}\n')
        sums.write_text(''.join(lines), encoding='utf-8')
        with tarfile.open(dest, mode='w:gz') as tar:
            tar.add(root, arcname=f'os-{version}')
    return dest


class SecondOwnerContainerTrialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.br = _load_build_release()

    def test_trial_settings_fixtures_validate_and_pass_not_invented(self):
        for name in ('trial-settings-no-gateway.toml', 'trial-settings-with-gateway.toml'):
            with self.subTest(fixture=name):
                path = ROOT / 'tools' / name
                expected, raw = self.br._read_settings_file(path)
                self.assertEqual(expected['owner'], 'alex')
                self.assertEqual(expected['owner_name'], 'alex')
                self.assertEqual(expected['home'], '/home/alex')
                self.assertEqual(expected['dev_host'], 'anvil')
                self.assertEqual(expected['domain'], 'north.test')
                self.assertIn('Europe/Berlin', raw)

    def test_trial_without_step1_lock_builds_unpublishable_trial_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            orig = _make_fake_archive(tmp_dir / 'os-0.6.630.tar.gz')
            orig_bytes = orig.read_bytes()
            out_path, trial_ver = self.br._trial_without_step1_lock(
                orig,
                tmp_dir / f'os-0.6.630{self.br._TRIAL_UNLOCK_SUFFIX}.tar.gz',
                version='0.6.630',
            )
            self.assertEqual(orig.read_bytes(), orig_bytes, 'published/original archive must never be touched')
            self.assertEqual(trial_ver, f'0.6.630{self.br._TRIAL_UNLOCK_SUFFIX}')
            self.assertIn('trial-step1-lock-lifted', out_path.name)

            # Trial archive can NEVER pass verify_archive (by filename or even if renamed).
            with self.assertRaises(self.br.ReleaseError):
                self.br.verify_archive(out_path, run_verifier=False)
            renamed = tmp_dir / 'os-0.6.631.tar.gz'
            renamed.write_bytes(out_path.read_bytes())
            with self.assertRaises(self.br.ReleaseError):
                self.br.verify_archive(renamed, expected_version='0.6.631', run_verifier=False)

            # Inside the trial archive: _check_step1_compatibility returns [] and SHA256SUMS matches.
            extract_dir = tmp_dir / 'unpacked'
            with tarfile.open(out_path, mode='r:gz') as tar:
                tar.extractall(extract_dir, filter='tar')
            trial_root = extract_dir / f'os-{trial_ver}'
            self.assertEqual((trial_root / 'VERSION').read_text(encoding='utf-8').strip(), trial_ver)
            meta = json.loads((trial_root / 'RELEASE.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['version'], trial_ver)
            patched_py = (trial_root / 'kit' / 'lib' / 'om_settings.py').read_text(encoding='utf-8')
            self.assertIn('Trial archive only (trial, step-1 lock lifted).', patched_py)
            self.assertIn('return []', patched_py)
            self.br.verify_manifest_tree(trial_root)

    def test_trial_without_step1_lock_refuses_zero_or_multiple_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            no_lock = _make_fake_archive(tmp_dir / 'os-0.6.630.tar.gz', settings_py_text='# no lock here\n')
            with self.assertRaises(self.br.ReleaseError) as ctx0:
                self.br._trial_without_step1_lock(no_lock, tmp_dir / 'out0.tar.gz', version='0.6.630')
            self.assertIn('expected exactly 1', str(ctx0.exception))

            orig_text = (ROOT / 'kit' / 'lib' / 'om_settings.py').read_text(encoding='utf-8')
            dup_lock = _make_fake_archive(
                tmp_dir / 'os-0.6.631.tar.gz',
                version='0.6.631',
                settings_py_text=orig_text + '\n' + orig_text,
            )
            with self.assertRaises(self.br.ReleaseError) as ctx2:
                self.br._trial_without_step1_lock(dup_lock, tmp_dir / 'out2.tar.gz', version='0.6.631')
            self.assertIn('expected exactly 1', str(ctx2.exception))

    def test_main_workflow_has_second_owner_leg_and_pr_workflow_unchanged(self):
        main_yml = (ROOT / '.github' / 'workflows' / 'main.yml').read_text(encoding='utf-8')
        pr_yml = (ROOT / '.github' / 'workflows' / 'pr.yml').read_text(encoding='utf-8')
        self.assertIn('second_owner_trial:', main_yml)
        self.assertIn("github.event_name == 'push' || github.event_name == 'workflow_dispatch'", main_yml)
        self.assertIn('--lift-step1-lock', main_yml)
        self.assertIn('--audit-second-owner', main_yml)
        self.assertNotIn('second_owner_trial', pr_yml)
        self.assertNotIn('second_owner_measure', pr_yml)

    def test_tls_renew_timer_template_uses_generic_gateway_wording(self):
        import om_settings

        timer = (ROOT / 'kit' / 'templates' / 'om-browser-tls-renew.timer').read_text(encoding='utf-8')
        default_gw = om_settings.fallback_values()['gateway']['host']
        self.assertIn("the gateway's wildcard renewal", timer)
        self.assertNotIn(default_gw, timer)


if __name__ == '__main__':
    unittest.main()
