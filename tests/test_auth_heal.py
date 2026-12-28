"""Mocked owner-terminal healing, including partial and interrupted device flows."""
import contextlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support
import om_auth_heal as heal
import om_auth_registry as reg
import om_context
import om_core as c
from omctl import cli, model


def payload(states):
    rows = [reg.row(p, reg.Status(p.id, states.get(p.id, reg.AUTHENTICATED), required=p.applicability == reg.REQUIRED))
            for p in reg.PROVIDERS]
    return {'schema': reg.CHECK_SCHEMA, 'providers': rows, 'summary': reg.summary(rows)}


class PlanTests(unittest.TestCase):
    def test_healthy_skip_repair_and_unknown_hold(self):
        report = heal.plan(payload({'github': reg.WRONG_IDENTITY, 'codex': reg.REAUTH_REQUIRED,
                                  'vercel': reg.UNREACHABLE, 'junie': reg.MISSING}))
        self.assertEqual(report['schema'], 'ce-auth-heal/v1')
        self.assertEqual(report['summary']['repair'], ['github', 'codex'])
        self.assertEqual(report['summary']['hold'], ['vercel', 'junie'])
        self.assertIn('doctl', report['summary']['skip'])
        self.assertIn('outage', next(s['reason'] for s in report['steps'] if s['id'] == 'vercel'))
        for state in (reg.NOT_TESTED, reg.BLOCKED, reg.POLICY_DENIED):
            report = heal.plan(payload({'codex': state}))
            self.assertEqual(report['summary']['repair'], [])

    def test_env_override_is_held_for_owner_review(self):
        check = payload({'github': reg.TOKEN_INVALID})
        check['providers'][0]['source'] = 'GH_TOKEN env override'
        step = heal.plan(check)['steps'][0]
        self.assertEqual(step['action'], 'hold')
        self.assertIn('environment', step['reason'])

    def test_check_and_plan_envelopes_and_exit_codes(self):
        for verb, schema in [('check', reg.CHECK_SCHEMA), ('heal', reg.HEAL_SCHEMA)]:
            with patch.object(reg, 'check', return_value=payload({'vercel': reg.REAUTH_REQUIRED})), \
                 contextlib.redirect_stdout(io.StringIO()) as output, \
                 patch.object(heal, 'repair_provider', side_effect=AssertionError('plan must not repair')):
                self.assertEqual(heal.main([verb, '--json']), 1)
            result = json.loads(output.getvalue())
            self.assertEqual(result['data']['schema'], schema)
            self.assertEqual(result['command'], 'auth ' + verb)
        with patch.object(reg, 'check', return_value=payload({})), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(heal.main(['check']), 0)

    def test_commands_and_safe_planner_contract(self):
        self.assertIn(('auth', 'heal'), cli._SAFE_PLANNERS)
        for words in (['auth', 'check', '--json'], ['auth', 'heal'], ['auth', 'heal', 'apply']):
            spec, _ = cli.resolve(words, 'dev')
            self.assertEqual(spec.path, tuple(words[:2]))


class OwnerTerminalTests(unittest.TestCase):
    def setUp(self):
        self.stdin = SimpleNamespace(isatty=lambda: True)
        self.stdout = SimpleNamespace(isatty=lambda: True)
        self.context = {'cgroup': '0::/user.slice/user-1000.slice/session-4.scope', 'no_new_privileges': 0}
        for p in (patch.object(heal.os, 'getuid', return_value=1000),
                  patch.object(heal.os, 'geteuid', return_value=1000),
                  patch.object(heal.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name=c.OWNER)),
                  patch('pwd.getpwnam', side_effect=AssertionError('no real owner lookup')),
                  patch.object(om_context, 'inspect', return_value=self.context),
                  patch.object(heal.sys, 'stdin', self.stdin), patch.object(heal.sys, 'stdout', self.stdout)):
            p.start()
            self.addCleanup(p.stop)

    def test_direct_owner_login_allowed(self):
        heal.require_owner_terminal()

    def test_no_tty_refused_before_any_probe(self):
        for stream in (self.stdin, self.stdout):
            stream.isatty = lambda: False
            with patch.object(reg, 'check', side_effect=AssertionError('must refuse before inspection')):
                with self.assertRaises(model.Refused):
                    heal.apply()
            stream.isatty = lambda: True

    def test_nnp_orca_workers_hermes_admin_and_ambiguous_refused(self):
        contexts = [(1, '/user.slice/session-4.scope'), (0, '/system.slice/orca-serve.service'),
                    (0, '/om-agent-123.service'), (0, '/om-hermes.service'),
                    (0, '/om-hermes-task-0123456789ab.service'), (0, '/om-admin-123.service'),
                    (0, '/session-4.scope/om-hermes-other.service'),
                    (0, '/unknown'), (None, '/session-4.scope')]
        for nnp, cgroup in contexts:
            with self.subTest(nnp=nnp, cgroup=cgroup):
                self.context.update(no_new_privileges=nnp, cgroup=cgroup)
                with self.assertRaises(model.Refused):
                    heal.require_owner_terminal()

    def test_root_setuid_and_wrong_owner_refused(self):
        for uid, euid, name in ((0, 0, 'root'), (1000, 0, c.OWNER), (1000, 1001, c.OWNER), (1001, 1001, 'other')):
            with patch.object(heal.os, 'getuid', return_value=uid), patch.object(heal.os, 'geteuid', return_value=euid), \
                 patch.object(heal.pwd, 'getpwuid', return_value=SimpleNamespace(pw_name=name)), self.assertRaises(model.Refused):
                heal.require_owner_terminal()

    def test_root_apply_and_direct_repairs_refuse_before_any_inspection_or_command(self):
        with tempfile.TemporaryDirectory() as home, patch.object(reg, 'HOME', pathlib.Path(home)), \
             patch.dict(os.environ, {}, clear=True), patch.object(heal.os, 'geteuid', return_value=0), \
             patch.object(reg, 'check') as check, patch.object(heal, 'apply_lock') as lock, \
             patch.object(heal.subprocess, 'run') as execute, patch('om_auth.main') as login:
            with self.assertRaisesRegex(model.Refused, 'not root'):
                heal.main(['heal', 'apply'])
            for provider in reg.PROVIDERS:
                with self.subTest(provider=provider.id), self.assertRaisesRegex(model.Refused, 'not root'):
                    heal.repair_provider(provider)
        check.assert_not_called();lock.assert_not_called();execute.assert_not_called();login.assert_not_called()

    def test_unmapped_uid_is_a_refusal(self):
        with patch.object(heal.pwd, 'getpwuid', side_effect=KeyError('not found')), self.assertRaises(model.Refused):
            heal.require_owner_terminal()


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.ran = []
        for p in (patch.object(heal, 'require_owner_terminal'), patch.object(reg, 'HOME', self.home),
                  patch('pwd.getpwnam', side_effect=AssertionError('no real owner lookup')),
                  patch.object(reg, 'executable', side_effect=lambda id: str(self.home / id)),
                  patch.dict(os.environ, {}, clear=True), patch.object(heal.subprocess, 'run', side_effect=self.mock_run)):
            p.start()
            self.addCleanup(p.stop)

    def mock_run(self, argv, **kw):
        self.ran.append((argv, kw))
        self.assertNotIn('stdin', kw)  # inherits the real terminal for one flow at a time
        self.assertNotIn('stdout', kw)
        self.assertNotIn('stderr', kw)
        self.assertEqual(kw['env']['BROWSER'], '/usr/bin/true')
        self.assertNotIn('CI', kw['env'])
        self.assertNotIn('SENTINEL_TOKEN_63', repr(argv))
        old = os.umask(0o077)
        os.umask(old)
        self.assertEqual(old, 0o077)
        return subprocess.CompletedProcess(argv, 0)

    def apply(self, initial, final, after, repair=None):
        answers = []
        for p in reg.PROVIDERS:
            if p.id in after:
                answers.extend([reg.Status(p.id, initial[p.id]), reg.Status(p.id, after[p.id])])
        with patch.object(reg, 'check', side_effect=[payload(initial), payload(final)]) as full, \
             patch.object(reg, 'probe', side_effect=answers) as single, \
             contextlib.redirect_stderr(io.StringIO()):
            if repair is None:
                report = heal.apply()
            else:
                with patch.object(heal, 'repair_provider', side_effect=repair):
                    report = heal.apply()
        self.assertEqual(full.call_count, 2)
        self.assertEqual(single.call_count, 2 * len(after))
        return report

    def test_healthy_skip_sequential_reauth_and_post_commands(self):
        states = {'github': reg.WRONG_IDENTITY, 'codex': reg.REAUTH_REQUIRED}
        report = self.apply(states, {}, {'github': reg.AUTHENTICATED, 'codex': reg.AUTHENTICATED})
        self.assertEqual(report['mode'], 'apply')
        self.assertEqual(report['summary']['repaired'], ['github', 'codex'])
        self.assertEqual(report['summary']['repair'], [])
        self.assertEqual([a[0][0].split('/')[-1] for a in self.ran], ['github', 'github', 'codex'])
        self.assertIn('setup-git', self.ran[1][0])
        self.assertIn('--device-auth', self.ran[2][0])
        self.assertNotIn('vercel', [a[0][0].split('/')[-1] for a in self.ran])

    def test_keyboard_interrupt_and_failed_flow_continue_then_final_recheck(self):
        states = {'github': reg.MISSING, 'codex': reg.REAUTH_REQUIRED, 'vercel': reg.TOKEN_INVALID}
        report = self.apply(states, {'github': reg.MISSING, 'codex': reg.REAUTH_REQUIRED},
                            {'github': reg.MISSING, 'codex': reg.REAUTH_REQUIRED, 'vercel': reg.AUTHENTICATED},
                            [KeyboardInterrupt(), 1, 0])
        self.assertEqual(report['summary']['cancelled'], ['github'])
        self.assertEqual(report['summary']['failed'], ['codex'])
        self.assertEqual(report['summary']['repaired'], ['vercel'])
        self.assertEqual(report['summary']['required_unhealthy'], ['github', 'codex'])

    def test_successful_flow_still_unhealthy_and_final_check_authoritative(self):
        report = self.apply({'codex': reg.MISSING}, {'codex': reg.REAUTH_REQUIRED},
                            {'codex': reg.REAUTH_REQUIRED}, [0])
        self.assertEqual(report['summary']['still_unhealthy'], ['codex'])
        with patch.object(heal, 'apply', return_value=report), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(heal.main(['heal', '--json', 'apply']), 1)
        self.assertEqual(json.loads(out.getvalue())['data']['check']['summary']['required_unhealthy'], ['codex'])
        report = self.apply({'codex': reg.MISSING}, {}, {'codex': reg.AUTHENTICATED}, [0])
        with patch.object(heal, 'apply', return_value=report), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(heal.main(['heal', '--json', 'apply']), 0)

    def test_child_sigint_and_provider_exception_are_normalized(self):
        report = self.apply({'github': reg.MISSING, 'codex': reg.MISSING}, {'github': reg.MISSING, 'codex': reg.MISSING},
                            {'github': reg.MISSING, 'codex': reg.MISSING}, [130, ValueError('SENTINEL_TOKEN_63')])
        self.assertEqual(report['summary']['cancelled'], ['github'])
        self.assertEqual(report['summary']['failed'], ['codex'])
        self.assertNotIn('SENTINEL_TOKEN_63', model.dumps(report))

    def test_doctl_post_switch_and_private_permissions(self):
        directory = self.home / '.config/doctl'
        directory.mkdir(parents=True)
        (directory / 'config.yaml').touch()
        heal.repair_provider(reg.by_id('doctl'))
        self.assertEqual(self.ran[-1][0][1:], ['auth', 'switch', '--context', c._DEPLOY['accounts']['doctl_context']])
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual((directory / 'config.yaml').stat().st_mode & 0o777, 0o600)

    def test_neon_inprocess_prompt_and_no_om_secret_dependency(self):
        import om_auth
        with patch.object(om_auth, 'main', return_value=0) as login, \
             patch('om_secrets.main', side_effect=AssertionError('CE secrets unavailable')):
            self.assertEqual(heal.repair_provider(reg.by_id('neon-account')), 0)
        self.assertEqual(login.call_args.args, (['neon-account', '--replace'],))
        self.assertEqual(self.ran, [])

    def test_vercel_interactive_device_flow_override(self):
        heal.repair_provider(reg.by_id('vercel'))
        self.assertIn('--non-interactive=false', self.ran[0][0])
        self.assertNotIn('--future', self.ran[0][0])

    def test_optional_repair_failure_changes_apply_but_not_check_exit(self):
        report = self.apply({'neon-org': reg.MISSING}, {'neon-org': reg.MISSING}, {'neon-org': reg.MISSING}, [0])
        self.assertEqual(report['summary']['repair'], ['neon-org'])
        with patch.object(heal, 'apply', return_value=report), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(heal.main(['heal', '--json', 'apply']), 1)
        with patch.object(reg, 'check', return_value=payload({'neon-org': reg.MISSING})), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(heal.main(['check', '--json']), 0)

    def test_real_neon_prompt_eof_cancel_continues_and_prints_final_report(self):
        import om_auth
        class TTY(io.StringIO):
            def isatty(self): return True
        initial = {'neon-account': reg.MISSING, 'claude': reg.MISSING}
        with patch.object(om_auth, 'HOME', self.home), patch.object(om_auth, 'require_host'), \
             patch.object(om_auth, 'require_owner'), patch.object(om_context, 'inspect', return_value={'no_new_privileges': 0}), \
             patch.object(heal.sys, 'stdin', TTY()), patch('getpass.getpass', side_effect=EOFError('SENTINEL_TOKEN_63')), \
             patch.object(reg, 'check', side_effect=[payload(initial), payload({})]) as full, \
             patch.object(reg, 'probe', side_effect=lambda p: reg.Status(p.id, initial[p.id])), \
             contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(heal.main(['heal', '--json', 'apply']), 1)
        report = json.loads(output.getvalue())['data']
        self.assertEqual(report['summary']['cancelled'], ['neon-account'])
        self.assertEqual(report['summary']['still_unhealthy'], ['claude'])
        self.assertEqual(full.call_count, 2)
        self.assertEqual(self.ran[0][0][1:], ['auth', 'login', '--claudeai'])
        self.assertNotIn('SENTINEL_TOKEN_63', model.dumps(report))

    def test_post_repair_probe_exception_or_interrupt_continues(self):
        initial = {'github': reg.MISSING, 'codex': reg.MISSING}
        for error, outcome in [(RuntimeError('SENTINEL_TOKEN_63'), heal.FAILED), (KeyboardInterrupt(), heal.CANCELLED)]:
            with self.subTest(outcome=outcome), \
                 patch.object(reg, 'check', side_effect=[payload(initial), payload({})]) as full, \
                 patch.object(reg, 'probe', side_effect=[reg.Status('github', reg.MISSING), error,
                                                       reg.Status('codex', reg.MISSING), reg.Status('codex', reg.AUTHENTICATED)]), \
                 patch.object(heal, 'repair_provider', return_value=0) as repair, \
                 contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(heal.main(['heal', '--json', 'apply']), 1)
            report = json.loads(output.getvalue())['data']
            self.assertEqual(report['summary'][outcome], ['github'])
            self.assertEqual(report['summary']['repaired'], ['codex'])
            self.assertEqual(repair.call_count, 2)
            self.assertEqual(full.call_count, 2)
            self.assertNotIn('SENTINEL_TOKEN_63', model.dumps(report))
            if outcome == heal.FAILED:
                self.assertEqual(report['steps'][0]['exception_type'], 'RuntimeError')

    def test_arbitrary_repair_exception_records_only_type(self):
        report = self.apply({'claude': reg.MISSING}, {}, {'claude': reg.MISSING}, [RuntimeError('SENTINEL_TOKEN_63')])
        self.assertEqual(report['summary']['failed'], ['claude'])
        self.assertEqual(next(s for s in report['steps'] if s['id'] == 'claude')['exception_type'], 'RuntimeError')
        self.assertNotIn('SENTINEL_TOKEN_63', model.dumps(report))

    def test_reprobe_skips_now_healthy_and_holds_now_unreachable(self):
        initial = {'github': reg.MISSING, 'codex': reg.MISSING}
        with patch.object(reg, 'check', side_effect=[payload(initial), payload({})]), \
             patch.object(reg, 'probe', side_effect=[reg.Status('github', reg.AUTHENTICATED), reg.Status('codex', reg.UNREACHABLE)]), \
             patch.object(heal, 'repair_provider') as repair:
            report = heal.apply()
        repair.assert_not_called()
        self.assertEqual(report['summary']['skipped'], ['github'] + [p.id for p in reg.PROVIDERS if p.id not in initial])
        self.assertEqual(report['summary']['held'], ['codex'])

    def test_fresh_probe_skip_and_hold_render_fresh_state_without_repair_commands(self):
        for state, source, action, outcome in (
                (reg.AUTHENTICATED, '', 'skip', heal.SKIPPED),
                (reg.UNREACHABLE, '', 'hold', heal.HELD),
                (reg.NOT_TESTED, '', 'hold', heal.HELD),
                (reg.TOKEN_INVALID, 'VERCEL_TOKEN env override', 'hold', heal.HELD)):
            with self.subTest(state=state), \
                 patch.object(reg, 'check', side_effect=[payload({'vercel': reg.MISSING}), payload({'vercel': state})]), \
                 patch.object(reg, 'probe', return_value=reg.Status('vercel', state, source=source)), \
                 patch.object(heal, 'repair_provider') as repair:
                report = heal.apply()
            repair.assert_not_called()
            step = next(s for s in report['steps'] if s['id'] == 'vercel')
            self.assertEqual(step['state'], state)
            self.assertEqual(step['action'], action)
            self.assertEqual(step['outcome'], outcome)
            self.assertEqual(step['command'], '')
            text = heal.render_plan(report)
            self.assertIn(f"{action:<6} {'Vercel':<14} {state:<16}", text)
            self.assertNotIn('needs:', text)
            self.assertNotIn('runs:', text)
            self.assertEqual(heal.apply_status(report), 'ok' if state == reg.AUTHENTICATED else 'warn')

    def test_concurrent_apply_refused_before_probe_with_exit_three(self):
        import fcntl
        directory = self.home / '.local/state/om'
        directory.mkdir(parents=True)
        path = directory / 'auth-heal.lock'
        with path.open('w') as lock:
            path.chmod(0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(cli, 'detect_role', return_value=cli.registry.DEV), \
                 patch.object(reg, 'check', side_effect=AssertionError('locked run must not probe')), \
                 contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.run(['auth', 'heal', 'apply']), 3)
            self.assertIn('already running', error.getvalue())
        with patch.object(reg, 'check', return_value=payload({})):
            self.assertEqual(heal.apply()['summary']['failed'], [])

    def test_github_helper_repair_runs_only_setup_git(self):
        p = reg.by_id('github')
        missing = reg.Status(p.id, reg.POLICY_DENIED, required=True, identity=c.GITHUB_USER,
                             facts={'git_credential_helper_gh': False})
        initial = payload({})
        initial['providers'][0] = reg.row(p, missing)
        initial['summary'] = reg.summary(initial['providers'])
        with patch.object(reg, 'check', side_effect=[initial, payload({})]), \
             patch.object(reg, 'probe', side_effect=[missing, reg.Status(p.id, reg.AUTHENTICATED)]):
            report = heal.apply()
        self.assertEqual(report['summary']['repaired'], ['github'])
        self.assertEqual([argv[1:] for argv, kw in self.ran], [['auth', 'setup-git', '--hostname', 'github.com']])

    def test_adapter_exception_normalized_by_probe_is_failed(self):
        p = reg.by_id('claude')
        def adapter(provider):
            raise RuntimeError('SENTINEL_TOKEN_63')
        with patch.object(reg, 'check', side_effect=[payload({'claude': reg.MISSING}), payload({})]), \
             patch.object(reg, 'applicable', return_value=True), \
             patch.dict(reg._ADAPTERS, {'claude': adapter}), \
             patch.object(heal, 'repair_provider', return_value=0) as repair, \
             patch.object(reg, 'probe', wraps=reg.probe) as probe, contextlib.redirect_stderr(io.StringIO()):
            # Let the pre-repair probe succeed, then exercise the real normalized adapter error.
            native_probe = probe._mock_wraps
            count = 0
            def fresh(provider):
                nonlocal count
                count += 1
                return reg.Status(p.id, reg.MISSING) if count == 1 else native_probe(provider)
            probe.side_effect = fresh
            report = heal.apply()
        repair.assert_called_once()
        self.assertEqual(report['summary']['failed'], ['claude'])
        self.assertEqual(next(s for s in report['steps'] if s['id'] == 'claude')['exception_type'], 'RuntimeError')
        self.assertNotIn('SENTINEL_TOKEN_63', model.dumps(report))

    def test_final_check_interruption_or_error_still_prints_full_report(self):
        for error in (KeyboardInterrupt(), RuntimeError('SENTINEL_TOKEN_63')):
            with self.subTest(error=type(error).__name__), \
                 patch.object(reg, 'check', side_effect=[payload({}), error]), \
                 patch.object(reg, 'probe', side_effect=lambda p: reg.Status(p.id, reg.AUTHENTICATED)) as probe, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(heal.main(['heal', '--json', 'apply']), 0)
            report = json.loads(output.getvalue())['data']
            self.assertEqual(probe.call_count, len(reg.PROVIDERS))
            self.assertEqual(len(report['check']['providers']), len(reg.PROVIDERS))
            self.assertNotIn('SENTINEL_TOKEN_63', model.dumps(report))

    def test_optional_failed_cancelled_and_still_unhealthy_apply_exit_one(self):
        for outcome in (heal.FAILED, heal.CANCELLED, heal.STILL_UNHEALTHY):
            report = heal.plan(payload({}))
            report['mode'] = 'apply'
            report['steps'][-4]['outcome'] = outcome
            with self.subTest(outcome=outcome), patch.object(heal, 'apply', return_value=report), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(heal.main(['heal', '--json', 'apply']), 1)
            self.assertEqual(json.loads(output.getvalue())['exit_code'], 1)

    def test_lock_covers_initial_and_final_checks_and_releases_on_exception(self):
        import fcntl
        path = self.home / '.local/state/om/auth-heal.lock'
        def check():
            with path.open('r') as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return payload({})
        with patch.object(reg, 'check', side_effect=check) as full:
            heal.apply()
        self.assertEqual(full.call_count, 2)
        with patch.object(reg, 'check', side_effect=RuntimeError('initial check failed')):
            with self.assertRaises(RuntimeError):
                heal.apply()
        with path.open('r') as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_unsafe_lock_file_refused_before_probe(self):
        path = self.home / '.local/state/om/auth-heal.lock'
        path.parent.mkdir(parents=True)
        path.touch(mode=0o644)
        path.chmod(0o644)
        with patch.object(reg, 'check', side_effect=AssertionError('must refuse before probing')):
            with self.assertRaises(model.Refused):
                heal.apply()
            path.unlink()
            path.symlink_to(self.home / 'elsewhere')
            with self.assertRaises(model.Refused):
                heal.apply()
        self.assertFalse((self.home / 'elsewhere').exists())


if __name__ == '__main__':
    unittest.main()
