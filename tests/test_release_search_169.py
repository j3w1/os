"""os#169, finding a release: one small look per round, and nothing at all while installs are off.

GitHub and the installed release are supplied. Nothing here uses the network."""
import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

import support  # noqa: F401  (the suite's guard comes before any kit module)
import om_admin_store
import om_kit
import om_monitor
import test_monitor


def release(number):
    return dict(tag=f'v0.6.{number}', version=f'0.6.{number}', commit=f'{number:040x}',
                archive_name=f'os-0.6.{number}.tar.gz', archive_sha256=f'{number:064x}')


class InstallsSwitchTests(unittest.TestCase):
    def test_only_a_valid_on_switch_in_normal_mode_allows_a_lookup(self):
        on = {'mode': 'normal', 'installs': {'state': 'on'}}
        self.assertTrue(om_admin_store.installs_on(on))
        for value in (None, 'on', True, [], {}, {'state': 'off'}, {'state': True}, {'state': 'On'},
                      {'state': 'on', 'off': True}, {'state': 'on', 'since': []}, {'state': 'on', 'since': True},
                      {'state': 'on', 'by': {}}, {'state': 'on', 'since': None}, {'state': 'on', 'since': -1},
                      {'state': 'on', 'since': float('nan')}, {'state': 'on', 'since': float('inf')}):
            with self.subTest(value=value):
                self.assertFalse(om_admin_store.installs_on(dict(on, installs=value)))
        for mode in ('stopped', None, True, 'Normal', [], {}):
            with self.subTest(mode=mode):
                self.assertFalse(om_admin_store.installs_on(dict(on, mode=mode)))


class SweepOfferTests(test_monitor.MonitorCase):
    def setUp(self):
        super().setUp()
        self.store.update_state(lambda state: state.update(installs={'state': 'on'}))
        self.installed = {'state': 'ok', 'version': '0.6.10'}
        self.releases = [self.published(11)]
        self.requests = []
        self.before_reply = None
        self.enterContext(patch.object(om_kit, 'installed_release', side_effect=lambda: self.installed))
        self.enterContext(patch.object(om_kit, '_run_bytes', side_effect=self.github))

    @staticmethod
    def published(number):
        row = release(number)
        return {'draft': False, 'tag_name': row['tag'],
                'assets': [{'name': row['archive_name'], 'state': 'uploaded',
                            'digest': 'sha256:' + row['archive_sha256']}]}

    def github(self, argv, data, timeout):
        self.assertEqual(timeout, 10)
        path = argv[-1].split('/repos/j3w1/os/', 1)[1]
        self.requests.append(path)
        if self.before_reply:
            self.before_reply()
        if path.startswith('releases?'):
            payload = self.releases
        else:
            self.assertTrue(path.startswith('git/ref/tags/'), path)
            number = int(path.rsplit('.', 1)[1])
            payload = {'ref': f'refs/tags/v0.6.{number}', 'object': {'type': 'commit', 'sha': f'{number:040x}'}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b'')

    def offer_log(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.sweep()
        return [line for line in stderr.getvalue().splitlines() if 'release search:' in line]

    def test_newer_same_and_older_published_releases(self):
        self.assertEqual(self.offer_log(), ['om-monitor: release search: found v0.6.11'])
        for number in (10, 9):
            with self.subTest(number=number):
                self.releases = [self.published(number)]
                self.assertEqual(self.offer_log(), [])

    def test_unfinished_newest_release_does_not_fall_back(self):
        self.releases = [self.published(11), dict(self.published(12), assets=[])]
        lines = self.offer_log()
        self.assertEqual(len(lines), 1)
        self.assertIn('no offer', lines[0])
        self.assertIn('0.6.12', lines[0])
        self.assertEqual(self.requests, ['releases?per_page=100&page=1'])

    def test_outage_clears_the_offer_and_the_next_sweep_looks_again(self):
        self.assertIn('found v0.6.11', '\n'.join(self.offer_log()))
        before = self.state()['counters']['sweeps']

        def offline():
            raise subprocess.TimeoutExpired('curl', 10)

        self.before_reply = offline
        lines = self.offer_log()
        self.assertEqual(len(lines), 1)
        self.assertIn('no offer', lines[0])
        self.assertIn('GitHub', lines[0])
        self.assertEqual(self.state()['counters']['sweeps'], before + 1)
        self.before_reply = None
        self.assertEqual(self.offer_log(), ['om-monitor: release search: found v0.6.11'])
        self.assertFalse((self.tmp / 'monitor/found-release.json').exists())

    def test_stop_during_collection_prevents_a_lookup(self):
        collect = self.monitor.collect

        def stop_then_collect(state):
            self.store.set_mode('stopped', by='test')
            return collect(state)

        with patch.object(self.monitor, 'collect', side_effect=stop_then_collect):
            self.assertEqual(self.offer_log(), [])
        self.assertEqual(self.requests, [])

    def test_stop_during_the_lookup_discards_the_offer(self):
        self.before_reply = lambda: self.store.set_mode('stopped', by='test', skip_unchanged=True)
        self.assertEqual(self.offer_log(), [])
        self.assertIn('releases?per_page=100&page=1', self.requests)
        self.assertEqual(self.store.state()['mode'], 'stopped')

    def test_off_foreign_or_damaged_store_prevents_a_lookup(self):
        self.store.update_state(lambda state: state.update(installs={'state': 'off'}))
        self.assertEqual(self.offer_log(), [])
        self.store.update_state(lambda state: state.update(installs={'state': 'on'}))
        self.store.anchor.write_text('0' * 32 + '\n')
        self.assertEqual(self.offer_log(), [])
        self.store.meta_path.write_text('[]')
        self.assertEqual(self.offer_log(), [])
        self.assertEqual(self.requests, [])

    def test_unknown_installed_version_prevents_a_lookup(self):
        self.installed = {'state': 'malformed', 'version': None}
        lines = self.offer_log()
        self.assertEqual(len(lines), 1)
        self.assertIn('installed release', lines[0])
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
