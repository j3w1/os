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


_JS_REGEX_PREFIX_WORDS = frozenset({
    'return', 'case', 'throw', 'in', 'of', 'typeof', 'void', 'delete', 'new', 'else', 'do', 'yield', 'await',
})


def _js_allows_regex(out: list[str]) -> bool:
    """True when a '/' at the current position can start a JS regex literal (value position)."""
    j = len(out) - 1
    while j >= 0 and out[j].isspace():
        j -= 1
    if j < 0:
        return True
    prev = out[j]
    if prev in '(,=:[!&|?{};~+-*%^<>':
        return True
    if prev.isalnum() or prev in ('_', '$'):
        k = j
        while k >= 0 and (out[k].isalnum() or out[k] in ('_', '$')):
            k -= 1
        word = ''.join(out[k + 1:j + 1])
        return word in _JS_REGEX_PREFIX_WORDS
    return False


def _strip_js_css_comments(text: str, *, allow_line_comments: bool) -> str:
    """Strip /* ... */ (and JS // ...) comments while preserving strings, nested templates, and JS regex literals."""
    out: list[str] = []
    i, n = 0, len(text)
    quote = ''
    template_braces: list[int] = []
    while i < n:
        ch = text[i]
        if quote:
            if quote == '`' and ch == '$' and i + 1 < n and text[i + 1] == '{':
                out.append('${')
                template_braces.append(1)
                quote = ''
                i += 2
                continue
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote or (quote in ('"', "'") and ch == '\n'):
                quote = ''
            i += 1
            continue
        if template_braces:
            if ch == '{':
                template_braces[-1] += 1
                out.append(ch)
                i += 1
                continue
            if ch == '}':
                template_braces[-1] -= 1
                out.append(ch)
                if template_braces[-1] == 0:
                    template_braces.pop()
                    quote = '`'
                i += 1
                continue
        if ch in ('"', "'") or (allow_line_comments and ch == '`'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == '/' and i + 1 < n and text[i + 1] == '*':
            end = text.find('*/', i + 2)
            if end == -1:
                break
            out.append(' ')
            i = end + 2
            continue
        if allow_line_comments and ch == '/' and i + 1 < n and text[i + 1] == '/':
            nl = text.find('\n', i + 2)
            if nl == -1:
                break
            out.append('\n')
            i = nl + 1
            continue
        if allow_line_comments and ch == '/' and _js_allows_regex(out):
            out.append(ch)
            i += 1
            in_class = False
            while i < n:
                rc = text[i]
                out.append(rc)
                if rc == '\\' and i + 1 < n:
                    out.append(text[i + 1])
                    i += 2
                    continue
                if rc == '[':
                    in_class = True
                elif rc == ']' and in_class:
                    in_class = False
                elif (rc == '/' and not in_class) or rc == '\n':
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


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
loaded = json.loads({json.dumps(loaded)!r})
settings.core_snapshot = lambda: loaded
import om_browser
import om_install as install
import om_orca
from om_work import board

templates_dir = Path({str(templates_dir)!r})
unit_docs = {{}}
for stem in ('om-disk-hygiene', 'om-project-audit'):
    unit_docs[f'/etc/systemd/system/{{stem}}.service'] = settings.render_unit_template(
        (templates_dir / f'{{stem}}.service').read_text(encoding='utf-8')
    )
unit_docs['/etc/systemd/system/orca-serve.service'] = om_orca.unit_text()
for dest, text in install.hermes_documents(templates_dir).items():
    unit_docs[str(dest)] = text
for dest, text in install.admin_documents(templates_dir).items():
    unit_docs[str(dest)] = text
for dest, text in install.secrets_documents(templates_dir).items():
    unit_docs[str(dest)] = text
for dest, text in om_browser.documents(templates_dir, visible_gib=32, instance='main').items():
    unit_docs[str(dest)] = text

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

                # 1. Systemd units, sockets, and tmpfiles (D1 + D2), keyed by full dest path.
                self.assertGreaterEqual(len(unit_docs), 54)
                for dest_path, text in unit_docs.items():
                    self.assertFalse(bool(re.search(r'@[A-Z][A-Z0-9_]*@', text)), f'unreplaced mark in {dest_path}')
                    self.assertFalse(default_home in text, f'default home leaked into {dest_path}')
                    if dest_path.endswith(('.service', '.socket')):
                        parser = configparser.ConfigParser(interpolation=None, strict=False)
                        parser.optionxform = str
                        parser.read_string(text)
                        self.assertIn('Unit', parser, f'missing [Unit] section in {dest_path}')

                def _by_name(filename: str) -> str:
                    return next(v for k, v in unit_docs.items() if Path(k).name == filename)

                self.assertIn(f"User={loaded['linux_user']}\n", _by_name('orca-serve.service'))
                self.assertIn(f"WorkingDirectory={loaded['home']}/dev\n", _by_name('orca-serve.service'))
                self.assertIn(f"SocketGroup={loaded['linux_user']}\n", _by_name('om-secrets-broker.socket'))
                self.assertIn(f"SocketGroup={loaded['linux_user']}\n", _by_name('om-owner-requests.socket'))
                self.assertIn(f"-{loaded['home']}/.ssh", _by_name('om-gov-admission@.service'))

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

    @staticmethod
    def _fixed_name_matchers() -> tuple[re.Pattern[str], re.Pattern[str]]:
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
        return pattern, upstream_span

    @staticmethod
    def _scan_source(
        rel: str,
        text: str,
        pattern: re.Pattern[str],
        upstream_span: re.Pattern[str],
    ) -> Counter[tuple[str, str]]:
        found: Counter[tuple[str, str]] = Counter()
        is_python = rel.endswith('.py') or (rel.startswith('kit/bin/') and text.startswith('#!/usr/bin/env python3'))
        if is_python:
            chunks = _python_code_spans(text)
        elif rel.endswith(('.js', '.mjs', '.cjs')):
            chunks = [_strip_js_css_comments(text, allow_line_comments=True)]
        elif rel.endswith('.css'):
            chunks = [_strip_js_css_comments(text, allow_line_comments=False)]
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
        return found

    # Exact (path, name, count, reason) allowlist — no whole-file free passes.
    RETAINED: tuple[tuple[str, str, int, str], ...] = (
        # Rendered policy & role guides (Group D: rendered at install by om_install.render_policy_identity)
        ('kit/templates/AGENTS.md', '/home/j3w1', 7, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/AGENTS.md', 'j3w1', 17, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/PROFILES.md', 'j3w1', 1, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/roles/analyst.md', '/home/j3w1', 2, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/roles/analyst.md', 'j3w1', 27, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/roles/coordinator.md', 'j3w1', 7, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/roles/director.md', 'j3w1', 31, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/roles/lead.md', 'j3w1', 14, 'rendered by om_install.render_policy_identity'),
        ('kit/templates/roles/worker.md', 'j3w1', 6, 'rendered by om_install.render_policy_identity'),
        # Separate ce-edge gateway product / protocol / config path (Group C)
        ('kit/lib/om_admin_capabilities.py', 'ce-edge', 1, 'ce-edge/v1 gateway protocol identifier'),
        ('kit/lib/om_admin_capabilities.py', 'j3w1', 1, 'Public upstream j3w1/os tool versions target label for dev.pins.publish.'),
        ('kit/lib/om_admin_fam_edge.py', 'ce-edge', 4, 'ce-edge gateway SSH alias and temp prefix'),
        ('kit/lib/om_admin_setup.py', 'ce-edge', 2, '/etc/ce-edge/client.conf config path'),
        ('kit/lib/om_admin_setup.py', 'j3w1', 1, 'stored credential logical_id github-j3w1-gh-login'),
        ('kit/lib/om_browser_viewer.py', 'ce-edge', 19, 'ce-edge gateway product name and /etc/ce-edge paths'),
        ('kit/lib/om_core.py', 'ce-edge', 2, '/etc/ce-edge/client.conf and ce-edge/v1 protocol'),
        ('kit/lib/om_hermes_paths.py', 'j3w1', 1, "Product name for the built-in Hermes display skin 'j3w1'."),
        ('kit/lib/om_hermes_state.py', 'j3w1', 1, 'Product filename for the seeded Hermes display skin skins/j3w1.yaml.'),
        ('kit/lib/om_install.py', 'j3w1', 1, 'Hermes skin template path templates/hermes-seed/skins/j3w1.yaml in HERMES_AFFECTING (line 23 .local/state/j3w1-theme is exempted by upstream_span \\bj3w1-theme\\b).'),
        ('kit/lib/om_inventory.py', 'j3w1', 1, 'Public upstream github.com/j3w1/pod source address in component inventory.'),
        ('kit/lib/om_pod_reads.py', 'j3w1', 1, "Fixed receipt kind 'j3w1' compared against records written by Pod; changing alone breaks old records."),
        ('kit/lib/om_reviewer_routes.py', 'j3w1', 1, "Fixed exception token 'j3w1' compared against records written by Pod; changing alone breaks old records."),
        ('kit/lib/om_toolchain.py', 'j3w1', 5, 'Public upstream j3w1/pod repository owner/name used by every deployment.'),
        ('kit/lib/om_work/board.py', 'ce-edge', 3, 'ce-edge gateway product label (5265/7145/8839)'),
        ('kit/lib/omctl/net_probes.py', 'ce-edge', 1, '/etc/ce-edge/client.conf config path'),
        ('kit/lib/omctl/registry.py', 'ce-edge', 1, 'ce-edge gateway product reference'),
        ('kit/templates/admin-deploy-prompt.txt', 'ce-edge', 1, 'ce-edge gateway product reference'),
        ('tools/check-command-guidance.py', 'ce-edge', 1, 'ce-edge-route legacy command check'),
        ('tools/move-layout.py', 'ce-edge', 1, '/etc/ce-edge/door.d migration path'),
        # Upstream repos, theme, Hermes skin, and repo docs/generators (Group C/E)
        ('kit/browser/engine/README.md', 'j3w1', 1, 'browser engine repository documentation'),
        ('kit/browser/extension/PROTOCOL.md', 'j3w1', 2, 'browser extension protocol documentation'),
        ('kit/browser/guide.md', '/home/j3w1', 1, 'browser operator guide documentation'),
        ('kit/browser/guide.md', 'j3w1', 15, 'browser operator guide documentation'),
        ('kit/browser/ui/static/om-dashboard.js', 'j3w1', 1, 'upstream j3w1/os issue ref regex'),
        ('kit/browser/ui/static/om-page-releases.js', 'j3w1', 2, 'upstream j3w1/os and j3w1/pod release repos'),
        ('kit/templates/hermes-managed.yaml', 'j3w1', 1, 'Hermes skin name j3w1'),
        ('kit/templates/hermes-seed/skins/j3w1.yaml', 'j3w1', 2, 'Hermes skin file j3w1'),
        ('tools/gen-theme.py', 'j3w1', 8, 'upstream j3w1/theme generator'),
        ('tools/render-model-strategy.py', 'j3w1', 2, 'upstream j3w1/pod#452 link and PROFILES.md template line rendered from settings at install (proven by test_settings_step2a.py:199-201)'),
        # Guides under docs/ (exact-count allowlist for upstream repos, built-in skin/vault domain, and ce-edge gateway)
        ('docs/agents/HERMES.md', 'j3w1', 2, 'Built-in Hermes display skin filename skins/j3w1.yaml and config display.skin: j3w1.'),
        ('docs/agents/MODEL-STRATEGY.md', 'j3w1', 1, 'Public upstream Pod issue reference j3w1/pod#452.'),
        ('docs/agents/ROLES.md', 'j3w1', 1, 'Public upstream theme issue selector example j3w1/theme#6.'),
        ('docs/browser/BROWSER-UI.md', 'ce-edge', 4, 'Optional ce-edge gateway host example and /etc/ce-edge/certs/<name> path.'),
        ('docs/browser/BROWSER-UI.md', 'j3w1', 2, 'Public upstream j3w1/theme repository references for dark default profile and scrollbar component.'),
        ('docs/reference/COMMANDS.md', 'ce-edge', 1, 'Optional ce-edge gateway product reference rendered from kit/lib/omctl/registry.py.'),
        ('docs/reference/SOURCES.md', 'j3w1', 1, 'Public upstream github.com/j3w1/pod source repository address in component inventory.'),
        ('docs/run/ADMIN.md', 'ce-edge', 1, 'Gateway wire protocol identifier ce-edge/v1.'),
        ('docs/run/ADMIN.md', 'j3w1', 1, 'Public upstream j3w1/os repository reference for the read-only issue preview.'),
        ('docs/run/MAINTAIN.md', 'j3w1', 2, 'Public upstream j3w1/os repository and signer workflow in release attestation verification.'),
        ('docs/run/PREVIEWS.md', 'ce-edge', 2, 'Gateway client config path /etc/ce-edge/client.conf and ce-edge/v1 wire protocol.'),
        ('docs/run/SSH.md', 'ce-edge', 1, 'Gateway client config path /etc/ce-edge/client.conf.'),
        ('docs/secure/SECRETS.md', 'j3w1', 1, 'Fixed built-in vault domain name j3w1 kept for existing encrypted vault layout.'),
        ('docs/secure/SECURITY.md', 'j3w1', 3, 'Public upstream j3w1/os release repository references in update verification.'),
        # Step-1 fallback defaults (removed in final Step-1 lift PR after live dev readback)
        ('kit/lib/om_settings.py', '/home/j3w1', 1, 'temporary Step-1 fallback default'),
        ('kit/lib/om_settings.py', 'ce-edge', 6, 'temporary Step-1 fallback default'),
        ('kit/lib/om_settings.py', 'j3w1', 5, 'temporary Step-1 fallback default'),
    )

    def test_no_unlisted_default_identity_or_machine_names_in_shipped_files(self):
        pattern, upstream_span = self._fixed_name_matchers()
        expected = Counter({(path, name): count for path, name, count, _ in self.RETAINED})

        files = subprocess.check_output(
            ['git', 'ls-files', 'kit/', 'tools/', 'machines/', 'docs/', 'install.sh'],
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
            found.update(self._scan_source(rel, text, pattern, upstream_span))

        if found != expected:
            diff_lines: list[str] = []
            for key in sorted(set(found) | set(expected)):
                f_cnt, e_cnt = found.get(key, 0), expected.get(key, 0)
                if f_cnt != e_cnt:
                    diff_lines.append(f'  {key[0]}: {key[1]} found={f_cnt} expected={e_cnt}')
            self.fail(
                f'Unlisted or mismatched default identity/machine names ({len(diff_lines)} diffs):\n'
                + '\n'.join(diff_lines)
            )

    def test_new_unlisted_j3w1_in_allowlisted_files_is_still_caught(self):
        """Exact-count allowlist never grants a whole-file pass: a new j3w1 in allowlisted code or docs fails."""
        pattern, upstream_span = self._fixed_name_matchers()
        expected = Counter({(path, name): count for path, name, count, _ in self.RETAINED})
        for rel, allowed_count in (
            ('kit/lib/om_toolchain.py', 5),
            ('kit/lib/om_install.py', 1),
            ('docs/run/ADMIN.md', 1),
        ):
            with self.subTest(path=rel):
                self.assertEqual(expected[(rel, 'j3w1')], allowed_count)
                original = (support.ROOT / rel).read_text(encoding='utf-8')
                baseline = self._scan_source(rel, original, pattern, upstream_span)
                self.assertEqual(baseline[(rel, 'j3w1')], allowed_count)
                mutated = original + "\n_UNLISTED_OWNER_TEST = 'j3w1'\n"
                after = self._scan_source(rel, mutated, pattern, upstream_span)
                self.assertEqual(after[(rel, 'j3w1')], allowed_count + 1)
                with self.assertRaises(AssertionError):
                    self.assertEqual(after[(rel, 'j3w1')], expected[(rel, 'j3w1')])

    def test_js_css_comment_stripper_skips_comments_but_keeps_names_in_strings_beside_slashes(self):
        js_sample = (
            '/* block comment naming j3w1 */\n'
            '// line comment naming j3w1\n'
            'const re = /["\'`]/g; // regex-followed comment naming j3w1\n'
            'const afterRe = "https://example.test//j3w1"; // trailing comment j3w1\n'
            "const s = 'prefix // j3w1 /* still in string */';\n"
            'const t = `// ${x} j3w1`;\n'
            "const nested = `a ${x ? `b // j3w1` : ''} c`; /* note j3w1 */\n"
        )
        stripped_js = _strip_js_css_comments(js_sample, allow_line_comments=True)
        self.assertNotIn('block comment', stripped_js)
        self.assertNotIn('line comment', stripped_js)
        self.assertNotIn('regex-followed comment', stripped_js)
        self.assertNotIn('trailing comment', stripped_js)
        self.assertNotIn('note j3w1', stripped_js)
        self.assertIn('"https://example.test//j3w1"', stripped_js)
        self.assertIn("'prefix // j3w1 /* still in string */'", stripped_js)
        self.assertIn('`// ${x} j3w1`', stripped_js)
        self.assertIn('`b // j3w1`', stripped_js)

        css_sample = '/* theme comment j3w1 */\n.x::after { content: "/* j3w1 */"; }\n'
        stripped_css = _strip_js_css_comments(css_sample, allow_line_comments=False)
        self.assertNotIn('theme comment', stripped_css)
        self.assertIn('"/* j3w1 */"', stripped_css)


if __name__ == '__main__':
    unittest.main()
