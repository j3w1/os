"""Ordinary CLI routing and protected input, mocked; no host or broker is contacted."""
import support
import io
import json
import unittest
from unittest.mock import Mock, patch

import om_pm_cli
import om_secrets as s
import om_vault_api as api
import om_vault_cli as cli
from test_vault import TARGET, VALUE


class CliTests(unittest.TestCase):
    def run_cli(self, argv, result=None, error=None, raw=b'', tty=False):
        stdin = Mock(buffer=io.BytesIO(raw)); stdin.isatty.return_value = tty
        if result is None:
            result = {'target': TARGET, 'op': 'create', 'code': None, 'complete': True, 'items': []}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(s, 'require_host'), patch.object(api, 'call', return_value=result, side_effect=error) as call, \
                patch('sys.stdin', stdin), patch('sys.stdout', out), patch('sys.stderr', err), \
                patch.object(cli.resource, 'setrlimit'):
            try:
                status = s.main(argv)
            except SystemExit as e:
                status = e.code
        return status, out.getvalue(), err.getvalue(), call

    def test_ordinary_default_tree_and_explicit_password_manager_routing(self):
        for args, request in ((['tree'], {'operation': 'vault.tree'}),
                (['tree', api.DOMAINS[0], 'dev', '--json'], {'operation': 'vault.tree', 'domain': api.DOMAINS[0], 'environment': 'dev'})):
            status, out, _, call = self.run_cli(args)
            self.assertEqual(status, 0); self.assertEqual(call.call_args.args[0], request)
            self.assertEqual(json.loads(out)['target'], TARGET)
        for verb in ('tree', 'set'):
            with patch.object(s, 'require_host'), patch.object(om_pm_cli, 'main', return_value=17) as pm:
                args = ['password-manager-dev'] + (['EXAMPLE_DEMO_PASSWORD'] if verb == 'set' else [])
                self.assertEqual(s.main([verb, *args]), 17)
                pm.assert_called_once_with(verb, args)

    def test_flag_first_and_target_first_routing_skips_option_values(self):
        for alias in s.PM_ALIASES:
            for verb, options, target in (('tree', ['--json'], [alias]),
                    ('tree', ['--label', 'fixture'], [alias]),
                    ('set', ['--stdin', '--expect-version', '1'], [alias, 'EXAMPLE_DEMO_PASSWORD']),
                    ('set', ['--wait', '0', '--json'], [alias, 'EXAMPLE_DEMO_PASSWORD'])):
                for words in (options + target, target + options):
                    with self.subTest(verb=verb, words=words), patch.object(s, 'require_host'), \
                            patch.object(om_pm_cli, 'main', return_value=17) as pm, \
                            patch.object(cli, 'main') as ordinary:
                        self.assertEqual(s.main([verb, *words]), 17)
                        pm.assert_called_once_with(verb, words)
                        ordinary.assert_not_called()
            for verb, target in (('tree', [api.DOMAINS[0]]), ('set', [TARGET]), ('set', ['fixture', alias])):
                for options in (['--label', alias], ['--label=' + alias], ['--expect-version', alias],
                                ['--target', alias]):
                    for words in (options + target, target + options):
                        with self.subTest(verb=verb, words=words), patch.object(s, 'require_host'), \
                                patch.object(om_pm_cli, 'main') as pm, patch.object(cli, 'main', return_value=19) as ordinary:
                            self.assertEqual(s.main([verb, *words]), 19)
                            ordinary.assert_called_once_with(verb, words)
                            pm.assert_not_called()

    def test_flag_first_pm_set_plan_does_not_consume_input(self):
        with patch.object(s, 'require_host'), patch.object(om_pm_cli, 'bound'), \
                patch.object(om_pm_cli, 'caller', return_value='owner'), patch.object(om_pm_cli, 'read_value') as read, \
                patch('sys.stdout', new_callable=io.StringIO):
            for alias in s.PM_ALIASES:
                self.assertEqual(s.main(['set', '--stdin', '--expect-version', '1', alias, 'EXAMPLE_DEMO_PASSWORD']), 0)
            read.assert_not_called()

    def test_pm_guidance_names_its_tree_and_ordinary_tree_remains_plain(self):
        from pathlib import Path
        for code in ('conflict', 'unknown_outcome', 'unresolved_unknown'):
            self.assertIn('omctl secrets tree password-manager', s.MESSAGES[code])
        guide = (Path(__file__).resolve().parents[1] / 'docs/secure/SECRETS.md').read_text()
        pm_guide = guide[guide.index('## Password Manager'):]
        self.assertNotIn('`secrets tree`', pm_guide)
        self.assertNotIn('`secrets tree --json`', pm_guide)
        self.assertIn('omctl secrets tree --json', guide)

    def test_partial_tree_nonzero_and_same_content(self):
        tree = {'schema': api.TREE_SCHEMA, 'complete': False, 'partial': [{'reason': 'denied'}], 'domains': []}
        one = self.run_cli(['tree'], result=tree)
        two = self.run_cli(['tree', '--json'], result=tree)
        self.assertEqual(one[0], 1); self.assertEqual(two[0], 1)
        self.assertIn('OS secrets (live tree)', one[1])
        self.assertEqual(json.loads(one[1].splitlines()[1]), {k: value for k, value in json.loads(two[1]).items() if k != 'domains'})

    def test_human_tree_escapes_unaddressable_provider_names_without_losing_json_metadata(self):
        path = '/unaddressable' + chr(27) + '[2J'
        name = 'EXAMPLE' + chr(10) + chr(0x202e) + 'KEY'
        key = {'key': name, 'path': path, 'addressable': False, 'ops': [], 'target_ref': None}
        tree = {'schema': api.TREE_SCHEMA, 'complete': True, 'domains': [{'domain': api.DOMAINS[0],
                'environments': [{'environment': 'dev', 'folders': [{'path': path, 'keys': 1}], 'keys': [key]}]}]}
        human = self.run_cli(['tree'], result=tree)
        machine = self.run_cli(['tree', '--json'], result=tree)
        self.assertEqual(human[0], 0)
        self.assertNotIn(chr(27), human[1])
        self.assertNotIn(chr(0x202e), human[1])
        self.assertIn(json.dumps(name, ensure_ascii=True), human[1])
        self.assertIn(json.dumps(path, ensure_ascii=True), human[1])
        self.assertEqual(json.loads(machine[1])['domains'][0]['environments'][0]['keys'][0], key)

    def test_every_target_form_plans_without_input(self):
        for words, fields in (([TARGET], {'target': TARGET}), (['--target', api.target_ref(TARGET)], {'target_ref': api.target_ref(TARGET)}),
                              (['fixture', 'FIXTURE'], {'alias': 'fixture', 'name': 'FIXTURE'})):
            for verb in ('create', 'set', 'delete'):
                with self.subTest(verb=verb, words=words), patch.object(cli, 'input_value') as read:
                    status, out, _, call = self.run_cli([verb, *words])
                    self.assertEqual(status, 0)
                    self.assertEqual(call.call_args.args[0], {'operation': 'vault.plan', 'op': verb, **fields})
                    read.assert_not_called(); self.assertIn(cli.NO_ADMISSION, out)
                    if verb == 'delete':
                        self.assertIn(cli.NO_REVOCATION, out)

    def test_stdin_exact_bytes_and_options_only_on_apply(self):
        value = ' P@ss-1\n${LITERAL}\n'
        for verb in ('create', 'set'):
            args = [verb, TARGET, '--stdin', '--acknowledge-unknown', '--expect-version', '0', '--label', 'fixture-ref']
            if verb == 'create':
                args += ['--create-folders']
            args += ['apply']
            status, out, err, call = self.run_cli(args, raw=value.encode())
            self.assertEqual(status, 0, err)
            request = call.call_args.args[0]
            self.assertEqual(api.value_from_b64(request['value_b64']), value)
            self.assertEqual(request['operation'], 'vault.' + verb)
            self.assertTrue(request['acknowledge_unknown']); self.assertEqual(request['expected_version'], 0)
            self.assertEqual(request['label'], 'fixture-ref')
            self.assertNotIn(value, out + err)

    def test_hidden_prompt_twice_and_mismatch_refused_without_call(self):
        with patch.object(cli.getpass, 'getpass', side_effect=[VALUE, VALUE]) as prompt:
            status, out, err, call = self.run_cli(['create', TARGET, 'apply'], tty=True)
            self.assertEqual(status, 0, err); self.assertEqual(prompt.call_count, 2)
            self.assertEqual(api.value_from_b64(call.call_args.args[0]['value_b64']), VALUE)
            self.assertNotIn(VALUE, out + err)
        with patch.object(cli.getpass, 'getpass', side_effect=[VALUE, 'synthetic-other']):
            status, out, err, call = self.run_cli(['set', TARGET, 'apply'], tty=True)
            self.assertEqual(status, 3); call.assert_not_called(); self.assertNotIn(VALUE, out + err)

    def test_absent_input_utf8_nul_empty_and_limit_refusals(self):
        for raw in (b'', b'\xff', b'fixture\x00value', b'x' * (api.MAX_VALUE + 1)):
            status, out, err, call = self.run_cli(['create', TARGET, '--stdin', 'apply'], raw=raw)
            self.assertEqual(status, 3); call.assert_not_called()
            self.assertNotIn('fixture\x00value', out + err)
        status, _, err, call = self.run_cli(['create', TARGET, 'apply'])
        self.assertEqual(status, 3); call.assert_not_called()
        self.assertEqual(err.strip(), api.MESSAGES['unknown_target'])

    def test_every_refusal_fixed_text_and_unknown_outcome_exit(self):
        for code in api.CODES:
            with self.subTest(code=code):
                status, out, err, _ = self.run_cli(['tree'], error=s.Coded(code, VALUE))
                self.assertEqual(status, 4 if code in ('unknown_outcome', 'readback_mismatch') else 3)
                self.assertEqual(err.strip(), api.MESSAGES[code]); self.assertNotIn(VALUE, out + err)

    def test_write_uncertainty_exit_codes_and_definite_controls(self):
        for op in ('create', 'set', 'delete', 'restore'):
            words = (['recover', 'v0123456789abcdef'] if op == 'restore' else
                     [op, TARGET, *(['--stdin'] if op in ('create', 'set') else [])])
            for code in ('unknown_outcome', 'readback_mismatch', 'refused', 'conflict', 'rate_limited',
                         'unavailable', 'unresolved_unknown'):
                with self.subTest(op=op, code=code), \
                        patch.object(cli, 'input_value', return_value=api.to_b64(VALUE)):
                    status, out, err, call = self.run_cli([*words, 'apply'], error=s.Coded(code))
                    self.assertEqual(status, 4 if code in ('unknown_outcome', 'readback_mismatch') else 3)
                    self.assertEqual(call.call_args.args[0]['operation'], 'vault.' + op)
                    self.assertEqual(err.strip(), api.MESSAGES[code])
                    for private in (VALUE, api.to_b64(VALUE)):
                        self.assertFalse(private in out + err)
            with self.subTest(op=op, mode='plan'), patch.object(cli, 'input_value') as read:
                status, out, err, call = self.run_cli(words, result={'code': 'conflict'})
                self.assertEqual(status, 3)
                self.assertEqual(call.call_args.args[0]['operation'], 'vault.plan')
                self.assertEqual(call.call_args.args[0]['op'], op)
                self.assertNotIn('value_b64', call.call_args.args[0])
                read.assert_not_called()

    def test_plan_code_refuses_without_value(self):
        with patch.object(cli, 'input_value') as read:
            status, _, err, _ = self.run_cli(['set', TARGET], result={'code': 'not_granted'})
            self.assertEqual(status, 3); self.assertEqual(err.strip(), api.MESSAGES['not_granted'])
            read.assert_not_called()

    def test_recovery_list_restore_plan_apply_and_purge(self):
        item = 'v0123456789abcdef'
        for args, request in ((['recover'], {'operation': 'vault.recovery'}),
                (['recover', api.DOMAINS[0], '--json'], {'operation': 'vault.recovery', 'domain': api.DOMAINS[0]}),
                (['recover', item], {'operation': 'vault.plan', 'op': 'restore', 'item': item}),
                (['recover', item, '--acknowledge-unknown', '--expect-version', '2', 'apply'],
                 {'operation': 'vault.restore', 'item': item, 'acknowledge_unknown': True, 'expected_version': 2}),
                (['recover', 'purge', item, 'apply'], {'operation': 'vault.purge', 'items': [item]})):
            with self.subTest(args=args):
                status, _, err, call = self.run_cli(args)
                self.assertEqual(status, 0, err); self.assertEqual(call.call_args.args[0], request)
        status, out, err, call = self.run_cli(['recover', 'purge', item], result={'items': [{'id': item}]})
        self.assertEqual(status, 0, err)
        self.assertEqual(call.call_args.args[0], {'operation': 'vault.recovery'})
        self.assertIn('plan', out)

    def test_unexpected_argument_never_echoed_and_ambiguous_target_refused(self):
        for args in (['set', TARGET, '--value', VALUE, 'apply'], ['delete', TARGET, '--recursive', VALUE, 'apply']):
            status, out, err, call = self.run_cli(args)
            self.assertEqual(status, 2); self.assertNotIn(VALUE, out + err); call.assert_not_called()
        status, _, err, call = self.run_cli(['create', TARGET, '--target', api.target_ref(TARGET)])
        self.assertEqual(status, 3); self.assertEqual(err.strip(), api.MESSAGES['ambiguous']); call.assert_not_called()

    def test_domain_routes_to_root_setup(self):
        import om_secrets_setup
        with patch.object(s, 'require_host'), patch.object(om_secrets_setup, 'main', return_value=13) as setup:
            args = ['domain', api.DOMAINS[0], '--environments', 'dev,prod', '--writable', 'yes']
            self.assertEqual(s.main(args), 13); setup.assert_called_once_with(args)

    def test_real_registry_accepts_all_forms(self):
        from omctl import cli as devbox
        for words in (['create', '--target', api.target_ref(TARGET)], ['set', 'fixture', 'FIXTURE'],
                      ['delete', TARGET], ['recover'], ['recover', 'purge', 'v0123456789abcdef'],
                      ['tree', api.DOMAINS[0], 'dev', '--json']):
            with self.subTest(words=words), patch.object(devbox, 'detect_role', return_value='dev'), \
                    patch.object(s, 'require_host'), patch.object(api, 'call', return_value={'code': None, 'complete': True,
                                                                                         'items': [{'id': 'v0123456789abcdef'}]}), \
                    patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                self.assertEqual(devbox.run(['secrets', *words]), 0)


if __name__ == '__main__':
    unittest.main()
