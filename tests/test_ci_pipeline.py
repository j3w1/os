"""The local test pipeline: tools/run-tests.py (one plan, units, shards, failure propagation, measured times, the
durations check) and tools/ci-plan.py (which tests a change needs). Public checks run on hosted CI.

Mocked: git repositories and test modules are temporary, and nothing reads this machine.
"""
import support  # noqa: F401  (kit/lib on the path; owner guard)

import io
import json
import math
import os
import pathlib
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import ce_ci_plan as shared_planner
import ce_install

from support import ROOT, tool

RT = tool('run-tests')
CP = tool('ci-plan')
TREE = 'a' * 40


def timings(modules, tests=None, tree=TREE, shard='1/1', ok=True, ran=None, jobs=4, units=None):
    """A ce-test-timings/v1 file as bytes; modules maps name -> seconds of tests."""
    return json.dumps({'schema': RT.TIMINGS, 'tree': tree, 'shard': shard, 'jobs': jobs, 'cpus': 2, 'wall': 1.0,
                       'ok': ok, 'ran': len(modules) if ran is None else ran,
                       'units': sorted(modules) if units is None else units,
                       'modules': {m: {'tests': s, 'overhead': 0.5, 'processes': 1} for m, s in modules.items()},
                       'tests': tests or {}}).encode()


class HostedGroupsTests(unittest.TestCase):
    def setUp(self):
        self.ci = tool('ci-groups')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.reports = pathlib.Path(directory.name)

    def save_attempt(self, part, attempt, module, ok=True, run=42, sha=TREE):
        row = json.loads(timings({module: 1}, ok=ok))
        row.update(planned_units=[module], planned_tests=[module + '.T.test_ok'],
                   started_tests=[module + '.T.test_ok'], skipped_tests=[])
        folder = self.reports / f'timings-{run}-{sha}-{part}-{attempt}'
        folder.mkdir()
        (folder / f'tests-{part}.json').write_text(json.dumps(row))

    def read_attempts(self, attempts):
        groups = {'First': ['test_a'], 'Second': ['test_b']}
        return list(self.ci.reports(self.reports, 42, TREE, groups, attempts))

    def test_rerun_replaces_only_the_part_that_ran_again(self):
        self.save_attempt(1, 1, 'test_a')
        self.save_attempt(2, 1, 'test_b', ok=False)
        self.save_attempt(2, 2, 'test_b')
        self.assertEqual([row['ok'] for row in self.read_attempts({'part2': '2'})], [True, True])

    def test_missing_newest_upload_cannot_reuse_an_older_success(self):
        self.save_attempt(1, 1, 'test_a')
        self.save_attempt(2, 1, 'test_b')
        with self.assertRaisesRegex(SystemExit, 'Missing report for Second'):
            self.read_attempts({'part1': '1', 'part2': '2'})

    def test_failed_rerun_cannot_reuse_an_older_success(self):
        self.save_attempt(1, 1, 'test_a')
        self.save_attempt(2, 1, 'test_b')
        self.save_attempt(2, 2, 'test_b', ok=False)
        with self.assertRaisesRegex(SystemExit, 'Incomplete or incorrect test group: Second'):
            self.read_attempts({'part1': '1', 'part2': '2'})

    def test_summary_names_failures_first_and_limits_timings(self):
        row = dict(failed_units=['test_bad', 'test_crash'], failed_tests={'test_bad': ['test_bad.T.test_x']},
                   skipped_tests=[dict(id='test_skip.T.test_y', reason='needs <hardware>')],
                   tests={f'test_time.T.test_{n}': n for n in range(11)})
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.ci.summary(row)
        text = out.getvalue()
        self.assertLess(text.index('test_bad.T.test_x'), text.index('test_skip.T.test_y'))
        self.assertIn('test_crash', text)
        self.assertIn('&lt;hardware&gt;', text)
        self.assertLess(text.index('test_skip.T.test_y'), text.index('test_time.T.test_10'))
        self.assertEqual(text.count('test_time.T.'), 10)
        self.assertNotIn('test_time.T.test_0', text)
        names = ['test_bad.T.test_%\r\n::notice::'] + [f'test_bad.T.test_{i}' for i in range(12)]
        row.update(failed_units=['test_bad'], failed_tests={'test_bad': names},
                   failure_sites={names[0]: 'AssertionError at test_bad.py line 7'})
        with patch('sys.stdout', new_callable=io.StringIO) as annotations:
            self.ci.summary(row, io.StringIO())
        lines = annotations.getvalue().splitlines()
        self.assertEqual(len(lines), 10)
        self.assertIn('%25%0D%0A::notice:: — AssertionError at test_bad.py line 7', lines[0])
        self.assertIn('and 3 more', lines[-1])

    def test_every_module_has_exactly_one_home(self):
        self.ci.check_groups(self.ci.GROUPS, RT.modules())
        with self.assertRaisesRegex(SystemExit, 'test_new.*tools/ci-groups.py'):
            self.ci.check_groups(self.ci.GROUPS, [*RT.modules(), 'test_new'])
        for homes in (['test_a', 'test_a'], ['test_a', 'test_extra']):
            with self.assertRaises(SystemExit):
                self.ci.check_groups({'first': homes}, ['test_a'])
        with self.assertRaises(SystemExit):
            self.ci.check_groups({'first': ['test_a'], 'second': ['test_a']}, ['test_a'])

    def test_inventory_uses_latest_attempt_per_group_only_in_this_run_and_commit(self):
        groups = {'First': ['test_a'], 'Second': ['test_b']}
        with patch.object(self.ci, 'GROUPS', groups):
            root = self.reports
            upload = self.save_attempt

            def read():
                return list(self.ci.reports(root, 42, TREE, groups))

            upload(1, 1, 'test_a')
            with self.assertRaisesRegex(SystemExit, 'Missing report for Second'):
                read()
            upload(2, 1, 'test_b', ok=False)
            upload(2, 2, 'test_b', run=43)
            upload(2, 3, 'test_b', sha='b' * 40)
            with self.assertRaises(SystemExit):
                read()
            upload(2, 9, 'test_b')
            self.assertEqual(len(read()), 2)
            out = root / 'inventory'
            with patch.dict(os.environ, GITHUB_RUN_ID='42', GITHUB_SHA=TREE):
                self.ci.inventory(root, out, {'test_a', 'test_b'})
                self.assertEqual((out / 'tests-ran.txt').read_text(), 'test_a.T.test_ok\ntest_b.T.test_ok\n')
                self.assertEqual((out / 'tests-ran.txt').read_bytes(), (out / 'tests-planned.txt').read_bytes())
                latest = root / f'timings-42-{TREE}-2-9/tests-2.json'
                row = json.loads(latest.read_text())
                for bad in (dict(started_tests=[]), dict(planned_units=[]),
                            dict(started_tests=row['started_tests'] * 2),
                            dict(skipped_tests=[dict(id='test_b.T.missing@123', reason='skip')])):
                    with self.subTest(bad=bad), self.assertRaises(SystemExit):
                        latest.write_text(json.dumps(dict(row, **bad)))
                        self.ci.inventory(root, out, {'test_a', 'test_b'})
            upload(2, 10, 'test_b', ok=False)
            with self.assertRaises(SystemExit):
                read()
            upload(2, 11, 'test_a')
            with self.assertRaises(SystemExit):
                read()
            upload(2, 12, 'test_b')
            path = root / f'timings-42-{TREE}-2-12/tests-2.json'
            row = json.loads(path.read_text())
            path.write_text(json.dumps(dict(row, planned_tests=[])))
            with self.assertRaises(SystemExit):
                read()

    def test_upload_retry_keeps_the_report_required(self):
        import yaml
        jobs = yaml.safe_load((ROOT / '.github/workflows/main.yml').read_text())['jobs']
        for job in ('tests', 'coverage'):
            upload, retry = [step for step in jobs[job]['steps']
                             if step.get('uses', '').startswith('actions/upload-artifact@')]
            self.assertTrue(upload['continue-on-error'])
            self.assertEqual(upload['with']['if-no-files-found'], 'error')
            self.assertEqual(retry['with'], upload['with'])
            self.assertIn(f"steps.{upload['id']}.outcome == 'failure'", retry['if'])
            self.assertIn('!cancelled()', retry['if'])
            self.assertFalse(retry.get('continue-on-error'))


class GuidesOnlyTests(unittest.TestCase):
    """Candidate path data cannot lower a route without the current installed classifier/base."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = pathlib.Path(d.name)
        (self.root / 'tests').mkdir()
        (self.root / 'kit/lib').mkdir(parents=True)
        (self.root / 'kit/lib/ce_inventory.py').write_text("RUNTIME_POLICY_DOCUMENTS = ('agents/ROLES.md', 'run/ADMIN.md')\n")
        sources = {
            'test_every': "subprocess.run(['git', 'ls-files', '*.md'])",
            'test_named': "(ROOT / 'docs/run/SSH.md').read_text()",
            'test_stem': "guide('SSH')",
            'test_readme': "(ROOT / 'README.md').read_text()",
            'test_manifest': "(ROOT / 'SHA256SUMS').read_text()",
            'test_none': "x = 1",
        }
        for name, text in sources.items():
            (self.root / 'tests' / (name + '.py')).write_text(text + '\n')
        patcher = patch.multiple(CP, ROOT=self.root, INSTALLED=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def modules(self, paths):
        with patch.object(CP, 'trusted_classifier', side_effect=FileNotFoundError('fixture: missing installed classifier')):
            out = CP.plan(paths)
        return out['tests'], out['modules'].split(',') if out['modules'] else []

    def test_guides_and_metadata_without_installed_machinery_still_run_everything(self):
        for paths in (['docs/run/SSH.md'], ['README.md'], ['SHA256SUMS'], ['docs/NEW.md']):
            self.assertEqual(self.modules(paths), ('all', []))

    def test_seeded_secrets_reader_survives_the_local_serialization(self):
        (self.root / 'docs/secure').mkdir(parents=True)
        guide = self.root / 'docs/secure/SECRETS.md'
        guide.write_text('## Password Manager\nce-dev secrets tree password-manager\n')
        (self.root / 'tests/test_vault_cli.py').write_text(
            'from pathlib import Path\nclass CliTests:\n'
            '    def test_doc(self): (Path(__file__).resolve().parents[1] / "docs/secure/SECRETS.md").read_text()\n')
        guide.write_text('## Password Manager\n`secrets tree`\n')
        always = 'test_vault_cli.CliTests'
        rules = dict(shared_planner.read_rules(), always_run=[always])
        for paths, tier in ((['docs/secure/SECRETS.md'], 'V0'), (['tests/test_named.py'], 'V1')):
            with self.subTest(tier=tier):
                data = shared_planner.proposal(self.root, paths, rules=rules, sensitive=())
                self.assertEqual(data['path_tier'], tier)
                self.assertIn('test_vault_cli', data['selectors'])
                self.assertIn(always, data['selectors'])
                detail = dict(tier=tier, selectors=data['selectors'])
                self.assertIn(always, CP.selection(detail)['modules'].split(','))
        # Selection DATA and a scratch guide are not an installed base or native V0 proof.
        self.assertEqual(self.modules(['docs/secure/SECRETS.md']), ('all', []))

    def test_installer_inputs_and_everything_else_run_the_whole_suite(self):
        for paths in (['docs/agents/ROLES.md'], ['docs/run/SSH.md', 'docs/run/ADMIN.md'], ['kit/templates/AGENTS.md'],
                      ['vendor/theme/README.md'], ['docs/sub/X.md'], ['tests/test_none.py'], ['docs/run/SSH.md', 'x.py'],
                      [], None):
            with self.subTest(paths=paths):
                self.assertEqual(self.modules(paths), ('all', []))

    def test_an_unreadable_installer_list_runs_the_whole_suite(self):
        for text in ('', 'RUNTIME_POLICY_DOCUMENTS = compute()\n', 'syntax error (\n'):
            with self.subTest(text=text):
                (self.root / 'kit/lib/ce_inventory.py').write_text(text)
                with self.assertRaises((SyntaxError, KeyError, ValueError)):
                    shared_planner.installer_inputs(self.root / 'kit/lib/ce_inventory.py')
                self.assertEqual(self.modules(['docs/run/SSH.md']), ('all', []))

    def test_a_writable_classifier_is_refused_before_its_code_runs(self):
        from types import SimpleNamespace
        marker = self.root / 'executed'
        source = self.root / 'lib/ce_ci_plan.py'
        source.parent.mkdir()
        source.write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n')
        (self.root / 'templates').mkdir()
        rules = self.root / 'templates/verification-rules.json'
        rules.write_text('{}\n')
        inventory = source.parent / 'ce_inventory.py'
        inventory.write_text('RUNTIME_POLICY_DOCUMENTS = ()\n')
        real_lstat, real_fstat = pathlib.Path.lstat, os.fstat
        selected = None

        def root_meta(meta):
            values = {key: getattr(meta, key) for key in dir(meta) if key.startswith('st_')}
            values['st_uid'] = 0
            values['st_mode'] &= ~0o022
            if selected is not None and (meta.st_dev, meta.st_ino) == selected[0]:
                values['st_mode'] = values['st_mode'] & ~0o777 | selected[1]
            return SimpleNamespace(**values)

        # Simulated root-owned protected ancestry; only the selected input is writable.
        # Real host ownership and permissions are never changed.
        with patch.object(CP, 'INSTALLED', self.root), \
                patch.object(pathlib.Path, 'lstat', lambda path: root_meta(real_lstat(path))), \
                patch.object(os, 'fstat', lambda fd: root_meta(real_fstat(fd))):
            CP.trusted_classifier()
            self.assertTrue(marker.exists(), 'the protected control must really execute the fixture')
            marker.unlink()  # This test's disposable fixture.
            for target, mode in ((self.root, 0o775), (source.parent, 0o757),
                                 (source, 0o664), (source, 0o646), (rules, 0o664), (inventory, 0o646)):
                with self.subTest(target=target.relative_to(self.root), mode=oct(mode)):
                    meta = target.stat()
                    selected = ((meta.st_dev, meta.st_ino), mode)
                    with self.assertRaisesRegex(ValueError, 'untrusted installed'):
                        CP.trusted_classifier()
                    self.assertFalse(marker.exists())

    def test_a_non_root_owned_classifier_is_refused_before_its_code_runs(self):
        marker = self.root / 'executed'
        source = self.root / 'lib/ce_ci_plan.py'
        source.parent.mkdir()
        source.write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n')
        with patch.object(CP, 'INSTALLED', self.root):
            with self.assertRaises(ValueError):
                CP.trusted_classifier()
        self.assertFalse(marker.exists())

    def test_malformed_or_failing_installed_classification_never_selects_a_subset(self):
        from types import SimpleNamespace
        for value in (None, [], {}, {'schema': 'other'},
                      {'schema': 'ce-verification-plan/v1', 'tier': 'V0', 'selectors': ['test_named']}):
            classifier = SimpleNamespace(verification_plan=lambda *args, v=value: v)
            with self.subTest(value=value), patch.object(CP, 'trusted_classifier', return_value=classifier):
                self.assertEqual(CP.plan('HEAD'), {'tests': 'all', 'modules': ''})
        def broken(*args):
            raise RuntimeError('fixture planner failed')
        with patch.object(CP, 'trusted_classifier', return_value=SimpleNamespace(verification_plan=broken)):
            self.assertEqual(CP.plan('HEAD'), {'tests': 'all', 'modules': ''})


class LocalRouteTests(unittest.TestCase):
    """Which tests a change needs, in a temporary git checkout with a mocked installed base."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = pathlib.Path(d.name) / 'repo'
        support.git_repo(self.root, {
            '.gitignore': '__pycache__/\n', 'VERSION': '4.6.75\n',
            'tests/test_a.py': 'import unittest\nclass T(unittest.TestCase):\n    def test_one(self): pass\n',
            'tests/test_b.py': "import unittest, pathlib\nROOT = pathlib.Path(__file__).resolve().parents[1]\n"
                               "class Readers(unittest.TestCase):\n"
                               "    def test_doc(self): (ROOT / 'docs/run/SSH.md').read_text()\n",
            'kit/lib/ce_inventory.py': "RUNTIME_POLICY_DOCUMENTS = ('agents/ROLES.md',)\n", 'docs/run/SSH.md': 'one\n'})
        self.base = self.git('rev-parse', 'HEAD')
        self.commit('guide', {'docs/run/SSH.md': 'two\n'})

    def git(self, *args):
        return support.git(self.root, *args).stdout.strip()

    def commit(self, message, files):
        for name, text in files.items():
            (self.root / name).write_text(text)
        self.git('add', '.')
        self.git('commit', '-qm', message)

    def test_a_route_uses_the_installed_base_and_classifier_and_never_a_callers_shorter_base(self):
        with patch.object(ce_install, 'as_owner', side_effect=lambda words: words), \
                patch.object(ce_install, 'capture', side_effect=[
                    (0, self.base), (0, self.git('rev-parse', self.base + '^{tree}'))]):
            record = ce_install.release_document(self.root)
        rules = dict(shared_planner.read_rules(), always_run=['test_b'])
        # This is a mocked trusted adapter/record; it is never installed or claimed as native proof.
        with patch.multiple(CP, ROOT=self.root, INSTALLED=self.root), \
                patch.object(CP, 'trusted_classifier', return_value=shared_planner), \
                patch.object(shared_planner, 'read_rules', return_value=rules), \
                patch.object(shared_planner, 'protected_bytes', return_value=json.dumps(record).encode()):
            self.assertEqual(CP.plan('missing-caller-base'), {'tests': 'docs', 'modules': 'test_a,test_b'})
            dirt = self.root / 'untracked.txt'
            dirt.write_text('uncommitted candidate input\n')
            self.assertEqual(CP.classified(self.base)['tier'], 'V2')
            dirt.unlink()  # This test's disposable fixture, never the real worktree.
            self.commit('test delta', {'tests/test_b.py': 'import unittest\n# updated test\n'})
            self.assertEqual(CP.plan(self.base)['tests'], 'selected')
            # Candidate rules cannot omit an earlier runtime change since the installed ancestor.
            self.commit('runtime', {'kit/lib/changed.py': '# runtime delta\n'})
            short_base = self.git('rev-parse', 'HEAD')
            self.commit('later guide', {'docs/run/SSH.md': 'three\n'})
            self.assertEqual(CP.classified(short_base)['tier'], 'V3')
            self.assertEqual(CP.plan(short_base), {'tests': 'all', 'modules': ''})


class SuiteRunnerTests(unittest.TestCase):
    """tools/run-tests.py on throwaway test modules: what unittest reports, and what it alone would miss."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tests = pathlib.Path(d.name) / 'tests'
        self.tests.mkdir()
        # Every unit arms the native-port guard through tests/support (#236), here as in the real suite.
        for name in ('support.py', 'native_guard.py', 'celive.py', 'idle_clock.py', 'landlock.py'):
            (self.tests / name).symlink_to(ROOT / 'tests' / name)
        patcher = patch.multiple(RT, ROOT=pathlib.Path(d.name), TESTS=self.tests,
                                 DURATIONS=self.tests / 'durations.json',
                                 LOCAL_TIMES=self.tests / 'local-times.json')
        patcher.start()
        self.addCleanup(patcher.stop)

    def module(self, name, body):
        (self.tests / (name + '.py')).write_text(textwrap.dedent(body))

    def passing(self, name, count=1):
        self.module(name, 'import unittest\nclass T(unittest.TestCase):\n'
                          + ''.join(f'    def test_{i}(self): pass\n' for i in range(count)))

    def run_unit(self, names, check=None):
        return RT.run_unit((names[0], names, 1.0, check or {}))

    def test_a_passing_module_reports_its_tests_and_their_times(self):
        self.module('test_ok', '''
            import unittest
            class T(unittest.TestCase):
                def test_one(self): pass
                @unittest.skip('why')
                def test_two(self): pass
            ''')
        r = self.run_unit(['test_ok'])
        self.assertEqual((r['code'], r['ran'], r['skipped']), (0, 2, 1))
        self.assertEqual(sorted(r['started']), ['test_ok.T.test_one', 'test_ok.T.test_two'])
        self.assertIn('test_ok.T.test_one', r['tests'])

    def test_every_way_a_unit_can_fail_fails_it(self):
        bodies = {
            'test_fails': 'import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail("no")\n',
            'test_errors': 'import unittest\nclass T(unittest.TestCase):\n    def test_x(self): raise OSError\n',
            'test_empty': 'import unittest\n',
            'test_broken': 'import unittest\nraise ImportError("broken")\n',
            'test_quits': 'import os, unittest\nclass T(unittest.TestCase):\n    def test_x(self): os._exit(0)\n',
            'test_exits': 'import sys, unittest\nclass T(unittest.TestCase):\n    def test_x(self): sys.exit(0)\n',
            'test_class': 'import unittest\nclass T(unittest.TestCase):\n    @classmethod\n'
                          '    def setUpClass(cls): raise RuntimeError\n    def test_x(self): pass\n',
        }
        for name, body in bodies.items():
            with self.subTest(name):
                self.module(name, body)
                self.assertNotEqual(self.run_unit([name])['code'], 0)

    def test_an_early_exit_is_named_even_when_the_process_says_0(self):
        self.module('test_quits', 'import os, unittest\nclass T(unittest.TestCase):\n    def test_x(self): os._exit(0)\n')
        r = self.run_unit(['test_quits'])
        self.assertEqual(r['code'], 1)
        self.assertIn('wrote no result', r['output'])

    def test_a_part_whose_module_changed_after_listing_fails(self):
        self.passing('test_parts', 2)
        planned = ['test_parts.T.test_0', 'test_parts.T.test_1']
        self.assertEqual(self.run_unit(['test_parts.T.test_0'], {'test_parts': planned})['code'], 0)
        r = self.run_unit(['test_parts.T.test_0'], {'test_parts': planned + ['test_parts.T.test_gone']})
        self.assertEqual(r['code'], 1)
        self.assertIn('no longer has exactly the tests the plan listed', r['output'])

    def test_split_parts_cover_every_test_once_with_the_longest_alone(self):
        ids = [f'test_m.T.test_{i}' for i in range(9)]
        weights = {i: 0.1 for i in ids}
        weights[ids[4]] = 30.0
        parts = RT.split('test_m', list(reversed(ids)), 31.0, weights, 0.2)
        self.assertEqual(sorted(sum((p[1] for p in parts), [])), sorted(ids))
        alone = [p for p in parts if ids[4] in p[1]]
        self.assertEqual(alone[0][1], [ids[4]])
        self.assertAlmostEqual(alone[0][2], 30.2)
        self.assertEqual(len(parts), math.ceil(31.0 / RT.SPLIT_SECONDS))
        self.assertEqual(RT.split('test_m', list(reversed(ids)), 12.0, {}, 0.0),
                         RT.split('test_m', ids, 12.0, {}, 0.0), 'a split depends on the ids, never their order')
        three = RT.SPLIT_SECONDS * 3
        self.assertEqual([p[1] for p in RT.split('test_m', ids, three, {}, 0.0)], [ids[0::3], ids[1::3], ids[2::3]])

    def test_tests_without_a_measurement_share_what_the_module_has_left(self):
        ids = ['test_m.T.test_a', 'test_m.T.test_b', 'test_m.T.test_new']
        parts = RT.split('test_m', ids, 9.0, {'test_m.T.test_a': 4.0}, 1.0)
        self.assertEqual(sorted(sum((p[1] for p in parts), [])), sorted(ids))
        self.assertAlmostEqual(sum(p[2] for p in parts), 4.0 + 4.0 + len(parts) * 1.0)

    def main(self, *argv, env=None):
        out = io.StringIO()
        with patch('sys.stdout', out), patch.dict(os.environ, env or {}):
            try:
                code = RT.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def classes(self, name, sizes):
        """A module whose classes each record their setUpClass in one file, so a repeated setup is visible."""
        body = 'import os, unittest\nLOG = os.environ.get("CE_TEST_SETUP_LOG", os.devnull)\n'
        for c, size in enumerate(sizes):
            body += (f'class C{c}(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n'
                     f'        open(LOG, "a").write("C{c}\\n")\n'
                     + ''.join(f'    def test_{i}(self): pass\n' for i in range(size)))
        self.module(name, body)

    def local_file(self, times, **over):
        (self.tests / 'local-times.json').write_text(json.dumps(dict({'schema': RT.LOCAL, 'tree': None, 'modules': times}, **over)))

    def test_a_missing_or_malformed_local_file_only_falls_back_to_the_recorded_durations(self):
        self.classes('test_long', [6, 6, 6])
        self.passing('test_short', 2)
        (self.tests / 'durations.json').write_text(json.dumps({'test_long': 25.0, 'test_short': 1.0}))
        want = self.main('--list')
        self.assertEqual(want[0], 0)
        self.assertIn('test_long[1/3]', want[1])
        self.assertEqual(RT.local_times(), {})
        for raw in ('{not json', '[]', '"x"', '{"schema": "other", "modules": {"test_long": 1}}',
                    '{"schema": "%s", "modules": []}' % RT.LOCAL, '{"schema": "%s"}' % RT.LOCAL,
                    '{"schema": "%s", "modules": {"test_long": -1, "test_short": true, "x": 1, "test_gone": "no"}}' % RT.LOCAL,
                    '\udcff', '[' * 100000):
            with self.subTest(raw=raw[:40]):
                (self.tests / 'local-times.json').write_bytes(raw.encode('utf-8', 'surrogateescape'))
                self.assertEqual(self.main('--list'), want)
        self.assertEqual(self.main('--list', '--only', 'test_long.C0')[0], 0)

    def test_a_repeated_only_adds_up(self):
        """The last --only used to replace the earlier ones, so modules that never ran were reported green (#1340)."""
        for name, count in (('test_a', 2), ('test_b', 3), ('test_c', 4)):
            self.passing(name, count)
        want = self.main('--jobs', '1', '--only', 'test_a,test_b')
        self.assertEqual(want[0], 0)
        self.assertIn('Ran 5 tests in 2 units', want[1])
        code, text = self.main('--jobs', '1', '--only', 'test_a', '--only', 'test_b', '--only', 'test_a')
        self.assertEqual(code, 0)
        self.assertIn('Ran 5 tests in 2 units', text)
        self.assertIn('Unknown test modules: test_gone', str(self.main('--only', 'test_gone', '--only', 'test_a')[0]))

    def test_local_times_reorder_the_plan_and_fall_back_per_module(self):
        for name in ('test_a', 'test_b', 'test_c'):
            self.passing(name, 3)
        (self.tests / 'durations.json').write_text(json.dumps({'test_a': 1.0, 'test_b': 50.0, 'test_c': 2.0}))
        order = lambda: [l.split()[1] for l in self.main('--list')[1].splitlines()[1:]]
        self.assertEqual(order()[0], 'test_b[1/3]')
        self.local_file({'test_a': 40.0, 'test_b': 0.5})            # test_c has no local entry: recorded 2.0
        self.assertEqual(RT.local_times(), {'test_a': 40.0, 'test_b': 0.5})
        listing = order()
        self.assertEqual(listing[0], 'test_a', 'one class: the module stays one unit, started by its local time')
        self.assertLess(listing.index('test_c'), listing.index('test_b'))
        self.assertNotIn('test_b[1/3]', listing)

    def test_a_class_aware_split_never_runs_a_class_in_two_parts(self):
        self.classes('test_many', [4, 3, 3, 2, 1])
        self.classes('test_one', [8])
        ids = RT.test_ids('test_many')
        parts = RT.split_classes('test_many', ids, 45.0, {}, 0.0)
        self.assertGreater(len(parts), 1)
        self.assertEqual(sorted(sum((p[1] for p in parts), [])), sorted(ids), 'every test runs exactly once')
        owner = {}
        for label, names, _ in parts:
            for ident in names:
                self.assertEqual(owner.setdefault(ident.rsplit('.', 1)[0], label), label, ident + ' shares its class')
        self.assertAlmostEqual(sum(p[2] for p in parts), 45.0)
        self.assertIsNone(RT.split_classes('test_one', RT.test_ids('test_one'), 45.0, {}, 0.0),
                          'one class (its setup is the time) is never split')
        units, listed = RT.plan_units(['test_many', 'test_one'], {'test_many': 45.0, 'test_one': 100.0},
                                      classes={'test_many', 'test_one'})
        self.assertEqual(units[0], ('test_one', ['test_one'], 100.0), 'started first by its real time')
        self.assertEqual(sorted(sum((u[1] for u in units if u[0].startswith('test_many[')), [])), sorted(ids))
        # Run every part for real: each class's setUpClass runs once and every test once.
        log = self.tests / 'setup.log'
        with patch.dict(os.environ, {'CE_TEST_SETUP_LOG': str(log)}):
            results = [RT.run_unit(u) for u in RT.processes(units, listed)]
        self.assertEqual([r['code'] for r in results], [0] * len(units))
        self.assertEqual(sum(r['ran'] for r in results), 13 + 8)
        self.assertEqual(sorted(log.read_text().split()), ['C0', 'C0', 'C1', 'C2', 'C3', 'C4'],
                         'test_many: one setup per class; test_one: its one setup')

    def test_selected_classes_split_by_class_without_widening_the_selection(self):
        self.classes('test_many', [3, 3, 3])
        units, listed = RT.selector_units(['test_many.C0', 'test_many.C1'], {'test_many': 90.0}, {'test_many'})
        self.assertEqual(sorted(sum((u[1] for u in units), [])),
                         sorted(i for i in listed['test_many'] if '.C2.' not in i))
        self.assertEqual({u[1][0].rsplit('.', 1)[0] for u in units}, {'test_many.C0', 'test_many.C1'})
        one, _ = RT.selector_units(['test_many.C0'], {'test_many': 90.0}, {'test_many'})
        self.assertEqual([u[1] for u in one], [[f'test_many.C0.test_{i}' for i in range(3)]])

    def timings(self, folder, modules=None, shard='1/1', ok=True):
        folder.mkdir(parents=True, exist_ok=True)
        rows = {m: {'tests': 3.0, 'overhead': 1.0, 'processes': 1} for m in (modules or RT.modules())}
        (folder / ('t-' + shard.replace('/', '-') + '.json')).write_text(json.dumps(
            {'schema': RT.TIMINGS, 'tree': 'a' * 40, 'shard': shard, 'ok': ok, 'modules': rows}))
        return str(folder)

    def test_the_local_times_come_only_from_one_green_whole_suite_run(self):
        self.passing('test_a')
        self.passing('test_b')
        root = RT.ROOT / 'rec'
        good = self.timings(root / 'good')
        self.assertEqual(self.main('--record-local', good)[0], 0)
        self.assertEqual(json.loads((self.tests / 'local-times.json').read_text()),
                         {'schema': RT.LOCAL, 'tree': 'a' * 40, 'modules': {'test_a': 4.0, 'test_b': 4.0}})
        self.assertEqual(RT.local_times(), {'test_a': 4.0, 'test_b': 4.0})
        (self.tests / 'local-times.json').unlink()
        bad = {'partial': self.timings(root / 'partial', ['test_a']), 'failed': self.timings(root / 'failed', ok=False),
               'shard': self.timings(root / 'shard', shard='1/2'), 'none': str(root / 'none')}
        two = pathlib.Path(self.timings(root / 'two'))
        (two / 'again.json').write_text((two / 't-1-1.json').read_text())
        bad['two'] = str(two)
        for name, raw in (('not-timings', b'{}'), ('not-json', b'not json'), ('a-list', b'[]'),
                          ('malformed-module', timings({'test_a': 1.0, 'test_b': 1.0, '../x': 1.0}))):
            (root / name).mkdir()
            (root / name / 't.json').write_bytes(raw)
            bad[name] = str(root / name)
        for name, folder in bad.items():
            with self.subTest(name):
                (root / 'none').mkdir(parents=True, exist_ok=True)
                self.assertNotEqual(self.main('--record-local', folder)[0], 0)
                self.assertFalse((self.tests / 'local-times.json').exists())

    def test_a_module_recorded_from_its_own_class_split_run_keeps_its_real_total(self):
        """Three classes of 5 s setUpClass: run 1 (no file) is one process of ~15 s; the next run splits it in two
        parts, each carrying only its own classes' setup. The local record is the sum, not the mean."""
        self.passing('test_big')
        root = RT.ROOT / 'rec-split'

        def run(folder, tests, overhead, processes):
            folder.mkdir(parents=True)
            (folder / 't.json').write_text(json.dumps({'schema': RT.TIMINGS, 'tree': 'a' * 40, 'shard': '1/1', 'ok': True,
                'modules': {'test_big': {'tests': tests, 'overhead': overhead, 'processes': processes}}}))
            return str(folder)

        first = run(root / 'first', 0.2, 15.0, 1)
        self.assertEqual(self.main('--record-local', first)[0], 0)
        self.assertEqual(RT.local_times(), {'test_big': 15.2})
        second = run(root / 'second', 0.2, 7.69, 2)            # wall 15.4 s over two class-split processes
        self.assertEqual(self.main('--record-local', second)[0], 0)
        recorded = RT.local_times()['test_big']
        self.assertAlmostEqual(recorded, 15.6, delta=0.2)
        self.assertGreater(recorded, 15.0, 'the recorded time stays about the real total, not the 7.7 s mean')

    def test_a_part_holding_several_classes_runs_each_setup_once(self):
        names = ['C1', 'C10', 'C1_x', 'D', 'C2']
        body = 'import os, unittest\nLOG = os.environ.get("CE_TEST_SETUP_LOG", os.devnull)\n'
        for n in names:
            body += (f'class {n}(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n'
                     f'        open(LOG, "a").write("{n}\\n")\n'
                     + ''.join(f'    def test_{i}(self): pass\n' for i in range(2)))
        self.module('test_names', body)
        ids = RT.test_ids('test_names')
        parts = RT.split_classes('test_names', ids, 20.0, {}, 0.0)
        self.assertEqual(len(parts), 2, 'five classes in two parts: some part holds several classes')
        self.assertGreater(max(len({i.rsplit('.', 1)[0] for i in p[1]}) for p in parts), 1)
        units = [(label, names_, seconds) for label, names_, seconds in parts]
        log = self.tests / 'setup.log'
        with patch.dict(os.environ, {'CE_TEST_SETUP_LOG': str(log)}):
            results = [RT.run_unit(u) for u in RT.processes(units, {'test_names': ids})]
        self.assertEqual([r['code'] for r in results], [0] * len(units))
        self.assertEqual(sum(r['ran'] for r in results), 10)
        self.assertEqual(sorted(log.read_text().split()), sorted(names), 'each setUpClass ran exactly once')

    def test_the_durations_check_names_every_gap(self):
        self.module('test_a', 'x = 1\n')
        self.module('test_b', 'x = 1\n')
        (self.tests / 'durations.json').write_text(json.dumps({'test_a': 1.0, 'test_b': 2.0}))
        self.assertEqual(self.main('--check-durations')[0], 0)
        cases = {'missing': ({'test_a': 1.0}, 'test_b has no recorded duration'),
                 'stale': ({'test_a': 1.0, 'test_b': 2.0, 'test_gone': 1.0}, 'test_gone'),
                 'not a time': ({'test_a': 1.0, 'test_b': -2}, 'is not a time'),
                 'not a number': ({'test_a': 1.0, 'test_b': 'fast'}, 'is not a time'),
                 'a flag': ({'test_a': 1.0, 'test_b': True}, 'is not a time')}
        for name, (data, words) in cases.items():
            with self.subTest(name):
                (self.tests / 'durations.json').write_text(json.dumps(data))
                code, out = self.main('--check-durations')
                self.assertEqual(code, 1)
                self.assertIn(words, out)
        for raw in ('[]', '{not json'):
            (self.tests / 'durations.json').write_text(raw)
            self.assertEqual(self.main('--check-durations')[0], 1)

    def git_tree(self):
        """The tree of a commit holding the test modules written so far (made once per test)."""
        if not hasattr(self, 'tree'):
            support.git_repo(RT.ROOT, {p.relative_to(RT.ROOT).as_posix(): p.read_text() for p in self.tests.glob('*.py')})
            self.tree = support.git(RT.ROOT, 'rev-parse', 'HEAD^{tree}').stdout.strip()
        return self.tree

    def test_the_summary_and_the_timings_name_every_skip_reason_with_its_number(self):
        """A skipped test never reads as a passed one: the gate has no other run behind it."""
        self.module('test_skips', """
            import unittest
            class T(unittest.TestCase):
                def test_ok(self): pass
                @unittest.skip('the engine dependencies are not installed')
                def test_one(self): pass
                def test_two(self): self.skipTest('the engine dependencies are not installed')
                def test_three(self): self.skipTest('no display\\nhere ' + 'x' * 500)
            class Fixture(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise unittest.SkipTest('the whole class')
                def test_a(self): pass
                def test_b(self): pass
                def test_c(self): pass
            """)
        self.passing('test_ok')
        out = RT.ROOT / 't.json'
        code, text = self.main('--jobs', '1', '--timings-out', str(out))
        self.assertEqual(code, 0, text)
        skips = json.loads(out.read_text())['skips']
        self.assertEqual(skips.pop('the engine dependencies are not installed'), 2)
        self.assertEqual(skips.pop('the whole class'), 3)
        (long, count), = skips.items()
        self.assertEqual((count, long[:16], len(long)), (1, 'no display here ', 200))
        self.assertIn('Skipped, not passed: 6 tests', text)
        self.assertIn('  2  the engine dependencies are not installed\n', text)
        code, text = self.main('--jobs', '1', '--only', 'test_ok', '--timings-out', str(out))
        self.assertEqual(json.loads(out.read_text())['skips'], {})
        self.assertNotIn('Skipped', text)

    def test_bad_shard_and_jobs_values_are_refused(self):
        self.passing('test_ok')
        for argv, words in ((['--shard', '3/2'], '1 <= I <= N'), (['--jobs', 'many'], '--jobs')):
            with self.subTest(argv=argv):
                code, out = self.main(*argv)
                self.assertIn(words, str(code) + out)

    def test_a_split_module_runs_every_test_once_whatever_order_each_process_loads(self):
        """A loader whose order follows hash randomisation once made two parts run the same half of a split module,
        so its failing test never ran. The parts run the test ids of one plan."""
        body = 'import unittest\nclass T(unittest.TestCase):\n' + ''.join(
            f'    def test_{i}(self): pass\n' for i in range(7)) + (
            "    def test_fails(self): self.fail('this test must run')\n"
            'def load_tests(loader, tests, pattern):\n'
            '    return unittest.TestSuite(set(loader.loadTestsFromTestCase(T)))\n')
        self.module('test_set', body)
        self.passing('test_b', 3)
        (self.tests / 'durations.json').write_text(json.dumps({'test_set': RT.SPLIT_SECONDS * 5, 'test_b': 1.0}))
        out = RT.ROOT / 't.json'
        code, text = self.main('--jobs', '2', '--timings-out', str(out))
        measured = json.loads(out.read_text())
        self.assertGreater(len([u for u in measured['units'] if u.startswith('test_set[')]), 1)
        self.assertEqual(measured['ran'], 8 + 3, 'every test ran exactly once across the parts')
        self.assertEqual((code, len(measured['failed_units'])), (1, 1), 'the failing test ran and failed its part')
        self.assertEqual(measured['failure_sites'], {'test_set.T.test_fails': 'AssertionError at test_set.py line 10'})

    def test_the_shards_run_every_test_once_and_measure_it(self):
        for name in ('test_b', 'test_c'):
            self.passing(name, 4)
        # A loader whose order follows hash randomisation: shards that plan for themselves must still agree.
        self.module('test_a', 'import unittest\nclass T(unittest.TestCase):\n'
                    + ''.join(f'    def test_{i}(self): pass\n' for i in range(4))
                    + 'def load_tests(loader, tests, pattern):\n'
                      '    return unittest.TestSuite(set(loader.loadTestsFromTestCase(T)))\n')
        (self.tests / 'durations.json').write_text(json.dumps({'test_a': RT.SPLIT_SECONDS * 2.25}))
        tree, seen = self.git_tree(), []
        for index in (1, 2):
            out = RT.ROOT / f't{index}.json'
            code, text = self.main('--shard', f'{index}/2', '--jobs', '2', '--timings-out', str(out),
                                   env={'PYTHONHASHSEED': str(index * 2 - 1)})
            self.assertEqual(code, 0, text)
            measured = json.loads(out.read_text())
            self.assertEqual((measured['schema'], measured['shard'], measured['ok'], measured['tree']),
                             (RT.TIMINGS, f'{index}/2', True, tree))
            seen.append(measured)
        self.assertEqual(sum(m['ran'] for m in seen), 12)
        self.assertEqual(set().union(*(m['modules'] for m in seen)), {'test_a', 'test_b', 'test_c'})
        self.assertEqual(sum(m['modules'].get('test_a', {}).get('processes', 0) for m in seen), 3)

    def test_a_failing_shard_fails_and_says_which_unit(self):
        self.module('test_bad', 'import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail("broken")\n')
        self.passing('test_ok')
        code, out = self.main('--jobs', '2')
        self.assertEqual(code, 1)
        self.assertIn('===== FAIL test_bad', out)
        self.assertIn('FAILED: test_bad', out)

        self.module('test_memory', '''
            import unittest
            class T(unittest.TestCase):
                def test_oom(self):
                    raise MemoryError('fixture only')
            ''')
        report = RT.ROOT / 'memory.json'
        code, log = self.main('--only', 'test_memory', '--jobs', '1', '--timings-out', str(report))
        self.assertNotEqual(code, 0)
        self.assertIn('memory cap exceeded: test_memory', log)
        row = json.loads(report.read_text())
        self.assertFalse(row['ok'])
        self.assertEqual(row['failed_tests']['test_memory'], [])
        with patch('sys.stdout', new_callable=io.StringIO) as annotations:
            tool('ci-groups').summary(row, io.StringIO())
        self.assertIn('test_memory.T.test_oom — MemoryError at test_memory.py line 5', annotations.getvalue())
        self.assertNotIn('fixture only', annotations.getvalue())

    def test_a_failed_unit_names_every_failing_and_erroring_subtest_even_past_the_cut(self):
        """#391: the log keeps only the tail of a long unit's output; every FAIL/ERROR header is still named."""
        self.module('test_many', '''
            import unittest
            class T(unittest.TestCase):
                def test_fail(self):
                    for i in range(24):
                        with self.subTest(case=i, pad='x' * 200):
                            self.fail('broken ' + 'y' * 300)
                def test_error(self):
                    for i in range(5):
                        with self.subTest(case=i):
                            raise OSError('gone ' + 'z' * 300)
            ''')
        report = RT.ROOT / 'subtests.json'
        code, out = self.main('--jobs', '1', '--timings-out', str(report))
        self.assertEqual(code, 1)
        for i in range(24):
            self.assertIn(f"FAIL: test_fail (test_many.T.test_fail) (case={i}, pad=", out)
        for i in range(5):
            self.assertIn(f"ERROR: test_error (test_many.T.test_error) (case={i})", out)
        self.assertRegex(out, r'first \d+ of \d+ characters cut')
        row = json.loads(report.read_text())
        ids = row['failed_tests']['test_many']
        self.assertEqual(len(ids), 29)
        self.assertEqual(set(ids), set(row['failure_sites']))
        for test in ids:
            self.assertRegex(test, r'^test_many\.T\.test_(fail|error)@[0-9a-f]{64}$')
            site = 'AssertionError at test_many.py line 7' if '.test_fail@' in test else 'OSError at test_many.py line 11'
            self.assertEqual(row['failure_sites'][test], site)
        with patch('sys.stdout', new_callable=io.StringIO) as annotations:
            tool('ci-groups').summary(row, io.StringIO())
        text = annotations.getvalue()
        self.assertIn('AssertionError at test_many.py line 7', text)
        self.assertIn('and 19 more', text)
        self.assertNotRegex(text, r'case=|pad=|broken |gone ')

    def test_record_with_only_updates_just_those_modules(self):
        self.passing('test_a')
        self.passing('test_b')
        (self.tests / 'durations.json').write_text(json.dumps({'test_a': 7.0, 'test_b': 100.0}))
        self.assertEqual(self.main('--record', '--only', 'test_b', '--jobs', '1')[0], 0)
        data = json.loads((self.tests / 'durations.json').read_text())
        self.assertEqual(data['test_a'], 7.0)
        self.assertLess(data['test_b'], 100.0)

    def test_jobs_auto_oversubscribes_only_the_small_machines_it_was_measured_on(self):
        with patch.object(RT.os, 'sched_getaffinity', return_value={0, 1}):
            self.assertEqual(RT.cpus(), 2)
        for cpus, jobs in ((2, 2 * RT.OVERSUBSCRIBE), (RT.OVERSUBSCRIBE_CPUS, RT.OVERSUBSCRIBE_CPUS * RT.OVERSUBSCRIBE),
                           (24, 24)):
            with self.subTest(cpus=cpus), patch.object(RT, 'cpus', return_value=cpus):
                self.assertEqual(RT.auto_jobs(), jobs)
        self.passing('test_a')
        with patch.object(RT, 'cpus', return_value=3):
            code, out = self.main()
        self.assertIn(f'on {3 * RT.OVERSUBSCRIBE} processes', out)

    def test_repro_139_git_tree_truncates_checkout_helpers_and_provokes_empty_import(self):
        """Temporary hosted CI reproducer for os#139: proves SuiteRunnerTests.git_tree() rewrites
        ROOT/tests/*.py through symlinks and provokes the exact empty-module AttributeError."""
        import shutil
        import subprocess
        import sys
        import threading
        import time

        helpers = ('support.py', 'native_guard.py', 'celive.py', 'idle_clock.py', 'landlock.py')
        before = {
            name: (st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            for name in helpers
            for st in ((ROOT / 'tests' / name).stat(),)
        }
        time.sleep(0.02)
        self.passing('test_repro')
        self.git_tree()
        after = {
            name: (st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            for name in helpers
            for st in ((ROOT / 'tests' / name).stat(),)
        }
        mutated = [name for name in helpers if before[name] != after[name]]

        # Provoke the exact os#139 AttributeError using the exact SuiteRunnerTests symlink + support.git_repo pattern.
        provoked = None
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            fake_checkout_tests = base / 'checkout' / 'tests'
            fake_checkout_tests.mkdir(parents=True)
            for name in helpers:
                shutil.copy2(ROOT / 'tests' / name, fake_checkout_tests / name)
            fake_unit = base / 'unit'
            fake_unit_tests = fake_unit / 'tests'
            fake_unit_tests.mkdir(parents=True)
            for name in helpers:
                (fake_unit_tests / name).symlink_to(fake_checkout_tests / name)
            (fake_unit_tests / 'test_a.py').write_text('import unittest\n')

            stop = threading.Event()
            writer_errors = []

            def writer():
                # Exact call from SuiteRunnerTests.git_tree(): support.git_repo writes through symlinks.
                files = {p.relative_to(fake_unit).as_posix(): p.read_text() for p in fake_unit_tests.glob('*.py')}
                while not stop.is_set():
                    try:
                        shutil.rmtree(fake_unit / '.git', ignore_errors=True)
                        support.git_repo(fake_unit, files)
                    except Exception as exc:
                        writer_errors.append(repr(exc))
                        break

            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            child_code = (
                'import importlib, sys, time, traceback\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'deadline = time.monotonic() + 12.0\n'
                'attempts = 0\n'
                'while time.monotonic() < deadline:\n'
                '    attempts += 1\n'
                '    importlib.invalidate_caches()\n'
                '    for mod in ("native_guard", "landlock"):\n'
                '        sys.modules.pop(mod, None)\n'
                '    try:\n'
                '        import landlock, native_guard\n'
                '        _ = landlock.HIDDEN_ENV\n'
                '        _ = native_guard.install\n'
                '    except AttributeError:\n'
                '        print(f"PROVOKED after {attempts} attempts:")\n'
                '        traceback.print_exc()\n'
                '        sys.exit(42)\n'
                '    except SyntaxError:\n'
                '        print(f"PROVOKED SyntaxError (partial write) after {attempts} attempts:")\n'
                '        traceback.print_exc()\n'
                '        sys.exit(42)\n'
                'print(f"NOT_PROVOKED after {attempts} attempts")\n'
                'sys.exit(0)\n'
            )
            try:
                proc = subprocess.run(
                    [sys.executable, '-I', '-c', child_code, str(fake_checkout_tests)],
                    capture_output=True, text=True, timeout=20, cwd=str(fake_checkout_tests),
                )
            finally:
                stop.set()
                thread.join(timeout=5)
            provoked = (proc.returncode, (proc.stdout + proc.stderr).strip(), writer_errors)

        self.assertEqual(
            (mutated, provoked[0]),
            ([], 0),
            f'os#139 reproducer hit:\nmutated ROOT/tests files={mutated}\n'
            f'child rc={provoked[0]} writer_errors={provoked[2]}\n{provoked[1]}',
        )


if __name__ == '__main__':
    unittest.main()
