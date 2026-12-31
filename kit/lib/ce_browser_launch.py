"""OM Browser's unit main processes: the display, the session bus and key store, and the browser
with its CDP bridge. Standard library only; every unit runs it with python3 -I.

    ce-browser-launch display   ce-browser-display.service: TigerVNC Xvnc on DISPLAY, and openbox
    ce-browser-launch session   ce-browser-session.service: a private session bus and gnome-keyring
    ce-browser-launch browser   ce-browser.service: preflight, Chromium on a debugging pipe, the bridge

Each tells systemd it is ready (Type=notify) only once what it runs answers, supervises its
children, exits 0 after a deliberate stop (SIGTERM) and EXIT_FAILED when a child ends on its own,
so Restart=on-failure brings back a crash and never a stop. A refusal exits with its own code
(REFUSALS), which the units list in RestartPreventExitStatus=: restarting cannot fix it. A profile
that cannot be proved unused exits EXIT_PROFILE_UNKNOWN (RETRIED), outside that list, so the unit
retries it within its start limit; as the profile-check ExecCondition=, 255 is a failure, not a skip.

The browser runs /usr/lib/chromium/chromium directly, never the /usr/bin/chromium wrapper, whose
flag files are user-writable. Its argv is built here from constants and the root-owned settings
file, its environment from nothing, so nothing a same-uid process can write adds a switch.
`--remote-debugging-pipe` opens no port: Chromium reads commands from fd 3 and writes answers to
fd 4, NUL-delimited JSON, and the Bridge serves that pipe as a WebSocket on CDP_SOCKET to ONE
client at a time. Because the pipe is one long connection, Chromium never cleans up after a client
that goes away (qualification Q1), so the bridge does: it detaches every session the client left
attached and resets what a client can leave switched on browser-wide.
"""
from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import pwd
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import ce_ws
import ce_browser_download_cap as download_cap
import ce_browser_instances as instances
import ce_settings

VIEWER_NAME = ce_settings.viewer_name()

OWNER = 'j3w1'
HOME = Path('/home') / OWNER
#: The private runtime folder: root:ce-browser 2770, no access for others. Only the OM Browser units
#: carry the group, so nothing else (owner logins, Orca, Hermes) can open what is in it.
RUNTIME = instances.MAIN.runtime
DISPLAY = instances.MAIN.display
XAUTH = RUNTIME / 'xauth'
#: The X server's socket folder, bound onto /tmp/.X11-unix in each unit (PrivateTmp hides the real one).
X11_DIR = RUNTIME / 'X11'
VNC_SOCKET = RUNTIME / 'vnc.sock'
CDP_SOCKET = RUNTIME / 'cdp.sock'
BUS_SOCKET = RUNTIME / 'bus'
XDG_RUNTIME = RUNTIME / 'runtime'
DATA = instances.MAIN.data
PROFILE = DATA / 'profiles' / OWNER
SESSION = DATA / 'session'
STATE = instances.MAIN.state
DOWNLOADS = instances.MAIN.downloads
MARKER = '.ce-browser-profile'
CHROMIUM = Path('/usr/lib/chromium/chromium')
XVNC = Path('/usr/bin/Xvnc')
OPENBOX = Path('/usr/bin/openbox')
DBUS_DAEMON = Path('/usr/bin/dbus-daemon')
KEYRING_DAEMON = Path('/usr/bin/gnome-keyring-daemon')
BUSCTL = Path('/usr/bin/busctl')
KIT = Path(__file__).resolve().parents[1]
BUS_CONFIG = KIT / 'templates/ce-browser-bus.conf'
OPENBOX_CONFIG = KIT / 'templates/ce-browser-openbox.xml'
#: Root-owned launcher settings (setup writes the default). Absent means the default.
SETTINGS = instances.MAIN.settings
DEFAULT_SETTINGS = {'schema': 1, 'extension': None, 'native_host': None}
PASSWORD_MANAGER_EXTENSION = Path('/usr/local/lib/ce-dev/browser/extension')
#: Where a configured native-messaging host's manifest must be: root-managed, never in the profile.
NATIVE_HOSTS = Path('/etc/chromium/native-messaging-hosts')
#: OM Browser's managed Chromium policy (kit/templates/chromium-policy-ce-browser.json) where this process sees it:
#: every release stages it in a CE folder (ce_install.BROWSER_POLICY), and ce-browser.service alone binds that folder
#: read-only onto Chromium's managed-policy folder, so the policy applies to OM Browser's Chromium only and is the only
#: managed policy it reads. Without it Chromium prefers a native-messaging manifest in the profile's own
#: NativeMessagingHosts folder, which the owner's account (and a page that changes the download folder) can write,
#: over the root-owned one above, and the desktop reaches local files and unpacked loads.
CHROMIUM_POLICY = Path('/etc/chromium/policies/managed/ce-browser.json')
#: What the policy must set: user-level native hosts off, and no clicking through a certificate error by default
#: (PES #149 R12 c: only the broker's one-host window allows it, while the controller applies an accepted exception).
REQUIRED_POLICY = {'NativeMessagingUserLevelHosts': False, 'SSLErrorOverrideAllowed': False}
#: Keys OM Browser's own policy never sets: the per-host override list belongs to the window file alone (it would open
#: those hosts for good, and Chromium takes one file's list, not both).
FORBIDDEN_POLICY = ('SSLErrorOverrideAllowedForOrigins',)
#: The certificate policy window the secrets broker writes beside the policy (ce_pm_api.CERT_WINDOW_FILE, bound with
#: the folder), and the one key it may hold, for at most one host.
CERT_WINDOW_NAME = 'ce-cert-window.json'
CERT_WINDOW_KEY = 'SSLErrorOverrideAllowedForOrigins'
#: How long the broker keeps a window open (ce_pm_api.CERT_WINDOW_S), and the grace past it that
#: ce-browser-cert-window.service has to close one: a window holding a host for longer stops the start (PR B review B6).
CERT_WINDOW_S = 60
CERT_WINDOW_GRACE = 15
CERT_WINDOW_CLOCK_SKEW = 5             # a future mtime past this grace is expired, as in ce_password_manager
#: And what its URLBlocklist must hold: the remote-inspection page and the extensions page, where
#: Load unpacked, file access and the developerPrivate API live. Developer mode itself stays on, as setup seeds it:
#: off (ExtensionDeveloperModeSettings), Chromium disables for good an unpacked extension that reloads itself.
#: Agents load theirs over CDP, which none of this stops. And the CE extension's own pages, and the worker list that
#: inspects its service worker: the extension's contexts receive every password a page submits, so no DevTools (which
#: stays) may run code in them (FINALB-3). The extension pattern names the host alone: a URLBlocklist path is a literal
#: prefix, so ".../*" would block nothing. The leading dot on the private site entry excludes subdomains.
REQUIRED_BLOCKED = (('.' + VIEWER_NAME,) if VIEWER_NAME else ()) + (
    'file://*', 'chrome://inspect', 'chrome://extensions',
    'chrome-extension://mknacpmbegbabgjfeficomijcpacbidb', 'chrome://serviceworker-internals',
)
#: The folder in the profile where Chromium looks for user-level native-messaging hosts.
USER_HOSTS = 'NativeMessagingHosts'
GEOMETRY = instances.MAIN.geometry
#: The systemd credential the session unit loads (LoadCredentialEncrypted=keyring:...).
CREDENTIAL = 'keyring'

EXIT_FAILED = 1
EXIT_SETTINGS, EXIT_PROFILE_MISSING, EXIT_NOT_CE_PROFILE, EXIT_PROFILE_IN_USE = 10, 11, 12, 13
EXIT_DOWNGRADE, EXIT_KEYSTORE, EXIT_EXTENSION, EXIT_PROGRAM, EXIT_ROLLBACK = 14, 15, 16, 17, 18
#: The profile could not be proved unused. Outside RestartPreventExitStatus=10-18, so Restart=on-failure
#: retries it within the unit's start limit; as an ExecCondition= exit, 255 is a failure, never a skip.
EXIT_PROFILE_UNKNOWN = 255
REFUSALS = {EXIT_SETTINGS: 'settings', EXIT_PROFILE_MISSING: 'profile-missing', EXIT_NOT_CE_PROFILE: 'not-ce-profile',
            EXIT_PROFILE_IN_USE: 'profile-in-use', EXIT_DOWNGRADE: 'downgrade', EXIT_KEYSTORE: 'keystore',
            EXIT_EXTENSION: 'extension', EXIT_PROGRAM: 'program', EXIT_ROLLBACK: 'rollback-copy'}
#: Refusals a later start can resolve: never in RestartPreventExitStatus=.
RETRIED = {EXIT_PROFILE_UNKNOWN: 'profile-unknown'}

START_TIMEOUT = 60       # Chromium answering Browser.getVersion on a cold start
CLOSE_GRACE = 20         # Browser.close: Chromium saves the session and exits
TERM_GRACE = 10          # then SIGTERM, then SIGKILL (the unit's TimeoutStopSec covers all three)
#: Command ids the bridge uses for its own requests; clients count up from 1. An answer to one is never
#: relayed, even when it arrives late, after the next client connected.
BRIDGE_IDS = 2_000_000_000
CLEANUP_TIMEOUT = 5.0    # each cleanup command; the browser session answers even while a dialog blocks a page
VERSION = re.compile(r'(\d+)\.(\d+)\.(\d+)\.(\d+)')
PROC = Path('/proc')
CGROUP = Path('/sys/fs/cgroup')
# A PID-1 reaper must not steal wait statuses from synchronous helpers running in a thread.
HELPER_WAIT = threading.Lock()


def paths(instance=None):
    """One invocation's bindings. Main keeps its public constants and fixture injection points."""
    instance = instances.resolve(instance)
    if instance == instances.MAIN:
        return sys.modules[__name__]
    return types.SimpleNamespace(**instance.launcher_paths())


def rendered_config(template, name):
    """Render a kit config into this unit's private runtime, without changing the shared kit."""
    target = paths().XDG_RUNTIME / name
    write_private(target, instances.render(template.read_text(), instances.current()).encode())
    return target


class Refusal(Exception):
    """A start this launcher refuses; `code` is its exit code (one of REFUSALS)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def log(text: str):
    print(text, file=sys.stderr, flush=True)


def refused(refusal: Refusal) -> int:
    log('<3>' + instances.current().title + ' REFUSED to start (' + {**REFUSALS, **RETRIED}.get(refusal.code, 'refusal') + ', exit '
        + str(refusal.code) + '): ' + str(refusal))
    return refusal.code


def notify(text: str) -> bool:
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


# ---------- settings ----------

def _root_owned(path: Path, trusted_uid: int, *, chain=True) -> bool:
    """The path (and, with chain, every folder above it) belongs to trusted_uid and nobody else can write it."""
    p = Path(os.path.abspath(path))
    for part in [p] + (list(p.parents) if chain else []):
        try:
            st = os.lstat(part)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or st.st_uid != trusted_uid or st.st_mode & 0o022:
            return False
    return True


NATIVE_NAME = re.compile(r'[a-z0-9_]+(?:\.[a-z0-9_]+)*\Z')


def default_settings() -> dict:
    return dict(DEFAULT_SETTINGS)


def read_settings(path=None, *, trusted_uid=0) -> dict:
    """The launcher settings: `extension`, the CE extension folder Chromium loads with --load-extension
    (None until the extension ships), and `native_host`, the name of its native-messaging host (None
    likewise).
    The file must be root's alone; absent, the defaults apply."""
    defaults = default_settings()
    path = Path(path or paths().SETTINGS)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return defaults
    except OSError as error:
        raise Refusal(EXIT_SETTINGS, str(path) + ' cannot be read (' + error.strerror + ').') from None
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != trusted_uid or st.st_mode & 0o022:
            raise Refusal(EXIT_SETTINGS, str(path) + ' must be a regular file that only root can write.')
        try:
            data = json.loads(f.read(65536))
        except ValueError:
            raise Refusal(EXIT_SETTINGS, str(path) + ' is not JSON.') from None
    allowed = set(defaults) | ({'phones'} if instances.current() == instances.MAIN else set())
    if not isinstance(data, dict) or data.get('schema') != 1 or set(data) - allowed:
        raise Refusal(EXIT_SETTINGS, str(path) + ' is not schema 1 with only the keys '
                      + ', '.join(sorted(allowed)) + '.')
    settings = dict(defaults, **data)
    ext = settings['extension']
    if ext is not None and (not isinstance(ext, str) or not ext.startswith('/') or os.path.normpath(ext) != ext
                            or any(c in ext for c in ',\0\n')):
        raise Refusal(EXIT_SETTINGS, 'extension must be null or a normalized absolute folder path without commas.')
    host = settings['native_host']
    if host is not None and (not isinstance(host, str) or not NATIVE_NAME.fullmatch(host)):
        raise Refusal(EXIT_SETTINGS, 'native_host must be null or a native-messaging host name (a.b_c).')
    return settings


# ---------- preflight ----------

def parse_version(text) -> tuple | None:
    m = VERSION.search(text or '')
    return tuple(int(x) for x in m.groups()) if m else None


def version_text(version) -> str:
    return '.'.join(str(x) for x in version) if version else 'unknown'


def chromium_version(binary=None) -> tuple:
    """The installed Chromium's own version (`chromium --version`), or Refusal(EXIT_PROGRAM)."""
    binary = Path(binary or CHROMIUM)
    if not binary.is_file():
        raise Refusal(EXIT_PROGRAM, str(binary) + ' is missing: install chromium (sudo omctl host update apply '
                      '--missing).')
    try:
        with HELPER_WAIT:
            out = subprocess.run([str(binary), '--version'], env=chromium_env(), stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refusal(EXIT_PROGRAM, str(binary) + ' --version failed: ' + type(error).__name__) from None
    version = parse_version(out)
    if version is None:
        raise Refusal(EXIT_PROGRAM, str(binary) + ' --version printed no version.')
    return version


def last_version(profile=None, *, strict=False) -> tuple | None:
    """The Chromium version that last ran the profile (its `Last Version` file); None before the first run."""
    path = Path(profile or paths().PROFILE) / 'Last Version'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        why = 'cannot be read (' + (error.strerror or type(error).__name__) + ')'
    else:
        try:
            with os.fdopen(fd, 'rb') as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    why = 'is not a regular file'
                else:
                    version = parse_version(f.read(64).decode('utf-8'))
                    if version is not None:
                        return version
                    why = 'holds no Chromium version'
        except (OSError, UnicodeDecodeError) as error:
            why = 'cannot be read (' + (getattr(error, 'strerror', None) or type(error).__name__) + ')'
    if strict:
        raise Refusal(EXIT_DOWNGRADE, 'the profile\'s Last Version file (' + str(path) + ') ' + why
                      + '; Chromium cannot check whether this is an upgrade or a downgrade.')
    return None


def read_marker(profile=None) -> dict | None:
    """The CE marker setup writes into the profile, or None when it is missing or not CE's."""
    try:
        data = json.loads((Path(profile or paths().PROFILE) / MARKER).read_text()[:4096])
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if isinstance(data, dict) and data.get('schema') == 1 and data.get('kind') == 'ce-browser-profile' \
            and data.get('profile') == OWNER:
        return data
    return None


PF_KTHREAD = 0x00200000                 # include/linux/sched.h: the task is a kernel thread


def _present(path) -> bool | None:
    """Whether a /proc entry is there: False only for a positive ENOENT, None when it cannot be told."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def _proc_view_problem() -> str | None:
    """Why absence from the observer's /proc proves nothing, or None when that view is complete.

    The procfs instance is the one serving the observer's own entry (PROC/self), found in its own
    mountinfo by device: a hidepid option other than 0/off can omit other users' processes from both
    listing and lookup, so a missing entry there is not a missing process.
    """
    try:
        device = (PROC / 'self').stat().st_dev
        lines = (PROC / 'self/mountinfo').read_text().splitlines()
    except OSError:
        return 'the /proc mount options are unavailable'
    mount = None
    for line in lines:                   # the last match is the mount on top
        fields = line.split(' ')
        if len(fields) > 6 and fields[2] == str(os.major(device)) + ':' + str(os.minor(device)):
            mount = fields
    try:
        separator = mount.index('-', 6)
        fstype, superoptions = mount[separator + 1], mount[separator + 3]
    except (AttributeError, ValueError, IndexError):
        return 'the /proc mount options are unavailable'
    if fstype != 'proc':
        return 'the process table is not a procfs mount'
    hidden = [o for o in (mount[5] + ',' + superoptions).split(',')
              if o.startswith('hidepid=') and o not in ('hidepid=0', 'hidepid=off')]
    return '/proc can hide processes (' + hidden[-1] + ')' if hidden else None


def _pid_exists(pid: int) -> bool | None:
    """Signal-0 existence, ESRCH apart from EPERM: a supplement to /proc, never proof of a Chromium."""
    if pid <= 0:
        return False                     # no process has PID 0; kill(0, 0) would ask about our own group
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError:
        return False                     # beyond pid_t: no process can have it
    except OSError:
        return None
    return True


def _user_data_dirs(argv) -> list:
    """Explicit --user-data-dir values of a NUL-separated argv. Only ever a positive selector: a rewritten
    one-string Chromium title is not split, because its argument boundaries are lost."""
    out = []
    for index, arg in enumerate(argv):
        value = (arg.split(b'=', 1)[1] if arg.startswith(b'--user-data-dir=') else
                 argv[index + 1] if arg == b'--user-data-dir' and index + 1 < len(argv) else None)
        if value:
            out.append(os.fsdecode(value))
    return out


#: A Chromium browser executable (by the exe link, never comm); helpers such as the crash handler,
#: chromedriver and the sandbox helper are not browsers.
BROWSER_EXE = re.compile(r'(chromium|chrome|google-chrome)(-(?!sandbox\Z)[a-z]+)*')
ENV_NAME = re.compile(rb'[A-Za-z_][A-Za-z0-9_]*')


def _browser_executable(process) -> str | bool | None:
    """The exe link when it is a Chromium browser, False when it is another program, None when it cannot
    be read; FileNotFoundError when the process has exited."""
    try:
        executable = os.readlink(process / 'exe').removesuffix(' (deleted)')
    except OSError:
        if _present(process) is False:
            raise FileNotFoundError(errno.ENOENT, 'process exited', str(process)) from None
        return None
    return bool(BROWSER_EXE.fullmatch(os.path.basename(executable))) and executable


def _implicit_user_data_dir(process, executable) -> str | None:
    """A positive selector only: the user-data directory a Chromium naming none would use, when its
    environment can still be read; None otherwise, which is never a verdict.

    chrome/app/chrome_main_delegate.cc InitializeUserDataDir: an empty switch takes CHROME_USER_DATA_DIR
    when it is set, non-empty and UTF-8. Otherwise chrome/common/chrome_paths_linux.cc
    GetDefaultUserDataDirectory: $CHROME_CONFIG_HOME when set and UTF-8, else base::nix::GetXDGDirectory
    ($XDG_CONFIG_HOME when non-empty, else $HOME/.config), then "chromium" for this unbranded build.
    A running Chromium's process title overwrites the area /proc/PID/environ shows; the kernel's profile
    locks (`profile_locks`) decide that case.
    """
    try:
        raw = (process / 'environ').read_bytes()
    except OSError:
        return None
    env = {}
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        name, sep, value = entry.partition(b'=')
        if not sep or not ENV_NAME.fullmatch(name):
            return None
        env.setdefault(name, value)

    def text(name):
        try:
            return env[name].decode()
        except (KeyError, UnicodeDecodeError):
            return None
    if text(b'CHROME_USER_DATA_DIR'):
        return text(b'CHROME_USER_DATA_DIR')
    if not os.path.basename(executable).startswith('chromium'):
        return None
    config = text(b'CHROME_CONFIG_HOME')
    if config is None:
        config = os.fsdecode(env[b'XDG_CONFIG_HOME']) if env.get(b'XDG_CONFIG_HOME') else (
            os.path.join(os.fsdecode(env[b'HOME']), '.config') if env.get(b'HOME') else None)
    return os.path.join(config, 'chromium') if config else None


def _process_holder(process, identity, managed) -> dict | None:
    """Live when this one process positively holds the profile; unknown when its explicit selector cannot
    be resolved; None otherwise. Process text never says "not a holder": None only means no positive
    match, and the negative proof is the kernel's (`profile_locks`).

    Positive: the profile's managed cgroup; an explicit NUL-separated --user-data-dir that resolves to the
    profile's inode, for any process, uid or comm; for a Chromium browser executable naming none, the
    directory its readable environment selects. A zombie holds nothing. Kernel facts that vanish raise
    FileNotFoundError; unreadable status, cgroup or cmdline raise OSError, ValueError or KeyError.
    """
    status = dict(line.split(':', 1) for line in (process / 'status').read_text().splitlines() if ':' in line)
    if status['State'].strip().startswith('Z'):
        return None
    pid = int(process.name)

    def live():
        return {'state': 'live', 'host_pid': pid, 'namespace_pid': int(status['NSpid'].split()[-1])}

    def resolves(name):
        candidate = process / ('root' if name.startswith('/') else 'cwd') / name.lstrip('/')
        return os.path.samestat(identity, candidate.stat())
    cgroup = (process / 'cgroup').read_text().strip()
    if managed is not None and instances.from_cgroup(cgroup) == managed and pid != os.getpid():
        return live()
    argv = (process / 'cmdline').read_bytes().split(b'\0')
    named = _user_data_dirs(argv)
    for name in named:
        try:
            if resolves(name):
                return live()
        except OSError:
            if _present(process) is not False:
                return {'state': 'unknown', 'detail': 'Chromium profile identity is unavailable'}
            return None                  # this process exited during observation
    if not named and argv[0]:
        executable = _browser_executable(process)
        implicit = executable and _implicit_user_data_dir(process, executable)
        try:
            if implicit and resolves(implicit):
                return live()
        except OSError:
            pass                         # a positive selector only: no match is no verdict
    return None


def _managed(profile):
    return next((i for i in instances.INSTANCES.values() if profile == paths(i).PROFILE), None)


#: The entry bound of the profile walk; more entries are unknown, never free (the main profile has ~27,000).
LOCK_ENTRIES = 250000
FLOCK = struct.Struct('hhqqi4x')        # struct flock: l_type, l_whence, l_start, l_len, l_pid
#: Chromium's process-singleton links at the profile root: SingletonLock (this guard's own input,
#: "host-pid"), SingletonCookie (a random number) and SingletonSocket (a socket in the browser unit's
#: private /tmp). Such a link is exempt only while its chain, resolved by hand, ends in nothing (the
#: normal case) or a socket, and still does at the end of the walk. A looping chain is unknown. Otherwise,
#: and anywhere else, it is an ordinary entry.
SINGLETON_LINKS = frozenset(('SingletonLock', 'SingletonCookie', 'SingletonSocket'))


class _Unproved(Exception):
    """The walk cannot cover the profile completely: the answer is unknown, never free."""


class _Changed(Exception):
    """An exempt root singleton link resolved differently at the end of the walk than when it was met."""


#: Links a root singleton chain is followed through by hand; the kernel itself stops at 40.
SINGLETON_STEPS = 256


def _singleton_chain(folder, name, profile) -> tuple:
    """Resolve one root singleton link by hand, one readlink at a time, never trusting the kernel's ELOOP.

    ('exempt', facts) only when the chain ends in nothing (ENOENT or ENOTDIR at a step) or in a socket;
    `facts` are every link text and the end, kept for the end-of-walk revalidation. ('entry', path) when it
    reaches anything else: a regular file or folder is then asked or walked at `path`, any other kind is
    unknown. ('entry', None) when the entry is no link at all. A repeated link, more than SINGLETON_STEPS
    links, or a step that cannot be read is _Unproved. There is no cycle exemption: Chromium never makes a
    looping singleton link, and equal inodes across bind mounts would not prove one (review R7-F1).
    """
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISLNK(st.st_mode):
            return ('entry', None)
        parent = os.fstat(folder)
        seen = {(st.st_dev, st.st_ino, parent.st_dev, parent.st_ino)}   # a link, in its folder
        texts, text, base = [], os.readlink(name, dir_fd=folder), os.fspath(profile)
        for _ in range(SINGLETON_STEPS):
            texts.append(text)
            path = os.path.join(base, text)
            try:
                st = os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                return ('exempt', (tuple(texts), 'nothing'))
            if stat.S_ISLNK(st.st_mode):
                parent = os.stat(os.path.dirname(path) or '/')
                key = (st.st_dev, st.st_ino, parent.st_dev, parent.st_ino)
                if key in seen:          # a loop stop, never an exemption: no cycle is proved here
                    raise _Unproved(name + ' repeats a link of its own chain')
                seen.add(key)
                text, base = os.readlink(path), os.path.dirname(path)
                continue
            if stat.S_ISSOCK(st.st_mode):
                return ('exempt', (tuple(texts), 'socket', st.st_dev, st.st_ino))
            return ('entry', path)
    except OSError as error:
        raise _Unproved(name + ' cannot be resolved (' + type(error).__name__ + ')') from None
    raise _Unproved(name + ' is a chain of more than ' + str(SINGLETON_STEPS) + ' links')


def _profile_files(profile):
    """Yield (open read-only fd, relative path) for every regular file of the profile, closing each fd
    after the consumer's step. Nothing is skipped by name or depth: every folder is walked and every link
    resolved (a link to a folder is walked, a link to a file is opened on its target), with a visited set
    of (device, inode) against cycles. A dangling or unreadable link, a target or folder that cannot be
    opened, any other kind of file, or more than LOCK_ENTRIES entries raises _Unproved. Only one fd per
    folder level is open at a time.

    Root SingletonLock, SingletonCookie and SingletonSocket links are resolved by hand
    (`_singleton_chain`). One whose chain ends in nothing or a socket is Chromium's metadata and exempt; its facts are resolved again once the whole tree is walked, and any change
    raises _Changed. A chain reaching a regular file or folder is an ordinary entry.
    """
    folder_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY
    file_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY
    stack, visited, exempt, seen, root = [], set(), [], 0, None
    try:
        try:
            root = os.open(profile, folder_flags | os.O_NOFOLLOW)
        except OSError as error:
            raise _Unproved('the profile cannot be opened (' + type(error).__name__ + ')') from None
        stack.append((root, None, ''))
        st = os.fstat(root)
        visited.add((st.st_dev, st.st_ino))
        while stack:
            folder, entries, rel = stack[-1]
            if entries is None:
                try:
                    with os.scandir(folder) as it:
                        entries = iter([(e.name, e.is_symlink()) for e in it])
                except OSError as error:
                    raise _Unproved(rel + ' cannot be listed (' + type(error).__name__ + ')') from None
                stack[-1] = (folder, entries, rel)
            item = next(entries, None)
            if item is None:
                stack.pop()
                if folder != root:
                    os.close(folder)
                continue
            name, link = item
            seen += 1
            if seen > LOCK_ENTRIES:
                raise _Unproved('more than ' + str(LOCK_ENTRIES) + ' profile entries')
            path = rel + name
            where, at, resolved = name, folder, False
            if link and not rel and name in SINGLETON_LINKS:
                kind, found = _singleton_chain(folder, name, profile)
                if kind == 'exempt':
                    exempt.append((name, found))
                    continue
                if found is not None:    # its own chain's end: open that, not the link
                    where, at, link, resolved = found, None, False, True
            try:
                target = os.stat(where, dir_fd=at, follow_symlinks=link)
            except FileNotFoundError:
                if link or resolved:
                    raise _Unproved(path + (' changed during the walk' if resolved else ' is a dangling link')) from None
                continue                 # removed during the walk: nothing is left at that path
            except OSError as error:
                raise _Unproved(path + ' cannot be read (' + type(error).__name__ + ')') from None
            nofollow = 0 if link else os.O_NOFOLLOW
            key = (target.st_dev, target.st_ino)
            if stat.S_ISDIR(target.st_mode):
                if key in visited:
                    continue             # a cycle, or a second way to a folder already walked
                try:
                    fd = os.open(where, folder_flags | nofollow, dir_fd=at)
                except OSError as error:
                    raise _Unproved(path + ' cannot be opened (' + type(error).__name__ + ')') from None
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != key:
                    os.close(fd)
                    raise _Unproved(path + ' changed during the walk')
                visited.add(key)
                stack.append((fd, None, path + '/'))
            elif stat.S_ISREG(target.st_mode):
                try:
                    fd = os.open(where, file_flags | nofollow, dir_fd=at)
                except OSError as error:
                    raise _Unproved(path + ' cannot be opened (' + type(error).__name__ + ')') from None
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise _Unproved(path + ' changed during the walk')
                    yield fd, path
                finally:
                    os.close(fd)
            else:
                raise _Unproved(path + ' is not a regular file or folder')
        for name, facts in exempt:       # the end-of-walk revalidation of every exempt link
            if _singleton_chain(root, name, profile) != ('exempt', facts):
                raise _Changed(name)
    finally:
        for folder, _, _ in stack:
            if folder != root:
                os.close(folder)
        if root is not None:
            os.close(root)


def _walked(profile, consume):
    """Run one complete walk through `consume`; a changed exempt link means one rescan, a second unknown."""
    for _ in range(2):
        try:
            return consume(_profile_files(profile))
        except _Changed:
            continue
    raise _Unproved('the root singleton links kept changing during the check')


def profile_locks(profile) -> dict:
    """Ask the kernel, from the profile side, whether a process holds this profile's databases.

    A running Chromium keeps its LevelDB LOCK files fcntl-locked for its whole life (base::File::Lock),
    from about 0.26 s after exec on Chromium 156, and its SQLite databases too. Every regular file of the
    complete walk (`_profile_files`) is opened read-only, never read, and asked with F_OFD_GETLK for a
    conflicting write lock, which the kernel answers whatever the holder's uid, name, namespace or argv.
    held | free (LOCK files present, none held) | none (no LOCK file yet) | unknown.
    """
    def ask(files):
        lock_files = 0
        for fd, path in files:
            kind, _, _, _, pid = FLOCK.unpack(fcntl.fcntl(fd, fcntl.F_OFD_GETLK,
                                                          FLOCK.pack(fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)))
            if kind != fcntl.F_UNLCK:
                files.close()
                return {'state': 'held', 'file': path, **({'holder_pid': pid} if pid > 0 else {})}
            lock_files += os.path.basename(path) == 'LOCK'
        return {'state': 'free', 'locks': lock_files} if lock_files else {'state': 'none'}
    try:
        return _walked(profile, ask)
    except _Unproved as why:
        return {'state': 'unknown', 'detail': str(why)}
    except OSError as error:
        return {'state': 'unknown', 'detail': 'profile locks cannot be checked (' + type(error).__name__ + ')'}


def _profile_inodes(profile) -> set | None:
    """(major, minor, inode) of every regular file of the complete walk; None when it is unproved."""
    def collect(files):
        out = set()
        for fd, _ in files:
            st = os.fstat(fd)
            out.add((os.major(st.st_dev), os.minor(st.st_dev), st.st_ino))
        return out
    try:
        return _walked(profile, collect)
    except (_Unproved, OSError):
        return None


def _locks_of(pid: int) -> set | None:
    """(major, minor, inode) of each fcntl/flock lock the process holds, from the observer's own
    /proc/locks (PIDs in that view); None when it cannot be read."""
    out = set()
    try:
        for line in (PROC / 'locks').read_text().splitlines():
            fields = line.split()
            if len(fields) > 1 and fields[1] == '->':
                continue                 # a waiter, not a holder
            if fields[4] == str(pid):
                major, minor, inode = fields[5].split(':')
                out.add((int(major, 16), int(minor, 16), int(inode)))
    except (OSError, IndexError, ValueError):
        return None
    return out


def _pid_alive(pid: int, profile=None) -> bool | None:
    """Whether the process at a same-host lock PID in this observer's /proc may hold `profile`:
    True live, False not its holder, None unknown. Consulted only when the profile has no database LOCK
    file yet (a crash during its very first start); otherwise the kernel's lock proof decides and the
    PID is irrelevant.

    Kernel facts only, never process text: a kernel thread (PF_KTHREAD with its empty argv; the
    incident's host PID 5), a process whose exe link is not a Chromium, or no process at all in a
    complete /proc view whose signal 0 answers ESRCH is not the holder. A Chromium is the holder when a
    lock it holds (/proc/locks) is on a file of this profile, and not when it holds locks only elsewhere
    (it uses another profile). A Chromium holding no lock yet may be this profile's first start in
    progress, and unreadable facts may hide it: both are unknown. With no profile, a Chromium is live.
    """
    process = PROC / str(pid)
    try:
        try:
            stat_text = (process / 'stat').read_text()
        except FileNotFoundError:
            if _present(process) is not False or _proc_view_problem():
                return None              # there, or perhaps hidden: absence proves nothing
            return None if _pid_exists(pid) is not False else False
        flags = int(stat_text.rsplit(')', 1)[1].split()[6])
        argv = (process / 'cmdline').read_bytes()
        if flags & PF_KTHREAD:
            return False if argv == b'' else None
        if profile is not None:
            profile = Path(profile)
            found = _process_holder(process, profile.stat(), _managed(profile))
            if found:
                return True if found['state'] == 'live' else None
        executable = os.readlink(process / 'exe').removesuffix(' (deleted)')
        if not BROWSER_EXE.fullmatch(os.path.basename(executable)):
            return False
        if profile is None:
            return True
        held = _locks_of(pid)
        if not held:
            return None                  # unreadable, or a Chromium before its first database lock
        files = _profile_inodes(profile)
        if files is None:
            return None
        return bool(held & files)
    except FileNotFoundError:
        return False if _present(process) is False else None   # exited during observation, or unreadable
    except (OSError, ValueError, KeyError, IndexError):
        return None


def profile_holder(profile) -> dict:
    """Positive holder evidence from the observer's process table, across PID namespaces: live, unknown
    (an explicit selector that cannot be resolved, or unreadable process facts), or stale meaning only
    "no positive match". Every process counts, under any uid and any comm (`_process_holder`); zombies are
    skipped. Absence here proves nothing: the negative proof is the kernel's lock answer (`profile_locks`).
    cmdline, cgroup and status are world-readable; the ptrace-gated root/cwd links are read only for an
    explicit or environment selector, and an unreadable exe link or environment is no verdict.
    """
    try:
        identity = profile.stat()
        managed = _managed(profile)
        for process in PROC.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                found = _process_holder(process, identity, managed)
            except FileNotFoundError:
                if _present(process) is not False:
                    return {'state': 'unknown', 'detail': 'incomplete profile holder kernel facts'}
                continue                 # this process exited during observation
            if found:
                return found
        return {'state': 'stale'}
    except (OSError, ValueError, KeyError):
        return {'state': 'unknown', 'detail': 'profile holder kernel facts are unavailable'}


def process_view(pid) -> str:
    """Active kernel namespace relative to the host observer, independent of loaded unit policy."""
    if not pid:
        return 'inactive'
    try:
        return 'host' if os.path.samestat((PROC / str(pid) / 'ns/pid').stat(),
                                         (PROC / 'self/ns/pid').stat()) else 'private'
    except OSError:
        return 'unknown'


def lock_state(profile=None, hostname=None) -> dict:
    """free | stale | live | foreign | unknown; a lock's PID is local to its writer's namespace.

    Live comes from positive evidence: a profile database lock the kernel reports held (`profile_locks`)
    or a positive process match (`profile_holder`). Stale is the kernel's proof from the profile side:
    LOCK files present and none held, and no positive match, confirmed by one fresh check; the PID the
    link names is then irrelevant. A profile with no LOCK file yet is decided by its lock PID's kernel
    facts (`_pid_alive`). The isolated start also needs the host-side profile-check condition before
    entering PID 1. Nothing here removes or rewrites the lock.
    """
    profile = Path(profile or paths().PROFILE)
    try:
        before = profile.lstat()
    except FileNotFoundError:
        return {'state': 'free', 'profile_absent': True}
    except OSError:
        return {'state': 'unknown', 'detail': 'profile metadata unavailable'}
    if not stat.S_ISDIR(before.st_mode):
        return {'state': 'unknown', 'detail': 'profile is not a plain directory'}
    result = _existing_profile_lock(profile, hostname)
    try:
        after = profile.lstat()
    except OSError:
        return {'state': 'unknown', 'detail': 'profile changed during observation'}
    if not os.path.samestat(before, after) or (before.st_mode, before.st_uid, before.st_gid) != (
            after.st_mode, after.st_uid, after.st_gid):
        return {'state': 'unknown', 'detail': 'profile changed during observation'}
    return result


def _existing_profile_lock(profile, hostname):
    """Classify one existing directory: positive evidence first, then the kernel's lock proof."""
    link = profile / 'SingletonLock'
    try:
        target = os.readlink(link)
    except FileNotFoundError:
        # No link: a running Chromium writes it (about 0.09 s after exec) before its first database lock
        # (about 0.26 s). Free still needs the whole tree observed; no database yet is a fresh profile.
        holder = profile_holder(profile)
        if holder['state'] != 'stale':
            return holder
        locks = profile_locks(profile)
        if locks['state'] == 'held':
            return _held(locks)
        if locks['state'] == 'unknown':
            return {'state': 'unknown', 'detail': locks['detail']}
        return {'state': 'free'}         # the whole tree observed: no lock held, or no database yet
    except OSError as error:
        return {'state': 'live' if error.errno == errno.EINVAL else 'unknown',
                'detail': 'SingletonLock cannot be read as a link'}
    host, _, pid = target.rpartition('-')
    hostname = hostname or socket.gethostname()
    if not pid.isdigit():
        return {'state': 'live', 'detail': 'SingletonLock points at ' + target[:80]}
    if host != hostname:
        return {'state': 'foreign', 'host': host, 'pid': int(pid)}
    pid = int(pid)
    for _ in ('first', 'fresh'):         # one fresh check: a holder may have started since the first
        holder = profile_holder(profile)
        if holder['state'] != 'stale':
            return dict(holder, pid=pid)
        locks = profile_locks(profile)
        if locks['state'] == 'held':
            return dict(_held(locks), pid=pid)
        if locks['state'] == 'unknown':
            return {'state': 'unknown', 'pid': pid, 'detail': locks['detail']}
        if locks['state'] == 'none':
            # No database lock yet, so no kernel proof: a crash during the very first start. Its lock
            # PID's kernel facts decide (`_pid_alive`). With LOCK files present and none held, the PID
            # the link names is irrelevant: whatever runs at that number does not hold this profile.
            alive = _pid_alive(pid, profile)
            if alive is None:
                return {'state': 'unknown', 'pid': pid, 'detail': 'SingletonLock PID kernel facts are unavailable'}
            if alive:
                return {'state': 'live', 'pid': pid}
    return {'state': 'stale', 'pid': pid}


def _held(locks) -> dict:
    return {'state': 'live', 'detail': 'a Chromium holds ' + locks['file'],
            **({'host_pid': locks['holder_pid']} if 'holder_pid' in locks else {})}


def keystore_state(address=None, busctl=None, prefix=()) -> tuple:
    """('unlocked' | 'locked' | 'absent' | 'unreachable', detail) of the Secret Service's default
    collection on the private session bus. Reads only the alias and the Locked property, no secret.
    `prefix` runs busctl under other credentials (root's status asks through setpriv)."""
    address = address or 'unix:path=' + str(paths().BUS_SOCKET)
    base = list(prefix) + [str(busctl or BUSCTL), '--address=' + address, '--timeout=10', '--no-pager']
    try:
        rc, out = _run(base + ['call', 'org.freedesktop.secrets', '/org/freedesktop/secrets',
                               'org.freedesktop.Secret.Service', 'ReadAlias', 's', 'default'])
    except OSError as error:
        return 'unreachable', 'busctl failed: ' + type(error).__name__
    if rc != 0:
        low = out.lower()
        if 'serviceunknown' in low or 'not provided by any' in low or 'unknown name' in low \
                or 'was not provided' in low:
            return 'absent', instances.prose('no Secret Service on the OM Browser bus')
        return 'unreachable', instances.prose('the OM Browser session bus does not answer (') + out.strip()[:120] + ')'
    m = re.search(r'"(/[^"]*)"', out)
    path = m.group(1) if m else '/'
    if path == '/':
        return 'absent', 'the Secret Service has no default collection'
    rc, out = _run(base + ['get-property', 'org.freedesktop.secrets', path, 'org.freedesktop.Secret.Collection',
                           'Locked'])
    if rc != 0:
        return 'unreachable', 'the Locked property of ' + path + ' cannot be read (' + out.strip()[:120] + ')'
    state = out.strip().split()
    if state[-1:] == ['false']:
        return 'unlocked', path
    if state[-1:] == ['true']:
        return 'locked', path + ' is locked'
    return 'unreachable', 'an unexpected answer for ' + path + ': ' + out.strip()[:80]


def _run(argv, timeout=20, env=None) -> tuple:
    with HELPER_WAIT:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
    return p.returncode, (p.stdout + p.stderr)


def preflight(settings, *, trusted_uid=0, hostname=None) -> dict:
    """Refuse a start that would damage or replace the profile, or run without the key store. It
    creates nothing but the upgrade rollback copy, taken last, once every other check has passed,
    when a newer Chromium is about to run the profile for the first time. Returns the facts it checked."""
    profile = paths().PROFILE
    if profile.is_symlink() or not profile.is_dir():
        raise Refusal(EXIT_PROFILE_MISSING, 'the profile folder ' + str(profile) + instances.prose(' is missing. A new profile is '
                      'never created here: run sudo omctl host browser setup apply (it seeds one only when none '
                      'exists).'))
    if read_marker(profile) is None:
        raise Refusal(EXIT_NOT_CE_PROFILE, str(profile) + instances.prose(' does not carry the OS marker ') + MARKER + instances.prose(', so it is not a '
                      'profile OS set up. Nothing was changed; move it aside, or run setup to adopt an empty folder.'))
    lock = lock_state(profile, hostname)
    if lock['state'] == 'unknown':
        last_version(profile, strict=True)
        raise Refusal(EXIT_PROFILE_UNKNOWN, 'the profile could not be proved unused (SingletonLock: unknown'
                      + (' pid ' + str(lock['pid']) if lock.get('pid') else '')
                      + (', ' + lock['detail'] if lock.get('detail') else '') + '). The unit retries the start.')
    if lock['state'] not in ('free', 'stale'):
        raise Refusal(EXIT_PROFILE_IN_USE, 'the profile is in use (SingletonLock: ' + lock['state']
                      + (' pid ' + str(lock['pid']) if lock.get('pid') else '') + (' on ' + lock['host'] if lock.get('host')
                      else '') + (', ' + lock['detail'] if lock.get('detail') else '') + '). Two browsers on one profile '
                      'corrupt it; stop the other one first.')
    installed = chromium_version()
    last = last_version(profile, strict=True)
    if last and last > installed:
        raise Refusal(EXIT_DOWNGRADE, 'Chromium ' + version_text(installed) + ' is older than the profile\'s Last '
                      'Version ' + version_text(last) + '; a downgraded browser can damage the profile. Install '
                      'Chromium ' + version_text(last) + ' or newer, then start again.')
    state, detail = keystore_state()
    if state != 'unlocked':
        raise Refusal(EXIT_KEYSTORE, 'the key store is ' + state + ' (' + detail + instances.prose('). Chromium would fall back to '
                      'its fixed key without saying so; start ce-browser-session.service and check '
                      'omctl host browser doctor.'))
    ext = settings.get('extension')
    if ext:
        if not (Path(ext) / 'manifest.json').is_file():
            raise Refusal(EXIT_EXTENSION, 'the OS extension folder ' + ext + ' has no manifest.json.')
        if not _root_owned(Path(ext), trusted_uid) or not _root_owned(Path(ext) / 'manifest.json', trusted_uid,
                                                                       chain=False):
            raise Refusal(EXIT_EXTENSION, 'the OS extension folder ' + ext + ' must be root\'s alone, up to /.')
    host = settings.get('native_host')
    if host:
        manifest = NATIVE_HOSTS / (host + '.json')
        if not manifest.is_file() or not _root_owned(manifest, trusted_uid):
            raise Refusal(EXIT_EXTENSION, 'the native-messaging manifest ' + str(manifest) + ' is missing or not '
                          'root\'s alone.')
    if not policy_in_place(trusted_uid):
        raise Refusal(EXIT_EXTENSION, 'the Chromium policy ' + str(CHROMIUM_POLICY) + ' is missing, not root\'s '
                      'alone, or does not set ' + ', '.join(k + ' ' + json.dumps(v) for k, v in REQUIRED_POLICY.items())
                      + ' and block ' + ', '.join(REQUIRED_BLOCKED) + instances.prose(' (URLBlocklist): without it Chromium would start '
                      'a native-messaging host named in the profile instead of the root-owned one, and the desktop '
                      'would open local files, load unpacked extensions and navigate to the private Workboard. '
                      'ce-browser.service binds it from the '
                      'folder every release stages; reinstall the release (sudo omctl host update apply).'))
    age = stale_window() if (ext or host) and instances.current().cert_window else None
    if age is not None:
        reason = (' has a timestamp ahead of the system clock' if age < 0 else
                  ' has let a host past its certificate warning for ' + str(age) + ' s, past its '
                  + str(CERT_WINDOW_S) + ' s')
        raise Refusal(EXIT_EXTENSION, 'the certificate window ' + str(CHROMIUM_POLICY.parent / CERT_WINDOW_NAME)
                      + reason + instances.prose('. ce-browser-cert-window.service closes expired windows: start it '
                      '(sudo systemctl start ce-browser-cert-window.service), then OM Browser.'))
    # Chromium makes the folder, empty, the first time it runs a profile (4.4.0 and 4.4.1 then refused every later
    # start: a restart, a crash restart, a reboot). An empty real folder holds no host; anything else stops the start.
    if os.path.lexists(profile / USER_HOSTS) and not _empty_folder(profile / USER_HOSTS):
        raise Refusal(EXIT_EXTENSION, str(profile / USER_HOSTS) + ' holds something: Chromium would look there for a '
                      'native-messaging host before the root-owned ' + str(NATIVE_HOSTS) + instances.prose(', and OM Browser serves '
                      'only that one. Nothing was changed; look at what it names, then move it out of the profile '
                      'and start again.'))
    if instances.current() == instances.MAIN:
        _require_download_mount_in_unit()
    # Chromium migrates a profile when a newer version first runs it, and cannot be taken back after.
    if last and installed > last:
        rollback = upgrade_rollback(last, installed)
    else:
        _scan_rollback(rollback_root(), log_leftovers=True)
        rollback = None
    return {'installed': version_text(installed), 'last_version': version_text(last) if last else None,
            'lock': lock['state'], 'keystore': detail, 'rollback': rollback}


def _require_download_mount_in_unit() -> dict:
    """Defense-in-depth inside main's browser sandbox: gated on trusted persisted activation state."""
    result = download_cap.check_in_unit_mount(mountpoint=paths().DOWNLOADS, proc=PROC)
    if not result['ok']:
        raise Refusal(EXIT_SETTINGS, 'download staging mount check failed (' + result['state'] + '): '
                      + result['detail'] + '. No fallback to uncapped /home is permitted.')
    return result


def _empty_folder(path: Path) -> bool:
    """A real folder (not a link) with nothing in it."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def policy_in_place(trusted_uid=0) -> bool:
    """OM Browser's managed policy is where this process sees it: root's alone, up to /, with every REQUIRED_POLICY
    value (the same JSON type, so 0 is not false) and every REQUIRED_BLOCKED pattern in its URLBlocklist, so that no
    page, desktop input included, shows an original local file (only checked copies are allowed), and the desktop
    never reaches the extensions page to load an unpacked extension. The same policy blocks navigation to the
    private Workboard, including redirects, in the managed browser profile."""
    if not CHROMIUM_POLICY.is_file() or not _root_owned(CHROMIUM_POLICY, trusted_uid):
        return False
    try:
        policy = json.loads(CHROMIUM_POLICY.read_text()[:65536])
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(policy, dict):
        return False
    blocked = policy.get('URLBlocklist')
    return (all(type(policy.get(k)) is type(v) and policy.get(k) == v for k, v in REQUIRED_POLICY.items())
            and not any(k in policy for k in FORBIDDEN_POLICY)
            and isinstance(blocked, list) and all(b in blocked for b in REQUIRED_BLOCKED)
            and policy.get('URLAllowlist') == [instances.current().downloads.as_uri() + '/.ce-uploads/session-']
            and policy_folder_in_place(trusted_uid))


def stale_window(now=None):
    """The seconds the certificate window has held a host, when that is past CERT_WINDOW_S and its grace (its guard
    is not running); a negative age when its timestamp is too far in the future; else None."""
    opened = _window_opened()
    if opened is None:
        return None
    age = (now if now is not None else time.time()) - opened
    return int(age) if age < -CERT_WINDOW_CLOCK_SKEW or age > CERT_WINDOW_S + CERT_WINDOW_GRACE else None


def _window_opened():
    """When the certificate window was written, while it holds a host; None for a closed or absent one."""
    window = CHROMIUM_POLICY.parent / CERT_WINDOW_NAME
    try:
        opened = window.stat().st_mtime
        data = json.loads(window.read_text()[:4096])
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    hosts = data.get(CERT_WINDOW_KEY) if isinstance(data, dict) else None
    return opened if isinstance(hosts, list) and hosts else None


async def wait_for_closed_window(stop: asyncio.Event):
    """Start Chromium only after seeing the certificate window closed (#1341): started with it open and busy from
    the first moment, it still held the exception 36 to 38 s after the close,
    when the measurement ended. Ends when the window closes, at `stop`, or with a refusal."""
    if not instances.current().cert_window or _window_opened() is None:
        return
    limit = CERT_WINDOW_S + CERT_WINDOW_GRACE
    log('<5>a certificate window is open; Chromium starts when it is closed, at most ' + str(limit) + ' s from now.')
    # The unit's own start limit (120 s) begins again after the wait, so a slow Chromium keeps its full time.
    notify('EXTEND_TIMEOUT_USEC=' + str(int((limit + 120) * 1_000_000)))
    end = time.monotonic() + limit
    while _window_opened() is not None and not stop.is_set():
        if time.monotonic() >= end:
            raise Refusal(EXIT_EXTENSION, 'the certificate window ' + str(CHROMIUM_POLICY.parent / CERT_WINDOW_NAME)
                          + ' was still open after ' + str(limit) + instances.prose(' s. ce-browser-cert-window.service '
                          'closes it: start it (sudo systemctl start ce-browser-cert-window.service), then OM Browser.'))
        await asyncio.sleep(0.25)


def policy_folder_in_place(trusted_uid=0) -> bool:
    """Chromium reads every file of its managed-policy folder: it holds OM Browser's policy and, beside it, at most the
    certificate window (root's alone, exactly one key, at most one host). A temporary file of an atomic write of either
    is tolerated; anything else is not CE's."""
    folder = CHROMIUM_POLICY.parent
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return False
    for name in names:
        if name == CHROMIUM_POLICY.name or name.startswith('.' + CHROMIUM_POLICY.name + '.'):
            continue
        if instances.current().cert_window and name.startswith('.' + CERT_WINDOW_NAME + '.'):
            continue
        if name != CERT_WINDOW_NAME or not instances.current().cert_window:
            return False
        window = folder / name
        if not window.is_file() or not _root_owned(window, trusted_uid, chain=False):
            return False
        try:
            data = json.loads(window.read_text()[:4096])
        except (OSError, ValueError, UnicodeDecodeError):
            return False
        hosts = data.get(CERT_WINDOW_KEY) if isinstance(data, dict) else None
        if set(data or ()) != {CERT_WINDOW_KEY} or not isinstance(hosts, list) or len(hosts) > 1 \
                or not all(isinstance(h, str) for h in hosts):
            return False
    return True


# ---------- what a copy of the browser state keeps, and the upgrade rollback copy ----------

#: Folders Chromium rebuilds by itself, wherever they are in the profile: never state.
CACHE_DIRS = frozenset(('Cache', 'Code Cache', 'GPUCache', 'GrShaderCache', 'GraphiteDawnCache', 'ShaderCache',
                        'DawnCache', 'DawnGraphiteCache', 'DawnWebGPUCache', 'ScriptCache', 'component_crx_cache',
                        'extensions_crx_cache'))
CRASH_DIRS = frozenset(('Crash Reports', 'Crashpad'))
LOCK_FILES = frozenset(('SingletonLock', 'SingletonSocket', 'SingletonCookie', 'LOCK', 'lockfile'))
TEMPORARY = ('.org.chromium.Chromium.', '.com.google.Chrome.')
#: Every rule a copy of the browser state (the upgrade rollback copy, a backup) leaves out, and what it covers.
EXCLUSIONS = {
    'caches': 'caches Chromium rebuilds: session/cache and every ' + ', '.join(sorted(CACHE_DIRS)) + ' folder',
    'locks': 'the running browser\'s Singleton* links and LevelDB LOCK files',
    'crash-dumps': 'Crash Reports and Crashpad folders and *.dmp files',
    'temporary': 'unfinished atomic writes (' + ', '.join(p + '*' for p in TEMPORARY) + ')',
    'not-regular': 'links, sockets and anything else that is not a regular file or a folder (never followed)',
}
ROLLBACK_NAME = re.compile(r'(\d+\.\d+\.\d+\.\d+)-(\d{8}T\d{6}Z)(?:-\d+)?\Z')
ROLLBACK_LEFTOVER = re.compile(r'\.partial-' + ROLLBACK_NAME.pattern)
ROLLBACK_RECORD = 'rollback.json'
ROLLBACK_LEFTOVER_LIMIT = 3
#: What a rollback copy leaves free on the disk beyond its own size.
ROLLBACK_MARGIN = 512 * 1024 ** 2
#: Seconds the start may take for the sync after the rollback copy.
SYNC_EXTENSION = 300
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def state_roots() -> list:
    """(name in a copy, folder) of the browser's state: the profile, and the session's XDG folders, which
    hold the keyrings (data/keyrings), the NSS database (data/pki) and Chromium's configuration."""
    return [('profile', paths().PROFILE), ('session', paths().SESSION)]


def excluded(top: str, parts: tuple, kind: str) -> str | None:
    """The EXCLUSIONS rule an entry of a state root matches, or None when a copy keeps it."""
    name = parts[-1]
    if kind == 'dir':
        if (top == 'session' and parts == ('cache',)) or name in CACHE_DIRS:
            return 'caches'
        return 'crash-dumps' if name in CRASH_DIRS else None
    if name in LOCK_FILES:
        return 'locks'
    if kind != 'file':
        return 'not-regular'
    if name.endswith('.dmp'):
        return 'crash-dumps'
    return 'temporary' if name.startswith(TEMPORARY) else None


def walk_state(top: str, root):
    """(parts, kind, stat, parent fd, rule) of everything under a state root (a path, or an open folder
    descriptor, which stays the caller's), each folder before its contents and names in order. kind is
    'dir', 'file' or 'other'; rule is the EXCLUSIONS rule, inherited inside an excluded folder, which is
    still walked so a copy can count what it left out. Nothing is followed: each folder is opened
    relative to its parent with O_NOFOLLOW and must be the one listed, so a link planted meanwhile fails
    the walk instead of leading elsewhere. The parent fd stays valid until the next item is asked for."""
    fd = os.dup(root) if isinstance(root, int) else os.open(root, _DIR)
    try:
        yield from _walk(top, fd, (), None)
    finally:
        os.close(fd)


def _walk(top, fd, parts, inherited):
    for name in sorted(os.listdir(fd)):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        kind = 'dir' if stat.S_ISDIR(st.st_mode) else 'file' if stat.S_ISREG(st.st_mode) else 'other'
        here = parts + (name,)
        rule = inherited or excluded(top, here, kind)
        yield here, kind, st, fd, rule
        if kind == 'dir':
            child = os.open(name, _DIR, dir_fd=fd)
            try:
                if not os.path.samestat(os.fstat(child), st):
                    raise OSError(errno.ESTALE, 'it changed while it was read', '/'.join(here))
                yield from _walk(top, child, here, rule)
            finally:
                os.close(child)


def state_size() -> tuple:
    """(files, bytes) a copy of the browser state keeps."""
    files = size = 0
    for top, folder in state_roots():
        if folder.is_dir():
            for _, kind, st, _, rule in walk_state(top, folder):
                if kind == 'file' and rule is None:
                    files, size = files + 1, size + st.st_size
    return files, size


def mib(n) -> str:
    return '%.1f MiB' % (n / 1024 ** 2)


def rollback_root() -> Path:
    """The upgrade rollback copy's folder: beside the profile, in the tree the browser unit may write."""
    return paths().DATA / 'rollback'


def _scan_rollback(root: Path, *, strict=False, quiet=False, log_leftovers=False) -> tuple[list, list[Path]]:
    """Return ([(folder, record, verified)], unfinished_leftovers); verified means root_ids match on folder's device."""
    root_fd = None
    try:
        try:
            root_fd = os.open(root, _DIR)
            names = sorted(os.listdir(root_fd))
        except (FileNotFoundError, NotADirectoryError):
            return [], []
        except OSError as error:
            detail = error.strerror or type(error).__name__
            if strict:
                raise Refusal(EXIT_ROLLBACK, 'the rollback folder ' + str(root) + ' cannot be read (' + detail
                              + '); Chromium was not started because rollback copies cannot be checked.') from None
            if not quiet:
                log('<4>Could not list rollback folder ' + str(root) + ' (' + detail + ').')
            return [], []
        out, leftovers = [], []
        for name in names:
            if ROLLBACK_LEFTOVER.fullmatch(name):
                leftovers.append(root / name)
            elif (m := ROLLBACK_NAME.fullmatch(name)):
                found = _valid_copy(root_fd, name)
                if found is None:
                    leftovers.append(root / name)
                else:
                    record, verified = found
                    created = record.get('created')
                    created = created if isinstance(created, (int, float)) and not isinstance(created, bool) else 0
                    out.append((m.group(2), created, name, root / name, record, verified))
        if log_leftovers and leftovers:
            log('<4>Leftover from an interrupted upgrade rollback copy (not removed): '
                + ', '.join(str(p) for p in leftovers) + '.')
        return [(folder, record, verified) for *_, folder, record, verified in sorted(out, key=lambda x: x[:3])], leftovers
    finally:
        if root_fd is not None:
            os.close(root_fd)


def rollback_leftovers(root=None) -> list[Path]:
    """Entries left behind by interrupted or incomplete upgrade rollback copies (launcher name forms only)."""
    return _scan_rollback(Path(root or rollback_root()), quiet=True)[1]


def _valid_copy(root_fd: int, name: str) -> tuple[dict, bool] | None:
    folder_fd = None
    try:
        folder_fd = os.open(name, _DIR, dir_fd=root_fd)
        folder_st = os.fstat(folder_fd)
        with os.fdopen(os.open(ROLLBACK_RECORD, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                               dir_fd=folder_fd), 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            record = json.loads(f.read(65536).decode('utf-8'))
        roots = (record.get('roots') if isinstance(record, dict)
                 and record.get('kind') == 'ce-browser-rollback' and record.get('schema') == 1 else None)
        if not (isinstance(roots, list) and roots):
            return None
        root_ids = record.get('root_ids')
        verified = isinstance(root_ids, dict) and set(root_ids) == set(roots)
        for t in roots:
            if not (isinstance(t, str) and t and '/' not in t and '\0' not in t and t not in ('.', '..')):
                return None
            st = os.stat(t, dir_fd=folder_fd, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode):
                return None
            ino = root_ids[t] if verified else None
            if verified and (not isinstance(ino, int) or isinstance(ino, bool)
                             or st.st_dev != folder_st.st_dev or st.st_ino != ino):
                verified = False
        return record, verified
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    finally:
        if folder_fd is not None:
            os.close(folder_fd)


def rollback_copies(root=None) -> list:
    """[(folder, record)] of the complete upgrade rollback copies, oldest first. A folder without its
    record (written last) or missing any folder named in its record's `roots` is not a copy."""
    return [(folder, record) for folder, record, _ in _scan_rollback(Path(root or rollback_root()), quiet=True)[0]]


def rollback_status(root=None) -> dict | None:
    """The newest upgrade rollback copy, copy count, total recorded size and oldest age for `status`."""
    entries = _scan_rollback(Path(root or rollback_root()), quiet=True)[0]
    if not entries:
        return None
    folder, record, _ = entries[-1]
    total = sum(r['bytes'] for _, r, _ in entries if isinstance(r.get('bytes'), int) and not isinstance(r.get('bytes'), bool))
    oldest = entries[0][1].get('created')
    age_s = max(0, int(time.time() - oldest)) if isinstance(oldest, (int, float)) and not isinstance(oldest, bool) else None
    unchecked = [str(f) for f, _, ok in entries if not ok]
    out = {'path': str(folder), 'from_version': record.get('from_version'), 'to_version': record.get('to_version'),
           'created_at': record.get('created_at'), 'files': record.get('files'), 'bytes': record.get('bytes'),
           'count': len(entries), 'total_bytes': total, 'oldest_age_seconds': age_s,
           'note': 'a local copy on the same disk, kept until leads remove older ones: not a backup'}
    if unchecked:
        out.update(unchecked=unchecked, unchecked_note='not checked against its folders')
    return out


def _sync_copy(root: Path, name: str):
    root_fd = folder_fd = None
    try:
        notify('EXTEND_TIMEOUT_USEC=' + str(SYNC_EXTENSION * 1_000_000) + '\nSTATUS=Upgrade rollback copy: syncing copy to disk')
        os.sync()
        root_fd = os.open(root, _DIR)
        folder_fd = os.open(name, _DIR, dir_fd=root_fd)
        with os.fdopen(os.open(ROLLBACK_RECORD, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                               dir_fd=folder_fd), 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise OSError(errno.EINVAL, 'rollback record is not a regular file')
            os.fsync(f.fileno())
        os.fsync(folder_fd)
        os.fsync(root_fd)
    except OSError as error:
        raise Refusal(EXIT_ROLLBACK, 'the existing upgrade rollback copy ' + str(root / name)
                      + ' could not be synced to disk (' + (error.strerror or type(error).__name__)
                      + '); Chromium was not started.') from None
    finally:
        for fd in (folder_fd, root_fd):
            if fd is not None:
                os.close(fd)


def upgrade_rollback(last: tuple, installed: tuple) -> dict:
    """A copy of the profile and session, taken before a newer Chromium first runs the profile (its Last
    Version is older than the installed Chromium) and migrates it. Nothing in the rollback folder is ever
    deleted by the launcher: a matching verified copy newer than the profile's last run is reused even when
    another copy has a later date."""
    root = rollback_root()
    old, new = version_text(last), version_text(installed)
    copies, leftovers = _scan_rollback(root, strict=True, log_leftovers=True)
    if copies:
        try:
            ran = os.lstat(paths().PROFILE / 'Last Version').st_mtime
        except OSError:
            ran = float('inf')
        for folder, record, verified in reversed(copies):
            created = record.get('created')
            if verified and record.get('from_version') == old and record.get('to_version') == new \
                    and isinstance(created, (int, float)) and not isinstance(created, bool) and created >= ran:
                _sync_copy(root, folder.name)
                log('The upgrade rollback copy of Chromium ' + old + ' -> ' + new + ' is already there: ' + str(folder) + '.')
                return {'path': str(folder), 'taken': False}
    if len(leftovers) >= ROLLBACK_LEFTOVER_LIMIT:
        raise Refusal(EXIT_ROLLBACK, 'there are ' + str(len(leftovers)) + ' leftovers from interrupted upgrade '
                      'rollback copies in ' + str(root) + ' (' + ', '.join(p.name for p in leftovers)
                      + '); refusing to take another upgrade rollback copy so the disk cannot fill up. Chromium was '
                      'not started. Inspect and remove those leftover folders, then start again.')
    started = time.monotonic()
    made = _take_rollback(root, old, new)
    log('Took the upgrade rollback copy before Chromium ' + new + ' first runs the profile of ' + old + ': '
        + str(made['files']) + ' files, ' + mib(made['bytes']) + ' in ' + made['path'] + ' ('
        + str(round(time.monotonic() - started, 1)) + ' s). It is a local copy, not a backup.')
    return made


def _same_dir(parent_fd: int | None, name: str, expected_st) -> bool:
    try:
        cur = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISDIR(cur.st_mode) and os.path.samestat(cur, expected_st)


def _verify_copy_dirs(root: Path, root_fd: int, root_st, name: str, partial_fd: int, partial_st, copied_roots: dict,
                      when: str, *, check_path=False):
    if not (_same_dir(None, str(root), root_st) and _same_dir(root_fd, name, partial_st)
            and (not check_path or _same_dir(None, str(root / name), partial_st))
            and all(_same_dir(partial_fd, top, top_st) for top, top_st in copied_roots.items())):
        raise Refusal(EXIT_ROLLBACK, 'the new upgrade rollback copy folder ' + str(root / name)
                      + ' was swapped ' + when + '; Chromium was not started and nothing was deleted.')


def _take_rollback(root: Path, old: str, new: str) -> dict:
    from ce_manage import _RENAME_NOREPLACE, _renameat2
    root_fd = partial_fd = None
    held_name = ''
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        _, need = state_size()
        free = shutil.disk_usage(root).free
        if free < need + ROLLBACK_MARGIN:
            raise Refusal(EXIT_ROLLBACK, 'there is no room for the upgrade rollback copy before Chromium ' + new + ' first '
                          'runs the profile of ' + old + ': it needs ' + mib(need) + ' and ' + mib(ROLLBACK_MARGIN) + ' to '
                          'spare, ' + mib(free) + ' is free. Chromium was not started: a migration never starts without its '
                          'rollback. Free space in /home, then start again.')
        root_fd = os.open(root, _DIR)
        root_st = os.fstat(root_fd)
        existing = set(os.listdir(root_fd))
        name = stamp = old + '-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        n = 1
        while name in existing or '.partial-' + name in existing:
            n += 1
            name = stamp + '-' + str(n)
        partial_name = held_name = '.partial-' + name
        os.mkdir(partial_name, 0o700, dir_fd=root_fd)
        # The launcher deletes nothing here: whatever empty own folder is opened first is held open, filled and checked to its final name.
        partial_fd = os.open(partial_name, _DIR, dir_fd=root_fd)
        partial_st = os.fstat(partial_fd)
        if partial_st.st_uid != os.geteuid() or os.listdir(partial_fd):
            raise Refusal(EXIT_ROLLBACK, 'the new upgrade rollback copy folder ' + str(root / partial_name)
                          + ' changed while created; Chromium was not started and nothing was deleted.')
        files = size = 0
        left = {rule: 0 for rule in EXCLUSIONS}
        copied_roots = {}
        beat = time.monotonic()
        for top, folder in state_roots():
            if not folder.is_dir():
                continue
            os.mkdir(top, 0o700, dir_fd=partial_fd)
            top_fd = os.open(top, _DIR, dir_fd=partial_fd)
            copied_roots[top] = os.fstat(top_fd)
            stack = [((), top_fd)]
            try:
                for parts, kind, st, parent, rule in walk_state(top, folder):
                    if rule is not None:
                        left[rule] += kind != 'dir'
                        continue
                    while stack[-1][0] != parts[:-1]:
                        os.close(stack.pop()[1])
                    dst_fd = stack[-1][1]
                    if kind == 'dir':
                        os.mkdir(parts[-1], 0o700, dir_fd=dst_fd)
                        stack.append((parts, os.open(parts[-1], _DIR, dir_fd=dst_fd)))
                        continue
                    copy_file(parent, parts[-1], st, parts[-1], dst_fd)
                    files, size = files + 1, size + st.st_size
                    if time.monotonic() - beat > 5:
                        # A large profile outlasts TimeoutStartSec: the copy says it is still working.
                        notify('EXTEND_TIMEOUT_USEC=60000000\nSTATUS=Upgrade rollback copy: ' + str(files) + ' files')
                        beat = time.monotonic()
            finally:
                while stack:
                    os.close(stack.pop()[1])
        # Writing several GiB out on a slow disk can outlast the last extension: one more, for the sync itself.
        notify('EXTEND_TIMEOUT_USEC=' + str(SYNC_EXTENSION * 1_000_000) + '\nSTATUS=Upgrade rollback copy: writing '
               + str(files) + ' files to disk')
        os.sync()
        _verify_copy_dirs(root, root_fd, root_st, partial_name, partial_fd, partial_st, copied_roots, 'before its final name')
        _renameat2(root_fd, partial_name, name, _RENAME_NOREPLACE)
        held_name = name
        _verify_copy_dirs(root, root_fd, root_st, name, partial_fd, partial_st, copied_roots, 'during its final rename', check_path=True)
        record = {'schema': 1, 'kind': 'ce-browser-rollback', 'from_version': old, 'to_version': new,
                  'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'created': time.time(),
                  'files': files, 'bytes': size, 'excluded': {k: v for k, v in left.items() if v},
                  'roots': list(copied_roots), 'root_ids': {top: top_st.st_ino for top, top_st in copied_roots.items()}}
        data = (json.dumps(record, indent=1) + '\n').encode()
        rfd = os.open(ROLLBACK_RECORD, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=partial_fd)
        try:
            view = memoryview(data)
            while view:
                written = os.write(rfd, view)
                if written <= 0:
                    raise OSError(errno.EIO, 'short write')
                view = view[written:]
            os.fsync(rfd)
        finally:
            os.close(rfd)
        os.fsync(partial_fd)
        os.fsync(root_fd)
        _verify_copy_dirs(root, root_fd, root_st, name, partial_fd, partial_st, copied_roots, 'after writing its record', check_path=True)
    except (OSError, ValueError) as error:
        leftover_note = ' Leftover kept at ' + str(root / held_name) + '.' if partial_fd is not None else ''
        detail = (getattr(error, 'strerror', None) or str(error) or type(error).__name__)
        raise Refusal(EXIT_ROLLBACK, 'the upgrade rollback copy before Chromium ' + new + ' first runs the profile '
                      'of ' + old + ' failed (' + detail + (': ' + str(error.filename) if getattr(error, 'filename', None)
                      else '') + ').' + leftover_note + instances.prose(' Chromium was not started: a migration never '
                      'starts without its rollback. Fix the cause (omctl host browser status), then start again.')) from None
    finally:
        for fd in (partial_fd, root_fd):
            if fd is not None:
                os.close(fd)
    return {'path': str(root / name), 'taken': True, 'files': files, 'bytes': size}


def copy_file(parent: int, name: str, st, dest, dst_dir_fd=None):
    """One regular file, opened relative to its folder without following a link, copied in the kernel
    where the filesystem can, with its times and its owner's permission bits."""
    src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        dst = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                      (stat.S_IMODE(st.st_mode) & 0o700) or 0o600, dir_fd=dst_dir_fd)
        try:
            copy_fd(src, dst)
            os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        finally:
            os.close(dst)
    finally:
        os.close(src)


def copy_fd(src: int, dst: int):
    copied = 0
    while True:
        try:
            n = os.copy_file_range(src, dst, 1 << 30)
        except OSError as error:
            if copied or error.errno not in (errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise
            break
        if not n:
            return
        copied += n
    while True:
        chunk = os.read(src, 1 << 20)
        if not chunk:
            return
        view = memoryview(chunk)
        while view:
            view = view[os.write(dst, view):]


def labs_experiments(profile=None) -> list:
    """chrome://flags entries in Local State. Chromium turns them into switches at start; the profile is
    the owner's to write, so they are reported in the journal, never trusted silently."""
    try:
        state = json.loads((Path(profile or paths().PROFILE) / 'Local State').read_text())
        found = state.get('browser', {}).get('enabled_labs_experiments') or []
        return [str(x)[:80] for x in found if isinstance(x, str)][:50]
    except (OSError, ValueError, AttributeError, UnicodeDecodeError):
        return []


# ---------- the commands each unit runs ----------

def session_env() -> dict:
    """The environment of everything OM Browser starts: built from nothing, never inherited."""
    lang = os.environ.get('LANG', '')
    return {'HOME': str(HOME), 'USER': OWNER, 'LOGNAME': OWNER, 'PATH': '/usr/bin',
            'LANG': lang if re.fullmatch(r'[A-Za-z_.@0-9-]{1,40}', lang) else 'C.UTF-8',
            'DISPLAY': paths().DISPLAY, 'XAUTHORITY': str(paths().XAUTH), 'DBUS_SESSION_BUS_ADDRESS': 'unix:path=' + str(paths().BUS_SOCKET),
            # Keyrings, the NSS database, Crashpad and caches land in the OM Browser tree, not the owner's.
            'XDG_CONFIG_HOME': str(paths().SESSION / 'config'), 'XDG_DATA_HOME': str(paths().SESSION / 'data'),
            'XDG_CACHE_HOME': str(paths().SESSION / 'cache'), 'XDG_RUNTIME_DIR': str(paths().XDG_RUNTIME)}


def chromium_env() -> dict:
    return session_env()


def chromium_argv(settings) -> list:
    """The reviewed switch set. Never --disable-extensions-except (it silently blocks CDP loads, Q2).
    The reviewed --disable-back-forward-cache switch is kept unchanged.
    --disable-blink-features=AutomationControlled: --remote-debugging-pipe alone makes Chromium report
    navigator.webdriver true, and Google then refuses the owner's sign-in ("This browser or app may not be secure").
    The owner chose this (2026-10-15); sites then cannot tell an agent-driven session from the owner's (docs/site/BROWSER.md,
    Limits)."""
    argv = [str(CHROMIUM), '--user-data-dir=' + str(paths().PROFILE), '--profile-directory=Default',
            '--password-store=gnome-libsecret', '--remote-debugging-pipe', '--no-first-run',
            '--no-default-browser-check', '--start-maximized', '--disable-back-forward-cache',
            '--disable-blink-features=AutomationControlled']
    extension = settings.get('extension')
    if extension:
        argv.append('--load-extension=' + extension)
    return argv


def xvnc_argv(display_fd: int = 3) -> list:
    """X on the folder socket only (no TCP, no abstract socket), cookie required; RFB on a Unix socket
    only (-rfbport -1), resizable by the client, clipboard both ways. Only the CLIPBOARD selection goes to the
    viewer, not PRIMARY (-SendPrimary=0): the viewer writes what it receives to the device's clipboard, and selecting
    text is not copying it."""
    return [str(XVNC), paths().DISPLAY, '-auth', str(paths().XAUTH), '-nolisten', 'tcp', '-nolisten', 'local',
            '-rfbport', '-1', '-rfbunixpath', str(paths().VNC_SOCKET), '-rfbunixmode', '0660', '-SecurityTypes', 'None',
            '-AlwaysShared', '-AcceptSetDesktopSize',
            '-AcceptCutText', '-SendCutText', '-SendPrimary=0', '-geometry', paths().GEOMETRY,
            '-depth', '24', '-desktop', instances.current().title, '-rendernode', '', '-displayfd', str(display_fd)]


def openbox_argv() -> list:
    return [str(OPENBOX), '--config-file', str(paths().XDG_RUNTIME / 'openbox.xml')]


def dbus_argv(address_fd: int = 3) -> list:
    """A session bus from CE's own configuration: its socket in RUNTIME and no service activation."""
    return [str(DBUS_DAEMON), '--config-file=' + str(paths().XDG_RUNTIME / 'bus.conf'), '--nofork', '--nopidfile', '--nosyslog',
            '--print-address=' + str(address_fd)]


def keyring_argv() -> list:
    """The Secret Service only, unlocked with the password read from stdin (the systemd credential)."""
    return [str(KEYRING_DAEMON), '--foreground', '--components=secrets', '--unlock',
            '--control-directory=' + str(paths().XDG_RUNTIME / 'keyring')]


def xauth_entries(number: str, cookie: bytes, hostname: str) -> bytes:
    """An Xauthority file: the cookie for this display, by host name and for any host."""
    def entry(family, address, name, data):
        out = struct.pack('>H', family)
        for part in (address, number.encode(), name, data):
            out += struct.pack('>H', len(part)) + part
        return out
    return (entry(256, hostname.encode(), b'MIT-MAGIC-COOKIE-1', cookie)
            + entry(65535, b'', b'MIT-MAGIC-COOKIE-1', cookie))


def write_private(path: Path, data: bytes, mode=0o600, *, dir_fd=None):
    """Replace a file atomically, created with `mode` and never through a link."""
    tmp_name = '.' + path.name + '.new'
    tmp = tmp_name if dir_fd is not None else path.with_name(tmp_name)
    target = path.name if dir_fd is not None else path
    try:
        os.unlink(tmp, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, 'short write')
            view = view[written:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def remove_socket(path: Path):
    """Remove a socket a previous run left; anything else at that path is a refusal, never deleted."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise Refusal(EXIT_SETTINGS, str(path) + ' exists and is not a socket; nothing was removed.')
    os.unlink(path)


# ---------- children ----------

def _high(fd: int) -> int:
    """The descriptor moved to 10 or above, close-on-exec, so a child's dup2 onto 0-4 never collides."""
    new = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(fd)
    return new


def spawn(argv, env, *, fds=None, stdin=None) -> int:
    """posix_spawn with `fds` ({child fd: parent fd}) placed exactly; stdin from `stdin` or /dev/null.
    Signals Python ignores (SIGPIPE, SIGXFSZ) are reset to their defaults for the child."""
    actions = [(os.POSIX_SPAWN_DUP2, stdin, 0) if stdin is not None
               else (os.POSIX_SPAWN_OPEN, 0, '/dev/null', os.O_RDONLY, 0)]
    for child, parent in (fds or {}).items():
        actions.append((os.POSIX_SPAWN_DUP2, parent, child))
    # Only the intended CDP/display/readiness channels survive exec, even if an inherited handle
    # was not CLOEXEC. Duplication precedes closing the parent ends.
    end = max([2, *(fds or {})]) + 1
    if hasattr(os, 'POSIX_SPAWN_CLOSEFROM'):
        actions.append((os.POSIX_SPAWN_CLOSEFROM, end))
    else:
        actions += [(os.POSIX_SPAWN_CLOSE, int(fd)) for fd in os.listdir(PROC / 'self/fd')
                    if fd.isdecimal() and int(fd) >= end]
    actions += [(os.POSIX_SPAWN_CLOSE, fd) for fd in range(3, end) if fd not in (fds or {})]
    return os.posix_spawn(argv[0], argv, env, file_actions=actions,
                          setsigdef=(signal.SIGPIPE, signal.SIGXFSZ, signal.SIGTERM, signal.SIGINT, signal.SIGHUP))


def describe(code: int) -> str:
    if code < 0:
        try:
            return 'killed by ' + signal.Signals(-code).name
        except ValueError:
            return 'killed by signal ' + str(-code)
    return 'exit status ' + str(code)


class Child:
    """A supervised child, reaped through its pidfd: `exited` resolves to its exit code (negative: signal)."""

    tracked = {}

    def __init__(self, name: str, pid: int):
        self.name, self.pid = name, pid
        self.loop = asyncio.get_running_loop()
        self.exited = self.loop.create_future()
        self.pidfd = os.pidfd_open(pid)
        self.tracked[pid] = self
        self.loop.add_reader(self.pidfd, self._reap)

    def _reap(self):
        if self.exited.done():
            return
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            pid, status = self.pid, None
        if pid == 0:
            return                       # not exited yet
        self._finished(status)

    def _finished(self, status):
        if self.exited.done():
            return
        self.tracked.pop(self.pid, None)
        self.loop.remove_reader(self.pidfd)
        os.close(self.pidfd)
        if status is None:
            self.exited.set_exception(RuntimeError(self.name + ': exit status unavailable'))
        else:
            self.exited.set_result(os.waitstatus_to_exitcode(status))

    @property
    def alive(self) -> bool:
        return not self.exited.done()

    def signal(self, sig):
        if self.alive:
            try:
                signal.pidfd_send_signal(self.pidfd, sig)
            except (ProcessLookupError, OSError):
                pass

    async def wait(self, timeout):
        try:
            await asyncio.wait_for(asyncio.shield(self.exited), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def stop(self, grace=TERM_GRACE) -> str:
        if not self.alive:
            self.exited.result()
            return 'had exited'
        self.signal(signal.SIGTERM)
        if await self.wait(grace):
            return 'stopped'
        self.signal(signal.SIGKILL)
        if not await self.wait(TERM_GRACE):
            raise RuntimeError(self.name + ': exit unconfirmed after SIGKILL')
        return 'killed after ' + str(grace) + ' s'


def reap_children():
    """PID 1 reaps adopted descendants too, preserving exact statuses of supervised children."""
    if not HELPER_WAIT.acquire(blocking=False):
        asyncio.get_running_loop().call_later(0.05, reap_children)
        return
    try:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if not pid:
                break
            child = Child.tracked.get(pid)
            if child is not None:
                child._finished(status)
    finally:
        HELPER_WAIT.release()


async def _read_line(fd: int, timeout: float) -> str:
    reader = asyncio.StreamReader()
    loop = asyncio.get_running_loop()
    transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(fd, 'rb', 0))
    try:
        return (await asyncio.wait_for(reader.readline(), timeout)).decode('utf-8', 'replace').strip()
    except asyncio.TimeoutError:
        return ''
    finally:
        transport.close()


async def supervise(stop: asyncio.Event, children: list) -> Child | None:
    """Wait for a deliberate stop (None) or for the first child that ends on its own."""
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait([stopped] + [c.exited for c in children], return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopped.cancel()
    if stop.is_set():
        return None
    return next(c for c in children if not c.alive)


def kill_remaining(children):
    """The last resort when a role ends abnormally (an exception, a cancelled task): no child outlives it."""
    for child in children:
        child.signal(signal.SIGKILL)


async def wind_down(children, why=None) -> int:
    """Stop the children (last started first): 0 after a deliberate stop, EXIT_FAILED when `why` (the
    child that ended on its own) is given."""
    if why is not None:
        log('<3>' + why.name + ' ended on its own (' + describe(why.exited.result()) + '); stopping the rest, and '
            'systemd starts the unit again.')
    notify('STOPPING=1')
    for child in reversed(children):
        if child.alive:
            log(child.name + ' ' + await child.stop() + '.')
        child.exited.result()             # an unavailable exit status never becomes a clean stop
    return 0 if why is None else EXIT_FAILED


# ---------- ce-browser-display.service ----------

async def run_display(stop: asyncio.Event) -> int:
    for program in (XVNC, OPENBOX):
        if not program.is_file():
            return refused(Refusal(EXIT_PROGRAM, str(program) + ' is missing: sudo omctl host update apply '
                                   '--missing installs it.'))
    number = paths().DISPLAY.lstrip(':')
    try:
        remove_socket(paths().VNC_SOCKET)
    except Refusal as refusal:
        return refused(refusal)
    # A fresh cookie at every start: a client that kept the old one is refused.
    write_private(paths().XAUTH, xauth_entries(number, os.urandom(16), socket.gethostname()))
    r, w = os.pipe2(os.O_CLOEXEC)
    r, w = _high(r), _high(w)
    xvnc = Child('Xvnc', spawn(xvnc_argv(3), session_env(), fds={3: w}))
    os.close(w)
    children = [xvnc]
    try:
        got = await _read_line(r, 30)
        if got != number:
            log('<3>Xvnc did not report display ' + paths().DISPLAY + ' as ready (it said ' + repr(got[:20]) + ').')
            await wind_down(children)
            return EXIT_FAILED
        rendered_config(OPENBOX_CONFIG, 'openbox.xml')
        children.append(Child('openbox', spawn(openbox_argv(), session_env())))
        notify('READY=1\nSTATUS=Display ' + paths().DISPLAY + ' (RFB on ' + str(paths().VNC_SOCKET) + ', no TCP)')
        log('Display ' + paths().DISPLAY + ' ready: Xvnc pid ' + str(xvnc.pid) + ', openbox pid ' + str(children[1].pid) + '.')
        return await wind_down(children, await supervise(stop, children))
    finally:
        kill_remaining(children)


# ---------- ce-browser-session.service ----------

def ensure_default_alias(address=None) -> None:
    """A login collection with no default alias gets it, so libsecret never prompts to create one."""
    address = address or 'unix:path=' + str(paths().BUS_SOCKET)
    base = [str(BUSCTL), '--address=' + address, '--timeout=10', '--no-pager']
    rc, out = _run(base + ['call', 'org.freedesktop.secrets', '/org/freedesktop/secrets', 'org.freedesktop.Secret.Service',
                           'ReadAlias', 's', 'default'])
    if rc == 0 and '"/"' in out:
        _run(base + ['call', 'org.freedesktop.secrets', '/org/freedesktop/secrets', 'org.freedesktop.Secret.Service',
                     'SetAlias', 'so', 'default', '/org/freedesktop/secrets/collection/login'])


async def run_session(stop: asyncio.Event) -> int:
    for program in (DBUS_DAEMON, KEYRING_DAEMON, BUSCTL):
        if not program.is_file():
            return refused(Refusal(EXIT_PROGRAM, str(program) + ' is missing: sudo omctl host update apply '
                                   '--missing installs it.'))
    folder = os.environ.get('CREDENTIALS_DIRECTORY')
    credential = Path(folder) / CREDENTIAL if folder else None
    if credential is None or not credential.is_file():
        return refused(Refusal(EXIT_KEYSTORE, 'the key store credential is not loaded (LoadCredentialEncrypted='
                               + CREDENTIAL + instances.prose('); run sudo omctl host browser setup apply.')))
    try:
        remove_socket(paths().BUS_SOCKET)
    except Refusal as refusal:
        return refused(refusal)
    (paths().XDG_RUNTIME / 'keyring').mkdir(mode=0o700, parents=True, exist_ok=True)
    r, w = os.pipe2(os.O_CLOEXEC)
    r, w = _high(r), _high(w)
    rendered_config(BUS_CONFIG, 'bus.conf')
    bus = Child('dbus-daemon', spawn(dbus_argv(3), session_env(), fds={3: w}))
    os.close(w)
    children = [bus]
    try:
        return await _session(stop, r, credential, children)
    finally:
        kill_remaining(children)


async def _session(stop, r, credential, children) -> int:
    bus = children[0]
    address = await _read_line(r, 15)
    if not address.startswith('unix:'):
        log(instances.prose('<3>The OM Browser session bus did not start (it printed ') + repr(address[:40]) + ').')
        await wind_down(children)
        return EXIT_FAILED
    # The password reaches the daemon on stdin from the credential file: never argv, environment or a log.
    secret = _high(os.open(credential, os.O_RDONLY | os.O_CLOEXEC))
    try:
        keyring = Child('gnome-keyring-daemon', spawn(keyring_argv(), session_env(), stdin=secret))
    finally:
        os.close(secret)
    children.append(keyring)
    state, detail = 'unreachable', 'not asked yet'
    for _ in range(120):
        if not keyring.alive:
            break
        await asyncio.to_thread(ensure_default_alias)
        state, detail = await asyncio.to_thread(keystore_state)
        if state in ('unlocked', 'locked'):
            break
        await asyncio.sleep(0.25)
    if state == 'locked':
        await wind_down(children)
        return refused(Refusal(EXIT_KEYSTORE, 'the login keyring stays locked (' + detail + '): the credential no '
                               'longer opens it. Nothing was replaced; see docs/site/BROWSER.md#key-store.'))
    if state != 'unlocked':
        log('<3>The Secret Service did not come up (' + state + ': ' + detail + ').')
        await wind_down(children, keyring if not keyring.alive else None)
        return EXIT_FAILED
    notify('READY=1\nSTATUS=Session bus ' + address + '; Secret Service unlocked')
    log('Session bus and key store ready: ' + detail + ' unlocked.')
    return await wind_down(children, await supervise(stop, children))


# ---------- ce-browser.service: Chromium and the bridge ----------

class Bridge:
    """Chromium's debugging pipe served as a WebSocket to one client at a time.

    Messages cross verbatim in both directions. The bridge reads only what it must: Target
    attach/detach events and the answers to a client's Target.attachToTarget and
    attachToBrowserTarget (the sessions it holds), the answers to its Target.createBrowserContext
    (the contexts it made), and the answers to its own commands, which use ids from BRIDGE_IDS and
    are never relayed. When a client goes, the bridge detaches what that client left attached, on the
    browser session (which answers even while a JavaScript dialog blocks a page; a page's own
    sessions go with it), resets auto-attach, target discovery, download behaviour and request
    interception, and disposes the contexts the client created; only then is the next client
    accepted."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.client = None
        self.peer = ''
        self.busy = False
        self.stopping = False
        self.sessions = {}       # sessionId -> parent sessionId (None: the browser session), in attach order
        self.contexts = []
        self.pending = {}        # a client's request id -> the method whose answer the bridge reads
        self.own = {}            # the bridge's own request id -> future
        self.stray = set()       # own ids whose answer has not come: dropped whenever it does
        self.next_id = BRIDGE_IDS
        self.server = None
        self.socket_path = None
        self.pipe_closed = asyncio.Event()
        self.handlers = set()

    async def attach(self, write_fd: int, read_fd: int):
        self.reader = asyncio.StreamReader(limit=ce_ws.MAX_MESSAGE + 1)
        self.rtransport, _ = await self.loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(self.reader),
                                                               os.fdopen(read_fd, 'rb', buffering=0))
        self.writer, _ = await self.loop.connect_write_pipe(asyncio.Protocol, os.fdopen(write_fd, 'wb', buffering=0))
        self.pump = asyncio.ensure_future(self._from_chrome())

    def close_pipe(self):
        """Close both pipe ends (the transports own the descriptors)."""
        self.writer.close()
        self.rtransport.close()

    def _to_chrome(self, data: bytes) -> bool:
        if self.pipe_closed.is_set() or self.writer.is_closing():
            return False
        self.writer.write(data + b'\0')
        return True

    async def command(self, method, params=None, *, session=None, timeout=5.0) -> dict:
        ident = self.next_id
        self.next_id += 1
        message = {'id': ident, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        future = self.loop.create_future()
        self.own[ident] = future
        try:
            if not self._to_chrome(json.dumps(message, separators=(',', ':')).encode()):
                return {'error': {'message': 'the browser pipe is closed'}}
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            self.stray.add(ident)
            return {'error': {'message': 'no answer within ' + str(timeout) + ' s'}}
        finally:
            self.own.pop(ident, None)

    def send_nowait(self, method, params=None):
        ident = self.next_id
        self.next_id += 1
        self.stray.add(ident)
        return self._to_chrome(json.dumps({'id': ident, 'method': method, 'params': params or {}},
                                          separators=(',', ':')).encode())

    async def _from_chrome(self):
        try:
            while True:
                try:
                    raw = await self.reader.readuntil(b'\0')
                except asyncio.LimitOverrunError as error:
                    await self._skip(error.consumed)
                    continue
                await self._chrome_message(raw[:-1])
        except asyncio.IncompleteReadError:
            pass
        finally:
            self.pipe_closed.set()
            for future in self.own.values():
                if not future.done():
                    future.set_result({'error': {'message': 'the browser pipe closed'}})

    async def _skip(self, consumed):
        """Drop a message larger than the bridge relays, and end the client's connection: its answer is lost."""
        await self.reader.readexactly(consumed)
        while True:
            try:
                await self.reader.readuntil(b'\0')
                break
            except asyncio.LimitOverrunError as error:
                await self.reader.readexactly(error.consumed)
        log('<4>Chromium sent a message over ' + str(ce_ws.MAX_MESSAGE) + ' bytes; it was dropped.')
        if self.client is not None:
            await self.client.close(ce_ws.TOO_BIG, 'Chromium sent a message too large to relay')

    async def _chrome_message(self, msg: bytes):
        tracked = b'Target.attachedToTarget' in msg or b'Target.detachedFromTarget' in msg
        if tracked or self.own or self.stray or self.pending or self.client is None:
            try:
                obj = json.loads(msg)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                ident = obj.get('id')
                if isinstance(ident, int) and ident in self.own:
                    future = self.own.pop(ident)
                    if not future.done():
                        future.set_result(obj)
                    return
                if isinstance(ident, int) and ident in self.stray:
                    self.stray.discard(ident)
                    return                   # a late answer to the bridge: never the client's
                parent = obj.get('sessionId') if isinstance(obj.get('sessionId'), str) else None
                if isinstance(ident, int) and (ident, parent) in self.pending:
                    asked = self.pending.pop((ident, parent))
                    result = obj.get('result') if isinstance(obj.get('result'), dict) else {}
                    if asked == 'Target.createBrowserContext' and isinstance(result.get('browserContextId'), str):
                        self.contexts.append(result['browserContextId'])
                    elif asked != 'Target.createBrowserContext' and isinstance(result.get('sessionId'), str):
                        self.sessions.setdefault(result['sessionId'], parent)
                method = obj.get('method')
                params = obj.get('params') if isinstance(obj.get('params'), dict) else {}
                if method == 'Target.attachedToTarget' and isinstance(params.get('sessionId'), str):
                    parent = obj.get('sessionId')
                    self.sessions[params['sessionId']] = parent if isinstance(parent, str) else None
                elif method == 'Target.detachedFromTarget' and isinstance(params.get('sessionId'), str):
                    self._discard_session(params['sessionId'])
        if self.client is not None:
            try:
                await self.client.send_text_bytes(msg)
            except (ConnectionError, OSError):
                pass                     # the client is leaving; its handler cleans up

    def _discard_session(self, session):
        gone = {session}
        changed = True
        while changed:
            changed = False
            for sid, parent in list(self.sessions.items()):
                if parent in gone and sid not in gone:
                    gone.add(sid)
                    changed = True
        for sid in gone:
            self.sessions.pop(sid, None)

    #: The client requests whose answers the bridge reads: the sessions and contexts they create.
    WATCHED = ('Target.attachToTarget', 'Target.attachToBrowserTarget', 'Target.createBrowserContext')

    def _observe_client(self, text: str):
        if 'BrowserContext' not in text and 'Target.attachTo' not in text:
            return
        try:
            obj = json.loads(text)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        method, ident = obj.get('method'), obj.get('id')
        session = obj.get('sessionId') if isinstance(obj.get('sessionId'), str) else None
        if method in self.WATCHED and isinstance(ident, int):
            self.pending[(ident, session)] = method
        elif method == 'Target.disposeBrowserContext' and session is None:
            context = (obj.get('params') or {}).get('browserContextId')
            if context in self.contexts:
                self.contexts.remove(context)

    async def serve(self, path: Path):
        remove_socket(path)
        self.socket_path = path
        self.server = await asyncio.start_unix_server(self._on_connect, path=str(path))
        os.chmod(path, 0o660)

    async def _on_connect(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        try:
            await self._handle(reader, writer)
        finally:
            self.handlers.discard(task)

    async def _handle(self, reader, writer):
        peer = _peer(writer)
        closing = self.stopping or self.pipe_closed.is_set()
        if closing or self.busy:
            log('Refused a CDP connection from ' + peer + ': ' + (instances.prose('OM Browser is stopping') if closing
                else 'another client (' + self.peer + ') is connected'))
            await ce_ws.refuse(reader, writer, 503 if closing else 409,
                               instances.prose('OM Browser is stopping.') if closing else
                               instances.prose('Another client is connected to OM Browser\'s CDP socket; it serves one at a time.'))
            return
        self.busy = True
        try:
            try:
                conn, _ = await ce_ws.server_accept(reader, writer)
            except ce_ws.HandshakeError as error:
                log('Refused a CDP connection from ' + peer + ': ' + str(error))
                return
            self.sessions.clear()
            self.contexts.clear()
            self.pending.clear()
            self.client, self.peer = conn, peer
            log('CDP client connected: ' + peer + '.')
            try:
                await self._from_client(conn)
            finally:
                self.client = None
                await conn.close(ce_ws.GOING_AWAY if self.stopping else ce_ws.NORMAL)
                if not self.stopping and not self.pipe_closed.is_set():
                    log('CDP client disconnected: ' + peer + '; ' + await self.cleanup() + '.')
        finally:
            self.busy = False
            self.peer = ''

    async def _from_client(self, conn):
        while True:
            try:
                message = await conn.recv()
            except ce_ws.ProtocolError as error:
                log('<4>CDP client broke the WebSocket protocol: ' + str(error))
                return
            if message is None:
                return
            if isinstance(message, bytes):
                await conn.close(ce_ws.UNSUPPORTED_DATA, 'CDP messages are text')
                return
            data = message.encode('utf-8')
            if b'\0' in data:
                await conn.close(ce_ws.INVALID_DATA, 'a NUL byte cannot cross the debugging pipe')
                return
            self._observe_client(message)
            if not self._to_chrome(data):
                await conn.close(ce_ws.INTERNAL, 'the browser has exited')
                return

    async def cleanup(self) -> str:
        """Undo what the departed client left switched on; Chromium does not on a shared pipe (Q1): its
        sessions stay attached, and targets started meanwhile wait for a debugger that never comes."""
        held = len(self.sessions)
        # The client's own sessions, newest first, on the browser session; a page's sessions (its frames
        # and workers) end with it. Detaching also releases a target that waits for a debugger.
        for session, parent in reversed(list(self.sessions.items())):
            if session in self.sessions and (parent is None or parent not in self.sessions):
                await self.command('Target.detachFromTarget', {'sessionId': session}, timeout=CLEANUP_TIMEOUT)
                self._discard_session(session)
        download_behavior = {'behavior': 'default'}
        for method, params in (('Target.setAutoAttach', {'autoAttach': False, 'waitForDebuggerOnStart': False,
                                                         'flatten': True}),
                               ('Target.setDiscoverTargets', {'discover': False}),
                               ('Browser.setDownloadBehavior', download_behavior),
                               ('Fetch.disable', {})):
            await self.command(method, params, timeout=CLEANUP_TIMEOUT)
        disposed = 0
        for context in list(self.contexts):
            answer = await self.command('Target.disposeBrowserContext', {'browserContextId': context},
                                        timeout=CLEANUP_TIMEOUT)
            disposed += 'result' in answer
        self.sessions.clear()
        self.contexts.clear()
        self.pending.clear()
        return ('released ' + str(held) + ' session(s), disposed ' + str(disposed) + ' browser context(s), reset '
                'auto-attach, target discovery, downloads and request interception')

    async def shutdown(self, code, reason):
        """No new clients; the connected one, if any, is closed with `code`."""
        self.stopping = True
        if self.server is not None:
            self.server.close()
        if self.client is not None:
            await self.client.close(code, reason)
        for task in list(self.handlers):
            try:
                await asyncio.wait_for(asyncio.shield(task), 5)
            except (asyncio.TimeoutError, Exception):
                pass
        if self.socket_path is not None:
            try:
                remove_socket(self.socket_path)
            except Refusal:
                pass


def _peer(writer) -> str:
    sock = writer.get_extra_info('socket')
    try:
        pid, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        return 'pid ' + str(pid) + ' uid ' + str(uid)
    except (OSError, AttributeError, struct.error):
        return 'an unknown peer'


async def graceful_close(bridge: Bridge, chrome: Child) -> str:
    """Browser.close first, so Chromium saves the session; then SIGTERM; then SIGKILL."""
    if not chrome.alive:
        chrome.exited.result()
        return 'had already exited'
    bridge.send_nowait('Browser.close')
    if await chrome.wait(CLOSE_GRACE):
        return 'closed gracefully'
    log('<4>Chromium did not close within ' + str(CLOSE_GRACE) + ' s; sending SIGTERM.')
    return await chrome.stop(TERM_GRACE)


async def run_browser(stop: asyncio.Event) -> int:
    try:
        settings = read_settings()
        facts = preflight(settings)
        await wait_for_closed_window(stop)
        if stop.is_set():
            return 0
        # A socket a previous run left goes now; anything else at that path refuses here, before Chromium starts.
        remove_socket(paths().CDP_SOCKET)
    except Refusal as refusal:
        return refused(refusal)
    flags = labs_experiments()
    if flags:
        log('<4>chrome://flags entries in the profile become switches at this start: ' + ', '.join(flags))
    cmd_r, cmd_w = os.pipe2(os.O_CLOEXEC)
    out_r, out_w = os.pipe2(os.O_CLOEXEC)
    cmd_r, cmd_w, out_r, out_w = (_high(fd) for fd in (cmd_r, cmd_w, out_r, out_w))
    try:
        pid = spawn(chromium_argv(settings), chromium_env(), fds={3: cmd_r, 4: out_w})
    except OSError:
        os.close(cmd_w)
        os.close(out_r)
        raise
    finally:
        os.close(cmd_r)
        os.close(out_w)
    chrome = Child('Chromium', pid)
    bridge = Bridge()
    await bridge.attach(cmd_w, out_r)
    extension = settings.get('extension')
    log('Chromium ' + facts['installed'] + ' started (pid ' + str(pid) + ') on ' + paths().DISPLAY + ', profile ' + str(paths().PROFILE)
        + (', extension ' + extension if extension else '') + '.')
    try:
        started = asyncio.ensure_future(bridge.command('Browser.getVersion', timeout=START_TIMEOUT))
        await asyncio.wait([started, chrome.exited], return_when=asyncio.FIRST_COMPLETED)
        answer = started.result() if started.done() else None
        if answer is None or 'result' not in answer:
            started.cancel()
            log('<3>Chromium did not answer on its debugging pipe (' + (describe(chrome.exited.result())
                if not chrome.alive else str((answer or {}).get('error'))[:160]) + ').')
            await chrome.stop()
            return EXIT_FAILED
        await bridge.serve(paths().CDP_SOCKET)
        product = answer['result'].get('product', 'Chromium')
        notify('READY=1\nSTATUS=' + product + '; CDP on ' + str(paths().CDP_SOCKET) + ', one client at a time')
        log(product + ' ready; CDP on ' + str(paths().CDP_SOCKET) + ' (one client at a time).')
        ended = await supervise(stop, [chrome])
        if ended is not None:
            log('<3>Chromium exited on its own (' + describe(chrome.exited.result()) + '); systemd starts it again.')
            await bridge.shutdown(ce_ws.INTERNAL, 'the browser exited')
            return EXIT_FAILED
        notify('STOPPING=1')
        await bridge.shutdown(ce_ws.GOING_AWAY, instances.prose('OM Browser is stopping'))
        log('Stopped on request: Chromium ' + await graceful_close(bridge, chrome) + '.')
        return 0
    finally:
        if chrome.alive:
            await chrome.stop()
        bridge.close_pipe()


ROLES = {'display': run_display, 'session': run_session, 'browser': run_browser}


async def _main(role) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, stop.set)
    if os.getpid() == 1:
        loop.add_signal_handler(signal.SIGCHLD, reap_children)
    return await ROLES[role](stop)


def close_inherited():
    """No outside root, cwd, stage, socket or token descriptor survives launcher entry."""
    os.chdir('/')
    fd = os.open('/dev/null', os.O_RDONLY | os.O_CLOEXEC)
    os.dup2(fd, 0)
    if fd > 2:
        os.close(fd)
    inherited = [int(n) for n in os.listdir(PROC / 'self/fd') if n.isdecimal()]
    os.closerange(3, max([3, *inherited]) + 1)
    rejected = False
    for fd in (1, 2):
        try:
            info = os.fstat(fd)
            writable_pipe = stat.S_ISFIFO(info.st_mode) and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY
            null = stat.S_ISCHR(info.st_mode) and info.st_rdev == os.stat('/dev/null').st_rdev
            if writable_pipe or null:
                continue
            if stat.S_ISSOCK(info.st_mode):
                with socket.socket(fileno=os.dup(fd)) as channel:
                    if channel.getpeername() == '/run/systemd/journal/stdout':
                        continue
        except OSError:
            pass
        # Sanitize BOTH outputs before reporting refusal: stderr itself may be an unapproved
        # stage/file handle, and a readable stdout pipe could expose inherited token bytes.
        replacement = os.open('/dev/null', os.O_WRONLY | os.O_CLOEXEC)
        os.dup2(replacement, fd)
        if replacement != fd:
            os.close(replacement)
        rejected = True
    if rejected:
        raise Refusal(EXIT_SETTINGS, 'stdout/stderr must be the journal, a pipe or /dev/null')


def require_private_process_view():
    if os.getpid() != 1 or os.readlink(PROC / 'self') != '1':
        raise Refusal(EXIT_SETTINGS, 'PrivatePIDs and its private /proc are required; activation is pending')


def _unit_process(pid):
    """Skip only a host PID proved in this browser unit by both kernel cgroup facts."""
    if type(pid) is not int or pid <= 0:
        raise ValueError('no host holder PID')
    group = '/ce.slice/' + instances.current().slice + '/' + instances.current().unit()
    membership = (PROC / str(pid) / 'cgroup').read_text().strip()
    members = (CGROUP / group.lstrip('/') / 'cgroup.procs').read_text().split()
    if not re.fullmatch(r'0::/[^\n]*', membership) or any(not p.isdecimal() or int(p) <= 0 for p in members):
        raise ValueError('invalid kernel cgroup facts')
    if membership == '0::' + group and str(pid) not in members:
        raise ValueError('holder left the unit cgroup during observation')
    return membership == '0::' + group


def _pre_stop_holders():
    """Complete process and kernel lock walks; an earlier unit holder cannot mask a later one."""
    profile = paths().PROFILE
    identity, managed = profile.stat(), _managed(profile)
    for process in PROC.iterdir():
        try:
            if process.name.isdecimal() and not _unit_process(int(process.name)):
                found = _process_holder(process, identity, managed)
                if found:
                    return found
        except (OSError, ValueError):
            if _present(process) is not False:
                raise
    files = _profile_inodes(profile)
    if files is None:
        raise ValueError('profile file identities unavailable')
    # /proc/locks lists EVERY holder/range, including overlapping readers of the same file.
    refreshed = None
    rows = [line.split() for line in (PROC / 'locks').read_text().splitlines()]
    holders = {(fields[4], fields[5]) for fields in rows if fields[1] != '->'}
    for fields in rows:
        if fields[1] == '->':
            continue  # a waiter, not a holder
        major, minor, inode = fields[5].split(':')
        if (int(major, 16), int(minor, 16), int(inode)) in files:
            try:
                if not _unit_process(int(fields[4])):
                    return {'state': 'live'}
            except (OSError, ValueError):
                if int(fields[4]) <= 0 or _present(PROC / fields[4]) is not False:
                    raise
                if refreshed is None:
                    # Ordinals shift when unrelated locks change; only PID plus dev:inode identifies this lock.
                    refreshed = {(parts[4], parts[5]) for row in (PROC / 'locks').read_text().splitlines()
                                 for parts in [row.split()] if parts[1] != '->'}
                    # A refresh can replace the vanished lock with another profile lock. Refuse
                    # this unstable snapshot, including flock locks F_OFD_GETLK cannot backstop.
                    for _, key in refreshed - holders:
                        major, minor, inode = key.split(':')
                        if (int(major, 16), int(minor, 16), int(inode)) in files:
                            raise ValueError('new profile lock appeared during refresh')
                if (fields[4], fields[5]) in refreshed:
                    raise
    locks = profile_locks(profile)
    if locks['state'] == 'held' and not _unit_process(locks.get('holder_pid')):
        return _held(locks)
    return locks if locks['state'] == 'unknown' else {'state': 'free'}


def _profile_lock_check(pre_stop=False) -> int:
    """0 starts; a definite holder (live, foreign) is 13, which as ExecCondition= is a terminal skip; a
    profile that cannot be proved unused is 255, a failure that Restart=on-failure retries."""
    lock = lock_state()
    if pre_stop:
        try:
            if lock['state'] == 'live' and _unit_process(lock.get('host_pid')):
                lock = {'state': 'free'}
            if lock['state'] not in ('unknown', 'live'):
                lock = _pre_stop_holders()
        except (OSError, ValueError, KeyError, IndexError):
            lock = {'state': 'unknown', 'detail': 'holder PID or browser unit cgroup facts unavailable'}
    if pre_stop and lock['state'] not in ('unknown', 'live'):
        return 0  # Other launch refusals remain the post-stop ExecCondition's authority.
    if lock['state'] == 'unknown':
        raise Refusal(EXIT_PROFILE_UNKNOWN, 'host profile-check: SingletonLock unknown'
                      + (' (' + lock['detail'] + ')' if lock.get('detail') else '') + '; retried')
    if lock['state'] not in ('free', 'stale'):
        raise Refusal(EXIT_PROFILE_IN_USE, 'host profile-check: SingletonLock ' + lock['state'])
    return 0


def host_profile_check(owner_uid=None, owner_gid=None, pre_stop=False) -> int:
    """Read-only phase after the fixed entry proves the namespace and permanently drops root.

    Do not stat PID 1's namespace here: a cap-less owner cannot dereference that ptrace-gated link.
    Exec preserves the proven process view; no caller-supplied namespace label or override carries it.
    """
    uid = os.getuid() if owner_uid is None else owner_uid
    gid = os.getgid() if owner_gid is None else owner_gid
    try:
        status = dict(line.split(':', 1) for line in (PROC / 'self/status').read_text().splitlines() if ':' in line)
        safe = (uid > 0 and gid > 0 and os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3
                and [int(v) for v in status['Uid'].split()] == [uid] * 4
                and [int(v) for v in status['Gid'].split()] == [gid] * 4
                and int(status['NoNewPrivs']) == 1
                and all(int(status[name], 16) == 0 for name in ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb')))
    except (OSError, KeyError, ValueError):
        raise Refusal(EXIT_SETTINGS, 'profile-reader kernel privilege facts are unavailable (UNKNOWN)') from None
    if not safe:
        raise Refusal(EXIT_SETTINGS, 'profile-reader requires permanent owner IDs, no capabilities and NNP')
    return _profile_lock_check(pre_stop=pre_stop)


def _owner_profile_entry(instance_name, pre_stop=False) -> int:
    """Fixed post-setpriv program, not a launcher CLI override or a privileged reader."""
    with instances.selected(instance_name):
        try:
            close_inherited()
            try:
                account = pwd.getpwnam(OWNER)
            except (OSError, KeyError):
                raise Refusal(EXIT_SETTINGS, 'profile-reader owner identity unavailable (UNKNOWN)') from None
            return host_profile_check(account.pw_uid, account.pw_gid, pre_stop=pre_stop)
        except Refusal as error:
            return refused(error)


def _require_manager_process_view():
    """Privileged kernel-only prelude; never resolve or inspect any profile path here."""
    if os.getresuid() != (0, 0, 0):
        raise Refusal(EXIT_SETTINGS, 'profile-check requires the fixed privileged manager entry')
    try:
        same = os.path.samestat((PROC / 'self/ns/pid').stat(), (PROC / '1/ns/pid').stat())
        if os.getpid() == 1 or not same:
            raise Refusal(EXIT_SETTINGS, 'profile-check requires the service manager process view')
    except OSError as error:
        raise Refusal(EXIT_SETTINGS, 'profile-check namespace proof unavailable (UNKNOWN, errno '
                      + str(error.errno) + ')') from None


def profile_check_argv(pre_stop=False) -> list:
    """Fixed drop/entry shared by ExecCondition and restart; no profile or namespace override."""
    code = ('import sys; sys.path.insert(0, ' + repr(str(Path(__file__).resolve().parent)) + '); '
            'import ce_browser_launch as L; sys.exit(L._owner_profile_entry('
            + repr(instances.current().name) + (', pre_stop=True' if pre_stop else '') + '))')
    return ['/usr/bin/setpriv', '--reuid=' + OWNER, '--regid=' + OWNER,
            '--clear-groups', '--inh-caps=-all', '--ambient-caps=-all', '--bounding-set=-all',
            '--no-new-privs', '--', '/usr/bin/python3', '-I', '-c', code]


def _manager_profile_check() -> int:
    """The '+' condition reads ONLY namespace kernel facts as root; profile reads follow exec/drop."""
    _require_manager_process_view()
    try:
        argv = profile_check_argv()
        os.execve(argv[0], argv, {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'})
    except OSError as error:
        raise Refusal(EXIT_SETTINGS, 'profile-reader privilege drop could not start (UNKNOWN: '
                      + type(error).__name__ + ')') from None
    raise Refusal(EXIT_SETTINGS, 'profile-reader exec returned without a verified drop')


def _manager_download_mount_check() -> int:
    """Privileged read-only host-namespace check of main's 2 GB download staging cap.

    Gated on trusted persisted activation state: genuinely unmigrated hosts pass so ordinary
    restarts continue on existing staging; committed or corrupt/unsafe/interrupted states fail
    closed with no fallback to uncapped /home.
    """
    if instances.current() != instances.MAIN:
        raise Refusal(EXIT_SETTINGS, 'download-mount-check applies only to main OM Browser')
    if os.getresuid() != (0, 0, 0):
        raise Refusal(EXIT_SETTINGS, 'download-mount-check requires the fixed privileged manager entry')
    result = download_cap.check_startup_mount(mountpoint=paths().DOWNLOADS, proc=PROC)
    if not result['ok']:
        raise Refusal(EXIT_SETTINGS, 'download staging mount check failed (' + result['state'] + '): '
                      + result['detail'] + '. No fallback to uncapped /home is permitted.')
    return 0


def _entry(argv) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in (*ROLES, 'profile-check', 'download-mount-check'):
        print('usage: ce-browser-launch display | session | browser', file=sys.stderr)
        return 2
    try:
        close_inherited()
        if argv == ['profile-check']:
            return _manager_profile_check()
        if argv == ['download-mount-check']:
            return _manager_download_mount_check()
        if argv[0] in ('browser', 'display', 'session'):
            require_private_process_view()
        return asyncio.run(_main(argv[0]))
    except Refusal as error:
        return refused(error)


def main(argv=None) -> int:
    try:
        instance, rest = instances.from_argv(list(sys.argv[1:] if argv is None else argv))
    except instances.UnknownInstance as error:
        log(str(error))
        return 2
    with instances.selected(instance):
        return _entry(rest)
