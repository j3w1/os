"""Tests for `omctl agents quota` (issue #419 part 1)."""
from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import support  # noqa: F401 - must precede kit imports

import om_core as c
import om_orca_quota as oq
from omctl import cli as omctl_cli
from omctl import registry as omctl_registry

ROOT = pathlib.Path(__file__).resolve().parents[1]


NOW = 1799000000.0  # 2027-01-04 02:13:20 +08:00 (Mon)
NOW_MS = int(NOW * 1000)


def _fresh_orca_payload(
    *,
    now_ms: int = NOW_MS,
    claude_age_s: int = 12,
    codex_age_s: int = 18,
    agy_age_s: int = 5,
    include_sensitive: bool = False,
) -> dict:
    # China resets:
    # - same day: +3h -> 05:13
    # - within 7 days: +2d 5h -> Wed 07:13
    # - beyond 7 days: +8d -> Jan 12 (weekly max horizon is 8 days; use +7d for 7-day boundary -> Jan 11)
    same_day_reset_ms = now_ms + 3 * 3600 * 1000
    wed_reset_ms = now_ms + (2 * 86400 + 5 * 3600) * 1000
    thu_reset_ms = now_ms + (3 * 86400 + 6 * 3600) * 1000
    fri_reset_ms = now_ms + (4 * 86400 + 4 * 3600) * 1000
    sat_reset_ms = now_ms + (5 * 86400 + 2 * 3600) * 1000

    claude = {
        'status': 'ok',
        'updatedAt': now_ms - claude_age_s * 1000,
        'weekly': {
            'usedPercent': 14,
            'windowMinutes': 10080,
            'resetsAt': wed_reset_ms,
        },
        'session': {
            'usedPercent': 25,
            'windowMinutes': 300,
            'resetsAt': same_day_reset_ms,
        },
    }
    codex = {
        'status': 'ok',
        'updatedAt': now_ms - codex_age_s * 1000,
        'weekly': {
            'usedPercent': 20,
            'windowMinutes': 10080,
            'resetsAt': thu_reset_ms,
        },
        'session': {
            'usedPercent': 55,
            'windowMinutes': 300,
            'resetsAt': same_day_reset_ms,
        },
    }
    antigravity = {
        'status': 'ok',
        'updatedAt': now_ms - agy_age_s * 1000,
        'buckets': [
            {
                'group': 'Gemini Models',
                'usedPercent': 38,
                'windowMinutes': 10080,
                'resetsAt': fri_reset_ms,
            },
            {
                'group': 'Gemini Models',
                'usedPercent': 0,
                'windowMinutes': 300,
                'resetsAt': same_day_reset_ms,
            },
            {
                'group': 'Claude and GPT models',
                'usedPercent': 100,
                'windowMinutes': 10080,
                'resetsAt': sat_reset_ms,
            },
            {
                'group': 'Claude and GPT models',
                'usedPercent': 99.5,
                'windowMinutes': 300,
                'resetsAt': same_day_reset_ms,
            },
        ],
    }

    if include_sensitive:
        claude['email'] = 'claude-secret@example.com'
        claude['accountName'] = 'Private Claude Owner'
        claude['accessToken'] = 'sk-ant-secret-token-12345'
        claude['weekly']['resetDescription'] = 'owner@example.com Wed 07:13'
        codex['email'] = 'codex-secret@example.com'
        codex['error'] = 'Bearer ghp_secret_token_999'
        antigravity['email'] = 'agy-secret@example.org'

    result = {
        'rateLimits': {
            'claude': claude,
            'codex': codex,
            'antigravity': antigravity,
        },
    }
    if include_sensitive:
        result['accounts'] = [
            {
                'id': 'acct_secret_999',
                'provider': 'claude',
                'email': 'top-level-secret@example.com',
                'name': 'Secret Account Name',
                'token': 'tok_super_secret_xyz',
            },
        ]
    return {'ok': True, 'result': result}


def _pod_config_payload(*, paused: list[str] = (), paused_meta: dict | None = None) -> dict:
    meta = dict(paused_meta or {})
    for target in paused:
        meta.setdefault(target, {'agent': target, 'reason': 'quota pause', 'until': None, 'ttl': None})
    return {
        'path': str(c.HOME / '.config/pod/config.yaml'),
        'status': 'ok',
        'paused_agents': list(paused),
        'paused_meta': meta,
        'soft_drained_agents': [],
        'soft_drained_meta': {},
    }


class TestAgentsQuotaCommand(unittest.TestCase):
    def test_each_pool_shows_weekly_and_five_hour_apart_with_china_reset_age_and_pause(self):
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: _fresh_orca_payload(),
            agy_runner=lambda: {'ok': False, 'code': 'unused'},
            pod_config_reader=lambda: _pod_config_payload(paused=['codex', 'agy-claude']),
        )
        self.assertEqual(report['schema'], oq.VIEW_SCHEMA)
        self.assertTrue(report['ok'])
        self.assertTrue(report['pod_holds_ok'])
        self.assertEqual(list(report['pools'].keys()), list(oq.POOLS))

        cl = report['pools']['claude-max']
        self.assertEqual(cl['state'], 'ok')
        self.assertFalse(cl['stale'])
        self.assertEqual(cl['age'], '12s')
        self.assertFalse(cl['paused'])
        self.assertEqual(cl['pause_state'], 'not_paused')
        self.assertEqual(cl['weekly']['status'], 'ok')
        self.assertEqual(cl['weekly']['remaining_percent'], 86.0)
        self.assertEqual(cl['weekly']['reset_china'], 'Wed 07:13')
        self.assertEqual(cl['five_hour']['status'], 'ok')
        self.assertEqual(cl['five_hour']['remaining_percent'], 75.0)
        self.assertEqual(cl['five_hour']['reset_china'], '05:13')

        cx = report['pools']['codex']
        self.assertEqual(cx['state'], 'ok')
        self.assertTrue(cx['paused'])
        self.assertEqual(cx['pause_state'], 'paused')
        self.assertEqual(cx['weekly']['remaining_percent'], 80.0)
        self.assertEqual(cx['weekly']['reset_china'], 'Thu 08:13')
        self.assertEqual(cx['five_hour']['remaining_percent'], 45.0)
        self.assertEqual(cx['five_hour']['reset_china'], '05:13')

        ag = report['pools']['agy-gemini']
        self.assertEqual(ag['state'], 'ok')
        self.assertFalse(ag['paused'])
        self.assertEqual(ag['weekly']['remaining_percent'], 62.0)
        self.assertEqual(ag['weekly']['reset_china'], 'Fri 06:13')
        self.assertEqual(ag['five_hour']['remaining_percent'], 100.0)

        ac = report['pools']['agy-claude']
        self.assertEqual(ac['state'], 'ok')
        self.assertTrue(ac['paused'])
        self.assertEqual(ac['weekly']['remaining_percent'], 0.0)
        self.assertEqual(ac['five_hour']['remaining_percent'], 0.5)

        text = oq.format_quota_report(report)
        lines = text.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertIn('claude-max', lines[0])
        self.assertIn('weekly: 86% left (resets Wed 07:13)', lines[0])
        self.assertIn('5h: 75% left (resets 05:13)', lines[0])
        self.assertIn('age: 12s', lines[0])
        self.assertIn('paused: no', lines[0])
        self.assertIn('codex', lines[1])
        self.assertIn('paused: yes', lines[1])
        self.assertIn('agy-gemini', lines[2])
        self.assertIn('agy-claude', lines[3])
        self.assertIn('0% left', lines[3])
        self.assertIn('0.5% left', lines[3])

    def test_old_reading_stays_unknown_never_zero_or_full(self):
        payload = _fresh_orca_payload(claude_age_s=1200, codex_age_s=15, agy_age_s=10)
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: payload,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        cl = report['pools']['claude-max']
        self.assertEqual(cl['state'], 'stale')
        self.assertTrue(cl['stale'])
        self.assertEqual(cl['age'], '20m')
        self.assertEqual(cl['weekly']['status'], 'UNKNOWN')
        self.assertIsNone(cl['weekly']['remaining_percent'])
        self.assertEqual(cl['weekly']['reset_china'], 'UNKNOWN')
        self.assertEqual(cl['five_hour']['status'], 'UNKNOWN')
        self.assertIsNone(cl['five_hour']['remaining_percent'])

        text = oq.format_quota_report(report)
        cl_line = text.splitlines()[0]
        self.assertIn('weekly: UNKNOWN (stale)', cl_line)
        self.assertIn('5h: UNKNOWN', cl_line)
        self.assertIn('age: 20m (stale)', cl_line)
        self.assertNotIn('0% left', cl_line)
        self.assertNotIn('100% left', cl_line)

    def test_missing_reading_stays_unknown_and_explicit_null_session_reports_no_limit_running(self):
        payload = _fresh_orca_payload()
        del payload['result']['rateLimits']['codex']
        payload['result']['rateLimits']['claude']['session'] = None
        payload['result']['rateLimits']['antigravity']['buckets'] = [
            b for b in payload['result']['rateLimits']['antigravity']['buckets']
            if b['group'] != 'Claude and GPT models'
        ]

        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: payload,
            agy_runner=lambda: {'ok': False, 'code': 'agy_error'},
            pod_config_reader=lambda: _pod_config_payload(),
        )
        # claude-max: fresh, weekly valid, explicit session: null -> no limit running
        cl = report['pools']['claude-max']
        self.assertEqual(cl['weekly']['status'], 'ok')
        self.assertEqual(cl['five_hour']['status'], 'no limit running')
        self.assertIsNone(cl['five_hour']['remaining_percent'])
        self.assertIsNone(cl['five_hour']['reset_china'])

        # codex: missing provider -> UNKNOWN, never 0 or 100
        cx = report['pools']['codex']
        self.assertEqual(cx['state'], 'UNKNOWN')
        self.assertEqual(cx['age'], 'UNKNOWN')
        self.assertEqual(cx['weekly']['status'], 'UNKNOWN')
        self.assertIsNone(cx['weekly']['remaining_percent'])
        self.assertEqual(cx['five_hour']['status'], 'UNKNOWN')
        self.assertIsNone(cx['five_hour']['remaining_percent'])

        # agy-claude: missing bucket and agy fallback failed -> UNKNOWN
        ac = report['pools']['agy-claude']
        self.assertEqual(ac['state'], 'UNKNOWN')
        self.assertEqual(ac['weekly']['status'], 'UNKNOWN')
        self.assertIsNone(ac['weekly']['remaining_percent'])

        text = oq.format_quota_report(report)
        cx_line = text.splitlines()[1]
        self.assertIn('weekly: UNKNOWN', cx_line)
        self.assertIn('5h: UNKNOWN', cx_line)
        self.assertIn('age: UNKNOWN', cx_line)
        self.assertNotIn('0% left', cx_line)
        self.assertNotIn('100% left', cx_line)

    def test_total_orca_failure_and_unreadable_pod_stay_unknown(self):
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: {'ok': False, 'code': 'timeout'},
            pod_config_reader=lambda: None,
        )
        self.assertFalse(report['ok'])
        self.assertFalse(report['pod_holds_ok'])
        for pool in oq.POOLS:
            p = report['pools'][pool]
            self.assertEqual(p['state'], 'UNKNOWN')
            self.assertIsNone(p['paused'])
            self.assertEqual(p['pause_state'], 'UNKNOWN')
            self.assertEqual(p['weekly']['status'], 'UNKNOWN')
            self.assertIsNone(p['weekly']['remaining_percent'])
            self.assertEqual(p['five_hour']['status'], 'UNKNOWN')
            self.assertIsNone(p['five_hour']['remaining_percent'])

        text = oq.format_quota_report(report)
        for line in text.splitlines():
            self.assertIn('weekly: UNKNOWN', line)
            self.assertIn('5h: UNKNOWN', line)
            self.assertIn('paused: UNKNOWN', line)

    def test_agent_level_pauses_apply_to_matching_pools(self):
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: _fresh_orca_payload(),
            pod_config_reader=lambda: _pod_config_payload(paused=['claude', 'antigravity']),
        )
        self.assertTrue(report['pools']['claude-max']['paused'])
        self.assertFalse(report['pools']['codex']['paused'])
        self.assertTrue(report['pools']['agy-gemini']['paused'])
        self.assertTrue(report['pools']['agy-claude']['paused'])

    def test_emails_account_names_and_tokens_never_reach_text_or_json_output(self):
        sensitive_pod = _pod_config_payload(
            paused=['codex'],
            paused_meta={
                'codex': {
                    'agent': 'codex',
                    'reason': 'paused by leaked-pod-email@example.com with token tok_pod_secret',
                    'until': None,
                    'ttl': None,
                },
            },
        )
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: _fresh_orca_payload(include_sensitive=True),
            pod_config_reader=lambda: sensitive_pod,
        )
        json_out = json.dumps(report, sort_keys=True)
        text_out = oq.format_quota_report(report)
        forbidden = (
            'claude-secret@example.com',
            'codex-secret@example.com',
            'agy-secret@example.org',
            'top-level-secret@example.com',
            'owner@example.com',
            'leaked-pod-email@example.com',
            'Private Claude Owner',
            'Secret Account Name',
            'acct_secret_999',
            'sk-ant-secret-token-12345',
            'ghp_secret_token_999',
            'tok_super_secret_xyz',
            'tok_pod_secret',
        )
        for secret in forbidden:
            self.assertNotIn(secret, json_out)
            self.assertNotIn(secret, text_out)

    def test_omctl_agents_quota_works_without_sudo_across_agent_sessions(self):
        spec = next(s for s in omctl_registry.REGISTRY if s.path == ('agents', 'quota'))
        self.assertIs(spec.root, False)
        self.assertTrue(spec.json)

        session_envs = (
            {'CLAUDECODE': '1', 'ORCA_TERMINAL_HANDLE': 'term-claude'},
            {'CODEX_CI': '1', 'ORCA_TERMINAL_HANDLE': 'term-codex'},
            {'ANTIGRAVITY_AGENT': '1', 'ORCA_TERMINAL_HANDLE': 'term-agy'},
        )
        for extra_env in session_envs:
            with self.subTest(session=sorted(extra_env)):
                with (
                    mock.patch.dict(os.environ, extra_env, clear=False),
                    mock.patch.object(os, 'geteuid', return_value=os.getuid() or 1001),
                    mock.patch.object(oq.c, 'require_owner', return_value=None),
                    mock.patch.object(oq.time, 'time', return_value=NOW),
                    mock.patch.object(oq, 'local_orca_account_list', return_value=_fresh_orca_payload()) as m_orca,
                    mock.patch.object(oq, 'local_pod_config', return_value=_pod_config_payload(paused=['agy-claude'])) as m_pod,
                    mock.patch.object(oq, '_default_orca_read', side_effect=AssertionError('must not use root runner')),
                ):
                    buf_text = io.StringIO()
                    with redirect_stdout(buf_text):
                        rc = omctl_cli.run(['agents', 'quota'])
                    self.assertEqual(rc, 0)
                    self.assertIn('claude-max', buf_text.getvalue())
                    self.assertIn('weekly: 86% left (resets Wed 07:13)', buf_text.getvalue())
                    self.assertIn('agy-claude', buf_text.getvalue())

                    buf_json = io.StringIO()
                    with redirect_stdout(buf_json):
                        rc_json = omctl_cli.run(['agents', 'quota', '--json'])
                    self.assertEqual(rc_json, 0)
                    parsed = json.loads(buf_json.getvalue())
                    self.assertEqual(parsed['schema'], oq.VIEW_SCHEMA)
                    self.assertTrue(parsed['ok'])
                    self.assertEqual(parsed['pools']['claude-max']['state'], 'ok')
                    self.assertEqual(parsed['pools']['claude-max']['weekly']['remaining_percent'], 86.0)
                    self.assertTrue(parsed['pools']['agy-claude']['paused'])
                    self.assertEqual(m_orca.call_count, 2)
                    self.assertEqual(m_pod.call_count, 2)

    def test_format_helpers_cover_china_dates_and_ages(self):
        self.assertEqual(oq._format_china_reset(NOW + 3600, NOW), '03:13')
        self.assertEqual(oq._format_china_reset(NOW + 2 * 86400, NOW), 'Wed 02:13')
        self.assertEqual(oq._format_china_reset(NOW + 10 * 86400, NOW), 'Jan 14')
        self.assertEqual(oq._format_china_reset(None, NOW), 'UNKNOWN')
        self.assertEqual(oq._format_age(42.0), '42s')
        self.assertEqual(oq._format_age(900.0), '15m')
        self.assertEqual(oq._format_age(7500.0), '2h 5m')
        self.assertEqual(oq._format_age(90000.0), '1d 1h')
        self.assertEqual(oq._format_age(None), 'UNKNOWN')
        self.assertEqual(oq._format_age(-120.0), 'UNKNOWN')

    def test_raw_error_text_from_orca_agy_or_pod_never_reaches_output(self):
        orca_err = subprocess.CompletedProcess(
            args=['orca-ide'],
            returncode=1,
            stdout=json.dumps({
                'ok': False,
                'error': {
                    'code': 'raw/path/orca-err@example.com',
                    'message': 'orca failed for orca-msg@example.com at /home/j3w1/private/orca.json',
                },
            }).encode('utf-8'),
            stderr=b'stderr orca-stderr@example.com /home/j3w1/.config/orca/secret',
        )
        pod_err = subprocess.CompletedProcess(
            args=['pod'],
            returncode=1,
            stdout=b'pod stdout pod-out@example.com /home/j3w1/.config/pod/secret',
            stderr=b'pod stderr pod-err@example.com /home/j3w1/.local/share/pod/secret',
        )
        agy_err = subprocess.CompletedProcess(
            args=['agy'],
            returncode=1,
            stdout=b'agy stdout agy-out@example.com /home/j3w1/.config/agy/secret',
            stderr=b'agy stderr agy-err@example.com /home/j3w1/.local/share/agy/secret',
        )

        def _fake_run(argv, **kwargs):
            cmd = str(argv[0])
            if cmd == 'orca-ide':
                return orca_err
            if cmd.endswith('/agy') or cmd == 'agy':
                return agy_err
            return pod_err

        with (
            mock.patch.object(os, 'geteuid', return_value=os.getuid() or 1001),
            mock.patch.object(oq.subprocess, 'run', side_effect=_fake_run),
        ):
            report = oq.read_quota_report(now=NOW)
        json_out = json.dumps(report, sort_keys=True)
        text_out = oq.format_quota_report(report)
        leaked = (
            'orca-err@example.com',
            'orca-msg@example.com',
            'orca-stderr@example.com',
            'pod-out@example.com',
            'pod-err@example.com',
            'agy-out@example.com',
            'agy-err@example.com',
            '/home/j3w1/',
            'private/orca.json',
        )
        for item in leaked:
            self.assertNotIn(item, json_out)
            self.assertNotIn(item, text_out)

    def test_hanging_pool_reader_ends_unknown_while_other_pools_and_pauses_still_show(self):
        partial_orca = _fresh_orca_payload()
        partial_orca['result']['rateLimits']['antigravity']['buckets'] = []
        observed_timeouts: dict[str, float] = {}

        def _fake_run(argv, **kwargs):
            cmd = str(argv[0])
            timeout = kwargs.get('timeout')
            if cmd == 'orca-ide':
                observed_timeouts['orca'] = timeout
                return subprocess.CompletedProcess(
                    args=argv, returncode=0,
                    stdout=json.dumps(partial_orca).encode('utf-8'), stderr=b'',
                )
            if cmd.endswith('/agy') or cmd == 'agy':
                observed_timeouts['agy'] = timeout
                raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
            observed_timeouts['pod'] = timeout
            return subprocess.CompletedProcess(
                args=argv, returncode=0,
                stdout=json.dumps(_pod_config_payload(paused=['codex'])).encode('utf-8'), stderr=b'',
            )

        with (
            mock.patch.object(os, 'geteuid', return_value=os.getuid() or 1001),
            mock.patch.object(oq.subprocess, 'run', side_effect=_fake_run),
        ):
            report = oq.read_quota_report(now=NOW)

        self.assertEqual(observed_timeouts['orca'], oq.QUOTA_CMD_ORCA_TIMEOUT_S)
        self.assertEqual(observed_timeouts['agy'], oq.QUOTA_CMD_AGY_TIMEOUT_S)
        self.assertEqual(observed_timeouts['pod'], oq.QUOTA_CMD_POD_TIMEOUT_S)

        # claude-max and codex still show fresh readings and Pod pauses
        self.assertEqual(report['pools']['claude-max']['state'], 'ok')
        self.assertEqual(report['pools']['claude-max']['weekly']['remaining_percent'], 86.0)
        self.assertFalse(report['pools']['claude-max']['paused'])
        self.assertEqual(report['pools']['codex']['state'], 'ok')
        self.assertEqual(report['pools']['codex']['weekly']['remaining_percent'], 80.0)
        self.assertTrue(report['pools']['codex']['paused'])

        # hanging AGY pools end as UNKNOWN (never 0 or 100)
        for pool in ('agy-gemini', 'agy-claude'):
            self.assertEqual(report['pools'][pool]['state'], 'UNKNOWN')
            self.assertEqual(report['pools'][pool]['weekly']['status'], 'UNKNOWN')
            self.assertIsNone(report['pools'][pool]['weekly']['remaining_percent'])

        # hanging Pod reader leaves pauses UNKNOWN while all 4 quota pools still show
        def _hanging_pod(argv, **kwargs):
            cmd = str(argv[0])
            if cmd == 'orca-ide':
                return subprocess.CompletedProcess(
                    args=argv, returncode=0,
                    stdout=json.dumps(_fresh_orca_payload()).encode('utf-8'), stderr=b'',
                )
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get('timeout'))

        with (
            mock.patch.object(os, 'geteuid', return_value=os.getuid() or 1001),
            mock.patch.object(oq.subprocess, 'run', side_effect=_hanging_pod),
        ):
            report_pod_hang = oq.read_quota_report(now=NOW)

        self.assertFalse(report_pod_hang['pod_holds_ok'])
        for pool in oq.POOLS:
            self.assertEqual(report_pod_hang['pools'][pool]['state'], 'ok')
            self.assertIsNone(report_pod_hang['pools'][pool]['paused'])
            self.assertEqual(report_pod_hang['pools'][pool]['pause_state'], 'UNKNOWN')

    def test_root_invocation_refused_in_cli_and_confined_in_report_reader(self):
        # a1.1: CLI refuses root (exit 3) without running read_quota_report or local_pod_config
        err_buf = io.StringIO()
        with (
            mock.patch.object(os, 'geteuid', return_value=0),
            mock.patch.object(oq, 'read_quota_report', side_effect=AssertionError('must not read as root')),
            redirect_stderr(err_buf),
        ):
            rc = oq.main([])
        self.assertEqual(rc, 3)
        self.assertIn('not root', err_buf.getvalue())

        # a1.1: local_pod_config refuses root directly without spawning pod
        with (
            mock.patch.object(os, 'geteuid', return_value=0),
            mock.patch.object(oq.subprocess, 'run', side_effect=AssertionError('must not exec pod as root')),
        ):
            with self.assertRaises(PermissionError):
                oq.local_pod_config()

        # a1.1: read_quota_report as euid 0 routes Pod reads through Native.eligible_routes, never local_pod_config
        import om_admin_fam_pod

        fake_native = mock.Mock()
        fake_native.eligible_routes.return_value = _pod_config_payload(paused=['codex'])
        with (
            mock.patch.object(os, 'geteuid', return_value=0),
            mock.patch.object(oq, '_default_orca_read', return_value=_fresh_orca_payload()),
            mock.patch.object(oq, 'local_pod_config', side_effect=AssertionError('must not call local_pod_config as root')),
            mock.patch.object(om_admin_fam_pod, 'Native', return_value=fake_native) as m_native,
        ):
            report = oq.read_quota_report(now=NOW)
        m_native.assert_called_once_with(om_admin_fam_pod.RELAY_PROJECT)
        fake_native.eligible_routes.assert_called_once_with(
            timeout=oq.QUOTA_CMD_POD_TIMEOUT_S,
            bounded_read=True,
        )
        self.assertTrue(report['pod_holds_ok'])
        self.assertTrue(report['pools']['codex']['paused'])

    def test_fresh_provider_error_is_not_misclassified_as_stale(self):
        # a1.2: a 5s-old provider error (e.g. rate_limited) stays UNKNOWN, not stale
        payload = _fresh_orca_payload(claude_age_s=5)
        payload['result']['rateLimits']['claude']['status'] = 'rate_limited'
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: payload,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        cl = report['pools']['claude-max']
        self.assertEqual(cl['state'], 'UNKNOWN')
        self.assertFalse(cl['stale'])
        self.assertEqual(cl['age'], '5s')
        self.assertEqual(cl['weekly']['status'], 'UNKNOWN')
        self.assertIsNone(cl['weekly']['remaining_percent'])

        cl_line = oq.format_quota_report(report).splitlines()[0]
        self.assertIn('weekly: UNKNOWN', cl_line)
        self.assertNotIn('(stale)', cl_line)
        self.assertIn('age: 5s', cl_line)

    def test_fresh_reading_with_missing_weekly_preserves_valid_five_hour_limit(self):
        # a1.3: weekly missing on a fresh reading must not blank out a valid 5-hour session window
        payload = _fresh_orca_payload()
        payload['result']['rateLimits']['claude']['weekly'] = None
        payload['result']['rateLimits']['codex']['weekly'] = None
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: payload,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        cl = report['pools']['claude-max']
        self.assertEqual(cl['weekly']['status'], 'UNKNOWN')
        self.assertIsNone(cl['weekly']['remaining_percent'])
        self.assertEqual(cl['five_hour']['status'], 'ok')
        self.assertEqual(cl['five_hour']['remaining_percent'], 75.0)
        self.assertEqual(cl['five_hour']['reset_china'], '05:13')

        cx = report['pools']['codex']
        self.assertEqual(cx['weekly']['status'], 'UNKNOWN')
        self.assertEqual(cx['five_hour']['status'], 'ok')
        self.assertEqual(cx['five_hour']['remaining_percent'], 45.0)

        text = oq.format_quota_report(report)
        self.assertIn('weekly: UNKNOWN  5h: 75% left (resets 05:13)', text.splitlines()[0])
        self.assertIn('weekly: UNKNOWN  5h: 45% left (resets 05:13)', text.splitlines()[1])

    def test_fresh_explicit_no_five_hour_limit_shows_no_limit_running_for_all_four_pools(self):
        payload = _fresh_orca_payload()
        payload['result']['rateLimits']['claude']['session'] = None
        payload['result']['rateLimits']['codex']['session'] = None
        payload['result']['rateLimits']['antigravity']['buckets'] = [
            b for b in payload['result']['rateLimits']['antigravity']['buckets']
            if b['windowMinutes'] != 300
        ]
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: payload,
            agy_runner=lambda: {'ok': False, 'code': 'unused'},
            pod_config_reader=lambda: _pod_config_payload(),
        )
        for pool in oq.POOLS:
            p = report['pools'][pool]
            self.assertEqual(p['state'], 'ok')
            self.assertEqual(p['weekly']['status'], 'ok')
            self.assertEqual(p['five_hour'], {
                'status': 'no limit running',
                'remaining_percent': None,
                'reset_china': None,
                'resets_at': None,
            })
        text = oq.format_quota_report(report)
        for line in text.splitlines():
            self.assertIn('5h: no limit running', line)
            self.assertNotIn('5h: UNKNOWN', line)

        # Native agy usage fallback with disabled 5h bucket also reports no limit running.
        orca_no_agy_claude = _fresh_orca_payload()
        orca_no_agy_claude['result']['rateLimits']['antigravity']['buckets'] = [
            b for b in orca_no_agy_claude['result']['rateLimits']['antigravity']['buckets']
            if b['group'] != 'Claude and GPT models'
        ]
        agy_usage_payload = {
            'command': {
                'data': {
                    'groups': [
                        {
                            'name': 'Claude and GPT models',
                            'buckets': [
                                {
                                    'window': 'weekly',
                                    'remaining_fraction': 0.0,
                                    'reset_time': '2027-01-09T02:13:20Z',
                                },
                                {
                                    'window': '5h',
                                    'disabled': True,
                                    'remaining_fraction': 0,
                                },
                            ],
                        },
                    ],
                },
            },
        }
        fb_report = oq.read_quota_report(
            now=NOW,
            runner=lambda: orca_no_agy_claude,
            agy_runner=lambda: agy_usage_payload,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        ac = fb_report['pools']['agy-claude']
        self.assertEqual(ac['state'], 'ok')
        self.assertEqual(ac['weekly']['status'], 'ok')
        self.assertEqual(ac['five_hour']['status'], 'no limit running')
        self.assertIsNone(ac['five_hour']['reset_china'])
        self.assertIn('5h: no limit running', oq.format_quota_report(fb_report).splitlines()[3])

    def test_missing_session_key_unreadable_buckets_and_missing_pool_stay_unknown(self):
        # 1) Missing session key (omitted, not explicit null) stays UNKNOWN on fresh Claude and Codex.
        omitted = _fresh_orca_payload()
        del omitted['result']['rateLimits']['claude']['session']
        del omitted['result']['rateLimits']['codex']['session']
        rep_omitted = oq.read_quota_report(
            now=NOW,
            runner=lambda: omitted,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        for pool in ('claude-max', 'codex'):
            self.assertEqual(rep_omitted['pools'][pool]['weekly']['status'], 'ok')
            self.assertEqual(rep_omitted['pools'][pool]['five_hour']['status'], 'UNKNOWN')
            self.assertEqual(rep_omitted['pools'][pool]['five_hour']['reset_china'], 'UNKNOWN')
        omitted_lines = oq.format_quota_report(rep_omitted).splitlines()
        self.assertIn('5h: UNKNOWN', omitted_lines[0])
        self.assertIn('5h: UNKNOWN', omitted_lines[1])

        # 2) Malformed session value and expired 5h window stay UNKNOWN.
        malformed = _fresh_orca_payload()
        malformed['result']['rateLimits']['claude']['session'] = {'usedPercent': 'bad', 'windowMinutes': 300}
        malformed['result']['rateLimits']['codex']['session']['resetsAt'] = NOW_MS - 60_000
        rep_malformed = oq.read_quota_report(
            now=NOW,
            runner=lambda: malformed,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        self.assertEqual(rep_malformed['pools']['claude-max']['five_hour']['status'], 'UNKNOWN')
        self.assertEqual(rep_malformed['pools']['codex']['five_hour']['status'], 'UNKNOWN')

        # 3) Unreadable Antigravity bucket list (non-list or malformed bucket entry) stays UNKNOWN.
        bad_list = _fresh_orca_payload()
        bad_list['result']['rateLimits']['antigravity']['buckets'] = 'not-a-list'
        rep_bad_list = oq.read_quota_report(
            now=NOW,
            runner=lambda: bad_list,
            agy_runner=lambda: {'ok': False, 'code': 'agy_error'},
            pod_config_reader=lambda: _pod_config_payload(),
        )
        for pool in ('agy-gemini', 'agy-claude'):
            self.assertEqual(rep_bad_list['pools'][pool]['five_hour']['status'], 'UNKNOWN')

        bad_bucket = _fresh_orca_payload()
        bad_bucket['result']['rateLimits']['antigravity']['buckets'] = [
            {
                'group': 'Claude and GPT models',
                'usedPercent': 50,
                'windowMinutes': 10080,
                'resetsAt': NOW_MS + 4 * 86400 * 1000,
            },
            {
                'group': 'Claude and GPT models',
                'usedPercent': 'bad',
                'windowMinutes': 300,
                'resetsAt': NOW_MS + 3600 * 1000,
            },
        ]
        rep_bad_bucket = oq.read_quota_report(
            now=NOW,
            runner=lambda: bad_bucket,
            agy_runner=lambda: {'ok': False, 'code': 'agy_error'},
            pod_config_reader=lambda: _pod_config_payload(),
        )
        self.assertEqual(rep_bad_bucket['pools']['agy-claude']['weekly']['status'], 'ok')
        self.assertEqual(rep_bad_bucket['pools']['agy-claude']['five_hour']['status'], 'UNKNOWN')

        # 4) Pool absent from a readable Antigravity bucket list stays UNKNOWN.
        missing_pool = _fresh_orca_payload()
        missing_pool['result']['rateLimits']['antigravity']['buckets'] = [
            b for b in missing_pool['result']['rateLimits']['antigravity']['buckets']
            if b['group'] != 'Claude and GPT models'
        ]
        rep_missing_pool = oq.read_quota_report(
            now=NOW,
            runner=lambda: missing_pool,
            agy_runner=lambda: {'ok': False, 'code': 'agy_error'},
            pod_config_reader=lambda: _pod_config_payload(),
        )
        self.assertEqual(rep_missing_pool['pools']['agy-claude']['weekly']['status'], 'UNKNOWN')
        self.assertEqual(rep_missing_pool['pools']['agy-claude']['five_hour']['status'], 'UNKNOWN')

        # 5) Stale reading with explicit session: null stays UNKNOWN.
        stale_null = _fresh_orca_payload(claude_age_s=1200)
        stale_null['result']['rateLimits']['claude']['session'] = None
        rep_stale = oq.read_quota_report(
            now=NOW,
            runner=lambda: stale_null,
            pod_config_reader=lambda: _pod_config_payload(),
        )
        self.assertEqual(rep_stale['pools']['claude-max']['five_hour']['status'], 'UNKNOWN')

        # 6) Cache clock refresh preserves explicit session: null vs omitted session key,
        # and a1.1: a corrupted non-None malformed session in cache stays UNKNOWN (never coerced to no limit running).
        mixed = _fresh_orca_payload()
        mixed['result']['rateLimits']['claude']['session'] = None
        del mixed['result']['rateLimits']['codex']['session']
        snap = oq.parse_rate_limits(mixed, now=NOW)
        refreshed = oq._refresh_snapshot_clock(snap, now=NOW + 5, fresh_window_s=oq.FRESH_WINDOW_S)
        rep_refreshed = oq.build_quota_report(refreshed, _pod_config_payload(), now=NOW + 5)
        self.assertEqual(rep_refreshed['pools']['claude-max']['five_hour']['status'], 'no limit running')
        self.assertEqual(rep_refreshed['pools']['codex']['five_hour']['status'], 'UNKNOWN')

        corrupted = oq.parse_rate_limits(_fresh_orca_payload(), now=NOW)
        corrupted['providers']['claude']['session'] = {'used_percent': 'corrupt'}
        corrupted_refreshed = oq._refresh_snapshot_clock(corrupted, now=NOW + 5, fresh_window_s=oq.FRESH_WINDOW_S)
        rep_corrupted = oq.build_quota_report(corrupted_refreshed, _pod_config_payload(), now=NOW + 5)
        self.assertEqual(rep_corrupted['pools']['claude-max']['five_hour']['status'], 'UNKNOWN')

    def test_conditional_and_plain_pauses_show_explicit_status_in_text_and_json(self):
        # Today's plain Codex pause (no paused_meta entry), a conditional pause on agy-claude,
        # and a typo/non-exact reason on claude-max that must display as a plain pause.
        pod_payload = {
            'path': str(c.HOME / '.config/pod/config.yaml'),
            'status': 'ok',
            'paused_agents': ['codex', 'agy-claude', 'claude'],
            'paused_meta': {
                'agy-claude': {
                    'agent': 'agy-claude',
                    'owner': None,
                    'reason': 'until agy-gemini at 10% left',
                    'until': None,
                    'ttl': None,
                },
                'claude': {
                    'agent': 'claude',
                    'owner': None,
                    'reason': 'hold until antigravity at 10% left',
                    'until': None,
                    'ttl': None,
                },
            },
            'soft_drained_agents': [],
            'soft_drained_meta': {},
        }
        report = oq.read_quota_report(
            now=NOW,
            runner=lambda: _fresh_orca_payload(),
            pod_config_reader=lambda: pod_payload,
        )
        cx = report['pools']['codex']
        self.assertTrue(cx['paused'])
        self.assertIsNone(cx['pause_condition'])
        self.assertEqual(cx['pause_note'], 'plain pause, ends only by hand')

        cl = report['pools']['claude-max']
        self.assertTrue(cl['paused'])
        self.assertIsNone(cl['pause_condition'])
        self.assertEqual(cl['pause_note'], 'plain pause, ends only by hand')

        ac = report['pools']['agy-claude']
        self.assertTrue(ac['paused'])
        self.assertEqual(ac['pause_condition'], {
            'pool': 'agy-gemini',
            'threshold_percent': 10.0,
            'reason': 'until agy-gemini at 10% left',
            'window': 'weekly',
        })
        self.assertEqual(ac['pause_note'], 'ends when agy-gemini weekly <= 10%')

        ag = report['pools']['agy-gemini']
        self.assertFalse(ag['paused'])
        self.assertIsNone(ag['pause_condition'])
        self.assertIsNone(ag['pause_note'])

        lines = oq.format_quota_report(report).splitlines()
        self.assertIn('paused: yes (plain pause, ends only by hand)', lines[0])
        self.assertIn('paused: yes (plain pause, ends only by hand)', lines[1])
        self.assertIn('paused: no', lines[2])
        self.assertIn('paused: yes (ends when agy-gemini weekly <= 10%)', lines[3])

        # a1.5: overlapping provider-wide plain pause (antigravity) + pool conditional pause (agy-gemini)
        # must report 'plain pause, ends only by hand' because the plain pause keeps the pool paused.
        overlap_payload = {
            'path': str(c.HOME / '.config/pod/config.yaml'),
            'status': 'ok',
            'paused_agents': ['antigravity', 'agy-gemini'],
            'paused_meta': {
                'antigravity': {'agent': 'antigravity', 'owner': None, 'reason': 'manual hold', 'until': None, 'ttl': None},
                'agy-gemini': {'agent': 'agy-gemini', 'owner': None, 'reason': 'until codex at 10% left', 'until': None, 'ttl': None},
            },
            'soft_drained_agents': [],
            'soft_drained_meta': {},
        }
        overlap = oq.read_quota_report(
            now=NOW,
            runner=lambda: _fresh_orca_payload(),
            pod_config_reader=lambda: overlap_payload,
        )
        self.assertIsNone(overlap['pools']['agy-gemini']['pause_condition'])
        self.assertEqual(overlap['pools']['agy-gemini']['pause_note'], 'plain pause, ends only by hand')
        self.assertIn('paused: yes (plain pause, ends only by hand)', oq.format_quota_report(overlap).splitlines()[2])

    def test_moved_quota_rules_match_callers_on_edge_values(self):
        import om_quota_handoff as qh
        import om_telegram_relay as relay
        from om_work import projection, status

        # 1) pool_of + POOLS + AGY_POOLS shared from om_orca_quota into projection.
        self.assertIs(projection.pool_of, oq.pool_of)
        self.assertEqual(projection.POOLS, oq.POOLS)
        self.assertEqual(projection.AGY_POOLS, oq.AGY_POOLS)
        self.assertEqual(oq.pool_of('claude', 'claude-opus-5-6'), 'claude-max')
        self.assertEqual(oq.pool_of('codex', 'gpt-6.3-astra'), 'codex')
        self.assertEqual(oq.pool_of('antigravity', 'gemini-4-neon'), 'agy-gemini')
        self.assertEqual(oq.pool_of('antigravity', 'claude-opus-5-5'), 'agy-claude')
        self.assertEqual(oq.pool_of(None, ''), '')
        self.assertEqual(oq.pool_of('unknown', 'model'), '')

        # 2) validate_weekly_window shared from om_orca_quota into status._weekly_quota.
        for pct, reset, expected in (
            (0, NOW + 3600, {'used_percent': 0, 'resets_at': NOW + 3600}),
            (100, NOW + 3600, {'used_percent': 100, 'resets_at': NOW + 3600}),
            (None, NOW + 3600, None),
            (50, None, None),
            (-1, NOW + 3600, None),
            (101, NOW + 3600, None),
            (20, NOW - 1, None),
            (20, NOW, None),
            (20, NOW + oq.MAX_RESET_HORIZON_S + 1, None),
        ):
            self.assertEqual(oq.validate_weekly_window(pct, reset, NOW, NOW), expected)
            self.assertEqual(status._weekly_quota(pct, reset, NOW, NOW), expected)

        # 3) detect_quota_limit shared from om_quota_handoff into om_telegram_relay.
        for sample, expected in (
            (None, (False, None)),
            ('normal reply', (False, None)),
            ('usage limit is reached', (True, None)),
            ('usage limit has been reached; resets in 2h 30m', (True, 9000)),
            ('usage limit has been reached; resets in 0s', (True, None)),
        ):
            self.assertEqual(qh.detect_quota_limit(sample), expected)
            self.assertEqual(relay.detect_quota_limit(sample), expected)

    def test_launcher_quota_refresh_delegates_to_om_orca_quota_and_usage_js_pools_match(self):
        import re
        import om_coordinator_launch as launch

        cached = oq.parse_rate_limits(_fresh_orca_payload(), now=NOW)
        # 1) live ok=False preserves cached snapshot and sets codex_refresh_failure.
        live_err = oq._error_snapshot(now=NOW + 5, state='error', code='timeout')
        merged_err = launch._merge_coordinator_quota_refresh(cached, live_err)
        self.assertEqual(merged_err, oq.merge_quota_refresh(cached, live_err))
        self.assertEqual(merged_err['codex_refresh_failure'], 'timeout')
        self.assertEqual(merged_err['pools']['claude-max']['weekly']['remaining_percent'], 86.0)

        # 2) live rate_limited claude is preserved, while missing agy-claude falls back to cache.
        partial = _fresh_orca_payload()
        partial['result']['rateLimits']['claude']['status'] = 'rate_limited'
        partial['result']['rateLimits']['antigravity']['buckets'] = [
            b for b in partial['result']['rateLimits']['antigravity']['buckets']
            if b['group'] != 'Claude and GPT models'
        ]
        live_partial = oq.parse_rate_limits(partial, now=NOW + 5)
        merged_partial = launch._merge_coordinator_quota_refresh(cached, live_partial)
        self.assertEqual(merged_partial, oq.merge_quota_refresh(cached, live_partial))
        self.assertEqual(merged_partial['providers']['claude']['status'], 'rate_limited')
        self.assertEqual(merged_partial['pools']['agy-claude']['weekly']['remaining_percent'], 0.0)

        # 3) _read_coordinator_quota delegates custom quota_reader and expired-codex refresh to read_shared_quota.
        self.assertEqual(launch._read_coordinator_quota(quota_reader=lambda: cached), cached)
        expired_payload = _fresh_orca_payload()
        expired_payload['result']['rateLimits']['codex']['weekly']['resetsAt'] = NOW_MS - 1000
        expired_snap = oq.parse_rate_limits(expired_payload, now=NOW)
        with (
            mock.patch.object(oq, 'read_cached_quota', return_value=expired_snap),
            mock.patch.object(oq, 'fetch_rate_limits', side_effect=RuntimeError('boom')),
        ):
            res = launch._read_coordinator_quota(now=NOW, refresh_expired_codex=True)
        self.assertEqual(res['codex_refresh_failure'], 'read_failed')

        # 4) Usage page JS AGY_POOLS and PROVIDERS stay in sync with om_orca_quota.
        js_text = (ROOT / 'kit/browser/ui/static/om-page-usage.js').read_text(encoding='utf-8')
        m_agy = re.search(r"const AGY_POOLS = \[([^\]]+)\];", js_text)
        self.assertIsNotNone(m_agy)
        js_agy_pools = tuple(re.findall(r"'([^']+)'", m_agy.group(1)))
        self.assertEqual(js_agy_pools, oq.AGY_POOLS)
        m_prov = re.search(r"const PROVIDERS = new Set\(\[([^\]]+)\]\);", js_text)
        self.assertIsNotNone(m_prov)
        js_providers = tuple(re.findall(r"'([^']+)'", m_prov.group(1)))
        self.assertEqual(js_providers, oq.PROVIDERS)

        # 5) a1.1 regression: om_release tracks lib/om_orca_quota.py in both OM_COMMS_AFFECTING and OM_COMMS_CODE.
        import om_release
        self.assertIn('lib/om_orca_quota.py', om_release.OM_COMMS_AFFECTING)
        self.assertIn(om_release.inst.DEST / 'lib/om_orca_quota.py', om_release.OM_COMMS_CODE)

    def test_agents_main_guide_directs_quota_reads_to_omctl_agents_quota(self):
        guide = (ROOT / 'kit/templates/AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('Read AI quotas only with `omctl agents quota`', guide)


if __name__ == '__main__':
    unittest.main()
