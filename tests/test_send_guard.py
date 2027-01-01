"""Regression tests for #1179 / #1334: git push orca/ guard, seat PATH/BASH_ENV, orca pass-through, and ORCA.md guidance."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import support
from celive import requires_live

ROOT = support.ROOT
sys.path.insert(0, str(ROOT / 'kit/lib'))


def _fake_orca_script(path: pathlib.Path, log_path: pathlib.Path):
    script = f"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
log = pathlib.Path({str(log_path)!r})
with log.open('a') as fh:
    fh.write(json.dumps({{'argv': args, 'orca_cli_command': os.environ.get('ORCA_CLI_COMMAND')}}) + '\\n')
if os.environ.get('FAKE_ORCA_STDOUT'):
    sys.stdout.write(os.environ['FAKE_ORCA_STDOUT'])
    sys.stdout.flush()
else:
    print(json.dumps({{'ok': True, 'argv': args}}))
if os.environ.get('FAKE_ORCA_STDERR'):
    sys.stderr.write(os.environ['FAKE_ORCA_STDERR'])
    sys.stderr.flush()
sys.exit(int(os.environ.get('FAKE_ORCA_EXIT', '0')))
"""
    path.write_text(script)
    path.chmod(0o755)


def _fake_git_script(path: pathlib.Path, log_path: pathlib.Path):
    script = f"""#!/usr/bin/env python3
import json, pathlib, sys
log = pathlib.Path({str(log_path)!r})
with log.open('a') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')
print('FAKE_GIT_OK')
"""
    path.write_text(script)
    path.chmod(0o755)


class SendGuardWrapperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='om-send-guard-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / 'home'
        self.home.mkdir()
        self.real_bin = self.tmp / 'real-bin'
        self.real_bin.mkdir()
        self.orca_log = self.tmp / 'orca.log'
        self.git_log = self.tmp / 'git.log'
        _fake_orca_script(self.real_bin / 'orca', self.orca_log)
        _fake_git_script(self.real_bin / 'git', self.git_log)
        (self.real_bin / 'gh').write_text('#!/bin/sh\necho private\n')
        (self.real_bin / 'gh').chmod(0o755)

        self.wrappers = ROOT / 'kit/orca-terminal'
        self.env = {
            'HOME': str(self.home),
            'PATH': f'{self.wrappers}:{self.real_bin}:/usr/bin:/bin',
            'ORCA_TERMINAL_HANDLE': 'term_sender_test',
            'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
        }

    def _logged(self, log_path: pathlib.Path):
        if not log_path.exists():
            return []
        rows = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        return [r['argv'] if isinstance(r, dict) and 'argv' in r else r for r in rows]

    def _logged_raw(self, log_path: pathlib.Path):
        if not log_path.exists():
            return []
        return [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]

    def test_zsh_unsplit_loop_expanded_into_empty_run_and_empty_orca_branch_is_refused(self):
        zsh = shutil.which('zsh')
        self.assertIsNotNone(zsh, 'zsh must be installed for the #1179 regression test')
        res_push = subprocess.run(
            [zsh, '-c', 'for p in "1165 run_known saved-1"; do set -- $p; git push origin HEAD:orca/$3; done'],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res_push.returncode, 0)
        self.assertIn('orca/', res_push.stderr)
        self.assertEqual(self._logged(self.git_log), [])

    def test_git_wrapper_refuses_empty_orca_branch_refspecs_and_allows_valid_ones(self):
        for bad in (
            ['push', 'origin', 'HEAD:orca/'],
            ['push', 'origin', '+HEAD:orca/'],
            ['push', 'origin', 'HEAD:refs/heads/orca/'],
            ['push', 'origin', 'orca/'],
            ['-C', '/tmp', 'push', '--force', 'origin', 'HEAD:orca/'],
            ['push', '--repo=origin', 'HEAD:orca/'],
        ):
            with self.subTest(bad=bad):
                res = subprocess.run(['git', *bad], env=self.env, capture_output=True, text=True, check=False)
                self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._logged(self.git_log), [])

        for good in (
            ['push', 'origin', 'HEAD:orca/issue-1179'],
            ['push', '/tmp/orca/', 'HEAD:main'],
        ):
            with self.subTest(good=good):
                res = subprocess.run(['git', *good], env=self.env, capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self._logged(self.git_log)), 2)

    def test_a4_8_git_push_option_dash_h_is_not_treated_as_help(self):
        for bad in (
            ['push', '--push-option', '-h', 'origin', 'HEAD:orca/'],
            ['push', '-o', '-h', 'origin', 'HEAD:orca/'],
        ):
            with self.subTest(bad=bad):
                res = subprocess.run(['git', *bad], env=self.env, capture_output=True, text=True, check=False)
                self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._logged(self.git_log), [])
        for good_help in (['push', '--help'], ['push', '-h']):
            res = subprocess.run(['git', *good_help], env=self.env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_a3_5_structured_agent_session_without_terminal_handle_is_guarded(self):
        import om_install
        for env_key in ('ORCA_AGENT_SESSION_ID', 'ORCA_STRUCTURED_SESSION'):
            with self.subTest(env_key=env_key):
                structured_env = {
                    'HOME': str(self.home),
                    'PATH': f'{self.wrappers}:{self.real_bin}:/usr/bin:/bin',
                    env_key: 'sess_structured_1',
                }
                res = subprocess.run(
                    ['git', 'push', 'origin', 'HEAD:orca/'],
                    env=structured_env, capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn('orca/', res.stderr)
        self.assertEqual(self._logged(self.git_log), [])
        profile = om_install.profile_text({'HOME': str(self.home), 'HISTFILE': str(self.home / '.bash_history'), 'PATH': '/usr/bin'})
        self.assertIn('ORCA_AGENT_SESSION_ID', profile)
        self.assertIn('ORCA_STRUCTURED_SESSION', profile)

    def test_legacy_agent_markers_guarded_and_legacy_owner_session_gives_no_bypass(self):
        import om_install
        import om_send_guard as guard

        for env in (
            {'CE_CONTEXT': 'coding'},
            {'CE_AGENT_UNIT': 'legacy-agent-1'},
            {'CE_CONTEXT': 'coding', 'CE_DEV_OWNER_SESSION': '1'},
            {'OM_CONTEXT': 'coding', 'CE_DEV_OWNER_SESSION': '1'},
            {'ORCA_TERMINAL_HANDLE': 'term_legacy_1', 'CE_DEV_OWNER_SESSION': '1'},
        ):
            with self.subTest(managed_env=env):
                self.assertTrue(guard.managed(env))
        self.assertFalse(guard.managed({'OM_CONTEXT': 'coding', 'OM_OWNER_SESSION': '1'}))

        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'
        for marker in ({'CE_CONTEXT': 'coding'}, {'CE_AGENT_UNIT': 'legacy-agent-1189'}):
            with self.subTest(bash_env_marker=marker):
                res = subprocess.run(
                    ['bash', '-c', 'printf "%s\\n" "$PATH"'],
                    env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'BASH_ENV': str(bash_env_src), **marker},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue(res.stdout.strip().startswith('/usr/local/lib/om/orca-terminal:'), res.stdout)

        profile = om_install.profile_text({'HOME': str(self.home), 'HISTFILE': str(self.home / '.bash_history'), 'PATH': '/usr/bin'})
        prof_file = self.home / 'legacy-agent-profile.sh'
        prof_file.write_text(profile)
        for marker in ({'CE_CONTEXT': 'coding'}, {'CE_AGENT_UNIT': 'legacy-agent-1189'}):
            with self.subTest(profile_marker=marker):
                res = subprocess.run(
                    ['bash', '--noprofile', '--norc', '-c', f'. "{prof_file}"; printf "%s\\n%s\\n" "$PATH" "${{BASH_ENV:-}}"'],
                    env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin', **marker},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                out_lines = res.stdout.splitlines()
                self.assertTrue(out_lines[0].startswith('/usr/local/lib/om/orca-terminal:'), out_lines)
                self.assertEqual(out_lines[1], '/usr/local/lib/om/templates/orca-bash-env.sh')

    def test_1334_orca_passthrough_preserves_args_empty_arg_output_and_exit_code(self):
        """Compatibility pass-through in kit/orca-terminal/orca forwards argv (including ''), output, and exit code unchanged."""
        import om_send_guard as guard

        self.assertFalse((self.wrappers / 'orca-ide').exists())
        legacy_env = {
            'HOME': str(self.home),
            'PATH': f'{self.wrappers}:{self.real_bin}:/usr/bin:/bin',
            'ORCA_TERMINAL_HANDLE': 'term_legacy_seat',
            'OM_SEND_GUARD_REAL_ORCA': str(self.real_bin / 'orca'),
            'ORCA_CLI_COMMAND': str(self.wrappers / 'orca'),
            'FAKE_ORCA_STDOUT': 'out line 1\nout line 2\n',
            'FAKE_ORCA_STDERR': 'err detail\n',
            'FAKE_ORCA_EXIT': '42',
        }
        argv = ['orchestration', 'send', '--to', '', '--subject', 'hi there', '--body', '']
        res = subprocess.run(
            [str(self.wrappers / 'orca'), *argv],
            env=legacy_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 42)
        self.assertEqual(res.stdout, 'out line 1\nout line 2\n')
        self.assertEqual(res.stderr, 'err detail\n')
        raw = self._logged_raw(self.orca_log)
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]['argv'], argv)
        self.assertEqual(raw[0]['orca_cli_command'], str(self.real_bin / 'orca'))

        # Zero-exit call via PATH also forwards an empty argument unchanged.
        ok_env = {**legacy_env, 'FAKE_ORCA_EXIT': '0', 'FAKE_ORCA_STDOUT': 'ok\n', 'FAKE_ORCA_STDERR': ''}
        res_ok = subprocess.run(
            ['orca', 'status', '', '--json'],
            env=ok_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_ok.returncode, 0)
        self.assertEqual(res_ok.stdout, 'ok\n')
        self.assertEqual(res_ok.stderr, '')
        self.assertEqual(self._logged(self.orca_log)[-1], ['status', '', '--json'])

        # seat_env unwraps an inherited wrapper ORCA_CLI_COMMAND for newly started child seats.
        unwrapped = guard.seat_env(legacy_env, wrapper_dir=self.wrappers)
        self.assertEqual(unwrapped['ORCA_CLI_COMMAND'], str(self.real_bin / 'orca'))
        self.assertNotIn(guard.REAL_ORCA_ENV, unwrapped)

    def test_1189_non_login_bash_c_resolves_orca_wrapper_first(self):
        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'
        self.assertTrue(bash_env_src.is_file(), f'missing {bash_env_src}')

        # 1. Exact unmodified script against an Orca PTY PATH where ~/.config/orca/cli/bin
        #    sits ahead of /usr/local/lib/om/orca-terminal and ORCA_CLI_COMMAND is raw orca.
        for marker in (
            {'ORCA_TERMINAL_HANDLE': 'term_seat_1189'},
            {'ORCA_AGENT_SESSION_ID': 'sess_1189'},
            {'ORCA_STRUCTURED_SESSION': 'struct_1189'},
            {'OM_CONTEXT': 'coding'},
            {'OM_AGENT_UNIT': 'om-agent-1189'},
        ):
            with self.subTest(marker=marker):
                seat_env = {
                    'HOME': str(self.home),
                    'PATH': f'/home/j3w1/.gemini/antigravity-cli/bin:{self.real_bin}:/usr/local/lib/om/orca-terminal:/usr/bin:/bin',
                    'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
                    'BASH_ENV': str(bash_env_src),
                    **marker,
                }
                res = subprocess.run(
                    ['bash', '-c', 'printf "%s\\n%s\\n%s\\n" "$PATH" "$ORCA_CLI_COMMAND" "${OM_SEND_GUARD_REAL_ORCA:-}"'],
                    env=seat_env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                lines = res.stdout.splitlines()
                self.assertEqual(len(lines), 3, lines)
                self.assertTrue(lines[0].startswith('/usr/local/lib/om/orca-terminal:'), lines[0])
                self.assertEqual(lines[1], str(self.real_bin / 'orca'))
                self.assertEqual(lines[2], '')

        # 2. Nested non-login bash -c stays idempotent (no duplicate leading entry).
        nested_env = {
            'HOME': str(self.home),
            'PATH': f'{self.real_bin}:/usr/bin:/bin',
            'ORCA_TERMINAL_HANDLE': 'term_seat_1189',
            'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
            'BASH_ENV': str(bash_env_src),
        }
        nested = subprocess.run(
            ['bash', '-c', 'bash -c \'printf "%s" "$PATH"\''],
            env=nested_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(nested.returncode, 0, nested.stderr)
        self.assertEqual(nested.stdout.split(':').count('/usr/local/lib/om/orca-terminal'), 1, nested.stdout)

        # 3. Outside a managed seat, BASH_ENV leaves PATH and ORCA_CLI_COMMAND untouched.
        plain_env = {
            'HOME': str(self.home),
            'PATH': f'{self.real_bin}:/usr/bin:/bin',
            'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
            'BASH_ENV': str(bash_env_src),
        }
        plain = subprocess.run(
            ['bash', '-c', 'printf "%s\\n%s\\n" "$PATH" "$ORCA_CLI_COMMAND"'],
            env=plain_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines(), [f'{self.real_bin}:/usr/bin:/bin', str(self.real_bin / 'orca')])

        # 4. Real `command -v git` in non-login `bash -c` resolves to the git wrapper and blocks bad pushes,
        #    even when self.real_bin was ahead of the wrapper dir on PATH.
        import om_send_guard as guard
        mock_wrappers = self.tmp / 'usr/local/lib/om/orca-terminal'
        mock_wrappers.mkdir(parents=True)
        mock_git = mock_wrappers / 'git'
        mock_git.write_text(
            '#!/usr/bin/env python3\n'
            '# CE send guard v1\n'
            'import sys\n'
            f'sys.path.insert(0, {str(ROOT / "kit/lib")!r})\n'
            'from om_send_guard import main\n'
            'raise SystemExit(main("git"))\n'
        )
        mock_git.chmod(0o755)
        rendered_bash_env = self.tmp / 'orca-bash-env-local.sh'
        rendered_bash_env.write_text(
            bash_env_src.read_text()
            .replace('/usr/local/lib/om/orca-terminal', str(mock_wrappers))
            .replace('/usr/local/lib/om/templates/orca-bash-env.sh', str(rendered_bash_env))
        )

        # 4a. Pure seat_env() PATH order without BASH_ENV.
        seat_only_env = guard.seat_env(
            {
                'HOME': str(self.home),
                'PATH': f'/home/j3w1/.gemini/antigravity-cli/bin:{self.real_bin}:{mock_wrappers}:/usr/bin:/bin',
                'ORCA_TERMINAL_HANDLE': 'term_seat_1189',
                'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
            },
            wrapper_dir=mock_wrappers,
            bash_env=rendered_bash_env,
        )
        seat_only_env.pop('BASH_ENV', None)
        resolved_seat = subprocess.run(
            ['bash', '-c', 'command -v git'],
            env=seat_only_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(resolved_seat.returncode, 0, resolved_seat.stderr)
        self.assertEqual(resolved_seat.stdout.strip(), str(mock_git))
        self.assertTrue(resolved_seat.stdout.strip().endswith('/usr/local/lib/om/orca-terminal/git'))

        # 4b. BASH_ENV restores wrapper-first order even if another folder is prepended ahead of it.
        local_env = {
            'HOME': str(self.home),
            'PATH': f'/home/j3w1/.gemini/antigravity-cli/bin:{self.real_bin}:{mock_wrappers}:/usr/bin:/bin',
            'ORCA_TERMINAL_HANDLE': 'term_seat_1189',
            'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
            'BASH_ENV': str(rendered_bash_env),
        }
        resolved = subprocess.run(
            ['bash', '-c', 'command -v git'],
            env=local_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(resolved.stdout.strip(), str(mock_git))
        self.assertTrue(resolved.stdout.strip().endswith('/usr/local/lib/om/orca-terminal/git'))
        refused = subprocess.run(
            ['bash', '-c', 'git push origin HEAD:orca/'],
            env=local_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('orca/', refused.stderr)
        self.assertEqual(self._logged(self.git_log), [])

    def test_1189_a1_2_existing_bash_env_is_preserved_and_chained(self):
        """Regression test for a1.2: pre-existing BASH_ENV runs for both non-managed and managed shells."""
        import om_install
        import om_roles_thin as rt
        import om_send_guard as guard

        orig_bash_env = self.tmp / 'existing-bash-env.sh'
        orig_bash_env.write_text(
            f'export EXISTING_BASH_ENV_RAN=yes\nexport PATH="{self.real_bin}:$PATH"\n'
        )
        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'

        # 1. seat_env, profile_text, and orca-serve-start preserve existing BASH_ENV, while
        #    _role_launch_command leaves PTY-inherited BASH_ENV untouched so it is never clobbered.
        seat = guard.seat_env({'PATH': '/usr/bin', 'BASH_ENV': str(orig_bash_env)})
        self.assertEqual(seat[guard.ORIG_BASH_ENV], str(orig_bash_env))
        self.assertEqual(seat['BASH_ENV'], str(guard.BASH_ENV_SCRIPT))

        profile = om_install.profile_text({'HOME': str(self.home), 'HISTFILE': str(self.home / '.bash_history'), 'PATH': '/usr/bin'})
        self.assertIn(guard.ORIG_BASH_ENV, profile)
        serve_start = (ROOT / 'kit/bin/orca-serve-start').read_text()
        self.assertIn(guard.ORIG_BASH_ENV, serve_start)

        role_row = {
            'role': 'lead', 'project': 'os', 'branch': 'orca/os-lead',
            'title': 'Lead', 'worktree': '/home/j3w1/worktrees/os/lead',
            'provider_session': '11111111-1111-4111-8111-111111111111', 'status_nonce': 'a' * 32,
            'requested_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
            'effective_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
            'session_reuse': {'mode': 'started'},
        }
        with patch.object(rt, 'agent_executable', return_value='/usr/bin/codex'), \
                patch('om_coordinator_launch.codex_runtime_paths', return_value=('/usr/bin/codex', '/usr/bin/codex')):
            role_cmd = rt._role_launch_command(role_row)
        self.assertNotIn('BASH_ENV=', role_cmd)

        # 2. Non-managed bash -c still runs the pre-existing BASH_ENV and does not prepend orca-terminal.
        plain_env = {
            'HOME': str(self.home),
            'PATH': '/usr/bin:/bin',
            'BASH_ENV': str(bash_env_src),
            guard.ORIG_BASH_ENV: str(orig_bash_env),
        }
        plain = subprocess.run(
            ['bash', '-c', 'printf "%s\\n%s\\n" "${EXISTING_BASH_ENV_RAN:-}" "$PATH"'],
            env=plain_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(plain.returncode, 0, plain.stderr)
        plain_lines = plain.stdout.splitlines()
        self.assertEqual(plain_lines[0], 'yes')
        self.assertTrue(plain_lines[1].startswith(f'{self.real_bin}:'), plain_lines[1])
        self.assertNotIn('/usr/local/lib/om/orca-terminal', plain_lines[1])

        # 3. Managed bash -c runs the pre-existing BASH_ENV AND still puts orca-terminal first on PATH.
        managed_env = {
            'HOME': str(self.home),
            'PATH': '/usr/bin:/bin',
            'ORCA_TERMINAL_HANDLE': 'term_a1_2',
            'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
            'BASH_ENV': str(bash_env_src),
            guard.ORIG_BASH_ENV: str(orig_bash_env),
        }
        managed_res = subprocess.run(
            ['bash', '-c', 'printf "%s\\n%s\\n%s\\n" "${EXISTING_BASH_ENV_RAN:-}" "$PATH" "$ORCA_CLI_COMMAND"'],
            env=managed_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(managed_res.returncode, 0, managed_res.stderr)
        managed_lines = managed_res.stdout.splitlines()
        self.assertEqual(managed_lines[0], 'yes')
        self.assertTrue(managed_lines[1].startswith('/usr/local/lib/om/orca-terminal:'), managed_lines[1])
        self.assertEqual(managed_lines[2], str(self.real_bin / 'orca'))

        # 4. Parameter and tilde expansions in OM_SEND_GUARD_ORIG_BASH_ENV (e.g. $HOME/my dir/startup)
        #    are expanded just like native Bash BASH_ENV (regression test for a2.2).
        spaced_dir = self.home / 'my startup dir'
        spaced_dir.mkdir(parents=True, exist_ok=True)
        spaced_startup = spaced_dir / 'startup.sh'
        spaced_startup.write_text('export EXPANDED_BASH_ENV_RAN=yes\n')
        for expr in ('$HOME/my startup dir/startup.sh', '${HOME}/my startup dir/startup.sh', '~/my startup dir/startup.sh'):
            with self.subTest(orig_expr=expr):
                exp_res = subprocess.run(
                    ['bash', '-c', 'printf "%s\\n%s\\n" "${EXPANDED_BASH_ENV_RAN:-}" "$PATH"'],
                    env={
                        'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                        'ORCA_TERMINAL_HANDLE': 'term_a2_2',
                        'BASH_ENV': str(bash_env_src),
                        guard.ORIG_BASH_ENV: expr,
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(exp_res.returncode, 0, exp_res.stderr)
                exp_lines = exp_res.stdout.splitlines()
                self.assertEqual(exp_lines[0], 'yes')
                self.assertTrue(exp_lines[1].startswith('/usr/local/lib/om/orca-terminal:'), exp_lines[1])

        # 5. Self-referential, symlink, recursive-subshell, directory, unreadable, and unset-var
        #    OM_SEND_GUARD_ORIG_BASH_ENV values never fail, hang, or emit output under bash -eu -c.
        symlink_self = self.tmp / 'symlink-to-self.sh'
        symlink_self.symlink_to(bash_env_src)
        unreadable = self.tmp / 'unreadable-startup.sh'
        unreadable.write_text('export NEVER_RAN=1\n')
        unreadable.chmod(0o000)
        recursive_orig = self.tmp / 'recursive-orig.sh'
        recursive_orig.write_text('export RECURSIVE_ORIG_RAN=yes\nbash -c "true"\n')
        for label, orig_val in (
            ('literal_installed', '/usr/local/lib/om/templates/orca-bash-env.sh'),
            ('expanded_installed', '$OM_SELF_DIR/orca-bash-env.sh'),
            ('symlink_self', str(symlink_self)),
            ('directory', str(self.tmp)),
            ('missing_file', str(self.tmp / 'does-not-exist.sh')),
            ('unreadable_file', str(unreadable)),
            ('unset_var_expr', '$OM_UNSET_VAR_1189/startup.sh'),
            ('recursive_subshell', str(recursive_orig)),
        ):
            with self.subTest(safety_case=label):
                safe_res = subprocess.run(
                    ['bash', '-eu', '-c', 'printf ok'],
                    env={
                        'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                        'OM_SELF_DIR': '/usr/local/lib/om/templates',
                        'ORCA_TERMINAL_HANDLE': 'term_safe_1189',
                        'BASH_ENV': str(bash_env_src),
                        guard.ORIG_BASH_ENV: orig_val,
                    },
                    capture_output=True, text=True, check=False, timeout=10,
                )
                self.assertEqual(safe_res.returncode, 0, safe_res.stderr)
                self.assertEqual(safe_res.stdout, 'ok')
                self.assertEqual(safe_res.stderr, '')

    def test_1189_seat_launchers_and_orca_serve_set_wrapper_path_and_bash_env(self):
        import om_agent
        import om_coordinator_launch as cl
        import om_install
        import om_roles_thin as rt
        import om_send_guard as guard

        # seat_env helper deduplicates and puts orca-terminal first on PATH + sets BASH_ENV without wrapping ORCA_CLI_COMMAND.
        seat = guard.seat_env({
            'PATH': f'/home/j3w1/.config/orca/cli/bin:{guard.WRAPPER_DIR}:/usr/local/bin:/usr/bin',
            'ORCA_CLI_COMMAND': '/home/j3w1/.config/orca/cli/bin/orca',
        })
        self.assertEqual(
            seat['PATH'],
            f'{guard.WRAPPER_DIR}:/home/j3w1/.config/orca/cli/bin:/usr/local/bin:/usr/bin',
        )
        self.assertEqual(seat['ORCA_CLI_COMMAND'], '/home/j3w1/.config/orca/cli/bin/orca')
        self.assertNotIn('OM_SEND_GUARD_REAL_ORCA', seat)
        self.assertEqual(seat['BASH_ENV'], str(guard.BASH_ENV_SCRIPT))

        # profile_text and orca-serve-start both export BASH_ENV.
        profile = om_install.profile_text({'HOME': str(self.home), 'HISTFILE': str(self.home / '.bash_history'), 'PATH': '/usr/bin'})
        self.assertIn(f'export BASH_ENV="{guard.BASH_ENV_SCRIPT}"', profile)
        serve_start = (ROOT / 'kit/bin/orca-serve-start').read_text()
        self.assertIn(f'export BASH_ENV="{guard.BASH_ENV_SCRIPT}"', serve_start)

        # om_agent.unit_argv uses seat_env for coding units.
        with patch.object(om_agent, 'sandbox_props', return_value=[]), \
                patch('om_owner_pts.resolve_properties', side_effect=lambda p, u: p):
            args = om_agent.unit_argv(
                'om-test', 'codex', None, str(self.home), admin=False, options=[],
                cfg={'repos': {}},
                env={
                    'PATH': f'/home/j3w1/.config/orca/cli/bin:{guard.WRAPPER_DIR}:/usr/bin',
                    'ORCA_CLI_COMMAND': '/home/j3w1/.config/orca/cli/bin/orca',
                },
            )
        self.assertIn(f'--setenv=BASH_ENV={guard.BASH_ENV_SCRIPT}', args)
        self.assertIn(f'--setenv=PATH={guard.WRAPPER_DIR}:/home/j3w1/.config/orca/cli/bin:/usr/bin', args)

        # Standing role launch command leaves PTY-inherited BASH_ENV and ORCA_CLI_COMMAND untouched
        # (orca-serve-start supplies BASH_ENV while preserving OM_SEND_GUARD_ORIG_BASH_ENV).
        role_row = {
            'role': 'lead',
            'project': 'os',
            'branch': 'orca/os-lead',
            'title': 'Lead',
            'worktree': '/home/j3w1/worktrees/os/lead',
            'provider_session': '11111111-1111-4111-8111-111111111111',
            'status_nonce': 'a' * 32,
            'requested_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
            'effective_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
            'session_reuse': {'mode': 'started'},
        }
        with patch.object(rt, 'agent_executable', return_value='/usr/bin/codex'), \
                patch('om_coordinator_launch.codex_runtime_paths', return_value=('/usr/bin/codex', '/usr/bin/codex')):
            role_cmd = rt._role_launch_command(role_row)
        self.assertNotIn('BASH_ENV=', role_cmd)
        self.assertNotIn('ORCA_CLI_COMMAND=', role_cmd)

        # Coordinator seat launch (om_coordinator_launch.start) applies seat_env before execve.
        from test_coordinator_launch import OWN_TICKET, opened_coordinator_tab
        captured = {}
        wt = self.tmp / 'worktrees/os/issue-1189'
        wt.mkdir(parents=True)
        with patch.dict(os.environ, {
                'PATH': f'/home/j3w1/.config/orca/cli/bin:{guard.WRAPPER_DIR}:/usr/bin',
                'ORCA_CLI_COMMAND': '/home/j3w1/.config/orca/cli/bin/orca',
                'ORCA_TERMINAL_HANDLE': 'term_coord_1189',
            }, clear=False), \
                patch.object(cl, 'reserved_role_worktree_reason', return_value=None), \
                patch('om_roles_thin.agent_executable', return_value='/usr/bin/codex'), \
                patch.object(cl, 'codex_start_arguments', return_value=['/usr/bin/codex', '--model', 'gpt-6.2-sol']), \
                patch.object(cl, 'role_mcp_flags', return_value=[]), \
                patch('pathlib.Path.cwd', return_value=wt), \
                patch('os.execve', side_effect=lambda exe, argv, env: captured.update(exe=exe, argv=argv, env=dict(env))):
            with opened_coordinator_tab():
                cl.start([*OWN_TICKET, 'codex', 'gpt-6.2-sol', 'high'])
        self.assertTrue(captured['env']['PATH'].startswith(f'{guard.WRAPPER_DIR}:'), captured['env']['PATH'])
        self.assertEqual(captured['env']['ORCA_CLI_COMMAND'], '/home/j3w1/.config/orca/cli/bin/orca')
        self.assertNotIn('OM_SEND_GUARD_REAL_ORCA', captured['env'])
        self.assertEqual(captured['env']['BASH_ENV'], str(guard.BASH_ENV_SCRIPT))

    def test_1294_orca_shell_startup_keeps_the_wrapper_first(self):
        """After Orca prepends $ORCA_CLI_BIN_DIR (orca/orca-ide only), git, codex, and adb still resolve to orca-terminal."""
        import om_install
        import om_send_guard as guard

        cli_bin = self.tmp / 'orca-cli-bin'
        cli_bin.mkdir()
        for tool in ('orca', 'orca-ide'):
            exe = cli_bin / tool
            exe.write_text('#!/bin/sh\nexit 0\n')
            exe.chmod(0o755)
        sys_bin = self.tmp / 'sys-bin'
        sys_bin.mkdir()
        for tool in ('git', 'codex', 'adb'):
            exe = sys_bin / tool
            exe.write_text('#!/bin/sh\nexit 0\n')
            exe.chmod(0o755)

        profile = self.tmp / 'omctl.sh'
        profile.write_text(
            om_install.profile_text(
                {'HOME': str(self.home), 'HISTFILE': str(self.home / '.bash_history'), 'PATH': f'{sys_bin}:/usr/bin:/bin'}
            ).replace(str(guard.WRAPPER_DIR), str(self.wrappers))
        )
        # The same prepend Orca 1.4.317+ runs in shell-ready/zsh/.zshenv and shell-ready/bash/rcfile.
        script = (f'. "{profile}"; . "{profile}"\n'
                  'if [ -n "${ORCA_CLI_BIN_DIR:-}" ]; then case "${PATH:-}" in\n'
                  '  "$ORCA_CLI_BIN_DIR"|"$ORCA_CLI_BIN_DIR":*) ;;\n'
                  '  *) export PATH="$ORCA_CLI_BIN_DIR${PATH:+:$PATH}" ;;\n'
                  'esac; fi\n'
                  'printf "%s\\n%s\\n%s\\n%s\\n%s\\n" "$(command -v git)" "$(command -v codex)" "$(command -v adb)" "$(command -v orca)" "${ORCA_CLI_COMMAND:-}"')
        base = {'HOME': str(self.home), 'PATH': f'{cli_bin}:{sys_bin}:/usr/bin:/bin', 'ORCA_CLI_BIN_DIR': str(cli_bin),
                'ORCA_CLI_COMMAND': f'{cli_bin}/orca'}
        shells = [['bash', '--norc', '-c']] + ([['zsh', '-f', '-c']] if shutil.which('zsh') else [])
        for shell in shells:
            with self.subTest(shell=shell[0]):
                seat = subprocess.run([*shell, script], env={**base, 'ORCA_TERMINAL_HANDLE': 'term_1294'},
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
                self.assertEqual(seat.returncode, 0, seat.stderr)
                git_p, codex_p, adb_p, orca_p, orca_cmd = seat.stdout.splitlines()
                self.assertEqual(git_p, str(self.wrappers / 'git'))
                self.assertEqual(codex_p, str(self.wrappers / 'codex'))
                self.assertEqual(adb_p, str(self.wrappers / 'adb'))
                self.assertEqual(orca_p, str(cli_bin / 'orca'))
                self.assertEqual(orca_cmd, f'{cli_bin}/orca')
                # A shell that is no Orca seat keeps the system tools untouched.
                plain = subprocess.run([*shell, script], env=base, stdin=subprocess.DEVNULL,
                                       capture_output=True, text=True, check=False)
                self.assertEqual(plain.returncode, 0, plain.stderr)
                p_git, p_codex, p_adb, p_orca, _ = plain.stdout.splitlines()
                self.assertEqual(p_git, str(sys_bin / 'git'))
                self.assertEqual(p_codex, str(sys_bin / 'codex'))
                self.assertEqual(p_adb, str(sys_bin / 'adb'))
                self.assertEqual(p_orca, str(cli_bin / 'orca'))

    def test_1294_guard_holds_with_a_socket_as_input(self):
        """Bash skips BASH_ENV when its input is a socket and SHLVL is unset or 0 (it assumes rshd)."""
        import om_send_guard as guard

        for shlvl in (None, '0', '', 'x', '1', '3'):
            with self.subTest(shlvl=shlvl):
                env = {'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'ORCA_TERMINAL_HANDLE': 'term_1294'}
                if shlvl is not None:
                    env['SHLVL'] = shlvl
                seat = guard.seat_env(env, bash_env=ROOT / 'kit/templates/orca-bash-env.sh')
                self.assertEqual(seat['SHLVL'], shlvl if shlvl in ('1', '3') else '1')
                # An agent may put its own folders first before it starts a command shell.
                seat['PATH'] = f'{self.real_bin}:/usr/bin:/bin'
                ours, theirs = socket.socketpair()
                with ours, theirs:
                    res = subprocess.run(['bash', '-c', 'printf %s "$PATH"'], env=seat, stdin=theirs,
                                         capture_output=True, text=True, check=False)
                self.assertEqual(res.stdout.split(':')[0], str(guard.WRAPPER_DIR), res.stderr)

    def test_1198_a3_2_quote_safe_bash_env_expansion_without_eval(self):
        """Regression test for #1198 (a3.2): expand ~/$VAR/${VAR} without eval so literal quotes work and shell syntax is never executed."""
        import om_send_guard as guard

        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'
        self.assertNotIn('eval ', bash_env_src.read_text())

        # 1. Valid paths containing literal double quotes, single quotes, and spaces expand and source.
        quoted_double = self.home / 'a"b'
        quoted_double.write_text('export QUOTED_BASH_ENV_RAN=double\n')
        quoted_single = self.home / "a'b"
        quoted_single.write_text('export QUOTED_BASH_ENV_RAN=single\n')
        nested_dir = self.home / 'my dir'
        nested_dir.mkdir(parents=True, exist_ok=True)
        quoted_mixed = nested_dir / 'a"b\'c.sh'
        quoted_mixed.write_text('export QUOTED_BASH_ENV_RAN=mixed\n')

        for expr, expected in (
            ('$HOME/a"b', 'double'),
            ('${HOME}/a"b', 'double'),
            ('~/a"b', 'double'),
            ("$HOME/a'b", 'single'),
            ('${HOME}/my dir/a"b\'c.sh', 'mixed'),
        ):
            with self.subTest(quoted_expr=expr):
                res = subprocess.run(
                    ['bash', '-c', 'printf "%s\\n%s\\n" "${QUOTED_BASH_ENV_RAN:-}" "$PATH"'],
                    env={
                        'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                        'ORCA_TERMINAL_HANDLE': 'term_1198_quote',
                        'BASH_ENV': str(bash_env_src),
                        guard.ORIG_BASH_ENV: expr,
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stderr, '')
                lines = res.stdout.splitlines()
                self.assertEqual(lines[0], expected)
                self.assertTrue(lines[1].startswith('/usr/local/lib/om/orca-terminal:'), lines[1])

        # 2. A literal $ inside HOME is not re-expanded when expanding ~/ or $HOME/.
        dollar_home = self.tmp / 'home$literal'
        dollar_home.mkdir(parents=True, exist_ok=True)
        dollar_startup = dollar_home / 'startup.sh'
        dollar_startup.write_text('export DOLLAR_HOME_RAN=yes\n')
        for expr in ('~/startup.sh', '$HOME/startup.sh', '${HOME}/startup.sh'):
            with self.subTest(dollar_home_expr=expr):
                res = subprocess.run(
                    ['bash', '-c', 'printf "%s" "${DOLLAR_HOME_RAN:-}"'],
                    env={
                        'HOME': str(dollar_home), 'PATH': '/usr/bin:/bin',
                        'literal': 'WRONG',
                        'ORCA_TERMINAL_HANDLE': 'term_1198_dollar',
                        'BASH_ENV': str(bash_env_src),
                        guard.ORIG_BASH_ENV: expr,
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, 'yes')

        # 3. Embedded quotes, command substitutions, and backticks are never executed as shell syntax.
        marker = self.tmp / 'should-not-exist'
        for label, payload in (
            ('quote_breakout', f'$HOME/a"; touch "{marker}"; #'),
            ('cmd_subst', f'$HOME/$(touch "{marker}")/startup.sh'),
            ('backticks', f'$HOME/`touch "{marker}"`/startup.sh'),
        ):
            with self.subTest(injection_case=label):
                res = subprocess.run(
                    ['bash', '-eu', '-c', 'printf "%s" "$PATH"'],
                    env={
                        'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                        'ORCA_TERMINAL_HANDLE': 'term_1198_inject',
                        'BASH_ENV': str(bash_env_src),
                        guard.ORIG_BASH_ENV: payload,
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stderr, '')
                self.assertFalse(marker.exists(), f'injection executed for {label}')
                self.assertTrue(res.stdout.startswith('/usr/local/lib/om/orca-terminal:'), res.stdout)

        # 4. Under bash -eu, an unset variable aborts expansion cleanly (never sources suffix path).
        suffix_target = self.tmp / 'suffix-target.sh'
        suffix_target.write_text('export SUFFIX_TARGET_RAN=yes\n')
        res_unset = subprocess.run(
            ['bash', '-eu', '-c', 'printf "%s" "${SUFFIX_TARGET_RAN:-no}"'],
            env={
                'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                'ORCA_TERMINAL_HANDLE': 'term_1198_unset',
                'BASH_ENV': str(bash_env_src),
                guard.ORIG_BASH_ENV: f'$OM_UNSET_VAR_1198{suffix_target}',
            },
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_unset.returncode, 0, res_unset.stderr)
        self.assertEqual(res_unset.stderr, '')
        self.assertEqual(res_unset.stdout, 'no')

    def test_1198_a3_1_chained_bash_env_keeps_native_output_and_exit_semantics(self):
        """Regression test for #1198 (a3.1): chained BASH_ENV keeps native Bash stdout/stderr/exit semantics."""
        import om_send_guard as guard

        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'

        # 1. Inherited stdout and stderr from chained BASH_ENV are preserved in managed seats.
        io_env = self.tmp / 'orig-io.sh'
        io_env.write_text('printf "orig_out\\n"\nprintf "orig_err\\n" >&2\nexport IO_RAN=1\n')
        res_io = subprocess.run(
            ['bash', '-c', 'printf "%s|%s\\n" "${IO_RAN:-}" "$PATH"'],
            env={
                'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                'ORCA_TERMINAL_HANDLE': 'term_1198_io',
                'BASH_ENV': str(bash_env_src),
                guard.ORIG_BASH_ENV: str(io_env),
            },
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_io.returncode, 0, res_io.stderr)
        self.assertEqual(res_io.stderr, 'orig_err\n')
        out_lines = res_io.stdout.splitlines()
        self.assertEqual(out_lines[0], 'orig_out')
        self.assertTrue(out_lines[1].startswith('1|/usr/local/lib/om/orca-terminal:'), out_lines[1])

        # 2. Failing commands and non-zero `return` in chained BASH_ENV do not abort `bash -e -c`,
        #    and managed seats still put orca-terminal first on PATH and wrap ORCA_CLI_COMMAND.
        for label, body in (
            ('false_cmd', 'false\nexport AFTER_FALSE=1\n'),
            ('nonzero_return', 'export BEFORE_RET=1\nreturn 7\n'),
        ):
            with self.subTest(nonfatal_case=label):
                script = self.tmp / f'orig-{label}.sh'
                script.write_text(body)
                res_nf = subprocess.run(
                    ['bash', '-e', '-c', 'printf "%s\\n%s\\n" "$PATH" "$ORCA_CLI_COMMAND"'],
                    env={
                        'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                        'ORCA_TERMINAL_HANDLE': 'term_1198_nf',
                        'ORCA_CLI_COMMAND': str(self.real_bin / 'orca'),
                        'BASH_ENV': str(bash_env_src),
                        guard.ORIG_BASH_ENV: str(script),
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_nf.returncode, 0, res_nf.stderr)
                nf_lines = res_nf.stdout.splitlines()
                self.assertTrue(nf_lines[0].startswith('/usr/local/lib/om/orca-terminal:'), nf_lines[0])
                self.assertEqual(nf_lines[1], str(self.real_bin / 'orca'))

        # 3. Explicit `exit N` in chained BASH_ENV exits the shell immediately with code N (native Bash).
        exit_env = self.tmp / 'orig-exit.sh'
        exit_env.write_text('printf "exiting\\n" >&2\nexit 42\n')
        res_exit = subprocess.run(
            ['bash', '-c', 'printf "main_ran\\n"'],
            env={
                'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                'ORCA_TERMINAL_HANDLE': 'term_1198_exit',
                'BASH_ENV': str(bash_env_src),
                guard.ORIG_BASH_ENV: str(exit_env),
            },
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_exit.returncode, 42)
        self.assertEqual(res_exit.stdout, '')
        self.assertEqual(res_exit.stderr, 'exiting\n')

        # 4. ORCA.md documents the chained BASH_ENV expansion and native loading semantics.
        orca_doc = (ROOT / 'docs/agents/ORCA.md').read_text()
        self.assertIn('OM_SEND_GUARD_ORIG_BASH_ENV', orca_doc)
        self.assertIn('native Bash', orca_doc)

    def test_1198_a1_1_expansion_does_not_collide_with_caller_env_vars(self):
        """Regression test for a1.1: internal expansion state never shadows or clobbers caller env vars."""
        import om_send_guard as guard

        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'
        startup = self.tmp / 'collision-startup.sh'
        startup.write_text('export COLLISION_RAN=yes\ndeclare COLLISION_DECLARED=global_ok\n')

        for var_name in ('_om_prefix', '_om_rest', '_om_expanded', '_om_var', '_om_expand_ok', 'BASH_REMATCH'):
            with self.subTest(caller_var=var_name):
                res = subprocess.run(
                    [
                        'bash', '-eu', '-c',
                        f'printf "%s\\n%s\\n%s\\n%s\\n" "${{COLLISION_RAN:-}}" "${{COLLISION_DECLARED:-}}" "${{{var_name}:-}}" "$1"',
                        '_', 'outer_arg1',
                    ],
                    env={
                        'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                        'ORCA_TERMINAL_HANDLE': 'term_1198_a1_1',
                        'BASH_ENV': str(bash_env_src),
                        var_name: str(startup),
                        guard.ORIG_BASH_ENV: f'${{{var_name}}}',
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stderr, '')
                self.assertEqual(
                    res.stdout.splitlines(),
                    ['yes', 'global_ok', str(startup), 'outer_arg1'],
                )

        # Regression test for a2.2: inherited exported functions (including _om_orca_bash_env_expand)
        # are never overwritten or unset, whether OM_SEND_GUARD_ORIG_BASH_ENV is valid or missing.
        for label, orig_val in (('valid', str(startup)), ('missing', str(self.tmp / 'no-such-file.sh'))):
            with self.subTest(exported_fn_case=label):
                res_fn = subprocess.run(
                    [
                        'bash', '-c',
                        '_om_orca_bash_env_expand() { printf "caller_fn_ok"; }; '
                        'export -f _om_orca_bash_env_expand; '
                        f'BASH_ENV="{bash_env_src}" OM_SEND_GUARD_ORIG_BASH_ENV="{orig_val}" '
                        'ORCA_TERMINAL_HANDLE=term_1198_a2_2 '
                        'bash -c \'printf "%s|%s\\n" "$(type -t _om_orca_bash_env_expand || true)" "$(_om_orca_bash_env_expand)"\'',
                    ],
                    env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin'},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_fn.returncode, 0, res_fn.stderr)
                self.assertEqual(res_fn.stderr, '')
                self.assertEqual(res_fn.stdout.strip(), 'function|caller_fn_ok')


@requires_live
class LiveSendGuardTests(unittest.TestCase):
    def test_1189_live_installed_non_login_bash_c_resolves_installed_orca_wrapper(self):
        bash_env_src = ROOT / 'kit/templates/orca-bash-env.sh'
        host_env = {
            'HOME': os.environ.get('HOME', '/home/j3w1'),
            'PATH': '/home/j3w1/.gemini/antigravity-cli/bin:/home/j3w1/.config/orca/cli/bin:/usr/local/lib/om/orca-terminal:/usr/bin:/bin',
            'ORCA_TERMINAL_HANDLE': 'term_live_1189',
            'ORCA_CLI_COMMAND': '/home/j3w1/.config/orca/cli/bin/orca',
            'BASH_ENV': str(bash_env_src),
        }
        host_res = subprocess.run(
            ['bash', '-c', 'command -v git'],
            env=host_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(host_res.returncode, 0, host_res.stderr)
        self.assertEqual(host_res.stdout.strip(), '/usr/local/lib/om/orca-terminal/git')


class OrcaDocsGuidanceTests(unittest.TestCase):
    def test_orca_md_documents_array_loop_and_non_empty_check(self):
        text = (ROOT / 'docs/agents/ORCA.md').read_text()
        self.assertIn('arrays', text)
        self.assertIn('empty', text)
        self.assertIn('run:', text)


class PublicGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        import contextlib
        self.repo = support.git_repo(self.root / 'trial')
        self.enterContext(contextlib.chdir(self.repo))
        self.words = self.root / 'private-words'
        self.words.write_text('# synthetic\nliteral:MauveMoon\nregex:opal[0-9]+\n')
        self.words.chmod(0o640)
        self.gh = self.root / 'gh'
        self.fake_gh('#!/bin/sh\ncase "$*" in *--cache*) echo "$VISIBILITY";; *) echo SENT;; esac\n')
        self.gh.chmod(0o755)
        self.env = dict(HOME=str(self.root), GH_REPO='demo/trial', VISIBILITY='public',
                        PATH=f"{ROOT / 'kit/orca-terminal'}:{self.root}:/usr/bin", OM_CONTEXT='coding')

    def fake_gh(self, reply):
        # Only the flag declarations from each actual gh 2.108.0 --help, without descriptions.
        import shlex
        self.help = json.loads((ROOT / 'tests/fixtures/gh-2.108.0-flags.json').read_text())
        cases = [f'{shlex.quote(cmd + " --help")}) printf "%s" {shlex.quote(flags)}; exit 0;;'
                 for cmd, flags in self.help.items()]
        self.gh.write_text('#!/bin/sh\ncase "$*" in\n' + '\n'.join(cases) + '\nesac\n' + reply)

    def configure(self):
        import om_privacy as privacy
        self.enterContext(patch.object(privacy, 'CONFIG', self.root))
        self.enterContext(patch.object(privacy, 'ROOT_UID', os.getuid()))
        self.enterContext(patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())))
        return privacy

    def check(self, *args):
        import runpy
        import contextlib
        import io
        self.configure()
        main = runpy.run_path(str(ROOT / 'tools/check-public.py'))['main']
        result = self.root / ('report-' + str(len(list(self.root.glob('report-*')))))
        out = io.StringIO()
        with contextlib.redirect_stderr(out), contextlib.redirect_stdout(out):
            rc = main([str(self.repo), '--result', str(result), *args])
        report = result.read_text()
        self.assertNotIn('mauvemoon', (report + out.getvalue()).lower())
        self.assertNotIn('opal', (report + out.getvalue()).lower())
        return rc, report

    def test_all_outgoing_commits_and_refs_including_deleted_lines(self):
        from support import git
        git(self.repo, 'switch', '-qc', 'opal10')
        path = self.repo / 'MauveMoon'
        path.write_text('first\nopal11\n')
        git(self.repo, 'add', '-A')
        env = dict(os.environ, GIT_AUTHOR_NAME='opal12', GIT_AUTHOR_EMAIL='t@x',
                   GIT_COMMITTER_NAME='opal13', GIT_COMMITTER_EMAIL='t@x')
        subprocess.run(['git', 'commit', '-qm', 'opal14'], cwd=self.repo, env=env, check=True)
        git(self.repo, 'tag', '-a', 'opal15', '-m', 'opal16')
        path.unlink()
        git(self.repo, 'commit', '-qam', 'removed')
        rc, report = self.check('--refs')
        self.assertNotEqual(rc, 0)
        self.assertIn('rule 2', report)
        self.assertGreaterEqual(report.count('rule 3'), 7)
        privacy = self.configure()
        scan = privacy.Scan()
        scan.commits(self.repo, git(self.repo, 'rev-parse', 'HEAD').stdout.strip(),
                     [git(self.repo, 'rev-parse', 'HEAD^').stdout.strip()])
        self.assertIn('rule 3', scan.report())

    def test_export_archive_svg_and_compressed_picture_metadata(self):
        import zipfile
        import zlib
        from test_tools import SecretScanTests
        (self.repo / 'p.png').write_bytes(SecretScanTests.png_text(b'zTXt', b'key\0\0' + zlib.compress(b'MauveMoon')))
        (self.repo / 'v.svg').write_text('<svg><text>Mauve&#77;oon</text></svg>')
        with zipfile.ZipFile(self.repo / 'z.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('inside', 'safe\nOPAL42')
            archive.writestr('MauveMoon', 'safe')
        rc, report = self.check()
        self.assertNotEqual(rc, 0)
        for location in ('p.png', 'v.svg', 'z.zip', 'inside:2'):
            self.assertIn(location, report)
        self.assertGreaterEqual(report.count('rule 2'), 3)

    def test_named_picture_review_is_bound_to_bytes_and_path(self):
        import hashlib
        from test_tools import SecretScanTests
        path = self.repo / 'look.png'
        path.write_bytes(SecretScanTests.png_text(b'tEXt', b'k\0ok'))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        rc, report = self.check()
        self.assertNotEqual(rc, 0)
        self.assertIn(digest, report)
        reviews = self.root / 'picture-reviews'
        reviews.write_text(json.dumps(dict(path=path.name, reader='Ada', date='2026-01-01', sha256=digest)))
        reviews.chmod(0o640)
        self.assertEqual(self.check()[0], 0)
        path.write_bytes(SecretScanTests.png_text(b'tEXt', b'k\0new'))
        self.assertNotEqual(self.check()[0], 0)

    def test_jpeg_huffman_table_is_not_a_key_but_metadata_and_text_are_checked(self):
        from PIL import Image
        image = Image.new('RGB', (4, 4))
        path = self.repo / 'photo.jpg'
        image.save(path)
        rc, report = self.check()
        self.assertNotEqual(rc, 0)
        self.assertIn('needs visual review', report)
        self.assertNotIn('rule secret', report)

        for digits in ('456789', '56789'):
            table = digits + ':CDEFGHIJSTUVWXYZcdefghijstuvwxyz'
            for invented in (table[:-1] + 'Z', table + '0'):
                image.save(path, comment=invented.encode())
                self.assertTrue(invented.encode() in path.read_bytes())
                (self.repo / 'note.txt').write_text(invented)
                rc, report = self.check()
                self.assertNotEqual(rc, 0)
                self.assertNotIn(invented, report)
                for name in ('photo.jpg', 'note.txt'):
                    self.assertRegex(report, name + r':\d+ rule secret')

        self.words.write_text('literal:' + table)
        (self.repo / 'note.txt').write_text(table)
        self.assertIn('note.txt:1 rule 1', self.check()[1])

    def test_clean_self_missing_unsafe_and_slow_rules(self):
        for path in ('tools/check-public.py', 'kit/lib/om_privacy.py', 'kit/lib/om_privacy_gh.py'):
            shutil.copy(ROOT / path, self.repo)
        self.assertEqual(self.check()[0], 0)
        self.assertEqual(self.check('--refs')[0], 0)
        self.words.chmod(0o660)
        self.assertNotEqual(self.check()[0], 0)
        self.words.chmod(0o640)
        for bad in ('', 'regex:[', 'literal:', 'regex:(z+)+$'):
            self.words.write_text(bad)
            (self.repo / 'huge').write_text('z' * 500 + '!')
            self.assertNotEqual(self.check()[0], 0)
        self.words.unlink()
        self.assertIn('list', self.check()[1])

    def test_every_line_is_reported_without_repeating_its_contents(self):
        (self.repo / 'file').write_text('MauveMoon\nsafe\nMauveMoon')
        rc, report = self.check()
        self.assertEqual(rc, 1)
        self.assertIn('file:1 rule 2', report)
        self.assertIn('file:3 rule 2', report)

    def test_archive_limit_and_unreadable_export_block(self):
        import io
        import zipfile
        data = b'clean'
        for _ in range(6):
            output = io.BytesIO()
            with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
                archive.writestr('nested', data)
            data = output.getvalue()
        (self.repo / 'nested').write_bytes(data)
        self.assertIn('limit', self.check()[1])
        (self.repo / 'nested').unlink()
        (self.repo / 'link').symlink_to('missing')
        self.assertIn('Unreadable', self.check()[1])

    def test_review_repo_description_and_visibility(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        with patch.dict(os.environ, self.env):
            for command in (['edit', 'demo/trial'], ['create', 'demo/trial', '--public']):
                with self.subTest(command=command[0]), self.assertRaisesRegex(Refused, 'rule 2'):
                    gh_args(self.gh, ['repo', *command, '--description', 'MauveMoon'])
            with patch.dict(os.environ, VISIBILITY='private'), self.assertRaises(Refused):
                gh_args(self.gh, ['repo', 'edit', 'demo/trial', '--visibility=public'])

    def test_repo_edit_explicit_target_overrides_private_default(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        self.fake_gh('#!/bin/sh\ncase "$*" in\n'
                           ' *repos/demo/private*) echo private;;\n'
                           ' *repos/demo/public*) echo public;;\n'
                           ' *) exit 1;;\nesac\n')
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            edit = ['repo', 'edit', 'demo/public']
            for option in (['--default-branch', 'main'], ['--default-branch=main']):
                with self.subTest(option=option), self.assertRaisesRegex(Refused, 'rule 2'):
                    gh_args(self.gh, [*edit, *option, '--description', 'MauveMoon'])
            with self.assertRaises(Refused):
                gh_args(self.gh, [*edit, '--future-field', 'value', '--description', 'MauveMoon'])
            with self.assertRaises(Refused):
                gh_args(self.gh, [*edit, '--repo', 'demo/private', '--description', 'MauveMoon'])
            safe = [*edit, '--default-branch', 'main', '--description', 'Safe']
            self.assertEqual(gh_args(self.gh, safe), safe)
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/public')):
            private = ['repo', 'edit', 'demo/private', '--default-branch', 'main', '--description', 'Safe']
            self.assertEqual(gh_args(self.gh, private), private)
            with self.assertRaisesRegex(Refused, 'rule 2'):
                gh_args(self.gh, ['repo', 'edit', '--default-branch', 'demo/private', '--description', 'MauveMoon'])

    def test_every_possible_gh_target_must_be_private_for_exemption(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        self.fake_gh('#!/bin/sh\ncase "$*" in\n'
                           ' *repos/demo/private*) echo private;;\n'
                           ' *repos/demo/public*) echo public;;\n'
                           ' *) exit 1;;\nesac\n')
        commands = (
            'repo edit {repo} -d MauveMoon',
            'issue create --repo={repo} --title Title --body MauveMoon',
            'issue comment https://github.com/{repo}/issues/1 --body MauveMoon',
            'pr edit 1 -R {repo} --body MauveMoon',
            'pr review https://github.com/{repo}/pull/2 -c -b MauveMoon',
            'release create tag -R{repo} --notes MauveMoon',
            'label edit label --repo {repo} --description MauveMoon',
            'api repos/{repo}/issues -f body=MauveMoon',
        )
        for template in commands:
            for default, target in (('private', 'public'), ('public', 'private'), ('private', 'private')):
                args = template.format(repo='demo/' + target).split()
                with self.subTest(template=template, default=default), patch.dict(os.environ, dict(self.env, GH_REPO='demo/' + default)):
                    if default == target:
                        self.assertEqual(gh_args(self.gh, args), args)
                        ambiguous = [args[0], '--invented', 'value', *args[1:]]
                        with self.assertRaisesRegex(Refused, '--invented'):
                            gh_args(self.gh, ambiguous)
                    else:
                        with self.assertRaises(Refused):
                            gh_args(self.gh, args)
                        with self.assertRaises(Refused):
                            gh_args(self.gh, [args[0], '--invented', 'value', *args[1:]])
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            with self.assertRaises(Refused):
                gh_args(self.gh, ['api', '--future', 'repos/demo/private/issues',
                                  'repos/demo/public/issues', '-f', 'title=MauveMoon'])
            for extra in (['--future', 'demo/public'], ['--future=demo/public'], ['--repo', 'demo/public'],
                          ['--future', 'https://github.com/demo/public/issues/1']):
                with self.subTest(extra=extra), self.assertRaises(Refused):
                    gh_args(self.gh, ['issue', 'comment', '1', '--repo', 'demo/private', *extra, '--body', 'MauveMoon'])
            for body in ('demo/public', 'https://github.com/demo/public/issues/1'):
                with self.assertRaisesRegex(Refused, '--future'):
                    gh_args(self.gh, ['issue', 'comment', '1', '--future', 'value', '--body', body])
                args = ['issue', 'comment', '1', '--body', body]
                self.assertEqual(gh_args(self.gh, args), args)

    def test_host_qualified_edit_does_not_inherit_private_default(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        self.fake_gh('case "$*" in *repos/demo/public*) echo public;; *repos/demo/private*) echo private;; esac')
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            for target in ('github.com/demo/public', 'https://github.com/demo/public', 'other.invalid/demo/public'):
                with self.subTest(target=target), self.assertRaises(Refused):
                    gh_args(self.gh, ['repo', 'edit', target, '--enable-auto-merge', '--description', 'MauveMoon'])
            with self.assertRaises(Refused):
                gh_args(self.gh, ['repo', 'edit', 'demo/missing', '--visibility', 'private',
                                  '--accept-visibility-change-consequences'])

    def test_pr_shorthand_cannot_swallow_the_public_target(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        self.fake_gh('case "$*" in *repos/demo/public*) echo public;; *repos/demo/private*) echo private;; esac')
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            for command in ('pr merge 1 -m --repo=demo/public --body MauveMoon',
                            'pr review 1 -cRdemo/public -b MauveMoon',
                            'pr merge 1 -mdRgithub.com/demo/public -bMauveMoon'):
                with self.subTest(command=command.split()[1]), self.assertRaisesRegex(Refused, 'rule 2'):
                    gh_args(self.gh, command.split())
            private = 'pr create --repo demo/private --head orca/fix --base main --title Title --body Note'.split()
            self.assertEqual(gh_args(self.gh, private), private)

    def test_delegated_help_short_attached_and_bundled_forms(self):
        from om_privacy_gh import flag_table, gh_args, options, Refused, all_private
        self.configure()
        self.fake_gh('case "$*" in *repos/demo/public*) echo public;; *repos/demo/private*) echo private;; esac')
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            for command, fixture in self.help.items():
                with self.subTest(command=command):
                    table = flag_table(self.gh, command.split())
                    with self.assertRaisesRegex(Refused, '--invented'):
                        gh_args(self.gh, [*command.split(), '--invented=opaque'])
                    for row in fixture.splitlines():
                        if not row.startswith('-'):
                            continue
                        names = row.split(', ')
                        name = names[-1].split('[')[0].split()[0]
                        switch = names[-1].endswith('[=true|false]')
                        forms = [[name], [name + '=false']] if switch else [[name, 'text'], [name + '=text']]
                        if len(names) == 2:
                            short = names[0]
                            forms += [[short], [short + '=false']] if switch else [
                                [short, 'text'], [short + 'text'], [short + '=text']]
                        for form in forms:
                            value = ('false' if '=' in form[0] else None) if switch else 'text'
                            self.assertEqual(options(table, form), ([(name, value)], []), form)
                        if '-R' not in table or name == '--repo':
                            continue
                        target = '-Rgithub.com/demo/public'
                        argv = ([names[0] + target[1:]] if switch and len(names) == 2 else
                                [names[0].split()[0].split('[')[0], *([] if switch else ['text']), target])
                        pairs, words = options(table, argv)
                        self.assertEqual(pairs[-1], ('--repo', 'github.com/demo/public'))
                        self.assertFalse(all_private(self.gh, pairs, words))

    def test_bad_or_incomplete_flag_list_and_extra_words_stop(self):
        from om_privacy_gh import gh_args, Refused
        with patch.dict(os.environ, dict(self.env, VISIBILITY='private')):
            for command in ('repo edit demo/private extra', 'pr merge 1 extra', 'issue create extra',
                            'issue edit 2 leftover --body Note', 'api one two'):
                with self.subTest(command=command), self.assertRaises(Refused):
                    gh_args(self.gh, command.split())
            for text in ('FLAGS\n-m, --merge[=true|false]', 'FLAGS\n-m, --merge\n\nINHERITED FLAGS\n--help[=true|false]'):
                self.gh.write_text('#!/bin/sh\nprintf "%s" "' + text + '"\n')
                with self.assertRaisesRegex(Refused, 'help'):
                    gh_args(self.gh, ['pr', 'merge', '1', '-m'])

    def test_flag_diagnostics_never_print_a_match_or_attached_value(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        for arg in ('--MauveMoon', '--invented=MauveMoon'):
            with self.assertRaises(Refused) as caught:
                gh_args(self.gh, ['pr', 'merge', '1', arg])
            self.assertNotIn('MauveMoon', str(caught.exception))

    def test_unreadable_help_blocks_even_private(self):
        from om_privacy_gh import gh_args, Refused
        self.gh.write_text('#!/bin/sh\necho private\n')
        with patch.dict(os.environ, self.env), self.assertRaisesRegex(Refused, 'help'):
            gh_args(self.gh, ['issue', 'comment', '1', '-b', 'Note'])

    def test_private_looking_tag_or_label_cannot_replace_checkout(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        support.git(self.repo, 'remote', 'add', 'origin', 'https://github.com/demo/public.git')
        self.fake_gh('case "$*" in *repos/demo/private*) echo private;; *) echo public;; esac')
        with patch.dict(os.environ, self.env):
            os.environ.pop('GH_REPO')
            for command in ('release edit github.com/demo/private/v1 --draft=false',
                            'label create github.com/demo/private -d MauveMoon',
                            'issue comment 1 -R demo/private -b MauveMoon'):
                with self.subTest(command=command.split()[0]), self.assertRaises(Refused):
                    gh_args(self.gh, command.split())

    def test_only_the_exact_attestation_verify_command_is_a_read(self):
        from om_privacy_gh import gh_args, Refused
        for command in ('attestation verify archive.tar.gz --repo demo/trial', 'release download v0.6.630'):
            self.assertEqual(gh_args(self.gh, command.split()), command.split())
        for command in ('attestation', 'attestation download', 'attestation trusted-root',
                        'attestation publish', 'attestation verify-other', 'attestation.verify'):
            with self.subTest(command=command), self.assertRaises(Refused):
                gh_args(self.gh, command.split())

    def test_public_routing_across_gh_reference(self):
        from om_privacy_gh import classification, gh_args, Refused
        rows = json.loads((ROOT / 'tests/fixtures/gh-2.108.0-reference.json').read_text())
        self.assertEqual(len(set().union(*rows.values())), 243)
        for mode, commands in rows.items():
            for name in commands:
                with self.subTest(name=name):
                    self.assertEqual(classification(name.split()), mode)
        for name in ('workflow publish', 'new-family view', 'repo new', 'pr clone', 'cache dispatch'):
            self.assertEqual(classification(name.split()), 'private')
        with patch.dict(os.environ, self.env):
            for name in ('workflow run', 'cache delete', 'label clone', 'repo delete', 'run dispatch'):
                with self.assertRaises(Refused):
                    gh_args(self.gh, name.split() + ['demo/trial'])

    def test_public_pr_ready_allows_only_a_number_and_supported_options(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        with patch.dict(os.environ, self.env):
            for command in ('pr ready 42', 'pr ready 42 --undo',
                            'pr ready 42 --undo --repo=demo/trial', 'pr ready'):
                with self.subTest(command=command):
                    args = command.split()
                    exec_env = {}
                    self.assertEqual(gh_args(self.gh, args, exec_env), args)
                    self.assertEqual(exec_env.get('GH_PROMPT_DISABLED'), '1')
            for command in ('pr ready 42 --invented', 'pr ready 42 --help',
                            'pr ready 42 --body text', 'pr ready 42 --body-file input.txt',
                            'pr ready 42 43', 'pr ready branch',
                            'pr ready https://github.com/demo/trial/pull/42',
                            'pr unknown-command 42', 'pr lock 42'):
                with self.subTest(command=command), self.assertRaises(Refused):
                    gh_args(self.gh, command.split())

    def test_public_copy_and_workflow_actions_are_not_reads(self):
        from om_privacy_gh import gh_args, Refused
        self.fake_gh('case "$*" in *repos/demo/private*) echo private;; *) echo public;; esac')
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            for command in ('label clone demo/private', 'workflow run publish.yml -f title=MauveMoon', 'cache delete 3'):
                for dest in ('public', 'private'):
                    args = [*command.split(), '-R', 'demo/' + dest]
                    with self.subTest(command=command.split()[0], dest=dest):
                        if dest == 'public':
                            with self.assertRaises(Refused):
                                gh_args(self.gh, args)
                        else:
                            self.assertEqual(gh_args(self.gh, args), args)

    def test_private_template_cannot_create_an_unchecked_repository(self):
        from om_privacy_gh import gh_args, Refused
        with patch.dict(os.environ, dict(self.env, VISIBILITY='private')), self.assertRaises(Refused):
            gh_args(self.gh, ['api', 'repos/demo/trial/generate', '-f', 'owner=demo',
                              '-f', 'name=sample', '-F', 'private=false'])

    def test_repo_delete_checks_operand(self):
        from om_privacy_gh import gh_args, Refused
        self.fake_gh('case "$*" in *repos/demo/private*) echo private;; *) echo public;; esac')
        with patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            with self.assertRaises(Refused):
                gh_args(self.gh, ['repo', 'delete', 'demo/public', '--yes'])
            args = ['repo', 'delete', 'demo/private', '--yes']
            self.assertEqual(gh_args(self.gh, args), args)

    def test_review_gh_alias_cannot_use_private_default(self):
        from om_privacy_gh import gh_args, Refused
        with patch.dict(os.environ, dict(self.env, VISIBILITY='private')), self.assertRaises(Refused):
            gh_args(self.gh, ['shortcut', 'MauveMoon'])

    def test_review_opaque_rest_writes(self):
        import base64
        from om_privacy_gh import gh_args, Refused
        self.configure()
        with patch.dict(os.environ, self.env):
            for method, route, field in (('PUT', 'contents/file', 'content=' + base64.b64encode(b'MauveMoon').decode()),
                                         ('POST', 'git/refs', 'sha=' + 'a' * 40),
                                         ('POST', 'releases', 'generate_release_notes=true'),
                                         ('PATCH', 'releases/1', 'draft=false')):
                with self.subTest(route=route), self.assertRaises(Refused):
                    gh_args(self.gh, ['api', 'repos/demo/trial/' + route, '-X', method, '-F', field])
            source = self.root / 'release'
            source.write_text('{"generate_release_notes":true}')
            with self.assertRaises(Refused):
                gh_args(self.gh, ['api', 'repos/demo/trial/releases', '--input', str(source)])
            clean = ['api', 'repos/demo/trial/issues/1/comments', '--raw-field=body=safe']
            self.assertEqual(gh_args(self.gh, clean), clean)

    def test_review_draft_cannot_publish_unseen_assets(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        with patch.dict(os.environ, self.env), self.assertRaises(Refused):
            gh_args(self.gh, ['release', 'edit', 'v1', '--draft=false'])

    def test_review_git_alias_cannot_skip_pre_push(self):
        target = self.root / 'target.git'
        support.git(self.root, 'init', '-q', '--bare', str(target))
        for alias in ('push', 'push --no-verify'):
            with self.subTest(alias=alias):
                p = subprocess.run(['git', '-c', 'alias.publish=' + alias, 'publish', str(target), 'HEAD:main'],
                                   env=self.env, cwd=self.repo, capture_output=True, text=True)
                self.assertNotEqual(p.returncode, 0)
        self.assertEqual(support.git(target, 'branch', '--list').stdout, '')

    def test_review_outer_path_stays_masked(self):
        import io
        import zipfile
        privacy = self.configure()
        self.words.write_text('regex:^MauveMoon[.]zip$\nliteral:LilacHill')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('child', 'LilacHill')
        scan = privacy.Scan()
        scan.file('MauveMoon.zip', buf.getvalue())
        with self.assertRaises(privacy.Refused) as caught:
            scan.require_clean()
        for output in (scan.report(), str(caught.exception)):
            self.assertIn('rule 2', output)
            self.assertNotIn('MauveMoon', output)

    def test_review_embedded_picture_needs_inspection(self):
        import base64
        from test_tools import SecretScanTests
        png = base64.b64encode(SecretScanTests.png_text(b'tEXt', b'k\0safe')).decode()
        (self.repo / 'drawing.svg').write_text(f'<svg><image href="data:image/png;base64,{png}"/></svg>')
        self.assertNotEqual(self.check()[0], 0)

    def test_review_compressed_svg_has_decoded_text(self):
        import gzip
        for name in ('a.svgz', 'b.svg.gz'):
            with self.subTest(name=name):
                path = self.repo / name
                path.write_bytes(gzip.compress(b'<?xml version="1.0"?><svg><text>Mauve&#77;oon</text></svg>'))
                self.assertIn('rule 2', self.check()[1])
                path.unlink()

    def assert_binary_review(self, name, data):
        import hashlib
        path = self.repo / name
        path.write_bytes(data)
        rc, report = self.check()
        digest = hashlib.sha256(data).hexdigest()
        self.assertNotEqual(rc, 0)
        self.assertIn('needs visual review', report)
        self.assertIn(digest, report)
        self.assertNotIn('private data', report)
        reviews = self.root / 'picture-reviews'
        reviews.write_text(json.dumps(dict(path=name, sha256=digest, reader='Ada', date='2026-01-01')))
        reviews.chmod(0o640)
        self.assertEqual(self.check()[0], 0)
        path.unlink()
        reviews.unlink()

    def test_review_unsupported_zstd_is_never_clean(self):
        from compression import zstd
        for name in ('art.tzst', 'art.zstd', 'art.bin'):
            with self.subTest(name=name):
                self.assert_binary_review(name, zstd.compress(b'private data'))

    def test_unknown_binary_and_lz4_picture_need_review(self):
        import io
        import tarfile
        from test_tools import SecretScanTests
        png = SecretScanTests.png_text(b'tEXt', b'k\0private data')
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w') as tar:
            member = tarfile.TarInfo('look.png')
            member.size = len(png)
            tar.addfile(member, io.BytesIO(png))
        data = subprocess.run(['lz4', '-c'], input=buf.getvalue(), capture_output=True, check=True).stdout
        self.assert_binary_review('art.tar.lz4', data)
        self.assert_binary_review('another.format', b'\x00private data')
        self.assert_binary_review('unknown', b'\xffprivate data')

    def test_lfs_pointers_stop_before_the_upload_hook(self):
        import contextlib
        from om_privacy_gh import push, Refused
        self.configure()
        pointer = 'version https://git-lfs.github.com/spec/v1\noid sha256:' + 'a' * 64 + '\nsize 52\n'
        (self.repo / 'notes.txt').write_text(pointer)
        support.git(self.repo, 'add', 'notes.txt')
        support.git(self.repo, 'commit', '-qm', 'store notes')
        oid = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        update = f'refs/heads/main {oid} refs/heads/main ' + '0' * 40
        with contextlib.chdir(self.repo), patch.dict(os.environ, self.env):
            with self.assertRaisesRegex(Refused, 'LFS'):
                push(self.gh, 'git@github.com:demo/trial.git', [update])
            with patch.dict(os.environ, VISIBILITY='private'):
                push(self.gh, 'git@github.com:demo/trial.git', [update])

    def test_real_hook_stops_pointer_before_local_lfs_hook(self):
        import shlex
        from om_send_guard import check_git_args
        from support import git
        git(self.root, 'init', '-q', '--bare', 'target.git')
        (self.repo / 'notes').write_text('version https://git-lfs.github.com/spec/v1\noid sha256:' + 'a'*64 + '\nsize 8\n')
        git(self.repo, 'add', 'notes')
        git(self.repo, 'commit', '-qm', 'pointer')
        ssh = self.root / 'ssh'
        ssh.write_text('#!/bin/sh\nexec git-receive-pack "$HOME/target.git"\n')
        ssh.chmod(0o755)
        hook = self.repo / '.git/hooks/pre-push'
        hook.write_text('#!/bin/sh\n[ "$GIT_LFS_SKIP_PUSH" = 1 ] || cat > "$HOME/upload"\n')
        hook.chmod(0o755)
        args = ['-C', str(self.repo), 'push', 'git@github.com:demo/trial.git', 'HEAD:main']
        env = dict(self.env, GIT_SSH_COMMAND=str(ssh), GIT_SSH_VARIANT='ssh')
        # Supply only the synthetic policy to the actual pre-push program.
        shim = self.root / 'fixture.py'
        shim.write_text('import os, sys, runpy, pathlib\n'
                        f'sys.path.insert(0, {str(ROOT / "kit/lib")!r})\n'
                        'import om_core, om_privacy as p\n'
                        'om_core.uidgid = lambda: (os.getuid(), os.getgid())\n'
                        'p.CONFIG = pathlib.Path.home()\np.ROOT_UID = os.getuid()\n'
                        'sys.argv.pop(0)\nrunpy.run_path(sys.argv[0], run_name="__main__")\n')
        for visibility in ('public', 'private'):
            run_env = dict(env, VISIBILITY=visibility)
            with patch.dict(os.environ, run_env):
                self.assertIsNone(check_git_args(args, run_env))
            run_env['GIT_CONFIG_VALUE_1'] = run_env['GIT_CONFIG_VALUE_1'].replace(' -I ', ' -I ' + shlex.quote(str(shim)) + ' ')
            p = subprocess.run(['/usr/bin/git', *args], env=run_env, capture_output=True, text=True)
            if visibility == 'public':
                self.assertNotEqual(p.returncode, 0)
                self.assertIn('LFS', p.stderr)
            else:
                self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual((self.root / 'upload').exists(), visibility == 'private')

    def test_direct_lfs_upload_preserves_private_backups_only(self):
        support.git(self.repo, 'remote', 'add', 'origin', 'git@github.com:demo/trial.git')
        fake = self.root / 'git'
        fake.write_text('#!/bin/sh\necho UPLOAD\n')
        fake.chmod(0o755)
        for visibility in ('public', '', 'private'):
            with self.subTest(visibility=visibility):
                p = subprocess.run(['git', '-C', str(self.repo), '-c', 'lfs.url=ssh://git@github.com/demo/trial.git',
                                    'lfs', 'push', 'origin', 'main'], env=dict(self.env, VISIBILITY=visibility),
                                   capture_output=True, text=True)
                self.assertEqual('UPLOAD' in p.stdout, visibility == 'private')
                if visibility != 'private':
                    self.assertIn('not proved private', p.stderr)

    def test_private_lfs_checks_worktree_index_head_and_bare_mirror(self):
        from om_send_guard import private_lfs, check_git_args
        from support import git
        url = 'git@github.com:demo/trial.git'
        git(self.repo, 'remote', 'add', 'origin', url)
        override = self.repo / '.lfsconfig'
        child = self.repo / 'nested'
        child.mkdir()
        def allowed(repo):
            return private_lfs(['-C', str(repo)], 'origin', self.env)
        def blocked(stage, repo):
            with self.subTest(stage=stage):
                self.assertFalse(allowed(repo))
                env = dict(self.env)
                self.assertIsNotNone(check_git_args(['-C', str(repo), 'lfs', 'push', 'origin', 'main'], env))
                hook = self.repo / '.git/hooks/pre-push'
                hook.write_text('#!/bin/sh\nexit 0\n')
                hook.chmod(0o755)
                if repo == child:
                    self.assertIsNone(check_git_args(['-C', str(repo), 'push', 'origin', 'main'], env))
                    self.assertEqual(env.get('GIT_LFS_SKIP_PUSH'), '1')
        with patch.dict(os.environ, dict(self.env, VISIBILITY='private')):
            self.assertTrue(allowed(child))
            override.write_text('[lfs]\nurl = https://github.com/demo/public.git\n')
            blocked('working file', child)
            git(self.repo, 'add', '.lfsconfig')
            override.unlink()
            blocked('index only', child)
            git(self.repo, 'commit', '-qm', 'fixture override')
            git(self.repo, 'rm', '-q', '--cached', '.lfsconfig')
            blocked('HEAD only', child)
            mirror = self.root / 'mirror.git'
            git(self.root, 'clone', '--bare', '-q', str(self.repo), str(mirror))
            git(mirror, 'remote', 'set-url', 'origin', url)
            blocked('bare mirror', mirror)
            git(self.repo, 'commit', '-qm', 'remove override')
            self.assertTrue(allowed(child))
            git(mirror, 'update-ref', 'HEAD', 'HEAD^')
            self.assertTrue(allowed(mirror))
            lstat = os.lstat
            def inaccessible(path, *args, **kwargs):
                if path == override:
                    raise PermissionError
                return lstat(path, *args, **kwargs)
            with patch('os.lstat', side_effect=inaccessible):
                self.assertFalse(allowed(child))
            with patch.dict(self.env, GIT_INDEX_FILE=str(child)):
                self.assertFalse(allowed(child))

    def test_private_lfs_all_and_unknown_options(self):
        from om_send_guard import check_git_args
        support.git(self.repo, 'remote', 'add', 'origin', 'git@github.com:demo/trial.git')
        with patch.dict(os.environ, dict(self.env, VISIBILITY='private')):
            command = ['-C', str(self.repo), 'lfs', 'push']
            for args in (['--all', 'origin'], ['origin', '--all']):
                with self.subTest(args=args):
                    self.assertIsNone(check_git_args(command + args, dict(self.env)))
            for args in (['--unknown', 'origin'], ['origin', '--unknown'], ['--all']):
                with self.subTest(args=args):
                    self.assertIsNotNone(check_git_args(command + args, dict(self.env)))

    def test_review_physical_rule_numbers(self):
        privacy = self.configure()
        rules = privacy.rules('# note\u2028literal:example\r\nliteral:word\r\n'.encode())
        self.assertEqual([n for n, _ in rules], [2])

    def test_review_other_group_cannot_provide_policy(self):
        privacy = self.configure()
        with patch('om_core.uidgid', return_value=(os.getuid(), self.words.stat().st_gid + 1)):
            self.assertFalse(privacy.policy_file(privacy.WORDS))

    def test_managed_command_inventory(self):
        """Exercise kit, tools, Pod and guide call shapes. Never execute their effects."""
        import contextlib
        import io
        import shlex
        from om_privacy_gh import gh_args, push, Refused
        from om_send_guard import check_git_args
        self.configure()
        oid = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        update = f'refs/heads/main {oid} refs/heads/main ' + '0' * 40
        calls = (
            'auth status --json hosts', 'auth login --web --git-protocol https', 'auth setup-git --hostname github.com',
            'auth git-credential get', 'api user --jq .login', 'api repos/demo/trial/git/trees/main?recursive=1',
            'api repos/demo/trial/compare/base...main', 'api repos/demo/trial/commits/main',
            'api repos/demo/trial/tarball/main', 'api --hostname github.com repos/demo/trial',
            'api --paginate --slurp repos/demo/trial/issues/1/events?per_page=100',
            'api -H "Accept: application/vnd.github+json" repos/demo/trial/pulls/1',
            'api -X GET search/issues -f q=state:open -F page=1 --jq .items',
            'api graphql -f "query=query { viewer { login } }"', 'api graphql --raw-field query={viewer{login}}',
            'search issues --owner demo --state open', 'run view 1 --attempt 1 --json jobs', 'run list --repo demo/trial',
            'repo view demo/trial --json name,visibility', 'repo clone demo/trial local',
            'repo deploy-key list --repo demo/trial', 'repo edit demo/trial --enable-wiki=false --enable-projects=false',
            'issue view 1 --repo demo/trial --json number,labels', 'issue list --state open --repo demo/trial',
            'issue create --repo demo/trial --title Title --body-file -', 'issue edit 1 --repo demo/trial --body-file -',
            'issue comment 1 --repo demo/trial --body-file -', 'issue comment 1 --repo demo/trial --body Note',
            'issue edit 1 --repo demo/trial --add-label ready --remove-label wait:date',
            'issue close 1 --repo demo/trial --reason completed', 'pr view 1 --repo demo/trial --json state',
            'pr list --state open --head topic --json number', 'pr list --base main --repo demo/trial --json number',
            'pr checks 1 --required --json name,bucket,state',
            'pr create --repo demo/trial --title Title --body-file - --head topic --base main',
            'release create v1 --title First --notes Notes',
            *('pr merge 1 --repo demo/trial --' + method + ' --match-head-commit ' + oid
              for method in ('merge', 'squash', 'rebase')),
        )
        support.git(self.repo, 'remote', 'add', 'origin', 'git@github.com:demo/trial.git')
        git_commands = ('add archive branch bundle cat-file checkout clean clone commit commit-tree config count-objects '
                        'diff diff-index diff-tree fetch for-each-ref fsck hash-object init lfs log ls-files ls-remote '
                        'ls-tree merge merge-base merge-tree read-tree remote reset rev-list rev-parse show show-ref '
                        'status symbolic-ref update-index update-ref worktree write-tree').split()
        for visibility in ('private', 'public'):
            with patch.dict(os.environ, dict(self.env, VISIBILITY=visibility)), contextlib.chdir(self.repo):
                for call in (*calls, f'repo create demo/trial --{visibility} --source . --remote origin'):
                    with self.subTest(call=call, visibility=visibility), patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'Note'))):
                        result = gh_args(self.gh, shlex.split(call))
                        self.assertTrue(result)
                        for arg in result:
                            if '/proc/self/fd/' in arg:
                                os.close(int(arg.rsplit('/', 1)[1]))
                for call in ('repo deploy-key add - --repo demo/trial', 'repo deploy-key delete 1 --repo demo/trial'):
                    if visibility == 'private':
                        self.assertEqual(gh_args(self.gh, shlex.split(call)), shlex.split(call))
                    else:
                        with self.assertRaises(Refused):
                            gh_args(self.gh, shlex.split(call))
                for call in (*git_commands, 'lfs push origin main', 'push origin HEAD:refs/heads/train',
                             '-C . push --quiet -u origin main', 'push origin --delete topic',
                             'push --quiet --force-with-lease=refs/heads/topic:' + oid + ' origin :refs/heads/topic',
                             '--no-replace-objects -C . -c push.default=nothing push --no-follow-tags --no-signed '
                             '--force-with-lease=refs/heads/main:' + oid + ' -- origin ' + oid + ':refs/heads/main'):
                    env = dict(self.env)
                    if call.startswith('lfs push') and visibility != 'private':
                        self.assertIn('not proved private', check_git_args(shlex.split(call), env))
                        continue
                    self.assertIsNone(check_git_args(shlex.split(call), env), call)
                    if 'push' in call or call == 'lfs':
                        self.assertIn('pre-push', env.values())
                push(self.gh, 'https://github.com/demo/trial.git', [update])
                push(self.gh, str(self.repo), [update])  # local pin update within this same checkout
                self.assertIn('hook', check_git_args(['push', '--no-verify', 'origin', 'main'], dict(self.env)))

    def test_public_repo_and_alias_limits(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        with patch.dict(os.environ, self.env):
            for args in (['repo', 'create', 'demo/trial'], ['repo', 'create', 'demo/trial', '--public', '--push'],
                         ['repo', 'create', 'demo/trial', '--public', '--template=demo/source'],
                         ['repo', 'edit', 'demo/trial', '--add-topic', 'MauveMoon'],
                         ['repo', 'edit', 'demo/trial', '--homepage', 'https://example.org/MauveMoon'],
                         ['extension', 'exec', 'other'], ['gist', 'create', 'file'], ['co', '1']):
                with self.subTest(command=args[0]), self.assertRaises(Refused):
                    gh_args(self.gh, args)
            self.gh.write_text('#!/bin/sh\necho "co: pr checkout"\n')
            self.assertEqual(gh_args(self.gh, ['co', '1']), ['pr', 'checkout', '1'])

    def test_public_gh_forms_and_unknown_visibility(self):
        from om_privacy_gh import gh_args
        import io
        privacy = self.configure()
        body = self.root / 'body'
        body.write_text('MauveMoon')
        with patch.dict(os.environ, self.env):
            for args in (['issue', 'create', '-t', 'MauveMoon', '-b', 'x'],
                         ['pr', 'review', '2', '-c', '-F', str(body)], ['issue', 'comment', '2', '-F', '-'],
                         ['release', 'create', 'v1', '--notes=MauveMoon'],
                         ['release', 'create', 'v1', '-F', str(body)],
                         ['api', 'repos/demo/trial/issues', '-f', 'body=MauveMoon'],
                         ['api', 'repos/demo/trial/issues', '-F', 'body=@' + str(body)]):
                with self.subTest(command=args[0]), patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'MauveMoon'))):
                    with self.assertRaises(privacy.Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertIn('rule 2', str(caught.exception))
                    self.assertNotIn('MauveMoon', str(caught.exception))
            for args in (['pr', 'create', '--web'], ['mystery'], ['issue', 'edit', '1', '--editor']):
                with self.assertRaisesRegex(privacy.Refused, 'explicit'):
                    gh_args(self.gh, args)
            body.write_text('safe')
            command = gh_args(self.gh, ['issue', 'comment', '2', '--body-file', str(body)])
            body.write_text('MauveMoon')
            pinned = pathlib.Path(command[-1].split('=', 1)[1])
            self.assertEqual(pinned.read_text(), 'safe')
            os.close(int(pinned.name))
            body.write_text(r'{"body":"Mauve\u004doon"}')
            with self.assertRaisesRegex(privacy.Refused, 'rule 2'):
                gh_args(self.gh, ['api', 'repos/demo/trial/issues', '--input', str(body)])
        for visibility, ok in (('private', True), ('', False)):
            p = subprocess.run(['gh', 'issue', 'comment', '2', '-b', 'MauveMoon'],
                               env=dict(self.env, VISIBILITY=visibility), text=True, capture_output=True)
            self.assertEqual('SENT' in p.stdout, ok)
            if not ok:
                self.assertIn('visibility', p.stderr)

    def test_gh_completion_passes_directly_while_writes_stay_checked(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()
        with patch.dict(os.environ, dict(self.env, VISIBILITY='')):
            self.assertEqual(gh_args(self.gh, ['completion', '--shell', 'zsh']), ['completion', '--shell', 'zsh'])
            self.assertEqual(gh_args(self.gh, ['completion', '-s', 'bash']), ['completion', '-s', 'bash'])
        p = subprocess.run(['gh', 'completion', '--shell', 'zsh'],
                           env=dict(self.env, VISIBILITY=''), text=True, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('SENT', p.stdout)
        with patch.dict(os.environ, self.env):
            with self.assertRaisesRegex(Refused, 'rule 2'):
                gh_args(self.gh, ['issue', 'create', '--repo', 'demo/trial', '--title', 'Title', '--body', 'MauveMoon'])
            with self.assertRaisesRegex(Refused, 'rule 2'):
                gh_args(self.gh, ['api', 'repos/demo/trial/issues', '-f', 'body=MauveMoon'])

    def test_inspected_public_writes_disable_cli_prompts(self):
        import om_send_guard as guard
        self.configure()
        for command in ('pr merge 1', 'pr merge 1 --squash', 'issue comment 1 --body Note',
                        'pr review 1 --approve --body Note', 'release create v1 --notes Note',
                        'api repos/demo/trial/issues -f title=Title', 'repo create demo/new --public',
                        'repo edit demo/trial --visibility private --accept-visibility-change-consequences',
                        'pr view 1', 'pr merge 1 --repo demo/private'):
            private = 'demo/private' in command
            env = dict(self.env, GH_PROMPT_DISABLED='0', VISIBILITY='private' if private else 'public')
            with self.subTest(command=command), patch.dict(os.environ, env), patch.object(
                    sys, 'argv', [str(ROOT / 'kit/orca-terminal/gh'), *command.split()]), patch('os.execve') as execute:
                self.assertEqual(guard.main('gh'), 0)
                passed = execute.call_args.args[2]
                self.assertEqual(passed['GH_PROMPT_DISABLED'], '0' if private or command == 'pr view 1' else '1')

    def test_public_writes_refuse_editors_and_generated_text(self):
        from om_privacy_gh import gh_args, Refused, TEXT
        self.configure()
        with patch.dict(os.environ, self.env):
            for command, fixture in self.help.items():
                if command.replace(' ', '.') not in TEXT:
                    continue
                for flag in ('--editor', '--web', '--fill', '--recover', '--template', '--generate-notes', '--notes-from-tag'):
                    if flag not in fixture:
                        continue
                    args = command.split()
                    if args[0] == 'api':
                        args.extend(['repos/demo/trial/issues', '-f', 'title=Title'])
                    elif args[0] == 'repo':
                        args.extend(['demo/trial', '--public'])
                    elif args[0] == 'release':
                        args.extend(['v1', '--notes', 'Note'])
                    elif args[1] == 'create':
                        args.extend(['--title', 'Title', '--body', 'Note'])
                    else:
                        args.extend(['1', '--body', 'Note'])
                    with self.subTest(command=command, flag=flag), self.assertRaises(Refused):
                        gh_args(self.gh, args + [flag, 'fixture'] if flag in ('--recover', '--template') else args + [flag])

    def test_cli_reads_do_not_need_policy_or_visibility(self):
        from om_privacy_gh import gh_args, Refused
        with patch('om_privacy_gh.private', side_effect=AssertionError('unexpected visibility read')):
            for args in (['api', '-X', 'GET', 'search/issues', '-f', 'q=state:open'],
                         ['api', 'graphql', '-f', 'query=query { viewer { login } }'],
                         ['api', 'graphql', '--raw-field', 'query={viewer{login}}']):
                with self.subTest(endpoint=args[1]):
                    self.assertEqual(gh_args(self.gh, args), args)
            with self.assertRaises(Refused):
                gh_args(self.gh, ['api', 'graphql', '-f', 'query=mutation { change }'])

    def test_disabled_pre_push_event_is_not_a_private_answer(self):
        target = self.root / 'target.git'
        support.git(self.root, 'init', '-q', '--bare', str(target))
        support.git(self.repo, 'config', 'hook.pre-push.enabled', 'false')
        p = subprocess.run(['git', 'push', str(target), 'HEAD:main'], cwd=self.repo,
                           env=self.env, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('hook', p.stderr)
        self.assertEqual(support.git(target, 'branch', '--list').stdout, '')

    def test_public_hook_checks_actual_source_and_destination(self):
        import contextlib
        from om_privacy_gh import push
        privacy = self.configure()
        oid = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        update = f'refs/heads/main {oid} refs/heads/main ' + '0' * 40
        with patch.dict(os.environ, self.env), contextlib.chdir(self.repo):
            push(self.gh, 'git@github.com:demo/trial.git', [update])
            with self.assertRaisesRegex(privacy.Refused, 'remote-ref:1 rule 2'):
                push(self.gh, 'https://github.com/demo/trial', [update.replace('main', 'MauveMoon')])
            self.words.unlink()
            with self.assertRaisesRegex(privacy.Refused, 'list'):
                push(self.gh, 'https://github.com/demo/trial', [update])

    def test_managed_git_chains_pre_push_and_refuses_unknown(self):
        remote = self.root / 'target.git'
        support.git(self.root, 'init', '-q', '--bare', str(remote))
        hook = self.repo / '.git/hooks/pre-push'
        hook.write_text('#!/bin/sh\ncat > "$HOME/seen"\n')
        hook.chmod(0o755)
        ssh = self.root / 'ssh'
        ssh.write_text('#!/bin/sh\nexec git-receive-pack "$HOME/target.git"\n')
        ssh.chmod(0o755)
        for visibility, ok in (('', False), ('private', True)):
            p = subprocess.run(['git', 'push', 'git@github.com:demo/trial.git', 'HEAD:main'],
                               env=dict(self.env, VISIBILITY=visibility, GIT_SSH_COMMAND=str(ssh), GIT_SSH_VARIANT='ssh'),
                               cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(p.returncode == 0, ok, p.stderr)
            if not ok:
                self.assertIn('visibility', p.stderr)
        self.assertIn('refs/heads/main', (self.root / 'seen').read_text())

    def test_public_protection_rest_writes(self):
        import io
        from om_privacy_gh import gh_args, Refused
        self.configure()

        def close_fds(argv):
            for arg in argv:
                if '/proc/self/fd/' in arg:
                    os.close(int(arg.rsplit('/', 1)[1]))

        ruleset = {
            'name': 'protect-main',
            'target': 'branch',
            'enforcement': 'active',
            'bypass_actors': [{'actor_id': 5, 'actor_type': 'RepositoryRole', 'bypass_mode': 'always'}],
            'conditions': {'ref_name': {'include': ['~DEFAULT_BRANCH'], 'exclude': []}},
            'rules': [
                {'type': 'deletion'},
                {'type': 'non_fast_forward'},
                {'type': 'pull_request', 'parameters': {'required_approving_review_count': 1, 'dismiss_stale_reviews_on_push': True}},
            ],
        }
        ruleset_file = self.root / 'ruleset.json'
        ruleset_file.write_text(json.dumps(ruleset))

        with patch.dict(os.environ, self.env):
            # 1-3: Fixed-field protection PUT writes pass on a public repository.
            for args in (
                ['api', '-X', 'PUT', 'repos/demo/trial/interaction-limits', '-f', 'limit=collaborators_only', '-f', 'expiry=six_months'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions', '-F', 'enabled=true', '-f', 'allowed_actions=selected'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions/workflow',
                 '-f', 'default_workflow_permissions=read', '-F', 'can_approve_pull_request_reviews=false'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions/fork-pr-contributor-approval',
                 '-f', 'approval_policy=all_external_contributors'],
            ):
                with self.subTest(ok=args[3]):
                    result = gh_args(self.gh, args)
                    self.assertTrue(result)

            # Flat --input also works on the flat protection PUT endpoints.
            flat = self.root / 'limits.json'
            flat.write_text(json.dumps({'limit': 'collaborators_only', 'expiry': 'one_month'}))
            out = gh_args(self.gh, ['api', '-X', 'PUT', 'repos/demo/trial/interaction-limits', '--input', str(flat)])
            close_fds(out)

            # 4: POST rulesets and PUT rulesets/ID with nested --input FILE (and stdin) pass and pin bytes.
            for args in (
                ['api', 'repos/demo/trial/rulesets', '--input', str(ruleset_file)],
                ['api', '-X', 'POST', 'repos/demo/trial/rulesets', '--input', str(ruleset_file)],
                ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/42', '--input', str(ruleset_file)],
                ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/42', '--input', '-'],
            ):
                with self.subTest(ruleset_ok=args), patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(ruleset).encode()))):
                    result = gh_args(self.gh, args)
                    pinned = pathlib.Path(result[-1].split('=', 1)[1])
                    self.assertEqual(json.loads(pinned.read_text()), ruleset)
                    close_fds(result)

            # Unknown field refused for every protection endpoint.
            for args in (
                ['api', '-X', 'PUT', 'repos/demo/trial/interaction-limits', '-f', 'limit=collaborators_only', '-f', 'extra=1'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions', '-F', 'enabled=true', '-f', 'sha_pinning_required=true'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions/workflow',
                 '-f', 'default_workflow_permissions=read', '-f', 'extra=1'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions/fork-pr-contributor-approval',
                 '-f', 'approval_policy=all_external_contributors', '-f', 'extra=1'],
            ):
                with self.subTest(unknown_field=args[3]), self.assertRaises(Refused):
                    gh_args(self.gh, args)
            bad_ruleset = self.root / 'bad-ruleset.json'
            bad_ruleset.write_text(json.dumps({**ruleset, 'extra': 'nope'}))
            for args in (
                ['api', 'repos/demo/trial/rulesets', '--input', str(bad_ruleset)],
                ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/42', '--input', str(bad_ruleset)],
            ):
                with self.subTest(unknown_ruleset_field=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)

            # Rulesets require --input and refuse --field/--raw-field and duplicate JSON keys.
            for args in (
                ['api', '-X', 'POST', 'repos/demo/trial/rulesets', '-f', 'name=protect-main'],
                ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/42', '-f', 'name=protect-main'],
                ['api', 'repos/demo/trial/rulesets', '--input', str(ruleset_file), '-f', 'name=protect-main'],
            ):
                with self.subTest(ruleset_flags=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)
            dup_file = self.root / 'dup-ruleset.json'
            dup_file.write_text(r'{"name": "Mauve\u004doon", "name": "safe"}')
            with self.assertRaises(Refused) as caught:
                gh_args(self.gh, ['api', 'repos/demo/trial/rulesets', '--input', str(dup_file)])
            self.assertNotIn('MauveMoon', str(caught.exception))

            # Invented private word deep in a ruleset (value and key, raw and \u-escaped) is refused and never printed.
            deep_cases = (
                ('deep_value_raw', json.dumps({
                    **ruleset,
                    'rules': [{'type': 'commit_message_pattern', 'parameters': {'pattern': 'prefix-MauveMoon'}}],
                })),
                ('deep_value_escaped', r'{"name":"ok","rules":[{"type":"pull_request","parameters":{"nested":["Mauve\u004doon"]}}]}'),
                ('deep_key_raw', json.dumps({
                    **ruleset,
                    'conditions': {'ref_name': {'MauveMoon': ['~DEFAULT_BRANCH']}},
                })),
                ('deep_key_escaped', r'{"name":"ok","conditions":{"ref_name":{"Mauve\u004doon":["~DEFAULT_BRANCH"]}}}'),
            )
            for label, raw in deep_cases:
                leak = self.root / f'{label}.json'
                leak.write_text(raw)
                for route in (['api', 'repos/demo/trial/rulesets'], ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/42']):
                    with self.subTest(leak=label, route=route[-1]):
                        with self.assertRaises(Refused) as caught:
                            gh_args(self.gh, [*route, '--input', str(leak)])
                        self.assertIn('rule 2', str(caught.exception))
                        self.assertNotIn('MauveMoon', str(caught.exception))

            # Invented private word in flat protection writes is also refused and never printed.
            with self.assertRaises(Refused) as caught:
                gh_args(self.gh, ['api', '-X', 'PUT', 'repos/demo/trial/interaction-limits', '-f', 'limit=MauveMoon'])
            self.assertIn('rule 2', str(caught.exception))
            self.assertNotIn('MauveMoon', str(caught.exception))

            # DELETE, wrong methods/paths, other settings, and visibility changes stay refused.
            for args in (
                ['api', '-X', 'DELETE', 'repos/demo/trial/interaction-limits'],
                ['api', '-X', 'DELETE', 'repos/demo/trial/rulesets/42'],
                ['api', '-X', 'POST', 'repos/demo/trial/interaction-limits', '-f', 'limit=collaborators_only'],
                ['api', '-X', 'PUT', 'repos/demo/trial/rulesets', '--input', str(ruleset_file)],
                ['api', '-X', 'POST', 'repos/demo/trial/rulesets/42', '--input', str(ruleset_file)],
                ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/abc', '--input', str(ruleset_file)],
                ['api', '-X', 'PATCH', 'repos/demo/trial/rulesets/42', '--input', str(ruleset_file)],
                ['api', '-X', 'PUT', 'repos/demo/trial/branches/main/protection', '-F', 'enforce_admins=true'],
                ['api', '-X', 'PUT', 'repos/demo/trial/actions/permissions/selected-actions', '-F', 'github_owned_allowed=true'],
                ['api', '-X', 'PUT', 'repos/demo/trial/vulnerability-alerts'],
                ['api', '-X', 'PATCH', 'repos/demo/trial', '-f', 'visibility=public'],
                ['api', '-X', 'PATCH', 'repos/demo/trial', '-F', 'private=false'],
            ):
                with self.subTest(refused=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)

            # One repository setting is allowed: who may open pull requests. It stands alone, with a known value, and the
            # same holds on a private repository, where other known addresses pass unread.
            setting = self.root / 'setting.json'
            setting.write_text('{"pull_request_creation_policy": "collaborators_only"}')
            patch_repo = ['api', '-X', 'PATCH', 'repos/demo/trial']
            one = ['-f', 'pull_request_creation_policy=collaborators_only']
            for hidden in (False, True):
                with patch('om_privacy_gh.private', return_value=hidden):
                    for args in (one, ['-f', 'pull_request_creation_policy=all'], ['-F', *one[1:]],
                                 [*one, '--jq', '.pull_request_creation_policy']):
                        with self.subTest(private=hidden, setting=args):
                            self.assertEqual(gh_args(self.gh, patch_repo + args), patch_repo + args)
                    for args in ([], ['-f', 'visibility=public'], ['-f', 'name=other'], ['-F', 'archived=true'],
                                 ['-f', 'default_branch=other'], ['-f', 'security_and_analysis=x'],
                                 [*one, '-f', 'visibility=public'], ['-f', 'visibility=public', *one], [*one, *one],
                                 [*one, '-F', 'private=false'], [*one, '--input', str(setting)], ['--input', str(setting)],
                                 ['-f', 'pull_request_creation_policy=nobody'], ['-f', 'pull_request_creation_policy='],
                                 ['-f', 'pull_request_creation_policy'],
                                 ['-F', 'pull_request_creation_policy=@' + str(setting)],
                                 ['-f', 'pull_request_creation_policy[]=all'],
                                 [*one, '-H', 'X-HTTP-Method-Override: DELETE']):
                        with self.subTest(private=hidden, refused=args), self.assertRaises(Refused):
                            gh_args(self.gh, patch_repo + args)
                    for route in ('repos/demo/trial/', 'repos/demo/trial?visibility=public', 'repos/demo/../trial',
                                  'repos/../trial', 'repos/demo', 'repos/{owner}/{repo}', 'orgs/demo'):
                        with self.subTest(private=hidden, address=route), self.assertRaises(Refused):
                            gh_args(self.gh, ['api', '-X', 'PATCH', route, *one])

            # Nested JSON stays refused for issues, pulls, releases, and flat settings endpoints.
            nested_cases = (
                ('issues', 'POST', {'title': 'T', 'body': {'nested': 'x'}}),
                ('pulls', 'POST', {'title': 'T', 'body': {'nested': 'x'}}),
                ('releases', 'POST', {'tag_name': 'v1', 'body': {'nested': 'x'}}),
                ('interaction-limits', 'PUT', {'limit': {'nested': 'x'}}),
                ('actions/permissions', 'PUT', {'enabled': [{'nested': 'x'}]}),
            )
            for route, method, body in nested_cases:
                nested_file = self.root / f'nested-{route.replace("/", "-")}.json'
                nested_file.write_text(json.dumps(body))
                with self.subTest(nested_refused=route), self.assertRaises(Refused):
                    gh_args(self.gh, ['api', '-X', method, 'repos/demo/trial/' + route, '--input', str(nested_file)])

            # Private repositories stay passed through unchanged.
            with patch.dict(os.environ, VISIBILITY='private'):
                private_args = ['api', '-X', 'PUT', 'repos/demo/trial/rulesets/42', '--input', str(ruleset_file)]
                self.assertEqual(gh_args(self.gh, private_args), private_args)
                private_flat = ['api', '-X', 'PUT', 'repos/demo/trial/interaction-limits', '-f', 'limit=MauveMoon']
                self.assertEqual(gh_args(self.gh, private_flat), private_flat)

    def test_policy_file_user_namespace_overflow_uid(self):
        unshare = shutil.which('unshare')
        if not unshare:
            self.skipTest('unshare is required for real user-namespace policy_file tests')
        probe = subprocess.run([unshare, '--user', '--map-current-user', 'true'],
                               capture_output=True, text=True, check=False)
        if probe.returncode != 0:
            self.skipTest('unprivileged user namespaces are unavailable: ' + probe.stderr.strip())

        cfg = self.root / 'ns-policy'
        cfg.mkdir(mode=0o755)
        words = cfg / 'private-words'
        words.write_bytes(b'literal:MauveMoon\n')
        words.chmod(0o440)
        self.addCleanup(lambda: (cfg.chmod(0o755), words.chmod(0o640)) if cfg.exists() else None)

        script = f"""
import os, pathlib, sys
from unittest.mock import patch
sys.path.insert(0, {str(ROOT / 'kit/lib')!r})
import om_privacy as p
p.CONFIG = pathlib.Path({str(cfg)!r})
p.ROOT_UID = 0
overflow = int(pathlib.Path('/proc/sys/kernel/overflowuid').read_text())
real_fstat = os.fstat
def fake_uid(uid, folder_mode=None):
    def _fstat(fd):
        st = real_fstat(fd)
        values = list(st)
        values[4] = uid
        if folder_mode is not None and (st.st_mode & 0o170000) == 0o040000:
            values[0] = (st.st_mode & ~0o7777) | folder_mode
        return os.stat_result(values)
    return _fstat

mode = sys.argv[1]
if mode == 'ns':
    # 1. Owned by ourselves (real st_uid == current uid) is refused.
    assert p.policy_file('private-words') == b'', 'self-owned file must be refused'
    # 2. Writable folder (0755 owned by us -> os.access W_OK True) is refused even with overflow st_uid.
    with patch('os.fstat', side_effect=fake_uid(overflow)):
        assert p.policy_file('private-words') == b'', 'writable folder must be refused'
    # 3. Non-writable folder (0555) + non-writable file (0440) with overflow st_uid is read.
    os.chmod(p.CONFIG, 0o555)
    try:
        with patch('os.fstat', side_effect=fake_uid(overflow)):
            assert p.policy_file('private-words') == b'literal:MauveMoon\\n', 'overflow policy file must be read'
        # 3b. Writable file (0640 owned by us -> os.access W_OK True) is refused even with overflow st_uid.
        os.chmod(p.CONFIG / 'private-words', 0o640)
        try:
            with patch('os.fstat', side_effect=fake_uid(overflow)):
                assert p.policy_file('private-words') == b'', 'writable file must be refused'
        finally:
            os.chmod(p.CONFIG / 'private-words', 0o440)
        # 4. Group-writable folder mode (0575) is refused even when os.access is False.
        with patch('os.fstat', side_effect=fake_uid(overflow, folder_mode=0o575)):
            assert p.policy_file('private-words') == b'', 'group-writable folder must be refused'
        # 5. File owned by overflow while folder is owned by ourselves is refused.
        def file_only(fd):
            st = real_fstat(fd)
            values = list(st)
            if (st.st_mode & 0o170000) == 0o100000:
                values[4] = overflow
            return os.stat_result(values)
        with patch('os.fstat', side_effect=file_only):
            assert p.policy_file('private-words') == b'', 'self-owned folder must be refused'
        # 6. Outside a namespace (init uid_map mapping 0) uid 65534 is refused.
        real_read = pathlib.Path.read_text
        def host_map(self, *a, **kw):
            if str(self) == '/proc/self/uid_map':
                return '         0          0 4294967295\\n'
            return real_read(self, *a, **kw)
        with patch('os.fstat', side_effect=fake_uid(overflow)), patch.object(pathlib.Path, 'read_text', host_map):
            assert p.policy_file('private-words') == b'', 'overflow uid outside namespace must be refused'
    finally:
        os.chmod(p.CONFIG, 0o755)
elif mode == 'mapped-root':
    # Real user namespace where uid 0 IS mapped: overflow uid 65534 is refused.
    with patch('os.fstat', side_effect=fake_uid(overflow)):
        assert p.policy_file('private-words') == b'', 'overflow uid when uid 0 is mapped must be refused'
"""
        res = subprocess.run([unshare, '--user', '--map-current-user', sys.executable, '-I', '-c', script, 'ns'],
                             capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)

        cfg.chmod(0o555)
        try:
            res_root = subprocess.run([unshare, '--user', '--map-root-user', sys.executable, '-I', '-c', script, 'mapped-root'],
                                      capture_output=True, text=True, check=False)
        finally:
            cfg.chmod(0o755)
        self.assertEqual(res_root.returncode, 0, res_root.stderr)

    def test_public_workflow_rerun_draft_and_unsupported_messages(self):
        from om_privacy_gh import gh_args, Refused
        self.configure()

        def close_fds(argv):
            for arg in argv:
                if '/proc/self/fd/' in arg:
                    os.close(int(arg.rsplit('/', 1)[1]))

        note_ok = self.root / 'wf-ok.txt'
        note_ok.write_text('safe-input')
        note_bad = self.root / 'wf-bad.txt'
        note_bad.write_text('leak MauveMoon')

        with patch.dict(os.environ, self.env):
            # 1. workflow run: clean shapes pass (explicit --repo, 1 workflow file/ID, --ref, -f/-F).
            for args in (
                ['workflow', 'run', 'rc-site-quality.yml', '--repo', 'demo/trial', '--ref', 'main'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '--ref', 'v5.2.0', '-f', 'npm=true'],
                ['workflow', 'run', 'deploy.yaml', '--repo', 'demo/trial'],
                ['workflow', 'run', '12345', '-R', 'demo/trial', '-F', 'note=ok=@VERSION'],
            ):
                with self.subTest(wf_ok=args):
                    out = gh_args(self.gh, args)
                    self.assertTrue(out)
                    if 'note=ok=@VERSION' in args:
                        self.assertIn('--field=note=ok=@VERSION', out)
                    close_fds(out)

            # Real -F note=@file pins exact inspected bytes even if file changes afterwards (a2.1, a2.7).
            pinned_out = gh_args(self.gh, ['workflow', 'run', '12345', '-R', 'demo/trial', '-F', f'note=@{note_ok}'])
            note_ok.write_text('MauveMoon')
            pinned_arg = [a for a in pinned_out if a.startswith('--field=note=@/proc/self/fd/')][0]
            self.assertEqual(pathlib.Path(pinned_arg.split('=@', 1)[1]).read_text(), 'safe-input')
            close_fds(pinned_out)

            # Embedded =@ in -F value is scanned as a literal, never opened as a file (a2.1).
            saved_words = self.words.read_text()
            self.words.write_text(saved_words + 'regex:^blue=\nliteral:sample%20name\nregex:^AnchorKey$\n')
            try:
                with self.assertRaises(Refused) as caught:
                    gh_args(self.gh, ['workflow', 'run', 'ci.yml', '-R', 'demo/trial', '-F', 'note=blue=@VERSION'])
                self.assertIn('rule 4', str(caught.exception))
                self.assertNotIn('blue=', str(caught.exception))

                # Inline -f and -F scan the input key name separately against anchored rules (a3.2).
                for flag in ('-f', '-F'):
                    with self.subTest(key_flag=flag):
                        with self.assertRaises(Refused) as caught:
                            gh_args(self.gh, ['workflow', 'run', 'ci.yml', '-R', 'demo/trial', flag, 'AnchorKey=ok'])
                        self.assertIn('rule 6', str(caught.exception))
                        self.assertNotIn('AnchorKey', str(caught.exception))

                # Raw percent-encoded operand is scanned alongside decoded form (a2.2).
                for encoded_args in (
                    ['workflow', 'run', 'sample%20name.yml', '-R', 'demo/trial'],
                    ['release', 'edit', 'sample%20name', '--draft', '-R', 'demo/trial'],
                ):
                    with self.subTest(encoded=encoded_args):
                        with self.assertRaises(Refused) as caught:
                            gh_args(self.gh, encoded_args)
                        self.assertIn('rule 5', str(caught.exception))
                        self.assertNotIn('sample%20name', str(caught.exception))
            finally:
                self.words.write_text(saved_words)

            # workflow run: private word refused in every value and never printed.
            for args in (
                ['workflow', 'run', 'MauveMoon.yml', '--repo', 'demo/trial', '--ref', 'main'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/MauveMoon', '--ref', 'main'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '--ref', 'MauveMoon'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '-f', 'npm=MauveMoon'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '-F', 'npm=MauveMoon'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '-F', f'note=@{note_bad}'],
            ):
                with self.subTest(wf_leak=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertIn('rule 2', str(caught.exception))
                    self.assertNotIn('MauveMoon', str(caught.exception))

            # workflow run: missing --repo, bad arity, display names/empty/non-ASCII, --json, unknown flags refused (a2.3).
            for args in (
                ['workflow', 'run', 'rc-site-quality.yml', '--ref', 'main'],
                ['workflow', 'run', '--repo', 'demo/trial'],
                ['workflow', 'run', '', '--repo', 'demo/trial'],
                ['workflow', 'run', 'Release to production', '--repo', 'demo/trial'],
                ['workflow', 'run', '.yml', '--repo', 'demo/trial'],
                ['workflow', 'run', '²', '--repo', 'demo/trial'],
                ['workflow', 'run', 'a.yml', 'b.yml', '--repo', 'demo/trial'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '--json'],
                ['workflow', 'run', 'ci.yml', '--repo', 'demo/trial', '--unknown', '1'],
            ):
                with self.subTest(wf_bad=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)

            # 2. run rerun: clean shapes pass (explicit --repo, run ID and/or --job, --failed).
            for args in (
                ['run', 'rerun', '12345', '--repo', 'demo/trial'],
                ['run', 'rerun', '12345', '--repo', 'demo/trial', '--failed'],
                ['run', 'rerun', '12345', '--repo', 'demo/trial', '--job', '67890'],
                ['run', 'rerun', '--repo', 'demo/trial', '--job', '67890'],
            ):
                with self.subTest(rerun_ok=args):
                    self.assertTrue(gh_args(self.gh, args))

            # run rerun: private word refused in --job and --repo without printing it.
            for args in (
                ['run', 'rerun', '--repo', 'demo/trial', '--job', 'MauveMoon'],
                ['run', 'rerun', '12345', '--repo', 'demo/MauveMoon', '--failed'],
            ):
                with self.subTest(rerun_leak=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertIn('rule 2', str(caught.exception))
                    self.assertNotIn('MauveMoon', str(caught.exception))

            # run rerun: missing --repo, missing ID+job, empty/non-ASCII/non-numeric IDs, --debug, unknown flag refused (a2.4).
            for args in (
                ['run', 'rerun', '12345', '--failed'],
                ['run', 'rerun', '--repo', 'demo/trial'],
                ['run', 'rerun', '--repo', 'demo/trial', '--failed'],
                ['run', 'rerun', 'abc', '--repo', 'demo/trial'],
                ['run', 'rerun', '²', '--repo', 'demo/trial'],
                ['run', 'rerun', '-R', 'demo/trial', '--job='],
                ['run', 'rerun', '-R', 'demo/trial', '--job=not-a-number'],
                ['run', 'rerun', '-R', 'demo/trial', '--job=²'],
                ['run', 'rerun', '12345', '--repo', 'demo/trial', '--debug'],
                ['run', 'rerun', '12345', '--repo', 'demo/trial', '--unknown'],
            ):
                with self.subTest(rerun_bad=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)

            # 3. release edit --draft (hiding a release) allowed with --repo only; --draft=false refused clearly.
            for args in (
                ['release', 'edit', 'v5.2.0', '--repo', 'demo/trial', '--draft'],
                ['release', 'edit', 'v5.2.0', '--repo', 'demo/trial', '--draft=true'],
            ):
                with self.subTest(draft_ok=args):
                    self.assertTrue(gh_args(self.gh, args))
            with self.assertRaises(Refused) as caught:
                gh_args(self.gh, ['release', 'edit', 'MauveMoon', '--repo', 'demo/trial', '--draft'])
            self.assertIn('rule 2', str(caught.exception))
            self.assertNotIn('MauveMoon', str(caught.exception))
            with self.assertRaisesRegex(Refused, r'--draft=false.*not supported on public repositories'):
                gh_args(self.gh, ['release', 'edit', 'v5.2.0', '--repo', 'demo/trial', '--draft=false'])
            for args in (
                ['release', 'edit', 'v5.2.0', '--draft'],
                ['release', 'edit', 'v5.2.0', '--repo', 'demo/trial', '--draft', '--notes', 'extra'],
                ['release', 'edit', 'v5.2.0', '--repo', 'demo/trial', '--draft', '--draft=false'],
            ):
                with self.subTest(draft_bad=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)

            # 4. Unsupported commands report clearly instead of asking for title and body.
            for args, expected in (
                (['cache', 'delete', '3', '--repo', 'demo/trial'], 'gh cache delete is not supported on public repositories.'),
                (['label', 'create', 'bug', '--repo', 'demo/trial'], 'gh label create is not supported on public repositories.'),
                (['repo', 'delete', 'demo/trial', '--yes'], 'gh repo delete is not supported on public repositories.'),
            ):
                with self.subTest(unsupported=expected):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertEqual(str(caught.exception), expected)

            # 5. Private repositories stay unchanged.
            with patch.dict(os.environ, VISIBILITY='private'):
                for args in (
                    ['workflow', 'run', 'ci.yml', '--json', '-f', 'x=MauveMoon'],
                    ['run', 'rerun', '12345', '--debug'],
                    ['release', 'edit', 'v5.2.0', '--draft=false'],
                ):
                    with self.subTest(private_ok=args):
                        self.assertEqual(gh_args(self.gh, args), args)

    def test_public_tag_push_on_already_public_commit_and_tag_scanning(self):
        import contextlib
        from om_privacy_gh import push, Refused
        from test_tools import SecretScanTests
        self.configure()

        # Commit an unreviewed PNG onto main so a full historical rescan would fail if public_bases were ignored.
        (self.repo / 'old.png').write_bytes(SecretScanTests.png_text(b'tEXt', b'k\0ok'))
        support.git(self.repo, 'add', 'old.png')
        support.git(self.repo, 'commit', '-qm', 'already public commit')
        public_oid = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        zero = '0' * 40

        self.fake_gh(
            '#!/bin/sh\n'
            'case "$*" in\n'
            '  *matching-refs/heads*) echo ' + public_oid + ';;\n'
            '  *--cache*) echo "$VISIBILITY";;\n'
            '  *) echo SENT;;\n'
            'esac\n'
        )

        support.git(self.repo, 'tag', 'v5.2.0', public_oid)
        support.git(self.repo, 'tag', '-a', 'v5.2.1', '-m', 'Release v5.2.1', public_oid)
        ann_ok = support.git(self.repo, 'rev-parse', 'v5.2.1').stdout.strip()
        support.git(self.repo, 'tag', '-a', 'v5.2.2', '-m', 'Release MauveMoon', public_oid)
        ann_bad = support.git(self.repo, 'rev-parse', 'v5.2.2').stdout.strip()

        with contextlib.chdir(self.repo), patch.dict(os.environ, self.env):
            # Clean lightweight and annotated tags on the already-public commit pass with zero ls-tree calls (a2.7).
            import om_privacy as privacy
            real_git = privacy.git
            seen_cmds = []
            def track_git(repo, *git_args):
                seen_cmds.append(git_args[0])
                return real_git(repo, *git_args)
            with patch.object(privacy, 'git', side_effect=track_git):
                push(self.gh, 'git@github.com:demo/trial.git', [f'refs/tags/v5.2.0 {public_oid} refs/tags/v5.2.0 {zero}'])
                push(self.gh, 'git@github.com:demo/trial.git', [f'refs/tags/v5.2.1 {ann_ok} refs/tags/v5.2.1 {zero}'])
            self.assertNotIn('ls-tree', seen_cmds)

            # Private word in tag name is refused and never printed.
            with self.assertRaises(Refused) as caught:
                push(self.gh, 'git@github.com:demo/trial.git', [f'refs/tags/MauveMoon {public_oid} refs/tags/MauveMoon {zero}'])
            self.assertIn('rule 2', str(caught.exception))
            self.assertNotIn('MauveMoon', str(caught.exception))

            # Private word in annotated tag text is refused and never printed.
            with self.assertRaises(Refused) as caught:
                push(self.gh, 'git@github.com:demo/trial.git', [f'refs/tags/v5.2.2 {ann_bad} refs/tags/v5.2.2 {zero}'])
            self.assertIn('tag:6 rule 2', str(caught.exception))
            self.assertNotIn('MauveMoon', str(caught.exception))

            # A multi-commit outgoing push where an intermediate commit keeps a public file unchanged
            # and a later commit removes/replaces it still scans the removed content (a3.1).
            (self.repo / 'version.txt').write_text('5.0.627\n')
            support.git(self.repo, 'add', 'version.txt')
            support.git(self.repo, 'commit', '-qm', 'base with version')
            ver_base = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
            (self.repo / 'clean.txt').write_text('harmless')
            support.git(self.repo, 'add', 'clean.txt')
            support.git(self.repo, 'commit', '-qm', 'intermediate unchanged version')
            (self.repo / 'version.txt').write_text('5.0.628\n')
            support.git(self.repo, 'add', 'version.txt')
            support.git(self.repo, 'commit', '-qm', 'replace version')
            ver_tip = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
            saved = self.words.read_text()
            self.words.write_text(saved + 'regex:^5[.]0[.]627$\n')
            try:
                with self.assertRaises(Refused) as caught:
                    push(self.gh, 'git@github.com:demo/trial.git', [f'refs/heads/main {ver_tip} refs/heads/main {ver_base}'])
                self.assertIn('rule 4', str(caught.exception))
                self.assertNotIn('5.0.627', str(caught.exception))
            finally:
                self.words.write_text(saved)
            support.git(self.repo, 'reset', '--hard', '-q', public_oid)

            # A tag pointing to a new (unpushed) commit with a private word is still scanned and refused.
            (self.repo / 'new.txt').write_text('MauveMoon')
            support.git(self.repo, 'add', 'new.txt')
            support.git(self.repo, 'commit', '-qm', 'new unpushed commit')
            new_oid = support.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
            with self.assertRaises(Refused) as caught:
                push(self.gh, 'git@github.com:demo/trial.git', [f'refs/tags/v5.2.3 {new_oid} refs/tags/v5.2.3 {zero}'])
            self.assertIn('rule 2', str(caught.exception))
            self.assertNotIn('MauveMoon', str(caught.exception))

    def test_private_release_files_and_public_refusals(self):
        import contextlib
        from om_privacy_gh import OPAQUE, UNKNOWN, gh_args, Refused
        self.configure()
        self.fake_gh(
            'case "$*" in '
            '*repos/demo/private*) echo private;; '
            '*repos/demo/public*|*repos/demo/trial*) echo public;; '
            '*) exit 1;; '
            'esac'
        )
        support.git(self.repo, 'remote', 'add', 'origin', 'https://github.com/demo/private.git')

        with contextlib.chdir(self.repo), patch.dict(os.environ, dict(self.env, GH_REPO='demo/private')):
            # Private repository: release upload, release create with files, and release delete-asset pass.
            for args in (
                ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz', 'dist/app.tar.gz.sha256', '--clobber'],
                ['release', 'create', 'v1.0.0', 'dist/app.tar.gz#Archive', '--notes', 'Private release'],
                ['release', 'delete-asset', 'v1.0.0', 'app.tar.gz', '--yes'],
            ):
                with self.subTest(private_ok=args):
                    self.assertEqual(gh_args(self.gh, args), args)

            # Secret content in an unknown flag is still scanned and refused even on a private repository.
            for args in (
                ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz', '--MauveMoon'],
                ['release', 'create', 'v1.0.0', 'dist/app.tar.gz', '--MauveMoon'],
                ['release', 'delete-asset', 'v1.0.0', 'app.tar.gz', '--MauveMoon'],
            ):
                with self.subTest(private_bad_flag=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertIn('rule 2', str(caught.exception))
                    self.assertNotIn('MauveMoon', str(caught.exception))

            # A word looking like another public repository or an explicit public --repo refuses on a private checkout.
            for args in (
                ['release', 'upload', 'v1.0.0', 'https://github.com/demo/public/releases/download/v1/a.tar.gz'],
                ['release', 'create', 'v1.0.0', 'github.com/demo/public/a.tar.gz', '--notes', 'ok'],
                ['release', 'delete-asset', 'v1.0.0', 'github.com/demo/public/a.tar.gz'],
                ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz', '--repo', 'demo/public'],
                ['release', 'create', 'v1.0.0', 'dist/app.tar.gz', '--repo', 'demo/public', '--notes', 'ok'],
                ['release', 'delete-asset', 'v1.0.0', 'app.tar.gz', '--repo', 'demo/public'],
            ):
                with self.subTest(mixed_public_target=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertEqual(str(caught.exception), OPAQUE)

            # Unreadable visibility is refused, whether via --repo or a repository-like word.
            for args in (
                ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz', '--repo', 'demo/missing'],
                ['release', 'create', 'v1.0.0', 'github.com/demo/missing/a.tar.gz', '--notes', 'ok'],
                ['release', 'delete-asset', 'v1.0.0', 'https://github.com/demo/missing/a.tar.gz'],
            ):
                with self.subTest(unreadable_visibility=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertEqual(str(caught.exception), UNKNOWN)

            # Other multi-word commands stay refused on a private repository.
            for args in (
                ['release', 'edit', 'v1.0.0', 'extra', '--notes', 'ok'],
                ['release', 'delete', 'v1.0.0', 'extra', '--yes'],
                ['pr', 'merge', '1', 'extra', '--merge'],
                ['label', 'create', 'bug', 'extra'],
            ):
                with self.subTest(other_multi_word=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertEqual(str(caught.exception), OPAQUE)

            # A flag before or between the command words never matches the release-files exemption.
            for args in (
                ['-R', 'demo/private', 'release', 'upload', 'v1.0.0', 'a.tar.gz'],
                ['--repo', 'demo/private', 'release', 'create', 'v1.0.0', 'a.tar.gz'],
                ['release', '-R', 'demo/private', 'upload', 'v1.0.0', 'a.tar.gz'],
                ['release', '--clobber', 'upload', 'v1.0.0', 'a.tar.gz'],
                ['release', '-y', 'delete-asset', 'v1.0.0', 'a.tar.gz'],
            ):
                with self.subTest(flag_before_or_between=args), self.assertRaises(Refused):
                    gh_args(self.gh, args)

        # Public repository: all three commands stay refused identically to today, and secret content stays refused.
        support.git(self.repo, 'remote', 'set-url', 'origin', 'https://github.com/demo/public.git')
        with contextlib.chdir(self.repo), patch.dict(os.environ, dict(self.env, GH_REPO='demo/public')):
            for args in (
                ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz'],
                ['release', 'create', 'v1.0.0', 'dist/app.tar.gz', '--notes', 'ok'],
                ['release', 'delete-asset', 'v1.0.0', 'app.tar.gz'],
                ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz', '--repo', 'demo/private'],
            ):
                with self.subTest(public_multi_word=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertEqual(str(caught.exception), OPAQUE)

            for args, expected in (
                (['release', 'upload', 'v1.0.0'], 'gh release upload is not supported on public repositories.'),
                (['release', 'delete-asset', 'v1.0.0'], 'gh release delete-asset is not supported on public repositories.'),
            ):
                with self.subTest(public_single_word=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertEqual(str(caught.exception), expected)

            with self.assertRaises(Refused) as caught:
                gh_args(self.gh, ['release', 'create', 'v1.0.0', '--notes', 'MauveMoon'])
            self.assertIn('rule 2', str(caught.exception))
            self.assertNotIn('MauveMoon', str(caught.exception))

        # Checkout remote and GH_REPO varied independently without --repo: public in either refuses.
        for origin_repo, gh_repo in (('demo/private', 'demo/public'), ('demo/public', 'demo/private')):
            support.git(self.repo, 'remote', 'set-url', 'origin', f'https://github.com/{origin_repo}.git')
            with contextlib.chdir(self.repo), patch.dict(os.environ, dict(self.env, GH_REPO=gh_repo)):
                for args in (
                    ['release', 'upload', 'v1.0.0', 'dist/app.tar.gz'],
                    ['release', 'create', 'v1.0.0', 'dist/app.tar.gz', '--notes', 'ok'],
                    ['release', 'delete-asset', 'v1.0.0', 'app.tar.gz'],
                ):
                    with self.subTest(origin_repo=origin_repo, gh_repo=gh_repo, args=args):
                        with self.assertRaises(Refused) as caught:
                            gh_args(self.gh, args)
                        self.assertEqual(str(caught.exception), OPAQUE)

    def test_pod_gate_commit_status_writes(self):
        import io
        from om_privacy_gh import OPAQUE, gh_args, Refused
        self.configure()

        def close_fds(argv):
            for arg in argv:
                if '/proc/self/fd/' in arg:
                    os.close(int(arg.rsplit('/', 1)[1]))

        sha = '0123456789abcdef' * 2 + '01234567'
        endpoint = f'repos/j3w1/os/statuses/{sha}'
        desc_140 = 'x' * 140
        desc_141 = 'x' * 141
        status_json = self.root / 'pod-gate-status.json'
        status_json.write_text(json.dumps({
            'state': 'success',
            'context': 'Pod gate',
            'description': 'All checks passed',
        }))
        desc_file = self.root / 'pod-gate-desc.txt'
        desc_file.write_text('All checks passed')

        with patch.dict(os.environ, self.env):
            # 1. Valid POST repos/j3w1/<name>/statuses/<40 hex> shapes pass on public repos.
            for args in (
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'description=All checks passed'],
                ['api', endpoint, '-f', 'state=failure', '-f', 'context=Pod gate', '-f', f'description={desc_140}'],
                ['api', '/' + endpoint, '-F', 'state=success', '-F', 'context=Pod gate', '-F', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-H', 'Accept: application/vnd.github+json', '--silent'],
                ['api', '-X', 'POST', 'repos/j3w1/my.repo_1-2/statuses/' + sha, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'description='],
            ):
                with self.subTest(ok=args):
                    out = gh_args(self.gh, args)
                    self.assertTrue(out)
                    close_fds(out)

            # Valid --input file, --input -, and -F description=@file pass and pin exact inspected bytes.
            for args in (
                ['api', '-X', 'POST', endpoint, '--input', str(status_json)],
                ['api', endpoint, '--input', '-'],
            ):
                payload = json.dumps({'state': 'success', 'context': 'Pod gate', 'description': 'All checks passed'})
                with self.subTest(input_ok=args), patch('sys.stdin', io.TextIOWrapper(io.BytesIO(payload.encode()))):
                    out = gh_args(self.gh, args)
                    pinned = pathlib.Path(out[-1].split('=', 1)[1])
                    self.assertEqual(json.loads(pinned.read_text())['context'], 'Pod gate')
                    close_fds(out)

            out = gh_args(self.gh, ['api', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-F', f'description=@{desc_file}'])
            desc_file.write_text('MauveMoon')
            pinned_arg = [a for a in out if a.startswith('--field=description=@/proc/self/fd/')][0]
            self.assertEqual(pathlib.Path(pinned_arg.split('=@', 1)[1]).read_text(), 'All checks passed')
            close_fds(out)
            desc_file.write_text('All checks passed')

            # 2. Word check still reads description on public repos (raw -f, -F, -F @file, --input, \u-escaped) and never prints it.
            bad_desc_file = self.root / 'pod-gate-bad-desc.txt'
            bad_desc_file.write_text('Failed on MauveMoon')
            bad_json = self.root / 'pod-gate-bad.json'
            bad_json.write_text(json.dumps({'state': 'failure', 'context': 'Pod gate', 'description': 'Blocked MauveMoon'}))
            escaped_json = self.root / 'pod-gate-escaped.json'
            escaped_json.write_text(r'{"state": "failure", "context": "Pod gate", "description": "Blocked Mauve\u004doon"}')
            for args in (
                ['api', '-X', 'POST', endpoint, '-f', 'state=failure', '-f', 'context=Pod gate', '-f', 'description=Blocked MauveMoon'],
                ['api', '-X', 'POST', endpoint, '-F', 'state=failure', '-F', 'context=Pod gate', '-F', 'description=Blocked MauveMoon'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=failure', '-f', 'context=Pod gate', '-F', f'description=@{bad_desc_file}'],
                ['api', '-X', 'POST', endpoint, '--input', str(bad_json)],
                ['api', '-X', 'POST', endpoint, '--input', str(escaped_json)],
            ):
                with self.subTest(word_check=args):
                    with self.assertRaises(Refused) as caught:
                        gh_args(self.gh, args)
                    self.assertIn('rule 2', str(caught.exception))
                    self.assertNotIn('MauveMoon', str(caught.exception))

            # 3. Refused on BOTH public and private repos: other fields, contexts, states, description > 140,
            #    other owners, other methods, other paths, duplicate fields/methods, mixed --input, bad headers/flags.
            extra_field_json = self.root / 'pod-gate-extra.json'
            extra_field_json.write_text(json.dumps({'state': 'success', 'context': 'Pod gate', 'target_url': 'https://example.com'}))
            bad_ctx_json = self.root / 'pod-gate-bad-ctx.json'
            bad_ctx_json.write_text(json.dumps({'state': 'success', 'context': 'Other check', 'description': 'ok'}))
            bad_state_json = self.root / 'pod-gate-bad-state.json'
            bad_state_json.write_text(json.dumps({'state': 'pending', 'context': 'Pod gate', 'description': 'ok'}))
            long_json = self.root / 'pod-gate-long.json'
            long_json.write_text(json.dumps({'state': 'success', 'context': 'Pod gate', 'description': desc_141}))
            non_str_json = self.root / 'pod-gate-nonstr.json'
            non_str_json.write_text(json.dumps({'state': 'success', 'context': 'Pod gate', 'description': 123}))
            dup_json = self.root / 'pod-gate-dup.json'
            dup_json.write_text('{"state": "success", "context": "Other", "context": "Pod gate"}')
            long_desc_file = self.root / 'pod-gate-long.txt'
            long_desc_file.write_text(desc_141)

            refused_cases = (
                # Other fields
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'target_url=https://example.com'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'extra=1'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'description[]=ok'],
                ['api', '-X', 'POST', endpoint, '--input', str(extra_field_json)],
                # Other context / missing context
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=ci/test', '-f', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=pod gate', '-f', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '--input', str(bad_ctx_json)],
                # Other state / missing state
                ['api', '-X', 'POST', endpoint, '-f', 'state=pending', '-f', 'context=Pod gate', '-f', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=error', '-f', 'context=Pod gate', '-f', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '-f', 'context=Pod gate', '-f', 'description=ok'],
                ['api', '-X', 'POST', endpoint, '--input', str(bad_state_json)],
                # Description over 140 chars or non-string
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', f'description={desc_141}'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-F', f'description=@{long_desc_file}'],
                ['api', '-X', 'POST', endpoint, '--input', str(long_json)],
                ['api', '-X', 'POST', endpoint, '--input', str(non_str_json)],
                # Duplicate fields, duplicate method, mixed --input + -f, bad header
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'context=other'],
                ['api', '-X', 'POST', endpoint, '--input', str(dup_json)],
                ['api', '-X', 'DELETE', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', endpoint, '--input', str(status_json), '-f', 'state=success'],
                ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-H', 'X-HTTP-Method-Override: DELETE'],
                # Other owner
                ['api', '-X', 'POST', f'repos/demo/os/statuses/{sha}', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'repos/J3W1/os/statuses/{sha}', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'repos/{{owner}}/{{repo}}/statuses/{sha}', '-f', 'state=success', '-f', 'context=Pod gate'],
                # Other method
                ['api', '-X', 'PUT', endpoint, '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'PATCH', endpoint, '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'DELETE', endpoint],
                # Other path (bad sha length, uppercase hex, ref name, query string, trailing slash, dot repo, check-runs)
                ['api', '-X', 'POST', f'repos/j3w1/os/statuses/{sha[:-1]}', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'repos/j3w1/os/statuses/{sha}0', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'repos/j3w1/os/statuses/{sha.upper()}', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', 'repos/j3w1/os/statuses/main', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'{endpoint}?state=success', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'{endpoint}/', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'{endpoint}/extra', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'repos/j3w1/./statuses/{sha}', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', f'repos/j3w1/../statuses/{sha}', '-f', 'state=success', '-f', 'context=Pod gate'],
                ['api', '-X', 'POST', 'repos/j3w1/os/check-runs', '-f', 'name=Pod gate', '-f', f'head_sha={sha}'],
            )
            for visibility in ('public', 'private'):
                with patch.dict(os.environ, VISIBILITY=visibility):
                    for args in refused_cases:
                        with self.subTest(visibility=visibility, refused=args):
                            with self.assertRaises(Refused) as caught:
                                gh_args(self.gh, args)
                            self.assertEqual(str(caught.exception), OPAQUE)

            # 4. Private repo under j3w1 allows valid Pod gate mark (including --input - pinned to memfd).
            with patch.dict(os.environ, VISIBILITY='private'):
                priv_args = ['api', '-X', 'POST', endpoint, '-f', 'state=success', '-f', 'context=Pod gate', '-f', 'description=MauveMoon']
                self.assertEqual(gh_args(self.gh, priv_args), priv_args)
                priv_payload = json.dumps({'state': 'success', 'context': 'Pod gate', 'description': 'MauveMoon'})
                with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(priv_payload.encode()))):
                    out = gh_args(self.gh, ['api', '-X', 'POST', endpoint, '--input', '-'])
                    pinned = pathlib.Path(out[-1].split('=', 1)[1])
                    self.assertEqual(json.loads(pinned.read_text())['description'], 'MauveMoon')
                    close_fds(out)


if __name__ == '__main__':
    unittest.main()
