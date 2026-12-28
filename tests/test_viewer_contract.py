"""The private viewer's name (PES #147): the settings key `names` and the certificate store (om_browser_certs), mocked.

What must hold: a settings file without `names` (every file written before #147) stays valid; `names` holds at most the
one private name om_core names, and each name is its own origin on the origin's port; certificates are installed in
root-only versions behind an atomically switched `current` link, the replaced version is kept, older ones go, and
current() refuses anything install() would not have written.
"""
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
import om_browser_certs as certs
import om_core
import om_browser_instances as instances
from om_browser_ui import settings as ui_settings

ORIGIN = f'https://{om_core.DEV_HOST}.tail0000.ts.net'
VIEWER = om_core._DEPLOY['web_address']


def settings_doc(**changes):
    doc = {'schema_version': 1, 'owner_login': 'owner@example.com', 'origin': ORIGIN, 'port': 443,
           'frame_ancestors': [], 'self_addresses': ['100.64.0.10', '127.0.0.1', '::1'],
           'refused_peers': {name: ['100.64.0.16'] for name in ui_settings.KIT_PEERS}}
    doc.update(changes)
    return doc


class NamesSettingsTests(unittest.TestCase):
    def test_retired_names_are_not_viewer_settings_or_certificate_slots(self):
        for retired in (f'browser.{om_core.PREVIEW_DOMAIN}',):
            with self.subTest(retired=retired):
                with self.assertRaises(ui_settings.Invalid):
                    ui_settings.checked(settings_doc(names=[retired]))
                with self.assertRaises(ValueError):
                    certs.name_label(retired)
                with self.assertRaisesRegex(ValueError, 'reserved'):
                    om_core.preview_hostname(retired)
        for label in ('name', 'retired', 'tailnet'):
            with self.subTest(label=label), self.assertRaises(ValueError):
                certs.label_dir(label)

    def test_the_uis_copy_of_the_private_name_is_om_cores(self):
        self.assertEqual(ui_settings.PRIVATE_NAMES[:1], (om_core.VIEWER_NAME,))
        self.assertEqual(ui_settings.PRIVATE_NAMES, om_core.VIEWER_NAMES)
        self.assertEqual(om_core.VIEWER_NAME, VIEWER)
        self.assertEqual(om_core.VIEWER_NAMES, (VIEWER,))

    def test_private_name_cannot_select_another_port_or_arbitrary_origin(self):
        source = settings_doc(origin=ORIGIN + ':8443', port=8443, names=[om_core.VIEWER_NAME])
        with self.assertRaises(ui_settings.Invalid):
            ui_settings.checked(source, instances.MAIN)
        for instance in (instances.MAIN,):
            doc = settings_doc(names=[om_core.VIEWER_NAME])
            with self.subTest(instance=instance.name), self.assertRaises(ui_settings.Invalid):
                ui_settings.checked(dict(doc, origin='https://' + instance.private_name), instance)

    def test_active_private_name_is_reserved_from_previews(self):
        for name in om_core.VIEWER_NAMES:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'reserved'):
                om_core.preview_hostname(name)
        fixture = f'fixture.{om_core.PREVIEW_DOMAIN}'
        self.assertEqual(om_core.preview_hostname(fixture), fixture)

    def test_a_file_without_names_stays_valid_and_serves_only_its_origin(self):
        doc = ui_settings.checked(settings_doc())
        self.assertNotIn('names', doc)
        self.assertEqual(ui_settings.names(doc), [])
        self.assertEqual(ui_settings.origins(doc), [ORIGIN])

    def test_the_private_name_is_its_own_origin_on_the_origins_port(self):
        doc = ui_settings.checked(settings_doc(names=[om_core.VIEWER_NAME]))
        self.assertEqual(ui_settings.origins(doc), [f'https://{VIEWER}'])
        moved = ui_settings.checked(settings_doc(origin=ORIGIN + ':8443', port=8443, names=[om_core.VIEWER_NAME]))
        self.assertEqual(ui_settings.origins(moved), [f'https://{VIEWER}:8443'])
        self.assertEqual(ui_settings.origins(ui_settings.checked(settings_doc(names=[]))), [ORIGIN])
        self.assertEqual(ui_settings.origins(ui_settings.checked(settings_doc(origin=None))), [])

    def test_names_refuses_anything_but_the_one_private_name(self):
        for bad in ([f'example.{om_core.PREVIEW_DOMAIN}'], [om_core.VIEWER_NAME, om_core.VIEWER_NAME], om_core.VIEWER_NAME,
                    [om_core.VIEWER_NAME.upper()], [None], [f'{om_core.DEV_HOST}.tail0000.ts.net']):
            with self.subTest(bad=bad), self.assertRaises(ui_settings.Invalid):
                ui_settings.checked(settings_doc(names=bad))
        with self.assertRaises(ui_settings.Invalid):
            ui_settings.checked(dict(settings_doc(), other=1))

    def test_render_keeps_names(self):
        doc = settings_doc(names=[om_core.VIEWER_NAME])
        self.assertIn('"names"', ui_settings.render(doc))


@unittest.skipIf(shutil.which('openssl') is None, 'openssl is not installed')
class CertificateStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.root = self.dir / 'store'
        patcher = patch.object(certs, 'OWNER_UID', os.getuid())
        patcher.start()
        self.addCleanup(patcher.stop)

    def throwaway(self, name, days=90):
        """A self-signed certificate and its key, made now and never committed."""
        key, crt = self.dir / (name + '.key'), self.dir / (name + '.crt')
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes',
                        '-keyout', str(key), '-out', str(crt), '-days', str(days), '-subj', '/',
                        '-addext', 'subjectAltName=DNS:' + name], check=True, capture_output=True)
        return crt.read_text(), key.read_text()

    def mode(self, path):
        return stat.S_IMODE(os.lstat(path).st_mode)

    def test_install_writes_a_root_only_version_and_current_names_it(self):
        chain, key = self.throwaway(om_core.VIEWER_NAME)
        version = certs.install('dev', chain, key, root=self.root)
        self.assertEqual(self.mode(self.root), 0o700)
        self.assertEqual(self.mode(self.root / 'dev'), 0o700)
        self.assertEqual(self.mode(version), 0o700)
        self.assertEqual(self.mode(version / certs.KEY), 0o600)
        self.assertEqual(self.mode(version / certs.CHAIN), 0o600)
        got = certs.current('dev', root=self.root)
        self.assertEqual(got['chain'], version / certs.CHAIN)
        self.assertEqual(got['key'].read_text(), key)
        self.assertEqual(got['version'], version.name)
        with self.assertRaises(ValueError):
            certs.current('tailnet', root=self.root)

    def test_a_new_install_keeps_the_replaced_version_and_removes_older_ones(self):
        first = certs.install('dev', *self.throwaway('a.example'), root=self.root)
        second = certs.install('dev', *self.throwaway('b.example'), root=self.root)
        self.assertTrue(first.is_dir())
        third = certs.install('dev', *self.throwaway('c.example'), root=self.root)
        self.assertFalse(first.exists())
        self.assertTrue(second.is_dir())
        self.assertEqual(certs.current('dev', root=self.root)['version'], third.name)
        again = certs.install('dev', (third / certs.CHAIN).read_text(), (third / certs.KEY).read_text(),
                              root=self.root)
        self.assertEqual(again, third)
        self.assertTrue(second.is_dir(), 'installing the current version again keeps the one before it')

    def test_install_refuses_what_is_not_a_chain_and_a_key(self):
        chain, key = self.throwaway('a.example')
        for c, k in ((key, key), (chain, chain), ('', key)):
            with self.subTest(), self.assertRaises(ValueError):
                certs.install('dev', c, k, root=self.root)
        with self.assertRaises(ValueError):
            certs.install('other', chain, key, root=self.root)

    def test_current_refuses_anything_install_would_not_have_written(self):
        version = certs.install('dev', *self.throwaway('a.example'), root=self.root)
        link = self.root / 'dev' / certs.CURRENT
        os.chmod(version / certs.KEY, 0o644)
        self.assertIsNone(certs.current('dev', root=self.root))
        os.chmod(version / certs.KEY, 0o600)
        self.assertIsNotNone(certs.current('dev', root=self.root))
        link.unlink()
        link.symlink_to('../tailnet')
        self.assertIsNone(certs.current('dev', root=self.root))
        link.unlink()
        self.assertIsNone(certs.current('dev', root=self.root))

    def test_install_refuses_a_store_that_is_a_link(self):
        (self.dir / 'elsewhere').mkdir()
        self.root.symlink_to(self.dir / 'elsewhere')
        with self.assertRaises(ValueError):
            certs.install('dev', *self.throwaway('a.example'), root=self.root)

    def test_describe_reads_names_and_dates(self):
        chain, key = self.throwaway(om_core.VIEWER_NAME, days=90)
        path = self.dir / 'chain.pem'
        path.write_text(chain)
        info = certs.describe(path)
        self.assertEqual(info['names'], [om_core.VIEWER_NAME])
        self.assertIn(info['days_left'], (88, 89, 90))
        self.assertEqual(info['lifetime_days'], 90)
        path.write_text('not a certificate')
        self.assertIsNone(certs.describe(path))

    def test_status_never_calls_a_multi_name_or_non_dns_certificate_valid(self):
        import om_browser_viewer as viewer
        for san in (om_core.VIEWER_NAME + ',DNS:second.invalid',
                    om_core.VIEWER_NAME + ',IP:100.64.0.10'):
            chain, _ = self.throwaway(san)
            path = self.dir / 'multi.pem'
            path.write_text(chain)
            self.assertEqual(viewer.certificate_state(path, om_core.VIEWER_NAME)['state'], 'invalid')

    def test_retired_slot_cannot_replace_or_expose_the_shared_pair(self):
        chain, key = self.throwaway(om_core.VIEWER_NAME)
        current = certs.install('dev', chain, key, root=self.root)
        with self.assertRaises(ValueError):
            certs.install('retired', chain, key, root=self.root)
        self.assertEqual(certs.current('dev', root=self.root)['version'], current.name)
        self.assertEqual((current / certs.CHAIN).read_text(), chain)
        self.assertEqual((current / certs.KEY).read_text(), key)
        for name in ('public.example', '../dev', f'{VIEWER}/../../dev'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                certs.name_label(name)
        for path in (self.root, self.root / 'dev', current):
            path.chmod(0o755)
            self.assertIsNone(certs.current('dev', root=self.root))
            path.chmod(0o700)
        self.assertIsNotNone(certs.current('dev', root=self.root))


if __name__ == '__main__':
    unittest.main()
