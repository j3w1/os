"""Worktree refusals.

`om_worktree` decides whether a directory containing someone's unpushed work gets
deleted. A dirty tree, a tree whose state cannot be read, a symlinked worktree and
a symlinked canonical root are all refused, and there is no force option.

The lifecycle safety cases are mocked so no worktree is added or removed. A small
separate class creates a disposable real repository for Git's branch-name behavior.
"""
import contextlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)


import om_core as c
import om_worktree
from om_orca_names import validate_parent


class WorktreeSafetyTests(unittest.TestCase):
    """Each test runs main() against a temporary HOME with a registered 'demo'."""

    def setUp(self, *, mock_parent=True):
        self.mod = om_worktree
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.root = self.home / 'dev/demo'
        self.wt = self.home / 'worktrees/demo'
        self.root.mkdir(parents=True)
        self.wt.mkdir(parents=True)
        self.commands = []
        self.enforce = lambda capability, **kw: None
        self.context = lambda: 'owner shell'   # an ordinary SSH owner shell unless a test says otherwise
        self.lead = str(self.wt / 'lead')
        if mock_parent:
            for p in (patch.object(om_worktree, 'project_lead', return_value=self.lead),
                      patch('om_orca_names.validate_parent', return_value='id:wt-lead')):
                p.start()
                self.addCleanup(p.stop)

    def run_main(self, argv, status=('', 0)):
        """Drive main(argv) with git mocked out. Returns (exit_code_or_exc, printed)."""
        m = self.mod
        rc, out = status[1], status[0]

        def fake_run(cmd, **kw):
            self.commands.append(list(cmd))
            class P: returncode = 0
            return P()

        def fake_capture(cmd, *a, **kw):
            self.commands.append(list(cmd))
            if 'check-ref-format' in cmd:
                return 0, cmd[-1]
            return rc, out

        printed = []
        import om_orca_names
        from unittest.mock import Mock
        # Every add names its worktree in Orca (#654); keep Orca faked unless the test already patched it.
        names = (contextlib.nullcontext() if isinstance(om_orca_names.created, Mock)
                 else patch('om_orca_names.created', return_value={'ok': True}))
        with contextlib.redirect_stderr(io.StringIO()), names, \
             patch.object(m, 'require_host'), \
             patch('os.geteuid', return_value=1000), \
             patch('pwd.getpwuid', return_value=type('U', (), {'pw_name': c.OWNER})()), \
             patch.object(m, 'HOME', self.home), \
             patch.object(m, 'config', return_value={'repos': ['demo']}), \
             patch.object(m, 'run', fake_run), \
             patch.object(m, 'capture', fake_capture), \
             patch.object(m, 'assert_not_role'), \
             patch.object(m, 'assert_not_in_use'), \
             patch.object(m, 'caller_context', side_effect=lambda *a, **k: self.context()), \
             patch('om_project_contract.enforce', self.enforce), \
             patch('builtins.print', lambda *a, **k: printed.append(' '.join(str(x) for x in a))):
            try:
                return m.main(argv), '\n'.join(printed)
            except (Exception, SystemExit) as e:   # argparse refuses by exiting, not raising
                return e, '\n'.join(printed)

    def git_commands(self):
        return [c for c in self.commands if 'worktree' in c]

    # ---------- removal refusals: the data-loss surface ----------

    def test_dirty_worktree_is_refused(self):
        (self.wt / 'task').mkdir()
        result, _ = self.run_main(['remove', 'demo', 'task', 'apply'], status=(' M file.py', 0))
        self.assertIsInstance(result, ValueError)
        self.assertIn('No force-delete option', str(result))
        self.assertEqual(self.git_commands(), [], 'a dirty worktree must reach no git command')

    def test_uninspectable_worktree_is_refused_like_a_dirty_one(self):
        """A non-zero `git status` means nobody knows what is in there. Treating an
        unanswered question as 'clean' is how uncommitted work disappears."""
        (self.wt / 'task').mkdir()
        result, _ = self.run_main(['remove', 'demo', 'task', 'apply'], status=('fatal: not a git repository', 128))
        self.assertIsInstance(result, ValueError)
        self.assertIn('Dirty/uninspectable', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_removing_an_absent_worktree_deletes_nothing(self):
        result, printed = self.run_main(['remove', 'demo', 'task', 'apply'])
        self.assertEqual(result, 0)
        self.assertIn('already absent', printed)
        self.assertEqual(self.git_commands(), [])

    def test_remove_without_apply_only_plans(self):
        (self.wt / 'task').mkdir()
        result, printed = self.run_main(['remove', 'demo', 'task'])
        self.assertEqual(result, 0)
        self.assertIn('PLAN:', printed)
        self.assertIn('apply at the end', printed)
        self.assertEqual(self.git_commands(), [], 'a plan must not execute git')

    def test_worktree_symlink_is_refused(self):
        (self.wt / 'task').symlink_to(self.home)
        result, _ = self.run_main(['remove', 'demo', 'task', 'apply'])
        self.assertIsInstance(result, ValueError)
        self.assertIn('symlink', str(result))
        self.assertEqual(self.git_commands(), [])

    # ---------- creation refusals ----------

    def test_add_never_overwrites_an_existing_path(self):
        (self.wt / 'task').mkdir()
        result, _ = self.run_main(['add', 'demo', 'task', 'main', 'apply'])
        self.assertIsInstance(result, ValueError)
        self.assertIn('never overwrite', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_task_remains_a_flat_directory_slug(self):
        for task in ('nested/task', '../task', 'Task_Name'):
            with self.subTest(task=task):
                self.commands.clear()
                result, _ = self.run_main(['add', 'demo', task, 'main', 'apply'])
                self.assertIsInstance(result, ValueError)
                self.assertIn('Invalid name', str(result))
                self.assertEqual(self.commands, [])

    def test_option_like_base_ref_is_rejected_by_the_parser(self):
        """`git rev-parse` would read a leading-dash argument as a flag. argparse
        refuses it first; the run must still end with nothing executed."""
        for base in ('--upload-pack=evil', '-x'):
            with self.subTest(base=base):
                self.commands.clear()
                result, _ = self.run_main(['add', 'demo', 'task', base, 'apply'])
                self.assertIsInstance(result, SystemExit)
                self.assertEqual(result.code, 2)
                self.assertEqual(self.commands, [])

    def test_option_like_base_ref_past_the_parser_hits_the_guard(self):
        """`--` makes argparse hand a leading-dash value through as a positional, so
        the explicit check in om-worktree is the thing that actually stops it."""
        for base in ('--upload-pack=evil', '-x'):
            with self.subTest(base=base):
                self.commands.clear()
                result, _ = self.run_main(['add', 'demo', 'task', '--', base])
                self.assertIsInstance(result, ValueError)
                self.assertIn('Unsafe base ref', str(result))
                self.assertEqual(self.commands, [])

    def test_newline_in_base_ref_is_refused(self):
        result, _ = self.run_main(['add', 'demo', 'task', 'main\nrm -rf /', 'apply'])
        self.assertIsInstance(result, ValueError)
        self.assertIn('Unsafe base ref', str(result))
        self.assertEqual(self.commands, [])

    def test_add_without_apply_only_plans(self):
        result, printed = self.run_main(['add', 'demo', 'task', 'main'])
        self.assertEqual(result, 0)
        self.assertIn('PLAN:', printed)
        self.assertEqual(self.git_commands(), [], 'a plan must not execute git')

    def test_issue_worktree_add_refuses_a_declared_path_in_another_task(self):
        from om_work_overlap import TaskPaths

        issue = {'number': 12, 'state': 'OPEN', 'body': 'Touches: kit/lib/module.py'}
        tasks = [TaskPaths('other-9', 9, frozenset({'kit/lib/module.py'}))]
        with (patch('om_work_overlap.PROJECT', 'demo'),
              patch('om_priority.read_issue', return_value=issue),
              patch('om_start_ready._list_open_github_issues', return_value=[issue]),
              patch('om_work_overlap.open_task_paths', return_value=tasks)):
            result, _ = self.run_main(['add', 'demo', 'issue-12', 'apply'])
        self.assertIsInstance(result, om_worktree.Refused)
        self.assertIn("overlaps #9 (other-9) on 'kit/lib/module.py'", str(result))
        self.assertEqual(self.git_commands(), [])

    def test_overlap_inventory_prefers_the_diff_and_uses_declarations_before_commits(self):
        from om_work_overlap import open_task_paths

        base, head = 'a' * 40, 'b' * 40
        git = unittest.mock.Mock(side_effect=[base + '\n',
            f'worktree {self.wt}/issue-9\0HEAD {head}\0branch refs/heads/agent/issue-9\0\0'
            f'worktree {self.wt}/issue-12\0HEAD {base}\0branch refs/heads/agent/issue-12\0\0',
            'kit/lib/committed.py\0',
        ])
        rows = open_task_paths(self.root, self.wt, git=git, issue_bodies={
            9: 'Touches: kit/lib/declaration.py', 12: 'Touches: kit/lib/declared.py',
        })
        self.assertEqual({row.issue: row.paths for row in rows}, {
            9: {'kit/lib/committed.py'}, 12: {'kit/lib/declared.py'},
        })

    def test_add_applies_the_exact_planned_command(self):
        result, printed = self.run_main(['add', 'demo', 'task', 'main', 'apply'])
        self.assertEqual(result, 0)
        self.assertEqual(self.git_commands(), [[
            'git', '-C', str(self.root), 'worktree', 'add', '-b', 'om/task',
            str(self.wt / 'task'), 'main']])
        self.assertIn('PLAN:', printed)

    def test_explicit_branch_changes_only_the_branch(self):
        result, printed = self.run_main([
            'add', 'demo', 'task', 'main', '--branch', 'feature/shared-name', 'apply'])
        self.assertEqual(result, 0)
        self.assertEqual(self.git_commands(), [[
            'git', '-C', str(self.root), 'worktree', 'add', '-b', 'feature/shared-name',
            str(self.wt / 'task'), 'main']])
        self.assertIn(str(self.wt / 'task'), printed)

    def test_branch_prefix_plan_shows_derived_branch_and_destination_without_creating(self):
        result, printed = self.run_main(['add', 'demo', 'task', '--branch-prefix', 'orca'])
        self.assertEqual(result, 0)
        self.assertIn('worktree add -b orca/task ' + str(self.wt / 'task'), printed)
        self.assertIn('apply at the end', printed)
        self.assertEqual(self.git_commands(), [])

    def test_branch_prefix_apply_uses_the_exact_planned_command(self):
        result, printed = self.run_main(['add', 'demo', 'task', 'main', '--branch-prefix', 'orca', 'apply'])
        self.assertEqual(result, 0)
        self.assertEqual(self.git_commands(), [[
            'git', '-C', str(self.root), 'worktree', 'add', '-b', 'orca/task',
            str(self.wt / 'task'), 'main']])
        self.assertIn('Created', printed)
        self.assertIn('orca/task', printed)

    def test_successful_git_creation_with_failed_metadata_has_a_distinct_receipt(self):
        with patch('om_orca_names.created', side_effect=ValueError('Native metadata unavailable.')):
            result, printed = self.run_main(['add', 'demo', 'task', '--display-name', 'Fixture task', 'apply'])
        self.assertEqual(result, self.mod.CREATED_METADATA_PENDING)
        self.assertIn('Worktree created; Orca metadata needs attention', printed)
        self.assertIn('orca worktree show --environment local --worktree path:', printed)
        self.assertEqual(len(self.git_commands()), 1)
        self.assertEqual(self.git_commands()[0][3:5], ['worktree', 'add'])

    def test_malformed_envelope_from_metadata_created_returns_rc4_without_redoing_git(self):
        with patch('om_orca_names.created', side_effect=KeyError('result')):
            result, printed = self.run_main(['add', 'demo', 'task', '--display-name', 'Fixture task', 'apply'])
        self.assertEqual(result, self.mod.CREATED_METADATA_PENDING)
        self.assertIn('Worktree created; Orca metadata needs attention', printed)
        self.assertIn('orca worktree show --environment local --worktree path:', printed)
        self.assertEqual(len(self.git_commands()), 1)
        self.assertEqual(self.git_commands()[0][3:5], ['worktree', 'add'])

    def test_delayed_selector_not_found_timeout_retains_checkout_and_returns_rc4(self):
        import om_orca_names as names
        timeout_err = names.MetadataError(
            'Orca did not register /wt within 120s (selector_not_found). Inspect with `orca worktree show --worktree path:/wt --json`.',
            'selector_not_found',
        )
        with patch('om_orca_names.created', side_effect=timeout_err):
            result, printed = self.run_main(['add', 'demo', 'task', '--display-name', 'Analyst · Topic', 'apply'])
        self.assertEqual(result, self.mod.CREATED_METADATA_PENDING)
        self.assertIn('selector_not_found', printed)
        self.assertIn('orca worktree show', printed)
        # No destructive git worktree remove or redo of git worktree add.
        self.assertEqual(len(self.git_commands()), 1)
        self.assertEqual(self.git_commands()[0][3:5], ['worktree', 'add'])

    def test_hierarchical_prefix_keeps_task_as_one_flat_directory(self):
        result, printed = self.run_main(['add', 'demo', 'task', '--branch-prefix', 'feature/team'])
        self.assertEqual(result, 0)
        self.assertIn('worktree add -b feature/team/task ' + str(self.wt / 'task'), printed)

    def test_branch_and_prefix_are_mutually_exclusive(self):
        result, _ = self.run_main(['add', 'demo', 'task', '--branch', 'literal',
                                   '--branch-prefix', 'orca', 'apply'])
        self.assertIsInstance(result, SystemExit)
        self.assertEqual(result.code, 2)
        self.assertEqual(self.commands, [])

    def test_invalid_prefixes_never_create_a_worktree(self):
        for prefix in ('', 'orca/', 'team//feature', '-bad', 'bad\nname'):
            with self.subTest(prefix=prefix):
                self.commands.clear()
                result, _ = self.run_main(['add', 'demo', 'task',
                                           '--branch-prefix=' + prefix, 'apply'])
                self.assertIsInstance(result, ValueError)
                self.assertEqual(self.git_commands(), [])

    def test_unsafe_explicit_branch_never_reaches_git(self):
        line_boundaries = ('\n', '\r', '\v', '\f', '\x1c', '\x1d', '\x1e', '\x85',
                           '\u2028', '\u2029')
        branches = ('-topic', 'topic\x7fother',
                    *(f'topic{boundary}other' for boundary in line_boundaries))
        for branch in branches:
            with self.subTest(branch=branch):
                self.commands.clear()
                result, _ = self.run_main([
                    'add', 'demo', 'task', 'main', '--branch=' + branch, 'apply'])
                self.assertIsInstance(result, ValueError)
                self.assertIn('Unsafe Git branch name', str(result))
                self.assertEqual(self.commands, [])

    def test_branch_option_is_add_only(self):
        for argv in (['list', 'demo', '--branch', 'topic'],
                     ['remove', 'demo', 'task', '--branch', 'topic'],
                     ['list', 'demo', '--branch-prefix', 'orca'],
                     ['remove', 'demo', 'task', '--branch-prefix', 'orca']):
            with self.subTest(argv=argv):
                self.commands.clear()
                result, _ = self.run_main(argv)
                self.assertIsInstance(result, SystemExit)
                self.assertEqual(result.code, 2)
                self.assertEqual(self.commands, [])

    # ---------- boundary refusals ----------

    def test_unregistered_repository_is_refused(self):
        result, _ = self.run_main(['add', 'demo2', 'task', 'main', 'apply'])
        self.assertIsInstance(result, ValueError)
        self.assertIn('not registered', str(result))
        self.assertEqual(self.commands, [])

    def test_creation_validation_refusal_is_typed_before_any_git_effect(self):
        from omctl.model import Refused
        with patch('om_orca_names.validate_parent', side_effect=ValueError('Parent is not ready.')):
            result, _ = self.run_main(['add', 'demo', 'task', '--parent', 'path:/missing', 'apply'])
        self.assertIsInstance(result, Refused)
        self.assertIsInstance(result, ValueError)
        self.assertEqual(self.commands, [])

    def test_git_creation_error_is_not_a_pre_effect_refusal(self):
        from omctl.model import Refused
        with patch.object(self.mod, 'execute', side_effect=subprocess.CalledProcessError(128, ['git', 'worktree', 'add'])):
            result, _ = self.run_main(['add', 'demo', 'task', 'apply'])
        self.assertIsInstance(result, subprocess.CalledProcessError)
        self.assertNotIsInstance(result, Refused)

    def test_symlinked_canonical_root_is_refused(self):
        """~/dev/<repo> and ~/worktrees/<repo> are root-owned so an agent cannot
        invent projects. A symlink there would move the whole operation elsewhere."""
        for victim in (self.root, self.wt):
            with self.subTest(root=victim.name):
                self.commands.clear()
                victim.rmdir()
                victim.symlink_to(self.home / 'elsewhere')
                result, _ = self.run_main(['list', 'demo'])
                self.assertIsInstance(result, ValueError)
                self.assertIn('must not be symlinks', str(result))
                self.assertEqual(self.commands, [])
                victim.unlink()
                victim.mkdir(parents=True)

    def test_root_is_refused(self):
        m = self.mod
        with patch.object(m, 'require_host'), patch('os.geteuid', return_value=0):
            with self.assertRaises(ValueError) as e:
                m.main(['list', 'demo'])
        self.assertIn('not root', str(e.exception))


class RealGitBranchValidationTests(unittest.TestCase):
    """Disposable real Git: Git, rather than a local regex, decides branch validity."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = pathlib.Path(self.tmp.name) / 'repo'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.repo)], check=True)
        (self.repo / 'tracked').write_text('initial\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'tracked'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=CE Test',
                        '-c', 'user.email=om-test@example.invalid', 'commit', '-qm', 'initial'],
                       check=True)

    def test_git_accepts_literal_hierarchical_and_unicode_branches(self):
        for branch in ('feature/team/topic', 'feature/café', 'release/東京'):
            with self.subTest(branch=branch):
                self.assertEqual(om_worktree.explicit_branch(self.repo, branch), branch)

    def test_git_rejects_invalid_branch_name(self):
        with self.assertRaisesRegex(ValueError, 'Invalid Git branch name'):
            om_worktree.explicit_branch(self.repo, 'feature//topic')

    def test_missing_root_is_not_misreported_as_an_invalid_branch(self):
        missing = pathlib.Path(self.tmp.name) / 'missing-repository'
        with self.assertRaises(ValueError) as caught:
            om_worktree.explicit_branch(missing, 'feature/team/topic')
        self.assertIn('Cannot inspect canonical Git repository', str(caught.exception))
        self.assertIn(str(missing), str(caught.exception))
        self.assertNotIn('Invalid Git branch name', str(caught.exception))

    def test_git_shorthand_expansion_is_not_accepted_as_the_literal(self):
        subprocess.run(['git', '-C', str(self.repo), 'switch', '-qc', 'side'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'switch', '-q', 'main'], check=True)
        with self.assertRaisesRegex(ValueError, 'shorthand is not allowed') as caught:
            om_worktree.explicit_branch(self.repo, '@{-1}')
        self.assertIn("'side'", str(caught.exception))

    def test_prefix_validation_uses_real_git_rules(self):
        for prefix in ('orca', 'feature/team'):
            with self.subTest(prefix=prefix):
                self.assertEqual(om_worktree.explicit_branch(self.repo, prefix + '/task'),
                                 prefix + '/task')
        for prefix in ('', 'orca/', 'feature//team', 'bad..name', 'bad.lock', '@{-1}'):
            with self.subTest(prefix=prefix):
                with self.assertRaises(ValueError):
                    om_worktree.explicit_branch(self.repo, prefix + '/task')


class WorktreeReportTests(unittest.TestCase):
    """`worktrees list` printed git's porcelain; add/remove printed git's chatter after
    the plan line and never said what happened."""

    def test_the_list_is_a_table_with_the_canonical_clone_and_merged_branches(self):
        home = pathlib.Path('/home/x')
        root = home / 'dev/demo'
        porcelain = ('worktree /home/x/dev/demo\nHEAD ' + 'a' * 40 + '\nbranch refs/heads/main\n\n'
                     'worktree /home/x/worktrees/demo/done\nHEAD ' + 'b' * 40 + '\nbranch refs/heads/agent/done\n\n'
                     'worktree /home/x/worktrees/demo/busy\nHEAD ' + 'c' * 40 + '\nbranch refs/heads/agent/busy\n')

        def capture(cmd, *a, **k):
            if 'status' in cmd:
                return (0, ' M f') if cmd[2].endswith('busy') else (0, '')
            if 'merge-base' in cmd:
                self.assertEqual(cmd[-1], 'refs/remotes/origin/main')
                return (0 if cmd[-2] == 'b' * 40 else 1), ''
            if 'symbolic-ref' in cmd:
                return 0, 'refs/remotes/origin/main'
            return 1, ''
        with patch.object(om_worktree, 'HOME', home), patch.object(om_worktree, 'capture', capture):
            text = om_worktree.render('demo', root, om_worktree.entries(porcelain))
        rows = {l.split()[0]: l for l in text.split('\n') if l.startswith('  ') and l.split()}
        self.assertIn('main', rows['(canonical)'])
        self.assertTrue(rows['done'].rstrip().endswith('clean, merged'))
        self.assertTrue(rows['busy'].rstrip().endswith('dirty'))
        self.assertNotIn('refs/heads', text)
        self.assertIn('~/worktrees/demo/TASK', text)

    def test_an_unanswered_status_is_unknown_never_clean(self):
        porcelain = 'worktree /h/worktrees/demo/t\nHEAD ' + 'a' * 40 + '\nbranch refs/heads/agent/t\n'
        with patch.object(om_worktree, 'capture', return_value=(128, 'fatal')):
            text = om_worktree.render('demo', pathlib.Path('/h/dev/demo'), om_worktree.entries(porcelain))
        self.assertTrue(text.split('\n')[2].rstrip().endswith('unknown'))

    def test_an_applied_command_ends_with_what_happened(self):
        add = ['git', '-C', '/home/j3w1/dev/demo', 'worktree', 'add', '-b', 'agent/t', '/home/j3w1/worktrees/demo/t', 'main']
        rm = ['git', '-C', '/home/j3w1/dev/demo', 'worktree', 'remove', '/home/j3w1/worktrees/demo/t']
        with patch.object(om_worktree, 'HOME', pathlib.Path('/home/j3w1')):
            self.assertIn('Created ~/worktrees/demo/t on branch agent/t from main', om_worktree.done(add))
            self.assertIn('Removed ~/worktrees/demo/t. Its branch is kept', om_worktree.done(rm))

    def test_git_output_is_kept_for_a_failure(self):
        boom = subprocess.CalledProcessError(128, ['git'], output="fatal: 'x' is already checked out")
        printed = []
        with patch.object(om_worktree, 'run', side_effect=boom), \
             patch.object(om_worktree, 'echo', side_effect=printed.append):
            with self.assertRaises(subprocess.CalledProcessError):
                om_worktree.execute(['git', 'worktree', 'add'])
        self.assertIn('already checked out', printed[0])





class WorktreePlacementTests(unittest.TestCase):
    setUp = WorktreeSafetyTests.setUp
    run_main = WorktreeSafetyTests.run_main
    git_commands = WorktreeSafetyTests.git_commands

    def test_explicit_no_parent_is_supported_and_conflicts_with_parent(self):
        self.context = lambda: 'orca agent'
        with patch('om_orca_names.created') as created, \
             patch.object(om_worktree, 'verified_seat', return_value=('lead', self.lead)), \
             patch('om_orca_names.validate_parent', return_value=None):
            result, _ = self.run_main(['add', 'demo', 'task', '--no-parent', 'apply'])
            self.assertEqual(result, 0)
            self.assertTrue(created.call_args.kwargs['no_parent'])
        self.commands.clear()
        result, _ = self.run_main(['add', 'demo', 'task', '--parent', 'id:p', '--no-parent', 'apply'])
        self.assertIsInstance(result, SystemExit)
        self.assertEqual(self.commands, [])


class DefaultParentTests(unittest.TestCase):
    """#646: an add naming neither --parent nor --no-parent. Orca, the protected records and the kernel
    view are mocked; the selection, refusal and creation paths are the real ones."""
    setUp_ = WorktreeSafetyTests.setUp
    run_main = WorktreeSafetyTests.run_main
    git_commands = WorktreeSafetyTests.git_commands

    def setUp(self):
        import om_coordinator_launch as launch
        import om_core
        self.setUp_(mock_parent=False)
        self.launch = launch
        self.context = lambda: 'orca agent'
        self.calls = []
        self.rows = []
        self.receipt = None
        self.director_ok = False
        for patcher in (patch.object(om_core, 'HOME', self.home),
                        patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'term_seat', 'ORCA_PANE_KEY': 'tab:leaf'}),
                        patch.object(launch, '_local_call', side_effect=self.orca),
                        patch.object(launch, 'analyst_pane_matches', side_effect=lambda proc, b, **k: self.pane),
                        patch.object(launch, '_read_standing_roles', side_effect=self.standing),
                        patch.object(launch, 'coordinator_workspace',
                                     side_effect=lambda term, inv: ({'unverifiableTerminalCount': 0}, ['i', None, None])),
                        patch.object(launch, 'read_coordinator_launch', side_effect=lambda term, where: self.receipt),
                        patch.object(launch, '_verified_director_caller', side_effect=self.director),
                        patch('om_orca_names.validate_parent', side_effect=self.validate)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.pane = True
        self.seat(self.home / 'worktrees/demo/lead')

    def seat(self, path, handle='term_seat'):
        self.term = {'handle': handle, 'incarnationId': 'inc', 'worktreeId': 'wt', 'worktreePath': str(path),
                     'tabId': 'tab', 'leafId': 'leaf', 'executionHostId': 'local', 'connected': True,
                     'orphaned': False, 'agentIdentity': 'claude'}

    def orca(self, native, *argv, timeout=None):
        self.calls.append(argv)
        if argv[:2] == ('terminal', 'show'):
            return {'terminal': self.term}
        if argv[:2] == ('worktree', 'ps'):
            return {'worktrees': []}
        raise AssertionError(argv)

    def standing(self, project):
        self.calls.append(('standing', project))
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows

    def director(self, native):
        if not self.director_ok:
            raise self.launch.Refused('director_authority_required')
        return {}, ('run_x', 1)

    def validate(self, project, selector, **kw):
        if selector is None:
            return None
        self.assertTrue(selector.startswith(('path:', 'id:')))
        return selector if selector.startswith('id:') else 'id:' + selector.removeprefix('path:')

    def add(self, *extra, apply=True):
        with patch('om_orca_names.created') as created:
            result, printed = self.run_main(['add', 'demo', 'task', 'main', *extra] + (['apply'] if apply else []))
        return result, printed, created

    def assert_parent(self, created, path):
        self.assertEqual(created.call_args.kwargs['parent'], 'id:' + str(path))
        self.assertFalse(created.call_args.kwargs['no_parent'])

    def assert_refused(self, result, created):
        self.assertIsInstance(result, self.mod_refused())
        self.assertIn('fix:', str(result))
        self.assertIn('project lead', str(result).split('fix:', 1)[1])
        self.assertNotIn('--no-parent', str(result).split('fix:', 1)[1])
        self.assertEqual(self.git_commands(), [], 'nothing was created')
        created.assert_not_called()

    @staticmethod
    def mod_refused():
        from omctl.model import Refused
        return Refused

    def test_verified_lead_gets_its_own_worktree_and_the_plan_shows_it(self):
        lead = self.home / 'worktrees/demo/lead'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_seat',
                      'state': 'running'}]
        result, printed, created = self.add(apply=False)
        self.assertEqual(result, 0)
        self.assertIn('Orca parent: id:' + str(lead) + ' [lead: project lead]', printed)
        self.assertEqual(self.git_commands(), [])
        result, printed, created = self.add()
        self.assertEqual(result, 0)
        self.assert_parent(created, lead)

    def test_pod_coordinator_defaults_to_the_reserved_lead(self):
        import om_orca_names as metadata

        own = self.home / 'worktrees/demo/objective-12'
        lead = self.wt / 'lead'
        self.seat(own)
        self.rows = [{'role': 'coordinator', 'project': 'demo', 'worktree': str(own), 'terminal': 'term_seat'},
                     {'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'state': 'parked'}]

        def native(_, argv, **kwargs):
            self.calls.append(argv)
            if argv[:2] == ('worktree', 'show'):
                self.assertEqual(argv, ('worktree', 'show', '--worktree', 'path:' + str(lead)))
                return {'worktree': {'path': str(lead), 'id': 'wt-lead', 'hostId': 'local', 'isMainWorktree': False}}
            self.assertEqual(argv, ('worktree', 'set', '--worktree', 'path:' + str(self.wt / 'task'),
                                    '--display-name', 'Task', '--parent-worktree', 'id:wt-lead'))
            return {'worktree': {'path': str(self.wt / 'task'), 'id': 'wt-task', 'hostId': 'local',
                                 'isMainWorktree': False, 'parentWorktreeId': 'wt-lead'}}

        with patch('om_orca_names._call_local', side_effect=native), \
             patch('om_orca_names.validate_parent', validate_parent), \
             patch('om_orca_names.created', wraps=metadata.created) as created:
            result, printed = self.run_main(['add', 'demo', 'task', 'apply'])
        self.assertEqual(result, 0, (result, printed))
        self.assertIn('Orca parent: id:wt-lead [coordinator: project lead]', printed)
        self.assertEqual(created.call_args.kwargs['parent'], 'id:wt-lead')
        self.assertEqual(self.calls[-1][:2], ('worktree', 'set'))

    def test_inferred_parent_refuses_a_different_local_registration_before_mutation(self):
        import om_orca_names as metadata

        lead = self.wt / 'lead'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_seat',
                      'state': 'running'}]
        other = self.wt / 'other'
        other.mkdir()
        reply = {'worktree': {'path': str(other), 'id': 'wt-other', 'hostId': 'local', 'isMainWorktree': False}}
        with patch('om_orca_names._call_local', return_value=reply) as native, \
             patch('om_orca_names.validate_parent', validate_parent), \
             patch('om_orca_names.created', wraps=metadata.created) as created:
            result, _ = self.run_main(['add', 'demo', 'task', 'apply'])
        native.assert_called_once_with(metadata.orca, ('worktree', 'show', '--worktree', 'path:' + str(lead)))
        self.assert_refused(result, created)

    def test_claude_exception_coordinator_run_from_home_uses_its_launch_receipt(self):
        """The real case: a Claude flag coordinator in telegram-routing-616 ran tasks add from /home/j3w1."""
        own = self.home / 'worktrees/demo/telegram-routing-616'
        self.seat(own)
        self.receipt = {'role': 'coordinator', 'exception_card': 'req-1'}
        lead = self.wt / 'lead'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'state': 'running'}]
        with contextlib.chdir(self.home):
            result, printed, created = self.add('--branch', 'orca/telegram-notice-dup-fence-635')
        self.assertEqual(result, 0)
        self.assertIn('[coordinator: project lead]', printed)
        self.assert_parent(created, lead)

    def test_coordinator_without_a_resolvable_project_lead_is_refused(self):
        own = self.wt / 'objective-12'
        self.seat(own)
        self.rows = [{'role': 'coordinator', 'project': 'demo', 'worktree': str(own), 'terminal': 'term_seat'}]
        result, _, created = self.add()
        self.assert_refused(result, created)
        self.rows.append({'role': 'lead', 'project': 'demo', 'worktree': str(self.wt / 'lead'), 'state': 'running'})
        with patch('om_orca_names.validate_parent', side_effect=ValueError('Lead worktree is absent in Orca.')):
            result, _, created = self.add()
        self.assert_refused(result, created)

    def test_director_gets_the_target_project_lead(self):
        self.seat(self.home / 'worktrees/os/director')
        self.director_ok = True
        lead = self.home / 'worktrees/demo/lead'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_other',
                      'state': 'running'}]
        result, printed, created = self.add()
        self.assertEqual(result, 0)
        self.assertIn('[Director: project lead]', printed)
        self.assert_parent(created, lead)
        self.assertIn(('standing', 'demo'), self.calls)

    def test_unverified_director_worktree_is_refused(self):
        self.seat(self.home / 'worktrees/os/director')
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(self.home / 'worktrees/demo/lead'),
                      'terminal': 'term_other', 'state': 'running'}]
        result, _, created = self.add()
        self.assert_refused(result, created)

    def test_director_without_a_project_lead_is_refused(self):
        self.seat(self.home / 'worktrees/os/director')
        self.director_ok = True
        result, _, created = self.add()
        self.assert_refused(result, created)

    def test_unrecognised_agent_is_refused_with_a_fix_line_and_nothing_created(self):
        self.seat(self.home / 'worktrees/demo/worker-task')
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(self.home / 'worktrees/demo/lead'),
                      'terminal': 'term_lead', 'state': 'running'}]
        result, _, created = self.add()
        self.assert_refused(result, created)
        result, _, created = self.add(apply=False)   # the plan refuses too; it never shows a guessed parent
        self.assertIsInstance(result, ValueError)
        self.assertIn('fix:', str(result))

    def test_a_typed_name_or_a_stale_record_never_selects_a_parent(self):
        """The record must bind this exact terminal and worktree; a parked lead is no running seat."""
        lead = self.home / 'worktrees/demo/lead'
        for row in ({'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_old',
                     'state': 'running'},
                    {'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_seat',
                     'state': 'parked'}):
            with self.subTest(row=row):
                self.commands.clear()
                self.rows = [row]
                result, _, created = self.add('--display-name', 'Lead')
                self.assert_refused(result, created)

    def test_contexts_outside_orca_and_owner_shells_are_refused(self):
        self.context = lambda: 'unrecognised'
        result, _, created = self.add()
        self.assert_refused(result, created)
        self.assertEqual(self.calls, [], 'no seat lookup outside an Orca terminal')

    def test_failed_identity_lookups_refuse_rather_than_guess(self):
        def broken_context():
            raise OSError('proc unreadable')
        cases = {
            'context unreadable': lambda: setattr(self, 'context', broken_context),
            'no terminal handle': lambda: os.environ.pop('ORCA_TERMINAL_HANDLE'),
            'orca down': lambda: self.launch._local_call.configure_mock(side_effect=OSError('orca down')),
            'pane mismatch': lambda: setattr(self, 'pane', False),
            'terminal not live': lambda: self.term.update(connected=False),
            'records unreadable': lambda: setattr(self, 'rows', self.launch.Refused('analyst_placement_unknown')),
        }
        for label, breakage in cases.items():
            with self.subTest(label), patch.dict('os.environ'):
                self.setUp()
                self.rows = [{'role': 'lead', 'project': 'demo', 'terminal': 'term_seat', 'state': 'running',
                              'worktree': str(self.home / 'worktrees/demo/lead')}]
                breakage()
                result, _, created = self.add()
                self.assert_refused(result, created)

    def test_owner_shell_uses_target_lead(self):
        self.context = lambda: 'owner shell'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': self.lead, 'state': 'parked'}]
        result, printed, created = self.add()
        self.assertEqual(result, 0)
        self.assertIn('Orca parent: id:' + self.lead + ' [owner shell: project lead]', printed)
        self.assert_parent(created, self.lead)
        self.assertEqual(self.calls, [('standing', 'demo')])
        self.assertEqual(len(self.git_commands()), 1)

    def test_only_target_lead_can_select_explicit_parent(self):
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': self.lead, 'terminal': 'term_seat',
                      'state': 'running'}]
        result, printed, created = self.add('--parent', 'id:p')
        self.assertEqual(result, 0)
        self.assertIn('[--parent]', printed)
        self.assertEqual(created.call_args.kwargs['parent'], 'id:p')
        self.commands.clear()
        self.context = lambda: 'owner shell'
        result, _, created = self.add('--parent', 'id:p')
        self.assert_refused(result, created)

    def test_verified_lead_can_explicitly_choose_no_parent(self):
        lead = self.wt / 'lead'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_seat',
                      'state': 'running'}]
        result, printed, created = self.add('--no-parent')
        self.assertEqual(result, 0)
        self.assertIn('[--no-parent]', printed)
        self.assertTrue(created.call_args.kwargs['no_parent'])
        self.assertIsNone(created.call_args.kwargs['parent'])

    def test_no_parent_refuses_other_callers_before_git_or_orca_mutations(self):
        coordinator = self.wt / 'objective-12'
        self.rows = [{'role': 'coordinator', 'project': 'demo', 'worktree': str(coordinator), 'terminal': 'term_seat'}]
        self.director_ok = True
        for context, seat in (('owner shell', coordinator), ('orca agent', coordinator),
                              ('orca agent', self.home / 'worktrees/os/director'),
                              ('orca agent', self.wt / 'worker-task'),
                              ('unrecognised', self.wt / 'worker-task')):
            with self.subTest(context=context, seat=seat):
                self.context = lambda: context
                self.seat(seat)
                result, _, created = self.add('--no-parent')
                self.assert_refused(result, created)
                self.assertIn('Only the verified lead', str(result))
                self.assertEqual(self.commands, [])


class DefaultNameTests(unittest.TestCase):
    """#654 item 1: a worktree OS parents is also named `Short job #N`, never left on its raw branch name."""
    setUp = DefaultParentTests.setUp
    setUp_ = WorktreeSafetyTests.setUp
    run_main = WorktreeSafetyTests.run_main
    git_commands = WorktreeSafetyTests.git_commands
    seat = DefaultParentTests.seat
    orca = DefaultParentTests.orca
    standing = DefaultParentTests.standing
    director = DefaultParentTests.director
    validate = DefaultParentTests.validate

    def lead_seat(self):
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': self.lead, 'terminal': 'term_seat',
                      'state': 'running'}]

    def add(self, task, *extra, apply=True):
        with patch('om_orca_names.created') as created:
            result, printed = self.run_main(['add', 'demo', task, 'main', *extra] + (['apply'] if apply else []))
        return result, printed, created

    def test_a_parented_task_gets_its_default_name_in_the_plan_and_in_orca(self):
        lead = self.home / 'worktrees/demo/lead'
        self.rows = [{'role': 'lead', 'project': 'demo', 'worktree': str(lead), 'terminal': 'term_seat',
                      'state': 'running'}]
        result, printed, created = self.add('sidebar-rule-654', apply=False)
        self.assertEqual(result, 0)
        self.assertIn('Orca name: Sidebar rule #654 [default]', printed)
        created.assert_not_called()
        result, printed, created = self.add('sidebar-rule-654')
        self.assertEqual(result, 0)
        self.assertEqual(created.call_args.kwargs['name'], 'Sidebar rule #654')
        self.assertEqual(created.call_args.kwargs['parent'], 'id:' + str(lead))

    def test_standing_lead_checkout_gets_the_repository_name_and_director_parent(self):
        director = self.home / 'worktrees/os/director'
        self.seat(director)
        self.director_ok = True
        result, printed, created = self.add('lead', '--branch', 'os/demo-lead', apply=False)
        self.assertEqual(result, 0, printed)
        self.assertIn('Orca name: ◆ Lead · demo [default]', printed)
        created.assert_not_called()
        result, printed, created = self.add('lead', '--branch', 'os/demo-lead')
        self.assertEqual(result, 0, printed)
        self.assertEqual(created.call_args.kwargs, {
            'name': '◆ Lead · demo', 'parent': 'id:' + str(director), 'no_parent': False,
        })

    def test_standing_lead_checkout_cannot_be_created_by_a_coordinator(self):
        self.seat(self.home / 'worktrees/demo/coordinator')
        self.receipt = {'role': 'coordinator'}
        result, _, created = self.add('lead', '--branch', 'os/demo-lead')
        self.assertIn('owner shell or verified Director', str(result))
        self.assertFalse(any(command[3:5] == ['worktree', 'add'] for command in self.commands))
        created.assert_not_called()

    def test_an_explicit_display_name_overrides_the_default(self):
        self.lead_seat()
        result, printed, created = self.add('runner-pin-1201', '--parent', 'id:p', '--display-name', 'Pin runner')
        self.assertEqual(result, 0)
        self.assertEqual(created.call_args.kwargs['name'], 'Pin runner')
        self.assertIn('Orca name: Pin runner', printed)
        self.assertNotIn('[default]', printed)

    def test_lead_can_explicitly_name_a_top_level_task(self):
        self.lead_seat()
        result, printed, created = self.add('remove-bs-326', '--no-parent')
        self.assertEqual(result, 0)
        self.assertEqual(created.call_args.kwargs['name'], 'Remove bs #326')
        result, printed, created = self.add('remove-bs-327')
        self.assertEqual(result, 0)
        self.assertEqual((created.call_args.kwargs['parent'], created.call_args.kwargs['no_parent'],
                          created.call_args.kwargs['name']), ('id:' + self.lead, False, 'Remove bs #327'))
        self.assertIn('Orca parent: id:' + self.lead, printed)
        self.assertIn('Orca name: Remove bs #327 [default]', printed)

    def test_a_plan_writes_nothing_and_failed_metadata_keeps_an_unsettled_checkout(self):
        self.lead_seat()
        result, printed, created = self.add('remove-bs-328', apply=False)
        self.assertEqual(result, 0)
        self.assertIn('Orca name: Remove bs #328 [default]', printed)
        created.assert_not_called()
        self.assertEqual(self.git_commands(), [])
        with patch('om_orca_names.created', side_effect=ValueError('Orca is down.')):
            result, printed = self.run_main(['add', 'demo', 'remove-bs-329', 'main', 'apply'])
        self.assertEqual(result, self.mod.CREATED_METADATA_PENDING)
        self.assertIn('Orca metadata needs attention: Orca is down.', printed)
        self.assertEqual(len(self.git_commands()), 1)
        with patch('om_orca_names.created', side_effect=ValueError('Orca is down.')):
            result, printed = self.run_main(['add', 'demo', 'remove-bs-330', 'main', '--no-parent', 'apply'])
        self.assertEqual(result, self.mod.CREATED_METADATA_PENDING)    # an explicit choice that failed stays owed

    def test_review_a4_a_versioned_slug_drops_version_and_keeps_its_issue_at_the_setter(self):
        import om_orca_names
        self.lead_seat()
        sets = []

        def native(*argv, timeout=60, local=False):
            sets.append(argv)
            return {'worktree': {'path': argv[3].removeprefix('path:'), 'id': 'wt-task', 'hostId': 'local',
                                 'isMainWorktree': False, 'parentWorktreeId': None}}

        for task, name in (('phone-stream-562-v5', 'Phone stream #562'),
                           ('rename-internal-548-v5', 'Rename internal #548'),
                           ('demo-messages-539-v5', 'Demo messages #539'),
                           ('report-654-v10000', 'Report #654'),
                           ('demo-receipts-598-611-v2', 'Demo receipts #598 #611')):
            with self.subTest(task=task), patch('om_orca_names.created', wraps=om_orca_names.created), \
                    patch('om_orca_names.orca', side_effect=native):
                result, printed = self.run_main(['add', 'demo', task, 'main', '--no-parent', 'apply'])
                self.assertEqual(result, 0, printed)
                self.assertIn('Orca name: ' + name + ' [default]', printed)
                self.assertEqual(sets[-1], ('worktree', 'set', '--worktree',
                                            'path:' + str(self.home / 'worktrees/demo' / task),
                                            '--display-name', name, '--no-parent'))

    def test_issue_slug_uses_fetched_issue_title_and_falls_back_when_unavailable(self):
        self.lead_seat()
        with patch('om_orca_names.fetch_issue_title',
                   return_value='PES: Telegram routing without a model: extra') as fetch_mock:
            result, printed, created = self.add('issue-950')
        self.assertEqual(result, 0)
        fetch_mock.assert_called_once_with('demo', 950)
        self.assertEqual(created.call_args.kwargs['name'], '#950 Telegram routing without a model')
        self.assertIn('Orca name: #950 Telegram routing without a model [default]', printed)

        with patch('om_orca_names.fetch_issue_title', return_value=None) as fetch_none:
            result, printed, created = self.add('issue-951')
        self.assertEqual(result, 0)
        fetch_none.assert_called_once_with('demo', 951)
        self.assertEqual(created.call_args.kwargs['name'], 'Issue #951')

        with patch('om_orca_names.fetch_issue_title') as fetch_skip:
            result, _, created = self.add('issue-952', '--display-name', 'Custom name')
        self.assertEqual(result, 0)
        fetch_skip.assert_not_called()
        self.assertEqual(created.call_args.kwargs['name'], 'Custom name')


ORCA_CGROUP = '/om.slice/om-workloads.slice/orca-serve.service'
TMUX_CGROUP = '/user.slice/user-1000.slice/user@1000.service/tmux-spawn-5f2c.scope'
SSH_CGROUP = '/user.slice/user-1000.slice/session-4.scope'


def kernel(kind, cgroup, nnp=0):
    return patch('om_owner_requests.caller_facts',
                 return_value={'who': {'kind': kind}, 'cgroup': cgroup, 'nnp': nnp})


class CallerContextTests(unittest.TestCase):
    """The kernel cgroup sorts the context; agent signals (the process tree, Orca's agent identity) separate an
    agent from j3w1 typing. Agent environment variables are never consulted."""

    def context(self, kind, cgroup, nnp=0, *, ancestor=False, identity=None, lookup=None):
        term = {'agentIdentity': identity}
        call = lookup or (lambda native, *argv, timeout=None: {'terminal': term})
        with kernel(kind, cgroup, nnp), patch.object(om_worktree, 'agent_ancestor', return_value=ancestor), \
                patch('om_coordinator_launch._local_call', side_effect=call), \
                patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'term_x', 'CLAUDECODE': '1', 'AI_AGENT': 'x'}):
            return om_worktree.caller_context()

    def test_classification(self):
        view = 'owner-question-view'
        self.assertEqual(self.context('orca-question', ORCA_CGROUP), 'owner shell', 'a bare Orca terminal')
        self.assertEqual(self.context('orca-question', ORCA_CGROUP, identity='claude'), 'orca agent')
        self.assertEqual(self.context('orca-question', ORCA_CGROUP, ancestor=True), 'orca agent')
        self.assertEqual(self.context(view, SSH_CGROUP), 'owner shell')
        self.assertEqual(self.context(view, TMUX_CGROUP), 'owner shell', 'a tmux pane j3w1 types in')
        self.assertEqual(self.context(view, TMUX_CGROUP, ancestor=True), 'unrecognised', 'an agent in tmux')
        self.assertEqual(self.context(view, SSH_CGROUP, ancestor=True), 'unrecognised')
        self.assertEqual(self.context(view, '/om.slice/om-agent-demo.service', nnp=1), 'unrecognised')
        self.assertEqual(self.context(view, '/system.slice/om-hermes.service', nnp=1), 'unrecognised')
        self.assertEqual(self.context(view, TMUX_CGROUP, nnp=1), 'unrecognised', 'confined is never a plain shell')

    def test_an_unanswered_orca_lookup_leaves_the_process_tree_to_decide(self):
        def down(native, *argv, timeout=None):
            raise OSError('orca down')
        self.assertEqual(self.context('orca-question', ORCA_CGROUP, lookup=down), 'owner shell')
        self.assertEqual(self.context('orca-question', ORCA_CGROUP, lookup=down, ancestor=True), 'orca agent')

    def tree(self, *processes):
        """A fake /proc: (pid, ppid, argv, exe) from this process up to init."""
        root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, root)
        for pid, ppid, argv, exe in processes:
            d = root / str(pid)
            d.mkdir()
            (d / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
            (d / 'stat').write_text(f'{pid} ({pathlib.PurePath(argv[0]).name}) S {ppid} 1 1 0')
            if exe:
                (d / 'exe').symlink_to(exe)
        return root

    def test_agent_ancestor_reads_the_process_tree(self):
        shell = (30, 20, ['/usr/bin/zsh', '-c', 'omctl tasks add'], '/usr/bin/zsh')
        cases = {
            'claude': ([shell, (20, 10, ['claude', '--resume'], '/h/.local/share/claude/versions/2.1.332'),
                        (10, 1, ['/usr/bin/zsh', '-l'], '/usr/bin/zsh')], True),
            'codex npm wrapper': ([shell, (20, 1, ['node', '/n/lib/node_modules/@openai/codex/bin/codex.js'],
                                           '/usr/bin/node')], True),
            'agy': ([shell, (20, 1, ['/usr/bin/agy'], None)], True),
            'tmux pane': ([shell, (20, 1, ['tmux: server'], '/usr/bin/tmux')], False),
            'bare Orca shell': ([shell, (20, 10, ['/usr/bin/zsh', '-l'], '/usr/bin/zsh'),
                                 (10, 1, ['/opt/orca/node', 'orcad.js'], '/opt/orca/node')], False),
            'vanished parent': ([shell], False),
        }
        for label, (processes, expected) in cases.items():
            with self.subTest(label):
                self.assertIs(om_worktree.agent_ancestor(30, proc=self.tree(*processes)), expected)


class PlainShellEndToEndTests(unittest.TestCase):
    """Owner shells use the same default as verified seats. An unverified tmux agent is refused."""
    setUp = WorktreeSafetyTests.setUp
    run_main = WorktreeSafetyTests.run_main
    git_commands = WorktreeSafetyTests.git_commands
    real_context = staticmethod(om_worktree.caller_context)

    def add(self, kind, cgroup, *, ancestor=False, identity=None):
        self.context = lambda: self.real_context()
        term = {'agentIdentity': identity}
        with kernel(kind, cgroup), patch.object(om_worktree, 'agent_ancestor', return_value=ancestor), \
                patch('om_coordinator_launch._local_call',
                      side_effect=lambda native, *argv, timeout=None: {'terminal': term}), \
                patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'term_x'}), \
                patch('om_orca_names.created') as created:
            result, printed = self.run_main(['add', 'demo', 'task', 'main', 'apply'])
        return result, printed, created

    def assert_lead_parent(self, result, printed, created):
        self.assertEqual(result, 0)
        self.assertIn('Orca parent: id:wt-lead [owner shell: project lead]', printed)
        self.assertEqual((created.call_args.kwargs['parent'], created.call_args.kwargs['no_parent']),
                         ('id:wt-lead', False))
        self.assertEqual(len(self.git_commands()), 1)

    def test_tmux_spawn_scope_shell_uses_the_lead_parent(self):
        self.assert_lead_parent(*self.add('owner-question-view', TMUX_CGROUP))

    def test_bare_orca_terminal_uses_the_lead_parent(self):
        self.assert_lead_parent(*self.add('orca-question', ORCA_CGROUP))

    def test_agent_in_a_tmux_pane_without_a_seat_is_refused(self):
        from omctl.model import Refused
        result, _, created = self.add('owner-question-view', TMUX_CGROUP, ancestor=True)
        self.assertIsInstance(result, Refused)
        self.assertIn('fix:', str(result))
        self.assertEqual(self.git_commands(), [])
        created.assert_not_called()


class WorktreeInUseRefusalTests(unittest.TestCase):
    """#1193: `tasks remove` (plan and apply) refuses a worktree held by a pending release job,
    open Pod objective or live Orca terminal/seat, and fails closed when any source is unreadable.
    Note: real detached `install` receipts write no `worktree` key today; records with a `worktree`
    exercise an optional field the reader still accepts."""

    setUp_ = WorktreeSafetyTests.setUp
    git_commands = WorktreeSafetyTests.git_commands

    def setUp(self):
        import om_core
        self.setUp_()
        self.enterContext(patch.dict(os.environ, {'XDG_STATE_HOME': str(self.home / '.local/state')}))
        os.environ.pop('POD_STATE_HOME', None)
        self.state = self.home / 'state'
        self.var = self.home / 'var'
        self.state.mkdir()
        self.var.mkdir()
        self.pod_reply = (0, json.dumps({'schema': 'pod-objectives/v1', 'objectives': []}))
        self.pod_envs = []
        self.orca_result = {
            'truncated': False,
            'totalCount': 0,
            'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [],
        }
        self.cwd_map = {}
        self.agent_result = {
            'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'agents': [],
        }
        for patcher in (
            patch.object(om_core, 'STATE', self.state),
            patch.object(om_core, 'VAR', self.var),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write_install(self, job_id, state, worktree):
        import om_release_jobs as jobs
        import uuid

        commit, suffix = job_id.split('-')
        jobs._directory('install').mkdir(parents=True, exist_ok=True)
        # Write the real receipt with an explicit holder path. No unit or archive is needed.
        with patch.object(jobs, '_snapshot'), patch.object(jobs.os, 'chown'), \
                patch.object(jobs.core, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(jobs.uuid, 'uuid4', return_value=uuid.UUID(hex=suffix)):
            job = jobs._queue('install', commit, 'run_lead', worktree=worktree)
            if state != 'queued':
                jobs._save(job, state=state, step='install')
        return jobs._record('install', job['id'])

    def _run_remove(self, task: str, *, apply: bool = False):
        m = self.mod
        self.commands.clear()
        self.pod_envs.clear()

        def fake_run(cmd, **kw):
            self.commands.append(list(cmd))
            class P: returncode = 0
            return P()

        def fake_capture(cmd, *a, **kw):
            self.commands.append(list(cmd))
            return 0, ''

        def fake_pod(env=None):
            self.pod_envs.append(dict(env) if isinstance(env, dict) else None)
            if callable(self.pod_reply):
                return self.pod_reply(env)
            if isinstance(self.pod_reply, Exception):
                raise self.pod_reply
            return self.pod_reply

        def fake_orca():
            if callable(self.orca_result):
                return self.orca_result()
            if isinstance(self.orca_result, Exception):
                raise self.orca_result
            return self.orca_result

        def fake_cwds():
            if isinstance(self.cwd_map, Exception):
                raise self.cwd_map
            return self.cwd_map

        def fake_agents():
            if callable(self.agent_result):
                return self.agent_result()
            if isinstance(self.agent_result, Exception):
                raise self.agent_result
            return self.agent_result

        printed = []
        argv = ['remove', 'demo', task] + (['apply'] if apply else [])
        with contextlib.redirect_stderr(io.StringIO()), \
             patch.object(m, 'require_host'), \
             patch('os.geteuid', return_value=1000), \
             patch('pwd.getpwuid', return_value=type('U', (), {'pw_name': c.OWNER})()), \
             patch.object(m, 'HOME', self.home), \
             patch.object(m, 'config', return_value={'repos': ['demo']}), \
             patch.object(m, 'run', fake_run), \
             patch.object(m, 'capture', fake_capture), \
             patch.object(m, 'assert_not_role'), \
             patch.object(m, '_run_pod_all', side_effect=fake_pod), \
             patch.object(m, '_run_orca_terminals', side_effect=fake_orca), \
             patch.object(m, '_run_orca_terminal_cwds', side_effect=fake_cwds), \
             patch.object(m, '_run_orca_agents', side_effect=fake_agents), \
             patch('om_project_contract.enforce', self.enforce), \
             patch('builtins.print', lambda *a, **k: printed.append(' '.join(str(x) for x in a))):
            try:
                return m.main(argv), '\n'.join(printed)
            except (Exception, SystemExit) as e:
                return e, '\n'.join(printed)

    def test_queued_install_job_refuses_plan_and_apply_and_names_job(self):
        dest = self.wt / 'cut-490'
        dest.mkdir()
        job_id = 'a' * 40 + '-' + '1' * 32
        self._write_install(job_id, 'queued', str(dest))
        for apply in (False, True):
            with self.subTest(apply=apply):
                result, _ = self._run_remove('cut-490', apply=apply)
                self.assertIsInstance(result, ValueError)
                self.assertIn(job_id, str(result))
                self.assertIn('install', str(result))
                self.assertIn('queued', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_running_install_job_refuses_plan_and_apply_and_names_job(self):
        dest = self.wt / 'cut-491'
        dest.mkdir()
        job_id = 'b' * 40 + '-' + '2' * 32
        self._write_install(job_id, 'running', str(dest))
        for apply in (False, True):
            with self.subTest(apply=apply):
                result, _ = self._run_remove('cut-491', apply=apply)
                self.assertIsInstance(result, ValueError)
                self.assertIn(job_id, str(result))
                self.assertIn('install', str(result))
                self.assertIn('running', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_running_install_job_with_matching_worktree_refuses(self):
        dest = self.wt / 'cut-492'
        dest.mkdir()
        job_id = 'c' * 40 + '-' + '3' * 32
        self._write_install(job_id, 'running', str(dest))
        result, _ = self._run_remove('cut-492', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn(job_id, str(result))
        self.assertIn('install', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_open_pod_objective_with_mismatched_folder_name_refuses_and_names_objective(self):
        dest = self.wt / 'followup-1087'
        dest.mkdir()
        self.pod_reply = (0, json.dumps({
            'schema': 'pod-objectives/v1',
            'objectives': [{
                'objective': 'issue-1127',
                'repository': f'{c.GITHUB_USER}/demo',
                'worktree': str(dest),
                'branch': 'orca/followup-1087',
                'run': 'run_1127',
                'pr': None,
                'target': 'main',
                'opened': '2026-12-15T10:00:00Z',
                'unaccepted': [],
            }],
        }))
        for apply in (False, True):
            with self.subTest(apply=apply):
                result, _ = self._run_remove('followup-1087', apply=apply)
                self.assertIsInstance(result, ValueError)
                self.assertIn('issue-1127', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_live_orca_terminal_matching_worktree_path_or_cwd_refuses_and_names_terminal(self):
        dest = self.wt / 'live-task'
        dest.mkdir()
        other = self.wt / 'other-task'
        other.mkdir()
        cases = (
            ('worktreePath match', {
                'handle': 'term_live1', 'connected': True, 'orphaned': False,
                'worktreePath': str(dest), 'agentIdentity': 'claude',
                'tabId': 'tab1', 'leafId': 'leaf1',
            }, {}, 'term_live1'),
            ('verified pane process cwd match', {
                'handle': 'term_cwd1', 'connected': True, 'orphaned': False,
                'worktreePath': str(other), 'tabId': 'tab2', 'leafId': 'leaf2',
            }, {'term_cwd1': [{'pane': 'tab2:leaf2', 'cwd': str(dest / 'kit/lib')}]}, 'term_cwd1'),
        )
        for label, row, cwd_map, expected in cases:
            with self.subTest(label=label):
                self.orca_result = {
                    'truncated': False, 'totalCount': 1, 'nextCursor': None,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    'terminals': [row],
                }
                self.cwd_map = cwd_map
                for apply in (False, True):
                    result, _ = self._run_remove('live-task', apply=apply)
                    self.assertIsInstance(result, ValueError)
                    self.assertIn(expected, str(result))
                    self.assertEqual(self.git_commands(), [])

    def test_unverified_live_terminal_cwd_fails_closed(self):
        dest = self.wt / 'live-task'
        dest.mkdir()
        other = self.wt / 'other-task'
        other.mkdir()
        self.orca_result = {
            'truncated': False, 'totalCount': 1, 'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [{
                'handle': 'term_unverified', 'connected': True, 'orphaned': False,
                'worktreePath': str(other), 'tabId': 'tab9', 'leafId': 'leaf9',
            }],
        }
        # Missing pane or mismatched pane key must fail closed.
        for cwd_map in ({}, {'term_unverified': [{'pane': 'tab9:wrong', 'cwd': str(other)}]}):
            with self.subTest(cwd_map=cwd_map):
                self.cwd_map = cwd_map
                result, _ = self._run_remove('live-task', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertIn('term_unverified', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_pod_state_home_override_never_hides_canonical_objective(self):
        dest = self.wt / 'canon-task'
        dest.mkdir()
        canonical_obj = json.dumps({
            'schema': 'pod-objectives/v1',
            'objectives': [{
                'objective': 'issue-1193', 'repository': f'{c.GITHUB_USER}/demo', 'worktree': str(dest),
                'branch': 'orca/canon-task', 'run': 'run_1193', 'pr': None, 'target': 'main',
                'opened': '2026-12-16T10:00:00Z', 'unaccepted': [],
            }],
        })
        empty_obj = json.dumps({'schema': 'pod-objectives/v1', 'objectives': []})

        def pod_by_env(env):
            if env and env.get('POD_STATE_HOME') == '/sys':
                return 0, empty_obj
            self.assertNotIn('POD_STATE_HOME', env or {})
            self.assertEqual((env or {}).get('XDG_STATE_HOME'), str(self.home / '.local/state'))
            return 0, canonical_obj

        self.pod_reply = pod_by_env
        with patch.dict(os.environ, {'POD_STATE_HOME': '/sys'}):
            result, _ = self._run_remove('canon-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('issue-1193', str(result))
        self.assertEqual(self.git_commands(), [])
        self.assertEqual(len(self.pod_envs), 2)

        with patch.dict(os.environ, {'POD_STATE_HOME': 'relative/path'}):
            result, _ = self._run_remove('canon-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('POD_STATE_HOME is invalid', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_remove_apply_succeeds_with_unwritable_install_dir_and_root_lock_or_plain_install_receipt(self):
        dest = self.wt / 'free-with-install-lock'
        dest.mkdir()
        install_dir = self.var / 'release-jobs' / 'install'
        install_dir.mkdir(parents=True)
        # Ordinary detached install receipt omits 'worktree' and must not block removing a finished task worktree.
        (install_dir / ('a' * 40 + '-1234.json')).write_text(json.dumps({
            'id': 'a' * 40 + '-1234', 'kind': 'install', 'commit': 'a' * 40, 'run': 'run_install',
            'state': 'running', 'created': 1790000000.0,
        }), encoding='utf-8')
        lock_path = install_dir / 'start.lock'
        lock_path.write_text('', encoding='utf-8')
        lock_path.chmod(0o000)
        install_dir.chmod(0o550)
        try:
            result, _ = self._run_remove('free-with-install-lock', apply=True)
        finally:
            install_dir.chmod(0o750)
            lock_path.chmod(0o600)
        self.assertEqual(result, 0)
        self.assertTrue(any('remove' in cmd for cmd in self.git_commands()))

    def test_late_queued_install_job_before_apply_boundary_is_caught_by_recheck(self):
        dest = self.wt / 'race-task'
        dest.mkdir()
        job_id = 'f' * 40 + '-' + '6' * 32

        def race_hook(capability, **kw):
            # Simulate an install job queued after plan() but before git worktree remove executes.
            self._write_install(job_id, 'queued', str(dest))

        self.enforce = race_hook
        result, _ = self._run_remove('race-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn(job_id, str(result))
        self.assertEqual(self.git_commands(), [])

    def test_non_regular_job_record_fifo_and_malformed_paths_fail_closed(self):
        dest = self.wt / 'task'
        dest.mkdir()
        install_dir = self.var / 'release-jobs' / 'install'
        install_dir.mkdir(parents=True)
        fifo = install_dir / 'pipe.json'
        os.mkfifo(fifo)
        result, _ = self._run_remove('task', apply=True)
        fifo.unlink()
        self.assertIsInstance(result, ValueError)
        self.assertIn('Release job record', str(result))
        self.assertEqual(self.git_commands(), [])

        # An install may omit the worktree, but a supplied path must be absolute.
        for index, bad_wt in enumerate(('', 'relative/worktree', 123)):
            with self.subTest(bad_wt=bad_wt):
                p = self._write_install('a' * 40 + '-' + f'{index:032x}', 'queued', bad_wt)
                result, _ = self._run_remove('task', apply=True)
                p.unlink()
                self.assertIsInstance(result, ValueError)
                self.assertIn('malformed', str(result))
                self.assertEqual(self.git_commands(), [])

        # Live terminal with relative worktreePath fails closed.
        self.orca_result = {
            'truncated': False, 'totalCount': 1, 'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [{'handle': 'term_rel', 'connected': True, 'worktreePath': 'relative/path'}],
        }
        result, _ = self._run_remove('task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('malformed', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_unknown_release_job_state_fails_closed(self):
        dest = self.wt / 'task'
        dest.mkdir()
        self._write_install('a' * 40 + '-' + '7' * 32, 'runnning', str(dest))
        result, _ = self._run_remove('task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('malformed', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_contradictory_disconnected_terminal_fails_closed(self):
        dest = self.wt / 'task'
        dest.mkdir()
        self.orca_result = {
            'truncated': False, 'totalCount': 1, 'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [{
                'handle': 'term_weird', 'connected': False, 'ptyId': None, 'incarnationId': None,
                'writable': True, 'verdict': 'live', 'worktreePath': str(dest),
            }],
        }
        result, _ = self._run_remove('task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('contradictory disconnected', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_symlink_holder_path_matches_canonical_worktree(self):
        dest = self.wt / 'sym-target'
        dest.mkdir()
        alias = self.home / 'alias-to-worktree'
        alias.symlink_to(dest)
        self._write_install('b' * 40 + '-' + '8' * 32, 'queued', str(alias))
        result, _ = self._run_remove('sym-target', apply=False)
        self.assertIsInstance(result, ValueError)
        self.assertIn('b' * 40 + '-' + '8' * 32, str(result))
        self.assertEqual(self.git_commands(), [])

    def test_late_pod_objective_opened_during_orca_read_is_caught_before_git_remove(self):
        dest = self.wt / 'late-pod-task'
        dest.mkdir()
        empty_pod = (0, json.dumps({'schema': 'pod-objectives/v1', 'objectives': []}))
        late_pod = (0, json.dumps({
            'schema': 'pod-objectives/v1',
            'objectives': [{
                'objective': 'issue-9999', 'repository': f'{c.GITHUB_USER}/demo', 'worktree': str(dest),
                'branch': 'orca/late-pod-task', 'run': 'run_9999', 'pr': None, 'target': 'main',
                'opened': '2026-12-16T10:00:00Z', 'unaccepted': [],
            }],
        }))
        orca_calls = 0

        def orca_with_late_pod():
            nonlocal orca_calls
            orca_calls += 1
            if orca_calls == 2:
                # During apply's locked Orca read, a Pod objective opens on dest.
                self.pod_reply = late_pod
            return {
                'truncated': False, 'totalCount': 0, 'nextCursor': None,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'terminals': [],
            }

        self.pod_reply = empty_pod
        self.orca_result = orca_with_late_pod
        result, _ = self._run_remove('late-pod-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('issue-9999', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_late_terminal_opened_during_final_pod_check_is_caught_before_git_remove(self):
        dest = self.wt / 'late-term-task'
        dest.mkdir()
        empty_pod = (0, json.dumps({'schema': 'pod-objectives/v1', 'objectives': []}))
        pod_calls = 0

        def pod_with_late_terminal(env=None):
            nonlocal pod_calls
            pod_calls += 1
            if pod_calls == 3:
                # During apply's final Pod recheck, a live terminal opens in dest.
                self.orca_result = {
                    'truncated': False, 'totalCount': 1, 'nextCursor': None,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    'terminals': [{
                        'handle': 'term_late', 'connected': True, 'orphaned': False,
                        'worktreePath': str(dest), 'tabId': 'tab_l', 'leafId': 'leaf_l',
                    }],
                }
            return empty_pod

        self.pod_reply = pod_with_late_terminal
        result, _ = self._run_remove('late-term-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('term_late', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_duplicate_json_keys_in_release_job_and_truncated_disconnected_row_fail_closed(self):
        dest = self.wt / 'strict-task'
        dest.mkdir()
        install_dir = self.var / 'release-jobs' / 'install'
        install_dir.mkdir(parents=True)
        dup_path = install_dir / 'dup.json'
        dup_path.write_text(
            '{"id":"' + 'a' * 40 + '-' + '1' * 32 + '","kind":"install","state":"queued","state":"passed",'
            '"worktree":"' + str(dest) + '"}',
            encoding='utf-8',
        )
        result, _ = self._run_remove('strict-task', apply=False)
        dup_path.unlink()
        self.assertIsInstance(result, ValueError)
        self.assertIn('Release job record', str(result))

        self.orca_result = {
            'truncated': False, 'totalCount': 1, 'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [{'handle': 'term_trunc', 'connected': False}],
        }
        result, _ = self._run_remove('strict-task', apply=False)
        self.assertIsInstance(result, ValueError)
        self.assertIn('contradictory disconnected', str(result))

    def test_restored_processless_terminal_with_empty_worktree_path_is_skipped(self):
        dest = self.wt / 'free-with-restored'
        dest.mkdir()
        self.orca_result = {
            'truncated': False, 'totalCount': 1, 'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [{
                'handle': 'term_restored_empty', 'connected': False,
                'ptyId': None, 'incarnationId': None, 'writable': False, 'verdict': 'exited',
                'worktreePath': '',
            }],
        }
        plan_rc, plan_out = self._run_remove('free-with-restored', apply=False)
        self.assertEqual(plan_rc, 0, plan_out)
        self.assertIn('PLAN:', plan_out)

    def test_unreadable_job_record_fails_closed(self):
        dest = self.wt / 'task'
        dest.mkdir()
        bad_dir = self.var / 'release-jobs' / 'install'
        bad_dir.mkdir(parents=True)
        (bad_dir / 'corrupt.json').write_text('{not valid json', encoding='utf-8')
        result, _ = self._run_remove('task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('Release job record', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_unreadable_pod_status_or_problem_row_fails_closed(self):
        dest = self.wt / 'task'
        dest.mkdir()
        cases = (
            ('nonzero exit', (1, '')),
            ('invalid json', (0, '{bad')),
            ('problem row', (0, json.dumps({
                'schema': 'pod-objectives/v1',
                'objectives': [{'objective': 'issue-99', 'repository': f'{c.GITHUB_USER}--demo', 'problem': 'log_corrupt'}],
            }))),
        )
        for label, reply in cases:
            with self.subTest(label=label):
                self.pod_reply = reply
                result, _ = self._run_remove('task', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertIn('Pod', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_unreadable_or_incomplete_orca_terminal_list_fails_closed(self):
        dest = self.wt / 'task'
        dest.mkdir()
        cases = (
            ('orca error', ValueError('Orca terminal list could not be read; no worktree was removed.')),
            ('truncated', {
                'truncated': True, 'totalCount': 0, 'nextCursor': None,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'terminals': [],
            }),
            ('count mismatch', {
                'truncated': False, 'totalCount': 2, 'nextCursor': None,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'terminals': [],
            }),
        )
        for label, reply in cases:
            with self.subTest(label=label):
                self.orca_result = reply
                result, _ = self._run_remove('task', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertIn('Orca terminal list', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_free_worktree_still_plans_and_removes(self):
        dest = self.wt / 'free-task'
        dest.mkdir()
        other = self.wt / 'other-task'
        other.mkdir()
        # Finished release job on this worktree + pending job on another worktree
        self._write_install('d' * 40 + '-' + '4' * 32, 'passed', str(dest))
        self._write_install('e' * 40 + '-' + '5' * 32, 'running', str(other))
        # Open Pod objective on another worktree
        self.pod_reply = (0, json.dumps({
            'schema': 'pod-objectives/v1',
            'objectives': [{
                'objective': 'issue-200', 'repository': f'{c.GITHUB_USER}/demo', 'worktree': str(other),
                'branch': 'orca/other-task', 'run': 'run_200', 'pr': None, 'target': 'main',
                'opened': '2026-12-15T10:00:00Z', 'unaccepted': [],
            }],
        }))
        # Live terminal on another worktree + processless disconnected terminal on dest
        self.orca_result = {
            'truncated': False, 'totalCount': 2, 'nextCursor': None,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'terminals': [
                {'handle': 'term_other', 'connected': True, 'orphaned': False,
                 'worktreePath': str(other), 'tabId': 'tab_o', 'leafId': 'leaf_o'},
                {'handle': 'term_dead', 'connected': False, 'ptyId': None, 'incarnationId': None,
                 'writable': False, 'verdict': 'exited', 'worktreePath': str(dest)},
            ],
        }
        self.cwd_map = {'term_other': [{'pane': 'tab_o:leaf_o', 'cwd': str(other)}]}
        plan_rc, plan_out = self._run_remove('free-task', apply=False)
        self.assertEqual(plan_rc, 0, plan_out)
        self.assertIn('PLAN:', plan_out)
        self.assertEqual(self.git_commands(), [])

        apply_rc, apply_out = self._run_remove('free-task', apply=True)
        self.assertEqual(apply_rc, 0, apply_out)
        self.assertEqual(self.git_commands(), [[
            'git', '-C', str(self.root), 'worktree', 'remove', str(dest)]])

    def test_live_orca_chat_agent_refuses_plan_and_apply_and_names_session(self):
        dest = self.wt / 'chat-task'
        dest.mkdir()
        for state in ('working', 'blocked', 'waiting', 'done'):
            with self.subTest(state=state):
                self.agent_result = {
                    'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    'agents': [{
                        'orcaSessionId': f'sess-chat-{state}',
                        'kind': 'chat',
                        'agent': 'claude',
                        'state': state,
                        'worktreeId': f'repo-1::{dest}',
                        'hostId': 'local',
                    }],
                }
                for apply in (False, True):
                    result, _ = self._run_remove('chat-task', apply=apply)
                    self.assertIsInstance(result, ValueError)
                    self.assertIn(f'sess-chat-{state}', str(result))
                    self.assertIn('chat', str(result))
                    self.assertEqual(self.git_commands(), [])

    def test_active_non_done_terminal_agent_in_agent_list_refuses_even_without_terminal_row(self):
        dest = self.wt / 'active-term-agent'
        dest.mkdir()
        self.agent_result = {
            'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'agents': [{
                'orcaSessionId': 'sess-term-working',
                'kind': 'terminal',
                'agent': 'codex',
                'state': 'working',
                'worktreeId': f'repo-1::{dest}',
                'hostId': 'local',
            }],
        }
        result, _ = self._run_remove('active-term-agent', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('sess-term-working', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_done_terminal_sidebar_row_and_remote_chat_do_not_block_free_worktree(self):
        dest = self.wt / 'free-chat-check'
        dest.mkdir()
        other = self.wt / 'other-chat-check'
        other.mkdir()
        self.agent_result = {
            'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'agents': [
                {
                    'orcaSessionId': 'sess-term-done',
                    'kind': 'terminal',
                    'agent': 'codex',
                    'state': 'done',
                    'worktreeId': f'repo-1::{dest}',
                    'hostId': 'local',
                },
                {
                    'orcaSessionId': 'sess-chat-other',
                    'kind': 'chat',
                    'agent': 'claude',
                    'state': 'working',
                    'worktreeId': f'repo-1::{other}',
                    'hostId': 'local',
                },
                {
                    'orcaSessionId': 'sess-chat-global',
                    'kind': 'chat',
                    'agent': 'claude',
                    'state': 'working',
                    'worktreeId': None,
                    'hostId': 'local',
                },
                {
                    'orcaSessionId': 'sess-chat-remote',
                    'kind': 'chat',
                    'agent': 'claude',
                    'state': 'working',
                    'worktreeId': f'repo-1::{dest}',
                    'hostId': 'remote-1',
                },
                {
                    'orcaSessionId': 'sess-folder-done',
                    'kind': 'terminal',
                    'agent': 'antigravity',
                    'state': 'done',
                    'worktreeId': 'folder-1::/home/j3w1/.local/share/ce-dev-analysts::workspace:abc',
                    'hostId': 'local',
                },
            ],
        }
        apply_rc, apply_out = self._run_remove('free-chat-check', apply=True)
        self.assertEqual(apply_rc, 0, apply_out)
        self.assertEqual(self.git_commands(), [[
            'git', '-C', str(self.root), 'worktree', 'remove', str(dest)]])

    def test_chat_agent_matching_symlink_alias_refuses(self):
        dest = self.wt / 'chat-sym'
        dest.mkdir()
        alias = self.home / 'chat-alias'
        alias.symlink_to(dest)
        self.agent_result = {
            'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'agents': [{
                'orcaSessionId': 'sess-chat-sym',
                'kind': 'chat',
                'agent': 'claude',
                'state': 'working',
                'worktreeId': f'repo-1::{alias}',
                'hostId': 'local',
            }],
        }
        result, _ = self._run_remove('chat-sym', apply=False)
        self.assertIsInstance(result, ValueError)
        self.assertIn('sess-chat-sym', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_late_chat_agent_opened_during_final_terminal_read_is_caught_before_git_remove(self):
        dest = self.wt / 'late-chat-task'
        dest.mkdir()
        orca_calls = 0

        def orca_with_late_chat():
            nonlocal orca_calls
            orca_calls += 1
            if orca_calls == 3:
                self.agent_result = {
                    'truncated': False,
                    'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                    'agents': [{
                        'orcaSessionId': 'sess-chat-late',
                        'kind': 'chat',
                        'agent': 'claude',
                        'state': 'working',
                        'worktreeId': f'repo-1::{dest}',
                        'hostId': 'local',
                    }],
                }
            return {
                'truncated': False, 'totalCount': 0, 'nextCursor': None,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'terminals': [],
            }

        self.orca_result = orca_with_late_chat
        result, _ = self._run_remove('late-chat-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('sess-chat-late', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_unreadable_incomplete_or_malformed_orca_agent_list_fails_closed(self):
        dest = self.wt / 'bad-agent-list'
        dest.mkdir()
        cases = (
            ('orca error', ValueError('Orca agent list could not be read; no worktree was removed.')),
            ('truncated', {
                'truncated': True,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [],
            }),
            ('missing local scope', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['local']},
                'agents': [],
            }),
            ('hasMore true', {
                'truncated': False,
                'hasMore': True,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [],
            }),
            ('partial host errors', {
                'truncated': False,
                'partialHostErrors': [{'hostId': 'local', 'error': 'timeout'}],
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [],
            }),
            ('malformed row', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': ['not-a-dict'],
            }),
            ('missing hostId', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [{
                    'orcaSessionId': 'sess-1', 'kind': 'chat', 'state': 'working',
                    'worktreeId': f'repo-1::{dest}',
                }],
            }),
            ('unknown state', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [{
                    'orcaSessionId': 'sess-1', 'kind': 'chat', 'state': 'sleeping',
                    'worktreeId': f'repo-1::{dest}', 'hostId': 'local',
                }],
            }),
            ('relative worktreeId', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [{
                    'orcaSessionId': 'sess-1', 'kind': 'chat', 'state': 'working',
                    'worktreeId': 'repo-1::relative/path', 'hostId': 'local',
                }],
            }),
            ('missing worktree identity keys', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [{
                    'orcaSessionId': 'sess-no-wt', 'kind': 'chat', 'state': 'working',
                    'hostId': 'local',
                }],
            }),
            ('missing separator in worktreeId', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [{
                    'orcaSessionId': 'sess-1', 'kind': 'chat', 'state': 'working',
                    'worktreeId': str(dest), 'hostId': 'local',
                }],
            }),
            ('duplicate session id', {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [
                    {'orcaSessionId': 'sess-dup', 'kind': 'chat', 'state': 'done',
                     'worktreeId': f'repo-1::{self.wt}/a', 'hostId': 'local'},
                    {'orcaSessionId': 'sess-dup', 'kind': 'chat', 'state': 'done',
                     'worktreeId': f'repo-1::{self.wt}/b', 'hostId': 'local'},
                ],
            }),
        )
        for label, reply in cases:
            with self.subTest(label=label):
                self.agent_result = reply
                result, _ = self._run_remove('bad-agent-list', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertIn('Orca agent list', str(result))
                self.assertEqual(self.git_commands(), [])

    def _repeated_session(self, *paths, **first):
        """Agent list of one done terminal session listed once per path, as Orca shows it after a restart (#1000)."""
        rows = [{
            'orcaSessionId': 'sess-ghost', 'kind': 'terminal', 'agent': 'claude', 'state': 'done',
            'paneKey': f'tab-{index}:leaf-{index}', 'worktreeId': f'repo-1::{path}', 'hostId': 'local',
        } for index, path in enumerate(paths)]
        rows[0].update(first)
        return {
            'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'agents': rows,
        }

    def test_repeated_session_on_one_worktree_leaves_other_worktrees_removable(self):
        dest = self.wt / 'free-of-ghost'
        dest.mkdir()
        ghost = self.wt / 'ghost'
        self.agent_result = self._repeated_session(ghost, ghost)
        rc, out = self._run_remove('free-of-ghost', apply=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.git_commands(), [[
            'git', '-C', str(self.root), 'worktree', 'remove', str(dest)]])

    def test_repeated_session_still_protects_the_worktree_it_names(self):
        # Every row is a done terminal agent, which on its own would not hold the worktree.
        dest = self.wt / 'ghost-home'
        dest.mkdir()
        alias = self.home / 'ghost-alias'
        alias.symlink_to(dest)
        for label, second in (('same path', dest), ('symlink alias', alias)):
            with self.subTest(label=label):
                self.agent_result = self._repeated_session(dest, second)
                result, _ = self._run_remove('ghost-home', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertIn('finished Orca session sess-ghost (listed more than once)', str(result))
                self.assertIn('once Orca no longer lists that session more than once', str(result))
                self.assertNotIn('End the holder first', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_repeated_session_with_a_live_row_is_named_once_and_must_be_ended(self):
        dest = self.wt / 'half-ghost'
        dest.mkdir()
        for states in (('working', 'done'), ('done', 'working'), ('working', 'working')):
            with self.subTest(states=states):
                reply = self._repeated_session(dest, dest)
                for row, state in zip(reply['agents'], states):
                    row['state'] = state
                self.agent_result = reply
                result, _ = self._run_remove('half-ghost', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertEqual(str(result).count('live Orca terminal agent sess-ghost (claude, working)'), 1)
                self.assertNotIn('listed more than once', str(result))
                self.assertIn('End the holder first', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_repeated_session_without_one_agreed_worktree_refuses_every_removal(self):
        dest = self.wt / 'unrelated'
        dest.mkdir()
        a, b = self.wt / 'a', self.wt / 'b'
        cases = (
            ('two worktrees', self._repeated_session(a, b)),
            ('third row differs', self._repeated_session(a, a, b)),
            ('one row names two worktrees', self._repeated_session(a, a, worktreePath=str(b))),
            ('one row names none', self._repeated_session(a, a, worktreeId=None)),
        )
        for label, reply in cases:
            with self.subTest(label=label):
                self.agent_result = reply
                result, _ = self._run_remove('unrelated', apply=True)
                self.assertIsInstance(result, ValueError)
                self.assertIn('duplicate local session', str(result))
                self.assertEqual(self.git_commands(), [])

    def test_run_orca_agents_command_and_duplicate_key_fail_closed(self):
        m = self.mod
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout='{"ok": true, "ok": false, "result": {"agents": []}}',
                stderr='',
            )

        with patch('om_orca_names.local_orca_env', return_value={}), \
             patch('subprocess.run', side_effect=fake_run):
            with self.assertRaisesRegex(ValueError, 'invalid JSON'):
                m._run_orca_agents()
        self.assertEqual(seen, [['orca-ide', 'agent', 'list', '--environment', 'local', '--json']])

    def _pod_checkout_lock_path(self, dest: pathlib.Path, state_home: pathlib.Path | None = None) -> pathlib.Path:
        import hashlib
        base = (self.home / '.local/state/pod') if state_home is None else state_home
        key = hashlib.sha256(os.fsencode(dest.resolve())).hexdigest()
        return base / 'run-locks' / f'checkout-{key}.lock'

    def test_pod_checkout_lock_held_refuses_apply_for_canonical_and_alt_state_homes(self):
        import fcntl

        dest = self.wt / 'pod-locked-task'
        dest.mkdir()
        canon_lock = self._pod_checkout_lock_path(dest)
        canon_lock.parent.mkdir(parents=True, exist_ok=True)
        with open(canon_lock, 'w+', encoding='utf-8') as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result, _ = self._run_remove('pod-locked-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('checkout lock', str(result))
        self.assertEqual(self.git_commands(), [])

        alt_state = self.home / 'alt-pod-state'
        alt_lock = self._pod_checkout_lock_path(dest, alt_state)
        alt_lock.parent.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {'POD_STATE_HOME': str(alt_state)}), \
             open(alt_lock, 'w+', encoding='utf-8') as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result, _ = self._run_remove('pod-locked-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('checkout lock', str(result))
        self.assertEqual(self.git_commands(), [])

        xdg_state = self.home / 'alt-xdg-state'
        xdg_lock = self._pod_checkout_lock_path(dest, xdg_state / 'pod')
        xdg_lock.parent.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {'XDG_STATE_HOME': str(xdg_state)}), \
             open(xdg_lock, 'w+', encoding='utf-8') as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result, _ = self._run_remove('pod-locked-task', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('checkout lock', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_pod_checkout_lock_is_held_through_last_orca_read_and_git_remove(self):
        import fcntl

        dest = self.wt / 'pod-lock-window'
        dest.mkdir()
        lock_path = self._pod_checkout_lock_path(dest)
        observed = {'orca_call_3_locked': False, 'agent_call_3_locked': False, 'git_remove_locked': False}

        def is_locked() -> bool:
            if not lock_path.exists():
                return False
            with open(lock_path, 'r+b') as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(probe, fcntl.LOCK_UN)
                return False

        orca_calls = 0

        def orca_probe():
            nonlocal orca_calls
            orca_calls += 1
            if orca_calls == 3:
                observed['orca_call_3_locked'] = is_locked()
            return {
                'truncated': False, 'totalCount': 0, 'nextCursor': None,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'terminals': [],
            }

        agent_calls = 0

        def agent_probe():
            nonlocal agent_calls
            agent_calls += 1
            if agent_calls == 3:
                observed['agent_call_3_locked'] = is_locked()
            return {
                'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                'agents': [],
            }

        orig_execute = self.mod.execute

        def spy_execute(cmd):
            observed['git_remove_locked'] = is_locked()
            return orig_execute(cmd)

        self.orca_result = orca_probe
        self.agent_result = agent_probe
        with patch.object(self.mod, 'execute', side_effect=spy_execute):
            rc, out = self._run_remove('pod-lock-window', apply=True)
        self.assertEqual(rc, 0, out)
        self.assertTrue(observed['orca_call_3_locked'])
        self.assertTrue(observed['agent_call_3_locked'])
        self.assertTrue(observed['git_remove_locked'])
        self.assertFalse(is_locked())

    def test_symlinked_pod_checkout_lock_fails_closed(self):
        dest = self.wt / 'pod-lock-sym'
        dest.mkdir()
        lock_path = self._pod_checkout_lock_path(dest)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        target = self.home / 'outside-lock'
        target.write_text('', encoding='utf-8')
        lock_path.symlink_to(target)
        result, _ = self._run_remove('pod-lock-sym', apply=True)
        self.assertIsInstance(result, ValueError)
        self.assertIn('Pod checkout lock', str(result))
        self.assertEqual(self.git_commands(), [])

    def test_pod_checkout_lock_ancestor_symlink_alias_does_not_self_lock(self):
        dest = self.wt / 'pod-lock-alias'
        dest.mkdir()
        canonical_parent = self.home / '.local/state'
        canonical_parent.mkdir(parents=True, exist_ok=True)
        ancestor_alias = self.home / 'state-alias'
        ancestor_alias.symlink_to(canonical_parent)
        for env_override in (
            {'POD_STATE_HOME': str(ancestor_alias / 'pod')},
            {'XDG_STATE_HOME': str(ancestor_alias)},
        ):
            with self.subTest(env_override=env_override), patch.dict(os.environ, env_override):
                rc, out = self._run_remove('pod-lock-alias', apply=True)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.git_commands(), [[
                    'git', '-C', str(self.root), 'worktree', 'remove', str(dest)]])


class CheckIssueOverlapGithubUserTests(unittest.TestCase):
    def test_check_issue_overlap_queries_github_user_repo_never_linux_or_upstream(self):
        import om_core as c
        import om_priority
        import om_start_ready
        import om_work_overlap

        issue_row = {'state': 'OPEN', 'labels': [], 'body': 'Touches: `kit/lib/foo.py`'}
        fake_roots = (pathlib.Path('/nonexistent/dev/os'), pathlib.Path('/nonexistent/worktrees/os'))
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                patch.object(om_priority, 'read_issue', return_value=issue_row) as read_issue, \
                patch.object(om_start_ready, '_list_open_github_issues', return_value=[]) as list_open, \
                patch.object(om_worktree, 'roots', return_value=fake_roots), \
                patch.object(om_work_overlap, 'open_task_paths', return_value=[]):
            om_worktree._check_issue_overlap('os', 'issue-42')
        read_issue.assert_called_once_with('alex-dev/os', 42)
        self.assertEqual(list_open.call_args.args[0].repo_slug, 'alex-dev/os')

    def test_check_issue_overlap_parity_when_linux_and_github_names_match(self):
        import om_core as c
        import om_priority

        issue_row = {'state': 'OPEN', 'labels': [], 'body': ''}
        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'), \
                patch.object(om_priority, 'read_issue', return_value=issue_row) as read_issue:
            om_worktree._check_issue_overlap('os', 'issue-42')
        read_issue.assert_called_once_with('j3w1/os', 42)


if __name__ == '__main__':
    unittest.main()
