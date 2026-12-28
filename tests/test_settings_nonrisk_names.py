"""Regression tests for non-risk configured owner/user/home settings (os#2 piece E, PR 1)."""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_orca_names
import om_peer
import om_retention
import om_settings
from om_work import link_latency, live_feed

ROOT = pathlib.Path(__file__).resolve().parents[1]

SECOND_OWNER = {
    'machine_name': 'anvil',
    'owner_name': 'Alex',
    'linux_user': 'alex',
    'home': '/srv/alex',
    'github_user': 'alex-dev',
}


def _extract_prepare_home_python() -> str:
    text = (ROOT / 'kit/00-prepare-home.sh').read_text(encoding='utf-8')
    start = text.index("<<'PYTHON'\n") + len("<<'PYTHON'\n")
    end = text.index('\nPYTHON\n', start)
    return text[start:end]


class PrepareHomeSettingsTests(unittest.TestCase):
    def test_prepare_home_has_no_fixed_home_and_validates_before_changes(self):
        script = (ROOT / 'kit/00-prepare-home.sh').read_text(encoding='utf-8')
        self.assertNotIn('/home/j3w1', script)
        # Validation block must appear before any disk, mount, mkdir, install -d, or chown action.
        py_end = script.index('\nPYTHON\n')
        for marker in ('parted ', 'mkfs.', 'install -d', 'mkdir ', 'chown ', 'mv /home'):
            pos = script.find(marker)
            if pos != -1:
                self.assertLess(py_end, pos, f'settings validation must precede {marker!r}')

    def test_prepare_home_validator_accepts_good_and_refuses_bad_settings(self):
        py_code = _extract_prepare_home_python()
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = pathlib.Path(tmp) / 'settings.toml'
            # Test the script's own embedded validator against a temporary settings file owned by this test UID.
            adapted = (
                py_code
                .replace('/etc/om/settings.toml', str(settings_path))
                .replace('info.st_uid != 0', 'info.st_uid != os.geteuid()')
            )

            def run_with(toml_text: str):
                settings_path.write_text(toml_text, encoding='utf-8')
                settings_path.chmod(0o644)
                return subprocess.run(
                    [sys.executable, '-IB', '-c', adapted],
                    capture_output=True, text=True, timeout=15,
                )

            good = run_with(
                'machine_name = "anvil"\n'
                'linux_user = "alex"\n'
                'home = "/srv/alex"\n'
            )
            self.assertEqual(good.returncode, 0, good.stderr)
            lines = good.stdout.splitlines()
            self.assertEqual(lines, ['anvil', 'alex', '/srv/alex'])

            bad_cases = (
                ('missing_home', 'machine_name = "anvil"\nlinux_user = "alex"\n'),
                ('missing_user', 'machine_name = "anvil"\nhome = "/srv/alex"\n'),
                ('root_home', 'machine_name = "anvil"\nlinux_user = "alex"\nhome = "/"\n'),
                ('root_dir_home', 'machine_name = "anvil"\nlinux_user = "alex"\nhome = "/root"\n'),
                ('relative_home', 'machine_name = "anvil"\nlinux_user = "alex"\nhome = "srv/alex"\n'),
                ('double_slash_home', 'machine_name = "anvil"\nlinux_user = "alex"\nhome = "//srv/alex"\n'),
                ('dotdot_home', 'machine_name = "anvil"\nlinux_user = "alex"\nhome = "/srv/../etc"\n'),
                ('shell_meta_home', 'machine_name = "anvil"\nlinux_user = "alex"\nhome = "/srv/alex;id"\n'),
                ('root_user', 'machine_name = "anvil"\nlinux_user = "root"\nhome = "/srv/alex"\n'),
                ('bad_user_upper', 'machine_name = "anvil"\nlinux_user = "Alex"\nhome = "/srv/alex"\n'),
                ('bad_user_meta', 'machine_name = "anvil"\nlinux_user = "alex;id"\nhome = "/srv/alex"\n'),
                ('bad_host_newline', 'machine_name = "anvil\\nroot"\nlinux_user = "alex"\nhome = "/srv/alex"\n'),
                ('bad_host_invalid', 'machine_name = "Bad_Host"\nlinux_user = "alex"\nhome = "/srv/alex"\n'),
            )
            for label, body in bad_cases:
                with self.subTest(case=label):
                    res = run_with(body)
                    self.assertNotEqual(res.returncode, 0, f'expected refusal for {label}, got stdout={res.stdout!r}')


class NonRiskSettingsNameTests(unittest.TestCase):
    def test_retention_owner_uid_uses_configured_linux_user(self):
        def fake_getpwnam(name: str):
            if name == 'alex':
                return types.SimpleNamespace(pw_uid=2042)
            raise KeyError(name)

        with patch.object(om_settings, 'core_snapshot', return_value=dict(SECOND_OWNER)), \
                patch.object(om_retention.pwd, 'getpwnam', side_effect=fake_getpwnam):
            self.assertEqual(om_retention._owner_uid(), 2042)

    def test_orca_names_fetch_issue_title_uses_configured_github_user(self):
        seen_cmds = []

        def fake_runner(cmd, timeout=5.0):
            seen_cmds.append(list(cmd))
            return 0, '{"title": "Configured owner issue"}', ''

        with patch.object(om_settings, 'core_snapshot', return_value=dict(SECOND_OWNER)):
            title = om_orca_names.fetch_issue_title('os', 2, runner=fake_runner)
        self.assertEqual(title, 'Configured owner issue')
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn('alex-dev/os', seen_cmds[0])
        self.assertNotIn('j3w1/os', seen_cmds[0])

    def test_link_latency_uses_configured_linux_user_for_facts_and_server(self):
        def fake_getpwnam(name: str):
            if name == 'alex':
                return types.SimpleNamespace(pw_uid=2042)
            raise KeyError(name)

        fake_facts = {
            'uids': [2042, 2042, 2042, 2042],
            'no_new_privileges': link_latency.MAIN_CONTROLLER_NNP,
            'cgroup': link_latency.MAIN_CONTROLLER_CGROUP,
        }
        with patch.object(om_settings, 'core_snapshot', return_value=dict(SECOND_OWNER)), \
                patch.object(link_latency.pwd, 'getpwnam', side_effect=fake_getpwnam), \
                patch.object(om_peer, 'proc_facts', return_value=fake_facts):
            got = link_latency.main_controller_facts(1234, 2042)
            self.assertEqual(got, fake_facts)
            srv = link_latency.LinkLatencyServer(socket_path=pathlib.Path('/tmp/test-link-latency.sock'))
            self.assertEqual((srv._owner, srv._group), ('alex', 'alex'))

    def test_live_feed_uses_configured_owner_name_and_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=dict(SECOND_OWNER)):
            self.assertEqual(live_feed._observed_terminal_handle('Alex'), '')
            self.assertEqual(live_feed._observed_terminal_handle('alex'), '')
            self.assertEqual(live_feed._observed_terminal_handle('owner'), '')
            self.assertEqual(live_feed._observed_terminal_handle('j3w1'), 'j3w1')

            resolver = live_feed.NodeResolver()
            self.assertEqual(resolver.resolve('owner')['label'], 'Alex')
            self.assertEqual(resolver.resolve('Alex')['role'], 'owner')
            self.assertEqual(resolver.resolve('Alex')['label'], 'Alex')
            self.assertEqual(resolver.resolve('alex')['role'], 'owner')
            self.assertEqual(resolver.resolve('alex')['label'], 'Alex')
            self.assertEqual(resolver.resolve('j3w1')['role'], 'system')

            self.assertEqual(resolver.resolve_creator(None, 'Alex'), ('Alex', None))
            self.assertEqual(resolver.resolve_creator(None, 'alex'), ('alex', None))
            self.assertEqual(resolver.resolve_creator(None, 'owner'), ('owner', None))


if __name__ == '__main__':
    unittest.main()
