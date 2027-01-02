"""Mocked tests for WP-3.1': declared browser scope, AGY identity, browser_guide topics,
launch-layer MCP scoping, 2-stage quota/Codex-reserve/paused_agents/WIP(handoff),
FF-2 Director <=2 KB state card hooks, and FR-2 timer intervals.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import io
import json
import os
import pathlib
import socket
import stat
import struct
import subprocess
import tempfile
import time
import types
import unittest
from importlib import machinery, util
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401
from support import ROOT

import om_browser_ctl.peers as peers
import om_browser_ctl.policy as policy
import om_browser_instances as instances
import om_coordinator_launch as launch
import om_director_card as director_card
from om_work import status as om_status
import om_pod_reads as pod_reads
import om_quota_handoff as qh
import om_roles_thin as roles

ADAPTER_PATH = ROOT / 'kit/bin/om-browser-mcp'


def _load_adapter():
    loader = machinery.SourceFileLoader('om_browser_mcp_wp31', str(ADAPTER_PATH))
    spec = util.spec_from_loader(loader.name, loader)
    module = util.module_from_spec(spec)
    loader.exec_module(module)
    return module


mcp_adapter = _load_adapter()


class AgyIdentityAndDeclaredScopeTests(unittest.TestCase):
    def test_agent_name_recognizes_antigravity_over_orca_codex_home(self):
        base_orca = {'ORCA_CODEX_HOME': '/tmp/orca-codex', 'ORCA_TERMINAL_HANDLE': 'term_1'}
        for extra in (
            {'ANTIGRAVITY_AGENT': '1'},
            {'ANTIGRAVITY_CONVERSATION_ID': 'conv-1'},
            {'ANTIGRAVITY_APP_DATA_DIR': '/tmp/agy'},
            {'AI_AGENT': 'agy'},
            {'AI_AGENT': 'antigravity'},
            {'ORCA_AGENT_IDENTITY': 'antigravity'},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(mcp_adapter.agent_name({**base_orca, **extra}, parent_comm='bash'), 'antigravity')
        # The owner environment turns agy's self-updater off for every process: never an identity.
        off = {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}
        self.assertEqual(mcp_adapter.agent_name({**base_orca, **off, 'CLAUDECODE': '1'}, parent_comm='claude'), 'claude-code')
        self.assertEqual(mcp_adapter.agent_name({**base_orca, **off}, parent_comm='codex'), 'codex')
        self.assertEqual(mcp_adapter.agent_name(off, parent_comm='bash'), '')
        # Live agy MCP child has ORCA_CODEX_HOME but no ANTIGRAVITY_* env vars; parent comm identifies it.
        self.assertEqual(mcp_adapter.agent_name(base_orca, parent_comm='agy'), 'antigravity')
        self.assertEqual(mcp_adapter.agent_name(base_orca, parent_comm='antigravity'), 'antigravity')
        # Non-agy agents remain intact.
        self.assertEqual(mcp_adapter.agent_name({**base_orca, 'CLAUDECODE': '1'}, parent_comm='claude'), 'claude-code')
        self.assertEqual(mcp_adapter.agent_name({**base_orca, 'CODEX_THREAD_ID': 't1'}, parent_comm='codex'), 'codex')
        self.assertEqual(mcp_adapter.agent_name(base_orca, parent_comm='codex'), 'codex')
        self.assertEqual(mcp_adapter.agent_name({'HERMES_HOME': '/tmp/h'}, parent_comm='python3'), 'hermes')
        self.assertEqual(mcp_adapter.agent_name({}, parent_comm='bash'), '')

    def test_declared_scope_takes_most_restrictive_and_fails_closed(self):
        self.assertIsNone(mcp_adapter.declared_scope({}))
        self.assertEqual(mcp_adapter.declared_scope({'OM_BROWSER_SCOPE': 'readonly'}), 'readonly')
        self.assertEqual(mcp_adapter.declared_scope({'OM_BROWSER_SCOPE': 'full'}, cli_scope='readonly'), 'readonly')
        self.assertEqual(mcp_adapter.declared_scope({'OM_BROWSER_SCOPE': 'none'}, cli_scope='full'), 'none')
        self.assertEqual(mcp_adapter.declared_scope({'OM_BROWSER_SCOPE': 'bogus'}), 'none')
        msg = mcp_adapter.hello({'OM_BROWSER_SCOPE': 'readonly', 'OM_BROWSER_ROLE': 'Analyst',
                                 'ANTIGRAVITY_AGENT': '1'})
        self.assertEqual(msg['hints']['agent'], 'antigravity')
        self.assertEqual(msg['hints']['scope'], 'readonly')
        self.assertEqual(msg['hints']['identity']['role'], 'Analyst')

    def test_effective_scope_never_escalates_above_kernel_principal(self):
        self.assertEqual(peers.effective_scope('orca_agent', None), 'full')
        self.assertEqual(peers.effective_scope('orca_agent', 'readonly'), 'readonly')
        self.assertEqual(peers.effective_scope('orca_agent', 'none'), 'none')
        self.assertEqual(peers.effective_scope('orca_agent', 'invalid'), 'none')
        self.assertEqual(peers.effective_scope('relay', 'full'), 'none')
        self.assertEqual(peers.effective_scope('root', 'full'), 'none')
        self.assertEqual(peers.effective_scope('unknown_principal', 'full'), 'none')

    def test_scope_refusal_blocks_all_writes_and_sends_when_readonly_or_none(self):
        for tool, args in (
            ('browser_status', {}),
            ('browser_guide', {}),
            ('browser_snapshot', {}),
            ('browser_tabs', {'action': 'list'}),
            ('browser_downloads', {'action': 'list'}),
            ('browser_lease', {'action': 'status'}),
            ('browser_desktop', {'action': 'screenshot'}),
            ('browser_extension', {'action': 'list'}),
            ('browser_phone', {'action': 'screenshot'}),
            ('browser_cdp', {'target': 'T1', 'method': 'Network.getCookies'}),
        ):
            self.assertIsNone(policy.scope_refusal('readonly', tool, args), f'readonly should allow {tool}')

        for tool, args in (
            ('browser_click', {'target': 'e1'}),
            ('browser_type', {'target': 'e1', 'text': 'hi'}),
            ('browser_navigate', {'url': 'https://example.test'}),
            ('browser_evaluate', {'function': '() => 1'}),
            ('browser_tabs', {'action': 'new'}),
            ('browser_console_clear', {}),
            ('browser_network_clear', {}),
            ('browser_login', {'tab': 'T1'}),
            ('browser_cert_accept', {'tab': 'T1'}),
            ('browser_request_control', {'purpose': 'x'}),
            ('browser_lease', {'action': 'acquire'}),
            ('browser_desktop', {'action': 'click', 'x': 1, 'y': 1}),
            ('browser_extension', {'action': 'load', 'path': '/tmp/x'}),
            ('browser_phone', {'action': 'tap', 'x': 1, 'y': 1}),
            ('browser_cdp', {'target': 'T1', 'method': 'Runtime.evaluate'}),
        ):
            self.assertIsNotNone(policy.scope_refusal('readonly', tool, args), f'readonly must refuse {tool}')
            self.assertIsNotNone(policy.scope_refusal('none', tool, args), f'none must refuse {tool}')

        self.assertIsNone(policy.scope_refusal('none', 'browser_status', {}))
        self.assertIsNone(policy.scope_refusal('none', 'browser_guide', {}))
        self.assertIsNotNone(policy.scope_refusal('none', 'browser_snapshot', {}))

    def test_controller_enforces_and_audits_declared_readonly_scope(self):
        from test_browser_controller import Harness, fast_engine, refusal, run

        async def body(h):
            # Connect an orca_agent declaring readonly scope (strictest of top-level and hint wins, A8).
            c = await h.client('orca_agent')
            reply = await c.call({'v': 1, 'op': 'mcp.hello', 'client': {'name': 'om-browser-mcp'},
                                  'scope': 'full', 'hints': {'agent': 'antigravity', 'scope': 'readonly'}})
            self.assertTrue(reply['ok'])
            self.assertEqual(reply['scope'], 'readonly')
            self.assertFalse((await c.tool('browser_status')).get('isError'))
            self.assertFalse((await c.tool('browser_guide')).get('isError'))
            for name, args in (
                ('browser_click', {'target': 'e1'}),
                ('browser_tabs', {'action': 'new'}),
                ('browser_login', {'tab': 'T1'}),
            ):
                self.assertEqual(refusal(await c.tool(name, args)), 'scope_refused', name)
            journal = (h.config.state / 'journal.jsonl').read_text()
            self.assertIn('"outcome": "refused:scope_refused"', journal)
            self.assertIn('antigravity', journal)

        async def wrapper():
            h = Harness()
            with fast_engine():
                await h.start()
                try:
                    await body(h)
                finally:
                    await h.stop()

        run(wrapper())

    def test_controller_tool_list_filters_by_declared_scope(self):
        from test_browser_controller import Harness, fast_engine, run

        self.assertFalse(policy.tool_visible_in_scope('none', 'browser_status'))
        self.assertFalse(policy.tool_visible_in_scope('invalid', 'browser_status'))
        self.assertTrue(policy.tool_visible_in_scope('readonly', 'browser_status'))
        self.assertTrue(policy.tool_visible_in_scope('readonly', 'browser_snapshot'))
        self.assertTrue(policy.tool_visible_in_scope('readonly', 'browser_tabs'))
        self.assertFalse(policy.tool_visible_in_scope('readonly', 'browser_click'))
        self.assertFalse(policy.tool_visible_in_scope('readonly', 'browser_login'))
        self.assertFalse(policy.tool_visible_in_scope('readonly', 'browser_console_clear'))
        self.assertTrue(policy.tool_visible_in_scope('full', 'browser_click'))

        async def body(h):
            c_none = await h.client('orca_agent')
            await c_none.call({'v': 1, 'op': 'mcp.hello', 'client': {'name': 'om-browser-mcp'},
                               'hints': {'agent': 'codex', 'scope': 'none'}})
            none_tools = (await c_none.request('tools/list'))['result']['tools']
            self.assertEqual(none_tools, [])

            c_ro = await h.client('orca_agent')
            await c_ro.call({'v': 1, 'op': 'mcp.hello', 'client': {'name': 'om-browser-mcp'},
                             'hints': {'agent': 'antigravity', 'scope': 'readonly'}})
            ro_names = {t['name'] for t in (await c_ro.request('tools/list'))['result']['tools']}
            self.assertIn('browser_status', ro_names)
            self.assertIn('browser_guide', ro_names)
            self.assertIn('browser_lease', ro_names)
            self.assertIn('browser_cdp', ro_names)
            self.assertNotIn('browser_login', ro_names)
            self.assertNotIn('browser_cert_accept', ro_names)
            self.assertNotIn('browser_request_control', ro_names)
            self.assertNotIn('browser_click', ro_names)

            c_full = await h.client('orca_agent')
            await c_full.call({'v': 1, 'op': 'mcp.hello', 'client': {'name': 'om-browser-mcp'},
                               'hints': {'agent': 'antigravity', 'scope': 'full'}})
            full_names = {t['name'] for t in (await c_full.request('tools/list'))['result']['tools']}
            self.assertIn('browser_login', full_names)
            self.assertIn('browser_request_control', full_names)

        async def wrapper():
            h = Harness()
            with fast_engine():
                await h.start()
                try:
                    await body(h)
                finally:
                    await h.stop()

        run(wrapper())


# The agent process: it starts the real adapter as its own child, as every provider does.
AGENT = """import subprocess, sys
sys.exit(subprocess.call(['/usr/bin/python3', '-IB', '-c', sys.argv[1], *sys.argv[2:]]))"""
ADAPTER = """import sys
from importlib import machinery, util
path, sock, name = sys.argv[1:]
loader = machinery.SourceFileLoader('adapter', path)
adapter = util.module_from_spec(util.spec_from_loader('adapter', loader))
loader.exec_module(adapter)
sys.exit(adapter.Adapter(path=sock, instance=adapter.instances.get(name)).run())"""


class BrowserGuideTopicTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / 'kit/browser/guide.md').read_text()

    def test_default_index_is_compact_under_1536_bytes_and_lists_all_sections(self):
        index = policy.render_guide(self.text)
        self.assertIn('# OM Browser guide', index)
        self.assertLessEqual(len(index.encode('utf-8')), 1536)
        _, sections = policy.guide_sections(self.text)
        self.assertGreaterEqual(len(sections), 10)
        for sec in sections:
            self.assertIn(f"`{sec['slug']}`", index)

    def test_topic_returns_only_requested_section_and_all_returns_full_guide(self):
        full = policy.render_guide(self.text, 'all')
        self.assertEqual(full, self.text)
        logins = policy.render_guide(self.text, 'logins')
        self.assertIn('## Logins, 2FA and masking', logins)
        self.assertNotIn('## Phones and Android apps', logins)
        self.assertEqual(policy.render_guide(self.text, '2fa'), logins)
        dialogs = policy.render_guide(self.text, 'dialog')
        self.assertIn('## Dialogs', dialogs)
        self.assertLess(len(dialogs), len(self.text) // 4)
        with self.assertRaises(ValueError):
            policy.render_guide(self.text, 'nonexistent-topic')


class LaunchLayerMcpScopingTests(unittest.TestCase):
    def test_lead_denies_browser_mcp_on_claude_and_codex(self):
        claude_flags = roles.role_mcp_flags('lead', 'claude')
        self.assertIn('--strict-mcp-config', claude_flags)
        self.assertEqual(claude_flags[claude_flags.index('--mcp-config') + 1], '{"mcpServers":{}}')
        self.assertEqual(claude_flags[claude_flags.index('--disallowed-tools') + 1],
                         'mcp__om-browser')
        codex_flags = roles.role_mcp_flags('lead', 'codex')
        self.assertEqual(codex_flags, [
            '--config', 'mcp_servers.om-browser.enabled=false',
        ])

    def test_director_denies_browser_and_has_no_mcp_servers(self):
        claude_flags = roles.role_mcp_flags('director', 'claude')
        self.assertIn('--strict-mcp-config', claude_flags)
        cfg = json.loads(claude_flags[claude_flags.index('--mcp-config') + 1])
        self.assertEqual(cfg, {'mcpServers': {}})
        disallowed = set(claude_flags[claude_flags.index('--disallowed-tools') + 1].split(','))
        self.assertIn('mcp__om-browser', disallowed)
        self.assertEqual(disallowed, {'mcp__om-browser'})

        codex_flags = roles.role_mcp_flags('director', 'codex')
        self.assertIn('mcp_servers.om-browser.enabled=false', codex_flags)
        self.assertEqual(codex_flags, ['--config', 'mcp_servers.om-browser.enabled=false'])

    def test_non_mcp_profiles_disable_browser_mcp_at_launch(self):
        codex_argv, codex_env = launch.profile_launch_argv(
            'codex', '/fixture/codex', 'gpt-6.2-sol', 'high', mcp=False, role='reviewer'
        )
        self.assertIn('mcp_servers.om-browser.enabled=false', codex_argv)
        self.assertEqual(codex_env['OM_BROWSER_SCOPE'], 'none')
        self.assertTrue(launch.allowed_argv(codex_argv))

        claude_argv, claude_env = launch.profile_launch_argv(
            'claude', '/fixture/claude', 'claude-sonnet-5-5', 'high', mcp=False, role='builder'
        )
        self.assertIn('--strict-mcp-config', claude_argv)
        self.assertEqual(claude_argv[claude_argv.index('--mcp-config') + 1], '{"mcpServers":{}}')
        self.assertEqual(claude_env['OM_BROWSER_SCOPE'], 'none')

        agy_argv, agy_env = launch.profile_launch_argv(
            'antigravity', '/fixture/agy', 'gemini-4-neon', 'medium', mcp=False, role='scout'
        )
        self.assertEqual(agy_argv, ['/fixture/agy', '--model', 'gemini-4-neon-medium'])
        self.assertEqual(agy_env['OM_BROWSER_SCOPE'], 'none')
        self.assertEqual(agy_env['OM_BROWSER_ROLE'], 'Scout')

        agy_mcp_argv, agy_mcp_env = launch.profile_launch_argv(
            'antigravity', '/fixture/agy', 'gemini-4-neon', 'medium', mcp=True, role='scout'
        )
        self.assertEqual(agy_mcp_env['OM_BROWSER_SCOPE'], 'full')

    def test_allowed_argv_accepts_all_four_codex_forms_and_rejects_wrong_flag(self):
        base = [
            '/fixture/codex', '--model', 'gpt-6.2-sol', '--config', 'model_reasoning_effort="high"',
            '--config', 'tui.status_line=' + json.dumps(launch.FOOTER),
        ]
        session_id = '11111111-2222-3333-4444-555555555555'
        start_with_flags = [*base, *launch.CODEX_NO_MCP_FLAGS]
        resume_no_flags = ['/fixture/codex', 'resume', session_id, *base[1:]]
        resume_with_flags = ['/fixture/codex', 'resume', session_id, *base[1:], *launch.CODEX_NO_MCP_FLAGS]
        self.assertTrue(launch.allowed_argv(base))
        self.assertTrue(launch.allowed_argv(start_with_flags))
        self.assertTrue(launch.allowed_argv(resume_no_flags))
        self.assertTrue(launch.allowed_argv(resume_with_flags))
        wrong = ('--config', 'mcp_servers.other.enabled=false')
        self.assertFalse(launch.allowed_argv([*base, *wrong]))
        self.assertFalse(launch.allowed_argv(['/fixture/codex', 'resume', session_id, *base[1:], *wrong]))


class QuotaHandoffTests(unittest.TestCase):
    NOW = 1_790_000_000.0

    def test_both_zero_monitor_sweep_sends_no_pause_notice_or_run_mail_and_loads_legacy_state(self):
        """#655: production om_monitor.main(['sweep']) sends no pause notice or Run mail on both-zero; old state loads."""
        import contextlib
        import io
        import om_admin_store as st
        import om_core as core
        import om_monitor as mon
        from om_orca_quota import read_quota

        now = self.NOW
        raw = json.loads((ROOT / 'tests/fixtures/orca-account-quota.json').read_text())
        limits = raw['result']['rateLimits']
        for pool in ('codex', 'antigravity'):
            limits[pool]['updatedAt'] = int(now * 1000)
        limits['codex']['weekly'].update(usedPercent=100, resetsAt=int((now + 3600) * 1000))
        gemini = next(bucket for bucket in limits['antigravity']['buckets']
                      if bucket['group'] == 'Gemini Models' and bucket['windowMinutes'] == 10080)
        gemini.update(usedPercent=100, resetsAt=int((now + 3600) * 1000))

        telegram, mail = [], []
        lead = str(core.WORKTREES / 'os' / 'lead')
        coordinator = str(core.WORKTREES / 'os' / 'fixes')
        paths = {'run_lead': lead, 'run_coordinator': coordinator}

        def orca(*args, **_):
            if args[:2] == ('orchestration', 'run-show'):
                return {'ok': True, 'result': {'run': {'id': args[-1], 'coordinator_handle': 'term_' + args[-1][4:]}}}
            if args[:2] == ('terminal', 'show'):
                return {'ok': True, 'result': {'terminal': {'handle': args[-1], 'connected': True,
                            'worktreePath': paths['run_' + args[-1][5:]]}}}
            if args[:2] == ('orchestration', 'send'):
                mail.append(args)
                return {'ok': True, 'result': {'message': {'id': 'msg_fixture'}}}
            return {'ok': True, 'result': {}}

        def relay(req):
            if req.get('op') == 'notice.send':
                telegram.append(req)
            return {'ok': True, 'message_id': 10}

        native = types.SimpleNamespace(
            orca=orca,
            pod_objectives=lambda **_: [
                pod_reads.Row('impl', 'os', worktree=coordinator, run='run_coordinator', target='train'),
            ],
            pod_overlay_end=lambda *a, **kw: {'ok': True},
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(setup={'release': '5.0.108'}, mode='normal'))
            mon.enable(store, by='test')
            store.update_state(lambda s: s['monitoring'].update(investigate=False))
            monitor_root = root / 'monitor'
            monitor_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Pre-seed legacy #636 state keys alongside existing quota_handoff state.
            st.write_atomic(monitor_root / 'state.json', st.canonical({
                'schema': mon.SCHEMA,
                'implementation_quota_last': {'status': 'both_zero', 'episode': 'deadbeef1234', 'telegram': 'sent'},
                'quota_handoff': {
                    'paused_providers': {'claude': {'stage': 'drained'}},
                    'implementation': {'id': 'deadbeef1234', 'telegram': 'sent', 'runs': {'run_lead': 'sent'}},
                    'implementation_resume': {'id': 'deadbeef1234', 'telegram': 'pending', 'runs': {}},
                },
            }))
            snapshot = read_quota(now=now, state_dir=monitor_root, cache_ttl_s=0,
                                  record_history=False, runner=lambda: raw)
            self.assertEqual(snapshot['pools']['codex']['weekly']['remaining_percent'], 0.0)
            self.assertEqual(snapshot['pools']['agy-gemini']['weekly']['remaining_percent'], 0.0)

            real_monitor = mon.Monitor
            created = []

            def make_monitor(*, store=None, **kw):
                instance = real_monitor(
                    root=monitor_root, store=store, clock=lambda: now, relay=relay,
                    collectors={'world': lambda: {'findings': [], 'covers': [], 'context': {}}},
                    admin=lambda: types.SimpleNamespace(reconcile=lambda: [], announce_pending=lambda: None),
                    who=lambda: {'kind': 'monitor', 'peer': 'monitor', 'unit': 'om-monitor.service'},
                    systemctl=lambda argv: (0, ''), held=lambda paths: set(), watch_upkeep=lambda t: {},
                    quota_upkeep=lambda *a, **kw: {'status': 'claude-fixture'},
                    status_refresh=lambda *a, **kw: {'status': 'fixture'},
                    **kw,
                )
                created.append(instance)
                return instance

            buf = io.StringIO()
            with (patch('os.geteuid', return_value=0),
                  patch.object(mon.st, 'Store', return_value=store),
                  patch.object(mon, 'Monitor', side_effect=make_monitor),
                  patch('om_admin_fam_pod.Native', return_value=native),
                  patch('om_orca_quota.read_quota', return_value=snapshot),
                  patch('om_roles_thin.role_reservations', return_value=[
                      {'role': 'lead', 'state': 'running', 'run': 'run_lead', 'worktree': lead,
                       'terminal': 'term_lead'}]),
                  contextlib.redirect_stdout(buf)):
                rc = mon.main(['sweep'])

            self.assertEqual(rc, 0)
            self.assertEqual(len(created), 1)
            state = created[0].load()
            self.assertEqual((telegram, mail), ([], []))
            self.assertNotIn('implementation_quota_last', state)
            self.assertNotIn('implementation', state.get('quota_handoff', {}))
            self.assertNotIn('implementation_resume', state.get('quota_handoff', {}))
            self.assertEqual(state['quota_handoff']['paused_providers'], {'claude': {'stage': 'drained'}})
            self.assertEqual(state['quota_handoff_last'], {'status': 'claude-fixture'})
            self.assertNotIn('implementation_quota', mon.status(state))
            self.assertFalse(hasattr(real_monitor, 'implementation_quota'))
            for removed in ('implementation_quota', 'implementation_route_paused',
                            'implementation_profiles', 'implementation_stop_text', 'implementation_episode'):
                self.assertFalse(hasattr(qh, removed), removed)

    def test_codex_at_zero_stays_eligible_and_preserves_ambiguous_holds(self):
        now = self.NOW
        records = {'paused_providers': {
            'codex': {'stage': 'paused', 'episode': 'pause:codex:old', 'resets_at': now - 60},
        }}
        for remaining in (16, 15, 3, 1, 0):
            for paused, drained in ((False, False), (True, False), (False, True)):
                with self.subTest(remaining=remaining, paused=paused, drained=drained):
                    read_cfg, _, calls, _, pod_state = self._make_fake_pod_env(clock=lambda: now)
                    if paused:
                        pod_state['paused']['codex'] = {'owner': None, 'reason': 'quota pause', 'until': None, 'ttl': None}
                    if drained:
                        pod_state['drained']['codex'] = {'owner': None, 'reason': 'quota drain', 'until': None, 'ttl': None}
                    codex_usage = {'projects': [{'windows': {
                        'seven_day': {'used_percent': 100 - remaining, 'resets_at': now + 86400},
                        'five_hour': {'used_percent': 100, 'resets_at': now + 3600},
                    }}]}
                    result = qh.upkeep(
                        None, records, codex_usage=codex_usage, now=now, pod_config_reader=read_cfg,
                        runner=lambda argv: self.fail(f'unexpected Pod command: {argv}'),
                    )
                    assessed = result['assessments']['codex']
                    self.assertEqual(assessed['weekly_remaining_percent'], remaining)
                    self.assertNotIn('reserve_for_reviews', assessed)
                    self.assertEqual(assessed['stage'], 'healthy')
                    self.assertEqual(result['actions'], [])
                    self.assertEqual(calls, [])
                    self.assertEqual('codex' in result['paused'], paused)
                    self.assertEqual('codex' in result['soft_drained'], drained)
                    self.assertEqual(records['paused_providers']['codex']['episode'], 'pause:codex:old')

    def test_removed_dead_handoff_helpers_and_no_blind_heuristics_or_claude_reserve(self):
        now = 1_700_000_000.0
        # Blind AGY refusal-detection heuristics and callerless fallback helpers are removed (#419).
        self.assertFalse(hasattr(qh, 'should_trigger_agy_handoff'))
        self.assertFalse(hasattr(qh, 'AGY_REFUSAL_COUNT'))
        self.assertFalse(hasattr(qh, 'AGY_REFUSAL_WINDOW_S'))
        self.assertFalse(hasattr(qh, 'allow_fallback'))
        self.assertFalse(hasattr(qh, 'manual_agy_handoff'))
        self.assertFalse(hasattr(qh, 'select_rescue_lead'))
        # Max 2 auto-handoffs per objective still holds for metered providers.
        self.assertTrue(qh.can_auto_handoff(0))
        self.assertTrue(qh.can_auto_handoff(1))
        self.assertFalse(qh.can_auto_handoff(2))
        # Auto reconciliation never auto-pauses or auto-unpauses unmetered antigravity.
        calls, notices, state = [], [], {}
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})
        class FakeRecords:
            def snapshot(self):
                return state
            def _change(self, fn):
                return fn(state)
        records = FakeRecords()
        runner = lambda argv: (calls.append(argv), (0, b'ok', b''))[1]
        qh.reconcile_paused_agents(admin, records, {'antigravity': {'stage': 'hard_handoff'}},
                                   paused_now=[], runner=runner, now=now + 5)
        self.assertEqual(len(calls), 0)
        # Claude has no reserve: 14% and 1% are healthy, whatever the five-hour window says; only empty hands off.
        self.assertFalse(hasattr(qh, 'dual_exhaustion_policy'))
        for used, stage in ((86.0, 'healthy'), (99.0, 'healthy'), (100.0, 'hard_handoff')):
            assessed = qh.assess_claude({'reading': {'observed_at': now - 5, 'windows': {
                'seven_day': {'used_percentage': used, 'resets_at': now + 86400},
                'five_hour': {'used_percentage': 96.0, 'resets_at': now + 3600},
            }}}, now=now)
            self.assertEqual(assessed['stage'], stage)

    def test_om_status_codex_weekly_only(self):
        self.assertFalse(hasattr(om_status, '_five_hour_quota'))
        at = om_status.dt.datetime(2026, 11, 20, 10, tzinfo=om_status.CHINA)
        now = at.timestamp()
        week_reset = int(now + 3 * 86400)
        fh_reset = int(now + 3 * 3600)
        place = str(om_status.c.WORKTREES / 'os' / 'fixture')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            folder = root / at.strftime('%Y/%m/%d')
            folder.mkdir(parents=True)
            sid = '11111111-2222-3333-4444-000000000001'
            path = folder / f'rollout-2026-11-20T10-00-00-{sid}.jsonl'
            rows = [
                {'type': 'session_meta', 'payload': {'id': sid, 'cwd': place}},
                {'type': 'event_msg', 'timestamp': at.isoformat(), 'payload': {
                    'type': 'token_count',
                    'rate_limits': {
                        'limit_id': 'codex',
                        'primary': {'window_minutes': 300, 'used_percent': 82.0, 'resets_at': fh_reset},
                        'secondary': {'window_minutes': 10080, 'used_percent': 88.0, 'resets_at': week_reset},
                    },
                }},
            ]
            path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            owner = path.stat().st_uid
            usage = om_status.workboard_usage({}, root, {'os'}, now + 60, owner=owner)
            codex_provider, = [p for p in usage['providers'] if p['provider'] == 'codex']
            self.assertNotIn('reserve_for_reviews', codex_provider)
            self.assertNotIn('five_hour', codex_provider)

    def test_paused_agents_reconcile_and_pod_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / 'config.yaml'
            cfg.write_text('schema: pod/v2\npaused_agents: [antigravity, claude]\n')
            self.assertEqual(qh.read_paused_agents(cfg), ['antigravity', 'claude'])
        parsed = pod_reads.routes({
            'status': 'ok',
            'enabled': ['codex/gpt-6.2-sol/high'],
            'preferred': 'codex/gpt-6.2-sol/high',
            'pinned': None,
            'paused_agents': ['antigravity'],
        })
        self.assertEqual(parsed.paused_agents, frozenset({'antigravity'}))

        calls = []
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})
        state = {}
        class FakeRecords:
            def snapshot(self):
                return state
            def _change(self, fn):
                return fn(state)
        records = FakeRecords()
        runner = lambda argv: (calls.append(argv), (0, b'ok', b''))[1]
        now = 1_700_000_000.0
        # FB-5: quota_handoff_upkeep is in om_quota_handoff.upkeep() and om_work_monitor is deleted (R2).
        self.assertFalse((ROOT / 'kit/lib/om_work_monitor.py').exists())
        def reading(used, at=now, reset=now + 3600):
            return {'reading': {'observed_at': at - 5, 'windows': {
                'seven_day': {'used_percentage': used, 'resets_at': reset}}}}
        # Little quota left is still quota: no drain, pause or notice at 3%, 1% or below.
        for used in (85.0, 97.5, 99.0, 99.5):
            res = qh.upkeep(admin, records, reading(used), paused_now=[], runner=runner, now=now)
            self.assertEqual(res['assessments']['claude']['stage'], 'healthy')
        self.assertEqual((calls, notices), ([], []))
        # Empty -> `pod models --pause claude`.
        res = qh.upkeep(admin, records, reading(100.0), paused_now=[], runner=runner, now=now)
        self.assertEqual(res['assessments']['claude']['stage'], 'hard_handoff')
        self.assertEqual(calls, [['pod', 'models', '--pause', 'claude']])
        self.assertEqual(len(notices), 1)
        # Still empty keeps the pause; any fresh headroom lifts OS's own pause and notifies once.
        qh.upkeep(admin, records, reading(100.0, now + 10), paused_now=['claude'], runner=runner, now=now + 10)
        self.assertEqual(len(calls), 1)
        qh.upkeep(admin, records, reading(96.0, now + 20), paused_now=['claude'], runner=runner, now=now + 20)
        self.assertEqual(calls[-1], ['pod', 'models', '--unpause', 'claude'])
        self.assertEqual((len(calls), len(notices), state['paused_providers']), (2, 2, {}))
        # A pause OS did not set stays at the same headroom.
        qh.upkeep(admin, records, reading(96.0, now + 30), paused_now=['claude'], runner=runner, now=now + 30)
        self.assertEqual(len(calls), 2)
        # A drain an earlier release set at 3% is lifted once.
        state['paused_providers']['claude'] = {'episode': 'drain:claude:1', 'stage': 'drained', 'resets_at': now + 3600}
        for at in (now + 40, now + 50):
            qh.upkeep(admin, records, reading(98.0, at), paused_now=[], runner=runner, now=at)
        self.assertEqual(calls[2:], [['pod', 'models', '--unpause', 'claude']])
        self.assertEqual(state['paused_providers'], {})
        # With Pod's holds read: no drain, or one with an owner, drops only the stale record; an unowned drain is lifted.
        for drained, meta, lifted in (([], {}, False), (['claude'], {'claude': {'agent': 'claude', 'owner': 'director'}}, False),
                                      (['claude'], {}, True)):
            with self.subTest(drained=drained, meta=meta):
                calls.clear(), notices.clear()
                state['paused_providers']['claude'] = {'episode': 'drain:claude:1', 'stage': 'drained',
                                                       'resets_at': now + 3600}
                holds = {'ok': True, 'paused_agents': [], 'soft_drained_agents': drained,
                         'paused_meta': {}, 'soft_drained_meta': meta}
                with patch.object(qh, 'parse_pod_config_holds', return_value=holds):
                    qh.upkeep(admin, records, reading(98.0, now + 60), runner=runner, now=now + 60,
                              pod_config_reader=lambda: {})
                self.assertEqual(calls, [['pod', 'models', '--unpause', 'claude']] if lifted else [])
                self.assertEqual(len(notices), int(lifted))
                self.assertEqual(state['paused_providers'], {})

    def test_monitor_sweep_invokes_quota_handoff_upkeep(self):
        """Regression test (FB-5): fails if om_monitor.Monitor.sweep() does not invoke om_quota_handoff.upkeep()."""
        import om_admin_store as st
        import om_claude_usage as claude
        import om_monitor as mon

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(
                setup={'release': '4.6.312', 'at': '2026-11-26T00:00:00+00:00'}, mode='normal',
            ))
            mon.enable(store, by='test')
            store.update_state(lambda s: s['monitoring'].update(investigate=False))

            now = [1_790_000_000.0]
            notices = []
            pod_calls = []
            paused_cfg = root / 'pod-config.yaml'
            paused_cfg.write_text('schema: pod/v2\npaused_agents: []\n')

            def fake_relay(req):
                if req['op'] == 'notice.send':
                    notices.append(req)
                    return {'ok': True, 'message_id': len(notices)}
                return {'ok': True}

            weekly_reset = now[0] + 3600
            weekly_used = [86.0]

            def read_claude():
                # Like the owner observation unit, record receipt after the sweep starts.
                now[0] += 2
                if weekly_used[0] is None:
                    return claude._reading('unknown', 'timeout')
                return claude._reading('observed', received_at=now[0], windows={
                    'seven_day': {'used_percentage': weekly_used[0], 'resets_at': weekly_reset},
                    'five_hour': {'used_percentage': 100.0, 'resets_at': now[0] + 900},
                })

            monitor = mon.Monitor(
                root=root / 'monitor',
                store=store,
                collectors={'world': lambda: {'findings': [], 'covers': [], 'context': {}}},
                relay=fake_relay,
                admin=lambda: types.SimpleNamespace(reconcile=lambda: [], announce_pending=lambda: None),
                who=lambda: {'kind': 'monitor', 'peer': 'monitor', 'unit': 'om-monitor.service'},
                systemctl=lambda argv: (0, ''),
                clock=lambda: now[0],
                held=lambda paths: set(),
                watch_upkeep=lambda t: {},
                status_refresh=lambda *a, **kw: {'status': 'fixture'},
                pod_config_reader=lambda: {
                    'path': str(paused_cfg), 'status': 'ok',
                    'paused_agents': qh.read_paused_agents(paused_cfg), 'soft_drained_agents': [],
                },
            )
            runner = lambda argv: (pod_calls.append(argv), (0, b'ok', b''))[1]
            claude_tick = claude.tick
            with (patch.object(qh, 'POD_CONFIG_DEFAULT', paused_cfg),
                  patch.object(qh, '_default_pod_runner', side_effect=runner),
                  patch.object(claude, 'read', side_effect=read_claude),
                  patch.object(claude, 'tick', side_effect=lambda: claude_tick(clock=lambda: now[0])),
                  patch('om_orca_quota.read_quota', return_value=None),
                  patch.object(qh, 'upkeep', wraps=qh.upkeep) as upkeep_spy):
                # 14% weekly is plain headroom. An empty five-hour window has no hold effect.
                monitor.sweep()
                self.assertEqual(upkeep_spy.call_count, 1, 'om_monitor.Monitor.sweep() must call om_quota_handoff.upkeep()')
                assessed = monitor.load()['quota_handoff_last']['assessments']['claude']
                self.assertEqual(assessed['stage'], 'healthy')
                self.assertEqual(assessed['weekly_remaining_percent'], 14.0)
                self.assertNotIn('standing_seat_reserve', assessed)
                self.assertEqual(assessed['session_remaining_percent'], 0.0)
                self.assertEqual(assessed['session_resets_at'], now[0] + 900)
                self.assertEqual(pod_calls, [])

                # 2.9% and 0.9% weekly remaining -> nothing is held.
                for used in (97.1, 99.1):
                    weekly_used[0] = used
                    monitor.sweep()
                    self.assertEqual(pod_calls, [])

                # Empty -> pause
                now[0] += 600
                weekly_used[0] = 100.0
                monitor.sweep()
                self.assertEqual(pod_calls[-1], ['pod', 'models', '--pause', 'claude'])

                # 5.1% remaining while paused -> auto-unpause
                paused_cfg.write_text('schema: pod/v2\npaused_agents: [claude]\n')
                now[0] += 600
                weekly_used[0] = 94.9
                monitor.sweep()
                self.assertEqual(pod_calls[-1], ['pod', 'models', '--unpause', 'claude'])
                self.assertEqual(len(notices), 2)

                # Missing reading leaves an existing tracked pause intact, even past its recorded reset.
                weekly_used[0] = 100.0
                paused_cfg.write_text('schema: pod/v2\npaused_agents: []\n')
                monitor.sweep()
                self.assertEqual(pod_calls[-1], ['pod', 'models', '--pause', 'claude'])
                paused_cfg.write_text('schema: pod/v2\npaused_agents: [claude]\n')
                before = monitor.load()['quota_handoff']
                now[0] = weekly_reset + 1
                weekly_used[0] = None
                monitor.sweep()
                state = monitor.load()
                last = state['quota_handoff_last']
                self.assertEqual(last['assessments']['claude']['stage'], 'unknown')
                self.assertIsNone(last['assessments']['claude']['weekly_remaining_percent'])
                self.assertIsNone(last['assessments']['claude']['session_remaining_percent'])
                self.assertEqual(last['actions'], [])
                self.assertEqual(state['quota_handoff'], before)
                self.assertEqual(len(pod_calls), 3)
                self.assertEqual(len(notices), 3)

    @staticmethod
    def _make_fake_pod_env(*, path=None, clock=None):
        """Synthetic Pod native JSON state (`pod config --json` + `pod models --drain/--pause/--unpause --owner`)."""
        target_path = str(qh.POD_CONFIG_DEFAULT if path is None else path)
        state = {
            'path': target_path,
            'status': 'ok',
            'paused': {},   # agent -> {'owner': ..., 'reason': ..., 'until': ..., 'ttl': ...}
            'drained': {},  # agent -> {'owner': ..., 'reason': ..., 'until': ..., 'ttl': ...}
            'override_config': None,  # callable or literal dict/None for injecting malformed/absent responses
        }
        calls = []
        modes: list[str] = []

        def _has_meta(spec: dict) -> bool:
            return any(spec.get(k) is not None for k in ('owner', 'reason', 'until', 'ttl'))

        def _hold_dict(agent: str, spec: dict) -> dict:
            out = {'agent': agent, 'reason': spec.get('reason'), 'until': spec.get('until'), 'ttl': spec.get('ttl')}
            if spec.get('owner') is not None:
                out['owner'] = spec['owner']
            return out

        def _is_active(spec: dict) -> bool:
            until = spec.get('until')
            if until and callable(clock):
                _, until_ts = qh._parse_iso_utc(until)
                if clock() >= until_ts:
                    return False
            return True

        def read_config():
            override = state['override_config']
            if override is not None:
                return override() if callable(override) else override
            doc = {
                'path': state['path'],
                'status': state['status'],
                'enabled': ['antigravity/gemini-4-neon/high', 'codex/gpt-6.2-sol/high'],
                'preferred': None,
                'pinned': None,
                'paused_agents': list(state['paused']),
                'soft_drained_agents': list(state['drained']),
            }
            p_meta = {k: _hold_dict(k, v) for k, v in state['paused'].items() if _has_meta(v)}
            d_meta = {k: _hold_dict(k, v) for k, v in state['drained'].items() if _has_meta(v)}
            if p_meta:
                doc['paused_meta'] = p_meta
            if d_meta:
                doc['soft_drained_meta'] = d_meta
            return doc

        def hold_runner(action: str, pool: str, *, owner: str, reason: str | None = None) -> dict:
            calls.append((action, pool, owner, reason))
            mode = modes.pop(0) if modes else 'ok'
            if mode == 'fail':
                return {'ok': False, 'rc': 2, 'stdout': '', 'stderr': 'pod error token sk-' + 'Z' * 40}
            if mode == 'noop_ok':
                return {'ok': True, 'rc': 0, 'stdout': 'Saved', 'stderr': ''}
            if mode == 'timeout_before_write':
                return {'ok': False, 'rc': None, 'stdout': '', 'stderr': 'TimeoutExpired'}
            if mode == 'race_foreign':
                state['drained'][pool] = {'owner': 'other-bot', 'reason': 'foreign', 'until': None, 'ttl': None}
                return {'ok': False, 'rc': 2, 'stdout': '', 'stderr': 'pool_hold_owned'}
            if state['status'] != 'ok':
                return {'ok': False, 'rc': 2, 'stdout': '', 'stderr': 'preferences_invalid'}
            # Match Pod's native `edit.py` --owner collision check over active holds.
            for existing_map in (state['paused'], state['drained']):
                existing = existing_map.get(pool)
                if existing and _is_active(existing) and existing.get('owner') is not None and existing['owner'] != owner:
                    return {'ok': False, 'rc': 2, 'stdout': '', 'stderr': 'pool_hold_owned'}
            state['paused'].pop(pool, None)
            state['drained'].pop(pool, None)
            if action == 'pause':
                state['paused'][pool] = {'owner': owner, 'reason': reason, 'until': None, 'ttl': None}
            elif action == 'drain':
                state['drained'][pool] = {'owner': owner, 'reason': reason, 'until': None, 'ttl': None}
            if mode == 'bad_readback':
                state['override_config'] = lambda: None
                return {'ok': True, 'rc': 0, 'stdout': 'Saved', 'stderr': ''}
            if mode == 'timeout_after_write':
                return {'ok': False, 'rc': None, 'stdout': '', 'stderr': 'TimeoutExpired'}
            return {'ok': True, 'rc': 0, 'stdout': f'Saved {state["path"]}', 'stderr': ''}

        return read_config, hold_runner, calls, modes, state

    def test_monitor_sweep_enforces_independent_agy_pool_zero_and_resets(self):
        """#752 slice b: real Monitor.sweep() pauses at zero, releases independently, and records resets for #751."""
        import datetime as dt
        import om_admin_store as st
        import om_monitor as mon
        import om_orca_quota as oq

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(
                setup={'release': '5.0.144', 'at': '2026-12-03T00:00:00+00:00'}, mode='normal',
            ))
            mon.enable(store, by='test')
            store.update_state(lambda s: s['monitoring'].update(investigate=False))

            t0 = dt.datetime(2026, 12, 3, 3, 45, tzinfo=dt.timezone.utc).timestamp()
            cld_reset_1 = dt.datetime(2026, 12, 3, 9, 0, tzinfo=dt.timezone.utc).timestamp()
            cld_reset_2 = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.timezone.utc).timestamp()
            gem_reset_1 = dt.datetime(2026, 12, 8, 9, 0, tzinfo=dt.timezone.utc).timestamp()
            gem_reset_2 = dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.timezone.utc).timestamp()
            now = [t0]
            notices = []
            read_cfg, hold_runner, pod_calls, _, pod_state = self._make_fake_pod_env(clock=lambda: now[0])

            def fake_relay(req):
                if req['op'] == 'notice.send':
                    notices.append(req)
                    return {'ok': True, 'message_id': len(notices)}
                return {'ok': True}

            def orca_missing_agy(*, timeout=20.0):
                return {'ok': True, 'result': {'rateLimits': {}}}

            agy_state = {
                'gem': 0.68,
                'gem_reset': '2026-12-08T09:00:00Z',
                'cld': 0.0,
                'cld_reset': '2026-12-03T09:00:00Z',
            }

            def fake_agy_read(*, timeout=20.0):
                return {
                    'command': {
                        'data': {
                            'groups': [
                                {
                                    'name': 'Gemini Models',
                                    'buckets': [
                                        {'window': 'weekly', 'remaining_fraction': agy_state['gem'],
                                         'reset_time': agy_state['gem_reset']},
                                        {'window': '5h', 'remaining_fraction': 0.50,
                                         'reset_time': '2026-12-03T16:45:00Z'},
                                    ],
                                },
                                {
                                    'name': 'Claude and GPT models',
                                    'buckets': [
                                        {'window': 'weekly', 'remaining_fraction': agy_state['cld'],
                                         'reset_time': agy_state['cld_reset']},
                                        {'window': '5h', 'disabled': True},
                                    ],
                                },
                            ],
                        },
                    },
                }

            monitor = mon.Monitor(
                root=root / 'monitor',
                store=store,
                collectors={'world': lambda: {'findings': [], 'covers': [], 'context': {}}},
                relay=fake_relay,
                admin=lambda: types.SimpleNamespace(reconcile=lambda: [], announce_pending=lambda: None),
                who=lambda: {'kind': 'monitor', 'peer': 'monitor', 'unit': 'om-monitor.service'},
                systemctl=lambda argv: (0, ''),
                clock=lambda: now[0],
                held=lambda paths: set(),
                watch_upkeep=lambda t: {},
                status_refresh=lambda *a, **kw: {'status': 'fixture'},
                agy_hold_runner=hold_runner,
                pod_config_reader=read_cfg,
            )

            with (patch('om_claude_usage.tick', return_value=None),
                  patch.object(oq, '_default_orca_read', side_effect=orca_missing_agy),
                  patch.object(oq, '_default_agy_read', side_effect=fake_agy_read)):
                # Sweep 1: Gemini 68% weekly (5h healthy 50%); Claude/GPT at 0% -> pauses ONLY agy-claude.
                monitor.sweep()
                state = monitor.load()
                last = state['quota_handoff_last']
                self.assertEqual(last['assessments']['agy-gemini']['stage'], 'healthy')
                self.assertEqual(last['assessments']['agy-claude']['stage'], 'hard_handoff')
                self.assertEqual(pod_calls, [('pause', 'agy-claude', 'ce-quota', 'quota pause')])
                self.assertEqual(list(pod_state['paused']), ['agy-claude'])
                self.assertEqual(list(pod_state['drained']), [])
                self.assertEqual(len(notices), 1)
                self.assertIn('blocks new dispatches only', notices[-1]['text_html'])
                self.assertTrue(state['quota_handoff']['paused_providers']['agy-claude']['hold_verified'])

                # Sweep 1b (replay identical reading): zero commands, zero notices, idempotent.
                now[0] += 120.0
                monitor.sweep()
                self.assertEqual(len(pod_calls), 1)
                self.assertEqual(len(notices), 1)

                # Sweep 2: Gemini drops to 8% (<=10%, >3%) -> still healthy; NO <=10% warning C in slice B.
                now[0] += 120.0
                agy_state['gem'] = 0.08
                monitor.sweep()
                self.assertEqual(monitor.load()['quota_handoff_last']['assessments']['agy-gemini']['stage'], 'healthy')
                self.assertEqual(len(pod_calls), 1)
                self.assertEqual(len(notices), 1)

                # Sweep 3: Gemini drops to 2.5% (2-3% weekly) -> stays open (#834: no 3% AGY drain); agy-claude stays paused.
                now[0] += 120.0
                agy_state['gem'] = 0.025
                monitor.sweep()
                self.assertEqual(monitor.load()['quota_handoff_last']['assessments']['agy-gemini']['stage'], 'healthy')
                self.assertEqual(len(pod_calls), 1)
                self.assertEqual(list(pod_state['paused']), ['agy-claude'])
                self.assertEqual(list(pod_state['drained']), [])
                self.assertEqual(len(notices), 1)

                # Sweep 4: Gemini at 3.0% / 2.0% -> still open, 0 commands.
                now[0] += 120.0
                agy_state['gem'] = 0.02
                monitor.sweep()
                self.assertEqual(len(pod_calls), 1)
                self.assertEqual(list(pod_state['drained']), [])

                # At 0.8% and a tiny positive balance Gemini stays open, then pauses at exactly zero.
                for fraction in (0.01, 0.008, 0.00001, 1e-18):
                    now[0] += 120.0
                    agy_state['gem'] = fraction
                    monitor.sweep()
                    self.assertNotIn('agy-gemini', pod_state['paused'])
                    gemini = monitor.load()['quota_handoff_last']['assessments']['agy-gemini']
                    self.assertAlmostEqual(gemini['remaining_percent'] / fraction, 100)
                # The warm cache must preserve the same tiny positive native reading.
                monitor.sweep()
                self.assertNotIn('agy-gemini', pod_state['paused'])
                now[0] += 120.0
                agy_state['gem'] = 0.0
                monitor.sweep()
                self.assertEqual(pod_calls[-1], ('pause', 'agy-gemini', 'ce-quota', 'quota pause'))
                self.assertEqual(set(pod_state['paused']), {'agy-claude', 'agy-gemini'})
                self.assertEqual(list(pod_state['drained']), [])
                self.assertEqual(len(notices), 2)

                # A fresh positive Gemini balance clears its pause before the reset.
                now[0] += 120.0
                agy_state['gem'] = 0.025
                monitor.sweep()
                self.assertEqual(pod_calls[-1], ('unpause', 'agy-gemini', 'ce-quota', None))
                self.assertEqual(list(pod_state['paused']), ['agy-claude'])

            # The recorded reset alone clears the matching hold when the provider times out.
            now[0] = cld_reset_1 + 60.0
            with (patch('om_claude_usage.tick', return_value=None),
                  patch.object(oq, '_default_orca_read', side_effect=orca_missing_agy),
                  patch.object(oq, '_default_agy_read', side_effect=TimeoutError('agy timeout'))):
                monitor.sweep()
                last7 = monitor.load()['quota_handoff_last']
                self.assertEqual(last7['assessments']['agy-claude']['stage'], 'unknown')
                self.assertEqual(last7['assessments']['agy-gemini']['stage'], 'unknown')
                self.assertEqual(pod_calls[-1], ('unpause', 'agy-claude', 'ce-quota', None))
                self.assertTrue(last7['actions'][-1]['verified'])
                self.assertEqual(pod_state['paused'], {})
                self.assertEqual(monitor.load()['quota_handoff']['paused_providers'], {})
                self.assertEqual(monitor.load()['quota_handoff'].get('agy_resets', []), [])
                monitor.sweep()
                self.assertEqual(len(pod_calls), 4)

            # A later provider reading confirms and records the rollover.
            now[0] = cld_reset_1 + 180.0
            agy_state['cld'] = 0.04
            agy_state['cld_reset'] = '2026-12-10T09:00:00Z'
            with (patch('om_claude_usage.tick', return_value=None),
                  patch.object(oq, '_default_orca_read', side_effect=orca_missing_agy),
                  patch.object(oq, '_default_agy_read', side_effect=fake_agy_read)):
                monitor.sweep()
                self.assertEqual(len(pod_calls), 4)
                st8 = monitor.load()
                resets = st8['quota_handoff']['agy_resets']
                self.assertEqual(len(resets), 1)
                self.assertEqual(resets[0]['pool'], 'agy-claude')
                self.assertEqual(resets[0]['old_resets_at'], cld_reset_1)
                self.assertEqual(resets[0]['new_resets_at'], cld_reset_2)
                self.assertEqual(resets[0]['source'], 'agy-usage')
                self.assertEqual(st8['quota_handoff_last']['observed_resets'], resets)

                now[0] += 120.0
                monitor.sweep()
                self.assertEqual(len(pod_calls), 4)
                self.assertEqual(len(monitor.load()['quota_handoff']['agy_resets']), 1)

            # Sweep 10: Fresh Orca reading observes agy-gemini weekly reset while healthy -> recorded with source='orca', no overlay call.
            now[0] = gem_reset_1 + 120.0

            def fresh_orca_post_reset(*, timeout=20.0):
                updated_ms = int((now[0] - 2.0) * 1000)
                return {
                    'ok': True,
                    'result': {
                        'rateLimits': {
                            'antigravity': {
                                'status': 'ok',
                                'updatedAt': updated_ms,
                                'weekly': {'usedPercent': 2.0, 'windowMinutes': 10080, 'resetsAt': int(gem_reset_2 * 1000)},
                                'buckets': [
                                    {'group': 'Gemini Models', 'usedPercent': 2.0, 'windowMinutes': 10080,
                                     'resetsAt': int(gem_reset_2 * 1000)},
                                    {'group': 'Claude and GPT models', 'usedPercent': 10.0, 'windowMinutes': 10080,
                                     'resetsAt': int(cld_reset_2 * 1000)},
                                ],
                            },
                        },
                    },
                }

            with (patch('om_claude_usage.tick', return_value=None),
                  patch.object(oq, '_default_orca_read', side_effect=fresh_orca_post_reset),
                  patch.object(oq, '_default_agy_read', side_effect=AssertionError('fresh Orca must win'))):
                monitor.sweep()
                st10 = monitor.load()
                resets10 = st10['quota_handoff']['agy_resets']
                self.assertEqual(len(resets10), 2)
                self.assertEqual(resets10[-1]['pool'], 'agy-gemini')
                self.assertEqual(resets10[-1]['old_resets_at'], gem_reset_1)
                self.assertEqual(resets10[-1]['new_resets_at'], gem_reset_2)
                self.assertEqual(resets10[-1]['source'], 'orca')
                self.assertEqual(monitor.load()['quota_handoff']['paused_providers'], {})
                self.assertEqual(len(pod_calls), 4)

    def test_agy_weekly_reset_keeps_persons_replacement_pause(self):
        now = 1_790_000_000.0
        reset = now + 600.0
        read_cfg, hold_runner, calls, _, pod_state = self._make_fake_pod_env()
        pool = 'agy-gemini'
        records = {}
        quota = {'pool': pool, 'stage': 'hard_handoff', 'remaining_percent': 0.0,
                 'resets_at': reset, 'source': 'agy-usage'}

        def reconcile(assessments, at):
            return qh.reconcile_paused_agents(
                None, records, assessments, paused_now=[], now=at,
                pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            )

        reconcile({pool: quota}, now)
        self.assertTrue(records['paused_providers'][pool]['hold_verified'])
        # The person clears the automatic hold and pauses the same pool for maintenance.
        for owner in ('j3w1', None):
            with self.subTest(owner=owner):
                hold = {'owner': owner, 'reason': 'maintenance', 'until': None, 'ttl': None}
                pod_state['paused'][pool] = hold.copy()
                result = reconcile({}, reset)
                self.assertEqual(result['holds'][pool]['code'], 'config_changed')
                recovered = dict(quota, stage='healthy', remaining_percent=100.0, resets_at=reset + 86400)
                self.assertEqual(reconcile({pool: recovered}, reset)['actions'], [])
                self.assertEqual(pod_state['paused'][pool], hold)
        self.assertEqual(calls, [('pause', pool, 'ce-quota', 'quota pause')])

    def test_agy_ownership_foreign_manual_provider_and_native_json_fail_closed(self):
        """#752 slice b: manual, foreign, unrecorded, provider-wide, config-changed holds stay intact; malformed/absent/wrong-path JSON fails closed."""
        now = 1_790_000_000.0
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})

        read_cfg, hold_runner, calls, modes, pod_state = self._make_fake_pod_env(clock=lambda: now)
        # Pre-seed Director's manual agy-claude drain (no owner), foreign-owned agy-gemini pause, and provider-wide antigravity pause.
        pod_state['paused'] = {
            'antigravity': {'owner': 'ce-quota', 'reason': 'quota pause', 'until': None, 'ttl': None},
            'agy-gemini': {'owner': 'other-tool', 'reason': 'maintenance', 'until': None, 'ttl': None},
        }
        pod_state['drained'] = {
            'agy-claude': {'owner': None, 'reason': 'standard: short jobs only', 'until': None, 'ttl': None},
        }
        records = {'paused_providers': {'antigravity': {
            'episode': 'agy-pause:antigravity:1', 'trigger': 'auto', 'owner': 'ce-quota',
            'stage': 'paused', 'resets_at': now - 10, 'hold_verified': True,
        }}}

        assessments = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                           'remaining_percent': 80.0, 'weekly_remaining_percent': 80.0,
                           'resets_at': now + 86400, 'window': 'weekly', 'source': 'agy-usage'},
            'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'hard_handoff',
                           'remaining_percent': 0.0, 'weekly_remaining_percent': 0.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
        }
        res = qh.reconcile_paused_agents(
            admin, records, assessments, paused_now=[], now=now,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(calls, [])
        self.assertEqual(notices, [])
        by_pool = {item['pool']: item for item in res['skipped']}
        self.assertEqual(by_pool['agy-gemini']['code'], 'foreign_hold')
        self.assertEqual(by_pool['agy-claude']['code'], 'manual_hold')

        # Unrecorded hold carrying owner=om-quota without an episode record is ALSO skipped (never cleared).
        pod_state['paused'] = {'agy-gemini': {'owner': 'ce-quota', 'reason': 'quota pause', 'until': None, 'ttl': None}}
        pod_state['drained'] = {}
        healthy_both = {
            'agy-gemini': assessments['agy-gemini'],
            'agy-claude': dict(assessments['agy-claude'], stage='healthy', remaining_percent=70.0, weekly_remaining_percent=70.0),
        }
        res_unrec = qh.reconcile_paused_agents(
            admin, {'paused_providers': {}}, healthy_both, paused_now=[], now=now,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(calls, [])
        self.assertEqual(res_unrec['skipped'][0]['code'], 'unrecorded_hold')
        self.assertIn('agy-gemini', pod_state['paused'])

        # Provider-wide bare antigravity hold (no paused_meta key in JSON!) stays intact and does NOT block agy-gemini.
        pod_state['paused'] = {'antigravity': {'owner': None, 'reason': None, 'until': None, 'ttl': None}}
        pod_state['drained'] = {}
        self.assertNotIn('paused_meta', read_cfg())
        rec_prov: dict = {}
        low_gem = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'hard_handoff',
                           'remaining_percent': 0.0, 'weekly_remaining_percent': 0.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
            'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                           'remaining_percent': 70.0, 'weekly_remaining_percent': 70.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
        }
        res_prov = qh.reconcile_paused_agents(
            admin, rec_prov, low_gem, paused_now=[], now=now,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(calls, [('pause', 'agy-gemini', 'ce-quota', 'quota pause')])
        self.assertEqual(set(pod_state['paused']), {'antigravity', 'agy-gemini'})
        self.assertEqual(list(pod_state['drained']), [])
        self.assertTrue(res_prov['actions'][0]['verified'])

        # Config-changed: external edit alters reason -> automation refuses to clear or overwrite.
        pod_state['paused']['agy-gemini']['reason'] = 'manual override note'
        healthy_gem = dict(low_gem, **{'agy-gemini': dict(low_gem['agy-gemini'], stage='healthy', remaining_percent=90.0)})
        res_chg = qh.reconcile_paused_agents(
            admin, rec_prov, healthy_gem, paused_now=[], now=now + 60,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_chg['holds']['agy-gemini']['code'], 'config_changed')
        self.assertIn('agy-gemini', pod_state['paused'])

        # Conflicting dual holds in both maps -> uncertain, untouched.
        pod_state['paused']['agy-gemini'] = {'owner': 'ce-quota', 'reason': 'quota pause', 'until': None, 'ttl': None}
        pod_state['drained']['agy-gemini'] = {'owner': 'ce-quota', 'reason': 'quota drain', 'until': None, 'ttl': None}
        res_conf = qh.reconcile_paused_agents(
            admin, rec_prov, healthy_gem, paused_now=[], now=now + 120,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_conf['holds']['agy-gemini']['code'], 'conflicting_holds')

        # Native --owner collision during a write race: Pod rejects with rc=2 pool_hold_owned; OS never claims ownership.
        pod_state['paused'] = {}
        pod_state['drained'] = {}
        race_rec: dict = {}
        modes.append('race_foreign')
        res_race = qh.reconcile_paused_agents(
            admin, race_rec, low_gem, paused_now=[], now=now + 140,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertFalse(res_race['actions'][0]['ok'])
        self.assertEqual(res_race['actions'][0]['rc'], 2)
        self.assertEqual(race_rec.get('paused_providers', {}), {})
        res_after_race = qh.reconcile_paused_agents(
            admin, race_rec, low_gem, paused_now=[], now=now + 150,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res_after_race['skipped'][0]['code'], 'foreign_hold')

        # Expired foreign `until` hold is inactive per Pod's active_holds; future `until` stays active and blocks.
        import datetime as dt
        past_iso = dt.datetime.fromtimestamp(now - 60, dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        future_iso = dt.datetime.fromtimestamp(now + 600, dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        pod_state['paused'] = {'agy-gemini': {'owner': 'other-tool', 'reason': 'temp', 'until': future_iso, 'ttl': 600}}
        pod_state['drained'] = {}
        res_future = qh.reconcile_paused_agents(
            admin, {}, low_gem, paused_now=[], now=now,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res_future['skipped'][0]['code'], 'foreign_hold')
        pod_state['paused'] = {'agy-gemini': {'owner': 'other-tool', 'reason': 'temp', 'until': past_iso, 'ttl': 60}}
        parsed_exp = qh.parse_pod_config_holds(read_cfg(), now=now)
        self.assertTrue(parsed_exp['ok'])
        self.assertEqual(parsed_exp['paused_agents'], [])

        # Fail-closed validation of native `pod config --json` payloads (absent, invalid, path mismatch, malformed metadata).
        base_ok = {'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok', 'paused_agents': [], 'soft_drained_agents': []}
        for bad_payload, expected_code in (
            (None, 'unreadable'),
            (['not-a-dict'], 'unreadable'),
            (dict(base_ok, path='/tmp/wrong/config.yaml'), 'path_mismatch'),
            ({k: v for k, v in base_ok.items() if k != 'path'}, 'path_mismatch'),
            (dict(base_ok, status='absent'), 'absent'),
            (dict(base_ok, status='invalid'), 'invalid'),
            (dict(base_ok, status='weird'), 'malformed'),
            ({'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok', 'paused_agents': []}, 'malformed'),
            (dict(base_ok, paused_agents=['agy-gemini', 'agy-gemini']), 'malformed'),
            (dict(base_ok, paused_meta=None), 'malformed'),
            (dict(base_ok, paused_meta={'agy-gemini': {'agent': 'agy-gemini', 'reason': None, 'until': None, 'ttl': None}}), 'malformed'),
            (dict(base_ok, paused_agents=['agy-gemini'],
                  paused_meta={'agy-gemini': {'agent': 'other', 'reason': None, 'until': None, 'ttl': None}}), 'malformed'),
            (dict(base_ok, paused_agents=['agy-gemini'],
                  paused_meta={'agy-gemini': {'agent': 'agy-gemini', 'owner': 'BAD OWNER', 'reason': None, 'until': None, 'ttl': None}}), 'malformed'),
            (dict(base_ok, paused_agents=['agy-gemini'],
                  paused_meta={'agy-gemini': {'agent': 'agy-gemini', 'reason': None, 'until': None, 'ttl': True}}), 'malformed'),
            (dict(base_ok, paused_agents=['agy-gemini'],
                  paused_meta={'agy-gemini': {'agent': 'agy-gemini', 'reason': None, 'until': '2026-12-03T00:00:00', 'ttl': None}}), 'malformed'),
            (dict(base_ok, paused_agents=['agy-gemini'],
                  paused_meta={'agy-gemini': {'agent': 'agy-gemini', 'reason': None, 'until': None, 'ttl': None, 'extra': 1}}), 'malformed'),
        ):
            parsed = qh.parse_pod_config_holds(bad_payload, now=now)
            self.assertFalse(parsed['ok'], repr(bad_payload))
            self.assertEqual(parsed['code'], expected_code, repr(bad_payload))

        # Malformed/absent config during reconcile preserves tracked episode and runs 0 commands.
        calls_before_bad = len(calls)
        pod_state['override_config'] = dict(base_ok, status='absent')
        res_abs = qh.reconcile_paused_agents(
            admin, rec_prov, healthy_gem, paused_now=[], now=now + 180,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), calls_before_bad)
        self.assertEqual(res_abs['holds']['agy-gemini']['code'], 'pod_config_absent')
        self.assertIn('agy-gemini', rec_prov['paused_providers'])

    def test_agy_uncertain_partial_failures_and_replay_safety(self):
        """#752 slice b: readback mismatch, command failure, timeout-after-write, and failed unpause stay replay-safe."""
        now = 1_790_000_000.0
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})

        read_cfg, hold_runner, calls, modes, pod_state = self._make_fake_pod_env(clock=lambda: now)
        records: dict = {}

        pause_gem = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'hard_handoff',
                           'remaining_percent': 0.0, 'weekly_remaining_percent': 0.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
            'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                           'remaining_percent': 50.0, 'weekly_remaining_percent': 50.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
        }
        # 1) rc=0 without mutating config -> readback_mismatch, unverified, 0 notices, no false ownership.
        modes.append('noop_ok')
        res1 = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res1['actions'][0]['code'], 'readback_mismatch')
        self.assertFalse(res1['actions'][0]['ok'])
        self.assertFalse(res1['actions'][0]['verified'])
        self.assertEqual(notices, [])
        self.assertEqual(records.get('paused_providers', {}), {})

        # 2) Non-zero failure with secret in stderr -> redacted, failed, 0 notices.
        modes.append('fail')
        res2 = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now + 10,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res2['actions'][0]['status'], 'failed')
        self.assertNotIn('sk-' + 'Z' * 40, res2['actions'][0]['stderr'])
        self.assertEqual(notices, [])

        # 3) Timeout AFTER writing our pause hold -> uncertain intent kept, next sweep adopts with 0 extra commands!
        modes.append('timeout_after_write')
        res3 = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now + 20,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res3['actions'][0]['code'], 'command_failed_hold_present')
        self.assertEqual(res3['actions'][0]['status'], 'uncertain')
        self.assertEqual(records['paused_providers']['agy-gemini']['status'], 'uncertain')
        self.assertEqual(notices, [])
        calls_before_replay = len(calls)

        res3_replay = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now + 30,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), calls_before_replay)
        self.assertEqual(res3_replay['actions'], [])
        self.assertTrue(records['paused_providers']['agy-gemini']['hold_verified'])
        self.assertEqual(records['paused_providers']['agy-gemini']['status'], 'active')

        # 4) Failed escalation from verified legacy drain -> pause keeps verified legacy drain intact!
        pod_state['paused'].clear()
        pod_state['drained'] = {
            'agy-gemini': {'owner': 'ce-quota', 'reason': 'quota drain', 'until': None, 'ttl': None},
        }
        records['paused_providers']['agy-gemini'] = {
            'episode': f'agy-drain:agy-gemini:{int(now + 3600)}',
            'pool': 'agy-gemini', 'stage': 'drained', 'window': 'weekly',
            'owner': 'ce-quota', 'trigger': 'auto', 'reason': 'quota drain',
            'resets_at': now + 3600, 'source': 'agy-usage', 'at': now,
            'status': 'active', 'hold_verified': True,
            'hold': {'agent': 'agy-gemini', 'owner': 'ce-quota', 'reason': 'quota drain', 'until': None, 'ttl': None},
        }
        modes.append('fail')
        res4 = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now + 40,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertFalse(res4['actions'][0]['ok'])
        self.assertEqual(records['paused_providers']['agy-gemini']['stage'], 'drained')
        self.assertTrue(records['paused_providers']['agy-gemini']['hold_verified'])
        self.assertEqual(list(pod_state['drained']), ['agy-gemini'])

        # 5) Unreadable post-op readback after escalation -> uncertain, next sweep adopts verified pause with 0 extra commands!
        modes.append('bad_readback')
        res4b = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now + 45,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res4b['actions'][0]['status'], 'uncertain')
        self.assertEqual(res4b['actions'][0]['code'], 'readback_unreadable')
        pod_state['override_config'] = None
        calls_before_adopt = len(calls)
        res4b_adopt = qh.reconcile_paused_agents(
            admin, records, pause_gem, paused_now=[], now=now + 48,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), calls_before_adopt)
        self.assertEqual(res4b_adopt['actions'], [])
        self.assertEqual(records['paused_providers']['agy-gemini']['stage'], 'paused')
        self.assertTrue(records['paused_providers']['agy-gemini']['hold_verified'])

        # 6) Failed unpause (rc=0 no-op) keeps episode record intact -> next sweep clears cleanly!
        healthy_gem = dict(pause_gem, **{'agy-gemini': dict(pause_gem['agy-gemini'], stage='healthy', remaining_percent=20.0,
                                                           resets_at=now + 86400)})
        modes.append('noop_ok')
        res5 = qh.reconcile_paused_agents(
            admin, records, healthy_gem, paused_now=[], now=now + 3650,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res5['actions'][0]['code'], 'readback_still_held')
        self.assertIn('agy-gemini', records['paused_providers'])
        self.assertEqual(notices, [])

        # 7) Timeout AFTER unpause clears config -> Sweep 1 keeps pending unpause; Sweep 2 confirms cleanup cleanly.
        modes.append('timeout_after_write')
        res6 = qh.reconcile_paused_agents(
            admin, records, healthy_gem, paused_now=[], now=now + 3660,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(res6['actions'][0]['code'], 'command_failed_hold_cleared')
        self.assertIn('agy-gemini', records['paused_providers'])
        calls_before_confirm = len(calls)
        res6_confirm = qh.reconcile_paused_agents(
            admin, records, healthy_gem, paused_now=[], now=now + 3670,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), calls_before_confirm)
        self.assertEqual(res6_confirm['holds']['agy-gemini']['code'], 'unpause_confirmed')
        self.assertEqual(records['paused_providers'], {})

    def test_default_native_owner_runtime(self):
        """#752 slice b: legacy helpers stay narrow, default AGY hooks use confined Native runtime."""
        import om_hermes_broker as hb

        now = 1_790_000_000.0
        # 1) Duplicated YAML helpers remain removed; CLI helpers accept PROVIDERS + AGY_POOLS and reject unknown targets.
        for removed in ('read_pod_holds', 'read_soft_drained_agents', '_parse_pod_hold_argv', '_parse_yaml_blocks'):
            self.assertFalse(hasattr(qh, removed), removed)
        pool_calls = []
        pool_runner = lambda argv: (pool_calls.append(argv), (0, b'ok', b''))[1]
        self.assertTrue(qh.set_agent_drained('agy-gemini', runner=pool_runner)['ok'])
        self.assertTrue(qh.set_agent_paused('agy-claude', True, runner=pool_runner)['ok'])
        self.assertEqual(pool_calls, [
            ['pod', 'models', '--drain', 'agy-gemini'],
            ['pod', 'models', '--pause', 'agy-claude'],
        ])
        with self.assertRaises(ValueError):
            qh.set_agent_drained('claude-max', runner=pool_runner)

        # 3) Default AGY config reader & hold runner route through Native(RELAY_PROJECT) as j3w1, never reading live config.
        captured = []
        fake_secret = 'sk-' + 'S' * 40

        def fake_subproc(argv, **kwargs):
            captured.append(list(argv))
            if 'config' in argv and '--json' in argv:
                unit = next(arg.split('=', 1)[1] for arg in argv if arg.startswith('--unit='))
                payload = json.dumps({
                    'path': str(qh.POD_CONFIG_DEFAULT),
                    'status': 'ok',
                    'paused_agents': [],
                    'soft_drained_agents': ['agy-gemini'],
                    'soft_drained_meta': {
                        'agy-gemini': {'agent': 'agy-gemini', 'owner': 'ce-quota',
                                       'reason': 'quota drain', 'until': None, 'ttl': None},
                    },
                })
                return types.SimpleNamespace(
                    returncode=0, stdout=payload.encode(), stderr=f'\nom-read-complete:{unit}:0\n'.encode(),
                )
            return types.SimpleNamespace(returncode=0, stdout=f'ok {fake_secret}\n'.encode(), stderr=b'')

        with patch.object(hb.subprocess, 'run', side_effect=fake_subproc):
            raw_cfg = qh._default_agy_config_reader()
            out = qh._default_agy_hold_runner('drain', 'agy-gemini', owner='ce-quota', reason='quota drain')

        parsed = qh.parse_pod_config_holds(raw_cfg, now=now)
        self.assertTrue(parsed['ok'])
        self.assertEqual(parsed['soft_drained_agents'], ['agy-gemini'])
        self.assertEqual(parsed['soft_drained_meta']['agy-gemini']['owner'], 'ce-quota')
        self.assertTrue(out['ok'])
        self.assertNotIn(fake_secret, out['stdout'])
        self.assertEqual(len(captured), 2)
        self.assertIn('--uid=' + hb.OWNER, captured[0])
        self.assertEqual([arg for arg in captured[0] if arg.startswith('--property=ReadWritePaths=')], [])
        self.assertEqual(captured[0][-2:], ['config', '--json'])
        self.assertIn('--uid=' + hb.OWNER, captured[1])
        self.assertIn('--property=ReadWritePaths=' + str(hb.HOME / '.config/pod'), captured[1])
        self.assertIn('--setenv=XDG_CONFIG_HOME=' + str(hb.HOME / '.config'), captured[1])
        self.assertIn(str(hb.HOME / '.local/bin/pod'), captured[1])

    def test_agy_5h_empty_pause_with_known_ttl_expiry_and_other_pool_isolation(self):
        """#815: empty 5h (<=1%) pauses only that pool with --ttl at reset, idempotent on replay, clears on TTL expiry."""
        import datetime as dt

        t0 = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        now = [t0]
        s_reset = t0 + 3600.0
        w_reset = t0 + 5 * 86400.0
        pod_state = {'paused': {}, 'drained': {}}
        pod_calls = []
        notices = []

        class FakeAdmin:
            def relay(self, req):
                notices.append(req)

        def read_cfg():
            return {
                'path': str(qh.POD_CONFIG_DEFAULT),
                'status': 'ok',
                'paused_agents': list(pod_state['paused']),
                'paused_meta': dict(pod_state['paused']),
                'soft_drained_agents': list(pod_state['drained']),
                'soft_drained_meta': dict(pod_state['drained']),
            }

        def hold_runner(action, pool, *, owner, reason=None, ttl=None):
            pod_calls.append((action, pool, owner, reason, ttl))
            if action == 'pause':
                until_iso = (
                    dt.datetime.fromtimestamp(now[0] + ttl, tz=dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
                    if ttl is not None else None
                )
                pod_state['drained'].pop(pool, None)
                pod_state['paused'][pool] = {
                    'agent': pool, 'owner': owner, 'reason': reason, 'until': until_iso, 'ttl': ttl,
                }
            elif action == 'unpause':
                pod_state['paused'].pop(pool, None)
                pod_state['drained'].pop(pool, None)
            return {'ok': True, 'rc': 0, 'stdout': '', 'stderr': ''}

        def make_snap(gem_5h_used, cld_5h_used=20.0, gem_s_reset=s_reset):
            return {
                'ok': True,
                'providers': {'antigravity': {'source': 'agy-usage'}},
                'pools': {
                    'agy-gemini': {
                        'available': True, 'stale': False, 'state': 'ok',
                        'updated_at': now[0] - 5.0, 'source': 'agy-usage',
                        'weekly': {'used_percent': 30.0, 'resets_at': w_reset, 'expired': False},
                        'session': {'used_percent': gem_5h_used, 'resets_at': gem_s_reset, 'expired': False},
                    },
                    'agy-claude': {
                        'available': True, 'stale': False, 'state': 'ok',
                        'updated_at': now[0] - 5.0, 'source': 'agy-usage',
                        'weekly': {'used_percent': 25.0, 'resets_at': w_reset, 'expired': False},
                        'session': {'used_percent': cld_5h_used, 'resets_at': s_reset, 'expired': False},
                    },
                },
            }

        records = {}
        # A fresh five-hour reading can act while its weekly window is expired.
        snapshot = make_snap(100.0)
        snapshot['pools']['agy-gemini'].update(
            state='expired', available=False, code='window_expired',
            weekly={'used_percent': 30.0, 'resets_at': now[0] - 1, 'expired': True},
        )
        res1 = qh.upkeep(
            FakeAdmin(), records, None, agy_usage=snapshot, now=now[0],
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(pod_calls, [('pause', 'agy-gemini', 'ce-quota', 'agy 5-hour window empty', 3600)])
        self.assertEqual(list(pod_state['paused']), ['agy-gemini'])
        self.assertNotIn('agy-claude', pod_state['paused'])
        self.assertEqual(res1['assessments']['agy-gemini']['session_stage'], 'empty')
        self.assertEqual(res1['assessments']['agy-claude']['session_stage'], 'healthy')
        self.assertTrue(records['paused_providers']['agy-gemini']['hold_verified'])
        self.assertEqual(records['paused_providers']['agy-gemini']['window'], 'session')
        self.assertEqual(notices, [])

        # 2) Repeated sweep while still empty -> idempotent, zero new pod calls or notices.
        now[0] += 300.0
        qh.upkeep(
            FakeAdmin(), records, None, agy_usage=make_snap(100.0), now=now[0],
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(pod_calls), 1)
        self.assertEqual(notices, [])

        # 3) After TTL expires (now >= s_reset) and 5h window is healthy -> tracked record cleaned, no unpause command needed.
        now[0] = s_reset + 60.0
        res3 = qh.upkeep(
            FakeAdmin(), records, None, agy_usage=make_snap(10.0, gem_s_reset=now[0] + 5 * 3600.0), now=now[0],
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(pod_calls), 1)
        self.assertNotIn('agy-gemini', records.get('paused_providers', {}))
        self.assertEqual(res3['holds']['agy-gemini']['code'], 'noop')

        # An impossible Gemini reset cannot prevent a valid Claude hold in the same sweep.
        snapshot = make_snap(100.0, cld_5h_used=100.0, gem_s_reset=now[0] + 30 * 86400)
        snapshot['pools']['agy-claude']['session']['resets_at'] = now[0] + 3600
        result = qh.upkeep(
            FakeAdmin(), records, None, agy_usage=snapshot, now=now[0],
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(result['assessments']['agy-gemini']['session_stage'], 'unknown')
        self.assertEqual(pod_calls[1:], [('pause', 'agy-claude', 'ce-quota', 'agy 5-hour window empty', 3600)])
        snapshot['pools']['agy-claude']['session']['used_percent'] = 99.0
        resumed = qh.upkeep(FakeAdmin(), records, None, agy_usage=snapshot, now=now[0],
                            pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls[-1], ('unpause', 'agy-claude', 'ce-quota', None, None))
        self.assertTrue(resumed['actions'][-1]['verified'])

    def test_agy_5h_empty_unknown_reset_keeps_hold_until_positive(self):
        """#815: placeholder/unknown 5h reset creates no-expiry hold, keeps it on empty/stale readings, lifts on a fresh positive reading."""
        import datetime as dt

        t0 = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        now = [t0]
        pod_state = {'paused': {}, 'drained': {}}
        pod_calls = []

        def read_cfg():
            return {
                'path': str(qh.POD_CONFIG_DEFAULT),
                'status': 'ok',
                'paused_agents': list(pod_state['paused']),
                'paused_meta': dict(pod_state['paused']),
                'soft_drained_agents': list(pod_state['drained']),
                'soft_drained_meta': dict(pod_state['drained']),
            }

        def hold_runner(action, pool, *, owner, reason=None, ttl=None):
            pod_calls.append((action, pool, owner, reason, ttl))
            if action == 'pause':
                pod_state['paused'][pool] = {
                    'agent': pool, 'owner': owner, 'reason': reason, 'until': None, 'ttl': None,
                }
            elif action == 'unpause':
                pod_state['paused'].pop(pool, None)
            return {'ok': True, 'rc': 0, 'stdout': '', 'stderr': ''}

        def make_snap(cld_5h_used, *, stale=False, include_session=True):
            cld_entry = {
                'available': True, 'stale': stale, 'state': 'stale' if stale else 'ok',
                'updated_at': now[0] - (700.0 if stale else 5.0), 'source': 'agy-usage',
                'weekly': {'used_percent': 40.0, 'resets_at': None, 'expired': False},
            }
            if include_session:
                cld_entry['session'] = {'used_percent': cld_5h_used, 'resets_at': None, 'expired': False}
            return {
                'ok': True,
                'providers': {'antigravity': {'source': 'agy-usage'}},
                'pools': {
                    'agy-gemini': {
                        'available': True, 'stale': False, 'state': 'ok',
                        'updated_at': now[0] - 5.0, 'source': 'agy-usage',
                        'weekly': {'used_percent': 20.0, 'resets_at': None, 'expired': False},
                        'session': {'used_percent': 10.0, 'resets_at': None, 'expired': False},
                    },
                    'agy-claude': cld_entry,
                },
            }

        records = {}
        # 1) 0% remaining with unknown reset -> pauses agy-claude with NO ttl/expiry.
        qh.upkeep(None, records, None, agy_usage=make_snap(100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [('pause', 'agy-claude', 'ce-quota', 'agy 5-hour window empty', None)])
        self.assertIsNone(pod_state['paused']['agy-claude']['until'])
        self.assertIsNone(pod_state['paused']['agy-claude']['ttl'])
        self.assertNotIn('agy-gemini', pod_state['paused'])

        # 2) Still at zero -> hold stays.
        now[0] += 300.0
        qh.upkeep(None, records, None, agy_usage=make_snap(100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), 1)
        self.assertIn('agy-claude', pod_state['paused'])

        # 3) Stale reading or missing session reading -> hold stays, never lifts.
        now[0] += 300.0
        qh.upkeep(None, records, None, agy_usage=make_snap(0.0, stale=True), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        qh.upkeep(None, records, None, agy_usage=make_snap(0.0, include_session=False), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), 1)
        self.assertIn('agy-claude', pod_state['paused'])

        # 4) First fresh positive reading (0.001% remaining) lifts the hold.
        now[0] += 300.0
        res4 = qh.upkeep(None, records, None, agy_usage=make_snap(99.999), now=now[0],
                         pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls[-1], ('unpause', 'agy-claude', 'ce-quota', None, None))
        self.assertNotIn('agy-claude', pod_state['paused'])
        self.assertNotIn('agy-claude', records.get('paused_providers', {}))
        self.assertTrue(res4['actions'][-1]['verified'])

    def test_agy_5h_weekly_precedence_foreign_manual_and_interrupted_write_recovery(self):
        """#815: weekly floors win over 5h, manual/foreign/provider holds stay intact, interrupted 5h write recovers."""
        import datetime as dt

        t0 = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        now = [t0]
        s_reset = t0 + 1800.0
        w_reset = t0 + 4 * 86400.0
        pod_state = {'paused': {}, 'drained': {}}
        pod_calls = []

        def read_cfg():
            return {
                'path': str(qh.POD_CONFIG_DEFAULT),
                'status': 'ok',
                'paused_agents': list(pod_state['paused']),
                'paused_meta': dict(pod_state['paused']),
                'soft_drained_agents': list(pod_state['drained']),
                'soft_drained_meta': dict(pod_state['drained']),
            }

        def hold_runner(action, pool, *, owner, reason=None, ttl=None):
            pod_calls.append((action, pool, owner, reason, ttl))
            until_iso = (
                dt.datetime.fromtimestamp(now[0] + ttl, tz=dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
                if ttl is not None else None
            )
            if action == 'pause':
                pod_state['drained'].pop(pool, None)
                pod_state['paused'][pool] = {
                    'agent': pool, 'owner': owner, 'reason': reason, 'until': until_iso, 'ttl': ttl,
                }
            elif action == 'drain':
                pod_state['paused'].pop(pool, None)
                pod_state['drained'][pool] = {
                    'agent': pool, 'owner': owner, 'reason': reason, 'until': None, 'ttl': None,
                }
            elif action == 'unpause':
                pod_state['paused'].pop(pool, None)
                pod_state['drained'].pop(pool, None)
            return {'ok': True, 'rc': 0, 'stdout': '', 'stderr': ''}

        def snap(gem_w_used, gem_5h_used, cld_w_used=20.0, cld_5h_used=20.0):
            return {
                'ok': True,
                'providers': {'antigravity': {'source': 'agy-usage'}},
                'pools': {
                    'agy-gemini': {
                        'available': True, 'stale': False, 'state': 'ok',
                        'updated_at': now[0] - 5.0, 'source': 'agy-usage',
                        'weekly': {'used_percent': gem_w_used, 'resets_at': w_reset, 'expired': False},
                        'session': {'used_percent': gem_5h_used, 'resets_at': s_reset, 'expired': False},
                    },
                    'agy-claude': {
                        'available': True, 'stale': False, 'state': 'ok',
                        'updated_at': now[0] - 5.0, 'source': 'agy-usage',
                        'weekly': {'used_percent': cld_w_used, 'resets_at': w_reset, 'expired': False},
                        'session': {'used_percent': cld_5h_used, 'resets_at': s_reset, 'expired': False},
                    },
                },
            }

        # 1) Weekly 2.5% does not drain (#834), so empty 5h pauses with TTL; weekly zero wins over empty 5h!
        records = {}
        qh.upkeep(None, records, None, agy_usage=snap(97.5, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls[-1], ('pause', 'agy-gemini', 'ce-quota', 'agy 5-hour window empty', 1800))
        self.assertIn('agy-gemini', pod_state['paused'])
        self.assertNotIn('agy-gemini', pod_state['drained'])

        # Weekly zero replaces the active 5h pause with a weekly pause (no TTL).
        now[0] += 60.0
        qh.upkeep(None, records, None, agy_usage=snap(100.0, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls[-1], ('pause', 'agy-gemini', 'ce-quota', 'quota pause', None))
        self.assertIsNone(pod_state['paused']['agy-gemini']['until'])
        self.assertEqual(records['paused_providers']['agy-gemini']['window'], 'weekly')

        # Weekly recovers before reset, leaving only the timed five-hour hold.
        now[0] += 60.0
        calls_before = len(pod_calls)
        qh.upkeep(None, records, None, agy_usage=snap(96.0, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), calls_before + 1)
        self.assertEqual(pod_state['paused']['agy-gemini']['reason'], 'agy 5-hour window empty')
        self.assertEqual(records['paused_providers']['agy-gemini']['window'], 'session')

        # 3) Active 5h hold stays on 5h pause at weekly 2.5% and upgrades to weekly pause when weekly reaches zero.
        pod_state['paused'].clear()
        pod_state['drained'].clear()
        records = {}
        qh.upkeep(None, records, None, agy_usage=snap(30.0, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_state['paused']['agy-gemini']['reason'], 'agy 5-hour window empty')
        self.assertIsNotNone(pod_state['paused']['agy-gemini']['until'])
        now[0] += 60.0
        calls_before = len(pod_calls)
        qh.upkeep(None, records, None, agy_usage=snap(97.5, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), calls_before)
        self.assertEqual(pod_state['paused']['agy-gemini']['reason'], 'agy 5-hour window empty')
        now[0] += 60.0
        qh.upkeep(None, records, None, agy_usage=snap(100.0, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_state['paused']['agy-gemini']['reason'], 'quota pause')
        self.assertIsNone(pod_state['paused']['agy-gemini']['until'])
        self.assertEqual(records['paused_providers']['agy-gemini']['window'], 'weekly')

        # 4) Foreign/manual holds and provider-wide antigravity hold are never touched or cleared.
        pod_state['paused'] = {
            'antigravity': {'agent': 'antigravity', 'owner': None, 'reason': 'owner hold', 'until': None, 'ttl': None},
            'agy-gemini': {'agent': 'agy-gemini', 'owner': 'other-seat', 'reason': 'manual', 'until': None, 'ttl': None},
            'agy-claude': {'agent': 'agy-claude', 'owner': None, 'reason': 'j3w1 pause', 'until': None, 'ttl': None},
        }
        pod_state['drained'] = {}
        records = {}
        calls_before = len(pod_calls)
        res_skip = qh.upkeep(None, records, None, agy_usage=snap(20.0, 100.0, 20.0, 10.0), now=now[0],
                             pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), calls_before)
        self.assertEqual(res_skip['holds']['agy-gemini']['code'], 'foreign_hold')
        self.assertEqual(res_skip['holds']['agy-claude']['code'], 'manual_hold')
        self.assertIn('antigravity', pod_state['paused'])

        # 5) Interrupted 5h write (pending in records, landed in Pod) recovers cleanly to active without re-running Pod.
        until_iso = dt.datetime.fromtimestamp(s_reset, tz=dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        ttl_expected = int(s_reset - now[0])
        pod_state['paused'] = {
            'agy-gemini': {
                'agent': 'agy-gemini', 'owner': 'ce-quota', 'reason': 'agy 5-hour window empty',
                'until': until_iso, 'ttl': ttl_expected,
            },
        }
        records = {
            'paused_providers': {
                'agy-gemini': {
                    'episode': f'agy-5h-pause:agy-gemini:{int(s_reset)}',
                    'pool': 'agy-gemini', 'stage': 'paused', 'window': 'session',
                    'owner': 'ce-quota', 'trigger': 'auto', 'reason': 'agy 5-hour window empty',
                    'resets_at': None, 'session_resets_at': s_reset, 'ttl': ttl_expected,
                    'has_expiry': True, 'source': 'agy-usage', 'at': now[0],
                    'status': 'pending', 'hold_verified': False,
                },
            },
        }
        calls_before = len(pod_calls)
        qh.upkeep(None, records, None, agy_usage=snap(20.0, 100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), calls_before)
        rec = records['paused_providers']['agy-gemini']
        self.assertEqual(rec['status'], 'active')
        self.assertTrue(rec['hold_verified'])
        self.assertEqual(rec['hold']['reason'], 'agy 5-hour window empty')

    def test_monitor_sweep_samples_fresh_quota_clock_after_delayed_sweep(self):
        """#752 a2.1: delayed Monitor.sweep() samples fresh quota clock, preserves live vs injected clock, and avoids cache poisoning."""
        import datetime as dt
        import time as _time
        import om_admin_store as st
        import om_monitor as mon
        import om_orca_quota as oq

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(
                setup={'release': '5.0.143', 'at': '2026-12-03T00:00:00+00:00'}, mode='normal',
            ))
            mon.enable(store, by='test')
            store.update_state(lambda s: s['monitoring'].update(investigate=False))

            t0 = dt.datetime(2026, 12, 3, 3, 45, tzinfo=dt.timezone.utc).timestamp()
            now = [t0]
            notices = []
            paused_cfg = root / 'pod-config.yaml'
            paused_cfg.write_text('schema: pod/v2\npaused_agents: []\n')

            def fake_relay(req):
                if req['op'] == 'notice.send':
                    notices.append(req)
                    return {'ok': True, 'message_id': len(notices)}
                return {'ok': True}

            def fresh_orca_payload(ts: float) -> dict:
                updated_ms = int((ts - 2.0) * 1000)
                weekly_reset = int((ts + 5 * 86400) * 1000)
                session_reset = int((ts + 3 * 3600) * 1000)
                return {
                    'ok': True,
                    'result': {
                        'rateLimits': {
                            'claude': {
                                'status': 'ok',
                                'updatedAt': updated_ms,
                                'weekly': {'usedPercent': 20.0, 'windowMinutes': 10080, 'resetsAt': weekly_reset},
                                'fableWeekly': {'usedPercent': 10.0, 'windowMinutes': 10080, 'resetsAt': weekly_reset},
                            },
                            'codex': {
                                'status': 'ok',
                                'updatedAt': updated_ms,
                                'weekly': {'usedPercent': 15.0, 'windowMinutes': 10080, 'resetsAt': weekly_reset},
                            },
                            'antigravity': {
                                'status': 'ok',
                                'updatedAt': updated_ms,
                                'weekly': {'usedPercent': 24.0, 'windowMinutes': 10080, 'resetsAt': weekly_reset},
                                'session': {'usedPercent': 5.0, 'windowMinutes': 300, 'resetsAt': session_reset},
                                'buckets': [
                                    {'group': 'Gemini Models', 'usedPercent': 24.0, 'windowMinutes': 10080, 'resetsAt': weekly_reset},
                                    {'group': 'Claude and GPT models', 'usedPercent': 40.0, 'windowMinutes': 10080, 'resetsAt': weekly_reset},
                                ],
                            },
                        },
                    },
                }

            orca_calls = 0
            agy_calls = 0

            def fake_orca_read(*, timeout=20.0):
                nonlocal orca_calls
                orca_calls += 1
                return fresh_orca_payload(now[0])

            def fake_agy_read(*, timeout=20.0):
                nonlocal agy_calls
                agy_calls += 1
                return {'ok': False, 'code': 'unexpected'}

            def delayed_watch_upkeep(_sweep_start_now):
                # Simulate a 65s watch_upkeep/collect delay (> TIME_FORWARD_SKEW=60s) with zero sleeps.
                now[0] += 65.0
                return {}

            monitor = mon.Monitor(
                root=root / 'monitor',
                store=store,
                collectors={'world': lambda: {'findings': [], 'covers': [], 'context': {}}},
                relay=fake_relay,
                admin=lambda: types.SimpleNamespace(reconcile=lambda: [], announce_pending=lambda: None),
                who=lambda: {'kind': 'monitor', 'peer': 'monitor', 'unit': 'om-monitor.service'},
                systemctl=lambda argv: (0, ''),
                clock=lambda: now[0],
                held=lambda paths: set(),
                watch_upkeep=delayed_watch_upkeep,
                status_refresh=lambda *a, **kw: {'status': 'fixture'},
                pod_config_reader=lambda: {
                    'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok',
                    'paused_agents': [], 'soft_drained_agents': [],
                },
            )

            with (patch.object(qh, 'POD_CONFIG_DEFAULT', paused_cfg),
                  patch('om_claude_usage.tick', return_value=None),
                  patch.object(oq, '_default_orca_read', side_effect=fake_orca_read),
                  patch.object(oq, '_default_agy_read', side_effect=fake_agy_read)):
                # Sweep 1: delayed by 65s; fresh Orca readings must stay ok, not poison cache, and not trigger agy fallback.
                monitor.sweep()
                self.assertEqual(orca_calls, 1)
                self.assertEqual(agy_calls, 0, 'fresh Orca Antigravity must not trigger agy fallback after a delayed sweep')
                cache_doc = json.loads((monitor.root / oq.CACHE_NAME).read_text())
                self.assertGreaterEqual(cache_doc['fetched_at'], t0 + 65.0)
                for prov in ('claude', 'codex', 'antigravity'):
                    self.assertEqual(cache_doc['snapshot']['providers'][prov]['state'], 'ok')
                self.assertEqual(cache_doc['snapshot']['providers']['antigravity']['source'], 'orca')
                last = monitor.load()['quota_handoff_last']
                self.assertEqual(last['assessments']['agy-gemini']['stage'], 'healthy')
                self.assertEqual(last['assessments']['agy-gemini']['source'], 'orca')
                self.assertEqual(last['actions'], [])
                self.assertEqual(notices, [])

                # Sweep 2: concurrent projection writes a fresh cache entry while watch_upkeep takes 65s; sweep reuses it.
                def delayed_watch_with_concurrent_cache(_sweep_start_now):
                    now[0] += 65.0
                    oq.read_quota(
                        now=now[0] - 3.0,
                        state_dir=monitor.root,
                        force_refresh=True,
                        runner=lambda: fresh_orca_payload(now[0] - 3.0),
                        agy_runner=fake_agy_read,
                    )
                    return {}

                monitor._watch_upkeep = delayed_watch_with_concurrent_cache
                monitor.sweep()
                self.assertEqual(orca_calls, 1, 'delayed sweep must reuse concurrent fresh cache entry')
                self.assertEqual(agy_calls, 0)

            # Live-clock semantics: default Monitor (clock=time.time) passes now=None to read_quota().
            seen_now = []

            def spy_read_quota(*, now=None, state_dir=None, **kwargs):
                seen_now.append(now)
                return None

            live_monitor = mon.Monitor(
                root=root / 'monitor-live',
                store=store,
                collectors={'world': lambda: {'findings': [], 'covers': [], 'context': {}}},
                relay=fake_relay,
                admin=lambda: types.SimpleNamespace(reconcile=lambda: [], announce_pending=lambda: None),
                who=lambda: {'kind': 'monitor', 'peer': 'monitor', 'unit': 'om-monitor.service'},
                systemctl=lambda argv: (0, ''),
                clock=_time.time,
                held=lambda paths: set(),
                watch_upkeep=lambda t: {},
                status_refresh=lambda *a, **kw: {'status': 'fixture'},
                pod_config_reader=lambda: {
                    'path': str(paused_cfg), 'status': 'ok',
                    'paused_agents': [], 'soft_drained_agents': [],
                },
            )
            with (patch.object(qh, 'POD_CONFIG_DEFAULT', paused_cfg),
                  patch('om_claude_usage.tick', return_value=None),
                  patch.object(oq, 'read_quota', side_effect=spy_read_quota)):
                live_monitor.sweep()
            self.assertEqual(seen_now, [None], 'live Monitor.sweep() must pass now=None to read_quota()')

    def test_stop_then_commit_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            subprocess.run(['git', '-C', str(repo), 'init'], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.test'], check=True)
            subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
            tracked = repo / 'app.py'
            tracked.write_text('x = 1\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'app.py'], check=True)
            subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True, capture_output=True)
            tracked.write_text('x = 2\n')
            (repo / 'scratch.untracked').write_text('do-not-commit\n')

            # Refuses if worker is not idle.
            refused = qh.stop_then_commit(repo, objective='wp31', from_agent='antigravity',
                                          to_agent='codex', is_idle=lambda: False)
            self.assertEqual((refused['ok'], refused['code']), (False, 'worker_not_idle'))

            # Commits ONLY tracked changes when idle with cleanup callbacks and honest Handoff-State trailer.
            cleaned = []
            done = qh.stop_then_commit(repo, objective='wp31', from_agent='antigravity',
                                       to_agent='codex', is_idle=lambda: True,
                                       cleanup_callbacks=[lambda: cleaned.append('lease_released')],
                                       test_runner=lambda _: True)
            self.assertEqual(cleaned, ['lease_released'])
            self.assertEqual(done['cleanups'], ['ok'])
            self.assertTrue(done['ok'] and done['committed'])
            self.assertEqual(done['handoff_state'], 'green')
            self.assertIn('WIP(handoff): wp31 (antigravity -> codex)', done['message'])
            self.assertIn('Handoff-State: green', done['message'])
            # Untracked file was NOT committed.
            show = subprocess.run(['git', '-C', str(repo), 'show', '--stat', '--format=%B', 'HEAD'],
                                  check=True, capture_output=True, text=True).stdout
            self.assertIn('app.py', show)
            self.assertNotIn('scratch.untracked', show)

    def test_a31_pool_helpers_support_pool_keys_and_owner_semantics(self):
        """#752 a3.1 regression: helpers admit AGY pools while keeping manual unowned holds intact."""
        now = 1_790_000_000.0
        calls, notices, state = [], [], {}
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})
        runner = lambda argv: (calls.append(list(argv)), (0, b'ok', b''))[1]

        # 1) Pool-aware CLI helpers accept PROVIDERS + AGY_POOLS and reject invalid targets.
        for target in ('claude', 'codex', 'antigravity', 'agy-gemini', 'agy-claude'):
            self.assertTrue(qh.set_agent_drained(target, runner=runner)['ok'])
            self.assertTrue(qh.set_agent_paused(target, True, runner=runner)['ok'])
            self.assertTrue(qh.set_agent_paused(target, False, runner=runner)['ok'])
        for bad_target in ('claude-max', 'unknown', ''):
            with self.assertRaises(ValueError):
                qh.set_agent_drained(bad_target, runner=runner)
            with self.assertRaises(ValueError):
                qh.set_agent_paused(bad_target, True, runner=runner)

        # 4) Manual pool hold stays intact under automated AGY reconciliation (never cleared or overwritten).
        read_cfg, hold_runner, auto_calls, _, pod_state = self._make_fake_pod_env(clock=lambda: now)
        pod_state['drained']['agy-gemini'] = {'owner': None, 'reason': None, 'until': None, 'ttl': None}
        pod_state['paused']['agy-claude'] = {'owner': None, 'reason': None, 'until': None, 'ttl': None}
        assessments = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'hard_handoff',
                           'remaining_percent': 0.0, 'weekly_remaining_percent': 0.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
            'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                           'remaining_percent': 90.0, 'weekly_remaining_percent': 90.0,
                           'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
        }
        res_auto = qh.reconcile_paused_agents(
            admin, state, assessments, paused_now=[], now=now + 30,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(auto_calls, [])
        by_pool = {item['pool']: item for item in res_auto['skipped']}
        self.assertEqual(by_pool['agy-gemini']['code'], 'manual_hold')
        self.assertEqual(by_pool['agy-claude']['code'], 'manual_hold')

    def test_a32_block_form_paused_agents_with_agy_owner_preserves_metered_readback_and_fails_closed(self):
        """#752 a3.2 regression: block-form paused_agents with AGY owner never blinds Claude/Codex readback; live default reuses bounded Pod JSON and fails closed on unreadable config; explicit config_path preserves legacy behavior."""
        now = 1_790_000_000.0
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})

        block_yaml = (
            'schema: pod/v2\n'
            'paused_agents:\n'
            '  claude: null\n'
            '  agy-claude: owner=om-quota reason="quota pause"\n'
            'soft_drained_agents: []\n'
        )
        seq_yaml = (
            'schema: pod/v2\n'
            'paused_agents:\n'
            '  - codex\n'
            '  - agy-gemini\n'
        )

        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / 'config.yaml'
            cfg.write_text(block_yaml)
            seq_cfg = pathlib.Path(tmp) / 'seq.yaml'
            seq_cfg.write_text(seq_yaml)

            # 1) Explicit-path read_paused_agents handles block-form YAML with AGY owner metadata cleanly.
            self.assertEqual(qh.read_paused_agents(cfg), ['claude'])
            self.assertEqual(qh.read_paused_agents(seq_cfg), ['codex'])

            # 2) Default live path (paused_now=None, config_path=None, has_agy=True) reuses bounded Pod JSON before METERED_PROVIDERS loop.
            read_cfg, hold_runner, agy_calls, _, pod_state = self._make_fake_pod_env(path=cfg, clock=lambda: now)
            pod_state['paused'] = {
                'claude': {'owner': None, 'reason': None, 'until': None, 'ttl': None},
                'agy-claude': {'owner': 'ce-quota', 'reason': 'quota pause', 'until': None, 'ttl': None},
            }
            read_count = 0

            def counting_read_cfg():
                nonlocal read_count
                read_count += 1
                return read_cfg()

            metered_calls = []
            metered_runner = lambda argv: (metered_calls.append(list(argv)), (0, b'ok', b''))[1]
            records = {'paused_providers': {
                'claude': {'episode': 'pause:claude:1', 'stage': 'paused', 'paused_at': now - 600, 'resets_at': now + 3600},
                'agy-claude': {
                    'episode': 'agy-pause:agy-claude:1', 'pool': 'agy-claude', 'stage': 'paused',
                    'owner': 'ce-quota', 'trigger': 'auto', 'reason': 'quota pause',
                    'resets_at': now + 3600, 'source': 'agy-usage', 'at': now - 600,
                    'status': 'active', 'hold_verified': True,
                    'hold': {'agent': 'agy-claude', 'owner': 'ce-quota', 'reason': 'quota pause', 'until': None, 'ttl': None},
                },
            }}
            claude_low = {'provider': 'claude', 'stage': 'hard_handoff', 'remaining_percent': 0.5,
                          'weekly_remaining_percent': 0.5,
                          'resets_at': now + 3600, 'window': 'seven_day'}
            agy_pair = {
                'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                               'remaining_percent': 50.0, 'weekly_remaining_percent': 50.0,
                               'resets_at': now + 86400, 'window': 'weekly', 'source': 'agy-usage'},
                'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'hard_handoff',
                               'remaining_percent': 0.0, 'weekly_remaining_percent': 0.0,
                               'resets_at': now + 3600, 'window': 'weekly', 'source': 'agy-usage'},
            }
            with patch.object(qh, 'POD_CONFIG_DEFAULT', cfg):
                # At <=1%: claude is already paused -> 0 duplicate pause commands, and Pod JSON read ONCE (reused!).
                res_hold = qh.reconcile_paused_agents(
                    admin, records, {'claude': claude_low, **agy_pair},
                    paused_now=None, runner=metered_runner, now=now,
                    pod_config_reader=counting_read_cfg, agy_hold_runner=hold_runner,
                )
                self.assertEqual(metered_calls, [])
                self.assertEqual(agy_calls, [])
                self.assertEqual(read_count, 1)
                self.assertIn('claude', res_hold['paused'])
                self.assertIn('agy-claude', res_hold['paused'])

                # At >5%: claude IS recognized as paused -> auto-unpaused cleanly via legacy runner!
                claude_recovered = dict(claude_low, stage='healthy', remaining_percent=20.0, weekly_remaining_percent=20.0)
                res_unpause = qh.reconcile_paused_agents(
                    admin, records, {'claude': claude_recovered, **agy_pair},
                    paused_now=None, runner=metered_runner, now=now + 60,
                    pod_config_reader=counting_read_cfg, agy_hold_runner=hold_runner,
                )
                self.assertEqual(metered_calls, [['pod', 'models', '--unpause', 'claude']])
                self.assertNotIn('claude', records['paused_providers'])
                self.assertEqual(res_unpause['actions'][0], {'action': 'unpause', 'provider': 'claude', 'ok': True})

                # 3) Fail closed on unreadable/invalid/absent/wrong-path Pod JSON on default live path (never assume paused=[]).
                metered_calls.clear()
                for bad_payload, expected_code in (
                    (None, 'pod_config_unreadable'),
                    ({'path': str(cfg), 'status': 'invalid', 'paused_agents': [], 'soft_drained_agents': []}, 'pod_config_invalid'),
                    ({'path': str(cfg), 'status': 'absent', 'paused_agents': [], 'soft_drained_agents': []}, 'pod_config_absent'),
                    ({'path': '/tmp/wrong.yaml', 'status': 'ok', 'paused_agents': [], 'soft_drained_agents': []}, 'pod_config_path_mismatch'),
                ):
                    pod_state['override_config'] = lambda p=bad_payload: p
                    res_bad = qh.reconcile_paused_agents(
                        admin, {'paused_providers': {}}, {'claude': claude_low, **agy_pair},
                        paused_now=None, runner=metered_runner, now=now + 120,
                        pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
                    )
                    self.assertEqual(metered_calls, [], expected_code)
                    self.assertEqual(agy_calls, [], expected_code)
                    self.assertEqual(res_bad['actions'], [], expected_code)
                    self.assertEqual(res_bad['holds']['claude']['status'], 'uncertain', expected_code)
                    self.assertEqual(res_bad['holds']['claude']['code'], expected_code, expected_code)
                pod_state['override_config'] = None

            # 4) Explicit config_path path uses read_paused_agents(config_path) and never invokes default live Pod JSON reader.
            explicit_calls = []
            explicit_runner = lambda argv: (explicit_calls.append(list(argv)), (0, b'ok', b''))[1]
            explicit_records = {'paused_providers': {
                'claude': {'episode': 'pause:claude:1', 'stage': 'paused', 'paused_at': now - 600, 'resets_at': now + 3600},
            }}
            with patch.object(qh, '_default_agy_config_reader', side_effect=AssertionError('explicit config_path must not call live Pod JSON')):
                qh.reconcile_paused_agents(
                    admin, explicit_records, {'claude': claude_low},
                    paused_now=None, runner=explicit_runner, now=now, config_path=cfg,
                )
                self.assertEqual(explicit_calls, [])
                qh.reconcile_paused_agents(
                    admin, explicit_records, {'claude': claude_recovered},
                    paused_now=None, runner=explicit_runner, now=now + 60, config_path=cfg,
                )
                self.assertEqual(explicit_calls, [['pod', 'models', '--unpause', 'claude']])

    def test_a33_agy_reset_detection_enforces_boundary_and_jitter_tolerance(self):
        """#752 a3.3 regression: AGY reset confirmation requires the old boundary to pass and the new reset to advance beyond the jitter tolerance."""
        now = 1_790_000_000.0
        boundary = now + 3600.0
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})
        read_cfg, hold_runner, calls, _, pod_state = self._make_fake_pod_env(clock=lambda: now)
        records: dict = {}

        def make_assess(rem: float, reset_ts: float, stage: str | None = None) -> dict:
            st_val = stage or ('hard_handoff' if rem == 0 else 'healthy')
            return {
                'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': st_val,
                               'remaining_percent': rem, 'weekly_remaining_percent': rem,
                               'resets_at': reset_ts, 'window': 'weekly', 'source': 'agy-usage'},
                'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                               'remaining_percent': 80.0, 'weekly_remaining_percent': 80.0,
                               'resets_at': boundary + 86400.0, 'window': 'weekly', 'source': 'agy-usage'},
            }

        # Seed active pause with resets_at = boundary.
        res_seed = qh.reconcile_paused_agents(
            admin, records, make_assess(0.0, boundary), paused_now=[], now=now,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertTrue(res_seed['actions'][0]['verified'])
        self.assertEqual(len(calls), 1)

        # 1) Before exact old boundary (now = boundary - 1s), even a +7d jump must not confirm reset.
        res_early = qh.reconcile_paused_agents(
            admin, records, make_assess(0.0, boundary + 7 * 86400.0), paused_now=[], now=boundary - 1.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_early['observed_resets'], [])
        self.assertEqual(records.get('agy_resets', []), [])
        self.assertIn('agy-gemini', pod_state['paused'])

        # 2) After old boundary (now = boundary + 10s), +30s reset_time jitter (within 120s tolerance) at zero must not record a reset.
        res_jitter30 = qh.reconcile_paused_agents(
            admin, records, make_assess(0.0, boundary + 30.0), paused_now=[], now=boundary + 10.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_jitter30['observed_resets'], [])
        self.assertEqual(records.get('agy_resets', []), [])
        self.assertEqual(records['agy_windows']['agy-gemini']['resets_at'], boundary)
        self.assertIn('agy-gemini', pod_state['paused'])

        # 3) Exact tolerance boundary (+120.0s) is STILL jitter (requires strictly > 120.0s).
        res_jitter120 = qh.reconcile_paused_agents(
            admin, records, make_assess(0.0, boundary + qh.RESET_JITTER_TOLERANCE_S), paused_now=[], now=boundary + 10.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_jitter120['observed_resets'], [])
        self.assertEqual(records.get('agy_resets', []), [])
        self.assertIn('agy-gemini', pod_state['paused'])

        # 4) External removal check (Combination D) also enforces jitter tolerance: +30s jitter at zero stays config_changed_removed (does not re-pause).
        saved_hold = pod_state['paused'].pop('agy-gemini')
        res_ext_jitter = qh.reconcile_paused_agents(
            admin, records, make_assess(0.0, boundary + 30.0), paused_now=[], now=boundary + 10.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_ext_jitter['holds']['agy-gemini']['code'], 'config_changed_removed')
        self.assertIn('agy-gemini', records['paused_providers'])
        pod_state['paused']['agy-gemini'] = saved_hold
        records['paused_providers']['agy-gemini']['status'] = 'active'

        # 5) Past exact old boundary AND new reset > boundary + 120s (+121s): confirms reset, records agy_resets, and unpauses at 4.0%!
        new_boundary = boundary + qh.RESET_JITTER_TOLERANCE_S + 1.0
        res_confirmed = qh.reconcile_paused_agents(
            admin, records, make_assess(4.0, new_boundary), paused_now=[], now=boundary + 10.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
        )
        self.assertEqual(calls[-1], ('unpause', 'agy-gemini', 'ce-quota', None))
        self.assertEqual(len(records['agy_resets']), 1)
        self.assertEqual(records['agy_resets'][0]['old_resets_at'], boundary)
        self.assertEqual(records['agy_resets'][0]['new_resets_at'], new_boundary)
        self.assertNotIn('agy-gemini', pod_state['paused'])
        self.assertNotIn('agy-gemini', records['paused_providers'])

    def test_a34_unpause_crash_recovery_and_manual_removal_fail_closed(self):
        """#752 a3.4 regression: unpause persists status='pending' before hold_runner; crash before unpause followed by hold-present recovery OR immediate manual removal at 0%/unknown never mistakes removal for unpause_confirmed or re-pauses over owner intent."""
        now = 1_790_000_000.0
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})

        def make_assess(stage: str, rem: float | None = None, reset_offset: float | None = None) -> dict:
            if stage == 'unknown':
                gem = {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'unknown',
                       'remaining_percent': None, 'weekly_remaining_percent': None,
                       'resets_at': None, 'window': None, 'source': None}
            else:
                gem = {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': stage,
                       'remaining_percent': rem, 'weekly_remaining_percent': rem,
                       'resets_at': now + reset_offset if reset_offset is not None else None, 'window': 'weekly', 'source': 'agy-usage'}
            return {
                'agy-gemini': gem,
                'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                               'remaining_percent': 80.0, 'weekly_remaining_percent': 80.0,
                               'resets_at': now + 86400.0, 'window': 'weekly', 'source': 'agy-usage'},
            }

        # Sub-case A: Crash before hold_runner('unpause'), intermediate sweep with hold still present at unknown / zero, then manual removal at 0%.
        for mid_assess in (make_assess('unknown'), make_assess('hard_handoff', 0.0)):
            read_cfg, base_runner, calls, _, pod_state = self._make_fake_pod_env(clock=lambda: now)
            records: dict = {}
            qh.reconcile_paused_agents(
                admin, records, make_assess('hard_handoff', 0.0), paused_now=[], now=now,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            self.assertEqual(records['paused_providers']['agy-gemini']['status'], 'active')
            self.assertIn('agy-gemini', pod_state['paused'])

            persisted_before_unpause = []

            def crashing_unpause_runner(action, pool, *, owner, reason=None):
                persisted_before_unpause.append(dict(records['paused_providers']['agy-gemini']))
                raise RuntimeError('simulated crash before pod unpause')

            with self.assertRaises(RuntimeError):
                qh.reconcile_paused_agents(
                    admin, records, make_assess('healthy', 20.0), paused_now=[], now=now + 60,
                    pod_config_reader=read_cfg, agy_hold_runner=crashing_unpause_runner,
                )
            # Pre-call persistence MUST mark status='pending' AND pending_action='unpause'.
            self.assertEqual(persisted_before_unpause[0]['status'], 'pending')
            self.assertEqual(persisted_before_unpause[0]['pending_action'], 'unpause')
            self.assertEqual(records['paused_providers']['agy-gemini']['status'], 'pending')
            self.assertEqual(records['paused_providers']['agy-gemini']['pending_action'], 'unpause')

            # Intermediate sweep while hold is still present clears stuck pending_action and restores status='active'.
            calls_before_mid = len(calls)
            qh.reconcile_paused_agents(
                admin, records, mid_assess, paused_now=[], now=now + 120,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            self.assertEqual(len(calls), calls_before_mid)
            self.assertEqual(records['paused_providers']['agy-gemini']['status'], 'active')
            self.assertNotIn('pending_action', records['paused_providers']['agy-gemini'])

            # Owner manually removes the pause at 0%: MUST classify as config_changed_removed (NOT unpause_confirmed) and NEVER re-pause!
            pod_state['paused'].pop('agy-gemini')
            res_manual_rm = qh.reconcile_paused_agents(
                admin, records, make_assess('hard_handoff', 0.0), paused_now=[], now=now + 180,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            self.assertEqual(len(calls), calls_before_mid)
            self.assertEqual(res_manual_rm['holds']['agy-gemini']['status'], 'uncertain')
            self.assertEqual(res_manual_rm['holds']['agy-gemini']['code'], 'config_changed_removed')
            self.assertIn('agy-gemini', records['paused_providers'])
            self.assertNotIn('agy-gemini', pod_state['paused'])

            # Following sweep at 0% STILL fails closed and does NOT re-pause over owner intent.
            res_next = qh.reconcile_paused_agents(
                admin, records, make_assess('hard_handoff', 0.0), paused_now=[], now=now + 240,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            self.assertEqual(len(calls), calls_before_mid)
            self.assertEqual(res_next['holds']['agy-gemini']['code'], 'config_changed_removed')
            self.assertNotIn('agy-gemini', pod_state['paused'])

        # Sub-case B: Crash before hold_runner('unpause') IMMEDIATELY followed by manual removal (no intermediate sweep) at 0% or unknown.
        for after_crash_assess in (make_assess('hard_handoff', 0.0), make_assess('unknown')):
            read_cfg, base_runner, calls, _, pod_state = self._make_fake_pod_env(clock=lambda: now)
            records = {}
            qh.reconcile_paused_agents(
                admin, records, make_assess('hard_handoff', 0.0), paused_now=[], now=now,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            calls_after_pause = len(calls)

            def crash_before_pod(action, pool, *, owner, reason=None):
                raise RuntimeError('crash before pod')

            with self.assertRaises(RuntimeError):
                qh.reconcile_paused_agents(
                    admin, records, make_assess('healthy', 20.0), paused_now=[], now=now + 60,
                    pod_config_reader=read_cfg, agy_hold_runner=crash_before_pod,
                )
            # Owner manually removes hold BEFORE next sweep runs!
            pod_state['paused'].pop('agy-gemini')

            res_imm = qh.reconcile_paused_agents(
                admin, records, after_crash_assess, paused_now=[], now=now + 120,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            self.assertEqual(len(calls), calls_after_pause)
            self.assertEqual(res_imm['holds']['agy-gemini']['status'], 'uncertain')
            self.assertEqual(res_imm['holds']['agy-gemini']['code'], 'config_changed_removed')
            self.assertEqual(records['paused_providers']['agy-gemini']['status'], 'uncertain')
            self.assertNotIn('pending_action', records['paused_providers']['agy-gemini'])
            self.assertNotIn('agy-gemini', pod_state['paused'])

            # Subsequent sweep at 0% MUST still fail closed and never re-pause over owner intent.
            res_sub = qh.reconcile_paused_agents(
                admin, records, make_assess('hard_handoff', 0.0), paused_now=[], now=now + 180,
                pod_config_reader=read_cfg, agy_hold_runner=base_runner,
            )
            self.assertEqual(len(calls), calls_after_pause)
            self.assertEqual(res_sub['holds']['agy-gemini']['code'], 'config_changed_removed')
            self.assertNotIn('agy-gemini', pod_state['paused'])

    def test_agy_834_no_weekly_drain_legacy_migration_and_safeguards(self):
        """#834: weekly 2-3% leaves both AGY pools open; migrates only OS's matched legacy 3% weekly drain with stale/manual/foreign/provider-wide protection, direct pause transitions, and retry/crash recovery."""
        import datetime as dt

        t0 = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        now = [t0]
        w_reset = t0 + 4 * 86400.0
        s_reset = t0 + 1800.0
        notices = []
        admin = types.SimpleNamespace(relay=lambda payload: notices.append(payload) or {'ok': True})
        pod_state = {'paused': {}, 'drained': {}}
        pod_calls = []
        modes = []

        def read_cfg():
            doc = {
                'path': str(qh.POD_CONFIG_DEFAULT),
                'status': 'ok',
                'paused_agents': list(pod_state['paused']),
                'soft_drained_agents': list(pod_state['drained']),
            }
            if pod_state['paused']:
                doc['paused_meta'] = dict(pod_state['paused'])
            if pod_state['drained']:
                doc['soft_drained_meta'] = dict(pod_state['drained'])
            return doc

        def hold_runner(action, pool, *, owner, reason=None, ttl=None):
            pod_calls.append((action, pool, owner, reason, ttl))
            mode = modes.pop(0) if modes else 'ok'
            if mode == 'fail':
                return {'ok': False, 'rc': 2, 'stdout': '', 'stderr': 'transient error'}
            until_iso = (
                dt.datetime.fromtimestamp(now[0] + ttl, tz=dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
                if ttl is not None else None
            )
            if action == 'pause':
                pod_state['drained'].pop(pool, None)
                pod_state['paused'][pool] = {
                    'agent': pool, 'owner': owner, 'reason': reason, 'until': until_iso, 'ttl': ttl,
                }
            elif action == 'unpause':
                pod_state['paused'].pop(pool, None)
                pod_state['drained'].pop(pool, None)
            if mode == 'crash_after_write':
                raise RuntimeError('crash after unpause')
            return {'ok': True, 'rc': 0, 'stdout': 'Saved', 'stderr': ''}

        def make_snap(*, gem_w=97.5, cld_w=97.0, gem_5h=20.0, cld_5h=None, stale=False, weekly_expired=False):
            gem_entry = {
                'available': not weekly_expired, 'stale': stale,
                'state': 'stale' if stale else ('expired' if weekly_expired else 'ok'),
                'updated_at': now[0] - (700.0 if stale else 5.0), 'source': 'agy-usage',
                'weekly': {'used_percent': gem_w, 'resets_at': w_reset, 'expired': weekly_expired},
            }
            if weekly_expired:
                gem_entry['code'] = 'window_expired'
            if gem_5h is not None:
                gem_entry['session'] = {'used_percent': gem_5h, 'resets_at': s_reset, 'expired': False}
            cld_entry = {
                'available': not weekly_expired, 'stale': stale,
                'state': 'stale' if stale else ('expired' if weekly_expired else 'ok'),
                'updated_at': now[0] - (700.0 if stale else 5.0), 'source': 'agy-usage',
                'weekly': {'used_percent': cld_w, 'resets_at': w_reset, 'expired': weekly_expired},
            }
            if weekly_expired:
                cld_entry['code'] = 'window_expired'
            if cld_5h is not None:
                cld_entry['session'] = {'used_percent': cld_5h, 'resets_at': s_reset, 'expired': False}
            return {
                'ok': True,
                'providers': {'antigravity': {'source': 'agy-usage'}},
                'pools': {'agy-gemini': gem_entry, 'agy-claude': cld_entry},
            }

        def seed_legacy_drain(records_dict, pool):
            hold = {'agent': pool, 'owner': qh.AGY_HOLD_OWNER, 'reason': qh.AGY_DRAIN_REASON, 'until': None, 'ttl': None}
            pod_state['drained'][pool] = dict(hold)
            records_dict.setdefault('paused_providers', {})[pool] = {
                'episode': f'agy-drain:{pool}:{int(w_reset)}',
                'pool': pool, 'stage': 'drained', 'window': 'weekly',
                'owner': qh.AGY_HOLD_OWNER, 'trigger': 'auto', 'reason': qh.AGY_DRAIN_REASON,
                'resets_at': w_reset, 'source': 'agy-usage', 'at': now[0] - 600.0,
                'status': 'active', 'hold_verified': True, 'hold': dict(hold),
            }

        # 1) Clean pools at weekly 2-3% (3.0%, 2.5%, 2.0%) stay open on both AGY pools.
        records: dict = {}
        for rem_pct in (3.0, 2.5, 2.0):
            used = 100.0 - rem_pct
            res = qh.upkeep(
                admin, records, None, agy_usage=make_snap(gem_w=used, cld_w=used), now=now[0],
                pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            )
            self.assertEqual(res['assessments']['agy-gemini']['stage'], 'healthy', rem_pct)
            self.assertEqual(res['assessments']['agy-claude']['stage'], 'healthy', rem_pct)
        self.assertEqual(pod_calls, [])
        self.assertEqual(pod_state['paused'], {})
        self.assertEqual(pod_state['drained'], {})

        # 2) Legacy 3% weekly drain stays untouched on stale reading or missing/expired weekly reading (even if 5h healthy).
        pod_state['paused']['antigravity'] = {
            'agent': 'antigravity', 'owner': None, 'reason': 'owner hold', 'until': None, 'ttl': None,
        }
        seed_legacy_drain(records, 'agy-gemini')
        seed_legacy_drain(records, 'agy-claude')
        qh.upkeep(admin, records, None, agy_usage=make_snap(gem_w=97.5, cld_w=97.5, stale=True), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        qh.upkeep(admin, records, None, agy_usage=make_snap(gem_w=97.5, cld_w=97.5, weekly_expired=True), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [])
        self.assertEqual(set(pod_state['drained']), {'agy-gemini', 'agy-claude'})

        # 3) Fresh 2-3% weekly reading migrates BOTH legacy drains to open while preserving provider-wide antigravity hold.
        res_mig = qh.upkeep(admin, records, None, agy_usage=make_snap(gem_w=97.5, cld_w=97.0), now=now[0],
                            pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [
            ('unpause', 'agy-gemini', 'ce-quota', None, None),
            ('unpause', 'agy-claude', 'ce-quota', None, None),
        ])
        self.assertEqual(pod_state['drained'], {})
        self.assertEqual(list(pod_state['paused']), ['antigravity'])
        self.assertEqual(records.get('paused_providers', {}), {})
        self.assertTrue(all(a['verified'] for a in res_mig['actions']))

        # 4) Legacy drain transitions directly to weekly pause on fresh <=1% weekly (even when 5h is also empty -> weekly wins).
        pod_calls.clear()
        seed_legacy_drain(records, 'agy-gemini')
        qh.upkeep(admin, records, None, agy_usage=make_snap(gem_w=100.0, cld_w=20.0, gem_5h=100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [('pause', 'agy-gemini', 'ce-quota', 'quota pause', None)])
        self.assertNotIn('agy-gemini', pod_state['drained'])
        self.assertEqual(pod_state['paused']['agy-gemini']['reason'], 'quota pause')
        self.assertIsNone(pod_state['paused']['agy-gemini']['until'])
        self.assertEqual(records['paused_providers']['agy-gemini']['window'], 'weekly')

        # 5) Legacy drain transitions directly to 5-hour pause (with TTL) when weekly is 2.5% and 5-hour is empty (<=1%).
        pod_calls.clear()
        pod_state['paused'].pop('agy-gemini', None)
        records.clear()
        seed_legacy_drain(records, 'agy-gemini')
        qh.upkeep(admin, records, None, agy_usage=make_snap(gem_w=97.5, cld_w=20.0, gem_5h=100.0), now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [('pause', 'agy-gemini', 'ce-quota', 'agy 5-hour window empty', 1800)])
        self.assertNotIn('agy-gemini', pod_state['drained'])
        self.assertEqual(pod_state['paused']['agy-gemini']['reason'], 'agy 5-hour window empty')
        self.assertIsNotNone(pod_state['paused']['agy-gemini']['until'])
        self.assertEqual(records['paused_providers']['agy-gemini']['window'], 'session')

        # 6) Manual, foreign, unrecorded, and config-changed drains stay untouched while provider-wide hold stays intact.
        pod_calls.clear()
        pod_state['paused'] = {
            'antigravity': {'agent': 'antigravity', 'owner': None, 'reason': 'owner hold', 'until': None, 'ttl': None},
        }
        pod_state['drained'] = {
            'agy-gemini': {'agent': 'agy-gemini', 'owner': None, 'reason': 'quota drain', 'until': None, 'ttl': None},
            'agy-claude': {'agent': 'agy-claude', 'owner': 'other-bot', 'reason': 'quota drain', 'until': None, 'ttl': None},
        }
        res_prot1 = qh.upkeep(admin, {}, None, agy_usage=make_snap(gem_w=97.5, cld_w=97.5), now=now[0],
                              pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [])
        self.assertEqual(res_prot1['holds']['agy-gemini']['code'], 'manual_hold')
        self.assertEqual(res_prot1['holds']['agy-claude']['code'], 'foreign_hold')

        # Unrecorded om-quota drain (no record) and config-changed drain (reason edited) both stay untouched.
        pod_state['drained'] = {
            'agy-gemini': {'agent': 'agy-gemini', 'owner': 'ce-quota', 'reason': 'quota drain', 'until': None, 'ttl': None},
        }
        rec_changed: dict = {}
        seed_legacy_drain(rec_changed, 'agy-claude')
        pod_state['drained']['agy-claude']['reason'] = 'manual override'
        res_prot2 = qh.upkeep(admin, rec_changed, None, agy_usage=make_snap(gem_w=97.5, cld_w=97.5), now=now[0],
                              pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [])
        self.assertEqual(res_prot2['holds']['agy-gemini']['code'], 'unrecorded_hold')
        self.assertEqual(res_prot2['holds']['agy-claude']['code'], 'config_changed')
        self.assertIn('antigravity', pod_state['paused'])

        # 7) Retry and crash recovery for legacy drain unpause at 2.5% (below >5% hysteresis).
        pod_calls.clear()
        pod_state['drained'].clear()
        rec_retry: dict = {}
        seed_legacy_drain(rec_retry, 'agy-gemini')
        modes.append('fail')
        res_fail = qh.upkeep(admin, rec_retry, None, agy_usage=make_snap(gem_w=97.5, cld_w=20.0), now=now[0],
                             pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertFalse(res_fail['actions'][0]['ok'])
        self.assertEqual(rec_retry['paused_providers']['agy-gemini']['status'], 'active')
        self.assertIn('agy-gemini', pod_state['drained'])

        modes.append('crash_after_write')
        with self.assertRaises(RuntimeError):
            qh.upkeep(admin, rec_retry, None, agy_usage=make_snap(gem_w=97.5, cld_w=20.0), now=now[0] + 60.0,
                      pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertNotIn('agy-gemini', pod_state['drained'])
        self.assertEqual(rec_retry['paused_providers']['agy-gemini']['pending_action'], 'unpause')

        calls_before_confirm = len(pod_calls)
        res_confirm = qh.upkeep(admin, rec_retry, None, agy_usage=make_snap(gem_w=97.5, cld_w=20.0), now=now[0] + 120.0,
                                pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(len(pod_calls), calls_before_confirm)
        self.assertEqual(res_confirm['holds']['agy-gemini']['code'], 'unpause_confirmed')
        self.assertEqual(rec_retry['paused_providers'], {})

        # Legacy pauses migrate on fresh positive quota. A weekly hold transitions
        # directly to a timed session hold when only the session is empty.
        pod_calls.clear()
        records.clear()
        for pool, reason, window in (
            ('agy-gemini', qh.AGY_PAUSE_REASON, 'weekly'),
            ('agy-claude', qh.AGY_SESSION_PAUSE_REASON, 'session'),
        ):
            hold = {'agent': pool, 'owner': qh.AGY_HOLD_OWNER, 'reason': reason, 'until': None, 'ttl': None}
            pod_state['paused'][pool] = dict(hold)
            records.setdefault('paused_providers', {})[pool] = {
                'episode': 'legacy-' + pool, 'pool': pool, 'stage': 'paused', 'window': window,
                'owner': qh.AGY_HOLD_OWNER, 'trigger': 'auto', 'reason': reason,
                'resets_at': w_reset if window == 'weekly' else None,
                'status': 'active', 'hold_verified': True, 'hold': dict(hold),
            }
        legacy_recovery = make_snap(gem_w=99.999, cld_w=50.0, gem_5h=100.0, cld_5h=99.999)
        pod_state['paused']['agy-claude']['owner'] = None
        qh.upkeep(admin, records, agy_usage=legacy_recovery, now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls, [('pause', 'agy-gemini', 'ce-quota', 'agy 5-hour window empty', 1800)])
        self.assertIsNone(pod_state['paused']['agy-claude']['owner'])
        self.assertTrue(records['paused_providers']['agy-gemini']['empty_only'])

        pod_state['paused']['agy-claude']['owner'] = qh.AGY_HOLD_OWNER
        qh.upkeep(admin, records, agy_usage=legacy_recovery, now=now[0],
                  pod_config_reader=read_cfg, agy_hold_runner=hold_runner)
        self.assertEqual(pod_calls[-1], ('unpause', 'agy-claude', 'ce-quota', None, None))
        self.assertNotIn('agy-claude', records['paused_providers'])
        self.assertIn('antigravity', pod_state['paused'])


class AgyRefusalTests(unittest.TestCase):
    """#1339: the provider refused a pool that still read 3%. Its own error log says so, with the reset time."""

    # The two error lines of Dec 24, 10:50 China time, as Antigravity wrote them.
    WORDS = {'agy-claude': 'Third-party quota reached. Please switch to Gemini models or upgrade your subscription to '
                           'increase your limits.',
             'agy-gemini': 'Individual quota reached. Please upgrade your subscription to increase your limits.'}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = pathlib.Path(tmp.name) / 'log'
        self.logs.mkdir()
        self.refused = dt.datetime(2026, 12, 23, 21, 50, 0).astimezone().timestamp()
        self.weekly = self.refused + 72 * 3600 + 58 * 60 + 28
        self.now = self.refused + 60
        self.state, self.paused, self.calls = {}, {}, []
        self.used = {'agy-claude': 97.0, 'agy-gemini': 40.0}

    def line(self, pool='agy-claude', *, at=None, resets='72h58m28s', lead='agent executor error: '):
        text = f'{self.WORDS[pool]} Resets in {resets}.'
        stamp = dt.datetime.fromtimestamp(self.refused if at is None else at).strftime('%m%d %H:%M:%S')
        return (f'E{stamp}.522233    3117 errorreport.go:271] {lead}generating and executing: transport error '
                f'(ResourceExhausted, HTTP 429): {text}: RESOURCE_EXHAUSTED (code 429): {text}\n')

    def write(self, text, name='cli-20261223_214828.log', *, mode='a', at=None):
        path = self.logs / name
        with path.open(mode) as stream:
            stream.write(text)
        os.utime(path, (at or self.now, at or self.now))
        return path

    def upkeep(self, *, now=None, reading=True, logs=None):
        now = self.now if now is None else now
        pools = {pool: {'available': True, 'stale': False, 'state': 'ok', 'updated_at': now - 5, 'source': 'agy-usage',
                        'weekly': {'used_percent': used, 'resets_at': self.weekly if pool == 'agy-claude' else self.weekly - 1326},
                        'session': {'used_percent': 52.0, 'resets_at': now + 7200}}
                 for pool, used in self.used.items()} if reading else {}

        def hold(action, pool, *, owner, reason=None, ttl=None):
            self.calls.append((action, pool))
            if action == 'pause':
                self.paused[pool] = {'agent': pool, 'owner': owner, 'reason': reason, 'until': None, 'ttl': ttl}
            else:
                self.paused.pop(pool)
            return {'ok': True, 'rc': 0, 'stdout': '', 'stderr': ''}

        def config():
            return {'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok', 'paused_agents': list(self.paused),
                    'soft_drained_agents': [], **({'paused_meta': dict(self.paused)} if self.paused else {})}
        return qh.upkeep(None, self.state, None, now=now, agy_usage={'ok': True, 'pools': pools},
                         agy_hold_runner=hold, pod_config_reader=config, agy_log_dir=self.logs if logs is None else logs)

    def test_the_refusal_of_dec_24_pauses_exactly_that_pool_until_the_weekly_reset(self):
        self.upkeep()
        self.assertEqual(self.calls, [], 'a pool at 3% still runs')
        self.write(self.line() + self.line(lead=''))
        result = self.upkeep()
        self.assertEqual(self.calls, [('pause', 'agy-claude')])
        self.assertEqual(self.state['paused_providers']['agy-claude']['resets_at'], self.weekly)
        self.assertEqual(result['agy_log'], {'status': 'ok'})
        # A later reading of 3%, a missing reading and an unreadable log lift nothing.
        self.upkeep(now=self.now + 600)
        self.upkeep(now=self.now + 1200, reading=False)
        self.upkeep(now=self.now + 1800, logs=self.logs / 'gone')
        self.assertEqual(self.calls, [('pause', 'agy-claude')])
        self.weekly += 7 * 86400
        self.used['agy-claude'] = 0.0
        self.upkeep(now=self.weekly - 7 * 86400 + 60)
        self.assertEqual(self.calls, [('pause', 'agy-claude'), ('unpause', 'agy-claude')])
        self.assertEqual(self.state['agy_refusals']['rows'], [])

    def test_the_gemini_wording_pauses_the_gemini_pool(self):
        self.write(self.line('agy-gemini', resets='72h36m22s'))
        self.upkeep()
        self.assertEqual(self.calls, [('pause', 'agy-gemini')])

    def test_a_refusal_waits_for_the_first_reading_that_names_the_weekly_reset(self):
        self.write(self.line())
        self.upkeep(reading=False)
        self.assertEqual(self.calls, [])
        self.upkeep(now=self.now + 600)
        self.assertEqual(self.calls, [('pause', 'agy-claude')])

    def test_a_short_limit_or_the_five_hour_window_pauses_nothing(self):
        for resets in ('38s', '12m5s', '2h0m0s', '72h50m0s', '73h5m0s'):
            self.write(self.line(resets=resets))
        self.write(self.line().replace(' Resets in 72h58m28s.', ''))
        self.write(self.line(at=self.refused - 7 * 86400), name='cli-old.log')
        self.upkeep()
        self.assertEqual(self.calls, [])

    def test_quoted_text_pauses_nothing(self):
        line = self.line()
        for quoted in ('I1223 21:50:01.000000    3117 server.go:12] tool output: ' + line, '> ' + line, '    ' + line,
                       'The provider said: ' + self.WORDS['agy-claude'] + ' Resets in 72h58m28s.\n',
                       line.replace('errorreport.go', 'conversation.go'), line.replace('E1223', 'I1223')):
            self.write(quoted)
        self.write(line, name='review.md')
        self.write(line, name='notes.log')
        (self.logs / 'cli-link.log').symlink_to(self.write(line, name='elsewhere.txt'))
        self.upkeep()
        self.assertEqual(self.calls, [])

    def test_a_hold_that_someone_else_set_is_neither_shortened_nor_lifted(self):
        held = {'agent': 'agy-claude', 'owner': 'director', 'reason': 'used up', 'until': '2026-12-27T03:49:00Z', 'ttl': None}
        self.paused['agy-claude'] = dict(held)
        self.write(self.line())
        for later in (0, 600, 86400):
            self.upkeep(now=self.now + later)
        self.assertEqual((self.calls, self.paused['agy-claude']), ([], held))

    def test_only_the_new_part_of_a_changed_log_is_read(self):
        path = self.write('x' * 100 + '\n')
        half = self.line()
        with patch.object(qh.os, 'pread', wraps=os.pread) as read:
            self.upkeep()
            self.assertEqual(read.call_count, 1)
            self.upkeep(now=self.now + 60)
            self.assertEqual(read.call_count, 1, 'an unchanged log is not read again')
            self.write(half[:90], at=self.now + 90)
            self.upkeep(now=self.now + 120)
            self.assertEqual((read.call_args.args[2], self.calls), (101, []))
            self.write(half[90:], at=self.now + 150)
            self.upkeep(now=self.now + 180)
            self.assertEqual((read.call_args.args[2], self.calls), (101, [('pause', 'agy-claude')]))
            self.write('new run\n', mode='w', at=self.now + 210)
            self.upkeep(now=self.now + 240)
            self.assertEqual(read.call_args.args[2], 0, 'a shorter file starts again')
            old = self.write(half, name='cli-20261201_000000.log', at=self.now - 3 * 86400)
            count = read.call_count
            self.upkeep(now=self.now + 300)
            self.assertEqual(read.call_count, count, 'an old log is not read')
        self.assertTrue(path.exists() and old.exists())

    def test_a_damaged_saved_state_or_a_vanished_log_never_stops_the_quota_step(self):
        """#1339 review a1.1, a1.3, a1.4."""
        self.write(self.line())
        good = {'pool': 'agy-claude', 'at': self.refused, 'resets_at': self.weekly}
        for saved in ('text', {'files': 'text', 'rows': 7, 'unknown_at': 'soon'},
                      {'files': {'cli-20261223_214828.log': None}, 'rows': [None, {}, {**good, 'resets_at': 'x'}, {**good, 'pool': []}]},
                      {'files': {'cli-20261223_214828.log': -5}, 'rows': [good], 'unknown_at': []}):
            with self.subTest(saved=saved):
                self.state, self.paused, self.calls = {'agy_refusals': saved}, {}, []
                self.assertEqual(self.upkeep()['agy_log'], {'status': 'ok'})
                self.assertEqual((self.calls, self.state['agy_refusals']['rows']), ([('pause', 'agy-claude')], [good]))
        self.state, self.paused, self.calls = {}, {}, []
        self.write('gone\n', name='cli-gone.log')
        real = os.open

        def opened(error):
            def fake(path, *args, **kwargs):
                if str(path).endswith('cli-gone.log'):
                    raise error
                return real(path, *args, **kwargs)
            return patch.object(qh.os, 'open', side_effect=fake)
        with opened(FileNotFoundError(2, 'gone')):
            self.assertEqual(self.upkeep()['agy_log'], {'status': 'ok'})
        self.assertEqual(self.calls, [('pause', 'agy-claude')])
        with opened(PermissionError(13, 'no')):
            self.assertEqual(self.upkeep()['agy_log'], {'status': 'unreadable'})
        self.assertEqual(self.state['agy_refusals']['rows'], [good], 'what was known stays')

    def test_an_odd_long_line_is_searched_quickly(self):
        odd = b'E1223 21:50:00.5 1 ' + b'errorreport.go:271] ' * 50000 + b'\n'
        started = time.monotonic()
        self.assertEqual(qh._agy_log_refusals(odd, self.now), ([], False))
        self.assertLess(time.monotonic() - started, 5)

    def test_watch_says_when_the_log_cannot_be_read_or_understood_without_quoting_it(self):
        self.assertEqual(self.upkeep(logs=self.logs / 'gone')['agy_log'], {'status': 'missing'})
        with patch.object(qh.os, 'scandir', side_effect=PermissionError(13, 'secret path')):
            self.assertEqual(self.upkeep()['agy_log'], {'status': 'unreadable'})
        self.write('E1223 21:50:00.522233    3117 errorreport.go:271] HTTP 429: Third-party quota reached, wait 3 days\n')
        self.assertEqual(self.upkeep()['agy_log'], {'status': 'unknown_wording'})
        self.assertEqual(self.upkeep(now=self.now + 86400)['agy_log'], {'status': 'unknown_wording'})
        self.assertEqual(self.upkeep(now=self.now + 8 * 86400)['agy_log'], {'status': 'ok'})
        self.assertNotIn('quota reached', json.dumps(self.state))
        self.assertEqual(self.calls, [])


class DirectorStateCardTests(unittest.TestCase):
    def test_director_wake_lists_only_own_unresolved_lead_asks(self):
        binding = {'run': 'run_lead', 'director_run': 'run_director', 'director_terminal': 'term_director'}
        event = {'hook_event_name': 'UserPromptSubmit',
                 'prompt': 'You have 1 orchestration message. Run `orca orchestration check --run run_director '
                           '--terminal term_director`.'}
        row = {'director': True, 'sent': 100, 'state': 'open'}
        rows = [dict(row, id='msg_open'), dict(row, id='msg_held', state='held'),
                dict(row, id='msg_answered', state='answered'), dict(row, id='msg_seat', director=False)]
        with (patch('om_lead_mail._binding', return_value=binding),
              patch('om_lead_asks.read', return_value=rows) as read):
            output = io.StringIO()
            director_card.hook_main(['mail-wake'], stdin=io.StringIO(json.dumps(event)), stdout=output,
                                    environ={'ORCA_TERMINAL_HANDLE': 'term_director'})
        read.assert_called_once_with('run_lead', 'run_director')
        context = json.loads(output.getvalue())['hookSpecificOutput']['additionalContext']
        self.assertIn('Your ask open', context)
        self.assertIn('msg_open', context)
        self.assertIn('msg_held', context)
        self.assertNotIn('msg_answered', context)
        self.assertNotIn('msg_seat', context)

    def test_state_card_cap_permissions_and_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'director-state-card.md'
            card = director_card.render_card(
                authorizations=['WP-3.1 approved by j3w1'],
                decisions=['Keep pod/v2 flat profiles'],
                open_asks=['None'],
                pending_rules=['quota-handoff'],
            )
            self.assertLessEqual(len(card.encode('utf-8')), director_card.MAX_BYTES)
            written = director_card.write_card(card, path)
            self.assertTrue(written['ok'])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(director_card.read_card(path), card.strip())

            # Reject > 2 KB.
            with self.assertRaises(ValueError):
                director_card.write_card('x' * (director_card.MAX_BYTES + 1), path)

            # PreCompact emits summary instructions; SessionStart injects structured context.
            env = {director_card.CARD_ENV: str(path)}
            out_pre = io.StringIO()
            sources = {
                'authorizations': director_card.bounded_items(['WP-3.1 approved by j3w1']),
                'decisions': director_card.bounded_items(['Keep pod/v2 flat profiles']),
            }
            with patch.object(director_card, '_read_sources', return_value=sources):
                self.assertEqual(director_card.hook_main(['pre-compact'], stdin=io.StringIO('{}'),
                                                         stdout=out_pre, environ=env), 0)
            self.assertTrue(out_pre.getvalue().startswith('Preserve this Director state card verbatim across compaction:'))
            self.assertIn('WP-3.1 approved by j3w1', out_pre.getvalue())

            out_start = io.StringIO()
            self.assertEqual(director_card.hook_main(['session-start'], stdin=io.StringIO('{"source":"compact"}'),
                                                     stdout=out_start, environ=env), 0)
            start_doc = json.loads(out_start.getvalue())
            self.assertEqual(start_doc['hookSpecificOutput']['hookEventName'], 'SessionStart')
            self.assertIn('Keep pod/v2 flat profiles', start_doc['hookSpecificOutput']['additionalContext'])

            # Clear event stays silent.
            out_clear = io.StringIO()
            self.assertEqual(director_card.hook_main(['session-start'], stdin=io.StringIO('{"source":"clear"}'),
                                                     stdout=out_clear, environ=env), 0)
            self.assertEqual(out_clear.getvalue(), '')

    def test_rebuild_priority_partial_sources_and_utf8_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'card.md'
            env = {director_card.CARD_ENV: str(path)}
            sources = {
                'open_cards': director_card.bounded_items(['Open first']),
                'recent_words': director_card.bounded_items(['中文' * 130 + str(i) for i in range(14)]),
                'authorizations': director_card.bounded_items(['Active approval']),
                'open_asks': director_card.bounded_items(['Lower priority ask']),
            }
            with patch.object(director_card, '_read_sources', return_value=sources):
                director_card.rebuild_card(environ=env)
            content = path.read_text()
            self.assertLessEqual(len(path.read_bytes()), director_card.MAX_BYTES)
            self.assertIn('Open first', content)
            self.assertIn('中文', content)
            self.assertIn('…', content)
            self.assertIn('## Recorded decisions\n- (source unavailable)', content)
            self.assertNotIn('Lower priority', content)
            included = content.count('- 中文')
            self.assertEqual(content.splitlines()[-1],
                             f'{16 - included} dropped. Full records: {director_card.FULL_RECORDS}.')

    def _message(self, env, session, *, binding='term_director', prompt='hello', **event):
        out = io.StringIO()
        with patch('om_lead_mail._binding', return_value=binding and {
                'run': 'run_lead', 'director_run': 'run_director', 'director_terminal': binding}):
            director_card.hook_main(['mail-wake'], stdout=out, environ=env, stdin=io.StringIO(json.dumps(
                {'hook_event_name': 'UserPromptSubmit', 'session_id': session, 'prompt': prompt, **event})))
        return json.loads(out.getvalue())['hookSpecificOutput']['additionalContext'] if out.getvalue() else ''

    def test_first_message_gives_the_card_once_to_the_proven_director_tab_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {director_card.CARD_ENV: str(pathlib.Path(tmp) / 'card.md'), 'ORCA_TERMINAL_HANDLE': 'term_director'}
            sources = {'open_cards': director_card.bounded_items(['Current open card'])}
            wake = ('You have 1 orchestration message. Run `orca orchestration check --run run_director '
                    '--terminal term_director`.')
            asks = [{'director': True, 'sent': 100, 'state': 'open', 'id': 'msg_open'}]
            with (patch.object(director_card, '_read_sources', return_value=sources) as read,
                  patch('om_lead_asks.read', return_value=asks)):
                # Another tab, a role record that is not written yet, a subagent and j3w1's own session get nothing.
                self.assertEqual(self._message(env, 's1', binding='term_other'), '')
                self.assertEqual(self._message(env, 's1', binding=None), '')
                self.assertEqual(self._message(env, 's1', agent_id='a1'), '')
                self.assertEqual(self._message({**env, 'OM_OWNER_SESSION': '1'}, 's1'), '')
                read.assert_not_called()
                self.assertIn('Current open card', self._message(env, 's1'))
                self.assertEqual(self._message(env, 's1'), '')
                # A wake that is the first message carries the card and the open asks in one reply.
                both = self._message(env, 's2', prompt=wake)
                self.assertIn('Current open card', both)
                self.assertIn('msg_open', both)
                self.assertNotIn('Current open card', self._message(env, 's2', prompt=wake))
                # A resume gives the card itself.
                director_card.hook_main(['session-start'], stdout=io.StringIO(), environ=env,
                                        stdin=io.StringIO('{"source":"resume","session_id":"s3"}'))
                self.assertEqual(self._message(env, 's3'), '')
            # Without an answer from the owner service the last good card stays, and a wake is never lost.
            old = time.time() - director_card.REFRESH_SECONDS - 1
            os.utime(env[director_card.CARD_ENV], (old, old))
            with patch('om_telegram_relay.exchange', side_effect=TimeoutError):
                self.assertIn('Current open card', self._message(env, 's4'))
            with (patch.object(director_card, '_first_card', side_effect=KeyError('count')),
                  patch('om_lead_asks.read', return_value=asks)):
                self.assertIn('msg_open', self._message(env, 's5', prompt=wake))

    def test_compact_session_refreshes_only_a_stale_or_missing_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'card.md'
            env = {director_card.CARD_ENV: str(path)}
            event = '{"source":"compact"}'
            sources = {'open_cards': director_card.bounded_items(['Current open card'])}
            with patch.object(director_card, '_read_sources', return_value=sources) as read:
                output = io.StringIO()
                director_card.hook_main(['session-start'], stdin=io.StringIO(event), stdout=output, environ=env)
                self.assertIn('Current open card', json.loads(output.getvalue())['hookSpecificOutput']['additionalContext'])
                read.assert_called_once()
                director_card.hook_main(['session-start'], stdin=io.StringIO(event), stdout=io.StringIO(), environ=env)
                read.assert_called_once()
                old = path.stat().st_mtime - director_card.REFRESH_SECONDS - 1
                os.utime(path, (old, old))
                director_card.hook_main(['session-start'], stdin=io.StringIO(event), stdout=io.StringIO(), environ=env)
                self.assertEqual(read.call_count, 2)

    def test_secret_rebuild_refuses_even_when_literal_would_be_clipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'card.md'
            env = {director_card.CARD_ENV: str(path)}
            original = director_card.render_card(decisions=['Safe prior answer'])
            director_card.write_card(original, path)
            # Split the synthetic literal in the fixture source so the tree scan sees no credential.
            secret = 'ghp_' + 'Ab1234567890' * 3
            with self.assertRaisesRegex(ValueError, 'secret literal'):
                director_card.bounded_items(['x' * 300 + ' ' + secret])
            sources = {'recent_words': {'items': [secret], 'count': 1}}
            with patch.object(director_card, '_read_sources', return_value=sources):
                with self.assertRaisesRegex(ValueError, 'secret literal'):
                    director_card.rebuild_card(environ=env)
            self.assertEqual(path.read_text(), original)

    def test_state_card_points_to_existing_owner_rule_homes(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed = pathlib.Path(tmp)
            self.assertEqual(director_card._rule_homes(installed),
                             {'items': [], 'count': 0, 'partial': True})
            for _, relative, _ in director_card.RULE_HOMES:
                source = ROOT / ('kit' if relative.startswith('templates/') else '') / relative
                target = installed / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
            shown = director_card._rule_homes(installed)
            self.assertFalse(shown['partial'])
            self.assertEqual(shown['count'], len(director_card.RULE_HOMES))
            self.assertTrue(any('MODEL-STRATEGY.md#rule-home-map' in item for item in shown['items']))

    def test_state_card_preserves_multiline_owner_words_through_item_clipping(self):
        words = 'Keep the exact first line.\n  Keep  the two spaces.\n' + '字' * 90
        source = director_card.bounded_items([words])
        clipped = source['items'][0]
        self.assertLessEqual(len(clipped.encode()), director_card.MAX_ITEM_BYTES)
        self.assertTrue(clipped.endswith('…'))
        self.assertTrue(words.startswith(clipped[:-1]))
        card = director_card.render_card(recent_words=source['items'])
        self.assertIn(clipped, card)

    def test_director_projection_wires_precompact_and_sessionstart_hooks(self):
        row = {'role': 'director', 'project': 'os',
               'requested_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'},
               'title': 'Director', 'status_nonce': 'a' * 32,
               'requested_provider_session': 'a2c3e3d0-4ff1-4a30-9782-3a3c7e4af958'}
        proj = roles.provider_launch_projection(row)
        hooks = proj['settings'].get('hooks') or {}
        self.assertIn('PreCompact', hooks)
        self.assertIn('SessionStart', hooks)
        self.assertIn('om-director-card-hook', hooks['PreCompact'][0]['hooks'][0]['command'])
        self.assertIn('om-director-card-hook', hooks['SessionStart'][0]['hooks'][0]['command'])


class CoordinatorQuotaUnprivilegedTests(unittest.TestCase):
    def _now(self):
        return 1796530000.0

    def _holds(self, *, paused=(), drained=(), ok=True, code=None):
        return {
            'ok': ok,
            'code': code,
            'path': '/home/j3w1/.config/pod/config.yaml',
            'paused_agents': list(paused),
            'soft_drained_agents': list(drained),
            'paused_meta': {},
            'soft_drained_meta': {},
        }

    def _snap(self, *, now=None, codex_used=20, codex_extra=None, codex_ok=True,
              agy_gemini_used=10, agy_gemini_5h_used=10, agy_ok=True,
              claude_used=40, claude_ok=True):
        import om_orca_quota as oq

        ts = self._now() if now is None else now
        ms = int(ts * 1000)
        reset_week = int((ts + 86400 * 3) * 1000)
        reset_5h = int((ts + 3600 * 2) * 1000)
        rate_limits = {}
        if codex_ok:
            codex_raw = {
                'status': 'ok',
                'updatedAt': ms,
                'weekly': {'usedPercent': codex_used, 'windowMinutes': 10080, 'resetsAt': reset_week},
            }
            if codex_extra is not None:
                codex_raw['extraUsage'] = codex_extra
            rate_limits['codex'] = codex_raw
        else:
            rate_limits['codex'] = {'status': 'error', 'updatedAt': ms}
        if claude_ok:
            rate_limits['claude'] = {
                'status': 'ok',
                'updatedAt': ms,
                'weekly': {'usedPercent': claude_used, 'windowMinutes': 10080, 'resetsAt': reset_week},
            }
        else:
            rate_limits['claude'] = {'status': 'error', 'updatedAt': ms}
        if agy_ok:
            rate_limits['antigravity'] = {
                'status': 'ok',
                'updatedAt': ms,
                'buckets': [
                    {'group': 'Gemini Models', 'usedPercent': agy_gemini_used, 'windowMinutes': 10080, 'resetsAt': reset_week},
                    {'group': 'Gemini Models', 'usedPercent': agy_gemini_5h_used, 'windowMinutes': 300, 'resetsAt': reset_5h},
                ],
            }
        else:
            rate_limits['antigravity'] = {'status': 'error', 'updatedAt': ms}
        return oq.parse_rate_limits({'ok': True, 'result': {'rateLimits': rate_limits}}, now=ts)

    def test_local_orca_account_list_and_agy_usage_sanitize_env_and_handle_errors(self):
        import om_orca_quota as oq

        seen = []

        def fake_run(argv, **kwargs):
            seen.append((list(argv), dict(kwargs.get('env') or {}), kwargs.get('timeout')))
            if argv[0] == 'orca-ide':
                return subprocess.CompletedProcess(argv, 0, b'{"ok":true,"result":{"rateLimits":{}}}', b'')
            return subprocess.CompletedProcess(argv, 0, b'{"command":{"data":{"groups":[]}}}', b'')

        with patch.dict(os.environ, {
            'ORCA_ENVIRONMENT': 'remote',
            'ORCA_PAIRING_CODE': 'pair-secret',
            'ORCA_REMOTE_PAIRING': '1',
        }, clear=False), patch.object(oq.subprocess, 'run', side_effect=fake_run):
            orca_res = oq.local_orca_account_list(timeout=7.5)
            agy_res = oq.local_agy_usage(timeout=6.5)

        self.assertTrue(orca_res['ok'])
        self.assertIn('command', agy_res)
        self.assertEqual(seen[0][0], ['orca-ide', 'account', 'list', '--json'])
        self.assertNotIn('--environment', seen[0][0])
        for env_key in ('ORCA_ENVIRONMENT', 'ORCA_PAIRING_CODE', 'ORCA_REMOTE_PAIRING'):
            self.assertNotIn(env_key, seen[0][1])
            self.assertNotIn(env_key, seen[1][1])
        self.assertEqual(seen[1][0][1:], ['usage', '--json'])
        self.assertEqual(seen[1][1].get('AGY_CLI_DISABLE_AUTO_UPDATE'), 'true')

        # Bounded failure modes: timeout, OSError, oversize, bad JSON, non-zero exit.
        with patch.object(oq.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['orca-ide'], 1)):
            self.assertEqual(oq.local_orca_account_list(timeout=1.0), {'ok': False, 'code': 'timeout'})
            self.assertEqual(oq.local_agy_usage(timeout=1.0), {'ok': False, 'code': 'timeout'})
        with patch.object(oq.subprocess, 'run', side_effect=OSError('missing')):
            self.assertEqual(oq.local_orca_account_list(timeout=1.0), {'ok': False, 'code': 'read_failed'})
            self.assertEqual(oq.local_agy_usage(timeout=1.0), {'ok': False, 'code': 'read_failed'})
        oversize = b'{' + b' ' * (oq.LOCAL_OUTPUT_MAX_BYTES + 16) + b'}'
        with patch.object(oq.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, oversize, b'')):
            self.assertEqual(oq.local_orca_account_list(timeout=1.0), {'ok': False, 'code': 'bad_response'})
            self.assertEqual(oq.local_agy_usage(timeout=1.0), {'ok': False, 'code': 'bad_response'})
        with patch.object(oq.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, b'not-json', b'')):
            self.assertEqual(oq.local_orca_account_list(timeout=1.0), {'ok': False, 'code': 'orca_error'})
            self.assertEqual(oq.local_agy_usage(timeout=1.0), {'ok': False, 'code': 'agy_error'})

    def test_codex_known_zero_credits_and_fail_safe_unreadable_quota_policies(self):
        ts = self._now()

        # Advisory: known zero credit balance with enabled=None must classify as 'exhausted'.
        self.assertEqual(qh._codex_credits_state({'extra_usage': {'enabled': None, 'balance': 0}}), 'exhausted')
        self.assertEqual(qh._codex_credits_state({'extra_usage': {'enabled': None, 'balance': 0.0}}), 'exhausted')
        self.assertEqual(qh._codex_credits_state({'extra_usage': {'enabled': None, 'balance': 50.0}}), 'unknown')
        self.assertEqual(qh._codex_credits_state({'extra_usage': {'enabled': True, 'balance': 50.0}}), 'available')
        self.assertEqual(qh._codex_credits_state({'extra_usage': {'enabled': True, 'unlimited': True}}), 'available')
        self.assertEqual(qh._codex_credits_state({'extra_usage': {'enabled': False, 'balance': 99.0}}), 'exhausted')

        snap_zero_none = self._snap(now=ts, codex_used=100, codex_extra={'enabled': None, 'balance': 0})
        res_zero = qh.select_coordinator_route(
            holds=self._holds(paused=('agy-gemini',)), quota_snapshot=snap_zero_none, now=ts,
        )
        self.assertTrue(res_zero['ok'])
        self.assertEqual(res_zero['selected']['agent'], 'claude')
        self.assertIn('codex_quota_and_credits_exhausted', res_zero['skips'][1]['reasons'])

        # Codex 0% with absent extraUsage fails safe to Opus when Neon is paused (never assumes infinite credits).
        snap_no_extra = self._snap(now=ts, codex_used=100, codex_extra=None)
        res_no_extra = qh.select_coordinator_route(
            holds=self._holds(paused=('agy-gemini',)), quota_snapshot=snap_no_extra, now=ts,
        )
        self.assertTrue(res_no_extra['ok'])
        self.assertEqual(res_no_extra['selected']['agent'], 'claude')
        self.assertIn('codex_credits_unverified', res_no_extra['skips'][1]['reasons'])

        # Codex 0% WITH positive credits stays on step 2 Sol med when Neon is paused.
        snap_pos_credits = self._snap(now=ts, codex_used=100, codex_extra={'enabled': True, 'balance': 250.0})
        res_pos = qh.select_coordinator_route(
            holds=self._holds(paused=('agy-gemini',)), quota_snapshot=snap_pos_credits, now=ts,
        )
        self.assertTrue(res_pos['ok'])
        self.assertEqual(res_pos['selected']['agent'], 'codex')

        # Unreadable quota snapshot fails closed (never treated as healthy).
        for bad_snap in (None, {'ok': False, 'code': 'orca_error', 'providers': {}, 'pools': {}}):
            res_bad = qh.select_coordinator_route(holds=self._holds(), quota_snapshot=bad_snap, now=ts)
            self.assertFalse(res_bad['ok'])
            self.assertEqual(res_bad['code'], 'coordinator_quota_unreadable')

        # An unreadable Claude quota holds only Claude's own step, like any other provider.
        snap_no_claude = self._snap(now=ts, claude_ok=False)
        res_nc = qh.select_coordinator_route(holds=self._holds(), quota_snapshot=snap_no_claude, now=ts)
        self.assertEqual(res_nc['selected']['agent'], 'antigravity')
        snap_dual_out = self._snap(now=ts, agy_gemini_used=100, claude_ok=False)
        res_nc = qh.select_coordinator_route(holds=self._holds(paused=('codex',)), quota_snapshot=snap_dual_out, now=ts)
        self.assertEqual((res_nc['ok'], res_nc['code']), (False, 'coordinator_no_eligible_route'))
        self.assertEqual(res_nc['skips'][2]['reasons'], ['claude_quota_unreadable'])

        # A local Claude reading stands in for the missing Orca claude-max pool, never for the whole snapshot.
        for used, eligible in ((88.0, True), (99.0, True), (100.0, False)):
            claude_reading = {'state': 'observed', 'received_at': ts,
                              'windows': {'seven_day': {'used_percentage': used, 'resets_at': ts + 86400}}}
            res_blind = qh.select_coordinator_route(
                holds=self._holds(), quota_snapshot={'ok': False, 'code': 'orca_error'},
                claude_reading=claude_reading, now=ts,
            )
            self.assertEqual(res_blind['code'], 'coordinator_quota_unreadable')
            res_low = qh.select_coordinator_route(
                holds=self._holds(paused=('codex',)), quota_snapshot=snap_dual_out,
                claude_reading=claude_reading, now=ts,
            )
            self.assertEqual(res_low['ok'], eligible)
            if not eligible:
                self.assertEqual(res_low['skips'][2]['reasons'], ['claude_quota_exhausted'])

        # Unreadable agy-gemini pool is skipped (not treated as healthy), falling back to Opus.
        snap_no_agy = self._snap(now=ts, agy_ok=False, claude_used=50)
        res_no_agy = qh.select_coordinator_route(
            holds=self._holds(paused=('codex',)), quota_snapshot=snap_no_agy, now=ts,
        )
        self.assertTrue(res_no_agy['ok'])
        self.assertEqual(res_no_agy['selected']['agent'], 'claude')
        self.assertIn('agy_gemini_quota_unreadable', res_no_agy['skips'][0]['reasons'])


class TestQuotaResetOverlayExpiry(unittest.TestCase):
    """#751: confirmed weekly quota resets end matching Pod reset:POOL overlays once via overlay_end_runner."""

    @staticmethod
    def _iso_utc(ts: float) -> str:
        return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    @staticmethod
    def _fake_pod_overlays(overlays: list[dict]):
        """Simulate Pod's shipped `pod models overlay end --when reset:POOL --at ISO --source ID --json`."""
        from om_admin_fam_pod import Native

        argv_calls: list[list[str]] = []
        hook_calls: list[tuple[str, float, str]] = []
        native = Native('os')

        def subproc_runner(argv):
            argv_calls.append(list(argv))
            assert argv[1:4] == ['models', 'overlay', 'end'], argv
            assert '--words' not in argv, argv
            when = argv[argv.index('--when') + 1]
            at_iso = argv[argv.index('--at') + 1]
            source = argv[argv.index('--source') + 1]
            assert '--json' in argv, argv
            assert '.' not in at_iso and at_iso.endswith('Z'), at_iso
            at_dt = dt.datetime.fromisoformat(at_iso.replace('Z', '+00:00'))
            ended = []
            for ov in overlays:
                ov_dt = dt.datetime.fromisoformat(ov['set_at'].replace('Z', '+00:00'))
                if ov['active'] and ov['until'] == when and ov_dt < at_dt:
                    ov['active'] = False
                    ov['ended_source'] = source
                    ov['ended_at'] = at_iso
                    ended.append(ov['name'])
            return 0, json.dumps({'ok': True, 'ended': ended}).encode(), b''

        def overlay_runner(pool, *, observed_at, source):
            hook_calls.append((pool, observed_at, source))
            with patch.object(native, '_run_unit',
                              side_effect=lambda argv, *args, **kwargs: subproc_runner(['pod', *argv[5:]])):
                return native.pod_overlay_end(pool, observed_at=observed_at, source=source)

        return overlay_runner, hook_calls, argv_calls

    @staticmethod
    def _make_agy_pod_env():
        def read_cfg():
            return {
                'path': str(qh.POD_CONFIG_DEFAULT),
                'status': 'ok',
                'paused_agents': [],
                'soft_drained_agents': [],
            }

        def hold_runner(action, pool, *, owner, reason=None, ttl=None):
            return {'ok': True, 'rc': 0, 'stdout': 'Saved', 'stderr': ''}

        return read_cfg, hold_runner

    def test_confirmed_weekly_reset_ends_matching_pool_overlay_once_and_replay_is_noop(self):
        boundary = 1_790_000_600.0
        new_boundary = boundary + 7 * 86400.0
        t_obs = boundary + 30.75
        overlays = [
            {'name': 'ov-gem-before', 'until': 'reset:agy-gemini',
             'set_at': self._iso_utc(boundary - 600.0), 'active': True},
            {'name': 'ov-cld-other-pool', 'until': 'reset:agy-claude',
             'set_at': self._iso_utc(boundary - 600.0), 'active': True},
            {'name': 'ov-gem-after', 'until': 'reset:agy-gemini',
             'set_at': self._iso_utc(t_obs + 60.0), 'active': True},
        ]
        overlay_runner, hook_calls, pod_calls = self._fake_pod_overlays(overlays)
        read_cfg, hold_runner = self._make_agy_pod_env()
        records = {}

        def make_assess(gem_reset: float, cld_reset: float, observed_at: float) -> dict:
            return {
                'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                               'remaining_percent': 40.0, 'weekly_remaining_percent': 40.0,
                               'resets_at': gem_reset, 'window': 'weekly', 'source': 'orca', 'observed_at': observed_at},
                'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                               'remaining_percent': 80.0, 'weekly_remaining_percent': 80.0,
                               'resets_at': cld_reset, 'window': 'weekly', 'source': 'orca', 'observed_at': observed_at},
            }

        # Seed baseline window before reset boundary -> zero overlay calls.
        res_seed = qh.reconcile_paused_agents(
            None, records, make_assess(boundary, boundary + 86400.0, boundary - 300.0),
            paused_now=[], now=boundary - 300.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        self.assertEqual(pod_calls, [])
        self.assertEqual(res_seed['overlay_ends'], [])

        # Confirm agy-gemini weekly reset -> calls supplied overlay_end_runner once with fixed observed_at epoch and source.
        res_reset = qh.reconcile_paused_agents(
            None, records, make_assess(new_boundary, boundary + 86400.0, t_obs),
            paused_now=[], now=t_obs,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        expected_source = f'ce-quota-reset:agy-gemini:{int(boundary)}:{int(new_boundary)}'
        self.assertEqual(hook_calls, [('agy-gemini', t_obs, expected_source)])
        self.assertEqual(len(pod_calls), 1)
        self.assertEqual(
            pod_calls[0],
            ['pod', 'models', 'overlay', 'end', '--when', 'reset:agy-gemini',
             '--at', self._iso_utc(t_obs), '--source', expected_source, '--json'],
        )
        self.assertEqual(len(res_reset['overlay_ends']), 1)
        self.assertTrue(res_reset['overlay_ends'][0]['ok'])
        self.assertEqual(res_reset['overlay_ends'][0]['observed_at'], t_obs)
        self.assertEqual(res_reset['overlay_ends'][0]['source'], expected_source)
        self.assertFalse(overlays[0]['active'])
        self.assertEqual(overlays[0]['ended_source'], expected_source)
        self.assertTrue(overlays[1]['active'])
        self.assertTrue(overlays[2]['active'])

        # Replay the same post-reset reading -> zero additional hook calls, overlays unchanged.
        res_replay = qh.reconcile_paused_agents(
            None, records, make_assess(new_boundary, boundary + 86400.0, t_obs),
            paused_now=[], now=t_obs + 120.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        self.assertEqual(len(pod_calls), 1)
        self.assertEqual(res_replay['overlay_ends'], [])
        self.assertTrue(overlays[1]['active'])
        self.assertTrue(overlays[2]['active'])

    def test_transient_hook_failure_and_crash_recovery_preserve_reset_and_observed_at_epoch(self):
        boundary = 1_790_100_600.0
        new_boundary = boundary + 7 * 86400.0
        t_obs = boundary + 30.25
        t_later_overlay = t_obs + 120.0
        t_retry = t_obs + 300.0
        overlays = [
            {'name': 'ov-gem-before', 'until': 'reset:agy-gemini',
             'set_at': self._iso_utc(boundary - 600.0), 'active': True},
            {'name': 'ov-cld-other', 'until': 'reset:agy-claude',
             'set_at': self._iso_utc(boundary - 600.0), 'active': True},
        ]
        real_overlay_runner, _, _ = self._fake_pod_overlays(overlays)
        fail_first = [True]
        seen_calls = []

        def flaky_overlay_runner(pool, *, observed_at, source):
            seen_calls.append((pool, observed_at, source))
            if fail_first[0]:
                fail_first[0] = False
                return {'ok': False, 'rc': 1, 'stderr': 'transient lock contention'}
            return real_overlay_runner(pool, observed_at=observed_at, source=source)

        read_cfg, hold_runner = self._make_agy_pod_env()
        records = {}
        assess_before = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                           'remaining_percent': 30.0, 'weekly_remaining_percent': 30.0,
                           'resets_at': boundary, 'window': 'weekly', 'source': 'orca', 'observed_at': boundary - 60.0},
            'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                           'remaining_percent': 80.0, 'weekly_remaining_percent': 80.0,
                           'resets_at': boundary + 86400.0, 'window': 'weekly', 'source': 'orca'},
        }
        assess_after = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                           'remaining_percent': 95.0, 'weekly_remaining_percent': 95.0,
                           'resets_at': new_boundary, 'window': 'weekly', 'source': 'orca', 'observed_at': t_obs},
            'agy-claude': {'provider': 'antigravity', 'pool': 'agy-claude', 'stage': 'healthy',
                           'remaining_percent': 80.0, 'weekly_remaining_percent': 80.0,
                           'resets_at': boundary + 86400.0, 'window': 'weekly', 'source': 'orca'},
        }

        qh.reconcile_paused_agents(
            None, records, assess_before, paused_now=[], now=boundary - 60.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=flaky_overlay_runner,
        )

        # First attempt fails transiently: delivered marker MUST stay False and reset stays queued.
        res_fail = qh.reconcile_paused_agents(
            None, records, assess_after, paused_now=[], now=t_obs,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=flaky_overlay_runner,
        )
        self.assertEqual(len(seen_calls), 1)
        self.assertFalse(res_fail['overlay_ends'][0]['ok'])
        pending = records['overlay_reset_ends']
        self.assertEqual(len(pending), 1)
        self.assertFalse(pending[0]['delivered'])
        self.assertEqual(pending[0]['observed_at'], t_obs)
        self.assertEqual(pending[0]['at'], self._iso_utc(t_obs))
        self.assertTrue(overlays[0]['active'])

        # A new overlay is created AFTER t_obs and BEFORE the retry at t_retry.
        overlays.append({
            'name': 'ov-gem-created-during-outage',
            'until': 'reset:agy-gemini',
            'set_at': self._iso_utc(t_later_overlay),
            'active': True,
        })

        # Next sweep retries using the ORIGINAL frozen observed_at epoch (t_obs) and SAME source id.
        res_retry = qh.reconcile_paused_agents(
            None, records, assess_after, paused_now=[], now=t_retry,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=flaky_overlay_runner,
        )
        self.assertEqual(len(seen_calls), 2)
        self.assertEqual(seen_calls[0], seen_calls[1])
        self.assertEqual(seen_calls[1][1], t_obs)
        self.assertTrue(res_retry['overlay_ends'][0]['ok'])
        self.assertTrue(records['overlay_reset_ends'][0]['delivered'])
        self.assertFalse(overlays[0]['active'])
        self.assertTrue(overlays[1]['active'])
        self.assertTrue(overlays[2]['active'])

        # Simulate crash after Pod succeeded but before delivered=True was persisted:
        # replay succeeds idempotently without expiring later-created or other-pool overlays.
        records['overlay_reset_ends'][0]['delivered'] = False
        res_crash_replay = qh.reconcile_paused_agents(
            None, records, assess_after, paused_now=[], now=t_retry + 60.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=flaky_overlay_runner,
        )
        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(seen_calls[0], seen_calls[2])
        self.assertTrue(res_crash_replay['overlay_ends'][0]['ok'])
        self.assertTrue(records['overlay_reset_ends'][0]['delivered'])
        self.assertTrue(overlays[1]['active'])
        self.assertTrue(overlays[2]['active'])

    def test_claude_max_and_codex_weekly_resets_via_upkeep_and_stale_or_non_weekly_ignored(self):
        boundary = 1_790_200_600.0
        new_boundary = boundary + 7 * 86400.0
        t_seed = boundary - 120.0
        t_obs = boundary + 45.0
        overlays = [
            {'name': 'ov-claude', 'until': 'reset:claude-max',
             'set_at': self._iso_utc(boundary - 300.0), 'active': True},
            {'name': 'ov-codex', 'until': 'reset:codex',
             'set_at': self._iso_utc(boundary - 300.0), 'active': True},
            {'name': 'ov-agy-untouched', 'until': 'reset:agy-gemini',
             'set_at': self._iso_utc(boundary - 300.0), 'active': True},
        ]
        overlay_runner, hook_calls, pod_calls = self._fake_pod_overlays(overlays)
        read_cfg, hold_runner = self._make_agy_pod_env()
        records = {}

        def make_claude(now_ts: float, weekly_reset: float, session_reset: float) -> dict:
            return {
                'state': 'observed',
                'received_at': now_ts,
                'windows': {
                    'seven_day': {'used_percentage': 20.0, 'resets_at': weekly_reset},
                    'five_hour': {'used_percentage': 10.0, 'resets_at': session_reset},
                },
            }

        def make_snap(now_ts: float, codex_reset: float, *, stale: bool = False, available: bool = True) -> dict:
            return {
                'ok': True,
                'providers': {},
                'pools': {
                    'codex': {
                        'available': available,
                        'stale': stale,
                        'updated_at': now_ts,
                        'weekly': {'used_percent': 40.0, 'resets_at': codex_reset},
                    },
                },
            }

        # Seed claude-max and codex weekly windows.
        qh.upkeep(
            None, records, make_claude(t_seed, boundary, t_seed + 60.0),
            agy_usage=make_snap(t_seed, boundary),
            paused_now=[], now=t_seed,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        self.assertEqual(pod_calls, [])

        # Advance past five_hour session reset ONLY (still before weekly boundary) -> zero overlay calls.
        qh.upkeep(
            None, records, make_claude(t_seed + 90.0, boundary, t_seed + 18000.0),
            agy_usage=make_snap(t_seed + 90.0, boundary),
            paused_now=[], now=t_seed + 90.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        self.assertEqual(pod_calls, [])

        # Stale/unavailable Codex reading past boundary MUST NOT infer a reset.
        qh.upkeep(
            None, records, None,
            agy_usage=make_snap(t_obs, new_boundary, stale=True),
            paused_now=[], now=t_obs,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        self.assertEqual(pod_calls, [])

        # Confirm fresh weekly reset for both claude-max and codex -> ends matching pools once, leaves agy-gemini active.
        res = qh.upkeep(
            None, records, make_claude(t_obs, new_boundary, t_obs + 18000.0),
            agy_usage=make_snap(t_obs, new_boundary),
            paused_now=[], now=t_obs,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        whens = sorted(call[call.index('--when') + 1] for call in pod_calls)
        self.assertEqual(whens, ['reset:claude-max', 'reset:codex'])
        self.assertEqual(len(res['overlay_ends']), 2)
        self.assertEqual([h[1] for h in hook_calls], [t_obs, t_obs])
        self.assertFalse(overlays[0]['active'])
        self.assertFalse(overlays[1]['active'])
        self.assertTrue(overlays[2]['active'])

        # Replay -> zero additional calls.
        qh.upkeep(
            None, records, make_claude(t_obs + 60.0, new_boundary, t_obs + 18000.0),
            agy_usage=make_snap(t_obs + 60.0, new_boundary),
            paused_now=[], now=t_obs + 60.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=overlay_runner,
        )
        self.assertEqual(len(pod_calls), 2)

    def test_no_overlay_end_runner_retains_pending_without_invoking_subprocess(self):
        boundary = 1_790_300_600.0
        new_boundary = boundary + 7 * 86400.0
        t_obs = boundary + 20.0
        read_cfg, hold_runner = self._make_agy_pod_env()
        records = {}
        assess_before = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                           'remaining_percent': 40.0, 'weekly_remaining_percent': 40.0,
                           'resets_at': boundary, 'window': 'weekly', 'source': 'orca', 'observed_at': boundary - 60.0},
        }
        assess_after = {
            'agy-gemini': {'provider': 'antigravity', 'pool': 'agy-gemini', 'stage': 'healthy',
                           'remaining_percent': 90.0, 'weekly_remaining_percent': 90.0,
                           'resets_at': new_boundary, 'window': 'weekly', 'source': 'orca', 'observed_at': t_obs},
        }
        with patch.object(qh, '_default_pod_runner', side_effect=AssertionError('must not invoke live pod')):
            qh.reconcile_paused_agents(
                None, records, assess_before, paused_now=[], now=boundary - 60.0,
                pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            )
            res = qh.reconcile_paused_agents(
                None, records, assess_after, paused_now=[], now=t_obs,
                pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            )
        self.assertEqual(res['overlay_ends'], [])
        self.assertEqual(len(records['overlay_reset_ends']), 1)
        self.assertFalse(records['overlay_reset_ends'][0]['delivered'])
        self.assertEqual(records['overlay_reset_ends'][0]['observed_at'], t_obs)

        # Later sweep with a supplied overlay_end_runner delivers the retained pending reset with original observed_at.
        delivered_calls = []

        def later_runner(pool, *, observed_at, source):
            delivered_calls.append((pool, observed_at, source))
            return {'ok': True, 'rc': 0}

        res2 = qh.reconcile_paused_agents(
            None, records, assess_after, paused_now=[], now=t_obs + 600.0,
            pod_config_reader=read_cfg, agy_hold_runner=hold_runner,
            overlay_end_runner=later_runner,
        )
        self.assertEqual(len(delivered_calls), 1)
        self.assertEqual(delivered_calls[0][1], t_obs)
        self.assertTrue(res2['overlay_ends'][0]['ok'])
        self.assertTrue(records['overlay_reset_ends'][0]['delivered'])

    def test_codex_reset_requires_snapshot_freshness(self):
        boundary = 1_790_400_600.0
        records = {}
        before = boundary - 60.0
        qh.upkeep(None, records, paused_now=[], now=before, agy_usage={
            'ok': True,
            'pools': {'codex': {'available': True, 'updated_at': before,
                                'weekly': {'used_percent': 20.0, 'resets_at': boundary}}},
        })
        run = Mock(return_value={'ok': True})
        qh.upkeep(None, records, paused_now=[], now=boundary + 60.0, overlay_end_runner=run,
                  codex_usage={'projects': [{'windows': {
                      'seven_day': {'used_percent': 1.0, 'resets_at': boundary + 7 * 86400},
                  }}]})
        run.assert_not_called()

    def test_codex_reset_uses_observation_time_and_ignores_pre_boundary_replay(self):
        boundary = 1_790_500_600.0
        new_boundary = boundary + 7 * 86400
        records = {}
        run = Mock(return_value={'ok': True})

        def sweep(now, updated_at, resets_at):
            return qh.upkeep(None, records, paused_now=[], now=now, overlay_end_runner=run,
                             agy_usage={'ok': True, 'pools': {'codex': {
                                 'available': True, 'updated_at': updated_at,
                                 'weekly': {'used_percent': 20.0, 'resets_at': resets_at},
                             }}})

        sweep(boundary - 60, boundary - 60, boundary)
        sweep(boundary + 20, boundary - 30, new_boundary)
        run.assert_not_called()
        sweep(boundary + 70, boundary + 10, new_boundary)
        run.assert_called_once_with('codex', observed_at=boundary + 10,
                                    source=f'ce-quota-reset:codex:{int(boundary)}:{int(new_boundary)}')

    def test_claude_reset_rejects_implausible_weekly_horizon(self):
        boundary = 1_790_600_600.0
        records = {}
        run = Mock(return_value={'ok': True})

        def sweep(now, resets_at):
            reading = {'received_at': now, 'windows': {'seven_day': {
                'used_percent': 20.0, 'resets_at': resets_at,
            }}}
            return qh.upkeep(None, records, reading, now=now, paused_now=[], overlay_end_runner=run)

        sweep(boundary - 60, boundary)
        sweep(boundary + 30, boundary + 365 * 86400)
        run.assert_not_called()

    def test_overlay_reset_end_records_bounded_preserving_undelivered(self):
        records = {'overlay_reset_ends': [
            {
                'source_id': 'ce-quota-reset:codex:1:2',
                'pool': 'codex',
                'when': 'reset:codex',
                'at': '2026-12-01T00:00:00Z',
                'old_resets_at': 1.0,
                'new_resets_at': 2.0,
                'observed_at': 1.5,
                'delivered': False,
                'delivered_at': None,
                'attempts': 1,
                'last_error': 'rc=1',
            },
            *[
                {
                    'source_id': f'ce-quota-reset:agy-gemini:{100 + i}:{200 + i}',
                    'pool': 'agy-gemini',
                    'when': 'reset:agy-gemini',
                    'at': '2026-12-02T00:00:00Z',
                    'old_resets_at': float(100 + i),
                    'new_resets_at': float(200 + i),
                    'observed_at': float(100 + i),
                    'delivered': True,
                    'delivered_at': float(100 + i),
                    'attempts': 1,
                    'last_error': None,
                }
                for i in range(qh.MAX_AGY_RESET_RECORDS + 5)
            ],
        ]}
        qh._enqueue_reset_overlay_end_in_data(
            records, 'agy-claude', old_resets_at=500.0, new_resets_at=600.0, observed_at=510.0,
        )
        entries = records['overlay_reset_ends']
        self.assertLessEqual(len(entries), qh.MAX_AGY_RESET_RECORDS)
        ids = {e['source_id'] for e in entries}
        self.assertIn('ce-quota-reset:codex:1:2', ids)
        self.assertIn('ce-quota-reset:agy-claude:500:600', ids)


class TimerHygieneTests(unittest.TestCase):
    def test_three_high_frequency_timers_are_widened(self):
        for name, expected in (
            ('om-preview-local-expire.timer', 'OnUnitActiveSec=10min'),
        ):
            text = (ROOT / 'kit/templates' / name).read_text()
            self.assertIn(expected, text, name)
            self.assertNotIn('OnUnitActiveSec=60s', text, name)
            self.assertNotIn('OnUnitActiveSec=1min', text, name)


    def test_conditional_pause_end_rules_and_plain_pause_safety(self):
        from pod import routefile
        import om_admin_fam_pod as fam_pod

        # (a) + a1.2: exact whole-reason form 'until <pool> at <1..99>% left' accepted by real Pod HOLD_REASON.
        for pool in ('claude-max', 'codex', 'agy-gemini', 'agy-claude'):
            text = f'until {pool} at 10% left'
            self.assertEqual(routefile.hold_reason(text), text)
            self.assertEqual(
                qh.parse_conditional_pause_reason(text),
                {'pool': pool, 'threshold_percent': 10.0, 'reason': text, 'window': 'weekly'},
            )
        for bad in (
            None, '', 'quota pause', 'until antigravity at 10% left', 'until claude at 10% left',
            'until agy-gemini <= 10%', 'hold until agy-gemini at 10% left',
            'until agy-gemini at 10% left please', 'until agy-gemini at 0% left',
            'until agy-gemini at 100% left', 'until agy-gemini at 05% left',
            'until agy-gemini at 10.5% left', 'until agy-gemini at \u0661\u0660% left',
        ):
            self.assertIsNone(qh.parse_conditional_pause_reason(bad))

        now = 1_795_000_000.0
        pod_state = {
            'paused_agents': ['codex', 'claude'],
            'paused_meta': {
                'codex': {'agent': 'codex', 'owner': None, 'reason': 'until agy-gemini at 10% left', 'until': None, 'ttl': None},
                'claude': {'agent': 'claude', 'owner': None, 'reason': 'hold until agy-gemini at 10% left', 'until': None, 'ttl': None},
            },
        }
        calls, notices, records = [], [], {}
        admin = types.SimpleNamespace(relay=lambda p: notices.append(p) or {'ok': True})

        def read_cfg():
            return {
                'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok',
                'paused_agents': list(pod_state['paused_agents']),
                'paused_meta': {k: dict(v) for k, v in pod_state['paused_meta'].items()},
                'soft_drained_agents': [], 'soft_drained_meta': {},
            }

        def run_pod(argv):
            calls.append(list(argv))
            if '--unpause' in argv:
                target = argv[argv.index('--unpause') + 1]
                if target in pod_state['paused_agents']:
                    pod_state['paused_agents'].remove(target)
                pod_state['paused_meta'].pop(target, None)
            return (0, b'ok', b'')

        def snap(weekly_rem: float, *, session_rem: float = 2.0, updated_at: float, stale: bool = False,
                 ok: bool = True, available: bool = True, resets_at: float | None = None):
            return {
                'schema': 'ce-orca-quota/v1', 'ok': ok, 'read_at': updated_at,
                'pools': {
                    'agy-gemini': {
                        'pool': 'agy-gemini', 'state': 'stale' if stale else 'ok',
                        'available': available, 'stale': stale, 'updated_at': updated_at,
                        'weekly': {'remaining_percent': weekly_rem, 'expired': False,
                                   'resets_at': updated_at + 86400 if resets_at is None else resets_at},
                        'session': {'remaining_percent': session_rem, 'expired': False, 'resets_at': updated_at + 3600},
                    },
                },
            }

        # (c) First sweep sees conditional pause at `now`; pre-existing reading (updated_at <= now) must NOT end it.
        # a1.3: fresh healthy claude reading must NOT unpause plain manual claude pause.
        healthy_claude = {'reading': {'observed_at': now - 5, 'windows': {
            'seven_day': {'used_percentage': 10.0, 'resets_at': now + 86400},
        }}}
        qh.upkeep(admin, records, healthy_claude, agy_usage=snap(5.0, updated_at=now - 5), now=now,
                  pod_config_reader=read_cfg, runner=run_pod)
        self.assertEqual(calls, [])
        self.assertIn('codex', pod_state['paused_agents'])
        self.assertIn('claude', pod_state['paused_agents'])

        # (b) Weekly only: 5h at 2% with weekly at 40% (newer than pause) must NOT end it.
        qh.upkeep(admin, records, healthy_claude, agy_usage=snap(40.0, session_rem=2.0, updated_at=now + 30), now=now + 40,
                  pod_config_reader=read_cfg, runner=run_pod)
        self.assertEqual(calls, [])

        # (c) + a1.4: stale, boundary-stale (updated_at == now - 600), expired resets_at, available=False, non-dict pools never end it.
        qh.upkeep(admin, records, None, agy_usage=snap(5.0, updated_at=now + 50, stale=True), now=now + 60, pod_config_reader=read_cfg, runner=run_pod)
        qh.upkeep(admin, records, None, agy_usage=snap(5.0, updated_at=now + 50, ok=False), now=now + 60, pod_config_reader=read_cfg, runner=run_pod)
        qh.upkeep(admin, records, None, agy_usage=snap(5.0, updated_at=now + 50, available=False), now=now + 60, pod_config_reader=read_cfg, runner=run_pod)
        qh.upkeep(admin, records, None, agy_usage=snap(5.0, updated_at=now + 50, resets_at=now + 55), now=now + 60, pod_config_reader=read_cfg, runner=run_pod)
        qh.upkeep(admin, records, None, agy_usage=snap(5.0, updated_at=now + 10), now=now + 610, pod_config_reader=read_cfg, runner=run_pod)
        qh.upkeep(admin, records, None, agy_usage={'schema': 'ce-orca-quota/v1', 'ok': True, 'pools': ['bad']}, now=now + 60, pod_config_reader=read_cfg, runner=run_pod)
        self.assertEqual(calls, [])

        # (d) Pre-unpause Pod re-read detects changed reason -> leaves it alone, 0 unpause calls.
        read_count = [0]
        def changing_cfg():
            read_count[0] += 1
            cfg = read_cfg()
            if read_count[0] >= 2:
                cfg['paused_meta']['codex']['reason'] = 'changed by hand'
            return cfg
        qh.upkeep(admin, records, None, agy_usage=snap(8.0, updated_at=now + 55), now=now + 60,
                  pod_config_reader=changing_cfg, runner=run_pod)
        self.assertEqual(calls, [])
        self.assertEqual(notices, [])

        # (e) + a1.7: unpause failure, OSError, and rc=0 with still-paused readback each try once and notify without crashing.
        fail_calls = []
        res_fail = qh.upkeep(admin, records, None, agy_usage=snap(8.0, updated_at=now + 70), now=now + 80,
                             pod_config_reader=read_cfg, runner=lambda argv: (fail_calls.append(argv), (1, b'', b'boom'))[1])
        self.assertEqual(len(fail_calls), 1)
        self.assertEqual(len(notices), 1)
        self.assertFalse(res_fail['actions'][-1]['ok'])

        res_exc = qh.upkeep(admin, records, None, agy_usage=snap(8.0, updated_at=now + 75), now=now + 85,
                            pod_config_reader=read_cfg, runner=lambda argv: (_ for _ in ()).throw(OSError('missing')))
        self.assertFalse(res_exc['actions'][-1]['ok'])

        res_unclear = qh.upkeep(admin, records, None, agy_usage=snap(8.0, updated_at=now + 76), now=now + 86,
                                pod_config_reader=read_cfg, runner=lambda argv: (0, b'ok', b''))
        self.assertEqual(res_unclear['actions'][-1]['code'], 'readback_unclear')
        self.assertIn('codex', pod_state['paused_agents'])

        # (c)+(d) Fresh ok weekly <= 10% newer than pause -> ends codex pause, leaves plain claude pause intact.
        res_ok = qh.upkeep(admin, records, healthy_claude, agy_usage=snap(8.0, updated_at=now + 90), now=now + 100,
                           pod_config_reader=read_cfg, runner=run_pod)
        self.assertEqual(calls, [['pod', 'models', '--unpause', 'codex']])
        self.assertNotIn('codex', pod_state['paused_agents'])
        self.assertIn('claude', pod_state['paused_agents'])
        self.assertEqual(res_ok['actions'][-1]['trigger'], 'conditional_pause')
        self.assertTrue(res_ok['actions'][-1]['ok'])

        # (g) Today's plain Codex pause (paused_agents: ['codex'], no paused_meta entry) stays forever.
        plain_state = {'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok', 'paused_agents': ['codex'],
                       'paused_meta': {}, 'soft_drained_agents': [], 'soft_drained_meta': {}}
        plain_calls = []
        qh.upkeep(admin, {}, None, agy_usage=snap(0.0, updated_at=now + 200), now=now + 210,
                  pod_config_reader=lambda: plain_state, runner=lambda argv: (plain_calls.append(argv), (0, b'', b''))[1])
        self.assertEqual(plain_calls, [])

        # a1.1 + lead (a)-(e): root Monitor.sweep path (runner=None) uses Native.pod_conditional_unpause confined unit,
        # re-reads Pod right before _run_unit, passes --owner when set, and never ends a plain replacement pause.
        root_state = {
            'paused_agents': ['codex'],
            'paused_meta': {'codex': {'agent': 'codex', 'owner': 'ops-hold', 'reason': 'until agy-gemini at 10% left', 'until': None, 'ttl': None}},
        }
        unit_calls = []
        fake_hb = types.SimpleNamespace(HOME=qh.POD_CONFIG_DEFAULT.parents[2], pod_command=lambda *w: ['pod', *w])
        native = fam_pod.Native.__new__(fam_pod.Native)
        native.hb = fake_hb
        native._pod_config_props = lambda: ['ReadWritePaths=~/.config/pod']
        native.eligible_routes = lambda timeout=15.0, bounded_read=True: {
            'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok',
            'paused_agents': list(root_state['paused_agents']),
            'paused_meta': {k: dict(v) for k, v in root_state['paused_meta'].items()},
            'soft_drained_agents': [], 'soft_drained_meta': {},
        }
        def fake_run_unit(cmd, props, write=False, timeout=15.0):
            unit_calls.append((list(cmd), list(props), write))
            root_state['paused_agents'].clear()
            root_state['paused_meta'].clear()
            return (0, b'ok', b'')
        native._run_unit = fake_run_unit

        with self.assertRaises(ValueError):
            native.pod_conditional_unpause('antigravity', reason='until agy-gemini at 10% left')
        with self.assertRaises(ValueError):
            native.pod_conditional_unpause('codex', reason='plain manual pause')

        # If j3w1 replaced the conditional pause with a plain pause right before _run_unit, Native does nothing.
        root_state['paused_meta']['codex']['reason'] = 'plain owner pause'
        unchanged = native.pod_conditional_unpause('codex', reason='until agy-gemini at 10% left', owner='ops-hold')
        self.assertEqual(unchanged['code'], 'hold_changed')
        self.assertEqual(unit_calls, [])

        # Restore conditional pause and drive through upkeep(..., runner=None) like Monitor.sweep.
        root_state['paused_meta']['codex']['reason'] = 'until agy-gemini at 10% left'
        root_records = {}
        with patch.object(fam_pod, 'Native', return_value=native):
            qh.upkeep(admin, root_records, None, agy_usage=snap(5.0, updated_at=now + 300), now=now + 310,
                      pod_config_reader=native.eligible_routes, runner=None)
            self.assertEqual(unit_calls, [])
            res_root = qh.upkeep(admin, root_records, None, agy_usage=snap(5.0, updated_at=now + 320), now=now + 330,
                                 pod_config_reader=native.eligible_routes, runner=None)
        self.assertEqual(len(unit_calls), 1)
        self.assertEqual(unit_calls[0][0], ['pod', 'models', '--unpause', 'codex', '--owner', 'ops-hold'])
        self.assertTrue(unit_calls[0][2])
        self.assertTrue(res_root['actions'][-1]['ok'])
        self.assertEqual(root_state['paused_agents'], [])


if __name__ == '__main__':
    unittest.main()
