"""Mocked retirement contracts and a strict inventory of deliberate remaining references."""
import collections
import contextlib
import hashlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support
from support import ROOT, fake_live
import ce_admin_capabilities as caps
import ce_agent
import ce_auth_registry as auth
import ce_core
import ce_doctor
import ce_install
import ce_inventory
import ce_machine_update as update
import ce_retired
import ce_toolchain
from ce_dev import cli, live, registry
import test_machine_update


class RetirementTests(unittest.TestCase):
    def test_cli_only_refuses_retired_tool_before_planning_or_mutation(self):
        for verb in ('plan', 'apply'):
            for tools in ('copilot', 'codex,copilot'):
                with self.subTest(verb=verb, tools=tools), \
                     patch.object(cli, 'detect_role', return_value=registry.DEV), \
                     patch.object(update, 'plan', side_effect=AssertionError('no discovery')), \
                     patch.object(update, 'apply_tools', side_effect=AssertionError('no install')), \
                     contextlib.redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(SystemExit) as exit_:
                        cli.run(['host', 'update', verb, '--only', tools])
                    self.assertEqual(exit_.exception.code, 2)
                    self.assertIn(ce_retired.retirement_message(), err.getvalue())

    def test_hermes_typed_operations_refuse_retired_tool_with_release(self):
        for operation in ('dev.release.plan', 'dev.system.maintain'):
            args = {'only': ['codex', 'copilot']}
            if operation == 'dev.system.maintain':
                args['plan_digest'] = 'sha256:' + 'a' * 64
            with self.subTest(operation=operation), self.assertRaises(caps.Invalid) as caught:
                caps.get(operation).validate(args)
            self.assertEqual(caught.exception.code, 'retired_tool')
            self.assertIn(ce_retired.retirement_message(), str(caught.exception))

    def test_refusal_names_the_release_that_retired_it(self):
        self.assertIn(ce_retired.COPILOT_RETIRED_IN, ce_retired.retirement_message())

    def test_agents_run_refuses_retired_tool_without_launching(self):
        with patch.object(live, 'values', side_effect=fake_live), \
             patch.object(cli, 'detect_role', return_value=registry.DEV), \
             patch.object(ce_agent, 'launch', side_effect=AssertionError('no worker launched')), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.run(['agents', 'run', 'apply', 'example.com', 'copilot']), 2)
        self.assertIn('Unknown agent tool:', err.getvalue())
        self.assertNotIn('copilot', ce_agent.TOOLS)

    def test_auth_check_has_no_retired_row_or_probe(self):
        with patch.object(auth, 'probe', side_effect=lambda p: auth.Status(p.id, auth.NOT_TESTED)) as probe:
            rows = auth.check()['providers']
        self.assertNotIn('copilot', [r['id'] for r in rows])
        self.assertNotIn('copilot', [call.args[0].id for call in probe.call_args_list])
        self.assertEqual({r['id'] for r in rows}, {p.id for p in auth.PROVIDERS})

    def test_current_inventory_policy_and_environment_have_no_support(self):
        for names in (ce_inventory.TOOLS, ce_toolchain.LAUNCHERS, ce_toolchain.NPM_PACKAGES,
                      ce_toolchain.EXECUTED, ce_doctor.TOOLS, ce_doctor.OWNER_TOOLS,
                      update.SYSTEM_TOOLS, update.NPM_NAMES, update.ONLY_TOOLS, registry.AGENT_TOOLS):
            self.assertNotIn('copilot', names)
        self.assertNotIn('@github/copilot', update.NPM)
        self.assertNotIn('COPILOT_CUSTOM_INSTRUCTIONS_DIRS', ce_core.env_values())
        self.assertNotIn('.copilot', ce_install.ENTRIES)
        self.assertNotIn('.copilot', ce_install.PROFILES)
        self.assertNotIn('.copilot/copilot-instructions.md', ce_install.AGENT_POLICY_TARGETS)
        pins = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())
        self.assertNotIn('@github/copilot', pins['npm_packages'])
        self.assertNotIn('copilot', [name for _, name, _ in ce_toolchain.pin_entries(pins)])

    def test_existing_config_withdraws_retired_home_entry_and_grant_without_touching_content(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            history = home / '.copilot/history'
            history.parent.mkdir()
            history.write_text('private historical content')
            config = home / 'config.json'
            config.touch()
            old = {'repos': ['owner-project'], 'writable_profiles': ['.copilot', 'owner-profile'],
                   'home_entries': ['.copilot', 'owner-entry']}
            with patch.object(ce_install, 'CONFIG', config), patch.object(ce_install, 'config', return_value=old):
                new = ce_install.dev_config_document()
            self.assertNotIn('.copilot', new['writable_profiles'])
            self.assertNotIn('.copilot', new['home_entries'])
            self.assertIn('owner-profile', new['writable_profiles'])
            self.assertIn('owner-entry', new['home_entries'])
            self.assertIn('owner-project', new['repos'])
            self.assertEqual(history.read_text(), 'private historical content')

    def test_system_update_retires_launcher_and_active_package_but_preserves_rollback(self):
        fixture = test_machine_update.MachineUpdateTests()
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            calls, patches = fixture.npm_fixture(d)
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(patch.object(update, 'HOME', pathlib.Path(d)))
            # An actual old managed package set and its launcher, never the owner's live home.
            old_packages = {**update.pinned(ROOT / 'kit')['tools']['npm'], '@github/copilot': '1.0.98'}
            old = update.install_npm_locked(update.npm_manifest(old_packages), '{}')
            launcher = update.NPM_ROOT / 'bin/copilot'
            launcher.symlink_to(old / 'node_modules/@github/copilot/cli.js')
            unrelated = update.NPM_ROOT / 'bin/owner-tool'
            unrelated.write_text('owner content')
            # A failed npm install preserves the old runnable set and the retirement launcher.
            original = update.run.side_effect
            def fail_install(argv, **kwargs):
                if 'ci' in argv:
                    raise RuntimeError('simulated npm failure')
                return original(argv, **kwargs)
            with patch.object(update, 'run', side_effect=fail_install), self.assertRaises(RuntimeError):
                update.install_npm_locked(update.npm_manifest({'pnpm': '12.0.0'}), '{}')
            self.assertTrue(launcher.exists())
            self.assertEqual((update.NPM_TREES / 'current').resolve(), old)
            self.assertTrue(list(update.NPM_TREES.glob('.stage-*')), 'failed stage retained for diagnosis')
            resolved = update.pinned(ROOT / 'kit')
            manifest, lock = update.reviewed_npm(ROOT / 'kit')
            resolved['npm_locked'] = {'manifest': manifest, 'lock': lock}
            for name in ('governed_boundary', 'install_claude', 'skip_junie', 'install_agy', 'install_omz', '_apply_hermes'):
                stack.enter_context(patch.object(update, name))
            stack.enter_context(patch.object(update, '_command', return_value='12.0.0'))
            stack.enter_context(patch.object(update, 'approved_pacman', return_value=['mock-pacman']))
            update._apply_system(ROOT / 'kit', resolved, {update.SYSTEM}, False, lambda *args: None)
            current = (update.NPM_TREES / 'current').resolve()
            self.assertNotEqual(current, old)
            self.assertFalse(launcher.is_symlink() or launcher.exists())
            self.assertFalse((current / 'node_modules/@github/copilot').exists())
            self.assertTrue((old / 'node_modules/@github/copilot/cli.js').is_file())
            self.assertEqual(json.loads((current / 'package.json').read_text())['dependencies'], resolved['tools']['npm'])
            for tool in ('pnpm', 'codex', 'vercel', 'neonctl'):
                self.assertTrue((update.NPM_ROOT / 'bin' / tool).resolve().is_relative_to(current))
            self.assertEqual(unrelated.read_text(), 'owner content')
            update.install_npm_locked(manifest, lock)
            self.assertTrue(old.is_dir(), 'idempotent replay retains the previous rollback set')
            update.install_npm_locked(update.npm_manifest({'pnpm': '12.0.1'}), '{}')
            self.assertFalse(old.exists(), 'older sets follow the normal pruning lifecycle')
            self.assertTrue(current.is_dir(), 'the new previous set remains')


class RemainingReferenceTests(unittest.TestCase):
    def test_only_exact_reviewed_reference_lines_remain(self):
        allowlist = 'tests/fixtures/retired-tool-references.json'
        expected = json.loads((ROOT / allowlist).read_text())
        paths = subprocess.check_output(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'],
                                        cwd=ROOT).decode().split('\0')
        found = {}
        for rel in sorted(set(paths) - {'', allowlist}):
            path = ROOT / rel
            if not path.is_file():
                continue
            try:
                lines = path.read_text().splitlines()
            except UnicodeError:
                continue
            matches = [line for line in lines if 'copilot' in line.lower()]
            if matches:
                found[rel] = matches
        self.assertEqual(set(found), set(expected), 'unreviewed reference file or missing deliberate keep')
        for rel, lines in found.items():
            with self.subTest(path=rel):
                self.assertTrue(expected[rel]['reason'])
                self.assertEqual(collections.Counter(lines), collections.Counter(expected[rel]['lines']))
                if 'sha256' in expected[rel]:
                    self.assertEqual(hashlib.sha256((ROOT / rel).read_bytes()).hexdigest(), expected[rel]['sha256'])
                if 'historical_suffix_sha256' in expected[rel]:
                    data = (ROOT / rel).read_bytes()
                    historical = data[data.index(b'## 4.6.13 '):]
                    self.assertEqual(hashlib.sha256(historical).hexdigest(), expected[rel]['historical_suffix_sha256'])


if __name__ == '__main__':
    unittest.main()
