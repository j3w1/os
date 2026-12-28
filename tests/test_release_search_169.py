"""os#169, finding a release: one small look per round, and nothing at all while installs are off.

GitHub, the installed release and the clock are supplied. Nothing here uses the network."""
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (the suite's guard comes before any kit module)
import om_kit
import om_monitor


def release(number):
    return dict(tag=f'v0.6.{number}', version=f'0.6.{number}', commit=f'{number:040x}',
                archive_name=f'os-0.6.{number}.tar.gz', archive_sha256=f'{number:064x}')


def too_deep(*args, loads=json.loads, **more):
    """json.loads as it answers nesting beyond its limit, which depends on the machine."""
    if args[0] == b'too deep':
        raise RecursionError
    return loads(*args, **more)


class TagLookupTests(unittest.TestCase):
    def tags(self, out, code=0):
        return om_kit.release_tags(run=lambda argv, data, timeout: subprocess.CompletedProcess(argv, code, out.encode(), b''),
                                   as_root=False)

    def test_only_numbered_release_tags_count_and_the_newest_comes_first(self):
        rows = ('refs/tags/v0.6.99', 'refs/tags/v0.6.100', 'refs/tags/v0.6.100^{}', 'refs/tags/v0.6.101-rc1',
                'refs/tags/v0.6.0101', 'refs/tags/v0.6.x')
        found = self.tags(''.join(f'{n:040x}\t{ref}\n' for n, ref in enumerate(rows)))
        # The second line of an annotated tag names its commit.
        self.assertEqual(list(found.items()), [('v0.6.100', f'{2:040x}'), ('v0.6.99', f'{0:040x}')])

    def test_an_unusable_answer_is_an_error_never_no_release(self):
        for out, code in (('', 0), ('', 2), ('a' * 40 + '\trefs/tags/v0.6.1\n', 128), ('nonsense\n', 0),
                          ('HEAD\trefs/tags/v0.6.1\n', 0), ('a' * 40 + '\trefs/tags/v0.6.1\textra\n', 0),
                          ('a' * 40 + '\trefs/tags/v0.6.1 \n', 0), ('a' * 40 + ' refs/tags/v0.6.1\n', 0),
                          ('a' * 40 + '\trefs/heads/v0.6.1\n', 0), ('a' * 40 + '\trefs/tags/v0.6.1\nbroken\n', 0)):
            with self.subTest(out=out, code=code), self.assertRaises(ValueError):
                self.tags(out, code)

    def test_the_lookup_is_as_confined_as_the_one_for_main(self):
        main, tags = om_kit.github_argv(True), om_kit.github_argv(True, om_kit.RELEASE_TAGS)
        self.assertEqual(main[:-1], tags[:-1])
        self.assertEqual((main[-1], tags[-1]), ('refs/heads/main', 'refs/tags/v0.6.*'))


class ReleaseSearchTests(unittest.TestCase):
    """The real search against a GitHub that records every command it is asked."""

    def setUp(self):
        self.installed = dict(state='ok', version='0.6.10')
        self.numbers, self.missing, self.offline, self.asked = [10, 9], set(), False, []
        self.replies, self.rows = {}, ''
        self.enterContext(patch.object(om_kit, 'installed_release', side_effect=lambda: dict(self.installed)))
        self.enterContext(patch.object(om_kit, '_reader_root', return_value=False))
        self.enterContext(patch.object(om_kit, '_run_bytes', side_effect=self.github))

    def github(self, argv, data=b'', timeout=600):
        if 'ls-remote' in argv:
            self.assertEqual((argv, timeout), (om_kit.github_argv(False, om_kit.RELEASE_TAGS), 90))
            self.asked.append('tags')
            out = ''.join(f'{n:040x}\trefs/tags/v0.6.{n}\n' for n in self.numbers) + self.rows
            return subprocess.CompletedProcess(argv, 128 if self.offline else 0, out.encode(), b'')
        number = int(argv[-1].rpartition('.')[2])
        self.assertEqual(argv[-1], f'https://api.github.com/repos/{om_kit.RELEASE_REPO}/releases/tags/v0.6.{number}')
        self.assertEqual(timeout, 10)
        self.asked.append(number)
        if number in self.missing:
            return subprocess.CompletedProcess(argv, 22, b'', b'')
        reply = self.replies.get(number) or json.dumps(self.answer(number)).encode()
        return subprocess.CompletedProcess(argv, 0, reply, b'')

    @staticmethod
    def answer(number, asset=(), **changes):
        found = release(number)
        return dict(dict(draft=False, prerelease=True, tag_name=found['tag'], assets=[dict(
            dict(name=found['archive_name'], state='uploaded', digest='sha256:' + found['archive_sha256']), **dict(asset))]),
            **changes)

    def look(self, seen=None, now=1000):
        # Watch keeps the answer in its JSON state file.
        self.asked.clear()
        return json.loads(om_monitor.st.canonical(om_kit.find_release(seen, now)))

    def test_nothing_newer_costs_one_look_and_offers_nothing(self):
        for numbers in ([10], [9]):
            self.numbers = numbers
            self.assertIsNone(self.look()['release'])
            self.assertEqual(self.asked, ['tags'])

    def test_a_newer_release_is_offered_and_read_only_once(self):
        self.numbers = [10, 12, 11]
        seen = self.look()
        self.assertEqual((seen['release'], self.asked), (release(12), ['tags', 12]))
        self.assertEqual((self.look(seen, 1300)['release'], self.asked), (release(12), ['tags']))

    def test_a_tag_before_its_release_keeps_the_finished_one_on_offer(self):
        self.missing.add(12)
        self.numbers = [12, 11, 10]
        seen = self.look()
        self.assertEqual(seen['release'], release(11))
        self.assertIn('v0.6.12', seen['error'])
        self.missing.clear()
        seen = self.look(seen, seen['next_look'])
        self.assertEqual((seen['release'], self.asked), (release(12), ['tags', 12]))
        self.assertEqual((seen['failures'], seen['error'], seen['failing_since']), (0, None, None))

    def test_a_finished_release_below_many_unfinished_tags_is_found_in_the_end(self):
        self.numbers, self.missing = list(range(20, 9, -1)), set(range(12, 21))
        seen, now = None, 1000
        for _ in range(6):
            seen = self.look(seen, now)
            now = seen['next_look']
            self.assertLessEqual(len(self.asked), 4)
            self.assertEqual(self.asked[:2], ['tags', 20])          # the newest one is asked for every time
            if seen['release']:
                break
        self.assertEqual(seen['release'], release(11))
        self.missing.discard(15)                                    # finished later, and newer than the one on offer
        for _ in range(6):
            seen = self.look(seen, now)
            now = seen['next_look']
        self.assertEqual(seen['release'], release(15))

    def test_a_broken_answer_for_one_tag_hides_no_finished_release(self):
        self.numbers = [13, 12, 11, 10]
        broken = [json.dumps(self.answer(13, **changes)).encode() for changes in (
            dict(draft=True), dict(tag_name='v0.6.12'), dict(assets=[]), dict(asset={'state': 'new'}),
            dict(asset={'digest': 'sha256:x'}), dict(asset={'name': 'other'}))]
        for reply in (*broken, b'too deep', b'null', b'{'):
            with self.subTest(reply[:60]), patch.object(json, 'loads', too_deep):
                self.replies[13] = reply
                seen = self.look(dict(release=release(11)))
                self.assertEqual((seen['release'], self.asked), (release(12), ['tags', 13, 12]))
                self.assertIn('v0.6.13', seen['error'])

    def test_a_tag_that_is_gone_keeps_the_offer_and_is_an_error(self):
        # The install asks GitHub again, so an offer that was withdrawn is refused there.
        self.numbers, self.rows = [], 'a' * 40 + '\trefs/tags/v0.6.11..bad\n'
        seen = self.look(dict(release=release(11)))
        self.assertEqual((seen['release'], seen['failures']), (release(11), 1))
        self.assertIn('v0.6.11', seen['error'])

    def test_a_moved_tag_is_read_again(self):
        self.numbers = [11]
        seen = self.look()
        seen['release']['commit'] = 'f' * 40
        self.assertEqual((self.look(seen, 1300)['release'], self.asked), (release(11), ['tags', 11]))

    def test_errors_wait_longer_each_time_and_never_more_than_an_hour(self):
        self.offline = True
        seen, now, waits = None, 1000, []
        for _ in range(8):
            seen = self.look(seen, now)
            waits.append(seen['next_look'] - now)
            now = seen['next_look']
        self.assertEqual(waits[0], 0)
        self.assertEqual(waits, sorted(waits))
        self.assertEqual(waits[-1], 3600)
        self.assertEqual((seen['failing_since'], seen['failures']), (1000, 8))
        self.assertEqual((self.look(seen, now - 1), self.asked), (seen, []))

    def test_an_error_keeps_what_was_found_until_it_is_installed(self):
        self.numbers = [11]
        seen = self.look()
        self.offline = True
        seen = self.look(seen, 1300)
        self.assertEqual(seen['release'], release(11))
        self.installed['version'] = '0.6.11'
        self.assertIsNone(self.look(seen, 1301)['release'])

    def test_a_clock_set_back_or_a_damaged_note_never_stops_the_search(self):
        self.numbers = [11]
        late = dict(release=None, error='x', failures=3, failing_since=9000, next_look=99000)
        damaged = ('text', [], {'next_look': 'soon'}, {'release': 'v9'}, {'release': {'version': 7}}, {'failures': -1},
                   {'failures': True}, {'next_look': float('inf')}, {'skip': 'x'}, {'skip': -1}, {'skip': 10 ** 9},
                   *({'release': {**release(11), field: value}} for field, value in (
                       ('commit', 'x'), ('archive_name', 'other'), ('archive_sha256', None), ('tag', 11), ('more', 'x'))),
                   {'release': {'tag': 'v0.6.11', 'version': '0.6.11'}})
        for seen in (late, *damaged):
            with self.subTest(seen=seen):
                self.assertEqual(self.look(seen)['release'], release(11))

    def test_damaged_counters_never_make_a_note_that_cannot_be_saved(self):
        self.offline = True
        for failures, since in ((int('9' * 4300), 5), (3, [1]), (3, 'x'), (3, 99999), (10 ** 6, None)):
            with self.subTest(failures=str(failures)[:9], since=since):
                seen = self.look(dict(release=None, failures=failures, failing_since=since))
                self.assertLess(seen['failures'], 10 ** 5)
                self.assertEqual(seen['failing_since'], 5 if since == 5 and seen['failures'] > 1 else 1000)

    def test_an_incomplete_release_is_not_offered_while_waiting_either(self):
        seen = dict(release={'tag': 'v0.6.11', 'version': '0.6.11'}, failures=3, failing_since=1, next_look=1500)
        self.assertEqual((self.look(seen)['release'], self.asked), (None, []))

    def test_an_unknown_installed_version_offers_nothing(self):
        self.numbers = [11]
        for installed in (dict(state='malformed', version=None), dict(state='ok', version='unknown')):
            self.installed = installed
            seen = self.look()
            self.assertIsNone(seen['release'])
            self.assertIn('installed', seen['error'])
            self.assertEqual(self.asked, [])


class WatchTests(unittest.TestCase):
    def test_watch_looks_only_while_installs_are_on(self):
        for value in (None, 'on', True, [], {}, {'state': 'off'}, {'state': True}, {'state': 'On'},
                      {'state': 'on', 'off': True}, {'state': 'on', 'since': []}, {'state': 'on', 'since': True},
                      {'state': 'on', 'by': {}}, {'state': 'on', 'since': None}, {'state': 'on', 'since': -1},
                      {'state': 'on', 'since': float('nan')}, {'state': 'on', 'since': float('inf')}):
            state = {'found_release': {'release': release(9)}}
            with self.subTest(value=value), patch.object(om_kit, 'find_release') as find:
                om_monitor.look_for_release({'installs': value}, state, 5)
                find.assert_not_called()
                self.assertNotIn('found_release', state)
        state = {}
        with patch.object(om_kit, 'find_release', return_value={'release': None}) as find:
            om_monitor.look_for_release({}, state, 5)
            find.assert_not_called()
            om_monitor.look_for_release({'installs': {'state': 'on', 'since': 1, 'by': 'x'}}, state, 5)
            find.assert_called_once_with(None, 5)
        self.assertEqual(state, {'found_release': {'release': None}})

    def test_a_failure_of_the_search_never_stops_the_round(self):
        state = {'found_release': {'release': None}}
        with patch.object(om_kit, 'find_release', side_effect=RuntimeError('unexpected')):
            om_monitor.look_for_release({'installs': {'state': 'on'}}, state, 5)
        self.assertEqual(state, {'found_release': {'release': None}})

    def test_a_note_that_cannot_be_saved_is_dropped_when_the_state_is_loaded(self):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        monitor = om_monitor.Monitor.__new__(om_monitor.Monitor)
        monitor.root, monitor.state_path = folder, folder / 'state.json'
        for note, kept in (('{"error": "\\ud800"}', False), ('{"error": "x"}', True)):
            with self.subTest(note):
                monitor.state_path.write_text('{"schema": %s, "history": [1], "found_release": %s}' % (
                    json.dumps(om_monitor.SCHEMA), note))
                state = monitor.load()
                self.assertEqual(('found_release' in state, state['history']), (kept, [1]))
                monitor.save(state)

    def test_a_state_nested_too_deeply_is_set_aside_like_any_damaged_one(self):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        monitor = om_monitor.Monitor.__new__(om_monitor.Monitor)
        monitor.root, monitor.state_path, monitor.clock = folder, folder / 'state.json', lambda: 7
        monitor.state_path.write_text('too deep')
        with patch.object(json, 'loads', too_deep):
            self.assertEqual(monitor.load()['history'], [])
        self.assertTrue((folder / 'state.json.unreadable-7').is_file())

    def test_the_round_itself_makes_the_look(self):
        source = (support.ROOT / 'kit/lib/om_monitor.py').read_text()
        body = source[source.index('    def sweep(self) -> dict:'):source.index('\ndef main(')]
        self.assertEqual(body.count('look_for_release(admin_state, state, now)'), 1)


if __name__ == '__main__':
    unittest.main()
