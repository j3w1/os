"""Regression tests for second-owner container trial tooling and safety guards (os#2 c1)."""
from __future__ import annotations

import support  # noqa: F401
from support import ROOT

import hashlib
import importlib.util
import json
import os
import pathlib
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch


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
    release_version: str | None = None,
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
        meta = {
            'schema_version': 1,
            'version': release_version if release_version is not None else version,
            'commit': commit,
            'tree': tree,
        }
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

            # Trial archive can NEVER pass verify_archive (by filename or renamed).
            with self.assertRaises(self.br.ReleaseError):
                self.br.verify_archive(out_path, run_verifier=False)
            renamed = tmp_dir / 'os-0.6.631.tar.gz'
            renamed.write_bytes(out_path.read_bytes())
            with self.assertRaises(self.br.ReleaseError):
                self.br.verify_archive(renamed, expected_version='0.6.631', run_verifier=False)

            # Numeric filename, root prefix, and VERSION with trial metadata in RELEASE.json hits the explicit guard.
            disguised = _make_fake_archive(
                tmp_dir / 'os-0.6.632.tar.gz',
                version='0.6.632',
                release_version='0.6.632-trial-step1-lock-lifted',
            )
            with self.assertRaises(self.br.ReleaseError) as ctx_disguised:
                self.br.verify_archive(disguised, expected_version='0.6.632', run_verifier=False)
            self.assertIn('Refusing trial-only archive', str(ctx_disguised.exception))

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

    def test_publish_prerelease_cli_refuses_disguised_trial_archive_before_publishing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            commit = 'a' * 40
            disguised = _make_fake_archive(
                tmp_dir / 'os-0.6.632.tar.gz',
                version='0.6.632',
                release_version='0.6.632-trial-step1-lock-lifted',
                commit=commit,
            )
            digest = hashlib.sha256(disguised.read_bytes()).hexdigest()
            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/main'}), \
                 patch.object(self.br, 'publish_prerelease') as pub:
                rc = self.br.main([
                    'publish-prerelease',
                    '--repo', 'j3w1/os',
                    '--tag', 'v0.6.632',
                    '--version', '0.6.632',
                    '--sha', commit,
                    '--archive', str(disguised),
                    '--expected-sha256', digest,
                    '--notes', 'test notes',
                    '--require-main-ref',
                ])
            self.assertEqual(rc, 1)
            pub.assert_not_called()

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

    def test_scan_second_owner_text_exempts_only_exact_spans_not_whole_lines(self):
        import om_settings

        fixed = om_settings.fallback_values()
        old_owner = fixed['linux_user']
        old_host = fixed['machine_name']
        old_gw = fixed['gateway']['host']

        clean_line = f'See {old_owner}/os and {old_owner} Theme on anvil.\n'
        self.assertEqual(
            self.br._scan_second_owner_text(clean_line, old_owner=old_owner, old_host=old_host, old_gw=old_gw),
            [],
        )
        mixed_line = f'<a href="https://github.com/{old_owner}/os">os</a> home=/{old_owner} host={old_host}\n'
        hits = self.br._scan_second_owner_text(mixed_line, old_owner=old_owner, old_host=old_host, old_gw=old_gw)
        found_tokens = {h['token'] for h in hits}
        self.assertIn(old_owner, found_tokens)
        self.assertIn(old_host, found_tokens)

    def test_locked_refusal_proof_checks_settings_sha_and_all_guarded_paths(self):
        sha_calls = ['aaa111  /etc/om/settings.toml\n', 'bbb222  /etc/om/settings.toml\n']

        def fake_dexec(cmd, *, check=True, timeout=300):
            if cmd[:1] == ['sha256sum']:
                return subprocess.CompletedProcess(cmd, 0, stdout=sha_calls.pop(0), stderr='')
            if cmd[:2] == ['bash', '-c'] and 'test ! -L' in cmd[2]:
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            if cmd[:1] == ['bash']:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='owner_name differs from the built-in value')
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

        with tempfile.TemporaryDirectory() as tmp:
            arch = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            arch.write_bytes(b'x')
            with self.assertRaises(self.br.ReleaseError) as ctx_sha:
                self.br._trial_refuse_locked_second_owner(
                    fake_dexec, lambda _s, _d: None, lambda _r: None, arch, '0.6.630', 'owner_name = "alex"\n',
                )
            self.assertIn('/etc/om/settings.toml changed', str(ctx_sha.exception))

        # Unchanged settings sha, but a dangling symlink appears at /usr/local/bin/omctl after refusal.
        post_check = {'seen_install': False}

        def fake_dexec_symlink(cmd, *, check=True, timeout=300):
            if cmd[:1] == ['sha256sum']:
                return subprocess.CompletedProcess(cmd, 0, stdout='aaa111  /etc/om/settings.toml\n', stderr='')
            if cmd[:2] == ['bash', '-c'] and 'test ! -L' in cmd[2]:
                path = cmd[4]
                if post_check['seen_install'] and path == '/usr/local/bin/omctl':
                    return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='')
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            if cmd[:1] == ['bash']:
                post_check['seen_install'] = True
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='owner_name differs from the built-in value')
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

        with tempfile.TemporaryDirectory() as tmp:
            arch = pathlib.Path(tmp) / 'os-0.6.630.tar.gz'
            arch.write_bytes(b'x')
            with self.assertRaises(self.br.ReleaseError) as ctx_link:
                self.br._trial_refuse_locked_second_owner(
                    fake_dexec_symlink, lambda _s, _d: None, lambda _r: None, arch, '0.6.630', 'owner_name = "alex"\n',
                )
            self.assertIn('/usr/local/bin/omctl was created despite refusal', str(ctx_link.exception))

    def test_audit_script_verifies_effective_systemd_user_and_group_via_systemctl_show(self):
        src = (ROOT / 'tools' / 'build-release.py').read_text(encoding='utf-8')
        self.assertIn("['systemctl', 'show', '-p', 'User', '-p', 'Group', '--value', 'om-project-audit.service']", src)
        self.assertIn("eff_lines != [owner, owner]", src)

    def test_ui_app_accepts_whois_and_tailnet_origin_for_both_fixtures(self):
        from om_browser_ui import server as ui_server

        for name in ('trial-settings-no-gateway.toml', 'trial-settings-with-gateway.toml'):
            with self.subTest(fixture=name):
                expected, _ = self.br._read_settings_file(ROOT / 'tools' / name)
                tailnet_host = f"{expected['dev_host']}.tail0000.ts.net"
                refused_peers = {peer: [] for peer in getattr(ui_server, 'KIT_PEERS', ())}
                ui_cfg = {
                    'schema_version': 1,
                    'owner_login': expected['tailscale_login'],
                    'origin': f'https://{tailnet_host}',
                    'port': 443,
                    'frame_ancestors': [],
                    'self_addresses': ['100.64.0.10', 'fd7a:115c:a1e0::1', '127.0.0.1', '::1'],
                    'refused_peers': refused_peers,
                }
                app = ui_server.App(
                    None,
                    ui_cfg,
                    local_addresses=lambda: ['100.64.0.10'],
                    whois=lambda _ip: {'name': 'desk-a.north.test.', 'hostname': 'desk-a', 'tags': [], 'login': expected['tailscale_login']},
                )
                self.assertIsNotNone(app)
                self.assertTrue(tailnet_host.endswith('.ts.net'))

    def test_main_workflow_and_maintain_doc_cover_second_owner_leg(self):
        main_yml = (ROOT / '.github' / 'workflows' / 'main.yml').read_text(encoding='utf-8')
        pr_yml = (ROOT / '.github' / 'workflows' / 'pr.yml').read_text(encoding='utf-8')
        maintain_md = (ROOT / 'docs' / 'run' / 'MAINTAIN.md').read_text(encoding='utf-8')
        self.assertIn('second_owner_trial:', main_yml)
        self.assertIn("github.event_name == 'push' || github.event_name == 'workflow_dispatch'", main_yml)
        self.assertIn('--lift-step1-lock', main_yml)
        self.assertIn('--audit-second-owner', main_yml)
        self.assertNotIn('second_owner_trial', pr_yml)
        self.assertNotIn('second_owner_measure', pr_yml)
        for token in ('second_owner_trial', '--settings-file', '--audit-second-owner', '--lift-step1-lock'):
            self.assertIn(token, maintain_md)

    def test_tls_renew_timer_template_uses_generic_gateway_wording(self):
        import om_settings

        timer = (ROOT / 'kit' / 'templates' / 'om-browser-tls-renew.timer').read_text(encoding='utf-8')
        default_gw = om_settings.fallback_values()['gateway']['host']
        self.assertIn("the gateway's wildcard renewal", timer)
        self.assertNotIn(default_gw, timer)


if __name__ == '__main__':
    unittest.main()
