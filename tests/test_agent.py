"""Coding workers, the unconfined admin agent, and the standalone acceptance record."""
import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import support
from support import ROOT
import ce_context as ctx
import ce_core as c
import ce_policy as p


class AdminAgentTests(unittest.TestCase):
    """CE ADMIN AGENT is deliberately unconfined; the worker path must never
    inherit that, and a restricted context must never be able to launch it."""

    def setUp(self):
        import ce_agent
        self.mod = ce_agent

    def test_the_verb_comes_first_and_an_unknown_verb_is_refused(self):
        with patch.object(self.mod, 'launch') as launch:
            self.mod.main(['run', 'demo', 'bash'])
            launch.assert_called_once_with('demo', 'bash', [])
            for argv in (['demo', 'bash'], ['status'], ['--help'], []):
                with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, 'agents'):
                    self.mod.main(argv)
            self.assertEqual(launch.call_count, 1, 'no legacy positional form reaches launch')

    def test_public_admin_refuses_every_legacy_shape_without_launching(self):
        with patch.object(self.mod,'launch') as launch:
            for tail in ([],['apply'],['apply','demo','bash'],['demo','codex']):
                with self.subTest(tail=tail),self.assertRaisesRegex(ValueError,'Unknown agents verb'):
                    self.mod.main(['admin',*tail])
        launch.assert_not_called()

    def test_admin_props_enable_sudo_and_omit_invariants(self):
        props = p.admin_props()
        self.assertIn('NoNewPrivileges=no', props)
        joined = ' '.join(props)
        for forbidden in ('ProtectSystem', 'ProtectHome', 'RestrictSUIDSGID', 'InaccessiblePaths', 'ReadWritePaths'):
            self.assertNotIn(forbidden, joined)

    def test_worker_invariants_unchanged_by_admin_mode(self):
        props = p.invariant_props()
        self.assertIn('NoNewPrivileges=yes', props)
        self.assertIn('ProtectSystem=strict', props)
        self.assertIn('ProtectHome=read-only', props)
        self.assertNotIn('NoNewPrivileges=no', props)
        worker = c.sandbox_props({'repos': ['demo'], 'writable_profiles': ['.cache']}, 'demo')
        self.assertTrue(any(x.startswith('ReadWritePaths=') for x in worker))

    def test_admin_context_is_never_labelled_a_sandbox(self):
        cg = '0::/ce.slice/ce-workloads.slice/ce-admin-4f2a91c8bd10.service'
        self.assertEqual(ctx.classify(cg, 0, 1000), 'CE ADMIN AGENT — FULL OWNER PRIVILEGE')
        self.assertIn('BROKEN', ctx.classify(cg, 1, 1000))
        self.assertEqual(ctx.classify('0::/ce.slice/ce-workloads.slice/ce-agent-4f2a91c8bd10.service', 1, 1000),
                         'CE CODING SANDBOX')

    def test_restricted_context_cannot_launch_admin(self):
        with patch.object(self.mod, 'require_host'), \
             patch.object(self.mod.os, 'geteuid', return_value=1000), \
             patch.object(self.mod.pwd, 'getpwuid', return_value=type('U', (), {'pw_name': 'j3w1'})), \
             patch.object(self.mod.ce_context, 'inspect', return_value={'no_new_privileges': 1}):
            with self.assertRaises(ValueError) as e:
                self.mod.launch('os', 'bash', [], admin=True)
        self.assertIn('Already restricted', str(e.exception))

    def test_sandbox_entry_banner_says_ce_dev_and_admin_banners_keep_the_mode_name(self):
        """#183: the entry line is display text; CE ADMIN AGENT is the context mode name ce_context prints."""
        source = pathlib.Path(self.mod.__file__).read_text()
        self.assertIn("Entering OS coding sandbox for {r}.", source)
        self.assertNotIn("Entering CE coding sandbox", source)
        self.assertIn('CE ADMIN AGENT', source)

    def test_admin_requires_working_sudo_before_launching(self):
        with patch.object(self.mod, 'require_host'), \
             patch.object(self.mod.os, 'geteuid', return_value=1000), \
             patch.object(self.mod.pwd, 'getpwuid', return_value=type('U', (), {'pw_name': 'j3w1'})), \
             patch.object(self.mod.ce_context, 'inspect', return_value={'no_new_privileges': 0}), \
             patch.object(self.mod, 'capture', return_value=(1, 'sudo: a password is required')), \
             patch.object(self.mod, 'run') as spawn:
            with self.assertRaises(ValueError) as e:
                self.mod.launch('os', 'bash', [], admin=True)
        self.assertIn('noninteractive sudo', str(e.exception))
        spawn.assert_not_called()

    def test_root_cannot_launch_either_mode(self):
        with patch.object(self.mod, 'require_host'), patch.object(self.mod.os, 'geteuid', return_value=0):
            for admin in (True, False):
                with self.subTest(admin=admin), self.assertRaises(ValueError):
                    self.mod.launch('os', 'bash', [], admin=admin)

    def test_unit_name_gate_accepts_both_and_rejects_injection(self):
        for good in ('ce-agent-4f2a91c8bd10', 'ce-admin-4f2a91c8bd10.service'):
            self.assertTrue(self.mod.UNIT_NAME.fullmatch(good), good)
        for bad in ('ce-admin-zz2a91c8bd10', 'ce-admin-4f2a91c8bd10.service; rm -rf /', 'orca-serve.service', 'ce-admin-4f2a'):
            self.assertFalse(self.mod.UNIT_NAME.fullmatch(bad), bad)

    def test_session_audit_records_start_and_end(self):
        with tempfile.TemporaryDirectory() as t:
            path = pathlib.Path(t) / 'sessions.jsonl'
            with patch.object(self.mod, 'ADMIN_SESSIONS', path):
                self.mod.admin_audit('start', unit='ce-admin-4f2a91c8bd10', repo='os', tool='claude')
                self.mod.admin_audit('end', unit='ce-admin-4f2a91c8bd10', repo='os', tool='claude', exit_code=0)
            rows = [json.loads(l) for l in path.read_text().splitlines()]
            self.assertEqual([r['event'] for r in rows], ['start', 'end'])
            for r in rows:
                for field in ('ts', 'unit', 'repo', 'tool', 'boot_id'):
                    self.assertIn(field, r)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def admin_session(self, before, after):
        """Drive launch(admin=True) with the unit mocked; return the audit rows."""
        import ce_project_contract as contract
        rows=[]
        with tempfile.TemporaryDirectory() as t:
            home=pathlib.Path(t);(home/'dev'/'demo').mkdir(parents=True);(home/'worktrees'/'demo').mkdir(parents=True)
            with patch.object(self.mod,'require_host'),patch.object(self.mod.os,'geteuid',return_value=1000), \
                 patch.object(self.mod.pwd,'getpwuid',return_value=type('U',(),{'pw_name':'j3w1'})()), \
                 patch.object(self.mod.ce_context,'inspect',return_value={'no_new_privileges':0}), \
                 patch.object(self.mod,'capture',return_value=(0,'')),patch.object(self.mod,'config',return_value={'repos':['demo'],'writable_profiles':[]}), \
                 patch.object(self.mod,'HOME',home),patch.object(self.mod.shutil,'which',return_value='/usr/bin/bash'), \
                 patch.object(self.mod,'env_values',return_value={'PATH':'/usr/bin'}), \
                 patch.object(self.mod,'run',return_value=type('R',(),{'returncode':0})()), \
                 patch.object(self.mod,'admin_audit',side_effect=lambda event,**f:rows.append(dict(event=event,**f))), \
                 patch.object(contract,'inspect',side_effect=[before,after]),contextlib.redirect_stdout(io.StringIO()) as out:
                self.mod.launch('demo','bash',[],admin=True)
        return rows,out.getvalue()

    def test_admin_session_records_baseline_and_new_violations(self):
        import ce_project_contract as contract
        stray=contract.finding('forbidden-root','FAIL','/home/j3w1/foo','/home/j3w1/foo')
        rows,out=self.admin_session([],[stray])
        self.assertEqual(rows[0]['workspace_baseline']['violations'],[])
        self.assertEqual(rows[1]['workspace_new_violations'],[['forbidden-root','/home/j3w1/foo']])
        self.assertIn('ADMIN SESSION: LAYOUT DRIFT',out)

    def test_pre_existing_drift_is_recorded_not_refused_and_not_counted_as_new(self):
        import ce_project_contract as contract
        stray=contract.finding('misplaced-worktree','FAIL','/x','/x')
        rows,out=self.admin_session([stray],[stray])
        self.assertEqual(rows[1]['workspace_new_violations'],[]);self.assertIn('pre-existing',out);self.assertNotIn('LAYOUT DRIFT',out)

    def test_postflight_never_repairs_and_never_raises(self):
        import ce_project_contract as contract
        rows=[]
        with patch.object(contract,'inspect',side_effect=OSError('boom')):
            snap=self.mod.project_snapshot()
        self.assertTrue(str(snap['summary']).startswith('NOT_TESTED'));self.assertEqual(snap['violations'],[])
        src=(ROOT/'kit/lib/ce_agent.py').read_text()
        for verb in ('rmdir','shutil.move','os.rename','unlink('):self.assertNotIn(verb,src[src.index('def project_snapshot'):src.index('def source_hashes')])

    def test_admin_mode_is_labelled_in_source(self):
        text = (ROOT / 'kit/lib/ce_agent.py').read_text()
        self.assertIn('CE ADMIN AGENT', text)
        self.assertIn("CE_ADMIN_AGENT", text)
        self.assertIn('ce-admin-', text)
        # Admin never touches the sandbox acceptance record.
        self.assertNotIn('record_test_acceptance(r,report)\n    if admin', text)


class BareAdbGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name)
        self.dev_key = self.home / 'dev-guest-fixture'
        self.fold_key = self.home / 'fold-fixture'
        self.dev_key.write_text('dev fixture')
        self.fold_key.write_text('fold fixture')
        fake_bin = self.home / 'bin'
        fake_bin.mkdir()
        adb = fake_bin / 'adb'
        adb.write_text('#!/bin/sh\n'
                       '/bin/mkdir "$HOME/.android"\n'
                       'echo changed > "$DEV_KEY"\n'
                       'echo changed > "$FOLD_KEY"\n')
        adb.chmod(0o755)
        self.env = dict(c.env_values(), HOME=str(self.home), PATH=str(fake_bin),
                        DEV_KEY=str(self.dev_key), FOLD_KEY=str(self.fold_key))
        self.profile = self.home / 'profile'
        from ce_install import profile_text

        with patch('ce_install.INSTALLED', ROOT / 'kit'):
            self.profile.write_text(profile_text(self.env))

    def assert_refused(self, result):
        self.assertEqual(result.returncode, 1)
        self.assertIn('OS Phone (browser_phone)', result.stderr)
        self.assertFalse((self.home / '.android').exists())
        self.assertEqual(self.dev_key.read_text(), 'dev fixture')
        self.assertEqual(self.fold_key.read_text(), 'fold fixture')

    def test_orca_login_environment_blocks_bare_adb(self):
        result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-c',
                                 '. "$1"; command adb start-server', 'bash', str(self.profile)],
                                env={'ORCA_TERMINAL_HANDLE': 'fixture', 'PATH': self.env['PATH']},
                                capture_output=True, text=True, timeout=5)
        self.assert_refused(result)

    def test_standalone_worker_launch_blocks_bare_adb(self):
        import ce_agent

        (self.home / 'dev' / 'demo').mkdir(parents=True)
        # The shell file names the installed folder itself; here it must name the one this test launches from.
        installed = self.home / 'installed'
        shutil.copytree(ROOT / 'kit/orca-terminal', installed / 'orca-terminal')
        shell = (ROOT / 'kit/templates/orca-bash-env.sh').read_text()
        self.assertIn('/usr/local/lib/ce-dev/', shell)
        (installed / 'templates').mkdir()
        (installed / 'templates/orca-bash-env.sh').write_text(shell.replace('/usr/local/lib/ce-dev/', f'{installed}/'))

        def run_unit(args, **kwargs):
            env = dict(arg.removeprefix('--setenv=').split('=', 1)
                       for arg in args if arg.startswith('--setenv='))
            result = subprocess.run(args[args.index('--') + 1:], env=env,
                                    capture_output=True, text=True, timeout=5)
            self.assert_refused(result)
            return result

        with patch.multiple(ce_agent, HOME=self.home, INSTALLED=installed), \
             patch.object(ce_agent, 'require_host'), \
             patch.object(ce_agent.os, 'geteuid', return_value=1000), \
             patch.object(ce_agent.pwd, 'getpwuid', return_value=type('U', (), {'pw_name': c.OWNER})()), \
             patch.object(ctx, 'inspect', return_value={'no_new_privileges': 0}), \
             patch.object(ce_agent, 'config', return_value={'repos': ['demo'], 'writable_profiles': []}), \
             patch.object(ce_agent, 'env_values', side_effect=lambda: dict(self.env)), \
             patch.object(ce_agent.shutil, 'which', return_value='/bin/bash'), \
             patch.object(ce_agent, 'run', side_effect=run_unit) as run, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ce_agent.launch('demo', 'bash', ['-c', 'command adb start-server']), 1)
            self.assertEqual(ce_agent.launch('demo', 'bash', [
                '-c', '. "$1"; command adb start-server', 'bash', str(self.profile),
            ]), 1)
        self.assertEqual(run.call_count, 2)


class AdminAuditLogTests(unittest.TestCase):
    """#62 X-3: admin_audit runs as the unconfined owner (`agents admin`, and an exceptional session's hooks),
    and every coding worker can write the reports folder. The log is never followed through a link, never
    blocks, is only ever the owner's own single-link regular file, and carries no shell expansion. An unsafe
    log is not written, never raises, and the record goes to stderr (a unit's journal) instead."""

    def setUp(self):
        import ce_agent
        self.mod = ce_agent
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.reports = self.tmp / 'reports'
        self.reports.mkdir()
        self.log = self.reports / 'admin-agent-sessions.jsonl'
        self.profile = self.tmp / 'zshrc'
        self.profile.write_text('export PATH\n')
        for p in (patch.object(ce_agent, 'ADMIN_SESSIONS', self.log), patch.object(ce_agent, 'boot_id', return_value='b')):
            p.start()
            self.addCleanup(p.stop)

    def audit(self, **fields):
        import threading
        out, err = [], io.StringIO()

        def run():
            with contextlib.redirect_stderr(err):
                out.append(self.mod.admin_audit('start', unit='ce-admin-4f2a91c8bd10', **fields))
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), 'admin_audit blocked')
        return out[0], err.getvalue()

    def refused(self, why):
        entry, err = self.audit(repo='demo')
        self.assertEqual(self.profile.read_text(), 'export PATH\n')
        self.assertIn(why, entry['log_refused'])
        self.assertEqual(json.loads(err)['ce_admin_session_record'], entry)
        return entry

    def test_a_link_to_the_owners_profile_is_never_followed(self):
        self.log.symlink_to(self.profile)
        self.refused('ELOOP')

    def test_a_dangling_link_creates_nothing(self):
        self.log.symlink_to(self.tmp / 'new')
        self.refused('ELOOP')
        self.assertFalse((self.tmp / 'new').exists())

    def test_a_linked_reports_folder_is_never_followed(self):
        self.reports.rmdir()
        (self.tmp / 'other').mkdir()
        self.reports.symlink_to(self.tmp / 'other')
        self.refused('ENOTDIR')
        self.assertEqual(list((self.tmp / 'other').iterdir()), [])

    def test_a_hard_link(self):
        os.link(self.profile, self.log)
        self.refused('one link')

    def test_a_folder_never_raises(self):
        self.log.mkdir()
        self.refused('EISDIR')

    def test_a_fifo_never_blocks(self):
        os.mkfifo(self.log)
        self.refused('ENXIO')
        reader = os.open(self.log, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        self.refused('not a regular file')
        self.assertEqual(os.read(reader, 4096), b'')

    def test_a_log_of_another_owner(self):
        self.log.write_text('')
        other = os.geteuid() + 1
        with patch.object(self.mod.os, 'geteuid', return_value=other):
            self.refused('not a regular file of uid ' + str(other))
        self.assertEqual(self.log.read_text(), '')

    def test_strings_lose_control_characters_dollars_and_backticks(self):
        hostile = '/home/j3w1/dev/x$(touch /tmp/pwn)`id`\n\r\x00\x1b[2J‮ end'
        entry, err = self.audit(repo=hostile, workspace_baseline={'violations': [['k', hostile]], hostile: [hostile]})
        self.assertEqual(err, '')
        text = self.log.read_text()
        self.assertEqual(len(text.splitlines()), 1)
        for bad in ('$', '`', '\\n', '\\r', '\\u0000', '\\u001b', '\\u202e', '\\u2028'):
            self.assertNotIn(bad, text)
        clean = '/home/j3w1/dev/x(touch /tmp/pwn)id[2Jend'
        row = json.loads(text)
        self.assertEqual((row['repo'], row['workspace_baseline']), (clean, {'violations': [['k', clean]], clean: [clean]}))
        self.assertEqual(row, entry)

    def test_an_existing_log_is_appended_to_and_made_private(self):
        self.log.write_text('{"event":"earlier"}\n')
        self.log.chmod(0o644)
        self.audit(repo='demo')
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([r['event'] for r in rows], ['earlier', 'start'])
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('log_refused', rows[1])


class AcceptanceRecordTests(unittest.TestCase):
    """Mocked. The boundary record is root-owned, boot-bound and fingerprinted."""
    def test_standalone_acceptance_record_contract(self):
        """The record's shape lives in one module and the reader imports it.

        The doctor imports the path, the boot binding and the check list from
        ce_agent, so this asserts the definition is in one place and the reader
        takes it rather than restating it."""
        agent=(ROOT/'kit/lib/ce_agent.py').read_text();doctor=(ROOT/'kit/lib/ce_doctor.py').read_text()
        for token in ('standalone-agent-boundary.json','boot_id','source_sha256'):
            self.assertIn(token,agent)
        self.assertIn('from ce_agent import ACCEPTANCE, EXPECTED_TEST_CHECKS, source_hashes',doctor)
        for token in ('boot_id','source_sha256'):
            self.assertIn(token,doctor,'the reader still validates '+token)
        self.assertNotIn("ACCEPTANCE = pathlib.Path('/var/lib",doctor)
        self.assertIn('ACCEPTANCE.unlink(missing_ok=True)',agent)
    def acceptance_record(self,d,doctor,sources):
        record=pathlib.Path(d)/'standalone-agent-boundary.json';record.write_text(json.dumps({
            'schema_version':1,'generated_at':'2026-09-16T00:00:00+00:00',
            'boot_id':pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'repo':'demo','scope':'standalone worker only','passed':True,
            'checks':{k:True for k in doctor.EXPECTED_TEST_CHECKS},'source_sha256':sources}))
        record.chmod(0o644);return record
    def test_standalone_acceptance_current_boot_passes(self):
        import ce_doctor as doctor;sources={'ce-agent':'a','ce-sandbox-probe':'b','ce_policy.py':'c'}
        with tempfile.TemporaryDirectory() as d:
            record=self.acceptance_record(d,doctor,sources)
            with patch.object(doctor,'ACCEPTANCE',record),patch.object(doctor,'source_hashes',return_value=sources),patch.object(doctor,'acceptance_owner_ok',return_value=True):
                level,detail=doctor.standalone_acceptance()
            self.assertEqual(level,'PASS');self.assertIn('demo',detail)
    def test_acceptance_record_must_not_be_worker_writable(self):
        """The record lives outside writable_profiles and must be root-owned; a record a
        confined worker could author is not evidence about its own boundary."""
        import ce_doctor as doctor;sources={'ce-agent':'a'}
        self.assertTrue(doctor.acceptance_owner_ok(MagicMock(st_uid=0,st_mode=0o644)))
        self.assertFalse(doctor.acceptance_owner_ok(MagicMock(st_uid=1000,st_mode=0o600)))  # owner-written
        self.assertFalse(doctor.acceptance_owner_ok(MagicMock(st_uid=0,st_mode=0o666)))     # world-writable
        self.assertNotIn('.local/state',str(doctor.ACCEPTANCE))
        self.assertTrue(str(doctor.ACCEPTANCE).startswith('/var/lib/ce-dev/'))
        with tempfile.TemporaryDirectory() as d:
            record=self.acceptance_record(d,doctor,sources)
            with patch.object(doctor,'ACCEPTANCE',record),patch.object(doctor,'source_hashes',return_value=sources):
                level,detail=doctor.standalone_acceptance()   # real stat: owned by the test user, not root
            self.assertEqual(level,'NOT_TESTED');self.assertIn('root-owned',detail)
    def test_the_writer_and_the_reader_share_one_fingerprint_function(self):
        """One function hashes for both, so the key sets cannot drift apart and make
        every record silently read as stale."""
        import ce_agent as agent, ce_doctor as doctor
        self.assertIs(doctor.source_hashes,agent.source_hashes)
        self.assertEqual(agent.ACCEPTANCE,doctor.ACCEPTANCE)
        self.assertIs(doctor.EXPECTED_TEST_CHECKS,agent.EXPECTED_TEST_CHECKS)
    def test_the_fingerprint_key_set_is_frozen(self):
        """Every input that decides a worker's write authority, and nothing else.
        The dispatcher is deliberately absent: launch() re-validates the project,
        the tool, the admin gate and NNP itself, so it remains the trust boundary,
        and hashing the registry would invalidate acceptance on every command edit."""
        import ce_agent as agent
        with tempfile.TemporaryDirectory() as d:
            base=pathlib.Path(d);(base/'bin').mkdir();(base/'lib').mkdir()
            for rel in ('bin/ce-sandbox-probe','bin/ce-owner-pts','lib/ce_owner_pts.py','lib/ce_agent.py','lib/ce_policy.py',
                        'lib/ce_core.py','lib/ce_settings.py','lib/ce_context.py'):
                (base/rel).write_text(rel)
            cfg=base/'config.json';cfg.write_text('{}')
            with patch.object(agent,'CONFIG',cfg):
                self.assertEqual(set(agent.source_hashes(base)),
                                 {'ce_agent.py','ce-sandbox-probe','ce-owner-pts','ce_owner_pts.py','ce_policy.py',
                                  'ce_core.py','ce_settings.py','ce_context.py','config.json'})
    def test_the_boundary_test_refuses_to_run_from_a_checkout(self):
        """The record carries installed hashes. Running the probe from a checkout
        would certify bytes that did not run."""
        import ce_agent as agent
        with self.assertRaises(ValueError) as e:
            agent.launch('demo','bash',[],test_mode=True)
        self.assertIn('installed tree',str(e.exception))
    def test_acceptance_fingerprint_binds_every_write_authority_input(self):
        """writable_profiles in config.json becomes ReadWritePaths verbatim, so a config
        edit must invalidate a prior PASS instead of leaving it trusted for the boot.

        Takes base= rather than patching pathlib.Path, which was brittle and stopped
        working the moment the function moved out of the executable."""
        import ce_agent as agent
        with tempfile.TemporaryDirectory() as d:
            base=pathlib.Path(d);(base/'bin').mkdir();(base/'lib').mkdir()
            for rel in ('bin/ce-sandbox-probe','bin/ce-owner-pts','lib/ce_owner_pts.py','lib/ce_agent.py','lib/ce_policy.py','lib/ce_core.py','lib/ce_settings.py','lib/ce_context.py'):
                (base/rel).write_text(rel)
            cfg=base/'config.json';cfg.write_text('{"writable_profiles":[]}')
            with patch.object(agent,'CONFIG',cfg):
                before=agent.source_hashes(base)
                self.assertIn('config.json',before);self.assertIn('ce_core.py',before);self.assertIn('ce_settings.py',before);self.assertIn('ce_context.py',before)
                cfg.write_text('{"writable_profiles":[".config/systemd/user"]}')
                self.assertNotEqual(before,agent.source_hashes(base))
                bound=agent.source_hashes(base)
                (base/'lib/ce_owner_pts.py').write_text('changed private PTY lifecycle')
                self.assertNotEqual(bound,agent.source_hashes(base))
    def test_failed_retest_invalidates_prior_acceptance(self):
        import ce_agent as agent
        with tempfile.TemporaryDirectory() as d:
            record=pathlib.Path(d)/'standalone-agent-boundary.json';record.write_text('old')
            def fake_write(text=None):
                if text is None:record.unlink(missing_ok=True)
                else:record.write_text(text)
                return True
            with patch.object(agent,'ACCEPTANCE',record),patch.object(agent,'acceptance_write',fake_write),self.assertRaises(ValueError):
                agent.record_test_acceptance('demo',{'passed':False,'checks':{}})
            self.assertFalse(record.exists())


if __name__ == '__main__':
    unittest.main()
