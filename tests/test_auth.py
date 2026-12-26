"""Provider logins and the Neon wrappers."""
import pathlib
import os
import tempfile
import unittest
from unittest.mock import patch

import support
from support import ROOT
import ce_auth as auth
from ce_dev.model import Refused


class AuthTests(unittest.TestCase):
    def setUp(self):self.t=tempfile.TemporaryDirectory();self.path=pathlib.Path(self.t.name)/'account.env';self.value='test_only_fake_key_'+'x'*24
    def tearDown(self):self.t.cleanup()
    def write(self,text,mode=0o600):self.path.write_text(text);self.path.chmod(mode)
    def test_load_nonexecuting_assignment(self):self.write('export NEON_API_KEY='+self.value);self.assertEqual(auth.load_neon(self.path),self.value)
    def test_reject_shell_command(self):
        self.write('export NEON_API_KEY=$(echo bad)')
        with self.assertRaises(ValueError):auth.load_neon(self.path)
    def test_reject_extra_assignment(self):
        self.write('export NEON_API_KEY='+self.value+'\nX=1')
        with self.assertRaises(ValueError):auth.load_neon(self.path)
    def test_reject_world_readable_credential(self):
        self.write('export NEON_API_KEY='+self.value,0o644)
        with self.assertRaises(ValueError):auth.load_neon(self.path)
    def test_reject_symlink(self):
        self.write('export NEON_API_KEY='+self.value);l=self.path.with_name('link');l.symlink_to(self.path)
        with self.assertRaises(ValueError):auth.load_neon(l)
    def test_bounded_read_rejects_growth_after_fstat(self):
        self.write('NEON_API_KEY='+self.value)
        real_fstat = os.fstat
        def grow(fd):
            info = real_fstat(fd)
            with self.path.open('a') as stream:
                stream.write('x' * auth.MAX_AUTH_FILE)
            return info
        with patch.object(auth.os, 'fstat', side_effect=grow), self.assertRaisesRegex(ValueError, 'too large'):
            auth.load_neon(self.path)
    def test_short_reads_cannot_hide_an_extra_assignment(self):
        self.write('NEON_API_KEY='+self.value+'\nOTHER=1')
        real_read = os.read
        with patch.object(auth.os, 'read', side_effect=lambda fd, count: real_read(fd, min(count, 7))), \
             self.assertRaisesRegex(ValueError, 'exactly one'):
            auth.load_neon(self.path)
    def test_invalid_encoding_does_not_relay_file_contents(self):
        self.path.write_bytes(('NEON_API_KEY='+self.value).encode()+b'\xff');self.path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'UTF-8') as error:
            auth.load_neon(self.path)
        self.assertNotIn(self.value, str(error.exception))
    def test_validation_and_read_failures_close_every_descriptor(self):
        real_open, real_fstat = os.open, os.fstat
        for invalid in (True, False):
            self.write('NEON_API_KEY='+self.value, 0o644 if invalid else 0o600)
            opened = []
            def tracked_open(*args, **kwargs):
                fd = real_open(*args, **kwargs);opened.append(fd);return fd
            with patch.object(auth.os, 'open', side_effect=tracked_open), \
                 patch.object(auth.os, 'read', side_effect=PermissionError('synthetic denial')), \
                 self.assertRaises((ValueError, PermissionError)):
                auth.load_neon(self.path)
            for fd in opened:
                with self.assertRaises(OSError):real_fstat(fd)
    def test_absolute_neon_binary_prevents_recursive_wrapper(self):
        self.assertIn("cli=HOME/'.npm-global/bin/neon'",(ROOT/'kit/lib/ce_auth.py').read_text())
    def test_wrappers_no_literal_tokens(self):
        home=pathlib.Path(self.t.name);(home/'.local/bin').mkdir(parents=True)
        with patch.object(auth,'HOME',home):auth.install_wrappers()
        self.assertNotIn(self.value,(home/'.local/bin/neon').read_text());self.assertEqual((home/'.local/bin/neon').stat().st_mode&0o777,0o700)
    def test_v1_wrapper_migration_retired(self):
        # v2 no longer recognizes v1 wrapper content; anything unmanaged is refused untouched.
        home=pathlib.Path(self.t.name);bin_=home/'.local/bin';bin_.mkdir(parents=True)
        old='#!/bin/sh\n. ~/.config/neon/account.env\nexec neon "$@"\n';(bin_/'neon').write_text(old)
        with patch.object(auth,'HOME',home),self.assertRaises(ValueError):auth.install_wrappers()
        self.assertEqual((bin_/'neon').read_text(),old)
    def test_managed_wrapper_still_updatable(self):
        home=pathlib.Path(self.t.name);bin_=home/'.local/bin';bin_.mkdir(parents=True)
        (bin_/'neon').write_text('# Managed by omctl. superseded body\n')
        with patch.object(auth,'HOME',home):auth.install_wrappers()
        self.assertIn('neon_exec',(bin_/'neon').read_text())
    def test_owner_refusal_keeps_literal_and_is_exit_three_type(self):
        with patch.object(auth, 'require_host'), patch.object(auth, 'require_owner', side_effect=ValueError(
                'Run omctl auth as j3w1, not root and not through sudo.')), \
             self.assertRaisesRegex(Refused, 'Run omctl auth as j3w1'):
            auth.main(['neon-account'])
    def test_root_login_refuses_before_inspection_prompt_or_owner_command(self):
        with patch.object(auth, 'require_host'), patch('os.geteuid', return_value=0), \
             patch.object(auth, 'HOME', pathlib.Path(self.t.name)), \
             patch.object(auth, 'load_neon') as load, patch.object(auth, 'run') as run, \
             patch('getpass.getpass') as prompt:
            for provider in ('github', 'codex', 'vercel', 'doctl', 'neon-account', 'neon-org',
                             'neon-context', 'neon-wrappers', 'status'):
                with self.subTest(provider=provider), self.assertRaisesRegex(Refused, 'not root'):
                    auth.main([provider])
        load.assert_not_called();run.assert_not_called();prompt.assert_not_called()
    def test_root_neon_wrapper_refuses_before_loading_key_or_exec(self):
        with patch('os.geteuid', return_value=0), patch.object(auth, 'load_neon') as load, \
             patch.object(auth, 'HOME', pathlib.Path(self.t.name)), \
             patch.object(auth.os, 'execve') as execute, self.assertRaisesRegex(ValueError, 'not root'):
            auth.neon_exec('account', ['me'])
        load.assert_not_called();execute.assert_not_called()
    def test_owner_neon_wrapper_keeps_key_in_child_environment(self):
        home=pathlib.Path(self.t.name);key=home/'.config/neon/account.env';cli=home/'.npm-global/bin/neon'
        key.parent.mkdir(parents=True);key.write_text('NEON_API_KEY='+self.value);key.chmod(0o600)
        cli.parent.mkdir(parents=True);cli.touch()
        with support.owner_patches(auth), patch.object(auth, 'HOME', home), \
             patch.object(auth.os, 'execve') as execute:
            auth.neon_exec('account', ['me'])
        path,argv,env=execute.call_args.args
        self.assertEqual(path,cli);self.assertEqual(argv,[str(cli),'me'])
        self.assertEqual(env['NEON_API_KEY'],self.value);self.assertNotIn(self.value,repr(argv))
    def test_nnp_refusal_precedes_credential_inspection(self):
        with patch.object(auth, 'require_host'), patch.object(auth, 'require_owner'), \
             patch('ce_context.inspect', return_value={'no_new_privileges': 1}), \
             patch.object(auth, 'HOME', pathlib.Path(self.t.name)), \
             self.assertRaisesRegex(Refused, 'Credential configuration requires the owner shell. Exit the coding sandbox first.'):
            auth.main(['neon-account'])
        self.assertFalse((pathlib.Path(self.t.name) / '.config').exists())


if __name__ == '__main__':
    unittest.main()
