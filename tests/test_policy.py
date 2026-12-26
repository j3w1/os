"""The generated systemd sandbox properties and the policy checks that read them back."""
import pathlib
import tempfile
import unittest

import support
import ce_context as ctx
import ce_core as c
import ce_policy as p
import ce_policy as pol


class PolicyTests(unittest.TestCase):
    def setUp(self):self.cfg={'repos':['demo'],'writable_profiles':['.cache','.config/neon']}
    def test_orca_policy_is_independent_of_worker_restrictions_and_registry(self):
        from unittest.mock import patch
        with patch.object(p, 'invariant_props', side_effect=AssertionError('confined builder used by Orca')):
            self.assertEqual(p.orca_dropins(self.cfg), {})
            self.assertEqual(p.orca_dropins({'repos':['other'], 'writable_profiles':[]}), {})
        text=(support.ROOT/'kit/templates/orca-serve.service').read_text()
        for kept in ('User=j3w1', 'Group=j3w1', 'Slice=ce-workloads.slice',
                     'ExecStartPre=+/usr/local/lib/ce-dev/bin/ce-firewall-check dev',
                     'Restart=on-failure', 'KillMode=process', 'TimeoutStopSec=60'):
            self.assertIn(kept, text)
        for forbidden in ('NoNewPrivileges', 'Protect', 'Private', 'CapabilityBoundingSet',
                          'RestrictSUIDSGID', 'ReadWritePaths', 'InaccessiblePaths', 'BindPaths', 'ce-owner-pts'):
            self.assertNotIn(forbidden, text)

    def test_coding_cannot_write_shadow_bin(self):
        for forbidden in ['.local/bin','.local/state/ce-dev','.local/state/ce-dev/orca-bin','.ssh','.config',
                          '.local/state/ce-dev/cleanup','.local/state/ce-dev/cleanup/runs']:
            with self.subTest(forbidden=forbidden),self.assertRaises(ValueError):p.agent_paths({'repos':['demo'],'writable_profiles':[forbidden]},c.HOME)
    def test_owner_workers_and_orca_drop_every_inherited_capability(self):
        # 0ff3a08's booted worker kept CapInh=f5ecbf7f: NNP and the implicit
        # PrivateDevices exclusion left capabilities from container PID1 behind.
        workers = c.sandbox_props(self.cfg, 'demo')
        observations = p.invariant_props()
        for props in (p.unit_properties('\n'.join(workers)),
                      p.unit_properties('\n'.join(observations))):
            with self.subTest(props=props):
                self.assertEqual(props['CapabilityBoundingSet'], '')
                self.assertEqual(props['AmbientCapabilities'], '')
                self.assertEqual(props['NoNewPrivileges'], 'yes')
        self.assertFalse(any(prop.startswith(('CapabilityBoundingSet=', 'AmbientCapabilities='))
                             for prop in p.admin_props()))
    def test_64_memory(self):self.assertEqual(p.memory_budget(62.8),(56,60))
    def test_80_memory(self):self.assertEqual(p.memory_budget(78.8),(70,74))
    def test_no_cpu_quota_or_obsolete_accounting(self):
        t=p.slice_text(62.8);self.assertNotIn('CPUQuota',t);self.assertNotIn('CPUAccounting',t)
    def test_titlecase_ssh_fields(self):
        text='PermitRootLogin no\nPubkeyAuthentication yes\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nAllowAgentForwarding no\nAllowUsers j3w1\nAuthenticationMethods publickey\n';self.assertEqual(p.sshd_violations(text),[])
    def test_username_not_casefolded(self):
        self.assertIn('AllowUsers must contain exactly j3w1',p.sshd_violations('AllowUsers J3W1\n'))
    def test_extra_allowuser_rejected(self):self.assertIn('AllowUsers must contain exactly j3w1',p.sshd_violations('AllowUsers j3w1\nAllowUsers other\n'))
    def test_effective_legacy_orca_fails(self):self.assertTrue(p.isolation_violations({'NoNewPrivileges':'no','ProtectSystem':'no','ProtectHome':'no'}))
    def test_nnp_alone_not_certificate(self):self.assertEqual(ctx.classify('0::/random',1,1000),'RESTRICTED / UNCLASSIFIED')
    def test_worker_mismatch(self):self.assertIn('MISMATCH',ctx.classify('0::/ce.slice/ce-workloads.slice/ce-agent-abc.service',0,1000))
    def test_orca_native_distinct_scope(self):self.assertEqual(ctx.classify('0::/ce.slice/ce-workloads.slice/orca-serve.service',0,1000),ctx.ORCA_OWNER)
    def test_missing_process_unknown(self):
        with tempfile.TemporaryDirectory() as t:self.assertIn('error',ctx.inspect(999,pathlib.Path(t)))


class UnitPropertyTests(unittest.TestCase):
    """Mocked. Effective unit properties are judged, never the files alone."""
    def props(self):return support.orca_owner_properties()
    def test_runtime_properties_accept(self):self.assertEqual(pol.orca_runtime_violations(self.props()),[])
    def test_removed_restrictions_and_wrong_identity_are_refused(self):
        changes={'User':'root','Group':'root','Slice':'system.slice','NoNewPrivileges':'yes',
                 'ProtectSystem':'strict','ProtectHome':'read-only','PrivatePIDs':'yes',
                 'PrivateDevices':'yes','PrivateTmp':'yes','RestrictSUIDSGID':'yes',
                 'CapabilityBoundingSet':'cap_chown','InaccessiblePaths':'/home/j3w1/.ssh',
                 'BindPaths':'/private:/home/j3w1/.local/bin','ReadWritePaths':'/home/j3w1/dev',
                 'ExecStartPre':'','RestrictNamespaces':'yes'}
        for key,value in changes.items():
            with self.subTest(key=key):
                props=self.props();props[key]=value
                self.assertTrue(pol.orca_runtime_violations(props), key)
    def test_unrelated_dropin_is_judged_by_effective_properties(self):
        d=self.props();d['DropInPaths']='/etc/systemd/system/orca-serve.service.d/owner-limit.conf'
        self.assertEqual(pol.orca_runtime_violations(d),[])
    def test_all_confined_owner_profiles_hide_outside_processes(self):
        self.assertIn('PrivatePIDs=yes', pol.invariant_props())
        self.assertIn('PrivateDevices=yes', pol.invariant_props())
        self.assertIn('PrivatePIDs=yes', c.sandbox_props({'repos':['demo'],'writable_profiles':[]}, 'demo'))
    def test_missing_runtime_observation_is_refused(self):
        d=self.props();d.pop('PrivatePIDs')
        self.assertIn('PrivatePIDs=MISSING',pol.orca_runtime_violations(d))
    def test_root_not_mislabeled_owner(self):self.assertEqual(ctx.classify('/user.slice/session-1.scope',0,0),'ROOT ADMIN SESSION')
    def test_plain_ssh_privileges_not_assumed(self):self.assertIn('NOT TESTED',ctx.classify('/user.slice/session-1.scope',0,1000))
    def test_no_cpuaccounting_generated(self):self.assertNotIn('CPUAccounting',pol.slice_text(62.8))


if __name__ == '__main__':
    unittest.main()
