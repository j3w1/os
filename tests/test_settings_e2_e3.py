"""os#2 Piece E proofs: two complete settings files (c1) and static fixed-name check (c3)."""
import support

from collections import Counter
import configparser
import copy
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import om_browser
import om_browser_instances as I
import om_install as install
import om_orca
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
        data['preview']['address'] = ''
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


class TwoSettingsFilesProofTests(unittest.TestCase):
    """os#2 c1: two complete synthetic settings files (with and without gateway) render valid outputs."""

    def test_two_complete_settings_files_render_all_templates_and_pass_tool_checks(self):
        templates_dir = support.ROOT / 'kit/templates'
        default_owner = settings.fallback_values()['owner_name']
        default_home = settings.fallback_values()['home']

        for label, with_gw in (('with-gateway', True), ('without-gateway', False)):
            with self.subTest(profile=label), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                raw = _synthetic_settings(with_gateway=with_gw)
                toml_path = _write_toml(folder, 'settings.toml', raw)
                loaded = settings.load(
                    toml_path,
                    allow_missing=False,
                    owner_uid=None,
                    check_mode=False,
                    check_machine=True,
                    machine=_valid_machine(raw),
                )
                self.assertEqual(loaded['gateway']['enabled'], with_gw)

                with patch.object(settings, 'core_snapshot', return_value=loaded):
                    # 1. Systemd units, sockets, and tmpfiles (D1 + D2).
                    unit_docs: dict[str, str] = {}
                    for stem in ('om-disk-hygiene', 'om-project-audit'):
                        unit_docs[f'{stem}.service'] = settings.render_unit_template(
                            (templates_dir / f'{stem}.service').read_text(encoding='utf-8')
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

                    for name, text in unit_docs.items():
                        self.assertNotRegex(text, r'@[A-Z][A-Z0-9_]*@', f'unreplaced mark in {name}')
                        self.assertNotIn(default_home, text, f'default home leaked into {name}')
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

                    # 2. Shell template (zshrc) + syntax check.
                    zshrc = settings.render_shell_template((templates_dir / 'zshrc').read_text(encoding='utf-8'))
                    self.assertNotRegex(zshrc, r'@[A-Z][A-Z0-9_]*@')
                    self.assertIn(f"DEFAULT_USER={loaded['linux_user']}\n", zshrc)
                    zsh_file = folder / 'zshrc'
                    zsh_file.write_text(zshrc, encoding='utf-8')
                    zsh_bin = shutil.which('zsh')
                    if zsh_bin:
                        res = subprocess.run([zsh_bin, '-n', str(zsh_file)], capture_output=True, text=True, timeout=15)
                        self.assertEqual(res.returncode, 0, res.stderr)

                    # 3. Chromium managed JSON policy + JSON parse.
                    pol_raw = (templates_dir / 'chromium-policy-om-browser.json').read_text(encoding='utf-8')
                    pol_rendered = settings.render_json_template(
                        pol_raw,
                        allow_remaining=frozenset({'@WEB_ADDRESS@'}),
                    )
                    pol_data = json.loads(pol_rendered)
                    self.assertEqual(
                        pol_data['URLAllowlist'],
                        [f"file://{loaded['home']}/Downloads/om-browser/.om-uploads/session-"],
                    )
                    self.assertNotIn(default_home, pol_rendered)

                    # 4. Policy & role guides + Analyst guide <-> Agents page waiting-on pair.
                    analyst_rendered = install.render_policy_identity(
                        (templates_dir / 'roles/analyst.md').read_text(encoding='utf-8')
                    )
                    self.assertNotIn(default_home, analyst_rendered)
                    match = re.search(r'`(waiting-on-[a-z0-9._-]+)`', analyst_rendered)
                    self.assertIsNotNone(match, 'roles/analyst.md must name a waiting-on-* state token')
                    analyst_token = match.group(1)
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
    """os#2 c3: no personal/machine names from om_settings defaults leak into non-allowlisted code."""

    def test_no_unlisted_default_identity_or_machine_names_in_runtime_code(self):
        defaults = settings.fallback_values()
        # Derive names strictly from om_settings defaults (no private names spelled in public tests).
        raw_names = {
            defaults['owner_name'],
            defaults['linux_user'],
            defaults['github_user'],
            defaults['home'],
            defaults['machine_name'],
            defaults['domain'],
            defaults['web_address'],
            defaults['dev_lan'],
            defaults['esxi_lan'],
            defaults['public_ipv4'],
            *defaults['workstations'],
            defaults['preview']['address'],
            defaults['gateway']['host'],
            defaults['gateway']['lan'],
            defaults['tailscale']['login'],
            defaults['secrets']['main_project'],
        }
        names = sorted((n for n in raw_names if isinstance(n, str) and len(n) >= 3), key=len, reverse=True)
        pattern = re.compile(r'(?<![A-Za-z0-9_])(?:' + '|'.join(map(re.escape, names)) + r')(?![A-Za-z0-9_])')

        # Exact allowlist of intentional occurrences in tracked runtime/tool files (path, name): count.
        # Files rendered at install time by render_policy_identity() or carrying upstream repo/theme names
        # are listed explicitly; anything else fails so E1 fixes every remaining runtime leak.
        allowed_files = {
            'kit/lib/om_settings.py',                  # Step-1 fallback defaults (lifted in final PR)
            'kit/templates/AGENTS.md',                 # Rendered at install by render_policy_identity()
            'kit/templates/PROFILES.md',               # Rendered at install by render_policy_identity()
            'kit/templates/roles/analyst.md',          # Rendered at install by render_policy_identity()
            'kit/templates/roles/coordinator.md',      # Rendered at install by render_policy_identity()
            'kit/templates/roles/director.md',         # Rendered at install by render_policy_identity()
            'kit/templates/roles/lead.md',             # Rendered at install by render_policy_identity()
            'kit/templates/roles/worker.md',           # Rendered at install by render_policy_identity()
            'kit/templates/toolchain.json',            # Upstream j3w1/pod.git pin
            'kit/templates/hermes-seed/skins/j3w1.yaml',  # Generated upstream j3w1/theme skin
            'kit/templates/hermes-managed.yaml',       # Upstream j3w1 skin selection
            'kit/templates/om-theme.sh',               # Generated upstream j3w1/theme palette
            'kit/templates/zshrc',                     # Comments citing upstream j3w1/theme
            'tools/build-release.py',                  # Upstream j3w1/os release builder
            'tools/gen-theme.py',                      # Upstream j3w1/theme generator
        }
        files = subprocess.check_output(
            ['git', 'ls-files', 'kit/00-prepare-home.sh', 'kit/bin/', 'kit/lib/', 'kit/templates/', 'tools/', 'install.sh'],
            cwd=support.ROOT,
            text=True,
        ).splitlines()
        leaks: Counter[tuple[str, str]] = Counter()
        for rel in files:
            if not rel or rel in allowed_files or rel.endswith('.md'):
                continue
            raw_bytes = (support.ROOT / rel).read_bytes()
            if b'\0' in raw_bytes:
                continue
            for line in raw_bytes.decode('utf-8', errors='replace').splitlines():
                stripped = line.strip()
                if stripped.startswith(('#', '//', '*', '"""', "'''")):
                    continue
                # Strip inline comments so prose comments do not mask runtime code leaks.
                code_part = line.split('  #', 1)[0]
                for m in pattern.finditer(code_part):
                    tok = m.group(0)
                    # Allow explicit upstream repo/theme URLs and User-Agent strings.
                    if tok == defaults['owner_name'] and (
                        'github.com/j3w1/os' in code_part
                        or 'github.com/j3w1/pod' in code_part
                        or 'github.com/j3w1/theme' in code_part
                        or "'j3w1/os'" in code_part
                        or '"j3w1/os"' in code_part
                        or 'j3w1-theme' in code_part
                    ):
                        continue
                    leaks[(rel, tok)] += 1
        self.assertEqual(
            dict(sorted(leaks.items())),
            {},
            f'Unlisted default identity/machine names in runtime code ({len(leaks)} file/name pairs)',
        )


if __name__ == '__main__':
    unittest.main()
