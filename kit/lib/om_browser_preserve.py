"""`omctl host browser backup|restore`: an encrypted backup of OM Browser, and its restore.

The profile lives on /home and survives restarts and updates; it is not a backup. `backup` makes one,
encrypted to the owner's recovery recipient, and publishes it off this machine or writes it to a file:

    sudo omctl host browser backup [DEST]           the plan: what is captured, its size, the browser stop
    sudo omctl host browser backup [DEST] apply     stop the browser gracefully, stream, start it again

Without DEST, the backup goes to the om-browser branch of the configured private state repository.
With DEST, it goes to a single file.

The browser unit is stopped (Chromium closes over its pipe and saves the session) so the copy is
consistent, and started again afterwards, after a failure too. The profile and the session's XDG
folders (keyrings, NSS database, Chromium's configuration) go into one tar stream with manifest.json
and the key store's unlock secret, which root decrypts from the host-key credential into memory: that
credential cannot be opened on a rebuilt machine, so a backup without the secret would restore cookies
and saved passwords nobody can read. tar | zstd | age, to age_recipient in /etc/om/hermes.json,
goes straight into a .part file, which is fsynced and renamed: nothing unencrypted touches the disk.

The recovery identity never comes to this machine. Restore is the OM Hermes arrangement
(docs/agents/HERMES.md): a one-use transport key here, decryption and re-encryption on your workstation.

    sudo omctl host browser restore [--payload NAME]                         the published backups; the steps
    sudo omctl host browser restore --import-prepare                         a transport key; its recipient
    sudo omctl host browser restore --import FILE --target scratch [apply]   decrypt and verify, root-only
    # --target live is switched off until #398 is fixed.

A live restore needs OM Browser and every activating socket and viewer unit stopped (STOP_ALL), and
checks that again right before it swaps anything. It moves the current profile and session aside to a dated
rollback folder (never deleted), places the restored ones as the owner's, keeps the previous credential beside
the one it makes from the restored secret, and leaves starting to the owner. Nothing is ever wiped, and a
refusal changes nothing.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import html
import io
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid

import om_browser as browser
import om_browser_instances as instances
import om_browser_launch as launch
from om_browser_ui import settings as ui_settings
from om_core import (DEV_HOST, OWNER, WORKSTATIONS, capture, preserve_om_version, preserve_destroy_transport,
                     preserve_headroom, preserve_headroom_text, preserve_open_import,
                     preserve_read_transport, preserve_room_line, preserve_root_dir, preserve_state_settings,
                     preserve_tool_env, require_host, run, uidgid)
from omctl import model
from omctl.style import echo

#: Root-only: the transport key, scratch imports and the record of backups and restores.
STATE = instances.MAIN.backup_state
KIND = 'ce-browser-backup'
MANIFEST = 'manifest.json'
#: The unlock secret's place in the archive: a member of the encrypted stream, never a file anywhere.
SECRET = 'keyring.secret'
TOPS = ('profile', 'session')
KEYRING = ('session', 'data', 'keyrings', 'login.keyring')
SECRET_LIMIT = 4096
MANIFEST_LIMIT = 1024 ** 2
#: What a restore leaves free on the disk beyond what it unpacks.
MARGIN = 512 * 1024 ** 2
#: How long a transport key may wait for its export; an older one is destroyed, never used.
TRANSPORT_TTL = 24 * 3600
CONFIRM = 'RESTORE-BROWSER'
#: Folders anyone may write: never a backup's place.
SCRATCH_ZONES = ('/tmp', '/var/tmp', '/dev/shm')
#: Tests and scratch runs set this (never the command line or the environment) to write DEST in a
#: temporary or worker-writable folder; the browser's own folders and root's state stay refused.
ALLOW_SCRATCH = False
#: Under the owner's home, what confined coding workers can write by this host's convention, whatever the registry says.
# Keep Orca's old writable runtime state unsuitable for backups, including while
# confined descendants remain alive before activation. Retirement grants no new
# backup destination and does not remove any retained tool state.
WORKER_ZONES = ('dev', 'worktrees', '.cache', 'evidence', 'archive',
                '.orca', '.local/share/pki', '.local/state/om/orca-bin')
RUNNING = ('active', 'activating', 'reloading', 'deactivating')
#: What must not run while a live restore swaps the profile, the session and the credential: the units that write
#: them, the controller, its three sockets, and the viewer terminator/renewal units that can reach them.
HELD = (browser.BROWSER_UNIT, browser.SESSION_UNIT, browser.DISPLAY_UNIT, 'om-browser-controller.service',
        'om-browser-controller.socket', 'om-browser-ui.socket', 'om-browser-ui-tls.socket',
        'om-browser-tls.socket', 'om-browser-tls.service', 'om-browser-tls-renew.service', 'om-browser-tls-renew.timer')
STOP_ALL = ('sudo systemctl stop om-browser.slice om-browser-controller.socket om-browser-ui.socket '
            'om-browser-ui-tls.socket om-browser-tls.socket om-browser-tls.service '
            'om-browser-tls-renew.service om-browser-tls-renew.timer')
START = 'sudo omctl host browser start apply'
PREPARE = 'sudo omctl host browser restore --import-prepare'
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
NO_RECIPIENT = ('No recovery recipient is configured: put the public age1... line of your recovery identity into '
                'age_recipient in /etc/om/hermes.json (sudo vim /etc/om/hermes.json; the same recipient '
                'OM Hermes preservation uses). Make a classic X25519 recovery identity on '
                + (' or '.join(WORKSTATIONS) or 'your workstation') + ' and keep it off ' + DEV_HOST
                + ' (docs/agents/HERMES.md, setup step 6). '
                'Nothing was backed up.')


def restart_steps():
    """Restore leaves all viewer units stopped too; ordinary Browser start never starts them."""
    try:
        named = ui_settings.names(ui_settings.read())
    except ui_settings.Invalid:
        named = []
    return paths().START + (instances.prose(', then sudo omctl host browser viewer enable apply')
                            if named else '')


class Refused(model.Refused):
    """Refused, nothing changed: `omctl host browser` exits 3, as its help says."""


class Unverified(ValueError):
    """The backup is published but was not read back: an error (exit 2), never a refusal."""


# ---------- small seams: programs, units, the credential ----------

def program(name: str) -> str:
    return shutil.which(name) or '/usr/bin/' + name


tool_env = preserve_tool_env


def systemctl(*args, timeout=120):
    return run(['systemctl', *args], timeout=timeout, stdin=subprocess.DEVNULL)


def unit_running(name: str) -> bool:
    rc, out = capture(['systemctl', 'is-active', name], stdin=subprocess.DEVNULL)
    state = out.strip()
    if state not in (*RUNNING, 'inactive', 'failed'):
        raise Refused(f'Cannot determine the state of {name} (systemctl exit {rc}).')
    return state in RUNNING


def checked_secret(data: bytes) -> bytes:
    if not data or len(data) > SECRET_LIMIT or b'\0' in data:
        raise Refused('The key store secret is empty or not a password; nothing was changed.')
    return data


def read_secret() -> bytes:
    """The key store's unlock secret, decrypted by root from the host-key credential into memory: never
    a file, a command line, the environment or a log."""
    path = browser.paths().CREDENTIAL_FILE
    if not path.is_file():
        raise Refused(str(path) + instances.prose(' is missing: a backup without the key store secret restores cookies and saved '
                      'passwords nobody can read. Run sudo omctl host browser setup apply. Nothing was backed up.'))
    p = subprocess.run(['systemd-creds', 'decrypt', '--name=' + launch.CREDENTIAL, str(path), '-'],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if p.returncode:
        line = (p.stderr.decode(errors='replace').strip().splitlines() or ['no message'])[0][:200]
        raise Refused('systemd-creds could not decrypt ' + str(path) + ' (' + line + '); nothing was backed up.')
    return checked_secret(p.stdout)


def encrypt_credential(secret: bytes, dest: pathlib.Path):
    """A new credential file: the secret on stdin, encrypted with this machine's host key under the name
    the session unit loads (LoadCredentialEncrypted=keyring:...)."""
    p = subprocess.run(['systemd-creds', 'encrypt', '--with-key=host', '--name=' + launch.CREDENTIAL, '-', str(dest)],
                       input=secret, capture_output=True, timeout=60)
    if p.returncode:
        with contextlib.suppress(FileNotFoundError):
            dest.unlink()
        line = (p.stderr.decode(errors='replace').strip().splitlines() or ['no message'])[0][:200]
        raise Refused('systemd-creds could not encrypt the restored key store secret (' + line + ').')
    os.chmod(dest, 0o600)


def installed_chromium():
    try:
        return launch.chromium_version()
    except launch.Refusal:
        return None


om_version = preserve_om_version


def owner_recipient(settings) -> str:
    """The owner's recovery recipient: age_recipient in /etc/om/hermes.json (root-only)."""
    import om_hermes_paths as hp
    recipient = settings.get('age_recipient') or ''
    if not hp.AGE_RECIPIENT.fullmatch(recipient):
        raise Refused(NO_RECIPIENT)
    return recipient


# ---------- root-only state ----------

def transport_dir() -> pathlib.Path:
    return paths().STATE / 'import'


def scratch_root() -> pathlib.Path:
    return paths().STATE / 'scratch'


def records() -> pathlib.Path:
    return paths().STATE / 'preservation.jsonl'


def root_dir(path: pathlib.Path) -> pathlib.Path:
    """A folder that is root's alone (0700), created when missing; a link or anyone else's is refused."""
    return preserve_root_dir(path, refused_cls=Refused)


def record(row: dict):
    root_dir(paths().STATE)
    row = dict(row, at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    fd = os.open(records(), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'a') as f:
        f.write(json.dumps(row, sort_keys=True) + '\n')


def _records_newest_first(kind: str):
    try:
        lines = records().read_bytes().splitlines()
    except OSError:
        return
    for line in reversed(lines):
        with contextlib.suppress(ValueError):
            row = json.loads(line)
            if isinstance(row, dict) and row.get('kind') == kind:
                yield row


def last_record(kind: str) -> dict | None:
    return next(_records_newest_first(kind), None)


def last_backup_bytes() -> int | None:
    for row in _records_newest_first('backup'):
        size = row.get('bytes')
        if row.get('result') == 'published' and type(size) is int and size > 0:
            return size
    return None


# ---------- what is captured ----------

def inside(path, zone) -> bool:
    path, zone = pathlib.Path(os.path.realpath(path)), pathlib.Path(os.path.realpath(zone))
    return path == zone or zone in path.parents


def worker_writable(path) -> bool:
    """True when an confined coding worker can write `path`: the projects' checkouts and worktrees, task
    scratch, evidence, archive and caches. Any task could replace or remove a backup there."""
    import om_core
    import om_policy
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        if om_policy.confined_can_write(path, om_core.config(), launch.HOME):
            return True
    return any(inside(path, launch.HOME / rel) for rel in WORKER_ZONES)


def open_dest_parent(parent: pathlib.Path) -> tuple:
    """(fd, stat) of DEST's folder, opened by root without following a link anywhere on the way: it
    must be root's or the owner's and writable by nobody else, so nothing another account controls can
    redirect or replace what root writes there."""
    try:
        fd = browser._open_dir(parent)
    except FileNotFoundError:
        raise Refused(str(parent) + ' does not exist; create the folder first (a backup never creates one).') from None
    except OSError as e:
        raise Refused(str(parent) + ' cannot be opened without following a link (' + (e.strerror or type(e).__name__)
                      + '): name the real folder, not a link to it. Nothing was backed up.') from None
    st = os.fstat(fd)
    owner = uidgid()[0]
    if st.st_uid not in (0, owner) or st.st_mode & 0o022:
        os.close(fd)
        raise Refused(str(parent) + ' must be root\'s or ' + launch.OWNER + '\'s and writable by nobody else (it is uid '
                      + str(st.st_uid) + ', mode ' + oct(stat.S_IMODE(st.st_mode)) + '). Nothing was backed up.')
    return fd, st


def checked_dest(dest) -> dict:
    """DEST, the file the owner chose: a new file in an existing folder that is root's or the owner's,
    reached without a link, outside the browser's own folders, and outside temporary and
    worker-writable folders (unless ALLOW_SCRATCH, for tests)."""
    text = str(dest)
    path = pathlib.Path(os.path.abspath(text))
    if not text or text.endswith('/') or path.name in ('', '.', '..'):
        raise Refused('DEST is the backup file to write, for example /mnt/backup/om-browser-2026-10-14.tar.zst.age.')
    parent = path.parent
    fd, st = open_dest_parent(parent)
    os.close(fd)
    target = parent / path.name
    zones = ((launch.paths().DATA, 'the browser\'s own folder, the very thing a backup protects'),
                      (launch.paths().DOWNLOADS, 'where websites save files'), (launch.paths().STATE, 'the controller\'s state'),
                      (paths().STATE, instances.prose('root\'s OM Browser state')), ('/run', 'memory, gone at the next boot'),
                      ('/proc', 'not storage'), ('/sys', 'not storage'))
    zones += tuple((folder, 'reserved state of ' + instance.title) for instance in instances.INSTANCES.values()
                   for folder in (instance.data, instance.state, instance.downloads, instance.backup_state)
                   if folder is not None)
    for zone, why in zones:
        if inside(target, zone):
            raise Refused(str(target) + ' is inside ' + str(zone) + ', ' + why + '. Choose another folder; nothing was '
                          'backed up.')
    if not ALLOW_SCRATCH:
        if any(inside(target, zone) for zone in SCRATCH_ZONES):
            raise Refused(str(target) + ' is in a temporary folder that the next boot may clear. Choose a folder of yours '
                          'or root\'s; nothing was backed up.')
        if worker_writable(target):
            raise Refused(str(target) + ' is in a folder coding workers can write (projects, worktrees, task scratch, '
                          'evidence, archive, caches): any task could replace or remove it. Choose another folder; '
                          'nothing was backed up.')
    if os.path.lexists(target):
        raise Refused(str(target) + ' exists: a backup never replaces a file. Choose a new name.')
    if os.path.lexists(str(target) + '.part'):
        raise Refused(str(target) + '.part exists: an earlier backup was interrupted there. It is incomplete and cannot '
                      'be restored; remove it, then run this again.')
    owner = uidgid()
    return {'path': target, 'parent': parent, 'dev': st.st_dev, 'ino': st.st_ino,
            'owner': (owner[0], owner[1]) if st.st_uid == owner[0] else (0, 0)}


def open_root(path: pathlib.Path) -> int:
    """A state folder opened by root without following a link on the way, and the owner's."""
    try:
        fd = browser._open_dir(path)
    except OSError as e:
        raise Refused(str(path) + ' cannot be opened (' + (e.strerror or type(e).__name__) + '; a link is never '
                      'followed). Nothing was changed.') from None
    if os.fstat(fd).st_uid != uidgid()[0]:
        os.close(fd)
        raise Refused(str(path) + ' is not ' + launch.OWNER + '\'s; nothing was changed.')
    return fd


def open_roots() -> list:
    """[(top, fd)] of the profile and the session, in archive order."""
    out = []
    try:
        for top, folder in launch.state_roots():
            out.append((top, open_root(folder)))
    except BaseException:
        close_roots(out)
        raise
    return out


def close_roots(roots):
    for _, fd in roots:
        os.close(fd)


def survey(roots) -> dict:
    """What a backup of these folders holds, by statting alone: files, folders and bytes per top, and
    files and bytes per exclusion rule. Everything it keeps must be the owner's."""
    owner = uidgid()[0]
    out = {'roots': {}, 'excluded': {rule: {'files': 0, 'bytes': 0} for rule in launch.EXCLUSIONS}}
    for top, fd in roots:
        count = {'files': 0, 'folders': 0, 'bytes': 0}
        for parts, kind, st, _, rule in launch.walk_state(top, fd):
            if rule is not None:
                if kind != 'dir':
                    out['excluded'][rule]['files'] += 1
                    out['excluded'][rule]['bytes'] += st.st_size if kind == 'file' else 0
                continue
            if st.st_uid != owner:
                raise Refused(top + '/' + '/'.join(parts) + ' is not ' + launch.OWNER + '\'s; give it back (sudo chown '
                              + launch.OWNER + ': PATH), then back up. Nothing was backed up.')
            if kind == 'dir':
                count['folders'] += 1
            else:
                count['files'] += 1
                count['bytes'] += st.st_size
        out['roots'][top] = count
    out['files'] = sum(c['files'] for c in out['roots'].values())
    out['bytes'] = sum(c['bytes'] for c in out['roots'].values())
    return out


def profile_name(profile=None):
    return browser._dig(browser.local_state(profile), ('profile', 'info_cache', 'Default', 'name'))


def keyrings(session=None) -> list:
    folder = pathlib.Path(session or launch.paths().SESSION) / 'data' / 'keyrings'
    with contextlib.suppress(OSError):
        return sorted(p.name for p in folder.iterdir() if p.name.endswith('.keyring') and p.is_file()
                      and not p.is_symlink())
    return []


def manifest_of(facts: dict) -> dict:
    last = launch.last_version(launch.paths().PROFILE)
    return {'schema': 1, 'kind': KIND, 'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'host': socket.gethostname(), 'ce_version': om_version(),
            'chromium_last_version': launch.version_text(last) if last else None,
            'profile_name': profile_name(), 'keyrings': keyrings(), 'keyring_secret': True,
            'roots': facts['roots'], 'files': facts['files'], 'bytes': facts['bytes'],
            'excluded': {rule: dict(facts['excluded'][rule], rule=text) for rule, text in launch.EXCLUSIONS.items()}}


def manifest_problem(m) -> str | None:
    """Why a manifest is not one this release reads, or None."""
    if not isinstance(m, dict) or m.get('kind') != KIND:
        return instances.prose('not an OM Browser backup manifest')
    if m.get('schema') != 1:
        return 'schema ' + str(m.get('schema')) + ' (this release reads 1; update OS)'
    if m.get('instance', 'main') != instances.current().name:
        return 'a backup of another OM Browser instance'
    roots = m.get('roots')
    if not isinstance(roots, dict) or sorted(roots) != sorted(TOPS) or not all(
            isinstance(c, dict) and all(type(c.get(k)) is int and c[k] >= 0 for k in ('files', 'folders', 'bytes'))
            for c in roots.values()):
        return 'roots are not the profile and session counts'
    if m.get('keyring_secret') is not True or not isinstance(m.get('created_at'), str):
        return 'no key store secret or creation time recorded'
    if any(type(m.get(k)) is not int for k in ('files', 'bytes')):
        return 'no file count or size'
    last = m.get('chromium_last_version')
    if last is not None and not launch.VERSION.fullmatch(str(last)):
        return 'an unreadable Chromium version'
    return None


# ---------- backup ----------

def precheck():
    """What every backup needs before anything else; each refusal changes nothing."""
    if browser.profile_state() != 'ce':
        raise Refused(instances.prose('There is no OM Browser profile to back up (it is ') + browser.profile_state() + instances.prose('): '
                      'sudo omctl host browser setup apply. Nothing was backed up.'))
    ring = launch.paths().SESSION.joinpath(*KEYRING[1:])
    if not ring.is_file():
        raise Refused(str(ring) + ' is missing: the key store never ran, so there is no keyring to back up. Start the '
                      'browser once (' + paths().START + '), then back up. Nothing was backed up.')
    if not browser.paths().CREDENTIAL_FILE.is_file():
        raise Refused(str(browser.paths().CREDENTIAL_FILE) + ' is missing: a backup without the key store secret restores '
                      'cookies and saved passwords nobody can read. Nothing was backed up.')


def current_facts() -> dict:
    roots = open_roots()
    try:
        return survey(roots)
    finally:
        close_roots(roots)


def backup_main(dest, do_apply) -> int:
    """`backup [DEST]`: to the state repository's om-browser branch, or to the file DEST."""
    settings = state_settings()
    precheck()
    recipient = owner_recipient(settings)
    if dest is None:
        return publish_main(settings, recipient, do_apply)
    target = checked_dest(dest)
    facts, running = current_facts(), unit_running(browser.paths().BROWSER_UNIT)
    echo(render_backup_plan(target, recipient, facts, running))
    if not do_apply:
        echo(instances.prose('\nNo changes made. Back up with: sudo omctl host browser backup ') + str(target['path']) + ' apply')
        return 0
    return backup_file(target, recipient, running)


def capture_lines(facts, recipient, running) -> list:
    left = [rule + ' ' + str(c['files']) for rule, c in facts['excluded'].items() if c['files']]
    return [f'  Captures           the {OWNER} profile (' + str(launch.paths().PROFILE) + '), the session\'s keyrings, NSS database '
            'and configuration (' + str(launch.paths().SESSION) + '/data, /config), and the key store\'s unlock secret, '
            'decrypted by root from ' + str(browser.paths().CREDENTIAL_FILE) + ' into the encrypted stream only',
            '  Leaves out         ' + (', '.join(left) if left else 'nothing found to leave out') + ' (caches, locks, '
            'crash dumps, temporary files and links; listed in manifest.json); downloads are not part of it',
            '  Size               ' + launch.mib(facts['bytes']) + ' in ' + str(facts['files']) + ' files before '
            'compression',
            '  Encrypted to       ' + recipient + ' (age_recipient in /etc/om/hermes.json): only your recovery '
            'identity opens it',
            '  Browser            ' + ('running: stopped gracefully for the copy (Chromium saves the session) and '
                                       'started again afterwards, also after a failure' if running else
                                       'stopped: it stays stopped'),
            '  Key store          keeps running: gnome-keyring writes its file whole, and only Chromium adds to it']


def render_backup_plan(target, recipient, facts, running) -> str:
    try:
        free = shutil.disk_usage(target['parent']).free
    except OSError:
        free = None
    lines = [instances.prose('OM Browser BACKUP PLAN (to a file)'), ''] + capture_lines(facts, recipient, running) + [
        '  Writes             ' + str(target['path']) + ' (through ' + target['path'].name + '.part, 0600, '
        + (launch.OWNER if target['owner'][0] else 'root') + '\'s); tar | zstd | age, nothing unencrypted on disk'
        + ('' if free is None else '; ' + launch.mib(free) + ' free there')]
    if target['dev'] == os.stat(launch.paths().DATA).st_dev:
        lines.append('  ! ' + str(target['path']) + ' is on the same disk as the profile: it protects against deletion '
                     'and a bad update, not a lost disk. Copy it off this machine.')
    if free is not None and free < facts['bytes']:
        lines.append('  ! Less space is free there than the uncompressed size; compression usually closes the gap.')
    return '\n'.join(lines)


def capture_into(dir_fd: int, name: str, owner, recipient: str, running: bool) -> dict:
    """The consistent capture, streamed encrypted into `name` in the open folder through name.part: the
    browser is stopped for it when it runs and started again, also after a failure. Returns the manifest
    and the encrypted file's SHA-256 and size. A failure leaves neither file."""
    secret = read_secret()
    part = name + '.part'
    created = False
    try:
        stopped = False
        try:
            if running:
                echo('Stopping the browser gracefully: Chromium closes over its pipe and saves the session...')
                # Marked first: a stop that fails half-way is still followed by a start (a no-op if it runs).
                stopped = True
                systemctl('stop', browser.paths().BROWSER_UNIT, timeout=90)
            lock = launch.lock_state(launch.paths().PROFILE)
            if lock['state'] not in ('free', 'stale'):
                raise Refused('Another Chromium holds the profile (SingletonLock: ' + lock['state'] + '); stop it, then '
                              'back up. Nothing was backed up.')
            roots = open_roots()
            try:
                manifest = manifest_of(survey(roots))
                fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                             dir_fd=dir_fd)
                created = True
                try:
                    os.fchown(fd, *owner)
                    stream_backup(fd, roots, manifest, secret, recipient)
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                close_roots(roots)
        finally:
            secret = None
            if stopped:
                restart_browser()
        digest, size = file_digest(part, dir_fd)
        if _exists(dir_fd, name):
            created = False
            # Not a refusal: the backup was written and stays, as name.part.
            raise ValueError(name + ' appeared while the backup was written; it was not replaced. The backup is kept as '
                             + part + '.')
        os.rename(part, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = False
        os.fsync(dir_fd)
    except BaseException:
        if created:
            with contextlib.suppress(OSError):
                os.unlink(part, dir_fd=dir_fd)
        raise
    return {'manifest': manifest, 'sha256': digest, 'size': size}


def backup_file(target, recipient, running) -> int:
    dir_fd, st = open_dest_parent(target['parent'])
    try:
        if (st.st_dev, st.st_ino) != (target['dev'], target['ino']):
            raise Refused(str(target['parent']) + ' changed since it was checked; nothing was backed up.')
        made = capture_into(dir_fd, target['path'].name, target['owner'], recipient, running)
    except BaseException as e:
        with contextlib.suppress(OSError, Refused):
            record({'kind': 'backup', 'target': 'file', 'result': 'failed', 'path': str(target['path']),
                    'reason': type(e).__name__})
        raise
    finally:
        os.close(dir_fd)
    m = made['manifest']
    record({'kind': 'backup', 'target': 'file', 'result': 'written', 'path': str(target['path']), 'sha256': made['sha256'],
            'bytes': made['size'], 'files': m['files'], 'created_at': m['created_at'],
            'chromium_last_version': m['chromium_last_version']})
    echo('✓ Backed up ' + str(m['files']) + ' files (' + launch.mib(m['bytes']) + ') to ' + str(target['path'])
         + ': ' + launch.mib(made['size']) + ' encrypted, SHA-256 ' + made['sha256'] + '.')
    echo('Copy it off this machine and keep your recovery identity apart from it. Restore: docs/browser/BROWSER.md, '
         '"Preservation and restore".')
    return 0


def restart_browser():
    """The browser, started again after the copy; a start that fails is reported, never raised over the
    backup's own outcome."""
    echo('Starting the browser again...')
    try:
        systemctl('start', browser.paths().BROWSER_UNIT, timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        echo('! The browser did not start again (' + type(e).__name__ + '): ' + paths().START + instances.prose('; omctl host browser status '
             'says why.'))
        return False
    return True


# ---------- backup to the om-browser branch of the state repository ----------
#
# The owner's decision (#137, coordinator msg_43b4a54dc584): encrypted backups go to the private OM Hermes
# preservation repository, published the way OM Hermes preserve publishes (deploy key, pinned host key,
# hooks off, fixed LFS endpoint, objects first, push without force, read back from a fresh clone). They
# live on their own branch, in their own root-only checkout, so OM Hermes's main, its read-back and its
# your workstation export never see a browser object; only the LFS budget is shared, and Hermes keeps priority on it.

BRANCH = 'ce-browser'
FOLDER = 'ce-browser'
PAYLOADS = FOLDER + '/payload'
PAYLOAD_NAME = re.compile(r'(\d{8}T\d{6}Z)(?:-\d+)?\.tar\.zst\.age\Z')
LFS_ATTRIBUTES = 'payload/*.age filter=lfs diff=lfs merge=lfs -text\n'
#: Kept free on the shared LFS budget for OM Hermes before it has published anything.
HERMES_FLOOR = 256 * 1024 ** 2
#: What GitHub answers when a branch refuses a push: protection, rulesets, a key without write access.
REJECTED = re.compile(r'\[remote rejected\]|GH0\d\d|protected branch|rule violations|denied to deploy key|marked as read '
                      r'only|Permission to \S+ denied|pre-receive hook declined|not allowed to push', re.I)
NON_FAST_FORWARD = re.compile(r'non-fast-forward|fetch first|\[rejected\]')
README = f"""# OM Browser backups

This branch of the OM Hermes preservation repository holds encrypted backups of OM Browser, the owner's
Chromium workstation on {DEV_HOST}. Only `sudo omctl host browser backup apply` writes it; it never
touches OM Hermes's branch.

- `payload/<UTC time>.tar.zst.age` (Git LFS): one backup, age-encrypted to the owner's recovery recipient. It
  holds the {OWNER} profile, the browser session's keyrings, NSS database and configuration, and the key store's
  unlock secret. Caches, locks, crash dumps and temporary files are left out.
- `payload/<UTC time>.json`: what that backup holds, in numbers only (sizes, versions, exclusions) and the
  SHA-256 of the encrypted file, which is also its LFS object id.

Cost: GitHub meters Git LFS storage and bandwidth, and a history rewrite never frees storage. Every backup
adds its whole encrypted size for good. A backup refuses when the repository would pass `lfs_cap_bytes` less
a reserve kept for OM Hermes (twice its payload on its branch).

Restore: the recovery identity never goes to {DEV_HOST} (docs/browser/BROWSER.md, "Preservation and restore"):

    sudo omctl host browser restore --import-prepare        # a one-use transport key; prints its recipient
    pwsh -NoProfile -File .\\machines\\windows\\Export-BrowserRestore.ps1 -Recipient <age1...> -Identity <file> -Out <file> -Repository "<your state repository>" -Apply
    Use state_repo in /etc/om/hermes.json for the repository.
    sudo omctl host browser restore --import <file> --target scratch apply # --target live is switched off (#398)
"""


def repo_dir() -> pathlib.Path:
    import om_hermes_paths as hp
    return hp.PRESERVE / (instances.current().settings.stem + '-repo')


def pending_path() -> pathlib.Path:
    """The backup commit a push may have landed that is not yet read back and recorded."""
    import om_hermes_paths as hp
    return hp.PRESERVE / (instances.current().settings.stem + '-publishing.json')


class Lane:
    """One backup lane of the state repository: its branch (created with no history) and folder, its root-only
    checkout and pending-publish marker, and where its rows are recorded. The publish, resume and reconcile code
    below takes one; OM Browser's is BROWSER, the Password Manager's is om_pm_preserve.LANE. `verified(repo, commit,
    names)`, when given, runs once a publish is read back and recorded, before its marker goes."""

    def __init__(self, branch, folder, checkout, marker, record, verified=None):
        self.branch, self.folder, self.payloads = branch, folder, folder + '/payload'
        self.checkout, self.marker, self.record, self.verified = checkout, marker, record, verified


#: Looked up when used, so the folders follow om_hermes_paths and this module's STATE.
BROWSER = Lane(BRANCH, FOLDER, lambda: repo_dir(), lambda: pending_path(), lambda row: record(row))


def paths():
    return sys.modules[__name__]


def browser_lane():
    return BROWSER


@contextlib.contextmanager
def hermes_refusals():
    """A refusal of the OM Hermes preservation code, said as this command's own."""
    import om_hermes_preserve as pr
    try:
        yield
    except pr.Refused as e:
        raise Refused(str(e)) from None


def state_settings() -> dict:
    return preserve_state_settings(refused_cls=Refused)


def repo_preflight(settings, lane=None) -> dict:
    """What publishing needs before anything is captured: a known LFS budget, the deploy key, a private
    repository, the backup branch's head and, for browser plans, the current Hermes head."""
    lane = lane or browser_lane()
    import om_hermes_paths as hp
    import om_hermes_preserve as pr
    repo, problems = settings['state_repo'], []
    out = {'problems': problems, 'head': None, 'private': None}
    if settings['lfs_cap_bytes'] is None:
        problems.append('lfs_cap_bytes is not set in /etc/om/hermes.json: set it only after confirming the '
                        'GitHub LFS budget allows no overage. Unknown capacity refuses publication.')
    if not hp.DEPLOY_KEY.is_file():
        problems.append('No deploy key yet: backup apply creates ' + str(hp.DEPLOY_KEY) + ' (root-only, the key OS '
                        'Hermes preservation uses) and prints the one command that adds it to ' + repo + ' with write '
                        'access.')
        return out
    try:
        out['private'] = pr.private(repo)
        if not out['private']:
            problems.append(repo + ' is visible to anonymous API calls; it must be private.')
        out['head'] = pr.remote_head(repo, lane.branch)
        if lane is browser_lane():
            out['hermes_head'] = pr.remote_head(repo, settings['branch'])
    except pr.Refused as e:
        problems.append(str(e))
    return out


# An omitted head means use local refs. An explicit None means the remote branch does not exist.
_LOCAL_REFS = object()


def _hermes_payload(repo, branch, folder, head) -> int | None:
    """Use the exact published commit for a plan, or the largest local payload after a fetch."""
    import om_hermes_paths as hp
    import om_hermes_preserve as pr
    if head is None:
        return 0
    refs = ('refs/remotes/origin/' + branch, 'refs/heads/' + branch) if head is _LOCAL_REFS else (head,)
    sizes = {}
    for checkout in (folder, hp.PRESERVE / 'repo'):
        if checkout != folder:
            if not (checkout / '.git').is_dir():
                continue
            try:
                pr.verify_origin(repo, checkout)
            except (pr.Refused, OSError):
                continue
        for ref in refs:
            result = pr.git(repo, checkout, 'rev-parse', '--verify', '-q', ref + '^{commit}', check=False)
            if result.returncode:
                continue
            commit = result.stdout.strip()
            if head is not _LOCAL_REFS:
                if commit == head:
                    return sum(pr.commit_objects(repo, commit, checkout).values())
            elif commit not in sizes:
                sizes[commit] = sum(pr.commit_objects(repo, commit, checkout).values())
    return max(sizes.values(), default=0) if head is _LOCAL_REFS else None


def lfs_room(repo, settings, folder, staged=None, *, hermes_head=_LOCAL_REFS) -> dict:
    """The repository's LFS storage (every lane, every branch, uploads no commit names) and what OM Browser
    may use of lfs_cap_bytes: the cap less a reserve of twice OM Hermes's payload on its branch, or
    HERMES_FLOOR before Hermes has published, so a Hermes preservation always fits."""
    import om_hermes_preserve as pr
    usage = pr.lfs_usage(repo, staged, folder)
    hermes = _hermes_payload(repo, settings['branch'], folder, hermes_head)
    cap = settings['lfs_cap_bytes']
    if hermes is None:
        return dict(usage, hermes=None, reserve=None, cap=cap, allowed=None, hermes_stale=True)
    reserve = 2 * hermes if hermes else HERMES_FLOOR
    return dict(usage, hermes=hermes, reserve=reserve, cap=cap, allowed=None if cap is None else cap - reserve)


def room_line(room) -> str:
    if room.get('hermes_stale'):
        cap = launch.mib(room['cap']) if room['cap'] is not None else 'not set'
        return f"  LFS storage        {launch.mib(room['total'])} used of lfs_cap_bytes {cap} (OM Hermes reserve unknown)"
    return preserve_room_line(room, launch.mib, label='browser backups')


def headroom_line(room, last_bytes) -> str:
    if room.get('hermes_stale'):
        return '  Headroom           unknown (Hermes branch moved on remote). Run backup apply to refresh the reserve.'
    return '  Headroom           ' + preserve_headroom_text(room, last_bytes, launch.mib,
                                                           label='browser backups', singular='browser backup')


def warn_low_headroom(repo: str, room: dict, last_bytes: int | None) -> list[str]:
    fits = preserve_headroom(room, last_bytes)
    if fits is None or fits >= 2:
        return []
    forecast = ('only 1 more browser backup of the last size fits' if fits else
                'no more browser backups of the last size fit')
    lines = [f'  Warning            In {repo}, {forecast}.',
             '    1. Raise lfs_cap_bytes in /etc/om/hermes.json only if it stays well below the GitHub plan limit.',
             '       OS never raises it automatically.',
             '    2. Switch state_repo to a new, empty private repository.']
    cap = room['cap']
    last = last_record('headroom_notice') or {}
    if (last.get('repo'), last.get('cap'), last.get('fits')) != (repo, cap, fits):
        import om_telegram_relay
        try:
            reply = om_telegram_relay.control({
                'v': 1, 'op': 'notice.send', 'text_html': html.escape('\n'.join(lines)),
                'dedupe_key': f'browser-backup-headroom:{repo}:{cap}:{fits}',
            })
            if isinstance(reply, dict) and reply.get('ok') is True:
                record({'kind': 'headroom_notice', 'repo': repo, 'cap': cap, 'fits': fits})
        except (OSError, ValueError, RuntimeError):
            # A failed notice or receipt write leaves the same key available for retry.
            pass
    return lines


def publish_main(settings, recipient, do_apply) -> int:
    import om_hermes_paths as hp
    import om_hermes_preserve as pr
    repo, folder = settings['state_repo'], repo_dir()
    facts, running = current_facts(), unit_running(browser.paths().BROWSER_UNIT)
    with hermes_refusals():
        pre = repo_preflight(settings)
        room = None
        if 'hermes_head' in pre and (folder / '.git').is_dir():
            with contextlib.suppress(pr.Refused, OSError):
                pr.verify_origin(repo, folder)
                room = lfs_room(repo, settings, folder, hermes_head=pre['hermes_head'])
    lines = [instances.prose('OM Browser BACKUP PLAN (to ') + repo + ', branch ' + paths().BRANCH + ')', ''] + capture_lines(facts, recipient, running)
    lines += ['  Publishes          ' + paths().PAYLOADS + '/<UTC time>.tar.zst.age (Git LFS) and its record, on ' + paths().BRANCH + ' at '
              + (str(pre['head'])[:12] if pre['head'] else 'a new branch') + ' (' + ('private' if pre['private'] else
                                                                                   'privacy NOT_TESTED' if pre['private'] is None
                                                                                   else 'PUBLIC') + '); '
              + settings['branch'] + ', OM Hermes\'s branch, is never touched',
              room_line(room) if room else '  LFS storage        unknown until the first backup apply fetches the repository']
    if room:
        last_bytes = last_backup_bytes()
        lines.append(headroom_line(room, last_bytes))
        lines += warn_low_headroom(repo, room, last_bytes)
    lines.append('  Cost               GitHub meters LFS storage and bandwidth and never frees storage: this backup adds its '
                 'whole encrypted size for good; its size is shown, and the cap checked, before anything is pushed')
    lines += ['  ✕ ' + problem for problem in pre['problems']]
    echo('\n'.join(lines))
    if not do_apply:
        echo('\nNo backup made. ' + ('Resolve the items above, then run ' if pre['problems'] else 'Run ')
             + instances.prose('sudo omctl host browser backup apply'))
        return 1 if pre['problems'] else 0
    if not hp.DEPLOY_KEY.is_file():
        with hermes_refusals():
            pr.create_deploy_key(settings, rerun=instances.prose('sudo omctl host browser backup apply'))
        return 1
    if pre['problems']:
        raise Refused('The backup was refused; nothing was captured or published.')
    return publish_apply(settings, recipient, running, facts)


def publish_apply(settings, recipient, running, facts) -> int:
    import om_hermes_preserve as pr
    import om_hermes_update as upd
    repo, folder = settings['state_repo'], repo_dir()
    with upd.management(), hermes_refusals():
        pr.checkout(repo, paths().BRANCH, folder)
        head = pr.remote_head(repo, paths().BRANCH)
        resume(repo, folder, head)
        local = local_head(repo, folder)
        if local and local != head:
            reconcile(repo, folder, local, head)
            head = pr.remote_head(repo, paths().BRANCH)
        start_branch(repo, folder, head)
        payloads = folder / paths().PAYLOADS
        payloads.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(payloads).free
        if free < 2 * facts['bytes'] + MARGIN:
            raise Refused('There is no room in ' + str(folder) + ' for the encrypted backup and its Git LFS copy (about '
                          + launch.mib(2 * facts['bytes']) + ' at most, ' + launch.mib(free) + ' free). Nothing was '
                          'backed up.')
        name = payload_name(payloads)
        dir_fd = os.open(payloads, DIR)
        made = None
        try:
            made = capture_into(dir_fd, name, (os.geteuid(), os.getegid()), recipient, running)
            sidecar = backup_record(made, recipient)
            commit, room = commit_backup(repo, settings, folder, name, made, sidecar)
        except BaseException as e:
            reset_branch(repo, folder, head)
            if made:
                drop_object(folder, made['sha256'])
            with contextlib.suppress(OSError, Refused):
                record({'kind': 'backup', 'target': 'repository', 'repo': repo, 'branch': paths().BRANCH, 'result': 'failed', 'reason': type(e).__name__})
            raise
        finally:
            os.close(dir_fd)
        try:
            deliver(repo, folder, commit, head, [name], {'sha256': made['sha256'], 'bytes': made['size'],
                                                         'files': made['manifest']['files'],
                                                         'created_at': made['manifest']['created_at'],
                                                         'lfs_total_bytes': room['total']})
        except (Refused, Unverified) as e:
            with contextlib.suppress(OSError, Refused):
                record({'kind': 'backup', 'target': 'repository', 'repo': repo, 'branch': paths().BRANCH, 'commit': commit, 'reason': str(e)[:300],
                        'result': 'unverified' if isinstance(e, Unverified) else 'not-published'})
            raise
    m = made['manifest']
    echo('✓ Backed up ' + str(m['files']) + ' files (' + launch.mib(m['bytes']) + ') to ' + repo + ' ' + paths().BRANCH + ' at '
         + commit[:12] + ': ' + paths().PAYLOADS + '/' + name + ', ' + launch.mib(made['size']) + ' encrypted, SHA-256 '
         + made['sha256'] + '; commit and object read back.')
    echo('  LFS storage now about ' + launch.mib(room['total']) + ' of ' + launch.mib(room['cap']) + ' (' + launch.mib(room['reserve'])
         + ' kept for OM Hermes). Restore: docs/browser/BROWSER.md, "Preservation and restore".')
    echo(headroom_line(room, made['size']))
    for line in warn_low_headroom(repo, room, made['size']):
        echo(line)
    return 0


def payload_name(payloads: pathlib.Path) -> str:
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    name, n = stamp + '.tar.zst.age', 1
    while os.path.lexists(payloads / name) or os.path.lexists(payloads / (name + '.part')):
        n += 1
        name = stamp + '-' + str(n) + '.tar.zst.age'
    return name


def backup_record(made, recipient) -> dict:
    """The record beside a payload: numbers only, never a name from the profile."""
    m = made['manifest']
    return {'schema': 1, 'kind': 'ce-browser-backup-record', 'created_at': m['created_at'], 'host': m['host'],
            'ce_version': m['ce_version'], 'chromium_last_version': m['chromium_last_version'],
            'profile_name': m['profile_name'], 'files': m['files'], 'bytes': m['bytes'],
            'roots': m['roots'], 'excluded': {k: v['files'] for k, v in m['excluded'].items() if v['files']},
            'encrypted_bytes': made['size'], 'sha256': made['sha256'], 'recipient': recipient}


def commit_backup(repo, settings, folder, name, made, sidecar) -> tuple:
    """The payload (an LFS pointer once added), its record, the README and the LFS attributes, committed
    on the branch, once the cap allows it. Nothing is pushed here."""
    import om_hermes_preserve as pr
    from om_core import atomic
    atomic(folder / paths().PAYLOADS / name.replace('.tar.zst.age', '.json'), json.dumps(sidecar, indent=1, sort_keys=True) + '\n',
           0o644)
    atomic(folder / paths().FOLDER / 'README.md', paths().README, 0o644)
    atomic(folder / paths().FOLDER / '.gitattributes', LFS_ATTRIBUTES, 0o644)
    pr.git(repo, folder, 'add', '-A', '--', paths().FOLDER)
    m = pr.POINTER.fullmatch(pr.git(repo, folder, 'show', ':' + paths().PAYLOADS + '/' + name).stdout)
    if not m or m[1] != made['sha256']:
        raise Refused('The backup was not stored as the Git LFS object of its own SHA-256; nothing was published.')
    room = lfs_room(repo, settings, folder, {m[1]: int(m[2])})
    echo('  Encrypted size     ' + launch.mib(made['size']) + ' (' + str(made['size']) + ' bytes)')
    echo(room_line(room).replace('used of', 'used after it, of'))
    if room['total'] > room['allowed']:
        raise Refused('Publishing would bring LFS storage to ' + str(room['total']) + ' bytes (' + str(room['unreferenced'])
                      + instances.prose(' of them in uploads no commit names), over what OM Browser may use: lfs_cap_bytes ')
                      + str(room['cap']) + ' less ' + str(room['reserve']) + ' kept for OM Hermes. Nothing was pushed; '
                      'GitHub never frees LFS storage, so review the budget before raising the cap.')
    m = sidecar
    message = (instances.prose('Back up OM Browser ') + m['created_at'] + '\n\n' + str(m['files']) + ' files (' + launch.mib(m['bytes'])
               + '), ' + launch.mib(m['encrypted_bytes']) + ' encrypted; SHA-256 ' + m['sha256'] + instances.prose('.\n'
               'Written by omctl host browser backup apply.\n'))
    pr.git(repo, folder, '-c', instances.prose('user.name=OM Browser backup'), '-c', f'user.email=om-browser@{DEV_HOST}.invalid',
           'commit', '-q', '-F', '-', input=message)
    return pr.git(repo, folder, 'rev-parse', 'HEAD').stdout.strip(), room


def local_head(repo, folder, lane=None):
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    out = pr.git(repo, folder, 'rev-parse', '--verify', '-q', 'refs/heads/' + lane.branch, check=False).stdout.strip()
    return out or None


def is_ancestor(repo, folder, a, b) -> bool:
    import om_hermes_preserve as pr
    return pr.git(repo, folder, 'merge-base', '--is-ancestor', a, b, check=False).returncode == 0


def start_branch(repo, folder, head, lane=None):
    """The checkout on the branch at its remote head, or on a new branch with no history (it never
    carries OM Hermes's tree); nothing else in the working tree."""
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    if head:
        pr.git(repo, folder, 'checkout', '-q', '-B', lane.branch, head)
        pr.git(repo, folder, 'reset', '-q', '--hard', head)
    else:
        pr.git(repo, folder, 'symbolic-ref', 'HEAD', 'refs/heads/' + lane.branch)
        pr.git(repo, folder, 'read-tree', '--empty')
    pr.git(repo, folder, 'clean', '-q', '-f', '-d', '-x', '--', '.')


def reset_branch(repo, folder, head, lane=None):
    """Back to the branch as it was, after a failure before anything was pushed: the local commit, the
    payload and its LFS copy go, so nothing waits to be published."""
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    shutil.rmtree(folder / '.git/lfs/tmp', ignore_errors=True)
    if head:
        pr.git(repo, folder, 'reset', '-q', '--hard', head, check=False)
        pr.git(repo, folder, 'branch', '-q', '-f', lane.branch, head, check=False)
    else:
        pr.git(repo, folder, 'update-ref', '-d', 'refs/heads/' + lane.branch, check=False)
        pr.git(repo, folder, 'read-tree', '--empty', check=False)
    pr.git(repo, folder, 'clean', '-q', '-f', '-d', '-x', '--', '.', check=False)


def added_payloads(repo, folder, base, commit, lane=None) -> list:
    """The payloads `commit` adds since `base` (the remote head, or nothing)."""
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    if base:
        out = pr.git(repo, folder, 'diff', '--name-only', '--diff-filter=A', base, commit, '--', lane.payloads).stdout
    else:
        out = pr.git(repo, folder, 'ls-tree', '-r', '--name-only', commit, '--', lane.payloads).stdout
    return sorted(pathlib.PurePosixPath(rel).name for rel in out.split() if PAYLOAD_NAME.fullmatch(pathlib.PurePosixPath(rel).name))


def deliver(repo, folder, commit, expected, names, row, lane=None):
    """Objects first, each counted before it can arrive, then the branch without force; read back from a
    fresh clone fetching only these objects; recorded. The marker lives from before the push can land
    until the read-back is recorded, so a failure in between is finished by the next backup apply."""
    lane = lane or browser_lane()
    from om_core import atomic
    marker = {'repo': repo, 'branch': lane.branch, 'commit': commit, 'payloads': names}
    atomic(lane.marker(), json.dumps(marker) + '\n', 0o600)
    push(repo, folder, commit, expected, lane)
    verify_published(repo, folder, commit, names, row, lane)


def verify_published(repo, folder, commit, names, row, lane=None):
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    try:
        pr.readback(repo, commit, files=[lane.payloads + '/' + n for n in names])
    except pr.Refused as e:
        raise Unverified(lane.branch + ' holds ' + commit[:12] + ', but reading it back failed (' + str(e)[:200] + '): it is '
                         'not reported as a verified backup. The next backup apply reads it back first.') from None
    if lane is browser_lane() and 'bytes' not in row and names:
        # Recovery has no capture result. Read the pointer from the same commit just verified.
        with contextlib.suppress(OSError, ValueError):
            pointer = pr.git(repo, folder, 'show', commit + ':' + lane.payloads + '/' + names[-1]).stdout
            if match := pr.POINTER.fullmatch(pointer):
                row = dict(row, bytes=int(match[2]))
    lane.record(dict({'kind': 'backup', 'target': 'repository', 'result': 'published', 'commit': commit,
                      'repo': repo, 'branch': lane.branch, 'payloads': names}, **row))
    if lane.verified:
        lane.verified(repo, commit, names)
    with contextlib.suppress(FileNotFoundError):
        lane.marker().unlink()
    drop_local(folder, names, lane)


def drop_local(folder, names, lane=None):
    """Once read back from GitHub, the local copies of a payload (the file and Git LFS's object) go: the
    checkout keeps pointers only, so backups never pile up on this disk."""
    lane = lane or browser_lane()
    for name in names:
        path = folder / lane.payloads / name
        with contextlib.suppress(OSError):
            digest = hashlib.sha256()
            with open(path, 'rb') as f:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    digest.update(chunk)
            drop_object(folder, digest.hexdigest())
            path.unlink()


def drop_object(folder, oid):
    with contextlib.suppress(OSError):
        (folder / '.git/lfs/objects' / oid[:2] / oid[2:4] / oid).unlink()


def push(repo, folder, commit, expected, lane=None):
    """OM Hermes preservation's order on the browser branch: the LFS objects first, each counted before
    it can arrive, then a fast-forward push, never forced. A refusal says GitHub's reason and leaves the
    commit in the checkout, where the next backup apply publishes it first."""
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    pr.note_uploads(pr.commit_objects(repo, commit, folder, (lane.payloads,)))
    p = pr.git(repo, folder, 'lfs', 'push', 'origin', lane.branch, check=False, timeout=1800)
    if p.returncode:
        text = (p.stderr or p.stdout).strip()
        if pr.LFS_QUOTA.search(text):
            raise Refused('GitHub refused the upload for the account\'s LFS quota (' + text[-200:] + '). Objects that '
                          'arrived before the refusal count as uploads no commit names; nothing is bought or cleaned up. '
                          'The backup commit waits in ' + str(folder) + '.')
        raise Refused('git lfs push failed (' + text[-300:] + '); nothing is reported as published. The backup commit '
                      'waits in ' + str(folder) + '; the next backup apply publishes it first.')
    p = pr.git(repo, folder, 'push', 'origin', commit + ':refs/heads/' + lane.branch, check=False, timeout=600)
    if p.returncode == 0:
        return
    text = p.stderr.strip()
    if NON_FAST_FORWARD.search(text):
        with contextlib.suppress(FileNotFoundError):
            lane.marker().unlink()
        reset_branch(repo, folder, expected, lane)
        raise Refused('The ' + lane.branch + ' branch moved since ' + (str(expected)[:12] if expected else 'it was empty')
                      + '. Nothing was overwritten (never a force push); inspect it, then back up again.')
    if REJECTED.search(text):
        reason = '; '.join(line.strip() for line in text.splitlines() if REJECTED.search(line) or 'error' in line.lower())
        raise Refused('GitHub rejected the push to ' + lane.branch + ': ' + (reason or text)[-400:] + '. Nothing was '
                      'overwritten or forced. The backup commit waits in ' + str(folder) + ' and the next backup apply '
                      'publishes it first once the branch accepts it: check branch protection and rulesets on ' + lane.branch
                      + ', and that the deploy key has write access.')
    now = pr.remote_head(repo, lane.branch)
    if now == commit:
        return
    raise Refused('The push outcome is uncertain (' + text[-200:] + '); ' + lane.branch + ' is at ' + str(now)[:12] + '. '
                  'Nothing is reported as published. Rerun backup apply: it publishes this commit first.')


def resume(repo, folder, head, lane=None):
    """Finish what an earlier backup apply left between its push and its record."""
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    pending = pr.read_pending(lane.marker(), repo, lane.branch)
    if not pending:
        return
    commit, names = pending['commit'], pending.get('payloads')
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and PAYLOAD_NAME.fullmatch(n) for n in names):
        raise Refused('Cannot identify pending payloads. Please inspect ' + str(lane.marker()) + '.')
    if head and (commit == head or is_ancestor(repo, folder, commit, head)):
        echo('Reading back ' + commit[:12] + ', which an earlier backup published but did not read back ...')
        verify_published(repo, folder, commit, names, {'resumed': 'readback'}, lane)
    elif commit != local_head(repo, folder, lane):
        raise Refused('Pending backup is absent from the branch. Please inspect ' + str(lane.marker()) + '.')


def reconcile(repo, folder, local, remote, lane=None):
    """A local backup commit the branch does not hold: an earlier push that failed, was rejected or
    lost its answer. It is published first; a branch that moved elsewhere is never overwritten."""
    lane = lane or browser_lane()
    if remote and is_ancestor(repo, folder, local, remote):
        return
    if remote and not is_ancestor(repo, folder, remote, local):
        raise Refused('The local backup commit ' + local[:12] + ' and ' + lane.branch + ' at ' + remote[:12] + ' diverged. '
                      'Inspect ' + str(lane.checkout()) + '; nothing is overwritten.')
    if not lane.marker().exists():
        raise Refused('Unpublished history has no pending backup. Please inspect ' + str(folder) + '.')
    names = added_payloads(repo, folder, remote, local, lane)
    echo('Publishing the backup an earlier backup apply committed but did not publish (' + local[:12] + ') ...')
    deliver(repo, folder, local, remote, names, {'reconciled': True}, lane)


def published_backups(repo, folder, lane=None) -> list:
    """[(name, record)] of the backups on the branch as fetched, newest last."""
    lane = lane or browser_lane()
    import om_hermes_preserve as pr
    ref = 'refs/remotes/origin/' + lane.branch
    if pr.git(repo, folder, 'rev-parse', '--verify', '-q', ref, check=False).returncode:
        return []
    names = [pathlib.PurePosixPath(rel).name for rel in
             pr.git(repo, folder, 'ls-tree', '--name-only', ref, lane.payloads + '/').stdout.split()]
    out = []
    for name in sorted(n for n in names if PAYLOAD_NAME.fullmatch(n)):
        p = pr.git(repo, folder, 'show', ref + ':' + lane.payloads + '/' + name.replace('.tar.zst.age', '.json'), check=False)
        try:
            doc = json.loads(p.stdout) if p.returncode == 0 else {}
        except ValueError:
            doc = {}
        out.append((name, doc if isinstance(doc, dict) else {}))
    return out


def export_steps(payload='', *, repo=None) -> str:
    import om_hermes_paths as hp
    return ('The recovery identity never comes to this machine. Re-encrypt on your workstation and import here:\n'
            '  1. ' + paths().PREPARE + '     (a one-use transport key; prints its recipient)\n'
            '  2. On your workstation: pwsh -NoProfile -File .\\machines\\windows\\Export-BrowserRestore.ps1 -Recipient <that recipient> '
            '-Identity <your recovery identity file> -Out <new file>' + (' -Payload ' + payload if payload else '')
            + hp.restore_repository_option(repo)
            + '  3. Copy <new file> here, then: sudo omctl host browser restore --import <file> --target scratch\n'
            '  4. Importing into the live browser (--target live) is switched off until #398 is fixed; stop OM Browser '
            'and the sockets that would start it first (' + paths().STOP_ALL + ') before any manual recovery.')


def repository_restore(payload, do_apply) -> int:
    """`restore [--payload NAME]`: the backups on the branch, the one chosen (the newest by default), and
    the way to import it. Nothing here decrypts: the identity stays in the owner's custody."""
    import om_hermes_paths as hp
    import om_hermes_preserve as pr
    import om_hermes_update as upd
    if payload and not PAYLOAD_NAME.fullmatch(payload):
        raise Refused('--payload is a backup name such as 20261014T120000Z.tar.zst.age.')
    settings = state_settings()
    repo, folder = settings['state_repo'], repo_dir()
    if not hp.DEPLOY_KEY.is_file():
        raise Refused('No preservation deploy key on this machine, so the branch cannot be listed here. The workstation step '
                      'reads the repository with your own GitHub login:\n' + export_steps(payload, repo=repo))
    with upd.management(), hermes_refusals():
        pr.checkout(repo, paths().BRANCH, folder)
        backups = published_backups(repo, folder)
    if not backups:
        raise Refused(instances.prose('No OM Browser backup is published in ') + repo + ' (' + paths().BRANCH + instances.prose('); back up first: sudo omctl '
                      'host browser backup apply.'))
    names = [n for n, _ in backups]
    if payload and payload not in names:
        raise Refused(payload + ' is not on ' + paths().BRANCH + '; it holds ' + ', '.join(names[-5:]) + '.')
    chosen = payload or names[-1]
    echo(instances.prose('OM Browser BACKUPS in ') + repo + ' (' + paths().BRANCH + '), newest last:')
    for name, doc in backups[-10:]:
        echo(('→ ' if name == chosen else '  ') + name + '  taken ' + str(doc.get('created_at')) + ', '
             + str(doc.get('files')) + ' files, ' + (launch.mib(doc['encrypted_bytes']) if isinstance(doc.get('encrypted_bytes'), int)
                                                     else '?') + ' encrypted, Chromium ' + str(doc.get('chromium_last_version')))
    if do_apply:
        raise Refused('restore apply needs the owner-side re-encryption; nothing was changed.\n' + export_steps(chosen, repo=repo))
    echo('\n' + export_steps('' if chosen == names[-1] else chosen, repo=repo) + '\n\nNo changes made.')
    return 0


def tar_info(name: str, kind='file', st=None, size=0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE if kind == 'dir' else tarfile.REGTYPE
    mode = stat.S_IMODE(st.st_mode) & 0o700 if st is not None else 0
    info.mode = mode or (0o700 if kind == 'dir' else 0o600)
    info.mtime = int(st.st_mtime) if st is not None else int(time.time())
    info.size = 0 if kind == 'dir' else size
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    return info


def stream_backup(out_fd: int, roots, manifest: dict, secret: bytes, recipient: str):
    """manifest.json, the unlock secret, then the profile and the session, as one tar stream through zstd
    and age straight into out_fd. The stream must hold exactly what the manifest counted: a profile that
    changed meanwhile fails the backup instead of leaving an inconsistent one."""
    age = subprocess.Popen([program('age'), '--encrypt', '--recipient', recipient], stdin=subprocess.PIPE, stdout=out_fd,
                           stderr=subprocess.PIPE, env=tool_env())
    try:
        zstd = subprocess.Popen([program('zstd'), '-q', '-T0', '-c'], stdin=subprocess.PIPE, stdout=age.stdin,
                                stderr=subprocess.PIPE, env=tool_env())
    except BaseException:
        age.kill()
        age.wait()
        raise
    age.stdin.close()
    counted = {top: {'files': 0, 'folders': 0, 'bytes': 0} for top, _ in roots}
    failure = None
    try:
        with tarfile.open(fileobj=zstd.stdin, mode='w|', format=tarfile.PAX_FORMAT) as tar:
            text = (json.dumps(manifest, indent=1, sort_keys=True) + '\n').encode()
            tar.addfile(tar_info(MANIFEST, size=len(text)), io.BytesIO(text))
            # The secret goes from memory into the encrypted stream, and nowhere else.
            tar.addfile(tar_info(SECRET, size=len(secret)), io.BytesIO(secret))
            for top, root_fd in roots:
                tar.addfile(tar_info(top, 'dir', os.fstat(root_fd)))
                for parts, kind, st, parent, rule in launch.walk_state(top, root_fd):
                    if rule is not None:
                        continue
                    name = top + '/' + '/'.join(parts)
                    if kind == 'dir':
                        tar.addfile(tar_info(name, 'dir', st))
                        counted[top]['folders'] += 1
                        continue
                    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
                    with os.fdopen(fd, 'rb') as f:
                        # Size alone misses a rewrite of the same length in place (SQLite pages): the times too,
                        # when the file is opened and again once it was read.
                        if not unchanged(os.fstat(fd), st):
                            raise Refused(name + ' changed while the backup read it; run the backup again.')
                        tar.addfile(tar_info(name, 'file', st, st.st_size), f)
                        if not unchanged(os.fstat(fd), st):
                            raise Refused(name + ' changed while the backup read it; run the backup again.')
                    counted[top]['files'] += 1
                    counted[top]['bytes'] += st.st_size
        zstd.stdin.close()
    except BaseException as e:
        failure = e
        with contextlib.suppress(OSError):
            zstd.stdin.close()
    zrc, arc = zstd.wait(), age.wait()
    zerr, aerr = zstd.stderr.read().decode(errors='replace'), age.stderr.read().decode(errors='replace')
    zstd.stderr.close()
    age.stderr.close()
    if isinstance(failure, (Refused, KeyboardInterrupt)):
        raise failure
    if arc or zrc:
        raise Refused('The backup could not be written: ' + ('age: ' + aerr.strip()[-200:] if arc else 'zstd: '
                      + zerr.strip()[-200:]) + '. Nothing was kept.')
    if failure is not None:
        raise Refused('The backup could not be written (' + type(failure).__name__ + ': ' + str(failure)[:200]
                      + '). Nothing was kept.') from failure
    if counted != {top: {k: manifest['roots'][top][k] for k in ('files', 'folders', 'bytes')} for top, _ in roots}:
        raise Refused('The profile changed while it was backed up (the stream does not hold what the manifest counted); '
                      'run the backup again. Nothing was kept.')


def unchanged(now, then) -> bool:
    """The same file, with the same size and the same modification and change times."""
    return (os.path.samestat(now, then) and now.st_size == then.st_size and now.st_mtime_ns == then.st_mtime_ns
            and now.st_ctime_ns == then.st_ctime_ns)


def file_digest(name, dir_fd) -> tuple:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    h, size = hashlib.sha256(), 0
    with os.fdopen(fd, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


# ---------- the one-use transport key (the OM Hermes arrangement) ----------

def destroy_transport() -> bool:
    return preserve_destroy_transport(transport_dir())


def import_prepare() -> int:
    """`restore --import-prepare`: an ephemeral age key for one owner-side re-encryption, root-only,
    never printed, replacing any earlier one; only its recipient is shown. It is destroyed by the import
    apply that uses it, or when it expires."""
    import om_hermes_paths as hp
    repo = state_settings()['state_repo']
    folder = root_dir(transport_dir())
    if destroy_transport():
        echo('Destroyed the earlier transport key.')
    keygen, env = program('age-keygen'), tool_env()
    key = run(hp.classic_age_keygen(keygen, env=env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env).stdout
    path = folder / 'transport.key'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(key)
    key = None
    recipient = run([keygen, '-y', str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env).stdout.strip()
    if not hp.AGE_RECIPIENT.fullmatch(recipient):
        destroy_transport()
        raise Refused('age-keygen did not give a usable recipient; nothing was kept.')
    tmp = folder / '.transport.json.new'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(json.dumps({'schema': 1, 'recipient': recipient, 'created': int(time.time())}) + '\n')
    os.replace(tmp, folder / 'transport.json')
    echo('Prepared a transport key for one browser import (root-only in ' + str(folder) + ', valid '
         + str(TRANSPORT_TTL // 3600) + ' h). Its recipient:\n\n  ' + recipient + '\n\n'
         'On your workstation, with your recovery identity, for the newest backup on ' + paths().BRANCH + ' (add -Payload NAME for another, '
         'or replace -Repository with -Backup FILE for a backup file):\n'
         '  pwsh -NoProfile -File .\\machines\\windows\\Export-BrowserRestore.ps1 -Recipient ' + recipient
         + ' -Identity <your recovery identity file> -Out <new file>'
         + hp.restore_repository_option(repo) + 'It prints a SHA-256; copy <new file> here, then:\n'
         '  sudo omctl host browser restore --import <file> --target scratch')
    return 0


def transport() -> dict:
    """The prepared transport key, or a refusal that says how to make one. An expired or unreadable key
    is destroyed, never used."""
    return preserve_read_transport(
        transport_dir(), read_bytes=_read_small, destroy=destroy_transport,
        prepare_cmd=paths().PREPARE, action_phrase='re-encrypt the backup', again_phrase='re-encrypt',
        ttl=TRANSPORT_TTL, refused_cls=Refused,
    )


def _read_small(path, limit=4096) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, 'not a regular file', str(path))
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError('too large')
    return data


# ---------- restore: unpack and verify ----------

def checked_member(name: str) -> tuple:
    """(top, parts) of an archive member; anything that is not a plain relative name refuses."""
    parts = tuple(name.split('/'))
    if (not name or len(name) > 4096 or name.startswith('/') or '\0' in name
            or any(p in ('', '.', '..') for p in parts)):
        raise Refused('The archive holds an unsafe name (' + repr(name[:80]) + '): it is malformed. Nothing was restored.')
    return parts[0], parts[1:]


def unpack(src_fd: int, identity: pathlib.Path, stage_fd: int, progress: dict) -> dict:
    """Decrypt and unpack an import into the open, root-only staging folder: only folders and regular
    files under profile/ and session/, each created new (O_EXCL, never through a link); manifest.json
    first; the unlock secret into memory only. progress['decrypted'] turns true once the transport key
    has decrypted an archive. The digest is of exactly the bytes decrypted."""
    hasher, size = hashlib.sha256(), [0]
    age = subprocess.Popen([program('age'), '--decrypt', '--identity', str(identity)], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tool_env())
    zstd = subprocess.Popen([program('zstd'), '-q', '-d', '-c'], stdin=age.stdout, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=tool_env())
    age.stdout.close()

    def pump():
        # The file into age, hashed on the way: what the owner compares is what was decrypted.
        with contextlib.suppress(OSError, ValueError):
            for chunk in iter(lambda: os.read(src_fd, 1 << 20), b''):
                hasher.update(chunk)
                size[0] += len(chunk)
                age.stdin.write(chunk)
        with contextlib.suppress(OSError, ValueError):
            age.stdin.close()
    feeder = threading.Thread(target=pump, daemon=True)
    feeder.start()
    out = {'manifest': None, 'secret': None, 'counted': {top: {'files': 0, 'folders': 0, 'bytes': 0} for top in TOPS}}
    failure = None
    try:
        with tarfile.open(fileobj=zstd.stdout, mode='r|') as tar:
            # A tar header came out of age and zstd: the transport key has decrypted an archive.
            progress['decrypted'] = True
            for info in tar:
                _unpack_member(tar, info, stage_fd, out, progress)
        if out['manifest'] is None:
            raise Refused(instances.prose('The archive is empty: it is not an OM Browser backup. Nothing was restored.'))
    except BaseException as e:
        failure = e
        for p in (zstd, age):
            with contextlib.suppress(OSError):
                p.kill()
    finally:
        feeder.join(30)
        zrc, arc = zstd.wait(), age.wait()
        zerr, aerr = zstd.stderr.read().decode(errors='replace'), age.stderr.read().decode(errors='replace')
        for stream in (zstd.stdout, zstd.stderr, age.stderr):
            stream.close()
    if isinstance(failure, (Refused, KeyboardInterrupt)):
        # Our own check stopped it (age and zstd were ended here), or the person did.
        raise failure
    if arc:
        if 'no identity matched' in aerr:
            raise Refused('The file was not encrypted to this machine\'s transport key: re-encrypt it on your workstation to the '
                          'recipient ' + paths().PREPARE + ' printed. Nothing was restored.') from None
        raise Refused('age could not decrypt the file with the transport key (' + aerr.strip()[-200:] + '): it is not '
                      'a whole re-encrypted backup. Nothing was restored.') from None
    if failure is not None or zrc:
        why = 'zstd: ' + zerr.strip()[-200:] if zrc else type(failure).__name__ + ': ' + str(failure)[:200]
        raise Refused('The archive is malformed (' + why + instances.prose('): it is not an OM Browser backup. Nothing was restored.')) \
            from None
    out['sha256'], out['size'] = hasher.hexdigest(), size[0]
    return out


def _unpack_member(tar, info, stage_fd, out, progress):
    top, parts = checked_member(info.name)
    if out['manifest'] is None:
        if info.name != MANIFEST or not info.isreg() or info.size > MANIFEST_LIMIT:
            raise Refused('The archive does not begin with ' + MANIFEST + instances.prose(': it is not an OM Browser backup. Nothing was '
                          'restored.'))
        try:
            manifest = json.loads(tar.extractfile(info).read())
        except ValueError:
            raise Refused(MANIFEST + ' is not JSON: the archive is malformed. Nothing was restored.') from None
        why = manifest_problem(manifest)
        if why:
            raise Refused('The archive\'s ' + MANIFEST + ' is not one this release reads (' + why + '). Nothing was '
                          'restored.')
        free = shutil.disk_usage('/proc/self/fd/' + str(stage_fd)).free
        if free < manifest['bytes'] + MARGIN:
            raise Refused('There is no room to unpack ' + launch.mib(manifest['bytes']) + ' (' + launch.mib(free)
                          + ' free); nothing was restored.')
        out['manifest'] = manifest
        return
    if info.name == SECRET:
        if out['secret'] is not None or not info.isreg() or info.size > SECRET_LIMIT:
            raise Refused('The archive holds an unusable key store secret: it is malformed. Nothing was restored.')
        out['secret'] = checked_secret(tar.extractfile(info).read())
        return
    if top not in TOPS or info.name == MANIFEST:
        raise Refused('The archive holds ' + repr(info.name[:80]) + ', outside the profile and session: it is malformed. '
                      'Nothing was restored.')
    try:
        if info.isdir():
            os.mkdir(info.name, 0o700, dir_fd=stage_fd)
            if parts:
                out['counted'][top]['folders'] += 1
            return
        if not info.isreg():
            raise Refused('The archive holds a link or special file (' + repr(info.name[:80]) + '); a backup holds only '
                          'files and folders. Nothing was restored.')
        fd = os.open(info.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     (info.mode & 0o700) or 0o600, dir_fd=stage_fd)
    except (FileExistsError, FileNotFoundError, NotADirectoryError):
        raise Refused('The archive holds ' + repr(info.name[:80]) + ' twice or before its folder: it is malformed. '
                      'Nothing was restored.') from None
    with os.fdopen(fd, 'wb') as f:
        shutil.copyfileobj(tar.extractfile(info), f, 1 << 20)
        os.utime(f.fileno(), (info.mtime, info.mtime))
    out['counted'][top]['files'] += 1
    out['counted'][top]['bytes'] += info.size


def keyring_unlocks(folder: pathlib.Path, secret: bytes) -> tuple:
    """('PASS' | 'FAIL' | 'NOT_TESTED', detail): whether the restored login keyring unlocks with the
    restored secret. A throwaway copy of the keyrings is opened by gnome-keyring on a private bus of its
    own, in a root-only temporary folder, so the restored files stay as they were backed up."""
    missing = [str(p) for p in (launch.DBUS_DAEMON, launch.KEYRING_DAEMON, launch.BUSCTL) if not pathlib.Path(p).is_file()]
    if missing:
        return 'NOT_TESTED', 'not tested here: ' + ', '.join(missing) + ' missing (sudo omctl host update apply --missing)'
    with tempfile.TemporaryDirectory(prefix='keyring-check-', dir=root_dir(paths().STATE)) as tmp:
        tmp = pathlib.Path(tmp)
        for sub in ('data/keyrings', 'config', 'cache', 'run/keyring'):
            (tmp / sub).mkdir(parents=True, mode=0o700)
        for p in folder.iterdir():
            if p.is_file() and not p.is_symlink():
                shutil.copyfile(p, tmp / 'data/keyrings' / p.name)
        config = tmp / 'bus.conf'
        config.write_text(re.sub(r'<listen>[^<]*</listen>', '<listen>unix:path=' + str(tmp / 'bus') + '</listen>',
                                 instances.render(launch.BUS_CONFIG.read_text(), instances.current())))
        env = {'HOME': str(tmp), 'PATH': '/usr/bin', 'LANG': 'C.UTF-8', 'XDG_DATA_HOME': str(tmp / 'data'),
               'XDG_CONFIG_HOME': str(tmp / 'config'), 'XDG_CACHE_HOME': str(tmp / 'cache'),
               'XDG_RUNTIME_DIR': str(tmp / 'run')}
        procs = []
        try:
            bus = subprocess.Popen([str(launch.DBUS_DAEMON), '--config-file=' + str(config), '--nofork', '--nopidfile',
                                    '--nosyslog', '--print-address=1'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env)
            procs.append(bus)
            address = _line(bus.stdout, 15)
            if not address.startswith('unix:'):
                return 'FAIL', 'the throwaway session bus did not start'
            env['DBUS_SESSION_BUS_ADDRESS'] = address
            keyring = subprocess.Popen([str(launch.KEYRING_DAEMON), '--foreground', '--components=secrets', '--unlock',
                                        '--control-directory=' + str(tmp / 'run/keyring')], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
            procs.append(keyring)
            keyring.stdin.write(secret)
            keyring.stdin.close()
            state, detail = 'unreachable', 'not asked yet'
            for _ in range(60):
                if keyring.poll() is not None:
                    break
                launch.ensure_default_alias(address)
                state, detail = launch.keystore_state(address=address)
                if state in ('unlocked', 'locked'):
                    break
                time.sleep(0.25)
        finally:
            for p in procs:
                with contextlib.suppress(OSError):
                    p.kill()
                p.wait()
                if p.stdout:
                    p.stdout.close()
    if state == 'unlocked':
        return 'PASS', 'the restored login keyring unlocks with the restored secret (a throwaway copy, private bus)'
    if state == 'locked':
        return 'FAIL', 'the restored login keyring stays locked with the restored secret'
    return 'FAIL', 'the keyring check did not answer (' + state + ': ' + detail[:120] + ')'


def _line(stream, timeout) -> str:
    import select
    ready, _, _ = select.select([stream], [], [], timeout)
    return stream.readline().decode(errors='replace').strip() if ready else ''


def verify(stage: pathlib.Path, unpacked: dict) -> list:
    """[(level, check, detail)] of what the restore proves before it places anything."""
    m, rows = unpacked['manifest'], []
    want = {top: {k: m['roots'][top][k] for k in ('files', 'folders', 'bytes')} for top in TOPS}
    rows.append(('PASS' if unpacked['counted'] == want else 'FAIL', 'contents',
                 str(m['files']) + ' files, ' + launch.mib(m['bytes']) + ', exactly as manifest.json counted'
                 if unpacked['counted'] == want else 'the archive does not hold what manifest.json counted'))
    profile = stage / 'profile'
    rows.append(('PASS' if launch.read_marker(profile) else 'FAIL', 'marker',
                 instances.prose('the profile carries the OS marker') if launch.read_marker(profile) else
                 instances.prose('the profile does not carry the OS marker ') + launch.MARKER))
    name = profile_name(profile)
    rows.append(('PASS' if name == launch.OWNER else 'FAIL', 'profile-name',
                 'Local State names the profile ' + repr(name)))
    ring = stage.joinpath(*KEYRING)
    has_ring = ring.is_file() and not ring.is_symlink() and ring.stat().st_size > 0
    rows.append(('PASS' if has_ring else 'FAIL', 'keyring', '/'.join(KEYRING) + (' is there' if has_ring else ' is missing')))
    secret = unpacked['secret']
    rows.append(('PASS' if secret else 'FAIL', 'secret', 'the key store secret is there (never shown)' if secret else
                 'the key store secret is missing'))
    if has_ring and secret:
        level, detail = keyring_unlocks(ring.parent, secret)
        rows.append((level, 'keyring-unlocks', detail))
    last, installed = launch.last_version(profile), installed_chromium()
    if last and installed and last > installed:
        rows.append(('WARN', 'version', 'the profile last ran Chromium ' + launch.version_text(last) + ', newer than the '
                     'installed ' + launch.version_text(installed) + ': the browser refuses to start (exit 14) until that '
                     'version or newer is installed'))
    else:
        rows.append(('PASS' if installed else 'INFO', 'version', 'profile last ran ' + launch.version_text(last)
                     + ', installed ' + launch.version_text(installed)))
    return rows


# ---------- restore: the command ----------

def open_import(path) -> int:
    return preserve_open_import(path, refused_cls=Refused)


def live_problems() -> list:
    """Why the live state cannot be replaced now; empty when it can."""
    out = [name + ' is running' for name in paths().HELD if unit_running(name)]
    if out:
        out[-1] += (instances.prose('. Stop OM Browser and the sockets that would start it first: ') + paths().STOP_ALL + ' (starting again '
                    'is yours afterwards: ' + restart_steps() + ')')
    lock = launch.lock_state(launch.paths().PROFILE)
    if lock['state'] not in ('free', 'stale'):
        out.append('another Chromium holds the profile (SingletonLock: ' + lock['state'] + ')')
    for path in (launch.paths().DATA, launch.paths().PROFILE.parent, launch.paths().PROFILE, launch.paths().SESSION):
        if path.is_symlink():
            out.append(str(path) + ' is a link; a restore never follows one')
    return out


def restore_import(path, target, do_apply) -> int:
    """`restore --import FILE --target scratch|live`. A preview decrypts into a temporary root-only
    folder, verifies and removes it, keeping the transport key. `scratch apply` keeps the verified import
    in a root-only scratch folder; `live apply` replaces the live profile and session. Once an apply has
    decrypted with the transport key, the key is destroyed, whatever follows."""
    if target not in ('scratch', 'live'):
        raise Refused('--target is scratch (a root-only scratch folder) or live (replaces the live profile).')
    state_settings()
    problems = live_problems() if target == 'live' else []
    if problems and do_apply:
        raise Refused('The live profile cannot be replaced now: ' + '; '.join(problems) + '. Nothing was changed.')
    key = transport()
    src = open_import(path)
    live = target == 'live' and do_apply
    progress = {}
    try:
        stage = live_stage() if live else scratch_stage()
        try:
            unpacked = unpack(src, key['path'], stage['fd'], progress)
            m = unpacked['manifest']
            here = pathlib.Path('/proc/self/fd/' + str(stage['fd']))
            rows = verify(here, unpacked)
            echo(instances.prose('OM Browser IMPORT ') + ('' if do_apply else 'PREVIEW ') + 'into ' + ('a root-only scratch folder'
                 if target == 'scratch' else 'the LIVE profile'))
            echo('  Import SHA-256       ' + unpacked['sha256'] + ' (compare with what Export-BrowserRestore.ps1 printed)')
            echo('  Backup               taken ' + m['created_at'] + ' on ' + str(m.get('host')) + ' by OS '
                 + str(m.get('ce_version')) + '; ' + str(m['files']) + ' files, ' + launch.mib(m['bytes']))
            for level, check, detail in rows:
                echo('  ' + {'PASS': '✓', 'FAIL': '✕', 'WARN': '!', 'INFO': 'i', 'NOT_TESTED': '·'}[level] + ' '
                     + check.ljust(18) + ' ' + detail)
            bad = [check for level, check, _ in rows if level == 'FAIL']
            if bad:
                raise Refused('The import did not verify (' + ', '.join(bad) + '); nothing was restored.')
            if not do_apply:
                if target == 'live':
                    echo('\nApplying moves the current profile and session to ' + str(launch.paths().DATA / 'restore-rollback')
                         + '/<time> (never deleted), places these as ' + launch.OWNER + '\'s, keeps the current '
                         'credential beside a new one made from the restored secret, and leaves starting to you. It asks '
                         + CONFIRM + '.')
                for problem in problems:
                    echo('  ! Before applying: ' + problem)
                echo(instances.prose('\nNo changes made. The transport key stays until an import apply uses it or it expires. Apply with: '
                     'sudo omctl host browser restore --import ') + str(path) + ' --target ' + target + ' apply')
                return 0
            if target == 'scratch':
                return keep_scratch(stage, unpacked)
            import om_manage
            om_manage.confirm(instances.prose('Replace the OM Browser profile and session with the backup of ') + m['created_at']
                              + ' (import ' + unpacked['sha256'][:12] + '...)? The current ones are moved aside, never '
                              'deleted.', CONFIRM)
            # Anything may have started OM Browser while the import was decrypted or the question waited: look again
            # right before the swap, never under a running browser or key store.
            problems = live_problems()
            if problems:
                raise Refused('The live profile cannot be replaced now: ' + '; '.join(problems) + '. Nothing was '
                              'restored.')
            stopped = []
            with contextlib.ExitStack() as handlers:
                for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
                    previous = signal.signal(sig, lambda number, frame: stopped.append(number))
                    handlers.callback(signal.signal, sig, previous)
                return place_live(stage, unpacked, stopped)
        finally:
            unpacked = None
            discard_stage(stage)
    finally:
        os.close(src)
        key = None
        if do_apply and progress.get('decrypted'):
            destroy_transport()
            echo('Destroyed the transport key: a further import needs --import-prepare and a new re-encryption.')


def scratch_stage() -> dict:
    root = root_dir(scratch_root())
    name = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8]
    os.mkdir(root / name, 0o700)
    return {'fd': os.open(root / name, DIR), 'parent': os.open(root, DIR), 'name': name, 'kept': False}


def live_stage() -> dict:
    """The live import's staging folder, beside the profile (the same disk, so placing it is a rename),
    root's and 0700 while it is filled, reached only through descriptors."""
    if not launch.paths().PROFILE.parent.is_dir() or not launch.paths().SESSION.parent.is_dir():
        browser.make_owner_folders()
    data_fd = open_root(launch.paths().DATA)
    name = '.restore-' + uuid.uuid4().hex[:12]
    try:
        os.mkdir(name, 0o700, dir_fd=data_fd)
        fd = os.open(name, DIR, dir_fd=data_fd)
    except BaseException:
        os.close(data_fd)
        raise
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or os.listdir(fd):
        os.close(fd)
        os.close(data_fd)
        raise Refused('The staging folder changed while it was made; nothing was restored.')
    return {'fd': fd, 'parent': data_fd, 'name': name, 'kept': False}


def discard_stage(stage):
    """What an import staged and did not place or keep is removed: it is a copy of the import, never live state."""
    try:
        if not stage['kept']:
            _remove_tree(stage['parent'], stage['name'], stage['fd'])
    except OSError as exc:
        echo('Could not finish staging cleanup: ' + str(exc))
    finally:
        os.close(stage['fd'])
        os.close(stage['parent'])


def _remove_tree(parent_fd, name, pinned=None):
    fd = os.dup(pinned) if pinned is not None else os.open(name, DIR, dir_fd=parent_fd)
    try:
        for entry in os.listdir(fd):
            st = os.stat(entry, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                _remove_tree(fd, entry)
            else:
                os.unlink(entry, dir_fd=fd)
        if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent_fd, follow_symlinks=False)):
            echo('Left replaced staging entry untouched: ' + name)
            return
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def keep_scratch(stage, unpacked) -> int:
    """The verified import stays in the root-only scratch folder for inspection, without the key store
    secret (that stays in memory); earlier scratch imports are removed."""
    stage['kept'] = True
    root = scratch_root()
    for old in sorted(os.listdir(stage['parent'])):
        if old != stage['name']:
            _remove_tree(stage['parent'], old)
            echo('Removed the earlier scratch import ' + str(root / old) + '.')
    record({'kind': 'import', 'target': 'scratch', 'result': 'imported', 'folder': str(root / stage['name']),
            'sha256': unpacked['sha256'], 'created_at': unpacked['manifest']['created_at']})
    echo('✓ Imported and verified into ' + str(root / stage['name']) + ' (root-only; the key store secret was not '
         'written). The live profile, the browser and the credential were not touched. Importing into the live '
         'browser (--target live) is switched off until #398 is fixed.')
    return 0


def chown_tree(fd: int, owner):
    for _, dirs, files, here in os.fwalk('.', dir_fd=fd, follow_symlinks=False):
        for name in dirs + files:
            os.chown(name, *owner, dir_fd=here, follow_symlinks=False)


def restore_download_folders(stage_fd):
    """Only the verified, private staging tree. Unreadable preferences stay as imported."""
    from om_manage import MAX_MANAGED_BYTES
    pref = pathlib.Path('/proc/self/fd') / str(stage_fd) / 'profile/Default/Preferences'
    try:
        with pref.open('rb') as stream:
            raw = stream.read(MAX_MANAGED_BYTES + 1)
        if len(raw) > MAX_MANAGED_BYTES:
            echo('Large Chromium Preferences left intact. Check download and Save As folders before use.')
            return
        changed = launch.download_preferences(raw, launch.paths().DOWNLOADS)
    except (OSError, ValueError):
        return
    if changed != raw:
        pref.write_bytes(changed)


def rename_new(src, dst, *, src_dir_fd, dst_dir_fd):
    import om_manage
    om_manage._renameat2(src_dir_fd, src, f'/proc/self/fd/{dst_dir_fd}/{dst}', om_manage._RENAME_NOREPLACE)


def place_live(stage, unpacked, stopped) -> int:
    """The verified import in place of the live profile and session. The current ones move to a dated
    rollback folder beside them and the current credential beside the new one; every step is a rename,
    and a failure undoes the renames done so far."""
    owner = uidgid()
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    restore_download_folders(stage['fd'])
    profile = pathlib.Path('/proc/self/fd') / str(stage['fd']) / 'profile'
    marker = dict(launch.read_marker(profile), restore_generation=uuid.uuid4().hex)
    (profile / launch.MARKER).write_text(json.dumps(marker))
    os.mkdir('session/cache', 0o700, dir_fd=stage['fd'])
    chown_tree(stage['fd'], owner)
    cred = browser.paths().CREDENTIAL_FILE
    etc_fd = os.open(root_dir(cred.parent), DIR)
    new_cred = cred.parent / ('.' + cred.name + '.restore-' + stage['name'][-12:])
    try:
        encrypt_credential(unpacked['secret'], new_cred)
    except BaseException:
        os.close(etc_fd)
        raise
    data_fd = stage['parent']
    profiles_fd = rollback_fd = None
    moves = []

    def move(src_fd, src, dst_fd, dst, label):
        rename_new(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        moves.append((src_fd, src, dst_fd, dst, label))
        if stopped:
            raise InterruptedError('Stopped during browser restore')
    try:
        profiles_fd = os.open(launch.paths().PROFILE.parent.name, DIR, dir_fd=data_fd)
        if os.fstat(profiles_fd).st_uid != owner[0]:
            raise Refused(str(launch.paths().PROFILE.parent) + ' is not ' + launch.OWNER + '\'s; nothing was restored.')
        if problems := live_problems():
            raise Refused('; '.join(problems))
        if stopped:
            raise InterruptedError('Stopped before browser restore')
        rollback_fd, rollback = rollback_folder(data_fd, stamp, owner, etc_fd, cred.name)
        if _exists(profiles_fd, launch.paths().PROFILE.name):
            move(profiles_fd, launch.paths().PROFILE.name, rollback_fd, 'profile', 'the previous profile')
        if _exists(data_fd, launch.paths().SESSION.name):
            move(data_fd, launch.paths().SESSION.name, rollback_fd, 'session', 'the previous session')
        move(stage['fd'], 'profile', profiles_fd, launch.paths().PROFILE.name, 'the restored profile')
        move(stage['fd'], 'session', data_fd, launch.paths().SESSION.name, 'the restored session')
        kept_cred = None
        if _exists(etc_fd, cred.name):
            kept_cred = cred.name + '.before-restore-' + rollback.name
            move(etc_fd, cred.name, etc_fd, kept_cred, 'the previous credential')
        move(etc_fd, new_cred.name, etc_fd, cred.name, 'the new credential')
    except BaseException as e:
        left = undo(moves)
        with contextlib.suppress(OSError):
            new_cred.unlink()
        for fd in (profiles_fd, rollback_fd, etc_fd):
            if fd is not None:
                os.close(fd)
        with contextlib.suppress(OSError, Refused):
            record({'kind': 'restore', 'result': 'failed' if not left else 'incomplete', 'reason': type(e).__name__})
        if left:
            # Not a refusal: the live state is not what it was.
            raise ValueError('The restore stopped (' + type(e).__name__ + ') and could not put back: ' + '; '.join(left)
                             + '. Nothing was deleted; inspect ' + str(launch.paths().DATA) + ' and ' + str(cred.parent) + '.') \
                from e
        if isinstance(e, Refused):
            raise
        raise Refused('The restore stopped (' + type(e).__name__ + ': ' + str(e)[:200] + '); everything it moved is back '
                      'where it was. Nothing was restored.') from e
    for fd in (profiles_fd, rollback_fd, etc_fd):
        os.close(fd)
    os.sync()
    record({'kind': 'restore', 'result': 'restored', 'rollback': str(rollback), 'sha256': unpacked['sha256'],
            'created_at': unpacked['manifest']['created_at'],
            'credential_kept': str(cred.parent / kept_cred) if kept_cred else None})
    echo('✓ Restored the backup of ' + unpacked['manifest']['created_at'] + '. The previous profile and session are kept in '
         + str(rollback) + (', the previous credential in ' + str(cred.parent / kept_cred) if kept_cred else '')
         + '; nothing was deleted.')
    steps = restart_steps()
    echo('Start it when you are ready: ' + (steps if browser.profile_state() == 'ce' and browser.installable() else
                                            instances.prose('sudo omctl host browser setup apply, then ') + steps)
         + '. Sites may still ask you to sign in again.')
    return 0


def _exists(dir_fd, name) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def rollback_folder(data_fd, stamp, owner, etc_fd, credential) -> tuple:
    """DATA/restore-rollback/<time>: the owner's, new, made relative to DATA without following a link."""
    with contextlib.suppress(FileExistsError):
        os.mkdir('restore-rollback', 0o700, dir_fd=data_fd)
    parent = os.open('restore-rollback', DIR, dir_fd=data_fd)
    try:
        st = os.fstat(parent)
        if st.st_uid not in (owner[0], os.geteuid()):
            raise Refused(str(launch.paths().DATA / 'restore-rollback') + ' is not ' + launch.OWNER + '\'s; nothing was restored.')
        os.fchown(parent, *owner)
        name, n = stamp, 1
        while _exists(parent, name) or _exists(etc_fd, credential + '.before-restore-' + name):
            n += 1
            name = stamp + '-' + str(n)
        os.mkdir(name, 0o700, dir_fd=parent)
        fd = os.open(name, DIR, dir_fd=parent)
        os.fchown(fd, *owner)
    finally:
        os.close(parent)
    return fd, launch.paths().DATA / 'restore-rollback' / name


def undo(moves) -> list:
    """Every rename done so far, reversed; what could not be put back, said in words."""
    left = []
    for src_fd, src, dst_fd, dst, label in reversed(moves):
        try:
            rename_new(dst, src, src_dir_fd=dst_fd, dst_dir_fd=src_fd)
        except OSError as e:
            left.append(label + ' is at ' + dst + ', not ' + src + ' (' + (e.strerror or type(e).__name__) + ')')
    return left


# ---------- status ----------

def restore_rollbacks() -> list:
    folder = launch.paths().DATA / 'restore-rollback'
    with contextlib.suppress(OSError):
        return sorted(str(p) for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
    return []


def preservation_status() -> dict:
    """For `omctl host browser status`: the upgrade rollback copy, the folders live restores moved
    aside, and (as root) the last backup and whether a transport key waits."""
    out = {'upgrade_rollback': launch.rollback_status(), 'restore_rollbacks': restore_rollbacks()}
    if os.geteuid() != 0:
        out.update(last_backup='not-inspectable', transport_key='not-inspectable')
        return out
    last = last_record('backup')
    if last and last.get('target') == 'repository':
        try:
            if last.get('repo') != state_settings()['state_repo'] or last.get('branch') != paths().BRANCH:
                last = None
        except Refused:
            last = None
    out['last_backup'] = {k: last.get(k) for k in ('result', 'path', 'bytes', 'sha256', 'created_at', 'at')} if last else None
    try:
        out['transport_key'] = 'prepared' if (transport_dir() / 'transport.json').exists() else 'none'
    except OSError:
        out['transport_key'] = 'unknown'
    return out


# ---------- entry ----------

def parser():
    ap = argparse.ArgumentParser(prog='omctl host browser', description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='action', required=True)
    b = sub.add_parser('backup')
    b.add_argument('dest', metavar='DEST', nargs='?')
    r = sub.add_parser('restore')
    r.add_argument('--payload', metavar='NAME')
    r.add_argument('--import-prepare', action='store_true', dest='import_prepare')
    r.add_argument('--import', dest='import_file', metavar='FILE')
    r.add_argument('--target', choices=('scratch', 'live'))
    return ap


def _main(argv=None) -> int:
    from om_core import take_apply
    argv, do_apply = take_apply(list(sys.argv[1:] if argv is None else argv))
    a = parser().parse_args(argv)
    # Root: the credential, the recipient and the transport key are root's alone.
    try:
        require_host(DEV_HOST)
    except ValueError as e:
        raise Refused(str(e)) from None
    if a.action == 'backup':
        with launch.placement_lock(Refused):
            return backup_main(a.dest, do_apply)
    if a.import_prepare:
        if a.import_file or a.target or a.payload:
            raise Refused('--import-prepare takes no --import, --target or --payload.')
        return import_prepare()
    if a.import_file:
        if a.payload:
            raise Refused('--payload chooses what the workstation step re-encrypts; --import takes its result.')
        if not a.target:
            raise Refused('--import needs --target scratch (a root-only scratch folder). Importing into the live '
                          'browser (--target live) is switched off until #398 is fixed.')
        if a.target == 'live':
            raise Refused('Importing a backup into the live browser (--target live) is switched off until #398 is '
                          'fixed. Use --target scratch to decrypt and verify the backup in a root-only scratch '
                          'folder; nothing was changed and the transport key was not touched.')
        return restore_import(a.import_file, a.target, do_apply)
    if a.target:
        raise Refused('--target belongs to --import FILE.')
    return repository_restore(a.payload, do_apply)


def main(argv=None) -> int:
    try:
        instance, rest = instances.from_argv(list(sys.argv[1:] if argv is None else argv))
    except instances.UnknownInstance as error:
        raise Refused(str(error)) from None
    with instances.selected(instance):
        return _main(rest)
