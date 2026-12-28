"""The omctl surface: one registry behind parsing, help, suggestions and completion."""
import ast
import contextlib
import importlib
import io
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import support
from celive import requires_live
from support import RETIRED_COMMANDS, ROOT, PROJECTS, fake_live
import om_access
import om_core as c
import om_install
from omctl import cli, completion, handlers, live, model, registry
from omctl.model import Usage

DEV = registry.DEV


@contextlib.contextmanager
def _gateway(enabled=True, host=None):
    """Keep the live probes and the fleet's import-time snapshot in sync."""
    from omctl import net_machines as machines
    if host is None:
        host = c.EDGE_HOST or 'gateway-fixture'
    with patch.dict(c._DEPLOY['gateway'], enabled=enabled, host=host), \
            patch.object(c, 'EDGE_HOST', host), \
            patch.multiple(machines, GATEWAY_ENABLED=enabled, EDGE_HOST=host):
        yield


class RegistryIntegrityTests(unittest.TestCase):

    def test_tasks_ask_help_scan_stops_at_the_separator(self):
        spec = next(spec for spec in registry.REGISTRY if spec.path == ('tasks', 'ask'))
        for flag in ('--help', '-h'):
            with self.subTest(flag=flag):
                self.assertTrue(cli.wants_help(spec, [flag, '--', 'fixture', 'Which fixture?']))
                self.assertFalse(cli.wants_help(spec, ['fixture', '--', flag]))

    def test_tasks_ask_help_output_uses_only_flags_before_separator(self):
        with patch.object(cli, 'detect_role', return_value=DEV):
            for help_flag, flags, literal in (('--help', [], ['--json', '--short']),
                                              ('-h', ['--short'], ['--json']),
                                              ('--help', ['--json'], ['--short'])):
                with self.subTest(help_flag=help_flag, flags=flags), patch('sys.stdout', new_callable=io.StringIO) as out:
                    self.assertEqual(cli.run(['tasks', 'ask', help_flag, *flags, '--', *literal]), 0)
                    self.assertEqual(out.getvalue(), cli.render_help(['tasks', 'ask'], DEV,
                        short='--short' in flags, as_json='--json' in flags) + '\n')

    def test_tasks_reply_routes_exact_followup_text_and_sender(self):
        import om_owner_request_cli as requests
        ident = 'oq-' + 'a' * 24
        answer = 'Both checks passed.\n  <fixture> & result'
        for reply, rendered in (
            ({'state': 'sent', 'message_id': 21}, 'Threaded reply sent · Telegram message 21'),
            ({'state': 'legacy_unverified', 'historical_message_id': 19},
             'Legacy reply record, unverified · historical Telegram message 19'),
        ):
            with self.subTest(state=reply['state']), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch.object(requests, 'exchange', return_value=dict(reply, ok=True)) as send, \
                    patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_self', 'ORCA_PANE_KEY': 'tab:leaf'}), \
                    patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(cli.run(['tasks', 'reply', ident, answer]), 0)
                self.assertEqual(output.getvalue().strip(), rendered)
            self.assertEqual(send.call_args.args, (requests.SOCKET, {
                'v': 1, 'op': 'owner.reply', 'id': ident, 'text': answer,
                'sender': {'handle': 'term_self', 'pane': 'tab:leaf'}}))
        help_text = cli.render_help(['tasks', 'reply'], DEV)
        self.assertIn('exact follow-up oq-', help_text)
        self.assertIn('--json', help_text)

    def test_tasks_reply_only_parsers_preserve_opaque_text_and_help(self):
        import om_owner_request_cli as requests

        ident = 'oq-' + 'a' * 24
        queued = {'ok': True, 'state': 'queued', 'request_id': ident}
        for entry, prefix in ((cli.run, ['tasks', 'reply']), (requests.main, ['reply'])):
            for words, answer in ((['apply'], 'apply'), (['- Both checks passed.'], '- Both checks passed.'),
                                  (['--', '- Both checks passed.'], '- Both checks passed.'), (['--', '--help'], '--help'),
                                  (['--', '--json'], '--json'), (['--', '--'], '--'), (['--as-given'], '--as-given')):
                with self.subTest(entry=entry.__module__, words=words), \
                        patch.object(cli, 'detect_role', return_value=DEV), \
                        patch.object(requests, 'exchange', return_value=queued) as send, \
                        patch('sys.stdout', new_callable=io.StringIO) as output:
                    self.assertEqual(entry([*prefix, ident, '--json', *words]), 0)
                    self.assertEqual(send.call_args.args[1]['text'], answer)
                    self.assertEqual(json.loads(output.getvalue()), queued)
            with patch.object(cli, 'detect_role', return_value=DEV), patch.object(requests, 'exchange') as send, \
                    patch('sys.stdout', new_callable=io.StringIO) as output:
                if entry is cli.run:
                    self.assertEqual(entry([*prefix, '--help', '--json']), 0)
                    self.assertEqual(json.loads(output.getvalue())['path'], ['tasks', 'reply'])
                else:
                    with self.assertRaises(SystemExit) as exit_code:
                        entry([*prefix, '--help'])
                    self.assertEqual(exit_code.exception.code, 0)
                    self.assertIn('REQUEST TEXT', output.getvalue())
                send.assert_not_called()

    def test_wake_routes_self_only_arguments_to_authenticated_socket_and_says_the_rows_state(self):
        import om_operation_cli
        for choice in (['--at', '2026-11-14T09:00:00+08:00'], ['--ci-run', '123']):
            with self.subTest(choice=choice), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch('sys.stdout', new_callable=io.StringIO), \
                    patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_self', 'ORCA_PANE_KEY': 'tab:leaf'}), \
                    patch.object(om_operation_cli, 'exchange', return_value={'ok': True, 'wake': 'wake-id'}) as send:
                self.assertEqual(cli.run(['tasks', 'wake', *choice, '--json']), 0)
                request = send.call_args.args[1]
                self.assertEqual(request['op'], 'work.wake')
                self.assertEqual(request['sender'], {'handle': 'term_self', 'pane': 'tab:leaf'})
                self.assertNotIn('run', request)
        for reply, code, text in (({'ok': True, 'state': 'recorded'}, 0, 'Wake recorded'),
                                  ({'ok': True, 'state': 'waiting'}, 0, 'already waiting; nothing changed'),
                                  ({'ok': True, 'state': 'sending'}, 0, 'being sent now'),
                                  ({'ok': True, 'state': 'fired'}, 0, 'already fired'),
                                  ({'ok': False, 'message': 'No wake was recorded: fixture.'}, 3, 'No wake was recorded')):
            with self.subTest(reply=reply), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch.object(om_operation_cli, 'exchange', return_value=reply):
                self.assertEqual(cli.run(['tasks', 'wake', '--ci-run', '123']), code)
                self.assertIn(text, out.getvalue())
        help_text = cli.render_help(['tasks', 'wake'], DEV, as_json=True)
        self.assertIn('--at', help_text)
        self.assertIn('--ci-run', help_text)
        self.assertIn('--repo', help_text)
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_self', 'ORCA_PANE_KEY': 'tab:leaf'}), \
                patch.object(om_operation_cli, 'exchange', return_value={'ok': True, 'state': 'recorded'}) as send:
            self.assertEqual(cli.run(['tasks', 'wake', '--ci-run', '49431232223', '--repo', c.owner_repo('os'), '--json']), 0)
            request = send.call_args.args[1]
            self.assertEqual(request['ci_run'], '49431232223')
            self.assertEqual(request['repo'], c.owner_repo('os'))
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch('sys.stderr', new_callable=io.StringIO), \
                patch.object(om_operation_cli, 'exchange') as send, \
                self.assertRaises(SystemExit) as bad_combo:
            cli.run(['tasks', 'wake', '--at', '2026-11-14T09:00:00+08:00', '--repo', c.owner_repo('os')])
        self.assertEqual(bad_combo.exception.code, 2)
        send.assert_not_called()


    def test_ask_recommend_maps_one_based_cli_to_zero_based_owner_request(self):
        import om_owner_request_cli as requests
        for index in (1, 2):
            with self.subTest(index=index), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch.object(requests, 'exchange', return_value={'ok': True}) as exchange, \
                    patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(cli.run(['tasks', 'ask', 'fixture', 'Which fixture?', '--option', 'Local',
                    '--option', 'Staging', '--recommend', str(index), '--json']), 0)
                self.assertEqual(exchange.call_args.args[1]['recommend'], index - 1)
                self.assertEqual(exchange.call_args.args[1]['options'], ['Local', 'Staging'])
        self.assertIn('one-based', cli.render_help(['tasks', 'ask'], DEV).lower())

    def test_ask_recommend_invalid_or_missing_options_never_reaches_socket(self):
        import om_owner_request_cli as requests
        cases = [(['--option', 'Local'], value) for value in ('0', '-1', '2', 'true', '1.0', '')]
        cases.append(([], '1'))
        for options, value in cases:
            with self.subTest(options=options, value=value), \
                    patch.object(requests, 'exchange') as exchange, patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as failure:
                    requests.main(['ask', 'fixture', 'Which?', *options, '--recommend', value])
                self.assertEqual(failure.exception.code, 2)
                exchange.assert_not_called()

    def test_ask_decision_checks_labels_recommendation_and_rendered_length(self):
        import om_owner_request_cli as requests

        short = ['--decision-option', 'Recommended', 'Keep the current route',
                 '--decision-option', 'Risky', 'Switch now']
        for options in (short, short + ['--recommend', '2'], short + ['--recommend', '2', '--readback'],
                        ['--decision-option', '', 'Keep', *short[3:], '--recommend', '1'],
                        [*short[:3], '--decision-option', 'Slower', ' Wait ', '--recommend', '1'],
                        [*short[:3], '--decision-option', 'Risky', 'x' * 29, '--recommend', '1']):
            with self.subTest(options=options), patch.object(requests, 'exchange') as exchange, \
                    patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as failure:
                    requests.main(['ask', 'fixture', 'Which route should we use?', *options])
                self.assertEqual(failure.exception.code, 2)
                exchange.assert_not_called()
        exact = 'I authorize Codex to review the exact candidate while Gemini is unavailable.'
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch.object(requests, 'exchange', return_value={'ok': True}) as exchange, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(cli.run(['tasks', 'ask', 'fixture', 'Which route should we use?',
                '--decision-option', 'Recommended', exact, '--decision-option', 'Safest', 'Wait',
                '--exact-first', '--recommend', '1', '--json']), 0)
        req = exchange.call_args.args[1]
        self.assertEqual((req['options'], req['option_labels'], req['recommend'], req['exact_first']),
                         ([exact, 'Wait'], ['Recommended', 'Safest'], 0, True))
        with patch.object(requests, 'exchange', return_value={'ok': True}) as exchange, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(requests.main(['ask', 'fixture', 'Which route should we use?',
                '--decision-option', 'Safest', 'Wait', *short[3:], '--recommend', '1', '--json']), 0)
        req = exchange.call_args.args[1]
        self.assertEqual((req['option_labels'], req['recommend']), (['Safest', 'Risky'], 0))

    def test_ask_refuses_a_single_option_before_reaching_the_socket(self):
        import om_owner_request_cli as requests
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch.object(requests, 'exchange', return_value={'ok': True}) as exchange, \
                patch('sys.stdout', new_callable=io.StringIO), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as failure:
                cli.run(['tasks', 'ask', 'fixture', 'Merge PR 42?', '--option', 'Hold the merge', '--json'])
            self.assertEqual(failure.exception.code, 2)
            self.assertIn('Add the other choice.', err.getvalue())
            exchange.assert_not_called()

    def test_ask_without_options_never_reaches_the_socket(self):
        import om_owner_request_cli as requests
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch.object(requests, 'exchange', return_value={'ok': True}) as exchange, \
                patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as failure:
                cli.run(['tasks', 'ask', 'fixture', 'Approve this change?', '--json'])
            self.assertEqual(failure.exception.code, 2)
            exchange.assert_not_called()

    def test_ask_placeholder_with_options_never_reaches_the_socket(self):
        import om_owner_request_cli as requests
        for question in ('', ' \t\n', ' QUESTION ', 'REFERENCE', 'Todo', 'tbd', '123456789', ' [Reference] '):
            with self.subTest(question=question), patch.object(requests, 'exchange') as exchange, \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit) as failure:
                    requests.main(['ask', 'fixture', question, '--option', 'Local', '--option', 'Staging'])
                self.assertEqual(failure.exception.code, 2)
                self.assertIn('specific question of at least 10 characters', err.getvalue())
                exchange.assert_not_called()

    def test_ask_check_reports_all_draft_fixes_without_sending(self):
        import om_owner_request_cli as requests

        choices = ['--option', 'Local (Recommended)', '--option', 'Try #43', '--recommend', '1']
        draft = '<b>' + 'W' * 30 + '</b>\nCheck #42 with the CE lead.'
        for flags in (['--json'], []):
            with self.subTest(flags=flags), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': '', 'ORCA_PANE_KEY': ''}), \
                    patch.object(requests, 'exchange') as exchange, \
                    patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(cli.run(['tasks', 'ask', 'draft', draft, '--html', '--check', *choices, *flags]), 1)
                if flags:
                    reply = json.loads(out.getvalue())
                    self.assertFalse(reply['ok'])
                    self.assertTrue(reply['checked'])
                    fixes = '\n'.join(reply['fixes'])
                else:
                    fixes = err.getvalue()
                for fix in ('too wide', 'short name', 'Use OS lead.', 'Option 1', 'Option 2', 'Recommended mark'):
                    self.assertIn(fix, fixes)
                exchange.assert_not_called()

        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': '', 'ORCA_PANE_KEY': ''}), \
                patch.object(requests, 'exchange') as exchange, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(cli.run(['tasks', 'ask', 'draft', '**Target**\n\n**TL;DR** Which target should we use?',
                                     '--option', 'Local', '--option', 'Staging', '--recommend', '1',
                                     '--check', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['fixes'], [])
            exchange.assert_not_called()

    def test_ask_check_says_which_answers_approve_a_route_switch(self):
        import om_owner_request_cli as requests

        route = 'antigravity/claude-opus-5-5/medium'
        move = f'<b>Route switch: issue-1284</b>\n\n<b>TL;DR:</b> switch the issue-1284 coordinator to {route}'
        for question, expected, said in (
            (move, {route: ['Approve agy-opus']}, f'{route} is approved by the answer Approve agy-opus.'),
            (move + '. Only if the tests pass.', {}, 'no answer on this card would pass'),
            ('<b>Target</b>\n\n<b>TL;DR</b> Choose a target.', None, ''),
        ):
            with self.subTest(question=question), patch.object(requests, 'exchange') as exchange, \
                    patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                requests.main(['ask', 'os/issue-1284', question, '--html', '--check', '--json',
                               '--option', 'Approve agy-opus', '--option', 'No', '--recommend', '1'])
                self.assertEqual(json.loads(out.getvalue()).get('route_switch'), expected)
                self.assertIn(said, err.getvalue())
                self.assertEqual('Route switch' in err.getvalue(), expected is not None)
                exchange.assert_not_called()

    def test_ask_check_does_not_stop_at_the_first_bad_part(self):
        import om_owner_request_cli as requests

        with patch.object(requests, 'exchange') as exchange, patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(requests.main([
                'ask', 'draft', '<b>Target</b>\n\n<b>TL;DR</b> Choose a target.', '--html', '--check', '--json',
                '--option', 'Local', '--option', 'Staging', '--recommend', '1',
                '--instruction', '', '--instruction', 'Check #42 with the CE lead.',
            ]), 1)
        fixes = '\n'.join(json.loads(out.getvalue())['fixes'])
        self.assertIn('Part 1: Each instruction text', fixes)
        self.assertIn('Part 2: Give every issue number a short name', fixes)
        self.assertIn('Part 2: Use OS lead.', fixes)
        exchange.assert_not_called()

    def test_ask_command_registry_example_is_read_only(self):
        import shlex
        import om_owner_request_cli as requests
        spec = registry.by_path(('tasks', 'ask'))
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch.object(requests, 'exchange', return_value={'ok': True}) as exchange, \
                patch('sys.stdout', new_callable=io.StringIO):
            for example in registry.examples_for(spec):
                self.assertEqual(cli.run(shlex.split(example)[1:]), 0)
            exchange.assert_not_called()

    def test_needs_you_prints_asking_agent_recommendation(self):
        import om_owner_request_cli as requests
        row = {'task': 'fixture', 'project': 'fixture', 'state': 'open', 'kind': 'question',
               'card_status': 'sent', 'question': 'Which?', 'id': 'oq-fixture',
               'recommendation': 'Asking agent recommends: Local'}
        with patch.object(requests, 'exchange', return_value={'ok': True, 'requests': [row]}), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(requests.main(['needs-you']), 0)
        self.assertIn('Asking agent recommends: Local', out.getvalue())

    def test_tasks_status_reads_the_generated_view_from_the_owner_request_socket(self):
        """The Director's fresh start reads the cached OS status view without sudo: the same `work.status` read /om uses."""
        import om_owner_request_cli as requests
        from om_owner_requests import SOCKET
        status = f"OS status — fixture\nNeeds {c._DEPLOY['owner_name']}:"
        with patch.object(cli, 'detect_role', return_value=DEV), \
                patch.object(requests, 'exchange', return_value={'ok': True, 'text': status}) as exchange, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(cli.run(['tasks', 'status']), 0)
        self.assertEqual(exchange.call_args.args[:2], (SOCKET, {'v': 1, 'op': 'work.status'}))
        self.assertEqual(out.getvalue(), status + '\n')
        refused = {'ok': False, 'error': 'refused', 'message': 'Use the authenticated owner-request endpoint.'}
        with patch.object(requests, 'exchange', return_value=refused), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(requests.main(['status']), 3)
            self.assertEqual(requests.main(['status', '--json']), 3)
        self.assertEqual(json.loads(out.getvalue()), refused)
        self.assertIn('authenticated owner-request endpoint', err.getvalue())
        self.assertFalse(registry.by_path(('tasks', 'status')).mutating)

    def test_removed_quota_commands_fail_as_unknown_commands(self):
        # #403: `tasks quota simulate|conserve|return` is removed with the lead quota fallback. Through the real front
        # door each fails as an unknown command, exit 2: no traceback, no socket, no admission.
        import om_admin
        import om_telegram_relay
        self.assertIsNone(registry.by_path(('tasks', 'quota')))
        for argv in (['tasks', 'quota', 'simulate', 'lead', 'os', 'apply'],
                     ['tasks', 'quota', 'conserve', 'lead', 'os', '--json', 'apply'],
                     ['tasks', 'quota', 'return', 'lead', 'os', 'apply'], ['tasks', 'quota']):
            with self.subTest(argv=argv), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch('sys.stdout', new_callable=io.StringIO), \
                    patch('sys.stderr', new_callable=io.StringIO) as err, \
                    patch.object(om_telegram_relay, 'exchange') as exchange, \
                    patch.object(om_admin, 'Admin', side_effect=AssertionError('admission reached')):
                self.assertEqual(cli.run(argv), 2)
            self.assertIn('Unknown command: tasks quota', err.getvalue())
            self.assertNotIn('Traceback', err.getvalue())
            exchange.assert_not_called()

    def test_removed_lead_task_commands_fail_as_unknown_commands(self):
        # #403: `tasks lead` (start, answer, delivery) is removed with the lead task adapter. Through the real
        # front door each fails as an unknown command, exit 2, and nothing reaches the socket.
        import om_telegram_relay
        self.assertIsNone(registry.by_path(('tasks', 'lead')))
        for argv in (['tasks', 'lead', 'start', '--json'], ['tasks', 'lead', 'answer', '--json'],
                     ['tasks', 'lead', 'delivery', '--json'], ['tasks', 'lead']):
            with self.subTest(argv=argv), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch('sys.stdin', io.StringIO('{}')), patch('sys.stdout', new_callable=io.StringIO), \
                    patch('sys.stderr', new_callable=io.StringIO) as err, \
                    patch.object(om_telegram_relay, 'exchange') as exchange:
                self.assertEqual(cli.run(argv), 2)
            self.assertIn('Unknown command: tasks lead', err.getvalue())
            self.assertNotIn('Traceback', err.getvalue())
            exchange.assert_not_called()

    def test_auth_help_keeps_usage_interrupt_and_plan_exit_contracts(self):
        for verb in ('check', 'heal'):
            with self.subTest(verb=verb):
                text = ' '.join(cli.render_help(['auth', verb], DEV).split())
                self.assertIn('2: usage or operation error', text)
                self.assertIn('130: interrupted', text)
                self.assertIn('3:', text)
        text = ' '.join(cli.render_help(['auth', 'heal'], DEV).split())
        self.assertIn('plan returns 1', text)
        self.assertIn('anything is planned', text)
        self.assertIn('required provider is unhealthy', text)
        self.assertNotIn('Live', registry.by_path(('auth', 'check')).summary)

    def test_auth_help_describes_local_status_and_unsuccessful_apply_exit(self):
        check = cli.render_help(['auth', 'check'], DEV, as_json=True)
        self.assertIn('Codex and Claude', check)
        self.assertIn('local credential state without a provider round trip', check)
        heal = cli.render_help(['auth', 'heal'], DEV, as_json=True)
        for outcome in ('failed', 'cancelled', 'still-unhealthy'):
            self.assertIn(outcome, heal)
        self.assertIn('concurrent apply runs', heal)
    def test_auth_check_and_heal_dispatch_json_and_refused_exit_three(self):
        import om_auth_registry as auth
        import om_auth_heal as heal
        check = {'schema': auth.CHECK_SCHEMA, 'providers': [], 'summary': auth.summary([])}
        with patch.object(cli, 'detect_role', return_value=DEV), patch.object(auth, 'check', return_value=check), \
             patch.object(heal, 'repair_provider', side_effect=AssertionError('read-only plan')), \
             patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(cli.run(['auth', 'check', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['data']['schema'], auth.CHECK_SCHEMA)
            out.seek(0); out.truncate()
            self.assertEqual(cli.run(['auth', 'heal', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['data']['schema'], auth.HEAL_SCHEMA)
        with patch.object(cli, 'detect_role', return_value=DEV), \
             patch.object(heal, 'require_owner_terminal', side_effect=model.Refused('owner shell required')), \
             patch.object(auth, 'check', side_effect=AssertionError('refusal must precede probe')), \
             patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cli.run(['auth', 'heal', 'apply']), 3)
            self.assertIn('owner shell required', err.getvalue())

    def test_help_metadata_covers_every_command_and_known_option(self):
        self.assertEqual(set(registry.HELP_OPTIONS), {s.path for s in registry.REGISTRY})
        for path, options in registry.HELP_OPTIONS.items():
            for option in options:
                with self.subTest(path=path, option=option):
                    self.assertIn(option, registry.OPTION_HELP)

    def test_value_taking_option_plumbing_includes_branch_and_prefix(self):
        self.assertTrue(registry.option_takes_value('--branch'))
        self.assertTrue(registry.option_takes_value('--branch-prefix'))
        self.assertTrue(registry.option_takes_value('--profile'))
        self.assertFalse(registry.option_takes_value('--apply'))
        self.assertEqual(registry.positional_words(
            ['demo', 'task', '--branch', 'feature/topic', 'main']),
            ['demo', 'task', 'main'])
        self.assertEqual(registry.positional_words(
            ['demo', 'task', '--branch-prefix', 'apply', 'main']),
            ['demo', 'task', 'main'])

    def test_task_add_help_describes_only_the_new_add_option(self):
        add = registry.by_path(('tasks', 'add'))
        self.assertIn('--branch-prefix <prefix>', registry.HELP_OPTIONS[add.path])
        self.assertIn('om/internet-circle', cli.leaf_help(add))
        self.assertIn('--branch-prefix', cli.leaf_help(add))
        for path in (('tasks', 'list'), ('tasks', 'remove')):
            self.assertNotIn('--branch-prefix <prefix>', registry.HELP_OPTIONS[path])

    def test_action_metadata_covers_every_declared_action(self):
        for path, actions in registry.ACTION_HELP.items():
            spec = registry.by_path(path)
            arg = next(a for a in spec.args if a.label == 'ACTION')
            self.assertEqual(set(actions), set(arg.choices), spec.name)

    def test_every_public_command_has_an_example(self):
        for spec in registry.REGISTRY:
            if not spec.internal:
                with self.subTest(spec.name):
                    self.assertTrue(registry.examples_for(spec))

    def test_orca_maintenance_is_discoverable_in_group_leaf_json_and_completion(self):
        command = 'sudo omctl host update apply --orca'
        self.assertIn(command, cli.render_help(['host', 'update'], DEV))
        self.assertIn(command, cli.render_help(['host', 'update', 'apply'], DEV))
        self.assertIn(command, cli.render_help(['host', 'update'], DEV, as_json=True))
        self.assertIn(command, cli.render_help(['host', 'update', 'apply'], DEV, as_json=True))
        self.assertIn('--orca', completion.complete(['host', 'update', 'apply', '--'], DEV))
        description = registry.option_description(('host', 'update', 'plan'), '--orca')
        self.assertIn('changes nothing', description)
        self.assertIn('does not end sessions', description)

    def test_workflow_examples_resolve_to_registered_commands_and_supported_options(self):
        import shlex
        for role in registry.ROLES:
            for group in registry.groups(role):
                for workflow in registry.workflows_for(group, role):
                    words = shlex.split(workflow['command'])
                    if words[0] == 'sudo':
                        words.pop(0)
                    self.assertEqual(words.pop(0), 'omctl')
                    spec = next(s for s in registry.REGISTRY if words[:len(s.path)] == list(s.path))
                    self.assertIn(role, spec.roles)
                    allowed = {o.split()[0] for o in registry.HELP_OPTIONS[spec.path]}
                    for word in words[len(spec.path):]:
                        if word.startswith('--'):
                            self.assertIn(word, allowed, workflow['command'])

    def test_all_argparse_options_are_documented_or_explicitly_internal(self):
        # The public registry may intentionally narrow a delegate's shared parser.
        # Every delegate flag still needs a documented meaning somewhere.
        known = {opt.split()[0] for opt in registry.OPTION_HELP}
        lib = ROOT / 'kit/lib'
        for path in (*lib.glob('om_*.py'), *(lib / 'om_work').glob('*.py')):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument':
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith('--'):
                            self.assertIn(arg.value, known, str(path) + ': ' + arg.value)

    def test_paths_are_unique(self):
        paths = [s.path for s in registry.REGISTRY]
        self.assertEqual(len(paths), len(set(paths)))

    def test_every_spec_has_an_implementation(self):
        for spec in registry.REGISTRY:
            with self.subTest(spec.name):
                self.assertTrue(spec.handler or spec.delegate,
                                spec.name + ' reaches no implementation')

    def test_handlers_import_and_expose_their_function(self):
        for spec in registry.REGISTRY:
            if not spec.handler:
                continue
            with self.subTest(spec.name):
                name, _, function = spec.handler.partition(':')
                self.assertTrue(hasattr(importlib.import_module(name), function))

    def test_module_delegates_expose_main(self):
        for spec in registry.REGISTRY:
            if spec.delegate:
                with self.subTest(spec.name):
                    self.assertTrue(hasattr(importlib.import_module(spec.delegate.target), 'main'))

    def test_password_manager_and_browser_commands_are_left_to_print_their_own_plan(self):
        """The CLI hands these commands to their module even without apply, so the module's own plan (which
        names the exact change and changes nothing) is shown instead of the generic gate text. That the modules
        change nothing without apply is proven where they live: test_pm_cli.py (set, remove and account read
        nothing; password, default, note, import, sync, restore and adopt plans write nothing), test_password_manager.py
        (password-manager) and the host browser tests (test_browser_host.py, test_browser_commands.py)."""
        from omctl import cli
        for path in (('secrets', 'set'), ('secrets', 'remove'), ('secrets', 'account'), ('secrets', 'password-manager'),
                     ('secrets', 'password'), ('secrets', 'default'), ('secrets', 'note'), ('secrets', 'import'),
                     ('secrets', 'sync'), ('secrets', 'restore'), ('secrets', 'adopt'), ('host', 'browser')):
            with self.subTest(path):
                self.assertIn(path, {spec.path for spec in registry.REGISTRY})
                self.assertIn(path, cli._SAFE_PLANNERS)

    def test_password_manager_value_options_never_hide_the_gate(self):
        """An option value is skipped when the gate is looked for, so `--wait 0 apply` applies and `--entry apply`
        is a value, never the gate (PES #149)."""
        for option in ('--entry', '--field', '--successor', '--wait', '--site', '--sha256', '--limit'):
            self.assertTrue(registry.option_takes_value(option), option)
        default = registry.by_path(('secrets', 'default'))
        self.assertEqual(registry.split_gate(default, ['password-manager', 'X', 'e0000000000000001', '--wait', '0',
                                                       'apply']),
                         (['password-manager', 'X', 'e0000000000000001', '--wait', '0'], True))
        get = registry.by_path(('secrets', 'get'))
        self.assertEqual(registry.split_gate(get, ['password-manager', 'X_PASSWORD', '--entry', 'apply'])[1], False)
        sync = registry.by_path(('secrets', 'sync'))
        self.assertEqual(registry.split_gate(sync, ['on', 'password-manager', 'github.com', 'vercel', 'apply']),
                         (['on', 'password-manager', 'github.com', 'vercel'], True))
        proposal = registry.by_path(('secrets', 'proposal'))
        self.assertFalse(registry.operation(proposal, ['wait', 'password-manager', 'p0'])['mutates'])
        for path in (('secrets', 'password'), ('secrets', 'sync')):
            spec = registry.by_path(path)
            for action in next(a for a in spec.args if a.label == 'ACTION').choices:
                self.assertTrue(registry.operation(spec, [action])['gated'], (path, action))

    def test_registry_has_no_compatibility_metadata(self):
        self.assertFalse(hasattr(registry.CommandSpec, 'legacy'))
        self.assertFalse(hasattr(registry.CommandSpec, 'compat_form'))
        self.assertFalse(hasattr(registry, 'legacy_map'))
        self.assertFalse(hasattr(registry, 'translate_compat'))

    def test_roles_are_known(self):
        for spec in registry.REGISTRY:
            with self.subTest(spec.name):
                self.assertTrue(spec.roles)
                self.assertFalse(set(spec.roles) - set(registry.ROLES))

    def test_declared_confirmations_exist_in_the_implementation(self):
        """The phrase lives at the mutation site. The registry only describes it,
        so a phrase named here must actually be asked for down there."""
        for spec in registry.REGISTRY:
            if not spec.confirm or not spec.delegate:
                continue
            path = ROOT / 'kit/lib' / (spec.delegate.target + '.py')
            with self.subTest(spec.name):
                self.assertIn(spec.confirm, path.read_text(),
                              spec.name + ' claims a ' + spec.confirm + ' gate its code lacks')

    def test_every_leaf_has_a_summary(self):
        for spec in registry.REGISTRY:
            with self.subTest(spec.name):
                self.assertTrue(spec.summary.strip())


class ResolutionTests(unittest.TestCase):
    def test_retired_command_names_are_unknown(self):
        """The old names are gone, not hidden: each is a usage error."""
        for old in (['status', '--json'], ['workspaces', 'add', 'demo', 'apply'], ['update', 'apply'],
                    ['system', 'orca', 'status'], ['network', 'access', 'dev'], ['deploy', 'apply', 'm.yaml'],
                    ['worktrees', 'list'], ['doctor']):
            with self.subTest(old=old), self.assertRaises(Usage):
                cli.resolve(old, DEV)

    def test_nested_host_update_is_in_machine_readable_catalog(self):
        data = json.loads(cli.render_help([], DEV, as_json=True))
        paths = {tuple(c['path']) for c in data['groups']['host']['commands']}
        self.assertIn(('host', 'update', 'apply'), paths)


    def test_resolves_a_leaf(self):
        spec, rest = cli.resolve(['agents', 'run', PROJECTS[0], 'codex'], DEV)
        self.assertEqual(spec.path, ('agents', 'run'))
        self.assertEqual(rest, [PROJECTS[0], 'codex'])

    def test_typo_suggests_the_command(self):
        with self.assertRaises(Usage) as e:
            cli.resolve(['taks', 'list'], DEV)
        self.assertIn('Unknown command: taks', str(e.exception))
        self.assertIn('omctl tasks list', e.exception.guidance)

    def test_unknown_command_suggestion_never_copies_rejected_flags(self):
        with self.assertRaises(Usage) as e:
            cli.resolve(['netw', '--report', '--json'], DEV)
        self.assertIn('omctl help net', e.exception.guidance)
        self.assertNotIn('--report', e.exception.guidance)

    def test_top_level_unknown_option_is_not_an_incomplete_command(self):
        with self.assertRaises(Usage) as e:
            cli.resolve(['--compat', 'om-agent'], DEV)
        self.assertEqual(str(e.exception), 'Unknown option: --compat')
        self.assertIn('omctl --help', e.exception.guidance)

    def test_group_without_a_subcommand_lists_them(self):
        with self.assertRaises(Usage) as e:
            cli.resolve(['agents'], DEV)
        self.assertIn('Incomplete command', str(e.exception))
        for verb in ('run', 'stop'):
            self.assertIn(verb, e.exception.guidance)


class GuidanceTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(live, 'values', side_effect=fake_live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_arguments_name_and_explain_each_one(self):
        spec, rest = cli.resolve(['agents', 'run'], DEV)
        with self.assertRaises(Usage) as e:
            cli.check_arguments(spec, rest)
        message, guidance = str(e.exception), e.exception.guidance
        self.assertIn('needs PROJECT AGENT_TOOL', message)
        self.assertIn('PROJECT', guidance)
        self.assertIn('AGENT_TOOL', guidance)
        self.assertIn('~/dev/<project>', guidance)
        self.assertIn(PROJECTS[0], guidance)          # live values
        self.assertIn('claude, codex, junie, agy, bash', guidance)
        self.assertIn(f'omctl agents run {c.DOMAIN} codex', guidance)
        self.assertIn('omctl help agents run', guidance)

    def test_unknown_project_suggests_the_near_match(self):
        spec, rest = cli.resolve(['agents', 'run', 'om-intker', 'codex'], DEV)
        with self.assertRaises(Usage) as e:
            cli.check_arguments(spec, rest)
        self.assertIn('Unknown project: om-intker', str(e.exception))
        self.assertIn('demo-intake', e.exception.guidance)

    def test_unknown_tool_suggests_the_near_match(self):
        spec, rest = cli.resolve(['agents', 'run', PROJECTS[0], 'codez'], DEV)
        with self.assertRaises(Usage) as e:
            cli.check_arguments(spec, rest)
        self.assertIn('Unknown agent tool: codez', str(e.exception))
        self.assertIn('codex', e.exception.guidance)

    def test_unreadable_registry_never_turns_help_into_a_refusal(self):
        """Suggestions are a convenience. With no live values the command must
        reach the implementation, which does the real validation."""
        with patch.object(live, 'values', return_value=()):
            spec, rest = cli.resolve(['agents', 'run', 'whatever', 'codex'], DEV)
            cli.check_arguments(spec, rest)

    def test_optional_and_repeating_arguments_are_not_required(self):
        spec, rest = cli.resolve(['agents', 'run', PROJECTS[0], 'bash'], DEV)
        cli.check_arguments(spec, rest)
        spec, rest = cli.resolve(['tasks', 'add', PROJECTS[0], 'OM-1'], DEV)
        cli.check_arguments(spec, rest)

    def test_help_flag_after_a_repeating_argument_belongs_to_the_tool(self):
        spec = registry.by_path(('agents', 'run'))
        self.assertFalse(cli.wants_help(spec, [PROJECTS[0], 'bash', '--help']))
        self.assertTrue(cli.wants_help(spec, ['--help']))


class HelpTests(unittest.TestCase):
    def setUp(self):
        # Help shows live suggestions (projects, worktrees, agent units, previews) read once per process: fake them all.
        self.enterContext(patch.object(live, 'values', side_effect=fake_live))

    def test_every_leaf_renders(self):
        for spec in registry.REGISTRY:
            with self.subTest(spec.name):
                text = cli.leaf_help(spec)
                self.assertIn(spec.name, text)
                self.assertIn(spec.summary, text)

    def test_help_reaches_every_command_from_every_role(self):
        for spec in registry.REGISTRY:
            for role in registry.ROLES:
                with self.subTest(spec.name, role=role):
                    self.assertIn(spec.name, cli.render_help(list(spec.path), role))


    def test_a_group_shows_what_the_other_appliance_has(self):
        self.assertNotIn('On other appliances:', cli.render_help(['tasks'], DEV))

    def test_every_group_renders(self):
        for role in registry.ROLES:
            for group in registry.groups(role):
                with self.subTest(role=role, group=group):
                    self.assertTrue(cli.render_help([group], role).strip())

    def test_help_paths_reach_the_leaf(self):
        self.assertIn('AGENT_TOOL', cli.render_help(['agents', 'run'], DEV))
        self.assertIn('Commands:', cli.render_help(['agents'], DEV))
        self.assertIn('Groups:', cli.render_help([], DEV))

    def test_dev_console_line_is_absent_on_edge(self):
        self.assertNotIn('open the console', cli.top_help(DEV))

    def test_leaf_help_states_safety(self):
        text = ' '.join(cli.leaf_help(registry.by_path(('host', 'orca'))).split())
        self.assertIn('DRAINED', text)
        self.assertIn('END live Orca', text)
        self.assertIn('Desktop pairing is read-only', text)

    def test_default_change_help_limits_chat_to_proposal_details(self):
        for verb in ('set', 'default', 'password'):
            with self.subTest(verb=verb):
                guidance = ' '.join(cli.render_help(['secrets', verb], DEV).split())
                for phrase in ('Keep both passwords out of agent chat',
                               'Report the account, proposal ID and actual confirmation channels',
                               'Passwords page', 'Telegram message when delivered',
                               'Only the owner\'s confirmation applies the change'):
                    self.assertIn(phrase, guidance)
                self.assertNotIn('To show the owner the values', guidance)

    def test_role_help_explains_retirement_and_reconcile_compatibility(self):
        for role in ('director', 'lead'):
            with self.subTest(role=role):
                help_data = json.loads(cli.render_help(['tasks', 'roles', role], DEV, as_json=True))
                actions = {operation['when']['ACTION']: operation for operation in help_data['operations']}
                self.assertIn('request its closure before marking the role retired', actions['retire']['effect'])
                self.assertIn('without launching', actions['reconcile']['effect'])
                options = {option['name']: option['description'] for option in actions['reconcile']['options']}
                self.assertIn('ignored by the role CLI', options['--client-ref <ref>'])


    def test_native_mobile_pair_help_keeps_desktop_and_legacy_operations(self):
        data = cli.help_data(('host', 'orca'), registry.by_path(('host', 'orca')), DEV)
        operations = data['operations']
        native = next(v for v in operations if v['when'].get('--mobile') == 'present')
        self.assertTrue(native['mutates'])
        self.assertFalse(native['requires_apply'])
        self.assertFalse(native['supports_json'])
        self.assertIn('10 minutes', native['notes'])
        self.assertTrue(any(v['when'] == {'ACTION': 'pair', 'TARGET': 'mobile'}
                            and v['requires_apply'] for v in operations))
        self.assertTrue(any(v['when'] == {'ACTION': 'pair-complete'}
                            and v['requires_apply'] for v in operations))

    def test_short_and_json_help_cover_both_roles(self):
        root = json.loads(cli.render_help([], DEV, as_json=True))
        self.assertEqual(root['schema_version'], 1)
        self.assertEqual(root['kind'], 'catalog')
        leaf = json.loads(cli.render_help(['link', 'dns'], DEV, as_json=True))
        variants = {v['when']['ACTION']: v for v in leaf['operations']}
        self.assertTrue(variants['check']['supports_json'])
        self.assertFalse(variants['check']['mutates'])
        self.assertTrue(variants['fix-dns']['requires_apply'])
        self.assertFalse(variants['fix-dns']['supports_json'])
        self.assertIn('[apply]', cli.render_help(['tasks', 'add'], DEV, short=True))
        self.assertNotIn('Arguments:', cli.render_help(['tasks', 'add'], DEV, short=True))
        providers = json.loads(cli.render_help(['auth', 'login'], DEV, as_json=True))
        by_provider = {v['when']['PROVIDER']: v for v in providers['operations']}
        self.assertIn('--org-id <id>', [o['name'] for o in by_provider['neon-context']['options']])
        self.assertNotIn('--org-id <id>', [o['name'] for o in by_provider['github']['options']])

    def test_unknown_help_path_is_an_error_not_parent_help(self):
        for tokens, expected in ((['jobs'], "unknown group 'jobs'"),
                                 (['tasks', 'create'], "unknown command 'create'")):
            with self.subTest(tokens=tokens), self.assertRaises(Usage) as e:
                cli.render_help(tokens, DEV)
            self.assertIn(expected, str(e.exception))
            self.assertIn('Do not guess command names', e.exception.guidance)
        with patch.object(cli, 'detect_role', return_value=DEV), \
             patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cli.run(['jobs', '--help']), 2)
        self.assertIn("unknown group 'jobs'", err.getvalue())

    def test_internal_helper_help_does_not_claim_an_apply_gate(self):
        # Help wraps to the terminal, so a phrase may span a line break.
        page = ' '.join(cli.render_help(['preview', 'local'], DEV).split())
        self.assertIn('Internal helper; executes directly.', page)
        self.assertNotIn('Plan, then apply.', page)
        self.assertIn('changes state directly', cli.render_help(
            ['preview', 'local'], DEV, short=True))

    def test_root_short_alias_and_unknown_command_guidance(self):
        with patch.object(cli, 'detect_role', return_value=DEV), \
             patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(cli.run(['--short']), 0)
        self.assertIn('Discover: omctl help', out.getvalue())
        with patch.object(cli, 'detect_role', return_value=DEV), \
             patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cli.run(['jobs']), 2)
        self.assertIn('Available groups:', err.getvalue())
        self.assertIn('Do not guess command names.', err.getvalue())


class PublicApplyContractTests(unittest.TestCase):
    def test_lead_resume_and_switch_refuse_other_providers_with_one_message(self):
        for verb in ('resume', 'switch'):
            for agent in ('codex', 'antigravity'):
                for gate in ([], ['apply']):
                    words = ['tasks', 'roles', 'lead', 'os', verb, '--agent=' + agent, *gate]
                    with (self.subTest(argv=words), patch.object(cli, 'detect_role', return_value=DEV),
                          patch.object(live, 'values', side_effect=fake_live),
                          patch('om_roles_thin.lifecycle') as lifecycle,
                          patch('sys.stdout', new_callable=io.StringIO) as out,
                          patch('sys.stderr', new_callable=io.StringIO) as errors):
                        self.assertEqual(cli.run(words), 1)
                    self.assertEqual(out.getvalue(), '')
                    self.assertEqual(errors.getvalue().splitlines(),
                                     ['Repository leads use Claude. Choose a Claude model and effort.'])
                    lifecycle.assert_not_called()

    def test_unexpected_positionals_refuse_before_generic_plan_or_runtime_dispatch(self):
        # #403: re-seated from the removed `tasks quota` commands onto `tasks roles lead`, the same PROJECT shape.
        cases = [(['tasks', 'roles', 'lead', 'os', verb], tail)
                 for verb in ('park', 'resume', 'retire')
                 for tail in (['junk'], ['apply', 'junk'], ['apply', '│'], ['apply', 'junk', '--json'])]
        # A lead status takes no objective: it is one argument too many.
        cases += [(['tasks', 'roles', 'lead', 'os', 'status'], ['objective', 'apply']),
                  (['preview', 'down', 'fixture'], ['apply', 'junk']),
                  (['tasks', 'add', 'os', 'task', 'main'], ['apply', 'junk'])]
        for head, tail in cases:
            with self.subTest(argv=head + tail), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch.object(live, 'values', side_effect=fake_live), \
                    patch.object(cli, 'dispatch') as dispatched, \
                    patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch('sys.stderr', new_callable=io.StringIO) as errors:
                self.assertEqual(cli.run(head + tail), 2)
                self.assertIn('Unexpected trailing arguments:', errors.getvalue())
                self.assertNotIn('PLAN ONLY:', out.getvalue())
                dispatched.assert_not_called()

    def test_positional_bound_keeps_option_values_gates_actions_and_passthrough(self):
        cases = [(['tasks', 'roles', 'lead', 'os', verb, '--json', 'apply'])
                 for verb in ('park', 'resume', 'retire')]
        cases += [['tasks', 'add', 'os', 'task', '--branch', 'apply', 'apply'],
                  ['link', 'access', 'dev', 'apply'],
                  ['agents', 'run', 'apply', 'os', 'bash', 'arbitrary', 'apply', '--help'],
                  ['host', 'hermes', 'chat', '--', 'arbitrary', 'apply']]
        for words in cases:
            with self.subTest(argv=words), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch.object(live, 'values', side_effect=fake_live), \
                    patch.object(cli, 'dispatch', return_value=0), \
                    patch('sys.stdout', new_callable=io.StringIO), \
                    patch('sys.stderr', new_callable=io.StringIO) as errors:
                self.assertEqual(cli.run(words), 0, errors.getvalue())

    def test_full_entrypoint_validates_agent_arguments_after_the_gate(self):
        with patch.object(cli, 'detect_role', return_value=DEV), \
             patch.object(live, 'values', side_effect=fake_live), \
             patch.object(cli, 'dispatch', return_value=0) as dispatched, \
             patch('sys.stdout', new_callable=io.StringIO), \
             patch('sys.stderr', new_callable=io.StringIO) as errors:
            self.assertEqual(cli.run(['agents', 'run', 'apply', PROJECTS[0], 'bash', '--help']), 0,
                             errors.getvalue())
        self.assertEqual(dispatched.call_args.args[1], [PROJECTS[0], 'bash', '--help'])

    def test_gate_does_not_fill_in_a_missing_required_argument(self):
        with patch.object(cli, 'detect_role', return_value=DEV), \
             patch.object(live, 'values', side_effect=fake_live), \
             patch.object(cli, 'dispatch') as dispatched, \
             patch('sys.stderr', new_callable=io.StringIO) as errors:
            self.assertEqual(cli.run(['tasks', 'add', PROJECTS[0], 'apply']), 2)
        self.assertIn('needs PROJECT TASK', errors.getvalue())
        dispatched.assert_not_called()

    def invocation(self):
        return model.Invocation(role=DEV)

    def test_immediate_actions_only_preview_without_apply(self):
        cases = [(('preview', 'down'), ['preview-1']),
                 (('agents', 'run'), ['os', 'bash']),
                 (('agents', 'test'), ['os']),
                 (('auth', 'login'), ['github']),
                 (('link', 'access'), ['dev', 'rollback']),
                 ]
        for path, rest in cases:
            with self.subTest(path=path), patch.object(cli, 'dispatch') as dispatch, \
                 patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(cli.public_dispatch(registry.by_path(path), rest,
                                                     self.invocation()), 0)
                self.assertIn('PLAN ONLY', out.getvalue())
                dispatch.assert_not_called()

    CASES = [(('agents', 'run'), ['apply', 'os', 'bash'], ['os', 'bash']),
             (('auth', 'login'), ['github', 'apply'], ['github']),
             (('auth', 'login'), ['neon-context', 'apply', '--org-id', 'org-1'], ['neon-context', '--org-id', 'org-1']),
             (('link', 'access'), ['dev', 'rollback', 'apply'], ['dev', 'rollback']),
             (('link', 'access'), ['dev', 'commit', '--nonce', 'abc', 'apply'], ['dev', 'commit', '--nonce', 'abc']),
             (('host', 'browser'), ['viewer', 'renew', '--force', 'apply'], ['viewer', 'renew', '--force', 'apply']),
             (('preview', 'down'), ['preview-1', 'apply'], ['preview-1']),
             # A module that plans for itself receives one canonical trailing word.
             (('tasks', 'add'), ['os', 'task', 'apply', '--branch', 'topic'],
              ['os', 'task', '--branch', 'topic', 'apply']),
             (('tasks', 'add'), ['os', 'task', 'apply', '--branch-prefix', 'orca'],
              ['os', 'task', '--branch-prefix', 'orca', 'apply']),
             (('host', 'orca'), ['activate', 'apply'], ['activate', 'apply'])]

    def dispatched(self, path, rest):
        with patch.object(cli, 'dispatch', return_value=0) as dispatch, \
             patch('sys.stderr', new_callable=io.StringIO) as err, \
             patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(cli.public_dispatch(registry.by_path(path), rest, self.invocation()), 0)
        return dispatch, err.getvalue()

    def test_apply_reaches_existing_implementation_with_its_expected_argv(self):
        for path, rest, forwarded in self.CASES:
            with self.subTest(path=path, rest=rest):
                dispatch, err = self.dispatched(path, rest)
                self.assertEqual(dispatch.call_args.args[1], forwarded)
                self.assertEqual(err, '', 'the word is the current spelling: no notice')

    def test_native_mobile_pair_dispatches_once_without_gate_or_output_capture(self):
        spec = registry.by_path(('host', 'orca'))
        with patch.object(cli, 'dispatch', return_value=0) as dispatch, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(cli.public_dispatch(spec, ['pair', '--mobile'], self.invocation()), 0)
        dispatch.assert_called_once_with(spec, ['pair', '--mobile'], self.invocation())
        self.assertEqual(out.getvalue(), '')
        for args, gated in ((['pair'], False), (['pair', 'desktop'], False),
                            (['pair', 'mobile'], True), (['pair-complete'], True)):
            with self.subTest(args=args):
                self.assertEqual(registry.operation(spec, args)['gated'], gated)

    def test_native_mobile_pair_public_layer_refuses_json_and_apply(self):
        for args in (['pair', '--mobile', '--json'], ['pair', '--mobile', 'apply']):
            with self.subTest(args=args), patch.object(cli, 'dispatch') as dispatch:
                with self.assertRaises(Usage):
                    cli.public_dispatch(registry.by_path(('host', 'orca')), args, self.invocation())
            dispatch.assert_not_called()

    def test_the_flag_spelling_never_applies(self):
        """--apply is not a spelling of the gate: a command given it plans or refuses, never acts."""
        for path, rest in ((('auth', 'login'), ['--apply', 'github']),
                           (('preview', 'down'), ['preview-1', '--apply'])):
            with self.subTest(path=path), patch.object(cli, 'dispatch', return_value=0) as dispatch, \
                 patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                try:
                    cli.public_dispatch(registry.by_path(path), rest, self.invocation())
                except Usage:
                    pass
                dispatch.assert_not_called()

    def test_the_viewer_options_belong_to_their_actions(self):
        for path, rest in ((('host', 'browser'), ['status', '--force']),
                           (('host', 'browser'), ['viewer', 'renew', '--controller'])):
            with self.subTest(rest=rest), patch.object(cli, 'dispatch', return_value=0) as dispatch, \
                    patch('sys.stdout', new_callable=io.StringIO), self.assertRaisesRegex(Usage, 'is not supported'):
                cli.public_dispatch(registry.by_path(path), rest, self.invocation())
            dispatch.assert_not_called()
        self.assertIn('renew', registry.by_path(('host', 'browser')).args[1].help)


    def test_the_access_rollback_timer_uses_the_word_apply(self):
        """The five-minute access rollback is the lockout safety net; the timer it arms must act."""
        src = (ROOT / 'kit/lib/om_access.py').read_text()
        self.assertIn("'link', 'access',a.role,'rollback','apply']", src)
        spec, rest = cli.resolve(['link', 'access', 'dev', 'rollback', 'apply'], DEV)
        dispatch, _ = self.dispatched(spec.path, rest)
        self.assertEqual(dispatch.call_args.args[1], ['dev', 'rollback'])

    def test_a_verb_that_is_itself_apply_acts_without_a_second_word(self):
        for path, rest in ((('link', 'access'), ['dev', 'apply']),
                           (('preview', 'apply'), ['/p/.om/deploy.yaml'])):
            with self.subTest(path=path):
                dispatch, _ = self.dispatched(path, rest)
                self.assertEqual(dispatch.call_args.args[1], rest)
        for path, rest in ((('preview', 'apply'), ['/p/.om/deploy.yaml', 'apply']),
                           (('host', 'update', 'apply'), ['apply']), (('host', 'update', 'pins'), ['apply'])):
            with self.subTest(path=path, rest=rest), self.assertRaises(Usage) as e:
                cli.public_dispatch(registry.by_path(path), rest, self.invocation())
            self.assertIn('acts by itself', str(e.exception))

    def test_the_gate_is_the_last_positional_word_and_never_an_option_value(self):
        add = registry.by_path(('tasks', 'add'))
        self.assertEqual(registry.split_gate(add, ['p', 't', 'main', 'apply']), (['p', 't', 'main'], True))
        self.assertEqual(registry.split_gate(add, ['p', 't', '--branch', 'apply']),
                         (['p', 't', '--branch', 'apply'], False), 'a branch named apply is a value')
        self.assertEqual(registry.split_gate(add, ['p', 't', '--branch-prefix', 'apply']),
                         (['p', 't', '--branch-prefix', 'apply'], False), 'a prefix named apply is a value')
        self.assertEqual(registry.split_gate(add, ['p', 't', '--branch-prefix', 'apply', 'apply']),
                         (['p', 't', '--branch-prefix', 'apply'], True))
        self.assertEqual(registry.split_gate(add, ['p', 'apply']), (['p'], True),
                         'the word always gates; the missing TASK is the parser\'s refusal')
        run_ = registry.by_path(('agents', 'run'))
        self.assertEqual(registry.split_gate(run_, ['p', 'codex', 'apply']), (['p', 'codex', 'apply'], False),
                         'after PROJECT everything belongs to the launched tool')
        access = registry.by_path(('link', 'access'))
        self.assertEqual(registry.split_gate(access, ['dev', 'apply']), (['dev', 'apply'], False))
        self.assertEqual(registry.split_gate(access, ['dev', 'apply', 'apply']), (['dev', 'apply'], True))

    def test_apply_after_an_omitted_action_is_the_gate(self):
        """`secrets backup` has one optional action, restore: apply right after it gates the backup itself."""
        backup = registry.by_path(('secrets', 'backup'))
        for rest, words, given in ((['apply'], [], True), ([], [], False), (['restore'], ['restore'], False),
                                   (['restore', 'apply'], ['restore'], True),
                                   (['restore', '--import', '/f.age', '--target', 'scratch', 'apply'],
                                    ['restore', '--import', '/f.age', '--target', 'scratch'], True)):
            with self.subTest(rest=rest):
                self.assertEqual(registry.split_gate(backup, rest), (words, given))
                self.assertTrue(registry.operation(backup, words)['gated'])
                cli.check_arguments(backup, rest)
                # The module plans for itself, so it runs either way and alone learns whether to act.
                with patch.object(cli, 'dispatch', return_value=0) as dispatch, \
                        patch('sys.stdout', new_callable=io.StringIO) as out:
                    self.assertEqual(cli.public_dispatch(backup, rest, self.invocation()), 0)
                self.assertEqual(dispatch.call_args.args[1], words + (['apply'] if given else []))
                self.assertEqual('PLAN ONLY' in out.getvalue(), not given)
        with self.assertRaisesRegex(Usage, 'Unknown action: aply'):
            cli.check_arguments(backup, ['aply'])
        with self.assertRaisesRegex(Usage, '--payload is not supported'):
            cli.public_dispatch(backup, ['--payload', 'x', 'apply'], self.invocation())
        sync = registry.by_path(('secrets', 'sync'))
        with self.assertRaisesRegex(Usage, 'Missing information'):
            cli.check_arguments(sync, ['apply'])

    def test_every_registry_example_parses_and_its_apply_is_understood(self):
        """Every example and common task the help shows gets through the argument checks and the public layer; a last
        word apply is its gate, or the action of that name."""
        import shlex
        rows = {(spec.path, example) for spec in registry.REGISTRY for role in spec.roles
                for example in registry.examples_for(spec, role)}
        rows |= {(None, workflow['command']) for role in registry.ROLES for group in registry.groups(role)
                 for workflow in registry.workflows_for(group, role)}
        with patch.object(live, 'values', return_value=()), patch.object(pathlib.Path, 'exists', return_value=True), \
                patch('sys.stdout', new_callable=io.StringIO), patch.object(cli, 'dispatch', return_value=0):
            for path, example in sorted(rows, key=str):
                with self.subTest(example):
                    words = shlex.split(example.partition(' < ')[0])   # a redirection is the shell's
                    words = words[words.index('omctl') + 1:]
                    spec = next(s for s in registry.REGISTRY if words[:len(s.path)] == list(s.path)) \
                        if path is None else registry.by_path(path)
                    rest = words[len(spec.path):]
                    try:
                        if not cli.wants_help(spec, rest):
                            cli.check_arguments(spec, rest)
                            cli.public_dispatch(spec, rest, self.invocation())
                    except Usage as e:
                        self.fail(example + ': ' + str(e))
                    if rest[-1:] == ['apply'] and spec.path not in registry.PASSTHROUGH:
                        self.assertTrue(registry.split_gate(spec, rest)[1]
                                        or registry.selected_action(spec, rest) == 'apply', example)

    def test_no_help_page_teaches_the_retired_flag(self):
        self.enterContext(patch.object(live, 'values', side_effect=fake_live))   # live suggestions, read once per process
        for spec in registry.REGISTRY:
            with self.subTest(spec.name):
                page = cli.leaf_help(spec) + ' '.join(registry.examples_for(spec)) + cli.usage_for(spec)
                self.assertNotIn('--apply', page)

    def test_read_flags_are_rejected_when_not_supported(self):
        with self.assertRaises(Usage):
            cli.public_dispatch(registry.by_path(('tasks', 'list')),
                                ['os', '--json'], self.invocation())
        for path, rest in ((('tasks', 'list'), ['os', '--branch', 'topic']),
                            (('tasks', 'remove'), ['os', 'task',
                                                      '--branch', 'topic']),
                            (('tasks', 'list'), ['os', '--branch-prefix', 'orca']),
                            (('tasks', 'remove'), ['os', 'task',
                                                      '--branch-prefix', 'orca'])):
            with self.subTest(path=path), self.assertRaises(Usage):
                cli.public_dispatch(registry.by_path(path), rest, self.invocation())
        with self.assertRaises(Usage):
            cli.public_dispatch(registry.by_path(('link', 'dns')), ['check', 'apply'], self.invocation())
        with self.assertRaises(Usage):
            cli.public_dispatch(registry.by_path(('link', 'dns')),
                                ['check', '--device', 'ens34'], self.invocation())
        with self.assertRaises(Usage):
            cli.public_dispatch(registry.by_path(('auth', 'login')),
                                ['github', '--replace'], self.invocation())

    def test_provider_selection_ignores_option_values(self):
        spec = registry.by_path(('auth', 'login'))
        op = registry.operation(spec, ['--org-id', 'github', 'neon-context'])
        self.assertEqual(op['action'], 'neon-context')
        self.assertIn('--org-id <id>', op['options'])

    def test_tool_passthrough_apply_is_not_the_gate(self):
        spec = registry.by_path(('agents', 'run'))
        for tail in ('apply', '--apply'):
            with self.subTest(tail):
                self.assertEqual(registry.split_gate(spec, ['os', 'bash', tail]),
                                 (['os', 'bash', tail], False))
        self.assertEqual(registry.split_gate(spec, ['apply', 'os', 'bash']),
                         (['os', 'bash'], True))

    def test_access_plan_and_status_do_not_create_transaction_state(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(om_access, 'STATE', pathlib.Path(tmp) / 'access-transaction'), \
             patch.object(om_access, 'require_host'):
            with patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(om_access.main(['dev', 'plan']), 0)
                self.assertEqual(om_access.main(['dev', 'status']), 0)
            self.assertFalse(om_access.STATE.exists())


class RemovedCompatibilityTests(unittest.TestCase):
    UNSUPPORTED = RETIRED_COMMANDS

    def test_obsolete_command_forms_are_usage_errors(self):
        cases = (['om-agent', 'run', 'x', 'codex'],
                 ['om-kit', 'status'],
                ['netw', '--report', '--json'],
                 ['--compat', 'om-agent', 'run', 'x', 'codex'])
        for argv in cases:
            with self.subTest(argv=argv), patch.object(cli, 'detect_role', return_value=DEV), \
                 patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(cli.run(argv), 2)
                self.assertIn('error:', err.getvalue())
        self.assertIn('Unknown option: --compat', err.getvalue())

    def test_an_older_spelling_is_answered_with_where_the_command_lives_now(self):
        # 4.1.0: a retired spelling names the current command, carries no argument into it, and still exits 2.
        for argv, now in ((['doctor', '--full'], 'omctl host check'), (['hermes', 'status'], 'omctl host hermes')):
            with self.subTest(argv=argv), patch.object(cli, 'detect_role', return_value=DEV), \
                 patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(cli.run(argv), 2)
                text = err.getvalue()
                self.assertIn('is now ' + now + '.', text)
                self.assertNotIn('Do not guess', text)
                self.assertNotIn('--full', text)
        # Review (UX m10): the command words after a retired spelling come along; arguments never do.
        with patch.object(cli, 'detect_role', return_value=DEV), patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cli.run(['update', 'plan', '--json']), 2)
        self.assertIn('Run:\n  omctl host update plan\n', err.getvalue())
        self.assertNotIn('--json', err.getvalue().split('Run:')[1])
        # Review (delta m10): an ACTION that is one of the command's choices comes along; root commands say sudo.
        for argv, now in ((['orca', 'status'], 'omctl host orca status'),
                          (['hermes', 'restart', 'apply'], 'omctl host hermes restart'),
                          (['update', 'apply'], 'sudo omctl host update apply'),
                          (['orca', 'bogus'], 'omctl help host orca')):
            with self.subTest(argv=argv), patch.object(cli, 'detect_role', return_value=DEV), \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                cli.run(argv)
                self.assertIn('Run:\n  ' + now + '\n', err.getvalue())
        with patch.object(cli, 'detect_role', return_value=DEV), patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cli.run(['host', 'admin', 'approve']), 2)
        self.assertIn('no approvals', err.getvalue())
        self.assertIn('omctl host admin ops', err.getvalue())
        self.assertNotIn('probe', err.getvalue(), 'never a look-alike suggestion')
        for old, now in registry.RETIRED.items():
            self.assertTrue(registry.by_path(now) or registry.children(now, DEV), now)
            self.assertFalse(registry.by_path(old) or registry.children(old, DEV), old)

    def test_obsolete_update_flags_are_refused_not_rewritten(self):
        spec = registry.by_path(('host', 'update', 'apply'))
        for flag in ('--apply', '--packages'):
            with self.subTest(flag=flag):
                with self.assertRaises(Usage):
                    cli.public_dispatch(spec, [flag], model.Invocation(role=DEV))

    def test_only_om_is_an_active_alias(self):
        self.assertEqual(om_install.ALIASES, ('omctl',))
        for name in om_install.ALIASES:
            self.assertTrue((ROOT / 'kit/bin' / name).is_file(), name + ' must ship in kit/bin')
        for name in self.UNSUPPORTED:
            with self.subTest(name=name):
                self.assertFalse((ROOT / 'kit/bin' / name).exists())
                self.assertNotIn(name, om_install.ALIASES)


class PublicBrowserInstanceTests(unittest.TestCase):
    """Exercise public admission and forwarding; positive cases never enter the native browser module."""

    PATH = ('host', 'browser')
    ACTIONS = ('status', 'setup', 'start', 'stop', 'restart', 'doctor', 'version', 'viewer',
               'backup', 'restore')
    # Include plans and apply, the viewer's nested verbs, preservation options.
    CASES = (('status', '--json'), ('setup',), ('setup', 'apply'),
             ('start',), ('start', 'apply'), ('stop',), ('stop', 'apply'),
             ('restart',), ('restart', 'apply'), ('doctor', '--json'), ('version', '--json'),
             ('viewer',), ('viewer', 'status', '--json'), ('viewer', 'enable'),
             ('viewer', 'enable', 'apply'), ('viewer', 'disable', 'apply'),
             ('viewer', 'renew', '--force', 'apply'),
             ('backup',), ('backup', 'apply'), ('backup', '/synthetic/browser.age', 'apply'),
             ('restore',), ('restore', '--import-prepare'), ('restore', '--payload', 'fixture'),
             ('restore', '--import', '/synthetic/browser-import.age', '--target', 'scratch', 'apply'),
             ('restore', '--import', '/synthetic/browser-import.age', '--target', 'live', 'apply'),)

    def orders(self, words, instance):
        # The selector is supported before ACTION and after ACTION (or a nested viewer verb).
        at = 2 if words[0] == 'viewer' and len(words) > 1 else 1
        selector = ['--instance', instance]
        words = list(words)
        return (selector + words, words[:at] + selector + words[at:])

    def assert_forwarded(self, words, action):
        spec = registry.by_path(self.PATH)
        self.assertEqual(registry.selected_action(spec, words), action)
        self.assertEqual(registry.operation(spec, words)['action'], action)
        cli.check_arguments(spec, words)
        # A mock at the delegate entry proves the actual public dispatcher reaches the right module,
        # while making all plan/apply examples safe, including preservation.
        import om_browser
        with patch.object(om_browser, 'main', return_value=0) as main, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(cli.public_dispatch(spec, words, model.Invocation(role=DEV)), 0)
        main.assert_called_once_with(words)

    def test_every_instance_aware_action_keeps_the_selector_in_both_orders(self):
        spec = registry.by_path(self.PATH)
        self.assertEqual(set(self.ACTIONS), set(registry.ACTION_HELP[self.PATH]))
        self.assertEqual({row[0] for row in self.CASES}, set(self.ACTIONS))
        self.assertTrue(registry.option_takes_value('--instance'))
        for action in self.ACTIONS:
            self.assertIn('--instance <name>', registry.ACTION_HELP[self.PATH][action][2])
        for row in self.CASES:
            for words in self.orders(row, 'main'):
                with self.subTest(words=words):
                    self.assert_forwarded(words, row[0])
        self.assertEqual(registry.split_gate(spec, ['setup', '--instance', 'apply']),
                         (['setup', '--instance', 'apply'], False), 'a selector value is never the apply gate')


    def test_main_and_implicit_default_keep_the_old_forms(self):
        for row in self.CASES:
            with self.subTest(words=row):
                self.assert_forwarded(list(row), row[0])
            for words in self.orders(row, 'main'):
                with self.subTest(words=words):
                    self.assert_forwarded(words, row[0])

    def test_instance_does_not_admit_unrelated_known_options_or_other_commands(self):
        cases = [(self.PATH, row) for row in
                 (['status', '--force'], ['setup', '--json'], ['start', '--controller'],
                  ['doctor', '--payload', 'fixture'], ['backup', '--import-prepare'],
                  ['restore', '--force'], ['viewer', 'enable', '--branch', 'topic'],
                  ['status', '--org-id', 'fixture'])]
        for path, row in cases:
            for words in self.orders(row, 'main'):
                with self.subTest(path=path, words=words), patch.object(cli, 'dispatch') as dispatch, \
                        self.assertRaisesRegex(Usage, 'is not supported'):
                    cli.public_dispatch(registry.by_path(path), words, model.Invocation(role=DEV))
                dispatch.assert_not_called()
        for path, row in ((('host', 'check'), []), (('host', 'orca'), ['status']),
                          (('host', 'hermes'), ['status']), (('link', 'dns'), ['check'])):
            words = row + ['--instance', 'main']
            with self.subTest(path=path), patch.object(cli, 'dispatch') as dispatch, \
                    self.assertRaisesRegex(Usage, '--instance is not supported'):
                cli.public_dispatch(registry.by_path(path), words, model.Invocation(role=DEV))
            dispatch.assert_not_called()

    def test_unknown_flags_and_invalid_selectors_are_still_refused_without_native_operations(self):
        import om_browser
        spec = registry.by_path(self.PATH)
        for words in self.orders(['status', '--not-a-browser-option'], 'main'):
            with self.subTest(words=words), patch.object(om_browser, 'status_model') as status, \
                    patch.object(om_browser, 'host_required') as host, \
                    patch('sys.stderr', new_callable=io.StringIO) as errors, self.assertRaises(SystemExit) as error:
                # Unknown options remain the delegate parser's responsibility; do not widen public policy.
                cli.public_dispatch(spec, words, model.Invocation(role=DEV))
            self.assertEqual(error.exception.code, 2)
            self.assertIn('unrecognized arguments: --not-a-browser-option', errors.getvalue())
            status.assert_not_called()
            host.assert_not_called()
        for words in (['status', '--instance'], ['status', '--instance', 'unknown'],
                      ['status', '--instance', 'main', '--instance', 'main']):
            with self.subTest(words=words), patch.object(om_browser, '_main') as native, \
                    self.assertRaises(model.Refused):
                cli.public_dispatch(spec, words, model.Invocation(role=DEV))
            native.assert_not_called()


class CompletionTests(unittest.TestCase):
    def test_scripts_generate_for_both_shells(self):
        for shell in ('zsh', 'bash'):
            with self.subTest(shell):
                self.assertIn('__complete', completion.script(shell))
        with self.assertRaises(ValueError):
            completion.script('fish')

    def test_top_level_and_prefix(self):
        self.assertIn('agents', completion.complete([''], DEV))
        self.assertEqual(set(completion.complete(['pro'], DEV)), {'projects'})
        self.assertFalse(completion.complete(['work'], DEV))

    def test_subcommands(self):
        self.assertIn('run', completion.complete(['agents', ''], DEV))

    def test_static_and_live_values(self):
        with patch.object(live, 'values', side_effect=fake_live):
            self.assertIn(PROJECTS[0], completion.complete(['agents', 'run', ''], DEV))
        self.assertIn('codex', completion.complete(['agents', 'run', PROJECTS[0], ''], DEV))

    def test_flags(self):
        self.assertIn('--json', completion.complete(['net', 'status', '--'], DEV))
        self.assertIn('apply', completion.complete(['tasks', 'add', 'a', 'b', ''], DEV))
        self.assertNotIn('apply', completion.complete(['tasks', 'add', 'a', ''], DEV), 'TASK comes first')
        with patch.object(live, 'values', side_effect=fake_live):
            self.assertIn('apply', completion.complete(['agents', 'run', ''], DEV))
            self.assertNotIn('apply', completion.complete(['agents', 'run', PROJECTS[0], ''], DEV))
        self.assertNotIn('--apply', completion.complete(['tasks', 'add', 'a', 'b', '--'], DEV))
        self.assertIn('--branch', completion.complete(['tasks', 'add', 'a', 'b', '--'], DEV))
        self.assertIn('--branch-prefix', completion.complete(['tasks', 'add', 'a', 'b', '--'], DEV))
        for action in ('list', 'remove'):
            self.assertNotIn('--branch-prefix', completion.complete(['tasks', action, '--'], DEV))
        with patch.object(live, 'values', side_effect=fake_live):
            self.assertEqual(completion.complete(
                ['tasks', 'add', '--branch', 'feature/topic', ''], DEV), PROJECTS)
            self.assertEqual(completion.complete(
                ['tasks', 'add', '--branch-prefix', 'orca', ''], DEV), PROJECTS)
        self.assertEqual(completion.complete(
            ['tasks', 'add', '--branch', ''], DEV), ())
        self.assertEqual(completion.complete(
            ['tasks', 'add', '--branch-prefix', ''], DEV), ())
        self.assertIn('apply', completion.complete(['auth', 'login', 'github', ''], DEV))
        self.assertNotIn('apply', completion.complete(['link', 'dns', 'check', ''], DEV))
        update_apply = completion.complete(['host', 'update', 'apply', '--'], DEV)
        for flag in ('--system', '--orca', '--all', '--yes', '--activate'):
            self.assertIn(flag, update_apply)
        self.assertNotIn('--maintenance', update_apply, 'a removed spelling is never offered')
        self.assertNotIn('apply', completion.complete(['host', 'update', 'apply', ''], DEV), 'the verb is the mutation; no second gate')
        self.assertNotIn('--packages', update_apply, 'a compatibility spelling is never offered')
        plan = completion.complete(['host', 'update', 'plan', '--'], DEV)
        for flag in ('--system', '--orca', '--all', '--json'):
            self.assertIn(flag, plan)
        self.assertNotIn('--apply', plan); self.assertNotIn('--maintenance', plan)
        self.assertIn('--short', completion.complete(['help', 'worktrees', '--'], DEV))
        self.assertNotIn('tls', completion.complete(['help', 'link', ''], DEV))


    def test_unknown_prefix_offers_nothing_rather_than_guessing(self):
        self.assertEqual(completion.complete(['nonsense', ''], DEV), ())


class EnvelopeTests(unittest.TestCase):
    def test_shape_and_grading(self):
        result = model.Result(status=model.WARN, data=[{'level': 'WARN', 'check': 'b', 'detail': 'drifted'}])
        env = model.envelope(result, 'doctor')
        self.assertEqual(env['schema_version'], model.SCHEMA_VERSION)
        self.assertEqual(env['command'], 'doctor')
        self.assertEqual(env['status'], 'warn')
        self.assertEqual(env['exit_code'], 1)
        self.assertIn('data', env)

    def test_exit_codes_are_graded(self):
        self.assertEqual(model.Result(status=model.OK).exit_code(), 0)
        self.assertEqual(model.Result(status=model.WARN).exit_code(), 1)
        self.assertEqual(model.Result(status=model.FAIL).exit_code(), 2)
        self.assertEqual(model.Result(status=model.REFUSED).exit_code(), 3)

    def test_refused_is_a_value_error_so_every_handler_catches_it(self):
        self.assertTrue(issubclass(model.Refused, ValueError))


class ExtractionTests(unittest.TestCase):
    """Commands whose executables are gone, and the omctl commands that do the work."""

    DELETED = ('om-worktree', 'workspace-doctor', 'om-home', 'om-resources', 'om-kit-status')

    def test_their_commands_still_resolve_and_reach_a_handler(self):
        for path in (('tasks', 'list'), ('tasks', 'add'), ('tasks', 'remove'),
                     ('projects', 'check'), ('host', 'disk'), ('host', 'limits'),
                     ('host', 'update', 'integrity'), ('host', 'update', 'status'), ('host', 'update', 'plan'),
                     ('host', 'update', 'apply')):
            with self.subTest(path):
                spec = registry.by_path(path)
                self.assertTrue(spec.handler, spec.name + ' lost its implementation')

    def test_the_console_drives_om_not_a_deleted_name(self):
        for rel in ('kit/lib/omctl/net_probes.py',):
            source = (ROOT / rel).read_text()
            for name in self.DELETED:
                with self.subTest(rel=rel, name=name):
                    self.assertNotIn("tool('" + name + "')", source)

    def test_the_doctor_no_longer_resolves_workspace_doctor_through_path(self):
        """It was the kit's only PATH-dependent call site, so the alias could not be
        retired while it existed."""
        source = (ROOT / 'kit/lib/om_doctor.py').read_text()
        self.assertNotIn("capture(['workspace-doctor'", source)
        self.assertIn('om_projects.audit(', source)

    def test_the_om_kit_bootstrap_is_finally_gone(self):
        """The update hands over to the checkout's omctl, never to a retired name."""
        self.assertFalse((ROOT / 'kit/bin/om-kit').exists())
        source = (ROOT / 'kit/lib/om_kit.py').read_text()
        self.assertIn("'kit/bin/omctl'", source,
                      'the handover must target the entry point, not a retired name')

    def test_the_workspace_audit_unit_calls_the_entry_point(self):
        unit = (ROOT / 'kit/templates/om-project-audit.service').read_text()
        self.assertIn('/usr/local/lib/om/bin/omctl projects check', unit)
        self.assertNotIn('/usr/local/bin/workspace-doctor', unit)


class GeneratedTextTests(unittest.TestCase):
    """A template is written onto the machine, so command guidance stays current."""

    def test_no_generated_file_names_an_unsupported_command(self):
        unsupported = RETIRED_COMMANDS
        for path in sorted((ROOT / 'kit/templates').iterdir()):
            if not path.is_file():
                continue
            text = path.read_text()
            for name in unsupported:
                with self.subTest(file=path.name, name=name):
                    self.assertIsNone(re.search(r'\b' + re.escape(name) + r'(?![\w.-])', text),
                                      path.name + ' names the unsupported command ' + name)


class ShippedInvocationTests(unittest.TestCase):
    """Installer stages and unit files name executables too.

    A stage or unit that names a deleted executable fails only when it runs, so read
    every kit executable named by anything this repository ships, and require it to
    exist and, for the entry point, to be followed by words the registry can parse.
    """

    EXEC = re.compile(r'(?:kit/bin|/usr/local/lib/om/bin)/([A-Za-z0-9._-]+)([^\n]*)')
    WORD = re.compile(r'^[a-z][a-z0-9-]*$')

    def shipped(self):
        yield ROOT / 'install.sh'
        yield from sorted((ROOT / 'kit').glob('*.sh'))
        yield from sorted(p for p in (ROOT / 'kit/templates').iterdir() if p.is_file())

    def words_after(self, tail):
        """The command words following the entry point, up to the first value.

        A shell variable or a quoted argument ends the command line as far as this
        can tell; what follows one is an argument, not another word of the command.
        """
        out = []
        for token in tail.replace('"', ' ').replace("'", ' ').split():
            if not self.WORD.match(token):
                break
            out.append(token)
        return out

    def test_every_executable_a_shipped_file_names_exists(self):
        seen = 0
        for path in self.shipped():
            for name, _ in self.EXEC.findall(path.read_text()):
                seen += 1
                with self.subTest(file=path.name, exe=name):
                    self.assertTrue((ROOT / 'kit/bin' / name).is_file(),
                                    path.name + ' runs kit/bin/' + name + ', which does not exist')
        self.assertGreater(seen, 5, 'the shipped call sites were not found')

    def test_every_entry_point_command_they_run_resolves(self):
        for path in self.shipped():
            for name, tail in self.EXEC.findall(path.read_text()):
                if name != 'omctl':
                    continue
                words = self.words_after(tail)
                if not words:
                    continue
                with self.subTest(file=path.name, cmd=' '.join(words)):
                    # A unit belongs to one role; try both rather than encode which.
                    for role in (registry.DEV,):
                        try:
                            cli.resolve(words, role)
                            break
                        except Usage:
                            continue
                    else:
                        self.fail(path.name + ': `' + ' '.join(words)
                                  + '` is not a omctl command on either role')


class ImportHygieneTests(unittest.TestCase):
    def test_cli_imports_pull_in_no_heavy_or_domain_modules(self):
        """`--help`, completion and the edge role must work with python alone."""
        code = ('import sys; sys.path.insert(0, %r);'
                'import omctl.cli, omctl.registry, omctl.completion;'
                'bad = [m for m in ("yaml", "textual", "om_orca", "om_install", "om_core")'
                '       if m in sys.modules];'
                'print(",".join(bad))' % str(ROOT / 'kit/lib'))
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), '', 'cli imported ' + out.stdout.strip())


class JsonEnvelopeContractTests(unittest.TestCase):
    """`status --json` printed the bare fleet object, which the plan forbids."""

    def payload(self):
        from omctl import handlers, net_probes as probes, net_report as report

        fleet = {c.DEV_HOST: type('M', (), {
            'name': c.DEV_HOST, 'link': type('L', (), {'state': 'UP'})(),
            'level': lambda self=None: probes.OK, 'probes': {}, 'note': ''})()}
        ctx = probes.Probe('context', probes.OK, 'OWNER SHELL', [], {'owner': True})
        printed = []
        with patch.object(report, 'gather', return_value=(fleet, ctx, [], True)), \
            patch('builtins.print', lambda *a, **k: printed.append(' '.join(str(x) for x in a))):
            handlers.net_status(registry.by_path(('net', 'status')), ['--json'],
                            model.Invocation())
        return json.loads('\n'.join(printed))

    def test_om_status_json_is_the_documented_envelope(self):
        payload = self.payload()
        self.assertEqual(payload['schema_version'], model.SCHEMA_VERSION)
        self.assertEqual(payload['command'], 'status')
        for key in ('kit_version', 'host', 'generated_at', 'status', 'exit_code', 'data'):
            self.assertIn(key, payload)
        # Asserting the key exists is what let every installed envelope ship 'unknown'.
        self.assertEqual(payload['kit_version'], (ROOT / 'VERSION').read_text().strip())
        self.assertIn('machines', payload['data'], 'the command payload belongs under data')


class ProductIdentityTests(unittest.TestCase):
    """`CE NETWORK — fleet report` outlived the rename."""

    def test_report_header_names_the_current_product(self):
        from types import SimpleNamespace
        from omctl import net_report as report
        text = report.render({}, SimpleNamespace(summary='fixture'), [], True)
        self.assertEqual(text.splitlines()[0], 'OS — fleet report')
        source = (ROOT / 'kit/lib/omctl/net_report.py').read_text()
        self.assertNotIn('CE NETWORK', source)
        self.assertNotIn('CE DEVBOX', source)

    def test_the_header_is_still_painted_as_the_title(self):
        from omctl import net_report as report, style
        styled = style.Style(color=True, truecolor=True, emoji=True, width=80)
        painted = report._paint(report.TITLE + '\ncontext: x', styled)
        self.assertEqual(painted.splitlines()[0], styled.title(report.TITLE, 'plan'))
        self.assertNotEqual(painted.splitlines()[0], report.TITLE)

    def test_no_kit_source_presents_the_old_product_name(self):
        for path in sorted((ROOT / 'kit').rglob('*.py')):
            if '__pycache__' in path.parts:
                continue
            with self.subTest(path.name):
                self.assertNotIn('CE NETWORK', path.read_text())


class UnsupportedCommandGuidanceTests(unittest.TestCase):
    """Public messages must not revive a command interface the CLI rejects."""

    UNSUPPORTED = RETIRED_COMMANDS

    def guidance_strings(self, path):
        """String constants that tell the reader to run something."""
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            return []
        # [\s\S] rather than [^.\n]: the first version could not cross a newline,
        # and a removed command recommendation split across two source lines.
        # sat in om_install.py for two releases because of it. The trailing (?!-)
        # keeps unit names out: `om-agent-4f2a….service` is an argument to type,
        # not a command being recommended.
        pattern = re.compile(r'\b(?:Run|run|Use|use|Rerun|rerun)\b[^.]{0,60}?\b('
                             + '|'.join(re.escape(n) for n in self.UNSUPPORTED) + r')\b(?!-)')
        out = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
                if '/run/' in text:
                    continue
                for m in pattern.finditer(text):
                    out.append((node.lineno, m.group(1), text.strip()[:90]))
        return out

    #: Prose installed to /etc/om/ and read by every agent. Not code, so the
    #: ast-based scan cannot see it, and it is exactly the text an agent obeys.
    PROSE = ('kit/templates/AGENTS.md', 'kit/templates/agent-task-prompt.txt',
             'kit/templates/admin-deploy-prompt.txt')

    def test_no_executable_or_library_recommends_an_unsupported_command(self):
        offenders = []
        for path in sorted(list((ROOT / 'kit/bin').iterdir()) + list((ROOT / 'kit/lib').rglob('*.py'))):
            if not path.is_file() or '__pycache__' in path.parts:
                continue
            for lineno, name, text in self.guidance_strings(path):
                offenders.append(f'{path.relative_to(ROOT)}:{lineno} [{name}] {text}')
        self.assertEqual(offenders, [], 'guidance naming unsupported commands:\n' + '\n'.join(offenders))

    def test_installed_agent_prose_names_no_unsupported_command(self):
        """These files become /etc/om/AGENTS.md and the task prompts. An agent
        told to run a command that no longer exists wastes a turn discovering that,
        and the ast scan above cannot see prose."""
        offenders = []
        for rel in self.PROSE:
            text = (ROOT / rel).read_text()
            for lineno, line in enumerate(text.splitlines(), 1):
                for name in self.UNSUPPORTED:
                    if re.search(r'\b' + re.escape(name) + r'\b(?!-)', line):
                        offenders.append(f'{rel}:{lineno} [{name}] {line.strip()[:80]}')
        self.assertEqual(offenders, [], 'unsupported commands in installed agent prose:\n'
                         + '\n'.join(offenders))

    def test_the_agent_exit_line_points_at_omctl(self):
        source = (ROOT / 'kit/lib/om_agent.py').read_text()
        self.assertIn('Run omctl agents status to inspect it.', source)
        self.assertNotIn('Run om-agent status to inspect it.', source)


class MissingPathGuidanceTests(unittest.TestCase):
    """A nonexistent manifest produced `[Errno 2] No such file or directory`."""

    def test_a_missing_manifest_is_explained_not_raised(self):
        spec, rest = cli.resolve(['preview', 'plan', '/path/to/a/known/.om/deploy.yaml'], DEV)
        with self.assertRaises(Usage) as e:
            cli.check_arguments(spec, rest)
        message, guidance = str(e.exception), e.exception.guidance
        self.assertIn('not found', message)
        self.assertIn('/path/to/a/known/.om/deploy.yaml', message)
        self.assertNotIn('Errno', message + guidance)
        self.assertIn('.om/deploy.yaml', guidance)
        self.assertIn('To find one:', guidance)
        self.assertIn('omctl preview plan', guidance)

    def test_a_present_path_passes_through_to_the_implementation(self):
        spec, rest = cli.resolve(['preview', 'plan', str(ROOT / 'kit/templates/deploy.yaml')], DEV)
        cli.check_arguments(spec, rest)

    def test_only_arguments_declared_as_paths_are_checked(self):
        self.assertTrue(registry.by_path(('preview', 'plan')).args[0].exists)
        self.assertFalse(registry.by_path(('agents', 'run')).args[0].exists)


class TruncationHonestyTests(unittest.TestCase):
    """A capped list read as 'those projects are not registered'."""

    def arg(self):
        return registry.ArgSpec('PROJECT', 'help', live='projects',
                                list_command='omctl projects list')

    def test_a_capped_list_says_how_many_it_hid(self):
        values = ['p%02d' % i for i in range(registry.ArgSpec.SHOWN + 3)]
        text = self.arg().describe(values)
        self.assertIn('+3 more', text)
        self.assertIn('omctl projects list', text)

    def test_a_short_list_is_shown_whole_with_no_note(self):
        text = self.arg().describe(['a', 'b'])
        self.assertIn('a, b', text)
        self.assertNotIn('more', text)
        self.assertNotIn('All of them', text)

    def test_the_project_argument_carries_a_listing_command(self):
        for path in (('agents', 'run'), ('tasks', 'add')):
            with self.subTest(path):
                self.assertTrue(registry.by_path(path).args[0].list_command)


class InterruptTests(unittest.TestCase):
    """Ctrl+C through a delegated command printed a Python traceback."""

    def test_every_entry_point_handles_interrupt(self):
        missing = []
        for path in sorted((ROOT / 'kit/bin').iterdir()):
            if not path.is_file():
                continue
            source = path.read_text()
            if 'main()' in source and 'KeyboardInterrupt' not in source:
                missing.append(path.name)
        self.assertEqual(missing, [], 'these would dump a traceback on Ctrl+C')


@requires_live
class LiveInterruptTests(unittest.TestCase):
    """Real machine: runs the doctor against this host's systemd and tailnet."""

    def test_interrupting_a_delegated_command_exits_cleanly(self):
        p = subprocess.Popen([sys.executable, str(ROOT / 'kit/bin/omctl'), 'host', 'check', '--full'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             start_new_session=True)
        time.sleep(2.0)
        os.killpg(os.getpgid(p.pid), signal.SIGINT)
        _, err = p.communicate(timeout=90)
        self.assertEqual(p.returncode, 130)
        self.assertNotIn('Traceback', err)
        self.assertIn('Interrupted.', err)


class TaskNameHintTests(unittest.TestCase):
    def test_a_dot_directory_is_not_offered_as_a_task(self):
        import tempfile, pathlib
        from omctl import live
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for d in ('demo/real-task', 'demo/.orca-worktree-trash'):
                (root / d).mkdir(parents=True)
            with patch('om_core.WORKTREES', root):
                self.assertEqual(live._worktrees(), ('real-task',))


class MachineRoleTests(unittest.TestCase):
    def test_the_hostname_decides_the_role(self):
        for host, role in ((c.DEV_HOST, DEV), (f'{c.DEV_HOST}.example.test', DEV)):
            with patch.object(cli.socket, 'gethostname', return_value=host):
                self.assertEqual(cli.detect_role(), role)

    def test_a_bare_invocation_on_edge_prints_help(self):
        self.assertFalse(hasattr(cli, 'launch_console'))
        for role in (DEV,):
            with self.subTest(role=role), \
                 patch.object(cli, 'detect_role', return_value=role), \
                 patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(cli.run([]), 0)
            self.assertIn('omctl', out.getvalue())
            self.assertIn('Discover:', out.getvalue())

    def test_the_installer_refuses_the_retired_role_before_release_verification(self):
        result = subprocess.run(['bash', str(ROOT / 'install.sh'), 'apps'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('Usage: bash install.sh dev preflight|home|foundation|recovery', result.stdout)

    def test_cli_refuses_host_update_and_orca_apply_with_exit_3_when_stage_d_held(self):
        import om_hold as stage_d
        import om_kit
        import om_orca

        hold = stage_d.HOLD_ROOT / 'var/lib/om-hold/hold'
        hold.write_text('{"hold":true}\n')
        with patch.object(cli, 'detect_role', return_value='dev'), \
                patch.object(cli.os, 'geteuid', return_value=0), \
                patch.object(om_kit, 'prepare_checkout') as prep, \
                patch.object(om_orca, 'require_host'), \
                patch.object(om_orca, 'owner_admin'), \
                patch.object(om_orca, 'confirm') as conf, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cli.run(['host', 'update', 'apply']), 3)
            self.assertEqual(cli.run(['host', 'orca', 'stop', 'apply']), 3)
        self.assertIn('Maintenance hold', err.getvalue())
        prep.assert_not_called()
        conf.assert_not_called()

    def test_typed_part_options_are_registered_on_board_step_add_and_tasks_ask(self):
        for path in (('tasks', 'board', 'step', 'add'), ('tasks', 'ask')):
            rendered = cli.render_help(list(path), DEV)
            for flag in ('--instruction', '--command', '--prompt'):
                self.assertIn(flag, rendered, (path, flag))
            self.assertNotIn('SAY|TEXT', rendered, path)
        step_help = cli.render_help(['tasks', 'board', 'step', 'add'], DEV)
        self.assertIn('WHERE|TEXT', step_help)
        self.assertIn('TO|TEXT', step_help)


BUS = 'Failed to connect to system scope bus via local transport: Operation not permitted'


def _probes_edge_unavailable():
    """The marker omctl preview list prints where the edge section would be."""
    import om_preview
    return om_preview.EDGE_UNAVAILABLE


@requires_live
class LiveStatusTests(unittest.TestCase):
    """Drives the real probe stack through the entry point: SSH to edge, tailscale,
    systemd, the doctor.

    This exercises the supported `omctl net status --json` path.
    """

    def test_status_json_runs_without_textual(self):
        r = subprocess.run([sys.executable, str(ROOT / 'kit/bin/omctl'), 'net', 'status', '--json'],
                           capture_output=True, text=True, timeout=180)
        self.assertIn(r.returncode, (0, 1, 2), r.stderr[-400:])
        payload = json.loads(r.stdout)
        self.assertEqual(payload['command'], 'status')
        self.assertIn('machines', payload['data'])
        self.assertIn(c.DEV_HOST, payload['data']['machines'])
        self.assertEqual(c.EDGE_HOST in payload['data']['machines'],
                         bool(c._DEPLOY['gateway']['enabled'] and c.EDGE_HOST))


class EntryPointTests(unittest.TestCase):
    """The end state is one public command and the explicitly listed private helpers.

    The helpers are execed by absolute path from hardened units and the agent
    sandbox, so they are not aliases or public commands.
    """

    PRIVATE = {'om-firewall-check', 'om-preview-exec', 'om-sandbox-probe', 'om-owner-pts', 'orca-serve-start',
               # The private viewer name's root TLS terminator (PES #147).
               'om-browser-tls',
               # OM Hermes: the build, the start guard, the broker, its MCP front, the
               # state helper that runs inside confined units, and the boundary probe.
               'om-hermes-build', 'om-hermes-guard', 'om-hermes-broker', 'om-hermes-mcp',
               'om-assist-state', 'om-hermes-probe', 'om-hermes-boundary', 'om-secrets-broker',
               # The governed administrator (#62): executor step, settle/reconcile, credential delivery, admission.
               'om-admin-exec', 'om-admin-settle', 'om-admin-credential', 'om-admin-admission', 'om-telegram-relay',
               # The monitor's sweep (om-monitor.service).
               'om-monitor', 'om-browser-launch',
               # Hermes's model-free scheduled OM digest, through the existing record broker.
               'om-digest',
               # OM Browser's controller (its unit's main process) and the MCP adapter agents start.
               'om-browser-controller', 'om-browser-mcp',
               # The Password Manager extension's native-messaging host, which Chromium starts.
               'om-browser-native',
               # The CE coordinator launcher (#216): Orca runs it by absolute path as a coordinator
               # terminal's command, and it starts only CE's admitted provider command.
               'om-coordinator-launch',
               # The kit-installed private Claude PreToolUse question adapter (#450).
               'om-agent-question-hook',
               # The kit-installed private Director <=2 KB state-card PreCompact/SessionStart hook (FF-2).
               'om-director-card-hook',
               # The os lead's read-only Claude mail preview (PES #873).
               'om-lead-mail-hook', 'om-pod-verifier'}

    def test_kit_bin_holds_only_the_entry_point_and_the_private_helpers(self):
        shipped = {p.name for p in (ROOT / 'kit/bin').iterdir() if p.is_file()}
        self.assertEqual(shipped, {'omctl'} | self.PRIVATE)


class CanonicalCommandTests(unittest.TestCase):
    RETIRED = {'workspaces', 'worktrees', 'doctor', 'system', 'deploy', 'network', 'update', 'status'}

    def test_the_fleet_probes_name_only_canonical_groups(self):
        checked = 0
        for rel in ('net_probes.py', 'net_machines.py', 'net_report.py'):
            path = ROOT / 'kit/lib/omctl' / rel
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'ce' \
                        and node.args and isinstance(node.args[0], ast.Constant):
                    checked += 1
                    with self.subTest(path=path.name, line=node.lineno):
                        self.assertNotIn(node.args[0].value, self.RETIRED)
                if isinstance(node, ast.List):
                    names = [getattr(e, 'attr', getattr(e, 'id', None)) for e in node.elts]
                    if 'EDGE_ENTRY' in names:
                        after = node.elts[names.index('EDGE_ENTRY') + 1]
                        with self.subTest(path=path.name, line=node.lineno):
                            self.assertIsInstance(after, ast.Constant)
                            self.assertNotIn(after.value, self.RETIRED)
        self.assertGreaterEqual(checked, 8, 'the probe ce() call sites were not found')


class NetProbeCommandTests(unittest.TestCase):
    """Every command the fleet probes shell out to resolves through the registry."""

    MODULES = ('net_probes.py',)

    def source(self, rel):
        return ast.parse((ROOT / 'kit/lib/omctl' / rel).read_text())

    def leading_words(self, args):
        words = []
        for a in args:
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                words.append(a.value)
            else:
                break
        return [w for w in words if not w.startswith('-')]

    def local_commands(self):
        for rel in self.MODULES:
            for node in ast.walk(self.source(rel)):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id == 'ce':
                    yield rel, self.leading_words(node.args)

    def check(self, rel, words, role):
        with patch.object(live, 'values', return_value=()):
            try:
                spec, rest = cli.resolve(words, role)
            except Usage:
                self.assertTrue(registry.children(tuple(words), role),
                                rel + ': `' + ' '.join(words) + '` is not a omctl command')
                return
            try:
                cli.check_arguments(spec, rest)
            except Usage as e:
                self.assertIn('Missing information', str(e),
                              rel + ': `' + ' '.join(words) + '` — ' + str(e))

    def test_every_command_the_probes_run_resolves(self):
        found = list(self.local_commands())
        self.assertGreaterEqual(len(found), 8, 'the probe call sites were not found')
        for rel, words in found:
            with self.subTest(rel=rel, cmd=' '.join(words)):
                self.assertTrue(words, rel + ': ce() with no command')
                self.check(rel, words, 'dev')

    def test_every_flag_the_probes_pass_is_one_the_command_accepts(self):
        checked = 0
        for rel in self.MODULES:
            for node in ast.walk(self.source(rel)):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == 'ce'):
                    continue
                literal = [a.value for a in node.args
                           if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                flags = [w for w in literal if w.startswith('--')]
                words = self.leading_words(node.args)
                if not flags:
                    continue
                with patch.object(live, 'values', return_value=()):
                    try:
                        spec, rest = cli.resolve(words, 'dev')
                    except Usage:
                        continue
                action = [w for w in literal if not w.startswith('-')][len(spec.path):]
                allowed = {o.split()[0] for o in registry.operation(spec, action)['options']}
                for flag in flags:
                    checked += 1
                    with self.subTest(rel=rel, cmd=' '.join(literal)):
                        self.assertIn(flag, allowed, rel + ': ' + flag + ' is not accepted by '
                                      + spec.name)
        self.assertGreaterEqual(checked, 8, 'the probe flags were not found')

    def test_the_probes_execute_no_file_that_is_not_shipped(self):
        for rel in self.MODULES:
            for node in ast.walk(self.source(rel)):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id == 'tool':
                    for a in node.args:
                        self.assertIsInstance(a, ast.Constant, rel + ': tool() needs a literal')
                        with self.subTest(rel=rel, name=a.value):
                            self.assertTrue((ROOT / 'kit/bin' / a.value).is_file(),
                                            rel + ': kit/bin/' + a.value + ' does not exist')


class LinkTests(unittest.TestCase):
    def test_backoff_progression(self):
        from omctl import net_machines as machines
        l = machines.Link('edge')
        l.record(False, now=0)
        self.assertEqual(l.state, machines.RECONNECTING)
        l.record(False, now=100); l.record(False, now=200)
        self.assertEqual(l.state, machines.DOWN)
        self.assertGreater(l.next_try, 200)
        l.record(True, now=300)
        self.assertEqual((l.state, l.failures), (machines.UP, 0))

    def test_refused_is_not_tested_not_down(self):
        from omctl import net_machines as machines
        l = machines.Link('edge')
        l.record(False, refused=True)
        self.assertEqual(l.state, machines.NOT_TESTED)


class AuthProbeTests(unittest.TestCase):
    def fixture(self):
        return json.loads((ROOT / 'tests/fixtures/auth_check.json').read_text())

    def check(self, payload):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', return_value=(1, json.dumps(payload))):
            return probes.auth()

    def test_live_check_unwraps_nonzero_envelope_and_keeps_real_rows(self):
        from omctl import net_probes as probes
        payload = self.fixture()
        with patch.object(probes, 'capture', return_value=(1, json.dumps(payload))) as run:
            p = probes.auth()
        self.assertEqual(run.call_args.args[0], probes.ce('auth', 'check', '--json'))
        self.assertEqual(p.level, probes.FAIL)
        verifiable = sum(r.get('verifiable', True) for r in payload['data']['providers'])
        expected = f'5 / {verifiable} verifiable providers healthy'
        if verifiable < len(payload['data']['providers']):
            expected += f" · {len(payload['data']['providers']) - verifiable} not verifiable here"
        self.assertEqual(p.summary, expected)
        self.assertEqual(p.rows, payload['data']['providers'])
        self.assertEqual(p.data, payload['data'])

    def test_levels_cover_every_real_registry_state_and_applicability(self):
        import om_auth_registry as auth_registry
        from omctl import net_probes as probes
        provider = auth_registry.by_id('github')
        for required in (True, False):
            for state in auth_registry.STATES:
                with self.subTest(required=required, state=state):
                    row = auth_registry.row(provider, auth_registry.Status(
                        provider.id, state, applicable=state != auth_registry.NA, required=required))
                    data = {'schema': auth_registry.CHECK_SCHEMA, 'providers': [row],
                            'summary': auth_registry.summary([row])}
                    expected = probes.OK if state in (auth_registry.AUTHENTICATED, auth_registry.NA) else \
                        probes.WARN if not required or state in (auth_registry.NOT_TESTED, auth_registry.UNREACHABLE) \
                        else probes.FAIL
                    self.assertEqual(self.check({'data': data}).level, expected)
                    row_level = probes.NA if state == auth_registry.NA else expected
                    self.assertEqual(probes.auth_level(row), row_level)

    def test_optional_failure_warns_even_when_backend_status_is_ok(self):
        import om_auth_registry as auth_registry
        from omctl import net_probes as probes
        payload = self.fixture()
        rows = payload['data']['providers']
        for row in rows:
            if row['required']:
                row.update(state=auth_registry.AUTHENTICATED, healthy=True)
        payload['data']['summary'] = auth_registry.summary(rows)
        payload['status'], payload['exit_code'] = 'ok', 0
        self.assertEqual(self.check(payload).level, probes.WARN)

    def test_best_case_ignores_providers_not_verifiable_here(self):
        import om_auth_registry as auth_registry
        from omctl import net_machines as machines, net_probes as probes
        payload = self.fixture()
        for row in payload['data']['providers']:
            row['verifiable'] = row['id'] not in ('junie', 'agy', 'hermes-codex')
            row.update(state=auth_registry.AUTHENTICATED if row['verifiable'] else auth_registry.NOT_TESTED,
                       healthy=row['verifiable'])
        payload['data']['summary'] = auth_registry.summary(payload['data']['providers'])
        result = self.check(payload)
        self.assertEqual(result.level, probes.OK)
        self.assertEqual(result.summary, '7 / 7 verifiable providers healthy · 3 not verifiable here')
        for row in result.rows:
            self.assertEqual(probes.auth_level(row), probes.OK if row['verifiable'] else probes.NA)
        fleet = machines.fleet()
        fleet[c.DEV_HOST].probes['auth'] = result
        self.assertNotIn('auth-unhealthy', [c['id'] for c in machines.conditions(fleet)])

    def test_advisory_only_for_repairable_required_or_verifiable_faults(self):
        import om_auth_registry as auth_registry
        from omctl import net_machines as machines, net_probes as probes
        provider = auth_registry.by_id('github')
        for required in (True, False):
            for verifiable in (True, False):
                for state in auth_registry.STATES:
                    with self.subTest(required=required, verifiable=verifiable, state=state):
                        row = auth_registry.row(provider, auth_registry.Status(
                            provider.id, state, applicable=state != auth_registry.NA, required=required))
                        row['verifiable'] = verifiable
                        data = {'schema': auth_registry.CHECK_SCHEMA, 'providers': [row],
                                'summary': auth_registry.summary([row])}
                        fleet = machines.fleet()
                        result = self.check({'data': data})
                        fleet[c.DEV_HOST].probes['auth'] = result
                        if state == auth_registry.NOT_TESTED and not verifiable:
                            self.assertEqual(result.level, probes.OK)
                        expected = state in auth_registry.REPAIRABLE or \
                            required and state in (auth_registry.POLICY_DENIED, auth_registry.BLOCKED) or \
                            verifiable and state in (auth_registry.UNREACHABLE, auth_registry.NOT_TESTED)
                        self.assertEqual('auth-unhealthy' in [c['id'] for c in machines.conditions(fleet)],
                                         expected)

    def test_missing_verifiable_metadata_keeps_the_existing_unknown_warning(self):
        import om_auth_registry as auth_registry
        from omctl import net_probes as probes
        payload = self.fixture()
        for row in payload['data']['providers']:
            row.pop('verifiable', None)
            row.update(state=auth_registry.AUTHENTICATED, healthy=True)
        payload['data']['providers'][0].update(state=auth_registry.NOT_TESTED, healthy=False)
        payload['data']['summary'] = auth_registry.summary(payload['data']['providers'])
        self.assertEqual(self.check(payload).level, probes.WARN)

    def test_refused_unparseable_or_unexpected_answers_are_not_inspectable(self):
        from omctl import net_probes as probes
        for out in (BUS, 'not json', '{}', 'null', '[]', '{"data": null}',
                    '{"data": {"providers": [{}], "summary": {}}}'):
            with self.subTest(out=out), patch.object(probes, 'capture', return_value=(1, out)):
                p = probes.auth()
                self.assertEqual(p.level, probes.NA)
                self.assertEqual(p.summary, 'not inspectable from this context')
                self.assertEqual(p.rows, [])

    def test_malformed_row_fields_are_an_unavailable_check_not_a_render_crash(self):
        from omctl import net_probes as probes
        for key, value in (('detail', None), ('identity', []), ('required', 'yes'), ('state', 'NEW_STATE'),
                           ('verifiable', 'no')):
            payload = self.fixture()
            payload['data']['providers'][0][key] = value
            with self.subTest(key=key):
                self.assertEqual(self.check(payload).level, probes.NA)

    def test_periodic_checks_cache_for_ten_minutes_and_explicit_checks_force_refresh(self):
        from omctl import net_machines as machines, net_probes as probes
        fleet = machines.fleet()
        dev = fleet[c.DEV_HOST]
        now = [1000.0]
        other = ('tailscale', 'context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                 'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources', 'previews',
                 'edge_checks', 'workstation')
        with patch.multiple(probes, **{name: lambda *args, **kwargs: probes.Probe('mock', probes.OK, 'ok')
                                       for name in other}), \
             patch.object(machines.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(probes, 'capture', return_value=(1, json.dumps(self.fixture()))) as run:
            machines.snapshot(fleet, True)
            self.assertTrue(dev.auth_due())
            dev.refresh_auth()
            first = dev.probes['auth']
            for offset in range(30, 600, 30):
                now[0] = 1000.0 + offset
                machines.snapshot(fleet, True)
                self.assertFalse(dev.auth_due())
                dev.refresh_auth()
            self.assertEqual(run.call_count, 1)
            self.assertIs(dev.probes['auth'], first)
            now[0] = 1600.0
            machines.snapshot(fleet, True)
            self.assertTrue(dev.auth_due())
            dev.refresh_auth()
            self.assertEqual(run.call_count, 2)
            dev.refresh_auth(force=True)
            self.assertEqual(run.call_count, 3)
            now[0] += 30
            machines.snapshot(fleet, True)
            self.assertFalse(dev.auth_due())
            dev.refresh_auth()
            self.assertEqual(run.call_count, 3, 'the explicit check refreshes the sweep cache too')
            machines.fleet()[c.DEV_HOST].refresh_auth()
            self.assertEqual(run.call_count, 4, 'another fleet instance has its own first check')

    def test_refused_answer_is_cached_until_a_forced_check(self):
        from omctl import net_machines as machines, net_probes as probes
        dev = machines.fleet()[c.DEV_HOST]
        with patch.object(probes, 'capture', side_effect=[(1, BUS), (1, json.dumps(self.fixture()))]) as run:
            self.assertEqual(dev.refresh_auth().level, probes.NA)
            self.assertEqual(dev.refresh_auth().level, probes.NA)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(dev.refresh_auth(force=True).level, probes.FAIL)

    def test_overlapping_cached_reads_share_one_completed_probe(self):
        import concurrent.futures, threading
        from omctl import net_machines as machines, net_probes as probes
        dev = machines.fleet()[c.DEV_HOST]
        entered, release = threading.Event(), threading.Event()
        result = probes.Probe('auth', probes.OK, 'healthy')

        def slow():
            entered.set()
            if not release.wait(5):
                raise AssertionError('test did not release the auth probe')
            return result
        with patch.object(probes, 'auth', side_effect=slow) as check, \
                concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(dev.refresh_auth)
            try:
                self.assertTrue(entered.wait(5))
                second = pool.submit(dev.refresh_auth)
            finally:
                release.set()
            self.assertIs(first.result(timeout=5), result)
            self.assertIs(second.result(timeout=5), result)
            self.assertEqual(check.call_count, 1)

    @_gateway()
    def test_snapshot_returns_while_cached_or_explicit_auth_refresh_is_running(self):
        import concurrent.futures, threading
        from omctl import net_machines as machines, net_probes as probes
        other = ('tailscale', 'context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                 'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources', 'previews',
                 'edge_checks', 'workstation')
        for force in (False, True):
            with self.subTest(force=force):
                fleet = machines.fleet()
                dev = fleet[c.DEV_HOST]
                previous = probes.Probe('auth', probes.OK, 'last published check')
                if force:
                    dev.probes['auth'] = previous
                    dev._auth_checked = machines.time.monotonic()
                entered, release = threading.Event(), threading.Event()
                result = probes.Probe('auth', probes.OK, 'new completed check')

                def slow():
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError('test did not release the auth probe')
                    return result
                with patch.multiple(probes, **{name: lambda *args, **kwargs: probes.Probe('mock', probes.OK, 'ok')
                                               for name in other}), \
                     patch.object(probes, 'auth', side_effect=slow) as check, \
                     concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    refresh = pool.submit(dev.refresh_auth, force=force)
                    try:
                        self.assertTrue(entered.wait(5))
                        sweep = pool.submit(machines.snapshot, fleet, True)
                        sweep.result(timeout=0.5)
                        self.assertFalse(refresh.done(), 'the sweep waited for authentication')
                        self.assertEqual(fleet[c.EDGE_HOST].link.state, machines.UP)
                        if force:
                            self.assertIs(dev.probes['auth'], previous)
                        else:
                            self.assertEqual(dev.probes['auth'].level, probes.INFO)
                            self.assertIn('checking', dev.probes['auth'].summary.lower())
                        self.assertEqual(check.call_count, 1)
                    finally:
                        release.set()
                        refresh.result(timeout=5)
                    self.assertIs(dev.probes['auth'], result)

    def test_snapshot_merge_cannot_drop_a_concurrent_auth_publication(self):
        import concurrent.futures, threading
        from collections.abc import Mapping
        from omctl import net_machines as machines, net_probes as probes
        fleet = machines.fleet()
        dev = fleet[c.DEV_HOST]
        previous = dev.probes['auth']
        copied_auth, release_snapshot, checked = threading.Event(), threading.Event(), threading.Event()
        sweep_thread = []

        class PausedMapping(Mapping):
            """Pause the sweep after it copied the old auth row, before assignment."""
            def __iter__(self):
                return iter(('auth', 'context'))

            def __len__(self):
                return 2

            def __getitem__(self, key):
                if key == 'auth':
                    return previous
                if key != 'context':
                    raise KeyError(key)
                if threading.get_ident() == sweep_thread[0]:
                    copied_auth.set()
                    if not release_snapshot.wait(5):
                        raise AssertionError('test did not release the snapshot merge')
                return probes.Probe('context', probes.INFO, 'old context')

        dev.probes = PausedMapping()
        result = probes.Probe('auth', probes.OK, 'fresh auth result')
        fresh = probes.Probe('mock', probes.OK, 'fresh fleet result')

        def auth():
            checked.set()
            return result

        def sweep():
            sweep_thread.append(threading.get_ident())
            return machines.snapshot(fleet, True)

        other = ('tailscale', 'context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                 'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources', 'previews',
                 'edge_checks', 'workstation')
        with patch.multiple(probes, **{name: lambda *args, **kwargs: fresh for name in other}), \
             patch.object(probes, 'auth', side_effect=auth), \
             concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            snapshot = pool.submit(sweep)
            try:
                self.assertTrue(copied_auth.wait(5))
                refresh = pool.submit(dev.refresh_auth, force=True)
                self.assertTrue(checked.wait(5))
                try:
                    refresh.result(timeout=0.2)
                except concurrent.futures.TimeoutError:
                    pass
            finally:
                release_snapshot.set()
            snapshot.result(timeout=5)
            self.assertIs(refresh.result(timeout=5), result)
        self.assertIs(dev.probes['auth'], result)
        self.assertIs(dev.probes['context'], fresh)
        self.assertFalse(dev.auth_due(), 'freshness must refer to the retained auth answer')


class ProbeCaptureTests(unittest.TestCase):
    def test_captured_children_cannot_read_the_terminal(self):
        from omctl import net_probes as probes
        result = subprocess.CompletedProcess(['mock-command'], 0, stdout='done\n')
        with patch.object(probes.subprocess, 'run', return_value=result) as run:
            self.assertEqual(probes.capture(['mock-command']), (0, 'done'))
        self.assertIs(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs['env']['NO_COLOR'], '1')


class ProbeTests(unittest.TestCase):
    def test_internet_checks_outbound_https_and_uses_a_second_endpoint(self):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', side_effect=[(22, ''), (0, '')]) as run:
            p = probes.internet()
        self.assertEqual(p.level, probes.OK)
        self.assertIn('dev outbound HTTPS', p.summary)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertIn('--fail', argv)
            self.assertIn('--max-time', argv)
            self.assertIn('--output', argv)
            self.assertIn('https://', argv[-1])
            self.assertLessEqual(call.kwargs['timeout'], 10)
        self.assertNotEqual(run.call_args_list[0].args[0][-1], run.call_args_list[1].args[0][-1])

    def test_internet_does_not_call_one_endpoint_twice_when_first_succeeds(self):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', return_value=(0, '')) as run:
            self.assertEqual(probes.internet().level, probes.OK)
        run.assert_called_once()

    def test_internet_failed_checks_and_refused_inspection_are_not_green(self):
        from omctl import net_probes as probes
        for answers, expected in (([(6, ''), (28, '')], probes.WARN),
                                  ([(127, 'FileNotFoundError: curl')], probes.NA),
                                  ([(1, BUS), (1, BUS)], probes.NA)):
            with self.subTest(answers=answers), patch.object(probes, 'capture', side_effect=answers):
                p = probes.internet()
            self.assertEqual(p.level, expected)
            self.assertIn('dev outbound HTTPS', p.summary)

    def test_refused_probe_is_na(self):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', return_value=(1, BUS)):
            self.assertEqual(probes.orca().level, probes.NA)
            self.assertEqual(probes.projects_check().level, probes.NA)

    def test_workspace_doctor_grades_only_layout_and_authority_as_fail(self):
        from omctl import net_probes as probes
        def probe(findings, summary):
            payload = json.dumps({'schema_version': 2, 'summary': summary, 'findings': findings})
            with patch.object(probes, 'capture', return_value=(1, payload)):
                return probes.projects_check()
        drift = [{'id': 'orca-workspace-policy', 'domain': 'runtime_policy', 'status': 'DRIFT', 'detail': 'd', 'subject': '', 'blocks': [], 'repairable_by': ''}]
        p = probe(drift, {'layout': 'PASS', 'authority': 'PASS', 'runtime_policy': 'DRIFT', 'advisory': 'PASS'})
        self.assertEqual(p.level, probes.WARN); self.assertIn('runtim:DRIFT', p.summary)
        self.assertEqual(p.rows[0], ('SUMMARY', 'layout', 'PASS'), 'the card leads with the domain summary')
        self.assertIn(('DRIFT', 'orca-workspace-policy', 'd'), p.rows)
        broken = [{'id': 'misplaced-worktree', 'domain': 'layout', 'status': 'FAIL', 'detail': '/x', 'subject': '/x', 'blocks': ['worktree_mutation'], 'repairable_by': ''}]
        self.assertEqual(probe(broken, {'layout': 'FAIL'}).level, probes.FAIL)
        self.assertEqual(probe([], {'layout': 'PASS'}).level, probes.OK)

    def test_lifecycle_probe_reads_the_status_model(self):
        from omctl import net_probes as probes
        model_data = {'release': {'installed': '2.15.1', 'checkout': '2.16.0', 'source_state': 'CHECKOUT_NEWER',
                                  'integrity': 'PASS', 'failures': []},
                      'config': {'reconciled': True, 'drifted': []},
                      'policy': {'state': 'PENDING_ACTIVATION', 'disk': 'g2', 'running': 'g1'},
                      'maintenance': {'machine_lock': {'status': 'CURRENT'}, 'release_review_pending': False, 'last': {'phase': 'accepted'}},
                      'transaction': {'status': 'complete', 'phase': 'record'}}
        payload = json.dumps({'schema_version': 1, 'command': 'update status', 'status': 'warn',
                              'exit_code': 1, 'data': model_data})
        with patch.object(probes, 'capture', return_value=(1, payload)):
            p = probes.lifecycle()
        self.assertEqual(p.level, probes.WARN)
        self.assertIn('update available', p.summary); self.assertIn('pending activation', p.summary)
        self.assertEqual(dict((r[0], r[1]) for r in p.rows)['policy'], 'PENDING_ACTIVATION')
        self.assertNotIn('reboot', dict((r[0], r[1]) for r in p.rows))
        model_data['maintenance']['reboot_pending'] = True
        with patch.object(probes, 'capture', return_value=(1, json.dumps({'data': model_data, 'exit_code': 1}))):
            p = probes.lifecycle()
        self.assertEqual(dict((r[0], r[1]) for r in p.rows)['reboot'], 'pending')
        self.assertIn('reboot pending', p.summary)
        model_data['release']['integrity'] = 'FAIL'
        with patch.object(probes, 'capture', return_value=(2, json.dumps({'data': model_data, 'exit_code': 2}))):
            self.assertEqual(probes.lifecycle().level, probes.FAIL)

    def test_a_lock_nothing_could_compare_names_what_it_could_not_read(self):
        from omctl import net_probes as probes
        model_data = {'release': {'installed': '2.16.2', 'checkout': '2.16.2', 'source_state': 'CURRENT',
                                  'integrity': 'PASS', 'failures': []},
                      'config': {'reconciled': True, 'drifted': []},
                      'policy': {'state': 'CURRENT', 'disk': 'g', 'running': 'g'},
                      'maintenance': {'machine_lock': {'status': 'PARTIAL', 'drift': [],
                                                       'unreadable': ['vercel']},
                                      'release_review_pending': False, 'last': {'phase': 'accepted'}},
                      'transaction': None}
        payload = json.dumps({'schema_version': 1, 'command': 'update status', 'status': 'warn',
                              'exit_code': 1, 'data': model_data})
        with patch.object(probes, 'capture', return_value=(1, payload)):
            p = probes.lifecycle()
        self.assertEqual(p.level, probes.WARN)
        row = dict((r[0], r[1:]) for r in p.rows)['maintenance']
        self.assertEqual(row[0], 'PARTIAL')
        self.assertIn('not comparable: vercel', row[1])
        self.assertNotIn('update available', p.summary)

    def test_lifecycle_probe_is_na_when_refused(self):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', return_value=(1, BUS)):
            self.assertEqual(probes.lifecycle().level, probes.NA)

    def test_doctor_levels(self):
        from omctl import net_probes as probes
        payload = json.dumps({'checks': [{'level': 'PASS', 'check': 'a', 'detail': ''},
                                         {'level': 'FAIL', 'check': 'b', 'detail': 'bad'}], 'not_tested': 0})
        with patch.object(probes, 'capture', return_value=(2, payload)):
            p = probes.doctor()
        self.assertEqual(p.level, probes.FAIL)
        self.assertIn('1 fail', p.summary)

    def test_unparseable_json_is_fail_not_crash(self):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', return_value=(0, 'not json')):
            self.assertEqual(probes.projects().level, probes.FAIL)

    def orca_payload(self, **extra):
        d = {'service': {'ActiveState': 'active'}, 'errors': [], 'inspected': True,
             'pending_activation': None, 'workspace_roots': [], 'scope': 's'}
        d.update(extra)
        return json.dumps(d)

    def test_stranded_workspace_content_fails_the_orca_probe(self):
        from omctl import net_probes as probes
        payload = self.orca_payload(workspace_roots=[
            {'profile': 'local-default', 'path': f'{c.HOME}/orca/workspaces',
             'source': 'client default', 'usable': False, 'in_use': True}])
        with patch.object(probes, 'capture', return_value=(0, payload)):
            p = probes.orca()
        self.assertEqual(p.level, probes.FAIL)
        self.assertIn('stranded', p.summary)

    def test_unused_local_default_is_only_a_warning(self):
        from omctl import net_probes as probes
        payload = self.orca_payload(workspace_roots=[
            {'profile': 'local-default', 'path': f'{c.HOME}/orca/workspaces',
             'source': 'client default', 'usable': False, 'in_use': False, 'reachable': True}])
        with patch.object(probes, 'capture', return_value=(0, payload)):
            p = probes.orca()
        self.assertEqual(p.level, probes.WARN)

    def test_an_unreachable_local_default_is_a_row_but_not_a_warning(self):
        from omctl import net_probes as probes
        payload = self.orca_payload(workspace_roots=[
            {'profile': 'local-default', 'path': f'{c.HOME}/orca/workspaces',
             'source': 'client default', 'usable': False, 'in_use': False, 'reachable': False}])
        with patch.object(probes, 'capture', return_value=(0, payload)):
            p = probes.orca()
        self.assertEqual(p.level, probes.OK)
        self.assertNotIn('unusable', p.summary)
        self.assertIn(f'{c.HOME}/orca/workspaces', [r[1].split(' (')[0] for r in p.rows])

    def test_an_unusable_reachable_root_warns(self):
        from omctl import net_probes as probes
        payload = self.orca_payload(workspace_roots=[
            {'profile': 'local-default', 'path': f'{c.HOME}/orca/workspaces',
             'source': 'client default', 'usable': False, 'in_use': False, 'reachable': True}])
        with patch.object(probes, 'capture', return_value=(0, payload)):
            self.assertEqual(probes.orca().level, probes.WARN)

    def test_usable_workspace_root_keeps_the_probe_clean(self):
        from omctl import net_probes as probes
        payload = self.orca_payload(workspace_roots=[
            {'profile': 'local-default', 'path': f'{c.HOME}/worktrees',
             'source': f'host override for {c.DEV_HOST}', 'usable': True, 'in_use': True}])
        with patch.object(probes, 'capture', return_value=(0, payload)):
            p = probes.orca()
        self.assertEqual(p.level, probes.OK)
        self.assertNotIn('workspace', p.summary)

    def test_real_failures_survive_a_partially_refused_report(self):
        from omctl import net_probes as probes
        payload = json.dumps({'checks': [{'level': 'FAIL', 'check': 'orca-workspace-writable', 'detail': 'bad'},
                                         {'level': 'NOT_TESTED', 'check': 'orca-isolation', 'detail': BUS}],
                              'not_tested': 1})
        with patch.object(probes, 'capture', return_value=(2, payload)):
            p = probes.doctor()
        self.assertEqual(p.level, probes.FAIL)
        self.assertIn('1 fail', p.summary)

    def test_a_reply_that_is_not_json_is_still_classified_as_refused(self):
        from omctl import net_probes as probes
        with patch.object(probes, 'capture', return_value=(1, BUS)):
            self.assertEqual(probes.doctor().level, probes.NA)

    LISTING = ('LOCAL\n{"expires_at": "2026-09-20T00:00:00Z", "id": "demo"}\nEDGE\n')

    @_gateway()
    def test_an_unreachable_edge_does_not_discard_the_local_previews(self):
        from omctl import net_probes as probes
        out = self.LISTING + _probes_edge_unavailable() + '\nThe edge appliance did not answer'
        with patch.object(probes, 'capture', return_value=(1, out)):
            p = probes.previews()
        self.assertEqual(p.level, probes.WARN)
        self.assertIn('1 local listed', p.summary)
        self.assertIn('gateway list could not be verified', p.summary)
        self.assertIn(('local', 'demo', '2026-09-20T00:00:00Z'), p.rows)

    @_gateway()
    def test_a_healthy_fleet_lists_both_halves(self):
        from omctl import net_probes as probes
        out = self.LISTING + '{"expires_at": "2026-09-20T00:00:00Z", "id": "demo"}\n{"id": "two"}'
        with patch.object(probes, 'capture', return_value=(0, out)):
            p = probes.previews()
        self.assertEqual(p.level, probes.INFO)
        self.assertEqual(p.summary, '1 local, 2 edge')

    @_gateway()
    def test_the_listing_the_preview_command_prints_is_the_listing_the_probes_read(self):
        import om_preview
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as d:
            reg = pathlib.Path(d)
            routes = {}
            for ident in ('one', 'two'):
                (reg / (ident + '.json')).write_text(json.dumps({'id': ident, 'expires_at': 'x'}, indent=2))
                routes[f'{ident}.{c.PREVIEW_DOMAIN}'] = {'kind': 'preview', 'expires_at': 2000000000}
            buf = io.StringIO()
            with patch.object(om_preview, 'LOCAL_REG', reg), patch.object(om_preview, 'require_host'), \
                 patch.object(om_preview, 'lock', lambda *a, **k: contextlib.nullcontext()), \
                 patch.object(om_preview, 'local_list', lambda: om_preview.local_main(['list'])), \
                 patch.object(om_preview, 'edge_routes', return_value=routes), \
                 patch('os.geteuid', return_value=os.getuid() or 1001), contextlib.redirect_stdout(buf):
                om_preview.deploy_main(['list'])
            out = buf.getvalue()
        with patch.object(probes, 'capture', return_value=(0, out)):
            p = probes.previews()
        self.assertEqual(p.summary, '2 local, 2 edge')

    def test_pending_activation_points_at_activate(self):
        from omctl import net_probes as probes
        payload = self.orca_payload(pending_activation={'staged_at': 't', 'generation': 'g'})
        with patch.object(probes, 'capture', return_value=(0, payload)):
            p = probes.orca()
        self.assertEqual(p.level, probes.WARN)
        self.assertTrue(any('orca activate apply' in str(r) for r in p.rows))
        self.assertFalse(any('restart' in str(r) for r in p.rows))

    def test_staged_time_is_local_for_people_but_source_is_unchanged(self):
        from om_core import local_time
        from omctl import net_probes as probes
        staged = '2026-09-27T09:27:29+00:00'
        payload = self.orca_payload(pending_activation={'staged_at': staged, 'generation': 'g'})
        with patch.object(probes, 'capture', return_value=(0, payload)):
            p = probes.orca()
        self.assertIn(local_time(staged), p.rows[-1][1])
        self.assertEqual(p.data['pending_activation']['staged_at'], staged)

    def test_admin_session_rows_display_local_time_without_rewriting_jsonl(self):
        from om_core import local_time
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            path = home / '.local/state/om/reports/admin-agent-sessions.jsonl'
            path.parent.mkdir(parents=True)
            timestamp = '2026-09-27T09:27:29+00:00'
            path.write_text(json.dumps({'event': 'start', 'ts': timestamp, 'repo': 'demo'}) + '\n')
            with patch.object(probes, 'HOME', home):
                self.assertEqual(probes.admin_sessions().rows[0][1], local_time(timestamp))
            self.assertIn(timestamp, path.read_text())

    def test_worktree_rows_report_the_branch_git_names(self):
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            for task in ('named', 'detached', 'plain'):
                (home / 'worktrees/demo' / task).mkdir(parents=True)
            (home / 'worktrees/demo/named/.git').write_text('gitdir: x')
            (home / 'worktrees/demo/detached/.git').write_text('gitdir: x')
            answers = {'named': (0, 'topic/explicit'), 'detached': (1, '')}
            with patch.object(probes, 'HOME', home), \
                 patch.object(probes, 'capture', side_effect=lambda argv, **k: answers[pathlib.Path(argv[2]).name]):
                rows = probes.tasks().rows
        self.assertEqual(rows, [('demo', 'detached', '(detached)'), ('demo', 'named', 'topic/explicit'),
                                ('demo', 'plain', '?')])


class RestrictedNetworkTests(unittest.TestCase):
    """What a context cannot read is not a remote outage; what an authorized one sees is not hidden."""

    # Exercise two distinct peers and mixed-case lookup even with a shorter inventory.
    _servers = {c.DEV_HOST.lower(), c.EDGE_HOST.lower()}
    if len(c.WORKSTATIONS) >= 2:
        clients = tuple(name.lower() for name in c.WORKSTATIONS[:2])
    else:
        _picked = []
        for _name in ('client-a', 'client-b', 'client-c', 'client-d'):
            if _name not in _servers:
                _picked.append(_name)
                if len(_picked) == 2:
                    break
        clients = tuple(_picked)
        del _picked, _name
    _taken = {*clients, *_servers}
    for _candidate in ('DESK2', 'EXTRA-CLIENT', 'AUX-CLIENT', 'WORKSTATION-3', 'PEER-3'):
        if _candidate.lower() not in _taken:
            extra_client = _candidate
            break
    del _servers, _taken, _candidate

    def test_workstation_reachability_uses_observed_addresses_without_credentials(self):
        from omctl import net_probes as probes
        peers = {name.lower(): {'online': True, 'ips': ['100.64.0.' + str(i)]}
                 for i, name in enumerate((*self.clients, self.extra_client), 1)}
        with patch.object(probes.socket, 'create_connection') as connect, \
             patch.object(probes, '_ssh_identity', side_effect=AssertionError('no credential inspection')), \
             patch.object(probes, '_run', side_effect=AssertionError('no SSH command')), \
             patch.object(probes, 'capture', side_effect=AssertionError('no alias or identity lookup')):
            for name, info in peers.items():
                p = probes.workstation(name.upper(), peers)
                connect.assert_called_with((info['ips'][0], 22), timeout=3)
                self.assertEqual(p.data['ip'], info['ips'][0])
                self.assertEqual(p.data['tcp22'], 'reachable')
                self.assertNotIn('hostname', p.data)
                self.assertNotIn('ssh', p.data)
                self.assertIn('TCP/22 reachable', p.summary)

    def test_workstation_closed_port_reports_tcp_reachability_only(self):
        from omctl import net_probes as probes
        with patch.object(probes.socket, 'create_connection', side_effect=OSError('closed')), \
             patch.object(probes, '_run', side_effect=AssertionError('no SSH command')), \
             patch.object(probes, 'capture', side_effect=AssertionError('no credential lookup')):
            p = probes.workstation(self.clients[1], {self.clients[1]: {'online': True, 'ips': ['198.51.100.16']}})
        self.assertEqual(p.data['tcp22'], 'unreachable')
        self.assertEqual(p.level, probes.WARN)
        self.assertNotIn('SSH', p.summary)

    def test_workstation_missing_address_or_offline_peer_never_guesses_an_endpoint(self):
        from omctl import net_probes as probes
        with patch.object(probes.socket, 'create_connection', side_effect=AssertionError('no TCP probe')), \
             patch.object(probes, '_run', side_effect=AssertionError('no SSH command')), \
             patch.object(probes, 'capture', side_effect=AssertionError('no credential lookup')):
            for peers in ({}, {self.clients[1]: {'online': True}},
                          {self.clients[1]: {'online': False, 'ips': ['198.51.100.16']}}):
                p = probes.workstation(self.clients[1], peers)
                self.assertEqual(p.data['tcp22'], 'untested')
                self.assertNotIn('ssh', p.data)
            self.assertIsNone(probes.workstation(self.clients[1], {}).data['ip'])

    @_gateway()
    def test_roster_snapshot_uses_no_legacy_workstation_credentials_and_never_probes_apps(self):
        from omctl import net_machines as machines, net_probes as probes
        roster = (*self.clients, self.extra_client)
        peers = {name.lower(): {'online': True, 'ips': [address]}
                 for name, address in zip(roster, ('198.51.100.10', '198.51.100.16', '198.51.100.22'), strict=True)}
        ordinary = ('context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                    'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources',
                    'previews', 'edge_checks')
        with patch.object(machines, 'WORKSTATIONS', roster), \
             patch.object(probes, 'tailscale', return_value=probes.Probe('tailnet', probes.OK, 'ok', data={'peers': peers})), \
             patch.multiple(probes, **{name: lambda *a, **k: probes.Probe('mock', probes.OK, 'ok') for name in ordinary}), \
             patch.object(probes, 'workstation_probe', side_effect=AssertionError('legacy credentials stay unused')), \
             patch.object(probes, '_ssh_identity', side_effect=AssertionError('no credential inspection')), \
             patch.object(probes, '_run', side_effect=AssertionError('no SSH command')), \
             patch.object(probes, 'capture', side_effect=AssertionError('no alias lookup')), \
             patch.object(probes.socket, 'create_connection') as connect:
            fleet = machines.fleet()
            machines.snapshot(fleet, True)
        self.assertEqual({m.name for m in fleet.values() if m.kind == 'client'}, {*self.clients, self.extra_client.lower()})
        self.assertEqual([call.args[0] for call in connect.call_args_list],
                         [('198.51.100.10', 22), ('198.51.100.16', 22), ('198.51.100.22', 22)])
        for name in peers:
            self.assertEqual(fleet[name].probes[name].data['tcp22'], 'reachable')
            self.assertNotIn('hostname', fleet[name].probes[name].data)
        self.assertEqual(set(fleet), {c.DEV_HOST, c.EDGE_HOST, *peers})

    def test_unavailable_tailnet_and_missing_roster_members_stay_not_tested(self):
        from omctl import net_machines as machines, net_probes as probes
        ordinary = ('context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                    'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources',
                    'previews', 'edge_checks')
        observed_offline = {self.clients[1]: {'online': False, 'ips': ['198.51.100.16']}}
        for level, peers in ((probes.FAIL, observed_offline), (probes.NA, observed_offline),
                             (probes.OK, {}), (probes.OK, observed_offline)):
            with self.subTest(level=level, peers=peers), \
                 patch.object(machines, 'WORKSTATIONS', self.clients), \
                 patch.object(probes, 'tailscale', return_value=probes.Probe('tailnet', level, 'status', data={'peers': peers})), \
                 patch.multiple(probes, **{name: lambda *a, **k: probes.Probe('mock', probes.OK, 'ok') for name in ordinary}), \
                 patch.object(probes.socket, 'create_connection', side_effect=AssertionError('no TCP probe')), \
                 patch.object(probes, 'capture', side_effect=AssertionError('no SSH probe')):
                fleet = machines.fleet()
                for _ in range(3):
                    for machine in fleet.values():
                        machine.link.next_try = 0
                    machines.snapshot(fleet, True)
                self.assertEqual(fleet[self.clients[0]].link.state, machines.NOT_TESTED)
                self.assertEqual(fleet[self.clients[0]].probes[self.clients[0]].level, probes.NA)
                self.assertEqual(fleet[self.clients[1]].link.state,
                                 machines.DOWN if level == probes.OK and peers else machines.NOT_TESTED)

    def ssh(self, config):
        from omctl import net_probes as probes
        d = tempfile.TemporaryDirectory()
        home = pathlib.Path(d.name)
        if config is not None:
            (home / '.ssh').mkdir()
            (home / '.ssh/config').write_text(config)
        return d, patch.object(probes, 'HOME', home)

    @_gateway()
    def test_a_rejected_key_in_an_owner_context_is_a_real_edge_failure(self):
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            key = root / 'gateway_id'
            key.write_text('not-read-by-probe\n', encoding='utf-8')
            for name, text in (
                ('space', f'Host gateway\n  HostName 198.51.100.48\n  IdentityFile {key}\n'),
                ('equals', f'Host gateway\n  HostName=198.51.100.48\n  IdentityFile={key}\n'),
                ('spaced-equals', f'Host gateway\n  HostName = 198.51.100.48\n  IdentityFile = {key}\n'),
                ('quoted-host', f'Host "gateway"\n  HostName 198.51.100.48\n  IdentityFile "{key}"\n'),
            ):
                cfg = root / f'{name}.conf'
                cfg.write_text(text, encoding='utf-8')
                with self.subTest(form=name), \
                        patch.object(probes, 'EDGE_SSH_CONFIG', cfg), \
                        patch.object(probes, 'edge_call', side_effect=ValueError('Permission denied (publickey).')):
                    p = probes.edge_checks()
                    self.assertEqual(p.level, probes.FAIL)
                    self.assertEqual(p.summary, 'the gateway did not answer')
                    self.assertNotIn(str(key), p.summary)
            cfg = root / 'space.conf'
            with patch.object(probes, 'EDGE_SSH_CONFIG', cfg), \
                    patch.object(probes, 'edge_call', side_effect=OSError('ssh missing')):
                p_local = probes.edge_checks()
            self.assertEqual(p_local.level, probes.NA)
            with patch.object(probes, 'EDGE_SSH_CONFIG', cfg), \
                    patch.object(probes, 'edge_call', return_value={
                        'version': '1.0.0', 'nginx_config_valid': False, 'nginx_running': True,
                        'renewal': {'last_success': 1, 'active': True}, 'expiry': {'last_success': 1, 'active': True},
                        'certificates': [], 'wildcard_expires_at': 4102444800,
                        'kernel_restart_pending': False, 'firewall_loaded': True,
                    }):
                p_bad = probes.edge_checks()
            self.assertEqual(p_bad.level, probes.FAIL)
            self.assertIn(('fail', 'nginx', ''), p_bad.rows)

    @_gateway()
    def test_no_identity_here_means_the_edge_was_not_inspected(self):
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            d, home = self.ssh('Host gateway\n')
            missing_cfg = root / 'missing.conf'
            readable_key = root / 'other_key'
            readable_key.write_text('not-read-by-probe\n', encoding='utf-8')
            unreadable_key = root / 'secret_key'
            unreadable_key.write_text('unused\n', encoding='utf-8')
            unreadable_key.chmod(0o000)
            try:
                bad_key_cfg = root / 'bad-key.conf'
                bad_key_cfg.write_text(f'Host gateway\n  HostName 198.51.100.48\n  IdentityFile {unreadable_key}\n',
                                       encoding='utf-8')
                no_host_cfg = root / 'no-host.conf'
                no_host_cfg.write_text(f'Host other\n  HostName 198.51.100.48\n  IdentityFile {readable_key}\n',
                                       encoding='utf-8')
                no_hostname_cfg = root / 'no-hostname.conf'
                no_hostname_cfg.write_text(f'Host gateway\n  IdentityFile {readable_key}\n', encoding='utf-8')
                match_boundary_cfg = root / 'match-boundary.conf'
                match_boundary_cfg.write_text(
                    f'Host gateway\n  HostName 198.51.100.48\nMatch all\n  IdentityFile={readable_key}\n',
                    encoding='utf-8')
                with d, home:
                    for cfg in (missing_cfg, bad_key_cfg, no_host_cfg, no_hostname_cfg, match_boundary_cfg):
                        with self.subTest(cfg=cfg.name), \
                                patch.object(probes, 'EDGE_SSH_CONFIG', cfg), \
                                patch.object(probes, 'edge_call', side_effect=ValueError('Permission denied')):
                            p = probes.edge_checks()
                            self.assertEqual(p.level, probes.NA)
            finally:
                unreadable_key.chmod(0o600)

    def test_workstation_acceptance_is_not_tested_without_an_identity(self):
        from omctl import net_probes as probes
        d, home = self.ssh(None)

        class Port:
            def __enter__(self): return self
            def __exit__(self, *a): return False
        roster = c.WORKSTATIONS or ('fixture-client',)
        with d, home, patch.object(probes, 'WORKSTATIONS', roster), \
             patch.object(probes.socket, 'create_connection', return_value=Port()), \
             patch.object(probes, 'capture', side_effect=AssertionError('no ssh without an identity')):
            p = probes.workstation_probe({roster[0].lower(): {'online': True, 'ips': ['198.51.100.10']}})
        acceptance = [r for r in p.rows if r[0] == 'acceptance'][0][1]
        self.assertIn('not tested', acceptance)
        self.assertNotIn('FAILED', acceptance)

    @_gateway()
    def test_gateway_checks_under_sudo_report_not_tested_and_name_unprivileged_command(self):
        import om_doctor as doctor
        from omctl import net_probes as probes

        with patch('om_core.os.geteuid', return_value=0), \
                patch.object(probes, 'edge_call', side_effect=AssertionError('must not probe gateway as root')):
            p = probes.edge_checks()
        self.assertEqual(p.level, probes.NA)
        self.assertIn('omctl net status', p.summary)
        self.assertIn('without sudo', p.summary)

        def no_edge(*a, **kw):
            raise AssertionError('must not probe gateway as root')

        mocked_doctor = dict(
            capture=lambda *a, **kw: (1, ''),
            privileged=list,
            deferred_rows=lambda: [],
            standalone_acceptance=lambda: ('INFO', 'mocked'),
            tool_rows=lambda *a: [],
            install_row=lambda *a: ('INFO', 'install', 'mocked'),
            records=lambda *a: [],
            oom_row=lambda *a, **kw: ('INFO', 'oom', 'mocked'),
            node_row=lambda *a, **kw: ('INFO', 'node', 'mocked'),
            edge_call=no_edge,
        )
        with patch('om_core.os.geteuid', return_value=0), \
                patch.multiple(doctor, **mocked_doctor), \
                patch('om_network.query', return_value={'healthy': True}), \
                patch('om_toolchain.observe', return_value={'state': 'unknown', 'reason': 'mocked'}), \
                patch('om_tailnet.firewall', return_value={'status': 'NOT_TESTED', 'detail': 'mocked'}), \
                patch('om_tailnet.listener', return_value={'status': 'NOT_TESTED', 'detail': 'mocked'}), \
                patch('om_orca.status', return_value={'service': {}, 'errors': [], 'context': None, 'inspected': False,
                                                      'pending_activation': None, 'detail': 'mocked', 'scope': 'mocked'}), \
                patch('om_projects.audit', return_value=[]), \
                patch('om_hermes.doctor_rows', return_value=[]), \
                patch('om_browser.doctor_rows', return_value=[]), \
                patch('om_orca_restart.baseline_row', return_value=None):
            rows = doctor.check_rows(edge=True)
        edge_rows = [r for r in rows if r['check'] == 'edge:reachable']
        self.assertEqual(len(edge_rows), 1)
        self.assertEqual(edge_rows[0]['level'], 'NOT_TESTED')
        self.assertIn('omctl host check --edge', edge_rows[0]['detail'])
        self.assertIn('without sudo', edge_rows[0]['detail'])


class TaskStateTests(unittest.TestCase):
    def test_tasks_carry_their_working_state(self):
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            for task in ('clean', 'dirty', 'broken', 'bare'):
                (home / 'worktrees/demo' / task).mkdir(parents=True)
                if task != 'bare':
                    (home / 'worktrees/demo' / task / '.git').write_text('gitdir: x')
            status = {'clean': (0, ''), 'dirty': (0, ' M a\n?? b'), 'broken': (128, 'fatal: not a git repository')}

            def git(argv, **k):
                task = pathlib.Path(argv[2]).name
                return (0, 'agent/' + task) if argv[3] == 'symbolic-ref' else status[task]
            with patch.object(probes, 'HOME', home), patch.object(probes, 'capture', side_effect=git):
                p = probes.tasks()
        states = {d['task']: (d['state'], d['changes']) for d in p.data}
        self.assertEqual(states, {'clean': ('clean', 0), 'dirty': ('dirty', 2), 'broken': ('uninspectable', None),
                                  'bare': ('uninspectable', None)})
        self.assertEqual(len(p.rows[0]), 3, 'rows keep their three columns')
        self.assertIn('1 dirty', p.summary)

    def test_tasks_leave_a_stale_linked_worktree_index_untouched(self):
        from omctl import net_probes as probes
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            repo = home / 'repo'
            task = home / 'worktrees/demo/clean'
            task.parent.mkdir(parents=True)

            def git(*args):
                subprocess.run(['git', *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            git('init', '--quiet', str(repo))
            (repo / 'sample').write_text('unchanged\n')
            git('-C', str(repo), 'add', 'sample')
            git('-C', str(repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'fixture')
            git('-C', str(repo), 'worktree', 'add', '--quiet', '--detach', str(task), 'HEAD')

            sample = task / 'sample'
            stamp = sample.stat().st_mtime_ns + 2_000_000_000
            os.utime(sample, ns=(stamp, stamp))
            index = repo / '.git/worktrees/clean/index'
            before = index.stat()
            with patch.object(probes, 'HOME', home):
                result = probes.tasks()
            after = index.stat()

        self.assertEqual(result.data[0]['state'], 'clean')
        self.assertEqual(result.data[0]['changes'], 0)
        for field in ('st_uid', 'st_gid', 'st_mode', 'st_ino', 'st_mtime_ns'):
            with self.subTest(field=field):
                self.assertEqual(getattr(after, field), getattr(before, field))


class WorkspaceConditionTests(unittest.TestCase):
    def machine_with(self, roots):
        from omctl import net_machines as machines, net_probes as probes
        m = machines.fleet()
        m[c.DEV_HOST].probes['orca'] = probes.Probe(
            'orca', probes.FAIL, 's', [],
            {'inspected': True, 'service': {'ActiveState': 'active'}, 'errors': [],
             'pending_activation': None, 'workspace_roots': roots})
        return m

    def test_condition_raised_only_when_content_is_stranded(self):
        from omctl import net_machines as machines
        conds = machines.conditions(self.machine_with(
            [{'profile': 'local-default', 'path': f'{c.HOME}/orca/workspaces',
              'source': 'client default', 'usable': False, 'in_use': True}]))
        self.assertIn('orca-workspace-unwritable', [c['id'] for c in conds])

    def test_no_condition_for_an_unused_local_default(self):
        from omctl import net_machines as machines
        conds = machines.conditions(self.machine_with(
            [{'profile': 'local-default', 'path': f'{c.HOME}/orca/workspaces',
              'source': 'client default', 'usable': False, 'in_use': False}]))
        self.assertNotIn('orca-workspace-unwritable', [c['id'] for c in conds])

    def test_no_condition_when_root_is_usable(self):
        from omctl import net_machines as machines
        conds = machines.conditions(self.machine_with(
            [{'profile': 'local-default', 'path': f'{c.HOME}/worktrees',
              'source': f'host override for {c.DEV_HOST}', 'usable': True, 'in_use': True}]))
        self.assertNotIn('orca-workspace-unwritable', [c['id'] for c in conds])

    def test_tool_prefers_sibling_kit_bin(self):
        from omctl import net_probes as probes
        self.assertEqual(probes.tool('omctl'), str(ROOT / 'kit/bin/omctl'))
        self.assertTrue(probes.tool('no-such-tool').startswith('/usr/local/lib/om/bin/'),
                        'the fallback must be the installed tree, not a retiring alias')

    def test_kit_drift_condition_comes_from_the_lifecycle_integrity_verdict(self):
        from omctl import net_machines as machines, net_probes as probes
        fleet = machines.fleet()
        dev = fleet[c.DEV_HOST]
        dev.probes['lifecycle'] = probes.Probe('lifecycle', probes.FAIL, 's', data={
            'release': {'integrity': 'FAIL', 'failures': ['Installed source drift: lib/x.py']}})
        conds = [c for c in machines.conditions(fleet) if c['id'] == 'kit-drift']
        self.assertEqual(len(conds), 1); self.assertIn('lib/x.py', conds[0]['detail'])
        dev.probes['lifecycle'] = probes.Probe('lifecycle', probes.OK, 's', data={'release': {'integrity': 'PASS', 'failures': []}})
        self.assertEqual([c for c in machines.conditions(fleet) if c['id'] == 'kit-drift'], [])

    def test_workspace_findings_become_the_right_conditions(self):
        from omctl import net_machines as machines, net_probes as probes
        fleet = machines.fleet()
        dev = fleet[c.DEV_HOST]
        dev.probes['projects-check'] = probes.Probe('projects-check', probes.WARN, '', data={
            'schema_version': 2, 'summary': {}, 'findings': [
                {'id': 'orca-workspace-policy', 'domain': 'runtime_policy', 'status': 'DRIFT', 'detail': 'd', 'subject': '', 'blocks': [], 'repairable_by': ''},
                {'id': 'unexpected-home-entry', 'domain': 'layout', 'status': 'FAIL', 'detail': f'{c.HOME}/x', 'subject': f'{c.HOME}/x', 'blocks': [], 'repairable_by': ''},
                {'id': 'orca-policy-activation', 'domain': 'runtime_policy', 'status': 'WARN', 'detail': 'pending', 'subject': '', 'blocks': [], 'repairable_by': ''},
                {'id': 'git-in-tool-state', 'domain': 'advisory', 'status': 'WARN', 'detail': 'x', 'subject': '', 'blocks': [], 'repairable_by': ''}]})
        conds = {x['id'] for x in machines.conditions(fleet)}
        self.assertIn('workspace-policy-drift', conds); self.assertIn('workspace-violation', conds)
        self.assertEqual(len([x for x in machines.conditions(fleet) if x['id'].startswith('workspace')]), 2,
                         'advisories and pending activation are not workspace conditions')

    def test_conditions_from_snapshot(self):
        from omctl import net_machines as machines, net_probes as probes
        fleet = machines.fleet()
        dev = fleet[c.DEV_HOST]
        dev.probes['orca'] = probes.Probe('orca', probes.WARN, 'inactive', data={
            'inspected': True, 'service': {'ActiveState': 'inactive'}, 'errors': []})
        dev.probes['projects'] = probes.Probe('projects', probes.WARN, '', data=[
            {'repo': 'demo-shop', 'state': 'MISSING', 'path': 'x'}])
        conds = machines.conditions(fleet)
        ids = {x['id'] for x in conds}
        self.assertIn('orca-inactive', ids)
        self.assertIn('workspace-missing-dir', ids)

    def test_gateway_enabled_fleet_keeps_edge_machine_and_probes(self):
        from omctl import net_machines as machines, net_probes as probes
        ok_probe = probes.Probe('stub', probes.OK, 'ok', data={})
        edge_probe = probes.Probe('edge', probes.WARN, 'nginx down',
                                  data={'link': 'up', 'checks': {'nginx-active': '1', 'tls-renewal': '0', 'expiry': '0'}})
        other = ('tailscale', 'context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                 'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources', 'previews', 'workstation')
        with _gateway():
            fleet = machines.fleet()
            self.assertIn(c.EDGE_HOST, fleet)
            self.assertEqual(fleet[c.EDGE_HOST].kind, 'ssh')
            with contextlib.ExitStack() as stack:
                for name in other:
                    stack.enter_context(patch.object(probes, name, return_value=ok_probe))
                edge_call = stack.enter_context(patch.object(probes, 'edge_checks', return_value=edge_probe))
                machines.snapshot(fleet, None)
            edge_call.assert_called_once()
            conds = machines.conditions(fleet)
            self.assertIn({'id': 'edge-nginx-down', 'machine': c.EDGE_HOST, 'detail': 'nginx not active'}, conds)

    def test_gateway_free_fleet_omits_edge_machine_and_probes(self):
        from omctl import net_machines as machines, net_probes as probes
        ok_probe = probes.Probe('stub', probes.OK, 'ok', data={})
        other = ('tailscale', 'context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                 'orca_clients', 'lifecycle', 'dns', 'internet', 'agents', 'resources', 'previews', 'workstation')
        named_host = c.EDGE_HOST or 'gateway-fixture'
        for enabled, edge_host in ((False, ''), (False, named_host), (True, '')):
            with self.subTest(enabled=enabled, edge_host=edge_host), _gateway(enabled, edge_host):
                fleet = machines.fleet()
                self.assertIn(c.DEV_HOST, fleet)
                self.assertNotIn('', fleet)
                self.assertNotIn(named_host, fleet)
                self.assertFalse(any(m.kind == 'ssh' for m in fleet.values()))
                with contextlib.ExitStack() as stack:
                    for name in other:
                        stack.enter_context(patch.object(probes, name, return_value=ok_probe))
                    edge_call = stack.enter_context(patch.object(probes, 'edge_checks', return_value=ok_probe))
                    machines.snapshot(fleet, None)
                edge_call.assert_not_called()
                conds = machines.conditions(fleet)
                self.assertFalse(any(c['id'].startswith(('edge-', 'gateway-')) for c in conds))


class ReportTests(unittest.TestCase):
    def test_headless_report_waits_for_a_completed_auth_answer(self):
        from omctl import net_machines as machines, net_probes as probes, net_report as report
        result = probes.Probe('auth', probes.FAIL, 'required provider missing')
        ctx = probes.Probe('context', probes.INFO, 'owner', data={'owner': True})
        with patch.object(probes, 'context', return_value=ctx), \
             patch.object(machines, 'snapshot', return_value=[]), \
             patch.object(probes, 'auth', return_value=result) as check:
            fleet, _, conds, owner = report.gather()
        self.assertIs(fleet[c.DEV_HOST].probes['auth'], result)
        self.assertTrue(owner)
        self.assertIn('auth-unhealthy', [c['id'] for c in conds])
        check.assert_called_once()

    def test_snapshot_internet_check_is_visible_in_headless_status(self):
        from omctl import net_machines as machines, net_probes as probes, net_report as report
        fleet = machines.fleet()
        internet = probes.Probe('internet', probes.OK, 'dev outbound HTTPS reachable')
        other = ('tailscale', 'context', 'doctor', 'projects_check', 'projects', 'tasks', 'orca',
                 'orca_clients', 'lifecycle', 'dns', 'agents', 'resources', 'previews', 'auth',
                 'edge_checks', 'workstation')
        with patch.multiple(probes, **{name: lambda *args, **kwargs: probes.Probe('mock', probes.OK, 'ok')
                                       for name in other}), patch.object(probes, 'internet', return_value=internet) as check:
            machines.snapshot(fleet, True)
        check.assert_called_once_with()
        self.assertIs(fleet[c.DEV_HOST].probes['internet'], internet)
        reported = report.payload(fleet, probes.Probe('context', probes.INFO, 'owner'), [], True)
        self.assertIn(internet.as_dict(), reported['machines'][c.DEV_HOST]['probes'])

    @_gateway()
    def test_render_smoke(self):
        from omctl import net_machines as machines, net_probes as probes, net_report as report
        fleet = machines.fleet()
        ctx = probes.Probe('context', probes.NA, 'ORCA CONFINED — ACTIVATION PENDING', data={'owner': False})
        text = report.render(fleet, ctx, [{'id': 'x', 'detail': 'y'}], owner=False)
        self.assertIn('read-only observer', text)
        self.assertIn(c.EDGE_HOST, text)
        self.assertIn('not inspectable', text)


if __name__ == '__main__':
    unittest.main()
