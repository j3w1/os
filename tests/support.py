"""Shared test setup. Every test module imports this first.

It puts kit/lib on sys.path, holds the constants and fixtures more than one test
file needs, and enforces the suite's one hard rule: a mocked test never learns
anything from this machine. On import it makes `pwd.getpwnam(OWNER)` raise, the way
it does on a CI runner that has no such account, so a test that forgot to patch
the owner fails here and not only in CI. Real-machine tests are marked with
celive.requires_live and run only with CE_LIVE_TESTS=1, which lifts the guard.
"""
import atexit
import contextlib
from contextlib import closing
from hashlib import sha256
import importlib.util
import io
import json
import os
import pathlib
import pwd
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / 'kit/lib') not in sys.path:
    sys.path.insert(0, str(ROOT / 'kit/lib'))

import ce_core as c          # noqa: E402  (needs the path above)
import ce_policy as p        # noqa: E402
from celive import LIVE      # noqa: E402,F401  (re-exported for tests)

# ---------- the rule: mocked tests never resolve the owner through this machine ----------

_REAL_GETPWNAM = pwd.getpwnam


#: Accounts a mocked test must never resolve through this machine: the owner, and the CE
#: Hermes service account, whose presence differs between an installed machine and CI.
GUARDED_ACCOUNTS = (c.OWNER, 'ce-hermes')


def _getpwnam(name):
    if name in GUARDED_ACCOUNTS:
        raise KeyError("getpwnam(): name not found: '" + name + "' (tests must patch uidgid/getpwnam)")
    return _REAL_GETPWNAM(name)


if not LIVE:
    pwd.getpwnam = _getpwnam
    # An empty preview registry: a live preview of this host must not reach a mocked sweep (#1355).
    _PREVIEW_REG = tempfile.TemporaryDirectory(prefix='ce-preview-local-')
    atexit.register(_PREVIEW_REG.cleanup)
    c.LOCAL_REG = pathlib.Path(_PREVIEW_REG.name)
    _EDGE_PREVIEW_LOCK_DIR = tempfile.TemporaryDirectory(prefix='ce-preview-edge-lock-')
    atexit.register(_EDGE_PREVIEW_LOCK_DIR.cleanup)
    EDGE_PREVIEW_LOCK = pathlib.Path(_EDGE_PREVIEW_LOCK_DIR.name) / 'ce-preview-edge.lock'
    EDGE_PREVIEW_LOCK_UIDS = (0, os.geteuid())


def restore_edge_preview_lock(core_mod=c) -> None:
    """Point `core_mod` at the isolated test gateway preview lock (used after importlib.reload)."""
    if LIVE:
        return
    core_mod.EDGE_PREVIEW_LOCK = EDGE_PREVIEW_LOCK
    core_mod._EDGE_PREVIEW_LOCK_UIDS = EDGE_PREVIEW_LOCK_UIDS
    core_mod.ensure_edge_preview_lock()


if not LIVE:
    restore_edge_preview_lock(c)

import urllib.parse, urllib.request      # noqa: E402
_REAL_URLOPEN = urllib.request.urlopen


def _urlopen(url, *args, **kwargs):
    """Mocked tests never reach the network: a lookup a test forgot to patch fails here."""
    target = url.full_url if hasattr(url, 'full_url') else str(url)
    if urllib.parse.urlsplit(target).hostname not in ('127.0.0.1', 'localhost', '::1'):
        raise AssertionError('a mocked test reached the network: ' + target[:120] + ' (patch the lookup)')
    return _REAL_URLOPEN(url, *args, **kwargs)


if not LIVE:
    urllib.request.urlopen = _urlopen

# Mocked tests may use their own private Unix sockets, never CE's installed broker endpoints.
_REAL_SOCKET_CONNECT = socket.socket.connect
_REAL_SOCKET_CONNECT_EX = socket.socket.connect_ex
LIVE_BROKER_SOCKETS = frozenset(('/run/ce-secrets/broker.sock', '/run/ce-secrets/relay.sock'))


def _reject_live_broker(address):
    if isinstance(address, (str, bytes, os.PathLike)):
        path = os.fsdecode(address)
        if path.startswith('\0'):
            return
        path = '/' + os.path.normpath(os.path.abspath(path)).lstrip('/')
        if path in LIVE_BROKER_SOCKETS:
            raise AssertionError('a mocked test reached a live CE broker socket (patch the broker)')


def _socket_connect(conn, address):
    _reject_live_broker(address)
    return _REAL_SOCKET_CONNECT(conn, address)


def _socket_connect_ex(conn, address):
    _reject_live_broker(address)
    return _REAL_SOCKET_CONNECT_EX(conn, address)


if not LIVE:
    socket.socket.connect = _socket_connect
    socket.socket.connect_ex = _socket_connect_ex

# A kernel netlink socket would read this machine's live kernel state. Mocked tests are refused the way a
# sandbox refuses it, so product code takes its own "unavailable" path; tests that need one pass a fake socket.
_REAL_SOCKET_INIT = socket.socket.__init__


def _socket_init(conn, family=-1, type=-1, proto=-1, fileno=None):
    if fileno is None and family == socket.AF_NETLINK:
        import errno
        raise PermissionError(errno.EPERM, 'a mocked test never opens a kernel netlink socket')
    return _REAL_SOCKET_INIT(conn, family, type, proto, fileno)


if not LIVE:
    socket.socket.__init__ = _socket_init

# The same rule for the OM Hermes administrator mode (#62): its state file and the installed gateway
# unit are this machine's. A mocked test starts from neither (no activation) unless it says otherwise.
import ce_hermes_paths as _hp            # noqa: E402

if not LIVE:
    _hp.ADMIN_STATE = pathlib.Path('/nonexistent/ce-test-machine/admin-mode.json')
    _hp.INSTALLED_UNIT = pathlib.Path('/nonexistent/ce-test-machine/ce-hermes.service')
    # Whether this machine waits for a reboot is its own; a mocked test is told nothing (None).
    c.MODULES = pathlib.Path('/nonexistent/ce-test-machine/modules')
    # Mocked Watch and monitor tests never read the live host Orca orchestration.db (#1182).
    _HOST_ORCA_DB_PATH = str((c.HOME / '.config' / 'orca' / 'orchestration.db').resolve())
    c.ORCA_DB = pathlib.Path('/nonexistent/ce-test-machine/orchestration.db')
    _REAL_SQLITE_CONNECT = sqlite3.connect

    def _guarded_sqlite_connect(database, *args, **kwargs):
        raw = os.fsdecode(database) if isinstance(database, (str, bytes, os.PathLike)) else ''
        if raw.startswith('file:'):
            parsed = urllib.parse.urlsplit(raw)
            candidate = urllib.parse.unquote(parsed.path)
        else:
            candidate = raw
        if candidate and candidate != ':memory:':
            try:
                resolved = str(pathlib.Path(candidate).resolve())
            except OSError:
                resolved = os.path.normpath(os.path.abspath(candidate))
            if resolved == _HOST_ORCA_DB_PATH:
                raise sqlite3.OperationalError(
                    'a mocked test blocked from opening live host orchestration.db '
                    f'({_HOST_ORCA_DB_PATH}); inject a fixture DB'
                )
        return _REAL_SQLITE_CONNECT(database, *args, **kwargs)

    sqlite3.connect = _guarded_sqlite_connect

# The same rule for the Orca window records (#224): a mocked test reads neither this machine's systemd, Orca
# nor admin store, and writes no window into it, unless it patches ce_orca_window's seams itself.
import ce_orca_window as _ow             # noqa: E402
import ce_orca_proc as _op               # noqa: E402


def _window_unpatched(*_args, **_kwargs):
    raise AssertionError('a mocked test reached the Orca window capture (patch ce_orca_window)')


def _proc_unpatched(*_args, **_kwargs):
    raise AssertionError('a mocked test reached the Orca process reader (patch ce_orca_proc)')


#: The real readers, for a test that points them at its own temporary /proc and cgroup tree.
WINDOW_SEAMS = {name: getattr(_ow, name) for name in ('_service', '_orca', '_default_store', '_processes', '_start')}
PROC_SEAMS = {name: getattr(_op, name) for name in ('_service', '_processes', '_start')}

if not LIVE:
    _ow.ROOT = pathlib.Path('/nonexistent/ce-test-machine/orca-windows')
    _ow._service = _ow._orca = _ow._default_store = _ow._processes = _ow._start = _window_unpatched
    _op._service = _op._processes = _op._start = _proc_unpatched

# And for Orca's saved profile (#1304), which the dead-tab proof reads through a child of the owner.
import ce_orca_status_prune as _saved_profile  # noqa: E402


def _profile_unpatched(*_args, **_kwargs):
    raise AssertionError('a mocked test reached the saved Orca profile (patch ce_orca_status_prune._as_owner)')


SAVED_PROFILE_SEAM = _saved_profile._as_owner
if not LIVE:
    _saved_profile._as_owner = _profile_unpatched

# The same rule for the Orca pending-activation marker (#349): /var/lib/ce-dev/orca-pending.json is this machine's.
# A mocked test never reads, stages or clears it; a test that needs a marker patches ce_orca.PENDING to its own
# temporary path (or patches ce_orca.pending). The stand-in keeps the host path's name for messages and refuses
# every file operation, which all pass through os.fspath.
import ce_orca as _orca                  # noqa: E402

#: The host marker the stand-in names.
HOST_ORCA_PENDING = _orca.PENDING


class _HostOrcaPending(type(HOST_ORCA_PENDING)):
    def __fspath__(self):
        raise AssertionError('a mocked test reached the host Orca pending marker ' + str(self)
                             + ' (patch ce_orca.PENDING to a temporary path)')


#: The stand-in a mocked test finds in ce_orca.PENDING.
ORCA_PENDING_GUARD = _HostOrcaPending(HOST_ORCA_PENDING)

if not LIVE:
    _orca.PENDING = ORCA_PENDING_GUARD

# The same rule for the caller's terminal settings: a shell or CI that exports
# FORCE_COLOR would otherwise style every report a test captures. Captured output is
# not a terminal, so without these it is plain; a test that wants colour sets them.
for _name in ('FORCE_COLOR', 'CLICOLOR_FORCE'):
    os.environ.pop(_name, None)

# The same rule for the private browser UI's OM projection, comms, roster, latency and refresh paths:
# /run/ce-admin/om/* and /run/ce-admin/om-refresh/refresh.req belong to the live host. Every mocked
# process starts under its own temporary root, and every unittest.TestCase gets a unique per-test
# temporary root (while explicit patch.object overrides in projection/comms tests continue to work).
from ce_browser_ui import server as _ui_server   # noqa: E402
import ce_stage_d as _stage_d            # noqa: E402

OM_SERVER_PATHS = (
    ('OM_PROJECTION_PATH', pathlib.Path('om/om.json')),
    ('OM_COMMS_PATH', pathlib.Path('om/comms.ndjson')),
    ('OM_ROSTER_PATH', pathlib.Path('om/roster.json')),
    ('OM_LINK_LATENCY_SOCKET', pathlib.Path('om/link-latency.sock')),
    ('OM_REFRESH_REQUEST_PATH', pathlib.Path('om-refresh/refresh.req')),
)


def _set_om_paths(root: pathlib.Path):
    for name, rel in OM_SERVER_PATHS:
        setattr(_ui_server, name, root / rel)


def _set_stage_d_root(root: pathlib.Path):
    base = root / 'stage-d-root'
    base.mkdir(exist_ok=True)
    os.chmod(base, 0o700)
    cur = base
    for part in _stage_d.HOLD_ANCESTORS:
        cur = cur / part
        cur.mkdir(exist_ok=True)
        os.chmod(cur, 0o755)
    _stage_d.HOLD_ROOT = base
    _stage_d.CUSTODY_UID = os.geteuid()
    home = base / 'home'
    home.mkdir(exist_ok=True)
    os.chmod(home, 0o700)
    _stage_d.RECORDS_HOME = home


@contextlib.contextmanager
def isolate_om_projection(root):
    """Redirect the private UI's OM projection, latency socket and refresh trigger for one fixture."""
    base = pathlib.Path(root)
    with patch.object(_ui_server, 'OM_PROJECTION_PATH', base / 'om/om.json'), \
         patch.object(_ui_server, 'OM_LINK_LATENCY_SOCKET', base / 'om/link-latency.sock'), \
         patch.object(_ui_server, 'OM_REFRESH_REQUEST_PATH', base / 'om-refresh/refresh.req'):
        yield base


_REAL_TESTCASE_RUN = unittest.TestCase.run


def _isolated_om_run(test, result=None):
    saved = {name: getattr(_ui_server, name) for name, _ in OM_SERVER_PATHS}
    saved_stage_d = (_stage_d.HOLD_ROOT, _stage_d.CUSTODY_UID, _stage_d.RECORDS_HOME)
    with tempfile.TemporaryDirectory(prefix='ce-om-test-') as root:
        root_path = pathlib.Path(root)
        _set_om_paths(root_path)
        _set_stage_d_root(root_path)
        try:
            return _REAL_TESTCASE_RUN(test, result)
        finally:
            for name, value in saved.items():
                setattr(_ui_server, name, value)
            _stage_d.HOLD_ROOT, _stage_d.CUSTODY_UID, _stage_d.RECORDS_HOME = saved_stage_d


if not LIVE:
    _OM_PROC_DIR = tempfile.TemporaryDirectory(prefix='ce-om-proc-')
    atexit.register(_OM_PROC_DIR.cleanup)
    _proc_root = pathlib.Path(_OM_PROC_DIR.name)
    _set_om_paths(_proc_root)
    _set_stage_d_root(_proc_root)
    unittest.TestCase.run = _isolated_om_run

# The same rule for every default native port (#236): a mocked test that launches a host tool (sudo, systemctl,
# systemd-run, orca, pod, claude, codex, hermes, ...), runs a git push or reaches a CE socket raises
# DefaultNativePortCalled before anything exists, and the hit fails its run even when the code catches it.
import native_guard                      # noqa: E402


def _native_guard_missing_install(mod):
    """Describe an incomplete native_guard module using names, paths, size and digest only."""
    mod_file = getattr(mod, '__file__', None)
    spec = getattr(mod, '__spec__', None)
    spec_info = None if spec is None else {
        'name': getattr(spec, 'name', None),
        'origin': getattr(spec, 'origin', None),
        'cached': getattr(spec, 'cached', None),
        'loader': type(getattr(spec, 'loader', None)).__name__,
    }
    disk = 'file=None'
    if isinstance(mod_file, (str, os.PathLike)):
        try:
            data = pathlib.Path(mod_file).read_bytes()
            disk = f'size={len(data)} sha256={sha256(data).hexdigest()}'
        except OSError as exc:
            disk = f'disk_error={type(exc).__name__}'
    keys = sorted(vars(mod))[:20]
    return (
        'native_guard missing install: '
        f'file={mod_file!r} spec={spec_info!r} '
        f'cached={getattr(mod, "__cached__", None)!r} '
        f'{disk} keys={keys!r} sys_path={sys.path[:5]!r}'
    )


if not LIVE:
    if not callable(getattr(native_guard, 'install', None)):
        raise ImportError(_native_guard_missing_install(native_guard))
    native_guard.install(c)


def tool(name):
    """Load tools/NAME.py as a module, so a test can call its functions in process."""
    spec = importlib.util.spec_from_file_location('tool_' + name.replace('-', '_'), ROOT / 'tools' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: The command names the kit no longer installs: one list, owned by the guidance tool.
RETIRED_COMMANDS = tool('check-command-guidance').RETIRED

#: What systemctl and sudo print when the calling context refuses to answer.
BUS_REFUSAL = ('Failed to connect to system scope bus via local transport: Operation not permitted '
               '(consider using --machine=<user>@.host --user to connect to bus of other user)')
SUDO_NNP = 'sudo: The "no new privileges" flag is set, which prevents sudo from running as root.'

#: Projects the CLI tests pretend are registered.
PROJECTS = ('example.com', 'demo-intake', 'orchestrate', 'os')


def fake_live(key):
    return PROJECTS if key == 'projects' else ()


@contextlib.contextmanager
def owner_patches(module):
    """Run `module` as the owner account in a mocked context: right host, uid 1000, named OWNER."""
    with patch.object(module, 'require_host'), patch('os.geteuid', return_value=1000), \
         patch('pwd.getpwuid', return_value=type('Owner', (), {'pw_name': c.OWNER})()):
        yield


def client_ref(req):
    """The client_ref Hermes names one intended action with, derived from what the action is (its
    capability, inputs and the instruction it cites as sent): a retry of the same request after a lost
    reply reuses it and gets that action back; another action names itself anew. A deliberate repeat
    (tests again, CI again) takes a different ref, which a test passes explicitly."""
    import hashlib
    action = {k: req.get(k) for k in ('capability', 'args', 'source')}
    return 'act-' + hashlib.sha256(json.dumps(action, sort_keys=True, default=str).encode()).hexdigest()[:24]


def named(req, who=None):
    """`req` as Hermes sends a change: with a client_ref (its own, or the one derived from the action).
    Reads (class O) and requesters other than Hermes are left as they are."""
    import ce_admin_capabilities as caps
    if 'client_ref' in req or (who is not None and who.get('kind') not in ('hermes-gateway', 'hermes-chat')):
        return req
    try:
        if caps.get(req.get('capability')).cls == 'O':
            return req
    except (caps.Invalid, TypeError):
        return req
    return dict(req, client_ref=client_ref(req))


def git(root, *args, home=None):
    """Run git in a disposable repository with one fixed identity."""
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@x', GIT_COMMITTER_NAME='t',
               GIT_COMMITTER_EMAIL='t@x', HOME=str(home or root))
    root = pathlib.Path(root)
    location = ['--git-dir', str(root)] if (root / 'HEAD').is_file() and (root / 'objects').is_dir() else ['-C', str(root)]
    return subprocess.run(['git', *location, *args], check=True, env=env, capture_output=True, text=True)


def git_repo(root, files=None, branch='main', home=None):
    """A committed repository at `root`, one commit holding `files` (name -> text)."""
    root = pathlib.Path(root)
    root_real = root.resolve()
    items = {'f': 'x'} if files is None else files
    validated = []
    for name, text in items.items():
        rel = pathlib.Path(name)
        if rel.is_absolute() or '..' in rel.parts:
            raise AssertionError(f'git_repo refuses path outside {root_real}: {name!r}')
        cur = root_real
        for part in rel.parts:
            if part in ('', '.'):
                continue
            cur = cur / part
            if cur.is_symlink():
                raise AssertionError(f'git_repo refuses writing through symlink: {cur}')
        target = root / rel
        resolved = target.resolve()
        if resolved == root_real or not resolved.is_relative_to(root_real):
            raise AssertionError(f'git_repo refuses path outside {root_real}: {name!r} -> {resolved}')
        validated.append((target, text))
    root.mkdir(parents=True, exist_ok=True)
    git(root, 'init', '-q', '-b', branch, home=home)
    for target, text in validated:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    git(root, 'add', '-A', home=home)
    git(root, 'commit', '-q', '-m', 'init', home=home)
    return root


class WorkspaceHome:
    """A temporary, contract-clean CE home for workspace tests.

    Builds ~/dev and ~/worktrees with the registered repositories, the trusted Orca
    policy directory and the two authority files, all owned by the test
    account. Tests break exactly one rule and assert what the workspace contract
    says about it. Ownership is judged against the test account, never root, so the
    fixture behaves the same on the appliance and on a CI runner.
    """

    def __init__(self, repos=('demo-intake',), home_entries=None):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.home = base / 'home'
        self.dropins = base / 'dropins'
        self.config = base / 'config.json'
        self.agents = base / 'AGENTS.md'
        self.cfg = {'repos': list(repos), 'writable_profiles': ['.cache'],
                    'home_entries': list(home_entries if home_entries is not None
                                         else ['dev', 'worktrees', '.cache', '.config', '.local'])}
        for d in ('dev', 'worktrees', '.cache', '.config', '.local'):
            (self.home / d).mkdir(parents=True)
        for d in ('dev', 'worktrees'):
            os.chmod(self.home / d, 0o755)
        for r in repos:
            (self.home / 'dev' / r).mkdir()
            (self.home / 'worktrees' / r).mkdir()
        self.config.write_text(json.dumps(self.cfg))
        self.agents.write_text('policy\n')
        for f in (self.config, self.agents):
            os.chmod(f, 0o644)
        self.dropins.mkdir()
        self.write_dropins()

    def write_dropins(self, cfg=None):
        for k, v in p.orca_dropins(cfg or self.cfg, self.home).items():
            c.atomic(self.dropins / k, v)

    def git_repo(self, repo):
        return git_repo(self.home / 'dev' / repo, home=self.home)

    def kwargs(self):
        return dict(home=self.home, cfg=self.cfg, dropins=self.dropins,
                    authority=[self.agents, self.config], trusted_uids=(0, os.getuid()),
                    policy={'state': 'CURRENT', 'disk': 'g', 'running': {'generation': 'g'}})

    def cleanup(self):
        self.t.cleanup()


def tool_observations(values):
    """A ce_toolchain.observe stand-in: each listed tool is present, and was run when execution was
    asked for; a tool mapped to None, or not listed, is proven absent."""
    import ce_toolchain as tc
    return lambda tool, execute=False: (tc.seen(values[tool], 'executable' if execute else 'metadata')
                                        if values.get(tool) is not None else tc.missing(tool + ' is absent'))


def tool_metadata(values):
    """A ce_toolchain._metadata stand-in: `values` maps tool -> the version its files show; a tool
    that maps to None, or is not listed, is proven absent."""
    import ce_toolchain as tc
    return lambda tool: (tc.seen(values[tool], 'metadata') if values.get(tool) is not None
                         else tc.missing(tool + ' is absent'))


def orca_owner_properties():
    """Mocked systemctl show for the reviewed trusted-owner unit."""
    return dict(User='j3w1', Group='j3w1', Slice='ce-workloads.slice', NoNewPrivileges='no',
                ProtectSystem='no', ProtectHome='no', PrivateTmp='no', PrivatePIDs='no', PrivateDevices='no',
                ProtectKernelTunables='no', ProtectKernelModules='no', ProtectControlGroups='no',
                ProtectHostname='no',ProtectClock='no',ProtectKernelLogs='no',PrivateUsers='no',
                PrivateNetwork='no',PrivateIPC='no',PrivateMounts='no',
                RestrictSUIDSGID='no', RestrictNamespaces='no',
                ProtectProc='default',ProcSubset='all',
                CapabilityBoundingSet=' '.join('cap_'+name for name in (
                    'chown dac_override dac_read_search fowner fsetid kill setgid setuid setpcap linux_immutable '
                    'net_bind_service net_broadcast net_admin net_raw ipc_lock ipc_owner sys_module sys_rawio '
                    'sys_chroot sys_ptrace sys_pacct sys_admin sys_boot sys_nice sys_resource sys_time '
                    'sys_tty_config mknod lease audit_write audit_control setfcap mac_override mac_admin '
                    'syslog wake_alarm block_suspend audit_read perfmon bpf checkpoint_restore').split()),
                ExecStartPre='/usr/local/lib/ce-dev/bin/ce-firewall-check dev',
                Restart='on-failure', KillMode='process', TimeoutStopUSec='1min')


# ---------- Orca's full orchestration records, as fakes must answer them (#358) ----------
# Shapes from tests/fixtures/orca-orchestration-1.4.251.json (1.4.251 `--full`; 1.4.230's default output).

def orca_run_row(row):
    """An `orchestration run-list --full` row: it always names its coordinator (null when unbound) and legacy flag."""
    return {'coordinator_handle': None, 'legacy': 0, **row}


def orca_worker_page(workers, *, limit=100):
    """The `page` of a complete single-page `orchestration worker-list --full` answer holding `workers`."""
    return {'limit': limit, 'total': len(workers), 'hasMore': False, 'nextCursor': None}


def orca_full(result, *, runtime='fixture-runtime', request='fixture-request'):
    """A successful full-record answer: Orca always sends its request id and runtime with the result."""
    return {'id': request, 'ok': True, 'result': result, '_meta': {'runtimeId': runtime}}


#: #403: the retired Hermes Director's recorded route, for fixtures of its stored `director` record and of the
#: paths that still read one. The product gives `director` no route (ce_roles.ROUTES).
HERMES_DIRECTOR_ROUTE = {'agent': 'hermes', 'provider': 'openai-codex', 'model': 'gpt-6.1-sol', 'effort': 'high'}


def role_route(role):
    """A role's route for a fixture record: the retired Hermes Director's is its recorded one (#403)."""
    import ce_roles_thin as ce_roles
    return HERMES_DIRECTOR_ROUTE if role == 'director' else ce_roles.ROUTES[role]


def role_folders(case):
    """A started role finds its reserved folder, whatever this machine has under ~/worktrees (#1343)."""
    import ce_roles_thin as ce_roles
    patcher = patch.object(ce_roles, '_role_folder_exists', return_value=True)
    patcher.start()
    case.addCleanup(patcher.stop)
    return patcher


def fixture_role(case, route):
    """#403: make `director` a fixture role for one test case: a fixed role without a project or a route choice.

    The product gives that name no route and no guide (the Hermes Director is retired, and a role without a route
    is refused), so the fixture supplies `route` and reads the one Director's guide for it. Only for tests of the
    kept role engine that were written against this role name; no product path does this."""
    from unittest.mock import patch
    import ce_roles_thin as ce_roles
    real = ce_roles.guide
    for fixture in (patch.dict(ce_roles.ROUTES, {'director': dict(route)}),
                    patch.object(ce_roles, 'guide', side_effect=real)):
        fixture.start()
        case.addCleanup(fixture.stop)


# ---------- real-filesystem (ext4) helpers for orchestration DB inode-reuse tests (#590 item 33d) ----------

OM_TEST_DB_CORE_TABLES = """
    CREATE TABLE runs (id TEXT PRIMARY KEY, objective TEXT NOT NULL, coordinator_handle TEXT);
    CREATE TABLE run_coordinator_handles (run_id TEXT NOT NULL, terminal_handle TEXT NOT NULL);
    CREATE TABLE tasks (id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, created_by_terminal_handle TEXT,
                        task_title TEXT, display_name TEXT, spec TEXT NOT NULL, status TEXT);
    CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT,
                                    assignee_handle TEXT, creator_handle TEXT, status TEXT, created_at TEXT);
    CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT, agent_terminal_handle TEXT,
                                    start_options TEXT, created_at TEXT, updated_at TEXT);
"""

OM_TEST_DB_DOCK_FACTS_TABLE = """
    CREATE TABLE worker_dock_facts (dispatch_id TEXT PRIMARY KEY, state TEXT, model TEXT,
                                    settlement TEXT, changed_at INTEGER);
"""

OM_TEST_DB_DOCK_REVISION_TABLE = """
    CREATE TABLE worker_dock_revision (id INTEGER PRIMARY KEY CHECK(id = 1), revision INTEGER NOT NULL);
"""

OM_TEST_DB_PRESENCE_TABLE = """
    CREATE TABLE worker_presence (dispatch_id TEXT PRIMARY KEY, presence TEXT);
"""

OM_TEST_DB_MESSAGE_TABLES = """
    CREATE TABLE messages (id TEXT, run_id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT,
                           body TEXT, type TEXT, priority TEXT, payload TEXT,
                           sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);
    CREATE TABLE message_dispatch_provenance (message_id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT);
"""


def om_test_db_schema(*, dock_facts: bool = True, dock_revision: bool = False,
                      presence: bool = False, extra_sql: str = '') -> str:
    """Assemble standard orchestration SQLite test DDL with optional dock/presence tables."""
    parts = [OM_TEST_DB_CORE_TABLES]
    if presence:
        parts.append(OM_TEST_DB_PRESENCE_TABLE)
    if dock_facts:
        parts.append(OM_TEST_DB_DOCK_FACTS_TABLE)
    if dock_revision:
        parts.append(OM_TEST_DB_DOCK_REVISION_TABLE)
    parts.append(OM_TEST_DB_MESSAGE_TABLES)
    if extra_sql:
        parts.append(extra_sql)
    return ''.join(parts)


def init_om_test_db(conn, *, dock_facts: bool = True, dock_revision: bool = False,
                    presence: bool = False, extra_sql: str = '') -> None:
    """Create standard orchestration test tables on `conn` and execute any trailing `extra_sql`."""
    conn.executescript(om_test_db_schema(
        dock_facts=dock_facts, dock_revision=dock_revision, presence=presence, extra_sql=extra_sql,
    ))


_OM_TEST_DB_SCHEMA = om_test_db_schema(
    dock_facts=True,
    extra_sql="""
    INSERT INTO runs VALUES ('run_1', 'Obj', 'term_coord');
    INSERT INTO tasks VALUES ('t_1', 'run_1', NULL, NULL, 'build · one', NULL, 'spec', 'dispatched');
""",
)


def fstype(path: pathlib.Path) -> str | None:
    """Return the mounted filesystem type for `path` from `/proc/mounts`, or None if unreadable."""
    try:
        target = os.path.realpath(str(path))
        best_mp = ''
        best_fs = None
        with open('/proc/mounts', 'r', encoding='utf-8') as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp, fs = parts[1].replace('\\040', ' '), parts[2]
                if target == mp or target.startswith(mp.rstrip('/') + '/'):
                    if len(mp) >= len(best_mp):
                        best_mp = mp
                        best_fs = fs
        return best_fs
    except OSError:
        return None


@contextlib.contextmanager
def real_fs_tempdir(*, prefix: str = 'om-ext4-', require_real: bool = True):
    """Yield a temporary `pathlib.Path` on a non-tmpfs filesystem, always cleaned up on exit.

    Tries the system temp directory first, then the neutral `~/.cache/ce-dev/` cache directory.
    When `require_real=True` and no writable non-tmpfs directory is available, skips the test
    with a clear message instead of silently falling back to tmpfs.
    """
    tmp: str | None = None
    candidates: list[tuple[pathlib.Path, bool]] = [
        (pathlib.Path(tempfile.gettempdir()), False),
        (pathlib.Path.home() / '.cache/ce-dev', True),
    ]
    for base, may_create in candidates:
        try:
            if may_create:
                base.mkdir(parents=True, exist_ok=True)
            fs = fstype(base)
            if fs is not None and fs != 'tmpfs':
                tmp = tempfile.mkdtemp(dir=str(base), prefix=prefix)
                break
        except OSError:
            continue
    if tmp is None:
        if require_real:
            raise unittest.SkipTest('no writable non-tmpfs directory available for real-filesystem inode-reuse test')
        tmp = tempfile.mkdtemp(prefix=prefix)
    try:
        yield pathlib.Path(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def open_fds_for_inode(dev: int, ino: int) -> list[int]:
    """Return all open file descriptors in `/proc/self/fd` whose `fstat` matches `(dev, ino)`."""
    hits: list[int] = []
    for name in os.listdir('/proc/self/fd'):
        try:
            fd_num = int(name)
            info = os.fstat(fd_num)
        except (ValueError, OSError):
            continue
        if (info.st_dev, info.st_ino) == (dev, ino):
            hits.append(fd_num)
    return hits


def _populate_om_db(cn, ctx_id: str, model_name: str) -> None:
    cn.executescript(_OM_TEST_DB_SCHEMA)
    cn.execute(
        "INSERT INTO dispatch_contexts VALUES (?, 'run_1', 't_1', 'term_w1', 'term_coord', 'dispatched', '2026-11-27 00:01:00')",
        (ctx_id,),
    )
    cn.execute(
        "INSERT INTO worker_dispatches VALUES (?, 'ready', 'term_w1', ?, '2026-11-27 00:01:00', '2026-11-27 00:01:00')",
        (ctx_id, json.dumps({'launch': {'effective': {'agent': 'codex', 'model': model_name, 'effort': 'high'}}})),
    )
    cn.commit()


def open_om_wal_db(path: pathlib.Path, ctx_id: str, model_name: str):
    """Create and return an open WAL-mode orchestration SQLite connection with one active worker dispatch."""
    cn = sqlite3.connect(path)
    cn.execute('PRAGMA journal_mode=WAL')
    _populate_om_db(cn, ctx_id, model_name)
    return cn


def make_om_wal_db(path: pathlib.Path, ctx_id: str, model_name: str) -> None:
    """Create a minimal WAL-mode orchestration SQLite DB at `path` with one active worker dispatch."""
    cn = open_om_wal_db(path, ctx_id, model_name)
    cn.close()


def init_om_store(root: pathlib.Path, *, release: str):
    """Initialize an active temporary ce_admin_store.Store under `root`."""
    import ce_admin_store as st

    store = st.Store(root / 'admin', root / 'anchor')
    store.init()
    store.update_state(lambda s: s.update(mode='normal', setup={'release': release},
                                          monitoring={'state': 'active'}))
    return store


def init_om_workspace(root: pathlib.Path, *, release: str = '5.0.27',
                      registered: tuple[str, ...] = ('forge',)):
    """Initialize a temporary admin store and standard OM/monitor/pod/orca directory layout."""
    from ce_work import wake

    store = init_om_store(root, release=release)
    mon_dir = root / 'monitor'
    mon_dir.mkdir()
    pod_dir = root / 'pod'
    pod_dir.mkdir()
    pod_cfg = root / 'pod.yaml'
    pub_path = root / 'om/om.json'
    comms_path = root / 'om/comms.ndjson'
    roster_path = root / 'om/roster.json'
    state_path = wake.roster_state_path(roster_path)
    wake_path = root / 'om/wake.pending'
    db_path = root / 'orca/orchestration.db'
    db_path.parent.mkdir(parents=True)
    admin = types.SimpleNamespace(store=store, registered=registered)
    return types.SimpleNamespace(
        store=store, mon_dir=mon_dir, pod_dir=pod_dir, pod_cfg=pod_cfg,
        pub_path=pub_path, comms_path=comms_path, roster_path=roster_path,
        state_path=state_path, wake_path=wake_path, db_path=db_path, admin=admin,
    )


def empty_om_build(text: str = 'ok') -> dict:
    """Minimal empty projection build payload shared by OM wake/projection tests."""
    return {
        'text': text,
        'board': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
        'now': {'agents': [], 'work': [], 'needs_j3w1': [], 'build': [{'records_at': 'now'}]},
        'first': {'ok': True},
        'tabs': {},
        'sleeping_work': {'total': 0, 'to_land': 0, 'orphans': 0, 'stale_base': 0, 'merged': 0,
                          'unknown': 0, 'complete': True, 'failed_repos': [], 'rows': []},
    }


def node_test_points(stdout, path):
    """(passed, failed) test points in a node --test TAP report, leaving out the record Node writes for the file
    itself: an empty or test-less file still reports one passing "test" named by its path."""
    passed = failed = 0
    for line in stdout.splitlines():
        point = re.match(r'\s*(not ok|ok) \d+ - (.*?)(?: # (?:SKIP|TODO)\b.*)?$', line)
        if not point or point.group(2) in (str(path), os.path.abspath(str(path))):
            continue
        if point.group(1) == 'not ok':
            failed += 1
        elif ' # SKIP' not in line and ' # TODO' not in line:
            passed += 1
    return passed, failed


def replace_om_db(target: pathlib.Path, ctx_id: str, model_name: str, *,
                  staged_name: str = 'staged.db', wal: bool = False) -> tuple[int, int]:
    """Unlink `target` (and `-wal`/`-shm`), create a staged replacement DB in the same dir, and rename into place.

    With `wal=False` (default), serializes an in-memory SQLite image into a single staged file so only
    one inode is allocated immediately after unlinking `target` (maximizing ext4 freed-inode reuse).
    Returns the new `(st_dev, st_ino)` of `target`.
    """
    import sqlite3

    data: bytes | None = None
    if not wal:
        cn = sqlite3.connect(':memory:')
        try:
            _populate_om_db(cn, ctx_id, model_name)
            data = cn.serialize()
        finally:
            cn.close()
    for suffix in ('', '-wal', '-shm'):
        pathlib.Path(str(target) + suffix).unlink(missing_ok=True)
    staged = target.with_name(staged_name)
    if wal:
        make_om_wal_db(staged, ctx_id, model_name)
        for suffix in ('-wal', '-shm'):
            pathlib.Path(str(staged) + suffix).unlink(missing_ok=True)
    else:
        assert data is not None
        with open(staged, 'wb') as fh:
            fh.write(data)
    os.replace(staged, target)
    st_info = target.stat()
    return (st_info.st_dev, st_info.st_ino)


# ---------- Shared browser UI renovation test constants & driver runner ----------

BANNED_JS_SINKS = (
    'innerHTML', 'outerHTML', 'insertAdjacentHTML',
    'createContextualFragment', 'DOMParser', 'document.write',
)


def run_node_driver(script: str, label: str, *args: str, timeout: int = 90) -> None:
    """Run an embedded ESM Node driver script with repo root cwd; raise AssertionError on non-zero exit."""
    proc = subprocess.run(
        ['node', '--input-type=module', '-', *args],
        input=script,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f'{label} driver {" ".join(args)} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}'
        )
