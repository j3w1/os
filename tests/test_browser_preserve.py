"""OM Browser backup and restore (om_browser_preserve), mocked: a fake profile and session in a temporary
folder, real age, zstd and tar, and every root-only path, unit and credential patched.

What must hold: a plan publishes nothing; a backup is refused without a recipient or with a DEST that is
not the owner's to choose; the browser is stopped for the copy and started again, also after a failure;
nothing unencrypted reaches the disk and the key store secret appears in no command line, environment,
output, manifest or record; a restore decrypts only with the one-use transport key, verifies before it
places anything, refuses a running browser, a wrong key, a malformed archive or a missing marker without
changing anything, keeps the previous profile in a rollback folder and destroys the transport key after
use. Nothing of this machine is read.
"""
import contextlib
import fcntl
import functools
import hashlib
import io
import json
import os
import pathlib
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
import om_browser as B
import om_browser_launch as L
import om_browser_preserve as P
import om_hermes_paths as hp
import om_hermes_preserve as pr
import om_manage
from om_browser_ui import settings as ui_settings
import test_hermes_preserve as hermes_tests
from omctl import model

AGE = all(shutil.which(t) for t in ('age', 'age-keygen', 'zstd'))
#: The real checks and systemd-creds calls, kept before any test patches the seams.
WORKER_WRITABLE = P.worker_writable
READ_SECRET, ENCRYPT_CREDENTIAL = P.read_secret, P.encrypt_credential
UNIT_RUNNING = P.unit_running
#: The environment age and zstd run in, pinned here, never read from the code under test (DELTAB-15): an inherited
#: environment (the owner's or root's) must fail the tests that compare against it.
TOOL_ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
#: While a list, every path this process opens for writing, however it opens it (os.open, open, io.open, pathlib):
#: an audit hook sees them all, also a file written and removed again before a scan could find it. A descriptor
#: opened again (the pipes to age and zstd) is no new place on disk, and its own open was seen.
WRITES = None
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _audit(event, args):
    if event == 'open' and WRITES is not None and isinstance(args[0], (str, bytes, os.PathLike)):
        path, mode, flags = args
        if (isinstance(mode, str) and set(mode) & set('wax+')) or (isinstance(flags, int) and flags & WRITING):
            WRITES.append(os.fsdecode(path))


sys.addaudithook(_audit)
#: Every unit a live restore needs stopped: what writes the profile, the session and the credential, the controller,
#: and the two sockets that start the controller on any connection (HOST-1).
HELD = (B.BROWSER_UNIT, B.SESSION_UNIT, B.DISPLAY_UNIT, 'om-browser-controller.service', 'om-browser-controller.socket',
        'om-browser-ui.socket', 'om-browser-ui-tls.socket', 'om-browser-tls.socket', 'om-browser-tls.service',
        'om-browser-tls-renew.service', 'om-browser-tls-renew.timer')
SECRET = b'SENTINEL-UNLOCK-SECRET-4b9d0e'
COOKIE = 'COOKIE-PLAINTEXT-7f3a'

#: Programs standing in for dbus-daemon, gnome-keyring-daemon and busctl in the keyring check: the
#: keyring "unlocks" when the password on stdin hashes to what the keyring file names.
FAKE_BUS = r'''#!PYTHON -I
import os, re, sys, time
config = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--config-file=')][0]
path = re.search(r'<listen>unix:path=([^<]*)</listen>', open(config).read()).group(1)
sys.stdout.write('unix:path=' + path + ',guid=fake\n')
sys.stdout.flush()
while True:
    time.sleep(1)
'''
FAKE_KEYRING = r'''#!PYTHON -I
import hashlib, os, sys, time
password = sys.stdin.buffer.read()
ring = open(os.path.join(os.environ['XDG_DATA_HOME'], 'keyrings', 'login.keyring')).read()
ok = ('sha256=' + hashlib.sha256(password).hexdigest()) in ring
open(os.path.join(os.environ['HOME'], 'locked'), 'w').write('false' if ok else 'true')
open(os.path.join(os.environ['HOME'], 'argv'), 'w').write(' '.join(sys.argv))
while True:
    time.sleep(1)
'''
FAKE_BUSCTL = r'''#!PYTHON -I
import os, sys
address = [a for a in sys.argv if a.startswith('--address=')][0].split('unix:path=', 1)[1].split(',')[0]
state = os.path.join(os.path.dirname(address), 'locked')
if not os.path.exists(state):
    print('Call failed: The name is not activatable (ServiceUnknown)')
    sys.exit(1)
if 'ReadAlias' in sys.argv:
    print('o "/org/freedesktop/secrets/collection/login"')
elif 'get-property' in sys.argv:
    print('b ' + open(state).read().strip())
'''


def program(path, text):
    path.write_text(text.replace('PYTHON', sys.executable))
    path.chmod(0o755)
    return path


def keygen(folder, name):
    key = folder / (name + '.key')
    subprocess.run([*hp.classic_age_keygen(), '-o', str(key)], capture_output=True, check=True)
    key.chmod(0o600)
    return key, subprocess.run(['age-keygen', '-y', str(key)], capture_output=True, text=True, check=True).stdout.strip()


@functools.cache
def _owner_key_material():
    """Immutable synthetic identity; subprocesses have exited before any test gets a copy."""
    with tempfile.TemporaryDirectory() as folder:
        key, recipient = keygen(pathlib.Path(folder), 'owner')
        return key.read_text(), recipient


def owner_key(folder):
    material, recipient = _owner_key_material()
    key = folder / 'owner.key'
    key.write_text(material)
    key.chmod(0o600)
    return key, recipient


def decrypt(path, identity) -> bytes:
    plain = subprocess.run(['age', '-d', '-i', str(identity), str(path)], capture_output=True, check=True).stdout
    return subprocess.run(['zstd', '-q', '-d', '-c'], input=plain, capture_output=True, check=True).stdout


def encrypt(data: bytes, recipient, compress=True) -> bytes:
    if compress:
        data = subprocess.run(['zstd', '-q', '-c'], input=data, capture_output=True, check=True).stdout
    return subprocess.run(['age', '-r', recipient], input=data, capture_output=True, check=True).stdout


def tar_bytes(members) -> bytes:
    """A tar of (name, bytes | None for a folder | ('link', target))."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w', format=tarfile.PAX_FORMAT) as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif isinstance(data, tuple):
                info.type, info.linkname = tarfile.SYMTYPE, data[1]
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class Machine:
    """Every path om_browser_preserve touches, in one temporary folder; units, credential and owner patched."""

    def __init__(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.t.name)
        r = self.root
        self.home = r / 'home'
        self.bin = r / 'bin'
        self.bin.mkdir()
        self.paths = {L: dict(HOME=self.home, RUNTIME=r / 'run', DATA=self.home / '.local/share/om-browser',
                              PROFILE=self.home / '.local/share/om-browser/profiles/j3w1',
                              SESSION=self.home / '.local/share/om-browser/session',
                              STATE=self.home / '.local/state/om-browser', DOWNLOADS=self.home / 'Downloads/om-browser',
                              DBUS_DAEMON=self.bin / 'dbus-daemon', KEYRING_DAEMON=self.bin / 'gnome-keyring-daemon',
                              BUSCTL=self.bin / 'busctl', CHROMIUM=self.bin / 'chromium', PROC=r / 'proc'),
                      P: dict(STATE=r / 'var/lib/om/browser'),
                      B: dict(CREDENTIAL_FILE=r / 'etc/om/browser/keyring.cred')}
        self.units = {B.BROWSER_UNIT: True, B.SESSION_UNIT: True}
        self.events = []
        self.spawned = []
        self.recipient = None
        self.settings = {}
        (r / 'run').mkdir()
        (r / 'proc').mkdir()
        (r / 'proc/self').symlink_to('/proc/self')   # the observer's own procfs: a complete view

    def __enter__(self):
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        for module, values in self.paths.items():
            for name, value in values.items():
                e(patch.object(module, name, value))
        ids = (os.getuid(), os.getgid())
        e(patch.object(P, 'uidgid', return_value=ids))
        e(patch.object(B, 'uidgid', return_value=ids))
        e(patch.object(P, 'require_host'))
        e(patch.object(P.os, 'sync'))
        e(patch.object(P, 'worker_writable', return_value=False))
        # The fixture's SingletonLock names this host and a pid: never ask the machine whether that pid lives.
        e(patch.object(L, '_pid_alive', return_value=False))
        # The temporary folder is a scratch zone: tests may write DEST there, the command line never.
        e(patch.object(P, 'ALLOW_SCRATCH', True))
        e(patch.object(P, 'unit_running', side_effect=lambda name: self.units.get(name, False)))
        e(patch.object(P, 'systemctl', side_effect=self.systemctl))
        e(patch.object(P, 'read_secret', side_effect=self.read_secret))
        e(patch.object(P, 'encrypt_credential', side_effect=self.encrypt_credential))
        e(patch.object(P, 'om_version', return_value='4.4.0'))
        e(patch.object(P, 'installed_chromium', return_value=(154, 0, 8037, 97)))
        # Restore guidance reads viewer settings too: never this machine's /etc file.
        e(patch.object(ui_settings, 'PATH', self.root / 'etc/om/browser-ui.json'))
        e(patch.object(ui_settings, 'OWNER_UID', os.getuid()))
        e(patch.object(hp, 'read_settings', side_effect=lambda repos=None: dict(hp.SETTINGS_DEFAULT, **dict(
            {'state_repo': 'j3w1/private-state', **self.settings}, age_recipient=self.recipient or ''))))
        e(patch.object(om_manage, 'confirm', side_effect=lambda message, phrase: self.events.append(('confirm', phrase))))
        real_popen, real_run = subprocess.Popen, subprocess.run

        # None stands for an inherited environment, so a test can tell it from one built from nothing.
        def popen(args, *a, **kw):
            self.spawned.append((list(map(str, args)), None if kw.get('env') is None else dict(kw['env'])))
            return real_popen(args, *a, **kw)

        def run(args, *a, **kw):
            self.spawned.append((list(map(str, args)), None if kw.get('env') is None else dict(kw['env'])))
            return real_run(args, *a, **kw)
        e(patch.object(P.subprocess, 'Popen', side_effect=popen))
        e(patch.object(P.subprocess, 'run', side_effect=run))
        return self

    def __exit__(self, *exc):
        self.stack.close()
        self.t.cleanup()

    # the patched seams
    def systemctl(self, *args, timeout=None):
        self.events.append(('systemctl',) + args)
        if args[0] in ('stop', 'start'):
            self.units[args[1]] = args[0] == 'start'

    def read_secret(self):
        self.events.append(('read_secret',))
        return SECRET

    def encrypt_credential(self, secret, dest):
        self.events.append(('encrypt_credential', str(dest)))
        dest.write_text('FAKE-CRED sha256=' + hashlib.sha256(secret).hexdigest() + '\n')
        dest.chmod(0o600)

    # fixtures
    def owner_key(self):
        key, self.recipient = owner_key(self.root)
        return key

    def browser(self, marker=True, secret=SECRET):
        """A CE profile that ran Chromium 154, its session with a login keyring, and the credential."""
        p = L.PROFILE
        p.mkdir(parents=True)
        files = {'Local State': json.dumps({'profile': {'info_cache': {'Default': {'name': 'j3w1'}}}}),
                 'Last Version': '154.0.8037.97', 'Default/Cookies': COOKIE, 'Default/Preferences': '{}',
                 'Default/Sessions/Session_1': 'tabs', 'Default/Cache/Cache_Data/data_0': 'http cache',
                 'Default/Local Storage/leveldb/LOCK': '', '.org.chromium.Chromium.x1': 'half',
                 'Crashpad/pending/a.dmp': 'dump'}
        if marker:
            files[L.MARKER] = json.dumps({'schema': 1, 'kind': 'ce-browser-profile', 'profile': 'j3w1'})
        for rel, text in files.items():
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text(text)
        (p / 'SingletonLock').symlink_to(socket.gethostname() + '-999999')
        s = L.SESSION
        for rel, text in {'data/keyrings/login.keyring': 'FAKE-KEYRING sha256=' + hashlib.sha256(secret).hexdigest(),
                          'data/pki/nssdb/cert9.db': 'nss', 'config/chromium/Crash Reports/settings.dat': 'crash',
                          'cache/mesa/x': 'mesa'}.items():
            (s / rel).parent.mkdir(parents=True, exist_ok=True)
            (s / rel).write_text(text)
        for folder in (L.STATE, L.DOWNLOADS):
            folder.mkdir(parents=True)
        cred = B.CREDENTIAL_FILE
        cred.parent.mkdir(parents=True, mode=0o700)
        cred.write_text('OLD-CRED\n')
        cred.chmod(0o600)
        return p

    def fakes(self):
        program(L.DBUS_DAEMON, FAKE_BUS)
        program(L.KEYRING_DAEMON, FAKE_KEYRING)
        program(L.BUSCTL, FAKE_BUSCTL)

    def dest_dir(self):
        d = self.root / 'backups'
        d.mkdir(exist_ok=True)
        return d

    def workstation_probe(self, backup, identity, recipient) -> pathlib.Path:
        """What Export-BrowserRestore.ps1 does on laptop-1: decrypt with the owner's identity, re-encrypt
        at once to the transport recipient (here in memory), and write the file to copy back."""
        plain = subprocess.run(['age', '-d', '-i', str(identity), str(backup)], capture_output=True, check=True).stdout
        out = self.home / ('browser-import-' + os.urandom(3).hex() + '.age')
        out.write_bytes(subprocess.run(['age', '-r', recipient], input=plain, capture_output=True, check=True).stdout)
        return out


def run_main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = P.main(list(argv))
    return code, out.getvalue() + err.getvalue()


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the backup tests')
class BackupTests(unittest.TestCase):
    def setUp(self):
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.key = self.m.owner_key()
        self.m.browser()
        self.dest = self.m.dest_dir() / 'om-browser.tar.zst.age'

    def backup(self, *extra):
        return run_main('backup', str(self.dest), *extra)

    def members(self):
        with tarfile.open(fileobj=io.BytesIO(decrypt(self.dest, self.key)), mode='r') as tar:
            return {i.name: (tar.extractfile(i).read() if i.isreg() else None) for i in tar.getmembers()}

    def test_the_plan_says_what_is_captured_and_changes_nothing(self):
        code, out = self.backup()
        self.assertEqual(code, 0)
        for words in ('OM Browser BACKUP PLAN', str(L.PROFILE), 'unlock secret', self.m.recipient,
                      'stopped gracefully for the copy', 'started again afterwards', 'No changes made', 'caches 2'):
            self.assertIn(words, out)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.m.events, [], 'no unit touched, no secret read')
        self.m.units[B.BROWSER_UNIT] = False
        self.assertIn('stopped: it stays stopped', self.backup()[1])

    def test_a_backup_needs_a_recipient_and_says_how_to_set_it(self):
        self.m.recipient = None
        with self.assertRaises(P.Refused) as e:
            self.backup('apply')
        self.assertIn('age_recipient in /etc/om/hermes.json', str(e.exception))
        self.assertIn('Nothing was backed up', str(e.exception))
        self.assertEqual(self.m.events, [])

    def test_a_dest_that_is_not_the_owners_to_choose_is_refused(self):
        existing = self.m.dest_dir() / 'old.age'
        existing.write_text('x')
        (self.m.dest_dir() / 'half.age.part').write_text('x')
        cases = {'inside the profile': L.PROFILE / 'b.age', 'inside the browser tree': L.DATA / 'b.age',
                 'downloads': L.DOWNLOADS / 'b.age', 'root state': P.STATE / 'b.age', 'an existing file': existing,
                 'an interrupted one': self.m.dest_dir() / 'half.age', 'a missing folder': self.m.root / 'nope/b.age',
                 'a folder name': str(self.m.dest_dir()) + '/'}
        P.STATE.mkdir(parents=True)
        linked = self.m.root / 'linked'
        linked.symlink_to(self.m.dest_dir())
        shared = self.m.root / 'shared'
        shared.mkdir()
        shared.chmod(0o777)
        cases.update({'a linked folder': linked / 'b.age', 'a folder others can write': shared / 'b.age'})
        for name, dest in cases.items():
            with self.subTest(name), self.assertRaises(P.Refused):
                run_main('backup', str(dest), 'apply')
        # /run is memory: refused by its name, without opening or resolving this machine's /run.
        here = self.m.dest_dir()
        fd = os.open(here, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        with patch.object(P, 'open_dest_parent', return_value=(os.dup(fd), os.fstat(fd))), \
                patch.object(P.os.path, 'realpath', os.path.normpath), \
                self.assertRaisesRegex(P.Refused, 'memory, gone at the next boot'):
            run_main('backup', '/run/b.age', 'apply')
        with patch.object(P, 'ALLOW_SCRATCH', False):
            with patch.object(P, 'SCRATCH_ZONES', (str(self.m.root),)), self.assertRaisesRegex(P.Refused, 'temporary folder'):
                run_main('backup', str(self.dest), 'apply')
            with patch.object(P, 'worker_writable', return_value=True), patch.object(P, 'SCRATCH_ZONES', ()), \
                 self.assertRaisesRegex(P.Refused, 'coding workers'):
                run_main('backup', str(self.dest), 'apply')
            with patch.object(P, 'SCRATCH_ZONES', ()):
                self.assertEqual(run_main('backup', str(self.dest))[0], 0, 'elsewhere it plans')
        self.assertEqual(self.m.events, [], 'every refusal comes before anything is stopped or read')

    def test_worker_writable_folders_come_from_the_registry_and_the_host_convention(self):
        import om_core
        cfg = {'repos': ['os'], 'writable_profiles': ['.config/gh']}
        with patch.object(om_core, 'config', return_value=cfg):
            for rel, expected in (('worktrees/os/x.age', True), ('dev/os/x.age', True),
                                  ('.config/gh/x.age', True), ('evidence/a/x.age', True), ('archive/x.age', True),
                                  ('.cache/om/tasks/x.age', True), ('backups/x.age', False)):
                with self.subTest(rel):
                    self.assertEqual(WORKER_WRITABLE(self.m.home / rel), expected)
            for rel in ('.orca','.local/share/pki','.local/state/om/orca-bin'):
                with self.subTest(retained_runtime=rel):
                    self.assertTrue(WORKER_WRITABLE(self.m.home/rel/'x.age'),
                                    'retiring Orca confinement must not widen backup admission')
        with patch.object(om_core, 'config', side_effect=OSError):
            self.assertTrue(WORKER_WRITABLE(self.m.home / 'worktrees/x.age'), 'the host convention without a registry')

    def test_a14_backup_holds_shared_lock_through_restart(self):
        def systemctl(*args, **kw):
            if args[0] == 'start':
                fd = os.open(L.RUNTIME, os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            self.m.systemctl(*args, **kw)

        with patch.object(P, 'systemctl', side_effect=systemctl):
            self.assertEqual(self.backup('apply')[0], 0)
        self.assertIn(('systemctl', 'start', B.BROWSER_UNIT), self.m.events)
        self.assertTrue(self.m.units[B.BROWSER_UNIT])

    def test_the_browser_is_stopped_for_the_copy_and_started_again(self):
        real = P.stream_backup

        def stream(*a):
            self.m.events.append(('stream', self.m.units[B.BROWSER_UNIT]))
            return real(*a)
        with patch.object(P, 'stream_backup', stream):
            code, out = self.backup('apply')
        self.assertEqual(code, 0)
        self.assertEqual([e for e in self.m.events if e[0] in ('systemctl', 'stream')],
                         [('systemctl', 'stop', B.BROWSER_UNIT), ('stream', False), ('systemctl', 'start', B.BROWSER_UNIT)])
        self.assertTrue(self.m.units[B.BROWSER_UNIT])
        self.assertTrue(self.dest.is_file())
        self.assertFalse(pathlib.Path(str(self.dest) + '.part').exists())
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o600)
        self.assertTrue(self.dest.read_bytes().startswith(b'age-encryption.org/v1'))
        digest = hashlib.sha256(self.dest.read_bytes()).hexdigest()
        self.assertIn('SHA-256 ' + digest, out)
        row = json.loads(P.records().read_text().splitlines()[-1])
        self.assertEqual((row['kind'], row['result'], row['sha256'], row['bytes']),
                         ('backup', 'written', digest, self.dest.stat().st_size))

    def test_a_stopped_browser_stays_stopped(self):
        self.m.units[B.BROWSER_UNIT] = False
        self.assertEqual(self.backup('apply')[0], 0)
        self.assertFalse([e for e in self.m.events if e[0] == 'systemctl'])

    def test_a_failure_starts_the_browser_again_and_leaves_no_file(self):
        for failure in ('changed', 'interrupt', 'age'):
            with self.subTest(failure):
                self.m.events.clear()
                self.m.units[B.BROWSER_UNIT] = True
                real_survey, real_stream = P.survey, P.stream_backup
                calls = []

                def survey(roots):
                    out = real_survey(roots)
                    calls.append(1)
                    if failure == 'changed' and len(calls) == 2:
                        (L.PROFILE / 'Default/Cookies').write_text(COOKIE + ' and more')
                    return out

                def stream(*a):
                    if failure == 'interrupt':
                        raise KeyboardInterrupt
                    if failure == 'age':
                        return real_stream(*a[:4], 'age1notarecipient')
                    return real_stream(*a)
                expected = {'changed': (P.Refused, 'changed while it was backed up'),
                            'interrupt': (KeyboardInterrupt, ''), 'age': (P.Refused, 'could not be written: age')}[failure]
                with patch.object(P, 'survey', survey), patch.object(P, 'stream_backup', stream), \
                     self.assertRaisesRegex(*expected):
                    self.backup('apply')
                self.assertEqual(self.m.events[-1], ('systemctl', 'start', B.BROWSER_UNIT))
                self.assertTrue(self.m.units[B.BROWSER_UNIT])
                self.assertEqual(sorted(p.name for p in self.dest.parent.iterdir()), [], 'no DEST and no DEST.part')
                self.assertEqual(json.loads(P.records().read_text().splitlines()[-1])['result'], 'failed')
                (L.PROFILE / 'Default/Cookies').write_text(COOKIE)

    def test_a_dest_that_appears_meanwhile_is_kept_apart_as_an_error_not_a_refusal(self):
        """REL-8: the encrypted backup was written and stays as DEST.part; that is not "nothing changed"."""
        real = P.stream_backup

        def stream(*a):
            out = real(*a)
            self.dest.write_text('someone else')          # DEST appears while the backup is written
            return out
        with patch.object(P, 'stream_backup', stream), self.assertRaisesRegex(ValueError, 'appeared while') as e:
            self.backup('apply')
        self.assertNotIsInstance(e.exception, model.Refused)
        self.assertEqual(self.dest.read_text(), 'someone else', 'never replaced')
        self.assertTrue(pathlib.Path(str(self.dest) + '.part').is_file(), 'the backup is kept as DEST.part')

    def rewrite_in_place(self, path):
        """The same number of bytes, in the same inode, with a newer modification time."""
        st = os.stat(path)
        with open(path, 'r+b') as f:
            f.write(b'Z' * st.st_size)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))

    def test_a_same_size_rewrite_during_the_stream_fails_the_backup(self):
        """HOST-T3: inode and size alone miss an in-place rewrite of the same length (SQLite pages do that)."""
        cookies = L.PROFILE / 'Default/Cookies'
        real_walk, real_addfile = L.walk_state, tarfile.TarFile.addfile

        def walk_then_rewrite(top, root):
            for item in real_walk(top, root):
                if item[0][-1:] == ('Cookies',):
                    self.rewrite_in_place(cookies)      # after the stream's own stat, before it opens the file
                yield item

        def rewrite_while_read(tar, info, fileobj=None):
            if info.name == 'profile/Default/Cookies':
                self.rewrite_in_place(cookies)          # after the open, while the archive reads it
            return real_addfile(tar, info, fileobj)
        for name, seam in (('before the open', patch.object(L, 'walk_state', walk_then_rewrite)),
                           ('while reading', patch.object(tarfile.TarFile, 'addfile', rewrite_while_read))):
            with self.subTest(name):
                cookies.write_text(COOKIE)
                self.m.units[B.BROWSER_UNIT] = True
                with seam, self.assertRaisesRegex(P.Refused, 'changed while the backup read it'):
                    self.backup('apply')
                self.assertFalse(self.dest.exists())
                self.assertEqual(self.m.events[-1], ('systemctl', 'start', B.BROWSER_UNIT))

    def test_a_stop_that_fails_is_still_followed_by_a_start_and_a_failed_start_is_only_reported(self):
        def failing(verb):
            def systemctl(*args, timeout=None):
                self.m.events.append(('systemctl',) + args)
                if args[0] == verb:
                    raise subprocess.CalledProcessError(1, ['systemctl', *args])
            return systemctl
        with patch.object(P, 'systemctl', side_effect=failing('stop')), self.assertRaises(subprocess.CalledProcessError):
            self.backup('apply')
        self.assertEqual(self.m.events[-1], ('systemctl', 'start', B.BROWSER_UNIT))
        self.assertFalse(self.dest.exists())
        self.m.events.clear()
        with patch.object(P, 'systemctl', side_effect=failing('start')):
            code, out = self.backup('apply')
        self.assertEqual(code, 0, 'the backup itself succeeded')
        self.assertIn('The browser did not start again', out)
        self.assertTrue(self.dest.is_file())

    def test_the_archive_holds_the_state_without_what_chromium_rebuilds(self):
        self.backup('apply')
        members = self.members()
        names = sorted(members)
        self.assertEqual(names[:2], ['keyring.secret', 'manifest.json'])
        with tarfile.open(fileobj=io.BytesIO(decrypt(self.dest, self.key)), mode='r') as tar:
            self.assertEqual([i.name for i in tar.getmembers()][:4], ['manifest.json', 'keyring.secret', 'profile',
                                                                     'profile/.ce-browser-profile'])
        self.assertEqual(members['keyring.secret'], SECRET, 'the secret travels only inside the encrypted archive')
        self.assertEqual(members['profile/Default/Cookies'], COOKIE.encode())
        self.assertIn('session/data/keyrings/login.keyring', members)
        self.assertIn('session/data/pki/nssdb/cert9.db', members)
        for gone in ('Cache', 'LOCK', 'Singleton', 'Crash', 'Crashpad', '.org.chromium', 'session/cache', '.dmp'):
            self.assertFalse([n for n in names if gone in n], gone)
        m = json.loads(members['manifest.json'])
        self.assertEqual((m['kind'], m['schema'], m['ce_version'], m['chromium_last_version'], m['profile_name'],
                          m['keyrings'], m['keyring_secret']),
                         (P.KIND, 1, '4.4.0', '154.0.8037.97', 'j3w1', ['login.keyring'], True))
        files = [n for n, data in members.items() if data is not None and n.split('/')[0] in P.TOPS]
        self.assertEqual(m['files'], len(files))
        self.assertEqual(m['bytes'], sum(len(members[n]) for n in files))
        self.assertEqual({k: v['files'] for k, v in m['excluded'].items() if v['files']},
                         {'caches': 2, 'locks': 2, 'crash-dumps': 2, 'temporary': 1})
        self.assertTrue(all(v['rule'] == L.EXCLUSIONS[k] for k, v in m['excluded'].items()))
        self.assertRegex(m['created_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertIsNone(P.manifest_problem(m))

    def test_nothing_unencrypted_reaches_the_disk_and_the_secret_is_nowhere_but_the_archive(self):
        self.m.spawned.clear()
        written, real_capture = [], P.capture_into

        def capture(*a, **kw):
            # Everything the capture opens for writing, even a file it removes again before the scan below.
            global WRITES
            WRITES = written
            try:
                return real_capture(*a, **kw)
            finally:
                WRITES = None
        with patch.object(P, 'capture_into', capture):
            code, out = self.backup('apply')
        self.assertEqual(code, 0)
        self.assertEqual(written, [self.dest.name + '.part'], 'the capture writes nothing but the encrypted .part')
        self.assertNotIn(SECRET.decode(), out)
        sources = (L.PROFILE, L.SESSION)
        for path in self.m.root.rglob('*'):
            if path.is_file() and not path.is_symlink() and not any(s in path.parents for s in sources):
                data = path.read_bytes()
                self.assertNotIn(SECRET, data, str(path))
                if path != self.m.root / 'owner.key':
                    self.assertNotIn(COOKIE.encode(), data, str(path))
        for argv, env in self.m.spawned:
            self.assertNotIn(SECRET.decode(), ' '.join(argv) + json.dumps(env))
            self.assertEqual(env, TOOL_ENV, argv[0] + ' runs in an environment built from nothing, never inherited')
        self.assertEqual({a[0].rsplit('/', 1)[-1] for a, _ in self.m.spawned}, {'age', 'zstd'})
        self.assertNotIn(SECRET.decode(), self.members()['manifest.json'].decode())

    def test_a_profile_held_by_another_chromium_is_refused_and_the_browser_comes_back(self):
        (L.PROFILE / 'SingletonLock').unlink()
        (L.PROFILE / 'SingletonLock').symlink_to('another-host-42')
        with self.assertRaisesRegex(P.Refused, 'Another Chromium'):
            self.backup('apply')
        self.assertEqual(self.m.events[-1], ('systemctl', 'start', B.BROWSER_UNIT))
        self.assertFalse(self.dest.exists())

    def test_without_a_om_profile_or_its_keyring_there_is_nothing_to_back_up(self):
        (L.SESSION / 'data/keyrings/login.keyring').unlink()
        with self.assertRaisesRegex(P.Refused, 'key store never ran'):
            self.backup()
        (L.PROFILE / L.MARKER).unlink()
        with self.assertRaisesRegex(P.Refused, 'no OM Browser profile'):
            self.backup()


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the restore tests')
class RestoreTests(unittest.TestCase):
    def test_restore_holds_all_viewer_transports_and_the_renewal_timer(self):
        self.assertEqual(P.HELD, HELD)
        for name in ('om-browser-ui-tls.socket', 'om-browser-tls.socket', 'om-browser-tls.service',
                     'om-browser-tls-renew.service', 'om-browser-tls-renew.timer'):
            self.assertIn(name, P.STOP_ALL.split(), 'restore guidance must prevent socket/timer reactivation')

    """Backup with the owner's recipient; the laptop-1 step re-encrypts to the transport key; import here."""

    def setUp(self):
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.key = self.m.owner_key()
        self.m.browser()
        self.backup = self.m.dest_dir() / 'om-browser.tar.zst.age'
        run_main('backup', str(self.backup), 'apply')
        self.m.events.clear()
        self.m.units = {B.BROWSER_UNIT: False, B.SESSION_UNIT: False}

    def prepare(self):
        code, out = run_main('restore', '--import-prepare')
        self.assertEqual(code, 0)
        return P.transport()['recipient'], out

    def imported(self):
        recipient, _ = self.prepare()
        return self.m.workstation_probe(self.backup, self.key, recipient)

    def scratch(self):
        root = P.scratch_root()
        return sorted(p.name for p in root.iterdir()) if root.is_dir() else []

    def run_live_import(self, path, *, do_apply=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = P.restore_import(str(path), 'live', do_apply)
        return code, out.getvalue()

    def _restore_preferences(self, content, *, scratch=False):
        pref = L.PROFILE / 'Default/Preferences'
        if content is None:
            pref.unlink()
        else:
            pref.write_bytes(content)
        self.backup = self.backup.with_name('preferences.tar.zst.age')
        self.assertEqual(run_main('backup', str(self.backup), 'apply')[0], 0)
        pref.write_bytes(b'{"later": true}')
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        if scratch:
            code, output = run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
        else:
            code, output = self.run_live_import(path)
        self.assertEqual(code, 0)
        self.assertNotIn('private-test-value', output)
        if scratch:
            self.assertTrue(pref.read_bytes() == b'{"later": true}')
            folder, = self.scratch()
            pref = P.scratch_root() / folder / 'profile/Default/Preferences'
        return pref.read_bytes() if pref.exists() else None

    def test_live_restore_relocates_only_the_two_previous_download_folders(self):
        def content(folder):
            return ('{ "download" : {"default_directory":' + json.dumps(str(folder)) +
                    '}, "savefile":{"type":1,"default_directory":' + json.dumps(str(folder / 'reports')) +
                    '}, "sentinel":"private-test-value", "untouched":' +
                    json.dumps(str(L.DOWNLOADS.with_name('ce-browser'))) + ' }\n').encode()
        actual = self._restore_preferences(content(L.DOWNLOADS.with_name('ce-browser')))
        self.assertTrue(actual == content(L.DOWNLOADS))

    def test_live_restore_preserves_current_preferences_byte_for_byte(self):
        raw = ('{ "download": { "default_directory": ' + json.dumps(str(L.DOWNLOADS)) +
               '}, "savefile":{"default_directory":"/another/place"} }\r\n').encode()
        self.assertTrue(self._restore_preferences(raw) == raw)

    def test_live_restore_tolerates_missing_preferences(self):
        self.assertIsNone(self._restore_preferences(None))

    def test_live_restore_keeps_unreadable_preferences(self):
        raw = b'{"private-test-value": "\xff"}'
        self.assertTrue(self._restore_preferences(raw) == raw)

    def test_scratch_restore_preserves_previous_download_folder(self):
        raw = json.dumps({'download': {'default_directory': str(L.DOWNLOADS.with_name('ce-browser'))}}).encode()
        self.assertTrue(self._restore_preferences(raw, scratch=True) == raw)

    def test_import_prepare_keeps_the_key_root_only_and_prints_only_its_recipient(self):
        recipient, out = self.prepare()
        folder = P.transport_dir()
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((folder / 'transport.key').stat().st_mode), 0o600)
        self.assertIn(recipient, out)
        self.assertNotIn('AGE-SECRET-KEY', out)
        self.assertIn('Export-BrowserRestore.ps1 -Recipient ' + recipient, out)
        self.assertIn('-Backup FILE', out)
        again, _ = self.prepare()
        self.assertNotEqual(again, recipient, 'a new key replaces the earlier one')

    def test_an_expired_or_missing_key_is_refused_and_destroyed(self):
        with self.assertRaisesRegex(P.Refused, 'No transport key'):
            run_main('restore', '--import', str(self.backup), '--target', 'scratch')
        self.prepare()
        meta = json.loads((P.transport_dir() / 'transport.json').read_text())
        meta['created'] -= P.TRANSPORT_TTL + 60
        (P.transport_dir() / 'transport.json').write_text(json.dumps(meta))
        with self.assertRaisesRegex(P.Refused, 'expired'):
            run_main('restore', '--import', str(self.backup), '--target', 'scratch')
        self.assertFalse((P.transport_dir() / 'transport.key').exists())

    def test_a_scratch_preview_verifies_and_keeps_nothing_but_the_key(self):
        self.m.fakes()
        path = self.imported()
        code, out = run_main('restore', '--import', str(path), '--target', 'scratch')
        self.assertEqual(code, 0)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertIn('Import SHA-256       ' + digest, out)
        for check in ('contents', 'marker', 'profile-name', 'keyring ', 'secret', 'keyring-unlocks', 'version'):
            self.assertRegex(out, '✓ ' + check, check)
        self.assertNotIn(SECRET.decode(), out)
        self.assertEqual(self.scratch(), [], 'a preview leaves no import behind')
        self.assertTrue((P.transport_dir() / 'transport.key').exists(), 'a preview keeps the key')

    def test_a_scratch_apply_keeps_the_verified_import_without_the_secret_and_destroys_the_key(self):
        path = self.imported()
        code, out = run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('· keyring-unlocks', out, 'not tested where gnome-keyring is missing')
        [kept] = self.scratch()
        folder = P.scratch_root() / kept
        self.assertEqual((folder / 'profile/Default/Cookies').read_text(), COOKIE)
        self.assertTrue((folder / 'session/data/keyrings/login.keyring').is_file())
        self.assertFalse(list(folder.rglob('keyring.secret')))
        for p in self.m.root.rglob('*'):
            if p.is_file() and not p.is_symlink():
                self.assertNotIn(SECRET, p.read_bytes(), str(p))
        self.assertFalse((P.transport_dir() / 'transport.key').exists())
        self.assertIn('Destroyed the transport key', out)
        self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE, 'the live profile is untouched')
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
        # The next scratch import replaces this one.
        path = self.imported()
        run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
        self.assertEqual(len(self.scratch()), 1)
        self.assertNotEqual(self.scratch(), [kept])

    def test_a14_live_import_needs_its_own_upgrade_copy(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        cookie = L.PROFILE / 'Default/Cookies'
        cookie.write_text('later session')
        versions = (154, 0, 8037, 97), (155, 0, 1, 1)
        with patch.object(L.os, 'sync'), patch.object(L, 'notify'), patch.object(L, 'log'):
            previous = pathlib.Path(L.upgrade_rollback(*versions)['path'])
            self.assertEqual((previous / 'profile/Default/Cookies').read_text(), 'later session')
            self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
            self.assertEqual(cookie.read_text(), COOKIE)
            with self.subTest(phase='failed copy'), patch.object(L, '_take_rollback', side_effect=OSError('full')):
                with self.assertRaises(L.Refusal):
                    L.upgrade_rollback(*versions)
            self.assertEqual((previous / 'profile/Default/Cookies').read_text(), 'later session')
            made = L.upgrade_rollback(*versions)
            self.assertTrue(made['taken'])
            self.assertEqual((pathlib.Path(made['path']) / 'profile/Default/Cookies').read_text(), COOKIE)
            self.assertFalse(previous.exists())
            self.assertFalse(L.upgrade_rollback(*versions)['taken'])

    def test_a14_import_replaces_even_a_generation_in_the_backup(self):
        (L.PROFILE / 'SingletonLock').unlink()
        self.assertEqual(run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')[0], 0)
        self.backup = self.backup.with_name('again.age')
        self.assertEqual(run_main('backup', str(self.backup), 'apply')[0], 0)
        path = self.imported()
        versions = (154, 0, 8037, 97), (155, 0, 1, 1)
        with patch.object(L, 'notify'), patch.object(L, 'log'):
            with patch.object(L.time, 'time', return_value=time.time() + 3600):
                L.upgrade_rollback(*versions)
            self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
            self.assertTrue(L.upgrade_rollback(*versions)['taken'])

    def test_a14_missing_runtime_preserves_key_and_profile(self):
        path = self.imported()
        L.RUNTIME.rmdir()
        with self.assertRaises(P.Refused):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertFalse(L.RUNTIME.exists())
        self.assertTrue((P.transport_dir() / 'transport.key').exists())
        self.assertFalse((L.DATA / 'restore-rollback').exists())

    def test_a14_killed_import_releases_lock_for_start(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()

        def abrupt_exit(*args):
            fd = os.open(L.RUNTIME, os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                signal.raise_signal(signal.SIGKILL)
            os._exit(2)

        pid = os.fork()
        if not pid:
            try:
                with patch.object(om_manage, 'confirm', side_effect=abrupt_exit):
                    run_main('restore', '--import', str(path), '--target', 'live', 'apply')
            finally:
                os._exit(3)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL)
        with patch.object(B, 'unit_names', return_value=[B.BROWSER_UNIT]), \
                patch.object(B, 'run') as start, patch.object(B, '_report_active', return_value=0):
            self.assertEqual(B.start(True), 0)
            start.assert_called_once()

    def test_a14_session_and_browser_units_retry_during_import(self):
        fd = os.open(L.RUNTIME, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(L, 'close_inherited'), patch.object(L, 'require_private_process_view'), \
                patch.object(L, '_main', new=lambda role: None), patch.object(L.asyncio, 'run', return_value=0) as run:
            for role in ('session', 'browser'):
                with self.subTest(role=role):
                    self.assertEqual(L.main([role]), L.EXIT_PROFILE_UNKNOWN)
            run.assert_not_called()

    def test_a14_import_excludes_another_import_and_backup(self):
        path = self.imported()
        fd = os.open(L.RUNTIME, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for args in (('backup', str(self.backup.with_name('parallel.age')), 'apply'),
                     ('restore', '--import', str(path), '--target', 'live', 'apply')):
            with self.subTest(action=args[0]), self.assertRaises(P.Refused):
                run_main(*args)
        self.assertTrue((P.transport_dir() / 'transport.key').exists())

    def test_a14_start_during_credential_preparation_cannot_start_old_session(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        attempted = []

        def encrypt(secret, dest):
            self.m.encrypt_credential(secret, dest)
            attempted.append(True)
            with self.assertRaises(B.Refused):
                B.start(True)

        with patch.object(P, 'encrypt_credential', side_effect=encrypt), \
                patch.object(B, 'unit_names', return_value=[B.BROWSER_UNIT]), \
                patch.object(B, 'profile_state', return_value='ce'), \
                patch.object(B, 'run') as start, patch.object(B, '_report_active', return_value=0):
            self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
            self.assertEqual(attempted, [True])
            start.assert_not_called()
            self.assertEqual(B.start(True), 0)
            start.assert_called_once()

    def _unanswered_session(self, fail_at):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        queries = []

        def capture(argv, **kwargs):
            if argv[-1] == B.SESSION_UNIT:
                queries.append(argv[-1])
                if len(queries) == fail_at:
                    return 127, 'TimeoutExpired'
            return 3, 'inactive'

        with patch.object(P, 'unit_running', UNIT_RUNNING), patch.object(P, 'capture', side_effect=capture), \
                self.assertRaisesRegex(P.Refused, B.SESSION_UNIT):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(len(queries), fail_at)
        self.assertEqual((P.transport_dir() / 'transport.key').exists(), fail_at == 1)
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
        self.assertFalse((L.DATA / 'restore-rollback').exists())
        self.assertFalse(list(L.DATA.glob('.restore-*')))

    def test_a14_unanswered_session_before_decryption(self):
        self._unanswered_session(1)

    def test_a14_unanswered_session_before_placement(self):
        self._unanswered_session(2)

    def test_a14_unanswered_session_after_credential_preparation(self):
        self._unanswered_session(3)

    def test_a14_unit_status_requires_a_conclusive_word(self):
        for code, out in ((4, 'inactive'), (3, 'failed'), (0, 'active'), (3, 'deactivating')):
            with self.subTest(state=out), patch.object(P, 'capture', return_value=(code, out)):
                self.assertEqual(UNIT_RUNNING(B.SESSION_UNIT), out in ('active', 'deactivating'))
        for out in ('', 'unknown', 'failed to connect', 'diagnostic\ninactive'):
            with self.subTest(reply=out), patch.object(P, 'capture', return_value=(1, out)), \
                    self.assertRaisesRegex(P.Refused, B.SESSION_UNIT):
                UNIT_RUNNING(B.SESSION_UNIT)

    def test_a14_replaced_stage_name_warns_after_success(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        seen = []

        def swap(*args):
            stage, = L.DATA.glob('.restore-*')
            stage.rename(L.DATA / 'moved-stage')
            stage.mkdir()
            seen.append(stage / 'keep')
            seen[0].write_bytes(b'untouched')

        with patch.object(om_manage, 'confirm', side_effect=swap):
            code, output = run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('Left replaced staging entry untouched', output)
        self.assertEqual(seen[0].read_bytes(), b'untouched')
        self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)

    def test_a14_move_and_undo_cannot_overwrite_a_later_arrival(self):
        src, dst = self.m.root / 'src', self.m.root / 'dst'
        src.mkdir()
        dst.mkdir()
        a, b = os.open(src, P.DIR), os.open(dst, P.DIR)
        self.addCleanup(os.close, a)
        self.addCleanup(os.close, b)
        (src / 'original').write_text('before')
        (dst / 'saved').write_text('unrelated')
        with self.assertRaises(FileExistsError):
            P.rename_new('original', 'saved', src_dir_fd=a, dst_dir_fd=b)
        self.assertEqual((dst / 'saved').read_text(), 'unrelated')
        P.rename_new('original', 'other', src_dir_fd=a, dst_dir_fd=b)
        (src / 'original').write_text('new arrival')
        self.assertTrue(P.undo([(a, 'original', b, 'other', 'old file')]))
        self.assertEqual((src / 'original').read_text(), 'new arrival')
        self.assertEqual((dst / 'other').read_text(), 'before')

    def test_a14_cancel_keeps_a_replacement_at_the_stage_name(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        original = L.DATA / 'moved-stage'
        sentinel = []

        def cancel(*args):
            stage, = L.DATA.glob('.restore-*')
            stage.rename(original)
            stage.mkdir()
            sentinel.append(stage / 'keep')
            sentinel[0].write_bytes(b'unrelated')
            raise ValueError('Cancelled')

        with patch.object(om_manage, 'confirm', side_effect=cancel), self.assertRaisesRegex(ValueError, 'Cancelled'):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertTrue(sentinel[0].is_file())
        self.assertEqual(sentinel[0].read_bytes(), b'unrelated')
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')

    def test_a14_stop_during_move_and_again_during_undo(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        moved = []
        real = P.rename_new

        def interrupt(src, dst, **kwargs):
            real(src, dst, **kwargs)
            if kwargs.get('src_dir_fd') is not None:
                moved.append((src, dst))
                if len(moved) < 3:
                    signal.raise_signal(signal.SIGHUP if len(moved) == 1 else signal.SIGTERM)

        signals = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
        for sig in signals:
            self.addCleanup(signal.signal, sig, signal.signal(sig, signal.SIG_IGN))
        with patch.object(P, 'rename_new', interrupt), self.assertRaises(P.Refused):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(moved, [(L.PROFILE.name, 'profile'), ('profile', L.PROFILE.name)])
        for sig in signals:
            self.assertEqual(signal.getsignal(sig), signal.SIG_IGN)
        self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')

    def test_a14_cache_failure_precedes_swap(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        real = os.mkdir
        cookie = L.PROFILE / 'Default/Cookies'
        cookie.write_text('before')

        def mkdir(name, *args, **kwargs):
            if pathlib.Path(name).name == 'cache':
                raise OSError('cache unavailable')
            return real(name, *args, **kwargs)

        with patch.object(P.os, 'mkdir', mkdir), self.assertRaises((OSError, P.Refused)):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(cookie.read_text(), 'before')
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
        self.assertFalse((L.DATA / 'restore-rollback').exists())

    def test_a14_sync_after_credential_before_success_record(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        events = []
        record = P.record

        def saved(row):
            if row.get('result') == 'restored':
                events.append('record')
            record(row)

        def sync():
            events.append('sync' if B.CREDENTIAL_FILE.read_text().startswith('FAKE-CRED') else 'early')

        with patch.object(P.os, 'sync', sync), patch.object(P, 'record', saved):
            self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
        self.assertEqual(events, ['sync', 'record'])

    def test_a14_two_live_imports_in_one_second_keep_both_credentials(self):
        (L.PROFILE / 'SingletonLock').unlink()
        fixed = time.gmtime()
        cred = B.CREDENTIAL_FILE
        before = []
        for _ in range(2):
            path = self.imported()
            before.append(cred.read_bytes())
            with patch.object(P.time, 'gmtime', return_value=fixed):
                self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
        self.assertNotEqual(*before)
        saved = sorted((L.DATA / 'restore-rollback').iterdir())
        self.assertEqual(len(saved), 2)
        credentials = {p.name: p.read_bytes() for p in cred.parent.glob('keyring.cred.before-restore-*')}
        self.assertEqual(credentials, {cred.name + '.before-restore-' + p.name: value
                                       for p, value in zip(saved, before)})

    def test_a_live_restore_moves_the_current_state_aside_and_makes_a_new_credential(self):
        self.m.fakes()
        (L.PROFILE / 'Default/Cookies').write_text('NEWER-COOKIE')
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        chowned, real_chown = [], os.chown

        def chown(name, uid, gid, *, dir_fd=None, follow_symlinks=True):
            where = os.readlink('/proc/self/fd/%d' % dir_fd) if dir_fd is not None else ''
            chowned.append((os.path.normpath(os.path.join(where, name)), uid, gid))
            return real_chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        with patch.object(P.os, 'chown', chown):
            code, out = self.run_live_import(path)
        self.assertEqual(code, 0)
        # Running as an ordinary user, every file is ours anyway: what proves the hand-over is that each restored
        # entry, folders included, was given to the owner pair while it was staged.
        staged = {p.split('/.restore-', 1)[1].split('/', 1)[1]: (u, g) for p, u, g in chowned if '/.restore-' in p
                  and '/' in p.split('/.restore-', 1)[1]}
        restored = {'profile', 'session'} | {'profile/' + str(e.relative_to(L.PROFILE)) for e in L.PROFILE.rglob('*')} \
            | {'session/' + str(e.relative_to(L.SESSION)) for e in L.SESSION.rglob('*')}
        self.assertEqual(set(staged), restored)
        self.assertEqual(set(staged.values()), {P.uidgid()})
        self.assertIn(('confirm', P.CONFIRM), self.m.events)
        self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
        self.assertEqual(L.PROFILE.stat().st_uid, os.getuid())
        self.assertTrue((L.SESSION / 'cache').is_dir())
        self.assertTrue((L.SESSION / 'data/keyrings/login.keyring').is_file())
        [rollback] = (L.DATA / 'restore-rollback').iterdir()
        self.assertEqual((rollback / 'profile/Default/Cookies').read_text(), 'NEWER-COOKIE')
        self.assertTrue((rollback / 'session/cache/mesa/x').is_file(), 'the previous session is kept whole')
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'FAKE-CRED sha256=' + hashlib.sha256(SECRET).hexdigest() + '\n')
        kept = [p for p in B.CREDENTIAL_FILE.parent.iterdir() if p.name.startswith('keyring.cred.before-restore-')]
        self.assertEqual([p.read_text() for p in kept], ['OLD-CRED\n'])
        self.assertEqual(sorted(p.name for p in B.CREDENTIAL_FILE.parent.iterdir()),
                         sorted(['keyring.cred', kept[0].name]), 'no staging credential left')
        self.assertFalse([p for p in L.DATA.iterdir() if p.name.startswith('.restore-')])
        self.assertFalse((P.transport_dir() / 'transport.key').exists())
        self.assertIn('Start it when you are ready', out)
        self.assertNotIn('viewer enable apply', out, 'Serve mode needs only ordinary Browser start')
        self.assertFalse([e for e in self.m.events if e[0] == 'systemctl'], 'starting is left to the owner')
        self.assertNotIn(SECRET.decode(), out)
        # A second restore keeps the first rollback: nothing is ever deleted.
        path = self.imported()
        self.run_live_import(path)
        self.assertEqual(len(list((L.DATA / 'restore-rollback').iterdir())), 2)

    def test_a_named_viewer_live_restore_prints_the_enable_step_but_never_starts_it(self):
        from test_browser_tls import doc
        self.m.fakes()
        (L.PROFILE / 'SingletonLock').unlink()
        settings = ui_settings.PATH
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(ui_settings.render(doc()))
        path = self.imported()
        code, out = self.run_live_import(path)
        self.assertEqual(code, 0)
        self.assertIn(P.START + ', then sudo omctl host browser viewer enable apply', out)
        self.assertFalse([event for event in self.m.events if event[0] == 'systemctl'])
        self.m.units = {'om-browser-tls.socket': True}
        self.assertIn('sudo omctl host browser viewer enable apply', ' '.join(P.live_problems()))

    def test_a_running_browser_or_key_store_is_refused_before_anything_is_decrypted(self):
        path = self.imported()
        for unit in HELD:
            with self.subTest(unit):
                self.m.units = {B.BROWSER_UNIT: False, B.SESSION_UNIT: False, unit: True}
                with self.assertRaisesRegex(P.Refused, unit + ' is running.*sudo systemctl stop om-browser.slice '
                                            'om-browser-controller.socket om-browser-ui.socket'):
                    self.run_live_import(path)
                self.assertTrue((P.transport_dir() / 'transport.key').exists())
                self.assertFalse([p for p in L.DATA.iterdir() if p.name.startswith('.restore-')])
        self.assertIn('sudo systemctl stop om-browser.slice om-browser-controller.socket om-browser-ui.socket',
                      P.export_steps(), 'the steps stop the sockets too')
        self.m.units = {B.SESSION_UNIT: True}
        code, out = self.run_live_import(path, do_apply=False)
        self.assertIn('! Before applying: ' + B.SESSION_UNIT + ' is running', out)
        self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
        self.assertFalse((L.DATA / 'restore-rollback').exists())

    def test_anything_started_while_the_owner_confirms_stops_the_swap(self):
        """HOST-1: OM Browser can start while the import is decrypted, verified or waiting for RESTORE-BROWSER
        (socket activation, a person, a timer). The restore looks again right before it swaps anything."""
        (L.PROFILE / 'SingletonLock').unlink()
        for unit in (B.BROWSER_UNIT, B.SESSION_UNIT, 'om-browser-controller.socket'):
            with self.subTest(unit):
                self.m.units = {}
                path = self.imported()
                asked = []

                def confirm(message, phrase):
                    self.m.units[unit] = True        # what starts while the owner reads the question
                    asked.append(phrase)
                with patch.object(om_manage, 'confirm', side_effect=confirm), \
                        self.assertRaisesRegex(P.Refused, unit + ' is running'):
                    self.run_live_import(path)
                self.assertEqual(asked, [P.CONFIRM])
                self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
                self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
                self.assertEqual([p.name for p in B.CREDENTIAL_FILE.parent.iterdir()], ['keyring.cred'])
                self.assertFalse((L.DATA / 'restore-rollback').exists(), 'nothing was moved')
                self.assertFalse([p for p in L.DATA.iterdir() if p.name.startswith('.restore-')])
                self.assertFalse((P.transport_dir() / 'transport.key').exists(), 'it decrypted: the key is spent')

    def test_declining_the_confirmation_changes_nothing(self):
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        with patch.object(om_manage, 'confirm', side_effect=ValueError('Cancelled; confirmation did not match.')), \
                self.assertRaisesRegex(ValueError, 'Cancelled'):
            self.run_live_import(path)
        self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
        self.assertEqual([p.name for p in B.CREDENTIAL_FILE.parent.iterdir()], ['keyring.cred'])
        self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
        self.assertFalse((L.DATA / 'restore-rollback').exists())
        self.assertFalse([p for p in L.DATA.iterdir() if p.name.startswith('.restore-')])

    def test_a_file_for_another_key_is_refused_and_the_key_kept(self):
        self.prepare()
        _, other = keygen(self.m.root, 'other')
        wrong = self.m.workstation_probe(self.backup, self.key, other)
        with self.assertRaisesRegex(P.Refused, 'not encrypted to this machine\'s transport key'):
            run_main('restore', '--import', str(wrong), '--target', 'scratch', 'apply')
        self.assertTrue((P.transport_dir() / 'transport.key').exists())
        self.assertEqual(self.scratch(), [])
        with self.assertRaisesRegex(P.Refused, 'not encrypted to this machine'):
            run_main('restore', '--import', str(self.backup), '--target', 'scratch', 'apply')
        self.assertEqual(self.scratch(), [])

    def malformed(self, data: bytes, *, compress=True) -> pathlib.Path:
        recipient = P.transport()['recipient'] if (P.transport_dir() / 'transport.key').exists() else self.prepare()[0]
        path = self.m.home / ('bad-' + os.urandom(3).hex() + '.age')
        path.write_bytes(encrypt(data, recipient, compress))
        return path

    def test_malformed_archives_are_refused_and_change_nothing(self):
        manifest = json.dumps({'kind': P.KIND}).encode()
        good = json.loads(tarfile.open(fileobj=io.BytesIO(decrypt(self.backup, self.key))).extractfile(P.MANIFEST).read())
        valid = json.dumps(good).encode()
        cases = {
            'not zstd': (os.urandom(200), False, 'malformed'),
            'not a tar': (os.urandom(2000), True, 'malformed'),
            'empty tar': (tar_bytes([]), True, 'empty'),
            'no manifest first': (tar_bytes([('profile', None), (P.MANIFEST, valid)]), True, 'does not begin'),
            'unreadable manifest': (tar_bytes([(P.MANIFEST, manifest)]), True, 'not one this release reads'),
            'a parent path': (tar_bytes([(P.MANIFEST, valid), ('profile/../../evil', b'x')]), True, 'unsafe name'),
            'an absolute path': (tar_bytes([(P.MANIFEST, valid), ('/etc/evil', b'x')]), True, 'unsafe name'),
            'a link': (tar_bytes([(P.MANIFEST, valid), ('profile', None), ('profile/l', ('link', '/etc'))]), True,
                       'link or special file'),
            'outside the state': (tar_bytes([(P.MANIFEST, valid), ('other', b'x')]), True, 'outside the profile'),
            'twice': (tar_bytes([(P.MANIFEST, valid), ('profile', None), ('profile/a', b'1'), ('profile/a', b'2')]),
                      True, 'twice'),
            'two secrets': (tar_bytes([(P.MANIFEST, valid), (P.SECRET, b'a'), (P.SECRET, b'b')]), True,
                            'unusable key store secret'),
            'counts differ': (tar_bytes([(P.MANIFEST, valid), (P.SECRET, b'a'), ('profile', None), ('session', None)]),
                              True, 'did not verify'),
        }
        for name, (data, compress, why) in cases.items():
            with self.subTest(name):
                path = self.malformed(data, compress=compress)
                with self.assertRaisesRegex(P.Refused, why):
                    run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
                self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
                self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
                self.assertEqual(self.scratch(), [])
                self.assertFalse((L.DATA / 'restore-rollback').exists())
                self.assertFalse(any(p.name.startswith('.keyring.cred') for p in B.CREDENTIAL_FILE.parent.iterdir()))

    def test_an_archive_without_the_marker_or_a_secret_that_does_not_unlock_is_refused(self):
        self.m.fakes()
        with tarfile.open(fileobj=io.BytesIO(decrypt(self.backup, self.key))) as tar:
            members = [(i.name, None if i.isdir() else tar.extractfile(i).read()) for i in tar.getmembers()]
        manifest = json.loads(dict(members)[P.MANIFEST])
        marker = dict(members)['profile/' + L.MARKER]
        manifest['roots']['profile']['files'] -= 1
        manifest['roots']['profile']['bytes'] -= len(marker)
        no_marker = [(n, json.dumps(manifest).encode() if n == P.MANIFEST else d) for n, d in members
                     if n != 'profile/' + L.MARKER]
        wrong_secret = [(n, b'another-secret' if n == P.SECRET else d) for n, d in members]
        for name, data, why in (('marker', no_marker, '✕ marker'), ('secret', wrong_secret, '✕ keyring-unlocks')):
            with self.subTest(name):
                path = self.malformed(tar_bytes(data))
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaisesRegex(P.Refused, 'did not verify'):
                    P.main(['restore', '--import', str(path), '--target', 'scratch', 'apply'])
                self.assertIn(why, out.getvalue())
                self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
                self.assertEqual(self.scratch(), [])
                self.assertFalse((L.DATA / 'restore-rollback').exists())
                self.assertFalse((P.transport_dir() / 'transport.key').exists(), 'it decrypted: the key is spent')

    def test_a_failure_while_placing_puts_everything_back(self):
        """The swap is six renames: the previous profile and session aside, the restored ones in, the previous
        credential aside, the new one in. A failure at each of moves 2 to 6 undoes every earlier one."""
        (L.PROFILE / 'SingletonLock').unlink()
        real = P.rename_new
        for n in range(2, 7):
            with self.subTest(move=n):
                path = self.imported()
                moves = []

                def rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
                    if src_dir_fd is not None:
                        moves.append((src, dst))
                        if len(moves) == n:
                            raise OSError(28, 'No space left on device')
                    return real(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
                with patch.object(P, 'rename_new', rename), self.assertRaisesRegex(P.Refused, 'everything it moved is back'):
                    self.run_live_import(path)
                self.assertEqual(len(moves), 2 * n - 1, 'n moves tried, the n - 1 done undone')
                self.assertEqual(moves[n:], [(dst, src) for src, dst in reversed(moves[:n - 1])])
                self.assertEqual((L.PROFILE / 'Default/Cookies').read_text(), COOKIE)
                self.assertTrue((L.SESSION / 'cache/mesa/x').is_file())
                self.assertEqual(B.CREDENTIAL_FILE.read_text(), 'OLD-CRED\n')
                self.assertEqual([p.name for p in B.CREDENTIAL_FILE.parent.iterdir()], ['keyring.cred'],
                                 'neither the new credential nor the staged one is left')
                self.assertFalse([p for p in L.DATA.iterdir() if p.name.startswith('.restore-')])
                for rollback in (L.DATA / 'restore-rollback').iterdir():
                    self.assertEqual(list(rollback.iterdir()), [], 'the rollback folder stays, empty: never deleted')

    def test_a_restore_that_could_not_put_everything_back_is_an_error_not_a_refusal(self):
        """REL-8: when an undo fails too, the live state is not what it was; the command must not say "refused,
        nothing changed"."""
        (L.PROFILE / 'SingletonLock').unlink()
        path = self.imported()
        real, moves = P.rename_new, []

        def rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            if src_dir_fd is not None:
                moves.append((src, dst))
                if len(moves) >= 3:                         # the third move fails, and so does every undo
                    raise OSError(28, 'No space left on device')
            return real(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        with patch.object(P, 'rename_new', rename), self.assertRaisesRegex(ValueError, 'could not put back') as e:
            self.run_live_import(path)
        self.assertNotIsInstance(e.exception, model.Refused)
        self.assertEqual(json.loads(P.records().read_text().splitlines()[-1])['result'], 'incomplete')

    def test_the_keyring_check_runs_on_a_throwaway_copy(self):
        self.m.fakes()
        ring = L.SESSION / 'data/keyrings'
        before = (ring / 'login.keyring').read_bytes()
        self.assertEqual(P.keyring_unlocks(ring, SECRET)[0], 'PASS')
        self.assertEqual(P.keyring_unlocks(ring, b'wrong')[0], 'FAIL')
        self.assertEqual((ring / 'login.keyring').read_bytes(), before)
        self.assertEqual(list(P.STATE.glob('keyring-check-*')), [], 'the throwaway copy is gone')
        for argv, env in self.m.spawned:
            self.assertNotIn(SECRET.decode(), ' '.join(argv) + json.dumps(env))

    def test_live_restore_refuses_at_once_with_and_without_apply_before_touching_transport_key(self):
        """--target live refuses at once, with and without apply, for main, named viewer and named instances, before touching any file, transport key or service."""
        from test_browser_tls import doc
        path = self.imported()
        self.m.events.clear()
        for label, enable_named, extra in (
            ('main', False, ()),
            ('named-viewer', True, ()),
            *[('instance-' + name, False, ('--instance', name)) for name in P.instances.NAMES if name != 'main'],
        ):
            if enable_named:
                settings = ui_settings.PATH
                settings.parent.mkdir(parents=True, exist_ok=True)
                settings.write_text(ui_settings.render(doc()))
            for argv in (
                ('restore', *extra, '--import', str(path), '--target', 'live'),
                ('restore', *extra, '--import', str(path), '--target', 'live', 'apply'),
            ):
                with self.subTest(browser=label, argv=argv), \
                        patch.object(P, 'restore_import', side_effect=AssertionError('entered restore_import')), \
                        patch.object(P, 'transport', side_effect=AssertionError('touched transport key')), \
                        patch.object(P, 'destroy_transport', side_effect=AssertionError('destroyed transport key')), \
                        patch.object(P, 'open_import', side_effect=AssertionError('opened import file')), \
                        patch.object(P, 'unit_running', side_effect=AssertionError('checked live services')), \
                        patch.object(P, 'systemctl', side_effect=AssertionError('touched systemctl')), \
                        self.assertRaisesRegex(P.Refused, '#398|switched off|disabled'):
                    run_main(*argv)
        for argv in (('restore', '--target', 'live'), ('restore', '--import', '', '--target', 'live')):
            with self.subTest(argv=argv), \
                    patch.object(P, 'restore_import', side_effect=AssertionError('entered restore_import')), \
                    self.assertRaises(P.Refused):
                run_main(*argv)
        self.assertEqual(self.m.events, [], 'refusing live import must not touch any service')
        self.assertTrue((P.transport_dir() / 'transport.key').exists(), 'transport key stays untouched')
        code, out = run_main('restore', '--import', str(path), '--target', 'scratch')
        self.assertEqual(code, 0)
        self.assertIn('✓ contents', out)
        code, out = run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.scratch()), 1)


FAKE_CREDS = r'''#!PYTHON -I
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
data = sys.stdin.buffer.read()
with open(os.path.join(here, 'creds.log'), 'a') as log:
    log.write(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ), 'stdin': data.decode()}) + '\n')
if sys.argv[1] == 'decrypt':
    sys.stdout.buffer.write(open(sys.argv[-2], 'rb').read().split(b'sealed:', 1)[1])
else:
    open(sys.argv[-1], 'wb').write(b'sealed:' + data)
'''


class CredentialCallTests(unittest.TestCase):
    """HOST-T4: the real read_secret and encrypt_credential, against a fake systemd-creds on PATH."""

    def test_the_secret_crosses_on_stdin_and_stdout_only(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d)
            program(folder / 'systemd-creds', FAKE_CREDS)
            new = folder / 'new.cred'
            with patch.dict(os.environ, {'PATH': str(folder) + ':' + os.environ.get('PATH', '/usr/bin')}), \
                    patch.object(B, 'CREDENTIAL_FILE', new):
                ENCRYPT_CREDENTIAL(SECRET, new)
                self.assertEqual(stat.S_IMODE(new.stat().st_mode), 0o600)
                self.assertEqual(READ_SECRET(), SECRET)
            calls = [json.loads(line) for line in (folder / 'creds.log').read_text().splitlines()]
            self.assertEqual([c['argv'][0] for c in calls], ['encrypt', 'decrypt'])
            self.assertEqual(calls[0]['argv'], ['encrypt', '--with-key=host', '--name=keyring', '-', str(new)])
            self.assertEqual(calls[0]['stdin'], SECRET.decode(), 'the secret goes in on stdin')
            self.assertEqual(calls[1]['stdin'], '')
            for call in calls:
                self.assertNotIn(SECRET.decode(), json.dumps(call['argv']) + json.dumps(call['env']))


HOOK = """#!/bin/sh
while read old new ref; do
  if [ "$ref" = refs/heads/ce-browser ]; then
    echo "error: GH006: Protected branch update failed for $ref." >&2
    exit 1
  fi
done
exit 0
"""


class HeadroomTests(unittest.TestCase):
    """Use the real shared LFS accounting and local journal, without Git, encryption or Telegram."""

    size = 1024 ** 2

    def setUp(self):
        e = self.enterContext
        root = pathlib.Path(e(tempfile.TemporaryDirectory()))
        (root / '.git').mkdir()
        e(patch.object(P, 'STATE', root))
        e(patch.object(P, 'repo_dir', return_value=root))
        e(patch.object(P, 'current_facts', return_value={'bytes': 10, 'files': 1, 'excluded': {}}))
        e(patch.object(P, 'unit_running', return_value=False))
        e(patch.object(hp, 'PRESERVE', root / 'preserve'))
        e(patch.object(hp, 'DEPLOY_KEY', root / 'deploy_key'))
        hp.DEPLOY_KEY.touch()
        e(patch.object(pr, 'private', return_value=True))
        self.remote = {'main': 'a' * 40}
        e(patch.object(pr, 'remote_head', side_effect=lambda repo, branch: self.remote.get(branch)))
        self.verify_origin = e(patch.object(pr, 'verify_origin'))
        self.git = e(patch.object(pr, 'git', return_value=subprocess.CompletedProcess([], 0, 'a' * 40)))
        self.objects = e(patch.object(pr, 'commit_objects', return_value={'hermes': 2 * self.size}))
        self.usage = e(patch.object(pr, 'lfs_usage'))
        self.relay = e(patch('om_telegram_relay.control', return_value={'ok': True}))
        self.settings = dict(state_repo='j3w1/example', branch='main', lfs_cap_bytes=10 * self.size)

    def publish(self, used, *, apply=False):
        self.usage.return_value = {'total': used * self.size}
        before = self.settings.copy()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            if apply:
                code = self.apply_backup()
            else:
                code = P.publish_main(self.settings, 'recipient', False)
        self.assertEqual(code, 0)
        self.assertEqual(self.settings, before)
        return out.getvalue()

    def apply_backup(self):
        import om_hermes_update as upd
        made = dict(size=self.size, sha256='a' * 64, manifest=dict(files=1, bytes=10, created_at='now'))
        room = P.lfs_room(self.settings['state_repo'], self.settings, P.repo_dir())
        with contextlib.ExitStack() as stack:
            e = stack.enter_context
            e(patch.object(upd, 'management', return_value=contextlib.nullcontext()))
            for module, name in ((pr, 'checkout'), (pr, 'remote_head'), (P, 'resume'), (P, 'local_head'),
                                 (P, 'start_branch'), (P, 'backup_record'), (P, 'deliver')):
                e(patch.object(module, name, return_value=None))
            e(patch.object(shutil, 'disk_usage')).return_value.free = P.MARGIN + self.size
            e(patch.object(P, 'capture_into', return_value=made))
            e(patch.object(P, 'commit_backup', return_value=('b' * 40, room)))
            return P.publish_apply(self.settings, 'recipient', False, {'bytes': 10})

    def assert_warning(self, text, fits):
        for words in ('only 1 more browser backup' if fits else 'no more browser backups',
                      'raise lfs_cap_bytes', '/etc/om/hermes.json', 'switch state_repo',
                      'new, empty private repository'):
            self.assertIn(words, text.lower())

    def hermes_publish(self):
        # Browser last fetched the smaller commit. Only Hermes's checkout has the new one.
        hermes = hp.PRESERVE / 'repo'
        (hermes / '.git').mkdir(parents=True)
        old, new = 'a' * 40, 'b' * 40
        self.remote['main'] = new
        self.settings['lfs_cap_bytes'] = 2000 * self.size
        P.record(dict(kind='backup', result='published', bytes=200 * self.size))

        def resolve(repo, folder, *args, check):
            self.assertEqual(args[:3], ('rev-parse', '--verify', '-q'))
            commit = new if folder == hermes else old
            if args[-1] in (commit + '^{commit}', 'refs/remotes/origin/main^{commit}'):
                return subprocess.CompletedProcess(args, 0, commit)
            return subprocess.CompletedProcess(args, 1, '')

        self.git.side_effect = resolve
        self.objects.side_effect = lambda repo, commit, folder: {commit: {old: 100, new: 400}[commit] * self.size}
        return hermes

    def test_plan_warns_before_apply_when_hermes_published_after_the_last_browser_fetch(self):
        hermes = self.hermes_publish()
        out = self.publish(1300)
        self.verify_origin.assert_any_call(self.settings['state_repo'], hermes)
        self.assertIn('800.0 MiB kept for OM Hermes', out)
        self.assertIn('no more browser backups of the last size fit', out)
        self.assert_warning(out, 0)
        self.relay.assert_called_once()
        self.assert_warning(self.relay.call_args.args[0]['text_html'], 0)

    def test_plan_reports_unknown_when_neither_checkout_has_the_remote_hermes_commit(self):
        self.hermes_publish()
        self.remote['main'] = 'c' * 40
        out = self.publish(1300)
        self.assertIn('Headroom           unknown (Hermes branch moved on remote', out)
        self.assertNotIn('more browser backups', out)
        self.assertNotIn('left for browser backups', out)
        self.objects.assert_not_called()
        self.relay.assert_not_called()

    def test_plan_prefers_the_remote_commit_over_a_larger_local_payload(self):
        self.hermes_publish()
        self.remote['main'] = 'a' * 40
        out = self.publish(1300)
        self.assertIn('200.0 MiB kept for OM Hermes', out)
        self.assertIn('Headroom           about 2 more browser backups', out)
        self.relay.assert_not_called()

    def test_local_estimate_uses_larger_payload_but_absent_remote_branch_uses_floor(self):
        self.hermes_publish()
        repo = self.settings['state_repo']
        self.usage.return_value = {'total': 1300 * self.size}
        self.assertEqual(P.lfs_room(repo, self.settings, P.repo_dir())['reserve'], 800 * self.size)
        room = P.lfs_room(repo, self.settings, P.repo_dir(), hermes_head=None)
        self.assertEqual((room['hermes'], room['reserve']), (0, P.HERMES_FLOOR))

    def test_plan_ignores_hermes_checkout_for_another_destination(self):
        self.hermes_publish()
        self.verify_origin.side_effect = [True, pr.Refused('wrong origin')]
        self.assertIn('OM Hermes reserve unknown', self.publish(1300))
        self.objects.assert_not_called()
        self.relay.assert_not_called()

    def test_plan_uses_last_valid_published_size_and_apply_uses_the_new_size(self):
        self.assertIn('Headroom           unknown (no prior browser backup size yet)', self.publish(5))
        P.record(dict(kind='backup', result='published', bytes=2 * self.size))
        self.assertIn('Headroom           about 3 more browser backups of the last size (1.0 MiB) fit',
                      self.publish(3, apply=True))
        P.record(dict(kind='backup', result='published', bytes=self.size))
        for size in (None, -1, 0, True, '12'):
            P.record(dict(kind='backup', result='published', bytes=size))
        P.record(dict(kind='backup', result='failed', bytes=42))
        P.record(dict(kind='restore', result='published', bytes=17))
        with P.records().open('ab') as f:
            f.write(b'[]\n{bad json\n\xff\n')
        self.assertIn('Headroom           about 3 more browser backups of the last size (1.0 MiB) fit', self.publish(3))
        self.assertIn('Headroom           about 2 more browser backups', self.publish(4))
        self.relay.assert_not_called()

    def test_low_headroom_warns_every_time_but_notifies_once_per_repo_cap_and_count(self):
        P.record(dict(kind='backup', result='published', bytes=self.size))
        for count, (used, fits, words) in enumerate((
            (5, 1, '1 more browser backup of the last size (1.0 MiB) fits'),
            (6, 0, 'no more browser backups of the last size (1.0 MiB) fit'),
        ), 1):
            for apply in (False, False, True, True):
                out = self.publish(used, apply=apply)
                self.assertIn('Headroom           ' + words, out)
                self.assert_warning(out, fits)
                self.assertEqual(self.relay.call_count, count)
            request, = self.relay.call_args.args
            self.assertEqual((request['v'], request['op']), (1, 'notice.send'))
            self.assert_warning(request['text_html'], fits)
            cap = self.settings['lfs_cap_bytes']
            self.assertEqual(request['dedupe_key'], f'browser-backup-headroom:j3w1/example:{cap}:{fits}')
            row = P.last_record('headroom_notice')
            self.assertEqual((row['repo'], row['cap'], row['fits']), ('j3w1/example', cap, fits))
        self.settings['lfs_cap_bytes'] += 1
        self.assert_warning(self.publish(6), 0)
        self.assertEqual(self.relay.call_count, 3)
        self.settings['state_repo'] = 'j3w1/another'
        self.assert_warning(self.publish(6), 0)
        self.assertEqual(self.relay.call_count, 4)

    def test_relay_failure_never_fails_the_backup_or_prevents_a_retry(self):
        self.relay.side_effect = [OSError('unreachable'), {'ok': False}, {'ok': 1}, {'ok': True}]
        for _ in range(3):
            self.assert_warning(self.publish(5, apply=True), 1)
            self.assertIsNone(P.last_record('headroom_notice'))
        P.record(dict(kind='backup', result='published', bytes=self.size))
        self.assert_warning(self.publish(5), 1)
        self.assertEqual(P.last_record('headroom_notice')['fits'], 1)
        self.assert_warning(self.publish(5, apply=True), 1)
        self.assertEqual(self.relay.call_count, 4)


@unittest.skipUnless(AGE and shutil.which('git-lfs'), 'age, zstd and git-lfs are needed for the repository tests')
class RepositoryTests(hermes_tests.ApplyCase):
    """Backups published to the ce-browser branch of a real bare repository with Git LFS over file://,
    beside a real OM Hermes preservation on main."""

    def setUp(self):
        super().setUp()
        import om_hermes_update as upd
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.key = self.m.owner_key()
        self.m.browser()
        self.m.settings = {'lfs_cap_bytes': 1024 ** 3}
        deploy = self.base / 'deploy_key'
        deploy.write_text('a key file\n')
        e = self.stack.enter_context
        e(patch.object(hp, 'DEPLOY_KEY', deploy))
        e(patch('om_telegram_relay.control', return_value={'ok': True}))
        e(patch.object(pr, 'private', return_value=True))
        e(patch.object(upd, 'management', return_value=contextlib.nullcontext()))

    def publish(self, *extra):
        return run_main('backup', *extra, 'apply')

    def branch(self, ref='refs/heads/ce-browser'):
        return self.remote('rev-parse', '--verify', '-q', ref).strip() or None

    def tree(self, ref='ce-browser'):
        return sorted(self.remote('ls-tree', '-r', '--name-only', ref).split())

    def oid(self, rel, ref='ce-browser'):
        return self.remote('show', ref + ':' + rel).split('sha256:')[1].split()[0]

    def obj(self, oid):
        return self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid

    def browser_records(self):
        return [json.loads(line) for line in P.records().read_text().splitlines()]

    def hook(self, on=True):
        hook = self.bare / 'hooks/pre-receive'
        if on:
            hook.write_text(HOOK)
            hook.chmod(0o755)
        else:
            hook.unlink()

    def test_deleted_branch_is_not_listed_from_the_checkout(self):
        self.assertEqual(self.publish()[0], 0)
        self.remote('update-ref', '-d', 'refs/heads/ce-browser')
        with self.assertRaisesRegex(P.Refused, 'No OM Browser backup'):
            run_main('restore')

    def test_absent_destination_refuses_before_browser_or_transport_changes(self):
        self.m.settings['state_repo'] = ''
        with patch.object(P, 'destroy_transport') as destroy:
            for args in (('backup', 'apply'), ('backup', '/mnt/example.age', 'apply'),
                         ('restore', '--import-prepare'), ('restore', '--import', 'file', '--target', 'scratch', 'apply')):
                with self.subTest(args=args), self.assertRaisesRegex(P.Refused, 'state_repo'):
                    run_main(*args)
        destroy.assert_not_called()
        self.assertEqual(self.m.events, [])

    def test_the_plan_names_the_branch_and_the_cost_and_changes_nothing(self):
        code, out = run_main('backup')
        self.assertEqual(code, 0)
        for words in ('to j3w1/private-state, branch ce-browser', 'a new branch', '(private)',
                      'main, OM Hermes\'s branch, is never touched', 'GitHub meters LFS storage and bandwidth',
                      'unknown until the first backup apply', 'stopped gracefully for the copy'):
            self.assertIn(words, out)
        self.assertIsNone(self.branch())
        self.assertEqual(self.m.events, [])

    def test_a_backup_is_published_on_its_own_branch_and_read_back(self):
        self.assertEqual(self.apply(), 0)
        main = self.head()
        code, out = self.publish()
        self.assertEqual(code, 0)
        self.assertEqual(self.head(), main, 'OM Hermes\'s main is never touched')
        tree = self.tree()
        [payload] = [n for n in tree if n.endswith('.tar.zst.age')]
        stamp = pathlib.PurePosixPath(payload).name[:-len('.tar.zst.age')]
        self.assertRegex(stamp, r'^\d{8}T\d{6}Z$')
        self.assertEqual(tree, ['ce-browser/.gitattributes', 'ce-browser/README.md', 'ce-browser/payload/' + stamp + '.json',
                                payload])
        self.assertEqual(self.remote('rev-list', '--count', 'ce-browser').strip(), '1', 'a branch with no Hermes history')
        self.assertEqual(self.remote('show', 'ce-browser:ce-browser/.gitattributes'), P.LFS_ATTRIBUTES)
        oid = self.oid(payload)
        record = json.loads(self.remote('show', 'ce-browser:ce-browser/payload/' + stamp + '.json'))
        self.assertEqual((record['sha256'], record['encrypted_bytes'], record['recipient']),
                         (oid, self.obj(oid).stat().st_size, self.m.recipient))
        self.assertTrue(self.obj(oid).read_bytes().startswith(b'age-encryption.org/v1'))
        members = tarfile.open(fileobj=io.BytesIO(decrypt(self.obj(oid), self.key))).getnames()
        self.assertEqual(members[:2], [P.MANIFEST, P.SECRET])
        text = json.dumps(record) + self.remote('log', '-1', '--format=%B', 'ce-browser')
        for secret in (SECRET.decode(), COOKIE):
            self.assertNotIn(secret, text + out)
        # The checkout, its .git and LFS objects, the bare repository and Hermes's own folders: no plaintext anywhere.
        for path in [*self.base.rglob('*'), *P.repo_dir().rglob('*')]:
            if path.is_file() and not path.is_symlink():
                data = path.read_bytes()
                self.assertNotIn(SECRET, data, str(path))
                self.assertNotIn(COOKIE.encode(), data, str(path))
        self.assertIn('SHA-256 ' + oid, out)
        self.assertIn('Encrypted size', out)
        self.assertEqual([e[1:] for e in self.m.events if e[0] == 'systemctl'],
                         [('stop', B.BROWSER_UNIT), ('start', B.BROWSER_UNIT)])
        row = self.browser_records()[-1]
        self.assertEqual((row['result'], row['commit'], row['payloads'], row['sha256']),
                         ('published', self.branch(), [pathlib.PurePosixPath(payload).name], oid))
        self.assertFalse(P.pending_path().exists())
        folder = P.repo_dir()
        self.assertFalse((folder / payload).exists(), 'the local copy goes once it is read back')
        self.assertFalse(list((folder / '.git/lfs/objects').rglob(oid)))
        first = self.branch()
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(self.remote('rev-parse', 'ce-browser~1').strip(), first)
        self.assertEqual(len([n for n in self.tree() if n.endswith('.tar.zst.age')]), 2)

    def test_hermes_keeps_priority_on_the_shared_cap(self):
        self.settings = dict(self.settings, lfs_cap_bytes=50 * 1024 ** 2)
        self.assertEqual(self.apply(), 0)
        hermes = sum(pr.commit_objects('r', 'main').values())
        self.assertGreater(hermes, 0)
        self.assertEqual(self.publish()[0], 0)
        used = pr.lfs_usage('r')
        browser_oid = self.oid([n for n in self.tree() if n.endswith('.age')][0])
        pr.checkout('r', 'main')
        self.assertIn(browser_oid, pr.pointer_sizes('r'), 'Hermes now counts every lane on every branch')
        # The cap leaves exactly twice Hermes's payload above what is stored: nothing more for the browser.
        cap = pr.lfs_usage('r')['total'] + 2 * hermes
        self.m.settings = {'lfs_cap_bytes': cap}
        before = self.branch()
        with self.assertRaisesRegex(P.Refused, 'kept for OM Hermes'):
            self.publish()
        self.assertEqual(self.branch(), before, 'nothing was pushed')
        self.assertEqual(P.local_head('r', P.repo_dir()), before, 'no commit waits')
        self.assertEqual([p.name for p in (P.repo_dir() / P.PAYLOADS).iterdir() if p.name.endswith('.age')
                          and not p.read_bytes().startswith(b'version https://git-lfs')], [])
        self.assertEqual(self.m.events[-1], ('systemctl', 'start', B.BROWSER_UNIT))
        # A Hermes preservation that changes everything still fits under the same cap.
        self.settings = dict(self.settings, lfs_cap_bytes=cap)
        (self.home / 'sessions/saved/b.json').write_text('{"title": "another"}')
        self.change('everything changes')
        self.assertEqual(self.apply(), 0)
        self.assertLessEqual(pr.lfs_usage('r')['total'], cap)
        self.assertGreater(pr.lfs_usage('r')['total'], used['total'])

    def test_a_hermes_readback_fetches_no_browser_object(self):
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.publish()[0], 0)
        browser_oid = self.oid([n for n in self.tree() if n.endswith('.age')][0])
        fetched, real = [], shutil.rmtree

        def rmtree(path, *a, **k):
            objects = pathlib.Path(path) / 'c/.git/lfs/objects'
            if objects.is_dir():
                fetched.extend(p.name for p in objects.rglob('*') if p.is_file())
            return real(path, *a, **k)
        with patch.object(pr.shutil, 'rmtree', rmtree):
            pr.readback('r', self.head())
        self.assertEqual(sorted(fetched), sorted(self.main_objects()))
        self.assertNotIn(browser_oid, fetched)
        # ... and Hermes's next preservation leaves the browser branch alone and carries none of it.
        self.change()
        self.assertEqual(self.apply(), 0)
        self.assertFalse([n for n in self.remote('ls-tree', '-r', '--name-only', 'main').split() if 'ce-browser' in n])
        self.assertEqual(len([n for n in self.tree() if n.endswith('.age')]), 1)

    def test_a_rejected_push_says_why_and_the_commit_is_published_first_once_accepted(self):
        self.hook()
        with self.assertRaises(P.Refused) as e:
            self.publish()
        self.assertIn('GH006: Protected branch update failed', str(e.exception))
        self.assertIn('branch protection', str(e.exception))
        self.assertIsNone(self.branch())
        waiting = P.local_head('r', P.repo_dir())
        self.assertTrue(waiting, 'the commit waits in the checkout')
        self.assertEqual(self.m.events[-1], ('systemctl', 'start', B.BROWSER_UNIT))
        with self.assertRaisesRegex(P.Refused, 'GH006'):
            self.publish()
        self.assertIsNone(self.branch(), 'still refused, never forced')
        self.hook(False)
        code, out = self.publish()
        self.assertEqual(code, 0)
        self.assertIn('Publishing the backup an earlier backup apply committed but did not publish (' + waiting[:12], out)
        self.assertEqual(self.remote('rev-parse', 'ce-browser~1').strip(), waiting)
        self.assertEqual(len([n for n in self.tree() if n.endswith('.tar.zst.age')]), 2)
        published = [r for r in self.browser_records() if r['result'] == 'published']
        self.assertEqual([r.get('reconciled') for r in published], [True, None])
        self.assert_recovered_size(published[0], waiting)

    def assert_recovered_size(self, row, commit):
        payload = P.PAYLOADS + '/' + row['payloads'][-1]
        self.assertEqual(row['bytes'], self.obj(self.oid(payload, commit)).stat().st_size)

    def test_a_read_back_that_failed_is_finished_by_the_next_backup(self):
        real = pr.readback
        with patch.object(pr, 'readback', side_effect=pr.Refused('the network went away')), \
             self.assertRaisesRegex(P.Unverified, 'not reported as a verified backup') as e:
            self.publish()
        # REL-8: published but unverified is an error (exit 2), not a refusal: something did change.
        self.assertNotIsInstance(e.exception, model.Refused)
        self.assertEqual(self.browser_records()[-1]['result'], 'unverified')
        landed = self.branch()
        self.assertTrue(landed)
        self.assertTrue(P.pending_path().exists())
        with patch.object(pr, 'readback', side_effect=real):
            code, out = self.publish()
        self.assertEqual(code, 0)
        self.assertIn('Reading back ' + landed[:12], out)
        published = [r for r in self.browser_records() if r['result'] == 'published']
        self.assertEqual([r.get('resumed') for r in published], ['readback', None])
        self.assert_recovered_size(published[0], landed)

    def test_a_branch_that_moved_elsewhere_is_never_overwritten(self):
        self.hook()
        with self.assertRaises(P.Refused):
            self.publish()
        self.hook(False)
        other = self.base / 'elsewhere'
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1')
        subprocess.run(['git', 'init', '-q', '-b', 'ce-browser', str(other)], check=True, env=env)
        (other / 'NOTE.md').write_text('someone else\n')
        for args in (['add', 'NOTE.md'], ['-c', 'user.name=o', '-c', 'user.email=o@x', 'commit', '-qm', 'other'],
                     ['push', '-q', str(self.bare), 'ce-browser']):
            subprocess.run(['git', '-C', str(other), *args], check=True, env=env, capture_output=True)
        moved = self.branch()
        with self.assertRaisesRegex(P.Refused, 'diverged'):
            self.publish()
        self.assertEqual(self.branch(), moved)

    def test_no_cap_or_no_deploy_key_publishes_nothing(self):
        self.m.settings = {'lfs_cap_bytes': None}
        code, out = run_main('backup')
        self.assertEqual(code, 1)
        self.assertIn('✕ lfs_cap_bytes is not set', out)
        with self.assertRaisesRegex(P.Refused, 'nothing was captured'):
            self.publish()
        self.m.settings = {'lfs_cap_bytes': 1024 ** 3}
        hp.DEPLOY_KEY.unlink()
        with patch.object(pr, 'create_deploy_key') as create:
            self.assertEqual(self.publish()[0], 1)
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs['rerun'], 'sudo omctl host browser backup apply')
        self.assertIsNone(self.branch())
        self.assertEqual(self.m.events, [])

    def test_restore_lists_the_published_backups_and_the_workstation_steps(self):
        with self.assertRaisesRegex(P.Refused, 'No OM Browser backup is published'):
            run_main('restore')
        first_time, next_time = (time.gmtime(1_790_000_000 + n) for n in (0, 1))
        with patch.object(P.time, 'gmtime', return_value=first_time) as clock:
            self.assertEqual(self.publish()[0], 0)
            clock.return_value = next_time
            self.assertEqual(self.publish()[0], 0)
        first, newest = sorted(pathlib.PurePosixPath(n).name for n in self.tree() if n.endswith('.tar.zst.age'))
        code, out = run_main('restore')
        self.assertEqual(code, 0)
        self.assertIn('→ ' + newest, out)
        self.assertIn('  ' + first, out)
        self.assertIn('Export-BrowserRestore.ps1 -Recipient', out)
        self.assertNotIn('-Payload', out, 'the newest needs no name')
        self.assertIn('-Payload ' + first, run_main('restore', '--payload', first)[1])
        with self.assertRaisesRegex(P.Refused, 'needs the owner-side re-encryption'):
            run_main('restore', 'apply')
        with self.assertRaisesRegex(P.Refused, 'is not on ce-browser'):
            run_main('restore', '--payload', '20000101T000000Z.tar.zst.age')

    def test_the_workstation_step_from_the_branch_imports(self):
        self.assertEqual(self.publish()[0], 0)
        oid = self.oid([n for n in self.tree() if n.endswith('.tar.zst.age')][0])
        recipient = run_main('restore', '--import-prepare') and P.transport()['recipient']
        path = self.m.workstation_probe(self.obj(oid), self.key, recipient)
        code, out = run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('✓ contents', out)


class CommandTests(unittest.TestCase):
    def test_argument_rules(self):
        with patch.object(P, 'require_host'):
            for argv, why in ((['restore', '--target', 'live'], 'belongs to'), (['restore', '--import', 'x'], 'needs --target'),
                              (['restore', '--import-prepare', '--import', 'x'], 'takes no'),
                              (['restore', '--import-prepare', '--payload', 'x'], 'takes no'),
                              (['restore', '--import', 'x', '--payload', 'y', '--target', 'live'], 'chooses what'),
                              (['restore', '--payload', '../x'], 'is a backup name')):
                with self.subTest(argv), self.assertRaisesRegex(P.Refused, why):
                    P.main(argv)
            for argv in (['restore', '--import', 'x', '--target', 'elsewhere'], ['backup', '/x/y', '--allow-scratch']):
                with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    P.main(argv)

    def test_it_runs_on_dev_as_root_only(self):
        with patch.object(P, 'require_host', side_effect=ValueError('Run this command with sudo.')), \
             self.assertRaisesRegex(ValueError, 'sudo'):
            P.main(['backup', '/x/y'])

    def test_refusals_are_the_cli_s_refusals(self):
        """REL-8: `omctl host browser` promises exit 3 for a refusal; the CLI gives 3 for omctl.model.Refused."""
        self.assertTrue(issubclass(P.Refused, model.Refused))
        with patch.object(P.os, 'geteuid', return_value=1000), self.assertRaises(model.Refused) as e:
            P.main(['restore', '--import-prepare'])
        self.assertEqual(str(e.exception), 'Run this command with sudo.')

    def test_the_status_fields(self):
        with tempfile.TemporaryDirectory() as d, patch.object(L, 'DATA', pathlib.Path(d)), \
             patch.object(P, 'STATE', pathlib.Path(d) / 'state'), patch.object(P.os, 'geteuid', return_value=1000):
            self.assertEqual(P.preservation_status(), {'upgrade_rollback': None, 'restore_rollbacks': [],
                                                       'last_backup': 'not-inspectable',
                                                       'transport_key': 'not-inspectable'})
            (pathlib.Path(d) / 'restore-rollback/20261014-120000').mkdir(parents=True)
            with patch.object(P.os, 'geteuid', return_value=0):
                s = P.preservation_status()
            self.assertEqual((s['restore_rollbacks'], s['last_backup'], s['transport_key']),
                             ([d + '/restore-rollback/20261014-120000'], None, 'none'))


class ExportScriptTests(unittest.TestCase):
    """machines/windows/Export-BrowserRestore.ps1 cannot run here (no pwsh); its contract is checked from the text:
    the recipient rule dev uses, plan by default, and the plaintext only in the pipe between two age processes."""

    script = (support.ROOT / 'machines/windows/Export-BrowserRestore.ps1').read_text()

    def test_printed_export_command_names_the_configured_repository(self):
        command = next(line for line in P.export_steps(repo='j3w1/restore-fixture').splitlines() if 'pwsh -NoProfile' in line)
        self.assertIn('-Repository j3w1/restore-fixture', command)
        for option in ('-Recipient ', '-Identity ', '-Out ', '-Apply'):
            self.assertIn(option, command)


    def test_plan_by_default_and_the_plaintext_stays_in_a_pipe(self):
        self.assertIn('#requires -Version 7.2', self.script)
        self.assertLess(self.script.index("if (-not $Apply) {Write-Host 'No changes made."), self.script.index('Invoke-Reencrypt'
                                                                                                                 ' $'))
        self.assertIn('$D.StandardOutput.BaseStream.CopyTo($E.StandardInput.BaseStream)', self.script)
        for forbidden in ('Out-File', 'Set-Content', '--decrypt --output', 'Get-Content -LiteralPath $Identity'):
            self.assertNotIn(forbidden, self.script)
        self.assertIn("'^" + hp.AGE_RECIPIENT.pattern.replace('\\Z', '$') + "'", self.script, 'the same recipient rule')

    def test_every_native_call_checks_its_exit_status_and_nothing_partial_is_left(self):
        self.assertIn('if ($D.ExitCode -ne 0)', self.script)
        self.assertIn('if ($E.ExitCode -ne 0)', self.script)
        self.assertIn('throw "Refusing reparse point: $Path"', self.script)
        self.assertIn('IMPORT SHA-256: $Digest', self.script)
        self.assertIn('Remove-Item -LiteralPath $Part -Force', self.script)
        self.assertIn('restore --import', self.script)

    def test_from_the_branch_it_fetches_only_the_chosen_published_object(self):
        self.assertIn("$Branch='" + P.BRANCH + "'", self.script)
        self.assertIn("'clone','-q','--no-checkout','--single-branch','--branch',$Branch", self.script)
        self.assertIn('"--include=$Rel"', self.script)
        self.assertIn("if ($Record['sha256'] -cne $Oid) {throw", self.script)
        self.assertIn('if ($Fetched -cne $Oid) {throw', self.script)
        self.assertIn("$PayloadName='^\\d{8}T\\d{6}Z(-\\d+)?\\.tar\\.zst\\.age$'", self.script)
        self.assertEqual(P.PAYLOAD_NAME.pattern, r'(\d{8}T\d{6}Z)(?:-\d+)?\.tar\.zst\.age\Z')
        self.assertIn('ce-browser/payload/', self.script)
        self.assertIn("if ($LASTEXITCODE -ne 0) {throw \"git $($Arguments[0]) failed", self.script)


if __name__ == '__main__':
    unittest.main()
