"""Synthetic broker-boundary tests; no real auth, network or live configuration."""
import support
import base64
import copy
import json
import socket
import struct
import unittest
from unittest.mock import Mock, patch

import om_secrets as s
import om_secrets_broker as b
from test_secrets import catalog


class BrokerTests(unittest.TestCase):
    def test_receive_deadline_is_total_even_when_each_chunk_arrives_before_its_timeout(self):
        ticks = iter((0, 0, 4, 4, 8, 8, 12))
        conn = Mock()
        peer = Mock(credentials=(4242, 1000, 1000))
        credentials = [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', *peer.credentials))]
        conn.recvmsg.side_effect = [(chunk, credentials, 0, None) for chunk in (b'{', b'"x"', b':1}')]
        with self.assertRaises(s.Refusal):
            b.receive(conn, peer, clock=lambda: next(ticks))
        self.assertEqual([call.args[0] for call in conn.settimeout.call_args_list], [10, 6, 2])
        peer.check.assert_not_called()

    def peer(self, mode='CE CODING SANDBOX'):
        return Mock(initial={'mode':mode})

    def test_restricted_get_refuses_before_catalog_and_auth(self):
        for mode in ['UNCLASSIFIED SESSION','OM Hermes SERVICE','OM Hermes CHAT',
                     'CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)']:
            with patch.object(s,'protected_json') as config,patch.object(s,'Client') as client:
                with self.assertRaises(s.Refusal):b.handle({'operation':'get','alias':'fixture','name':'FIXTURE'},self.peer(mode))
                config.assert_not_called();client.assert_not_called()

    def test_runtime_resolves_server_catalog_only(self):
        c=catalog();c['aliases']['fixture']['secrets']['UNRELATED']=copy.deepcopy(c['aliases']['fixture']['secrets']['FIXTURE'])
        c['aliases']['fixture']['secrets']['UNRELATED']['key']='NOT_ALLOWED'
        with patch.object(s,'protected_json',return_value=c),patch.object(s,'Client') as client:
            client.return_value.fetch.return_value='literal\n${UNCHANGED}'
            self.assertEqual(b.handle({'operation':'runtime','alias':'fixture'},self.peer()),{'ok':True,'values':{'APP_VALUE':'literal\n${UNCHANGED}'}})
            self.assertEqual(client.return_value.fetch.call_count,1)
            self.assertEqual(client.return_value.fetch.call_args.args[0]['key'],'FIXTURE')

    def test_arbitrary_targets_commands_and_admission_refused_before_auth(self):
        for req in [{'operation':'fetch','project':'arbitrary'},
                    {'operation':'runtime','alias':'fixture','command':['id']},
                    {'operation':'runtime','alias':'fixture','project_id':'arbitrary'},
                    {'operation':'runtime','alias':'unknown'}]:
            with patch.object(s,'protected_json',return_value=catalog()),patch.object(s,'Client') as client:
                with self.assertRaises(s.Refusal):b.handle(req,self.peer())
                client.assert_not_called()
        c=catalog();c['aliases']['fixture']['secrets']['FIXTURE']['admitted']=False
        with patch.object(s,'protected_json',return_value=c),patch.object(s,'Client') as client:
            with self.assertRaises(s.Refusal):b.handle({'operation':'runtime','alias':'fixture'},self.peer())
            client.assert_not_called()

    def test_domain_project_id_mismatch_and_recovery_alias_refused(self):
        for target in ['00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000006']:
            c=catalog();c['aliases']['fixture']['secrets']['FIXTURE']['project_id']=target
            with self.assertRaises(s.Refusal):s.checked_catalog(c)

    def test_peer_change_before_auth_stops_fetch(self):
        peer=self.peer();peer.check.side_effect=[None,s.Refusal('changed')]
        with patch.object(s,'protected_json',return_value=catalog()),patch.object(s,'Client') as client:
            with self.assertRaises(s.Refusal):b.handle({'operation':'runtime','alias':'fixture'},peer)
            client.assert_not_called()

    def test_owner_agent_get_is_served_like_the_owner_shell(self):
        for mode in [b.OWNER_MODE,b.OWNER_AGENT_MODE]:
            with self.subTest(mode=mode),patch.object(s,'protected_json',return_value=catalog()),patch.object(s,'Client') as client:
                client.return_value.fetch.return_value='synthetic'
                self.assertEqual(b.handle({'operation':'get','alias':'fixture','name':'FIXTURE'},self.peer(mode)),{'ok':True,'values':{'value':'synthetic'}})
                self.assertEqual(b.handle({'operation':'runtime','alias':'fixture'},self.peer(mode)),{'ok':True,'values':{'APP_VALUE':'synthetic'}})

    def test_peer_facts_refuse_unknown_hermes_and_mismatch(self):
        for mode,nnp in [('UNCLASSIFIED SESSION',0),('OM Hermes SERVICE',1),('OM Hermes CHAT',1),('CE CODING SANDBOX',0),('ORCA CONFINED — ACTIVATION PENDING',0),
                         ('CE ADMIN AGENT — FULL OWNER PRIVILEGE',1),('ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED',1),
                         ('CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)',1)]:
            with self.subTest(mode=mode,nnp=nnp),patch.object(b.pathlib.Path,'read_text',side_effect=['Uid: 1000 1000 1000 1000\nNoNewPrivs: '+str(nnp),'0::/fixture']),patch.object(b,'classify',return_value=mode),patch.object(b.pwd,'getpwnam',return_value=Mock(pw_uid=1000)):
                with self.assertRaises(s.Refusal):b.facts(123,1000)
        # The owner agent through another account, or with a changed id, is refused like any peer.
        for uid_line in ['Uid: 1000 1000 1000 0','Uid: 1001 1001 1001 1001']:
            with self.subTest(uid=uid_line),patch.object(b.pathlib.Path,'read_text',side_effect=[uid_line+'\nNoNewPrivs: 0','0::/fixture']),patch.object(b,'classify',return_value=b.OWNER_AGENT_MODE),patch.object(b.pwd,'getpwnam',return_value=Mock(pw_uid=1000)):
                with self.assertRaises(s.Refusal):b.facts(123,1000)

    def test_peer_facts_accept_owner_contexts_with_nnp_0_and_coding_contexts_with_nnp_1(self):
        for mode,nnp in [(b.OWNER_MODE,0),(b.OWNER_AGENT_MODE,0),('CE CODING SANDBOX',1),('ORCA CONFINED — ACTIVATION PENDING',1),('ORCA TRUSTED OWNER',0)]:
            with self.subTest(mode=mode),patch.object(b.pathlib.Path,'read_text',side_effect=['Uid: 1000 1000 1000 1000\nNoNewPrivs: '+str(nnp),'0::/fixture']),patch.object(b,'classify',return_value=mode),patch.object(b.pwd,'getpwnam',return_value=Mock(pw_uid=1000)):
                self.assertEqual(b.facts(123,1000),{'euid':1000,'mode':mode,'no_new_privileges':nnp,'cgroup':'0::/fixture'})

    def test_sender_credentials_must_match_connector_for_all_bytes(self):
        peer=self.peer();peer.credentials=(123,1000,1000)
        valid=(socket.SOL_SOCKET,socket.SCM_CREDENTIALS,struct.pack('3i',123,1000,1000))
        child=(socket.SOL_SOCKET,socket.SCM_CREDENTIALS,struct.pack('3i',124,1000,1000))
        for ancillary,flags in [([],0),([child],0),([valid,valid],0),([valid],socket.MSG_CTRUNC),([valid],socket.MSG_TRUNC)]:
            conn=Mock();conn.recvmsg.return_value=(b'{}',ancillary,flags,None)
            with self.assertRaises(s.Refusal):b.receive(conn,peer)
        conn=Mock();conn.recvmsg.side_effect=[(b'{',[valid],0,None),(b'}',[child],0,None)]
        with self.assertRaises(s.Refusal):b.receive(conn,peer)
        conn.recvmsg.side_effect=[(b'{}',[valid],0,None),(b'',[],0,None)]
        self.assertEqual(b.receive(conn,peer),{})

    def test_unsupported_peer_pidfd_fails_closed(self):
        conn=Mock();conn.getsockopt.side_effect=OSError('unsupported')
        with patch.object(b,'facts') as facts:
            with self.assertRaises(OSError):b.Peer(conn)
            facts.assert_not_called()

    def test_bootstrap_rejects_owner_group_readability(self):
        import tempfile,pathlib,os,stat
        with tempfile.TemporaryDirectory() as tmp:
            p=pathlib.Path(tmp)/'bootstrap.json';p.write_text('{}')
            real=os.fstat
            def mode(fd):
                actual=real(fd)
                return Mock(st_uid=0,st_gid=1000,st_nlink=1,
                            st_mode=(stat.S_IFREG|0o640) if stat.S_ISREG(actual.st_mode) else (stat.S_IFDIR|0o755))
            with patch.object(s.os,'fstat',side_effect=mode),self.assertRaises(s.Refusal):s.protected_json(p,private=True)

# ---------- the Password Manager's transport and sockets (PES #149) ----------

import json as _json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import types

import om_pm_api as api
import om_password_manager as pm

ROOT = pathlib.Path(__file__).resolve().parents[1]
UIDS = {support.c.OWNER: 1000, 'om-telegram': 965}


def _getpwnam(name):
    if name not in UIDS:
        raise KeyError(name)
    return types.SimpleNamespace(pw_uid=UIDS[name])


def facts(cgroup, uid, nnp, kind=b.BROKER):
    status = 'Uid:\t{0}\t{0}\t{0}\t{0}\nNoNewPrivs:\t{1}\n'.format(uid, nnp)
    with patch.object(b.pathlib.Path, 'read_text', new=lambda path, *a, **k: status if path.name == 'status'
                      else cgroup + '\n'), patch.object(b.pwd, 'getpwnam', side_effect=_getpwnam):
        return b.facts(123, uid, kind)


class PasswordManagerTransport(unittest.TestCase):
    def peer(self, uid=1000):
        peer = Mock()
        peer.credentials = (123, uid, uid)
        return peer

    def receive(self, payload, limit=b.MAX_RECEIVE, uid=1000):
        valid = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 123, uid, uid))
        conn = Mock()
        chunks = [payload[i:i + 65536] for i in range(0, len(payload), 65536)] or [b'']
        conn.recvmsg.side_effect = [(c, [valid], 0, None) for c in chunks] + [(b'', [], 0, None)]
        return b.receive(conn, self.peer(uid), limit)

    def test_each_operation_has_its_own_request_bound(self):
        self.assertEqual(b.MAX_REQUEST, api.MAX_REQUEST)
        self.assertEqual(b.MAX_RECEIVE, max(api.MAX_REQUEST_BY_OP.values()))
        for op, limit in list(api.MAX_REQUEST_BY_OP.items()) + [('pm.get', api.MAX_REQUEST), ('get', api.MAX_REQUEST),
                                                                   ('runtime', api.MAX_REQUEST), ('pm.tree', api.MAX_REQUEST)]:
            base = _json.dumps({'operation': op, 'pad': ''}, separators=(',', ':')).encode()
            fits = _json.dumps({'operation': op, 'pad': 'x' * (limit - len(base))}, separators=(',', ':')).encode()
            over = _json.dumps({'operation': op, 'pad': 'x' * (limit - len(base) + 1)}, separators=(',', ':')).encode()
            with self.subTest(op=op):
                self.assertEqual(len(fits), limit)
                self.assertEqual(self.receive(fits)['operation'], op)
                with self.assertRaises(s.Refusal):
                    self.receive(over)
        # A full-size value, a full-size note and a full-size CSV fit their operations.
        write = {'operation': 'pm.write', 'alias': 'password-manager', 'action': 'note', 'account': '/a/b/c/',
                 'note_b64': api.to_b64('\U0001F600' * (api.MAX_NOTE // 4)), 'expected_version': 2 ** 31 - 1}
        self.assertEqual(self.receive(_json.dumps(write).encode()), write)
        csv = {'operation': 'pm.import', 'alias': 'password-manager', 'mode': 'apply', 'preview_sha256': '0' * 64,
               'csv_b64': base64.b64encode(b'x' * api.MAX_CSV).decode()}
        self.assertEqual(len(self.receive(_json.dumps(csv).encode())['csv_b64']), 4 * ((api.MAX_CSV + 2) // 3))
        for other in ([{'operation': 'pm.import'}] * 2, 'pm.write', None):
            with self.subTest(other=str(other)[:20]), self.assertRaises(s.Refusal):
                self.receive(_json.dumps(other).encode() + b' ' * api.MAX_REQUEST)
        # The relay socket reads at most a confirmation.
        confirm = {'operation': 'pm.confirm', 'pad': 'x' * (api.MAX_REQUEST_BY_OP['pm.confirm'] + 1)}
        with self.assertRaises(s.Refusal):
            self.receive(_json.dumps(confirm).encode(), api.MAX_REQUEST_BY_OP['pm.confirm'], 965)

    def test_answers_are_bounded(self):
        small = b.answer({'operation': 'pm.get'}, {'ok': True, 'result': {'value': '\u00e9'}})
        self.assertEqual(small, '{"ok":true,"result":{"value":"\u00e9"}}'.encode('utf-8'))
        self.assertEqual(b.answer({'operation': 'get'}, {'ok': True, 'values': {'value': 'x'}}),
                         b'{"ok": true, "values": {"value": "x"}}')
        with self.assertRaises(s.Coded) as caught:
            b.answer({'operation': 'pm.tree'}, {'ok': True, 'result': {'x': 'y' * api.MAX_RESPONSE}})
        self.assertEqual(caught.exception.code, 'too_large')
        self.assertEqual(b.MAX_PM_RESPONSE, api.MAX_RESPONSE)
        b.answer({'operation': 'pm.tree'}, {'ok': True, 'result': {'x': 'y' * (b.MAX_RESPONSE * 2)}})
        with self.assertRaises(s.Refusal):
            b.answer({'operation': 'runtime'}, {'ok': True, 'values': {'x': 'y' * b.MAX_RESPONSE}})


class PasswordManagerPeers(unittest.TestCase):
    def test_root_steps_are_served_only_from_their_own_place(self):
        root_step = '0::/om.slice/om-gov.slice/om-govr-0123456789ab-3.service'
        got = facts(root_step, 0, 1)
        self.assertEqual((got['mode'], api.principal(got['mode'], got['cgroup'])), (api.MODE_ROOT_STEP, api.HERMES))
        for cgroup, uid, nnp in ((root_step, 0, 0), ('0::/om.slice/om-gov.slice/om-govx-0123456789ab-3.service', 0, 1),
                                 ('0::/system.slice/om-govr-0123456789ab-3.service/x', 0, 1),
                                 ('0::/user.slice/user-0.slice/session-2.scope', 0, 0), ('0::/init.scope', 0, 0),
                                 ('0::/system.slice/om-hermes-broker@1.service', 0, 0), (root_step, 1000, 1)):
            with self.subTest(cgroup=cgroup, uid=uid, nnp=nnp), self.assertRaises(s.Refusal):
                facts(cgroup, uid, nnp)

    def test_the_relay_socket_serves_the_relay_unit_alone(self):
        relay = '0::/system.slice/om-telegram-relay.service'
        got = facts(relay, 965, 1, b.RELAY)
        self.assertEqual(api.principal(got['mode'], got['cgroup']), api.RELAY)
        for cgroup, uid, nnp in ((relay, 965, 0), (relay, 1000, 1), (relay, 0, 1),
                                 ('0::/system.slice/om-telegram-relay.service.d/x.service', 965, 1),
                                 ('0::/user.slice/user-965.slice/om-telegram-relay.service', 965, 1),
                                 ('0::/om.slice/om-workloads.slice/orca-serve.service', 1000, 1),
                                 ('0::/user.slice/user-1000.slice/session-3.scope', 1000, 0),
                                 ('0::/om.slice/om-gov.slice/om-govr-0123456789ab-3.service', 0, 1)):
            with self.subTest(cgroup=cgroup, uid=uid), self.assertRaises((s.Refusal, KeyError)):
                facts(cgroup, uid, nnp, b.RELAY)
        with self.assertRaises(s.Refusal):
            facts(relay, 965, 1)                               # never on the broker socket

    def test_the_relay_socket_serves_telegram_confirmations_only(self):
        relay = Mock(kind=b.RELAY, initial=facts('0::/system.slice/om-telegram-relay.service', 965, 1, b.RELAY))
        relay.check = Mock()
        confirm = {'operation': 'pm.confirm', 'alias': 'password-manager', 'proposal': 'p' + '0' * 16,
                   'decision': 'confirm', 'channel': 'telegram',
                   'binding': {'account': 'x', 'old_entry': None, 'new_entry': None, 'nonce': '0' * 32}}
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            with patch.object(pm, 'STATE', pathlib.Path(tmp)):
                for request in (dict(confirm, channel='ui'), {'operation': 'pm.tree', 'alias': 'password-manager'},
                                {'operation': 'pm.get', 'alias': 'password-manager', 'name': 'A_B_PASSWORD'},
                                {'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'},
                                {'operation': 'runtime', 'alias': 'fixture'}):
                    with self.subTest(op=request['operation']), patch.object(s, 'protected_json') as config, \
                            self.assertRaises(s.Refusal):
                        b.handle(request, relay, [])
                    config.assert_not_called()
                audit = pm.store().audit_entries()       # refusals: the audit's `other` stream
                self.assertEqual([entry['principal'] for entry in audit], ['relay'] * 3)
                self.assertTrue((pathlib.Path(tmp) / 'pm' / 'audit-other.jsonl').is_file())
                with patch.object(s, 'protected_json', return_value={}), \
                        patch.object(s, 'checked_catalog', side_effect=lambda c: c), \
                        patch.object(pm, 'serve', return_value={'state': 'declined'}) as served:
                    self.assertEqual(b.handle(confirm, relay, []), {'ok': True, 'result': {'state': 'declined'}})
                context = served.call_args.args[2]
                self.assertEqual(context, {'principal': 'relay', 'mode': api.MODE_RELAY,
                                           'unit': 'om-telegram-relay.service', 'socket': b.RELAY})

    def test_the_controller_says_whom_it_acts_for_and_no_one_else_can(self):
        controller = facts('0::/om.slice/om-browser.slice/om-browser-controller.service', 1000, 1)
        peer = Mock(kind=b.BROKER, initial=controller)
        self.assertEqual(b.principal_of({'on_behalf': 'owner_ui'}, peer), api.OWNER_UI)
        self.assertEqual(b.principal_of({'on_behalf': 'orca_agent'}, peer), api.CONTROLLER)
        self.assertEqual(b.principal_of({}, peer), api.CONTROLLER)
        self.assertIsNone(b.principal_of({'on_behalf': ['owner_ui']}, peer))
        orca = Mock(kind=b.BROKER, initial=facts('0::/om.slice/om-workloads.slice/orca-serve.service', 1000, 1))
        self.assertEqual(b.principal_of({'on_behalf': 'owner_ui'}, orca), api.ORCA_AGENT)

    def test_unit_of_names_the_unit_or_session(self):
        for cgroup, unit in (('0::/user.slice/user-1000.slice/session-3.scope', 'session-3.scope'),
                             ('0::/om.slice/om-workloads.slice/orca-serve.service/app.scope', 'orca-serve.service'),
                             ('0::/om.slice/om-gov.slice/om-govr-0123456789ab-3.service', 'om-govr-0123456789ab-3.service'),
                             ('0::/', None), (None, None)):
            self.assertEqual(b.unit_of(cgroup), unit)


class BrokerProcess(unittest.TestCase):
    def test_success_and_receive_refusals_get_the_full_response_send_budget(self):
        # Exercise the actual serve/receive seam: the receive deadline still ends at ten seconds,
        # while a reply sent near that deadline gets its original independent socket timeout.
        credentials = (4242, 1000, 1000)
        ancillary = [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', *credentials))]
        for case in ('success', 'malformed', 'truncated', 'wrong_sender', 'deadline', 'operation_limit'):
            with self.subTest(case=case):
                peer = Mock(credentials=credentials)
                conn = Mock()
                active_timeout = [None]
                sent_timeouts = []
                conn.settimeout.side_effect = lambda value: active_timeout.__setitem__(0, value)
                conn.sendall.side_effect = lambda payload: sent_timeouts.append(active_timeout[0])
                raw = b'{' if case == 'malformed' else b'{"operation":"pm.confirm"}'
                sender = ancillary if case != 'wrong_sender' else [
                    (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 9999, 1000, 1000))]
                flags = socket.MSG_TRUNC if case == 'truncated' else 0
                conn.recvmsg.side_effect = [(raw, sender, flags, None), (b'', [], 0, None)]
                ticks = iter((0, 9.8, 11) if case == 'deadline' else (0, 9.8, 9.8, 9.9, 9.9))
                receive = b.receive
                with patch.object(b.os, 'geteuid', return_value=0), patch.object(b.os, 'dup', return_value=99), \
                        patch.object(b.socket, 'socket', return_value=conn), patch.object(b, 'Peer', return_value=peer), \
                        patch.object(b, 'receive', side_effect=lambda c, p, limit: receive(c, p, limit, clock=lambda: next(ticks))), \
                        patch.object(b, 'request_limit', return_value=1 if case == 'operation_limit' else b.MAX_RECEIVE), \
                        patch.object(b, 'handle', return_value={'ok': True, 'result': {}}) as handle, \
                        patch.object(b.resource, 'setrlimit'):
                    self.assertEqual(b.serve(b.RELAY), 0)
                self.assertEqual(sent_timeouts, [10])
                peer.close.assert_called_once_with()
                if case == 'success':
                    handle.assert_called_once()
                else:
                    handle.assert_not_called()

    def test_work_deferred_after_the_answer_runs_once_the_connection_closed(self):
        events = []

        class Conn:
            def __init__(self, fileno):
                pass

            def settimeout(self, value):
                pass

            def setsockopt(self, *args):
                pass

            def sendall(self, payload):
                events.append(('answer', _json.loads(payload)))

            def shutdown(self, how):
                events.append(('shutdown', how))

            def close(self):
                events.append(('closed',))

        peer = Mock()

        def handle(request, peer, defer):
            defer.append(lambda check: (check(), events.append(('deferred',))))
            defer.append(lambda check: (_ for _ in ()).throw(RuntimeError('a deferred step failed')))
            defer.append(lambda check: events.append(('still runs',)))
            return {'ok': True, 'result': {'state': 'applied'}}
        with patch.object(b.os, 'geteuid', return_value=0), patch.object(b.os, 'dup', return_value=99), \
                patch.object(b.socket, 'socket', side_effect=lambda fileno: Conn(fileno)), \
                patch.object(b, 'Peer', return_value=peer), \
                patch.object(b, 'receive', return_value={'operation': 'pm.confirm'}), \
                patch.object(b, 'handle', side_effect=handle), patch.object(b.resource, 'setrlimit'), \
                patch.object(b, 'detach_stdio', side_effect=lambda: events.append(('stdio detached',))):
            self.assertEqual(b.serve(b.RELAY), 0)
        # The client sees the end of the answer before anything deferred runs: stdin and stdout share the socket.
        self.assertEqual(events, [('answer', {'ok': True, 'result': {'state': 'applied'}}),
                                  ('shutdown', socket.SHUT_RDWR), ('stdio detached',), ('closed',),
                                  ('deferred',), ('still runs',)])
        peer.close.assert_called_once_with()
        # A refused request runs nothing it deferred.
        events.clear()

        def refuse(request, peer, defer):
            defer.append(lambda check: events.append(('deferred',)))
            raise s.Coded('proposal_stale')
        with patch.object(b.os, 'geteuid', return_value=0), patch.object(b.os, 'dup', return_value=99), \
                patch.object(b.socket, 'socket', side_effect=lambda fileno: Conn(fileno)), \
                patch.object(b, 'Peer', return_value=peer), \
                patch.object(b, 'receive', return_value={'operation': 'pm.confirm'}), \
                patch.object(b, 'handle', side_effect=refuse), patch.object(b.resource, 'setrlimit'):
            b.serve(b.RELAY)
        self.assertEqual(events, [('answer', {'ok': False, 'code': 'proposal_stale'}), ('closed',)])
        # An applied request whose answer was lost still runs what it deferred: the change is committed.
        events.clear()

        class Gone(Conn):
            def sendall(self, payload):
                raise BrokenPipeError(32, 'Broken pipe')
        with patch.object(b.os, 'geteuid', return_value=0), patch.object(b.os, 'dup', return_value=99), \
                patch.object(b.socket, 'socket', side_effect=lambda fileno: Gone(fileno)), \
                patch.object(b, 'Peer', return_value=peer), \
                patch.object(b, 'receive', return_value={'operation': 'pm.confirm'}), \
                patch.object(b, 'handle', side_effect=handle), patch.object(b.resource, 'setrlimit'), \
                patch.object(b, 'detach_stdio', side_effect=lambda: events.append(('stdio detached',))):
            b.serve(b.RELAY)
        self.assertEqual(events, [('shutdown', socket.SHUT_RDWR), ('stdio detached',), ('closed',), ('deferred',),
                                  ('still runs',)])
        expired = []
        b.run_deferred([lambda check: check(), lambda check: expired.append('ran')], time.monotonic() - 1)
        self.assertEqual(expired, ['ran'], 'a step out of time stops; the next still gets its chance to record')

    def test_the_entry_modes(self):
        entry = (ROOT / 'kit/bin/om-secrets-broker').read_text()
        for mode, target in (('', 'serve'), ('relay', 'serve'), ('adopt', 'adopt')):
            with self.subTest(mode=mode):
                self.assertIn(target, entry)
        script = ROOT / 'kit/bin/om-secrets-broker'
        for argv in (['extra'], ['relay', 'x'], ['--relay']):
            with self.subTest(argv=argv):
                result = subprocess.run([sys.executable, '-I', str(script), *argv], capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 2)
        result = subprocess.run([sys.executable, '-I', str(script), 'adopt'], capture_output=True, timeout=30)
        self.assertEqual((result.returncode, _json.loads(result.stdout)), (3, {'adoption': 'refused', 'code': 'refused'}))
        result = subprocess.run([sys.executable, '-I', str(script), 'relay'], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 3)                 # not root: nothing served

    def test_adoption_mode_reports_codes_only(self):
        with patch.object(b.os, 'geteuid', return_value=0), patch.object(b.resource, 'setrlimit'), \
                patch.object(s, 'protected_json', return_value={}), patch.object(s, 'checked_catalog', side_effect=lambda c: c), \
                patch.object(pm, 'adopt', return_value={'generation': 1, 'partitions': {}, 'values_emitted': False}), \
                patch('builtins.print') as printed:
            self.assertEqual(b.adopt(), 0)
        self.assertEqual(_json.loads(printed.call_args.args[0])['adoption'], 'ran')
        for error, code in ((s.Coded('store_corrupt'), 'store_corrupt'), (FileNotFoundError(), 'not_bound'),
                            (RuntimeError('synthetic-sentinel-value-7Q'), 'refused')):
            with self.subTest(code=code), patch.object(b.os, 'geteuid', return_value=0), \
                    patch.object(b.resource, 'setrlimit'), patch.object(s, 'protected_json', return_value={}), \
                    patch.object(s, 'checked_catalog', side_effect=lambda c: c), \
                    patch.object(pm, 'adopt', side_effect=error), patch('builtins.print') as printed:
                self.assertEqual(b.adopt(), 3)
            self.assertEqual(_json.loads(printed.call_args.args[0]), {'adoption': 'refused', 'code': code})


class Units(unittest.TestCase):
    def unit(self, name):
        import om_settings
        return om_settings.render_unit_template((ROOT / 'kit/templates' / name).read_text())

    SANDBOX = ('User=root', 'CapabilityBoundingSet=', 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=yes',
               'PrivateTmp=yes', 'PrivateDevices=yes', 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6',
               'RestrictSUIDSGID=yes', 'RestrictNamespaces=yes', 'LockPersonality=yes', 'LimitCORE=0', 'UMask=0077',
               'InaccessiblePaths=-/run/dbus -/run/systemd/private -/run/user -/root', 'MemoryMax=128M',
               'StateDirectory=om-secrets-broker', 'StateDirectoryMode=0700')

    def test_every_broker_program_unit_keeps_the_sandbox(self):
        for name in ('om-secrets-broker@.service', 'om-secrets-relay@.service', 'om-pm-adopt.service'):
            text = self.unit(name)
            for line in self.SANDBOX:
                with self.subTest(unit=name, line=line):
                    self.assertIn('\n' + line + '\n', text)
            # R12 c (PES #149 PR B): the request unit alone may write OM Browser's managed-policy folder, for the one
            # certificate window file; the relay and adoption units write nothing outside the state folder.
            writable = [line for line in text.splitlines() if line.startswith('ReadWritePaths')]
            self.assertEqual(writable, ['ReadWritePaths=-/etc/om/browser-policies']
                             if name == 'om-secrets-broker@.service' else [])
            self.assertNotIn('AmbientCapabilities', text)
        self.assertIn('\nExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-secrets-broker\n',
                      self.unit('om-secrets-broker@.service'))
        self.assertIn('\nExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-secrets-broker relay\n',
                      self.unit('om-secrets-relay@.service'))
        adopt = self.unit('om-pm-adopt.service')
        self.assertIn('\nExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-secrets-broker adopt\n', adopt)
        self.assertIn('\nType=oneshot\n', adopt)
        self.assertIn('\nStandardError=null\n', adopt)
        self.assertNotIn('[Install]', adopt, 'adoption runs only when started')

    def test_only_the_broker_reaches_the_relay_and_only_by_group(self):
        broker = self.unit('om-secrets-broker@.service')
        self.assertIn('\nSupplementaryGroups=om-admin om-browser-auth\n', broker)
        self.assertIn('\nCapabilityBoundingSet=\n', broker)
        for name in ('om-secrets-relay@.service', 'om-pm-adopt.service'):
            self.assertNotIn('SupplementaryGroups', self.unit(name))
        relay = self.unit('om-telegram-relay.service')
        self.assertIn('RuntimeDirectoryMode=0710', relay)            # the folder: 0710, group om-browser-auth
        self.assertIn('group om-admin', relay)                       # the control socket: 0660 to om-admin

    def test_the_relay_socket_is_root_and_the_relays_group(self):
        text = self.unit('om-secrets-relay.socket')
        for line in ('ListenStream=/run/om-secrets/relay.sock', 'SocketUser=root', 'SocketGroup=om-telegram',
                     'SocketMode=0660', 'PassCredentials=yes', 'Accept=yes'):
            self.assertIn('\n' + line + '\n', text)
        broker = self.unit('om-secrets-broker.socket')
        self.assertIn('\nListenStream=/run/om-secrets/broker.sock\n', broker)
        self.assertIn(f'\nSocketGroup={support.c.OWNER}\n', broker)


if __name__=='__main__':unittest.main()
