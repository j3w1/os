"""Settings boundaries for installation, release and the browser controller."""
import support

import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ce_browser
import ce_browser_launch as launch
import ce_core
import ce_install as install
import ce_release as release
import ce_settings as settings
from test_browser_launch import Layout, unlocked
from test_settings import _write_toml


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
        for action in (lambda: install.main(['dev']), lambda: release.apply('dev'),
                       lambda: release.recovery('dev')):
            for reason, text, home in (('file not found', None, data['home']),
                                       ('invalid TOML', '[', data['home']),
                                       ('does not match', source, '/home/other'),
                                       ('machine_name: replace the invented', source, data['home'])):
                machine['user_info'] = lambda _, home=home: (1000, home)
                with self.subTest(action=action, reason=reason), \
                        patch.object(settings, 'load', wraps=settings.load) as load, \
                        patch.object(ce_core, 'require_host') as host, \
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

    def test_display_zone_does_not_set_clock_or_shift_timers(self):
        timers = []
        with patch.object(install, 'run') as run, patch.object(install, 'atomic') as write, \
                patch.object(settings, 'check_not_invented'):
            for zone in ('Asia/Tokyo', 'America/Lima'):
                data = dict(settings.fallback_values(), time_zone=zone)
                with patch.object(settings, 'load', return_value=data), patch.object(ce_core, '_DEPLOY', data):
                    install.settings_preflight()
                    docs = release.generated_documents('dev')
                    timers.append({k: v for k, v in docs.items() if k.endswith('.timer')})
                    self.assertNotIn('/etc/localtime', docs)
            run.assert_not_called()
            write.assert_not_called()
        self.assertTrue(timers[0])
        self.assertEqual(*timers)

    def test_update_preflight_precedes_checkout_changes(self):
        import ce_kit

        with patch('ce_dev.cli.detect_role', return_value='dev'), patch('ce_stage_d.assert_no_hold'), \
                patch.object(install, 'settings_preflight', side_effect=settings.SettingsError('invalid settings')) as check, \
                patch.object(ce_kit, 'source_root', return_value=self.folder), \
                patch.object(ce_kit, 'prepare_checkout', side_effect=AssertionError('checkout changed')) as prepare:
            with self.assertRaisesRegex(settings.SettingsError, 'invalid settings'):
                ce_kit.update_main(['apply'], here=ce_kit.INSTALLED)
            check.assert_called_once_with()
            prepare.assert_not_called()

    def test_viewer_without_gateway(self):
        from ce_browser_ui import settings as viewer

        data = settings.fallback_values()
        data['gateway'].update(enabled=False, host='')
        data = settings.validate(data)
        with patch.object(ce_core, '_DEPLOY', data), patch.object(ce_core, 'EDGE_HOST', ''), \
                patch.dict(ce_core.HOSTS, edge=''), patch.dict(vars(viewer)):
            importlib.reload(viewer)
            self.assertNotIn('', viewer.KIT_MACHINES)
            self.assertEqual(tuple(viewer.KIT_PEERS), ())
            doc = viewer.default(origin='https://desk.example.ts.net')
            doc['refused_peers'] = {name: [] for name in viewer.KIT_PEERS}
            self.assertEqual(viewer.checked(doc, ce_browser.instances.MAIN), doc)

    def test_empty_web_address_omits_bare_dot_from_browser_policy(self):
        data = dict(settings.fallback_values(), web_address='')
        with patch.object(settings, 'load_core', return_value=data) as load, \
                patch.object(ce_browser.instances, 'UNIFIED_VIEWER_NAME', settings.viewer_name()), \
                patch.object(ce_core, '_DEPLOY', data), patch.object(ce_core, 'VIEWER_NAME', ''), \
                patch.object(ce_core, 'VIEWER_NAMES', ()), patch.dict(vars(launch)):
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

    def test_owner_rules_render_and_participate_in_source_drift(self):
        rules = self.folder / 'owner-rules.md'
        templates = install.KIT / 'templates'
        agents = (templates / 'AGENTS.md').read_text()
        target = str(self.folder / 'AGENTS.md')
        role = templates / 'roles/worker.md'
        rel = 'templates/roles/worker.md'
        self.assertEqual(release.generated_documents('dev')[target], agents)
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

    def test_state_repository_owner_and_unconfigured_lanes(self):
        import ce_browser_preserve as browser
        import ce_hermes_paths as hp
        import ce_hermes_preserve as hermes
        import ce_pm_preserve as pm

        self.assertEqual(hp.validate_settings({})['state_repo'], '')
        repo = ce_core._DEPLOY['github_user'] + '/state'
        self.assertEqual(hp.validate_settings({'state_repo': repo})['state_repo'], repo)
        with self.assertRaisesRegex(ValueError, 'state_repo'):
            hp.validate_settings({'state_repo': 'someone/else'})
        args = SimpleNamespace(import_prepare=True, import_dir=None, target=None, revision=None)
        with patch.object(hp, 'read_settings', return_value={'state_repo': ''}), \
                patch.object(browser, 'precheck') as precheck, patch.object(pm, 'store') as store, \
                patch.object(hermes, 'import_prepare') as prepare:
            with self.assertRaisesRegex(browser.Refused, 'Set state_repo'):
                browser.backup_main(None, True)
            with self.assertRaisesRegex(pm.Refused, 'Set state_repo'):
                pm.backup_main(True)
            with self.assertRaisesRegex(hermes.Refused, 'Set state_repo'):
                hermes.restore_dispatch(args, True)
            precheck.assert_not_called()
            store.assert_not_called()
            prepare.assert_not_called()

    def test_cached_checkout_tracks_changed_state_repository(self):
        import ce_hermes_preserve as hermes

        old, new = self.folder / 'old.git', self.folder / 'new.git'
        subprocess.run(['git', 'init', '--bare', '-q', str(new)], check=True)
        cache = self.folder / 'checkout'
        subprocess.run(['git', 'init', '-q', str(cache)], check=True)
        # The old repository is absent, so fetching before the switch would fail.
        subprocess.run(['git', '-C', str(cache), 'remote', 'add', 'origin', old.as_uri()], check=True)
        with patch.object(hermes, 'ensure_known_hosts'), patch.object(hermes, 'remote_url', return_value=new.as_uri()):
            hermes.checkout('alex/state', 'main', cache)
        url = subprocess.check_output(['git', '-C', str(cache), 'remote', 'get-url', 'origin'], text=True)
        self.assertEqual(url.strip(), new.as_uri())

    def test_native_hosts_coexist_at_start(self):
        with Layout() as layout:
            layout.chromium()
            layout.profile()
            custom = 'com.other.helper'
            launch.SETTINGS.write_text(json.dumps(dict(launch.DEFAULT_SETTINGS, native_host=custom)))
            read = launch.read_settings
            with patch.object(launch, 'read_settings', side_effect=lambda p: read(p, trusted_uid=os.getuid())), \
                    patch.dict(ce_browser.instances.INSTANCES, {'main': ce_browser.instances.MAIN}, clear=True):
                install.reconcile_browser_settings()
            current = read(launch.SETTINGS, trusted_uid=os.getuid())
            self.assertEqual(current['native_host'], custom)
            docs = install.browser_documents(install.KIT / 'templates', 64)
            launch.CHROMIUM_POLICY.write_text(docs[str(install.BROWSER_POLICY)])
            launch.NATIVE_HOSTS.mkdir()
            manifest = install.NATIVE_MESSAGING_MANIFEST
            (launch.NATIVE_HOSTS / manifest.name).write_text(docs[str(manifest)])
            self.assertEqual(json.loads(docs[str(manifest)])['name'], 'com.example.ce_browser')
            with patch.object(launch, '_root_owned', return_value=True), patch.object(launch, 'keystore_state', unlocked):
                with self.assertRaisesRegex(launch.Refusal, re.escape(custom)):
                    launch.preflight(current, trusted_uid=os.getuid())
                (launch.NATIVE_HOSTS / (custom + '.json')).write_text(json.dumps({'name': custom}))
                launch.preflight(current, trusted_uid=os.getuid())

    def test_configured_phone_id(self):
        import ce_browser_ctl
        rows = [{'id': 'handset', 'address': '100.64.0.9', 'port': 5900,
                 'password_id': 'abcd1234-1234-4321-8123-123456789abc'}]
        # Device identity is bound at startup. Isolate those imports from other tests.
        self.enterContext(patch.dict(sys.modules))
        self.enterContext(patch.dict(vars(ce_browser_ctl)))
        for name in ('ce_phone_cards', 'ce_browser_ctl.fold', 'ce_browser_ctl.fold_adb'):
            sys.modules.pop(name, None)
        with patch.object(settings, 'protected_json_file', return_value={'phones': rows}):
            from ce_browser_ctl.fold import FoldPhone, FoldSpec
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
        allowed = {'settings.example.toml', 'kit/lib/ce_settings.py',
                   'kit/lib/ce_monitor.py', 'kit/lib/ce_worktree.py'}  # pending #12
        files = subprocess.check_output(['git', 'ls-files', '-z'], cwd=support.ROOT, text=True)
        found = []
        for name in files.split('\0'):
            if not name or name in allowed or name.startswith(('tests/', 'docs/examples/')):
                continue
            if re.match(r'kit/browser/[^/]+/test/', name):
                continue
            raw = (support.ROOT / name).read_bytes()
            if b'\0' in raw:
                continue
            for number, line in enumerate(raw.decode('utf-8', errors='replace').splitlines(), 1):
                if match := pattern.search(line):
                    found.append((name, number, match.group()))
        self.assertEqual(found, [])


if __name__ == '__main__':
    unittest.main()
