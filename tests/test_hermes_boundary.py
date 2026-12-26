"""Ordinary startup certification is locked, idempotent and never restarts the gateway."""
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support
import ce_core
import ce_hermes
import ce_hermes_paths as hp


class BoundaryRenewalTests(unittest.TestCase):
    def test_current_certificate_is_reused_only_under_the_probe_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            record = pathlib.Path(temporary) / 'boundary.json'
            record.write_text(json.dumps({'passed': True}))
            with patch.object(hp, 'BOUNDARY', record), patch.object(ce_core, 'lock') as lock, \
                    patch.object(ce_hermes, 'boundary_state', return_value=('PASS', 'current')), \
                    patch.object(ce_hermes, 'probe') as probe:
                self.assertTrue(ce_hermes.renew_boundary()['passed'])
            lock.assert_called_once_with('/run/ce-hermes-boundary-probe.lock', timeout=180)
            probe.assert_not_called()

    def test_new_boot_failed_probe_and_explicit_retry_run_the_unchanged_checks(self):
        for status, force in (('NOT_TESTED', False), ('FAIL', False), ('PASS', True)):
            with self.subTest(status=status), patch.object(ce_core, 'lock'), \
                    patch.object(ce_hermes, 'boundary_state', return_value=(status, 'x')), \
                    patch.object(ce_hermes, 'probe', return_value={'passed': False}) as probe:
                self.assertFalse(ce_hermes.renew_boundary(force=force)['passed'])
                probe.assert_called_once_with()

    def test_gateway_wants_separate_root_certification_after_it_starts(self):
        templates = support.ROOT / 'kit/templates'
        gateway = (templates / 'ce-hermes.service').read_text()
        boundary = (templates / 'ce-hermes-boundary.service').read_text()
        self.assertIn('ce-hermes-boundary.service', gateway)
        self.assertIn('After=ce-hermes.service ce-hermes-broker.socket', boundary)
        self.assertNotIn('User=ce-hermes', boundary)
        self.assertIn('/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-hermes-boundary', boundary)


if __name__ == '__main__':
    unittest.main()
