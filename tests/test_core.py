"""The shared primitives: manifest validation, rendering, locks and the fixed profile."""
import datetime
import os
import pathlib
import tempfile
import time
import unittest
from unittest.mock import patch

import support
from support import ROOT
import om_core as c
import om_policy as p


class RebootPendingTests(unittest.TestCase):
    def test_the_running_kernels_modules_gone_means_a_reboot_waits(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(c, 'MODULES', pathlib.Path(tmp)):
            (pathlib.Path(tmp) / '9.9.9-1-lts').mkdir()
            self.assertIs(c.reboot_pending(), True)
            (pathlib.Path(tmp) / os.uname().release).mkdir()
            self.assertIs(c.reboot_pending(), False)
        with patch.object(c, 'MODULES', pathlib.Path('/nonexistent/modules')):
            self.assertIsNone(c.reboot_pending(), 'cannot be told, never claimed')


class LocalTimeDisplayTests(unittest.TestCase):
    def test_absolute_times_use_local_clock_and_short_format(self):
        old = os.environ.get('TZ')
        try:
            os.environ['TZ'] = 'Etc/GMT+5'
            time.tzset()
            self.assertEqual(c.local_time('2026-09-27T09:27:29+00:00'), '2026/09/27 04:27:29')
            self.assertEqual(c.local_time('2026-09-27T09:27:29Z'), '2026/09/27 04:27:29')
            self.assertEqual(c.local_time(datetime.datetime(2026, 9, 27, 9, 27, 29,
                                                           tzinfo=datetime.timezone.utc)),
                             '2026/09/27 04:27:29')
            self.assertEqual(c.local_time(datetime.datetime(2026, 9, 27, 9, 27, 29,
                                                           tzinfo=datetime.timezone.utc).timestamp()),
                             '2026/09/27 04:27:29')
            self.assertEqual(c.local_time('2026-09-27T04:27:29'), '2026/09/27 04:27:29')
        finally:
            if old is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old
            time.tzset()

    def test_unavailable_and_malformed_times_remain_visible(self):
        self.assertEqual(c.local_time(None), 'unknown')
        self.assertEqual(c.local_time(''), 'unknown')
        self.assertEqual(c.local_time('not-a-timestamp'), 'not-a-timestamp')


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory(); self.home=pathlib.Path(self.t.name)
        self.p=patch.object(c,'HOME',self.home); self.p.start()
        self.root=self.home/'dev'/'demo'; self.root.mkdir(parents=True)
        self.raw={'schema_version':1,'project':'demo','deployment':dict(id='demo',type='ephemeral',target='forge',hostname='demo.dev.example.com',port=20001,ttl_minutes=60,health_path='/health',command=['python','app.py'],working_directory='.',access='public')}
    def tearDown(self): self.p.stop(); self.t.cleanup()
    def val(self): return c.validate_manifest(self.raw,self.root,['demo'])
    def test_valid(self): self.assertEqual(self.val()['cwd'],str(self.root))
    def test_production_refused(self):
        self.raw['deployment']['type']='production'
        with self.assertRaisesRegex(ValueError,'There is no production host'): self.val()
    def test_other_target(self):
        self.raw['deployment']['target']='ce-edge'
        with self.assertRaisesRegex(ValueError,'Previews target forge only'): self.val()
    def test_low_port(self):
        self.raw['deployment']['port']=22
        with self.assertRaises(ValueError): self.val()
    def test_bool_port(self):
        self.raw['deployment']['port']=True
        with self.assertRaises(ValueError): self.val()
    def test_hostname_injection(self):
        self.raw['deployment']['hostname']='a.dev.example.com; return 200;'
        with self.assertRaises(ValueError): self.val()
    def test_multilevel_hostname(self):
        self.raw['deployment']['hostname']='a.b.dev.example.com'
        with self.assertRaises(ValueError): self.val()
    def test_unregistered(self):
        with self.assertRaises(ValueError): c.validate_manifest(self.raw,self.root,[])
    def test_cwd_escape(self):
        self.raw['deployment']['working_directory']='../../'
        with self.assertRaises(ValueError): self.val()
    def test_symlink_escape(self):
        (self.root/'escape').symlink_to(self.home); self.raw['deployment']['working_directory']='escape'
        with self.assertRaises(ValueError): self.val()
    def test_basic_auth_rejected(self):
        self.raw['deployment']['access']='basic'
        with self.assertRaises(ValueError): self.val()
    def test_unknown_field(self):
        self.raw['deployment']['upstream']='169.254.169.254'
        with self.assertRaises(ValueError): self.val()
    def test_command_shell_string(self):
        self.raw['deployment']['command']='npm start'
        with self.assertRaises(ValueError): self.val()
    def test_ttl_too_long(self):
        self.raw['deployment']['ttl_minutes']=10081
        with self.assertRaises(ValueError): self.val()
    def test_canonical_worktree(self):
        root=self.home/'worktrees/demo/task'; root.mkdir(parents=True)
        self.assertEqual(c.validate_manifest(self.raw,root,['demo'])['root'],str(root))
    def test_nested_worktree_rejected(self):
        root=self.home/'worktrees/demo/task/extra'; root.mkdir(parents=True)
        with self.assertRaises(ValueError): c.validate_manifest(self.raw,root,['demo'])
    def test_the_private_viewer_name_is_reserved_on_dev(self):
        # The private viewer name dev.example.com resolves to dev's tailnet address only; no preview may claim it.
        self.assertEqual(c.VIEWER_NAME,'dev.example.com')
        self.raw['deployment']['hostname']=c.VIEWER_NAME
        with self.assertRaisesRegex(ValueError,'reserved for the private OM Browser viewer'): self.val()
        for other in ('browsers.dev.example.com','browser-1.dev.example.com','my-browser.dev.example.com'):
            self.raw['deployment']['hostname']=other
            self.assertEqual(self.val()['hostname'],other)
    def test_atomic_file(self):
        p=self.home/'test/file'; c.atomic(p,'one',0o600); c.atomic(p,'two',0o600)
        self.assertEqual(p.read_text(),'two'); self.assertEqual(p.stat().st_mode&0o777,0o600)
    def test_shared_slice_no_per_agent_quota(self):
        ps=c.sandbox_props({'repos':['demo'],'writable_profiles':['.cache']},'demo')
        self.assertIn('NoNewPrivileges=yes',ps)
        self.assertFalse(any('CPUQuota' in p or 'MemoryMax' in p for p in ps))
    def test_policy_hide_ssh(self):
        ps=c.sandbox_props({'repos':['demo'],'writable_profiles':['.cache']},'demo')
        self.assertTrue(any('InaccessiblePaths=' in p and '.ssh' in p for p in ps))


class OwnerPrivilegeDropTests(unittest.TestCase):
    """Mocked. `sudo om-kit update` runs as root, but GitHub authentication and the
    owner's tools live in j3w1's environment. A root `git fetch` finds neither the
    credential helper nor gh's token and prompts for a password GitHub no longer
    accepts over HTTPS."""

    def as_root(self, cmd):
        with patch.object(c.os,'geteuid',return_value=0):
            return c.as_owner(cmd)

    def test_unprivileged_caller_is_untouched(self):
        with patch.object(c.os,'geteuid',return_value=1000):
            self.assertEqual(c.as_owner(['git','fetch']),['git','fetch'])

    def test_root_drops_to_the_owner_without_new_privileges(self):
        # #62 F-1: workers can plant git hooks, fsmonitor and filters in config the owner's git
        # reads; whatever runs here must never reach sudo.
        got=self.as_root(['git','fetch'])
        # #62 review B-1: first a private mount namespace hiding the owner's user manager, the bus and ~/.ssh.
        self.assertEqual(got[:9],['/usr/bin/unshare','--mount','--pid','--fork','--mount-proc',
                                  '--kill-child','--propagation','private','--'])
        self.assertEqual(got[9:11],['/usr/bin/bash','-c'])
        self.assertEqual(got[12:14],['om-as-owner','/home/j3w1/.ssh'])
        for hidden in ('/run/user','/run/dbus'):
            self.assertIn(hidden,got[11])
        i=got.index('/usr/bin/setpriv')
        self.assertEqual(got[i:i+8],['/usr/bin/setpriv','--no-new-privs','--reuid=j3w1','--regid=j3w1','--init-groups',
                                    '--inh-caps=-all','--ambient-caps=-all','--'])
        self.assertIn('USER=j3w1',got)
        self.assertIn('LOGNAME=j3w1',got)
        self.assertEqual(got[-2:],['git','fetch'])
        self.assertNotIn('runuser',got)

    def test_the_owner_side_command_never_holds_the_terminal(self):
        # #62 review m-3: stdin is /dev/null, and a terminal stdout or stderr reaches the command only as a pipe.
        import os,pty,subprocess,tempfile,pathlib
        with tempfile.TemporaryDirectory() as d:
            d=pathlib.Path(d)
            script=c.HIDE_SCRIPT.replace('/usr/bin/mount','true')
            probe=['/usr/bin/sh','-c','for f in 0 1 2; do [ -t $f ] && echo "$f:tty" || echo "$f:notty"; done; '
                   '[ "$(cut -d" " -f6 /proc/$$/stat)" = "%d" ] && echo samesession || echo ownsession; exit 7' % os.getsid(0)]
            master,slave=pty.openpty()
            try:
                p=subprocess.run(['/usr/bin/bash','-c',script,'t',str(d/'ssh'),*probe],stdin=slave,stdout=slave,stderr=slave)
                os.close(slave); slave=None
                out=b''
                while True:
                    try:
                        chunk=os.read(master,4096)
                    except OSError:
                        break
                    if not chunk: break
                    out+=chunk
            finally:
                os.close(master)
                if slave is not None: os.close(slave)
            self.assertEqual(p.returncode,7,'the command\'s own status survives the pipe')
            self.assertEqual(sorted(out.decode().split()),['0:notty','1:notty','2:notty','ownsession'])
            p=subprocess.run(['/usr/bin/bash','-c',script,'t',str(d/'ssh'),*probe],capture_output=True,text=True,
                             stdin=subprocess.DEVNULL)
            self.assertEqual((p.returncode,p.stdout.split()),(7,['0:notty','1:notty','2:notty','ownsession']))

    def test_the_hiding_script_hides_and_fails_closed(self):
        # The script itself, run unprivileged with a fake mount: each existing folder is mounted over, a
        # failed mount stops before the command, and the command runs with its own arguments.
        import subprocess,tempfile,pathlib
        with tempfile.TemporaryDirectory() as d:
            d=pathlib.Path(d); log=d/'log'; ssh=d/'ssh'; ssh.mkdir()
            for rc,expect in ((0,'ran x y'),(1,None)):
                script=c.HIDE_SCRIPT.replace('/usr/bin/mount','f() { echo mount "$*" >>'+str(log)+'; return '+str(rc)+'; }; f')
                p=subprocess.run(['/usr/bin/bash','-c',script,'t',str(ssh),'/usr/bin/sh','-c','echo ran "$@"','s','x','y'],
                                 capture_output=True,text=True)
                self.assertEqual(p.stdout.strip() or None,expect)
                self.assertIn(str(ssh) if rc==0 else 'mount',log.read_text())
                if rc == 0:
                    self.assertIn('newinstance,ptmxmode=0666,mode=0600,nosuid,noexec om-pts /dev/pts', log.read_text())
                    self.assertIn('--bind /dev/null /dev/tty', log.read_text())

    def test_owner_environment_carries_credentials_and_tools(self):
        """gh reads its token under XDG_CONFIG_HOME; the agent CLIs live on the owner's
        PATH, not root's."""
        got=self.as_root(['claude','--version'])
        self.assertIn('HOME=/home/j3w1',got)
        self.assertIn('XDG_CONFIG_HOME=/home/j3w1/.config',got)
        path=[x for x in got if x.startswith('PATH=')][0]
        self.assertIn('/home/j3w1/.local/bin',path)
        self.assertIn('/home/j3w1/.npm-global/bin',path)

    def test_pull_runs_git_as_the_owner_and_never_prompts(self):
        src=(ROOT/'kit/lib/om_install.py').read_text()
        self.assertIn("git=as_owner(['env','GIT_TERMINAL_PROMPT=0','git','-C',str(root)])",src)

    def test_toolchain_probes_run_as_the_owner(self):
        import om_toolchain as tc

        owner_command = ['/fixture/as-owner']
        for tool, settings in (('claude', []), ('agy', ['AGY_CLI_DISABLE_AUTO_UPDATE=true'])):
            with self.subTest(tool=tool), \
                 patch.object(tc, '_metadata', return_value=tc.seen('1.2.3', 'fixture')), \
                 patch.object(tc, '_restricted', return_value=False), \
                 patch.object(tc, 'as_owner', return_value=owner_command) as as_owner, \
                 patch.object(tc, 'capture', return_value=(0, '1.2.3')) as capture:
                self.assertEqual(tc.observe(tool, execute=True), tc.seen('1.2.3', 'executable'))
                as_owner.assert_called_once_with(['/usr/bin/env', 'PATH=' + tc.ROOT_PATH,
                                                  *settings, str(tc.LAUNCHERS[tool]), '--version'])
                capture.assert_called_once_with(owner_command, timeout=20)

        # Oh My Zsh ancestry uses owner git.
        src=(ROOT/'kit/lib/om_toolchain.py').read_text()
        self.assertIn("capture(as_owner([*args, reviewed, installed])",src)

    def test_no_git_command_is_executed_without_dropping_privilege(self):
        """Executing git as root reintroduces the credential prompt. Checks call sites,
        not list literals: the command may be built anywhere, but run()/capture() of a
        git argv must always go through as_owner."""
        for rel in ('kit/lib/om_install.py','kit/lib/om_toolchain.py'):
            for line in (ROOT/rel).read_text().splitlines():
                s=line.strip()
                if s.startswith('#') or 'as_owner' in s: continue
                if ('run(' in s or 'capture(' in s) and "['git'" in s:
                    self.fail(rel+' executes a literal git argv without as_owner: '+s)


class ProfileTests(unittest.TestCase):
    """The role table and host declarations must agree."""

    def test_every_role_has_a_host_a_spec_and_a_profile(self):
        self.assertEqual(c.ROLES, ('dev', 'edge'))
        for role in c.ROLES:
            self.assertEqual(c.PROFILE[role]['hostname'], c.HOSTS[role])
            self.assertIn(role, c.ROLE_SPEC)
        self.assertEqual(set(c.ROLE_SPEC), set(c.ROLES))
        with patch.object(c.socket, 'gethostname', return_value='unknown'):
            self.assertIsNone(c.role_of_host())


class SharedHelpersTests(unittest.TestCase):
    """Regression tests for shared low-level and preservation helpers in om_core."""

    def test_sd_notify_handles_unset_filesystem_and_abstract_sockets(self):
        import socket as sock_mod

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('NOTIFY_SOCKET', None)
            self.assertFalse(c.sd_notify('READY=1'))

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, 'notify.sock')
            with sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_DGRAM) as receiver:
                receiver.bind(sock_path)
                receiver.settimeout(2.0)
                with patch.dict(os.environ, {'NOTIFY_SOCKET': sock_path}):
                    self.assertTrue(c.sd_notify('READY=1\nSTATUS=ok'))
                self.assertEqual(receiver.recv(1024), b'READY=1\nSTATUS=ok')

        abstract_name = f'om-core-sd-notify-test-{os.getpid()}'
        with sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_DGRAM) as receiver:
            receiver.bind('\0' + abstract_name)
            receiver.settimeout(2.0)
            with patch.dict(os.environ, {'NOTIFY_SOCKET': '@' + abstract_name}):
                self.assertTrue(c.sd_notify('STOPPING=1'))
            self.assertEqual(receiver.recv(1024), b'STOPPING=1')

    def test_fsync_directory_syncs_real_dir_and_rejects_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            c.fsync_directory(root)
            regular = root / 'file.txt'
            regular.write_text('x')
            with self.assertRaises(NotADirectoryError):
                c.fsync_directory(regular)

    def test_read_regular_file_enforces_type_symlink_and_size_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'ok.txt').write_bytes(b'hello')
            (root / 'exact.txt').write_bytes(b'12345')
            (root / 'big.txt').write_bytes(b'123456')
            (root / 'link.txt').symlink_to(root / 'ok.txt')
            (root / 'subdir').mkdir()
            fifo = root / 'pipe'
            os.mkfifo(fifo)

            dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                self.assertEqual(c.read_regular_file(dir_fd, 'ok.txt', 10), (b'hello', None))
                self.assertEqual(c.read_regular_file(dir_fd, 'exact.txt', 5), (b'12345', None))
                self.assertEqual(c.read_regular_file(dir_fd, 'big.txt', 5), (None, 'oversized'))
                self.assertEqual(c.read_regular_file(dir_fd, 'link.txt', 10), (None, 'symlink'))
                self.assertEqual(c.read_regular_file(dir_fd, 'subdir', 10), (None, 'not_regular'))
                self.assertEqual(
                    c.read_regular_file(dir_fd, 'subdir', 10, not_regular_error='not a regular file'),
                    (None, 'not a regular file'),
                )
                self.assertEqual(c.read_regular_file(dir_fd, 'pipe', 10), (None, 'not_regular'))
                self.assertEqual(
                    c.read_regular_file(dir_fd, 'pipe', 10, not_regular_error='not a regular file'),
                    (None, 'not a regular file'),
                )
                self.assertEqual(c.read_regular_file(dir_fd, 'missing.txt', 10), (None, 'unreadable'))
            finally:
                os.close(dir_fd)

    def test_one_unread_deadline_from_creation_including_milliseconds(self):
        now = 1_790_000_000
        self.assertEqual(c.unread_mail_age([{'created_at': now - 899}], now), (14, False))
        self.assertEqual(c.unread_mail_age([{'at': 'bad'}, {'createdAt': (now - 900) * 1000}], now), (15, True))
        self.assertEqual(c.unread_mail_age([{'created_at': now + 10}], now), (0, False))
        self.assertEqual(c.unread_mail_age([{}], now), (None, False))

    def test_parse_mail_timestamp_handles_seconds_millis_iso_and_invalid(self):
        self.assertEqual(c.parse_mail_timestamp(1_700_000_000), 1_700_000_000.0)
        self.assertEqual(c.parse_mail_timestamp(1_700_000_000.5), 1_700_000_000.5)
        self.assertEqual(c.parse_mail_timestamp(1_700_000_000_000), 1_700_000_000.0)
        expected = datetime.datetime(2026, 9, 27, 9, 27, 29, tzinfo=datetime.timezone.utc).timestamp()
        self.assertEqual(c.parse_mail_timestamp('2026-09-27T09:27:29Z'), expected)
        self.assertEqual(c.parse_mail_timestamp('  2026-09-27T09:27:29+00:00  '), expected)
        for bad in (None, '', '   ', 'not-a-timestamp', 0, -5, -1_700_000_000_000, [], {}):
            self.assertIsNone(c.parse_mail_timestamp(bad), bad)


class PreserveHelpersTests(unittest.TestCase):
    """Dedicated regression tests for every merged stateless preserve helper."""

    class _Refused(ValueError):
        pass

    def test_preserve_destroy_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            self.assertFalse(c.preserve_destroy_transport(folder))
            (folder / 'transport.key').write_text('key')
            (folder / 'transport.json').write_text('{}')
            (folder / 'keep.txt').write_text('stay')
            self.assertTrue(c.preserve_destroy_transport(folder))
            self.assertFalse((folder / 'transport.key').exists())
            self.assertFalse((folder / 'transport.json').exists())
            self.assertTrue((folder / 'keep.txt').exists())
            # Partial pair still returns True and cleans remaining file.
            (folder / 'transport.json').write_text('{}')
            self.assertTrue(c.preserve_destroy_transport(folder))
            self.assertFalse((folder / 'transport.json').exists())
            self.assertFalse(c.preserve_destroy_transport(folder))

    def test_preserve_root_dir_creates_tightens_and_refuses_symlinks_or_other_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target = root / 'nested/state'
            got = c.preserve_root_dir(target, refused_cls=self._Refused)
            self.assertEqual(got, target)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)

            os.chmod(target, 0o755)
            c.preserve_root_dir(target, refused_cls=self._Refused)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)

            link = root / 'link-dir'
            link.symlink_to(target)
            with self.assertRaisesRegex(self._Refused, 'is not a folder owned by this account; nothing was changed'):
                c.preserve_root_dir(link, refused_cls=self._Refused)

            with patch.object(c.os, 'geteuid', return_value=os.geteuid() + 1):
                with self.assertRaisesRegex(self._Refused, 'is not a folder owned by this account; nothing was changed'):
                    c.preserve_root_dir(target, refused_cls=self._Refused)

    def test_preserve_open_import_accepts_regular_nonempty_and_refuses_symlink_empty_dir_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            payload = root / 'backup.age'
            payload.write_bytes(b'encrypted')
            fd = c.preserve_open_import(payload, refused_cls=self._Refused)
            try:
                self.assertEqual(os.read(fd, 32), b'encrypted')
            finally:
                os.close(fd)

            link = root / 'backup-link.age'
            link.symlink_to(payload)
            with self.assertRaisesRegex(self._Refused, 'cannot be read.*a link is never followed'):
                c.preserve_open_import(link, refused_cls=self._Refused)

            with self.assertRaisesRegex(self._Refused, 'cannot be read.*a link is never followed'):
                c.preserve_open_import(root / 'absent.age', refused_cls=self._Refused)

            empty = root / 'empty.age'
            empty.write_bytes(b'')
            with self.assertRaisesRegex(self._Refused, 'is not a file a backup re-encrypted on your workstation could be'):
                c.preserve_open_import(empty, refused_cls=self._Refused)

            subdir = root / 'dir.age'
            subdir.mkdir()
            with self.assertRaisesRegex(self._Refused, 'is not a file a backup re-encrypted on your workstation could be'):
                c.preserve_open_import(subdir, refused_cls=self._Refused)

    def test_preserve_tool_env_and_om_version(self):
        env1 = c.preserve_tool_env()
        self.assertEqual(env1, {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        env1['EXTRA'] = 'mutated'
        self.assertEqual(c.preserve_tool_env(), {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})

        import om_kit
        with patch.object(om_kit, 'installed_release', return_value={'version': '9.8.7'}):
            self.assertEqual(c.preserve_om_version(), '9.8.7')
        with patch.object(om_kit, 'installed_release', return_value={}):
            self.assertIsNone(c.preserve_om_version())

    def test_preserve_state_settings_success_and_refusal(self):
        import om_hermes_paths as hp

        with patch.object(hp, 'read_settings', return_value={'state_repo': 'j3w1/state'}):
            self.assertEqual(c.preserve_state_settings(refused_cls=self._Refused), {'state_repo': 'j3w1/state'})
        with patch.object(hp, 'read_settings', side_effect=OSError('boom')):
            with self.assertRaisesRegex(self._Refused, r'cannot be read \(OSError\); nothing was changed\.'):
                c.preserve_state_settings(refused_cls=self._Refused)
        with patch.object(hp, 'read_settings', side_effect=ValueError('bad json')):
            with self.assertRaisesRegex(self._Refused, r'cannot be read \(ValueError\); nothing was changed\.'):
                c.preserve_state_settings(refused_cls=self._Refused)

    def test_preserve_room_line_both_labels_and_edge_cases(self):
        fmt = lambda n: f'{n}B'
        room = {'total': 100, 'cap': 1000, 'reserve': 200, 'hermes': 100, 'allowed': 800}
        self.assertEqual(
            c.preserve_room_line(room, fmt, label='browser backups'),
            '  LFS storage        100B used of lfs_cap_bytes 1000B; 200B kept for OM Hermes '
            '(twice its 100B payload); 700B left for browser backups',
        )
        self.assertEqual(
            c.preserve_room_line(room, fmt, label='backups'),
            '  LFS storage        100B used of lfs_cap_bytes 1000B; 200B kept for OM Hermes '
            '(twice its 100B payload); 700B left for backups',
        )
        unconfigured = {'total': 900, 'cap': None, 'reserve': 256, 'hermes': 0, 'allowed': None}
        self.assertEqual(
            c.preserve_room_line(unconfigured, fmt, label='backups'),
            '  LFS storage        900B used of lfs_cap_bytes not set; 256B kept for OM Hermes '
            '(it has published nothing yet)',
        )
        over = {'total': 900, 'cap': 1000, 'reserve': 256, 'hermes': 0, 'allowed': 744}
        self.assertIn('; 0B left for backups', c.preserve_room_line(over, fmt, label='backups'))

    def test_preserve_headroom_counts_whole_backups_after_shared_usage_and_reserve(self):
        # 475 browser bytes and 100 Hermes bytes used, plus a separate 200-byte reserve.
        room = dict(cap=1100, reserve=200, allowed=900, hermes=100, total=475 + 100)
        for size, fits, words in (
            (100, 3, 'about 3 more browser backups of the last size (100B) fit'),
            (200, 1, '1 more browser backup of the last size (200B) fits'),
            (326, 0, 'no more browser backups of the last size (326B) fit'),
        ):
            with self.subTest(size=size):
                self.assertEqual(c.preserve_headroom(room, size), fits)
                self.assertEqual(c.preserve_headroom_text(room, size, lambda n: f'{n}B',
                                                          label='browser backups', singular='browser backup'), words)
        over = dict(room, total=901)
        self.assertEqual(c.preserve_headroom(over, 100), 0)
        self.assertEqual(c.preserve_headroom_text(over, 100, str), 'no more backups of the last size (100) fit')

    def test_preserve_headroom_unknown_without_a_cap_or_a_positive_integer_size(self):
        for size in (None, 0, -1, True, '20', 2.5):
            with self.subTest(size=size):
                room = dict(allowed=900, total=500)
                self.assertIsNone(c.preserve_headroom(room, size))
                self.assertEqual(c.preserve_headroom_text(room, size, str), 'unknown (no prior backup size yet)')
        for size in (None, 100):
            self.assertIsNone(c.preserve_headroom({'allowed': None}, size))
            self.assertEqual(c.preserve_headroom_text({'allowed': None}, size, str),
                             'unknown (lfs_cap_bytes is not set)')

    def test_preserve_read_transport_path_identity_missing_unreadable_malformed_and_expired(self):
        recipient = 'age1' + 'q' * 58
        secret = 'AGE-SECRET-KEY-1' + 'Q' * 58
        ttl = 24 * 3600

        def read_small(path):
            return path.read_bytes()

        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            destroyed = []

            def destroy():
                destroyed.append(True)
                return c.preserve_destroy_transport(folder)

            # 1. Missing: refuses without calling destroy.
            with self.assertRaises(self._Refused) as err:
                c.preserve_read_transport(
                    folder, read_bytes=read_small, destroy=destroy,
                    prepare_cmd='sudo prep', action_phrase='re-encrypt the backup',
                    again_phrase='re-encrypt', ttl=ttl, refused_cls=self._Refused,
                )
            self.assertEqual(
                str(err.exception),
                'No transport key is prepared: run sudo prep, then re-encrypt the backup on your workstation to the '
                'recipient it prints.',
            )
            self.assertEqual(destroyed, [])

            # 2. Valid key in path mode and identity mode.
            now = int(time.time())
            (folder / 'transport.json').write_text(
                f'{{"schema": 1, "recipient": "{recipient}", "created": {now}}}\n'
            )
            (folder / 'transport.key').write_text(f'# comment\n{secret}\n')
            as_path = c.preserve_read_transport(
                folder, read_bytes=read_small, destroy=destroy,
                prepare_cmd='sudo prep', action_phrase='re-encrypt the backup',
                again_phrase='re-encrypt', ttl=ttl, refused_cls=self._Refused,
            )
            self.assertEqual(as_path, {'recipient': recipient, 'path': folder / 'transport.key', 'created': now})

            as_identity = c.preserve_read_transport(
                folder, read_bytes=read_small, destroy=destroy,
                prepare_cmd='sudo hermes-prep', action_phrase='export',
                ttl=ttl, refused_cls=self._Refused, return_identity=True,
            )
            self.assertEqual(as_identity, {'recipient': recipient, 'identity': secret, 'created': now})
            self.assertEqual(destroyed, [])

            # 3. Unreadable JSON destroys key and refuses with exact wording.
            (folder / 'transport.json').write_text('{not-json')
            with self.assertRaises(self._Refused) as err:
                c.preserve_read_transport(
                    folder, read_bytes=read_small, destroy=destroy,
                    prepare_cmd='sudo prep', action_phrase='re-encrypt the backup',
                    again_phrase='re-encrypt', ttl=ttl, refused_cls=self._Refused,
                )
            self.assertEqual(
                str(err.exception),
                'The transport key was unreadable and is destroyed; prepare a new one and re-encrypt again.',
            )
            self.assertEqual(len(destroyed), 1)
            self.assertFalse((folder / 'transport.key').exists())

            # 4. Expired or malformed cases destroy key and refuse with exact wording.
            cases = (
                ('expired', {'schema': 1, 'recipient': recipient, 'created': now - ttl - 60}, f'{secret}\n'),
                ('future', {'schema': 1, 'recipient': recipient, 'created': now + 600}, f'{secret}\n'),
                ('bad-recipient', {'schema': 1, 'recipient': 'not-age', 'created': now}, f'{secret}\n'),
                ('bad-secret', {'schema': 1, 'recipient': recipient, 'created': now}, '# no key line\n'),
                ('bool-created', {'schema': 1, 'recipient': recipient, 'created': True}, f'{secret}\n'),
            )
            import json as _json
            for label, meta, key_text in cases:
                with self.subTest(case=label):
                    before = len(destroyed)
                    (folder / 'transport.json').write_text(_json.dumps(meta))
                    (folder / 'transport.key').write_text(key_text)
                    with self.assertRaises(self._Refused) as err:
                        c.preserve_read_transport(
                            folder, read_bytes=read_small, destroy=destroy,
                            prepare_cmd='sudo hermes-prep', action_phrase='export',
                            ttl=ttl, refused_cls=self._Refused, return_identity=True,
                        )
                    self.assertEqual(
                        str(err.exception),
                        'The transport key is expired or malformed and is destroyed; prepare a new one '
                        '(sudo hermes-prep) and export again.',
                    )
                    self.assertEqual(len(destroyed), before + 1)
                    self.assertFalse((folder / 'transport.key').exists())
                    self.assertFalse((folder / 'transport.json').exists())

    def test_no_top_level_om_hermes_paths_import_outside_hermes(self):
        import ast
        for rel in ('kit/lib/om_core.py', 'kit/lib/om_browser_preserve.py', 'kit/lib/om_pm_preserve.py'):
            tree = ast.parse((ROOT / rel).read_text())
            for node in tree.body:
                if isinstance(node, ast.Import):
                    self.assertNotIn('om_hermes_paths', [a.name for a in node.names], rel)
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, 'om_hermes_paths', rel)


if __name__ == '__main__':
    unittest.main()
