"""The single root rules link in checkouts, releases and installs, and commit credits."""
import support  # noqa: F401  (first: pins the test environment and sys.path)
from support import ROOT, git, git_repo, tool

from contextlib import redirect_stdout
import hashlib
import io
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ce_install as inst
import ce_protected_tree as pt

LINK_HASH = hashlib.sha256(b'symlink\0AGENTS.md').hexdigest()

REFUSED_LINKS = (
    ('another_name', 'OTHER.md', 'AGENTS.md'),
    ('target_dot', 'CLAUDE.md', './AGENTS.md'),
    ('target_other', 'CLAUDE.md', 'README.md'),
    ('target_parent', 'CLAUDE.md', '../AGENTS.md'),
    ('target_abs', 'CLAUDE.md', '/etc/passwd'),
    ('subfolder', 'docs/CLAUDE.md', 'AGENTS.md'),
)


class ClaudeLinkTests(unittest.TestCase):
    """Exact root CLAUDE.md -> AGENTS.md exception for ce_protected_tree, ce_install, check-secrets and AGENTS.md."""

    def make_repo(self, files, *, symlink=None):
        repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'repo'
        git_repo(repo, files)
        if symlink is not None:
            rel, target = symlink
            link = repo / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, link)
            git(repo, 'add', rel)
            git(repo, 'commit', '-q', '-m', 'add ' + rel)
        return repo

    def manifest(self, root, name, expected):
        script = tool(name)
        output = io.StringIO()
        with (patch.object(script, 'ROOT', root), patch.object(script, 'MANIFEST', root / 'SHA256SUMS'),
              redirect_stdout(output)):
            result = script.main()
        self.assertEqual(result, expected, output.getvalue())

    def test_repository_has_the_manifested_link(self):
        self.assertEqual(os.readlink(ROOT / 'CLAUDE.md'), 'AGENTS.md')
        if (ROOT / 'RELEASE.json').is_file():
            self.assertFalse(any(line.endswith('  CLAUDE.md') for line in (ROOT / 'SHA256SUMS').read_text().splitlines()))
        else:
            self.assertIn(LINK_HASH + '  CLAUDE.md', (ROOT / 'SHA256SUMS').read_text().splitlines())

    def test_root_link_round_trip(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.manifest(repo, 'make-manifest', 0)
        sums = repo / 'SHA256SUMS'
        self.assertIn(LINK_HASH + '  CLAUDE.md', sums.read_text().splitlines())
        self.manifest(repo, 'verify-release', 0)
        git(repo, 'add', 'SHA256SUMS')
        git(repo, 'commit', '-qm', 'record manifest')
        tree = repo.parent / 'tree'
        pt.materialize(repo, git(repo, 'rev-parse', 'HEAD').stdout.strip(), tree, as_root=False)
        self.manifest(tree, 'verify-release', 0)
        sums.write_text(sums.read_text().replace(LINK_HASH, hashlib.sha256(b'rules\n').hexdigest()))
        self.manifest(repo, 'verify-release', 1)

    def test_link_line_must_be_unique_and_canonical(self):
        repo = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.manifest(repo, 'make-manifest', 0)
        sums = repo / 'SHA256SUMS'
        original = sums.read_text()
        for alias in ('CLAUDE.md', './CLAUDE.md', 'CLAUDE.md/'):
            with self.subTest(alias=alias):
                sums.write_text(original + LINK_HASH + '  ' + alias + '\n')
                self.manifest(repo, 'verify-release', 1)

    def assert_refused_link(self, rel, target):
        repo = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=(rel, target))
        self.manifest(repo, 'make-manifest', 1)
        (repo / 'SHA256SUMS').write_text(hashlib.sha256(b'rules\n').hexdigest() + '  AGENTS.md\n'
                                         + LINK_HASH + '  ' + rel + '\n')
        self.manifest(repo, 'verify-release', 1)

    def test_manifest_refuses_another_name(self):
        self.assert_refused_link('OTHER.md', 'AGENTS.md')

    def test_manifest_refuses_another_target(self):
        for label, rel, target in REFUSED_LINKS:
            if rel == 'CLAUDE.md':
                with self.subTest(label=label):
                    self.assert_refused_link(rel, target)

    def test_manifest_refuses_subfolder(self):
        self.assert_refused_link('docs/CLAUDE.md', 'AGENTS.md')

    def test_regular_file_cannot_claim_the_link_digest(self):
        repo = self.make_repo({'CLAUDE.md': 'symlink\0AGENTS.md'})
        (repo / 'SHA256SUMS').write_text(LINK_HASH + '  CLAUDE.md\n')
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

    def test_cut_archive_reaches_the_protected_reader_and_its_own_verifier(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        archive, tree = tmp / 'os-0.6.631.tar.gz', tmp / 'tree'
        repo = ROOT
        if not (repo / '.git').exists():
            # Tests shipped in an archive have no commit history to build from.
            repo = self.make_repo({'AGENTS.md': (ROOT / 'AGENTS.md').read_text(),
                                   'tools/verify-release.py': (ROOT / 'tools/verify-release.py').read_text()},
                                  symlink=('CLAUDE.md', 'AGENTS.md'))
        commit = git(repo, 'rev-parse', 'HEAD').stdout.strip()
        builder = tool('build-release')
        built = builder.build_archive(repo, commit, '0.6.631', archive)
        builder.verify_archive(archive, expected_commit=commit)
        pt.unpack_archive(archive, tree, 'os-0.6.631')
        self.assertEqual(pt.verify_manifest_tree(tree)[0], built['files'])
        self.assertEqual(os.readlink(tree / 'CLAUDE.md'), 'AGENTS.md')
        checked = subprocess.run([sys.executable, '-I', '-B', str(tree / 'tools/verify-release.py')],
                                 env={'PATH': ''}, capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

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

    def test_unpack_and_install_with_and_without_link(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        base = {'VERSION': '5.0.0\n', 'AGENTS.md': 'rules\n', 'kit/lib/ce_demo.py': 'V = 1\n',
                'kit/lib/ce_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
                'kit/bin/omctl': '#!/usr/bin/env python3\nprint("ok")\n',
                **{'docs/' + n: 'Policy\n' for n in inst._inventory.RUNTIME_POLICY_DOCUMENTS}}
        for label, extra, symlink in (('link', {}, ('CLAUDE.md', 'AGENTS.md')), ('regular', {'CLAUDE.md': '@AGENTS.md\n'}, None)):
            with self.subTest(label=label):
                repo = self.make_repo({**base, **extra}, symlink=symlink)
                os.chmod(repo / 'kit/bin/omctl', 0o755)
                git(repo, 'add', 'kit/bin/omctl')
                git(repo, 'commit', '-q', '--allow-empty', '-m', 'exec bit')
                head = git(repo, 'rev-parse', 'HEAD').stdout.strip()
                out = tmp / ('out-' + label)
                chmods, real_chmod = [], os.chmod
                with patch.object(pt.os, 'chmod', side_effect=lambda p, m, *a, **k: (chmods.append(pathlib.Path(p)), real_chmod(p, m, *a, **k))[1]):
                    pt.materialize(repo, head, out, as_root=False)
                self.assertEqual((out / 'CLAUDE.md').is_symlink(), symlink is not None)
                if symlink is not None:
                    self.assertEqual(os.readlink(out / 'CLAUDE.md'), 'AGENTS.md')
                    self.assertNotIn(out / 'CLAUDE.md', chmods)
                else:
                    self.assertEqual((out / 'CLAUDE.md').read_bytes(), b'@AGENTS.md\n')
                mode_before = stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode)
                self.assertNotIn('CLAUDE.md', inst.source_files(out / 'kit'))
                dest, bindir = tmp / ('inst-' + label), tmp / ('bin-' + label)
                bindir.mkdir()
                with (patch.object(inst, 'KIT', out / 'kit'), patch.object(inst, 'DEST', dest),
                      patch.object(inst, 'ROLLBACK', tmp / ('rb-' + label)), patch.object(inst, 'BINDIR', bindir)):
                    inst._sync_source('dev')
                self.assertEqual((dest / 'lib/ce_demo.py').read_text(), 'V = 1\n')
                self.assertFalse((dest / 'CLAUDE.md').exists() or (dest / 'CLAUDE.md').is_symlink())
                self.assertEqual((out / 'AGENTS.md').read_bytes(), b'rules\n')
                self.assertEqual(stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode), mode_before)

    def test_materialize_and_check_secrets_accept_and_refuse_table(self):
        scanner = tool('check-secrets')

        def scan(root):
            buf = io.StringIO()
            with patch.object(scanner, 'ROOT', root), redirect_stdout(buf):
                return scanner.main(), buf.getvalue()

        ok_link = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        rc_link, out_link = scan(ok_link)
        self.assertEqual(rc_link, 0, out_link)
        self.assertIn('1 text files', out_link)

        ok_reg = self.make_repo({'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'})
        rc_reg, out_reg = scan(ok_reg)
        self.assertEqual(rc_reg, 0, out_reg)
        self.assertIn('2 text files', out_reg)

        unpacked = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'unpacked'
        unpacked.mkdir()
        (unpacked / 'AGENTS.md').write_text('rules\n')
        os.symlink('AGENTS.md', unpacked / 'CLAUDE.md')
        self.assertEqual(scan(unpacked)[0], 0)
        os.symlink('/nonexistent-target', unpacked / 'BAD.md')
        rc_bad, out_bad = scan(unpacked)
        self.assertEqual(rc_bad, 1, out_bad)
        self.assertIn('BAD.md: unexpected symlink', out_bad)

        for label, rel, target in REFUSED_LINKS:
            with self.subTest(label=label):
                repo = self.make_repo({'AGENTS.md': 'rules\n', 'README.md': 'hi\n'}, symlink=(rel, target))
                head = git(repo, 'rev-parse', 'HEAD').stdout.strip()
                out = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'mat'
                with self.assertRaises(pt.Unverified):
                    pt.materialize(repo, head, out, as_root=False)
                self.assertFalse(out.exists())
                rc, text = scan(repo)
                self.assertEqual(rc, 1, text)
                self.assertIn(rel + ': unexpected symlink', text)

    def test_agents_md_holds_commit_credit_rule(self):
        text = (ROOT / 'AGENTS.md').read_text()
        for phrase in ('Co-authored-by: Codex <noreply@openai.com>', 'Assisted-by: Antigravity (Gemini 4 Neon)',
                       'Claude', 'squash', 'email address'):
            self.assertIn(phrase, text)


if __name__ == '__main__':
    unittest.main()
