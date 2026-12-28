"""Red-first regression tests for Windows restore export scripts reading github_user from local settings (os#2)."""
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

import support  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[1]
BROWSER_SCRIPT = ROOT / 'machines/windows/Export-BrowserRestore.ps1'
HERMES_SCRIPT = ROOT / 'machines/windows/Export-HermesRestore.ps1'
SCRIPTS = (
    ('browser', BROWSER_SCRIPT),
    ('hermes', HERMES_SCRIPT),
)
RECIPIENT = 'age1' + ('q' * 58)
REVISION = 'a' * 40


class WindowsExportStaticTests(unittest.TestCase):
    def test_no_hardcoded_owner_in_windows_export_scripts(self):
        for label, path in SCRIPTS:
            with self.subTest(script=label):
                text = path.read_text(encoding='utf-8')
                self.assertFalse('^j3w1/' in text, label)

    def test_guides_document_windows_settings_file_in_advance(self):
        for rel in (
            'docs/agents/HERMES.md',
            'docs/browser/BROWSER.md',
            'docs/secure/SECRETS.md',
        ):
            with self.subTest(doc=rel):
                text = (ROOT / rel).read_text(encoding='utf-8')
                self.assertIn(r'.config\om\settings.toml', text)
                self.assertIn('github_user', text)


class WindowsExportPwshTests(unittest.TestCase):
    def setUp(self):
        self.pwsh = os.environ.get('OM_PWSH') or shutil.which('pwsh')
        if not self.pwsh:
            if os.environ.get('GITHUB_ACTIONS') or os.environ.get('CI'):
                self.fail('pwsh is required on hosted CI for Windows export script checks')
            self.skipTest('pwsh unavailable; set OM_PWSH for Windows export script checks')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.home = self.base / 'userprofile'
        self.home.mkdir()
        self.fake_bin = self.base / 'bin'
        self.fake_bin.mkdir()
        self.call_log = self.base / 'tool-calls.log'
        for tool in ('age', 'git'):
            shim = self.fake_bin / tool
            shim.write_text(
                '#!/bin/sh\n'
                'printf "%s %s\\n" "$0" "$*" >> "$OM_TEST_CALL_LOG"\n'
                'exit 0\n',
                encoding='utf-8',
            )
            shim.chmod(stat.S_IRWXU)
        self.identity = self.base / 'recovery-identity.txt'
        self.identity.write_text('AGE-SECRET-KEY-FAKE\n', encoding='utf-8')
        self.out_file = self.base / 'browser-import.age'
        self.out_dir = self.base / 'hermes-export'

    def _write_settings(self, content: str | None) -> pathlib.Path:
        settings_path = self.home / '.config' / 'om' / 'settings.toml'
        if content is None:
            if settings_path.exists():
                settings_path.unlink()
            return settings_path
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(content, encoding='utf-8')
        return settings_path

    def _run_script(
        self,
        label: str,
        script_path: pathlib.Path,
        *,
        repository: str,
        url: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if self.call_log.exists():
            self.call_log.unlink()
        cmd = [
            self.pwsh, '-NoLogo', '-NoProfile', '-NonInteractive',
            '-File', str(script_path),
            '-Recipient', RECIPIENT,
            '-Identity', str(self.identity),
            '-Repository', repository,
        ]
        if label == 'hermes':
            cmd.extend(['-Revision', REVISION, '-Out', str(self.out_dir)])
        else:
            cmd.extend(['-Out', str(self.out_file)])
        if url is not None:
            cmd.extend(['-Url', url])
        env = dict(os.environ)
        env['USERPROFILE'] = str(self.home)
        env['OM_TEST_CALL_LOG'] = str(self.call_log)
        env['PATH'] = str(self.fake_bin) + os.pathsep + env.get('PATH', '')
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30)

    def _assert_refused(self, res: subprocess.CompletedProcess[str], expected_reason: str, context: str):
        combined = res.stdout + '\n' + res.stderr
        normalized = ' '.join(combined.split())
        self.assertNotEqual(res.returncode, 0, f'expected refusal for {context}, got rc=0: {combined}')
        self.assertIn(expected_reason, normalized, f'wrong refusal reason for {context}: {combined}')
        logged = self.call_log.read_text(encoding='utf-8') if self.call_log.exists() else ''
        self.assertEqual(logged, '', f'git/age must not be called on refusal ({context}), saw: {logged!r}')

    def test_right_account_plans_and_shows_account_and_source(self):
        self._write_settings('github_user = "alex-dev"\n')
        for label, path in SCRIPTS:
            for repo in ('alex-dev/private-state', 'Alex-Dev/private-state'):
                with self.subTest(script=label, repo=repo):
                    res = self._run_script(label, path, repository=repo)
                    self.assertEqual(res.returncode, 0, res.stdout + '\n' + res.stderr)
                    self.assertIn('PLAN:', res.stdout)
                    self.assertIn('alex-dev', res.stdout)
                    self.assertIn('settings.toml', res.stdout)
                    logged = self.call_log.read_text(encoding='utf-8') if self.call_log.exists() else ''
                    self.assertIn('lfs version', logged)

    def test_right_account_accepts_github_https_and_ssh_url(self):
        self._write_settings('github_user = "alex-dev"\n')
        allowed_urls = (
            'https://github.com/alex-dev/private-state.git',
            'https://github.com/alex-dev/private-state',
            'git@github.com:alex-dev/private-state.git',
            'git@github.com:alex-dev/private-state',
            'ssh://git@github.com/alex-dev/private-state.git',
            'ssh://git@github.com/alex-dev/private-state',
        )
        for label, path in SCRIPTS:
            for url in allowed_urls:
                with self.subTest(script=label, url=url):
                    res = self._run_script(label, path, repository='alex-dev/private-state', url=url)
                    self.assertEqual(res.returncode, 0, res.stdout + '\n' + res.stderr)

    def test_other_account_and_builtin_account_refused(self):
        self._write_settings('github_user = "alex-dev"\n')
        for label, path in SCRIPTS:
            for repo in ('other-dev/private-state', 'j3w1/private-state'):
                with self.subTest(script=label, repo=repo):
                    res = self._run_script(label, path, repository=repo)
                    self._assert_refused(res, 'does not match configured github_user', f'{label}:{repo}')
            with self.subTest(script=label, repo='trailing_newline'):
                res = self._run_script(label, path, repository='alex-dev/private-state\n')
                self._assert_refused(res, 'Unexpected repository', f'{label}:trailing_newline')

    def test_missing_settings_file_refused_with_create_command(self):
        for label, path in SCRIPTS:
            with self.subTest(script=label):
                shutil.rmtree(self.home / '.config', ignore_errors=True)
                res = self._run_script(label, path, repository='alex-dev/private-state')
                self._assert_refused(res, 'Missing settings file', f'{label}:missing')
                hint_lines = [line for line in res.stdout.splitlines() if line.startswith('New-Item ')]
                self.assertEqual(
                    len(hint_lines),
                    1,
                    f'expected one plain setup line in stdout ({label}): stdout={res.stdout!r} stderr={res.stderr!r}',
                )
                hint_cmd = hint_lines[0]
                self.assertIn(r'.config\om\settings.toml', hint_cmd, f'{label}: {hint_cmd!r}')
                self.assertIn('github_user', hint_cmd, f'{label}: {hint_cmd!r}')
                self.assertIn('[IO.File]::WriteAllText', hint_cmd, f'{label}: {hint_cmd!r}')
                run_cmd = hint_cmd.replace('YOUR_GITHUB_USER', 'alex-dev')
                if os.name != 'nt':
                    run_cmd = run_cmd.replace('\\', '/')
                env = dict(os.environ)
                env['USERPROFILE'] = str(self.home)
                created = subprocess.run(
                    [self.pwsh, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', run_cmd],
                    capture_output=True, text=True, env=env, timeout=30,
                )
                self.assertEqual(created.returncode, 0, created.stdout + '\n' + created.stderr)
                after = self._run_script(label, path, repository='alex-dev/private-state')
                self.assertEqual(after.returncode, 0, after.stdout + '\n' + after.stderr)

    def test_bad_settings_values_refused(self):
        bad_contents = (
            ('empty', ''),
            ('leading_dash', 'github_user = "-bad"\n'),
            ('slash_in_user', 'github_user = "alex/dev"\n'),
            ('space_in_user', 'github_user = "alex dev"\n'),
            ('newline_in_value', 'github_user = """alex-dev\nevil"""\n'),
            ('escaped_newline_in_value', 'github_user = "alex-dev\\nevil"\n'),
            ('extra_key', 'github_user = "alex-dev"\nother = "x"\n'),
            ('wrong_key', 'owner = "alex-dev"\n'),
            ('bad_toml', 'github_user = alex-dev\n'),
        )
        for label, path in SCRIPTS:
            for case, body in bad_contents:
                with self.subTest(script=label, case=case):
                    self._write_settings(body)
                    res = self._run_script(label, path, repository='alex-dev/private-state')
                    self._assert_refused(res, 'Invalid settings.toml', f'{label}:{case}')
            with self.subTest(script=label, case='invalid_utf8'):
                settings_path = self._write_settings('')
                settings_path.write_bytes(b'\xff\xfe')
                res = self._run_script(label, path, repository='alex-dev/private-state')
                self._assert_refused(res, 'Invalid settings.toml', f'{label}:invalid_utf8')

    def test_foreign_url_and_userinfo_url_refused(self):
        self._write_settings('github_user = "alex-dev"\n')
        foreign_urls = (
            'https://github.com/evil-dev/private-state.git',
            'https://github.com/alex-dev/other-repo.git',
            'https://evil.example/alex-dev/private-state.git',
            'git@evil.example:alex-dev/private-state.git',
            'ssh://git@evil.example/alex-dev/private-state.git',
            'https://github.com/alex-dev/private-state.git?x=1',
            'https://x@github.com/alex-dev/private-state.git',
            'https://x:secret@github.com/alex-dev/private-state.git',
        )
        for label, path in SCRIPTS:
            for url in foreign_urls:
                with self.subTest(script=label, url=url):
                    res = self._run_script(label, path, repository='alex-dev/private-state', url=url)
                    self._assert_refused(res, 'Unexpected URL', f'{label}:{url}')

    def test_local_path_url_refused(self):
        self._write_settings('github_user = "alex-dev"\n')
        local_urls = (
            '/tmp/fake-repo',
            'file:///tmp/fake-repo',
            r'C:\temp\fake-repo',
            './relative-repo',
        )
        for label, path in SCRIPTS:
            for url in local_urls:
                with self.subTest(script=label, url=url):
                    res = self._run_script(label, path, repository='alex-dev/private-state', url=url)
                    self._assert_refused(res, 'Unexpected URL', f'{label}:{url}')


if __name__ == '__main__':
    unittest.main()
