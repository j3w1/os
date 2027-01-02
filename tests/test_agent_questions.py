"""Fixture-only regressions for the managed-agent Telegram question hook (#450)."""
import copy
import io
import json
import os
import pathlib
import stat
import subprocess
import shlex
import runpy
import sys
import types
import tempfile
import unittest
import contextlib
from unittest.mock import patch

import support
from support import ROOT
import om_agent_questions as hook
import om_install as inst
import om_owner_request_cli as cli
import test_owner_requests as requests_fixture


ORCA = {'ORCA_TERMINAL_HANDLE': 'term_fixture', 'ORCA_PANE_KEY': 'fixture:pane'}
QUESTION = {'question': 'Which fixture should I use?', 'header': 'Fixture',
            'options': [{'label': 'Local', 'description': 'Disposable local fixture'},
                        {'label': 'Staging', 'description': 'Shared staging fixture'}], 'multiSelect': False}


def payload(*questions):
    return {'hook_event_name': 'PreToolUse', 'tool_name': 'AskUserQuestion',
            'session_id': 'fixture-session', 'tool_use_id': 'toolu_fixture',
            'tool_input': {'questions': list(questions or [copy.deepcopy(QUESTION)])}}


def receipt(index=0, **values):
    return subprocess.CompletedProcess([], 0, json.dumps({'ok': True, 'accepted': True,
        'request': {'id': 'oq-' + str(index) * 24, 'state': 'open', **values}}), '')


class QuestionHookTests(unittest.TestCase):
    def invoke(self, data=None, *, env=None, reply=None, raw=None, mail_check=False):
        stdin = io.StringIO(json.dumps(data if data is not None else payload()) if raw is None else raw)
        stdout = io.StringIO()
        with patch.dict(os.environ, ORCA if env is None else env, clear=True), \
                patch('sys.stdin', stdin), patch('sys.stdout', stdout), \
                patch.object(hook.subprocess, 'run', side_effect=reply or [receipt()]) as run:
            code = (hook.mail_main if mail_check else hook.main)()
        return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, run

    def reason(self, output):
        value = output['hookSpecificOutput']
        self.assertEqual(value['hookEventName'], 'PreToolUse')
        self.assertEqual(value['permissionDecision'], 'deny')
        return value['permissionDecisionReason']

    def test_consuming_mail_check_requires_complete_output(self):
        for suffix in (' | head -40', ' | cut -c1-200', ' | tee tempfile | tail -5',
                       " | sed -n '1,40p'", " | awk 'NR <= 40'", ' |\n /usr/bin/head'):
            command = 'orca orchestration check --run run_fixture' + suffix
            with self.subTest(command=command):
                code, output, run = self.invoke(
                    dict(payload(), tool_name='Bash', tool_input={'command': command}), mail_check=True)
                self.assertEqual(code, 0)
                self.assertIn('read the whole file', self.reason(output))
                run.assert_not_called()
        for command in ('orca orchestration check --json > file', 'orca orchestration check --peek | head',
                        'orca orchestration check --all | head', 'orca orchestration check --help | head',
                        'orca orchestration inbox | head', 'orca orchestration check; head -40 file',
                        "printf '%s' 'orca orchestration check | head -40'",
                        "cat <<'EOF'\norca orchestration check | head -40\nEOF",
                        "cat <<- 'EOF'\n\torca orchestration check | head -40\n\tEOF"):
            with self.subTest(command=command):
                code, output, run = self.invoke(
                    dict(payload(), tool_name='Bash', tool_input={'command': command}), mail_check=True)
                self.assertEqual((code, output), (0, None))
                run.assert_not_called()

    def test_large_bash_input_runs_the_mail_guard_without_question_denial(self):
        script = "cat <<'EOF'\n" + 'x' * 70000 + '\nEOF\n'
        for suffix in ('', 'orca orchestration check | head -40'):
            with self.subTest(suffix=suffix):
                data = dict(payload(), tool_name='Bash', tool_input={'command': script + suffix})
                result = subprocess.run(['/usr/bin/python3', '-I', str(ROOT / 'kit/bin/om-agent-question-hook'),
                                         '--mail-check'], env=ORCA, input=json.dumps(data),
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr, '')
                if suffix:
                    self.assertIn('read the whole file', self.reason(json.loads(result.stdout)))
                else:
                    self.assertEqual(result.stdout, '')

    def test_asks_with_original_choices_and_descriptions_then_denies_with_mail_instructions(self):
        code, output, run = self.invoke()
        self.assertEqual(code, 0)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ['/usr/local/bin/omctl', 'tasks', 'ask'])
        self.assertIn(QUESTION['question'], argv[4])
        self.assertIn('Fixture', argv[4])
        self.assertIn('Local: Disposable local fixture', argv[4])
        self.assertEqual(argv[5:], ['--revision', '1', '--option=Local', '--option=Staging',
                                    '--recommend', '1', '--json', '--html'])
        self.assertNotIn('shell', run.call_args.kwargs)
        self.assertLessEqual(run.call_args.kwargs['timeout'], 8)
        reason = self.reason(output)
        for text in ('oq-' + '0' * 24, 'Orca mail', 'acknowledg', 'End your turn', 'Telegram delivery'):
            self.assertIn(text, reason)

    def test_batch_has_one_card_per_question_and_same_call_retries_same_references(self):
        second = dict(QUESTION, question='Which second fixture?')
        data = payload(QUESTION, second)
        _, output, first = self.invoke(data, reply=[receipt(), receipt(1)])
        _, _, retry = self.invoke(data, reply=[receipt(), receipt(1)])
        refs = [call.args[0][3] for call in first.call_args_list]
        self.assertEqual(len(set(refs)), 2)
        self.assertEqual(refs, [call.args[0][3] for call in retry.call_args_list])
        self.assertIn('oq-' + '1' * 24, self.reason(output))
        changed = dict(data, tool_use_id='toolu_next')
        _, _, next_call = self.invoke(changed, reply=[receipt(), receipt(1)])
        self.assertNotEqual(refs, [call.args[0][3] for call in next_call.call_args_list])

    def test_multiselect_keeps_options_and_explains_reply_with_multiple_labels(self):
        _, output, run = self.invoke(payload(dict(QUESTION, multiSelect=True)))
        self.assertIn('Reply to the card with all selected labels', run.call_args.args[0][4])
        self.assertIn('--option=Local', run.call_args.args[0])
        self.reason(output)

    def test_owner_bypasses_before_reading_even_broken_input(self):
        for env in ({}, {**ORCA, 'OM_OWNER_SESSION': '1'},
                    {'OM_CONTEXT': 'coding', 'OM_OWNER_SESSION': '1'}):
            with self.subTest(env=env):
                code, output, run = self.invoke(env=env, raw='invalid')
                self.assertEqual((code, output), (0, None))
                run.assert_not_called()

    def test_non_orca_om_agent_returns_question_to_caller_without_sending(self):
        for env in ({'OM_CONTEXT': 'coding'}, {'OM_AGENT_UNIT': 'om-agent-fixture'}):
            with self.subTest(env=env):
                _, output, run = self.invoke(env=env)
                self.assertIn('final result to your caller', self.reason(output))
                run.assert_not_called()

    def test_agent_markers_guard_and_legacy_owner_session_never_bypasses(self):
        for env in (
            {'OM_CONTEXT': 'coding'},
            {'OM_AGENT_UNIT': 'om-agent-fixture'},
            {**ORCA},
            {'OM_CONTEXT': 'coding', 'CE_DEV_OWNER_SESSION': '1'},
            {'OM_AGENT_UNIT': 'om-agent-fixture', 'CE_DEV_OWNER_SESSION': '1'},
            {**ORCA, 'CE_DEV_OWNER_SESSION': '1'},
        ):
            with self.subTest(env=env):
                self.assertTrue(hook.managed(env))
        for env in ({'CE_CONTEXT': 'coding'}, {'CE_AGENT_UNIT': 'legacy-agent-fixture'}):
            with self.subTest(removed_legacy=env):
                self.assertFalse(hook.managed(env))
        self.assertNotIn('CE_CONTEXT', hook.CURRENT_COMMAND)
        self.assertNotIn('CE_AGENT_UNIT', hook.CURRENT_COMMAND)
        self.assertNotIn('CE_DEV_OWNER_SESSION', hook.CURRENT_COMMAND)
        _, output, run = self.invoke(env={'OM_CONTEXT': 'coding', 'CE_DEV_OWNER_SESSION': '1'})
        self.assertIn('final result to your caller', self.reason(output))
        run.assert_not_called()

    def test_other_tools_and_user_input_have_no_effect(self):
        for changes in ({'tool_name': 'Bash'}, {'hook_event_name': 'UserPromptSubmit'}):
            code, output, run = self.invoke(dict(payload(), **changes))
            self.assertEqual((code, output), (0, None))
            run.assert_not_called()

    def test_invalid_batch_never_sends_first_question(self):
        cases = [dict(QUESTION, options=[]), dict(QUESTION, question='x' * 2401),
                 dict(QUESTION, options=[{'label': 'x' * 101, 'description': 'long'}, QUESTION['options'][1]]),
                 dict(QUESTION, multiSelect='yes'), dict(QUESTION, options=QUESTION['options'][:1] * 2)]
        for bad in cases:
            with self.subTest(bad=bad):
                _, output, run = self.invoke(payload(QUESTION, bad))
                self.assertIn('No cards admitted', self.reason(output))
                run.assert_not_called()

    def test_raw_placeholder_stops_batch_before_card_text_is_composed(self):
        for prompt in ('QUESTION', 'REFERENCE', 'TODO', 'TBD', '123456789'):
            with self.subTest(prompt=prompt):
                _, output, run = self.invoke(payload(QUESTION, dict(QUESTION, question=prompt)))
                self.assertIn('No cards admitted', self.reason(output))
                run.assert_not_called()

    def test_invalid_input_or_identity_is_denied_without_echoing_payload(self):
        for raw in ('{', '[]', 'x' * 65537, '{"tool_name":"Bash","tool_name":"AskUserQuestion"}'):
            _, output, run = self.invoke(raw=raw)
            self.assertIn('No cards admitted', self.reason(output))
            run.assert_not_called()
        data = payload()
        del data['tool_use_id']
        _, output, run = self.invoke(data)
        self.reason(output)
        run.assert_not_called()

    def test_secret_literal_is_not_forwarded_or_echoed(self):
        value = 'sk-' + '7' * 24  # Synthetic shape, never a real credential.
        _, output, run = self.invoke(payload(dict(QUESTION, question=value)))
        self.reason(output)
        self.assertNotIn(value, json.dumps(output))
        run.assert_not_called()

    def test_shell_metacharacters_are_literal_argv(self):
        question = dict(QUESTION, question='Use $(touch /tmp/om-never) or `false`?',
                        options=[{'label': '--json', 'description': 'Literal option'}, QUESTION['options'][1]])
        _, output, run = self.invoke(payload(question))
        wire, visible = cli.render_owner_html(run.call_args.args[0][4])
        self.assertIn('Use $(touch /tmp/om-never) or false?', visible)
        self.assertIn('<code>false</code>', wire)
        self.assertIn('--option=--json', run.call_args.args[0])
        self.reason(output)

    def test_failure_never_allows_prompt_or_claims_delivery_and_keeps_exact_retry(self):
        failures = [subprocess.TimeoutExpired('fixture', 8), OSError('fixture unavailable'),
                    subprocess.CompletedProcess([], 3, '{"ok":false,"message":"refused"}', ''),
                    subprocess.CompletedProcess([], 0, 'not json', ''),
                    subprocess.CompletedProcess([], 0, '{"ok":true,"request":null}', '')]
        for failure in failures:
            with self.subTest(failure=failure):
                _, output, run = self.invoke(reply=[failure])
                reason = self.reason(output)
                self.assertIn(run.call_args.args[0][3], reason)
                self.assertIn('same reference and revision', reason)
                self.assertIn('tasks needs-you', reason)
                self.assertNotIn('refused', reason)  # Never echo untrusted CLI output.

    def test_partial_batch_reports_first_receipt_and_stops_without_losing_retry_identity(self):
        _, output, run = self.invoke(payload(QUESTION, QUESTION, QUESTION),
                                    reply=[receipt(), subprocess.TimeoutExpired('fixture', 8)])
        self.assertEqual(run.call_count, 2)
        reason = self.reason(output)
        self.assertIn('oq-' + '0' * 24, reason)
        self.assertIn(run.call_args.args[0][3], reason)

    def test_unexpected_batch_failure_keeps_the_receipt_and_remaining_replays(self):
        _, output, run = self.invoke(payload(QUESTION, QUESTION, QUESTION),
                                    reply=[receipt(), RuntimeError('synthetic adapter detail')])
        reason = self.reason(output)
        self.assertEqual(run.call_count, 2)
        self.assertIn('oq-' + '0' * 24, reason)
        self.assertIn('Admission unconfirmed for ' + run.call_args.args[0][3], reason)
        self.assertEqual(reason.count('Exact card command for '), 2)
        self.assertNotIn('synthetic adapter detail', reason)

    def test_a_later_question_with_an_unencodable_character_blocks_the_whole_batch(self):
        malformed = dict(QUESTION, question='Use the fixture \udcff?')
        self.assertTrue(os.fsencode(malformed['question']).endswith(b'\xff?'))
        _, output, run = self.invoke(payload(QUESTION, malformed), reply=[receipt(), receipt(1)])
        self.assertIn('No cards admitted', self.reason(output))
        run.assert_not_called()

    def test_a_filesystem_encoding_failure_blocks_the_whole_batch(self):
        second = dict(QUESTION, question='Use the café fixture?')
        with patch.object(hook.os, 'fsencode', side_effect=lambda argument: argument.encode('ascii')) as encode:
            _, output, run = self.invoke(payload(QUESTION, second), reply=[receipt(), receipt(1)])
        self.assertTrue(any('café' in call.args[0] for call in encode.call_args_list))
        self.assertIn('No cards admitted', self.reason(output))
        run.assert_not_called()

    def test_question_backticks_do_not_end_the_replay_fence(self):
        question = dict(QUESTION, question='Use this fixture?\n`````\nKeep the exact text.')
        unavailable = subprocess.TimeoutExpired('fixture', 8)
        _, output, run = self.invoke(payload(question), reply=[unavailable])
        fence = '`' * 6
        reason = self.reason(output)
        quoted = reason.split(fence + 'sh\n', 1)[1].split('\n' + fence, 1)[0]
        self.assertEqual(shlex.split(quoted), run.call_args.args[0])

    def test_unavailable_admission_has_distinct_same_run_guidance(self):
        result = subprocess.CompletedProcess([], 3, json.dumps({'ok': False, 'error': 'owner_request_unavailable',
                                             'message': 'untrusted identity detail'}), '')
        _, output, run = self.invoke(reply=[result])
        reason = self.reason(output)
        self.assertIn('OS question admission is unavailable', reason)
        self.assertIn('same Orca Run', reason)
        self.assertIn(run.call_args.args[0][3], reason)
        self.assertNotIn('untrusted identity detail', reason)

    def test_failed_and_unattempted_questions_each_include_a_complete_replay_command(self):
        _, output, run = self.invoke(payload(QUESTION, QUESTION), reply=[subprocess.TimeoutExpired('fixture', 8)])
        reason = self.reason(output)
        commands = [shlex.split(part.split('\n```', 1)[0]) for part in reason.split('```sh\n')[1:]]
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], run.call_args.args[0])
        self.assertNotEqual(commands[0][3], commands[1][3])
        self.assertEqual(commands[0][4:], commands[1][4:])

    def test_existing_definite_rejection_token_stops_unchanged_retry_without_echoing_message(self):
        result = subprocess.CompletedProcess([], 3, json.dumps({'ok': False, 'error': 'owner_request',
                                             'message': 'untrusted CLI detail'}), '')
        _, output, _ = self.invoke(reply=[result])
        reason = self.reason(output)
        self.assertIn('owner_request', reason)
        self.assertIn('Do not retry unchanged', reason)
        self.assertNotIn('untrusted CLI detail', reason)

    def test_an_untyped_question_during_afk_names_the_flags_to_add(self):
        from om_owner_requests import AFK_TERMS_REQUIRED

        result = subprocess.CompletedProcess([], 3, json.dumps({'ok': False, 'error': 'owner_request',
                                             'message': AFK_TERMS_REQUIRED}), '')
        _, output, _ = self.invoke(reply=[result])
        reason = self.reason(output)
        self.assertIn('--option-types', reason)
        self.assertIn('Add both flags to the command below', reason)
        self.assertNotIn('Do not retry unchanged', reason)

    def test_existing_settled_request_states_stop_unchanged_retry(self):
        for state in ('closed', 'superseded', 'expired'):
            with self.subTest(state=state):
                _, output, _ = self.invoke(reply=[receipt(state=state)])
                reason = self.reason(output)
                self.assertIn('request state: ' + state, reason)
                self.assertIn('Do not retry unchanged', reason)

    def test_entrypoint_unexpected_errors_and_interrupts_return_denial_guidance_without_traceback(self):
        for error in (ImportError('fixture failure'), MemoryError('fixture failure'), KeyboardInterrupt()):
            with self.subTest(error=error):
                fake = types.SimpleNamespace(main=lambda: (_ for _ in ()).throw(error))
                output = io.StringIO()
                with patch.dict(sys.modules, {'om_agent_questions': fake}), contextlib.redirect_stdout(output), \
                        self.assertRaises(SystemExit) as ended:
                    runpy.run_path(str(ROOT / 'kit/bin/om-agent-question-hook'))
                self.assertEqual(ended.exception.code, 0)
                reason = self.reason(json.loads(output.getvalue()))
                self.assertIn('tasks needs-you', reason)
                self.assertNotIn('fixture failure', reason)

    def test_entrypoint_import_failure_returns_denial_without_loading_adapter(self):
        output = io.StringIO()
        with patch.dict(sys.modules, {'om_agent_questions': None}), contextlib.redirect_stdout(output), \
                self.assertRaises(SystemExit) as ended:
            runpy.run_path(str(ROOT / 'kit/bin/om-agent-question-hook'))
        self.assertEqual(ended.exception.code, 0)
        self.assertIn('tasks needs-you', self.reason(json.loads(output.getvalue())))

    def test_isolated_entrypoint_denies_non_orca_without_touching_native_services(self):
        result = subprocess.run(['/usr/bin/python3', '-I', str(ROOT / 'kit/bin/om-agent-question-hook')],
                                env={'OM_CONTEXT': 'coding'}, input=json.dumps(payload()),
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn('final result to your caller', self.reason(json.loads(result.stdout)))
        self.assertEqual(result.stderr, '')


class QuestionHookInstallTests(unittest.TestCase):
    def test_original_commands_migrate_but_owner_and_near_match_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            path = home / '.local/state/claude/settings.json'
            path.parent.mkdir(parents=True)
            keep = [
                'owner command',
                ': om-managed-question-hook-extra; leave this',
                ': ce-dev-managed-question-hook-extra; leave this',
            ]
            commands = [
                *keep,
                ': ce-dev-managed-question-hook; : mail-check; old',
                ': ce-dev-managed-question-hook; old',
            ]
            group = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': c} for c in commands]}
            path.write_text(json.dumps({'hooks': {'PreToolUse': [group]}}))
            self.configure(home)
            changed_bytes = path.read_bytes()
            changed = json.loads(changed_bytes)
            mail = (': om-managed-question-hook; : mail-check; '
                    'if [ "${OM_OWNER_SESSION:-}" = 1 ]; then exit 0; fi; '
                    'if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ "${OM_CONTEXT:-}" = coding ] '
                    '|| [ -n "${OM_AGENT_UNIT:-}" ]; then exec /usr/bin/python3 -I '
                    '/usr/local/lib/om/bin/om-agent-question-hook --mail-check; fi')
            expected_commands = [*keep, mail, mail.replace(': mail-check; ', '').replace(' --mail-check', '')]
            self.assertEqual([h['command'] for row in changed['hooks']['PreToolUse'] for h in row['hooks']],
                             expected_commands)
            self.assertEqual(changed['env']['CLAUDE_CODE_TMPDIR'], str(home / '.cache/om/claude'))
            # Second installation is a no-op (no double hooks, exact bytes unchanged).
            stamp = path.stat().st_mtime_ns
            self.configure(home)
            self.assertEqual(path.read_bytes(), changed_bytes)
            self.assertEqual(path.stat().st_mtime_ns, stamp)

    def test_rollback_duplicate_om_and_ce_dev_hooks_collapse_to_one_each_on_forward_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            path = home / '.local/state/claude/settings.json'
            path.parent.mkdir(parents=True)
            keep = ['owner command', ': om-managed-question-hook-extra; leave this']
            om_mail = hook.mail_settings()
            om_ask = hook.settings()
            ce_mail = {
                'matcher': '^Bash$',
                'hooks': [{'type': 'command',
                           'command': om_mail['hooks'][0]['command'].replace(
                               hook.COMMAND_MARKER, hook.LEGACY_COMMAND_MARKER, 1),
                           'timeout': 5}],
            }
            ce_ask = {
                'matcher': '^AskUserQuestion$',
                'hooks': [{'type': 'command',
                           'command': om_ask['hooks'][0]['command'].replace(
                               hook.COMMAND_MARKER, hook.LEGACY_COMMAND_MARKER, 1),
                           'timeout': 45, 'onFailure': 'block'}],
            }
            owner_group = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': c} for c in keep]}
            # State left after rolling back to the older OS version (which kept om hooks and added ce-dev hooks).
            path.write_text(json.dumps({'hooks': {'PreToolUse': [owner_group, om_mail, om_ask, ce_mail, ce_ask]}}))
            self.configure(home)
            changed = json.loads(path.read_bytes())
            self.assertEqual(
                [h['command'] for row in changed['hooks']['PreToolUse'] for h in row['hooks']],
                [*keep, om_mail['hooks'][0]['command'], om_ask['hooks'][0]['command']],
            )

    def configure(self, home):
        with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                patch.object(inst, 'uidgid', return_value=(1000, 1000)), \
                patch.object(inst.os, 'chown'), patch.object(inst.os, 'fchown'):
            return inst.agent_question_policy()

    def test_agent_question_policy_uses_real_fchown_and_fchmod_before_replace(self):
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            claude = home / '.local/state/claude/settings.json'
            codex = home / '.local/state/codex/AGENTS.md'
            events = []
            real_fchown = os.fchown
            real_fchmod = os.fchmod
            real_replace = os.replace
            def spy_fchown(fd, u, g):
                events.append(('fchown', fd, u, g))
                return real_fchown(fd, u, g)
            def spy_fchmod(fd, mode):
                events.append(('fchmod', fd, mode))
                return real_fchmod(fd, mode)
            def spy_replace(src, dst):
                events.append(('replace', pathlib.Path(dst)))
                return real_replace(src, dst)
            with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                    patch.object(inst, 'uidgid', return_value=(uid, gid)), \
                    patch.object(inst.os, 'chown') as post_chown, \
                    patch.object(inst.os, 'fchown', side_effect=spy_fchown), \
                    patch.object(inst.os, 'fchmod', side_effect=spy_fchmod), \
                    patch.object(inst.os, 'replace', side_effect=spy_replace):
                inst.agent_question_policy()
            post_chown.assert_not_called()
            prev_idx = -1
            for target in (claude, codex):
                rep_idx = next(i for i, ev in enumerate(events) if i > prev_idx and ev == ('replace', target))
                window = events[prev_idx + 1:rep_idx]
                self.assertTrue(any(ev[0] == 'fchown' and ev[2:] == (uid, gid) for ev in window), window)
                self.assertTrue(any(ev[0] == 'fchmod' and ev[2] == 0o600 for ev in window), window)
                st = target.lstat()
                self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)), (uid, gid, 0o600))
                prev_idx = rep_idx

    def test_install_puts_claude_scratch_on_disk_and_keeps_another_choice(self):
        # #1281: /tmp is memory. Only the Claude setting moves; TMPDIR would break tests (long socket paths).
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            settings = home / '.local/state/claude/settings.json'
            settings.parent.mkdir(parents=True)
            for before, after in (({}, {'CLAUDE_CODE_TMPDIR': str(home / '.cache/om/claude')}),
                                  ({'env': {'A': 'b'}}, {'A': 'b', 'CLAUDE_CODE_TMPDIR': str(home / '.cache/om/claude')}),
                                  ({'env': {'CLAUDE_CODE_TMPDIR': '/tmp'}}, {'CLAUDE_CODE_TMPDIR': '/tmp'})):
                with self.subTest(before=before):
                    settings.write_text(json.dumps(before))
                    self.configure(home)
                    self.assertEqual(json.loads(settings.read_text())['env'], after)
            settings.write_text('{"env": []}')
            with self.assertRaisesRegex(ValueError, 'env settings'):
                self.configure(home)
            self.assertEqual(settings.read_text(), '{"env": []}')

    def test_install_preserves_other_hooks_settings_and_codex_content_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            claude = home / '.local/state/claude/settings.json'
            claude.parent.mkdir(parents=True)
            original = {'model': 'owner-model', 'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'owner-stop'}]}],
                        'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'owner-check'}]}]}}
            claude.write_text(json.dumps(original))
            codex = home / '.local/state/codex/AGENTS.md'
            codex.parent.mkdir(parents=True)
            codex.write_text('Keep my own instructions.\n')
            self.configure(home)
            doc = json.loads(claude.read_text())
            self.assertEqual(doc['model'], original['model'])
            self.assertEqual(doc['hooks']['Stop'], original['hooks']['Stop'])
            self.assertEqual(doc['hooks']['PreToolUse'][:-2], original['hooks']['PreToolUse'])
            mail_guard = doc['hooks']['PreToolUse'][-2]
            self.assertEqual(mail_guard['matcher'], '^Bash$')
            self.assertEqual(mail_guard['hooks'][0]['command'],
                             hook.COMMAND_MARKER + ': mail-check; '
                             + hook.CURRENT_COMMAND.replace(hook.ENTRYPOINT, hook.ENTRYPOINT + ' --mail-check'))
            added = doc['hooks']['PreToolUse'][-1]
            self.assertEqual(added['matcher'], '^AskUserQuestion$')
            self.assertEqual(added['hooks'][0]['onFailure'], 'block')
            self.assertEqual(added['hooks'][0]['timeout'], 45)
            self.assertTrue(codex.read_text().startswith('Keep my own instructions.\n'))
            for word in ('OM_OWNER_SESSION=1', 'Orca mail', 'final result to your caller', 'request_user_input'):
                self.assertIn(word, codex.read_text())
            before = [path.read_bytes() for path in (claude, codex)]
            stamps = [path.stat().st_mtime_ns for path in (claude, codex)]
            self.configure(home)
            self.assertEqual([path.read_bytes() for path in (claude, codex)], before)
            self.assertEqual([path.stat().st_mtime_ns for path in (claude, codex)], stamps)

    def test_owner_guard_does_not_execute_missing_adapter_or_parse_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            command = hook.settings()['hooks'][0]['command'].replace(hook.ENTRYPOINT, str(pathlib.Path(tmp) / 'missing'))
            for env in ({}, {**ORCA, 'OM_OWNER_SESSION': '1'}):
                with self.subTest(env=env):
                    result = subprocess.run(['/bin/sh', '-c', command], env=env, input='bad input',
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))

    def test_malformed_or_disabled_settings_are_preserved_and_install_refuses(self):
        for content in ('{', '[]', '{"hooks":[]}', '{"hooks":{"PreToolUse":{}}}',
                        '{"disableAllHooks":true}', '{"model":"a","model":"b"}'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                home = pathlib.Path(tmp)
                path = home / '.local/state/claude/settings.json'
                path.parent.mkdir(parents=True)
                path.write_text(content)
                with self.assertRaises(ValueError):
                    self.configure(home)
                self.assertEqual(path.read_text(), content)

    def test_install_refuses_configuration_symlink_escaping_home(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            home = pathlib.Path(tmp)
            path = home / '.local/state/claude/settings.json'
            path.parent.mkdir(parents=True)
            target = pathlib.Path(outside) / 'owner.json'
            target.write_text('{}')
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                self.configure(home)
            self.assertEqual(target.read_text(), '{}')

    def test_install_refuses_parent_symlink_escaping_home(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            home = pathlib.Path(tmp)
            parent = home / '.local/state'
            parent.mkdir(parents=True)
            (parent / 'claude').symlink_to(outside)
            with self.assertRaises(ValueError):
                self.configure(home)
            self.assertEqual(list(pathlib.Path(outside).iterdir()), [])

    def test_reconcile_duplicates_keeps_other_handlers_in_the_same_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            path = home / '.local/state/claude/settings.json'
            path.parent.mkdir(parents=True)
            owner = {'type': 'command', 'command': 'owner-check'}
            group = hook.settings()
            group['hooks'].append(owner)
            path.write_text(json.dumps({'hooks': {'PreToolUse': [group, hook.settings()]}}))
            self.configure(home)
            groups = json.loads(path.read_text())['hooks']['PreToolUse']
            handlers = [h for group in groups for h in group['hooks']]
            self.assertEqual(handlers.count(owner), 1)
            self.assertEqual(sum(h.get('command') == hook.COMMAND for h in handlers), 1)

    def test_managed_markers_replace_old_wording_and_path_without_touching_owner_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            claude = home / '.local/state/claude/settings.json'
            codex = home / '.local/state/codex/AGENTS.md'
            for path in (claude, codex):
                path.parent.mkdir(parents=True)
            owner = {'type': 'command', 'command': 'owner-check'}
            previous = dict(hook.settings()['hooks'][0], command=': ce-dev-managed-question-hook; /earlier/entrypoint')
            # Exact unmarked command shipped in 4.6.196 (bd23a38).
            legacy_command = ('if [ "${CE_DEV_OWNER_SESSION:-}" = 1 ]; then exit 0; fi; '
                              'if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ "${CE_CONTEXT:-}" = coding ] '
                              '|| [ -n "${CE_AGENT_UNIT:-}" ]; then exec /usr/bin/python3 -I '
                              '/usr/local/lib/ce-dev/bin/ce-agent-question-hook; fi')
            legacy = dict(hook.settings()['hooks'][0], command=legacy_command)
            group = dict(hook.settings(), hooks=[owner, previous, legacy])
            claude.write_text(json.dumps({'hooks': {'PreToolUse': [group]}}))
            codex.write_text('Keep this instruction.\nOS managed questions (#450): Earlier wording.\n'
                             'Keep this other instruction.\nOS managed questions (#450): Duplicate wording.\n')
            self.configure(home)
            groups = json.loads(claude.read_text())['hooks']['PreToolUse']
            self.assertEqual([item for group in groups for item in group['hooks']],
                             [owner, hook.mail_settings()['hooks'][0], hook.settings()['hooks'][0]])
            templates = ROOT / 'kit/templates'
            load_set = (templates / 'AGENTS.md').read_text().rstrip() + '\n\n' + (templates / 'PROFILES.md').read_text()
            expected = ('Keep this instruction.\nKeep this other instruction.\n'
                        + inst.CODEX_POLICY_BEGIN + '\n' + load_set + inst.CODEX_POLICY_END + '\n')
            self.assertEqual(codex.read_text(), expected)
            self.assertNotIn(hook.CODEX_MARKER, codex.read_text())

    def test_malformed_codex_fences_leave_both_provider_files_untouched(self):
        begin = inst.CODEX_POLICY_BEGIN.encode() + b'\n'
        end = inst.CODEX_POLICY_END.encode() + b'\n'
        cases = {'unclosed': begin, 'orphan': end, 'inverted': end + begin,
                 'duplicate': begin + end + begin + end}
        for name, fence in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                home = pathlib.Path(tmp)
                claude = home / '.local/state/claude/settings.json'
                codex = home / '.local/state/codex/AGENTS.md'
                original = b'{"model": "owner-model"}\r\n'
                malformed = b'Owner text\r\n' + fence
                for path, content in ((claude, original), (codex, malformed)):
                    path.parent.mkdir(parents=True)
                    path.write_bytes(content)
                with patch.object(inst, 'atomic') as write:
                    with self.assertRaisesRegex(ValueError, 'Malformed OS Codex policy fence'):
                        self.configure(home)
                write.assert_not_called()
                self.assertEqual(claude.read_bytes(), original)
                self.assertEqual(codex.read_bytes(), malformed)

    def test_stale_codex_fence_is_replaced_between_unchanged_owner_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            codex = home / '.local/state/codex/AGENTS.md'
            codex.parent.mkdir(parents=True)
            prefix = 'Owner café details with spaces  \r\n'.encode()
            suffix = b'\r\nOwner second line\r\nOwner final line without newline'
            begin = inst.CODEX_POLICY_BEGIN.encode()
            end = inst.CODEX_POLICY_END.encode()
            codex.write_bytes(prefix + begin + b'\r\nOld card\r\n' + end + b'\r\n' + suffix)
            self.configure(home)
            templates = ROOT / 'kit/templates'
            core = (templates / 'AGENTS.md').read_bytes().rstrip()
            card = (templates / 'PROFILES.md').read_bytes()
            self.assertEqual(codex.read_bytes(), prefix + begin + b'\n' + core + b'\n\n' + card + end + b'\n' + suffix)

    def test_legacy_codex_pointer_is_removed_without_removing_a_near_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            codex = home / '.local/state/codex/AGENTS.md'
            codex.parent.mkdir(parents=True)
            old_pointer = b'Read /etc/om/AGENTS.md before any task. It owns machine-level paths and deployment rules.'
            prefix = old_pointer + b' See my notes.\r\n'
            codex.write_bytes(prefix + old_pointer + b'\r\n')
            self.configure(home)
            content = codex.read_bytes()
            self.assertTrue(content.startswith(prefix + inst.CODEX_POLICY_BEGIN.encode() + b'\n'))
            self.assertNotIn(old_pointer, content[len(prefix):].splitlines())

    def test_dev_configuration_calls_policy_and_entrypoint_imports_from_installed_tree(self):
        class Reached(Exception):
            pass
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            path = home / '.local/state/codex/config.toml'
            path.parent.mkdir(parents=True)
            path.write_text('check_for_update_on_startup = false\n')
            with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                    patch.object(inst, 'dev_config_document', return_value={'repos': [], 'writable_profiles': []}), \
                    patch.object(inst, 'atomic'), patch.object(inst, 'prepare_owner_dirs'), \
                    patch.object(inst, 'env_values', return_value={'HISTFILE': str(home / '.bash_history')}), \
                    patch.object(inst, 'managed_write'), \
                    patch.object(inst, 'append_owner'), patch.object(inst, 'configure_shell'), \
                    patch.object(inst, 'agent_policy_references'), patch.object(inst, 'claude_policy_import'), \
                    patch.object(inst, 'agy_policy_plugin'), \
                    patch.object(inst, 'agent_question_policy', side_effect=Reached) as policy:
                with self.assertRaises(Reached):
                    inst.dev_configure()
            policy.assert_called_once_with()
        entry = (ROOT / 'kit/bin/om-agent-question-hook').read_text()
        self.assertIn("parents[1] / 'lib'", entry)
        self.assertIn('om_agent_questions.main()', entry)


class QuestionAdmissionTests(unittest.TestCase):
    setUp = requests_fixture.RequestCase.setUp

    def test_hook_cli_admission_retry_and_mail_answer_use_the_existing_request_lifecycle(self):
        self.native.sender['agentIdentity'] = 'claude'

        def command(argv, **kwargs):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli.main(argv[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), '')

        env = {'ORCA_TERMINAL_HANDLE': requests_fixture.HANDLE,
               'ORCA_PANE_KEY': requests_fixture.ATTRIBUTION['pane']}
        for _ in range(2):
            output = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch('sys.stdin', io.StringIO(json.dumps(payload()))), \
                    contextlib.redirect_stdout(output), patch.object(hook.subprocess, 'run', side_effect=command), \
                    patch.object(cli, 'exchange', side_effect=lambda socket, req, **kw:
                               self.service.internal(req, requests_fixture.WHO, requests_fixture.Peer())):
                self.assertEqual(hook.main(), 0)
            self.assertEqual(json.loads(output.getvalue())['hookSpecificOutput']['permissionDecision'], 'deny')
        rows = self.requests.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['options'], ['Local', 'Staging'])
        self.assertEqual(rows[0]['recommend'], 0)
        self.assertIn(QUESTION['question'], rows[0]['question'])
        self.requests.claim_card(rows[0]['id'], use_html=True)
        card = self.requests.bind_card(rows[0]['id'], nonce=rows[0]['card']['nonce'], message_id=10,
                                       owner=requests_fixture.OWNER, destination_verified=True)
        requests_fixture.RequestCase.answer(self, card)
        self.service.deliver(card['id'])
        mail = '\n'.join(self.native.bodies.values())
        self.assertIn('Local', mail)
        self.assertIn('tasks acknowledge-request', mail)
        self.assertTrue(any('run:run_asker' in call[0] for call in self.native.calls if 'send' in call[0]))

    def test_managed_hook_keeps_tag_shaped_labels_and_descriptions_literal(self):
        question = dict(QUESTION, header='<b>Topic</b>',
                        options=[{'label': 'Local', 'description': 'Use <path> rather than </code> as the target.'},
                                 QUESTION['options'][1]])

        def command(argv, **_kwargs):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(argv[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), '')

        def exchange(_socket, req, **_kwargs):
            try:
                return self.service.internal(req, requests_fixture.WHO, requests_fixture.Peer())
            except cli.Refused as error:
                return {'ok': False, 'error': 'owner_request', 'message': str(error)}

        env = {'ORCA_TERMINAL_HANDLE': requests_fixture.HANDLE,
               'ORCA_PANE_KEY': requests_fixture.ATTRIBUTION['pane']}
        with patch.dict(os.environ, env, clear=True), patch('sys.stdin', io.StringIO(json.dumps(payload(question)))), \
                patch.object(hook.subprocess, 'run', side_effect=command), patch.object(cli, 'exchange', side_effect=exchange), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(hook.main(), 0)
        self.assertIn('Recorded oq-', output.getvalue())
        [row] = self.requests.rows()
        wire, visible = cli.render_owner_html(row['question'])
        self.assertIn('[<b>Topic</b>]', visible)
        self.assertIn('Use <path> rather than </code> as the target.', visible)
        self.assertNotIn('<b>Topic</b>', wire)

    def test_managed_hook_reads_back_the_original_plain_card_after_upgrade(self):
        data = payload()
        reference, _, labels, _ = hook.questions(data)[0]
        legacy_question = ('[Fixture]\n' + QUESTION['question']
                           + '\n\nLocal: Disposable local fixture\nStaging: Shared staging fixture')
        original = self.service.internal({
            'v': 1, 'op': 'owner.ask', 'reference': reference, 'question': legacy_question,
            'options': labels, 'recommend': 0, 'sender': requests_fixture.ATTRIBUTION,
        }, requests_fixture.WHO, requests_fixture.Peer())['request']
        calls = []

        def exchange(_socket, req, **_kwargs):
            calls.append(req)
            try:
                return self.service.internal(req, requests_fixture.WHO, requests_fixture.Peer())
            except cli.Refused as error:
                return {'ok': False, 'error': 'owner_request', 'message': str(error)}

        def command(argv, **_kwargs):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(argv[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), '')

        env = {'ORCA_TERMINAL_HANDLE': requests_fixture.HANDLE,
               'ORCA_PANE_KEY': requests_fixture.ATTRIBUTION['pane']}
        with patch.dict(os.environ, env, clear=True), patch('sys.stdin', io.StringIO(json.dumps(data))), \
                patch.object(hook.subprocess, 'run', side_effect=command), patch.object(cli, 'exchange', side_effect=exchange), \
                patch.object(self.admin, 'relay') as relay, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(hook.main(), 0)
        self.assertIn('Recorded ' + original['id'], output.getvalue())
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]['html'])
        self.assertTrue(calls[1]['retry_only'])
        self.assertEqual(self.requests.rows(), [original])
        relay.assert_not_called()

    def test_stored_but_timed_out_admission_replays_offered_command_without_changing_card(self):
        env = {'ORCA_TERMINAL_HANDLE': requests_fixture.HANDLE,
               'ORCA_PANE_KEY': requests_fixture.ATTRIBUTION['pane']}
        sent = []

        def exchange(socket, req, **kw):
            return self.service.internal(req, requests_fixture.WHO, requests_fixture.Peer())

        def stored_timeout(argv, **kwargs):
            sent.append(argv)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(argv[2:]), 0)
            raise subprocess.TimeoutExpired('fixture lost receipt after storing', 8)

        question = dict(QUESTION, multiSelect=True, question="Which 'fixture' handles $(false)?")
        output = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch.object(cli, 'exchange', side_effect=exchange):
            with patch('sys.stdin', io.StringIO(json.dumps(payload(question)))), contextlib.redirect_stdout(output), \
                    patch.object(hook.subprocess, 'run', side_effect=stored_timeout):
                self.assertEqual(hook.main(), 0)
            first = self.requests.rows()
            self.assertEqual(len(first), 1)
            reason = json.loads(output.getvalue())['hookSpecificOutput']['permissionDecisionReason']
            self.assertIn('```sh\n', reason)
            replay = shlex.split(reason.split('```sh\n', 1)[1].split('\n```', 1)[0])
            self.assertEqual(replay, sent[0])
            receipt_output = io.StringIO()
            with contextlib.redirect_stdout(receipt_output):
                self.assertEqual(cli.main(replay[2:]), 0)
        self.assertEqual(json.loads(receipt_output.getvalue())['request']['id'], first[0]['id'])
        self.assertEqual(self.requests.rows(), first)

    def test_managed_hook_keeps_literal_words_and_refuses_forbidden_mixed_format(self):
        env = {'ORCA_TERMINAL_HANDLE': requests_fixture.HANDLE,
               'ORCA_PANE_KEY': requests_fixture.ATTRIBUTION['pane']}

        def command(argv, **kwargs):
            output, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                try:
                    code = cli.main(argv[2:])
                except SystemExit as stop:
                    code = stop.code
            return subprocess.CompletedProcess(argv, code, output.getvalue(), errors.getvalue())

        cases = {'Run only tests/**/*.py before the merge?': None,
                 'Keep this example?\n```text\nLocal fixture output\n```': None,
                 'Keep `List<String>`?': 'Keep <code>List<String></code>?',
                 'Keep **bold** and <b>raw</b> tags?': None}
        for number, (prompt, converted) in enumerate(cases.items()):
            with self.subTest(prompt=prompt):
                data = payload(dict(QUESTION, question=prompt))
                data['tool_use_id'] = 'toolu_markdown_' + str(number)
                output = io.StringIO()
                with patch.dict(os.environ, env, clear=True), patch('sys.stdin', io.StringIO(json.dumps(data))), \
                        contextlib.redirect_stdout(output), patch.object(hook.subprocess, 'run', side_effect=command), \
                        patch.object(cli, 'exchange', side_effect=lambda socket, req, **kw:
                                     self.service.internal(req, requests_fixture.WHO, requests_fixture.Peer())):
                    self.assertEqual(hook.main(), 0)
                hook_output = json.loads(output.getvalue())['hookSpecificOutput']
                self.assertEqual(hook_output['permissionDecision'], 'deny')
                reason = hook_output['permissionDecisionReason']
                if prompt == 'Keep **bold** and <b>raw</b> tags?':
                    self.assertIn('draft format or arguments', reason)
                    self.assertNotIn('Recorded oq-', reason)
                    self.assertEqual(len(self.requests.rows()), number)
                    continue
                self.assertIn('Recorded oq-', reason)
                self.assertNotIn('Admission unconfirmed', reason)
                row = self.requests.rows()[-1] if len(self.requests.rows()) == number + 1 else None
                self.assertIsNotNone(row)
                self.assertIs(row['html'], True)
                if converted is None:
                    self.assertIn(prompt, row['question'])
                else:
                    self.assertIn(converted, row['question'])


if __name__ == '__main__':
    unittest.main()
