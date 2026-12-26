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
REFUSED_LINKS = (
    ('another_name', 'OTHER.md', 'AGENTS.md'),
    ('target_dot', 'CLAUDE.md', './AGENTS.md'),
    ('target_other', 'CLAUDE.md', 'README.md'),
    ('target_parent', 'CLAUDE.md', '../AGENTS.md'),
    ('target_abs', 'CLAUDE.md', '/etc/passwd'),
    ('subfolder', 'docs/CLAUDE.md', 'AGENTS.md'),
)


class ClaudeLinkTests(unittest.TestCase):
    """Exact root CLAUDE.md -> AGENTS.md exception across manifest, verify, materialize, secrets and AGENTS.md."""

    def release(self, files, *, symlink=None):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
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
            git(root, 'commit', '-q', '-m', 'add ' + rel)
        return root

    def run_tool(self, root, name, *, no_git=False):
        env = None
        if no_git:
            empty = self.enterContext(tempfile.TemporaryDirectory())
            env = {'PATH': empty, 'HOME': empty}
        res = subprocess.run([sys.executable, str(root / 'tools' / name)], capture_output=True, text=True, env=env)
        self.assertNotIn('Traceback', res.stderr)
        return res

    def unpack(self, repo):
        out = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'unpacked'
        out.mkdir()
        tar = subprocess.run(['git', '-C', str(repo), 'archive', 'HEAD'], capture_output=True, check=True)
        subprocess.run(['tar', '-x', '-C', str(out)], input=tar.stdout, check=True)
        return out

    def test_accepted_link_and_regular_file_pass_manifest_and_verify(self):
        for label, files, symlink in (
            ('symlink', {'AGENTS.md': 'rules\n'}, ('CLAUDE.md', 'AGENTS.md')),
            ('regular', {'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'}, None),
        ):
            with self.subTest(label=label):
                root = self.release(files, symlink=symlink)
                self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
                sums = (root / 'SHA256SUMS').read_text()
                self.assertEqual(ALLOWED_DIGEST + '  CLAUDE.md' in sums, symlink is not None)
                self.assertEqual(self.run_tool(root, 'verify-release.py').returncode, 0)
                git(root, 'add', 'SHA256SUMS')
                git(root, 'commit', '-q', '-m', 'manifest')
                unpacked = self.unpack(root)
                self.assertEqual((unpacked / 'CLAUDE.md').is_symlink(), symlink is not None)
                if symlink is not None:
                    self.assertEqual(os.readlink(unpacked / 'CLAUDE.md'), 'AGENTS.md')
                self.assertEqual(self.run_tool(unpacked, 'verify-release.py', no_git=True).returncode, 0)

    def test_refused_links_table_for_manifest_and_verify(self):
        base_files = {'AGENTS.md': 'rules\n', 'README.md': 'hi\n', 'docs/AGENTS.md': 'sub\n'}
        for label, rel, target in REFUSED_LINKS:
            with self.subTest(label=label):
                bad = self.release(base_files, symlink=(rel, target))
                self.assertEqual(self.run_tool(bad, 'make-manifest.py').returncode, 1)

                forge = self.release(base_files)
                self.assertEqual(self.run_tool(forge, 'make-manifest.py').returncode, 0)
                link = forge / rel
                link.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, link)
                git(forge, 'add', rel)
                (forge / 'SHA256SUMS').write_text((forge / 'SHA256SUMS').read_text() + ALLOWED_DIGEST + '  ' + rel + '\n')
                self.assertEqual(self.run_tool(forge, 'verify-release.py').returncode, 1)
                git(forge, 'add', 'SHA256SUMS')
                git(forge, 'commit', '-q', '-m', label)
                self.assertEqual(self.run_tool(self.unpack(forge), 'verify-release.py', no_git=True).returncode, 1)

    def test_wrong_digest_and_regular_file_type_confusion_refused(self):
        # Regular CLAUDE.md colliding with reserved symlink digest is refused by make-manifest.
        colliding = self.release({'AGENTS.md': 'rules\n'})
        (colliding / 'CLAUDE.md').write_bytes(b'symlink\x00AGENTS.md')
        git(colliding, 'add', 'CLAUDE.md')
        git(colliding, 'commit', '-q', '-m', 'colliding')
        self.assertEqual(self.run_tool(colliding, 'make-manifest.py').returncode, 1)
        self.assertFalse((colliding / 'SHA256SUMS').exists())

        # Replacing symlink with regular file holding target name or reserved bytes fails verify-release.
        root = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        for payload in (b'AGENTS.md', b'symlink\x00AGENTS.md'):
            with self.subTest(payload=payload):
                unpacked = self.unpack(root)
                (unpacked / 'CLAUDE.md').unlink()
                (unpacked / 'CLAUDE.md').write_bytes(payload)
                self.assertEqual(self.run_tool(unpacked, 'verify-release.py', no_git=True).returncode, 1)

        # Replacing regular CLAUDE.md with symlink fails verify-release; unlisted link in archive fails too.
        reg = self.release({'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'})
        self.assertEqual(self.run_tool(reg, 'make-manifest.py').returncode, 0)
        (reg / 'CLAUDE.md').unlink()
        os.symlink('AGENTS.md', reg / 'CLAUDE.md')
        self.assertEqual(self.run_tool(reg, 'verify-release.py').returncode, 1)

        plain = self.release({'AGENTS.md': 'rules\n'})
        self.assertEqual(self.run_tool(plain, 'make-manifest.py').returncode, 0)
        git(plain, 'add', 'SHA256SUMS')
        git(plain, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack(plain)
        os.symlink('AGENTS.md', unpacked / 'CLAUDE.md')
        self.assertEqual(self.run_tool(unpacked, 'verify-release.py', no_git=True).returncode, 1)

    def test_linked_folder_and_linked_sha256sums_refused(self):
        outside = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (outside / 'secret.txt').write_text('outside\n')
        root = self.release({'AGENTS.md': 'keep\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')

        # Linked folder in archive is reported by name and never entered or read.
        unpacked = self.unpack(root)
        os.symlink(str(outside), unpacked / 'extdir')
        res = self.run_tool(unpacked, 'verify-release.py', no_git=True)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('extdir', res.stdout)
        self.assertNotIn('secret.txt', res.stdout)

        # Linked SHA256SUMS is refused by verify-release in archive mode.
        unpacked2 = self.unpack(root)
        moved = outside / 'SHA256SUMS'
        shutil.move(str(unpacked2 / 'SHA256SUMS'), str(moved))
        os.symlink(str(moved), unpacked2 / 'SHA256SUMS')
        self.assertEqual(self.run_tool(unpacked2, 'verify-release.py', no_git=True).returncode, 1)

        # Linked SHA256SUMS is refused by make-manifest without overwriting AGENTS.md or an external file.
        for target, check_path, expected in (('CLAUDE.md', None, 'keep\n'), (str(outside / 'secret.txt'), outside / 'secret.txt', 'outside\n')):
            with self.subTest(target=target):
                repo = self.release({'AGENTS.md': 'keep\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
                os.symlink(target, repo / 'SHA256SUMS')
                self.assertEqual(self.run_tool(repo, 'make-manifest.py').returncode, 1)
                self.assertEqual((check_path or (repo / 'AGENTS.md')).read_text(), expected)

    def test_preexisting_boundary_hardening_table(self):
        outside = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (outside / 'child.txt').write_bytes(b'outside-child\n')
        child_digest = hashlib.sha256(b'outside-child\n').hexdigest()

        # 1. a1.2: listed file behind a linked folder fails before reading outside.
        root = self.release({'AGENTS.md': 'keep\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(root, 'make-manifest.py').returncode, 0)
        git(root, 'add', 'SHA256SUMS')
        git(root, 'commit', '-q', '-m', 'manifest')
        unpacked = self.unpack(root)
        os.symlink(str(outside), unpacked / 'extdir')
        (unpacked / 'SHA256SUMS').write_text((unpacked / 'SHA256SUMS').read_text() + child_digest + '  extdir/child.txt\n')
        res_anc = self.run_tool(unpacked, 'verify-release.py', no_git=True)
        self.assertEqual(res_anc.returncode, 1, res_anc.stdout)
        self.assertIn('do not match SHA256SUMS: extdir/child.txt', res_anc.stdout)

        # 2. a2.1: hard-linked SHA256SUMS is unlinked before write, preserving the other name.
        hl_repo = self.release({'AGENTS.md': 'keep-hardlink\n'})
        os.link(hl_repo / 'AGENTS.md', hl_repo / 'SHA256SUMS')
        self.assertEqual(self.run_tool(hl_repo, 'make-manifest.py').returncode, 0)
        self.assertEqual((hl_repo / 'AGENTS.md').read_text(), 'keep-hardlink\n')
        self.assertEqual(self.run_tool(hl_repo, 'verify-release.py').returncode, 0)

        # 3. a2.2: folder swapped to a symlink between os.walk listing and descent is reported in extra.
        sub_repo = self.release({'AGENTS.md': 'keep\n', 'sub/a.txt': 'ok\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(self.run_tool(sub_repo, 'make-manifest.py').returncode, 0)
        git(sub_repo, 'add', 'SHA256SUMS')
        git(sub_repo, 'commit', '-q', '-m', 'manifest')
        swapped = self.unpack(sub_repo)
        listed = {ln.split('  ', 1)[1] for ln in (swapped / 'SHA256SUMS').read_text().splitlines()}
        verifier = tool('verify-release')
        real_walk = os.walk

        def swapping_walk(top, **kw):
            for dirpath, dirnames, filenames in real_walk(top, **kw):
                yield dirpath, dirnames, filenames
                if pathlib.Path(dirpath) == swapped and not (swapped / 'sub').is_symlink():
                    shutil.rmtree(swapped / 'sub')
                    os.symlink(str(outside), swapped / 'sub')

        with patch.object(verifier, 'ROOT', swapped), patch.object(verifier.os, 'walk', swapping_walk):
            extra = verifier.unlisted_files(listed)
        self.assertEqual(extra, ['sub'])

        # 4. a2.3: symlinked .git marker is refused before invoking git (with and without git).
        gitlink = self.unpack(root)
        (gitlink / 'stray.py').write_text('')
        os.symlink(str(root / '.git'), gitlink / '.git')
        for no_git in (False, True):
            with self.subTest(no_git=no_git):
                res_git = self.run_tool(gitlink, 'verify-release.py', no_git=no_git)
                self.assertEqual(res_git.returncode, 1, res_git.stdout)
                self.assertIn('symlinked .git', res_git.stdout)

    def test_unpack_and_install_with_and_without_link(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        base = {'VERSION': '5.0.0\n', 'AGENTS.md': 'rules\n', 'kit/lib/ce_demo.py': 'V = 1\n',
                'kit/lib/ce_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
                'kit/bin/omctl': '#!/usr/bin/env python3\nprint("ok")\n',
                **{'docs/' + n: 'Policy\n' for n in inst._inventory.RUNTIME_POLICY_DOCUMENTS}}
        for label, extra, symlink in (('link', {}, ('CLAUDE.md', 'AGENTS.md')), ('regular', {'CLAUDE.md': '@AGENTS.md\n'}, None)):
            with self.subTest(label=label):
                repo = self.release({**base, **extra}, symlink=symlink)
                os.chmod(repo / 'kit/bin/omctl', 0o755)
                git(repo, 'add', 'kit/bin/omctl')
                self.assertEqual(self.run_tool(repo, 'make-manifest.py').returncode, 0)
                git(repo, 'add', 'SHA256SUMS')
                git(repo, 'commit', '-q', '-m', 'manifest')
                head = git(repo, 'rev-parse', 'HEAD').stdout.strip()
                out = tmp / ('out-' + label)
                chmods, real_chmod = [], os.chmod
                with patch.object(pt.os, 'chmod', side_effect=lambda p, m, *a, **k: (chmods.append(pathlib.Path(p)), real_chmod(p, m, *a, **k))[1]):
                    pt.materialize(repo, head, out, as_root=False)
                self.assertEqual((out / 'CLAUDE.md').is_symlink(), symlink is not None)
                if symlink is not None:
                    self.assertEqual(os.readlink(out / 'CLAUDE.md'), 'AGENTS.md')
                    self.assertNotIn(out / 'CLAUDE.md', chmods)
                self.assertEqual(self.run_tool(out, 'verify-release.py', no_git=True).returncode, 0)
                mode_before = stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode)
                dest, bindir = tmp / ('inst-' + label), tmp / ('bin-' + label)
                bindir.mkdir()
                with (patch.object(inst, 'KIT', out / 'kit'), patch.object(inst, 'DEST', dest),
                      patch.object(inst, 'ROLLBACK', tmp / ('rb-' + label)), patch.object(inst, 'BINDIR', bindir)):
                    inst._sync_source('dev')
                self.assertFalse((dest / 'CLAUDE.md').exists() or (dest / 'CLAUDE.md').is_symlink())
                self.assertEqual((out / 'AGENTS.md').read_bytes(), b'rules\n')
                self.assertEqual(stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode), mode_before)

    def test_materialize_and_check_secrets_accept_and_refuse_table(self):
        scanner = tool('check-secrets')

        def scan(root):
            buf = io.StringIO()
            with patch.object(scanner, 'ROOT', root), redirect_stdout(buf):
                return scanner.main(), buf.getvalue()

        ok_link = self.release({'AGENTS.md': 'rules\n'}, symlink=('CLAUDE.md', 'AGENTS.md'))
        self.assertEqual(scan(ok_link)[0], 0)
        ok_reg = self.release({'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n'})
        self.assertEqual(scan(ok_reg)[0], 0)

        for label, rel, target in REFUSED_LINKS:
            with self.subTest(label=label):
                repo = self.release({'AGENTS.md': 'rules\n', 'README.md': 'hi\n'}, symlink=(rel, target))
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
