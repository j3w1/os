"""Protected files need a deep review before the merge (#169): the answer for Pod, and the list behind it."""
import ast
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT

import ce_review_risk as risk

# The review_risk line of .pod/config.yaml. It runs the program of the target base, never the candidate's.
COMMAND = 'python3 -I -c "$(git --no-replace-objects cat-file blob "$POD_BASE:kit/lib/ce_review_risk.py")" --pod'
PROGRAM, ROLES = 'kit/lib/ce_review_risk.py', 'docs/agents/ROLES.md'
LISTED = 'kit/lib/ce_kit.py'                     # on the list, and not a risk path of ROLES.md


class PodAnswerTests(unittest.TestCase):
    """Run the command as Pod does, in a small repository with the shipped program and lists."""

    def setUp(self):
        self.repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git('init', '-q')
        self.base = self.commit({path: (ROOT / path).read_text() for path in (PROGRAM, ROLES, risk.DEEP_PATHS)}
                                | {LISTED: 'old\n' * 20, 'README.md': 'old\n' * 20})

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

    def test_a_change_without_a_protected_file_is_fast(self):
        commit = self.commit({'README.md': 'new\n', 'kit/lib/ce_new.py': 'new\n'})
        self.assertEqual(self.answer(commit), (0, 'review-fast'))

    def test_a_protected_file_is_deep_when_changed_added_removed_or_renamed(self):
        added = 'kit/lib/ce_vault_brand_new.py'
        steps = {'changed': lambda: self.commit({LISTED: 'new\n'}), 'added': lambda: self.commit({added: 'new\n'}),
                 'removed': lambda: (self.git('rm', '-q', LISTED), self.commit({}))[1],
                 'renamed away': lambda: (self.git('mv', LISTED, 'kit/lib/other.py'), self.commit({}))[1],
                 'renamed onto': lambda: (self.git('mv', 'README.md', added), self.commit({}))[1],
                 'renamed away from ROLES.md': lambda: (self.git('mv', PROGRAM, 'kit/lib/other.py'), self.commit({}))[1],
                 'renamed onto the longer list':
                     lambda: ((self.repo / 'kit/templates').mkdir(),
                              self.git('mv', 'README.md', 'kit/templates/ce-pm-new.service'), self.commit({}))[-1],
                 'risk path of ROLES.md only': lambda: self.commit({'kit/lib/ce_firewall.py': 'new\n'}),
                 'changed, then something else':
                     lambda: (self.commit({LISTED: 'new\n'}), self.commit({'README.md': 'x\n'}))[1]}
        for case, step in steps.items():
            with self.subTest(case):
                self.git('reset', '-q', '--hard', self.base)
                self.assertEqual(self.answer(step()), (0, 'review-deep'))

    def test_ten_changed_files_are_deep(self):
        self.assertEqual(self.answer(self.commit({f'notes-{n}.md': 'x\n' for n in range(9)})), (0, 'review-fast'))
        self.assertEqual(self.answer(self.commit({'notes-9.md': 'x\n'})), (0, 'review-deep'))

    def test_a_change_never_judges_itself(self):
        weaker = (ROOT / risk.DEEP_PATHS).read_text().replace(LISTED + '\n', '')
        for case, files in (('shorter list', {risk.DEEP_PATHS: weaker}),
                            ('other program', {PROGRAM: "print('review-fast')\n"}),
                            ('other settings', {'.pod/config.yaml': 'schema: pod-project/v1\n'})):
            with self.subTest(case):
                self.git('reset', '-q', '--hard', self.base)
                self.assertEqual(self.answer(self.commit(files)), (0, 'review-deep'))
                self.assertEqual(self.answer(self.commit({LISTED: 'new\n'})), (0, 'review-deep'))

    def test_what_cannot_be_read_is_never_fast(self):
        good = self.commit({'README.md': 'new\n'})
        self.assertEqual(self.answer(good), (0, 'review-fast'))
        self.git('checkout', '-q', '--orphan', 'other')
        stranger = self.commit({'README.md': 'stranger\n'})
        for case, commit, base in (('no base', good, ''), ('short base', good, self.base[:12]),
                                   ('unknown base', good, 'a' * 40),
                                   ('a name', 'HEAD', None), ('no commit', '', None), ('unknown commit', 'a' * 40, None),
                                   ('not from the base', stranger, None), ('an option', '--help', None)):
            with self.subTest(case):
                self.assertNotIn('review-fast', self.answer(commit, base=base)[1])

    def test_a_base_without_a_readable_list_is_deep(self):
        text = (ROOT / risk.DEEP_PATHS).read_text()
        for case, files in (('empty', {risk.DEEP_PATHS: ''}), ('damaged', {risk.DEEP_PATHS: text + '/etc/passwd\n'}),
                            ('no risk paths', {ROLES: 'nothing\n'})):
            with self.subTest(case):
                self.git('reset', '-q', '--hard', self.base)
                base = self.commit(files)
                self.assertEqual(self.answer(self.commit({'README.md': 'new\n'}), base=base), (0, 'review-deep'))
        for path in (risk.DEEP_PATHS, ROLES, PROGRAM):
            with self.subTest(missing=path):
                self.git('reset', '-q', '--hard', self.base)
                self.git('rm', '-q', path)
                base = self.commit({})
                self.assertNotIn('review-fast', self.answer(self.commit({'README.md': 'new\n'}), base=base)[1])
        self.git('reset', '-q', '--hard', self.base)
        (self.repo / risk.DEEP_PATHS).write_bytes(text.encode() + b'# \xff\n')
        base = self.commit({})
        self.assertEqual(self.answer(self.commit({'README.md': 'new\n'}), base=base), (0, 'review-deep'))


class ListTests(unittest.TestCase):
    """Both shipped lists together against the files of this repository."""

    # Work with passwords, administrator rights and updates that the scan by imports below does not see.
    ACTIVE = {
        'Passwords': {
            'kit/browser/engine/lib/pages.js', 'kit/browser/extension/background.js', 'kit/browser/extension/content.js',
            'kit/browser/extension/lib/offers.js', 'kit/browser/ui/static/ce-passwords.js',
            'kit/lib/ce_browser_ctl/facade.py', 'kit/lib/ce_browser_ctl/fill.py', 'kit/lib/ce_browser_ctl/fold_vnc.py',
            'kit/lib/ce_browser_ctl/native.py', 'kit/lib/ce_browser_native.py', 'kit/lib/ce_browser_ui/server.py',
            'kit/lib/ce_telegram_relay.py', 'kit/templates/ce-pm-adopt.service',
            # Hide a password that was filled in, and refuse a recording while one is shown.
            'kit/browser/engine/engine.js', 'kit/browser/engine/lib/engine.js', 'kit/browser/engine/lib/mcp.js',
            'kit/browser/engine/lib/redact.js', 'kit/lib/ce_browser_ctl/peers.py', 'kit/lib/ce_browser_ctl/server.py',
            # The password of the browser's own keyring.
            'kit/lib/ce_browser.py', 'kit/lib/ce_browser_launch.py',
            'kit/lib/ce_browser_preserve.py', 'kit/templates/ce-browser-session.service',
            # The tokens of Telegram and the assistant, and what decrypts a backup or a key.
            'kit/bin/ce-telegram-relay', 'kit/lib/ce_hermes.py',
            'kit/lib/ce_hermes_preserve.py', 'kit/lib/ce_hermes_state.py', 'kit/templates/ce-hermes-env.service',
            'kit/templates/ce-telegram-relay.service', 'tools/workstation-key-recovery.py'},
        'Administrator rights': {
            'kit/lib/ce_agent.py', 'kit/lib/ce_peer.py', 'kit/lib/ce_policy.py',
            # Build, check or drop the rights a process runs with.
            'kit/lib/ce_context.py', 'kit/lib/ce_core.py',
            'kit/lib/ce_hermes_broker.py', 'kit/lib/ce_owner_pts.py', 'kit/lib/ce_roles_thin.py', 'kit/lib/ce_settings.py',
            'kit/templates/ce-hermes-broker@.service'},
        'Approvals': {
            'kit/lib/ce_decisions.py', 'kit/lib/ce_maintenance_inputs.py', 'kit/lib/ce_orca_update.py',
            'kit/lib/ce_orca_window.py', 'kit/lib/ce_owner_requests.py', 'kit/templates/ce-owner-requests.socket',
            'kit/templates/ce-owner-requests@.service'},
        'Updater': {
            'kit/lib/ce_machine_update.py', 'kit/lib/ce_dev/cli.py',
            'kit/lib/ce_dev/registry.py', 'tools/make-manifest.py', 'tools/verify-release.py',
            '.pod/config.yaml', '.pod/deep-review-paths.txt', 'kit/lib/ce_review_risk.py'},
        'Cut workflow': {
            '.github/workflows/main.yml', '.github/workflows/pr.yml', '.github/workflows/ship-release.yml',
            'tools/build-release.py', 'tools/ci-groups.py'},
    }
    # Not on the list, each with its reason. A new file here needs a look, not a new line by habit.
    READERS = {
        'Passwords': {
            'kit/browser/engine/test/live/certificate-controller.py': 'a test program',
            'kit/bin/ce-browser-native': 'only calls ce_browser_native, which is on the list',
            'kit/lib/ce_monitor.py': 'reads the time of the last sign-in and a count',
            'kit/lib/ce_neighbour.py': 'uses the reader for protected JSON files',
            'kit/lib/ce_neighbour_restart.py': 'uses the check of the process at the other end',
            'kit/lib/ce_redact.py': 'removes secrets from text that is shown'},
        'Updater': {
            'kit/bin/ce-pod-verifier': 'uses the client for local Orca calls',
            'kit/lib/ce_monitor.py': 'reads the state of installs and settles their mail',
            'kit/lib/ce_orca.py': 'takes the lock that keeps installs apart',
            'kit/lib/ce_retention.py': 'asks which old releases are still needed',
            'kit/lib/ce_worktree.py': 'reads the state of installs before a cleanup'},
        'Administrator rights': {}, 'Approvals': {}, 'Cut workflow': {},
    }
    MODULES = {'Passwords': {'ce_browser_native', 'ce_password_manager', 'ce_pm_api', 'ce_pm_store', 'ce_secrets',
                             'ce_secrets_broker', 'ce_vault', 'ce_vault_api'},
               'Updater': {'ce_protected_tree', 'ce_release_jobs', 'ce_release_lane'}}
    # Shipped text of every kind: also JavaScript, units and workflows.
    TEXT = {'Passwords': r"\b(?:pm\.(?:write|confirm|save|propose|adopt)|(?:native\.)?save_offer)\b"
                         r"|type=[\"']?password|\.type\s*===?\s*[\"']password|PASSWORD\b",
            'Administrator rights': r'/etc/(?:sudoers\.d|polkit-1)', 'Cut workflow': r'contents:\s*write'}

    def setUp(self):
        self.groups = risk.deep_paths((ROOT / risk.DEEP_PATHS).read_text(encoding='utf-8'))
        self.listed = [pattern for patterns in self.groups.values() for pattern in patterns]
        self.roles = risk.risk_paths((ROOT / ROLES).read_text(encoding='utf-8'))
        self.paths = {line.split('  ', 1)[1] for line in (ROOT / 'SHA256SUMS').read_text().splitlines()}

    def test_the_settings_run_exactly_the_tested_command(self):
        line = re.search(r'(?m)^review_risk:\s*(.*)$', (ROOT / '.pod/config.yaml').read_text())
        if line:
            self.assertEqual(line[1], COMMAND)
        self.assertLess(len(COMMAND), 300)       # Pod takes no longer command

    def test_every_pattern_finds_a_file(self):
        self.assertEqual(set(self.groups), {'Passwords', 'Administrator rights', 'Approvals', 'Updater', 'Cut workflow'})
        self.assertEqual([pattern for pattern in self.listed if not risk.matching_paths(self.paths, [pattern])], [])

    def test_the_list_repeats_nothing_from_roles(self):
        open_paths = self.paths - set(risk.matching_paths(self.paths, self.roles))
        self.assertEqual([pattern for pattern in self.listed if not risk.matching_paths(open_paths, [pattern])], [])

    def test_active_work_that_no_import_shows_is_in_roles_or_on_the_list_of_its_group(self):
        for group, paths in self.ACTIVE.items():
            with self.subTest(group=group):
                self.assertLessEqual(paths, self.paths)
                self.assertEqual(paths - set(risk.matching_paths(paths, self.roles + self.groups[group])), set())

    def test_a_file_that_touches_a_protected_area_is_on_the_list_or_a_known_reader(self):
        found = {group: set() for group in self.READERS}
        for path in self.paths:
            if not path.startswith(('kit/', '.github/', 'install.sh')) or path.endswith(('.md', '.css')):
                continue
            try:
                text = (ROOT / path).read_text(encoding='utf-8')
            except UnicodeDecodeError:
                continue                     # a picture or a font
            for group, pattern in self.TEXT.items():
                if '/test/' not in path and re.search(pattern, text):
                    found[group].add(path)
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                continue
            names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
            names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
            for group, modules in self.MODULES.items():
                if names & modules:
                    found[group].add(path)
        for group, paths in found.items():
            with self.subTest(group=group):
                self.assertEqual(paths - set(risk.matching_paths(paths, self.roles + self.listed)),
                                 self.READERS[group].keys())

    def test_a_list_with_one_wrong_part_is_no_list(self):
        text = (ROOT / risk.DEEP_PATHS).read_text(encoding='utf-8')
        bad = {'empty': '', 'only comments': '# nothing\n',
               'pattern before a heading': LISTED + '\n[Passwords]\ninstall.sh\n',
               'absolute path': text + '/etc/passwd\n', 'parent folder': text + 'kit/../VERSION\n',
               'other pattern sign': text + 'kit/lib/ce_[ab].py\n', 'space at the end': text + 'kit/lib/ce_demo.py \n',
               'empty heading': text + '[Nothing]\n', 'heading twice': text + '[Passwords]\nkit/lib/ce_demo.py\n',
               'pattern twice': text + LISTED + '\n', 'heading in small letters': text + '[nothing]\nkit/lib/ce_demo.py\n'}
        for case, wrong in bad.items():
            with self.subTest(case), self.assertRaises(ValueError):
                risk.deep_paths(wrong)


if __name__ == '__main__':
    unittest.main()
