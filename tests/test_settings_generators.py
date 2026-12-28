"""Tests that public doc/page generators use public example defaults and ignore host settings (os#2)."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_settings
from test_settings import _write_toml

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _strip_code_spans(text: str) -> str:
    """Remove fenced code blocks and inline code spans so prose checks only inspect generated sentences."""
    text = re.sub(r'```[\s\S]*?```', ' ', text)
    return re.sub(r'`[^`\n]*`', ' ', text)


def _strip_upstream_repo_refs(text: str) -> str:
    """Remove upstream OS/Pod/ce-edge repository references so remaining text must never name j3w1."""
    text = re.sub(r'(?:https://)?github\.com/j3w1/(?:os|pod|ce-edge)(?=[/\s#),.;:"\'`]|$)', ' ', text)
    return re.sub(r'\bj3w1/(?:os|pod|ce-edge)#\d+\b', ' ', text)


def _synthetic_settings(profile: str) -> dict:
    data = copy.deepcopy(om_settings.fallback_values())
    if profile == 'alpha':
        data.update(
            machine_name='anvil',
            owner_name='Nora',
            linux_user='nora',
            github_user='nora-dev',
            home='/srv/nora',
            domain='north.test',
            web_address='ui.north.test',
            dev_lan='192.0.2.20',
            esxi_lan='192.0.2.10',
            public_ipv4='198.51.100.20',
            workstations=['desk-a', 'desk-b'],
        )
        data['preview']['address'] = 'previews.north.test'
        data['gateway'].update(enabled=True, host='gate-1', lan='192.0.2.21')
        data['tailscale']['login'] = 'nora@north.test'
        data['secrets']['main_project'] = 'vault-north'
        data['accounts']['doctl_context'] = 'north-ops'
    else:
        data.update(
            machine_name='workbench',
            owner_name='Zorn',
            linux_user='zorn',
            github_user='zorn-ops',
            home='/home/zorn',
            domain='south.test',
            web_address='ui.south.test',
            dev_lan='192.0.2.30',
            esxi_lan='',
            public_ipv4='',
            workstations=['pad-1'],
        )
        data['preview']['address'] = 'previews.south.test'
        data['gateway'].update(enabled=False, host='', lan='')
        data['tailscale']['login'] = ''
        data['secrets']['main_project'] = 'vault-south'
        data['accounts']['doctl_context'] = 'south-ops'
    return data


def _run_generator_in_child(settings_path: pathlib.Path, tool_name: str, call_expr: str) -> tuple[int, str, str]:
    """Run a generator's real __main__ --check path under a custom settings file, then emit its rendered output."""
    script = (
        'import contextlib, importlib.util, io, json, pathlib, sys\n'
        f'root = pathlib.Path({json.dumps(str(ROOT))})\n'
        'sys.path.insert(0, str(root / "kit/lib"))\n'
        'import om_settings\n'
        'orig_load = om_settings.load\n'
        f'custom = pathlib.Path({json.dumps(str(settings_path))})\n'
        'om_settings.SETTINGS_PATH = custom\n'
        'om_settings.load = lambda path=custom, **kw: orig_load(\n'
        '    path, **{**kw, "owner_uid": None, "check_mode": False, "check_account": False}\n'
        ')\n'
        f'tool_path = root / "tools" / {json.dumps(tool_name)}\n'
        'sys.argv = [str(tool_path), "--check"]\n'
        'spec = importlib.util.spec_from_file_location("__main__", tool_path)\n'
        'mod = importlib.util.module_from_spec(spec)\n'
        'check_buf = io.StringIO()\n'
        'check_rc = 0\n'
        'try:\n'
        '    with contextlib.redirect_stdout(check_buf), contextlib.redirect_stderr(check_buf):\n'
        '        spec.loader.exec_module(mod)\n'
        'except SystemExit as exc:\n'
        '    check_rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n'
        f'rendered = {call_expr}\n'
        'print(json.dumps({"rc": check_rc, "check": check_buf.getvalue(), "rendered": rendered}))\n'
    )
    res = subprocess.run([sys.executable, '-IB', '-c', script], capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise AssertionError(f'{tool_name} child crashed (rc={res.returncode}): {res.stderr}')
    payload = json.loads(res.stdout)
    return int(payload['rc']), str(payload['check']), str(payload['rendered'])


class PublicGeneratorSettingsIsolationTests(unittest.TestCase):
    maxDiff = None

    def test_public_example_values_matches_parsed_render_example(self):
        parsed = tomllib.loads(om_settings.render_example())
        first = om_settings.public_example_values()
        second = om_settings.public_example_values()
        self.assertEqual(first, parsed)
        # Fresh mutable containers per call.
        first['projects'].append('mutated')
        first['gateway']['host'] = 'mutated'
        self.assertEqual(second, parsed)

    def test_help_data_public_defaults_propagates_through_operation_and_group_catalog(self):
        from omctl import cli, registry

        custom = _synthetic_settings('alpha')
        afk_spec = registry.by_path(('tasks', 'afk'))
        with patch.object(om_settings, 'core_snapshot', return_value=custom):
            afk_pub = json.dumps(cli.help_data(('tasks', 'afk'), afk_spec, registry.DEV, public_defaults=True))
            top_pub = json.dumps(cli.help_data((), None, registry.DEV, public_defaults=True))
            grp_pub = json.dumps(cli.help_data(('tasks',), None, registry.DEV, public_defaults=True))
        for label, blob in (('tasks afk', afk_pub), ('catalog', top_pub), ('tasks group', grp_pub)):
            self.assertNotIn('Nora', blob, f'custom owner leaked into public_defaults {label}')
            self.assertNotIn('nora', blob, f'custom linux_user leaked into public_defaults {label}')

    def test_generators_output_byte_for_byte_identical_across_two_settings_files(self):
        forbidden = (
            'Nora', 'nora', '/srv/nora', 'anvil', 'gate-1', 'north.test',
            'Zorn', 'zorn', '/home/zorn', 'workbench', 'south.test',
        )
        cases = (
            ('render-capabilities.py', 'mod.render() + "\\n---\\n" + mod.render_controls()'),
            ('render-command-reference.py', 'mod.render() + "\\n---\\n" + mod.render_tree() + "\\n---\\n" + mod.render_svg()'),
            ('render-model-strategy.py', 'mod.render(mod.load_seeded_profiles()) + "\\n---\\n" + mod.render_card(mod.load_seeded_profiles())'),
            ('render-workflow.py', 'mod.render()'),
            ('render-inventory.py', 'mod.render()'),
        )
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            path_a = _write_toml(folder, 'settings-a.toml', _synthetic_settings('alpha'))
            path_b = _write_toml(folder, 'settings-b.toml', _synthetic_settings('beta'))
            with ThreadPoolExecutor(max_workers=2) as pool:
                for tool_name, expr in cases:
                    with self.subTest(tool=tool_name):
                        fut_a = pool.submit(_run_generator_in_child, path_a, tool_name, expr)
                        fut_b = pool.submit(_run_generator_in_child, path_b, tool_name, expr)
                        rc_a, chk_a, out_a = fut_a.result()
                        rc_b, chk_b, out_b = fut_b.result()
                        self.assertEqual(rc_a, 0, f'{tool_name} --check failed on alpha:\n{chk_a}')
                        self.assertEqual(rc_b, 0, f'{tool_name} --check failed on beta:\n{chk_b}')
                        self.assertEqual(out_a.encode('utf-8'), out_b.encode('utf-8'))
                        if tool_name == 'render-capabilities.py':
                            self.assertIn("the owner's verified drain card", out_a)
                            self.assertNotIn("alex's verified drain card", out_a)
                            self.assertNotIn("j3w1's verified drain card", out_a)
                            self.assertIn("the owner's Ship it card", out_a)
                            self.assertIn("the owner's verified REPLACE confirmation card", out_a)
                            self.assertIn('a transient unit as the owner under the worker invariant', out_a)
                        if tool_name == 'render-command-reference.py':
                            self.assertIn('Runs as the owner, never as root.', out_a)
                            self.assertIn('omctl secrets import password-manager ~/passwords.csv', out_a)
                            self.assertIn('omctl preview apply ~/dev/ce-preview-smoke/.om/deploy.yaml', out_a)
                            self.assertIn('sudo omctl projects orca-default /home/alex/worktrees', out_a)
                            self.assertIn('sudo omctl host hermes restore --import /home/alex/hermes-export', out_a)
                            self.assertIn("under the owner's GitHub account", out_a)
                            self.assertIn("The owner's exact AFK start words", out_a)
                            self.assertNotIn('the the owner', out_a)
                            self.assertNotIn('earlier the owner answers', out_a)
                        prose = _strip_code_spans(out_a)
                        self.assertIsNone(
                            re.search(r'(?<!\w)alex(?!\w)', prose, re.IGNORECASE),
                            f'example name leaked into generated prose sentence in {tool_name}',
                        )
                        non_upstream = _strip_upstream_repo_refs(out_a)
                        if tool_name == 'render-model-strategy.py':
                            profiles_theme_line = '- dark-only j3w1 Theme for OS unless j3w1 overrides.'
                            lines = non_upstream.splitlines()
                            self.assertEqual(lines.count(profiles_theme_line), 1)
                            non_upstream = '\n'.join(line for line in lines if line != profiles_theme_line)
                        self.assertIsNone(
                            re.search(r'(?<!\w)j3w1(?!\w)', non_upstream, re.IGNORECASE),
                            f'j3w1 leaked outside upstream repo address in {tool_name}',
                        )
                        self.assertIn('j3w1', _strip_upstream_repo_refs('https://github.com/j3w1/os-fork'))
                        for token in forbidden:
                            self.assertIsNone(
                                re.search(rf'(?<!\w){re.escape(token)}(?!\w)', out_a),
                                f'{token!r} leaked into {tool_name}',
                            )

    def test_command_reference_runs_as_uses_owner_and_model_strategy_says_the_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path_a = _write_toml(pathlib.Path(tmp), 'settings-a.toml', _synthetic_settings('alpha'))
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_cmd = pool.submit(_run_generator_in_child, path_a, 'render-command-reference.py', 'mod.render()')
                fut_strat = pool.submit(
                    _run_generator_in_child, path_a, 'render-model-strategy.py',
                    'mod.render(mod.load_seeded_profiles())',
                )
                _, _, cmd_ref = fut_cmd.result()
                _, _, strategy = fut_strat.result()
            self.assertIn('| owner |', cmd_ref)
            self.assertNotIn('| j3w1 |', cmd_ref)
            commands_head = (ROOT / 'docs/reference/COMMANDS.md').read_text(encoding='utf-8').splitlines()[:25]
            self.assertIn('(runs as `owner`)', '\n'.join(commands_head))

            self.assertIn('the specific work the owner named', strategy)
            self.assertNotIn('the specific work j3w1 named', strategy)

    def test_pin_public_defaults_refuses_when_installed_via_real_is_installed_check(self):
        # Execute om_settings._is_installed() directly (no stub) with __file__ under /usr/local/lib/om.
        script = (
            'import importlib.util, pathlib, sys\n'
            f'src = pathlib.Path({json.dumps(str(ROOT / "kit/lib/om_settings.py"))}).read_text(encoding="utf-8")\n'
            'spec = importlib.util.spec_from_file_location("om_settings", "/usr/local/lib/om/om_settings.py")\n'
            'mod = importlib.util.module_from_spec(spec)\n'
            'sys.modules["om_settings"] = mod\n'
            'exec(compile(src, "/usr/local/lib/om/om_settings.py", "exec"), mod.__dict__)\n'
            'assert mod._is_installed() is True, "expected real _is_installed() to return True"\n'
            'try:\n'
            '    mod.pin_public_defaults()\n'
            'except RuntimeError as exc:\n'
            '    print("REFUSED:" + str(exc))\n'
            '    sys.exit(0)\n'
            'sys.exit(1)\n'
        )
        res = subprocess.run([sys.executable, '-IB', '-c', script], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn('REFUSED:', res.stdout)

    def test_pin_public_defaults_refuses_after_settings_already_read_in_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / 'absent-settings.toml'
            for call_name in ('core_snapshot', 'load_core'):
                with self.subTest(call=call_name):
                    script = (
                        'import pathlib, sys\n'
                        f'sys.path.insert(0, {json.dumps(str(ROOT / "kit/lib"))})\n'
                        'import om_settings\n'
                        f'om_settings.SETTINGS_PATH = pathlib.Path({json.dumps(str(missing))})\n'
                        f'om_settings.{call_name}()\n'
                        'try:\n'
                        '    om_settings.pin_public_defaults()\n'
                        'except RuntimeError as exc:\n'
                        '    print("REFUSED:" + str(exc))\n'
                        '    sys.exit(0)\n'
                        'sys.exit(1)\n'
                    )
                    res = subprocess.run([sys.executable, '-IB', '-c', script], capture_output=True, text=True, timeout=15)
                    self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                    self.assertIn('REFUSED:', res.stdout)

    def test_pin_public_defaults_has_no_env_var_and_no_product_module_calls_it(self):
        settings_src = (ROOT / 'kit/lib/om_settings.py').read_text(encoding='utf-8')
        tree = ast.parse(settings_src)
        fn_map = {
            node.name: ast.get_source_segment(settings_src, node) or ''
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
        }
        self.assertIn('pin_public_defaults', fn_map)
        for name in ('pin_public_defaults', 'core_snapshot', 'load_core'):
            self.assertNotIn('environ', fn_map[name], f'{name} must not read os.environ')
            self.assertNotIn('getenv', fn_map[name], f'{name} must not call os.getenv')

        for path in sorted((ROOT / 'kit').rglob('*.py')):
            text = path.read_text(encoding='utf-8')
            mod_tree = ast.parse(text)
            for node in ast.walk(mod_tree):
                if isinstance(node, ast.Call):
                    callee = node.func
                    called_name = callee.id if isinstance(callee, ast.Name) else (
                        callee.attr if isinstance(callee, ast.Attribute) else ''
                    )
                    self.assertNotEqual(
                        called_name,
                        'pin_public_defaults',
                        f'Product module {path.relative_to(ROOT)} must not call pin_public_defaults()',
                    )


if __name__ == '__main__':
    unittest.main()
