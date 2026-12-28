"""OM Hermes program lifecycle: build a release side by side, stage it, activate it with a
Hermes-only transaction, roll the runtime back, and recover an interrupted activation.

Program and personal state are separate. Releases live in root-owned /opt/om-hermes; the
only personal state touched here is the SQLite-safe snapshot taken, as om-hermes, before an
activation. Orca is never stopped, started or inspected by anything in this module.

Who calls what:
- plain `update apply` calls stage(): build the reviewed pin and promote it only while
  Hermes is stopped. A running Hermes is left alone and reported ACTIVATION PENDING.
- `host hermes restart apply` calls activate(): the staged release, or a plain restart.
- `update apply --system` calls system_update(): the newest verified stable upstream release,
  built and activated side by side. It is the only service --system restarts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

import om_hermes_paths as hp
from om_core import atomic, boot_id, capture, iso_now, lock, run
from omctl.style import echo

TERMINAL = ('accepted', 'rolled-back')
#: The only account whose files and journal are trusted; a test substitutes its own uid.
TRUSTED_UID = 0
RESTART = 'sudo omctl host hermes restart apply'
#: Only these two activate a staged release; a boot start or a chat's hand-back runs `current`.
ACTIVATE_HINT = 'activate it with sudo omctl host hermes restart apply (or start apply when stopped)'
#: Reentrancy belongs to the thread that holds management(); another thread in this process waits at the gate.
_HELD = threading.local()
_GATE = threading.Lock()
MANAGEMENT_TIMEOUT = 30
CONFIGURE_RESTART_ENV = 'OM_HERMES_CONFIGURE_RESTART'
UPSTREAM_RAW = 'https://raw.githubusercontent.com/NousResearch/hermes-agent/'


def _depth() -> int:
    """How deeply this thread is inside management() (0 when it does not hold it)."""
    return getattr(_HELD, 'depth', 0)


@contextlib.contextmanager
def management():
    """One Hermes lifecycle change at a time, across processes (hp.LOCK) and threads (the gate); reentrant only
    within the thread that holds it. Waiting for either keeps the one 30 s limit and lock()'s error."""
    if _depth():
        _HELD.depth += 1
        try:
            yield
        finally:
            _HELD.depth -= 1
        return
    deadline = time.monotonic() + MANAGEMENT_TIMEOUT
    if not _GATE.acquire(timeout=MANAGEMENT_TIMEOUT):
        raise ValueError('Another operation holds ' + str(hp.LOCK) + '; wait for it, do not run concurrently.')
    try:
        with lock(hp.LOCK, timeout=max(0.0, deadline - time.monotonic())):
            _HELD.depth = 1
            try:
                yield
            finally:
                _HELD.depth = 0
    finally:
        _GATE.release()


def _settings_identity(st):
    return [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns]


def settings_version():
    """Return the identity and exact bytes of the current settings file."""
    fd = os.open(hp.SETTINGS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Hermes settings must be a regular file.')
        data = file.read()
        identity = _settings_identity(st)
        try:
            current = _settings_identity(hp.SETTINGS.lstat())
        except FileNotFoundError:
            current = None
        if identity != current:
            raise ValueError('Hermes settings changed while being read.')
    return {'file': identity, 'sha256': hashlib.sha256(data).hexdigest()}, data


@contextlib.contextmanager
def publish_settings(data: bytes):
    """Publish root-only settings atomically and keep their inode open across the restart."""
    hp.SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=hp.SETTINGS.parent, prefix='.' + hp.SETTINGS.name + '.', delete=False) as file:
        temporary = pathlib.Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, hp.SETTINGS)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        yield {'file': _settings_identity(os.fstat(file.fileno())), 'sha256': hashlib.sha256(data).hexdigest()}


def detail(error) -> str:
    from om_redact import sanitize
    return sanitize(type(error).__name__ + ': ' + str(error))[0][:400]


# ---------- the account and units ----------

def account():
    """(uid, gid) of om-hermes, or None when the release has not created it yet."""
    import pwd
    try:
        entry = pwd.getpwnam(hp.USER)
    except KeyError:
        return None
    return entry.pw_uid, entry.pw_gid


def unit_argv(kind, user, props, env, argv, *, pipe=True, pty=False, extra=()):
    """One transient unit. PID1 builds it; nothing here runs as the target user directly."""
    unit = hp.PREFIX[kind] + uuid.uuid4().hex[:12]
    out = ['systemd-run', '--quiet', '--wait', '--collect', '--unit=' + unit,
           '--uid=' + user, '--gid=' + user, '--service-type=exec']
    out.append('--pty' if pty else '--pipe' if pipe else '--no-block')
    from om_owner_pts import resolve_properties
    for prop in resolve_properties(list(props) + list(extra), unit):
        out.append('--property=' + prop)
    for key, value in env.items():
        out.append('--setenv=' + key + '=' + value)
    return unit, out + ['--', *argv]


def guided(props) -> bool:
    return any(str(p).startswith('BindReadOnlyPaths=') and str(hp.GUIDE_TARGET) in str(p) for p in props)


def ensure_guide_target(sudo=False, runner=None):
    """Before any unit that mounts CE's guide: its mount point exists, created by om-hermes in a unit without
    the mount. systemd would otherwise create a missing target, and with it ~/.hermes, owned by root (the
    fresh-install check caught that on a fresh machine). Root skips it when the folder is there;
    the owner (sudo) cannot look, so it always asks."""
    if not sudo:
        try:
            if stat.S_ISDIR(os.lstat(hp.GUIDE_TARGET).st_mode):
                return
        except OSError:
            pass
    unit, args = unit_argv('probe', hp.USER, hp.service_props(guide=False), hp.service_env(),
                           ['/usr/bin/mkdir', '-p', '-m', '0700', str(hp.GUIDE_TARGET)])
    p = (runner or run)((['sudo', '-n'] if sudo else []) + args, check=False, timeout=60, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE)
    if p.returncode:
        raise ValueError('The guide\'s mount point could not be created in the Hermes home: '
                         + (p.stderr or p.stdout or '').strip()[-200:])


def as_hermes(argv, *, env=None, props=None, timeout=300, stdin=None, kind='probe', extra=()):
    """Run argv as om-hermes with the service's confinement; (rc, stdout, stderr)."""
    # Helper units (inventory, capture, restore, probes) never get the read-only guide mount: they read and move
    # the home itself, and CE's guide is not part of it.
    props = props if props is not None else hp.service_props(guide=False)
    if guided(list(props) + list(extra)):
        ensure_guide_target()
    unit, args = unit_argv(kind, hp.USER, props, env if env is not None else hp.service_env(), argv, extra=extra)
    try:
        p = run(args, check=False, timeout=timeout, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        stop_unit(unit)
        raise ValueError(argv[-1] + ' did not finish within ' + str(timeout) + ' s; its unit was stopped.') from None
    return p.returncode, p.stdout, p.stderr


def stop_unit(unit):
    """A timed-out client does not stop its transient unit; this does, so nothing keeps running."""
    capture(['systemctl', 'stop', unit + '.service'], timeout=60)


def investigations() -> list[str]:
    """Monitor investigation units that are loaded now (om_monitor): an owner chat stops them first."""
    rc, out = capture(['systemctl', 'list-units', '--no-legend', '--plain', hp.PREFIX['investigate'] + '*.service'])
    return [line.split()[0] for line in out.splitlines() if line.strip()] if rc == 0 else []


def older(a: dict, b: dict, *, reviewed=None) -> bool:
    """Whether pin a is an older upstream release than pin b."""
    if bool(hp.CALENDAR_TAG.fullmatch(a['tag'])) != bool(hp.CALENDAR_TAG.fullmatch(b['tag'])):
        if reviewed not in (a, b):
            raise ValueError('Hermes tag schemes differ; a reviewed migration of the runtime is required.')
        semantic = b if hp.CALENDAR_TAG.fullmatch(a['tag']) else a
        if semantic['tag'] != 'v' + semantic['version'] or a['version'] == b['version']:
            raise ValueError('The reviewed migration cannot order these Hermes application versions.')
        return tuple(int(n) for n in a['version'].split('.')) < tuple(int(n) for n in b['version'].split('.'))
    from om_toolchain import version_order
    return version_order(hp.identity(a), hp.identity(b), 'hermes') < 0


def service():
    """ActiveState, MainPID and InvocationID of om-hermes.service; raises when unreadable."""
    rc, out = capture(['systemctl', 'show', hp.UNIT, '-pActiveState', '-pMainPID', '-pInvocationID',
                       '-pLoadState', '-pUnitFileState'])
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if rc or 'ActiveState' not in props:
        raise ValueError('Cannot inspect ' + hp.UNIT + '.')
    return props


def active() -> bool:
    return service().get('ActiveState') in ('active', 'activating', 'reloading')


def chats() -> list[str]:
    """Owner-launched chat units that are open: running, starting, stopping, or waiting with a
    queued start (a chat waits for the gateway to stop first). An unanswerable query refuses
    rather than reading as "no chat", because every caller uses it as a guard."""
    rc, out = capture(['systemctl', 'list-units', '--all', '--no-legend', '--plain', hp.PREFIX['chat'] + '*.service'])
    if rc:
        raise ValueError('Cannot list Hermes chat units: ' + out.strip()[:200])
    open_ = []
    for name in (line.split()[0] for line in out.splitlines() if line.strip()):
        rc, show = capture(['systemctl', 'show', name, '-p', 'ActiveState', '-p', 'Job'])
        props = dict(line.split('=', 1) for line in show.splitlines() if '=' in line)
        if rc:
            raise ValueError('Cannot read the state of ' + name + '.')
        if props.get('Job') or props.get('ActiveState') not in ('inactive', 'failed'):
            open_.append(name)
    return open_


# ---------- lifecycle: who owns the Hermes home right now ----------

GATEWAY_PROPS = ('ActiveState', 'SubState', 'Job', 'UnitFileState', 'LoadState', 'MainPID', 'NRestarts',
                 'StateChangeTimestampMonotonic')
TRANSITION_LIMIT = 120          # seconds a start, stop or hand-back may take before it is a fault
CHAT_PROPS = ('ActiveState', 'SubState', 'Job', 'User', 'Slice', 'ControlGroup', 'Conflicts', 'OnSuccess',
              'MainPID', 'ExecStart')


def _show(unit, names):
    rc, out = capture(['systemctl', 'show', unit, *('-p' + n for n in names)])
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if rc or 'ActiveState' not in props:
        raise ValueError('Cannot inspect ' + unit + ': ' + out.strip()[:160])
    return props


def _process_is_hermes(pid: str, name: str, proc=pathlib.Path('/proc')) -> bool | None:
    """Whether the unit's main process runs as om-hermes in that unit's own cgroup (world-readable
    /proc facts); None when it cannot be read."""
    try:
        status = (proc / pid / 'status').read_text()
        uid = int(next(line.split()[1] for line in status.splitlines() if line.startswith('Uid:')))
        cgroup = next(line[3:] for line in (proc / pid / 'cgroup').read_text().splitlines() if line.startswith('0::'))
        acct = account()
        return acct is not None and uid == acct[0] and cgroup == hp.CGROUP_PREFIX + name
    except (OSError, ValueError, StopIteration):
        return None


def verified_chat(name, props) -> str | None:
    """Why this unit is not the owner-launched chat the launcher starts, or None when it is.

    Every fact comes from PID1 or /proc, never from the name alone: the launcher runs chats as
    om-hermes, directly in om-hermes.slice, conflicting with the gateway (om_hermes.chat)."""
    if not hp.CHAT_UNIT.fullmatch(name):
        return 'not a chat unit name'
    if props.get('User') != hp.USER:
        return 'runs as ' + repr(props.get('User'))
    if props.get('Slice') != hp.SLICE or props.get('ControlGroup') != hp.CGROUP_PREFIX + name:
        return 'outside om-hermes.slice'
    if hp.UNIT not in props.get('Conflicts', '').split():
        return 'does not conflict with the gateway'
    m = re.search(r'(?:^|[{;]\s*)path=(\S+)', props.get('ExecStart', ''))
    program = pathlib.PurePosixPath(m.group(1)) if m else None
    released = (program is not None and len(program.parts) == len(hp.RELEASES.parts) + 4
                and program.parents[3] == pathlib.PurePosixPath(hp.RELEASES)
                and program.parts[-3:] == ('venv', 'bin', 'hermes'))
    if program != pathlib.PurePosixPath(hp.CURRENT / 'venv/bin/hermes') and not released:
        return 'does not run the installed Hermes'
    pid = props.get('MainPID', '0')
    if not pid.isdigit() or int(pid) <= 0:
        return 'has no main process'
    if _process_is_hermes(pid, name) is False:
        return 'main process is not om-hermes in this unit'
    return None


def _hold(enabled):
    """What the records say about a stopped gateway, as (kind, detail):
    ('active', …) an activation whose controller still runs; ('held', …) an interrupted or failed
    activation, or a failed restore while the unit stays disabled (every failed restore disables
    it; start apply enables it again, which ends that hold); ('unreadable', …) a record that
    exists but cannot be trusted; ('unknown', …) the root-only records are closed here; or None."""
    try:
        j = read_journal()
    except PermissionError:
        return 'unknown', 'the hold records need sudo'
    except (OSError, ValueError) as e:
        return 'unreadable', 'the activation journal is unreadable (' + detail(e) + ')'
    if j and j['phase'] not in TERMINAL:
        where = 'activation ' + j['id'][:8] + ' at ' + j['phase']
        if _controller_alive(j):
            return 'active', where + ', still running'
        return 'held', where + ' (docs/agents/HERMES.md, "Hold after a failed activation")'
    if enabled == 'enabled':
        return None
    try:
        text = hp.PRESERVATIONS.read_text()
    except FileNotFoundError:
        return None
    except PermissionError:
        return 'unknown', 'the hold records need sudo'
    except OSError as e:
        return 'unreadable', 'the preservation log is unreadable (' + type(e).__name__ + ')'
    restores = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue                     # a torn last line from a crash is not a verdict
        if isinstance(row, dict) and row.get('kind') == 'restore':
            restores.append(row)
    if restores and restores[-1].get('result') == 'held':
        return 'held', ('the restore of ' + str(restores[-1].get('commit', '?'))[:12] + ' failed; '
                        + str(restores[-1].get('rollback') or 'the previous state was kept')
                        + ' (docs/agents/HERMES.md, "Preservation and restore")')
    return None


def lifecycle() -> dict:
    """Who owns the Hermes home right now, for status, host check and update status alike.

    mode is one of gateway, interactive, transition, stopped, held, outage, conflict or unknown,
    and level the host-check verdict for it. The gateway is read before and after the chat units,
    so a change in between reads as a transition rather than a guess."""
    out = {'mode': 'unknown', 'level': 'NOT_TESTED', 'detail': '', 'gateway': None, 'enabled': None,
           'chat': None, 'chat_release': None}
    try:
        first = _show(hp.UNIT, GATEWAY_PROPS)
        rc, listing = capture(['systemctl', 'list-units', '--all', '--no-legend', '--plain',
                               hp.PREFIX['chat'] + '*.service', hp.PREFIX['investigate'] + '*.service'])
        if rc:
            raise ValueError('Cannot list Hermes chat units: ' + listing.strip()[:160])
        listed = [line.split()[0] for line in listing.splitlines() if line.strip()]
        names = [n for n in listed if not hp.INVESTIGATE_UNIT.fullmatch(n)]
        units = {name: _show(name, CHAT_PROPS) for name in names}
        probes = {name: _show(name, ('ActiveState', 'Job')) for name in listed if hp.INVESTIGATE_UNIT.fullmatch(name)}
        second = _show(hp.UNIT, GATEWAY_PROPS)
    except ValueError as e:
        out['detail'] = 'not inspectable: ' + str(e)
        return out
    state, job, enabled = second['ActiveState'], second.get('Job', ''), second.get('UnitFileState')
    out.update(gateway=state, enabled=enabled)
    moving = [n for n, p in units.items() if p.get('Job') or p['ActiveState'] in ('activating', 'deactivating', 'reloading')]
    live = {n: p for n, p in units.items() if p['ActiveState'] == 'active' and not p.get('Job')}
    verified = [n for n, p in live.items() if verified_chat(n, p) is None]
    strangers = {n: verified_chat(n, p) for n, p in live.items() if n not in verified}

    def verdict(mode, level, text):
        out.update(mode=mode, level=level, detail=text)
        if strangers:
            out['detail'] += '; not an OS chat: ' + ', '.join(n + ' (' + why + ')' for n, why in strangers.items())
            if out['level'] in ('PASS', 'INFO'):
                out['level'] = 'WARN'
        return out

    if second.get('LoadState') == 'not-found':
        return verdict('stopped', 'INFO', hp.UNIT + ' is not installed (sudo omctl host hermes start apply)')
    if (first['ActiveState'], first.get('Job', '')) != (state, job):
        return verdict('transition', 'WARN', 'the gateway changed from ' + first['ActiveState'] + ' to ' + state
                       + ' while it was read; check again')
    gateway_up = state in ('active', 'reloading')
    # A monitor investigation (om_monitor) holds the home the way a chat does, for at most 600 s.
    investigating = [n for n, p in probes.items() if p.get('Job') or p['ActiveState'] in ('active', 'activating')]
    if investigating and not verified and not gateway_up:
        return verdict('investigation', 'PASS', investigating[0] + ' holds the Hermes home for a bounded OS '
                       'investigation; the gateway returns when it ends')
    if len(verified) > 1:
        return verdict('conflict', 'FAIL', 'more than one chat owns the Hermes home: ' + ', '.join(verified))
    if verified and state != 'inactive' and state != 'failed':
        return verdict('conflict', 'FAIL', 'the gateway (' + state + ') and ' + verified[0] + ' run on the home together')
    if state == 'activating' and second.get('SubState', '').startswith('auto-restart'):
        return verdict('outage', 'FAIL', 'the gateway keeps failing and restarting (' + second.get('NRestarts', '?')
                       + ' restarts); see sudo omctl host hermes status')
    if job or state in ('activating', 'deactivating') or moving:
        try:
            stamp = int(second.get('StateChangeTimestampMonotonic') or 0)
        except ValueError:
            stamp = 0
        since = (time.monotonic() * 1e6 - stamp) / 1e6 if stamp else 0    # no timestamp: no claim
        if since > TRANSITION_LIMIT and (job or state in ('activating', 'deactivating')):
            return verdict('outage', 'FAIL', 'the gateway has been ' + state + ' for ' + str(int(since)) + ' s')
        return verdict('transition', 'WARN', 'in transition (gateway ' + state + (', job ' + job if job else '')
                       + (', ' + ', '.join(moving) + ' starting or stopping' if moving else '') + '); check again')
    if verified:
        chat = units[verified[0]]
        out['chat'] = verified[0]
        release, _ = process_release(chat['MainPID'])
        try:
            if release is not None:
                out['chat_release'] = hp.identity(marker(release)['pin'])
        except (OSError, ValueError, KeyError):
            pass        # the release marker is unreadable: the running release stays unnamed
        hands_back = hp.UNIT in chat.get('OnSuccess', '').split()
        if hands_back or enabled != 'enabled':
            return verdict('interactive', 'PASS', verified[0] + ' owns the Hermes home; the Telegram gateway is paused'
                           + (' and returns when the chat ends' if hands_back else ''))
        return verdict('interactive', 'WARN', verified[0] + ' owns the Hermes home, but the gateway was not running '
                       'when it started and does not come back when it ends')
    if gateway_up:
        return verdict('gateway', 'PASS', 'the Telegram gateway owns the Hermes home')
    kind, why = _hold(enabled) or (None, '')
    if kind == 'active':
        return verdict('transition', 'WARN', 'a Hermes lifecycle change is running (' + why + ')')
    if kind == 'held':
        return verdict('held', 'WARN', 'stopped and held: ' + why)
    if enabled != 'enabled':
        return verdict('stopped', 'INFO', 'stopped and ' + str(enabled) + ' (sudo omctl host hermes start apply)'
                       + ('; ' + why if kind in ('unknown', 'unreadable') else ''))
    if kind == 'unknown':
        # An outage or a recorded hold: both need the owner, and telling them apart needs sudo.
        return verdict('outage-or-held', 'WARN', 'the gateway is enabled but ' + state + ' and no chat owns the '
                       'home; sudo omctl host check tells an outage from a recorded hold')
    if kind == 'unreadable':
        return verdict('outage', 'FAIL', 'the gateway is enabled but ' + state + ', and no chat owns the Hermes home; '
                       + why)
    return verdict('outage', 'FAIL', 'the gateway is enabled but ' + state + ', and no chat owns the Hermes home')


# ---------- releases ----------

def _root_owned(path: pathlib.Path, *, directory=False):
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or st.st_uid != TRUSTED_UID or st.st_mode & 0o022 or \
            (directory and not stat.S_ISDIR(st.st_mode)):
        raise ValueError('Not an immutable root-owned ' + ('directory' if directory else 'file') + ': ' + str(path))


def marker(release: pathlib.Path) -> dict:
    """The release's VERSION.json, trusted only when the release is root-owned and immutable."""
    release = pathlib.Path(release)
    if release.parent != hp.RELEASES:
        raise ValueError('Release outside ' + str(hp.RELEASES) + ': ' + str(release))
    _root_owned(release, directory=True)
    _root_owned(release / hp.MARKER)
    data = json.loads((release / hp.MARKER).read_text())
    if data.get('schema_version') != 1 or data.get('release') != release.name:
        raise ValueError('Unsupported release marker in ' + str(release))
    hp.validate_pin(data['pin'])
    build = data.get('build', 1)
    if type(build) is not int or build < 1 or hp.release_name(data['pin'], build) != release.name:
        raise ValueError('Release marker names another release: ' + str(release))
    return data


def pointer(link: pathlib.Path) -> pathlib.Path | None:
    """The release a pointer names, or None when it is absent."""
    if not link.is_symlink():
        if link.exists():
            raise ValueError(str(link) + ' must be a symlink to a release.')
        return None
    target = pathlib.Path(os.readlink(link))
    target = target if target.is_absolute() else link.parent / target
    if target.parent != hp.RELEASES:
        raise ValueError(str(link) + ' points outside ' + str(hp.RELEASES) + '.')
    return target


def installed() -> dict | None:
    """The release `current` names, with its verified marker; None when none is installed."""
    release = pointer(hp.CURRENT)
    if release is None:
        return None
    data = marker(release)
    return {'release': str(release), 'pin': data['pin'], 'identity': hp.identity(data['pin']),
            'build': data.get('build', 1)}


def pristine(release: pathlib.Path) -> dict:
    """Require this builder's sealed recipe, whose checkout was proved clean at the pin.

    Older releases remain readable for rollback; only a current-recipe release proves pristine.
    """
    data = marker(release)
    if (data.get('build') != hp.BUILD or 'ce_patch' in data
            or any(os.path.lexists(release / path) for path in ('.ce-patches.json', 'src/.ce-patches.json'))):
        raise ValueError('The Hermes release is not a pristine build from recipe ' + str(hp.BUILD) + '.')
    return data


def staged() -> dict | None:
    release = pointer(hp.STAGED)
    if release is None:
        return None
    data = marker(release)
    return {'release': str(release), 'pin': data['pin'], 'identity': hp.identity(data['pin']),
            'build': data.get('build', 1)}


def _release_of(path) -> pathlib.Path | None:
    parts = pathlib.Path(path).parts
    n = len(hp.RELEASES.parts)
    if len(parts) > n and pathlib.Path(*parts[:n]) == hp.RELEASES:
        return hp.RELEASES / parts[n]
    return None


def _started_at(pid, proc_root=pathlib.Path('/proc')) -> float:
    """A process's start time (epoch seconds), from files any account may read."""
    stat = (proc_root / str(pid) / 'stat').read_text()
    ticks = int(stat[stat.rindex(')') + 2:].split()[19])      # field 22, after the command name
    boot = next(int(line.split()[1]) for line in (proc_root / 'stat').read_text().splitlines()
                if line.startswith('btime '))
    return boot + ticks / os.sysconf('SC_CLK_TCK')


def process_release(pid, proc_root=pathlib.Path('/proc')) -> tuple:
    """(release folder or None, how it was read or why not) for a Hermes process.

    The executable link is root-only for another account's process. Its command line is not: a chat
    starts the release's own python by its absolute path. The gateway starts through `current`,
    which is proof only if the link has not moved since the process started."""
    proc = proc_root / str(pid)
    try:
        release = _release_of(os.readlink(proc / 'exe'))
        if release:
            return release, 'exe'
    except OSError:
        pass
    try:
        argv = [os.fsdecode(a) for a in (proc / 'cmdline').read_bytes().split(b'\0')[:2]]
    except OSError as e:
        return None, 'the process is not readable here (' + type(e).__name__ + ')'
    for arg in argv:
        release = _release_of(arg)
        if release:
            return release, 'cmdline'
    if any(a.startswith(str(hp.CURRENT) + '/') for a in argv):
        try:
            target = _release_of(os.path.normpath(hp.CURRENT.parent / os.readlink(hp.CURRENT)))
            if target and os.lstat(hp.CURRENT).st_mtime < _started_at(pid, proc_root):
                return target, 'current, unchanged since the process started'
            return None, 'current moved after the process started'
        except (OSError, ValueError, StopIteration, IndexError) as e:
            return None, 'current is not readable here (' + type(e).__name__ + ')'
    return None, 'the process runs no OM Hermes release'


def running() -> dict:
    """What the live gateway process actually executes, from /proc, never from a marker."""
    try:
        props = service()
    except ValueError as e:
        return {'state': 'unknown', 'detail': str(e)}
    state = props.get('ActiveState', 'unknown')
    pid = int(props.get('MainPID') or 0)
    result = {'state': state, 'pid': pid or None, 'invocation': props.get('InvocationID') or None,
              'enabled': props.get('UnitFileState'), 'release': None, 'identity': None}
    if state == 'active' and pid > 0:
        release, how = process_release(pid)
        try:
            if release is None:
                raise ValueError(how)
            result.update(release=str(release), identity=hp.identity(marker(release)['pin']), source=how)
        except (OSError, ValueError, KeyError) as e:
            result['detail'] = 'running release not identifiable: ' + str(e)[:160]
    return result


def installed_pin() -> dict | None:
    """The pin of the installed release, for `update pins`; None when nothing is installed."""
    try:
        current = installed()
    except (OSError, ValueError):
        return None
    return current['pin'] if current else None


def installed_identity() -> str | None:
    pin = installed_pin()
    return hp.identity(pin) if pin else None


def _link(link: pathlib.Path, release: pathlib.Path):
    tmp = link.with_name('.' + link.name + '.' + uuid.uuid4().hex)
    tmp.symlink_to(release)
    os.replace(tmp, link)
    fd = os.open(link.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _seal(release: pathlib.Path):
    """chown the finished build to root, drop group/other write, refuse escaping symlinks."""
    base = release.resolve()
    for dirpath, dirnames, filenames in os.walk(release):
        for name in dirnames + filenames + ['.']:
            p = pathlib.Path(dirpath) / name if name != '.' else pathlib.Path(dirpath)
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                target = pathlib.Path(os.readlink(p))
                resolved = (p.parent / target).resolve() if not target.is_absolute() else target.resolve()
                if not resolved.is_relative_to(base):
                    raise ValueError('Build symlink escapes the release: ' + str(p))
                os.lchown(p, 0, 0)
                continue
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise ValueError('Unexpected special file in build: ' + str(p))
            os.chown(p, 0, 0)
            os.chmod(p, stat.S_IMODE(st.st_mode) & ~0o022)


def tui_readable(release: pathlib.Path):
    """The Director runs Hermes as the owner, so the sealed TUI bundle must be readable by others.

    Upstream stages its bundle in a private temporary folder (mode 0700). A release whose bundle
    the owner cannot read could never start the Director's TUI, so the build refuses it.
    """
    dist = release / 'src/ui-tui/dist'
    if not stat.S_ISREG((dist / 'entry.js').lstat().st_mode):
        raise ValueError('The TUI bundle entry is not a regular file.')
    paths = [release, release / 'src', release / 'src/ui-tui']
    for dirpath, dirnames, filenames in os.walk(dist):
        paths += [pathlib.Path(dirpath)] + [pathlib.Path(dirpath) / name for name in filenames]
    for path in paths:
        st = path.lstat()
        need = 0o005 if stat.S_ISDIR(st.st_mode) else 0o004
        if not stat.S_ISLNK(st.st_mode) and stat.S_IMODE(st.st_mode) & need != need:
            raise ValueError('The TUI bundle is not readable by the owner: ' + str(path.relative_to(release)))


def validate(release: pathlib.Path, pin: dict):
    """The built release answers with the pinned version and interpreter, probed as
    om-hermes with a scratch home so no real profile is read or created."""
    py = release / 'python' / ('cpython-' + pin['python'] + '-linux-x86_64-gnu') / 'bin' / \
        ('python' + pin['python'].rsplit('.', 1)[0])
    homes = [line.split('=', 1)[1].strip() for line in (release / 'venv/pyvenv.cfg').read_text().splitlines()
             if line.split('=', 1)[0].strip() == 'home']
    # uv points a venv at its minor-version link; inside this immutable release that link can
    # only name the pinned patch interpreter beside it.
    if not py.is_file() or len(homes) != 1 or not pathlib.Path(homes[0]).is_relative_to(release) \
            or pathlib.Path(homes[0]).resolve() != py.parent.resolve():
        raise ValueError('The release venv does not use its own pinned interpreter.')
    scratch = {'HOME': '/tmp/probe', 'HERMES_HOME': '/tmp/probe/.hermes', 'PATH': '/usr/bin',
               'HERMES_DISABLE_LAZY_INSTALLS': '1', 'LANG': 'C.UTF-8'}
    props = hp.hardening() + ['PrivateNetwork=yes']
    rc, out, err = as_hermes([str(py), '--version'], env=scratch, props=props, timeout=60)
    if rc or out.strip() != 'Python ' + pin['python']:
        raise ValueError('Pinned interpreter probe failed: ' + (out or err).strip()[:120])
    rc, out, err = as_hermes([str(release / 'venv/bin/hermes'), '--version'], env=scratch, props=props, timeout=120)
    want = 'Hermes Agent v' + pin['version']
    if hp.CALENDAR_TAG.fullmatch(pin['tag']):
        want += ' (' + pin['tag'][1:] + ')'
    else:
        stamp_path = release / 'src/install-stamp.json'
        _root_owned(stamp_path)
        stamp = json.loads(stamp_path.read_text())
        if not isinstance(stamp, dict) or any(stamp.get(key) != value for key, value in {
                'commit': pin['commit'], 'baseVersion': pin['version'], 'displayVersion': pin['version'],
                'distance': 0, 'dirty': False, 'updateMechanism': 'external'}.items()):
            raise ValueError('The runtime install stamp does not match its reviewed pin and external updater.')
    if rc or not re.search(r'^' + re.escape(want) + r'(?:\s|$)', out, re.MULTILINE):
        raise ValueError('Version probe did not report ' + want + ': ' + (out or err).strip()[:160])
    # Telegram is CE's one transport and lazy installs are off: the release must carry its adapter.
    rc, out, err = as_hermes([str(release / 'venv/bin/python'), '-I', str(hp.INSTALLED / 'bin/om-assist-state'),
                              'telegram-ready'], env=scratch, props=props, timeout=120)
    if rc:
        raise ValueError('The release cannot create the Telegram adapter: ' + (out or err).strip()[-200:])
    # The Director runs the TUI as the owner, and the sealed release belongs to root, so any
    # unprivileged user reads it through the same permission bits: om-hermes must read the entry.
    rc, out, err = as_hermes([str(py), '-I', '-c', 'import sys; open(sys.argv[1], "rb").read(1)',
                              str(release / 'src/ui-tui/dist/entry.js')], env=scratch, props=props, timeout=60)
    if rc:
        raise ValueError('An unprivileged user cannot read the TUI bundle: ' + (out or err).strip()[-200:])


def build(pin: dict) -> pathlib.Path:
    """The release for `pin`, built once at its final path; a failed build removes only itself."""
    hp.validate_pin(pin)
    ids = account()
    if ids is None:
        raise ValueError('The om-hermes account does not exist yet; sudo omctl host update apply creates it.')
    release = hp.RELEASES / hp.release_name(pin)
    if release.exists():
        try:
            if pristine(release)['pin'] == pin:
                return release
        except (OSError, ValueError, KeyError):
            pass
        if release in (pointer(hp.CURRENT), pointer(hp.STAGED)):
            raise ValueError(str(release) + ' is in use but does not verify; inspect it, it is never overwritten.')
        shutil.rmtree(release)
    hp.RELEASES.mkdir(parents=True, exist_ok=True, mode=0o755)
    _root_owned(hp.ROOT, directory=True)
    _root_owned(hp.RELEASES, directory=True)
    hp.ROOT.chmod(0o755)
    hp.RELEASES.chmod(0o755)
    hp.BUILD_CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    hp.BUILD_CACHE.chmod(0o700)
    os.chown(hp.BUILD_CACHE, *ids)
    release.mkdir(mode=0o755)
    release.chmod(0o755)
    os.chown(release, *ids)
    try:
        echo('Building Hermes ' + hp.display(pin) + ' in a sandbox at ' + str(release) + ' ...')
        unit, args = unit_argv('build', hp.USER, hp.build_props(release, hp.BUILD_CACHE),
                               {'LANG': 'C.UTF-8', 'OM_HERMES_BUILD_CACHE': str(hp.BUILD_CACHE)},
                               [str(hp.INSTALLED / 'bin/om-hermes-build'), str(release), pin['repo'],
                                pin['commit'], pin['python'], pin['version'], pin['tag']])
        try:
            p = run(args, check=False, timeout=1800, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except BaseException:
            # A timeout or an interrupt ends only the client; stop the build before removing it.
            stop_unit(unit)
            raise
        if p.returncode:
            tail = '\n'.join((p.stdout or '').strip().splitlines()[-8:])
            raise ValueError('The Hermes build failed (exit ' + str(p.returncode) + '):\n' + tail)
        _seal(release)
        # mkdir's mode is filtered by the caller's umask. Publish the sealed release
        # directory with its intended access for the owner and service user.
        release.chmod(0o755)
        tui_readable(release)
        validate(release, pin)
        atomic(release / hp.MARKER, json.dumps({'schema_version': 1, 'release': release.name, 'pin': pin,
                                                'build': hp.BUILD,
                                                'built_at': iso_now().isoformat()},
                                               indent=2) + '\n', 0o644)
        pristine(release)
        return release
    except BaseException:
        shutil.rmtree(release, ignore_errors=True)
        raise


def role_releases(records=None):
    """The releases live CE role rows run from (the Hermes Director's recorded hermes_release).

    Activation restarts only the OM Hermes, so a Director keeps its release across updates. An unreadable
    role record raises: prune then removes nothing rather than a release that may still be running.
    """
    from om_roles_thin import RoleRecords
    return {pathlib.Path(row['hermes_release']) for row in (records or RoleRecords()).rows()
            if row.get('hermes_release') and row['state'] != 'retired'}


def prune(keep=3):
    """Keep the newest releases plus whatever current, staged and live role rows name; never more."""
    try:
        used = {pointer(hp.CURRENT), pointer(hp.STAGED), *role_releases()}
        rows = sorted((p for p in hp.RELEASES.iterdir() if p.is_dir() and not p.is_symlink()),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:  # any doubt keeps every release; cleanup never fails an activation
        return
    for p in rows[keep:]:
        if p not in used:
            shutil.rmtree(p, ignore_errors=True)


# ---------- the journal ----------

def configure_journal_id(operation, step):
    if not re.fullmatch(r'op-[0-9a-f]{12}', str(operation)) or type(step) is not int or step < 1:
        raise ValueError('Invalid Hermes configure operation or step.')
    return uuid.uuid5(uuid.NAMESPACE_URL, f'omctl:hermes-configure:{operation}:{step}').hex


def read_journal(journal_id=None) -> dict | None:
    if journal_id is not None and not re.fullmatch('[a-f0-9]{32}', str(journal_id)):
        raise ValueError('Invalid Hermes update journal ID.')
    p = hp.JOURNAL / ('transaction.json' if journal_id is None else journal_id + '.json')
    try:
        st = p.lstat()
    except FileNotFoundError:
        return None
    directory = hp.JOURNAL.lstat()
    if stat.S_ISLNK(directory.st_mode) or directory.st_uid != TRUSTED_UID or directory.st_mode & 0o077:
        raise ValueError('The Hermes update journal directory is not private and root-owned.')
    if not stat.S_ISREG(st.st_mode) or st.st_uid != TRUSTED_UID or st.st_mode & 0o077:
        raise ValueError('The Hermes update journal is not a private root-owned file.')
    j = json.loads(p.read_text())
    if j.get('schema_version') != 1 or not re.fullmatch('[a-f0-9]{32}', str(j.get('id', ''))):
        raise ValueError('Unsupported Hermes update journal.')
    if journal_id is not None and j['id'] != journal_id:
        raise ValueError('The retained Hermes activation does not match its journal ID.')
    return j


def save(j, phase, **fields):
    hp.JOURNAL.mkdir(mode=0o700, parents=True, exist_ok=True)
    j.update(fields, phase=phase, updated_at=iso_now().isoformat(), boot_id=boot_id(), controller=os.getpid())
    text = json.dumps(j, indent=2) + '\n'
    atomic(hp.JOURNAL / (j['id'] + '.json'), text, 0o600)
    atomic(hp.JOURNAL / 'transaction.json', text, 0o600)


def _controller_alive(j) -> bool:
    try:
        return j.get('boot_id') == boot_id() and pathlib.Path('/proc/' + str(int(j['controller']))).exists() \
            and int(j['controller']) != os.getpid()
    except (KeyError, ValueError, TypeError):
        return False


def journal_blocks() -> str | None:
    """Why a start must wait for recovery, or None."""
    j = read_journal()
    if j and j['phase'] not in TERMINAL and not _controller_alive(j) and j.get('controller') != os.getpid():
        return ('Interrupted Hermes activation (phase ' + j['phase'] + '). Run ' + RESTART
                + ' in an owner shell to recover.')
    return None


# ---------- activation ----------

class PristineProofError(ValueError):
    """A refused deciding sample, retained without native record contents."""

    def __init__(self, message, predicates):
        super().__init__(message)
        self.predicates = dict(predicates)


def wait_healthy(release: pathlib.Path, previous_invocation=None, seconds=90) -> dict:
    """Active, stable, executing `release`, and able to read its own session store."""
    deadline = time.monotonic() + seconds
    last = 'not started'
    stable_since = None
    needs_pristine = marker(release).get('build') == hp.BUILD
    proof, failed_proof = None, None
    while time.monotonic() < deadline:
        now = running()
        if needs_pristine:
            try:
                proof = pristine_running(release, now=now)
            except PristineProofError as error:
                proof, failed_proof = None, error
        if now['state'] == 'active' and now['release'] == str(release) and \
                (previous_invocation is None or now['invocation'] != previous_invocation):
            stable_since = stable_since or (time.monotonic(), now['invocation'])
            if stable_since[1] != now['invocation']:
                stable_since = (time.monotonic(), now['invocation'])
            if time.monotonic() - stable_since[0] >= 10 and (not needs_pristine or proof is not None) \
                    and time.monotonic() < deadline:
                # Hermes code loads here: the gateway's own protection, when the admin mode has it.
                admin = hp.read_admin_state()
                rc, out, err = as_hermes(hp.guarded(release, [release / 'venv/bin/hermes', 'sessions', 'list', '--limit', '1']),
                                         env=hp.service_env(release, admin), props=hp.service_props(admin), timeout=60)
                if rc:
                    message = 'Session store not readable by the new runtime: ' + (err or out).strip()[:200]
                    if needs_pristine:
                        raise PristineProofError(message, proof['pristine_predicates'])
                    raise ValueError(message)
                rc, out, err = as_hermes(['/usr/bin/test', '-r', str(hp.HERMES_HOME), '-a', '-w', str(hp.HERMES_HOME)],
                                         env=hp.service_env(release), timeout=30)
                if rc:
                    if needs_pristine:
                        raise PristineProofError('The Hermes home is not readable and writable by the new runtime.',
                                                 proof['pristine_predicates'])
                    raise ValueError('The Hermes home is not readable and writable by the new runtime.')
                if time.monotonic() < deadline:
                    return {'server': 'PASS', 'release': str(release), 'invocation': now['invocation'], **(proof or {})}
        else:
            stable_since = None
            last = now['state'] + (' running ' + str(now['release']) if now.get('release') else '')
        time.sleep(2)
    message = 'Hermes did not become healthy within ' + str(seconds) + ' s (' + last + ').'
    if needs_pristine:
        predicates = proof['pristine_predicates'] if proof else failed_proof.predicates if failed_proof else \
            _pristine_predicates(release)
        raise PristineProofError(message, predicates)
    raise ValueError(message)


def compatible(release: pathlib.Path):
    """The new runtime reads a scratch copy of the live state before it may touch the real one."""
    env = dict(hp.service_env(release), HERMES_HOME='/tmp/compat/.hermes', HOME='/tmp/compat')
    rc, out, err = as_hermes(['/usr/bin/python3', '-I', str(hp.INSTALLED / 'bin/om-assist-state'), 'compat',
                              str(release)], env=env, timeout=600, extra=['PrivateNetwork=yes'])
    if rc:
        raise ValueError('The new Hermes runtime cannot read a copy of the current state: '
                         + (err or out).strip()[-300:])


def snapshot(j):
    """Databases copied with SQLite's backup API, as om-hermes, into a root-only area."""
    target = hp.PRESERVE / 'rollback' / j['id']
    ids = account()
    target.mkdir(parents=True, mode=0o700)
    os.chown(target, *ids)
    rc, out, err = as_hermes(['/usr/bin/python3', '-I', str(hp.INSTALLED / 'bin/om-assist-state'), 'backup', str(target)],
                             extra=['BindPaths=' + str(target), 'PrivateNetwork=yes'], timeout=900)
    if rc:
        raise ValueError('Pre-activation snapshot failed: ' + (err or out).strip()[-300:])
    save(j, 'snapshotted', snapshot=str(target))


def refusal(since: float) -> str:
    """The start refusal om-hermes-guard or the effective-configuration check logged since then."""
    for _ in range(6):                  # the journal can trail the unit by a moment
        rc, out = capture(['journalctl', '-u', hp.UNIT, '--since=@' + str(int(since)), '-o', 'cat', '--no-pager'],
                          timeout=30)
        lines = [line for line in out.splitlines() if ': refused: ' in line] if rc == 0 else []
        if lines:
            return lines[-1][:600]
        time.sleep(0.5)
    return ''


def skipped() -> bool:
    """Whether the last start was refused by one of the unit's ExecCondition= checks."""
    rc, out = capture(['systemctl', 'show', hp.UNIT, '-p', 'ConditionResult', '-p', 'ActiveState'])
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    return rc == 0 and props.get('ConditionResult') == 'no' and props.get('ActiveState') in ('inactive', 'failed')


def _start(j, release, phase):
    save(j, phase)
    began = time.time() - 1
    try:
        run(['systemctl', 'start', hp.UNIT], timeout=120)
    except subprocess.CalledProcessError:
        why = refusal(began)
        if why:
            raise ValueError(why) from None
        raise
    if skipped():
        raise ValueError(refusal(began) or hp.UNIT + ' refused to start; see journalctl -u ' + hp.UNIT + '.')
    return wait_healthy(release, j.get('old_invocation'))


def _stop():
    run(['systemctl', 'stop', hp.UNIT], timeout=120)
    now = running()
    if now['state'] not in ('inactive', 'failed'):
        predicates = _pristine_predicates(None, now)
        predicates['reason'] = 'service_mismatch'
        raise PristineProofError(hp.UNIT + ' did not stop.', predicates)


def _note_lock(pin):
    """Record only a runtime accepted healthy; bookkeeping must not undo its activation."""
    import om_machine_update
    try:
        om_machine_update.record_tool_version('hermes', hp.identity(pin))
    except (OSError, ValueError, TypeError) as error:
        echo('⚠ Hermes is healthy, but its machine lock was not refreshed: ' + detail(error))


def _refuse_busy():
    live = chats()
    if live:
        raise ValueError('A Hermes chat is open (' + ', '.join(live) + '); end it first. The gateway restarts '
                         'itself when the chat ends.')


def _custody(request):
    from om_telegram_relay import control
    try:
        reply = control({'v': 1, **request}, timeout=30)
    except (OSError, ValueError) as error:
        raise ValueError('Hermes cutover custody is unavailable: ' + type(error).__name__) from None
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        raise ValueError('Hermes cutover custody did not accept ' + request['op'] + '.')
    return reply


@contextlib.contextmanager
def cutover_guard(target, previous, now):
    """Fence relay exposure while replacing an older recipe; intake keeps its durable payloads.

    A crash leaves the relay hold and the existing lifecycle journal for recovery. Ordinary
    failure and rollback release it here; a failed release remains an explicit operator hold.
    """
    data = marker(target)
    if data.get('build') == hp.BUILD:
        pristine(target)
    needed = (previous is not None and target != previous and data.get('build') == hp.BUILD
              and marker(previous).get('build', 1) != hp.BUILD and bool(hp.relay(hp.read_admin_state())))
    if not needed:
        yield False
        return
    try:
        _custody({'op': 'custody.cutover', 'action': 'hold'})
        status = _custody({'op': 'custody.status'})
        runtime, custody = status.get('runtime') or {}, status.get('custody') or {}
        if (now.get('state') != 'active' or now.get('release') != str(previous)
                or runtime.get('state') != 'ok' or runtime.get('busy') is not False
                or custody.get('held') is not True or type(custody.get('inflight')) is not int
                or custody['inflight'] != 0 or type(custody.get('held_until')) not in (int, float)
                or custody['held_until'] - time.time() < 2100):
            raise ValueError('Pristine Hermes activation waits for a fresh idle gateway and no input in flight; '
                             'its bounded hold must leave time for activation and rollback. OS keeps every waiting input.')
        legacy = status.get('legacy')
        if not isinstance(legacy, list) or any(
                not isinstance(row, dict) or row.get('kind') != 'plain'
                or type(row.get('native_count')) is not int or row['native_count'] < 1 for row in legacy):
            raise ValueError('Pristine Hermes activation is held: a pre-upgrade input cannot be proved taken. '
                             'OS reported it to the owner; an old edit or missing row needs the owner answer.')
        if (status.get('store') or {}).get('state') != 'ok':
            raise ValueError('Pristine Hermes activation waits for readable native proof and legacy ingress inventory; '
                             'nothing was restarted.')
        yield True
    finally:
        _custody({'op': 'custody.cutover', 'action': 'release'})


def pending_message_files() -> int:
    """Count the native restart spool without opening a payload or following a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with contextlib.ExitStack() as stack:
        home = os.open(hp.HERMES_HOME, flags)
        stack.callback(os.close, home)
        try:
            directory = os.open('pending_messages', flags, dir_fd=home)
        except FileNotFoundError:
            return 0
        stack.callback(os.close, directory)
        count = 0
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError('The Hermes restart spool contains an unsafe entry; it was not opened.')
                count += 1
                if count > 10000:
                    raise ValueError('The Hermes restart spool exceeds the bounded file count.')
        return count


def _pristine_predicates(release, now=None, runtime=None, spool_files=None) -> dict:
    """Project only the supplied deciding sample; unavailable evidence stays false/unknown."""
    now, runtime = now or {}, runtime or {}
    age = runtime.get('activity_age_s')
    age = age if type(age) is int and age >= 0 else None
    current = (type(runtime.get('pid')) is int and runtime['pid'] > 0
               and type(runtime.get('start_time')) is int and runtime['start_time'] >= 0
               and age is not None and age <= 300 and type(runtime.get('busy')) is bool)
    reason = runtime.get('reason')
    record = 'current' if current else {
        'not_running': 'not_running', 'service_mismatch': 'mismatch', 'start_mismatch': 'mismatch',
        'freshness_invalid': 'stale' if age is not None else 'unreadable',
    }.get(reason, 'unreadable')
    sha = runtime.get('code_sha')
    present = isinstance(sha, str) and re.fullmatch('[a-fA-F0-9]{40}', sha) is not None
    predicates = {
        'unit_active': now.get('state') == 'active', 'release_match': now.get('release') == str(release),
        'record': record, 'record_age_s': age,
        'pid_match': type(now.get('pid')) is int and type(runtime.get('pid')) is int
            and now['pid'] > 0 and now['pid'] == runtime['pid'],
        'start_match': current, 'ce_delivery_absent': runtime.get('pristine_code') is True,
        'ce_delivery_present': runtime.get('pristine_code') is False,
        'code_sha_present': present, 'code_sha_match': False,
        'busy_known': type(runtime.get('busy')) is bool,
        'spool_files': spool_files if type(spool_files) is int and spool_files >= 0 else None,
        'reason': 'unknown',
    }
    if predicates['ce_delivery_present']:
        predicates['ce_delivery_binds_record'] = runtime.get('ce_delivery_binds_record') is True
    return predicates


def pristine_running(release, *, now=None) -> dict:
    """Join the sealed build, running executable, fresh gateway code identity and empty spool."""
    from om_admin import hermes_runtime
    data = pristine(release)
    now = running() if now is None else now
    runtime = hermes_runtime()
    try:
        count = pending_message_files()
    except (OSError, ValueError):
        count = None
    predicates = _pristine_predicates(release, now, runtime, count)
    predicates['code_sha_match'] = predicates['code_sha_present'] and runtime['code_sha'] == data['pin']['commit']
    reason = 'pass'
    if not predicates['unit_active']:
        reason = 'not_running'
    elif not predicates['release_match']:
        reason = 'release_mismatch'
    elif predicates['record'] != 'current':
        reason = runtime.get('reason')
        if reason not in ('status_unavailable', 'not_running', 'active_agents_invalid', 'service_mismatch',
                          'start_mismatch', 'freshness_invalid'):
            reason = 'unknown'
    elif not predicates['pid_match']:
        predicates['record'] = 'mismatch'
        reason = 'service_mismatch'
    elif not predicates['ce_delivery_absent']:
        reason = 'om_extension_present'
    elif not predicates['code_sha_match']:
        reason = 'code_sha_mismatch'
    elif count is None:
        reason = 'unknown'
    elif count:
        reason = 'spool_not_empty'
    predicates['reason'] = reason
    if reason != 'pass':
        message = ('The Hermes restart spool still holds ' + str(count) + ' files; no contents were read.'
                   if reason == 'spool_not_empty' else
                   'The running Hermes gateway does not prove the new pristine code identity (' + reason + ').')
        raise PristineProofError(message, predicates)
    return {'pristine': 'PASS', 'recipe': data['build'], 'spool_files': count, 'pristine_predicates': predicates}


def _retire_delivery(j, release):
    """Retire CE's extension only while the old gateway and its spool are stopped and empty."""
    now = running()
    predicates = _pristine_predicates(release, now)
    if now['state'] not in ('inactive', 'failed'):
        predicates['reason'] = 'service_mismatch'
        raise PristineProofError('The old Hermes gateway is not stopped; delivery retirement was refused.', predicates)
    try:
        count = pending_message_files()
    except (OSError, ValueError):
        raise PristineProofError('The old Hermes restart spool is unavailable; delivery retirement was refused.',
                                 predicates) from None
    predicates['spool_files'] = count
    if count:
        predicates['reason'] = 'spool_not_empty'
        raise PristineProofError('The old Hermes gateway left restart spool files; activation was refused.', predicates)
    # The helper's fixed refusal codes (om_hermes_state.retire_delivery); anything else is 'unavailable'.
    refusals = ('missing_home', 'unsafe', 'malformed', 'format', 'live', 'changed', 'persist')
    predicates['retirement'] = 'unavailable'
    try:
        rc, out, err = as_hermes(['/usr/bin/python3', '-I', str(hp.INSTALLED / 'bin/om-assist-state'),
                                  'retire-delivery'], timeout=60, extra=['PrivateNetwork=yes'])
        if rc != 0:
            try:
                refused = json.loads(out).get('refused')
            except (ValueError, AttributeError, RecursionError):
                refused = None
            if refused in refusals:          # only the enum is kept, never the helper's error text
                predicates['retirement'] = refused
            predicates['reason'] = 'retirement_refused'
            raise ValueError('retirement refused')
        metadata = json.loads(out)
        if not isinstance(metadata, dict) or metadata.get('action') not in ('absent', 'retired'):
            raise ValueError('retirement result unavailable')
        # Only the helper's metadata contract enters the journal, never arbitrary JSON fields or values.
        if metadata['action'] == 'retired':
            if set(metadata) != {'action', 'removed', 'before', 'after'} or metadata['removed'] != ['ce_delivery']:
                raise ValueError('retirement metadata invalid')
        elif set(metadata) not in ({'action'}, {'action', 'before'}):
            raise ValueError('retirement metadata invalid')
        for name in ('before', 'after'):
            if name not in metadata:
                continue
            row = metadata[name]
            if (not isinstance(row, dict) or set(row) != {'size', 'mode', 'nlink', 'keys'}
                    or any(type(row[key]) is not int or row[key] < 0 for key in ('size', 'nlink', 'keys'))
                    or not isinstance(row['mode'], str) or not re.fullmatch('0o[0-7]{3,4}', row['mode'])):
                raise ValueError('retirement metadata invalid')
    except (OSError, ValueError, TypeError, RecursionError):
        if predicates['reason'] != 'retirement_refused':
            predicates['reason'] = 'retirement_unavailable'
        raise PristineProofError('OS delivery retirement was refused or its metadata was unavailable.', predicates) from None
    save(j, 'delivery-retired', delivery_retirement=metadata)


def activate(release: pathlib.Path | None = None, reason='restart', *, configure=None) -> dict:
    """Restart Hermes, activating `release` (default: the staged one) side by side.

    Failure rolls the runtime back to the previous release and never restores personal
    state automatically: a forward migration that the old runtime cannot read holds, with
    the snapshot kept for an explicit owner decision. A configure restart only runs the
    current release and renders the settings that match its caller's published version."""
    import om_hermes
    with management():
        settings = None
        if configure is not None:
            if (not isinstance(configure, dict) or set(configure) != {'operation', 'step', 'attempt', 'settings'}
                    or not re.fullmatch(r'op-[0-9a-f]{12}', str(configure['operation']))
                    or type(configure['step']) is not int or configure['step'] < 1
                    or not re.fullmatch(r'[0-9a-f]{32}', str(configure['attempt']))):
                raise ValueError('Invalid Hermes configure restart binding.')
            if hp.STAGED.is_symlink() or hp.STAGED.exists():
                raise ValueError('A new Hermes release is staged. Activate it first, then retry the setting change.')
            configure_id = configure_journal_id(configure['operation'], configure['step'])
            if read_journal(configure_id) is not None:
                raise ValueError('This configure step already has a retained Hermes activation.')
            version, data = settings_version()
            if version != configure['settings']:
                raise ValueError('Hermes settings changed before restart. Review the current settings before retrying.')
            settings = hp.validate_settings(json.loads(data.decode('utf-8')), om_hermes.registered())
        blocked = journal_blocks()
        if blocked:
            if configure is not None:
                raise ValueError(blocked)
            return recover()
        _refuse_busy()
        current = installed()
        target = None
        if configure is None:
            target = pathlib.Path(release) if release else pointer(hp.STAGED)
        if target is None:
            if current is None:
                raise ValueError('No Hermes release is installed; sudo omctl host update apply stages one.')
            target = pathlib.Path(current['release'])
        data = marker(target)
        previous = pathlib.Path(current['release']) if current else None
        now = running()
        om_hermes.prepare_start(settings=settings)
        if target != previous and (hp.HERMES_HOME / 'state.db').exists():
            compatible(target)
        with cutover_guard(target, previous, now) as cutover:
            j = {'schema_version': 1, 'id': configure_id if configure is not None else uuid.uuid4().hex, 'reason': reason, 'target': str(target),
                 'previous': str(previous) if previous else None, 'old_invocation': now.get('invocation'),
                 'identity': hp.identity(data['pin']), 'started_at': iso_now().isoformat(),
                 'custody_cutover': cutover}
            if configure is not None:
                j.update(reason='configure', configure=dict(configure, settings=version))
            save(j, 'stopping')
            try:
                if now['state'] not in ('inactive', 'failed'):
                    _stop()
                if cutover:
                    count = pending_message_files()
                    if count:
                        predicates = _pristine_predicates(target, spool_files=count)
                        predicates['reason'] = 'spool_not_empty'
                        raise PristineProofError('The old Hermes gateway left restart spool files; activation was refused.',
                                                 predicates)
                if target != previous and previous is not None and (hp.HERMES_HOME / 'state.db').exists():
                    snapshot(j)
                if target != previous:
                    _link(hp.CURRENT, target)
                    save(j, 'promoted')
                if (hp.HERMES_HOME / 'state.db').exists():
                    with contextlib.suppress(Exception):
                        om_hermes.refresh_sessions(target, hp.read_admin_state())
                if (data.get('build') == hp.BUILD and previous is not None and target != previous
                        and marker(previous).get('build', 1) != hp.BUILD):
                    _retire_delivery(j, target)     # leaving a patched runtime: only CE's own key goes
                result = _start(j, target, 'starting')
                if configure is None:
                    drop_stale_staged(data['pin'])
                save(j, 'accepted', acceptance=result)
                prune()
                _note_lock(data['pin'])
                return {'action': 'activated' if target != previous else 'restarted', 'release': str(target),
                        'identity': j['identity'], **result}
            except (Exception, KeyboardInterrupt) as error:
                fields = {} if data.get('build') != hp.BUILD else {'pristine_predicates': error.predicates} \
                    if isinstance(error, PristineProofError) else {'pristine_predicates': _pristine_predicates(target)}
                save(j, 'activation-failed', error=detail(error), **fields)
                if previous is None or target == previous:
                    with contextlib.suppress(Exception):
                        _stop()
                    save(j, 'rolled-back', error=detail(error))
                    raise ValueError('Hermes did not start: ' + detail(error)) from None
                return rollback(j, error)


def rollback(j, error=None) -> dict:
    previous = pathlib.Path(j['previous'])
    save(j, 'rolling-back')
    try:
        with contextlib.suppress(Exception):
            _stop()
        marker(previous)
        _link(hp.CURRENT, previous)
        result = _start(j, previous, 'restarting-previous')
        save(j, 'rolled-back', rollback=result)
        _note_lock(marker(previous)['pin'])
    except (Exception, KeyboardInterrupt) as rollback_error:
        with contextlib.suppress(Exception):
            _stop()
        save(j, 'rollback-failed', rollback_error=detail(rollback_error))
        raise ValueError('Hermes activation failed and the previous runtime did not come back ('
                         + detail(rollback_error) + '). Hermes is stopped; personal state was not changed. '
                         'A pre-activation database snapshot is at ' + str(j.get('snapshot') or 'none (no database yet)')
                         + '. See docs/agents/HERMES.md, "Hold after a failed activation".') from None
    raise ValueError('Hermes activation failed (' + (detail(error) if error else 'unknown') + '); the previous '
                     'runtime ' + previous.name + ' was restored and is healthy.') from None


def recover() -> dict:
    """Finish an interrupted activation by restoring the previous runtime; never personal state."""
    with management():
        j = read_journal()
        if not j or j['phase'] in TERMINAL:
            if j and j.get('custody_cutover'):
                _custody({'op': 'custody.cutover', 'action': 'release'})
            return {'action': 'no-recovery-needed'}
        if _controller_alive(j):
            raise ValueError('Another process is still running this activation (pid ' + str(j['controller']) + ').')
        try:
            echo('Recovering the interrupted Hermes activation ' + j['id'] + ' (phase ' + j['phase'] + ').')
            if not j.get('previous'):
                with contextlib.suppress(Exception):
                    _stop()
                save(j, 'rolled-back', error='interrupted first activation; start again with ' + RESTART)
                return {'action': 'recovered', 'detail': 'first activation abandoned; nothing to restore'}
            try:
                rollback(j)
            except ValueError as e:
                if 'restored and is healthy' in str(e):
                    return {'action': 'recovered', 'release': j['previous']}
                raise
            return {'action': 'recovered', 'release': j['previous']}
        finally:
            if j.get('custody_cutover'):
                _custody({'op': 'custody.cutover', 'action': 'release'})


def startup_guard():
    """Called by om-hermes-guard before every start; raises to refuse it."""
    blocked = journal_blocks()
    if blocked:
        raise ValueError(blocked)
    current = installed()
    if current is None:
        raise ValueError('No Hermes release is installed at ' + str(hp.CURRENT) + '.')


# ---------- the three update paths ----------

def outdated(release: dict | None, pin: dict) -> bool:
    """Whether a release (installed() or staged()) is not this pin built with this recipe."""
    return release is None or release['identity'] != hp.identity(pin) or release.get('build', 1) < hp.BUILD


def drop_stale_staged(active_pin: dict):
    """A staged release that is not newer than the one now active would only be a downgrade."""
    try:
        waiting = staged()
    except (OSError, ValueError):
        waiting = None
    if hp.STAGED.is_symlink() and (waiting is None or not older(active_pin, waiting['pin'], reviewed=active_pin)):
        hp.STAGED.unlink()


def stage(pin: dict | None) -> dict:
    """Plain `update apply`: build the reviewed pin beside the installed one, never over it.

    Never starts, stops or restarts anything, and never makes an unproven release current:
    the new one waits as `staged`, and `host hermes start apply` or `restart apply`
    activates it with the compatibility check, the snapshot and a rollback target. Only a
    machine with no release at all gets it as `current` directly. A reviewed pin older than
    the installed release (after --system moved ahead) is left alone: that is a pin to
    publish, not a downgrade to stage."""
    if pin is None:
        return {'state': 'not-pinned', 'pending': False, 'detail': 'this release carries no Hermes pin'}
    if account() is None:
        return {'state': 'not-installed', 'pending': False, 'detail': 'the om-hermes account is missing'}
    with management():
        blocked = journal_blocks()
        if blocked:
            return {'state': 'blocked', 'pending': False, 'detail': blocked}
        current = installed()
        now = running()
        active = now['state'] == 'active'
        if current and not outdated(current, pin):
            drop_stale_staged(pin)
            pending = active and now.get('identity') not in (None, current['identity'])
            return {'state': 'current', 'pending': pending, 'identity': current['identity'],
                    'detail': 'installed release matches the reviewed pin'}
        if current and older(pin, current['pin'], reviewed=pin):
            drop_stale_staged(current['pin'])
            return {'state': 'newer-installed', 'pending': False, 'identity': current['identity'],
                    'detail': 'installed ' + current['pin']['tag'] + ' is newer than the reviewed pin ' + pin['tag']
                    + '; pin publication awaits pull request support'}
        waiting = staged()
        if waiting and (not outdated(waiting, pin) or older(pin, waiting['pin'], reviewed=pin)):
            # Already staged, or --system staged something newer: never replaced by an older pin.
            return {'state': 'staged', 'pending': active, 'identity': waiting['identity'],
                    'detail': ('staged ' + waiting['pin']['tag'] + ' is newer than the reviewed pin ' + pin['tag']
                               if waiting['identity'] != hp.identity(pin) else 'already staged')
                              + '; ' + ACTIVATE_HINT}
        refusal = upstream_engine_refusal(pin['commit'])
        if refusal:
            return {'state': 'blocked', 'pending': False, 'detail': 'Upstream ' + pin['tag'] + ' ' + refusal}
        release = build(pin)
        if current is None:
            _link(hp.CURRENT, release)
            return {'state': 'promoted', 'pending': False, 'identity': hp.identity(pin),
                    'detail': 'first release; start it with sudo omctl host hermes start apply'}
        _link(hp.STAGED, release)
        prune()
        rebuilt = current['identity'] == hp.identity(pin)
        return {'state': 'staged', 'pending': active, 'identity': hp.identity(pin),
                'detail': ('rebuilt with build recipe ' + str(hp.BUILD) + ' (the Telegram adapter\'s requirements)'
                           if rebuilt else 'built') + ' beside the installed release; ' + ACTIVATE_HINT}


def _get(url, limit=2 * 1024**2):
    request = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'omctl'})
    with urllib.request.urlopen(request, timeout=30) as r:
        raw = r.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Upstream answer is too large: ' + url)
    return raw


def latest(reviewed: dict) -> dict:
    """The newest verified stable upstream release as a pin: GitHub's releases/latest, not a
    draft or prerelease, its peeled tag commit, the exact pyproject version, and a uv.lock.
    The interpreter stays the reviewed one unless upstream's range excludes it."""
    data = json.loads(_get(hp.UPSTREAM_API))
    if not isinstance(data, dict) or data.get('draft') is not False or data.get('prerelease') is not False:
        raise ValueError('Upstream latest is not a published stable release.')
    tag = data.get('tag_name')
    if not isinstance(tag, str) or not hp.TAG.fullmatch(tag):
        raise ValueError('Upstream latest has an unexpected tag: ' + repr(tag))
    rc, out = capture(['git', 'ls-remote', hp.UPSTREAM, 'refs/tags/' + tag, 'refs/tags/' + tag + '^{}'], timeout=60)
    refs = dict(reversed(line.split('\t', 1)) for line in out.splitlines() if '\t' in line) if rc == 0 else {}
    commit = refs.get('refs/tags/' + tag + '^{}') or refs.get('refs/tags/' + tag)
    if not commit or not hp.COMMIT.fullmatch(commit):
        raise ValueError('Cannot resolve the commit of ' + tag + '.')
    raw = UPSTREAM_RAW + commit + '/'
    pyproject = _get(raw + 'pyproject.toml').decode()
    import tomllib
    project = tomllib.loads(pyproject)['project']
    lock = tomllib.loads(_get(raw + 'uv.lock', limit=64 * 1024**2).decode())
    version = project['version']
    if not hp.CALENDAR_TAG.fullmatch(tag):
        if version not in ('0.0.0', tag[1:]):
            raise ValueError('Upstream semantic tag and project version disagree; review the release identity.')
        version = tag[1:]
    spec = project.get('requires-python', '')
    python = reviewed['python']
    minor = tuple(int(x) for x in python.split('.')[:2])
    lower = re.search(r'>=\s*3\.(\d+)', spec)
    upper = re.search(r'<\s*3\.(\d+)', spec)
    if (lower and minor < (3, int(lower[1]))) or (upper and minor >= (3, int(upper[1]))):
        raise ValueError('Upstream ' + tag + ' requires Python ' + spec + '; the reviewed interpreter ' + python
                         + ' needs a reviewed pin change.')
    supported = lock.get('supported-markers')
    if supported is not None:
        if not isinstance(supported, list) or len(supported) != 1 or not isinstance(supported[0], str):
            raise ValueError('Upstream ' + tag + ' has unsupported interpreter markers; a reviewed migration is required.')
        minimum = re.fullmatch(r"""python_full_version >= ['"](\d+\.\d+(?:\.\d+)?)['"]""", supported[0])
        if minimum is None:
            raise ValueError('Upstream ' + tag + ' has unsupported interpreter markers; a reviewed migration is required.')
        if tuple(int(n) for n in python.split('.')) < tuple(int(n) for n in minimum[1].split('.')):
            raise ValueError('Upstream ' + tag + ' locks dependencies for Python >= ' + minimum[1]
                             + '; the reviewed interpreter ' + python + ' needs a reviewed runtime migration.')
    refusal = upstream_engine_refusal(commit)
    if refusal:
        raise ValueError('Upstream ' + tag + ' ' + refusal + '; Hermes stays on the installed release until an '
                         'upstream release accepts this machine or a reviewed runtime change lands.')
    return hp.validate_pin({'repo': hp.UPSTREAM, 'tag': tag, 'commit': commit, 'version': version, 'python': python})


def upstream_engine_refusal(commit: str) -> str | None:
    """Evaluate the exact upstream package manifest against the builder's system tools."""
    try:
        package = json.loads(_get(UPSTREAM_RAW + commit + '/package.json'))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return None
    return engine_refusal(package.get('engines') if isinstance(package, dict) else None, build_runtimes())


def build_runtimes() -> dict:
    """The Node and pnpm versions om-hermes-build runs (PATH=/usr/bin); an unreadable one is left out."""
    out = {}
    for name in ('node', 'pnpm'):
        rc, text = capture(['/usr/bin/' + name, '--version'], timeout=20)
        m = re.fullmatch(r'v?(\d+\.\d+\.\d+)\S*', (text or '').strip())
        if rc == 0 and m:
            out[name] = m[1]
    return out


def _satisfies(version: str, spec: str) -> bool | None:
    """Whether version meets an npm engines range (comparators joined by ||, each like >=26, ^24.11.0,
    ~1.2, <11.10.0 or 1.x); None for syntax this does not read, such as a hyphen range or a sentence."""
    have = tuple(int(n) for n in version.split('.'))
    for alternative in spec.split('||'):
        met = True
        for part in alternative.split():
            m = re.fullmatch(r'(\^|~|>=|<=|>|<|=)?v?(?:[xX*]|(\d+)(?:\.(\d+))?(?:\.(\d+))?)(?:\.[xX*])*', part)
            if not m:
                return None
            if m[2] is None:
                continue                                    # '*' or 'x': any version
            op, given = m[1] or '=', [int(n) for n in m.groups()[1:] if n is not None]
            low = tuple(given + [0] * (3 - len(given)))
            # high: the first version past what the comparator names (1.2 -> 1.3.0, ^0.2.3 -> 0.3.0, ~1.2.3 -> 1.3.0).
            place = len(given) - 1
            if op == '^':
                place = min(place, next((i for i, n in enumerate(given) if n), place))
            elif op == '~':
                place = min(place, 1)
            high = low[:place] + (low[place] + 1,) + (0,) * (2 - place)
            met = met and {'>=': have >= low, '<': have < low, '>': have >= high,
                           '<=': have < high}.get(op, low <= have < high)
        if met:
            return True
    return False


def engine_refusal(engines, runtimes: dict) -> str | None:
    """Why a release's package.json engines refuse the build's Node or pnpm (pnpm enforces them with
    engineStrict, as ERR_PNPM_UNSUPPORTED_ENGINE), or None. Only node and pnpm are read."""
    if not isinstance(engines, dict):
        return None
    for name in ('node', 'pnpm'):
        spec, have = engines.get(name), runtimes.get(name)
        if not isinstance(spec, str) or have is None:
            continue
        verdict = _satisfies(have, spec)
        if verdict is None:
            return 'declares engines.' + name + ' ' + repr(spec[:60]) + ', a range OS cannot read'
        if not verdict:
            return 'requires ' + name + ' ' + spec + '; the build runs ' + name + ' ' + have
    return None


def plan_system(reviewed: dict | None) -> dict:
    """What --system would do for Hermes; failures describe themselves and never raise."""
    if reviewed is None:
        return {'action': 'skip', 'detail': 'this release carries no Hermes pin'}
    try:
        current = installed()
    except (OSError, ValueError) as e:
        return {'action': 'blocked', 'detail': 'installed release does not verify: ' + detail(e)}
    if current is None:
        return {'action': 'skip', 'detail': 'Hermes is not installed; sudo omctl host update apply stages it'}
    try:
        candidate = latest(reviewed)
    except (OSError, ValueError, KeyError) as e:
        return {'action': 'blocked', 'detail': 'latest-release discovery failed: ' + detail(e)}
    from om_toolchain import version_order
    try:
        order = version_order(hp.identity(candidate), current['identity'], 'hermes')
    except ValueError as e:
        return {'action': 'blocked', 'detail': detail(e), 'pin': candidate}
    if order < 0:
        return {'action': 'blocked', 'detail': 'installed ' + current['pin']['tag'] + ' is newer than upstream latest '
                + candidate['tag'] + '; downgrade refused', 'pin': candidate}
    if order == 0 and candidate['commit'] != current['pin']['commit']:
        return {'action': 'blocked', 'detail': 'upstream tag ' + candidate['tag'] + ' moved to another commit', 'pin': candidate}
    if hp.identity(candidate) == current['identity']:
        return {'action': 'current', 'pin': candidate, 'detail': 'installed release is the latest stable'}
    return {'action': 'update', 'pin': candidate, 'detail': current['pin']['tag'] + ' -> ' + candidate['tag']}


def system_update(plan: dict) -> dict:
    """--system: build the planned release side by side and activate it. Hermes is the only
    service --system may restart, and only when a new runtime actually needs activation."""
    if plan.get('action') != 'update':
        return {'action': plan.get('action', 'skip'), 'detail': plan.get('detail')}
    with management():
        blocked = journal_blocks()
        if blocked:
            return {'action': 'blocked', 'detail': blocked}
        if chats():
            return {'action': 'blocked', 'detail': 'a Hermes chat is open; update Hermes later with --system'}
        release = build(plan['pin'])
        if running()['state'] != 'active':
            # Never an unproven current: start/restart apply activates it with its checks.
            _link(hp.STAGED, release)
            return {'action': 'staged', 'identity': hp.identity(plan['pin']),
                    'detail': 'Hermes is not running; ' + hp.display(plan['pin']) + ' is staged: ' + ACTIVATE_HINT}
        return activate(release, reason='system')


# ---------- status ----------

def summary(reviewed: dict | None) -> dict:
    """Source pin, installed, running, staged and pending, for update status and host hermes status."""
    out = {'pin': hp.identity(reviewed) if reviewed else None, 'installed': None, 'running': None,
           'staged': None, 'service': None, 'pending': False, 'detail': None}
    # Who owns the home is read from PID1 alone, so a release marker problem never blanks it.
    life = lifecycle()
    out.update(mode=life['mode'], lifecycle=life)
    try:
        current, stage_, now = installed(), staged(), running()
    except (OSError, ValueError) as e:
        out['detail'] = 'not inspectable: ' + detail(e)
        return out
    out.update(installed=current and current['identity'], staged=stage_ and stage_['identity'],
               running=now.get('identity'), service=now['state'], enabled=now.get('enabled'))
    if life['mode'] == 'interactive':
        # The chat is what runs Hermes now; the paused gateway runs nothing.
        out['running'] = life['chat_release']
    # Pending means a running Hermes waits for restart apply; a stopped one activates a
    # staged release at its next start apply (status shows it on the Staged row).
    out['pending'] = now['state'] == 'active' and (bool(stage_) or (bool(current)
                                                   and now.get('identity') not in (None, current['identity'])))
    try:
        j = read_journal()
        if j and j['phase'] not in TERMINAL:
            out['detail'] = 'activation ' + j['id'][:8] + ' stopped at ' + j['phase'] + '; run ' + RESTART
    except (OSError, ValueError):
        out['detail'] = 'activation journal not inspectable'
    return out
