"""DNS, firewall and tailnet checks."""
import io
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import support
from support import ROOT
import om_access as access
import om_core as c
import om_firewall as fw
import om_network as n
import om_tailnet as tailnet


class NetworkTests(unittest.TestCase):
    def test_refused_is_not_successful_dns(self):
        text=';; ->>HEADER<<- opcode: QUERY, status: REFUSED, id: 3\n;; ANSWER SECTION:\n'
        with patch.object(n,'run',return_value=subprocess.CompletedProcess([],0,text)):r=n.query();self.assertFalse(r['healthy']);self.assertEqual(r['status'],'REFUSED')
    def test_nxdomain_retained(self):self.assertEqual(n.parse_dig(';; ->>HEADER<<- opcode: QUERY, status: NXDOMAIN, id: 4')['status'],'NXDOMAIN')
    def test_noerror_ns_answer(self):
        text=';; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n;; ANSWER SECTION:\nexample.com. 120 IN NS dns1.registrar-servers.com.\n\n'
        with patch.object(n,'run',return_value=subprocess.CompletedProcess([],0,text)):self.assertTrue(n.query()['healthy'])
    def test_noerror_no_ns_answer_is_unproven(self):
        with patch.object(n,'run',return_value=subprocess.CompletedProcess([],0,';; ->>HEADER<<- status: NOERROR, id: 1')):self.assertFalse(n.query()['healthy'])
    def test_idle_txt_absence_not_failed_api_auth(self):
        with patch.object(n,'run',return_value=subprocess.CompletedProcess([],0,';; ->>HEADER<<- status: NOERROR, id: 1')):self.assertTrue(n.query(name='x',rtype='TXT')['healthy'])


class DNSProbeOutcomeTests(unittest.TestCase):
    def test_outer_timeout_keeps_elapsed_and_has_no_child_exit_code(self):
        with patch.object(n, 'run', side_effect=subprocess.TimeoutExpired(['dig'], 15)), \
             patch('time.monotonic', side_effect=[100.0, 115.25]):
            row = n.query()
        self.assertEqual(row['status'], 'TIMEOUT')
        self.assertEqual(row['elapsed_s'], 15.25)
        self.assertIsNone(row['exit_code'])
        self.assertIn('TimeoutExpired', row['error'])
        self.assertFalse(row['healthy'])
        self.assertEqual((row['answer'], row['authority']), ([], []))

    def test_spawn_errors_keep_the_cause_and_have_no_child_exit_code(self):
        for error in (FileNotFoundError(2, 'No such file or directory', 'dig'),
                      PermissionError(13, 'Permission denied', 'dig')):
            with self.subTest(error=type(error).__name__), \
                 patch.object(n, 'run', side_effect=error), \
                 patch('time.monotonic', side_effect=[100.0, 100.125]):
                row = n.query('1.1.1.1')
            self.assertEqual(row['status'], 'SPAWN_ERROR')
            self.assertEqual(row['elapsed_s'], 0.125)
            self.assertIsNone(row['exit_code'])
            self.assertIn(type(error).__name__, row['error'])
            self.assertIn(str(error), row['error'])
            self.assertFalse(row['healthy'])
            self.assertEqual(row['server'], '1.1.1.1')

    def test_success_uses_run_capture_and_leaves_spawn_margin(self):
        text = (';; ->>HEADER<<- status: NOERROR, id: 1\n;; ANSWER SECTION:\n'
                'example.com. 120 IN NS dns1.registrar-servers.com.\n')
        with patch.object(n, 'run', return_value=subprocess.CompletedProcess([], 0, text)) as runner, \
             patch('time.monotonic', side_effect=[100.0, 100.25]):
            row = n.query('1.1.1.1')
        self.assertTrue(row['healthy'])
        self.assertEqual(row['status'], 'NOERROR')
        self.assertEqual(row['exit_code'], 0)
        self.assertEqual(row['elapsed_s'], 0.25)
        self.assertNotIn('error', row)
        argv = runner.call_args.args[0]
        self.assertEqual(argv, ['dig', '+time=3', '+tries=1', 'example.com', 'NS', '@1.1.1.1'])
        self.assertEqual(runner.call_args.kwargs['timeout'], 15)
        self.assertFalse(runner.call_args.kwargs['check'])
        self.assertEqual(runner.call_args.kwargs['stdout'], subprocess.PIPE)
        self.assertEqual(runner.call_args.kwargs['stderr'], subprocess.STDOUT)

    def test_dig_own_timeout_keeps_its_real_exit(self):
        text = ';; communications error to 127.0.0.53#53: timed out\n;; no servers could be reached'
        with patch.object(n, 'run', return_value=subprocess.CompletedProcess([], 9, text)):
            row = n.query()
        self.assertEqual(row['status'], 'TIMEOUT')
        self.assertEqual(row['exit_code'], 9)
        self.assertIn('timed out', row['error'])
        self.assertFalse(row['healthy'])

    def test_refused_connection_is_not_mislabelled_as_timeout(self):
        text = ';; communications error to 127.0.0.53#53: connection refused\n;; no servers could be reached'
        with patch.object(n, 'run', return_value=subprocess.CompletedProcess([], 9, text)):
            row = n.query()
        self.assertEqual(row['status'], 'NO_RESPONSE')
        self.assertEqual(row['exit_code'], 9)
        self.assertFalse(row['healthy'])

    def test_nonzero_exit_without_a_dns_status_keeps_the_diagnostic_output(self):
        diagnostic = ';; communications error to 127.0.0.53#53: connection refused\n;; no servers could be reached'
        with patch.object(n, 'run', return_value=subprocess.CompletedProcess([], 9, diagnostic)):
            row = n.query()
        self.assertEqual((row['status'], row['exit_code'], row['error']), ('NO_RESPONSE', 9, diagnostic))


class DefaultDeviceTests(unittest.TestCase):
    """2.25.0: fix-dns assumed ens34; a fresh VMXNET3 card can be named otherwise."""
    def test_the_one_default_route_names_the_device(self):
        with patch.object(n,'capture',return_value=(0,'[{"dst":"default","gateway":"192.0.2.57","dev":"ens192"}]')):
            self.assertEqual(n.default_device(),'ens192')
    def test_none_or_several_routes_ask_for_the_device(self):
        for out in ('[]','[{"dev":"ens192"},{"dev":"wlan0"}]','not json'):
            with patch.object(n,'capture',return_value=(0,out)),self.assertRaisesRegex(ValueError,'--device'):
                n.default_device()


class FirewallTests(unittest.TestCase):
    def make(self,role):
        table=fw.TABLES[role];d={'nftables':[]}
        for x,y in [('input','drop'),('forward','drop'),('output','accept')]:d['nftables'].append({'chain':{'name':x,'family':'inet','table':table,'type':'filter','hook':x,'prio':10,'policy':y}})
        for r in fw.expectations(role)[0]:d['nftables'].append({'rule':{'table':table,'chain':'input','expr':json.loads(r)}})
        return d
    def test_dev_expected_pass(self):self.assertEqual(fw.violations(self.make('dev'),'dev'),[])
    def test_unconditional_accept_refused(self):
        d=self.make('dev');d['nftables'].append({'rule':{'table':'om_dev','chain':'input','expr':[{'accept':None}]}});self.assertTrue(fw.violations(d,'dev'))
    def test_bad_forward_policy(self):
        d=self.make('dev');d['nftables'][1]['chain']['policy']='accept';self.assertTrue(fw.violations(d,'dev'))
    def test_missing_orca_tailscale_rule(self):
        d=self.make('dev');d['nftables']=[x for x in d['nftables'] if '6768' not in json.dumps(x)];self.assertTrue(fw.violations(d,'dev'))

    def test_gateway_enabled_rules_stay_byte_identical(self):
        expected_nft = (
            '#!/usr/bin/nft -f\n'
            '# OS owns only its inet table. Never flush another component\'s rules.\n'
            'destroy table inet om_dev\n'
            'table inet om_dev {\n'
            '  chain input {\n'
            '    type filter hook input priority 10; policy drop;\n'
            '    iifname "lo" accept\n'
            '    ct state established,related accept\n'
            '    ct state invalid drop\n'
            '    ip protocol icmp accept\n'
            '    meta l4proto ipv6-icmp accept\n'
            '    udp sport 67 udp dport 68 accept\n'
            '    udp sport 547 udp dport 546 accept\n'
            '    iifname "tailscale0" tcp dport {22,6768} accept\n'
            '    ip saddr 192.0.2.63 tcp dport 20000-20999 accept\n'
            '    udp dport 41641 accept\n'
            '  }\n'
            '  chain forward { type filter hook forward priority 10; policy drop; }\n'
            '  chain output { type filter hook output priority 10; policy accept; }\n'
            '}\n'
        )
        preview_rule = fw.signature(fw.rule(
            fw.match(fw.payload('ip', 'saddr'), '192.0.2.63'),
            fw.match(fw.payload('tcp', 'dport'), {'range': list(fw.PREVIEW_PORTS)}),
        ))
        with patch.object(access, 'GATEWAY_ENABLED', True), patch.object(access, 'EDGE_LAN', '192.0.2.63'), \
                patch.object(fw, 'GATEWAY_ENABLED', True), patch.object(fw, 'EDGE_LAN', '192.0.2.63'):
            self.assertEqual(access.nft_text('dev'), expected_nft)
            required, allowed = fw.expectations('dev')
            self.assertIn(preview_rule, required)
            self.assertIn(preview_rule, allowed)
            self.assertEqual(fw.violations(self.make('dev'), 'dev'), [])

    def test_gateway_free_keeps_preview_ports_closed(self):
        expected_nft = (
            '#!/usr/bin/nft -f\n'
            '# OS owns only its inet table. Never flush another component\'s rules.\n'
            'destroy table inet om_dev\n'
            'table inet om_dev {\n'
            '  chain input {\n'
            '    type filter hook input priority 10; policy drop;\n'
            '    iifname "lo" accept\n'
            '    ct state established,related accept\n'
            '    ct state invalid drop\n'
            '    ip protocol icmp accept\n'
            '    meta l4proto ipv6-icmp accept\n'
            '    udp sport 67 udp dport 68 accept\n'
            '    udp sport 547 udp dport 546 accept\n'
            '    iifname "tailscale0" tcp dport {22,6768} accept\n'
            '    udp dport 41641 accept\n'
            '  }\n'
            '  chain forward { type filter hook forward priority 10; policy drop; }\n'
            '  chain output { type filter hook output priority 10; policy accept; }\n'
            '}\n'
        )
        gateway_preview = fw.rule(
            fw.match(fw.payload('ip', 'saddr'), '192.0.2.63'),
            fw.match(fw.payload('tcp', 'dport'), {'range': list(fw.PREVIEW_PORTS)}),
        )
        open_preview = fw.rule(
            fw.match(fw.payload('tcp', 'dport'), {'range': list(fw.PREVIEW_PORTS)}),
        )
        for enabled, edge_lan in ((False, ''), (False, '192.0.2.63'), (True, '')):
            with self.subTest(enabled=enabled, edge_lan=edge_lan), \
                    patch.object(access, 'GATEWAY_ENABLED', enabled), patch.object(access, 'EDGE_LAN', edge_lan), \
                    patch.object(fw, 'GATEWAY_ENABLED', enabled), patch.object(fw, 'EDGE_LAN', edge_lan):
                text = access.nft_text('dev')
                self.assertEqual(text, expected_nft)
                self.assertNotIn('20000', text)
                self.assertNotIn('20999', text)
                self.assertNotIn('ip saddr', text)

                required, allowed = fw.expectations('dev')
                self.assertFalse(any('20000' in r or '20999' in r for r in required | allowed))
                self.assertEqual(fw.violations(self.make('dev'), 'dev'), [])

                for extra in (gateway_preview, open_preview):
                    table_data = self.make('dev')
                    table_data['nftables'].append({'rule': {'table': 'om_dev', 'chain': 'input', 'expr': extra}})
                    self.assertTrue(fw.violations(table_data, 'dev'))


class TailnetTests(unittest.TestCase):
    def test_explicit_probe_covers_every_registered_online_workstation_only(self):
        peers = {
            name: {'HostName': name, 'Online': True, 'Active': True, 'TailscaleIPs': [address]}
            for name, address in (('laptop-1', '198.51.100.10'), ('laptop-2', '198.51.100.16'),
                                  ('DESK2', '198.51.100.22'), ('unregistered', '198.51.100.32'))
        }
        raw = json.dumps({'BackendState': 'Running', 'Peer': peers})
        calls = []

        def capture(args, **kwargs):
            calls.append(args)
            if args[1] == 'status':
                return 0, raw
            if args[1] == 'netcheck':
                return 0, '{"UDP":true}'
            return 0, 'pong in 7 ms'

        with patch.object(tailnet, 'capture', side_effect=capture), \
             patch.object(tailnet, 'WORKSTATIONS', ('laptop-1', 'laptop-2', 'DESK2')), \
             patch.object(tailnet, 'listener', return_value={'status': 'PASS'}), \
             patch.object(tailnet, 'firewall', return_value={'status': 'PASS'}):
            observed = tailnet.status(probe=True)
        self.assertEqual([args[-1] for args in calls if args[1] == 'ping'],
                         ['198.51.100.10', '198.51.100.16', '198.51.100.22'])
        self.assertEqual(set(observed['workstation_pings']), {'laptop-1', 'laptop-2', 'DESK2'})
        self.assertTrue(all(p['status'] == 'PASS' for p in observed['workstation_pings'].values()))
        self.assertIs(observed['workstation_ping'], observed['workstation_pings']['laptop-1'])

    def test_offline_registered_workstations_are_not_probed_or_reported_passed(self):
        roster = c.WORKSTATIONS or ('fixture-client',)
        raw = json.dumps({'BackendState': 'Running', 'Peer': {
            'a': {'HostName': roster[0], 'Online': False, 'TailscaleIPs': ['198.51.100.10']}}})
        with patch.object(tailnet, 'WORKSTATIONS', roster), \
             patch.object(tailnet, 'capture', side_effect=lambda args, **kw:
                          (0, '{"UDP":true}' if args[1] == 'netcheck' else raw)) as capture, \
             patch.object(tailnet, 'listener', return_value={'status': 'PASS'}), \
             patch.object(tailnet, 'firewall', return_value={'status': 'PASS'}):
            observed = tailnet.status(probe=True)
        self.assertFalse(any(call.args[0][1] == 'ping' for call in capture.call_args_list))
        self.assertNotIn('workstation_ping', observed)
        for workstation in roster:
            self.assertEqual(observed['workstation_pings'][workstation]['status'], 'NOT_TESTED')

    def test_paths(self):
        cases = [
            ({'Online': True, 'Active': True, 'CurAddr': '1.2.3.4:41641'}, 'direct'),
            ({'Online': True, 'Active': True, 'Relay': 'mia'}, 'relay'),
            ({'Online': True, 'Active': True, 'PeerRelay': '100.1.2.3'}, 'peer-relay'),
            ({'Online': True, 'Active': False, 'Relay': 'mia'}, 'idle'),
            ({'Online': False, 'Active': True, 'Relay': 'mia'}, 'offline'),
            ({'Online': True, 'Active': True}, 'unknown'),
        ]
        for peer, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(tailnet.peer_path(peer)['path'], expected)

    def test_status_json_requires_peer_map(self):
        with self.assertRaises(ValueError):
            tailnet.parse_status('{}')
        with self.assertRaises(ValueError):
            tailnet.parse_status('{bad json')
        parsed = tailnet.parse_status(json.dumps({'BackendState': 'Running', 'Peer': {
            'id': {'HostName': 'laptop-1.example', 'Online': True, 'Active': True,
                   'CurAddr': '1.2.3.4:41641'}}}))
        self.assertEqual(parsed['peers']['laptop-1']['path'], 'direct')

    def test_listener_not_inspectable_is_not_pass(self):
        with patch.object(tailnet, 'restricted_context', return_value=False), \
             patch.object(tailnet, 'capture', return_value=(3, 'permission denied')):
            self.assertEqual(tailnet.listener()['status'], 'NOT_TESTED')
        with patch.object(tailnet, 'restricted_context', return_value=False), \
             patch.object(tailnet, 'capture', return_value=(0, 'udp UNCONN 0 0 0.0.0.0:41641 users:(("tailscaled",pid=3))')):
            self.assertEqual(tailnet.listener()['status'], 'PASS')

    def test_warning_prefixed_status_preserves_version_mismatch_and_real_health(self):
        raw = ('Warning: client version "1.96.0" != tailscaled server version "1.94.0"\n'
               '{"BackendState":"Running","Peer":{},"Health":["daemon health warning"]}')
        parsed = tailnet.parse_status(raw)
        self.assertEqual(parsed['backend_state'], 'Running')
        self.assertTrue(parsed['version_mismatch'])
        self.assertEqual(parsed['health'], ['daemon health warning'])
        self.assertEqual(len(parsed['diagnostics']), 1)
        for malformed in ('Warning: client mismatch\n{bad', '{}\n{}',
                          'unrecognised output\n{"BackendState":"Running"}'):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                tailnet.parse_status(malformed)

    def test_udm_is_never_certified_by_guest(self):
        raw = json.dumps({'BackendState': 'Running', 'Peer': {}})
        with patch.object(tailnet, 'capture', return_value=(0, raw)), \
             patch.object(tailnet, 'listener', return_value={'status': 'PASS'}), \
             patch.object(tailnet, 'firewall', return_value={'status': 'PASS'}):
            self.assertEqual(tailnet.status()['udm_configuration'], 'NOT_TESTED')

    def test_netcheck_accepts_warning_before_json(self):
        result = tailnet.parse_netcheck('# Warning: JSON format may change\n'
                                        '2026/09/19 portmap: monitor changed\n'
                                        '{"UDP":true,"IPv4":true,"GlobalV4":"198.51.100.53:42521",'
                                        '"MappingVariesByDestIP":false,"PreferredDERP":16}')
        self.assertEqual(result['status'], 'PASS')
        self.assertTrue(result['udp'])
        self.assertEqual(result['global_v4'], '198.51.100.53:42521')
        with self.assertRaises(ValueError):
            tailnet.parse_netcheck('warning only')

    def test_expected_ingress_stays_identical_with_public_ipv4_and_stays_closed_when_empty(self):
        raw = json.dumps({'BackendState': 'Running', 'Peer': {}})
        with patch.object(tailnet, 'PUBLIC_IPV4', '198.51.100.53'), \
                patch.object(tailnet, 'DEV_LAN', '192.0.2.66'), \
                patch.object(tailnet, 'capture', return_value=(0, raw)), \
                patch.object(tailnet, 'listener', return_value={'status': 'PASS'}), \
                patch.object(tailnet, 'firewall', return_value={'status': 'PASS'}):
            self.assertEqual(
                tailnet.status()['expected_external_ingress'],
                '198.51.100.53:41641/udp -> 192.0.2.66:41641/udp',
            )

        with patch.object(tailnet, 'PUBLIC_IPV4', ''), \
                patch.object(tailnet, 'DEV_LAN', '192.0.2.66'), \
                patch.object(tailnet, 'capture', return_value=(0, raw)), \
                patch.object(tailnet, 'listener', return_value={'status': 'PASS'}), \
                patch.object(tailnet, 'firewall', return_value={'status': 'PASS'}):
            ingress = tailnet.status()['expected_external_ingress']
            self.assertEqual(ingress, 'none (no public IPv4 configured)')
            self.assertFalse(ingress.startswith(':'))
            for bad in ('0.0.0.0', '*', 'any', '->', '41641'):
                self.assertNotIn(bad, ingress)

    def test_browser_ui_server_guards_edge_classification_behind_gateway_enabled(self):
        from om_browser_ui import server as ui_server

        enabled_deploy = dict(c._DEPLOY, gateway=dict(c._DEPLOY['gateway'], enabled=True, host='ce-edge'))
        with patch.object(c, '_DEPLOY', enabled_deploy), patch.object(c, 'EDGE_HOST', 'ce-edge'):
            self.assertEqual(ui_server._gateway_host(), 'ce-edge')
            self.assertEqual(ui_server.client_class('ce-edge'), 'edge')

        for enabled, edge_host in ((False, ''), (False, 'ce-edge'), (True, '')):
            deploy = dict(c._DEPLOY, gateway=dict(c._DEPLOY['gateway'], enabled=enabled, host=edge_host))
            with self.subTest(enabled=enabled, edge_host=edge_host), \
                    patch.object(c, '_DEPLOY', deploy), patch.object(c, 'EDGE_HOST', edge_host):
                self.assertEqual(ui_server._gateway_host(), '')
                self.assertEqual(ui_server.client_class(''), 'other')
                self.assertEqual(ui_server.client_class('ce-edge'), 'other')
                self.assertEqual(ui_server.client_class('ce-edge', owner=True), 'tailnet-owner')


class AccessAndPolicyOwnerTests(unittest.TestCase):
    """os#2: om_access and om_policy derive owner and home from settings while preserving defaults."""

    def test_access_ssh_text_and_policy_follow_configured_owner_and_home(self):
        import contextlib
        import om_policy as policy
        import om_settings

        expected_ssh = (
            'PermitRootLogin no\n'
            'PasswordAuthentication no\n'
            'KbdInteractiveAuthentication no\n'
            'PubkeyAuthentication yes\n'
            'AuthenticationMethods publickey\n'
            f'AllowUsers {c.OWNER}\n'
            'X11Forwarding no\n'
            'AllowAgentForwarding no\n'
            'AllowTcpForwarding local\n'
            'GatewayPorts no\n'
            'PermitTunnel no\n'
            'PermitEmptyPasswords no\n'
            'MaxAuthTries 3\n'
            'LoginGraceTime 30\n'
            'ClientAliveInterval 60\n'
            'ClientAliveCountMax 5\n'
        )
        # Verify the active account first, then switch to a distinct account and home.
        owner, home = c.OWNER, c.HOME
        alternate = 'alex' if owner != 'alex' else 'sam'
        active_ssh = access.ssh_text('dev')
        self.assertEqual(active_ssh, expected_ssh)
        self.assertEqual(access._authorized_keys_path(), c.HOME / '.ssh/authorized_keys')
        self.assertEqual(policy.sshd_violations(active_ssh), [])

        # Empty, missing, space, star, newline, or root owner refuses via settings rule BEFORE any file is touched.
        spec = om_settings._BY_SECTION['']['linux_user']
        with tempfile.TemporaryDirectory() as tmp:
            untouched_state = pathlib.Path(tmp) / 'never-created-state'
            for bad_owner in ('', None, f'{owner} root', '*', f'{owner}\nPermitRootLogin yes', 'root'):
                with self.subTest(bad_owner=bad_owner):
                    expected_err = om_settings._check_value(spec, bad_owner)
                    self.assertIsNotNone(expected_err)
                    self.assertTrue(expected_err.startswith('linux_user: '))
                    with patch.object(c, 'OWNER', bad_owner), \
                            patch.object(access, 'OWNER', bad_owner), \
                            patch.object(access, 'STATE', untouched_state), \
                            patch.object(access, 'require_host'), \
                            patch.object(access, 'atomic', side_effect=AssertionError('file touched')), \
                            patch.object(access, 'confirm', side_effect=AssertionError('confirm reached')):
                        with self.assertRaisesRegex(ValueError, '^' + re.escape(expected_err) + '$'):
                            access.ssh_text('dev')
                        with self.assertRaisesRegex(ValueError, '^' + re.escape(expected_err) + '$'):
                            access.main(['dev', 'apply'])
                        self.assertEqual(policy.sshd_violations(active_ssh), [expected_err])
                    self.assertFalse(untouched_state.exists())

        with tempfile.TemporaryDirectory() as tmp:
            other_home = pathlib.Path(tmp) / alternate
            state_dir = pathlib.Path(tmp) / 'state'
            ts_dir = pathlib.Path(tmp) / 'tailscale0'
            ts_dir.mkdir()
            with patch.object(c, 'OWNER', alternate), \
                    patch.object(c, 'HOME', other_home), \
                    patch.object(access, 'OWNER', alternate), \
                    patch.object(access, 'HOME', other_home), \
                    patch.object(access, 'STATE', state_dir), \
                    patch.object(access, 'TAILSCALE_IF', ts_dir), \
                    patch.object(access, 'require_host'), \
                    patch.object(access, 'lock', lambda _path: contextlib.nullcontext()):
                other_ssh = access.ssh_text('dev')
                self.assertIn(f'AllowUsers {alternate}\n', other_ssh)
                self.assertNotIn(f'AllowUsers {owner}\n', other_ssh)
                self.assertEqual(policy.sshd_violations(other_ssh), [])
                self.assertTrue(any(alternate in e for e in policy.sshd_violations(active_ssh)))

                # authorized_keys lookup checks configured HOME/.ssh/authorized_keys.
                with self.assertRaisesRegex(ValueError, 'authorized_keys|public key'):
                    access.main(['dev', 'apply'])
                (other_home / '.ssh').mkdir(parents=True)
                (other_home / '.ssh' / 'authorized_keys').write_text(f'ssh-ed25519 AAAA {alternate}@workstation\n', encoding='utf-8')
                class _PastKeyCheck(RuntimeError):
                    pass
                with patch.object(access, 'paths', return_value=[]), \
                        patch.object(access, 'capture', return_value=(0, '')), \
                        patch.object(access, 'confirm', side_effect=_PastKeyCheck):
                    with self.assertRaises(_PastKeyCheck):
                        access.main(['dev', 'apply'])

                # om_policy isolation and orca runtime checks follow configured HOME/OWNER.
                inv = policy.invariant_props()
                self.assertIn(f'InaccessiblePaths=-{other_home}/.ssh -/run/user -/run/dbus -/root', inv)
                iso_props = {
                    'NoNewPrivileges': 'yes', 'ProtectSystem': 'strict', 'ProtectHome': 'read-only',
                    'PrivateTmp': 'yes', 'PrivatePIDs': 'yes', 'PrivateDevices': 'yes',
                    'ProtectControlGroups': 'yes', 'RestrictSUIDSGID': 'yes',
                    'InaccessiblePaths': f'-{other_home}/.ssh -/run/user -/run/dbus -/root',
                }
                self.assertEqual(policy.isolation_violations(iso_props), [])
                wrong_iso = dict(iso_props, InaccessiblePaths=f'-{home}/.ssh -/run/user -/run/dbus -/root')
                self.assertIn(f'not hidden: {other_home}/.ssh', policy.isolation_violations(wrong_iso))

                orca_props = {
                    'User': alternate, 'Group': alternate, 'Slice': 'om-workloads.slice',
                    'NoNewPrivileges': 'no', 'RestrictSUIDSGID': 'no',
                    'ProtectProc': 'default', 'ProcSubset': 'all',
                    'Restart': 'on-failure', 'KillMode': 'process', 'TimeoutStopUSec': '1min',
                    'ProtectSystem': 'no', 'ProtectHome': 'no', 'PrivateTmp': 'no',
                    'PrivatePIDs': 'no', 'PrivateDevices': 'no', 'ProtectKernelTunables': 'no',
                    'ProtectKernelModules': 'no', 'ProtectControlGroups': 'no',
                    'ProtectHostname': 'no', 'ProtectClock': 'no', 'ProtectKernelLogs': 'no',
                    'PrivateUsers': 'no', 'PrivateNetwork': 'no', 'PrivateIPC': 'no',
                    'PrivateMounts': 'no', 'RestrictNamespaces': 'no',
                    'CapabilityBoundingSet': ' '.join('cap_' + cap for cap in sorted(policy.OWNER_CAPABILITIES)),
                    'ExecStartPre': '/usr/local/lib/om/bin/om-firewall-check dev',
                }
                self.assertEqual(policy.orca_runtime_violations(orca_props), [])
                wrong_orca = dict(orca_props, User=owner, Group=owner)
                errs = policy.orca_runtime_violations(wrong_orca)
                self.assertIn(f'User={owner}', errs)
                self.assertIn(f'Group={owner}', errs)


if __name__ == '__main__':
    unittest.main()
