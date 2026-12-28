"""os#169, finding a release: one small look per round, and nothing at all while installs are off.

GitHub, the installed release and the clock are supplied. Nothing here uses the network."""
import contextlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (the suite's guard comes before any kit module)
import om_kit
import om_monitor
import test_monitor

NOW = 1000
ON = {'mode': 'normal', 'installs': {'state': 'on'}}
EMPTY = dict(release=None, error=None, failures=0, failing_since=None, next_look=0, skip=0)
DEEP = '[' * 50000 + ']' * 50000
HUGE = '9' * 4300


def release(number):
    return dict(tag=f'v0.6.{number}', version=f'0.6.{number}', commit=f'{number:040x}',
                archive_name=f'os-0.6.{number}.tar.gz', archive_sha256=f'{number:064x}')


def note(**fields):
    return dict(EMPTY, **fields)


def failed(**fields):
    return note(**dict(dict(error='x', failures=3, failing_since=5, next_look=NOW), **fields))


class Nested(list):
    """A value that json.loads still accepts but that cannot be turned into text. The real depth depends on the machine."""

    def __repr__(self):
        raise AssertionError('the search read a value it must not touch')


class TagLookupTests(unittest.TestCase):
    def tags(self, out, code=0):
        return om_kit.release_tags(run=lambda argv, data, timeout: subprocess.CompletedProcess(argv, code, out.encode(), b''),
                                   as_root=False)

    def test_only_numbered_release_tags_count_and_the_newest_comes_first(self):
        rows = ('refs/tags/v0.6.99', 'refs/tags/v0.6.100', 'refs/tags/v0.6.100^{}', 'refs/tags/v0.6.101-rc1',
                'refs/tags/v0.6.0101', 'refs/tags/v0.6.x', 'refs/tags/v0.6.\u00e9', 'refs/tags/v0.6.1/x@y-z_{1}')
        found = self.tags(''.join(f'{n:040x}\t{ref}\n' for n, ref in enumerate(rows)))
        # The second line of an annotated tag names its commit.
        self.assertEqual(list(found.items()), [('v0.6.100', f'{2:040x}'), ('v0.6.99', f'{0:040x}')])

    def test_an_unusable_answer_is_an_error_never_no_release(self):
        for out, code in (('', 0), ('', 2), ('a' * 40 + '\trefs/tags/v0.6.1\n', 128), ('nonsense\n', 0),
                          ('HEAD\trefs/tags/v0.6.1\n', 0), ('a' * 40 + '\trefs/tags/v0.6.1\textra\n', 0),
                          ('a' * 40 + '\trefs/tags/v0.6.1 \n', 0), ('a' * 40 + ' refs/tags/v0.6.1\n', 0),
                          ('a' * 40 + '\trefs/heads/v0.6.1\n', 0), ('a' * 40 + '\trefs/tags/v0.6.1\nbroken\n', 0),
                          ('A' * 40 + '\trefs/tags/v0.6.1\n', 0), ('a' * 39 + '\trefs/tags/v0.6.1\n', 0),
                          *(('a' * 40 + f'\trefs/tags/v0.6.1{end}\n', 0) for end in (
                              '..bad', '.', '/', '//x', '/.x', '.lock', '.lock/x', '@{1}', '~1', '^', '^{', ':x', '?', '*',
                              '[x', '\\x', '\x01', '\x7f'))):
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
        self.replies = {}
        self.path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'found-release.json'
        self.enterContext(patch.object(om_kit, 'installed_release', side_effect=lambda: dict(self.installed)))
        self.enterContext(patch.object(om_kit, '_reader_root', return_value=False))
        self.enterContext(patch.object(om_kit, '_run_bytes', side_effect=self.github))

    def github(self, argv, data=b'', timeout=600):
        if 'ls-remote' in argv:
            self.assertEqual((argv, timeout), (om_kit.github_argv(False, om_kit.RELEASE_TAGS), 90))
            self.asked.append('tags')
            out = ''.join(f'{n:040x}\trefs/tags/v0.6.{n}\n' for n in self.numbers)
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

    def look(self, seen=None, now=NOW):
        """What Watch does: read the file, look, write the file. `seen` is a note, or the bytes in the file."""
        self.asked.clear()
        self.path.unlink(missing_ok=True)
        if seen is not None:
            self.path.write_bytes(seen if isinstance(seen, bytes) else om_monitor.st.canonical(seen))
        om_monitor.look_for_release(ON, self.path, now)
        seen = json.loads(self.path.read_bytes())
        self.assertEqual(om_kit.read_release_note(self.path, now), seen)       # what one look writes the next one accepts
        return seen

    def test_nothing_newer_costs_one_look_and_offers_nothing(self):
        for numbers in ([10], [9]):
            self.numbers = numbers
            self.assertIsNone(self.look()['release'])
            self.assertEqual(self.asked, ['tags'])

    def test_a_newer_release_is_offered_and_read_again_each_time(self):
        self.numbers = [10, 12, 11]
        seen = self.look()
        self.assertEqual((seen['release'], self.asked), (release(12), ['tags', 12]))
        # So a release that was taken back is noticed even when its tag stays.
        self.assertEqual((self.look(seen, 1300)['release'], self.asked), (release(12), ['tags', 12]))
        self.missing.add(12)
        self.assertEqual((self.look(seen, 1300)['release'], self.asked), (release(11), ['tags', 12, 11]))
        self.numbers = [10, 12]
        self.assertEqual((self.look(seen, 1300)['release'], self.asked), (None, ['tags', 12]))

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

    def test_no_field_of_a_github_release_can_hide_the_finished_one_below(self):
        """Every field the search reads, each with every kind of wrong value; and fields it does not read."""
        self.numbers = [13, 12, 11, 10]
        deep, right = Nested([0]), self.answer(13)
        kinds = dict(missing=None, number=7, minus=-1, odd=float('nan'), truth=True, text='x', long='x' * 10 ** 6, deep=deep,
                     list=[], object={}, other_tag='v0.6.12', upper='SHA256:' + 'A' * 64, line='sha256:' + 'a' * 64 + '\n')
        asset = right['assets'][0]
        rows = [(field, kind, dict(right, **{field: value})) for field in ('draft', 'tag_name', 'assets')
                for kind, value in kinds.items()]
        rows += [(field, kind, dict(right, assets=[dict(asset, **{field: value})])) for field in ('name', 'state', 'digest')
                 for kind, value in kinds.items()]
        rows += [(field, 'gone', {key: value for key, value in right.items() if key != field}) for field in right
                 if field != 'prerelease']
        rows += [(field, 'gone', dict(right, assets=[{key: value for key, value in asset.items() if key != field}]))
                 for field in asset]
        rows += [('assets', 'two', dict(right, assets=[asset, asset])), ('draft', 'true', dict(right, draft=True))]
        rows += [('answer', kind, value) for kind, value in kinds.items()]
        replies = [(field, kind, json.dumps(value).encode()) for field, kind, value in rows if kind != 'deep']
        replies += [(field, kind, value) for field, kind, value in rows if kind == 'deep']      # handed over as parsed
        replies += [('answer', 'bytes', reply) for reply in (b'', b'{', b'\xff', DEEP.encode(),
                                                            HUGE.encode() + b'9', b'too deep')]
        loads = json.loads
        for field, kind, reply in replies:
            def parse(data, *args, **more):
                if data == b'too deep':
                    raise RecursionError
                return reply if data == b'deep' else loads(data, *args, **more)
            self.replies[13] = b'deep' if kind == 'deep' else reply or b' '
            with self.subTest(field=field, kind=kind, text=reply[:9] if kind == 'bytes' else None),\
                    patch.object(json, 'loads', parse):
                seen = self.look(note(release=release(11)))
                self.assertEqual((seen['release'], self.asked), (release(12), ['tags', 13, 12]))
                self.assertIn('v0.6.13', seen['error'])
        self.replies[13] = json.dumps(dict(right, body='x' * 10 ** 5, author={'login': [1]}, prerelease='x')).encode()
        self.assertEqual(self.look()['release'], release(13))

    def test_a_withdrawn_release_gives_way_to_the_finished_one_below(self):
        self.numbers = [11, 10]
        seen = self.look(note(release=release(12)))
        self.assertEqual((seen['release'], self.asked), (release(11), ['tags', 11]))
        self.assertIn('v0.6.12', seen['error'])
        self.assertEqual(self.look(seen, seen['next_look']), note(release=release(11), next_look=seen['next_look']))
        self.numbers = [10]
        self.assertIsNone(self.look(seen, seen['next_look'])['release'])

    def test_a_moved_tag_is_read_again(self):
        self.numbers = [11]
        moved = dict(release(11), commit='f' * 40)
        seen = self.look(note(release=moved))
        self.assertEqual((seen['release'], self.asked), (release(11), ['tags', 11]))

    def test_errors_wait_longer_each_time_and_never_more_than_an_hour(self):
        self.offline = True
        seen, now, waits = None, NOW, []
        for _ in range(8):
            seen = self.look(seen, now)
            waits.append(seen['next_look'] - now)
            now = seen['next_look']
        self.assertEqual(waits[0], 0)
        self.assertEqual(waits, sorted(waits))
        self.assertEqual(waits[-1], 3600)
        self.assertEqual((seen['failing_since'], seen['failures']), (1000, 8))
        self.assertEqual((self.look(seen, now - 1), self.asked), (seen, []))

    def test_any_error_is_noted_in_one_line_and_waits_like_any_other(self):
        self.numbers = [11, 10]
        for place in ('release_tags', '_select_github_release'):
            for error in (OSError('no\nroute\x1b[0m'), ImportError('x'), MemoryError(), ValueError('two\nlines' + 'x' * 400)):
                with self.subTest(place=place, error=type(error)), patch.object(om_kit, place, side_effect=error) as asked:
                    seen = self.look(self.look())
                    self.assertEqual((seen['failures'], seen['next_look']), (2, NOW + 600))
                    self.assertTrue(seen['error'])
                    asked.reset_mock()
                    self.assertEqual(self.look(seen, NOW + 599), seen)
                    asked.assert_not_called()

    def test_an_error_keeps_what_was_found_until_it_is_installed(self):
        self.numbers = [11]
        seen = self.look()
        self.offline = True
        seen = self.look(seen, 1300)
        self.assertEqual(seen['release'], release(11))
        self.installed['version'] = '0.6.11'
        self.assertIsNone(self.look(seen, 1301)['release'])

    def test_every_field_of_the_note_with_every_kind_of_wrong_value_gives_an_empty_note(self):
        """The table: a note that is right, one field wrong. Watch must save what it reads, however it was damaged."""
        self.numbers = [11]
        right = failed(release=release(11))
        raw = lambda value: json.dumps(value).encode()     # keeps what the canonical writer refuses, such as NaN
        shared = [None, True, 'x', [], {}, [1], {'a': 1}, -1, 1.5, float('nan'), float('inf'), -float('inf'), 1e300,
                  int(HUGE[:400])]
        good = {'release': [None], 'error': ['x'], 'failures': [], 'failing_since': [1.5], 'next_look': [1.5], 'skip': []}
        rows = [(field, value) for field in right for value in shared
                if not any(value is ok or value == ok and type(value) is type(ok) for ok in good[field])]
        rows += [('error', 'x' * 301), ('error', '\ud800'), ('error', 'a\nb'), ('failures', 1001), ('failures', 0),
                 ('skip', 10000), ('failing_since', NOW + 1), ('next_look', NOW + 3601)]
        rows += [('release', dict(release(11), **{field: value})) for field in release(11) for value in shared]
        rows += [('release', dict(release(11), more='x')), ('release', dict(release(11), version='0.6.12')),
                 ('release', dict(release(11), commit='A' * 40)), ('release', dict(release(11), tag='v0.6.011'))]
        rows += [('release', {key: value for key, value in release(11).items() if key != field}) for field in release(11)]
        notes = [(field, str(value)[:40], raw(dict(right, **{field: value}))) for field, value in rows]
        notes += [(field, 'gone', raw({key: value for key, value in right.items() if key != field})) for field in right]
        notes += [(field, kind, raw(dict(right, **{field: '@'})).replace(b'"@"', text.encode())) for field in right
                  for kind, text in (('deep', DEEP), ('nested', '[' * 900 + ']' * 900), ('huge', HUGE),
                                     ('numbers', '[' + '1e-9,' * 750000 + '1]'))]
        notes += [('note', str(value)[:20], raw(value)) for value in shared]
        notes += [('note', text[:20], text) for text in (b'', b'{', b'\xff\xfe', DEEP.encode(), HUGE.encode())]
        notes += [('note', 'more', raw(dict(right, more=1))), ('note', 'long', raw(right) + b' ' * 8192),
                  ('note', 'calm but failing', raw(dict(EMPTY, error='x'))),
                  ('note', 'calm since', raw(dict(EMPTY, failing_since=1)))]
        self.path.write_bytes(raw(right))
        self.assertEqual(om_kit.read_release_note(self.path, NOW), right)
        for field, value, data in notes:
            with self.subTest(field=field, value=value):
                self.path.write_bytes(data)
                self.assertEqual(om_kit.read_release_note(self.path, NOW),
                                 note(error='The note of the last look was damaged'))
        seen = self.look(notes[0][2])
        self.assertEqual((seen['release'], seen['failures'], seen['next_look']), (release(11), 1, NOW))
        self.assertIn('damaged', seen['error'])
        self.assertEqual(self.look(seen), note(release=release(11), next_look=NOW))

    def test_a_note_that_cannot_be_read_as_a_file_is_replaced_or_left_and_never_raises(self):
        self.path.mkdir()
        self.assertIn('damaged', om_kit.read_release_note(self.path, NOW)['error'])
        om_monitor.look_for_release(ON, self.path, NOW)
        om_monitor.look_for_release({}, self.path, NOW)
        self.path.rmdir()
        self.assertEqual(om_kit.read_release_note(self.path, NOW), EMPTY)

    def test_a_skip_beyond_the_tags_starts_again_at_the_top(self):
        self.numbers, self.missing = [13, 12, 11, 10], {13, 12}
        seen = self.look(failed(skip=9999))
        self.assertEqual((seen['skip'], self.asked), (0, ['tags', 13]))
        self.assertEqual(self.look(seen, seen['next_look'])['release'], release(11))

    def test_an_unknown_installed_version_offers_nothing(self):
        self.numbers = [11]
        for installed in (dict(state='malformed', version=None), dict(state='ok', version='unknown')):
            self.installed = installed
            seen = self.look()
            self.assertIsNone(seen['release'])
            self.assertIn('installed', seen['error'])
            self.assertEqual(self.asked, [])


class WatchTests(test_monitor.MonitorCase):
    """Whole rounds of Watch, with its real state file."""

    def setUp(self):
        super().setUp()
        self.path = self.tmp / 'monitor/found-release.json'
        self.switch, read = {'state': 'on'}, self.store.state
        self.enterContext(patch.object(self.store, 'state', side_effect=lambda: dict(read(), installs=self.switch)))

    def test_a_round_looks_only_while_installs_are_on(self):
        with patch.object(om_kit, 'find_release', return_value=note(next_look=7)) as find:
            self.sweep()
            find.assert_called_once_with(EMPTY, self.clock())
            self.assertEqual(json.loads(self.path.read_bytes()), note(next_look=7))
            find.reset_mock()
            for value in (None, 'on', True, [], {}, {'state': 'off'}, {'state': True}, {'state': 'On'},
                          {'state': 'on', 'off': True}, {'state': 'on', 'since': []}, {'state': 'on', 'since': True},
                          {'state': 'on', 'by': {}}, {'state': 'on', 'since': None}, {'state': 'on', 'since': -1},
                          {'state': 'on', 'since': float('nan')}, {'state': 'on', 'since': float('inf')}):
                with self.subTest(value=value):
                    self.path.write_text('{}')
                    om_monitor.look_for_release(dict(ON, installs=value), self.path, 5)
                    self.assertFalse(self.path.exists())
            for mode in ('stopped', None, True, 'Normal', [], {}):      # Stop holds back installs too, and keeps the switch
                with self.subTest(mode=mode):
                    self.path.write_text('{}')
                    om_monitor.look_for_release(dict(ON, mode=mode), self.path, 5)
                    self.assertFalse(self.path.exists())
            self.path.write_text('{}')
            self.switch = {'state': 'off'}
            self.sweep()
            self.assertFalse(self.path.exists())
            find.assert_not_called()

    def test_no_note_and_no_failure_of_the_search_stops_the_round_or_costs_its_history(self):
        self.sweep()
        self.path.write_text(DEEP)
        for error in (RuntimeError('unexpected'), RecursionError(), MemoryError()):
            before = self.state()['counters']['sweeps']
            with self.subTest(error=error), patch.object(om_kit, 'find_release', side_effect=error):
                self.sweep()
            self.assertEqual(self.state()['counters']['sweeps'], before + 1)
        self.assertEqual(list(self.path.parent.glob('state.json.unreadable-*')), [])


class StoreOwnershipTests(test_monitor.MonitorCase):
    def test_sweep_only_searches_with_an_anchored_store(self):
        self.store.update_state(lambda state: state.update(installs={'state': 'on'}))
        self.assertFalse(self.store.foreign())

        with patch.object(om_kit, 'find_release', return_value=EMPTY) as find:
            self.sweep()
            find.assert_called_once_with(EMPTY, self.clock())
            find.reset_mock()

            # A restored store still returns the saved switch, but its instance differs from the local anchor.
            self.store.anchor.write_text('0' * 32 + '\n')
            self.assertTrue(self.store.foreign())
            self.assertEqual(self.store.state()['installs'], {'state': 'on'})
            self.sweep()
            find.assert_not_called()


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
        if 'ls-remote' in argv:
            self.requests.append('tags')
            output = ''.join(f"{int(row['tag_name'].rsplit('.', 1)[1]):040x}\trefs/tags/{row['tag_name']}\n"
                             for row in self.releases)
            return subprocess.CompletedProcess(argv, 0, output.encode(), b'')
        self.assertEqual(timeout, 10)
        path = argv[-1].split('/repos/j3w1/os/', 1)[1]
        self.requests.append(path)
        if self.before_reply:
            self.before_reply()
        if path.startswith('releases?'):
            payload = self.releases
        elif path.startswith('releases/tags/'):
            payload = next(row for row in self.releases if row['tag_name'] == path.rsplit('/', 1)[1])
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
