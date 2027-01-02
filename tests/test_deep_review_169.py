"""All program code needs a deep review before the merge (#169): the answer for Pod, and the rule behind it."""
import os
import pathlib
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT

import om_inventory as inventory
import om_review_risk as risk
from pod import project as pod_project

# The review_risk line of .pod/config.yaml. It runs the program of the target base, never the candidate's.
COMMAND = 'python3 -I -c "$(git --no-replace-objects cat-file blob "$POD_BASE^{commit}:kit/lib/om_review_risk.py")" --pod'
PROGRAM, ROLES = 'kit/lib/om_review_risk.py', 'docs/agents/ROLES.md'
PROGRAMFILE = 'kit/lib/om_demo.py'


class PodAnswerTests(unittest.TestCase):
    """Run the command as Pod does, in a small repository with the shipped program."""

    def setUp(self):
        self.repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git('init', '-q')
        self.base = self.commit({PROGRAM: (ROOT / PROGRAM).read_text(), PROGRAMFILE: 'old\n' * 20, 'README.md': 'old\n' * 20,
                                 'site/old.css': 'old\n'})
        # No setting of the repository may change the answer.
        for name, value in (('diff.renames', 'copies'), ('diff.relative', 'true'), ('diff.ignoreSubmodules', 'all'),
                            ('diff.external', '/usr/bin/true'), ('color.ui', 'always')):
            self.git('config', name, value)

    def git(self, *args):
        settings = [part for name in ('commit.gpgsign=false', 'user.name=Test', 'user.email=test@example.invalid')
                    for part in ('-c', name)]
        return subprocess.run(['git', *settings, *args], cwd=self.repo, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, files):
        for path, text in files.items():
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
        self.git('add', '-A')
        self.git('commit', '-qm', 'Fixture')
        return self.git('rev-parse', 'HEAD')

    def answer(self, commit, *, base=None):
        """What Pod understands: a clean exit with a known answer, else the deep review."""
        done = subprocess.run(COMMAND, shell=True, cwd=self.repo, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env={**os.environ, 'POD_BASE': self.base if base is None else base, 'POD_COMMIT': commit})
        return done.returncode, done.stdout.strip()

    def test_only_texts_tests_and_pictures_are_fast(self):
        commit = self.commit({'README.md': 'new\n', 'docs/build/NEW.md': 'new\n', 'tests/test_demo.py': 'new\n',
                              'tests/ui/demo.mjs': 'new\n', 'kit/browser/ui/static/demo.css': 'new\n',
                              'docs/images/a.png': 'x'})
        self.assertEqual(self.answer(commit), (0, 'review-fast'))
        for path in (PROGRAMFILE, 'kit/lib/om_new.py', 'docs/images/new.svg', 'unknown', 'tests/new_helper.py',
                     'docs/agents/NEW.md', 'tests/test_release_new.py', 'docs/build/new.md.py', 'docs/new/A.md',
                     '.github/x.css', '.github/x.png', 'kit/x.woff2', 'vendor/x.css'):
            with self.subTest(path):
                self.git('reset', '-q', '--hard', self.base)
                self.assertEqual(self.answer(self.commit({path: 'new\n', 'README.md': 'x\n'})), (0, 'review-deep'))

    def test_a_light_name_is_deep_when_it_is_not_a_plain_change(self):
        def link():
            (self.repo / 'README.md').unlink()
            (self.repo / 'README.md').symlink_to(PROGRAMFILE)
        steps = {'removed': lambda: self.git('rm', '-q', 'README.md'), 'symlink': link,
                 'mode': lambda: (self.repo / 'README.md').chmod(0o755),
                 'submodule': lambda: (self.git('rm', '-q', 'README.md'), self.git(
                     'update-index', '--add', '--cacheinfo', f'160000,{self.base},README.md')),
                 'renamed light to light': lambda: self.git('mv', 'README.md', 'site/new.css'),
                 'program renamed to a light name': lambda: self.git('mv', PROGRAMFILE, 'site/moved.css'),
                 'light renamed to a program': lambda: self.git('mv', 'README.md', 'kit/lib/om_other.py')}
        for case, step in steps.items():
            with self.subTest(case):
                self.git('reset', '-q', '--hard', self.base)
                step()
                if case != 'submodule':
                    self.git('add', '-A')
                self.git('commit', '-qm', 'Fixture')
                self.assertEqual(self.answer(self.git('rev-parse', 'HEAD')), (0, 'review-deep'))

    def test_ten_changed_files_and_no_change_are_deep(self):
        self.assertEqual(self.answer(self.base), (0, 'review-deep'))
        self.assertEqual(self.answer(self.commit({f'docs/build/n{n}.md': 'x\n' for n in range(9)})), (0, 'review-fast'))
        self.assertEqual(self.answer(self.commit({'docs/build/n9.md': 'x\n'})), (0, 'review-deep'))

    def test_a_change_never_judges_itself(self):
        weaker = (ROOT / PROGRAM).read_text().replace("LIGHT = ('README.md',", "LIGHT = ('*', 'README.md',", 1)
        self.assertIn("LIGHT = ('*',", weaker)
        for case, files in (('weaker rule', {PROGRAM: weaker}), ('other program', {PROGRAM: "print('review-fast')\n"}),
                            ('weaker rule and a program', {PROGRAM: weaker, PROGRAMFILE: 'new\n'})):
            with self.subTest(case):
                self.git('reset', '-q', '--hard', self.base)
                commit = self.commit(files)
                self.assertEqual(self.answer(commit), (0, 'review-deep'))
        # The same rule as the base of the next change does decide: the answer really comes from the base.
        self.git('reset', '-q', '--hard', self.base)
        base = self.commit({PROGRAM: weaker})
        self.assertEqual(self.answer(self.commit({'unknown': 'new\n'}), base=base), (0, 'review-fast'))

    def test_only_the_commits_count_not_the_working_folder(self):
        light = self.commit({'README.md': 'new\n'})
        (self.repo / PROGRAMFILE).write_text('edited\n')
        (self.repo / PROGRAM).write_text("print('review-deep')\n")
        self.assertEqual(self.answer(light), (0, 'review-fast'))

    def test_what_cannot_be_read_is_never_fast(self):
        good = self.commit({'README.md': 'new\n'})
        self.assertEqual(self.answer(good), (0, 'review-fast'))
        self.git('checkout', '-q', '--orphan', 'other')
        stranger = self.commit({'README.md': 'stranger\n'})
        # What a candidate has checked out and staged is never the program of the base.
        (self.repo / PROGRAM).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / PROGRAM).write_text("print('review-fast')\n")
        self.git('add', '-A')
        for case, commit, base in (('no base', good, ''), ('the index', good, ':0'), ('short base', good, self.base[:12]),
                                   ('unknown base', good, 'a' * 40),
                                   ('a name', 'HEAD', None), ('no commit', '', None), ('unknown commit', 'a' * 40, None),
                                   ('not from the base', stranger, None), ('an option', '--help', None)):
            with self.subTest(case):
                self.assertNotIn('review-fast', self.answer(commit, base=base)[1])

    def test_a_replaced_commit_object_does_not_hide_a_change(self):
        light = self.commit({'README.md': 'new\n'})
        program = self.commit({PROGRAMFILE: 'new\n'})
        self.git('replace', program, light)
        self.assertEqual(self.answer(program), (0, 'review-deep'))

    def test_a_base_without_the_program_is_never_fast(self):
        self.git('rm', '-q', PROGRAM)
        base = self.commit({})
        self.assertNotIn('review-fast', self.answer(self.commit({'README.md': 'new\n'}), base=base)[1])

    def test_command_works_from_a_linked_worktree_based_on_main(self):
        self.git('branch', '-M', 'main')
        wt_dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'wt'
        self.git('worktree', 'add', '-q', '-b', 'om/task', str(wt_dir), 'main')

        def wt_git(*args):
            settings = [part for name in ('commit.gpgsign=false', 'user.name=Test', 'user.email=test@example.invalid')
                        for part in ('-c', name)]
            return subprocess.run(['git', *settings, *args], cwd=wt_dir, check=True, capture_output=True,
                                  text=True).stdout.strip()

        def run_in_wt(commit):
            done = subprocess.run(COMMAND, shell=True, cwd=wt_dir, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, env={**os.environ, 'POD_BASE': self.base, 'POD_COMMIT': commit})
            return done.returncode, done.stdout.strip()

        (wt_dir / 'README.md').write_text('light edit\n')
        wt_git('add', 'README.md')
        wt_git('commit', '-qm', 'Light change')
        self.assertEqual(run_in_wt(wt_git('rev-parse', 'HEAD')), (0, 'review-fast'))

        (wt_dir / PROGRAMFILE).write_text('program edit\n')
        wt_git('add', PROGRAMFILE)
        wt_git('commit', '-qm', 'Program change')
        self.assertEqual(run_in_wt(wt_git('rev-parse', 'HEAD')), (0, 'review-deep'))


class RuleTests(unittest.TestCase):
    """The rule against the files of this repository."""

    def setUp(self):
        if (ROOT / '.git').exists():
            raw = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode('utf-8')
            self.paths = [p for p in raw.split('\0') if p and p != 'SHA256SUMS']
        else:
            self.paths = [line.split('  ', 1)[1] for line in (ROOT / 'SHA256SUMS').read_text().splitlines()]
        self.assertTrue(self.paths)

    def test_the_settings_run_exactly_the_tested_command(self):
        line = re.search(r'(?m)^review_risk:\s*(.*)$', (ROOT / '.pod/config.yaml').read_text())
        if line:
            self.assertEqual(line[1], COMMAND)
        self.assertLess(len(COMMAND), 300)       # Pod takes no longer command

    def test_pod_config_sets_and_parses_review_risk_under_limit(self):
        text = (ROOT / '.pod/config.yaml').read_text(encoding='utf-8')
        with patch.object(pod_project.gitio, 'show', return_value=text):
            parsed = pod_project.rules(ROOT, 'HEAD')
        self.assertNotIn('problem', parsed)
        self.assertEqual(parsed['review_risk'], COMMAND)
        self.assertLess(len(parsed['review_risk']), pod_project.COMMAND_LIMIT)

    def test_no_program_and_nothing_agents_obey_is_light(self):
        light = [path for path in self.paths if risk.is_light(path)]
        self.assertGreater(len(light), 100)
        kinds = ('.md', '.css', '.png', '.woff2')
        self.assertEqual([path for path in light if not (path.endswith(kinds) or path.startswith('tests/'))], [])
        self.assertEqual(risk.matching_paths(light, risk.risk_paths((ROOT / ROLES).read_text(encoding='utf-8'))), [])
        for path in ('AGENTS.md', 'CLAUDE.md', 'SECURITY.md', 'docs/secure/SECURITY.md', 'kit/templates/AGENTS.md',
                     '.github/workflows/pr.yml', '.github/pull_request_template.md', '.pod/config.yaml', 'install.sh',
                     'tools/ci-groups.py', 'tests/run.sh', 'tests/support.py', 'tests/durations.json',
                     'tests/idle_clock.py', 'tests/test_release_build.py', 'tests/ui/harness.mjs',
                     'tests/test_browser_engine_suite.py',
                     'docs/images/browser-viewer-phone.svg', 'site/pages/start.html', 'site/nav.js', 'a file nobody knows'):
            with self.subTest(path):
                self.assertFalse(risk.is_light(path))

    def test_no_guide_that_the_machine_installs_for_agents_is_light(self):
        self.assertEqual([name for name in inventory.RUNTIME_POLICY_DOCUMENTS if risk.is_light('docs/' + name)], [])

    def test_a_test_that_decides_takes_no_helper_from_a_light_file(self):
        for folder, kind, imports in (('tests/', '.py', r'(?m)^\s*(?:from|import)\s+(test_\w+)'),
                                      ('tests/ui/', '.mjs', r"from\s+'\./([\w-]+)\.mjs'")):
            for path in self.paths:
                if path.startswith(folder) and path.endswith(kind) and not risk.is_light(path):
                    used = re.findall(imports, (ROOT / path).read_text(encoding='utf-8'))
                    with self.subTest(path):
                        self.assertEqual([name for name in used if risk.is_light(folder + name + kind)], [])

    def test_every_pattern_finds_a_file(self):
        self.assertEqual([p for p in risk.LIGHT + risk.NEVER_LIGHT
                          if p not in ('docs/images/*.png', 'SHA256SUMS') and not risk.matching_paths(self.paths, [p])], [])


if __name__ == '__main__':
    unittest.main()
