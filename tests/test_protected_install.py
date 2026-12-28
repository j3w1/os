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
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import om_install as inst
import om_kit
import om_manage
import om_protected_tree as pt
import om_release
from omctl import cli, model, registry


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
        stack.enter_context(patch.object(om_kit, 'PROTECTED', self.tmp / 'release-src'))
        # The machine requires root; the fixture owns its own temporary folders.
        stack.enter_context(patch.object(om_kit, 'PROTECTED_OWNER', os.getuid()))
        # Readers run in this process's own rights: no unit, no root.
        stack.enter_context(patch.object(om_kit, '_reader_root', return_value=False))
        # The summary reads the installed release and classifies over verified objects: a fixed line here.
        stack.enter_context(patch.object(om_kit, 'release_summary', return_value=['  Changes              test']))
        stack.enter_context(patch.dict(os.environ))
        self.out = stack.enter_context(patch('sys.stdout', new_callable=io.StringIO))

    def rev(self, what):
        return git(self.checkout, 'rev-parse', what, home=self.tmp).stdout.strip()

    def release_repo(self, root):
        root.mkdir(parents=True)
        files = {'VERSION': '3.0.0\n', 'kit/lib/om_demo.py': 'A = 1\n', 'docs/README.md': 'docs\n',
                 'AGENTS.md': 'rules\n', 'CLAUDE.md': '@AGENTS.md\n',
                 'kit/lib/om_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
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
        base = om_kit.PROTECTED
        return sorted(p for p in base.iterdir() if p.is_dir()) if base.exists() else []

    def handover(self, main=None, lookup_error=None, named='head'):
        """Root's handover on dev. By default the owner names the checkout's commit (--commit)."""
        def lookup(**_):
            if lookup_error:
                raise ValueError(lookup_error)
            return self.head if main is None else main
        with patch.object(om_kit.os, 'geteuid', return_value=0), patch.object(om_kit, 'github_main', lookup):
            return om_kit.handover_root(self.checkout, 'dev', self.head if named == 'head' else named)


class LyingCheckoutTests(ProtectedCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(inst, 'settings_preflight'))
        self.enterContext(patch('om_core.require_host'))
        self.enterContext(patch.object(om_kit, 'installed_release', return_value=dict(state='ok', version='5.0.630')))

    def test_a_lying_fsmonitor_and_a_dirty_tree_install_the_commit_not_the_tree(self):
        self.plant_lying_fsmonitor()
        (self.checkout / 'kit/lib/om_demo.py').write_text('A = "planted by a worker"\n')
        for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            (self.checkout / 'docs' / name).write_text('Unreviewed policy planted in checkout.\n')
        # The lie works: the update's own clean-tree check sees nothing.
        self.assertEqual(inst.unreviewed_changes(self.checkout), [])
        tree = self.handover()
        self.assertEqual(os.environ['OM_KIT_SOURCE'], str(tree))
        self.assertEqual((tree / 'kit/lib/om_demo.py').read_text(), 'A = 1\n')
        self.assertFalse((tree / '.git').exists())
        # The install that follows copies the protected kit and names the commit it came from.
        dest, bindir = self.tmp / 'installed', self.tmp / 'bin'
        bindir.mkdir()
        with patch.object(inst, 'KIT', tree / 'kit'), patch.object(inst, 'DEST', dest), \
             patch.object(inst, 'ROLLBACK', self.tmp / 'rollback'), patch.object(inst, 'BINDIR', bindir):
            self.assertTrue(inst.verified_source(tree, 'the source being installed'))
            inst._sync_source('dev')
        self.assertEqual((dest / 'lib/om_demo.py').read_text(), 'A = 1\n')
        for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            self.assertEqual((dest / 'docs' / name).read_text(), 'Reviewed policy: ' + name + '\n')
        record = json.loads((dest / 'release.json').read_text())
        self.assertEqual((record['source_commit'], record['source_tree']), (self.head, self.rev('HEAD^{tree}')))
        self.assertEqual(record['version'], '3.0.0')
        self.assertIn('PASS release manifest', self.out.getvalue())

    def test_root_on_dev_execs_the_protected_copy_with_its_source_named(self):
        seen = {}

        def replaced(interpreter, argv):
            seen.update(argv=argv, source=os.environ.get('OM_KIT_SOURCE'))
            raise Replaced

        with patch.object(om_kit.os, 'geteuid', return_value=0), patch('omctl.cli.detect_role', return_value='dev'), \
             patch.object(om_kit, 'github_main', lambda **_: self.head), \
             patch.object(inst, 'unreviewed_changes', return_value=[]), \
             patch.object(inst, 'pull_checkout', return_value=False), \
             patch.object(om_kit.os, 'execv', replaced), \
             patch.dict(os.environ, {'OM_KIT_SOURCE': str(self.checkout)}):
            with self.assertRaises(Replaced):
                om_kit.update_main(['apply', '--commit', self.head], here=om_kit.INSTALLED)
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
        moved = self.commit('kit/lib/om_demo.py', 'A = "worker"\n', 'Looks harmless')
        self.head = moved
        om_manage.AUTO.update({'INSTALL', 'PACKAGES', 'INSTALL-PACKAGES'})   # --yes answers none of this
        self.addCleanup(om_manage.AUTO.clear)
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
        self.head = self.commit('kit/lib/om_demo.py', 'A = 2\n', 'Forgot the manifest', regenerate=False)
        with patch.object(om_kit.os, 'geteuid', return_value=0), patch('omctl.cli.detect_role', return_value='dev'), \
             patch.object(om_kit, 'github_main', lambda **_: self.head), \
             patch.object(inst, 'unreviewed_changes', return_value=[]), \
             patch.object(inst, 'pull_checkout', return_value=False), \
             patch.object(om_kit.os, 'execv') as execv, \
             patch.dict(os.environ, {'OM_KIT_SOURCE': str(self.checkout)}):
            with self.assertRaises(ValueError) as e:
                om_kit.update_main(['apply', '--commit', self.head], here=om_kit.INSTALLED)
        self.assertIn('failed release verification', str(e.exception))
        execv.assert_not_called()
        (folder,) = self.trees()
        self.assertTrue((folder / 'tree/kit/lib/om_demo.py').is_file(), 'the refused tree is left to inspect')
        record = json.loads((folder / 'source.json').read_text())
        self.assertEqual(record['state'], 'failed')
        self.assertIn('kit/lib/om_demo.py', record['reason'])

    def test_unprivileged_dev_uses_checkout_and_root_refuses_unsupported_role(self):
        self.assertEqual(om_kit.handover_root(self.checkout, 'dev'), self.checkout)
        with patch.object(om_kit.os, 'geteuid', return_value=0):
            with self.assertRaisesRegex(ValueError, 'Unsupported update role'):
                om_kit.handover_root(self.checkout, 'edge')
        self.assertFalse(om_kit.PROTECTED.exists())
        self.assertNotIn('release-src', os.environ.get('OM_KIT_SOURCE', ''))


class ReaderTests(ProtectedCase):
    def test_a_replace_object_for_head_changes_nothing_and_a_lying_reader_is_caught(self):
        evil = subprocess.run(['git', '-C', str(self.checkout), 'commit-tree', self.rev('HEAD^{tree}'), '-m', 'evil'],
                              capture_output=True, text=True, check=True,
                              env=dict(os.environ, GIT_AUTHOR_NAME='w', GIT_AUTHOR_EMAIL='w@x', GIT_COMMITTER_NAME='w',
                                       GIT_COMMITTER_EMAIL='w@x')).stdout.strip()
        git(self.checkout, 'replace', self.head, evil, home=self.tmp)
        oid, data = om_kit.read_commit(self.checkout)
        self.assertEqual(oid, self.head)
        self.assertEqual(om_kit.commit_subject(data), 'Release 3.0.0')

        def lying(argv, data):
            p = subprocess.run(argv, input=data, capture_output=True, timeout=60)
            return subprocess.CompletedProcess(argv, 0, p.stdout.replace(b'Release 3.0.0', b'Release 6.6.6'), b'')
        with self.assertRaises(pt.Unverified):
            om_kit.read_commit(self.checkout, run=lying)
        with self.assertRaises(pt.Unverified):
            om_kit.read_commit(self.checkout, 'refs/heads/absent')

    def test_a_failed_copy_leaves_its_record_with_the_reason(self):
        with self.assertRaises(ValueError) as e:
            om_kit.materialize_release(self.checkout, 'f' * 40, 'approved')
        self.assertIn('nothing was installed', str(e.exception))
        (folder,) = self.trees()
        record = json.loads((folder / 'source.json').read_text())
        self.assertEqual(record['state'], 'refused')
        self.assertIn('missing', record['reason'])

    def test_the_github_lookup_is_confined_and_reads_only_the_answer(self):
        argv = om_kit.github_argv(as_root=True)
        self.assertEqual(argv[0], 'systemd-run')
        self.assertIn('--uid=' + om_kit.OWNER, argv)
        for prop in ('NoNewPrivileges=yes', 'ProtectHome=read-only', 'ProtectSystem=strict', 'CapabilityBoundingSet='):
            self.assertIn('--property=' + prop, argv)
        self.assertTrue(any(a.startswith('--property=IPAddressDeny=') and '192.168.0.0/16' in a for a in argv))
        for env in ('GIT_CONFIG_GLOBAL=/dev/null', 'GIT_CONFIG_NOSYSTEM=1', 'GIT_TERMINAL_PROMPT=0'):
            self.assertIn('--setenv=' + env, argv)
        self.assertEqual(argv[-2:], [om_kit.UPSTREAM, 'refs/heads/main'])
        self.assertFalse([a for a in argv if 'token' in a.lower() or '-C' == a])

        def answer(rc, out, err=b''):
            return lambda argv, data, timeout: subprocess.CompletedProcess(argv, rc, out, err)
        sha = 'a' * 40
        self.assertEqual(om_kit.github_main(run=answer(0, (sha + '\trefs/heads/main\n').encode())), sha)
        for bad in (answer(0, (sha + '\trefs/heads/main\n' + sha + '\trefs/heads/main\n').encode()),
                    answer(0, (sha + '\trefs/heads/other\n').encode()), answer(0, b'HEAD\trefs/heads/main\n')):
            with self.assertRaises(ValueError):
                om_kit.github_main(run=bad)
        with self.assertRaises(ValueError) as e:
            om_kit.github_main(run=answer(128, b'', b'fatal: auth failed for ghp_' + b'Z' * 36 + b'\n'))
        self.assertIn('exit 128', str(e.exception))
        self.assertNotIn('Z' * 36, str(e.exception))


class IdentityTests(ProtectedCase):
    def protected(self):
        record = om_kit.materialize_release(self.checkout, self.head, 'approved')
        return pathlib.Path(record['path'])

    def test_only_a_tree_root_alone_can_write_inside_the_protected_folder_counts(self):
        tree = self.protected()
        self.assertEqual(om_kit.protected_identity(tree)['commit'], self.head)
        self.assertIsNone(om_kit.protected_identity(self.checkout))
        lookalike = self.tmp / 'elsewhere' / tree.parent.name
        lookalike.parent.mkdir()
        subprocess.run(['cp', '-a', str(tree.parent), str(lookalike)], check=True)
        self.assertIsNone(om_kit.protected_identity(lookalike / 'tree'), 'a copy outside the protected folder')
        os.chmod(tree.parent / 'source.json', 0o664)
        self.assertIsNone(om_kit.protected_identity(tree), 'a record others can write')
        os.chmod(tree.parent / 'source.json', 0o644)
        with patch.object(om_kit, 'PROTECTED_OWNER', os.getuid() + 1):
            self.assertIsNone(om_kit.protected_identity(tree), 'not root\'s')
        record = json.loads((tree.parent / 'source.json').read_text())
        (tree.parent / 'source.json').write_text(json.dumps(dict(record, path=str(self.checkout))))
        self.assertIsNone(om_kit.protected_identity(tree), 'a record naming another tree')

    def test_the_installing_side_verifies_without_git_and_never_regenerates(self):
        tree = self.protected()
        forbidden = Mock(side_effect=AssertionError('no git or owner command for a protected copy'))
        with patch.object(inst, 'capture', forbidden), patch.object(inst, 'run', forbidden):
            self.assertTrue(inst.verified_source(tree, 'the source being installed'))
            self.assertIn('the unpacked release holds nothing else', self.out.getvalue())
            (tree / 'kit/lib/om_demo.py').write_text('A = "changed after the copy"\n')
            self.assertFalse(inst.verified_source(tree))
            (tree / 'kit/lib/om_demo.py').write_text('A = 1\n')
            (tree / 'kit/lib/extra.py').write_text('')
            self.assertFalse(inst.verified_source(tree), 'a file the manifest does not list')
        record = json.loads((tree.parent / 'source.json').read_text())
        self.assertEqual(record['state'], 'failed')

    def test_the_release_record_and_short_id_come_from_the_protected_record(self):
        tree = self.protected()
        with patch.object(inst, 'capture', Mock(side_effect=AssertionError('no git'))), \
             patch.object(om_release, 'capture', Mock(side_effect=AssertionError('no git'))):
            document = inst.release_document(tree)
            self.assertEqual(om_release.source_sha(tree), self.head[:12])
        self.assertEqual((document['source_commit'], document['source_tree']), (self.head, self.rev('HEAD^{tree}')))

    def test_the_child_records_how_the_install_ended(self):
        tree = self.protected()
        self.assertEqual(om_kit._install_noted(tree, lambda: 0), 0)
        self.assertEqual(om_kit.protected_identity(tree)['state'], 'installed')

        def fails():
            raise ValueError('Installed source failed integrity: drift')
        with self.assertRaises(ValueError):
            om_kit._install_noted(tree, fails)
        record = om_kit.protected_identity(tree)
        self.assertEqual(record['state'], 'failed')
        self.assertIn('Installed source failed integrity', record['reason'])
        self.assertEqual(om_kit._install_noted(self.checkout, lambda: 1), 1, 'a checkout keeps no record')

    def test_the_shipped_copies_are_roots_alone_in_the_kits_own_state(self):
        # The fixture repoints both, so read what ships.
        import ast
        tree = ast.parse((ROOT / 'kit/lib/om_kit.py').read_text())
        shipped = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                   if isinstance(t, ast.Name)}
        self.assertEqual(shipped['PROTECTED_OWNER'].value, 0)
        self.assertEqual(ast.unparse(shipped['PROTECTED']), "VAR / 'release-src'")
        self.assertEqual(om_kit.UPSTREAM, 'https://github.com/j3w1/os')

    def test_old_copies_are_pruned_but_never_a_young_one(self):
        base = om_kit.PROTECTED
        base.mkdir()
        now = 10**19
        hour = 3600 * 10**9
        names = ['%012x-%d' % (n, now - n * hour) for n in range(1, 7)]       # 1 h .. 6 h old
        names.append('%012x-%d' % (9, now - 100 * hour))                      # very old
        for name in names:
            (base / name).mkdir()
        (base / 'not-a-tree').mkdir()
        removed = om_kit.prune(base, keep=3, now_ns=now)
        self.assertEqual(sorted(removed), sorted([names[-1]]))
        self.assertTrue((base / 'not-a-tree').exists())
        removed = om_kit.prune(base, keep=3, now_ns=now + 10 * hour)
        self.assertEqual(len(removed), 3)
        self.assertEqual(sorted(p.name for p in base.iterdir()), sorted(names[:3] + ['not-a-tree']))

    def test_pruning_keeps_one_copy_of_the_installed_release_after_newer_failures(self):
        base = om_kit.PROTECTED
        installed = self.tmp / 'installed'
        installed.mkdir()
        recent = 10**19
        expired = recent - (om_kit.PRUNE_AFTER_S + 1) * 10**9

        def stage(commit, timestamp):
            with patch.object(om_kit.time, 'time_ns', return_value=timestamp):
                record = om_kit.materialize_release(self.checkout, commit, 'approved')
            return pathlib.Path(record['path'])

        duplicate = stage(self.head, expired)
        original = stage(self.head, expired + 1)
        (installed / om_kit.RELEASE_FILE).write_text(json.dumps(inst.release_document(original)))

        with patch.object(om_kit, 'INSTALLED', installed), patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()):
            attempts = []
            for n in range(4):
                commit = self.commit('kit/lib/om_demo.py', f'A = {n + 2}\n', f'Attempt {n + 1}')
                tree = stage(commit, expired + 2 + n)
                with self.assertRaisesRegex(ValueError, 'install failed'):
                    om_kit._install_noted(tree, Mock(side_effect=ValueError('install failed')))
                attempts.append(tree)

            young_commit = self.commit('kit/lib/om_demo.py', 'A = 6\n', 'Recent attempt')
            young = stage(young_commit, recent - (om_kit.PRUNE_AFTER_S // 2) * 10**9)
            removed = om_kit.prune(base, now_ns=recent)
            self.assertTrue(original.is_dir(), 'cleanup removed the only retained copy of the installed release')
            self.assertEqual(om_kit.protected_identity(original)['commit'], om_kit.installed_release()['source_commit'])
            self.assertEqual(set(removed), {duplicate.parent.name, *(tree.parent.name for tree in attempts[:2])})
            self.assertEqual(set(base.iterdir()), {tree.parent for tree in [original, young, *attempts[2:]]})


class ReleaseDownloadTests(unittest.TestCase):
    installed_reader = staticmethod(om_kit.installed_release)

    def setUp(self):
        self.preflight = self.enterContext(patch.object(inst, 'settings_preflight'))
        self.enterContext(patch('om_core.require_host'))
        self.base = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = {'kit/lib/om_install.py': 'DOCKER_FREE_DEV_KIT = True\n', 'kit/bin/omctl': '# fixture\n',
                 'kit/lib/om_release.py': "LOCKED_RELEASE_BASE = True\nINSTALL_LAYOUT = 'om'\n",
                 'AGENTS.md': 'policy\n', 'tools/verify-release.py': 'raise RuntimeError("never run this")\n'}
        files.update({'docs/' + name: 'policy\n' for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS})
        repo = support.git_repo(self.base / 'src', files)
        (repo / 'CLAUDE.md').symlink_to('AGENTS.md')
        support.git(repo, 'add', 'CLAUDE.md')
        support.git(repo, 'commit', '-qm', 'include the allowed link')
        self.sha = support.git(repo, 'rev-parse', 'HEAD').stdout.strip()
        self.tree = support.git(repo, 'rev-parse', 'HEAD^{tree}').stdout.strip()
        self.archive = self.base / 'os-0.6.630.tar.gz'
        built = support.tool('build-release').build_archive(repo, self.sha, '0.6.630', self.archive)
        self.data = self.archive.read_bytes()
        self.tag = 'v0.6.630'
        self.asset = dict(name=self.archive.name, state='uploaded', digest='sha256:' + built['sha256'])
        self.release = dict(tag_name=self.tag, draft=False, prerelease=True, assets=[self.asset])
        self.ref = dict(ref='refs/tags/' + self.tag, object=dict(type='commit', sha=self.sha))
        self.proof = {'verificationResult': {'statement': {'subject': [
            {'name': self.archive.name, 'digest': {'sha256': built['sha256']}}]}}}
        self.attested = True
        self.main_sha = None
        self.compare_replies = {}
        self.installed = dict(state='ok', version='0.6.629', source_commit='b' * 40, source_tree='a' * 40)
        self.enterContext(patch.multiple(om_kit, VAR=self.base, PROTECTED=self.base / 'protected',
                                         PROTECTED_OWNER=os.getuid(), INSTALLED=self.base / 'installed'))
        self.enterContext(patch.object(om_kit, 'installed_release', side_effect=lambda: self.installed))
        self.enterContext(patch.object(om_kit, 'source_root', side_effect=AssertionError('unexpected checkout')))
        self.enterContext(patch.object(om_kit, '_reader_root', return_value=True))
        self.net = self.enterContext(patch.object(om_kit, '_run_bytes', side_effect=self.read))
        self.enterContext(patch.object(cli, 'detect_role', return_value='dev'))
        self.enterContext(patch('om_hold.assert_no_hold'))
        self.enterContext(patch.object(inst, 'settings_preflight'))
        self.enterContext(patch('om_core.require_host'))
        self.enterContext(patch.dict(os.environ))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def read(self, argv, data, timeout):
        self.assertNotIn('ReadWritePaths=', ' '.join(argv))
        if '/usr/bin/curl' in argv:
            self.assertIn('--disable', argv)
            url = argv[-1]
            prefix = 'https://api.github.com/repos/j3w1/os/'
            if url == 'https://github.com/j3w1/os/releases/download/v0.6.630/os-0.6.630.tar.gz':
                return subprocess.CompletedProcess(argv, 0, self.data)
            if url.startswith(prefix + 'compare/'):
                key = url[len(prefix + 'compare/'):].split('?', 1)[0]
                reply = self.compare_replies[key]
                if isinstance(reply, tuple):
                    return subprocess.CompletedProcess(argv, reply[0], reply[1])
                return subprocess.CompletedProcess(argv, 0, json.dumps(reply).encode())
            main_ref = dict(ref='refs/heads/main', object=dict(type='commit', sha=self.main_sha or self.ref['object']['sha']))
            result = {prefix + 'releases?per_page=100&page=1': [self.release],
                      prefix + 'releases/tags/' + self.tag: self.release,
                      prefix + 'git/ref/heads/main': main_ref,
                      prefix + 'git/ref/tags/' + self.tag: self.ref}[url]
            return subprocess.CompletedProcess(argv, 0, json.dumps(result).encode())
        command = argv[argv.index('/usr/bin/gh') + 1:]
        self.assertEqual(command[:2], ['attestation', 'verify'])
        self.assertEqual(pathlib.Path(command[2]).read_bytes(), self.data)
        self.assertEqual(command[3:], ['--hostname', 'github.com', '--repo', 'j3w1/os', '--signer-workflow',
                                       'j3w1/os/.github/workflows/cut-release.yml', '--source-ref', 'refs/heads/main',
                                       '--source-digest', self.ref['object']['sha'], '--deny-self-hosted-runners',
                                       '--format', 'json'])
        return subprocess.CompletedProcess(argv, 0 if self.attested else 1, json.dumps([self.proof]).encode())

    def check(self, *args):
        return om_kit.update_main(['apply', '--check-only', *args], here=om_kit.INSTALLED)

    def test_admission_plans_with_only_admin_writable_and_archive_readable(self):
        import om_admin_fam_dev as admin

        store = self.base / 'admin'
        store.mkdir()
        store.chmod(0o711)  # om-admin.tmpfiles, with ProtectSystem=strict outside this subtree
        self.base.chmod(0o555)
        self.addCleanup(self.base.chmod, 0o700)

        def confined(argv, data, timeout):
            if '/usr/bin/gh' in argv:
                archive = pathlib.Path(argv[argv.index('verify') + 1])
                self.assertEqual(archive.parent.parent, store)
                self.assertTrue(archive.parent.stat().st_mode & 0o001)
                self.assertTrue(archive.stat().st_mode & 0o004)
                self.assertIn('--property=ProtectSystem=strict', argv)
            return self.read(argv, data, timeout)

        self.net.side_effect = confined
        with patch.object(inst, 'installed_manifest', return_value={}):
            plan = admin.release_facts(self.sha)['plan']
        self.assertEqual(plan['release']['archive_sha256'], self.asset['digest'][7:])
        self.assertEqual(list(store.iterdir()), [])

    def republish(self, upstream):
        self.tree = git(upstream, 'rev-parse', self.sha + '^{tree}').stdout.strip()
        self.archive.unlink()
        built = support.tool('build-release').build_archive(upstream, self.sha, '0.6.630', self.archive)
        self.data = self.archive.read_bytes()
        self.asset['digest'] = 'sha256:' + built['sha256']
        self.proof['verificationResult']['statement']['subject'][0]['digest']['sha256'] = built['sha256']
        self.ref['object']['sha'] = self.sha

    def publish_layout(self, declaration):
        repo = self.base / 'src'
        (repo / 'kit/lib/om_release.py').write_text(
            'LOCKED_RELEASE_BASE = True\n' + declaration + 'raise AssertionError("do not import target")\n')
        git(repo, 'commit', '-qam', 'declare installation layout')
        self.sha = git(repo, 'rev-parse', 'HEAD').stdout.strip()
        self.republish(repo)

    def test_other_layout_stops_before_prompt_publication_or_dispatch(self):
        import om_admin_fam_dev as admin

        (self.base / 'admin').mkdir()
        self.publish_layout("INSTALL_LAYOUT = 'renamed'\n")
        with (patch('om_manage.confirm') as ask, patch.object(cli, 'replace_process') as execute,
              patch.object(om_kit, 'prune') as prune, patch.object(inst, 'changed_paths') as compare):
            with self.assertRaisesRegex(ValueError, 'layout.*manual migration'):
                om_kit.update_main(['apply'], here=om_kit.INSTALLED)
            with self.assertRaisesRegex(admin.PlanError, 'layout.*manual migration'):
                admin.release_facts(self.sha)
            ask.assert_not_called()
            execute.assert_not_called()
            prune.assert_not_called()
            compare.assert_not_called()
        self.assertFalse(om_kit.PROTECTED.exists())
        self.assertFalse(om_kit.INSTALLED.exists())

    def test_current_layout_allows_verified_installation(self):
        with patch.object(inst, 'confirm'), patch.object(cli, 'replace_process') as execute:
            self.publish_layout("INSTALL_LAYOUT = 'om'\n")
            om_kit.update_main(['apply', '--commit', self.sha], here=om_kit.INSTALLED)
            self.promote(execute.call_args.args[0].parents[2])

    def test_original_and_unmarked_layouts_cannot_replace_this_installation(self):
        for declaration in ("INSTALL_LAYOUT = 'ce-dev'\n", ''):
            with self.subTest(declaration=declaration), patch.object(cli, 'replace_process') as execute:
                self.publish_layout(declaration)
                with self.assertRaisesRegex(ValueError, 'layout.*manual migration.*move-layout'):
                    om_kit.update_main(['apply', '--commit', self.sha], here=om_kit.INSTALLED)
                execute.assert_not_called()

    def test_card_fetches_the_unfetched_merge_once_and_checks_the_approved_head(self):
        import om_admin_fam_dev as admin

        (self.base / 'admin').mkdir()
        upstream, local = self.base / 'src', self.base / 'local'
        git(self.base, 'clone', '-q', '--no-local', str(upstream), str(local))
        base = git(upstream, 'rev-parse', 'HEAD^').stdout.strip()
        head = self.sha
        self.sha = git(upstream, 'commit-tree', self.tree, '-p', base, '-p', head, '-m', 'merge').stdout.strip()
        git(upstream, 'update-ref', 'refs/heads/main', self.sha)
        self.republish(upstream)
        binding = dict(repo=admin.REPO, base=base, candidate=head, answered_at=1, answer_date=1)
        pr = dict(number=7, head_sha=head, merge_commit_sha=self.sha, merged_at='2026-01-01T00:00:00Z')
        with (patch.object(om_kit, 'source_root', return_value=local),
              patch.object(om_kit, '_reader_root', return_value=False),
              patch.object(inst, 'installed_manifest', return_value={}),
              patch.object(admin, 'commit_checks', return_value=dict(passed=1, pending=[], failing=[])),
              patch.object(admin, 'merged_release_pr', return_value=pr),
              patch.object(admin, 'fetch_main', side_effect=lambda repo: git(repo, 'fetch', 'origin', 'main')) as fetch):
            with self.assertRaises(admin.PlanError) as refused:
                admin.plan_release_install({'sha': self.sha}, {'ship_binding': binding})
            self.assertEqual(refused.exception.code, 'ship_binding')
            self.assertIn('old checkout format', str(refused.exception))
            fetch.assert_not_called()

    def test_checkout_host_card_fetches_the_unfetched_merge_once_and_checks_the_approved_head(self):
        import om_admin_fam_dev as admin

        upstream, local = self.base / 'src', self.base / 'local'
        base = git(upstream, 'rev-parse', 'HEAD').stdout.strip()
        base_tree = git(upstream, 'rev-parse', base + '^{tree}').stdout.strip()
        git(self.base, 'clone', '-q', '--no-local', str(upstream), str(local))
        (upstream / 'VERSION').write_text('5.0.631\n')
        git(upstream, 'add', 'VERSION')
        git(upstream, 'commit', '-q', '-m', 'candidate 5.0.631')
        head = git(upstream, 'rev-parse', 'HEAD').stdout.strip()
        head_tree = git(upstream, 'rev-parse', head + '^{tree}').stdout.strip()
        self.sha = git(upstream, 'commit-tree', head_tree, '-p', base, '-p', head, '-m', 'merge').stdout.strip()
        git(upstream, 'update-ref', 'refs/heads/main', self.sha)
        binding = dict(repo=admin.REPO, base=base, candidate=head, answered_at=1, answer_date=1)
        pr = dict(number=7, head_sha=head, merge_commit_sha=self.sha, merged_at='2026-01-01T00:00:00Z')
        self.installed = dict(state='ok', version='5.0.630', source_commit=base, source_tree=base_tree)
        with (patch.object(om_kit, 'source_root', return_value=local),
              patch.object(om_kit, '_reader_root', return_value=False),
              patch.object(om_kit, 'github_main', return_value=self.sha),
              patch.object(admin, 'commit_checks', return_value=dict(passed=1, pending=[], failing=[])),
              patch.object(admin, 'merged_release_pr', return_value=pr),
              patch.object(admin, 'fetch_main', side_effect=lambda repo: git(repo, 'fetch', 'origin', 'main')) as fetch):
            facts = admin.plan_release_install({'sha': self.sha}, {'ship_binding': binding})
            self.assertEqual(facts['ship']['head'], head)
            with self.assertRaises(admin.PlanError) as refused:
                admin.plan_release_install({'sha': self.sha}, {'ship_binding': dict(binding, candidate='e' * 40)})
            self.assertEqual(refused.exception.code, 'head_mismatch')
            fetch.assert_called_once_with(local)

    def test_commit_on_main_accepts_identical_and_behind_and_fails_closed(self):
        newer = 'c' * 40
        self.main_sha = newer
        self.assertTrue(om_kit.commit_on_main(newer, main=newer))
        key = f'{newer}...{self.sha}'
        self.compare_replies[key] = {
            'status': 'behind', 'ahead_by': 0, 'behind_by': 3,
            'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': self.sha},
        }
        self.assertTrue(om_kit.commit_on_main(self.sha, main=newer))
        self.compare_replies[key] = {
            'status': 'identical', 'ahead_by': 0, 'behind_by': 0,
            'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': self.sha},
        }
        self.assertTrue(om_kit.commit_on_main(self.sha, main=newer))
        for label, bad in (
            ('diverged', {'status': 'diverged', 'ahead_by': 1, 'behind_by': 2,
                          'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': 'd' * 40}}),
            ('ahead', {'status': 'ahead', 'ahead_by': 1, 'behind_by': 0,
                       'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': newer}}),
            ('merge_base_mismatch', {'status': 'behind', 'ahead_by': 0, 'behind_by': 2,
                                     'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': 'd' * 40}}),
            ('ahead_nonzero', {'status': 'behind', 'ahead_by': 1, 'behind_by': 2,
                               'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': self.sha}}),
            ('behind_zero', {'status': 'behind', 'ahead_by': 0, 'behind_by': 0,
                             'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': self.sha}}),
        ):
            with self.subTest(false_case=label):
                self.compare_replies[key] = bad
                self.assertFalse(om_kit.commit_on_main(self.sha, main=newer))
        for label, broken in (
            ('unknown_status', {'status': 'other', 'ahead_by': 0, 'behind_by': 1,
                                'base_commit': {'sha': newer}, 'merge_base_commit': {'sha': self.sha}}),
            ('base_mismatch', {'status': 'behind', 'ahead_by': 0, 'behind_by': 1,
                               'base_commit': {'sha': 'e' * 40}, 'merge_base_commit': {'sha': self.sha}}),
            ('missing_merge_base', {'status': 'behind', 'ahead_by': 0, 'behind_by': 1,
                                    'base_commit': {'sha': newer}}),
            ('truncated_json', (0, b'{"status": "behind"')),
            ('http_error', (22, b'')),
        ):
            with self.subTest(error_case=label):
                self.compare_replies[key] = broken
                with self.assertRaises(ValueError):
                    om_kit.commit_on_main(self.sha, main=newer)

    def test_published_release_card_binds_and_rechecks_tag_commit_archive_manifest(self):
        import om_admin_fam_dev as admin

        (self.base / 'admin').mkdir()
        newer_main = '9' * 40
        self.main_sha = newer_main
        self.compare_replies[f'{newer_main}...{self.sha}'] = {
            'status': 'behind', 'ahead_by': 0, 'behind_by': 2,
            'base_commit': {'sha': newer_main}, 'merge_base_commit': {'sha': self.sha},
        }
        checked = []

        def fake_checks(commit):
            checked.append(commit)
            return dict(passed=1, pending=[], failing=[])

        with (patch.object(inst, 'installed_manifest', return_value={}),
              patch.object(admin, 'commit_checks', side_effect=fake_checks)):
            bound = admin.ship_proposal_binding(self.sha)
            self.assertEqual(set(bound), {'repo', 'tag', 'commit', 'archive_sha256', 'manifest_digest'})
            self.assertEqual((bound['repo'], bound['tag'], bound['commit'], bound['archive_sha256']),
                             (admin.REPO, self.tag, self.sha, self.asset['digest'][7:]))
            ship_binding = {**bound, 'id': 'oq-' + '1' * 24, 'answered_at': 1, 'answer_date': 1}
            facts = admin.plan_release_install({'sha': self.sha}, {'ship_binding': ship_binding})
            self.assertEqual(checked, [self.sha])
            self.assertEqual(facts['ship'], bound)

            # Commit outside main is refused at both proposal and admission.
            self.compare_replies[f'{newer_main}...{self.sha}'] = {
                'status': 'diverged', 'ahead_by': 1, 'behind_by': 1,
                'base_commit': {'sha': newer_main}, 'merge_base_commit': {'sha': 'd' * 40},
            }
            for call in (lambda: admin.ship_proposal_binding(self.sha),
                         lambda: admin.plan_release_install({'sha': self.sha}, {'ship_binding': ship_binding})):
                with self.assertRaises(admin.PlanError) as err:
                    call()
                self.assertEqual(err.exception.code, 'not_github_main')

            self.compare_replies[f'{newer_main}...{self.sha}'] = {
                'status': 'behind', 'ahead_by': 0, 'behind_by': 2,
                'base_commit': {'sha': newer_main}, 'merge_base_commit': {'sha': self.sha},
            }
            # Another archive or manifest than on the card is refused.
            with self.assertRaises(admin.PlanError) as arch_err:
                admin.plan_release_install({'sha': self.sha}, {'ship_binding': dict(ship_binding, archive_sha256='0' * 64)})
            self.assertEqual(arch_err.exception.code, 'archive_mismatch')
            with self.assertRaises(admin.PlanError) as man_err:
                admin.plan_release_install({'sha': self.sha}, {'ship_binding': dict(ship_binding, manifest_digest='0' * 64)})
            self.assertEqual(man_err.exception.code, 'manifest_mismatch')

            # A tag that moved to another commit is refused.
            with patch.dict(self.ref['object'], sha='e' * 40), self.assertRaises(admin.PlanError) as tag_err:
                admin.plan_release_install({'sha': self.sha}, {'ship_binding': ship_binding})
            self.assertEqual(tag_err.exception.code, 'github')

            # Downgrade via an older card tag is refused.
            with patch.dict(self.installed, version='0.6.631'), self.assertRaises(admin.PlanError) as down_err:
                admin.plan_release_install({'sha': self.sha}, {'ship_binding': ship_binding})
            self.assertEqual(down_err.exception.code, 'downgrade')

        # Directly before install, release_install re-verifies tag, commit, archive and manifest.
        step = dict(op='fixture', args={'sha': self.sha}, capability='dev.release.install',
                    facts=facts, caller_native={})
        with patch.object(admin, '_run') as child, patch('om_admin_credential.verify_root_launch'):
            with patch.dict(self.ref['object'], sha='e' * 40), self.assertRaises(admin.StepError):
                admin.release_install(step)
            bad_ship_step = dict(step, facts=dict(facts, ship=dict(bound, manifest_digest='0' * 64)))
            with self.assertRaisesRegex(admin.StepError, 'changed'):
                admin.release_install(bad_ship_step)
            child.assert_not_called()

    def test_installed_entry_cannot_choose_git_during_the_promotion_gap(self):
        with om_kit.verified_release(persist=True) as record:
            tree = pathlib.Path(record['path'])
            self.promote(tree)
        rename = pathlib.Path.rename
        gap = []

        def during_promotion(source, target):
            if target == om_kit.INSTALLED:
                gap.append(not target.exists())
                with (patch.object(om_kit, 'installed_release', self.installed_reader),
                      patch.object(om_manage, 'authorize'), self.assertRaisesRegex(ValueError, 'installed release')):
                    om_kit.update_main(['apply', '--no-pull', '--commit', self.sha, '--yes'], here=target)
            return rename(source, target)

        with patch.object(inst, 'confirm'), patch.object(pathlib.Path, 'rename', during_promotion):
            self.promote(tree)
        self.assertEqual(gap, [True])

    def test_rollback_refuses_a_verified_child_without_the_locked_check_before_prompt(self):
        upstream = self.base / 'src'
        (upstream / 'kit/lib/om_release.py').write_text("INSTALL_LAYOUT = 'om'\nraise RuntimeError('must never execute')\n")
        git(upstream, 'commit', '-qam', 'earlier updater without a locked identity check')
        self.sha = git(upstream, 'rev-parse', 'HEAD').stdout.strip()
        self.republish(upstream)
        self.installed.update(version='0.6.631')

        def overtaken(*args):
            self.installed.update(version='0.6.632', source_commit='e' * 40)

        self.assertEqual(self.check('--tag', self.tag), 0)
        with (patch('om_manage.confirm', side_effect=overtaken) as ask, patch('om_manage.authorize'),
              patch.object(cli, 'replace_process') as execute, self.assertRaisesRegex(ValueError, 'manual.*no other update')):
            om_kit.update_main(['apply', '--tag', self.tag, '--commit', self.sha, '--yes'], here=om_kit.INSTALLED)
        ask.assert_not_called()
        execute.assert_not_called()
        self.assertFalse(om_kit.PROTECTED.exists())

    def age_during_use(self, tree):
        import time
        future = time.time_ns() + (om_kit.PRUNE_AFTER_S + 10) * 10**9
        with patch('time.time_ns', side_effect=range(future, future + 1000)):
            for _ in range(om_kit.KEEP_TREES + 1):
                with om_kit.verified_release(persist=True):
                    pass
        self.assertTrue((tree / 'kit/bin/omctl').is_file())
        return future

    def test_active_copy_survives_pruning_through_cli_exec_then_can_be_reclaimed(self):
        active = []

        def handover(entry, argv):
            tree = entry.parents[2]
            future = self.age_during_use(tree)
            active.append((tree, future))
            handles = [int(fd.name) for fd in pathlib.Path('/proc/self/fd').iterdir()
                       if fd.resolve() == tree.parent]
            self.assertTrue(any(os.get_inheritable(fd) for fd in handles))

        with patch.object(cli, 'replace_process', side_effect=handover):
            om_kit.update_main(['apply', '--commit', self.sha], here=om_kit.INSTALLED)
        (tree, future), = active
        self.assertIn(tree.parent.name, om_kit.prune(om_kit.PROTECTED, now_ns=future))

    def test_maintenance_retains_its_own_aged_copy_until_final_readback(self):
        import om_admin_fam_dev as admin

        with om_kit.verified_release(persist=True) as initial:
            self.promote(pathlib.Path(initial['path']))
        step = dict(op='fixture', facts=dict(installed=admin.installed_identity(), selected={}))
        state = {}

        def child(argv, *, env, **kwargs):
            tree = pathlib.Path(env['OM_KIT_SOURCE'])
            self.age_during_use(tree)
            state.update(operation=step['op'], attempt=env['OM_UPDATE_ATTEMPT'], scope='system', phase='accepted')
            return subprocess.CompletedProcess(argv, 0)

        with (patch('om_maintenance_inputs.verify'), patch.object(admin, '_run', side_effect=child),
              patch.object(admin, '_json', return_value=state), patch.object(admin, '_timeout', return_value=None)):
            self.assertIn('accepted', admin.system_maintain(step)['verdict'])

    def test_newer_install_while_answering_stops_under_lock_before_effects(self):
        self.installed['manifest_digest'] = 'c' * 64

        def answer(question, expected):
            self.assertEqual(expected, self.sha)
            self.installed.update(version='0.6.631', source_commit='f' * 40)

        with patch('om_manage.confirm', side_effect=answer) as confirm, patch.object(cli, 'replace_process') as execute:
            om_kit.update_main(['apply'], here=om_kit.INSTALLED)
        confirm.assert_called_once()
        tree = execute.call_args.args[0].parents[2]
        with (patch.object(om_release, 'KIT', tree / 'kit'), patch.object(om_release, 'require_host'),
              patch.object(inst, 'owner_and_mount'), patch.object(om_release, 'transaction_lock') as lock,
              patch('om_orca_update.incomplete', side_effect=AssertionError('entered lifecycle work'))):
            with self.assertRaisesRegex(ValueError, 'installed release changed'):
                om_release.apply('dev')
            lock.assert_called_once_with('dev')

    def test_aged_maintenance_source_survives_concurrent_preparation(self):
        import om_admin_fam_dev as admin

        with patch('time.time_ns', return_value=1), om_kit.verified_release(persist=True) as old:
            self.installed.update(version=old['version'], source_commit=self.sha, source_tree=self.tree,
                                  manifest_digest=old['manifest_digest'])
        for index in range(om_kit.KEEP_TREES):
            (om_kit.PROTECTED / ('abcdefabcdef-' + str(index + 2))).mkdir()
        record = admin._protected(self.sha, 'maintenance fixture', maintenance=True,
                                  copies=self.enterContext(contextlib.ExitStack()))
        tree = pathlib.Path(record['path'])

        def concurrent(*args, **kwargs):
            with om_kit.verified_release(persist=True):
                self.assertTrue((tree / 'kit/bin/omctl').is_file())
            return subprocess.CompletedProcess(args, 0)

        with patch.object(admin, '_run', side_effect=concurrent):
            rc, _ = admin._apply_from(record, {'op': 'fixture'}, ('PACKAGES',), ('--system',), 30,
                                     selected={}, attempt='a' * 32)
        self.assertEqual(rc, 0)
        self.assertEqual(om_kit.protected_identity(tree)['manifest_digest'], old['manifest_digest'])

    def test_repeat_after_rollback_cannot_report_a_previous_detached_success(self):
        import om_release_jobs as jobs

        with (patch.object(jobs.core, 'VAR', self.base),
              patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch('os.chown'), patch('os.geteuid', return_value=0),
              patch.object(jobs, '_active', return_value=None), patch.object(jobs, '_submit') as submit):
            with jobs._admission('install'):
                job = jobs._queue('install', self.sha, 'run_fixture')
                jobs._save(job, state='passed', transaction='d' * 32, mail='sent', exit=0)
            self.assertNotEqual(self.installed['source_commit'], self.sha)
            result = jobs.start('install', self.sha, 'run_fixture')
            self.assertFalse(result['ok'])
            self.assertNotEqual(result['job']['state'], 'passed')
            submit.assert_not_called()
            self.assertEqual(jobs._jobs('install'), [job])

    def promote(self, tree):
        bindir = self.base / 'bin'
        bindir.mkdir(exist_ok=True)
        with patch.multiple(inst, KIT=tree / 'kit', DEST=om_kit.INSTALLED, BINDIR=bindir,
                            ROLLBACK=self.base / 'rollback'):
            inst._sync_source('dev')
        installed = json.loads((om_kit.INSTALLED / 'release.json').read_text())
        self.assertEqual(installed, dict(schema_version=1, source_commit=self.sha, source_tree=self.tree,
                                         version='0.6.630', manifest_digest=hashlib.sha256(
                                             (tree / 'SHA256SUMS').read_bytes()).hexdigest()))
        self.installed.update(installed)
        self.assertTrue(om_kit.release_matches(om_kit.protected_identity(tree), self.installed))

    def test_manual_bootstrap_and_old_job_boundary_are_documented(self):
        guide = ' '.join((ROOT / 'docs/run/MAINTAIN.md').read_text().split())
        self.assertIn('Install the first release with this updater by hand', guide)
        self.assertIn('After a manual rollback to an older updater, do not rely on detached results', guide)
        self.assertNotIn('update apply --tag v0.6.630 --commit', guide)

    def test_guard_declaration_and_legacy_exclusion_match_the_security_guide(self):
        guide = ' '.join((ROOT / 'docs/secure/SECURITY.md').read_text().split())
        marker = 'LOCKED_RELEASE_BASE = True'
        self.assertIn(marker, (ROOT / 'kit/lib/om_release.py').read_text().splitlines())
        self.assertIn(marker, guide)
        self.assertIn('with no other update running', guide)

    def test_explicit_rollback_requires_matching_commit_proof_and_owner_answer(self):
        self.installed['version'] = '0.6.631'
        with patch.object(cli, 'replace_process') as execute, patch('om_manage.confirm') as confirm:
            args = ['apply', '--tag', self.tag, '--commit']
            with self.assertRaisesRegex(ValueError, 'requested commit'):
                om_kit.update_main([*args, 'e' * 40], here=om_kit.INSTALLED)
            self.assertFalse(om_kit.PROTECTED.exists())
            self.attested = False
            with self.assertRaisesRegex(ValueError, 'attestation'):
                om_kit.update_main([*args, self.sha], here=om_kit.INSTALLED)
            self.assertFalse(list(om_kit.PROTECTED.glob('*')))
            confirm.assert_not_called()
            execute.assert_not_called()
            self.attested = True
            om_kit.update_main([*args, self.sha], here=om_kit.INSTALLED)
            confirm.assert_called_once()
            self.assertEqual(confirm.call_args.args[1], self.sha)
        entry, argv = execute.call_args.args
        self.assertEqual(argv, ['host', 'update', 'apply', '--no-pull', '--commit', self.sha])
        tree = entry.parents[2]
        record = om_kit.protected_identity(tree)
        self.assertEqual(record['attestation'], self.proof)
        self.assertEqual(record['archive_sha256'], hashlib.sha256(self.data).hexdigest())
        om_kit.require_release_base(record)
        self.promote(tree)
        (tree / 'kit/bin/omctl').write_text('changed')
        self.assertFalse(om_kit.verify_tree(tree)[0])

    def test_card_installs_only_the_verified_plan_and_reads_back_the_same_manifest(self):
        import om_admin_fam_dev as admin

        (self.base / 'admin').mkdir()
        with (patch.object(inst, 'installed_manifest', return_value={}),
              patch.object(admin, 'commit_checks', return_value=dict(passed=1, pending=[], failing=[]))):
            facts = admin.plan_release_install({'sha': self.sha}, {})
        facts['ship'] = dict(repo=admin.REPO, head='e' * 40, candidate='e' * 40, base='d' * 40, pr=7,
                             merged_at='2026-01-01T00:00:00Z')
        step = dict(op='fixture', args={'sha': self.sha}, capability='dev.release.install',
                    facts=facts, caller_native={})
        with patch.object(admin, '_run') as child:
            with patch.dict(self.asset, digest='sha256:' + 'f' * 64), self.assertRaisesRegex(
                    admin.StepError, 'changed after planning'):
                admin.release_install(step)
            self.attested = False
            with self.assertRaisesRegex(admin.StepError, 'attestation'):
                admin.release_install(step)
            child.assert_not_called()
        self.attested = True
        tx = dict(status='complete', source_sha=self.sha[:12], source_commit=self.sha,
                  to_version=facts['version'], manifest_sha256=facts['manifest_digest'],
                  started_at='2026-01-01T00:00:00Z')

        def apply(argv, *, env, **kwargs):
            tree = pathlib.Path(env['OM_KIT_SOURCE'])
            self.assertEqual(argv, admin.apply_argv(tree, ('INSTALL',)))
            self.promote(tree)
            return subprocess.CompletedProcess(argv, 0)

        with (patch.object(admin, '_run', side_effect=apply), patch.object(admin, '_transaction', return_value=tx),
              patch.object(admin, '_timeout', return_value=30), patch.object(admin, '_since', return_value=1),
              patch('om_admin_credential.verify_root_launch') as verify, patch.object(admin, 'dispatch') as dispatch):
            result = admin.release_install(step)
            self.assertEqual([c.kwargs['claim'] for c in verify.call_args_list], ['verifying', 'dispatching'])
            dispatch.assert_called_once_with(step['capability'])
            self.assertEqual(result['native']['release']['commit'], self.sha)
            op = {'plan': {'facts': facts}}
            self.assertEqual(admin.readback_release_install(op), 'succeeded')
            for key, value in (('source_commit', 'f' * 40), ('to_version', '0.6.631'), ('manifest_sha256', None)):
                with self.subTest(key=key), patch.dict(tx, {key: value}):
                    self.assertIsNone(admin.readback_release_install(op))
            self.installed['manifest_digest'] = 'e' * 64
            self.assertIsNone(admin.readback_release_install(op))

    def test_maintenance_rechecks_even_a_same_version_install_before_tool_changes(self):
        with om_kit.verified_release(persist=True) as record:
            self.promote(pathlib.Path(record['path']))
        with om_kit.verified_release(persist=True) as current:
            self.installed['manifest_digest'] = 'd' * 64
            with (patch.object(om_release, 'transaction_lock') as lock,
                  patch('om_machine_update.apply_tools') as apply, self.assertRaisesRegex(ValueError, 'changed')):
                om_kit.update_main(['apply', '--only', 'vercel'], here=pathlib.Path(current['path']) / 'kit')
            lock.assert_called_once_with('dev')
            apply.assert_not_called()

    def test_relay_retry_pins_a_published_version_and_keeps_checkout_retry(self):
        tx = om_release.Transaction('tx', 'dev', 'now', to_version='0.6.630', source_commit=self.sha)
        self.assertEqual(om_release.relay_retry(tx),
                         f'sudo omctl host update apply --tag {self.tag} --commit {self.sha}')
        tx.to_version = '5.0.630'
        self.assertEqual(om_release.relay_retry(tx), 'sudo omctl host update apply --no-pull')

    def test_repeated_request_requires_the_same_completed_transaction(self):
        import om_release_jobs as jobs

        with (patch.object(jobs.core, 'VAR', self.base),
              patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch('os.chown'), patch('os.geteuid', return_value=0), patch.object(jobs, '_active', return_value=None),
              patch.object(jobs, '_submit') as submit, patch.object(jobs, '_installed_transaction') as receipt):
            with jobs._admission('install'):
                job = jobs._queue('install', self.sha, 'run_fixture')
                jobs._save(job, state='passed', transaction='d' * 32, mail='sent', exit=0)
            receipt.return_value = {'id': 'e' * 32}
            self.assertFalse(jobs.start('install', self.sha, 'run_fixture')['ok'])
            self.assertEqual(jobs.start('install', self.sha, 'run_fixture')['job']['state'], 'superseded')
            receipt.return_value = None
            self.assertEqual(jobs.start('install', self.sha, 'run_fixture')['job']['state'], 'unverified')
            receipt.return_value = {'id': job['transaction']}
            self.assertTrue(jobs.start('install', self.sha, 'run_fixture')['ok'])
            submit.assert_not_called()

    def test_detached_transaction_requires_the_installed_manifest(self):
        import om_release_jobs as jobs

        self.installed.update(source_commit=self.sha, manifest_digest='a' * 64)
        receipt = {'manifest_sha256': 'b' * 64}
        with patch('om_installed_release.completed_dev_release', return_value=receipt):
            self.assertIsNone(jobs._installed_transaction(self.sha))
            receipt['manifest_sha256'] = 'a' * 64
            self.assertEqual(jobs._installed_transaction(self.sha), receipt)

    def test_only_a_matching_active_unit_reports_starting_without_changing_the_queue(self):
        import om_release_jobs as jobs

        job = {'id': self.sha + '-' + '1' * 32, 'state': 'queued'}
        for active in (job['id'], self.sha + '-' + '2' * 32, None):
            with self.subTest(active=active), patch.object(jobs, '_jobs', return_value=[job]), patch.object(
                    jobs, '_active', return_value=active):
                self.assertEqual(jobs.status()[0]['state'], 'starting' if active == job['id'] else 'queued')
                self.assertEqual(job['state'], 'queued')

    def test_check_only_uses_the_registered_command_and_leaves_no_install_or_copy(self):
        with patch.object(cli, 'KIT', om_kit.INSTALLED), patch('om_manage.confirm') as confirm, \
                patch.object(om_release, 'apply') as apply:
            spec = registry.by_path(('host', 'update', 'apply'))
            self.assertFalse(registry.operation(spec, ['--check-only'])['mutates'])
            with self.assertRaisesRegex(model.Refused, '--commit'):
                cli.public_dispatch(spec, ['--tag', self.tag], model.Invocation(role='dev'))
            self.net.assert_not_called()
            self.assertEqual(cli.public_dispatch(spec, ['--check-only', '--tag', self.tag],
                                                model.Invocation(role='dev')), 0)
            self.preflight.assert_not_called()
            confirm.assert_not_called()
            apply.assert_not_called()
        self.assertIn(self.sha, self.stdout.getvalue())
        self.assertIn(self.tree, self.stdout.getvalue())
        self.assertIn('No copy was kept.', self.stdout.getvalue())
        self.assertTrue(self.stdout.getvalue().rstrip().endswith('Nothing was installed.'))
        self.assertFalse(om_kit.PROTECTED.exists())
        self.assertFalse(list(self.base.glob('.os-release-*')))

    def test_changed_archive_cannot_reach_verification_or_unpacking(self):
        self.data += b'changed'
        with patch.object(pt, 'unpack_archive') as unpack, patch.object(om_kit, '_verify_provenance') as verify:
            with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                self.check()
            verify.assert_not_called()
            unpack.assert_not_called()

    def test_hand_upload_with_correct_digest_but_no_cut_proof_is_refused_before_unpacking(self):
        self.attested = False
        with patch.object(pt, 'unpack_archive') as unpack:
            with self.assertRaisesRegex(ValueError, 'attestation'):
                self.check()
            unpack.assert_not_called()

    def test_changed_file_during_attestation_stops_before_unpacking(self):
        verify = om_kit._verify_provenance
        def changed(path, release):
            proof = verify(path, release)
            path.write_bytes(b'replaced')
            return proof
        with patch.object(om_kit, '_verify_provenance', changed), patch.object(pt, 'unpack_archive') as unpack:
            with self.assertRaisesRegex(ValueError, 'changed during verification'):
                self.check()
            unpack.assert_not_called()

    def test_wrong_proof_and_moved_tag_never_publish_a_checked_tree(self):
        for failure in ('subject', 'tag', 'readback', 'download'):
            with self.subTest(failure), contextlib.ExitStack() as stack:
                if failure == 'subject':
                    stack.enter_context(patch.dict(self.proof, verificationResult={'statement': {'subject': []}}))
                elif failure == 'tag':
                    stack.enter_context(patch.dict(self.ref['object'], sha='d' * 40))
                elif failure == 'readback':
                    release = om_kit._select_github_release()
                    stack.enter_context(patch.object(om_kit, '_select_github_release',
                                                    side_effect=[release, dict(release, commit='d' * 40)]))
                else:
                    stack.enter_context(patch.object(om_kit, '_run_bytes', side_effect=subprocess.TimeoutExpired('curl', 1)))
                with self.assertRaises(ValueError):
                    self.check()
                self.assertFalse(om_kit.PROTECTED.exists())
                self.assertFalse(list(self.base.glob('.os-release-*')))

    def test_downgrade_requires_a_named_tag_and_legacy_version_can_upgrade(self):
        self.installed['version'] = '0.6.631'
        with self.assertRaisesRegex(ValueError, 'downgrade'):
            self.check()
        self.assertEqual(self.check('--tag', self.tag), 0)
        self.installed['version'] = '5.0.630'
        self.assertEqual(self.check(), 0)

    def test_incompatible_check_flags_are_refused_without_any_network_or_install(self):
        for flag in ('--detach', '--system', '--yes', '--no-pull', '--activate'):
            with self.subTest(flag), self.assertRaises(model.Refused):
                self.check(flag)
        self.net.assert_not_called()


class OfflineCutTests(ProtectedCase):
    """The operator prepares the copy up front. Only the final host reconciliation is simulated."""

    def setUp(self):
        super().setUp()
        self.dest = self.tmp / 'installed'
        self.bindir = self.tmp / 'bin'
        self.bindir.mkdir()
        self.enterContext(patch.multiple(om_kit, INSTALLED=self.dest, INSTALLED_OWNER=os.getuid()))
        self.enterContext(patch.multiple(inst, DEST=self.dest, BINDIR=self.bindir, ROLLBACK=self.tmp / 'rollback'))
        self.enterContext(patch.object(inst, 'confirm'))
        self.enterContext(patch.object(inst, 'as_owner', side_effect=lambda argv: argv))
        self.enterContext(patch.object(cli, 'detect_role', return_value='dev'))
        self.enterContext(patch('om_hold.assert_no_hold'))
        self.enterContext(patch.object(inst, 'settings_preflight'))
        self.enterContext(patch('om_core.require_host'))
        self.enterContext(patch.object(om_kit, 'source_root', side_effect=AssertionError('no checkout')))
        self.enterContext(patch.object(om_kit, 'prepare_checkout', side_effect=AssertionError('no pull')))
        self.net = self.enterContext(patch.object(om_kit, '_run_bytes', side_effect=AssertionError('no network')))

    def prepare(self, version):
        archive = self.tmp / f'os-{version}.tar.gz'
        built = support.tool('build-release').build_archive(self.checkout, self.head, version, archive)
        folder = om_kit.PROTECTED / (self.head[:12] + '-' + version.split('.')[-1])
        folder.mkdir(parents=True)
        tree = folder / 'tree'
        pt.unpack_archive(archive, tree, f'os-{version}')
        count, _ = pt.verify_manifest_tree(tree)
        record = om_kit._save(folder, dict(schema_version=1, commit=self.head, subject='Trial', origin='release',
                                          checkout=None, path=str(tree), source_tree=built['tree'], files=count,
                                          state='verified', reason=None))
        return tree, record

    def apply(self, tree):
        with patch.object(cli, 'KIT', tree / 'kit'), patch.object(inst, 'KIT', tree / 'kit'):
            spec = registry.by_path(('host', 'update', 'apply'))
            return cli.public_dispatch(spec, ['--no-pull'], model.Invocation(role='dev'))

    def test_protected_switch_and_next_version_install_offline(self):
        self.dest.mkdir()
        (self.dest / 'release.json').write_text(json.dumps({'schema_version': 1, 'version': '5.0.630'}))
        self.assertEqual(om_kit.installed_release()['version'], '5.0.630')

        def promote(role, **kwargs):
            inst._sync_source(role)
            return 0

        with patch.object(om_release, 'apply', side_effect=promote) as apply:
            for version in ('0.6.630', '0.6.631'):
                if version == '0.6.631':
                    self.head = self.commit('kit/lib/om_demo.py', 'A = 2\n', 'Second release')
                tree, record = self.prepare(version)
                self.assertEqual(self.apply(tree), 0)
                installed = om_kit.installed_release()
                self.assertEqual(installed['version'], version)
                self.assertEqual(installed['source_commit'], self.head)
                self.assertEqual(installed['source_tree'], record['source_tree'])
                self.assertEqual(installed['manifest_digest'], hashlib.sha256((tree / 'SHA256SUMS').read_bytes()).hexdigest())
            self.assertEqual(apply.call_count, 2)
        self.assertEqual((self.dest / 'lib/om_demo.py').read_text(), 'A = 2\n')
        self.net.assert_not_called()

    def test_refuses_unbound_cut_after_manifest_verification(self):
        tree, record = self.prepare('0.6.630')
        source = tree.parent / 'source.json'
        owned = om_kit._owned
        with patch.object(om_release, 'apply') as apply:
            for case in ('missing', 'commit', 'tree', 'path', 'owner', 'folder', 'version'):
                with self.subTest(case=case), contextlib.ExitStack() as stack:
                    wrong = dict(record)
                    if case == 'commit':
                        wrong['commit'] = 'd' * 40
                    elif case == 'tree':
                        wrong['source_tree'] = 'e' * 40
                    elif case == 'path':
                        wrong['path'] = str(self.tmp / 'another-tree')
                    elif case in ('owner', 'folder'):
                        untrusted = source if case == 'owner' else tree.parent
                        stack.enter_context(patch.object(om_kit, '_owned',
                                                       side_effect=lambda p, d: p != untrusted and owned(p, d)))
                    elif case == 'version':
                        (tree / 'VERSION').write_text('0.6.631\n')
                        (tree / 'SHA256SUMS').write_text(manifest(tree))
                    if case == 'missing':
                        source.unlink()
                    else:
                        om_kit._save(tree.parent, wrong)
                    with self.assertRaisesRegex(ValueError, 'matching root-owned source.json'):
                        self.apply(tree)
                    if case == 'commit':
                        self.assertEqual(json.loads(source.read_text())['state'], 'verified')
            (tree / 'kit/bin/omctl').write_text('changed')
            with self.assertRaisesRegex(ValueError, 'failed release verification'):
                self.apply(tree)
            apply.assert_not_called()
        self.net.assert_not_called()

    def test_real_order_stops_on_broken_settings_and_reaches_manifest_on_valid_settings(self):
        import copy
        import om_settings as s
        tree, _ = self.prepare('0.6.630')
        (tree / 'kit/bin/omctl').write_text('changed')
        bad = self.tmp / 'bad-settings.toml'
        bad.write_text('[broken\n', encoding='utf-8')
        bad.chmod(0o644)
        real_fstat = os.fstat

        def root_fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((*st[:4], 0, *st[5:]))

        # Restore real settings_preflight by calling om_settings directly through a fresh reference.
        real_preflight = lambda path=None: (
            s.check_not_invented(s.load(s.SETTINGS_PATH if path is None else path,
                                        allow_missing=False, owner_uid=0, check_mode=True, check_machine=True))
        )
        with patch.object(inst, 'settings_preflight', side_effect=real_preflight), \
                patch.object(s, 'SETTINGS_PATH', bad), \
                patch.object(s.os, 'fstat', side_effect=root_fstat), \
                patch.object(om_release, 'apply') as apply:
            with self.assertRaisesRegex(s.SettingsError, 'invalid TOML'):
                self.apply(tree)
            apply.assert_not_called()
        good_data = copy.deepcopy(s.fallback_values())
        good_data.update(machine_name='anvil', domain='ops.test', web_address='dev.ops.test',
                         dev_lan='10.20.30.40', esxi_lan='', public_ipv4='', workstations=['desk-a'])
        good_data['preview']['address'] = 'previews.ops.test'
        good_data['gateway'].update(enabled=True, host='edge-a', lan='10.20.30.41')
        good_data['tailscale']['login'] = ''
        good_data['secrets']['main_project'] = 'vault-main'
        good_data['accounts']['doctl_context'] = 'ops'
        good_home = self.tmp / 'owner-home'
        good_home.mkdir()
        good_home_st = os.lstat(good_home)
        owner_st = os.stat_result((*good_home_st[:4], os.getuid() or 1001, *good_home_st[5:]))
        good_machine = {
            'user_info': lambda _: (owner_st.st_uid, good_data['home']),
            'home_stat': lambda _: owner_st,
            'is_dir': lambda _: True,
            'is_block': lambda _: True,
            'active_swaps': lambda: [],
            'catalog_domains': lambda: frozenset(s.vault_domains(good_data)),
        }
        good = self.tmp / 'good-settings.toml'
        lines = []
        for k, v in good_data.items():
            if not isinstance(v, dict):
                lines.append(f'{k} = {json.dumps(v)}')
        for sec, tbl in good_data.items():
            if isinstance(tbl, dict):
                lines.append(f'\n[{sec}]')
                for k, v in tbl.items():
                    lines.append(f'{k} = {json.dumps(v)}')
        good.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        good.chmod(0o644)
        with patch.object(inst, 'settings_preflight', side_effect=real_preflight), \
                patch.object(s, 'SETTINGS_PATH', good), \
                patch.object(s.os, 'fstat', side_effect=root_fstat), \
                patch.object(s, '_default_machine', return_value=good_machine), \
                patch.object(om_release, 'apply') as apply:
            with self.assertRaisesRegex(ValueError, 'failed release verification'):
                self.apply(tree)
            apply.assert_not_called()
        self.net.assert_not_called()


class CheckoutDowngradeGuardTests(ProtectedCase):
    """An older checkout is refused unless named by --commit or resuming an interrupted transaction (#110)."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(inst, 'settings_preflight'))
        self.enterContext(patch('om_core.require_host'))
        self.dest = self.tmp / 'installed'
        self.dest.mkdir()
        self.enterContext(patch.multiple(om_kit, INSTALLED=self.dest, INSTALLED_OWNER=os.getuid()))
        self.enterContext(patch('om_core.as_owner', side_effect=lambda argv: argv))
        self.enterContext(patch.object(cli, 'detect_role', return_value='dev'))
        self.enterContext(patch('om_hold.assert_no_hold'))
        self.enterContext(patch.object(inst, 'settings_preflight'))
        self.enterContext(patch('om_core.require_host'))
        self.enterContext(patch.object(inst, 'verified_source', return_value=True))
        self.enterContext(patch.object(om_release.Transaction, 'load', return_value=None))

    def _set_installed(self, version):
        (self.dest / 'release.json').write_text(json.dumps({
            'schema_version': 1, 'version': version, 'source_commit': 'a' * 40,
        }))

    def _set_checkout_version(self, version):
        (self.checkout / 'VERSION').write_text(version + '\n')
        return self.commit('VERSION', version + '\n', f'Set VERSION {version}')

    def _run_apply(self, *extra):
        return om_kit.update_main(['apply', '--no-pull', *extra], here=self.checkout / 'kit')

    def test_older_checkout_refused_without_commit_and_names_offline_command(self):
        self._set_installed('0.6.632')
        old_commit = self._set_checkout_version('0.6.631')
        with patch.object(om_release, 'apply', return_value=0) as apply:
            with self.assertRaises(ValueError) as err:
                self._run_apply()
            apply.assert_not_called()
        msg = str(err.exception)
        self.assertIn('Refusing to install older release 0.6.631 over installed 0.6.632', msg)
        self.assertIn(f'sudo {self.checkout / "kit/bin/omctl"} host update apply --no-pull --commit {old_commit}', msg)
        self.assertNotIn('--tag', msg)

    def test_older_checkout_goes_on_with_matching_commit_and_refuses_wrong_commit(self):
        self._set_installed('0.6.632')
        old_commit = self._set_checkout_version('0.6.631')
        buf = io.StringIO()
        with patch.object(om_release, 'apply', return_value=0) as apply, patch('sys.stdout', buf):
            self.assertEqual(self._run_apply('--commit', old_commit), 0)
            apply.assert_called_once()
        self.assertIn(f'Going back from 0.6.632 to older release 0.6.631 ({old_commit[:12]}) as requested.', buf.getvalue())

        wrong_commit = 'f' * 40
        with patch.object(om_release, 'apply', return_value=0) as apply:
            with self.assertRaises(ValueError) as err:
                self._run_apply('--commit', wrong_commit)
            apply.assert_not_called()
        self.assertIn(old_commit, str(err.exception))
        self.assertIn(wrong_commit, str(err.exception))

    def test_resuming_interrupted_transaction_is_never_refused_in_either_direction(self):
        self._set_installed('0.6.632')
        self._set_checkout_version('0.6.631')
        for status in ('failed', 'running'):
            tx = om_release.Transaction('tx-110', 'dev', '2026-12-27T00:00:00+00:00',
                                        status=status, from_version='0.6.632', to_version='0.6.631')
            with self.subTest(status=status), \
                    patch.object(om_release.Transaction, 'load', return_value=tx), \
                    patch.object(om_release, 'apply', return_value=0) as apply:
                self.assertEqual(self._run_apply(), 0)
                apply.assert_called_once()

    def test_newer_and_uncomparable_versions_behave_fail_closed(self):
        self._set_installed('0.6.631')
        self._set_checkout_version('0.6.632')
        buf = io.StringIO()
        with patch.object(om_release, 'apply', return_value=0) as apply, patch('sys.stdout', buf):
            self.assertEqual(self._run_apply(), 0)
            apply.assert_called_once()
        self.assertNotIn('Going back', buf.getvalue())

        # Uncomparable version: never guess; require matching --commit.
        self._set_installed('0.6.632')
        weird_commit = self._set_checkout_version('custom-snapshot')
        with patch.object(om_release, 'apply', return_value=0) as apply:
            with self.assertRaises(ValueError) as err:
                self._run_apply()
            apply.assert_not_called()
        self.assertIn('Cannot compare', str(err.exception))
        self.assertIn(f'--no-pull --commit {weird_commit}', str(err.exception))
        with patch.object(om_release, 'apply', return_value=0) as apply, patch('sys.stdout', io.StringIO()):
            self.assertEqual(self._run_apply('--commit', weird_commit), 0)
            apply.assert_called_once()

    def test_broken_installed_release_record_refuses_without_commit_and_accepts_named_command(self):
        (self.dest / 'release.json').write_text('{not valid json\n')
        good_commit = self._set_checkout_version('0.6.632')
        with patch.object(om_release, 'apply', return_value=0) as apply:
            with self.assertRaises(ValueError) as err:
                self._run_apply()
            apply.assert_not_called()
        msg = str(err.exception)
        self.assertIn('Cannot compare installed version (malformed)', msg)
        self.assertIn(f'sudo {self.checkout / "kit/bin/omctl"} host update apply --no-pull --commit {good_commit}', msg)
        buf = io.StringIO()
        with patch.object(om_release, 'apply', return_value=0) as apply, patch('sys.stdout', buf):
            self.assertEqual(self._run_apply('--commit', good_commit), 0)
            apply.assert_called_once()
        self.assertIn('installed malformed, source 0.6.632', buf.getvalue())

    def test_install_sh_hint_names_verified_release_commit_flag(self):
        reply = subprocess.run(['bash', str(ROOT / 'install.sh')], capture_output=True, text=True)
        self.assertEqual(reply.returncode, 2)
        self.assertIn('sudo omctl host update apply --commit FULL_COMMIT', reply.stdout)


class ArchivePolicyTests(unittest.TestCase):
    def test_all_entries_and_limits_are_checked_before_any_output(self):
        for name, kind in (('root', tarfile.DIRTYPE), ('root/../outside', tarfile.REGTYPE),
                           ('/root/path', tarfile.REGTYPE), ('root/f', tarfile.REGTYPE),
                           ('root/hard', tarfile.LNKTYPE), ('root/node', tarfile.CHRTYPE),
                           ('root/CLAUDE.md', tarfile.SYMTYPE), ('root/.git', tarfile.DIRTYPE),
                           ('root/extra', tarfile.REGTYPE), ('root/big', tarfile.REGTYPE)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                archive = pathlib.Path(folder) / 'release.tar.gz'
                target = pathlib.Path(folder) / 'tree'
                with tarfile.open(archive, 'w:gz') as tar:
                    for path, typ in [('root', tarfile.DIRTYPE), ('root/f', tarfile.REGTYPE), (name, kind)]:
                        entry = tarfile.TarInfo(path)
                        entry.type = typ
                        if entry.issym() or entry.islnk():
                            entry.linkname = 'f'
                        data = b'big' if path == 'root/big' else b''
                        entry.size = len(data)
                        tar.addfile(entry, io.BytesIO(data))
                with patch.object(pt, 'MAX_FILES', 2 if name == 'root/extra' else 100), \
                        patch.object(pt, 'MAX_OBJECT', 2), self.assertRaises(pt.Unverified):
                    pt.unpack_archive(archive, target, 'root')
                self.assertFalse(target.exists())

    def test_archive_identity_accepts_only_optional_boolean_true_urgent_key(self):
        base = {'schema_version': 1, 'version': '0.6.634', 'commit': 'a' * 40, 'tree': 'b' * 40}
        with tempfile.TemporaryDirectory() as folder:
            tree = pathlib.Path(folder)
            (tree / 'VERSION').write_text('0.6.634\n')

            (tree / 'RELEASE.json').write_text(json.dumps(base))
            self.assertEqual(om_kit._archive_identity(tree), base)

            urgent = {**base, 'urgent': True}
            (tree / 'RELEASE.json').write_text(json.dumps(urgent))
            self.assertEqual(om_kit._archive_identity(tree), urgent)

            for bad in (
                {**base, 'urgent': False},
                {**base, 'urgent': 1},
                {**base, 'urgent': 'true'},
                {**base, 'urgent': None},
                {**base, 'other': True},
                {**base, 'urgent': True, 'other': 1},
            ):
                with self.subTest(bad=bad):
                    (tree / 'RELEASE.json').write_text(json.dumps(bad))
                    with self.assertRaisesRegex(ValueError, 'Invalid Cut archive identity'):
                        om_kit._archive_identity(tree)


if __name__ == '__main__':
    unittest.main()
