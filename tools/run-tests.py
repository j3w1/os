#!/usr/bin/env python3
"""Run the unit suite in parallel processes, or one shard of it.

A unit is a test module, or a part of one, run as `python3 -m unittest NAMES` runs it, in its own process, which
also reports which tests started and how long each took. A module expected to take longer than SPLIT_SECONDS runs
as several parts: its test ids, listed once per plan in one process and sorted, are dealt out longest-first by their
measured times (round-robin without them), and every part checks that it still finds exactly the tests the plan
listed. Units are balanced across shards by expected time, longest first; each shard runs its units on --jobs
processes, each unit in a process of its own. Every test belongs to exactly one unit and every unit to exactly one
shard, so the shards together run the whole suite. A unit fails when unittest fails, when it writes no result (a
crash or an early exit), when a module it was given starts no test, and when its process reached a default native port
(tests/native_guard.py appends every hit to the unit's own CE_TEST_NATIVE_HITS file, even one the code under test
caught) or ran without that guard armed in a mocked run. The summary reports the guard's hits; any hit fails the run.

Expected times come from tests/local-times.json and then tests/durations.json.
An unlisted module counts DEFAULT_SECONDS. A module whose time
came from the local file is split into parts of whole test classes, so one class's setUpClass never runs in two parts; a module with a
single class stays one unit. A missing or malformed local file only falls back.

  --shard I/N         run only shard I of N
  --jobs N|auto       parallel processes (default auto: this process's CPUs, times OVERSUBSCRIBE on up to
                      OVERSUBSCRIBE_CPUS of them)
  --chromium-jobs N   cap concurrent test units that can start Chromium (default: no separate cap)
  --only M[,M]        run these modules, classes (M.Class), or test ids (M.Class.test_name); repeat it to add more
  --timings-out FILE  write what this run measured (ce-test-timings/v1)
  --record            run every module alone and write the measured times to tests/durations.json
                      (with --only, update just those modules)
  --record-local DIR  write tests/local-times.json from the --timings-out file of one green local whole-suite run
                      (one ce-test-timings/v1 file, shard 1/1, in DIR); anything else is refused
  --check-durations   fail when a test module has no recorded duration, or a duration names no module
  --list              print the plan: units per shard with their expected seconds
"""
import argparse, hashlib, json, math, multiprocessing, os, pathlib, re, signal, subprocess, sys, tempfile, time
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))
from ce_delivery_policy import read_policy
from ce_process_tree import kill_worker_tree, worker_tree

_POLICY = read_policy()
TESTS = ROOT / 'tests'
DURATIONS = TESTS / 'durations.json'
# Local planning times come from a complete green run.
LOCAL_TIMES = TESTS / 'local-times.json'
LOCAL = 'ce-local-times/v1'
#: Checked-in per-module memory-cap overrides for known-heavy test modules, each with its measured peak RSS.
MEMORY_CAPS = TESTS / 'memory-caps.json'
MEMORY_CAPS_SCHEMA = 'ce-test-memory-caps/v1'
#: A module expected to take longer than this runs as parts of about this size; every part repays its process
#: start and class setup, so smaller parts cost more than they balance.
SPLIT_SECONDS = _POLICY['test_split_seconds']
DEFAULT_SECONDS = 1.0
#: Processes per CPU for --jobs auto on a machine with at most OVERSUBSCRIBE_CPUS CPUs. The suite waits on
#: subprocesses, sockets and timers much of the time, so a 2-CPU runner finishes sooner with more processes than
# CPUs. Larger machines keep one process per CPU.
OVERSUBSCRIBE = _POLICY['auto_jobs_multiplier']
OVERSUBSCRIBE_CPUS = _POLICY['auto_jobs_cpu_cutoff']
#: Measured per-test times are kept only for modules at least this long: only they can be split.
KEEP_TEST_TIMES = SPLIT_SECONDS / 2
MAX_SECONDS = 3600.0
TIMINGS = 'ce-test-timings/v1'
#: tests/native_guard.py appends each default-native-port hit of a unit's process to the file this names.
HITS_ENV = 'CE_TEST_NATIVE_HITS'
#: Agent-terminal wrapper directories stripped from test worker PATH so git fixtures resolve /usr/bin/git (#1197).
WRAPPER_DIRS = (
    pathlib.Path('/usr/local/lib/ce-dev/orca-terminal'),
    ROOT / 'kit/orca-terminal',
)
WORKER_MEMORY_ENV = 'CE_TEST_WORKER_RSS_MIB'
WORKER_MEMORY_MIB = 8192
MAX_OVERRIDE_MEMORY_MIB = 16384
WORKER_DATA_LIMIT_ENV = '_CE_TEST_WORKER_DATA_LIMIT_BYTES'
WORKER_RSS_CAP_ENV = '_CE_TEST_WORKER_RSS_CAP_BYTES'
WORKER_LABEL_ENV = '_CE_TEST_WORKER_LABEL'
WORKER_TIMEOUT_ENV = '_CE_TEST_WORKER_TIMEOUT_SECONDS'
UNIT_TIMEOUT_ENV = 'CE_TEST_UNIT_TIMEOUT_SECONDS'
UNIT_TIMEOUT_FLOOR = 300.0
UNIT_TIMEOUT_MULTIPLIER = 5.0
WORKER_POLL_SECONDS = 0.1
_PROGRESS = False
MIB = 1024 ** 2
GIB = 1024 ** 3
LIVE = os.environ.get('CE_LIVE_TESTS') == '1'
#: Modules with tests that mount in a namespace of their own. The kernel refuses every mount under Landlock, so
#: these modules run one after another in a process forked before the guard (hide_installed). native_guard fails a test
#: of any other module that starts such a namespace, because many of them would only skip.
MOUNTING_MODULES = frozenset(('test_browser_process_view', 'test_hermes_preserve'))
_before_guard = None
MODULE = re.compile(r'test_[A-Za-z0-9_]+\Z')
TEST_ID = re.compile(r'test_[A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]*)+\Z')
TREE = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?\Z')
#: Include modules that launch a Chromium fixture directly or through a shared test helper.
CHROMIUM_MODULES = frozenset({
    'test_browser_controller',
    'test_browser_engine_suite',
    'test_browser_login',
    'test_browser_native',
    'test_browser_phone_ui',
    'test_browser_ui_agents',
    'test_browser_ui_layout',
    'test_browser_ui_panels',
    'test_browser_ui_previews',
    'test_browser_ui_releases',
    'test_browser_ui_s0',
    'test_browser_ui_scrollbar',
    'test_browser_ui_served',
    'test_browser_ui_sizing',
    'test_browser_ui_steps',
    'test_browser_ui_system',
    'test_browser_ui_theme',
    'test_browser_ui_topbar_more',
    'test_browser_ui_usage',
    'test_browser_ui_v3',
    'test_om_settled_ops',
    'test_om_ui',
    'test_site_routes',
    'test_system_view',
})
#: How much of a failed unit's output the log keeps: its tail, so the summary and the last tracebacks.
TAIL = 6000
#: A unittest failure, error or unexpected-success header: the line after its row of '=' (#391).
HEADER = re.compile(r'^={70}\n((?:FAIL|ERROR|UNEXPECTED SUCCESS): .*)$', re.M)

def _validate_memory_caps(data, where: str) -> tuple[dict[str, int], list[str]]:
    if not isinstance(data, dict) or data.get('schema') != MEMORY_CAPS_SCHEMA or not isinstance(data.get('modules'), dict):
        return {}, [where + ' is not a ' + MEMORY_CAPS_SCHEMA + ' object with a modules map']
    caps, problems = {}, []
    for module, entry in sorted(data['modules'].items(), key=lambda item: str(item[0])):
        if not (isinstance(module, str) and MODULE.fullmatch(module)):
            problems.append(f'{where}: {module!r} is not a valid test module name')
            continue
        if not isinstance(entry, dict):
            problems.append(f'{where}: {module} entry must be an object')
            continue
        rss_mib = entry.get('rss_mib')
        peak = entry.get('measured_peak_mib')
        reason = entry.get('reason')
        if type(rss_mib) is not int or not (WORKER_MEMORY_MIB < rss_mib <= MAX_OVERRIDE_MEMORY_MIB):
            problems.append(f'{where}: {module} rss_mib must be an integer in ({WORKER_MEMORY_MIB}, {MAX_OVERRIDE_MEMORY_MIB}]')
            continue
        if not (isinstance(peak, (int, float)) and not isinstance(peak, bool) and math.isfinite(peak) and 0 < peak <= rss_mib):
            problems.append(f'{where}: {module} measured_peak_mib must be a positive number <= rss_mib')
            continue
        if not isinstance(reason, str) or not reason.strip():
            problems.append(f'{where}: {module} reason must be a non-empty string')
            continue
        caps[module] = rss_mib
    return caps, problems


def memory_caps() -> dict[str, int]:
    """Checked-in per-module RSS cap overrides in MiB (tests/memory-caps.json). Fails closed if missing or malformed."""
    try:
        raw = MEMORY_CAPS.read_text(encoding='utf-8')
    except OSError as exc:
        raise SystemExit(f'Cannot read {MEMORY_CAPS}: {exc}')
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SystemExit(f'{MEMORY_CAPS} is invalid JSON: {exc}')
    caps, problems = _validate_memory_caps(data, str(MEMORY_CAPS))
    if problems:
        raise SystemExit('; '.join(problems))
    return caps


def check_memory_caps() -> list[str]:
    """What keeps tests/memory-caps.json from being valid and naming only existing test modules (empty: nothing)."""
    where = str(MEMORY_CAPS.relative_to(ROOT)) if MEMORY_CAPS.is_relative_to(ROOT) else str(MEMORY_CAPS)
    try:
        data = json.loads(MEMORY_CAPS.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return [where + ' cannot be read: ' + str(exc)[:200]]
    caps, problems = _validate_memory_caps(data, where)
    names = set(modules())
    for module in sorted(set(caps) - names):
        problems.append(f'{module} is listed in {where} but there is no tests/{module}.py: remove it')
    return problems


def worker_memory_limit(module=None):
    caps = memory_caps()
    raw = os.environ.get(WORKER_MEMORY_ENV)
    if raw is not None:
        try:
            mib = int(raw)
            if mib > 0:
                return mib * MIB
        except ValueError:
            pass
        raise SystemExit(f'{WORKER_MEMORY_ENV} must be a positive integer in MiB')
    if isinstance(module, str):
        mod = module.split('[', 1)[0].split('.', 1)[0]
        override = caps.get(mod)
        if override is not None:
            return override * MIB
    return WORKER_MEMORY_MIB * MIB


def worker_data_limit(cap_bytes: int) -> int:
    """Kernel RLIMIT_DATA ceiling slightly above the RSS watchdog cap to block sudden runaway allocations."""
    return cap_bytes + min(cap_bytes, 1024 * MIB)


def _blocked_wrapper_dirs() -> frozenset[str]:
    blocked = set()
    for directory in WRAPPER_DIRS:
        text = str(directory)
        blocked.add(os.path.normpath(text))
        blocked.add(os.path.realpath(text))
    return frozenset(blocked)


def sanitized_path(path: str) -> str:
    """Remove OS's orca-terminal wrapper directories from PATH so mocked fixtures resolve system git."""
    blocked = _blocked_wrapper_dirs()
    bases = (os.getcwd(), str(TESTS))
    kept = []
    for entry in path.split(os.pathsep):
        if entry:
            candidates = {os.path.normpath(entry), os.path.realpath(entry)}
            if not os.path.isabs(entry):
                candidates.update(os.path.realpath(os.path.join(base, entry)) for base in bases)
            if candidates & blocked:
                continue
        kept.append(entry)
    return os.pathsep.join(kept)


def worker_env(env=None) -> dict[str, str]:
    merged = dict(os.environ if env is None else env)
    if 'PATH' in merged:
        merged['PATH'] = sanitized_path(merged['PATH'])
    return merged


def run_worker(code, *args, env=None, label=None, module=None, stats=None):
    """Run a test or discovery worker under its own process group, RLIMIT_DATA ceiling and RSS watchdog."""
    cap = worker_memory_limit(module)
    data_cap = worker_data_limit(cap)
    command = [sys.executable, '-c', code, *args]
    child_env = worker_env(env)
    raw_timeout = child_env.pop(WORKER_TIMEOUT_ENV, '')
    timeout_s = float(raw_timeout) if raw_timeout else None
    child_env[WORKER_DATA_LIMIT_ENV] = str(data_cap)
    child_env[WORKER_RSS_CAP_ENV] = str(cap)
    child_env[WORKER_LABEL_ENV] = label or module or 'worker'
    # File-backed output lets us reap the worker even if a detached subprocess kept a descriptor open.
    output_options = {'mode': 'w+t', 'encoding': 'utf-8', 'errors': 'replace'}
    peak_rss = 0
    started_at = time.monotonic()
    timed_out = False
    with tempfile.TemporaryFile(**output_options) as stdout, tempfile.TemporaryFile(**output_options) as stderr:
        with subprocess.Popen(command, cwd=TESTS, env=child_env, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=stderr,
                              start_new_session=True) as worker:
            diagnostic = ''
            known = []
            try:
                while True:
                    try:
                        worker.wait(timeout=WORKER_POLL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        known = worker_tree(worker.pid, known)
                        rss = sum(process.rss for process in known)
                        if rss > peak_rss:
                            peak_rss = rss
                        if rss > cap:
                            kill_worker_tree(worker.pid, known)
                            worker.wait()
                            unit_name = label or module or 'worker'
                            diagnostic = (f'\nmemory cap exceeded: {unit_name}\n'
                                          f'memory cap exceeded (RSS {rss / GIB:.3f} GiB; '
                                          f'{WORKER_MEMORY_ENV}={cap // MIB} MiB)\n')
                            break
                        elapsed = time.monotonic() - started_at
                        if timeout_s and elapsed > timeout_s:
                            timed_out = True
                            if hasattr(signal, 'SIGUSR1'):
                                try:
                                    os.kill(worker.pid, signal.SIGUSR1)
                                except OSError:
                                    pass
                                # Keep worker unreaped through kill_worker_tree so its PID cannot be reused.
                                grace_end = time.monotonic() + 0.5
                                while time.monotonic() < grace_end:
                                    try:
                                        if os.waitid(os.P_PID, worker.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                                            break
                                    except (AttributeError, OSError):
                                        time.sleep(max(0.0, grace_end - time.monotonic()))
                                        break
                                    time.sleep(0.02)
                            known = worker_tree(worker.pid, known)
                            kill_worker_tree(worker.pid, known)
                            worker.wait()
                            unit_name = label or module or 'worker'
                            diagnostic = (f'\nunit timed out: {unit_name} '
                                          f'({elapsed:.1f}s > {timeout_s:.1f}s limit)\n')
                            break
            except BaseException:
                if worker.returncode is None:
                    kill_worker_tree(worker.pid, known)
                raise
        stdout.seek(0)
        stderr.seek(0)
        exit_code = worker.returncode or (1 if diagnostic else 0)
        if stats is not None:
            stats['peak_rss'] = peak_rss
            stats['cap_bytes'] = cap
            stats['data_cap_bytes'] = data_cap
            stats['memory_cap_exceeded'] = bool(diagnostic) and not timed_out
            stats['timed_out'] = timed_out
        return subprocess.CompletedProcess(command, exit_code, stdout.read(), stderr.read() + diagnostic)


#: Lists every test id of the modules named in argv, as the loader finds them, as one JSON line.
LIST = ('import json, os, resource, sys, unittest\n'
        '_lim = os.environ.pop("_CE_TEST_WORKER_DATA_LIMIT_BYTES", "")\n'
        '_cap = os.environ.pop("_CE_TEST_WORKER_RSS_CAP_BYTES", "")\n'
        '_label = os.environ.pop("_CE_TEST_WORKER_LABEL", "worker")\n'
        'if _lim.isdigit():\n'
        '    _soft, _hard = resource.getrlimit(resource.RLIMIT_DATA)\n'
        '    _target = int(_lim) if _hard == resource.RLIM_INFINITY else min(int(_lim), _hard)\n'
        '    resource.setrlimit(resource.RLIMIT_DATA, (_target, _target))\n'
        'def walk(s):\n'
        '    for t in s:\n'
        '        yield from walk(t) if isinstance(t, unittest.TestSuite) else [t.id()]\n'
        '_found = {m: list(walk(unittest.defaultTestLoader.loadTestsFromName(m))) for m in sys.argv[1:]}\n'
        '_rss = max(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,\n'
        '           resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, 0) * 1024\n'
        'if _cap.isdigit() and _rss > int(_cap):\n'
        '    sys.stderr.write(f"\\nmemory cap exceeded: {_label} (peak RSS {_rss / (1024 ** 3):.3f} GiB; "\n'
        '                     f"CE_TEST_WORKER_RSS_MIB={int(_cap) // (1024 ** 2)} MiB)\\n")\n'
        '    sys.exit(1)\n'
        'print(json.dumps(_found))\n')

#: One unit: exactly `python3 -m unittest NAMES` (same loader, runner, warnings and exit codes), which also
#: writes the tests that started, their times and, for the modules in CHECK, every test id the module has now.
#: argv: RESULT_FILE CHECK_JSON NAMES...
CHILD = '''\
import faulthandler, hashlib, json, os, resource, signal, sys, unittest
if hasattr(signal, 'SIGUSR1'):
    faulthandler.register(signal.SIGUSR1, all_threads=True)
_lim = os.environ.pop('_CE_TEST_WORKER_DATA_LIMIT_BYTES', '')
os.environ.pop('_CE_TEST_WORKER_RSS_CAP_BYTES', None)
os.environ.pop('_CE_TEST_WORKER_LABEL', None)
if _lim.isdigit():
    _soft, _hard = resource.getrlimit(resource.RLIMIT_DATA)
    _target = int(_lim) if _hard == resource.RLIM_INFINITY else min(int(_lim), _hard)
    resource.setrlimit(resource.RLIMIT_DATA, (_target, _target))
out, check = sys.argv[1], json.loads(sys.argv[2])
sys.argv[:] = [os.path.basename(sys.executable) + ' -m unittest', *sys.argv[3:]]
sys.path[0] = os.getcwd()
import native_guard, support  # noqa: E401  support arms the native-port guard in every mocked unit (#236)
pid, started, seconds, memory_errors = os.getpid(), [], {}, []
failure_sites = {}

def _has_memory_error(exc):
    seen_exc = set()
    cur = exc
    while cur is not None and id(cur) not in seen_exc:
        seen_exc.add(id(cur))
        if isinstance(cur, MemoryError):
            return True
        for attr in ('stderr', 'output', 'stdout'):
            val = getattr(cur, attr, None)
            if isinstance(val, bytes) and b'MemoryError' in val:
                return True
            if isinstance(val, str) and 'MemoryError' in val:
                return True
        cur = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
    return False

class Result(unittest.TextTestResult):
    def record_site(self, test, err):
        # Capture only the exception type and the last frame in this test's module.
        # Exception messages, parameters and captured output stay out of annotations.
        identity = result_identity(test)
        module = identity.partition('.')[0]
        kind, _, tb = err
        site = kind.__name__
        while tb:
            if module.startswith('test_') and tb.tb_frame.f_globals.get('__name__') == module:
                site = f'{kind.__name__} at {module}.py line {tb.tb_lineno}'
            tb = tb.tb_next
        failure_sites[identity] = site

    def addFailure(self, test, err):
        self.record_site(test, err)
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.record_site(subtest, err)
        super().addSubTest(test, subtest, err)

    def startTest(self, test):
        started.append(test.id())
        super().startTest(test)

    def addError(self, test, err):
        self.record_site(test, err)
        if _has_memory_error(err[1]):
            memory_errors.append(test.id())
        super().addError(test, err)

    def addDuration(self, test, elapsed):
        seconds[test.id()] = seconds.get(test.id(), 0.0) + elapsed
        super().addDuration(test, elapsed)

class Runner(unittest.TextTestRunner):
    resultclass = Result

    def run(self, suite):
        planned = list(walk(suite))
        result = super().run(suite)
        result.planned = planned
        return result

def walk(suite):
    for t in suite:
        yield from walk(t) if isinstance(t, unittest.TestSuite) else [t.id()]

def result_identity(test):
    identity = test.id()
    if isinstance(test, unittest.case._SubTest):
        # Compare the full subtest identity without storing its parameter values.
        digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
        return test.test_case.id() + '@' + digest
    # unittest names a class or module fixture failure 'setUpClass (MODULE.CLASS)': give it a test id's shape.
    fixture, _, owner = identity.partition(' (')
    if isinstance(test, unittest.suite._ErrorHolder) and owner.endswith(')'):
        return owner[:-1] + '.' + fixture
    return identity

result = unittest.main(module=None, testRunner=Runner, exit=False).result
if os.getpid() == pid:
    seen = {m: sorted(walk(unittest.defaultTestLoader.loadTestsFromName(m))) for m in check}
    unsuccessful = [test for test, _ in result.failures + result.errors] + result.unexpectedSuccesses
    failed = [result_identity(test) for test in unsuccessful]
    skipped = [result_identity(test) for test, _ in result.skipped]
    skip_reasons = {}
    skip_details = []
    started_set = set(started)
    for test, reason in result.skipped:
        clean_reason = ' '.join(str(reason).split())[:200]
        if isinstance(test, unittest.suite._ErrorHolder):  # a skipped class or module fixture skips all its tests
            owner = result_identity(test).rpartition('.')[0] + '.'
            covered = [name for name in result.planned if name.startswith(owner) and name not in started_set]
            number = max(1, len(covered))
            for tid in (covered or [result_identity(test)]):
                skip_details.append([tid, clean_reason])
        else:
            number = 1
            skip_details.append([result_identity(test), clean_reason])
        skip_reasons[clean_reason] = skip_reasons.get(clean_reason, 0) + number
    self_rss = max(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, 0) * 1024
    child_rss = max(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, 0) * 1024
    memory_error = bool(memory_errors) or any('MemoryError' in tb for _, tb in result.errors)
    with open(out + '.part', 'w') as f:
        json.dump({'started': started, 'planned': result.planned, 'seconds': seconds,
                   'ran': result.testsRun, 'skipped': len(skipped), 'skip_ids': skipped,
                   'skip_details': skip_details, 'skip_reasons': skip_reasons,
                   'seen': seen, 'guard': native_guard.armed(), 'failed_tests': failed,
                   'failure_sites': {t: failure_sites[t] for t in failed if t in failure_sites},
                   'peak_rss_bytes': max(self_rss, child_rss), 'memory_error': memory_error}, f)
    os.replace(out + '.part', out)

    def stuck():
        # Python joins every non-daemon thread before it exits; one a failed test left behind can wait or spin forever.
        # A passing test that leaves one for this long fails its worker too: that is intended.
        try:
            import faulthandler
            sys.stdout.flush()
            print('\\nThis worker finished its tests but could not exit. Its threads:', file=sys.stderr, flush=True)
            faulthandler.dump_traceback(all_threads=True)
        finally:
            os._exit(1)

    import idle_clock
    idle_clock.when_stalled(5, stuck, cpu=10)
if not result.wasSuccessful():
    sys.exit(1)
sys.exit(5 if result.testsRun == 0 and not result.skipped else 0)
'''


def modules() -> list[str]:
    return sorted(p.stem for p in TESTS.glob('test_*.py'))


def is_time(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and 0 <= value <= MAX_SECONDS)


def recorded() -> dict:
    """tests/durations.json as module -> seconds; anything that is not a module and a time is left out."""
    try:
        data = json.loads(DURATIONS.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: float(v) for k, v in data.items() if MODULE.fullmatch(k) and is_time(v)}


def local_times() -> dict:
    """tests/local-times.json as module -> seconds; a missing or malformed file, and any entry that is not a module
    and a time, is left out, so planning only falls back to tests/durations.json."""
    try:
        data = json.loads(LOCAL_TIMES.read_text())
    except (OSError, ValueError, RecursionError):
        return {}
    rows = data.get('modules') if isinstance(data, dict) and data.get('schema') == LOCAL else None
    if not isinstance(rows, dict):
        return {}
    return {k: float(v) for k, v in rows.items() if MODULE.fullmatch(k) and is_time(v)}


def check_durations() -> list[str]:
    """What keeps tests/durations.json from holding one time for exactly every test module (empty: nothing)."""
    where = str(DURATIONS.relative_to(ROOT))
    try:
        data = json.loads(DURATIONS.read_text())
    except (OSError, ValueError) as e:
        return [where + ' cannot be read: ' + str(e)[:200]]
    if not isinstance(data, dict):
        return [where + ' is not a JSON object of module names and seconds']
    names = set(modules())
    problems = ([m + ' has no recorded duration: run python3 tools/run-tests.py --record --only ' + m
                 for m in sorted(names - set(data))]
                + [repr(k)[:80] + ' is recorded in ' + where + ' but there is no tests/' + str(k)[:80] + '.py: remove it'
                   for k in sorted(set(data) - names, key=str)]
                + [m + ': ' + repr(data[m])[:40] + ' in ' + where + ' is not a time in seconds'
                   for m in sorted(names & set(data)) if not is_time(data[m])])
    problems.extend(check_memory_caps())
    return problems


def _list_tests_batch(names, *, label, module=None) -> dict:
    p = run_worker(LIST, *names, label=label, module=module)
    lines = p.stdout.strip().splitlines()
    try:
        found = json.loads(lines[-1]) if not p.returncode and lines else None
    except ValueError:
        found = None
    if not isinstance(found, dict) or set(found) != set(names):
        raise SystemExit('Cannot list the tests of ' + ', '.join(names) + ':\n' + (p.stderr or p.stdout)[-2000:])
    return found


def list_tests(names) -> dict:
    """Every test id of each module, as the loader finds them, from child process(es) (imports stay there)."""
    names = list(names)
    if not names:
        return {}
    caps = memory_caps()
    overridden = [m for m in names if m in caps]
    default = [m for m in names if m not in caps]
    found = {}
    for mod in overridden:
        found.update(_list_tests_batch([mod], label=mod, module=mod))
    if default:
        label = default[0] if len(default) == 1 else ','.join(default)
        module = default[0] if len(default) == 1 else None
        found.update(_list_tests_batch(default, label=label, module=module))
    return found


def test_ids(module: str) -> list[str]:
    """Every test id in a module, as the loader finds it, in a child process (imports stay there)."""
    return list_tests([module])[module]


def split(module, ids, seconds, weights, overhead):
    """A module's parts: [(label, ids, expected seconds)]. With measured per-test weights the tests are dealt
    longest-first to the lightest part; without them round-robin, each part a share of the module's time."""
    ids = sorted(ids)
    count = max(1, min(len(ids), math.ceil(seconds / SPLIT_SECONDS)))
    known = [weights[i] for i in ids if i in weights]
    if not known:
        chunks = [ids[i::count] for i in range(count)]
        return [(f'{module}[{i + 1}/{count}]', chunk, seconds * len(chunk) / len(ids)) for i, chunk in enumerate(chunks)]
    rest = max(0.0, seconds - overhead - sum(known))
    missing = [i for i in ids if i not in weights]
    weight = {i: weights.get(i, rest / len(missing) if missing else 0.0) for i in ids}
    bins = [[0.0, []] for _ in range(count)]
    for test in sorted(ids, key=lambda i: (-weight[i], i)):
        target = min(range(count), key=lambda b: (bins[b][0], b))
        bins[target][0] += weight[test]
        bins[target][1].append(test)
    return [(f'{module}[{i + 1}/{count}]', sorted(chunk), overhead + load)
            for i, (load, chunk) in enumerate(bins) if chunk]


def split_classes(module, ids, seconds, weights, overhead):
    """A module's parts like split(), but each part holds whole test classes (module-level tests count as one
    class), so one class's setUpClass runs in one part only. At most one part per class and per SPLIT_SECONDS; a
    module with a single class is not split: None."""
    groups = defaultdict(list)
    for i in sorted(ids):
        groups[i.rsplit('.', 1)[0]].append(i)
    count = min(len(groups), max(1, math.ceil(seconds / SPLIT_SECONDS)))
    if count < 2:
        return None
    known = [weights[i] for i in ids if i in weights]
    if known:
        missing = [i for i in ids if i not in weights]
        rest = max(0.0, seconds - overhead - sum(known))
        weight = {i: weights.get(i, rest / len(missing) if missing else 0.0) for i in ids}
    else:
        overhead, weight = 0.0, {i: seconds / len(ids) for i in ids}
    load = {c: sum(weight[i] for i in tests) for c, tests in groups.items()}
    bins = [[0.0, []] for _ in range(count)]
    for name in sorted(groups, key=lambda c: (-load[c], c)):
        target = min(range(count), key=lambda b: (bins[b][0], len(bins[b][1]), b))
        bins[target][0] += load[name]
        bins[target][1].extend(groups[name])
    return [(f'{module}[{i + 1}/{count}]', sorted(chunk), overhead + total) for i, (total, chunk) in enumerate(bins)]


def hygiene_apart(parts):
    """The same parts with the hygiene class in one of its own: it runs before every other unit, so nothing else may
    wait with it (#1340). Parts without it, or with nothing else, stay as they are."""
    own, rest = [], []
    for _, ids, seconds in parts:
        mine = [i for i in ids if i.startswith(HYGIENE)]
        share = seconds * len(mine) / len(ids)
        own.append((mine, share))
        if len(mine) < len(ids):
            rest.append((sorted(set(ids) - set(mine)), seconds - share))
    mine = sorted(i for ids, _ in own for i in ids)
    if not mine or not rest:
        return parts
    module = mine[0].split('.', 1)[0]
    apart = [(mine, sum(share for _, share in own)), *rest]
    return [(f'{module}[{n}/{len(apart)}]', ids, seconds) for n, (ids, seconds) in enumerate(apart, 1)]


def plan_units(names, times, weights=None, overheads=None, classes=()):
    """(units, listed): every unit (label, unittest names, expected seconds), longest first, and the test ids of
    each split module as the plan listed them. A module in `classes` is split by whole test classes."""
    weights, overheads = weights or {}, overheads or {}
    seconds = {m: float(times.get(m, DEFAULT_SECONDS)) for m in names}
    listed = list_tests(m for m in names if seconds[m] > SPLIT_SECONDS)
    out = []
    for m in names:
        if m in listed and listed[m]:
            parts = split_classes(m, listed[m], seconds[m], weights, float(overheads.get(m, 0.0))) if m in classes else None
            # One class (or one expected part): the module stays one unit, started by its whole expected time.
            out += hygiene_apart(parts) if parts else ([(m, [m], seconds[m])] if m in classes else hygiene_apart(
                split(m, listed[m], seconds[m], weights, float(overheads.get(m, 0.0)))))
        else:
            out.append((m, [m], seconds[m]))
    return sorted(out, key=lambda u: (-u[2], u[0])), listed


def units(names, times, weights=None) -> list[tuple[str, list[str], float]]:
    """(label, unittest names, expected seconds), longest first."""
    return plan_units(names, times, weights)[0]


def selector_units(selectors, times, classes=()):
    """One deduplicated union of real test ids; keep the whole inventory for drift checks."""
    if not selectors or any(not (MODULE.fullmatch(n) or TEST_ID.fullmatch(n)) for n in selectors):
        raise SystemExit('Invalid test selector')
    names = sorted({n.split('.', 1)[0] for n in selectors})
    unknown = sorted(set(names) - set(modules()))
    if unknown:
        raise SystemExit('Unknown test modules: ' + ', '.join(unknown))
    listed = list_tests(names)
    selected = {name: set() for name in names}
    for selector in selectors:
        module = selector.split('.', 1)[0]
        found = {ident for ident in listed[module] if ident.startswith(selector + '.') or ident == selector}
        if not found:
            raise SystemExit('Unknown or empty test selector: ' + selector)
        selected[module].update(found)
    planned = []
    for module, ids in selected.items():
        seconds = float(times.get(module, DEFAULT_SECONDS)) * len(ids) / len(listed[module])
        if module in classes:  # whole classes only; one class (or one part's worth) stays one part
            parts = (split_classes(module, sorted(ids), seconds, {}, 0.0)
                     or [(f'{module}[1/1]', sorted(ids), seconds)])
        else:
            parts = split(module, sorted(ids), seconds, {}, 0.0)
        planned.extend(hygiene_apart(parts))
    return sorted(planned, key=lambda u: (-u[2], u[0])), listed


#: The rules every test file keeps: these tests run first, and a failure stops the run.
HYGIENE = 'test_tools.SuiteHygieneTests.'


def hygiene_unit(unit):
    """Run the existing main-guard/hygiene unit first; on failure no later unit is started."""
    label, names = unit[:2]
    return label == 'test_tools' or any(n.startswith(HYGIENE) for n in names)


def shard(all_units, index: int, count: int):
    """Longest-processing-time assignment: deterministic, so every shard computes the same split."""
    bins = [[0.0, []] for _ in range(count)]
    for unit in all_units:
        target = min(range(count), key=lambda b: (bins[b][0], b))
        bins[target][0] += unit[2]
        bins[target][1].append(unit)
    return bins[index - 1][1], [round(b[0], 1) for b in bins]


def processes(mine, listed):
    """The processes that run a shard's units, longest first: (label, names, expected seconds, check), where check
    holds the planned ids of a split module's part. Every module runs in a process of its own: modules that share
    one see each other's leftover state, so sharing would change their results."""
    return [(label, names, seconds, {label.split('[', 1)[0]: listed[label.split('[', 1)[0]]} if names != [label] else {})
            for label, names, seconds in mine]


def run_capped(pool, units, jobs, chromium_jobs):
    """Admit the next eligible unit in plan order without occupying a worker that cannot yet start."""
    ready = {False: deque(), True: deque()}
    for index, unit in enumerate(units):
        chromium = any(name.split('.', 1)[0] in CHROMIUM_MODULES for name in unit[1])
        ready[chromium].append((index, unit))
    results = [None] * len(units)
    running = {}
    browsers = 0
    while ready[False] or ready[True] or running:
        while len(running) < jobs:
            eligible = [kind for kind in ready if ready[kind] and (not kind or browsers < chromium_jobs)]
            if not eligible:
                break
            chromium = min(eligible, key=lambda kind: ready[kind][0][0])
            index, unit = ready[chromium].popleft()
            running[pool.submit(run_unit, unit)] = (index, chromium)
            browsers += chromium
        finished, _ = wait(running, return_when=FIRST_COMPLETED)
        for future in finished:
            index, chromium = running.pop(future)
            browsers -= chromium
            results[index] = future.result()
    return results


def run_unit(unit):
    """Run one process's names; a dict of what happened. Its code is non-zero when it failed in any way."""
    label, _, expected = unit[:3]
    unit_timeout = _unit_timeout(expected)
    if _PROGRESS:
        print(f'START {label} (expected {expected:.1f}s, limit {unit_timeout:.0f}s)', flush=True)
    if _before_guard and any(name.split('.', 1)[0] in MOUNTING_MODULES for name in unit[1]):
        result = _before_guard.submit(_run_unit, unit).result()
    else:
        result = _run_unit(unit)
    if _PROGRESS:
        status = 'TIMEOUT' if result.get('timed_out') else ('FAIL' if result['code'] else 'OK')
        print(f'DONE  {label} ({result["seconds"]:.1f}s, {status})', flush=True)
    return result


def _unit_timeout(expected: float) -> float:
    raw = os.environ.get(UNIT_TIMEOUT_ENV, '').strip()
    if raw:
        try:
            value = float(raw)
            if math.isfinite(value) and value > 0:
                return value
        except ValueError:
            pass
    return max(UNIT_TIMEOUT_FLOOR, float(expected) * UNIT_TIMEOUT_MULTIPLIER)


def _run_unit(unit):
    label, names, expected = unit[:3]
    check = unit[3] if len(unit) > 3 else {}
    start = time.monotonic()
    unit_timeout = _unit_timeout(expected)
    fd, out = tempfile.mkstemp(prefix='ce-unit-', suffix='.json')
    os.close(fd)
    os.unlink(out)
    hits_file = out + '.hits'
    unit_module = label.split('[', 1)[0] if '[' in label else (names[0].split('.', 1)[0] if names else label)
    worker_stats = {}
    try:
        p = run_worker(CHILD, out, json.dumps(sorted(check)), *names,
                       env=dict(os.environ, **{HITS_ENV: hits_file, WORKER_TIMEOUT_ENV: str(unit_timeout)}),
                       label=label, module=unit_module, stats=worker_stats)
        try:
            facts = json.loads(pathlib.Path(out).read_text())
        except (OSError, ValueError):
            facts = None
        hits = guard_hits(hits_file)
    finally:
        for leftover in (out, out + '.part', hits_file):
            try:
                os.unlink(leftover)
            except OSError:
                pass
    seconds = time.monotonic() - start
    problems = []
    if worker_stats.get('timed_out'):
        problems.append(f'unit timed out after {seconds:.1f}s (limit {unit_timeout:.0f}s)')
    if not isinstance(facts, dict):
        facts = {}
        if not worker_stats.get('timed_out'):
            problems.append('it wrote no result: the process crashed or exited before unittest finished')
    peak_rss_bytes = max(worker_stats.get('peak_rss', 0), int(facts.get('peak_rss_bytes') or 0))
    peak_rss_mib = round(peak_rss_bytes / MIB, 1)
    cap_bytes = worker_stats.get('cap_bytes', 0)
    if not worker_stats.get('memory_cap_exceeded'):
        if cap_bytes and peak_rss_bytes > cap_bytes:
            problems.append(f'memory cap exceeded: {label} '
                            f'(peak RSS {peak_rss_bytes / GIB:.3f} GiB; '
                            f'{WORKER_MEMORY_ENV}={cap_bytes // MIB} MiB)')
        elif facts.get('memory_error') or (p.returncode != 0 and 'MemoryError' in p.stderr):
            problems.append(f'memory cap exceeded: {label} '
                            f'(RLIMIT_DATA {worker_stats["data_cap_bytes"] // MIB} MiB; '
                            f'{WORKER_MEMORY_ENV}={cap_bytes // MIB} MiB)')
    started = facts.get('started') or []
    planned = facts.get('planned')
    skip_ids = facts.get('skip_ids')
    for name in names:
        if (MODULE.fullmatch(name) and facts
                and not any(t.startswith(name + '.') for t in [*started, *facts.get('failed_tests', [])])):
            problems.append('no test of ' + name + ' started')
    if hits:
        problems.append(f'{len(hits)} default native port hit(s) (tests/native_guard.py), each a failure even when the '
                        'code under test caught it:' + ''.join('\n  ' + h for h in hits[:10]))
    if facts and not LIVE and facts.get('guard') is not True:
        problems.append('the native-port guard was not armed in this mocked unit (tests/support did not install it)')
    for module, ids in check.items():
        if facts and (facts.get('seen') or {}).get(module) != sorted(ids):
            problems.append(module + ' no longer has exactly the tests the plan listed (they changed between '
                            'listing and running): run it again')
    if facts and p.returncode == 0 and isinstance(planned, list):
        skip_detail_ids = [tid for tid, _ in (facts.get('skip_details') or ())]
        whole_skips = [tid for tid in skip_detail_ids if '@' not in tid]
        subtest_skips = [tid for tid in skip_detail_ids if '@' in tid]
        if (len(planned) != len(set(planned)) or len(started) != len(set(started))
                or len(skip_detail_ids) != len(set(skip_detail_ids))):
            problems.append('duplicate test IDs reported in unit')
        elif (set(started) | set(whole_skips) != set(planned)
                or not all(tid.partition('@')[0] in set(started) for tid in subtest_skips)):
            problems.append('planned tests do not match started/skipped tests')
    code = p.returncode or (1 if problems else 0)
    note = ''.join('\n' + label + ': ' + why for why in problems)
    return {'label': label, 'names': names, 'code': code, 'ran': int(facts.get('ran') or 0),
            'skipped': int(facts.get('skipped') or 0), 'seconds': seconds, 'peak_rss_mib': peak_rss_mib,
            'timed_out': bool(worker_stats.get('timed_out')),
            'tests': {k: v for k, v in (facts.get('seconds') or {}).items() if isinstance(k, str) and is_time(v)},
            'started': started, 'planned': planned, 'skip_ids': skip_ids,
            'skip_details': facts.get('skip_details') or [],
            'skip_reasons': facts.get('skip_reasons') or {},
            'guard_hits': len(hits), 'output': p.stdout + p.stderr + note,
            'complete': (not problems and p.returncode in (0, 1) and bool(started) and len(started) == facts.get('ran')
                         and started == planned and all(isinstance(item, str) for item in started)
                         and isinstance(skip_ids, list) and len(skip_ids) == facts.get('skipped')
                         and all(isinstance(item, str) for item in skip_ids)),
            'failure_sites': facts.get('failure_sites', {}),
            'failed_tests': [] if problems else facts.get('failed_tests', [])}


_PROGRESS_LINE = re.compile(r'^[.sxEFu]+$')


def failure_log(output: str) -> str:
    """Failures-only compact output: strip passing dot/progress-only lines, preserve diagnostic stdout/stderr and full tracebacks."""
    first = HEADER.search(output)
    if first is not None:
        prefix = output[:first.start()]
        passed = 0
        kept_prefix = []
        for line in prefix.splitlines(keepends=True):
            stripped = line.strip()
            if stripped and _PROGRESS_LINE.fullmatch(stripped):
                passed += stripped.count('.')
                continue
            if stripped:
                kept_prefix.append(line)
        parts = []
        if passed:
            parts.append(f'(passed={passed}; showing failures only)\n')
        if kept_prefix:
            joined = ''.join(kept_prefix)
            parts.append(joined if joined.endswith('\n') else joined + '\n')
        parts.append(output[first.start():])
        compact = ''.join(parts)
        if len(compact) <= TAIL:
            return compact
        headers = HEADER.findall(compact)
        return (f'(first {len(compact) - TAIL} of {len(compact)} characters cut; all {len(headers)} FAIL/ERROR headers:)\n'
                + ''.join(h + '\n' for h in headers) + '...\n' + compact[-TAIL:])
    if len(output) <= TAIL:
        return output
    headers = HEADER.findall(output)
    return (f'(first {len(output) - TAIL} of {len(output)} characters cut; all {len(headers)} FAIL/ERROR headers:)\n'
            + ''.join(h + '\n' for h in headers) + '...\n' + output[-TAIL:])


def guard_hits(path) -> list[str]:
    """The native-port guard's hits a unit recorded, one line each (port, test, detail); [] when it recorded none.
    A line that is not a hit record still counts: the file is the guard's alone."""
    try:
        lines = pathlib.Path(path).read_text(errors='replace').splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            out.append(f"{row['port']} in {row['test']}: {row['detail']}"[:400])
        except (ValueError, TypeError, KeyError):
            out.append('unreadable hit record: ' + line[:200])
    return out


def timing_plan_digest(work, results):
    if not results or len(results) != len(work) or any(not result.get('complete') for result in results):
        return None
    units = [(label, names, result['planned'], result['started'], result['skip_ids'])
             for (label, names, *_), result in zip(work, results, strict=True)]
    return hashlib.sha256(json.dumps(units, separators=(',', ':')).encode()).hexdigest()


def measured(results) -> dict:
    """module -> {tests, overhead, processes}: the summed time of its tests, and the mean time each of its processes
    spent outside them (start, imports, class fixtures)."""
    out = {}
    for r in results:
        mods = sorted({n.split('.', 1)[0].split('[', 1)[0] for n in r['names']})
        tests = {m: 0.0 for m in mods}
        for test, seconds in r['tests'].items():
            module = test.split('.', 1)[0]
            if module in tests:
                tests[module] += seconds
        extra = max(0.0, r['seconds'] - sum(tests.values())) / max(1, len(mods))
        for m in mods:
            row = out.setdefault(m, {'tests': 0.0, 'overhead': 0.0, 'processes': 0, 'peak_rss_mib': 0.0})
            row['tests'] += tests[m]
            row['overhead'] += extra
            row['processes'] += 1
            row['peak_rss_mib'] = max(row['peak_rss_mib'], float(r.get('peak_rss_mib') or 0.0))
    for row in out.values():
        row['overhead'] /= max(1, row['processes'])
        row['tests'], row['overhead'] = round(row['tests'], 3), round(row['overhead'], 3)
        row['peak_rss_mib'] = round(row['peak_rss_mib'], 1)
    return out


def tree_of_head():
    p = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD^{tree}'], capture_output=True, text=True,
                       env=worker_env())
    return p.stdout.strip() if p.returncode == 0 else None


def cpus() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 2


def auto_jobs() -> int:
    n = cpus()
    return n * OVERSUBSCRIBE if n <= OVERSUBSCRIBE_CPUS else n


def module_times(path, data) -> dict:
    """module -> seconds of one green run's ce-test-timings/v1 file: its tests plus the overhead of all its processes
    added up (a class-split part carries only its own classes' setUpClass, so the sum is the module's real total).
    Refuses another or malformed file and a failed run."""
    if data.get('schema') != TIMINGS or not isinstance(data.get('modules'), dict):
        raise SystemExit(f'{path} is not a {TIMINGS} file')
    if data.get('ok') is not True:
        raise SystemExit(f'{path} is from a run that failed: record only from a passing run')
    times = {}
    for m, row in data['modules'].items():
        if not (MODULE.fullmatch(str(m)) and isinstance(row, dict) and is_time(row.get('tests'))
                and is_time(row.get('overhead')) and type(row.get('processes')) is int and row['processes'] >= 1):
            raise SystemExit(f'{path}: the times of {str(m)[:80]} are malformed')
        times[m] = round(row['tests'] + row['overhead'] * row['processes'], 1)
    return times


def record_local(folder: str) -> dict:
    """The tests/local-times.json document for ONE green local whole-suite run: the folder holds exactly one
    ce-test-timings/v1 file, of shard 1/1, that timed every test module of this checkout. Refuses anything else."""
    files = sorted(pathlib.Path(folder).rglob('*.json'))
    if len(files) != 1:
        raise SystemExit(f'{folder} must hold exactly one --timings-out file of one local whole-suite run, not {len(files)}')
    try:
        data = json.loads(files[0].read_text())
    except (OSError, ValueError) as e:
        raise SystemExit(f'Cannot read {files[0]}: {str(e)[:200]}')
    if not isinstance(data, dict) or data.get('shard') != '1/1':
        raise SystemExit(f'{files[0]} is not from a local run of the whole suite (shard 1/1)')
    times = module_times(files[0], data)
    missing = sorted(set(modules()) - set(times))
    if missing:
        raise SystemExit('The run did not time every test module, so it is not a whole-suite run: '
                         + ', '.join(missing[:10]))
    tree = data.get('tree')
    return {'schema': LOCAL, 'tree': tree if isinstance(tree, str) and TREE.fullmatch(tree) else None,
            'modules': dict(sorted((m, s) for m, s in times.items() if m in set(modules())))}


def lower_priority() -> None:
    """Let other work on this host go first (#1314). The release gate sets its lock's name and keeps its priority."""
    now = os.getpriority(os.PRIO_PROCESS, 0)
    if now < 15 and not os.environ.get('CE_DEV_FULL_GATE_LOCK'):
        os.setpriority(os.PRIO_PROCESS, 0, 15)


def hide_installed() -> None:
    """No test reads this computer's installed OS files: a hosted machine has none (#1319). Live tests may."""
    global _before_guard
    if not LIVE:
        sys.path.insert(0, str(TESTS))
        import landlock
        os.environ.pop('BASH_ENV', None)         # in an Orca terminal it names an installed file every bash would read
        # Forked now, because a process cannot leave the guard again.
        _before_guard = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context('fork'),
                                            initializer=landlock.end_with_parent)
        _before_guard.submit(os.getpid).result()
        if landlock.hide_installed():
            os.environ[landlock.HIDDEN_ENV] = '1'
            print('Installed OS files: hidden from every test module except ' + ', '.join(sorted(MOUNTING_MODULES)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--shard', default='1/1')
    ap.add_argument('--jobs', default='auto')
    ap.add_argument('--chromium-jobs', type=int)
    ap.add_argument('--only', action='append', default=[])
    ap.add_argument('--timings-out', default='')
    ap.add_argument('--record', action='store_true')
    ap.add_argument('--record-local', default='')
    ap.add_argument('--check-durations', action='store_true')
    ap.add_argument('--list', action='store_true')
    a = ap.parse_args(argv)
    a.only = ','.join(a.only)  # a repeated --only adds up
    if a.check_durations:
        problems = check_durations()
        for line in problems:
            print('FAIL  ' + line)
        print(('FAIL: ' if problems else 'PASS: ') + 'tests/durations.json holds a time for every test module')
        return 1 if problems else 0
    if a.record_local:
        document = record_local(a.record_local)
        LOCAL_TIMES.write_text(json.dumps(document, indent=1) + '\n')
        print(f'Wrote {LOCAL_TIMES.relative_to(ROOT)}: {len(document["modules"])} modules')
        return 0
    try:
        index, count = (int(x) for x in a.shard.split('/'))
        jobs = auto_jobs() if a.jobs == 'auto' else int(a.jobs)
    except ValueError:
        raise SystemExit('--shard must be I/N and --jobs a number or auto')
    if a.chromium_jobs is not None and a.chromium_jobs < 1:
        ap.error('--chromium-jobs must be positive')
    if not 1 <= index <= count:
        raise SystemExit('--shard must be I/N with 1 <= I <= N')
    names = modules()
    selectors = None
    if a.only:
        wanted = [m.strip() for m in a.only.split(',') if m.strip()]
        if not wanted:
            raise SystemExit('No test selectors supplied')
        selectors = wanted if any('.' in n for n in wanted) else None
        if selectors and a.record:
            raise SystemExit('--record needs whole modules, not partial class/test timings')
        unknown = sorted({m.split('.', 1)[0] for m in wanted} - set(names))
        if unknown:
            raise SystemExit('Unknown test modules: ' + ', '.join(unknown))
        names = sorted({m.split('.', 1)[0] for m in wanted})
    local = {} if a.record else local_times()
    times = {} if a.record else {**recorded(), **local}
    planned, listed = (selector_units(selectors, times, set(local)) if selectors else
                       plan_units(names, times, classes=set(local)))
    mine, loads = (planned, [round(sum(u[2] for u in planned), 1)]) if a.record else shard(planned, index, count)
    if a.list:
        print(f'{len(planned)} units; expected seconds per shard: {loads}')
        for label, names_, seconds in mine:
            print(f'  {seconds:6.1f}  {label}  ({len(names_)} names)')
        return 0
    global _PROGRESS
    work = processes(mine, listed)
    results = []
    early = [u for u in work if hygiene_unit(u)]
    pending = [u for u in work if not hygiene_unit(u)]
    start = time.monotonic_ns()
    prev_progress = _PROGRESS
    _PROGRESS = True
    try:
        for unit in early:
            results.append(run_unit(unit))
            if results[-1]['code']:
                break
        hygiene_failed = any(r['code'] for r in results)
        if not hygiene_failed:
            workers = max(1, jobs)
            with ThreadPoolExecutor(workers) as pool:
                if a.chromium_jobs is not None and a.chromium_jobs < workers:
                    results.extend(run_capped(pool, pending, workers, a.chromium_jobs))
                else:
                    results.extend(pool.map(run_unit, pending))
    finally:
        _PROGRESS = prev_progress
    finished = time.monotonic_ns()
    wall = (finished - start) / 1_000_000_000
    failed = [r for r in results if r['code']]
    for r in failed:
        print(f'\n===== FAIL {r["label"]} ({r["seconds"]:.1f}s, peak RSS {r.get("peak_rss_mib", 0.0):.1f} MiB) =====\n{failure_log(r["output"])}')
    ran = sum(r['ran'] for r in results)
    skipped = sum(r['skipped'] for r in results)
    skips = sum((Counter(r['skip_reasons']) for r in results), Counter())
    where = '' if count == 1 else f' (shard {index}/{count})'
    print(f'Ran {ran} tests in {len(results)} units on {jobs} processes in {wall:.1f}s{where}'
          + (f', skipped={skipped}' if skipped else ''))
    if skips:
        print(f'Skipped, not passed: {sum(skips.values())} tests, by reason')
        for reason, number in sorted(skips.items(), key=lambda row: (-row[1], row[0])):
            print(f'  {number}  {reason}')
    hit_units = [r['label'] for r in results if r.get('guard_hits')]
    print('Native-port guard: off (CE_LIVE_TESTS=1)' if LIVE else
          f'Native-port guard: {sum(r.get("guard_hits", 0) for r in results)} hits'
          + (' in ' + ', '.join(hit_units) if hit_units else ''))
    by_rss = sorted(results, key=lambda r: (-r.get('peak_rss_mib', 0.0), r['label']))
    if by_rss:
        lead = by_rss[0]
        detail = ', '.join(f'{r["label"]} {r.get("peak_rss_mib", 0.0):.1f} MiB' for r in by_rss)
        print(f'Peak RSS: {lead.get("peak_rss_mib", 0.0):.1f} MiB in {lead["label"]} ({detail})')
    per_module = measured(results)
    if a.timings_out:
        ordered_results = sorted(results, key=lambda item: item['label'])
        keep = {t: round(s, 3) for t, s in sorted(set().union(*(r['tests'].items() for r in results)))
                if per_module.get(t.split('.', 1)[0], {}).get('tests', 0) >= KEEP_TEST_TIMES}
        timing = {
            'schema': TIMINGS, 'tree': tree_of_head(), 'shard': f'{index}/{count}', 'jobs': jobs, 'cpus': cpus(),
            'chromium_jobs': a.chromium_jobs,
            'wall': round(wall, 1), 'ok': not failed, 'ran': ran, 'units': sorted(r['label'] for r in results),
            'failed_units': sorted(r['label'] for r in failed),
            'failed_tests': {r['label']: r.get('failed_tests', []) for r in failed},
            'failure_sites': {t: site for r in failed for t, site in r.get('failure_sites', {}).items()},
            'planned_units': sorted(u[0] for u in work), 'hygiene_failed': hygiene_failed,
            'planned_tests': [t for r in ordered_results for t in (r.get('planned') or ())],
            'started_tests': [t for r in ordered_results for t in (r.get('started') or ())],
            'skipped_tests': [{'id': tid, 'reason': reason}
                              for r in ordered_results for tid, reason in (r.get('skip_details') or ())],
            'peak_rss_mib': {r['label']: round(r.get('peak_rss_mib', 0.0), 1)
                             for r in ordered_results},
            'modules': per_module, 'tests': keep, 'skips': dict(sorted(skips.items())),
        }
        # A worker problem such as a memory error invalidates its result. Only for
        # display, retain locations for known tests that actually started.
        for r in failed:
            if not r.get('failed_tests') and r.get('failure_sites'):
                started = set(r.get('started') or ())
                ids = []
                for test in r['failure_sites']:
                    parent, sep, digest = test.partition('@')
                    if TEST_ID.fullmatch(parent) and parent in started and (not sep or re.fullmatch('[0-9a-f]{64}', digest)):
                        ids.append(test)
                if ids:
                    timing.setdefault('diagnostic_tests', {})[r['label']] = ids
        lock_wait = os.environ.get('CE_DEV_SUITE_LOCK_WAIT_US', '')
        if re.fullmatch(r'[0-9]{1,15}', lock_wait):
            timing['suite_lock_wait_seconds'] = int(lock_wait) / 1_000_000
        mix = timing_plan_digest([*early, *pending], results)
        if mix is not None:
            timing['test_mix'] = mix
        try:
            boot = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        except OSError:
            boot = None
        if boot:
            timing['execution_window'] = {'boot_id': boot, 'started_ns': start, 'finished_ns': finished}
        pathlib.Path(a.timings_out).write_text(json.dumps(timing, sort_keys=True) + '\n')
    if a.record and not failed:
        old = recorded() if a.only else {}
        new = {m: round(row['tests'] + row['overhead'], 1) for m, row in per_module.items()}
        DURATIONS.write_text(json.dumps(dict(sorted({**old, **new}.items())), indent=1) + '\n')
        print('Wrote ' + str(DURATIONS.relative_to(ROOT)))
    print('FAILED: ' + ', '.join(r['label'] for r in failed) if failed else 'OK')
    if len(results) < len(work):
        print(f'STOPPED: {len(results)} of {len(work)} units run, {len(work) - len(results)} NOT RUN')
    return 1 if failed else 0


if __name__ == '__main__':
    lower_priority()
    hide_installed()
    sys.exit(main())
