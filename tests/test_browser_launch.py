"""OM Browser's launcher (ce_browser_launch), mocked: fake Chromium, Xvnc, openbox, dbus-daemon and
gnome-keyring programs in a temporary folder, the real bridge and supervisors around them.

What must hold: a refused start never creates or replaces a profile and exits with its own code; the
bridge relays verbatim to one client at a time and cleans up after a client that leaves; a deliberate
stop closes Chromium over the pipe and exits 0, a crash exits non-zero; the key store password reaches
gnome-keyring on stdin only. Nothing of this machine is read: every path is patched to the test folder.
"""
import asyncio
import contextlib
import errno
import functools
import io
import json
import os
import pathlib
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
import idle_clock
from support import ROOT
from celive import requires_live
import ce_browser_launch as L
import ce_ws

#: The managed policy every release stages for OM Browser.
RENDERED_POLICY = L.instances.browser_policy(
    (ROOT / 'kit/templates/chromium-policy-ce-browser.json').read_text(), L.instances.MAIN)
TEMPLATE_POLICY = json.loads(RENDERED_POLICY)

FAKE_CHROMIUM = r'''#!PYTHON -I
import json, os, signal, sys
here = os.path.dirname(os.path.abspath(__file__))
log = open(os.path.join(here, 'chrome.log'), 'ab', buffering=0)
if '--version' in sys.argv:
    print(open(os.path.join(here, 'version')).read().strip() if os.path.exists(os.path.join(here, 'version'))
          else 'Chromium 154.0.8037.97 Arch Linux')
    sys.exit(0)
mode = open(os.path.join(here, 'mode')).read() if os.path.exists(os.path.join(here, 'mode')) else ''
if 'ignore-term' in mode:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
log.write(b'START ' + json.dumps({'argv': sys.argv, 'env': dict(os.environ), 'pid': os.getpid()}).encode() + b'\n')
open(os.path.join(here, 'pids'), 'a').write(str(os.getpid()) + '\n')
out = os.fdopen(4, 'wb', buffering=0)
inp = os.fdopen(3, 'rb', buffering=0)
def send(obj=None, raw=None):
    out.write((raw if raw is not None else json.dumps(obj, separators=(',', ':')).encode()) + b'\0')
n, buf = 0, b''
while True:
    chunk = inp.read(65536)
    if not chunk:
        log.write(b'EOF\n')
        sys.exit(0)
    buf += chunk
    while b'\0' in buf:
        raw, buf = buf.split(b'\0', 1)
        log.write(b'IN ' + raw + b'\n')
        msg = json.loads(raw)
        i, method, sid, params = msg.get('id'), msg.get('method'), msg.get('sessionId'), msg.get('params') or {}
        def reply(result):
            r = {'id': i, 'result': result}
            if sid:
                r['sessionId'] = sid
            send(r)
        if method == 'Browser.getVersion':
            if 'no-answer' not in mode:
                reply({'product': 'Chrome/154.0.8037.97', 'protocolVersion': '1.3'})
        elif method == 'Browser.close':
            if 'ignore-close' not in mode:
                reply({})
                log.write(b'CLOSED\n')
                sys.exit(0)
        elif method == 'Target.attachToTarget':
            n += 1
            reply({'sessionId': 'S%d' % n})
            ev = {'method': 'Target.attachedToTarget', 'params': {'sessionId': 'S%d' % n, 'waitingForDebugger': False,
                                                                 'targetInfo': {'targetId': params.get('targetId')}}}
            if sid:
                ev['sessionId'] = sid
            send(ev)
        elif method == 'Target.attachToBrowserTarget':
            n += 1
            reply({'sessionId': 'B%d' % n})      # Chromium sends no attachedToTarget event for this one
        elif method == 'Target.detachFromTarget':
            reply({})
            ev = {'method': 'Target.detachedFromTarget', 'params': {'sessionId': params.get('sessionId')}}
            if sid:
                ev['sessionId'] = sid
            send(ev)
        elif method == 'Target.createBrowserContext':
            n += 1
            reply({'browserContextId': 'CTX%d' % n})
        elif method == 'Test.raw':
            send(raw=params['text'].encode())
            reply({})
        elif method == 'Browser.setDownloadBehavior':
            reply({})
        elif method == 'Test.big':
            reply({'data': 'x' * params['size']})
        elif method == 'Test.crash':
            os._exit(3)
        elif method == 'Fetch.disable' and 'slow-cleanup' in mode:
            import time
            open(os.path.join(here, 'cleanup-waiting'), 'w').close()
            # The test releases this only after the next client connected: both cleanup commands
            # have timed out by then, independently of how quickly this process was scheduled.
            deadline = time.monotonic() + 10
            while not os.path.exists(os.path.join(here, 'cleanup-release')) and time.monotonic() < deadline:
                time.sleep(0.001)
            reply({})
        else:
            reply({})
'''

#: A fake program that records its argv and stdin, writes a line to the fd named after FLAG, then waits.
FAKE_DAEMON = r'''#!PYTHON -I
import os, signal, sys, time
import json
here = os.path.dirname(os.path.abspath(__file__))
name = os.path.basename(sys.argv[0])
with open(os.path.join(here, name + '.log'), 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\n')
with open(os.path.join(here, 'pids'), 'a') as pids:
    pids.write(str(os.getpid()) + '\n')
if name == 'gnome-keyring-daemon':
    with open(os.path.join(here, 'keyring-stdin'), 'wb') as f:
        f.write(sys.stdin.buffer.read())
for arg in sys.argv[1:]:
    for flag, line in (('-displayfd', 'DISPLAY'), ('--print-address=', 'ADDRESS')):
        if arg.startswith(flag):
            fd = int(arg.split('=', 1)[1]) if '=' in arg else int(sys.argv[sys.argv.index(arg) + 1])
            text = {'DISPLAY': open(os.path.join(here, 'display')).read().strip() if os.path.exists(
                os.path.join(here, 'display')) else '47', 'ADDRESS': 'unix:path=/run/ce-browser/bus,guid=x'}[line]
            os.write(fd, (text + '\n').encode())
            os.close(fd)
if os.path.exists(os.path.join(here, 'die-' + name)):
    sys.exit(4)
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(1)
'''


def write_program(path, text):
    path.write_text(text.replace('PYTHON', sys.executable))
    path.chmod(0o755)
    return path


class Layout:
    """Every launcher path in one temporary folder, patched for the duration of a with-block."""

    def __init__(self, *, policy=True, download_mount_ok=True):
        self.t = tempfile.TemporaryDirectory()
        self.download_mount_ok = download_mount_ok
        self.root = pathlib.Path(self.t.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        run = self.root / 'run'
        (run / 'runtime').mkdir(parents=True)
        (self.root / 'proc').mkdir()
        (self.root / 'proc/self').symlink_to('/proc/self')
        self.paths = dict(RUNTIME=run, XAUTH=run / 'xauth', VNC_SOCKET=run / 'vnc.sock', CDP_SOCKET=run / 'cdp.sock',
                          BUS_SOCKET=run / 'bus', XDG_RUNTIME=run / 'runtime', HOME=self.root / 'home',
                          DATA=self.root / 'data', PROFILE=self.root / 'data/profiles/j3w1',
                          SESSION=self.root / 'data/session', STATE=self.root / 'state',
                          DOWNLOADS=self.root / 'Downloads/ce-browser', SETTINGS=self.root / 'etc/browser.json',
                          NATIVE_HOSTS=self.root / 'etc/native-messaging-hosts',
                          CHROMIUM_POLICY=self.root / 'etc/chromium/policies/managed/ce-browser.json',
                          CHROMIUM=self.bin / 'chromium', XVNC=self.bin / 'Xvnc', OPENBOX=self.bin / 'openbox',
                          DBUS_DAEMON=self.bin / 'dbus-daemon', KEYRING_DAEMON=self.bin / 'gnome-keyring-daemon',
                          BUSCTL=self.bin / 'busctl', CLOSE_GRACE=2, TERM_GRACE=1, START_TIMEOUT=5,
                          ROLLBACK_MARGIN=0, PROC=self.root / 'proc')
        self.log = self.bin / 'chrome.log'
        if policy:
            target = self.paths['CHROMIUM_POLICY']
            target.parent.mkdir(parents=True)
            target.write_text(RENDERED_POLICY)
            target.chmod(0o644)
            for folder in target.parents:
                if folder == self.root:
                    break
                folder.chmod(0o755)

    def __enter__(self):
        self.stack = contextlib.ExitStack()
        for name, value in self.paths.items():
            self.stack.enter_context(patch.object(L, name, value))
        self.stack.enter_context(patch.dict(os.environ, {'NOTIFY_SOCKET': ''}))
        # The disposable policy is the fixture's trusted root; keep ownership checks below it real.
        root_owned = L._root_owned
        self.real_root_owned = root_owned
        def fixture_owned(path, uid, *, chain=True):
            path = pathlib.Path(path)
            if self.paths['CHROMIUM_POLICY'].parent in (path, *path.parents):
                parts = [path] + ([p for p in path.parents if p == self.root or self.root in p.parents] if chain else [])
                return all(root_owned(p, os.getuid(), chain=False) for p in parts)
            return root_owned(path, uid, chain=chain)
        self.stack.enter_context(patch.object(L, '_root_owned', fixture_owned))
        if self.download_mount_ok:
            self.stack.enter_context(patch.object(
                L.download_cap, 'check_in_unit_mount',
                return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'mocked 2 GB mount',
                              'mountpoint': str(self.paths['DOWNLOADS']),
                              'limit_bytes': L.download_cap.LIMIT_BYTES},
            ))
        return self

    def __exit__(self, *exc):
        self.stack.close()
        self.reap()
        self.t.cleanup()

    def reap(self):
        """Whatever a fake program left running (a failed test) is killed, never orphaned."""
        pids = self.bin / 'pids'
        for line in (pids.read_text().split() if pids.exists() else []):
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(line), signal.SIGKILL)

    def profile(self, marker=True, last=None):
        p = self.paths['PROFILE']
        p.mkdir(parents=True)
        if marker:
            (p / L.MARKER).write_text(json.dumps({'schema': 1, 'kind': 'ce-browser-profile', 'profile': 'j3w1'}))
        if last:
            (p / 'Last Version').write_text(last)
        return p

    def chromium(self, mode=''):
        write_program(self.paths['CHROMIUM'], FAKE_CHROMIUM)
        if mode:
            (self.bin / 'mode').write_text(mode)

    def chrome_lines(self, prefix='IN '):
        if not self.log.exists():
            return []
        return [json.loads(line[len(prefix):]) for line in self.log.read_text().splitlines() if line.startswith(prefix)]

    def bridge_commands(self):
        return [m for m in self.chrome_lines() if isinstance(m.get('id'), int) and m['id'] >= L.BRIDGE_IDS]


def unlocked(*a, **k):
    return 'unlocked', '/org/freedesktop/secrets/collection/login'


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        self.path = pathlib.Path(self.t.name) / 'browser.json'

    def write(self, data, mode=0o644):
        self.path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        self.path.chmod(mode)

    def read(self):
        return L.read_settings(self.path, trusted_uid=os.getuid())

    def test_an_absent_file_is_the_default(self):
        self.assertEqual(self.read(), L.DEFAULT_SETTINGS)
        self.assertIsNone(L.DEFAULT_SETTINGS['extension'], 'the autofill extension is absent until it ships')

    def test_a_configured_extension_and_native_host_are_read(self):
        self.write({'schema': 1, 'extension': '/usr/local/lib/ce-dev/browser/extension', 'native_host': 'ce.autofill'})
        self.assertEqual(self.read()['native_host'], 'ce.autofill')

    def test_unsafe_or_malformed_settings_refuse(self):
        cases = {'group-writable': ({'schema': 1}, 0o664), 'not json': ('{', 0o644),
                 'unknown key': ({'schema': 1, 'flags': ['--no-sandbox']}, 0o644),
                 'wrong schema': ({'schema': 2}, 0o644),
                 'relative extension': ({'schema': 1, 'extension': 'ext'}, 0o644),
                 'comma in extension': ({'schema': 1, 'extension': '/a,/b'}, 0o644),
                 'unnormalized extension': ({'schema': 1, 'extension': '/a/../b'}, 0o644),
                 'bad host name': ({'schema': 1, 'native_host': '../x'}, 0o644)}
        for name, (data, mode) in cases.items():
            with self.subTest(name):
                self.write(data, mode)
                with self.assertRaises(L.Refusal) as e:
                    self.read()
                self.assertEqual(e.exception.code, L.EXIT_SETTINGS)

    def test_a_file_root_does_not_own_is_refused(self):
        self.write({'schema': 1})
        with self.assertRaises(L.Refusal):
            L.read_settings(self.path, trusted_uid=os.getuid() + 1)

    def test_a_link_is_never_followed(self):
        real = pathlib.Path(self.t.name) / 'real.json'
        real.write_text(json.dumps({'schema': 1}))
        self.path.symlink_to(real)
        with self.assertRaises(L.Refusal):
            self.read()


    def test_main_refuses_capture_settings(self):
        self.write({'schema': 1, 'captures': 'safe'})
        with self.assertRaises(L.Refusal):
            self.read()


class PreflightTests(unittest.TestCase):
    """Each refusal: its exit code, a clear reason, and nothing created."""

    def run_preflight(self, layout, settings=None, **kw):
        with patch.object(L, 'keystore_state', kw.pop('keystore', unlocked)):
            return L.preflight(settings or dict(L.DEFAULT_SETTINGS), trusted_uid=os.getuid(), **kw)

    def refusal(self, layout, code, **kw):
        with self.assertRaises(L.Refusal) as e:
            self.run_preflight(layout, **kw)
        self.assertEqual(e.exception.code, code, str(e.exception))
        self.assertIn(code, L.REFUSALS)
        return str(e.exception)

    def test_a_missing_profile_is_refused_and_never_created(self):
        with Layout() as lay:
            lay.chromium()
            text = self.refusal(lay, L.EXIT_PROFILE_MISSING)
            self.assertFalse(lay.paths['PROFILE'].exists())
            self.assertFalse(lay.paths['DATA'].exists())
            self.assertIn('never created', text)

    def test_a_linked_profile_is_refused_as_missing(self):
        with Layout() as lay:
            lay.chromium()
            elsewhere = lay.root / 'elsewhere'
            elsewhere.mkdir()
            lay.paths['PROFILE'].parent.mkdir(parents=True)
            lay.paths['PROFILE'].symlink_to(elsewhere)
            self.refusal(lay, L.EXIT_PROFILE_MISSING)

    def test_a_profile_without_the_ce_marker_is_refused(self):
        for marker in (None, {'schema': 1, 'kind': 'something-else', 'profile': 'j3w1'}):
            with self.subTest(marker), Layout() as lay:
                lay.chromium()
                p = lay.profile(marker=False)
                if marker:
                    (p / L.MARKER).write_text(json.dumps(marker))
                self.refusal(lay, L.EXIT_NOT_CE_PROFILE)

    def test_a_profile_held_by_a_live_chromium_or_another_host_is_refused(self):
        with Layout() as lay:
            lay.chromium()
            p = lay.profile()
            (p / 'SingletonLock').symlink_to(socket.gethostname() + '-4242')
            with patch.object(L, '_pid_alive', return_value=True):
                self.assertIn('in use', self.refusal(lay, L.EXIT_PROFILE_IN_USE))
            (p / 'SingletonLock').unlink()
            (p / 'SingletonLock').symlink_to('another-host-4242')
            self.refusal(lay, L.EXIT_PROFILE_IN_USE)

    def test_a_stale_lock_is_left_to_chromium(self):
        with Layout() as lay:
            lay.chromium()
            p = lay.profile()
            (p / 'LOCK').touch()            # a database lock file a used profile keeps; the kernel shows it free
            (p / 'SingletonLock').symlink_to(socket.gethostname() + '-4242')
            with patch.object(L, '_pid_alive', return_value=False):
                self.assertEqual(self.run_preflight(lay)['lock'], 'stale')
            self.assertTrue((p / 'SingletonLock').is_symlink(), 'the launcher never removes the lock')

    def test_an_unproven_profile_is_a_retried_failure_and_a_held_one_is_final(self):
        """Unknown exits 255, outside RestartPreventExitStatus=10-18, so the unit retries it; a holder stays 13."""
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            for state, code in (('unknown', L.EXIT_PROFILE_UNKNOWN), ('live', L.EXIT_PROFILE_IN_USE)):
                with self.subTest(state=state), patch.object(L, 'lock_state', return_value={'state': state, 'detail': 'x'}):
                    with self.assertRaises(L.Refusal) as caught:
                        self.run_preflight(lay)
                    self.assertEqual(caught.exception.code, code)
                    self.assertIn('retries' if state == 'unknown' else 'in use', str(caught.exception))
                    self.assertEqual(code in L.REFUSALS, state == 'live', 'REFUSALS are never restarted')

    def test_a_live_pid_is_one_whose_program_is_chromium(self):
        with tempfile.TemporaryDirectory() as d:
            fake = pathlib.Path(d) / 'chromium-fake'
            # Copy the Python binary rather than /bin/sleep: on Ubuntu 26.04 /bin/sleep is a multicall
            # coreutils binary that refuses to run under an unknown argv[0] like 'chromium-fake'.
            shutil.copyfile(os.path.realpath(sys.executable), fake)
            fake.chmod(0o755)
            p = subprocess.Popen(
                [str(fake), '-I', '-c', 'import sys; print("ready", flush=True); sys.stdin.read()'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(p.stdout.readline(), 'ready\n')
                self.assertTrue(L._pid_alive(p.pid))
            finally:
                p.stdin.close()
                p.stdout.close()
                p.kill()
                p.wait()
            self.assertFalse(L._pid_alive(p.pid))
        self.assertFalse(L._pid_alive(os.getpid()), 'a reused pid of another program is not a live Chromium')

    def test_a_downgrade_is_refused_and_an_upgrade_is_not(self):
        with Layout() as lay:
            lay.chromium()
            lay.profile(last='155.0.1.2\n')
            text = self.refusal(lay, L.EXIT_DOWNGRADE)
            self.assertIn('154.0.8037.97', text)
            self.assertIn('155.0.1.2', text)
        with Layout() as lay, patch.object(L, 'log'):
            lay.chromium()
            lay.profile(last='153.0.9999.1\n')
            self.assertEqual(self.run_preflight(lay)['last_version'], '153.0.9999.1')

    def test_a_missing_chromium_is_refused(self):
        with Layout() as lay:
            lay.profile()
            self.refusal(lay, L.EXIT_PROGRAM)

    def test_a_key_store_that_is_not_unlocked_is_refused(self):
        for state in ('locked', 'absent', 'unreachable'):
            with self.subTest(state), Layout() as lay:
                lay.chromium()
                lay.profile()
                text = self.refusal(lay, L.EXIT_KEYSTORE, keystore=lambda *a, **k: (state, 'detail'))
                self.assertIn(state, text)

    def write_policy(self, lay, policy=None):
        path = lay.paths['CHROMIUM_POLICY']
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(policy if policy is not None else TEMPLATE_POLICY))
        return path

    def test_a_configured_extension_or_native_host_must_be_there_and_roots(self):
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            ext = lay.root / 'ext'
            settings = dict(L.DEFAULT_SETTINGS, extension=str(ext))
            self.refusal(lay, L.EXIT_EXTENSION, settings=settings)
            ext.mkdir()
            (ext / 'manifest.json').write_text('{}')
            # Owned by the test user, and its parents by root or the test user: not root's alone.
            self.refusal(lay, L.EXIT_EXTENSION, settings=settings)
            with patch.object(L, '_root_owned', return_value=True):
                self.write_policy(lay)
                self.run_preflight(lay, settings=settings)
                host = dict(settings, native_host='ce.autofill')
                self.assertIn('native-messaging manifest', self.refusal(lay, L.EXIT_EXTENSION, settings=host))
                lay.paths['NATIVE_HOSTS'].mkdir(parents=True)
                (lay.paths['NATIVE_HOSTS'] / 'ce.autofill.json').write_text('{}')
                self.run_preflight(lay, settings=host)

    def test_the_policy_validation_is_unconditional(self):
        """The native file boundary is required even without an extension or native host."""
        with Layout(policy=False) as lay, patch.object(L, '_root_owned', return_value=True):
            lay.chromium()
            lay.profile()
            ext = lay.root / 'ext'
            ext.mkdir()
            (ext / 'manifest.json').write_text('{}')
            lay.paths['NATIVE_HOSTS'].mkdir(parents=True)
            (lay.paths['NATIVE_HOSTS'] / 'ce.autofill.json').write_text('{}')
            for name, settings in (('extension', dict(L.DEFAULT_SETTINGS, extension=str(ext))),
                                   ('native host', dict(L.DEFAULT_SETTINGS, native_host='ce.autofill')),
                                   ('both', dict(L.DEFAULT_SETTINGS, extension=str(ext), native_host='ce.autofill'))):
                with self.subTest(name):
                    self.assertIn(str(lay.paths['CHROMIUM_POLICY']), self.refusal(lay, L.EXIT_EXTENSION, settings=settings))
            self.assertIn(str(lay.paths['CHROMIUM_POLICY']), self.refusal(lay, L.EXIT_EXTENSION, settings=dict(L.DEFAULT_SETTINGS)))

    def test_the_policy_must_hold_every_lockdown_element_and_be_roots(self):
        """HOST-2, DELTAB-2 and DELTAB-10: Chromium starts a native-messaging host named in the profile's
        NativeMessagingHosts before the root-owned manifest unless NativeMessagingUserLevelHosts is false, and the
        desktop opens local file pages, the remote-inspection page and the extensions page (Load unpacked) unless the
        policy blocks them."""
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            lay.paths['NATIVE_HOSTS'].mkdir(parents=True)
            (lay.paths['NATIVE_HOSTS'] / 'ce.autofill.json').write_text('{}')
            policy = self.write_policy(lay)
            host = dict(L.DEFAULT_SETTINGS, native_host='ce.autofill')
            blocked = TEMPLATE_POLICY['URLBlocklist']
            wrong = {'not a dict': [False], 'nothing': {}}
            # The cases come from the reviewed template, never from the launcher's own constants. HttpAllowlist is the
            # template's one key that is not a lockdown element: it only lets LAN names stay on plain http (PES #149
            # R12 b), so a policy without it still locks the browser down and is not refused for it.
            for key in [k for k in TEMPLATE_POLICY if k not in ('URLBlocklist', 'HttpAllowlist')]:
                wrong['no ' + key] = {k: v for k, v in TEMPLATE_POLICY.items() if k != key}
            wrong['user-level hosts on'] = dict(TEMPLATE_POLICY, NativeMessagingUserLevelHosts=True)
            wrong['user-level hosts 0'] = dict(TEMPLATE_POLICY, NativeMessagingUserLevelHosts=0)
            wrong['blocklist a string'] = dict(TEMPLATE_POLICY, URLBlocklist='file://*')
            wrong['allowlist too broad'] = dict(TEMPLATE_POLICY, URLAllowlist=['file://*'])
            wrong['other instance allowlist'] = dict(TEMPLATE_POLICY, URLAllowlist=['file:///home/j3w1/Downloads/other/.ce-uploads/'])
            for pattern in blocked:
                wrong['without ' + pattern] = dict(TEMPLATE_POLICY, URLBlocklist=[b for b in blocked if b != pattern])
            with patch.object(L, '_root_owned', return_value=True):
                for name, text in [(k, json.dumps(v)) for k, v in wrong.items()] + [('not json', 'not json')]:
                    with self.subTest(name):
                        policy.write_text(text)
                        self.refusal(lay, L.EXIT_EXTENSION, settings=host)
                policy.write_text(json.dumps(dict(TEMPLATE_POLICY, SomethingElse=1, URLBlocklist=['http://x'] + blocked)))
                self.run_preflight(lay, settings=host)
                policy.write_text(json.dumps({k: v for k, v in TEMPLATE_POLICY.items() if k != 'HttpAllowlist'}))
                self.run_preflight(lay, settings=host)
            # R12 c: the template's SSLErrorOverrideAllowed false is required (a policy without it is refused above), and the
            # per-host list never sits in OM Browser's own policy: it would open those hosts for good.
            with patch.object(L, '_root_owned', return_value=True):
                for name, text in (('override allowed', dict(TEMPLATE_POLICY, SSLErrorOverrideAllowed=True)),
                                   ('override 0', dict(TEMPLATE_POLICY, SSLErrorOverrideAllowed=0)),
                                   ('a per-host list', dict(TEMPLATE_POLICY, SSLErrorOverrideAllowedForOrigins=[]))):
                    with self.subTest(name):
                        policy.write_text(json.dumps(text))
                        self.refusal(lay, L.EXIT_EXTENSION, settings=host)
                policy.write_text(json.dumps(TEMPLATE_POLICY))
                self.run_preflight(lay, settings=host)
            # The manifest passes as root's; the policy, owned by the test user, does not: refused for the policy.
            with patch.object(L, '_root_owned', side_effect=lambda path, uid, **kw: pathlib.Path(path) != policy):
                self.assertIn(str(policy), self.refusal(lay, L.EXIT_EXTENSION, settings=host))
            with patch.object(L, '_root_owned', lay.real_root_owned):
                self.assertFalse(L.policy_in_place(trusted_uid=0))

    def test_the_template_policy_is_what_the_launcher_requires(self):
        """The policy every release stages passes the launcher's check, which itself requires the reviewed set. PES #149
        R12 c deliberately adds SSLErrorOverrideAllowed false: nobody clicks through a certificate error by default."""
        self.assertNotIn('@', RENDERED_POLICY)
        self.assertEqual(L.REQUIRED_POLICY, {'NativeMessagingUserLevelHosts': False, 'SSLErrorOverrideAllowed': False})
        self.assertEqual(L.FORBIDDEN_POLICY, ('SSLErrorOverrideAllowedForOrigins',))
        self.assertFalse([k for k in L.FORBIDDEN_POLICY if k in TEMPLATE_POLICY])
        self.assertEqual(L.REQUIRED_BLOCKED, ('.dev.example.com', 'file://*', 'chrome://inspect', 'chrome://extensions',
                                              'chrome-extension://mknacpmbegbabgjfeficomijcpacbidb',
                                              'chrome://serviceworker-internals'))
        for key, value in L.REQUIRED_POLICY.items():
            self.assertIs(type(TEMPLATE_POLICY[key]), type(value), key)
            self.assertEqual(TEMPLATE_POLICY[key], value, key)
        self.assertEqual([b for b in L.REQUIRED_BLOCKED if b not in TEMPLATE_POLICY['URLBlocklist']], [])
        self.assertEqual(TEMPLATE_POLICY['URLAllowlist'], ['file:///home/j3w1/Downloads/ce-browser/.ce-uploads/session-'])

    def test_the_certificate_window_beside_the_policy_is_one_key_for_at_most_one_host(self):
        """PES #149 R12 c: Chromium reads every file of its managed-policy folder. Beside OM Browser's policy the folder
        holds at most the secrets broker's certificate window (ce_pm_api.CERT_WINDOW_FILE, bound with the folder):
        root's alone, exactly SSLErrorOverrideAllowedForOrigins, at most one host. An open window passes (the browser may
        start while the controller applies an exception); anything else in the folder stops the start."""
        import ce_pm_api
        import ce_password_manager as pm
        self.assertEqual(L.CERT_WINDOW_NAME, pathlib.Path(ce_pm_api.CERT_WINDOW_FILE).name)
        self.assertEqual(L.CERT_WINDOW_KEY, ce_pm_api.CERT_WINDOW_KEY)
        self.assertEqual(L.CERT_WINDOW_S, ce_pm_api.CERT_WINDOW_S)
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            lay.paths['NATIVE_HOSTS'].mkdir(parents=True)
            (lay.paths['NATIVE_HOSTS'] / 'ce.autofill.json').write_text('{}')
            policy = self.write_policy(lay)
            window = policy.parent / L.CERT_WINDOW_NAME
            host = dict(L.DEFAULT_SETTINGS, native_host='ce.autofill')
            with patch.object(L, '_root_owned', return_value=True):
                for text in (pm.WINDOW_CLOSED, pm.window_text(['192.168.99.20']), pm.window_text(['fd00::5'])):
                    with self.subTest(text):
                        window.write_bytes(text)
                        self.run_preflight(lay, settings=host)
                (policy.parent / ('.' + L.CERT_WINDOW_NAME + '.0a1b.tmp')).write_text('{}')
                self.run_preflight(lay, settings=host)        # an atomic write in progress
                (policy.parent / ('.' + L.CERT_WINDOW_NAME + '.0a1b.tmp')).unlink()
                for name, text in (('two hosts', pm.window_text(['192.168.99.20', 'nas.lan'])),
                                   ('another key', json.dumps({'SSLErrorOverrideAllowed': True})),
                                   ('a second key', json.dumps({L.CERT_WINDOW_KEY: [], 'URLAllowlist': ['*']})),
                                   ('not a list', json.dumps({L.CERT_WINDOW_KEY: '192.168.99.20'})),
                                   ('not json', 'nope')):
                    with self.subTest(name):
                        window.write_text(text if isinstance(text, str) else text.decode())
                        self.refusal(lay, L.EXIT_EXTENSION, settings=host)
                window.write_bytes(pm.WINDOW_CLOSED)
                (policy.parent / 'other.json').write_text('{"SSLErrorOverrideAllowed": true}')
                self.refusal(lay, L.EXIT_EXTENSION, settings=host)
                (policy.parent / 'other.json').unlink()
                self.run_preflight(lay, settings=host)
                # PR B review B6: a window that has held a host past its 60 s and the guard's grace stops the start;
                # a closed one never does, however old.
                window.write_bytes(pm.window_text(['192.168.99.20']))
                old = time.time() - L.CERT_WINDOW_S - L.CERT_WINDOW_GRACE - 5
                os.utime(window, (old, old))
                self.refusal(lay, L.EXIT_EXTENSION, settings=host)
                window.write_bytes(pm.WINDOW_CLOSED)
                os.utime(window, (old, old))
                self.run_preflight(lay, settings=host)
            with patch.object(L, '_root_owned', side_effect=lambda path, uid, **kw: pathlib.Path(path) != window):
                self.refusal(lay, L.EXIT_EXTENSION, settings=host)

    def test_a_future_certificate_window_is_stale_after_a_clock_step_back(self):
        """Re-check B3: the launcher also fails closed if wall time moves behind the window's mtime."""
        import ce_password_manager as pm
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            lay.paths['NATIVE_HOSTS'].mkdir(parents=True)
            (lay.paths['NATIVE_HOSTS'] / 'ce.autofill.json').write_text('{}')
            policy = self.write_policy(lay)
            window = policy.parent / L.CERT_WINDOW_NAME
            now = time.time()
            with patch.object(L, '_root_owned', return_value=True):
                for ahead in (6, 3600):
                    window.write_bytes(pm.window_text(['nas.lan']))
                    os.utime(window, (now + ahead, now + ahead))
                    self.assertIsNotNone(L.stale_window(now=now))
                    error = self.refusal(lay, L.EXIT_EXTENSION, settings=dict(L.DEFAULT_SETTINGS, native_host='ce.autofill'))
                    self.assertIn('timestamp', str(error))
                os.utime(window, (now + 4, now + 4))
                self.assertIsNone(L.stale_window(now=now))
                window.write_bytes(pm.WINDOW_CLOSED)
                os.utime(window, (now + 3600, now + 3600))
                self.assertIsNone(L.stale_window(now=now), 'a closed file is closed even after a clock step')

    def test_chromium_waits_until_an_open_certificate_window_is_closed(self):
        """#1341: a Chromium started with the window open can keep the exception long after the close."""
        import ce_password_manager as pm

        async def wait(window, *, closes=None, stops=None):
            stop = asyncio.Event()
            if closes:
                asyncio.get_running_loop().call_later(closes, window.write_bytes, pm.WINDOW_CLOSED)
            if stops:
                asyncio.get_running_loop().call_later(stops, stop.set)
            await asyncio.wait_for(L.wait_for_closed_window(stop), 10)
            return L._window_opened() is None

        with Layout() as lay, patch.object(L, 'log') as log, patch.object(L, 'notify') as notify:
            window = self.write_policy(lay).parent / L.CERT_WINDOW_NAME
            self.assertTrue(asyncio.run(wait(window)), 'no window file')
            window.write_bytes(pm.WINDOW_CLOSED)
            self.assertTrue(asyncio.run(wait(window)))
            log.assert_not_called()
            window.write_bytes(pm.window_text(['nas.lan']))
            self.assertTrue(asyncio.run(wait(window, closes=0.4)), 'it returned while the window was open')
            log.assert_called_once()
            notify.assert_called_once_with('EXTEND_TIMEOUT_USEC=195000000')
            window.write_bytes(pm.window_text(['nas.lan']))
            self.assertFalse(asyncio.run(wait(window, stops=0.4)), 'a stop ends the wait')
            with patch.object(L, 'CERT_WINDOW_S', 0), patch.object(L, 'CERT_WINDOW_GRACE', 0.4), \
                    self.assertRaises(L.Refusal) as refused:
                asyncio.run(wait(window))
            self.assertIn('still open', str(refused.exception))
            self.assertIn('systemctl start ce-browser-cert-window.service', str(refused.exception))

    def test_an_open_certificate_window_stops_the_start_before_chromium(self):
        async def never(stop):
            raise L.Refusal(L.EXIT_EXTENSION, 'still open')
        with patch.object(L, 'read_settings', return_value={}), \
                patch.object(L, 'preflight', return_value={}), patch.object(L, 'wait_for_closed_window', never), \
                patch.object(L, 'remove_socket') as after, patch.object(L, 'notify'), patch.object(L, 'log'):
            self.assertEqual(asyncio.run(L.run_browser(asyncio.Event())), L.EXIT_EXTENSION)

            async def stopped(stop):
                stop.set()
            with patch.object(L, 'wait_for_closed_window', stopped):
                self.assertEqual(asyncio.run(L.run_browser(asyncio.Event())), 0, 'a stop during the wait starts nothing')
        after.assert_not_called()

    def test_a_native_messaging_host_in_the_profile_is_refused_and_left_in_place(self):
        """HOST-2: whatever is at <profile>/NativeMessagingHosts (a folder of manifests, a file, a link, a link to an
        empty folder, a folder holding only a dot-file or a sub-folder, an unreadable folder) stops the start; the
        launcher never removes it."""
        for kind in ('folder', 'file', 'link', 'link-to-empty', 'hidden', 'subfolder', 'unreadable'):
            if kind == 'unreadable' and os.geteuid() == 0:
                continue                                    # root reads a mode-000 folder
            with self.subTest(kind), Layout() as lay:
                lay.chromium()
                target = lay.profile() / 'NativeMessagingHosts'      # Chromium's name for its user-level hosts
                if kind == 'folder':
                    target.mkdir()
                    (target / 'com.example.ce_browser.json').write_text(json.dumps({'path': str(lay.root / 'x')}))
                elif kind == 'file':
                    target.write_text('')
                elif kind == 'hidden':
                    target.mkdir()
                    (target / '.x.json').write_text('{}')
                elif kind == 'subfolder':
                    (target / 'x').mkdir(parents=True)
                elif kind == 'link-to-empty':
                    (lay.root / 'empty').mkdir()
                    target.symlink_to(lay.root / 'empty')
                elif kind == 'unreadable':
                    target.mkdir(mode=0o000)
                else:
                    target.symlink_to(lay.root / 'elsewhere')
                if kind in ('unreadable', 'link'):
                    # An unreadable folder or a dangling link in the profile hides whether a database behind it
                    # is locked: the lock check reads unknown first (exit 255, retried), naming it (lead
                    # decisions R4-F1 and R5-F2).
                    with self.assertRaises(L.Refusal) as caught:
                        self.run_preflight(lay)
                    self.assertEqual(caught.exception.code, L.EXIT_PROFILE_UNKNOWN)
                    text = str(caught.exception)
                else:
                    text = self.refusal(lay, L.EXIT_EXTENSION)
                self.assertIn('NativeMessagingHosts', text)
                self.assertTrue(os.path.lexists(target), 'never removed')

    def test_the_empty_native_messaging_folder_chromium_makes_does_not_stop_a_start(self):
        """Chromium makes <profile>/NativeMessagingHosts, empty, the first time it runs a profile: 4.4.0 and 4.4.1
        refused every later start for it (live on dev, 2026-10-15). An empty link target is still refused above."""
        with Layout() as lay:
            lay.chromium()
            (lay.profile() / 'NativeMessagingHosts').mkdir(mode=0o700)
            self.run_preflight(lay)

    def test_the_order_is_settings_profile_marker_lock_version_keystore_extension(self):
        with Layout() as lay:
            lay.chromium()
            self.refusal(lay, L.EXIT_PROFILE_MISSING, keystore=lambda *a, **k: ('locked', 'x'))


def browser_state(lay):
    """A profile that ran Chromium 153 and a session, with something of every kind a copy leaves out."""
    p = lay.profile(last='153.0.9999.1\n')
    files = {'Local State': '{"profile": {"info_cache": {"Default": {"name": "j3w1"}}}}',
             'Default/Cookies': 'cookies', 'Default/Preferences': '{}', 'Default/Sessions/Session_1': 'tabs',
             'Default/Local Storage/leveldb/000003.log': 'site data',
             'Default/Service Worker/CacheStorage/abc/index': 'cache api data is site data',
             'Default/Cache/Cache_Data/data_0': 'http cache', 'Default/Code Cache/js/index': 'code cache',
             'GrShaderCache/data_0': 'shader', 'Default/Local Storage/leveldb/LOCK': '',
             '.org.chromium.Chromium.Ab12Cd': 'half written', 'Crashpad/pending/x.dmp': 'dump'}
    for rel, text in files.items():
        (p / rel).parent.mkdir(parents=True, exist_ok=True)
        (p / rel).write_text(text)
    os.utime(p / 'Default/Cookies', (1_700_000_000, 1_700_000_000))
    (p / 'SingletonLock').symlink_to(socket.gethostname() + '-999999')
    secret = lay.root / 'outside-secret'
    secret.write_text('never copied through a link')
    (p / 'Default/linked').symlink_to(secret)
    session = lay.paths['SESSION']
    for rel, text in {'data/keyrings/login.keyring': 'keyring', 'data/pki/nssdb/cert9.db': 'nss',
                      'config/chromium/Crash Reports/settings.dat': 'crash', 'cache/mesa_shader_cache/x': 'mesa'}.items():
        (session / rel).parent.mkdir(parents=True, exist_ok=True)
        (session / rel).write_text(text)
    return p


class RollbackCopyTests(unittest.TestCase):
    """The upgrade rollback copy: taken before a newer Chromium first runs the profile, once per version
    change, earlier copies kept (the launcher deletes nothing in rollback/), and a start refused (exit 18)
    when it cannot be completed."""

    def setUp(self):
        self.lay = Layout().__enter__()
        self.addCleanup(self.lay.__exit__, None, None, None)
        self.lay.chromium()
        self.logs = []
        log = patch.object(L, 'log', self.logs.append)
        log.start()
        self.addCleanup(log.stop)

    def preflight(self, keystore=unlocked):
        with patch.object(L, 'keystore_state', keystore), patch.object(L, '_pid_alive', return_value=False):
            return L.preflight(dict(L.DEFAULT_SETTINGS), trusted_uid=os.getuid())

    def copies(self):
        root = L.rollback_root()
        return sorted(p.name for p in root.iterdir()) if root.is_dir() else []

    def _held_folder(self, dir_fd):
        st = os.fstat(dir_fd)
        for entry in L.rollback_root().iterdir():
            if os.path.samestat(os.lstat(entry), st):
                return entry
        self.fail('held rollback folder not found in rollback_root()')

    def test_an_upgrade_copies_the_profile_and_session_without_what_chromium_rebuilds(self):
        p = browser_state(self.lay)
        facts = self.preflight()
        made = facts['rollback']
        self.assertTrue(made['taken'])
        folder = pathlib.Path(made['path'])
        self.assertEqual(folder.parent, self.lay.paths['DATA'] / 'rollback')
        self.assertRegex(folder.name, r'^153\.0\.9999\.1-\d{8}T\d{6}Z$')
        kept = sorted(str(f.relative_to(folder)) for f in folder.rglob('*') if f.is_file())
        self.assertEqual(kept, ['profile/' + r for r in (
            '.ce-browser-profile', 'Default/Cookies', 'Default/Local Storage/leveldb/000003.log', 'Default/Preferences',
            'Default/Service Worker/CacheStorage/abc/index', 'Default/Sessions/Session_1', 'Last Version', 'Local State')]
            + ['rollback.json', 'session/data/keyrings/login.keyring', 'session/data/pki/nssdb/cert9.db'])
        self.assertFalse(any(f.is_symlink() for f in folder.rglob('*')), 'links are never copied or followed')
        self.assertEqual((folder / 'profile/Default/Cookies').read_text(), 'cookies')
        self.assertEqual((folder / 'profile/Default/Cookies').stat().st_mtime, 1_700_000_000)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        record = json.loads((folder / 'rollback.json').read_text())
        self.assertEqual((record['from_version'], record['to_version'], record['files'], record['roots']),
                         ('153.0.9999.1', '154.0.8037.97', 10, ['profile', 'session']))
        self.assertEqual(record['excluded'], {'caches': 4, 'locks': 2, 'crash-dumps': 2, 'temporary': 1,
                                              'not-regular': 1})
        self.assertEqual(record['bytes'], sum(f.stat().st_size for f in folder.rglob('*')
                                              if f.is_file() and f.name != 'rollback.json'))
        self.assertTrue((p / 'Default/Cache/Cache_Data/data_0').exists(), 'the profile itself is untouched')
        self.assertTrue(any('Took the upgrade rollback copy' in line and 'not a backup' in line for line in self.logs))

    @patch.object(L.time, 'strftime', lambda *a: '20261014T000000Z')
    def test_the_same_version_change_is_copied_once(self):
        browser_state(self.lay)
        first = self.preflight()['rollback']
        again = self.preflight()['rollback']
        self.assertEqual((again['taken'], again['path']), (False, first['path']))
        self.assertEqual(len(self.copies()), 1)
        # The old Chromium ran the profile since (a rollback was restored): that copy is stale.
        later = time.time() + 5
        os.utime(L.PROFILE / 'Last Version', (later, later))
        third = self.preflight()['rollback']
        self.assertTrue(third['taken'])
        self.assertNotEqual(third['path'], first['path'], 'a same-second copy gets a distinct name')
        self.assertEqual(self.copies(), sorted([pathlib.Path(first['path']).name, pathlib.Path(third['path']).name]))

    def test_a_new_version_change_keeps_earlier_copies_and_reports_count_and_total(self):
        browser_state(self.lay)
        (L.PROFILE / 'Last Version').write_text('152.0.1.1\n')
        first = self.preflight()['rollback']
        (L.PROFILE / 'Last Version').write_text('153.0.9999.1\n')
        second = self.preflight()['rollback']
        self.assertTrue(second['taken'])
        self.assertEqual(self.copies(), sorted([pathlib.Path(first['path']).name, pathlib.Path(second['path']).name]))
        self.assertFalse(any('Removed the earlier rollback copy' in line for line in self.logs))
        status = L.rollback_status()
        self.assertEqual((status['from_version'], status['to_version'], status['path']),
                         ('153.0.9999.1', '154.0.8037.97', second['path']))
        self.assertEqual(status['count'], 2)
        self.assertEqual(status['total_bytes'], first['bytes'] + second['bytes'])
        self.assertIsInstance(status['oldest_age_seconds'], int)
        self.assertGreaterEqual(status['oldest_age_seconds'], 0)
        self.assertEqual(stat.S_IMODE(L.rollback_root().stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(pathlib.Path(second['path']).stat().st_mode), 0o700)
        self.assertIsInstance(status['bytes'], int)
        self.assertIn('not a backup', status['note'])

    def test_no_copy_on_equal_versions_a_first_run_or_a_downgrade(self):
        p = browser_state(self.lay)
        for last in ('154.0.8037.97\n', None):
            with self.subTest(last):
                if last:
                    (p / 'Last Version').write_text(last)
                else:
                    (p / 'Last Version').unlink()
                self.assertIsNone(self.preflight()['rollback'])
                self.assertFalse(L.rollback_root().exists())
        (p / 'Last Version').write_text('155.0.0.1\n')
        with self.assertRaises(L.Refusal) as e:
            self.preflight()
        self.assertEqual(e.exception.code, L.EXIT_DOWNGRADE)
        self.assertFalse(L.rollback_root().exists(), 'the downgrade refusal copies nothing')

    def test_a_start_another_check_refuses_copies_nothing(self):
        browser_state(self.lay)
        with self.assertRaises(L.Refusal) as e:
            self.preflight(keystore=lambda *a, **k: ('locked', 'x'))
        self.assertEqual(e.exception.code, L.EXIT_KEYSTORE)
        self.assertFalse(L.rollback_root().exists())

    def test_a_copy_that_fails_refuses_the_start_and_keeps_the_partial_leftover(self):
        browser_state(self.lay)
        (L.PROFILE / 'Last Version').write_text('152.0.1.1\n')
        kept = self.preflight()['rollback']['path']
        (L.PROFILE / 'Last Version').write_text('153.0.9999.1\n')
        real, calls = L.copy_file, []

        def failing(*a):
            calls.append(a)
            if len(calls) == 3:
                raise OSError(28, 'No space left on device')
            return real(*a)
        with patch.object(L, 'copy_file', failing), self.assertRaises(L.Refusal) as e:
            self.preflight()
        self.assertEqual(e.exception.code, L.EXIT_ROLLBACK)
        self.assertIn('No space left on device', str(e.exception))
        self.assertIn('Chromium was not started', str(e.exception))
        [leftover] = L.rollback_leftovers()
        self.assertIn(str(leftover), str(e.exception), 'the failed partial folder is named in the refusal')
        self.assertEqual(self.copies(), sorted([leftover.name, pathlib.Path(kept).name]),
                         'the launcher deletes nothing: both the leftover and the earlier copy stay')
        self.assertEqual([str(f) for f, _ in L.rollback_copies()], [kept])
        self.assertEqual(L.REFUSALS[L.EXIT_ROLLBACK], 'rollback-copy')
        with patch.object(L.shutil, 'disk_usage', return_value=shutil_usage(free=10)), \
             self.assertRaises(L.Refusal) as e:
            self.preflight()
        self.assertEqual(e.exception.code, L.EXIT_ROLLBACK)
        self.assertIn('no room', str(e.exception))

    def test_an_interrupted_copy_is_kept_and_named_by_the_next(self):
        browser_state(self.lay)
        leftover = L.rollback_root() / '.partial-153.0.9999.1-20261014T000000Z'
        (leftover / 'profile').mkdir(parents=True)
        made = self.preflight()['rollback']
        self.assertEqual(self.copies(), sorted([leftover.name, pathlib.Path(made['path']).name]))
        self.assertTrue(any(str(leftover) in line for line in self.logs))

    def test_the_sync_after_the_copy_extends_the_start_timeout_first(self):
        """HOST-7: os.sync() of a large copy on a slow disk can outlast the copy loop's last extension."""
        browser_state(self.lay)
        events = []
        with patch.object(L, 'notify', lambda text: events.append(text)), \
                patch.object(L.os, 'sync', lambda: events.append('SYNC')):
            self.preflight()
        at = events.index('SYNC')
        self.assertGreater(at, 0, 'an extension is sent before the sync')
        before = events[at - 1]
        self.assertTrue(before.startswith('EXTEND_TIMEOUT_USEC='), before)
        self.assertGreaterEqual(int(before.split('=', 1)[1].split('\n')[0]), 60_000_000)

    def test_a_long_copy_extends_the_start_timeout(self):
        browser_state(self.lay)
        sent, clock = [], iter(range(0, 10_000, 10))
        with patch.object(L, 'notify', sent.append), patch.object(L.time, 'monotonic', lambda: next(clock)):
            self.preflight()
        self.assertTrue(sent and all(m.startswith('EXTEND_TIMEOUT_USEC=') for m in sent))

    def test_status_reads_only_complete_copies(self):
        self.assertIsNone(L.rollback_status())
        root = L.rollback_root()
        (root / '.partial-153.0.9999.1-20261014T000000Z').mkdir(parents=True)
        (root / '153.0.9999.1-20261014T000000Z').mkdir()
        (root / 'notes').mkdir()
        self.assertIsNone(L.rollback_status(), 'a folder without its record is not a copy')

    def test_interrupted_copy_leftovers_are_never_deleted_and_named_in_the_log(self):
        """#397 c2: a leftover of an interrupted copy is never deleted by a later start, only named in the log."""
        p = browser_state(self.lay)
        leftover = L.rollback_root() / '.partial-153.0.9999.1-20261014T000000Z'
        (leftover / 'profile').mkdir(parents=True)
        (leftover / 'profile/keep').write_text('keep')
        other = L.rollback_root() / '.partial-unrelated'
        other.mkdir()
        (L.rollback_root() / 'notes').mkdir()
        made = self.preflight()['rollback']
        self.assertTrue(made['taken'])
        self.assertTrue(leftover.is_dir(), 'a leftover of an interrupted copy must never be deleted')
        self.assertEqual((leftover / 'profile/keep').read_text(), 'keep')
        self.assertTrue(other.is_dir(), 'entries of other names must never be deleted')
        self.assertTrue(any(str(leftover) in line for line in self.logs), 'leftover must be named in the log')
        self.assertFalse(any('.partial-unrelated' in line for line in self.logs), 'other names are ignored completely')
        # A non-upgrade start also keeps and names the leftover.
        self.logs.clear()
        (p / 'Last Version').write_text('154.0.8037.97\n')
        self.assertIsNone(self.preflight()['rollback'])
        self.assertTrue(leftover.is_dir(), 'a non-upgrade start must never delete a leftover')
        self.assertTrue(any(str(leftover) in line for line in self.logs), 'non-upgrade start must name the leftover')

    def test_three_interrupted_copy_leftovers_refuse_the_next_upgrade_copy_in_plain_words(self):
        """#397 c2: three leftovers stop the next upgrade copy in plain words so the disk cannot fill up."""
        browser_state(self.lay)
        # Entries of other names do not count toward the three-leftover limit.
        (L.rollback_root() / '.partial-unrelated').mkdir(parents=True)
        (L.rollback_root() / 'notes').mkdir()
        leftovers = []
        for idx in (1, 2):
            folder = L.rollback_root() / f'.partial-153.0.9999.1-20261014T00000{idx}Z'
            (folder / 'profile').mkdir(parents=True)
            leftovers.append(folder)
        # Two leftovers + unrelated entries still allow a copy, then adding a third real leftover refuses.
        made = self.preflight()['rollback']
        self.assertTrue(made['taken'])
        shutil.rmtree(made['path'])
        third = L.rollback_root() / '.partial-153.0.9999.1-20261014T000003Z'
        (third / 'profile').mkdir(parents=True)
        leftovers.append(third)
        with self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        text = str(caught.exception)
        self.assertIn('3', text)
        self.assertIn('leftover', text.lower())
        self.assertIn('Chromium was not started', text)
        for folder in leftovers:
            self.assertIn(folder.name, text)
            self.assertTrue(folder.is_dir(), 'refusing on three leftovers must not delete any of them')
        self.assertEqual(L.rollback_copies(), [], 'no new copy is created when refused')

    def test_a_copy_counts_only_when_every_recorded_folder_is_there(self):
        """#397 c4: a copy whose recorded folder is missing or not a real folder does not count."""
        browser_state(self.lay)
        first = pathlib.Path(self.preflight()['rollback']['path'])
        shutil.rmtree(first / 'session')
        self.assertEqual(L.rollback_copies(), [], 'missing recorded folder must not count')
        self.assertIsNone(L.rollback_status(), 'status must ignore a copy missing a recorded folder')
        (first / 'session').write_text('not a folder')
        self.assertEqual(L.rollback_copies(), [], 'regular file in place of recorded folder must not count')
        (first / 'session').unlink()
        (first / 'session').symlink_to(self.lay.root)
        self.assertEqual(L.rollback_copies(), [], 'symlink in place of recorded folder must not count')
        (first / 'session').unlink()
        second = self.preflight()['rollback']
        self.assertTrue(second['taken'], 'start must take a fresh copy instead of trusting a damaged one')
        self.assertNotEqual(second['path'], str(first))

    def test_a_matching_copy_is_found_even_when_another_copy_has_a_later_date(self):
        """#397 c4: a matching copy is found even when another complete copy has a later date."""
        browser_state(self.lay)
        with patch.object(L.time, 'strftime', lambda *a: '20261014T000000Z'):
            matching = self.preflight()['rollback']
        self.assertTrue(matching['taken'])
        later_copy = L.rollback_root() / '152.0.1.1-20990101T000000Z'
        (later_copy / 'profile').mkdir(parents=True)
        (later_copy / 'session').mkdir(parents=True)
        record = {'schema': 1, 'kind': 'ce-browser-rollback', 'from_version': '152.0.1.1',
                  'to_version': '153.0.9999.1', 'created_at': '2099-01-01T00:00:00Z',
                  'created': time.time() + 3600, 'files': 1, 'bytes': 1, 'excluded': {},
                  'roots': ['profile', 'session']}
        (later_copy / L.ROLLBACK_RECORD).write_text(json.dumps(record))
        again = self.preflight()['rollback']
        self.assertEqual((again['taken'], again['path']), (False, matching['path']))

    def test_an_existing_unreadable_last_version_stops_the_start_and_missing_still_means_new_profile(self):
        """#397 c5: an existing unreadable Last Version refuses with a plain sentence; missing stays a new profile."""
        p = browser_state(self.lay)
        lv = p / 'Last Version'
        lv.unlink()
        facts = self.preflight()
        self.assertIsNone(facts['last_version'])
        self.assertIsNone(facts['rollback'])
        target_version = self.lay.root / 'other-version'
        target_version.write_text('153.0.9999.1\n')
        cases = (
            ('invalid-utf8', lambda: lv.write_bytes(b'\xff\xfe\x00')),
            ('unparseable', lambda: lv.write_text('corrupt\n')),
            ('empty', lambda: lv.write_text('')),
            ('directory', lambda: lv.mkdir()),
            ('symlink', lambda: lv.symlink_to(target_version)),
        )
        for label, make in cases:
            with self.subTest(label):
                if lv.is_dir() and not lv.is_symlink():
                    lv.rmdir()
                elif os.path.lexists(lv):
                    lv.unlink()
                make()
                with self.assertRaises(L.Refusal) as caught:
                    self.preflight()
                self.assertEqual(caught.exception.code, L.EXIT_DOWNGRADE)
                self.assertIn('Last Version', str(caught.exception))
        if os.path.lexists(lv):
            lv.unlink()
        lv.write_text('153.0.9999.1\n')
        lv.chmod(0o000)
        self.addCleanup(lambda: lv.chmod(0o600) if lv.exists() else None)
        if os.geteuid() != 0:
            # a1.6: real lock_state (unmocked) still classifies mode-000 Last Version as EXIT_DOWNGRADE (14).
            with self.assertRaises(L.Refusal) as caught:
                self.preflight()
            self.assertEqual(caught.exception.code, L.EXIT_DOWNGRADE)
            self.assertIn('Last Version', str(caught.exception))
            self.assertIsNone(L.last_version(p), 'status/backup helper last_version() must not raise on unreadable file')
            # An unrelated unreadable file with a readable Last Version still exits EXIT_PROFILE_UNKNOWN (255).
            lv.chmod(0o600)
            cookies = p / 'Default/Cookies'
            cookies.chmod(0o000)
            self.addCleanup(lambda: cookies.chmod(0o600) if cookies.exists() else None)
            with self.assertRaises(L.Refusal) as caught:
                self.preflight()
            self.assertEqual(caught.exception.code, L.EXIT_PROFILE_UNKNOWN)

    def test_copied_root_moved_out_during_sync_refuses_publication_and_deletes_nothing(self):
        """#397 a1.4: if a copied root moves out of the partial during sync, publication refuses and deletes nothing."""
        browser_state(self.lay)
        moved = L.rollback_root() / 'moved-profile'
        real_sync = L.os.sync

        def move_profile_on_sync():
            real_sync()
            [partial] = L.rollback_leftovers()
            os.rename(partial / 'profile', moved)

        with patch.object(L.os, 'sync', move_profile_on_sync), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        self.assertEqual(L.rollback_copies(), [], 'incomplete copy must not be published')
        self.assertTrue(moved.is_dir(), 'moved profile folder must not be deleted')
        self.assertEqual(len(L.rollback_leftovers()), 1, 'partial folder must not be deleted')

    def test_publication_uses_noreplace_and_refuses_if_destination_appears(self):
        """#397 a1.3: an empty destination appearing right before publication is never overwritten."""
        import ce_manage
        browser_state(self.lay)
        real_rename = ce_manage._renameat2
        planted = {}

        def plant_dest_and_rename(dir_fd, src_name, dst_name, flag):
            dest = L.rollback_root() / dst_name
            dest.mkdir(mode=0o700)
            planted['dest'], planted['st'] = dest, os.lstat(dest)
            return real_rename(dir_fd, src_name, dst_name, flag)

        with patch.object(ce_manage, '_renameat2', plant_dest_and_rename), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        self.assertTrue(os.path.samestat(os.lstat(planted['dest']), planted['st']),
                        'existing empty destination must not be replaced')
        leftovers = L.rollback_leftovers()
        partials = [p for p in leftovers if L.ROLLBACK_LEFTOVER.fullmatch(p.name)]
        self.assertEqual(len(partials), 1)
        self.assertIn(planted['dest'], leftovers, 'empty final-named destination must count as unfinished')
        self.assertIn(str(partials[0]), str(caught.exception))
        self.assertEqual(L.rollback_copies(), [])

    def test_unreadable_rollback_folder_allows_non_upgrade_start_and_refuses_upgrade_copy(self):
        """#397 a1.7/a2.7: unreadable rollback/ logs and continues when no copy is needed, refuses exit 18 when a copy is needed."""
        if os.geteuid() == 0:
            return
        p = browser_state(self.lay)
        root = L.rollback_root()
        root.mkdir(mode=0o700)
        root.chmod(0o000)
        self.addCleanup(lambda: root.chmod(0o700) if root.exists() else None)
        (p / 'Last Version').write_text('154.0.8037.97\n')
        self.assertIsNone(self.preflight()['rollback'])
        self.assertTrue(any(str(root) in line for line in self.logs), 'unreadable rollback folder must be logged')
        (p / 'Last Version').write_text('153.0.9999.1\n')
        with self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        root.chmod(0o700)
        real_listdir = L.os.listdir

        def failing_listdir(target):
            if isinstance(target, int) and os.path.samestat(os.fstat(target), os.lstat(root)):
                raise OSError(errno.EIO, 'Input/output error')
            return real_listdir(target)

        with patch.object(L.os, 'listdir', failing_listdir), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)

    def test_fifo_in_place_of_rollback_record_does_not_hang(self):
        """#397 a1.9: a FIFO at rollback.json is ignored without blocking."""
        folder = L.rollback_root() / '153.0.9999.1-20261014T000000Z'
        (folder / 'profile').mkdir(parents=True)
        os.mkfifo(folder / L.ROLLBACK_RECORD)
        self.assertEqual(L.rollback_copies(), [])
        self.assertIsNone(L.rollback_status())

    def test_four_complete_copies_do_not_trigger_the_three_leftover_limit(self):
        """#397: the limit of three counts only .partial- leftovers, never complete older copies."""
        browser_state(self.lay)
        L.rollback_root().mkdir(mode=0o700)
        for idx in (1, 2, 3, 4):
            folder = L.rollback_root() / f'150.0.0.{idx}-2026101{idx}T000000Z'
            (folder / 'profile').mkdir(parents=True, mode=0o700)
            (folder / L.ROLLBACK_RECORD).write_text(json.dumps({
                'schema': 1, 'kind': 'ce-browser-rollback', 'from_version': f'150.0.0.{idx}',
                'to_version': f'151.0.0.{idx}', 'created_at': f'2026-10-1{idx}T00:00:00Z',
                'created': 1.0 + idx, 'files': 1, 'bytes': 10, 'roots': ['profile'],
            }))
        made = self.preflight()['rollback']
        self.assertTrue(made['taken'])
        self.assertEqual(len(L.rollback_copies()), 5)
        self.assertEqual(stat.S_IMODE(L.rollback_root().stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(pathlib.Path(made['path']).stat().st_mode), 0o700)

    def test_post_rename_refusal_counts_as_unfinished_and_blocks_fourth_copy(self):
        """#397 row 3 / a2.1 / a2.3: post-rename swap + mode 0500 writes no record, counts as unfinished, and blocks the fourth copy."""
        import ce_manage
        browser_state(self.lay)
        real_rename = ce_manage._renameat2
        failed_dirs = []
        for idx in (1, 2, 3):
            published = {}

            def swap_and_chmod_after_rename(dir_fd, src_name, dst_name, flag, idx=idx, published=published):
                real_rename(dir_fd, src_name, dst_name, flag)
                dest = L.rollback_root() / dst_name
                moved = L.rollback_root() / f'moved-profile-{idx}'
                os.rename(dest / 'profile', moved)
                (dest / 'profile').mkdir(mode=0o700)
                if os.geteuid() != 0:
                    dest.chmod(0o500)
                    self.addCleanup(lambda p=dest: p.chmod(0o700) if p.exists() else None)
                published['dest'], published['moved'] = dest, moved

            with patch.object(ce_manage, '_renameat2', swap_and_chmod_after_rename), self.assertRaises(L.Refusal) as caught:
                self.preflight()
            self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
            dest = published['dest']
            failed_dirs.append(dest)
            self.assertFalse((dest / L.ROLLBACK_RECORD).exists(), 'no record must be written when check 2 fails')
            self.assertFalse((dest / (L.ROLLBACK_RECORD + '.failed')).exists(), 'no .failed file must be created')
            self.assertTrue(published['moved'].is_dir(), 'nothing must be deleted')
            self.assertEqual(L.rollback_copies(), [], 'failed copy must never count as complete')
            self.assertIn(dest, L.rollback_leftovers(), 'final-named copy without record must count as unfinished')
        self.assertEqual(len(L.rollback_leftovers()), 3)
        with self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        for dest in failed_dirs:
            self.assertIn(dest.name, str(caught.exception))
            self.assertTrue(dest.is_dir(), 'refusing on three failed copies must not delete any of them')
        self.assertEqual(L.rollback_copies(), [])

    def test_torn_rollback_record_is_unfinished_and_not_reused(self):
        """#397 row 4: a torn rollback.json at several cut points stays untouched, counts as unfinished, and is not reused."""
        browser_state(self.lay)
        real_write = L.os.write
        for label, cut_fn in (
            ('empty', lambda raw: 0),
            ('opening-brace', lambda raw: 1),
            ('mid-record', lambda raw: len(raw) // 2),
            ('before-closing-brace', lambda raw: raw.rindex(b'}')),
        ):
            with self.subTest(cut=label):
                if L.rollback_root().exists():
                    shutil.rmtree(L.rollback_root())
                expected = {}

                def torn_write(fd, buf):
                    raw = bytes(buf)
                    if not expected and raw.startswith(b'{') and b'"ce-browser-rollback"' in raw:
                        cut = cut_fn(raw)
                        expected['bytes'] = raw[:cut]
                        if cut:
                            real_write(fd, raw[:cut])
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    return real_write(fd, buf)

                with patch.object(L.os, 'write', torn_write), self.assertRaises(L.Refusal) as caught:
                    self.preflight()
                self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
                [folder] = L.rollback_leftovers()
                self.assertRegex(folder.name, L.ROLLBACK_NAME)
                self.assertEqual((folder / L.ROLLBACK_RECORD).read_bytes(), expected['bytes'],
                                 'torn rollback.json must stay untouched on disk')
                self.assertEqual(L.rollback_copies(), [], 'torn record must never count as complete')
                fresh = self.preflight()['rollback']
                self.assertTrue(fresh['taken'], 'next start must take a new copy instead of reusing a torn record')
                self.assertNotEqual(fresh['path'], str(folder))
                self.assertEqual((folder / L.ROLLBACK_RECORD).read_bytes(), expected['bytes'])
        # A deeply nested JSON record under 64 KiB (RecursionError in json.loads) counts as unfinished, never crashes.
        shutil.rmtree(L.rollback_root())
        deep = L.rollback_root() / '153.0.9999.1-20261014T000000Z'
        (deep / 'profile').mkdir(parents=True, mode=0o700)
        (deep / L.ROLLBACK_RECORD).write_text('[' * 2000 + ']' * 2000)
        self.assertEqual(L.rollback_copies(), [])
        self.assertIsNone(L.rollback_status())
        self.assertEqual(L.rollback_leftovers(), [deep])
        self.assertTrue(self.preflight()['rollback']['taken'])

    def test_existing_rollback_record_is_not_overwritten_and_refuses(self):
        """#397 row 5 / a2.2 / a2.6: an existing rollback.json (unrelated or another copy's valid record) is kept untouched and rejected."""
        p = browser_state(self.lay)
        real_open = L.os.open
        # (a) Unrelated regular file already at rollback.json.
        planted = {}

        def plant_unrelated(path, flags, *args, **kwargs):
            if not planted and path in (L.ROLLBACK_RECORD, '.' + L.ROLLBACK_RECORD + '.new') and (flags & os.O_CREAT):
                folder = self._held_folder(kwargs['dir_fd'])
                planted['folder'] = folder
                (folder / L.ROLLBACK_RECORD).write_bytes(b'foreign-file-do-not-touch')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(L.os, 'open', plant_unrelated), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        self.assertRegex(planted['folder'].name, L.ROLLBACK_NAME)
        self.assertEqual((planted['folder'] / L.ROLLBACK_RECORD).read_bytes(), b'foreign-file-do-not-touch')
        self.assertEqual(L.rollback_copies(), [])
        self.assertIn(planted['folder'], L.rollback_leftovers())
        fresh = self.preflight()['rollback']
        self.assertTrue(fresh['taken'])
        self.assertNotEqual(fresh['path'], str(planted['folder']))
        self.assertEqual((planted['folder'] / L.ROLLBACK_RECORD).read_bytes(), b'foreign-file-do-not-touch')

        # (b) Foreign full valid rollback.json from another copy: preserved by O_EXCL and rejected by root_ids.
        shutil.rmtree(L.rollback_root())
        (p / 'Last Version').write_text('152.0.1.1\n')
        other = pathlib.Path(self.preflight()['rollback']['path'])
        foreign = json.loads((other / L.ROLLBACK_RECORD).read_text())
        self.assertIn('root_ids', foreign)
        foreign.update(from_version='153.0.9999.1', to_version='154.0.8037.97', created=time.time() + 60)
        foreign_bytes = (json.dumps(foreign, indent=1) + '\n').encode()
        (p / 'Last Version').write_text('153.0.9999.1\n')
        planted_valid = {}

        def plant_foreign_valid(path, flags, *args, **kwargs):
            if not planted_valid and path in (L.ROLLBACK_RECORD, '.' + L.ROLLBACK_RECORD + '.new') and (flags & os.O_CREAT):
                folder = self._held_folder(kwargs['dir_fd'])
                planted_valid['folder'] = folder
                (folder / L.ROLLBACK_RECORD).write_bytes(foreign_bytes)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(L.os, 'open', plant_foreign_valid), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        self.assertEqual((planted_valid['folder'] / L.ROLLBACK_RECORD).read_bytes(), foreign_bytes)
        self.assertEqual(L.rollback_status().get('unchecked'), [str(planted_valid['folder'])],
                         'foreign valid record with other copy root_ids must be marked unchecked (kind 2)')
        self.assertEqual(L.rollback_status().get('unchecked_note'), 'not checked against its folders')
        self.assertEqual(L.rollback_leftovers(), [])
        fresh2 = self.preflight()['rollback']
        self.assertTrue(fresh2['taken'], 'kind 2 copy with non-matching root_ids must never be reused')
        self.assertNotIn(fresh2['path'], (str(other), str(planted_valid['folder'])))
        self.assertEqual((planted_valid['folder'] / L.ROLLBACK_RECORD).read_bytes(), foreign_bytes)

    def test_reusing_existing_copy_syncs_and_fsyncs_before_returning(self):
        """#397 row 6: a copy whose writer stopped after writing the whole record but before fsync is synced and fsynced on reuse."""
        browser_state(self.lay)

        class SimulatedKill(BaseException):
            pass

        def kill_before_fsync(fd):
            raise SimulatedKill()

        with patch.object(L.os, 'fsync', kill_before_fsync), self.assertRaises(SimulatedKill):
            self.preflight()
        [(folder, _)] = L.rollback_copies()
        self.assertEqual(L.rollback_leftovers(), [])
        events = []
        real_sync, real_fsync = L.os.sync, L.os.fsync

        def trace_sync():
            events.append(('sync', None))
            return real_sync()

        def trace_fsync(fd):
            st = os.fstat(fd)
            events.append(('fsync', (st.st_dev, st.st_ino)))
            return real_fsync(fd)

        with patch.object(L, 'notify', lambda text: events.append(('notify', text))), \
                patch.object(L.os, 'sync', trace_sync), patch.object(L.os, 'fsync', trace_fsync):
            reused = self.preflight()['rollback']
        self.assertEqual(reused, {'path': str(folder), 'taken': False})
        self.assertIn(('sync', None), events)
        sync_idx = events.index(('sync', None))
        self.assertGreater(sync_idx, 0, 'reuse sync must send a timeout extension before os.sync()')
        self.assertEqual(events[sync_idx - 1][0], 'notify')
        self.assertTrue(events[sync_idx - 1][1].startswith('EXTEND_TIMEOUT_USEC='))
        fsynced_after = [ident for kind, ident in events[sync_idx + 1:] if kind == 'fsync']
        for target in (folder / L.ROLLBACK_RECORD, folder, L.rollback_root()):
            st = os.lstat(target)
            self.assertIn((st.st_dev, st.st_ino), fsynced_after, f'reuse must fsync {target}')

    def test_record_fsync_error_refuses_while_failing_and_reuses_once_healthy(self):
        """#397 row 7: fsync EIO refuses start 1 and every retry while fsync keeps failing, deletes nothing, and reuses once healthy."""
        browser_state(self.lay)
        real_fsync = L.os.fsync
        for fail_at in (1, 2, 3):
            with self.subTest(fsync_call=fail_at):
                if L.rollback_root().exists():
                    shutil.rmtree(L.rollback_root())
                calls = []

                def fail_one_fsync(fd):
                    calls.append(fd)
                    if len(calls) == fail_at:
                        raise OSError(errno.EIO, 'Input/output error')
                    return real_fsync(fd)

                with patch.object(L.os, 'fsync', fail_one_fsync), self.assertRaises(L.Refusal) as caught:
                    self.preflight()
                self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
                [(folder, _)] = L.rollback_copies()
                with patch.object(L.os, 'fsync', side_effect=OSError(errno.EIO, 'Input/output error')):
                    for _ in range(2):
                        with self.assertRaises(L.Refusal) as retry_caught:
                            self.preflight()
                        self.assertEqual(retry_caught.exception.code, L.EXIT_ROLLBACK)
                self.assertEqual([f for f, _ in L.rollback_copies()], [folder], 'nothing must be deleted on fsync failure')
                self.assertEqual(self.preflight()['rollback'], {'path': str(folder), 'taken': False})

    def test_root_swapped_after_rename_check_refuses_and_invalidates_via_root_ids(self):
        """#397 row 8: swapping a root before step 3 refuses step 4; next scan marks it kind 2 (unchecked, never reused, never counts to 3)."""
        browser_state(self.lay)
        real_open = L.os.open
        swapped = {}

        def swap_root_before_record(path, flags, *args, **kwargs):
            if not swapped and path in (L.ROLLBACK_RECORD, '.' + L.ROLLBACK_RECORD + '.new') and (flags & os.O_CREAT):
                folder = self._held_folder(kwargs['dir_fd'])
                moved = L.rollback_root() / 'moved-profile-row8'
                os.rename(folder / 'profile', moved)
                (folder / 'profile').mkdir(mode=0o700)
                swapped['folder'], swapped['moved'] = folder, moved
            return real_open(path, flags, *args, **kwargs)

        with patch.object(L.os, 'open', swap_root_before_record), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        self.assertRegex(swapped['folder'].name, L.ROLLBACK_NAME)
        record = json.loads((swapped['folder'] / L.ROLLBACK_RECORD).read_text())
        self.assertEqual(record.get('root_ids', {}).get('profile'), os.lstat(swapped['moved']).st_ino)
        self.assertTrue(swapped['moved'].is_dir(), 'nothing must be deleted')
        self.assertEqual(L.rollback_leftovers(), [], 'kind 2 copy does not count toward the three-leftover limit')
        self.assertEqual(L.rollback_status().get('unchecked'), [str(swapped['folder'])])
        self.assertEqual(L.rollback_status().get('unchecked_note'), 'not checked against its folders')
        fresh = self.preflight()['rollback']
        self.assertTrue(fresh['taken'], 'kind 2 copy with swapped root must never be reused')
        self.assertNotEqual(fresh['path'], str(swapped['folder']))
        self.assertEqual(len(L.rollback_copies()), 2)

    def test_older_and_copied_back_kind2_copies_are_shown_never_reused_and_never_block(self):
        """#397 kind 2: 0.6.637 records without root_ids and copied-back copies with new inodes are shown as unchecked, never reused, and four never block."""
        browser_state(self.lay)
        # (a) 0.6.637 record without root_ids for the exact same version change is never reused, stays and is shown.
        L.rollback_root().mkdir(mode=0o700)
        legacy = L.rollback_root() / '153.0.9999.1-20261014T000000Z'
        (legacy / 'profile').mkdir(parents=True, mode=0o700)
        (legacy / 'session').mkdir(mode=0o700)
        (legacy / L.ROLLBACK_RECORD).write_text(json.dumps({
            'schema': 1, 'kind': 'ce-browser-rollback', 'from_version': '153.0.9999.1',
            'to_version': '154.0.8037.97', 'created_at': '2026-10-14T00:00:00Z',
            'created': time.time() + 10, 'files': 1, 'bytes': 10, 'roots': ['profile', 'session'],
        }))
        self.assertEqual([f for f, _ in L.rollback_copies()], [legacy])
        self.assertEqual(L.rollback_leftovers(), [])
        self.assertEqual(L.rollback_status().get('unchecked'), [str(legacy)])
        self.assertEqual(L.rollback_status().get('unchecked_note'), 'not checked against its folders')
        fresh = self.preflight()['rollback']
        self.assertTrue(fresh['taken'], '0.6.637 copy without root_ids must never be reused')
        self.assertNotEqual(fresh['path'], str(legacy))
        self.assertTrue(legacy.is_dir())
        self.assertEqual(L.rollback_status()['count'], 2)
        self.assertEqual(L.rollback_status().get('unchecked'), [str(legacy)])

        # (b) Copied-back copy with new inodes is never reused, stays and is shown.
        shutil.rmtree(L.rollback_root())
        orig = pathlib.Path(self.preflight()['rollback']['path'])
        self.assertNotIn('unchecked', L.rollback_status())
        copied_back = L.rollback_root() / '153.0.9999.1-20261014T000001Z'
        shutil.copytree(orig, copied_back)
        shutil.rmtree(orig)
        self.assertEqual(L.rollback_leftovers(), [])
        self.assertEqual(L.rollback_status().get('unchecked'), [str(copied_back)])
        fresh2 = self.preflight()['rollback']
        self.assertTrue(fresh2['taken'], 'copied-back copy with new inodes must never be reused')
        self.assertNotEqual(fresh2['path'], str(copied_back))
        self.assertTrue(copied_back.is_dir())
        self.assertEqual(L.rollback_status()['count'], 2)
        self.assertEqual(L.rollback_status().get('unchecked'), [str(copied_back)])

        # (c) Four kind 2 copies (missing root_ids + mismatched root_ids) never block a new upgrade copy.
        shutil.rmtree(L.rollback_root())
        L.rollback_root().mkdir(mode=0o700)
        for idx in (1, 2, 3, 4):
            folder = L.rollback_root() / f'150.0.0.{idx}-2026101{idx}T000000Z'
            (folder / 'profile').mkdir(parents=True, mode=0o700)
            rec = {'schema': 1, 'kind': 'ce-browser-rollback', 'from_version': f'150.0.0.{idx}',
                   'to_version': f'151.0.0.{idx}', 'created_at': f'2026-10-1{idx}T00:00:00Z',
                   'created': 1.0 + idx, 'files': 1, 'bytes': 10, 'roots': ['profile']}
            if idx > 2:
                rec['root_ids'] = {'profile': os.lstat(folder / 'profile').st_ino + 99999}
            (folder / L.ROLLBACK_RECORD).write_text(json.dumps(rec))
        self.assertEqual(L.rollback_leftovers(), [])
        made = self.preflight()['rollback']
        self.assertTrue(made['taken'])
        self.assertEqual(len(L.rollback_copies()), 5)
        self.assertEqual(len(L.rollback_status().get('unchecked', [])), 4)

    def test_folder_moved_after_rename_check_refuses_and_deletes_nothing(self):
        """#397 row 9: moving the published folder aside before step 3 writes only to the held folder, refuses step 4, and keeps both."""
        browser_state(self.lay)
        real_open = L.os.open
        swapped = {}

        def move_folder_before_record(path, flags, *args, **kwargs):
            if not swapped and path in (L.ROLLBACK_RECORD, '.' + L.ROLLBACK_RECORD + '.new') and (flags & os.O_CREAT):
                folder = self._held_folder(kwargs['dir_fd'])
                moved = L.rollback_root() / 'moved-copy-row9'
                os.rename(folder, moved)
                (folder / 'profile').mkdir(parents=True, mode=0o700)
                (folder / 'session').mkdir(mode=0o700)
                (folder / 'keep-me').write_text('do-not-delete')
                swapped['folder'], swapped['moved'] = folder, moved
            return real_open(path, flags, *args, **kwargs)

        with patch.object(L.os, 'open', move_folder_before_record), self.assertRaises(L.Refusal) as caught:
            self.preflight()
        self.assertEqual(caught.exception.code, L.EXIT_ROLLBACK)
        self.assertRegex(swapped['folder'].name, L.ROLLBACK_NAME)
        self.assertTrue((swapped['moved'] / L.ROLLBACK_RECORD).is_file(), 'record sits only in the held moved folder')
        self.assertFalse((swapped['folder'] / L.ROLLBACK_RECORD).exists(), 'replacement folder must receive no record')
        self.assertEqual((swapped['folder'] / 'keep-me').read_text(), 'do-not-delete')
        self.assertEqual(L.rollback_copies(), [])
        self.assertIn(swapped['folder'], L.rollback_leftovers())
        restored = L.rollback_root() / '153.0.9999.1-20990101T000001Z'
        os.rename(swapped['moved'], restored)
        self.assertEqual([f for f, _ in L.rollback_copies()], [restored], 'moved copy is true when put back')
        self.assertEqual(self.preflight()['rollback'], {'path': str(restored), 'taken': False})


def shutil_usage(free):
    import collections
    return collections.namedtuple('usage', 'total used free')(free * 2, free, free)


class KeystoreStateTests(unittest.TestCase):
    """Only the default alias and the Locked property are read, through busctl, with no secret."""

    def answers(self, *replies):
        calls = []

        def fake(argv, **kw):
            calls.append(argv)
            return replies[len(calls) - 1]
        return calls, fake

    def test_states(self):
        cases = [((('o "/org/freedesktop/secrets/collection/login"', 0), ('b false', 0)), 'unlocked'),
                 ((('o "/org/freedesktop/secrets/collection/login"', 0), ('b true', 0)), 'locked'),
                 ((('o "/"', 0),), 'absent'),
                 ((('Call failed: The name org.freedesktop.secrets was not provided by any .service files', 1),), 'absent'),
                 ((('Failed to connect to bus: No such file or directory', 1),), 'unreachable')]
        for replies, want in cases:
            with self.subTest(want=want, first=replies[0][0][:30]):
                calls, fake = self.answers(*[(rc, out) for out, rc in replies])
                with patch.object(L, '_run', fake):
                    state, _ = L.keystore_state(address='unix:path=/x', busctl='/usr/bin/busctl')
                self.assertEqual(state, want)
                self.assertIn('--address=unix:path=/x', calls[0])
                self.assertIn('ReadAlias', calls[0])

    def test_root_asks_with_the_units_credentials(self):
        calls, fake = self.answers((0, 'o "/org/freedesktop/secrets/collection/login"'), (0, 'b false'))
        with patch.object(L, '_run', fake):
            L.keystore_state(prefix=['setpriv', '--reuid=1000'])
        self.assertEqual(calls[0][:2], ['setpriv', '--reuid=1000'])


class CommandTests(unittest.TestCase):
    def test_chromium_runs_the_binary_on_the_pipe_with_the_reviewed_switches(self):
        argv = L.chromium_argv(dict(L.DEFAULT_SETTINGS))
        self.assertEqual(argv[0], '/usr/lib/chromium/chromium')
        for switch in ('--user-data-dir=/home/j3w1/.local/share/ce-browser/profiles/j3w1', '--profile-directory=Default',
                       '--password-store=gnome-libsecret', '--remote-debugging-pipe', '--no-first-run',
                       '--no-default-browser-check', '--start-maximized'):
            self.assertIn(switch, argv)
        # The reviewed switch stays in the launch set.
        self.assertIn('--disable-back-forward-cache', argv)
        # The pipe alone makes navigator.webdriver true, and Google refuses the owner's sign-in (LiveWebdriverTests).
        self.assertIn('--disable-blink-features=AutomationControlled', argv)
        joined = ' '.join(argv)
        for never in ('--no-sandbox', '--remote-debugging-port', '--disable-extensions-except', '--load-extension',
                      '--ignore-certificate-errors', '--ignore-certificate-errors-spki-list', '--allow-insecure-localhost',
                      '--ignore-ssl-errors', '--test-type'):
            self.assertNotIn(never, joined, 'PES #149 R12 c: no global certificate override in the launch command')
        with_ext = L.chromium_argv(dict(L.DEFAULT_SETTINGS, extension='/usr/local/lib/ce-dev/browser/extension'))
        self.assertIn('--load-extension=/usr/local/lib/ce-dev/browser/extension', with_ext)

    def test_the_environment_is_built_from_nothing(self):
        hostile = {'LD_PRELOAD': '/tmp/x.so', 'CHROMIUM_FLAGS': '--no-sandbox', 'CHROME_DEVEL_SANDBOX': '/tmp/s',
                   'GTK_MODULES': 'evil', 'LANG': 'en_US.UTF-8; rm -rf', 'DISPLAY': ':99'}
        with patch.dict(os.environ, hostile):
            env = L.chromium_env()
        for key in ('LD_PRELOAD', 'CHROMIUM_FLAGS', 'CHROME_DEVEL_SANDBOX', 'GTK_MODULES'):
            self.assertNotIn(key, env)
        self.assertEqual(env['LANG'], 'C.UTF-8')
        self.assertEqual(env['DISPLAY'], ':47', 'never the Orca sandbox display')
        self.assertEqual(env['XAUTHORITY'], '/run/ce-browser/xauth')
        self.assertEqual(env['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=/run/ce-browser/bus')
        for key, folder in (('XDG_CONFIG_HOME', 'config'), ('XDG_DATA_HOME', 'data'), ('XDG_CACHE_HOME', 'cache')):
            self.assertEqual(env[key], '/home/j3w1/.local/share/ce-browser/session/' + folder)
        self.assertEqual(env['XDG_RUNTIME_DIR'], '/run/ce-browser/runtime')

    def test_xvnc_listens_on_unix_sockets_only_and_needs_the_cookie(self):
        argv = L.xvnc_argv(3)
        pairs = list(zip(argv, argv[1:]))
        for pair in (('-nolisten', 'tcp'), ('-nolisten', 'local'), ('-rfbport', '-1'),
                     ('-rfbunixpath', '/run/ce-browser/vnc.sock'), ('-rfbunixmode', '0660'),
                     ('-auth', '/run/ce-browser/xauth'), ('-displayfd', '3'), ('-SecurityTypes', 'None')):
            self.assertIn(pair, pairs)
        # -SendPrimary=0: the viewer writes the desktop's clipboard to the device's, and a selection is not a copy.
        for flag in ('-AcceptSetDesktopSize', '-AcceptCutText', '-SendCutText', '-SendPrimary=0', '-AlwaysShared'):
            self.assertIn(flag, argv)
        self.assertEqual(argv[1], ':47')
        self.assertNotIn('-localhost', argv)

    def test_the_bus_has_ce_configuration_and_the_keyring_no_password_in_argv(self):
        self.assertIn('--config-file=' + str(L.paths().XDG_RUNTIME / 'bus.conf'), L.dbus_argv())
        self.assertIn('--print-address=3', L.dbus_argv())
        argv = L.keyring_argv()
        self.assertEqual(argv[1:4], ['--foreground', '--components=secrets', '--unlock'])
        self.assertTrue(all(not a.startswith('--password') for a in argv))

    def test_the_xauthority_file_holds_the_cookie_for_this_display(self):
        cookie = os.urandom(16)
        blob = L.xauth_entries('47', cookie, 'forge')
        entries, at = [], 0
        while at < len(blob):
            family = struct.unpack('>H', blob[at:at + 2])[0]
            at += 2
            fields = []
            for _ in range(4):
                n = struct.unpack('>H', blob[at:at + 2])[0]
                fields.append(blob[at + 2:at + 2 + n])
                at += 2 + n
            entries.append((family, *fields))
        self.assertEqual(entries, [(256, b'forge', b'47', b'MIT-MAGIC-COOKIE-1', cookie),
                                   (65535, b'', b'47', b'MIT-MAGIC-COOKIE-1', cookie)])

    def test_private_files_are_written_0600_and_never_through_a_link(self):
        with tempfile.TemporaryDirectory() as d:
            target = pathlib.Path(d) / 'xauth'
            victim = pathlib.Path(d) / 'victim'
            victim.write_text('keep')
            (pathlib.Path(d) / '.xauth.new').symlink_to(victim)
            L.write_private(target, b'cookie')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(victim.read_text(), 'keep')
            self.assertEqual(target.read_bytes(), b'cookie')

    def test_only_a_stale_socket_is_removed(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'cdp.sock'
            s = socket.socket(socket.AF_UNIX)
            s.bind(str(path))
            s.close()
            L.remove_socket(path)
            self.assertFalse(path.exists())
            path.write_text('not a socket')
            with self.assertRaises(L.Refusal):
                L.remove_socket(path)
            self.assertTrue(path.exists())

    def test_usage(self):
        with contextlib.redirect_stderr(open(os.devnull, 'w')):
            self.assertEqual(L.main([]), 2)
            self.assertEqual(L.main(['chromium']), 2)


class Notifications:
    """A datagram socket standing in for systemd's NOTIFY_SOCKET."""

    def __init__(self, folder):
        self.path = str(pathlib.Path(folder) / 'notify')
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(self.path)
        self.sock.setblocking(False)

    def messages(self):
        out = []
        while True:
            try:
                out.append(self.sock.recv(4096).decode())
            except BlockingIOError:
                return out


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    """The browser role end to end, with a fake Chromium on the pipe and real WebSocket clients."""

    async def asyncSetUp(self):
        self.lay = Layout().__enter__()
        self.addAsyncCleanup(self.cleanup)
        self.lay.chromium()
        self.lay.profile()
        self.notify = Notifications(self.lay.root)
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(L, 'keystore_state', unlocked))
        self.stack.enter_context(patch.dict(os.environ, {'NOTIFY_SOCKET': self.notify.path}))
        self.logs = []
        self.stack.enter_context(patch.object(L, 'log', self.logs.append))
        # Keep the real close handshake and buffer-abort paths, at test scale. The clients in
        # the stop/crash tests deliberately do not read their close frames until the role exits.
        self.stack.enter_context(patch.object(ce_ws.AsyncConnection, 'close',
            functools.partialmethod(ce_ws.AsyncConnection.close, timeout=0.05)))
        self.stack.enter_context(patch.object(ce_ws, 'SHUT_TIMEOUT', 0.05))
        bridge_init = L.Bridge.__init__

        def remember_bridge(bridge):
            bridge_init(bridge)
            self.bridge = bridge
        self.stack.enter_context(patch.object(L.Bridge, '__init__', remember_bridge))
        self.stop = asyncio.Event()
        self.task = None

    async def cleanup(self):
        if self.task and not self.task.done():
            self.stop.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.task, 10)
        self.stack.close()
        self.notify.sock.close()
        self.lay.__exit__(None, None, None)

    async def start(self, mode=''):
        if mode:
            (self.lay.bin / 'mode').write_text(mode)
        self.task = asyncio.ensure_future(L.run_browser(self.stop))
        for _ in range(200):
            if L.CDP_SOCKET.exists() or self.task.done():
                break
            await asyncio.sleep(0.02)

    async def client(self, retries=200):
        for _ in range(retries):
            try:
                return await ce_ws.connect_unix_async(L.CDP_SOCKET, '/devtools/browser')
            except ce_ws.HandshakeError as error:
                if error.status != 409:
                    raise
                await asyncio.sleep(0.02)
        raise AssertionError('the bridge never accepted the next client')

    async def call(self, conn, ident, method, params=None, session=None):
        message = {'id': ident, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        await conn.send(json.dumps(message))
        events = []
        while True:
            reply = json.loads(await asyncio.wait_for(conn.recv(), 5))
            if reply.get('id') == ident:
                return reply, events
            events.append(reply)

    async def test_it_starts_after_preflight_and_says_ready_with_a_0660_socket(self):
        await self.start()
        # The bridge binds the socket, makes it 0660 and only then says READY=1; asyncio yields between the bind and
        # the chmod, so the mode is checked once READY has come (FINALB-17).
        seen = []
        for _ in range(250):
            seen += self.notify.messages()
            if self.task.done() or any(m.startswith('READY=1') for m in seen):
                break
            await asyncio.sleep(0.02)
        self.assertFalse(self.task.done())
        self.assertTrue(any(m.startswith('READY=1') for m in seen))
        self.assertEqual(stat.S_IMODE(L.CDP_SOCKET.stat().st_mode), 0o660)
        start = json.loads(self.lay.log.read_text().splitlines()[0][len('START '):])
        self.assertEqual(start['argv'][1:], L.chromium_argv(dict(L.DEFAULT_SETTINGS))[1:])
        self.assertEqual(set(start['env']), set(L.chromium_env()))

    async def test_one_client_at_a_time_and_the_next_after_it_leaves(self):
        await self.start()
        a = await ce_ws.connect_unix_async(L.CDP_SOCKET, '/devtools/browser')
        with self.assertRaises(ce_ws.HandshakeError) as e:
            await ce_ws.connect_unix_async(L.CDP_SOCKET, '/devtools/browser')
        self.assertEqual(e.exception.status, 409)
        (reply, _) = await self.call(a, 1, 'Browser.getVersion')
        self.assertEqual(reply['result']['product'], 'Chrome/154.0.8037.97')
        await a.close()
        b = await self.client()
        (reply, _) = await self.call(b, 7, 'Browser.getVersion')
        self.assertEqual(reply['id'], 7)
        await b.close()

    async def test_messages_cross_verbatim_both_ways(self):
        await self.start()
        c = await self.client()
        odd = '{ "id" : 5 , "params" : { "z" : 1 , "a" : "é" } , "method" : "Odd.method" }'
        await c.send(odd)
        await asyncio.wait_for(c.recv(), 5)
        self.assertIn(odd.encode('utf-8'), self.lay.log.read_bytes())
        event = '{"method":"Custom.event","params":{"b":2,  "a":"ü"}}'
        await c.send(json.dumps({'id': 6, 'method': 'Test.raw', 'params': {'text': event}}))
        self.assertEqual(await asyncio.wait_for(c.recv(), 5), event)
        reply, _ = await self.call(c, 8, 'Test.big', {'size': 3 * 1024 * 1024})
        self.assertEqual(len(reply['result']['data']), 3 * 1024 * 1024)
        await c.close()

    async def test_a_departed_clients_sessions_and_contexts_are_cleaned_up_before_the_next(self):
        await self.start()
        c = await self.client()
        (r1, _) = await self.call(c, 1, 'Target.attachToTarget', {'targetId': 'T1', 'flatten': True})
        (r2, _) = await self.call(c, 2, 'Target.attachToTarget', {'targetId': 'T2', 'flatten': True}, session='S1')
        (r3, _) = await self.call(c, 3, 'Target.createBrowserContext')
        await self.call(c, 4, 'Target.setAutoAttach', {'autoAttach': True, 'waitForDebuggerOnStart': True, 'flatten': True})
        self.assertEqual((r1['result']['sessionId'], r2['result']['sessionId'], r3['result']['browserContextId']),
                         ('S1', 'S2', 'CTX3'))
        c.writer.transport.abort()          # gone without a close frame, as a killed client is
        d = await self.client()
        sent = [(m['method'], m.get('sessionId'), m['params']) for m in self.lay.bridge_commands()
                if m['method'] != 'Browser.getVersion']
        self.assertEqual(sent, [
            # On the browser session, which answers even while a dialog blocks the page; S2 goes with S1.
            ('Target.detachFromTarget', None, {'sessionId': 'S1'}),
            ('Target.setAutoAttach', None, {'autoAttach': False, 'waitForDebuggerOnStart': False, 'flatten': True}),
            ('Target.setDiscoverTargets', None, {'discover': False}),
            ('Browser.setDownloadBehavior', None, {'behavior': 'default'}),
            ('Fetch.disable', None, {}),
            ('Target.disposeBrowserContext', None, {'browserContextId': 'CTX3'})])
        # The next client sees none of the bridge's own answers or the cleanup's events.
        (reply, events) = await self.call(d, 1, 'Browser.getVersion')
        self.assertEqual(events, [])
        self.assertTrue(any('released 2 session(s), disposed 1 browser context(s)' in line for line in self.logs))
        await d.close()

    async def test_a_session_known_only_from_its_answer_is_detached_too(self):
        await self.start()
        c = await self.client()
        (r, events) = await self.call(c, 1, 'Target.attachToBrowserTarget')
        self.assertEqual((r['result']['sessionId'], events), ('B1', []))
        await c.close()
        d = await self.client()
        self.assertIn(('Target.detachFromTarget', {'sessionId': 'B1'}),
                      [(m['method'], m['params']) for m in self.lay.bridge_commands()])
        await d.close()

    async def test_late_answers_to_the_bridge_never_reach_the_next_client(self):
        await self.start('slow-cleanup')
        with patch.object(L, 'CLEANUP_TIMEOUT', 0.02):
            c = await self.client()
            await self.call(c, 1, 'Target.createBrowserContext')
            await c.close()
            d = await self.client()
            self.assertTrue((self.lay.bin / 'cleanup-waiting').exists())
            self.assertTrue(self.bridge.stray, 'cleanup really timed out before the next client connected')
            (self.lay.bin / 'cleanup-release').touch()
            # The fake processes commands in order: this answer fences all the late cleanup
            # replies, so an erroneously forwarded one is collected in events without a sleep.
            (reply, events) = await self.call(d, 9, 'Browser.getVersion')
        self.assertEqual(events, [], 'answers to bridge ids are dropped, however late')
        self.assertEqual(reply['id'], 9)
        await d.close()

    async def test_what_the_client_or_chromium_already_ended_is_not_cleaned_up_again(self):
        await self.start()
        c = await self.client()
        await self.call(c, 1, 'Target.attachToTarget', {'targetId': 'T1', 'flatten': True})
        await self.call(c, 2, 'Target.attachToTarget', {'targetId': 'T2', 'flatten': True}, session='S1')
        await self.call(c, 3, 'Target.createBrowserContext')
        await self.call(c, 4, 'Target.detachFromTarget', {'sessionId': 'S1'})    # and with it S2
        await self.call(c, 5, 'Target.disposeBrowserContext', {'browserContextId': 'CTX3'})
        await c.close()
        d = await self.client()
        methods = [m['method'] for m in self.lay.bridge_commands()]
        self.assertNotIn('Target.detachFromTarget', methods)
        self.assertNotIn('Target.disposeBrowserContext', methods)
        self.assertIn('Target.setAutoAttach', methods, 'root auto-attach is reset every time')
        await d.close()

    async def test_binary_and_nul_messages_end_the_client_not_the_browser(self):
        await self.start()
        c = await self.client()
        await c.send(b'\x00binary')
        self.assertIsNone(await asyncio.wait_for(c.recv(), 5))
        self.assertEqual(c.close_code, ce_ws.UNSUPPORTED_DATA)
        d = await self.client()
        await d.send('{"id":1,"method":"X","params":{"a":"\x00"}}')
        self.assertIsNone(await asyncio.wait_for(d.recv(), 5))
        self.assertEqual(d.close_code, ce_ws.INVALID_DATA)
        self.assertFalse(self.task.done())

    async def test_a_deliberate_stop_closes_chromium_over_the_pipe_and_exits_0(self):
        await self.start()
        c = await self.client()
        self.stop.set()
        self.assertEqual(await asyncio.wait_for(self.task, 10), 0)
        self.assertIsNone(await asyncio.wait_for(c.recv(), 5))
        self.assertEqual(c.close_code, ce_ws.GOING_AWAY)
        self.assertIn('CLOSED', self.lay.log.read_text().splitlines())
        self.assertIn('Browser.close', [m['method'] for m in self.lay.bridge_commands()])
        self.assertFalse(L.CDP_SOCKET.exists())
        self.assertTrue(any('closed gracefully' in line for line in self.logs))

    async def test_a_client_that_stopped_reading_does_not_hold_up_the_graceful_stop(self):
        """HOST-4: answers the client never reads fill its socket and then the bridge's buffer, so closing it would wait
        forever; the stop must still close Chromium over the pipe, long before systemd's TimeoutStopSec."""
        await self.start()
        c = await self.client()
        # Scale the buffers and traffic together, retaining all 12 replies and real backpressure.
        # This also lets Chromium drain its queued replies before CLOSE_GRACE under tracing/load.
        transport = self.bridge.client.writer.transport
        transport.set_write_buffer_limits(high=4096)
        transport.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        high = transport.get_write_buffer_limits()[1]
        for i in range(12):
            await c.send(json.dumps({'id': 100 + i, 'method': 'Test.big', 'params': {'size': 64 * high}}))
        deadline = time.monotonic() + 5
        while transport.get_write_buffer_size() <= high and time.monotonic() < deadline:
            await asyncio.sleep(0.001)
        self.assertGreater(transport.get_write_buffer_size(), high, 'the unread client has blocked the bridge writer')
        began = time.monotonic()
        self.stop.set()
        try:
            code = await asyncio.wait_for(asyncio.shield(self.task), 15)
        finally:
            c.writer.transport.abort()
        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - began, 15)
        self.assertIn('Browser.close', [m['method'] for m in self.lay.bridge_commands()])
        self.assertFalse(L.CDP_SOCKET.exists())

    async def test_something_else_at_the_cdp_path_is_refused_before_chromium_starts(self):
        """HOST-6: a file where the CDP socket goes is one refusal line (exit 10), never a traceback after Chromium
        started; it is not removed."""
        L.CDP_SOCKET.write_text('not a socket')
        self.task = asyncio.ensure_future(L.run_browser(self.stop))
        self.assertEqual(await asyncio.wait_for(self.task, 10), L.EXIT_SETTINGS)
        self.assertFalse(self.lay.log.exists() and 'START' in self.lay.log.read_text(), 'Chromium never started')
        self.assertTrue(any('REFUSED' in line and str(L.CDP_SOCKET) in line for line in self.logs))
        self.assertEqual(L.CDP_SOCKET.read_text(), 'not a socket')

    async def test_a_chromium_that_will_not_close_is_terminated_then_killed_and_the_stop_is_still_0(self):
        await self.start('ignore-close ignore-term')
        with patch.object(L, 'CLOSE_GRACE', 0.02), patch.object(L, 'TERM_GRACE', 0.02):
            self.stop.set()
            self.assertEqual(await asyncio.wait_for(self.task, 15), 0)
        self.assertTrue(any('sending SIGTERM' in line for line in self.logs))
        self.assertTrue(any('killed after' in line for line in self.logs))

    async def test_a_crash_exits_non_zero_so_systemd_restarts_it(self):
        await self.start()
        c = await self.client()
        await c.send(json.dumps({'id': 1, 'method': 'Test.crash'}))
        self.assertEqual(await asyncio.wait_for(self.task, 10), L.EXIT_FAILED)
        self.assertNotIn(L.EXIT_FAILED, L.REFUSALS, 'a crash is never a refusal: Restart=on-failure applies')
        self.assertIsNone(await asyncio.wait_for(c.recv(), 5))
        self.assertEqual(c.close_code, ce_ws.INTERNAL)
        self.assertTrue(any('exited on its own (exit status 3)' in line for line in self.logs))

    async def test_a_chromium_that_never_answers_is_a_failed_start(self):
        # The limit passes on the loop's clock, and only once Chromium has the question: how fast it starts on a busy
        # host does not matter (#1338).
        (self.lay.bin / 'mode').write_text('no-answer')
        loop, limit = asyncio.get_running_loop(), 60
        with patch.object(L, 'START_TIMEOUT', limit):
            self.task = asyncio.ensure_future(L.run_browser(self.stop))

            async def asked():
                while not self.task.done() and 'Browser.getVersion' not in [m['method'] for m in self.lay.bridge_commands()]:
                    await asyncio.sleep(0.02)
            # A launcher that never asks fails here; the seconds count only waiting, not a busy host.
            await idle_clock.wait_for(asked(), 15)
            self.assertIn('Browser.getVersion', [m['method'] for m in self.lay.bridge_commands()])
            self.assertFalse(self.task.done(), 'it waits for the answer until the limit')
            real_time = loop.time
            with patch.object(loop, 'time', lambda: real_time() + limit):
                self.assertEqual(await asyncio.wait_for(self.task, 15), L.EXIT_FAILED)
        self.assertTrue(any('did not answer on its debugging pipe' in line and 'no answer within 60 s' in line for line in self.logs))
        self.assertFalse(L.CDP_SOCKET.exists())

    async def test_a_refusal_starts_no_chromium(self):
        (L.PROFILE / L.MARKER).unlink()
        self.task = asyncio.ensure_future(L.run_browser(self.stop))
        self.assertEqual(await asyncio.wait_for(self.task, 10), L.EXIT_NOT_CE_PROFILE)
        self.assertFalse(self.lay.log.exists() and 'START' in self.lay.log.read_text())
        self.assertTrue(any('REFUSED' in line and 'not-ce-profile' in line for line in self.logs))


    async def test_an_upgrade_is_copied_before_chromium_starts_and_a_failed_copy_starts_nothing(self):
        (L.PROFILE / 'Last Version').write_text('153.0.9999.1\n')
        seen = []
        real = L.upgrade_rollback

        def checked(*a):
            seen.append(self.lay.log.exists() and 'START' in self.lay.log.read_text())
            return real(*a)
        with patch.object(L, 'upgrade_rollback', checked):
            await self.start()
        self.assertEqual(seen, [False], 'the copy is taken before Chromium runs')
        self.assertEqual(len(L.rollback_copies()), 1)
        self.stop.set()
        self.assertEqual(await asyncio.wait_for(self.task, 10), 0)
        self.lay.log.unlink()
        (L.PROFILE / 'Last Version').write_text('152.0.1.1\n')
        self.stop = asyncio.Event()
        with patch.object(L, 'copy_file', side_effect=OSError(28, 'No space left on device')):
            self.task = asyncio.ensure_future(L.run_browser(self.stop))
            self.assertEqual(await asyncio.wait_for(self.task, 10), L.EXIT_ROLLBACK)
        self.assertFalse(self.lay.log.exists() and 'START' in self.lay.log.read_text())
        self.assertTrue(any('REFUSED' in line and 'rollback-copy' in line for line in self.logs))

    async def test_earlier_complete_copy_is_kept_when_new_chromium_never_answers_and_when_it_answers(self):
        """#397 c1: the launcher deletes nothing in rollback/, so an older complete copy stays whether Chromium answers or not."""
        (L.PROFILE / 'Last Version').write_text('152.0.1.1\n')
        older = pathlib.Path(L.upgrade_rollback((152, 0, 1, 1), (153, 0, 9999, 1))['path'])
        (L.PROFILE / 'Last Version').write_text('153.0.9999.1\n')
        (self.lay.bin / 'mode').write_text('no-answer')
        loop, limit = asyncio.get_running_loop(), 60
        with patch.object(L, 'START_TIMEOUT', limit):
            self.task = asyncio.ensure_future(L.run_browser(self.stop))

            async def asked():
                while not self.task.done() and 'Browser.getVersion' not in [m['method'] for m in self.lay.bridge_commands()]:
                    await asyncio.sleep(0.02)
            await idle_clock.wait_for(asked(), 15)
            kept_while_waiting = older.is_dir()
            copies_while_waiting = len(L.rollback_copies())
            real_time = loop.time
            with patch.object(loop, 'time', lambda: real_time() + limit):
                code = await asyncio.wait_for(self.task, 15)
        self.assertEqual(code, L.EXIT_FAILED)
        self.assertTrue(kept_while_waiting, 'older complete copy must remain before Chromium answers')
        self.assertEqual(copies_while_waiting, 2)
        self.assertTrue(older.is_dir(), 'older complete copy must remain when the new Chromium never answers')
        self.assertEqual(len(L.rollback_copies()), 2)
        # Next start answers: older complete copy still stays (launcher never deletes in rollback/).
        (L.PROFILE / 'Last Version').write_text('154.0.8037.97\n')
        (self.lay.bin / 'mode').write_text('')
        self.stop = asyncio.Event()
        await self.start()
        self.assertTrue(older.is_dir(), 'older complete copy stays untouched even after the new Chromium answers')
        copies = L.rollback_copies()
        self.assertEqual(len(copies), 2)
        self.assertEqual(copies[-1][1]['from_version'], '153.0.9999.1')
        self.assertEqual(copies[-1][1]['to_version'], '154.0.8037.97')
        self.stop.set()
        self.assertEqual(await asyncio.wait_for(self.task, 10), 0)

    async def test_parent_swapped_during_final_rename_refuses_start_and_deletes_nothing(self):
        """#397 a1.2: moving the rollback parent aside during the final rename refuses start and deletes nothing."""
        import ce_manage
        (L.PROFILE / 'Last Version').write_text('153.0.9999.1\n')
        real_rename = ce_manage._renameat2
        moved_root = self.lay.paths['DATA'] / 'rollback-moved'

        def swap_parent_on_rename(dir_fd, src_name, dst_name, flag):
            real_rename(dir_fd, src_name, dst_name, flag)
            os.rename(L.rollback_root(), moved_root)
            L.rollback_root().mkdir(mode=0o700)
            (L.rollback_root() / 'keep-in-new-root').write_text('stay')

        with patch.object(ce_manage, '_renameat2', swap_parent_on_rename):
            self.task = asyncio.ensure_future(L.run_browser(self.stop))
            for _ in range(200):
                if self.task.done() or L.CDP_SOCKET.exists():
                    break
                await asyncio.sleep(0.02)
            if not self.task.done():
                self.stop.set()
            code = await asyncio.wait_for(self.task, 10)
        self.assertEqual(code, L.EXIT_ROLLBACK)
        self.assertFalse(self.lay.log.exists() and 'START' in self.lay.log.read_text(),
                         'Chromium must not start when the rollback parent was swapped during final rename')
        self.assertEqual((L.rollback_root() / 'keep-in-new-root').read_text(), 'stay')
        self.assertTrue(moved_root.is_dir(), 'moved original rollback folder must not be deleted')

    async def test_a_swapped_new_copy_folder_refuses_start_and_deletes_nothing(self):
        """#397 c3: the new copy folder is held open until its final name; a swap starts no Chromium and deletes nothing."""
        (L.PROFILE / 'Last Version').write_text('153.0.9999.1\n')
        real_copy = L.copy_file
        for case, fail_after_swap in (('swap-only', False), ('swap-and-error', True)):
            with self.subTest(case=case):
                if L.rollback_root().exists():
                    shutil.rmtree(L.rollback_root())
                if self.lay.log.exists():
                    self.lay.log.unlink()
                swapped = {}

                def swap_during_copy(*args):
                    if not swapped:
                        [partial] = [p for p in L.rollback_root().iterdir() if p.name.startswith('.partial-')]
                        moved = L.rollback_root() / ('moved-' + case)
                        os.rename(partial, moved)
                        (partial / 'profile').mkdir(parents=True, mode=0o700)
                        (partial / 'keep-me').write_text('do not delete')
                        swapped['partial'], swapped['moved'] = partial, moved
                        if fail_after_swap:
                            raise OSError(28, 'No space left on device')
                    return real_copy(*args)

                self.stop = asyncio.Event()
                with patch.object(L, 'copy_file', swap_during_copy):
                    self.task = asyncio.ensure_future(L.run_browser(self.stop))
                    for _ in range(200):
                        if self.task.done() or L.CDP_SOCKET.exists():
                            break
                        await asyncio.sleep(0.02)
                    if not self.task.done():
                        self.stop.set()
                    code = await asyncio.wait_for(self.task, 10)
                self.assertEqual(code, L.EXIT_ROLLBACK, 'swapped partial folder must refuse start')
                self.assertFalse(self.lay.log.exists() and 'START' in self.lay.log.read_text(),
                                 'Chromium must not start after the new copy folder was swapped')
                self.assertTrue(swapped, 'the swap happened during the copy')
                self.assertEqual((swapped['partial'] / 'keep-me').read_text(), 'do not delete',
                                 'the swapped-in folder must not be deleted')
                self.assertFalse((swapped['partial'] / L.ROLLBACK_RECORD).exists(),
                                 'nothing must be written into the swapped-in folder')
                self.assertTrue(swapped['moved'].is_dir(), 'the moved-aside folder must not be deleted')
                self.assertEqual(L.rollback_copies(), [], 'no complete copy is accepted from a swapped folder')


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    """The display and session roles with fake Xvnc, openbox, dbus-daemon and gnome-keyring."""

    async def asyncSetUp(self):
        self.lay = Layout().__enter__()
        for name in ('Xvnc', 'openbox', 'dbus-daemon', 'gnome-keyring-daemon', 'busctl'):
            write_program(self.lay.bin / name, FAKE_DAEMON)
        self.cred = self.lay.root / 'credentials'
        self.cred.mkdir()
        (self.cred / 'keyring').write_bytes(b'not-the-real-secret')
        self.notify = Notifications(self.lay.root)
        self.logs = []
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.dict(os.environ, {'NOTIFY_SOCKET': self.notify.path,
                                                         'CREDENTIALS_DIRECTORY': str(self.cred)}))
        self.stack.enter_context(patch.object(L, 'log', self.logs.append))
        self.stack.enter_context(patch.object(L, 'ensure_default_alias', lambda *a, **k: None))
        self.stop = asyncio.Event()

    async def asyncTearDown(self):
        self.stack.close()
        self.notify.sock.close()
        self.lay.__exit__(None, None, None)

    async def written(self, path):
        """A fake program's record: it starts after READY may already have been sent."""
        for _ in range(250):
            if path.exists() and path.stat().st_size:
                return path
            await asyncio.sleep(0.02)
        raise AssertionError(str(path) + ' was never written')

    async def until_ready(self, task):
        for _ in range(250):
            if task.done() or any(m.startswith('READY=1') for m in self.notify.messages()):
                return
            await asyncio.sleep(0.02)

    async def test_the_display_writes_a_fresh_cookie_waits_for_xvnc_then_stops_cleanly(self):
        task = asyncio.ensure_future(L.run_display(self.stop))
        await self.until_ready(task)
        self.assertFalse(task.done())
        self.assertEqual(stat.S_IMODE(L.XAUTH.stat().st_mode), 0o600)
        first = L.XAUTH.read_bytes()
        self.assertIn(b'MIT-MAGIC-COOKIE-1', first)
        self.assertEqual(json.loads((await self.written(self.lay.bin / 'Xvnc.log')).read_text()), L.xvnc_argv(3)[1:])
        self.assertEqual(json.loads((await self.written(self.lay.bin / 'openbox.log')).read_text()), L.openbox_argv()[1:])
        self.stop.set()
        self.assertEqual(await asyncio.wait_for(task, 10), 0)

    async def test_a_cancelled_role_leaves_no_child_running(self):
        task = asyncio.ensure_future(L.run_display(self.stop))
        await self.until_ready(task)
        pids = [int(x) for x in (self.lay.bin / 'pids').read_text().split()]
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        deadline = time.monotonic() + 0.3
        for pid in pids:
            try:
                done, _ = os.waitpid(pid, os.WNOHANG)
                while done == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.001)
                    done, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                continue                     # already reaped by its supervisor
            self.assertEqual(done, pid, 'child ' + str(pid) + ' still runs')

    async def test_a_display_whose_window_manager_dies_exits_non_zero(self):
        (self.lay.bin / 'die-openbox').write_text('')
        task = asyncio.ensure_future(L.run_display(self.stop))
        self.assertEqual(await asyncio.wait_for(task, 10), L.EXIT_FAILED)
        self.assertTrue(any('openbox ended on its own' in line for line in self.logs))

    async def test_an_xvnc_that_reports_another_display_is_a_failed_start(self):
        (self.lay.bin / 'display').write_text('48')
        task = asyncio.ensure_future(L.run_display(self.stop))
        self.assertEqual(await asyncio.wait_for(task, 10), L.EXIT_FAILED)

    async def test_the_session_hands_the_credential_to_the_keyring_on_stdin_only(self):
        with patch.object(L, 'keystore_state', unlocked):
            task = asyncio.ensure_future(L.run_session(self.stop))
            await self.until_ready(task)
            self.assertFalse(task.done())
            self.assertEqual((await self.written(self.lay.bin / 'keyring-stdin')).read_bytes(), b'not-the-real-secret')
            self.assertNotIn('not-the-real-secret', (self.lay.bin / 'gnome-keyring-daemon.log').read_text())
            self.assertNotIn('not-the-real-secret', ' '.join(self.logs))
            self.assertEqual(json.loads((await self.written(self.lay.bin / 'dbus-daemon.log')).read_text()),
                             L.dbus_argv(3)[1:])
            self.stop.set()
            self.assertEqual(await asyncio.wait_for(task, 10), 0)

    async def test_a_session_without_its_credential_refuses(self):
        (self.cred / 'keyring').unlink()
        self.assertEqual(await asyncio.wait_for(L.run_session(self.stop), 10), L.EXIT_KEYSTORE)
        self.assertFalse((self.lay.bin / 'dbus-daemon.log').exists(), 'nothing started')

    async def test_a_keyring_the_credential_does_not_open_refuses_and_replaces_nothing(self):
        with patch.object(L, 'keystore_state', lambda *a, **k: ('locked', 'login is locked')):
            code = await asyncio.wait_for(L.run_session(self.stop), 15)
        self.assertEqual(code, L.EXIT_KEYSTORE)
        self.assertTrue(any('nothing was replaced' in line.lower() for line in self.logs))

    async def test_a_keyring_that_dies_at_start_is_a_restartable_failure(self):
        (self.lay.bin / 'die-gnome-keyring-daemon').write_text('')
        with patch.object(L, 'keystore_state', lambda *a, **k: ('absent', 'no service')):
            code = await asyncio.wait_for(L.run_session(self.stop), 15)
        self.assertEqual(code, L.EXIT_FAILED)


class SignalTests(unittest.TestCase):
    """The real process: SIGTERM is a deliberate stop (exit 0); Chromium dying is a failure (exit 1)."""

    DRIVER = r'''
import json, os, pathlib, sys
sys.path.insert(0, sys.argv[1])
import ce_browser_launch as L
for name, value in json.loads(sys.argv[2]).items():
    setattr(L, name, pathlib.Path(value) if isinstance(value, str) else value)
L.keystore_state = lambda *a, **k: ('unlocked', 'test')
# Policy bytes and folder contents remain validated; the fixture owns this temporary policy.
fixture_root_owned = L._root_owned
def fixture_policy_owned(path, uid, *, chain=True):
    path = pathlib.Path(path)
    if L.CHROMIUM_POLICY.parent in (path, *path.parents):
        root = L.CHROMIUM_POLICY.parents[4]
        parts = [path] + ([p for p in path.parents if p == root or root in p.parents] if chain else [])
        return all(fixture_root_owned(p, os.getuid(), chain=False) for p in parts)
    return fixture_root_owned(path, uid, chain=chain)
L._root_owned = fixture_policy_owned
# This existing fixture exercises signals around fake Chromium in the host namespace. The actual
# PID-1 guard and reaping are exercised separately in test_browser_process_view's own namespaces.
L.require_private_process_view = lambda: None
L.download_cap.check_in_unit_mount = lambda **k: {'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'fixture'}
sys.exit(L.main(['browser']))
'''

    def launch(self, lay):
        driver = lay.root / 'driver.py'
        driver.write_text(self.DRIVER)
        paths = {k: (str(v) if isinstance(v, pathlib.Path) else v) for k, v in lay.paths.items()}
        env = {k: v for k, v in os.environ.items() if k != 'NOTIFY_SOCKET'}
        p = subprocess.Popen([sys.executable, '-I', str(driver), str(ROOT / 'kit/lib'), json.dumps(paths)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        deadline = time.monotonic() + 15
        while not lay.paths['CDP_SOCKET'].exists() and time.monotonic() < deadline and p.poll() is None:
            time.sleep(0.05)
        self.assertTrue(lay.paths['CDP_SOCKET'].exists(), p.stderr.read() if p.poll() is not None else 'no socket')
        return p

    def test_sigterm_is_a_clean_stop(self):
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            p = self.launch(lay)
            p.send_signal(signal.SIGTERM)
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, err)
            self.assertIn('Stopped on request: Chromium closed gracefully', err)

    def test_chromium_killed_is_a_failure(self):
        with Layout() as lay:
            lay.chromium()
            lay.profile()
            p = self.launch(lay)
            start = json.loads(lay.log.read_text().splitlines()[0][len('START '):])
            os.kill(start['pid'], signal.SIGKILL)
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, L.EXIT_FAILED, err)
            self.assertIn('killed by SIGKILL', err)



WEBDRIVER_PAGE = (b"<!doctype html><title>webdriver</title>"
                  b"<script>fetch('/report?webdriver=' + navigator.webdriver);</script>")


@requires_live
@unittest.skipUnless(L.CHROMIUM.exists() and shutil.which('Xvfb'), 'Chromium or Xvfb is not installed')
class LiveWebdriverTests(unittest.TestCase):
    """The installed Chromium, with the launcher's own switches and its debugging pipe, reports navigator.webdriver
    false, so Google lets the owner sign in. Without --disable-blink-features=AutomationControlled the same launch
    reports true (Google: "This browser or app may not be secure", the owner, 2026-10-15)."""

    def report(self, argv_switches):
        import http.server
        import socketserver
        import threading
        got = []

        class Page(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith('/report?'):
                    got.append(self.path.split('?', 1)[1])
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(WEBDRIVER_PAGE)

        with tempfile.TemporaryDirectory() as d, socketserver.TCPServer(('127.0.0.1', 0), Page) as srv:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            # A display nobody holds: a stale socket or another server would get this Chromium (DELTA11B-5).
            display = next((n for n in range(90, 140) if not os.path.exists('/tmp/.X11-unix/X%d' % n)), None)
            if display is None:
                self.skipTest('no free X display in :90-:139')
            xvfb = subprocess.Popen(['Xvfb', ':%d' % display, '-screen', '0', '1280x800x24', '-nolisten', 'tcp'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 10
                while not os.path.exists('/tmp/.X11-unix/X%d' % display) or xvfb.poll() is not None:
                    if time.monotonic() > deadline or xvfb.poll() is not None:
                        self.skipTest('Xvfb did not start on :%d' % display)
                    time.sleep(0.05)
                to_r, to_w = os.pipe()          # Chromium reads its commands on fd 3 and writes on fd 4
                from_r, from_w = os.pipe()

                def pipes():
                    os.dup2(to_r, 3)
                    os.dup2(from_w, 4)
                argv = ([str(L.CHROMIUM), '--user-data-dir=' + d, '--password-store=basic', '--disable-gpu']
                        + argv_switches + ['http://127.0.0.1:%d/' % srv.server_address[1]])
                env = {'PATH': '/usr/bin:/bin', 'HOME': d, 'DISPLAY': ':%d' % display, 'LANG': 'C.UTF-8'}
                chrome = subprocess.Popen(argv, env=env, pass_fds=(3, 4), preexec_fn=pipes,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 30
                    while not got and time.monotonic() < deadline and chrome.poll() is None:
                        time.sleep(0.1)
                finally:
                    chrome.terminate()
                    try:
                        chrome.wait(10)
                    except subprocess.TimeoutExpired:
                        chrome.kill()
                    for fd in (to_r, to_w, from_r, from_w):
                        os.close(fd)
                srv.shutdown()
            finally:
                xvfb.terminate()
                xvfb.wait(10)
        self.assertTrue(got, 'the page never reported')
        return got[0]

    def test_the_launchers_switches_report_no_webdriver(self):
        # Every switch the launcher gives Chromium, but its own profile and key store.
        own = [s for s in L.chromium_argv(dict(L.DEFAULT_SETTINGS))[1:]
               if not s.startswith(('--user-data-dir=', '--profile-directory=', '--password-store='))]
        self.assertIn('--remote-debugging-pipe', own)
        self.assertEqual(self.report(own), 'webdriver=false')
        without = [s for s in own if s != '--disable-blink-features=AutomationControlled']
        self.assertEqual(self.report(without), 'webdriver=true', 'the pipe alone no longer marks automation?')


class RestartProfileCheckTests(unittest.TestCase):
    """#408: synthetic kernel files only; no privileged helper, namespace or service is run."""

    def setUp(self):
        import ce_browser_instances as I
        self.instances = (I.MAIN,)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.proc = self.root / 'proc'
        (self.proc / 'self').mkdir(parents=True)
        self.status = self.proc / 'self/status'
        self.status.write_text('Uid:\t1000 1000 1000 1000\nGid:\t1000 1000 1000 1000\nNoNewPrivs:\t1\n'
                               + ''.join(name + ':\t0\n' for name in
                                         ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb')))
        self.cgroup = self.root / 'cgroup'
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        profile = self.root / 'profile'
        profile.mkdir()
        (self.proc / 'locks').write_text('')
        self.stack.enter_context(patch.object(L, 'paths', return_value=type('Paths', (), {'PROFILE': profile})()))
        for name, value in (('PROC', self.proc), ('CGROUP', self.cgroup)):
            self.stack.enter_context(patch.object(L, name, value))
        for name, value in (('getuid', 1000), ('getgid', 1000), ('getresuid', (1000,) * 3),
                            ('getresgid', (1000,) * 3)):
            self.stack.enter_context(patch.object(L.os, name, return_value=value))
        self.stack.enter_context(patch.object(L, 'close_inherited'))
        self.stack.enter_context(patch.object(L.pwd, 'getpwnam', return_value=
                                             type('Account', (), {'pw_uid': 1000, 'pw_gid': 1000})()))

    def kernel(self, instance, membership=None, members='431\n'):
        group = '/ce.slice/' + instance.slice + '/' + instance.unit()
        (self.proc / '431').mkdir(exist_ok=True)
        (self.proc / '431/cgroup').write_text('0::' + (group if membership is None else membership) + '\n')
        unit = self.cgroup / group.lstrip('/')
        unit.mkdir(parents=True, exist_ok=True)
        (unit / 'cgroup.procs').write_text(members)
        return self.proc / '431/cgroup', unit / 'cgroup.procs'

    def read(self, instance, lock, pre_stop=True):
        with patch.object(L, 'lock_state', return_value=lock), contextlib.redirect_stderr(io.StringIO()) as out:
            code = L._owner_profile_entry(instance.name, pre_stop=pre_stop)
        return code, out.getvalue()

    def test_pre_stop_accepts_live_only_with_both_kernel_membership_facts(self):
        for instance in self.instances:
            with self.subTest(instance=instance.name):
                self.kernel(instance)
                self.assertEqual(self.read(instance, {'state': 'live', 'host_pid': 431}), (0, ''))

    def test_live_in_another_cgroup_cannot_borrow_the_browser_unit_name(self):
        for instance in self.instances:
            with self.subTest(instance=instance.name):
                self.kernel(instance, membership='/foreign.slice/' + instance.unit())
                code, out = self.read(instance, {'state': 'live', 'host_pid': 431})
                self.assertEqual(code, L.EXIT_PROFILE_IN_USE)
                self.assertIn('profile-in-use', out)

    def test_missing_denied_or_invalid_cgroup_and_pid_facts_are_unknown(self):
        instance = self.instances[0]
        cases = ('missing-holder-cgroup', 'missing-unit-cgroup', 'denied-holder-cgroup', 'denied-unit-cgroup',
                 'malformed-holder-cgroup', 'malformed-unit-cgroup', 'holder-left-unit',
                 'missing-host-pid', 'namespace-pid-only', 'zero-pid', 'text-pid')
        for case in cases:
            with self.subTest(case=case), contextlib.ExitStack() as stack:
                holder, unit = self.kernel(instance)
                lock = {'state': 'live', 'host_pid': 431}
                if case.startswith('missing-') and case.endswith('cgroup'):
                    (holder if 'holder' in case else unit).unlink()
                elif case.startswith('denied-'):
                    denied = holder if 'holder' in case else unit
                    original = pathlib.Path.read_text
                    def read(path, *args, **kw):
                        if path == denied:
                            raise PermissionError('synthetic kernel denial')
                        return original(path, *args, **kw)
                    stack.enter_context(patch.object(pathlib.Path, 'read_text', read))
                elif case == 'malformed-holder-cgroup':
                    holder.write_text('unavailable\n')
                elif case == 'malformed-unit-cgroup':
                    unit.write_text('not-a-pid\n')
                elif case == 'holder-left-unit':
                    unit.write_text('999\n')
                elif case == 'missing-host-pid':
                    lock.pop('host_pid')
                elif case == 'namespace-pid-only':
                    lock = {'state': 'live', 'pid': 431}
                elif case == 'zero-pid':
                    lock['host_pid'] = 0
                elif case == 'text-pid':
                    lock['host_pid'] = '431'
                code, out = self.read(instance, lock)
                self.assertEqual(code, L.EXIT_PROFILE_UNKNOWN)
                self.assertIn('profile-unknown, exit 255', out)
                self.assertIn('host profile-check: SingletonLock unknown', out)

    def test_unknown_refuses_but_other_post_stop_checks_keep_their_authority(self):
        instance = self.instances[0]
        for state, expected in (('unknown', 255), ('free', 0), ('stale', 0), ('foreign', 0)):
            with self.subTest(state=state):
                self.assertEqual(self.read(instance, {'state': state})[0], expected)

    def test_execcondition_default_entry_keeps_every_existing_lock_verdict(self):
        for instance in self.instances:
            self.kernel(instance)
            for state, expected in (('unknown', 255), ('live', 13), ('foreign', 13), ('free', 0), ('stale', 0)):
                with self.subTest(instance=instance.name, state=state):
                    self.assertEqual(self.read(instance, {'state': state, 'host_pid': 431}, pre_stop=False)[0],
                                     expected)

    def test_pre_stop_still_requires_the_permanent_privilege_drop_before_profile_reads(self):
        self.status.write_text(self.status.read_text().replace('NoNewPrivs:\t1', 'NoNewPrivs:\t0'))
        with patch.object(L, 'lock_state', side_effect=AssertionError('must not read profile')), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(L._owner_profile_entry(self.instances[0].name, pre_stop=True), L.EXIT_SETTINGS)

    def test_fixed_execcondition_argv_is_unchanged_and_only_restart_selects_pre_stop(self):
        import ce_browser_instances as I
        for instance in self.instances:
            with self.subTest(instance=instance.name), I.selected(instance):
                code = ('import sys; sys.path.insert(0, ' + repr(str(pathlib.Path(L.__file__).resolve().parent)) + '); '
                        'import ce_browser_launch as L; sys.exit(L._owner_profile_entry('
                        + repr(instance.name) + '))')
                expected = ['/usr/bin/setpriv', '--reuid=j3w1', '--regid=j3w1', '--clear-groups', '--inh-caps=-all',
                            '--ambient-caps=-all', '--bounding-set=-all', '--no-new-privs', '--',
                            '/usr/bin/python3', '-I', '-c', code]
                self.assertEqual(L.profile_check_argv(), expected)
                with patch.object(L, '_require_manager_process_view') as proof, \
                        patch.object(L.os, 'execve', side_effect=RuntimeError('synthetic exec')) as execute:
                    with self.assertRaisesRegex(RuntimeError, 'synthetic exec'):
                        L._manager_profile_check()
                proof.assert_called_once_with()
                execute.assert_called_once_with(expected[0], expected, {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'})
                restart = L.profile_check_argv(pre_stop=True)
                self.assertEqual(restart[:-1], expected[:-1])
                self.assertEqual(restart[-1], code[:-2] + ', pre_stop=True))')


class StageDBrowserLaunchFenceTests(unittest.TestCase):
    def _hold(self):
        import ce_stage_d as stage_d
        return stage_d.HOLD_ROOT / 'var/lib/ce-dev-stage-d/hold'

    def test_main_proceeds_when_held(self):
        hold = self._hold()
        hold.write_text('{"hold":true}\n')

        # Ordinary MAIN browser is unaffected when Stage D hold is active.
        with patch.object(L, 'close_inherited'), \
                patch.object(L, '_manager_profile_check', return_value=0) as main_prof:
            self.assertEqual(L.main(['profile-check']), 0)
        main_prof.assert_called_once()


class DownloadCapMountProofTests(unittest.TestCase):
    """#681 read-only mount proof regressions: missing, wrong, oversized or unsafe mounts fail closed without fallback."""

    def _fixture(self, root: pathlib.Path, *, image_size=None, allocated_blocks=None,
                 fstype='ext4', mount_root='/', source='/dev/loop7',
                 mount_opts='rw,nodev,nosuid,noexec', super_opts='rw',
                 backing_file=None, offset='0', sizelimit='0', loop_sectors=None,
                 vfs_blocks=480000, vfs_frsize=4096, vfs_bavail=400000,
                 mount_present=True, distinct_dev=True, mp_mode=0o700, img_mode=0o600,
                 dir_mode=0o700, nlink=1):
        import ce_browser_download_cap as cap
        limit = cap.LIMIT_BYTES
        image_size = limit if image_size is None else image_size
        loop_sectors = limit // 512 if loop_sectors is None else loop_sectors
        home = root / 'home'
        user_home = home / 'j3w1'
        downloads = user_home / 'Downloads'
        mp = downloads / 'ce-browser'
        img_dir = home / '.ce-browser-downloads'
        img = img_dir / 'downloads.img'
        proc = root / 'proc'
        sys_dev = root / 'sys/dev/block'
        for d in (home, user_home, downloads, mp, img_dir, proc / 'self', sys_dev):
            d.mkdir(parents=True, exist_ok=True)
        for d in (root, home, user_home, downloads):
            d.chmod(0o755)
        img_dir.chmod(dir_mode)
        mp.chmod(mp_mode)
        img.write_bytes(b'')
        img.chmod(img_mode)

        mp_real = os.lstat(mp)
        img_real = os.lstat(img)
        mp_dev = os.makedev(7, 7) if distinct_dev else mp_real.st_dev
        major_minor = f'{os.major(mp_dev)}:{os.minor(mp_dev)}'
        if mount_present:
            line = f'99 25 {major_minor} {mount_root} {mp} {mount_opts} shared:1 - {fstype} {source} {super_opts}\n'
        else:
            line = f'25 1 8:1 / {home} rw,relatime shared:1 - ext4 /dev/sda1 rw\n'
        (proc / 'self/mountinfo').write_text(line)
        dev_dir = sys_dev / major_minor
        (dev_dir / 'loop').mkdir(parents=True, exist_ok=True)
        (dev_dir / 'loop/backing_file').write_text((str(img) if backing_file is None else backing_file) + '\n')
        (dev_dir / 'loop/offset').write_text(offset + '\n')
        (dev_dir / 'loop/sizelimit').write_text(sizelimit + '\n')
        (dev_dir / 'size').write_text(str(loop_sectors) + '\n')

        real_lstat = os.lstat
        alloc = (limit // 512) if allocated_blocks is None else allocated_blocks

        class FakeStat:
            def __init__(self, base, **overrides):
                for attr in ('st_mode', 'st_ino', 'st_dev', 'st_nlink', 'st_uid', 'st_gid',
                             'st_size', 'st_atime', 'st_mtime', 'st_ctime', 'st_blocks'):
                    setattr(self, attr, overrides.get(attr, getattr(base, attr)))

        def fake_lstat(path, *a, **kw):
            p = pathlib.Path(os.path.abspath(path))
            st = real_lstat(path, *a, **kw)
            if p == mp:
                return FakeStat(st, st_dev=mp_dev)
            if p == img:
                return FakeStat(st, st_size=image_size, st_blocks=alloc, st_nlink=nlink)
            return st

        vfs = type('VFS', (), {'f_blocks': vfs_blocks, 'f_frsize': vfs_frsize,
                               'f_bavail': vfs_bavail, 'f_bfree': vfs_bavail})()
        return mp, img, proc, sys_dev, fake_lstat, (lambda _p: vfs)

    def test_exact_preallocated_mount_passes_read_only_proof(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, proc, sys_dev, fake_lstat, fake_vfs = self._fixture(root)
            with patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                res = cap.verify_mount(
                    mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                    trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root, statvfs_fn=fake_vfs,
                )
            self.assertTrue(res['ok'], res)
            self.assertEqual(res['state'], 'ok')
            self.assertEqual(res['limit_bytes'], 2_000_000_000)
            self.assertEqual(res['fstype'], 'ext4')
            self.assertEqual(set(res['options']), {'rw', 'nodev', 'nosuid', 'noexec'})
            # Mount unit renders exact paths and hardened options (including explicit nodiscard).
            unit_text = cap.mount_unit_text()
            self.assertIn('What=/home/.ce-browser-downloads/downloads.img\n', unit_text)
            self.assertIn('Where=/home/j3w1/Downloads/ce-browser\n', unit_text)
            self.assertIn('Options=loop,rw,nodev,nosuid,noexec,nodiscard\n', unit_text)
            self.assertIn('AssertDirectoryNotEmpty=!/home/j3w1/Downloads/ce-browser\n', unit_text)
            # Managed udev rule scopes discard disablement strictly to exact backing paths at offset 0.
            rule_text = cap.udev_rule_text()
            self.assertIn('ATTR{loop/backing_file}=="/home/.ce-browser-downloads/downloads.img"', rule_text)
            self.assertIn('ATTR{loop/backing_file}=="/home/.ce-browser-downloads/.downloads.img.stage"', rule_text)
            self.assertIn('ATTR{loop/offset}=="0"', rule_text)
            self.assertIn('ENV{DEVTYPE}=="disk"', rule_text)
            self.assertIn('ATTR{queue/discard_max_bytes}="0"', rule_text)
            # When queue/discard_max_bytes exists in sysfs, verify_mount reports it read-only.
            (sys_dev / '7:7/queue').mkdir(parents=True, exist_ok=True)
            (sys_dev / '7:7/queue/discard_max_bytes').write_text('0\n')
            with patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                res2 = cap.verify_mount(
                    mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                    trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root, statvfs_fn=fake_vfs,
                )
            self.assertTrue(res2['ok'], res2)
            self.assertEqual(res2.get('loop_discard_max_bytes'), 0)

    def test_missing_wrong_oversized_and_unsafe_mounts_refuse_without_fallback(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()
        cases = [
            ('missing-mount', dict(mount_present=False), 'missing'),
            ('same-device-home', dict(distinct_dev=False), 'missing'),
            ('wrong-fstype', dict(fstype='tmpfs'), 'wrong-mount'),
            ('missing-noexec', dict(mount_opts='rw,nodev,nosuid'), 'wrong-mount'),
            ('missing-nosuid', dict(mount_opts='rw,nodev,noexec'), 'wrong-mount'),
            ('missing-nodev', dict(mount_opts='rw,nosuid,noexec'), 'wrong-mount'),
            ('read-only', dict(mount_opts='ro,nodev,nosuid,noexec', super_opts='ro'), 'wrong-mount'),
            ('discard-super-opt', dict(super_opts='rw,discard'), 'wrong-mount'),
            ('discard-mount-opt', dict(mount_opts='rw,nodev,nosuid,noexec,discard'), 'wrong-mount'),
            ('bind-subdir', dict(mount_root='/subdir'), 'wrong-mount'),
            ('non-loop-source', dict(source='/dev/sda2'), 'wrong-mount'),
            ('wrong-backing', dict(backing_file='/home/j3w1/evil.img'), 'wrong-mount'),
            ('deleted-backing', dict(backing_file='/home/.ce-browser-downloads/downloads.img (deleted)'), 'wrong-mount'),
            ('nonzero-offset', dict(offset='4096'), 'wrong-mount'),
            ('oversized-loop', dict(loop_sectors=(cap.LIMIT_BYTES // 512) + 8), 'oversized'),
            ('oversized-image', dict(image_size=cap.LIMIT_BYTES + 1), 'oversized'),
            ('undersized-image', dict(image_size=cap.LIMIT_BYTES - 4096), 'unsafe-backing'),
            ('sparse-image', dict(allocated_blocks=10), 'unsafe-backing'),
            ('hardlinked-image', dict(nlink=2), 'unsafe-backing'),
            ('group-readable-image', dict(img_mode=0o640), 'unsafe-backing'),
            ('group-readable-dir', dict(dir_mode=0o750), 'unsafe-backing'),
            ('group-readable-mp', dict(mp_mode=0o755), 'unsafe-path'),
            ('oversized-statvfs', dict(vfs_blocks=600000, vfs_frsize=4096), 'oversized'),
        ]
        for name, kw, expected_state in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                mp, img, proc, sys_dev, fake_lstat, fake_vfs = self._fixture(root, **kw)
                with patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                    res = cap.verify_mount(
                        mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                        trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root, statvfs_fn=fake_vfs,
                    )
                self.assertFalse(res['ok'], f'{name} unexpectedly passed: {res}')
                self.assertEqual(res['state'], expected_state, f'{name}: {res}')

    def test_symlink_mountpoint_or_backing_refuses(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, proc, sys_dev, _, fake_vfs = self._fixture(root)
            elsewhere = root / 'elsewhere'
            elsewhere.mkdir()
            mp.rmdir()
            mp.symlink_to(elsewhere)
            res = cap.verify_mount(
                mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root, statvfs_fn=fake_vfs,
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['state'], 'unsafe-path')

    def test_launcher_download_mount_check_and_preflight_fail_closed_for_main_only(self):
        # Privileged download-mount-check refuses non-root, allows unmigrated,
        # and refuses committed/unsafe failures.
        with patch.object(L, 'close_inherited'), \
                patch.object(os, 'getresuid', return_value=(1000, 1000, 1000)):
            self.assertEqual(L.main(['download-mount-check']), L.EXIT_SETTINGS)
        with patch.object(L, 'close_inherited'), \
                patch.object(os, 'getresuid', return_value=(0, 0, 0)), \
                patch.object(L.download_cap, 'check_startup_mount',
                             return_value={'ok': False, 'enforced': True, 'state': 'missing', 'detail': 'not mounted'}):
            self.assertEqual(L.main(['download-mount-check']), L.EXIT_SETTINGS)
        with patch.object(L, 'close_inherited'), \
                patch.object(os, 'getresuid', return_value=(0, 0, 0)), \
                patch.object(L.download_cap, 'check_startup_mount',
                             return_value={'ok': True, 'enforced': False, 'state': 'unmigrated', 'detail': 'unmigrated'}):
            self.assertEqual(L.main(['download-mount-check']), 0)
        with patch.object(L, 'close_inherited'), \
                patch.object(os, 'getresuid', return_value=(0, 0, 0)), \
                patch.object(L.download_cap, 'check_startup_mount',
                             return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'ok'}):
            self.assertEqual(L.main(['download-mount-check']), 0)

        # In-unit preflight: genuinely unmigrated passes on MAIN; committed missing mount or corrupt
        # state fails closed (zero fallback).
        with Layout(download_mount_ok=False) as lay:
            lay.chromium()
            lay.profile()
            uid = os.getuid()
            sp = lay.root / 'etc/ce-dev/browser-download-cap.json'
            dps = (
                lay.root / 'etc/systemd/system/ce-browser.service.d/ce-download-cap.conf',
                lay.root / 'etc/systemd/system/ce-browser-controller.service.d/ce-download-cap.conf',
            )
            img = lay.root / 'home/.ce-browser-downloads/downloads.img'
            real_in_unit = L.download_cap.check_in_unit_mount

            def isolated_in_unit(**kw):
                return real_in_unit(
                    mountpoint=lay.paths['DOWNLOADS'], image_path=img, state_path=sp,
                    dropin_paths=dps, proc=lay.paths['PROC'], trusted_uid=uid, boundary=lay.root,
                )

            # An existing root-only systemd directory can hide even an absent drop-in.
            dps[1].parent.mkdir(parents=True, mode=0o700)
            open_file = os.open

            def scout_open(path, *args, **kwargs):
                if path == dps[1]:
                    raise PermissionError(errno.EACCES, 'Permission denied', str(path))
                return open_file(path, *args, **kwargs)

            def scout_status():
                return L.download_cap.status_summary(
                    mountpoint=lay.paths['DOWNLOADS'], image_path=img, state_path=sp,
                    dropin_paths=dps, proc=lay.paths['PROC'], trusted_uid=uid, boundary=lay.root,
                    privileged=False,
                )

            # 1. Genuinely unmigrated: the launcher starts, but scouts cannot download share links.
            with patch.object(os, 'open', side_effect=scout_open), \
                    patch.object(L, 'keystore_state', unlocked), \
                    patch.object(L.download_cap, 'check_in_unit_mount', side_effect=isolated_in_unit):
                facts = L.preflight(dict(L.DEFAULT_SETTINGS), trusted_uid=uid)
                status = scout_status()
            self.assertEqual(facts['lock'], 'free')
            self.assertEqual(status['state'], 'unmigrated')
            self.assertFalse(status['ok'])

            # 2. Committed state with missing mount: preflight fails closed (exit 10, no fallback).
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps({
                'schema': 1, 'kind': 'ce-browser-download-cap', 'state': 'active',
                'limit_bytes': L.download_cap.LIMIT_BYTES,
                'mountpoint': str(lay.paths['DOWNLOADS']), 'image_path': str(img),
                'mount_unit': L.download_cap.MOUNT_UNIT, 'activated_at_unix': 1000.0,
            }) + '\n')
            sp.chmod(0o644)
            for dp in dps:
                dp.parent.mkdir(parents=True, exist_ok=True)
                dp.write_text(L.download_cap.dropin_text(mountpoint=lay.paths['DOWNLOADS']))
                dp.chmod(0o644)
            with patch.object(os, 'open', side_effect=scout_open), \
                    patch.object(L, 'keystore_state', unlocked), \
                    patch.object(L.download_cap, 'check_in_unit_mount', side_effect=isolated_in_unit):
                with self.assertRaises(L.Refusal) as caught:
                    L.preflight(dict(L.DEFAULT_SETTINGS), trusted_uid=uid)
                status = scout_status()
            self.assertEqual(caught.exception.code, L.EXIT_SETTINGS)
            self.assertIn('No fallback to uncapped /home', str(caught.exception))
            self.assertEqual(status['state'], 'missing')
            self.assertFalse(status['ok'])

            # 3. Corrupt state file: preflight fails closed (exit 10).
            sp.write_text('not-json')
            with patch.object(L, 'keystore_state', unlocked), \
                    patch.object(L.download_cap, 'check_in_unit_mount', side_effect=isolated_in_unit):
                with self.assertRaises(L.Refusal) as caught:
                    L.preflight(dict(L.DEFAULT_SETTINGS), trusted_uid=uid)
            self.assertEqual(caught.exception.code, L.EXIT_SETTINGS)
            self.assertIn('unsafe-state', str(caught.exception))


class DownloadCapMigrationTests(unittest.TestCase):
    """#681 migration failure/retry regressions: real files, SHA-256 verification and atomic rollback, no live mounts."""

    def _env(self, root: pathlib.Path, *, limit_bytes=64 * 1024, min_headroom=4096, space_margin=4096,
             vfs_avail=48 * 1024, active_units=('inactive', 'inactive'), start_rc=0, enable_rc=0,
             reload_rc=0):
        import ce_browser_download_cap as cap
        home = root / 'home'
        user_home = home / 'j3w1'
        downloads = user_home / 'Downloads'
        mp = downloads / 'ce-browser'
        img_dir = home / '.ce-browser-downloads'
        img = img_dir / 'downloads.img'
        state_path = root / 'etc/ce-dev/browser-download-cap.json'
        dropin_paths = (
            root / 'etc/systemd/system/ce-browser.service.d/ce-download-cap.conf',
            root / 'etc/systemd/system/ce-browser-controller.service.d/ce-download-cap.conf',
        )
        proc = root / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/mountinfo').write_text('')
        for d in (home, user_home, downloads):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o755)
        mp.mkdir(mode=0o700)

        # Simulated backing store contents: maps stage_img / img -> directory holding filesystem contents.
        backing_trees: dict[pathlib.Path, pathlib.Path] = {}
        state = {'mounted': False, 'calls': [], 'start_rc': start_rc, 'enable_rc': enable_rc,
                 'reload_rc': reload_rc, 'active_units': list(active_units), 'vfs_avail': vfs_avail,
                 'state_path': state_path, 'dropin_paths': dropin_paths}

        def preallocate(path: pathlib.Path, size: int):
            cap.preallocate_image(path, limit_bytes=size, require_allocated=False)

        def mkfs(path: pathlib.Path):
            state['calls'].append(('mkfs', str(path)))
            tree = root / ('fs-' + str(len(backing_trees)))
            tree.mkdir()
            (tree / 'lost+found').mkdir(mode=0o700)
            backing_trees[path] = tree

        def mount_stage(src_img: pathlib.Path, target_mnt: pathlib.Path):
            state['calls'].append(('mount-stage', str(src_img), str(target_mnt)))
            tree = backing_trees[src_img]
            # Swap empty target_mnt with a symlink-free real directory move for staging copy/verify.
            os.rmdir(target_mnt)
            os.rename(tree, target_mnt)
            backing_trees[src_img] = target_mnt

        def umount_stage(target_mnt: pathlib.Path):
            state['calls'].append(('umount-stage', str(target_mnt)))
            # Move filesystem contents back to backing storage and restore empty stage mount dir.
            saved = root / ('fs-unmounted-' + str(len(state['calls'])))
            os.rename(target_mnt, saved)
            os.mkdir(target_mnt, 0o700)
            for k, v in list(backing_trees.items()):
                if v == target_mnt:
                    backing_trees[k] = saved

        def fsck(path: pathlib.Path):
            state['calls'].append(('e2fsck', str(path)))

        def run_cmd(argv, timeout=120):
            state['calls'].append(list(argv))
            if argv[:2] == ['systemctl', 'is-active']:
                any_active = any(s not in ('inactive', 'failed') for s in state['active_units'])
                return (0 if any_active else 3), '\n'.join(state['active_units'])
            if argv[:2] == ['systemctl', 'start'] and argv[-1] == cap.MOUNT_UNIT:
                if state['start_rc'] != 0:
                    return state['start_rc'], 'simulated mount start failure'
                # Simulate systemd mounting the image's filesystem at mp.
                staged = backing_trees.get(img_dir / cap.STAGE_IMAGE.name) or backing_trees.get(img)
                if staged is not None and staged.is_dir():
                    os.rmdir(mp)
                    os.rename(staged, mp)
                    backing_trees[img] = mp
                state['mounted'] = True
                (proc / 'self/mountinfo').write_text(
                    f'99 25 7:7 / {mp} rw,nodev,nosuid,noexec - ext4 /dev/loop7 rw\n'
                )
                return 0, ''
            if argv[:2] == ['systemctl', 'stop'] and argv[-1] == cap.MOUNT_UNIT:
                if state['mounted']:
                    saved = root / ('fs-stopped-' + str(len(state['calls'])))
                    os.rename(mp, saved)
                    os.mkdir(mp, 0o700)
                    backing_trees[img] = saved
                    state['mounted'] = False
                (proc / 'self/mountinfo').write_text('')
                return 0, ''
            if argv[:2] == ['systemctl', 'enable'] and argv[-1] == cap.MOUNT_UNIT:
                return state['enable_rc'], ''
            if argv[:2] == ['systemctl', 'daemon-reload']:
                return state['reload_rc'], ''
            return 0, ''

        def verify_fn():
            if state['mounted']:
                return {'ok': True, 'state': 'ok', 'detail': 'simulated live mount ok',
                        'mountpoint': str(mp), 'image_path': str(img), 'limit_bytes': limit_bytes}
            return {'ok': False, 'state': 'missing', 'detail': 'not mounted',
                    'mountpoint': str(mp), 'image_path': str(img), 'limit_bytes': limit_bytes}

        def statvfs_fn(_path):
            blocks = max(1, state['vfs_avail'] // 4096)
            return type('VFS', (), {'f_blocks': limit_bytes // 4096, 'f_frsize': 4096,
                                    'f_bavail': blocks, 'f_bfree': blocks})()

        uid, gid = os.getuid(), os.getgid()
        common = dict(
            mountpoint=mp, image_path=img, state_path=state_path, dropin_paths=dropin_paths,
            home_mount=home, proc=proc, run_cmd=run_cmd,
            trusted_uid=uid, owner_uid=uid, owner_gid=gid, limit_bytes=limit_bytes,
            space_margin=space_margin, min_headroom=min_headroom, boundary=root,
            verify_fn=verify_fn, statvfs_fn=statvfs_fn, preallocate_fn=preallocate,
            mkfs_fn=mkfs, fsck_fn=fsck, mount_stage_fn=mount_stage, umount_stage_fn=umount_stage,
            require_allocated=False, chown_enabled=False,
        )
        return mp, img, state, common

    def test_fresh_empty_setup_prepares_image_without_starting_units(self):
        import ce_browser_download_cap as cap
        with tempfile.TemporaryDirectory() as d:
            mp, img, state, common = self._env(pathlib.Path(d))
            res = cap.ensure_migrated(activate=False, **common)
            self.assertEqual(res['state'], 'prepared', res)
            self.assertTrue(img.is_file())
            self.assertEqual(img.stat().st_size, common['limit_bytes'])
            self.assertFalse(state['mounted'])
            self.assertFalse([c for c in state['calls'] if isinstance(c, list) and 'start' in c])

    def test_nonempty_migration_verifies_bytes_permissions_and_preserves_originals(self):
        import ce_browser_download_cap as cap
        with tempfile.TemporaryDirectory() as d:
            mp, img, state, common = self._env(pathlib.Path(d))
            (mp / 'report.pdf').write_bytes(b'owner-download-bytes')
            (mp / 'report.pdf').chmod(0o640)
            uploads = mp / '.ce-uploads/session-abc'
            uploads.mkdir(parents=True)
            (uploads / 'staged.txt').write_bytes(b'staged-upload-content')
            (uploads / 'staged.txt').chmod(0o600)

            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'migrated', res)
            self.assertEqual(res['files'], 2)
            self.assertTrue(state['mounted'])
            # Live mounted files match byte-for-byte and mode-for-mode.
            self.assertEqual((mp / 'report.pdf').read_bytes(), b'owner-download-bytes')
            self.assertEqual(stat.S_IMODE((mp / 'report.pdf').stat().st_mode), 0o640)
            self.assertEqual((mp / '.ce-uploads/session-abc/staged.txt').read_bytes(), b'staged-upload-content')
            # Originals preserved rather than deleted.
            preserved = pathlib.Path(res['preserved_originals'])
            self.assertTrue(preserved.is_dir())
            self.assertEqual((preserved / 'report.pdf').read_bytes(), b'owner-download-bytes')
            # Idempotent second run is a clean no-op.
            again = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(again['state'], 'current')

    def test_switch_failure_rolls_back_originals_intact_and_retry_succeeds(self):
        import ce_browser_download_cap as cap
        with tempfile.TemporaryDirectory() as d:
            mp, img, state, common = self._env(pathlib.Path(d), start_rc=1)
            (mp / 'keep.bin').write_bytes(b'precious-owner-file-12345')
            (mp / 'keep.bin').chmod(0o600)

            failed = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(failed['state'], 'failed', failed)
            self.assertTrue(failed['rolled_back'])
            self.assertFalse(state['mounted'])
            self.assertFalse(img.exists(), 'unused image removed on rollback')
            self.assertFalse((img.parent / cap.PRE_MIGRATION.name).exists())
            # Originals are restored intact at their exact original path.
            self.assertEqual((mp / 'keep.bin').read_bytes(), b'precious-owner-file-12345')
            self.assertEqual(stat.S_IMODE((mp / 'keep.bin').stat().st_mode), 0o600)

            # Retry once mount unit starts cleanly -> succeeds with all data preserved.
            state['start_rc'] = 0
            retried = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(retried['state'], 'migrated', retried)
            self.assertTrue(state['mounted'])
            self.assertEqual((mp / 'keep.bin').read_bytes(), b'precious-owner-file-12345')

    def test_refusals_protect_originals_on_active_browser_oversized_space_symlink_and_interruption(self):
        import ce_browser_download_cap as cap
        # 1. Live browser or live controller defers safely without touching files.
        for active in (('active', 'inactive'), ('inactive', 'active')):
            with self.subTest(active=active), tempfile.TemporaryDirectory() as d:
                mp, img, state, common = self._env(pathlib.Path(d), active_units=active)
                (mp / 'a.txt').write_bytes(b'hello')
                res = cap.ensure_migrated(activate=True, **common)
                self.assertEqual(res['state'], 'deferred')
                self.assertEqual(res['reason'], 'browser-active')
                self.assertEqual((mp / 'a.txt').read_bytes(), b'hello')
                self.assertFalse(img.exists())

        # 2. Oversized existing content (exceeding ext4 statvfs headroom) refuses and keeps originals.
        with tempfile.TemporaryDirectory() as d:
            mp, img, _, common = self._env(pathlib.Path(d), limit_bytes=64 * 1024, min_headroom=4096, vfs_avail=8192)
            (mp / 'big.bin').write_bytes(b'x' * 20000)
            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'refused')
            self.assertEqual(res['reason'], 'oversized')
            self.assertEqual((mp / 'big.bin').read_bytes(), b'x' * 20000)
            self.assertFalse(img.exists())

        # 3. Insufficient /home free space refuses before allocating.
        with tempfile.TemporaryDirectory() as d:
            mp, img, _, common = self._env(pathlib.Path(d), limit_bytes=64 * 1024, space_margin=10 ** 15)
            (mp / 'doc.txt').write_bytes(b'stay')
            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'refused')
            self.assertEqual(res['reason'], 'insufficient-space')
            self.assertEqual((mp / 'doc.txt').read_bytes(), b'stay')
            self.assertFalse(img.exists())

        # 4. Symlink inside downloads refuses without touching originals.
        with tempfile.TemporaryDirectory() as d:
            mp, img, _, common = self._env(pathlib.Path(d))
            (mp / 'doc.txt').write_bytes(b'stay')
            (mp / 'escape').symlink_to('/etc/passwd')
            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'refused')
            self.assertEqual(res['reason'], 'unsafe-content')
            self.assertEqual((mp / 'doc.txt').read_bytes(), b'stay')
            self.assertFalse(img.exists())

        # 5. Interrupted prior switch refuses without overwriting or deleting originals.
        with tempfile.TemporaryDirectory() as d:
            mp, img, _, common = self._env(pathlib.Path(d))
            img.parent.mkdir(mode=0o700, exist_ok=True)
            pre = img.parent / cap.PRE_MIGRATION.name
            pre.mkdir(mode=0o700)
            (pre / 'orig.txt').write_bytes(b'keep-me')
            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'refused')
            self.assertEqual(res['reason'], 'interrupted-migration')
            self.assertEqual((pre / 'orig.txt').read_bytes(), b'keep-me')

        # 6. Non-empty mountpoint while backing image already exists refuses (never overlays!).
        with tempfile.TemporaryDirectory() as d:
            mp, img, state, common = self._env(pathlib.Path(d))
            img.parent.mkdir(mode=0o700, exist_ok=True)
            cap.preallocate_image(img, limit_bytes=common['limit_bytes'], require_allocated=False)
            (mp / 'would-be-hidden.txt').write_bytes(b'do-not-overlay')
            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'refused')
            self.assertEqual(res['reason'], 'nonempty-mountpoint-with-existing-image')
            self.assertIn('docs/run/MAINTAIN.md#download-staging-recovery', res['detail'])
            self.assertFalse(state['mounted'])
            self.assertEqual((mp / 'would-be-hidden.txt').read_bytes(), b'do-not-overlay')

    def test_default_mkfs_argv_uses_nodiscard_and_post_format_sparse_refuses(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()

        # 1. Real default_mkfs, default_mount_stage and default_fsck enforce eager init + explicit nodiscard.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            stage_img = img.parent / cap.STAGE_IMAGE.name
            stage_mnt = img.parent / cap.STAGE_MOUNT.name
            base_run = common['run_cmd']

            def run_with_defaults(argv, timeout=120):
                if argv and argv[0] == cap.MKFS_EXT4:
                    state['calls'].append(list(argv))
                    common['mkfs_fn'](pathlib.Path(argv[-1]))
                    return 0, ''
                if argv and argv[0] == cap.MOUNT_BIN:
                    state['calls'].append(list(argv))
                    common['mount_stage_fn'](pathlib.Path(argv[-2]), pathlib.Path(argv[-1]))
                    return 0, ''
                if argv and argv[0] == cap.E2FSCK_BIN:
                    state['calls'].append(list(argv))
                    common['fsck_fn'](pathlib.Path(argv[-1]))
                    return 0, ''
                return base_run(argv, timeout=timeout)

            kw = dict(common, mkfs_fn=None, mount_stage_fn=None, fsck_fn=None, run_cmd=run_with_defaults)
            res = cap.ensure_migrated(activate=False, **kw)
            self.assertEqual(res['state'], 'prepared', res)
            expected_mkfs = [
                cap.MKFS_EXT4, '-F', '-q', '-m', '0', '-L', cap.FSLABEL,
                '-E', f'nodiscard,lazy_itable_init=0,lazy_journal_init=0,root_owner={uid}:{gid}',
                str(stage_img),
            ]
            expected_mount = [
                cap.MOUNT_BIN, '-t', cap.REQUIRED_FSTYPE, '-o', 'loop,rw,nodev,nosuid,noexec,nodiscard',
                str(stage_img), str(stage_mnt),
            ]
            expected_fsck = [cap.E2FSCK_BIN, '-fn', '-E', 'nodiscard', str(stage_img)]
            self.assertIn(expected_mkfs, state['calls'])
            self.assertIn(expected_mount, state['calls'])
            self.assertIn(expected_fsck, state['calls'])

        # 2. If mkfs punches holes and allocate-only posix_fallocate cannot restore them, refuses before mounting.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            (mp / 'keep.txt').write_bytes(b'must-stay')
            stage_img = img.parent / cap.STAGE_IMAGE.name

            def real_alloc(path: pathlib.Path, size: int):
                cap.preallocate_image(path, limit_bytes=size, require_allocated=True)

            def hole_punching_mkfs(path: pathlib.Path):
                os.truncate(path, 0)
                os.truncate(path, common['limit_bytes'])

            kw = dict(
                common,
                require_allocated=True,
                preallocate_fn=real_alloc,
                mkfs_fn=hole_punching_mkfs,
                fallocate_fn=lambda _fd, _off, _len: None,  # fails to restore blocks -> stays sparse
                mount_stage_fn=lambda *a: self.fail('must refuse sparse image before mounting stage'),
            )
            res = cap.ensure_migrated(activate=True, **kw)
            self.assertEqual(res['state'], 'failed', res)
            self.assertIn('sparse', res['detail'])
            self.assertIn('after mkfs.ext4', res['detail'])
            self.assertFalse(stage_img.exists())
            self.assertFalse(img.exists())
            self.assertEqual((mp / 'keep.txt').read_bytes(), b'must-stay')

        # 3. Post-e2fsck sparse/size refusal remains active when allocation cannot be restored.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            (mp / 'keep.txt').write_bytes(b'must-stay')

            def real_alloc(path: pathlib.Path, size: int):
                cap.preallocate_image(path, limit_bytes=size, require_allocated=True)

            def hole_punching_fsck(path: pathlib.Path):
                os.truncate(path, 0)
                os.truncate(path, common['limit_bytes'])

            kw = dict(
                common, require_allocated=True, preallocate_fn=real_alloc,
                fsck_fn=hole_punching_fsck,
                fallocate_fn=lambda _fd, _off, _len: None,
            )
            res = cap.ensure_migrated(activate=True, **kw)
            self.assertEqual(res['state'], 'failed', res)
            self.assertIn('sparse', res['detail'])
            self.assertIn('after e2fsck', res['detail'])
            self.assertFalse(img.exists())
            self.assertEqual((mp / 'keep.txt').read_bytes(), b'must-stay')

    def test_absent_downloads_fresh_plan_is_read_only_and_rejects_unsafe_parents(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()

        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            downloads = mp.parent
            mp.rmdir()
            downloads.rmdir()
            self.assertFalse(downloads.exists())

            plan_kw = {k: common[k] for k in (
                'mountpoint', 'image_path', 'state_path', 'dropin_paths', 'home_mount', 'proc', 'run_cmd', 'trusted_uid',
                'owner_uid', 'owner_gid', 'limit_bytes', 'space_margin', 'min_headroom',
                'boundary', 'statvfs_fn',
            )}
            plan = cap.plan_migration(**plan_kw)
            self.assertEqual(plan['state'], 'fresh', plan)
            self.assertFalse(downloads.exists(), 'read-only plan must never create ~/Downloads')
            self.assertFalse(img.parent.exists(), 'read-only plan must never create backing dir')

            # Apply on the same absent-Downloads layout creates Downloads and ce-browser safely.
            res = cap.ensure_migrated(activate=False, **common)
            self.assertEqual(res['state'], 'prepared', res)
            self.assertTrue(downloads.is_dir() and not downloads.is_symlink())
            self.assertTrue(mp.is_dir() and not mp.is_symlink())
            self.assertEqual(stat.S_IMODE(mp.lstat().st_mode), 0o700)
            self.assertTrue(img.is_file())

        # Unsafe/missing parents and symlinks must still refuse.
        def _plan_with(setup_fn, **overrides):
            with tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                mp, img, _, common = self._env(root)
                mp.rmdir()
                mp.parent.rmdir()
                setup_fn(root, mp)
                plan_kw = {k: common[k] for k in (
                    'mountpoint', 'image_path', 'state_path', 'dropin_paths', 'home_mount', 'proc', 'run_cmd', 'trusted_uid',
                    'owner_uid', 'owner_gid', 'limit_bytes', 'space_margin', 'min_headroom',
                    'boundary', 'statvfs_fn',
                )}
                plan_kw.update(overrides)
                return cap.plan_migration(**plan_kw)

        # Missing owner home (/home/j3w1) refuses as missing.
        self.assertEqual(_plan_with(lambda _r, mp: mp.parents[1].rmdir())['reason'], 'missing')
        # Symlink owner home refuses as unsafe-path.
        def _symlink_home(root, mp):
            other = root / 'elsewhere'
            other.mkdir()
            mp.parents[1].rmdir()
            mp.parents[1].symlink_to(other)
        self.assertEqual(_plan_with(_symlink_home)['reason'], 'unsafe-path')
        # Group-writable owner home refuses as unsafe-path.
        self.assertEqual(_plan_with(lambda _r, mp: mp.parents[1].chmod(0o775))['reason'], 'unsafe-path')
        # Wrong owner on owner home or group-writable /home refuses as unsafe-path; untrusted root refuses as unsafe-state.
        self.assertEqual(_plan_with(lambda _r, _mp: None, owner_uid=uid + 999)['reason'], 'unsafe-path')
        self.assertEqual(_plan_with(lambda _r, mp: mp.parents[2].chmod(0o775))['reason'], 'unsafe-path')
        self.assertEqual(_plan_with(lambda _r, _mp: None, trusted_uid=uid + 999)['reason'], 'unsafe-state')
        # Symlink / regular file / group-writable ~/Downloads refuses as unsafe-path.
        def _symlink_dl(root, mp):
            other = root / 'dl-target'
            other.mkdir()
            mp.parent.symlink_to(other)
        self.assertEqual(_plan_with(_symlink_dl)['reason'], 'unsafe-path')
        self.assertEqual(_plan_with(lambda _r, mp: mp.parent.write_text('not-a-dir'))['reason'], 'unsafe-path')
        def _writable_dl(_r, mp):
            mp.parent.mkdir(mode=0o775)
            mp.parent.chmod(0o775)
        self.assertEqual(_plan_with(_writable_dl)['reason'], 'unsafe-path')

    def test_late_write_before_rename_is_caught_after_rename_and_rolled_back_intact(self):
        import ce_browser_download_cap as cap
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            (mp / 'orig.txt').write_bytes(b'original-bytes')
            base_fsck = common['fsck_fn']

            def fsck_with_late_write(path: pathlib.Path):
                base_fsck(path)
                # Simulates a j3w1 process writing after verify_source_unchanged and before os.rename(mp, pre_mig).
                (mp / 'late.txt').write_bytes(b'late-write-must-not-be-hidden')

            kw = dict(common, fsck_fn=fsck_with_late_write)
            res = cap.ensure_migrated(activate=True, **kw)
            self.assertEqual(res['state'], 'refused', res)
            self.assertEqual(res['reason'], 'source-changed')
            self.assertTrue(res['rolled_back'])
            self.assertFalse(res['mutated'])
            self.assertFalse(state['mounted'])
            self.assertFalse(any(isinstance(c, list) and c[:2] == ['systemctl', 'start'] for c in state['calls']))
            self.assertFalse(img.exists())
            self.assertFalse((img.parent / cap.PRE_MIGRATION.name).exists())
            self.assertEqual((mp / 'orig.txt').read_bytes(), b'original-bytes')
            self.assertEqual((mp / 'late.txt').read_bytes(), b'late-write-must-not-be-hidden')

    def test_interrupted_stage_link_recovers_safely_while_unrelated_hardlinks_refuse(self):
        import ce_browser_download_cap as cap
        # 1. Crash between os.link(stage_img, img) and os.unlink(stage_img): nlink=2 on same unmounted inode.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            (mp / 'keep.txt').write_bytes(b'owner-data')
            img.parent.mkdir(mode=0o700, exist_ok=True)
            stage_img = img.parent / cap.STAGE_IMAGE.name
            cap.preallocate_image(stage_img, limit_bytes=common['limit_bytes'], require_allocated=False)
            os.link(stage_img, img)

            plan_kw = {k: common[k] for k in (
                'mountpoint', 'image_path', 'state_path', 'dropin_paths', 'home_mount', 'proc', 'run_cmd', 'trusted_uid',
                'owner_uid', 'owner_gid', 'limit_bytes', 'space_margin', 'min_headroom',
                'boundary', 'statvfs_fn',
            )}
            plan = cap.plan_migration(**plan_kw)
            self.assertEqual(plan['state'], 'migrate', plan)
            self.assertTrue(img.exists() and stage_img.exists(), 'plan must stay read-only')

            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'migrated', res)
            self.assertTrue(state['mounted'])
            self.assertEqual((mp / 'keep.txt').read_bytes(), b'owner-data')

        # 2. Unrelated hardlink (not stage_img) or extra 3rd link stays refused as unsafe-backing.
        for with_stage in (False, True):
            with self.subTest(with_stage=with_stage), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                mp, img, state, common = self._env(root)
                (mp / 'keep.txt').write_bytes(b'owner-data')
                img.parent.mkdir(mode=0o700, exist_ok=True)
                cap.preallocate_image(img, limit_bytes=common['limit_bytes'], require_allocated=False)
                stray = img.parent / 'stray-link'
                os.link(img, stray)
                if with_stage:
                    os.link(img, img.parent / cap.STAGE_IMAGE.name)
                res = cap.ensure_migrated(activate=True, **common)
                self.assertEqual(res['state'], 'refused', res)
                self.assertEqual(res['reason'], 'unsafe-backing')
                self.assertTrue(img.exists() and stray.exists())
                self.assertEqual((mp / 'keep.txt').read_bytes(), b'owner-data')

    def test_committed_activation_state_missing_mount_and_corrupt_states_fail_closed(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root)
            sp = state['state_path']
            dps = state['dropin_paths']

            # 1. Genuinely unmigrated: startup/in-unit checks allow existing staging, but status_summary ok is False.
            up_start = cap.check_startup_mount(
                mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                proc=common['proc'], trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                limit_bytes=common['limit_bytes'], boundary=root,
            )
            self.assertTrue(up_start['ok'])
            self.assertFalse(up_start['enforced'])
            self.assertEqual(up_start['state'], 'unmigrated')
            up_status = cap.status_summary(
                mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                proc=common['proc'], trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                limit_bytes=common['limit_bytes'], boundary=root, privileged=True,
            )
            self.assertFalse(up_status['ok'])
            self.assertFalse(up_status['activated'])
            self.assertEqual(up_status['state'], 'unmigrated')

            # 2. Commit via migration, then unmount AND delete image -> MUST NOT infer unmigrated; fails closed!
            (mp / 'doc.txt').write_bytes(b'data')
            res = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(res['state'], 'migrated', res)
            self.assertTrue(sp.is_file())
            for dp in dps:
                self.assertTrue(dp.is_file())
                self.assertEqual(dp.read_text(), cap.dropin_text(mountpoint=mp))

            # Simulate unmount + deleted backing image after activation commit.
            (common['proc'] / 'self/mountinfo').write_text('')
            img.unlink()
            for fn in (cap.check_startup_mount, cap.check_in_unit_mount):
                chk = fn(
                    mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                    proc=common['proc'], trusted_uid=uid,
                    limit_bytes=common['limit_bytes'], boundary=root,
                    **({'owner_uid': uid, 'owner_gid': gid} if fn is cap.check_startup_mount else {}),
                )
                self.assertFalse(chk['ok'], f'{fn.__name__} must fail closed after activation: {chk}')
                self.assertTrue(chk['activated'])
                self.assertEqual(chk['state'], 'missing')

            # 3. Corrupt / unsafe activation states all fail closed.
            valid_record = json.loads(sp.read_text())
            # 3a. Corrupt JSON.
            sp.write_text('{broken')
            self.assertEqual(
                cap.check_startup_mount(
                    mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                    proc=common['proc'], trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                    limit_bytes=common['limit_bytes'], boundary=root,
                )['state'],
                'unsafe-state',
            )
            # 3b. Wrong schema / unexpected key.
            bad_record = dict(valid_record, extra='nope')
            sp.write_text(json.dumps(bad_record))
            self.assertEqual(
                cap.read_activation_state(
                    state_path=sp, dropin_paths=dps, mountpoint=mp, image_path=img,
                    limit_bytes=common['limit_bytes'], trusted_uid=uid, boundary=root,
                )['state'],
                'unsafe-state',
            )
            # 3c. Group-writable state file.
            sp.write_text(json.dumps(valid_record))
            sp.chmod(0o664)
            self.assertEqual(
                cap.read_activation_state(
                    state_path=sp, dropin_paths=dps, mountpoint=mp, image_path=img,
                    limit_bytes=common['limit_bytes'], trusted_uid=uid, boundary=root,
                )['state'],
                'unsafe-state',
            )
            sp.chmod(0o644)
            # 3d. Symlinked state file.
            sp_target = root / 'elsewhere-state.json'
            sp_target.write_text(json.dumps(valid_record))
            sp.unlink()
            sp.symlink_to(sp_target)
            self.assertEqual(
                cap.read_activation_state(
                    state_path=sp, dropin_paths=dps, mountpoint=mp, image_path=img,
                    limit_bytes=common['limit_bytes'], trusted_uid=uid, boundary=root,
                )['state'],
                'unsafe-state',
            )
            # 3e. Drop-in present without state file.
            sp.unlink()
            self.assertEqual(
                cap.read_activation_state(
                    state_path=sp, dropin_paths=dps, mountpoint=mp, image_path=img,
                    limit_bytes=common['limit_bytes'], trusted_uid=uid, boundary=root,
                )['state'],
                'unsafe-state',
            )
            # 3f. State file present with missing drop-in fails closed on startup.
            sp.write_text(json.dumps(valid_record))
            sp.chmod(0o644)
            dps[0].unlink()
            act = cap.read_activation_state(
                state_path=sp, dropin_paths=dps, mountpoint=mp, image_path=img,
                limit_bytes=common['limit_bytes'], trusted_uid=uid, boundary=root,
            )
            self.assertEqual(act['state'], 'unsafe-state')
            self.assertTrue(act['dropins_incomplete'])
            # 3g. Interrupted migration (pre-migration-in-progress) fails closed even without state file.
            sp.unlink()
            for dp in dps:
                if dp.exists():
                    dp.unlink()
            pre = img.parent / cap.PRE_MIGRATION.name
            pre.mkdir(mode=0o700, exist_ok=True)
            chk_pre = cap.check_startup_mount(
                mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                proc=common['proc'], trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                limit_bytes=common['limit_bytes'], boundary=root,
            )
            self.assertFalse(chk_pre['ok'])
            self.assertEqual(chk_pre['state'], 'interrupted-migration')

    def test_commit_failure_rolls_back_state_and_dropins_and_partial_commit_retry_completes(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()
        # 1. daemon-reload failure during commit rolls back mount, originals, drop-ins, and state cleanly.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root, reload_rc=1)
            sp = state['state_path']
            dps = state['dropin_paths']
            (mp / 'keep.txt').write_bytes(b'must-survive')

            failed = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(failed['state'], 'failed', failed)
            self.assertTrue(failed['rolled_back'])
            self.assertFalse(sp.exists(), 'failed commit must not leave activation state')
            for dp in dps:
                self.assertFalse(dp.exists(), 'failed commit must clean up uncommitted drop-in')
            self.assertIn(['systemctl', 'disable', cap.MOUNT_UNIT], state['calls'])
            self.assertEqual((mp / 'keep.txt').read_bytes(), b'must-survive')
            # Host stays genuinely unmigrated so ordinary restart still works!
            self.assertEqual(
                cap.read_activation_state(
                    state_path=sp, dropin_paths=dps, mountpoint=mp, image_path=img,
                    limit_bytes=common['limit_bytes'], trusted_uid=uid, boundary=root,
                )['state'],
                'unmigrated',
            )

            # Retry once daemon-reload succeeds -> completes migration and commits state + drop-ins!
            state['reload_rc'] = 0
            retried = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(retried['state'], 'migrated', retried)
            self.assertTrue(sp.is_file())
            for dp in dps:
                self.assertEqual(dp.read_text(), cap.dropin_text(mountpoint=mp))

            # 2. Simulate partial drop-in loss while mount is live -> plan shows complete-activation;
            # refuses while browser active, completes on quiet retry, then becomes current.
            dps[1].unlink()
            plan_kw = {k: common[k] for k in (
                'mountpoint', 'image_path', 'state_path', 'dropin_paths', 'home_mount', 'proc', 'run_cmd', 'trusted_uid',
                'owner_uid', 'owner_gid', 'limit_bytes', 'space_margin', 'min_headroom',
                'boundary', 'verify_fn', 'statvfs_fn',
            )}
            state['active_units'] = ['active', 'inactive']
            deferred = cap.plan_migration(**plan_kw)
            self.assertEqual(deferred['state'], 'deferred')
            self.assertEqual(deferred['reason'], 'browser-active')

            state['active_units'] = ['inactive', 'inactive']
            planned = cap.plan_migration(**plan_kw)
            self.assertEqual(planned['state'], 'complete-activation', planned)
            completed = cap.ensure_migrated(activate=True, **common)
            self.assertEqual(completed['state'], 'activated', completed)
            self.assertTrue(dps[1].is_file())
            self.assertEqual(cap.ensure_migrated(activate=True, **common)['state'], 'current')

    def test_pre_migration_active_process_never_counts_as_capped_readiness(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, proc, sys_dev, fake_lstat, fake_vfs = DownloadCapMountProofTests()._fixture(root)
            sp = root / 'etc/ce-dev/browser-download-cap.json'
            dps = (
                root / 'etc/systemd/system/ce-browser.service.d/ce-download-cap.conf',
                root / 'etc/systemd/system/ce-browser-controller.service.d/ce-download-cap.conf',
            )
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps({
                'schema': 1, 'kind': 'ce-browser-download-cap', 'state': 'active',
                'limit_bytes': cap.LIMIT_BYTES, 'mountpoint': str(mp), 'image_path': str(img),
                'mount_unit': cap.MOUNT_UNIT, 'activated_at_unix': 2000.0,
            }) + '\n')
            sp.chmod(0o644)
            for dp in dps:
                dp.parent.mkdir(parents=True, exist_ok=True)
                dp.write_text(cap.dropin_text(mountpoint=mp))
                dp.chmod(0o644)

            for privileged in (True, False):
                with self.subTest(privileged=privileged), patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                    # Pre-migration browser or controller process -> ok is False!
                    for units in (
                        {'ce-browser.service': {'active': 'active', 'started_at_unix': 1500.0},
                         'ce-browser-controller.service': {'active': 'inactive', 'started_at_unix': None}},
                        {'ce-browser.service': {'active': 'active', 'started_at_unix': 2500.0},
                         'ce-browser-controller.service': {'active': 'active', 'started_at_unix': 1999.0}},
                        {'ce-browser.service': {'active': 'active', 'started_at_unix': None},
                         'ce-browser-controller.service': {'active': 'inactive', 'started_at_unix': None}},
                    ):
                        res = cap.status_summary(
                            mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                            proc=proc, sys_dev_block=sys_dev, trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                            boundary=root, statvfs_fn=fake_vfs, units=units, privileged=privileged,
                        )
                        self.assertFalse(res['ok'], f'pre-migration unit must not count as ready: {res}')
                        self.assertEqual(res['state'], 'pre-migration-process')

                    # Post-migration active main browser + current/inactive controller -> ok is True!
                    post_units = {
                        'ce-browser.service': {'active': 'active', 'started_at_unix': 2005.0},
                        'ce-browser-controller.service': {'active': 'active', 'started_at_unix': 2006.0},
                    }
                    ok_res = cap.status_summary(
                        mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                        proc=proc, sys_dev_block=sys_dev, trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                        boundary=root, statvfs_fn=fake_vfs, units=post_units, privileged=privileged,
                    )
                    self.assertTrue(ok_res['ok'], ok_res)
                    self.assertEqual(ok_res['state'], 'ok' if privileged else 'not-inspectable')

    def test_scoped_loop_discard_guard_enforces_identity_and_preserves_unrelated_devices(self):
        import ce_browser_download_cap as cap
        uid, gid = os.getuid(), os.getgid()

        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, proc, sys_dev, fake_lstat, _ = DownloadCapMountProofTests()._fixture(root)
            # Proven loop 7:7 starts with nonzero discard_max_bytes.
            q7 = sys_dev / '7:7/queue'
            q7.mkdir(parents=True, exist_ok=True)
            (q7 / 'discard_max_bytes').write_text('4294966784\n')
            # Unrelated loop 7:8 and non-loop disk 8:1 must remain completely untouched.
            for dev_id, backing in (('7:8', '/var/lib/other-container.img'), ('8:1', None)):
                qd = sys_dev / dev_id / 'queue'
                qd.mkdir(parents=True, exist_ok=True)
                (qd / 'discard_max_bytes').write_text('4294966784\n')
                if backing:
                    (sys_dev / dev_id / 'loop').mkdir(parents=True, exist_ok=True)
                    (sys_dev / dev_id / 'loop/backing_file').write_text(backing + '\n')
                    (sys_dev / dev_id / 'loop/offset').write_text('0\n')
                    (sys_dev / dev_id / 'loop/sizelimit').write_text('0\n')
                    (sys_dev / dev_id / 'size').write_text(str(cap.LIMIT_BYTES // 512) + '\n')

            with patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                res = cap.disable_mounted_loop_discard(
                    mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                    trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root,
                )
            self.assertEqual(res['state'], 'ok', res)
            self.assertTrue(res['changed'])
            self.assertEqual(res['discard_max_bytes'], 0)
            self.assertEqual((q7 / 'discard_max_bytes').read_text().strip(), '0')
            self.assertEqual((sys_dev / '7:8/queue/discard_max_bytes').read_text().strip(), '4294966784')
            self.assertEqual((sys_dev / '8:1/queue/discard_max_bytes').read_text().strip(), '4294966784')

            # Idempotent second call makes no write.
            with patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                again = cap.disable_mounted_loop_discard(
                    mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                    trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root,
                )
            self.assertEqual(again['state'], 'ok')
            self.assertFalse(again['changed'])

        # Identity mismatches (wrong backing_file, nonzero offset, wrong size, symlinked sysfs attr, non-loop) refuse untouched.
        for label, mutate in (
            ('wrong-backing', lambda sd: (sd / '7:7/loop/backing_file').write_text('/tmp/other.img\n')),
            ('nonzero-offset', lambda sd: (sd / '7:7/loop/offset').write_text('4096\n')),
            ('wrong-size', lambda sd: (sd / '7:7/size').write_text('1024\n')),
            ('symlink-attr', lambda sd: (
                (sd / '7:7/queue/discard_max_bytes').unlink(),
                (sd / '7:7/queue/discard_max_bytes').symlink_to(sd / '7:8/queue/discard_max_bytes'),
            )),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                mp, img, proc, sys_dev, fake_lstat, _ = DownloadCapMountProofTests()._fixture(root)
                (sys_dev / '7:7/queue').mkdir(parents=True, exist_ok=True)
                (sys_dev / '7:7/queue/discard_max_bytes').write_text('4294966784\n')
                (sys_dev / '7:8/queue').mkdir(parents=True, exist_ok=True)
                (sys_dev / '7:8/queue/discard_max_bytes').write_text('4294966784\n')
                mutate(sys_dev)
                with patch.object(cap.os, 'lstat', side_effect=fake_lstat):
                    res = cap.disable_mounted_loop_discard(
                        mountpoint=mp, image_path=img, proc=proc, sys_dev_block=sys_dev,
                        trusted_uid=uid, owner_uid=uid, owner_gid=gid, boundary=root,
                    )
                self.assertNotEqual(res['state'], 'ok', f'{label} unexpectedly succeeded: {res}')
                self.assertFalse(res['changed'])
                self.assertEqual((sys_dev / '7:8/queue/discard_max_bytes').read_text().strip(), '4294966784')
                if not (sys_dev / '7:7/queue/discard_max_bytes').is_symlink():
                    self.assertEqual((sys_dev / '7:7/queue/discard_max_bytes').read_text().strip(), '4294966784')

        # Direct non-loop major:minor refused without touching sysfs.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            sys_dev = root / 'sys/dev/block'
            (sys_dev / '8:1/queue').mkdir(parents=True)
            (sys_dev / '8:1/queue/discard_max_bytes').write_text('4294966784\n')
            res = cap._disable_loop_queue_discard(
                '8:1', root / 'downloads.img', sys_dev_block=sys_dev, boundary=root,
            )
            self.assertEqual(res['state'], 'wrong-mount')
            self.assertEqual((sys_dev / '8:1/queue/discard_max_bytes').read_text().strip(), '4294966784')

    def test_ensure_full_allocation_repairs_holes_allocate_only_without_altering_bytes(self):
        import hashlib
        import ce_browser_download_cap as cap
        uid = os.getuid()
        size = 256 * 1024
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            img_dir = root / 'home/.ce-browser-downloads'
            root.chmod(0o755)
            (root / 'home').mkdir(mode=0o755)
            img_dir.mkdir(mode=0o700)
            img = img_dir / 'downloads.img'

            # Create a real sparse regular file with non-zero "ext4" payload blocks at start and end + hole in the middle.
            fd = os.open(img, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.pwrite(fd, b'EXT4-SUPERBLOCK-HEADER' * 64, 0)
                os.pwrite(fd, b'USER-DATA-TAIL-BLOCK!!' * 64, size - 4096)
                os.ftruncate(fd, size)
                os.fsync(fd)
            finally:
                os.close(fd)
            before_st = os.lstat(img)
            self.assertEqual(before_st.st_size, size)
            self.assertLess(before_st.st_blocks * 512, size, 'fixture must start genuinely sparse')
            sha_before = hashlib.sha256(img.read_bytes()).hexdigest()

            res = cap.ensure_full_allocation(
                img, trusted_uid=uid, limit_bytes=size, boundary=root,
                require_allocated=True, phase='scratch check',
            )
            self.assertTrue(res['ok'])
            self.assertTrue(res['repaired'])
            after_st = os.lstat(img)
            self.assertEqual(after_st.st_size, size)
            self.assertGreaterEqual(after_st.st_blocks * 512, size)
            self.assertEqual(
                hashlib.sha256(img.read_bytes()).hexdigest(), sha_before,
                'allocate-only posix_fallocate must never zero or alter existing allocated blocks',
            )

            # Second call is a verified no-op.
            noop = cap.ensure_full_allocation(
                img, trusted_uid=uid, limit_bytes=size, boundary=root,
                require_allocated=True, phase='scratch recheck',
            )
            self.assertFalse(noop['repaired'])

            # Untrusted files (symlink, hardlink, wrong size, group-readable) fail closed without calling fallocate.
            fail_called = []
            def forbid_fallocate(*_a):
                fail_called.append(1)

            # Wrong mode
            img.chmod(0o640)
            with self.assertRaises(cap.CapError) as ctx:
                cap.ensure_full_allocation(
                    img, trusted_uid=uid, limit_bytes=size, boundary=root, fallocate_fn=forbid_fallocate,
                )
            self.assertEqual(ctx.exception.state, 'unsafe-backing')
            img.chmod(0o600)

            # Hardlink
            extra = img_dir / 'hardlink'
            os.link(img, extra)
            with self.assertRaises(cap.CapError) as ctx:
                cap.ensure_full_allocation(
                    img, trusted_uid=uid, limit_bytes=size, boundary=root, fallocate_fn=forbid_fallocate,
                )
            self.assertEqual(ctx.exception.state, 'unsafe-backing')
            extra.unlink()

            # Wrong size
            with self.assertRaises(cap.CapError) as ctx:
                cap.ensure_full_allocation(
                    img, trusted_uid=uid, limit_bytes=size + 4096, boundary=root, fallocate_fn=forbid_fallocate,
                )
            self.assertEqual(ctx.exception.state, 'failed')

            # Symlink
            sym = img_dir / 'symlink.img'
            sym.symlink_to(img)
            with self.assertRaises(cap.CapError) as ctx:
                cap.ensure_full_allocation(
                    sym, trusted_uid=uid, limit_bytes=size, boundary=root, fallocate_fn=forbid_fallocate,
                )
            self.assertEqual(ctx.exception.state, 'unsafe-backing')
            self.assertEqual(fail_called, [])

    def test_post_proof_sparsification_repairs_or_rolls_back_on_final_mount_and_pre_commit(self):
        import hashlib
        import ce_browser_download_cap as cap

        def punch_keep_payload(path: pathlib.Path, size: int) -> str:
            """Simulate mkfs/loop WRITE_ZEROES punching holes while preserving existing blocks."""
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                head = b'EXT4-HEAD-' * 64
                tail = b'EXT4-TAIL-' * 64
                os.ftruncate(fd, 0)
                os.pwrite(fd, head, 0)
                os.pwrite(fd, tail, size - 4096)
                os.ftruncate(fd, size)
                os.fsync(fd)
            finally:
                os.close(fd)
            return hashlib.sha256(path.read_bytes()).hexdigest()

        # 1. Sparsification after mkfs, after staging unmount, and after final mount (loop WRITE_ZEROES)
        #    all repair cleanly via allocate-only posix_fallocate without altering bytes, and migration succeeds.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            mp, img, state, common = self._env(root, limit_bytes=256 * 1024)
            (mp / 'keep.bin').write_bytes(b'precious-owner-bytes')
            base_mkfs = common['mkfs_fn']
            base_umount = common['umount_stage_fn']
            base_run = common['run_cmd']
            expected_shas: dict[str, str] = {}

            def real_alloc(path: pathlib.Path, size: int):
                cap.preallocate_image(path, limit_bytes=size, require_allocated=True)

            def mkfs_with_punch(path: pathlib.Path):
                base_mkfs(path)
                expected_shas['mkfs'] = punch_keep_payload(path, common['limit_bytes'])

            def umount_with_punch(target_mnt: pathlib.Path):
                base_umount(target_mnt)
                expected_shas['umount'] = punch_keep_payload(
                    img.parent / cap.STAGE_IMAGE.name, common['limit_bytes'],
                )

            def run_with_final_mount_punch(argv, timeout=120):
                rc, out = base_run(argv, timeout=timeout)
                if rc == 0 and argv[:2] == ['systemctl', 'start'] and argv[-1] == cap.MOUNT_UNIT:
                    expected_shas['mount'] = punch_keep_payload(img, common['limit_bytes'])
                return rc, out

            kw = dict(
                common,
                require_allocated=True,
                preallocate_fn=real_alloc,
                mkfs_fn=mkfs_with_punch,
                umount_stage_fn=umount_with_punch,
                run_cmd=run_with_final_mount_punch,
            )
            res = cap.ensure_migrated(activate=True, **kw)
            self.assertEqual(res['state'], 'migrated', res)
            st = os.lstat(img)
            self.assertEqual(st.st_size, common['limit_bytes'])
            self.assertGreaterEqual(st.st_blocks * 512, common['limit_bytes'])
            self.assertEqual(hashlib.sha256(img.read_bytes()).hexdigest(), expected_shas['mount'])
            self.assertEqual((mp / 'keep.bin').read_bytes(), b'precious-owner-bytes')

        # 2. If post-proof sparsification happens right after final mount (or right before commit) and
        #    allocate-only posix_fallocate fails (ENOSPC), migration stops mount, rolls back originals intact,
        #    unlinks promoted image, and commits NO state or drop-ins!
        for fail_at in ('after-final-mount', 'before-commit'):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                mp, img, state, common = self._env(root, limit_bytes=256 * 1024)
                (mp / 'keep.bin').write_bytes(b'must-rollback-intact')
                base_run = common['run_cmd']
                base_verify = common['verify_fn']
                verify_calls = {'n': 0}

                def real_alloc(path: pathlib.Path, size: int):
                    cap.preallocate_image(path, limit_bytes=size, require_allocated=True)

                def run_cmd(argv, timeout=120):
                    rc, out = base_run(argv, timeout=timeout)
                    if (fail_at == 'after-final-mount' and rc == 0
                            and argv[:2] == ['systemctl', 'start'] and argv[-1] == cap.MOUNT_UNIT):
                        punch_keep_payload(img, common['limit_bytes'])
                    return rc, out

                def verify_with_late_punch():
                    res_v = base_verify()
                    verify_calls['n'] += 1
                    # Simulate background WRITE_ZEROES punching holes AFTER post-mount verify_fn passed,
                    # right before _commit_activation!
                    if fail_at == 'before-commit' and res_v['ok'] and img.exists():
                        punch_keep_payload(img, common['limit_bytes'])
                    return res_v

                def enospc_fallocate(_fd, _off, _len):
                    raise OSError(errno.ENOSPC, 'No space left on device')

                kw = dict(
                    common,
                    require_allocated=True,
                    preallocate_fn=real_alloc,
                    run_cmd=run_cmd,
                    verify_fn=verify_with_late_punch,
                    fallocate_fn=enospc_fallocate,
                )
                failed = cap.ensure_migrated(activate=True, **kw)
                self.assertEqual(failed['state'], 'failed', failed)
                self.assertTrue(failed['rolled_back'], failed)
                self.assertFalse(state['mounted'])
                self.assertFalse(img.exists())
                self.assertFalse(state['state_path'].exists())
                for dp in state['dropin_paths']:
                    self.assertFalse(dp.exists())
                self.assertEqual((mp / 'keep.bin').read_bytes(), b'must-rollback-intact')


class WindowPlacementTests(unittest.TestCase):
    def test_main_keeps_start_maximized_and_leaves_preferences_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            profile = pathlib.Path(td) / 'profile'
            pref = profile / 'Default' / 'Preferences'
            pref.parent.mkdir(parents=True)
            original = json.dumps({'browser': {'window_placement': {'maximized': True, 'right': 1600}}})
            pref.write_text(original)
            with L.instances.selected(L.instances.MAIN):
                argv = L.chromium_argv(L.DEFAULT_SETTINGS)
                self.assertIn('--start-maximized', argv)
                self.assertNotIn('--window-size=1600,1000', argv)
            self.assertEqual(pref.read_text(), original)

if __name__ == '__main__':
    unittest.main()
