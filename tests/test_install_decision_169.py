"""Install a release without a card, or ask and say why (#169). Data only; one test for each reason."""
import ast
import hashlib
import re
import unittest

import support

import om_install_decision as decision
from om_install_decision import CARD_LIST, CORE, Files, Reason, Review, Unreadable, decide, read_list

CUT = '.github/workflows/cut-release.yml'


def digest(text):
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def deep(files, /, **changes):
    """A passed deep review; a step is the text before and after."""
    fields = dict(ident='issue-1/a1', role='review', profile='review-deep', verdict='pass', finished=True, open_required=0,
                  steps={path: (digest(before), digest(after)) for path, (before, after) in files.items()})
    return Review(**(fields | changes))


def release(files):
    raw = ''.join(f'{hashlib.sha256(text.encode()).hexdigest()}  {path}\n' for path, text in sorted(files.items())).encode()
    return Files(raw, hashlib.sha256(raw).hexdigest())


class InstallDecisionTests(unittest.TestCase):
    def setUp(self):
        self.list = decision.LIST_FILE.read_text(encoding='utf-8')
        # One file for each pattern, and files that no pattern names.
        self.files = {line.replace('*', '_part'): 'old' for line in self.list.splitlines()
                      if line and line[0] not in '#['}
        self.files |= dict.fromkeys(CORE, 'old') | {'docs/README.md': 'old', 'kit/lib/om_demo.py': 'old'}
        self.files |= {CARD_LIST: self.list, 'VERSION': '0.6.1', 'RELEASE.json': 'old'}
        self.new = dict(self.files, VERSION='0.6.2')

    def decide(self, **changes):
        inputs = dict(card_list=self.list, installed=release(self.files), new=release(self.new)) | changes
        return decide(**inputs)

    def assertAsks(self, result, *reasons):
        self.assertTrue(result.asks)
        self.assertEqual(result.reasons, reasons)
        self.assertTrue(str(result).startswith('ask, because '))

    def test_a_release_without_a_protected_change_installs(self):
        self.new |= {'docs/README.md': 'new', 'kit/lib/om_new.py': 'new'}
        del self.new['kit/lib/om_demo.py']
        result = self.decide()
        self.assertFalse(result.asks)
        self.assertEqual(str(result), 'install')

    def test_a_change_in_each_protected_group_asks_and_names_the_file(self):
        for group, path in (('Passwords', 'kit/lib/om_vault.py'), ('Administrator rights', 'kit/lib/om_admin.py'),
                            ('Approvals', 'kit/lib/om_decisions.py'),
                            ('Updater', 'kit/lib/om_kit.py'), ('Cut workflow', CUT)):
            with self.subTest(group=group):
                result = self.decide(new=release(self.new | {path: 'new'}))
                self.assertAsks(result, Reason('protected_changed', group, (path,)))
                self.assertEqual(str(result), f'ask, because {group} changed: {path}')

    def test_the_card_list_and_the_decision_protect_themselves(self):
        for path in (CARD_LIST, 'kit/lib/om_install_decision.py'):
            with self.subTest(path=path):
                self.assertAsks(self.decide(new=release(self.new | {path: 'new'})),
                                Reason('protected_changed', 'Updater', (path,)))

    def test_a_new_file_in_a_protected_area_asks(self):
        path = 'kit/lib/om_admin_brand_new.py'
        self.assertAsks(self.decide(new=release(self.new | {path: 'new'})),
                        Reason('protected_changed', 'Administrator rights', (path,)))

    def test_a_protected_file_that_disappears_asks_while_others_still_match(self):
        del self.new['kit/lib/om_admin_exec.py']
        self.assertAsks(self.decide(), Reason('protected_changed', 'Administrator rights', ('kit/lib/om_admin_exec.py',)))

    def test_a_renamed_file_asks_and_names_the_pattern_without_a_file(self):
        self.new['kit/lib/renamed_kit.py'] = self.new.pop('kit/lib/om_kit.py')
        self.assertAsks(self.decide(), Reason('pattern_without_file', 'new', ('kit/lib/om_kit.py',)),
                        Reason('protected_changed', 'Updater', ('kit/lib/om_kit.py',)))

    def test_a_whole_renamed_release_never_passes(self):
        # The kit of 0.6.635 against the renamed kit, and the other way round.
        older = {path.replace('om_', 'ce_').replace('om-', 'ce-'): text for path, text in self.files.items()}
        for installed, new, name in ((self.files, older, 'new'), (older, self.files, 'installed')):
            with self.subTest(without=name):
                result = self.decide(installed=release(installed), new=release(new))
                self.assertIn(('pattern_without_file', name), [reason[:2] for reason in result.reasons])

    def test_a_pattern_without_a_file_in_either_release_asks(self):
        listed = self.list + 'kit/lib/om_gone.py\n'
        gone = ('kit/lib/om_gone.py',)
        same = {CARD_LIST: listed}
        result = self.decide(card_list=listed, installed=release(self.files | same), new=release(self.new | same))
        self.assertAsks(result, Reason('pattern_without_file', 'installed', gone),
                        Reason('pattern_without_file', 'new', gone))

    def test_a_missing_workflow_copy_asks(self):
        without = {path: text for path, text in self.files.items() if path != CUT}
        for name, inputs in (('installed', {'installed': release(without)}), ('new', {'new': release(without)})):
            with self.subTest(without=name):
                self.assertAsks(self.decide(**inputs), Reason('pattern_without_file', name, (CUT,)),
                                Reason('protected_changed', 'Cut workflow', (CUT,)))

    def test_an_unreadable_card_list_asks(self):
        first = next(line for line in self.list.splitlines() if line.startswith('kit/'))
        bad = {
            'missing': None, 'empty': '', 'only comments': '# nothing\n', 'pattern before a group': first + '\n' + self.list,
            'absolute path': self.list + '/etc/passwd\n', 'parent folder': self.list + 'kit/../VERSION\n',
            'other pattern sign': self.list + 'kit/lib/om_[ab].py\n', 'space at the end': self.list + 'kit/lib/om_demo.py \n',
            'empty group': self.list + '[Nothing]\n', 'group twice': self.list + '[Passwords]\nkit/lib/om_demo.py\n',
            'pattern twice': self.list + first + '\n',
            # Damaged bytes that were read with "surrogateescape", in a comment and in a line.
            'damaged comment': '# \udcff\n' + self.list, 'damaged line': self.list + 'kit/lib/\udcff\n',
        }
        for case, text in bad.items():
            with self.subTest(case):
                self.assertAsks(self.decide(card_list=text), Reason('list_unreadable', ''))

    def test_a_card_list_without_its_fixed_core_asks(self):
        for path in (CARD_LIST, CUT, 'tools/build-release.py', 'kit/lib/om_kit.py'):
            with self.subTest(path=path):
                self.assertAsks(self.decide(card_list=self.list.replace(path, 'VERSION')), Reason('list_unreadable', ''))

    def test_a_list_that_is_not_the_installed_one_asks(self):
        # One lost line leaves a readable list, and the file it named would change unseen.
        shorter = self.list.replace('kit/lib/om_polkit.py\n', '')
        self.assertNotEqual(shorter, self.list)
        self.new['kit/lib/om_polkit.py'] = 'new'
        self.assertAsks(self.decide(card_list=shorter), Reason('list_differs', ''))

    def test_inputs_of_the_wrong_type_ask(self):
        good = release(self.files)
        for case, changes, reason in (
                ('list as bytes', {'card_list': self.list.encode()}, Reason('list_unreadable', '')),
                ('list as number', {'card_list': 1}, Reason('list_unreadable', '')),
                ('no installed release', {'installed': None}, Reason('files_unreadable', 'installed')),
                ('no new release', {'new': None}, Reason('files_unreadable', 'new')),
                ('plain pair', {'new': tuple(good)}, Reason('files_unreadable', 'new')),
                ('sums as text', {'new': Files(good.sums.decode(), good.digest)}, Reason('files_unreadable', 'new')),
                ('digest as bytes', {'new': Files(good.sums, good.digest.encode())}, Reason('files_unreadable', 'new'))):
            with self.subTest(case):
                self.assertAsks(self.decide(**changes), reason)
        changed = release(self.new | {'kit/lib/om_kit.py': 'new'})
        for reviews in (1, True, 'review', {'a': 1}, [1, None]):
            with self.subTest(reviews=reviews):
                self.assertAsks(self.decide(new=changed, reviews=reviews),
                                Reason('protected_changed', 'Updater', ('kit/lib/om_kit.py',)))

    def test_a_path_that_a_package_cannot_have_asks(self):
        # The rules of the package builder and of the unpacker, each with the names that break it.
        odd = {
            'a folder step': ('./kit/a', '/kit/a', 'kit//a', 'kit/../a', '../a', 'kit/.', 'kit/', '/', '.', '..'),
            'git data': ('.git', '.git/config', 'kit/.git/config'),
            'a character no name has': ('kit/a\0b', 'kit/a\tb', 'kit/a\x7fb', 'kit\\a', 'kit/a\u2028b', 'kit/a\x85b'),
            'the manifest itself': ('SHA256SUMS',),
            'a file that is also a folder': ('VERSION/child', 'VERSION/child/deep', 'SHA256SUMS/child', CARD_LIST + '/x',
                                             'kit', 'kit/lib', 'docs'),
            'too deep': ('/'.join(['a'] * 64), '/'.join(['a'] * 200)),
        }
        good = release(self.files)
        for rule, paths in odd.items():
            for path in paths:
                line = b'a' * 64 + b'  ' + path.encode() + b'\n'
                for raw in (good.sums + line, line + good.sums):
                    for name in ('installed', 'new'):
                        with self.subTest(rule, path=path[:40], release=name, first=raw.startswith(line)):
                            self.assertAsks(self.decide(**{name: Files(raw, hashlib.sha256(raw).hexdigest())}),
                                            Reason('files_unreadable', name))

    def test_the_deepest_and_similar_names_are_still_read(self):
        # Together with the folder around the package, 63 parts are the 64 that the unpacker allows.
        for path in ('/'.join(['a'] * 63), 'VERSION.txt', 'VERSIONS/child', 'docs/SHA256SUMS', 'kit/lib.py',
                     'docs/.gitignore'):
            with self.subTest(path=path[:40]):
                self.assertFalse(self.decide(new=release(self.new | {path: 'new'})).asks)

    def test_a_package_without_its_identity_asks(self):
        for path in ('VERSION', 'RELEASE.json'):
            without = {name: text for name, text in self.files.items() if name != path}
            for name in ('installed', 'new'):
                with self.subTest(path=path, release=name):
                    self.assertAsks(self.decide(**{name: release(without)}), Reason('files_unreadable', name))

    def test_an_unreadable_file_list_asks_and_names_the_release(self):
        good = release(self.files)
        line = good.sums.splitlines()[0] + b'\n'

        def signed(raw):
            return Files(raw, hashlib.sha256(raw).hexdigest())
        bad = {'missing': Files(None, good.digest), 'empty': signed(b''), 'no recorded digest': Files(good.sums, None),
               'other digest': Files(good.sums, 'a' * 64), 'path twice': signed(good.sums + line),
               'short digest': signed(good.sums + b'abc  file\n'), 'no space': signed(good.sums + b'a' * 64 + b'\n'),
               'no path': signed(good.sums + b'a' * 64 + b'  \n'),
               # Without its damaged byte this name would be a good one.
               'not text': signed(good.sums + b'a' * 64 + b'  docs/new\xff.md\n')}
        for case, files in bad.items():
            for name in ('installed', 'new'):
                with self.subTest(case, release=name):
                    self.assertAsks(self.decide(**{name: files}), Reason('files_unreadable', name))

    def test_long_lists_of_names_are_shortened_but_kept_in_the_reason(self):
        paths = tuple(f'kit/lib/om_vault_{n}.py' for n in range(5))
        result = self.decide(new=release(self.new | dict.fromkeys(paths, 'new')))
        self.assertAsks(result, Reason('protected_changed', 'Passwords', paths))
        self.assertIn(paths[2] + ' and 2 more', str(result))
        self.assertNotIn(paths[3], str(result))


class ReviewCoverTests(unittest.TestCase):
    """Passed deep reviews of exactly the listed files can stand in for the card."""

    KIT, VAULT = 'kit/lib/om_kit.py', 'kit/lib/om_vault.py'

    def setUp(self):
        self.list = decision.LIST_FILE.read_text(encoding='utf-8')
        self.files = {line.replace('*', '_part'): 'old' for line in self.list.splitlines()
                      if line and line[0] not in '#['} | dict.fromkeys(CORE, 'old')
        self.files |= {CARD_LIST: self.list, 'VERSION': '0.6.1', 'RELEASE.json': 'old'}
        self.new = self.files | {self.KIT: 'new', self.VAULT: 'new', 'VERSION': '0.6.2'}
        self.both = {self.KIT: ('old', 'new'), self.VAULT: ('old', 'new')}

    def decide(self, *reviews, **changes):
        return decide(**(dict(card_list=self.list, installed=release(self.files), new=release(self.new),
                              reviews=reviews) | changes))

    def assertUncovered(self, result, path=KIT, group='Updater'):
        self.assertEqual(result.reasons, (Reason('protected_changed', group, (path,)),))

    def test_every_listed_file_reviewed_installs(self):
        result = self.decide(deep(self.both))
        self.assertFalse(result.asks)
        self.assertEqual([(row.path, row.covered) for row in result.rows], [(self.VAULT, True), (self.KIT, True)])

    def test_no_listed_change_installs_without_any_review(self):
        for reviews in (None, ()):
            with self.subTest(reviews=reviews):
                result = self.decide(new=release(self.files | {'VERSION': '0.6.2'}), reviews=reviews)
                self.assertFalse(result.asks)
                self.assertEqual((result.rows, result.table()), ((), ''))

    def test_one_uncovered_file_among_covered_ones_asks(self):
        self.assertUncovered(self.decide(deep({self.VAULT: ('old', 'new')})))

    def test_only_a_finished_passed_deep_review_counts(self):
        for changes in ({'profile': 'review-fast'}, {'role': 'build'}, {'verdict': 'fail'}, {'verdict': None},
                        {'finished': False}, {'finished': None}, {'open_required': 1}, {'open_required': None},
                        {'open_required': False}, {'ident': ''}, {'steps': None}):
            with self.subTest(changes):
                other = deep({self.KIT: ('old', 'new')}, **changes)
                self.assertUncovered(self.decide(deep({self.VAULT: ('old', 'new')}), other))

    def test_a_file_changed_after_its_review_asks(self):
        self.new[self.KIT] = 'changed after the review'
        self.assertUncovered(self.decide(deep(self.both)))

    def test_a_change_before_the_review_that_nobody_reviewed_asks(self):
        # The end is the reviewed content, but the first change was never seen by a deep review.
        self.assertUncovered(self.decide(deep(self.both | {self.KIT: ('first change', 'new')})))

    def test_reviews_of_each_step_together_cover_the_file(self):
        result = self.decide(deep({self.KIT: ('middle', 'new')}, ident='issue-2/a1'),
                             deep(self.both | {self.KIT: ('old', 'middle')}))
        self.assertFalse(result.asks)
        self.assertEqual({row.path: row.reviews for row in result.rows}[self.KIT], ('issue-1/a1', 'issue-2/a1'))

    def test_steps_in_a_circle_end_and_cover_nothing(self):
        back = deep({self.KIT: ('middle', 'old')})
        self.assertUncovered(self.decide(deep(self.both | {self.KIT: ('old', 'middle')}), back))

    def test_new_and_removed_files_can_be_covered(self):
        added = 'kit/lib/om_vault_new.py'
        self.new[added] = 'new'
        removed = 'kit/lib/om_admin_part'
        del self.new[removed]
        steps = self.both | {added: (None, 'new'), removed: ('old', None)}
        self.assertFalse(self.decide(deep(steps)).asks)
        self.assertUncovered(self.decide(deep(steps | {added: ('old', 'new')})), added, 'Passwords')

    def test_unreadable_records_ask(self):
        asks = self.decide(reviews=None).reasons
        self.assertEqual(asks, (Reason('protected_changed', 'Passwords', (self.VAULT,)),
                                Reason('protected_changed', 'Updater', (self.KIT,))))
        for step in (None, (), ('a', 'b'), [digest('old'), digest('new')], (digest('old'),), (digest('old'), 5)):
            with self.subTest(step=step):
                self.assertUncovered(self.decide(deep({self.VAULT: ('old', 'new')}), deep({}, steps={self.KIT: step})))
        self.assertEqual(self.decide(None, {}, 'review').reasons, asks)

    def test_two_steps_that_meet_in_a_damaged_digest_cover_nothing(self):
        for middle in ('b', 5, digest('old').upper()):
            with self.subTest(middle=middle):
                first = deep({self.VAULT: ('old', 'new')}, steps={self.VAULT: (digest('old'), digest('new')),
                                                                  self.KIT: (digest('old'), middle)})
                second = deep({}, steps={self.KIT: (middle, digest('new'))})
                self.assertUncovered(self.decide(first, second))

    def test_a_review_never_replaces_the_other_reasons(self):
        self.assertEqual(self.decide(deep(self.both), card_list=None).reasons, (Reason('list_unreadable', ''),))
        self.new.pop(self.KIT)
        result = self.decide(deep(self.both | {self.KIT: ('old', None)}))
        self.assertEqual(result.reasons, (Reason('pattern_without_file', 'new', (self.KIT,)),))

    def test_the_table_names_file_group_review_and_cover(self):
        self.assertEqual(self.decide(deep({self.VAULT: ('old', 'new')})).table().splitlines(), [
            '| File | Group | Review | Covered |', '|---|---|---|---|',
            f'| {self.VAULT} | Passwords | issue-1/a1 | yes |', f'| {self.KIT} | Updater | none | no |'])


class CardListTests(unittest.TestCase):
    """The shipped list against the files of this repository."""

    # Work with passwords, administrator rights and updates that the scan by imports below does not see.
    ACTIVE = {
        'Passwords': {
            'kit/bin/om-browser-native', 'kit/browser/engine/lib/pages.js', 'kit/browser/extension/background.js',
            'kit/browser/extension/content.js',
            'kit/browser/extension/lib/offers.js', 'kit/browser/ui/static/om-passwords.js',
            'kit/lib/om_browser_ctl/facade.py', 'kit/lib/om_browser_ctl/fill.py', 'kit/lib/om_browser_ctl/fold_vnc.py',
            'kit/lib/om_browser_ctl/native.py', 'kit/lib/om_browser_native.py', 'kit/lib/om_browser_ui/server.py',
            'kit/lib/om_telegram_relay.py', 'kit/templates/om-pm-adopt.service',
            # Hide a password that was filled in, and refuse a recording while one is shown.
            'kit/browser/engine/engine.js', 'kit/browser/engine/lib/engine.js', 'kit/browser/engine/lib/mcp.js',
            'kit/browser/engine/lib/redact.js', 'kit/lib/om_browser_ctl/peers.py', 'kit/lib/om_browser_ctl/server.py',
            # The password of the browser's own keyring.
            'kit/bin/om-browser-launch', 'kit/lib/om_browser.py', 'kit/lib/om_browser_launch.py',
            'kit/lib/om_browser_preserve.py', 'kit/templates/om-browser-session.service',
            # The tokens of Telegram and the assistant, and what decrypts a backup or a key.
            'kit/bin/om-assist-state', 'kit/bin/om-telegram-relay', 'kit/lib/om_hermes.py',
            'kit/lib/om_hermes_preserve.py', 'kit/lib/om_hermes_state.py', 'kit/templates/om-hermes-env.service',
            'kit/templates/om-telegram-relay.service', 'tools/workstation-key-recovery.py'},
        'Administrator rights': {
            'kit/lib/om_agent.py', 'kit/lib/om_peer.py', 'kit/lib/om_policy.py',
            # Build, check or drop the rights a process runs with.
            'kit/bin/om-hermes-broker', 'kit/bin/om-owner-pts', 'kit/lib/om_context.py', 'kit/lib/om_core.py',
            'kit/lib/om_hermes_broker.py', 'kit/lib/om_owner_pts.py', 'kit/lib/om_roles_thin.py', 'kit/lib/om_settings.py',
            'kit/templates/om-hermes-broker@.service'},
        'Approvals': {
            'kit/lib/om_decisions.py', 'kit/lib/om_maintenance_inputs.py', 'kit/lib/om_orca_update.py',
            'kit/lib/om_orca_window.py', 'kit/lib/om_owner_requests.py', 'kit/templates/om-owner-requests.socket',
            'kit/templates/om-owner-requests@.service'},
        'Updater': {
            'kit/bin/omctl', 'kit/lib/om_machine_update.py', 'kit/lib/omctl/cli.py', 'kit/lib/omctl/handlers.py',
            'kit/lib/omctl/registry.py', 'tools/make-manifest.py', 'tools/move-layout.py', 'tools/verify-release.py'},
        'Cut workflow': {'.github/workflows/ship-release.yml', 'tools/build-release.py', 'tools/ci-groups.py'},
    }
    # Not on the list, each with its reason. A new file here needs a look, not a new line by habit.
    READERS = {
        'Passwords': {
            'kit/browser/engine/test/live/certificate-controller.py': 'a test program',
            'kit/lib/om_browser_ctl/certs.py': 'reads which private host has a certificate window',
            'kit/lib/om_browser_ctl/policy.py': 'reads the fixed id of the extension',
            'kit/lib/om_monitor.py': 'reads the time of the last sign-in and a count',
            'kit/lib/om_neighbour.py': 'uses the reader for protected JSON files',
            'kit/lib/om_neighbour_restart.py': 'uses the check of the process at the other end',
            'kit/lib/om_redact.py': 'removes secrets from text that is shown'},
        'Updater': {
            'kit/bin/om-pod-verifier': 'uses the client for local Orca calls',
            'kit/lib/om_monitor.py': 'reads the state of installs and settles their mail',
            'kit/lib/om_orca.py': 'takes the lock that keeps installs apart',
            'kit/lib/om_retention.py': 'asks which old releases are still needed',
            'kit/lib/om_worktree.py': 'reads the state of installs before a cleanup'},
        'Administrator rights': {}, 'Approvals': {}, 'Cut workflow': {},
    }
    MODULES = {'Passwords': {'om_browser_native', 'om_password_manager', 'om_pm_api', 'om_pm_store', 'om_secrets',
                             'om_secrets_broker', 'om_vault', 'om_vault_api'},
               'Updater': {'om_protected_tree', 'om_release_jobs', 'om_release_lane'}}
    # Shipped text of every kind: also JavaScript, units and workflows.
    TEXT = {'Passwords': r"\b(?:pm\.(?:write|confirm|save|propose|adopt)|(?:native\.)?save_offer)\b"
                         r"|type=[\"']?password|\.type\s*===?\s*[\"']password|PASSWORD\b",
            'Administrator rights': r'/etc/(?:sudoers\.d|polkit-1)', 'Cut workflow': r'contents:\s*write'}

    def setUp(self):
        self.groups = read_list(decision.LIST_FILE.read_text(encoding='utf-8'))
        self.patterns = [pattern for patterns in self.groups.values() for pattern in patterns]
        # A package adds its identity to the files of the repository.
        raw = (support.ROOT / 'SHA256SUMS').read_bytes() + b'0' * 64 + b'  RELEASE.json\n'
        self.paths = decision.read_files(Files(raw, hashlib.sha256(raw).hexdigest()))

    def listed(self, path):
        return any(decision.fnmatchcase(path, pattern) for pattern in self.patterns)

    def test_every_pattern_finds_a_file_and_the_core_exists(self):
        self.assertEqual(set(self.groups), {'Passwords', 'Administrator rights', 'Approvals', 'Updater', 'Cut workflow'})
        for pattern in self.patterns:
            with self.subTest(pattern=pattern):
                self.assertTrue(any(decision.fnmatchcase(path, pattern) for path in self.paths))
        self.assertLessEqual(CORE, self.paths.keys())

    def test_active_work_that_no_import_shows_is_on_the_list_of_its_group(self):
        for group, paths in self.ACTIVE.items():
            with self.subTest(group=group):
                self.assertLessEqual(paths, self.paths.keys())
                self.assertEqual({path for path in paths
                                  if not any(decision.fnmatchcase(path, pattern) for pattern in self.groups[group])}, set())

    def test_a_file_that_touches_a_protected_area_is_on_the_list_or_a_known_reader(self):
        found = {group: set() for group in self.READERS}
        for path in self.paths:
            if not path.startswith(('kit/', '.github/', 'install.sh')) or path.endswith(('.md', '.css')):
                continue
            try:
                text = (support.ROOT / path).read_text(encoding='utf-8')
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
                self.assertEqual({path for path in paths if not self.listed(path)}, self.READERS[group].keys())

    def test_a_damaged_list_is_refused(self):
        with self.assertRaises(Unreadable):
            read_list('[Passwords]\nkit/lib/om_vault*\n')


if __name__ == '__main__':
    unittest.main()
