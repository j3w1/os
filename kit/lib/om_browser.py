"""`omctl host browser ACTION`: status, setup, start, stop, restart, doctor and version of OM Browser.

OM Browser is the owner's browser workstation on dev: Chromium on a persistent j3w1 profile, on its
own display (TigerVNC Xvnc and openbox), with a private session bus and gnome-keyring as its key
store, and CDP on a one-client socket only the OM Browser units can open (docs/browser/BROWSER.md). The units
run the launcher in om_browser_launch; this module stages them, sets them up and reports on them.

Every release writes the units, slice, group and folders inactive (`documents`); only
`sudo omctl host browser setup apply` creates the credential and the profile and enables the
units. Setup never wipes, replaces or re-seeds a profile: a folder that is not empty and carries no
CE marker is a refusal. Setup also registers the OM Browser MCP server with Claude Code and Codex through their
own CLIs (om_browser_agents); status asks the controller (om_browser_ctl) how it is.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import types

import om_browser_download_cap as download_cap
import om_browser_launch as launch
import om_browser_instances as instances
from om_core import DEV_HOST, atomic, capture, iso_now, require_host, run, uidgid, visible_memory_gib
from omctl.model import Refused
from omctl.style import echo

ACTIONS = ('status', 'setup', 'start', 'stop', 'restart', 'doctor', 'version')
MUTATING = ('setup', 'start', 'stop', 'restart')
TEMPLATES = pathlib.Path(__file__).resolve().parents[1] / 'templates'
UNIT_DIR = pathlib.Path('/etc/systemd/system')
SYSUSERS_DIR = pathlib.Path('/etc/sysusers.d')
TMPFILES_DIR = pathlib.Path('/etc/tmpfiles.d')
UDEV_RULES_DIR = download_cap.UDEV_RULES_DIR
UNIT_SUFFIXES = ('.service', '.socket', '.slice', '.timer', '.path')
SLICE = instances.MAIN.slice
DISPLAY_UNIT, SESSION_UNIT, BROWSER_UNIT = (instances.MAIN.unit(s) for s in ('-display', '-session', ''))
GROUP = instances.MAIN.group
CREDENTIAL_FILE = instances.MAIN.credential
#: The controller's last observation of Chromium's key store (Browser.getHistograms), when it writes one.
OSCRYPT_OBSERVED = launch.STATE / 'oscrypt.json'
#: The controller's API socket (root creates it: om-browser-controller.socket) and the status it writes every 10 s.
CONTROL_SOCKET = instances.MAIN.control_socket
CONTROLLER_STATUS = launch.STATE / 'status.json'
PACKAGES = ('chromium', 'tigervnc', 'openbox', 'gnome-keyring', 'xdotool', 'xclip', 'xorg-xwd')
PROGRAMS = (launch.CHROMIUM, launch.XVNC, launch.OPENBOX, launch.DBUS_DAEMON, launch.KEYRING_DAEMON, launch.BUSCTL)
START = instances.MAIN.command('start')
SETUP = instances.MAIN.command('setup')
RESTART = instances.MAIN.command('restart')
CONTROLLER_UNIT = instances.MAIN.unit('-controller')
#: The supported recovery when the controller's X bind is lost (#335): only the controller restarts.
RESTART_CONTROLLER = instances.MAIN.command('restart --controller')
#: Only viewer enable in name mode owns these units. Browser setup stages them, but neither setup nor
#: the ordinary browser start may enable/start the private-name TLS listener or order a certificate.
VIEWER_UNITS = frozenset({'om-browser-tls.socket', 'om-browser-tls.service',
                          'om-browser-tls-renew.service', 'om-browser-tls-renew.timer'})


def paths():
    """Paths and lifecycle names for this host invocation; no selected value comes from a client request."""
    instance = instances.current()
    if instance == instances.MAIN:
        return sys.modules[__name__]
    return types.SimpleNamespace(SLICE=instance.slice, DISPLAY_UNIT=instance.unit('-display'),
        SESSION_UNIT=instance.unit('-session'), BROWSER_UNIT=instance.unit(), GROUP=instance.group,
        CREDENTIAL_FILE=instance.credential, OSCRYPT_OBSERVED=instance.state / 'oscrypt.json',
        CONTROL_SOCKET=instance.control_socket, CONTROLLER_STATUS=instance.state / 'status.json',
        START=instance.command('start'), SETUP=instance.command('setup'), RESTART=instance.command('restart'),
        CONTROLLER_UNIT=instance.unit('-controller'), RESTART_CONTROLLER=instance.command('restart --controller'))


# ---------- generated files ----------

def memory_budget(visible_gib) -> tuple:
    """Return the selected browser's (MemoryHigh, MemoryMax) in whole GiB.

    Main gets 15% of visible memory and other instances get an eighth. The hard limit
    stays between 4 and 16 GiB to leave room for other workloads.
    """
    share = visible_gib * 0.15 if instances.current() == instances.MAIN else visible_gib // 8
    hard = max(4, min(16, int(share)))
    return hard - 1, hard


def destination(name: str) -> pathlib.Path | None:
    """Where a kit/templates/om-browser* file is installed; None for files read from the installed kit."""
    if name.endswith(UNIT_SUFFIXES):
        return UNIT_DIR / name
    if name.endswith('.sysusers'):
        return SYSUSERS_DIR / (name[:-len('.sysusers')] + '.conf')
    if name.endswith('.tmpfiles'):
        return TMPFILES_DIR / (name[:-len('.tmpfiles')] + '.conf')
    return None


def documents(templates=None, visible_gib=None, *, instance=None) -> dict:
    with instances.selected(instances.resolve(instance)):
        return _documents(templates, visible_gib)


def _documents(templates=None, visible_gib=None) -> dict:
    """{installed path: text} of every kit/templates/om-browser* unit, slice, sysusers and tmpfiles file.

    Generic on purpose: a template another part of OM Browser adds (the controller's unit) is staged
    and set up without a change here. A template with memory placeholders (the slice) is filled from
    `visible_gib`, the host's visible memory, and left out when that is not given."""
    templates = pathlib.Path(templates or TEMPLATES)
    docs = {}
    instance = instances.current()
    for path, name in instances.templates(templates, instance):
        dest = destination(name)
        if dest is None:
            continue
        text = instances.render(path.read_text(), instance)
        if '@MEMORY_' in text:
            if visible_gib is None:
                continue
            high, hard = memory_budget(visible_gib)
            text = text.replace('@MEMORY_HIGH@', str(high)).replace('@MEMORY_MAX@', str(hard))
        docs[str(dest)] = text
    phone_group = templates / 'om-phone-controller.conf'
    if instance == instances.MAIN:
        docs[str(download_cap.MOUNT_UNIT_PATH)] = download_cap.mount_unit_text()
        docs[str(download_cap.UDEV_RULE_PATH)] = download_cap.udev_rule_text()
    if instance == instances.MAIN and phone_group.is_file():
        docs[str(UNIT_DIR / 'om-browser-controller.service.d/om-phone.conf')] = phone_group.read_text()
    return docs


def unit_names(templates=None, suffixes=('.service',), *, instance=None) -> list:
    with instances.selected(instances.resolve(instance)):
        return _unit_names(templates, suffixes)


def _unit_names(templates=None, suffixes=('.service',)) -> list:
    """The ordinary OM Browser units: display, session, browser, then the others; viewer units are opt-in."""
    templates = pathlib.Path(templates or TEMPLATES)
    instance = instances.current()
    names = sorted(name for path, name in instances.templates(templates, instance)
                   if name.endswith(suffixes) and path.name not in VIEWER_UNITS)
    first = [n for n in (paths().DISPLAY_UNIT, paths().SESSION_UNIT, paths().BROWSER_UNIT) if n in names]
    return first + [n for n in names if n not in first]


def installable(templates=None, *, instance=None) -> list:
    with instances.selected(instances.resolve(instance)):
        return _installable(templates)


def _installable(templates=None) -> list:
    """The units setup enables: ordinary units with [Install], including ui-tls.socket and main's download mount. Viewer units stay off."""
    templates = pathlib.Path(templates or TEMPLATES)
    sources = {name: path for path, name in instances.templates(templates)}
    units = [n for n in unit_names(templates, UNIT_SUFFIXES) if '\n[Install]' in '\n' + sources[n].read_text()]
    if instances.current() == instances.MAIN:
        units.append(download_cap.MOUNT_UNIT)
    return units


# ---------- the profile ----------

def seed_documents() -> dict:
    """{relative path: JSON text} written once into a new profile before Chromium first runs it.

    Local State names the profile (Chromium reads the visible name from there); Preferences turn on
    developer mode (otherwise a reload disables an unpacked extension), keep downloads in
    ~/Downloads/om-browser without asking, continue where the browser left off, and switch off
    Chromium's own password saving: the Password Manager offers that instead."""
    downloads = str(launch.paths().DOWNLOADS)
    local_state = {'profile': {'info_cache': {'Default': {'name': launch.OWNER, 'is_using_default_name': False,
                                                          'user_name': '',
                                                          'avatar_icon': 'chrome://theme/IDR_PROFILE_AVATAR_26'}},
                               'last_used': 'Default', 'profiles_order': ['Default']}}
    preferences = {'profile': {'name': launch.OWNER, 'using_default_name': False},
                   'extensions': {'ui': {'developer_mode': True}},
                   'download': {'default_directory': downloads, 'prompt_for_download': False, 'directory_upgrade': True},
                   'savefile': {'default_directory': downloads},
                   'session': {'restore_on_startup': 1},
                   'credentials_enable_service': False,
                   'credentials_enable_autosignin': False}
    return {'Local State': json.dumps(local_state, indent=1) + '\n',
            'Default/Preferences': json.dumps(preferences, indent=1) + '\n'}


#: The seeded settings and where Chromium keeps each, for `seeded_prefs` to read back.
SEEDED = {
    'profile name (Local State)': ('Local State', ('profile', 'info_cache', 'Default', 'name')),
    'profile name is chosen (Local State)': ('Local State', ('profile', 'info_cache', 'Default', 'is_using_default_name')),
    'profile name (Preferences)': ('Default/Preferences', ('profile', 'name')),
    'developer mode': ('Default/Preferences', ('extensions', 'ui', 'developer_mode')),
    'download folder': ('Default/Preferences', ('download', 'default_directory')),
    'downloads without asking': ('Default/Preferences', ('download', 'prompt_for_download')),
    'save-as folder': ('Default/Preferences', ('savefile', 'default_directory')),
    'continue where you left off': ('Default/Preferences', ('session', 'restore_on_startup')),
    'built-in password saving off': ('Default/Preferences', ('credentials_enable_service',)),
    'automatic sign-in off': ('Default/Preferences', ('credentials_enable_autosignin',)),
}


def _dig(doc, keys):
    for key in keys:
        if not isinstance(doc, dict) or key not in doc:
            return None
        doc = doc[key]
    return doc


def seeded_prefs(profile=None) -> dict:
    """{setting: 'kept' | 'changed' | 'missing' | 'unreadable'}: what Chromium did with each seeded setting,
    against what seed_documents writes."""
    profile = pathlib.Path(profile or launch.paths().PROFILE)
    seeded = {rel: json.loads(text) for rel, text in seed_documents().items()}
    files, out = {}, {}
    for label, (rel, keys) in SEEDED.items():
        if rel not in files:
            try:
                files[rel] = json.loads((profile / rel).read_text())
            except (OSError, ValueError, UnicodeDecodeError):
                files[rel] = None
        doc, want = files[rel], _dig(seeded[rel], keys)
        value = _dig(doc, keys) if doc is not None else None
        out[label] = 'unreadable' if doc is None else 'missing' if value is None else 'kept' if value == want else 'changed'
    return out


def profile_state(profile=None) -> str:
    """'absent', 'empty', 'ce' (carries the CE marker) or 'foreign' (anything else: never touched)."""
    profile = pathlib.Path(profile or launch.paths().PROFILE)
    if profile.is_symlink():
        return 'foreign'
    if not profile.exists():
        return 'absent'
    if not profile.is_dir():
        return 'foreign'
    if launch.read_marker(profile):
        return 'ce'
    try:
        return 'foreign' if any(profile.iterdir()) else 'empty'
    except OSError:
        return 'foreign'


def _open_dir(path: pathlib.Path) -> int:
    """A descriptor of a folder, every component opened without following a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open('/', flags)
    try:
        for part in pathlib.Path(os.path.abspath(path)).parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _write_new(dir_fd: int, name: str, text: str, owner):
    """Create a file in an open folder: never through a link, never over an existing file."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, 'w') as f:
        os.fchown(fd, *owner)
        f.write(text)
        f.flush()
        os.fsync(fd)


def seed_profile(profile=None) -> list:
    """Seed an empty profile folder and mark it CE's. Runs as root inside the owner's home, so every
    file is created through descriptors opened without following links, and nothing existing is
    overwritten. Returns the files written."""
    profile = pathlib.Path(profile or launch.paths().PROFILE)
    state = profile_state(profile)
    if state != 'empty':
        raise ValueError('The profile folder ' + str(profile) + ' is ' + state + '; only an empty one is seeded.')
    owner = uidgid()
    fd = _open_dir(profile)
    try:
        if os.fstat(fd).st_uid != owner[0] or os.listdir(fd):
            raise ValueError(str(profile) + ' changed while it was being seeded; nothing was written.')
        os.mkdir('Default', 0o700, dir_fd=fd)
        sub = os.open('Default', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            os.fchown(sub, *owner)
            written = []
            for rel, text in seed_documents().items():
                folder, _, name = rel.rpartition('/')
                _write_new(sub if folder == 'Default' else fd, name, text, owner)
                written.append(rel)
        finally:
            os.close(sub)
        marker = {'schema': 1, 'kind': 'ce-browser-profile', 'profile': launch.OWNER, 'created': iso_now().isoformat(),
                  'seeded': sorted(SEEDED)}
        # The marker last: a profile with it is a finished seed.
        _write_new(fd, launch.MARKER, json.dumps(marker, indent=1) + '\n', owner)
        return written + [launch.MARKER]
    finally:
        os.close(fd)


def owner_folders() -> list:
    """(path, mode) of every persistent OM Browser folder, parents first."""
    data, session = launch.paths().DATA, launch.paths().SESSION
    return [(data, 0o700), (data / 'profiles', 0o700), (launch.paths().PROFILE, 0o700), (session, 0o700),
            (session / 'data', 0o700), (session / 'config', 0o700), (session / 'cache', 0o700),
            (launch.paths().STATE, 0o700), (launch.paths().DOWNLOADS.parent, None), (launch.paths().DOWNLOADS, 0o700)]


def make_owner_folders():
    """Create the folders as the owner's, without following a link anywhere (they are in a home that
    same-uid processes can write while root runs this)."""
    from om_machine_update import _owned_dir
    for path, mode in owner_folders():
        _owned_dir(path, mode)


# ---------- the key store credential ----------

def create_credential(path=None) -> bool:
    """Create the encrypted key store credential once; an existing one is kept (replacing it would
    lock the keyring it opens). The password is random, goes to systemd-creds on stdin, and is never
    printed, logged or written in clear."""
    path = pathlib.Path(path or paths().CREDENTIAL_FILE)
    if path.exists():
        return False
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(folder)
    # Setup runs as root, so the folder must be root's alone (0700): no link, nobody else's.
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise ValueError(str(folder) + ' must be root\'s alone (0700); nothing was written.')
    tmp = folder / ('.' + path.name + '.new')
    tmp.unlink(missing_ok=True)
    p = subprocess.run(['systemd-creds', 'encrypt', '--with-key=host', '--name=' + launch.CREDENTIAL, '-', str(tmp)],
                       input=secrets.token_urlsafe(48), text=True, capture_output=True, timeout=60)
    if p.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise ValueError('systemd-creds could not encrypt the key store credential: '
                         + ((p.stderr or p.stdout).strip().splitlines() or ['no message'])[0][:200])
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return True


#: What setup writes: the launcher's settings with the Password Manager extension this release installs
#: and its native-messaging host (manifest staged by the release in /etc/chromium/native-messaging-hosts).
#: The launcher's own default, when the file is absent, stays without an extension.
SHIPPED_SETTINGS = dict(launch.DEFAULT_SETTINGS, extension='/usr/local/lib/om/browser/extension',
                        native_host='com.example.om_browser')
#: Exact pre-rename extension path from before /usr/local/lib/ce-devbox became /usr/local/lib/om (#746).
LEGACY_EXTENSION = '/usr/local/lib/ce-devbox/browser/extension'


def shipped_settings() -> dict:
    return dict(launch.default_settings(), extension=SHIPPED_SETTINGS['extension'],
                native_host=SHIPPED_SETTINGS['native_host'])


def write_settings(path=None, *, create: bool = True) -> bool:
    """The launcher settings: written with SHIPPED_SETTINGS when absent (unless `create` is False), or when
    the file still holds exactly the earlier default CE wrote (no extension); an existing file whose
    `extension` is the exact stale pre-rename path is updated in place to the installed extension while
    preserving unrelated settings and existing permissions. Any other existing file is validated and kept."""
    path = pathlib.Path(path or launch.paths().SETTINGS)
    mode = 0o644
    if not os.path.lexists(path):
        if not create:
            return False
        updated = shipped_settings()
    else:
        try:
            current = launch.read_settings(path)
        except launch.Refusal as refusal:
            raise ValueError(str(refusal)) from None
        if create and current == launch.default_settings():
            updated = shipped_settings()
        elif current.get('extension') == LEGACY_EXTENSION:
            updated = dict(current, extension=SHIPPED_SETTINGS['extension'])
            mode = stat.S_IMODE(os.lstat(path).st_mode) & 0o777
        else:
            return False
    atomic(path, json.dumps(updated, indent=2) + '\n', mode)
    return True


def reconcile_settings() -> list[str]:
    """Update the exact stale pre-rename extension path in existing browser settings files,
    preserving unrelated configuration and established validation/atomicity."""
    changed = []
    for instance in instances.INSTANCES.values():
        with instances.selected(instance):
            path = pathlib.Path(launch.paths().SETTINGS)
            if write_settings(path, create=False):
                changed.append(str(path))
    return changed


# ---------- facts ----------

def missing_programs() -> list:
    return [str(p) for p in PROGRAMS if not pathlib.Path(p).is_file()]


def group_members() -> list | None:
    """Members of the om-browser group, or None when it does not exist yet."""
    try:
        return list(grp.getgrnam(paths().GROUP).gr_mem)
    except KeyError:
        return None


def unit_facts(names, *, deadline: float | None = None, clock=time.monotonic) -> dict:
    """{unit: {load, active, sub, enabled, restarts, result, main_pid}} from systemctl show."""
    out = {}
    props = 'LoadState,ActiveState,SubState,UnitFileState,NRestarts,Result,MainPID,ExecMainStatus,PrivatePIDs,ExecMainStartTimestamp'
    for name in names:
        cap_timeout = 20
        if deadline is not None:
            rem = deadline - clock()
            if rem <= 0:
                raise TimeoutError('unit_facts deadline exceeded')
            cap_timeout = min(20, rem)
        rc, text = capture(['systemctl', 'show', name, '--property=' + props, '--timestamp=unix'], timeout=cap_timeout)
        if deadline is not None and rc == 127 and 'TimeoutExpired' in text:
            raise TimeoutError('unit_facts timed out before deadline')
        values = dict(line.split('=', 1) for line in text.splitlines() if '=' in line) if rc == 0 else {}
        out[name] = {'load': values.get('LoadState', 'unknown'), 'active': values.get('ActiveState', 'unknown'),
                     'sub': values.get('SubState', ''), 'enabled': values.get('UnitFileState', 'unknown'),
                     'restarts': int(values['NRestarts']) if values.get('NRestarts', '').isdigit() else None,
                     'result': values.get('Result', ''), 'main_pid': int(values.get('MainPID') or 0) or None,
                     'last_exit': int(values['ExecMainStatus']) if values.get('ExecMainStatus', '').isdigit() else None}
        out[name]['private_pids_loaded'] = values.get('PrivatePIDs', 'unknown')
        started = values.get('ExecMainStartTimestamp', '')
        try:
            out[name]['started_at_unix'] = float(started[1:]) if started.startswith('@') else None
        except ValueError:
            out[name]['started_at_unix'] = None
        out[name]['process_view'] = launch.process_view(out[name]['main_pid'])
    return out


def x_units() -> list:
    """The units that bind the display's X socket folder on /tmp/.X11-unix in their private /tmp (#335)."""
    instance = instances.current()
    return [instance.unit(''), instance.unit('-display'), instance.unit('-controller')]


def x_bind_facts(units: dict) -> dict:
    """{unit: present | missing | not-running | not-inspectable} for each X unit: whether its private /tmp still has
    the X11 folder its bind is mounted on. Root only; one read-only stat of /proc/PID/root/tmp/.X11-unix per unit,
    which never enters the unit, changes nothing and cannot block. A unit outside `units` is asked about alone."""
    out = {}
    for name in x_units():
        facts = units.get(name)
        if facts is None:
            facts = unit_facts([name]).get(name) or {}
        pid = facts.get('main_pid')
        if os.geteuid() != 0:
            out[name] = 'not-inspectable'
        elif not pid or facts.get('active') != 'active':
            out[name] = 'not-running'
        else:
            try:
                out[name] = 'present' if stat.S_ISDIR(os.stat(launch.PROC / str(pid) / 'root/tmp/.X11-unix').st_mode) \
                    else 'missing'
            except FileNotFoundError:
                out[name] = 'missing'
            except OSError:
                out[name] = 'not-inspectable'
    return out


def package_versions(names=None) -> dict:
    """{package: version or None} from the local package database, one package at a time (a missing one
    is None, not a failure)."""
    import om_machine_update
    names = names if names is not None else PACKAGES
    out = {}
    for name in names:
        try:
            out[name] = om_machine_update.package_versions((name,)).get(name)
        except ValueError:
            out[name] = None
    return out


def local_state(profile=None) -> dict:
    try:
        data = json.loads((pathlib.Path(profile or launch.paths().PROFILE) / 'Local State').read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def oscrypt_backend(histograms) -> dict:
    """Which key Chromium encrypts with, from Browser.getHistograms({query: 'OSCrypt'}) (the controller
    reads it over CDP and may pass `histograms`, the list it got). No secret is involved.

    The Secret Service provider's own InitStatus decides. Qualified on Chromium 154 (qual-browser Q6):
    --password-store=basic gives 11; a Secret Service that is missing or locked gives 6, a silent fallback to
    the fixed v10 key. Observed on the installed unit (4.4.1 on dev, 2026-10-15): a working Secret Service
    gives 0, with every cookie v11. Its EncryptorKeyCount.TemporarilyUnavailable 1 is then the Secret Portal
    provider's (InitStatus 1: OM Browser's session runs no xdg-desktop-portal), so it does not mean a fallback."""
    values = {}
    for h in histograms or []:
        if not isinstance(h, dict) or not isinstance(h.get('name'), str):
            continue
        hits = [b.get('low') for b in h.get('buckets') or [] if isinstance(b, dict) and b.get('count')]
        if hits:
            values[h['name']] = hits[0]
    status = values.get('OSCrypt.FreedesktopSecretKeyProvider.InitStatus')
    if status is None:
        return {'backend': 'unknown', 'detail': 'no OSCrypt key-provider sample yet', 'values': values}
    if status == 11:
        return {'backend': 'basic', 'detail': 'the basic store: Chromium\'s fixed key', 'values': values}
    if status != 0:
        return {'backend': 'fallback', 'detail': 'the Secret Service was unavailable (InitStatus ' + str(status)
                + '): Chromium fell back to its fixed v10 key', 'values': values}
    return {'backend': 'secret-service', 'detail': 'gnome-libsecret answered (InitStatus 0)', 'values': values}


def cookie_prefixes(profile=None) -> dict:
    """{'v10': n, 'v11': n, ...}: how the profile's cookies are encrypted, read without the browser and
    without any secret: v11 is the key-store key, v10 Chromium's fixed key."""
    db = pathlib.Path(profile or launch.paths().PROFILE) / 'Default/Cookies'
    if not db.is_file():
        return {}
    try:
        con = sqlite3.connect('file:' + str(db) + '?mode=ro&immutable=1', uri=True, timeout=2)
        try:
            rows = con.execute('SELECT substr(encrypted_value, 1, 3), count(*) FROM cookies '
                               'WHERE length(encrypted_value) > 0 GROUP BY 1').fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return {'unreadable': 1}
    return {(p.decode('ascii', 'replace') if isinstance(p, bytes) else str(p)): n for p, n in rows}


def keystore_check() -> tuple:
    """The key store as the browser sees it. The session bus admits only j3w1 with the om-browser group,
    so root asks through setpriv with exactly those credentials; anyone else cannot look."""
    if os.geteuid() != 0:
        return 'not-inspectable', ('run with sudo: ' + str(launch.paths().RUNTIME) + ' is open only to the '
                                   + instances.current().title + ' units')
    uid, gid = uidgid()
    try:
        group = grp.getgrnam(paths().GROUP).gr_gid
    except KeyError:
        return 'absent', 'the ' + paths().GROUP + ' group does not exist (run setup)'
    return launch.keystore_state(prefix=['setpriv', '--reuid=' + str(uid), '--regid=' + str(gid),
                                         '--groups=' + str(group), '--inh-caps=-all', '--bounding-set=-all',
                                         '--no-new-privs'])


def controller_status(path=None, timeout: float = 3.0) -> dict:
    """The controller as it reports itself: asked over its socket (the owner and root may ask for status), or its
    last status.json when it does not answer. Never raises; `source` says where the answer came from."""
    import socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(path or paths().CONTROL_SOCKET))
            s.sendall(b'{"v": 1, "op": "status"}\n')
            data = b''
            while not data.endswith(b'\n') and len(data) < 4 * 1024 * 1024:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data)
        if isinstance(reply, dict) and reply.get('ok') and isinstance(reply.get('status'), dict):
            return {'source': 'socket', **reply['status']}
        why = 'the controller refused: ' + str((reply or {}).get('message') if isinstance(reply, dict) else reply)[:160]
    except (OSError, ValueError) as e:
        why = 'the controller did not answer (' + type(e).__name__ + ')'
    try:
        last = json.loads(paths().CONTROLLER_STATUS.read_text())
        if isinstance(last, dict):
            return {'source': 'file', 'unreachable': why, **last}
    except (OSError, ValueError):
        pass
    return {'source': None, 'unreachable': why}


def controller_summary(c: dict) -> dict:
    """The few facts host status shows from the controller's status."""
    engine, control = c.get('engine') or {}, c.get('control') or {}
    desktop = c.get('desktop') if isinstance(c.get('desktop'), dict) else {}
    lease = control.get('lease') or None
    live_activity_known = c.get('source') == 'socket' and isinstance(control, dict) and 'activity' in control
    activity = control.get('activity') if live_activity_known else None
    return {'source': c.get('source'), 'unreachable': c.get('unreachable'), 'written_at': c.get('written_at'),
            'engine': engine.get('state'), 'engine_detail': engine.get('detail') or None,
            'browser_version': engine.get('browser_version'), 'engine_version': engine.get('engine_version'),
            'playwright_mcp': engine.get('playwright_mcp'), 'restarts': engine.get('restarts'),
            'blocking_pages': engine.get('blocking_pages') or [],
            'key_store': (c.get('key_store') or {}).get('backend'),
            'epoch': control.get('epoch'), 'mode': control.get('mode'),
            'credential_flow': bool(control['credential_flow']) if 'credential_flow' in control else None,
            'takeover_waiting': bool(control.get('takeover_waiting')) if control else None,
            'resuming': bool(control.get('resuming')) if control else None,
            'control_requests': sum(1 for r in control['requests'] if r.get('state') == 'pending')
                                if 'requests' in control else None,
            'lease': ({k: lease.get(k) for k in ('principal', 'label', 'purpose', 'since')} if lease else None),
            'activity': ({k: activity.get(k) for k in ('session', 'principal', 'who', 'what', 'kind', 'since')}
                         if isinstance(activity, dict) else None),
            'activity_observed': live_activity_known,
            'auth_waits': sum(1 for w in c.get('auth_waits') or [] if w.get('state') == 'pending'),
            'downloads_in_progress': (c.get('downloads') or {}).get('in_progress'),
            'sessions': len(c.get('sessions') or []),
            'display_reachable': desktop.get('reachable'), 'display_reason': desktop.get('unreachable_reason'),
            'clipboard_clear': desktop.get('clipboard_clear')}


def running_chromium(controller: dict) -> tuple | None:
    """The Chromium version the running browser reports, from the controller's live answer only: its last
    status.json may be older than the browser that runs now."""
    if controller.get('source') != 'socket':
        return None
    return launch.parse_version(controller.get('browser_version') or '')


def agents_status() -> dict:
    import om_browser_agents
    return om_browser_agents.status(instance=instances.current())


def du_bytes(path) -> int | None:
    rc, out = capture(['du', '-sb', '--', str(path)], timeout=60)
    try:
        return int(out.split()[0]) if rc == 0 else None
    except (IndexError, ValueError):
        return None


def slice_facts() -> dict:
    props = 'MemoryCurrent,MemoryHigh,MemoryMax,TasksCurrent,TasksMax'
    rc, out = capture(['systemctl', 'show', paths().SLICE, '--property=' + props])
    values = dict(line.split('=', 1) for line in out.splitlines() if '=' in line) if rc == 0 else {}
    return {k: values.get(k) for k in props.split(',')}


GLYCIN_CONF_DIR = pathlib.Path('/usr/share/glycin-loaders/2+/conf.d')


def _read_regular_under(root: pathlib.Path, rel: pathlib.Path, limit: int) -> bytes:
    """Walk from root component-by-component with O_DIRECTORY|O_NOFOLLOW and read a regular leaf
    non-blockingly up to limit+1 bytes; raises OSError/PermissionError on symlinks, FIFOs, or errors."""
    parts = rel.parts
    if not parts or any(p in ('', '.', '..') for p in parts):
        raise OSError('invalid relative path')
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = nxt
        fd = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError('not a regular file')
            chunks = bytearray()
            while len(chunks) <= limit:
                chunk = os.read(fd, limit + 1 - len(chunks))
                if not chunk:
                    break
                chunks.extend(chunk)
            return bytes(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def file_dialog_icon_loader_status(*, icon_path: pathlib.Path | None = None,
                                   glycin_conf_dir: pathlib.Path | None = None,
                                   running: bool = False,
                                   staged_root: pathlib.Path | None = None) -> dict:
    """Verify GTK file-dialog ICNS fallback still decodes without glycin after Arch updates (#420).
    When the browser is running, also verify the staged runtime files match our expected bytes without
    ever passing a browser-writable file to libgdk_pixbuf as root."""
    conf_dir = glycin_conf_dir if glycin_conf_dir is not None else GLYCIN_CONF_DIR
    if conf_dir.is_dir():
        try:
            for conf in sorted(conf_dir.glob('*.conf')):
                for line in conf.read_text(encoding='utf-8', errors='replace').splitlines():
                    if line.strip().lower() == '[loader:image/x-icns]':
                        return {'ok': False, 'state': 'glycin-claims-icns',
                                'detail': f'glycin ({conf.name}) claims image/x-icns; do not use Save as / Open file'}
        except OSError as exc:
            return {'ok': None, 'state': 'not-inspectable', 'detail': f'cannot inspect glycin config: {exc}'}
    if running:
        root = launch.gtk_theme_root() if staged_root is None else staged_root
        try:
            for dest, expected in launch.gtk_staged_files(root).items():
                if _read_regular_under(root, dest.relative_to(root), len(expected)) != expected:
                    return {'ok': False, 'state': 'missing-staged',
                            'detail': 'staged GTK file-dialog icons altered for running browser; do not use Save as / Open file'}
        except PermissionError:
            return {'ok': None, 'state': 'not-inspectable',
                    'detail': f'staged GTK icons in {root} are root-only; run with sudo'}
        except OSError:
            return {'ok': False, 'state': 'missing-staged',
                    'detail': 'staged GTK file-dialog icons missing for running browser; do not use Save as / Open file'}
    if icon_path is not None and not icon_path.is_file():
        return {'ok': False, 'state': 'missing-icon',
                'detail': 'shipped ICNS fallback icon missing; do not use Save as / Open file'}
    import ctypes
    try:
        lib = ctypes.CDLL('libgdk_pixbuf-2.0.so.0')
    except OSError:
        return {'ok': None, 'state': 'not-inspectable', 'detail': 'libgdk_pixbuf-2.0.so.0 not available'}
    lib.gdk_pixbuf_new_from_file.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.gdk_pixbuf_new_from_file.restype = ctypes.c_void_p
    err = ctypes.c_void_p()
    with tempfile.TemporaryDirectory() as tmp:
        probe_path = icon_path
        if probe_path is None:
            probe_path = pathlib.Path(tmp) / 'image-missing.png'
            probe_path.write_bytes(launch.build_icns('status/image-missing.png'))
        pb = lib.gdk_pixbuf_new_from_file(os.fsencode(probe_path), ctypes.byref(err))
    if pb:
        unref = getattr(lib, 'g_object_unref', None)
        if unref is not None:
            unref.argtypes = [ctypes.c_void_p]
            unref.restype = None
            unref(pb)
        return {'ok': True, 'state': 'ok', 'detail': 'ICNS fallback icon decodes without glycin'}
    if err.value:
        gfree = getattr(lib, 'g_error_free', None)
        if gfree is not None:
            gfree.argtypes = [ctypes.c_void_p]
            gfree.restype = None
            gfree(err)
    return {'ok': False, 'state': 'icns-failed',
            'detail': 'gdk-pixbuf cannot decode ICNS fallback icon; do not use Save as / Open file'}


def status_model() -> dict:
    import om_release
    names = unit_names()
    units = unit_facts(names)
    profile = launch.paths().PROFILE
    state = local_state(profile)
    installed = launch.parse_version(package_versions(('chromium',)).get('chromium') or '')
    last = launch.last_version(profile)
    members = group_members()
    ks_state, ks_detail = keystore_check()
    os_crypt = state.get('os_crypt') if isinstance(state.get('os_crypt'), dict) else None
    try:
        observed = json.loads(paths().OSCRYPT_OBSERVED.read_text())
    except (OSError, ValueError):
        observed = None
    try:
        free = shutil.disk_usage(launch.HOME).free
    except OSError:
        free = None
    restart_props = {n: units[n]['restarts'] for n in names}
    controller = controller_summary(controller_status())
    running = running_chromium(controller)
    lock = launch.lock_state(profile)
    m = {
        'schema': 1,
        'setup': {'profile': profile_state(profile), 'group': 'absent' if members is None else 'present',
                  'group_members': members or [],
                  'credential': ('present' if paths().CREDENTIAL_FILE.exists() else 'absent') if os.geteuid() == 0
                  else 'not-inspectable',
                  'settings': _settings_state(), 'missing_programs': missing_programs()},
        'units': units,
        'display': {'display': launch.paths().DISPLAY, 'rfb': str(launch.paths().VNC_SOCKET), 'cdp': str(launch.paths().CDP_SOCKET),
                    'tcp': 'none: the display unit has no network (PrivateNetwork=yes) and Xvnc runs with -rfbport -1'},
        'keystore': {'state': ks_state, 'detail': ks_detail,
                     'oscrypt_local_state': _os_crypt_shape(os_crypt),
                     'oscrypt_observed': observed,
                     'cookies': cookie_prefixes(profile)},
        'profile': {'path': str(profile), 'name': _dig(state, ('profile', 'info_cache', 'Default', 'name')),
                    'last_version': launch.version_text(last) if last else None,
                    'installed_chromium': launch.version_text(installed) if installed else None,
                    'running_chromium': launch.version_text(running) if running else None,
                    'restart_needed': bool(running and installed and running != installed),
                    'downgrade': bool(last and installed and last > installed),
                    'lock': 'none' if lock.get('profile_absent') else lock['state'],
                    'seeded': seeded_prefs(profile) if profile_state(profile) == 'ce' else {}},
        'disk': {'profile_bytes': du_bytes(launch.paths().DATA) if launch.paths().DATA.is_dir() else None,
                 'downloads_bytes': du_bytes(launch.paths().DOWNLOADS) if launch.paths().DOWNLOADS.is_dir() else None,
                 'home_free_bytes': free},
        'download_cap': (download_cap.status_summary(mountpoint=launch.paths().DOWNLOADS, proc=launch.PROC,
                                                     units=units)
                         if instances.current() == instances.MAIN else None),
        'slice': slice_facts(),
        'restarts': restart_props,
        'controller': controller,
        'controller_restarts': om_release.browser_controller_restarts(),
        'x_binds': x_bind_facts(units),
        'file_dialog_icons': file_dialog_icon_loader_status(
            running=units.get(paths().BROWSER_UNIT, {}).get('active') == 'active'),
        'agents': agents_status(),
        'preservation': preservation(),
    }
    m['attention'] = attention(m)
    return m


def preservation() -> dict:
    """The upgrade rollback copy, the folders live restores moved aside, and (as root) the last backup."""
    try:
        import om_browser_preserve      # imported here: it imports this module
        return om_browser_preserve.preservation_status()
    except Exception as e:
        return {'error': type(e).__name__ + ': ' + str(e)[:200]}


def _settings_state() -> str:
    try:
        settings = launch.read_settings()
    except launch.Refusal as refusal:
        return 'invalid: ' + str(refusal)
    if settings == shipped_settings():
        return 'default'
    return 'no extension (setup writes the default)' if settings == launch.default_settings() else 'configured'


def _os_crypt_shape(os_crypt) -> dict | None:
    """Only the shape of Local State's os_crypt: its keys and the portal's last result, never a value."""
    if os_crypt is None:
        return None
    portal = os_crypt.get('portal') if isinstance(os_crypt.get('portal'), dict) else {}
    return {'keys': sorted(os_crypt), 'portal_prev_init_success': portal.get('prev_init_success')}


def attention(m) -> list:
    """What the owner should look at; an empty list is a healthy, set-up browser."""
    out = []
    s = m['setup']
    if s['missing_programs']:
        out.append('missing programs: ' + ', '.join(s['missing_programs']) + ' (sudo omctl host update apply --missing)')
    if s['profile'] != 'ce':
        out.append('the profile is ' + s['profile'] + ' (' + paths().SETUP + ')')
    if s['group_members']:
        out.append('the ' + paths().GROUP + ' group has members (' + ', '.join(s['group_members']) + '): only the units may carry it')
    if s['settings'].startswith('invalid'):
        out.append('launcher settings ' + s['settings'])
    if m['profile']['downgrade']:
        out.append('Chromium ' + str(m['profile']['installed_chromium']) + ' is older than the profile ('
                   + str(m['profile']['last_version']) + '): the browser refuses to start')
    if m['profile'].get('restart_needed'):
        out.append('the browser runs Chromium ' + str(m['profile']['running_chromium']) + ', but '
                   + str(m['profile']['installed_chromium']) + ' is installed: it takes effect when the browser '
                   'restarts (' + paths().RESTART + ')')
    if m['profile'].get('lock') == 'unknown':
        out.append('profile lock holder kernel facts are unavailable; start and preservation stay refused')
    dc = m.get('download_cap')
    if isinstance(dc, dict) and not dc.get('ok'):
        dc_state = dc.get('state')
        if dc_state != 'unmigrated':
            if dc.get('activated') or s['profile'] == 'ce' or dc_state in (
                'wrong-mount', 'oversized', 'unsafe-backing', 'unsafe-path',
                'unsafe-state', 'interrupted-migration', 'pre-migration-process',
            ):
                out.append('download staging cap (' + str(dc_state) + '): ' + str(dc.get('detail')))
    for name, facts in m['units'].items():
        if facts.get('private_pids_loaded') == 'yes' and facts.get('process_view') == 'host':
            out.append(name + ' still runs in the host process view; private PID activation is pending')
    browser = m['units'].get(paths().BROWSER_UNIT, {})
    if browser.get('enabled') == 'enabled' and browser.get('active') != 'active':
        out.append(paths().BROWSER_UNIT + ' is enabled but ' + str(browser.get('active'))
                   + (' (last exit ' + str(browser.get('last_exit')) + ': '
                      + launch.REFUSALS.get(browser.get('last_exit'), 'failure') + ')' if browser.get('last_exit') else ''))
    if m['keystore']['state'] in ('locked', 'absent', 'unreachable') and browser.get('active') == 'active':
        out.append('the key store is ' + m['keystore']['state'] + ' while the browser runs')
    if m['keystore']['cookies'].get('v10') and not m['keystore']['cookies'].get('v11'):
        out.append('cookies use Chromium\'s fixed v10 key, not the key store')
    c = m.get('controller') or {}
    out.extend(line.removeprefix('⚠ ') for line in _controller_restart_lines(m, pending_only=True))
    if c.get('engine') == 'blocked':
        out.append('a JavaScript dialog blocks the browser engine: close it in the viewer ('
                   + ', '.join(str(p.get('url') or p.get('target_id')) for p in c.get('blocking_pages') or []) + ')')
    if c.get('key_store') == 'fallback' or c.get('key_store') == 'basic':
        out.append('Chromium reports the ' + c['key_store'] + ' key store, not the Secret Service')
    if s['profile'] == 'ce':
        for agent, state in (m.get('agents') or {}).items():
            if agent in ('claude-code', 'codex', 'agy') and state != 'registered':
                out.append('the ' + instances.current().mcp_name + ' MCP server is ' + state + ' for ' + agent + ' (' + paths().SETUP + ')')
    return out


def render_status(m) -> str:
    s, p, k = m['setup'], m['profile'], m['keystore']
    lines = [instances.prose('OM Browser') if instances.current().name == 'main' else instances.current().title, '',
             'Setup', '  Profile              ' + s['profile'] + ('  ' + p['path'] if s['profile'] == 'ce' else ''),
             ('  Group ' + paths().GROUP).ljust(23) + s['group'] + (' (members: ' + ', '.join(s['group_members']) + ')'
                                                       if s['group_members'] else ', no members'),
             '  Credential           ' + s['credential'], '  Launcher settings    ' + s['settings'], '', 'Units']
    for name, u in m['units'].items():
        lines.append('  ' + name.ljust(28) + ' ' + u['active'] + ('/' + u['sub'] if u['sub'] else '') + ', '
                     + u['enabled'] + (', restarts ' + str(u['restarts']) if u['restarts'] else ''))
    lines += ['', 'Browser',
              '  Profile name         ' + str(p['name']),
              '  Chromium             ' + str(p['installed_chromium']) + ' installed, profile last ran '
              + str(p['last_version']) + (' — DOWNGRADE, start refused' if p['downgrade'] else '')
              + (', running ' + str(p['running_chromium']) if p.get('running_chromium') else '')
              + (' — RESTART to run the installed one' if p.get('restart_needed') else ''),
              '  Display              ' + m['display']['display'] + ', RFB ' + m['display']['rfb'] + ', no TCP',
              '  Key store            ' + k['state'] + ' (' + k['detail'] + ')',
              '  Cookies              ' + (', '.join(a + ' ' + str(b) for a, b in sorted(k['cookies'].items())) or 'none yet'),
              '  Disk                 profile ' + _size(m['disk']['profile_bytes']) + ', downloads '
              + _size(m['disk']['downloads_bytes']) + ', free in /home ' + _size(m['disk']['home_free_bytes']),
              '  Memory               ' + _size(_int(m['slice'].get('MemoryCurrent'))) + ' of '
              + _size(_int(m['slice'].get('MemoryMax'))) + ' (' + paths().SLICE + ')']
    dc = m.get('download_cap')
    if isinstance(dc, dict):
        lines.append('  Download staging     ' + str(dc.get('state')) + ' — ' + str(dc.get('detail')))
    if p['seeded']:
        changed = [k2 + ' ' + v for k2, v in p['seeded'].items() if v != 'kept']
        lines.append('  Seeded settings      ' + ('all kept' if not changed else '; '.join(changed)))
    c, a = m.get('controller') or {}, m.get('agents') or {}
    lease = c.get('lease')
    activity = c.get('activity')
    activity_known = c['activity_observed'] if 'activity_observed' in c else c.get('source') == 'socket'
    control_requests = c.get('control_requests')
    lines += ['', 'Controller',
              '  Answer               ' + {'socket': 'live', 'file': 'last written ' + str(c.get('written_at'))}.get(
                  c.get('source'), 'none') + (' (' + c['unreachable'] + ')' if c.get('unreachable') else ''),
              '  Engine               ' + str(c.get('engine')) + (' — ' + c['engine_detail'] if c.get('engine_detail') else '')
              + (', Playwright MCP ' + str(c['playwright_mcp']) if c.get('playwright_mcp') else ''),
              '  Key store (OSCrypt)  ' + str(c.get('key_store') or (k['oscrypt_observed'] or {}).get('backend') or 'not observed'),
              '  Control              epoch ' + str(c.get('epoch')) + ', ' + str(c.get('mode'))
              + (', held by ' + str(lease['principal']) + ' ' + str(lease.get('label') or '') + ' since ' + str(lease['since'])
                 if lease else ', free'),
              '  Activity             ' + (
                  ' '.join(part for part in (
                      activity.get('who') or activity.get('session'),
                      f"({activity['kind']})" if activity.get('kind') else '',
                      '— ' + str(activity['what']) if activity.get('what') else '',
                      'since ' + _short_china_time(activity['since']) if activity.get('since') else '',
                  ) if part)
                  if isinstance(activity, dict) and activity
                  else ('none' if activity_known else 'unknown')
              ),
              '  Credential flow      ' + {True: 'active', False: 'none', None: 'unknown'}.get(c.get('credential_flow'), 'unknown')
              + (', owner takeover waiting' if c.get('takeover_waiting') else '')
              + (', owner resume in progress' if c.get('resuming') else ''),
              '  Waits and downloads  ' + str(c.get('auth_waits') or 0) + ' auth wait(s), ' + str(c.get('downloads_in_progress') or 0) + ' download(s) running',
              '  Control requests     ' + ('unknown' if control_requests is None else f'{control_requests} pending'),
              '  Agents (MCP)         Claude Code ' + str(a.get('claude-code')) + ', Codex ' + str(a.get('codex'))
              + ', Antigravity ' + str(a.get('agy')) + ', OM Hermes ' + str(a.get('hermes'))]
    lines += _controller_restart_lines(m)
    pres = m.get('preservation') or {}
    copy, last = pres.get('upgrade_rollback'), pres.get('last_backup')
    lines += ['', 'Preservation',
              '  Rollback copy        ' + (str(copy.get('from_version')) + ' → ' + str(copy.get('to_version')) + ', taken '
                                         + str(copy.get('created_at')) + ', ' + _size(copy.get('bytes'))
                                         + ' (local, not a backup)' if copy else 'none'),
              '  Last backup          ' + (pres['error'] if pres.get('error') else
                                         'run with sudo to see it' if last == 'not-inspectable' else
                                         instances.prose('none (sudo omctl host browser backup)') if not last else
                                         str(last.get('result')) + ' ' + str(last.get('at') or last.get('created_at')) + ', '
                                         + _size(last.get('bytes')) + ', ' + str(last.get('path')))]
    if pres.get('restore_rollbacks'):
        lines.append('  Before restores      ' + ', '.join(pres['restore_rollbacks']))
    lines += ['']
    lines += ['Attention:'] + ['  ' + a for a in m['attention']] if m['attention'] else ['✓ Nothing needs attention.']
    return '\n'.join(lines)


def _short_china_time(value) -> str:
    if not isinstance(value, str) or not value:
        return ''
    try:
        from datetime import datetime
        import time
        import om_telegram_relay
        return om_telegram_relay.format_china_time(datetime.fromisoformat(value).timestamp(), time.time())
    except (ValueError, OSError):
        return value


def _controller_restart_lines(m, *, pending_only=False):
    import om_release
    return om_release.browser_controller_lines({k: r for k, r in (m.get('controller_restarts') or {}).items()
                                              if not pending_only or r.get('state') == 'pending'})


def _int(text):
    return int(text) if isinstance(text, str) and text.isdigit() else None


def _size(n) -> str:
    if n is None:
        return 'unknown'
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if n < 1024 or unit == 'TiB':
            return (str(n) if unit == 'B' else '%.1f' % n) + ' ' + unit
        n /= 1024
    return str(n)


def doctor_rows(m=None) -> list:
    """The OM Browser checks: [{level, check, detail}]; levels PASS, WARN, FAIL, INFO, NOT_TESTED."""
    m = m or status_model()
    rows = []

    def add(level, check, detail):
        rows.append({'level': level, 'check': 'browser-' + check, 'detail': detail})
    s = m['setup']
    add('FAIL' if s['missing_programs'] else 'PASS', 'programs',
        'missing ' + ', '.join(s['missing_programs']) if s['missing_programs'] else 'Chromium, TigerVNC, openbox, '
        'dbus-daemon, gnome-keyring and busctl are installed')
    add('PASS' if s['profile'] == 'ce' else 'INFO' if s['profile'] in ('absent', 'empty') else 'FAIL', 'profile',
        {'ce': instances.prose('the j3w1 profile carries the OS marker'), 'absent': 'not set up yet (' + paths().SETUP + ')',
         'empty': 'an empty folder; setup seeds it', 'foreign': instances.prose('a profile without the OS marker: never touched')}
        [s['profile']])
    add('FAIL' if s['group_members'] else 'PASS' if s['group'] == 'present' else 'INFO', 'group',
        'members ' + ', '.join(s['group_members']) if s['group_members'] else
        paths().GROUP + ' exists with no members' if s['group'] == 'present' else 'not created yet')
    add({'present': 'PASS', 'absent': 'INFO'}.get(s['credential'], 'NOT_TESTED'), 'credential',
        {'present': 'the encrypted key store credential exists', 'absent': 'not created yet (' + paths().SETUP + ')'}
        .get(s['credential'], 'root-only; run with sudo'))
    add('FAIL' if s['settings'].startswith('invalid') else 'PASS', 'settings', s['settings'])
    icons = m.get('file_dialog_icons')
    if isinstance(icons, dict):
        st = icons.get('state')
        add('PASS' if st == 'ok' else 'NOT_TESTED' if st == 'not-inspectable' else 'WARN',
            'file-dialog-icons', str(icons.get('detail', '')))
    dc = m.get('download_cap')
    if isinstance(dc, dict):
        dc_state = dc.get('state')
        if dc_state == 'ok':
            add('PASS', 'download-cap', str(dc.get('detail')))
        elif dc_state == 'not-inspectable':
            add('NOT_TESTED', 'download-cap', str(dc.get('detail')))
        elif dc_state == 'unmigrated':
            add('INFO', 'download-cap', str(dc.get('detail')) if s['profile'] == 'ce'
                else 'not set up yet (' + paths().SETUP + ')')
        elif dc_state == 'missing' and not dc.get('activated') and s['profile'] in ('absent', 'empty'):
            add('INFO', 'download-cap', 'not set up yet (' + paths().SETUP + ')')
        else:
            add('FAIL', 'download-cap', str(dc_state) + ': ' + str(dc.get('detail')))
    for name, u in m['units'].items():
        level = 'PASS' if u['active'] == 'active' else 'FAIL' if u['active'] == 'failed' else 'INFO'
        add(level, 'unit-' + name.removesuffix('.service'), u['active'] + ', ' + u['enabled']
            + (', ' + str(u['restarts']) + ' restarts' if u['restarts'] else '')
            + (', last exit ' + str(u['last_exit']) + ' (' + launch.REFUSALS[u['last_exit']] + ')'
               if u['last_exit'] in launch.REFUSALS else ''))
    p = m['profile']
    add('FAIL' if p['downgrade'] else 'PASS' if p['installed_chromium'] else 'NOT_TESTED', 'version',
        'installed ' + str(p['installed_chromium']) + ', profile last ran ' + str(p['last_version']))
    if p.get('running_chromium'):
        # INFO, not WARN: restarting the browser is the owner's decision, like a pending reboot, never a host fault.
        add('INFO' if p.get('restart_needed') else 'PASS', 'running-version',
            'the browser runs ' + str(p['running_chromium'])
            + (', not the installed ' + str(p['installed_chromium']) + ' (' + paths().RESTART + ')' if p.get('restart_needed')
               else ', the installed version'))
    k = m['keystore']
    session = m['units'].get(paths().SESSION_UNIT, {})
    add(keystore_level(k['state'], session), 'keystore', k['state'] + ': ' + k['detail']
        + ('' if k['state'] in ('unlocked', 'not-inspectable') else
           ' (' + paths().SESSION_UNIT + ' is ' + str(session.get('active', 'unknown')) + ', '
           + str(session.get('enabled', 'unknown')) + ')'))
    cookies = k['cookies']
    add('WARN' if cookies.get('v10') and not cookies.get('v11') else 'PASS' if cookies.get('v11') else 'INFO',
        'cookie-encryption', ', '.join(a + ' ' + str(b) for a, b in sorted(cookies.items())) or 'no cookies yet')
    if p['seeded']:
        changed = {a: b for a, b in p['seeded'].items() if b != 'kept'}
        add('WARN' if changed else 'PASS', 'seeded-settings',
            'Chromium changed ' + ', '.join(a + ' (' + b + ')' for a, b in changed.items()) if changed else
            'every seeded setting kept')
    c = m.get('controller') or {}
    if c.get('source') == 'socket':
        add({'connected': 'PASS', 'blocked': 'WARN'}.get(c.get('engine'), 'WARN'), 'controller',
            'engine ' + str(c.get('engine')) + (': ' + c['engine_detail'] if c.get('engine_detail') else '')
            + ', epoch ' + str(c.get('epoch')) + ', ' + str(c.get('mode')))
    else:
        add('NOT_TESTED', 'controller', c.get('unreachable') or 'the controller did not answer')
    for name, report in (m.get('controller_restarts') or {}).items():
        add({'pending': 'INFO', 'current': 'PASS', 'not-running': 'INFO'}.get(report.get('state'), 'NOT_TESTED'),
            'controller-restart-' + name, report['title'] + ': ' + report['state'] + '; ' + report['detail']
            + ('; when quiet: ' + report['command'] if report['state'] in ('pending', 'unknown') else ''))
    # #335: a controller that lost its X bind cannot start a new X client (xclip, xdotool).
    if c.get('source') != 'socket':
        add('NOT_TESTED', 'display-link', 'the controller did not answer')
    elif c.get('display_reachable') is False:
        add('FAIL', 'display-link', 'the controller cannot open a new connection to ' + launch.paths().DISPLAY + ' ('
            + str(c.get('display_reason')) + '): desktop tools and the clipboard clearing fail. Restart only the '
            'controller: ' + paths().RESTART_CONTROLLER)
    elif c.get('display_reachable') is True:
        add('PASS', 'display-link', 'the controller reaches ' + launch.paths().DISPLAY)
    else:
        add('NOT_TESTED', 'display-link', 'the controller has not checked its display yet')
    clear = c.get('clipboard_clear') if c.get('source') == 'socket' else None
    if isinstance(clear, dict):
        if clear.get('state') == 'failed':
            add('WARN', 'clipboard-clear', 'the display\'s ' + str(clear.get('reason')) + ' could not be emptied after '
                + str(clear.get('attempts')) + ' attempts; agents continue. If it persists: ' + paths().RESTART_CONTROLLER)
        else:
            add('PASS' if clear.get('state') == 'ok' else 'INFO', 'clipboard-clear', 'last clearing ' + str(clear.get('state')))
    for name, state in (m.get('x_binds') or {}).items():
        check = 'x-bind-' + name.removesuffix('.service')
        if state == 'present':
            add('PASS', check, 'its private /tmp has the X11 folder its bind is mounted on')
        elif state == 'missing' and name == paths().CONTROLLER_UNIT:
            add('FAIL', check, 'the X11 folder bind in its private /tmp is gone, so no new X client reaches the '
                'display. Restart only the controller: ' + paths().RESTART_CONTROLLER)
        elif state == 'missing':
            add('WARN', check, 'the X11 folder bind in its private /tmp is gone: harmless while running; a restart at a '
                'QUIET moment remakes the bind; checkpoint any agent browser work first')
        elif state == 'not-inspectable':
            add('NOT_TESTED', check, 'root-only; run with sudo')
        else:
            add('INFO', check, 'not running')
    if c.get('key_store'):
        add({'secret-service': 'PASS', 'unknown': 'INFO'}.get(c['key_store'], 'FAIL'), 'oscrypt-observed',
            'Chromium reports the ' + c['key_store'] + ' key store')
    for agent, state in (m.get('agents') or {}).items():
        if agent in ('claude-code', 'codex', 'agy', 'hermes'):
            add('PASS' if state in ('registered', 'managed') else 'NOT_TESTED' if state == 'not-inspectable' else 'INFO',
                'mcp-' + agent, 'the ' + instances.current().mcp_name + ' MCP server is ' + state)
    pres = m.get('preservation') or {}
    copy = pres.get('upgrade_rollback')
    add('INFO', 'rollback-copy', (str(copy.get('from_version')) + ' -> ' + str(copy.get('to_version')) + ', '
                                  + _size(copy.get('bytes')) + ', local, not a backup') if copy else 'none')
    last = pres.get('last_backup')
    add('NOT_TESTED' if last == 'not-inspectable' else 'INFO', 'backup',
        'root-only; run with sudo' if last == 'not-inspectable' else
        pres['error'] if pres.get('error') else
        instances.prose('none yet (sudo omctl host browser backup)') if not last else
        str(last.get('result')) + ' ' + str(last.get('at') or last.get('created_at')))
    add('INFO', 'resources', 'slice ' + ', '.join(k2 + '=' + str(v) for k2, v in m['slice'].items()))
    return rows


def keystore_level(state: str, session: dict) -> str:
    """The doctor level of the key store. A key store that does not answer is a failure only while its unit runs:
    before setup, or while OM Browser is stopped on purpose, there is nothing to ask (INFO when the unit is not
    enabled, NOT_TESTED when it is). A locked key store is always a failure."""
    if state == 'unlocked':
        return 'PASS'
    if state == 'not-inspectable':
        return 'NOT_TESTED'
    if state in ('absent', 'unreachable') and session.get('active') != 'active':
        return 'NOT_TESTED' if session.get('enabled') == 'enabled' else 'INFO'
    return 'FAIL'


def version_model() -> dict:
    import om_kit
    return {'packages': package_versions(), 'ce': om_kit.installed_release().get('version'),
            'display': launch.paths().DISPLAY}


# ---------- lifecycle ----------

def setup_plan() -> dict:
    """What setup would do, from read-only facts."""
    docs = documents(visible_gib=visible_memory_gib())
    from om_manage import managed_diff
    members = group_members()
    return {'documents': {path: managed_diff(path, text) for path, text in docs.items()},
            'missing_programs': missing_programs(),
            'group': 'present' if members is not None else 'create', 'group_members': members or [],
            'credential': ('keep' if paths().CREDENTIAL_FILE.exists() else 'create') if os.geteuid() == 0 else 'not-inspectable',
            'settings': 'keep' if launch.paths().SETTINGS.exists() else 'create',
            'profile': profile_state(), 'enable': installable(), 'agents': agents_status(),
            'download_cap': (download_cap.plan_migration(mountpoint=launch.paths().DOWNLOADS, proc=launch.PROC)
                             if instances.current() == instances.MAIN else None)}


def render_setup_plan(p) -> str:
    profile = {'absent': instances.prose('create and seed (j3w1, developer mode, downloads, continue where you left off, Chromium '
                         'password saving off), then mark it OS\'s'),
               'empty': instances.prose('seed the empty folder and mark it OS\'s'), 'ce': 'keep (already set up; never re-seeded)',
               'foreign': instances.prose('REFUSE: the folder is not empty and has no OS marker; nothing is changed')}[p['profile']]
    changed = [path + ' (' + v + ')' for path, v in p['documents'].items() if v != 'unchanged']
    lines = [instances.prose('OM Browser SETUP PLAN') if instances.current().name == 'main' else instances.current().title + ' SETUP PLAN', '',
             '  Programs           ' + ('missing: ' + ', '.join(p['missing_programs']) + ' — install them first: sudo '
                                       'omctl host update apply --missing' if p['missing_programs'] else 'installed'),
             '  Unit files         ' + ('; '.join(changed) if changed else 'current'),
             ('  Group ' + paths().GROUP).ljust(21) + p['group'] + (' (members: ' + ', '.join(p['group_members']) + '; apply refuses '
                                                     'until they are removed)' if p['group_members'] else ' (no members)'),
             '  Folders            ' + ', '.join(str(d) for d in (launch.paths().DATA, launch.paths().STATE,
                 launch.paths().DOWNLOADS)),
             *(['  Download staging   ' + str(p['download_cap'].get('state')) + ' — '
                + str(p['download_cap'].get('detail'))] if isinstance(p.get('download_cap'), dict) else []),
             '  Credential         ' + p['credential'] + ' (' + str(paths().CREDENTIAL_FILE) + ', systemd-creds, host key)',
             '  Launcher settings  ' + p['settings'] + ' (' + str(launch.paths().SETTINGS) + ')',
             '  Profile            ' + profile,
             '  Enable             ' + ', '.join(p['enable']) + ' (not started: ' + paths().START + ')',
             '  Agents (MCP)       register ' + instances.current().mcp_name + ' with Claude Code ('
             + str(p['agents'].get('claude-code')) + '), Codex (' + str(p['agents'].get('codex'))
             + ') and Antigravity (' + str(p['agents'].get('agy')) + ')'
             + ('; OM Hermes gets it from its managed configuration' if instances.current().hermes_name else
                '; OM Hermes has no server for this instance')]
    return '\n'.join(lines)


def setup(do_apply) -> int:
    p = setup_plan()
    if not do_apply:
        echo(render_setup_plan(p) + '\n\nNo changes made. Add apply to set it up.')
        return 0
    if p['missing_programs']:
        raise Refused(instances.current().title + ' needs ' + ', '.join(p['missing_programs']) + '; install them first with sudo '
                      'omctl host update apply --missing. Nothing was changed.')
    if p['profile'] == 'foreign':
        raise Refused(str(launch.paths().PROFILE) + instances.prose(' is not empty and carries no OS marker. Setup never adopts, wipes or '
                      're-seeds a profile: move it aside, then run setup again. Nothing was changed.'))
    members = group_members()
    if members:
        raise Refused('The ' + paths().GROUP + ' group has members (' + ', '.join(members) + instances.prose('); only the OM Browser units may '
                      'carry it. Remove them (gpasswd -d NAME ') + paths().GROUP + '), then run setup again. Nothing was changed.')
    dc_plan = p.get('download_cap') if instances.current() == instances.MAIN else None
    if isinstance(dc_plan, dict) and dc_plan.get('state') in ('refused', 'deferred'):
        raise Refused('Download staging mount cannot proceed (' + str(dc_plan.get('reason') or dc_plan['state'])
                      + '): ' + str(dc_plan.get('detail')) + ' Nothing was changed.')
    echo(render_setup_plan(p))
    from om_manage import managed_write
    for path, text in documents(visible_gib=visible_memory_gib()).items():
        managed_write(path, text)
    run(['systemctl', 'daemon-reload'])
    for path in sorted(documents()):
        if path.startswith(str(SYSUSERS_DIR) + '/'):
            run(['systemd-sysusers', path])
    for path in sorted(documents()):
        if path.startswith(str(TMPFILES_DIR) + '/'):
            run(['systemd-tmpfiles', '--create', path])
    if any(path.startswith(str(UDEV_RULES_DIR) + '/') for path in documents()):
        run(['udevadm', 'control', '--reload-rules'], check=False)
    # Members that appeared since the check above: the units are written by now, so this is an error, not a refusal.
    members = group_members()
    if members:
        raise ValueError('The ' + paths().GROUP + ' group has members (' + ', '.join(members) + instances.prose(') after systemd-sysusers ran; '
                         'only the OM Browser units may carry it. The unit files were written, nothing was enabled. '
                         'Remove them (gpasswd -d NAME ') + paths().GROUP + '), then run setup again.')
    wrote_settings = write_settings()
    created = create_credential()
    make_owner_folders()
    if instances.current() == instances.MAIN:
        migrated = download_cap.ensure_migrated(
            activate=bool(isinstance(dc_plan, dict) and (
                dc_plan.get('state') == 'migrate'
                or (p['profile'] == 'ce' and dc_plan.get('state') in ('fresh', 'mount-existing', 'complete-activation'))
            )),
            mountpoint=launch.paths().DOWNLOADS,
            proc=launch.PROC,
        )
        if migrated.get('state') not in ('current', 'prepared', 'mounted', 'migrated', 'activated'):
            raise ValueError('Download staging mount failed (' + str(migrated.get('reason') or migrated.get('state'))
                             + '): ' + str(migrated.get('detail')) + '. The unit files were written, nothing was enabled.')
        discard_guard = download_cap.disable_mounted_loop_discard(
            mountpoint=launch.paths().DOWNLOADS,
            proc=launch.PROC,
        )
        if discard_guard.get('state') == 'failed':
            raise ValueError('Download staging loop discard guard failed: ' + str(discard_guard.get('detail')))
    seeded = seed_profile() if profile_state() in ('absent', 'empty') else []
    run(['systemctl', 'enable', *installable()])
    echo('✓ ' + instances.current().title + ' set up: credential ' + ('created' if created else 'kept') + ', settings '
         + ('written' if wrote_settings else 'kept') + ', profile ' + ('seeded' if seeded else 'kept') + ', units enabled.')
    # The agents' own CLIs register the MCP server; a missing CLI or a failure is reported, never fatal.
    import om_browser_agents
    rows = register_agents()
    echo('MCP server ' + instances.current().mcp_name + ':\n' + om_browser_agents.render(rows))
    echo('Start it: ' + paths().START)
    return 0


def register_agents() -> list:
    import om_browser_agents
    return om_browser_agents.register(instance=instances.current())


def start(do_apply) -> int:
    names = unit_names()
    if not do_apply:
        echo('Would: start ' + ', '.join(names) + instances.prose(' (the browser refuses a missing, foreign, in-use or downgraded '
             'profile and a locked key store; omctl host browser status says why).'))
        return 0
    if profile_state() != 'ce':
        raise Refused(instances.current().title + ' is not set up: ' + paths().SETUP)
    run(['systemctl', 'start', *names], timeout=180)
    return _report_active(names)


def stop(do_apply) -> int:
    if not do_apply:
        echo('Would: stop ' + paths().BROWSER_UNIT + ': Chromium closes over its pipe and saves the session; it is not '
             'restarted until you start it (or the machine boots). The display and key store keep running.')
        return 0
    run(['systemctl', 'stop', paths().BROWSER_UNIT], timeout=90)
    echo('✓ ' + instances.current().title + ' stopped. Start it again with ' + paths().START + '.')
    return 0


def restart(do_apply, controller=False) -> int:
    if controller:
        return restart_controller(do_apply)
    if not do_apply:
        echo('Would: restart ' + paths().BROWSER_UNIT + ': Chromium closes over its pipe, saving the session, and starts '
             'again on the same profile (preflight first).')
        return 0
    try:
        launch._require_manager_process_view()
        checked = run(launch.profile_check_argv(pre_stop=True), check=False, timeout=180,
                      env={'PATH': '/usr/bin', 'LANG': 'C.UTF-8'}, stdin=subprocess.DEVNULL,
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if checked.returncode:
            message = re.sub(r'(?m)^<\d+>', '', checked.stdout.strip()).removesuffix('; retried')
            echo(message + '; the browser was not stopped.')
            return 1
    except (launch.Refusal, OSError, subprocess.TimeoutExpired) as error:
        echo('profile-unknown: restart pre-stop check unavailable (' + str(error) + '); the browser was not stopped.')
        return 1
    if instances.current() == instances.MAIN:
        dc = download_cap.check_startup_mount(mountpoint=getattr(launch.paths(), 'DOWNLOADS', instances.MAIN.downloads),
                                              proc=launch.PROC)
        if not dc['ok']:
            echo('download-mount: ' + dc['detail'] + '; the browser was not stopped.')
            return 1
    run(['systemctl', 'restart', paths().BROWSER_UNIT], timeout=180)
    return _report_active([paths().BROWSER_UNIT])


def restart_controller(do_apply) -> int:
    """The supported recovery for a controller that lost its X bind (#335), or any controller fault: only the
    controller unit restarts; root keeps its activated sockets, and Chromium, its pages and the display run on."""
    instance = instances.current()
    unit = paths().CONTROLLER_UNIT
    if not do_apply:
        echo('Would: restart ' + unit + ' only. Its sockets stay open; Chromium, its pages and the display keep '
             'running. While it restarts (a few seconds): agents\' sessions and the viewer reconnect, a lease or a '
             'control request in progress ends, and control returns to agents. The control epoch advances, '
             'so agents look again before input. At its start the clipboard '
             'is emptied and its X bind is made again.')
        return 0
    if instance == instances.MAIN:
        dc = download_cap.check_startup_mount(mountpoint=getattr(launch.paths(), 'DOWNLOADS', instances.MAIN.downloads),
                                              proc=launch.PROC)
        if not dc['ok']:
            echo('download-mount: ' + dc['detail'] + '; the controller was not stopped.')
            return 1
    run(['systemctl', 'restart', unit], timeout=180)
    return _report_active([unit])


def _report_active(names) -> int:
    facts = unit_facts(names)
    bad = {n: f for n, f in facts.items() if f['active'] != 'active'}
    for name, f in facts.items():
        echo(('✓ ' if name not in bad else '✕ ') + name + ' ' + f['active']
             + (' (exit ' + str(f['last_exit']) + ': ' + launch.REFUSALS[f['last_exit']] + ')'
                if f['last_exit'] in launch.REFUSALS else ''))
    if bad:
        echo('See why: journalctl -u ' + ' -u '.join(bad) + ' -n 50')
    return 1 if bad else 0


# ---------- entry ----------

def parser():
    ap = argparse.ArgumentParser(prog='omctl host browser', description=__doc__.splitlines()[0])
    ap.add_argument('action', choices=ACTIONS)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--controller', action='store_true')
    return ap


def host_required(root: bool):
    """require_host, its refusals raised as refusals: `omctl host browser` exits 3 for them, as its help says."""
    try:
        require_host(DEV_HOST, root=root)
    except Refused:
        raise
    except ValueError as e:
        raise Refused(str(e)) from None


def _main(argv=None) -> int:
    from om_core import take_apply
    argv = list(sys.argv[1:] if argv is None else argv)
    action = next((w for w in argv if not w.startswith('-')), None)
    if action in ('backup', 'restore'):
        import om_browser_preserve
        return om_browser_preserve.main(argv + instances.current().argv.split())
    if action == 'viewer':
        import om_browser_viewer
        rest = list(argv)
        rest.remove('viewer')
        words = [w for w in rest if not w.startswith('-') and w != 'apply']
        if take_apply(rest)[1]:
            verb = words[0] if words else 'status'
            if verb not in om_browser_viewer.MUTATING:
                raise Refused('viewer ' + verb + ' changes nothing; it takes no apply.')
            host_required(root=True)
        return om_browser_viewer.main(rest if words else ['status'] + rest)
    argv, do_apply = take_apply(argv)
    a = parser().parse_args(argv)
    if a.json and a.action not in ('status', 'doctor', 'version'):
        raise ValueError('--json is for status, doctor and version.')
    if a.controller and a.action != 'restart':
        raise ValueError('--controller is for restart.')
    if do_apply and a.action not in MUTATING:
        raise Refused(a.action + ' changes nothing; it takes no apply.')
    if a.action == 'status':
        m = status_model()
        print(json.dumps(m, indent=2) if a.json else render_status(m))
        return 1 if m['attention'] else 0
    if a.action == 'doctor':
        rows = doctor_rows()
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(r['level'].ljust(10) + r['check'].ljust(32) + r['detail'])
        return 1 if any(r['level'] == 'FAIL' for r in rows) else 0
    if a.action == 'version':
        v = version_model()
        if a.json:
            print(json.dumps(v, indent=2))
        else:
            for name, version in v['packages'].items():
                print(name.ljust(16) + str(version or 'not installed'))
            print('omctl'.ljust(16) + str(v['ce'] or 'unknown'))
        return 0
    host_required(root=do_apply)
    if a.action == 'restart':
        return restart(do_apply, controller=a.controller)
    return {'setup': setup, 'start': start, 'stop': stop}[a.action](do_apply)


def main(argv=None) -> int:
    try:
        instance, rest = instances.from_argv(list(sys.argv[1:] if argv is None else argv))
    except instances.UnknownInstance as error:
        raise Refused(str(error)) from None
    with instances.selected(instance):
        return _main(rest)
