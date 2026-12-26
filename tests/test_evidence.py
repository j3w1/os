import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import support
import ce_evidence as evidence


class EvidenceBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / 'evidence'; self.root.mkdir()
        stub = patch.object(evidence, 'HOME', self.home); stub.start(); self.addCleanup(stub.stop)

    def test_preview_redacts_before_display_truncation(self):
        path = self.root / 'report.md'
        path.write_text('x' * 19990 + '\npassword=do-not-show-this\n')
        text = evidence.read_file(path)
        self.assertNotIn('do-not-show-this', text)
        self.assertIn('Display truncated', text)

    def test_outside_symlink_directory_symlink_and_fifo_are_refused(self):
        outside = self.home / 'private'; outside.mkdir()
        secret = outside / 'secret'; secret.write_text('keep private')
        link = self.root / 'link'; link.symlink_to(secret)
        directory = self.root / 'dir'; directory.symlink_to(outside, target_is_directory=True)
        fifo = self.root / 'pipe'; os.mkfifo(fifo)
        for path in (secret, link, directory / 'secret', fifo):
            with self.subTest(path=path), self.assertRaises(ValueError):
                evidence.read_file(path)
        found = evidence.list_files()
        self.assertEqual((found['files'], found['total'], found['errors']), ([], 0, []))

    def test_binary_and_oversize_are_refused(self):
        path = self.root / 'data'
        path.write_bytes(b'a\0b')
        with self.assertRaisesRegex(ValueError, 'Binary') as nul_err:
            evidence.read_file(path)
        self.assertEqual(nul_err.exception.code, 'binary')
        for sample_name, payload in (
            ('invalid-high-bytes', b'\xff\xfe\xfd\x80\x81'),
            ('truncated-utf8', b'prefix \xe4\xb8'),
            ('latin1-non-utf8', b'caf\xe9\n'),
        ):
            with self.subTest(sample=sample_name):
                path.write_bytes(payload)
                with self.assertRaisesRegex(ValueError, 'Binary') as non_utf8_err:
                    evidence.read_file(path)
                self.assertEqual(non_utf8_err.exception.code, 'binary')
        path.write_bytes('ok UTF-8 中文\npassword=secret-utf8\n'.encode('utf-8'))
        rendered = evidence.read_file(path)
        self.assertIn('ok UTF-8 中文', rendered)
        self.assertNotIn('secret-utf8', rendered)
        path.write_bytes(b'x' * (evidence.MAX_FILE + 1))
        with self.assertRaisesRegex(ValueError, '1 MiB') as big_err:
            evidence.read_file(path)
        self.assertEqual(big_err.exception.code, 'too_large')

    def test_listing_includes_reports_with_a_bounded_count(self):
        reports = self.home / '.local/state/ce-dev/reports'; reports.mkdir(parents=True)
        (self.root / 'one.md').write_text('one')
        (reports / 'two.json').write_text('{}')
        found = evidence.list_files()
        self.assertEqual({r['kind'] for r in found['files']}, {'evidence', 'report'})
        self.assertEqual((found['total'], found['truncated']), (2, False))
        one = evidence.list_files(limit=1)
        self.assertEqual((len(one['files']), one['total'], one['truncated']), (1, 2, True))
        self.assertEqual(one['files'][0]['kind'], 'report', 'the reports are taken first')


class EvidenceListingTests(unittest.TestCase):
    """M1: a listing longer than its limit is shared fairly, counted in full and marked partial."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / 'evidence'; self.root.mkdir()
        self.reports = self.home / '.local/state/ce-dev/reports'
        stub = patch.object(evidence, 'HOME', self.home); stub.start(); self.addCleanup(stub.stop)

    def write(self, relative, mtime):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative)
        os.utime(path, ns=(mtime * 10**9, mtime * 10**9))
        return path

    def fill(self):
        # The first project in sorted order is by far the largest, as on the real machine.
        for i in range(60):
            self.write(f'evidence/aaa-large/task-{i // 10}/f{i:02}.md', 1000 + i)
        for i in range(3):
            self.write(f'evidence/zz-small/task/r{i}.md', 500 + i)
        self.write('evidence/loose.md', 400)
        for i in range(2):
            self.write(f'.local/state/ce-dev/reports/heal-{i}.jsonl', 300 + i)

    def test_more_files_than_the_limit_across_projects_and_reports(self):
        self.fill()
        found = evidence.list_files(limit=10)
        self.assertEqual(found['total'], 66)
        self.assertTrue(found['truncated'])
        self.assertEqual(len(found['files']), 10)
        self.assertEqual(found['errors'], [])
        groups = {g['name']: (g['shown'], g['total']) for g in found['groups']}
        self.assertEqual({g: t for g, (_, t) in groups.items()},
                         {'reports': 2, 'evidence/aaa-large': 60, 'evidence/zz-small': 3, 'evidence': 1})
        self.assertEqual(sum(s for s, _ in groups.values()), 10)
        for name in ('reports', 'evidence/zz-small', 'evidence'):
            self.assertGreaterEqual(groups[name][0], 1, name + ' was hidden by the large project')
        self.assertEqual(found['groups'][0]['name'], 'reports')
        large = [Path(r['path']).name for r in found['files'] if '/aaa-large/' in r['path']]
        self.assertEqual(large, ['f59.md', 'f58.md', 'f57.md', 'f56.md'][:len(large)], 'newest first')
        for row in found['files']:
            self.assertEqual(set(row), {'path', 'size', 'kind'})
            self.assertTrue(Path(row['path']).is_file())

    def test_a_listing_within_the_limit_is_complete(self):
        self.fill()
        found = evidence.list_files(limit=500)
        self.assertEqual((len(found['files']), found['total'], found['truncated']), (66, 66, False))
        self.assertTrue(all(g['shown'] == g['total'] for g in found['groups']))

    def test_the_limit_must_be_a_positive_whole_number(self):
        for bad in (0, -1, True, 'x', '²', '٢', '9' * 5000, None):
            with self.subTest(bad=str(bad)[:16]), self.assertRaises(ValueError):
                evidence.list_files(limit=bad)
        for bad in ('0', '-3', 'many'):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                evidence.main(['list', '--limit', bad])

    def test_nothing_recorded_is_complete_and_empty(self):
        self.root.rmdir()
        found = evidence.list_files()
        self.assertEqual(found, {'files': [], 'total': 0, 'truncated': False, 'groups': [], 'errors': []})
        self.assertEqual(evidence.summary(found), 'No evidence or reports recorded yet.')

    @unittest.skipIf(os.geteuid() == 0, 'root reads every folder')
    def test_an_unreadable_folder_is_unknown_not_empty(self):
        locked = self.root / 'locked'; locked.mkdir()
        (locked / 'secret.md').write_text('x')
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        found = evidence.list_files()
        self.assertEqual(found['total'], 0)
        self.assertEqual(len(found['errors']), 1)
        self.assertIn('evidence/locked', found['errors'][0])
        self.assertIn('unknown, not empty', evidence.summary(found))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(evidence.main(['list']), 1, 'an incomplete observation is not success')
        self.assertIn('not readable: evidence/locked', out.getvalue())
        self.assertNotIn('No evidence or reports recorded yet', out.getvalue())

    def test_a_symlinked_root_is_reported_not_listed(self):
        self.root.rmdir()
        elsewhere = self.home / 'elsewhere'; elsewhere.mkdir()
        (elsewhere / 'a.md').write_text('a')
        self.root.symlink_to(elsewhere, target_is_directory=True)
        found = evidence.list_files()
        self.assertEqual((found['files'], found['total']), ([], 0))
        self.assertEqual(found['errors'], ['evidence: not a real folder, so it is not listed'])

    @unittest.skipIf(os.geteuid() == 0, 'root reads every folder')
    def test_a_reports_parent_that_cannot_be_traversed_is_not_absence(self):
        reports = self.home / '.local/state/ce-dev/reports'
        reports.mkdir(parents=True, exist_ok=True)
        (reports / 'saved.json').write_text('{}')
        reports.parent.chmod(0)
        self.addCleanup(reports.parent.chmod, 0o700)
        found = evidence.list_files()
        self.assertEqual(found['total'], 0)
        self.assertEqual(len(found['errors']), 1)
        self.assertIn('reports', found['errors'][0])
        self.assertIn('unknown, not empty', evidence.summary(found))

    def test_cli_text_and_json_state_shown_total_and_partial(self):
        self.fill()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(evidence.main(['list', '--limit', '5']), 0)
        text = out.getvalue()
        self.assertIn('Showing 5 of 66 files (partial', text)
        self.assertIn('--limit N', text)
        self.assertIn('evidence/aaa-large ', text)
        self.assertEqual(len([l for l in text.splitlines() if l.startswith(('evidence ', 'report '))]), 5)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            evidence.main(['list', '--json', '--limit', '5'])
        data = json.loads(out.getvalue())
        self.assertEqual((data['total'], data['truncated'], len(data['files']), data['errors']), (66, True, 5, []))
        self.assertEqual(sum(g['shown'] for g in data['groups']), 5)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            evidence.main(['list'])
        self.assertIn('Showing all 66 files.', out.getvalue())
        self.assertNotIn('partial', out.getvalue())

    def test_directory_replacement_mid_walk_never_follows_symlinks_or_leaks_fds(self):
        import shutil
        outside = self.home / 'private'
        outside.mkdir()
        (outside / 'secret.txt').write_text('outside-secret')
        victim = self.root / 'repo-a' / 'victim'
        victim.mkdir(parents=True)
        (victim / 'original.md').write_text('inside')
        moved = self.root / 'repo-a' / 'moved'
        (moved / 'nested').mkdir(parents=True)
        (moved / 'nested' / 'leaf.md').write_text('nested')
        kept = self.root / 'repo-a' / 'kept.md'
        kept.write_text('kept')

        real_open = os.open
        swapped = {'victim': False, 'moved_seen': 0, 'moved_renamed': False}
        max_open_fds = 0
        baseline_fds = len(os.listdir('/proc/self/fd'))

        def hooked_open(path, flags, *args, **kwargs):
            nonlocal max_open_fds
            max_open_fds = max(max_open_fds, len(os.listdir('/proc/self/fd')) - baseline_fds)
            if path == 'victim' and not swapped['victim']:
                swapped['victim'] = True
                shutil.rmtree(victim)
                victim.symlink_to(outside, target_is_directory=True)
            elif path == 'moved':
                swapped['moved_seen'] += 1
                if swapped['moved_seen'] == 2 and not swapped['moved_renamed']:
                    swapped['moved_renamed'] = True
                    moved.rename(self.home / 'escaped-moved')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=hooked_open):
            found = evidence.list_files()

        self.assertTrue(swapped['victim'])
        self.assertTrue(swapped['moved_renamed'])
        listed_paths = [row['path'] for row in found['files']]
        self.assertEqual(listed_paths, [str(kept)])
        self.assertEqual(found['total'], 1)
        self.assertEqual(found['errors'], [])
        self.assertLessEqual(max_open_fds, 4, 'directory descriptor lifetimes stay bounded during walk')
        self.assertEqual(len(os.listdir('/proc/self/fd')), baseline_fds, 'no directory descriptors leaked')

    def test_include_tree_reports_nested_folder_totals_and_preserves_default_schema(self):
        self.write('evidence/repo-a/task-1/a1.md', 5000)
        self.write('evidence/repo-a/task-1/a2.md', 4000)
        self.write('evidence/repo-a/task-1/a3.md', 3000)
        self.write('evidence/repo-a/task-2/b1.md', 4500)
        self.write('evidence/repo-a/task-2/b2.md', 2000)
        self.write('.local/state/ce-dev/reports/r1.md', 1000)

        default = evidence.list_files(limit=3)
        self.assertEqual(set(default), {'files', 'total', 'truncated', 'groups', 'errors'})
        for row in default['files']:
            self.assertEqual(set(row), {'path', 'size', 'kind'})

        tree = evidence.list_files(limit=3, include_tree=True)
        self.assertEqual([r['path'] for r in tree['files']], [r['path'] for r in default['files']])
        self.assertEqual(tree['folders'][('reports',)]['total'], 1)
        self.assertEqual(tree['folders'][('evidence',)]['total'], 5)
        self.assertEqual(tree['folders'][('evidence', 'repo-a')]['total'], 5)
        self.assertEqual(tree['folders'][('evidence', 'repo-a', 'task-1')]['total'], 3)
        self.assertEqual(tree['folders'][('evidence', 'repo-a', 'task-2')]['total'], 2)
        self.assertEqual(tree['folders'][('evidence', 'repo-a', 'task-1')]['newest_ns'], 5000 * 10**9)

    def test_pre_1970_mtimes_preserve_folder_and_group_ordering(self):
        # Review (#787 a5): negative mtimes must not clamp to -1 and outrank newer negative dates.
        self.write('.local/state/ce-dev/reports/pre1970.md', -1000)
        self.write('evidence/repo-pos/task/new.md', 500)
        self.write('evidence/repo-epoch/task/zero.md', 0)
        self.write('evidence/repo-old/direct-newer.md', -100)
        self.write('evidence/repo-old/older-branch/deep.md', -500)
        self.write('evidence/repo-old/direct-oldest.md', -900)
        self.write('evidence/loose-pre1970-new.md', -150)
        self.write('evidence/loose-pre1970-old.md', -1500)
        self.write('evidence/repo-oldest/task/ancient.md', -2000)

        tree = evidence.list_files(include_tree=True)
        expected_groups = [
            'reports',
            'evidence/repo-pos',
            'evidence/repo-epoch',
            'evidence/repo-old',
            'evidence',
            'evidence/repo-oldest',
        ]
        self.assertEqual([g['name'] for g in tree['groups']], expected_groups)
        self.assertEqual(tree['folders'][('reports',)]['newest_ns'], -1000 * 10**9)
        self.assertEqual(tree['folders'][('evidence', 'repo-pos')]['newest_ns'], 500 * 10**9)
        self.assertEqual(tree['folders'][('evidence', 'repo-epoch')]['newest_ns'], 0)
        self.assertEqual(tree['folders'][('evidence', 'repo-old')]['newest_ns'], -100 * 10**9)
        self.assertEqual(tree['folders'][('evidence', 'repo-old', 'older-branch')]['newest_ns'], -500 * 10**9)
        self.assertEqual(tree['folders'][('evidence', 'repo-oldest')]['newest_ns'], -2000 * 10**9)

        # Under repo-old, direct-newer (-100s) outranks older-branch (-500s), which outranks direct-oldest (-900s).
        by_name = {Path(row['path']).name: row['mtime_ns'] for row in tree['files']}
        branch_ns = tree['folders'][('evidence', 'repo-old', 'older-branch')]['newest_ns']
        self.assertGreater(by_name['direct-newer.md'], branch_ns)
        self.assertGreater(branch_ns, by_name['direct-oldest.md'])
        # Under evidence, loose-pre1970-new (-150s) outranks repo-oldest (-2000s), which is newer than nothing here,
        # and loose-pre1970-old (-1500s) outranks repo-oldest (-2000s).
        self.assertGreater(by_name['loose-pre1970-new.md'], tree['folders'][('evidence', 'repo-oldest')]['newest_ns'])
        self.assertGreater(by_name['loose-pre1970-old.md'], tree['folders'][('evidence', 'repo-oldest')]['newest_ns'])

        default = evidence.list_files()
        self.assertEqual([g['name'] for g in default['groups']], expected_groups)
        self.assertEqual([r['path'] for r in default['files']], [r['path'] for r in tree['files']])


class EvidenceDisplayTests(unittest.TestCase):
    """m2: agent-written evidence reaches the owner's terminal with no active control."""
    ACTIVE = {'reset': 'A\x1bcB', 'dcs': 'A\x1bPtmux;\x1b\x1b]0;x\x07\x1b\\B', 'save': 'A\x1b7B\x1b8',
              'cr': 'secret-looking\rB', 'c1-csi': 'A\x9b2JB', 'osc-open': 'A\x1b]0;swallow the rest',
              'bel-del': 'A\x07\x7fB', 'c0': 'A\x01\x02\x08\x0b\x0c\x0eB', 'c1': 'A\x85\x90\x9dB'}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / 'evidence' / 'repo' / 'task'; self.root.mkdir(parents=True)
        stub = patch.object(evidence, 'HOME', self.home); stub.start(); self.addCleanup(stub.stop)

    def assert_inert(self, text):
        for ch in text:
            if ch not in '\n\t':
                self.assertFalse(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f, repr(text))

    def test_display_removes_every_active_control_but_keeps_lines_and_tabs(self):
        for name, sample in self.ACTIVE.items():
            with self.subTest(name):
                self.assert_inert(evidence.display(sample))
        self.assertEqual(evidence.display('a\tb\nc\r\n'), 'a\tb\nc\n')
        self.assertIn('[REDACTED', evidence.display('token=\x1bc\nghp_' + 'a' * 30 + '\n'))

    def test_normalization_cannot_reassemble_an_unredacted_secret(self):
        token = 'ghp_' + 'a' * 36
        for control in ('\r', '\x08', '\x9b', '\x1b[31m'):
            with self.subTest(control=repr(control)):
                text = evidence.display(token[:20] + control + token[20:])
                self.assertNotIn(token, text)
                self.assertIn('[REDACTED', text)
                self.assert_inert(text)

    def test_an_osc_payload_cannot_swallow_report_lines(self):
        text = evidence.display('before\x1b]0;title\nFAIL: the operation failed\n\x07after')
        self.assertIn('FAIL: the operation failed', text)
        self.assertIn('before', text)
        self.assertIn('after', text)
        self.assert_inert(text)

    def test_the_viewer_normalizes_controls_and_redacts(self):
        path = self.root / 'report.md'
        path.write_text('head\x1bc\x1b]0;title\x07ok\rover\npassword=hunter2\n\x9b2J\x1b7tail\x1b]2;open')
        text = evidence.read_file(path)
        self.assert_inert(text)
        self.assertNotIn('hunter2', text)
        self.assertIn('tail', text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            evidence.main(['view', str(path)])
        self.assert_inert(out.getvalue())

    def test_listed_names_are_inert_and_newlines_stay_visible(self):
        (self.root / 'a\nb\tc\x1bc\x9bd.md').write_text('x')
        (self.root / '[@click=app.quit]x.md').write_text('x')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            evidence.main(['list'])
        text = out.getvalue()
        self.assert_inert(text)
        self.assertIn('a\\nb\\tccd.md', text)
        self.assertIn('[@click=app.quit]x.md', text, 'the plain CLI prints names as they are')
        self.assertEqual(len(text.strip().splitlines()), 3, 'a newline in a name never starts a row')
        self.assertEqual(evidence.label('x\n'), 'x\\n')
        self.assertEqual(evidence.label('password=abc'), 'password= [REDACTED ASSIGNMENT]')

    def test_label_parts_redacts_each_segment_and_preserves_literal_markup_chars(self):
        token = 'ghp_' + 'a' * 36
        secret_path = self.home / 'evidence' / 'repo' / 'password=dir-secret-999' / f'token={token}.md'
        parts = evidence.label_parts(secret_path)
        self.assertEqual(parts[:2], ['evidence', 'repo'])
        self.assertNotIn('dir-secret-999', '/'.join(parts))
        self.assertNotIn(token, '/'.join(parts))
        self.assertIn('[REDACTED', parts[2])
        self.assertIn('[REDACTED', parts[3])
        report_path = self.home / '.local/state/ce-dev/reports' / 'note-<tag>&"q".md'
        self.assertEqual(evidence.label_parts(report_path), ['reports', 'note-<tag>&"q".md'])
        with self.assertRaises(ValueError):
            evidence.label_parts(self.home / 'private' / 'outside.txt')

    def test_fifo_raises_not_regular_evidence_error(self):
        fifo = self.root / 'pipe'
        os.mkfifo(fifo)
        with self.assertRaises(evidence.EvidenceError) as fifo_err:
            evidence.read_file(fifo)
        self.assertEqual(fifo_err.exception.code, 'not_regular')
        self.assertIn('regular', str(fifo_err.exception))
        self.assertNotIn('1 MiB', str(fifo_err.exception))

if __name__ == '__main__':
    unittest.main()
