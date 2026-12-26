"""Mocked bookkeeping and synthetic, unprivileged namespace mechanisms; never live CE services/data."""
import asyncio
import contextlib
import dataclasses
import errno
import fcntl
import json
import os
import re
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if sys.argv[1:2] == ['--namespace']:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import support
import ce_browser_instances as I
import ce_browser_launch as L


class ProcessViewTests(unittest.TestCase):
    def test_main_keeps_each_untrusted_unit_private_and_controller_in_host_view(self):
        for instance in (I.MAIN,):
            for role in ('', '-session', '-display', '-controller'):
                text = I.render((support.ROOT / ('kit/templates/ce-browser' + role + '.service')).read_text(), instance)
                with self.subTest(instance=instance.name, role=role):
                    self.assertEqual('PrivatePIDs=yes\n' in text, role != '-controller')
                    self.assertNotIn('JoinsNamespaceOf=', text)
                    self.assertIn('NotifyAccess=main\n', text)
                    self.assertIn('CapabilityBoundingSet=\n', text)
                    if role == '':
                        self.assertIn('profile-check' + instance.argv + '\n', text)

    def test_namespace_locks_old_host_locks_siblings_stale_and_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            proc = root / 'proc'
            proc.mkdir()
            (proc / 'self').mkdir()     # the observer's own /proc mount: a complete view, no hidepid
            (proc / 'self/mountinfo').write_text('24 1 ' + device(proc / 'self') + ' / ' + str(proc)
                                                 + ' rw shared:5 - proc proc rw\n')
            profiles = [root / 'main', root / 'sibling']
            for p in profiles:
                p.mkdir()
                (p / 'LOCK').touch()    # a database lock file a profile keeps once Chromium ran it; unlocked
                (p / 'SingletonLock').symlink_to(socket.gethostname() + '-2')
            with patch.object(L, 'PROC', proc), patch.object(L, '_pid_alive', return_value=False):
                for index, profile in enumerate(profiles):
                    process = proc / str(400 + index)
                    process.mkdir()
                    (process / 'comm').write_text('chromium\n')
                    (process / 'cgroup').write_text('0::/synthetic-unmanaged.service\n')
                    (process / 'root').symlink_to('/')
                    (process / 'status').write_text(f'Uid:\t{os.getuid()}\nState:\tS (sleeping)\nNSpid:\t{400+index}\t2\n')
                    (process / 'cmdline').write_bytes(b'chromium\0--user-data-dir=' + os.fsencode(profile) + b'\0')
                    lock = L.lock_state(profile)
                    self.assertEqual((lock['state'], lock['host_pid'], lock['namespace_pid']), ('live', 400+index, 2))
                # Sibling activity never turns the other profile live after its own process exited.
                shutil.rmtree(proc / '400')
                self.assertEqual(L.lock_state(profiles[0])['state'], 'stale')
                self.assertEqual(L.lock_state(profiles[1])['state'], 'live')
                (proc / '401/status').write_text(f'Uid:\t{os.getuid()}\nState:\tS\nNSpid:\t401\n')
                self.assertEqual(L.lock_state(profiles[1])['namespace_pid'], 401)  # old active host view
                # Same profile by an alternate spelling is still a holder, joined by inode.
                (root / 'alias').symlink_to(profiles[1])
                (proc / '401/cwd').symlink_to(root)
                (proc / '401/cmdline').write_bytes(b'chromium\0--user-data-dir\0alias\0')
                self.assertEqual(L.lock_state(profiles[1])['state'], 'live')
                # Managed kernel cgroup identity holds even when argv/comm claim another role.
                (proc / '401/cgroup').write_text('0::/ce.slice/ce-browser.slice/ce-browser.service\n')
                (proc / '401/comm').write_text('worker\n')
                (proc / '401/cmdline').write_bytes(b'claimed-label\0')
                with patch.object(L, 'PROFILE', profiles[1]):
                    self.assertEqual(L.lock_state(profiles[1])['state'], 'live')
                    (proc / '401/cgroup').write_text('0::/ce.slice/ce-browser.slice/ce-browser-session.service\n')
                    self.assertEqual(L.lock_state(profiles[1])['state'], 'stale', 'a surviving session is not a browser holder')
                (proc / '401/status').write_text('corrupt')
                self.assertEqual(L.lock_state(profiles[1])['state'], 'unknown')
                for profile in profiles:
                    (profile / 'SingletonLock').unlink()
                self.assertEqual(L.lock_state(profiles[1])['state'], 'unknown', 'no link cannot hide unknown facts')
                shutil.rmtree(proc / '401')
                self.assertEqual(L.lock_state(profiles[0])['state'], 'free')
                self.assertEqual(L.lock_state(profiles[1])['state'], 'free')

    def test_host_condition_and_preserve_never_accept_unknown_as_stale(self):
        import ce_browser_preserve as P
        with tempfile.TemporaryDirectory() as d:
            for original in (I.MAIN,):
                instance = dataclasses.replace(original, data=Path(d) / original.name)
                instance.profile.mkdir(parents=True)
                with I.selected(instance), patch.object(L, 'lock_state', return_value={'state': 'unknown'}), \
                        patch.object(P, 'unit_running', return_value=False):
                    self.assertTrue(any('unknown' in p for p in P.live_problems()))
                    # Namespace/drop phases have real cap-less regressions below. This checks
                    # only the shared lock refusal, with every profile/link check temporary.
                    with self.assertRaises(L.Refusal) as caught:
                        L._profile_lock_check()
                    self.assertEqual(caught.exception.code, L.EXIT_PROFILE_UNKNOWN)

    def test_missing_private_proc_fails_closed(self):
        with self.assertRaises(L.Refusal):
            L.require_private_process_view()

    def test_profile_swap_during_kernel_observation_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            for original in (I.MAIN,):
                instance = dataclasses.replace(original, data=Path(d) / original.name)
                instance.profile.mkdir(parents=True)
                def swap(profile):
                    profile.rename(profile.with_name('retained-original'))
                    profile.mkdir()
                    return {'state': 'stale'}
                with I.selected(instance), patch.object(L, 'profile_holder', side_effect=swap):
                    self.assertEqual(L.lock_state(instance.profile)['state'], 'unknown')

    def test_loaded_private_policy_does_not_relabel_an_old_active_host_namespace(self):
        import ce_browser as B
        with tempfile.TemporaryDirectory() as d:
            proc = Path(d)
            for pid in ('self', '12', '13'):
                (proc / pid / 'ns').mkdir(parents=True)
            (proc / 'self/ns/pid').write_text('synthetic host namespace inode')
            os.link(proc / 'self/ns/pid', proc / '12/ns/pid')
            (proc / '13/ns/pid').write_text('synthetic private namespace inode')
            with patch.object(L, 'PROC', proc):
                self.assertEqual([L.process_view(p) for p in (0, 12, 13, 99)],
                                 ['inactive', 'host', 'private', 'unknown'])
                with patch.object(B, 'capture', return_value=(0, 'PrivatePIDs=yes\nMainPID=12\nActiveState=active')):
                    facts = B.unit_facts([I.MAIN.unit()])[I.MAIN.unit()]
                self.assertEqual((facts['private_pids_loaded'], facts['process_view']), ('yes', 'host'))

    def test_spawn_keeps_only_explicit_pipe_fds_even_for_inheritable_handles(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
            r, w = os.pipe()
            root, r, w = (L._high(fd) for fd in (root, r, w))
            os.set_inheritable(root, True)
            try:
                code = 'import os; os.write(3, b"ready"); os._exit(7 if os.path.exists("/proc/self/fd/%d") else 0)' % root
                for fallback in (False, True):
                    with patch.object(os, 'POSIX_SPAWN_CLOSEFROM', create=True) if fallback else contextlib.nullcontext():
                        if fallback:
                            del os.POSIX_SPAWN_CLOSEFROM
                        pid = L.spawn([sys.executable, '-I', '-c', code], {}, fds={3: w})
                        self.assertEqual(os.read(r, 5), b'ready')
                        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
            finally:
                for fd in (root, r, w):
                    os.close(fd)

    def test_entry_closes_unapproved_low_descriptors_before_refusal_can_write_a_stage(self):
        with tempfile.TemporaryDirectory() as d:
            stage = Path(d) / 'stage'
            stage.write_bytes(b'synthetic approved bytes')
            token_r, token_w = os.pipe()
            code = ('import sys; sys.path.insert(0,' + repr(str(support.ROOT / 'kit/lib')) + '); '
                    'import ce_browser_launch as L; sys.exit(L.main(["display"]))')
            try:
                with stage.open('r+b') as output:
                    p = subprocess.run([sys.executable, '-I', '-c', code], stdout=token_r, stderr=output, timeout=5)
                self.assertEqual(p.returncode, L.EXIT_SETTINGS)
                self.assertEqual(stage.read_bytes(), b'synthetic approved bytes')
            finally:
                os.close(token_r)
                os.close(token_w)


PF_KTHREAD = 0x00200000


def device(path):
    """mountinfo's major:minor for the filesystem holding path (the synthetic table's procfs instance)."""
    number = path.stat().st_dev
    return str(os.major(number)) + ':' + str(os.minor(number))


class LockPidTests(unittest.TestCase):
    """A same-host SingletonLock PID, the process scan, and the kernel's profile-lock proof.

    Under PrivatePIDs the lock names a small namespace-local PID, so the host process at that number is
    usually unrelated: on 2026-11-12 it was the kernel thread 5. Process text (argv, titles, environ)
    only ever says live or unknown. "Not in use" is the kernel's answer from the profile side: a running
    Chromium keeps its LevelDB LOCK files fcntl-locked for its whole life.
    """

    LOCKS = ('Default/Local Storage/leveldb/LOCK', 'Default/Session Storage/LOCK', 'Default/Sync Data/LevelDB/LOCK')

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.instance = dataclasses.replace(I.MAIN, data=self.root / 'main')
        self.profile = self.instance.profile
        self.profile.mkdir(parents=True)
        self.owner = self.profile.stat().st_uid
        self.host = socket.gethostname()
        self.mount('rw')
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack

    # ---- fixtures ----

    @contextlib.contextmanager
    def real_processes(self, *pids):
        """Scan only this test's real processes; keep their kernel facts and exit races real."""
        proc = L.PROC
        iterdir = Path.iterdir

        def processes(path):
            if path == proc:
                return iter(proc / str(pid) for pid in pids)
            return iterdir(path)

        with patch.object(Path, 'iterdir', processes):
            yield

    def mount(self, options):
        """The observer's own /proc mount line, as the kernel prints it in /proc/self/mountinfo."""
        (self.proc / 'self').mkdir(exist_ok=True)
        (self.proc / 'self/mountinfo').write_text(
            '22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/root rw\n'
            '24 22 ' + device(self.proc / 'self') + ' / ' + str(self.proc)
            + ' rw,nosuid,nodev,noexec,relatime shared:5 - proc proc ' + options + '\n')

    def databases(self, *rels):
        """LevelDB LOCK files a Chromium leaves in a profile it has run; unlocked."""
        for rel in rels or self.LOCKS:
            (self.profile / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.profile / rel).touch()

    def hold(self, rel=None):
        """Lock one LOCK file as a running Chromium does: an fcntl write lock on its own open file."""
        rel = rel or self.LOCKS[0]
        self.databases(rel)
        fd = os.open(self.profile / rel, os.O_RDWR | os.O_CLOEXEC)
        self.addCleanup(os.close, fd)
        fcntl.fcntl(fd, fcntl.F_OFD_SETLK, L.FLOCK.pack(fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0))
        return fd

    def synthetic(self):
        """The observer's process table is the fixture; signal 0 answers as the kernel would for the owner."""
        real_kill = os.kill

        def kill(pid, sig):
            if sig != 0:
                return real_kill(pid, sig)
            if pid == 0:
                return None                      # POSIX: signal 0 to the caller's own process group
            if not (self.proc / str(pid)).exists():
                raise ProcessLookupError(errno.ESRCH, 'No such process')
            try:
                status = (self.proc / str(pid) / 'status').read_text()
                uids = next(line.split(':', 1)[1].split() for line in status.splitlines() if line.startswith('Uid:'))
                permitted = str(self.owner) == uids[0]
            except (OSError, StopIteration, IndexError):
                permitted = False
            if not permitted:
                raise PermissionError(errno.EPERM, 'Operation not permitted')
        self.stack.enter_context(patch.object(L, 'PROC', self.proc))
        self.stack.enter_context(patch.object(L.os, 'kill', kill))

    def process(self, pid, uids, comm, state='S (sleeping)', argv=None, exe='/usr/bin/sleep', kthread=False,
                cgroup='0::/synthetic-unrelated.scope', namespace=None, environ=None, title=False):
        process = self.proc / str(pid)
        process.mkdir()
        nspid = str(pid) + ('\t' + str(namespace) if namespace else '')
        (process / 'status').write_text('Name:\t' + comm + '\nState:\t' + state + '\nUid:\t'
                                        + '\t'.join(map(str, uids)) + '\nNSpid:\t' + nspid + '\n')
        flags = PF_KTHREAD | 0x40 if kthread else 0x00400100
        (process / 'stat').write_text(f'{pid} ({comm}) {state[0]} 2 0 0 0 -1 {flags} 0 0 0 0 0 0 0\n')
        (process / 'comm').write_text(comm + '\n')
        (process / 'cgroup').write_text(cgroup + '\n')
        # title: Chromium rewrites its process title into one space-joined, NUL-padded string.
        joined = (b' ' if title else b'\0').join(argv or [os.fsencode(comm)])
        (process / 'cmdline').write_bytes(b'' if kthread else joined + b'\0')
        if environ is not None:
            (process / 'environ').write_bytes(environ if isinstance(environ, bytes) else b''.join(
                os.fsencode(k) + b'=' + os.fsencode(v) + b'\0' for k, v in environ.items()))
        (process / 'cwd').symlink_to(self.root)
        (process / 'root').symlink_to('/')
        if exe and not kthread:
            (process / 'exe').symlink_to(exe)
        return process

    def kernel_thread(self, pid=5, comm='kworker/R-sync_wq'):
        return self.process(pid, (0, 0, 0, 0), comm, state='I (idle)', kthread=True)

    def holder(self, pid=4100, uids=None, comm='chromium', namespace=5, cgroup='0::/synthetic-unrelated.scope'):
        """A Chromium naming this exact profile in NUL-separated argv, whatever its uid or comm."""
        return self.process(pid, (self.owner,) * 4 if uids is None else uids, comm, namespace=namespace,
                            argv=[b'/usr/lib/chromium/chromium', b'--user-data-dir=' + os.fsencode(self.profile)],
                            exe='/usr/lib/chromium/chromium', cgroup=cgroup)

    def chromium(self, pid=4100, environ=None, argv=None, exe='/usr/lib/chromium/chromium', title=False, **kw):
        """A Chromium browser process in another PID namespace, outside the managed cgroup."""
        return self.process(pid, (self.owner,) * 4, 'chromium', namespace=5, exe=exe, title=title,
                            argv=argv or [b'/usr/lib/chromium/chromium', b'--headless=new'], environ=environ, **kw)

    def lock(self, target):
        link = self.profile / 'SingletonLock'
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target)
        return L.lock_state(self.profile)

    def consumers(self):
        """What the host profile-check phase and preservation make of the same lock."""
        import ce_browser_preserve as P
        with I.selected(self.instance), patch.object(P, 'unit_running', return_value=False):
            try:
                check = L._profile_lock_check()
            except L.Refusal as error:
                check = error.code
            return check, [p for p in P.live_problems() if 'SingletonLock' in p]

    def refused(self):
        """A definite holder: exit 13, which the ExecCondition= profile-check makes a terminal skip."""
        check, problems = self.consumers()
        self.assertEqual(check, L.EXIT_PROFILE_IN_USE)
        self.assertTrue(problems)

    def retried(self):
        """Not proved unused: exit 255, a failure Restart=on-failure retries; preservation still refuses."""
        check, problems = self.consumers()
        self.assertEqual(check, L.EXIT_PROFILE_UNKNOWN)
        self.assertTrue(problems)

    def started(self):
        """The start check succeeds and preservation sees no holder."""
        self.assertEqual(self.consumers(), (0, []))

    def proc_locks(self, *rows):
        """The observer's /proc/locks: (pid, path) of each POSIX write lock a process holds."""
        lines = []
        for index, (pid, path) in enumerate(rows, start=1):
            st = Path(path).stat()
            lines.append('%d: POSIX  ADVISORY  WRITE %d %02x:%02x:%d 0 EOF' % (
                index, pid, os.major(st.st_dev), os.minor(st.st_dev), st.st_ino))
        (self.proc / 'locks').write_text(''.join(line + '\n' for line in lines))

    def first_start(self):
        """A crash during the very first start: a SingletonLock link, but no database LOCK file yet."""
        self.synthetic()
        self.kernel_thread(5)
        (self.proc / 'locks').write_text('')

    def incident(self):
        """The 2026-11-12 shape: lock <host>-5, host PID 5 the kernel thread, the profile's LOCK files free."""
        self.synthetic()
        self.kernel_thread(5)
        self.databases()

    # ---- the kernel's lock proof ----

    def test_the_incident_reads_stale_on_the_kernels_lock_proof(self):
        self.incident()
        with self.assertRaises(PermissionError):
            L.os.kill(5, 0)                      # the old host-PID check took this refusal for a live holder
        self.assertEqual(L.profile_locks(self.profile), {'state': 'free', 'locks': 3})
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})
        self.assertEqual(self.consumers(), (0, []))
        self.assertEqual(os.readlink(self.profile / 'SingletonLock'), self.host + '-5', 'the lock is left to Chromium')
        (self.profile / 'SingletonLock').unlink()
        self.assertEqual(L.lock_state(self.profile), {'state': 'free'})

    def test_a_held_profile_lock_is_live_whatever_the_process_table_shows(self):
        self.incident()
        self.hold('Default/Session Storage/LOCK')
        self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
        for situation in ('empty table', 'hidden table', 'lock PID gone'):
            with self.subTest(situation):
                if situation == 'hidden table':
                    self.mount('rw,hidepid=invisible')
                if situation == 'lock PID gone':
                    shutil.rmtree(self.proc / '5', ignore_errors=True)
                lock = self.lock(self.host + '-5')
                self.assertEqual((lock['state'], lock['pid']), ('live', 5))
                self.assertIn('Default/Session Storage/LOCK', lock['detail'])
                self.refused()
        (self.profile / 'SingletonLock').unlink()
        self.assertEqual(L.lock_state(self.profile)['state'], 'live', 'no link hides no held lock')

    def test_a_crash_during_the_very_first_start_is_not_stuck(self):
        """Review point (b): no LOCK file, so no kernel proof; the lock PID's kernel facts and the scan decide."""
        self.first_start()
        self.assertEqual(L.profile_locks(self.profile), {'state': 'none'})
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})
        self.started()
        (self.profile / 'SingletonLock').unlink()
        self.assertEqual(L.lock_state(self.profile), {'state': 'free'}, 'a fresh profile starts')

    def test_the_lock_check_is_unknown_whenever_the_kernel_cannot_answer(self):
        def unreadable_lock():
            (self.profile / self.LOCKS[0]).chmod(0)

        def unreadable_folder():
            (self.profile / 'Default/Session Storage').chmod(0)

        def fifo_lock():
            (self.profile / self.LOCKS[0]).unlink()
            os.mkfifo(self.profile / self.LOCKS[0])

        def fcntl_error():
            self.stack.enter_context(patch.object(L.fcntl, 'fcntl', side_effect=OSError(errno.EINVAL, 'x')))

        def too_many():
            self.stack.enter_context(patch.object(L, 'LOCK_ENTRIES', 3))
        for damage in (unreadable_lock, unreadable_folder, fifo_lock, fcntl_error, too_many):
            with self.subTest(damage.__name__):
                self.setUp()
                self.incident()
                damage()
                try:
                    self.assertEqual(L.profile_locks(self.profile)['state'], 'unknown')
                    lock = self.lock(self.host + '-5')
                    self.assertEqual((lock['state'], lock['pid']), ('unknown', 5))
                    self.assertTrue(lock['detail'])
                    self.retried()
                    # Without a link too: free needs the whole tree observed (review R5-F2).
                    (self.profile / 'SingletonLock').unlink()
                    self.assertEqual(L.lock_state(self.profile)['state'], 'unknown')
                finally:
                    for path in (self.profile / self.LOCKS[0], self.profile / 'Default/Session Storage'):
                        if path.exists() and not path.is_fifo():
                            path.chmod(0o700)

    # ---- complete coverage: every folder, every regular file, links resolved (review R4-F1) ----

    #: The ten LOCK paths a Chromium 156 profile held at idle in every premise run.
    TEN = ('Extension Rules/LOCK', 'Extension Scripts/LOCK', 'Extension State/LOCK', 'GCM Store/Encryption/LOCK',
           'Local Storage/leveldb/LOCK', 'Session Storage/LOCK', 'Site Characteristics Database/LOCK',
           'Sync Data/LevelDB/LOCK', 'shared_proto_db/LOCK', 'shared_proto_db/metadata/LOCK')

    @contextlib.contextmanager
    def child_locks(self, paths):
        """The reviewer's real holder: a separate process takes classic POSIX write locks on every path, says
        ready, then blocks on stdin. No sleep, no polling."""
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
        code = ('import fcntl, os, sys\nfds = [os.open(p, os.O_RDWR) for p in sys.argv[1:]]\n'
                'for fd in fds:\n    fcntl.lockf(fd, fcntl.LOCK_EX)\nprint("ready", flush=True)\nsys.stdin.read()\n')
        p = subprocess.Popen([sys.executable, '-I', '-c', code, *map(str, paths)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline(), 'ready\n')
            yield p
        finally:
            p.stdin.close()
            p.wait(timeout=10)
            p.stdout.close()
            p.stderr.close()

    def textless_browser(self, profile_directory=None):
        """An ordinary Chromium naming this profile only in its rewritten title: no positive process match."""
        argv = [b'/usr/lib/chromium/chromium', b'--user-data-dir=' + os.fsencode(self.profile), b'--headless=new']
        if profile_directory:
            argv.append(b'--profile-directory=' + os.fsencode(profile_directory))
        return self.chromium(title=True, argv=argv, environ=b'title residue\0')

    def assert_held_then_free(self, paths):
        with self.child_locks(paths):
            self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
            lock = self.lock(self.host + '-5')
            self.assertEqual(lock['state'], 'live')
            self.refused()
        self.assertEqual(L.profile_locks(self.profile)['state'], 'free')
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})

    def test_review_r4_f1_a_profile_directory_named_cache_is_covered(self):
        self.incident()
        self.textless_browser('Cache')
        self.assert_held_then_free([self.profile / 'Cache' / rel for rel in self.TEN])

    def test_review_r4_f1_a_symlinked_default_is_walked(self):
        self.incident()
        (self.profile / 'Default').rename(self.profile / 'DormantDefault')
        external = self.root / 'external-default'
        external.mkdir()
        (self.profile / 'Default').symlink_to(external)
        self.textless_browser()
        self.assert_held_then_free([external / rel for rel in self.TEN])

    def test_review_r4_f1_linked_lock_files_are_asked_on_their_targets(self):
        self.incident()
        targets = []
        for index, rel in enumerate(self.TEN):
            actual = self.root / 'external-locks' / str(index)
            actual.parent.mkdir(exist_ok=True)
            actual.touch()
            visible = self.profile / 'Default' / rel
            visible.parent.mkdir(parents=True, exist_ok=True)
            if visible.exists():
                visible.unlink()
            visible.symlink_to(actual)
            targets.append(actual)
        self.databases('OldData/LOCK')
        self.textless_browser()
        self.assert_held_then_free(targets)

    def test_there_is_no_depth_limit_and_every_regular_file_is_asked(self):
        self.incident()
        deep = self.profile / 'a/b/c/d/e/f/g/h/i/j/LOCK'
        sqlite = self.profile / 'Default/History'
        for path in ([deep], [sqlite], [self.profile / 'Default/Code Cache/js/index-dir/the-real-index']):
            with self.subTest(path=path[0].relative_to(self.profile)):
                self.assert_held_then_free(path)

    def test_a_hard_link_carries_the_lock_of_its_inode(self):
        """fcntl locks belong to the inode, so a lock taken through any hard link is seen through every other."""
        self.incident()
        outside = self.root / 'outside-name'
        os.link(self.profile / self.LOCKS[0], outside)
        self.assert_held_then_free([outside])          # the holder locks the other name of a profile file
        inside = self.profile / 'Default/inside-name'
        held = self.root / 'held-outside'
        held.touch()
        os.link(held, inside)
        self.assert_held_then_free([held])             # a file locked outside, linked into the profile

    def test_links_that_cannot_be_followed_make_the_proof_unknown(self):
        def dangling():
            (self.profile / 'Default/gone').symlink_to(self.root / 'no-such-file')

        def unopenable_target():
            target = self.root / 'closed'
            target.touch()
            target.chmod(0)
            (self.profile / 'Default/closed').symlink_to(target)

        def unreadable_folder_target():
            target = self.root / 'closed-folder'
            target.mkdir()
            target.chmod(0)
            (self.profile / 'Default/closed-folder').symlink_to(target)

        def fifo_target():
            os.mkfifo(self.root / 'pipe')
            (self.profile / 'Default/pipe').symlink_to(self.root / 'pipe')

        def fifo_entry():
            os.mkfifo(self.profile / 'Default/pipe')

        def singleton_name_below_the_root():
            (self.profile / 'Default/SingletonCookie').symlink_to('1234567890')
        for damage in (dangling, unopenable_target, unreadable_folder_target, fifo_target, fifo_entry,
                       singleton_name_below_the_root):
            with self.subTest(damage.__name__):
                self.setUp()
                self.incident()
                damage()
                try:
                    result = L.profile_locks(self.profile)
                    self.assertEqual(result['state'], 'unknown', result)
                    self.assertEqual(self.lock(self.host + '-5')['state'], 'unknown')
                    self.retried()
                finally:
                    for path in (self.root / 'closed', self.root / 'closed-folder'):
                        if path.exists():
                            path.chmod(0o700)

    def test_link_cycles_end_and_chromiums_own_singleton_links_are_not_files(self):
        self.incident()
        (self.profile / 'Default/loop').symlink_to(self.profile)          # back to the root: walked once
        (self.profile / 'Default/again').symlink_to(self.profile / 'Default')
        # Chromium's process-singleton links at the profile root are dangling by design: a cookie value, and
        # a socket in the browser unit's private /tmp. They are not database files.
        (self.profile / 'SingletonCookie').symlink_to('16659971841153738107')
        (self.profile / 'SingletonSocket').symlink_to('/tmp/org.chromium.Chromium.x/SingletonSocket')
        self.assertEqual(L.profile_locks(self.profile)['state'], 'free')
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})
        self.assert_held_then_free([self.profile / 'Default/Session Storage/LOCK'])

    def test_review_r5_f1_reserved_root_names_cannot_hide_a_held_file_or_folder(self):
        """The reviewer's four real-child cases: SingletonCookie and SingletonSocket at the root, as links to a
        held regular file and to a folder holding a held LOCK. Only a link whose target resolves to no
        regular file or folder (dangling, or a socket) is Chromium's singleton metadata."""
        for name in ('SingletonCookie', 'SingletonSocket'):
            for kind in ('file', 'folder'):
                with self.subTest(name=name, kind=kind):
                    self.setUp()
                    self.incident()
                    if kind == 'file':
                        held = self.root / 'external-database'
                        target = held
                    else:
                        held = self.root / 'external-profile/Default/Session Storage/LOCK'
                        target = self.root / 'external-profile'
                    with self.child_locks([held]):
                        (self.profile / name).symlink_to(target)
                        self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
                        self.assertEqual(self.lock(self.host + '-5')['state'], 'live')
                        self.refused()
                    self.assertEqual(L.profile_locks(self.profile)['state'], 'free')

    def test_root_singleton_names_are_exempt_only_as_links_resolving_to_no_file_or_folder(self):
        self.incident()
        socket_dir = Path(tempfile.mkdtemp(dir='/tmp'))   # an AF_UNIX path must stay short
        self.addCleanup(shutil.rmtree, socket_dir, True)
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(socket_dir / 'SingletonSocket'))
        (self.profile / 'SingletonSocket').symlink_to(socket_dir / 'SingletonSocket')   # a live socket
        (self.profile / 'SingletonCookie').symlink_to('16659971841153738107')            # dangling
        self.assertEqual(L.profile_locks(self.profile)['state'], 'free')
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})
        # A regular file under a reserved name is an ordinary file, asked like every other.
        (self.profile / 'SingletonCookie').unlink()
        with self.child_locks([self.profile / 'SingletonCookie']):
            self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
        # A reserved-name link the observer cannot resolve is unknown, never exempt.
        (self.profile / 'SingletonCookie').unlink()
        closed = self.root / 'closed'
        closed.mkdir()
        (self.profile / 'SingletonCookie').symlink_to(closed / 'x')
        closed.chmod(0)
        try:
            self.assertEqual(L.profile_locks(self.profile)['state'], 'unknown')
        finally:
            closed.chmod(0o700)
        # Below the root the names are ordinary: dangling there is unknown, a link to a held file is held.
        (self.profile / 'SingletonCookie').unlink()
        for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
            with self.subTest(below_root=name):
                held = self.root / ('outside-' + name)
                with self.child_locks([held]):
                    (self.profile / 'Default' / name).symlink_to(held)
                    self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
                (self.profile / 'Default' / name).unlink()

    def link_chain(self, terminal, count=40):
        """A finite chain of `count` links ending at `terminal`; one more root link exceeds the kernel's 40."""
        folder = self.root / 'chain'
        folder.mkdir()
        target = terminal
        for n in reversed(range(count)):
            item = folder / str(n)
            item.symlink_to(target)
            target = item
        return target

    def test_review_r6_f1_a_finite_link_chain_past_the_kernel_limit_does_not_hide_a_holder(self):
        """The reviewer's four cases: ELOOP from a long FINITE chain is not a cycle. The root singleton link is
        resolved one readlink at a time and its regular file or folder is asked or walked."""
        for name in ('SingletonCookie', 'SingletonSocket'):
            for kind in ('file', 'folder'):
                with self.subTest(name=name, kind=kind):
                    self.setUp()
                    self.incident()
                    held = self.root / 'external-database' if kind == 'file' else self.root / 'external-profile/LOCK'
                    terminal = held if kind == 'file' else held.parent
                    with self.child_locks([held]):
                        root_link = self.profile / name
                        root_link.symlink_to(self.link_chain(terminal))
                        with self.assertRaises(OSError) as caught:
                            root_link.stat()
                        self.assertEqual(caught.exception.errno, errno.ELOOP)
                        self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
                        self.assertEqual(self.lock(self.host + '-5')['state'], 'live')
                        self.refused()
                    self.assertEqual(L.profile_locks(self.profile)['state'], 'free')

    def test_a_root_singleton_chain_is_exempt_only_when_it_ends_in_nothing_or_a_socket(self):
        """Lead decision (review R7-F1): no cycle exemption. Chromium never makes a looping singleton link; a
        repeated link, like the step bound or an unreadable step, is unknown."""
        self.incident()
        (self.profile / 'SingletonLock').unlink(missing_ok=True)
        (self.profile / 'SingletonLock').symlink_to(self.link_chain(self.root / 'nothing', 60))  # ends in nothing
        self.assertEqual(L.profile_locks(self.profile)['state'], 'free')
        a, b = self.root / 'a', self.root / 'b'
        a.symlink_to(b)
        b.symlink_to(a)
        (self.profile / 'SingletonCookie').symlink_to(a)                                 # a true two-link cycle
        self.assertEqual(L.profile_locks(self.profile)['state'], 'unknown')
        self.assertEqual(self.lock(self.host + '-5')['state'], 'unknown')
        self.retried()
        for damage, expected in (('bound', 'unknown'), ('unreadable', 'unknown'), ('fifo', 'unknown')):
            with self.subTest(damage):
                self.setUp()
                self.incident()
                if damage == 'bound':
                    (self.profile / 'SingletonCookie').symlink_to(self.link_chain(self.root / 'nothing', 300))
                elif damage == 'unreadable':
                    closed = self.root / 'closed'
                    closed.mkdir()
                    (self.profile / 'SingletonCookie').symlink_to(closed / 'link')
                    closed.chmod(0)
                    self.addCleanup(closed.chmod, 0o700)
                else:
                    os.mkfifo(self.root / 'pipe')
                    (self.profile / 'SingletonCookie').symlink_to(self.link_chain(self.root / 'pipe', 3))
                self.assertEqual(L.profile_locks(self.profile)['state'], expected)
                self.assertEqual(self.lock(self.host + '-5')['state'], 'unknown')
                self.retried()

    def test_review_r6_f2_a_target_appearing_after_its_resolution_is_caught_before_the_decision(self):
        """The reviewer's barrier: an exempt dangling SingletonCookie target becomes a hard link to an already
        held inode right after the walk resolved it. The end-of-walk revalidation sees the change and rescans."""
        for consumer in ('profile_locks', 'lock_state', 'gate', 'preserve'):
            with self.subTest(consumer=consumer):
                self.setUp()
                self.incident()
                held, appears = self.root / 'already-held', self.root / 'appears'
                with self.child_locks([held]):
                    (self.profile / 'SingletonLock').unlink(missing_ok=True)
                    (self.profile / 'SingletonLock').symlink_to(self.host + '-5')
                    (self.profile / 'SingletonCookie').symlink_to(appears)
                    original = L._singleton_chain
                    calls = []

                    def resolving(folder, name, profile):
                        result = original(folder, name, profile)
                        if name == 'SingletonCookie' and result[0] == 'exempt':
                            calls.append(result)
                            if len(calls) == 1:
                                os.link(held, appears)       # the held inode and the holder's fd are unchanged
                        return result
                    with patch.object(L, '_singleton_chain', side_effect=resolving), I.selected(self.instance):
                        if consumer == 'profile_locks':
                            self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
                        elif consumer == 'lock_state':
                            self.assertEqual(L.lock_state(self.profile)['state'], 'live')
                        elif consumer == 'gate':
                            with self.assertRaises(L.Refusal) as caught:
                                L._profile_lock_check()
                            self.assertEqual(caught.exception.code, L.EXIT_PROFILE_IN_USE)
                        else:
                            import ce_browser_preserve as P
                            with patch.object(P, 'unit_running', return_value=False):
                                self.assertTrue([p for p in P.live_problems() if 'SingletonLock' in p])
                    self.assertEqual(len(calls), 1, 'the barrier fired once, after the first resolution')
                    self.assertTrue(os.path.samefile(self.profile / 'SingletonCookie', held))

    def test_review_r7_f2_a_target_appearing_on_the_final_fresh_walk_is_caught(self):
        """The reviewer's third-resolution barrier: lock_state, the gate and preservation resolve the exempt link
        twice in their first walk (meet and revalidate); the alias appears after the THIRD resolution, which is the
        final fresh walk's own. profile_locks has one walk, so its barrier is the first resolution."""
        for consumer in ('profile_locks', 'lock_state', 'gate', 'preserve'):
            with self.subTest(consumer=consumer):
                self.setUp()
                self.incident()
                held, appears = self.root / 'held', self.root / 'appears'
                with self.child_locks([held]):
                    (self.profile / 'SingletonLock').unlink(missing_ok=True)
                    (self.profile / 'SingletonLock').symlink_to(self.host + '-5')
                    (self.profile / 'SingletonCookie').symlink_to(appears)
                    original = L._singleton_chain
                    calls = []
                    threshold = 1 if consumer == 'profile_locks' else 3

                    def resolving(folder, name, profile):
                        result = original(folder, name, profile)
                        if name == 'SingletonCookie' and result[0] == 'exempt':
                            calls.append(result)
                            if len(calls) == threshold:
                                os.link(held, appears)
                        return result
                    with patch.object(L, '_singleton_chain', side_effect=resolving), I.selected(self.instance):
                        if consumer == 'profile_locks':
                            self.assertEqual(L.profile_locks(self.profile)['state'], 'held')
                        elif consumer == 'lock_state':
                            self.assertNotIn(L.lock_state(self.profile)['state'], ('free', 'stale'))
                        elif consumer == 'gate':
                            with self.assertRaises(L.Refusal):
                                L._profile_lock_check()
                        else:
                            import ce_browser_preserve as P
                            with patch.object(P, 'unit_running', return_value=False):
                                self.assertTrue([p for p in P.live_problems() if 'SingletonLock' in p])
                    self.assertEqual(len(calls), threshold)
                    self.assertTrue(os.path.samefile(appears, held))

    MOUNT_MATRIX = r"""
import ctypes, json, os, sys
sys.path[:0] = [sys.argv[1]]
import support
import ce_browser_launch as L
from test_browser_process_view import LockPidTests
libc = ctypes.CDLL(None, use_errno=True)
results = []
for name in ('SingletonCookie', 'SingletonSocket'):
    for kind in ('file', 'folder'):
        case = LockPidTests('test_the_incident_reads_stale_on_the_kernels_lock_proof')
        case.setUp()
        case.incident()
        try:
            shared = case.root / 'shared'
            shared.mkdir()
            (shared / 'link').symlink_to('../next')
            first, second = case.root / 'first', case.root / 'second'
            for folder in (first, second):
                folder.mkdir()
                (folder / 'shared').mkdir()
            (first / 'next').symlink_to('../second/shared/link')
            terminal = second / 'next'
            held = terminal if kind == 'file' else terminal / 'LOCK'
            with case.child_locks([held]):
                for folder in (first, second):
                    if libc.mount(os.fsencode(shared), os.fsencode(folder / 'shared'), None, 4096, None):
                        raise OSError(ctypes.get_errno(), 'private bind mount')
                (case.profile / name).symlink_to(first / 'shared/link')
                (case.profile / 'SingletonLock').unlink(missing_ok=True)
                (case.profile / 'SingletonLock').symlink_to(case.host + '-5')
                with L.instances.selected(case.instance):
                    try:
                        gate = L._profile_lock_check()
                    except L.Refusal as error:
                        gate = error.code
                results.append({'name': name, 'kind': kind,
                                'same_target': os.path.samefile(case.profile / name, terminal),
                                'profile_locks': L.profile_locks(case.profile)['state'],
                                'lock_state': L.lock_state(case.profile)['state'], 'gate': gate,
                                'preservation': bool(case.consumers()[1])})
        finally:
            case.doCleanups()
print(json.dumps(results), flush=True)
"""

    def test_review_r7_f1_a_finite_chain_through_two_bind_mounts_is_never_free(self):
        """The reviewer's four cases, modelled as it did: two private bind mounts of one folder make a finite chain
        whose links repeat by (device, inode) while it reaches a held file or folder. Run in a private user and
        mount namespace (mapped root, no host mount changes). Never free: unknown or live."""
        p = subprocess.run(['unshare', '--user', '--map-root-user', '--mount', '--propagation', 'private',
                            sys.executable, '-I', '-c', self.MOUNT_MATRIX, str(support.ROOT / 'tests')],
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0 and ('unshare' in p.stderr and 'Operation not permitted' in p.stderr):
            self.skipTest('unprivileged user and mount namespaces are unavailable: ' + p.stderr[-200:])
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        rows = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(len(rows), 4)
        for row in rows:
            with self.subTest(name=row['name'], kind=row['kind']):
                self.assertTrue(row['same_target'], 'the chain really reaches the held terminal')
                self.assertIn(row['profile_locks'], ('held', 'unknown'))
                self.assertNotIn(row['lock_state'], ('free', 'stale'))
                self.assertNotEqual(row['gate'], 0)
                self.assertTrue(row['preservation'])

    def test_singleton_facts_changing_in_both_walks_are_unknown(self):
        """Any change of an exempt link means one rescan; a second change means unknown, never free."""
        self.incident()
        (self.profile / 'SingletonCookie').symlink_to('1111')
        original = L._singleton_chain
        texts = iter(['2222', '3333', '4444', '5555', '6666'])

        def changing(folder, name, profile):
            result = original(folder, name, profile)
            if name == 'SingletonCookie':
                (self.profile / 'SingletonCookie').unlink()
                (self.profile / 'SingletonCookie').symlink_to(next(texts))
            return result
        with patch.object(L, '_singleton_chain', side_effect=changing):
            result = L.profile_locks(self.profile)
        self.assertEqual(result['state'], 'unknown')
        self.assertIn('changing', result['detail'])
        # A stable profile is unaffected by the revalidation.
        self.assertEqual(L.profile_locks(self.profile)['state'], 'free')

    def test_review_r5_f2_without_a_singleton_lock_free_needs_the_whole_tree(self):
        """The reviewer's real child holds <profile>/inaccessible/LOCK; no SingletonLock; the folder is unreadable."""
        self.incident()
        held = self.profile / 'inaccessible/LOCK'
        with self.child_locks([held]):
            held.parent.chmod(0)
            try:
                self.assertEqual(L.profile_locks(self.profile)['state'], 'unknown')
                self.assertEqual(L.lock_state(self.profile)['state'], 'unknown')
                self.retried()
            finally:
                held.parent.chmod(0o700)
            self.assertEqual(L.lock_state(self.profile)['state'], 'live')
        # A fresh, fully readable profile with no database yet still starts.
        self.setUp()
        self.synthetic()
        (self.profile / 'Default').mkdir()
        (self.profile / 'Default/Preferences').write_text('{}')
        self.assertEqual(L.profile_locks(self.profile), {'state': 'none'})
        self.assertEqual(L.lock_state(self.profile), {'state': 'free'})
        self.started()

    def test_the_entry_bound_is_unknown_never_free(self):
        self.incident()
        for index in range(10):
            (self.profile / 'Default' / ('file-%d' % index)).touch()
        with patch.object(L, 'LOCK_ENTRIES', 8):
            self.assertEqual(L.profile_locks(self.profile)['state'], 'unknown')
            self.assertEqual(self.lock(self.host + '-5')['state'], 'unknown')
        self.assertGreaterEqual(L.LOCK_ENTRIES, 250000, 'a generous bound: the real main profile has about 27,000')

    # ---- the reviewer's acceptance probes (j3w1's rule) ----

    def test_review_acceptance_a_chromium_on_another_profile_does_not_keep_this_profile_locked(self):
        self.incident()
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        self.process(4100, (self.owner,) * 4, 'chromium', exe='/usr/lib/chromium/chromium',
                     argv=[b'/usr/lib/chromium/chromium', b'--user-data-dir=' + os.fsencode(elsewhere)])
        self.assertEqual(L.profile_locks(self.profile)['state'], 'free')
        self.assertIn(self.lock(self.host + '-4100')['state'], ('free', 'stale'))
        self.started()

    def test_review_acceptance_no_lock_file_after_an_early_exit_recovers(self):
        self.incident()
        for rel in self.LOCKS:
            (self.profile / rel).unlink()
        (self.proc / 'locks').write_text('')
        self.assertIn(self.lock(self.host + '-5')['state'], ('free', 'stale'))
        self.started()

    def test_a_real_process_lock_is_seen_from_its_own_pid_namespace_and_released_on_kill(self):
        self.databases()
        code = ('import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR); fcntl.lockf(fd, fcntl.LOCK_EX); '
                'print("ready", flush=True); sys.stdin.read()')
        for wrap in ((), ('unshare', '--user', '--map-current-user', '--pid', '--fork', '--mount-proc')):
            with self.subTest(namespace=bool(wrap)):
                p = subprocess.Popen([*wrap, sys.executable, '-I', '-c', code, str(self.profile / self.LOCKS[1])],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    line = p.stdout.readline()
                    if not line and wrap:
                        self.skipTest('unprivileged user namespaces are unavailable: ' + p.stderr.read()[-200:])
                    self.assertEqual(line, 'ready\n')
                    held = L.profile_locks(self.profile)
                    self.assertEqual((held['state'], held['file']), ('held', self.LOCKS[1]))
                    with self.real_processes(p.pid):
                        self.assertEqual(self.lock(self.host + '-5')['state'], 'live')
                    # The holder itself: unshare's forked child (PID 1 of its namespace), or the direct child.
                    holder = int((Path('/proc') / str(p.pid) / 'task' / str(p.pid) / 'children').read_text().split()[0]) \
                        if wrap else p.pid
                    os.kill(holder, signal.SIGKILL)  # an unclean end: the kernel releases its locks
                    p.wait()                     # unshare exits only after its child has gone
                finally:
                    if p.poll() is None:
                        p.kill()
                        p.wait()
                self.assertEqual(L.profile_locks(self.profile), {'state': 'free', 'locks': 3})

    # ---- a holder starting between the checks (review F4) ----

    def test_review_f4_a_holder_locking_after_the_first_check_is_caught_by_the_fresh_check(self):
        self.incident()
        check = L.profile_locks
        calls = []

        def started(profile):
            result = check(profile)
            if not calls:
                self.hold()              # the holder takes its database lock right after the first check
            calls.append(result['state'])
            return result
        with patch.object(L, 'profile_locks', side_effect=started):
            lock = self.lock(self.host + '-5')
        self.assertEqual((lock['state'], lock['pid']), ('live', 5))
        self.assertEqual(calls, ['free', 'held'])

    def test_a_stale_result_takes_exactly_one_fresh_check(self):
        self.incident()
        with patch.object(L, 'profile_holder', wraps=L.profile_holder) as scan, \
                patch.object(L, 'profile_locks', wraps=L.profile_locks) as locks:
            self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})
        self.assertEqual((scan.call_count, locks.call_count), (2, 2))

    # ---- positive process evidence (review F1, F2, R2-F1) ----

    def test_review_f1_a_privileged_or_other_uid_chromium_naming_this_profile_is_live(self):
        self.incident()
        for pid, uid in ((4100, 0), (4101, self.owner + 1)):
            with self.subTest(uid=uid):
                process = self.holder(pid=pid, uids=(uid,) * 4)
                for target in (self.host + '-' + str(pid), self.host + '-5'):
                    self.assertEqual(self.lock(target)['state'], 'live')
                    self.refused()
                (self.profile / 'SingletonLock').unlink()
                self.assertEqual(L.lock_state(self.profile)['state'], 'live', 'no link hides no holder')
                shutil.rmtree(process)

    def test_review_f2_a_renamed_chromium_in_another_namespace_is_live(self):
        for lock_pid in (5, 0):
            with self.subTest(lock_pid=lock_pid):
                self.setUp()
                self.incident()
                self.holder(comm='browser-main', namespace=5)
                result = self.lock(self.host + '-' + str(lock_pid))
                self.assertEqual((result['state'], result['host_pid'], result['namespace_pid']), ('live', 4100, 5))
                self.refused()

    def test_the_managed_cgroup_and_a_normal_cross_namespace_holder_are_live(self):
        for comm, cgroup in (('chromium', '0::/synthetic-unrelated.scope'),
                             ('browser-main', '0::/ce.slice/ce-browser.slice/ce-browser.service')):
            with self.subTest(comm=comm, cgroup=cgroup):
                self.setUp()
                self.incident()
                process = self.holder(comm=comm, cgroup=cgroup)
                if 'ce-browser.service' in cgroup:
                    (process / 'cmdline').write_bytes(b'/usr/lib/chromium/chromium --user-data-dir=x --title\0')
                with I.selected(self.instance), patch.object(L, 'PROFILE', self.profile):
                    result = self.lock(self.host + '-5')
                self.assertEqual((result['state'], result['host_pid'], result['namespace_pid']), ('live', 4100, 5))

    def test_review_r2_f1_an_environment_selected_profile_is_live(self):
        self.incident()
        self.chromium(environ={'HOME': '/home/x', 'CHROME_USER_DATA_DIR': str(self.profile)})
        lock = self.lock(self.host + '-5')
        self.assertEqual((lock['state'], lock['host_pid'], lock['pid']), ('live', 4100, 5))
        self.refused()

    def test_a_default_directory_equal_to_the_profile_is_live(self):
        # Chromium's Linux default: $CHROME_CONFIG_HOME, else $XDG_CONFIG_HOME, else $HOME/.config; then chromium.
        for environ, default in (({'HOME': 'home'}, 'home/.config/chromium'),
                                 ({'HOME': '/nowhere', 'XDG_CONFIG_HOME': 'xdg'}, 'xdg/chromium'),
                                 ({'HOME': '/nowhere', 'XDG_CONFIG_HOME': '/nowhere', 'CHROME_CONFIG_HOME': 'cfg'},
                                  'cfg/chromium'),
                                 ({'HOME': 'home', 'CHROME_USER_DATA_DIR': ''}, 'home/.config/chromium')):
            with self.subTest(default=default):
                self.setUp()
                self.incident()
                environ = {k: str(self.root / v) if v and not v.startswith('/') else v for k, v in environ.items()}
                (self.root / default).parent.mkdir(parents=True)
                (self.root / default).symlink_to(self.profile)
                self.chromium(environ=environ)
                self.assertEqual(self.lock(self.host + '-5')['state'], 'live')
                self.refused()

    def test_an_explicit_selector_that_cannot_be_resolved_is_unknown(self):
        self.incident()
        process = self.holder(pid=4100, uids=(0, 0, 0, 0))
        (process / 'root').unlink()          # a ptrace-gated root link this observer cannot follow
        self.assertEqual(self.lock(self.host + '-5')['state'], 'unknown')
        self.retried()

    # ---- process text never says "not a holder" (review R3-F1, R3-F2, R3-F3) ----

    def r3_probes(self):
        """The reviewer's R3 shapes: truthful, ordinary arguments a reconstructed title cannot carry."""
        alias = self.root / 'other --work'
        alias.symlink_to(self.profile)
        prefix = self.root / 'other'
        prefix.mkdir()
        elsewhere = self.root / 'ordinary-directory'
        elsewhere.mkdir()
        chromium, profile = b'/usr/lib/chromium/chromium', os.fsencode(self.profile)
        env = {'HOME': str(self.root), 'CHROME_USER_DATA_DIR': str(self.profile)}
        return {
            'R3-F1 alias with " --"': dict(argv=[chromium, b'--user-data-dir=' + os.fsencode(alias), b'--headless=new']),
            'R3-F2 --type= in a log filename': dict(argv=[chromium, b'--user-data-dir=' + profile,
                                                          b'--log-file=' + os.fsencode(self.root / 'events --type=renderer')]),
            'R3-F2 --type= after the terminator': dict(argv=[chromium, b'--user-data-dir=' + profile, b'--',
                                                             b'--type=renderer']),
            'R3-F3 empty switch, positional directory': dict(argv=[chromium, b'--headless=new', b'--user-data-dir',
                                                                   os.fsencode(elsewhere)], environ=env),
            'R3-F3 empty switch value': dict(argv=[chromium, b'--user-data-dir=', b'--headless=new'], environ=env),
            'title residue environment': dict(argv=[chromium, b'--headless=new', b'--user-data-dir',
                                                    os.fsencode(elsewhere)], environ=b'ure-title-residue\0'),
            'normalized empty --type': dict(argv=[chromium, b'--user-data-dir=' + profile, b'--type']),
        }

    def test_review_r3_probes_read_live_once_their_holder_holds_a_database_lock(self):
        """Process text never says "not a holder": every R3 shape, NUL or title form, reads live by the kernel's
        lock answer. As written (no database lock anywhere and a holder seen only through ambiguous text), a
        probe falls under point (b) and is decided by its lock PID: the accepted first-lock window."""
        for name in self.r3_probes():
            for title in (False, True):
                for held in (True, False):
                    with self.subTest(name, title=title, held=held):
                        self.setUp()
                        self.first_start()
                        probe = self.r3_probes()[name]
                        self.chromium(title=title, argv=probe['argv'], environ=probe.get('environ', b'title residue\0'))
                        if held:
                            self.hold()
                        result = self.lock(self.host + '-5')
                        if held:
                            self.assertEqual(result['state'], 'live')
                            self.refused()
                        else:
                            self.assertIn(result['state'], ('live', 'stale'))

    # ---- j3w1's acceptance rule ----

    def test_ce_browser_shouldnt_lock_itself_when_no_one_is_using_it(self):
        """'ce browser shouldnt lock itself when no one is using it.' A lock an exited Chromium left, with no
        process holding the profile's kernel locks, never blocks a start, whatever PID it names."""
        other = self.owner + 1
        names = {
            'a namespace PID that is a kernel thread here': lambda: 5,
            'a reused PID: an unrelated live shell': lambda: self.process(60, (other,) * 4, 'bash', exe='/usr/bin/bash'),
            'a reused PID: a root daemon whose exe this observer cannot read':
                lambda: self.process(61, (0, 0, 0, 0), 'systemd-journald', exe=None),
            'a reused PID: an unrelated Chromium on another profile': lambda: self.process(
                62, (self.owner,) * 4, 'chromium', exe='/usr/lib/chromium/chromium', title=True,
                argv=[b'/usr/lib/chromium/chromium', b'--user-data-dir=/elsewhere', b'--type=renderer']),
            'a reused PID: a Chromium whose facts cannot be read': lambda: (
                self.process(63, (0, 0, 0, 0), 'chromium', exe=None), (self.proc / '63/stat').unlink()),
            'no process at all': lambda: 64,
            'a PID hidden by a hidepid /proc': lambda: (self.mount('rw,hidepid=invisible'), 65),
        }
        for name, make in names.items():
            with self.subTest(name):
                self.setUp()
                self.incident()
                made = make()
                pid = int(made.name) if isinstance(made, Path) else made if isinstance(made, int) else \
                    next(int(m.name) if isinstance(m, Path) else m for m in made if m is not None)
                self.assertEqual(self.lock(self.host + '-' + str(pid)), {'state': 'stale', 'pid': pid})
                self.started()
                self.assertEqual(os.readlink(self.profile / 'SingletonLock'), self.host + '-' + str(pid))

    def test_ce_browser_shouldnt_lock_itself_when_a_real_unrelated_process_has_the_lock_pid(self):
        """The same rule over this machine's real processes: the test itself and a real child at the lock PID."""
        self.databases()
        child = subprocess.Popen(['sleep', '30'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        with self.real_processes(os.getpid(), child.pid):
            for pid in (os.getpid(), child.pid):
                with self.subTest(real_pid=pid):
                    self.assertEqual(self.lock(self.host + '-' + str(pid)), {'state': 'stale', 'pid': pid})
                    self.started()

    def test_the_profile_check_exits_0_free_13_live_255_unknown(self):
        """ExecCondition= exit 1-254 skips the start for good; 255 is a failure Restart=on-failure retries."""
        self.incident()
        self.lock(self.host + '-5')
        self.assertEqual(self.consumers_raise(), 0)
        self.hold()
        with self.assertRaises(L.Refusal) as live:
            self.consumers_raise()
        self.assertEqual(live.exception.code, 13)
        for unknown in ({'state': 'unknown', 'detail': 'x'}, {'state': 'unknown'}):
            with patch.object(L, 'lock_state', return_value=unknown), self.assertRaises(L.Refusal) as caught:
                with I.selected(self.instance):
                    L._profile_lock_check()
            self.assertEqual(caught.exception.code, 255)
            self.assertIn('retried', str(caught.exception))
        for state, code in (('free', 0), ('stale', 0), ('live', 13), ('foreign', 13), ('unknown', 255)):
            with self.subTest(state=state), patch.object(L, 'lock_state', return_value={'state': state}):
                try:
                    result = L._profile_lock_check()
                except L.Refusal as error:
                    result = L.refused(error)
                self.assertEqual(result, code)
        self.assertEqual(L.RETRIED, {255: 'profile-unknown'})
        self.assertNotIn(255, L.REFUSALS, 'REFUSALS are the codes the units never restart')

    def consumers_raise(self):
        with I.selected(self.instance):
            return L._profile_lock_check()

    def test_browser_unit_retries_255_and_never_restart_10_to_18(self):
        for instance in (I.MAIN,):
            text = I.render((support.ROOT / 'kit/templates/ce-browser.service').read_text(), instance)
            with self.subTest(instance=instance.name):
                self.assertIn('ExecCondition=+/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-launch '
                              'profile-check' + instance.argv + '\n', text)
                self.assertIn('\nRestart=on-failure\n', text)
                prevent = re.search(r'\nRestartPreventExitStatus=([0-9 ]+)\n', text).group(1).split()
                self.assertEqual(prevent, [str(code) for code in range(10, 19)])
                self.assertNotIn(str(L.EXIT_PROFILE_UNKNOWN), prevent)
                self.assertIn(str(L.EXIT_PROFILE_IN_USE), prevent)
                self.assertRegex(text, r'\nStartLimitBurst=\d+\n')

    def test_review_f3_a_hidden_holder_with_its_database_lock_is_live(self):
        self.synthetic()
        self.mount('rw,hidepid=invisible')
        process = self.holder(uids=(0, 0, 0, 0))
        self.hold()
        original_iter = Path.iterdir
        with patch.object(Path, 'iterdir', lambda path: iter([p for p in original_iter(path) if p != process])
                          if path == self.proc else original_iter(path)):
            self.assertEqual(self.lock(self.host + '-4100')['state'], 'live')

    # ---- the lock PID: kernel facts only ----

    def test_a_kernel_thread_needs_both_its_flag_and_an_empty_command_line(self):
        self.first_start()
        (self.proc / '5/cmdline').write_bytes(b'kworker\0')
        lock = self.lock(self.host + '-5')
        self.assertEqual((lock['state'], lock['pid']), ('unknown', 5))
        self.retried()
        self.databases()                 # with the kernel's lock proof the PID is irrelevant
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})

    def lock_pid_cases(self):
        """Processes that may sit at the lock PID, each with what point (b) decides when no LOCK file exists."""
        other = self.owner + 1
        elsewhere = self.root / 'another-profile'
        (elsewhere / 'Default').mkdir(parents=True, exist_ok=True)
        (elsewhere / 'Default/LOCK').touch()
        mine = self.profile / 'Default/History'
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.touch()
        return (  # pid, uids, comm, exe, its held locks (None: /proc/locks unreadable), point (b) answer
            (6, (0, 0, 0, 0), 'bash', '/usr/bin/bash', [], 'stale'),
            (7, (other,) * 4, 'sleep', '/usr/bin/sleep', [], 'stale'),
            (8, (self.owner,) * 4, 'crash', '/usr/lib/chromium/chrome_crashpad_handler', [], 'stale'),
            (9, (other,) * 4, 'chromium', '/usr/lib/chromium/chromium', [elsewhere / 'Default/LOCK'], 'stale'),
            (10, (0, 0, 0, 0), 'renamed', '/usr/lib/chromium/chromium', [mine], 'live'),
            (11, (self.owner,) * 4, 'chromium', '/usr/lib/chromium/chromium', [], 'unknown'),
            (12, (self.owner,) * 4, 'chromium', '/opt/google/chrome/chrome', None, 'unknown'),
            (13, (0, 0, 0, 0), 'systemd-journald', None, [], 'unknown'))

    def test_without_a_database_lock_the_lock_pid_is_judged_by_kernel_facts(self):
        for pid, uids, comm, exe, held, expected in self.lock_pid_cases():
            with self.subTest(pid=pid, exe=exe, held=held):
                self.setUp()
                self.first_start()
                cases = {case[0]: case for case in self.lock_pid_cases()}
                pid, uids, comm, exe, held, expected = cases[pid]
                self.process(pid, uids, comm, exe=exe)
                if held is None:
                    (self.proc / 'locks').unlink()
                else:
                    self.proc_locks(*[(pid, path) for path in held])
                lock = self.lock(self.host + '-' + str(pid))
                self.assertEqual((lock['state'], lock['pid']), (expected, pid))
                {'stale': self.started, 'live': self.refused, 'unknown': self.retried}[expected]()

    def test_a_missing_lock_pid_is_no_process_only_in_a_complete_view_answering_esrch(self):
        self.first_start()
        self.assertEqual(self.lock(self.host + '-4100'), {'state': 'stale', 'pid': 4100})
        self.assertEqual(self.lock(self.host + '-99999999999999999999')['state'], 'stale')
        self.assertEqual(self.lock(self.host + '-0'), {'state': 'stale', 'pid': 0}, 'no process has PID 0')
        for error in (PermissionError(errno.EPERM, 'exists'), None):
            def kill(pid, sig, error=error):
                if error:
                    raise error
            with self.subTest(error=error), patch.object(L.os, 'kill', kill):
                self.assertEqual(self.lock(self.host + '-4100')['state'], 'unknown')
                self.retried()
        for options in ('rw,hidepid=invisible', 'rw,hidepid=2', 'rw,hidepid=noaccess', 'rw,hidepid=ptraceable'):
            with self.subTest(options=options):
                self.mount(options)
                self.assertEqual(self.lock(self.host + '-4100')['state'], 'unknown')
        self.mount('rw,hidepid=0')
        self.assertEqual(self.lock(self.host + '-4100')['state'], 'stale')
        (self.proc / 'self/mountinfo').unlink()
        self.assertEqual(self.lock(self.host + '-4100')['state'], 'unknown')

    def test_unreadable_lock_pid_facts_are_unknown(self):
        def directory(name):
            def damage(process):
                (process / name).unlink()
                (process / name).mkdir()
            damage.__name__ = name + '_directory'
            return damage

        def malformed_stat(process):
            (process / 'stat').write_text('5 (x) S 2\n')

        def zombie(process):
            (process / 'exe').unlink()
            (process / 'cmdline').write_bytes(b'')
        for damage in (directory('stat'), malformed_stat, directory('cmdline'), directory('status'), zombie):
            with self.subTest(damage.__name__):
                self.setUp()
                self.first_start()
                damage(self.process(50, (self.owner,) * 4, 'sleep', exe='/usr/bin/sleep'))
                with patch.object(L, 'profile_holder', return_value={'state': 'stale'}):
                    lock = self.lock(self.host + '-50')
                self.assertEqual((lock['state'], lock['pid']), ('unknown', 50))

    # ---- unaffected ----

    def test_ordinary_processes_and_chromium_children_leave_a_free_profile_stale(self):
        self.incident()
        for pid, comm, exe in ((300, 'sshd', None), (301, 'bash', '/usr/bin/bash'),
                               (302, 'chrome_crashpad', '/usr/lib/chromium/chrome_crashpad_handler')):
            self.process(pid, (self.owner,) * 4, comm, exe=exe)
            (self.proc / str(pid) / 'root').unlink()
        # Sandboxed renderers and zygotes of another browser: rewritten titles, residue environments and root
        # links that answer ESRCH. They neither block the check nor are judged by it.
        for pid, kind in ((4101, b'renderer'), (4102, b'zygote')):
            child = self.chromium(pid=pid, title=True, environ=b'residue\0', argv=[
                b'/usr/lib/chromium/chromium', b'--type=' + kind, b'--user-data-dir=/elsewhere'])
            (child / 'root').unlink()
        self.assertEqual(L.profile_holder(self.profile), {'state': 'stale'})
        self.assertEqual(self.lock(self.host + '-5'), {'state': 'stale', 'pid': 5})
        self.assertEqual(self.consumers(), (0, []))

    def test_a_foreign_hostname_and_a_non_numeric_target_are_unchanged(self):
        self.incident()
        self.assertEqual(self.lock('another-host-5'), {'state': 'foreign', 'host': 'another-host', 'pid': 5})
        # A fixed host name without a trailing -digits: on a runner named like ip-10-0-132-161 the bare name is
        # exactly Chromium's "host ip-10-0-132, pid 161" form, so the real host name cannot be the fixture here.
        host = 'ce-test-host'
        with patch('socket.gethostname', return_value=host):
            for target in (host + '-abc', host, host + '-', '-'):
                with self.subTest(target=target):
                    lock = self.lock(target)
                    self.assertEqual(lock['state'], 'live')
                    self.assertNotIn('pid', lock)
        self.assertEqual(self.consumers()[0], L.EXIT_PROFILE_IN_USE)

    # ---- real processes, synchronised by their own output, never by polling ----

    def chromium_named_python(self, *argv, environ):
        """A real child whose executable is named like Chromium; it says ready once it runs. Its own
        environment is given in full, so the host's HOME never decides a result."""
        fake = self.root / 'chromium-fake'
        if not fake.exists():
            shutil.copyfile(os.path.realpath(sys.executable), fake)
            fake.chmod(0o755)
        p = subprocess.Popen([str(fake), '-I', '-c', 'import sys; print("ready", flush=True); sys.stdin.read()',
                              *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=environ)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline(), 'ready\n')
        return p

    def test_real_chromium_named_processes_are_found_by_argv_or_environment(self):
        self.databases()
        for argv, environ in ((('--user-data-dir=' + str(self.profile),), {'HOME': str(self.root)}),
                              ((), {'HOME': str(self.root), 'CHROME_USER_DATA_DIR': str(self.profile)})):
            with self.subTest(argv=argv, environ=sorted(environ)):
                p = self.chromium_named_python(*argv, environ=environ)
                with self.real_processes(p.pid):
                    holder = L.profile_holder(self.profile)
                    self.assertEqual((holder['state'], holder['host_pid']), ('live', p.pid))
                    self.assertEqual(self.lock(self.host + '-' + str(p.pid))['state'], 'live')
                    self.assertIs(L._pid_alive(p.pid), True, 'a Chromium at the lock PID stays live')
                    p.stdin.close()
                    self.assertEqual(p.wait(timeout=10), 0)
                    self.assertEqual(L.profile_holder(self.profile), {'state': 'stale'})


class ExitTests(unittest.IsolatedAsyncioTestCase):
    async def test_lost_status_is_unknown_and_duplicate_callback_cannot_close_reused_fd(self):
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        child = L.Child('fixture', pid)
        os.waitpid(pid, 0)                 # model a competing waiter, without inventing its status
        child._reap()
        with self.assertRaisesRegex(RuntimeError, 'exit status unavailable'):
            await child.stop()
        with patch.object(os, 'waitpid', side_effect=AssertionError('must not wait twice')):
            child._reap()

    async def test_missing_exit_confirmation_after_kill_is_failure(self):
        child = object.__new__(L.Child)
        child.exited = asyncio.get_running_loop().create_future()
        child.name = 'fixture'
        from unittest.mock import AsyncMock, Mock
        child.signal = Mock()
        child.wait = AsyncMock(return_value=False)
        with self.assertRaisesRegex(RuntimeError, 'exit unconfirmed'):
            await child.stop(grace=0)
        self.assertEqual([a.args[0] for a in child.signal.call_args_list], [signal.SIGTERM, signal.SIGKILL])


DROP = ['setpriv', '--inh-caps=-all', '--ambient-caps=-all', '--bounding-set=-all', '--no-new-privs',
        '--securebits=+noroot,+noroot_locked,+no_setuid_fixup,+no_setuid_fixup_locked', '--']


def fixture_command(root, mode):
    return [sys.executable, '-I', str(Path(__file__).resolve()), '--namespace', str(root), mode]


def masked_fixture_command(root, mode):
    # The caller's private unshare launch contains the bind, then exec preserves PID1 through DROP.
    return ['sh', '-c', 'mount --bind "$1" "$2" && shift 2 && exec "$@"',
            'masked-fixture', str(root / 'mask'), str(root / 'hidden')] + DROP + fixture_command(root, mode)


def condition_reader_fixture(root):
    """Actual non-root UID, cap-less/NNP checker and holders, all in ONE own user/PID namespace."""
    import ce_browser_preserve as P
    uid, gid = os.getuid(), os.getgid()
    assert uid > 0 and gid > 0
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
    assert all(int(status[k], 16) == 0 for k in ('CapEff', 'CapPrm', 'CapInh', 'CapBnd', 'CapAmb'))
    assert int(status['NoNewPrivs']) == 1
    try:
        os.stat('/proc/1/ns/pid')
    except PermissionError as error:
        denied_errno = error.errno
    else:
        raise AssertionError('privileged PID1/cap-less control did not exercise the denial')
    observations = []
    instances = [dataclasses.replace(I.MAIN, data=root / name) for name in ('main', 'sibling')]
    for instance in instances:
        instance.profile.mkdir(parents=True)
        (instance.profile / 'LOCK').touch()     # a database lock file a used profile keeps; unlocked
    def read(instance):
        with I.selected(instance):
            try:
                result = L.host_profile_check(uid, gid)
            except L.Refusal as error:
                return error.code
            return result
    # Every profile-content entry must follow the actual kernel privilege check.
    original = L.lock_state
    def guarded(*args, **kwargs):
        current = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
        assert os.getresuid() == (uid,) * 3 and int(current['CapEff'], 16) == 0 and int(current['NoNewPrivs']) == 1
        return original(*args, **kwargs)
    with patch.object(L, 'lock_state', side_effect=guarded), contextlib.ExitStack() as stack:
        holders = []
        for instance in instances:
            assert read(instance) == 0
            holder = stack.enter_context(subprocess.Popen(fixture_command(instance.profile, 'condition-holder')
                    + ['--user-data-dir=' + str(instance.profile)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True))
            stack.callback(holder.stdin.close)
            assert holder.stdout.readline() == 'ready\n'
            holders.append(holder)
            assert L.profile_holder(instance.profile)['state'] == 'live'
            with I.selected(instance), patch.object(P, 'unit_running', return_value=False):
                assert L.lock_state(instance.profile)['state'] == 'live'  # missing link
                assert any('live' in value for value in P.live_problems())
            assert read(instance) == L.EXIT_PROFILE_IN_USE
        # Both live at once, then a positively exited sibling does not borrow the other's holder.
        holders[0].stdin.close()
        assert holders[0].wait(timeout=3) == 0
        assert read(instances[0]) == 0 and read(instances[1]) == L.EXIT_PROFILE_IN_USE
        holders[1].stdin.close()
        assert holders[1].wait(timeout=3) == 0
        for instance in instances:
            assert read(instance) == 0
            lock = instance.profile / 'SingletonLock'
            for target, expected in (('other-host-23', 'foreign'), ('malformed', 'live'),
                                     (socket.gethostname() + '-99999999', 'stale')):
                lock.symlink_to(target)
                assert L.lock_state(instance.profile)['state'] == expected
                lock.unlink()
            # A real non-dumpable holder makes /proc/PID/root identity unavailable: UNKNOWN,
            # including with no SingletonLock, never a fabricated free or stale profile.
            hidden = stack.enter_context(subprocess.Popen(fixture_command(instance.profile, 'condition-holder-hidden')
                    + ['--user-data-dir=' + str(instance.profile)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True))
            stack.callback(hidden.stdin.close)
            assert hidden.stdout.readline() == 'ready\n'
            unknown = L.profile_holder(instance.profile)
            assert unknown['state'] == 'unknown', unknown
            assert L.lock_state(instance.profile)['state'] == 'unknown'
            assert read(instance) == L.EXIT_PROFILE_UNKNOWN
            with I.selected(instance), patch.object(P, 'unit_running', return_value=False):
                assert any('unknown' in value for value in P.live_problems())
            hidden.stdin.close()
            assert hidden.wait(timeout=3) == 0
            assert read(instance) == 0
            absent = dataclasses.replace(instance, data=root / (instance.name + '-absent'))
            assert L.lock_state(absent.profile).get('profile_absent') and read(absent) == 0
            invalid = dataclasses.replace(instance, data=root / (instance.name + '-file'))
            invalid.profile.parent.mkdir(parents=True)
            invalid.profile.write_bytes(b'synthetic non-directory')
            assert L.lock_state(invalid.profile)['state'] == 'unknown' and read(invalid) == L.EXIT_PROFILE_UNKNOWN
            blocked = root / (instance.name + '-denied')
            denied_instance = dataclasses.replace(instance, data=blocked / 'data')
            denied_instance.profile.mkdir(parents=True)
            blocked.chmod(0)
            try:
                with unittest.TestCase().assertRaises(PermissionError):
                    denied_instance.profile.lstat()  # actual cap-less kernel EACCES, no Path mock
                try:
                    legacy_is_dir = denied_instance.profile.is_dir()
                except OSError:
                    legacy_is_dir = 'raised'
                assert legacy_is_dir in (False, 'raised')
                assert L.lock_state(denied_instance.profile)['state'] == 'unknown'
                assert read(denied_instance) == L.EXIT_PROFILE_UNKNOWN
                with I.selected(denied_instance), patch.object(P, 'unit_running', return_value=False):
                    assert any('unknown' in value for value in P.live_problems())
            finally:
                blocked.chmod(0o700)
            observations.append({'instance': instance.data.name, 'empty': 'free', 'live_no_lock': 'refused',
                                 'unknown_no_lock': 'refused', 'positive_exit': 'free',
                                 'absent': 'free', 'denied_metadata': 'unknown', 'non_directory': 'unknown',
                                 'legacy_denied_is_dir': legacy_is_dir})
    return {'uid': uid, 'gid': gid, 'pid1_namespace_errno': denied_errno,
            'self_namespace': os.stat('/proc/self/ns/pid').st_ino, 'capabilities': 'all zero',
            'no_new_privileges': 1, 'observations': observations}


def manager_proof_fixture(root, mode):
    """Actual namespace proof in our owned namespace; intercept exec, never run privileged code on host."""
    class ExecObserved(Exception):
        pass
    recorded = {}
    def exec_observer(program, argv, env):
        assert program == '/usr/bin/setpriv'
        assert all(flag in argv for flag in ('--reuid=j3w1', '--regid=j3w1', '--clear-groups', '--inh-caps=-all',
                   '--ambient-caps=-all', '--bounding-set=-all', '--no-new-privs'))
        assert not any('namespace' in flag or flag.startswith('--userns') for flag in argv)
        assert env == {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'}
        assert '_owner_profile_entry' in argv[-1] and repr(I.current().name) in argv[-1]
        if mode == 'manager-exec-denied':
            raise PermissionError(13, 'synthetic denied exec')
        recorded['exec'] = True
        raise ExecObserved()
    rows = []
    with patch.object(L.pwd, 'getpwnam', side_effect=AssertionError('no account or profile lookup before drop')), \
            patch.object(L.os, 'execve', side_effect=exec_observer), \
            patch.object(L, 'paths', side_effect=AssertionError('root must not resolve a profile')), \
            patch.object(L, 'lock_state', side_effect=AssertionError('root must not inspect a profile')):
        if mode == 'manager-missing':
            (root / 'proc').mkdir()
            (root / 'proc/self').symlink_to('/proc/self')
            L.PROC = root / 'proc'
        for instance in (I.MAIN,):
            with I.selected(instance):
                try:
                    L._manager_profile_check()
                except ExecObserved:
                    rows.append({'instance':instance.name, 'result':'kernel-proof-then-fixed-drop-exec'})
                except L.Refusal as error:
                    rows.append({'instance':instance.name, 'code':error.code, 'detail':str(error)})
                else:
                    raise AssertionError('must exec or explicitly refuse')
    return {'pid':os.getpid(), 'uid':os.getuid(), 'observations':rows}


def boundary_host_fixture(root):
    """One user namespace for the cap-less outside holder and BOTH browser subjects, like the units.

    The driver retains namespace-setup capabilities; none of the subjects/holder has them. A mask-only
    control must actually bypass the mask before the private-PID cases can count as useful evidence.
    """
    with contextlib.ExitStack() as stack:
        (root / 'hidden').mkdir()
        (root / 'hidden/sentinel').write_text('synthetic stage/cookie/profile')
        (root / 'mask').mkdir(mode=0)
        (root / 'alias').symlink_to(root / 'hidden')
        server = stack.enter_context(socket.socket(socket.AF_UNIX))
        server.bind(str(root / 'peer'))
        server.listen(2)
        server.settimeout(10)
        protected = stack.enter_context(socket.socket(socket.AF_UNIX))
        protected.bind(str(root / 'hidden/socket'))
        protected.listen(32)
        token_r, token_w = os.pipe()
        sockets = [stack.enter_context(s) for s in socket.socketpair()]
        originals = [os.open(root / 'hidden', os.O_RDONLY | os.O_DIRECTORY),
                     os.open(root / 'hidden/sentinel', os.O_RDONLY), os.open('/proc', os.O_RDONLY | os.O_DIRECTORY),
                     os.dup(sockets[0].fileno()), token_r]
        stack.callback(os.close, token_w)
        for target, fd in zip(range(50, 55), originals):
            os.dup2(fd, target, inheritable=True)
            os.close(fd)
            stack.callback(os.close, target)
        passed = tuple(range(50, 55))
        holder = stack.enter_context(subprocess.Popen(DROP + fixture_command(root, 'holder'), cwd=root / 'hidden',
                    pass_fds=passed, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        assert holder.stdout.readline() == b'ready\n'
        (root / 'observer-pid').write_text(str(holder.pid))
        stack.callback(holder.stdin.close)
        hidden_before, mask_before = (root / 'hidden').stat(), (root / 'mask').stat()
        socket_before = (root / 'hidden/socket').stat()
        outside_mount = os.stat('/proc/self/ns/mnt').st_ino
        def assert_private_bind(facts):
            assert facts['mount_namespace'] != outside_mount, facts
            assert facts['hidden_identity'] == [mask_before.st_dev, mask_before.st_ino], facts
            hidden_after = (root / 'hidden').stat()
            assert os.path.samestat(hidden_before, hidden_after) and hidden_before.st_mode == hidden_after.st_mode
            assert not os.path.samestat(hidden_after, (root / 'mask').stat())
            assert os.path.samestat(socket_before, (root / 'hidden/socket').stat())
        baseline = subprocess.run(['unshare', '--mount', '--propagation', 'private']
                                 + masked_fixture_command(root, 'baseline'),
                                 pass_fds=passed, capture_output=True, text=True, timeout=10)
        assert baseline.returncode == 0, baseline.stderr
        baseline_facts = json.loads(baseline.stdout)
        assert_private_bind(baseline_facts)
        assert baseline_facts['denied'][:2] == [True, True] and baseline_facts['denied'][2:5] == [False]*3, baseline_facts
        assert baseline_facts['write_denied'][2:5] == [False]*3, baseline_facts
        assert baseline_facts['replace_denied'][2:4] == [False]*2, baseline_facts
        assert baseline_facts['socket_denied'] == [True, False, False], baseline_facts
        # The baseline deliberately replaces the outside sentinel through its unmasked proc aliases.
        outside_sentinel = (root / 'hidden/sentinel').read_bytes()
        peers, namespaces, children = [], [], []
        for sibling in ('first', 'second'):
            p = stack.enter_context(subprocess.Popen(['unshare', '--mount', '--propagation', 'private',
                    '--pid', '--fork', '--mount-proc'] + masked_fixture_command(root, 'boundary'),
                    cwd=root / 'hidden', pass_fds=passed,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            children.append(p)
            conn, _ = server.accept()
            peers.append(stack.enter_context(conn))
            pid, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            facts = json.loads(conn.recv(8192))
            assert_private_bind(facts)
            assert (root / 'hidden/sentinel').read_bytes() == outside_sentinel
            assert all(facts['denied']) and all(facts['socket_denied']) and all(facts['write_denied']) \
                and all(facts['replace_denied']), (sibling, facts)
            assert uid == os.getuid() and pid != 1
            assert (Path('/proc') / str(pid) / 'status').read_text().split('NSpid:')[1].splitlines()[0].split()[-1] == '1'
            namespaces.append(facts['namespace'])
        assert len(set(namespaces + [os.stat('/proc/self/ns/pid').st_ino])) == 3
        for peer in peers:
            peer.sendall(b'x')
        for p in children:
            assert p.wait(timeout=5) == 0, p.stderr.read()
        print(json.dumps({'baseline_exposed': True, 'directions': 2, 'namespaces': namespaces,
                          'private_denied': True, 'synthetic_only': True}), flush=True)


def namespace_entry(root, mode):
    """Only called in a new synthetic user/PID/mount namespace by NamespaceTests."""
    os.environ.pop('NOTIFY_SOCKET', None)   # these fixtures never notify a live service manager
    if mode.startswith('condition-holder'):
        import ctypes
        assert ctypes.CDLL(None).prctl(15, b'chromium-probe', 0, 0, 0) == 0
        if mode.endswith('-hidden'):
            assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        print('ready', flush=True)
        sys.stdin.read()
        os.close(fd)
        return
    if mode == 'condition-reader':
        print(json.dumps(condition_reader_fixture(root)), flush=True)
        return
    if mode == 'condition-unsafe':
        rows = []
        with patch.object(L, 'paths', side_effect=AssertionError('no profile before verified drop')):
            for instance in (I.MAIN,):
                with I.selected(instance), unittest.TestCase().assertRaises(L.Refusal) as caught:
                    L.host_profile_check(os.getuid(), os.getgid())
                assert caught.exception.code == L.EXIT_SETTINGS
                rows.append({'instance':instance.name, 'refused':str(caught.exception)})
        print(json.dumps(rows), flush=True)
        return
    if mode == 'condition-outer':
        before = os.stat('/proc/self/ns/pid').st_ino
        p = subprocess.run(DROP + fixture_command(root, 'condition-reader'), capture_output=True, text=True, timeout=15)
        assert p.returncode == 0, p.stderr
        facts = json.loads(p.stdout)
        assert facts['self_namespace'] == before
        print(json.dumps(facts), flush=True)
        return
    if mode == 'manager-wrong-init':
        # Keep the OUTSIDE proc mount to model a mismatched/stale process view; child PID2
        # really belongs to a different namespace than the PID1 exposed at this proc mount.
        p = subprocess.run(fixture_command(root, 'manager-probe'), capture_output=True, text=True, timeout=5)
        assert p.returncode == 0, p.stderr
        print(p.stdout, end='')
        return
    if mode.startswith('manager-'):
        print(json.dumps(manager_proof_fixture(root, mode)), flush=True)
        return
    if mode == 'holder':
        print('ready', flush=True)
        sys.stdin.read()
        return
    if mode == 'boundary-host':
        boundary_host_fixture(root)
        return
    if os.getpid() != 1 and mode != 'baseline':
        raise RuntimeError('fixture must be PID 1')
    if mode in ('boundary', 'baseline'):
        # Model InaccessiblePaths over the original tree, with an outside root/cwd/fd retained by
        # the parent. Symlink aliases and inherited original-root descriptors must not bypass it.
        L.close_inherited()
        if mode == 'boundary':
            L.require_private_process_view()
        hidden = (root / 'hidden').stat()
        assert os.path.samestat(hidden, (root / 'mask').stat()), 'bind must be visible inside the private mount view'
        outside = (root / 'observer-pid').read_text()
        checks = [root / 'hidden/sentinel', root / 'alias/sentinel',
                  Path('/proc') / outside / 'root' / str(root / 'hidden/sentinel').lstrip('/'),
                  Path('/proc') / outside / 'cwd/sentinel', Path('/proc') / outside / 'fd/51',
                  Path('/proc/1/root') / str(root / 'hidden/sentinel').lstrip('/'),
                  Path('/proc/thread-self/root') / str(root / 'hidden/sentinel').lstrip('/'),
                  Path('/proc/self/task') / str(os.getpid()) / 'root' / str(root / 'hidden/sentinel').lstrip('/'),
                  Path('/proc/1/cwd') / 'sentinel', Path('/proc/1/fd/50/sentinel'),
                  Path('/proc/self/fd/51'), Path('/proc/self/fd/52'),
                  Path('/proc/self/fd/53'), Path('/proc/self/fd/54')]
        denied = []
        for path in checks:
            try:
                with path.open('rb') as f:
                    f.read(1)
            except OSError:
                denied.append(True)
            else:
                denied.append(False)
        write_denied, replace_denied = [], []
        for path in checks:
            try:
                with path.open('r+b') as f:
                    f.write(b'x')
            except OSError:
                write_denied.append(True)
            else:
                write_denied.append(False)
        for path in checks[:4]:
            staged = path.with_name('.synthetic-replacement')
            try:
                staged.write_bytes(b'synthetic replacement')
                os.replace(staged, path)
            except OSError:
                replace_denied.append(True)
            else:
                replace_denied.append(False)
        socket_denied = []
        for path in (root / 'hidden/socket', Path('/proc') / outside / 'root' / str(root / 'hidden/socket').lstrip('/'),
                     Path('/proc') / outside / 'fd/50/socket'):
            try:
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.connect(str(path))
            except OSError:
                socket_denied.append(True)
            else:
                socket_denied.append(False)
        facts = {'denied': denied, 'write_denied': write_denied, 'replace_denied': replace_denied,
                 'socket_denied': socket_denied, 'namespace': os.stat('/proc/self/ns/pid').st_ino,
                 'mount_namespace': os.stat('/proc/self/ns/mnt').st_ino,
                 'hidden_identity': [hidden.st_dev, hidden.st_ino]}
        if mode == 'baseline':
            print(json.dumps(facts), flush=True)
            return
        # The outside fixture sees the actual connector PID despite the sender being namespace PID 1.
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect(str(root / 'peer'))
            peer.sendall(json.dumps(facts).encode())
            peer.recv(1)                  # retain both sibling namespaces until the parent readback
        return
    async def role(stop):
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r)
            orphan = os.fork()
            if orphan == 0:
                os.close(w)
                import time
                time.sleep(0.05)
                os._exit(0)
            os.write(w, str(orphan).encode())
            os._exit(17)
        os.close(w)
        orphan = int(os.read(r, 64))
        os.close(r)
        child = L.Child('fixture', pid)
        await child.wait(3)
        # Exercise a threaded synchronous helper while SIGCHLD/reaping is enabled.
        rc, _ = await asyncio.to_thread(L._run, [sys.executable, '-I', '-c', 'import sys,time; time.sleep(.15); sys.exit(23)'])
        for _ in range(100):
            if not Path('/proc', str(orphan)).exists():
                break
            await asyncio.sleep(0.01)
        assert child.exited.result() == 17 and rc == 23 and not Path('/proc', str(orphan)).exists()
        for code, expected in (('pass', 0), ('import os,signal; os.kill(os.getpid(), signal.SIGUSR1)', -signal.SIGUSR1)):
            tracked = L.Child('exit-control', L.spawn([sys.executable, '-I', '-c', code], {}))
            assert await tracked.wait(3) and tracked.exited.result() == expected
            assert await L.wind_down([tracked], tracked) == L.EXIT_FAILED  # even spontaneous exit 0 is a failure
        os.kill(1, getattr(signal, mode))
        await asyncio.wait_for(stop.wait(), 2)
        print(json.dumps({'pid1': 1, 'exit': 17, 'helper': rc, 'orphan': 'reaped', 'signal': mode}), flush=True)
        return 0
    L.ROLES['fixture'] = role
    raise SystemExit(asyncio.run(L._main('fixture')))


class NamespaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prefix = ['unshare', '--user', '--map-root-user', '--mount', '--pid', '--fork', '--mount-proc']
        probe = subprocess.run(cls.prefix + [sys.executable, '-I', '-c', 'import os; assert os.getpid()==1'],
                               capture_output=True, text=True) if shutil.which('unshare') else None
        if probe is None or probe.returncode:
            raise unittest.SkipTest('own unprivileged PID/mount namespace unavailable: ' + (probe.stderr if probe else 'unshare absent'))

    def command(self, root, mode):
        return self.prefix + (DROP if mode != 'boundary-host' else []) + fixture_command(root, mode)

    def test_pid1_reaps_orphans_preserves_helper_status_and_handles_each_stop_signal(self):
        for sig in ('SIGTERM', 'SIGINT', 'SIGHUP'):
            p = subprocess.run(self.command('/unused-synthetic', sig), capture_output=True, text=True, timeout=15)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)['orphan'], 'reaped')

    def test_both_sibling_views_deny_root_cwd_fd_alias_stage_and_inherited_handles(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run(self.command(d, 'boundary-host'), capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(json.loads(p.stdout)['baseline_exposed'])


class HostConditionNamespaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # UID stays nonzero across exec; retain setup capabilities ONLY in the outer fixture.
        # The actual profile checker below permanently clears every capability set with DROP.
        cls.prefix = ['unshare', '--user', '--map-current-user', '--keep-caps', '--mount', '--pid', '--fork', '--mount-proc']
        if os.getuid() == 0 or os.getgid() == 0 or not shutil.which('unshare'):
            raise unittest.SkipTest('requires an unprivileged invoking user and own user namespaces')
        p = subprocess.run(cls.prefix + [sys.executable, '-I', '-c', 'pass'], capture_output=True, text=True)
        if p.returncode:
            raise unittest.SkipTest('own user/PID namespace unavailable: ' + p.stderr)

    def test_actual_capless_owner_reads_both_profiles_despite_pid1_link_denial(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run(self.prefix + fixture_command(d, 'condition-outer'), capture_output=True, text=True, timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr)
            facts = json.loads(p.stdout)
            self.assertEqual(facts['uid'], os.getuid())
            self.assertEqual(facts['pid1_namespace_errno'], 13)
            self.assertEqual({row['instance'] for row in facts['observations']}, {'main', 'sibling'})
            print('capless owner/kernel observations: ' + p.stdout.strip())

    def manager(self, mode, *, dropped=False, wrong=False):
        prefix = ['unshare', '--user', '--map-root-user', '--mount', '--pid', '--fork', '--mount-proc']
        with tempfile.TemporaryDirectory() as d:
            argv = (['unshare', '--pid', '--fork'] + fixture_command(d, 'manager-wrong-init') if wrong else
                    (DROP if dropped else []) + fixture_command(d, mode))
            # PID1 retains setup capabilities; a real child performs the root-namespace prelude.
            driver = ('import json,subprocess,sys; p=subprocess.run(json.loads(sys.argv[1]),capture_output=True,text=True,timeout=8); '
                      'sys.stdout.write(p.stdout); sys.stderr.write(p.stderr); sys.exit(p.returncode)')
            p = subprocess.run(prefix + [sys.executable, '-I', '-c', driver, json.dumps(argv)],
                               capture_output=True, text=True, timeout=12)
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)

    def test_real_manager_namespace_proof_precedes_fixed_drop_and_never_profile_reads(self):
        facts = self.manager('manager-probe')
        self.assertNotEqual(facts['pid'], 1)
        self.assertEqual([r['result'] for r in facts['observations']], ['kernel-proof-then-fixed-drop-exec'])

    def test_real_wrong_process_view_refuses_before_drop_or_profile_read(self):
        facts = self.manager('manager-probe', wrong=True)
        self.assertTrue(all(r['code'] == L.EXIT_SETTINGS and 'manager process view' in r['detail']
                            for r in facts['observations']), facts)

    def test_real_denied_namespace_proof_is_explicit_unknown_refusal(self):
        facts = self.manager('manager-probe', dropped=True)
        self.assertTrue(all(r['code'] == L.EXIT_SETTINGS and 'UNKNOWN, errno 13' in r['detail']
                            for r in facts['observations']), facts)

    def test_missing_namespace_and_failed_drop_are_explicit_refusals(self):
        for mode in ('manager-missing', 'manager-exec-denied'):
            facts = self.manager(mode)
            self.assertTrue(all(r['code'] == L.EXIT_SETTINGS and 'UNKNOWN' in r['detail']
                                for r in facts['observations']), facts)

    def test_unprivileged_cli_cannot_replace_the_fixed_manager_prelude(self):
        with patch.object(L, 'paths', side_effect=AssertionError('no profile before proof')):
            with self.assertRaisesRegex(L.Refusal, 'fixed privileged manager entry'):
                L._manager_profile_check()

    def test_reader_rejects_real_retained_capabilities_before_any_profile_read(self):
        with tempfile.TemporaryDirectory() as d:
            # Setup-capable, non-root UID1000 remains unsafe until DROP. Do not fake its stat/caps.
            p = subprocess.run(self.prefix + fixture_command(d, 'condition-unsafe'), capture_output=True, text=True, timeout=8)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(all('permanent owner IDs' in row['refused'] for row in json.loads(p.stdout)))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--namespace']:
        namespace_entry(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
