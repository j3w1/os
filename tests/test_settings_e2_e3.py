"""os#2 Piece E proofs: two complete settings files (c1) and static fixed-name check (c3)."""
import support

import ast
from collections import Counter, defaultdict
import configparser
import copy
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest
from unittest.mock import patch

import om_settings as settings
from test_browser_ui_agents import run_agents_node
from test_settings import _write_toml


def _synthetic_settings(*, with_gateway: bool) -> dict:
    data = copy.deepcopy(settings.fallback_values())
    if with_gateway:
        data.update(
            machine_name='anvil',
            owner_name='Alex',
            linux_user='alex',
            github_user='alex-dev',
            home='/srv/alex',
            domain='north.test',
            web_address='ui.north.test',
            dev_lan='192.0.2.20',
            esxi_lan='192.0.2.10',
            public_ipv4='198.51.100.20',
            workstations=['desk-a', 'desk-b'],
        )
        data['preview']['address'] = 'previews.north.test'
        data['gateway'].update(enabled=True, host='gate-1', lan='192.0.2.21')
        data['tailscale']['login'] = 'alex@north.test'
        data['secrets']['main_project'] = 'vault-north'
        data['accounts']['doctl_context'] = 'north-ops'
    else:
        data.update(
            machine_name='workbench',
            owner_name='Sam',
            linux_user='sam',
            github_user='sam-ops',
            home='/home/sam',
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


def _valid_machine(data: dict) -> dict:
    return {
        'user_info': lambda _: (1000, data['home']),
        'is_dir': lambda _: True,
        'is_block': lambda _: True,
        'active_swaps': lambda: [],
        'catalog_domains': lambda: frozenset(settings.vault_domains(data)),
    }


def _python_code_spans(text: str) -> list[str]:
    """Return non-comment, non-docstring Python source snippets (strings & tokens in executable code)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return [text]
    doc_positions: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (node.body and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)):
                doc_positions.add((node.body[0].value.lineno, node.body[0].value.col_offset))
    parts: list[str] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                continue
            if tok.type == tokenize.STRING and tok.start in doc_positions:
                continue
            if tok.type in (tokenize.STRING, tokenize.NAME):
                parts.append(tok.string)
    except tokenize.TokenError:
        return [text]
    return parts


class TwoSettingsFilesProofTests(unittest.TestCase):
    """os#2 c1: two complete synthetic settings files (with and without gateway) render valid outputs."""

    maxDiff = None

    def test_two_complete_settings_files_render_all_templates_and_pass_tool_checks(self):
        templates_dir = support.ROOT / 'kit/templates'
        default_home = settings.fallback_values()['home']

        for label, with_gw in (('with-gateway', True), ('without-gateway', False)):
            with self.subTest(profile=label), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                raw = _synthetic_settings(with_gateway=with_gw)
                toml_path = _write_toml(folder, 'settings.toml', raw)
                # TEMPORARY Step-1 lock bypass: the final Step-1 lift PR removes this patch once
                # OS lead's installed-release readback proves the live settings.toml on dev.
                with patch.object(settings, '_check_step1_compatibility', return_value=[]):
                    loaded = settings.load(
                        toml_path,
                        allow_missing=False,
                        owner_uid=None,
                        check_mode=False,
                        check_machine=True,
                        machine=_valid_machine(raw),
                    )
                self.assertEqual(loaded['gateway']['enabled'], with_gw)

                # Render all documents in a fresh Python child process that installs the
                # synthetic settings BEFORE importing om_browser / om_install / om_orca / board,
                # matching real OS startup (modules like om_browser_instances read HOME at import).
                child_code = f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(support.ROOT / 'kit/lib')!r})
import om_settings as settings
loaded = {json.dumps(loaded)}
settings.core_snapshot = lambda: loaded
import om_browser
import om_install as install
import om_orca
from om_work import board

templates_dir = Path({str(templates_dir)!r})
unit_docs = {{}}
for stem in ('om-disk-hygiene', 'om-project-audit'):
    unit_docs[f'{{stem}}.service'] = settings.render_unit_template(
        (templates_dir / f'{{stem}}.service').read_text(encoding='utf-8')
    )
unit_docs['orca-serve.service'] = om_orca.unit_text()
for dest, text in install.hermes_documents(templates_dir).items():
    unit_docs[Path(dest).name] = text
for dest, text in install.admin_documents(templates_dir).items():
    unit_docs[Path(dest).name] = text
for dest, text in install.secrets_documents(templates_dir).items():
    unit_docs[Path(dest).name] = text
for dest, text in om_browser.documents(templates_dir, visible_gib=32, instance='main').items():
    unit_docs[Path(dest).name] = text

zshrc = settings.render_shell_template((templates_dir / 'zshrc').read_text(encoding='utf-8'))
pol_raw = (templates_dir / 'chromium-policy-om-browser.json').read_text(encoding='utf-8')
pol_rendered = settings.render_json_template(
    pol_raw,
    allow_remaining=frozenset({{'@WEB_ADDRESS@'}}),
)
analyst_rendered = install.render_policy_identity(
    (templates_dir / 'roles/analyst.md').read_text(encoding='utf-8')
)
expected_waiting = f"waiting-on-{{loaded['owner_name'].lower()}}"
print(json.dumps({{
    'unit_docs': unit_docs,
    'zshrc': zshrc,
    'pol_rendered': pol_rendered,
    'analyst_rendered': analyst_rendered,
    'board_state': board._display_state(expected_waiting),
    'board_builtin_state': board._display_state('waiting-on-j3w1'),
}}))
"""
                child = subprocess.run(
                    [sys.executable, '-I', '-c', child_code],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(child.returncode, 0, child.stderr)
                rendered = json.loads(child.stdout)
                unit_docs = rendered['unit_docs']

                # 1. Systemd units, sockets, and tmpfiles (D1 + D2).
                for name, text in unit_docs.items():
                    self.assertFalse(bool(re.search(r'@[A-Z][A-Z0-9_]*@', text)), f'unreplaced mark in {name}')
                    self.assertFalse(default_home in text, f'default home leaked into {name}')
                    if name.endswith(('.service', '.socket')):
                        parser = configparser.ConfigParser(interpolation=None, strict=False)
                        parser.optionxform = str
                        parser.read_string(text)
                        self.assertIn('Unit', parser, f'missing [Unit] section in {name}')

                self.assertIn(f"User={loaded['linux_user']}\n", unit_docs['orca-serve.service'])
                self.assertIn(f"WorkingDirectory={loaded['home']}/dev\n", unit_docs['orca-serve.service'])
                self.assertIn(f"SocketGroup={loaded['linux_user']}\n", unit_docs['om-secrets-broker.socket'])
                self.assertIn(f"SocketGroup={loaded['linux_user']}\n", unit_docs['om-owner-requests.socket'])
                self.assertIn(f"-{loaded['home']}/.ssh", unit_docs['om-gov-admission@.service'])

                # 2. Shell template (zshrc) + explicit syntax check (never silently skipped).
                zshrc = rendered['zshrc']
                self.assertFalse(bool(re.search(r'@[A-Z][A-Z0-9_]*@', zshrc)), 'unreplaced mark in zshrc')
                self.assertIn(f"DEFAULT_USER={loaded['linux_user']}\n", zshrc)
                zsh_file = folder / 'zshrc'
                zsh_file.write_text(zshrc, encoding='utf-8')
                zsh_bin = shutil.which('zsh')
                if zsh_bin:
                    res = subprocess.run([zsh_bin, '-n', str(zsh_file)], capture_output=True, text=True, timeout=15)
                    self.assertEqual(res.returncode, 0, res.stderr)
                else:
                    self.fail('zsh is not installed on this runner; cannot syntax-check rendered zshrc')

                # 3. Chromium managed JSON policy + JSON parse.
                pol_rendered = rendered['pol_rendered']
                pol_data = json.loads(pol_rendered)
                self.assertEqual(
                    pol_data['URLAllowlist'],
                    [f"file://{loaded['home']}/Downloads/om-browser/.om-uploads/session-"],
                )
                self.assertFalse(default_home in pol_rendered, 'default home leaked into chromium policy')

                # 4. Policy & role guides + Analyst guide <-> board.py <-> Agents page waiting-on pair.
                analyst_rendered = rendered['analyst_rendered']
                self.assertFalse(default_home in analyst_rendered, 'default home leaked into roles/analyst.md')
                match = re.search(r'`(waiting-on-[a-z0-9._-]+)`', analyst_rendered)
                self.assertIsNotNone(match, 'roles/analyst.md must name a waiting-on-* state token')
                analyst_token = match.group(1)
                self.assertEqual(rendered['board_state'], 'you')
                self.assertIsNone(rendered['board_builtin_state'])
                owner_name = loaded['owner_name']
                run_agents_node(
                    self,
                    f"""
const prevCeui = globalThis.window.CEUI;
try {{
  globalThis.window.CEUI = {{ ...prevCeui, deployment: {{ ...prevCeui.deployment, owner: {json.dumps(owner_name)} }} }};
  assert.equal(
    CEAgents.validateState({json.dumps(analyst_token)}).st,
    'you',
    'rendered roles/analyst.md token ' + {json.dumps(analyst_token)} + ' must be accepted by om-page-agents.js for owner ' + {json.dumps(owner_name)}
  );
}} finally {{
  globalThis.window.CEUI = prevCeui;
}}
""",
                )


class FixedNameStaticCheckTests(unittest.TestCase):
    """os#2 c3: exact (path, name, count, reason) allowlist for default identity/machine names."""

    maxDiff = None

    def test_no_unlisted_default_identity_or_machine_names_in_shipped_files(self):
        defaults = settings.fallback_values()
        # Derive names strictly from om_settings defaults, excluding ordinary placeholder words
        # (INVENTED_VALUES such as example/forge/example.com/RFC-5737 addresses).
        invented = set(settings.INVENTED_VALUES) | {'example'}
        raw_names = {
            defaults['owner_name'],
            defaults['linux_user'],
            defaults['github_user'],
            defaults['home'],
            defaults['machine_name'],
            defaults['gateway']['host'],
        }
        names = sorted(
            (n for n in raw_names if isinstance(n, str) and len(n) >= 3 and n not in invented),
            key=len,
            reverse=True,
        )
        pattern = re.compile(r'(?<![A-Za-z0-9_])(?:' + '|'.join(map(re.escape, names)) + r')(?![A-Za-z0-9_])')

        # Upstream product/repo/theme spans exempt at match level only (never freeing the rest of the line).
        upstream_span = re.compile(
            r'https://github\.com/j3w1/(?:os|pod|theme)(?:\.git)?'
            r"|['\"]j3w1/(?:os|pod|theme)['\"]"
            r'|\bj3w1-theme\b'
            r'|\bj3w1 [Tt]heme\b'
        )

        # Exact (path, name, count, reason) allowlist — no whole-file free passes.
        retained: tuple[tuple[str, str, int, str], ...] = ()
        expected = Counter({(path, name): count for path, name, count, _ in retained})

        files = subprocess.check_output(
            ['git', 'ls-files', 'kit/', 'tools/', 'machines/', 'install.sh'],
            cwd=support.ROOT,
            text=True,
        ).splitlines()
        found: Counter[tuple[str, str]] = Counter()
        for rel in files:
            if not rel:
                continue
            if re.match(r'^kit/browser/[^/]+/test/', rel) or rel.startswith('kit/browser/ui/vendor/'):
                continue
            raw_bytes = (support.ROOT / rel).read_bytes()
            if b'\0' in raw_bytes:
                continue
            text = raw_bytes.decode('utf-8', errors='replace')
            is_python = rel.endswith('.py') or (rel.startswith('kit/bin/') and text.startswith('#!/usr/bin/env python3'))
            if is_python:
                chunks = _python_code_spans(text)
            else:
                chunks = []
                for line in text.splitlines():
                    stripped = line.strip()
                    if not rel.endswith('.md') and stripped.startswith(('#', '//', '*')):
                        continue
                    chunks.append(line if rel.endswith('.md') else line.split('  #', 1)[0])
            for chunk in chunks:
                exempt_ranges = [m.span() for m in upstream_span.finditer(chunk)]
                for m in pattern.finditer(chunk):
                    ms, me = m.span()
                    if any(es <= ms and me <= ee for es, ee in exempt_ranges):
                        continue
                    found[(rel, m.group(0))] += 1

        if found != expected:
            by_file: dict[str, list[str]] = defaultdict(list)
            for (path, name), count in sorted(found.items()):
                by_file[path].append(f'{name}={count}')
            lines = [f'  {path}: {", ".join(items)}' for path, items in sorted(by_file.items())]
            self.fail(
                f'Unlisted or mismatched default identity/machine names ({len(found)} pairs in {len(by_file)} files):\n'
                + '\n'.join(lines)
            )


if __name__ == '__main__':
    unittest.main()
