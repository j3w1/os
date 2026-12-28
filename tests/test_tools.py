"""The repository tools, and the rules the test suite holds itself to."""
import ast
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
import pathlib
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED
import zlib

import support
from support import ROOT, git, tool
import om_protected_tree as pt
import test_claude_link as links


class ReviewRiskPathTests(unittest.TestCase):
    def setUp(self):
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = directory / 'repo'
        self.repo.mkdir()
        installed = directory / 'installed'
        self.checker = installed / 'lib/om_review_risk.py'
        self.policy = installed / 'docs/agents/ROLES.md'
        for source, target in ((ROOT / 'kit/lib/om_review_risk.py', self.checker),
                               (ROOT / 'docs/agents/ROLES.md', self.policy)):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.write('README.md')
        self.base = self.commit()

    def git(self, *args):
        return subprocess.run(['git', '-c', 'commit.gpgsign=false', *args], cwd=self.repo,
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(self, path):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('fixture\n')

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'Fixture')
        return self.git('rev-parse', 'HEAD')

    def check(self, candidate, *, base=None):
        return subprocess.run([sys.executable, '-I', str(self.checker), base or self.base, candidate],
                              cwd=self.repo, capture_output=True, text=True)

    def test_risky_candidate_requires_a_card(self):
        paths = ('kit/lib/om_telegram_relay.py',
                 'kit/lib/om_secrets.py', 'kit/lib/om_browser_ctl/login.py',
                 'kit/lib/om_polkit.py')
        for path in paths:
            self.write(path)
        result = self.check(self.commit())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Owner decision card required', result.stdout)
        for path in paths:
            self.assertIn(path, result.stdout)

    def test_unlisted_candidate_clears_the_path_check(self):
        self.write('docs/run/PROJECTS.md')
        result = self.check(self.commit())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Continue checking eligibility', result.stdout)

    def test_rename_out_of_a_risky_path_requires_a_card(self):
        old = 'kit/lib/om_secrets.py'
        self.write(old)
        base = self.commit()
        self.git('mv', old, 'notes.txt')
        result = self.check(self.commit(), base=base)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(old, result.stdout)

    def test_missing_policy_or_unreadable_base_does_not_clear_the_check(self):
        self.write('docs/run/PROJECTS.md')
        candidate = self.commit()
        self.assertEqual(self.check(candidate, base='missing-base').returncode, 2)
        self.policy.write_text('Missing reviewed pattern block\n')
        self.assertEqual(self.check(candidate).returncode, 2)

    def test_first_review_depth_uses_label_risk_path_and_both_paths_of_a_rename(self):
        def profile(base, candidate, tier='standard'):
            result = subprocess.run(
                [sys.executable, '-I', str(self.checker), base, candidate, '--first-review', tier],
                cwd=self.repo, check=True, capture_output=True, text=True,
            )
            return result.stdout.strip()

        self.assertEqual(profile(self.base, self.base), 'review-fast')
        self.assertEqual(profile(self.base, self.base, 'complex'), 'review-deep')
        self.assertEqual(profile(self.base, self.base, 'unproved'), 'review-deep')
        self.assertEqual(profile('missing-base', self.base), 'review-deep')
        self.write('kit/lib/om_secrets.py')
        self.assertEqual(profile(self.base, self.commit()), 'review-deep')
        self.git('reset', '--hard', self.base)
        for i in range(8):
            self.write(f'notes-{i}.md')
        self.assertEqual(profile(self.base, self.commit()), 'review-fast')
        self.git('mv', 'README.md', 'renamed.md')
        self.assertEqual(profile(self.base, self.commit()), 'review-deep')

    def test_review_risk_paths_match_tracked_files_and_drop_legacy_prefix(self):
        from fnmatch import fnmatchcase
        import om_review_risk as rr

        patterns = rr.risk_paths((ROOT / 'docs/agents/ROLES.md').read_text(encoding='utf-8'))
        tracked = [p for p in git(ROOT, 'ls-files', '-z').stdout.split('\0') if p]
        unmatched = [pat for pat in patterns if not any(fnmatchcase(path, pat) for path in tracked)]
        legacy = [pat for pat in patterns if re.search(r'(?<![A-Za-z0-9])ce[_-]', pat)]
        self.assertEqual(unmatched, [], f'review-risk-paths entries match no tracked file: {unmatched}')
        self.assertEqual(legacy, [], f'review-risk-paths entries still use legacy prefix: {legacy}')


class ManifestTests(unittest.TestCase):
    """SHA256SUMS lists exactly the tracked files, in both directions."""

    def release(self, files):
        """A disposable git checkout holding the given files and a copy of the release tools."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = pathlib.Path(d.name)
        for name in ('make-manifest.py', 'verify-release.py'):
            (root / 'tools').mkdir(exist_ok=True)
            shutil.copy(ROOT / 'tools' / name, root / 'tools' / name)
        support.git_repo(root, files)
        return root

    def run_tool(self, root, name):
        return subprocess.run([sys.executable, str(root / 'tools' / name)], capture_output=True, text=True)

    def test_the_manifest_is_written_from_git_and_verifies(self):
        root = self.release({'a.txt': 'one', 'kit/b.py': 'two'})
        (root / 'untracked.txt').write_text('local only')
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        listed = {line.split('  ', 1)[1] for line in (root / 'SHA256SUMS').read_text().splitlines()}
        self.assertEqual(listed, {'a.txt', 'kit/b.py', 'tools/make-manifest.py', 'tools/verify-release.py'})
        self.assertIn(hashlib.sha256(b'one').hexdigest() + '  a.txt', (root / 'SHA256SUMS').read_text())
        self.assertEqual(self.run_tool(root, 'verify-release.py').returncode, 0)

    def test_a_changed_file_fails_verification(self):
        root = self.release({'a.txt': 'one'})
        self.run_tool(root, 'make-manifest.py')
        (root / 'a.txt').write_text('tampered')
        result = self.run_tool(root, 'verify-release.py')
        self.assertEqual(result.returncode, 1)
        self.assertIn('a.txt', result.stdout)

    def test_a_tracked_file_missing_from_the_manifest_fails_verification(self):
        root = self.release({'a.txt': 'one'})
        self.run_tool(root, 'make-manifest.py')
        (root / 'b.txt').write_text('new')
        support.git(root, 'add', 'b.txt')
        result = self.run_tool(root, 'verify-release.py')
        self.assertEqual(result.returncode, 1)
        self.assertIn('missing from SHA256SUMS: b.txt', result.stdout)

    def run_without_git(self, root, name='verify-release.py'):
        """The tool as ce-edge runs it: no git executable anywhere on PATH."""
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        result = subprocess.run([sys.executable, str(root / 'tools' / name)], capture_output=True, text=True,
                                env={'PATH': empty.name, 'HOME': empty.name})
        self.assertNotIn('Traceback', result.stderr, 'a missing git is a verdict, never a crash')
        return result

    def archive(self, files):
        """A committed release unpacked the documented way: git archive HEAD | tar -x."""
        root = self.release(files)
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        support.git(root, 'add', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'manifest')
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        out = pathlib.Path(d.name) / 'forge.new'
        out.mkdir()
        tar = subprocess.run(['git', '-C', str(root), 'archive', 'HEAD'], capture_output=True, check=True)
        subprocess.run(['tar', '-x', '-C', str(out)], input=tar.stdout, check=True)
        return out

    def test_source_archive_keeps_the_site_listed_in_its_manifest(self):
        """The bootstrap download uses git archive without rebuilding SHA256SUMS."""
        root = self.archive({
            '.gitattributes': (ROOT / '.gitattributes').read_text(),
            'site/pages/start.html': '<h1>Start</h1>',
            'docs/browser/BROWSER.md': '# Browser',
        })
        result = self.run_without_git(root)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((root / 'site/pages/start.html').read_text(), '<h1>Start</h1>')
        self.assertIn('  site/pages/start.html\n', (root / 'SHA256SUMS').read_text())

    def test_an_unpacked_release_verifies_on_a_machine_without_git(self):
        """The live failure: ce-edge has no git, and the tool crashed with FileNotFoundError."""
        root = self.archive({'a.txt': 'one', 'kit/lib/b.py': 'two'})
        self.assertFalse((root / '.git').exists())
        result = self.run_without_git(root)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('holds nothing else', result.stdout)
        # The same verdict where git exists but the folder is not a checkout.
        self.assertEqual(self.run_tool(root, 'verify-release.py').returncode, 0)

    def test_python_bytecode_written_by_running_the_kit_is_not_release_content(self):
        root = self.archive({'kit/lib/b.py': 'two'})
        (root / 'kit/lib/__pycache__').mkdir()
        (root / 'kit/lib/__pycache__/b.cpython-314.pyc').write_bytes(b'')
        self.assertEqual(self.run_without_git(root).returncode, 0)

    def test_an_unpacked_release_that_differs_from_its_manifest_fails(self):
        def changed(root):
            (root / 'a.txt').write_text('tampered')

        def missing(root):
            (root / 'a.txt').unlink()

        def extra(root):
            (root / 'kit/lib/stray.py').write_text('')

        def extra_symlink(root):
            (root / 'kit/lib/link').symlink_to('/etc/passwd')

        def listed_file_is_a_symlink(root):
            (root / 'a.txt').unlink()
            (root / 'a.txt').symlink_to(root / 'kit/lib/b.py')

        def symlinked_cache(root):
            (root / 'kit/lib/__pycache__').symlink_to('/tmp')

        for damage, words in ((changed, 'do not match SHA256SUMS: a.txt'), (missing, 'do not match SHA256SUMS: a.txt'),
                              (extra, 'does not list: kit/lib/stray.py'), (extra_symlink, 'does not list: kit/lib/link'),
                              (listed_file_is_a_symlink, 'a.txt'), (symlinked_cache, 'kit/lib/__pycache__')):
            with self.subTest(damage.__name__):
                root = self.archive({'a.txt': 'one', 'kit/lib/b.py': 'two'})
                damage(root)
                result = self.run_without_git(root)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(words, result.stdout)

    def test_a_bytecode_cache_may_hold_only_bytecode_for_listed_sources(self):
        """Python runs a cached .pyc in place of the source it checks, so the exemption for
        caches the kit writes must not be a place to hide anything else."""
        def planted(root, rel, data=b''):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(data)

        cases = {'bytecode for an unlisted module': 'kit/lib/__pycache__/evil.cpython-314.pyc',
                 'not bytecode': 'kit/lib/__pycache__/payload.sh',
                 'a subfolder': 'kit/lib/__pycache__/deep/b.cpython-314.pyc',
                 'a cache with no sources beside it': 'docs/__pycache__/b.cpython-314.pyc'}
        for label, rel in cases.items():
            with self.subTest(label):
                root = self.archive({'kit/lib/b.py': 'two', 'docs/x.md': 'x'})
                planted(root, rel)
                result = self.run_without_git(root)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('__pycache__', result.stdout)
        root = self.archive({'kit/lib/b.py': 'two'})
        planted(root, 'kit/lib/__pycache__/b.cpython-314.opt-1.pyc')
        self.assertEqual(self.run_without_git(root).returncode, 0)

    def test_an_archive_cannot_pose_as_a_checkout(self):
        """A stray `git init`, or GIT_DIR pointing elsewhere, gave git an empty index to hold
        the tree to, and an extra file passed."""
        root = self.archive({'a.txt': 'one'})
        (root / 'stray.py').write_text('')
        support.git(root, 'init', '-q')
        result = self.run_tool(root, 'verify-release.py')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('does not track the files', result.stdout)
        shutil.rmtree(root / '.git')
        other = self.release({'z.txt': 'z'})
        env = dict(os.environ, GIT_DIR=str(other / '.git'), GIT_WORK_TREE=str(root))
        result = subprocess.run([sys.executable, str(root / 'tools/verify-release.py')], capture_output=True,
                                text=True, env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('stray.py', result.stdout)

    def test_an_unreadable_folder_is_not_a_hiding_place(self):
        if os.geteuid() == 0:
            self.skipTest('root reads every folder')
        root = self.archive({'a.txt': 'one'})
        (root / 'hid').mkdir(); (root / 'hid/extra.py').write_text('')
        os.chmod(root / 'hid', 0o000)
        self.addCleanup(os.chmod, root / 'hid', 0o755)
        result = self.run_without_git(root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('hid (unreadable)', result.stdout)

    def test_a_malformed_manifest_is_a_verdict_not_a_traceback(self):
        root = self.archive({'a.txt': 'one'})
        (root / 'SHA256SUMS').write_text((root / 'SHA256SUMS').read_text() + 'garbage\n\n')
        result = self.run_without_git(root)
        self.assertEqual(result.returncode, 1)
        self.assertIn('malformed', result.stdout)

    def test_a_checkout_whose_git_cannot_run_fails_instead_of_passing_as_an_archive(self):
        root = self.release({'a.txt': 'one'})
        self.run_tool(root, 'make-manifest.py')
        result = self.run_without_git(root)
        self.assertEqual(result.returncode, 1)
        self.assertIn('no git executable is installed', result.stdout)

    def test_a_git_checkout_still_holds_every_tracked_file_to_the_manifest(self):
        root = self.release({'a.txt': 'one'})
        self.run_tool(root, 'make-manifest.py')
        (root / 'untracked-notes.txt').write_text('local')
        result = self.run_tool(root, 'verify-release.py')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('every tracked file is listed', result.stdout)

    @staticmethod
    def _manifest_untracked_files(repo):
        ls = subprocess.run(['git', '-C', str(repo), 'ls-files', '-z'], capture_output=True, text=True)
        if ls.returncode != 0:
            return None
        tracked = {t for t in ls.stdout.split('\0') if t}
        dirty = subprocess.run(['git', '-C', str(repo), 'status', '--porcelain', '--', 'SHA256SUMS'],
                               capture_output=True, text=True)
        head = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True)
        manifest_commit = subprocess.run(
            ['git', '-C', str(repo), 'log', '--first-parent', '-n', '1', '--format=%H', '--', 'SHA256SUMS'],
            capture_output=True, text=True,
        )
        if (dirty.returncode == 0 and not dirty.stdout.strip()
                and head.returncode == 0 and manifest_commit.returncode == 0
                and manifest_commit.stdout.strip() and manifest_commit.stdout.strip() != head.stdout.strip()):
            tree = subprocess.run(
                ['git', '-C', str(repo), 'ls-tree', '-r', '-z', '--name-only', manifest_commit.stdout.strip()],
                capture_output=True, text=True,
            )
            if tree.returncode == 0:
                tracked = {t for t in tree.stdout.split('\0') if t}
        listed = {l.split('  ', 1)[1] for l in (repo / 'SHA256SUMS').read_text().splitlines() if '  ' in l}
        return sorted(listed - tracked)

    def test_this_checkout_lists_only_tracked_files(self):
        untracked = self._manifest_untracked_files(ROOT)
        if untracked is None:
            self.skipTest('not a git checkout')
        self.assertEqual(untracked, [], 'the manifest lists files git does not track')

    def test_checkout_manifest_check_tracks_manifest_commit_for_source_only_deletions(self):
        root = self.release({'a.txt': 'one', 'old.txt': 'two'})
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        support.git(root, 'add', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'manifest')
        self.assertEqual(self._manifest_untracked_files(root), [])

        # Source-only deletion: SHA256SUMS is carried unchanged from the manifest commit.
        support.git(root, 'rm', '-q', 'old.txt')
        support.git(root, 'commit', '-q', '-m', 'delete old.txt without touching manifest')
        self.assertEqual(self._manifest_untracked_files(root), [])

        # Dirty SHA256SUMS listing an untracked file fails against current git ls-files.
        manifest = root / 'SHA256SUMS'
        manifest.write_text(manifest.read_text() + ('0' * 64) + '  untracked.txt\n')
        self.assertEqual(self._manifest_untracked_files(root), ['old.txt', 'untracked.txt'])

        # Post-metadata HEAD touching SHA256SUMS also fails on any untracked entry.
        support.git(root, 'add', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'bad manifest')
        self.assertEqual(self._manifest_untracked_files(root), ['old.txt', 'untracked.txt'])

        # Regenerating SHA256SUMS at HEAD passes exact tracked-file verification.
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        support.git(root, 'add', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'clean manifest')
        self.assertEqual(self._manifest_untracked_files(root), [])

        # Merge importing SHA256SUMS from second parent after first parent deleted a file
        # changes SHA256SUMS relative to first parent, so the exact index check still rejects it.
        merge_root = self.release({'a.txt': 'one', 'old.txt': 'two'})
        self.assertEqual(self.run_tool(merge_root, 'make-manifest.py').returncode, 0)
        support.git(merge_root, 'add', 'SHA256SUMS')
        support.git(merge_root, 'commit', '-q', '-m', 'manifest')
        base_branch = support.git(merge_root, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
        support.git(merge_root, 'checkout', '-q', '-b', 'second')
        (merge_root / 'a.txt').write_text('updated')
        self.assertEqual(self.run_tool(merge_root, 'make-manifest.py').returncode, 0)
        support.git(merge_root, 'add', 'a.txt', 'SHA256SUMS')
        support.git(merge_root, 'commit', '-q', '-m', 'update manifest with old.txt still tracked')
        support.git(merge_root, 'checkout', '-q', base_branch)
        support.git(merge_root, 'rm', '-q', 'old.txt')
        support.git(merge_root, 'commit', '-q', '-m', 'delete old.txt without touching manifest')
        support.git(merge_root, 'merge', '-q', '--no-edit', 'second')
        self.assertEqual(self._manifest_untracked_files(merge_root), ['old.txt'])

    def test_make_manifest_refuses_unfinished_merge_and_leaves_sha256sums_unchanged(self):
        root = self.release({'a.txt': 'base\n', 'b.txt': 'keep\n'})
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        support.git(root, 'add', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'base manifest')
        base_branch = support.git(root, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()

        support.git(root, 'checkout', '-q', '-b', 'side')
        (root / 'a.txt').write_text('side\n')
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        support.git(root, 'add', 'a.txt', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'side change')

        support.git(root, 'checkout', '-q', base_branch)
        (root / 'a.txt').write_text('main\n')
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        support.git(root, 'add', 'a.txt', 'SHA256SUMS')
        support.git(root, 'commit', '-q', '-m', 'main change')
        before = (root / 'SHA256SUMS').read_text()

        # Both SHA256SUMS and a.txt are unmerged: refused, names a.txt, leaves SHA256SUMS as it is.
        merge = subprocess.run(
            ['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             'merge', '--no-edit', 'side'],
            capture_output=True, text=True,
        )
        self.assertEqual(merge.returncode, 1, merge.stdout + merge.stderr)
        self.assertIn('CONFLICT', merge.stdout + merge.stderr)
        unmerged_now = support.git(root, 'ls-files', '-u').stdout
        self.assertIn('\ta.txt\n', unmerged_now)
        self.assertIn('\tSHA256SUMS\n', unmerged_now)
        before_conflict = (root / 'SHA256SUMS').read_text()

        result = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('unmerged', result.stdout.lower())
        self.assertIn('a.txt', result.stdout)
        self.assertEqual((root / 'SHA256SUMS').read_text(), before_conflict)

        # Resolve a.txt while leaving SHA256SUMS unmerged: make-manifest succeeds and drops all 3 SHA256SUMS entries.
        (root / 'a.txt').write_text('resolved\n')
        support.git(root, 'add', 'a.txt')
        resolved = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(resolved.returncode, 0, resolved.stdout + resolved.stderr)
        paths = [line.split('  ', 1)[1] for line in (root / 'SHA256SUMS').read_text().splitlines()]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertNotIn('SHA256SUMS', paths)
        self.assertNotEqual((root / 'SHA256SUMS').read_text(), before)
        self.assertEqual(self.run_tool(root, 'verify-release.py').returncode, 0)

    def test_make_manifest_refuses_duplicate_paths_and_verify_release_rejects_doubled_path(self):
        root = self.release({'a.txt': 'one\n'})
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        sums = root / 'SHA256SUMS'
        before = sums.read_text()

        # Verify-release refuses a doubled path in SHA256SUMS.
        first_line = before.splitlines()[0]
        sums.write_text(before + first_line + '\n')
        bad = self.run_tool(root, 'verify-release.py')
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn(first_line.split('  ', 1)[1], bad.stdout)
        sums.write_text(before)

        # make-manifest refuses to write if git ls-files reports a duplicate path.
        import importlib.util
        spec = importlib.util.spec_from_file_location('make_manifest_dup_test', root / 'tools/make-manifest.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        def fake_run(cmd, **_kwargs):
            if '-u' in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout='a.txt\0a.txt\0', stderr='')

        out = io.StringIO()
        with patch.object(mod.subprocess, 'run', side_effect=fake_run), redirect_stdout(out):
            rc = mod.main()
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn('duplicate', out.getvalue().lower())
        self.assertEqual(sums.read_text(), before)


class ManifestSafetyTests(links.LinkFixture):
    """Check both manifest tools on checkouts and unpacked archives."""

    def test_root_link_round_trip(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.manifest(repo, 'make-manifest', 0)
        sums = repo / 'SHA256SUMS'
        self.assertIn(links.LINK_HASH + '  CLAUDE.md', sums.read_text().splitlines())
        self.manifest(repo, 'verify-release', 0)
        git(repo, 'add', 'SHA256SUMS')
        git(repo, 'commit', '-qm', 'record manifest')
        tree = repo.parent / 'tree'
        pt.materialize(repo, git(repo, 'rev-parse', 'HEAD').stdout.strip(), tree, as_root=False)
        self.manifest(tree, 'verify-release', 0)
        sums.write_text(sums.read_text().replace(links.LINK_HASH, hashlib.sha256(b'rules\n').hexdigest()))
        self.manifest(repo, 'verify-release', 1)

    def test_link_line_must_be_unique_and_canonical(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.manifest(repo, 'make-manifest', 0)
        sums = repo / 'SHA256SUMS'
        original = sums.read_text()
        for alias in ('CLAUDE.md', './CLAUDE.md', 'CLAUDE.md/'):
            with self.subTest(alias=alias):
                sums.write_text(original + links.LINK_HASH + '  ' + alias + '\n')
                self.manifest(repo, 'verify-release', 1)

    def test_regular_file_cannot_claim_the_link_digest(self):
        repo = self.make_repo({'CLAUDE.md': 'symlink\0AGENTS.md'})
        (repo / 'SHA256SUMS').write_text(links.LINK_HASH + '  CLAUDE.md\n')
        self.manifest(repo, 'verify-release', 1)
        self.manifest(repo, 'make-manifest', 1)

    def test_legacy_regular_file(self):
        repo = self.make_repo({'CLAUDE.md': '@AGENTS.md\n', 'AGENTS.md': 'rules\n'})
        self.manifest(repo, 'make-manifest', 0)
        self.manifest(repo, 'verify-release', 0)

    def test_manifest_cannot_itself_be_a_link(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'})
        other = repo.parent / 'other'
        other.write_text(hashlib.sha256(b'rules\n').hexdigest() + '  AGENTS.md\n')
        (repo / 'SHA256SUMS').symlink_to(other)
        self.manifest(repo, 'verify-release', 1)
        other.write_text('keep\n')
        self.manifest(repo, 'make-manifest', 1)
        self.assertEqual(other.read_text(), 'keep\n')

    def test_manifest_write_does_not_overwrite_a_hard_link(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'})
        other = repo.parent / 'other'
        other.write_text('keep\n')
        os.link(other, repo / 'SHA256SUMS')
        self.manifest(repo, 'make-manifest', 0)
        self.assertEqual(other.read_text(), 'keep\n')

    def test_manifest_refuses_symlinked_parent(self):
        repo = self.make_repo({'docs/file': 'text\n'})
        self.manifest(repo, 'make-manifest', 0)
        (repo / 'docs').rename(repo.parent / 'outside')
        (repo / 'docs').symlink_to('../outside')
        self.manifest(repo, 'verify-release', 1)
        self.manifest(repo, 'make-manifest', 1)

    def test_symlinked_git_marker_is_refused(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'})
        self.manifest(repo, 'make-manifest', 0)
        (repo / '.git').rename(repo.parent / 'metadata')
        (repo / '.git').symlink_to('../metadata')
        self.manifest(repo, 'verify-release', 1)
        self.manifest(repo, 'make-manifest', 1)

    def cut_tree(self):
        tree = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tree / 'VERSION').write_text('0.6.631\n')
        (tree / 'RELEASE.json').write_text('{"version":"0.6.631"}\n')
        (tree / 'AGENTS.md').write_text('rules\n')
        (tree / 'CLAUDE.md').symlink_to('AGENTS.md')
        tool('build-release')._write_sha256sums(tree)
        return tree

    def test_cut_refuses_missing_link(self):
        tree = self.cut_tree()
        (tree / 'CLAUDE.md').unlink()
        self.manifest(tree, 'verify-release', 1)

    def test_cut_refuses_unlisted_regular_file(self):
        tree = self.cut_tree()
        (tree / 'CLAUDE.md').unlink()
        (tree / 'CLAUDE.md').write_text('rules\n')
        self.manifest(tree, 'verify-release', 1)

    def test_cut_checks_unlisted_link_target(self):
        tree = self.cut_tree()
        (tree / 'CLAUDE.md').unlink()
        (tree / 'CLAUDE.md').symlink_to('./AGENTS.md')
        self.manifest(tree, 'verify-release', 1)

    def test_unlisted_link_requires_cut_metadata(self):
        tree = self.cut_tree()
        (tree / 'RELEASE.json').unlink()
        tool('build-release')._write_sha256sums(tree)
        self.manifest(tree, 'verify-release', 1)

    def test_archive_classifies_links_without_looking_up_targets(self):
        for name in ('docs', '__pycache__'):
            with self.subTest(name=name):
                tree = self.cut_tree()
                (tree / name).symlink_to('.')
                real_stat = os.stat
                calls = []

                def observe(path, *args, **kwargs):
                    if path == name or path == tree / name:
                        calls.append((kwargs.get('dir_fd'), kwargs.get('follow_symlinks', True)))
                    return real_stat(path, *args, **kwargs)

                with patch.object(os, 'stat', observe), patch.object(os, 'walk', side_effect=AssertionError('follows links to classify')):
                    self.manifest(tree, 'verify-release', 1)
                self.assertTrue(calls)
                self.assertTrue(all(fd is not None and not follow for fd, follow in calls))

    def test_no_follow_at_open_for_directories_caches_and_files(self):
        for name in ('docs', '__pycache__', 'SHA256SUMS', 'AGENTS.md'):
            with self.subTest(name=name):
                tree = self.cut_tree()
                entry = tree / name
                if name in ('docs', '__pycache__'):
                    entry.mkdir()
                real_open = os.open
                seen = []

                def replace_at_open(path, flags, *args, **kwargs):
                    if path == name and not seen:
                        seen.append(path)
                        self.assertIsNotNone(kwargs.get('dir_fd'))
                        self.assertTrue(flags & os.O_NOFOLLOW)
                        entry.rename(tree / 'original')
                        entry.symlink_to('original')
                    return real_open(path, flags, *args, **kwargs)

                with patch.object(os, 'open', replace_at_open):
                    self.manifest(tree, 'verify-release', 1)
                self.assertEqual(seen, [name])

    def test_archive_keeps_the_enumerated_parent_open(self):
        tree = self.cut_tree()
        docs = tree / 'docs'
        docs.mkdir()
        (docs / 'guide').write_text('guide')
        tool('build-release')._write_sha256sums(tree)
        real_list, real_stat = os.listdir, os.stat
        inspected = []

        def replace_parent(fd):
            names = real_list(fd)
            if names == ['guide']:
                docs.rename(tree / 'original')
                docs.symlink_to('original')
            return names

        def observe(path, *args, **kwargs):
            if path == 'guide' and docs.is_symlink():
                inspected.append(os.path.samestat(os.fstat(kwargs['dir_fd']), real_stat(tree / 'original')))
            return real_stat(path, *args, **kwargs)

        with patch.object(os, 'listdir', replace_parent), patch.object(os, 'stat', observe):
            self.manifest(tree, 'verify-release', 1)
        self.assertEqual(inspected, [True])

    def test_archive_rechecks_manifest_type_during_enumeration(self):
        tree = self.cut_tree()
        real_list = os.listdir

        def replace_manifest(fd):
            names = real_list(fd)
            if 'SHA256SUMS' in names:
                (tree / 'SHA256SUMS').unlink()
                (tree / 'SHA256SUMS').symlink_to('AGENTS.md')
            return names

        with patch.object(os, 'listdir', replace_manifest):
            self.manifest(tree, 'verify-release', 1)

    def test_manifest_output_is_created_exclusively_in_the_open_root(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'})
        real_open = os.open
        created = []

        def observe(path, flags, *args, **kwargs):
            if flags & os.O_CREAT:
                self.assertTrue(flags & os.O_EXCL)
                self.assertTrue(os.path.samestat(os.fstat(kwargs['dir_fd']), repo.stat()))
                created.append(path)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', observe):
            self.manifest(repo, 'make-manifest', 0)
        self.assertEqual(len(created), 1)
        self.assertFalse((repo / created[0]).exists())


class SecretScanTests(unittest.TestCase):
    def test_a_private_key_or_live_token_is_found_and_not_printed(self):
        secrets = tool('check-secrets')
        key = '-----BEGIN OPENSSH ' + 'PRIVATE KEY-----'
        token = 'ghp_' + 'a' * 36
        for text in (key, 'token=' + token):
            with self.subTest(text=text[:12]):
                self.assertTrue(any(p.search(text) for p in secrets.PATTERNS))

    def test_the_only_exemption_is_the_redaction_test(self):
        self.assertEqual(tool('check-secrets').EXEMPT, {'tests/test_redact.py'})

    def scan_binary(self, name, data, pins):
        scanner = tool('check-secrets')
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            output = io.StringIO()
            with (patch.object(scanner, 'ROOT', root),
                  patch.object(scanner, 'tracked_files', return_value=[name]),
                  patch.object(scanner, 'PINNED_BINARIES', pins, create=True),
                  redirect_stdout(output)):
                result = scanner.main()
            return result, output.getvalue()

    @staticmethod
    def png_text(kind, payload):
        def chunk(label, data):
            return struct.pack('>I', len(data)) + label + data + struct.pack('>I', zlib.crc32(label + data))

        header = struct.pack('>IIBBBBB', 1, 1, 8, 0, 0, 0, 0)
        return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(kind, payload)
                + chunk(b'IDAT', zlib.compress(b'\0\0')) + chunk(b'IEND', b''))

    @staticmethod
    def workbook(name, content):
        stream = io.BytesIO()
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr(name, content)
        return stream.getvalue()

    @staticmethod
    def woff2(*, signature=b'wOF2', flavor=b'\x00\x01\x00\x00', num_tables=1, reserved=0,
              tables=None, total_sfnt=None, payload=b'\x1b\x00\x00\x00', pad=None,
              meta=(0, 0, 0), priv=(0, 0), length=None, extra=b''):
        def uint128(value):
            out = [value & 0x7F]
            value >>= 7
            while value:
                out.append((value & 0x7F) | 0x80)
                value >>= 7
            return bytes(reversed(out))

        if tables is None:
            tables = [(1, 0, 54, None)]  # known tag index 1 = head, origLength 54
        directory = bytearray()
        computed_sfnt = 12 + 16 * num_tables
        for entry in tables:
            tag_or_idx, transform_ver, orig_len, trans_len = entry
            if isinstance(tag_or_idx, bytes):
                directory.append(((transform_ver & 0x03) << 6) | 63)
                directory.extend(tag_or_idx)
            else:
                directory.append(((transform_ver & 0x03) << 6) | (tag_or_idx & 0x3F))
            directory.extend(uint128(orig_len))
            if trans_len is not None:
                directory.extend(uint128(trans_len))
            computed_sfnt += (orig_len + 3) & ~3
        if total_sfnt is None:
            total_sfnt = computed_sfnt
        if pad is None:
            pad_len = (4 - ((48 + len(directory) + len(payload)) % 4)) % 4
            pad = b'\x00' * pad_len
        body = bytes(directory) + payload + pad + extra
        total_len = 48 + len(body) if length is None else length
        header = struct.pack(
            '>4s4sIHHIIHHIIIII',
            signature, flavor, total_len, num_tables, reserved,
            total_sfnt, len(payload), 1, 0, meta[0], meta[1], meta[2], priv[0], priv[1],
        )
        return header + body

    def test_another_binary_is_still_refused(self):
        for name, data in (('kit/extra.png', b'\x89PNG'),
                           ('kit/browser/ui/static/fonts/extra.woff2', self.woff2())):
            with self.subTest(name=name):
                result, output = self.scan_binary(name, data, {})
                self.assertEqual(result, 1)
                self.assertIn('unexpected binary file', output)

    def test_intact_pinned_binaries_are_scanned_and_accepted(self):
        for name, data in (('kit/pinned.png', self.png_text(b'tEXt', b'Comment\0Fixture')),
                           ('kit/template.xlsx', self.workbook('_rels/.rels', '<Relationships/>')),
                           ('kit/font.woff2', self.woff2())):
            with self.subTest(name=name):
                result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
                self.assertEqual(result, 0, output)
                self.assertIn('1 pinned binaries scanned', output)

    def test_one_changed_byte_at_a_pinned_path_is_refused(self):
        for name, original in (('kit/pinned.png', self.png_text(b'tEXt', b'Comment\0Fixture')),
                               ('kit/font.woff2', self.woff2())):
            with self.subTest(name=name):
                actual = original[:-1] + bytes([original[-1] ^ 1])
                result, output = self.scan_binary(name, actual, {name: hashlib.sha256(original).hexdigest()})
                self.assertEqual(result, 1)
                self.assertIn('pinned binary digest differs', output)

    def test_renamed_identical_pinned_binary_is_refused(self):
        real_png = self.png_text(b'tEXt', b'Comment\0Fixture')
        real_woff2 = (ROOT / 'kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2').read_bytes()
        for pinned_name, moved_name, data in (
            ('tests/fixtures/sample.png',
             'tests/fixtures/renamed-copy.png',
             real_png),
            ('kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2',
             'kit/browser/ui/static/fonts/Renamed.woff2',
             real_woff2),
            ('kit/font.woff2', 'kit/renamed-ascii.woff2', self.woff2()),
        ):
            with self.subTest(moved=moved_name):
                pins = {pinned_name: hashlib.sha256(data).hexdigest()}
                result, output = self.scan_binary(moved_name, data, pins)
                self.assertEqual(result, 1)
                self.assertIn('unexpected binary file', output)

    def test_unsupported_or_malformed_woff2_is_refused_with_fixed_diagnostics(self):
        name = 'kit/font.woff2'
        # Leading-zero UIntBase128 (0x80 0x01) in origLength is forbidden by WOFF2.
        bad_u128_body = bytes([1, 0x80, 0x01]) + b'\x1b\x00\x00\x00'
        bad_u128_pad = b'\x00' * ((4 - ((48 + len(bad_u128_body)) % 4)) % 4)
        bad_u128 = struct.pack(
            '>4s4sIHHIIHHIIIII',
            b'wOF2', b'\x00\x01\x00\x00', 48 + len(bad_u128_body) + len(bad_u128_pad),
            1, 0, 12 + 16 + 4, 4, 1, 0, 0, 0, 0, 0, 0,
        ) + bad_u128_body + bad_u128_pad

        cases = (
            ('bad_magic', self.woff2(signature=b'wOFF'), 'invalid pinned binary'),
            ('ttc_flavor', self.woff2(flavor=b'ttcf'), 'invalid pinned binary'),
            ('truncated_header', b'wOF2' + b'\x00' * 12, 'invalid pinned binary'),
            ('reserved_nonzero', self.woff2(reserved=1), 'invalid pinned binary'),
            ('zero_tables', self.woff2(num_tables=0, tables=[], total_sfnt=12), 'invalid pinned binary'),
            ('length_mismatch', self.woff2(length=999), 'invalid pinned binary'),
            ('sfnt_mismatch', self.woff2(total_sfnt=999), 'invalid pinned binary'),
            ('trailing_bytes', self.woff2(extra=b'\x00\x00\x00\x00'), 'invalid pinned binary'),
            ('nonzero_padding', self.woff2(payload=b'\x1b\x00', pad=b'\x01'), 'invalid pinned binary'),
            ('bad_uintbase128', bad_u128, 'invalid pinned binary'),
            ('bad_transform', self.woff2(tables=[(1, 1, 54, None)]), 'invalid pinned binary'),
            ('unpaired_glyf', self.woff2(tables=[(10, 0, 64, 32)]), 'invalid pinned binary'),
            ('nonzero_loca_transform', self.woff2(num_tables=2, tables=[(10, 0, 64, 32), (11, 0, 16, 4)]),
             'invalid pinned binary'),
            ('duplicate_table', self.woff2(num_tables=2, tables=[(1, 0, 54, None), (1, 0, 54, None)]),
             'invalid pinned binary'),
            ('metadata_payload', self.woff2(meta=(64, 16, 32)), 'unexpected WOFF2 payload'),
            ('private_payload', self.woff2(priv=(64, 16)), 'unexpected WOFF2 payload'),
            ('svg_table', self.woff2(tables=[(36, 0, 64, None)]), 'unexpected WOFF2 payload'),
            ('nested_zip', self.woff2(payload=self.workbook('a.txt', 'x')), 'unexpected WOFF2 payload'),
        )
        for label, data, expected_msg in cases:
            with self.subTest(label=label):
                result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
                self.assertEqual(result, 1, output)
                self.assertIn(expected_msg, output)

    def test_unsupported_pinned_binary_extension_is_refused(self):
        data = b'\x00\x01\x00\x00' + b'\x00' * 32
        for name in ('kit/font.ttf', 'kit/font.woff', 'kit/blob.bin'):
            with self.subTest(name=name):
                result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
                self.assertEqual(result, 1)
                self.assertIn('unsupported pinned binary', output)

    def test_secret_inside_pinned_woff2_bytes_is_detected_without_leaking(self):
        name = 'kit/font.woff2'
        token = b'ghp_' + b'a' * 36
        data = self.woff2(payload=token)
        result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
        self.assertEqual(result, 1)
        self.assertIn('looks like a secret', output)
        self.assertNotIn(token.decode(), output)

    def test_malformed_png_and_pinned_symlink_are_refused(self):
        name = 'kit/pinned.png'
        bad_png = self.png_text(b'tEXt', b'Comment\0Fixture')[:-1] + b'\xff'
        result, output = self.scan_binary(name, bad_png, {name: hashlib.sha256(bad_png).hexdigest()})
        self.assertEqual(result, 1)
        self.assertIn('invalid pinned binary', output)

        scanner = tool('check-secrets')
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            target = root / 'target.png'
            data = self.png_text(b'tEXt', b'Comment\0Fixture')
            target.write_bytes(data)
            link = root / name
            link.parent.mkdir(parents=True)
            link.symlink_to(target)
            output = io.StringIO()
            with (patch.object(scanner, 'ROOT', root),
                  patch.object(scanner, 'tracked_files', return_value=[name]),
                  patch.object(scanner, 'PINNED_BINARIES', {name: hashlib.sha256(data).hexdigest()}, create=True),
                  redirect_stdout(output)):
                result = scanner.main()
            self.assertEqual(result, 1)
            self.assertIn('unexpected symlink', output.getvalue())

    def test_agent_map_asset_pins_match_reviewed_digests_and_scan_clean(self):
        scanner = tool('check-secrets')
        font_rel = 'kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2'
        font_sha = 'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792'
        self.assertEqual(scanner.PINNED_BINARIES.get(font_rel), font_sha)
        self.assertIsNone(scanner.scan_pinned_binary(ROOT / font_rel, font_sha))

    def test_secret_in_each_png_text_chunk_is_detected(self):
        name = 'kit/pinned.png'
        token = b'ghp_' + b'a' * 36
        for kind, payload in ((b'tEXt', b'Comment\0' + token),
                              (b'zTXt', b'Comment\0\0' + zlib.compress(token)),
                              (b'iTXt', b'Comment\0\1\0en\0Description\0' + zlib.compress(token)),
                              (b'iTXt', b'Comment\0\0\0en\0Description\0' + token)):
            with self.subTest(kind=kind, compressed=token not in payload):
                data = self.png_text(kind, payload)
                result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
                self.assertEqual(result, 1)
                self.assertIn('looks like a secret', output)
                self.assertNotIn(token.decode(), output)

    def test_secret_in_a_compressed_workbook_member_is_detected(self):
        name = 'kit/template.xlsx'
        token = 'ghp_' + 'a' * 36
        data = self.workbook('xl/sharedStrings.xml', '<t>' + token + '</t>')
        self.assertNotIn(token.encode(), data)
        result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
        self.assertEqual(result, 1)
        self.assertIn('looks like a secret', output)
        self.assertNotIn(token, output)

    def test_a_workbook_with_macros_or_nested_archives_is_refused(self):
        name = 'kit/template.xlsx'
        nested = self.workbook('nested.txt', 'fixture')
        for member, payload in (('xl/vbaProject.bin', b'fixture'), ('xl/nested.zip', nested),
                                ('xl/disguised.xml', nested)):
            with self.subTest(member=member):
                data = self.workbook(member, payload)
                result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
                self.assertEqual(result, 1)
                self.assertIn('unexpected workbook member', output)

    def test_a_workbook_directory_entry_cannot_hide_a_payload(self):
        name = 'kit/template.xlsx'
        data = self.workbook('xl/hidden/', self.workbook('nested.txt', 'fixture'))
        result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
        self.assertEqual(result, 1)
        self.assertIn('unexpected workbook member', output)

    def test_xml_macro_workbook_declarations_and_relationships_are_refused(self):
        name = 'kit/template.xlsx'
        for member, payload in (
            ('[Content_Types].xml', '<Types><Override ContentType="application/vnd.ms-excel.sheet.macroEnabled.main+xml"/></Types>'),
            ('[Content_Types].xml', '<Types><Override ContentType="application/vnd.ms-excel.macrosheet+xml"/></Types>'),
            ('xl/_rels/workbook.xml.rels', '<Relationships><Relationship Type="http://schemas.microsoft.com/office/2006/relationships/xlMacro&#83;heet"/></Relationships>'),
            ('xl/macrosheets/sheet1.xml', '<worksheet/>'),
            ('xl/hidden.xml', '<macrosheet/>'),
        ):
            with self.subTest(member=member, declaration=payload):
                data = self.workbook(member, payload)
                result, output = self.scan_binary(name, data, {name: hashlib.sha256(data).hexdigest()})
                self.assertEqual(result, 1)
                self.assertIn('unexpected workbook member', output)


class ReleaseFocusSelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tests = self.root / 'tests'
        self.tests.mkdir()
        for name in ('test_tools', 'test_cli', 'test_docs', 'test_inventory', 'test_browser_ui_s0',
                     'test_browser_ui_releases', 'test_om_board', 'test_browser_ui_topbar_more'):
            (self.tests / f'{name}.py').touch()

    def test_release_focus_unions_file_readers_imports_and_test_helpers(self):
        from om_ci_plan import release_focus_modules

        (self.tests / 'fixture_reader.py').write_text("INPUT = 'kit/browser/ui/static/widget.js'\n")
        (self.tests / 'test_helper_reader.py').write_text("import fixture_reader\n")
        (self.tests / 'test_direct.py').write_text(
            "from om_work import projection\nINPUT = '../ui/static/widget.js'\n")
        (self.tests / 'test_similar_name.py').write_text("INPUT = 'old-widget.js'\n")
        (self.tests / 'fixture_guide.py').write_text('"""Example: open widget.js."""\n')
        (self.tests / 'test_guide_reader.py').write_text("import fixture_guide\n")
        (self.tests / 'test_changed.py').touch()
        paths = ['kit/browser/ui/static/widget.js', 'kit/lib/om_work/projection.py', 'tests/test_changed.py']
        self.assertEqual(release_focus_modules(self.root, paths), [
            'test_browser_ui_releases', 'test_browser_ui_s0', 'test_browser_ui_topbar_more',
            'test_changed', 'test_cli', 'test_direct', 'test_docs', 'test_helper_reader',
            'test_inventory', 'test_om_board', 'test_tools',
        ])
        self.assertEqual(release_focus_modules(self.root, paths, narrow=True), [
            'test_changed', 'test_cli', 'test_direct', 'test_docs', 'test_inventory', 'test_tools',
        ])
        self.assertIn('test_direct', release_focus_modules(
            self.root, ['kit/lib/om_work/projection.py'], narrow=True))

    def test_release_focus_refuses_an_unknown_required_module(self):
        from om_ci_plan import release_focus_modules

        (self.tests / 'test_browser_ui_s0.py').unlink()
        with self.assertRaisesRegex(ValueError, '^Unknown test modules: test_browser_ui_s0$'):
            release_focus_modules(self.root, [])
        (self.tests / 'test_cli.py').unlink()
        with self.assertRaisesRegex(ValueError, '^Unknown test modules: test_cli$'):
            release_focus_modules(self.root, [], narrow=True)

    def test_release_focus_follows_fixtures_exported_by_other_test_modules(self):
        from om_ci_plan import release_focus_modules

        (self.tests / 'test_orders.py').write_text("import om_orders\n")
        (self.tests / 'test_item_tags.py').write_text("import test_orders as fixture\n")
        (self.tests / 'test_shipment.py').write_text("import test_item_tags as fixture\n")
        paths = ['kit/lib/om_orders.py']
        wide = release_focus_modules(self.root, paths)
        self.assertIn('test_orders', wide)
        self.assertIn('test_item_tags', wide)
        self.assertIn('test_shipment', wide)
        narrow = release_focus_modules(self.root, paths, narrow=True)
        self.assertIn('test_orders', narrow)
        self.assertNotIn('test_item_tags', narrow)
        self.assertNotIn('test_shipment', narrow)


class DeliveryPolicyTests(unittest.TestCase):
    def test_refuses_missing_invalid_and_capacity_increasing_policy(self):
        from om_delivery_policy import read_policy

        reviewed = read_policy()
        with tempfile.TemporaryDirectory() as directory:
            candidate = pathlib.Path(directory) / 'delivery-policy.json'
            with self.assertRaises(FileNotFoundError):
                read_policy(candidate)
            for key, value in (('train_gate_jobs', 13), ('train_gate_jobs', True), ('whole_suite_gate_count', 2),
                               ('train_chromium_jobs', 6), ('host_memory_floor_gib', 11), ('pod_total_cap', 25),
                               ('pod_review_cap', 7),
                               ('coordinator_focus_locked_jobs', 3),
                               ('train_chromium_jobs', 0)):
                with self.subTest(key=key, value=value):
                    candidate.write_text(json.dumps({**reviewed, key: value}))
                    with self.assertRaises(ValueError):
                        read_policy(candidate)
            # The value before #1340: an update or a return to it never leaves an unreadable policy.
            candidate.write_text(json.dumps({**reviewed, 'train_chromium_jobs': 4}))
            self.assertEqual(read_policy(candidate)['train_chromium_jobs'], 4)
            for retired in ('hosted_nightly_cron', 'hosted_weekly_cron', 'hosted_shard_seconds', 'hosted_max_shards',
                            'train_focus_jobs', 'train_focus_jobs_free', 'pin_jobs', 'coordinator_initial_cap',
                            'coordinator_staged_cap', 'coordinator_step', 'stage_healthy_gates', 'slowdown_window_gates',
                            'slowdown_percent_of_baseline', 'pressure_calibration_gates', 'pressure_concurrent_gates'):
                self.assertNotIn(retired, reviewed)
                with self.subTest(retired=retired):
                    candidate.write_text(json.dumps({**reviewed, retired: '17 4 * * 1'}))
                    loaded = read_policy(candidate)
                    self.assertNotIn(retired, loaded)
            candidate.write_text(json.dumps({**reviewed, 'unknown_key': 1}))
            with self.assertRaisesRegex(ValueError, 'schema'):
                read_policy(candidate)
            del reviewed['host_memory_floor_gib']
            candidate.write_text(json.dumps(reviewed))
            with self.assertRaisesRegex(ValueError, 'schema'):
                read_policy(candidate)
            candidate.write_text('{"train_gate_jobs": 12, "train_gate_jobs": 13}')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                read_policy(candidate)

    def test_pod_drift_uses_effective_caps_and_leaves_owner_settings_alone(self):
        from om_delivery_policy import pod_capacity_drift, read_policy

        policy = read_policy()
        config = {'status': 'ok', 'max_active_workers': 24, 'merge_authorization': 'person',
                  'max_active_workers_by_role': {'implement': 16, 'review': 8, 'investigate': 2}}
        original = json.dumps(config)
        self.assertEqual(pod_capacity_drift(policy, config), '')
        self.assertEqual(json.dumps(config), original)
        del config['max_active_workers_by_role']['review']
        config['max_active_workers'] = 30
        self.assertEqual(pod_capacity_drift(policy, config),
                         'total cap is 30 (reviewed 24), review cap is unavailable (reviewed 8)')
        self.assertIn('unavailable', pod_capacity_drift(policy, {'status': 'invalid'}))

    def test_installed_pod_readback_refuses_oversized_output(self):
        import om_release

        noisy = [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"x" * 3_000_000)']
        with (patch.object(om_release.inst, 'DEST', ROOT / 'kit'),
              patch.object(om_release, 'as_owner', return_value=noisy)):
            self.assertEqual(om_release.installed_pod_capacity_drift(), 'Effective Pod configuration unavailable')

    def test_guide_numbers_match_the_policy_and_no_github_workflow_exists(self):
        import yaml
        from om_delivery_policy import read_policy

        policy = read_policy()
        workflows = ROOT / '.github/workflows'
        names = {p.name for p in workflows.glob('*.y*ml')}
        self.assertTrue({'main.yml', 'pr.yml'} <= names, names)
        self.assertEqual(names, {'main.yml', 'pr.yml', 'cut-release.yml', 'ship-release.yml', 'pages.yml'})
        main_wf = yaml.safe_load((workflows / 'main.yml').read_text())
        pr_wf = yaml.safe_load((workflows / 'pr.yml').read_text())
        self.assertEqual(main_wf.get('permissions'), {'contents': 'read'})
        self.assertEqual(pr_wf.get('permissions'), {'contents': 'read'})
        self.assertIs(main_wf.get('concurrency', {}).get('cancel-in-progress'), False)
        self.assertIn('[1,2,3,4,5,6,7,8]', str(main_wf['jobs']['tests']['strategy']['matrix']['part']))
        self.assertIn("'--jobs', '4'", (workflows / 'main.yml').read_text())
        self.assertEqual(pr_wf['jobs']['checks'].get('uses'), './.github/workflows/main.yml')
        self.assertEqual(pr_wf['jobs']['verify'].get('name'), 'PR checks passed')
        reserve = policy['min_free_build_slots']
        pod_caps = '/'.join(str(policy[f'pod_{kind}_cap']) for kind in ('total', 'build', 'review'))
        phrases = {
            'AGENTS.md': (f"`--jobs {policy['coordinator_focus_jobs']}` at most",
                          f"`--jobs {policy['coordinator_focus_locked_jobs']}` at most"),
            'docs/run/ADMIN.md': (f'{reserve} free Pod build',
                                  f'caps are {pod_caps}', f"at least {policy['host_memory_floor_gib']} GiB",
                                  f"at least {policy['workload_memory_floor_gib']} GiB of headroom"),
            'docs/agents/MODEL-STRATEGY.md': (f'`>= {reserve}` free build slots',),
        }
        for path, expected in phrases.items():
            guide = (ROOT / path).read_text()
            for phrase in expected:
                with self.subTest(path=path, phrase=phrase):
                    self.assertIn(phrase, guide)


class ParallelSuiteTests(unittest.TestCase):
    """tools/run-tests.py and tools/ci-plan.py: the suite in units and the tests a change needs."""

    def test_every_module_that_starts_chromium_is_on_the_runners_list(self):
        """A module missing from the list runs outside the gate's browser limit (#1319)."""
        starts = re.compile(r'chromium\.launch\(|\bchromium_reason\(')
        found = {path.stem for path in (ROOT / 'tests').glob('test_*.py')
                 if path.name != 'test_tools.py' and starts.search(path.read_text())}
        self.assertIn('test_browser_ui_panels', found)
        self.assertEqual(found - tool('run-tests').CHROMIUM_MODULES, set())

    def test_chromium_cap_keeps_other_worker_slots_available(self):
        runner = tool('run-tests')
        units = [
            ('browser part', ['test_site_routes.SiteRoutesChromiumTests.test_example']),
            ('browser module', ['test_browser_ui_panels']),
            ('ordinary module', ['test_docs']),
        ]
        admitted = []

        def record_submission(_run, unit):
            future = Future()
            future.set_result(unit[0])
            admitted.append(unit[0])
            return future

        class Pool:
            submit = staticmethod(record_submission)

        def complete_first(running, *, return_when):
            self.assertEqual(return_when, runner.FIRST_COMPLETED)
            self.assertLessEqual(len(running), 2)
            self.assertLessEqual(sum(chromium for _, chromium in running.values()), 1)
            first = next(iter(running))
            return {first}, set(running) - {first}

        with patch.object(runner, 'wait', side_effect=complete_first):
            results = runner.run_capped(Pool(), units, jobs=2, chromium_jobs=1)
        self.assertEqual(admitted, ['browser part', 'ordinary module', 'browser module'])
        self.assertEqual(results, [unit[0] for unit in units])

    def test_timing_mix_binds_ordered_membership_and_requires_unit_results(self):
        runner = tool('run-tests')
        plan = [('test_sample[1/2]', ['test_sample.Case.test_a'], 1, {}),
                ('test_sample[2/2]', ['test_sample.Case.test_b'], 1, {})]
        results = [{'planned': names, 'started': names, 'skip_ids': [], 'complete': True, 'code': 1}
                   for _, names, _, _ in plan]
        digest = runner.timing_plan_digest(plan, results)
        self.assertIsNotNone(digest, 'ordinary unittest failures can still have a complete result')
        self.assertNotEqual(digest, runner.timing_plan_digest(plan, list(reversed(results))))
        self.assertIsNone(runner.timing_plan_digest(plan, [results[0], {'complete': False, 'code': 1}]))

    def test_real_worker_comparison_rejects_fixture_abort_and_distinguishes_skips(self):
        runner = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, 'test_timing_fixture.py').write_text(
                'import os, unittest\n'
                'class Fixture(unittest.TestCase):\n'
                '    @classmethod\n'
                '    def setUpClass(cls):\n'
                '        if os.environ["OM_TEST_TIMING_BEHAVIOR"] == "abort":\n'
                '            raise RuntimeError("fixture failure")\n'
                '    def test_one(self):\n'
                '        if os.environ["OM_TEST_TIMING_BEHAVIOR"] == "skip":\n'
                '            self.skipTest("fixture skip")\n'
                'class OtherFixture(unittest.TestCase):\n'
                '    def test_two(self):\n'
                '        pass\n',
                encoding='utf-8',
            )
            unit = ('test_timing_fixture', ['test_timing_fixture'], 1, {})
            results = {}
            for behavior in ('run', 'skip', 'abort'):
                with patch.dict(os.environ, {'PYTHONPATH': directory, 'OM_TEST_TIMING_BEHAVIOR': behavior}):
                    results[behavior] = runner.run_unit(unit)
        ran, skipped, aborted = (results[mode] for mode in ('run', 'skip', 'abort'))
        self.assertEqual((ran['code'], skipped['code']), (0, 0))
        self.assertEqual(ran['started'], skipped['started'])
        self.assertEqual(skipped['skip_ids'], ['test_timing_fixture.Fixture.test_one'])
        self.assertIsNotNone(runner.timing_plan_digest([unit], [ran]))
        self.assertIsNotNone(runner.timing_plan_digest([unit], [skipped]))
        self.assertNotEqual(runner.timing_plan_digest([unit], [ran]), runner.timing_plan_digest([unit], [skipped]))
        self.assertNotEqual(aborted['started'], aborted['planned'])
        self.assertIsNone(runner.timing_plan_digest([unit], [aborted]))

    def test_failure_evidence_distinguishes_subtests_without_storing_parameters(self):
        runner = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, 'test_recovery_subtests.py').write_text(
                "import unittest\n"
                "class Example(unittest.TestCase):\n"
                "    def test_groups(self):\n"
                "        for case in ('synthetic-first', 'synthetic-second'):\n"
                "            with self.subTest('sample', case=case):\n"
                "                self.fail('fixture failure')\n"
            )
            with patch.dict(os.environ, {'PYTHONPATH': directory}):
                result = runner.run_unit(('test_recovery_subtests', ['test_recovery_subtests'], 0))
        failures = result['failed_tests']
        self.assertEqual(len(failures), 2)
        self.assertNotEqual(failures[0], failures[1])
        for identity in failures:
            self.assertRegex(identity, r'^test_recovery_subtests\.Example\.test_groups@[0-9a-f]{64}$')

    def test_a_thread_left_by_a_failed_test_cannot_keep_the_worker_alive(self):
        """#1319: a worker whose tests had timed out waited for their blocked threads until someone stopped it."""
        runner = tool('run-tests')
        spin = 'while True: pass'
        cases = {'test_stuck_blocked': ('threading.Event().wait()', ''),
                 'test_stuck_spinning': (spin, ''),
                 'test_stuck_busy_child': ('threading.Event().wait()', 'subprocess.Popen([sys.executable, "-c", CHILD, DONE])')}
        # The child ends by itself, so a worker that is stopped leaves nothing behind for long.
        child = 'import sys, time\nwhile time.process_time() < 15: pass\nopen(sys.argv[1], "w").close()'
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PYTHONPATH': directory}):
            for module, (body, start) in cases.items():
                pathlib.Path(directory, module + '.py').write_text(
                    'import subprocess, sys, threading, unittest\n'
                    f'CHILD, DONE = {child!r}, {directory + "/child-done"!r}\n'
                    'def left_behind():\n'
                    f'    {body}\n'
                    'class Example(unittest.TestCase):\n'
                    '    def test_leaves_a_thread(self):\n'
                    '        threading.Thread(target=left_behind).start()\n'
                    f'        {start or "pass"}\n'
                    '        self.fail("fixture failure")\n')
            with ThreadPoolExecutor(len(cases)) as pool:
                results = dict(zip(cases, pool.map(lambda module: runner.run_unit((module, [module], 0)), cases)))
            self.assertFalse(os.path.exists(directory + '/child-done'), 'the worker must end while its child spins')
        for module, result in results.items():
            with self.subTest(module=module):
                self.assertEqual(result['code'], 1)
                self.assertEqual(result['failed_tests'], [f'{module}.Example.test_leaves_a_thread'])
                self.assertIn('could not exit', result['output'])
                self.assertIn('in left_behind', result['output'])

    def test_in_test_timeout_keeps_worker_unreaped_through_tree_cleanup_and_reports_timeout(self):
        runner = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, 'child-pid')
            (pathlib.Path(directory) / 'test_timeout_fixture.py').write_text(
                'import os, signal, subprocess, sys, time, unittest\n'
                'class Example(unittest.TestCase):\n'
                '    def test_hangs_and_exits_on_usr1(self):\n'
                '        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
                '        signal.signal(signal.SIGUSR1, lambda *_: os._exit(0))\n'
                f'        with open({marker!r}, "w") as f: f.write(str(child.pid))\n'
                '        time.sleep(60)\n'
            )
            seen_states = []
            real_kill = runner.kill_worker_tree

            def spy_kill(pid, known):
                # Leader must still be unreaped (present in /proc/<pid>/stat as zombie or running) when kill runs.
                seen_states.append(os.path.exists(f'/proc/{pid}/stat'))
                return real_kill(pid, known)

            with patch.object(runner, 'kill_worker_tree', side_effect=spy_kill), \
                    patch.dict(os.environ, {'PYTHONPATH': directory, runner.UNIT_TIMEOUT_ENV: '1.5'}):
                result = runner.run_unit(('test_timeout_fixture', ['test_timeout_fixture'], 0.1))
            self.assertEqual(result['code'], 1)
            self.assertTrue(result['timed_out'])
            self.assertIn('timed out', result['output'])
            self.assertNotIn('memory cap exceeded', result['output'])
            self.assertEqual(seen_states, [True])
            self.assertTrue(os.path.exists(marker), 'fixture must spawn child and arm SIGUSR1 before timeout')
            child_pid = int(pathlib.Path(marker).read_text().strip())
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.02)
            self.assertFalse(alive, f'child process {child_pid} must be killed during timeout tree cleanup')

    def test_the_sleeping_clock_stands_still_while_the_code_works(self):
        import asyncio
        import idle_clock

        async def polls():
            loop = asyncio.get_running_loop()
            with idle_clock.asleep(loop):
                deadline, count = loop.time() + 0.05, 0
                while loop.time() < deadline:
                    time.sleep(0.02)  # Work that alone would use the limit up in three rounds.
                    count += 1
                    await asyncio.sleep(0.005)
                with self.assertRaises(TimeoutError):
                    async with asyncio.timeout(0.05):
                        await asyncio.Event().wait()
            self.assertNotIn('time', vars(loop))
            self.assertNotIn('select', vars(loop._selector))
            return count
        self.assertIn(asyncio.run(polls()), range(9, 12), 'the work costs no time, and the limit is still reached')

    def test_the_idle_clock_counts_waiting_and_not_work(self):
        import asyncio
        import idle_clock
        burn = 'import time\nwhile time.process_time() < 1: pass'
        self.assertEqual(idle_clock.run([sys.executable, '-c', burn], idle=0.4, cpu=60).returncode, 0)
        for name, code in (('waits', 'import time; time.sleep(600)'), ('spins', 'while True: pass')):
            with self.subTest(name), self.assertRaises(subprocess.TimeoutExpired):
                idle_clock.run([sys.executable, '-c', code], idle=0.4)
        # A living child that spins counts too, for each of the three limits. It ends by itself if none stops it.
        spin = [sys.executable, '-c', 'import time\nwhile time.process_time() < 20: pass']
        with self.assertRaises(subprocess.TimeoutExpired):
            idle_clock.run([sys.executable, '-c', f'import subprocess; subprocess.run({spin!r})'], idle=0.4)

        async def beside_a_spinning_child():
            await idle_clock.wait_for(asyncio.Event().wait(), 0.4, cpu=0.4)

        fired = threading.Event()
        with subprocess.Popen(spin) as child:
            try:
                with self.assertRaises(TimeoutError):
                    asyncio.run(beside_a_spinning_child())
                end = idle_clock.when_stalled(600, fired.set, cpu=0.4)
                self.assertTrue(fired.wait(60))
                end()
                self.assertIsNone(child.poll(), 'the limits must end while the child still spins')
            finally:
                child.kill()

        def work():
            end = time.thread_time() + 1
            while time.thread_time() < end:
                pass
            return 'done'

        self.assertEqual(asyncio.run(idle_clock.wait_for(asyncio.to_thread(work), 0.4)), 'done')

        async def never():
            await idle_clock.wait_for(asyncio.Event().wait(), 0.4)

        with self.assertRaises(TimeoutError):
            asyncio.run(never())

    def test_idle_clock_wait_for_uses_cpu_progress_and_fresh_samples_on_issue_232_trace(self):
        import asyncio
        import types
        import idle_clock

        def run_trace(alones, busies, totals, *, own_totals=None, timeout=0.4, resolve_at_tick=None, ticks_out=None):
            async def body():
                done = asyncio.get_running_loop().create_future()
                alone_it = iter(alones)
                busy_it = iter(busies)
                total_it = iter(totals)
                own_it = iter(own_totals) if own_totals is not None else None
                last_total = [totals[-1]]
                last_own = [own_totals[-1] if own_totals else 0.0]
                ticks = ticks_out if ticks_out is not None else {'n': 0}
                ticks['n'] = 0

                class FakeClock:
                    def waited(self):
                        if ticks['n'] >= len(alones):
                            if not done.done():
                                done.set_result('exhausted')
                            return 0.0
                        ticks['n'] += 1
                        if resolve_at_tick is not None and ticks['n'] == resolve_at_tick and not done.done():
                            done.set_result('done')
                        return next(alone_it)

                def fake_working(pids, skip=None):
                    return next(busy_it, busies[-1])

                def fake_stat(path, *, children=True):
                    if '/task/' in str(path):
                        if own_it is not None:
                            last_own[0] = next(own_it, last_own[0])
                        return b'R', last_own[0]
                    last_total[0] = next(total_it, last_total[0])
                    return b'S', last_total[0]

                with patch.object(idle_clock, 'TICK', 0.001), \
                     patch.object(idle_clock, '_ThreadClock', FakeClock), \
                     patch.object(idle_clock, 'working', side_effect=fake_working), \
                     patch.object(idle_clock, 'tree', return_value=[os.getpid()]), \
                     patch.object(idle_clock, '_stat', side_effect=fake_stat):
                    return await idle_clock.wait_for(done, timeout), ticks['n']

            return asyncio.run(body())

        # Exact issue #232 intervals (0.126, 0.379, 0.434) with busy=(True, True, False):
        # other-work CPU grew during interval 3 (0.79 -> 1.00), so one False look must not end active work.
        with self.subTest('issue-232-exact-trace'):
            value, tick_count = run_trace(
                [0.126, 0.379, 0.434, 0.01],
                [True, True, False, False],
                [0.0, 0.40, 0.79, 1.00, 1.00],
                resolve_at_tick=4,
            )
            self.assertEqual(value, 'done')
            self.assertEqual(tick_count, 4)

        # When idle limit IS reached on sample 3, spent CPU must be freshly sampled (0.81, not stale 0.79).
        with self.subTest('fresh-cpu-sample-on-timeout'):
            ticks = {}
            with self.assertRaises(TimeoutError) as ctx:
                run_trace(
                    [0.126, 0.379, 0.434],
                    [True, True, False],
                    [0.0, 0.40, 0.79, 0.81],
                    ticks_out=ticks,
                )
            self.assertEqual(ticks['n'], 3)
            note = ' '.join(getattr(ctx.exception, '__notes__', ()))
            self.assertIn('0.810/120 s', note)
            self.assertIn('(0.434, False, 0.81)', note)

        # Zero CPU progress still hits the 0.4s idle limit on tick 9 (8 * 0.05 < 0.4 < 9 * 0.05 in float64).
        with self.subTest('zero-progress-ends-at-idle-limit'):
            ticks = {}
            with self.assertRaises(TimeoutError) as ctx:
                run_trace([0.05] * 9, [False] * 9, [0.0] * 10, ticks_out=ticks)
            self.assertEqual(ticks['n'], 9)
            note = ' '.join(getattr(ctx.exception, '__notes__', ()))
            self.assertIn('Idle clock reached its idle limit.', note)

        # Edge 1: a hanging task with a polling helper using a little CPU (0.005s per 0.05s tick) still times out.
        with self.subTest('polling-helper-still-ends'):
            ticks = {}
            poll_totals = [round(0.005 * i, 6) for i in range(10)]
            with self.assertRaises(TimeoutError) as ctx:
                run_trace([0.05] * 9, [False] * 9, poll_totals, ticks_out=ticks)
            self.assertEqual(ticks['n'], 9)
            note = ' '.join(getattr(ctx.exception, '__notes__', ()))
            self.assertIn('Idle clock reached its idle limit.', note)

        # Edge 2: a reaped child cutime jump (+2.0s in one 0.05s tick) must never carry surplus into later ticks.
        with self.subTest('cutime-jump-carries-no-surplus'):
            ticks = {}
            jump_totals = [0.0, 2.0] + [2.0] * 9
            with self.assertRaises(TimeoutError) as ctx:
                run_trace([0.05] * 10, [False] * 10, jump_totals, ticks_out=ticks)
            self.assertEqual(ticks['n'], 10)
            note = ' '.join(getattr(ctx.exception, '__notes__', ()))
            self.assertIn('Idle clock reached its idle limit.', note)

        # Own event-loop thread CPU must never excuse an idle wait.
        with self.subTest('own-thread-cpu-never-excuses-idle'):
            ticks = {}
            own_series = [round(0.05 * i, 6) for i in range(10)]
            with self.assertRaises(TimeoutError) as ctx:
                run_trace([0.05] * 9, [False] * 9, own_series, own_totals=own_series, ticks_out=ticks)
            self.assertEqual(ticks['n'], 9)
            note = ' '.join(getattr(ctx.exception, '__notes__', ()))
            self.assertIn('Idle clock reached its idle limit.', note)

        # Real /proc stat byte parsing: own-thread stat excludes cutime/cstime while total CPU keeps both.
        with self.subTest('real-stat-parser-child-cpu-credit-and-cpu-limit'):
            hz = idle_clock._HERTZ

            def proc_stat_bytes(pid, state, utime, stime, cutime, cstime):
                # Fields after ") ": state (0), 9 filler fields (1..9), cmajflt sentinel (10),
                # utime (11), stime (12), cutime (13), cstime (14), priority sentinel (15).
                prefix = ['0'] * 9 + ['7777']
                return f'{pid} (py (worker)) {state} {" ".join(prefix)} {utime} {stime} {cutime} {cstime} 9999\n'.encode()

            with tempfile.TemporaryDirectory() as proc_dir:
                pid = os.getpid()
                tid = threading.get_native_id()
                proc_stat = pathlib.Path(proc_dir, str(pid), 'stat')
                own_stat = pathlib.Path(proc_dir, str(pid), 'task', str(tid), 'stat')
                own_stat.parent.mkdir(parents=True)

                proc_stat.write_bytes(proc_stat_bytes(pid, 'R', 10, 5, 30, 15))
                self.assertEqual(idle_clock._stat(proc_stat), (b'R', 60 / hz))
                self.assertEqual(idle_clock._stat(proc_stat, children=False), (b'R', 15 / hz))

                # Initial state before wait_for: total = 10/hz, own = 10/hz, other = 0.
                initial = proc_stat_bytes(pid, 'S', 10, 0, 0, 0)
                proc_stat.write_bytes(initial)
                own_stat.write_bytes(initial)

                # Tick 1: reaped child adds cutime=40, cstime=10 (also shown in task/<tid>/stat on Linux)
                # while own thread adds utime=2. Other-work progress is 50/hz, forgiving alone=50/hz (> 40/hz).
                # Tick 2: own thread burns utime+=50, stime+=10 -> total CPU reaches 112/hz >= 100/hz limit.
                steps = [
                    (50 / hz, proc_stat_bytes(pid, 'S', 12, 0, 40, 10), proc_stat_bytes(pid, 'R', 12, 0, 40, 10)),
                    (1 / hz, proc_stat_bytes(pid, 'S', 62, 10, 40, 10), proc_stat_bytes(pid, 'R', 62, 10, 40, 10)),
                ]
                real_path = pathlib.Path

                def fake_path(*parts):
                    if parts and parts[0] == '/proc':
                        return real_path(proc_dir, *parts[1:])
                    return real_path(*parts)

                ticks = {'n': 0}

                async def run_real_stat():
                    done = asyncio.get_running_loop().create_future()

                    class FakeClock:
                        def waited(self):
                            if ticks['n'] >= len(steps):
                                if not done.done():
                                    done.set_result('exhausted')
                                return 0.0
                            alone, p_bytes, o_bytes = steps[ticks['n']]
                            ticks['n'] += 1
                            proc_stat.write_bytes(p_bytes)
                            own_stat.write_bytes(o_bytes)
                            return alone

                    with patch.object(idle_clock, 'TICK', 0.001), \
                         patch.object(idle_clock, '_ThreadClock', FakeClock), \
                         patch.object(idle_clock, 'working', return_value=False), \
                         patch.object(idle_clock, 'tree', return_value=[pid]), \
                         patch.object(idle_clock, 'pathlib', types.SimpleNamespace(Path=fake_path)):
                        return await idle_clock.wait_for(done, timeout=40 / hz, cpu=100 / hz)

                with self.assertRaises(TimeoutError) as ctx:
                    asyncio.run(run_real_stat())
                self.assertEqual(ticks['n'], 2)
                note = ' '.join(getattr(ctx.exception, '__notes__', ()))
                self.assertIn('Idle clock reached its CPU limit.', note)

    def test_idle_clock_run_and_when_stalled_use_cpu_progress_and_still_end_idle_work(self):
        import types
        import idle_clock

        def run_fake_process(totals, *, busy=False, max_timeouts=10, idle=0.4, cpu=60, ticks_out=None):
            total_it = iter(totals)
            last_total = [totals[-1]]
            ticks = ticks_out if ticks_out is not None else {'n': 0}
            ticks['n'] = 0

            class FakePopen:
                pid = 424242
                returncode = 0

                def __init__(self, *args, **kwargs):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def communicate(self, input=None, timeout=None):
                    if ticks['n'] < max_timeouts:
                        ticks['n'] += 1
                        raise subprocess.TimeoutExpired(['fake'], timeout)
                    return b'ok', b''

                def kill(self):
                    pass

            def fake_stat(path, *, children=True):
                last_total[0] = next(total_it, last_total[0])
                return b'S', last_total[0]

            with patch.object(idle_clock.subprocess, 'Popen', FakePopen), \
                 patch.object(idle_clock, 'working', return_value=busy), \
                 patch.object(idle_clock, 'tree', return_value=[424242]), \
                 patch.object(idle_clock, '_stat', side_effect=fake_stat):
                return idle_clock.run(['fake'], idle=idle, cpu=cpu), ticks['n']

        # run(): growing child CPU is not charged as idle even when working() sees False on every tick.
        with self.subTest('run-active-cpu-survives-false-looks'):
            result, n = run_fake_process([round(0.05 * i, 6) for i in range(11)], max_timeouts=10)
            self.assertEqual(result.stdout, b'ok')
            self.assertEqual(n, 10)

        # run(): truly idle child still ends at the same 0.4s limit (tick 9 in float64).
        with self.subTest('run-truly-idle-ends'):
            ticks = {}
            with self.assertRaises(subprocess.TimeoutExpired):
                run_fake_process([0.0] * 10, max_timeouts=9, ticks_out=ticks)
            self.assertEqual(ticks['n'], 9)

        # run(): hanging child with tiny polling helper (0.005s/tick) still ends at idle limit (tick 9).
        with self.subTest('run-polling-helper-ends'):
            ticks = {}
            with self.assertRaises(subprocess.TimeoutExpired):
                run_fake_process([round(0.005 * i, 6) for i in range(10)], max_timeouts=9, ticks_out=ticks)
            self.assertEqual(ticks['n'], 9)

        # run(): reaped child cutime jump (+2.0s in one tick) carries no surplus into later idle ticks (tick 10).
        with self.subTest('run-cutime-jump-no-surplus'):
            ticks = {}
            with self.assertRaises(subprocess.TimeoutExpired):
                run_fake_process([0.0, 2.0] + [2.0] * 9, max_timeouts=10, ticks_out=ticks)
            self.assertEqual(ticks['n'], 10)

        def run_when_stalled(totals, *, own_totals=None, max_ticks=15, idle=0.4, cpu=60):
            total_it = iter(totals)
            own_it = iter(own_totals) if own_totals is not None else None
            last_total = [totals[-1]]
            last_own = [own_totals[-1] if own_totals else 0.0]
            fired = []
            holder = {}
            finished = threading.Event()

            class FakeEvent:
                def __init__(self):
                    self.stopped = threading.Event()
                    self.ticks = 0
                    holder['event'] = self

                def set(self):
                    self.stopped.set()

                def wait(self, timeout):
                    if self.stopped.is_set():
                        return True
                    self.ticks += 1
                    if self.ticks > max_ticks:
                        self.stopped.set()
                        finished.set()
                        return True
                    return False

            def fake_stat(path, *, children=True):
                if '/task/' in str(path):
                    if own_it is not None:
                        last_own[0] = next(own_it, last_own[0])
                    return b'R', last_own[0]
                last_total[0] = next(total_it, last_total[0])
                return b'S', last_total[0]

            def on_stalled():
                fired.append(True)
                finished.set()

            fake_threading = types.SimpleNamespace(
                Event=FakeEvent,
                Thread=threading.Thread,
                get_native_id=threading.get_native_id,
            )
            with patch.object(idle_clock, 'threading', fake_threading), \
                 patch.object(idle_clock, 'working', return_value=False), \
                 patch.object(idle_clock, 'tree', return_value=[os.getpid()]), \
                 patch.object(idle_clock, '_stat', side_effect=fake_stat):
                end = idle_clock.when_stalled(idle, on_stalled, cpu=cpu)
                self.assertTrue(finished.wait(5))
                end()
            return bool(fired), holder['event'].ticks

        # when_stalled(): growing other-thread CPU must not trigger stall even when working() sees False.
        with self.subTest('when-stalled-active-cpu-survives-false-looks'):
            did_fire, _ = run_when_stalled([round(0.05 * i, 6) for i in range(11)], max_ticks=10)
            self.assertFalse(did_fire)

        # when_stalled(): watchdog's own thread CPU never excuses an idle process.
        with self.subTest('when-stalled-own-thread-cpu-still-ends'):
            own_series = [round(0.05 * i, 6) for i in range(10)]
            did_fire, ticks = run_when_stalled(own_series, own_totals=own_series, max_ticks=9)
            self.assertTrue(did_fire)
            self.assertEqual(ticks, 9)

        # when_stalled(): polling helper (+0.005s/tick) still ends at idle limit.
        with self.subTest('when-stalled-polling-helper-ends'):
            did_fire, ticks = run_when_stalled([round(0.005 * i, 6) for i in range(10)], max_ticks=9)
            self.assertTrue(did_fire)
            self.assertEqual(ticks, 9)

        # when_stalled(): reaped child cutime jump (+2.0s on tick 1) carries no surplus into later idle ticks.
        with self.subTest('when-stalled-cutime-jump-no-surplus'):
            did_fire, ticks = run_when_stalled([0.0, 2.0] + [2.0] * 9, max_ticks=10)
            self.assertTrue(did_fire)
            self.assertEqual(ticks, 10)

    def test_class_and_module_fixture_failures_are_named_like_tests(self):
        """Fixture setup failures are named for both classes and modules."""
        runner = tool('run-tests')
        cases = {
            'test_fixture_class': ('Example.setUpClass', 'class Example(unittest.TestCase):\n'
                                   '    @classmethod\n'
                                   '    def setUpClass(cls):\n'
                                   '        raise AssertionError("fixture failure")\n'
                                   '    def test_one(self):\n        pass\n'),
            'test_fixture_module': ('setUpModule', 'def setUpModule():\n'
                                    '    raise AssertionError("fixture failure")\n'
                                    'class Example(unittest.TestCase):\n'
                                    '    def test_one(self):\n        pass\n'),
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PYTHONPATH': directory}):
            for module, (failed, body) in cases.items():
                with self.subTest(module=module):
                    pathlib.Path(directory, module + '.py').write_text('import unittest\n' + body)
                    result = runner.run_unit((module, [module], 0))
                    self.assertEqual(result['code'], 1)
                    self.assertEqual(result['failed_tests'], [f'{module}.{failed}'])

    @staticmethod
    def _allocator_stat_fields(pid):
        try:
            return pathlib.Path(f'/proc/{pid}/stat').read_bytes().rpartition(b') ')[2].split()
        except (FileNotFoundError, ProcessLookupError):
            return []

    def test_allocator_stat_when_process_exits_during_read(self):
        # A pidfd can be open while the process exits during the procfs read.
        for error in (FileNotFoundError, ProcessLookupError):
            with self.subTest(error=error), patch.object(pathlib.Path, 'read_bytes', side_effect=error):
                self.assertEqual(self._allocator_stat_fields(123), [])

    def test_resident_memory_cap_kills_group_and_detached_children(self):
        import idle_clock

        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            child = root / 'allocate.py'
            child.write_text(
                'import os, pathlib, time\n'
                # Publish process identity before RSS can trigger the watchdog.
                'pathlib.Path(os.environ["ALLOCATOR_STAT"]).write_bytes(pathlib.Path("/proc/self/stat").read_bytes())\n'
                'data = bytearray(192 * 1024 * 1024)\n'
                'time.sleep(8)\n'
            )
            (root / 'memory_probe.py').write_text(
                'import os, pathlib, subprocess, sys, unittest\n'
                'class Allocation(unittest.TestCase):\n'
                '    def test_resident(self):\n'
                '        script = pathlib.Path(__file__).with_name("allocate.py")\n'
                '        subprocess.run([sys.executable, str(script)], check=True,\n'
                '                       start_new_session=os.environ["ALLOCATOR_DETACHED"] == "1")\n'
                '    def test_sparse(self):\n'
                '        import mmap, time\n'
                '        with mmap.mmap(-1, 256 * 1024 * 1024) as mapping:\n'
                '            mapping[0] = 1\n'
                '            time.sleep(1.2)\n'
            )
            receipt = root / 'allocator.stat'
            env = {'PYTHONPATH': directory, rt.WORKER_MEMORY_ENV: '128', 'ALLOCATOR_STAT': str(receipt)}
            with patch.dict(os.environ, env):
                for detached in ('0', '1'):
                    with self.subTest(detached=detached), patch.dict(os.environ, {'ALLOCATOR_DETACHED': detached}):
                        resident = rt.run_unit(('resident', ['memory_probe.Allocation.test_resident'], 0))
                        self.assertTrue(receipt.is_file(), resident['output'])
                        stat = receipt.read_bytes()
                        receipt.unlink()
                        pid = int(stat.split(maxsplit=1)[0])
                        fields = stat.rpartition(b') ')[2].split()
                        self.assertEqual(detached == '1', int(fields[2]) == pid)
                        try:
                            fd = os.pidfd_open(pid)
                        except ProcessLookupError:
                            fd = None
                        if fd is not None:
                            try:
                                current = self._allocator_stat_fields(pid)
                                if current and current[19] == fields[19]:
                                    exited = select.poll()
                                    exited.register(fd, select.POLLIN)
                                    try:
                                        # One second of waiting: a child that is still being ended on a busy host is
                                        # ready to run, a child that survived sleeps.
                                        waited = 0.0
                                        while not (gone := exited.poll(50)) and waited < 1:
                                            waited += 0 if idle_clock.working([pid]) else 0.05
                                        self.assertTrue(gone, 'allocating child survived the RSS watchdog')
                                    finally:
                                        if not exited.poll(0):
                                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                            finally:
                                os.close(fd)
                        self.assertEqual(resident['code'], -signal.SIGKILL, resident['output'])
                        self.assertRegex(rt.failure_log(resident['output']), r'memory cap exceeded \(RSS \d+\.\d+ GiB;')
                sparse = rt.run_unit(('sparse', ['memory_probe.Allocation.test_sparse'], 0))
        self.assertEqual(sparse['code'], 0, sparse['output'])
        self.assertEqual(sparse['ran'], 1, sparse['output'])

    def test_worker_memory_limit_defaults_to_eight_gib_and_validates_override(self):
        rt = tool('run-tests')
        with patch.dict(os.environ):
            os.environ.pop(rt.WORKER_MEMORY_ENV, None)
            self.assertEqual(rt.worker_memory_limit(), 8 * 1024 ** 3)
            os.environ[rt.WORKER_MEMORY_ENV] = '256'
            self.assertEqual(rt.worker_memory_limit(), 256 * 1024 ** 2)
            for bad in ('', '0', '-1', '1.5', 'no'):
                with self.subTest(override=bad):
                    os.environ[rt.WORKER_MEMORY_ENV] = bad
                    with self.assertRaisesRegex(SystemExit, 'must be a positive integer in MiB'):
                        rt.worker_memory_limit()

    def test_memory_cap_names_module_and_other_units_still_pass(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_runaway_fixture.py').write_text(
                'import time, unittest\n'
                'class Runaway(unittest.TestCase):\n'
                '    def test_allocates_past_cap(self):\n'
                '        buf = bytearray(192 * 1024 * 1024)\n'
                '        time.sleep(4)\n'
                '        self.assertGreater(len(buf), 0)\n',
                encoding='utf-8',
            )
            (root / 'test_healthy_fixture.py').write_text(
                'import unittest\n'
                'class Healthy(unittest.TestCase):\n'
                '    def test_passes(self):\n'
                '        self.assertTrue(True)\n',
                encoding='utf-8',
            )
            caps_file = root / 'memory-caps.json'
            caps_file.write_text(json.dumps({'schema': rt.MEMORY_CAPS_SCHEMA, 'modules': {}}), encoding='utf-8')
            timings_path = root / 'timings.json'
            buf = io.StringIO()
            env = {
                'PYTHONPATH': os.pathsep.join([directory, str(ROOT / 'tests')]),
                rt.WORKER_MEMORY_ENV: '128',
            }
            with (patch.object(rt, 'TESTS', root),
                  patch.object(rt, 'DURATIONS', root / 'durations.json'),
                  patch.object(rt, 'LOCAL_TIMES', root / 'local-times.json'),
                  patch.object(rt, 'MEMORY_CAPS', caps_file),
                  patch.dict(os.environ, env),
                  redirect_stdout(buf)):
                code = rt.main(['--only', 'test_runaway_fixture,test_healthy_fixture',
                                '--jobs', '2', '--timings-out', str(timings_path)])
            out = buf.getvalue()
            self.assertEqual(code, 1, out)
            self.assertIn('memory cap exceeded: test_runaway_fixture', out)
            self.assertIn('Peak RSS:', out)
            self.assertIn('test_runaway_fixture', out)
            timings = json.loads(timings_path.read_text(encoding='utf-8'))
            self.assertEqual(timings['failed_units'], ['test_runaway_fixture'])
            self.assertEqual(timings['ran'], 1)
            self.assertGreater(timings['peak_rss_mib']['test_runaway_fixture'], 0)
            self.assertGreater(timings['peak_rss_mib']['test_healthy_fixture'], 0)
            self.assertGreater(timings['modules']['test_healthy_fixture']['peak_rss_mib'], 0)

    def test_rlimit_data_blocks_instant_allocation_and_names_module(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_instant_oom.py').write_text(
                'import unittest\n'
                'class InstantOom(unittest.TestCase):\n'
                '    def test_huge_single_alloc(self):\n'
                '        buf = bytearray(512 * 1024 * 1024)\n'
                '        self.assertGreater(len(buf), 0)\n',
                encoding='utf-8',
            )
            env = {'PYTHONPATH': directory, rt.WORKER_MEMORY_ENV: '128'}
            with patch.dict(os.environ, env):
                result = rt.run_unit(('test_instant_oom', ['test_instant_oom'], 0))
            self.assertNotEqual(result['code'], 0, result['output'])
            self.assertIn('memory cap exceeded: test_instant_oom', result['output'])

    def test_memory_caps_file_override_and_validation(self):
        rt = tool('run-tests')
        self.assertTrue(rt.MEMORY_CAPS.is_file(), f'missing {rt.MEMORY_CAPS}')
        self.assertEqual(rt.check_memory_caps(), [])
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_heavy.py').write_text('import unittest\n', encoding='utf-8')
            caps_file = root / 'memory-caps.json'
            caps_file.write_text(json.dumps({
                'schema': rt.MEMORY_CAPS_SCHEMA,
                'modules': {
                    'test_heavy': {
                        'rss_mib': 10240,
                        'measured_peak_mib': 8650.5,
                        'reason': 'Measured heavy fixture',
                    },
                },
            }), encoding='utf-8')
            with (patch.object(rt, 'TESTS', root),
                  patch.object(rt, 'MEMORY_CAPS', caps_file),
                  patch.dict(os.environ)):
                os.environ.pop(rt.WORKER_MEMORY_ENV, None)
                self.assertEqual(rt.check_memory_caps(), [])
                self.assertEqual(rt.worker_memory_limit('test_heavy'), 10240 * rt.MIB)
                self.assertEqual(rt.worker_memory_limit('test_heavy[1/2]'), 10240 * rt.MIB)
                self.assertEqual(rt.worker_memory_limit('test_other'), rt.WORKER_MEMORY_MIB * rt.MIB)
                os.environ[rt.WORKER_MEMORY_ENV] = '256'
                self.assertEqual(rt.worker_memory_limit('test_heavy'), 256 * rt.MIB)
                os.environ.pop(rt.WORKER_MEMORY_ENV, None)
                for bad in (
                    {'schema': 'wrong', 'modules': {}},
                    {'schema': rt.MEMORY_CAPS_SCHEMA, 'modules': {'test_heavy': {'rss_mib': 4096, 'measured_peak_mib': 100, 'reason': 'below default'}}},
                    {'schema': rt.MEMORY_CAPS_SCHEMA, 'modules': {'test_heavy': {'rss_mib': 99999, 'measured_peak_mib': 100, 'reason': 'too high'}}},
                    {'schema': rt.MEMORY_CAPS_SCHEMA, 'modules': {'test_heavy': {'rss_mib': 10240, 'measured_peak_mib': 0, 'reason': 'zero peak'}}},
                    {'schema': rt.MEMORY_CAPS_SCHEMA, 'modules': {'test_heavy': {'rss_mib': 10240, 'measured_peak_mib': 8600, 'reason': ''}}},
                ):
                    caps_file.write_text(json.dumps(bad), encoding='utf-8')
                    with self.subTest(bad=bad):
                        with self.assertRaises(SystemExit):
                            rt.memory_caps()
                        self.assertTrue(rt.check_memory_caps())
                caps_file.write_text(json.dumps({
                    'schema': rt.MEMORY_CAPS_SCHEMA,
                    'modules': {'test_missing': {'rss_mib': 10240, 'measured_peak_mib': 8600, 'reason': 'stale'}},
                }), encoding='utf-8')
                self.assertTrue(rt.check_memory_caps())

    def test_rlimit_data_captured_subprocess_memory_error_names_module(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_submem.py').write_text(
                'import subprocess, sys, unittest\n'
                'class SubMem(unittest.TestCase):\n'
                '    def test_captured_child_oom(self):\n'
                '        subprocess.run([sys.executable, "-c", "bytearray(512 * 1024 * 1024)"],\n'
                '                       capture_output=True, text=True, check=True)\n',
                encoding='utf-8',
            )
            env = {'PYTHONPATH': directory, rt.WORKER_MEMORY_ENV: '128'}
            with patch.dict(os.environ, env):
                result = rt.run_unit(('test_submem', ['test_submem'], 0))
            self.assertNotEqual(result['code'], 0, result['output'])
            self.assertIn('memory cap exceeded: test_submem', result['output'])

    def test_short_rss_spike_caught_by_kernel_maxrss_and_names_module(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_quick_spike.py').write_text(
                'import unittest\n'
                'class QuickSpike(unittest.TestCase):\n'
                '    def test_fast_alloc(self):\n'
                '        buf = bytearray(160 * 1024 * 1024)\n'
                '        buf[::4096] = b"x" * ((len(buf) + 4095) // 4096)\n'
                '        self.assertGreater(len(buf), 0)\n',
                encoding='utf-8',
            )
            env = {'PYTHONPATH': directory, rt.WORKER_MEMORY_ENV: '128'}
            with patch.dict(os.environ, env):
                result = rt.run_unit(('test_quick_spike', ['test_quick_spike'], 0))
            self.assertNotEqual(result['code'], 0, result['output'])
            self.assertIn('memory cap exceeded: test_quick_spike', result['output'])

    def test_discovery_uses_checked_in_override_and_names_module(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            caps_file = root / 'memory-caps.json'
            caps_file.write_text(json.dumps({
                'schema': rt.MEMORY_CAPS_SCHEMA,
                'modules': {
                    'test_heavy_import': {
                        'rss_mib': 10240,
                        'measured_peak_mib': 8600,
                        'reason': 'Heavy module import',
                    },
                },
            }), encoding='utf-8')
            calls = []

            def fake_run_worker(code, *args, env=None, label=None, module=None, stats=None):
                calls.append((args, label, module))
                payload = {m: [f'{m}.Case.test_ok'] for m in args}
                return subprocess.CompletedProcess(['python3'], 0, json.dumps(payload) + '\n', '')

            with (patch.object(rt, 'MEMORY_CAPS', caps_file),
                  patch.object(rt, 'run_worker', side_effect=fake_run_worker)):
                found = rt.list_tests(['test_default_a', 'test_heavy_import', 'test_default_b'])
            self.assertEqual(set(found), {'test_default_a', 'test_heavy_import', 'test_default_b'})
            heavy_calls = [c for c in calls if 'test_heavy_import' in c[0]]
            self.assertEqual(heavy_calls, [(('test_heavy_import',), 'test_heavy_import', 'test_heavy_import')])
            default_calls = [c for c in calls if 'test_default_a' in c[0]]
            self.assertEqual(len(default_calls), 1)
            self.assertIn('test_default_a', default_calls[0][1])

    def test_memory_caps_file_is_fail_closed_even_with_env_override(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_one.py').write_text('import unittest\n', encoding='utf-8')
            (root / 'durations.json').write_text(json.dumps({'test_one': 1.0}), encoding='utf-8')
            missing = root / 'memory-caps.json'
            with (patch.object(rt, 'ROOT', root),
                  patch.object(rt, 'TESTS', root),
                  patch.object(rt, 'DURATIONS', root / 'durations.json'),
                  patch.object(rt, 'MEMORY_CAPS', missing),
                  patch.dict(os.environ, {rt.WORKER_MEMORY_ENV: '256'})):
                with self.assertRaises(SystemExit):
                    rt.memory_caps()
                with self.assertRaises(SystemExit):
                    rt.worker_memory_limit()
                self.assertTrue(rt.check_durations())

    def test_stdout_logs_peak_rss_for_every_unit_beyond_top_five(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            caps_file = root / 'memory-caps.json'
            caps_file.write_text(json.dumps({'schema': rt.MEMORY_CAPS_SCHEMA, 'modules': {}}), encoding='utf-8')
            names = [f'test_u{i}' for i in range(6)]
            for name in names:
                (root / f'{name}.py').write_text(
                    'import unittest\nclass C(unittest.TestCase):\n    def test_ok(self): pass\n',
                    encoding='utf-8',
                )
            buf = io.StringIO()
            env = {'PYTHONPATH': os.pathsep.join([directory, str(ROOT / 'tests')])}
            with (patch.object(rt, 'TESTS', root),
                  patch.object(rt, 'DURATIONS', root / 'durations.json'),
                  patch.object(rt, 'LOCAL_TIMES', root / 'local-times.json'),
                  patch.object(rt, 'MEMORY_CAPS', caps_file),
                  patch.dict(os.environ, env),
                  redirect_stdout(buf)):
                code = rt.main(['--only', ','.join(names), '--jobs', '2'])
            out = buf.getvalue()
            self.assertEqual(code, 0, out)
            rss_lines = [line for line in out.splitlines() if line.startswith('Peak RSS:')]
            self.assertEqual(len(rss_lines), 1, out)
            for name in names:
                self.assertIn(name, rss_lines[0])

    def test_sequential_worker_then_child_peaks_do_not_false_fail(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_seq_peaks.py').write_text(
                'import subprocess, sys, unittest\n'
                'class SeqPeaks(unittest.TestCase):\n'
                '    def test_worker_freed_before_child_alloc(self):\n'
                '        buf = bytearray(70 * 1024 * 1024)\n'
                '        buf[::4096] = b"x" * ((len(buf) + 4095) // 4096)\n'
                '        del buf\n'
                '        subprocess.run([\n'
                '            sys.executable, "-c",\n'
                '            "b = bytearray(70 * 1024 * 1024); b[::4096] = b\'y\' * ((len(b) + 4095) // 4096)",\n'
                '        ], check=True)\n',
                encoding='utf-8',
            )
            env = {'PYTHONPATH': directory, rt.WORKER_MEMORY_ENV: '128'}
            with patch.dict(os.environ, env):
                result = rt.run_unit(('test_seq_peaks', ['test_seq_peaks'], 0))
            self.assertEqual(result['code'], 0, result['output'])
            self.assertLess(result['peak_rss_mib'], 128.0)

    def test_discovery_short_import_rss_spike_caught_deterministically(self):
        rt = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'test_import_spike.py').write_text(
                'import unittest\n'
                '_buf = bytearray(160 * 1024 * 1024)\n'
                '_buf[::4096] = b"z" * ((len(_buf) + 4095) // 4096)\n'
                'class ImportSpike(unittest.TestCase):\n'
                '    def test_ok(self): pass\n',
                encoding='utf-8',
            )
            env = {'PYTHONPATH': directory, rt.WORKER_MEMORY_ENV: '128'}
            with patch.object(rt, 'WORKER_POLL_SECONDS', 5.0), patch.dict(os.environ, env):
                with self.assertRaisesRegex(SystemExit, 'memory cap exceeded: test_import_spike'):
                    rt.list_tests(['test_import_spike'])

    def test_worker_output_replaces_incomplete_utf8(self):
        rt = tool('run-tests')
        worker = rt.run_worker(r'import os, sys; os.write(2, b"truncated: \xe2\x9c"); sys.exit(1)')
        self.assertEqual(worker.returncode, 1)
        self.assertEqual(worker.stderr, 'truncated: \ufffd')

    def test_1294_a_worker_never_gets_the_callers_input(self):
        ours, theirs = socket.socketpair()
        with ours, theirs:
            res = subprocess.run(
                [sys.executable, '-c',
                 'import importlib.util, sys\n'
                 'spec = importlib.util.spec_from_file_location("rt", sys.argv[1])\n'
                 'rt = importlib.util.module_from_spec(spec); spec.loader.exec_module(rt)\n'
                 'print(rt.run_worker("import os; print(os.readlink(\'/proc/self/fd/0\'))").stdout.strip())',
                 str(ROOT / 'tools/run-tests.py')],
                stdin=theirs, capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(res.stdout.strip(), '/dev/null', res.stderr)

    def test_every_unit_lands_in_exactly_one_shard(self):
        rt = tool('run-tests')
        plan = rt.units(rt.modules(), rt.recorded())
        for count in (1, 2, 3, 5):
            seen = []
            for index in range(1, count + 1):
                seen += [label for label, _, _ in rt.shard(plan, index, count)[0]]
            self.assertEqual(sorted(seen), sorted(label for label, _, _ in plan), count)
        self.assertEqual({label.split('[')[0] for label, _, _ in plan}, set(rt.modules()))

    def test_a_split_module_runs_every_one_of_its_tests_once(self):
        rt = tool('run-tests')
        slow = max(rt.recorded().items(), key=lambda kv: kv[1])[0]
        ids = rt.test_ids(slow)
        chunks = [names for label, names, _ in rt.units([slow], {slow: rt.SPLIT_SECONDS * 3})]
        self.assertGreater(len(chunks), 1)
        self.assertEqual(sorted(sum(chunks, [])), sorted(ids))

    def test_a_missing_installed_classifier_never_uses_candidate_guide_rules(self):
        planner = tool('ci-plan')
        with patch.object(planner, 'trusted_classifier', side_effect=FileNotFoundError('not installed')):
            for base in ('HEAD', 'origin/main', 'missing'):
                self.assertEqual(planner.plan(base), {'tests': 'all', 'modules': ''})

    def test_renaming_an_installed_guide_keeps_its_old_path_in_the_plan(self):
        planner = tool('ci-plan')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            support.git_repo(root, {'docs/run/ADMIN.md': 'the same guide\n'})
            support.git(root, 'config', 'diff.renames', 'true')
            base = support.git(root, 'rev-parse', 'HEAD').stdout.strip()
            support.git(root, 'mv', 'docs/run/ADMIN.md', 'docs/NOTES.md')
            support.git(root, 'commit', '-qm', 'rename the guide')
            with patch.object(planner, 'ROOT', root):
                paths = planner.changed(base, 'HEAD')
            self.assertEqual(set(paths), {'docs/run/ADMIN.md', 'docs/NOTES.md'})
            with patch.object(planner, 'trusted_classifier', side_effect=FileNotFoundError('not installed')):
                self.assertEqual(planner.plan(base), {'tests': 'all', 'modules': ''})

    def test_runner_strips_orca_terminal_wrapper_dirs_from_worker_path_without_weakening_guard(self):
        runner = tool('run-tests')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            repo_wrapper = ROOT / 'kit/orca-terminal'
            wrapper_link = root / 'wrapper-link'
            wrapper_link.symlink_to(repo_wrapper)
            (root / 'test_wrapper_path_fixture.py').write_text(
                'import os, pathlib, shutil, subprocess, tempfile, unittest\n'
                'import native_guard, support\n'
                'class WrapperPathFixture(unittest.TestCase):\n'
                '    def test_git_fixture_uses_system_git(self):\n'
                '        self.assertEqual(shutil.which("git"), "/usr/bin/git")\n'
                '        with tempfile.TemporaryDirectory() as repo_dir:\n'
                '            repo = pathlib.Path(repo_dir)\n'
                '            support.git_repo(repo, {"sample.txt": "ok\\n"})\n'
                '            out = support.git(repo, "rev-parse", "--is-inside-work-tree").stdout.strip()\n'
                '            self.assertEqual(out, "true")\n'
                '    def test_direct_installed_om_program_still_refused(self):\n'
                '        with self.assertRaises(native_guard.DefaultNativePortCalled):\n'
                '            subprocess.run(["/usr/local/lib/om/orca-terminal/git", "--version"], check=False)\n',
                encoding='utf-8',
            )
            polluted = os.pathsep.join([
                '/usr/local/lib/om/orca-terminal',
                '/usr/local/lib/om/orca-terminal/',
                str(repo_wrapper),
                str(repo_wrapper) + '/',
                str(wrapper_link),
                '/usr/bin',
                '/bin',
            ])
            with patch.dict(os.environ, {'PYTHONPATH': directory, 'PATH': polluted}):
                clean = runner.run_unit((
                    'test_wrapper_path_fixture_git',
                    ['test_wrapper_path_fixture.WrapperPathFixture.test_git_fixture_uses_system_git'],
                    0,
                ))
                refused = runner.run_unit((
                    'test_wrapper_path_fixture_direct',
                    ['test_wrapper_path_fixture.WrapperPathFixture.test_direct_installed_om_program_still_refused'],
                    0,
                ))
        self.assertEqual(clean['code'], 0, clean['output'])
        self.assertEqual(clean['guard_hits'], 0, clean['output'])
        self.assertEqual(refused['guard_hits'], 1, refused['output'])
        self.assertNotEqual(refused['code'], 0, refused['output'])


class InstalledFilesGuardTests(unittest.TestCase):
    """#1319: five tests passed only on a computer with OS installed, or only as user 1000, and stopped a ship."""

    #: Places that pretend to be user 1000, for each file. They may only become fewer.
    USER_1000 = dict(line.split() for line in """
        support.py 1
        test_admin.py 1
        test_admin_cli.py 6
        test_admin_setup.py 1
        test_agent.py 4
        test_auth_heal.py 2
        test_auth_registry.py 1
        test_browser_commands.py 2
        test_browser_controller.py 1
        test_browser_facade.py 1
        test_browser_host.py 1
        test_browser_preserve.py 2
        test_browser_tls.py 1
        test_coordinator_launch.py 1
        test_core.py 1
        test_doctor.py 2
        test_hermes_env.py 1
        test_hermes_preserve.py 1
        test_monitor.py 2
        test_om_projection.py 1
        test_orca.py 1
        test_orca_maintenance.py 1
        test_owner_pts.py 1
        test_password_manager.py 1
        test_pm_cli.py 1
        test_pm_preserve.py 1
        test_preview.py 1
        test_project_contract.py 1
        test_project_create.py 2
        test_rebuild.py 1
        test_release_lane.py 4
        test_retention.py 2
        test_roles_thin.py 1
        test_seat_report.py 2
        test_secrets.py 5
        test_secrets_access_289.py 2
        test_secrets_setup.py 1
        test_worktree.py 2
    """.strip().splitlines())

    def test_no_file_gets_another_place_that_pretends_to_be_user_1000(self):
        place = re.compile(r"get(?:e?uid)'?,\s*return_value=1000\b")
        for path in sorted((ROOT / 'tests').glob('*.py')):
            with self.subTest(file=path.name):
                self.assertLessEqual(
                    len(place.findall(path.read_text())), int(self.USER_1000.get(path.name, 0)),
                    'A hosted machine is user 1001. Use os.getuid(), the account that owns the files the test makes.')

    def test_the_hidden_folders_are_the_ones_the_kit_installs_to(self):
        import om_core
        import landlock
        self.assertLessEqual({str(om_core.INSTALLED), str(om_core.ETC)}, set(landlock.INSTALLED))

    def test_a_command_with_no_write_can_write_only_elsewhere(self):
        with tempfile.TemporaryDirectory() as refused, tempfile.TemporaryDirectory() as allowed:
            for folder, written in ((refused, False), (allowed, True)):
                with self.subTest(written=written):
                    subprocess.run([sys.executable, str(ROOT / 'tests/landlock.py'), '--no-write', refused, 'sh', '-c',
                                    'echo x > "$1/file"; mkdir "$1/folder"', 'sh', folder], capture_output=True)
                    self.assertEqual(sorted(os.listdir(folder)), ['file', 'folder'] if written else [])

    def test_a_test_that_would_mount_under_the_guard_fails_and_never_skips(self):
        import native_guard
        mounts = (['unshare', '-Urm', 'true'], ['/usr/bin/unshare', '--user', '--mount-proc', '--fork', 'true'])
        with patch.object(native_guard, 'hit') as hit:
            for hidden, commands, calls in ((True, mounts, 2), (True, [['unshare', '--user', 'true']], 0),
                                            (False, mounts, 0)):
                with self.subTest(hidden=hidden, calls=calls), patch.object(native_guard, '_HIDDEN', hidden):
                    hit.reset_mock()
                    for words in commands:
                        native_guard._launch(words, None, None)
                    self.assertEqual(hit.call_count, calls)

    def test_a_refused_installed_file_is_not_there_and_any_other_refusal_stays(self):
        import errno
        import landlock
        import native_guard

        def refuse(path, *args, **kwargs):
            raise PermissionError(errno.EACCES, 'Permission denied', path)
        with tempfile.TemporaryDirectory() as folder:
            installed, other = os.path.join(folder, 'installed'), os.path.join(folder, 'installed-elsewhere/file')
            with patch.object(landlock, 'INSTALLED', (installed,)), \
                 patch.dict(native_guard._real, {'open': refuse, 'os_open': refuse}):
                for name, call in (('open', native_guard._open_file),
                                   ('os.open', lambda path: native_guard._os_open(path, os.O_RDONLY))):
                    with self.subTest(call=name):
                        self.assertRaises(FileNotFoundError, call, os.path.join(installed, 'lib/file.py'))
                        self.assertRaises(PermissionError, call, other)

    def test_a_guarded_process_and_its_children_cannot_read_the_installed_files(self):
        code = """if True:
            import os, pathlib, subprocess, sys
            sys.path.insert(0, sys.argv[1])
            import landlock
            root = pathlib.Path(sys.argv[2])
            secret, other = root / 'lib/installed/policy.json', root / 'lib/other/file'
            assert secret.read_text() == 'policy'
            assert landlock.hide_installed([str(root / 'lib/installed'), str(root / 'absent')]) is True
            try:
                secret.read_text()
            except PermissionError:
                print('refused')
            print(subprocess.run(['cat', str(secret)], capture_output=True).returncode)
            print(other.read_text(), secret.stat().st_uid == other.stat().st_uid)
            os.rename(other, root / 'lib/third/moved')
            print((root / 'lib/third/moved').read_text())
        """
        with tempfile.TemporaryDirectory() as d:
            for name, text in (('installed/policy.json', 'policy'), ('other/file', 'text'), ('third/file', '')):
                path = pathlib.Path(d) / 'lib' / name
                path.parent.mkdir(parents=True)
                path.write_text(text)
            done = subprocess.run([sys.executable, '-c', code, str(ROOT / 'tests'), d], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, 'refused\n1\ntext True\ntext\n'), done.stderr)

    def test_the_guard_is_off_only_for_live_tests_and_where_nothing_is_installed(self):
        import landlock
        runner = tool('run-tests')
        for live in (False, True):
            with self.subTest(live=live), patch.object(runner, 'LIVE', live), \
                    patch.object(landlock, 'hide_installed') as hide, \
                    patch.dict(os.environ, BASH_ENV='/usr/local/lib/om/templates/orca-bash-env.sh'):
                runner.hide_installed()
                self.assertEqual(hide.call_count, 0 if live else 1)
                self.assertEqual('BASH_ENV' in os.environ, live)
        with patch.object(landlock, 'refuse') as refuse, patch.object(landlock, 'available', return_value=False):
            self.assertFalse(landlock.hide_installed(['/no/such/folder']))
            with self.assertRaises(SystemExit) as stopped:
                landlock.hide_installed([str(ROOT)])
        refuse.assert_not_called()
        self.assertIn('lacks Landlock', stopped.exception.code)


class RunnerPriorityTests(unittest.TestCase):
    """#1314: a test run lowers its own priority; the release gate's runs keep theirs."""

    def nice(self, start, **extra):
        env = {name: value for name, value in os.environ.items() if name != 'OM_FULL_GATE_LOCK'}
        code = ('import importlib.util, os, sys\n'
                'os.nice(int(sys.argv[2]) - os.getpriority(os.PRIO_PROCESS, 0))\n'
                'spec = importlib.util.spec_from_file_location("runner", sys.argv[1])\n'
                'runner = importlib.util.module_from_spec(spec); spec.loader.exec_module(runner)\n'
                'runner.lower_priority(); print(os.getpriority(os.PRIO_PROCESS, 0))\n')
        done = subprocess.run([sys.executable, '-c', code, str(ROOT / 'tools/run-tests.py'), str(start)],
                              env={**env, **extra}, capture_output=True, text=True, check=True)
        return int(done.stdout)

    def test_a_run_lowers_itself_to_15_and_never_raises_itself(self):
        now = os.getpriority(os.PRIO_PROCESS, 0)
        self.assertEqual(self.nice(now), max(now, 15))
        self.assertEqual(self.nice(max(now, 17)), max(now, 17))

    def test_a_run_of_the_release_gate_keeps_its_priority(self):
        now = os.getpriority(os.PRIO_PROCESS, 0)
        self.assertEqual(self.nice(now, OM_FULL_GATE_LOCK='/tmp/om-full-gate.lock'), now)

    def test_the_program_lowers_itself_before_it_starts_anything(self):
        source = (ROOT / 'tools/run-tests.py').read_text()
        self.assertTrue(source.endswith("if __name__ == '__main__':\n    lower_priority()\n    hide_installed()\n    sys.exit(main())\n"))


class ReleaseStepTests(unittest.TestCase):
    def script(self):
        return (ROOT / 'tests/run.sh').read_text()

    def gate(self, *words, verify=0):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'tests').mkdir()
            (root / 'tests/run.sh').write_text(self.script())
            (root / 'tools').mkdir()
            command = '''import json, os, pathlib, sys
name = pathlib.Path(__file__).name
with open(os.environ['P1_GATE_LOG'], 'a') as stream:
    stream.write(json.dumps([name, *sys.argv[1:]]) + '\\n')
if name == 'verify-release.py':
    sys.exit(int(os.environ['P1_VERIFY_EXIT']))
'''
            for name in ('check-syntax', 'check-secrets', 'check-command-guidance', 'render-command-reference',
                         'render-capabilities', 'render-workflow', 'render-model-strategy', 'render-inventory', 'gen-theme',
                         'run-tests', 'verify-release'):
                (root / ('tools/' + name + '.py')).write_text(command)
            log = root / 'calls.jsonl'
            result = subprocess.run(['bash', str(root / 'tests/run.sh'), *words], capture_output=True, text=True,
                                    env=dict(os.environ, P1_GATE_LOG=str(log), P1_VERIFY_EXIT=str(verify),
                                             OM_FULL_GATE_LOCK=str(root / 'om-full-gate.lock')))
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return result, calls

    def test_a_whole_suite_run_names_its_lock_so_every_gate_keeps_its_priority(self):
        # Pin releases and the install gate start tests/run.sh without the variable (#1314).
        for words, named in ((('tests',), True), (('tests', '--only', 'test_cli'), False)):
            with self.subTest(words), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                (root / 'tests').mkdir()
                (root / 'tools').mkdir()
                lock = root / 'full-gate.lock'
                script = self.script()
                self.assertEqual(script.count('/tmp/om-full-gate.lock'), 1)
                (root / 'tests/run.sh').write_text(script.replace('/tmp/om-full-gate.lock', str(lock)))
                (root / 'tools/run-tests.py').write_text(
                    'import os; print("lock=" + os.environ.get("OM_FULL_GATE_LOCK", ""))')
                env = {name: value for name, value in os.environ.items() if name != 'OM_FULL_GATE_LOCK'}
                done = subprocess.run(['bash', str(root / 'tests/run.sh'), *words], env=env, capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn('lock=' + (str(lock) if named else '') + '\n', done.stdout)

    def test_static_checks_generated_model_strategy(self):
        result, calls = self.gate('static')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(['render-model-strategy.py', '--check'], calls)

    def test_release_requires_manifest_then_strict_evidence_at_the_selected_base(self):
        for words, base in (((), 'origin/main'), (('--base', 'last-reviewed-commit'), 'last-reviewed-commit')):
            with self.subTest(words):
                result, calls = self.gate('release', *words)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [['verify-release.py']])

    def test_release_stops_on_either_required_check_failure(self):
        result, calls = self.gate('release', verify=17)
        self.assertEqual(result.returncode, 17)
        self.assertEqual(calls, [['verify-release.py']])

    def test_static_and_the_existing_pin_gate_keep_evidence_informational(self):
        for mode in ('static', 'all'):
            with self.subTest(mode):
                result, calls = self.gate(mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(['verify-release.py'], calls)
                self.assertFalse(any('--require' in call for call in calls))

    def test_invalid_release_arguments_fail_before_running_a_check(self):
        for words in (('--base',), ('--base', ''), ('--unknown', 'ref'), ('--base', 'ref', 'extra')):
            with self.subTest(words):
                result, calls = self.gate('release', *words)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, [])


class WholeSuiteLockTests(unittest.TestCase):
    """tests/run.sh takes the host's one whole-suite lock itself, so no agent needs to know a lock path. Only the
    whole-suite modes wait; static, focused, shard and list runs never do; without flock it is a no-op; the exit
    code is the suite's own."""
    STUB = """import json, os, pathlib, sys
with open(os.environ['LOCK_LOG'], 'a') as stream:
    timing = os.environ.get('OM_SUITE_LOCK_WAIT_US')
    stream.write(json.dumps([pathlib.Path(__file__).name, *sys.argv[1:], timing, os.path.exists('/proc/self/fd/9')]) + '\\n')
sys.exit(int(os.environ.get('LOCK_EXIT', '0')) if pathlib.Path(__file__).name == 'run-tests.py' else 0)
"""
    NAMES = ('check-syntax', 'check-secrets', 'check-command-guidance', 'render-command-reference',
             'render-capabilities', 'render-workflow', 'render-model-strategy', 'render-inventory', 'gen-theme',
             'run-tests', 'ci-plan', 'verify-release')

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / 'tests').mkdir()
        shutil.copyfile(ROOT / 'tests/run.sh', self.root / 'tests/run.sh')
        (self.root / 'tools').mkdir()
        for name in self.NAMES:
            (self.root / ('tools/' + name + '.py')).write_text(self.STUB)
        self.log = self.root / 'calls.jsonl'
        self.lock = self.root / 'om-full-gate.lock'

    def start(self, *words, exit_code=0, path=None, runtime=None):
        env = dict(os.environ, LOCK_LOG=str(self.log), LOCK_EXIT=str(exit_code),
                   OM_FULL_GATE_LOCK=str((runtime or self.root) / 'om-full-gate.lock'))
        if path is not None:
            env['PATH'] = path
        return subprocess.Popen([shutil.which('bash'), str(self.root / 'tests/run.sh'), *words], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def held(self):
        import fcntl
        stream = open(self.lock, 'a')
        self.addCleanup(stream.close)
        fcntl.flock(stream, fcntl.LOCK_EX)
        return stream

    @unittest.skipUnless(shutil.which('flock'), 'flock is not installed')
    def test_selected_and_static_runs_never_wait_for_a_held_lock(self):
        self.held()
        expected = {'static': 'run-tests.py', 'plan': 'ci-plan.py', 'release': 'verify-release.py',
                    'tests': 'run-tests.py'}
        for words in (('static',), ('plan',), ('release',), ('tests', '--only', 'test_docs'),
                      ('tests', '--only=test_docs'), ('tests', '--shard', '1/4'), ('tests', '--shard=1/4'),
                      ('tests', '--list')):
            with self.subTest(words):
                self.log.unlink(missing_ok=True)
                proc = self.start(*words)
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0, err)
                self.assertNotIn('waiting', err)
                self.assertEqual(self.calls()[-1][0], expected[words[0]])
                if words == ('static',):
                    self.assertIn('--check-durations', self.calls()[-1])
                if words == ('release',):
                    self.assertEqual([call[0] for call in self.calls()], ['verify-release.py'])
                    self.assertEqual(self.calls()[-1][1:-2], [])
                self.assertIsNone(self.calls()[-1][-2])

    def static_stubs(self, body):
        checks = [name for name in self.NAMES if name not in ('run-tests', 'ci-plan', 'verify-release')]
        for number, name in enumerate(checks):
            (self.root / f'tools/{name}.py').write_text(
                f'import os, pathlib, sys, time\nname, number, count = {name!r}, {number}, {len(checks)}\n' + body)
        return checks

    def test_a_failed_static_check_fails_the_run_and_every_check_still_reports(self):
        for failing in ({}, {'check-secrets': 3, 'gen-theme': 5}, {'render-inventory': 1}):
            with self.subTest(failing=failing):
                self.log.unlink(missing_ok=True)
                checks = self.static_stubs(      # the first checks end last
                    f'time.sleep((count - number) / 50)\nprint(name)\nsys.stderr.write("err " + name + "\\n")\n'
                    f'sys.exit({failing!r}.get(name, 0))\n')
                proc = self.start('static')
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, next(iter(failing.values()), 0), err)
                named = [line.split()[3].removesuffix('.py') for line in out.splitlines() if line.startswith('FAIL  ')]
                self.assertEqual(sorted(named), sorted(failing), 'each failed check is named, also one that ended first')
                printed = [line for line in out.splitlines() if not line.startswith('FAIL  ')]
                script = (ROOT / 'tests/run.sh').read_text().split('STATIC_CHECKS=(', 1)[1]
                self.assertEqual(printed, sorted(checks, key=lambda name: script.index(f"'{name}.py")))
                self.assertEqual(sorted(err.split()[1::2]), sorted(checks))
                self.assertEqual([call[0] for call in self.calls()], [] if failing else ['run-tests.py'])

    def test_static_checks_run_side_by_side(self):
        started = self.root / 'started'
        started.mkdir()
        self.static_stubs(      # each check ends only when it has seen all the others start
            f'started = pathlib.Path({str(started)!r})\n(started / name).touch()\nend = time.monotonic() + 20\n'
            'while len(list(started.iterdir())) < count:\n'
            '    if time.monotonic() > end:\n        sys.exit(9)\n    time.sleep(0.01)\n')
        proc = self.start('static')
        out, err = proc.communicate(timeout=60)
        self.assertEqual((proc.returncode, out), (0, ''), err)

    def test_no_output_makes_a_failed_static_check_green(self):
        texts = ('', 'tail', '0', 'exit=0', '\N{SUPERSCRIPT TWO}', 'two\n\nlines\n')
        commands = re.findall(r"^  '([^']+)'$", (ROOT / 'tests/run.sh').read_text().split('STATIC_CHECKS=(', 1)[1], re.M)
        for successes in (('tail', '7'), ('exit=7', 'two\n\nlines\n')):
            with self.subTest(successes=successes):
                cases = [(text, 7) for text in texts] + [(text, 0) for text in successes]
                cases.extend([('', 0)] * (len(commands) - len(cases)))
                checks = self.static_stubs(f'text, code = {cases!r}[number]\nsys.stdout.buffer.write(text.encode())\n'
                                           'sys.stdout.flush()\nos._exit(code)\n')
                self.assertEqual(len(checks), len(cases))
                proc = self.start('static')
                out, err = proc.communicate(timeout=60)
                self.assertEqual(proc.returncode, 7, err)
                expected = ''
                for command in commands:
                    text, code = cases[checks.index(command.split('.py')[0])]
                    expected += text if not text or text.endswith('\n') else text + '\n'
                    expected += f'FAIL  static check {command} (exit 7)\n' if code else ''
                self.assertEqual(out, expected)

    @unittest.skipUnless(shutil.which('flock'), 'flock is not installed')
    def test_whole_suite_modes_wait_for_the_lock_then_run(self):
        import threading
        for words in ((), ('all',), ('tests',), ('tests', '--jobs', '4')):
            with self.subTest(words):
                self.log.unlink(missing_ok=True)
                stream = open(self.lock, 'a')
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX)
                proc = self.start(*words)
                watchdog = threading.Timer(30, proc.kill)
                watchdog.start()
                try:
                    line = proc.stderr.readline()
                    self.assertIn('waiting', line)
                    self.assertIn(str(self.lock), line)
                    self.assertEqual(self.calls(), [], 'nothing runs before the lock is free')
                    stream.close()
                    proc.communicate(timeout=30)
                finally:
                    watchdog.cancel()
                    stream.close()
                self.assertEqual(proc.returncode, 0)
                calls = self.calls()
                self.assertEqual(calls[-1][0], 'run-tests.py')
                self.assertTrue(calls[-1][-2].isdecimal())
                self.assertFalse(any(call[-1] for call in calls), 'children run with the lock descriptor closed')

    @unittest.skipUnless(shutil.which('flock'), 'flock is not installed')
    def test_the_lock_keeps_the_suite_exit_code(self):
        for words in ((), ('tests',)):
            with self.subTest(words):
                proc = self.start(*words, exit_code=7)
                proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 7)

    @unittest.skipUnless(shutil.which('flock'), 'flock is not installed')
    def test_missing_monotonic_sample_keeps_the_suite_exit_code(self):
        startup = self.root / 'bash-startup'
        startup.write_text('read() { return 1; }\nunset EPOCHREALTIME\n')
        with patch.dict(os.environ, {'BASH_ENV': str(startup)}):
            proc = self.start('tests', exit_code=7)
            proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 7)
        self.assertIsNone(self.calls()[-1][-2])

    @unittest.skipUnless(shutil.which('flock'), 'flock is not installed')
    def test_a_lock_that_cannot_be_opened_stops_before_the_suite(self):
        for words in ((), ('tests',)):
            with self.subTest(words):
                self.log.unlink(missing_ok=True)
                proc = self.start(*words, runtime=self.root / 'missing')
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 2)
                self.assertIn('not starting an unlocked suite', err)
                self.assertEqual(self.calls(), [])

    def test_a_lock_that_cannot_be_taken_stops_before_the_suite(self):
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for name in ('python3', 'dirname'):
            (bin_dir / name).symlink_to(shutil.which(name))
        (bin_dir / 'flock').write_text('#!' + shutil.which('bash') + '\nexit 1\n')
        (bin_dir / 'flock').chmod(0o755)
        for words in ((), ('tests',)):
            with self.subTest(words):
                self.log.unlink(missing_ok=True)
                proc = self.start(*words, path=str(bin_dir))
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 2)
                self.assertIn('cannot take the whole-suite lock', err)
                self.assertEqual(self.calls(), [])

    def test_without_flock_it_is_a_no_op(self):
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for name in ('python3', 'dirname'):
            (bin_dir / name).symlink_to(shutil.which(name))
        for words, code in (((), 0), (('tests',), 5)):
            with self.subTest(words):
                self.log.unlink(missing_ok=True)
                proc = self.start(*words, exit_code=code, path=str(bin_dir))
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, code, err)
                self.assertEqual(self.calls()[-1][0], 'run-tests.py')
                self.assertFalse(self.lock.exists())

    def test_run_sh_strips_orca_terminal_wrapper_dirs_from_path(self):
        repo_wrapper = self.root / 'kit/orca-terminal'
        repo_wrapper.mkdir(parents=True)
        wrapper_link = self.root / 'wrapper-link'
        wrapper_link.symlink_to(repo_wrapper)
        path_file = self.root / 'seen-path.txt'
        (self.root / 'tools/run-tests.py').write_text(
            'import os, pathlib\n'
            f'pathlib.Path({str(path_file)!r}).write_text(os.environ.get("PATH", ""), encoding="utf-8")\n',
            encoding='utf-8',
        )
        polluted = os.pathsep.join([
            '/usr/local/lib/om/orca-terminal',
            '/usr/local/lib/om/orca-terminal/',
            str(repo_wrapper),
            str(repo_wrapper) + '/',
            str(wrapper_link),
            '/usr/bin',
            '/bin',
        ])
        proc = self.start('tests', '--only', 'test_docs', path=polluted)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        seen = path_file.read_text(encoding='utf-8').split(os.pathsep)
        self.assertEqual(seen, ['/usr/bin', '/bin'])


class ToolShapeTests(unittest.TestCase):
    """Every tool runs on its own, returns an exit code and says PASS or FAIL."""

    def test_watch_has_no_terminal_input_and_starts_no_agent_or_model(self):
        tree = ast.parse((ROOT / 'kit/lib/om_monitor.py').read_text())
        watch = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name.startswith('watch')]
        self.assertEqual(sorted(node.name for node in watch),
                         ['watch', 'watch_change', 'watch_ci', 'watch_mail', 'watch_quiet',
                          'watch_request', 'watch_subject'])
        for node in watch:
            source = ast.unparse(node)
            for banned in ("'terminal', 'send'", 'Popen(', 'subprocess', 'worker-start', 'run-create', 'systemctl'):
                self.assertNotIn(banned, source)
            if node.name != 'watch_mail':                       # the courier's own terminal is the only one created
                self.assertNotIn("'create'", source)

    def test_every_tool_is_executable_and_has_a_main(self):
        for path in sorted((ROOT / 'tools').glob('*.py')):
            with self.subTest(path.name):
                self.assertTrue(path.stat().st_mode & 0o111, path.name + ' is not executable')
                tree = ast.parse(path.read_text())
                self.assertTrue(any(isinstance(n, ast.FunctionDef) and n.name == 'main' for n in tree.body))
                self.assertIsNotNone(ast.get_docstring(tree), path.name + ' has no docstring')

    def test_failure_log_preserves_diagnostic_output_and_counts_progress_lines_only(self):
        runner = tool('run-tests')
        header = '=' * 70 + '\nFAIL: test_demo (test_x.Demo)\n' + '-' * 70 + '\nAssertionError: boom\n'
        raw = (
            '..om-x: subprocess said: permission denied on /run/om-admin/om\n'
            '...\n'
            '.F.\n'
            + header
        )
        out = runner.failure_log(raw)
        self.assertIn('(passed=5; showing failures only)\n', out)
        self.assertIn('om-x: subprocess said: permission denied on /run/om-admin/om', out)
        self.assertIn('FAIL: test_demo', out)
        self.assertNotIn('\n...\n', out)
        self.assertNotIn('\n.F.\n', out)

    def test_command_reference_escapes_table_pipes_while_preserving_raw_help_and_fenced_examples(self):
        from omctl import cli, registry

        renderer = tool('render-command-reference')
        rendered = renderer.render()
        # Every Markdown table row in the generated command reference matches its header column count
        lines = rendered.splitlines()
        in_fence = False
        header_cols = None
        for lineno, line in enumerate(lines, 1):
            if line.startswith('```'):
                in_fence = not in_fence
                header_cols = None
                continue
            if in_fence:
                continue
            if line.startswith('|') and line.endswith('|'):
                unescaped = len(re.findall(r'(?<!\\)\|', line)) - 1
                if header_cols is None:
                    header_cols = unescaped
                else:
                    self.assertEqual(unescaped, header_cols, f'broken Markdown table row at line {lineno}: {line}')
            else:
                header_cols = None
        self.assertIn(r'`--command <where\|text>`', rendered)
        self.assertIn(r'`--prompt <to\|text>`', rendered)
        # Raw terminal help and fenced bash examples preserve unescaped '|'
        step_spec = next(spec for spec in registry.REGISTRY if spec.path == ('tasks', 'board', 'step', 'add'))
        help_info = cli.help_data(step_spec.path, step_spec, step_spec.roles[0])
        self.assertIn('on dev, in your own SSH shell|sudo systemctl reboot', '\n'.join(help_info['examples']))
        self.assertIn('--command <where|text>', registry.HELP_OPTIONS[('tasks', 'board', 'step', 'add')])
        self.assertIn('--command <where|text>', registry.HELP_OPTIONS[('tasks', 'ask')])
        self.assertIn("'on dev, in your own SSH shell|sudo systemctl reboot'", rendered)


class SuiteHygieneTests(unittest.TestCase):
    """The rules the suite keeps, so a test cannot quietly depend on this machine."""

    @staticmethod
    def files():
        return sorted((ROOT / 'tests').glob('test_*.py'))

    def _facts(self, path):
        cls = type(self)
        if '_file_facts' not in cls.__dict__:
            cls._file_facts = {}
            cls.addClassCleanup(delattr, cls, '_file_facts')
        if path not in cls._file_facts:
            try:
                # Readers inspect the same top-level nodes without mutating them.
                cls._file_facts[path] = tuple(ast.parse(path.read_text()).body)
            except (OSError, SyntaxError, ValueError) as error:
                cls._file_facts[path] = error.with_traceback(None)
        facts = cls._file_facts[path]
        if isinstance(facts, Exception):
            # The caller decides whether this failure belongs to a subtest.
            raise facts.with_traceback(None)
        return facts

    def test_every_test_file_imports_support_first(self):
        for path in self.files():
            with self.subTest(path.name):
                body = self._facts(path)
                first = [n for n in body if isinstance(n, (ast.Import, ast.ImportFrom))
                         and not (isinstance(n, ast.Import) and n.names[0].name in sys.stdlib_module_names)
                         and not (isinstance(n, ast.ImportFrom) and (n.module or '').split('.')[0] in sys.stdlib_module_names)]
                self.assertTrue(first and isinstance(first[0], ast.Import) and first[0].names[0].name == 'support',
                                path.name + ' must import support before any kit module')

    def test_one_main_guard_at_the_end_of_every_file(self):
        for path in self.files():
            with self.subTest(path.name):
                body = self._facts(path)
                guards = [n for n in body if isinstance(n, ast.If) and '__main__' in ast.unparse(n.test)]
                self.assertEqual(len(guards), 1)
                self.assertIs(body[-1], guards[0], 'a class after the guard never runs directly')

    def test_live_classes_are_gated_and_only_they_are_named_live(self):
        for path in self.files():
            body = self._facts(path)
            for node in body:
                if isinstance(node, ast.ClassDef) and node.name.startswith('Live'):
                    with self.subTest(path.name + ':' + node.name):
                        self.assertIn('requires_live', [ast.unparse(d) for d in node.decorator_list])

    def test_mocked_socket_guards_block_only_live_broker_endpoints(self):
        from unittest.mock import Mock, patch
        for wrapper, real_name in ((support._socket_connect, '_REAL_SOCKET_CONNECT'),
                                   (support._socket_connect_ex, '_REAL_SOCKET_CONNECT_EX')):
            with self.subTest(wrapper=wrapper.__name__), patch.object(support, real_name, return_value=0) as real:
                for address in ('/run/om-secrets/broker.sock', b'/run/om-secrets/relay.sock',
                                '/run/om-secrets/../om-secrets/broker.sock'):
                    with self.assertRaises(AssertionError):
                        wrapper(Mock(), address)
                real.assert_not_called()
                self.assertEqual(wrapper(Mock(), '/tmp/private-fixture.sock'), 0)
                self.assertEqual(wrapper(Mock(), ('127.0.0.1', 12345)), 0)
                self.assertEqual(real.call_count, 2)

    def test_a_live_preview_of_this_machine_never_reaches_a_mocked_sweep(self):
        probe = textwrap.dedent("""
            import pathlib, sys
            sys.path[:0] = sys.argv[1:3]
            import om_core
            om_core.LOCAL_REG = pathlib.Path(sys.argv[3])       # the host's registry, with one live preview
            if sys.argv[4] == 'mocked':
                import support
            import om_monitor
            health = om_monitor.collect_preview_health(systemctl_runner=lambda argv, timeout: (1, ''))
            print(health['status'], sorted(health['items']))
        """)
        record = {'id': 'made-up', 'project': 'example', 'port': 20001, 'access': 'public', 'health_path': '/',
                  'type': 'ephemeral', 'ttl_minutes': 60, 'hostname': 'made-up.dev.example.com',
                  'expires_at': '2099-01-01T00:00:00+00:00'}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'made-up.json'
            path.write_text(json.dumps(record))
            seen = [subprocess.run([sys.executable, '-c', probe, str(ROOT / 'kit/lib'), str(ROOT / 'tests'), tmp, mode],
                                   capture_output=True, text=True, timeout=30,
                                   env={**os.environ, 'OM_LIVE_TESTS': '0'}) for mode in ('host', 'mocked')]
        self.assertIn('made-up', seen[0].stdout, seen[0].stderr)
        self.assertEqual(seen[1].stdout, 'none []\n', seen[1].stderr)

    def test_the_owner_is_never_resolved_through_this_machine(self):
        import pwd
        import om_core
        if support.LIVE:
            self.skipTest('the guard is lifted for live runs')
        with self.assertRaises(KeyError):
            pwd.getpwnam(om_core.OWNER)


class HygieneCacheTests(unittest.TestCase):
    def test_failures_keep_their_named_test_and_subtest_and_the_next_run_reads_again(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        methods = (
            'test_every_test_file_imports_support_first',
            'test_one_main_guard_at_the_end_of_every_file',
            'test_live_classes_are_gated_and_only_they_are_named_live',
        )
        main = 'if __name__ == "__main__":\n    pass\n'
        good = 'import support\n' + main

        def run(files):
            paths = []
            for name, source in files.items():
                path = root / name
                path.write_text(source)
                paths.append(path)
            result = unittest.TestResult()
            with patch.object(SuiteHygieneTests, 'files', return_value=paths):
                unittest.TestSuite(SuiteHygieneTests(name) for name in methods).run(result)
            return result

        result = run({
            'imports.py': 'import om_core\n' + good,
            'guard.py': good + 'class Late: pass\n',
            'live.py': 'import support\nclass LiveUngated: pass\n' + main,
        })
        self.assertEqual(result.errors, [])
        self.assertEqual([(test.test_case._testMethodName, test._message) for test, _ in result.failures], [
            (methods[0], 'imports.py'), (methods[1], 'guard.py'), (methods[2], 'live.py:LiveUngated'),
        ])
        bad = run({'malformed.py': 'def incomplete(\n'})
        self.assertEqual(bad.failures, [])
        self.assertEqual([test.id().split('SuiteHygieneTests.', 1)[1] for test, _ in bad.errors], [
            methods[0] + ' [malformed.py]', methods[1] + ' [malformed.py]', methods[2],
        ])
        self.assertTrue(all('SyntaxError:' in error for _, error in bad.errors))
        self.assertTrue(run({'malformed.py': good}).wasSuccessful())


class NodeEvalStaticCheckTests(unittest.TestCase):
    """#1082: tests pass inline JS to Node on stdin (`node -`), not via `-e` / `--eval`."""

    def test_rejects_node_eval_subprocesses_and_allows_stdin_and_cmdline_fixtures(self):
        syntax = tool('check-syntax')
        bad_cases = (
            'import subprocess\nsubprocess.run(["node", "-e", "console.log(1)"])\n',
            'import subprocess\nsubprocess.run(["node", "--input-type=module", "--eval", "console.log(1)"])\n',
            'import subprocess\nsubprocess.Popen(["node", "--eval=1"])\n',
            'import shutil, subprocess\nNODE = shutil.which("node")\nsubprocess.run([NODE, "-e", "1"])\n',
            'import shutil, subprocess\nsubprocess.check_output([shutil.which("node"), "-e", "1"])\n',
            'import asyncio, shutil\nasync def f():\n    await asyncio.create_subprocess_exec(shutil.which("node"), "-e", "1")\n',
            'import subprocess\ncmd = ["node", "-e", "1"]\nsubprocess.run(cmd)\n',
        )
        for src in bad_cases:
            with self.subTest(bad=src):
                errors = syntax.check_node_eval('tests/test_example.py', ast.parse(src, filename='tests/test_example.py'))
                self.assertTrue(errors, 'must reject: ' + src)
        good_cases = (
            'import subprocess\nsubprocess.run(["node", "-"], input="console.log(1)", text=True)\n',
            'import subprocess\nsubprocess.run(["node", "--input-type=module", "-", "-e"], input="console.log(1)", text=True)\n',
            'import subprocess\nsubprocess.run(["/usr/bin/git", "cat-file", "-e", "HEAD"])\n',
            'class Fake:\n    def f(self):\n        self.add_proc(305, 1, cmdline=["node", "-e", "x" * 70000])\n',
        )
        for src in good_cases:
            with self.subTest(good=src):
                errors = syntax.check_node_eval('tests/test_example.py', ast.parse(src, filename='tests/test_example.py'))
                self.assertEqual(errors, [], 'must allow: ' + src)
        # No test path is exempt from the node -e check.
        self.assertFalse(hasattr(syntax, 'NODE_E_ALLOWLIST'))
        for sample_path in (
            'tests/test_browser_ui.py',
            'tests/test_browser_ui_layout.py',
            'tests/test_browser_controller.py',
            'tests/test_telegram_relay.py',
            'tests/test_site_routes.py',
            'tests/test_om_board.py',
        ):
            with self.subTest(sample_path=sample_path):
                errors = syntax.check_node_eval(sample_path, ast.parse(bad_cases[0], filename=sample_path))
                self.assertTrue(errors, 'must reject node -e in ' + sample_path)


if __name__ == '__main__':
    unittest.main()
