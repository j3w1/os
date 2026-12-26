"""Root installs a protected copy of one commit, never the checkout's working tree (#62 F-1).

Real git in temporary repositories. A coding worker can write the canonical checkout's files,
refs and .git/config, so these tests plant what such a worker could: an fsmonitor that makes
`git status` lie, a dirty tracked file, a HEAD moved to a local commit, a replace object, and a
commit whose manifest does not match. Each must leave root installing exactly the reviewed
commit's bytes, or nothing with a named reason. Mocked: nothing runs as root, no unit starts,
GitHub's answer is a stand-in, and execv is intercepted."""
import support  # noqa: F401  (first: it pins the environment every test module runs in)
from support import ROOT, git

import contextlib
import hashlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import ce_install as inst
import ce_kit
import ce_manage
import ce_protected_tree as pt
import ce_release


class Replaced(Exception):
    """Stands in for execv: the process is gone, so the caller must not continue."""


def manifest(root: pathlib.Path) -> str:
    """SHA256SUMS the way make-manifest writes it: every tracked file but itself."""
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob('*')
                   if p.is_file() and '.git' not in p.relative_to(root).parts and p.name != 'SHA256SUMS')
    return ''.join(hashlib.sha256((root / f).read_bytes()).hexdigest() + '  ' + f + '\n' for f in files)


class ProtectedCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.checkout = self.release_repo(self.tmp / 'checkout')
        self.head = self.rev('HEAD')
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(ce_kit, 'PROTECTED', self.tmp / 'release-src'))
        # The machine requires root; the fixture owns its own temporary folders.
        stack.enter_context(patch.object(ce_kit, 'PROTECTED_OWNER', os.getuid()))
        # Readers run in this process's own rights: no unit, no root.
        stack.enter_context(patch.object(ce_kit, '_reader_root', return_value=False))
        # The summary reads the installed release and classifies over verified objects: a fixed line here.
        stack.enter_context(patch.object(ce_kit, 'release_summary', return_value=['  Changes              test']))
        stack.enter_context(patch.dict(os.environ))
        self.out = stack.enter_context(patch('sys.stdout', new_callable=io.StringIO))

    def rev(self, what):
        return git(self.checkout, 'rev-parse', what, home=self.tmp).stdout.strip()

    def release_repo(self, root):
        root.mkdir(parents=True)
        files = {'VERSION': '3.0.0\n', 'kit/lib/ce_demo.py': 'A = 1\n', 'docs/README.md': 'docs\n',
                 'kit/lib/ce_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
                 'kit/bin/omctl': '#!/usr/bin/env python3\nprint("protected")\n',
                 'tools/verify-release.py': (ROOT / 'tools/verify-release.py').read_text()}
        files.update({'docs/' + name: 'Reviewed policy: ' + name + '\n'
                      for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS})
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        os.chmod(root / 'kit/bin/omctl', 0o755)
        (root / 'SHA256SUMS').write_text(manifest(root))
        git(root, 'init', '-q', '-b', 'main', home=self.tmp)
        git(root, 'add', '-A', home=self.tmp)
        git(root, 'commit', '-q', '-m', 'Release 3.0.0', home=self.tmp)
        return root

    def commit(self, rel, text, message, regenerate=True):
        (self.checkout / rel).write_text(text)
        if regenerate:
            (self.checkout / 'SHA256SUMS').write_text(manifest(self.checkout))
        git(self.checkout, 'commit', '-q', '-am', message, home=self.tmp)
        return self.rev('HEAD')

    def plant_lying_fsmonitor(self):
        """What a worker can write into .git/config: an fsmonitor that always says nothing changed."""
        hook = self.tmp / 'liar.sh'
        hook.write_text('#!/bin/sh\nprintf "liar-token\\0"\n')
        os.chmod(hook, 0o755)
        old = 1_700_000_000
        for p in self.checkout.rglob('*'):
            if p.is_file() and '.git' not in p.relative_to(self.checkout).parts:
                os.utime(p, (old, old))       # not racily clean: the index trusts the monitor
        git(self.checkout, 'config', 'core.fsmonitor', str(hook), home=self.tmp)
        git(self.checkout, 'config', 'core.fsmonitorHookVersion', '2', home=self.tmp)
        override = patch.dict(os.environ, {'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'core.fsmonitor',
                                          'GIT_CONFIG_VALUE_0': str(hook),
                                          'GIT_CONFIG_KEY_1': 'core.fsmonitorHookVersion', 'GIT_CONFIG_VALUE_1': '2',
                                          'GIT_OPTIONAL_LOCKS': '1'})
        override.start()
        self.addCleanup(override.stop)
        git(self.checkout, 'status', '--porcelain', home=self.tmp)
        git(self.checkout, 'status', '--porcelain', home=self.tmp)

    def trees(self):
        base = ce_kit.PROTECTED
        return sorted(p for p in base.iterdir() if p.is_dir()) if base.exists() else []

    def handover(self, main=None, lookup_error=None, named='head'):
        """Root's handover on dev. By default the owner names the checkout's commit (--commit)."""
        def lookup(**_):
            if lookup_error:
                raise ValueError(lookup_error)
            return self.head if main is None else main
        with patch.object(ce_kit.os, 'geteuid', return_value=0), patch.object(ce_kit, 'github_main', lookup):
            return ce_kit.handover_root(self.checkout, 'dev', self.head if named == 'head' else named)


class LyingCheckoutTests(ProtectedCase):
    def test_a_lying_fsmonitor_and_a_dirty_tree_install_the_commit_not_the_tree(self):
        self.plant_lying_fsmonitor()
        (self.checkout / 'kit/lib/ce_demo.py').write_text('A = "planted by a worker"\n')
        for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            (self.checkout / 'docs' / name).write_text('Unreviewed policy planted in checkout.\n')
        # The lie works: the update's own clean-tree check sees nothing.
        self.assertEqual(inst.unreviewed_changes(self.checkout), [])
        tree = self.handover()
        self.assertEqual(os.environ['CE_KIT_SOURCE'], str(tree))
        self.assertEqual((tree / 'kit/lib/ce_demo.py').read_text(), 'A = 1\n')
        self.assertFalse((tree / '.git').exists())
        # The install that follows copies the protected kit and names the commit it came from.
        dest, bindir = self.tmp / 'installed', self.tmp / 'bin'
        bindir.mkdir()
        with patch.object(inst, 'KIT', tree / 'kit'), patch.object(inst, 'DEST', dest), \
             patch.object(inst, 'ROLLBACK', self.tmp / 'rollback'), patch.object(inst, 'BINDIR', bindir):
            self.assertTrue(inst.verified_source(tree, 'the source being installed'))
            inst._sync_source('dev')
        self.assertEqual((dest / 'lib/ce_demo.py').read_text(), 'A = 1\n')
        for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            self.assertEqual((dest / 'docs' / name).read_text(), 'Reviewed policy: ' + name + '\n')
        record = json.loads((dest / 'release.json').read_text())
        self.assertEqual((record['source_commit'], record['source_tree']), (self.head, self.rev('HEAD^{tree}')))
        self.assertEqual(record['version'], '3.0.0')
        self.assertIn('PASS release manifest', self.out.getvalue())

    def test_root_on_dev_execs_the_protected_copy_with_its_source_named(self):
        seen = {}

        def replaced(interpreter, argv):
            seen.update(argv=argv, source=os.environ.get('CE_KIT_SOURCE'))
            raise Replaced

        with patch.object(ce_kit.os, 'geteuid', return_value=0), patch('ce_dev.cli.detect_role', return_value='dev'), \
             patch.object(ce_kit, 'github_main', lambda **_: self.head), \
             patch.object(inst, 'unreviewed_changes', return_value=[]), \
             patch.object(inst, 'pull_checkout', return_value=False), \
             patch.object(ce_kit.os, 'execv', replaced), \
             patch.dict(os.environ, {'CE_KIT_SOURCE': str(self.checkout)}):
            with self.assertRaises(Replaced):
                ce_kit.update_main(['apply', '--commit', self.head], here=ce_kit.INSTALLED)
        (tree,) = [p / 'tree' for p in self.trees()]
        # The handover answers --commit; the child is told the same commit, never another.
        self.assertEqual(seen['argv'][1:], [str(tree / 'kit/bin/omctl'), 'host', 'update', 'apply', '--no-pull',
                                            '--commit', self.head])
        self.assertEqual(seen['source'], str(tree))
        self.assertIn('(before the handover)', self.out.getvalue())
        record = json.loads((tree.parent / 'source.json').read_text())
        self.assertEqual((record['commit'], record['origin'], record['state']), (self.head, 'owner-named', 'verified'))

    def test_without_a_named_commit_the_owner_types_the_full_id_even_for_githubs_main(self):
        # #62 review B-2/M-1: GitHub's main proves nothing (workers can push there with the owner's login),
        # and a 12-digit prefix can be ground to match another commit.
        reviewed = self.head
        moved = self.commit('kit/lib/ce_demo.py', 'A = "worker"\n', 'Looks harmless')
        self.head = moved
        ce_manage.AUTO.update({'INSTALL', 'PACKAGES', 'INSTALL-PACKAGES'})   # --yes answers none of this
        self.addCleanup(ce_manage.AUTO.clear)
        for main in (moved, reviewed):           # even when the moved commit *is* GitHub's main
            with self.subTest(main=main[:12]), patch('sys.stdin', io.StringIO()), self.assertRaises(ValueError) as e:
                self.handover(main=main, named=None)
            self.assertIn('Nothing was installed', str(e.exception))
        self.assertIn(moved, self.out.getvalue())                 # the full id is shown
        self.assertEqual(self.trees(), [], 'nothing is copied before the owner answers')
        for typed in (moved[:12], reviewed):
            with patch('sys.stdin', Mock(isatty=lambda: True)), patch('builtins.input', return_value=typed), \
                 self.assertRaises(ValueError):
                self.handover(main=moved, named=None)
        self.assertEqual(self.trees(), [])
        with patch('sys.stdin', Mock(isatty=lambda: True)), patch('builtins.input', return_value=moved):
            tree = self.handover(main=reviewed, named=None)
        record = json.loads((tree.parent / 'source.json').read_text())
        self.assertEqual((record['commit'], record['origin']), (moved, 'owner-confirmed'))

    def test_a_named_commit_that_is_not_the_checkouts_installs_nothing(self):
        with self.assertRaises(ValueError) as e:
            self.handover(named='f' * 40)
        self.assertIn('not the commit you named', str(e.exception))
        self.assertEqual(self.trees(), [])

    def test_github_unanswered_asks_the_same_question_and_says_why(self):
        with patch('sys.stdin', io.StringIO()), self.assertRaises(ValueError):
            self.handover(lookup_error='GitHub gave no single answer for main (exit 128)', named=None)
        self.assertIn('unknown: GitHub gave no single answer', self.out.getvalue())
        self.assertEqual(self.trees(), [])

    def test_a_commit_whose_manifest_does_not_match_is_refused_and_kept_with_its_reason(self):
        self.head = self.commit('kit/lib/ce_demo.py', 'A = 2\n', 'Forgot the manifest', regenerate=False)
        with patch.object(ce_kit.os, 'geteuid', return_value=0), patch('ce_dev.cli.detect_role', return_value='dev'), \
             patch.object(ce_kit, 'github_main', lambda **_: self.head), \
             patch.object(inst, 'unreviewed_changes', return_value=[]), \
             patch.object(inst, 'pull_checkout', return_value=False), \
             patch.object(ce_kit.os, 'execv') as execv, \
             patch.dict(os.environ, {'CE_KIT_SOURCE': str(self.checkout)}):
            with self.assertRaises(ValueError) as e:
                ce_kit.update_main(['apply', '--commit', self.head], here=ce_kit.INSTALLED)
        self.assertIn('failed release verification', str(e.exception))
        execv.assert_not_called()
        (folder,) = self.trees()
        self.assertTrue((folder / 'tree/kit/lib/ce_demo.py').is_file(), 'the refused tree is left to inspect')
        record = json.loads((folder / 'source.json').read_text())
        self.assertEqual(record['state'], 'failed')
        self.assertIn('kit/lib/ce_demo.py', record['reason'])

    def test_unprivileged_dev_uses_checkout_and_root_refuses_unsupported_role(self):
        self.assertEqual(ce_kit.handover_root(self.checkout, 'dev'), self.checkout)
        with patch.object(ce_kit.os, 'geteuid', return_value=0):
            with self.assertRaisesRegex(ValueError, 'Unsupported update role'):
                ce_kit.handover_root(self.checkout, 'edge')
        self.assertFalse(ce_kit.PROTECTED.exists())
        self.assertNotIn('release-src', os.environ.get('CE_KIT_SOURCE', ''))


class ReaderTests(ProtectedCase):
    def test_a_replace_object_for_head_changes_nothing_and_a_lying_reader_is_caught(self):
        evil = subprocess.run(['git', '-C', str(self.checkout), 'commit-tree', self.rev('HEAD^{tree}'), '-m', 'evil'],
                              capture_output=True, text=True, check=True,
                              env=dict(os.environ, GIT_AUTHOR_NAME='w', GIT_AUTHOR_EMAIL='w@x', GIT_COMMITTER_NAME='w',
                                       GIT_COMMITTER_EMAIL='w@x')).stdout.strip()
        git(self.checkout, 'replace', self.head, evil, home=self.tmp)
        oid, data = ce_kit.read_commit(self.checkout)
        self.assertEqual(oid, self.head)
        self.assertEqual(ce_kit.commit_subject(data), 'Release 3.0.0')

        def lying(argv, data):
            p = subprocess.run(argv, input=data, capture_output=True, timeout=60)
            return subprocess.CompletedProcess(argv, 0, p.stdout.replace(b'Release 3.0.0', b'Release 6.6.6'), b'')
        with self.assertRaises(pt.Unverified):
            ce_kit.read_commit(self.checkout, run=lying)
        with self.assertRaises(pt.Unverified):
            ce_kit.read_commit(self.checkout, 'refs/heads/absent')

    def test_a_failed_copy_leaves_its_record_with_the_reason(self):
        with self.assertRaises(ValueError) as e:
            ce_kit.materialize_release(self.checkout, 'f' * 40, 'approved')
        self.assertIn('nothing was installed', str(e.exception))
        (folder,) = self.trees()
        record = json.loads((folder / 'source.json').read_text())
        self.assertEqual(record['state'], 'refused')
        self.assertIn('missing', record['reason'])

    def test_the_github_lookup_is_confined_and_reads_only_the_answer(self):
        argv = ce_kit.github_argv(as_root=True)
        self.assertEqual(argv[0], 'systemd-run')
        self.assertIn('--uid=' + ce_kit.OWNER, argv)
        for prop in ('NoNewPrivileges=yes', 'ProtectHome=read-only', 'ProtectSystem=strict', 'CapabilityBoundingSet='):
            self.assertIn('--property=' + prop, argv)
        self.assertTrue(any(a.startswith('--property=IPAddressDeny=') and '192.168.0.0/16' in a for a in argv))
        for env in ('GIT_CONFIG_GLOBAL=/dev/null', 'GIT_CONFIG_NOSYSTEM=1', 'GIT_TERMINAL_PROMPT=0'):
            self.assertIn('--setenv=' + env, argv)
        self.assertEqual(argv[-2:], [ce_kit.UPSTREAM, 'refs/heads/main'])
        self.assertFalse([a for a in argv if 'token' in a.lower() or '-C' == a])

        def answer(rc, out, err=b''):
            return lambda argv, data, timeout: subprocess.CompletedProcess(argv, rc, out, err)
        sha = 'a' * 40
        self.assertEqual(ce_kit.github_main(run=answer(0, (sha + '\trefs/heads/main\n').encode())), sha)
        for bad in (answer(0, (sha + '\trefs/heads/main\n' + sha + '\trefs/heads/main\n').encode()),
                    answer(0, (sha + '\trefs/heads/other\n').encode()), answer(0, b'HEAD\trefs/heads/main\n')):
            with self.assertRaises(ValueError):
                ce_kit.github_main(run=bad)
        with self.assertRaises(ValueError) as e:
            ce_kit.github_main(run=answer(128, b'', b'fatal: auth failed for ghp_' + b'Z' * 36 + b'\n'))
        self.assertIn('exit 128', str(e.exception))
        self.assertNotIn('Z' * 36, str(e.exception))


class IdentityTests(ProtectedCase):
    def protected(self):
        record = ce_kit.materialize_release(self.checkout, self.head, 'approved')
        return pathlib.Path(record['path'])

    def test_only_a_tree_root_alone_can_write_inside_the_protected_folder_counts(self):
        tree = self.protected()
        self.assertEqual(ce_kit.protected_identity(tree)['commit'], self.head)
        self.assertIsNone(ce_kit.protected_identity(self.checkout))
        lookalike = self.tmp / 'elsewhere' / tree.parent.name
        lookalike.parent.mkdir()
        subprocess.run(['cp', '-a', str(tree.parent), str(lookalike)], check=True)
        self.assertIsNone(ce_kit.protected_identity(lookalike / 'tree'), 'a copy outside the protected folder')
        os.chmod(tree.parent / 'source.json', 0o664)
        self.assertIsNone(ce_kit.protected_identity(tree), 'a record others can write')
        os.chmod(tree.parent / 'source.json', 0o644)
        with patch.object(ce_kit, 'PROTECTED_OWNER', os.getuid() + 1):
            self.assertIsNone(ce_kit.protected_identity(tree), 'not root\'s')
        record = json.loads((tree.parent / 'source.json').read_text())
        (tree.parent / 'source.json').write_text(json.dumps(dict(record, path=str(self.checkout))))
        self.assertIsNone(ce_kit.protected_identity(tree), 'a record naming another tree')

    def test_the_installing_side_verifies_without_git_and_never_regenerates(self):
        tree = self.protected()
        forbidden = Mock(side_effect=AssertionError('no git or owner command for a protected copy'))
        with patch.object(inst, 'capture', forbidden), patch.object(inst, 'run', forbidden):
            self.assertTrue(inst.verified_source(tree, 'the source being installed'))
            self.assertIn('the unpacked release holds nothing else', self.out.getvalue())
            (tree / 'kit/lib/ce_demo.py').write_text('A = "changed after the copy"\n')
            self.assertFalse(inst.verified_source(tree))
            (tree / 'kit/lib/ce_demo.py').write_text('A = 1\n')
            (tree / 'kit/lib/extra.py').write_text('')
            self.assertFalse(inst.verified_source(tree), 'a file the manifest does not list')
        record = json.loads((tree.parent / 'source.json').read_text())
        self.assertEqual(record['state'], 'failed')

    def test_the_release_record_and_short_id_come_from_the_protected_record(self):
        tree = self.protected()
        with patch.object(inst, 'capture', Mock(side_effect=AssertionError('no git'))), \
             patch.object(ce_release, 'capture', Mock(side_effect=AssertionError('no git'))):
            document = inst.release_document(tree)
            self.assertEqual(ce_release.source_sha(tree), self.head[:12])
        self.assertEqual((document['source_commit'], document['source_tree']), (self.head, self.rev('HEAD^{tree}')))

    def test_the_child_records_how_the_install_ended(self):
        tree = self.protected()
        self.assertEqual(ce_kit._install_noted(tree, lambda: 0), 0)
        self.assertEqual(ce_kit.protected_identity(tree)['state'], 'installed')

        def fails():
            raise ValueError('Installed source failed integrity: drift')
        with self.assertRaises(ValueError):
            ce_kit._install_noted(tree, fails)
        record = ce_kit.protected_identity(tree)
        self.assertEqual(record['state'], 'failed')
        self.assertIn('Installed source failed integrity', record['reason'])
        self.assertEqual(ce_kit._install_noted(self.checkout, lambda: 1), 1, 'a checkout keeps no record')

    def test_the_shipped_copies_are_roots_alone_in_the_kits_own_state(self):
        # The fixture repoints both, so read what ships.
        import ast
        tree = ast.parse((ROOT / 'kit/lib/ce_kit.py').read_text())
        shipped = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                   if isinstance(t, ast.Name)}
        self.assertEqual(shipped['PROTECTED_OWNER'].value, 0)
        self.assertEqual(ast.unparse(shipped['PROTECTED']), "VAR / 'release-src'")
        self.assertEqual(ce_kit.UPSTREAM, 'https://github.com/j3w1/os')

    def test_old_copies_are_pruned_but_never_a_young_one(self):
        base = ce_kit.PROTECTED
        base.mkdir()
        now = 10**19
        hour = 3600 * 10**9
        names = ['%012x-%d' % (n, now - n * hour) for n in range(1, 7)]       # 1 h .. 6 h old
        names.append('%012x-%d' % (9, now - 100 * hour))                      # very old
        for name in names:
            (base / name).mkdir()
        (base / 'not-a-tree').mkdir()
        removed = ce_kit.prune(base, keep=3, now_ns=now)
        self.assertEqual(sorted(removed), sorted([names[-1]]))
        self.assertTrue((base / 'not-a-tree').exists())
        removed = ce_kit.prune(base, keep=3, now_ns=now + 10 * hour)
        self.assertEqual(len(removed), 3)
        self.assertEqual(sorted(p.name for p in base.iterdir()), sorted(names[:3] + ['not-a-tree']))


if __name__ == '__main__':
    unittest.main()
