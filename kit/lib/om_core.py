"""Shared OS deployment and runtime primitives."""
from __future__ import annotations
import contextlib, datetime as dt, errno, fcntl, json, os, pathlib, pwd, re, socket, stat, subprocess, tempfile, time
from contextvars import ContextVar
from typing import Any
import om_settings as _settings

# ---------- the deployment settings ----------
_DEPLOY = _settings.core_snapshot()
TIME_ZONE = _DEPLOY['time_zone']
GITHUB_USER = _DEPLOY['github_user']
OWNER = _DEPLOY['linux_user']
# Registered owner workstations. Names are inventory, not SSH authorization: each
# workstation still enrolls its own destination keys and independently pins hosts.
WORKSTATIONS = tuple(_DEPLOY['workstations'])
DEV_HOST, EDGE_HOST = _DEPLOY['machine_name'], _DEPLOY['gateway']['host']
#: Every machine this kit builds, by role.
HOSTS = {'dev': DEV_HOST, 'edge': EDGE_HOST}
ROLES = tuple(HOSTS)
DOMAIN = _DEPLOY['domain']
PREVIEW_DOMAIN = _DEPLOY['preview']['address']
TAILSCALE_LOGIN = _DEPLOY['tailscale']['login']
#: The private OM Browser viewer's own name (PES #147): it resolves only to dev's tailnet addresses, ce-edge never
#: routes or serves it, and no preview may claim it. om_browser_ui.settings.PRIVATE_NAMES holds the same name.
VIEWER_NAME = _settings.viewer_name()
VIEWER_NAMES = (VIEWER_NAME,) if VIEWER_NAME else ()
RETIRED_VIEWER_LABELS = ('browser',)
DEV_LAN, EDGE_LAN, ESXI_LAN = _DEPLOY['dev_lan'], _DEPLOY['gateway']['lan'], _DEPLOY['esxi_lan']
PUBLIC_IPV4 = _DEPLOY['public_ipv4']
TAILSCALE_UDP = 41641
ORCA_PORT = 6768
#: The CE Telegram relay's Bot API facade for the Hermes gateway: loopback only (#62).
RELAY_PORT = 6790
PREVIEW_PORTS = (20000, 20999)
PREVIEW_MAX_TTL = 10080        # minutes: seven days
DEV_VCPU = _DEPLOY['dev_vcpu']
#: The VM each role is built as (docs/build/ESXI-ARCH.md): vCPUs and memory in GiB.
ROLE_SPEC = {'dev': {'vcpu': DEV_VCPU, 'ram_gib': 64}, 'edge': {'vcpu': 2, 'ram_gib': 4}}

# ---------- where things live ----------
HOME = pathlib.Path(_DEPLOY['home'])
# Paths under HOME are derived where they are used (HOME / 'dev', ...), so a test that points
# HOME at a temporary directory moves them all. These names are for the fixed, real layout.


def pod_bin(home: pathlib.Path | None = None) -> str:
    """Return the owner's installed Pod CLI path without relying on PATH."""
    return str((HOME if home is None else home) / '.local/bin/pod')
DEV_ROOT = HOME / 'dev'
WORKTREES = HOME / 'worktrees'
STATE = HOME / '.local/state/om'
REPORTS = STATE / 'reports'
ETC = pathlib.Path('/etc/om')
CONFIG = ETC / 'config.json'
AUTHORITY = ETC / 'AGENTS.md'
VAR = pathlib.Path('/var/lib/om')
ROLLBACK = VAR / 'rollback'
INSTALLED = pathlib.Path('/usr/local/lib/om')
ENTRY = INSTALLED / 'bin/omctl'
BINDIR = pathlib.Path('/usr/local/bin')
RELEASE_FILE = 'release.json'
MANIFEST_FILE = 'source-manifest.json'
ORCA_ROOT = pathlib.Path('/opt/orca')
ORCA_UNIT = 'orca-serve.service'
ORCA_DROPINS = pathlib.Path('/etc/systemd/system/orca-serve.service.d')
LOCAL_REG = pathlib.Path('/var/lib/om-preview-local')
#: The viewer's TLS terminator on dev, in name mode: Tailscale Serve forwards the viewer's tailnet port to this
#: loopback address with a PROXY v2 header (a port below 1024, which no agent can take), and the terminator's
#: certificates live under the root-only directory (om_browser_certs).
VIEWER_TLS_ADDRESS = ('127.0.0.1', 443)
VIEWER_TLS_DIR = pathlib.Path('/var/lib/om-browser-tls')

#: Single-flight locks, one per kind of change.
LOCKS = {'projects': '/run/om-workspace.lock', 'preview-local': '/run/om-preview-local.lock',
         'edge-nginx': '/run/om-preview-edge.lock', 'tls': '/run/om-tls.lock',
         'orca': '/run/om-orca-management.lock', 'release': '/run/om-update.lock'}
#: Dev-side shared writer lock for gateway preview mutations (`publish`, `omctl preview down`,
#: and `edge.preview.remove`). Root creates it 0644; callers open O_RDONLY and flock(LOCK_EX)
#: so DynamicUser=yes govx units and the owner share one lock with no extra write paths or groups.
EDGE_PREVIEW_LOCK = pathlib.Path(LOCKS['edge-nginx'])
_EDGE_PREVIEW_LOCK_UIDS: tuple[int, ...] = (0,)

#: Deployment defaults.
PROFILE = {'owner': OWNER, 'workstations': list(WORKSTATIONS),
           'domain': DOMAIN, 'public_ipv4': PUBLIC_IPV4, 'esxi_lan': ESXI_LAN,
           'dev': {'hostname': DEV_HOST, 'lan': DEV_LAN, 'vcpu': DEV_VCPU},
           'edge': {'hostname': EDGE_HOST, 'lan': EDGE_LAN},
           'preview': {'port_min': PREVIEW_PORTS[0], 'port_max': PREVIEW_PORTS[1],
                       'max_ttl_minutes': PREVIEW_MAX_TTL},
           'tailscale': {'udp_port': TAILSCALE_UDP}}

#: One glyph per status, wherever a status is printed as text.
GLYPHS_BY_LEVEL = {'PASS': '✓', 'INFO': 'i', 'WARN': '!', 'DRIFT': '≠', 'FAIL': '✕', 'NOT_TESTED': '·'}

SLUG = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z')
REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
HOST = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.' + re.escape(PREVIEW_DOMAIN) + r'\Z')


def os_version_key(version: str | None) -> tuple[int, ...]:
    """Only the legacy 5.0.x series predates every release in the new numbering."""
    if not isinstance(version, str) or not re.fullmatch(r'v?[0-9]{1,4}(?:\.[0-9]{1,4}){2}', version):
        return ()
    major, minor, patch = map(int, version.removeprefix('v').split('.'))
    return (0 if (major, minor) == (5, 0) else 1, major, minor, patch)

def run(args: list[str], *, check=True, timeout=60, whole_tree=False, **kw):
    if whole_tree:  # At the time limit end everything the command started. Output goes to a file, never captured.
        import om_process_tree
        done = om_process_tree.run(args, text=True, timeout=timeout, **kw)
        if check: done.check_returncode()
        return done
    return subprocess.run(args, check=check, text=True, timeout=timeout, **kw)

_UPDATE_PROGRESS = ContextVar('update_progress', default=None)


@contextlib.contextmanager
def update_progress(name):
    """Write one timed result to the update output, with artifact bytes when observed."""
    import sys
    from omctl.style import echo

    start = time.monotonic()
    echo(f'Update {name} · start')
    sys.stdout.flush()
    progress = {'result': 'done', 'bytes': None}
    token = _UPDATE_PROGRESS.set(progress)
    try:
        yield progress
    except BaseException:
        progress['result'] = 'failed'
        raise
    finally:
        _UPDATE_PROGRESS.reset(token)
        size = f" · {progress['bytes']} bytes" if progress['bytes'] is not None else ''
        echo(f"Update {name} · {progress['result']}{size} · {time.monotonic() - start:.1f} s")
        sys.stdout.flush()


def update_bytes(size):
    progress = _UPDATE_PROGRESS.get()
    if progress is not None:
        progress['bytes'] = size


#: The reads without an answer of the seat that is coming back in this thread. `om_roles_thin.answers_noted` starts a list.
UNANSWERED = ContextVar('unanswered_reads', default=None)


def note_unanswered(what: str) -> None:
    """A read gave up waiting. Every kind of read says so here, whatever its caller makes of that (#1304)."""
    noted = UNANSWERED.get()
    if noted is not None:
        noted.append(what)


def capture(args: list[str], timeout=20, *, stdin=None) -> tuple[int,str]:
    # stdin=None inherits the caller's input; subprocess.DEVNULL keeps a child from prompting on it.
    try:
        p=run(args, check=False, timeout=timeout, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode,p.stdout.strip()
    except (OSError,subprocess.TimeoutExpired) as e:
        if isinstance(e,subprocess.TimeoutExpired): note_unanswered(pathlib.Path(args[0]).name)
        return 127,type(e).__name__+': '+str(e)

# Calling-context refusals (sandbox NNP sudo, missing system bus, permission walls).
# A probe the context refused to answer proves nothing about the machine either way.
INSPECTION_REFUSALS=('no new privileges','a password is required','a terminal is required',
                     'Failed to connect to system scope bus','Failed to connect to bus',
                     'Operation not permitted','Permission denied')

def inspectable(rc: int, out: str) -> bool:
    return rc==0 or not any(s in out for s in INSPECTION_REFUSALS)

def require_host(name: str, root: bool=True):
    if root and os.geteuid()!=0: raise ValueError('Run this command with sudo.')
    # Read the kernel hostname without depending on the optional hostname executable.
    if socket.gethostname().split('.')[0]!=name:
        raise ValueError(f'Refusing: expected {name}, found {socket.gethostname()}')

def config() -> dict:
    d = json.loads(CONFIG.read_text())
    for r in d['repos']: name(r, REPO)
    if len(set(d['repos'])) != len(d['repos']): raise ValueError('Duplicate registry entries.')
    for rel in d['writable_profiles']:
        if not isinstance(rel,str) or pathlib.Path(rel).is_absolute() or '..' in pathlib.Path(rel).parts or any(x.isspace() for x in rel):
            raise ValueError('Invalid writable profile: '+repr(rel))
    return d

def atomic(path: pathlib.Path, text: str, mode=0o644, *, owner=None):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            if owner is not None: os.fchown(f.fileno(),*owner)
            os.fchmod(f.fileno(),mode); f.write(text); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

class LockBusy(ValueError):
    """The existing exclusive lock could not be acquired before the deadline."""


@contextlib.contextmanager
def lock(path: str, timeout: float=10):
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'a') as f:
        deadline=time.monotonic()+timeout
        while True:
            try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); break
            except BlockingIOError:
                if time.monotonic()>=deadline: raise LockBusy('Another operation holds '+path+'; wait for it, do not run concurrently.')
                time.sleep(.1)
        try: yield
        finally: fcntl.flock(f,fcntl.LOCK_UN)


def uidgid():
    u=pwd.getpwnam(OWNER); return u.pw_uid,u.pw_gid

def require_owner(what: str = 'this command'):
    """Refuse unless running as the owner account, never as root."""
    if os.geteuid()==0 or pwd.getpwuid(os.getuid()).pw_name!=OWNER:
        raise ValueError('Run '+what+' as '+OWNER+', not root and not through sudo.')

def role_of_host() -> str|None:
    """'dev' or 'edge' from the kernel hostname, or None on any other machine."""
    host=socket.gethostname().split('.')[0]
    return next((role for role,h in HOSTS.items() if h==host),None)

MODULES = pathlib.Path('/usr/lib/modules')
REBOOT_HINT = 'A new kernel is installed; reboot when convenient (on dev that ends every Orca session).'


def reboot_pending() -> bool | None:
    """True when the running kernel's modules are gone: pacman installed another kernel, and only a reboot
    runs it. None when this cannot be told."""
    try:
        if not MODULES.is_dir(): return None
        return not (MODULES / os.uname().release).is_dir()
    except OSError:
        return None


def boot_id() -> str:
    return pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()

def meminfo_kib(key: str='MemTotal') -> int:
    for line in pathlib.Path('/proc/meminfo').read_text().splitlines():
        if line.startswith(key+':'): return int(line.split()[1])
    raise ValueError(key+' missing from /proc/meminfo')

def visible_memory_gib() -> float:
    return meminfo_kib()/1024**2

def repo_roots(repo: str) -> list[pathlib.Path]:
    """The managed roots every registered repository owns, under the current HOME."""
    return [HOME/'dev'/repo, HOME/'worktrees'/repo]

def object_id(out: str) -> str|None:
    """The 40- or 64-hex git object id in captured output, or None.

    `capture` merges stderr and `as_owner` wraps the command, so a warning can share
    the output with git's answer. The answer is the line shaped like an object id.
    """
    for line in out.splitlines():
        token=line.strip()
        if len(token) in (40,64) and all(ch in '0123456789abcdef' for ch in token): return token
    return None

def git_worktrees(root: pathlib.Path) -> list[pathlib.Path]|None:
    """Worktree paths git reports for a checkout, or None when git could not answer.

    Through as_owner: under sudo, root reading an owner checkout hits git's
    dubious-ownership refusal.
    """
    rc,out=capture(as_owner(['git','-C',str(root),'worktree','list','--porcelain']))
    if rc: return None
    return [pathlib.Path(line[9:]) for line in out.splitlines() if line.startswith('worktree ')]

# One fixed destination. The gateway accepts JSON on stdin, never a command.
EDGE_SSH = ['/usr/bin/ssh', '-F', '/etc/ce-edge/client.conf', '-T', '-oBatchMode=yes',
            '-oStrictHostKeyChecking=yes', '-oIdentitiesOnly=yes', '-oIdentityAgent=none',
            '-oForwardAgent=no', '-oForwardX11=no', '-oClearAllForwardings=yes',
            '-oControlMaster=no', '-oControlPath=none', '-oConnectTimeout=10', 'gateway']
EDGE_API = 'ce-edge/v1'
EDGE_LIMIT = 1024 * 1024


def edge_ssh_unavailable_for_root(command: str) -> str | None:
    """Under sudo/root, local EDGE_SSH cannot use the owner's ~/.ssh (and sandboxes must not widen it)."""
    if os.geteuid() != 0:
        return None
    return f"cannot check the gateway under sudo (root does not read the owner's ~/.ssh); run `{command}` without sudo"


def edge_request(op, params, *, check=False):
    data = json.dumps(dict(api_version=EDGE_API, op=op, params=params, check=check),
                      allow_nan=False, separators=(',', ':')).encode()
    if len(data) > 32768 or type(check) is not bool:
        raise ValueError('Invalid gateway request.')
    return data


def edge_reply(data):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('Duplicate gateway field.')
        return obj

    def invalid(_):
        raise ValueError('Invalid gateway number.')

    if len(data) > EDGE_LIMIT:
        raise ValueError('Oversized gateway reply.')
    try:
        reply = json.loads(data.decode('utf8'), object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError):
        raise ValueError('Unreadable gateway reply. Reconcile before retrying.') from None
    if (isinstance(reply, dict) and reply.get('api_version') == EDGE_API and reply.get('ok') is False
            and 'result' not in reply and reply.get('error') == 'route list missing'):
        raise ValueError('Gateway refused the request (route list missing).')
    if (not isinstance(reply, dict) or reply.get('api_version') != EDGE_API or reply.get('ok') is not True
            or 'error' in reply or not isinstance(reply.get('result'), dict)):
        raise ValueError('Gateway refused or returned an unexpected reply. Check grants and route state.')
    return reply['result']


def gateway_configured() -> bool:
    """Whether deployment settings name an enabled gateway host."""
    return bool(_DEPLOY['gateway']['enabled'] and EDGE_HOST)


def edge_call(op, params, *, check=False, argv=None, env=None, timeout=120):
    """One bounded exchange. A transport error cannot establish whether a change happened."""
    if not gateway_configured():
        raise ValueError('No gateway is configured on this server.')
    import selectors
    data = edge_request(op, params, check=check)
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as request, selectors.DefaultSelector() as readable:
        request.write(data)
        request.seek(0)
        with subprocess.Popen(EDGE_SSH if argv is None else argv, stdin=request, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env) as proc:
            try:
                readable.register(proc.stdout, selectors.EVENT_READ)
                out = bytearray()
                while readable.select(max(0, deadline - time.monotonic())):
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        if proc.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                            return edge_reply(out)
                        break
                    out.extend(chunk)
                    if len(out) > EDGE_LIMIT or time.monotonic() >= deadline:
                        break
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
    raise ValueError('Gateway outcome unknown. Read back routes before retrying.')


import sqlite3
def edge_summary(call):
    """Keep null observations distinct from both pass and failure."""
    result = call('edge.health', {})
    malformed = ValueError('Invalid gateway health summary.')
    def read(obj, key, typ):
        if not isinstance(obj, dict) or key not in obj or (obj[key] is not None and type(obj[key]) is not typ):
            raise malformed
        return obj[key]

    def status(value):
        return None if value is None else int(not value)

    def timer(key):
        value = read(result, key, dict)
        if value is None:
            return None
        read(value, 'last_success', int)
        return status(read(value, 'active', bool))

    version = read(result, 'version', str)
    if version is not None and not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise malformed
    certificates = read(result, 'certificates', list)
    for row in certificates or []:
        if not read(row, 'hostname', str):
            raise malformed
        read(row, 'expires_at', int)
    end = read(result, 'wildcard_expires_at', int)
    pending = read(result, 'kernel_restart_pending', bool)
    checks = {'reachable': 0, 'nginx': status(read(result, 'nginx_config_valid', bool)),
              'nginx-active': status(read(result, 'nginx_running', bool)),
              'tls-renewal': timer('renewal'), 'expiry': timer('expiry'),
              'firewall': status(read(result, 'firewall_loaded', bool)),
              'wildcard-valid-14-days': None if end is None else status(end > time.time() + 14 * 86400),
              'kernel': None if pending is None else int(pending)}
    return dict(version=version, checks=checks)


def _default_run_git(cwd: pathlib.Path, args: tuple[str, ...]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ['git', '-C', str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 128, '', str(exc)


def _parse_utc_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith('Z'):
            parsed = dt.datetime.fromisoformat(text[:-1] + '+00:00')
        else:
            parsed = dt.datetime.fromisoformat(text.replace(' ', 'T', 1))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
        ts = parsed.timestamp()
        return ts if ts > 0 else None
    except (ValueError, OverflowError):
        return None


def _open_orca_db_ro(db_path: pathlib.Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise OSError(f'Orca orchestration database not found: {db_path}')
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA trusted_schema = OFF')
    conn.execute('PRAGMA query_only = ON')
    return conn


def gateway_health_path(value):
    if (not isinstance(value, str) or not re.fullmatch(r'/[A-Za-z0-9/_.-]{0,255}', value)
            or '..' in value or pathlib.Path('/' + value.lstrip('/')) == pathlib.Path('/.well-known/gateway-configuration')):
        raise ValueError('Unsupported gateway health path.')
    return value


def edge_route(row):
    import ipaddress
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if not isinstance(row, dict):
        raise ValueError('Invalid gateway route.')
    host, owner, kind = row.get('hostname'), row.get('owner'), row.get('kind')
    target, health, expiry = row.get('target'), row.get('health_path'), row.get('expires_at')
    certificate = row.get('certificate')
    def valid_name(value):
        return isinstance(value, str) and len(value) <= 253 and re.fullmatch(rf'(?:{label}\.)+(?=[a-z]){label}', value)
    gateway_health_path(health)
    if (not valid_name(host) or not valid_name(certificate)
            or not isinstance(owner, str) or not re.fullmatch(label, owner)
            or row.get('id') != host or (kind != 'preview' and certificate != host)
            or not isinstance(row.get('dns'), dict) or row['dns'].get('mode') != 'external'
            or kind not in ('site', 'private', 'preview') or not isinstance(target, str)
            or row.get('visibility') != ('tailscale' if kind == 'private' else 'public')
            or 'expires_at' not in row or (kind != 'preview' and expiry is not None)):
        raise ValueError('Invalid gateway route.')
    if kind == 'private':
        if len(target) >= 108 or not re.fullmatch(r'/run/(?:[\w-]+/)+[\w-]+\.sock', target, re.ASCII):
            raise ValueError('Invalid private target.')
    else:
        address, _, port = target.partition(':')
        ipaddress.IPv4Address(address)
        if not re.fullmatch('[1-9][0-9]{0,4}', port) or int(port) > 65535:
            raise ValueError('Invalid route port.')
        if kind == 'preview' and (not 20000 <= int(port) <= 20999 or type(expiry) is not int or expiry <= 0):
            raise ValueError('Invalid preview.')
    return {key: row[key] for key in ('id', 'hostname', 'target', 'owner', 'health_path', 'kind',
                                      'visibility', 'expires_at', 'certificate')}


def edge_route_bytes(row) -> bytes:
    """Canonical compact JSON encoding of a gateway route object (matches ce-edge digest input)."""
    return json.dumps(row, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8') + b'\n'


def edge_route_digest(row) -> str:
    """Lowercase SHA-256 hex digest matching the gateway's X-Gateway-Route header."""
    import hashlib
    return hashlib.sha256(edge_route_bytes(row)).hexdigest()


def _edge_routes_validated(call):
    listing = call('route.list', {})
    if not isinstance(listing, dict):
        raise ValueError('Incomplete route listing.')
    routes, verified = listing.get('routes'), listing.get('last_verified')
    if not isinstance(routes, list) or not isinstance(verified, dict):
        raise ValueError('Incomplete route listing.')
    by_host = {}
    for raw in routes:
        checked = edge_route(raw)
        host = checked['hostname']
        if host in by_host:
            raise ValueError('Inconsistent route listing.')
        by_host[host] = (checked, raw)
    if (by_host.keys() != verified.keys()
            or any(v is not None and (type(v) is not int or v <= 0) for v in verified.values())):
        raise ValueError('Inconsistent route listing.')
    return by_host


def edge_raw_routes(call):
    return {host: raw for host, (_, raw) in _edge_routes_validated(call).items()}


def edge_routes(call):
    return {host: checked for host, (checked, _) in _edge_routes_validated(call).items()}


_PREVIEW_PLAN_KEYS = ('id', 'hostname', 'owner', 'kind', 'visibility', 'target', 'health_path', 'certificate')


def changed_route(result, host, planned=None):
    if (not isinstance(result, dict) or not isinstance(host, str) or not host
            or result.get('changed') != host or result.get('tested') != ['nginx', 'gateway']
            or result.get('undo') != 'route.undo' or 'after' not in result):
        raise ValueError('Route change unconfirmed. Check routes before retrying.')
    raw_after = result['after']
    if planned is None:
        if raw_after is not None:
            raise ValueError('Route change unconfirmed. Check routes before retrying.')
        return None
    if not isinstance(planned, dict):
        raise ValueError('Route change unconfirmed. Check routes before retrying.')
    try:
        after = edge_route(raw_after)
        edge_route_bytes(raw_after)
    except (ValueError, TypeError):
        raise ValueError('Route change unconfirmed. Check routes before retrying.') from None
    if (after['kind'] != 'preview' or after['hostname'] != host
            or any(after[k] != planned.get(k) for k in _PREVIEW_PLAN_KEYS)):
        raise ValueError('Route change unconfirmed. Check routes before retrying.')
    import copy
    return copy.deepcopy(raw_after)


def ensure_edge_preview_lock(path: str | os.PathLike | None = None) -> pathlib.Path:
    """Ensure the shared root-owned 0644 gateway preview writer lock exists."""
    target = EDGE_PREVIEW_LOCK if path is None else pathlib.Path(path)
    fd = os.open(target, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o644)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in _EDGE_PREVIEW_LOCK_UIDS:
            raise ValueError(f'Gateway route lock {target} has unsafe type or owner.')
        if stat.S_IMODE(info.st_mode) != 0o644:
            os.fchmod(fd, 0o644)
    finally:
        os.close(fd)
    return target


@contextlib.contextmanager
def edge_preview_lock(timeout: float = 30, *, path: str | os.PathLike | None = None):
    """Serialize gateway preview mutations across publish and close_preview (owner and govx)."""
    target = EDGE_PREVIEW_LOCK if path is None else pathlib.Path(path)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        raise ValueError(
            f'Gateway route lock {target} is unavailable ({error}); refusing concurrent route change.'
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_uid not in _EDGE_PREVIEW_LOCK_UIDS:
            raise ValueError(f'Gateway route lock {target} has unsafe type, permissions or owner.')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(
                        f'Another gateway preview operation holds {target}; wait for it, do not run concurrently.'
                    ) from None
                time.sleep(.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def close_preview(call, host, *, dispatch=None):
    if not isinstance(host, str) or not host or host in VIEWER_NAMES:
        raise ValueError(f'Invalid name: {host!r}')
    with edge_preview_lock():
        current = edge_routes(call).get(host)
        if current is None:
            return False
        if current['kind'] != 'preview':
            raise ValueError('Gateway did not confirm the selected preview.')
        params = {'hostname': host}
        # Only the grant owner can obtain a successful close plan for this exact preview.
        plan = call('route.preview.close', params, check=True)
        if (plan.get('operation') != 'route.preview.close'
                or plan.get('undo') != 'route.undo' or plan.get('after', False) is not None
                or edge_route(plan.get('before')) != current):
            raise ValueError('Gateway did not confirm the selected preview.')
        if dispatch:
            dispatch('edge:preview-remove')
        changed_route(call('route.preview.close', params), host)
        if host in edge_routes(call):
            raise ValueError('Preview removal not confirmed.')
        return True


def list_agent_units() -> tuple[int, str, list[str]]:
    """(rc, raw output, unit names) for every CE worker and admin agent unit."""
    rc,out=capture(['systemctl','list-units','--all','--no-legend','--plain','om-agent-*.service','om-admin-*.service'])
    units=[line.split()[0] for line in out.splitlines() if line.strip() and line.split()[0].endswith('.service')] if rc==0 else []
    return rc,out,units

# ---------- the Orca CLI's orchestration records (#358) ----------
#: Orca 1.4.251 (stablyai/orca#36498) prints a concise view of every `orchestration` answer, without
#: the record CE checks (`run.coordinator_handle`, message `from_handle`, the `_meta.runtimeId`
#: envelope ...). `--full` prints that record. Orca 1.4.230 and older print it by default and refuse
#: `--full` (except on `inbox`) while parsing arguments, before any runtime is contacted.
ORCA_FULL_FLAG = '--full'


def orca_argv(binary: str, words, *, full: bool = True) -> list[str]:
    """`binary WORDS [--full] --json`: an orchestration command asks for the full record."""
    words = [str(word) for word in words]
    return [binary, *words, *([ORCA_FULL_FLAG] if full and words[:1] == ['orchestration'] else []), '--json']


def orca_full_refused(words, rc, out) -> bool:
    """True only for an older Orca's exact parse-time refusal of `--full` on this orchestration command.

    That refusal happens before Orca contacts its runtime, so running the command once more without
    `--full` repeats nothing. Any other answer, including any other refusal, is returned as it is."""
    if type(rc) is not int or rc == 0 or not isinstance(out, (bytes, str)) or len(out) > 65536:
        return False
    try:
        value = json.loads(out.decode(errors='strict') if isinstance(out, bytes) else out)
    except (ValueError, RecursionError):
        return False
    return orca_full_refusal(words, value)


def orca_full_refusal(words, value) -> bool:
    """orca_full_refused for an answer already parsed from JSON (its exit status is not known here)."""
    words = [str(word) for word in words]
    if words[:1] != ['orchestration'] or len(words) < 2 or not words[1] or words[1].startswith('-'):
        return False
    error = value.get('error') if isinstance(value, dict) else None
    return (isinstance(error, dict) and value.get('ok') is False and error.get('code') == 'invalid_argument'
            and error.get('message') == 'Unknown flag ' + ORCA_FULL_FLAG + ' for command: orchestration ' + words[1])


#: An Orca runtime id and an answer's request id, as CE accepts them in a success envelope.
ORCA_RUNTIME_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,119}')
ORCA_REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


def orca_envelope_problem(value) -> str | None:
    """None when a successful orchestration answer carries its envelope: a request `id` and the
    answering runtime's `_meta.runtimeId`. Orca 1.4.230 and 1.4.251 always print both in the full
    record (runtime-rpc-envelope.ts requires them); without them nothing proves which runtime
    answered, so the answer is contract-unknown, never a verified binding or inventory (#358)."""
    if not isinstance(value, dict) or value.get('ok') is not True or not isinstance(value.get('result'), dict):
        return 'Orca did not answer with a successful record'
    meta = value.get('_meta')
    runtime = meta.get('runtimeId') if isinstance(meta, dict) else None
    if not isinstance(runtime, str) or not ORCA_RUNTIME_ID.fullmatch(runtime):
        return 'Orca\'s answer names no valid runtime'
    if not isinstance(value.get('id'), str) or not ORCA_REQUEST_ID.fullmatch(value['id']):
        return 'Orca\'s answer carries no valid request id'
    return None


def orca_run_page_problem(result, limit=None) -> str | None:
    """None for one complete `orchestration run-list --full` page: a `runs` list (at most `limit`), the
    `nextCursor` key (null at the end, else a continuation), no truncation, and on every row an `id` and the
    `coordinator_handle` and `legacy` keys. An explicit null coordinator is a known unbound Run; a missing key
    is unknown, never "no coordinator" (#358: the concise view drops both)."""
    if not isinstance(result, dict) or result.get('truncated') not in (None, False):
        return 'Orca returned a partial Run inventory'
    rows = result.get('runs')
    if not isinstance(rows, list) or (limit is not None and len(rows) > limit):
        return 'Orca returned a malformed Run inventory'
    if 'nextCursor' not in result or not (result['nextCursor'] is None
                                          or isinstance(result['nextCursor'], str) and result['nextCursor']):
        return 'Orca\'s Run inventory does not say whether it is complete'
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']
                or 'coordinator_handle' not in row or 'legacy' not in row
                or not (row['coordinator_handle'] is None
                        or isinstance(row['coordinator_handle'], str) and row['coordinator_handle'])
                or type(row['legacy']) not in (int, bool)):
            return 'Orca returned a Run without its coordinator record'
    return None


def orca_worker_page_problem(result, seen=0) -> str | None:
    """None for one complete `orchestration worker-list --full` page after `seen` earlier rows: `page` holds
    `limit`, `total`, `hasMore` and `nextCursor`; more pages exactly when there is a cursor; a full page when
    there are more; no partial host errors; and the rows never exceed the total, reaching it on the last page."""
    page = result.get('page') if isinstance(result, dict) else None
    workers = result.get('workers') if isinstance(result, dict) else None
    if not isinstance(page, dict) or not isinstance(workers, list) or any(not isinstance(w, dict) for w in workers):
        return 'Orca returned a malformed worker inventory'
    limit, total, more, cursor = page.get('limit'), page.get('total'), page.get('hasMore'), page.get('nextCursor')
    if (type(limit) is not int or limit < 1 or type(total) is not int or total < 0 or type(more) is not bool
            or 'nextCursor' not in page or not (cursor is None or isinstance(cursor, str) and cursor)
            or more != isinstance(cursor, str)):
        return 'Orca\'s worker inventory does not say whether it is complete'
    count = seen + len(workers)
    if (result.get('partialHostErrors') or result.get('truncated') or len(workers) > limit
            or more and len(workers) != limit or count > total or not more and count != total):
        return 'Orca returned a partial worker inventory'
    return None


def orca_run(run, binary: str, words):
    """run(argv) -> (rc, out, err, ...) for orca_argv(binary, WORDS), once more without `--full` only when
    an older Orca refused that flag exactly (orca_full_refused).

    That re-run is safe for write commands too (send, run-use, run-create, dispatch) only because Orca 1.4.230
    validates flags before it dispatches anything: the refused attempt never reached the runtime. Any other
    error, refusal, timeout or exception is returned or raised as it is and never re-run. The re-run's answer
    is Orca 1.4.230's default output, the same record `--full` prints, and goes through the caller's same
    strict parse."""
    words = [str(word) for word in words]
    full, legacy = orca_argv(binary, words), orca_argv(binary, words, full=False)
    result = run(full)
    if (full != legacy and isinstance(result, tuple) and len(result) >= 2
            and orca_full_refused(words, result[0], result[1])):
        return run(legacy)
    return result


def as_owner(cmd: list[str]) -> list[str]:
    """Wrap a command so it runs as j3w1 when the caller is root; unchanged otherwise.

    Anything that authenticates to GitHub, or reads a tool installed under the owner's
    home, belongs to j3w1's environment: the git credential helper is configured in
    j3w1's gitconfig and gh keeps its token under the owner's XDG config. Run as root,
    git finds neither and falls back to prompting for a password GitHub no longer
    accepts for HTTPS, and ~/.local/bin is absent from root's PATH.

    The child is no more than a coding worker (#62 F-1). Workers can write the owner's
    ~/.config/git and every checkout's .git/config, so a command run here may execute a
    planted hook, fsmonitor or filter. Two things keep that code from reaching sudo:
    - NoNewPrivileges: sudo and every other setuid path refuse;
    - private PID/proc and mount namespaces hiding /run/user, /run/dbus and ~/.ssh, as workers have them
      hidden (om_policy.invariant_props). The owner's systemd user manager lives under
      /run/user and starts processes without NoNewPrivileges: reachable, it would hand a
      planted hook a sudo-capable process (#62 review B-1).
    A folder that exists and cannot be hidden refuses the command. The child also never holds
    the owner's terminal (#62 review m-3): its stdin is /dev/null, and when the caller's
    output is a terminal it reaches it through root's own cat. A private devpts instance and
    masked host tty devices prevent reopening its slave by name, and it runs in a session of its
    own, with no controlling terminal to open as /dev/tty. So planted code that outlives
    the command cannot read what the owner types next (a bot token at a hidden prompt). The
    environment is runuser's: USER, LOGNAME and HOME are the owner's, everything else is
    inherited.
    """
    if os.geteuid()!=0: return cmd
    # A uid change does not clear an inherited capability set (nspawn supplies one).
    # Drop it explicitly so neither this command nor its exec/fork children borrow root's caps.
    drop=['/usr/bin/setpriv','--no-new-privs','--reuid='+OWNER,'--regid='+OWNER,'--init-groups',
          '--inh-caps=-all','--ambient-caps=-all','--',
          '/usr/bin/env','HOME='+str(HOME),'USER='+OWNER,'LOGNAME='+OWNER,
          'XDG_CONFIG_HOME='+str(HOME/'.config'),'XDG_CACHE_HOME='+str(HOME/'.cache'),
          'XDG_DATA_HOME='+str(HOME/'.local/share'),'XDG_STATE_HOME='+str(HOME/'.local/state'),
          'PATH='+env_values()['PATH'],*cmd]
    # A mount mask alone is bypassable through a same-uid outside process's /proc/PID/root
    # or fd. The child sees only its own PID namespace, with a freshly mounted procfs.
    return ['/usr/bin/unshare','--mount','--pid','--fork','--mount-proc','--kill-child',
            '--propagation','private','--','/usr/bin/bash','-c',HIDE_SCRIPT,'om-as-owner',
            str(HOME/'.ssh'),*drop]


#: as_owner's mount namespace: an empty, read-only-in-effect tmpfs over each folder a worker never sees.
HIDE_SCRIPT=('set -e; for d in /run/user /run/dbus "$1"; do if [ -d "$d" ]; then '
             '/usr/bin/mount -t tmpfs -o mode=0755,size=64k,nosuid,nodev,noexec om-hidden "$d"; fi; done; shift; '
             # Existing PTY slaves disappear. Physical/controlling tty names expose no input either.
             '/usr/bin/mount -t devpts -o newinstance,ptmxmode=0666,mode=0600,nosuid,noexec om-pts /dev/pts; '
             'for d in /dev/tty* /dev/console; do if [ -c "$d" ]; then '
             '/usr/bin/mount --bind /dev/null "$d"; fi; done; '
             # The owner-side command gets no terminal: a session of its own (no /dev/tty), stdin /dev/null, and
             # output a terminal would show passes through root's cat, never as a terminal fd.
             'if [ -t 1 ] || [ -t 2 ]; then set -o pipefail; /usr/bin/setsid -w "$@" </dev/null 2>&1 | /usr/bin/cat; '
             'else exec /usr/bin/setsid -w "$@" </dev/null; fi')


def user_dir(path: pathlib.Path):
    if path.is_symlink(): raise ValueError('Refusing directory symlink: '+str(path))
    path.mkdir(parents=True,exist_ok=True)
    os.chown(path,*uidgid()); os.chmod(path,0o700)

def checked_keys(obj: dict, required: set, optional: set=set()):
    if not isinstance(obj,dict): raise ValueError('Expected a mapping/object.')
    if set(obj)-required-optional: raise ValueError('Unknown keys: '+', '.join(sorted(set(obj)-required-optional)))
    if required-set(obj): raise ValueError('Missing keys: '+', '.join(sorted(required-set(obj))))

def name(s: Any, regex=SLUG) -> str:
    if not isinstance(s,str) or not regex.fullmatch(s) or s in ('.','..'):
        raise ValueError(f'Invalid name: {s!r}')
    return s

def preview_hostname(h: Any) -> str:
    """A preview's hostname: one label under the configured preview domain, never the private viewer's own name (PES #147)."""
    if h in VIEWER_NAMES or (isinstance(h, str) and HOST.fullmatch(h) and h.partition('.')[0] in RETIRED_VIEWER_LABELS):
        raise ValueError(h+' is reserved for the private OM Browser viewer, which only the owner\'s tailnet reaches; '
                         'no preview may claim it. Choose another hostname.')
    if not isinstance(h, str) or len(h) > 253:
        raise ValueError(f'Invalid name: {h!r}')
    return name(h,HOST)

def iso_now(): return dt.datetime.now(dt.timezone.utc)

def local_time(value) -> str:
    """Render an absolute time for people; keep ISO/offset values in stored records.

    Naive legacy values are already local wall time. Unreadable values are shown rather
    than silently interpreted as a different instant.
    """
    if value is None or value == '': return 'unknown'
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            moment = dt.datetime.fromtimestamp(value)
        elif isinstance(value, dt.datetime):
            moment = value
        else:
            moment = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if moment.tzinfo is not None:
            moment = moment.astimezone()
        return moment.strftime('%Y/%m/%d %H:%M:%S')
    except (ValueError, OverflowError, OSError, TypeError, AttributeError):
        return str(value)

def take_apply(argv) -> tuple[list, bool]:
    """(argv without it, True) when a command line ends with the word apply.

    The public omctl layer finds the gate wherever it was typed and hands a module
    that plans for itself one canonical trailing `apply`; the module removes it before
    its parser runs, so no optional positional can mistake it for a value."""
    import sys
    argv = sys.argv[1:] if argv is None else list(argv)
    return (argv[:-1], True) if argv and argv[-1] == 'apply' else (argv, False)
def utc_parse(s):
    x=dt.datetime.fromisoformat(s.replace('Z','+00:00'))
    if x.tzinfo is None: raise ValueError('Timestamp needs a timezone.')
    return x.astimezone(dt.timezone.utc)

def validate_manifest(raw: dict, root: pathlib.Path, known: list[str]) -> dict:
    checked_keys(raw,{'schema_version','project','deployment'})
    if type(raw['schema_version']) is not int or raw['schema_version']!=1: raise ValueError('schema_version must be 1.')
    project=name(raw['project'],REPO)
    if project not in known: raise ValueError('Project is not registered. Owner: sudo omctl projects add NAME apply')
    root=root.resolve()
    canonical=(HOME/'dev'/project).resolve()
    wt=(HOME/'worktrees'/project).resolve()
    if canonical.parent!=(HOME/'dev').resolve() or wt.parent!=(HOME/'worktrees').resolve():
        raise ValueError('Registered repository/worktree root must not escape through a symlink.')
    if root!=canonical and not (root.parent==wt):
        raise ValueError('Manifest must be in the canonical checkout or a direct per-project worktree.')
    d=raw['deployment']; checked_keys(d,{'id','type','target','hostname','port','ttl_minutes','health_path','command','working_directory','access'},{'writable_paths'})
    ident=name(d['id'])
    if d['type'] not in ('ephemeral','canary'): raise ValueError(f'Only ephemeral/canary previews run on {DEV_HOST}. There is no production host.')
    if d['target']!=DEV_HOST: raise ValueError(f'Previews target {DEV_HOST} only. There is no production host.')
    preview_hostname(d['hostname'])
    if type(d['port']) is not int or not PREVIEW_PORTS[0]<=d['port']<=PREVIEW_PORTS[1]: raise ValueError('port must be 20000..20999.')
    if type(d['ttl_minutes']) is not int or not 60<=d['ttl_minutes']<=PREVIEW_MAX_TTL or d['ttl_minutes']%60: raise ValueError('TTL must be a whole number of hours (60..10080 minutes).')
    if d['access']!='public': raise ValueError('Development previews must use access: public.')
    gateway_health_path(d['health_path'])
    command=d['command']
    if not isinstance(command,list) or not command or len(command)>64 or any(not isinstance(x,str) or '\x00' in x or '\n' in x or len(x)>2048 for x in command):
        raise ValueError('command must be a nonempty argv array (no shell interpolation).')
    # Do not use arbitrary absolute working directories or escape through a symlink.
    rel=d['working_directory']
    if not isinstance(rel,str) or pathlib.Path(rel).is_absolute(): raise ValueError('working_directory must be relative to the checkout.')
    cwd=(root/rel).resolve()
    if not cwd.is_relative_to(root): raise ValueError('working_directory escapes checkout.')
    if not cwd.is_dir(): raise ValueError('working_directory does not exist.')
    writable=d.get('writable_paths',[])
    if not isinstance(writable,list) or len(writable)>16: raise ValueError('writable_paths must be a list of up to 16 project-relative directories.')
    for rel in writable:
        if not isinstance(rel,str) or not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*',rel) or '..' in pathlib.Path(rel).parts:
            raise ValueError('Unsafe preview writable path.')
        wp=(root/rel).resolve()
        if not wp.is_dir() or not wp.is_relative_to(root) or wp==root or '.git' in pathlib.Path(rel).parts:
            raise ValueError('Preview writes must stay in explicit existing subdirectories, not .git or checkout root.')
    expiry=iso_now()+dt.timedelta(minutes=d['ttl_minutes'])
    return dict(d,project=project,root=str(root),cwd=str(cwd),expires_at=expiry.isoformat(),schema_version=1)

def records(folder: pathlib.Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(folder.glob('*.json'))]

# Claude Code's temporary base on dev (its user setting CLAUDE_CODE_TMPDIR): on disk, because /tmp is memory (#1281).
CLAUDE_TMP_BASE=HOME/'.cache/om/claude'
SCRATCH_ROUND = pathlib.Path('/var/lib/om/scratch-round.json')     # the last hourly clean-up round, for Watch (#1281)
TASK_CLEANUP_ROUND = pathlib.Path('/var/lib/om/task-cleanup-round.json')  # last hourly finished-job cleanup round (#438)


def env_values() -> dict[str,str]:
    h=str(HOME)
    return dict(HOME=h,USER=OWNER,LOGNAME=OWNER,
      # Only directories sandboxed workers cannot write: ~/.local/share/pnpm stays a writable
      # cache and is no longer searched (nothing CE installs lives there).
      PATH=f'{h}/.local/bin:{h}/.npm-global/bin:/usr/local/bin:/usr/bin',
      XDG_CONFIG_HOME=f'{h}/.config',XDG_CACHE_HOME=f'{h}/.cache',XDG_DATA_HOME=f'{h}/.local/share',XDG_STATE_HOME=f'{h}/.local/state',
      CODEX_HOME=f'{h}/.local/state/codex',CLAUDE_CONFIG_DIR=f'{h}/.local/state/claude',
      npm_config_cache=f'{h}/.cache/npm',PIP_CACHE_DIR=f'{h}/.cache/pip',
      UV_CACHE_DIR=f'{h}/.cache/uv',COMPOSER_CACHE_DIR=f'{h}/.cache/composer',
      PLAYWRIGHT_BROWSERS_PATH=f'{h}/.cache/ms-playwright',
      PNPM_HOME=f'{h}/.local/share/pnpm',GIT_CONFIG_GLOBAL=f'{h}/.gitconfig',HISTFILE=f'{h}/.local/state/om/bash_history',DISABLE_AUTOUPDATER='1',JUNIE_SKIP_UPDATE_CHECK='1',
      # agy's documented off switch: its self-updater rewrote versions/<pin>/agy in place.
      AGY_CLI_DISABLE_AUTO_UPDATE='true',EDITOR='/usr/bin/vim',VISUAL='/usr/bin/vim',SUDO_EDITOR='/usr/bin/vim')


def sandbox_paths(c: dict, project: str|None=None) -> list[str]:
    from om_policy import agent_paths
    return agent_paths(c, HOME, project)

def sandbox_props(c: dict, project: str|None=None) -> list[str]:
    from om_policy import invariant_props
    return invariant_props(HOME)+['ReadWritePaths='+' '.join(sandbox_paths(c,project))]


# ---------- shared low-level & preservation helpers ----------

def sd_notify(text: str) -> bool:
    """sd_notify(3) without libsystemd; nothing happens outside a Type=notify unit."""
    address = os.environ.get('NOTIFY_SOCKET')
    if not address:
        return False
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as s:
        s.connect(address)
        s.sendall(text.encode())
    return True


def fsync_directory(path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_regular_file(
    dir_fd: int,
    filename: str,
    max_bytes: int,
    *,
    not_regular_error: str = 'not_regular',
) -> tuple[bytes | None, str | None]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, 'symlink'
        if exc.errno in (errno.EISDIR, errno.ENXIO, errno.ENODEV):
            return None, not_regular_error
        return None, 'unreadable'
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, not_regular_error
        if info.st_size > max_bytes:
            return None, 'oversized'
        chunks = bytearray()
        while len(chunks) <= max_bytes:
            piece = os.read(fd, max_bytes + 1 - len(chunks))
            if not piece:
                break
            chunks.extend(piece)
        if len(chunks) > max_bytes:
            return None, 'oversized'
        return bytes(chunks), None
    except OSError:
        return None, 'unreadable'
    finally:
        os.close(fd)


def parse_mail_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)) and value > 0:
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith('Z'):
            raw = raw[:-1] + '+00:00'
        try:
            return dt.datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return None
    return None


STALLED_MAIL_MINUTES = 15


def unread_mail_age(messages, now, threshold=STALLED_MAIL_MINUTES):
    """Oldest age in whole minutes and whether the creation deadline has passed."""
    dates = (parse_mail_timestamp(m.get('created_at') or m.get('createdAt') or m.get('at'))
             for m in messages if isinstance(m, dict))
    oldest = min((t for t in dates if t is not None), default=None)
    if oldest is None:
        return None, False
    age = max(0, now - oldest)
    return int(age // 60), age >= threshold * 60


def preserve_destroy_transport(folder: pathlib.Path) -> bool:
    gone = False
    for entry in ('transport.key', 'transport.json'):
        with contextlib.suppress(FileNotFoundError):
            (folder / entry).unlink()
            gone = True
    return gone


def preserve_root_dir(path: pathlib.Path, *, refused_cls) -> pathlib.Path:
    """A folder that is root's alone (0700), created when missing; a link or anyone else's is refused."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise refused_cls(str(path) + ' is not a folder owned by this account; nothing was changed.')
    os.chmod(path, 0o700)
    return path


def preserve_open_import(path, *, refused_cls) -> int:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        raise refused_cls(str(path) + ' cannot be read (' + (e.strerror or type(e).__name__) + '; a link is never '
                          'followed). Nothing was restored.') from None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or not st.st_size:
        os.close(fd)
        raise refused_cls(str(path) + ' is not a file a backup re-encrypted on your workstation could be. Nothing was restored.')
    return fd


def preserve_tool_env() -> dict[str, str]:
    """The environment of age and zstd: built from nothing, never inherited."""
    return {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}


def preserve_om_version():
    import om_kit
    return om_kit.installed_release().get('version')


def preserve_state_settings(*, refused_cls) -> dict:
    import om_hermes_paths as hp
    try:
        settings = hp.read_settings()
    except (OSError, ValueError) as e:
        raise refused_cls(str(hp.SETTINGS) + ' cannot be read (' + type(e).__name__ + '); nothing was changed.') from None

    if not settings.get('state_repo'):
        raise refused_cls('Set state_repo in ' + str(hp.SETTINGS) + ' to your private GitHub repository '
                          '(' + GITHUB_USER + '/REPO) before backup or restore. Nothing was changed.')
    return settings


def preserve_room_line(room, format_size, *, label: str = 'backups') -> str:
    return ('  LFS storage        ' + format_size(room['total']) + ' used of lfs_cap_bytes '
            + (format_size(room['cap']) if room['cap'] is not None else 'not set') + '; ' + format_size(room['reserve'])
            + ' kept for OM Hermes (' + ('twice its ' + format_size(room['hermes']) + ' payload' if room['hermes'] else
                                             'it has published nothing yet') + ')'
            + ('; ' + format_size(max(0, room['allowed'] - room['total'])) + ' left for ' + label
               if room['allowed'] is not None else ''))


def preserve_headroom(room: dict, last_bytes: int | None) -> int | None:
    """Whole backups that fit after the reserve and all lanes' existing LFS usage."""
    if room.get('allowed') is None or type(last_bytes) is not int or last_bytes <= 0:
        return None
    return max(0, room['allowed'] - room['total']) // last_bytes


def preserve_headroom_text(room: dict, last_bytes: int | None, format_size, *,
                           label: str = 'backups', singular: str = 'backup') -> str:
    if room.get('allowed') is None:
        return 'unknown (lfs_cap_bytes is not set)'
    fits = preserve_headroom(room, last_bytes)
    if fits is None:
        return f'unknown (no prior {singular} size yet)'
    size = format_size(last_bytes)
    if fits == 0:
        return f'no more {label} of the last size ({size}) fit'
    if fits == 1:
        return f'1 more {singular} of the last size ({size}) fits'
    return f'about {fits} more {label} of the last size ({size}) fit'


def preserve_read_transport(
    folder: pathlib.Path,
    *,
    read_bytes,
    destroy,
    prepare_cmd: str,
    action_phrase: str,
    ttl: int,
    refused_cls,
    return_identity: bool = False,
    again_phrase: str | None = None,
) -> dict:
    """Read and validate an ephemeral transport key pair, failing closed by destroying it on error."""
    import om_hermes_paths as hp
    retry_phrase = action_phrase if again_phrase is None else again_phrase
    try:
        meta = json.loads(read_bytes(folder / 'transport.json'))
        text = read_bytes(folder / 'transport.key').decode()
    except FileNotFoundError:
        raise refused_cls('No transport key is prepared: run ' + prepare_cmd + ', then ' + action_phrase
                          + ' on your workstation to the recipient it prints.') from None
    except (OSError, ValueError, refused_cls):
        destroy()
        raise refused_cls('The transport key was unreadable and is destroyed; prepare a new one and '
                          + retry_phrase + ' again.') from None
    identity = next((line.strip() for line in text.splitlines() if line.startswith('AGE-SECRET-KEY-')), None)
    created = meta.get('created') if isinstance(meta, dict) else None
    recipient = meta.get('recipient') if isinstance(meta, dict) else None
    if (identity is None or type(created) is not int or not hp.AGE_RECIPIENT.fullmatch(str(recipient))
            or not created - 300 <= time.time() <= created + ttl):
        destroy()
        raise refused_cls('The transport key is expired or malformed and is destroyed; prepare a new one ('
                          + prepare_cmd + ') and ' + retry_phrase + ' again.')
    if return_identity:
        return {'recipient': recipient, 'identity': identity, 'created': created}
    return {'recipient': recipient, 'path': folder / 'transport.key', 'created': created}
