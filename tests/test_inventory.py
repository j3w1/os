"""The installation inventory: every pin and prerequisite belongs to a declared component."""
import io
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import idle_clock
from support import ROOT
import om_install as inst
import om_inventory as inv


class InventoryTests(unittest.TestCase):
    """Runtime dependencies must be declared."""

    def setUp(self):
        self.pins = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())

    def test_every_pin_belongs_to_a_component_and_every_named_pin_exists(self):
        named = {key for c in inv.COMPONENTS for key in c['pins']}
        unowned = set(self.pins) - named - set(inv.PIN_METADATA)
        self.assertEqual(unowned, set(), 'a pin no component declares')
        self.assertEqual(named - set(self.pins), set(), 'a component names a pin that does not exist')

    def test_every_component_says_everything_the_inventory_promises(self):
        for c in inv.COMPONENTS:
            with self.subTest(c['name']):
                for field in ('role', 'need', 'identity', 'locked', 'source', 'path', 'install', 'verify', 'setup'):
                    self.assertTrue(str(c[field]).strip(), field)
                self.assertIn(c['need'], (inv.REQUIRED, inv.OPTIONAL))

    def test_what_om_commands_run_is_declared_for_the_role_that_runs_it(self):
        # Runtime prerequisites of CE's own commands, not an exhaustive package list.
        dev = {'polkit': 'pkcheck (Hermes observation bus guard)', 'age': 'Hermes preservation',
               'zstd': 'Hermes preservation', 'git-lfs': 'Hermes preservation', 'nodejs': 'node',
               'npm': 'npm tools', 'git': 'git', 'github-cli': 'gh', 'doctl': 'doctl', 'uv': 'uv',
               'php': 'php', 'composer': 'composer', 'bind': 'dig', 'nftables': 'nft', 'tailscale': 'tailscale',
               'unzip': 'archive extraction', 'curl': 'tool downloads'}
        for package, why in dev.items():
            with self.subTest(package):
                self.assertIn(package, inst.DEV_PACKAGES, why)

    def test_a_missing_provided_requirement_installs_its_package(self):
        self.assertEqual(inst.PROVIDED, {})
        with (patch.dict(inst.PROVIDED, dev={'editor': 'example-editor'}),
              patch.object(inst, 'capture', return_value=(127, 'editor git')) as capture):
            self.assertEqual(inst.missing_packages('dev'), ['example-editor', 'git'])
        self.assertIn('editor', capture.call_args[0][0], 'the requirement is checked as a provide')
        with patch.object(inst, 'capture', return_value=(0, '')):
            self.assertEqual(inst.missing_packages('dev'), [])

    def test_browser_fonts_are_dev_dependencies_and_missing_fonts_are_reported(self):
        # #187: Chromium otherwise displays Chinese text as boxes on a fresh dev install.
        fonts = {'noto-fonts-cjk', 'noto-fonts-emoji'}
        self.assertEqual(fonts & set(inv.packages('dev')), fonts)
        browser = next(c for c in inv.COMPONENTS if c['name'] == 'OM Browser (Chromium workstation)')
        for font in fonts:
            self.assertIn(font, browser['identity'])
        with patch.object(inst, 'capture', return_value=(127, 'noto-fonts-cjk\nnoto-fonts-emoji\n')) as capture:
            self.assertEqual(set(inst.missing_packages('dev')), fonts)
        command = capture.call_args[0][0]
        self.assertEqual(command[:2], ['pacman', '-T'])
        self.assertTrue(fonts <= set(command[2:]), 'missing-font repair must check both declared fonts')

    def test_oxipng_is_a_dev_only_package_and_missing_oxipng_is_reported(self):
        self.assertIn('oxipng', inv.packages(inv.DEV))
        self.assertIn('oxipng', inst.DEV_PACKAGES)
        with patch.object(inst, 'capture', return_value=(127, 'oxipng\n')) as capture:
            self.assertEqual(inst.missing_packages(inv.DEV), ['oxipng'])
        command = capture.call_args[0][0]
        self.assertEqual(command[:2], ['pacman', '-T'])
        self.assertIn('oxipng', command[2:])

    def test_chat_image_decoder_is_a_dev_only_package_and_is_checked_by_repair(self):
        package = 'python-pillow'
        self.assertIn(package, inst.DEV_PACKAGES)
        with patch.object(inst, 'capture', return_value=(127, package + '\n')) as capture:
            self.assertEqual(inst.missing_packages(inv.DEV), [package])
        command = capture.call_args[0][0]
        self.assertEqual(command[:2], ['pacman', '-T'])
        self.assertIn(package, command[2:])

    def test_markdown_renderer_is_a_dev_only_package_and_is_checked_by_repair(self):
        package = 'python-markdown-it-py'
        self.assertIn(package, inst.DEV_PACKAGES)
        with patch.object(inst, 'capture', return_value=(127, package + '\n')) as capture:
            self.assertEqual(inst.missing_packages(inv.DEV), [package])
        command = capture.call_args[0][0]
        self.assertEqual(command[:2], ['pacman', '-T'])
        self.assertIn(package, command[2:])

    def test_foundation_and_missing_repair_never_request_old_engine_packages(self):
        for role in (inv.DEV,):
            with self.subTest(role=role), patch.object(inst, 'capture', return_value=(0, '')) as capture:
                self.assertFalse({'docker', 'containerd'} & set(inst.packages_for(role)))
                self.assertFalse({'docker.service', 'containerd.service'} & set(inv.SERVICES[role]))
                self.assertEqual(inst.missing_packages(role), [])
                self.assertFalse({'docker', 'containerd'} & set(capture.call_args.args[0]))
        self.assertTrue({'podman', 'runc'} <= set(inst.packages_for(inv.DEV)))

class AuthoritativeInventoryTests(unittest.TestCase):
    """2.27.0: packages, units and tools were listed by hand in several modules; foundation,
    --missing, the toolchain report, docs and the verifier now read the one inventory."""

    def setUp(self):
        self.pins = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())

    def test_node_source_and_provider_are_dev_only(self):
        row = next(row for row in inv.COMPONENTS if 'node_major' in row['pins'])
        self.assertEqual((row['role'], row['source']), ('dev', 'Arch extra/nodejs'))
        providers = {'nodejs', 'nodejs-lts-krypton'}
        self.assertEqual(providers.intersection(inv.packages('dev')), {'nodejs'})

    def test_hermes_inventory_declares_the_upstream_tui_build_lock(self):
        row = next(row for row in inv.COMPONENTS if 'hermes' in row['pins'])
        self.assertIn('uv.lock', row['locked'])
        self.assertIn('pnpm-lock.yaml', row['locked'])
        self.assertIn('--ignore-scripts', row['locked'])

    def test_foundation_installs_exactly_the_declared_packages_and_units(self):
        self.assertEqual(list(inst.DEV_PACKAGES), inv.packages('dev'))
        self.assertEqual(inst.PROVIDED, inv.PROVIDED)
        for role, names in inv.PACKAGES.items():
            with self.subTest(role):
                self.assertEqual(len(names), len(set(names)), 'a package is declared twice')
                self.assertTrue(set(inv.BASE_SERVICES) <= set(inv.SERVICES[role]))
        self.assertIn('passt', inv.packages('dev'), 'the verifier boots containers with user-mode networking')

    def test_foundation_enables_every_declared_unit(self):
        import inspect
        dev = inspect.getsource(inst.configure_units)
        self.assertIn("SERVICES['dev']", dev)

    def test_missing_and_the_toolchain_report_read_the_same_tools(self):
        import om_toolchain as tc
        self.assertEqual(tc.TOOLS, tuple(inv.TOOLS))
        for tool, d in inv.TOOLS.items():
            with self.subTest(tool):
                self.assertIsNotNone(inv.pin_value(self.pins, d['pin']), 'its pin path exists')
                if tool == 'junie':
                    self.assertEqual((d['via'], d['need']), ('unmanaged', inv.OPTIONAL))
                    self.assertEqual(d['pin'], ('junie_build',))
                    self.assertEqual(next(c['pins'] for c in inv.COMPONENTS if c['name'] == 'Junie'),
                                     ('junie_build', 'junie_sha256'))
                else:
                    self.assertIn(d['via'], ('pinned', 'package', 'release'))
                owners = [c for c in inv.COMPONENTS if d['pin'][0] in c['pins']]
                self.assertTrue(owners, 'a component declares its pin')
        self.assertEqual(inv.TOOLS['hermes']['need'], inv.OPTIONAL, 'optional stays optional')
        self.assertNotIn('hermes', inv.pinned_tools())
        self.assertNotIn('node', inv.pinned_tools(), 'node arrives as a package')

    def test_missing_wants_exactly_the_pinned_tools(self):
        import om_machine_update as update, om_toolchain as tc
        with patch.object(inst, 'missing_packages', return_value=[]), \
             patch.object(tc, 'observations', return_value={t: tc.missing('absent') for t in inv.TOOLS}):
            found = update.missing_components(ROOT / 'kit', 'dev')
        self.assertEqual(sorted(found['tools']), sorted(inv.pinned_tools()))

    def test_setup_is_never_missing_software(self):
        ids = [s['id'] for s in inv.SETUP]
        self.assertEqual(len(ids), len(set(ids)))
        for s in inv.SETUP:
            self.assertEqual(s['role'], inv.DEV)
            self.assertNotIn(s['id'], inv.TOOLS)
        import inspect, om_machine_update as update
        self.assertNotIn('SETUP', inspect.getsource(update.missing_components))

    def test_every_component_has_a_known_kind(self):
        for c in inv.COMPONENTS:
            self.assertIn(c['kind'], ('source', 'package-set', 'tool', 'service', 'prerequisite'), c['name'])

    def test_every_installer_sensitive_pattern_names_tracked_files(self):
        import fnmatch, subprocess
        tracked = subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True, text=True).stdout.split()
        if not tracked:
            self.skipTest('not a git checkout')
        for pattern in inv.INSTALL_SENSITIVE:
            with self.subTest(pattern):
                self.assertTrue([f for f in tracked if fnmatch.fnmatch(f, pattern)])

    def test_the_optional_viewer_units_are_installer_inputs_and_never_always_on(self):
        import fnmatch
        expected = {'om-browser-ui-tls.socket': 'disabled', 'om-browser-tls.socket': 'disabled',
                    'om-browser-tls.service': 'static', 'om-browser-tls-renew.service': 'static',
                    'om-browser-tls-renew.timer': 'disabled'}
        self.assertEqual(inv.BROWSER_VIEWER_UNITS, expected)
        paths = ['kit/templates/' + name for name in expected] + ['kit/lib/om_browser_tls.py', 'kit/bin/om-browser-tls']
        for path in paths:
            self.assertTrue(any(fnmatch.fnmatch(path, pattern) for pattern in inv.INSTALL_SENSITIVE), path)
        self.assertFalse(set(expected) & set(inv.SERVICES[inv.DEV]), 'only explicit setup/enable owns these units')
        component = next(c for c in inv.COMPONENTS if c['name'] == 'OM Browser private-name TLS')
        self.assertEqual((component['role'], component['need']), (inv.DEV, inv.OPTIONAL))


class DoctorInstallRowTests(unittest.TestCase):
    def test_the_doctor_reports_installation_completeness_from_the_inventory(self):
        import om_doctor as d, om_machine_update as update
        empty = {'packages': [], 'targets': [], 'package_blocked': None, 'tools': [], 'conflicts': [], 'not_inspectable': []}
        with patch.object(update, 'missing_components', return_value=empty):
            self.assertEqual(d.install_row(ROOT / 'kit')[0], 'PASS')
        with patch.object(update, 'missing_components', return_value=dict(empty, packages=['passt'], tools=['pod'])):
            level, check, detail = d.install_row(ROOT / 'kit')
        self.assertEqual((level, check), ('FAIL', 'install'))
        self.assertIn('passt, pod', detail)
        self.assertIn('update apply --missing', detail)
        with patch.object(update, 'missing_components', return_value=dict(empty, not_inspectable=['pnpm: PermissionError'])):
            self.assertEqual(d.install_row(ROOT / 'kit')[0], 'NOT_TESTED')
        with patch.object(update, 'missing_components', side_effect=OSError('no pacman')):
            self.assertEqual(d.install_row(ROOT / 'kit')[0], 'NOT_TESTED')


class InstallSplitInventoryTests(unittest.TestCase):
    def test_install_kit_includes_delegated_pod_verifier(self):
        self.assertIn('bin/om-pod-verifier', inst.source_files(ROOT / 'kit'))

    def test_closed_lists_partition_the_reviewed_existing_paths_without_runtime_globs(self):
        import ast
        import fnmatch
        policy = dict(runtime=inv.INSTALLED_RUNTIME_PATHS, exempt=inv.NONINSTALLED_PATHS,
                      structure=inv.INSTALL_STRUCTURE_EXACT, structure_globs=inv.INSTALL_STRUCTURE_GLOBS)
        self.assertEqual(len(policy['exempt']), 356)
        self.assertGreaterEqual(len(policy['runtime']), 377)
        self.assertFalse(set(policy['runtime']) & set(policy['exempt']))
        for name in ('runtime', 'exempt'):
            self.assertEqual(tuple(sorted(set(policy[name]))), policy[name])
            self.assertFalse(any(any(c in path for c in '*?[') for path in policy[name]))
        for path in ('kit/lib/om_install.py', 'kit/lib/om_inventory.py', 'tools/verify-release.py',
                     'docs/agents/ROLES.md', 'docs/run/ADMIN.md', 'docs/agents/HERMES.md', 'docs/browser/BROWSER.md', 'docs/agents/MODEL-STRATEGY.md'):
            self.assertIn(path, policy['structure'])
        self.assertEqual(policy['structure_globs'], ('kit/00-*', 'kit/templates/**'))
        self.assertTrue(all(not any(fnmatch.fnmatchcase(p, pattern) for pattern in policy['structure_globs'])
                            and p not in policy['structure'] for p in policy['runtime']))
        self.assertEqual(inv.INSTALL_SENSITIVE, ('install.sh', 'kit/**',
                         'docs/agents/ROLES.md', 'docs/run/ADMIN.md', 'docs/agents/HERMES.md', 'docs/browser/BROWSER.md', 'docs/agents/MODEL-STRATEGY.md',
                     'docs/run/PROJECTS.md', 'docs/run/MAINTAIN.md', 'docs/run/PREVIEWS.md', 'docs/secure/SECRETS.md', 'docs/run/TRAPS.md', 'docs/agents/ORCA.md',
                         ))
        source = (ROOT / 'kit/lib/om_inventory.py').read_text()
        nodes = {n.targets[0].id: n.value for n in ast.parse(source).body if isinstance(n, ast.Assign)
                 and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
        self.assertEqual(ast.dump(nodes['INSTALLED_RUNTIME_PATHS']),
                         ast.dump(ast.parse('installed_runtime_paths()', mode='eval').body))
        for name in ('INSTALLED_RUNTIME_EXCLUDES', 'NONINSTALLED_PATHS'):
            self.assertEqual(ast.literal_eval(nodes[name]), getattr(inv, name))

    def test_derived_runtime_paths_match_installed_kit_assets_and_catch_changes(self):
        import fnmatch
        installed = {
            pathlib.Path(src).relative_to(ROOT).as_posix()
            for rel, src in inst.source_files(ROOT / 'kit').items()
            if not rel.startswith('docs/')
        }
        expected = tuple(sorted(
            p for p in installed
            if p not in inv.INSTALL_STRUCTURE_EXACT
            and not any(fnmatch.fnmatchcase(p, g) for g in inv.INSTALL_STRUCTURE_GLOBS)
        ))
        self.assertEqual(inv.INSTALLED_RUNTIME_PATHS, expected)
        self.assertEqual(inv.installed_runtime_paths(ROOT), expected)
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            for rel in (
                'kit/bin/om-demo',
                'kit/lib/om_demo.py',
                'kit/lib/om_install.py',
                'kit/lib/__pycache__/om_demo.cpython-313.pyc',
                'kit/templates/om-demo.service',
                'kit/00-demo.sh',
                'kit/browser/engine/test/demo.test.js',
                'kit/browser/extension/test/demo.test.js',
                'kit/VERSION',
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('x')
            self.assertEqual(inv.installed_runtime_paths(root), ('kit/bin/om-demo', 'kit/lib/om_demo.py'))
            (root / 'kit/lib/om_demo.py').unlink()
            self.assertEqual(inv.installed_runtime_paths(root), ('kit/bin/om-demo',))


#: What a source tree holds that Git never tracks here: Git's own entry and interpreter caches (.gitignore).
TREE_NOISE = frozenset({'.git', '__pycache__', '.venv', '.pytest_cache'})


def source_tree(root):
    """Every file under root as sorted relative paths, without Git. A walk cannot tell tracked from untracked, so an
    untracked stray file reads as tracked: it can only add drift, never hide it. A CI checkout holds tracked files."""
    out = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in TREE_NOISE)
        out += [pathlib.Path(folder, name).relative_to(root).as_posix() for name in files
                if name not in TREE_NOISE and not name.endswith(('.pyc', '.pyo', '.pyd'))]
    return sorted(out)


def install_split_drift(root=ROOT):
    """#395: how the closed install-split lists differ from the source tree and om_install.source_files, Git-free:
    {'runtime_unlisted', 'runtime_not_installed', 'exempt_unlisted', 'exempt_installed', 'listed_missing'}."""
    import fnmatch
    tree = set(source_tree(root))
    structure = {p for p in tree if p in inv.INSTALL_STRUCTURE_EXACT
                 or any(fnmatch.fnmatchcase(p, g) for g in inv.INSTALL_STRUCTURE_GLOBS)}
    installed = {pathlib.Path(s).relative_to(root).as_posix() for s in inst.source_files(root / 'kit').values()}
    runtime, exempt = set(inv.INSTALLED_RUNTIME_PATHS), set(inv.NONINSTALLED_PATHS)
    want_runtime, want_exempt = (installed & tree) - structure, tree - structure - installed
    return {'runtime_unlisted': sorted(want_runtime - runtime),
            'runtime_not_installed': sorted(runtime - want_runtime - exempt),
            'exempt_unlisted': sorted(want_exempt - exempt - runtime),
            'exempt_installed': sorted(exempt & want_runtime),
            'listed_missing': sorted((runtime | exempt) - tree)}


class InstallSplitDriftTests(unittest.TestCase):
    """#395: the closed lists stay in step with the tree. While the split is off (j3w1's lead decided no per-file
    refreeze until the change that turns it on), the drift is reported, not failed."""

    def test_the_tree_walk_and_the_installed_mapping_see_the_known_files(self):
        tree = source_tree(ROOT)
        self.assertEqual(tree, sorted(set(tree)))
        for path in ('kit/lib/om_install.py', 'kit/bin/omctl', 'tests/test_inventory.py', 'docs/agents/ROLES.md'):
            self.assertIn(path, tree)
        self.assertFalse([p for p in tree if p.startswith('.git/') or p == '.git' or '__pycache__' in p.split('/')])
        drift = install_split_drift()
        self.assertEqual(set(drift), {'runtime_unlisted', 'runtime_not_installed', 'exempt_unlisted',
                                      'exempt_installed', 'listed_missing'})
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            for path in ('kit/lib/om_new.py', 'tests/test_new.py', '.git', 'kit/lib/__pycache__/x.pyc'):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text('')
            fake = install_split_drift(root)
            self.assertIn('kit/lib/om_new.py', fake['runtime_unlisted'])
            self.assertIn('tests/test_new.py', fake['exempt_unlisted'])
            self.assertIn(inv.INSTALLED_RUNTIME_PATHS[0], fake['listed_missing'])
        # Informational while the split is off: the drift is printed, never failed.
        found = {k: v for k, v in drift.items() if v}
        if found:
            print(f'\ninstall-split drift (informational, #395): {json.dumps(found, sort_keys=True)}', file=sys.stderr)


VERIFIER = ROOT / 'kit/bin/om-pod-verifier'
REQUEST = {'schema': 'pod-authorization/v1', 'action': 'delegated',
           'repository': 'j3w1/os', 'objective': 'issue-1227', 'kind': 'one-more-round'}


class PodVerifierTests(unittest.TestCase):
    def invoke(self, body):
        env = {key: value for key, value in os.environ.items()
               if key not in ('ORCA_TERMINAL_HANDLE', 'ORCA_PANE_KEY')}
        result = idle_clock.run([str(VERIFIER)], input=body, idle=5, check=True, env=env)
        self.assertEqual(result.stderr, b'')
        reply = json.loads(result.stdout)
        self.assertIs(reply['verified'], False)
        self.assertNotIn('window', reply)
        return reply

    def test_card_bound_verifier_echoes_the_authoritative_window(self):
        request = {**REQUEST, 'kind': 'scope', 'card': 'oq-' + '8' * 24,
                   'scope': 'Keep the existing interface.'}
        sender = {'handle': 'term_fixture', 'pane': 'tab:pane'}
        window = {'id': 'test-window', 'started_at': '2026-12-18T00:30:00+08:00', 'start_words': 'AFK'}
        stdout = io.StringIO()
        with (
            patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': sender['handle'], 'ORCA_PANE_KEY': sender['pane']}),
            patch('om_telegram_relay.exchange', return_value={'ok': True, 'window': window}) as exchange,
            patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))),
            patch('sys.stdout', stdout),
        ):
            runpy.run_path(str(VERIFIER), run_name='__main__')
        self.assertEqual(json.loads(stdout.getvalue()), {**request, 'verified': True, 'window': window})
        self.assertEqual(exchange.call_args.args[1], {
            'v': 1, 'op': 'owner.afk.delegate', 'id': request['card'], 'sender': sender,
            'repository': request['repository'], 'objective': request['objective'], 'kind': request['kind'],
            'scope': request['scope'],
        })

    def test_real_invocation_refuses_merge_and_other_actions(self):
        for action in ('merge', 'orca_window', 'authorize', 'yolo', 'owner.decision.verify', 'arbitrary', ''):
            with self.subTest(action=action):
                request = {**REQUEST, 'action': action}
                if action == 'merge':
                    request = {'schema': REQUEST['schema'], 'action': action, 'objective': REQUEST['objective'],
                               'repository': REQUEST['repository'], 'target': 'train', 'pr': 12,
                               'candidate': 'a' * 40, 'tree': 'b' * 40}
                self.assertEqual(self.invoke(json.dumps(request).encode())['reason'], 'unsupported_request')

    def test_inactive_delegated_verdict_binds_the_exact_request(self):
        for kind in ('one-more-round', 'split'):
            with self.subTest(kind=kind):
                request = {**REQUEST, 'kind': kind}
                self.assertEqual(self.invoke(json.dumps(request).encode()),
                                 {**request, 'verified': False, 'reason': 'delegation_inactive'})

    def test_card_bound_progress_requests_echo_the_full_subject(self):
        requests = (
            {**REQUEST, 'card': 'card-1', 'failed_reviews': ['acme--widgets/widget#17']},
            {**REQUEST, 'kind': 'split', 'card': 'card-2',
             'failed_reviews': ['acme--widgets/earlier#10', 'acme--widgets/widget#17']},
            {**REQUEST, 'kind': 'scope', 'card': 'card-43', 'scope': 'Keep the current interface.'},
            {**REQUEST, 'kind': 'scope', 'card': 'card-44', 'scope': '🧪' * 2000},
        )
        for request in requests:
            with self.subTest(kind=request['kind'], card=request['card']):
                self.assertEqual(self.invoke(json.dumps(request).encode()),
                                 {**request, 'verified': False, 'reason': 'delegation_inactive'})

    def test_card_binding_requires_exactly_the_subject_for_the_choice(self):
        cap = {**REQUEST, 'card': 'card-1', 'failed_reviews': ['acme--widgets/widget#17']}
        scope = {**REQUEST, 'kind': 'scope', 'card': 'card-43', 'scope': 'Keep the current interface.'}
        invalid = (
            {**cap, 'scope': scope['scope']}, {**scope, 'failed_reviews': cap['failed_reviews']},
            {**cap, 'card': 'with space'}, {**cap, 'card': 'a' * 201},
            {**cap, 'failed_reviews': []}, {**cap, 'failed_reviews': [False]},
            {**cap, 'failed_reviews': [' ']},
            {**cap, 'kind': 'park'}, {**cap, 'kind': 'drop'}, {**cap, 'kind': 'hold'},
            {**cap, 'kind': 'stop'}, {**cap, 'kind': 'scope'},
            {**scope, 'kind': 'split'}, {**scope, 'scope': ' '}, {**scope, 'scope': 'a' * 2001},
            {key: value for key, value in cap.items() if key != 'card'},
            {key: value for key, value in scope.items() if key != 'scope'},
        )
        for request in invalid:
            with self.subTest(request=request):
                self.assertEqual(self.invoke(json.dumps(request).encode())['reason'], 'unsupported_request')

    def test_verifier_forwards_failed_reviews_to_broker(self):
        import importlib.machinery
        import importlib.util
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader('om_pod_verifier_mod', str(VERIFIER))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        sent = []
        window = {'id': 'win-1', 'started_at': '2026-12-20T00:00:00+08:00', 'start_words': 'AFK'}

        def fake_exchange(sock, req, timeout=20):
            sent.append(req)
            return {'ok': True, 'window': window}

        binding = {**REQUEST, 'card': 'oq-' + 'a' * 24, 'failed_reviews': ['acme--widgets/widget#17']}
        with (mock.patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_1', 'ORCA_PANE_KEY': 'tab:leaf'}),
              mock.patch('om_telegram_relay.exchange', side_effect=fake_exchange)):
            self.assertEqual(mod.live_afk_window(binding), window)
        self.assertEqual(sent[-1]['failed_reviews'], ['acme--widgets/widget#17'])

    def test_refuses_unbound_requests_and_caller_supplied_authority(self):
        invalid = [
            {**REQUEST, 'kind': 'merge'}, {**REQUEST, 'kind': []},
            {**REQUEST, 'objective': '../other'}, {**REQUEST, 'repository': 'arbitrary/repo/path'},
            {key: value for key, value in REQUEST.items() if key != 'objective'},
            {**REQUEST, 'schema': 'pod-authorization/v2'},
        ]
        for field, claim in (
            ('verified', True), ('window', {'id': 'made-up'}), ('recommendation', 'one-more-round'),
            ('card', {'age': 1800}), ('risk_paths', []), ('owner_answer', None),
        ):
            invalid.append({**REQUEST, field: claim})
        for request in invalid:
            with self.subTest(request=request):
                self.assertEqual(self.invoke(json.dumps(request).encode())['reason'], 'unsupported_request')

    def test_refuses_malformed_ambiguous_and_oversized_input(self):
        duplicate = json.dumps(REQUEST).encode().replace(
            b'"action": "delegated"', b'"action": "merge", "action": "delegated"'
        )
        for raw in (b'', b'{', b'\xff', b'[]', duplicate, b' ' * (32 * 1024) + json.dumps(REQUEST).encode()):
            with self.subTest(size=len(raw), start=raw[:12]):
                self.assertEqual(self.invoke(raw)['reason'], 'unsupported_request')

    def test_inactive_reply_preserves_local_and_folder_objective_namespaces(self):
        for repository in ('local-0123456789abcdef', 'folder-01234567-89ab-cdef-0123-456789abcdef'):
            with self.subTest(repository=repository):
                request = {**REQUEST, 'repository': repository}
                self.assertEqual(self.invoke(json.dumps(request).encode()),
                                 {**request, 'verified': False, 'reason': 'delegation_inactive'})
        for repository in ('local-0123456789abcde', 'local-0123456789abcdeg', 'folder-01234567-89ab-cdef'):
            with self.subTest(repository=repository):
                request = {**REQUEST, 'repository': repository}
                self.assertEqual(self.invoke(json.dumps(request).encode())['reason'], 'unsupported_request')

    def test_refuses_choices_that_would_stop_work(self):
        for kind in ('park', 'drop', 'hold', 'stop', 'Park this work', 'Drop the objective',
                     'Put the work on hold', 'Stop here', 'Pause until morning'):
            with self.subTest(kind=kind):
                request = {**REQUEST, 'kind': kind}
                self.assertEqual(self.invoke(json.dumps(request).encode())['reason'], 'unsupported_request')
        for option in ('Park this work', 'Drop the objective', 'Put the work on hold', 'Stop here'):
            with self.subTest(option=option):
                request = {**REQUEST, 'option': option}
                self.assertEqual(self.invoke(json.dumps(request).encode())['reason'], 'unsupported_request')


class OrphanDropVerifierTests(unittest.TestCase):
    def setUp(self):
        from om_roles_thin import placement

        self.handle = 'term_lead'
        self.runtime = '9b7abb19-e8bd-4d50-bad9-5f46f62a68ed'
        self.pane = 'lead-tab:lead-leaf'
        place = placement('lead', 'os')
        self.worktree = place['worktree']
        self.provider = {'pid': 1234, 'start_ticks': '100'}
        route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}
        self.record = {
            'role': 'lead', 'project': 'os', 'state': 'running', 'host': 'local',
            'worktree': self.worktree, 'terminal': self.handle, 'orca_runtime': self.runtime,
            'incarnation': 'lead-incarnation', 'pane_key': self.pane, 'run': 'run_lead', 'run_generation': 4,
            'provider_process': self.provider, 'provider_session': 'e6e849c6-d8c0-47f2-85e9-2eb741106903',
            'effective_route': route, 'requested_route': route,
            'branch': place['branch'], 'boot_id': '44b1ba4d-fe0e-46ea-b923-9d6d9871391b', 'status_nonce': 'a' * 32,
        }
        self.terminal = {
            'handle': self.handle, 'worktreePath': self.worktree, 'worktreeId': 'lead-worktree',
            'incarnationId': 'lead-incarnation', 'tabId': 'lead-tab', 'leafId': 'lead-leaf',
            'executionHostId': 'local', 'connected': True, 'orphaned': False, 'agentIdentity': 'claude',
        }
        self.run = {
            'id': 'run_lead', 'coordinator_handle': self.handle, 'coordinator_pane_key': self.pane,
            'consumer_generation': 4, 'legacy': 0,
        }
        self.request = {
            'schema': REQUEST['schema'], 'action': 'drop-orphan', 'repository': REQUEST['repository'],
            'objective': 'issue-970', 'run': 'run_76f1042f4dcd',
        }

    def invoke(self, request, *, process_matches=True, run_runtime=None, status='live'):
        def orca(*words):
            if words == ('terminal', 'show', '--terminal', self.handle):
                result = {'terminal': self.terminal}
                runtime = self.runtime
            else:
                self.assertEqual(words, ('orchestration', 'run-current', '--from', self.handle, '--full'))
                result = {'run': self.run}
                runtime = run_runtime or self.runtime
            return {'ok': True, 'result': result, '_meta': {'runtimeId': runtime}}

        role_status = {'ok': True, 'code': 'status_ok', 'native_state': status, 'record': self.record}
        status_result = subprocess.CompletedProcess([], 0, json.dumps(role_status).encode(), b'')
        stdout = io.StringIO()
        with (
            patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': self.handle, 'ORCA_PANE_KEY': self.pane}),
            patch('om_release_jobs.LocalOrca.orca', side_effect=orca),
            patch('om_coordinator_launch.direct_worktree', return_value=('os', 'lead')),
            patch('om_coordinator_launch.analyst_pane_matches', return_value=True),
            patch('om_coordinator_launch.identity', return_value=self.provider),
            patch('om_hermes_broker.canonical_origin_repository', return_value=REQUEST['repository']),
            patch('om_roles_thin.descendant', return_value=process_matches),
            patch('subprocess.run', return_value=status_result),
            patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))),
            patch('sys.stdout', stdout),
        ):
            runpy.run_path(str(VERIFIER), run_name='__main__')
        return json.loads(stdout.getvalue())

    def test_live_lead_gets_exact_verdict_for_both_orphans(self):
        for objective, run in (('issue-970', 'run_76f1042f4dcd'), ('issue-874', 'run_d3fb53e24ee2')):
            with self.subTest(objective=objective):
                request = {**self.request, 'objective': objective, 'run': run}
                self.assertEqual(self.invoke(request), {**request, 'verified': True})

    def test_request_cannot_supply_authority_or_name_another_repository(self):
        for request in (
            {**self.request, 'verified': True},
            {**self.request, 'run': []},
            {**self.request, 'repository': 'local-0123456789abcdef'},
            {**self.request, 'repository': 'another-owner/os'},
        ):
            with self.subTest(request=request):
                self.assertIs(self.invoke(request)['verified'], False)

    def test_unproved_live_lead_is_refused(self):
        for result in (
            self.invoke(self.request, process_matches=False),
            self.invoke(self.request, status='absent'),
            self.invoke(self.request, run_runtime='5a318f96-f79a-4d1e-9f52-b4119a82be0a'),
        ):
            self.assertIs(result['verified'], False)

        for data, field, wrong in (
            (self.record, 'role', 'coordinator'), (self.record, 'state', 'parked'),
            (self.record, 'run', 'run_unrelated'), (self.record, 'incarnation', 'old-incarnation'),
            (self.terminal, 'connected', False), (self.terminal, 'orphaned', True),
            (self.run, 'coordinator_handle', 'term_other'), (self.run, 'legacy', 1),
            (self.run, 'consumer_generation', 3), (self.run, 'state', 'closed'),
        ):
            with self.subTest(field=field, wrong=wrong), patch.dict(data, {field: wrong}):
                self.assertIs(self.invoke(self.request)['verified'], False)


if __name__ == '__main__':
    unittest.main()
