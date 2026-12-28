"""os#169, finding a release: one small look per round, and nothing at all while installs are off.

GitHub, the installed release and the clock are supplied. Nothing here uses the network."""
import json
import subprocess
import unittest
from unittest.mock import patch

import support  # noqa: F401  (the suite's guard comes before any kit module)
import om_kit
import om_monitor


def release(number):
    return dict(tag=f'v0.6.{number}', version=f'0.6.{number}', commit=f'{number:040x}',
                archive_name=f'os-0.6.{number}.tar.gz', archive_sha256=f'{number:064x}')


class TagLookupTests(unittest.TestCase):
    def tags(self, out, code=0):
        return om_kit.release_tags(run=lambda argv, data, timeout: subprocess.CompletedProcess(argv, code, out.encode(), b''),
                                   as_root=False)

    def test_only_numbered_release_tags_count_and_the_newest_comes_first(self):
        rows = ('refs/tags/v0.6.99', 'refs/tags/v0.6.100', 'refs/tags/v0.6.100^{}', 'refs/tags/v0.6.101-rc1',
                'refs/tags/v0.6.0101', 'refs/tags/v0.6.x')
        self.assertEqual(self.tags(''.join('a' * 40 + '\t' + ref + '\n' for ref in rows)), ['v0.6.100', 'v0.6.99'])

    def test_an_unusable_answer_is_an_error_never_no_release(self):
        for out, code in (('', 0), ('', 2), ('a' * 40 + '\trefs/tags/v0.6.1\n', 128), ('nonsense\n', 0),
                          ('HEAD\trefs/tags/v0.6.1\n', 0)):
            with self.subTest(out=out, code=code), self.assertRaises(ValueError):
                self.tags(out, code)

    def test_the_lookup_is_as_confined_as_the_one_for_main(self):
        main, tags = om_kit.github_argv(True), om_kit.github_argv(True, om_kit.RELEASE_TAGS)
        self.assertEqual(main[:-1], tags[:-1])
        self.assertEqual((main[-1], tags[-1]), ('refs/heads/main', 'refs/tags/v0.6.*'))


class ReleaseSearchTests(unittest.TestCase):
    def setUp(self):
        self.installed = dict(state='ok', version='0.6.10')
        self.tags = self.enterContext(patch.object(om_kit, 'release_tags', return_value=['v0.6.10', 'v0.6.9']))
        self.select = self.enterContext(patch.object(om_kit, '_select_github_release', side_effect=self.published))
        self.enterContext(patch.object(om_kit, 'installed_release', side_effect=lambda: dict(self.installed)))
        self.catalog = self.enterContext(patch.object(om_kit, 'release_catalog', side_effect=AssertionError('all pages')))
        self.missing = set()

    def published(self, tag):
        if tag in self.missing:
            raise ValueError('GitHub release lookup failed (exit 22). Nothing installed.')
        return release(int(tag.rsplit('.', 1)[1]))

    def look(self, seen=None, now=1000):
        # Watch keeps the answer in its JSON state file.
        return json.loads(json.dumps(om_kit.find_release(seen, now)))

    def test_nothing_newer_costs_one_look_and_offers_nothing(self):
        for tags in (['v0.6.10'], ['v0.6.9']):
            self.tags.return_value = tags
            self.assertIsNone(self.look()['release'])
        self.select.assert_not_called()

    def test_a_newer_release_is_offered_and_read_only_once(self):
        self.tags.return_value = ['v0.6.12', 'v0.6.11', 'v0.6.10']
        seen = self.look()
        self.assertEqual(seen['release'], release(12))
        self.assertEqual(self.look(seen, 1300)['release'], release(12))
        self.select.assert_called_once_with('v0.6.12')
        self.catalog.assert_not_called()

    def test_a_tag_before_its_release_keeps_the_finished_one_on_offer(self):
        self.missing.add('v0.6.12')
        self.tags.return_value = ['v0.6.12', 'v0.6.11', 'v0.6.10']
        seen = self.look()
        self.assertEqual(seen['release'], release(11))
        self.assertIn('v0.6.12', seen['error'])
        self.missing.clear()
        seen = self.look(seen, seen['next_look'])
        self.assertEqual(seen['release'], release(12))
        self.assertEqual((seen['failures'], seen['error'], seen['failing_since']), (0, None, None))

    def test_a_long_row_of_unfinished_tags_is_not_read_to_the_end(self):
        self.tags.return_value = [f'v0.6.{n}' for n in range(40, 9, -1)]
        self.missing.update(self.tags.return_value)
        self.assertIsNone(self.look()['release'])
        self.assertLessEqual(self.select.call_count, 3)

    def test_errors_wait_longer_each_time_and_never_more_than_an_hour(self):
        self.tags.side_effect = ValueError('GitHub gave no usable answer (exit 128)')
        seen, now, waits = None, 1000, []
        for _ in range(8):
            seen = self.look(seen, now)
            waits.append(seen['next_look'] - now)
            now = seen['next_look']
        self.assertEqual(waits[0], 0)
        self.assertEqual(waits, sorted(waits))
        self.assertEqual(waits[-1], 3600)
        self.assertEqual((seen['failing_since'], seen['failures']), (1000, 8))
        calls = self.tags.call_count
        self.assertEqual(self.look(seen, now - 1), seen)
        self.assertEqual(self.tags.call_count, calls)

    def test_an_error_keeps_what_was_found_until_it_is_installed(self):
        self.tags.return_value = ['v0.6.11']
        seen = self.look()
        self.tags.side_effect = ValueError('offline')
        seen = self.look(seen, 1300)
        self.assertEqual(seen['release'], release(11))
        self.installed['version'] = '0.6.11'
        self.assertIsNone(self.look(seen, 1301)['release'])

    def test_a_clock_set_back_or_a_damaged_note_never_stops_the_search(self):
        self.tags.return_value = ['v0.6.11']
        late = dict(release=None, error='x', failures=3, failing_since=9000, next_look=99000)
        damaged = ('text', [], {'next_look': 'soon'}, {'release': 'v9'}, {'release': {'version': 7}}, {'failures': -1},
                   {'failures': True}, {'next_look': float('inf')})
        for seen in (late, *damaged):
            with self.subTest(seen=seen):
                self.assertEqual(om_kit.find_release(seen, 1000)['release'], release(11))

    def test_an_unknown_installed_version_offers_nothing(self):
        self.tags.return_value = ['v0.6.11']
        for installed in (dict(state='malformed', version=None), dict(state='ok', version='unknown')):
            self.installed = installed
            seen = self.look()
            self.assertIsNone(seen['release'])
            self.assertIn('installed', seen['error'])
        self.tags.assert_not_called()


class WatchTests(unittest.TestCase):
    def test_watch_looks_only_while_installs_are_on(self):
        for value in (None, 'on', True, [], {}, {'state': 'off'}, {'state': True}, {'state': 'On'}):
            state = {'found_release': {'release': release(9)}}
            with self.subTest(value=value), patch.object(om_kit, 'find_release') as find:
                om_monitor.watch_new_release({'installs': value}, state, 5)
                find.assert_not_called()
                self.assertNotIn('found_release', state)
        state = {}
        with patch.object(om_kit, 'find_release', return_value={'release': None}) as find:
            om_monitor.watch_new_release({}, state, 5)
            find.assert_not_called()
            om_monitor.watch_new_release({'installs': {'state': 'on'}}, state, 5)
            find.assert_called_once_with(None, 5)
        self.assertEqual(state, {'found_release': {'release': None}})

    def test_a_failure_of_the_search_never_stops_the_round(self):
        state = {'found_release': {'release': None}}
        with patch.object(om_kit, 'find_release', side_effect=RuntimeError('unexpected')):
            om_monitor.watch_new_release({'installs': {'state': 'on'}}, state, 5)
        self.assertEqual(state, {'found_release': {'release': None}})

    def test_the_round_itself_makes_the_look(self):
        source = (support.ROOT / 'kit/lib/om_monitor.py').read_text()
        body = source[source.index('    def sweep(self) -> dict:'):source.index('\ndef main(')]
        self.assertEqual(body.count('watch_new_release(admin_state, state, now)'), 1)


if __name__ == '__main__':
    unittest.main()
