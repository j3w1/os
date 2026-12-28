"""Security tests for `om_admin_callers.py` and `om_operation_cli.py` (R10)."""
import contextlib
import copy
import fcntl
import io
import json
import os
import time
import types
import unittest
from unittest.mock import Mock, patch

import support
import om_admin as adm
import om_admin_callers as callers
import om_admin_capabilities as caps
import om_admin_families as families
import om_admin_store as st
import om_core as c
import om_decisions as decisions
import om_operation_cli as cli
import om_telegram_results as work
from om_owner_requests import Refused
from om_roles_thin import RoleRecords, placement
from test_admin import AdminCase


class Peer:
    uid, pid = 1000, 301

    def __init__(self):
        self.checks, self.exited = 0, False

    def check(self):
        self.checks += 1
        if self.exited:
            raise adm.Refusal('caller', 'The pinned connector exited.')


class Native:
    def __init__(self, case):
        self.case, self.terminals, self.runs, self.calls = case, {}, {}, []
        self.routes, self.hook = {}, None

    def unlocked(self):
        with open(self.case.store.lock_path, 'rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def orca(self, *args, **kw):
        self.unlocked()
        self.calls.append(args)
        if args[:2] == ('terminal', 'show'):
            value = copy.deepcopy(self.terminals.get(args[-1]))
            if self.hook:
                hook, self.hook = self.hook, None
                hook()
            return {'ok': value is not None, 'result': {'terminal': value}}
        if args[:2] == ('orchestration', 'run-show'):
            return {'ok': True, 'result': {'run': {'id': args[-1], 'coordinator_handle': self.runs.get(args[-1])}}}
        if args[:2] == ('terminal', 'create'):
            return {'ok': True, 'result': {'terminal': {'handle': 'term_relay'}}}
        raise AssertionError(args)

    def status(self, action, role, project=None, **kw):
        self.unlocked()
        row = self.case.roles.get(role, project=project)
        return {'outcome': 'succeeded', 'native_state': 'live', 'record': row, 'observed_at': time.time(),
                'effective_route': self.routes.get(row['terminal'])}


class CallerTests:
    """Shared role/terminal/sender fixture helpers imported by `test_confirm_cards` and `CallerSecurityTests`."""

    def _role(self, role, project=None):
        slot = role + ('-' + project.replace('.', '-') if project else '')
        route = dict(support.role_route(role))
        row = {'schema': 'ce-role/v1', **placement(role, project), 'state': 'running',
               'terminal': 'term_' + slot, 'run': 'run_' + slot, 'incarnation': 'inc-' + slot, 'host': 'local',
               'requested_route': route, 'effective_route': route,
               'boot_id': 'boot-1', 'orca_invocation': 'orca-1', 'orca_runtime': 'runtime-1',
               'provider_session': None, 'provider_process': None}
        self.roles.change(role, project, lambda r: None, create=row)
        self._terminal(row, route['agent'])
        self.native.routes[row['terminal']] = route
        return work.target_ref(row)

    def _terminal(self, row, agent):
        self.native.runs[row['run']] = row['terminal']
        self.native.terminals[row['terminal']] = {'handle': row['terminal'], 'incarnationId': row['incarnation'],
            'executionHostId': 'local', 'agentIdentity': agent, 'worktreePath': row['worktree'],
            'tabId': 'tab', 'leafId': row['terminal'], 'connected': True, 'orphaned': False}

    def sender(self, role='director', project=None):
        row = self.roles.get(role, project=project)
        return {'handle': row['terminal'], 'pane': 'tab:' + row['terminal']}

    def send(self, req, who=None, peer=True):
        return self.admin.internal(req, who or {'kind': 'orca-question'}, self.peer if peer else None)

    def handover(self, *args, **kwargs):
        raise NotImplementedError('Path B handover removed in R3')

    def one_off(self, *args, **kwargs):
        raise NotImplementedError('Projectless one_off removed in R3')


class CallerSecurityTests(CallerTests, AdminCase):
    def test_standing_user_manager_pin_needs_a_trusted_pid1_reply_and_kernel_identity(self):
        import subprocess
        import om_hermes_broker as broker
        import om_roles_thin as roles

        row = {'pid': 730, 'uid': 1055, 'parent': 1, 'start_ticks': '65'}
        with (patch.object(broker.os, 'geteuid', return_value=0),
              patch('om_core.uidgid', return_value=(1055, 1055)),
              patch.object(broker.subprocess, 'run') as run,
              patch.object(roles, 'process_stat', return_value=row) as stat):
            run.return_value = types.SimpleNamespace(returncode=0, stdout=b'730\n')
            self.assertEqual(broker._standing_user_manager(time.monotonic() + 4),
                             {'pid': 730, 'start_ticks': '65'})
            self.assertEqual(run.call_args.args[0],
                             ['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', '--',
                              'user@1055.service'])
            self.assertLessEqual(run.call_args.kwargs['timeout'], 0.25)
            stat.assert_called_once_with(730)
            for code, stdout in ((0, b'0'), (0, b'1'), (0, b'730\n731'), (1, b'730')):
                with self.subTest(code=code, stdout=stdout):
                    run.return_value = types.SimpleNamespace(returncode=code, stdout=stdout)
                    stat.reset_mock()
                    self.assertIsNone(broker._standing_user_manager(time.monotonic() + 4))
                    stat.assert_not_called()
            run.return_value = types.SimpleNamespace(returncode=0, stdout=b'730')
            for wrong in ({'uid': 1056}, {'parent': 2}):
                stat.return_value = {**row, **wrong}
                self.assertIsNone(broker._standing_user_manager(time.monotonic() + 4))
            run.side_effect = subprocess.TimeoutExpired('systemctl', 0.25)
            self.assertIsNone(broker._standing_user_manager(time.monotonic() + 4))

    def test_standing_observer_retries_if_pid1_starts_the_user_manager_during_admission(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        manager = {'pid': 730, 'start_ticks': '65'}
        session = {'740': {'scope': 'session-9.scope', 'start_ticks': '64'}}
        proof = {'process': {'pid': 600, 'start_ticks': '62'}, 'pane_key': 'tab:leaf'}
        with (patch.object(roles, 'settled_standing_role', return_value=True),
              patch.object(broker, '_standing_user_manager', side_effect=[None, manager]) as pin,
              patch.object(broker, '_standing_ssh_sessions', side_effect=[{}, session]),
              patch.object(broker, '_role_provider_observation', side_effect=[
                  (1, b'rebind_process_unverified pid=730 field=cwd cause=permission_denied\n', b''),
                  (0, json.dumps(proof).encode(), b''),
              ]) as observe):
            self.assertEqual(broker.standing_role_read({}, timeout=4), proof)
            self.assertEqual([json.loads(call.args[1])['user_manager'] for call in observe.call_args_list],
                             [None, manager])
            self.assertEqual([json.loads(call.args[1])['ssh_sessions'] for call in observe.call_args_list],
                             [{}, session])
            self.assertEqual(pin.call_args_list[0], pin.call_args_list[1])
            self.assertLessEqual(observe.call_args_list[1].args[2], observe.call_args_list[0].args[2])

        with (patch.object(roles, 'settled_standing_role', return_value=True),
              patch.object(broker.time, 'monotonic', return_value=100.0) as clock,
              patch.object(broker, '_standing_user_manager', side_effect=[None, manager]),
              patch.object(broker, '_standing_ssh_sessions', side_effect=[{}, session]),
              patch.object(broker, '_role_provider_observation') as observe):
            def expire(*_args):
                clock.return_value = 104.0
                return (1, b'rebind_process_unverified pid=730 field=cwd cause=permission_denied\n', b'')

            observe.side_effect = expire
            with self.assertRaisesRegex(broker.Refusal, 'observation refused'):
                broker.standing_role_read({}, timeout=4)
            observe.assert_called_once()

    def test_standing_admission_retries_observer_timeout_once_and_reports_process_census_timeout_with_elapsed(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        process = {'pid': 305, 'start_ticks': '25'}
        route = roles.default_route('lead', 'os')
        row = self.roles.change('lead', 'os', lambda record: record.update(
            boot_id=boot, provider_session='33333333-3333-4333-8333-333333333333',
            provider_process=process, status_nonce='2' * 32,
            requested_route=route, effective_route=route))
        lead_sender = self.sender('lead', 'os')
        proof = {'process': process, 'pane_key': lead_sender['pane']}

        def restricted_process_read(*_args, **_kwargs):
            try:
                raise PermissionError(13, 'Fixture admission reader cannot inspect owner process')
            except PermissionError:
                raise roles.RoleProblem('held', 'rebind_process_unverified', 'Process read failed.') from None

        timed_out_reply = (1, b'', b'\nbounded observation om-hermes-observe-123456789abc timed out')
        good_reply = (0, json.dumps(proof).encode(), b'')

        with (patch.object(st, 'boot_id', return_value=boot),
              patch.object(roles.c, 'uidgid', return_value=(self.peer.uid, self.peer.uid)),
              patch.object(roles, 'process_stat', return_value={**process, 'uid': self.peer.uid}),
              patch.object(roles, 'standing_role_process', side_effect=restricted_process_read),
              patch.object(broker, '_standing_user_manager', return_value=None),
              patch.object(broker, '_standing_ssh_sessions', return_value={})):
            # Attempt 1 times out at <=5s; attempt 2 retries with longer bound (>5s, <=20s) and succeeds.
            with patch.object(broker, 'owner_unit', side_effect=[timed_out_reply, good_reply]) as observe:
                observed = callers._verified_standing_caller(row, deadline=time.monotonic() + 60, checkpoint='current')
            self.assertEqual(observed, proof)
            self.assertEqual(observe.call_count, 2)
            self.assertLessEqual(observe.call_args_list[0].kwargs['timeout'], 5)
            self.assertGreater(observe.call_args_list[1].kwargs['timeout'], 5)
            self.assertLessEqual(observe.call_args_list[1].kwargs['timeout'], 20)

            # When both attempts time out (expired or killed), report process_census_timeout with elapsed time.
            for second_reply in (timed_out_reply, (137, b'', b'')):
                with (self.subTest(second_reply=second_reply),
                      patch.object(broker, 'owner_unit', side_effect=[timed_out_reply, second_reply]) as observe,
                      self.assertLogs('om_admin_callers', level='WARNING') as journal):
                    with self.assertRaises(Refused) as caught:
                        callers._verified_standing_caller(row, deadline=time.monotonic() + 60, checkpoint='current')
                self.assertEqual(observe.call_count, 2)
                self.assertEqual(caught.exception.release_seat_reason, 'process_census_timeout')
                self.assertRegex(str(caught.exception), r'could not be verified \(timeout\) after \d+\.\d{2}s\.')
                self.assertEqual(len(journal.output), 1)
                self.assertIn('reason=observe_timeout', journal.output[0])
                self.assertRegex(journal.output[0], r'elapsed_s=\d+\.\d{2}\Z')

            # Tight caller deadline (<=5s): no futile shorter retry.
            with (patch.object(broker, 'owner_unit', side_effect=[timed_out_reply]) as observe,
                  self.assertLogs('om_admin_callers', level='WARNING')):
                with self.assertRaises(Refused) as caught:
                    callers._verified_standing_caller(row, deadline=time.monotonic() + 4.0, checkpoint='current')
            self.assertEqual(observe.call_count, 1)
            self.assertEqual(caught.exception.release_seat_reason, 'process_census_timeout')

            # a1.4: typed rebind_process_unverified cause=timeout from confined scan is retried once with longer budget.
            typed_census_timeout = (1, b'rebind_process_unverified pid=unknown field=inventory cause=timeout\n', b'')
            with patch.object(broker, 'owner_unit', side_effect=[typed_census_timeout, good_reply]) as observe:
                observed = callers._verified_standing_caller(row, deadline=time.monotonic() + 60, checkpoint='current')
            self.assertEqual(observed, proof)
            self.assertEqual(observe.call_count, 2)
            self.assertGreater(observe.call_args_list[1].kwargs['timeout'], 5)

            # a1.3: retry proof arriving after the caller's absolute deadline (108.10 > 108.00) is rejected as timeout.
            clock = [100.0]

            def slow_retry_past_deadline(*args, **kwargs):
                if clock[0] < 103.0:
                    clock[0] = 103.0
                    return timed_out_reply
                clock[0] = 108.10
                return good_reply

            with (patch.object(callers.time, 'monotonic', side_effect=lambda: clock[0]),
                  patch.object(broker.time, 'monotonic', side_effect=lambda: clock[0]),
                  patch.object(broker, 'owner_unit', side_effect=slow_retry_past_deadline),
                  self.assertLogs('om_admin_callers', level='WARNING')):
                with self.assertRaises(Refused) as caught:
                    callers._verified_standing_caller(row, deadline=108.00, checkpoint='current')
            self.assertEqual(caught.exception.release_seat_reason, 'process_census_timeout')

            # a2.4: read_cleanup_unknown stays non-retryable and surfaces timeout + unresolved cleanup.
            with (patch.object(broker, 'owner_unit', side_effect=broker.ReadCleanupUnknown('om-hermes-observe-123456789abc')) as observe,
                  self.assertLogs('om_admin_callers', level='WARNING')):
                with self.assertRaises(Refused) as caught:
                    callers._verified_standing_caller(row, deadline=time.monotonic() + 60, checkpoint='current')
            self.assertEqual(observe.call_count, 1)
            self.assertEqual(caught.exception.release_seat_reason, 'process_census_timeout')
            self.assertIn('cleanup could not be confirmed', str(caught.exception))

    def test_standing_ssh_sessions_pin_only_loginds_remote_ssh_root_leader(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        result = (b'User=1055\nRemote=yes\nService=sshd\nScope=session-9.scope\nLeader=740\n\n'
                  b'User=1055\nRemote=no\nService=systemd-user\nScope=session-10.scope\nLeader=741\n')
        leader = {'pid': 740, 'uid': 0, 'session': 740, 'group': 740, 'start_ticks': '64'}
        with (patch.object(broker.os, 'geteuid', return_value=0),
              patch('om_core.uidgid', return_value=(1055, 1055)),
              patch.object(broker.subprocess, 'run') as run,
              patch.object(roles, 'process_stat', return_value=leader) as stat):
            replies = [types.SimpleNamespace(returncode=0, stdout=payload) for payload in (b'9 10\n', result)]
            run.side_effect = replies
            self.assertEqual(broker._standing_ssh_sessions(time.monotonic() + 4),
                             {'740': {'scope': 'session-9.scope', 'start_ticks': '64'}})
            self.assertEqual(run.call_args_list[0].args[0][-1], '1055')
            stat.assert_called_once_with(740, include_session=True)
            run.side_effect = replies
            stat.return_value = dict(leader, uid=1055)
            self.assertEqual(broker._standing_ssh_sessions(time.monotonic() + 4), {})

    """Comprehensive security tests covering surviving `om_admin_callers.py` boundaries."""

    def setUp(self):
        super().setUp()
        self.set_up()
        relay = self.admin.relay
        self.admin.relay = lambda req: dict(relay(req), **({'message_id': 501} if req.get('op') == 'notice.send' else {}))
        self.roles = RoleRecords(self.store)
        self.native, self.peer = Native(self), Peer()
        self.flow = callers.CallerFlow(self.admin, roles=self.roles, native=self.native)
        self.admin._caller_flow = self.flow
        self._role('director')
        self._role('director')
        for project in self.admin.registered:
            self._role('lead', project)

    def test_release_check_reports_all_running_claude_seats_without_admitting_operations(self):
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        standby = dict(boot_id=boot, provider_session='22222222-2222-4222-8222-222222222222',
                       status_nonce='1' * 32)
        director_route = roles.ROUTES['director']
        self.roles.change('director', None, lambda row: row.update(
            standby, requested_route=director_route, effective_route=director_route))
        self.roles.change('lead', 'os', lambda row: row.update(standby))
        self.roles.change('lead', 'example.com', lambda row: row.update(state='parked'))
        self.roles.change('lead', 'pod', lambda row: row.update(effective_route={
            'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}))
        old_roles = self.roles.inspect_rows()
        old_ops = self.store.list()

        def provider(row, **kw):
            self.native.unlocked()
            if row['role'] == 'lead':
                raise PermissionError('the admission service cannot inspect this provider')
            return {'process': {'pid': 300, 'start_ticks': '15'}}

        with patch.object(st, 'boot_id', return_value=boot), \
                patch.object(roles, 'standing_role_process', side_effect=provider) as observed:
            result = callers.release_seat_admission(self.admin)
        self.assertEqual(result, {'ok': True, 'inventory_complete': True, 'seats': [
            {'seat': 'Director', 'passed': True},
            {'seat': 'os lead', 'passed': False, 'reason': 'binding_unverified'}]})
        self.assertEqual(observed.call_count, 2)
        self.assertEqual(self.roles.inspect_rows(), old_roles)
        self.assertEqual(self.store.list(), old_ops)
        self.assertEqual(self.launches(), [])

    def test_detached_release_reads_only_the_verified_bound_dev_lead_capabilities(self):
        lead = self.roles.get('lead', 'os')
        sender = self.sender('lead', 'os')
        request = {'v': 1, 'op': 'operation.capabilities', 'sender': sender}
        expected = self.send(request)
        old_ops = self.store.list()
        with patch.object(callers.os, 'geteuid', return_value=0):
            self.assertEqual(callers.release_lead_capabilities(self.admin, lead['run']), expected)
            with self.assertRaisesRegex(Refused, 'no longer owns'):
                callers.release_lead_capabilities(self.admin, 'run_other')
            self.native.runs[lead['run']] = 'term_other'
            with self.assertRaises(Refused):
                callers.release_lead_capabilities(self.admin, lead['run'])
            # A settled standing provider can still be alive after Orca routes its Run elsewhere.
            self.roles.change('lead', 'os', lambda row: row.update(
                boot_id='11111111-1111-4111-8111-111111111111', provider_session='22222222-2222-4222-8222-222222222222',
                status_nonce='3' * 32))
            with (patch('om_roles_thin.settled_standing_role', return_value=True),
                  patch.object(callers, '_verified_standing_caller') as proof,
                  self.assertRaisesRegex(Refused, 'could not verify the original lead')):
                callers.release_lead_capabilities(self.admin, lead['run'])
            proof.assert_called_once()
        self.assertEqual(self.store.list(), old_ops)
        self.assertEqual(self.launches(), [])

    def test_release_check_socket_only_accepts_fixed_request_from_root(self):
        import resource
        import om_peer
        from om_owner_requests import SOCKET

        conn = Mock()
        conn.getsockname.return_value = str(SOCKET)
        request = {'v': 1, 'op': 'roles.admission-check'}
        expected = {'ok': True, 'inventory_complete': True, 'seats': []}
        for uid, payload, files, accepted in (
                (0, request, [], True),
                (0, dict(request, output_pipe=[1, 140]), [], True),
                (0, dict(request, output_pipe=[True, 140]), [], False),
                (0, dict(request, output_pipe=None), [], False),
                (0, dict(request, sender=self.sender()), [], False),
                (0, request, [42], False),
                (0, {'v': 1, 'op': 'operation.capabilities', 'sender': self.sender()}, [], False),
                (1000, request, [], False)):
            with self.subTest(uid=uid, payload=payload, descriptors=bool(files)):
                def peer_for(socket, facts):
                    return Mock(initial=facts(301, uid))

                facts = {'uids': [uid] * 4, 'cgroup': '/test.scope', 'no_new_privileges': 0}
                with (patch.object(om_peer, 'accepted', return_value=conn),
                      patch.object(om_peer, 'Peer', side_effect=peer_for),
                      patch.object(om_peer, 'proc_facts', return_value=facts),
                      patch('om_release.require_seat_admission_peer', return_value='a' * 32),
                      patch.object(adm.c, 'uidgid', return_value=(1000, 1000)),
                      patch.object(adm, 'receive_internal', return_value=(json.dumps(payload), files)),
                      patch.object(adm, 'Admin', return_value=self.admin),
                      patch.object(adm.os, 'close'),
                      patch.object(resource, 'setrlimit'),
                      patch.object(om_peer, 'send_json') as reply,
                      patch.object(callers, 'release_seat_admission', return_value=expected) as probe):
                    self.assertEqual(adm.serve_internal(), 0)
                self.assertIs(reply.call_args.args[1]['ok'], accepted)
                self.assertEqual(probe.call_count, int(accepted))
                if accepted:
                    self.assertEqual(probe.call_args.kwargs['output_pipe'], payload.get('output_pipe'))

    def test_owner_socket_refuses_unpinned_root_before_reading_any_request(self):
        import resource
        import om_peer
        from om_owner_requests import SOCKET

        conn = Mock()
        conn.getsockname.return_value = str(SOCKET)
        boot = 'aaaaaaaa-1111-4111-8111-111111111111'
        pid = 301
        pin = {'pid': pid, 'start_ticks': '550', 'boot_id': boot}
        active = {'id': 'a' * 32, 'role': 'dev', 'phase': 'record', 'status': 'running',
                  'seat_admission_peer': pin}
        valid = b'{"v":1,"op":"roles.admission-check"}'
        verdict = {'ok': True, 'inventory_complete': True, 'seats': []}
        lead_receipt = {**active, 'status': 'complete', 'seat_admission_peer': {**pin, 'lead_run': 'run_lead'}}
        capabilities = {'ok': True, 'capabilities': []}

        def peer_for(_socket, facts):
            return Mock(initial=facts(pid, 0))

        for case, receipt, payload in (
            ('no transaction', None, b''),
            ('boot changed', {**active, 'seat_admission_peer': {**pin, 'boot_id': 'older-boot'}}, b''),
            ('unrelated PID', {**active, 'seat_admission_peer': {**pin, 'pid': pid + 1}}, b''),
            ('PID reused', {**active, 'seat_admission_peer': {**pin, 'start_ticks': '549'}}, b''),
            ('pinned installer', active, valid),
            ('transaction complete', {**active, 'status': 'complete'}, b''),
            ('detached lead', lead_receipt, b'{"v":1,"op":"operation.capabilities"}'),
            ('detached lead with supplied identity', lead_receipt,
             b'{"v":1,"op":"operation.capabilities","run":"run_other"}'),
            ('detached lead wrong operation', lead_receipt, valid),
        ):
            with (self.subTest(case=case),
                  patch.object(om_peer, 'accepted', return_value=conn),
                  patch.object(om_peer, 'Peer', side_effect=peer_for),
                  patch.object(om_peer, 'proc_facts', return_value={
                      'uids': [0] * 4, 'cgroup': '/test.scope', 'no_new_privileges': 0}),
                  patch('om_release.read_release_receipt', return_value=receipt),
                  patch('om_core.boot_id', return_value=boot),
                  patch('om_roles_thin.process_stat', return_value={'pid': pid, 'start_ticks': '550'}),
                  patch.object(adm, 'receive_internal', return_value=(payload, [])) as receive,
                  patch.object(adm, 'Admin', return_value=self.admin),
                  patch.object(resource, 'setrlimit'),
                  patch.object(om_peer, 'send_json') as reply,
                  patch.object(callers, 'release_lead_capabilities', return_value=capabilities) as lead,
                  patch.object(callers, 'release_seat_admission', return_value=verdict) as admission):
                self.assertEqual(adm.serve_internal(), 0)
                if case == 'pinned installer':
                    receive.assert_called_once()
                    admission.assert_called_once()
                    self.assertEqual(reply.call_args.args[1], verdict)
                elif case == 'detached lead':
                    receive.assert_called_once()
                    lead.assert_called_once_with(self.admin, 'run_lead')
                    self.assertEqual(reply.call_args.args[1], capabilities)
                elif case.startswith('detached lead'):
                    receive.assert_called_once()
                    lead.assert_not_called()
                    admission.assert_not_called()
                    self.assertEqual(reply.call_args.args[1]['error'], 'request')
                else:
                    receive.assert_not_called()
                    admission.assert_not_called()
                    self.assertEqual(reply.call_args.args[1]['error'], 'caller')

    def test_release_check_holds_for_pending_claude_launches(self):
        import om_roles_thin as roles

        for role, project in [('director', None), *[('lead', p) for p in self.admin.registered]]:
            self.roles.change(role, project, lambda row: row.update(state='parked'))
        self.roles.change('lead', 'os', lambda row: row.update(
            state='starting', pending={'kind': 'role_launch', 'route': roles.ROUTES['lead']}))
        self.roles.change('lead', 'pod', lambda row: row.update(
            state='unstarted', pending={'kind': 'role_launch', 'action': 'switch'}))
        with patch.object(roles, 'standing_role_process') as inspect:
            result = callers.release_seat_admission(self.admin)
        self.assertEqual(result, {'ok': True, 'inventory_complete': False, 'seats': [
            {'seat': 'os lead', 'passed': False, 'reason': 'seat_unsettled'},
            {'seat': 'pod lead', 'passed': False, 'reason': 'seat_unsettled'}]})
        inspect.assert_not_called()

    def test_release_check_holds_when_claude_lead_starts_during_director_check(self):
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        binding = dict(boot_id=boot, provider_session='22222222-2222-4222-8222-222222222222',
                       status_nonce='1' * 32, requested_route=roles.ROUTES['director'],
                       effective_route=roles.ROUTES['director'])
        self.roles.change('director', None, lambda row: row.update(binding))
        for project in self.admin.registered:
            self.roles.change('lead', project, lambda row: row.update(state='parked'))

        def provider(row, **kw):
            self.roles.change('lead', 'os', lambda current: current.update(state='running'))
            return {'process': {'pid': 300, 'start_ticks': '15'}}

        with patch.object(st, 'boot_id', return_value=boot), \
                patch.object(roles, 'standing_role_process', side_effect=provider):
            result = callers.release_seat_admission(self.admin)
        self.assertEqual(result, {'ok': True, 'inventory_complete': False,
                                  'seats': [{'seat': 'Director', 'passed': True}]})

    def test_release_check_uses_bounded_owner_observation_when_sandbox_cannot_read_provider(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        process = {'pid': 300, 'start_ticks': '15'}
        route = roles.ROUTES['director']
        self.roles.change('director', None, lambda row: row.update(
            boot_id=boot, provider_session='22222222-2222-4222-8222-222222222222', provider_process=process,
            status_nonce='1' * 32, requested_route=route, effective_route=route))
        for project in self.admin.registered:
            self.roles.change('lead', project, lambda row: row.update(state='parked'))

        def restricted(*args, **kwargs):
            try:
                raise PermissionError('sandbox denied process read')
            except PermissionError:
                raise roles.RoleProblem('held', 'rebind_process_unverified', 'Process read failed.') from None

        reply = (0, json.dumps({'process': process, 'pane_key': None}).encode(), b'')
        with (patch.object(st, 'boot_id', return_value=boot),
              patch.object(roles, 'standing_role_process', side_effect=restricted),
              patch.object(roles, 'process_stat', return_value={**process, 'uid': self.peer.uid}),
              patch.object(callers.c, 'uidgid', return_value=(self.peer.uid, self.peer.uid)),
              patch.object(broker, 'owner_unit', return_value=reply) as observe):
            result = callers.release_seat_admission(self.admin)
        self.assertEqual(result, {'ok': True, 'inventory_complete': True,
                                  'seats': [{'seat': 'Director', 'passed': True}]})
        observe.assert_called_once()
        self.assertIs(observe.call_args.kwargs['bounded_read'], True)
        self.assertEqual(json.loads(observe.call_args.kwargs['stdin'])['provider_process'], process)

    def test_release_check_passes_pinned_installer_to_owner_census_and_retains_provider_pin(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        installer = {'pid': 301, 'start_ticks': '25'}
        process = {'pid': 300, 'start_ticks': '15'}
        stale = {'pid': 305, 'start_ticks': '16'}
        route = roles.default_route('lead', 'pod')
        self.roles.change('director', None, lambda row: row.update(state='parked'))
        for project in self.admin.registered:
            self.roles.change('lead', project, lambda row: row.update(state='parked'))
        self.roles.change('lead', 'pod', lambda row: row.update(
            state='running', boot_id=boot, provider_session='22222222-2222-4222-8222-222222222222',
            provider_process=stale, status_nonce='1' * 32, requested_route=route, effective_route=route))

        def restricted(*args, **kwargs):
            try:
                raise PermissionError('sandbox denied process read')
            except PermissionError:
                raise roles.RoleProblem('held', 'rebind_process_unverified', 'Process read failed.') from None

        def stat_process(pid):
            pinned = installer if pid == installer['pid'] else process
            return {**pinned, 'uid': 0 if pinned is installer else self.peer.uid}

        reply = (0, json.dumps({'process': process, 'pane_key': None}).encode(), b'')
        with (patch.object(st, 'boot_id', return_value=boot),
              patch.object(roles, 'standing_role_process', side_effect=restricted),
              patch.object(roles, 'process_stat', side_effect=stat_process),
              patch.object(callers.c, 'uidgid', return_value=(self.peer.uid, self.peer.uid)),
              patch.object(broker, 'owner_unit', return_value=reply) as observe):
            result = callers.release_seat_admission(self.admin, peer=Mock(pid=installer['pid'], uid=0))
        self.assertEqual(result['seats'], [{'seat': 'pod lead', 'passed': False, 'reason': 'provider_pin_changed'}])
        self.assertEqual(json.loads(observe.call_args.kwargs['stdin'])['installer_process'], installer)
        self.assertEqual(self.roles.get('lead', 'pod')['provider_process'], stale)

    def test_director_result_reports_census_timeout_and_accepts_a_fresh_retry(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        route = roles.default_route('director')
        process = {'pid': 300, 'start_ticks': '15'}
        self.roles.change('director', None, lambda row: row.update(
            boot_id=boot, provider_session='22222222-2222-4222-8222-222222222222',
            provider_process=process, status_nonce='1' * 32, requested_route=route, effective_route=route))
        sender = self.sender('director')
        req = {'v': 1, 'op': 'work.result', 'sender': sender,
               'id': 'tg-9001', 'text': 'The role check passed.'}
        timeout = roles.RoleProblem('held', 'rebind_process_unverified', 'Inventory did not finish.',
                                    conflict='pid=unknown field=inventory cause=timeout')
        competitor = roles.RoleProblem('held', 'role_process_duplicate', 'Another holder.')
        proof = {'process': process, 'pane_key': sender['pane']}

        def expired_after_denial(*args, **kwargs):
            try:
                raise PermissionError('fixture process read denied')
            except PermissionError:
                raise timeout from None

        with (patch.object(st, 'boot_id', return_value=boot),
              patch.object(roles, 'descendant', return_value=True),
              patch.object(broker, 'standing_role_read') as fallback,
              patch.object(roles, 'standing_role_process') as census):
            for error, message in ((expired_after_denial, r'could not be verified \(timeout\)'),
                                   (competitor, 'not the sole live OS provider')):
                census.side_effect = error
                with self.subTest(message=message), self.assertLogs('om_admin_callers', level='WARNING'):
                    with self.assertRaisesRegex(Refused, message):
                        self.send(req)
            fallback.assert_not_called()
            census.side_effect = None
            census.return_value = proof
            self.assertTrue(self.send(req)['recorded'])

    def test_bounded_admission_uses_owner_reader_for_result_and_release_card(self):
        import om_hermes_broker as broker
        import om_roles_thin as roles

        boot = '11111111-1111-4111-8111-111111111111'
        process = {'pid': 300, 'start_ticks': '15'}
        route = roles.default_route('director')
        row = self.roles.change('director', None, lambda record: record.update(
            boot_id=boot, provider_session='22222222-2222-4222-8222-222222222222',
            provider_process=process, status_nonce='1' * 32, requested_route=route, effective_route=route))
        sender = self.sender('director')
        proof = {'process': process, 'pane_key': sender['pane']}
        who = {'kind': 'orca-question'}

        def restricted_process_read(*_args, **_kwargs):
            try:
                raise PermissionError(13, 'Fixture admission reader cannot inspect owner process')
            except PermissionError:
                raise roles.RoleProblem('held', 'rebind_process_unverified', 'Process read failed.') from None

        with (patch.object(st, 'boot_id', return_value=boot),
              patch.object(roles.c, 'uidgid', return_value=(self.peer.uid, self.peer.uid)),
              patch.object(roles, 'process_stat', return_value={**process, 'uid': self.peer.uid}) as kernel,
              patch.object(roles, 'descendant', return_value=True),
              patch.object(roles, 'standing_role_process', side_effect=restricted_process_read) as local,
              patch.object(broker, '_standing_user_manager', return_value={'pid': 730, 'start_ticks': '65'}),
              patch.object(broker, 'owner_unit', return_value=(0, json.dumps(proof).encode(), b'')) as observe,
              patch.object(callers, 'propose_card', return_value={'prepared': True}) as propose):
            result = work.work_internal(self.admin, {
                'v': 1, 'op': 'work.result', 'sender': sender, 'id': 'tg-9001', 'text': 'The role check passed.',
            }, who, self.peer)
            self.assertTrue(result['recorded'])
            typed = self.send({'v': 1, 'op': 'operation.request', 'sender': sender,
                               'capability': 'dev.release.install', 'args': {'sha': 'a' * 40}, 'client_ref': 'install',
                               'authority': {'card': 'Install the reviewed release.'}})
            self.assertTrue(typed['result']['prepared'])
            self.assertEqual(propose.call_args.args[1].id, 'dev.release.install')
            self.assertEqual(propose.call_args.args[5]['runtime']['provider_process'], process)
            self.assertEqual(observe.call_count, 3)
            self.assertGreater(observe.call_args.kwargs['timeout'], 1.5)
            for call in observe.call_args_list:
                self.assertIn('PrivatePIDs=no', call.args[1])
                self.assertTrue(call.kwargs['bounded_read'])
                projection = json.loads(call.kwargs['stdin'])
                self.assertEqual(projection['provider_process'], process)
                self.assertEqual(projection['user_manager'], {'pid': 730, 'start_ticks': '65'})

            local.side_effect = roles.RoleProblem('held', 'role_session_live_elsewhere', 'Another holder.')
            with self.assertRaises(adm.Refusal) as denied:
                self.send({'v': 1, 'op': 'operation.capabilities', 'sender': sender})
            self.assertEqual(denied.exception.code, 'caller_binding')
            self.assertEqual(observe.call_count, 3)

            lead_process = {'pid': 305, 'start_ticks': '25'}
            lead_route = roles.default_route('lead', 'os')
            self.roles.change('lead', 'os', lambda record: record.update(
                boot_id=boot, provider_session='33333333-3333-4333-8333-333333333333',
                provider_process=lead_process, status_nonce='2' * 32,
                requested_route=lead_route, effective_route=lead_route))
            lead_sender = self.sender('lead', 'os')
            local.side_effect = restricted_process_read
            kernel.return_value = {**lead_process, 'uid': self.peer.uid}
            observe.return_value = (0, json.dumps({'process': lead_process, 'pane_key': lead_sender['pane']}).encode(), b'')
            lead_result = work.work_internal(self.admin, {
                'v': 1, 'op': 'work.result', 'sender': lead_sender, 'id': 'tg-9002', 'text': 'The lead check passed.',
            }, who, self.peer)
            self.assertTrue(lead_result['recorded'])
            self.assertEqual(json.loads(observe.call_args.kwargs['stdin'])['role'], 'lead')

            request = {'v': 1, 'op': 'operation.capabilities', 'sender': lead_sender}
            good = observe.return_value
            for second, reason in (
                ((1, b'role_session_live_elsewhere pid=301 exe=zsh\n', b'private observer output'),
                 'role_session_live_elsewhere pid=301 exe=zsh'),
                ((1, b'role_session_live_elsewhere pid=301 exe=private\n', b''), 'role_session_live_elsewhere'),
                ((1, b'private observer output', b''), 'standing_role_unverified'),
            ):
                with self.subTest(reason=reason):
                    observe.side_effect = [good, second]
                    with self.assertLogs('om_admin_callers', level='WARNING') as journal:
                        with self.assertRaises(adm.Refusal) as error:
                            self.send(request)
                    self.assertEqual(error.exception.code, 'caller_binding')
                    message = ('could not be verified' if reason == 'standing_role_unverified'
                               else 'not the sole live OS provider')
                    self.assertIn(message, str(error.exception))
                    self.assertEqual(journal.output, [
                        'WARNING:om_admin_callers:om-standing-admission: role=lead checkpoint=current '
                        'proof=standing_process_observation reason=' + reason,
                    ])
                    for call in observe.call_args_list[-2:]:
                        self.assertGreater(call.kwargs['timeout'], 4.5)
                        self.assertLessEqual(call.kwargs['timeout'], 5)

            observe.side_effect = None
            observe.return_value = (
                1, b'rebind_process_unverified pid=450 field=environ cause=permission_denied\n',
                b'private observer output',
            )
            request = {'v': 1, 'op': 'operation.capabilities', 'sender': sender}
            with self.assertLogs('om_admin_callers', level='WARNING') as journal:
                with self.assertRaises(adm.Refusal) as denied:
                    self.send(request)
            self.assertEqual(denied.exception.code, 'caller_binding')
            self.assertEqual(journal.output, [
                'WARNING:om_admin_callers:om-standing-admission: role=director checkpoint=sender '
                'proof=standing_process_observation reason=rebind_process_unverified '
                'pid=450 field=environ cause=permission_denied',
            ])
            with (patch.object(broker, 'standing_role_read', side_effect=broker.Refusal('observe_timeout', 'fixture')),
                  self.assertLogs('om_admin_callers', level='WARNING'),
                  self.assertRaisesRegex(adm.Refusal, 'timeout')):
                self.send(request)
            for detail in (
                b'pid=450 field=environ cause=permission_denied /fixture/private',
                b'pid=450 field=argv cause=unreadable argv=fixture-argument',
                b'pid=450 field=environ cause=unreadable FIXTURE_ENVIRONMENT=value',
                b'pid=-450 field=cwd cause=unreadable',
                b'pid=450 field=unknown_field cause=unreadable',
                b'pid=450 field=stat cause=' + b'x' * 70,
            ):
                with self.subTest(detail=detail):
                    observe.return_value = (1, b'rebind_process_unverified ' + detail + b'\n', b'')
                    with self.assertLogs('om_admin_callers', level='WARNING') as journal:
                        with self.assertRaises(adm.Refusal) as denied:
                            self.send(request)
                    self.assertEqual(denied.exception.code, 'caller_binding')
                    self.assertEqual(
                        journal.output,
                        ['WARNING:om_admin_callers:om-standing-admission: role=director checkpoint=sender '
                         'proof=standing_process_observation reason=rebind_process_unverified'],
                    )

    def op(self, reply):
        return self.store.read(reply['result']['op']['id'])

    def test_missing_peer_forged_labels_extra_source_and_internal_bypasses_are_refused(self):
        base = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                'capability': 'dev.host.check', 'args': {}, 'client_ref': 'sec-1',
                'authority': {'duty': 'director-status-sweep'}}
        with self.assertRaises(adm.Refusal):
            self.send(base, peer=False)
        self.peer.exited = True
        with self.assertRaises(adm.Refusal):
            self.send(base)
        self.peer.exited = False
        for bad_who in ({'kind': 'relay'}, {'kind': 'owner-question-view'}, {'kind': 'hermes-gateway'}):
            with self.subTest(who=bad_who), self.assertRaises(adm.Refusal):
                self.send(base, who=bad_who)
        for bad_req in (
            dict(base, v=2),
            dict(base, op='operation.evil'),
            dict(base, source={'kind': 'owner'}),
            dict(base, role='director'),
            dict(base, sender={'handle': 'term_unknown', 'pane': 'tab:term_unknown'}),
            dict(base, sender={'handle': '../escape', 'pane': 'tab:x'}),
            dict(base, authority={}),
            dict(base, authority={'duty': 'director-status-sweep', 'card': 'reason'}),
            dict(base, client_ref='../bad'),
        ):
            with self.subTest(bad_req=bad_req), self.assertRaises(adm.Refusal):
                self.send(bad_req)
        self.assertEqual(self.store.list(), [])

    def test_saved_and_current_native_identity_run_route_and_pane_must_all_match(self):
        base = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                'capability': 'dev.host.check', 'args': {}, 'client_ref': 'bind-1',
                'authority': {'duty': 'director-status-sweep'}}
        term = self.native.terminals['term_director']
        # Wrong pane key
        with self.assertRaises(adm.Refusal):
            self.send(dict(base, sender={'handle': 'term_director', 'pane': 'tab:wrong'}))
        # Mutated native incarnationId
        with patch.dict(term, {'incarnationId': 'inc-forged'}):
            with self.assertRaises(adm.Refusal):
                self.send(base)
        # Mutated executionHostId
        with patch.dict(term, {'executionHostId': 'remote-host'}):
            with self.assertRaises(adm.Refusal):
                self.send(base)
        # Mutated agentIdentity
        with patch.dict(term, {'agentIdentity': 'codex'}):
            with self.assertRaises(adm.Refusal):
                self.send(base)
        # Mutated worktreePath
        with patch.dict(term, {'worktreePath': '/tmp/wrong'}):
            with self.assertRaises(adm.Refusal):
                self.send(base)
        # Mutated Run coordinator handle
        with patch.dict(self.native.runs, {'run_director': 'term_other'}):
            with self.assertRaises(adm.Refusal):
                self.send(base)
        # Effective route drift in RoleRecords
        self.roles.change('director', None, lambda r: r.update(
            effective_route={'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}))
        with self.assertRaises(adm.Refusal):
            self.send(base)
        # Parked role
        self._role('director')
        self.roles.change('director', None, lambda r: r.update(state='parked'))
        with self.assertRaises(adm.Refusal):
            self.send(base)
        self.assertEqual(self.store.list(), [])

    def test_each_typed_family_has_a_scope_guard_before_any_planner_or_executor(self):
        # Lead calling capabilities outside its scope under arbitrary/wrong duties never reaches plan() or _start()
        examples = (
            ('admin.stop', {}),
            ('github.pr.merge', {'repo': f'{adm.c.GITHUB_USER}/os', 'pr': 1}),
            ('git.push', {'project': 'os', 'branch': 'agent/fixture', 'sha': 'a' * 40}),
            ('dev.host.check', {}),
            ('edge.health', {}),
            ('ce.update_status', {}),
            ('owner.exec', {'argv': ['id']}),
            ('dev.roles.resume', {'role': 'director'}),
            ('work.handover', {'summary': 'other'}),
        )
        with patch.object(self.admin, 'plan', side_effect=AssertionError('scope guard reached planner')), \
                patch.object(self.admin, '_start', side_effect=AssertionError('scope guard reached executor')):
            for cap, args in examples:
                req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('lead', 'pod'),
                       'capability': cap, 'args': args, 'client_ref': 'scope-' + cap.replace('.', '-'),
                       'authority': {'duty': callers.DIRECTOR_DUTY}}
                with self.subTest(family=caps.get(cap).family, cap=cap), self.assertRaises(adm.Refusal):
                    self.send(req)
        self.assertGreaterEqual(len({caps.get(cap).family for cap, _ in examples}), 9)

    def test_the_director_standing_duty_admits_an_orca_update(self):
        request = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                   'capability': 'dev.orca.maintain', 'args': {'action': 'update', 'target': 'reviewed'},
                   'client_ref': 'idle-update', 'authority': {'duty': callers.DIRECTOR_DUTY}}
        with patch.object(families, 'planner', return_value=lambda args, ctx: {'action': args['action']}), \
                patch.object(self.admin, '_start', side_effect=lambda op, cap, **kw: {'op': {'id': op['id']}}) as start:
            operation = self.op(self.send(request))
            self.assertEqual(operation['source'], {'kind': 'monitor', 'by': callers.DIRECTOR_DUTY})
            self.assertEqual(operation['initiator']['kind'], 'typed-caller')
            self.assertEqual(operation['verified_caller']['caller']['role'], 'director')
            self.assertEqual(operation['state'], 'planned')
            with self.assertRaisesRegex(adm.Refusal, 'standing duty does not authorize'):
                self.send(dict(request, args={'action': 'restart'}, client_ref='idle-update-restart'))
            with self.assertRaisesRegex(adm.Refusal, 'standing duty does not authorize'):
                self.send(dict(request, sender=self.sender('lead', 'pod'), client_ref='idle-update-lead'))
            start.assert_called_once()

    @contextlib.contextmanager
    def preview_removal(self, refuse_start):
        """The Director's preview removal; `refuse_start()` says whether the check inside _start meets an exiting process."""
        def native_check(admin, binding, **_):
            if self.store.list(states={'planned'}) and refuse_start():
                raise callers.DirectorCensusRefused('The standing-role process inventory could not be verified.')

        request = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                   'capability': 'edge.preview.remove', 'args': {'id': f'smoke.{c.PREVIEW_DOMAIN}'}, 'client_ref': 'edge-1',
                   'authority': {'duty': callers.DIRECTOR_DUTY}}
        started = lambda op, cap, **_: {'op': self.admin.view(self.store.read(op['id'])), 'run': 'started'}
        with (patch.object(families, 'planner', return_value=lambda args, ctx: {'hostname': args['id']}),
              patch.object(families, 'launcher', return_value=None),
              patch.object(self.admin, 'launch_step', side_effect=started) as launch,
              patch.object(callers, '_native_check', side_effect=native_check)):
            yield request, launch

    def test_a_director_census_refusal_at_the_start_ends_the_operation(self):
        """#1335: the Director's own refusal subclass left the row planned, and every later request got it back."""
        for client_ref in ('edge-1', 'edge-2'):
            with self.subTest(client_ref=client_ref):
                answers = [True]
                with self.preview_removal(lambda: bool(answers and answers.pop())) as (request, launch):
                    known = {op['id'] for op in self.store.list()}
                    with self.assertRaisesRegex(adm.Refusal, 'process inventory could not be verified'):
                        self.send(request)
                    refused = next(op for op in self.store.list() if op['id'] not in known)
                    self.assertEqual((refused['state'], refused['steps']), ('failed', []))
                    self.assertIn('process inventory could not be verified', refused['verdict'])
                    launch.assert_not_called()
                    again = self.op(self.send({**request, 'client_ref': client_ref}))
                    self.assertNotEqual(again['id'], refused['id'])
                    launch.assert_called_once()
                    self.store.update(again['id'], lambda o: o.update(state='interrupted', verdict='fixture'))

    def test_a_census_refusal_after_the_reservation_ends_a_row_with_its_own_launcher(self):
        """#1335 review a1.1: the real launchers check the caller again, once the row holds its reservation."""
        import om_admin_fam_owner as owner

        for capability, args, facts in (
            ('owner.file.send', {'path': '~/archive/os/report.txt'}, {'path': 'fixture'}),
        ):
            for client_ref in ('first', 'second'):
                with self.subTest(capability=capability, client_ref=client_ref):
                    refusing = [True]

                    def native_check(admin, binding, **_):
                        if refusing and any(op.get('reserved') for op in self.store.list(states={'planned', 'starting'})):
                            refusing.clear()
                            raise callers.DirectorCensusRefused('The standing-role process inventory could not be verified.')

                    request = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                               'capability': capability, 'args': args, 'client_ref': 'first',
                               'authority': {'duty': callers.DIRECTOR_DUTY}}
                    known = {op['id'] for op in self.store.list()}
                    with (patch.object(families, 'planner', return_value=lambda args, ctx: dict(facts)),
                          patch.object(owner, 'wait', side_effect=lambda admin, ident, unit: {
                              'op': admin.view(admin.store.read(ident)), 'run': 'started'}),
                          patch.object(callers, '_native_check', side_effect=native_check)):
                        try:
                            self.send(request)
                        except adm.Refusal as error:
                            self.assertIn('process inventory could not be verified', str(error))
                        self.assertEqual(refusing, [])
                        refused = next(op for op in self.store.list() if op['id'] not in known)
                        self.assertEqual(refused['state'], 'failed')
                        self.assertIn('process inventory could not be verified', refused['failure']['message'])
                        self.assertEqual(self.launches(), [])
                        again = self.op(self.send({**request, 'client_ref': client_ref}))
                        self.assertNotEqual(again['id'], refused['id'])
                        self.assertEqual(len(self.launches()), 1)
                    self.runner.argvs.clear()
                    for op in self.store.list():
                        self.store.path_of(op['id']).unlink()

    def test_a_caller_refusal_while_a_front_is_booked_ends_the_row(self):
        request = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                   'capability': 'dev.roles.reconcile', 'args': {'role': 'director'}, 'client_ref': 'front',
                   'authority': {'duty': callers.DIRECTOR_DUTY}}
        binding = self.admin.effect_binding

        def moved(op, cap, *, replan=False, locked=False):
            if locked and op.get('reserved'):
                raise Refused('The saved caller incarnation, route, Run or worktree changed.')
            return binding(op, cap, replan=replan, locked=locked)
        with (patch.object(self.admin, 'effect_binding', side_effect=moved),
              self.assertRaisesRegex(adm.Refusal, 'saved caller incarnation')):
            self.send(request)
        row = self.store.list()[-1]
        self.assertEqual((row['state'], row.get('reserved'), row['steps']), ('failed', None, []))

    def test_an_unreadable_control_state_while_a_front_is_booked_keeps_the_row_for_a_check(self):
        """#1335 review a2.3: nothing is proved, so the row keeps its reservation and says that it needs a check."""
        request = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                   'capability': 'dev.roles.reconcile', 'args': {'role': 'director'}, 'client_ref': 'front-fault',
                   'authority': {'duty': callers.DIRECTOR_DUTY}}
        binding = self.admin.effect_binding

        def unreadable(op, cap, *, replan=False, locked=False):
            if locked and op.get('reserved'):
                raise st.ControlStateError('read_eagain', 'Protected state EAGAIN; needs a check.')
            return binding(op, cap, replan=replan, locked=locked)
        with patch.object(self.admin, 'effect_binding', side_effect=unreadable), self.assertRaises(Exception):
            self.send(request)
        row = self.store.list()[-1]
        self.assertEqual((row['state'], row['reserved'], row['steps']), ('planned', True, []))
        self.assertIn('needs a check', row['needs_check'])
        self.assertEqual(self.launches(), [])

    def test_a_row_left_planned_by_the_old_code_ends_at_the_next_request(self):
        old = lambda o: o.update(created_at='2026-01-01T00:00:00+00:00')
        for client_ref in ('edge-1', 'edge-2'):
            with self.subTest(client_ref=client_ref), self.preview_removal(lambda: False) as (request, launch):
                with patch.object(self.admin, '_start', side_effect=lambda op, cap, **_: {'op': self.admin.view(op)}):
                    stuck = self.op(self.send(request))
                    self.assertEqual(self.op(self.send({**request, 'client_ref': client_ref}))['id'], stuck['id'])
                self.assertEqual(stuck['state'], 'planned')
                self.store.update(stuck['id'], old)
                fresh = self.op(self.send({**request, 'client_ref': client_ref}))
                self.assertNotEqual(fresh['id'], stuck['id'])
                self.assertEqual(self.store.read(stuck['id'])['state'], 'failed')
                self.assertIn('never started', self.store.read(stuck['id'])['verdict'])
                launch.assert_called_once()
                self.store.update(fresh['id'], lambda o: o.update(state='interrupted', verdict='fixture'))

    def test_a_planned_row_that_may_be_alive_is_returned_and_left_alone(self):
        rows = {'recent': {'created_at': None}, 'real blocker': {'waiting_on': ['op-0123456789ab']},
                'reserved': {'reserved': True}, 'step': {'steps': [{'n': 1, 'state': 'running'}]},
                'cancel': {'cancel': {'by': 'owner'}}, 'launch intent': {'launch_intent': True},
                'front claim': {'front_claimed': True}, 'control check owed': {'needs_check': 'control state'},
                'intent this code does not know': {'some_family_intent': {'state': 'queued'}}}
        for name, change in rows.items():
            with self.subTest(name), self.preview_removal(lambda: False) as (request, launch):
                with patch.object(self.admin, '_start', side_effect=lambda op, cap, **_: {'op': self.admin.view(op)}):
                    row = self.op(self.send(request))
                fields = {'created_at': '2026-01-01T00:00:00+00:00', **change}
                if fields['created_at'] is None:
                    del fields['created_at']
                self.store.update(row['id'], lambda o: o.update(fields))
                before = self.store.read(row['id'])
                for client_ref in ('edge-1', 'edge-2'):
                    self.assertEqual(self.op(self.send({**request, 'client_ref': client_ref}))['id'], row['id'])
                after = self.store.read(row['id'])
                self.assertEqual({k: v for k, v in after.items() if k not in ('updated_at', 'watch')},
                                 {k: v for k, v in before.items() if k not in ('updated_at', 'watch')})
                launch.assert_not_called()
                self.store.path_of(row['id']).unlink()

    def test_typed_registry_is_the_only_allowlist_and_new_rows_do_not_inherit_scope(self):
        # Retired, unimplemented, and unknown capabilities are always refused
        for bad_cap in ('work.one_off', 'work.yolo', 'dev.maintenance.conditional', 'nonexistent.cap'):
            req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
                   'capability': bad_cap, 'args': {}, 'client_ref': 'allow-1',
                   'authority': {'duty': callers.DIRECTOR_DUTY}}
            with self.subTest(bad_cap=bad_cap), self.assertRaises(adm.Refusal):
                self.send(req)
        # Capability listings reflect exact role-scoped allowlists
        dir_caps = {c['id'] for c in self.send({'v': 1, 'op': 'operation.capabilities',
                                                'sender': self.sender('director')})['capabilities']}
        self.assertNotIn('owner.exec', dir_caps)
        self.assertFalse(any(cid.startswith('secrets.') for cid in dir_caps))
        self.assertIn('dev.host.check', dir_caps)
        lead_caps = {c['id'] for c in self.send({'v': 1, 'op': 'operation.capabilities',
                                                 'sender': self.sender('lead', 'pod')})['capabilities']}
        self.assertIn('git.push', lead_caps)
        self.assertIn(callers.GITHUB_LABEL_DELETE, lead_caps)
        self.assertIn(callers.GITHUB_LABEL_DELETE, dir_caps)
        self.assertNotIn('dev.host.check', lead_caps)
        self.assertNotIn('dev.roles.switch', lead_caps)

    def test_label_delete_duty_binds_the_verified_lead_to_its_own_repo(self):
        args = {'repo': f'{adm.c.GITHUB_USER}/pod', 'names': ['area:legacy'], 'reason': '#991'}
        request = {'v': 1, 'op': 'operation.request', 'sender': self.sender('lead', 'pod'),
                   'capability': callers.GITHUB_LABEL_DELETE, 'args': args, 'client_ref': 'labels-991-pod',
                   'authority': {'duty': callers.GITHUB_LABEL_DELETE_DUTY}}
        with patch.object(self.admin, 'launch_step', return_value={}) as launch:
            self.runner.rc = 1
            failed = self.op(self.send(request))
            self.assertEqual(failed['state'], 'interrupted')
            self.assertIn('label archive launcher could not start', failed['verdict'])
            self.assertEqual(failed['steps'], [])

            self.runner.rc = 0
            op = self.op(self.send(request))
            self.assertNotEqual(op['id'], failed['id'])
            self.assertEqual(self.op(self.send(request))['id'], op['id'])
            self.assertEqual(op['args'], args)
            self.assertEqual(op['verified_caller']['caller']['target']['project'], 'pod')
            with self.assertRaisesRegex(adm.Refusal, 'standing duty does not authorize'):
                self.send(dict(request, args=dict(args, repo=f'{adm.c.GITHUB_USER}/os')))
            with self.assertRaisesRegex(adm.Refusal, 'director_scope_refused'):
                self.send(dict(request, sender=self.sender('director')))
            with self.assertRaisesRegex(adm.Refusal, 'not a verified current role'):
                self.send(dict(request, sender={'handle': 'term_unverified', 'pane': None}))
            self.assertEqual(len(self.launches()), 2)
            self.assertEqual(self.launches()[-1][-2:], ['--launch', op['id']])
            launch.assert_not_called()
            self.admin.run_launch(op['id'], generation=op['reservation_generation'])
            launch.assert_called_once()
            self.assertEqual(launch.call_args.kwargs['kind'], 'label_snapshot')

    def test_director_duty_is_exact_observation_and_never_mints_owner_source(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'), 'capability': 'dev.host.check',
               'args': {}, 'client_ref': 'own-status', 'authority': {'duty': 'director-status-sweep'}}
        op = self.op(self.send(req))
        self.assertEqual(op['source'], {'kind': 'monitor', 'by': 'director-status-sweep'})
        self.assertEqual(op['verified_caller']['caller']['role'], 'director')
        for bad in (
            dict(req, capability='dev.hermes.configure'),
            dict(req, sender=self.sender('lead', 'pod')),
            dict(req, authority={'duty': 'director-status-sweep', 'project': 'pod'}),
            dict(req, capability='dev.reboot', authority={'duty': callers.DIRECTOR_DUTY}),
            dict(req, capability='owner.exec', args={'argv': ['id']}, authority={'duty': callers.DIRECTOR_DUTY}),
        ):
            with self.subTest(bad=bad), self.assertRaises(adm.Refusal):
                self.send(bad)

    def test_hermes_public_and_private_requests_refuse_all_operation_rows_before_admission(self):
        import om_hermes_broker as broker
        gateway = {'kind': 'gateway', 'unit': 'om-hermes.service', 'scope': None}
        with patch('om_admin.Admin', return_value=self.admin), \
                patch.object(self.admin, '_admit', side_effect=AssertionError('Hermes reached operation admission')):
            for cap in caps.CAPABILITIES:
                if cap.id in caps.HERMES_CAPABILITIES:
                    continue
                req = {'v': 3, 'capability': cap.id, 'args': {}, 'source': {'kind': 'telegram'}, 'client_ref': 'forged'}
                with self.subTest(capability=cap.id):
                    with self.assertRaises(adm.Refusal) as direct:
                        self.admin.request(req, self.hermes())
                    self.assertEqual(direct.exception.code, 'concierge_only')
                    with self.assertRaises(broker.Refusal) as private:
                        broker.governed(req, gateway)
                    self.assertEqual(private.exception.code, 'concierge_only')
        self.assertEqual(self.store.list(), [])

    def test_hermes_cannot_block_on_operation_status_even_through_private_governed(self):
        import om_hermes_broker as broker
        req = {'v': 3, 'capability': 'admin.ops', 'args': {'op': 'op-' + 'a' * 12, 'wait_seconds': 60}}
        with self.assertRaises(adm.Refusal) as error:
            self.admin.request(req, self.hermes())
        self.assertEqual(error.exception.code, 'concierge_only')
        with patch('om_admin.Admin', return_value=self.admin), self.assertRaises(broker.Refusal):
            broker.governed(req, {'kind': 'gateway', 'unit': 'om-hermes.service', 'scope': None})
        self.assertEqual(self.store.list(), [])

    def test_root_maintenance_binding_refuses_each_changed_authority_before_dispatch(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
               'capability': 'dev.host.check', 'args': {}, 'client_ref': 'maint-1',
               'authority': {'duty': 'director-status-sweep'}}
        op = self.op(self.send(req))
        # Valid initially
        callers.validate_binding(self.admin, op, flow=self.flow)
        # Epoch drift refused
        self.store.update_state(lambda s: s.update(epoch=s['epoch'] + 1))
        with self.assertRaises((Refused, adm.Refusal)):
            callers.validate_binding(self.admin, op, flow=self.flow)
        self.store.update_state(lambda s: s.update(epoch=op['epoch']))
        # Stopped mode refused
        self.store.update_state(lambda s: s.update(mode='stopped'))
        with self.assertRaises((Refused, adm.Refusal)):
            callers.validate_binding(self.admin, op, flow=self.flow)
        self.store.update_state(lambda s: s.update(mode='normal'))
        # Cancelled operation refused
        self.store.update(op['id'], lambda r: r.update(cancel={'by': 'owner', 'reason': 'stop'}))
        with self.assertRaises((Refused, adm.Refusal)):
            callers.validate_binding(self.admin, self.store.read(op['id']), flow=self.flow)

    def test_a_director_record_on_another_branch_refuses_its_admitted_operation(self):
        """No card or operation changes the Director's recorded branch (5.0.1): a changed branch is a changed caller."""
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
               'capability': 'dev.host.check', 'args': {}, 'client_ref': 'branch-drift',
               'authority': {'duty': 'director-status-sweep'}}
        op = self.op(self.send(req))
        callers.validate_binding(self.admin, op, flow=self.flow)
        branch = self.roles.get('director')['branch']
        for moved in ('main', None, 'orca/ce-director-tmp'):
            with self.subTest(branch=moved):
                self.roles.change('director', None, lambda r: r.update(branch=moved))
                with self.assertRaisesRegex(Refused, 'caller incarnation, route, Run or worktree changed'):
                    callers.validate_binding(self.admin, op, flow=self.flow)
                with self.assertRaisesRegex(adm.Refusal, 'another exact caller'):
                    self.send({'v': 1, 'op': 'operation.show', 'sender': self.sender('director'), 'id': op['id']})
        self.roles.change('director', None, lambda r: r.update(branch=branch))
        callers.validate_binding(self.admin, op, flow=self.flow)

    def test_workrecords_request_authority_fails_closed_after_r3(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
               'capability': 'dev.host.check', 'args': {}, 'client_ref': 'req-retired',
               'authority': {'request': 'wm-nonexistent'}}
        with self.assertRaises(adm.Refusal):
            self.send(req)
        self.assertEqual(self.store.list(), [])

    def test_director_record_read_work_decisions_refuses_cleanly_without_workrecords(self):
        # Regression: om_work.WorkRecords was removed in 5.0.0; Director reading work.decisions
        # under director-record-read must refuse cleanly instead of raising AttributeError.
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
               'capability': 'work.decisions', 'args': {'project': 'pod', 'task': 'demo-task'},
               'client_ref': 'dir-decisions-1',
               'authority': {'duty': callers.DIRECTOR_READ_DUTY, 'project': 'pod', 'task': 'demo-task'}}
        with self.assertRaisesRegex(adm.Refusal, 'director_scope_refused'):
            self.send(req)
        self.assertEqual(self.store.list(), [])
        # Surviving director-record-read shapes remain authorized.
        reply = self.send({
            'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
            'capability': 'admin.capabilities', 'args': {}, 'client_ref': 'dir-read-0',
            'authority': {'duty': callers.DIRECTOR_READ_DUTY},
        })
        self.assertTrue(reply['ok'])
        for cap_id, args in (
            ('admin.capabilities', {}),
            ('work.overview', {}),
            ('dev.roles.status', {'role': 'director'}),
        ):
            with self.subTest(cap=cap_id):
                callers._director_scope(self.admin, caps.get(cap_id), args,
                                        {'duty': callers.DIRECTOR_READ_DUTY}, None)

    def test_operation_show_isolates_callers_and_never_leaks_across_seats(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
               'capability': 'dev.host.check', 'args': {}, 'client_ref': 'iso-1',
               'authority': {'duty': 'director-status-sweep'}}
        op = self.op(self.send(req))
        shown = self.send({'v': 1, 'op': 'operation.show', 'sender': self.sender('director'), 'id': op['id']})
        self.assertEqual(shown['result']['op']['id'], op['id'])
        with self.assertRaises(adm.Refusal):
            self.send({'v': 1, 'op': 'operation.show', 'sender': self.sender('lead', 'pod'), 'id': op['id']})

    def test_planner_caller_rejects_mismatched_or_forged_proof_and_never_falls_back(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': self.sender('director'),
               'capability': 'dev.host.check', 'args': {}, 'client_ref': 'plan-1',
               'authority': {'duty': 'director-status-sweep'}}
        op = self.op(self.send(req))
        ctx = {'store': self.store, 'projects': self.admin.registered,
               'verified_caller': op['verified_caller'], 'operation_id': op['id']}
        with patch('om_admin.POLICY', adm.POLICY):
            # Matching proof passes
            got = callers.caller_authority(ctx, 'dev.host.check', {}, role='director')
            self.assertEqual(got['caller']['role'], 'director')
            # Wrong role refuses
            with self.assertRaises(families.PlanError):
                callers.caller_authority(ctx, 'dev.host.check', {}, role='lead')
            # Capability mismatch refuses
            with self.assertRaises(families.PlanError):
                callers.caller_authority(ctx, 'dev.orca.status', {})
            # Tampered verified_caller refuses
            bad_ctx = dict(ctx, verified_caller=dict(op['verified_caller'], epoch=999999))
            with self.assertRaises(families.PlanError):
                callers.caller_authority(bad_ctx, 'dev.host.check', {})

    def test_existing_secret_ephemeral_values_keep_the_sealed_stdin_path(self):
        cap = caps.get('secrets.pm.entry.add')
        args = {'alias': 'password-manager-dev', 'account': '/personal/example/demo/'}
        value = 'Example transient value for the unit fixture'
        ephemeral = cap.ephemeral_values({'value': value}, args)
        self.assertEqual(ephemeral['value'], value)
        # Never accepted in ordinary args
        with self.assertRaises(caps.Invalid):
            cap.validate(dict(args, value=value), self.admin.ctx)

    def test_batch_wording_refuses_duplicate_unknown_and_unparsed_scope(self):
        self.assertIn('director', decisions.confirm_text({
            'type': 'confirm', 'capability': 'dev.roles.switch',
            'args': {'targets': [{'role': 'director'}]},
            'effect': 'Switch seats.', 'reason': 'quota',
            'proposer': {'role': 'director', 'project': 'os'},
            'binding': {'director:os': {'generation': 0, 'binding': 'sha256:a'}},
        }))
        with self.assertRaises(caps.Invalid):
            caps.get('dev.roles.switch').validate(
                {'targets': [{'role': 'director'}, {'role': 'director'}]}, self.admin.ctx)
        with self.assertRaises(caps.Invalid):
            caps.get('dev.roles.switch').validate(
                {'targets': [{'role': 'supervisor'}]}, self.admin.ctx)


class CliTests(unittest.TestCase):
    def test_client_inserts_only_native_sender_and_sends_typed_json_unchanged(self):
        payload = {'capability': 'dev.orca.status', 'args': {}, 'client_ref': 'sweep',
                   'authority': {'duty': 'director-status-sweep'}}
        stdin = types.SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
        with patch.object(cli.sys, 'stdin', stdin), patch.object(cli, 'exchange', return_value={'ok': True}) as exchange, \
                patch.dict(os.environ, ORCA_TERMINAL_HANDLE='term_director', ORCA_PANE_KEY='tab:leaf'), \
                patch('builtins.print'):
            self.assertEqual(cli.main(['request', '--json']), 0)
        self.assertEqual(exchange.call_args.args, (cli.SOCKET, {'v': 1, 'op': 'operation.request',
            'sender': {'handle': 'term_director', 'pane': 'tab:leaf'}, **payload}))

    def test_cli_refuses_duplicates_arbitrary_commands_and_client_principals_before_socket(self):
        for raw in (b'{"capability":"owner.exec","capability":"dev.orca.status"}',
                    b'{"argv":["id"]}', b'{"source":{"kind":"owner-cli"}}',
                    b'{"capability":"dev.orca.status","args":{},"client_ref":"sweep",'
                    b'"authority":{"duty":"director-status-sweep"},"preview":true}'):
            with self.subTest(raw=raw), patch.object(cli.sys, 'stdin', types.SimpleNamespace(buffer=io.BytesIO(raw))), \
                    patch.object(cli, 'exchange') as exchange, patch.object(cli.sys, 'stderr', io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli.main(['request', '--json'])
                exchange.assert_not_called()

    def test_every_password_manager_row_keeps_exact_typed_inputs_and_no_wire_principal(self):
        rows = [cap for cap in caps.CAPABILITIES if cap.id.startswith('secrets.pm.')]
        self.assertGreaterEqual(len(rows), 20)
        for cap in rows:
            payload = {'capability': cap.id, 'args': dict(cap.positive[0]), 'client_ref': 'pm-1',
                       'authority': {'request': 'wm-root-request'}}
            stdin = types.SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
            with self.subTest(cap.id), patch.object(cli.sys, 'stdin', stdin), \
                    patch.object(cli, 'exchange', return_value={'ok': True}) as exchange, patch('builtins.print'):
                self.assertEqual(cli.main(['request', '--json']), 0)
            request = exchange.call_args.args[1]
            self.assertEqual({k: request[k] for k in payload}, payload)
            self.assertNotIn('source', request)
            self.assertNotIn('role', request)


class CallerGithubUserScopeTests(unittest.TestCase):
    def test_project_and_label_duty_scope_strip_only_exact_github_user(self):
        import om_core as c

        cap = caps.get('github.labels.delete')
        proof = {
            'caller': {'role': 'lead', 'target': {'project': 'app'}},
            'authority': {'duty': callers.GITHUB_LABEL_DELETE_DUTY},
        }
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            self.assertEqual(callers._project(None, cap, {'repo': 'alex-dev/app'}), 'app')
            self.assertEqual(callers._project(None, cap, {'repo': 'alex/app'}), 'alex/app')
            self.assertEqual(callers._project(None, cap, {'repo': 'Alex-Dev/app'}), 'Alex-Dev/app')
            self.assertEqual(callers._project(None, cap, {'repo': 'other/app'}), 'other/app')
            callers._scope(None, cap, {'repo': 'alex-dev/app', 'names': ['stale']}, proof)
            for bad_repo in ('alex/app', 'Alex-Dev/app', 'other/app'):
                with self.subTest(repo=bad_repo), self.assertRaises(Refused):
                    callers._scope(None, cap, {'repo': bad_repo, 'names': ['stale']}, proof)

        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
            self.assertEqual(callers._project(None, cap, {'repo': 'j3w1/app'}), 'app')
            callers._scope(None, cap, {'repo': 'j3w1/app', 'names': ['stale']}, proof)


if __name__ == '__main__':
    unittest.main()
