"""Tests that user-facing messages in PR 4 (start_ready, rebuild, projects, hermes_broker, admin-deploy-prompt) name the configured owner (os#2)."""
from __future__ import annotations

import copy
import pathlib
import tempfile
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_browser
import om_hermes_broker
import om_orca_maintenance
import om_projects
import om_rebuild
import om_settings
import om_start_ready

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


class SmallGroup4OwnerTextTests(unittest.TestCase):
    def test_start_ready_run_dry_run_root_forbidden_uses_linux_user(self):
        env = om_start_ready.StartReadyEnv(effective_uid=lambda: 0)
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            rc, doc = om_start_ready.run_dry_run(env=env)
        self.assertNotEqual(rc, 0)
        text = str(doc)
        self.assertIn('omctl tasks start-ready runs as alex, never as root.', text)
        self.assertNotIn('j3w1', text)

    def test_start_ready_run_start_issue_root_forbidden_uses_linux_user(self):
        env = om_start_ready.StartReadyEnv(effective_uid=lambda: 0)
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            rc, doc = om_start_ready._run_start_issue(1, env)
        self.assertNotEqual(rc, 0)
        text = str(doc)
        self.assertIn('omctl tasks start-ready runs as alex, never as root.', text)
        self.assertNotIn('j3w1', text)

    def test_rebuild_browser_profile_uses_linux_user(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                patch.object(om_browser, 'profile_state', return_value='ce'):
            status, detail = om_rebuild._browser_profile()
        self.assertEqual(status, om_rebuild.DONE)
        self.assertIn('the alex profile carries the OS marker', detail)
        self.assertNotIn('j3w1', detail)

    def test_projects_root_state_wrong_owner_uses_linux_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / 'demo'
            target.mkdir()
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                    patch.object(om_projects, '_managed_parent'), \
                    patch.object(om_projects.c, 'uidgid', return_value=(99999, 99999)):
                with self.assertRaises(ValueError) as ctx:
                    om_projects._root_state(target)
        self.assertIn('Refusing managed root not owned by alex:', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_projects_unregister_orca_owed_uses_linux_user(self):
        spoken: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'dev' / 'demo'
            cfg = {'repos': ['demo']}
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                    patch.object(om_projects, 'assert_unused'), \
                    patch.object(om_projects, '_policy_is_current', return_value=True), \
                    patch.object(om_orca_maintenance, 'owner_reader', return_value=lambda *a: {'ok': False}), \
                    patch.object(om_projects, '_orca_unregister', return_value=('setup-1', False)), \
                    patch.object(om_projects, 'directories', return_value=[root]), \
                    patch.object(om_projects.c, 'atomic'), \
                    patch.object(om_projects, 'echo', side_effect=spoken.append):
                om_projects.update(cfg, {'action': 'unregister', 'repo': 'demo'})
        joined = '\n'.join(spoken)
        self.assertIn('As alex, recheck with orca project setups', joined)
        self.assertNotIn('j3w1', joined)

    def test_hermes_broker_owner_unit_has_real_docstring(self):
        self.assertIsNotNone(om_hermes_broker.owner_unit.__doc__)

    def test_admin_deploy_prompt_uses_gateway_not_ce_edge(self):
        text = (ROOT / 'kit/templates/admin-deploy-prompt.txt').read_text(encoding='utf-8')
        self.assertNotIn('ce-edge', text)
        self.assertIn("the gateway's", text)
