"""The native-port guard (#236): a mocked test never reaches this machine's own native ports.

tests/support installs it on import unless CE_LIVE_TESTS=1, so it holds in every mocked run. From then on, a call
that would reach one of this machine's default native ports raises DefaultNativePortCalled, naming the port and
the test, before any process, socket, bus connection or systemd unit exists:

- launching a host program, through subprocess, os.exec*, os.posix_spawn* or os.system: the privilege and polkit
  tools (sudo, su, runuser, pkexec, pkcheck), systemctl, systemd-run, systemd-creds and the other systemd clients,
  the agent and orchestration CLIs (orca, pod, claude, codex, hermes, ...), the remote and cloud CLIs (gh, ssh,
  tailscale, curl, ...), the browser and desktop programs (chromium, Xvnc, dbus-daemon, gnome-keyring-daemon,
  xdotool, ...), the system tools OS drives or reads (pacman, nginx, nft, mount, findmnt, ss, getent, ...), an
  installed OS program or script (also when an interpreter runs it), or git on a repository of this machine, or
  a git push, fetch, pull or ls-remote to anything but the test's own temporary repositories or loopback servers.
  Wrappers (env, timeout, setpriv, unshare, xargs, find -exec, ...) and shell scripts (-c, positional "$@", eval,
  command substitution) are looked through;
- connecting or sending to a Unix socket under /run (OS's broker, admission, owner-request, relay, browser and
  Hermes sockets, systemd, D-Bus), to one of OS's fixed loopback ports (Orca, the Telegram relay, the viewer,
  previews), or to an address that is not this machine's loopback; a DNS lookup of a host name that is not
  loopback; urllib's urlopen of anything but loopback; and loading a system-bus or keyring library through ctypes.
- Python filesystem mutations under the live Pod state roots. Temporary Pod fixtures may still be used.

OS's own accounts and groups (the kit/templates/*.sysusers ones, and the owner's group) look absent, as they are
on a CI runner: pwd.getpwnam and grp.getgrnam raise KeyError for them, as tests/support already does for the owner.

A program the test wrote in its own temporary folder, or one in this checkout, is a fake and is allowed, and so is
a name the test's own PATH cannot find. A test that needs a real port patches it with an explicit fake. A test that
runs a real program as its own isolated fixture (a private X display, a headless Chromium with a temporary profile)
names it with `fixture(...)` and a reason; live tests (celive.requires_live, CE_LIVE_TESTS=1) are the only other
exemption. kit/lib programs the guard deliberately allows are listed in LOCAL with their reason, and
tests/test_native_guard.py fails when kit/lib starts a program that is in neither list.

Code under test may catch the error, so every hit is also recorded: the test that hit fails in its last cleanup,
and tools/run-tests.py fails the unit whose process recorded one (through CE_TEST_NATIVE_HITS), even when
unittest itself says OK. The guard calls only functions it saved before any test ran (stat, lstat, readlink,
getcwd, access, open, write), so a test that patches os.stat, os.lstat, os.open or os.path never changes what the
guard decides.
"""
import builtins
import contextlib
import ctypes
import errno
import grp
import io
import ipaddress
import itertools
import json
import os
import pathlib
import pwd
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request

import landlock

ROOT = pathlib.Path(__file__).resolve().parents[1]
KIT = str(ROOT / 'kit') + os.sep
TESTS = str(ROOT / 'tests') + os.sep

#: The environment variable tools/run-tests.py sets to the file each unit's hits are appended to.
HITS_ENV = 'CE_TEST_NATIVE_HITS'

#: Host programs a mocked test must never run, by group. A program is matched by its file name.
PROGRAMS = {
    'privilege': ('sudo', 'su', 'runuser', 'pkexec', 'doas', 'pkcheck', 'pkaction', 'chsh', 'chfn', 'newgrp', 'sg'),
    'systemd': ('systemctl', 'systemd-run', 'systemd-creds', 'systemd-detect-virt', 'systemd-ask-password',
                'systemd-escape', 'systemd-notify', 'systemd-tmpfiles', 'systemd-sysusers', 'systemd-cgls',
                'systemd-analyze', 'systemd-inhibit', 'journalctl', 'loginctl', 'busctl', 'machinectl', 'hostnamectl',
                'timedatectl', 'localectl', 'networkctl', 'resolvectl', 'udevadm', 'coredumpctl'),
    'agent': ('orca', 'orca-ide', 'orca-app', 'pod', 'claude', 'codex', 'hermes', 'junie', 'gemini', 'opencode', 'agy'),
    'remote': ('gh', 'ssh', 'scp', 'sftp', 'ssh-keyscan', 'rsync', 'tailscale', 'curl', 'wget', 'lego', 'certbot',
               'vercel', 'neonctl', 'neon', 'doctl', 'infisical'),
    'desktop': ('chromium', 'chromium-browser', 'google-chrome', 'Xvnc', 'Xvfb', 'vncviewer',
                'Xorg', 'Xwayland', 'Xephyr', 'openbox', 'dbus-daemon',
                'dbus-launch', 'dbus-run-session', 'dbus-send', 'dbus-monitor', 'gdbus', 'gnome-keyring-daemon',
                'secret-tool', 'xdotool', 'xclip', 'xsel', 'xwd', 'xset', 'xrandr', 'xprop', 'vncpasswd', 'tesseract', 'adb'),
    'ce': ('omctl',),
    'system': ('pacman', 'pacman-conf', 'paccache', 'paru', 'yay', 'npm', 'pnpm', 'docker', 'podman', 'pasta', 'bwrap',
               'nginx', 'nft', 'iptables', 'ip6tables', 'ip',
               'nmcli', 'mount', 'umount', 'findmnt', 'lsblk', 'blkid', 'mkfs.ext4', 'e2fsck', 'swapon', 'swapoff', 'nsenter', 'ss',
               'netstat', 'lsof', 'getent', 'id', 'useradd', 'usermod', 'userdel', 'groupadd', 'groupmod', 'groupdel',
               'getfacl', 'setfacl',
               'chpasswd', 'passwd', 'reboot', 'shutdown', 'poweroff', 'halt', 'sysctl', 'modprobe', 'visudo', 'sshd',
               'keyctl', 'prlimit', 'cjpeg', 'mariadb', 'mariadbd', 'mariadb-install-db', 'mysql', 'mysqld', 'psql', 'bwrap'),
    # git subcommands with write forms (read-tree and update-index write an index, symbolic-ref writes or deletes refs,
    # worktree add/prune mutate, diff-files --output writes a file). The removed cleanup engine passed them to a local
    # run() helper, which prefixed /usr/bin/git; the scan read the subcommand as a program. LOCAL has no argument
    # restriction, so a subcommand with any write form is never LOCAL: as programs a mocked test must never run them.
    'git-write-capable': ('read-tree', 'update-index', 'symbolic-ref', 'worktree', 'diff-files'),
}
GUARDED = frozenset(name for names in PROGRAMS.values() for name in names)
#: Programs that run the program named in their arguments; the guard looks through them.
WRAPPERS = frozenset(('env', 'nice', 'ionice', 'timeout', 'setpriv', 'unshare', 'stdbuf', 'flock', 'chrt', 'taskset',
                      'nohup', 'setsid', 'xvfb-run', 'time', 'catatonit', 'tini', 'xargs', 'strace', 'ltrace',
                      'chroot', 'watch', 'script', 'command', 'exec', 'builtin'))
SHELLS = frozenset(('sh', 'bash', 'dash', 'zsh', 'ksh', 'mksh', 'busybox'))
#: Interpreters whose script (or -c code) runs whatever it names: an installed OS script is refused.
INTERPRETER = re.compile(r'(python|pypy)[0-9.]*|node|nodejs|perl|ruby|php')
#: Programs kit/lib starts that the guard deliberately allows, with why each touches nothing of this machine
#: beyond the paths and data its caller gives it. tests/test_native_guard.py requires every program kit/lib starts
#: to be guarded, a wrapper, a shell, an interpreter, git, or listed here.
LOCAL = {
    'age': 'encrypts and decrypts the files its caller names',
    'age-keygen': 'writes a new key to the file its caller names',
    'zstd': 'compresses the streams and files its caller names',
    'unsquashfs': 'reads the named local AppImage and streams its app.asar entry in the kit invocation',
    'openssl': 'local crypto on the files and streams its caller names (s_client, a network use, is not run by kit)',
    'ssh-keygen': 'makes or reads the key files its caller names',
    'du': 'measures the folder its caller names',
    'sha256sum': 'hashes the named local files or standard input without network or host state changes',
    'rm': 'removes only the paths its caller names; tests run it inside their own temporary folders, '
          'and retention tests mock it',
    'stat': 'reads metadata of the paths its caller names',
    'head': 'reads the first bytes of the file its caller names',
    'mkdir': 'creates the folder its caller names',
    'install': 'copies the files its caller names',
    'test': 'tests the paths its caller names',
    'true': 'does nothing',
    'false': 'does nothing and exits 1',
    'sleep': 'waits for the interval its caller names; also identifies the fixed IPC donor image entrypoint',
    'vim': 'only its version or presence is read',
    'git': 'checked by git rules: this checkout may be read; any other repository of this machine, and every remote '
           'that is not a temporary repository or loopback server, is refused',
    # Git subcommands with no write form that the removed cleanup engine passed to a local run() helper, which prefixed
    # /usr/bin/git; the scan read the subcommand as a program. The real call is git, checked by git rules.
    'ls-files': 'a read-only git subcommand (lists tracked, unmerged or untracked paths) run through /usr/bin/git',
    'rev-parse': 'a read-only git subcommand (resolves a ref or the git directory) run through /usr/bin/git',
}
#: Unix socket folders that belong to this machine's services.
SOCKET_ROOTS = ('/run', '/var/run')
#: Host runtime folders whose files belong to this machine's live OM projection and refresh trigger.
HOST_FILE_ROOTS = ('/run/ce-admin/om', '/run/ce-admin/om-refresh',
                   '/var/run/ce-admin/om', '/var/run/ce-admin/om-refresh')
#: ctypes libraries that reach the system bus, polkit or a key store (libc and friends stay allowed).
SYSTEM_LIBRARIES = ('libsystemd', 'libdbus-', 'libpolkit', 'libsecret', 'libgnome-keyring', 'libkeyutils', 'libudev',
                    'libnm', 'libpam')

_CE = {'installed': '/usr/local/lib/ce-dev', 'bindir': '/usr/local/bin', 'users': frozenset(), 'groups': frozenset(),
       'checkout_git': ()}
_TCP = {'ports': frozenset(), 'ranges': ()}
_POD_STATE_ROOTS = ()
_WRITE_OPEN = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# Audit event -> (path argument, directory descriptor argument if present).
_POD_MUTATIONS = {
    'os.mkdir': ((0, 2),),
    'os.remove': ((0, 1),),
    'os.rmdir': ((0, 1),),
    'os.rename': ((0, 2), (1, 3)),
    'os.link': ((0, 2), (1, 3)),
    'os.symlink': ((1, 2),),
    'os.truncate': ((0, None),),
    'os.chmod': ((0, 2),),
    'os.chown': ((0, 3),),
    'os.utime': ((0, 3),),
    'os.setxattr': ((0, None),),
    'os.removexattr': ((0, None),),
}
_POD_ENTRY_MUTATIONS = frozenset(('os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.symlink'))

# Saved before any test runs: a test that patches one of these never sees or changes the guard's own calls.
_stat, _lstat, _readlink, _access, _getcwd = os.stat, os.lstat, os.readlink, os.access, os.getcwd
_open, _write, _close, _read_fd = os.open, os.write, os.close, os.read
_isabs, _join, _basename, _dirname = os.path.isabs, os.path.join, os.path.basename, os.path.dirname
_get_exec_path, _environ = os.get_exec_path, os.environ
_dumps = json.dumps


class DefaultNativePortCalled(AssertionError):
    """A mocked test reached a default native port without patching it. Raised before anything was launched or
    connected; the hit is recorded even when the code under test catches this."""

    def __init__(self, port, detail, test):
        self.port, self.detail, self.test = port, detail, test
        super().__init__('DefaultNativePortCalled: ' + port + ' (' + detail + ') in ' + test
                         + ': a mocked test must patch this port with an explicit fake (tests/native_guard.py, #236)')


#: Every hit this process recorded: {'port', 'detail', 'test', 'pid'}.
HITS = []
_lock = threading.Lock()
_state = {'test': None, 'armed': False, 'hits_file': None}
_fixtures = []
_real = {}


def armed() -> bool:
    return _state['armed']


@contextlib.contextmanager
def fixture(*programs, reason):
    """Allow these desktop programs, and only these, as the test's own isolated fixture inside the block: a private
    X display, a headless Chromium with a temporary profile, a clipboard tool on that display. Say why in `reason`;
    review reads every use. Only the 'desktop' group can be named: privilege, systemd, agent, remote and system
    programs, sockets, git and installed OS programs always stay guarded."""
    unknown = sorted(set(programs) - set(PROGRAMS['desktop']))
    if not programs or unknown or not str(reason).strip():
        raise ValueError('fixture() takes desktop program names and a reason; not allowed: ' + ', '.join(unknown))
    _fixtures.append(frozenset(programs))
    try:
        yield
    finally:
        _fixtures.remove(frozenset(programs))


def _allowed():
    return frozenset().union(*_fixtures) if _fixtures else frozenset()


# ---------- paths: is a program or socket this machine's, or a test's own fake? ----------

def _text(word):
    if isinstance(word, (bytes, os.PathLike)):
        return os.fsdecode(word)
    return str(word)


#: The answers already found for the one launch this thread is checking (#1319). A script asks for the same few paths and
#: programs up to 100,000 times. They are forgotten when the check of that launch ends, so the next launch reads all anew.
#: The check itself changes no file, and what it judges starts only after it, so no answer goes stale by its own launch.
_asked = threading.local()


def _once(key, find):
    """find(), or its answer to the same `key` earlier in the check of this one launch."""
    answers = getattr(_asked, 'answers', None)
    if answers is None:
        return find()
    if key not in answers:
        answers[key] = find()
    return answers[key]


def real(path, base=None) -> str:
    path = _text(path)
    return _once(('real', path, base), lambda: _real_path(path, base))


def _real_path(path, base) -> str:
    """The canonical absolute path (os.path.realpath) using only the lstat, readlink and getcwd saved at import, so a
    test that patches os.lstat or os.readlink cannot change it. Components that do not exist stay as written."""
    if not path.startswith('/'):
        path = (base or _getcwd()).rstrip('/') + '/' + path
    pending, resolved, links = [p for p in path.split('/') if p], '', 0
    while pending:
        part = pending.pop(0)
        if part == '.':
            continue
        if part == '..':
            resolved = resolved.rsplit('/', 1)[0]
            continue
        candidate = resolved + '/' + part
        try:
            mode = _lstat(candidate).st_mode
        except (OSError, ValueError):
            resolved = candidate
            continue
        if not stat.S_ISLNK(mode):
            resolved = candidate
            continue
        links += 1
        try:
            target = _readlink(candidate)
        except (OSError, ValueError):
            resolved = candidate
            continue
        if links > 40:
            return candidate
        if target.startswith('/'):
            resolved = ''
        pending = [p for p in target.split('/') if p] + pending
    return resolved or '/'


def temp_roots() -> tuple:
    """The temporary folders, fixed when the guard was installed (a test that patches tempfile cannot widen them):
    everything in them is a test's own."""
    if not _state.get('temp'):
        _state['temp'] = tuple(sorted({real(r) for r in {tempfile.gettempdir(), '/tmp', '/var/tmp', '/dev/shm'}}))
    return _state['temp']


def fake_roots() -> tuple:
    """Folders whose programs and sockets are a test's own: the temporary folders, and this checkout's programs
    (kit/bin, tests/fixtures), which are the source under test and not an installed copy."""
    return (*temp_roots(), real(str(ROOT)))


def _under(path, roots) -> bool:
    return any(path == r or path.startswith(r.rstrip('/') + '/') for r in roots)


def _exists_dir(path) -> bool:
    try:
        return stat.S_ISDIR(_stat(path).st_mode)
    except (OSError, ValueError):
        return False


def _executable(path) -> bool:
    try:
        return stat.S_ISREG(_stat(path).st_mode) and _access(path, os.X_OK)
    except (OSError, ValueError):
        return False


def native_path(path, base=None) -> bool:
    """A program or socket path on this machine's own tree, not a test's fake. A path under a folder that does not
    exist here (/nonexistent/...) names nothing on any machine."""
    canonical = real(path, base)
    if _under(canonical, fake_roots()):
        return False
    top = '/' + canonical.lstrip('/').split('/', 1)[0]
    return _exists_dir(top)


def installed_ce(path, base=None) -> bool:
    """An installed OS program or file: the release under /usr/local/lib/ce-dev, or /usr/local/bin/ce-*."""
    canonical = real(path, base)
    if _under(canonical, (_CE['installed'],)):
        return True
    return real(_dirname(canonical) or '/') == _CE['bindir'] and _basename(canonical).startswith('ce-')


#: The folder of a find -execdir command: one per match, so the guard cannot tell it.
_UNKNOWN_CWD = '\0unknown-folder'


def _home(path, variables):
    """`path` with a leading ~ or ~/ taken from HOME in `variables` (os.path.expanduser may be patched by a test)."""
    path = _text(path)
    if path == '~' or path.startswith('~/'):
        return _text(variables.get('HOME', '/')) + path[1:]
    return path


def _base(cwd):
    """The folder a child starts in: its cwd (relative to ours), else ours."""
    base = _text(cwd) if cwd else _getcwd()
    if base == _UNKNOWN_CWD:
        return base
    return base if _isabs(base) else _join(_getcwd(), base)


def resolve(word, env, cwd, search=True):
    dirs = _program_dirs(word, env, search)
    return _once(('resolve', word, dirs, cwd, search), lambda: _resolve(word, dirs, cwd, search))


def _resolve(word, dirs, cwd, search):
    """(path, native): where a program word runs from, and whether that is this machine's own program. Relative
    paths and relative PATH entries are the child's, so they resolve against its cwd. A name no folder of the search
    finds is native when the search includes a folder of this machine (another machine may have the program there),
    and harmless when the test searches only its own folders."""
    base = _base(cwd)
    if '/' in word or not search:
        if not _isabs(word) and base == _UNKNOWN_CWD:
            return None, True
        path = word if _isabs(word) else _join(base, word)
        return path, native_path(path)
    if base == _UNKNOWN_CWD or any(UNKNOWN in d or (not _isabs(d) and base == _UNKNOWN_CWD) for d in dirs):
        return None, True     # a PATH or folder the guard cannot tell: a guarded name counts as this machine's
    dirs = [d if _isabs(d) else _join(base, d or '.') for d in dirs]
    for d in dirs:
        candidate = _join(d, word)
        if _executable(candidate):
            return candidate, native_path(candidate)
    roots = fake_roots()
    return None, any(_exists_dir(d) and not _under(real(d), roots) for d in dirs)


def _bin_path(word) -> bool:
    """A word that names a program file: a path whose folder is a bin or sbin folder."""
    return '/' in word and _basename(_dirname(word)) in ('bin', 'sbin')


# ---------- launches ----------

def _ce_port(host, port) -> bool:
    return port in _TCP['ports'] or any(low <= port <= high for low, high in _TCP['ranges'])


#: The port a URL scheme uses when the URL names none.
_DEFAULT_PORTS = {'https': 443, 'http': 80, 'ssh': 22, 'git': 9418, 'ftp': 21, 'ftps': 990}


def _url_host(word):
    """(scheme, host, effective port or None) of a URL or scp-style git address, or None for a local path."""
    if '::' in word.split('/', 1)[0] and '://' not in word.split('::', 1)[0]:
        return 'helper', word.split('::', 1)[0], None      # a remote helper address: helper::address
    if '://' in word:
        scheme, rest = word.split('://', 1)
        scheme = scheme.lower()
        if scheme == 'file':
            return None
        netloc = rest.split('/', 1)[0].rsplit('@', 1)[-1]
        try:
            parts = urllib.parse.urlsplit('//' + netloc)
            host, port = parts.hostname or '', parts.port
        except ValueError:
            host, port = netloc, None
        return scheme, host, port if port is not None else _DEFAULT_PORTS.get(scheme.split('+')[-1])
    head = word.split(':', 1)[0]
    if ':' in word and '/' not in head and len(head) > 1:     # scp syntax: [user@]host:path
        return 'ssh', head.rsplit('@', 1)[-1], 22
    return None


def _transport(env, cwd, config, depth, allowed):
    """How git would reach an ssh address: ('fake', None) when its whole ssh command is the test's own program, or
    ('native', detail) naming what it would run."""
    variables = _environ if env is None else env
    command = variables.get('GIT_SSH_COMMAND') or (config.last('core.sshcommand') if config else None)
    if command:
        found = _script(_text(command), [], None, variables, cwd, depth + 1, allowed)
        words = _shell_words(_text(command))
    else:
        program = _text(variables.get('GIT_SSH') or 'ssh')
        found, words = check_launch([program], variables, cwd, True, depth + 1, allowed), [program]
    if found:
        return 'native', found[1]
    plain = len([w for w in words if w in _COMMAND_END]) == 0 and not any(c in _text(command or '') for c in '`$')
    path, native = resolve(words[0], variables, cwd) if words else (None, True)
    if plain and path is not None and not native:
        return 'fake', None
    return 'native', 'ssh transport ' + ' '.join(words)[:80]


def _contact(word, env, cwd, config=None, depth=0, allowed=frozenset()):
    """Why a git remote address would leave this machine or reach OS, or None for the test's own one."""
    target = _url_host(word)
    if target is None:
        return None
    scheme, host, port = target
    if scheme == 'helper':
        return 'remote helper ' + word[:80]
    if scheme in ('ssh', 'git+ssh', 'ssh+git'):
        # The ssh command runs before any connection, to any host: only the test's own transport may run.
        kind, detail = _transport(env, cwd, config, depth, allowed)
        return None if kind == 'fake' else 'ssh ' + word[:80] + ' through ' + (detail or 'this machine\'s ssh')
    if not _loopback(host):
        return 'network ' + word[:80]
    if port is not None and _ce_port(host, port):
        return 'OS loopback port ' + word[:80]
    return None


def _read(path, limit=1 << 20):
    try:
        fd = _open(path, os.O_RDONLY)
    except (OSError, ValueError, TypeError):
        return None
    try:
        return _read_fd(fd, limit).decode('utf-8', 'replace')
    except OSError:
        return None
    finally:
        _close(fd)


def _git_dir(where, variables):
    """The git folders (own, common) of the repository `where` is in (parent folders included, as git discovers it),
    or None when it is in none."""
    if variables.get('GIT_DIR'):
        own = real(_text(variables['GIT_DIR']), where)
        common = _read(_join(own, 'commondir'))
        return own, (real(common.strip(), own) if common else own)
    folder = where
    while True:
        dot = _join(folder, '.git')
        own = None
        if _exists_dir(dot):
            own = dot
        else:
            text = _read(dot)
            if text and text.startswith('gitdir:'):
                own = real(text.split(':', 1)[1].strip(), folder)
            elif _exists_dir(_join(folder, 'objects')) and _read(_join(folder, 'HEAD')) is not None:
                own = folder
        if own:
            common = _read(_join(own, 'commondir'))
            return own, (real(common.strip(), own) if common else own)
        parent = _dirname(folder)
        if parent == folder:
            return None
        folder = parent


def _unquote(value):
    value = value.strip()
    out, quoted, i = [], False, 0
    while i < len(value):
        c = value[i]
        if c == '"':
            quoted = not quoted
        elif c == '\\' and i + 1 < len(value):
            i += 1
            out.append({'n': '\n', 't': '\t'}.get(value[i], value[i]))
        elif c in ';#' and not quoted:
            break
        else:
            out.append(c)
        i += 1
    return ''.join(out).strip() if not quoted else ''.join(out)


class _GitConfig:
    """Every configuration a git command sees, in git's order: system, global, the repository (and its worktree),
    GIT_CONFIG_PARAMETERS / GIT_CONFIG_COUNT, then -c and --config-env. `problem` names configuration the guard cannot
    tell (an include outside the test's own folders, an unreadable repository config)."""

    def __init__(self, options, env, folders):
        self.entries, self.problem = [], None
        variables = self.variables = _environ if env is None else env
        home = _text(variables.get('HOME', ''))
        if not variables.get('GIT_CONFIG_NOSYSTEM'):
            self._file(_text(variables.get('GIT_CONFIG_SYSTEM') or '/etc/gitconfig'), False)
        if variables.get('GIT_CONFIG_GLOBAL'):
            self._file(_text(variables['GIT_CONFIG_GLOBAL']), False)
        else:     # git reads the XDG file first and ~/.gitconfig after it, so ~/.gitconfig wins
            self._file(_join(_text(variables.get('XDG_CONFIG_HOME') or _join(home, '.config')), 'git/config'), False)
            self._file(_join(home, '.gitconfig'), False)
        if folders:
            self._file(_join(folders[1], 'config'), True)
            if (self.last('extensions.worktreeconfig') or '').lower() in ('true', 'yes', 'on', '1'):
                self._file(_join(folders[0], 'config.worktree'), False)
        try:
            count = int(_text(variables.get('GIT_CONFIG_COUNT', '0')) or 0)
        except ValueError:
            count, self.problem = 0, 'GIT_CONFIG_COUNT is not a number'
        if count > 1000:
            self.problem = 'GIT_CONFIG_COUNT names more settings than the guard reads'
        for n in range(min(count, 1000)):
            self._entry(_text(variables.get('GIT_CONFIG_KEY_%d' % n, '')), _text(variables.get('GIT_CONFIG_VALUE_%d' % n, '')))
        parameters = _text(variables.get('GIT_CONFIG_PARAMETERS', ''))
        for match in re.finditer(r"\s*'((?:[^']|'\\'')*)'(?:=('((?:[^']|'\\'')*)'))?", parameters):
            key = match.group(1).replace("'\\''", "'")
            if match.group(2):                              # new style: 'key'='value'
                self._entry(key, match.group(3).replace("'\\''", "'"))
            elif '=' in key:                                # old style: 'key=value'
                self._entry(*key.split('=', 1))
            else:
                self._entry(key, 'true')
        if parameters.strip() and not re.fullmatch(r"(\s*'((?:[^']|'\\'')*)'(=('((?:[^']|'\\'')*)'))?)*\s*", parameters):
            self.problem = self.problem or 'GIT_CONFIG_PARAMETERS the guard cannot read'
        for kind, option in options:
            if kind == 'env':
                key, _, name = option.partition('=')
                self._entry(key, _text(variables.get(name, '')))
            else:
                key, sep, value = option.partition('=')
                self._entry(key, value if sep else 'true')

    def _entry(self, key, value):
        parts = key.split('.')
        if len(parts) >= 2:
            key = parts[0].lower() + ('.' + '.'.join(parts[1:-1]) if len(parts) > 2 else '') + '.' + parts[-1].lower()
        self.entries.append((key, value))
        if key == 'include.path' or (key.startswith('includeif.') and key.endswith('.path')):
            self._include(value)

    def _include(self, path, depth=0):
        path = real(_home(path, self.variables)) if path else path
        if not path or not _under(path, temp_roots()) or depth > 4:
            self.problem = self.problem or 'it includes configuration outside the test folders (' + _text(path)[:80] + ')'
            return
        self._file(path, False)

    def _file(self, path, required):
        text = _read(path)
        if text is None:
            try:
                present = stat.S_ISREG(_stat(path).st_mode)
            except (OSError, ValueError, TypeError):
                present = False
            if required and present:
                self.problem = self.problem or 'its config cannot be read'
            return
        section = ''
        for line in text.splitlines():
            line = line.strip()
            if not line or line[0] in '#;':
                continue
            if line.startswith('['):
                head = line[1:line.index(']')] if ']' in line else line[1:]
                match = re.fullmatch(r'\s*([A-Za-z0-9.-]+)\s*(?:"((?:[^"\\]|\\.)*)")?\s*', head)
                if not match:
                    self.problem = self.problem or 'a config section the guard cannot read (' + line[:60] + ')'
                    section = ''
                    continue
                name, sub = match.group(1), match.group(2)
                section = name if sub is None else name.split('.')[0] + '.' + sub
                line = line[line.index(']') + 1:].strip() if ']' in line else ''
                if not line:
                    continue
            key, sep, value = line.partition('=')
            self._entry(section + '.' + key.strip(), _unquote(value) if sep else 'true')

    def values(self, key):
        key = key.lower()
        return [v for k, v in self.entries if k.lower() == key]

    def last(self, key):
        found = self.values(key)
        return found[-1] if found else None

    def matching(self, pattern):
        return [(k, v) for k, v in self.entries if re.fullmatch(pattern, k, re.I)]

    def rules(self, push=False):
        """(prefix, base) rewrite rules: url.<base>.insteadOf, and for a push url.<base>.pushInsteadOf first."""
        out = []
        for kind in (('pushinsteadof', 'insteadof') if push else ('insteadof',)):
            found = [(value, m.group(1)) for key, value in self.entries
                     for m in [re.fullmatch(r'url\.(.*)\.' + kind, key, re.I)] if m]
            if found:
                return found + out if kind == 'pushinsteadof' else out + found
        return out


#: git configuration that runs a program or names one git runs. A value that disables it, or a path in the test's
#: own folders, is allowed.
_GIT_COMMAND_KEYS = re.compile(
    r'alias\..*|core\.(sshcommand|fsmonitor|hookspath|editor|pager|askpass|gitproxy)|credential\.(.*\.)?helper|'
    r'sequence\.editor|diff\.external|diff\..*\.(textconv|command)|filter\..*\.(clean|smudge|process)|'
    r'merge\..*\.driver|mergetool\..*\.cmd|difftool\..*\.cmd|uploadpack\.packobjectshook|gpg\.(.*\.)?program|'
    r'remote\..*\.(uploadpack|receivepack)|submodule\..*\.update', re.I)
#: Environment variables that name a program git runs.
_GIT_COMMAND_ENV = ('GIT_EDITOR', 'GIT_SEQUENCE_EDITOR', 'GIT_PAGER', 'GIT_ASKPASS', 'SSH_ASKPASS', 'GIT_EXTERNAL_DIFF',
                    'GIT_PROXY_COMMAND', 'GIT_EXEC_PATH')
_GIT_SAFE_VALUES = frozenset(('', 'false', 'true', ':', 'no', 'off', '0', '/dev/null', 'never', 'cat', 'less', 'checkout',
                              'rebase', 'merge', 'none'))


def _git_value_safe(value, base, variables) -> bool:
    """Whether a command-bearing git setting disables its program or names one in the test's own folders."""
    text = value.strip()
    if text.lower() in _GIT_SAFE_VALUES:
        return True
    if text.startswith('!'):
        return not _script(text[1:], [], 'git', variables, base, 1, _allowed())
    words = _shell_words(text)
    if not words or len([w for w in words if w in _COMMAND_END]) or any(c in text for c in '`$'):
        return False
    first = _home(words[0], variables)
    if _basename(first) in ('true', 'false') and len(words) == 1:
        return True           # /bin/false, /bin/true: a program that only exits disables the setting
    if '/' not in first:
        return False          # a bare name runs a program from PATH, or a git-credential-<name> helper
    return not native_path(first, base)
#: git builtins (an unknown subcommand is an alias or an external git-<name> program).
_GIT_BUILTINS = frozenset((
    'add am annotate apply archive bisect blame branch bundle cat-file check-attr check-ignore check-mailmap '
    'check-ref-format checkout checkout-index cherry cherry-pick clean clone column commit commit-graph commit-tree '
    'config count-objects describe diff diff-files diff-index diff-tree fetch fetch-pack fmt-merge-msg for-each-ref '
    'for-each-repo format-patch fsck gc get-tar-commit-id grep hash-object help hook index-pack init interpret-trailers '
    'log ls-files ls-remote ls-tree mailinfo mailsplit maintenance merge merge-base merge-file merge-index merge-tree '
    'mktag mktree multi-pack-index mv name-rev notes pack-objects pack-redundant pack-refs patch-id prune prune-packed '
    'pull push range-diff read-tree rebase reflog remote repack replace rerere reset restore rev-list rev-parse revert '
    'rm shortlog show show-branch show-index show-ref sparse-checkout stash status stripspace submodule switch '
    'symbolic-ref tag unpack-file unpack-objects update-index update-ref update-server-info var verify-commit '
    'verify-pack verify-tag version whatchanged worktree write-tree lfs credential').split())
#: git subcommands that run a command or tool of their own, or another machine's: refused outright.
_GIT_REFUSED = frozenset(('difftool', 'mergetool', 'instaweb', 'daemon', 'send-email', 'imap-send', 'svn', 'p4',
                          'cvsimport', 'cvsexportcommit', 'cvsserver', 'filter-branch', 'web--browse',
                          'send-pack', 'upload-pack', 'receive-pack', 'archimport', 'request-pull'))


#: Options of git's contacting subcommands that take a separate value; the command-valued ones are judged.
_GIT_VALUE_OPTIONS = {
    'fetch': {'--depth', '--deepen', '--shallow-since', '--shallow-exclude', '--refmap', '-j', '--jobs',
              '--negotiation-tip', '--upload-pack', '-o', '--server-option', '--filter', '--recurse-submodules-default',
              '--submodule-prefix'},
    'pull': {'--depth', '--deepen', '--shallow-since', '--shallow-exclude', '--refmap', '-j', '--jobs',
             '--negotiation-tip', '--upload-pack', '-o', '--server-option', '-s', '--strategy', '-X', '--strategy-option'},
    'push': {'--repo', '--receive-pack', '--exec', '-o', '--push-option'},
    'ls-remote': {'--upload-pack', '-o', '--server-option', '--sort'},
    'clone': {'-b', '--branch', '-o', '--origin', '-c', '--config', '--depth', '--reference', '--reference-if-able',
              '--separate-git-dir', '-u', '--upload-pack', '--template', '--filter', '--shallow-since',
              '--shallow-exclude', '-j', '--jobs', '--server-option', '--bundle-uri'},
}
_GIT_COMMAND_OPTIONS = {'--upload-pack', '-u', '--receive-pack', '--exec'}


def _git_arguments(sub, args):
    """(positional words, {option: [values]}) of a git subcommand's arguments, option values taken off."""
    takes, positional, values, i = _GIT_VALUE_OPTIONS.get(sub, set()), [], {}, 0
    while i < len(args):
        a = args[i]
        if a == '--':
            positional += args[i + 1:]
            break
        if a.startswith('--') and '=' in a:
            option, value = a.split('=', 1)
            values.setdefault(option, []).append(value)
        elif a in takes and i + 1 < len(args):
            values.setdefault(a, []).append(args[i + 1])
            i += 1
        elif not a.startswith('--') and len(a) > 2 and a[:2] in takes:
            values.setdefault(a[:2], []).append(a[2:])       # an attached short value: -u/path, -bname
        elif a.startswith('-') and a != '-':
            pass
        else:
            positional.append(a)
        i += 1
    return positional, values


def _git(words, env, cwd, depth=0, allowed=frozenset()):
    """A git command that reaches a remote, any repository of this machine, or a program git would run: its detail,
    or None. The test's temporary repositories and loopback servers are its own; this checkout may be read, but never
    pushed or fetched."""
    base = _base(cwd)
    variables = dict(_environ if env is None else env)
    repo = base
    i, options = 0, []
    while i < len(words) and words[i].startswith('-'):
        w = words[i]
        if w in ('-C', '--git-dir', '--work-tree', '-c', '--namespace', '--exec-path', '--config-env') and i + 1 < len(words):
            value = words[i + 1]
            if w == '-C':
                repo = _join(repo, value)
            elif w == '--git-dir':
                variables['GIT_DIR'] = _join(base, value)
            elif w == '-c':
                options.append(('value', value))
            elif w == '--config-env':
                options.append(('env', value))
            elif w == '--exec-path' and native_path(_join(base, value)):
                pass
            i += 2
            continue
        if w.startswith('--git-dir='):
            variables['GIT_DIR'] = _join(base, w.split('=', 1)[1])
        elif w.startswith('--config-env='):
            options.append(('env', w.split('=', 1)[1]))
        elif w.startswith('--exec-path='):
            return 'git --exec-path names another set of git programs'
        i += 1
    if i >= len(words):
        return None
    sub, args = words[i], words[i + 1:]
    where = real(repo)
    folders = _git_dir(where, variables)
    for folder in ((folders[1], folders[0]) if folders else ()) + (where,):
        if native_path(folder) and not _under(real(folder), _CE['checkout_git']):
            return 'git ' + sub + ' on ' + folder[:120] + ', a repository of this machine'
    config = _GitConfig(options, variables, folders)
    if config.problem:
        return 'git ' + sub + ': ' + config.problem
    effective = {}
    for key, value in config.entries:
        effective[key.lower()] = (key, value)        # git reads one value per setting: the last one wins
    for key, value in [*effective.values(), *((k, _text(variables[k])) for k in _GIT_COMMAND_ENV if variables.get(k))]:
        low = key.lower()
        if low.startswith(('alias.', 'credential.')) or low == 'core.sshcommand' \
                or not (_GIT_COMMAND_KEYS.fullmatch(key) or key in _GIT_COMMAND_ENV):
            continue          # aliases when used; credential helpers and the ssh command when a remote is contacted
        if low.startswith('filter.') and value.split()[:1] == ['git-lfs']:
            continue          # git-lfs is a local filter (its remote is the repository's own, judged on contact)
        if not _git_value_safe(value, base, variables):
            return 'git ' + sub + ' with ' + key + '=' + value[:80]
    if sub not in _GIT_BUILTINS:
        alias = config.last('alias.' + sub)
        if alias is None:
            path, native = resolve('git-' + sub, variables, cwd)
            return None if path is not None and not native else 'git ' + sub + ': not a git builtin (an external git-' + sub + ')'
        if depth > 8:
            return 'git alias nesting deeper than the guard inspects'
        if alias.startswith('!'):
            found = _script(alias[1:], args, 'git', variables, where, depth + 1, allowed)
            return 'git alias ' + sub + ': ' + found[1] if found else None
        replay = [x for how, o in options for x in (('-c', o) if how == 'value' else ('--config-env', o))]
        return _git(['-C', repo, *replay, *_shell_words(alias), *args], env, cwd, depth + 1, allowed)
    if sub in _GIT_REFUSED:
        return 'git ' + sub + ' runs programs or contacts other machines'
    if sub == 'credential':
        helper = _credential_helper(config, '', base, variables, every=True)
        return 'git credential runs the helper ' + helper[:80] if helper else None
    positional, values = _git_arguments(sub, args)
    for option in _GIT_COMMAND_OPTIONS:
        for value in values.get(option, []):
            if not _git_value_safe(value, base, variables):
                return 'git ' + sub + ' ' + option + ' ' + value[:80]
    if sub == 'clone' and (values.get('-c') or values.get('--config')):
        options = options + [('value', v) for v in values.get('-c', []) + values.get('--config', [])]
        config = _GitConfig(options, variables, folders)
        if config.problem:
            return 'git ' + sub + ': ' + config.problem
    if sub == 'push' and values.get('--repo'):
        positional = values['--repo'][-1:] + positional
    if values.get('--bundle-uri'):
        why = _contact(values['--bundle-uri'][-1], variables, cwd, config, depth, allowed)
        if why:
            return 'git ' + sub + ' --bundle-uri ' + why
    if sub == 'bisect' and positional[:1] == ['run']:
        found = check_launch(args[args.index('run') + 1:], variables, where, True, depth + 1, allowed)
        return 'git bisect run: ' + found[1] if found else None
    if sub == 'rebase':
        for j, a in enumerate(args):
            if a in ('-x', '--exec') and j + 1 < len(args) or a.startswith('--exec='):
                command = args[j + 1] if a in ('-x', '--exec') else a.split('=', 1)[1]
                found = _script(command, [], 'git', variables, where, depth + 1, allowed)
                if found:
                    return 'git rebase --exec: ' + found[1]
        return None
    if sub == 'for-each-repo':
        keys = [a.split('=', 1)[1] for a in args if a.startswith('--config=')]
        nested = [a for a in args if not a.startswith('--config=')]
        for repository in (v for key in keys for v in config.values(key)):
            replay = [x for how, o in options for x in (('-c', o) if how == 'value' else ('--config-env', o))]
            detail = _git(['-C', repository, *replay, *nested], env, cwd, depth + 1, allowed)
            if detail:
                return 'git for-each-repo ' + repository[:80] + ': ' + detail
        return None
    if sub == 'submodule' and positional[:1] == ['foreach']:
        found = _script(' '.join(args[args.index('foreach') + 1:]), [], 'git', variables, where, depth + 1, allowed)
        return 'git submodule foreach: ' + found[1] if found else None
    if sub == 'lfs':
        if not positional or positional[0] not in ('push', 'pull', 'fetch', 'clone', 'pre-push', 'smudge', 'filter-process'):
            return None
        sub, positional = 'fetch', positional[1:]
    if sub == 'remote':
        if positional[:1] == ['add'] and any(a in ('-f', '--fetch') for a in args):
            sub, positional = 'fetch', positional[2:3]       # remote add -f NAME URL fetches the URL at once
        elif positional[:1] not in (['update'], ['prune'], ['show']):
            return None          # remote add, set-url, rename, -v: configuration only
        else:
            sub, positional = 'fetch', positional[1:]
    if sub == 'archive':
        remotes = [a.split('=', 1)[1] for a in args if a.startswith('--remote=')]
        positional = remotes + [args[j + 1] for j, a in enumerate(args) if a == '--remote' and j + 1 < len(args)]
        if not positional:
            return None
        sub = 'fetch'
    if sub == 'submodule':
        urls = []
        text = _read(_join(where, '.gitmodules'))
        if text:
            urls += re.findall(r'^\s*url\s*=\s*(.+?)\s*$', text, re.M)
        urls += [v for k, v in config.matching(r'submodule\..*\.url')]
        urls += [a for a in positional if _url_host(a) is not None or '/' in a]
        positional, sub = urls, 'clone'
    if sub not in ('fetch', 'pull', 'push', 'ls-remote', 'clone', 'fetch-pack'):
        return None
    rules = config.rules(push=sub == 'push')
    temp = temp_roots()

    def judged(address, relative_to):
        address = _rewrite(address, rules)
        why = _contact(address, variables, cwd, config, depth, allowed)
        if why:
            return why
        if address.lower().startswith(('http://', 'https://')):
            helper = _credential_helper(config, address, base, variables)
            return 'a credential helper ' + helper[:80] + ' for ' + address[:80] if helper else None
        if _url_host(address) is not None:
            return None
        path = real(address[len('file://'):] if address.startswith('file://') else address, relative_to)
        return None if _under(path, temp) else path[:120] + ', not a test repository'

    if sub == 'clone':
        sources = positional[:1] if positional and positional[0] not in ('foreach',) else []
        for address in sources or positional:
            why = judged(address, where)
            if why:
                return 'git ' + sub + ' of ' + why
        return None
    target = positional[0] if positional else None
    named = target is not None and _url_host(target) is None and '/' not in target and target not in ('.', '..')
    if target is not None and not named:
        why = judged(target, where)
        return 'git ' + sub + ' to ' + why if why else None
    if not _under(where, temp):
        return 'git ' + sub + ' from ' + where[:120] + ' through its configured remote'
    remotes = [r for k, r in config.matching(r'remote\..*\.(url|pushurl)')
               if not named or k.lower() in ('remote.' + target.lower() + '.url', 'remote.' + target.lower() + '.pushurl')
               or k.split('.')[1:-1] == [target]]
    if named and not remotes:
        remotes = [target]       # git reads an unknown remote name as a path
    for address in remotes:
        why = judged(address, where)
        if why:
            return 'git ' + sub + ' from ' + where[:120] + ' to its configured remote: ' + why
    return None


def _credential_helper(config, url, base, variables, every=False):
    """The first credential helper git would run for `url` (for any address with `every`) that is this machine's
    program, or None. An empty value clears the helpers before it in its scope, as git reads it."""
    scopes = {}
    for key, value in config.entries:
        match = re.fullmatch(r'credential\.(?:(.*)\.)?helper', key, re.I)
        if not match or (not every and match.group(1) and not url.startswith(match.group(1).rstrip('/'))):
            continue
        scope = match.group(1) or ''
        scopes[scope] = [] if not value.strip() else scopes.get(scope, []) + [value]
        if not value.strip() and not scope:
            scopes = {s: v for s, v in scopes.items() if not s or not every}
    return next((h for helpers in scopes.values() for h in helpers if not _git_value_safe(h, base, variables)), None)


def _rewrite(url, rules):
    """`url` after git's url.<base>.insteadOf rewriting (the longest matching prefix wins)."""
    best = max((rule for rule in rules if url.startswith(rule[0])), key=lambda rule: len(rule[0]), default=None)
    return best[1] + url[len(best[0]):] if best else url


def _shell_words(script, conditionals=False):
    """Shell words, optionally keeping [[ ... ]] as one command with opaque operands. _script checks every
    substitution in the original text first. None means an unterminated conditional, including a broken quote."""
    # A newline ends a command just as ; does.
    source = script.replace('\n', ' ;\n')
    lexer = shlex.shlex(source, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = '#'
    words, conditional, command_start, nesting, end = [], False, True, 0, 0
    try:
        while True:
            start = end
            word = lexer.get_token()
            # shlex reads one character ahead at punctuation boundaries; exclude its pending character.
            end = lexer.instream.tell() - len(lexer._pushback_chars)
            if word is None:
                break
            if conditionals:
                raw = source[start:end].lstrip()
                while raw.startswith('#'):
                    raw = raw.partition('\n')[2].lstrip()
                raw = raw.rstrip()
                punctuation = bool(word) and all(c in lexer.punctuation_chars for c in word)
                # shlex also consumes # inside words; [[#comment and ]]#comment are not delimiters.
                literal = raw == word or (punctuation and raw.startswith(word + '#'))
                if conditional:
                    if literal and word == ']]' and nesting == 0:
                        conditional = False
                        lexer.quotes = '\'"'
                    else:
                        if literal and punctuation:
                            nesting += word.count('(') - word.count(')')
                        continue
                elif literal and word == '[[' and command_start:
                    conditional = True
                    # Keep backtick bodies together too; _script has already checked every substitution.
                    lexer.quotes += '`'
                if literal and (word in _COMMAND_END or word in ('(', '{')):
                    command_start = True
                elif not (command_start and literal and word in
                          ('!', 'if', 'then', 'do', 'else', 'elif', 'while', 'until', 'time')):
                    command_start = False
            words.append(word)
        return None if conditional else words
    except ValueError:
        return None if conditional else script.split()


def _interpreted(name, rest, env, cwd):
    """An installed OS script or library an interpreter would run: its detail, or None. The script is resolved
    against the child's cwd, as the interpreter resolves it."""
    variables = _environ if env is None else env
    base = _base(cwd)
    for key in ('PYTHONPATH', 'NODE_PATH', 'PERL5LIB', 'RUBYLIB'):
        for folder in _text(variables.get(key, '')).split(':'):
            if folder and installed_ce(folder, base):
                return name + ' with the installed OS library on its ' + key
    for word in rest:
        # -c code that puts the installed library on its path (as ce_claude_usage.BOOT does) runs installed code.
        if re.search(r'(sys\.path\.(insert|append)|run_path|site\.addsitedir)\([^)]*' + re.escape(_CE['installed']), word):
            return name + ' runs installed OS code (' + word[:120] + ')'
    takes = {'-W', '-X', '-c', '-m', '-e', '-r', '--require', '--eval', '-p', '--print'}
    i, isolated = 0, False
    while i < len(rest) and rest[i].startswith('-') and rest[i] != '-':
        isolated = isolated or rest[i] in ('-I', '-P') or (rest[i][1:2] != '-' and 'I' in rest[i][1:])
        if rest[i] == '-m':
            return (name + ' runs a module from the installed OS folder ' + base[:120]
                    if not isolated and installed_ce(base) else None)
        if rest[i] in ('-c', '-e', '--eval', '-p', '--print'):
            return None
        i += 2 if rest[i] in takes else 1
    if i < len(rest) and rest[i] != '-' and installed_ce(rest[i], base):
        return name + ' runs the installed OS script ' + rest[i][:120]
    return None


def _direct(words, dirs, cwd, search, allowed):
    """The part of check_launch that `words`, the PATH folders `dirs`, the folder, `allowed` and the files decide alone:
    (what it reaches or None, None), or (None, kind) when the rest of the environment or the depth counts, too."""
    program, rest = words[0], words[1:]
    path, native = _once(('resolve', program, dirs, cwd, search), lambda: _resolve(program, dirs, cwd, search))
    name = _basename(program)
    target = _basename(real(path)) if path is not None else name
    if path is not None and installed_ce(path):
        return (name, 'installed OS program ' + path), None
    if native and ((name in GUARDED and name not in allowed) or (target in GUARDED and target not in allowed)):
        return (name if name in GUARDED else target, 'runs ' + (path or name) + ' ' + ' '.join(rest)[:160]), None
    if path is not None and not native:
        # The test's own fake: it may hand its arguments to a real program, so a program path among them still counts.
        for word in rest:
            if _bin_path(word) and native_path(word) and (_basename(word) in GUARDED - allowed
                                                          or _basename(real(word)) in GUARDED - allowed):
                return (_basename(word), 'a fake ' + name + ' is handed ' + word[:160]), None
        return None, None
    known = (GUARDED | WRAPPERS | SHELLS | {'git', 'env', 'find'})
    kind = name if name in known or INTERPRETER.fullmatch(name) else target
    judged = kind in WRAPPERS or kind in SHELLS or kind in ('git', 'env', 'find') or INTERPRETER.fullmatch(kind)
    return None, kind if judged else None


def _program_dirs(program, env, search):
    return tuple(_get_exec_path(env)) if search and '/' not in program else ()


def _settled(words, path, cwd, allowed):
    """_direct for a script's command that is searched for in PATH `path`. A script repeats the same few commands under
    thousands of variable values, so the answer is remembered with everything it depends on."""
    return _once(('direct', tuple(words), path, cwd, allowed),
                 lambda: _direct(words, _program_dirs(words[0], {'PATH': path}, True), cwd, True, allowed))


def check_launch(words, env=None, cwd=None, search=True, depth=0, allowed=None):
    """What a launch of argv `words` would reach: (program, detail) or None. `allowed` holds programs that are
    harmless where this launch runs (fixtures, mount and umount inside a private mount namespace). A launch nested
    deeper than the guard inspects is refused, never allowed."""
    if allowed is None:
        allowed = _allowed()
    words = [_text(w) for w in words]
    if not words:
        return None
    if depth > 12:
        return 'guard', 'a launch nested deeper than the guard inspects: ' + ' '.join(words)[:120]
    program, rest = words[0], words[1:]
    if '\0' in program:
        return 'guard', 'a command the guard cannot tell before it runs'
    found, kind = _direct(words, _program_dirs(program, env, search), cwd, search, allowed)
    if kind is None:
        return found
    if kind == 'git':
        detail = _git(rest, env, cwd, depth, allowed)
        return ('git', detail) if detail else None
    if INTERPRETER.fullmatch(kind):
        detail = _interpreted(kind, rest, env, cwd)
        return ('installed OS', detail) if detail else None
    if kind == 'env':
        return _env(rest, env, cwd, depth, allowed)
    if kind == 'find':
        return _find(rest, env, cwd, depth, allowed)
    if kind == 'unshare' and _private_mounts(rest):
        allowed = allowed | {'mount', 'umount'}
    if kind in WRAPPERS:
        for i, word in enumerate(rest):
            if not word.startswith('-'):
                found = check_launch(rest[i:], env, cwd, True, depth + 1, allowed)
                if found:
                    return found
        return None
    if kind in SHELLS:
        return _shell(rest, env, cwd, depth, allowed)
    return None


def _find(rest, env, cwd, depth, allowed):
    for i, word in enumerate(rest):
        if word in ('-exec', '-execdir', '-ok', '-okdir'):
            end = next((k for k in range(i + 1, len(rest)) if rest[k] in (';', '+')), len(rest))
            folder = _UNKNOWN_CWD if word in ('-execdir', '-okdir') else cwd   # -execdir runs in each match's folder
            found = check_launch(rest[i + 1:end], env, folder, True, depth + 1, allowed)
            if found:
                return found
    return None


def _private_mounts(options) -> bool:
    """unshare options that give the command its own mount namespace with private propagation, where a mount
    changes nothing outside it."""
    mount, propagation = False, 'private'
    for i, w in enumerate(options):
        if not w.startswith('-') or w == '--':
            break
        if w in ('--mount', '--mount-proc') or w.startswith(('--mount=', '--mount-proc=')):
            mount = True
        elif w == '--propagation' and i + 1 < len(options):
            propagation = options[i + 1]
        elif w.startswith('--propagation='):
            propagation = w.split('=', 1)[1]
        elif not w.startswith('--') and 'm' in w[1:]:
            mount = True
    return mount and propagation in ('private', 'slave')


#: env options that take a value, short and long, and its long options that take none.
_ENV_VALUE = {'u': 'unset', 'C': 'chdir', 'S': 'split-string', 'a': 'argv0'}
_ENV_FLAGS = ('ignore-environment', 'null', 'debug', 'list-signal-handling', 'help', 'version', 'block-signal',
              'default-signal', 'ignore-signal')


def _env_option(name):
    """The env long option `name` names (GNU accepts any unambiguous prefix), or None."""
    names = (*_ENV_VALUE.values(), *_ENV_FLAGS)
    if name in names:
        return name
    found = [n for n in names if n.startswith(name)] if name else []
    return found[0] if len(found) == 1 else None


def _split_string(value, variables):
    """GNU env -S: ${NAME} expanded from the environment, then the words; None when it holds what the guard cannot
    tell (a $ that is not ${NAME})."""
    expanded = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', lambda m: _text(variables.get(m.group(1), '')), value)
    if '$' in expanded.replace('\\$', ''):
        return None
    return _shell_words(expanded.replace('\\_', ' '))


def _env(rest, env, cwd, depth, allowed):
    """env [OPTION]... [NAME=VALUE]... [COMMAND [ARG]...], with attached and separate option values."""
    child = dict(_environ if env is None else env)
    rest, i = list(rest), 0

    def apply(option, value):
        nonlocal cwd, rest
        if option == 'unset':
            child.pop(value, None)
        elif option == 'chdir':
            cwd = _join(_base(cwd), value)
        elif option == 'split-string':
            split = _split_string(value, child)
            return split if split is not None else ['\0unresolved-env-S']
        return None

    while i < len(rest):
        w = rest[i]
        if w == '--':
            i += 1
            break
        if w in ('-', '-i', '--ignore-environment'):
            child = {}
            i += 1
            continue
        if w.startswith('--'):
            option, sep, value = w[2:].partition('=')
            option = _env_option(option)
            if option is None:
                return 'env', 'an env option the guard cannot tell: ' + w[:80]
            if option == 'ignore-environment':
                child = {}
            if option in _ENV_VALUE.values():
                if not sep:
                    if i + 1 >= len(rest):
                        return 'env', 'env option --' + option + ' without its value'
                    value, i = rest[i + 1], i + 1
                split = apply(option, value)
                rest = rest[:i + 1] + (split or []) + rest[i + 1:] if split else rest
            i += 1
            continue
        if w.startswith('-') and len(w) > 1:
            j, split = 1, None
            while j < len(w):
                flag = w[j]
                if flag == 'i':
                    child = {}
                elif flag in _ENV_VALUE:
                    value = w[j + 1:]
                    if not value:
                        if i + 1 >= len(rest):
                            return 'env', 'env option -' + flag + ' without its value'
                        value, i = rest[i + 1], i + 1
                    split = apply(_ENV_VALUE[flag], value)
                    break
                j += 1
            if split:
                rest = rest[:i + 1] + split + rest[i + 1:]
            i += 1
            continue
        if '=' in w and not w.startswith('='):
            key, value = w.split('=', 1)
            child[key] = value
            i += 1
            continue
        break
    return check_launch(rest[i:], child, cwd, True, depth + 1, allowed)


#: Shell words after which the next word is a command.
_COMMAND_BEFORE = frozenset((';', '&&', '||', '|', '|&', '&', '(', ')', '{', '}', ';;', '!', 'then', 'do', 'else',
                             'elif', 'if', 'while', 'until', 'time', 'nohup', 'command', 'exec', 'builtin'))
_COMMAND_END = frozenset((';', '&&', '||', '|', '|&', '&', ')', '}', ';;'))
_ASSIGNMENT = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=(.*)', re.S)
_EXPANSION = re.compile(r'\$(?:\{([#!]?)([A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])(?:(:?[-=+?])([^}]*))?\}|'
                        r'([A-Za-z_][A-Za-z0-9_]*|[0-9]|[@*#?$!-]))')
#: What makes a command word impossible to tell before the shell runs: left after expansion, it is refused.
_UNRESOLVED = re.compile(r'[$`*?\[]|^~')


def _substitution_end(text, start, backtick=False):
    """The matching delimiter, or None when a complete body cannot be established. Each nested substitution
    keeps its own quote state; parentheses in quoted/escaped words never close an outer body."""
    # Frames hold [closing delimiter, quote, parenthesis count]. Bound nesting just as _script does.
    frames, i = [['`' if backtick else ')', None, 1]], start
    case_word = re.compile(r'c(?:\\\n)*a(?:\\\n)*s(?:\\\n)*e(?:\\\n)*(?=$|[ \t\r\n;|&()<>`])')
    while i < len(text):
        close, quote, nesting = frames[-1]
        char = text[i]
        if char == '\\' and (quote != "'" or (close == '`' and text[i + 1:i + 2] == '`')):
            i += 2
            continue
        if close == '`' and char == '`':
            if quote is not None:
                return None
            frames.pop()
        elif char == quote:
            frames[-1][1] = None
        elif quote == "'":
            pass
        elif char in "'\"" and quote is None:
            frames[-1][1] = char
        elif quote is None and (text.startswith("$'", i) or (
                text.startswith('<<', i) and text[i - 1:i] != '<' and text[i + 2:i + 3] != '<')):
            return None       # ANSI-C quoting and heredoc data need grammar this matcher does not implement.
        elif quote is None and (i == start or text[i - 1] in ' \t\r\n;|&()<>`') and (
                char == '#' or (char == 'c' and case_word.match(text, i))):
            # Comments and case patterns have delimiter rules beyond this lexical matcher. Never return
            # a partial body for them; the caller refuses when complete inspection cannot be established.
            return None
        elif char == '`' or (char in '$<>' and text[i + 1:i + 2] == '(' and (char == '$' or quote is None)):
            if len(frames) >= 12:
                return None
            frames.append(['`' if char == '`' else ')', None, 1])
            i += 1 if char == '`' else 2
            continue
        elif quote is None and close == ')':
            if char == '(':
                frames[-1][2] += 1
            elif char == ')':
                if nesting == 1:
                    frames.pop()
                else:
                    frames[-1][2] -= 1
        if not frames:
            return i
        i += 1
    return None


def _substitutions(text):
    """Every command/process/backtick substitution, conservatively including quoted or escaped occurrences.
    None refuses a substitution whose complete body cannot be established, instead of judging a truncated tail."""
    out, i = [], 0
    while i < len(text):
        if text.startswith("$'", i):
            return None       # A root ANSI-C word can hide delimiters from the later word lexer, too.
        if text[i] == '`':
            begin = i
            while begin and text[begin - 1] == '\\':
                begin -= 1
            escaped = (i - begin) % 2
            # Paired escaped backticks were inspected conservatively before, too. An unpaired escaped
            # backtick is a literal word character, including inside the body of a real backtick substitution.
            end = text.find('`', i + 1) if escaped else _substitution_end(text, i + 1, backtick=True)
            if end is None or end < 0:
                if escaped:
                    i += 1
                    continue
                return None
            body = text[i + 1:end]
            closing = end
            while closing and text[closing - 1] == '\\':
                closing -= 1
            if escaped and (end - closing) % 2:
                body = body[:-1]       # the closing backtick's escape belongs to its delimiter
            out.append(body)
            i = end + 1
            continue
        if text[i] in '$<>' and text[i + 1:i + 2] == '(':
            end = _substitution_end(text, i + 2)
            if end is None:
                return None
            inner = text[i + 2:end]
            out.append(inner[1:-1] if inner.startswith('(') and inner.endswith(')') else inner)
            i = i + 2
            continue
        i += 1
    return out


def _expand(word, params, zero, variables):
    """`word` with the parameters and variables the guard can tell expanded; a whole "$@"/"$*" becomes the arguments.
    Anything else is left as written (and a command word that keeps it is refused)."""
    if word in ('$@', '${@}', '$*', '${*}'):
        return list(params)

    def one(match):
        length, key, op, operand = match.group(1), match.group(2) or match.group(5), match.group(3), match.group(4)
        if key == '0':
            value = zero
        elif key.isdigit():
            value = params[int(key) - 1] if 0 < int(key) <= len(params) else None
        elif key in ('@', '*'):
            value = ' '.join(params)
        elif key == '#':
            value = str(len(params))
        else:
            value = _text(variables[key]) if key in variables else None
        if length:
            return match.group(0)
        if op in (':-', '-', ':=', '='):
            value = operand if value is None or (op.startswith(':') and value == '') else value
        elif op in (':+', '+'):
            value = operand if value is not None and (op == '+' or value != '') else ''
        elif op:
            return match.group(0)
        return '' if value is None else value

    expanded = _EXPANSION.sub(one, word)
    return [expanded] if expanded or not _EXPANSION.search(word) else []


#: A value a script gives a variable in a way the guard does not follow (read, mapfile, getopts, printf -v).
UNKNOWN = '\0unknown'
#: The most combinations of possible values one command is judged under; more is refused.
_COMBINATIONS = 64
#: Builtins that set variables, the arguments, or what a name runs, in ways the guard follows.
_SETTERS = frozenset(('export', 'readonly', 'declare', 'typeset', 'local'))
_READERS = frozenset(('read', 'mapfile', 'readarray', 'getopts'))
_REFUSED_BUILTINS = frozenset(('hash', 'enable', 'coproc'))
_BRACES = re.compile(r'\{[^{}]*(,|\.\.)[^{}]*\}')


def _expansions(word, params_options, zero, options):
    """Every way `word` can expand, given each variable's possible values and the possible argument lists: a list of
    word lists (an unquoted empty expansion disappears)."""
    if word in ('$@', '${@}', '$*', '${*}'):
        return [list(p) for p in params_options]
    keys = {m.group(2) or m.group(5) for m in _EXPANSION.finditer(word)}
    names = sorted(keys & set(options))
    if not keys & {'@', '*', '#'} and not any(k.isdigit() and k != '0' for k in keys):
        params_options = params_options[:1]     # the word uses no argument: one argument list is enough
    out = []
    for params in params_options:
        for values in itertools.product(*(options[n] for n in names)):
            expanded = _expand(word, params, zero, dict(zip(names, values)))
            if expanded not in out:
                out.append(expanded)
            if len(out) > _COMBINATIONS:
                return None
    return out


def _script(text, params, zero, env, cwd, depth, allowed):
    """What a shell script could launch: each command, judged under every value its variables, arguments and folder
    can have anywhere in the script (in any order or branch, so a later or conditional change cannot hide an earlier
    native command), with "$@", "$0", "$N", default and in-word expansions, eval's text, sourced files, called shell
    functions (with their arguments), traps and every command or process substitution scanned as scripts too. A command
    word the guard cannot tell (an unknown or brace-expanded value, too many combinations) is refused."""
    if depth > 12:
        return 'guard', 'a shell script nested deeper than the guard inspects'
    substitutions = _once(('substitutions', text), lambda: _substitutions(text))
    if substitutions is None:
        return 'shell', 'a substitution whose complete body the guard cannot establish'
    for inner in substitutions:
        found = _script(inner, params, zero, env, cwd, depth + 1, allowed)
        if found:
            return found
    tokens = _once(('words', text), lambda: _shell_words(text, conditionals=True))
    if tokens is None:
        return 'shell', 'an unterminated [[ conditional'
    start_env = dict(_environ if env is None else env)
    options = {k: [_text(v)] for k, v in start_env.items()}
    params_options, folders = [list(params)], [_base(cwd)]

    def maybe(name, value):
        if value not in options.setdefault(name, []):
            options[name].append(value)

    functions = {}
    for j, token in enumerate(tokens):
        start = None
        if j + 1 < len(tokens) and tokens[j + 1] == '()':
            start = j + 2
        elif tokens[j + 1:j + 3] == ['(', ')']:
            start = j + 3
        elif token == 'function' and j + 1 < len(tokens):
            token, start = tokens[j + 1], j + 2
            if tokens[start:start + 1] == ['()']:
                start += 1
        if start is None or token in functions:
            continue
        nesting, end = 0, start
        while end < len(tokens):
            nesting += {'{': 1, '(': 1, '}': -1, ')': -1}.get(tokens[end], 0)
            end += 1
            if nesting <= 0 and end > start and tokens[end - 1] in ('}', ')'):
                break
        functions[token] = (j, ' '.join(tokens[start:end]))

    # Every command of the script, then every value the script can give a variable, the arguments or its folder.
    commands = []
    for j in range(len(tokens)):
        if j and tokens[j - 1] not in _COMMAND_BEFORE:
            continue
        end = next((k for k in range(j, len(tokens)) if tokens[k] in _COMMAND_END), len(tokens))
        if end < len(tokens) and tokens[end] == ')' and end - j == 1 and tokens[j - 1:j] != ['(']:
            continue          # a case pattern: `pattern)` (as in `case $? in 0) ;; *) ...`) is not a command
        words = list(tokens[j:end])
        while words and words[0] in _COMMAND_BEFORE:     # if, then, do, !, exec, time ...: the command follows
            words.pop(0)
        if not words or words[0] == 'function' or words[1:2] == ['()'] or words[1:3] == ['(', ')']:
            continue          # nothing to run, or a function definition (its body is scanned as its own commands)
        commands.append((j, words))
    for _, words in commands:
        prefix = []
        while words[len(prefix):] and _ASSIGNMENT.fullmatch(words[len(prefix)]):
            prefix.append(words[len(prefix)])
        rest = words[len(prefix):]
        if not rest:
            for word in prefix:
                key, value = _ASSIGNMENT.fullmatch(word).groups()
                for v in _expansions(value, params_options, zero, options) or [[UNKNOWN]]:
                    maybe(key, ''.join(v))
            continue
        head = rest[0]
        if head in _SETTERS:
            for word in rest[1:]:
                match = _ASSIGNMENT.fullmatch(word)
                if match:
                    for v in _expansions(match.group(2), params_options, zero, options) or [[UNKNOWN]]:
                        maybe(match.group(1), ''.join(v))
        elif head in _READERS or (head == 'printf' and '-v' in rest):
            names = [w for w in rest[1:] if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', w)]
            for name in (names[1:] if head == 'getopts' else names) or ['REPLY']:
                maybe(name, UNKNOWN)
        elif head == 'unset':
            for name in rest[1:]:
                maybe(name, '')
        elif head == 'shift':
            count = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else 1
            params_options += [p[count:] for p in params_options if p[count:] not in params_options]
        elif head == 'set' and '--' in rest:
            new = rest[rest.index('--') + 1:]
            if new not in params_options:
                params_options.append(new)
        elif head == 'cd':
            target = rest[1] if len(rest) > 1 else _text(start_env.get('HOME', '/'))
            for v in _expansions(target, params_options, zero, options) or [[UNKNOWN]]:
                folder = ''.join(v)
                if folder.startswith('~'):
                    folder = _text(start_env.get('HOME', '~')) + folder[1:]
                if UNKNOWN in folder or _UNRESOLVED.search(folder):
                    return 'shell', 'cd to a folder the guard cannot tell: ' + ' '.join(words)[:120]
                for base in list(folders):
                    if _join(base, folder) not in folders:
                        folders.append(_join(base, folder))
    if len(params_options) * len(folders) > _COMBINATIONS:
        return 'shell', 'a script whose arguments and folders the guard cannot follow'

    for start, words in commands:
        prefix = []
        while words[len(prefix):] and _ASSIGNMENT.fullmatch(words[len(prefix)]):
            prefix.append(words[len(prefix)])
        rest = words[len(prefix):]
        if not rest:
            continue
        local = {k: list(v) for k, v in options.items()}
        for word in prefix:                       # VAR=value cmd: the value holds for this command
            key, value = _ASSIGNMENT.fullmatch(word).groups()
            local[key] = [''.join(v) for v in _expansions(value, params_options, zero, options) or [[UNKNOWN]]]
        found = _judge(rest, local, params_options, zero, folders, functions, start, depth, allowed)
        if found:
            return found
    return None


def _judge(words, options, params_options, zero, folders, functions, start, depth, allowed):
    """One script command under every combination of its words' possible values, its PATH and its folder."""
    per_word = [_expansions(w, params_options, zero, options) for w in words]
    if any(p is None for p in per_word):
        return 'shell', 'a command with more possible values than the guard follows: ' + ' '.join(words)[:120]
    candidates = []
    for choice in itertools.product(*per_word):
        candidates.append([x for part in choice for x in part])
        if len(candidates) > _COMBINATIONS:
            return 'shell', 'a command with more possible values than the guard follows: ' + ' '.join(words)[:120]
    paths = options.get('PATH', [_text(_environ.get('PATH', os.defpath))])
    for argv in candidates:
        if not argv:
            continue
        head = argv[0]
        if head.startswith('~'):
            head = argv[0] = _text((options.get('HOME') or ['~'])[0]) + head[1:]
        if UNKNOWN in head or (head not in ('[', '[[') and (_UNRESOLVED.search(head) or _BRACES.search(head))):
            return 'shell', 'a command the guard cannot tell before the shell runs it: ' + ' '.join(words)[:120]
        if head in _REFUSED_BUILTINS or (head == 'alias' and len(argv) > 1):
            return 'shell', head + ' changes what a command name runs: ' + ' '.join(words)[:120]
        if head in functions and functions[head][0] < start:
            body = functions[head][1]
            names = sorted({m.group(2) or m.group(5) for m in _EXPANSION.finditer(body)} & set(options))
            combos = list(itertools.islice(itertools.product(*(options[n] for n in names)), _COMBINATIONS + 1))
            if len(combos) > _COMBINATIONS:
                return 'shell', 'a function whose variables have more values than the guard follows: ' + head
            for values in combos:
                env = {k: v[0] for k, v in options.items()}
                env.update(zip(names, values))
                for cwd in folders:
                    found = _script(body, argv[1:], zero, env, cwd, depth + 1, allowed)
                    if found:
                        return found
            continue
        if head in ('cd', 'unset', 'shift', 'set', *_SETTERS, *_READERS):
            continue
        launched = head not in ('eval', '.', 'source', 'trap') and '\0' not in head and depth < 12 and b'PATH' not in options
        for cwd in folders:
            for path in paths:
                if launched:
                    found, kind = _settled(argv, path, cwd, allowed)
                    if found:
                        return found
                    if kind is None:
                        continue
                env = {k: v[0] for k, v in options.items()}
                env['PATH'] = path
                if head == 'eval':
                    found = _script(' '.join(argv[1:]), params_options[0], zero, env, cwd, depth + 1, allowed)
                elif head == 'trap' and len(argv) > 1:
                    found = _script(argv[1], params_options[0], zero, env, cwd, depth + 1, allowed)
                elif head in ('.', 'source') and len(argv) > 1:
                    found = _sourced(argv[1], argv[2:] or params_options[0], env, cwd, depth, allowed)
                else:
                    found = check_launch(argv, env, cwd, True, depth + 1, allowed)
                if found:
                    return found
    return None


def _sourced(path, params, env, cwd, depth, allowed):
    """A script file a shell runs or sources: installed OS code is refused; otherwise its text is scanned."""
    base = _base(cwd)
    if installed_ce(path, base):
        return 'installed OS', 'a shell runs the installed OS script ' + path[:120]
    text = _read(path if _isabs(path) else _join(base, path))
    if text is None:
        return None if not native_path(path, base) else ('shell', 'a script the guard cannot read: ' + path[:120])
    return _script(text, params, path, env, cwd, depth + 1, allowed)


def _shell(rest, env, cwd, depth, allowed):
    """A shell's launch: its -c script (or script file), with the arguments it is handed bound to "$0", "$@" and
    "$N". `sh -n` and `-o noexec` only read the script."""
    script, positional, command, noexec, i = None, [], False, False, 0
    while i < len(rest):
        w = rest[i]
        if w == '--' or not w.startswith(('-', '+')) or w in ('-', '+'):
            words = rest[i + 1:] if w == '--' else rest[i:]
            script, positional = (words[0], words[1:]) if command and words else (None, words)
            break
        if w.startswith('--'):
            i += 2 if w in ('--rcfile', '--init-file') else 1
            continue
        flags, value = w[1:], w[-1] in 'oO'
        if 'n' in flags:
            noexec = w[0] == '-'                       # -n reads only, +n runs again: the last one counts
        if value and rest[i + 1:i + 2] == ['noexec']:
            noexec = w[0] == '-'
        command = command or (w[0] == '-' and 'c' in flags)
        i += 2 if value else 1
    if noexec:
        return None
    if script is not None:
        found = _script(script, positional[1:], positional[0] if positional else 'sh', env, cwd, depth + 1, allowed)
        if found:
            return found
    elif positional:
        found = _sourced(positional[0], positional[1:], env, cwd, depth, allowed)
        if found:
            return found
    for word in positional:
        if '/' in word and (installed_ce(word, _base(cwd)) or (_basename(word) in GUARDED - allowed and native_path(word))):
            return _basename(word), 'shell is handed ' + word[:160]
    return None


# ---------- sockets, names and libraries ----------

def _loopback(host) -> bool:
    if host in ('', 'localhost', 'localhost.localdomain', 'ip6-localhost'):
        return True
    try:
        address = ipaddress.ip_address(host.split('%', 1)[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def check_socket(family, address):
    """What connecting or sending to `address` would reach: (port, detail) or None."""
    if family == socket.AF_UNIX:
        if isinstance(address, (str, bytes, os.PathLike)):
            path = os.fsdecode(address)
            if not path or path.startswith('\0'):
                return None
            canonical = real(path)
            if not _under(canonical, fake_roots()) and _under(canonical, SOCKET_ROOTS):
                return 'unix socket', canonical
        return None
    if family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) and len(address) >= 2:
        host, port = address[0], address[1]
        host = os.fsdecode(host) if isinstance(host, bytes) else str(host)
        if not _loopback(host):
            return 'network', host + ':' + str(port)
        if isinstance(port, int) and _ce_port(host, port):
            return 'OS loopback port', host + ':' + str(port)
    return None


def check_name(host):
    """Whether resolving `host` would ask a name server: (port, detail) or None. Loopback names and IP literals are
    answered locally."""
    if host is None:
        return None
    host = os.fsdecode(host) if isinstance(host, bytes) else str(host)
    if _loopback(host):
        return None
    try:
        ipaddress.ip_address(host.split('%', 1)[0])
        return None           # an address literal: no name server is asked (connecting to it is checked)
    except ValueError:
        return 'network', 'DNS lookup of ' + host[:120]


def check_url(url):
    """What urlopen of `url` would reach: (port, detail) or None. Only a loopback server is a test's own."""
    target = url.full_url if hasattr(url, 'full_url') else _text(url)
    try:
        parts = urllib.parse.urlsplit(target)
        host, port = parts.hostname, parts.port
    except ValueError:
        return 'network', 'urlopen of ' + target[:120]
    if host not in ('127.0.0.1', 'localhost', '::1'):
        return 'network', 'urlopen of ' + target[:120]
    if port is not None and _ce_port(host, port):
        return 'OS loopback port', 'urlopen of ' + target[:120]
    return None


def check_library(name):
    """Whether loading `name` through ctypes reaches the system bus, polkit or a key store: (port, detail) or None.
    A library the test supplies from its own folder is allowed."""
    if name is None:
        return None
    text = _text(name)
    if '/' in text:
        if not native_path(text):
            return None       # a library the test supplies from its own folder
        names = (_basename(text), _basename(real(text)))
    else:
        names = (text,)
    if not any(n.startswith(SYSTEM_LIBRARIES) for n in names):
        return None
    return 'system library', 'loads ' + text[:120] + ' through ctypes'


def check_file(path, dir_fd=None):
    """Whether opening `path` reaches one of this machine's guarded live runtime files: (port, detail) or None."""
    if isinstance(path, int) or not isinstance(path, (str, bytes, os.PathLike)):
        return None
    text = _text(path)
    if not text:
        return None
    base = None
    if dir_fd is not None and not _isabs(text):
        try:
            base = _readlink('/proc/self/fd/' + str(dir_fd)).removesuffix(' (deleted)')
        except (OSError, ValueError):
            base = None
    canonical = real(text, base)
    if not _under(canonical, fake_roots()) and _under(canonical, HOST_FILE_ROOTS):
        return 'host file', canonical
    return None


def _pod_state_roots(owner_home):
    """Capture the host roots before tests change HOME or either Pod state override."""
    homes = {owner_home, pathlib.Path.home()}
    try:
        homes.add(pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir))
    except KeyError:
        pass
    roots = {home / '.local/state/pod' for home in homes}
    for name, suffix in (('POD_STATE_HOME', ''), ('XDG_STATE_HOME', 'pod')):
        override = _environ.get(name, '')
        if _isabs(override):
            roots.add(pathlib.Path(override) / suffix)
    return tuple(sorted({str(path) for path in roots} | {real(path) for path in roots}))


def _check_pod_write(path, dir_fd=None, *, follow=True):
    if isinstance(path, int):
        path = '/proc/self/fd/' + str(path)
    elif not isinstance(path, (str, bytes, os.PathLike)):
        return None
    path = _text(path)
    if not path:
        return None
    if not _isabs(path):
        try:
            base = _readlink('/proc/self/fd/' + str(dir_fd)) if dir_fd is not None and dir_fd >= 0 else _getcwd()
        except OSError:
            return None  # An invalid descriptor cannot address a directory.
        path = _join(base, path)
    lexical = os.path.normpath(path)
    if _under(lexical, _POD_STATE_ROOTS):
        return 'live Pod state', lexical
    # An unlink or rename of a fixture symlink changes its directory entry, not its target.
    entry = path.rstrip('/')
    canonical = real(path) if follow else _join(real(_dirname(entry)), _basename(entry))
    if _under(canonical, _POD_STATE_ROOTS):
        return 'live Pod state', canonical
    return None


def _audit_pod_write(event, args):
    if event == 'open':
        if args[2] & _WRITE_OPEN:
            _guard(_check_pod_write(args[0]))
        return
    for path_arg, fd_arg in _POD_MUTATIONS.get(event, ()):
        _guard(_check_pod_write(args[path_arg], args[fd_arg] if fd_arg is not None else None,
                                follow=event not in _POD_ENTRY_MUTATIONS))


# ---------- naming and recording a hit ----------

#: Generic launch helpers: a port is named after the OS function that called them.
_HELPERS = frozenset(('ce_core.run', 'ce_core.capture'))


def _kit_chain(frame):
    chain = []
    while frame is not None and len(chain) < 4:
        name = frame.f_code.co_filename
        if name.startswith(KIT):
            module = name[len(KIT):]
            module = module[len('lib/'):] if module.startswith('lib/') else _basename(module)
            module = module[:-3] if module.endswith('.py') else module
            chain.append(module.replace('/', '.').removesuffix('.__init__') + '.' + frame.f_code.co_qualname)
        frame = frame.f_back
    return chain


def _test_name(frame):
    if _state['test']:
        return _state['test']
    while frame is not None:
        name = frame.f_code.co_filename
        if name.startswith(TESTS) and _basename(name).startswith('test_'):
            return pathlib.Path(name).stem + '.' + frame.f_code.co_qualname + ' (outside a running test)'
        frame = frame.f_back
    return '(outside any test)'


def hit(kind, detail):
    """Record a hit and raise DefaultNativePortCalled for it."""
    frame = sys._getframe(2)
    chain = _kit_chain(frame)
    named = [f for f in chain if f not in _HELPERS]
    port = named[0] + ' -> ' + kind if named else kind
    if chain:
        detail = detail + '; via ' + ' <- '.join(chain)
    test = _test_name(frame)
    row = {'port': port, 'detail': detail[:600], 'test': test, 'pid': os.getpid()}
    with _lock:
        HITS.append(row)
    path = _state['hits_file']
    if path:
        try:
            fd = _open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                _write(fd, (_dumps(row, sort_keys=True) + '\n').encode())
            finally:
                _close(fd)
        except OSError:
            pass
    raise DefaultNativePortCalled(port, detail[:600], test)


#: Read once: a test may change its environment, but not leave the guard.
_HIDDEN = landlock.HIDDEN_ENV in os.environ


def _launch(words, env, cwd, search=True):
    _asked.answers = {}
    try:
        found = check_launch(words, env, cwd, search)
    finally:
        _asked.answers = None
    if found:
        hit(found[0], found[1])
    if _HIDDEN and words and os.path.basename(words[0]) == 'unshare' and _private_mounts(words[1:]):
        hit('mount', 'a mount namespace cannot mount here: add the module to MOUNTING_MODULES in tools/run-tests.py')


def _guard(found):
    if found:
        hit(found[0], found[1])


# ---------- the patched entry points ----------

def _popen_init(self, args, *rest, **kwargs):
    names = ('bufsize', 'executable', 'stdin', 'stdout', 'stderr', 'preexec_fn', 'close_fds', 'shell', 'cwd', 'env')
    given = dict(zip(names, rest), **kwargs)
    executable, shell, cwd, env = (given.get(k) for k in ('executable', 'shell', 'cwd', 'env'))
    if isinstance(args, (str, bytes, os.PathLike)):
        words = ['/bin/sh', '-c', _text(args)] if shell else [_text(args)]
    else:
        words = [_text(a) for a in args]
        if shell:
            words = ['/bin/sh', '-c', *words]
    if executable is not None and words:
        words = [_text(executable), *words[1:]]
    cwd = _text(cwd) if cwd is not None else None
    _launch(words, env, cwd)
    return _real['popen'](self, args, *rest, **kwargs)


def _execv(path, args):
    if isinstance(path, (str, bytes, os.PathLike)):
        _launch([_text(path), *list(args)[1:]], None, None, search=False)
    return _real['execv'](path, args)


def _execve(path, args, env):
    target = path
    if isinstance(path, int):
        # An executable file descriptor (fexecve): judge the file it names, refuse one the guard cannot name, and hand
        # the backend the descriptor itself.
        try:
            target = _readlink('/proc/self/fd/' + str(path)).removesuffix(' (deleted)')
        except (OSError, ValueError):
            hit('exec', 'execve of file descriptor ' + str(path) + ', whose program the guard cannot tell')
    if isinstance(target, (str, bytes, os.PathLike)):
        _launch([_text(target), *list(args)[1:]], env, None, search=False)
    return _real['execve'](path, args, env)


def _posix_spawn(path, argv, env, *args, **kwargs):
    _launch([_text(path), *list(argv)[1:]], env, None, search=False)
    return _real['posix_spawn'](path, argv, env, *args, **kwargs)


def _posix_spawnp(path, argv, env, *args, **kwargs):
    _launch([_text(path), *list(argv)[1:]], env, None)
    return _real['posix_spawnp'](path, argv, env, *args, **kwargs)


def _system(command):
    _launch(['/bin/sh', '-c', _text(command)], None, None)
    return _real['system'](command)


def _connect(sock, address):
    _guard(check_socket(sock.family, address))
    return _real['connect'](sock, address)


def _connect_ex(sock, address):
    _guard(check_socket(sock.family, address))
    return _real['connect_ex'](sock, address)


def _sendto(sock, data, *args):
    if args:
        _guard(check_socket(sock.family, args[-1]))
    return _real['sendto'](sock, data, *args)


def _getaddrinfo(host, *args, **kwargs):
    _guard(check_name(host))
    return _real['getaddrinfo'](host, *args, **kwargs)


def _gethostbyname(host):
    _guard(check_name(host))
    return _real['gethostbyname'](host)


def _gethostbyname_ex(host):
    _guard(check_name(host))
    return _real['gethostbyname_ex'](host)


def _urlopen(url, *args, **kwargs):
    _guard(check_url(url))
    return _real['urlopen'](url, *args, **kwargs)


def _cdll_init(self, name, *args, **kwargs):
    _guard(check_library(name))
    return _real['cdll'](self, name, *args, **kwargs)


def _absent(path, refusal):
    """The error for a refused open. An installed OS file that landlock.py keeps from the tests is not there for
    them, as on a computer without OS; every other refusal stays what it is."""
    if isinstance(path, (str, bytes, os.PathLike)):
        name = os.path.abspath(os.fsdecode(path))
        if any(name == folder or name.startswith(folder + '/') for folder in landlock.INSTALLED):
            return FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    return refusal


def _open_file(file, *args, **kwargs):
    _guard(check_file(file))
    try:
        return _real['open'](file, *args, **kwargs)
    except PermissionError as refusal:
        raise _absent(file, refusal)


def _os_open(path, flags, *args, **kwargs):
    dir_fd = kwargs.get('dir_fd')
    _guard(check_file(path, dir_fd=dir_fd))
    # CPython's open audit event does not carry dir_fd.
    if dir_fd is not None and flags & _WRITE_OPEN:
        _guard(_check_pod_write(path, dir_fd))
    try:
        return _real['os_open'](path, flags, *args, **kwargs)
    except PermissionError as refusal:
        raise refusal if dir_fd is not None else _absent(path, refusal)


def _run(test, result=None):
    """unittest.TestCase.run, naming the running test and failing it when it hit a port that its code caught."""
    previous, mark = _state['test'], len(HITS)
    _state['test'] = test.id()
    test.addCleanup(_fail_on_hits, test, mark, result)
    try:
        return _real['run'](test, result)
    finally:
        _state['test'] = previous


def _fail_on_hits(test, mark, result):
    rows = HITS[mark:]
    if not rows:
        return
    if result is not None and any(t is test and 'DefaultNativePortCalled' in text
                                  for t, text in [*result.failures, *result.errors]):
        return
    first = rows[0]
    raise DefaultNativePortCalled(first['port'], str(len(rows)) + ' hit(s), caught by the code under test; first: '
                                  + first['detail'], test.id())


def ce_accounts(owner):
    """(users, groups) OS creates on an installed machine and a CI runner lacks: the kit/templates/*.sysusers
    entries rendered for every registered browser instance (a user also gets its own group), and the owner's
    group. An unresolved NAME refuses guard arming, before any unit can run with incomplete account coverage."""
    import ce_browser_instances as instances
    users, groups = set(), {owner}
    for path in sorted((ROOT / 'kit/templates').glob('*.sysusers')):
        source = path.read_text()
        bindings = (instance.placeholders() for instance in instances.INSTANCES.values()) if (
            path.name == instances.TEMPLATE_PREFIX + '.sysusers') else ({},)
        for placeholders in bindings:
            rendered = source
            for key, value in placeholders.items():
                rendered = rendered.replace(key, value)
            for line in rendered.splitlines():
                parts = line.split()
                if len(parts) < 2 or parts[0].startswith('#'):
                    continue
                if '@' in parts[1]:
                    raise ValueError('unresolved sysusers name in ' + path.name + ': ' + parts[1])
                if parts[0] in ('u', 'g'):
                    groups.add(parts[1])
                    if parts[0] == 'u':
                        users.add(parts[1])
    return frozenset(users), frozenset(groups)


def _getpwnam(name):
    if name in _CE['users']:
        raise KeyError("getpwnam(): name not found: '" + str(name) + "' (an OS account: tests must patch it)")
    return _real['getpwnam'](name)


def _getgrnam(name):
    if name in _CE['groups']:
        raise KeyError("getgrnam(): name not found: '" + str(name) + "' (an OS group: tests must patch it)")
    return _real['getgrnam'](name)


def install(core):
    """Arm the guard in this process. `core` is ce_core, for OS's installed paths and fixed ports."""
    global _POD_STATE_ROOTS
    if _state['armed']:
        return
    _POD_STATE_ROOTS = _pod_state_roots(core.HOME)
    _CE['installed'] = real(str(core.INSTALLED))
    _CE['bindir'] = real(str(core.BINDIR))
    _TCP['ports'] = frozenset((core.ORCA_PORT, core.RELAY_PORT, core.VIEWER_TLS_ADDRESS[1]))
    _TCP['ranges'] = (tuple(core.PREVIEW_PORTS),)
    _CE['users'], _CE['groups'] = ce_accounts(core.OWNER)
    # This checkout's own git folders (for a linked worktree they sit in its main checkout) are the source under test.
    _CE['checkout_git'] = tuple(real(f) for f in (_git_dir(str(ROOT), {}) or ()))
    _state['hits_file'] = _environ.get(HITS_ENV) or None
    _state['temp'] = None
    temp_roots()
    _real.update(popen=subprocess.Popen.__init__, execv=os.execv, execve=os.execve, posix_spawn=os.posix_spawn,
                 posix_spawnp=os.posix_spawnp, system=os.system, connect=socket.socket.connect,
                 connect_ex=socket.socket.connect_ex, sendto=socket.socket.sendto, run=unittest.TestCase.run,
                 getpwnam=pwd.getpwnam, getgrnam=grp.getgrnam, getaddrinfo=socket.getaddrinfo,
                 gethostbyname=socket.gethostbyname, gethostbyname_ex=socket.gethostbyname_ex,
                 urlopen=urllib.request.urlopen, cdll=ctypes.CDLL.__init__,
                 open=builtins.open, os_open=os.open)
    pwd.getpwnam, grp.getgrnam = _getpwnam, _getgrnam
    subprocess.Popen.__init__ = _popen_init
    os.execv, os.execve, os.posix_spawn, os.posix_spawnp, os.system = (_execv, _execve, _posix_spawn,
                                                                       _posix_spawnp, _system)
    socket.socket.connect, socket.socket.connect_ex, socket.socket.sendto = _connect, _connect_ex, _sendto
    socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex = (_getaddrinfo, _gethostbyname,
                                                                         _gethostbyname_ex)
    urllib.request.urlopen = _urlopen
    ctypes.CDLL.__init__ = _cdll_init
    builtins.open = io.open = _open_file
    os.open = _os_open
    unittest.TestCase.run = _run
    sys.addaudithook(_audit_pod_write)
    _state['armed'] = True
