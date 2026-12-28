"""Regression tests for configured linux_user and owner_name in B2b modules (os#2)."""
from __future__ import annotations

import contextlib
import io
import os
import pathlib
import pwd
import shutil
import tempfile
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_admin_families
import om_agent
import om_context
import om_orca_maintenance as maint
import om_resume_stopped as rs
import om_settings
from om_admin_exec import StepError


def _snap(*, owner_name: str = 'Alex', linux_user: str = 'alex') -> dict[str, str]:
    return {
        'machine_name': 'anvil',
        'owner_name': owner_name,
        'linux_user': linux_user,
        'home': f'/srv/{linux_user}',
        'github_user': f'{linux_user}-dev',
    }


class AgentConfiguredLinuxUserTests(unittest.TestCase):
    def test_launch_root_refusal_uses_configured_linux_user(self):
        with (
            patch.object(om_settings, 'core_snapshot', return_value=_snap()),
            patch.object(om_agent, 'require_host', return_value=None),
            patch.object(os, 'geteuid', return_value=0),
        ):
            with self.assertRaises(ValueError) as ctx:
                om_agent.launch('os', 'bash', [])
        msg = str(ctx.exception)
        self.assertIn('Run omctl agents run as alex from an owner SSH session, not as root.', msg)
        self.assertNotIn('j3w1', msg)

    def test_launch_admin_sudo_refusal_uses_configured_linux_user(self):
        pw = types.SimpleNamespace(pw_name=om_agent.OWNER)
        uid = os.getuid()
        with (
            patch.object(om_settings, 'core_snapshot', return_value=_snap()),
            patch.object(om_agent, 'require_host', return_value=None),
            patch.object(os, 'geteuid', return_value=uid),
            patch.object(pwd, 'getpwuid', return_value=pw),
            patch.object(om_context, 'inspect', return_value={'no_new_privileges': 0}),
            patch.object(om_agent, 'capture', return_value=(1, '', '')),
        ):
            with self.assertRaises(ValueError) as ctx:
                om_agent.launch('os', 'bash', [], admin=True)
        msg = str(ctx.exception)
        self.assertIn('Admin mode requires working noninteractive sudo for alex in this shell', msg)
        self.assertNotIn('j3w1', msg)

    def test_launch_admin_banner_uses_configured_linux_user(self):
        pw = types.SimpleNamespace(pw_name=om_agent.OWNER)
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            (home / 'dev' / 'os').mkdir(parents=True)
            (home / 'worktrees' / 'os').mkdir(parents=True)
            out = io.StringIO()
            with (
                patch.object(om_settings, 'core_snapshot', return_value=_snap()),
                patch.object(om_agent, 'require_host', return_value=None),
                patch.object(os, 'geteuid', return_value=uid),
                patch.object(pwd, 'getpwuid', return_value=pw),
                patch.object(om_context, 'inspect', return_value={'no_new_privileges': 0}),
                patch.object(om_agent, 'capture', return_value=(0, '', '')),
                patch.object(om_agent, 'config', return_value={'repos': {'os': {}}}),
                patch.object(om_agent, 'HOME', home),
                patch.object(om_agent, 'ADMIN_SESSIONS', home / 'admin-agent-sessions.jsonl'),
                patch.object(om_agent, 'env_values', return_value={'PATH': '/usr/bin'}),
                patch.object(shutil, 'which', return_value='/usr/bin/bash'),
                patch.object(om_agent, 'unit_argv', return_value=['systemd-run']),
                patch.object(om_agent, 'project_snapshot', return_value={'violations': []}),
                patch.object(om_agent, 'admin_audit', return_value=None),
                patch.object(om_agent, 'run', return_value=types.SimpleNamespace(returncode=0)),
                contextlib.redirect_stdout(out),
            ):
                rc = om_agent.launch('os', 'bash', [], admin=True)
        self.assertEqual(rc, 0)
        banner = out.getvalue()
        self.assertIn("This session inherits alex's NOPASSWD: ALL.", banner)
        self.assertNotIn('j3w1', banner)


class ResumeStoppedConfiguredLinuxUserTests(unittest.TestCase):
    def test_classify_objectives_root_refusal_uses_configured_linux_user(self):
        env = rs.ResumeStoppedEnv(euid=0)
        with patch.object(om_settings, 'core_snapshot', return_value=_snap()):
            with self.assertRaises(rs.ResumeStoppedRefused) as ctx:
                rs.classify_objectives(env=env)
        self.assertEqual(ctx.exception.code, 'root_forbidden')
        self.assertEqual(ctx.exception.message, 'omctl tasks resume-stopped runs as alex, never as root.')
        self.assertNotIn('j3w1', ctx.exception.message)

    def test_run_resume_objective_root_refusal_uses_configured_linux_user(self):
        env = rs.ResumeStoppedEnv(euid=0)
        with patch.object(om_settings, 'core_snapshot', return_value=_snap()):
            rc, payload = rs.run_resume_objective('issue-1', env=env)
        self.assertNotEqual(rc, 0)
        self.assertEqual(payload['code'], 'root_forbidden')
        self.assertEqual(payload['message'], 'omctl tasks resume-stopped runs as alex, never as root.')
        self.assertNotIn('j3w1', payload['message'])

    def test_prepare_watch_restart_once_root_refusal_uses_configured_linux_user(self):
        env = rs.ResumeStoppedEnv(owner_uid=os.getuid(), euid=0)
        with patch.object(om_settings, 'core_snapshot', return_value=_snap()):
            rc, payload = rs._prepare_watch_restart_once('run_1', tried={}, skip=frozenset(), env=env)
        self.assertNotEqual(rc, 0)
        self.assertEqual(payload['code'], 'root_forbidden')
        self.assertEqual(payload['message'], 'Watch restart runs as alex, never as root.')
        self.assertNotIn('j3w1', payload['message'])

    def test_run_resume_all_root_refusal_uses_configured_linux_user(self):
        env = rs.ResumeStoppedEnv(euid=0)
        with patch.object(om_settings, 'core_snapshot', return_value=_snap()):
            rc, payload = rs.run_resume_all(env=env)
        self.assertNotEqual(rc, 0)
        self.assertEqual(payload['code'], 'root_forbidden')
        self.assertEqual(payload['message'], 'omctl tasks coordinators resume-all runs as alex, never as root.')
        self.assertNotIn('j3w1', payload['message'])


class OrcaMaintenanceConfiguredOwnerNameTests(unittest.TestCase):
    def test_plan_drain_requires_configured_owner_card(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap()):
            with self.assertRaises(om_admin_families.PlanError) as ctx:
                maint.plan({'action': 'restart', 'drain': True}, {})
        self.assertEqual(ctx.exception.code, 'drain_card')
        msg = str(ctx.exception)
        self.assertIn("dev.orca.maintain with drain:true requires Alex's verified drain confirmation card.", msg)
        self.assertNotIn('j3w1', msg)

    def test_commit_held_cancelled_uses_configured_owner_name(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_snap()):
            for state in ('cancel-requested', 'cancelled'):
                with self.subTest(state=state):
                    with self.assertRaises(StepError) as ctx:
                        maint._check_commit_held_not_cancelled({'state': state})
                    self.assertEqual(ctx.exception.code, 'cancelled')
                    self.assertIn('Cancelled by Alex before recording held phase.', str(ctx.exception))
                    self.assertNotIn('j3w1', str(ctx.exception))
            maint._check_commit_held_not_cancelled({'state': 'running'})


if __name__ == '__main__':
    unittest.main()
