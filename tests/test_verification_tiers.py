"""Verification selection DATA and fail-closed P1 execution; no fixture is a certificate."""
import support

import contextlib
import copy
import importlib.util
import importlib.machinery
import io
import json
import os
import pathlib
import py_compile
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from support import ROOT, tool
import ce_ci_plan as planner
import ce_inventory
import ce_install


class TierTests(unittest.TestCase):
    def setUp(self):
        self.rules = planner.read_rules()
        self.sensitive = planner.installer_inputs()

    def test_the_existing_installer_inventory_is_used_without_policy_changes(self):
        self.assertEqual(self.sensitive, ce_inventory.INSTALL_SENSITIVE)
        for path in ('kit/lib/x.py', 'kit/browser/engine/test/x.js', 'install.sh', 'docs/run/ADMIN.md'):
            self.assertEqual(planner.path_tier([path], self.rules, self.sensitive), 'V3', path)

    def test_all_path_classes_and_the_highest_tier_win(self):
        rows = {'docs/build/REBUILD.md': 'V0', 'README.md': 'V0', 'docs/images/map.png': 'V0',
                'VERSION': 'V0r', 'CHANGELOG.md': 'V0r', 'changes/fix.md': 'V0r', 'SHA256SUMS': 'V0r',
                'tests/durations.json': 'V0r',
                'tests/test_example.py': 'V1', 'tests/fake.py': 'V1', 'tests/fixtures/sample.json': 'V1',
                'tests/run.sh': 'V2', 'tests/support.py': 'V2', 'tests/native_guard.py': 'V2',
                'tools/ci-plan.py': 'V2', 'vendor/readme.md': 'V2',
                'unknown.file': 'V2', 'kit/lib/example.py': 'V3'}
        for path, tier in rows.items():
            with self.subTest(path):
                self.assertEqual(planner.path_tier([path], self.rules, self.sensitive), tier)
                self.assertEqual(planner.path_tier(['README.md', path], self.rules, self.sensitive), tier)
        for paths in ([], ['../README.md'], ['/tmp/README.md'], ['docs\\README.md']):
            self.assertEqual(planner.path_tier(paths, self.rules, self.sensitive), 'V2')

    def tree(self, files=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = pathlib.Path(directory.name)
        support.git_repo(root, files or {'README.md': 'one\n'})
        (root / 'tests').mkdir(exist_ok=True)
        (root / 'tests/test_guard.py').write_text('class Guard:\n    def test_guard(self): pass\n')
        return root

    def test_renames_and_deletions_keep_both_names_and_a_nonancestor_is_refused(self):
        root = self.tree({'kit/lib/old.py': '# same\n'})
        support.git(root, 'config', 'diff.renames', 'true')
        base = support.git(root, 'rev-parse', 'HEAD').stdout.strip()
        (root / 'docs').mkdir()
        support.git(root, 'mv', 'kit/lib/old.py', 'docs/new.md')
        support.git(root, 'commit', '-qm', 'rename')
        self.assertEqual(set(planner.changed(root, base)), {'kit/lib/old.py', 'docs/new.md'})
        with self.assertRaises(ValueError):
            planner.changed(root, 'missing-base')
        support.git(root, 'switch', '--orphan', 'unrelated')
        (root / 'other').write_text('other')
        support.git(root, 'add', 'other')
        support.git(root, 'commit', '-qm', 'unrelated')
        with self.assertRaises(ValueError):
            planner.changed(root, base)

    def test_test_helpers_select_importing_modules_transitively_plus_always_run(self):
        root = self.tree()
        (root / 'tests/test_one.py').write_text('import helper\n')
        (root / 'tests/test_two.py').write_text('from test_one import case\n')
        rules = copy.deepcopy(self.rules)
        rules['always_run'] = ['test_guard']
        plan = planner.proposal(root, ['tests/helper.py'], rules=rules, sensitive=self.sensitive)
        self.assertEqual(plan['path_tier'], 'V1')
        self.assertEqual(plan['selectors'], ['test_guard', 'test_one', 'test_two'])
        for unknown in ('tests/unmapped.py', 'tests/helpers/nested.py', 'tests/fixtures/unread.json'):
            self.assertEqual(planner.proposal(root, [unknown], rules=rules,
                                             sensitive=self.sensitive)['path_tier'], 'V2')

    def test_an_unregistered_scanner_or_missing_always_run_id_forces_full_verification(self):
        root = self.tree()
        (root / 'tests/test_new.py').write_text(
            'import support\nTREE = support.ROOT / "kit"\nclass Scan:\n'
            '    def test_scan(self):\n        return list(TREE.rglob("*.py"))\n')
        rules = copy.deepcopy(self.rules)
        rules['always_run'] = ['test_guard']
        plan = planner.proposal(root, ['tests/test_new.py'], rules=rules, sensitive=self.sensitive)
        self.assertEqual(plan['path_tier'], 'V2')
        self.assertIn('test_new.Scan', plan['reasons'][0])
        rules['always_run'].append('test_new.Scan')
        self.assertEqual(planner.proposal(root, ['tests/test_new.py'], rules=rules,
                                         sensitive=self.sensitive)['path_tier'], 'V1')
        rules['always_run'].append('test_guard.Missing')
        self.assertEqual(planner.proposal(root, ['tests/test_new.py'], rules=rules,
                                         sensitive=self.sensitive)['path_tier'], 'V2')

    def test_missing_current_installed_base_keeps_execution_full_even_for_guide_data(self):
        root = self.tree()
        base = support.git(root, 'rev-parse', 'HEAD').stdout.strip()
        (root / 'README.md').write_text('changed\n')
        support.git(root, 'add', 'README.md')
        support.git(root, 'commit', '-qm', 'guide')
        rules = copy.deepcopy(self.rules)
        rules['always_run'] = ['test_guard']
        with patch.object(planner, 'read_rules', return_value=rules), \
                patch.object(planner, 'protected_bytes', side_effect=FileNotFoundError('no current record')):
            result = planner.verification_plan(root, base)
        self.assertEqual(result['tier'], 'V2')
        self.assertIsNone(result['certificate_base'])
        self.assertFalse(result['certificate'])
        self.assertIn('no valid current installed ancestor', result['reasons'][0])
        self.assertEqual(result['selectors'], ['test_guard'])

    def test_only_an_exact_current_installed_ancestor_can_lower_the_tier(self):
        root = self.tree()
        (root / 'VERSION').write_text('4.6.75\n')
        support.git(root, 'add', '.')
        support.git(root, 'commit', '-qm', 'test fixture')
        base = support.git(root, 'rev-parse', 'HEAD').stdout.strip()
        tree = support.git(root, 'rev-parse', 'HEAD^{tree}').stdout.strip()
        (root / 'README.md').write_text('changed\n')
        support.git(root, 'commit', '-qam', 'guide')
        rules = copy.deepcopy(self.rules)
        rules['always_run'] = ['test_guard']
        with patch.object(ce_install, 'as_owner', side_effect=lambda words: words), \
                patch.object(ce_install, 'capture', side_effect=[(0, base), (0, tree)]):
            record = ce_install.release_document(root)
        self.assertEqual(record['schema_version'], 1)
        self.assertNotIn('schema', record)
        with patch.object(planner, 'protected_bytes', return_value=json.dumps(record).encode()) as read, \
                patch.object(planner, 'read_rules', return_value=rules):
            result = planner.verification_plan(root, 'unusable-caller-base')
        read.assert_called_once_with(pathlib.Path('/usr/local/lib/ce-dev/release.json'))
        self.assertEqual((result['tier'], result['installed_base']), ('V0', base))
        self.assertIsNone(result['certificate_base'])
        self.assertFalse(result['certificate'])
        cases = [(dict(record, schema_version=value), 'invalid installed release schema')
                 for value in ('1', True, 0, 2, None)]
        cases += [(dict(record, source_commit='HEAD'), 'invalid installed source identity'),
                  (dict(record, source_tree='0' * 40), 'installed source tree mismatch'),
                  (dict(record, source_commit=None), 'invalid installed source identity'),
                  ({'schema': 1, 'source_commit': base, 'source_tree': tree}, 'invalid installed release schema')]
        with patch.object(planner, 'read_rules', return_value=rules):
            with patch.object(planner, 'protected_bytes', return_value=json.dumps(record).encode()):
                self.assertEqual(planner.verification_plan(root, base)['tier'], 'V0')
            for data, reason in cases:
                with self.subTest(data=data), patch.object(planner, 'protected_bytes', return_value=json.dumps(data).encode()):
                    with self.assertRaisesRegex(ValueError, reason):
                        planner.installed_ancestor(root, 'HEAD')
                    result = planner.verification_plan(root, base)
                    self.assertEqual(result['tier'], 'V2')
                    self.assertTrue(result['reasons'][0].startswith('no valid current installed ancestor:'))
                    self.assertIn(reason, result['reasons'][0])
                    self.assertNotIn('scanner', ' '.join(result['reasons']))
        support.git(root, 'switch', '--orphan', 'unrelated')
        (root / 'other').write_text('other')
        support.git(root, 'add', '.')
        support.git(root, 'commit', '-qm', 'unrelated')
        with patch.object(planner, 'protected_bytes', return_value=json.dumps(record).encode()), \
                patch.object(planner, 'read_rules', return_value=rules):
            with self.assertRaisesRegex(ValueError, 'not an ancestor'):
                planner.installed_ancestor(root, 'HEAD')
            result = planner.verification_plan(root, 'HEAD')
            self.assertEqual(result['tier'], 'V2')
            self.assertIn('not an ancestor', ' '.join(result['reasons']))

    def test_protected_record_refuses_writable_nonroot_symlink_and_changed_reads(self):
        root = self.tree()
        record = root / 'record.json'
        record.write_bytes(b'{}')
        original_lstat, original_fstat = pathlib.Path.lstat, os.fstat
        def metadata(value, **changes):
            from types import SimpleNamespace
            return SimpleNamespace(**{**{n: getattr(value, n) for n in (
                'st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_gid', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}, **changes})
        def rooted(path):
            return metadata(original_lstat(path), st_uid=0, st_mode=original_lstat(path).st_mode & ~0o022)
        for label, change in [('nonroot', {'st_uid': 1000}), ('writable', {'st_mode': stat.S_IFREG | 0o666}),
                              ('notregular', {'st_mode': stat.S_IFIFO | 0o600}), ('too large', {'st_size': 1024 * 1024 + 1})]:
            with self.subTest(label=label), patch.object(pathlib.Path, 'lstat', rooted), \
                    patch.object(os, 'fstat', side_effect=lambda fd, c=change: metadata(original_fstat(fd), **c)):
                with self.assertRaises(ValueError):
                    planner.protected_bytes(record)
        with patch.object(pathlib.Path, 'lstat', rooted), patch.object(os, 'fstat', side_effect=lambda fd: metadata(original_fstat(fd), st_uid=0)):
            self.assertEqual(planner.protected_bytes(record), b'{}')
            alias = root / 'alias.json'
            alias.symlink_to(record)
            with self.assertRaises(OSError):
                planner.protected_bytes(alias)
        count = [0]
        def moving(fd):
            count[0] += 1
            return metadata(original_fstat(fd), st_uid=0, st_ino=original_fstat(fd).st_ino + count[0])
        with patch.object(pathlib.Path, 'lstat', rooted), patch.object(os, 'fstat', moving):
            with self.assertRaisesRegex(ValueError, 'changed during read'):
                planner.protected_bytes(record)

    def test_missing_certificate_never_downgrades_installer_changes(self):
        root = self.tree({'kit/lib/old.py': '# old\n'})
        base = support.git(root, 'rev-parse', 'HEAD').stdout.strip()
        (root / 'kit/lib/old.py').write_text('# changed\n')
        support.git(root, 'add', 'kit/lib/old.py')
        support.git(root, 'commit', '-qm', 'installer')
        with patch.object(planner, 'protected_bytes', side_effect=FileNotFoundError('no current record')):
            result = planner.verification_plan(root, base)
        self.assertEqual(result['tier'], 'V3')
        self.assertFalse(result['certificate'])

    def test_planner_and_rule_failures_are_full_verification_not_a_partial_pass(self):
        root = self.tree()
        with patch.object(planner, 'read_rules', side_effect=ValueError('bad rules')), \
                patch.object(planner, 'protected_bytes', side_effect=FileNotFoundError('no current record')):
            result = planner.verification_plan(root, 'HEAD')
        self.assertEqual(result['tier'], 'V2')
        self.assertFalse(result['certificate'])
        self.assertTrue(any('planner uncertainty' in r for r in result['reasons']))
        with patch.object(planner, 'installer_inputs', side_effect=ValueError('bad inventory')), \
                patch.object(planner, 'protected_bytes', side_effect=FileNotFoundError('no current record')):
            result = planner.verification_plan(root, 'HEAD')
        self.assertEqual(result['tier'], 'V2')
        self.assertTrue(any('bad inventory' in r for r in result['reasons']))
        rules = root / 'bad-rules.json'
        rules.write_text(json.dumps({'schema': 'unexpected'}))
        with self.assertRaises(ValueError):
            planner.read_rules(rules)

    def test_class_and_test_selectors_form_one_union_and_keep_the_whole_inventory(self):
        runner = tool('run-tests')
        ids = ['test_example.Case.test_a', 'test_example.Case.test_b', 'test_example.Other.test_c']
        with patch.object(runner, 'modules', return_value=['test_example']), \
                patch.object(runner, 'list_tests', return_value={'test_example': ids}):
            units, listed = runner.selector_units(
                ['test_example.Case', 'test_example.Case.test_a'], {'test_example': 30.0})
            self.assertEqual(sorted(n for _, names, _ in units for n in names), ids[:2])
            self.assertEqual(listed, {'test_example': ids})
            self.assertTrue(all(check == {'test_example': ids}
                                for _, _, _, check in runner.processes(units, listed)))
            with self.assertRaises(SystemExit):
                runner.selector_units(['test_example.Missing'], {})
        for names in ([], ['../test_example'], ['test_example;exit']):
            with self.subTest(names), self.assertRaises(SystemExit):
                runner.selector_units(names, {})

    def test_the_existing_hygiene_unit_is_first_without_adding_duplicate_test_ids(self):
        runner = tool('run-tests')
        self.assertTrue(runner.hygiene_unit(('test_tools', ['test_tools'], 1.0)))
        self.assertTrue(runner.hygiene_unit(('test_tools[1/3]',
            ['test_tools.SuiteHygieneTests.test_one_main_guard_at_the_end_of_every_file'], 1.0)))
        self.assertFalse(runner.hygiene_unit(('test_other', ['test_other'], 1.0)))

    def test_only_the_hygiene_class_runs_before_the_other_units(self):
        runner = tool('run-tests')
        rules = ['test_tools.SuiteHygieneTests.test_' + c for c in 'ab']
        others = [f'test_tools.{c}.test_{n}' for c in ('Lock', 'Plan', 'Style') for n in 'abc']
        seconds = 3 * runner.SPLIT_SECONDS
        for classes in ({'test_tools'}, set()):      # whole classes (local times), or test by test
            with self.subTest(classes=classes), \
                    patch.object(runner, 'list_tests', return_value={'test_tools': [*rules, *others]}):
                units, _ = runner.plan_units(['test_tools'], {'test_tools': seconds}, classes=classes)
                first = [names for label, names, _ in units if runner.hygiene_unit((label, names))]
                self.assertEqual(first, [rules])
                self.assertEqual(sorted(n for _, names, _ in units for n in names), sorted([*rules, *others]))
                self.assertEqual(sorted(label for label, _, _ in units),
                                 [f'test_tools[{i}/{len(units)}]' for i in range(1, len(units) + 1)])
                self.assertAlmostEqual(sum(s for _, _, s in units), seconds)

    def test_only_the_hygiene_class_stops_a_selected_run(self):
        runner = tool('run-tests')
        rules = ['test_tools.SuiteHygieneTests.test_a']
        listed = {'test_tools': [*rules, 'test_tools.ManifestTests.test_list'], 'test_other': ['test_other.T.test_x']}
        for classes in ({'test_tools'}, set()):
            with self.subTest(classes=classes), patch.object(runner, 'list_tests', return_value=listed), \
                    patch.object(runner, 'modules', return_value=list(listed)):
                units, _ = runner.selector_units(['test_tools', 'test_other.T'], {}, classes)
                self.assertEqual([names for label, names, _ in units if runner.hygiene_unit((label, names))], [rules])
                self.assertEqual(sorted(n for _, names, _ in units for n in names),
                                 sorted(n for ids in listed.values() for n in ids))

    def test_a_stopped_run_says_last_how_many_units_did_not_run(self):
        runner = tool('run-tests')
        rules, listing = 'test_tools.SuiteHygieneTests.test_a', 'test_tools.ManifestTests.test_list'
        listed = {'test_tools': [rules, listing], 'test_other': ['test_other.T.test_x']}
        for broken, ran, last in (
                (rules, [[rules]], 'STOPPED: 1 of 3 units run, 2 NOT RUN'),
                (listing, [[rules], [listing], ['test_other.T.test_x']], 'FAILED: test_tools[2/2]')):
            with self.subTest(broken=broken):
                started, out = [], io.StringIO()

                def run_unit(unit):
                    started.append(unit[1])
                    return {'label': unit[0], 'code': int(broken in unit[1]), 'seconds': 0.0, 'output': '', 'ran': 1,
                            'skipped': 0, 'skip_reasons': {}, 'tests': {}}

                with patch.object(runner, 'list_tests', return_value=listed), \
                        patch.object(runner, 'modules', return_value=list(listed)), \
                        patch.object(runner, 'local_times', return_value={}), \
                        patch.object(runner, 'recorded', return_value={}), \
                        patch.object(runner, 'measured', return_value={}), \
                        patch.object(runner, 'run_unit', run_unit), contextlib.redirect_stdout(out):
                    code = runner.main(['--jobs', '1', '--only', 'test_tools.SuiteHygieneTests,test_tools.ManifestTests,test_other.T'])
                self.assertEqual(code, 1)
                self.assertEqual(sorted(started), sorted(ran))
                self.assertEqual(out.getvalue().splitlines()[-1], last)

    def test_undeclared_reader_and_fixture_modules_are_both_retained(self):
        root = self.tree()
        (root / 'tests/test_reads.py').write_text('from support import ROOT\nclass Reader:\n'
            '    def test_doc(self): (ROOT / "README.md").read_text()\n')
        (root / 'tests/test_fixture.py').write_text('import unittest\nclass Pure(unittest.TestCase):\n'
            '    def test_fixture(self): self.assertEqual({"README.md": "fixture"}, {"README.md": "fixture"})\n')
        rules = dict(self.rules, always_run=['test_guard'], module_inputs={})
        self.assertEqual(planner.guide_tests(root, ['README.md'], rules=rules),
                         ['test_fixture', 'test_guard', 'test_reads'])
        rules['module_inputs']['test_fixture'] = []
        self.assertEqual(planner.guide_tests(root, ['README.md'], rules=rules), ['test_guard', 'test_reads'])
        # A declaration alone cannot make a real/unknown file reader skippable.
        rules['module_inputs']['test_reads'] = ['docs/OTHER.md']
        self.assertIn('test_reads', planner.guide_tests(root, ['README.md'], rules=rules))

    def test_real_tree_without_declarations_selects_every_module_including_heavy_ones(self):
        rules = dict(self.rules, module_inputs={})
        expected = sorted(p.stem for p in (ROOT / 'tests').glob('test_*.py'))
        for paths in (['README.md'], ['docs/build/REBUILD.md']):
            self.assertEqual(planner.guide_tests(ROOT, paths, rules=rules), expected)
        self.assertIn('test_admin_pod', expected)
        self.assertIn('test_browser_ui_layout', expected)


class DeclarationProofTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        (self.root / 'tests').mkdir()
        self.path = self.root / 'tests/test_pure.py'
        self.source = ('import unittest\nclass Pure(unittest.TestCase):\n'
                       '    def test_sum(self): self.assertEqual(sum([1, 2]), 3)\n'
                       "if __name__ == '__main__':\n    unittest.main()\n")
        self.path.write_text(self.source)
        self.rules = dict(planner.read_rules(), always_run=['test_pure'], module_inputs={'test_pure': []})

    def selected(self, paths=None):
        return planner.guide_tests(self.root, ['README.md'] if paths is None else paths, rules=self.rules)

    def test_declaration_and_supported_no_access_proof_are_both_required(self):
        self.assertTrue(planner._pure_module(self.path))
        self.assertEqual(self.selected(), [])
        self.rules['module_inputs'] = {}
        self.assertEqual(self.selected(), ['test_pure'])
        self.rules['module_inputs'] = {'test_pure': ['docs/run/SSH.md']}
        self.assertEqual(self.selected(), [])
        self.assertEqual(self.selected(['docs/run/SSH.md']), ['test_pure'])
        self.rules['module_inputs'] = {'test_pure': ['docs/**']}
        self.assertEqual(self.selected(['docs/run/SSH.md']), ['test_pure'])

    def test_same_name_package_reader_is_selected_instead_of_analysed_pure_file(self):
        (self.root / 'README.md').write_text('seeded broken guide\n')
        package = self.root / 'tests/test_pure'
        package.mkdir()
        (package / '__init__.py').write_text(
            'import pathlib, unittest\n'
            'class Reader(unittest.TestCase):\n'
            '    def test_doc(self):\n'
            '        text = (pathlib.Path(__file__).resolve().parents[2] / "README.md").read_text()\n'
            '        self.assertNotIn("broken", text)\n')
        actual = subprocess.run([sys.executable, '-I', '-c',
            'import sys, unittest; sys.path.insert(0, sys.argv[1]); '
            'unittest.main(module=None, argv=["unittest", "test_pure"])', str(self.root / 'tests')],
            capture_output=True, text=True)
        self.assertNotEqual(actual.returncode, 0)
        self.assertIn('test_doc', actual.stderr)
        self.assertFalse(planner._pure_module(self.path))
        self.assertEqual(self.selected(), ['test_pure'])

    def test_import_alternatives_never_supply_the_single_file_skip_proof(self):
        # Resolve extensions without loading an arbitrary native library.
        for suffix in importlib.machinery.EXTENSION_SUFFIXES + ['.pyc']:
            alternative = self.path.with_suffix(suffix)
            alternative.write_bytes(b'not executable code')
            try:
                finder = importlib.machinery.FileFinder(str(self.path.parent),
                    (importlib.machinery.ExtensionFileLoader, importlib.machinery.EXTENSION_SUFFIXES),
                    (importlib.machinery.SourceFileLoader, importlib.machinery.SOURCE_SUFFIXES),
                    (importlib.machinery.SourcelessFileLoader, importlib.machinery.BYTECODE_SUFFIXES))
                spec = finder.find_spec('test_pure')
                if suffix in importlib.machinery.EXTENSION_SUFFIXES:
                    self.assertIsInstance(spec.loader, importlib.machinery.ExtensionFileLoader)
                    self.assertEqual(spec.origin, str(alternative))
                with self.subTest(suffix=suffix):
                    self.assertEqual(self.selected(), ['test_pure'])
            finally:
                alternative.unlink()
        namespace = self.path.parent / 'test_pure'
        namespace.mkdir()
        self.assertEqual(self.selected(), ['test_pure'])
        namespace.rmdir()
        dangling = self.path.with_suffix(importlib.machinery.EXTENSION_SUFFIXES[0])
        dangling.symlink_to(self.root / 'missing-extension')
        self.assertEqual(self.selected(), ['test_pure'])
        dangling.unlink()
        self.assertTrue(planner._pure_module(self.path))
        self.assertEqual(self.selected(), [])

    def test_support_library_cannot_shadow_the_analysed_test_file(self):
        library = self.root / 'kit/lib'
        library.mkdir(parents=True)
        # The real unit process imports support, which puts kit/lib before tests.
        (library / 'test_pure.py').write_text('raise RuntimeError("must not be imported")\n')
        self.assertEqual(self.selected(), ['test_pure'])

    def test_cached_reader_cannot_replace_analysed_source_for_a_skip(self):
        (self.root / 'README.md').write_text('seeded broken guide\n')
        reader = ('import pathlib, unittest\nclass Reader(unittest.TestCase):\n'
                  '    def test_doc(self):\n'
                  '        text = (pathlib.Path(__file__).resolve().parents[1] / "README.md").read_text()\n'
                  '        self.assertNotIn("broken", text)\n')
        size = max(len(reader), len(self.source)) + 16
        pure = self.source.ljust(size)
        reader = reader.ljust(size)
        cache = pathlib.Path(importlib.util.cache_from_source(str(self.path)))
        for mode in (py_compile.PycInvalidationMode.UNCHECKED_HASH,
                     py_compile.PycInvalidationMode.TIMESTAMP,
                     py_compile.PycInvalidationMode.CHECKED_HASH):
            with self.subTest(mode=mode):
                self.path.write_text(reader)
                identity = self.path.stat()
                py_compile.compile(str(self.path), doraise=True, invalidation_mode=mode)
                self.path.write_text(pure)
                os.utime(self.path, ns=(identity.st_atime_ns, identity.st_mtime_ns))
                if mode == py_compile.PycInvalidationMode.CHECKED_HASH:
                    # A header hash is not authentication of the compiled body.
                    raw = cache.read_bytes()
                    cache.write_bytes(raw[:8] + importlib.util.source_hash(pure.encode()) + raw[16:])
                actual = subprocess.run([sys.executable, '-I', '-c',
                    'import sys, unittest; sys.path.insert(0, sys.argv[1]); '
                    'unittest.main(module=None, argv=["unittest", "test_pure"])', str(self.path.parent)],
                    capture_output=True, text=True)
                self.assertNotEqual(actual.returncode, 0)
                self.assertIn('test_doc', actual.stderr)
                self.assertFalse(planner._pure_module(self.path))
                self.assertEqual(self.selected(), ['test_pure'])
            cache.unlink()
        self.path.write_text(self.source)
        self.assertEqual(self.selected(), [])

    def test_framework_bytecode_and_extension_shadows_are_unknown(self):
        for suffix in importlib.machinery.all_suffixes():
            alternative = self.path.parent / ('unittest' + suffix)
            alternative.write_bytes(b'not executable code')
            try:
                with self.subTest(suffix=suffix):
                    self.assertEqual(self.selected(), ['test_pure'])
            finally:
                alternative.unlink()
        framework = self.root / 'framework-source.py'
        framework.write_text('raise RuntimeError("shadow framework executed")\n')
        bytecode = self.path.parent / 'unittest.pyc'
        py_compile.compile(str(framework), cfile=str(bytecode), doraise=True)
        actual = subprocess.run([sys.executable, '-I', '-c',
            'import sys; sys.path.insert(0, sys.argv[1]); import unittest', str(self.path.parent)],
            capture_output=True, text=True)
        self.assertNotEqual(actual.returncode, 0)
        self.assertIn('shadow framework executed', actual.stderr)
        self.assertEqual(self.selected(), ['test_pure'])

    def test_every_unknown_or_file_access_shape_keeps_even_a_declared_module(self):
        cases = [
            'import pathlib\nclass C:\n    def test_x(self): pathlib.Path("README.md").read_text()\n',
            'import unittest\nclass C(unittest.TestCase):\n'
                '    def setUp(self): self.path = "README.md"\n'
                '    def test_x(self): open(self.path).read()\n',
            'import unittest\nclass C(unittest.TestCase):\n    def test_x(self): open("README.md").read()\n',
            'from support import ROOT\nclass C:\n    def test_x(self): ROOT.rglob("*.md")\n',
            'import os\nclass C:\n    def test_x(self): os.walk(".")\n',
            'import subprocess\nclass C:\n    def test_x(self): subprocess.run(["reader"])\n',
            'import helper\nclass C:\n    def test_x(self): helper.read_doc()\n',
            'import unittest\nclass C(unittest.TestCase):\n    def test_x(self): getattr(self, "path").read_text()\n',
            'import unittest\nclass C(unittest.TestCase):\n    def test_x(self): self.assertLogs("reader")\n',
            'import unittest\nclass C(unittest.TestCase):\n    def test_x(self): exec("open(...) ")\n',
            'import unittest\nclass C(unittest.TestCase):\n    def test_x(self): list(map(open, ["README.md"]))\n',
        ]
        for source in cases:
            self.path.write_text(source)
            with self.subTest(source=source):
                self.assertFalse(planner._pure_module(self.path))
                self.assertEqual(self.selected(), ['test_pure'])

    def test_shadowed_calls_attributes_decorators_and_new_language_forms_never_prove_skippable(self):
        cases = [
            self.source.replace('import unittest', 'import unittest\nlen = open'),
            self.source.replace('self.assertEqual(sum([1, 2]), 3)', 'self.assertEqual = open'),
            self.source.replace('def test_sum(self):', 'def assertEqual(self):'),
            self.source.replace('class Pure(unittest.TestCase):', 'class Pure(unittest.TestCase, metaclass=loader):'),
            self.source.replace('class Pure', '@decorate\nclass Pure'),
            self.source.replace('def test_sum(self):', 'def test_sum(self, data=loader()):'),
            self.source.replace('self.assertEqual(sum([1, 2]), 3)', 'with manager(): pass'),
            self.source.replace('import unittest', 'import unittest as other'),
            self.source.replace('import unittest', 'import support\nimport unittest'),
            self.source.replace('self.assertEqual(sum([1, 2]), 3)', 'str(self)'),
        ]
        for source in cases:
            self.path.write_text(source)
            with self.subTest(source=source):
                self.assertEqual(self.selected(), ['test_pure'])

    def test_local_framework_shadow_symlink_and_oversized_source_are_unknown(self):
        shadow = self.root / 'tests/unittest.py'
        shadow.write_text('raise RuntimeError("shadow must not run")\n')
        self.assertEqual(self.selected(), ['test_pure'])
        shadow.unlink()
        target = self.root / 'pure-source.py'
        target.write_text(self.source)
        self.path.unlink()
        self.path.symlink_to(target)
        self.assertEqual(self.selected(), ['test_pure'])
        self.path.unlink()
        self.path.write_text('#' + 'x' * (1024 * 1024 + 1))
        self.assertEqual(self.selected(), ['test_pure'])

    def test_module_scope_builtin_fallback_cannot_be_laundered_through_a_later_assignment(self):
        # At module scope this captures the real builtin before rebinding its name.
        self.path.write_text('import unittest\nsaved = open\nopen = None\n'
            'class Pure(unittest.TestCase):\n'
            '    def test_doc(self): self.assertTrue(sorted(["README.md"], key=saved))\n')
        self.assertFalse(planner._pure_module(self.path))
        self.assertEqual(self.selected(), ['test_pure'])

    def test_invalid_declarations_and_legacy_rule_schema_cannot_supply_skip_permission(self):
        for declaration in (None, 'README.md', ['/etc/passwd'], ['../README.md'], ['docs\\x.md']):
            self.rules['module_inputs'] = {'test_pure': declaration}
            with self.subTest(declaration=declaration):
                self.assertEqual(self.selected(), ['test_pure'])
        bad = self.root / 'rules.json'
        for changed in ({'module_inputs': []}, {'module_inputs': {'../escape': []}},
                        {'module_inputs': {'test_pure': None}}, {'schema': 'ce-verification-rules/v1'}):
            data = dict(planner.read_rules(), **changed)
            bad.write_text(json.dumps(data))
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                planner.read_rules(bad)

    def test_always_run_and_changed_test_modules_override_a_valid_pure_skip_proof(self):
        self.assertEqual(self.selected(), [])
        result = planner.proposal(self.root, ['README.md'], rules=self.rules, sensitive=())
        self.assertEqual(result['selectors'], ['test_pure'])
        self.rules['always_run'] = []
        result = planner.proposal(self.root, ['tests/test_pure.py'], rules=self.rules, sensitive=())
        self.assertEqual(result['path_tier'], 'V1')
        self.assertEqual(result['selectors'], ['test_pure'])


class InversionRegressionTests(unittest.TestCase):
    """A missing declaration retains the entire module, including unsupported readers."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        (self.root / 'tests').mkdir()
        (self.root / 'docs/secure').mkdir(parents=True)
        (self.root / 'README.md').write_text('seeded broken guide\n')
        (self.root / 'docs/secure/SECRETS.md').write_text('## Password Manager\n`secrets tree`\n')
        self.write('test_guard', 'class Guard:\n    def test_guard(self): pass\n')

    def write(self, module, source):
        path = self.root / 'tests' / (module + '.py')
        path.write_text(source)
        return path

    def execute_broken_reader(self, path):
        spec = importlib.util.spec_from_file_location('inversion_seeded_case', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        before = pathlib.Path.cwd()
        try:
            os.chdir(self.root)
            result = unittest.TextTestRunner(stream=io.StringIO()).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(module.Reader))
        finally:
            os.chdir(before)
        self.assertEqual((result.testsRun, len(result.failures), len(result.errors)), (1, 1, 0))

    def test_instance_attribute_reader_is_executed_and_its_whole_module_is_retained(self):
        path = self.write('test_case', 'import unittest\nfrom pathlib import Path\n'
            'ROOT = Path(__file__).resolve().parents[1]\nclass Reader(unittest.TestCase):\n'
            '    def setUp(self): self.path = ROOT / "README.md"\n'
            '    def test_doc(self): self.assertNotIn("broken", self.path.read_text())\n')
        self.execute_broken_reader(path)
        self.assertIn('test_case', planner.guide_tests(self.root, ['README.md']))

    def test_cwd_relative_open_is_executed_and_its_whole_module_is_retained(self):
        path = self.write('test_case', 'import unittest\nclass Reader(unittest.TestCase):\n'
            '    def test_doc(self):\n'
            '        with open("README.md") as stream: self.assertNotIn("broken", stream.read())\n')
        self.execute_broken_reader(path)
        self.assertIn('test_case', planner.guide_tests(self.root, ['README.md']))

    def test_all_three_previous_reader_shapes_retain_whole_undeclared_modules(self):
        self.write('test_docs', 'from support import tool\nG = tool("check-command-guidance")\n'
            'R = tool("render-command-reference")\nclass GuidanceScanTests:\n'
            '    def test_guidance(self): G.main()\nclass CommandReferenceTests:\n'
            '    def test_reference(self): R.DOC.read_text()\n')
        self.write('test_vault_cli', 'from pathlib import Path\nclass CliTests:\n'
            '    def test_doc(self): (Path(__file__).resolve().parents[1] / "docs/secure/SECRETS.md").read_text()\n')
        for path in ['README.md', 'docs/build/REBUILD.md', 'docs/reference/COMMANDS.md', 'docs/secure/SECRETS.md']:
            with self.subTest(path=path):
                selected = planner.guide_tests(self.root, [path])
                self.assertIn('test_docs', selected)
                self.assertIn('test_vault_cli', selected)

    def test_seeded_secrets_change_keeps_the_whole_vault_module(self):
        path = self.write('test_vault_cli', 'import unittest\nfrom pathlib import Path\n'
            'ROOT = Path(__file__).resolve().parents[1]\nclass Reader(unittest.TestCase):\n'
            '    def test_doc(self): self.assertNotIn("`secrets tree`", (ROOT / "docs/secure/SECRETS.md").read_text())\n'
            'class Other(unittest.TestCase):\n    def test_other(self): pass\n')
        self.execute_broken_reader(path)
        rules = dict(planner.read_rules(), always_run=['test_guard'])
        plan = planner.proposal(self.root, ['docs/secure/SECRETS.md'], rules=rules, sensitive=())
        self.assertEqual(plan['path_tier'], 'V0')
        self.assertIn('test_vault_cli', plan['selectors'])

    def test_seeded_v1_keeps_the_registered_scanner_and_unrelated_undeclared_module(self):
        self.write('test_scan', 'from support import ROOT\nimport ce_ci_plan as planner\n'
            'class Scan:\n    def test_scan(self): planner.guide_tests(ROOT, ["README.md"])\n')
        self.write('test_added', 'from support import ROOT\nclass Added:\n'
            '    def test_doc(self): (ROOT / "README.md").read_text()\n')
        self.write('test_unrelated', 'class Other:\n    def test_other(self): pass\n')
        rules = dict(planner.read_rules(), always_run=['test_guard', 'test_scan'])
        plan = planner.proposal(self.root, ['tests/test_added.py'], rules=rules, sensitive=())
        self.assertEqual(plan['path_tier'], 'V1')
        self.assertIn('test_scan', plan['selectors'])
        self.assertIn('test_unrelated', plan['selectors'])

    def test_an_undeclared_pure_module_is_always_selected(self):
        self.write('test_unknown', 'import unittest\nclass Pure(unittest.TestCase):\n'
            '    def test_sum(self): self.assertEqual(1 + 1, 2)\n')
        for paths in (['README.md'], ['docs/build/REBUILD.md'], []):
            with self.subTest(paths=paths):
                self.assertIn('test_unknown', planner.guide_tests(self.root, paths))


if __name__ == '__main__':
    unittest.main()
