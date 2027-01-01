"""OS version ordering across the 5.0.x to 0.x transition."""
import support
import unittest

import om_retention
from om_core import os_version_key
from om_work import board
import test_retention


class VersionOrderTests(unittest.TestCase):
    def test_only_5_0_precedes_the_new_series(self):
        self.assertEqual(os_version_key('v5.0.630'), (0, 5, 0, 630))
        self.assertEqual(os_version_key('0.6.630'), (1, 0, 6, 630))
        self.assertEqual(os_version_key('v0.6.630'), os_version_key('0.6.630'))
        for newer, older in [('0.6.630', '5.0.630'), ('0.0.0', '5.0.9999'),
                             ('0.6.631', '0.6.630'), ('1.0.0', '0.9.9'),
                             ('5.1.0', '4.9.9'), ('v5.0.10', 'v5.0.9')]:
            with self.subTest(newer=newer, older=older):
                self.assertGreater(os_version_key(newer), os_version_key(older))

    def test_invalid_versions(self):
        for value in (None, '', 'v', '1.2', '1.2.3.4', '-1.2.3', '1.2.3-rc1',
                      'vv1.2.3', '1.2.3\n', '10000.1.2', '1.10000.2', '1.2.10000'):
            with self.subTest(value=value):
                self.assertEqual(os_version_key(value), ())

    def test_step_prerequisites_and_display(self):
        self.assertGreater(board._step_version('0.6.630'), board._step_version('5.0.630'))
        step = {'status': 'open', 'note': 'Only after OS 5.0.630'}
        self.assertEqual(board.step_blocker(step, '0.6.630'), '')
        step['why'] = 'Only after OS 0.6.630'
        self.assertEqual(board.step_blocker(step, '5.0.630'), 'Waiting for OS 0.6.630 on dev')

    def test_retention_keeps_the_latest_older_release(self):
        fixture = test_retention.RetentionFixtures()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.current = 'v0.6.630'
        fixture.journal['selected']['version'] = fixture.current
        fixture.journal['acceptance']['runtime']['version'] = fixture.current
        prior = fixture.release('v0.6.629')
        old = fixture.release('v0.6.628')
        newer = fixture.release('v5.0.630')
        unknown = fixture.release('v5.0.10000')
        rows = {row['path']: row for row in om_retention._orca_rows()}
        self.assertEqual(rows[str(prior)]['order'], (0, 6, 629))
        self.assertNotIn('order', rows[str(newer)])
        self.assertTrue(rows[str(newer)]['reason'])
        self.assertEqual(rows[str(prior)]['reason'], 'One older Orca version.')
        self.assertEqual(rows[str(old)]['reason'], '')
        self.assertNotIn('order', rows[str(unknown)])


if __name__ == '__main__':
    unittest.main()
