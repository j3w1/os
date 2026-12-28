"""Tests that user-facing messages in om_orca.py name the configured Linux user (os#2)."""
from __future__ import annotations

import copy
import json
import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_context
import om_orca
import om_orca_update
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


class OrcaOwnerTextTests(unittest.TestCase):
    def test_orca_scope_module_constant_uses_linux_user(self):
        script = (
            'import json, sys\n'
            f'sys.path.insert(0, {json.dumps(str(ROOT / "kit/lib"))})\n'
            'import om_settings\n'
            f'snap = json.loads({json.dumps(json.dumps(_second_owner()))})\n'
            'om_settings.core_snapshot = lambda: dict(snap)\n'
            'import om_orca\n'
            'print(om_orca.SCOPE)\n'
        )
        res = subprocess.run([sys.executable, '-IB', '-c', script], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)
        scope = res.stdout.strip()
        self.assertIn('Orca runs as alex with trusted-owner authority and sudo;', scope)
        self.assertNotIn('j3w1', scope)

    def test_orca_status_failed_capture_scope_uses_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_orca, 'capture', return_value=(1, 'systemctl unavailable')), \
                patch.object(om_orca, 'pending_view', return_value=None):
            doc = om_orca.status(check_running=True, allow_pending=True)
        self.assertIn('Orca runs as alex with trusted-owner authority and sudo;', doc['scope'])
        self.assertNotIn('j3w1', doc['scope'])

    def test_orca_status_scope_and_wrong_euid_use_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_orca, 'capture', return_value=(0, 'MainPID=4242\n')), \
                patch.object(om_orca, 'unit_properties', return_value={'MainPID': '4242'}), \
                patch.object(om_orca, 'orca_runtime_violations', return_value=[]), \
                patch.object(om_orca_update, 'server_pid', return_value=4242), \
                patch.object(om_context, 'inspect', return_value={'no_new_privileges': 0, 'euid': 99999}), \
                patch.object(om_orca, 'uidgid', return_value=(1000, 1000)), \
                patch.object(om_orca, 'pending_view', return_value=None), \
                patch.object(om_orca, 'workspace_roots', return_value=[]):
            doc = om_orca.status(check_running=True, allow_pending=True)
        self.assertIn('Orca runs as alex with trusted-owner authority and sudo;', doc['scope'])
        self.assertNotIn('j3w1', doc['scope'])
        self.assertIn('Running Orca process is not alex.', doc['errors'])
        self.assertNotIn('j3w1', '\n'.join(doc['errors']))

    def test_orca_repos_apply_as_root_uses_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch('os.geteuid', return_value=0):
            with self.assertRaises(ValueError) as ctx:
                om_orca.repos_apply()
        self.assertIn('Add repositories to Orca as alex, not root.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_orca_repos_as_root_uses_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch('os.geteuid', return_value=0):
            with self.assertRaises(ValueError) as ctx:
                om_orca.repos(apply=False, as_json=False)
        self.assertIn('Add repositories to Orca as alex, not root.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_orca_skills_as_root_uses_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_orca, 'require_host'), \
                patch('os.geteuid', return_value=0):
            with self.assertRaises(ValueError) as ctx:
                om_orca.main(['skills'])
        self.assertIn('Install skills as alex, not root.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
