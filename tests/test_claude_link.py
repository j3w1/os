"""The root rules link in the checkout, the release archive and the secret scan."""
import support  # noqa: F401  (first: pins the test environment and sys.path)
from support import ROOT, git, git_repo, tool

from contextlib import redirect_stdout
import hashlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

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


class LinkFixture(unittest.TestCase):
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


class ClaudeLinkTests(LinkFixture):
    def test_repository_has_the_manifested_link(self):
        self.assertEqual(os.readlink(ROOT / 'CLAUDE.md'), 'AGENTS.md')
        if (ROOT / 'RELEASE.json').is_file():
            self.assertFalse(any(line.endswith('  CLAUDE.md') for line in (ROOT / 'SHA256SUMS').read_text().splitlines()))
        else:
            self.assertIn(LINK_HASH + '  CLAUDE.md', (ROOT / 'SHA256SUMS').read_text().splitlines())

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

    def test_manifest_refuses_other_links(self):
        for label, rel, target in REFUSED_LINKS:
            with self.subTest(label=label):
                self.assert_refused_link(rel, target)

    def assert_refused_link(self, rel, target):
        repo = self.make_repo({'AGENTS.md': 'rules\n'}, symlink=(rel, target))
        self.manifest(repo, 'make-manifest', 1)
        (repo / 'SHA256SUMS').write_text(hashlib.sha256(b'rules\n').hexdigest() + '  AGENTS.md\n'
                                         + LINK_HASH + '  ' + rel + '\n')
        self.manifest(repo, 'verify-release', 1)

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


if __name__ == '__main__':
    unittest.main()
