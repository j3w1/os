"""Mocked provider answers only: no owner lookup, real home, CLI or network."""
import contextlib
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support
from support import ROOT
import om_auth_registry as reg
import om_auth as auth
import om_core as core
from omctl import registry, model

DOCTL_CONTEXT = core._DEPLOY['accounts']['doctl_context']


class RegistryTests(unittest.TestCase):
    def test_hermes_is_not_verifiable_even_with_accessible_home(self):
        p = reg.by_id('hermes-codex')
        with patch.object(reg.os, 'access', return_value=True):
            for state in (reg.NOT_TESTED, reg.MISSING):
                with self.subTest(state=state):
                    r = reg.row(p, reg.Status(p.id, state))
                    self.assertFalse(r['verifiable'])
                    self.assertEqual(r['state'], state)
                    self.assertFalse(r['healthy'])

    def test_verifiable_contract_and_fixture(self):
        fixture = json.loads((ROOT / 'tests/fixtures/auth_check.json').read_text())['data']
        with patch.object(reg.os, 'access', return_value=False):
            for p, old in zip(reg.PROVIDERS, fixture['providers']):
                r = reg.row(p, reg.Status(p.id, reg.NOT_TESTED))
                expected = p.id not in ('junie', 'agy', 'hermes-codex')
                self.assertIs(r['verifiable'], expected)
                self.assertIs(old['verifiable'], expected)
        with patch.object(reg.os, 'access', return_value=True):
            p = reg.by_id('hermes-codex')
            self.assertFalse(reg.row(p, reg.Status(p.id, reg.MISSING))['verifiable'])

    def test_short_environment_values_are_not_redacted(self):
        with patch.dict(os.environ, {'MAX_TOKENS': '1', 'SESSION_SECRET': 'long-secret-value'}, clear=True):
            self.assertEqual(reg.safe_text('user1 has long-secret-value'), 'user1 has [REDACTED]')

    def test_one_inventory_adapters_login_help_and_setup(self):
        import om_inventory, om_rebuild
        self.assertEqual(set(reg.IDS), set(reg._ADAPTERS))
        self.assertEqual(len(reg.IDS), len(set(reg.IDS)))
        fixture = json.loads((ROOT / 'tests/fixtures/auth_check.json').read_text())['data']
        self.assertEqual(list(reg.IDS), [r['id'] for r in fixture['providers']])
        logins = tuple(p.login for p in reg.PROVIDERS if p.login)
        self.assertEqual(registry.PROVIDERS, logins + ('neon-context', 'neon-wrappers'))
        self.assertEqual(set(registry.PROVIDER_HELP), set(registry.PROVIDERS))
        self.assertEqual({p.setup_id for p in reg.PROVIDERS if p.setup_id},
                         {s['id'] for s in om_inventory.SETUP if 'credential_paths' in s})
        self.assertEqual(set(om_rebuild.SETUP_PROBES), {s['id'] for s in om_inventory.SETUP})

    def test_json_row_contract_preserved_and_empty_check(self):
        fixture = json.loads((ROOT / 'tests/fixtures/auth_check.json').read_text())['data']
        with patch.object(reg, 'probe', side_effect=lambda p: reg.Status(p.id, reg.MISSING, required=p.applicability == reg.REQUIRED)):
            report = reg.check()
        for old, row in zip(fixture['providers'], report['providers']):
            self.assertLessEqual(set(old), set(row))
            self.assertLessEqual(set(old['repair']), set(row['repair']))
        envelope = model.envelope(model.Result(status=reg.status_of(report), data=report), 'auth check')
        self.assertEqual(envelope['data']['schema'], 'ce-auth-check/v1')
        self.assertEqual(envelope['exit_code'], 1)
        self.assertEqual(reg.check([])['providers'], [])

    def test_launcher_paths_are_explicit_and_codex_bypasses_clipboard(self):
        import om_toolchain as tc
        self.assertEqual(reg.executable('github'), '/usr/bin/gh')
        self.assertEqual(reg.executable('doctl'), '/usr/bin/doctl')
        self.assertEqual(reg.executable('codex'), str(tc.LAUNCHERS['codex']))
        self.assertIn('/.npm-global/bin/', reg.executable('codex'))
        self.assertEqual(reg.executable('agy'), str(tc.LAUNCHERS['agy']))

    def test_agy_provider_probe_and_non_verifiable_contract(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            p = reg.by_id('agy')
            self.assertFalse(reg.verifiable(p))
            with patch.object(reg, 'HOME', home), patch.object(reg, 'executable', return_value=str(home / 'missing-agy')):
                st = reg.probe(p)
                self.assertEqual(st.state, reg.BLOCKED)
            exe = home / '.local/bin/agy'
            exe.parent.mkdir(parents=True)
            exe.write_text('#!/bin/sh\n')
            with patch.object(reg, 'HOME', home), patch.object(reg, 'executable', return_value=str(exe)):
                st_absent = reg.probe(p)
                self.assertEqual(st_absent.state, reg.NOT_TESTED)
                self.assertFalse(st_absent.facts['credential_present'])
                self.assertEqual(st_absent.source, '')
                token = home / '.gemini/antigravity-cli/antigravity-oauth-token'
                token.parent.mkdir(parents=True)
                token.write_text('token')
                st_present = reg.probe(p)
                self.assertEqual(st_present.state, reg.NOT_TESTED)
                self.assertTrue(st_present.facts['credential_present'])
                self.assertIn('antigravity-oauth-token', st_present.source)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.tool = self.home / 'mock-cli'
        self.tool.touch()
        self.calls = []
        self.answers = []
        patches = [patch.object(reg, 'HOME', self.home), patch.object(auth, 'HOME', self.home),
                   patch.object(core, 'HOME', self.home),
                   patch.object(reg, 'executable', return_value=str(self.tool)),
                   patch.object(reg.os, 'geteuid', return_value=1000),
                   patch('pwd.getpwnam', side_effect=AssertionError('unexpected owner lookup')),
                   patch.dict(os.environ, {}, clear=True),
                   patch.object(reg.subprocess, 'run', side_effect=self.mock_run)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def mock_run(self, argv, **kw):
        self.calls.append((argv, kw))
        self.assertIs(kw['stdin'], subprocess.DEVNULL)
        self.assertEqual(kw['timeout'], 20)
        self.assertEqual(kw['cwd'], self.home)
        self.assertEqual(kw['env']['CODEX_HOME'], str(self.home / '.local/state/codex'))
        self.assertEqual(kw['env']['BROWSER'], '/usr/bin/true')
        self.assertFalse(any(k.startswith('ORCA_') for k in kw['env']))
        if not self.answers:
            self.fail('unexpected provider call: ' + repr(argv))
        response = self.answers.pop(0)
        if isinstance(response, Exception):
            raise response
        rc, out, err = response
        return subprocess.CompletedProcess(argv, rc, out, err)

    def probe(self, provider, *answers):
        self.answers = list(answers)
        return reg.probe(reg.by_id(provider))

    def github(self, login=core.GITHUB_USER, state='success', **facts):
        return (0, json.dumps({'hosts': {'github.com': [dict(active=True, login=login, state=state, **facts)]}}), '')

    def assert_protected_probe(self, argv, command):
        self.assertEqual(argv[0], '/usr/bin/unshare')
        for flag in ('--mount', '--pid', '--fork', '--mount-proc', '--kill-child',
                     '--propagation', 'private', '--no-new-privs', f'--reuid={core.OWNER}',
                     f'--regid={core.OWNER}', '--init-groups', '--inh-caps=-all', '--ambient-caps=-all'):
            self.assertIn(flag, argv)
        self.assertIn(core.HIDE_SCRIPT, argv)
        self.assertIn(str(self.home / '.ssh'), argv)
        tail = ['/usr/bin/env', 'PATH=/usr/local/bin:/usr/bin', *command]
        self.assertEqual(argv[-len(tail):], tail)
        self.assertNotIn('/usr/bin/runuser', argv)
        self.assertNotIn('SENTINEL_TOKEN_63', repr(argv))

    def test_root_provider_probes_use_protected_drop_and_keep_secret_in_environment(self):
        env = reg.env_for_probe()
        env['NEON_API_KEY'] = 'SENTINEL_TOKEN_63'
        with patch.object(reg.os, 'geteuid', return_value=0):
            self.answers = [(0, '{}', '')]
            self.assertEqual(reg._run('neon-account', ['me', '-o', 'json'], env), (0, '{}', ''))
        argv, kw = self.calls[-1]
        self.assert_protected_probe(argv, [str(self.tool), 'me', '-o', 'json'])
        self.assertIs(kw['env'], env)
        self.assertEqual(kw['env']['NEON_API_KEY'], 'SENTINEL_TOKEN_63')
        self.assertNotIn('NEON_API_KEY', os.environ)

    def test_root_github_status_and_helper_inspection_both_use_protected_drop(self):
        with patch.object(reg.os, 'geteuid', return_value=0):
            answer = self.probe('github', self.github(), (0, '!/usr/bin/gh auth git-credential\n', ''))
        self.assertEqual(answer.state, reg.AUTHENTICATED)
        self.assertTrue(answer.facts['git_credential_helper_gh'])
        self.assertEqual(len(self.calls), 2)
        self.assert_protected_probe(self.calls[0][0], [str(self.tool), 'auth', 'status', '--json', 'hosts'])
        self.assert_protected_probe(self.calls[1][0],
                                    ['/usr/bin/git', 'config', '--global', '--get-all',
                                     'credential.https://github.com.helper'])

    def test_root_host_auth_rows_reach_protected_registry_commands(self):
        import om_doctor
        providers = tuple(reg.by_id(p) for p in ('github', 'codex'))
        self.answers = [self.github(), (0, '!/usr/bin/gh auth git-credential\n', ''),
                        (0, 'Logged in using ChatGPT', '')]
        with patch.object(reg.os, 'geteuid', return_value=0), patch.object(reg, 'PROVIDERS', providers):
            rows = om_doctor.auth_rows()
        self.assertEqual([(r[0], r[1]) for r in rows], [('PASS', 'auth:github'), ('PASS', 'auth:codex')])
        self.assertEqual(len(self.calls), 3)
        for argv, _ in self.calls:
            self.assertEqual(argv[0], '/usr/bin/unshare')
            self.assertIn('--no-new-privs', argv)
            self.assertNotIn('/usr/bin/runuser', argv)

    def test_root_protection_refusal_never_retries_without_confinement(self):
        refused = (1, '', 'unshare: unshare failed: Operation not permitted')
        with patch.object(reg.os, 'geteuid', return_value=0):
            answer = self.probe('codex', refused)
        self.assertEqual(answer.state, reg.NOT_TESTED)
        self.assertEqual(reg.plan_step(reg.row(reg.by_id('codex'), answer))['action'], 'hold')
        self.assertEqual(len(self.calls), 1)
        self.assert_protected_probe(self.calls[0][0], [str(self.tool), 'login', 'status'])

    def test_root_helper_protection_refusal_holds_github_login(self):
        with patch.object(reg.os, 'geteuid', return_value=0):
            answer = self.probe('github', self.github(),
                                (1, '', 'unshare: unshare failed: Operation not permitted'))
        self.assertEqual(answer.state, reg.NOT_TESTED)
        self.assertIsNone(answer.facts['git_credential_helper_gh'])
        self.assertEqual(reg.plan_step(reg.row(reg.by_id('github'), answer))['action'], 'hold')
        self.assertEqual(len(self.calls), 2)
        self.assert_protected_probe(self.calls[1][0],
                                    ['/usr/bin/git', 'config', '--global', '--get-all',
                                     'credential.https://github.com.helper'])

    def test_github_identity_helper_and_env_override(self):
        os.environ['GH_TOKEN'] = 'SENTINEL_TOKEN_63'
        os.environ['GITHUB_TOKEN'] = 'lower-precedence'
        os.environ['ORCA_SECRET'] = 'discard'
        answer = self.probe('github', self.github(), (0, '!/usr/bin/gh auth git-credential\n', ''))
        self.assertEqual(answer.state, reg.AUTHENTICATED)
        self.assertEqual(answer.identity, core.GITHUB_USER)
        self.assertEqual(answer.source, 'GH_TOKEN env override')
        self.assertTrue(answer.facts['git_credential_helper_gh'])
        self.assertEqual(self.calls[0][0][1:], ['auth', 'status', '--json', 'hosts'])
        self.assertNotIn('SENTINEL_TOKEN_63', repr(self.calls[0][0]))
        self.assertNotIn('SENTINEL_TOKEN_63', repr(reg.row(reg.by_id('github'), answer)))
        answer = self.probe('github', self.github('someone-else'), (1, '', ''))
        self.assertEqual(answer.state, reg.WRONG_IDENTITY)
        self.assertFalse(answer.facts['git_credential_helper_gh'])

    def test_gh_json_zero_exit_does_not_hide_invalid_or_outage(self):
        for message, expected in [('invalid token', reg.TOKEN_INVALID), ('session expired', reg.REAUTH_REQUIRED),
                                  ('network timeout', reg.UNREACHABLE)]:
            with self.subTest(message):
                answer = self.probe('github', self.github(state='failure', error=message))
                self.assertEqual(answer.state, expected)
        self.assertEqual(self.probe('github', (0, '{"hosts":{}}', '')).state, reg.MISSING)

    def test_review_auth_failures_ignore_outage_ids_and_identity(self):
        for message in (
                'GET /v2/account: 401 Unauthorized (request id: 3f503b28-3dc6-4a1c-819c-34c8c6e879af)',
                'GET /v2/account: 401 Unauthorized (request id: 3f123b28-3dc6-4a1c-819c-34c8c6e879af)',
                'HTTP 401 Unauthorized, trace id: 00504abc'):
            with self.subTest(message=message):
                self.assertEqual(reg._state(1, message), reg.TOKEN_INVALID)
        answer = self.probe('github', self.github('dns-user', state='error', error='The token is invalid.'))
        self.assertEqual(answer.state, reg.TOKEN_INVALID)
        for login in ('dns-user', 'timeout-user', 'network-user'):
            self.assertEqual(self.probe('github', self.github(login, state='error')).state, reg.TOKEN_INVALID)
        self.assertEqual(self.probe('github', self.github(state='timeout')).state, reg.UNREACHABLE)
        self.assertEqual(reg._state(1, 'request id: abc503def504, status unknown'), reg.NOT_TESTED)
        self.assertEqual(reg._state(1, 'request id: abc401def403, status unknown'), reg.NOT_TESTED)
        for message, expected in [('expired after network timeout', reg.REAUTH_REQUIRED),
                                  ('invalid credential; DNS unreachable', reg.TOKEN_INVALID),
                                  ('HTTP status 403; bad gateway', reg.POLICY_DENIED)]:
            self.assertEqual(reg._state(1, message), expected)

    def test_structured_error_does_not_classify_identity_fields(self):
        answer = self.probe('vercel', (1, '{"username":"dns-user","requestId":"HTTP 503","error":{"message":"unknown failure"}}', ''))
        self.assertEqual(answer.state, reg.NOT_TESTED)

    def test_invalid_response_parse_errors_are_not_credential_rejections(self):
        self.write_neon()
        cases = [
            ('vercel', 'Error: invalid json response body at https://api.vercel.com/v2/user reason: Unexpected token < in JSON at position 0', reg.NOT_TESTED),
            ('doctl', "Error: invalid character '<' looking for beginning of value", reg.NOT_TESTED),
            ('neon-account', 'ERROR: upstream connect error: invalid response from proxy (network unreachable)', reg.UNREACHABLE),
        ]
        for provider, message, expected in cases:
            with self.subTest(provider=provider):
                answers = [(1, '', message)]
                if provider == 'doctl':
                    answers.insert(0, (0, f'{DOCTL_CONTEXT} (current)\n', ''))
                answer = self.probe(provider, *answers)
                self.assertEqual(answer.state, expected)
                step = reg.plan_step(reg.row(reg.by_id(provider), answer))
                self.assertEqual(step['action'], 'hold')
                self.assertEqual(step['command'], '')

    def test_credential_rejection_phrases_win_over_outage_words(self):
        for message in ('invalid token', 'invalid API key', 'invalid api_key', 'invalid api-key',
                        'invalid credentials', 'invalid session', 'The token in hosts.yml is invalid.',
                        'bad credentials', '401 Unauthorized'):
            with self.subTest(message=message):
                self.assertEqual(reg._state(1, message + '; network unreachable'), reg.TOKEN_INVALID)
        self.assertEqual(reg._state(1, 'The token in hosts.yml has expired; DNS timeout'), reg.REAUTH_REQUIRED)

    def test_github_helper_gap_with_env_override_still_plans_setup_only(self):
        for key in ('GH_TOKEN', 'GITHUB_TOKEN'):
            with self.subTest(key=key), patch.dict(os.environ, {key: 'SENTINEL_TOKEN_63'}, clear=True):
                answer = self.probe('github', self.github(), (1, '', ''))
                r = reg.row(reg.by_id('github'), answer)
                step = reg.plan_step(r)
                self.assertEqual(answer.state, reg.POLICY_DENIED)
                self.assertEqual(step['action'], 'repair')
                self.assertEqual(step['command'], 'gh auth setup-git --hostname github.com')
                self.assertFalse(step['owner_interaction'])
                self.assertNotIn('SENTINEL_TOKEN_63', repr((r, step)))

    def test_unreadable_github_helper_is_unknown_and_never_plans_setup(self):
        for failure in (subprocess.TimeoutExpired('git', 20, output='SENTINEL_TOKEN_63'),
                        OSError('SENTINEL_TOKEN_63'), (128, '', 'cannot read config SENTINEL_TOKEN_63'),
                        (1, '', 'permission denied SENTINEL_TOKEN_63')):
            with self.subTest(failure=type(failure).__name__):
                answer = self.probe('github', self.github(), failure)
                r = reg.row(reg.by_id('github'), answer)
                step = reg.plan_step(r)
                self.assertEqual(answer.state, reg.NOT_TESTED)
                self.assertIsNone(answer.facts['git_credential_helper_gh'])
                self.assertEqual(step['action'], 'hold')
                self.assertEqual(step['command'], '')
                self.assertIn('omctl auth check', r['next'])
                self.assertNotIn('SENTINEL_TOKEN_63', repr((r, step)))

    def test_not_tested_next_is_diagnostic_for_every_provider(self):
        for provider in reg.PROVIDERS:
            with self.subTest(provider=provider.id):
                r = reg.row(provider, reg.Status(provider.id, reg.NOT_TESTED))
                step = reg.plan_step(r)
                self.assertEqual(step['action'], 'hold')
                self.assertEqual(step['command'], '')
                self.assertNotIn('login', r['next'])
                self.assertNotIn('auth add', r['next'])
                self.assertNotIn('auth heal apply', r['next'])
                if provider.id == 'hermes-codex':
                    self.assertIn('sudo omctl host hermes status', r['next'])
                elif not r['verifiable']:
                    self.assertIn('Not verifiable without a model session', r['next'])
                else:
                    self.assertIn('omctl auth check', r['next'])

    def test_outage_and_parse_pages_never_read_as_credential_rejections(self):
        # Delta-2 review E1: node-fetch and native fetch on Node 24 report an HTML outage page as
        # "... is not valid JSON"; Go reports "invalid character '<'". None is a login fault.
        for message in ('invalid json response body at https://api.vercel.com/v2/user reason: '
                        'Unexpected token \'<\', "<!DOCTYPE "... is not valid JSON',
                        'SyntaxError: Unexpected token \'<\', "<!DOCTYPE "... is not valid JSON',
                        'Unexpected token < in JSON at position 0',
                        "invalid character '<' looking for beginning of value",
                        'proxy error: upstream returned an invalid response; service unavailable',
                        # Delta-3 review N2: a "key" that is not a credential.
                        'crypto/aes: invalid key size 5', 'invalid key-value pair "x", expected key=value',
                        'invalid key character after whitespace: x', 'invalid key or type',
                        'RangeError: Invalid key length',
                        "TypeError [ERR_INVALID_ARG_VALUE]: The argument 'key' is invalid. Received undefined"):
            with self.subTest(message=message):
                self.assertNotEqual(reg._state(1, message), reg.TOKEN_INVALID)

    def test_qualified_credential_rejections_are_token_invalid(self):
        # Delta-2 review E2: qualifiers between "invalid" and the credential noun.
        for message in ('Invalid API token', 'Invalid API Token', 'Invalid access token', 'invalid OAuth token',
                        'invalid authentication token', 'The token provided is invalid',
                        'The specified token is not valid.', 'Error: invalid bearer token; request id 503',
                        # Delta-3 review N1: Vercel's own message for a rejected VERCEL_TOKEN.
                        'The token provided via VERCEL_TOKEN environment variable is not valid. '
                        'Please provide a valid token.'):
            with self.subTest(message=message):
                self.assertEqual(reg._state(1, message), reg.TOKEN_INVALID)

    def test_claude_billing_override_reports_verified_stored_source_and_allows_repair(self):
        os.environ['ANTHROPIC_API_KEY'] = 'SENTINEL_TOKEN_63'
        for native, expected in [
                ((0, '{"loggedIn":true,"authMethod":"claude.ai"}', ''), reg.AUTHENTICATED),
                ((1, '{"loggedIn":false}', ''), reg.MISSING),
                ((1, '', '401 Unauthorized'), reg.TOKEN_INVALID),
                ((1, '', 'session expired'), reg.REAUTH_REQUIRED)]:
            with self.subTest(state=expected):
                answer = self.probe('claude', native)
                r = reg.row(reg.by_id('claude'), answer)
                step = reg.plan_step(r)
                self.assertEqual(answer.state, expected)
                self.assertEqual(answer.source, '~/.local/state/claude/.credentials.json')
                self.assertTrue(answer.facts['anthropic_api_key_override'])
                self.assertIn('ignored by this probe', answer.detail)
                self.assertNotIn('ANTHROPIC_API_KEY', self.calls[-1][1]['env'])
                self.assertEqual(step['action'], 'skip' if expected == reg.AUTHENTICATED else 'repair')
                self.assertNotIn('SENTINEL_TOKEN_63', repr((r, step)))

    def test_github_missing_helper_is_unhealthy_with_setup_only_plan(self):
        import om_auth_heal as heal
        for helper in ('', '!/usr/bin/gh auth git-credential\n!/usr/bin/other-helper\n'):
            answer = self.probe('github', self.github(), (0, helper, ''))
            self.assertEqual(answer.state, reg.POLICY_DENIED)
            r = reg.row(reg.by_id('github'), answer)
            step = heal.plan_step(r)
            self.assertFalse(r['healthy'])
            self.assertEqual(step['action'], 'repair')
            self.assertEqual(step['command'], 'gh auth setup-git --hostname github.com')
            self.assertFalse(step['device_flow'])
            self.assertFalse(step['needs_tty'])

    def test_vercel_and_claude_env_override_source_hold_and_next(self):
        import om_auth_heal as heal
        for provider, key in [('vercel', 'VERCEL_TOKEN'), ('claude', 'CLAUDE_CODE_OAUTH_TOKEN'),
                              ('claude', 'ANTHROPIC_AUTH_TOKEN')]:
            with self.subTest(key=key), patch.dict(os.environ, {key: 'SENTINEL_TOKEN_63'}, clear=True):
                answer = self.probe(provider, (1, '', '401 Unauthorized'))
                self.assertEqual(answer.source, key + ' env override')
                r = reg.row(reg.by_id(provider), answer)
                self.assertEqual(heal.plan_step(r)['action'], 'hold')
                self.assertIn(key, r['next'])
                self.assertNotIn('auth heal apply', r['next'])
                self.assertNotIn('SENTINEL_TOKEN_63', repr(r))
        os.environ['VERCEL_TOKEN'] = 'SENTINEL_TOKEN_63'
        self.assertEqual(self.probe('vercel', (0, '{"username":"fixture-vercel"}', '')).source, 'VERCEL_TOKEN env override')
        os.environ.clear()
        os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'SENTINEL_TOKEN_63'
        self.assertEqual(self.probe('claude', (0, '{"loggedIn":true,"authMethod":"oauth_token"}', '')).state,
                         reg.AUTHENTICATED)

    def test_held_rows_next_matches_owner_procedure(self):
        import om_auth_heal as heal
        for provider, state in [('hermes-codex', reg.MISSING), ('hermes-codex', reg.NOT_TESTED),
                                ('junie', reg.NOT_TESTED)]:
            r = reg.row(reg.by_id(provider), reg.Status(provider, state))
            self.assertEqual(heal.plan_step(r)['action'], 'hold')
            self.assertTrue(r['next'])
            self.assertNotIn('auth heal apply', r['next'])
            if provider == 'hermes-codex' and state == reg.MISSING:
                self.assertEqual(r['next'], 'omctl host hermes chat -- auth add openai-codex')

    def test_codex_masks_api_key_output_and_forces_canonical_home(self):
        os.environ['CODEX_HOME'] = '/runtime/orca'
        answer = self.probe('codex', (0, '', 'Logged in using ChatGPT'))
        self.assertEqual(answer.state, reg.AUTHENTICATED)
        answer = self.probe('codex', (0, '', 'Logged in using an API key SENTINEL_TOKEN_63'))
        self.assertEqual(answer.state, reg.POLICY_DENIED)
        self.assertNotIn('SENTINEL_TOKEN_63', repr(answer))
        self.assertEqual(self.probe('codex', (1, '', 'Not logged in')).state, reg.MISSING)

    def test_vercel_native_json_and_noninteractive_flag(self):
        answer = self.probe('vercel', (0, '{"username":"fixture-vercel","email":"private@example.test"}', ''))
        self.assertEqual(answer.state, reg.AUTHENTICATED)
        self.assertEqual(answer.identity, 'fixture-vercel')
        self.assertNotIn('private@example.test', repr(answer))
        self.assertIn('--non-interactive', self.calls[-1][0])
        self.assertEqual(self.probe('vercel', (1, '{"loggedIn":false}', '')).state, reg.MISSING)

    def test_failure_classification_and_no_raw_error_output(self):
        for message, expected in [('Token expired', reg.REAUTH_REQUIRED), ('401 Unauthorized', reg.TOKEN_INVALID),
                ('503 Service unavailable', reg.UNREACHABLE), ('getaddrinfo ENOTFOUND', reg.UNREACHABLE),
                ('403 Forbidden', reg.POLICY_DENIED), ('unknown error', reg.NOT_TESTED)]:
            with self.subTest(message):
                answer = self.probe('vercel', (1, '', message + ' SENTINEL_TOKEN_63'))
                self.assertEqual(answer.state, expected)
                self.assertNotIn('SENTINEL_TOKEN_63', repr(answer))
        timeout = subprocess.TimeoutExpired('cli', 20, output='SENTINEL_TOKEN_63')
        self.assertEqual(self.probe('vercel', timeout).state, reg.UNREACHABLE)

    def test_missing_cli_and_permission_refusal(self):
        self.tool.unlink()
        answer = self.probe('codex')
        self.assertEqual(answer.state, reg.BLOCKED)
        self.assertEqual(self.calls, [])
        self.tool.touch()
        self.assertEqual(self.probe('codex', PermissionError('denied SENTINEL_TOKEN_63')).state, reg.NOT_TESTED)

    def test_doctl_context_and_active_status_without_email_or_team(self):
        self.assertEqual(self.probe('doctl', (0, f'other-{DOCTL_CONTEXT}\n', '')).state, reg.MISSING)
        answer = self.probe('doctl', (0, f'default\n{DOCTL_CONTEXT} (current)\n', ''),
                            (0, '[{"status":"active","email":"SENTINEL_TOKEN_63","team":{"name":"private"}}]', ''))
        self.assertEqual(answer.state, reg.AUTHENTICATED)
        self.assertEqual(answer.identity, DOCTL_CONTEXT)
        self.assertEqual(answer.facts, {'account_status': 'active'})
        self.assertEqual(self.calls[-1][0][1:], ['account', 'get', '--context', DOCTL_CONTEXT, '-o', 'json'])

    def test_doctl_environment_override_is_reported_without_its_value(self):
        os.environ['DIGITALOCEAN_ACCESS_TOKEN'] = 'SENTINEL_TOKEN_63'
        answer = self.probe('doctl', (0, f'{DOCTL_CONTEXT}\n', ''), (1, '', '401 Unauthorized SENTINEL_TOKEN_63'))
        self.assertEqual(answer.state, reg.TOKEN_INVALID)
        self.assertEqual(answer.source, 'DIGITALOCEAN_ACCESS_TOKEN env override')
        self.assertNotIn('SENTINEL_TOKEN_63', repr(answer))

    def write_neon(self, org=False):
        directory = self.home / '.config/neon'
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ('org-main.env' if org else 'account.env')
        path.write_text('NEON_API_KEY=SENTINEL_TOKEN_63_' + 'x'*20)
        path.chmod(0o600)
        (directory / 'default-org').write_text('org-example')
        (directory / 'default-org').chmod(0o600)

    def test_neon_missing_key_never_reaches_browser_cli(self):
        self.assertEqual(self.probe('neon-account').state, reg.MISSING)
        self.assertEqual(self.calls, [])

    def test_neon_account_and_org_separate_reads_child_env_only(self):
        for org, provider in [(False, 'neon-account'), (True, 'neon-org')]:
            self.write_neon(org)
            answer = self.probe(provider, (0, '{"credential":"SENTINEL_TOKEN_63"}', ''))
            self.assertEqual(answer.state, reg.AUTHENTICATED)
            argv, kw = self.calls[-1]
            self.assertNotIn('SENTINEL_TOKEN_63', repr(argv))
            self.assertTrue(kw['env']['NEON_API_KEY'].startswith('SENTINEL_TOKEN_63'))
            self.assertNotIn('NEON_API_KEY', os.environ)
            self.assertEqual(argv[1:3], ['projects', 'list'] if org else ['me', '-o'])
            self.assertIn('--no-analytics', argv)
            self.assertNotIn('SENTINEL_TOKEN_63', repr(answer))
        (self.home / '.config/neon/default-org').unlink()
        self.assertEqual(self.probe('neon-org').state, reg.BLOCKED)

    def test_unsafe_neon_file_and_root_owner_check(self):
        self.write_neon()
        (self.home / '.config/neon/account.env').chmod(0o644)
        self.assertEqual(self.probe('neon-account').state, reg.BLOCKED)
        self.assertEqual(self.calls, [])
        with patch.object(reg.os, 'geteuid', return_value=0), \
             patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=1234)), \
             patch.object(auth, 'load_neon', return_value='SENTINEL_TOKEN_63') as load:
            self.assertEqual(self.probe('neon-account', (0, '{}', '')).state, reg.AUTHENTICATED)
        self.assertEqual(load.call_args.kwargs, {'owner_uid': 1234})
        self.assert_protected_probe(self.calls[-1][0], [str(self.tool), 'me', '-o', 'json', '--no-analytics'])
        self.assertNotIn('SENTINEL_TOKEN_63', repr(self.calls[-1][0]))

    def test_claude_subscription_ignores_billing_override(self):
        os.environ['ANTHROPIC_API_KEY'] = 'SENTINEL_TOKEN_63'
        answer = self.probe('claude', (0, '{"loggedIn":true,"authMethod":"claude.ai","email":"private"}', ''))
        self.assertEqual(answer.state, reg.AUTHENTICATED)
        self.assertTrue(answer.facts['anthropic_api_key_override'])
        self.assertIn('billing', answer.detail)
        self.assertNotIn('ANTHROPIC_API_KEY', self.calls[-1][1]['env'])
        self.assertEqual(self.calls[-1][1]['env']['CLAUDE_CONFIG_DIR'], str(self.home / '.local/state/claude'))
        self.assertEqual(self.probe('claude', (0, '{"loggedIn":true,"authMethod":"api_key"}', '')).state, reg.POLICY_DENIED)
        self.assertEqual(self.probe('claude', (1, '{"loggedIn":false}', '')).state, reg.MISSING)

    def test_junie_explicit_mode_never_fetches_secret_or_runs_session(self):
        self.assertEqual(self.probe('junie').state, reg.NOT_TESTED)
        path = self.home / '.config/om/auth.json'
        path.parent.mkdir(parents=True)
        path.write_text('{"junie_mode":"token"}')
        path.chmod(0o600)
        with patch('om_secrets.main', side_effect=AssertionError('CE secrets unavailable')):
            answer = self.probe('junie')
        self.assertEqual(answer.source, 'token mode')
        self.assertEqual(answer.facts['repair_state'], reg.BLOCKED)
        self.assertEqual(self.calls, [])
        path.chmod(0o644)
        self.assertEqual(self.probe('junie').state, reg.BLOCKED)

    def test_hermes_scope_uninspectable_presence_never_proves_authenticated(self):
        import om_hermes_paths as hp
        home = self.home / 'hermes'
        state = home / '.hermes'
        state.mkdir(parents=True)
        with patch.object(reg, 'applicable', return_value=True), patch.object(hp, 'HOME', home), \
             patch.object(hp, 'HERMES_HOME', state), patch.object(reg.os, 'access', return_value=False):
            self.assertEqual(self.probe('hermes-codex').state, reg.NOT_TESTED)
        with patch.object(reg, 'applicable', return_value=True), patch.object(hp, 'HOME', home), \
             patch.object(hp, 'HERMES_HOME', state):
            self.assertEqual(self.probe('hermes-codex').state, reg.MISSING)
            (state / 'auth.json').touch()
            answer = self.probe('hermes-codex')
            self.assertEqual(answer.state, reg.NOT_TESTED)
            self.assertTrue(answer.facts['codex_login_present'])
        with patch.object(reg, 'applicable', return_value=False):
            answer = self.probe('hermes-codex')
            self.assertEqual(answer.state, reg.NA)
            self.assertFalse(answer.applicable)
        self.assertEqual(self.calls, [])

    def test_public_selected_fields_sanitized_and_exceptions_do_not_relay_output(self):
        os.environ['GH_TOKEN'] = 'SENTINEL_TOKEN_63'
        with patch.dict(reg._ADAPTERS, {'github': lambda p: reg.Status(p.id, reg.AUTHENTICATED,
                identity='SENTINEL_TOKEN_63', detail='token SENTINEL_TOKEN_63', facts={'sample': 'SENTINEL_TOKEN_63'})}):
            self.assertNotIn('SENTINEL_TOKEN_63', repr(self.probe('github')))
        with patch.dict(reg._ADAPTERS, {'github': lambda p: (_ for _ in ()).throw(ValueError('SENTINEL_TOKEN_63'))}):
            answer = self.probe('github')
        self.assertNotIn('SENTINEL_TOKEN_63', repr(answer))
        self.assertEqual(answer.state, reg.NOT_TESTED)


class RootAuthFileTests(unittest.TestCase):
    """Real descriptor reads over disposable files; root, accounts and native CLIs are fake."""

    @contextlib.contextmanager
    def fixture(self, provider='neon-account'):
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp) / 'home'
            cli = pathlib.Path(temp) / 'cli';cli.touch()
            initial = 'test_only_initial_' + 'x' * 32
            replacement = 'test_only_replacement_' + 'y' * 32
            if provider == 'junie':
                path = home / '.config/om/auth.json'
                original_text, donor_text = '{"junie_mode":"account"}', '{"junie_mode":"token"}'
            else:
                path = home / '.config/neon/account.env'
                original_text, donor_text = 'NEON_API_KEY=' + initial, 'NEON_API_KEY=' + replacement
            path.parent.mkdir(parents=True)
            if provider == 'neon-org':
                (path.parent / 'org-main.env').write_text(original_text)
                (path.parent / 'org-main.env').chmod(0o600)
                path = path.with_name('default-org')
                original_text, donor_text = 'org-original', 'org-replacement'
            path.write_text(original_text);path.chmod(0o600)
            donor = pathlib.Path(temp) / 'donor' / path.name
            donor.parent.mkdir();donor.write_text(donor_text);donor.chmod(0o644)
            calls = []
            def native(ident, args, env=None):
                calls.append((ident, args, env))
                return 0, '{}', ''
            with patch.object(reg, 'HOME', home), patch.object(reg, 'executable', return_value=str(cli)), \
                 patch.object(reg.os, 'geteuid', return_value=0), \
                 patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=os.getuid())), \
                 patch.dict(os.environ, {}, clear=True), patch.object(reg, '_run', side_effect=native):
                yield path, donor, calls, initial, replacement

    def assert_original(self, provider, answer, calls, initial, replacement):
        self.assertEqual(answer.state, reg.NOT_TESTED if provider == 'junie' else reg.AUTHENTICATED)
        if provider == 'junie':
            self.assertEqual(answer.facts['mode'], 'account');self.assertEqual(calls, [])
        else:
            self.assertEqual(len(calls), 1)
            _, args, env = calls[0]
            self.assertEqual(env['NEON_API_KEY'], initial)
            if provider == 'neon-org':
                self.assertEqual(answer.identity, 'org-original')
                self.assertIn('org-original', args);self.assertNotIn('org-replacement', args)
            self.assertNotIn(initial, repr(args));self.assertNotIn(replacement, repr(args))
        self.assertNotIn(initial, repr(answer));self.assertNotIn(replacement, repr(answer))
        self.assertNotIn('NEON_API_KEY', os.environ)

    def test_root_leaf_and_parent_links_before_open_refuse(self):
        for provider in ('neon-account', 'neon-org', 'junie'):
            for component in ('leaf', 'parent'):
                with self.subTest(provider=provider, component=component), self.fixture(provider) as fixture:
                    path, donor, calls, _, _ = fixture
                    real_open = os.open
                    swapped = []
                    def swap(name, flags, *args, **kwargs):
                        if name == (path.name if component == 'leaf' else path.parent.name) and not swapped:
                            swapped.append(True)
                            if component == 'leaf':
                                path.unlink();path.symlink_to(donor)
                            else:
                                path.parent.rename(path.parent.with_name('checked-directory'))
                                path.parent.symlink_to(donor.parent, target_is_directory=True)
                        return real_open(name, flags, *args, **kwargs)
                    with patch.object(auth.os, 'open', side_effect=swap):
                        answer = reg.probe(reg.by_id(provider))
                    self.assertTrue(swapped)
                    self.assertEqual(answer.state, reg.BLOCKED);self.assertEqual(calls, [])

    def test_root_parent_replacement_after_directory_open_retains_original(self):
        with self.fixture() as (path, donor, calls, initial, replacement):
            real_open = os.open
            swapped = []
            def swap(name, flags, *args, **kwargs):
                fd = real_open(name, flags, *args, **kwargs)
                if name == path.parent.name and not swapped:
                    swapped.append(True)
                    path.parent.rename(path.parent.with_name('checked-directory'))
                    path.parent.symlink_to(donor.parent, target_is_directory=True)
                return fd
            with patch.object(auth.os, 'open', side_effect=swap):
                answer = reg.probe(reg.by_id('neon-account'))
            self.assertTrue(swapped)
            self.assert_original('neon-account', answer, calls, initial, replacement)

    def test_root_replacements_after_fstat_retain_validated_inode(self):
        for provider in ('neon-account', 'neon-org', 'junie'):
            for replacement_kind in ('leaf-link', 'parent-link', 'wrong-mode', 'wrong-owner'):
                with self.subTest(provider=provider, replacement=replacement_kind), self.fixture(provider) as fixture:
                    path, donor, calls, initial, replacement = fixture
                    original_inode, donor_inode = path.stat().st_ino, donor.stat().st_ino
                    real_fstat = os.fstat
                    swapped = []
                    if replacement_kind == 'wrong-owner':donor.chmod(0o600)
                    def swap(fd):
                        info = real_fstat(fd)
                        if info.st_ino == original_inode and not swapped:
                            swapped.append(True)
                            if replacement_kind == 'parent-link':
                                path.parent.rename(path.parent.with_name('checked-directory'))
                                path.parent.symlink_to(donor.parent, target_is_directory=True)
                            elif replacement_kind == 'leaf-link':
                                path.unlink();path.symlink_to(donor)
                            else:
                                donor.replace(path)
                        if info.st_ino == donor_inode and replacement_kind == 'wrong-owner':
                            # Simulate foreign ownership of this fixture inode; no chown or root required.
                            return SimpleNamespace(st_uid=os.getuid()+1, st_mode=info.st_mode,
                                                   st_nlink=info.st_nlink, st_size=info.st_size)
                        return info
                    with patch.object(auth.os, 'fstat', side_effect=swap):
                        answer = reg.probe(reg.by_id(provider))
                    self.assertTrue(swapped)
                    self.assert_original(provider, answer, calls, initial, replacement)

    def test_root_regular_replacement_before_open_validates_replacement(self):
        for provider in ('neon-account', 'neon-org', 'junie'):
            for invalid in ('mode', 'owner'):
                with self.subTest(provider=provider, invalid=invalid), self.fixture(provider) as fixture:
                    path, donor, calls, _, _ = fixture
                    real_open, real_fstat = os.open, os.fstat
                    donor_inode = donor.stat().st_ino
                    swapped = []
                    if invalid == 'owner':donor.chmod(0o600)
                    def swap(name, flags, *args, **kwargs):
                        if name == path.name and not swapped:
                            swapped.append(True);donor.replace(path)
                        return real_open(name, flags, *args, **kwargs)
                    def ownership(fd):
                        info = real_fstat(fd)
                        if info.st_ino == donor_inode and invalid == 'owner':
                            return SimpleNamespace(st_uid=os.getuid()+1, st_mode=info.st_mode,
                                                   st_nlink=info.st_nlink, st_size=info.st_size)
                        return info
                    with patch.object(auth.os, 'open', side_effect=swap), \
                         patch.object(auth.os, 'fstat', side_effect=ownership):
                        answer = reg.probe(reg.by_id(provider))
                    self.assertTrue(swapped)
                    self.assertEqual(answer.state, reg.BLOCKED);self.assertEqual(calls, [])

    def test_root_unsafe_file_types_modes_owners_links_and_sizes_refuse_before_read(self):
        for provider in ('neon-account', 'neon-org', 'junie'):
            for invalid in ('mode', 'owner', 'leaf-link', 'parent-link', 'hardlink', 'fifo', 'directory', 'size'):
                with self.subTest(provider=provider, invalid=invalid), self.fixture(provider) as fixture:
                    path, donor, calls, _, _ = fixture
                    # A valid target still cannot be reached through a leaf or parent link.
                    if invalid in ('leaf-link', 'parent-link'):donor.chmod(0o600)
                    if invalid == 'mode':path.chmod(0o644)
                    elif invalid == 'leaf-link':path.unlink();path.symlink_to(donor)
                    elif invalid == 'parent-link':
                        path.parent.rename(path.parent.with_name('checked-directory'))
                        path.parent.symlink_to(donor.parent, target_is_directory=True)
                    elif invalid == 'hardlink':os.link(path, path.with_name('second-link'))
                    elif invalid == 'fifo':path.unlink();os.mkfifo(path, 0o600)
                    elif invalid == 'directory':path.unlink();path.mkdir(mode=0o700)
                    elif invalid == 'size':path.write_text('x' * (auth.MAX_AUTH_FILE+1))
                    # The org key is read before its selector; track reads of the unsafe inode only.
                    original_fstat, real_read = os.fstat, os.read
                    invalid_inode = path.stat().st_ino
                    unsafe_reads = []
                    def read(fd, count):
                        if original_fstat(fd).st_ino == invalid_inode:unsafe_reads.append(True)
                        return real_read(fd, count)
                    with patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=os.getuid()+(invalid=='owner'))), \
                         patch.object(auth.os, 'read', side_effect=read):
                        answer = reg.probe(reg.by_id(provider))
                    self.assertEqual(answer.state, reg.BLOCKED);self.assertEqual(calls, [])
                    self.assertEqual(unsafe_reads, [])


class AuthRegistryGithubUserTests(unittest.TestCase):
    def test_github_provider_expected_identity_uses_github_user_while_uid_keeps_linux_owner(self):
        import importlib
        import om_core as core

        try:
            with patch.object(core, 'OWNER', 'alex'), patch.object(core, 'GITHUB_USER', 'alex-dev'):
                reloaded = importlib.reload(reg)
                self.assertEqual(reloaded.GITHUB_OWNER, 'alex-dev')
                gh_provider = reloaded.by_id('github')
                self.assertEqual(gh_provider.expected_identity, 'alex-dev')

                for login, expected_state in (
                    ('alex-dev', reloaded.AUTHENTICATED),
                    ('alex', reloaded.WRONG_IDENTITY),
                    ('Alex-Dev', reloaded.WRONG_IDENTITY),
                    ('other-dev', reloaded.WRONG_IDENTITY),
                ):
                    with self.subTest(login=login):
                        gh_json = json.dumps({'hosts': {'github.com': [{'active': True, 'state': 'success', 'login': login}]}})
                        git_done = SimpleNamespace(returncode=0, stdout='!/usr/bin/gh auth git-credential\n', stderr='')
                        with patch.object(reloaded, '_run', return_value=(0, gh_json, '')), \
                                patch.object(reloaded.subprocess, 'run', return_value=git_done), \
                                patch.dict(os.environ, {}, clear=True):
                            status = reloaded._github(gh_provider)
                        self.assertEqual(status.state, expected_state)

                with patch.object(reloaded.os, 'geteuid', return_value=0), \
                        patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=1234)) as pwnam:
                    self.assertEqual(reloaded._file_owner_uid(), 1234)
                pwnam.assert_called_once_with('alex')
        finally:
            importlib.reload(reg)


if __name__ == '__main__':
    unittest.main()
