"""Settings boundaries for installation, release and the browser controller."""
import support

import hashlib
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
                with patch.object(settings, 'load', return_value=data):
                    install.settings_preflight()
                    docs = release.generated_documents('dev')
                    timers.append({k: v for k, v in docs.items() if k.endswith('.timer')})
                    self.assertNotIn('/etc/localtime', docs)
            run.assert_not_called()
            write.assert_not_called()
        self.assertTrue(timers[0])
        self.assertEqual(*timers)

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
        suffix = '\n\nLocal instructions.\n'
        self.assertEqual(release.generated_documents('dev')[target], agents.rstrip() + suffix)
        rendered = install.source_text(rel, role)
        self.assertEqual(rendered, role.read_text().rstrip() + suffix)
        with patch.object(install, 'DEST', install.KIT):
            self.assertIn(agents.rstrip() + suffix, install.agent_load_set())
        manifest = {rel: hashlib.sha256(rendered.encode()).hexdigest()}
        with patch.object(install, 'source_files', return_value={rel: role}):
            self.assertFalse(install.changed_paths(manifest=manifest)['changed'])
            rules.unlink()
            rules.symlink_to(role)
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
        with patch.object(ce_browser.instances, 'protected_json_file', return_value={'phones': rows}):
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
