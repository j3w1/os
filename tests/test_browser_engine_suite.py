"""OM Browser's engine (kit/browser/engine): its own mocked node suite, run from the gate, and the
engine's refusal of dependencies that are not the versions its package.json names.

The node suite (one process per test file: a fake browser behind the real engine; fill, submit,
clear, refusals, redaction, the protocol) needs the engine's dependencies, which never live in the repository:
OM_BROWSER_ENGINE_MODULES names them (the node_modules folder, or the folder npm ci ran in), else the tree a
release installed, ~/.npm-global/ce-browser-engine/current/node_modules. Without either, or when they are not
the locked versions, it is skipped and says why.
OM_BROWSER_ENGINE_REQUIRED=1 turns that skip into a failure.

The version refusal needs no Playwright: fake packages stand in for it, and nothing of this machine is read.
"""
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT, node_test_points

ENGINE = ROOT / 'kit/browser/engine'
SUITE = ENGINE / 'test'
NODE = shutil.which('node')
WANTED = json.loads((ENGINE / 'package.json').read_text())['dependencies']
#: The fake browser listens on <tmp>/om-engine-<name>-XXXXXX/cdp.sock (the longest name is 'nomods'), and sun_path
#: holds 107 bytes; a few to spare.
SOCKET_ROOM = 107 - len('/om-engine-nomods-XXXXXX/cdp.sock') - 8
# Start the measured long files first so a queued secrets/protocol file cannot set the tail.
ENGINE_TEST_FILES = ('secrets.test.js', 'password-output.test.js', 'protocol.test.js', 'pages.test.js', 'certs.test.js',
                     'describe.test.js', 'downloads.test.js', 'extensions.test.js', 'live.test.js', 'mcp.test.js',
                     'modules.test.js', 'refusals.test.js')


def node_file_test(filename, priority=0):
    """A separately addressable unittest entry; a full-module run can prepare its process in parallel."""
    def test(self):
        future = getattr(self, '_node_future', None)
        result = future.result() if future is not None else self.run_node_file(filename)
        self.check_node_result(filename, result)
    test.__name__ = 'test_' + filename.removesuffix('.test.js')
    test.node_file = filename
    test.node_priority = priority
    return test


def registered_node_files(case):
    return [method.node_file for name in unittest.defaultTestLoader.getTestCaseNames(case)
            if (method := getattr(case, name)) and hasattr(method, 'node_file')]


class NodeFileSuite(unittest.TestSuite):
    """Parallel processes for only the files in this suite; unittest still owns each result and id.

    Loading an individual id bypasses this wrapper and runs only that file, so planner shards never
    accidentally repeat the whole node suite. Unittest records results on its runner thread.
    """
    def run(self, result, debug=False):
        tests = list(self)
        ordered = sorted(tests, key=lambda t: getattr(t, t._testMethodName).node_priority, reverse=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            try:
                for test in ordered:
                    if not getattr(type(test), '__unittest_skip__', False):
                        method = getattr(test, test._testMethodName)
                        test._node_future = pool.submit(test.run_node_file, method.node_file)
                return super().run(result, debug)
            finally:
                for test in tests:
                    if hasattr(test, '_node_future'):
                        del test._node_future


def node_file_suite(tests, case):
    def walk(suite):
        for test in suite:
            if isinstance(test, unittest.TestSuite):
                yield from walk(test)
            else:
                yield test
    files, other = [], []
    for test in walk(tests):
        (files if isinstance(test, case) else other).append(test)
    return unittest.TestSuite([unittest.TestSuite(other), NodeFileSuite(files)])


def node_major() -> int:
    if not NODE:
        return 0
    out = subprocess.run([NODE, '--version'], capture_output=True, text=True, timeout=30).stdout.strip()
    try:
        return int(out.lstrip('v').split('.')[0])
    except ValueError:
        return 0


def engine_modules() -> tuple:
    """(node_modules folder, None) to run the suite with, or (None, why it cannot run)."""
    given = os.environ.get('OM_BROWSER_ENGINE_MODULES')
    folder = pathlib.Path(given) if given else pathlib.Path.home() / '.npm-global/ce-browser-engine/current/node_modules'
    if given and folder.name != 'node_modules':
        folder = folder / 'node_modules'
    if not folder.is_dir():
        return None, ('the engine dependencies are not installed: set OM_BROWSER_ENGINE_MODULES to a folder where npm ci '
                      '--ignore-scripts --omit=dev ran on kit/browser/engine/package-lock.json')
    for package, version in WANTED.items():
        try:
            found = json.loads((folder / package / 'package.json').read_text()).get('version')
        except (OSError, ValueError):
            found = None
        if found != version:
            return None, (str(folder) + ' holds ' + package + ' ' + str(found) + ', not the locked ' + version
                          + ': install the lock there first')
    return folder, None


@unittest.skipUnless(node_major() >= 24 or os.environ.get('OM_BROWSER_ENGINE_REQUIRED') == '1',
                     'node 24 or newer is needed to run the engine suite')
class EngineSuiteTests(unittest.TestCase):
    def run_node_file(self, filename):
        modules, why = engine_modules()
        if modules is None:
            if os.environ.get('OM_BROWSER_ENGINE_REQUIRED') == '1':
                self.fail(why)
            self.skipTest(why)
        base = tempfile.gettempdir()
        if len(os.fsencode(base)) + len('/om-eng-XXXXXXXX') > SOCKET_ROOM:
            base = '/tmp'
        with tempfile.TemporaryDirectory(prefix='om-eng-', dir=base) as tmp:
            env = dict(os.environ, OM_BROWSER_ENGINE_MODULES=str(modules), OM_ENGINE_TEST_TMP=tmp)
            return subprocess.run([NODE, '--test', '--test-reporter=tap', str(SUITE / filename)],
                                  cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=600)

    def check_node_result(self, filename, p):
        self.assertEqual(p.returncode, 0, 'node --test ' + str(SUITE / filename) + ' failed:\n'
                         + (p.stdout + p.stderr)[-6000:])
        self.assertIn('# fail 0', p.stdout)
        if filename == 'live.test.js' and os.environ.get('OM_LIVE_TESTS') != '1':
            # Node counts skipped suites separately: its summary says "skipped 0", but TAP
            # must explicitly mark all three live suites skipped for the existing live gate alone.
            skips = [line for line in p.stdout.splitlines() if '# SKIP' in line]
            self.assertEqual(len(skips), 3, p.stdout)
            for line in skips:
                self.assertTrue(line.startswith('ok ') and line.endswith('# SKIP live test: set OM_LIVE_TESTS=1'), line)
            self.assertIn('# pass 0', p.stdout)
        else:
            self.assertRegex(p.stdout, r'(?m)^# pass [1-9]\d*$')
            passed, failed = node_test_points(p.stdout, p.args[-1] if p.args else SUITE / filename)
            self.assertEqual(failed, 0, p.stdout[-3000:])
            self.assertGreater(passed, 0, 'no Node test ran in ' + filename + ' (an empty file reports only itself):\n'
                               + p.stdout[-3000:])


for _priority, _filename in enumerate(reversed(ENGINE_TEST_FILES)):
    _test = node_file_test(_filename, _priority)
    setattr(EngineSuiteTests, _test.__name__, _test)


class NodeSuiteContractTests(unittest.TestCase):
    def test_every_node_test_file_has_its_own_unittest(self):
        self.assertCountEqual(registered_node_files(EngineSuiteTests), [p.name for p in SUITE.glob('*.test.js')])
        self.assertTrue(ENGINE_TEST_FILES)

    def test_missing_dependencies_skip_only_when_the_suite_is_optional(self):
        case = EngineSuiteTests('test_certs')
        with patch(__name__ + '.engine_modules', return_value=(None, 'missing locked dependencies')):
            with patch.dict(os.environ, {'OM_BROWSER_ENGINE_REQUIRED': '1'}):
                with self.assertRaisesRegex(AssertionError, 'missing locked dependencies'):
                    case.run_node_file('certs.test.js')
            with patch.dict(os.environ, {'OM_BROWSER_ENGINE_REQUIRED': '0'}):
                with self.assertRaisesRegex(unittest.SkipTest, 'missing locked dependencies'):
                    case.run_node_file('certs.test.js')

    def test_an_empty_or_failed_file_cannot_pass(self):
        case = EngineSuiteTests('test_certs')
        for code, out in ((0, '# fail 0\n# pass 0\n'), (1, '# fail 1\n# pass 1\n')):
            with self.subTest(code=code, out=out), self.assertRaises(AssertionError):
                case.check_node_result('certs.test.js', subprocess.CompletedProcess([], code, out, ''))

    @unittest.skipUnless(NODE, 'node is not installed')
    def test_a_real_empty_node_file_cannot_pass(self):
        """Review round 4, finding 1: Node reports an empty file as one passing test named by its path."""
        case = EngineSuiteTests('test_certs')
        with tempfile.TemporaryDirectory() as d:
            for name, body in (('empty.test.js', ''), ('setup-only.test.js', "require('node:test');\n")):
                with self.subTest(name):
                    path = pathlib.Path(d) / name
                    path.write_text(body)
                    p = subprocess.run([NODE, '--test', '--test-reporter=tap', str(path)], capture_output=True, text=True,
                                       timeout=120, stdin=subprocess.DEVNULL)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertRegex(p.stdout, r'(?m)^# pass 1$', 'node still counts the file itself')
                    with self.assertRaisesRegex(AssertionError, 'no Node test ran'):
                        case.check_node_result(name, p)
            real = pathlib.Path(d) / 'one.test.js'
            real.write_text("require('node:test')('one', () => {});\n")
            p = subprocess.run([NODE, '--test', '--test-reporter=tap', str(real)], capture_output=True, text=True,
                               timeout=120, stdin=subprocess.DEVNULL)
            case.check_node_result('one.test.js', p)

    def test_live_skips_are_only_the_existing_explicit_live_gate(self):
        case = EngineSuiteTests('test_live')
        out = ('ok 1 - certificate regressions # SKIP live test: set OM_LIVE_TESTS=1\n'
               'ok 2 - engine against Chromium # SKIP live test: set OM_LIVE_TESTS=1\n'
               'ok 3 - restored tabs # SKIP live test: set OM_LIVE_TESTS=1\n# pass 0\n# fail 0\n')
        with patch.dict(os.environ, {'OM_LIVE_TESTS': '0'}):
            case.check_node_result('live.test.js', subprocess.CompletedProcess([], 0, out, ''))
            for bad in ('# pass 0\n# fail 0\n', out.replace('live test: set OM_LIVE_TESTS=1', 'another skip')):
                with self.subTest(out=bad), self.assertRaises(AssertionError):
                    case.check_node_result('live.test.js', subprocess.CompletedProcess([], 0, bad, ''))
        with patch.dict(os.environ, {'OM_LIVE_TESTS': '1'}), self.assertRaises(AssertionError):
            case.check_node_result('live.test.js', subprocess.CompletedProcess([], 0, out, ''))

    def test_each_process_has_a_private_socket_safe_temporary_root(self):
        case, roots = EngineSuiteTests('test_certs'), []

        def run(argv, **kw):
            root = pathlib.Path(kw['env']['OM_ENGINE_TEST_TMP'])
            self.assertTrue(root.is_dir())
            self.assertLessEqual(len(os.fsencode(root)), SOCKET_ROOM)
            self.assertEqual(root.parent, pathlib.Path('/tmp'))
            self.assertEqual(kw['env']['OM_BROWSER_ENGINE_MODULES'], '/locked/node_modules')
            self.assertEqual(argv[-1], str(SUITE / 'certs.test.js'))
            roots.append(root)
            return subprocess.CompletedProcess(argv, 0, '# pass 1\n# fail 0\n', '')

        with patch(__name__ + '.engine_modules', return_value=(pathlib.Path('/locked/node_modules'), None)), \
                patch.object(tempfile, 'gettempdir', return_value='/tmp/' + 'long-' * 30), \
                patch.object(subprocess, 'run', side_effect=run):
            case.run_node_file('certs.test.js')
            case.run_node_file('certs.test.js')
        self.assertEqual(len(set(roots)), 2)
        self.assertFalse(any(root.exists() for root in roots))

    def test_parallel_runs_start_only_the_selected_files(self):
        barrier, started = threading.Barrier(2), []

        class Files(unittest.TestCase):
            test_first = node_file_test('first.test.js')
            test_second = node_file_test('second.test.js')
            test_unselected = node_file_test('unselected.test.js')

            def run_node_file(self, filename):
                started.append(filename)
                barrier.wait(timeout=5)       # serial execution cannot pass
                return filename

            def check_node_result(self, filename, result):
                self.assertEqual(result, filename)

        result = unittest.TestResult()
        NodeFileSuite([Files('test_first'), Files('test_second')]).run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual(result.testsRun, 2)
        self.assertCountEqual(started, ['first.test.js', 'second.test.js'])


def load_tests(loader, tests, pattern):
    return node_file_suite(tests, EngineSuiteTests)


def fake_package(root: pathlib.Path, name: str, version: str, files=('index.js',)):
    """A package whose code, when loaded, writes its name into the file OM_FAKE_LOADED names."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / 'package.json').write_text(json.dumps({'name': name, 'version': version, 'main': 'index.js'}))
    for rel in files:
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text("require('node:fs').appendFileSync(process.env.OM_FAKE_LOADED, %s + '\\n');\n"
                                  "module.exports = {};\n" % json.dumps(name + '/' + rel))


@unittest.skipUnless(node_major() >= 24, 'node 24 or newer is needed for the engine')
class ModuleVersionTests(unittest.TestCase):
    """HOST-5: a release promotes the engine's code before it installs its lock; when that install fails, the previous
    dependencies stay. The engine must then refuse to start, with the reason, and load none of them."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        self.root = pathlib.Path(self.t.name)
        self.loaded = self.root / 'loaded'
        self.loaded.write_text('')

    def tree(self, mcp=None, core=None) -> pathlib.Path:
        modules = self.root / 'node_modules'
        fake_package(modules, '@playwright/mcp', mcp or WANTED['@playwright/mcp'])
        fake_package(modules, 'playwright-core', core or WANTED['playwright-core'],
                     ('index.js', 'lib/coreBundle.js', 'lib/utilsBundle.js'))
        return modules

    def env(self):
        return dict(os.environ, OM_FAKE_LOADED=str(self.loaded))

    def init(self, modules) -> tuple:
        """engine.init as the controller sends it, against the fake dependencies: (the answer, stderr)."""
        params = {'endpoint': 'ws+unix://' + str(self.root / 'cdp.sock') + ':/devtools/browser',
                  'downloads_dir': str(self.root / 'downloads'), 'output_dir': str(self.root / 'out'),
                  'cache_dir': str(self.root / 'cache'), 'allowed_tools': [], 'connect_timeout_ms': 2000}
        request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'engine.init', 'params': params}) + '\n'
        p = subprocess.run([NODE, str(ENGINE / 'engine.js'), '--modules', str(modules)], input=request, env=self.env(),
                           capture_output=True, text=True, timeout=60)
        answers = [json.loads(line) for line in p.stdout.splitlines() if line.startswith('{')]
        return next(a for a in answers if a.get('id') == 1), p.stderr

    def test_dependencies_of_another_version_are_refused_before_any_is_loaded(self):
        for mcp, core in (('0.0.1', None), (None, '1.0.0')):
            with self.subTest(mcp=mcp, core=core):
                shutil.rmtree(self.root / 'node_modules', ignore_errors=True)
                answer, stderr = self.init(self.tree(mcp, core))
                # DELTAB-16: the controller says what happened (other versions, not missing ones).
                self.assertEqual(answer['error']['data'], {'reason': 'modules_missing', 'mismatch': True}, stderr)
                which = '@playwright/mcp 0.0.1' if mcp else 'playwright-core 1.0.0'
                wanted = WANTED['@playwright/mcp' if mcp else 'playwright-core']
                self.assertIn(which + ' (package.json: ' + wanted + ')', stderr)
                self.assertEqual(self.loaded.read_text(), '', 'no code of a mismatched version runs')

    def test_the_locked_versions_load(self):
        modules = self.tree()
        code = ("const m = require(%s); const r = m.loadModules(%s); process.stdout.write(JSON.stringify(r.versions));"
                % (json.dumps(str(ENGINE / 'lib/modules.js')), json.dumps(str(modules))))
        p = subprocess.run([NODE, '-'], input=code, env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {'mcp': WANTED['@playwright/mcp'],
                                                'playwright_core': WANTED['playwright-core']})
        self.assertIn('@playwright/mcp/index.js', self.loaded.read_text())


if __name__ == '__main__':
    unittest.main()
