"""Tests that user-facing messages in PR 3 (admin_fam_dev, hermes_paths, install, pm_cli, preview) name the configured owner (os#2)."""
from __future__ import annotations

import copy
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_admin_fam_dev as fam_dev
import om_install
import om_maintenance_inputs
import om_pm_cli
import om_preview
import om_settings

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _second_owner() -> dict:
    snap = copy.deepcopy(om_settings.fallback_values())
    snap.update(
        machine_name='anvil',
        owner_name='Alex',
        linux_user='alex',
        github_user='alex-dev',
        home='/srv/alex',
    )
    snap['gateway']['enabled'] = True
    snap['gateway']['host'] = 'gate-1'
    return snap


class SmallGroup3OwnerTextTests(unittest.TestCase):
    def test_admin_fam_dev_plan_system_maintain_drain_card_uses_owner_name(self):
        installed = {'commit': 'a' * 40, 'version': '0.6.1'}
        saved = {
            'plan_digest': 'sha256:' + 'b' * 64,
            'plan': {
                'scope': 'system',
                'only': None,
                'installed': installed,
                'selected': {'resolved': {}, 'packages': {'snapshot': 'snap-1'}, 'recipes': {}},
                'upgrades': [],
            },
        }
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_maintenance_inputs, 'load_plan', return_value=saved), \
                patch.object(om_maintenance_inputs, 'verify'), \
                patch.object(fam_dev, 'installed_identity', return_value=installed):
            with self.assertRaises(fam_dev.PlanError) as ctx:
                fam_dev.plan_system_maintain({'plan_digest': saved['plan_digest'], 'reboot': True}, {})
        self.assertEqual(ctx.exception.code, 'drain_card')
        self.assertIn("Alex's verified drain confirmation card", str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_admin_fam_dev_plan_config_replace_card_uses_owner_name(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            with self.assertRaises(fam_dev.PlanError) as ctx:
                fam_dev.plan_config_replace({}, {})
        self.assertEqual(ctx.exception.code, 'replace_card')
        self.assertIn("Alex's verified REPLACE confirmation card", str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_hermes_paths_controls_orca_drain_gate_uses_owner_name(self):
        script = (
            'import json, sys\n'
            f'sys.path.insert(0, {json.dumps(str(ROOT / "kit/lib"))})\n'
            'import om_settings\n'
            f'snap = json.loads({json.dumps(json.dumps(_second_owner()))})\n'
            'om_settings.core_snapshot = lambda: dict(snap)\n'
            'import om_hermes_paths as hp\n'
            'row = next(detail for title, _, detail in hp.CONTROLS if title == "Orca drain gate")\n'
            'print(row)\n'
        )
        res = subprocess.run([sys.executable, '-IB', '-c', script], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)
        drain_row = res.stdout.strip()
        self.assertIn("Alex's verified drain card", drain_row)
        self.assertNotIn('j3w1', drain_row)

    def test_install_pull_checkout_fetch_failure_uses_linux_user(self):
        spoken: list[str] = []

        def fake_capture(cmd, timeout=None):
            if 'rev-parse' in cmd:
                return 0, '.git\n'
            if 'status' in cmd:
                return 0, ''
            if 'fetch' in cmd:
                return 1, 'fatal: auth'
            raise AssertionError(f'Unexpected command: {cmd!r}')

        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_install, 'as_owner', side_effect=lambda cmd: list(cmd)), \
                patch.object(om_install, 'capture', side_effect=fake_capture), \
                patch.object(om_install, 'echo', side_effect=spoken.append):
            moved = om_install.pull_checkout(pathlib.Path('/tmp/os'))
        self.assertFalse(moved)
        joined = '\n'.join(spoken)
        self.assertIn('Could not fetch origin as alex;', joined)
        self.assertNotIn('j3w1', joined)

    def test_pm_cli_cmd_adopt_apply_uses_linux_user(self):
        catalog = {'schema_version': 5, 'password_manager': {'project_id': 'proj-1', 'environments': ['dev']}}
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            store = pathlib.Path(tmp)
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                    patch.object(om_pm_cli, 'STORE', store), \
                    patch.object(om_pm_cli.os, 'geteuid', return_value=0), \
                    patch.object(om_pm_cli.s, 'protected_json', return_value=catalog), \
                    patch.object(om_pm_cli.s, 'checked_catalog', return_value=catalog), \
                    patch.object(om_pm_cli, 'unit_state', return_value={'LoadState': 'loaded', 'Result': 'success', 'ExecMainStatus': '0'}), \
                    patch.object(om_pm_cli.subprocess, 'run', return_value=subprocess.CompletedProcess(['systemctl'], 0, '', '')), \
                    patch('sys.stdout', buf):
                rc = om_pm_cli.cmd_adopt([], True)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn('omctl secrets tree password-manager (as alex).', out)
        self.assertNotIn('j3w1', out)

    def test_preview_deploy_main_as_root_uses_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_preview, 'require_host'), \
                patch('os.geteuid', return_value=0):
            with self.assertRaises(ValueError) as ctx:
                om_preview.deploy_main(['list'])
        self.assertIn('Run omctl preview as alex, not through sudo;', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
