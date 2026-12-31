"""The OM Browser commands joined at integration (#137), mocked.

`host browser viewer`, `backup` and `restore` reach their own modules with the command line unchanged; setup
writes the shipped settings (the Password Manager extension and its native-messaging host) and upgrades
only the earlier default CE wrote; status and doctor show the upgrade rollback copy and where the last
backup is recorded. Paths live in a temporary folder (test_browser_host.Home); this machine's are never read.
"""
import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
import ce_browser as B
import ce_browser_launch as L
import ce_browser_preserve
import ce_browser_viewer
import ce_install
from ce_dev import cli, model, registry
from test_browser_host import Home

UNITS = {n: {'load': 'loaded', 'active': 'active', 'sub': 'running', 'enabled': 'enabled', 'restarts': 0,
             'result': 'success', 'main_pid': 1, 'last_exit': 0} for n in
         ('ce-browser-display.service', 'ce-browser-session.service', 'ce-browser.service',
          'ce-browser-cert-window.service', 'ce-browser-controller.service')}


class RoutingTests(unittest.TestCase):
    def test_backup_and_restore_reach_the_preservation_module_unchanged(self):
        for argv in (['backup'], ['backup', '/root/browser.age', 'apply'], ['restore'],
                     ['restore', '--payload', '20261014T120000Z.tar.zst.age'], ['restore', '--import-prepare'],
                     ['restore', '--import', '/root/import.age', '--target', 'live', 'apply']):
            with self.subTest(argv), patch.object(ce_browser_preserve, 'main', return_value=7) as main:
                self.assertEqual(B.main(list(argv)), 7)
                main.assert_called_once_with(argv)

    def test_viewer_defaults_to_status_and_passes_its_own_action(self):
        cases = {('viewer',): ['status'], ('viewer', '--json'): ['status', '--json'],
                 ('viewer', 'enable'): ['enable'], ('viewer', 'enable', 'apply'): ['enable', 'apply'],
                 ('viewer', 'disable', 'apply'): ['disable', 'apply'], ('--json', 'viewer', 'status'): ['--json', 'status']}
        for argv, expected in cases.items():
            with self.subTest(argv), patch.object(ce_browser_viewer, 'main', return_value=0) as main, \
                    patch.object(B, 'require_host') as host:
                self.assertEqual(B.main(list(argv)), 0)
                main.assert_called_once_with(expected)
                self.assertEqual(host.call_args_list, [(('forge',), {'root': True})] if 'apply' in argv else [],
                                 'an applied viewer change needs root, checked before the viewer runs')

    def test_the_other_actions_keep_their_own_parser(self):
        with patch.object(ce_browser_preserve, 'main', side_effect=AssertionError('routed')), \
                patch.object(ce_browser_viewer, 'main', side_effect=AssertionError('routed')), \
                self.assertRaises(ValueError):
            B.main(['setup', '--json'])

    def test_the_registry_offers_the_actions_and_their_options(self):
        spec = registry.by_path(('host', 'browser'))
        self.assertTrue({'viewer', 'backup', 'restore'} <= set(spec.args[0].choices))
        self.assertFalse(spec.args[1].required)
        self.assertTrue(registry.option_takes_value('--payload'))
        self.assertEqual(registry.positional_words(['restore', '--payload', 'x.tar.zst.age', '--target', 'live']),
                         ['restore'])
        self.assertNotIn('--allow-scratch', ' '.join(registry.HELP_OPTIONS[('host', 'browser')]),
                         'a root command never offers a switch that disables its own destination check')


class RefusalExitTests(unittest.TestCase):
    """REL-8: `omctl host browser` promises 3 for a refusal (nothing changed), 2 for usage and operation errors."""

    def run_cli(self, *argv):
        err = io.StringIO()
        with patch.object(cli, 'detect_role', return_value='dev'), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            code = cli.run(['host', 'browser', *argv])
        return code, err.getvalue()

    def test_restore_without_sudo_is_a_refusal(self):
        for argv in (['restore', '--import-prepare'], ['restore', '--import', '/x.age', '--target', 'live', 'apply'],
                     ['backup', 'apply']):
            with self.subTest(argv), patch('os.geteuid', return_value=1000), \
                    patch.object(ce_browser_preserve, 'restore_import', side_effect=AssertionError('ran')):
                code, err = self.run_cli(*argv)
            self.assertEqual(code, 3, err)
            self.assertIn('Run this command with sudo.', err)

    def test_setup_refusing_a_foreign_profile_is_a_refusal(self):
        with Home() as h:
            h.programs()
            L.PROFILE.mkdir(parents=True)
            (L.PROFILE / 'Cookies').write_text('')
            with patch.object(B, 'require_host'), patch.object(B, 'visible_memory_gib', return_value=62.8), \
                    patch('ce_manage.managed_diff', return_value='new'), patch.object(B, 'group_members', return_value=[]), \
                    patch('ce_manage.managed_write', side_effect=AssertionError('wrote')), \
                    patch.object(B, 'run', side_effect=AssertionError('ran')):
                code, err = self.run_cli('setup', 'apply')
            self.assertEqual(code, 3, err)
            self.assertIn('never adopts, wipes or re-seeds a profile', err)

    def test_setup_start_stop_and_restart_without_sudo_are_refusals(self):
        """DELTAB-15 (REL-8): the unit commands' root requirement is a refusal (exit 3), as the help says, not an
        operation error (exit 2); nothing runs."""
        for action in ('setup', 'start', 'stop', 'restart'):
            with self.subTest(action), patch('os.geteuid', return_value=1000), \
                    patch.object(B, action, side_effect=AssertionError('ran')):
                code, err = self.run_cli(action, 'apply')
            self.assertEqual(code, 3, err)
            self.assertIn('Run this command with sudo.', err)

    def test_setup_refusing_a_group_with_members_is_a_refusal_before_any_write(self):
        """DELTAB-12: exit 3 means nothing changed."""
        with Home() as h:
            h.programs()
            with patch.object(B, 'require_host'), patch.object(B, 'visible_memory_gib', return_value=62.8), \
                    patch('ce_manage.managed_diff', return_value='new'), \
                    patch.object(B, 'group_members', return_value=['j3w1']), \
                    patch('ce_manage.managed_write', side_effect=AssertionError('wrote')), \
                    patch.object(B, 'run', side_effect=AssertionError('ran')):
                code, err = self.run_cli('setup', 'apply')
            self.assertEqual(code, 3, err)
            self.assertIn('Nothing was changed', err)

    def test_an_action_given_apply_it_does_not_take_is_refused(self):
        with patch.object(ce_browser_viewer, 'main', side_effect=AssertionError('the viewer ran')):
            code, err = self.run_cli('viewer', 'status', 'apply')
        self.assertEqual(code, 3, err)
        self.assertIn('takes no apply', err)
        # A read action's apply is caught by the CLI itself, before the module: a usage error, as for every command.
        self.assertEqual(self.run_cli('status', 'apply')[0], 2)

    def test_an_operation_error_is_not_a_refusal(self):
        with patch.object(B, 'require_host'), patch.object(B, 'unit_names', return_value=['ce-browser.service']), \
                patch.object(B, 'profile_state', return_value='ce'), \
                patch.object(B, 'run', side_effect=ValueError('systemctl start failed')):
            code, err = self.run_cli('start', 'apply')
        self.assertEqual(code, 2, err)
        self.assertIsInstance(ce_browser_preserve.Refused('x'), model.Refused)


class SettingsTests(unittest.TestCase):
    def settings(self, value):
        L.SETTINGS.write_text(json.dumps(value))
        os.chmod(L.SETTINGS, 0o644)

    def test_setup_writes_the_extension_and_its_native_host_and_the_launcher_accepts_them(self):
        with Home():
            self.assertTrue(B.write_settings())
            self.assertEqual(json.loads(L.SETTINGS.read_text()), B.SHIPPED_SETTINGS)
            self.assertEqual(L.read_settings(), B.SHIPPED_SETTINGS)
            self.assertEqual((B.SHIPPED_SETTINGS['extension'], B.SHIPPED_SETTINGS['native_host']),
                             ('/usr/local/lib/ce-dev/browser/extension', 'com.example.ce_browser'))
            self.assertEqual(L.NATIVE_HOSTS / (B.SHIPPED_SETTINGS['native_host'] + '.json'),
                             ce_install.NATIVE_MESSAGING_MANIFEST, 'the launcher checks the manifest the release stages')
            self.assertEqual(B._settings_state(), 'default')

    def test_the_earlier_default_without_an_extension_is_upgraded_once(self):
        with Home():
            self.settings(L.DEFAULT_SETTINGS)
            self.assertEqual(B._settings_state(), 'no extension (setup writes the default)')
            self.assertTrue(B.write_settings())
            self.assertEqual(json.loads(L.SETTINGS.read_text()), B.SHIPPED_SETTINGS)
            self.assertFalse(B.write_settings(), 'a second setup changes nothing')

    def test_an_owner_choice_is_kept(self):
        with Home():
            mine = dict(L.DEFAULT_SETTINGS, extension='/opt/my-extension')
            self.settings(mine)
            self.assertFalse(B.write_settings())
            self.assertEqual(json.loads(L.SETTINGS.read_text()), mine)
            self.assertEqual(B._settings_state(), 'configured')

    def test_stale_pre_rename_extension_is_reconciled_preserving_unrelated_settings_for_main(self):
        with Home() as home:
            phones = [{'id': 'phone', 'address': '100.64.0.52', 'port': 5900, 'password_id': 'p1'}]
            main_doc = {'schema': 1, 'extension': B.LEGACY_EXTENSION,
                        'native_host': 'com.example.ce_browser', 'phones': phones}
            self.settings(main_doc)
            self.assertEqual(B.reconcile_settings(), [str(L.SETTINGS)])
            self.assertEqual(B.reconcile_settings(), [], 'reconciliation is idempotent')
            self.assertEqual(json.loads(L.SETTINGS.read_text()),
                             dict(main_doc, extension=B.SHIPPED_SETTINGS['extension']))
            self.assertEqual(os.stat(L.SETTINGS).st_mode & 0o777, 0o644)

    def test_stale_pre_rename_extension_reconcile_preserves_restrictive_permissions_for_main(self):
        with Home() as home:
            main_doc = {'schema': 1, 'extension': B.LEGACY_EXTENSION, 'native_host': 'com.example.ce_browser'}
            L.SETTINGS.write_text(json.dumps(main_doc))
            os.chmod(L.SETTINGS, 0o600)
            self.assertEqual(B.reconcile_settings(), [str(L.SETTINGS)])
            self.assertEqual(B.reconcile_settings(), [], 'reconciliation is idempotent')
            self.assertEqual(json.loads(L.SETTINGS.read_text()),
                             dict(main_doc, extension=B.SHIPPED_SETTINGS['extension']))
            self.assertEqual(os.stat(L.SETTINGS).st_mode & 0o777, 0o600)

    def test_reconcile_settings_skips_absent_default_and_non_legacy_paths_and_keeps_validation(self):
        with Home() as home:
            self.assertEqual(B.reconcile_settings(), [])
            self.assertFalse(L.SETTINGS.exists())
            for doc in (L.DEFAULT_SETTINGS,
                        dict(L.DEFAULT_SETTINGS, extension='/opt/my-extension'),
                        dict(L.DEFAULT_SETTINGS, extension=B.LEGACY_EXTENSION + '-custom')):
                self.settings(doc)
                self.assertFalse(B.write_settings(create=False))
                self.assertEqual(json.loads(L.SETTINGS.read_text()), doc)
            L.SETTINGS.unlink()
            target = home.root / 'etc/real.json'
            target.write_text(json.dumps(dict(L.DEFAULT_SETTINGS, extension=B.LEGACY_EXTENSION)))
            os.chmod(target, 0o644)
            L.SETTINGS.symlink_to(target)
            with self.assertRaises(ValueError):
                B.reconcile_settings()
            L.SETTINGS.unlink()
            L.SETTINGS.write_text('{not json')
            os.chmod(L.SETTINGS, 0o644)
            with self.assertRaises(ValueError):
                B.reconcile_settings()


class PreservationStatusTests(unittest.TestCase):
    def model(self, preservation=None):
        with patch.object(B, 'unit_facts', return_value=UNITS), \
                patch.object(B, 'package_versions', return_value={'chromium': '154.0.8037.97-1'}), \
                patch.object(B, 'group_members', return_value=[]), \
                patch.object(B, 'keystore_check', return_value=('unlocked', 'login')), \
                patch.object(B, 'du_bytes', return_value=1024), \
                patch.object(B, 'slice_facts', return_value={'MemoryCurrent': '1048576', 'MemoryMax': '7516192768'}):
            if preservation is None:
                return B.status_model()
            with patch.object(ce_browser_preserve, 'preservation_status', return_value=preservation):
                return B.status_model()

    def test_without_root_the_backup_record_is_not_inspectable_and_no_copy_is_reported(self):
        with Home():
            m = self.model()
            self.assertEqual(m['preservation']['upgrade_rollback'], None)
            self.assertEqual(m['preservation']['last_backup'], 'not-inspectable')
            self.assertIn('Rollback copy        none', B.render_status(m))
            self.assertIn('run with sudo to see it', B.render_status(m))
            rows = {r['check']: r['level'] for r in B.doctor_rows(m)}
            self.assertEqual((rows['browser-rollback-copy'], rows['browser-backup']), ('INFO', 'NOT_TESTED'))

    def test_main_status_heading_says_ce_dev_browser(self):
        """#183: the main status heading is display text; the CE BROWSER context label stays in ce_context."""
        with Home():
            self.assertEqual(B.render_status(self.model()).splitlines()[0], 'OM Browser')

    def test_a_copy_and_a_published_backup_are_shown(self):
        copy = {'path': '/x/rollback/153.0.1.1-20261014T120000Z', 'from_version': '153.0.1.1',
                'to_version': '154.0.8037.97', 'created_at': '2026-10-14T12:00:00Z', 'files': 9, 'bytes': 3 << 20,
                'note': 'a local copy on the same disk, kept until the next version change: not a backup'}
        last = {'result': 'published', 'path': 'ce-browser/payload/20261014T130000Z.tar.zst.age', 'bytes': 5 << 20,
                'sha256': 'a' * 64, 'created_at': '2026-10-14T13:00:00Z', 'at': '2026-10-14T13:02:00Z'}
        with Home():
            m = self.model({'upgrade_rollback': copy, 'restore_rollbacks': ['/x/restore-rollback/20261014T140000Z'],
                            'last_backup': last, 'transport_key': 'none'})
            text = B.render_status(m)
            self.assertIn('153.0.1.1 → 154.0.8037.97', text)
            self.assertIn('(local, not a backup)', text)
            self.assertIn('published 2026-10-14T13:02:00Z, 5.0 MiB, ce-browser/payload/20261014T130000Z.tar.zst.age', text)
            self.assertIn('Before restores      /x/restore-rollback/20261014T140000Z', text)
            self.assertFalse([a for a in m['attention'] if 'backup' in a or 'rollback' in a],
                             'preservation facts are information, not attention')

    def test_a_failing_preservation_reader_never_breaks_status(self):
        with Home():
            with patch.object(ce_browser_preserve, 'preservation_status', side_effect=OSError('boom')):
                m = self.model()
            self.assertEqual(m['preservation'], {'error': 'OSError: boom'})
            self.assertIn('OSError: boom', B.render_status(m))

    def test_interrupted_rollback_leftovers_are_named_in_status(self):
        """#397 c2: a leftover of an interrupted upgrade rollback copy is named in `omctl host browser status`."""
        import time
        with Home():
            leftover = L.rollback_root() / '.partial-153.0.9999.1-20261014T000000Z'
            (leftover / 'profile').mkdir(parents=True)
            incomplete = L.rollback_root() / '153.0.9999.1-20261014T000001Z'
            (incomplete / 'profile').mkdir(parents=True)
            (L.rollback_root() / '.partial-unrelated').mkdir()
            (L.rollback_root() / 'notes').mkdir()
            now = time.time()
            for name, fv, tv, size, created in (
                ('152.0.1.1-20261013T000000Z', '152.0.1.1', '153.0.9999.1', 2 << 20, now - 3 * 86400 - 60),
                ('153.0.9999.1-20261014T000000Z', '153.0.9999.1', '154.0.8037.97', 3 << 20, now - 3600),
            ):
                folder = L.rollback_root() / name
                (folder / 'profile').mkdir(parents=True)
                (folder / L.ROLLBACK_RECORD).write_text(json.dumps({
                    'schema': 1, 'kind': 'ce-browser-rollback', 'from_version': fv, 'to_version': tv,
                    'created_at': '2026-10-14T00:00:00Z', 'created': created, 'files': 5, 'bytes': size,
                    'roots': ['profile'],
                }))
            m = self.model()
            text = B.render_status(m)
            self.assertEqual(m['preservation'].get('rollback_leftovers'), [str(leftover), str(incomplete)])
            self.assertEqual(m['preservation']['upgrade_rollback']['count'], 2)
            self.assertEqual(m['preservation']['upgrade_rollback']['total_bytes'], 5 << 20)
            self.assertGreaterEqual(m['preservation']['upgrade_rollback']['oldest_age_seconds'], 3 * 86400)
            self.assertEqual(len(m['preservation']['upgrade_rollback'].get('unchecked', [])), 2)
            self.assertEqual(m['preservation']['upgrade_rollback'].get('unchecked_note'), 'not checked against its folders')
            self.assertIn('2 copies (5.0 MiB total, oldest 3d), 2 not checked against its folders', text)
            self.assertIn(str(leftover), text)
            self.assertIn(str(incomplete), text)
            self.assertNotIn('.partial-unrelated', text)
            self.assertTrue(leftover.is_dir(), 'status must never delete a leftover')
            self.assertTrue(incomplete.is_dir(), 'status must never delete an unfinished final-named folder')


class InstallTests(unittest.TestCase):
    def test_a_release_changing_the_mcp_adapter_asks_for_a_hermes_restart(self):
        self.assertIn('bin/ce-browser-mcp', ce_install.HERMES_AFFECTING)


if __name__ == '__main__':
    unittest.main()
