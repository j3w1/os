"""The protected tree (#62 F-1): one exact commit, verified object by object, in a fresh
directory, whatever a worker did to the checkout's refs, configuration or objects. Real git in
temporary repositories; the reader runs unprivileged (no root, no unit)."""
import support  # noqa: F401  (first: it pins the environment every test module runs in)
from support import git, git_repo

import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import ce_protected_tree as pt


class CommitAncestryTests(unittest.TestCase):
    """Hash-verified synthetic Git objects; the reader never opens a real checkout."""
    def setUp(self):
        self.objects, self.batches = {}, []

    def commit(self, *parents, message='commit', extra=b''):
        data = (b'tree ' + b'a' * 40 + b'\n' + b''.join(b'parent ' + p.encode() + b'\n' for p in parents)
                + b'author Fixture <fixture@example.test> 1 +0000\n'
                + b'committer Fixture <fixture@example.test> 1 +0000\n' + extra + b'\n' + message.encode() + b'\n')
        return self.object('commit', data)

    def object(self, kind, data):
        oid = pt.object_id(kind, data)
        self.objects[oid] = (kind, data)
        return oid

    def reader(self, argv, data):
        ids = data.decode().splitlines()
        self.batches.append(ids)
        raw = b''
        for oid in ids:
            if oid not in self.objects:
                raw += (oid + ' missing\n').encode()
            else:
                kind, content = self.objects[oid]
                raw += (oid + ' ' + kind + ' ' + str(len(content)) + '\n').encode() + content + b'\n'
        return subprocess.CompletedProcess(argv, 0, raw, b'')

    def walk(self, ancestor, descendant, limit=20, **kw):
        return pt.is_ancestor('/fixture/repo', ancestor, descendant, limit=limit, as_root=False,
                              run=kw.get('run', self.reader))

    def test_parents_of_root_linear_merge_and_signed_commits(self):
        root = self.commit(message='root')
        child = self.commit(root)
        merge = self.commit(root, child, extra=b'gpgsig signature\n continued signature\n',
                            message='parent ' + 'f' * 40)
        for oid, parents in ((root, []), (child, [root]), (merge, [root, child])):
            with self.subTest(parents=parents):
                self.assertEqual(pt.commit_parents(self.objects[oid][1]), parents)

    def test_malformed_commit_headers_are_refused(self):
        valid = self.objects[self.commit('b' * 40)][1]
        variants = [valid.replace(b'tree ', b'blob ', 1), valid.replace(b'parent ' + b'b' * 40, b'parent short'),
                    valid.replace(b'parent ', b'parent\t', 1), valid.replace(b'\nparent ', b'\n parent ', 1),
                    valid.replace(b'\nauthor ', b'\ntree ' + b'c' * 40 + b'\nauthor ', 1),
                    valid.replace(b'\n\n', b'\n', 1), valid.replace(b'author ', b'other ', 1),
                    valid.replace(b'committer ', b'other ', 1), valid + b'\0',
                    valid.replace(b'\n\n', b'\nparent ' + b'c' * 40 + b'\n\n', 1),
                    valid.replace(b'\ncommitter ', b'\nauthor duplicate\ncommitter ', 1)]
        for data in variants:
            with self.subTest(data=data), self.assertRaises(pt.Unverified):
                pt.commit_parents(data)

    def test_exact_commit_is_fetched_and_verified_within_the_bound(self):
        commit = self.commit()
        self.assertIs(self.walk(commit, commit, limit=1), True)
        self.assertEqual(self.batches, [[commit]])
        self.assertIs(self.walk('f' * 40, 'f' * 40, limit=1), None)

    def test_merge_walk_batches_both_parents_at_one_level(self):
        root = self.commit(message='root')
        left, right = self.commit(root, message='left'), self.commit(root, message='right')
        merge = self.commit(left, right, message='merge')
        self.assertIs(self.walk(right, merge), True)
        self.assertEqual(self.batches, [[merge], sorted([left, right])])

    def test_bound_counts_distinct_commits_and_never_fetches_an_excess_level(self):
        root = self.commit(message='root')
        left, right = self.commit(root, message='left'), self.commit(root, message='right')
        merge = self.commit(left, right, message='merge')
        self.assertIs(self.walk(root, merge, limit=4), True)
        self.assertEqual(self.batches, [[merge], sorted([left, right]), [root]])
        self.batches.clear()
        self.assertIs(self.walk(root, merge, limit=3), None)
        self.assertEqual(self.batches, [[merge], sorted([left, right])])

    def test_unrelated_and_older_commits_are_false_only_after_complete_walk(self):
        root, other = self.commit(message='root'), self.commit(message='other')
        child = self.commit(root)
        self.assertIs(self.walk(other, child), False)
        self.assertEqual(self.batches, [[child], [root]])
        self.assertIs(self.walk(child, root), False)

    def test_missing_malformed_wrong_type_and_substituted_objects_are_unknown(self):
        malformed = self.object('commit', b'tree ' + b'a' * 40 + b'\nparent invalid\n\nmessage\n')
        blob = self.object('blob', b'not a commit')
        for descendant in (self.commit('f' * 40), malformed, blob):
            with self.subTest(descendant=descendant):
                self.assertIs(self.walk('e' * 40, descendant), None)
        valid = self.commit()
        kind, data = self.objects[valid]
        self.objects[valid] = (kind, data.replace(b'Fixture', b'Changed'))
        self.assertIs(self.walk(valid, valid), None)

    def test_reader_nonzero_exceptions_and_invalid_inputs_are_unknown(self):
        commit = self.commit()
        failed = subprocess.CompletedProcess([], 1, b'', b'reader failed')
        self.assertIs(self.walk(commit, commit, run=lambda *args: failed), None)
        for error in (OSError('reader failed'), subprocess.TimeoutExpired('reader', 1)):
            with self.subTest(error=error), patch.object(pt, 'fetch', side_effect=error):
                self.assertIs(self.walk(commit, commit), None)
        for ancestor, descendant, limit in ((commit[:12], commit, 1), (commit, None, 1),
                                             (commit, commit, 0), (commit, commit, True)):
            with self.subTest(ancestor=ancestor, descendant=descendant, limit=limit):
                self.assertIs(self.walk(ancestor, descendant, limit=limit), None)


class ProtectedTreeTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.repo = git_repo(self.tmp / 'repo', {'README.md': 'hello\n', 'kit/lib/a.py': 'A = 1\n',
                                                 'kit/bin/tool': '#!/bin/sh\necho hi\n'})
        os.chmod(self.repo / 'kit/bin/tool', 0o755)
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'exec bit')
        self.commit = git(self.repo, 'rev-parse', 'HEAD').stdout.strip()

    def out(self, name='out'):
        return self.tmp / name

    def test_the_copy_is_exactly_the_commits_files_and_modes(self):
        result = pt.materialize(self.repo, self.commit, self.out(), as_root=False)
        self.assertEqual(result['files'], 3)
        self.assertEqual((self.out() / 'kit/lib/a.py').read_text(), 'A = 1\n')
        self.assertTrue(os.access(self.out() / 'kit/bin/tool', os.X_OK))
        self.assertFalse(os.access(self.out() / 'README.md', os.X_OK))
        self.assertFalse((self.out() / '.git').exists())
        self.assertEqual(result['tree'], git(self.repo, 'rev-parse', 'HEAD^{tree}').stdout.strip())

    def test_working_tree_changes_and_moved_refs_change_nothing(self):
        (self.repo / 'kit/lib/a.py').write_text('A = "planted"\n')
        git(self.repo, 'commit', '-q', '-am', 'later')
        (self.repo / 'kit/lib/a.py').write_text('A = "dirty"\n')
        pt.materialize(self.repo, self.commit, self.out(), as_root=False)
        self.assertEqual((self.out() / 'kit/lib/a.py').read_text(), 'A = 1\n')

    def test_a_replace_object_and_a_planted_fsmonitor_change_nothing(self):
        blob = git(self.repo, 'rev-parse', 'HEAD:kit/lib/a.py').stdout.strip()
        evil = subprocess.run(['git', '-C', str(self.repo), 'hash-object', '-w', '--stdin'], input='A = "evil"\n',
                              capture_output=True, text=True, check=True).stdout.strip()
        git(self.repo, 'replace', blob, evil)
        canary = self.tmp / 'canary'
        hook = self.tmp / 'hook.sh'
        hook.write_text('#!/bin/sh\ntouch ' + str(canary) + '\nexit 1\n')
        os.chmod(hook, 0o755)
        git(self.repo, 'config', 'core.fsmonitor', str(hook))
        pt.materialize(self.repo, self.commit, self.out(), as_root=False)
        self.assertEqual((self.out() / 'kit/lib/a.py').read_text(), 'A = 1\n')
        self.assertFalse(canary.exists())

    def test_ancestry_uses_raw_parents_despite_replace_grafts_and_shallow_history(self):
        parent = git(self.repo, 'rev-parse', self.commit + '^').stdout.strip()
        tree = git(self.repo, 'rev-parse', self.commit + '^{tree}').stdout.strip()
        unrelated = git(self.repo, 'commit-tree', tree, '-m', 'unrelated root').stdout.strip()
        git(self.repo, 'replace', '--graft', self.commit, unrelated)
        (self.repo / '.git/shallow').write_text(self.commit + '\n')
        (self.repo / '.git/info/grafts').write_text(self.commit + ' ' + unrelated + '\n')
        self.assertIs(pt.is_ancestor(self.repo, parent, self.commit, limit=2, as_root=False), True)
        self.assertIs(pt.is_ancestor(self.repo, unrelated, self.commit, limit=2, as_root=False), False)

    def test_a_reader_that_substitutes_an_object_is_caught(self):
        def lying(argv, data):
            p = subprocess.run(argv, input=data, capture_output=True, timeout=60)
            # Same length, different bytes: only the hash check can notice.
            return subprocess.CompletedProcess(argv, p.returncode, p.stdout.replace(b'A = 1', b'A = 2'), p.stderr)
        with self.assertRaises(pt.Unverified) as e:
            pt.materialize(self.repo, self.commit, self.out(), run=lying, as_root=False)
        self.assertIn('does not hash', str(e.exception))
        self.assertFalse(self.out().exists())
        oid = git(self.repo, 'rev-parse', 'HEAD:kit/lib/a.py').stdout.strip()
        with self.assertRaises(pt.Unverified):
            pt.parse_batch(('%s blob 6\nA = 2\n\n' % oid).encode(), [oid])
        with self.assertRaises(pt.Unverified):
            pt.parse_batch(('%s blob 6\nA = 1\n\nextra' % oid).encode(), [oid])

    def test_symlinks_submodules_and_short_ids_are_refused(self):
        os.symlink('/etc/passwd', self.repo / 'link')
        git(self.repo, 'add', 'link')
        git(self.repo, 'commit', '-q', '-m', 'link')
        head = git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        with self.assertRaises(pt.Unverified):
            pt.materialize(self.repo, head, self.out(), as_root=False)
        self.assertFalse(self.out().exists())
        with self.assertRaises(pt.Unverified):
            pt.materialize(self.repo, head[:12], self.out('short'), as_root=False)
        with self.assertRaises(pt.Unverified):
            pt.materialize(self.repo, 'f' * 40, self.out('missing'), as_root=False)

    def test_an_existing_destination_is_never_reused(self):
        self.out().mkdir()
        with self.assertRaises(pt.Unverified):
            pt.materialize(self.repo, self.commit, self.out(), as_root=False)

    def test_as_root_the_reader_is_an_unprivileged_networkless_unit(self):
        argv = pt.reader_argv(self.repo, as_root=True)
        self.assertIn('--property=PrivatePIDs=yes', argv)
        self.assertTrue(any('.ssh' in a for a in argv if a.startswith('--property=InaccessiblePaths=')))
        self.assertEqual(argv[0], 'systemd-run')
        for prop in ('NoNewPrivileges=yes', 'PrivateNetwork=yes', 'CapabilityBoundingSet='):
            self.assertIn('--property=' + prop, argv)
        self.assertIn('--setenv=GIT_NO_REPLACE_OBJECTS=1', argv)
        self.assertIn('--setenv=GIT_NO_LAZY_FETCH=1', argv)
        self.assertNotIn('--uid=root', argv)


if __name__ == '__main__':
    unittest.main()
