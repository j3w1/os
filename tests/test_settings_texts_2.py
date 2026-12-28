"""Tests that user-facing messages in PR 2 (om_browser + om_browser_ctl) name the configured owner (os#2)."""
from __future__ import annotations

import asyncio
import copy
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_browser
from om_browser_ctl import auth as browser_auth
from om_browser_ctl import fold as browser_fold
from om_browser_ctl import fold_adb as browser_fold_adb
from om_browser_ctl import mcp as browser_mcp
from om_browser_ctl.control import Refused
import om_settings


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


class BrowserOwnerTextTests(unittest.TestCase):
    def test_browser_doctor_rows_profile_uses_configured_linux_user(self):
        model = {
            'setup': {
                'missing_programs': [],
                'profile': 'ce',
                'group': 'present',
                'group_members': [],
                'credential': 'present',
                'settings': 'ok',
            },
            'units': {},
            'profile': {
                'downgrade': False,
                'installed_chromium': '130.0',
                'last_version': '130.0',
                'seeded': {},
            },
            'keystore': {
                'state': 'unlocked',
                'detail': 'ok',
                'cookies': {'v11': 1},
            },
            'slice': {},
            'controller': {},
        }
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            rows = om_browser.doctor_rows(model)
        profile_row = next(r for r in rows if r['check'] == 'browser-profile')
        self.assertIn('the alex profile carries the OS marker', profile_row['detail'])
        self.assertNotIn('j3w1', profile_row['detail'])

    def test_browser_render_setup_plan_uses_configured_linux_user(self):
        plan = {
            'missing_programs': [],
            'documents': {},
            'group': 'present',
            'group_members': [],
            'credential': 'keep',
            'settings': 'keep',
            'profile': 'absent',
            'enable': ['om-browser.service'],
            'agents': {'claude-code': 'ok', 'codex': 'ok', 'agy': 'ok'},
        }
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            rendered = om_browser.render_setup_plan(plan)
        profile_line = next(line for line in rendered.splitlines() if line.startswith('  Profile '))
        self.assertIn('create and seed (alex, developer mode,', profile_line)
        self.assertNotIn('j3w1', profile_line)

    def test_auth_waits_fold_setup_open_uses_configured_owner_name(self):
        waits = browser_auth.AuthWaits(relay=object(), events=object())
        session = types.SimpleNamespace(id='sess-1', principal=types.SimpleNamespace(kind='agent'))

        async def run():
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()), \
                    patch.object(waits, 'has_pending_fold_setup', return_value=True):
                await waits.register(
                    kind='code',
                    session=session,
                    task_label='pair phone',
                    service_label='phone',
                    account_label='fold',
                    target_id=browser_auth.PHONE_ID,
                    origin='https://example.test',
                    phone_guard=lambda value: True,
                    fold_setup=True,
                )

        with self.assertRaises(browser_auth.AuthRefused) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.code, 'fold_setup_open')
        self.assertIn('A phone setup request for Alex is already open.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_fold_pairing_required_uses_configured_owner_name(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
            err = browser_fold.FoldPhone.pairing_required()
        self.assertEqual(err.code, 'phone_adb')
        self.assertIn('A pairing code from Alex is needed to pair the phone.', str(err))
        self.assertNotIn('j3w1', str(err))

    def test_fold_setup_adb_open_setup_uses_configured_owner_name(self):
        phone = object.__new__(browser_fold.FoldPhone)
        phone.route = 'adb'
        phone._has_open_setup = lambda: True

        async def run():
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
                await phone.tool(object(), {'action': 'setup_adb', 'phone': browser_fold.FOLD})

        with self.assertRaises(Refused) as ctx:
            asyncio.run(run())
        self.assertIn('A phone setup request for Alex is already open.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_fold_setup_adb_auth_refused_open_setup_uses_configured_owner_name(self):
        phone = object.__new__(browser_fold.FoldPhone)
        phone.route = 'adb'
        phone._has_open_setup = lambda: False
        phone.view_for = lambda s: types.SimpleNamespace(closed=False)
        phone.adb = types.SimpleNamespace(stop=lambda: None, paired=lambda: False)
        phone.vnc = None
        phone.spec = types.SimpleNamespace(origin='https://example.test')

        async def fake_run_input(view, target, fn, arrival=None):
            return await fn()

        phone.control = types.SimpleNamespace(
            epoch=1,
            lease='L',
            tick=lambda: None,
            release=lambda v: None,
            run_input=fake_run_input,
        )

        async def fake_tailscale(check_admitted):
            return True

        async def fake_register(**kwargs):
            raise browser_auth.AuthRefused('fold_setup_open', 'already open')

        phone._tailscale_reachable = fake_tailscale
        phone.auth = types.SimpleNamespace(register=fake_register)

        async def run():
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
                await phone.tool(object(), {'action': 'setup_adb', 'phone': browser_fold.FOLD})

        with self.assertRaises(Refused) as ctx:
            asyncio.run(run())
        self.assertIn('A phone setup request for Alex is already open.', str(ctx.exception))
        self.assertNotIn('j3w1', str(ctx.exception))

    def test_fold_adb_select_device_and_connect_auth_error_use_configured_owner_name(self):
        adb = object.__new__(browser_fold_adb.FoldAdb)
        adb.serial = None
        adb.auth_denied = True
        adb.transport_reason = None
        adb.daemon_stderr = None
        adb.process = None
        adb.token = None
        adb.ready_token = None
        adb.connect_failure = None

        async def fake_bridge(port, *, on_stage=None, require_tls=False):
            return '127.0.0.1:5555'

        async def fake_host_reply(cmd):
            return b'failed to authenticate to 127.0.0.1:5555'

        adb.bridge = fake_bridge
        adb.host_reply = fake_host_reply
        adb.read_auth_trace = lambda: None

        async def run_select():
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
                await adb.select_device(37000, require_tls=True)

        with self.assertRaises(Refused) as ctx1:
            asyncio.run(run_select())
        self.assertIn('A pairing code from Alex is needed to pair again.', str(ctx1.exception))
        self.assertNotIn('j3w1', str(ctx1.exception))

        async def fake_start_server(*, observe_auth=False):
            return None

        async def fake_select_device(port, *, on_stage=None, require_tls=False):
            return False

        adb.start_server = fake_start_server
        adb.select_device = fake_select_device
        adb.stop = lambda: None

        async def run_connect():
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
                await adb.connect(port=37000)

        with self.assertRaises(Refused) as ctx2:
            asyncio.run(run_connect())
        self.assertIn('A pairing code from Alex is needed to pair again.', str(ctx2.exception))
        self.assertNotIn('j3w1', str(ctx2.exception))

    def test_mcp_initialize_instructions_use_configured_linux_user(self):
        conn = object.__new__(browser_mcp.McpConnection)
        conn.client = {}
        conn.ctl = types.SimpleNamespace(
            config=types.SimpleNamespace(
                instance=types.SimpleNamespace(mcp_name='om-browser', title='OM Browser'),
            ),
        )

        async def run():
            with patch.object(om_settings, 'core_snapshot', return_value=_second_owner()):
                return await conn._dispatch('initialize', {'protocolVersion': '2025-11-25'}, 1)

        reply = asyncio.run(run())
        self.assertIn('(alex profile)', reply['instructions'])
        self.assertNotIn('j3w1', reply['instructions'])


if __name__ == '__main__':
    unittest.main()
