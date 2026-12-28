"""Orca policy staging, activation and status."""
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import call, patch

import support
from support import ROOT, BUS_REFUSAL
import om_core as c
import om_orca as orca


class OrcaStagingTests(unittest.TestCase):
    """Staging writes policy and verifies it; only activate touches the service."""

    def setUp(self):
        self.t=tempfile.TemporaryDirectory()
        self.pending=pathlib.Path(self.t.name)/'orca-pending.json'
        self.q=patch.object(orca,'PENDING',self.pending);self.q.start()
        self.enterContext(patch.object(orca, 'workspace_roots', return_value=[]))  # never this machine's profile

        self.management_patch=patch.object(orca,'management',lambda:contextlib.nullcontext())
        self.management_patch.start();self.addCleanup(self.management_patch.stop)
        self.guard_patch=patch.object(orca,'lifecycle_guard')
        self.guard_patch.start();self.addCleanup(self.guard_patch.stop)
        self.contract_patch=patch('om_project_contract.enforce')
        self.contract_patch.start();self.addCleanup(self.contract_patch.stop)
        self.registry_lock_patch=patch.object(orca,'lock',lambda path:contextlib.nullcontext())
        self.registry_lock_patch.start();self.addCleanup(self.registry_lock_patch.stop)

    def tearDown(self):
        self.q.stop();self.t.cleanup()

    def clean_status(self):
        return {'service':{'ActiveState':'active'},'errors':[],'context':None,'inspected':True,
                'detail':'','pending_activation':None,'scope':'x'}

    def test_orca_unit_keeps_running_after_a_child_oom(self):
        service = orca._unit_template().split('[Service]\n', 1)[1].split('\n[', 1)[0]
        self.assertEqual([line for line in service.splitlines() if line.startswith('OOMPolicy=')],
                         ['OOMPolicy=continue'])
        self.assertFalse(any(line.startswith(('MemoryMax=', 'MemoryHigh=')) for line in service.splitlines()))

    def test_stage_writes_marker_and_never_touches_the_service(self):
        with patch.object(orca,'require_host'), \
             patch.object(orca,'write_policy',return_value='abc123'), \
             patch.object(orca,'capture',return_value=(0,'active')) as cap:
            gen=orca.stage()
        self.assertEqual(gen,'abc123')
        marker=json.loads(self.pending.read_text())
        self.assertEqual(marker['generation'],'abc123')
        self.assertIn('staged_at',marker);self.assertIn('boot_id',marker)
        self.assertEqual(self.pending.stat().st_mode&0o777,0o644)
        for call in cap.call_args_list:
            argv=call.args[0]
            self.assertFalse({'stop','restart','start'}.intersection(argv),argv)

    def test_status_reports_pending_activation(self):
        self.pending.write_text(json.dumps({'staged_at':'2026-09-16T00:00:00','generation':'abc123'}))
        with patch.object(orca,'capture',return_value=(0,'LoadState=loaded\nActiveState=active\nMainPID=0\nNoNewPrivileges=no')):
            st=orca.status()
        self.assertEqual(st['pending_activation']['generation'],'abc123')

    def test_status_without_marker_is_none(self):
        with patch.object(orca,'capture',return_value=(0,'LoadState=loaded\nActiveState=active\nMainPID=0')):
            self.assertIsNone(orca.status()['pending_activation'])

    def test_reconcile_still_refuses_while_orca_runs_and_points_at_stage(self):
        with patch.object(orca,'require_host'), \
             patch.object(orca,'config',return_value={'repos':['demo'],'writable_profiles':['.cache']}), \
             patch.object(orca,'capture',return_value=(0,'active')), \
             patch.object(orca,'write_policy') as wp:
            with self.assertRaises(ValueError) as e:orca.reconcile(apply=True)
        self.assertIn('stage apply',str(e.exception))
        wp.assert_not_called()

    def test_reconcile_clears_a_stale_marker(self):
        self.pending.write_text('{"generation":"old"}')
        with patch.object(orca,'require_host'), \
             patch.object(orca,'config',return_value={'repos':['demo'],'writable_profiles':['.cache']}), \
             patch.object(orca,'capture',return_value=(3,'inactive')), \
             patch.object(orca,'write_policy',return_value='new'):
            orca.reconcile(apply=True)
        self.assertFalse(self.pending.exists())

    def test_activate_without_staged_policy_touches_nothing(self):
        with patch.object(orca,'require_host'), patch.object(orca,'run') as r, patch.object(orca,'capture') as cap:
            rc=orca.main(['activate','apply'])
        self.assertEqual(rc,0);r.assert_not_called();cap.assert_not_called()

    def test_write_policy_rolls_back_when_verification_fails(self):
        import om_manage
        with tempfile.TemporaryDirectory() as d:
            unit=pathlib.Path(d)/'orca-serve.service';drop=pathlib.Path(d)/'orca-serve.service.d'
            unit.write_text('ORIGINAL')
            bad={'service':{},'errors':['User=MISSING'],'inspected':True,'detail':'','scope':'x'}
            with patch.object(orca,'UNIT',unit),patch.object(orca,'DROP',drop), \
                 patch.object(orca,'ROLLBACK',pathlib.Path(d)/'rollback'), \
                 patch.object(om_manage,'ROLLBACK',pathlib.Path(d)/'rollback'), \
                 patch.object(om_manage,'STATE',pathlib.Path(d)/'install-files.json'),patch.object(om_manage,'confirm'), \
                 patch.object(orca,'HOME',pathlib.Path(d)/'home'), \
                 patch.object(orca,'uidgid',return_value=(os.getuid(),os.getgid())), \
                 patch.object(orca,'config',return_value={'repos':['demo'],'writable_profiles':['.cache']}), \
                 patch.object(orca,'user_dir'),patch.object(orca,'confirm'), \
                 patch.object(orca.pathlib.Path,'is_file',return_value=True), \
                 patch.object(orca,'run'),patch.object(orca,'capture',return_value=(0,'')), \
                 patch.object(orca,'status',return_value=bad), \
                 patch.object(orca,'management',lambda:contextlib.nullcontext()),patch.object(orca,'lifecycle_guard'):
                with self.assertRaisesRegex(ValueError,'Trusted-owner policy rejected'):orca.write_policy()
            self.assertEqual(unit.read_text(),'ORIGINAL')
            self.assertFalse(self.pending.exists())


class OrcaStatusTests(unittest.TestCase):
    def setUp(self):
        # Nothing staged, in a marker of the test's own; never this machine's (#349).
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(orca, 'PENDING', pathlib.Path(folder.name) / 'orca-pending.json'))
        self.enterContext(patch.object(orca, 'workspace_roots', return_value=[]))  # never this machine's profile

    def test_the_host_marker_is_refused_to_a_mocked_test(self):
        with patch.object(orca, 'PENDING', support.ORCA_PENDING_GUARD), \
                self.assertRaisesRegex(AssertionError, 'host Orca pending marker /var/lib/om/orca-pending.json'):
            orca.pending()

    def test_unreadable_service_is_not_verified(self):
        with patch.object(orca,'capture',return_value=(1,BUS_REFUSAL)):st=orca.status()
        self.assertFalse(st['inspected']);self.assertEqual(st['errors'],[]);self.assertIn('systemctl show failed',st['detail'])
    def test_loaded_bad_properties_still_fail(self):
        with patch.object(orca,'capture',return_value=(0,'LoadState=loaded\nActiveState=inactive\nMainPID=0\nNoNewPrivileges=no')):st=orca.status()
        self.assertTrue(st['inspected']);self.assertTrue(st['errors'])
    def running(self, ctx, server=4242, init=None):
        props = 'LoadState=loaded\nActiveState=active\nMainPID=4242\nNoNewPrivileges=no'
        with patch.object(orca, 'capture', return_value=(0, props)), \
                patch.object(orca, 'orca_runtime_violations', return_value=[]), \
                patch('om_orca_update.server_pid', return_value=server), \
                patch('om_orca_update._exe_name', return_value=init), \
                patch('om_context.inspect', return_value={'euid':1000,**ctx}) as inspected, \
                patch.object(orca,'uidgid',return_value=(1000,1000)):
            self.inspected = inspected
            return orca.status()
    def test_the_server_under_the_namespace_init_is_what_is_inspected(self):
        # 4.3.32, R4332-10: under catatonit the NNP check reads Orca's own server process, and status names the init.
        st = self.running({'pid': 4243, 'no_new_privileges': 0}, server=4243, init='catatonit')
        self.assertEqual((st['errors'], st['namespace_init']), ([], 'catatonit'))
        self.inspected.assert_called_once_with(4243)
        st = self.running({'pid': 4242, 'no_new_privileges': 0})
        self.assertIsNone(st['namespace_init'])
        props = 'LoadState=loaded\nActiveState=active\nMainPID=4242\nNoNewPrivileges=no'
        with patch.object(orca, 'capture', return_value=(0, props)), \
                patch.object(orca, 'orca_runtime_violations', return_value=[]), \
                patch('om_orca_update.server_pid', side_effect=ValueError('cannot be inspected')), \
                patch('om_context.inspect', return_value={'pid': 4242, 'euid':1000, 'no_new_privileges': 0}), \
                patch.object(orca,'uidgid',return_value=(1000,1000)):
            st = orca.status()
        self.assertEqual((st['namespace_init'], st['namespace_problem']), ('unknown', 'cannot be inspected'),
                         'a confined observer never claims "none"')
        st.update(service={'ActiveState': 'active'}, inspected=True, errors=[], limitations=[],
                  pending_activation=None, workspace_roots=[])
        out = io.StringIO()
        # A mocked test never reads this machine: no host check, no administrator store (R4333-D-01).
        with patch.object(orca, 'status', return_value=st), patch.object(orca, 'require_host'), \
                patch.object(orca, 'maintenance_hold', return_value={'held': [], 'line': 'CE maintenance: none'}), \
                patch('sys.stdout', out):
            orca.main(['status'])
        self.assertIn('Process reaper: unknown (cannot be inspected)', out.getvalue())
        self.assertNotIn('none (', out.getvalue())
    def test_a_process_this_context_cannot_see_is_not_tested_never_a_failure(self):
        # OM Hermes's confined observer has its own PID namespace: Orca's /proc is not there.
        st = self.running({'pid': 4242, 'error': "FileNotFoundError: [Errno 2] No such file or directory: '/proc/4242/status'"})
        self.assertEqual(st['errors'], [])
        self.assertEqual(len(st['limitations']), 1)
        self.assertIn('NOT_TESTED', st['limitations'][0])
        self.assertIn('sudo omctl host orca status', st['limitations'][0])
    def test_old_live_runtime_is_pending_until_activation_and_failed_after_it(self):
        with patch.object(orca,'pending',return_value=None):
            self.assertTrue(self.running({'pid':4242,'no_new_privileges':1})['errors'])
        with patch.object(orca,'pending',return_value={'generation':'new'}):
            st=self.running({'pid':4242,'no_new_privileges':1})
        self.assertEqual(st['errors'],[])
        self.assertIn('ACTIVATION PENDING',st['limitations'][0])
        self.assertEqual(self.running({'pid':4242,'no_new_privileges':0})['errors'],[])
        self.assertIn(f'not {c.OWNER}',' '.join(self.running({'pid':4242,'no_new_privileges':0,'euid':0})['errors']))
    def test_lifecycle_gates_fail_closed_on_uninspectable(self):
        text=(ROOT/'kit/lib/om_orca.py').read_text()
        self.assertIn("Cannot verify trusted-owner policy: ",text)
        self.assertIn("Cannot verify Orca policy before start: ",text)

class OrcaActivationTests(unittest.TestCase):
    """Mocked. Any successful (re)start loads the on-disk policy, so the pending marker
    must not survive it — a stale marker makes the doctor report an activation that
    already happened."""

    def setUp(self):
        self.t=tempfile.TemporaryDirectory()
        self.pending=pathlib.Path(self.t.name)/'orca-pending.json'
        self.q=patch.object(orca,'PENDING',self.pending);self.q.start()
        self.gen=patch.object(orca,'GENERATION',pathlib.Path(self.t.name)/'orca-generation.json');self.gen.start()
        self.guard=patch.object(orca,'lifecycle_guard');self.guard.start()
        self.contract=patch('om_project_contract.enforce');self.contract.start()

    def tearDown(self):
        self.contract.stop();self.guard.stop();self.gen.stop();self.q.stop();self.t.cleanup()

    def clean(self):
        return {'service':{'ActiveState':'active'},'errors':[],'context':None,'inspected':True,
                'detail':'','pending_activation':None,'workspace_roots':[],'scope':'x'}

    def activate(self,action):
        self.pending.write_text(json.dumps({'staged_at':'t','generation':'g'}))
        calls=[]
        with patch.object(orca,'status',return_value=self.clean()), \
             patch('om_orca_window._service',return_value={'ActiveState':'inactive','MainPID':'0','ControlGroup':''}), \
             patch('om_orca_window._write_once'), \
             patch.object(orca,'_service_facts',return_value={'InvocationID':'fixture-activation','ActiveState':'active',
                                                           'MainPID':'4242','ActiveEnterTimestampMonotonic':'1000000'}), \
             patch.object(orca,'run',side_effect=lambda a,**k:calls.append(a)), \
             patch.object(orca,'latest_ready',return_value={'advertisedEndpoint':'ws://x'}), \
             contextlib.redirect_stdout(io.StringIO()):
            orca.activate_now(action)
        return calls

    def test_restart_clears_pending(self):
        calls=self.activate('restart')
        self.assertFalse(self.pending.exists(),'restart activates staged policy')
        self.assertIn(['systemctl','restart','orca-serve.service'],calls)

    def test_start_clears_pending(self):
        calls=self.activate('start')
        self.assertFalse(self.pending.exists(),'starting also loads the staged policy')
        self.assertIn(['systemctl','start','orca-serve.service'],calls)

    def test_activate_clears_pending(self):
        self.activate('activate')
        self.assertFalse(self.pending.exists())

    def test_unverifiable_policy_refuses_before_touching_the_service(self):
        calls=[]
        bad=self.clean();bad['inspected']=False;bad['detail']='no bus'
        with patch.object(orca,'status',return_value=bad), \
             patch.object(orca,'run',side_effect=lambda a,**k:calls.append(a)):
            with self.assertRaises(ValueError):orca.activate_now('restart')
        self.assertEqual(calls,[],'a service must never be restarted on unverified policy')


class ReadinessTests(unittest.TestCase):
    def test_root_reads_the_journal_itself_and_the_owner_through_sudo(self):
        """A CE operation unit is root with NoNewPrivileges, where sudo cannot run."""
        ready = json.dumps({'type': 'orca_server_ready', 'schemaVersion': 1, 'runtimeId': 'r1'})
        for euid, prefix in ((0, ['journalctl']), (1000, ['sudo', '-n', 'journalctl'])):
            calls = []
            def capture(argv, timeout=None):
                calls.append(argv)
                return (0, 'a' * 32) if argv[0] == 'systemctl' else (0, ready)
            with self.subTest(euid=euid), patch.object(orca.os, 'geteuid', return_value=euid), \
                    patch.object(orca, 'capture', side_effect=capture):
                self.assertEqual(orca.latest_ready()['runtimeId'], 'r1')
                self.assertEqual(calls[1][:len(prefix)], prefix)
                self.assertIn('_SYSTEMD_INVOCATION_ID=' + 'a' * 32, calls[1])


class HotUpdateSilenceTests(unittest.TestCase):
    """A HOT-only update touches nothing Orca runs on, so it must not mention a restart:
    a warning that cannot apply is a warning people learn to skip."""

    def test_hot_only_branch_says_nothing_about_restarting(self):
        for rel in ('kit/lib/om_install.py','kit/lib/om_release.py'):
            self.assertNotIn('Orca runtime unaffected; no restart required.',(ROOT/rel).read_text())

    def test_the_release_report_never_offers_a_restart(self):
        """A release stages policy; the report names activation as the owner's next
        step and never says the updater restarted anything."""
        src=(ROOT/'kit/lib/om_release.py').read_text()
        self.assertIn('sudo omctl host orca activate apply',src)
        self.assertNotIn('activate_now',src)


class OrcaCommandTests(unittest.TestCase):
    """Mocked. Orca skills and pairing use the vendor tool, not guesses."""
    def test_skills_vendor_detection_not_guessed(self):
        s=(ROOT/'kit/lib/om_orca.py').read_text();self.assertIn("if not a.apply:cmd+=['--dry-run']",s);self.assertNotIn('github-copilot,junie',s)
    def test_no_foreground_unrestricted_mobile_runner(self):
        s=(ROOT/'kit/lib/om_orca.py').read_text();self.assertIn('90-om-pairing.conf',s);self.assertNotIn("run(['AppRun','serve'",s)


class NativeMobilePairTests(unittest.TestCase):
    """#355: mocked native offers; no pairing operation reaches this host."""

    def test_owner_guard_reason_is_specific_and_precedes_the_address_read(self):
        from omctl.model import Refused
        reasons = (
            (f'Run omctl auth heal apply as {c.OWNER}, not root and not through sudo.', f'requires {c.OWNER} without sudo'),
            ('Credential configuration requires the owner shell. Exit the coding sandbox first.', 'requires an ordinary owner login shell outside Orca'),
            ('Authentication repair requires an interactive owner terminal (stdin and stdout).', 'requires interactive stdin and stdout'))
        for guard_reason, expected in reasons:
            with self.subTest(reason=guard_reason), patch.object(orca, 'require_host'), \
                    patch('om_auth_heal.require_owner_terminal', side_effect=Refused(guard_reason)), \
                    patch.object(orca, 'capture') as address, patch.object(orca.subprocess, 'run') as native:
                with self.assertRaisesRegex(Refused, expected):
                    orca.main(['pair', '--mobile'])
                address.assert_not_called()
                native.assert_not_called()

    def test_tailscale_warning_on_stderr_does_not_corrupt_the_address(self):
        import subprocess
        offer = {'ok': True, 'result': {'available': True, 'scope': 'mobile', 'qr': 'QR-FIXTURE'}}
        calls = []
        def command(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[0] == 'tailscale':
                return subprocess.CompletedProcess(argv, 0, '100.64.0.39\n', 'Warning: fixture warning\n')
            return subprocess.CompletedProcess(argv, 0, json.dumps(offer))
        with patch.object(orca, 'require_host'), patch('om_auth_heal.require_owner_terminal'), \
                patch.object(orca.subprocess, 'run', side_effect=command), \
                patch.object(orca, 'capture', return_value=(0, '100.64.0.39\nWarning: fixture warning')), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(orca.main(['pair', '--mobile']), 0)
        self.assertEqual(calls[0], (['tailscale', 'ip', '-4'], dict(check=False, text=True, timeout=20,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)))
        self.assertEqual(calls[1][0][calls[1][0].index('--address') + 1], '100.64.0.39')
        self.assertNotIn('Warning', output.getvalue())

    def test_exit_127_address_capture_refuses_without_a_native_offer(self):
        import subprocess
        from omctl.model import Refused
        with patch.object(orca, 'require_host'), patch('om_auth_heal.require_owner_terminal'), \
                patch.object(orca, 'capture', return_value=(127, "FileNotFoundError: [Errno 2] No such file or directory: 'tailscale'")), \
                patch.object(orca.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    ['tailscale', 'ip', '-4'], 127, '', 'sh: tailscale: command not found\n')) as command, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(Refused, 'Cannot read dev Tailscale IPv4 address'):
                orca.main(['pair', '--mobile'])
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0], ['tailscale', 'ip', '-4'])
        self.assertEqual(output.getvalue(), '')

    def test_native_offer_goes_only_to_owner_stdout_without_lifecycle_or_records(self):
        import subprocess
        offer = {'ok': True, 'result': {'available': True, 'scope': 'mobile',
                 'qr': ' ▄█▀\n █▄▀\n', 'pairingUrl': 'PRIVATE-OFFER-FIXTURE'}}
        with patch('om_auth_heal.require_owner_terminal') as guard, \
                patch.object(orca, 'require_host'), \
                patch.object(orca.subprocess, 'run', side_effect=[
                    subprocess.CompletedProcess([], 0, '100.64.0.39\n'),
                    subprocess.CompletedProcess([], 0, json.dumps(offer))]) as native, \
                patch.object(orca, 'echo') as echo, patch.object(orca, 'atomic') as atomic, \
                patch.object(orca, 'capture', return_value=(0, '100.64.0.39')) as capture, \
                patch.object(orca, 'latest_ready') as ready, \
                patch.object(orca, 'activate_now') as activate, \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(orca.main(['pair', '--mobile']), 0)
        guard.assert_called_once_with()
        native.assert_has_calls([
            call(['tailscale', 'ip', '-4'], check=False, text=True, timeout=20,
                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL),
            call([str(orca.HOME / '.config/orca/cli/bin/orca'), 'pair', '--mobile',
             '--address', '100.64.0.39', '--environment', 'local', '--json'],
            check=False, text=True, timeout=60, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)])
        self.assertEqual(native.call_count, 2)
        self.assertIn(offer['result']['qr'], out.getvalue())
        self.assertIn('10 minutes', out.getvalue())
        self.assertIn('no pairing mode to leave', out.getvalue())
        self.assertNotIn('PRIVATE-OFFER-FIXTURE', out.getvalue() + err.getvalue())
        self.assertEqual(err.getvalue(), '')
        native.assert_any_call(['tailscale', 'ip', '-4'], check=False, text=True, timeout=20,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        for untouched in (echo, atomic, ready, activate):
            untouched.assert_not_called()

    def test_unreadable_or_non_tailnet_address_refuses_before_native_offer(self):
        import subprocess
        from omctl.model import Refused
        for result in ((1, '100.64.0.39'), (0, ''), (0, 'unreadable'), (0, '192.0.2.20'),
                       (0, '100.1.2.3'), (0, 'fd7a:115c:a1e0::1'),
                       (0, '100.64.0.39\n100.64.0.40'), OSError('address read failed')):
            with self.subTest(result=result), patch.object(orca, 'require_host'), \
                    patch('om_auth_heal.require_owner_terminal'), \
                    patch.object(orca.subprocess, 'run', **(
                        {'side_effect': result} if isinstance(result, Exception) else {
                            'return_value': subprocess.CompletedProcess([], result[0], result[1])})) as native, \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(Refused) as caught:
                    orca.main(['pair', '--mobile'])
                self.assertEqual(str(caught.exception),
                                 'Cannot read dev Tailscale IPv4 address; no pairing offer was created.')
                self.assertEqual(out.getvalue() + err.getvalue(), '')
                self.assertTrue(caught.exception.__suppress_context__)
            native.assert_called_once_with(['tailscale', 'ip', '-4'], check=False, text=True, timeout=20,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def test_non_owner_terminal_refuses_before_native_offer(self):
        from omctl.model import Refused
        with patch.object(orca, 'require_host'), \
                patch('om_auth_heal.require_owner_terminal', side_effect=Refused('fixture')), \
                patch.object(orca.subprocess, 'run') as native:
            with self.assertRaises(Refused):
                orca.main(['pair', '--mobile'])
        native.assert_not_called()

    def test_native_failure_or_missing_qr_never_discloses_response(self):
        import subprocess
        failures = [subprocess.CompletedProcess([], 1, 'PRIVATE-OFFER-FIXTURE'),
                    subprocess.CompletedProcess([], 0, 'PRIVATE-OFFER-FIXTURE'),
                    subprocess.CompletedProcess([], 0, json.dumps({'ok': True, 'result': {
                        'available': True, 'scope': 'mobile', 'pairingUrl': 'PRIVATE-OFFER-FIXTURE'}})),
                    subprocess.TimeoutExpired(['fixture'], 60, output='PRIVATE-OFFER-FIXTURE')]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(orca, 'require_host'), patch('om_auth_heal.require_owner_terminal'), \
                    patch.object(orca, 'capture', return_value=(0, '100.64.0.39')), \
                    patch.object(orca.subprocess, 'run', side_effect=[
                        subprocess.CompletedProcess([], 0, '100.64.0.39\n'), failure]), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(ValueError) as caught:
                    orca.main(['pair', '--mobile'])
                self.assertNotIn('PRIVATE-OFFER-FIXTURE', str(caught.exception) + out.getvalue() + err.getvalue())
                self.assertTrue(caught.exception.__suppress_context__)

    def test_bare_pair_and_explicit_desktop_still_read_current_offer(self):
        for args in (['pair'], ['pair', 'desktop']):
            with self.subTest(args=args), patch.object(orca, 'require_host'), \
                    patch.object(orca, 'latest_ready', return_value={'pairing': {
                        'available': True, 'scope': 'runtime', 'url': 'DESKTOP-FIXTURE'}}), \
                    patch.object(orca.subprocess, 'run') as native, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(orca.main(args), 0)
            self.assertIn('DESKTOP-FIXTURE', out.getvalue())
            native.assert_not_called()

    def test_mobile_flag_rejects_other_actions_targets_and_output_modes(self):
        for args in (['status', '--mobile'], ['pair', 'mobile', '--mobile'],
                     ['pair', 'desktop', '--mobile'], ['pair', '--mobile', '--json'],
                     ['pair', '--mobile', 'apply'], ['pair', '--mobile', '--profile', 'other'],
                     ['pair', '--mobile', '--from', 'other']):
            with self.subTest(args=args), patch.object(orca, 'require_host'), \
                    patch.object(orca.subprocess, 'run') as native, \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    orca.main(args)
            native.assert_not_called()


class OrcaReposTests(unittest.TestCase):
    """2.25.0: after pairing, every cloned project was added to Orca by hand, and orca repo add sets no base."""

    def orca(self, repos, setups, calls):
        import subprocess, types

        def run(argv, **kw):
            calls.append(argv[1:-1])
            if argv[1:3] == ['repo', 'list']:
                result = {'repos': [{'path': p} for p in repos]}
            elif argv[1:3] == ['project', 'setups']:
                result = {'setups': setups}
            else:
                result = {}
            return types.SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'result': result}), stderr='')
        return run

    def plan(self, home, registered, repos, setups, apply=False):
        import om_orca
        for name in registered:
            if name != 'uncloned':
                (home / 'dev' / name / '.git/objects').mkdir(parents=True)
                (home / 'dev' / name / '.git/HEAD').write_text('ref: refs/heads/main\n')
        calls = []
        with patch.object(om_orca, 'HOME', home), \
             patch.object(om_orca, 'config', return_value={'repos': registered}), \
             patch.object(om_orca, 'run', side_effect=self.orca(repos, setups, calls)), \
             patch.object(om_orca.os, 'geteuid', return_value=1000), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = om_orca.repos(apply=apply)
        return code, calls, out.getvalue()

    def test_missing_projects_are_added_and_bases_set_only_with_apply(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            setups = [{'id': 'S1', 'path': str(home / 'dev/pod'), 'worktreeBasePath': None},
                      {'id': 'S2', 'path': str(home / 'dev/theme'), 'worktreeBasePath': str(home / 'worktrees')}]
            code, calls, out = self.plan(home, ['pod', 'theme', 'uncloned'], [str(home / 'dev/theme')], setups)
            self.assertEqual(code, 0)
            self.assertFalse([c for c in calls if c[:2] in (['repo', 'add'], ['project', 'setup-update'])],
                             'without apply nothing is changed')
            self.assertIn('would add to Orca: ' + str(home / 'dev/pod'), out)
            self.assertIn('not cloned yet', out)
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            setups = [{'id': 'S1', 'path': str(home / 'dev/pod'), 'worktreeBasePath': None}]
            code, calls, out = self.plan(home, ['pod'], [], setups, apply=True)
            self.assertIn(['repo', 'add', '--path', str(home / 'dev/pod')], calls)
            self.assertIn(['project', 'setup-update', '--setup', 'S1', '--worktree-base-path', str(home / 'worktrees')], calls)

    def test_only_registered_projects_without_a_base_are_changed(self):
        # PR #54 review M7: every setup under ~/dev was re-pointed, the owner's own choices included.
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            setups = [{'id': 'MINE', 'path': str(home / 'dev/pod'), 'worktreeBasePath': '/home/j3w1/elsewhere'},
                      {'id': 'STRAY', 'path': str(home / 'dev/unregistered'), 'worktreeBasePath': None},
                      {'id': 'NEW', 'path': str(home / 'dev/theme'), 'worktreeBasePath': None}]
            code, calls, out = self.plan(home, ['pod', 'theme'], [str(home / 'dev/pod'), str(home / 'dev/theme')],
                                         setups, apply=True)
        updates = [c for c in calls if c[:2] == ['project', 'setup-update']]
        self.assertEqual([u[3] for u in updates], ['NEW'])
        self.assertIn('left as you set it', out)

    def test_it_never_runs_as_root_and_a_silent_orca_is_an_error(self):
        import om_orca, types
        with patch.object(om_orca.os, 'geteuid', return_value=0), self.assertRaisesRegex(ValueError, f'as {c.OWNER}'):
            om_orca.repos()
        with patch.object(om_orca, 'run', return_value=types.SimpleNamespace(returncode=1, stdout='', stderr='not paired')), \
             self.assertRaisesRegex(ValueError, 'not paired'):
            om_orca.repos_plan()


class ClaudeCheckoutTrustTests(unittest.TestCase):
    def setUp(self):
        import om_core as core
        import om_project_create as projects
        self.projects = projects
        self.home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = support.git_repo(self.home / 'dev/demo', home=self.home)
        self.key = str(self.checkout)
        remote = projects.remote_name('demo')
        support.git(self.checkout, 'remote', 'add', 'origin', 'https://github.com/' + remote + '.git')
        self.file = self.home / '.local/state/claude/.claude.json'
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b'{"theme": "dark"}\n')
        self.file.chmod(0o600)
        self.added = False

        def native(args):
            if args[:2] == ['repo', 'list']:
                return {'repos': [{'path': self.key}] if self.added else []}
            if args == ['repo', 'add', '--path', self.key]:
                self.added = True
                return {}
            if args == ['project', 'setups']:
                return {'setups': []}
            self.fail(args)

        for module in (core, orca):
            self.enterContext(patch.object(module, 'HOME', self.home))
            self.enterContext(patch.object(module, 'config', return_value={'repos': ['demo']}))
        self.enterContext(patch.object(os, 'geteuid', return_value=os.getuid() or 1000))
        self.enterContext(patch.object(orca, '_orca_json', side_effect=native))
        self.github = self.enterContext(patch.object(core, 'capture', return_value=(
            0, json.dumps({'nameWithOwner': remote}))))
        # Only the Claude readback delay. Git's subprocess timeout uses the shared clock too.
        self.delay = self.enterContext(patch.object(orca, 'time')).sleep

    def test_only_a_new_add_splices_one_member_and_preserves_other_bytes(self):
        before = ('{\r\n  "memo": "{projects}", "projects": {"elsewhere": {"count": 2}, ' +
                  json.dumps(self.key) + ' : {"cost": 1.00, "extra": ["a"]}}, "theme": "dark"\r\n}').encode()
        self.file.write_bytes(before)
        orca.repos_plan()
        self.assertEqual(self.file.read_bytes(), before)
        orca.repos_apply()
        self.assertTrue(self.added)
        after = self.file.read_bytes()
        self.assertEqual(after.count(b'"hasTrustDialogAccepted"'), 1)
        self.assertIs(json.loads(after)['projects'][self.key]['hasTrustDialogAccepted'], True)
        self.assertEqual(after.replace(b'"hasTrustDialogAccepted":true,', b''), before)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        saved = self.file.stat().st_ino
        orca.repos_apply()
        self.assertEqual((self.file.stat().st_ino, self.file.read_bytes()), (saved, after))
        self.delay.assert_called_once()

    def test_only_exact_registered_checkout_is_trusted(self):
        orca.repos_apply()
        self.assertEqual(json.loads(self.file.read_bytes())['projects'],
                         {self.key: {'hasTrustDialogAccepted': True}})
        self.assertFalse((self.home / '.local/state/codex/config.toml').exists())

    def test_foreign_or_unverified_owner_never_changes_claude(self):
        before = self.file.read_bytes()
        for reply in ((1, ''), (0, '{"nameWithOwner":"other/demo"}')):
            self.added = False
            self.github.return_value = reply
            orca.repos_apply()
            self.assertEqual(self.file.read_bytes(), before)
        self.github.assert_called()
        self.delay.assert_not_called()

    def test_refusal_malformed_state_and_missing_file_stay_untouched(self):
        for before in (json.dumps({'projects': {self.key: {'hasTrustDialogAccepted': False}}}).encode(),
                       b'{"projects":{},"projects":{}}', b'{"projects":null}', b'bad', b''):
            self.added = False
            self.file.write_bytes(before)
            original = self.file.stat().st_ino
            orca.repos_apply()
            self.assertEqual((self.file.stat().st_ino, self.file.read_bytes()), (original, before))
        self.added = False
        self.file.unlink()
        orca.repos_apply()
        self.assertFalse(self.file.exists())
        self.delay.assert_not_called()

    def test_competing_save_before_replace_is_not_overwritten(self):
        import om_admin_store
        write = om_admin_store.write_atomic
        refusal = json.dumps({'projects': {self.key: {'hasTrustDialogAccepted': False}}, 'new': 1}).encode()

        def compete(path, data, *args, **kwargs):
            self.file.write_bytes(refusal)
            return write(path, data, *args, **kwargs)

        with patch.object(om_admin_store, 'write_atomic', side_effect=compete) as writes:
            orca.repos_apply()
        self.assertEqual(self.file.read_bytes(), refusal)
        self.assertTrue(self.added)
        writes.assert_called_once()

    def test_readback_retries_from_the_latest_save_once(self):
        def save(seconds):
            self.assertGreaterEqual(seconds, 2)
            if self.delay.call_count == 1:
                self.file.write_bytes(b'{"projects":{}, "new":  1.00}\n')
        self.delay.side_effect = save
        orca.repos_apply()
        self.assertEqual(self.delay.call_count, 2)
        after = self.file.read_bytes()
        self.assertIn(b'"new":  1.00', after)
        self.assertIs(json.loads(after)['projects'][self.key]['hasTrustDialogAccepted'], True)

    def test_readback_respects_a_new_refusal_without_retrying(self):
        refusal = json.dumps({'projects': {self.key: {'hasTrustDialogAccepted': False}}}).encode()
        self.delay.side_effect = lambda _: self.file.write_bytes(refusal)
        result = orca.repos_apply()
        self.delay.assert_called_once()
        self.assertEqual(self.file.read_bytes(), refusal)
        self.assertIn(self.key, result['claude_notices'])

    def test_settings_link_and_already_listed_repository_are_untouched(self):
        outside = self.home / 'other.json'
        self.file.rename(outside)
        self.file.symlink_to(outside)
        original = outside.read_bytes()
        orca.repos_apply()
        self.assertTrue(self.file.is_symlink())
        self.assertEqual(outside.read_bytes(), original)
        self.file.unlink()
        outside.rename(self.file)
        orca.repos_apply()
        self.assertEqual(self.file.read_bytes(), original)
        self.delay.assert_not_called()

    def test_lost_twice_reports_one_plain_sentence_on_create_and_direct_apply(self):
        import om_admin_store
        lost = b'{"owner": "last save"}\n'
        self.delay.side_effect = lambda _: self.file.write_bytes(lost)
        for via_create in (True, False):
            self.added = False
            self.delay.reset_mock()
            with patch.object(om_admin_store, 'write_atomic', wraps=om_admin_store.write_atomic) as writes:
                if via_create:
                    message = self.projects.orca_sync('demo')
                else:
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(orca.repos(apply=True), 0)
                    message = out.getvalue()
            self.assertEqual(writes.call_count, 2)
            self.assertEqual(self.delay.call_count, 2)
            self.assertEqual(self.file.read_bytes(), lost)
            self.assertEqual(message.count('Claude will ask once at the first start.'), 1)
            self.assertTrue(self.added)


class UnknownMarkerAndIndexTests(unittest.TestCase):
    """#322/#323 completion-12 (A12-05, A12-08): an unreadable marker or index is unknown, never absent."""

    def setUp(self):
        import om_orca_window
        import test_orca_maintenance as maintenance
        self.Unknown, self.fail_path, self.errors = om_orca_window.Unknown, maintenance.fail_path, (
            maintenance.EACCES, maintenance.EIO)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name)
        self.pending = self.base / 'orca-pending.json'
        self.profiles = self.base / 'profiles'
        self.index = self.base / 'orca-profile-index.json'
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in (('PENDING', self.pending), ('PROFILES', self.profiles), ('PROFILE_INDEX', self.index)):
            stack.enter_context(patch.object(orca, name, value))

    def bad_markers(self):
        return [('EACCES', lambda: self.fail_path(self.pending, self.errors[0])),
                ('EIO', lambda: self.fail_path(self.pending, self.errors[1])),
                ('malformed', lambda: self.write(self.pending, '{"generation":')),
                ('not an object', lambda: self.write(self.pending, '["abc"]')),
                ('empty object', lambda: self.write(self.pending, '{}')),
                ('no generation', lambda: self.write(self.pending, '{"staged_at": "2026-11-05T00:00:00"}')),
                ('generation not text', lambda: self.write(self.pending, '{"generation": 7}')),
                ('staged_at not text', lambda: self.write(self.pending, '{"generation": "g", "staged_at": 7}')),
                ('deep', lambda: self.write(self.pending, '[' * 100000 + ']' * 100000))]

    @contextlib.contextmanager
    def write(self, path, text):
        path.write_text(text)
        try:
            yield
        finally:
            path.unlink()

    def test_only_a_missing_marker_is_nothing_staged(self):
        self.assertIsNone(orca.pending())
        with self.write(self.pending, '{"generation": "abc"}'):
            self.assertEqual(orca.pending()['generation'], 'abc')
        for name, breakage in self.bad_markers():
            with self.subTest(name), breakage():
                with self.assertRaises(self.Unknown) as e:
                    orca.pending()
                self.assertIn('sudo omctl host orca status --json', str(e.exception))

    def test_activate_and_the_update_snapshot_refuse_an_unknown_marker(self):
        import om_orca_update
        for name, breakage in self.bad_markers():
            with self.subTest(name), breakage(), patch.object(orca, 'require_host'):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(ValueError):
                    orca.main(['activate'])
                self.assertNotIn('Nothing staged', out.getvalue())
                for allow in (False, True):
                    with self.assertRaises(ValueError):
                        om_orca_update.policy_snapshot(allow)

    def test_the_pending_notice_names_an_unknown_marker_and_its_readback(self):
        # S2: the status notice says unknown with the readback, never 'Policy staged at unknown (generation None)'.
        for name, breakage in self.bad_markers():
            with self.subTest(name), breakage(), patch.object(orca, 'capture', return_value=(1, '')):
                text = orca.pending_notice(orca.status())
                self.assertIn('UNKNOWN', text)
                self.assertIn('sudo omctl host orca status --json', text)
                self.assertNotIn('generation None', text)

    def test_status_reports_an_unknown_marker_instead_of_none(self):
        for name, breakage in self.bad_markers():
            with self.subTest(name), breakage(), patch.object(orca, 'capture', return_value=(1, '')):
                view = orca.status()['pending_activation']
                self.assertIsNotNone(view)
                self.assertEqual(view.get('state'), 'unknown')

    def profile(self, name):
        (self.profiles / name).mkdir(parents=True, exist_ok=True)
        (self.profiles / name / 'orca-data.json').write_text('{}')

    def test_a_missing_index_still_selects_a_sole_profile(self):
        self.profile('local-default')
        self.assertEqual(orca.profile_path().parent.name, 'local-default')

    def test_an_unreadable_or_malformed_index_is_never_a_guess(self):
        self.profile('local-default')
        cases = [('EACCES', lambda: self.fail_path(self.index, self.errors[0])),
                 ('EIO', lambda: self.fail_path(self.index, self.errors[1])),
                 ('malformed', lambda: self.write(self.index, '{"activeProfileId":')),
                 ('not an object', lambda: self.write(self.index, '["local-default"]')),
                 ('id not text', lambda: self.write(self.index, '{"activeProfileId": 7}')),
                 ('deep', lambda: self.write(self.index, '[' * 100000 + ']' * 100000))]
        for name, breakage in cases:
            with self.subTest(name), breakage():
                with self.assertRaises(ValueError) as e:
                    orca.profile_path()
                self.assertIn('--profile', str(e.exception))
        self.assertEqual(orca.profile_path('local-default').parent.name, 'local-default', 'an explicit choice stays')

    def test_an_unreadable_profile_listing_is_never_absent_or_a_unique_profile(self):
        self.profile('local-default')
        for error in self.errors:
            with self.subTest('listing', error=error.errno), self.fail_path(self.profiles, error):
                with self.assertRaises(ValueError) as e:
                    orca.profile_path()
                self.assertNotIn('No Orca profile state', str(e.exception))
                self.assertIn('cannot read', str(e.exception))
        for error in self.errors:
            with self.subTest('one profile', error=error.errno), \
                    self.fail_path(self.profiles / 'local-default' / 'orca-data.json', error):
                with self.assertRaises(ValueError):
                    orca.profile_path()
        if os.geteuid() != 0:            # root reads through permissions; the fault injection above covers it
            self.profile('other')
            (self.profiles / 'other').chmod(0)
            self.addCleanup((self.profiles / 'other').chmod, 0o700)
            with self.assertRaises(ValueError) as e:
                orca.profile_path()
            self.assertIn('cannot read', str(e.exception))


class StageDOrcaOwnerFenceTests(unittest.TestCase):
    """om_orca owner Stop before DRAINED, final native boundary, lifecycle ops, and readable status/plan."""

    def _hold_path(self):
        import om_hold as stage_d
        return stage_d.HOLD_ROOT / 'var/lib/om-hold/hold'

    def test_owner_stop_refuses_before_drained_and_at_final_boundary_when_held(self):
        import om_hold as stage_d
        import om_orca_window as ow

        hold = self._hold_path()
        hold.write_text('hold')
        # Plan-only stays readable when held.
        with patch.object(orca, 'require_host'), patch.object(orca, 'echo'):
            self.assertEqual(orca.main(['stop']), 0)

        # Owner Stop apply refuses BEFORE DRAINED prompt and BEFORE management lock or systemctl.
        with patch.object(orca, 'require_host'), patch.object(orca, 'owner_admin'), \
                patch.object(orca, 'management') as mgmt, \
                patch.object(orca, 'confirm') as conf, \
                patch.object(ow, 'unit') as unit_fn, \
                patch.object(orca, 'run') as run_fn:
            with self.assertRaises(stage_d.StageDHoldError):
                orca.main(['stop', 'apply'])
        mgmt.assert_not_called()
        conf.assert_not_called()
        unit_fn.assert_not_called()
        run_fn.assert_not_called()

        # Start, restart, stage, reconcile, and resume-owed apply also refuse when held.
        for argv in (['start', 'apply'], ['restart', 'apply'], ['stage', 'apply'],
                     ['reconcile', 'apply'], ['resume-owed', 'apply']):
            with self.subTest(argv=argv), patch.object(orca, 'require_host'), patch.object(orca, 'owner_admin'), \
                    patch.object(orca, 'management') as mgmt, patch.object(orca, 'run') as run_fn:
                with self.assertRaises(stage_d.StageDHoldError):
                    orca.main(argv)
                mgmt.assert_not_called()
                run_fn.assert_not_called()

        # Appearance AFTER DRAINED refuses at the final native unit boundary before systemctl.
        hold.unlink()

        def publish_after_drained(*_a, **_kw):
            hold.symlink_to(hold.parent / 'missing')

        with patch.object(orca, 'require_host'), patch.object(orca, 'owner_admin'), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'lifecycle_guard'), \
                patch.object(orca, 'capture', return_value=(0, 'active')), \
                patch.object(orca, 'confirm', side_effect=publish_after_drained), \
                patch.object(ow, 'owner_drained', return_value={'kind': 'owner'}), \
                patch.object(orca, 'run') as run_fn:
            with self.assertRaises(stage_d.StageDHoldError):
                orca.main(['stop', 'apply'])
        run_fn.assert_not_called()


if __name__ == '__main__':
    unittest.main()
