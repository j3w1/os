"""Settings boundaries for installation, release and the browser controller."""
import support

from collections import Counter
from contextlib import ExitStack
import copy
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import om_browser
import om_browser_launch as launch
import om_core
import om_install as install
import om_kit
import om_machine_update
import om_release as release
import om_settings as settings
from test_browser_launch import Layout, unlocked
from test_settings import _write_toml

DEFAULTS = settings.fallback_values()
DEFAULT_HOME = Path(DEFAULTS['home'])
DEFAULT_USER = DEFAULTS['linux_user']
DEFAULT_OWNER = DEFAULTS['owner_name']
DEFAULT_GATEWAY = DEFAULTS['gateway']['host']


class SettingsInstallTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(install, 'ETC', self.folder))
        self.enterContext(patch.object(release, 'ETC', self.folder))
        self.enterContext(patch.object(release, 'visible_memory_gib', return_value=64))

    def test_settings_refusal_precedes_host_changes(self):
        data = settings.fallback_values()
        data['machine_name'] = 'forge'
        source = _write_toml(self.folder, 'input.toml', data).read_text()
        path = self.folder / 'settings.toml'
        machine = dict(is_dir=lambda _: True, active_swaps=lambda: [], is_block=lambda _: True)
        self.enterContext(patch.object(settings, 'SETTINGS_PATH', path))
        self.enterContext(patch.object(settings, '_default_machine', return_value=machine))
        self.enterContext(patch.object(install, 'verified_source', return_value=True))
        for action in (lambda: install.main(['dev']), lambda: release.apply('dev'),
                       lambda: release.recovery('dev')):
            for reason, text, home in (('file not found', None, data['home']),
                                       ('invalid TOML', '[', data['home']),
                                       ('does not match', source, '/home/other'),
                                       ('machine_name: replace the invented', source, data['home'])):
                machine['user_info'] = lambda _, home=home: (1000, home)
                with self.subTest(action=action, reason=reason), \
                        patch.object(settings, 'load', wraps=settings.load) as load, \
                        patch.object(om_core, 'require_host') as host, \
                        patch.object(install, 'run') as run, patch.object(release, 'transaction_lock') as lock:
                    if text is not None:
                        reader = patch.object(settings, '_read_file', return_value=text)
                    else:
                        reader = patch.object(settings, '_read_file', wraps=settings._read_file)
                    with reader, self.assertRaisesRegex(settings.SettingsError, reason):
                        action()
                    load.assert_called_once_with(path, allow_missing=False, owner_uid=0,
                                                 check_mode=True, check_machine=True)
                    host.assert_not_called()
                    run.assert_not_called()
                    lock.assert_not_called()

    def test_preflight_checks_an_explicit_settings_file(self):
        data = settings.fallback_values()
        data.update(machine_name='anvil', domain='project.test', web_address='ui.project.test',
                    dev_lan='192.0.2.20', esxi_lan='', public_ipv4='', workstations=['desk-7'])
        data['preview']['address'] = 'previews.project.test'
        data['gateway'].update(host='gateway-7', lan='192.0.2.21')
        data['tailscale']['login'] = ''
        path = _write_toml(self.folder, 'fixture-settings.toml', data)
        machine = {
            'user_info': lambda _: (1000, data['home']),
            'is_dir': lambda _: True,
            'active_swaps': lambda: [],
        }
        with self.owner_stat(path, 0), patch.object(settings, '_default_machine', return_value=machine):
            install.settings_preflight(path)

    def test_display_zone_does_not_set_clock_or_shift_timers(self):
        timers = []
        with patch.object(install, 'run') as run, patch.object(install, 'atomic') as write, \
                patch.object(settings, 'check_not_invented'):
            for zone in ('Asia/Tokyo', 'America/Lima'):
                data = dict(settings.fallback_values(), time_zone=zone)
                with patch.object(settings, 'load', return_value=data), patch.object(om_core, '_DEPLOY', data):
                    install.settings_preflight()
                    docs = release.generated_documents('dev')
                    timers.append({k: v for k, v in docs.items() if k.endswith('.timer')})
                    self.assertNotIn('/etc/localtime', docs)
            run.assert_not_called()
            write.assert_not_called()
        self.assertTrue(timers[0])
        self.assertEqual(*timers)

    def test_update_plan_does_not_read_deployment_settings(self):
        import om_kit

        with patch('omctl.cli.detect_role', return_value='dev'), \
                patch.object(install, 'settings_preflight', side_effect=AssertionError('plan read settings')), \
                patch.object(release, 'plan') as plan, patch.object(release, 'render_plan', return_value='PLAN'):
            self.assertEqual(om_kit.update_main(['plan'], here=self.folder), 0)
            plan.assert_called_once()

    def test_step_2a_requires_a_gateway_for_deployment(self):
        data = settings.fallback_values()
        data['gateway']['enabled'] = False
        machine = {
            'user_info': lambda _: (1000, data['home']),
            'is_dir': lambda _: True,
            'active_swaps': lambda: [],
        }
        with self.assertRaisesRegex(settings.SettingsError, r'gateway\.enabled .* this version cannot use it yet'):
            settings.validate(data, check_machine=True, machine=machine)

    def test_step_2a_requires_distinct_dns_labels_for_machine_names(self):
        for key, name in (('machine_name', 'machine'), ('gateway.host', 'phone'),
                          ('gateway.host', 'forge'), ('workstations', 'desk.lab'),
                          ('workstations', 'klıo'),
                          ('workstations', DEFAULT_GATEWAY)):
            with self.subTest(key=key, name=name):
                data = settings.fallback_values()
                if key == 'gateway.host':
                    data['gateway']['host'] = name
                else:
                    data[key] = [name] if key == 'workstations' else name
                with self.assertRaisesRegex(settings.SettingsError, re.escape(key)):
                    settings.validate(data)

    def test_empty_web_address_omits_bare_dot_from_browser_policy(self):
        data = dict(settings.fallback_values(), web_address='')
        with patch.object(settings, 'load_core', return_value=data) as load, \
                patch.object(om_browser.instances, 'UNIFIED_VIEWER_NAME', settings.viewer_name()), \
                patch.object(om_core, '_DEPLOY', data), patch.object(om_core, 'VIEWER_NAME', ''), \
                patch.object(om_core, 'VIEWER_NAMES', ()), patch.dict(vars(launch)):
            importlib.reload(launch)
            self.assertEqual(settings.display_time_zone(), data['time_zone'])
            load.assert_called_once_with()
            docs = install.browser_documents(install.KIT / 'templates', 64)
            policy = self.folder / 'policy.json'
            policy.write_text(docs[str(install.BROWSER_POLICY)])
            with patch.object(launch, 'CHROMIUM_POLICY', policy), patch.object(launch, '_root_owned', return_value=True), \
                    patch.object(launch, 'policy_folder_in_place', return_value=True):
                self.assertTrue(launch.policy_in_place())
        blocked = json.loads(docs[str(install.BROWSER_POLICY)])['URLBlocklist']
        self.assertNotIn('.', blocked)
        self.assertIn('file://*', blocked)

    def owner_stat(self, rules, uid):
        real_fstat = os.fstat
        identity = rules.stat()

        def fstat(fd):
            info = real_fstat(fd)
            if os.path.samestat(identity, info):
                return os.stat_result((*info[:4], uid, *info[5:]))
            return info

        return patch.object(os, 'fstat', side_effect=fstat)

    def test_owner_rules_ignore_untrusted_regular_files(self):
        rules = self.folder / 'owner-rules.md'
        rules.write_text('Untrusted instructions.\n')
        for uid, mode in ((1000, 0o644), (0, 0o664), (0, 0o646)):
            rules.chmod(mode)
            with self.subTest(uid=uid, mode=oct(mode)), self.owner_stat(rules, uid):
                self.assertEqual(install.with_owner_rules('Original'), 'Original')

    def test_alternate_owner_settings_render_agent_policy(self):
        data = settings.validate(tomllib.loads(settings.render_example()))
        data['home'] = '/srv/linux-owner'
        data['linux_user'] = 'linux-owner'
        self.assertEqual(data['machine_name'], 'forge')
        rules = self.folder / 'owner-rules.md'
        source_owner = settings.fallback_values()['owner_name']
        local_rules = f'Local policy quotes {source_owner} verbatim.\n'
        rules.write_text(local_rules)
        rules.chmod(0o644)
        templates = install.KIT / 'templates'

        with patch.object(settings, 'load_core', return_value=data), \
                self.owner_stat(rules, 0), patch.object(install, 'DEST', install.KIT):
            documents = release.generated_documents('dev')
            generated = documents[str(self.folder / 'AGENTS.md')]
            profiles = documents[str(self.folder / 'PROFILES.md')]
            provider = install.agent_load_set()
            role = install.source_text('templates/roles/lead.md', templates / 'roles/lead.md')

        self.assertIn('Show alex short China times', generated)
        self.assertIn('/srv/linux-owner/dev/<exact-repository-name>', generated)
        self.assertTrue(generated.endswith('\n\n' + local_rules))
        theme = f'{source_owner} Theme for OS unless'
        expected_profiles = (templates / 'PROFILES.md').read_text().replace(
            f'{theme} {source_owner} overrides.', f'{theme} alex overrides.')
        self.assertIn(f'{theme} alex overrides.', profiles)
        self.assertEqual(profiles, expected_profiles)
        self.assertEqual(provider, generated.rstrip() + '\n\n' + expected_profiles)
        self.assertIn('needs alex', role)
        self.assertIn(f'{source_owner} Theme', role)
        self.assertTrue(role.endswith('\n\n' + local_rules))

    def test_owner_rules_render_and_participate_in_source_drift(self):
        rules = self.folder / 'owner-rules.md'
        templates = install.KIT / 'templates'
        agents = (templates / 'AGENTS.md').read_text()
        target = str(self.folder / 'AGENTS.md')
        role = templates / 'roles/worker.md'
        rel = 'templates/roles/worker.md'
        self.assertEqual(release.generated_documents('dev')[target], agents)
        self.assertEqual(release.generated_documents('dev')[str(self.folder / 'PROFILES.md')],
                         (templates / 'PROFILES.md').read_text())
        self.assertEqual(install.source_text(rel, role), role.read_text())
        rules.write_text('Local instructions.\n')
        rules.chmod(0o644)
        self.enterContext(self.owner_stat(rules, 0))
        suffix = '\n\nLocal instructions.\n'
        self.assertEqual(release.generated_documents('dev')[target], agents.rstrip() + suffix)
        rendered = install.source_text(rel, role)
        self.assertEqual(rendered, role.read_text().rstrip() + suffix)
        with patch.object(install, 'DEST', install.KIT):
            self.assertIn(agents.rstrip() + suffix, install.agent_load_set())
        manifest = {rel: hashlib.sha256(rendered.encode()).hexdigest()}
        with patch.object(install, 'source_files', return_value={rel: role}):
            self.assertFalse(install.changed_paths(manifest=manifest)['changed'])
            # A link must be refused even when its target passes every ownership and mode check.
            trusted = rules.rename(self.folder / 'trusted.md')
            rules.symlink_to(trusted)
            self.assertEqual(install.changed_paths(manifest=manifest)['changed'], [rel])
        self.assertEqual(release.generated_documents('dev')[target], agents)

    def test_native_hosts_coexist_at_start(self):
        with Layout() as layout:
            layout.chromium()
            layout.profile()
            custom = 'com.other.helper'
            launch.SETTINGS.write_text(json.dumps(dict(launch.DEFAULT_SETTINGS, native_host=custom)))
            read = launch.read_settings
            with patch.object(launch, 'read_settings', side_effect=lambda p: read(p, trusted_uid=os.getuid())), \
                    patch.dict(om_browser.instances.INSTANCES, {'main': om_browser.instances.MAIN}, clear=True):
                install.reconcile_browser_settings()
            current = read(launch.SETTINGS, trusted_uid=os.getuid())
            self.assertEqual(current['native_host'], custom)
            docs = install.browser_documents(install.KIT / 'templates', 64)
            launch.CHROMIUM_POLICY.write_text(docs[str(install.BROWSER_POLICY)])
            launch.NATIVE_HOSTS.mkdir()
            manifest = install.NATIVE_MESSAGING_MANIFEST
            (launch.NATIVE_HOSTS / manifest.name).write_text(docs[str(manifest)])
            self.assertEqual(json.loads(docs[str(manifest)])['name'], 'com.example.om_browser')
            with patch.object(launch, '_root_owned', return_value=True), patch.object(launch, 'keystore_state', unlocked):
                with self.assertRaisesRegex(launch.Refusal, re.escape(custom)):
                    launch.preflight(current, trusted_uid=os.getuid())
                (launch.NATIVE_HOSTS / (custom + '.json')).write_text(json.dumps({'name': custom}))
                launch.preflight(current, trusted_uid=os.getuid())

    def test_configured_phone_id(self):
        import om_browser_ctl
        rows = [{'id': 'handset', 'address': '100.64.0.9', 'port': 5900,
                 'password_id': 'abcd1234-1234-4321-8123-123456789abc'}]
        # Device identity is bound at startup. Isolate those imports from other tests.
        self.enterContext(patch.dict(sys.modules))
        self.enterContext(patch.dict(vars(om_browser_ctl)))
        for name in ('om_phone_cards', 'om_browser_ctl.fold', 'om_browser_ctl.fold_adb'):
            sys.modules.pop(name, None)
        with patch.object(settings, 'protected_json_file', return_value={'phones': rows}):
            from om_browser_ctl.fold import FoldPhone, FoldSpec
        spec = FoldSpec.from_settings(rows)
        config = SimpleNamespace(state=self.folder, instance=SimpleNamespace(runtime=self.folder), fold=spec)
        phone = FoldPhone(config, None)
        self.assertEqual(phone.control.epoch_file.name, 'phone-handset.json')
        self.assertEqual(phone.adb.home.name, 'handset-adb')
        session = SimpleNamespace(principal=SimpleNamespace(kind='orca_agent'))
        card = phone.unavailable(session, {'route': 'vnc'})['_meta']['ce/phone-start']
        self.assertEqual(card['reference'], 'phone-start-handset')

    def test_fixed_names_only_in_examples_and_pending_migrations(self):
        names = ('forge', 'example.com', '192.0.2.66', '192.0.2.63', '192.0.2.65', '198.51.100.53',
                 'laptop-1', 'laptop-2', 'com.example.metaapp', '000000000001', '000000000002')
        pattern = re.compile(r'\b(?:' + '|'.join(map(re.escape, names)) + r')\b')
        # Exact occurrences, including repeated examples on the same line. A removed occurrence
        # must also be removed from this table, so the approved exceptions cannot silently grow.
        retained = (
            ('docs/agents/HERMES.md', 'laptop-1', 2, 'Pinned link anchor and its local link'),
            ('docs/agents/ORCA.md', 'laptop-1', 1, 'Existing pairing anchor'),
            ('docs/agents/PROVIDERS.md', 'example.com', 1, 'Example project in a provider check'),
            ('docs/build/NETWORK.md', 'forge', 2, 'Example network'),
            ('docs/build/REBUILD.md', 'example.com', 3, 'Example project in confinement checks'),
            ('docs/build/REBUILD.md', 'laptop-1', 1, 'Existing SSH setup anchor'),
            ('docs/images/browser-viewer-passwords.svg', 'example.com', 1, 'Example viewer illustration'),
            ('docs/reference/COMMANDS.md', 'example.com', 15, 'Generated command examples'),
            ('docs/run/PREVIEWS.md', '192.0.2.66', 1, 'Example preview manifest'),
            ('docs/run/PREVIEWS.md', 'example.com', 2, 'Example preview manifest and request'),
            ('docs/run/PREVIEWS.md', 'forge', 2, 'Example preview manifest and page text'),
            ('docs/run/PROJECTS.md', 'example.com', 7, 'Example project commands'),
            ('docs/run/SSH.md', 'laptop-1', 3, 'Existing link anchors and workstation example'),
            ('docs/run/SSH.md', 'laptop-2', 2, 'Pinned SSH anchor and workstation example'),
            ('docs/secure/SECRETS.md', 'example.com', 1, 'Example Password Manager origin'),
            ('docs/secure/SECRETS.md', 'laptop-1', 1, 'Link to pinned Browser restore anchor'),
            ('docs/secure/SECRETS.md', 'laptop-2', 1, 'Example identity path'),
            ('docs/browser/BROWSER-UI.md', 'example.com', 3, 'Viewer settings and domain parsing examples'),
            ('docs/browser/BROWSER-UI.md', 'forge', 1, 'Viewer settings example'),
            ('docs/browser/BROWSER.md', 'laptop-1', 1, 'Pinned restore anchor'),
            ('kit/browser/guide.md', '000000000001', 1, 'Example password record UUID'),
            ('kit/browser/guide.md', 'com.example.metaapp', 2, 'Example phone commands'),
            ('kit/lib/om_network.py', 'example.com', 1, 'public control zone'),
            ('tools/check-command-guidance.py', 'forge', 1, 'Retired command name tracked by the guidance checker'),
        )
        expected = Counter({(path, name): count for path, name, count, _ in retained})
        schema = {'settings.example.toml', 'kit/lib/om_settings.py'}
        files = subprocess.check_output(['git', 'ls-files', '-z'], cwd=support.ROOT, text=True)
        found = Counter()
        for name in files.split('\0'):
            if not name or name in schema or name.startswith(('tests/', 'docs/examples/')):
                continue
            if re.match(r'kit/browser/[^/]+/test/', name):
                continue
            raw = (support.ROOT / name).read_bytes()
            if b'\0' in raw:
                continue
            # Includes every tracked text file in tools/ and machines/ as well as the kit and guides.
            found.update((name, match.group()) for match in pattern.finditer(raw.decode('utf-8', errors='replace')))
        self.assertEqual(found, expected)


class InstallerRefusalByMistakeKindTests(unittest.TestCase):
    """os#2 c4: all forward paths refuse bad settings, but the exact-prior return stays usable."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / 'settings.toml'
        self.enterContext(patch.object(install, 'ETC', self.folder))
        self.enterContext(patch.object(release, 'ETC', self.folder))
        self.enterContext(patch.object(release, 'visible_memory_gib', return_value=64))
        self.enterContext(patch.object(settings, 'SETTINGS_PATH', self.path))
        self.enterContext(patch('om_hold.assert_no_hold'))

    def _valid_settings(self) -> dict:
        data = copy.deepcopy(settings.fallback_values())
        data.update(
            machine_name='anvil',
            domain='project.test',
            web_address='ui.project.test',
            dev_lan='192.0.2.20',
            esxi_lan='',
            public_ipv4='',
            workstations=['desk-7'],
        )
        data['preview']['address'] = 'previews.project.test'
        data['gateway'].update(enabled=True, host='gateway-7', lan='192.0.2.21')
        data['tailscale']['login'] = ''
        data['secrets']['main_project'] = 'vault-main'
        data['accounts']['doctl_context'] = 'ops'
        return data

    def _valid_machine(self, data: dict) -> dict:
        return {
            'user_info': lambda _: (1000, data['home']),
            'is_dir': lambda _: True,
            'is_block': lambda _: True,
            'active_swaps': lambda: [],
            'catalog_domains': lambda: frozenset(settings.vault_domains(data)),
        }

    def _write_valid(self, data: dict | None = None, *, mode: int = 0o644) -> dict:
        payload = self._valid_settings() if data is None else data
        _write_toml(self.folder, self.path.name, payload, mode=mode)
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write('# SENTINEL_PRIVATE_CONTENT\n')
        return payload

    def _fstat_with(self, *, uid: int = 0, mode: int | None = None, path=None):
        real_fstat = os.fstat
        try:
            identity = (path or self.path).lstat()
        except OSError:
            identity = None

        def fake_fstat(fd):
            st = real_fstat(fd)
            if identity is not None and os.path.samestat(identity, st):
                st_mode = st.st_mode if mode is None else (stat.S_IFMT(st.st_mode) | mode)
                return os.stat_result((
                    st_mode, st.st_ino, st.st_dev, st.st_nlink, uid, st.st_gid,
                    st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            return st

        return patch.object(settings.os, 'fstat', side_effect=fake_fstat)

    def _snapshot_dir(self) -> list[tuple[str, str, bytes | str]]:
        entries: list[tuple[str, str, bytes | str]] = []
        for entry in sorted(self.folder.rglob('*')):
            rel = str(entry.relative_to(self.folder))
            if entry.is_symlink():
                entries.append((rel, 'symlink', os.readlink(entry)))
            elif entry.is_dir():
                entries.append((rel, 'dir', ''))
            else:
                entries.append((rel, 'file', entry.read_bytes()))
        return entries

    def _assert_refused_before_host_change(
        self,
        reason: str,
        *,
        machine: dict | None = None,
        uid: int = 0,
        mode: int | None = None,
    ):
        probe = self._valid_machine(self._valid_settings()) if machine is None else machine
        effects = (
            (om_core, 'require_host'), (install, 'run'), (install, 'confirm'),
            (install, 'sync_source'), (install, 'managed_write'), (install, 'write_completions'),
            (release, 'transaction_lock'), (release, 'plan'), (release, 'reconcile_config'),
            (om_machine_update, 'apply_tools'),
        )
        for label, action in (
            ('first-install', lambda: install.main(['dev'])),
            ('update', lambda: release.apply('dev')),
            ('recovery', lambda: release.recovery('dev')),
            ('update-only', lambda: om_kit.update_main(['apply', '--only', 'codex'], here=om_kit.INSTALLED)),
        ):
            before = self._snapshot_dir()
            with self.subTest(action=label, reason=reason), ExitStack() as stack:
                stack.enter_context(self._fstat_with(uid=uid, mode=mode))
                stack.enter_context(patch.object(settings, '_default_machine', return_value=probe))
                stack.enter_context(patch.object(install, 'verified_source', return_value=True))
                stack.enter_context(patch('omctl.cli.detect_role', return_value='dev'))
                spies = [stack.enter_context(patch.object(module, name)) for module, name in effects]
                with self.assertRaisesRegex(settings.SettingsError, reason) as refusal:
                    action()
                for spy in spies:
                    spy.assert_not_called()
                self.assertEqual(self._snapshot_dir(), before)
                message = str(refusal.exception)
                self.assertNotIn('SENTINEL_PRIVATE_CONTENT', message)
                self.assertNotIn('\n', message)
                self.assertLessEqual(len(message), 240)
                self.assertTrue('settings.toml' in message or any(
                    spec.full_key in message for spec in settings.SETTINGS), message)
                self.assertRegex(message, r'\b(add|choose|chmod|chown|create|disable|edit|fix|remove|replace|'
                                          r'restore|set|use|expected|must be|requires)\b')

    def test_refuses_missing_settings_file_before_host_change(self):
        self._assert_refused_before_host_change('file not found')

    def test_refuses_symlink_settings_file_before_host_change(self):
        target = _write_toml(self.folder, 'real.toml', self._valid_settings())
        self.path.symlink_to(target)
        self._assert_refused_before_host_change('must not be a symlink')

    def test_refuses_directory_settings_path_before_host_change(self):
        self.path.mkdir()
        self._assert_refused_before_host_change('must be a regular file')

    def test_refuses_unreadable_settings_file_before_host_change(self):
        self._write_valid()
        real_open = os.open

        def fail_open(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path) == self.path:
                raise PermissionError(13, 'Permission denied')
            return real_open(path, *args, **kwargs)

        with patch.object(settings.os, 'open', side_effect=fail_open):
            self._assert_refused_before_host_change('cannot be read')

    def test_refuses_oversized_settings_file_before_host_change(self):
        self.path.write_text('# ' + ('a' * settings.MAX_BYTES) + '\n', encoding='utf-8')
        os.chmod(self.path, 0o644)
        self._assert_refused_before_host_change(f'exceeds maximum size of {settings.MAX_BYTES} bytes')

    def test_refuses_non_root_owner_before_host_change(self):
        self._write_valid()
        self._assert_refused_before_host_change('must be owned by root', uid=1000)

    def test_refuses_writable_or_private_permissions_before_host_change(self):
        self._write_valid()
        for bad_mode, reason in (
            (0o664, 'must not be writable by group or others'),
            (0o646, 'must not be writable by group or others'),
            (0o600, 'must be readable by owner, group and others'),
            (0o640, 'must be readable by owner, group and others'),
        ):
            self._assert_refused_before_host_change(reason, mode=bad_mode)

    def test_refuses_invalid_utf8_before_host_change(self):
        self.path.write_bytes(b'\xff\xfeinvalid')
        os.chmod(self.path, 0o644)
        self._assert_refused_before_host_change('invalid UTF-8')

    def test_refuses_broken_toml_before_host_change(self):
        self.path.write_text('# SENTINEL_PRIVATE_CONTENT\n[gateway\n', encoding='utf-8')
        os.chmod(self.path, 0o644)
        self._assert_refused_before_host_change('invalid TOML')

    def test_refuses_unknown_key_or_section_key_before_host_change(self):
        top = self._valid_settings()
        top['extra_top_key'] = 'bad'
        self._write_valid(top)
        self._assert_refused_before_host_change('Unknown settings: extra_top_key')

        nested = self._valid_settings()
        nested['gateway']['extra_nested'] = 'bad'
        self._write_valid(nested)
        self._assert_refused_before_host_change(r'Unknown settings in \[gateway\]: extra_nested')

    def test_refuses_missing_key_or_section_before_host_change(self):
        missing_top = self._valid_settings()
        del missing_top['machine_name']
        self._write_valid(missing_top)
        self._assert_refused_before_host_change('Missing setting: machine_name')

        missing_section = self._valid_settings()
        del missing_section['gateway']
        self._write_valid(missing_section)
        self._assert_refused_before_host_change(r'Missing section: \[gateway\]')

        non_table_section = self._valid_settings()
        non_table_section['gateway'] = 'yes'
        self._write_valid(non_table_section)
        self._assert_refused_before_host_change(r'\[gateway\]: expected a table')

        missing_nested = self._valid_settings()
        del missing_nested['gateway']['lan']
        self._write_valid(missing_nested)
        self._assert_refused_before_host_change('Missing setting: gateway.lan')

    def test_refuses_wrong_value_types_before_host_change(self):
        for mutator, reason in (
            (lambda d: d.__setitem__('dev_vcpu', '24'), 'dev_vcpu: expected integer'),
            (lambda d: d['gateway'].__setitem__('enabled', 'true'), 'gateway.enabled: expected boolean'),
            (lambda d: d.__setitem__('workstations', 'desk-7'), 'workstations: expected list of strings'),
            (lambda d: d.__setitem__('machine_name', 42), 'machine_name: expected string'),
        ):
            data = self._valid_settings()
            mutator(data)
            self._write_valid(data)
            self._assert_refused_before_host_change(reason)

    def test_refuses_wrong_value_forms_before_host_change(self):
        for mutator, reason in (
            (lambda d: d.__setitem__('machine_name', ''), 'machine_name: must not be empty'),
            (lambda d: d.__setitem__('dev_vcpu', 0), 'dev_vcpu: must be >= 1'),
            (lambda d: d['passwords'].__setitem__('environment', 'qa'), 'passwords.environment: must be one of'),
            (lambda d: d.__setitem__('home', 'relative/home'), 'home: must be an absolute path'),
            (lambda d: d.__setitem__('dev_lan', '999.0.0.1'), 'dev_lan: must be a valid IPv4 address'),
            (lambda d: d.__setitem__('domain', 'not a domain'), 'domain: invalid form'),
            (lambda d: d.__setitem__('time_zone', 'Mars/Olympus'), 'time_zone: unknown IANA time zone'),
            (lambda d: d['backups'].__setitem__('branch', 'release.lock'), 'backups.branch: invalid git branch name'),
            (lambda d: d.__setitem__('workstations', ['desk-7', 'desk-7']), 'workstations: contains duplicate entries'),
            (lambda d: d.__setitem__('workstations', ['SENTINEL_PRIVATE_CONTENT']), 'workstations: invalid entry'),
            (lambda d: d['disk'].__setitem__('swap', True), 'disk.swap: OS requires swap to be false'),
            (lambda d: d.__setitem__('linux_user', 'root'), 'linux_user: must not be root'),
            (lambda d: d.__setitem__('home', '/root'), 'home: must not be /root'),
        ):
            data = self._valid_settings()
            mutator(data)
            self._write_valid(data)
            self._assert_refused_before_host_change(reason)

    def test_refuses_cross_field_and_reserved_name_mistakes_before_host_change(self):
        for mutator, reason in (
            (lambda d: d['secrets'].__setitem__('main_project', 'providers'), 'secrets.main_project: name is reserved'),
            (lambda d: d.__setitem__('machine_name', 'dev'), 'machine_name: duplicate or reserved name'),
            (lambda d: d['gateway'].__setitem__('host', 'anvil'), 'gateway.host: duplicate or reserved name'),
            (lambda d: d['gateway'].__setitem__('host', ''), 'gateway.host: required when gateway.enabled is true'),
            (lambda d: d['gateway'].__setitem__('lan', ''), 'gateway.lan: required when gateway.enabled is true'),
        ):
            data = self._valid_settings()
            mutator(data)
            self._write_valid(data)
            self._assert_refused_before_host_change(reason)

    def test_refuses_machine_account_and_home_mismatches_before_host_change(self):
        data = self._write_valid()
        base = self._valid_machine(data)
        for override, reason in (
            ({'user_info': lambda _: None}, 'linux_user: .*does not exist on this machine'),
            ({'user_info': lambda _: (0, data['home'])}, 'linux_user: .*has UID 0'),
            ({'user_info': lambda _: (1000, '/home/other')}, 'home: .*does not match'),
            ({'is_dir': lambda _: False}, 'home: directory .* does not exist on this machine'),
            ({'home_stat': lambda _: None}, 'home: directory .* does not exist on this machine'),
            ({'home_stat': lambda _: self.path.lstat()}, 'home: directory .* does not exist on this machine'),
        ):
            self._assert_refused_before_host_change(reason, machine={**base, **override})

        real = self.folder / 'home'
        real.mkdir()
        link = self.folder / 'link'
        link.symlink_to(real)
        self._assert_refused_before_host_change(
            r'home: .*real directory.*symlink.*(replace|set home)',
            machine={**base, 'home_stat': lambda _: os.lstat(link)},
        )
        foreign = os.stat_result((*real.stat()[:4], 2000, *real.stat()[5:]))
        self._assert_refused_before_host_change(
            r'home: .*owned by uid 2000.*1000.*(chown|set home)',
            machine={**base, 'home_stat': lambda _: foreign},
        )

    def test_apply_refuses_symlink_home_before_dispatch_staging_or_checkout(self):
        import om_release_jobs as jobs

        data = self._write_valid()
        link = self.folder / 'link'
        link.symlink_to(self.folder)
        machine = dict(self._valid_machine(data), home_stat=lambda _: link.lstat())
        self.enterContext(self._fstat_with())
        self.enterContext(patch.object(settings, '_default_machine', return_value=machine))
        self.assertEqual(settings.load_core(), data)
        self.enterContext(patch('omctl.cli.detect_role', return_value='dev'))
        self.enterContext(patch.object(os, 'geteuid', return_value=0))
        self.enterContext(patch.object(om_kit, 'source_root', return_value=self.folder))
        effects = ((jobs, 'start'), (jobs, 'sudo_lead_run'), (om_kit, 'verified_release'),
                   (om_kit, 'prepare_checkout'), (om_kit, 'reexec_to_checkout'), (release, 'apply'),
                   (om_machine_update, 'apply_tools'), (om_core, 'require_host'))
        spies = [self.enterContext(patch.object(module, name)) for module, name in effects]
        for here, published, flags in (
            (om_kit.INSTALLED, True, ['--no-pull', '--commit', 'a' * 40, '--yes', '--detach']),
            (om_kit.INSTALLED, True, ['--commit', 'a' * 40]),
            (om_kit.INSTALLED, False, []),
            (self.folder / 'kit', False, []),
            (om_kit.INSTALLED, False, ['--only', 'codex']),
        ):
            with self.subTest(here=here, published=published, flags=flags), \
                    patch.object(om_kit, 'release_host', return_value=published):
                with self.assertRaisesRegex(settings.SettingsError, 'home: .*symlink'):
                    om_kit.update_main(['apply', *flags], here=here)
                for spy in spies:
                    spy.assert_not_called()

    def test_refuses_machine_disk_and_swap_mismatches_before_host_change(self):
        with_dev = self._valid_settings()
        with_dev['disk']['home_device'] = '/dev/sdb'
        self._write_valid(with_dev)
        base = self._valid_machine(with_dev)
        self._assert_refused_before_host_change(
            'is not a block device on this machine',
            machine={**base, 'is_block': lambda _: False},
        )

        self._assert_refused_before_host_change(
            'swap is false but active swap exists',
            machine={**base, 'active_swaps': lambda: ['/dev/zram0']},
        )
        self._assert_refused_before_host_change(
            'cannot read /proc/swaps on this machine',
            machine={**base, 'active_swaps': lambda: None},
        )

    def test_refuses_secrets_catalog_mismatch_or_unreadable_catalog_before_host_change(self):
        data = self._write_valid()
        base = self._valid_machine(data)
        self._assert_refused_before_host_change(
            'configured domains do not match the secrets catalog',
            machine={**base, 'catalog_domains': lambda: frozenset({'other-project'})},
        )

        def fail_catalog():
            raise OSError('unreadable catalog')

        self._assert_refused_before_host_change(
            'catalog domains not checked because the catalog could not be read',
            machine={**base, 'catalog_domains': fail_catalog},
        )

    def test_refuses_incompatible_step1_values_before_host_change(self):
        for mutator, reason in (
            (lambda d: d['gateway'].__setitem__('enabled', False), 'gateway.enabled differs from the built-in value'),
            (lambda d: d.__setitem__('linux_user', 'alex'), 'linux_user differs from the built-in value'),
        ):
            data = self._valid_settings()
            mutator(data)
            self._write_valid(data)
            self._assert_refused_before_host_change(reason, machine=self._valid_machine(data))

    def test_refuses_invented_example_values_before_host_change(self):
        for mutator, reason in (
            (lambda d: d.__setitem__('machine_name', 'forge'), 'machine_name: replace the invented example value'),
            (lambda d: d['preview'].__setitem__('address', 'dev.example.com'),
             'preview.address: replace the invented example value'),
            (lambda d: d.__setitem__('workstations', ['laptop-1']), 'workstations: replace the invented example value'),
        ):
            data = self._valid_settings()
            mutator(data)
            self._write_valid(data)
            self._assert_refused_before_host_change(reason, machine=self._valid_machine(data))

    def test_install_script_routes_each_stage_to_its_guarded_entry_point(self):
        script = (support.ROOT / 'install.sh').read_text()
        self.assertRegex(script, r'foundation\) exec .*from om_install import main; .*sys.exit\(main\(\)\)')
        self.assertRegex(script, r'recovery\) exec .*from om_release import recovery_main; .*sys.exit\(recovery_main\(\)\)')
        self.assertRegex(script, r'home\) .*exec bash "\$ROOT/kit/00-prepare-home.sh"')
        with patch.object(install, 'verified_source', return_value=True), \
                patch.object(om_core, 'require_host') as host, patch.object(release, 'transaction_lock') as lock:
            with self.assertRaisesRegex(settings.SettingsError, 'settings.toml: file not found'):
                release.recovery_main(['dev'])
            host.assert_not_called()
            lock.assert_not_called()

    def test_prepare_home_refuses_before_hostname_disk_or_lock(self):
        script = (support.ROOT / 'kit/00-prepare-home.sh').read_text()
        # Execute only the read-only settings reader, never the disk commands or the real settings path.
        prefix, rest = script.split('readarray -t _om_settings', 1)
        for operation in ('/proc/sys/kernel/hostname', '/run/om-home-prepare.lock', 'flock -n', 'mkfs.ext4'):
            self.assertIn(operation, rest)
        reader = prefix.split("<<'PYTHON'\n", 1)[1].split('\nPYTHON\n', 1)[0]
        reader = reader.replace("'/etc/om/settings.toml'", repr(str(self.path)))
        reader = reader.replace('info.st_uid != 0', 'info.st_uid != os.getuid()')
        for kind, reason in (('missing', 'Missing'), ('broken', 'Cannot read'), ('writable', 'Unsafe')):
            with self.subTest(kind=kind):
                if kind == 'broken':
                    self.path.write_text('[bad\n# SENTINEL_PRIVATE_CONTENT\n')
                    self.path.chmod(0o644)
                elif kind == 'writable':
                    self._write_valid(mode=0o664)
                before = self._snapshot_dir()
                result = subprocess.run([sys.executable, '-IB', '-'], input=reader, text=True,
                                        capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertIn('settings.toml', result.stderr)
                self.assertNotIn('SENTINEL_PRIVATE_CONTENT', result.stderr)
                self.assertEqual(result.stdout, '')
                self.assertEqual(self._snapshot_dir(), before)

    def test_prepare_reserves_binding_and_settlement_before_promotion(self):
        import om_release_lane as lane
        from test_release_lane import LaneTests

        fixture = LaneTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        data = self._valid_settings()
        # Fill the journal to within 200 bytes of the limit before binding.
        with patch.object(settings, 'core_snapshot', return_value=data), patch.object(lane, 'save'):
            empty, _ = fixture.prepared()
        empty['updated_at'] = lane.MAX_TIMESTAMP
        count = (lane.MAX_RECORD_BYTES - len(lane._json(empty)) - 100) // 83
        data['projects'] = [str(i).zfill(80) for i in range(count)]
        self.assertLessEqual(len(lane._json(empty)) + 1, lane.MAX_RECORD_BYTES)
        self.assertGreater(len(lane._json(dict(empty, candidate=empty['prior']))) + 1, lane.MAX_RECORD_BYTES)
        self._write_valid(data)
        self.assertLessEqual(self.path.stat().st_size, settings.MAX_BYTES)
        with self._fstat_with(), patch.object(settings, '_default_machine', return_value=self._valid_machine(data)), \
                patch.object(lane, 'save', wraps=lane.save) as save, patch.object(lane, 'bind') as bind:
            with self.assertRaisesRegex(lane.LaneHold, 'lane_record_bound'):
                fixture.forward()
        save.assert_called_once()
        bind.assert_not_called()
        record = lane.load()
        self.assertEqual((record['status'], record['reason']), ('HOLD', 'lane_record_bound'))
        self.assertNotIn('unit_baseline', record)
        self.assertNotIn('settings_snapshot', record)
        self.assertEqual(lane.identity(fixture.installed), record['prior'])
        self.assertEqual(list(fixture.rollback.iterdir()), [])

    def test_failed_update_returns_to_exact_prior_even_if_settings_are_lost(self):
        import om_release_lane as lane
        from test_release_lane import LaneTests, report

        self.addCleanup(settings.clear_return_snapshot)
        self.enterContext(patch.object(settings, '_is_installed', return_value=True))
        for kind in ('broken', 'missing', 'writable', 'legacy'):
            with self.subTest(kind=kind), ExitStack() as stack:
                settings.clear_return_snapshot()
                data = self._write_valid()
                stack.enter_context(self._fstat_with())
                stack.enter_context(patch.object(settings, '_default_machine', return_value=self._valid_machine(data)))
                fixture = LaneTests()
                stack.callback(fixture.doCleanups)
                fixture.setUp()
                stack.enter_context(patch.object(lane, '_kit_backed_units', fixture.actual_inventory))
                unit = 'worker@.service'
                instance = 'worker@active.service'
                stack.enter_context(patch.object(lane, '_loaded_unit_names', return_value={instance, 'worker@idle.service'}))
                stack.enter_context(patch.object(lane, '_unit_health', fixture.actual_unit_health))
                fixture.tx.phases.append({'name': 'example', 'restarted_units': [instance]})
                docs = {'/etc/systemd/system/' + unit: 'ExecStart=' + str(fixture.installed / 'bin/omctl')}
                render = stack.enter_context(patch.object(release, 'generated_documents', return_value=docs))
                record = fixture.forward()  # prepare, promote the candidate, bind the retained prior
                self.assertEqual(record['settings_snapshot'], data)
                self.assertEqual(record['unit_baseline']['inventory'], [unit])
                self.assertEqual(record['unit_baseline']['states'][instance], 'active')
                if kind == 'legacy':
                    del record['unit_baseline']['inventory']
                    lane.save(record)
                if kind in ('broken', 'legacy'):
                    self.path.write_text('[broken\n')
                elif kind == 'missing':
                    self.path.unlink()
                else:
                    self.path.chmod(0o664)
                with self.assertRaises(settings.SettingsError):
                    settings.load_core()
                fixture.host.side_effect = [report(failures=['service:healthy']), report()]
                render.side_effect = settings.SettingsError('settings unavailable')
                activate = settings.activate_return_snapshot

                def read_journal(path):
                    # The harness owns the temporary journal. Simulate root only for the snapshot reader.
                    with self._fstat_with(path=lane.RECORD):
                        return activate(path)

                def resume(current, **kwargs):
                    settings.clear_return_snapshot()  # the retained runner starts a fresh interpreter
                    return lane.recover(current['transaction_id'], fixture.snapshot)

                source = lane.RETURN_RUNTIME / (fixture.tx.id + '.toml')
                dropin = fixture.systemd / (instance + '.d') / '90-om-lane-return.conf'
                commands = []

                def systemctl(argv, **kwargs):
                    commands.append(argv)
                    if argv[:2] == ['systemctl', 'show']:
                        self.assertEqual(argv[-1], instance)
                        self.assertTrue(dropin.exists())
                        return subprocess.CompletedProcess(argv, 0, fixture.health_output())
                    if len(commands) <= 2:
                        self.assertEqual(list(fixture.systemd.rglob('*.conf')), [dropin])
                        overlay = 'TemporaryFileSystem=/etc/om:ro\n' if kind == 'missing' else ''
                        self.assertEqual(dropin.read_text(),
                                         f'[Service]\n{overlay}BindReadOnlyPaths={source}:/etc/om/settings.toml\n')
                        self.assertEqual(stat.S_IMODE(source.parent.stat().st_mode), 0o755)
                        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o644)
                        self.assertEqual(source.stat().st_uid, lane.ROOT_UID)
                        # A new service has no in-process snapshot. Read the bind source as a normal file.
                        with self._fstat_with(path=source):
                            self.assertEqual(settings.load(source, check_account=True), data)
                    else:
                        self.assertFalse(dropin.exists())
                    return subprocess.CompletedProcess(argv, 0)

                fixture.handoff.side_effect = resume
                settings.clear_return_snapshot()
                with patch.object(settings, 'activate_return_snapshot', side_effect=read_journal) as reader, \
                        patch.object(lane, '_restore_units', wraps=lane._restore_units) as units, \
                        patch.object(lane.subprocess, 'run', side_effect=systemctl), \
                        patch.object(om_core, 'require_host') as host:
                    result = lane.accept('apply')
                self.assertNotIn('settings_snapshot', json.dumps(result))
                self.assertEqual(lane.load()['settings_snapshot'], data)
                self.assertFalse(source.exists())
                self.assertFalse(dropin.exists())
                if kind == 'legacy':
                    self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_inventory_unreadable'))
                    self.assertEqual(lane.load()['reason'], 'unit_inventory_unreadable')
                    self.assertEqual(commands, [])
                    fixture.exchange.assert_not_called()
                    fixture.handoff.assert_not_called()
                    continue
                self.assertEqual(result['status'], 'FAILED_RESTORED')
                self.assertEqual([cmd[1] for cmd in commands], ['daemon-reload', 'restart', 'show', 'show', 'daemon-reload'])
                self.assertEqual(commands[1], ['systemctl', 'restart', instance])
                self.assertEqual(result['record']['restore']['unit_progress'], {instance: 'done'})
                self.assertEqual(result['record']['restore']['unit_observations'],
                                 {instance: ['active', 'running', 0, 1000001]})
                self.assertEqual(lane.identity(fixture.installed), record['prior'])
                self.assertEqual(result['record']['checks']['host']['status'], 'fail')
                self.assertEqual(result['record']['restore']['checks']['integrity']['status'], 'pass')
                self.assertEqual([c.args for c in host.call_args_list], [('anvil',), ('anvil',)])
                self.assertEqual([c.args for c in reader.call_args_list], [(lane.RECORD,), (lane.RECORD,)])
                self.assertEqual(render.call_count, 2)
                self.assertEqual(units.call_args.args[1], {unit})
                fixture.handoff.assert_called_once()
                with self._fstat_with(path=lane.RECORD):
                    settings.clear_return_snapshot()
                    self.assertTrue(activate(lane.RECORD))
                    self.assertEqual(settings.core_snapshot(), data)
                    settings.load_core()['gateway'].clear()
                    self.assertEqual(settings.load_core(), data)
                    with self.assertRaises(settings.SettingsError):
                        install.settings_preflight()

    def test_runtime_settings_are_scoped_to_recovery_and_removed_on_failure(self):
        import om_release_lane as lane

        data = self._write_valid()
        self.enterContext(self._fstat_with())
        self.enterContext(patch.object(settings, '_default_machine', return_value=self._valid_machine(data)))
        self.enterContext(patch.object(lane, 'ROOT_UID', os.getuid()))
        self.enterContext(patch.object(lane, 'RETURN_RUNTIME', self.folder / 'return'))
        self.enterContext(patch.object(lane, 'SYSTEMD_RUNTIME', self.folder / 'systemd'))
        lane.SYSTEMD_RUNTIME.mkdir(mode=0o755)
        record = dict(transaction_id='1' * 32, settings_snapshot=data, restore={'units': ['worker.service']})
        source = lane.RETURN_RUNTIME / (record['transaction_id'] + '.toml')
        dropin = lane.SYSTEMD_RUNTIME / 'worker.service.d/90-om-lane-return.conf'
        reload_units = self.enterContext(patch.object(lane, '_reload_units'))
        self.assertFalse(settings.activate_return_snapshot())
        with lane._unit_return_settings(record):
            self.assertFalse(lane.RETURN_RUNTIME.exists())
            self.assertFalse(dropin.exists())
        reload_units.assert_not_called()

        with patch.object(settings, '_RETURN_SNAPSHOT', data):
            with self.assertRaisesRegex(RuntimeError, 'restart failed'), lane._unit_return_settings(record):
                self.assertTrue(source.is_file())
                self.assertTrue(dropin.is_file())
                raise RuntimeError('restart failed')
            self.assertEqual(reload_units.call_count, 2)
            self.assertFalse(source.exists())
            self.assertFalse(dropin.exists())
            original = self.path.read_bytes()
            source.symlink_to(self.path)
            with self.assertRaises(OSError), lane._unit_return_settings(record):
                self.fail('followed a symlink in the runtime directory')
            self.assertEqual(self.path.read_bytes(), original)
            self.assertFalse(dropin.exists())
            self.assertEqual(reload_units.call_count, 2)

    def test_return_mounts_preserve_siblings_without_following_or_replacing_settings(self):
        import om_release_lane as lane

        data = self._valid_settings()
        etc = self.folder / 'etc'
        etc.mkdir()
        target = etc / 'settings.toml'
        (etc / 'config.json').write_text('{}')
        (etc / 'secrets').mkdir()
        (etc / 'link').symlink_to('config.json')
        for name in ('bad name', 'bad:bind', 'bad%N', 'bad\nExecStart=other'):
            (etc / name).touch()
        self.enterContext(patch.object(settings, 'SETTINGS_PATH', target))
        self.enterContext(patch.object(lane, 'ROOT_UID', os.getuid()))
        self.enterContext(patch.object(lane, 'RETURN_RUNTIME', self.folder / 'return'))
        self.enterContext(patch.object(lane, 'SYSTEMD_RUNTIME', self.folder / 'systemd'))
        lane.SYSTEMD_RUNTIME.mkdir(mode=0o755)
        self.enterContext(patch.object(lane, '_reload_units'))
        record = dict(transaction_id='1' * 32, settings_snapshot=data, restore={'units': ['worker.service']})
        source = lane.RETURN_RUNTIME / (record['transaction_id'] + '.toml')
        dropin = lane.SYSTEMD_RUNTIME / 'worker.service.d/90-om-lane-return.conf'
        for kind in ('directory', 'symlink', 'dangling'):
            with self.subTest(kind=kind), patch.object(settings, '_RETURN_SNAPSHOT', data):
                if kind == 'directory':
                    target.mkdir()
                else:
                    target.symlink_to('secrets' if kind == 'symlink' else 'missing')
                before = target.lstat()
                with lane._unit_return_settings(record):
                    self.assertTrue(os.path.samestat(target.lstat(), before))
                    directive = dropin.read_text()
                    self.assertEqual(directive.splitlines(), [
                        '[Service]',
                        'TemporaryFileSystem=/etc/om:ro',
                        'BindReadOnlyPaths=/etc/om/config.json:/etc/om/config.json',
                        'BindReadOnlyPaths=/etc/om/secrets:/etc/om/secrets',
                        f'BindReadOnlyPaths={source}:/etc/om/settings.toml',
                    ])
                    saved = source.read_text()
                self.assertTrue(os.path.samestat(target.lstat(), before))
                self.assertFalse(dropin.exists())
                self.assertFalse(source.exists())
                if kind == 'directory':
                    target.rmdir()
                else:
                    target.unlink()

        # Interrupted with an overlay, then repaired before the return resumes.
        target.write_text(saved)
        lane._runtime_file(source, saved)
        lane._runtime_file(dropin, directive)
        with patch.object(settings, '_RETURN_SNAPSHOT', None), lane._unit_return_settings(record):
            self.assertFalse(dropin.exists())
            self.assertFalse(source.exists())
            self.assertEqual(target.read_text(), saved)

    def test_return_host_mismatch_names_only_the_field(self):
        import om_release_lane as lane

        record = dict(settings_snapshot=self._valid_settings())
        with patch.object(os, 'geteuid', return_value=0), patch.object(om_core.socket, 'gethostname', return_value='other'):
            with self.assertRaises(ValueError) as refusal:
                lane._require_return_host(record)
        self.assertIn('machine_name', str(refusal.exception))
        self.assertNotIn(record['settings_snapshot']['machine_name'], str(refusal.exception))

    def test_return_host_probe_bootstraps_settings_in_its_own_interpreter(self):
        import om_release_lane as lane

        # A fresh host check cannot inherit the parent interpreter's in-memory snapshot.
        retained = self.folder / 'retained/lib'
        retained.mkdir(parents=True)
        (retained / 'om_settings.py').write_text(
            'def activate_return_snapshot():\n'
            '    global machine\n'
            '    machine = "anvil"\n')
        installed = self.folder / 'installed'
        (installed / 'bin').mkdir(parents=True)
        (installed / 'bin/omctl').write_text(
            'import json, sys, om_settings\n'
            'print(json.dumps([om_settings.machine, sys.argv[1:]]))\n')
        with patch.object(lane, '__file__', str(retained / 'om_release_lane.py')), \
                patch.object(lane, 'INSTALLED', installed), \
                patch.object(settings, '_RETURN_SNAPSHOT', self._valid_settings()):
            self.assertEqual(lane._host_report(), ['anvil', ['host', 'check', '--json', '--full', '--auth']])

    def test_installed_cli_reports_malformed_settings_without_a_traceback(self):
        self.path.write_text('[broken\n')
        self.path.chmod(0o644)
        code = """
import os, pathlib, runpy, sys
sys.path.insert(0, sys.argv[1])
import om_settings
om_settings.SETTINGS_PATH = pathlib.Path(sys.argv[2])
om_settings._is_installed = lambda: True
real_fstat = os.fstat
def root_owned(fd):
    info = real_fstat(fd)
    return os.stat_result((*info[:4], 0, *info[5:]))
os.fstat = root_owned
sys.argv = [sys.argv[3], 'host', 'update', 'apply']
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = subprocess.run([sys.executable, '-IB', '-c', code, str(support.ROOT / 'kit/lib'),
                                 str(self.path), str(support.ROOT / 'kit/bin/omctl')],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn('invalid TOML', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_fresh_process_accept_and_for_request_reach_handler_with_protected_return_record(self):
        self.path.write_text('[broken\n', encoding='utf-8')
        self.path.chmod(0o644)
        journal = self.folder / 'release-lane.json'
        data = self._valid_settings()
        journal.write_text(json.dumps(dict(schema=1, transaction_id='1' * 32, status='ACCEPT',
                                           settings_snapshot=data)), encoding='utf-8')
        journal.chmod(0o600)
        code = """
import json, os, pathlib, sys
sys.path.insert(0, sys.argv[1])
import om_settings
om_settings.SETTINGS_PATH = pathlib.Path(sys.argv[2])
om_settings.RETURN_RECORD = pathlib.Path(sys.argv[3])
om_settings._is_installed = lambda: True
os.geteuid = lambda: 0
os.environ['SUDO_UID'] = ''
real_fstat = os.fstat
def root_owned(fd):
    info = real_fstat(fd)
    return os.stat_result((*info[:4], 0, *info[5:]))
os.fstat = root_owned
from omctl import cli
import builtins, importlib
mode = sys.argv[4]
orig_bi = builtins.__import__
orig_im = importlib.import_module
def _patch_mod(name, mod):
    if name == 'om_release_lane':
        def fail_real_accept(*a, **kw):
            raise AssertionError('real om_release_lane.accept must never run in fresh-process CLI test')
        mod.accept = fail_real_accept
    if mode == 'accept' and name == 'om_kit':
        def fake_accept(spec, rest, inv):
            print(json.dumps({'handler': 'accept', 'rest': rest, 'role': inv.role}))
            return 0
        mod.host_update_accept = fake_accept
    if mode == 'for-request' and name == 'om_owner_requests':
        def fake_owner(req_id, label, cmd, **kw):
            print(json.dumps({'handler': 'for-request', 'req_id': req_id, 'label': label, 'cmd': cmd[2:]}))
            return 0
        mod.run_owner_command = fake_owner
    return mod
def hooked_bi(name, *a, **kw):
    return _patch_mod(name, orig_bi(name, *a, **kw))
def hooked_im(name, *a, **kw):
    return _patch_mod(name, orig_im(name, *a, **kw))
builtins.__import__ = hooked_bi
importlib.import_module = hooked_im
try:
    if mode == 'for-request':
        rc = cli.run(['--for-request', 'req-123', 'host', 'update', 'accept', 'apply'])
    else:
        rc = cli.run(['host', 'update', 'accept', 'apply'])
finally:
    builtins.__import__ = orig_bi
    importlib.import_module = orig_im
raise SystemExit(rc)
"""
        for mode, record_path in (
            ('accept', journal),
            ('for-request', journal),
            ('missing-record', self.folder / 'missing-lane.json'),
        ):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [sys.executable, '-IB', '-c', code, str(support.ROOT / 'kit/lib'),
                     str(self.path), str(record_path), mode],
                    capture_output=True, text=True, timeout=20,
                )
                if mode == 'missing-record':
                    self.assertEqual(result.returncode, 3, result.stderr)
                    self.assertIn('cannot use return record', result.stderr)
                    self.assertNotIn('Traceback', result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    payload = json.loads(result.stdout.strip().splitlines()[-1])
                    self.assertEqual(payload['handler'], mode)
                    if mode == 'for-request':
                        self.assertEqual(payload['req_id'], 'req-123')
                        self.assertEqual(payload['cmd'], ['--owner-child', 'host', 'update', 'accept', 'apply'])

    def test_only_accept_can_bootstrap_role_detection_from_a_protected_return_record(self):
        import om_owner_requests
        from omctl import cli

        self.addCleanup(settings.clear_return_snapshot)
        self.enterContext(patch.object(settings, '_is_installed', return_value=True))
        self.enterContext(patch.dict(os.environ, {'SUDO_UID': ''}))
        self.enterContext(patch.object(os, 'geteuid', return_value=0))
        self.path.write_text('[bad\n')
        self.path.chmod(0o644)
        self.enterContext(self._fstat_with())
        journal = self.folder / 'release-lane.json'
        data = self._valid_settings()
        journal.write_text(json.dumps(dict(schema=1, transaction_id='1' * 32, status='ACCEPT',
                                           settings_snapshot=data)))
        journal.chmod(0o600)
        self.enterContext(self._fstat_with(path=journal))
        self.enterContext(patch.object(settings, 'RETURN_RECORD', journal))

        def role():
            self.assertEqual(settings.load_core(), data)
            return 'dev'

        with patch.object(cli, 'detect_role', side_effect=role), patch.object(cli, 'dispatch', return_value=0) as run:
            for action in ('plan', 'apply'):
                settings.clear_return_snapshot()
                with self.subTest(action=action):
                    self.assertEqual(cli.run(['host', 'update', 'accept', action]), 0)
                    self.assertEqual(run.call_args.args[0].handler, 'om_kit:host_update_accept')
                    self.assertEqual(run.call_args.args[1], [] if action == 'plan' else ['apply'])
            with patch.object(om_owner_requests, 'run_owner_command', return_value=0) as owner:
                self.assertEqual(cli.run(['--for-request', 'req-123', 'host', 'update', 'accept', 'apply']), 0)
                self.assertEqual(owner.call_args.args[:2], ('req-123', 'omctl host update accept'))
                child = owner.call_args.args[2][2:]
                self.assertEqual(child, ['--owner-child', 'host', 'update', 'accept', 'apply'])
                self.assertEqual(cli.run(child), 0)
                self.assertEqual(cli.run(['--json', 'host', 'update', 'accept', 'plan']), 0)
                self.assertEqual(run.call_args.args[1], ['--json'])
                self.assertEqual(cli.run(['--json', '--for-request', 'req-123', 'host', 'update', 'accept', 'plan']), 0)
                self.assertEqual(owner.call_args.args[2][2:], ['--owner-child', 'host', 'update', 'accept', 'plan', '--json'])
                owner.reset_mock()
                self.assertIsNone(settings._RETURN_SNAPSHOT)
                for prefix in ([], ['--for-request', 'req-123'], ['--owner-child']):
                    with self.subTest(prefix=prefix), patch.object(settings, 'activate_return_snapshot') as activate, \
                            patch('sys.stderr', new_callable=io.StringIO) as err:
                        self.assertEqual(cli.run([*prefix, 'host', 'update', 'apply']), 3)
                        self.assertIn('invalid TOML', err.getvalue())
                        activate.assert_not_called()
                owner.assert_not_called()
            journal.chmod(0o644)
            with patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(cli.run(['host', 'update', 'accept', 'apply']), 3)
                self.assertIn('cannot use return record', err.getvalue())
                self.assertEqual(len(err.getvalue().splitlines()), 1)

    def test_return_reader_refuses_unsafe_or_invalid_journals_and_supports_old_records(self):
        self.addCleanup(settings.clear_return_snapshot)
        self.enterContext(patch.object(settings, '_is_installed', return_value=True))
        self.enterContext(patch.object(os, 'geteuid', return_value=0))
        journal = self.folder / 'release-lane.json'
        old = dict(schema=1, transaction_id='1' * 32, status='RESTORE')
        journal.write_text(json.dumps(old))
        journal.chmod(0o600)
        link = self.folder / 'link'
        link.symlink_to(journal)
        for path, uid, mode, raw in (
            (link, 0, 0o600, json.dumps(old)),
            (journal, 1000, 0o600, json.dumps(old)),
            (journal, 0, 0o644, json.dumps(old)),
            (journal, 0, 0o640, json.dumps(old)),
            (journal, 0, 0o620, json.dumps(old)),
            (journal, 0, 0o602, json.dumps(old)),
            (journal, 0, 0o600, json.dumps(old) + ' ' * 65536),
            (journal, 0, 0o600, json.dumps(dict(old, settings_snapshot={}))),
            (journal, 0, 0o600, '{}'),
        ):
            journal.write_text(raw)
            with self.subTest(path=path, uid=uid, mode=mode, size=len(raw)), \
                    self._fstat_with(path=journal, uid=uid, mode=mode):
                with self.assertRaises(settings.SettingsError):
                    settings.activate_return_snapshot(path)
                with self.assertRaises(settings.SettingsError):
                    settings.load_core()
        journal.write_text(json.dumps(old))
        with self._fstat_with(path=journal):
            nonroot = os.getuid() or 1001
            with patch.object(os, 'geteuid', return_value=nonroot), self.assertRaises(settings.SettingsError):
                settings.activate_return_snapshot(journal)
            self.assertIsNone(settings._RETURN_SNAPSHOT)
            self.assertTrue(settings.activate_return_snapshot(journal))
            self.assertEqual(settings.load_core(), settings.fallback_values())

    def test_installed_machine_with_valid_settings_passes_preflight_for_install_and_update(self):
        data = self._write_valid()
        machine = self._valid_machine(data)

        class _PreflightPassed(RuntimeError):
            pass

        for label, action in (
            ('first-install', lambda: install.main(['dev'])),
            ('update', lambda: release.apply('dev')),
        ):
            with self.subTest(action=label), \
                    self._fstat_with(uid=0, mode=0o644), \
                    patch.object(settings, '_default_machine', return_value=machine), \
                    patch.object(om_core, 'require_host', side_effect=_PreflightPassed) as host, \
                    patch.object(install, 'run') as run, \
                    patch.object(release, 'transaction_lock') as lock:
                with self.assertRaises(_PreflightPassed):
                    action()
                host.assert_called_once_with(install.HOSTS['dev'])
                run.assert_not_called()
                lock.assert_not_called()


class GatewayFreePeerAndLinkListTests(unittest.TestCase):
    """os#2 c1: browser UI settings, system_view and link_latency omit gateway entries without a gateway."""

    def _reload_with_gateway(self, enabled: bool, edge_host: str):
        from om_browser_ui import settings as ui_settings, system_view
        from om_work import link_latency

        deploy = copy.deepcopy(om_core._DEPLOY)
        deploy['gateway']['enabled'] = enabled
        deploy['gateway']['host'] = edge_host
        hosts = {'dev': om_core.DEV_HOST, 'edge': edge_host}

        try:
            with patch.object(om_core, '_DEPLOY', deploy), \
                    patch.object(om_core, 'EDGE_HOST', edge_host), \
                    patch.object(om_core, 'HOSTS', hosts):
                importlib.reload(ui_settings)
                importlib.reload(system_view)
                importlib.reload(link_latency)
                return {
                    'kit_peers': ui_settings.KIT_PEERS,
                    'kit_machines': ui_settings.KIT_MACHINES,
                    'gateway_keys': system_view.GATEWAY_KEYS,
                    'node_keys': system_view.NODE_KEYS,
                    'link_peer_keys': system_view.LINK_PEER_KEYS,
                    'link_peer_labels': dict(system_view.LINK_PEER_LABELS),
                    'peer_order': link_latency.PEER_ORDER,
                    'peer_labels': dict(link_latency.PEER_LABELS),
                    'link_names': dict(link_latency.LINK_NAMES),
                }
        finally:
            importlib.reload(ui_settings)
            importlib.reload(system_view)
            importlib.reload(link_latency)

    def test_gateway_enabled_peer_and_link_lists_stay_identical(self):
        state = self._reload_with_gateway(True, DEFAULT_GATEWAY)
        self.assertEqual(state['kit_peers'], (DEFAULT_GATEWAY,))
        self.assertEqual(state['kit_machines'], (om_core.DEV_HOST, DEFAULT_GATEWAY))
        self.assertEqual(state['gateway_keys'], ('edge',))
        self.assertIn('edge', state['node_keys'])
        self.assertIn('edge', state['link_peer_keys'])
        self.assertEqual(state['link_peer_labels']['edge'], DEFAULT_GATEWAY)
        self.assertIn('edge', state['peer_order'])
        self.assertEqual(state['peer_labels']['edge'], DEFAULT_GATEWAY)
        self.assertEqual(state['link_names']['edge'], f'dev ↔ {DEFAULT_GATEWAY}')

    def test_gateway_free_peer_and_link_lists_omit_edge(self):
        for enabled, edge_host in ((False, ''), (False, DEFAULT_GATEWAY), (True, '')):
            with self.subTest(enabled=enabled, edge_host=edge_host):
                state = self._reload_with_gateway(enabled, edge_host)
                self.assertEqual(state['kit_peers'], ())
                self.assertEqual(state['kit_machines'], (om_core.DEV_HOST,))
                self.assertEqual(state['gateway_keys'], ())
                self.assertNotIn('edge', state['node_keys'])
                self.assertNotIn('edge', state['link_peer_keys'])
                self.assertNotIn('edge', state['link_peer_labels'])
                self.assertNotIn('edge', state['peer_order'])
                self.assertNotIn('edge', state['peer_labels'])
                self.assertNotIn('edge', state['link_names'])


class PieceCRuntimePathsAndPagesTests(unittest.TestCase):
    """os#2 Piece C: runtime owner/home paths keep exact defaults and fail closed on invalid home."""

    def _load_browser_mcp(self):
        import importlib.machinery
        import importlib.util
        path = support.ROOT / 'kit' / 'bin' / 'om-browser-mcp'
        loader = importlib.machinery.SourceFileLoader('om_browser_mcp_mod', str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_present_values_keep_exact_default_paths_and_protected_guards(self):
        import om_context
        import om_hold
        import om_kit
        import om_system
        from om_browser_ui import server as ui_server, system_view

        self.assertEqual(om_hold._CANONICAL_HOME, DEFAULT_HOME)
        self.assertEqual(om_core.validated_home(), DEFAULT_HOME)
        self.assertEqual(ui_server.DOWNLOADS, DEFAULT_HOME / 'Downloads/om-browser')
        self.assertEqual(system_view.HOME_BIND_PATH, DEFAULT_HOME / 'dev')
        self.assertEqual(system_view.HOME_OWN_FS_ROOT, f'/{DEFAULT_HOME.name}/dev')
        self.assertEqual(system_view.HOME_ON_ROOT_ROOT, str(DEFAULT_HOME / 'dev'))
        self.assertEqual(
            om_system._rollback_authorized_keys(),
            (om_system.ROLLBACK / DEFAULT_HOME.name / '.ssh/authorized_keys', DEFAULT_HOME / '.ssh/authorized_keys'),
        )
        # HOME_OWN_FS_ROOT and ROLLBACK key path derive from HOME, not OWNER (e.g. home=/home/alex, owner=sam).
        with patch.object(om_core, 'OWNER', 'sam'):
            self.assertEqual(system_view._home_own_fs_root(Path('/home/alex')), '/alex/dev')
            self.assertEqual(system_view._home_own_fs_root(Path('/srv/alex')), '')
            self.assertEqual(system_view._home_own_fs_root(Path('/home')), '')
            srv_mountinfo = (
                '1 0 8:1 / / rw - ext4 /dev/sda1 rw\n'
                '2 1 8:1 /srv/alex/dev /srv/alex/dev rw - ext4 /dev/sda1 rw\n'
            )
            self.assertEqual(
                system_view.classify_home_bind(
                    srv_mountinfo,
                    bind_point='/srv/alex/dev',
                    own_root=system_view._home_own_fs_root(Path('/srv/alex')),
                    on_root='/srv/alex/dev',
                ),
                'part_of_root',
            )
            self.assertEqual(
                om_system._rollback_authorized_keys(Path('/home/alex')),
                (om_system.ROLLBACK / 'alex/.ssh/authorized_keys', Path('/home/alex/.ssh/authorized_keys')),
            )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('OM_KIT_SOURCE', None)
            self.assertEqual(om_kit.source_root(), DEFAULT_HOME / 'dev/os')

        mcp = self._load_browser_mcp()
        self.assertEqual(
            mcp.orca_identity({'title': 'Coordinator'}, {'path': str(DEFAULT_HOME / 'worktrees/os/issue-2'), 'displayName': 'issue-2'})['project'],
            'os',
        )
        self.assertEqual(
            mcp.orca_identity({'title': 'Lead'}, {'path': str(DEFAULT_HOME / 'dev/os'), 'displayName': 'os'})['project'],
            'os',
        )

        # om_context.inspect keeps exact protected mount list for the default home and tracks configured /home/alex.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            pdir = proc / '42'
            pdir.mkdir()
            (pdir / 'status').write_text('Name:\tbash\nNoNewPrivs:\t0\nUid:\t1000\t1000\t1000\t1000\nSeccomp:\t0\n', encoding='utf-8')
            (pdir / 'cgroup').write_text('0::/user.slice/user-1000.slice/session-1.scope\n', encoding='utf-8')
            (pdir / 'mountinfo').write_text(
                f'1 0 8:1 / {DEFAULT_HOME}/.ssh rw - ext4 /dev/sda1 rw\n'
                '2 0 8:1 / /home/alex/.ssh rw - ext4 /dev/sda1 rw\n',
                encoding='utf-8',
            )
            with patch.object(os, 'readlink', return_value='/'):
                default_mounts = [m['path'] for m in om_context.inspect(42, proc_root=proc)['mounts']]
                self.assertEqual(default_mounts, [str(DEFAULT_HOME / '.ssh')])
                with patch.object(om_core, 'HOME', Path('/home/alex')), \
                        patch.object(om_core, 'OWNER', 'alex'):
                    alex_mounts = [m['path'] for m in om_context.inspect(42, proc_root=proc)['mounts']]
                    self.assertEqual(alex_mounts, ['/home/alex/.ssh'])

        with patch.object(mcp, 'HOME', Path('/home/alex')):
            self.assertEqual(
                mcp.orca_identity({'title': 'Coordinator'}, {'path': '/home/alex/worktrees/os/issue-2', 'displayName': 'issue-2'})['project'],
                'os',
            )
            self.assertNotIn(
                'project',
                mcp.orca_identity({'title': 'Coordinator'}, {'path': str(DEFAULT_HOME / 'worktrees/os/issue-2'), 'displayName': 'issue-2'}),
            )

    def test_folder_protecting_guards_refuse_empty_relative_or_root_home(self):
        import om_context
        import om_hold
        import om_orca_names

        mcp = self._load_browser_mcp()
        bad_homes = (
            '', None, '/', '//', 'relative/home', '/home/alex/../other',
            '/root', '/root/', '/root/.', '/./root', '///root', '//root', '//home/alex',
            '/home/alex smith', '/home/alex:1',
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            pdir = proc / '42'
            pdir.mkdir()
            (pdir / 'status').write_text('Name:\tbash\nNoNewPrivs:\t0\nUid:\t1000\t1000\t1000\t1000\nSeccomp:\t0\n', encoding='utf-8')
            (pdir / 'cgroup').write_text('0::/user.slice/user-1000.slice/session-1.scope\n', encoding='utf-8')
            (pdir / 'mountinfo').write_text(f'1 0 8:1 / {DEFAULT_HOME}/.ssh rw - ext4 /dev/sda1 rw\n', encoding='utf-8')
            for bad_home in bad_homes:
                with self.subTest(bad_home=bad_home):
                    with self.assertRaisesRegex(ValueError, r'^home: '):
                        om_core.validated_home(bad_home)
                    with patch.object(os, 'readlink', return_value='/'), \
                            patch.object(om_core, 'HOME', bad_home):
                        ctx = om_context.inspect(42, proc_root=proc)
                        self.assertNotIn('mounts', ctx)
                        self.assertRegex(ctx.get('error', ''), r'^ValueError: home: ')
                    with patch.object(om_hold, 'RECORDS_HOME', bad_home), self.assertRaises(om_hold.StageDHoldError) as hold_err:
                        om_hold.assert_records_endpoints_custody(None, None)
                    self.assertTrue(hold_err.exception.reason.startswith('home: '))
                    with patch.object(mcp, 'HOME', bad_home), self.assertRaisesRegex(ValueError, r'^home: '):
                        mcp.orca_identity({'title': 'Coordinator'}, {'path': str(DEFAULT_HOME / 'dev/os'), 'displayName': 'os'})

        # om_hold imports cleanly under python3 -I without raising on import.
        res = subprocess.run(
            [sys.executable, '-I', '-c', f"import sys; sys.path.insert(0, {str(support.ROOT / 'kit/lib')!r}); import om_hold; print(om_hold._CANONICAL_HOME)"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), str(DEFAULT_HOME))

        # om_orca_names stays stdlib-only for `python3 -I __file__ dev-lead-place ...` and tracks OWNER in is_branch_slug.
        orca_res = subprocess.run(
            [sys.executable, '-I', str(support.ROOT / 'kit/lib/om_orca_names.py'), 'dev-lead-place', 'rt-1', 'all', '5'],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(orca_res.returncode, 0, orca_res.stderr)
        self.assertEqual(json.loads(orca_res.stdout)['code'], 'WitnessRefused')
        with patch.object(om_core, 'OWNER', 'alex'):
            self.assertTrue(om_orca_names.is_branch_slug('alex/feature branch'))

    def test_d1_unit_templates_render_byte_identical_to_f020b990_and_fail_closed(self):
        import hashlib
        import om_browser
        import om_browser_instances as I
        import om_orca

        # Exact SHA-256 digests of the 10 D1 templates at rename head f020b990.
        # Under present settings for the default account, rendered output must be byte-for-byte identical.
        f020b990_digests = {
            'om-disk-hygiene.service': '3b5c2a113c3632b582da0af76a6b5bb934db803ea7736fcb296c61c81712bdfe',
            'om-project-audit.service': '349ec30b949bec57106a883e9aa86281a06a6c1c076dfc7e7f823234ea5a4701',
            'orca-serve.service': 'db7a5018d7bdf67a7e80ce8ccc96510ad91112050bb79ba67d676c75a388fb25',
            'om-hermes-broker@.service': '25aaf18eb46675837314b71d47d368f50361c87aec0ab69a70a5e036ca188626',
            'om-hermes-env.service': '4eb42a008de7bc9e7f34611e0d78c1d3385e06c80fef6bc4ba4126013d9c43e9',
            'om-browser-controller.service': 'fe2c0e3f1568df5e05b9334177b8995c13af07447574343615f3d96406cb8ef7',
            'om-browser-display.service': '6cd86290ef2699bbcb8ab57545e0fbabf2ba254ed872801fb91474475cf394a7',
            'om-browser-session.service': '5c55e08060d1b7e44cbe640f197015c440ded011294ca5bfc46ac39bf8cf6dcd',
            'om-browser.service': '95d91d6b0b15c5a28b6525f8e056379d0ba29c18bc5e05770d006de4bb1f6c1c',
            'om-browser.tmpfiles': 'c3a800d6141bd871cc256c78155067dc25741febc239b3c070db23ce04c5f2ed',
        }
        templates_dir = support.ROOT / 'kit/templates'
        for name, expected in f020b990_digests.items():
            with self.subTest(template=name):
                raw = (templates_dir / name).read_text(encoding='utf-8')
                self.assertNotIn(DEFAULT_USER, raw, f'{name} still contains the default user')
                rendered = settings.render_unit_template(
                    raw,
                    allow_remaining=frozenset(I.MAIN.placeholders()) if name.startswith('om-browser') else frozenset(),
                )
                self.assertEqual(hashlib.sha256(rendered.encode('utf-8')).hexdigest(), expected)

        # Live callers render cleanly with zero leftover marks.
        self.assertEqual(
            hashlib.sha256(om_orca.unit_text().encode('utf-8')).hexdigest(),
            f020b990_digests['orca-serve.service'],
        )
        hermes_docs = install.hermes_documents(templates_dir)
        self.assertEqual(
            hashlib.sha256(hermes_docs['/etc/systemd/system/om-hermes-broker@.service'].encode('utf-8')).hexdigest(),
            f020b990_digests['om-hermes-broker@.service'],
        )
        browser_docs = om_browser.documents(templates_dir, visible_gib=32, instance='main')
        self.assertIn('/etc/systemd/system/om-browser.service', browser_docs)
        self.assertNotRegex(browser_docs['/etc/systemd/system/om-browser.service'], r'@[A-Z][A-Z0-9_]*@')

        # Alternate settings render cleanly with zero leftover marks.
        alt = dict(settings.core_snapshot(), linux_user='alex', home='/srv/alex', owner_name='Alex')
        alt_orca = settings.render_unit_template((templates_dir / 'orca-serve.service').read_text(encoding='utf-8'), settings=alt)
        self.assertIn('User=alex\nGroup=alex\nWorkingDirectory=/srv/alex/dev', alt_orca)
        self.assertNotRegex(alt_orca, r'@[A-Z][A-Z0-9_]*@')

        # Unreplaced/unknown mark refuses.
        with self.assertRaisesRegex(ValueError, r'Unreplaced template mark'):
            settings.render_unit_template('User=@LINUX_USER@\nX=@UNKNOWN_MARK@\n')

        # Missing or unsafe systemd values (% or whitespace or quotes/backslash/control chars) refuse.
        for bad_patch in (
            {'linux_user': ''},
            {'linux_user': 'al ex'},
            {'linux_user': 'alex%n'},
            {'home': '/home/al ex'},
            {'home': '/home/alex%n'},
            {'home': '/home/alex"q'},
            {'home': '/home/alex\\x'},
            {'home': '/home/alex\x07'},
            {'home': '/root'},
            {'owner_name': ''},
            {'owner_name': 'Alex%n'},
            {'owner_name': 'Alex\nExecStart=/bin/sh'},
            {'owner_name': 'Alex\x07'},
        ):
            with self.subTest(bad_patch=bad_patch):
                bad_snap = dict(settings.core_snapshot(), **bad_patch)
                with self.assertRaises(ValueError):
                    settings.render_unit_template('User=@LINUX_USER@\nHOME=@HOME@\nDesc=@OWNER_NAME@\n', settings=bad_snap)

        # Hermes boundary fingerprint hashes the rendered om-hermes-broker@.service text.
        import om_hermes
        with patch.object(om_hermes, 'INSTALLED', support.ROOT / 'kit'):
            fp_default = om_hermes.fingerprint()['om-hermes-broker@.service']
            self.assertEqual(fp_default, f020b990_digests['om-hermes-broker@.service'])
            with patch.object(settings, 'core_snapshot', return_value=alt):
                fp_alt = om_hermes.fingerprint()['om-hermes-broker@.service']
                self.assertIsNotNone(fp_alt)
                self.assertNotEqual(fp_alt, fp_default)
            bad_fp_snap = dict(settings.core_snapshot(), home='/home/alex%n')
            with patch.object(settings, 'core_snapshot', return_value=bad_fp_snap):
                self.assertIsNone(om_hermes.fingerprint()['om-hermes-broker@.service'])

        # configure_units() refuses before the first managed_write if any template (even a later group) fails.
        writes = []
        with patch.object(install, 'DEST', support.ROOT / 'kit'), \
                patch.object(install, 'hermes_documents', side_effect=ValueError('Unreplaced template mark(s): @BAD@')), \
                patch.object(install, 'managed_write', side_effect=lambda *a, **k: writes.append(a)):
            with self.assertRaisesRegex(ValueError, r'Unreplaced template mark'):
                install.configure_units()
        self.assertEqual(writes, [])

    def test_d3_shell_and_json_templates_render_identically_and_refuse_unsafe_values(self):
        import hashlib
        import om_browser_instances as I

        templates_dir = support.ROOT / 'kit/templates'
        # zshrc renders byte-for-byte identical to f020b990 under present settings.
        zshrc_raw = (templates_dir / 'zshrc').read_text(encoding='utf-8')
        self.assertNotIn(f'DEFAULT_USER={DEFAULT_USER}', zshrc_raw)
        zshrc_rendered = settings.render_shell_template(zshrc_raw)
        self.assertEqual(
            hashlib.sha256(zshrc_rendered.encode('utf-8')).hexdigest(),
            '8b494437d59285ad6563c50592d623bacd65f27f2fcf0fb8fe81c53ce19d4635',
        )
        alt = dict(settings.core_snapshot(), linux_user='alex', home='/srv/alex', owner_name='Alex')
        self.assertIn('DEFAULT_USER=alex\n', settings.render_shell_template(zshrc_raw, settings=alt))

        # Shell renderer refuses shell metachars (in linux_user and home), whitespace, and unreplaced marks.
        for bad_user in ('', 'al ex', 'alex;id', 'alex$(id)', "alex'x", 'alex"x', 'alex%n'):
            with self.subTest(bad_shell_user=bad_user):
                bad_snap = dict(settings.core_snapshot(), linux_user=bad_user)
                with self.assertRaises(ValueError):
                    settings.render_shell_template('DEFAULT_USER=@LINUX_USER@\n', settings=bad_snap)
        for bad_home in ('/home/alex;id', '/home/alex$(id)', '/home/alex$HOME', '/home/alex`id`', '/home/alex|sh'):
            with self.subTest(bad_shell_home=bad_home):
                bad_snap = dict(settings.core_snapshot(), home=bad_home)
                with self.assertRaises(ValueError):
                    settings.render_shell_template('HOME=@HOME@\n', settings=bad_snap)
        with self.assertRaisesRegex(ValueError, r'Unreplaced template mark'):
            settings.render_shell_template('DEFAULT_USER=@LINUX_USER@\nX=@UNKNOWN@\n')
        with self.assertRaisesRegex(ValueError, r'Unreplaced template mark\(s\): @OWNER_NAME@'):
            settings.render_shell_template('OWNER=@OWNER_NAME@\n')

        # All 7 policy and role guides render via render_policy_identity() with another owner/home,
        # leaving no default home path and only the exact allowlisted theme/label/anchor occurrences.
        kept_tokens = {
            'AGENTS.md': [],
            'PROFILES.md': [f'{DEFAULT_OWNER} Theme'],
            'roles/analyst.md': [f'{DEFAULT_OWNER} Theme'],
            'roles/coordinator.md': [],
            'roles/director.md': [f'{DEFAULT_OWNER} Theme', f'{DEFAULT_OWNER} theme', f'#the-workboard-and-{DEFAULT_OWNER}s-steps'],
            'roles/lead.md': [f'{DEFAULT_OWNER} Theme', f'{DEFAULT_OWNER} theme'],
            'roles/worker.md': [],
        }
        with patch.object(settings, 'core_snapshot', return_value=alt):
            for rel, expected_kept in kept_tokens.items():
                with self.subTest(policy_guide=rel):
                    rendered = install.render_policy_identity((templates_dir / rel).read_text(encoding='utf-8'))
                    self.assertNotIn(str(DEFAULT_HOME), rendered)
                    self.assertIn('Alex', rendered)
                    if rel == 'AGENTS.md':
                        self.assertIn('/srv/alex/', rendered)
                    scrubbed = rendered
                    for token in expected_kept:
                        self.assertIn(token, scrubbed)
                        scrubbed = scrubbed.replace(token, '', 1)
                    self.assertNotIn(DEFAULT_OWNER, scrubbed)

        # Live zshrc callers: configure_shell() refuses before any dir/file write, and generated_documents renders identically.
        shell_actions = []
        bad_shell_snap = dict(settings.core_snapshot(), linux_user='alex;id')
        with patch.object(install, 'DEST', support.ROOT / 'kit'), \
                patch.object(settings, 'core_snapshot', return_value=bad_shell_snap), \
                patch.object(install, 'user_dir', side_effect=lambda *a, **k: shell_actions.append(('dir', a))), \
                patch.object(install, 'managed_owner_write', side_effect=lambda *a, **k: shell_actions.append(('write', a))):
            with self.assertRaises(ValueError):
                install.configure_shell()
        self.assertEqual(shell_actions, [])
        with patch.object(release, 'visible_memory_gib', return_value=64):
            gen_docs = release.generated_documents('dev')
        self.assertEqual(
            hashlib.sha256(gen_docs[str(release.HOME / '.zshrc')].encode('utf-8')).hexdigest(),
            '8b494437d59285ad6563c50592d623bacd65f27f2fcf0fb8fe81c53ce19d4635',
        )

        # chromium-policy-om-browser.json renders through json module with zero leftover marks.
        pol_raw = (templates_dir / 'chromium-policy-om-browser.json').read_text(encoding='utf-8')
        self.assertNotIn(str(DEFAULT_HOME), pol_raw)
        pol_default = json.loads(settings.render_json_template(pol_raw, allow_remaining=frozenset({'@WEB_ADDRESS@'})))
        self.assertEqual(pol_default['URLAllowlist'], [f'file://{DEFAULT_HOME}/Downloads/om-browser/.om-uploads/session-'])
        pol_alt = json.loads(settings.render_json_template(pol_raw, settings=alt, allow_remaining=frozenset({'@WEB_ADDRESS@'})))
        self.assertEqual(pol_alt['URLAllowlist'], ['file:///srv/alex/Downloads/om-browser/.om-uploads/session-'])
        bp = I.browser_policy(pol_raw, I.MAIN)
        self.assertNotRegex(bp, r'@[A-Z][A-Z0-9_]*@')
        self.assertEqual(json.loads(bp)['URLAllowlist'], [f'file://{DEFAULT_HOME}/Downloads/om-browser/.om-uploads/session-'])

        # JSON renderer refuses unsafe home chars and unreplaced marks.
        for bad_home in ('/home/al ex', '/home/alex"q', '/home/alex\\x', '/home/alex%n'):
            with self.subTest(bad_json_home=bad_home):
                bad_snap = dict(settings.core_snapshot(), home=bad_home)
                with self.assertRaises(ValueError):
                    settings.render_json_template(pol_raw, settings=bad_snap, allow_remaining=frozenset({'@WEB_ADDRESS@'}))
        with self.assertRaisesRegex(ValueError, r'Unreplaced template mark'):
            settings.render_json_template('{"a": "@UNKNOWN@"}')

    def test_d2_risk_unit_templates_render_byte_identical_to_f020b990_and_fail_closed(self):
        import hashlib

        # Exact SHA-256 digests of the 5 D2 risk templates at rename head f020b990.
        f020b990_digests = {
            'om-admin.tmpfiles': 'e594b74e07124da51c9e76c9c720c9f76c83858df667319160e91cc87a21c56c',
            'om-owner-requests.socket': '2cdcc8fc4c7792f28ad26d85fac2139fd06a1d56853b317b83bd42716396a7a3',
            'om-owner-requests@.service': '41800cd8b0efab8607c2ba580083422d987830e3936906afa6787466699659d9',
            'om-gov-admission@.service': '5fac12bf4753220a395f19a7fefaaa02ddee34ed0b00de919e5e0b75711e0d76',
            'om-secrets-broker.socket': '95f337ba3100cec6ce704960f03618590d42d56317d806db9d56e940c7efc2fb',
        }
        templates_dir = support.ROOT / 'kit/templates'
        admin_docs = install.admin_documents(templates_dir)
        secrets_docs = install.secrets_documents(templates_dir)
        rendered_map = {
            'om-admin.tmpfiles': admin_docs[install.ADMIN_TMPFILES],
            'om-owner-requests.socket': admin_docs['/etc/systemd/system/om-owner-requests.socket'],
            'om-owner-requests@.service': admin_docs['/etc/systemd/system/om-owner-requests@.service'],
            'om-gov-admission@.service': admin_docs['/etc/systemd/system/om-gov-admission@.service'],
            'om-secrets-broker.socket': secrets_docs['/etc/systemd/system/om-secrets-broker.socket'],
        }
        for name, expected in f020b990_digests.items():
            with self.subTest(template=name):
                raw = (templates_dir / name).read_text(encoding='utf-8')
                self.assertNotIn(DEFAULT_USER, raw, f'{name} still contains the default user')
                self.assertEqual(hashlib.sha256(rendered_map[name].encode('utf-8')).hexdigest(), expected)

        alt = dict(settings.core_snapshot(), linux_user='alex', home='/srv/alex', owner_name='Alex')
        with patch.object(settings, 'core_snapshot', return_value=alt):
            alt_admin = install.admin_documents(templates_dir)
            alt_secrets = install.secrets_documents(templates_dir)
        self.assertIn('d /run/om-admin/om 0750 root alex -', alt_admin[install.ADMIN_TMPFILES])
        self.assertIn('SocketGroup=alex\n', alt_admin['/etc/systemd/system/om-owner-requests.socket'])
        self.assertIn('InaccessiblePaths=-/run/user -/root -/srv/alex/.ssh', alt_admin['/etc/systemd/system/om-gov-admission@.service'])
        self.assertIn('InaccessiblePaths=-/run/user -/root -/srv/alex/.ssh', alt_admin['/etc/systemd/system/om-owner-requests@.service'])
        self.assertIn('SocketGroup=alex\n', alt_secrets['/etc/systemd/system/om-secrets-broker.socket'])
        for text in (*alt_admin.values(), *alt_secrets.values()):
            self.assertNotRegex(text, r'@[A-Z][A-Z0-9_]*@')

        # Pre-write refusal in configure_units() when admin_documents or secrets_documents fails.
        for fn_name in ('admin_documents', 'secrets_documents'):
            writes = []
            with self.subTest(failing_group=fn_name), \
                    patch.object(install, 'DEST', support.ROOT / 'kit'), \
                    patch.object(install, fn_name, side_effect=ValueError('Unreplaced template mark(s): @BAD@')), \
                    patch.object(install, 'managed_write', side_effect=lambda *a, **k: writes.append(a)):
                with self.assertRaisesRegex(ValueError, r'Unreplaced template mark'):
                    install.configure_units()
            self.assertEqual(writes, [])

    def test_risk_path_modules_use_settings_owner_and_validated_home(self):
        import om_owner_requests
        import om_secrets

        expected_home = str(om_core.validated_home())
        self.assertEqual(om_secrets.OWNER, om_core.OWNER)
        self.assertEqual(om_secrets.ORCA_TREE, f'{expected_home}/.orca')
        self.assertIsNotNone(om_secrets.PLACEMENT_PATHS['gh-hosts'].fullmatch(f'{expected_home}/.config/gh/hosts.yml'))
        self.assertIsNotNone(om_secrets.PLACEMENT_PATHS['ssh-key'].fullmatch(f'{expected_home}/.ssh/id_ed25519'))
        self.assertIsNone(om_secrets.PLACEMENT_PATHS['gh-hosts'].fullmatch('/home/other/.config/gh/hosts.yml'))
        self.assertIsNone(om_secrets.PLACEMENT_PATHS['ssh-key'].fullmatch('/home/other/.ssh/id_ed25519'))
        om_secrets.checked_placement_path('gh-hosts', f'{expected_home}/.config/gh/hosts.yml')
        srv_home = Path('/srv/alex')
        srv_re = re.escape(str(srv_home))
        srv_paths = {
            'gh-hosts': re.compile(srv_re + r'/\.config/gh/hosts\.yml\Z'),
            'ssh-key': re.compile(srv_re + r'/\.ssh/id_[A-Za-z0-9_-]+\Z'),
        }
        with patch.object(om_secrets, '_HOME', srv_home), \
                patch.object(om_secrets, 'ORCA_TREE', str(srv_home / '.orca')), \
                patch.object(om_secrets, 'PLACEMENT_PATHS', srv_paths):
            om_secrets.checked_placement_path('gh-hosts', '/srv/alex/.config/gh/hosts.yml')
            om_secrets.checked_placement_path('ssh-key', '/srv/alex/.ssh/id_ed25519')
            with self.assertRaises(om_secrets.Refusal):
                om_secrets.checked_placement_path('gh-hosts', f'/home/{om_secrets.OWNER}/.config/gh/hosts.yml')

        fake_pw = SimpleNamespace(pw_name=DEFAULT_USER)
        fake_ctx = {'euid': os.geteuid(), 'no_new_privileges': 0, 'mode': om_secrets.OWNER_MODES[0]}
        with patch.object(om_secrets, 'OWNER', 'alex'), \
                patch.object(om_secrets, 'inspect', return_value=fake_ctx), \
                patch.object(om_secrets.pwd, 'getpwuid', return_value=fake_pw), \
                patch.object(om_secrets.os, 'getuid', return_value=os.geteuid()):
            with self.assertRaises(om_secrets.Refusal):
                om_secrets.owner_shell()

        self.assertIn(f'from {DEFAULT_OWNER} on this subject', str(om_owner_requests.EarlierAnswersFound([{'answer': 'yes'}])))
        snap = dict(settings.core_snapshot(), owner_name='Alex')
        with patch.object(settings, 'core_snapshot', return_value=snap):
            self.assertIn('from Alex on this subject', str(om_owner_requests.EarlierAnswersFound([{'answer': 'yes'}])))

    def test_e1_risk_broker_relay_and_download_cap_follow_settings_owner_and_home(self):
        import om_browser_download_cap as dl_cap
        import om_secrets_broker as broker
        import om_telegram_relay as relay

        self.assertEqual(broker.OWNER, om_core.OWNER)
        self.assertEqual(relay.BROWSER_OWNER, om_core.OWNER)
        self.assertEqual(dl_cap.MOUNT_UNIT, f'home-{DEFAULT_HOME.name}-Downloads-om\\x2dbrowser.mount')
        self.assertEqual(
            dl_cap._systemd_mount_unit(Path('/srv/alex/Downloads/om-browser')),
            'srv-alex-Downloads-om\\x2dbrowser.mount',
        )
        self.assertEqual(
            dl_cap._systemd_mount_unit(Path('/home/alex-2/Downloads/om-browser')),
            'home-alex\\x2d2-Downloads-om\\x2dbrowser.mount',
        )
        with self.assertRaises(ValueError):
            dl_cap._systemd_mount_unit(Path('/'))

        child_code = f"""
import json, sys
sys.path.insert(0, {str(support.ROOT / 'kit/lib')!r})
import om_settings as s
snap = dict(s.fallback_values(), owner_name='Alex', linux_user='alex', github_user='alex-dev', home='/srv/alex')
s.core_snapshot = lambda: snap
import om_browser_download_cap as dl_cap
import om_secrets_broker as broker
import om_telegram_relay as relay
print(json.dumps({{
    'broker_owner': broker.OWNER,
    'relay_owner': relay.BROWSER_OWNER,
    'dl_owner': dl_cap.OWNER,
    'dl_mount': dl_cap.MOUNT_UNIT,
    'dl_mountpoint': str(dl_cap.MOUNTPOINT),
}}))
"""
        proc = subprocess.run([sys.executable, '-I', '-c', child_code], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {
            'broker_owner': 'alex',
            'relay_owner': 'alex',
            'dl_owner': 'alex',
            'dl_mount': 'srv-alex-Downloads-om\\x2dbrowser.mount',
            'dl_mountpoint': '/srv/alex/Downloads/om-browser',
        })

    def test_e1_browser_access_control_follows_configured_owner_and_refuses_builtin_and_other(self):
        import om_browser_ctl as ctl
        import om_browser_ctl.peers as peers
        import om_peer

        self.assertEqual(ctl.OWNER, om_core.OWNER)
        self.assertEqual(ctl.HOME, om_core.HOME)
        self.assertEqual(launch.OWNER, om_core.OWNER)
        self.assertEqual(launch.HOME, om_core.HOME)
        self.assertEqual(peers.OWNER, om_core.OWNER)

        uids = {'alex': 2000, DEFAULT_USER: 1000, 'other': 3000, 'om-hermes': 900, 'om-telegram': 901, 'root': 0}
        cases = (
            ('owner', '0::/user.slice/user-2000.slice/session-1.scope', 0),
            ('orca_agent', '0::/om.slice/om-workloads.slice/orca-serve.service', 1),
            ('coding_worker', '0::/om.slice/om-workloads.slice/om-agent-demo.service', 1),
            ('native_host', '0::/om.slice/om-browser.slice/om-browser.service', 1),
        )
        with patch.object(peers, 'OWNER', 'alex'):
            with patch.object(peers, 'account_uid', side_effect=lambda name: uids.get(name)):
                facts_obj = peers.Facts()
            self.assertIn('alex', facts_obj.uids)
            self.assertNotIn(DEFAULT_USER, facts_obj.uids)
            for expected_kind, cgroup, nnp in cases:
                with self.subTest(kind=expected_kind):
                    self.assertEqual(
                        peers.principal_of({'uids': [2000, 2000, 2000, 2000], 'no_new_privileges': nnp, 'cgroup': cgroup}, uids),
                        expected_kind,
                    )
                    for bad_uid in (1000, 3000):
                        with self.assertRaises(om_peer.Refusal):
                            peers.principal_of(
                                {'uids': [bad_uid, bad_uid, bad_uid, bad_uid], 'no_new_privileges': nnp, 'cgroup': cgroup},
                                uids,
                            )

        child_code = f"""
import json, sys
sys.path.insert(0, {str(support.ROOT / 'kit/lib')!r})
import om_settings as s
snap = dict(s.fallback_values(), owner_name='Alex', linux_user='alex', github_user='alex-dev', home='/srv/alex')
s.core_snapshot = lambda: snap
import om_browser_ctl as ctl
import om_browser_ctl.peers as p
import om_browser_launch as ln
print(json.dumps({{
    'ctl_owner': ctl.OWNER,
    'ctl_home': str(ctl.HOME),
    'peers_owner': p.OWNER,
    'peers_principal_owner': p.PRINCIPALS['owner'][1],
    'launch_owner': ln.OWNER,
    'launch_home': str(ln.HOME),
}}))
"""
        proc = subprocess.run([sys.executable, '-I', '-c', child_code], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {
            'ctl_owner': 'alex',
            'ctl_home': '/srv/alex',
            'peers_owner': 'alex',
            'peers_principal_owner': 'alex',
            'launch_owner': 'alex',
            'launch_home': '/srv/alex',
        })

    def test_e1_analyst_pair_guide_board_and_page_agree_for_second_owner(self):
        from om_work import board
        from test_browser_ui_agents import run_agents_node

        alt = dict(settings.core_snapshot(), owner_name='Alex', linux_user='alex', home='/srv/alex')
        with patch.object(settings, 'core_snapshot', return_value=alt):
            analyst_rendered = install.render_policy_identity(
                (support.ROOT / 'kit/templates/roles/analyst.md').read_text(encoding='utf-8')
            )
            self.assertIn('`waiting-on-alex`', analyst_rendered)
            self.assertNotIn(f'waiting-on-{DEFAULT_OWNER}', analyst_rendered)
            self.assertEqual(board._display_state('waiting-on-alex'), 'you')
            self.assertEqual(board._display_state('waiting-on-owner'), 'you')
            self.assertIsNone(board._display_state(f'waiting-on-{DEFAULT_OWNER}'))

            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                folder.chmod(0o755)
                plan = folder / 'PLAN.md'
                with patch('om_coordinator_launch.analyst_evidence_path', return_value=folder), \
                        patch('om_roles_thin.status_directory', side_effect=lambda p, private=False: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                        patch.object(board.c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                    plan.write_text('Workboard: 2 / waiting-on-alex\n', encoding='utf-8')
                    plan.chmod(0o644)
                    self.assertEqual(
                        board._analyst_progress('ws-1', evidence_dir=folder, project='os'),
                        {'analyst_round': 2, 'analyst_state': 'waiting-on-alex'},
                    )
                    plan.write_text('Workboard: 3 / waiting-on-owner\n', encoding='utf-8')
                    self.assertEqual(
                        board._analyst_progress('ws-1', evidence_dir=folder, project='os'),
                        {'analyst_round': 3, 'analyst_state': 'waiting-on-owner'},
                    )
                    plan.write_text(f'Workboard: 4 / waiting-on-{DEFAULT_OWNER}\n', encoding='utf-8')
                    self.assertEqual(board._analyst_progress('ws-1', evidence_dir=folder, project='os'), {})

        run_agents_node(
            self,
            """
const prevCeui = globalThis.window.CEUI;
try {
  globalThis.window.CEUI = { ...prevCeui, deployment: { ...prevCeui.deployment, owner: 'Alex' } };
  assert.equal(CEAgents.validateState('waiting-on-alex').st, 'you');
  assert.equal(CEAgents.validateState('waiting-on-owner').st, 'you');
  assert.equal(CEAgents.validateState(DEFAULT_STATE).st, 'unknown');
} finally {
  globalThis.window.CEUI = prevCeui;
}
""".replace('DEFAULT_STATE', json.dumps(f'waiting-on-{DEFAULT_OWNER}')),
        )


if __name__ == '__main__':
    unittest.main()
