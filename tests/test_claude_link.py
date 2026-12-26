"""Exact single-symlink exception for root CLAUDE.md -> AGENTS.md and commit-credit rules (#6)."""
import support  # noqa: F401  (first: pins the test environment and sys.path)
from support import ROOT, git, git_repo, tool

from contextlib import redirect_stdout
import hashlib
import io
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ce_install as inst
import ce_protected_tree as pt

ALLOWED_DIGEST = hashlib.sha256(b'symlink\x00AGENTS.md').hexdigest()


class ManifestAndVerifyLinkTests(unittest.TestCase):
    """make-manifest.py and verify-release.py accept regular CLAUDE.md and exact root CLAUDE.md -> AGENTS.md."""

    def release(self, files, *, symlink=None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = pathlib.Path(d.name)
        (root / 'tools').mkdir(exist_ok=True)
        for name in ('make-manifest.py', 'verify-release.py'):
            shutil.copy(ROOT / 'tools' / name, root / 'tools' / name)
        git_repo(root, files)
        if symlink is not None:
            rel, target = symlink
            link = root / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, link)
            git(root, 'add', rel)
            git(root, 'commit', '-q', '-m', 'add symlink ' + rel)
        return root

    def run_tool(self, root, name):
        return subprocess.run([sys.executable, str(root / 'tools' / name)], capture_output=True, text=True)

    def run_without_git(self, root, name='verify-release.py'):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        result = subprocess.run([sys.executable, str(root / 'tools' / name)], capture_output=True, text=True,
                                env={'PATH': empty.name, 'HOME': empty.name})
        self.assertNotIn('Traceback', result.stderr)
        return result

    def unpack_archive(self, repo):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        out = pathlib.Path(d.name) / 'unpacked'
        out.mkdir()
        tar = subprocess.run(['git', '-C', str(repo), 'archive', 'HEAD'], capture_output=True, check=True)
        subprocess.run(['tar', '-x', '-C', str(out)], input=tar.stdout, check=True)
        return out

    def test_release_tree_with_claude_link_passes_both_tools_and_archive_unpack(self):
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        made = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        sums = (root / 'SHA256SUMS').read_text()
        self.assertIn(ALLOWED_DIGEST + '  CLAUDE.md', sums)
        self.assertNotIn(hashlib.sha256(b'AGENTS.md').hexdigest() + '  CLAUDE.md', sums)
        self.assertEqual(self.run_tool(root, 'verify-release.py').returncode, 0)

        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack_archive(root)
        self.assertTrue((unpacked / 'CLAUDE.md').is_symlink())
        self.assertEqual(os.readlink(unpacked / 'CLAUDE.md'), 'AGENTS.md')
        verified = self.run_without_git(unpacked)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertIn('holds nothing else', verified.stdout)

    def test_regular_claude_file_continues_to_pass_both_tools(self):
        root = self.release({'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'})
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        self.assertEqual(self.run_tool(root, 'verify-release.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack_archive(root)
        self.assertFalse((unpacked / 'CLAUDE.md').is_symlink())
        self.assertEqual(self.run_without_git(unpacked).returncode, 0)

    def test_regular_file_cannot_spoof_symlink_manifest_entry_or_vice_versa(self):
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')

        for payload in (b'AGENTS.md', b'symlink\x00AGENTS.md'):
            with self.subTest(payload=payload):
                unpacked = self.unpack_archive(root)
                (unpacked / 'CLAUDE.md').unlink()
                (unpacked / 'CLAUDE.md').write_bytes(payload)
                res = self.run_without_git(unpacked)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn('CLAUDE.md', res.stdout)

        # Conversely, replacing a regular-file CLAUDE.md with a symlink fails verification.
        reg_root = self.release({'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'})
        self.assertEqual(self.run_tool(reg_root, 'make-manifest.py').returncode, 0)
        (reg_root / 'CLAUDE.md').unlink()
        os.symlink('AGENTS.md', reg_root / 'CLAUDE.md')
        res = self.run_tool(reg_root, 'verify-release.py')
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('CLAUDE.md', res.stdout)

    def test_another_link_name_is_refused_by_both_tools(self):
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('OTHER.md', 'AGENTS.md'))
        made = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(made.returncode, 1, made.stdout)
        self.assertIn('OTHER.md', made.stdout)

        # Even if SHA256SUMS manually lists OTHER.md with the link digest, verify-release refuses it.
        base = self.release({'AGENTS.md': 'rules\n'})
        self.assertEqual(self.run_tool(base, 'make-manifest.py').returncode, 0)
        os.symlink('AGENTS.md', base / 'OTHER.md')
        git(base, 'add', 'OTHER.md')
        (base / 'SHA256SUMS').write_text((base / 'SHA256SUMS').read_text() + ALLOWED_DIGEST + '  OTHER.md\n')
        res = self.run_tool(base, 'verify-release.py')
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('OTHER.md', res.stdout)

        # Archive mode also refuses an unlisted or listed link under another name.
        git(base, 'add', 'SHA256SUMS')
        git(base, 'commit', '-q', '-m', 'bad link name')
        unpacked = self.unpack_archive(base)
        res_arch = self.run_without_git(unpacked)
        self.assertEqual(res_arch.returncode, 1, res_arch.stdout)
        self.assertIn('OTHER.md', res_arch.stdout)

    def test_another_target_is_refused_by_both_tools(self):
        for target in ('./AGENTS.md', 'README.md', '../AGENTS.md', '/etc/passwd'):
            with self.subTest(target=target):
                root = self.release({'AGENTS.md': 'rules\n', 'README.md': 'hi\n'}, symlink=('CLAUDE.md', target))
                made = self.run_tool(root, 'make-manifest.py')
                self.assertEqual(made.returncode, 1, made.stdout)
                self.assertIn('CLAUDE.md', made.stdout)

                base = self.release({'AGENTS.md': 'rules\n', 'README.md': 'hi\n'})
                self.assertEqual(self.run_tool(base, 'make-manifest.py').returncode, 0)
                os.symlink(target, base / 'CLAUDE.md')
                git(base, 'add', 'CLAUDE.md')
                (base / 'SHA256SUMS').write_text((base / 'SHA256SUMS').read_text() + ALLOWED_DIGEST + '  CLAUDE.md\n')
                res = self.run_tool(base, 'verify-release.py')
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn('CLAUDE.md', res.stdout)

                git(base, 'add', 'SHA256SUMS')
                git(base, 'commit', '-q', '-m', 'bad target')
                unpacked = self.unpack_archive(base)
                res_arch = self.run_without_git(unpacked)
                self.assertEqual(res_arch.returncode, 1, res_arch.stdout)
                self.assertIn('CLAUDE.md', res_arch.stdout)

    def test_same_link_in_a_subfolder_is_refused_by_both_tools(self):
        root = self.release({'AGENTS.md': 'rules\n', 'docs/AGENTS.md': 'sub\n'},
                            symlink=('docs/CLAUDE.md', 'AGENTS.md'))
        made = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(made.returncode, 1, made.stdout)
        self.assertIn('docs/CLAUDE.md', made.stdout)

        base = self.release({'AGENTS.md': 'rules\n', 'docs/AGENTS.md': 'sub\n'})
        self.assertEqual(self.run_tool(base, 'make-manifest.py').returncode, 0)
        os.symlink('AGENTS.md', base / 'docs/CLAUDE.md')
        git(base, 'add', 'docs/CLAUDE.md')
        (base / 'SHA256SUMS').write_text((base / 'SHA256SUMS').read_text() + ALLOWED_DIGEST + '  docs/CLAUDE.md\n')
        res = self.run_tool(base, 'verify-release.py')
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('docs/CLAUDE.md', res.stdout)

        git(base, 'add', 'SHA256SUMS')
        git(base, 'commit', '-q', '-m', 'subfolder link')
        unpacked = self.unpack_archive(base)
        res_arch = self.run_without_git(unpacked)
        self.assertEqual(res_arch.returncode, 1, res_arch.stdout)
        self.assertIn('docs/CLAUDE.md', res_arch.stdout)

    def test_unlisted_claude_link_in_unpacked_archive_is_refused(self):
        root = self.release({'AGENTS.md': 'rules\n'})
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack_archive(root)
        os.symlink('AGENTS.md', unpacked / 'CLAUDE.md')
        res = self.run_without_git(unpacked)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('CLAUDE.md', res.stdout)

    def test_non_canonical_manifest_path_for_claude_link_is_refused(self):
        root = self.release({'AGENTS.md': 'rules\n'})
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        os.symlink('AGENTS.md', root / 'CLAUDE.md')
        git(root, 'add', 'CLAUDE.md')
        (root / 'SHA256SUMS').write_text((root / 'SHA256SUMS').read_text() + ALLOWED_DIGEST + '  ./CLAUDE.md\n')
        res = self.run_tool(root, 'verify-release.py')
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('./CLAUDE.md', res.stdout)

    def test_regular_claude_file_colliding_with_reserved_symlink_digest_is_refused(self):
        # Regression for a1.1: make-manifest must not emit ALLOWED_DIGEST for a regular CLAUDE.md.
        root = self.release({'AGENTS.md': 'rules\n'})
        (root / 'CLAUDE.md').write_bytes(b'symlink\x00AGENTS.md')
        git(root, 'add', 'CLAUDE.md')
        git(root, 'commit', '-q', '-m', 'colliding regular file')
        made = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(made.returncode, 1, made.stdout)
        self.assertIn('CLAUDE.md', made.stdout)
        self.assertFalse((root / 'SHA256SUMS').exists())

    def test_make_manifest_refuses_symlinked_sha256sums_without_overwriting_targets(self):
        # Regression for a1.3: SHA256SUMS -> CLAUDE.md -> AGENTS.md or external file must not be overwritten.
        root = self.release({'AGENTS.md': 'keep-agents\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        os.symlink('CLAUDE.md', root / 'SHA256SUMS')
        made = self.run_tool(root, 'make-manifest.py')
        self.assertEqual(made.returncode, 1, made.stdout)
        self.assertIn('SHA256SUMS', made.stdout)
        self.assertEqual((root / 'AGENTS.md').read_text(), 'keep-agents\n')
        self.assertTrue((root / 'CLAUDE.md').is_symlink())

        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        victim = pathlib.Path(outside.name) / 'victim.txt'
        victim.write_text('keep-outside\n')
        root2 = self.release({'AGENTS.md': 'rules\n'})
        os.symlink(str(victim), root2 / 'SHA256SUMS')
        made2 = self.run_tool(root2, 'make-manifest.py')
        self.assertEqual(made2.returncode, 1, made2.stdout)
        self.assertEqual(victim.read_text(), 'keep-outside\n')

    def test_verify_release_refuses_symlinked_sha256sums_in_archive(self):
        # Regression for a1.4: a symlinked SHA256SUMS must not pass as an archive manifest.
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack_archive(root)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        moved = pathlib.Path(outside.name) / 'SHA256SUMS'
        shutil.move(str(unpacked / 'SHA256SUMS'), str(moved))
        os.symlink(str(moved), unpacked / 'SHA256SUMS')
        res = self.run_without_git(unpacked)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('SHA256SUMS', res.stdout)

    def test_verify_release_refuses_linked_ancestors_and_never_dereferences_links(self):
        # Regression for a1.2: listed path through a symlinked ancestor fails without reading outside,
        # and archive walk does not dereference or descend into symlinked directories.
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        outside_dir = pathlib.Path(outside.name) / 'secret_dir'
        outside_dir.mkdir()
        secret = outside_dir / 'child.txt'
        secret.write_bytes(b'outside-secret\n')
        secret_digest = hashlib.sha256(b'outside-secret\n').hexdigest()

        for link_name in ('CLAUDE.md', 'dirlink'):
            with self.subTest(link_name=link_name):
                root = self.release({'AGENTS.md': 'rules\n'})
                self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
                git(root, 'add', 'SHA256SUMS')
                git(root, 'commit', '-q', '-m', 'manifest')
                unpacked = self.unpack_archive(root)
                os.symlink(str(outside_dir), unpacked / link_name)
                (unpacked / 'SHA256SUMS').write_text(
                    (unpacked / 'SHA256SUMS').read_text() + secret_digest + '  ' + link_name + '/child.txt\n'
                )
                res = self.run_without_git(unpacked)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn('do not match SHA256SUMS: ' + link_name + '/child.txt', res.stdout)

        # In-process check: neither verify_entry nor unlisted_files calls stat() or descends into directory links.
        verifier = tool('verify-release')
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack_archive(root)
        os.symlink(str(outside_dir), unpacked / 'extdir')
        listed = {ln.split('  ', 1)[1] for ln in (unpacked / 'SHA256SUMS').read_text().splitlines()}
        with (patch.object(verifier, 'ROOT', unpacked),
              patch.object(verifier.os, 'stat', side_effect=AssertionError('must not follow links with stat'))):
            self.assertTrue(verifier.verify_entry(unpacked, 'CLAUDE.md', ALLOWED_DIGEST))
            extra = verifier.unlisted_files(listed)
        self.assertEqual(extra, ['extdir'])

    def test_verify_release_refuses_duplicate_manifest_entries(self):
        # Regression for a1.7: identical duplicate manifest lines are rejected.
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack_archive(root)
        (unpacked / 'SHA256SUMS').write_text((unpacked / 'SHA256SUMS').read_text() + ALLOWED_DIGEST + '  CLAUDE.md\n')
        res = self.run_without_git(unpacked)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('CLAUDE.md (duplicate)', res.stdout)


class ProtectedTreeAndInstallLinkTests(unittest.TestCase):
    """ce_protected_tree.materialize and ce_install never follow CLAUDE.md outside the tree."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = pathlib.Path(d.name)

    def make_repo(self, *, symlink=None, files=None):
        repo = self.tmp / ('repo-' + str(len(list(self.tmp.glob('repo-*')))))
        base_files = {
            'VERSION': '5.0.0\n',
            'AGENTS.md': 'rules\n',
            'kit/lib/ce_demo.py': 'VALUE = 1\n',
            'kit/lib/ce_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
            'kit/bin/omctl': '#!/usr/bin/env python3\nprint("ok")\n',
            'tools/make-manifest.py': (ROOT / 'tools/make-manifest.py').read_text(),
            'tools/verify-release.py': (ROOT / 'tools/verify-release.py').read_text(),
        }
        base_files.update({'docs/' + name: 'Policy: ' + name + '\n'
                           for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS})
        if files:
            base_files.update(files)
        git_repo(repo, base_files)
        os.chmod(repo / 'kit/bin/omctl', 0o755)
        git(repo, 'add', 'kit/bin/omctl')
        if symlink is not None:
            rel, target = symlink
            link = repo / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, link)
            git(repo, 'add', rel)
        git(repo, 'commit', '-q', '--allow-empty', '-m', 'setup')
        return repo, git(repo, 'rev-parse', 'HEAD').stdout.strip()

    def test_materialize_creates_claude_link_without_following_or_chmod_and_install_ignores_it(self):
        repo, _ = self.make_repo(symlink=('CLAUDE.md', 'AGENTS.md'))
        made = subprocess.run([sys.executable, str(repo / 'tools/make-manifest.py')], capture_output=True, text=True)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        git(repo, 'add', 'SHA256SUMS')
        git(repo, 'commit', '-q', '-m', 'manifest')
        head = git(repo, 'rev-parse', 'HEAD').stdout.strip()

        out = self.tmp / 'protected'
        chmod_paths = []
        real_chmod = os.chmod

        def record_chmod(path, mode, *args, **kwargs):
            chmod_paths.append(pathlib.Path(path))
            return real_chmod(path, mode, *args, **kwargs)

        with patch.object(pt.os, 'chmod', side_effect=record_chmod):
            result = pt.materialize(repo, head, out, as_root=False)

        self.assertTrue((out / 'CLAUDE.md').is_symlink())
        self.assertEqual(os.readlink(out / 'CLAUDE.md'), 'AGENTS.md')
        self.assertNotIn(out / 'CLAUDE.md', chmod_paths)
        self.assertGreater(result['files'], 1)

        # Verify-release passes on the materialized tree without git.
        empty = self.tmp / 'empty-path'
        empty.mkdir()
        verified = subprocess.run([sys.executable, str(out / 'tools/verify-release.py')],
                                  capture_output=True, text=True,
                                  env={'PATH': str(empty), 'HOME': str(empty)})
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

        # Installing copies only kit/ and docs/<RUNTIME_POLICY_DOCUMENTS>, never root CLAUDE.md,
        # and leaves AGENTS.md bytes and mode untouched.
        agents_mode_before = stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode)
        self.assertNotIn('CLAUDE.md', inst.source_files(out / 'kit'))
        dest, bindir, rollback = self.tmp / 'installed', self.tmp / 'bin', self.tmp / 'rollback'
        bindir.mkdir()
        with (patch.object(inst, 'KIT', out / 'kit'), patch.object(inst, 'DEST', dest),
              patch.object(inst, 'ROLLBACK', rollback), patch.object(inst, 'BINDIR', bindir)):
            inst._sync_source('dev')
        self.assertEqual((dest / 'lib/ce_demo.py').read_text(), 'VALUE = 1\n')
        self.assertFalse((dest / 'CLAUDE.md').exists())
        self.assertFalse((dest / 'CLAUDE.md').is_symlink())
        self.assertEqual((out / 'AGENTS.md').read_text(), 'rules\n')
        self.assertEqual(stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode), agents_mode_before)

    def test_materialize_accepts_regular_claude_file(self):
        repo, head = self.make_repo(files={'CLAUDE.md': '@AGENTS.md\n'})
        out = self.tmp / 'protected-regular'
        pt.materialize(repo, head, out, as_root=False)
        self.assertFalse((out / 'CLAUDE.md').is_symlink())
        self.assertEqual((out / 'CLAUDE.md').read_text(), '@AGENTS.md\n')

    def test_materialize_refuses_another_link_name(self):
        repo, head = self.make_repo(symlink=('OTHER.md', 'AGENTS.md'))
        out = self.tmp / 'out-other'
        with self.assertRaises(pt.Unverified):
            pt.materialize(repo, head, out, as_root=False)
        self.assertFalse(out.exists())

    def test_materialize_refuses_another_target(self):
        for idx, target in enumerate(('./AGENTS.md', 'VERSION', '../outside', '/etc/passwd')):
            with self.subTest(target=target):
                repo, head = self.make_repo(symlink=('CLAUDE.md', target))
                out = self.tmp / f'out-target-{idx}'
                with self.assertRaises(pt.Unverified):
                    pt.materialize(repo, head, out, as_root=False)
                self.assertFalse(out.exists())

    def test_materialize_refuses_same_link_in_subfolder(self):
        repo, head = self.make_repo(symlink=('docs/CLAUDE.md', 'AGENTS.md'))
        out = self.tmp / 'out-sub'
        with self.assertRaises(pt.Unverified):
            pt.materialize(repo, head, out, as_root=False)
        self.assertFalse(out.exists())


class SecretScanLinkTests(unittest.TestCase):
    """tools/check-secrets.py accepts regular CLAUDE.md and root CLAUDE.md -> AGENTS.md, refusing all other links."""

    def run_scan(self, root):
        scanner = tool('check-secrets')
        output = io.StringIO()
        with patch.object(scanner, 'ROOT', root), redirect_stdout(output):
            rc = scanner.main()
        return rc, output.getvalue()

    def test_claude_link_and_regular_file_pass_secret_scan(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder) / 'repo'
            git_repo(root, {'AGENTS.md': 'rules\n'})
            os.symlink('AGENTS.md', root / 'CLAUDE.md')
            git(root, 'add', 'CLAUDE.md')
            git(root, 'commit', '-q', '-m', 'link')
            rc, out = self.run_scan(root)
            self.assertEqual(rc, 0, out)
            self.assertIn('1 text files', out)

            reg = pathlib.Path(folder) / 'reg'
            git_repo(reg, {'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'})
            rc_reg, out_reg = self.run_scan(reg)
            self.assertEqual(rc_reg, 0, out_reg)
            self.assertIn('2 text files', out_reg)

            unpacked = pathlib.Path(folder) / 'unpacked'
            unpacked.mkdir()
            (unpacked / 'AGENTS.md').write_text('rules\n')
            os.symlink('AGENTS.md', unpacked / 'CLAUDE.md')
            rc_unp, out_unp = self.run_scan(unpacked)
            self.assertEqual(rc_unp, 0, out_unp)
            os.symlink('/nonexistent-target', unpacked / 'BAD.md')
            rc_bad, out_bad = self.run_scan(unpacked)
            self.assertEqual(rc_bad, 1, out_bad)
            self.assertIn('BAD.md: unexpected symlink', out_bad)

    def test_wrong_target_name_and_subfolder_links_are_refused(self):
        cases = (
            ('wrong_target_dot', 'CLAUDE.md', './AGENTS.md'),
            ('wrong_target_abs', 'CLAUDE.md', '/etc/passwd'),
            ('wrong_target_other', 'CLAUDE.md', 'README.md'),
            ('wrong_name', 'OTHER.md', 'AGENTS.md'),
            ('subfolder', 'docs/CLAUDE.md', 'AGENTS.md'),
        )
        for label, rel, target in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                root = pathlib.Path(folder) / 'repo'
                git_repo(root, {'AGENTS.md': 'rules\n', 'README.md': 'hi\n'})
                link = root / rel
                link.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, link)
                git(root, 'add', rel)
                git(root, 'commit', '-q', '-m', label)
                rc, out = self.run_scan(root)
                self.assertEqual(rc, 1, out)
                self.assertIn(rel + ': unexpected symlink', out)


class AgentsCommitCreditRuleTests(unittest.TestCase):
    """AGENTS.md records the commit-credit rule for Claude, Codex and Antigravity."""

    def test_agents_md_holds_the_agent_credit_rule(self):
        text = (ROOT / 'AGENTS.md').read_text()
        self.assertIn('Co-authored-by: Codex <noreply@openai.com>', text)
        self.assertIn('Assisted-by: Antigravity (Gemini 4 Neon)', text)
        self.assertIn('Claude', text)
        self.assertIn('squash', text)
        self.assertIn('email address', text)


if __name__ == '__main__':
    unittest.main()
