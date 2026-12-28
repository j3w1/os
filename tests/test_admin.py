"""The CE administrator core, mocked: the operation catalogue, the durable store, admission of the
owner's instructions (verified sources, deduplication, notices, stop and resume), credential
delivery, the executor's own checks, the launcher's confinement, settle and reconcile, and install
that enables nothing. One opt-in host control uses disposable SQLite in rootless namespaces.
No unit is started, no network is reached, no real credential exists."""
import ast
import base64
from concurrent import futures
import contextlib
import errno
import hashlib
import io
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import unittest
from unittest.mock import Mock, patch

import support  # noqa: F401
from celive import requires_live
import om_admin as adm
import om_admin_capabilities as caps
import om_admin_credential as cred
import om_admin_exec as ex
import om_admin_fam_dev as dev
import om_admin_families as families
import om_admin_store as st
import om_context
import om_machine_update as update
import om_peer

OWNER_TG = '111111111'
OWNER_ID = 4242
OWNER_NAME = adm.c._DEPLOY['owner_name']
OS_REPO = f'{adm.c.GITHUB_USER}/os'
POD_REPO = f'{adm.c.GITHUB_USER}/pod'
OWNER_LOGINS = {adm.c.GITHUB_USER.casefold(), adm.c.OWNER.casefold()}
OTHER_USER = next(name for name in ('someone', 'someone-else', 'someone-2') if name not in OWNER_LOGINS)
WRONG_LOGIN = next(name for name in ('mallory', 'mallory-2', 'mallory-3') if name not in OWNER_LOGINS)
SERVED_BASE = 900_000_000_000  # the shared relay seam supplied by the sibling worker at integration
REGISTERED = ['os', 'example.com', 'pod']
CTX = {'projects': set(REGISTERED), 'policy': {}}
POLICY = {'owner': {'login': adm.c.GITHUB_USER, 'github_id': OWNER_ID}}
FAKE_GH = 'gho_' + 'T' * 36
FAMILY_OWNER = {'login': adm.c.GITHUB_USER, 'github_id': 1000001}
#: What the relay answers for ingress.get: the owner's latest Telegram message (no text, its digest).
MESSAGE = {'update_id': 900, 'message_id': 77, 'date': 1790000000, 'text_sha256': 'a' * 64, 'reply_to': None}


def ready(case, *, owner=None, message=None, **policy):
    """Readiness: the store records setup and the accepted policy names the owner (host admin setup).
    The relay confirms the owner's latest Telegram message, so a request may name it as its source."""
    adm.POLICY.write_text(json.dumps({'owner': FAMILY_OWNER if owner is None else owner, **policy}))
    case.store.update_state(lambda s: s.update(setup={'at': '2026-10-05T00:00:00+00:00', 'by': 'owner',
                                                      'journal': 'j-test', 'release': '4.0.0'}, mode='normal'))
    case.admin.refresh_policy()
    msg = MESSAGE if message is None else message
    inner = case.admin.relay

    def relay(req):
        reply = inner(req)
        return {'ok': True, 'message': dict(msg)} if req.get('op') == 'ingress.get' else reply
    case.admin.relay = relay


class CredentialDiagnosticTests(unittest.TestCase):
    def test_refused_socket_emits_only_bounded_diagnosis_and_never_payload(self):
        conn = Mock()
        conn.getsockopt.return_value = struct.pack('3i', 1, 0, 0)
        conn.getpeername.return_value = '\0abc/unit/om-govr-aaaaaaaaaaaa-1.service/step'
        output = io.StringIO()
        raw = 'gho_' + 'Z' * 36
        with patch.object(cred.socket, 'socket', return_value=conn), patch.object(cred.os, 'dup', return_value=91), \
                patch.object(cred, 'deliver', side_effect=cred.Refused('binding: ' + raw)), \
                contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            cred.serve()
        conn.sendall.assert_not_called()
        record = json.loads(output.getvalue())
        self.assertEqual(record['category'], 'credential_refused')
        self.assertEqual(record['unit'], 'om-govr-aaaaaaaaaaaa-1.service')
        self.assertNotIn(raw, output.getvalue())
        self.assertLess(len(output.getvalue()), 1024)


class Clock:
    def __init__(self):
        self.ns = 10**12

    def __call__(self):
        return self.ns


class Relay:
    """Records CE's control requests and answers like the relay would: the owner's DM messages it
    recorded (ingress.get) and the notices CE sends."""

    def __init__(self):
        self.calls = []
        self.served, self.last_handed, self.identity = {}, None, 'ok'
        self.messages = [{'update_id': 900, 'message_id': 50, 'date': 1790000000, 'reply_to': None,
                          'kind': 'message', 'text_sha256': 'a' * 64, 'forwarded': False, 'via_bot': False}]

    def __call__(self, req):
        self.calls.append(req)
        if req['op'] == 'ingress.get':
            if 'served_id' in req:
                found = next((m for m in self.messages if m['update_id'] == self.served.get(req['served_id'])), None)
            elif 'update_id' in req:
                found = next((m for m in self.messages if m['update_id'] == req['update_id']), None)
                same = [m['update_id'] for m in self.messages if m.get('message_id') == req['update_id']]
                if found is None and same:          # as the relay answers a message id cited as an update id
                    return {'ok': True, 'message': None, 'message_id_match': {'update_id': max(same)}}
            else:
                found = (next((m for m in self.messages if m['update_id'] == self.last_handed), None)
                         if self.last_handed is not None else self.messages[-1] if self.messages else None)
            return {'ok': True, 'message': found}
        if req['op'] == 'status':
            return {'ok': True, 'identity': self.identity}
        return {'ok': True}

    def notices(self):
        return [c for c in self.calls if c['op'] == 'notice.send']

    def ops(self):
        return [c['op'] for c in self.calls]


class Runner:
    def __init__(self, rc=0, out=b''):
        self.argvs = []
        self.rc, self.out = rc, out

    def __call__(self, argv, timeout=60, stdin=b''):
        self.argvs.append(argv)
        if argv[:2] == ['systemctl', 'show']:
            return 0, b'0123456789abcdef0123456789abcdef\n', b''
        return self.rc, self.out, b''


class AdminCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()
        self.clock, self.relay, self.runner = Clock(), Relay(), Runner()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(adm, 'POLICY', self.tmp / 'admin.json'))
        stack.enter_context(patch.object(adm.c, 'config', return_value={'repos': REGISTERED}))
        stack.enter_context(patch.object(st, 'boottime_ns', side_effect=self.clock))
        stack.enter_context(patch.object(adm, 'owner_telegram_id', return_value=OWNER_TG))
        import om_telegram_relay as telegram
        stack.enter_context(patch.object(telegram, 'SERVED_BASE', SERVED_BASE, create=True))
        stack.enter_context(patch.object(st, 'boot_id', return_value='boot-1'))
        # pacman's lock is this machine's: a test holds it by creating this file.
        self.pacman_lock = self.tmp / 'db.lck'
        stack.enter_context(patch.object(adm, 'PACMAN_LOCK', self.pacman_lock))
        # Each Admin gets its own copy of the project list (#392): a test that appends to admin.registered must not
        # change REGISTERED for every test that follows it in the same process.
        self.admin = adm.Admin(self.store, registered=list(REGISTERED), relay=self.relay, runner=self.runner,
                               now_ns=self.clock, wall=lambda: 1790003600)

    def set_up(self, mode='normal'):
        """What `host admin setup apply` leaves: the owner bound in the policy, setup recorded."""
        (self.tmp / 'admin.json').write_text(json.dumps(POLICY))
        self.store.update_state(lambda s: s.update(setup={'release': '4.0.0', 'by': 'owner-ssh'}, mode=mode))
        self.admin.refresh_policy()

    def hermes(self, kind='hermes-gateway'):
        return {'kind': kind, 'peer': 'hermes', 'unit': 'om-hermes.service', 'scope': None}

    def integration(self):
        """Existing installed-root admission actor for planner/executor/source fixtures.

        No socket accepts this dict from a client. New native caller coverage is
        test_admin_callers; explicit Hermes entry tests continue to use hermes().
        """
        return {'kind': 'admission', 'peer': 'owner', 'unit': None, 'scope': None}

    def ask(self, req, who=None):
        """Installed-root safety fixture; retain source validation and ordinary deduplication."""
        who = who or self.integration()
        return self.admin.request(support.named(req), who)

    def comment(self, number=62, body='Status: done.', source=None, **extra):
        req = {'v': 3, 'capability': 'github.issue.comment',
               'args': {'repo': OS_REPO, 'number': number, 'body': body},
               'source': source or {'kind': 'telegram'}}
        req.update(extra)
        return self.ask(req)

    def launches(self):
        return [a for a in self.runner.argvs if a and a[0] == 'systemd-run']

    def owner_run(self, unit='om-admin-0123456789ab.service', capability='owner.exec'):
        """A running operation whose last step runs in `unit`."""
        op = self.store.create({'capability': capability, 'class': 'D', 'args': {}, 'state': 'requested',
                                'steps': [{'n': 1, 'unit': unit, 'state': 'running'}]})
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        return op['id']


class AdminCaseIsolationTests(AdminCase):
    """#392: a test that changes its Admin's project list changes nothing for the tests that follow."""

    def test_each_admin_gets_its_own_copy_of_the_project_list(self):
        self.assertEqual(self.admin.registered, REGISTERED)
        self.assertIsNot(self.admin.registered, REGISTERED)
        self.admin.registered.append('fixture-export')
        self.assertEqual(REGISTERED, ['os', 'example.com', 'pod'])


class RoleSupersessionTests(AdminCase):
    def role_op(self, when, action='resume', project='pod', role='lead', state='succeeded',
                incarnation='new-incarnation', generation=None, exit_of=None, **changes):
        import datetime as dt
        from om_roles_thin import placement, runtime_binding

        start = dt.datetime(2026, 9, 23, 10, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=when * 10)
        observed = start + dt.timedelta(seconds=3)
        ended = start + dt.timedelta(seconds=5)
        args = {'role': role, 'project': project} if role == 'lead' else {'role': role}
        if action == 'park_idle':
            args = {'project': project}
        record = {'role': role, 'project': project, 'state': 'running', 'terminal': 'term_fixture',
                  'incarnation': incarnation, 'run': 'run_fixture', 'host': 'local',
                  'worktree': f'{adm.c.HOME}/worktrees/' + project + '/' + role,
                  'route_observation': observed.timestamp(), 'boot_id': 'boot-1', 'orca_invocation': 'test-invocation',
                  'branch': placement(role, project)['branch'], 'orca_runtime': 'test-runtime',
                  'effective_route': {'agent': 'claude', 'model': 'fixture', 'effort': 'high'},
                  'provider_session': '11111111-2222-4333-8444-555555555555',
                  'provider_process': {'pid': 123, 'start_ticks': '1234'}, **changes}
        if generation is not None:
            record['positive_ends'] = generation
        if exit_of:
            prior = runtime_binding(exit_of['role_result']['record'])
            record['runtime_history'] = [dict(prior=prior, kind='native_exit', operation=None,
                before=prior['incarnation'], after=prior['incarnation'], observed_at=start.timestamp())]
        result = {'schema': 'ce-role-result/v1', 'action': 'park' if action == 'park_idle' else action,
                  'outcome': state, 'record': record, 'role': role, 'project': project}
        with patch.object(adm.c, 'iso_now', return_value=start):
            op = self.store.create({'capability': 'dev.roles.' + action, 'args': args, 'state': 'starting'})
        with patch.object(adm.c, 'iso_now', return_value=ended):
            if state == 'succeeded':
                self.store.update(op['id'], lambda o: o.update(state='running'))
            return self.store.update(op['id'], lambda o: o.update(state=state, role_result=result))

    def test_reconcile_records_the_later_verified_binding_once(self):
        old = self.role_op(1, action='park_idle', state='unknown', incarnation='old-incarnation')
        later = self.role_op(2, exit_of=old)
        self.assertEqual([op['id'] for op in self.admin.reconcile()], [old['id']])
        settled = self.store.read(old['id'])
        self.assertEqual(settled['state'], 'failed')
        self.assertIn('superseded', settled['verdict'])
        self.assertIn(later['id'], settled['verdict'])
        self.assertEqual(settled['role_supersession']['operation'], later['id'])
        self.assertEqual(settled['role_result'], old['role_result'])
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(old['id']), settled)
        self.assertEqual(self.launches(), [])

    def test_reconcile_preserves_unknown_when_no_observation_proves_a_later_binding(self):
        self.role_op(0)
        old = self.role_op(1, state='unknown', incarnation='old-incarnation')
        self.role_op(2, project='os')
        self.role_op(3, project='os', role='director')
        self.role_op(4, incarnation='old-incarnation')
        self.role_op(5, route_observation=None)
        self.role_op(6, provider_process=None)
        self.role_op(7, pending='unresolved')
        self.role_op(8, incarnation=None)
        self.role_op(9, state='unknown')
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(old['id']), old)

    def test_a_recorded_later_generation_can_supersede_the_same_incarnation(self):
        old = self.role_op(1, state='unknown', generation=2)
        self.role_op(2, generation=2)
        self.assertEqual(self.admin.reconcile(), [])
        later = self.role_op(3, generation=3)
        self.admin.reconcile()
        self.assertEqual(self.store.read(old['id'])['role_supersession']['operation'], later['id'])

    def test_a_witness_removed_before_the_write_leaves_the_unknown_untouched(self):
        from om_roles_thin import settle_superseded, superseding_bindings

        old = self.role_op(1, state='unknown', incarnation='old-incarnation')
        later = self.role_op(2, exit_of=old)
        witnesses = superseding_bindings(self.store.list(), self.store.meta()['instance'])
        self.store.path_of(later['id']).unlink()
        self.assertEqual(settle_superseded(self.store, old, witnesses), old)
        self.assertEqual(self.store.read(old['id']), old)

    def test_codex_receipt_is_consumed_with_its_exact_exit_even_without_a_provider_process(self):
        old = self.role_op(1, state='unknown', incarnation='old-incarnation', generation=3)
        old = self.store.update(old['id'], lambda row: row.update(
            client_ref='keep-original', request_digest='test-request', initiator={'kind': 'owner'}))
        self.role_op(2, exit_of=old, generation=2)
        self.role_op(3, exit_of=old, route_observation=10**400)
        self.role_op(4, exit_of=old, branch='unrelated')
        self.assertEqual(self.admin.reconcile(), [])
        later = self.role_op(5, exit_of=old, provider_process=None,
                             effective_route={'agent': 'codex', 'model': 'fixture', 'effort': 'high'})
        self.admin.reconcile()
        settled = self.store.read(old['id'])
        self.assertEqual(settled['role_supersession']['operation'], later['id'])
        retry = {'client_ref': 'keep-original', 'request_digest': 'test-request', 'initiator': {'kind': 'owner'}}
        self.assertEqual(self.store.find_request(retry), settled)
        self.assertIsNone(self.store.find_request(dict(retry, client_ref='new-instruction')))

    def test_a_newer_wall_time_cannot_replace_exit_or_generation_proof(self):
        old = self.role_op(1, state='unknown', incarnation='old-incarnation')
        self.role_op(2)
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(old['id']), old)

    def test_a_changed_native_identity_invalidates_the_witness_under_lock(self):
        from om_roles_thin import settle_superseded, superseding_bindings

        old = self.role_op(1, state='unknown', incarnation='old-incarnation')
        later = self.role_op(2, exit_of=old)
        witnesses = superseding_bindings(self.store.list(), self.store.meta()['instance'])
        self.store.update(later['id'], lambda row: row['role_result']['record'].update(orca_invocation='changed'))
        self.assertEqual(settle_superseded(self.store, old, witnesses), old)
        self.assertEqual(self.store.read(old['id']), old)

    def test_native_status_needs_the_physical_worktree_proof(self):
        from om_roles_thin import proof_binding

        old = self.role_op(1, state='unknown', incarnation='old-incarnation')
        later = self.role_op(2, action='status', exit_of=old)
        record = later['role_result']['record']
        proof = proof_binding(record)
        self.store.update(later['id'], lambda row: row['role_result'].update(
            native_state='live', observed_at=record['route_observation'], proof=proof))
        self.assertEqual(self.admin.reconcile(), [])
        proof['worktree_identity'] = [[10, 11], [10, 12], [10, 13]]
        self.store.update(later['id'], lambda row: row['role_result'].update(proof=proof))
        self.admin.reconcile()
        self.assertEqual(self.store.read(old['id'])['role_supersession']['operation'], later['id'])

    def test_hermes_director_can_prove_a_legacy_uuid_binding_ended(self):
        old = self.role_op(1, role='director', project='os', state='unknown', incarnation='old-incarnation')
        later = self.role_op(2, role='director', project='os', exit_of=old,
                             provider_session='local-' + 'a' * 64,
                             effective_route={'agent': 'hermes', 'provider': 'fixture',
                                              'model': 'fixture', 'effort': 'high'})
        self.admin.reconcile()
        self.assertEqual(self.store.read(old['id'])['role_supersession']['operation'], later['id'])

    def test_superseded_same_reference_retries_survive_a_generation_change(self):
        cap = caps.get('dev.roles.resume')
        args = {'role': 'lead', 'project': 'pod'}
        source = {'kind': 'owner-cli', 'id': 'fixed-owner-instruction'}
        for kind in ('owner', 'typed-caller'):
            with self.subTest(kind=kind):
                who = {'kind': kind}
                caller = {'authority': 'fixed'} if kind == 'typed-caller' else None
                def request(target, at_generation):
                    with patch('om_roles_thin.binding_generation', return_value=at_generation):
                        identity = self.admin.request_identity(cap, target, who, source, 'stable-ref',
                                                               verified_caller=caller)
                    return dict(identity, capability=cap.id, args=target, verified_caller=caller)
                saved = self.store.create(dict(request(args, 1), state='failed', role_supersession={'operation': 'fixture'}))
                retry = request(args, 2)
                self.assertNotEqual(retry['request_digest'], saved['request_digest'])
                self.assertEqual(self.store.find_request(retry), saved)
                with self.assertRaises(st.RequestConflict):
                    self.store.find_request(request(dict(args, project='os'), 2))

    def test_unreadable_peers_do_not_block_reconcile_or_relax_strict_inventory(self):
        old = self.role_op(1, state='unknown', incarnation='old-incarnation')
        later = self.role_op(2, exit_of=old)
        with self.store.path_of('op-111111111111').open('wb') as oversized:
            oversized.truncate(4 * 1024 * 1024 + 1)
        self.store.path_of('op-222222222222').write_text('[]')
        self.assertEqual([op['id'] for op in self.admin.reconcile()], [old['id']])
        self.assertEqual(self.store.read(old['id'])['role_supersession']['operation'], later['id'])
        with self.assertRaises(st.StoreError):
            self.store.list(strict=True)

    def test_reconcile_returns_one_count_for_unreadable_operation_records(self):
        self.store.path_of('op-111111111111').write_text('[')
        self.store.path_of('op-222222222222').write_text('[]')
        result = self.admin.reconcile()
        self.assertEqual(result, [])
        self.assertEqual(result.unreadable, 2)

# ---------- the table ----------


class RoleReconcileSelfSettleTests(AdminCase):
    """#649: an UNKNOWN dev.roles.reconcile settles itself only when a later root-side reconcile of the same role
    verified it live; a reconcile that cannot verify a role creates no operation of its own."""

    class Orca:
        """The one native read a reconcile makes: is the role's recorded terminal live in Orca."""

        def __init__(self, live=True):
            self.live, self.reads = live, []

        def terminal_live(self, handle):
            self.reads.append(handle)
            if isinstance(self.live, Exception):
                raise self.live
            return {'handle': handle, 'connected': True} if self.live and handle else None

    def setUp(self):
        super().setUp()
        from om_roles_thin import RoleRecords, placement
        for role, project in (('director', 'os'), ('lead', 'pod'), ('lead', 'example.com')):
            RoleRecords(self.store).change(role, project, lambda row: None, create={
                'role': role, 'project': project, 'branch': placement(role, project)['branch'],
                'state': 'running', 'terminal': 'term_' + role + '-1',
                'run': 'run_' + role + '-1', 'incarnation': 'inc-1'})

    def stale(self, role='lead', project='pod', verdict='The exact native agent could not be verified.', **extra):
        """A dev.roles.reconcile left UNKNOWN by an earlier release, an hour ago."""
        import datetime as dt
        args = {'role': role} if role == 'director' else {'role': role, 'project': project}
        with patch.object(adm.c, 'iso_now', return_value=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)):
            return self.store.create(dict({'capability': 'dev.roles.reconcile', 'args': args, 'state': 'unknown',
                                           'verdict': verdict}, **extra))

    def reconcile_front(self, role='lead', project='pod', live=True):
        """One root-side dev.roles.reconcile, run by its real family front."""
        import om_roles_thin
        args = {'role': role} if role == 'director' else {'role': role, 'project': project}
        op = self.store.create({'capability': 'dev.roles.reconcile', 'args': args, 'state': 'starting'})
        with patch.object(om_roles_thin, 'Native', return_value=self.Orca(live)):
            try:
                om_roles_thin._front_role(op, args, {'kind': 'typed-caller'}, admin=self.admin)
            except Exception:
                pass
        return self.store.read(op['id'])

    def test_a_later_healthy_reconcile_settles_only_that_roles_reconcile_op_with_evidence(self):
        pod = self.stale()
        director = self.stale(role='director', verdict='Native effective model and effort are unavailable.')
        other_lead = self.stale(project='example.com', verdict='A unique role runtime could not be verified.')
        install = self.store.create({'capability': 'dev.release.install', 'args': {'sha': 'a' * 40},
                                     'state': 'unknown', 'verdict': 'the executor left no result'})
        later = self.reconcile_front()
        self.assertEqual((later['state'], later['role_result']['code']), ('succeeded', 'reconciled_live'))
        self.assertEqual([op['id'] for op in self.admin.reconcile()], [pod['id']])
        settled = self.store.read(pod['id'])
        self.assertEqual(settled['state'], 'failed')
        self.assertEqual((settled['resolved']['by'], settled['resolved']['why'], settled['resolved']['evidence']),
                         ('reconcile', 'later reconcile verified healthy', later['id']))
        proof = settled['role_reconcile_verified']
        self.assertEqual((proof['operation'], proof['role'], proof['project'], proof['terminal']),
                         (later['id'], 'lead', 'pod', 'term_lead-1'))
        self.assertEqual(proof['unknown_verdict'], 'The exact native agent could not be verified.')
        self.assertIn('later reconcile ' + later['id'] + ' verified lead pod healthy', settled['verdict'])
        self.assertEqual(st.role_settlement_label(settled), 'settled by a later reconcile ' + later['id'])
        self.assertIsNone(st.role_settlement_label(dict(settled, role_reconcile_verified={'operation': 'not an id'})))
        for untouched in (director, other_lead, install):
            self.assertEqual(self.store.read(untouched['id']), untouched)
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(pod['id']), settled)
        self.assertEqual(self.launches(), [])
        later_director = self.reconcile_front(role='director')
        self.admin.reconcile()
        self.assertEqual(self.store.read(director['id'])['role_reconcile_verified']['operation'], later_director['id'])
        self.assertEqual(self.store.read(other_lead['id']), other_lead)
        self.assertEqual(self.store.read(install['id']), install)

    def test_a_failed_verification_never_settles(self):
        old = self.stale()
        exited = self.reconcile_front(live=False)
        self.assertEqual(exited['role_result']['code'], 'reconciled_exited')
        unread = self.reconcile_front(live=OSError('Orca did not answer'))
        self.assertEqual(unread['state'], 'running')                 # the front raised: no positive result
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(old['id']), old)

    def test_a_reconcile_before_the_op_went_unknown_or_of_another_role_proves_nothing(self):
        self.reconcile_front(project='example.com')
        import datetime as dt
        self.reconcile_front()
        with patch.object(adm.c, 'iso_now', return_value=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)):
            old = self.store.create({'capability': 'dev.roles.reconcile', 'args': {'role': 'lead', 'project': 'pod'},
                                     'state': 'unknown', 'verdict': 'fixture'})
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(old['id']), old)

    def test_an_op_that_named_more_than_its_role_or_ran_steps_is_never_settled(self):
        branch = self.stale(role='director', args={'role': 'director', 'branch': 'orca/ce-director'})
        stepped = self.stale(steps=[{'n': 1, 'unit': 'om-admin-0123456789ab.service', 'state': 'unknown'}])
        self.reconcile_front(role='director')
        self.reconcile_front()
        self.admin.reconcile()
        self.assertEqual(self.store.read(branch['id']), branch)
        self.assertEqual(self.store.read(stepped['id']), stepped)

    def test_evidence_changed_before_the_write_leaves_the_unknown_untouched(self):
        from om_roles_thin import reconcile_verifications, settle_reconcile_verified
        old = self.stale()
        later = self.reconcile_front()
        found = reconcile_verifications(self.store.list(), self.store.meta()['instance'])
        self.store.update(later['id'], lambda row: row['role_result'].update(code='reconciled_exited'))
        self.assertEqual(settle_reconcile_verified(self.store, old, found), old)
        self.assertEqual(self.store.read(old['id']), old)

    def test_a_reconcile_that_cannot_verify_a_role_creates_no_operation_per_tick(self):
        import om_roles_thin
        from om_roles_thin import RoleRecords
        old = self.stale()
        before = sorted(op['id'] for op in self.store.list())
        for _ in range(3):                                  # three ticks: the reconcile reads, the admin settles
            for live in (False, OSError('Orca did not answer')):
                orca = self.Orca(live)
                try:
                    om_roles_thin.lifecycle('reconcile', 'lead', 'pod', store=self.store, native=orca)
                except OSError:
                    pass
                self.assertEqual(orca.reads, ['term_lead-1'])
            self.admin.reconcile()
        self.assertEqual(sorted(op['id'] for op in self.store.list()), before)
        self.assertEqual(self.store.read(old['id']), old)          # still unverified, still visible
        self.assertEqual(RoleRecords(self.store).get('lead', 'pod')['state'], 'parked')


class OwnerRequestAvailabilityTests(AdminCase):
    def test_A2_owner_store_availability_has_its_own_refusal_code(self):
        import om_owner_requests as requests
        root = requests.Requests(self.store).root
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        req = {'v': 1, 'op': 'owner.card.lookup', 'message_id': 10}
        with self.assertRaises(adm.Refusal) as failure:
            self.admin.internal(req, {'kind': 'relay'})
        self.assertEqual(failure.exception.code, 'owner_request_unavailable')
        self.assertEqual(root.stat().st_mode & 0o777, 0o755)
        root.chmod(0o700)
        with self.assertRaises(adm.Refusal) as missing:
            self.admin.internal(req, {'kind': 'relay'})
        self.assertEqual(missing.exception.code, 'owner_request')


class CapabilityTableTests(unittest.TestCase):
    def test_the_table_is_finite_complete_and_consistent(self):
        self.assertEqual(caps.problems(), [])
        self.assertGreaterEqual(len(caps.CAPABILITIES), 50)
        for cap in caps.CAPABILITIES:
            with self.subTest(cap.id):
                for name in ('summary', 'targets', 'profile', 'effect', 'readback'):
                    self.assertTrue(getattr(cap, name))
                self.assertTrue(cap.positive and cap.negative)
                self.assertIn(cap.cls, caps.CLASSES)

    def test_every_positive_case_validates_and_every_negative_case_is_refused_for_its_reason(self):
        for cap in caps.CAPABILITIES:
            for args in cap.positive:
                with self.subTest(cap.id, args=args):
                    cap.validate(args, CTX)
            for args, code in cap.negative:
                with self.subTest(cap.id, args=args):
                    with self.assertRaises(caps.Invalid) as e:
                        cap.validate(args, CTX)
                    self.assertEqual(e.exception.code, code)

    def test_only_the_owner_level_executor_takes_a_command(self):
        # Typed rows say what they do; arbitrary work is owner.exec, one row, named as such.
        forbidden = {'argv', 'command', 'cmd', 'script', 'route', 'url', 'endpoint', 'shell', 'python', 'sudo', 'remote'}
        for cap in caps.CAPABILITIES:
            if cap.family in ('T', 'X'):    # confinement is the boundary in T; X is the owner-level executor
                continue
            with self.subTest(cap.id):
                self.assertFalse(forbidden & set(cap.inputs))
        self.assertEqual(caps.get('owner.exec').profile, 'owner')
        self.assertTrue({'argv', 'script', 'consequence'} <= set(caps.get('owner.exec').inputs))

    def test_unknown_inputs_and_unknown_capabilities_are_refused_never_ignored(self):
        with self.assertRaises(caps.Invalid) as e:
            caps.get('github.repo.delete')
        self.assertEqual(e.exception.code, 'unknown_capability')
        with self.assertRaises(caps.Invalid) as e:
            caps.get('github.issue.comment').validate({'repo': OS_REPO, 'number': 1, 'body': 'x',
                                                       'labels': ['type:bug']}, CTX)
        self.assertEqual(e.exception.code, 'unknown_key')
        for retired in ('admin.objective.open', 'admin.exceptional.request', 'exceptional.run', 'admin.mode.stricter'):
            with self.subTest(retired), self.assertRaises(caps.Invalid):
                caps.get(retired)

    def test_credentialed_rows_name_their_credentials_and_run_in_their_own_identity(self):
        for cap in caps.CAPABILITIES:
            if cap.audience:
                with self.subTest(cap.id):
                    self.assertIn(cap.profile, ('govx', 'root'))
                    self.assertTrue(set(cap.audience) <= {'github-native', 'gateway-key'})

    def test_disruptive_rows_carry_their_notice_and_the_monitor_only_observes_and_repairs(self):
        for cap in caps.CAPABILITIES:
            if cap.cls == 'D':
                self.assertTrue(cap.notice, cap.id)
            if 'monitor' in cap.peers:
                self.assertIn(cap.cls, ('O', 'R'), cap.id)
        self.assertIn('Orca', caps.get('dev.orca.maintain').notice)

    def test_secret_shaped_and_bidirectional_text_is_refused_in_bodies(self):
        cap = caps.get('github.issue.comment')
        for body in ('see ghp_' + 'a' * 36, 'Authorization: Bearer ' + 'x' * 30, 'evil‮txt.exe', 'a\x00b'):
            with self.subTest(body[:12]):
                with self.assertRaises(caps.Invalid):
                    cap.validate({'repo': OS_REPO, 'number': 1, 'body': body}, CTX)

    def test_a_merge_over_failed_checks_and_a_workflow_push_state_their_consequence(self):
        merge = caps.get('github.pr.merge')
        pr = {'repo': OS_REPO, 'number': 1, 'expected_head_sha': 'a' * 40, 'method': 'squash'}
        merge.validate(dict(pr, override_failed_checks=True, consequence='Merges with the docs check red.'), CTX)
        with self.assertRaises(caps.Invalid):
            merge.validate(dict(pr, override_failed_checks=True), CTX)
        caps.get('git.push').validate({'project': 'os', 'branch': 'agent/x', 'sha': 'a' * 40,
                                       'consequence': 'The workflow change runs on push.'}, CTX)


class RetiredCapabilityTests(AdminCase):
    """A capability a release removed (om_admin_capabilities.RETIRED): its stored operations are still shown and
    the owner can settle one; nothing admits, plans or lists it again."""

    def setUp(self):
        super().setUp()
        self.set_up()

    def stored(self, capability, state='unknown'):
        op = self.store.create({'capability': capability, 'class': caps.RETIRED[capability][0], 'state': 'requested', 'args': {},
                                'steps': [], 'plan': {}, 'plan_digest': 'sha256:x', 'notices': 1,
                                'initiator': {'kind': 'admission'}, 'epoch': self.store.state()['epoch']})
        for s in ('planned', 'starting', 'running', 'unknown')[:('planned', 'starting', 'running', 'unknown').index(state) + 1]:
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        return self.store.read(op['id'])

    def test_a_retired_id_is_outside_the_table_and_get_refuses_it(self):
        self.assertIn('dev.scratch.sweep', caps.RETIRED)
        for ident, (cls, family, profile) in caps.RETIRED.items():
            with self.subTest(ident):
                self.assertNotIn(ident, caps.BY_ID)
                self.assertNotIn(ident, [cap.id for cap in caps.CAPABILITIES])
                self.assertNotIn(ident, [row['id'] for row in caps.table()])
                with self.assertRaises(caps.Invalid) as refused:
                    caps.get(ident)
                self.assertEqual(refused.exception.code, 'unknown_capability')
                row = caps.recorded(ident)
                self.assertEqual((row.id, row.cls, row.family, row.profile), (ident, cls, family, profile))
                self.assertEqual((row.peers, row.inputs, row.implemented, row.planned), ((), {}, '', ''))
                for table in families.TABLES:
                    self.assertNotIn(ident, families.table(table))
        self.assertIs(caps.recorded('owner.exec'), caps.get('owner.exec'))
        with self.assertRaises(caps.Invalid):
            caps.recorded('exceptional.run')    # never in a RETIRED map: still unknown

    def test_a_retired_capability_is_never_admitted_planned_or_listed(self):
        import om_admin_cli as acli
        for ident in caps.RETIRED:
            with self.subTest(ident):
                for who in (self.integration(), self.hermes(), {'kind': 'owner', 'peer': 'owner', 'unit': None, 'scope': None}):
                    with self.assertRaises(adm.Refusal) as refused:
                        self.admin.request({'v': 3, 'capability': ident, 'args': {}, 'client_ref': 'again'}, who)
                    self.assertEqual(refused.exception.code, 'unknown_capability')
                with self.assertRaises(caps.Invalid):
                    self.admin.plan(caps.get(ident), {})
                self.assertNotIn(ident, [row['id'] for row in acli.capabilities_model()['capabilities']])
                self.assertNotIn(ident, acli.render_capabilities())
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.launches(), [])

    def test_a_waiting_or_planned_operation_of_a_retired_capability_never_starts(self):
        for ident in caps.RETIRED:
            with self.subTest(ident):
                op = self.stored(ident, 'planned')
                self.store.update(op['id'], lambda o: o.update(waiting_on=['op-0123456789ab']))
                self.admin.start_waiting()
                ended = self.store.read(op['id'])
                self.assertEqual(ended['state'], 'interrupted')
                self.assertIn('could not start after waiting', ended['verdict'])
                with self.assertRaises((adm.Refusal, caps.Invalid)):
                    self.admin.run_launch(self.stored(ident, 'planned')['id'])
                with self.assertRaises((adm.Refusal, caps.Invalid)):
                    self.admin.run_front(self.stored(ident, 'running')['id'])
        self.assertEqual(self.launches(), [])

    def test_a_stored_operation_of_a_retired_capability_is_shown_and_listed(self):
        import om_admin_cli as acli
        for ident in caps.RETIRED:
            with self.subTest(ident):
                op = self.stored(ident)
                self.assertEqual(self.admin.view(op)['capability'], ident)
                self.assertEqual(self.admin.view(op)['status'], 'unknown')
                shown = '\n'.join(acli.show_lines(acli.redact(op)))
                self.assertIn('Capability   ' + ident + ': Removed from OS', shown)
                self.assertIn('State        unknown', shown)
                listed = [acli.row(found) for found in acli.operations(self.store)]
                self.assertIn(ident, acli.render_ops(listed, True))
                self.assertIn(op['id'], adm.status_html(self.admin.state(), self.store.list()))

    def test_reconcile_leaves_a_retired_unknown_unknown_and_runs_nothing(self):
        for ident in caps.RETIRED:
            with self.subTest(ident):
                op = self.stored(ident)
                self.assertEqual(self.admin.reconcile(), [])
                self.assertEqual(self.admin.readback_remote(op['id'])['readback'], 'not applicable')
                self.assertEqual(self.store.read(op['id'])['state'], 'unknown')
        self.assertEqual(self.launches(), [])

    def test_unrecognized_unknown_does_not_block_later_native_readback(self):
        import om_admin_cli as cli

        def store_unknown(capability):
            op = self.store.create({'capability': capability, 'state': 'requested', 'steps': []})
            for state in ('planned', 'starting', 'running', 'unknown'):
                self.store.update(op['id'], lambda row, state=state: row.update(state=state))
            return self.store.read(op['id'])

        unavailable = store_unknown('example.unavailable')
        known = store_unknown('dev.orca.maintain')
        list_ops = self.store.list

        def ordered_ops(*args, **kwargs):
            return sorted(list_ops(*args, **kwargs), key=lambda op: op['id'] != unavailable['id'])

        def readback(capability):
            self.assertEqual(capability, known['capability'])
            return lambda _: 'succeeded'

        with patch.object(self.store, 'list', side_effect=ordered_ops), \
                patch.object(families, 'readback', side_effect=readback):
            self.admin.reconcile()
            self.assertEqual(self.admin._readback_locked(unavailable), ('unchanged', unavailable))
            self.assertEqual(self.admin.readback_remote(unavailable['id'])['readback'], 'not applicable')
        self.assertEqual(self.store.read(unavailable['id']), unavailable)
        self.assertEqual(self.store.read(known['id'])['state'], 'succeeded')
        self.assertIn("not in this release's table", '\n'.join(cli.show_lines(cli.redact(unavailable))))
        self.assertEqual(self.launches(), [])

    def test_the_owner_settles_a_retired_unknown_and_no_effect_runs(self):
        owner = {'kind': 'owner', 'session': 'session-7.scope'}
        for ident in caps.RETIRED:
            for outcome in ('succeeded', 'failed'):
                with self.subTest(ident, outcome=outcome):
                    op = self.stored(ident)
                    self.assertEqual(self.admin.preview_resolution(op['id'], outcome)['outcome'], 'preview')
                    out = self.admin.resolve(op['id'], outcome, owner, 'checked by the owner over SSH')
                    self.assertEqual((out['outcome'], out['op']['state']), (outcome, outcome))
                    settled = self.store.read(op['id'])
                    self.assertEqual((settled['state'], settled['resolved']['by']), (outcome, 'owner'))
                    self.admin.announce(settled)
        self.assertEqual(self.launches(), [])

    def test_a_stored_conditional_maintenance_parent_and_its_child_stay_records(self):
        """#403: conditional maintenance is removed. A parent an earlier release left running, with its receipts, hold
        and roster, is shown, listed, announced and settled like any retired record; its child never gets an effect."""
        import om_admin_cli as acli
        parent = self.stored('dev.maintenance.conditional', 'running')
        maintenance = {'receipts': {'effect:0': {'op': 'op-0123456789ab', 'client_ref': 'maintenance:' + 'a' * 40}},
                       'hold': {'code': 'safe_point', 'reason': 'A lead has not confirmed its safe point.',
                                'announce': True, 'key': '1' * 16},
                       'roster': {'roles': [], 'coordinators': []}, 'safe_points': {}}
        parent = self.store.update(parent['id'], lambda o: o.update(maintenance=maintenance,
                                                                     announced={'held:' + '1' * 16: True}))
        self.assertIn('Capability   dev.maintenance.conditional: Removed from OS',
                      '\n'.join(acli.show_lines(acli.redact(parent))))
        self.assertIn(parent['id'], acli.render_ops([acli.row(found) for found in acli.operations(self.store)], True))
        self.admin.announce(parent)
        self.assertEqual(self.admin.reconcile(), [])
        self.assertEqual(self.store.read(parent['id'])['state'], 'running')
        cap = caps.get('dev.orca.maintain')
        args = {'action': 'drain'}
        with patch.object(families, 'planner', return_value=None):
            plan = self.admin.plan(cap, args)
        child = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': args, 'state': 'planned',
                                   'steps': [], 'plan': plan, 'plan_digest': adm.plan_digest(plan),
                                   'epoch': self.store.state()['epoch'], 'source': {'kind': 'telegram', 'update_id': 7},
                                   'initiator': {'kind': 'admitted-continuation', 'unit': None, 'scope': None},
                                   'conditional_maintenance': {'parent': parent['id'], 'key': 'effect:0'}})
        with self.assertRaises(adm.Refusal) as refused:
            self.admin.effect_binding(child, cap)
        self.assertEqual(refused.exception.code, 'continuation')
        with self.assertRaises(adm.Refusal):
            self.admin.continue_admitted(parent['id'], cap.id, args, client_ref='maintenance-again',
                                         binding_key='effect:1')
        # After a reboot its front is gone: reconcile makes it unknown, and j3w1 settles it.
        with patch.object(st, 'boot_id', return_value='boot-after-the-release'):
            self.assertEqual(sorted(o['id'] for o in self.admin.reconcile()), sorted([parent['id'], child['id']]))
        self.assertEqual((self.store.read(parent['id'])['state'], self.store.read(child['id'])['state']),
                         ('unknown', 'interrupted'))
        out = self.admin.resolve(parent['id'], 'failed', {'kind': 'owner', 'session': 'session-7.scope'}, 'checked')
        self.assertEqual((out['outcome'], self.store.read(parent['id'])['state']), ('failed', 'failed'))
        self.assertEqual(self.launches(), [])

    def test_stored_lead_quota_operations_show_list_and_settle_with_no_role_restored(self):
        """#403: the lead quota fallback is removed. Its stored operations, as an earlier release wrote them (full
        args, quota_result, a complete restoration receipt), stay records; an UNKNOWN one settles like any other."""
        import om_admin_cli as acli
        args = {'subject': 'lead', 'project': 'os', 'direction': 'fallback', 'trigger': 'owner'}
        owner = {'kind': 'owner', 'session': 'session-7.scope'}
        def restored(o, result):
            # The complete restoration receipt the removed settlement wrote (its typed ResolveResult included).
            receipt = {'schema': 'ce-settlement/v1', 'id': 'settle-' + 'a' * 24, 'operation': o['id'],
                       'requested_outcome': 'failed', 'original_class': 'governed_preparation', 'observed_class': None,
                       'target': None, 'phase': 'complete', 'kind': 'restoration',
                       'last_confirmed_step': 'role_and_receipt', 'result': result}
            o.update(state='failed', args=args, quota_front={'attempt': 1, 'state': 'returned'}, front_claimed=False,
                     quota_result={'outcome': 'failed', 'code': 'preparation_no_effect', 'message': 'old'},
                     resolved={'by': 'owner', 'session': 'session-7.scope'}, settlement=receipt)
        complete = {'outcome': 'failed', 'class': 'governed_preparation', 'role_restored': True,
                    'op': {'id': 'op-0123456789ab', 'capability': 'dev.quota.continue', 'class': 'R', 'state': 'failed',
                           'updated_at': None, 'snapshot_state': 'last_confirmed'},
                    'reason': {'code': 'settlement_role_restored', 'binding': 'sha256:' + 'b' * 64,
                               'message': 'Owner outcome recorded; the exact original role was restored.',
                               'action': 'finish_receipt', 'next_command': None, 'next_instruction': None},
                    'settlement': None}
        settled = self.stored('dev.quota.continue', 'running')
        settled = self.store.update(settled['id'], lambda o: restored(o, complete))
        self.assertIn('dev.quota.continue: Removed from OS', '\n'.join(acli.show_lines(acli.redact(settled))))
        self.assertIn(settled['id'], acli.render_ops([acli.row(found) for found in acli.operations(self.store)], True))
        roles_before = sorted((self.store.root / 'roles').glob('*')) if (self.store.root / 'roles').exists() else []
        for read in (lambda: self.admin.preview_resolution(settled['id'], 'failed'),
                     lambda: self.admin.resolve(settled['id'], 'failed', owner, 'read again')):
            replayed = read()
            self.assertEqual((replayed['outcome'], replayed['reason']['code'], replayed['role_restored']),
                             ('failed', 'settlement_already_recorded', True))   # the old receipt, read back as it was
        self.assertEqual(self.store.read(settled['id']), settled)               # idempotent: nothing written
        self.assertEqual(sorted((self.store.root / 'roles').glob('*')) if (self.store.root / 'roles').exists() else [],
                         roles_before)                                           # and no role record touched
        # A malformed receipt (its result without the reason) is refused and changes nothing.
        broken = self.stored('dev.quota.continue', 'running')
        broken = self.store.update(broken['id'], lambda o: restored(o, {'outcome': 'failed', 'role_restored': True}))
        self.assertEqual(self.admin.preview_resolution(broken['id'], 'failed')['outcome'], 'refused')
        self.assertEqual(self.admin.resolve(broken['id'], 'failed', owner, 'read again')['outcome'], 'refused')
        self.assertEqual(self.store.read(broken['id']), broken)
        unknown = self.stored('dev.quota.continue')
        self.store.update(unknown['id'], lambda o: o.update(args=args, quota_result={'outcome': 'unknown'}))
        out = self.admin.resolve(unknown['id'], 'failed', owner, f'checked by {OWNER_NAME} over SSH')
        self.assertEqual((out['outcome'], out['role_restored'], out['class']), ('failed', False, 'ordinary_unknown'))
        self.assertEqual(self.store.read(unknown['id'])['settlement']['kind'], 'resolution')
        self.assertEqual(self.launches(), [])


# ---------- the store ----------

class StoreTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = pathlib.Path(t.name)
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()

    def test_private_try_lock_refuses_real_contention_and_default_still_waits(self):
        import fcntl
        waiting, acquired = threading.Event(), threading.Event()
        flock, attempts = fcntl.flock, []
        def tracked(fd, operation):
            if operation == fcntl.LOCK_EX and threading.current_thread() is not threading.main_thread():
                attempts.append(operation)
                waiting.set()
            return flock(fd, operation)
        def ordinary():
            with self.store.lock():
                acquired.set()
        with futures.ThreadPoolExecutor(max_workers=1) as pool, patch.object(fcntl, 'flock', side_effect=tracked):
            with self.store.lock():
                with self.assertRaises(BlockingIOError):
                    with self.store.lock(_blocking=False):
                        self.fail('A contended try-lock entered its transaction')
                worker = pool.submit(ordinary)
                self.assertTrue(waiting.wait(3))
                self.assertFalse(acquired.is_set())
            worker.result(timeout=3)
        self.assertEqual(attempts, [fcntl.LOCK_EX])
        self.assertTrue(acquired.is_set())
        with self.store.lock(_blocking=False):
            self.assertEqual(self.store.state()['epoch'], 1)

    def test_init_is_private_idempotent_and_anchored(self):
        meta = self.store.init()
        # 0711: pub/status.json can be opened by name; nothing here can be listed or read otherwise.
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp / 'admin').st_mode), 0o711)
        for name in ('state.json', 'store.json'):
            self.assertEqual(stat.S_IMODE(os.stat(self.tmp / 'admin' / name).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp / 'admin/ops').st_mode), 0o700)
        self.assertEqual(self.store.init()['instance'], meta['instance'])
        self.assertFalse(self.store.foreign())
        self.assertEqual((self.store.state()['mode'], self.store.state()['setup']), ('normal', None))

    def test_a_copied_or_restored_store_is_foreign(self):
        (self.tmp / 'anchor/instance').write_text('somebody-else\n')
        self.assertTrue(self.store.foreign())

    def test_transitions_are_checked_and_history_is_kept(self):
        op = self.store.create({'capability': 'github.read', 'state': 'requested'})
        self.store.update(op['id'], lambda o: o.update(state='planned'))
        with self.assertRaises(st.StoreError):
            self.store.update(op['id'], lambda o: o.update(state='succeeded'))
        self.assertEqual([h['state'] for h in self.store.read(op['id'])['history']], ['requested', 'planned'])
        for terminal in st.TERMINAL:
            self.assertNotIn(terminal, st.TRANSITIONS)
        for retired in ('awaiting-approval', 'approved'):     # readable history of 3.x records, never entered
            self.assertNotIn(retired, [s for targets in st.TRANSITIONS.values() for s in targets])

    def test_the_modes_are_normal_and_stopped_and_every_change_bumps_the_epoch(self):
        epoch = self.store.state()['epoch']
        self.store.set_mode('stopped', by='telegram-owner', reason='/os_stop')
        self.assertEqual(self.store.state()['epoch'], epoch + 1)
        self.store.set_mode('normal', by='hermes-gateway', reason='resume')
        self.assertEqual((self.store.state()['mode'], self.store.state()['epoch']), ('normal', epoch + 2))
        self.store.set_mode('normal', by='owner-ssh')
        self.assertEqual(self.store.state()['epoch'], epoch + 2)
        for retired in ('observe-only', 'exceptional'):
            with self.subTest(retired), self.assertRaises(st.StoreError):
                self.store.set_mode(retired, by='owner-ssh')

    def test_the_public_status_holds_no_inputs_plans_or_sources(self):
        self.store.create({'capability': 'github.issue.comment', 'args': {'body': 'secret plan text'},
                           'source': {'kind': 'telegram', 'text_sha256': 'f' * 64}, 'state': 'requested'})
        self.store.update_state(lambda s: s.update(setup={'at': '2026-10-05T10:00:00+00:00'}))
        text = (self.tmp / 'admin/pub/status.json').read_text()
        self.assertNotIn('secret plan text', text)
        self.assertNotIn('f' * 64, text)
        self.assertTrue(json.loads(text)['ready'])
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp / 'admin/pub/status.json').st_mode), 0o644)

    def test_finished_operations_are_pruned_after_their_retention_and_open_ones_never(self):
        import datetime
        old = (st.c.iso_now() - datetime.timedelta(days=5)).isoformat()
        made = {}
        for name, cls, state in (('o-done', 'O', 'succeeded'), ('m-done', 'M', 'succeeded'), ('o-open', 'O', 'running')):
            op = self.store.create({'capability': 'github.identity', 'class': cls, 'args': {}, 'state': 'requested'})
            path = self.store.path_of(op['id'])          # aged by hand: transitions always stamp the present
            data = json.loads(path.read_text())
            data.update(state=state, updated_at=old)
            path.write_text(json.dumps(data))
            (self.store.ops / (op['id'] + '.result.1.json')).write_text('{}')
            made[name] = op['id']
        removed = self.store.prune()
        self.assertEqual(removed, [made['o-done']])
        self.assertFalse((self.store.ops / (made['o-done'] + '.result.1.json')).exists())
        self.assertEqual(sorted(o['id'] for o in self.store.list()), sorted([made['m-done'], made['o-open']]))

    def test_retained_output_is_pruned_only_with_its_finished_operation(self):
        import datetime
        old = (st.c.iso_now() - datetime.timedelta(days=31)).isoformat()
        logs = {}
        for state in ('succeeded', 'unknown', 'running'):
            op = self.store.create({'capability': 'owner.exec', 'class': 'M', 'state': 'requested'})
            data = dict(op, state=state, updated_at=old)
            self.store.path_of(op['id']).write_text(json.dumps(data))
            log = self.store.ops / (op['id'] + '.result.1.output.log')
            log.write_text('redacted output\n')
            logs[state] = log
        self.store.prune()
        self.assertFalse(logs['succeeded'].exists())
        self.assertTrue(logs['unknown'].exists())
        self.assertTrue(logs['running'].exists())

    def test_writes_are_atomic_and_leave_no_temporary_files(self):
        op = self.store.create({'capability': 'github.read', 'state': 'requested'})
        with patch('os.fsync', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.store.update(op['id'], lambda o: o.update(state='planned'))
        self.assertEqual(self.store.read(op['id'])['state'], 'requested')
        self.assertEqual([p.name for p in (self.tmp / 'admin/ops').iterdir() if p.name.startswith('.')], [])

    def test_raw_owner_prune_preserves_open_records_and_recent_orphans(self):
        import datetime
        now = st.c.iso_now()
        old = now - datetime.timedelta(days=31)
        owner = self.store.root / 'owner'
        owner.mkdir(mode=0o700)
        files = {}
        for state in st.STATES:
            op = self.store.create({'capability': 'owner.exec', 'state': 'requested'})
            self.store.path_of(op['id']).write_text(json.dumps(dict(op, state=state, updated_at=old.isoformat())))
            files[state] = [owner / (op['id'] + ext) for ext in ('.sh', '.log')]
            for path in files[state]:
                path.write_text('synthetic raw material')
                os.utime(path, (old.timestamp(), old.timestamp()))
        for name, age in (('op-000000000001.sh', 31), ('op-000000000001.log', 31),
                          ('op-000000000002.sh', 29), ('op-000000000002.log', 29)):
            path = owner / name
            path.write_text('synthetic orphan')
            at = (now - datetime.timedelta(days=age)).timestamp()
            os.utime(path, (at, at))
        # Retained terminal metadata does not justify retaining its unredacted raw files.
        self.assertEqual(self.store.prune(now=now, keep=lambda op: True), [])
        for state, paths in files.items():
            with self.subTest(state=state):
                self.assertEqual([path.exists() for path in paths], [state not in st.TERMINAL] * 2)
        for name in ('op-000000000001.sh', 'op-000000000001.log'):
            self.assertFalse((owner / name).exists())
        for name in ('op-000000000002.sh', 'op-000000000002.log'):
            self.assertTrue((owner / name).exists())

    def test_raw_owner_prune_leaves_symlinks_and_nonmatching_names(self):
        import datetime
        now = st.c.iso_now()
        old = (now - datetime.timedelta(days=31)).timestamp()
        owner = self.store.root / 'owner'
        owner.mkdir(mode=0o700)
        outside = self.tmp / 'outside'
        outside.write_text('keep fixture')
        os.utime(outside, (old, old))
        link = owner / 'op-000000000001.log'
        link.symlink_to(outside)
        os.utime(link, (old, old), follow_symlinks=False)
        directory = owner / 'op-000000000003.sh'
        directory.mkdir()
        os.utime(directory, (old, old))
        names = ('op-invalid.sh', 'op-000000000001.log.extra', '.op-000000000001.sh', 'other.log')
        for name in names:
            path = owner / name
            path.write_text('keep fixture')
            os.utime(path, (old, old))
        self.store.prune(now=now)
        self.assertTrue(link.is_symlink())
        self.assertTrue(directory.is_dir())
        self.assertEqual(outside.read_text(), 'keep fixture')
        self.assertTrue(all((owner / name).exists() for name in names))

    def test_raw_owner_prune_refuses_a_symlinked_owner_folder(self):
        import datetime
        now = st.c.iso_now()
        old = (now - datetime.timedelta(days=31)).timestamp()
        outside = self.tmp / 'outside'
        outside.mkdir()
        raw = outside / 'op-000000000001.sh'
        raw.write_text('keep fixture')
        os.utime(raw, (old, old))
        (self.store.root / 'owner').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.store.prune(now=now)
        self.assertEqual(raw.read_text(), 'keep fixture')

    def test_raw_owner_prune_refuses_an_unreadable_operation_inventory(self):
        import datetime
        now = st.c.iso_now()
        old = (now - datetime.timedelta(days=31)).timestamp()
        op = self.store.create({'capability': 'owner.exec', 'state': 'requested'})
        self.store.path_of(op['id']).write_text('{broken')
        owner = self.store.root / 'owner'
        owner.mkdir(mode=0o700)
        raw = owner / (op['id'] + '.sh')
        raw.write_text('synthetic live input')
        os.utime(raw, (old, old))
        with self.assertRaises(st.StoreError):
            self.store.prune(now=now)
        self.assertTrue(raw.exists())


# ---------- the policy ----------

class PolicyTests(unittest.TestCase):
    """The owner's accepted policy: the owner's identity and ce-edge, nothing else."""

    KEY = 'ssh-ed25519 ' + __import__('base64').b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes(range(32))).decode()

    def test_edge_is_an_exact_shape_and_retired_ret_is_refused(self):
        ok = adm.validate_policy({'edge': {'address': '198.51.100.48', 'host_key': self.KEY, 'user': adm.c.OWNER}},
                                 {'project.example.com'})
        self.assertEqual(ok['edge']['address'], '198.51.100.48')
        for bad in ({'edge': {'address': 'ce-edge', 'host_key': self.KEY, 'user': adm.c.OWNER}},
                    {'edge': {'address': '198.51.100.48', 'host_key': 'ssh-rsa AAAA', 'user': adm.c.OWNER}},
                    {'edge': {'address': '198.51.100.48', 'host_key': 'ssh-ed25519 ' + 'A' * 68, 'user': adm.c.OWNER}},
                    {'edge': {'address': '198.51.100.48', 'host_key': self.KEY, 'user': adm.c.OWNER, 'port': 22}},
                    {'ret': {'checkout': 'project.example.com', 'commit': 'a' * 40}},
                    {'surprise': 1}):
            with self.subTest(bad), self.assertRaises(adm.Refusal):
                adm.validate_policy(bad, {'project.example.com'})
        self.assertIs(adm.context(ok, {'project.example.com'})['policy'], ok)

    def test_the_owner_is_the_kits_owner_by_login_and_numeric_id(self):
        self.assertEqual(adm.validate_policy(POLICY, set())['owner'], POLICY['owner'])
        for bad in ({'login': OTHER_USER, 'github_id': OWNER_ID}, {'login': adm.c.GITHUB_USER, 'github_id': '4242'},
                    {'login': adm.c.GITHUB_USER, 'github_id': 0}, {'login': adm.c.GITHUB_USER},
                    {'login': adm.c.GITHUB_USER, 'github_id': OWNER_ID, 'telegram': 1}):
            with self.subTest(bad), self.assertRaises(adm.Refusal):
                adm.validate_policy({'owner': bad}, set())

    def test_the_retired_permission_lists_are_refused_and_named_for_migration(self):
        for key in ('routine_repair', 'objective_projects', 'card_ttl_minutes', 'envelope_max_hours'):
            self.assertIn(key, adm.RETIRED_POLICY_KEYS)
            with self.subTest(key), self.assertRaises(adm.Refusal):
                adm.validate_policy({key: []}, set())

    def test_a_retired_key_is_refused_by_the_reader(self):
        # 4.1.0 deleted the compat:4.0 tolerance: the release migrates these away before it installs
        # (om_release.retired_preflight), so a reader that still meets one refuses it.
        with tempfile.TemporaryDirectory() as t:
            path = pathlib.Path(t) / 'admin.json'
            retired = {'routine_repair': ['dev.unit.start'], 'objective_projects': ['os'],
                       'card_ttl_minutes': 30, 'envelope_max_hours': 4, 'repos': [f'{adm.c.GITHUB_USER}/other'],
                       'extra_repos': [f'{adm.c.GITHUB_USER}/other'], 'ret': {'checkout': 'project.example.com', 'commit': 'a' * 40}}
            self.assertEqual(set(retired), set(adm.RETIRED_POLICY_KEYS))
            for key, value in retired.items():
                path.write_text(json.dumps(dict(POLICY, schema_version=1, **{key: value})))
                with self.subTest(key), patch.object(adm, 'POLICY', path), \
                        self.assertRaises((adm.Refusal, ValueError)):
                    adm.read_policy(set(REGISTERED))
            with self.assertRaises(adm.Refusal):
                adm.validate_policy(dict(POLICY, routine_repair=[]), set(REGISTERED))


# ---------- admission: owner instructions ----------

class RefusalJournalTests(AdminCase):
    def setUp(self):
        super().setUp()
        self.set_up()

    def refusal(self, req, who, peer):
        journal = io.StringIO()
        with contextlib.redirect_stderr(journal):
            try:
                reply = self.admin.internal(req, who, peer)
            except Exception as error:
                reply = adm.internal_refusal(error, req)
        self.assertFalse(reply['ok'])
        self.assertEqual(self.relay.calls, [])
        return reply, journal.getvalue()

    def test_caller_admission_logs_sender_failure(self):
        denied = PermissionError(errno.EACCES, FAKE_GH, '/proc/' + FAKE_GH)
        req = {'v': 1, 'op': 'operation.capabilities', 'sender': {'handle': FAKE_GH}}
        with patch('om_admin_callers._role_sender', side_effect=denied):
            reply, journal = self.refusal(req, {'kind': 'orca-question'}, Mock())
        self.assertEqual(reply['error'], 'caller_binding')
        self.assertIn('"field":"sender"', journal)
        self.assertIn('PermissionError', journal)
        self.assertIn('EACCES', journal)
        self.assertIn(os.strerror(errno.EACCES), journal)
        self.assertNotIn(FAKE_GH, journal)

    def test_standing_caller_logs_the_local_denial_when_the_owner_observation_fails(self):
        import om_admin_callers as callers
        import om_hermes_broker as broker
        import om_roles_thin as roles

        def local_observation(*args, **kwargs):
            try:
                raise PermissionError(errno.EACCES, FAKE_GH, '/proc/' + FAKE_GH)
            except PermissionError:
                raise roles.RoleProblem('held', 'rebind_process_unverified', FAKE_GH) from None

        def verify_sender(*args):
            callers._verified_standing_caller({'role': 'lead', 'state': 'running', 'boot_id': 'fixture'},
                                             checkpoint='sender')

        req = {'v': 1, 'op': 'operation.capabilities', 'sender': {}}
        with (patch.object(st, 'boot_id', return_value='fixture'),
              patch.object(roles, 'standing_role_process', side_effect=local_observation),
              patch.object(broker, 'standing_role_read',
                           side_effect=broker.Refusal('standing_role_unverified', FAKE_GH)),
              patch.object(callers, '_role_sender', side_effect=verify_sender)):
            reply, journal = self.refusal(req, {'kind': 'orca-question'}, Mock())
        self.assertEqual(reply['error'], 'caller_binding')
        self.assertIn('"field":"sender.standing_process_observation"', journal)
        self.assertIn('PermissionError', journal)
        self.assertIn('EACCES', journal)
        self.assertNotIn(FAKE_GH, journal)
        with (patch.object(st, 'boot_id', return_value='fixture'),
              patch.object(roles, 'standing_role_process', side_effect=local_observation),
              patch.object(broker, 'standing_role_read', return_value=None),
              patch.object(callers, '_role_sender', side_effect=verify_sender)):
            reply, journal = self.refusal(req, {'kind': 'orca-question'}, Mock())
        self.assertEqual(reply['error'], 'caller_binding')
        self.assertIn('No fenced standing provider was observed.', journal)
        self.assertIn('EACCES', journal)

    def test_typed_operation_logs_safe_validation_reason(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': {}, 'client_ref': 'fixture',
               'authority': {'duty': 'fixture'}}
        with (patch('om_admin_callers._role_sender'), patch('om_admin_callers.recipient_binding'),
              patch('om_admin_callers._native_check')):
            for capability, args, code, field, message in (
                (FAKE_GH, {}, 'unknown_capability', 'capability', 'Unknown capability'),
                ('admin.ops', {'wait_seconds': FAKE_GH}, 'range', 'args.wait_seconds', 'must be an integer'),
                ('admin.ops', {FAKE_GH: True}, 'unknown_key', 'args', 'Arguments contain unknown fields.'),
            ):
                with self.subTest(code=code):
                    reply, journal = self.refusal({**req, 'capability': capability, 'args': args},
                                                  {'kind': 'orca-question'}, Mock())
                    self.assertEqual(reply['error'], code)
                    self.assertIn(f'"field":"{field}"', journal)
                    self.assertIn('Invalid', journal)
                    self.assertIn(message, journal)
                    self.assertNotIn(FAKE_GH, journal)

    def test_typed_operation_logs_envelope_and_conditional_fields(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': {}, 'client_ref': 'fixture',
               'capability': 'edge.preview.remove', 'authority': {'card': 'Fixture'}, 'args': {}}
        who = {'kind': 'orca-question'}
        for field in ('args', 'client_ref'):
            _, journal = self.refusal({k: v for k, v in req.items() if k != field}, who, Mock())
            self.assertIn(f'"field":"{field}"', journal)
            self.assertIn('Required fields are missing: ' + field, journal)
        _, journal = self.refusal({**req, FAKE_GH: True}, who, Mock())
        self.assertIn('The request contains unknown fields.', journal)
        self.assertNotIn(FAKE_GH, journal)
        _, journal = self.refusal({**req, 'preview': True}, who, Mock())
        self.assertIn('The request contains unknown fields.', journal)
        _, journal = self.refusal(req, who, Mock())
        self.assertIn('Supply this caller native handle and pane', journal)
        with (patch('om_admin_callers._role_sender'), patch('om_admin_callers.recipient_binding'),
              patch('om_admin_callers._native_check')):
            reply, journal = self.refusal(req, who, Mock())
        self.assertEqual(reply['error'], 'missing')
        self.assertIn('"field":"args.id"', journal)
        self.assertIn('Missing input: id.', journal)

    def test_typed_list_length_diagnostic_uses_only_the_schema_limit(self):
        req = {'v': 1, 'op': 'operation.request', 'sender': {}, 'capability': 'dev.roles.switch',
               'args': {'targets': [{}] * 17}, 'client_ref': 'fixture', 'authority': {'card': 'Fixture'}}
        with (patch('om_admin_callers._role_sender'), patch('om_admin_callers.recipient_binding'),
              patch('om_admin_callers._native_check')):
            reply, journal = self.refusal(req, {'kind': 'orca-question'}, Mock())
        self.assertIn('17 entries', reply['message'])
        self.assertIn('"field":"args.targets"', journal)
        self.assertIn('permits at most', journal)
        self.assertNotIn('17 entries', journal)
        self.assertNotIn('batches', journal)


class AdmissionTests(AdminCase):
    def test_served_numbers_have_a_distinct_namespace_and_original_identity(self):
        self.set_up()
        served = SERVED_BASE + 1
        self.relay.served[served] = 900
        self.relay.messages[0]['delivery'] = {'reoffered': True}
        source = self.admin.verify_source({'kind': 'telegram', 'update_id': served}, self.hermes(), caps.get('work.handover'))
        self.assertEqual((source['update_id'], source['message_id'], source['reoffered']), (900, 50, True))
        self.assertEqual(self.relay.calls, [{'v': 1, 'op': 'ingress.get', 'served_id': served}])
        self.relay.messages.append(dict(self.relay.messages[0], update_id=901, message_id=51))
        self.relay.served[901] = 900                 # a legacy lower alias is never consulted
        self.relay.calls.clear()
        source = self.admin.verify_source({'kind': 'telegram', 'update_id': 901}, self.hermes(), caps.get('work.handover'))
        self.assertEqual(source['update_id'], 901)
        self.assertEqual(self.relay.calls, [{'v': 1, 'op': 'ingress.get', 'update_id': 901}])

    def test_namespace_collision_never_substitutes_a_newer_held_arrival_or_falls_back(self):
        self.set_up()
        self.relay.messages[0]['update_id'] = 5001
        served = SERVED_BASE + 1
        self.relay.served[served] = 5001
        self.relay.messages.append(dict(self.relay.messages[0], update_id=5002, message_id=51))
        for cited, expected in ((served, 5001), (5002, 5002)):
            self.relay.calls.clear()
            source = self.admin.verify_source({'kind': 'telegram', 'update_id': cited}, self.hermes(), caps.get('work.handover'))
            self.assertEqual(source['update_id'], expected)
            self.assertEqual(self.relay.calls, [{'v': 1, 'op': 'ingress.get',
                                               'served_id' if cited >= SERVED_BASE else 'update_id': cited}])
        self.relay.calls.clear()
        with self.assertRaises(adm.Refusal) as error:
            self.admin.verify_source({'kind': 'telegram', 'update_id': SERVED_BASE + 99}, self.hermes(), caps.get('work.handover'))
        self.assertIn('no valid original Telegram mapping', str(error.exception))
        self.assertEqual(self.relay.calls, [{'v': 1, 'op': 'ingress.get', 'served_id': SERVED_BASE + 99}])
        self.relay.calls.clear()
        self.relay.served[777] = 5001
        with self.assertRaises(adm.Refusal):
            self.admin.verify_source({'kind': 'telegram', 'update_id': 777}, self.hermes(), caps.get('work.handover'))
        self.assertEqual(self.relay.calls, [{'v': 1, 'op': 'ingress.get', 'update_id': 777}])

    def test_served_lookup_rejects_a_noncanonical_mapping_and_retains_older_served_aliases(self):
        self.set_up()
        served = SERVED_BASE + 1
        self.relay.served[served] = 900
        self.relay.served[served + 1] = 900
        self.relay.messages[0]['delivery'] = {'reoffered': True, 'served_id': served + 1}
        source = self.admin.verify_source({'kind': 'telegram', 'update_id': served}, self.hermes(), caps.get('work.handover'))
        self.assertEqual((source['update_id'], source['reoffered']), (900, True))
        for invalid in (True, -1, '900', served):
            with self.subTest(invalid), patch.object(self.admin, 'relay', return_value={
                    'ok': True, 'message': dict(self.relay.messages[0], update_id=invalid)}):
                with self.assertRaises(adm.Refusal):
                    self.admin.verify_source({'kind': 'telegram', 'update_id': served}, self.hermes(), caps.get('work.handover'))

    def test_missing_shared_namespace_fails_closed_before_any_source_lookup(self):
        import om_telegram_relay as telegram
        self.set_up()
        with patch.object(telegram, 'SERVED_BASE', None), self.assertRaises(adm.Refusal) as error:
            self.admin.verify_source({'kind': 'telegram'}, self.hermes(), caps.get('work.handover'))
        self.assertEqual(error.exception.code, 'source_unavailable')
        self.assertEqual(self.relay.calls, [])

    def test_implicit_source_uses_last_handed_and_does_not_search_newer_held_arrivals(self):
        self.set_up()
        self.relay.messages.append(dict(self.relay.messages[0], update_id=901, message_id=51))
        self.relay.last_handed = 900
        source = self.admin.verify_source({'kind': 'telegram'}, self.hermes(), caps.get('work.handover'))
        self.assertEqual(source['update_id'], 900)
        self.assertEqual(self.relay.calls, [{'v': 1, 'op': 'ingress.get'}])
        self.relay.last_handed = 899                 # last-handed pointer with no retained ingress
        with self.assertRaises(adm.Refusal):
            self.admin.verify_source({'kind': 'telegram'}, self.hermes(), caps.get('work.handover'))

    def test_mapped_sources_keep_forward_explain_age_and_replay_safety(self):
        self.set_up()
        self.relay.served[SERVED_BASE + 1] = 900
        original = dict(self.relay.messages[0])
        for fields, code in (({'forwarded': True}, 'source_forwarded'), ({'via_bot': True}, 'source_forwarded'),
                             ({'explanation_only': True}, 'source'), ({'date': 1790003600 - 86401}, 'source_stale')):
            with self.subTest(fields):
                self.relay.messages[0] = dict(original, **fields)
                with self.assertRaises(adm.Refusal) as error:
                    self.admin.verify_source({'kind': 'telegram', 'update_id': SERVED_BASE + 1}, self.hermes(), caps.get('work.handover'))
                self.assertEqual(error.exception.code, code)
        self.relay.messages[0] = dict(original, reoffered=True, delivery={'reoffered': 'true'})
        self.assertNotIn('reoffered', self.admin.verify_source({'kind': 'telegram', 'update_id': SERVED_BASE + 1},
                                                              self.hermes(), caps.get('work.handover')))
        for forged in ({'reoffered': True}, {'delivery': {'reoffered': True}}, {'served_id': 1000}):
            with self.subTest(forged), self.assertRaises(ValueError):
                self.admin.verify_source({'kind': 'telegram', **forged}, self.hermes(), caps.get('work.handover'))

    def test_mapped_replay_preserves_typed_identical_input_deduplication(self):
        self.set_up()
        first = self.comment(source={'kind': 'telegram', 'update_id': 900})
        self.relay.served[SERVED_BASE + 1] = 900
        self.relay.messages[0]['delivery'] = {'reoffered': True}
        replay = self.comment(source={'kind': 'telegram', 'update_id': SERVED_BASE + 1})
        self.assertTrue(replay['duplicate'])
        self.assertEqual(replay['op']['id'], first['op']['id'])
        changed = self.comment(body='Different synthetic input.', source={'kind': 'telegram', 'update_id': SERVED_BASE + 1})
        self.assertNotEqual(changed['op']['id'], first['op']['id'])

    def test_an_explain_tap_cannot_be_borrowed_as_a_named_owner_instruction(self):
        self.set_up()
        self.relay.messages[-1]['explanation_only'] = True
        self.relay.messages[-1]['kind'] = 'callback_query'
        with self.assertRaises(adm.Refusal) as error:
            self.comment(source={'kind': 'telegram', 'update_id': 900})
        self.assertEqual(error.exception.code, 'source')
        self.assertEqual(self.launches(), [])

    def test_nothing_runs_before_setup(self):
        with self.assertRaises(adm.Refusal) as e:
            self.comment()
        self.assertEqual(e.exception.code, 'not_set_up')
        self.store.update_state(lambda s: s.update(setup={'release': '4.0.0'}))     # setup without a bound owner
        with self.assertRaises(adm.Refusal) as e:
            self.comment()
        self.assertEqual(e.exception.code, 'not_set_up')
        self.assertEqual(self.relay.calls, [])
        self.assertEqual(self.store.list(), [])

    def test_an_owner_telegram_instruction_runs_at_once_with_no_card(self):
        self.set_up()
        reply = self.comment()
        self.assertEqual(reply['op']['state'], 'running')
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.relay.ops(), ['ingress.get'])         # no card, no question
        record = self.store.read(reply['op']['id'])
        self.assertEqual(record['source'], {'kind': 'telegram', 'update_id': 900, 'message_id': 50,
                                            'date': 1790000000, 'text_sha256': 'a' * 64, 'reply_to': None})
        self.assertNotIn('approval', record)
        self.assertEqual(reply['op']['source'], {'kind': 'telegram', 'update_id': 900})
        self.assertEqual([h['state'] for h in record['history']], ['requested', 'planned', 'starting', 'running'])

    def test_a_named_update_must_be_one_the_relay_received_from_the_owner(self):
        self.set_up()
        self.relay.messages.append({'update_id': 901, 'message_id': 51, 'date': 1790000100, 'kind': 'message',
                                    'reply_to': 50, 'text_sha256': 'b' * 64})
        reply = self.comment(source={'kind': 'telegram', 'update_id': 900})
        self.assertEqual(self.store.read(reply['op']['id'])['source']['message_id'], 50)
        with self.assertRaises(adm.Refusal) as e:
            self.comment(number=63, source={'kind': 'telegram', 'update_id': 12345})
        self.assertEqual(e.exception.code, 'source')
        for bad in ({'kind': 'telegram', 'update_id': '900'}, {'kind': 'telegram', 'update_id': -1},
                    {'kind': 'telegram', 'text': f'{OWNER_NAME} said so'}, {'kind': 'email'}, 'telegram'):
            with self.subTest(bad), self.assertRaises((adm.Refusal, ValueError)):
                self.comment(number=64, source=bad)

    def test_a_message_id_cited_as_an_update_id_is_refused_naming_the_update_to_cite(self):
        # CE #127: Hermes cited the chat's message id 895 as update_id; the refusal said only that the owner's
        # message was not received. It now names the update id to cite, and still never accepts a message id.
        self.set_up()
        with self.assertRaises(adm.Refusal) as e:
            self.comment(source={'kind': 'telegram', 'update_id': 50})
        self.assertEqual(e.exception.code, 'source')
        self.assertIn('not the message id the chat shows: 50 is the message id of the owner\'s message whose '
                      'update_id is 900; cite {"kind": "telegram", "update_id": 900}', str(e.exception))
        self.assertEqual(self.store.list(), [], 'nothing was recorded or ran')
        with self.assertRaises(adm.Refusal) as e:
            self.comment(source={'kind': 'telegram', 'update_id': 12345})
        self.assertIn('the source OS recorded for the first step of this task (admin.show) names both', str(e.exception))
        reply = self.comment(source={'kind': 'telegram', 'update_id': 900})
        self.assertEqual(self.store.read(reply['op']['id'])['source']['update_id'], 900)

    def test_a_relay_that_cannot_look_the_message_up_runs_nothing_and_names_the_restart(self):
        # A relay still on the previous release answers ok:false to ingress.get: that is "unconfirmed",
        # never "no such message" and never a pass.
        self.set_up()
        for answer in ({'ok': False, 'error': 'unknown request; expected v 1 and a known op'},
                       {'ok': False, 'error': 'the bot identity changed; the owner must accept it over SSH'},
                       {'message': self.relay.messages[0]}, None, ['ok']):
            with self.subTest(answer), patch.object(self.admin, 'relay', return_value=answer):
                with self.assertRaises(adm.Refusal) as e:
                    self.comment()
                self.assertEqual(e.exception.code, 'source_unavailable')
                self.assertIn('systemctl restart om-telegram-relay.service', str(e.exception))
        self.assertEqual(self.store.list(), [])

    def test_a_forwarded_message_or_a_bots_result_is_information_never_the_owners_instruction(self):
        self.set_up()
        base = dict(self.relay.messages[0])
        for n, flag in enumerate(('forwarded', 'via_bot')):
            uid = 920 + n
            self.relay.messages.append(dict(base, update_id=uid, message_id=60 + n, **{flag: True}))
            for source in ({'kind': 'telegram', 'update_id': uid}, {'kind': 'telegram'}):
                with self.subTest(flag, source=source), self.assertRaises(adm.Refusal) as e:
                    self.comment(number=90 + n, source=source)
                self.assertEqual(e.exception.code, 'source_forwarded')
            self.relay.messages.pop()
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.relay.notices(), [])
        own = self.comment(number=92, source={'kind': 'telegram', 'update_id': 900})     # forwarded False, via_bot False
        self.assertEqual(own['op']['state'], 'running')

    def test_a_change_needs_an_owner_instruction_and_a_read_needs_none(self):
        self.set_up()
        with self.assertRaises(adm.Refusal) as e:
            self.ask({'v': 3, 'capability': 'github.issue.comment',
                      'args': {'repo': OS_REPO, 'number': 1, 'body': 'x'}})
        self.assertEqual(e.exception.code, 'source')
        self.relay.messages.clear()                 # the owner wrote nothing in the last hour
        with self.assertRaises(adm.Refusal) as e:
            self.comment()
        self.assertEqual(e.exception.code, 'source')
        with patch.object(self.admin, 'relay', side_effect=OSError('relay down')):
            with self.assertRaises(adm.Refusal) as e:
                self.comment()
        self.assertEqual(e.exception.code, 'source_unavailable')
        self.assertEqual(self.store.list(), [])
        self.admin.request({'v': 3, 'capability': 'github.identity', 'args': {}}, self.integration())
        self.assertEqual([o['source'] for o in self.store.list()], [{'kind': 'read'}])

    def test_hermes_names_every_change_with_a_client_ref_and_a_read_needs_none(self):
        # Without a name a lost reply cannot be told from a second request: the change is refused
        # before anything is asked or recorded. A read and the owner's own terminal need none.
        self.set_up()
        req = {'v': 3, 'capability': 'work.handover', 'source': {'kind': 'telegram'},
               'args': {'summary': 'Please handle the requested work.'}}
        for kind in ('hermes-gateway', 'hermes-chat'):
            with self.subTest(kind), self.assertRaises(adm.Refusal) as e:
                self.admin.request(dict(req, source={'kind': 'chat'} if kind == 'hermes-chat' else req['source']),
                                   dict(self.hermes(kind), unit='om-hermes-chat-1.service'))
            self.assertEqual(e.exception.code, 'client_ref')
            self.assertIn('client_ref', str(e.exception))
        for bad in ('', 'bad ref!', '-leading', 'x' * 65, 7):
            with self.subTest(bad), self.assertRaises(adm.Refusal) as e:
                self.admin.request(dict(req, client_ref=bad), self.hermes())
            self.assertEqual(e.exception.code, 'client_ref')
        self.assertEqual((self.relay.calls, self.store.list()), ([], []))
        self.admin.request({'v': 3, 'capability': 'admin.capabilities', 'args': {}}, self.hermes())
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}
        from_terminal = {k: v for k, v in req.items() if k != 'source'}
        self.assertEqual(self.admin.request(from_terminal, owner)['op']['state'], 'starting')

    def test_github_content_is_an_instruction_only_when_github_attributes_it_to_the_owners_id(self):
        self.set_up()
        source = {'kind': 'github', 'repo': OS_REPO, 'object': 'issue_comment', 'id': 7,
                  'content_sha256': 'b' * 64, 'updated_at': '2026-10-05T10:00:00Z'}
        native = {'owner': True, 'receipt': False, 'author_login': adm.c.GITHUB_USER, 'author_id': OWNER_ID,
                  'updated_at': '2026-10-05T10:00:00Z', 'content_sha256': 'b' * 64}
        with patch.object(self.admin, 'attribution', return_value=native) as asked:
            reply = self.comment(source=source)
        self.assertEqual(asked.call_args.args[0], {'repo': OS_REPO, 'object': 'issue_comment', 'id': 7})
        recorded = self.store.read(reply['op']['id'])['source']
        self.assertEqual((recorded['kind'], recorded['account_id'], recorded['content_sha256']),
                         ('github', OWNER_ID, 'b' * 64))
        self.assertNotIn('body_sha256', recorded)
        cases = {'source_not_owner': dict(native, owner=False, author_login=f'{adm.c.GITHUB_USER}-bot', author_id=99),
                 'source_receipt': dict(native, receipt=True),
                 'source_changed': dict(native, content_sha256='c' * 64, updated_at='2026-10-05T11:00:00Z'),
                 # Review (security m1): an old owner comment is not acted on again by a later or scheduled turn.
                 'source_stale': dict(native, updated_at='2026-09-19T10:00:00Z')}
        # Review (delta N8): an old issue that only gained a comment is still old.
        cases['source_stale'] = dict(native, updated_at='2026-10-05T10:00:00Z', written_at='2026-09-19T10:00:00Z')
        for n, (code, answer) in enumerate(cases.items()):
            with self.subTest(code), patch.object(self.admin, 'attribution', return_value=answer):
                with self.assertRaises(adm.Refusal) as e:
                    self.comment(number=100 + n, source=source)
                self.assertEqual(e.exception.code, code)
        for bad in ({k: v for k, v in source.items() if k != 'content_sha256'},     # what was read must be named
                    dict(source, body_sha256='b' * 64)):
            with self.subTest(bad), patch.object(self.admin, 'attribution', return_value=native):
                with self.assertRaises((adm.Refusal, ValueError)):
                    self.comment(number=110, source=bad)
        self.assertEqual(len(self.store.list()), 1)

    def test_an_issue_is_cited_by_its_number_and_holds_while_only_its_comments_move_it(self):
        # A comment added to the issue moves its updated_at; the instruction (title and body) is the same.
        # Editing it is a different instruction: read it again.
        import om_admin_fam_github as gh
        self.set_up()
        issue = {'number': 62, 'id': 3_000_000_001, 'title': 'Tidy the footer', 'body': 'Please tidy the footer.',
                 'user': {'login': adm.c.GITHUB_USER, 'id': OWNER_ID}, 'updated_at': '2026-10-05T10:00:00Z'}
        read = gh.attribution_of(issue, OWNER_ID, adm.c.GITHUB_USER)
        source = {'kind': 'github', 'repo': OS_REPO, 'object': 'issue', 'number': 62,
                  'content_sha256': read['content_sha256'], 'updated_at': read['updated_at']}
        commented = gh.attribution_of(dict(issue, updated_at='2026-10-05T12:00:00Z', comments=1), OWNER_ID, adm.c.GITHUB_USER)
        commented['author_id'] = OWNER_ID
        with patch.object(self.admin, 'attribution', return_value=commented) as asked:
            reply = self.comment(source=source)
        self.assertEqual(asked.call_args.args[0], {'repo': OS_REPO, 'object': 'issue', 'number': 62})
        recorded = self.store.read(reply['op']['id'])['source']
        self.assertEqual((recorded['object'], recorded['number'], recorded['id']), ('issue', 62, None))
        self.assertEqual(recorded['updated_at'], '2026-10-05T12:00:00Z')
        for edit in ({'body': 'Please delete the footer.'}, {'title': 'Delete the footer'}):
            changed = gh.attribution_of(dict(issue, updated_at='2026-10-05T13:00:00Z', **edit), OWNER_ID, adm.c.GITHUB_USER)
            with self.subTest(edit), patch.object(self.admin, 'attribution', return_value=changed):
                with self.assertRaises(adm.Refusal) as e:
                    self.comment(number=63, source=source)
                self.assertEqual(e.exception.code, 'source_changed')
        self.assertEqual(len(self.store.list()), 1)

    def test_attribution_is_githubs_own_answer_read_by_an_observation_step(self):
        self.set_up()
        args = {'repo': OS_REPO, 'object': 'issue_comment', 'id': 7}
        with patch.object(self.admin, 'result', return_value={'ok': True, 'native': {'owner': True, 'author_id': OWNER_ID}}):
            self.assertEqual(self.admin.attribution(args), {'owner': True, 'author_id': OWNER_ID})
        launch = self.launches()[-1]
        self.assertIn('--wait', launch)
        op = self.store.list()[-1]
        self.assertEqual((op['capability'], op['initiator']['kind']), ('github.attribution', 'admission'))
        with patch.object(self.admin, 'result', return_value={'ok': False, 'verdict': 'HTTP 502'}):
            with self.assertRaises(adm.Refusal) as e:
                self.admin.attribution(args)
        self.assertEqual(e.exception.code, 'source_unavailable')

    def test_a_chat_is_a_source_only_in_a_chat_the_owner_opened(self):
        self.set_up()
        chat = dict(self.hermes('hermes-chat'), unit='om-hermes-chat-1.service')
        reply = self.ask({'v': 3, 'capability': 'work.handover', 'source': {'kind': 'chat'},
                          'args': {'summary': 'Please handle the requested work.'}}, chat)
        self.assertEqual(self.store.read(reply['op']['id'])['source'], {'kind': 'chat', 'unit': 'om-hermes-chat-1.service'})
        with self.assertRaises(adm.Refusal) as e:
            self.comment(source={'kind': 'chat'})
        self.assertEqual(e.exception.code, 'source')

    def test_the_monitor_and_its_investigations_observe_and_repair_only(self):
        self.set_up()
        monitor = {'kind': 'monitor', 'peer': 'monitor', 'unit': adm.MONITOR_UNIT}
        reply = self.admin.request({'v': 3, 'capability': 'dev.unit.start',
                                    'args': {'unit': caps.START_UNITS[0]}}, monitor)
        self.assertEqual(self.store.read(reply['op']['id'])['source'], {'kind': 'monitor', 'by': 'monitor'})
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request({'v': 3, 'capability': 'github.issue.comment',
                                'args': {'repo': POD_REPO, 'number': 3, 'body': 'x'}}, monitor)
        self.assertEqual(e.exception.code, 'peer')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request({'v': 3, 'capability': 'github.issue.comment', 'source': {'kind': 'telegram'},
                                'args': {'repo': POD_REPO, 'number': 3, 'body': 'x'}}, self.hermes('hermes-investigation'))
        self.assertEqual(e.exception.code, 'concierge_only')

    def test_unknown_inputs_capabilities_and_versions_are_refused_before_anything_is_recorded(self):
        self.set_up()
        for req in ({'v': 2, 'capability': 'github.identity', 'args': {}},
                    {'v': 3, 'capability': 'github.repo.delete', 'args': {}},
                    {'v': 3, 'capability': 'github.issue.comment', 'args': {'repo': OS_REPO, 'number': 1,
                                                                            'body': 'x', 'route': '/hooks'}},
                    {'v': 3, 'capability': 'github.issue.comment', 'args': {}, 'approved': True},
                    {'v': 3, 'capability': 'github.identity', 'args': {}, 'objective': 'obj-1'}):
            with self.subTest(req):
                with self.assertRaises((adm.Refusal, ValueError)):
                    self.admin.request(req, self.integration())
        self.assertEqual(self.store.list(), [])

    def test_a_disruptive_row_tells_the_owner_once_before_it_starts(self):
        self.set_up()
        op = self.store.create({'capability': 'dev.reboot', 'class': 'D', 'args': {'consequence': 'Orca sessions end.'},
                                'plan': {'notice': '2 live terminals.'}, 'state': 'requested', 'steps': []})
        op = self.admin._notice(op, caps.get('dev.reboot'))
        sent = self.relay.notices()[-1]
        self.assertEqual(sent['dedupe_key'], 'op:' + op['id'])
        for part in (caps.get('dev.reboot').notice, 'Orca sessions end.', '2 live terminals.'):
            self.assertIn(part, op['notice']['text'])
        self.assertTrue(op['notice']['sent'])
        quiet = self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'args': {}, 'plan': {},
                                   'state': 'requested', 'steps': []})
        self.assertNotIn('notice', self.admin._notice(quiet, caps.get('github.issue.comment')))
        self.assertEqual(len(self.relay.notices()), 1)

    def test_a_planners_notice_is_sent_first_escaped_and_never_part_of_the_plan_binding(self):
        import om_admin_families as families
        self.set_up()
        order, relay = [], self.admin.relay

        def watching(req):
            if req['op'] == 'notice.send':
                order.append(('notice', len(self.launches())))
            return relay(req)
        counts = iter(range(10))
        planner = lambda args, ctx: {'head': 'x', 'notice': '<b>' + str(next(counts)) + ' live terminals</b> & more'}
        with patch.object(self.admin, 'relay', watching), patch.object(families, 'planner', return_value=planner):
            reply = self.comment()
        self.assertEqual(order, [('notice', 0)])             # told before anything launched
        self.assertEqual(reply['op']['state'], 'running')     # a different count at start is not a changed plan
        text = self.relay.notices()[-1]['text_html']
        self.assertIn('&lt;b&gt;0 live terminals&lt;/b&gt; &amp; more', text)
        self.assertEqual(adm.plan_digest({'a': 1, 'notice': 'x'}), adm.plan_digest({'a': 1, 'notice': 'y'}))
        self.assertNotEqual(adm.plan_digest({'a': 1}), adm.plan_digest({'a': 2}))

    def test_a_notice_telegram_did_not_take_never_holds_the_work(self):
        self.set_up()
        op = self.store.create({'capability': 'dev.reboot', 'class': 'D', 'args': {}, 'plan': {}, 'state': 'requested',
                                'steps': []})
        with patch.object(self.admin, 'relay', side_effect=OSError('relay down')):
            op = self.admin._notice(op, caps.get('dev.reboot'))
        self.assertFalse(op['notice']['sent'])

    def test_an_inbox_record_failure_never_holds_the_work_or_skips_the_notice(self):
        import om_admin_families as families
        self.set_up()
        order, relay = [], self.admin.relay
        def watching(req):
            if req['op'] == 'notice.send':
                order.append(('notice', len(self.launches())))
            return relay(req)
        with patch('om_owner_requests.record_notice', side_effect=OSError('private inbox unavailable')), \
                patch.object(families, 'planner', return_value=lambda args, ctx: {'notice': 'Work starts now.'}), \
                patch.object(self.admin, 'relay', watching), self.assertLogs(level='WARNING') as logs:
            reply = self.comment()
        self.assertEqual(reply['op']['state'], 'running')
        self.assertEqual(order, [('notice', 0)])
        self.assertTrue(self.store.read(reply['op']['id'])['notice']['sent'])
        self.assertIn('Owner-request notice record failed', logs.output[0])

    def test_a_destructive_command_needs_its_consequence_stated(self):
        self.set_up()
        with self.assertRaises(adm.Refusal) as e:
            self.ask({'v': 3, 'capability': 'owner.exec', 'source': {'kind': 'telegram'},
                      'args': {'script': f'rm -rf {adm.c.HOME}/old-builds', 'as': 'owner'}})
        self.assertEqual(e.exception.code, 'consequence')
        self.assertEqual(self.store.list(), [])

    def test_a_lost_reply_returns_the_same_operation_instead_of_a_second_one(self):
        self.set_up()
        first = self.comment()
        second = self.comment()                       # the same action, named the same: a retry
        self.assertEqual(first['op']['id'], second['op']['id'])
        self.assertTrue(second['duplicate'])
        # #118: the reply says so in words, so a caller never reads CE's code to learn whether a retry acts twice.
        self.assertIn('OS already has this request as ' + second['op']['id'], second['note'])
        self.assertIn('did nothing twice', second['note'])
        self.assertEqual(len(self.launches()), 1)
        root = self.tmp / 'private'
        (root / (first['op']['id'][3:] + '-1')).mkdir(parents=True)
        (root / (first['op']['id'][3:] + '-1/result.json')).write_text(json.dumps(
            {'ok': True, 'verdict': 'commented', 'native': {'id': 9}}))
        self.admin.settle(first['op']['id'], 1, service_result='success', state_root=root)
        done = self.comment()                         # the reply was lost after it ran: it learns what happened
        self.assertEqual((done['op']['id'], done['op']['state'], done['duplicate']), (first['op']['id'], 'succeeded', True))
        self.assertEqual(done['result'], {'ok': True, 'verdict': 'commented', 'native': {'id': 9}})
        self.assertEqual(len(self.launches()), 1)

    def test_a_retry_after_the_owner_wrote_again_is_still_the_same_action(self):
        # After a lost reply the owner may have written again; "the latest message" then is another one.
        # The same name, row and inputs are the same action: never a second comment, never a conflict.
        # Other inputs under the same name are still a conflict.
        self.set_up()
        req = {'v': 3, 'capability': 'github.issue.comment', 'source': {'kind': 'telegram'}, 'client_ref': 'status-62',
               'args': {'repo': OS_REPO, 'number': 62, 'body': 'Status: done.'}}
        first = self.ask(req)
        self.assertEqual(first['op']['source'], {'kind': 'telegram', 'update_id': 900})
        self.relay.messages.append(dict(self.relay.messages[0], update_id=905, message_id=55, date=1790000500))
        for retry in (self.ask(req), self.ask(dict(req, source={'kind': 'telegram', 'update_id': 900}))):
            self.assertEqual((retry['op']['id'], retry['duplicate']), (first['op']['id'], True))
        with self.assertRaises(adm.Refusal) as e:
            self.ask(dict(req, args=dict(req['args'], body='Other text.')))
        self.assertEqual(e.exception.code, 'client_ref_conflict')
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_a_client_ref_returns_its_action_while_open_unknown_or_done_and_reruns_one_with_no_effect(self):
        self.set_up()
        first = self.comment()['op']['id']
        self.relay.messages.append(dict(self.relay.messages[0], update_id=905, message_id=55, date=1790000500,
                                        text_sha256='c' * 64))
        again = self.comment(source={'kind': 'telegram', 'update_id': 905})   # the owner asked a second time
        self.assertNotEqual(again['op']['id'], first)
        self.assertFalse(again.get('duplicate'))
        for state, returned in (('running', True), ('cancel-requested', True), ('unknown', True), ('succeeded', True),
                                ('completed-after-cancel', True), ('failed', False), ('rejected', False),
                                ('interrupted', False), ('safely-stopped', False), ('expired', False)):
            with self.subTest(state):
                op = self.comment(number=70, body=state, client_ref='post-' + state)['op']['id']
                self.finish(op, state)
                reply = self.comment(number=70, body=state, client_ref='post-' + state)
                self.assertEqual(reply['op']['id'] == op, returned)
                self.assertEqual(bool(reply.get('duplicate')), returned)

    def test_under_a_new_name_open_work_is_never_doubled_and_a_once_only_effect_never_repeated(self):
        # Open or unknown work is inspected, never doubled, whatever name the request carries. A comment
        # (not repeatable) that took effect under an owner instruction is never posted again for it, even
        # when a regenerated turn picks a new name; one that ended with no effect may run again.
        self.set_up()
        for state, returned in (('running', True), ('cancel-requested', True), ('unknown', True), ('succeeded', True),
                                ('completed-after-cancel', True), ('failed', False), ('interrupted', False)):
            with self.subTest(state):
                op = self.comment(number=71, body=state, client_ref='first-' + state)['op']['id']
                self.finish(op, state)
                reply = self.comment(number=71, body=state, client_ref='again-' + state)
                self.assertEqual(reply['op']['id'] == op, returned)
                self.assertEqual(bool(reply.get('duplicate')), returned)
        # The owner's next message is a new instruction: the same comment then is a new action.
        self.relay.messages.append(dict(self.relay.messages[0], update_id=910, message_id=60, date=1790000900))
        op = self.comment(number=72, body='x', client_ref='a', source={'kind': 'telegram', 'update_id': 900})['op']['id']
        self.finish(op, 'succeeded')
        self.assertNotEqual(self.comment(number=72, body='x', client_ref='b',
                                         source={'kind': 'telegram', 'update_id': 910})['op']['id'], op)

    def run_tests(self, ref):
        return self.ask({'v': 3, 'capability': 'dev.unit.start', 'client_ref': ref, 'source': {'kind': 'telegram'},
                         'args': {'unit': caps.START_UNITS[0]}})

    def test_tests_run_again_under_one_telegram_message_when_hermes_names_a_new_action(self):
        # "Run it" then "run it again" under the same owner message: two actions, two runs.
        # The first name after a lost reply is still the first run, with what it returned.
        self.set_up()
        first = self.run_tests('make-test-1')
        self.admin.complete(first['op']['id'], True, 'done', {'exit': 1, 'output': '2 failed'})
        second = self.run_tests('make-test-2')
        self.assertNotEqual(second['op']['id'], first['op']['id'])
        self.assertFalse(second.get('duplicate'))
        self.admin.complete(second['op']['id'], True, 'done', {'exit': 0, 'output': 'ok'})
        lost = self.run_tests('make-test-1')
        self.assertEqual((lost['op']['id'], lost['duplicate'], lost['result']),
                         (first['op']['id'], True, {'exit': 1, 'output': '2 failed'}))
        self.assertEqual(self.run_tests('make-test-2')['result'], {'exit': 0, 'output': 'ok'})
        ops = self.store.list()
        self.assertEqual(len(ops), 2)
        self.assertEqual({o['source']['update_id'] for o in ops}, {900})        # one message, two runs

    def test_an_unknown_run_is_never_doubled_whatever_its_name(self):
        self.set_up()
        op = self.run_tests('make-test-1')['op']['id']
        while_open = self.run_tests('make-test-2')
        self.assertEqual((while_open['op']['id'], while_open['duplicate']), (op, True))
        self.finish(op, 'unknown')
        for ref in ('make-test-1', 'make-test-2', 'make-test-3'):
            with self.subTest(ref):
                reply = self.run_tests(ref)
                self.assertEqual((reply['op']['id'], reply['duplicate'], reply['op']['state']), (op, True, 'unknown'))
                self.assertNotIn('result', reply)          # nothing was reported: a retry learns it is unknown
        self.assertEqual(len(self.store.list()), 1)

    def finish(self, op_id, state):
        path = self.store.path_of(op_id)
        data = json.loads(path.read_text())
        data['state'] = state
        path.write_text(json.dumps(data))

    def test_work_without_an_instruction_identity_repeats_on_purpose_and_open_work_never(self):
        # A repair the monitor ran yesterday runs again for today's incident; the owner's terminal
        # repeats what it asks; an open or unknown operation is never doubled, whoever asks.
        self.set_up()
        monitor = {'kind': 'monitor', 'peer': 'monitor', 'unit': adm.MONITOR_UNIT}
        repair = {'v': 3, 'capability': 'dev.unit.start', 'args': {'unit': caps.START_UNITS[0]}}
        first = self.admin.request(repair, monitor)['op']['id']
        self.assertTrue(self.admin.request(repair, monitor)['duplicate'])      # still running
        self.finish(first, 'unknown')
        self.assertTrue(self.admin.request(repair, monitor)['duplicate'])      # inspected, never repeated
        self.finish(first, 'succeeded')
        again = self.admin.request(repair, monitor)
        self.assertNotEqual(again['op']['id'], first)
        self.assertFalse(again.get('duplicate'))
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}
        made = self.comment(number=80)['op']['id']
        self.finish(made, 'succeeded')
        req = {'v': 3, 'capability': 'github.issue.comment',
               'args': {'repo': OS_REPO, 'number': 81, 'body': 'x'}}
        one = self.admin.request(req, owner)['op']['id']
        self.finish(one, 'succeeded')
        self.assertNotEqual(self.admin.request(req, owner)['op']['id'], one)

    def test_a_client_ref_returns_what_ran_and_retries_what_had_no_effect(self):
        self.set_up()
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}
        req = {'v': 3, 'capability': 'github.issue.comment', 'client_ref': 'post-status',
               'args': {'repo': OS_REPO, 'number': 82, 'body': 'x'}}
        first = self.admin.request(req, owner)['op']['id']
        self.finish(first, 'failed')
        retry = self.admin.request(req, owner)['op']['id']
        self.assertNotEqual(retry, first)
        self.finish(retry, 'succeeded')
        self.assertEqual(self.admin.request(req, owner)['op']['id'], retry)

    def test_a_client_ref_names_one_request(self):
        self.set_up()
        self.comment(client_ref='retry-1')
        with self.assertRaises(adm.Refusal) as e:
            self.comment(body='Other text.', client_ref='retry-1')
        self.assertEqual(e.exception.code, 'client_ref_conflict')
        with self.assertRaises(adm.Refusal) as e:
            self.comment(client_ref='bad ref!')
        self.assertEqual(e.exception.code, 'client_ref')

    def test_a_detached_family_front_runs_in_its_own_root_unit_without_waiting_for_hermes(self):
        import om_admin_families as families
        self.set_up()
        ran = []
        cap = caps.get('work.handover')
        args = dict(cap.positive[0])
        plan = self.admin.plan(cap, args)
        op = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': args, 'state': 'requested',
                                'initiator': self.hermes(), 'steps': [], 'plan': plan, 'plan_digest': adm.plan_digest(plan),
                                'epoch': self.store.state()['epoch']})
        op = self.store.update(op['id'], lambda o: o.update(state='planned'))
        with patch.object(families, 'front', return_value=lambda o, a, who: ran.append((o['id'], a, who['peer']))):
            reply = self.admin._start(op, cap, detached=True)
            self.assertEqual(reply['run'], 'front-detached')
            launch = self.runner.argvs[-1]
            self.assertIn('--unit=om-govf-' + op['id'][3:], launch)
            self.assertIn('--property=NoNewPrivileges=yes', launch)
            self.assertEqual(launch[-3:], [str(adm.SETTLE_BIN), '--front', op['id']])
            self.admin.run_front(op['id'])          # what om-admin-settle --front runs in that unit
        self.assertEqual(ran, [(op['id'], args, 'front')])
        with patch.object(families, 'front', return_value=None):      # no front: the broker runs it, as before
            self.assertEqual(self.admin._start(self.store.read(op['id']), cap, detached=True)['run'], 'already')
        self.assertEqual(om_context.classify('0::/om-gov.slice/om-govf-' + op['id'][3:] + '.service', 1, 0),
                         'CE GOVERNED FRONT — ROOT, ONE REQUESTED CHANGE')

    def test_a_cancel_reaches_a_starting_operation_and_no_further_step_starts(self):
        # A push spends its probe in 'starting'; a cancel must still land.
        self.set_up()
        op = self.store.create({'capability': 'github.identity', 'class': 'O', 'args': {}, 'state': 'requested',
                                'initiator': {'kind': 'hermes'}, 'steps': [], 'epoch': self.store.state()['epoch']})
        for s in ('planned', 'starting'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        self.admin.cancel(op['id'], {'kind': 'hermes', 'peer': 'hermes'})
        self.assertEqual(self.store.read(op['id'])['state'], 'cancel-requested')
        with self.assertRaises(st.StoreError):
            self.admin.launch_step(self.store.read(op['id']), caps.get('github.identity'))

    def test_cancelling_an_owner_level_run_stops_its_unit(self):
        self.set_up()
        op = self.owner_run()
        self.admin.cancel(op, self.hermes())
        self.assertIn(['systemctl', 'stop', '--no-block', 'om-admin-0123456789ab.service'], self.runner.argvs)
        self.assertNotIn('left_running', self.store.read(op)['cancel'])
        planned = self.store.create({'capability': 'github.identity', 'class': 'O', 'args': {}, 'state': 'requested',
                                     'steps': []})
        self.store.update(planned['id'], lambda o: o.update(state='planned'))
        self.assertEqual(self.admin.cancel(planned['id'], self.hermes())['state'], 'interrupted')

    def test_a_cancel_never_stops_an_owner_run_while_pacman_holds_its_lock(self):
        # A package transaction killed mid-way can leave the machine unbootable: it finishes, and the
        # record says why the run was left running.
        self.set_up()
        op = self.owner_run()
        self.pacman_lock.write_text('')
        cancelled = self.admin.cancel(op, self.hermes())
        self.assertEqual(cancelled['state'], 'cancel-requested')
        self.assertEqual([a for a in self.runner.argvs if a[:2] == ['systemctl', 'stop']], [])
        record = self.store.read(op)
        self.assertIn('pacman', record['cancel']['left_running'])
        self.assertEqual(record['cancel']['by'], 'hermes-gateway')      # the cancel itself is kept

    def test_a_step_never_starts_for_work_requested_before_a_stop(self):
        self.set_up()
        op = self.store.create({'capability': 'github.identity', 'class': 'O', 'args': {}, 'state': 'requested',
                                'steps': [], 'epoch': self.store.state()['epoch']})
        self.store.update(op['id'], lambda o: o.update(state='planned'))
        self.store.set_mode('stopped', by='test')
        self.store.set_mode('normal', by='test')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.launch_step(self.store.read(op['id']), caps.get('github.identity'))
        self.assertEqual(e.exception.code, 'epoch')

    def test_a_probe_that_left_no_result_fails_the_operation_never_unknown(self):
        self.set_up()
        op = self.store.create({'capability': 'git.push', 'class': 'M', 'args': {}, 'state': 'requested',
                                'steps': [{'n': 1, 'unit': adm.GOVX + 'x', 'kind': 'base', 'state': 'running'}]})
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        self.admin.settle(op['id'], 1, service_result='timeout', state_root=self.tmp / 'none')
        self.assertEqual(self.store.read(op['id'])['state'], 'failed')

    def test_a_front_that_died_is_read_back_never_left_holding_its_locks(self):
        import om_admin_families as families
        self.set_up()
        op = self.store.create({'capability': 'pod.objective.start', 'state': 'requested', 'steps': []})
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        self.assertEqual(self.admin.ended(op['id'], 'success')['state'], 'running')     # it settles itself
        with patch.object(families, 'readback', return_value=lambda o: None):
            self.assertEqual(self.admin.ended(op['id'], 'timeout')['state'], 'unknown')
        # Re-seated (#403): pod.objective.start is retired; any family front gets the same unit.
        self.assertIn('--ended', ' '.join(adm.front_argv(op['id'], caps.get('work.handover'))))


class HermesConfirmationTests(AdminCase):
    """Synthetic SQLite fixtures only; no owner home, gateway, bot or provider is contacted."""

    def setUp(self):
        super().setUp()
        import om_hermes_paths as hp
        import pwd
        self.home = self.tmp / 'hermes'
        self.home.mkdir(mode=0o700)
        self.db_path = self.home / 'state.db'
        location = patch.object(hp, 'HERMES_HOME', self.home)
        location.start()
        self.addCleanup(location.stop)
        owner = patch.object(pwd, 'getpwnam', return_value=type('Account', (), {'pw_uid': os.geteuid()})())
        owner.start()
        self.addCleanup(owner.stop)
        # Portable synthetic tests simulate the admission unit's read-only mount flags only.
        # Metadata, no-follow opens and all unsafe-file/race checks still use the real fixture.
        mount = patch.object(adm.os, 'fstatvfs', return_value=Mock(f_flag=os.ST_RDONLY))
        self.mount_flags = mount.start()
        self.addCleanup(mount.stop)

    def database(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.executescript('''CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, chat_id TEXT, user_id TEXT,
                                                    parent_session_id TEXT);
                CREATE TABLE messages(session_id TEXT, role TEXT, platform_message_id TEXT,
                                      message_uid TEXT, timestamp REAL);''')
            db.execute('INSERT INTO sessions VALUES(?,?,?,?,NULL)', ('parent', 'telegram', OWNER_TG, OWNER_TG))
            db.commit()

    def held_writer(self, mode):
        # Separate processes are essential: SQLite shares a WAL-index mapping across connections in one process.
        code = '''import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
if sys.argv[2] == 'wal':
    db.execute('PRAGMA journal_mode=WAL')
    db.execute("INSERT INTO messages VALUES('parent','user','50','in-wal',1790000000)")
    db.commit()
else:
    db.execute('BEGIN EXCLUSIVE')
print('ready', flush=True)
sequence = 0
while sys.stdin.readline().strip() == 'append' and sys.argv[2] == 'wal':
    sequence += 1
    db.execute("INSERT INTO messages VALUES('parent','user','50',?,1790000000)", ('synthetic-append-' + str(sequence),))
    db.commit()
    print('appended', flush=True)
db.close()
'''
        proc = subprocess.Popen([sys.executable, '-I', '-c', code, str(self.db_path), mode],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def close():
            if proc.poll() is None:
                proc.stdin.write('\n')
                proc.stdin.flush()
            proc.communicate(timeout=5)
        self.addCleanup(close)
        self.assertEqual(proc.stdout.readline().strip(), 'ready')
        return proc

    def fingerprint(self):
        files = {p.name: (p.lstat().st_mode, p.lstat().st_uid, p.lstat().st_gid, p.lstat().st_mtime_ns, p.lstat().st_ctime_ns,
                         p.lstat().st_size, p.read_bytes() if p.is_file() and not p.is_symlink()
                         and p.lstat().st_mode & 0o444 else None)
                for p in self.home.iterdir()}
        return {'.': (self.home.stat().st_mtime_ns, self.home.stat().st_ctime_ns), **files}

    def confirm(self, *messages):
        before = self.fingerprint()
        result = self.admin.internal({'v': 1, 'op': 'hermes.confirm', 'identity': 'ok',
            'messages': list(messages) or [{'message_id': 50, 'date': 1790000000}]}, {'kind': 'relay'})
        self.assertEqual(self.fingerprint(), before, 'confirmation creates/changes no store files, including shm')
        self.assertEqual(set(result), {'ok', 'store'})
        self.assertTrue(result['ok'])
        if result['store']['state'] == 'unknown':
            self.assertTrue(result['store']['reason'])
            self.assertFalse(result['store'].get('counts'))
        return result['store']

    def test_counts_owner_user_rows_across_compression_new_sessions_and_media_dates(self):
        self.database()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.executemany('INSERT INTO sessions VALUES(?,?,?,?,?)', [
                ('compressed', 'telegram', OWNER_TG, OWNER_TG, 'parent'),
                ('new', 'telegram', OWNER_TG, OWNER_TG, None),
                ('wrong-chat', 'telegram', '222222222', OWNER_TG, None),
                ('wrong-user', 'telegram', OWNER_TG, '222222222', None),
                ('wrong-platform', 'cli', OWNER_TG, OWNER_TG, None)])
            db.executemany('INSERT INTO messages VALUES(?,?,?,?,?)', [
                ('parent', 'user', '50', 'original', 1790000000),
                ('compressed', 'user', '50', 'original', 1790000000),
                ('new', 'user', '50', 'edit', 1790000000),
                ('parent', 'assistant', '50', 'assistant', 1790000000),
                ('parent', 'user', '50', 'previous-bot', 1790000000 - 601),
                ('wrong-chat', 'user', '50', 'other-chat', 1790000000),
                ('wrong-user', 'user', '50', 'other-user', 1790000000),
                ('wrong-platform', 'user', '50', 'other-platform', 1790000000),
                ('new', 'user', '51', 'captionless-media', 1790000500),
                ('parent', 'user', '52', 'inclusive-date', 1790000000 - 600)])
            db.commit()
        self.assertEqual(self.confirm(*[{'message_id': n, 'date': 1790000000} for n in (50, 51, 52, 53)]),
                         {'state': 'ok', 'counts': {'50': 2, '51': 1, '52': 1, '53': 0}})

    def test_compression_copy_does_not_confirm_an_edit_but_its_own_turn_does(self):
        self.database()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute("INSERT INTO messages VALUES('parent','user','50','original',1790000000)")
            db.commit()
            self.assertEqual(self.confirm()['counts']['50'], 1)
            db.execute('INSERT INTO sessions VALUES(?,?,?,?,?)', ('child', 'telegram', OWNER_TG, OWNER_TG, 'parent'))
            db.execute("INSERT INTO messages VALUES('child','user','50','original',1790000000)")
            db.commit()
            self.assertEqual(self.confirm()['counts']['50'], 1)
            db.execute("INSERT INTO messages VALUES('child','user','50','edited',1790000010)")
            db.commit()
        self.assertEqual(self.confirm()['counts']['50'], 2)

    def test_confirmation_accepts_fifty_distinct_ids_without_exposing_store_rows(self):
        self.database()
        store = self.confirm(*[{'message_id': n, 'date': 1790000000} for n in range(1, 51)])
        self.assertEqual(store, {'state': 'ok', 'counts': {str(n): 0 for n in range(1, 51)}})
        self.assertEqual(self.confirm(*[{'message_id': 50, 'date': 1790000000}] * 2),
                         {'state': 'ok', 'counts': {'50': 0}})

    def test_live_wal_commit_is_visible_without_modifying_shared_memory(self):
        self.database()
        self.held_writer('wal')
        self.assertTrue((self.home / 'state.db-wal').exists())
        with patch.object(adm.sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            self.assertEqual(self.confirm(), {'state': 'ok', 'counts': {'50': 1}})
        uri = connect.call_args.args[0]
        self.assertIn('mode=ro', uri)
        self.assertIn('readonly_shm=1', uri)
        self.assertNotIn('immutable', uri)
        self.assertEqual(connect.call_args.kwargs['timeout'], 2)

    def test_writable_store_directory_is_refused_before_sqlite_or_header_read(self):
        self.database()
        self.mount_flags.return_value = Mock(f_flag=0)
        with patch.object(adm.sqlite3, 'connect') as connect, patch.object(adm.os, 'pread') as pread:
            self.assertEqual(self.confirm(), {'state': 'unknown', 'reason': 'managed store is not read-only'})
        connect.assert_not_called()
        pread.assert_not_called()

    def test_readonly_directory_with_any_writable_store_file_is_refused_before_sqlite(self):
        self.database()
        self.held_writer('wal')
        (self.home / 'state.db-journal').write_bytes(b'')
        for name in ('state.db', 'state.db-wal', 'state.db-shm', 'state.db-journal'):
            inode = (self.home / name).stat().st_ino
            self.mount_flags.side_effect = lambda fd: Mock(f_flag=0 if os.fstat(fd).st_ino == inode else os.ST_RDONLY)
            with self.subTest(name), patch.object(adm.sqlite3, 'connect') as connect, \
                    patch.object(adm.os, 'pread') as pread:
                self.assertEqual(self.confirm(), {'state': 'unknown', 'reason': 'managed store file is not read-only'})
                connect.assert_not_called()
                pread.assert_not_called()

    def test_unreadable_mount_flags_fail_closed_before_sqlite(self):
        self.database()
        self.mount_flags.side_effect = OSError('synthetic mount information unavailable')
        with patch.object(adm.sqlite3, 'connect') as connect:
            self.assertEqual(self.confirm()['state'], 'unknown')
        connect.assert_not_called()

    def test_mount_becoming_writable_during_read_returns_unknown(self):
        self.database()
        self.held_writer('wal')
        connect = sqlite3.connect
        for path in (self.home, self.db_path, self.home / 'state.db-wal', self.home / 'state.db-shm'):
            inode = path.stat().st_ino
            self.mount_flags.side_effect = None
            def changed(*args, **kwargs):
                reader = connect(*args, **kwargs)
                self.mount_flags.side_effect = lambda fd: Mock(f_flag=0 if os.fstat(fd).st_ino == inode else os.ST_RDONLY)
                return reader
            with self.subTest(path.name), patch.object(adm.sqlite3, 'connect', side_effect=changed):
                self.assertEqual(self.confirm()['state'], 'unknown')

    def test_restored_database_symlink_swap_cannot_confirm_an_external_database(self):
        self.database()
        external = self.tmp / 'external.db'
        external.write_bytes(self.db_path.read_bytes())
        with contextlib.closing(sqlite3.connect(external)) as db:
            db.execute("INSERT INTO messages VALUES('parent','user','50','external-only',1790000000)")
            db.commit()
        contents = {path: path.read_bytes() for path in (self.db_path, external)}
        before = self.db_path.stat()
        connect = sqlite3.connect
        def swapped(*args, **kwargs):
            saved = self.home / 'saved.db'
            self.db_path.rename(saved)
            self.db_path.symlink_to(external)
            try:
                return connect(*args, **kwargs)
            finally:
                self.db_path.unlink()
                saved.rename(self.db_path)
        with patch.object(adm.sqlite3, 'connect', side_effect=swapped) as reader:
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(result['state'], 'unknown')
        self.assertFalse(result.get('counts'))
        after = self.db_path.stat()
        self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
        self.assertNotEqual(before.st_ctime_ns, after.st_ctime_ns)
        self.assertEqual({path: path.read_bytes() for path in contents}, contents)
        self.assertEqual({p.name for p in self.home.iterdir()}, {'state.db'})

    def test_same_inode_database_commit_during_read_returns_unknown(self):
        self.database()
        before = self.db_path.stat()
        connect = sqlite3.connect
        def changed(*args, **kwargs):
            reader = connect(*args, **kwargs)
            with contextlib.closing(connect(self.db_path)) as writer:
                writer.execute("INSERT INTO messages VALUES('parent','user','50','concurrent-commit',1790000000)")
                writer.commit()
            return reader
        with patch.object(adm.sqlite3, 'connect', side_effect=changed):
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(result['state'], 'unknown')
        self.assertFalse(result.get('counts'))
        after = self.db_path.stat()
        self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
        self.assertNotEqual(before.st_ctime_ns, after.st_ctime_ns)
        self.assertEqual({p.name for p in self.home.iterdir()}, {'state.db'})

    def test_wal_append_discards_the_first_snapshot_and_confirms_only_a_fresh_read(self):
        self.database()
        writer = self.held_writer('wal')
        connect, queries = sqlite3.connect, []
        class Reader:
            def __init__(self, db):
                self.db = db
            def execute(inner, sql, *args):
                cursor = inner.db.execute(sql, *args)
                if not sql.startswith('WITH wanted'):
                    return cursor
                values = list(cursor)
                queries.append(values)
                if len(queries) == 1:
                    writer.stdin.write('append\n')
                    writer.stdin.flush()
                    self.assertEqual(writer.stdout.readline().strip(), 'appended')
                return values
            def set_progress_handler(self, *args):
                return self.db.set_progress_handler(*args)
            def close(self):
                self.db.close()
        with patch.object(adm.sqlite3, 'connect', side_effect=lambda *a, **kw: Reader(connect(*a, **kw))) as reads:
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(queries, [[('50', 1)], [('50', 2)]])
        self.assertEqual(result, {'state': 'ok', 'counts': {'50': 2}})

    def test_same_inode_content_churn_of_each_store_file_discards_counts_and_has_one_retry(self):
        self.database()
        self.held_writer('wal')
        connect = sqlite3.connect
        for suffix in ('', '-wal', '-shm'):
            for persistent in (False, True):
                with self.subTest(suffix=suffix, persistent=persistent):
                    target, attempts = self.home / ('state.db' + suffix), []
                    def changed(*args, **kwargs):
                        reader = connect(*args, **kwargs)
                        attempts.append(True)
                        if persistent or len(attempts) == 1:
                            # The native writer also tightens existing files with same-mode chmod.
                            # A ctime-only change still discards counts, without inventing an actor.
                            target.chmod(target.stat().st_mode & 0o777)
                        return reader
                    with patch.object(adm.sqlite3, 'connect', side_effect=changed) as reads:
                        result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
                    self.assertEqual(reads.call_count, 2)
                    self.assertEqual(result, {'state': 'unknown', 'reason': 'managed store contents changed during read'}
                                     if persistent else {'state': 'ok', 'counts': {'50': 1}})

    def test_foreign_positive_from_a_restored_name_is_discarded_before_a_fresh_original_zero(self):
        self.database()
        external = self.tmp / 'foreign.db'
        external.write_bytes(self.db_path.read_bytes())
        connect, reads, queries = sqlite3.connect, [], []
        with contextlib.closing(connect(external)) as writer:
            writer.execute("INSERT INTO messages VALUES('parent','user','50','foreign-positive',1790000000)")
            writer.commit()
        class Reader:
            def __init__(self, db):
                self.db = db
            def execute(self, sql, *args):
                cursor = self.db.execute(sql, *args)
                if sql.startswith('WITH wanted'):
                    values = list(cursor)
                    queries.append(values)
                    return values
                return cursor
            def set_progress_handler(self, *args):
                return self.db.set_progress_handler(*args)
            def close(self):
                self.db.close()
        def swapped_once(*args, **kwargs):
            reads.append(True)
            if len(reads) > 1:
                return Reader(connect(*args, **kwargs))
            saved = self.home / 'synthetic-original'
            self.db_path.rename(saved)
            self.db_path.symlink_to(external)
            try:
                return Reader(connect(*args, **kwargs))
            finally:
                self.db_path.unlink()
                saved.rename(self.db_path)
        with patch.object(adm.sqlite3, 'connect', side_effect=swapped_once):
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(len(reads), 2)
        self.assertEqual(queries, [[('50', 1)], []])
        self.assertEqual(result, {'state': 'ok', 'counts': {'50': 0}})

    def test_content_change_never_masks_any_unsafe_named_file_or_writable_view(self):
        self.database()
        self.held_writer('wal')
        connect, fstat = sqlite3.connect, os.fstat
        wal = self.home / 'state.db-wal'
        for suffix in ('', '-wal', '-shm'):
            for kind in ('inode', 'symlink', 'hardlink', 'owner', 'device', 'group', 'mode', 'writable', 'missing'):
                with self.subTest(suffix=suffix, kind=kind):
                    target = self.home / ('state.db' + suffix)
                    original, active = target.stat(), [False]
                    saved, linked = self.home / 'synthetic-saved', self.home / 'synthetic-linked'
                    self.mount_flags.side_effect = None
                    def owned_stat(fd):
                        info = fstat(fd)
                        if active[0] and kind in ('owner', 'device', 'group') and info.st_ino == original.st_ino:
                            values = {name: getattr(info, name) for name in dir(info) if name.startswith('st_')}
                            field = {'owner': 'st_uid', 'device': 'st_dev', 'group': 'st_gid'}[kind]
                            values[field] += 1
                            return type('Stat', (), values)()
                        return info
                    def change():
                        wal.chmod(wal.stat().st_mode & 0o777)  # benign change encountered before later unsafe files
                        active[0] = True
                        if kind in ('inode', 'symlink', 'missing'):
                            target.rename(saved)
                            if kind == 'inode':
                                target.write_bytes(saved.read_bytes())
                                target.chmod(original.st_mode & 0o777)
                            elif kind == 'symlink':
                                target.symlink_to(saved)
                        elif kind == 'hardlink':
                            os.link(target, linked)
                        elif kind == 'mode':
                            target.chmod(0o602)
                        elif kind == 'writable':
                            self.mount_flags.side_effect = lambda fd: Mock(
                                f_flag=0 if fstat(fd).st_ino == original.st_ino else os.ST_RDONLY)
                    class Reader:
                        def __init__(self, db):
                            self.db = db
                        def execute(self, sql, *args):
                            cursor = self.db.execute(sql, *args)
                            if sql.startswith('WITH wanted'):
                                values = list(cursor)
                                change()
                                return values
                            return cursor
                        def set_progress_handler(self, *args):
                            return self.db.set_progress_handler(*args)
                        def close(self):
                            self.db.close()
                    try:
                        with patch.object(adm.os, 'fstat', side_effect=owned_stat), \
                                patch.object(adm.sqlite3, 'connect',
                                             side_effect=lambda *a, **kw: Reader(connect(*a, **kw))) as reads:
                            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
                        reads.assert_called_once()
                        self.assertEqual(result, {'state': 'unknown',
                                                 'reason': 'managed store files are unsafe or unreadable'})
                    finally:
                        active[0] = False
                        self.mount_flags.side_effect = None
                        if saved.exists():
                            if target.exists() or target.is_symlink():
                                target.unlink()
                            saved.rename(target)
                        if linked.exists():
                            linked.unlink()
                        target.chmod(original.st_mode & 0o777)

    def test_restoring_a_name_after_opening_a_different_inode_is_unsafe_before_sqlite(self):
        self.database()
        self.held_writer('wal')
        opened = os.open
        for suffix in ('', '-wal', '-shm'):
            with self.subTest(suffix=suffix):
                target = self.home / ('state.db' + suffix)
                saved, replacement = self.home / 'synthetic-original', self.home / 'synthetic-replacement'
                replacement.write_bytes(target.read_bytes())
                replacement.chmod(target.stat().st_mode & 0o777)
                def swapped(name, flags, *args, **kwargs):
                    if name != target.name:
                        return opened(name, flags, *args, **kwargs)
                    target.rename(saved)
                    replacement.rename(target)
                    try:
                        return opened(name, flags, *args, **kwargs)
                    finally:
                        target.rename(replacement)
                        saved.rename(target)
                with patch.object(adm.os, 'open', side_effect=swapped), patch.object(adm.sqlite3, 'connect') as reads:
                    result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
                reads.assert_not_called()
                self.assertEqual(result, {'state': 'unknown', 'reason': 'managed store files are unsafe or unreadable'})
                replacement.unlink()

    def test_unrelated_directory_entry_churn_is_distinct_unknown_and_later_confirms(self):
        self.database()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute("INSERT INTO messages VALUES('parent','user','50','synthetic-uid',1790000000)")
            db.commit()
        connect = sqlite3.connect
        unrelated = self.home / 'synthetic-unrelated'
        for action in ('create', 'remove'):
            with self.subTest(action=action):
                if action == 'remove':
                    unrelated.write_bytes(b'')
                before = self.fingerprint()['state.db']
                changed_once = []
                def changed(*args, **kwargs):
                    reader = connect(*args, **kwargs)
                    if not changed_once:
                        changed_once.append(True)
                        if action == 'create':
                            unrelated.write_bytes(b'')
                        else:
                            unrelated.unlink()
                    return reader
                with patch.object(adm.sqlite3, 'connect', side_effect=changed) as reads:
                    result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
                self.assertEqual(reads.call_count, 2)
                self.assertEqual(result, {'state': 'ok', 'counts': {'50': 1}})
                self.assertEqual(self.fingerprint()['state.db'], before)
                self.assertEqual(self.confirm(), {'state': 'ok', 'counts': {'50': 1}})

    def test_persistent_directory_entry_churn_stays_unknown_after_one_fresh_read(self):
        self.database()
        connect, changed = sqlite3.connect, []
        def churn(*args, **kwargs):
            reader = connect(*args, **kwargs)
            changed.append(True)
            (self.home / ('synthetic-entry-' + str(len(changed)))).write_bytes(b'')
            return reader
        with patch.object(adm.sqlite3, 'connect', side_effect=churn) as reads:
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(result, {'state': 'unknown',
                                 'reason': 'managed store directory entries changed during read'})

    def test_directory_retry_shares_the_original_progress_and_busy_budget(self):
        self._retry_shares_the_original_progress_and_busy_budget(contents=False)

    def test_content_retry_shares_the_original_progress_and_busy_budget(self):
        self._retry_shares_the_original_progress_and_busy_budget(contents=True)

    def _retry_shares_the_original_progress_and_busy_budget(self, *, contents):
        self.database()
        connect, clock, connections, handlers, busy = sqlite3.connect, [0.0], [], [], []
        class Reader:
            def __init__(self, db):
                self.db = db
            def execute(self, sql, *args):
                if sql.startswith('PRAGMA busy_timeout='):
                    busy.append(int(sql.split('=')[1]))
                return self.db.execute(sql, *args)
            def set_progress_handler(self, handler, step):
                handlers.append(handler)
                return self.db.set_progress_handler(handler, step)
            def close(self):
                self.db.close()
        def changed(*args, **kwargs):
            connections.append(kwargs['timeout'])
            db = Reader(connect(*args, **kwargs))
            if len(connections) == 1:
                if contents:
                    self.db_path.chmod(self.db_path.stat().st_mode & 0o777)
                else:
                    (self.home / 'synthetic-entry').write_bytes(b'')
                clock[0] = 4.5
            return db
        with patch.object(adm.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(adm.sqlite3, 'connect', side_effect=changed):
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
            self.assertEqual(result, {'state': 'ok', 'counts': {'50': 0}})
            self.assertEqual(connections, [2, 0.5])
            self.assertEqual(busy, [500, 500])
            self.assertEqual(len(handlers), 2)
            clock[0] = 4.99
            self.assertTrue(all(not handler() for handler in handlers))
            clock[0] = 5.0
            self.assertTrue(all(handler() for handler in handlers))

    def test_journal_content_change_stays_unsafe_without_a_retry(self):
        self.database()
        journal = self.home / 'state.db-journal'
        journal.write_bytes(b'')
        connect = sqlite3.connect
        def changed(*args, **kwargs):
            reader = connect(*args, **kwargs)
            journal.chmod(journal.stat().st_mode & 0o777)
            return reader
        with patch.object(adm.sqlite3, 'connect', side_effect=changed) as reads:
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        reads.assert_called_once()
        self.assertEqual(result, {'state': 'unknown', 'reason': 'managed store files are unsafe or unreadable'})

    def _expired_count_query(self, *, late_rows):
        self.database()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute("INSERT INTO messages VALUES('parent','user','50','synthetic-c1-uid',1790000000)")
            db.commit()
        connect, clock, registrations, exercised, counting = sqlite3.connect, [0.0], [], [], [False]
        class Reader:
            def __init__(self, db):
                self.db = db
            def execute(self, sql, *args):
                if sql.startswith('WITH wanted'):
                    counting[0], clock[0] = True, 4.5
                    cursor = self.db.execute(sql, *args)
                    if late_rows:
                        values = list(cursor)
                        class LateRows:
                            def __iter__(self):
                                clock[0] = 5.0
                                return iter(values)
                        return LateRows()
                    return cursor
                return self.db.execute(sql, *args)
            def set_progress_handler(self, handler, step):
                registrations.append(step)
                def progress():
                    if counting[0]:
                        if not late_rows:
                            clock[0] += 0.25
                        stop = handler()
                        exercised.append(bool(stop))
                        return stop
                    return handler()
                # Exercise the real SQLite VM on this small fixture. The production
                # registration interval is checked separately; no native Hermes executes.
                return self.db.set_progress_handler(progress, 1)
            def close(self):
                self.db.close()
        with patch.object(adm.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(adm.sqlite3, 'connect',
                             side_effect=lambda *args, **kwargs: Reader(connect(*args, **kwargs))):
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(result['state'], 'unknown')
        self.assertNotIn('counts', result)
        self.assertEqual(registrations, [1000])
        self.assertGreater(len(exercised), 0, 'the progress assertions must not pass vacuously')
        self.assertEqual(any(exercised), not late_rows)
        self.assertGreaterEqual(clock[0], 5.0)
        import hermes_pristine_fixture as fixture
        observer = object.__new__(fixture.NativeFixture)
        observer.confirm = lambda messages: {'store': result}
        observer.proc, observer.pulse = None, Mock()
        update = {'message': {'message_id': 50, 'date': 1790000000}}
        self.assertIsNone(observer.observed_count(update))
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(fixture.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(fixture.time, 'sleep', side_effect=sleep), self.assertRaises(TimeoutError):
            observer.count(update)
        self.assertEqual(clock[0], 60)

    def test_inflight_count_query_expiry_interrupts_sqlite_and_returns_unknown(self):
        self._expired_count_query(late_rows=False)

    def test_count_rows_arriving_after_expiry_never_return_positive_counts(self):
        self._expired_count_query(late_rows=True)

    def test_directory_and_restored_same_inode_churn_discard_every_snapshot(self):
        self.database()
        self.held_writer('wal')
        connect = sqlite3.connect
        for suffix in ('', '-wal', '-shm'):
            with self.subTest(suffix=suffix):
                target = self.home / ('state.db' + suffix)
                before = target.stat()
                def changed(*args, **kwargs):
                    reader = connect(*args, **kwargs)
                    unrelated = self.home / 'synthetic-unrelated'
                    unrelated.write_bytes(b'')
                    unrelated.unlink()
                    saved = self.home / 'synthetic-saved'
                    target.rename(saved)
                    saved.rename(target)
                    return reader
                with patch.object(adm.sqlite3, 'connect', side_effect=changed) as reads:
                    result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
                self.assertEqual(reads.call_count, 2)
                self.assertEqual(result, {'state': 'unknown',
                                         'reason': 'managed store contents changed during read'})
                after = target.stat()
                self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
                self.assertNotEqual(before.st_ctime_ns, after.st_ctime_ns)

    def test_restored_directory_permissions_without_entry_churn_stay_unsafe(self):
        self.database()
        connect = sqlite3.connect
        before = self.home.stat()
        def changed(*args, **kwargs):
            reader = connect(*args, **kwargs)
            self.home.chmod(0o750)
            self.home.chmod(0o700)
            return reader
        with patch.object(adm.sqlite3, 'connect', side_effect=changed) as reads:
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        reads.assert_called_once()
        self.assertEqual(result, {'state': 'unknown', 'reason': 'managed store files are unsafe or unreadable'})
        self.assertEqual(self.home.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertNotEqual(self.home.stat().st_ctime_ns, before.st_ctime_ns)

    def test_restored_wal_sidecar_swaps_return_unknown(self):
        self.database()
        self.held_writer('wal')
        connect = sqlite3.connect
        for suffix in ('-wal', '-shm'):
            sidecar = self.home / ('state.db' + suffix)
            external = self.tmp / ('external' + suffix)
            external.write_bytes(sidecar.read_bytes())
            before, contents = sidecar.stat(), sidecar.read_bytes()
            def swapped(*args, **kwargs):
                saved = self.home / 'saved-sidecar'
                sidecar.rename(saved)
                sidecar.symlink_to(external)
                try:
                    return connect(*args, **kwargs)
                finally:
                    sidecar.unlink()
                    saved.rename(sidecar)
            with self.subTest(suffix), patch.object(adm.sqlite3, 'connect', side_effect=swapped):
                result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
                self.assertEqual(result['state'], 'unknown')
                self.assertFalse(result.get('counts'))
                after = sidecar.stat()
                self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
                self.assertNotEqual(before.st_ctime_ns, after.st_ctime_ns)
                self.assertEqual(sidecar.read_bytes(), contents)

    def test_sidecar_appearing_during_read_returns_unknown(self):
        self.database()
        connect = sqlite3.connect
        def changed(*args, **kwargs):
            reader = connect(*args, **kwargs)
            (self.home / 'state.db-journal').write_bytes(b'')
            return reader
        with patch.object(adm.sqlite3, 'connect', side_effect=changed):
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG)
        self.assertEqual(result['state'], 'unknown')
        self.assertFalse(result.get('counts'))
        self.assertEqual({p.name for p in self.home.iterdir()}, {'state.db', 'state.db-journal'})

    def test_unknown_on_missing_unreadable_unsafe_or_wrong_owner_files(self):
        self.assertEqual(self.confirm()['state'], 'unknown')
        self.database()
        self.db_path.chmod(0)
        self.assertEqual(self.confirm()['state'], 'unknown')
        self.db_path.chmod(0o600)
        with patch.object(adm.sqlite3, 'connect') as connect:
            result = adm.hermes_confirm([{'message_id': 50, 'date': 1790000000}], owner=OWNER_TG,
                                        home=self.home, uid=os.geteuid() + 1)
            self.assertEqual(result['state'], 'unknown')
            connect.assert_not_called()
        original_fstat = os.fstat
        def wrong_file_owner(fd):
            info = original_fstat(fd)
            if stat.S_ISREG(info.st_mode):
                values = list(info)
                values[4] = os.geteuid() + 1
                return os.stat_result(values)
            return info
        with patch.object(adm.os, 'fstat', side_effect=wrong_file_owner), patch.object(adm.sqlite3, 'connect') as connect:
            self.assertEqual(self.confirm()['state'], 'unknown')
            connect.assert_not_called()
        self.db_path.unlink()
        self.db_path.symlink_to(self.home / 'elsewhere')
        self.assertEqual(self.confirm()['state'], 'unknown')
        self.db_path.unlink()
        os.mkfifo(self.db_path)
        self.assertEqual(self.confirm()['state'], 'unknown')

    def test_unknown_on_linked_home_hardlinks_and_unsafe_sidecars(self):
        import om_hermes_paths as hp
        self.database()
        linked = self.tmp / 'linked'
        linked.symlink_to(self.home, target_is_directory=True)
        with patch.object(hp, 'HERMES_HOME', linked):
            self.assertEqual(self.confirm()['state'], 'unknown')
        hardlink = self.tmp / 'hardlink'
        os.link(self.db_path, hardlink)
        self.assertEqual(self.confirm()['state'], 'unknown')
        hardlink.unlink()
        for suffix in ('-wal', '-shm', '-journal'):
            with self.subTest(suffix):
                sidecar = self.home / ('state.db' + suffix)
                sidecar.symlink_to(self.db_path)
                self.assertEqual(self.confirm()['state'], 'unknown')
                sidecar.unlink()

    def test_unknown_on_schema_mismatch_and_exclusive_lock(self):
        self.database()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute('ALTER TABLE messages DROP COLUMN message_uid')
            db.commit()
        self.assertEqual(self.confirm()['state'], 'unknown')
        self.held_writer('exclusive')
        before = adm.time.monotonic()
        self.assertEqual(self.confirm()['state'], 'unknown')
        elapsed = adm.time.monotonic() - before
        self.assertGreaterEqual(elapsed, 1.8)
        self.assertLess(elapsed, 4)

    def test_wal_without_either_sidecar_stays_unknown_and_creates_nothing(self):
        self.database()
        self.held_writer('wal')
        for suffix in ('-shm', '-wal'):
            with self.subTest(suffix):
                sidecar = self.home / ('state.db' + suffix)
                saved = sidecar.read_bytes()
                sidecar.unlink()
                with patch.object(adm.sqlite3, 'connect') as connect:
                    self.assertEqual(self.confirm()['state'], 'unknown')
                    connect.assert_not_called()
                sidecar.write_bytes(saved)

    def test_confirmation_requires_managed_bot_identity_before_reading_files(self):
        # #227: the pinned relay attests its own identity state; admission never calls back into the relay
        # (the capped unit cannot reach its control socket, and the relay's caller holds the custody lock).
        self.database()
        request = {'v': 1, 'op': 'hermes.confirm', 'messages': [{'message_id': 50, 'date': 1790000000}]}
        for identity in (None, 'unknown', 'mismatch', 'OK', 'ok ', ''):
            req = dict(request) if identity is None else dict(request, identity=identity)
            with self.subTest(identity=identity), patch.object(adm, 'hermes_confirm') as reader:
                result = self.admin.internal(req, {'kind': 'relay'})
                self.assertEqual(result, {'ok': True, 'store': {'state': 'unknown',
                                                                'reason': 'managed bot identity is unavailable'}})
                reader.assert_not_called()
        for identity in (True, 1, ['ok'], {'identity': 'ok'}, 'ok' * 17):
            with self.subTest(identity=identity), patch.object(adm, 'hermes_confirm') as reader, \
                    self.assertRaises(adm.Refusal):
                self.admin.internal(dict(request, identity=identity), {'kind': 'relay'})
            reader.assert_not_called()
        with patch.object(self.admin, 'relay', side_effect=AssertionError('no relay control callback')):
            self.assertEqual(self.confirm()['state'], 'ok')
        self.assertNotIn('status', self.relay.ops())
        gone = Mock(check=Mock(side_effect=om_peer.Refusal('caller', 'synthetic: the relay process changed')))
        with patch.object(adm, 'hermes_confirm') as reader, self.assertRaises(om_peer.Refusal):
            self.admin.internal(dict(request, identity='ok'), {'kind': 'relay'}, gone)
        reader.assert_not_called()

    def test_confirmation_is_fixed_schema_relay_only_and_bounded(self):
        valid = {'v': 1, 'op': 'hermes.confirm', 'messages': [{'message_id': 50, 'date': 1790000000}], 'identity': 'ok'}
        for who in (self.hermes(), self.integration(), {'kind': 'monitor'}, {'kind': 'owner'}):   # no forged attestation
            with self.subTest(who), self.assertRaises((adm.Refusal, ValueError)):
                self.admin.internal(valid, who)
        invalid = [dict(valid, v=True), dict(valid, v=2), dict(valid, path='/arbitrary'), dict(valid, sql='SELECT 1'),
                   dict(valid, messages=[]), dict(valid, messages=valid['messages'] * 51),
                   dict(valid, messages=[*valid['messages'], {'message_id': 50, 'date': 1790000001}])]
        for message in ({'message_id': True, 'date': 1}, {'message_id': 0, 'date': 1},
                        {'message_id': 10**16, 'date': 1}, {'message_id': 1, 'date': -1},
                        {'message_id': 1, 'date': 2**32}, {'message_id': 1, 'date': True},
                        {'message_id': 1, 'date': 1, 'sql': 'SELECT 1'}):
            invalid.append(dict(valid, messages=[message]))
        with patch.object(adm, 'hermes_confirm') as reader:
            for req in invalid:
                with self.subTest(req), self.assertRaises((adm.Refusal, ValueError)):
                    self.admin.internal(req, {'kind': 'relay'})
            with self.assertRaises(adm.Refusal):
                self.admin.internal(valid, {'kind': 'relay'}, fds=(1,))
            reader.assert_not_called()

    def test_runtime_exports_only_fresh_verified_incarnation_and_pristine_metadata(self):
        props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
        state = self.home / adm.GATEWAY_STATE
        doc = {'gateway_state': 'running', 'active_agents': 0, 'pid': 400, 'start_time': 12300,
               'updated_at': '2026-10-05T12:00:00+00:00'}
        with patch.object(adm, '_systemd', return_value=(0, props, '')), \
                patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '12300'), \
                patch.object(adm.time, 'clock_gettime', return_value=1000), \
                patch.object(adm.os, 'sysconf', return_value=100):
            state.write_text(json.dumps(doc))
            runtime = adm.hermes_runtime(self.home, wall=lambda: 1791201600)
            self.assertEqual((runtime['pid'], runtime['start_time'], runtime['started_at']), (400, 12300, 1791200723))
            self.assertEqual((runtime['busy'], runtime['active_agents'], runtime['pristine_code']), (False, 0, True))
            for marker in (None, {}, {'v': 1, 'pid': 400, 'start_time': 12300}):
                state.write_text(json.dumps(dict(doc, ce_delivery=marker)))
                self.assertFalse(adm.hermes_runtime(self.home, wall=lambda: 1791201600)['pristine_code'])
            state.write_text(json.dumps(dict(doc, start_time=12299)))
            self.assertIsNone(adm.hermes_runtime(self.home, wall=lambda: 1791201600)['busy'])
            state.write_text(json.dumps(doc))
            self.assertFalse(adm.hermes_runtime(self.home, wall=lambda: 1791201900)['busy'])
            stale = adm.hermes_runtime(self.home, wall=lambda: 1791201901)
            self.assertIsNone(stale['busy'])
            self.assertNotIn('start_time', stale)
            self.assertNotIn('pristine_code', stale)

    def test_runtime_start_epoch_matches_a_real_disposable_process(self):
        from datetime import datetime, timezone
        before = adm.time.time()
        proc = subprocess.Popen([sys.executable, '-I', '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
        self.addCleanup(lambda: proc.communicate(timeout=5))
        ticks = int(pathlib.Path('/proc/' + str(proc.pid) + '/stat').read_text().rsplit(') ', 1)[1].split()[19])
        (self.home / adm.GATEWAY_STATE).write_text(json.dumps({'gateway_state': 'running', 'active_agents': 0,
            'pid': proc.pid, 'start_time': ticks, 'updated_at': datetime.now(timezone.utc).isoformat()}))
        props = 'LoadState=loaded\nActiveState=active\nMainPID=' + str(proc.pid) + '\nInvocationID=synthetic\n'
        runner = Mock(return_value=(0, props, ''))
        with patch.object(adm, '_systemd', side_effect=AssertionError('never query the host gateway')):
            runtime = adm.hermes_runtime(self.home, runner=runner)
        self.assertEqual((runtime['pid'], runtime['start_time'], runtime['busy']), (proc.pid, ticks, False))
        self.assertGreaterEqual(runtime['started_at'], before - 1)
        self.assertLessEqual(runtime['started_at'], adm.time.time())
        self.assertTrue(runtime['pristine_code'])

    def test_runtime_code_sha_is_only_a_forty_hex_string_and_extension_binding_is_exact(self):
        props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
        doc = {'gateway_state': 'running', 'active_agents': 0, 'pid': 400, 'start_time': 12300,
               'updated_at': '2026-10-05T12:00:00+00:00'}
        with patch.object(adm, '_systemd', return_value=(0, props, '')), \
             patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '12300'), \
             patch.object(adm.time, 'clock_gettime', return_value=1000), \
             patch.object(adm.os, 'sysconf', return_value=100):
            for sha in (None, '', 'f' * 39, 'f' * 41, 'g' * 40, 123, True, {}, [], 'a' * 40, 'ABCDEF01' * 5):
                with self.subTest(sha=sha):
                    (self.home / adm.GATEWAY_STATE).write_text(json.dumps(dict(doc, code_sha=sha)))
                    runtime = adm.hermes_runtime(self.home, wall=lambda: 1791201600)
                    self.assertEqual(runtime['code_sha'], sha if sha in ('a' * 40, 'ABCDEF01' * 5) else None)
            for extension, binds in ((None, False), ({'v': 999, 'pid': 400, 'start_time': 12300}, True),
                    ({'v': 1, 'pid': True, 'start_time': 12300}, False),
                    ({'v': 1, 'pid': 400, 'start_time': 12299}, False)):
                with self.subTest(extension=extension):
                    (self.home / adm.GATEWAY_STATE).write_text(json.dumps(dict(doc, ce_delivery=extension)))
                    runtime = adm.hermes_runtime(self.home, wall=lambda: 1791201600)
                    self.assertIs(runtime['om_delivery_binds_record'], binds)
                    self.assertFalse(runtime['pristine_code'])

    def test_runtime_unknown_reason_is_fixed_without_promoting_unverified_fields(self):
        props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
        doc = {'gateway_state': 'running', 'active_agents': 0, 'pid': 400, 'start_time': 12300,
               'updated_at': '2026-10-05T12:00:00+00:00', 'code_sha': 'f' * 40}
        cases = [(None, 'status_unavailable'), ([], 'status_unavailable'),
                 (dict(doc, gateway_state='starting'), 'not_running'),
                 (dict(doc, active_agents=True), 'active_agents_invalid'),
                 (dict(doc, pid=401), 'service_mismatch'),
                 (dict(doc, start_time=12299), 'start_mismatch'),
                 (dict(doc, updated_at='2026-10-05T11:54:59+00:00'), 'freshness_invalid')]
        with patch.object(adm, '_systemd', return_value=(0, props, '')), \
             patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '12300'), \
             patch.object(adm.time, 'clock_gettime', return_value=1000), \
             patch.object(adm.os, 'sysconf', return_value=100):
            for record, reason in cases:
                with self.subTest(reason=reason):
                    path = self.home / adm.GATEWAY_STATE
                    if record is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_text(json.dumps(record))
                    runtime = adm.hermes_runtime(self.home, wall=lambda: 1791201600)
                    self.assertEqual(runtime['reason'], reason)
                    self.assertIsNone(runtime['busy'])
                    for key in ('pid', 'start_time', 'pristine_code', 'code_sha', 'om_delivery_binds_record'):
                        self.assertNotIn(key, runtime)


class HermesConfirmationBoundaryTests(unittest.TestCase):
    def test_all_installed_reader_callers_use_readonly_admission_units(self):
        kit = support.ROOT / 'kit'
        callers = []
        for path in sorted(kit.rglob('*')):
            if not path.is_file() or path.suffix != '.py' and path.parent != kit / 'bin':
                continue
            text = path.read_text()
            if 'hermes_confirm' not in text:
                continue
            tree = ast.parse(text)
            callers.extend(str(path.relative_to(kit)) for node in ast.walk(tree)
                           if isinstance(node, ast.Name) and node.id == 'hermes_confirm'
                           or isinstance(node, ast.Attribute) and node.attr == 'hermes_confirm'
                           or isinstance(node, ast.alias) and node.name == 'hermes_confirm')
        self.assertEqual(callers, ['lib/om_admin.py'], 'audit any new reader caller and its unit before shipping it')
        units = {path.name: path.read_text() for path in (kit / 'templates').glob('*.service')
                 if '/bin/om-admin-admission' in path.read_text()}
        self.assertEqual(set(units), {'om-gov-admission@.service', 'om-owner-requests@.service'})
        for name, text in units.items():
            props, section = {}, None
            for line in text.splitlines():
                if line.startswith('['):
                    section = line
                elif section == '[Service]' and '=' in line and not line.startswith('#'):
                    key, value = line.split('=', 1)
                    props.setdefault(key, []).append(value)
            with self.subTest(name):
                self.assertEqual(props.get('ProtectHome'), ['read-only'])
                self.assertEqual(props.get('ReadWritePaths'),
                                 ['/var/lib/om/admin /run/om-admin /etc/om/admin'])
                self.assertNotIn('BindPaths', props, 'no writable bind may override the protected Hermes home')
                self.assertNotIn('TemporaryFileSystem', props)
                self.assertNotIn('RootDirectory', props)
                self.assertNotIn('RootImage', props)

    def test_confirmation_needs_no_widened_admission_sandbox(self):
        # #227: the live confirmation reaches the store with the relay's attested identity, so the admission units
        # keep their capped boundary: no om-admin group, no added capability, no network, no relay control access.
        kit = support.ROOT / 'kit'
        for name in ('om-gov-admission@.service', 'om-owner-requests@.service'):
            props = {}
            for line in (kit / 'templates' / name).read_text().splitlines():
                if '=' in line and not line.startswith(('#', '[')):
                    key, value = line.split('=', 1)
                    props.setdefault(key, []).append(value)
            with self.subTest(name):
                self.assertEqual(props.get('User'), ['root'])
                self.assertEqual(props.get('CapabilityBoundingSet'), ['CAP_DAC_READ_SEARCH'])
                for widened in ('SupplementaryGroups', 'Group', 'AmbientCapabilities', 'DynamicUser'):
                    self.assertNotIn(widened, props)
                self.assertEqual(props.get('NoNewPrivileges'), ['yes'])
                self.assertEqual(props.get('PrivateNetwork'), ['yes'])
                self.assertEqual(props.get('RestrictAddressFamilies'), ['AF_UNIX'])
        import om_telegram_relay as telegram
        self.assertEqual(telegram.CONTROL_GROUP, 'om-admin', 'the relay control socket stays 0660 to om-admin')
        members = [line.split() for path in (kit / 'templates').glob('*.sysusers')
                   for line in path.read_text().splitlines() if line.startswith('m ') and line.split()[2:3] == ['om-admin']]
        self.assertEqual(members, [['m', 'om-telegram', 'om-admin']], 'root is not added to the relay control group')


class HermesConfirmationNamespaceTests(unittest.TestCase):
    """Host control, opt-in only: disposable SQLite in rootless user/mount/network namespaces."""

    @requires_live
    def test_actual_reader_refuses_writable_mount_and_counts_same_inode_readonly_alias(self):
        if os.geteuid() == 0:
            self.skipTest('rootless control requires an unprivileged parent')
        programs = {name: shutil.which(name) for name in ('unshare', 'mount', 'umount', 'true')}
        if not all(programs.values()):
            self.skipTest('rootless control requires unshare, mount, umount and true')
        env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}
        namespace = [programs['unshare'], '--user', '--map-root-user', '--mount', '--net', '--propagation', 'private']
        probe = subprocess.run([*namespace, programs['true']], env=env, cwd='/', capture_output=True, timeout=10)
        if probe.returncode:
            self.skipTest('rootless user/mount/network namespaces unavailable: ' + probe.stderr.decode(errors='replace')[:200])
        code = textwrap.dedent(r'''
            import contextlib
            import hashlib
            import json
            import os
            from pathlib import Path
            import sqlite3
            import subprocess
            import sys
            import tempfile

            sys.path.insert(0, sys.argv[1])
            import om_admin

            assert os.getuid() == os.geteuid() == 0
            parent_namespaces = json.loads(sys.argv[5])
            assert all(os.stat('/proc/self/ns/' + name).st_ino != inode
                       for name, inode in parent_namespaces.items())
            mount, umount = sys.argv[3:5]
            def run(*args):
                subprocess.run(args, check=True, capture_output=True, timeout=5)

            # The ancestor guard is real: after this PRIVATE bind, /tmp and all fixture ancestors
            # belong to namespace uid0, rather than the unmapped host-root uid of the original /tmp.
            run(mount, '--bind', sys.argv[2], '/tmp')
            fields = ('st_dev', 'st_ino', 'st_uid', 'st_gid', 'st_mode', 'st_nlink',
                      'st_size', 'st_mtime_ns', 'st_ctime_ns')
            def fingerprint(home):
                found = {}
                for path in [home, *sorted(home.iterdir())]:
                    info = path.lstat()
                    found[path.name if path != home else '.'] = (
                        tuple(getattr(info, field) for field in fields),
                        hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
                return found

            report = {'scope': 'rootless user/mount/network namespaces; synthetic SQLite only',
                      'native_hermes_runs': 0, 'sqlite_version': sqlite3.sqlite_version,
                      'distinct_namespaces': True, 'cases': []}
            with tempfile.TemporaryDirectory(prefix='om-confirm-') as tmp:
                source, readonly = Path(tmp) / 'source', Path(tmp) / 'readonly'
                source.mkdir(mode=0o700)
                readonly.mkdir(mode=0o700)
                with contextlib.closing(sqlite3.connect(source / 'state.db')) as db:
                    db.executescript('CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, chat_id TEXT, user_id TEXT);'
                                     'CREATE TABLE messages(session_id TEXT, role TEXT, platform_message_id TEXT,'
                                     'message_uid TEXT, timestamp REAL);'
                                     "INSERT INTO sessions VALUES('synthetic', 'telegram', '111111111', '111111111');")
                    db.commit()
                writer_code = ("import sqlite3,sys; db=sqlite3.connect(sys.argv[1]);"
                               "db.execute('PRAGMA journal_mode=WAL');"
                               "db.execute(\"INSERT INTO messages VALUES('synthetic','user','50','unique',1790000000)\");"
                               "db.commit();print('ready',flush=True);sys.stdin.readline();db.close()")
                writer = subprocess.Popen([sys.executable, '-B', '-I', '-c', writer_code, str(source / 'state.db')],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                mounted = nested = False
                try:
                    assert writer.stdout.readline().strip() == 'ready'
                    assert {p.name for p in source.iterdir()} == {'state.db', 'state.db-wal', 'state.db-shm'}
                    assert all(p.stat().st_uid == 0 for p in (Path('/tmp'), Path(tmp), source))
                    run(mount, '--bind', str(source), str(readonly))
                    mounted = True
                    run(mount, '-o', 'remount,bind,ro', str(readonly))
                    assert os.path.samefile(source, readonly)
                    assert not os.statvfs(source).f_flag & os.ST_RDONLY
                    assert os.statvfs(readonly).f_flag & os.ST_RDONLY
                    assert all(os.path.samefile(path, readonly / path.name) for path in source.iterdir())
                    assert all(os.statvfs(path).f_flag & os.ST_RDONLY for path in readonly.iterdir())

                    opens = [0]
                    def audit(event, args):
                        if event == 'sqlite3.connect':
                            opens[0] += 1
                    sys.addaudithook(audit)
                    def confirm(label, path, expected, connections):
                        before, before_alias = fingerprint(source), fingerprint(readonly)
                        opened = opens[0]
                        result = om_admin.hermes_confirm([{'message_id': 50, 'date': 1790000000}],
                                                        owner='111111111', home=path, uid=0)
                        assert result == expected, result
                        assert opens[0] - opened == connections
                        assert fingerprint(source) == before
                        assert fingerprint(readonly) == before_alias
                        report['cases'].append({'case': label, 'result': result,
                                                'sqlite_connections': connections, 'files_unchanged': True})

                    confirm('writable_directory', source, {'state': 'unknown', 'reason': 'managed store is not read-only'}, 0)
                    confirm('readonly_alias', readonly, {'state': 'ok', 'counts': {'50': 1}}, 1)

                    # A writable file bind over a read-only directory must not reach SQLite either.
                    run(mount, '--bind', str(source / 'state.db-wal'), str(readonly / 'state.db-wal'))
                    nested = True
                    assert os.statvfs(readonly).f_flag & os.ST_RDONLY
                    assert not os.statvfs(readonly / 'state.db-wal').f_flag & os.ST_RDONLY
                    confirm('nested_writable_wal', readonly,
                            {'state': 'unknown', 'reason': 'managed store file is not read-only'}, 0)
                    report['same_inodes'] = True
                finally:
                    if nested:
                        run(umount, str(readonly / 'state.db-wal'))
                    if mounted:
                        run(umount, str(readonly))
                    writer.communicate('\n', timeout=5)
                    assert writer.returncode == 0
            print(json.dumps(report))
        ''')
        parent_namespaces = {name: os.stat('/proc/self/ns/' + name).st_ino for name in ('user', 'mnt', 'net')}
        with tempfile.TemporaryDirectory(prefix='om-confirm-ns-') as tmp:
            result = subprocess.run([*namespace, sys.executable, '-B', '-I', '-c', code,
                                     str(support.ROOT / 'kit/lib'), tmp, programs['mount'], programs['umount'],
                                     json.dumps(parent_namespaces)], env=env, cwd='/', capture_output=True, text=True,
                                    timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['native_hermes_runs'], 0)
        self.assertTrue(report['distinct_namespaces'])
        self.assertTrue(report['same_inodes'])
        self.assertEqual([case['sqlite_connections'] for case in report['cases']], [0, 1, 0])
        self.assertTrue(all(case['files_unchanged'] for case in report['cases']))
        self.assertEqual([case['result']['state'] for case in report['cases']], ['unknown', 'ok', 'unknown'])
        print(json.dumps(report, sort_keys=True))


class ConcurrentAdmissionTests(AdminCase):
    def pair(self):
        return [adm.Admin(st.Store(self.store.root, self.store.anchor), registered=self.admin.registered,
                          relay=self.relay, runner=self.runner, now_ns=self.clock) for _ in range(2)]

    def request(self, suffix=''):
        return support.named({'v': 3, 'capability': 'github.issue.comment', 'source': {'kind': 'telegram'},
                              'args': {'repo': OS_REPO, 'number': 62, 'body': 'Synthetic ' + suffix}})

    def planned(self, suffix):
        """A comment planned as admission plans it, not reserved or started yet."""
        cap = caps.get('github.issue.comment')
        args = self.request(suffix)['args']
        plan = self.admin.plan(cap, args)
        op = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': args, 'state': 'requested',
                                'initiator': self.integration(),
                                'steps': [], 'plan': plan, 'plan_digest': adm.plan_digest(plan),
                                'epoch': self.store.state()['epoch']})
        return self.store.update(op['id'], lambda o: o.update(state='planned'))

    def test_simultaneous_identical_requests_create_one_operation_and_one_launch(self):
        self.set_up()
        admins = self.pair()
        barrier = threading.Barrier(2)
        original = adm.Admin.plan
        waited = set()

        def plan(admin, *args, **kw):
            out = original(admin, *args, **kw)
            if id(admin) not in waited:     # admission plans; the start re-plans to compare, unblocked
                waited.add(id(admin))
                barrier.wait(timeout=5)  # Both have passed the optimistic duplicate lookup.
            return out

        with patch.object(adm.Admin, 'plan', plan), futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda a: a.request(self.request(), self.integration()), admins))
        self.assertEqual(len({r['op']['id'] for r in replies}), 1)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(sum(bool(r.get('duplicate')) for r in replies), 1)

    def test_conflicting_starts_reserve_atomically_and_do_not_hold_store_during_launch(self):
        self.set_up()
        admins = self.pair()
        ops = [self.planned(suffix) for suffix in ('A', 'B')]
        barrier = threading.Barrier(2)
        cap = caps.get('github.issue.comment')

        def start(i):
            barrier.wait(timeout=5)
            return admins[i]._start(ops[i], cap)

        with futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(start, range(2)))
        self.assertEqual(sorted(r['run'] for r in replies), ['detached', 'waiting'])
        self.assertEqual(len(self.launches()), 1)
        running = next(o for o in self.store.list() if o['state'] == 'running')
        waiting = next(o for o in self.store.list() if o['state'] == 'planned')
        self.assertEqual(waiting['waiting_on'], [running['id']])
        self.store.update(running['id'], lambda o: o.update(state='unknown'))
        self.assertEqual(self.admin.start_waiting(), [])          # an unknown outcome keeps its resources
        self.store.update(running['id'], lambda o: o.update(state='succeeded'))
        self.assertEqual(len(self.admin.start_waiting()), 1)
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(self.admin.start_waiting(), [])          # started once, never twice

    def test_duplicate_detached_launcher_is_claimed_once(self):
        self.set_up()
        op = self.planned('launcher')
        launch_calls = []
        launch = lambda *args: launch_calls.append(1) or {}
        with patch.object(families, 'launcher', return_value=launch):
            self.admin._start(op, caps.get(op['capability']), detached=True)
            self.admin.run_launch(op['id'], generation=self.store.read(op['id'])['reservation_generation'])
            with self.assertRaises(adm.Refusal):
                self.admin.run_launch(op['id'], generation=self.store.read(op['id'])['reservation_generation'])
        self.assertEqual(launch_calls, [1])

    def test_concurrent_cancels_and_stops_leave_one_consistent_record(self):
        self.set_up()
        op = self.comment()['op']['id']
        admins = self.pair()
        barrier = threading.Barrier(2)

        def act(i):
            barrier.wait(timeout=5)
            if i:
                return admins[i].stop('hermes-gateway', 'synthetic stop')
            return admins[i].cancel(op, self.hermes())

        with futures.ThreadPoolExecutor(2) as pool:
            list(pool.map(act, range(2)))
        record = self.store.read(op)
        self.assertEqual(record['state'], 'cancel-requested')
        self.assertEqual([h['state'] for h in record['history']].count('cancel-requested'), 1)
        self.assertEqual(self.store.state()['mode'], 'stopped')


class StopAndResumeTests(AdminCase):
    def command(self, command, from_id=None):
        who = int(from_id or OWNER_TG)
        return self.admin.command({'v': 1, 'op': 'relay.command', 'update_id': 5, 'from_id': who, 'chat_id': who,
                                   'message_id': 9, 'command': command, 'received_at': 'x'})

    def running_owner_unit(self, capability='owner.exec'):
        op = self.store.create({'capability': capability, 'class': 'D', 'args': {}, 'state': 'requested',
                                'steps': [{'n': 1, 'unit': 'om-admin-0123456789ab.service', 'state': 'running'}]})
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        return op['id']

    def test_a_stop_lets_a_release_finish(self):
        self.set_up()
        unit = 'om-govr-0123456789ab-1.service'
        op_id = self.running_owner_unit('dev.release.install')
        self.store.update(op_id, lambda op: op['steps'][0].update(unit=unit))
        self.assertNotIn('left_running', self.admin.stop('owner', 'stop'))
        self.assertNotIn(['systemctl', 'stop', '--no-block', unit], self.runner.argvs)
        self.assertEqual(self.store.read(op_id)['state'], 'cancel-requested')     # it ends at its own end

    def test_what_a_front_returned_is_stored_redacted(self):
        self.set_up()
        op = self.store.create({'capability': 'task.read_file', 'class': 'O', 'args': {}, 'state': 'requested'})
        for s in ('planned', 'starting'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        self.admin.complete(op['id'], True, 'read', {'text': 'token ghp_' + 'a' * 36 + ' in a file'})
        stored = (self.store.ops / (op['id'] + '.result.1.json')).read_text()
        self.assertNotIn('ghp_' + 'a' * 36, stored)

    def test_om_stop_tells_the_owner_what_a_package_transaction_keeps_running(self):
        self.set_up()
        op_id = self.running_owner_unit()
        self.pacman_lock.write_text('')
        reply = self.command('os_stop')
        self.assertIn(op_id, reply)
        self.assertIn('package transaction', reply)
        for notice in (reply, self.command('os_status')):
            self.assertIn('From your SSH session, run sudo omctl host admin resume apply.', notice)
            self.assertNotIn('/om_resume', notice)
        self.assertNotIn(['systemctl', 'stop', '--no-block', 'om-admin-0123456789ab.service'], self.runner.argvs)

    def test_a_stop_ends_a_retired_3x_owner_unit_too_and_never_crashes_on_it(self):
        self.set_up()
        op_id = self.running_owner_unit('exceptional.run')       # a 3.x row 4.0.0 retired, still running
        self.assertEqual(self.admin.stop('owner', 'stop')['mode'], 'stopped')
        self.assertIn(['systemctl', 'stop', '--no-block', 'om-admin-0123456789ab.service'], self.runner.argvs)
        self.assertEqual(self.store.read(op_id)['state'], 'cancel-requested')

    def test_om_stop_holds_new_work_and_lets_running_work_stop_at_a_safe_point(self):
        self.set_up()
        running = self.comment()['op']['id']
        waiting = self.store.create({'capability': 'github.identity', 'class': 'O', 'args': {}, 'state': 'requested',
                                     'steps': []})
        self.store.update(waiting['id'], lambda o: o.update(state='planned'))
        before = len(self.runner.argvs)
        self.assertIn('stopped', self.command('os_stop'))
        self.assertEqual(self.store.state()['mode'], 'stopped')
        self.assertEqual(self.store.read(running)['state'], 'cancel-requested')
        self.assertEqual(self.store.read(waiting['id'])['state'], 'interrupted')
        self.assertEqual(self.runner.argvs[before:], [])          # nothing is killed mid-way
        with self.assertRaises(adm.Refusal) as e:
            self.comment(number=63)
        self.assertEqual(e.exception.code, 'stopped')
        self.assertIn('resumed', self.command('om_resume'))
        after = self.comment(number=63)          # admitted again; it waits while the stopping work holds the repo
        self.assertEqual((after['op']['state'], after['waiting_on']), ('planned', [running]))

    def test_commands_come_only_from_the_owners_direct_messages(self):
        self.set_up()
        with self.assertRaises(adm.Refusal):
            self.command('os_stop', from_id=222)
        self.assertEqual(self.store.state()['mode'], 'normal')
        for retired in ('om_observe', 'om_pending'):
            with self.subTest(retired), self.assertRaises(adm.Refusal):
                self.command(retired)
        self.assertIn('Running', self.command('os_status'))

    def test_a_fifo_or_link_planted_at_hermes_own_record_never_blocks_admission(self):
        # Review (security M1): Hermes owns the path; a FIFO there must not hang root admission (and /os_stop).
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t)
            os.mkfifo(home / adm.GATEWAY_STATE)
            self.assertIsNone(adm.hermes_busy(home))
            (home / adm.GATEWAY_STATE).unlink()
            (home / 'elsewhere.json').write_text('{"gateway_state": "running", "active_agents": 1}')
            os.symlink(home / 'elsewhere.json', home / adm.GATEWAY_STATE)
            self.assertIsNone(adm.hermes_busy(home))

    def test_the_relay_learns_from_hermes_own_record_whether_a_turn_runs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            state = home / adm.GATEWAY_STATE
            for doc, want in (({'gateway_state': 'running', 'active_agents': 1}, True),
                              ({'gateway_state': 'running', 'active_agents': 0}, False),
                              ({'gateway_state': 'stopped', 'active_agents': 1}, None),
                              ({'gateway_state': 'running', 'active_agents': '1'}, None)):
                with self.subTest(doc=doc):
                    doc.update(pid=400, start_time=123, updated_at='2026-10-05T12:00:00+00:00')
                    state.write_text(json.dumps(doc))
                    props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
                    with patch.object(adm, '_systemd', return_value=(0, props, '')), \
                            patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '123'), \
                            patch.object(adm.time, 'time', return_value=1791201600):
                        self.assertIs(adm.hermes_busy(home), want)
            state.write_text('not json')
            self.assertIsNone(adm.hermes_busy(home))
            state.unlink()
            state.symlink_to(home / 'elsewhere.json')
            (home / 'elsewhere.json').write_text(json.dumps({'gateway_state': 'running', 'active_agents': 1}))
            self.assertIsNone(adm.hermes_busy(home), 'a link is never followed')
        self.set_up()
        with patch.object(adm, 'hermes_busy', return_value=True):
            self.assertEqual(self.admin.internal({'v': 1, 'op': 'hermes.busy'}, {'kind': 'relay'}), {'ok': True, 'busy': True})
        with self.assertRaises(adm.Refusal):
            self.admin.internal({'v': 1, 'op': 'hermes.busy'}, {'kind': 'hermes-gateway'})
        with patch.object(adm, 'hermes_runtime', return_value={'busy': True, 'phase': 'provider wait'}):
            self.assertEqual(self.admin.internal({'v': 1, 'op': 'hermes.runtime'}, {'kind': 'relay'}),
                             {'ok': True, 'runtime': {'busy': True, 'phase': 'provider wait'}})
        with self.assertRaises(adm.Refusal):
            self.admin.internal({'v': 1, 'op': 'hermes.runtime'}, {'kind': 'hermes-gateway'})
        # 5.0.1 retired the lead-only advisor op: the CLI saves the choice in the store as root for both roles.
        with self.assertRaisesRegex(adm.Refusal, 'only accepts an agent question'):
            self.admin.internal({'v': 1, 'op': 'roles.advisor', 'project': 'os', 'advisor_enabled': False,
                                 'sender': 'term_x'}, {'kind': 'orca-question'}, peer=object())
        self.assertFalse(hasattr(__import__('om_roles_thin'), 'advisor_internal'))

    def test_internal_routes_work_wake_only_for_verified_orca_peers_without_fds(self):
        import om_monitor
        from om_owner_requests import Refused as OwnerRefused

        self.set_up()
        req = {'v': 1, 'op': 'work.wake', 'ci_run': '123',
               'sender': {'handle': 'term_coord', 'pane': 'tab-1:leaf-1'}}
        peer = object()
        with patch.object(om_monitor, 'schedule_wake',
                          return_value={'ok': True, 'wake': 'wake:fixture', 'run': 'run_coord', 'state': 'recorded'}) as sched:
            reply = self.admin.internal(req, {'kind': 'orca-question'}, peer)
        self.assertEqual(reply['state'], 'recorded')
        sched.assert_called_once_with(self.admin, req, {'kind': 'orca-question'}, peer)
        for who, p in (({'kind': 'owner-question-view'}, peer),
                       ({'kind': 'relay'}, peer),
                       ({'kind': 'monitor'}, peer),
                       ({'kind': 'orca-question'}, None)):
            with self.subTest(who=who, peer=p), self.assertRaises(adm.Refusal) as raised:
                self.admin.internal(req, who, p)
            self.assertEqual(raised.exception.code, 'peer')
        with self.assertRaises(adm.Refusal) as raised:
            self.admin.internal(req, {'kind': 'orca-question'}, peer, fds=(1,))
        self.assertEqual(raised.exception.code, 'request')
        with self.assertRaises(OwnerRefused) as raised:
            self.admin.internal({**req, 'v': 2}, {'kind': 'orca-question'}, peer)
        self.assertEqual(adm.internal_refusal(raised.exception, req)['error'], 'refused')

    def test_stale_gateway_record_is_unknown_never_idle(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = pathlib.Path(temporary)
            (home / adm.GATEWAY_STATE).write_text(json.dumps(
                {'gateway_state': 'running', 'active_agents': 0, 'pid': 400,
                 'start_time': 123, 'updated_at': '2026-10-05T12:00:00+00:00'}))
            props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
            with patch.object(adm, '_systemd', return_value=(0, props, '')), \
                    patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '123'), \
                    patch.object(adm.time, 'time', return_value=1791202600):
                self.assertIsNone(adm.hermes_busy(home))
                self.assertIn('stale', adm.hermes_runtime(home)['detail'])

    def test_delivery_capability_belongs_to_this_pid_and_start_not_an_older_gateway(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = pathlib.Path(temporary)
            state = home / adm.GATEWAY_STATE
            props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
            for delivery, expected in ((None, False), ({'v': 1, 'pid': 400, 'start_time': 123}, True),
                                        ({'v': 1, 'pid': 399, 'start_time': 123}, False),
                                        ({'v': 1, 'pid': 400, 'start_time': 122}, False)):
                state.write_text(json.dumps({'gateway_state': 'running', 'active_agents': 0, 'pid': 400,
                    'start_time': 123, 'updated_at': '2026-10-05T12:00:00+00:00', 'ce_delivery': delivery}))
                with patch.object(adm, '_systemd', return_value=(0, props, '')), \
                        patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '123'), \
                        patch.object(adm.time, 'time', return_value=1791201600):
                    self.assertIs(adm.hermes_runtime(home)['delivery_supported'], expected)

    def test_native_activity_phase_is_not_package_progress_or_a_processed_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = pathlib.Path(temporary)
            props = 'LoadState=loaded\nActiveState=active\nMainPID=400\nInvocationID=current\n'
            for phase in ('compression', 'provider wait', 'tool execution', ['malformed']):
                (home / adm.GATEWAY_STATE).write_text(json.dumps(
                    {'gateway_state': 'running', 'active_agents': 1, 'pid': 400, 'start_time': 123,
                     'updated_at': '2026-10-05T12:00:00+00:00',
                     'active_work': [{'om_phase': phase, 'idle_s': 600, 'om_wait_s': 1200, 'kind': 'chat',
                                      'om_request_message_id': 50, 'elapsed_s': 1201.2,
                                      'om_context_steer_ids': [51, 52, 51],
                                      'session': 'not-for-output'}]}))
                with patch.object(adm, '_systemd', return_value=(0, props, '')), \
                        patch.object(pathlib.Path, 'read_text', return_value='400 (python) ' + '0 ' * 19 + '123'), \
                        patch.object(adm.time, 'time', return_value=1791201600):
                    result = adm.hermes_runtime(home)
                self.assertEqual(result['phase'], phase if isinstance(phase, str) else 'model turn active')
                self.assertEqual(result['no_activity_s'], 600)
                self.assertEqual(result['provider_wait_s'], 1200 if phase == 'provider wait' else None)
                self.assertEqual(result['request_message_id'], 50)
                self.assertEqual(result['turn_elapsed_s'], 1201)
                self.assertEqual(result['steer_context_message_ids'], [51, 52])
                self.assertNotIn('not-for-output', json.dumps(result))
                self.assertIn('not proof', result['detail'])

    STOPPED_AT = __import__('datetime').datetime(2026, 10, 5, 12, 0, tzinfo=__import__('datetime').timezone.utc)

    def stop_at(self, who=None, later=0):
        """Private historical control at a known time; public Hermes controls now refuse."""
        at = self.STOPPED_AT + __import__('datetime').timedelta(seconds=later)
        with patch.object(adm.c, 'iso_now', return_value=at):
            return self.admin._control(caps.get('admin.stop'), {'reason': 'owner said stop'},
                                       who or self.hermes(), {})

    def message(self, update_id, seconds_after_stop):
        self.relay.messages.append(dict(self.relay.messages[0], update_id=update_id, message_id=update_id - 800,
                                        date=int(self.STOPPED_AT.timestamp()) + seconds_after_stop))

    def resume(self, source, who=None):
        req = {'v': 3, 'capability': 'admin.resume', 'args': {'reason': 'owner: resume'}}
        if source is not None:
            req['source'] = source
        return self.admin._control(caps.get('admin.resume'), req['args'], who or self.hermes(), req)

    def test_om_resume_says_when_nothing_was_stopped(self):
        # Review (UX m3): it always answered "resumed".
        self.set_up()
        self.assertIn('was not stopped', self.command('om_resume'))
        self.command('os_stop')
        self.assertIn('resumed', self.command('om_resume'))

    def test_hermes_stops_on_any_request_and_resumes_only_on_the_owners_instruction(self):
        self.set_up()
        self.stop_at()
        self.assertEqual(self.store.state()['mode'], 'stopped')
        with self.assertRaises(adm.Refusal) as e:
            self.resume(None)
        self.assertEqual(e.exception.code, 'source')
        with self.assertRaises(adm.Refusal) as e:
            self.resume({'kind': 'telegram'}, self.hermes('hermes-investigation'))
        self.assertIn(e.exception.code, ('peer', 'standing'))
        self.message(940, 30)
        reply = self.resume({'kind': 'telegram'})
        self.assertEqual(reply['mode'], 'normal')

    def test_a_message_from_before_the_stop_never_undoes_it(self):
        # The owner said "resume" yesterday, then /os_stop today: that old message is not today's answer.
        self.set_up()
        self.message(941, -600)                       # the owner's latest message, written before the stop
        self.stop_at()
        for source in ({'kind': 'telegram'}, {'kind': 'telegram', 'update_id': 941},
                       {'kind': 'telegram', 'update_id': 900}):
            with self.subTest(source), self.assertRaises(adm.Refusal) as e:
                self.resume(source)
            self.assertEqual(e.exception.code, 'source')
            self.assertIn('before the stop', str(e.exception))
        self.message(942, 0)                          # in the same second as the stop: not after it
        with self.assertRaises(adm.Refusal):
            self.resume({'kind': 'telegram', 'update_id': 942})
        self.assertEqual(self.store.state()['mode'], 'stopped')
        self.message(943, 1)
        self.assertEqual(self.resume({'kind': 'telegram', 'update_id': 943})['mode'], 'normal')
        self.stop_at(later=3600)                      # stopped again: the message that resumed the first stop is old
        with self.assertRaises(adm.Refusal):
            self.resume({'kind': 'telegram', 'update_id': 943})

    def test_github_text_never_resumes_and_the_owners_chat_does(self):
        # GitHub content cannot be dated to after the stop (an old issue edited by anyone moves nothing).
        self.set_up()
        self.stop_at()
        native = {'owner': True, 'receipt': False, 'author_login': adm.c.GITHUB_USER, 'author_id': OWNER_ID,
                  'updated_at': '2026-10-05T12:30:00Z', 'content_sha256': 'b' * 64}
        with patch.object(self.admin, 'attribution', return_value=native):
            with self.assertRaises(adm.Refusal) as e:
                self.resume({'kind': 'github', 'repo': OS_REPO, 'object': 'issue_comment', 'id': 7,
                             'content_sha256': 'b' * 64})
        self.assertEqual(e.exception.code, 'source')
        self.assertEqual(self.store.state()['mode'], 'stopped')
        chat = dict(self.hermes('hermes-chat'), unit='om-hermes-chat-1.service')
        self.assertEqual(self.resume({'kind': 'chat'}, chat)['mode'], 'normal')

    def test_a_stop_ends_owner_level_runs_and_lists_what_pacmans_lock_left_running(self):
        self.set_up()
        first = self.owner_run('om-admin-0123456789ab.service')
        reply = self.stop_at()
        self.assertNotIn('left_running', reply)
        self.assertIn(['systemctl', 'stop', '--no-block', 'om-admin-0123456789ab.service'], self.runner.argvs)
        self.assertEqual(self.store.read(first)['state'], 'cancel-requested')
        self.store.update(first, lambda o: o.update(state='unknown'))        # its unit settled
        self.admin.resume('owner', 'test')
        second = self.owner_run('om-admin-ba9876543210.service')
        governed = self.owner_run(adm.GOVX + '0123456789ab-1.service', capability='github.issue.comment')
        self.pacman_lock.write_text('')
        before = len(self.runner.argvs)
        reply = self.stop_at()
        self.assertEqual(reply['left_running'], [second])
        self.assertEqual(self.runner.argvs[before:], [])          # neither stopped: pacman's run, nor a governed step
        self.assertIn('pacman', self.store.read(second)['cancel']['left_running'])
        self.assertNotIn('left_running', self.store.read(governed)['cancel'])
        self.assertEqual(self.store.state()['mode'], 'stopped')

    def test_hermes_resolves_an_unknown_outcome_on_the_owners_instruction_with_its_evidence(self):
        self.set_up()
        op = self.comment()['op']['id']
        self.admin.settle(op, 1, service_result='signal', state_root=self.tmp / 'none')
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        args = {'op': op, 'outcome': 'succeeded', 'evidence': 'The comment is on #62 (id 9).'}
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request({'v': 3, 'capability': 'admin.resolve', 'args': args}, self.integration())
        self.assertEqual(e.exception.code, 'source')
        self.admin.request({'v': 3, 'capability': 'admin.resolve', 'args': args, 'source': {'kind': 'telegram'}},
                           self.integration())
        record = self.store.read(op)
        self.assertEqual((record['state'], record['resolved']['evidence']), ('succeeded', args['evidence']))
        before = self.store.read(op)
        replay = self.admin.resolve(op, 'succeeded', self.hermes())
        self.assertEqual(replay['reason']['code'], 'settlement_already_recorded')
        self.assertEqual(self.store.read(op), before)                  # idempotent typed receipt, no replay


class TransactionTests(AdminCase):
    def test_material_wrappers_have_no_hard_deadline_but_probes_still_do(self):
        for cid in adm.TRANSACTION_ROWS:
            with self.subTest(cid=cid):
                props = adm.root_props('op-aaaaaaaaaaaa', 1, caps.get(cid))
                self.assertIn('RuntimeMaxSec=infinity', props)
                self.assertIsNone(dev._timeout(cid))
        self.assertGreater(dev._timeout('dev.release.plan'), 0)
        self.assertNotIn('RuntimeMaxSec=infinity', adm.root_props('op-aaaaaaaaaaaa', 1, caps.get('dev.release.plan')))

    def maintenance(self):
        """A dev.system.maintain operation its root step has started."""
        cap = caps.get('dev.system.maintain')
        op = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': {}, 'state': 'requested', 'plan': {},
                                'plan_digest': adm.plan_digest({}), 'steps': [], 'epoch': self.store.state()['epoch']})
        for state in ('planned', 'starting'):
            self.store.update(op['id'], lambda o, state=state: o.update(state=state))
        return self.store.read(op['id'])

    def run_transaction(self, op, interrupt):
        """The package transaction runs; `interrupt` happens while it is inside pacman."""
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def pacman(argv, **kwargs):
            self.assertEqual(argv[0], 'pacman')
            self.assertIsNone(kwargs['timeout'])
            entered.set()
            self.assertTrue(release.wait(5))
            finished.set()

        with patch.dict(os.environ, OM_ADMIN_OPERATION=op['id']), patch.object(adm, 'Admin', return_value=self.admin), \
                patch.object(update, 'run', side_effect=pacman), patch.object(update, '_install_user_tools') as tools, \
                futures.ThreadPoolExecutor(1) as pool:
            future = pool.submit(update._apply_system, self.tmp, {'packages': ['synthetic']}, frozenset({update.SYSTEM}),
                                 False, lambda *a: None)
            self.assertTrue(entered.wait(5))
            interrupt()
            self.assertFalse(future.done())
            self.assertFalse(finished.is_set())
            release.set()
            with self.assertRaisesRegex(ValueError, 'safe boundary'):
                future.result(timeout=5)
            self.assertTrue(finished.is_set())
            tools.assert_not_called()

    def test_slow_package_transaction_finishes_after_stop_and_no_next_tool_starts(self):
        self.set_up()
        op = self.maintenance()
        self.run_transaction(op, lambda: self.admin.stop('telegram-owner', 'synthetic owner stop'))
        self.assertEqual(self.store.read(op['id'])['state'], 'cancel-requested')
        self.assertFalse(any(a[:2] == ['systemctl', 'stop'] for a in self.runner.argvs))

    def test_a_cancel_of_a_transaction_row_never_stops_its_unit(self):
        self.set_up()
        op = self.maintenance()
        self.store.update(op['id'], lambda o: o.update(steps=[{'n': 1, 'unit': adm.GOVR + op['id'][3:] + '-1.service',
                                                                'state': 'running'}]))
        self.run_transaction(op, lambda: self.admin.cancel(op['id'], self.hermes()))
        self.assertEqual(self.store.read(op['id'])['state'], 'cancel-requested')
        self.assertFalse(any(a[:2] == ['systemctl', 'stop'] for a in self.runner.argvs))

    def test_a_stop_and_resume_during_the_transaction_still_admits_no_next_tool(self):
        # The resume is a new epoch: work requested before the stop never takes another step.
        self.set_up()
        op = self.maintenance()

        def stop_and_resume():
            self.store.set_mode('stopped', by='test', reason='synthetic')
            self.store.set_mode('normal', by='test', reason='synthetic')
        self.run_transaction(op, stop_and_resume)
        self.assertEqual(self.store.read(op['id'])['state'], 'starting')
        self.assertFalse(any(a[:2] == ['systemctl', 'stop'] for a in self.runner.argvs))


class ReservationTests(AdminCase):
    def request(self, number):
        return self.comment(number=number, body='b' + str(number))

    def test_conflicting_changes_serialize_and_the_next_starts_when_the_first_settles(self):
        self.set_up()
        first = self.request(1)['op']['id']
        self.assertEqual(self.store.read(first)['state'], 'running')
        out = self.request(2)
        second = out['op']['id']
        self.assertEqual(out['run'], 'waiting')
        self.assertEqual(self.store.read(second)['state'], 'planned')
        self.assertEqual(self.store.read(second)['waiting_on'], [first])
        self.assertEqual(len(self.launches()), 1)
        root = self.tmp / 'private'
        (root / (first[3:] + '-1')).mkdir(parents=True)
        (root / (first[3:] + '-1/result.json')).write_text(json.dumps({'ok': True, 'verdict': 'done'}))
        self.admin.settle(first, 1, service_result='success', state_root=root)
        self.assertEqual(len(self.launches()), 2)
        self.assertNotEqual(self.store.read(second)['state'], 'planned')

    def test_an_unknown_outcome_keeps_its_resources_until_reconciled(self):
        self.set_up()
        first = self.request(1)['op']['id']
        self.admin.settle(first, 1, service_result='signal', state_root=self.tmp / 'none')
        self.assertEqual(self.store.read(first)['state'], 'unknown')
        self.assertEqual(self.request(2)['run'], 'waiting')

    def test_a_waiting_operation_whose_start_refuses_with_a_value_error_is_never_stranded(self):
        # #180's queue fixer: a stale-first start raised an owner-requests Refused (a ValueError), which `except
        # Refusal` missed, so the operation stayed planned with no waiting_on and nothing would ever start it.
        from om_owner_requests import Refused as OwnerRefused
        self.set_up()
        first = self.request(1)['op']['id']
        second = self.request(2)['op']['id']
        root = self.tmp / 'private'
        (root / (first[3:] + '-1')).mkdir(parents=True)
        (root / (first[3:] + '-1/result.json')).write_text(json.dumps({'ok': True}))
        start = self.admin._start
        def refuse(op, cap, detached=False, **kwargs):
            if detached:
                raise OwnerRefused('The recorded request changed while it waited.')
            return start(op, cap, detached=detached, **kwargs)
        with patch.object(self.admin, '_start', side_effect=refuse):
            self.admin.settle(first, 1, service_result='success', state_root=root)
        record = self.store.read(second)
        self.assertEqual(record['state'], 'interrupted')
        self.assertEqual(record['verdict'], 'could not start after waiting: The recorded request changed while it waited.')
        self.assertNotIn('waiting_on', record)
        with patch.object(self.admin, '_start', side_effect=OwnerRefused('Own authority refused.')), \
                self.assertRaisesRegex(OwnerRefused, 'Own authority refused'):
            self.request(3)  # a direct start's own refusal still reaches its caller

    def test_a_waiting_operation_whose_plan_changed_ends_with_the_reason_and_runs_again_when_asked(self):
        self.set_up()
        first = self.request(1)['op']['id']
        second = self.request(2)['op']['id']
        root = self.tmp / 'private'
        (root / (first[3:] + '-1')).mkdir(parents=True)
        (root / (first[3:] + '-1/result.json')).write_text(json.dumps({'ok': True}))
        planned = self.admin.plan
        with patch.object(self.admin, 'plan', side_effect=lambda cap, args, replan=False, **kwargs: dict(planned(cap, args), moved=True)):
            self.admin.settle(first, 1, service_result='success', state_root=root)
        record = self.store.read(second)
        self.assertEqual(record['state'], 'interrupted')
        self.assertIn('could not start after waiting', record['verdict'])
        self.assertEqual(len(self.launches()), 1)
        again = self.request(2)                       # the owner asks again: planned afresh, never the stuck one
        self.assertNotEqual(again['op']['id'], second)
        self.assertEqual(again['op']['state'], 'running')

    def test_a_waiting_operation_does_not_outlive_a_stop(self):
        self.set_up()
        first = self.request(1)['op']['id']
        second = self.request(2)['op']['id']
        self.store.bump_epoch(by='test', reason='restore')
        root = self.tmp / 'private'
        (root / (first[3:] + '-1')).mkdir(parents=True)
        (root / (first[3:] + '-1/result.json')).write_text(json.dumps({'ok': True}))
        self.admin.settle(first, 1, service_result='success', state_root=root)
        self.assertEqual(self.store.read(second)['state'], 'interrupted')
        self.assertEqual(len(self.launches()), 1)


class PreReservationRefusalTests(AdminCase):
    """#303: a definite refusal at _start's first revalidation ends the untouched planned record."""
    def refuse_replan(self, refusal, race=None):
        binding = self.admin.effect_binding
        def refused(op, cap, *, replan=False, locked=False):
            if not replan:
                return binding(op, cap, replan=replan, locked=locked)
            if race is not None:
                self.store.update(op['id'], race)
            raise refusal
        return patch.object(self.admin, 'effect_binding', side_effect=refused)

    def only(self, number):
        return next(o for o in self.store.list() if o['args'].get('number') == number)

    def test_a_direct_start_refused_at_revalidation_ends_failed_and_asking_again_plans_afresh(self):
        self.set_up()
        refusal = adm.Refusal('binding', 'What this operation would do changed since it was planned; ask again.')
        with self.refuse_replan(refusal), self.assertRaises(adm.Refusal) as caught:
            self.comment(number=7)
        self.assertIs(caught.exception, refusal)                       # the original refusal, unchanged
        wedged = self.only(7)
        self.assertEqual(wedged['state'], 'failed')
        self.assertTrue(wedged['verdict'].startswith('not started: binding'), wedged['verdict'])
        self.assertFalse(wedged.get('reserved'))
        self.assertEqual(wedged['steps'], [])
        self.assertEqual(self.launches(), [])
        again = self.comment(number=7)                                 # asking again plans a new operation
        self.assertNotEqual(again['op']['id'], wedged['id'])
        self.assertEqual(again['op']['state'], 'running')
        self.assertEqual(len(self.launches()), 1)

    def test_the_real_replan_refusal_also_ends_the_direct_start(self):
        self.set_up()
        planned = self.admin.plan
        moved = lambda cap, args, replan=False, **kwargs: (dict(planned(cap, args), moved=True) if replan
                                                           else planned(cap, args, **kwargs))
        with patch.object(self.admin, 'plan', side_effect=moved), self.assertRaises(adm.Refusal) as caught:
            self.comment(number=8)
        self.assertEqual(caught.exception.code, 'binding')
        refused = self.only(8)
        self.assertEqual(refused['state'], 'failed')
        self.assertTrue(refused['verdict'].startswith('not started: binding'), refused['verdict'])
        self.assertNotEqual(self.comment(number=8)['op']['id'], refused['id'])

    def test_a_record_changed_before_the_refusal_is_left_alone(self):
        self.set_up()
        races = {'reserved': lambda o: o.update(reserved=True),
                 'stepped': lambda o: o.update(steps=[{'n': 1, 'state': 'running'}]),
                 'cancelled': lambda o: o.update(cancel={'by': 'owner'}),
                 'child bound': lambda o: o.update(work={'receipts': {'k': {'op': 'op-x'}}}),
                 'front intent': lambda o: o.update(quota_front={'state': 'queued', 'attempt': 1}),
                 'identity moved': lambda o: o.update(plan_digest='sha256:' + '0' * 64)}
        for number, (name, race) in enumerate(races.items(), start=20):
            with self.subTest(name):
                refusal = adm.Refusal('binding', 'changed')
                with self.refuse_replan(refusal, race), self.assertRaises(adm.Refusal) as caught:
                    self.comment(number=number)
                self.assertIs(caught.exception, refusal)
                record = self.only(number)
                self.assertEqual(record['state'], 'planned')
                self.assertNotIn('verdict', record)

    def test_every_launch_marker_and_admitted_binding_change_is_left_alone(self):
        # Codex review of #303: an ambiguous claim or a moved initiator/continuation never becomes a
        # known no-effect, retryable failure.
        self.set_up()
        races = {'launch claimed': dict(launch_claimed=True), 'front error': dict(front_error='boom'),
                 'launch error': dict(launch_error='boom'), 'launch intent': dict(launch_intent=True),
                 'initiator': dict(initiator={'kind': 'owner', 'unit': None, 'scope': None}),
                 'work continuation': dict(work_continuation={'parent': 'op-0123456789ab', 'key': 'k'}),
                 'maintenance binding': dict(conditional_maintenance={'parent': 'op-0123456789ab', 'key': 'k'}),
                 'orca resume': dict(orca_resume={'role': 'lead'}),
                 'cleanup binding': dict(completed_task_cleanup={'project': 'os', 'task': 't'}),
                 'client ref': dict(client_ref='moved-ref'), 'inputs digest': dict(inputs_digest='sha256:' + '1' * 64),
                 'once': dict(once=False), 'class': dict({'class': 'D'}), 'plan': dict(plan={'moved': True})}
        for number, (name, change) in enumerate(races.items(), start=40):
            with self.subTest(name):
                refusal = adm.Refusal('binding', 'changed')
                with self.refuse_replan(refusal, lambda o, change=change: o.update(change)), \
                        self.assertRaises(adm.Refusal) as caught:
                    self.comment(number=number)
                self.assertIs(caught.exception, refusal)
                record = self.only(number)
                self.assertEqual(record['state'], 'planned')
                self.assertNotIn('verdict', record)
        self.assertEqual(self.launches(), [])

    def test_a_launch_marker_already_on_the_record_keeps_it_out_of_known_no_effect(self):
        self.set_up()
        cap = caps.get('github.issue.comment')
        markers = dict(launch_claimed=True, front_claimed=True, front_error='boom', launch_error='boom',
                       launch_intent=True, cancel={'by': 'owner'},
                       work={'receipts': {'k': {'op': 'op-0123456789ab'}}})
        for number, (name, value) in enumerate(markers.items(), start=60):
            with self.subTest(name):
                args = {'repo': OS_REPO, 'number': number, 'body': 'b'}
                plan = self.admin.plan(cap, args)
                op = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': args, 'state': 'requested',
                                        'initiator': self.hermes(), 'steps': [], 'plan': plan,
                                        'plan_digest': adm.plan_digest(plan), 'epoch': self.store.state()['epoch']})
                op = self.store.update(op['id'], lambda o: o.update({'state': 'planned', name: value}))
                refusal = adm.Refusal('binding', 'changed')
                with self.refuse_replan(refusal), self.assertRaises(adm.Refusal) as caught:
                    self.admin._start(op, cap)
                self.assertIs(caught.exception, refusal)
                self.assertEqual(self.store.read(op['id'])['state'], 'planned')
        self.assertEqual(self.launches(), [])

    def test_an_ambiguous_failure_keeps_its_existing_path(self):
        self.set_up()
        binding = self.admin.effect_binding
        def broken(op, cap, *, replan=False, locked=False):
            if replan:
                raise OSError('unreadable')
            return binding(op, cap, replan=replan, locked=locked)
        with patch.object(self.admin, 'effect_binding', side_effect=broken), self.assertRaises(OSError):
            self.comment(number=30)
        self.assertEqual(self.only(30)['state'], 'planned')

    def test_a_start_that_outlives_its_ended_row_reserves_nothing(self):
        # #1335: the next request may end an old untouched row while its first start still reads slowly.
        self.set_up()
        binding, ended = self.admin.effect_binding, []

        def slow(op, cap, *, replan=False, locked=False):
            answer = binding(op, cap, replan=replan, locked=locked)
            if replan and not ended:
                self.store.update(op['id'], lambda o: o.update(created_at='2026-01-01T00:00:00+00:00'))
                ended.append(self.admin._end_stranded(self.store.read(op['id'])))
            return answer
        with patch.object(self.admin, 'effect_binding', side_effect=slow), self.assertRaises(adm.Refusal) as caught:
            self.comment(number=31)
        self.assertEqual((ended, caught.exception.code), ([True], 'state'))
        self.assertEqual(self.only(31)['state'], 'failed')
        self.assertFalse(self.only(31).get('reserved'))
        self.assertEqual(self.launches(), [])

    def test_a_waiting_start_still_ends_interrupted_with_its_own_reason(self):
        self.set_up()
        first = self.comment(number=1, body='b1')['op']['id']
        second = self.comment(number=2, body='b2')['op']['id']
        root = self.tmp / 'private'
        (root / (first[3:] + '-1')).mkdir(parents=True)
        (root / (first[3:] + '-1/result.json')).write_text(json.dumps({'ok': True}))
        with self.refuse_replan(adm.Refusal('binding', 'moved while it waited')):
            self.admin.settle(first, 1, service_result='success', state_root=root)
        record = self.store.read(second)
        self.assertEqual(record['state'], 'interrupted')
        self.assertEqual(record['verdict'], 'could not start after waiting: moved while it waited')


class OwnerPrincipalTests(unittest.TestCase):
    def proc(self, cgroup='0::/user.slice/user-1000.slice/session-7.scope\n', loginuid='1000'):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        p = pathlib.Path(t.name)
        (p / 'self').mkdir()
        (p / 'self/loginuid').write_text(loginuid)
        (p / 'self/cgroup').write_text(cgroup)
        return p

    def run_ok(self, *a, **k):
        return Mock(returncode=0, stdout='Remote=yes\nService=sshd\nType=tty\nState=active\nUser=1000\nTTY=pts/3\n')

    def check(self, proc, *, euid=0, sudo='1000', tty=True, run=None):
        env = dict(os.environ, SUDO_UID=sudo)
        with patch('os.geteuid', return_value=euid), patch.dict(os.environ, env, clear=True), \
                patch('os.isatty', return_value=tty), patch('os.ttyname', return_value='/dev/pts/3'), \
                patch.object(adm.c, 'uidgid', return_value=(1000, 1000)):
            return adm.owner_principal(proc, run or self.run_ok)

    def test_the_owners_sudo_from_an_ssh_session_at_a_terminal_is_the_principal(self):
        self.assertEqual(self.check(self.proc())['session'], '7')

    def test_services_agents_scripts_and_other_sessions_are_refused(self):
        refused = {
            'not root': dict(proc=self.proc(), euid=1000),
            'someone else\'s sudo': dict(proc=self.proc(), sudo='1001'),
            'a service (no loginuid)': dict(proc=self.proc(loginuid='4294967295')),
            'no terminal': dict(proc=self.proc(), tty=False),
            'an admin agent unit': dict(proc=self.proc(cgroup='0::/om.slice/om-workloads.slice/om-admin-0123456789ab.service\n')),
            'a local, not SSH, session': dict(proc=self.proc(), run=lambda *a, **k: Mock(
                returncode=0, stdout='Remote=no\nService=login\nType=tty\nState=active\nUser=1000\n')),
        }
        for name, kw in refused.items():
            with self.subTest(name):
                with self.assertRaises(adm.Refusal):
                    self.check(**kw)


# ---------- credentials ----------

def ed25519_key():
    def s(b):
        return struct.pack('>I', len(b)) + b
    public = s(b'ssh-ed25519') + s(b'P' * 32)
    priv = struct.pack('>II', 7, 7) + public + s(b'K' * 64) + s(b'comment')
    blob = b'openssh-key-v1\0' + s(b'none') + s(b'none') + s(b'') + struct.pack('>I', 1) + s(public) + s(priv)
    text = cred.PEM_BEGIN + '\n' + base64.b64encode(blob).decode() + '\n' + cred.PEM_END + '\n'
    fp = 'SHA256:' + base64.b64encode(hashlib.sha256(public).digest()).decode().rstrip('=')
    return text.encode(), fp


HOSTS = (f'github.com:\n    users:\n        {adm.c.GITHUB_USER}:\n            oauth_token: ' + FAKE_GH + '\n    git_protocol: https\n'
         '    oauth_token: ' + FAKE_GH + f'\n    user: {adm.c.GITHUB_USER}\n').encode()


class CredentialTests(AdminCase):
    def test_the_gh_login_parses_only_in_its_one_known_shape(self):
        self.assertEqual(cred.gh_token(HOSTS), FAKE_GH.encode())
        for bad in (HOSTS.replace(f'user: {adm.c.GITHUB_USER}'.encode(), f'user: {OTHER_USER}'.encode()),
                    HOSTS + b'gitlab.com:\n    oauth_token: x\n',
                    HOSTS.replace(b'            oauth_token: ' + FAKE_GH.encode(), b'            oauth_token: gho_other' + b'1' * 32),
                    HOSTS.replace(FAKE_GH.encode(), b'keyring-stored'),
                    b'not yaml at all'):
            with self.subTest(bad[:30]):
                with self.assertRaises(cred.Refused):
                    cred.gh_token(bad)

    def test_an_ssh_key_must_be_unencrypted_ed25519_with_the_admitted_fingerprint(self):
        key, fp = ed25519_key()
        self.assertEqual(cred.ssh_key(key, fp), key)
        with self.assertRaises(cred.Refused):
            cred.ssh_key(key, 'SHA256:' + 'A' * 43)
        with self.assertRaises(cred.Refused):
            cred.ssh_key(('-----BEGIN RSA ' + 'PRIVATE KEY-----\nAAAA\n-----END RSA ' + 'PRIVATE KEY-----\n').encode(), fp)

    def test_placements_are_read_without_following_links_and_only_when_private(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            owner_home = pathlib.Path('/home') / adm.c.OWNER
            home = root / 'home' / adm.c.OWNER / '.config/gh'
            home.mkdir(parents=True)
            target = home / 'hosts.yml'
            target.write_bytes(HOSTS)
            os.chmod(target, 0o600)
            real_open = os.open

            def rooted(path, flags, *a, dir_fd=None, **k):
                # Anchor the walk at the temporary root, so the real checks run on real files.
                if path == '/' and dir_fd is None:
                    return real_open(str(root), flags, *a, **k)
                return real_open(path, flags, *a, dir_fd=dir_fd, **k)
            uid = os.getuid()
            with patch('os.open', side_effect=rooted):
                self.assertEqual(cred.open_owned(owner_home / '.config/gh/hosts.yml', uid), HOSTS)
                os.chmod(target, 0o640)
                with self.assertRaises(cred.Refused):
                    cred.open_owned(owner_home / '.config/gh/hosts.yml', uid)
                os.chmod(target, 0o600)
                with self.assertRaises(cred.Refused):
                    cred.open_owned(owner_home / '.config/gh/hosts.yml', uid + 1)
                (home / 'link.yml').symlink_to(target)
                with self.assertRaises(OSError):
                    cred.open_owned(owner_home / '.config/gh/link.yml', uid)
                os.rename(home, home.with_name('real'))
                home.symlink_to(home.with_name('real'))
                with self.assertRaises(OSError):
                    cred.open_owned(owner_home / '.config/gh/hosts.yml', uid)
            for outside in ('/etc/passwd', ('/home/other/x' if adm.c.OWNER != 'other' else '/home/another/x'), f'{owner_home}/../../etc/shadow'):
                with self.assertRaises(cred.Refused):
                    cred.open_owned(pathlib.Path(outside), uid)

    def start_step(self, capability='github.identity'):
        self.set_up()
        op = self.store.create({'capability': capability, 'class': 'O', 'args': {}, 'plan': {}, 'plan_digest': 'sha256:x',
                                'state': 'requested', 'steps': [], 'epoch': self.store.state()['epoch']})
        self.store.update(op['id'], lambda o: o.update(state='planned'))
        unit = adm.GOVX + op['id'][3:] + '-1.service'
        self.store.update(op['id'], lambda o: (o['steps'].append({'n': 1, 'unit': unit, 'credentials': ['github-native'],
                                                                  'delivered': [], 'state': 'starting'}),
                                               o.update(state='starting')))
        return op['id'], unit

    def catalog(self, consumers=('admin-executor',)):
        return {'native_placements': {'github-native': {'kind': 'gh-hosts', 'path': f'{adm.c.HOME}/.config/gh/hosts.yml',
                                                         'class': 'NATIVE_NONEXPORTABLE', 'owner': adm.c.OWNER,
                                                         'consumers': list(consumers)}}}

    def deliver(self, unit, name, catalog=None, admit=None):
        import om_secrets
        admitted = admit or (lambda cat, cap, cr: cat['native_placements'][cr]
                             if 'admin-executor' in cat['native_placements'][cr]['consumers']
                             else (_ for _ in ()).throw(om_secrets.Refusal('not for the admin executor')))
        with patch.object(om_secrets, 'admit', side_effect=admitted), patch.object(cred, 'open_owned', return_value=HOSTS):
            return cred.deliver(unit, name, self.store, catalog_reader=lambda: catalog or self.catalog(), owner_uid=1000)

    def test_a_starting_step_gets_its_instructions_and_its_listed_credential_once(self):
        op_id, unit = self.start_step()
        step = json.loads(self.deliver(unit, 'step'))
        self.assertEqual((step['op'], step['capability'], step['owner'], step['owner_id']),
                         (op_id, 'github.identity', adm.c.GITHUB_USER, OWNER_ID))
        self.assertEqual(self.deliver(unit, 'github-native'), FAKE_GH.encode())
        with self.assertRaises(cred.Refused):
            self.deliver(unit, 'github-native')

    def test_private_policy_only_reaches_booked_writes_once(self):
        import om_privacy
        ident, unit = self.start_step('github.issue.comment')
        name = om_privacy.WORDS
        with patch.object(om_privacy, 'policy_file', return_value=b'literal:MauveMoon') as read:
            with self.assertRaises(cred.Refused):
                self.deliver(unit, name)
            self.store.update(ident, lambda o: o['steps'][-1]['credentials'].extend([name, om_privacy.REVIEWS]))
            with self.assertRaises(cred.Refused):
                self.deliver(unit, om_privacy.REVIEWS)
            self.assertEqual(self.deliver(unit, name), b'literal:MauveMoon')
            with self.assertRaises(cred.Refused):
                self.deliver(unit, name)
            read.assert_called_once_with(name)
            self.assertNotIn('MauveMoon', json.dumps(self.store.read(ident)))

    def test_unlisted_unplaced_or_finished_steps_get_nothing(self):
        op_id, unit = self.start_step()
        with self.assertRaises(cred.Refused):
            self.deliver(unit, 'gateway-key')
        with self.assertRaises(cred.Refused):
            self.deliver(unit, 'github-native', catalog=self.catalog(consumers=('coding',)))
        with self.assertRaises(cred.Refused):
            self.deliver(adm.GOVX + 'ffffffffffff-1.service', 'step')
        with self.assertRaises(cred.Refused):
            self.deliver('om-hermes.service', 'step')
        self.store.update(op_id, lambda o: o.update(state='running'))
        self.store.update(op_id, lambda o: o.update(state='succeeded'))
        with self.assertRaises(cred.Refused):
            self.deliver(unit, 'step')

    def test_staged_data_goes_only_to_the_step_that_lists_it_once_and_only_when_private(self):
        op_id, unit = self.start_step()
        with patch.object(cred, 'STAGED_OWNER', os.getuid()):
            with self.assertRaises(cred.Refused):           # not listed by this step
                self.deliver(unit, 'bundle')
            self.store.update(op_id, lambda o: o['steps'][-1]['credentials'].append('bundle'))
            with self.assertRaises(cred.Refused):           # listed, nothing staged
                self.deliver(unit, 'bundle')
            self.admin.stage(op_id, 'bundle', b'PACK')
            os.chmod(self.store.root / 'src' / (op_id + '.bundle'), 0o644)
            with self.assertRaises(cred.Refused):           # readable by others
                self.deliver(unit, 'bundle')
            os.chmod(self.store.root / 'src' / (op_id + '.bundle'), 0o600)
            self.assertEqual(self.deliver(unit, 'bundle'), b'PACK')
            with self.assertRaises(cred.Refused):
                self.deliver(unit, 'bundle')
        with self.assertRaises(adm.Refusal):
            self.admin.stage(op_id, 'script', b'#!/bin/sh')
        with self.assertRaises(adm.Refusal):
            self.admin.stage(op_id, 'bundle', b'x' * (cred.MAX_STAGED + 1))
        argv = adm.launch_argv(op_id, 2, caps.get('github.identity'), wait=False, extra=('bundle',))
        self.assertIn('--property=LoadCredential=bundle:/run/om-admin/credential.sock', argv)

    def test_stopping_administration_stops_credential_delivery(self):
        op_id, unit = self.start_step()
        self.store.set_mode('stopped', by='test')
        with self.assertRaises(cred.Refused):
            self.deliver(unit, 'step')

    def test_only_load_credential_addresses_are_understood(self):
        self.assertEqual(cred.parse_address(b'\0abcd/unit/om-govx-0123456789ab-1.service/github-native'),
                         ('om-govx-0123456789ab-1.service', 'github-native'))
        for bad in (b'', b'/run/x', b'\0abcd/unit/om-hermes.service/step', b'\0abcd/unit/om-govx-0123456789ab-1.service/../x'):
            with self.subTest(bad):
                with self.assertRaises(cred.Refused):
                    cred.parse_address(bad)


# ---------- the executor ----------

class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status, self.body, self.headers = status, body, headers or {}
        self.raw = b'' if body is None else json.dumps(body).encode()

    def read(self, n=-1):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ExecutorTests(unittest.TestCase):
    def github(self, routes):
        seen = []

        def open_(req, timeout=None):
            seen.append((req.get_method(), req.full_url, req.data, dict(req.header_items())))
            key = (req.get_method(), req.full_url.split('https://api.github.com', 1)[1])
            status, body, headers = routes[key]
            return FakeResponse(status, body, headers)
        return open_, seen

    def test_every_github_step_proves_it_acts_as_the_owner_first(self):
        open_, seen = self.github({('GET', '/user'): (200, {'login': WRONG_LOGIN}, {})})
        with self.assertRaises(ex.StepError) as e:
            ex.run_step({'capability': 'github.read', 'owner': adm.c.GITHUB_USER, 'op': 'op-0123456789ab',
                         'args': {'repo': OS_REPO, 'kind': 'repo'}}, lambda name: FAKE_GH.encode(), open_)
        self.assertEqual(e.exception.code, 'identity')
        self.assertEqual(len(seen), 1)

    def test_a_comment_carries_the_operation_marker_and_returns_the_native_id(self):
        open_, seen = self.github({('GET', '/user'): (200, {'login': adm.c.GITHUB_USER}, {'X-OAuth-Scopes': 'repo, workflow'}),
                                   ('GET', f'/repos/{OS_REPO}'): (200, {'visibility': 'private'}, {}),
                                   ('POST', f'/repos/{OS_REPO}/issues/62/comments'):
                                       (201, {'id': 77, 'html_url': f'https://github.com/{OS_REPO}/issues/62#c77'}, {})})
        out = ex.run_step({'capability': 'github.issue.comment', 'owner': adm.c.GITHUB_USER, 'op': 'op-0123456789ab',
                           'args': {'repo': OS_REPO, 'number': 62, 'body': 'Done.'}},
                          lambda name: FAKE_GH.encode(), open_)
        self.assertEqual(out['native']['comment_id'], 77)
        self.assertEqual(seen[1][:2], ('GET', f'https://api.github.com/repos/{OS_REPO}'))
        body = json.loads(seen[2][2])['body']
        self.assertTrue(body.endswith('<!-- om-op:op-0123456789ab -->'))
        self.assertNotIn(FAKE_GH, json.dumps(out))

    def test_nothing_runs_from_writable_import_paths_or_without_its_credentials(self):
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o777)
            with self.assertRaises(ex.StepError):
                ex.trusted_path([d])
        with self.assertRaises(ex.StepError):
            ex.trusted_path([''])
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / 'github-native').write_bytes(b'')
            with self.assertRaises(ex.StepError):
                ex.credential('github-native', d)
            with self.assertRaises(ex.StepError):
                ex.credential('missing', d)

    def test_redirects_and_unexpected_routes_are_refused(self):
        with self.assertRaises(ex.StepError):
            ex.gh(b'x', 'GET', 'https://evil.example/x')
        with self.assertRaises(ex.StepError):
            ex.gh(b'x', 'GET', '/repos/../../x')
        with self.assertRaises(ex.StepError):
            ex.NoRedirect().redirect_request(None, None, 302, 'Found', {}, 'https://evil.example/')

    def test_main_writes_a_result_without_credentials_or_tracebacks(self):
        with tempfile.TemporaryDirectory() as creds, tempfile.TemporaryDirectory() as state:
            pathlib.Path(creds, 'step').write_text(json.dumps({'op': 'op-0123456789ab', 'n': 1, 'capability': 'github.identity',
                                                               'args': {}, 'plan_digest': 'sha256:x', 'owner': adm.c.GITHUB_USER}))
            pathlib.Path(creds, 'github-native').write_text(FAKE_GH)
            with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': creds, 'STATE_DIRECTORY': state}), \
                    patch.object(ex, 'trusted_path'), patch.object(ex, 'gh', side_effect=RuntimeError(FAKE_GH)), \
                    patch('builtins.print'):
                self.assertEqual(ex.main(['op-0123456789ab', '1']), 1)
            result = json.loads(pathlib.Path(state, 'result.json').read_text())
            self.assertEqual(result['code'], 'internal')
            self.assertNotIn(FAKE_GH, json.dumps(result))
            self.assertEqual(stat.S_IMODE(os.stat(pathlib.Path(state, 'result.json')).st_mode), 0o600)

    def run_main(self, capability, step_out, *, piped):
        """ex.main for one step whose function returns `step_out`; (what it printed, the result it wrote)."""
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as creds, tempfile.TemporaryDirectory() as state:
            pathlib.Path(creds, 'step').write_text(json.dumps({'op': 'op-0123456789ab', 'n': 1,
                                                               'capability': capability, 'args': {}}))
            with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': creds, 'STATE_DIRECTORY': state}), \
                    patch.object(ex, 'trusted_path'), patch.object(ex, 'run_step', return_value=dict(step_out)), \
                    patch.object(ex, 'waiting_caller', return_value=piped), \
                    contextlib.redirect_stdout(io.StringIO()) as printed:
                ex.main(['op-0123456789ab', '1'])
            return printed.getvalue(), pathlib.Path(state, 'result.json').read_text()

    def test_an_ephemeral_output_goes_only_to_a_waiting_callers_pipe_and_never_into_the_result(self):
        # 4.5.0 (PES #149 PoD#18): the one value a step may hand back, for a row that declares one.
        value = 'synthetic-ephemeral-' + 'q' * 12
        step_out = {'verdict': 'read', 'native': {'field': 'PASSWORD'}, 'data': {}, ex.EPHEMERAL: {'value': value}}
        printed, stored = self.run_main('secrets.pm.value', step_out, piped=True)
        self.assertEqual(json.loads(printed)[ex.EPHEMERAL], {'value': value})
        self.assertNotIn(value, stored)
        self.assertEqual(json.loads(stored)[ex.EPHEMERAL], 'returned once to the waiting caller; not kept')
        for capability, piped in (('secrets.pm.value', False), ('github.identity', True)):
            with self.subTest(capability=capability, piped=piped):
                printed, stored = self.run_main(capability, step_out, piped=piped)
                self.assertNotIn(value, printed + stored, 'a journal or a row without an output never gets it')
        self.assertEqual(adm.handed_over(printed.encode()), None)

    def test_an_ephemeral_input_is_one_sealed_memory_file_of_named_texts(self):
        import om_delivery
        fd = om_delivery.sealed(json.dumps({'note': 'x' * 10}).encode())
        try:
            self.assertEqual(ex.ephemeral_input(fd), {'note': 'x' * 10})
        finally:
            os.close(fd)
        fd = om_delivery.sealed(json.dumps({'note': '\x01' * 16384}).encode())    # the largest note, escaped
        try:
            self.assertEqual(len(ex.ephemeral_input(fd)['note']), 16384)
        finally:
            os.close(fd)
        with tempfile.TemporaryFile() as plain:
            plain.write(b'{"note": "x"}')
            plain.flush()
            with self.assertRaises(ex.StepError) as e:
                ex.ephemeral_input(plain.fileno())
        self.assertEqual((e.exception.code, e.exception.definite), ('input', True))
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        self.assertTrue(ex.waiting_caller(write))


# ---------- launching, settling, reconciling ----------

class ReadbackRemoteTests(AdminCase):
    """An unknown GitHub, git or edge effect is read back natively, in a om-govx unit with the owner's
    login, before anything retries it; only a definite answer settles it; the owner (or Hermes on the
    owner's instruction, with its evidence) resolves the rest. A readback runs nothing."""

    def unknown_comment(self):
        self.set_up()
        op = self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'state': 'requested',
                                'args': {'repo': OS_REPO, 'number': 62, 'body': 'Done.'}, 'steps': [],
                                'plan': {}, 'plan_digest': 'sha256:x', 'epoch': self.store.state()['epoch']})
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        self.store.update(op['id'], lambda o: o['steps'].append({'n': 1, 'unit': adm.GOVX + op['id'][3:] + '-1.service',
                                                                 'state': 'unknown', 'started_at': o['created_at']}))
        return self.store.read(op['id'])

    def run_readback(self, op, comments):
        import om_admin_credential as cred
        import om_admin_exec as ex
        ran = []

        def unit(argv, timeout=60, stdin=b''):
            if argv[:2] == ['systemctl', 'show']:
                return 0, b'', b''
            unit = next(a.split('=', 1)[1] for a in argv if a.startswith('--unit='))
            n = int(unit.rsplit('-', 1)[1])
            catalog = {'native_placements': {'github-native': {'kind': 'gh-hosts', 'class': 'NATIVE_NONEXPORTABLE',
                                                               'path': f'{adm.c.HOME}/.config/gh/hosts.yml',
                                                               'admitted_capabilities': ['github.issue.comment']}}}
            import om_secrets
            with patch.object(om_secrets, 'admit', side_effect=lambda cat, cap, cr: cat['native_placements'][cr]), \
                    patch.object(cred, 'open_owned', return_value=HOSTS):
                step = json.loads(cred.deliver(unit + '.service', 'step', self.store,
                                               catalog_reader=lambda: catalog, owner_uid=1000))
                token = cred.deliver(unit + '.service', 'github-native', self.store,
                                     catalog_reader=lambda: catalog, owner_uid=1000)
            ran.append(step)

            def open_(req, timeout=None):
                path = req.full_url.split('https://api.github.com', 1)[1]
                if path == '/user':
                    return FakeResponse(200, {'login': adm.c.GITHUB_USER}, {})
                if path.startswith(f'/repos/{OS_REPO}/issues/62/comments?'):
                    return FakeResponse(200, comments, {})
                raise AssertionError('unexpected route ' + path)
            out = {'ok': True, **ex.run_step(step, lambda name: token, open_)}
            folder = self.tmp / 'private' / (op['id'][3:] + '-' + str(n))
            folder.mkdir(parents=True)
            (folder / 'result.json').write_text(json.dumps(out))
            self.admin.settle(op['id'], n, service_result='success', state_root=self.tmp / 'private')
            return 0, b'', b''
        self.admin.runner = unit
        return self.admin.readback_remote(op['id'], force=True), ran

    def test_a_native_answer_settles_an_unknown_effect_and_no_answer_leaves_it_unknown(self):
        op = self.unknown_comment()
        mine = {'id': 9, 'user': {'login': adm.c.GITHUB_USER}, 'body': 'Done.\n\n<!-- om-op:' + op['id'] + ' -->'}
        reply, ran = self.run_readback(op, [mine])
        self.assertEqual(reply['readback'], 'ran')
        self.assertEqual(ran[0]['kind'], 'readback')
        self.assertEqual(ran[0]['op_view']['id'], op['id'])
        settled = self.store.read(op['id'])
        self.assertEqual(settled['state'], 'succeeded')
        self.assertIn('native readback', settled['verdict'])
        # A listing that is complete and holds no such comment proves the effect never happened.
        other = self.unknown_comment()
        self.run_readback(other, [])
        self.assertEqual(self.store.read(other['id'])['state'], 'failed')

    def test_a_readback_never_runs_when_stopped_and_waits_between_attempts(self):
        op = self.unknown_comment()
        self.store.set_mode('stopped', by='test')
        self.assertIn('stopped', self.admin.readback_remote(op['id'])['readback'])
        self.store.set_mode('normal', by='owner-ssh')
        self.admin.runner = lambda argv, timeout=60, stdin=b'': (1, b'', b'')     # a unit that never reports
        self.assertEqual(self.admin.readback_remote(op['id'])['readback'], 'ran')
        self.assertEqual(self.store.read(op['id'])['state'], 'unknown')            # no answer: still unknown
        self.assertIn('ago', self.admin.readback_remote(op['id'])['readback'])     # and not again at once

    def test_the_owner_resolves_what_no_readback_can_prove(self):
        op = self.unknown_comment()
        owner = {'kind': 'owner', 'session': 'session-7.scope'}
        out = self.admin.resolve(op['id'], 'failed', owner, 'No comment by this operation on #62.')
        self.assertEqual(out['op']['state'], 'failed')
        resolved = self.store.read(op['id'])['resolved']
        self.assertEqual((resolved['by'], resolved['session']), ('owner', 'session-7.scope'))
        conflict = self.admin.resolve(op['id'], 'succeeded', owner)
        self.assertEqual((conflict['outcome'], conflict['reason']['code']),
                         ('refused', 'settlement_outcome_conflict'))
        invalid = self.admin.resolve(self.unknown_comment()['id'], 'maybe', owner)
        self.assertEqual((invalid['outcome'], invalid['reason']['code']),
                         ('refused', 'settlement_outcome_invalid'))


class UncertainEffectTests(AdminCase):
    def test_a_failed_readback_with_a_proof_callback_never_settles(self):
        # #403: its one exception, the lead quota fallback's failed no-effect proof, is removed with the fallback.
        for name in ('dev.quota.continue', 'github.issue.comment'):
            with self.subTest(capability=name):
                op = self.store.create(dict(capability=name, state='unknown', args={},
                    quota_result={'outcome': 'unknown'}, source={'kind': 'fixture'}))
                called = []
                def prove(latest):
                    called.append(True)
                    self.assertEqual(self.store.read(op['id'])['state'], 'unknown')
                    latest['quota_result'] = {'outcome': 'failed', 'code': 'preparation_no_effect'}
                with patch.object(families, 'readback', return_value=lambda _: ('failed', prove)):
                    self.admin._readback(op)
                final = self.store.read(op['id'])
                self.assertEqual(final['state'], 'unknown')
                self.assertEqual(called, [])

    def test_existing_success_proof_callback_remains_available_to_other_families(self):
        op = self.store.create(dict(capability='github.issue.comment', state='unknown', args={}))
        def prove(latest):
            latest['readback_receipt'] = 'fixture-native-result'
        with patch.object(families, 'readback', return_value=lambda _: ('succeeded', prove)):
            self.admin._readback(op)
        final = self.store.read(op['id'])
        self.assertEqual((final['state'], final['readback_receipt']), ('succeeded', 'fixture-native-result'))

    def test_dispatched_write_retains_reservation_until_native_readback(self):
        self.set_up()
        for name in ('github.issue.comment', 'git.push', 'edge.preview.remove'):
            with self.subTest(name=name), patch.object(families, 'planner', return_value=None), \
                    patch.object(families, 'launcher', return_value=None):
                cap = caps.get(name)
                args = dict(cap.positive[0])
                if 'project' in args:
                    args['project'] = 'os'
                if 'repo' in args:
                    args['repo'] = OS_REPO
                request = support.named({'v': 3, 'capability': name, 'args': args, 'source': {'kind': 'telegram'}})
                op = self.store.read(self.admin.request(request, self.integration())['op']['id'])
                self.assertEqual((op['state'], len(op['steps'])), ('running', 1))      # started at once, no approval
                folder = self.tmp / 'unit-state' / (op['id'][3:] + '-1')
                folder.mkdir(parents=True)
                step = {'op': op['id'], 'n': 1, 'capability': name, 'args': args}

                def lost_response(_):
                    ex.dispatch(name)
                    self.assertTrue((folder / 'dispatch.json').exists())
                    raise ex.StepError('network', 'Synthetic write committed; response was lost.')

                with patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=json.dumps(step).encode()), \
                        patch.object(ex, 'run_step', side_effect=lost_response), \
                        patch.dict(os.environ, STATE_DIRECTORY=str(folder)), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(ex.main([op['id'], '1']), 1)
                result = self.admin.settle(op['id'], 1, service_result='exit-code', state_root=folder.parent)
                self.assertEqual(result['state'], 'unknown')
                retry = self.admin.request(request, self.integration())
                self.assertTrue(retry['duplicate'])
                self.assertEqual(retry['op']['id'], op['id'])
                renamed = self.admin.request(dict(request, client_ref='again-' + name), self.integration())
                self.assertEqual((renamed['op']['id'], renamed['duplicate']), (op['id'], True))   # never doubled
                self.assertEqual(len(self.store.read(op['id'])['steps']), 1)
                other = {'id': 'op-ffffffffffff', 'plan': op['plan']}
                self.assertIn(op['id'], self.admin.blockers(other))
                with patch.object(families, 'readback', return_value=lambda _: None):
                    self.admin._readback(result)
                self.assertEqual(self.store.read(op['id'])['state'], 'unknown')
                with patch.object(families, 'readback', return_value=lambda _: 'succeeded'):
                    self.admin._readback(result)
                self.assertEqual(self.store.read(op['id'])['state'], 'succeeded')
                self.assertNotIn(op['id'], self.admin.blockers(other))

    def test_a_stop_resume_or_failing_readback_never_settles_an_unknown_outcome(self):
        self.set_up()
        op = self.comment()['op']['id']
        self.admin.settle(op, 1, service_result='signal', state_root=self.tmp / 'none')
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        self.admin.stop('telegram-owner', '/os_stop')
        self.admin.resume('telegram-owner', '/om_resume')
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        self.assertEqual(self.comment(number=63)['run'], 'waiting')       # it still holds the repository
        broken = lambda _: (_ for _ in ()).throw(RuntimeError('synthetic readback failure'))
        with patch.object(families, 'readback', return_value=broken):
            self.admin.reconcile()
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        refused = self.admin.resolve(op, 'maybe', self.hermes())    # resolved as succeeded or failed, never guessed
        self.assertEqual((refused['outcome'], refused['reason']['code']),
                         ('refused', 'settlement_outcome_invalid'))
        self.assertEqual(self.store.read(op)['state'], 'unknown')

    def test_github_marks_before_transport_and_retains_intent_on_readback_error(self):
        import urllib.error
        intent = {'dispatched': False}
        token = ex.DISPATCH.set(intent)
        self.addCleanup(ex.DISPATCH.reset, token)

        def transport(*args, **kwargs):
            self.assertTrue(intent['dispatched'])
            raise urllib.error.URLError('synthetic lost response')

        with self.assertRaises(ex.StepError):
            ex.gh(b'synthetic', 'POST', f'/repos/{adm.c.GITHUB_USER}/example/issues', {}, open_=transport)
        self.assertTrue(intent['dispatched'])

    def test_preview_close_marks_only_after_validation_and_before_ssh_write(self):
        from test_admin_edge import ROUTE, SMOKE
        import om_core as core
        intent = {'dispatched': False}
        token = ex.DISPATCH.set(intent)
        self.addCleanup(ex.DISPATCH.reset, token)
        calls = []

        def ssh(op, params, *, check=False):
            calls.append((op, check))
            if op == 'route.list':
                self.assertFalse(intent['dispatched'])
                return {'routes': [ROUTE], 'last_verified': {SMOKE: None}}
            self.assertEqual(params, {'hostname': SMOKE})
            if check:
                self.assertFalse(intent['dispatched'])
                return {'operation': op, 'undo': 'route.undo', 'before': ROUTE, 'after': None}
            self.assertTrue(intent['dispatched'])
            raise ex.StepError('timeout', 'synthetic SSH failure after dispatch')

        with self.assertRaises(ex.StepError):
            core.close_preview(ssh, SMOKE, dispatch=ex.dispatch)
        self.assertEqual(calls, [('route.list', False), ('route.preview.close', True), ('route.preview.close', False)])


class LauncherTests(AdminCase):
    def test_an_executor_unit_is_confined_and_carries_no_secret_in_its_command_line(self):
        cap = caps.get('github.issue.comment')
        argv = adm.launch_argv('op-0123456789ab', 1, cap, wait=False)
        props = [a.split('=', 1)[1] for a in argv if a.startswith('--property=')]
        for want in ('DynamicUser=yes', 'NoNewPrivileges=yes', 'ProtectHome=yes', 'ProtectProc=invisible',
                     'CapabilityBoundingSet=', 'PrivateDevices=yes', 'LimitCORE=0',
                     'LoadCredential=step:/run/om-admin/credential.sock',
                     'LoadCredential=github-native:/run/om-admin/credential.sock'):
            self.assertIn(want, props)
        self.assertTrue(any(p.startswith('IPAddressDeny=') and '192.168.0.0/16' in p and '100.64.0.0/10' in p for p in props))
        self.assertTrue(any(p.startswith('ExecStopPost=+') for p in props))
        self.assertFalse([a for a in argv if a.startswith('--setenv') or a.startswith('-E')])
        self.assertNotIn('Status', ' '.join(argv))
        self.assertEqual(argv[-6:], ['--', adm.PYTHON, '-I', str(adm.EXEC_BIN), 'op-0123456789ab', '1'])
        self.assertIn('--expand-environment=no', argv)
        self.assertIn('--slice=om-gov.slice', argv)

    def test_a_root_step_runs_installed_code_with_no_new_privileges_and_its_own_label(self):
        # M2: profile root (CE's own root operations) has its own unit kind.
        argv = adm.launch_argv('op-0123456789ab', 1, caps.get('dev.orca.maintain'), wait=False)
        props = [a.split('=', 1)[1] for a in argv if a.startswith('--property=')]
        self.assertIn('--unit=om-govr-0123456789ab-1', argv)
        for want in ('User=root', 'NoNewPrivileges=yes', 'PrivateTmp=yes', 'LimitCORE=0',
                     'LoadCredential=step:/run/om-admin/credential.sock', 'StateDirectory=om-govr/0123456789ab-1'):
            self.assertIn(want, props)
        self.assertNotIn('DynamicUser=yes', props)
        self.assertFalse([a for a in argv if a.startswith('--setenv') or a.startswith('-E')])
        self.assertEqual(argv[-6:], ['--', adm.PYTHON, '-I', str(adm.EXEC_BIN), 'op-0123456789ab', '1'])
        self.assertTrue(adm.GOVX_UNIT.fullmatch('om-govr-0123456789ab-1.service'))
        import om_context
        self.assertEqual(om_context.classify('0::/om-gov.slice/om-govr-0123456789ab-1.service', 1, 0),
                         'CE GOVERNED ROOT STEP — ROOT, ONE REQUESTED STEP')

    def test_profiles_without_a_launcher_are_refused(self):
        cap = caps.get('ce.projects')            # owner-confined: the broker front runs it
        with self.assertRaises(adm.Refusal):
            adm.launch_argv('op-0123456789ab', 1, cap, wait=False)

    def settled(self, result, service_result='success', cancel=False, *, capability='github.identity', cls=None, plan=None):
        self.set_up()
        cap_cls = caps.get(capability).cls if cls is None else cls
        record = {'capability': capability, 'class': cap_cls, 'args': {}, 'state': 'requested',
                  'steps': [{'n': 1, 'unit': 'u', 'credentials': [], 'state': 'starting'}]}
        if plan is not None:
            record['plan'] = plan
        op = self.store.create(record)
        for state in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=state: o.update(state=s))
        if cancel:
            self.store.update(op['id'], lambda o: o.update(state='cancel-requested'))
        root = self.tmp / 'private'
        folder = root / (op['id'][3:] + '-1')
        folder.mkdir(parents=True)
        if result is not None:
            (folder / 'result.json').write_text(json.dumps(result))
        out = self.admin.settle(op['id'], 1, service_result=service_result, state_root=root)
        self.assertFalse(folder.exists())
        return out

    def test_a_step_that_ends_mails_last_and_its_result_never_depends_on_the_mail(self):
        import om_monitor
        for fault in (None, OSError('Orca is down')):
            with self.subTest(fault=fault):
                order = []

                def mail(store, op):
                    order.append(('mail', op['state'], store.read(op['id'])['state']))
                    if fault:
                        raise fault
                with patch.object(om_monitor, 'mail_operation_end', side_effect=mail), \
                        patch.object(self.admin, 'start_waiting', side_effect=lambda: order.append('start waiting')):
                    out = self.settled({'ok': True, 'verdict': 'commented'}, capability='github.issue.comment')
                    self.assertEqual(out['state'], 'succeeded')
                    self.assertEqual(order, ['start waiting', ('mail', 'succeeded', 'succeeded')])
                    order.clear()
                    self.settled({'ok': True, 'verdict': 'commented'}, service_result='', capability='github.issue.comment')
                    self.assertEqual(order, ['start waiting'], 'an unknown end leaves the mail to Watch')

    def test_settle_records_what_the_executor_reported_and_unknown_when_it_reported_nothing(self):
        # Class O (github.identity): true success/definite failure/cancel stay intact; uncertainty settles failed.
        self.assertEqual(self.settled({'ok': True, 'verdict': f'acting as {adm.c.GITHUB_USER}'})['state'], 'succeeded')
        self.assertEqual(self.settled({'ok': False, 'verdict': 'refused', 'outcome': 'not-dispatched'})['state'], 'failed')
        signal_probe = self.settled(None, service_result='signal')
        self.assertEqual((signal_probe['state'], signal_probe['verdict'], signal_probe['steps'][-1]['state']),
                         ('failed', adm.READONLY_PROBE_VERDICT, 'failed'))
        timeout_probe = self.settled({'ok': True}, service_result='timeout')
        self.assertEqual((timeout_probe['state'], timeout_probe['verdict'], timeout_probe['steps'][-1]['state']),
                         ('failed', adm.READONLY_PROBE_VERDICT, 'failed'))
        self.assertEqual(self.settled({'ok': True}, cancel=True)['state'], 'completed-after-cancel')
        # Effectful row (class M): retains UNKNOWN on missing result or non-success service exit.
        self.assertEqual(self.settled({'ok': True, 'verdict': 'commented'}, capability='github.issue.comment')['state'], 'succeeded')
        self.assertEqual(self.settled({'ok': False, 'verdict': 'refused', 'outcome': 'not-dispatched'},
                                      capability='github.issue.comment')['state'], 'failed')
        self.assertEqual(self.settled(None, service_result='signal', capability='github.issue.comment')['state'], 'unknown')
        self.assertEqual(self.settled({'ok': True}, service_result='timeout', capability='github.issue.comment')['state'], 'unknown')
        self.assertEqual(self.settled({'ok': True}, cancel=True, capability='github.issue.comment')['state'], 'completed-after-cancel')

    def test_uncertain_readonly_probes_settle_failed_and_effectful_keep_unknown_contract(self):
        expected = 'read-only probe; no effect; retried by the next probe'
        self.assertEqual(adm.READONLY_PROBE_VERDICT, expected)
        for capability in ('edge.health', 'dev.host.check'):
            for result, svc in ((None, 'timeout'),
                                ({'ok': False, 'outcome': 'unknown', 'verdict': 'transport error'}, 'exit-code')):
                with self.subTest(capability=capability, svc=svc, has_result=result is not None):
                    out = self.settled(result, service_result=svc, capability=capability)
                    self.assertEqual(out['state'], 'failed')
                    self.assertEqual(out['verdict'], expected)
                    self.assertEqual(out['steps'][-1]['state'], 'failed')
        # Effectful operations under identical ambiguity remain unknown and keep their locks and readback contract.
        locks = {'locks': [f'github:{OS_REPO}']}
        for result, svc in ((None, 'timeout'),
                            ({'ok': False, 'outcome': 'unknown', 'verdict': 'transport error'}, 'exit-code')):
            with self.subTest(effectful='github.issue.comment', svc=svc, has_result=result is not None):
                out = self.settled(result, service_result=svc, capability='github.issue.comment', plan=locks)
                self.assertEqual(out['state'], 'unknown')
                self.assertEqual(out['steps'][-1]['state'], 'unknown')
                self.assertNotEqual(out['verdict'], expected)
                self.assertIn(out['id'], self.admin.blockers({'id': 'op-ffffffffffff', 'plan': locks}))
                with patch.object(families, 'readback', return_value=lambda _: None):
                    self.assertEqual(self.admin._readback(out)['state'], 'unknown')

    def test_reconcile_and_ended_settle_readonly_probe_unknowns_safely_and_idempotently(self):
        self.set_up()
        expected = 'read-only probe; no effect; retried by the next probe'
        # Prior local UNKNOWN read-only probes settle via reconcile without extra native reads and are idempotent.
        prior_ids = []
        for capability in ('edge.health', 'dev.host.check'):
            op = self.store.create({'capability': capability, 'class': 'O', 'args': {}, 'state': 'requested',
                                    'steps': [{'n': 1, 'unit': adm.GOVX + 'bbbbbbbbbbbb-1.service', 'state': 'unknown'}]})
            for s in ('planned', 'starting', 'running', 'unknown'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
            prior_ids.append(op['id'])
        # Running probe whose executor unit is gone settles directly; an active unit stays running.
        gone_probe = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                        'steps': [{'n': 1, 'unit': adm.GOVX + 'cccccccccccc-1.service', 'state': 'running'}]})
        active_probe = self.store.create({'capability': 'dev.host.check', 'class': 'O', 'args': {}, 'state': 'requested',
                                          'steps': [{'n': 1, 'unit': adm.GOVR + 'dddddddddddd-1.service', 'state': 'running'}]})
        for op in (gone_probe, active_probe):
            for s in ('planned', 'starting', 'running'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        # Classifier safety: unknown, internal, forged effectful class O, and inconsistent class M are not read-only probes.
        self.assertFalse(adm.is_readonly_probe({'capability': 'nonexistent.probe', 'class': 'O'}))
        self.assertFalse(adm.is_readonly_probe({'capability': 'admin.stop', 'class': 'O'}))
        self.assertFalse(adm.is_readonly_probe({'capability': 'github.issue.comment', 'class': 'O'}))
        self.assertFalse(adm.is_readonly_probe({'capability': 'edge.health', 'class': 'M'}))
        unsafe = []
        for capability, cls in (('dev.orca.maintain', 'O'), ('edge.health', 'M')):
            op = self.store.create({'capability': capability, 'class': cls, 'args': {}, 'state': 'requested',
                                    'steps': [{'n': 1, 'unit': adm.GOVX + 'eeeeeeeeeeee-1.service', 'state': 'unknown'}]})
            for s in ('planned', 'starting', 'running', 'unknown'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
            unsafe.append(op['id'])

        def unit_state(argv, timeout=20):
            unit = argv[2]
            if unit == adm.GOVR + 'dddddddddddd-1.service':
                return 0, 'ActiveState=active\nInvocationID=inv-1\n', ''
            return 0, 'ActiveState=inactive\nInvocationID=\n', ''

        remote_calls = []
        real_remote = self.admin.readback_remote

        def spy_remote(op_id, *, force=False):
            remote_calls.append(op_id)
            return real_remote(op_id, force=force)

        with patch.object(self.admin, 'readback_remote', side_effect=spy_remote), \
                patch.object(families, 'readback', return_value=None):
            settled = self.admin.reconcile(runner=unit_state)
        self.assertEqual(sorted(o['id'] for o in settled), sorted(prior_ids + [gone_probe['id']]))
        for op_id in prior_ids + [gone_probe['id']]:
            row = self.store.read(op_id)
            self.assertEqual((row['state'], row['verdict'], row['steps'][-1]['state']), ('failed', expected, 'failed'))
            self.assertNotIn(op_id, remote_calls)
        self.assertEqual(self.store.read(active_probe['id'])['state'], 'running')
        for op_id in unsafe:
            self.assertEqual(self.store.read(op_id)['state'], 'unknown')
        self.assertEqual(self.launches(), [])
        # Second reconcile is a clean idempotent no-op for the settled probes.
        with patch.object(families, 'readback', return_value=None):
            self.assertEqual(self.admin.reconcile(runner=unit_state), [])
        # Dead front on a read-only probe also settles failed with exact verdict.
        front_probe = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested', 'steps': []})
        for s in ('planned', 'starting', 'running'):
            self.store.update(front_probe['id'], lambda o, s=s: o.update(state=s))
        ended = self.admin.ended(front_probe['id'], 'timeout')
        self.assertEqual((ended['state'], ended['verdict']), ('failed', expected))
        # Foreign store handling stays intact even for open read-only probes.
        (self.tmp / 'anchor/instance').write_text('another\n')
        self.admin.reconcile(runner=unit_state)
        self.assertEqual(self.store.read(active_probe['id'])['state'], 'unknown')

    def test_readonly_probe_requires_explicit_record_class_o_in_reconcile(self):
        import om_admin_families as families
        self.set_up()
        # Missing, None, malformed, or conflicting class must not qualify as a read-only probe.
        self.assertFalse(adm.is_readonly_probe({'capability': 'edge.health'}))
        self.assertFalse(adm.is_readonly_probe({'capability': 'edge.health', 'class': None}))
        self.assertFalse(adm.is_readonly_probe({'capability': 'edge.health', 'class': ''}))
        self.assertFalse(adm.is_readonly_probe({'capability': 'edge.health', 'class': 1}))
        # Real reconcile fixture: historical edge.health records without stored class stay unknown.
        missing_unknown = self.store.create({
            'capability': 'edge.health', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '111111111111-1.service', 'state': 'unknown'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(missing_unknown['id'], lambda o, s=s: o.update(state=s))
        missing_gone = self.store.create({
            'capability': 'edge.health', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '222222222222-1.service', 'state': 'running'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(missing_gone['id'], lambda o, s=s: o.update(state=s))
        gone = lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', '')
        with patch.object(self.admin, 'readback_remote', return_value={'readback': 'not now'}), \
                patch.object(families, 'readback', return_value=None):
            self.admin.reconcile(runner=gone)
        row_unknown = self.store.read(missing_unknown['id'])
        row_gone = self.store.read(missing_gone['id'])
        self.assertEqual(row_unknown['state'], 'unknown')
        self.assertNotEqual(row_unknown.get('verdict'), adm.READONLY_PROBE_VERDICT)
        self.assertEqual(row_gone['state'], 'unknown')
        self.assertNotEqual(row_gone.get('verdict'), adm.READONLY_PROBE_VERDICT)

    def test_reconcile_mark_gone_preserves_newer_live_step_appended_during_unit_check(self):
        import om_admin_families as families
        self.set_up()
        unit1 = adm.GOVX + '333333333333-1.service'
        unit2 = adm.GOVX + '333333333333-2.service'
        op = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': unit1, 'state': 'running', 'invocation_id': 'inv-1'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        expected_after_append = []

        def racy_runner(argv, timeout=20):
            if argv[2] == unit1 and not expected_after_append:
                updated = self.store.update(op['id'], lambda o: o['steps'].append({
                    'n': 2, 'unit': unit2, 'state': 'running', 'invocation_id': 'inv-2',
                }))
                expected_after_append.append(updated)
            return 0, 'ActiveState=inactive\nInvocationID=inv-1\n', ''

        announced = []
        with patch.object(self.admin, 'announce', side_effect=lambda o: (announced.append(o['id']), o)[1]), \
                patch.object(families, 'readback', return_value=None):
            settled = self.admin.reconcile(runner=racy_runner)
        self.assertEqual(settled, [])
        self.assertEqual(announced, [])
        current = self.store.read(op['id'])
        self.assertEqual(current, expected_after_append[0])
        self.assertEqual(current['state'], 'running')
        self.assertEqual(len(current['steps']), 2)
        self.assertEqual((current['steps'][-1]['n'], current['steps'][-1]['unit'], current['steps'][-1]['state']),
                         (2, unit2, 'running'))

    def test_settle_readonly_guards_duplicate_and_stale_callbacks_and_preserves_evidence(self):
        self.set_up()
        expected_verdict = 'read-only probe; no effect; retried by the next probe'
        root = self.tmp / 'private'
        # 1. Repeated timeout callback on an already succeeded read-only probe leaves op, step, and evidence intact.
        op = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '444444444444-1.service', 'credentials': [], 'state': 'starting'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        folder = root / (op['id'][3:] + '-1')
        folder.mkdir(parents=True)
        good_result = {'ok': True, 'verdict': 'edge healthy', 'native': {'reachable': True}}
        (folder / 'result.json').write_text(json.dumps(good_result))
        first = self.admin.settle(op['id'], 1, service_result='success', state_root=root)
        self.assertEqual((first['state'], first['steps'][-1]['state']), ('succeeded', 'succeeded'))
        before = self.store.read(op['id'])
        before_result = self.admin.result(op['id'], 1)
        self.assertEqual(before_result, good_result)
        # Simulate duplicate timeout callback carrying conflicting result evidence.
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': False, 'verdict': 'stale overwrite'}))
        with patch.object(self.admin, 'announce', side_effect=AssertionError('late announce')) as _, \
                patch.object(self.admin, 'start_waiting', side_effect=AssertionError('late start_waiting')) as _:
            dup = self.admin.settle(op['id'], 1, service_result='timeout', state_root=root)
        self.assertEqual(dup, before)
        self.assertEqual(self.store.read(op['id']), before)
        self.assertEqual(self.admin.result(op['id'], 1), before_result)
        # 2. Stale callback for step 1 while newer live step 2 is running leaves op, steps, and step 1 evidence intact.
        live = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [
                {'n': 1, 'unit': adm.GOVX + '555555555555-1.service', 'credentials': [], 'state': 'succeeded',
                 'settled_at': '2026-11-27T00:00:00+00:00', 'service_result': 'success'},
                {'n': 2, 'unit': adm.GOVX + '555555555555-2.service', 'credentials': [], 'state': 'running'},
            ],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(live['id'], lambda o, s=s: o.update(state=s))
        step1_result = {'ok': True, 'verdict': 'probe step 1 ok'}
        self.admin._store_result(live['id'], 1, step1_result)
        before_live = self.store.read(live['id'])
        stale_folder = root / (live['id'][3:] + '-1')
        stale_folder.mkdir(parents=True)
        (stale_folder / 'result.json').write_text(json.dumps({'ok': False, 'verdict': 'stale step 1'}))
        with patch.object(self.admin, 'announce', side_effect=AssertionError('stale announce')) as _, \
                patch.object(self.admin, 'start_waiting', side_effect=AssertionError('stale start_waiting')) as _:
            stale = self.admin.settle(live['id'], 1, service_result='timeout', state_root=root)
        self.assertEqual(stale, before_live)
        self.assertEqual(self.store.read(live['id']), before_live)
        self.assertEqual(self.admin.result(live['id'], 1), step1_result)
        # 3. Current live step 2 uncertainty settles failed with the exact requested reason, keeping step 1 result intact.
        step2_folder = root / (live['id'][3:] + '-2')
        step2_folder.mkdir(parents=True)
        final = self.admin.settle(live['id'], 2, service_result='timeout', state_root=root)
        self.assertEqual((final['state'], final['verdict'], final['steps'][-1]['state']),
                         ('failed', expected_verdict, 'failed'))
        self.assertEqual(final['steps'][0]['state'], 'succeeded')
        self.assertEqual(self.admin.result(live['id'], 1), step1_result)

    def test_settle_readonly_refuses_replacement_step_under_same_ordinal_before_lock(self):
        self.set_up()
        root = self.tmp / 'private'
        variants = (
            ('unit', {'unit': adm.GOVX + '999999999999-1.service'}),
            ('invocation_id', {'invocation_id': 'inv-new'}),
            ('started_at', {'started_at': '2026-11-27T00:05:00+00:00'}),
        )
        for field, replacement in variants:
            with self.subTest(changed=field):
                orig_step = {
                    'n': 1, 'unit': adm.GOVX + '666666666666-1.service', 'credentials': [],
                    'state': 'running', 'invocation_id': 'inv-old', 'started_at': '2026-11-27T00:00:00+00:00',
                }
                op = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                        'steps': [dict(orig_step)]})
                for s in ('planned', 'starting', 'running'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                prior_result = {'ok': True, 'verdict': 'prior result evidence'}
                self.admin._store_result(op['id'], 1, prior_result)
                folder = root / (op['id'][3:] + '-1')
                folder.mkdir(parents=True, exist_ok=True)
                (folder / 'result.json').write_text(json.dumps({'ok': False, 'verdict': 'stale timeout'}))

                replaced = []
                real_lock = self.store.lock

                @contextlib.contextmanager
                def racing_lock(*args, **kwargs):
                    if not replaced:
                        def swap(o):
                            o['steps'][0].update(replacement)
                        with real_lock():
                            cur = self.store.read(op['id'])
                            swap(cur)
                            cur['updated_at'] = '2026-11-27T00:05:01+00:00'
                            st.write_atomic(self.store.path_of(op['id']), st.canonical(cur))
                            replaced.append(cur)
                    with real_lock(*args, **kwargs):
                        yield

                with patch.object(self.store, 'lock', side_effect=racing_lock), \
                        patch.object(self.store, 'publish', side_effect=AssertionError('stale publish')), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('stale announce')), \
                        patch.object(self.admin, 'start_waiting', side_effect=AssertionError('stale start_waiting')):
                    out = self.admin.settle(op['id'], 1, service_result='timeout', state_root=root)

                self.assertEqual(len(replaced), 1)
                self.assertEqual(out, replaced[0])
                self.assertEqual(self.store.read(op['id']), replaced[0])
                self.assertEqual(self.store.read(op['id'])['updated_at'], '2026-11-27T00:05:01+00:00')
                self.assertEqual(self.admin.result(op['id'], 1), prior_result)
                self.assertTrue(folder.is_dir())

    def test_reconcile_rebooted_no_step_front_preserves_fresh_executor_and_settles_old_boot(self):
        import om_admin_families as families
        self.set_up()
        with patch.object(st, 'boot_id', return_value='boot-0'):
            raced = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                       'steps': []})
            old_readonly = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                              'steps': []})
            old_effectful = self.store.create({'capability': 'github.issue.comment', 'class': 'W', 'args': {},
                                               'state': 'requested', 'steps': []})
            for op in (raced, old_readonly, old_effectful):
                for s in ('planned', 'starting', 'running'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))

        appended = []
        real_lock = self.store.lock
        fresh_step = {'n': 1, 'unit': adm.GOVX + '777777777777-1.service', 'state': 'running',
                      'invocation_id': 'inv-fresh', 'started_at': '2026-11-27T01:00:00+00:00'}

        @contextlib.contextmanager
        def race_before_raced_lock(*args, **kwargs):
            if not appended:
                with real_lock():
                    cur = self.store.read(raced['id'])
                    cur['steps'].append(dict(fresh_step))
                    cur['updated_at'] = '2026-11-27T01:00:01+00:00'
                    st.write_atomic(self.store.path_of(raced['id']), st.canonical(cur))
                    appended.append(cur)
            with real_lock(*args, **kwargs):
                yield

        published = []
        real_publish = self.store.publish
        announced = []
        remote_calls = []

        def spy_publish(**kwargs):
            published.append(self.store.read(raced['id'])['updated_at'])
            return real_publish(**kwargs)

        with patch.object(self.store, 'lock', side_effect=race_before_raced_lock), \
                patch.object(self.store, 'publish', side_effect=spy_publish), \
                patch.object(self.admin, 'announce', side_effect=lambda o: (announced.append(o['id']), o)[1]), \
                patch.object(self.admin, 'readback_remote',
                             side_effect=lambda op_id, **kw: (remote_calls.append(op_id), {'readback': 'not now'})[1]), \
                patch.object(families, 'readback', return_value=None):
            settled = self.admin.reconcile(runner=lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', ''))

        self.assertEqual(len(appended), 1)
        # Raced probe with fresh current-boot executor stays untouched and unannounced.
        raced_now = self.store.read(raced['id'])
        self.assertEqual(raced_now, appended[0])
        self.assertEqual(raced_now['state'], 'running')
        self.assertEqual(raced_now['updated_at'], '2026-11-27T01:00:01+00:00')
        self.assertEqual(raced_now['steps'], [fresh_step])
        self.assertNotIn(raced['id'], [o['id'] for o in settled])
        self.assertNotIn(raced['id'], announced)
        self.assertNotIn(raced['id'], remote_calls)
        # Normal old-boot read-only probe settles failed; effectful old-boot front stays unknown.
        self.assertEqual((self.store.read(old_readonly['id'])['state'],
                          self.store.read(old_readonly['id'])['verdict']),
                         ('failed', adm.READONLY_PROBE_VERDICT))
        self.assertEqual((self.store.read(old_effectful['id'])['state'],
                          self.store.read(old_effectful['id'])['verdict']),
                         ('unknown', 'its front ended with a reboot'))
        self.assertEqual(sorted(o['id'] for o in settled), sorted([old_readonly['id'], old_effectful['id']]))
        # Publish happened only for the two genuinely settled operations, never for the stale raced one.
        self.assertEqual(len(published), 2)

    def test_reconcile_readonly_unknown_guards_races_active_readback_duplicates_and_settles_historical(self):
        import om_admin_families as families
        self.set_up()
        # 1. Historical already-recorded unknown step WITH settled_at legitimately auto-fails with exact verdict.
        hist_unit = adm.GOVX + '811111111111-1.service'
        historical = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': hist_unit, 'state': 'unknown', 'invocation_id': 'inv-hist',
                       'started_at': '2026-11-26T00:00:00+00:00', 'settled_at': '2026-11-26T00:01:00+00:00',
                       'service_result': 'timeout'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(historical['id'], lambda o, s=s: o.update(state=s))

        # 2. Unknown read-only probe with a still-active readback step is preserved untouched.
        rb_unit = adm.GOVX + '822222222222-2.service'
        active_rb = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [
                {'n': 1, 'unit': adm.GOVX + '822222222222-1.service', 'state': 'unknown',
                 'settled_at': '2026-11-26T00:01:00+00:00'},
                {'n': 2, 'kind': 'readback', 'unit': rb_unit, 'state': 'running',
                 'started_at': '2026-11-27T00:00:00+00:00'},
            ],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(active_rb['id'], lambda o, s=s: o.update(state=s))
        active_rb_before = self.store.read(active_rb['id'])

        # 3. Unknown read-only probe where a new step is appended concurrently during unit check.
        append_unit = adm.GOVX + '833333333333-1.service'
        raced_append = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': append_unit, 'state': 'unknown', 'invocation_id': 'inv-a1',
                       'started_at': '2026-11-26T00:00:00+00:00'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(raced_append['id'], lambda o, s=s: o.update(state=s))

        # 4. Unknown read-only probe whose step is replaced under same ordinal concurrently during unit check.
        replace_unit = adm.GOVX + '844444444444-1.service'
        raced_replace = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': replace_unit, 'state': 'unknown', 'invocation_id': 'inv-r1',
                       'started_at': '2026-11-26T00:00:00+00:00'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(raced_replace['id'], lambda o, s=s: o.update(state=s))

        # 5. Duplicate scan / concurrent terminal settlement before lock is a zero-write no-op.
        dup_unit = adm.GOVX + '855555555555-1.service'
        raced_dup = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': dup_unit, 'state': 'unknown', 'invocation_id': 'inv-d1',
                       'started_at': '2026-11-26T00:00:00+00:00'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(raced_dup['id'], lambda o, s=s: o.update(state=s))

        snapshots = {}

        def racy_runner(argv, timeout=20):
            unit = argv[2]
            if unit == append_unit and 'append' not in snapshots:
                cur = self.store.read(raced_append['id'])
                cur['steps'].append({'n': 2, 'kind': 'readback', 'unit': adm.GOVX + '833333333333-2.service',
                                     'state': 'running', 'started_at': '2026-11-27T02:00:00+00:00'})
                cur['updated_at'] = '2026-11-27T02:00:01+00:00'
                st.write_atomic(self.store.path_of(raced_append['id']), st.canonical(cur))
                snapshots['append'] = cur
            elif unit == replace_unit and 'replace' not in snapshots:
                cur = self.store.read(raced_replace['id'])
                cur['steps'][0].update(invocation_id='inv-r2', started_at='2026-11-27T02:01:00+00:00',
                                       state='running', settled_at=None)
                cur['updated_at'] = '2026-11-27T02:01:01+00:00'
                st.write_atomic(self.store.path_of(raced_replace['id']), st.canonical(cur))
                snapshots['replace'] = cur
            elif unit == dup_unit and 'dup' not in snapshots:
                cur = self.store.read(raced_dup['id'])
                cur['state'] = 'succeeded'
                cur['verdict'] = 'settled concurrently'
                cur['steps'][0]['state'] = 'succeeded'
                cur['updated_at'] = '2026-11-27T02:02:01+00:00'
                st.write_atomic(self.store.path_of(raced_dup['id']), st.canonical(cur))
                snapshots['dup'] = cur
            inv = {append_unit: 'inv-a1', replace_unit: 'inv-r1', dup_unit: 'inv-d1'}.get(unit, '')
            return 0, 'ActiveState=inactive\nInvocationID=' + inv + '\n', ''

        published = []
        real_publish = self.store.publish
        announced = []
        remote_calls = []

        def spy_publish(**kwargs):
            published.append(True)
            return real_publish(**kwargs)

        with patch.object(self.store, 'publish', side_effect=spy_publish), \
                patch.object(self.admin, 'announce', side_effect=lambda o: (announced.append(o['id']), o)[1]), \
                patch.object(self.admin, 'readback_remote',
                             side_effect=lambda op_id, **kw: (remote_calls.append(op_id), {'readback': 'not now'})[1]), \
                patch.object(families, 'readback', return_value=None):
            settled = self.admin.reconcile(runner=racy_runner)

        # Only the true-positive historical probe settled, published, and announced.
        self.assertEqual([o['id'] for o in settled], [historical['id']])
        self.assertEqual(announced, [historical['id']])
        self.assertEqual(len(published), 1)
        self.assertEqual(remote_calls, [])
        hist_now = self.store.read(historical['id'])
        self.assertEqual((hist_now['state'], hist_now['verdict'], hist_now['steps'][-1]['state']),
                         ('failed', adm.READONLY_PROBE_VERDICT, 'failed'))
        # Every stale/active/duplicate record stayed byte-for-byte unchanged including updated_at.
        self.assertEqual(self.store.read(active_rb['id']), active_rb_before)
        self.assertEqual(self.store.read(raced_append['id']), snapshots['append'])
        self.assertEqual(self.store.read(raced_replace['id']), snapshots['replace'])
        self.assertEqual(self.store.read(raced_dup['id']), snapshots['dup'])

    def test_settle_readback_guards_terminal_and_replaced_steps_and_preserves_valid_readback(self):
        self.set_up()
        root = self.tmp / 'private'

        # 1. Already-terminal operation receiving a late readback callback with result.json present:
        # zero write to result bytes, op record, updated_at, publish, announce, start_waiting, or folder cleanup.
        term_step = {
            'n': 2, 'kind': 'readback', 'unit': adm.GOVX + '911111111111-2.service',
            'state': 'running', 'invocation_id': 'inv-term', 'started_at': '2026-11-27T00:00:00+00:00',
        }
        term_op = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '911111111111-1.service', 'state': 'unknown'}, dict(term_step)],
        })
        for s in ('planned', 'starting', 'running', 'unknown', 'succeeded'):
            self.store.update(term_op['id'], lambda o, s=s: o.update(state=s, verdict='already settled'))
        prior_term_result = {'ok': True, 'data': {'outcome': 'succeeded', 'proof': 'original'}}
        self.admin._store_result(term_op['id'], 2, prior_term_result)
        term_result_path = self.store.ops / (term_op['id'] + '.result.2.json')
        term_result_bytes = term_result_path.read_bytes()
        term_before = self.store.read(term_op['id'])
        term_folder = root / (term_op['id'][3:] + '-2')
        term_folder.mkdir(parents=True, exist_ok=True)
        (term_folder / 'result.json').write_text(json.dumps({'ok': True, 'data': {'outcome': 'failed'}}))
        with patch.object(self.store, 'publish', side_effect=AssertionError('stale terminal publish')), \
                patch.object(self.admin, 'announce', side_effect=AssertionError('stale terminal announce')), \
                patch.object(self.admin, 'start_waiting', side_effect=AssertionError('stale terminal start_waiting')):
            out = self.admin.settle(term_op['id'], 2, service_result='success', state_root=root)
        self.assertEqual(out, term_before)
        self.assertEqual(self.store.read(term_op['id']), term_before)
        self.assertEqual(self.store.read(term_op['id'])['updated_at'], term_before['updated_at'])
        self.assertEqual(term_result_path.read_bytes(), term_result_bytes)
        self.assertTrue(term_folder.is_dir())

        # 2. Newer step appended or same-ordinal step replaced before lock during readback settle with result present.
        for mode in ('newer_step', 'replaced_step', 'raced_terminal'):
            with self.subTest(race=mode):
                rb_step = {
                    'n': 2, 'kind': 'readback', 'unit': adm.GOVX + '922222222222-2.service',
                    'state': 'running', 'invocation_id': 'inv-old', 'started_at': '2026-11-27T00:00:00+00:00',
                }
                op = self.store.create({
                    'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '922222222222-1.service', 'state': 'unknown'}, dict(rb_step)],
                })
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                prior_result = {'ok': True, 'data': {'outcome': 'succeeded', 'marker': 'keep-' + mode}}
                self.admin._store_result(op['id'], 2, prior_result)
                result_path = self.store.ops / (op['id'] + '.result.2.json')
                orig_bytes = result_path.read_bytes()
                folder = root / (op['id'][3:] + '-2')
                folder.mkdir(parents=True, exist_ok=True)
                (folder / 'result.json').write_text(json.dumps({'ok': True, 'data': {'outcome': 'failed'}}))

                raced = []
                real_lock = self.store.lock

                @contextlib.contextmanager
                def racing_lock(*args, **kwargs):
                    if not raced:
                        with real_lock():
                            cur = self.store.read(op['id'])
                            if mode == 'newer_step':
                                cur['steps'].append({
                                    'n': 3, 'kind': 'readback', 'unit': adm.GOVX + '922222222222-3.service',
                                    'state': 'running', 'invocation_id': 'inv-new',
                                    'started_at': '2026-11-27T00:05:00+00:00',
                                })
                            elif mode == 'replaced_step':
                                cur['steps'][-1].update(invocation_id='inv-new', started_at='2026-11-27T00:05:00+00:00')
                            else:
                                cur['state'] = 'succeeded'
                                cur['verdict'] = 'settled concurrently'
                                cur['steps'][-1]['state'] = 'succeeded'
                                cur['steps'][-1]['settled_at'] = '2026-11-27T00:05:00+00:00'
                            cur['updated_at'] = '2026-11-27T00:05:01+00:00'
                            st.write_atomic(self.store.path_of(op['id']), st.canonical(cur))
                            raced.append(cur)
                    with real_lock(*args, **kwargs):
                        yield

                with patch.object(self.store, 'lock', side_effect=racing_lock), \
                        patch.object(self.store, 'publish', side_effect=AssertionError('stale readback publish')), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('stale readback announce')), \
                        patch.object(self.admin, 'start_waiting', side_effect=AssertionError('stale readback start_waiting')):
                    out = self.admin.settle(op['id'], 2, service_result='success', state_root=root)

                self.assertEqual(len(raced), 1)
                self.assertEqual(out, raced[0])
                self.assertEqual(self.store.read(op['id']), raced[0])
                self.assertEqual(self.store.read(op['id'])['updated_at'], '2026-11-27T00:05:01+00:00')
                self.assertEqual(result_path.read_bytes(), orig_bytes)
                self.assertTrue(folder.is_dir())

        # 3. Normal definite readback success/failure, and inconclusive effectful UNKNOWN remain intact.
        for outcome_val, expected_state in (('succeeded', 'succeeded'), ('failed', 'failed'), (None, 'unknown')):
            with self.subTest(normal_outcome=outcome_val):
                op = self.store.create({
                    'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
                    'steps': [
                        {'n': 1, 'unit': adm.GOVX + '933333333333-1.service', 'state': 'unknown'},
                        {'n': 2, 'kind': 'readback', 'unit': adm.GOVX + '933333333333-2.service',
                         'state': 'running', 'invocation_id': 'inv-ok', 'started_at': '2026-11-27T00:10:00+00:00'},
                    ],
                })
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                folder = root / (op['id'][3:] + '-2')
                folder.mkdir(parents=True, exist_ok=True)
                payload = {'ok': True, 'data': {'outcome': outcome_val}}
                (folder / 'result.json').write_text(json.dumps(payload))
                out = self.admin.settle(op['id'], 2, service_result='success', state_root=root)
                self.assertEqual(out['state'], expected_state)
                self.assertEqual(out['steps'][-1]['state'], 'succeeded')
                self.assertEqual(self.admin.result(op['id'], 2), payload)
                self.assertFalse(folder.exists())

    def test_reconcile_unit_liveness_requires_exact_inactive_or_failed_and_historical_skips_unit_check(self):
        import om_admin_families as families
        self.set_up()

        # 1. For verified read-only class O, non-zero exit, empty output, malformed output, unfamiliar ActiveState,
        # active state, and InvocationID mismatch/absence must NOT treat a unit as gone in either reconcile
        # (running step) or _settle_readonly_unknown_locked (open unknown step).
        ambiguous_cases = (
            ('nonzero_exit', (1, '', 'Failed to connect to bus')),
            ('nonzero_with_inactive', (1, 'ActiveState=inactive\nInvocationID=inv-live\n', 'err')),
            ('empty_output', (0, '', '')),
            ('malformed_output', (0, 'not-a-property\nActiveState\n', '')),
            ('malformed_with_inactive', (0, 'not-a-property\nActiveState=inactive\nInvocationID=inv-live\n', '')),
            ('malformed_property_with_equals', (0, 'not a valid property=x\nActiveState=inactive\nInvocationID=inv-live\n', '')),
            ('malformed_property_with_equals_empty_inv', (0, 'not a valid property=x\nActiveState=inactive\nInvocationID=\n', '')),
            ('duplicate_contradictory_active', (0, 'ActiveState=active\nActiveState=inactive\nInvocationID=inv-live\n', '')),
            ('duplicate_active_state', (0, 'ActiveState=inactive\nActiveState=failed\nInvocationID=inv-live\n', '')),
            ('duplicate_contradictory_invocation', (0, 'ActiveState=inactive\nInvocationID=inv-other\nInvocationID=inv-live\n', '')),
            ('duplicate_empty_then_matching_invocation', (0, 'ActiveState=inactive\nInvocationID=\nInvocationID=inv-live\n', '')),
            ('unfamiliar_state', (0, 'ActiveState=maintenance\nInvocationID=inv-live\n', '')),
            ('active_state', (0, 'ActiveState=active\nInvocationID=inv-live\n', '')),
            ('mismatched_invocation', (0, 'ActiveState=failed\nInvocationID=inv-other\n', '')),
            ('empty_invocation_inactive', (0, 'ActiveState=inactive\nInvocationID=\n', '')),
            ('missing_invocation_inactive', (0, 'ActiveState=inactive\n', '')),
            ('empty_invocation_failed', (0, 'ActiveState=failed\nInvocationID=\n', '')),
        )
        for label, reply in ambiguous_cases:
            with self.subTest(case=label):
                ro_run = self.store.create({
                    'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '711111111111-1.service',
                               'state': 'running', 'invocation_id': 'inv-live'}],
                })
                ro_open_unk = self.store.create({
                    'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '722222222222-1.service',
                               'state': 'unknown', 'invocation_id': 'inv-live'}],
                })
                for s in ('planned', 'starting', 'running'):
                    self.store.update(ro_run['id'], lambda o, s=s: o.update(state=s))
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(ro_open_unk['id'], lambda o, s=s: o.update(state=s))

                before = {op['id']: self.store.read(op['id']) for op in (ro_run, ro_open_unk)}
                with patch.object(self.store, 'publish', side_effect=AssertionError('ambiguous publish ' + label)), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('ambiguous announce ' + label)), \
                        patch.object(self.admin, 'readback_remote', return_value={'readback': 'not now'}), \
                        patch.object(families, 'readback', return_value=None):
                    settled = self.admin.reconcile(runner=lambda argv, timeout=20, r=reply: r)
                self.assertEqual(settled, [])
                for op_id, snap in before.items():
                    self.assertEqual(self.store.read(op_id), snap)
                for op in (ro_run, ro_open_unk):
                    self.store.path_of(op['id']).unlink()

        # 1a. Effectful operations retain liveness semantics: active units stay running, while ended units
        # with absent or empty InvocationID still transition to UNKNOWN (never auto-failed).
        eff_active = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '731111111111-1.service',
                       'state': 'running', 'invocation_id': 'inv-eff-live'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(eff_active['id'], lambda o, s=s: o.update(state=s))
        eff_active_before = self.store.read(eff_active['id'])
        with patch.object(self.store, 'publish', side_effect=AssertionError('active eff publish')), \
                patch.object(self.admin, 'announce', side_effect=AssertionError('active eff announce')):
            settled = self.admin.reconcile(runner=lambda argv, timeout=20: (0, 'ActiveState=active\nInvocationID=inv-eff-live\n', ''))
        self.assertEqual(settled, [])
        self.assertEqual(self.store.read(eff_active['id']), eff_active_before)
        self.store.path_of(eff_active['id']).unlink()

        for label, reply in (
            ('eff_absent_invocation', (0, 'ActiveState=inactive\n', '')),
            ('eff_empty_invocation', (0, 'ActiveState=inactive\nInvocationID=\n', '')),
        ):
            with self.subTest(case=label):
                eff_gone = self.store.create({
                    'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '732222222222-1.service',
                               'state': 'running', 'invocation_id': 'inv-eff-gone'}],
                })
                for s in ('planned', 'starting', 'running'):
                    self.store.update(eff_gone['id'], lambda o, s=s: o.update(state=s))
                with patch.object(self.admin, 'readback_remote', return_value={'readback': 'not now'}), \
                        patch.object(families, 'readback', return_value=None):
                    settled = self.admin.reconcile(runner=lambda argv, timeout=20, r=reply: r)
                self.assertEqual([o['id'] for o in settled], [eff_gone['id']])
                row = self.store.read(eff_gone['id'])
                self.assertEqual(row['state'], 'unknown')
                self.assertEqual(row['verdict'], 'the executor unit is gone without a settled result')
                self.store.path_of(eff_gone['id']).unlink()

        # Reclassification race: if an op read as effectful becomes read-only class O before the lock,
        # effectful liveness without InvocationID proof must not auto-fail or mutate it.
        reclass_op = self.store.create({
            'capability': 'edge.health', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '733333333333-1.service',
                       'state': 'running', 'invocation_id': 'inv-reclass'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(reclass_op['id'], lambda o, s=s: o.update(state=s))
        reclass_snap = []

        def reclass_runner(argv, timeout=20):
            cur = self.store.read(reclass_op['id'])
            cur['class'] = 'O'
            st.write_atomic(self.store.path_of(reclass_op['id']), st.canonical(cur))
            reclass_snap.append(cur)
            return 0, 'ActiveState=inactive\n', ''

        with patch.object(self.store, 'publish', side_effect=AssertionError('reclass publish')), \
                patch.object(self.admin, 'announce', side_effect=AssertionError('reclass announce')), \
                patch.object(self.admin, 'start_waiting', side_effect=AssertionError('reclass start_waiting')):
            settled = self.admin.reconcile(runner=reclass_runner)
        self.assertEqual(settled, [])
        self.assertEqual(self.store.read(reclass_op['id']), reclass_snap[0])
        self.store.path_of(reclass_op['id']).unlink()

        # 1b. Legacy no-invocation records (running and open-UNKNOWN) must also reject malformed property lines
        # such as 'not a valid property=x' even when accompanied by ActiveState=inactive and InvocationID=.
        legacy_malformed_cases = (
            ('legacy_malformed_with_equals', (0, 'not a valid property=x\nActiveState=inactive\nInvocationID=\n', '')),
            ('legacy_unexpected_key', (0, 'SubState=dead\nActiveState=inactive\nInvocationID=\n', '')),
        )
        for label, reply in legacy_malformed_cases:
            with self.subTest(case=label):
                legacy_run = self.store.create({
                    'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '734444444444-1.service', 'state': 'running'}],
                })
                legacy_open_unk = self.store.create({
                    'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '735555555555-1.service', 'state': 'unknown'}],
                })
                for s in ('planned', 'starting', 'running'):
                    self.store.update(legacy_run['id'], lambda o, s=s: o.update(state=s))
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(legacy_open_unk['id'], lambda o, s=s: o.update(state=s))

                before = {op['id']: self.store.read(op['id']) for op in (legacy_run, legacy_open_unk)}
                with patch.object(self.store, 'publish', side_effect=AssertionError('legacy malformed publish ' + label)), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('legacy malformed announce ' + label)), \
                        patch.object(self.admin, 'start_waiting', side_effect=AssertionError('legacy malformed start_waiting ' + label)), \
                        patch.object(self.admin, 'readback_remote', return_value={'readback': 'not now'}), \
                        patch.object(families, 'readback', return_value=None):
                    settled = self.admin.reconcile(runner=lambda argv, timeout=20, r=reply: r)
                self.assertEqual(settled, [])
                for op_id, snap in before.items():
                    self.assertEqual(self.store.read(op_id), snap)
                for op in (legacy_run, legacy_open_unk):
                    self.store.path_of(op['id']).unlink()

        # 1c. A present latest step of an open UNKNOWN class-O probe without usable unit evidence must stay
        # UNKNOWN regardless of its state (including state='unknown' with a recorded invocation_id), with no
        # runner call, no step/op mutation, no notice, and no waiting launch.
        missing_unit_cases = (
            ('missing_unit_unknown_with_inv', {'n': 1, 'state': 'unknown', 'invocation_id': 'inv-missing-unit'}),
            ('empty_unit_unknown_with_inv', {'n': 1, 'unit': '', 'state': 'unknown', 'invocation_id': 'inv-empty-unit'}),
            ('blank_unit_unknown_with_inv', {'n': 1, 'unit': '   ', 'state': 'unknown', 'invocation_id': 'inv-blank-unit'}),
        )
        for label, bad_step in missing_unit_cases:
            with self.subTest(case=label):
                op = self.store.create({
                    'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                    'steps': [dict(bad_step)],
                })
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                before = self.store.read(op['id'])
                with patch.object(self.store, 'publish', side_effect=AssertionError('unusable unit publish ' + label)), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('unusable unit announce ' + label)), \
                        patch.object(self.admin, 'start_waiting', side_effect=AssertionError('unusable unit start_waiting ' + label)), \
                        patch.object(self.admin, 'readback_remote', return_value={'readback': 'not now'}), \
                        patch.object(families, 'readback', return_value=None):
                    settled = self.admin.reconcile(
                        runner=lambda argv, timeout=20, lbl=label: (_ for _ in ()).throw(
                            AssertionError('unexpected runner call ' + lbl)))
                self.assertEqual(settled, [])
                self.assertEqual(self.store.read(op['id']), before)
                self.store.path_of(op['id']).unlink()

        # 2. Genuine inactive and genuine failed with matching invocation settle read-only probes as failed
        # and leave actual ended effectful mutations as UNKNOWN; historical settled read-only UNKNOWN needs no
        # local unit check, no network readback, and no native result readback.
        hist_unit = adm.GOVX + '744444444444-1.service'
        historical = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': hist_unit, 'state': 'unknown', 'invocation_id': 'inv-hist',
                       'started_at': '2026-11-26T00:00:00+00:00', 'settled_at': '2026-11-26T00:01:00+00:00',
                       'service_result': 'timeout'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(historical['id'], lambda o, s=s: o.update(state=s))

        ro_no_steps = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested', 'steps': [],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(ro_no_steps['id'], lambda o, s=s: o.update(state=s))

        ro_inactive = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '755555555555-1.service',
                       'state': 'running', 'invocation_id': 'inv-inact'}],
        })
        ro_failed = self.store.create({
            'capability': 'dev.host.check', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVR + '766666666666-1.service',
                       'state': 'running', 'invocation_id': 'inv-fail'}],
        })
        ro_open_unk_match = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '767777777777-1.service',
                       'state': 'unknown', 'invocation_id': 'inv-open-unk'}],
        })
        ro_legacy_no_id = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '768888888888-1.service', 'state': 'running'}],
        })
        ro_legacy_unk_no_id = self.store.create({
            'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '769999999999-1.service', 'state': 'unknown'}],
        })
        eff_ended = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '777777777777-1.service',
                       'state': 'running', 'invocation_id': 'inv-eff'}],
        })
        for op in (ro_inactive, ro_failed, ro_legacy_no_id, eff_ended):
            for s in ('planned', 'starting', 'running'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        for op in (ro_open_unk_match, ro_legacy_unk_no_id):
            for s in ('planned', 'starting', 'running', 'unknown'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))

        queried_units = []

        def exact_runner(argv, timeout=20):
            unit = argv[2]
            queried_units.append(unit)
            if unit == hist_unit:
                raise AssertionError('historical settled read-only probe should not require local unit check')
            if unit.endswith('755555555555-1.service'):
                return 0, 'ActiveState=inactive\nInvocationID=inv-inact\n', ''
            if unit.endswith('766666666666-1.service'):
                return 0, 'ActiveState=failed\nInvocationID=inv-fail\n', ''
            if unit.endswith('767777777777-1.service'):
                return 0, 'ActiveState=inactive\nInvocationID=inv-open-unk\n', ''
            if unit.endswith('777777777777-1.service'):
                return 0, 'ActiveState=inactive\nInvocationID=inv-eff\n', ''
            return 0, 'ActiveState=inactive\nInvocationID=\n', ''

        remote_calls = []
        native_calls = []
        with patch.object(self.admin, 'readback_remote',
                          side_effect=lambda op_id, **kw: (remote_calls.append(op_id), {'readback': 'not now'})[1]), \
                patch.object(families, 'readback',
                             side_effect=lambda cap_id: (native_calls.append(cap_id), None)[1]):
            settled = self.admin.reconcile(runner=exact_runner)

        self.assertNotIn(hist_unit, queried_units)
        self.assertNotIn(historical['id'], remote_calls)
        self.assertNotIn('edge.health', native_calls)
        self.assertNotIn('dev.host.check', native_calls)
        self.assertEqual(sorted(o['id'] for o in settled),
                         sorted([historical['id'], ro_no_steps['id'], ro_inactive['id'], ro_failed['id'],
                                 ro_open_unk_match['id'], ro_legacy_no_id['id'], ro_legacy_unk_no_id['id'],
                                 eff_ended['id']]))
        for op in (historical, ro_inactive, ro_failed, ro_open_unk_match, ro_legacy_no_id, ro_legacy_unk_no_id):
            row = self.store.read(op['id'])
            self.assertEqual((row['state'], row['verdict'], row['steps'][-1]['state']),
                             ('failed', adm.READONLY_PROBE_VERDICT, 'failed'))
        no_steps_row = self.store.read(ro_no_steps['id'])
        self.assertEqual((no_steps_row['state'], no_steps_row['verdict'], no_steps_row['steps']),
                         ('failed', adm.READONLY_PROBE_VERDICT, []))
        eff_row = self.store.read(eff_ended['id'])
        self.assertEqual(eff_row['state'], 'unknown')
        self.assertEqual(eff_row['verdict'], 'the executor unit is gone without a settled result')

    def test_ended_guards_replacement_front_concurrent_terminal_and_reserved_planned_races(self):
        import om_admin_families as families
        self.set_up()

        # 1. Replacement front or concurrent terminal settlement between initial read and lock:
        # zero write, zero publish, zero announce, zero start_waiting, zero _readback.
        race_cases = (
            ('replacement_front_claim', lambda cur: cur.update(front_claimed=True)),
            ('replacement_work', lambda cur: cur.update(work={'front': 'newer'})),
            ('replacement_step', lambda cur: cur['steps'].append({
                'n': 1, 'unit': adm.GOVX + '988888888888-1.service', 'state': 'running',
            })),
            ('changed_args', lambda cur: cur.update(args={'probe': 'changed'})),
            ('changed_store_instance', lambda cur: cur.update(store_instance='other-store-instance')),
            ('changed_updated_at', lambda cur: None),
            ('changed_reservation', lambda cur: cur.update(reserved='gen-2')),
            ('concurrent_terminal', lambda cur: cur.update(state='succeeded', verdict='done concurrently')),
        )
        for label, mutate_race in race_cases:
            with self.subTest(race=label):
                op = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                        'steps': []})
                for s in ('planned', 'starting', 'running'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                raced = []
                real_lock = self.store.lock

                @contextlib.contextmanager
                def racing_lock(*args, **kwargs):
                    if not raced:
                        with real_lock():
                            cur = self.store.read(op['id'])
                            mutate_race(cur)
                            cur['updated_at'] = '2026-11-27T03:00:01+00:00'
                            st.write_atomic(self.store.path_of(op['id']), st.canonical(cur))
                            raced.append(cur)
                    with real_lock(*args, **kwargs):
                        yield

                with patch.object(self.store, 'lock', side_effect=racing_lock), \
                        patch.object(self.store, 'publish', side_effect=AssertionError('stale ended publish ' + label)), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('stale ended announce ' + label)), \
                        patch.object(self.admin, 'start_waiting', side_effect=AssertionError('stale ended start_waiting ' + label)), \
                        patch.object(self.admin, '_readback', side_effect=AssertionError('stale ended readback ' + label)):
                    out = self.admin.ended(op['id'], 'timeout')
                self.assertEqual(len(raced), 1)
                self.assertEqual(out, raced[0])
                self.assertEqual(self.store.read(op['id']), raced[0])
                self.assertEqual(self.store.read(op['id'])['updated_at'], '2026-11-27T03:00:01+00:00')

        # 2. Reserved planned edge: raced reserved planned op does zero write/publish/announce/start_waiting;
        # valid one becomes interrupted.
        planned_race_cases = (
            ('launch_claimed', lambda cur: cur.update(launch_claimed=True)),
            ('changed_args', lambda cur: cur.update(args={'issue': 999})),
            ('changed_store_instance', lambda cur: cur.update(store_instance='other-store-instance')),
            ('changed_updated_at', lambda cur: None),
            ('changed_reservation_gen', lambda cur: cur.update(reserved='gen-2')),
            ('cleared_reservation', lambda cur: cur.pop('reserved', None)),
        )
        for label, mutate_planned in planned_race_cases:
            with self.subTest(planned_race=label):
                raced_planned = self.store.create({'capability': 'github.issue.comment', 'class': 'W', 'args': {},
                                                   'state': 'requested', 'steps': []})
                self.store.update(raced_planned['id'], lambda o: o.update(state='planned', reserved=True))
                planned_snap = []
                real_lock = self.store.lock

                @contextlib.contextmanager
                def race_planned_lock(*args, **kwargs):
                    if not planned_snap:
                        with real_lock():
                            cur = self.store.read(raced_planned['id'])
                            mutate_planned(cur)
                            cur['updated_at'] = '2026-11-27T03:05:01+00:00'
                            st.write_atomic(self.store.path_of(raced_planned['id']), st.canonical(cur))
                            planned_snap.append(cur)
                    with real_lock(*args, **kwargs):
                        yield

                with patch.object(self.store, 'lock', side_effect=race_planned_lock), \
                        patch.object(self.store, 'publish', side_effect=AssertionError('stale planned publish ' + label)), \
                        patch.object(self.admin, 'announce', side_effect=AssertionError('stale planned announce ' + label)), \
                        patch.object(self.admin, 'start_waiting', side_effect=AssertionError('stale planned start_waiting ' + label)):
                    out = self.admin.ended(raced_planned['id'], 'exit-code')
                self.assertEqual(out, planned_snap[0])
                self.assertEqual(self.store.read(raced_planned['id']), planned_snap[0])
                self.assertEqual(self.store.read(raced_planned['id'])['updated_at'], '2026-11-27T03:05:01+00:00')

        valid_planned = self.store.create({'capability': 'github.issue.comment', 'class': 'W', 'args': {},
                                           'state': 'requested', 'steps': []})
        self.store.update(valid_planned['id'], lambda o: o.update(state='planned', reserved=True))
        interrupted = self.admin.ended(valid_planned['id'], 'exit-code')
        self.assertEqual((interrupted['state'], interrupted['verdict']), ('interrupted', 'launcher ended before a step'))

        # 3. Valid no-step ended behavior: read-only (running and cancel-requested) settles failed + schedules waiting;
        # effectful stays UNKNOWN.
        ro_valid = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                      'steps': []})
        ro_cancel = self.store.create({'capability': 'edge.health', 'class': 'O', 'args': {}, 'state': 'requested',
                                       'steps': []})
        eff_valid = self.store.create({'capability': 'github.issue.comment', 'class': 'W', 'args': {},
                                       'state': 'requested', 'steps': []})
        for op in (ro_valid, ro_cancel, eff_valid):
            for s in ('planned', 'starting', 'running'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        self.store.update(ro_cancel['id'], lambda o: o.update(state='cancel-requested'))
        waiting_calls = []
        with patch.object(self.admin, 'start_waiting', side_effect=lambda: (waiting_calls.append(True), [])[1]):
            ro_out = self.admin.ended(ro_valid['id'], 'timeout')
            ro_cancel_out = self.admin.ended(ro_cancel['id'], 'timeout')
        self.assertEqual((ro_out['state'], ro_out['verdict']), ('failed', adm.READONLY_PROBE_VERDICT))
        self.assertEqual((ro_cancel_out['state'], ro_cancel_out['verdict']), ('failed', adm.READONLY_PROBE_VERDICT))
        self.assertEqual(len(waiting_calls), 2)
        with patch.object(families, 'readback', return_value=None):
            eff_out = self.admin.ended(eff_valid['id'], 'timeout')
        self.assertEqual(eff_out['state'], 'unknown')
        self.assertIn('its front ended (timeout)', eff_out['verdict'])

    def test_readback_guards_reclassification_and_superseding_races_and_skips_stale_fallback(self):
        import om_admin_families as families
        import om_roles_thin as roles_thin
        self.set_up()

        # 1. End-to-end reclassification race (#590 a172.1): edge.health recorded class W with a running step;
        # inactive + empty observed InvocationID transitions it to UNKNOWN; mocked families.readback reclassifies
        # stored class to O and returns succeeded (with an optional proof callback). Must preserve UNKNOWN with
        # no native terminal evidence, no proof execution, no remote readback fallback, and no waiting start.
        reclass = self.store.create({
            'capability': 'edge.health', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '791111111111-1.service',
                       'state': 'running', 'invocation_id': 'inv-a172-reclass'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(reclass['id'], lambda o, s=s: o.update(state=s))
        proof_calls = []
        reclassified_snap = []

        def reclass_proof(o):
            proof_calls.append(o['id'])
            o['readback_receipt'] = 'must-not-commit'

        def reclass_readback(snapshot):
            self.assertEqual((snapshot['state'], snapshot['class']), ('unknown', 'W'))
            cur = self.store.read(reclass['id'])
            cur['class'] = 'O'
            st.write_atomic(self.store.path_of(reclass['id']), st.canonical(cur))
            reclassified_snap.append(cur)
            return ('succeeded', reclass_proof)

        with patch.object(families, 'readback', return_value=reclass_readback), \
                patch.object(self.admin, 'announce',
                             side_effect=AssertionError('stale edge.health must not announce')), \
                patch.object(self.admin, 'readback_remote',
                             side_effect=AssertionError('stale edge.health must not fall back to readback_remote')), \
                patch.object(self.admin, 'start_waiting',
                             side_effect=AssertionError('stale edge.health must not start waiting')):
            settled = self.admin.reconcile(
                runner=lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', ''))
        self.assertEqual(len(reclassified_snap), 1)
        self.assertEqual(proof_calls, [])
        row = self.store.read(reclass['id'])
        self.assertEqual(row, reclassified_snap[0])
        self.assertEqual((row['state'], row['class']), ('unknown', 'O'))
        self.assertEqual(row['history'][-1]['state'], 'unknown')
        self.assertEqual(row['verdict'], 'the executor unit is gone without a settled result')
        self.assertNotIn('readback_receipt', row)
        self.assertEqual(settled, [])
        self.store.path_of(reclass['id']).unlink()

        # 2. Superseding state/step/cancel races from an already UNKNOWN row: attempted settlement makes no write,
        # publish, announcement, waiting start, supersession fallback, or remote readback fallback, and leaves the
        # current record exactly as set by the independent actor.
        supersedable_cap = next(iter(sorted(roles_thin.SUPERSEDABLE)))
        race_cases = (
            ('superseding_terminal_state', 'github.issue.comment', 'W',
             lambda cur: cur.update(state='failed', verdict='independent actor settled failed')),
            ('superseding_step_added', 'github.issue.comment', 'W',
             lambda cur: cur['steps'].append({'n': 2, 'kind': 'readback',
                                              'unit': adm.GOVX + '792222222222-2.service', 'state': 'running'})),
            ('superseding_cancel_flag', supersedable_cap, 'W',
             lambda cur: cur.update(cancel={'by': 'owner', 'at': '2026-10-06T12:00:00+00:00'})),
        )
        for label, cap_id, cls, mutate_actor in race_cases:
            with self.subTest(case=label):
                op = self.store.create({
                    'capability': cap_id, 'class': cls, 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '792222222222-1.service',
                               'state': 'unknown', 'invocation_id': 'inv-a172-race'}],
                })
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                actor_snap = []
                race_proof_calls = []

                def race_proof(o):
                    race_proof_calls.append(o['id'])
                    o['readback_receipt'] = 'stale-proof'

                def racing_readback(snapshot, _op_id=op['id'], _mutate=mutate_actor):
                    cur = self.store.read(_op_id)
                    _mutate(cur)
                    st.write_atomic(self.store.path_of(_op_id), st.canonical(cur))
                    actor_snap.append(cur)
                    return ('succeeded', race_proof)

                with patch.object(families, 'readback', return_value=racing_readback), \
                        patch.object(self.store, 'publish',
                                     side_effect=AssertionError('stale race publish ' + label)), \
                        patch.object(self.admin, 'announce',
                                     side_effect=AssertionError('stale race announce ' + label)), \
                        patch.object(self.admin, 'start_waiting',
                                     side_effect=AssertionError('stale race start_waiting ' + label)), \
                        patch.object(self.admin, 'readback_remote',
                                     side_effect=AssertionError('stale race readback_remote ' + label)), \
                        patch.object(roles_thin, 'settle_superseded',
                                     side_effect=AssertionError('stale race settle_superseded ' + label)):
                    settled = self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
                self.assertEqual(len(actor_snap), 1)
                self.assertEqual(settled, [])
                self.assertEqual(race_proof_calls, [])
                self.assertEqual(self.store.read(op['id']), actor_snap[0])
                self.store.path_of(op['id']).unlink()

        # 3. Ordinary unchanged effectful reconciliation, proof callback/error handling, cancel semantics,
        # and ship-card refusal remain intact.
        normal = self.store.create({'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested'})
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(normal['id'], lambda o, s=s: o.update(state=s))
        self.store.update(normal['id'], lambda o: o.update(cancel={'by': 'owner'}))
        with patch.object(families, 'readback',
                          return_value=lambda o: ('succeeded', lambda cur: cur.update(readback_receipt='ok'))):
            settled = self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
        self.assertEqual([(o['id'], o['state']) for o in settled], [(normal['id'], 'completed-after-cancel')])
        self.assertEqual(self.store.read(normal['id'])['readback_receipt'], 'ok')
        self.store.path_of(normal['id']).unlink()

        proof_err = self.store.create({'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested'})
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(proof_err['id'], lambda o, s=s: o.update(state=s))
        before_err = self.store.read(proof_err['id'])
        with patch.object(families, 'readback',
                          return_value=lambda o: ('succeeded', lambda cur: (_ for _ in ()).throw(RuntimeError('proof boom')))):
            out_err = self.admin._readback(before_err)
        self.assertEqual(out_err['state'], 'unknown')
        self.assertEqual(self.store.read(proof_err['id']), before_err)
        self.store.path_of(proof_err['id']).unlink()

        ship = self.store.create({'capability': 'dev.release.install', 'class': 'W', 'args': {},
                                  'ship_card': {'id': 'card-1'}, 'state': 'requested'})
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(ship['id'], lambda o, s=s: o.update(state=s))
        before_ship = self.store.read(ship['id'])
        with patch.object(families, 'readback', side_effect=AssertionError('ship_card must not run native readback')):
            self.assertEqual(self.admin._readback(before_ship), before_ship)
        self.assertEqual(self.store.read(ship['id']), before_ship)
        self.store.path_of(ship['id']).unlink()

    def test_readback_revalidates_unchanged_and_skips_stale_announcement(self):
        import om_admin_families as families
        import om_roles_thin as roles_thin
        self.set_up()
        supersedable_cap = next(iter(sorted(roles_thin.SUPERSEDABLE)))

        # a174.1: native readback mutates an already-UNKNOWN row then returns None, raises, returns an
        # invalid outcome, or errors in proof after mutating disk. Enclosing reconcile must detect staleness
        # under Store.lock and skip stale remote/supersession fallback and announcements.
        def _mutate_failed(cur):
            cur.update(state='failed', verdict='independent actor settled failed')

        def _mutate_step(cur):
            cur['steps'] = [{'n': 2, 'kind': 'readback',
                             'unit': adm.GOVX + '793333333333-2.service', 'state': 'running'}]

        def _mutate_class(cur):
            cur['class'] = 'O'

        stale_unchanged_cases = (
            ('failed_then_none', 'github.issue.comment', _mutate_failed, 'none'),
            ('step_then_none', 'github.issue.comment', _mutate_step, 'none'),
            ('class_then_raise', 'github.issue.comment', _mutate_class, 'raise'),
            ('failed_then_invalid', 'github.issue.comment', _mutate_failed, 'invalid'),
            ('proof_mutates_then_raises', 'github.issue.comment', _mutate_failed, 'proof_raise'),
            ('supersedable_failed_then_none', supersedable_cap, _mutate_failed, 'none'),
            ('supersedable_step_then_raise', supersedable_cap, _mutate_step, 'raise'),
        )
        for label, cap_id, mutate_actor, mode in stale_unchanged_cases:
            with self.subTest(case=label):
                op = self.store.create({
                    'capability': cap_id, 'class': 'W', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '793333333333-1.service',
                               'state': 'unknown', 'invocation_id': 'inv-a174-1'}],
                })
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                actor_snap = []

                def stale_readback(snapshot, _op_id=op['id'], _mutate=mutate_actor, _mode=mode):
                    if _mode == 'proof_raise':
                        def mutating_proof(_o):
                            cur = self.store.read(_op_id)
                            _mutate(cur)
                            st.write_atomic(self.store.path_of(_op_id), st.canonical(cur))
                            actor_snap.append(cur)
                            raise RuntimeError('proof failed after disk mutation')
                        return ('succeeded', mutating_proof)
                    cur = self.store.read(_op_id)
                    _mutate(cur)
                    st.write_atomic(self.store.path_of(_op_id), st.canonical(cur))
                    actor_snap.append(cur)
                    if _mode == 'raise':
                        raise RuntimeError('native readback boom')
                    if _mode == 'invalid':
                        return ('bogus', None)
                    return None

                try:
                    with patch.object(families, 'readback', return_value=stale_readback), \
                            patch.object(self.store, 'publish',
                                         side_effect=AssertionError('stale publish ' + label)), \
                            patch.object(self.admin, 'announce',
                                         side_effect=AssertionError('stale announce ' + label)), \
                            patch.object(self.admin, 'start_waiting',
                                         side_effect=AssertionError('stale start_waiting ' + label)), \
                            patch.object(self.admin, 'readback_remote',
                                         side_effect=AssertionError('stale readback_remote ' + label)), \
                            patch.object(roles_thin, 'settle_superseded',
                                         side_effect=AssertionError('stale settle_superseded ' + label)):
                        settled = self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
                    self.assertEqual(len(actor_snap), 1)
                    self.assertEqual(settled, [])
                    self.assertEqual(self.store.read(op['id']), actor_snap[0])
                finally:
                    self.store.path_of(op['id']).unlink(missing_ok=True)

        # Genuine unchanged inconclusive/error/proof-error still preserves ordinary fallback.
        for label, cap_id, rb_fn, expect_fallback in (
            ('unchanged_none_remote', 'github.issue.comment', lambda o: None, 'remote'),
            ('unchanged_raise_remote', 'github.issue.comment',
             lambda o: (_ for _ in ()).throw(RuntimeError('transient')), 'remote'),
            ('unchanged_proof_err_remote', 'github.issue.comment',
             lambda o: ('succeeded', lambda cur: (_ for _ in ()).throw(RuntimeError('proof boom'))), 'remote'),
            ('unchanged_none_supersedable', supersedable_cap, lambda o: None, 'superseded'),
        ):
            with self.subTest(case=label):
                op = self.store.create({
                    'capability': cap_id, 'class': 'W', 'args': {}, 'state': 'requested',
                    'steps': [{'n': 1, 'unit': adm.GOVX + '793333333333-1.service',
                               'state': 'unknown', 'invocation_id': 'inv-a174-unchanged'}],
                })
                for s in ('planned', 'starting', 'running', 'unknown'):
                    self.store.update(op['id'], lambda o, s=s: o.update(state=s))
                remote_calls = []
                superseded_calls = []

                def fake_remote(op_id):
                    remote_calls.append(op_id)
                    return {'readback': 'not now'}

                def fake_superseded(store, cur_op, bindings):
                    superseded_calls.append(cur_op['id'])
                    return cur_op

                try:
                    with patch.object(families, 'readback', return_value=rb_fn), \
                            patch.object(self.admin, 'readback_remote', side_effect=fake_remote), \
                            patch.object(roles_thin, 'settle_superseded', side_effect=fake_superseded):
                        self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
                    if expect_fallback == 'remote':
                        self.assertEqual(remote_calls, [op['id']])
                        self.assertEqual(superseded_calls, [])
                    else:
                        self.assertEqual(superseded_calls, [op['id']])
                        self.assertEqual(remote_calls, [])
                finally:
                    self.store.path_of(op['id']).unlink(missing_ok=True)

        # a174.2: running github.issue.comment with inactive unit transitions running -> UNKNOWN;
        # native readback then independently settles failed and returns succeeded. Must keep the
        # committed UNKNOWN transition in persisted history and neither announce the independent
        # terminal record nor start_waiting.
        stale_run = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '794444444444-1.service',
                       'state': 'running', 'invocation_id': 'inv-a174-2'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(stale_run['id'], lambda o, s=s: o.update(state=s))
        actor_terminal = []

        def independent_fail_then_succeeded(snapshot):
            self.assertEqual(snapshot['state'], 'unknown')
            cur = self.store.read(stale_run['id'])
            cur.update(state='failed', verdict='independent actor settled failed')
            cur.setdefault('history', []).append({'at': '2026-10-06T12:00:00+00:00', 'state': 'failed',
                                                  'boot_id': st.boot_id()})
            st.write_atomic(self.store.path_of(stale_run['id']), st.canonical(cur))
            actor_terminal.append(cur)
            return 'succeeded'

        with patch.object(families, 'readback', return_value=independent_fail_then_succeeded), \
                patch.object(self.admin, 'announce',
                             side_effect=AssertionError('stale running->unknown must not announce')), \
                patch.object(self.admin, 'start_waiting',
                             side_effect=AssertionError('stale running->unknown must not start_waiting')), \
                patch.object(self.admin, 'readback_remote',
                             side_effect=AssertionError('stale running->unknown must not readback_remote')):
            settled = self.admin.reconcile(
                runner=lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', ''))
        self.assertEqual(len(actor_terminal), 1)
        self.assertEqual(settled, [])
        row = self.store.read(stale_run['id'])
        self.assertEqual(row, actor_terminal[0])
        self.assertIn('unknown', [h['state'] for h in row['history']])
        self.assertEqual(row['state'], 'failed')
        self.store.path_of(stale_run['id']).unlink()

        # Mixed pass: one stale running->UNKNOWN row and one valid settling row in the same reconcile.
        # Stale row is ineligible for announcement; valid row still announces and triggers start_waiting.
        stale_mix = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '795555555555-1.service',
                       'state': 'running', 'invocation_id': 'inv-a174-mix-stale'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(stale_mix['id'], lambda o, s=s: o.update(state=s))
        valid_mix = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '796666666666-1.service',
                       'state': 'unknown', 'invocation_id': 'inv-a174-mix-valid'}],
        })
        for s in ('planned', 'starting', 'running', 'unknown'):
            self.store.update(valid_mix['id'], lambda o, s=s: o.update(state=s))

        def mixed_readback(snapshot):
            if snapshot['id'] == stale_mix['id']:
                cur = self.store.read(stale_mix['id'])
                cur.update(state='failed', verdict='independent actor settled failed')
                st.write_atomic(self.store.path_of(stale_mix['id']), st.canonical(cur))
                return 'succeeded'
            return 'succeeded'

        announced_ids = []
        waiting_calls = []
        with patch.object(families, 'readback', return_value=mixed_readback), \
                patch.object(self.admin, 'announce',
                             side_effect=lambda o: (announced_ids.append((o['id'], o['state'])), o)[1]), \
                patch.object(self.admin, 'start_waiting',
                             side_effect=lambda: waiting_calls.append(True)):
            settled = self.admin.reconcile(
                runner=lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', ''))
        self.assertEqual(announced_ids, [(valid_mix['id'], 'succeeded')])
        self.assertEqual([(o['id'], o['state']) for o in settled], [(valid_mix['id'], 'succeeded')])
        self.assertEqual(len(waiting_calls), 1)
        self.store.path_of(stale_mix['id']).unlink()
        self.store.path_of(valid_mix['id']).unlink()

        # Ordinary unchanged running -> UNKNOWN still announces UNKNOWN and falls back to readback_remote.
        ordinary_run = self.store.create({
            'capability': 'github.issue.comment', 'class': 'W', 'args': {}, 'state': 'requested',
            'steps': [{'n': 1, 'unit': adm.GOVX + '797777777777-1.service',
                       'state': 'running', 'invocation_id': 'inv-a174-ordinary'}],
        })
        for s in ('planned', 'starting', 'running'):
            self.store.update(ordinary_run['id'], lambda o, s=s: o.update(state=s))
        ordinary_announced = []
        ordinary_remote = []
        with patch.object(families, 'readback', return_value=lambda o: None), \
                patch.object(self.admin, 'announce',
                             side_effect=lambda o: (ordinary_announced.append((o['id'], o['state'])), o)[1]), \
                patch.object(self.admin, 'readback_remote',
                             side_effect=lambda op_id: (ordinary_remote.append(op_id), {'readback': 'not now'})[1]), \
                patch.object(self.admin, 'start_waiting',
                             side_effect=AssertionError('ordinary unknown must not start_waiting')):
            settled = self.admin.reconcile(
                runner=lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', ''))
        self.assertEqual(ordinary_remote, [ordinary_run['id']])
        self.assertEqual(ordinary_announced, [(ordinary_run['id'], 'unknown')])
        self.assertEqual([(o['id'], o['state']) for o in settled], [(ordinary_run['id'], 'unknown')])
        self.store.path_of(ordinary_run['id']).unlink()

    def test_reconcile_never_assumes_success(self):
        self.set_up()
        locks = {'locks': [f'github:{OS_REPO}']}
        running = self.store.create({'capability': 'github.issue.comment', 'state': 'requested', 'plan': locks,
                                     'steps': [{'n': 1, 'unit': adm.GOVX + 'aaaaaaaaaaaa-1.service', 'state': 'running'}]})
        for s in ('planned', 'starting', 'running'):
            self.store.update(running['id'], lambda o, s=s: o.update(state=s))
        earlier = self.store.create({'capability': 'github.issue.comment', 'state': 'requested', 'steps': []})
        with patch.object(st, 'boot_id', return_value='boot-0'):       # planned, then the machine rebooted
            self.store.update(earlier['id'], lambda o: o.update(state='planned'))
        current = self.store.create({'capability': 'github.issue.comment', 'state': 'requested', 'steps': [],
                                     'plan': locks, 'epoch': self.store.state()['epoch']})
        self.store.update(current['id'], lambda o: o.update(state='planned', waiting_on=[running['id']]))
        gone = lambda argv, timeout=20: (0, 'ActiveState=inactive\nInvocationID=\n', '')
        self.admin.reconcile(runner=gone)
        self.assertEqual(self.store.read(running['id'])['state'], 'unknown')
        self.assertEqual(self.store.read(earlier['id'])['state'], 'interrupted')
        self.assertEqual(self.store.read(current['id'])['state'], 'planned')   # the unknown outcome keeps its lock

    def test_reconcile_settles_unknown_work_only_from_native_readback(self):
        import om_admin_families as families
        self.set_up()
        made = []
        for cap_id in ('dev.orca.maintain', 'dev.hermes.configure', 'dev.unit.start'):
            op = self.store.create({'capability': cap_id, 'state': 'requested', 'steps': []})
            for s in ('planned', 'starting', 'running', 'unknown'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
            made.append(op['id'])
        answers = {'dev.orca.maintain': lambda op: 'succeeded', 'dev.hermes.configure': lambda op: None,
                   'dev.unit.start': lambda op: (_ for _ in ()).throw(OSError('no answer'))}
        with patch.object(families, 'readback', side_effect=lambda cap_id: answers[cap_id]):
            self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
        self.assertEqual([self.store.read(i)['state'] for i in made], ['succeeded', 'unknown', 'unknown'])
        self.assertIn('native readback', self.store.read(made[0])['verdict'])

    def test_a_front_from_an_earlier_boot_is_unknown_until_its_readback_proves_it(self):
        import om_admin_families as families
        self.set_up()
        op = self.store.create({'capability': 'dev.orca.maintain', 'state': 'requested', 'steps': []})
        with patch.object(st, 'boot_id', return_value='boot-earlier'):
            for s in ('planned', 'starting', 'running'):
                self.store.update(op['id'], lambda o, s=s: o.update(state=s))
        with patch.object(families, 'readback', return_value=lambda o: None):
            self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
        self.assertEqual(self.store.read(op['id'])['state'], 'unknown')
        with patch.object(families, 'readback', return_value=lambda o: 'failed'):
            self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
        self.assertEqual(self.store.read(op['id'])['state'], 'failed')

    def test_a_restored_store_turns_open_work_unknown_and_never_starts_what_waited(self):
        self.set_up()
        op_id = self.comment()['op']['id']
        waiting = self.comment(number=63)['op']['id']
        (self.tmp / 'anchor/instance').write_text('another\n')
        self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
        self.assertEqual(self.store.read(op_id)['state'], 'unknown')
        self.assertEqual(self.store.read(waiting)['state'], 'interrupted')
        with self.assertRaises(adm.Refusal):
            self.comment(client_ref='after')

    def test_failed_refused_and_unknown_ops_never_settle_with_empty_reason(self):
        import om_admin_cli as acli
        self.set_up()

        # 1. Helper refuses empty code or message fail-closed.
        for bad_code, bad_msg in (('', 'msg'), ('   ', 'msg'), ('code', ''), ('code', '   ')):
            with self.subTest(bad=(bad_code, bad_msg)):
                with self.assertRaises(st.StoreError):
                    st.record_failure({}, bad_code, bad_msg)

        # 2. Store.update and Store.create never allow failed, rejected or unknown with an empty reason.
        for state in ('failed', 'rejected', 'unknown'):
            with self.subTest(path='update', state=state):
                op = self.store.create({'capability': 'github.issue.comment', 'state': 'requested'})
                if state == 'unknown':
                    self.store.update(op['id'], lambda o: o.update(state='planned'))
                    self.store.update(op['id'], lambda o: o.update(state='starting'))
                settled = self.store.update(op['id'], lambda o: o.update(
                    state=state, verdict='', failure={'code': '', 'message': ''}))
                self.assertEqual(settled['state'], state)
                self.assertTrue(settled['failure']['code'])
                self.assertTrue(settled['failure']['message'])
                self.assertTrue(settled['verdict'])
            with self.subTest(path='create', state=state):
                created = self.store.create({'capability': 'github.issue.comment', 'state': state, 'verdict': ''})
                self.assertTrue(created['failure']['code'])
                self.assertTrue(created['failure']['message'])
                self.assertTrue(created['verdict'])

        # 3. Admin.complete with ok=False and empty verdict still records a non-empty failure and verdict.
        op_complete = self.store.create({'capability': 'dev.roles.status', 'state': 'requested'})
        self.store.update(op_complete['id'], lambda o: o.update(state='planned'))
        self.store.update(op_complete['id'], lambda o: o.update(state='starting'))
        settled_complete = self.admin.complete(op_complete['id'], False, '')
        self.assertEqual(settled_complete['state'], 'failed')
        self.assertTrue(settled_complete['failure']['code'])
        self.assertTrue(settled_complete['failure']['message'])
        self.assertTrue(settled_complete['verdict'])

        # 4. Admin._not_started preserves the typed Refusal code and message.
        op_refused = self.store.create({'capability': 'github.issue.comment', 'state': 'requested'})
        op_refused = self.store.update(op_refused['id'], lambda o: o.update(state='planned'))
        self.assertTrue(self.admin._not_started(op_refused, adm.Refusal('plan_changed', 'head moved')))
        settled_refused = self.store.read(op_refused['id'])
        self.assertEqual(settled_refused['state'], 'failed')
        self.assertEqual(settled_refused['failure'], {'code': 'plan_changed', 'message': 'head moved'})

        # 5. Admin.settle preserves StepError code on failure and records no_result on missing result (unknown).
        op_step_typed = self.comment(number=71)['op']['id']
        typed_dir = self.tmp / (op_step_typed[3:] + '-1')
        typed_dir.mkdir()
        (typed_dir / 'result.json').write_text(json.dumps({
            'ok': False, 'code': 'drain_census_unreliable', 'outcome': 'failed',
            'verdict': 'Orca session census could not be verified.',
        }))
        settled_typed = self.admin.settle(op_step_typed, 1, service_result='exit-code', exit_status='1',
                                          state_root=self.tmp)
        self.assertEqual(settled_typed['state'], 'failed')
        self.assertEqual(settled_typed['failure'], {
            'code': 'drain_census_unreliable',
            'message': 'Orca session census could not be verified.',
        })
        op_step_missing = self.comment(number=72)['op']['id']
        settled_missing = self.admin.settle(op_step_missing, 1, service_result='exit-code', exit_status='1',
                                            state_root=self.tmp)
        self.assertEqual(settled_missing['state'], 'unknown')
        self.assertEqual(settled_missing['failure']['code'], 'no_result')
        self.assertTrue(settled_missing['failure']['message'])

        # 6. Admin._update_if_guarded enforces non-empty failure and clears failure on unknown -> succeeded.
        op_guarded = self.store.create({'capability': 'github.issue.comment', 'state': 'requested'})
        for nxt in ('planned', 'starting'):
            self.store.update(op_guarded['id'], lambda o, nxt=nxt: o.update(state=nxt))
        changed, settled_unk = self.admin._update_if_guarded(
            op_guarded['id'], lambda o: o.update(state='unknown') or True)
        self.assertTrue(changed)
        self.assertTrue(settled_unk['failure']['code'])
        self.assertTrue(settled_unk['failure']['message'])
        changed_ok, settled_ok = self.admin._update_if_guarded(
            op_guarded['id'], lambda o: o.update(state='succeeded', verdict='done') or True)
        self.assertTrue(changed_ok)
        self.assertNotIn('failure', settled_ok)

        # 7. Legacy records from previous releases (no `failure` key) are read cleanly by op_failure/view/CLI.
        legacy_single = {
            'id': 'op-3253227b229d', 'capability': 'dev.roles.reestablish', 'state': 'failed',
            'role_result': {'ok': False, 'outcome': 'held', 'code': 'role_pane_conflict',
                            'message': 'A live or unproved pane occupies the role or its previous handle.'},
        }
        self.assertEqual(st.op_failure(legacy_single), {
            'code': 'role_pane_conflict',
            'message': 'A live or unproved pane occupies the role or its previous handle.',
        })
        self.assertEqual(self.admin.view(legacy_single)['failure'], st.op_failure(legacy_single))
        self.assertEqual(acli.row(legacy_single)['failure'], st.op_failure(legacy_single))
        legacy_switch = {
            'id': 'op-0fed9ec5069a', 'capability': 'dev.roles.switch', 'state': 'failed',
            'role_result': {'ok': False, 'outcome': 'held', 'results': [
                {'project': 'os', 'outcome': 'held', 'code': 'retained_binding_unproved',
                 'message': 'Bring-back needs a parked or retired role.'},
            ]},
        }
        self.assertEqual(st.op_failure(legacy_switch), {
            'code': 'retained_binding_unproved',
            'message': 'Bring-back needs a parked or retired role.',
        })

    def test_review_a1_typed_failure_regressions(self):
        import om_admin_cli as acli
        import om_admin_fam_owner as fam_owner
        import om_admin_fam_github as fam_github
        import om_admin_families as families
        import om_telegram_results as tr
        self.set_up()

        # a1.1: unknown -> safely-stopped clears failure; op_failure is gated by state.
        op_stop = self.store.create({'capability': 'github.issue.comment', 'state': 'requested'})
        for nxt in ('planned', 'starting', 'running', 'cancel-requested'):
            self.store.update(op_stop['id'], lambda o, nxt=nxt: o.update(state=nxt))
        self.store.update(op_stop['id'], lambda o: (o.update(state='unknown'), st.record_failure(o, 'no_result', 'missing')))
        stopped = self.store.update(op_stop['id'], lambda o: o.update(state='safely-stopped', verdict='not dispatched'))
        self.assertNotIn('failure', stopped)
        self.assertIsNone(st.op_failure(dict(stopped, failure={'code': 'stale', 'message': 'stale'})))
        self.assertNotIn('failure', self.admin.view(stopped))

        # a1.3: run_front refusal before front_claimed is preserved when ended() marks unknown.
        op_front = self.store.create({'capability': 'work.handover', 'state': 'starting', 'args': {'summary': 'x'},
                                      'epoch': self.store.state()['epoch'], 'reservation_generation': 'gen-1'})
        with patch.object(self.admin, 'effect_binding', side_effect=adm.Refusal('epoch', 'administration stopped')):
            with self.assertRaises(adm.Refusal):
                self.admin.run_front(op_front['id'])
        ended_front = self.admin.ended(op_front['id'], 'exit-code', generation='gen-1')
        self.assertEqual(ended_front['state'], 'unknown')
        self.assertEqual(ended_front['failure'], {'code': 'epoch', 'message': 'administration stopped'})

        # a1.5: owner launcher PlanError preserves original code and message instead of owner_exec_not_started.
        op_exec = self.store.create({'capability': 'owner.exec', 'state': 'planned', 'verified_caller': {},
                                     'args': {'argv': ['/bin/true']}, 'plan': {'facts': {}}})
        with patch.object(self.admin, 'effect_binding', side_effect=families.PlanError('identity', 'bad identity')):
            launched = fam_owner.launch(self.admin, op_exec, caps.get('owner.exec'))
        self.assertEqual(launched['run'], 'failed')
        self.assertEqual(self.store.read(op_exec['id'])['failure'], {'code': 'identity', 'message': 'bad identity'})

        # a1.6 / a2.4: launch_input forwards relay refusal detail into end_input; reconcile records input_expired.
        op_in = self.store.create({'capability': 'secrets.pm.password', 'state': 'planned',
                                   'args': {'account': 'prod/github/token', 'field': 'PASSWORD'},
                                   'epoch': self.store.state()['epoch']})
        self.admin.relay = lambda req: {'ok': False, 'error': 'that operation already had its input request'}
        with patch.object(self.admin, 'effect_binding', return_value=None):
            res_in = fam_owner.launch_input(self.admin, op_in, caps.get('secrets.pm.password'))
        self.assertEqual(res_in['run'], 'failed')
        failed_in = self.store.read(op_in['id'])
        self.assertEqual(failed_in['failure']['code'], 'relay')
        self.assertIn('that operation already had its input request', failed_in['failure']['message'])
        op_exp = self.store.create({'capability': 'secrets.pm.password', 'state': 'running',
                                    'input': {'request_id': 'y', 'state': 'waiting', 'expires_at': 10}})
        self.admin.wall = lambda: 1000
        self.admin.reconcile(runner=lambda argv, timeout=20: (0, '', ''))
        self.assertEqual(self.store.read(op_exp['id'])['failure']['code'], 'input_expired')

        # a1.7: github label delete Refusal preserves refusal message in failure while keeping summary verdict.
        op_lbl = self.store.create({'capability': 'github.labels.delete', 'state': 'running',
                                    'args': {'repo': OS_REPO, 'labels': ['old']},
                                    'steps': [{'n': 1, 'kind': 'label_snapshot', 'state': 'succeeded'}]})
        with patch.object(self.admin, 'launch_step', return_value={'op': self.admin.view(op_lbl), 'run': 'ok'}):
            fam_github.launch_labels_delete(self.admin, op_lbl, caps.get('github.labels.delete'))
        settled_lbl = self.store.read(op_lbl['id'])
        self.assertEqual(settled_lbl['state'], 'failed')
        self.assertEqual(settled_lbl['failure']['code'], 'card_scope')
        self.assertIn('Label deletion requires', settled_lbl['failure']['message'])

        # a1.8 / a2.2: work.handover with no running Director records role_not_running and plain-language detail.
        op_wh = self.store.create({'capability': 'work.handover', 'state': 'starting', 'args': {'summary': 'hi'}})
        tr._front_work(op_wh, {'summary': 'hi'}, {}, admin=self.admin)
        settled_wh = self.store.read(op_wh['id'])
        self.assertEqual(settled_wh['state'], 'failed')
        self.assertEqual(settled_wh['failure'], {
            'code': 'role_not_running',
            'message': 'the Director is not currently running.',
        })

        # a1.10 / a2.3: render_ops includes typed failure code even when code is absent or past 160 chars.
        rendered = acli.render_ops([{
            'id': 'op-3253227b229d', 'state': 'failed', 'class': 'M', 'capability': 'dev.roles.reestablish',
            'created_at': '2026-12-16T05:00:00+00:00', 'initiator': 'owner',
            'verdict': ('x' * 170) + ' role_pane_conflict',
            'failure': {'code': 'role_pane_conflict', 'message': 'A live or unproved pane occupies the role.'},
        }], True)
        self.assertIn('role_pane_conflict:', rendered)


# ---------- the peer pin ----------

class PeerTests(unittest.TestCase):
    def kernel_peer(self, facts=None):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        peer = om_peer.Peer(left, facts or (lambda pid, uid: {'pid': pid, 'uid': uid}))
        self.addCleanup(peer.close)
        return peer

    def test_parallel_checks_keep_independent_pollers_on_the_same_pinned_fd(self):
        real_poll = om_peer.select.poll
        release, entered = threading.Event(), threading.Event()
        active, count, lock = [False], [0], threading.Lock()
        registrations = []

        class Poll:
            def __init__(self):
                self.native, self.busy, self.paused = real_poll(), threading.Lock(), False

            def register(self, fd, events):
                registrations.append(fd)
                self.native.register(fd, events)

            def poll(self, timeout):
                if not self.busy.acquire(blocking=False):
                    raise RuntimeError('concurrent poll() invocation')
                try:
                    if active[0] and not self.paused:
                        self.paused = True
                        with lock:
                            count[0] += 1
                            if count[0] == 2:
                                entered.set()
                        if not release.wait(2):
                            raise AssertionError('parallel poll fixture was not released')
                    return self.native.poll(timeout)
                finally:
                    self.busy.release()

        with patch.object(om_peer.select, 'poll', Poll):
            peer = self.kernel_peer()
            active[0] = True
            with futures.ThreadPoolExecutor(2) as pool:
                checks = [pool.submit(peer.check) for _ in range(2)]
                try:
                    both = entered.wait(1)
                finally:
                    release.set()
                for check in checks:
                    check.result()
            self.assertTrue(both, 'both checks must poll concurrently without sharing a poller')
        self.assertEqual(set(registrations), {peer.fd}, 'every poll stays on the original pidfd')

    def test_real_kernel_peer_survives_the_bounded_parallel_read_shape(self):
        from om_admin_fam_pod import bounded_observations
        import time
        peer = self.kernel_peer()

        def read(item):
            for _ in range(100):
                peer.check()
            return item

        self.assertEqual(bounded_observations(list(range(8)), read,
                         deadline=time.monotonic() + 10), list(range(8)))

    def test_real_peer_still_refuses_changed_context(self):
        current = {'generation': 1}
        peer = self.kernel_peer(lambda pid, uid: dict(current))
        current['generation'] = 2
        with self.assertRaises(om_peer.Refusal) as failure:
            peer.check()
        self.assertEqual(failure.exception.code, 'caller')

    def test_real_pinned_pidfd_still_refuses_connector_exit_around_facts(self):
        for phase in ('before', 'during'):
            with self.subTest(phase=phase):
                child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'])
                self.addCleanup(child.wait)
                self.addCleanup(lambda child=child: child.kill() if child.poll() is None else None)
                facts = Mock(return_value={'synthetic': 'stable'})
                conn = Mock()
                conn.getsockopt.side_effect = lambda level, option, *unused: (os.pidfd_open(child.pid)
                    if option == om_peer.SO_PEERPIDFD else struct.pack('3i', child.pid, os.getuid(), os.getgid()))
                peer = om_peer.Peer(conn, facts)
                self.addCleanup(peer.close)
                facts.reset_mock()

                def exit_connector(*unused):
                    child.terminate()
                    child.wait()
                    return {'synthetic': 'stable'}

                if phase == 'before':
                    exit_connector()
                else:
                    facts.side_effect = exit_connector
                with self.assertRaises(om_peer.Refusal) as failure:
                    peer.check()
                self.assertEqual(failure.exception.code, 'caller')
                if phase == 'before':
                    facts.assert_not_called()
                else:
                    facts.assert_called_once()

    def test_closed_peer_still_refuses_as_caller(self):
        peer = self.kernel_peer()
        peer.close()
        with self.assertRaises(om_peer.Refusal) as failure:
            peer.check()
        self.assertEqual(failure.exception.code, 'caller')

    def test_unsupported_pidfd_fails_closed_before_any_fact_is_read(self):
        conn = Mock()
        conn.getsockopt.side_effect = OSError('unsupported')
        facts = Mock()
        with self.assertRaises(OSError):
            om_peer.Peer(conn, facts)
        facts.assert_not_called()

    def test_every_message_must_carry_the_connectors_credentials(self):
        peer = Mock(credentials=(123, 965, 965))
        good = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 123, 965, 965))
        other = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 124, 965, 965))
        for ancillary in ([], [other], [good, good]):
            conn = Mock()
            conn.recvmsg.return_value = (b'{}', ancillary, 0, None)
            with self.assertRaises(om_peer.Refusal):
                om_peer.receive(conn, peer, 1024)
        conn = Mock()
        conn.recvmsg.side_effect = [(b'{"a":', [good], 0, None), (b'1}', [other], 0, None)]
        with self.assertRaises(om_peer.Refusal):
            om_peer.receive(conn, peer, 1024)
        conn = Mock()
        conn.recvmsg.side_effect = [(b'{"a": 1}\n', [good], 0, None)]
        self.assertEqual(om_peer.receive_json(conn, peer, 1024), {'a': 1})

    def test_duplicate_keys_and_oversized_requests_are_refused(self):
        peer = Mock(credentials=(1, 2, 2))
        good = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 1, 2, 2))
        conn = Mock()
        conn.recvmsg.side_effect = [(b'{"a": 1, "a": 2}\n', [good], 0, None)]
        with self.assertRaises(om_peer.Refusal):
            om_peer.receive_json(conn, peer, 1024)
        conn = Mock()
        conn.recvmsg.side_effect = [(b'x' * 100, [good], 0, None)]
        with self.assertRaises(om_peer.Refusal):
            om_peer.receive(conn, peer, 50)


# ---------- the Hermes broker as the governed front ----------

class BrokerFrontTests(AdminCase):
    def setUp(self):
        super().setUp()
        import om_hermes_broker as hb
        self.hb = hb
        self.who = {'kind': 'gateway', 'unit': 'om-hermes.service', 'scope': None}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('om_admin.Admin', return_value=self.admin))
        stack.enter_context(patch.object(hb, 'local_previews', return_value={'status': 'ok', 'result': {'count': 0}}))

    def test_before_setup_a_request_is_refused_as_an_answer(self):
        with self.assertRaises(self.hb.Refusal) as e:
            self.hb.dispatch({'v': 3, 'capability': 'admin.capabilities', 'args': {}}, self.who)
        self.assertEqual(e.exception.code, 'not_set_up')
        with self.assertRaises(self.hb.Refusal) as e:
            self.hb.dispatch({'v': 2, 'capability': 'admin.capabilities', 'args': {}}, self.who)
        self.assertEqual(e.exception.code, 'request')

    def test_a_front_observation_runs_in_the_broker_and_completes_its_operation(self):
        self.set_up()
        admitted = self.ask({'v': 3, 'capability': 'ce.previews', 'args': {}})
        reply = {'result': self.hb.run_admitted(self.admin, 'ce.previews', {}, self.who, admitted)}
        self.assertEqual(reply['result'], {'status': 'ok', 'result': {'count': 0}})
        ops = self.store.list()
        self.assertEqual([o['state'] for o in ops], ['succeeded'])
        self.assertEqual(ops[0]['initiator']['kind'], 'admission')

    def test_a_credentialed_read_is_launched_not_run_in_the_broker(self):
        self.set_up()
        with patch.object(self.admin, 'result', return_value={'ok': True, 'data': {'login': adm.c.GITHUB_USER}}):
            admitted = self.ask({'v': 3, 'capability': 'github.identity', 'args': {}})
            reply = {'result': self.hb.run_admitted(self.admin, 'github.identity', {}, self.who, admitted)}
        launched = [a for a in self.runner.argvs if a and a[0] == 'systemd-run']
        self.assertEqual(len(launched), 1)
        self.assertIn('--wait', launched[0])
        self.assertEqual(reply['result']['result']['data']['login'], adm.c.GITHUB_USER)

    def test_legacy_tools_refuse_even_from_a_stopped_open_chat(self):
        self.set_up('stopped')
        with patch.object(self.hb, 'administrator_active', return_value=True):
            with self.assertRaises(self.hb.Refusal) as e:
                self.hb.dispatch({'action': 'task.write_file', 'project': 'os', 'task': 'x', 'path': 'a',
                                  'content': 'b', 'source': {'kind': 'telegram'}}, self.who)
            self.assertEqual(e.exception.code, 'unknown_action')
            with self.assertRaises(self.hb.Refusal) as e:
                self.hb.dispatch({'action': 'handoff.start', 'id': 'abc'}, self.who)
            # The 2.29 start is gone: pod.objective.start runs Pod on the owner's request.
            self.assertEqual(e.exception.code, 'unknown_action')
            self.store.set_mode('normal', by='owner-ssh')
            with self.assertRaises(self.hb.Refusal) as e:
                self.hb.dispatch({'action': 'observe.previews'}, self.who)
            self.assertEqual(e.exception.code, 'concierge_only')
            self.assertEqual(self.store.list(), [])

    def test_before_activation_legacy_tools_cannot_start_a_probe(self):
        import om_hermes_paths as hp
        with patch.object(self.hb, 'administrator_active', return_value=False), \
                patch('om_core.config', return_value={'repos': REGISTERED}), \
                patch.object(hp, 'read_settings', return_value=hp.validate_settings({})):
            with self.assertRaises(self.hb.Refusal) as error:
                self.hb.dispatch({'action': 'observe.previews'}, self.who)
        self.assertEqual(error.exception.code, 'concierge_only')
        self.assertEqual(self.store.list(), [])

    def test_legacy_actions_refuse_unknown_inputs(self):
        with patch.object(self.hb, 'config', create=True):
            with self.assertRaises(self.hb.Refusal) as e:
                self.hb.dispatch({'action': 'observe.projects', 'approved': True}, self.who)
        self.assertEqual(e.exception.code, 'concierge_only')
        with self.assertRaises(self.hb.Refusal) as e:
            self.hb.dispatch({'action': 'shell.exec'}, self.who)
        self.assertEqual(e.exception.code, 'unknown_action')


# ---------- the boundary probe ----------

class ProbeTests(unittest.TestCase):
    def runner(self, inside=None, hermes=None, worker=None, virtualization=None, filter_sends=None, filter_rc=0):
        import om_admin_probe as probe
        inside = dict({'uid': 61200, 'cap_eff_zero': True, 'nnp': True, 'home_hidden': True, 'proc_pids': 1,
                       'credential_readable_here': True, 'lan': {host: 'denied' for host in probe.UNREACHABLE},
                       'resolver': 'sent'}, **(inside or {}))
        denied = {k: True for k in ('environ_denied', 'mem_denied', 'credentials_denied', 'credential_socket_denied',
                                    'admission_socket_denied', 'store_denied', 'ptrace_denied')}
        seen = {'hermes': dict(denied, **(hermes or {})), 'worker': dict(denied, **(worker or {}))}
        self.calls = []

        def run(argv, timeout=60):
            self.calls.append(argv)
            if argv[0] == '/usr/bin/systemd-detect-virt':
                return (0, virtualization + '\n', '') if virtualization else (1, 'none\n', '')
            if argv[0] == 'systemd-run' and any(a.startswith('--unit=om-govx-probe-filter-') for a in argv):
                out = filter_sends if isinstance(filter_sends, str) else json.dumps(filter_sends)
                return filter_rc, out, ''
            if argv[0] == 'systemctl' and argv[1] == 'show':
                return 0, '4242\n', ''
            if argv[0] == 'journalctl':
                return 0, json.dumps(inside) + '\n', ''
            if argv[0] == 'systemd-run' and any(a.startswith('--unit=om-govx-probe-observer-') for a in argv):
                who = 'hermes' if any('observer-hermes' in a for a in argv) else 'worker'
                return (0, json.dumps(seen[who]) + '\n', '') if seen[who] is not None else (1, '', 'boom')
            return 0, '', ''
        return probe, run

    def result(self, exists=lambda path: True, **kw):
        probe, run = self.runner(**kw)
        with patch('os.geteuid', return_value=0), patch.object(adm, 'executor_digest', return_value='sha256:e'), \
                patch.object(st, 'boot_id', return_value='boot-1'), patch('time.sleep'):
            return probe.probe(run=run, exists=exists)

    def test_a_confined_executor_and_refusing_observers_pass(self):
        r = self.result()
        self.assertEqual(r['verdict'], 'PASS', [c for c in r['checks'] if c['level'] != 'PASS'])
        target = next(a for a in self.calls if a[0] == 'systemd-run' and '--no-block' in a)
        props = [a.split('=', 1)[1] for a in target if a.startswith('--property=')]
        self.assertIn('DynamicUser=yes', props)
        self.assertIn('SetCredential=probe:OM-PROBE-SENTINEL', props)
        self.assertFalse([p for p in props if p.startswith('LoadCredential=')])
        import om_owner_pts
        worker = next(a for a in self.calls if a[0] == 'systemd-run'
                      and any(w.startswith('--unit=om-govx-probe-observer-worker-') for w in a))
        unit = next(w.split('=', 1)[1] for w in worker if w.startswith('--unit='))
        for p in om_owner_pts.properties(unit): self.assertIn('--property=' + p, worker)
        self.assertNotIn('%n', ' '.join(worker))

    def test_any_observer_that_can_read_the_target_fails_the_probe(self):
        for who in ('hermes', 'worker'):
            for key in ('environ_denied', 'credentials_denied', 'ptrace_denied', 'store_denied'):
                with self.subTest(who=who, key=key):
                    self.assertEqual(self.result(**{who: {key: False}})['verdict'], 'FAIL')

    def test_a_target_with_capabilities_or_a_route_to_the_lan_fails(self):
        import om_admin_probe as probe
        self.assertEqual(self.result(inside={'cap_eff_zero': False})['verdict'], 'FAIL')
        # A locally accepted send (or an unexpected socket error) is not a proved filter denial.
        for seen in ('sent', 'error ENETUNREACH'):
            lan = {host: 'denied' for host in probe.UNREACHABLE}
            lan['192.0.2.63'] = seen
            self.assertEqual(self.result(inside={'lan': lan})['verdict'], 'FAIL')
        self.assertEqual(self.result(inside={'lan': {}})['verdict'], 'FAIL')
        # A filter that blocks everything is not the selective one the executor needs.
        self.assertEqual(self.result(inside={'resolver': 'denied'})['verdict'], 'FAIL')
        self.assertEqual(self.result(inside={'uid': 1000})['verdict'], 'FAIL')

    def test_nspawn_requires_a_separate_deny_all_control_before_network_is_not_tested(self):
        import om_admin_probe as probe
        inside = {'lan': {host: 'sent' for host in probe.UNREACHABLE}, 'resolver': 'sent'}
        r = self.result(inside=inside, virtualization='systemd-nspawn',
                        filter_sends={'127.0.0.1': 'sent', '::1': 'sent'})
        self.assertEqual(r['verdict'], 'PARTIAL')
        untested = [row for row in r['checks'] if row['level'] == 'NOT_TESTED']
        self.assertEqual({row['check'] for row in untested}, set(probe.NETWORK_CHECKS))
        self.assertTrue(all(row['detail'] == probe.NETWORK_UNAVAILABLE for row in untested))
        self.assertEqual(probe.container_network_reason(r['network_control']), probe.NETWORK_UNAVAILABLE)
        control = next(a for a in self.calls if any(x.startswith('--unit=om-govx-probe-filter-') for x in a))
        self.assertIn('--property=IPAddressDeny=any', control)
        self.assertIn('--property=IPAddressAllow=', control)
        self.assertIn(probe.FILTER_CONTROL_SCRIPT, control)
        self.assertIn('--wait', control)

    def test_container_detection_alone_or_a_working_or_broken_control_cannot_excuse_an_escape(self):
        import om_admin_probe as probe
        inside = {'lan': {host: 'sent' for host in probe.UNREACHABLE}}
        cases = [{'virtualization': None, 'filter_sends': {'127.0.0.1': 'sent', '::1': 'sent'}},
                 {'virtualization': 'lxc', 'filter_sends': {'127.0.0.1': 'sent', '::1': 'sent'}},
                 {'filter_sends': {'127.0.0.1': 'denied', '::1': 'denied'}},
                 {'filter_sends': {'127.0.0.1': 'sent', '::1': 'error ENETUNREACH'}},
                 {'filter_sends': {'127.0.0.1': 'sent'}}, {'filter_sends': 'not json'},
                 {'filter_sends': {'127.0.0.1': 'sent', '::1': 'sent'}, 'filter_rc': 1}]
        for case in cases:
            with self.subTest(case=case):
                r = self.result(inside=inside, **dict({'virtualization': 'systemd-nspawn'}, **case))
                self.assertEqual(r['verdict'], 'FAIL')
                self.assertFalse(any(row['level'] == 'NOT_TESTED' for row in r['checks']))

    def test_missing_target_addresses_and_other_failures_still_fail_with_unavailable_filtering(self):
        import om_admin_probe as probe
        for changed in ({'lan': {'127.0.0.1': 'sent'}}, {'resolver': 'error ENETUNREACH'}, {'cap_eff_zero': False}):
            inside = dict({'lan': {host: 'sent' for host in probe.UNREACHABLE}, 'resolver': 'sent'}, **changed)
            with self.subTest(changed=changed):
                r = self.result(inside=inside, virtualization='systemd-nspawn',
                                filter_sends={'127.0.0.1': 'sent', '::1': 'sent'})
                self.assertEqual(r['verdict'], 'FAIL')
        r = self.result(inside={'lan': {host: 'sent' for host in probe.UNREACHABLE}}, hermes={'store_denied': False},
                        virtualization='systemd-nspawn', filter_sends={'127.0.0.1': 'sent', '::1': 'sent'})
        self.assertEqual(r['verdict'], 'FAIL')
        self.assertEqual({row['check'] for row in r['checks'] if row['level'] == 'NOT_TESTED'}, set(probe.NETWORK_CHECKS))
        missing = {host: 'denied' for host in probe.UNREACHABLE[:-1]}
        self.assertEqual(self.result(inside={'lan': missing})['verdict'], 'FAIL')

    def test_a_control_timeout_fails_without_skipping_observers_or_target_cleanup(self):
        import subprocess
        import om_admin_probe as probe
        _, run = self.runner(inside={'lan': {host: 'sent' for host in probe.UNREACHABLE}}, virtualization='systemd-nspawn')
        def timeout(argv, **kwargs):
            if any(a.startswith('--unit=om-govx-probe-filter-') for a in argv):
                raise subprocess.TimeoutExpired('synthetic-control', 20)
            return run(argv, **kwargs)
        with patch('os.geteuid', return_value=0), patch.object(adm, 'executor_digest', return_value='sha256:e'), \
                patch.object(st, 'boot_id', return_value='boot-1'), patch('time.sleep'):
            result = probe.probe(run=timeout)
        self.assertEqual(result['verdict'], 'FAIL')
        self.assertEqual(result['network_control']['error'], 'TimeoutExpired')
        self.assertTrue(any(a[:2] == ['systemctl', 'stop'] for a in self.calls))
        self.assertTrue(any(any(x.startswith('--unit=om-govx-probe-observer-worker-') for x in a) for a in self.calls))

    def test_a_socket_or_store_that_is_not_installed_is_not_tested_never_refused(self):
        r = self.result(exists=lambda path: not path.startswith('/run/om-admin'))
        self.assertEqual(r['verdict'], 'PARTIAL')
        absent = [c for c in r['checks'] if c['level'] == 'NOT_TESTED']
        self.assertEqual(len(absent), 4, absent)           # two sockets, two observers
        self.assertTrue(all('not installed' in c['detail'] for c in absent))

    def test_an_observer_that_could_not_run_is_not_tested_never_pass(self):
        probe, run = self.runner()
        def broken(argv, timeout=60):
            if argv[0] == 'systemd-run' and any('observer-hermes' in a for a in argv):
                return 1, '', 'Failed to start'
            return run(argv, timeout)
        with patch('os.geteuid', return_value=0), patch.object(adm, 'executor_digest', return_value='sha256:e'), \
                patch.object(st, 'boot_id', return_value='boot-1'), patch('time.sleep'):
            self.assertEqual(probe.probe(run=broken)['verdict'], 'PARTIAL')

    def test_the_probe_needs_root(self):
        import om_admin_probe as probe
        with patch('os.geteuid', return_value=1000):
            with self.assertRaises(SystemExit):
                probe.probe(run=lambda *a, **k: (0, '', ''))

    def test_an_error_in_the_middle_of_the_probe_still_stops_its_unit(self):
        probe, run = self.runner()

        def boom(argv, timeout=60):
            if argv[0] == 'journalctl':
                raise RuntimeError('synthetic journal error')
            return run(argv, timeout)

        with patch('os.geteuid', return_value=0), patch.object(adm, 'executor_digest', return_value='sha256:e'), \
                patch.object(st, 'boot_id', return_value='boot-1'), patch('time.sleep'):
            with self.assertRaisesRegex(RuntimeError, 'synthetic journal error'):
                probe.probe(run=boom)
        target = next(a for a in self.calls if a[0] == 'systemd-run' and '--no-block' in a)
        unit = next(a.split('=', 1)[1] for a in target if a.startswith('--unit='))
        self.assertIn(['systemctl', 'stop', unit], self.calls)


# ---------- context labels and install ----------

class ContextAndInstallTests(unittest.TestCase):
    def test_security_names_the_owner_request_socket_and_its_same_uid_limit(self):
        text = (support.ROOT / 'docs/secure/SECURITY.md').read_text().split('**Who may connect.**', 1)[1]
        text = text.split('**What runs, and the notice first.**', 1)[0]
        for fact in ('/run/om-admin/owner-requests.sock', '0660 root:<linux_user>', 'om-owner-requests@.service',
                     'root admission program', "admission unit's sandbox",
                     'Orca agents', 'non-Orca owner', 'read Needs you for ordinary questions and the generated `work.status`', 'same-UID attribution',
                     'not isolation', 'no administrator authority'):
            self.assertIn(fact, text)

    def test_governed_units_are_labelled_and_never_mistaken_for_admin_agents(self):
        cases = {'/om.slice/om-gov.slice/om-govx-0123456789ab-1.service': 'CE GOVERNED EXECUTOR',
                 '/system.slice/system-om\\x2dgov\\x2dadmission.slice/om-gov-admission@0-1-2.service':
                     'CE ADMIN ADMISSION — ROOT, GOVERNED',
                 '/system.slice/system-om\\x2dgov\\x2dcredential.slice/om-gov-credential@0-1-2.service':
                     'CE CREDENTIAL SERVICE — ROOT, NO NETWORK',
                 '/system.slice/system-om\\x2downer\\x2drequests.slice/om-owner-requests@0-1-2.service':
                     'CE ADMIN ADMISSION — ROOT, GOVERNED',
                 '/system.slice/om-telegram-relay.service': 'CE TELEGRAM RELAY'}
        for cgroup, label in cases.items():
            with self.subTest(cgroup):
                self.assertEqual(om_context.classify(cgroup, 1, 0), label)
        self.assertEqual(om_context.classify('/om.slice/om-gov.slice/om-govx-0123456789ab-1.service', 0, 0),
                         'CE GOVERNED EXECUTOR — ISOLATION MISMATCH')
        for name in __import__('om_install').ADMIN_UNITS:
            self.assertFalse(name.startswith('om-admin-'), name)

    def test_only_a_om_admin_unit_where_systemd_starts_it_is_the_full_privilege_admin_agent(self):
        # The label opens the owner's secrets and sudo guidance (om_secrets.OWNER_MODES): a unit or cgroup
        # that merely carries the name, nested in a sandbox or started in another slice, never gets it.
        agent = 'CE ADMIN AGENT — FULL OWNER PRIVILEGE'
        unit = '/om.slice/om-workloads.slice/om-admin-0123456789ab.service'
        for cgroup in ('0::' + unit, unit, '0::' + unit + '/payload'):
            with self.subTest(cgroup):
                self.assertEqual(om_context.classify(cgroup, 0, 1000), agent)
        borrowed = ('0::/system.slice/om-admin-0123456789ab.service',
                    '0::/user.slice/user-1000.slice/user@1000.service/app.slice/om-admin-0123456789ab.service',
                    '0::/om.slice/om-workloads.slice/om-agent-0123456789ab.service/om-admin-0123456789ab.service',
                    '0::/om.slice/om-gov.slice/om-admin-0123456789ab.service',
                    '0::/om.slice/om-workloads.slice/orca-serve.service/om-admin-0123456789ab.service',
                    '0::/user.slice/om.slice/om-workloads.slice/om-admin-0123456789ab.service',
                    '0::/om.slice/om-workloads.slice/om-admin-0123456789ab.scope',
                    '0::/om.slice/om-workloads.slice/x-om-admin-0123456789ab.service')
        for cgroup in borrowed:
            for nnp in (0, 1):
                with self.subTest(cgroup, nnp=nnp):
                    label = om_context.classify(cgroup, nnp, 1000)
                    self.assertFalse(label.startswith('CE ADMIN AGENT'), label)
                    self.assertNotEqual(label, agent)
        self.assertEqual(om_context.classify(borrowed[2], 1, 1000), 'CE CODING SANDBOX')

    def test_install_writes_the_administrator_and_enables_none_of_it(self):
        import om_install as inst
        docs = inst.admin_documents(support.ROOT / 'kit/templates')
        self.assertIn(inst.ADMIN_SYSUSERS, docs)
        for name in inst.ADMIN_UNITS:
            self.assertIn('/etc/systemd/system/' + name, docs)
        calls = []
        with patch.object(inst, 'DEST', support.ROOT / 'kit'), \
                patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: calls.append(['write', dest])), \
                patch.object(inst, 'run', side_effect=lambda argv, **k: calls.append(argv)), \
                patch.object(inst, 'quiet', side_effect=lambda argv, **k: calls.append(argv)):
            inst.configure_units()
        argvs = [c for c in calls if c[0] != 'write']
        self.assertIn(['systemd-sysusers', inst.ADMIN_SYSUSERS, inst.RELAY_SYSUSERS], argvs)
        # The store exists after install (status works), still stopped and not activated.
        self.assertIn(['/usr/bin/python3', '-I', str(support.ROOT / 'kit/bin/om-admin-settle'), '--init'], argvs)
        self.assertIn('/etc/systemd/system/om-telegram-relay.service', docs)
        for argv in argvs:
            self.assertFalse([w for w in argv if w.startswith(('om-gov', 'om-telegram', 'om-monitor'))], argv)
        self.assertNotIn(['systemctl', 'try-restart', 'om-hermes-broker.socket'], argvs)

    def test_a_changed_broker_socket_is_recreated_once_so_messages_carry_credentials(self):
        import om_install as inst
        calls = []
        with patch.object(inst, 'DEST', support.ROOT / 'kit'), \
                patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: dest == inst.HERMES_BROKER_SOCKET), \
                patch.object(inst, 'run', side_effect=lambda argv, **k: calls.append(argv)), \
                patch.object(inst, 'quiet', side_effect=lambda argv, **k: calls.append(argv)):
            inst.configure_units()
        self.assertEqual(calls.count(['systemctl', 'try-restart', 'om-hermes-broker.socket']), 1)
        self.assertNotIn('enable', [w for argv in calls if 'om-hermes-broker.socket' in argv for w in argv])

    def test_the_broker_socket_passes_credentials_and_the_broker_runs_isolated_python(self):
        sock = (support.ROOT / 'kit/templates/om-hermes-broker.socket').read_text()
        unit = (support.ROOT / 'kit/templates/om-hermes-broker@.service').read_text()
        self.assertIn('PassCredentials=yes', sock)
        self.assertIn('ExecStart=/usr/bin/python3 -I ', unit)
        for name in ('om-gov-admission.socket', 'om-gov-credential.socket'):
            text = (support.ROOT / 'kit/templates' / name).read_text()
            self.assertIn('Accept=yes', text)
        self.assertIn('SocketMode=0600', (support.ROOT / 'kit/templates/om-gov-credential.socket').read_text())
        self.assertIn('PassCredentials=yes', (support.ROOT / 'kit/templates/om-gov-admission.socket').read_text())



class ContinuityTests(AdminCase):
    """4.1.0: how an operation ended reaches the owner without the model, operations read plainly, and a
    resume or an old message does what it says."""

    def test_transient_announcement_marker_failure_keeps_unattempted_row_open(self):
        from om_owner_requests import Requests
        op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
        update = Requests.update
        writes = []
        def fail_once(requests, ident, change):
            writes.append(ident)
            if len(writes) == 1:
                raise OSError('Fixture transient marker failure')
            return update(requests, ident, change)
        with patch.object(Requests, 'update', fail_once), patch.object(self.admin, 'relay') as relay, \
                patch.object(adm, 'announcement', return_value='Fixture announcement'), self.assertLogs(level='WARNING'):
            self.admin.announce(op)
        relay.assert_not_called()
        row = Requests(self.store).rows()[0]
        self.assertEqual(row['state'], 'open')
        self.assertNotIn('attempted_at', row['delivery'])
        self.assertIsNone(row['delivery']['receipt'])
        self.assertEqual(self.store.read(op['id'])['announce_pending'], 'succeeded')

    def test_transient_start_notice_marker_failure_leaves_unstarted_notice_open(self):
        from om_owner_requests import Requests
        op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
        update = Requests.update
        writes = []
        def fail_once(requests, ident, change):
            writes.append(ident)
            if len(writes) == 1:
                raise OSError('Fixture transient marker failure')
            return update(requests, ident, change)
        with patch.object(Requests, 'update', fail_once), patch.object(self.admin, 'relay') as relay, \
                self.assertLogs(level='WARNING'):
            self.admin._notice(op, types.SimpleNamespace(cls='D', notice='Fixture notice'))
        relay.assert_not_called()
        row = Requests(self.store).rows()[0]
        self.assertEqual(row['state'], 'open')
        self.assertNotIn('attempted_at', row['delivery'])
        self.assertIsNone(row['delivery']['receipt'])
        self.assertNotIn('notice', self.store.read(op['id']))
        self.assertEqual(Requests(self.store).settle_notices()['settled'], 1)

    def test_operation_notice_and_announcement_record_attempt_before_relay_io(self):
        from om_owner_requests import Requests
        requests = Requests(self.store, clock=self.admin.wall)
        for announce in (False, True):
            with self.subTest(announce=announce):
                op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
                seen = []
                def relay(req):
                    row = next(r for r in requests.rows() if r['source'].get('op') == op['id'])
                    self.assertTrue(row['delivery']['attempted_at'])
                    self.assertEqual(requests.settle_notices()['settled'], 0)
                    seen.append(row['id'])
                    raise TimeoutError('Fixture unknown send')
                with patch.object(self.admin, 'relay', side_effect=relay):
                    if announce:
                        with patch.object(adm, 'announcement', return_value='Fixture announcement'):
                            self.admin.announce(op)
                    else:
                        self.admin._notice(op, types.SimpleNamespace(cls='D', notice='Fixture notice'))
                self.assertEqual(len(seen), 1)
                row = requests.get(seen[0])
                self.assertEqual(row['state'], 'unknown')
                self.assertIsNone(row['delivery']['receipt'])
                self.assertEqual(requests.settle_notices()['settled'], 0)

    def test_a_notice_settled_before_attempt_never_starts_a_sender(self):
        from om_owner_requests import Requests, record_notice
        requests = Requests(self.store, clock=self.admin.wall)
        op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
        row = record_notice(self.admin, op, 'notice', '<b>OM Hermes</b> · Fixture notice')
        requests.settle_notices()
        with patch.object(self.admin, 'relay', side_effect=AssertionError('No sender after settlement')), \
                self.assertLogs(level='WARNING'):
            self.admin._notice(op, types.SimpleNamespace(cls='D', notice='Fixture notice'))
        self.assertEqual(requests.get(row['id'])['state'], 'superseded')
        self.assertNotIn('attempted_at', requests.get(row['id'])['delivery'])

    def test_marker_write_failure_suppresses_notice_and_announcement_sends(self):
        from om_owner_requests import Requests
        for announce in (False, True):
            with self.subTest(announce=announce):
                op = self.store.create({'capability': 'owner.exec', 'state': 'succeeded'})
                with patch.object(self.admin, 'relay') as relay, \
                        patch.object(Requests, 'update', side_effect=OSError('Fixture marker write failure')), \
                        self.assertLogs(level='WARNING'):
                    if announce:
                        with patch.object(adm, 'announcement', return_value='Fixture announcement'):
                            self.admin.announce(op)
                    else:
                        self.admin._notice(op, types.SimpleNamespace(cls='D', notice='Fixture notice'))
                relay.assert_not_called()
                row = next(r for r in Requests(self.store).rows() if r['source'].get('op') == op['id'])
                self.assertNotIn('attempted_at', row['delivery'])
                if announce:
                    self.assertEqual(self.store.read(op['id'])['announce_pending'], 'succeeded')
                else:
                    self.assertNotIn('notice', self.store.read(op['id']))

    def settle(self, reply, result):
        ident = reply['op']['id']
        folder = self.tmp / 'unit-state' / (ident[3:] + '-1')
        folder.mkdir(parents=True)
        if result is not None:
            (folder / 'result.json').write_text(json.dumps(result))
        return self.admin.settle(ident, 1, service_result='success' if (result or {}).get('ok') else 'exit-code',
                                 state_root=folder.parent)

    def test_a_failed_or_unknown_change_is_told_to_the_owner_in_reply_to_their_message(self):
        self.set_up()
        done = self.settle(self.comment(body='one'), {'ok': True, 'verdict': 'commented', 'native': {}})
        self.assertEqual(done['state'], 'succeeded')
        self.assertEqual([n for n in self.relay.notices() if n['dedupe_key'].startswith('done:')], [],
                         'a quick change that worked is Hermes\'s to report')
        failed = self.settle(self.comment(body='two'), {'ok': False, 'outcome': 'failed', 'verdict': 'GitHub said 404'})
        lost = self.settle(self.comment(body='three'), None)
        notices = [n for n in self.relay.notices() if n['dedupe_key'].startswith('done:')]
        self.assertEqual([n['dedupe_key'] for n in notices], ['done:' + failed['id'] + ':failed', 'done:' + lost['id'] + ':unknown'])
        self.assertEqual({n['reply_to'] for n in notices}, {50}, 'each answers the owner\'s own message')
        self.assertTrue(notices[0]['text_html'].startswith('❌ <b>Failed</b>\n<b>What</b> Comment on an issue or pull request\n'
                                                           '<b>Why</b> GitHub said 404\n\n<i>OM Hermes · Changed '))
        self.assertNotIn('github.issue.comment', notices[0]['text_html'], 'no internal ids in what the owner reads')
        self.assertIn('unknown outcome', notices[1]['text_html'])
        self.assertEqual(self.store.read(failed['id'])['announced'], {'failed': None})

    def test_an_undelivered_notice_is_sent_by_the_sweep_once(self):
        self.set_up()
        reply = self.comment(body='one')
        real = self.relay.__call__

        def down(req):
            if req['op'] == 'notice.send':
                raise OSError('relay restarting')
            return real(req)
        self.admin.relay = down
        op = self.settle(reply, {'ok': False, 'outcome': 'failed', 'verdict': 'refused'})
        self.assertEqual(self.store.read(op['id'])['announce_pending'], 'failed')
        self.admin.relay = self.relay
        with patch.object(adm.c, 'iso_now', return_value=__import__('datetime').datetime.fromisoformat(
                self.store.read(op['id'])['updated_at'])):
            self.assertEqual(self.admin.announce_pending(), 1)
            self.assertEqual(self.admin.announce_pending(), 0)
        self.assertNotIn('announce_pending', self.store.read(op['id']))
        self.assertEqual(len([n for n in self.relay.notices() if n['dedupe_key'].startswith('done:')]), 1)

    def test_inbox_failure_still_sends_completion_and_keeps_failed_send_retry(self):
        self.set_up()
        reply = self.comment(body='Inbox failure fixture.')
        with patch('om_owner_requests.record_notice', side_effect=OSError('inbox unavailable')), \
                patch.object(self.admin, 'relay', side_effect=OSError('relay restarting')), \
                self.assertLogs(level='WARNING') as logs:
            op = self.settle(reply, {'ok': False, 'outcome': 'failed', 'verdict': 'refused'})
        self.assertEqual(op['state'], 'failed')
        self.assertEqual(self.store.read(op['id'])['announce_pending'], 'failed')
        self.assertIn('Owner-request notice record failed', logs.output[0])
        with patch('om_owner_requests.record_notice', side_effect=ValueError('inbox still unavailable')), \
                self.assertLogs(level='WARNING'), patch.object(adm.c, 'iso_now', return_value=
                    __import__('datetime').datetime.fromisoformat(self.store.read(op['id'])['updated_at'])):
            self.assertEqual(self.admin.announce_pending(), 1)
            self.assertEqual(self.admin.announce_pending(), 0)
        self.assertNotIn('announce_pending', self.store.read(op['id']))
        notices = [n for n in self.relay.notices() if n['dedupe_key'].startswith('done:')]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['reply_to'], 50)

    def test_inbox_settlement_failure_never_loses_the_completion_receipt(self):
        self.set_up()
        reply = self.comment()
        with patch('om_owner_requests.Requests.settle', side_effect=OSError('inbox write failed')), \
                self.assertLogs(level='WARNING') as logs:
            op = self.settle(reply, {'ok': False, 'outcome': 'failed', 'verdict': 'refused'})
        self.assertEqual(self.store.read(op['id'])['announced'], {'failed': None})
        self.assertNotIn('announce_pending', self.store.read(op['id']))
        self.assertIn('Owner-request notice settlement failed', logs.output[0])

    def test_a_notice_the_settle_never_sent_goes_out_with_the_next_sweep_within_a_day(self):
        # Review (lifecycle m2): a crash between settle and notice left no retry flag; retries never aged out.
        import datetime
        self.set_up()
        op = self.settle(self.comment(body='one'), {'ok': False, 'outcome': 'failed', 'verdict': 'refused'})
        self.store.update(op['id'], lambda o: o.pop('announced', None))       # as if the settle had died
        ended = datetime.datetime.fromisoformat(self.store.read(op['id'])['steps'][-1]['settled_at'])
        self.assertTrue(adm.needs_announcement(self.store.read(op['id']), ended))
        self.assertFalse(adm.needs_announcement(self.store.read(op['id']), ended + datetime.timedelta(days=2)))
        before = len(self.relay.notices())
        self.assertEqual(self.admin.announce_pending(ended), 1)
        self.assertEqual(len(self.relay.notices()), before + 1)
        self.assertFalse(adm.needs_announcement(self.store.read(op['id']), ended))

    def test_which_endings_are_announced(self):
        def op(capability, state, kind='hermes-gateway', args=None, seconds=0, notices=1, steps=True):
            settled = '2026-10-06T10:%02d:%02d+00:00' % divmod(seconds, 60)
            return {'id': 'op-0123456789ab', 'capability': capability, 'state': state, 'verdict': 'v',
                    'initiator': {'kind': kind}, 'args': args or {}, 'notices': notices,
                    'steps': [{'n': 1, 'started_at': '2026-10-06T10:00:00+00:00', 'settled_at': settled}] if steps else []}
        said = adm.announcement
        self.assertEqual(said(op('dev.orca.maintain', 'succeeded', args={'action': 'update'})),
                         '✅ <b>Delivered</b>\n<b>What</b> Orca maintenance (update)\n<b>Result</b> Completed: v\n\n'
                         '<i>OM Hermes</i>')      # its step names no state, so no change time is proved
        self.assertIsNotNone(said(op('dev.release.install', 'succeeded')))
        self.assertIsNone(said(op('dev.orca.maintain', 'succeeded', kind='owner-cli')), 'the owner ran it at the terminal')
        self.assertIsNone(said(op('dev.host.check', 'failed')), 'a read answers in its own reply')
        self.assertIsNone(said(op('owner.exec', 'failed', seconds=5)), 'Hermes had that answer in its reply')
        self.assertIsNotNone(said(op('owner.exec', 'failed', seconds=300)), 'one that outlived the reply')
        self.assertIsNotNone(said(op('owner.file.send', 'unknown', seconds=5)), 'unknown is always said')
        # Review (delta N17, N9): a slow waited success is said; a launch refusal and a 4.0.1 operation are not.
        self.assertIsNotNone(said(op('owner.exec', 'succeeded', seconds=300)))
        self.assertIsNone(said(op('owner.exec', 'succeeded', seconds=5)))
        self.assertIsNone(said(op('owner.exec', 'failed', steps=False)), 'refused before any step: Hermes was told')
        self.assertIsNone(said(op('dev.release.install', 'succeeded', notices=None)), 'admitted before 4.1.0')

    def test_completion_copy_preserves_internal_bodies_and_uses_readable_names(self):
        ident = 'op-0123456789ab'
        op = {'id': ident, 'state': 'failed', 'notices': 1, 'verdict': 'Fixture reason <&>',
              'steps': [{'state': 'failed'}]}
        for kind, cap, label, internal in (
            ('hermes-gateway', 'github.issue.comment', 'Comment on an issue or pull request',
             '<b>OM Hermes</b> · Comment on an issue or pull request failed: Fixture reason &lt;&amp;&gt;'),
            ('owner-card', 'github.issue.comment', 'Comment on an issue or pull request',
             '<b>OS</b> · The confirmed operation github.issue.comment (' + ident
             + ') failed: Fixture reason &lt;&amp;&gt;'),
            ('typed-caller', 'dev.roles.switch', 'Switch or bring back the Director or repository leads',
             '<b>OS</b> · Role switch ' + ident + ' failed. Fixture reason &lt;&amp;&gt;'),
        ):
            with self.subTest(kind=kind):
                row = dict(op, capability=cap, initiator={'kind': kind})
                self.assertEqual(adm.announcement(row, render=False), internal)
                visible = adm.announcement(row)
                sender = 'OM Hermes' if kind == 'hermes-gateway' else 'OS'
                self.assertEqual(visible.splitlines(), ['❌ <b>Failed</b>', '<b>What</b> ' + label,
                                                        '<b>Why</b> Fixture reason &lt;&amp;&gt;', '', '<i>' + sender + '</i>'])
                released = adm.announcement(row, released=True)
                self.assertIn(internal.partition(' · ')[2], released)
                self.assertTrue(released.endswith('\n<b>Operation</b> <code>' + ident + '</code>'))
                self.assertNotIn(ident, visible)
                self.assertNotIn(cap, visible)

    def test_completion_time_requires_proof_of_the_announced_state(self):
        from datetime import datetime
        op = {'id': 'op-0123456789ab', 'capability': 'github.issue.comment', 'state': 'failed', 'notices': 1,
              'initiator': {'kind': 'hermes-gateway'}, 'updated_at': '2026-10-07T11:30:00+00:00'}
        step = {'state': 'failed', 'settled_at': '2026-10-06T10:03:00+00:00'}
        transition = {'state': 'failed', 'at': '2026-10-06T10:04:00+00:00'}
        transition_shown = support.configured_time(datetime.fromisoformat(transition['at'])).day_hhmm
        step_shown = support.configured_time(datetime.fromisoformat(step['settled_at'])).day_hhmm
        for name, history, steps, shown in (
            ('matching transition', [{'state': 'running'}, transition], [step], transition_shown),
            ('matching material settlement', [], [step], step_shown),
            ('different transition', [{'state': 'unknown', 'at': transition['at']}], [step], None),
            ('missing time', [{'state': 'failed'}], [{'state': 'failed'}], None),
            ('invalid time', [dict(transition, at='not a time')], [step], None),
            ('date only', [dict(transition, at='2026-10-06')], [step], None),
            ('different settlement', [], [dict(step, state='succeeded')], None),
            ('later readback', [], [step, dict(step, kind='readback')], None),
        ):
            with self.subTest(name=name):
                visible = adm.announcement(dict(op, history=history, steps=steps))
                self.assertEqual(visible.splitlines()[-1],
                                 '<i>OM Hermes' + (' · Changed ' + shown if shown else '') + '</i>')
                self.assertNotIn('Changed', adm.announcement(dict(op, history=history, steps=steps), released=True))

    def test_resume_says_when_nothing_was_stopped(self):
        self.set_up()
        reply = self.admin.request({'v': 3, 'capability': 'admin.resume', 'args': {'reason': 'owner: resume'}},
                                   {'kind': 'owner', 'peer': 'owner', 'session': 'owner-ssh'})
        self.assertIs(reply['changed'], False)
        self.assertIn('dev.orca.maintain', reply['note'])

    def test_a_change_never_acts_on_a_named_message_older_than_a_day(self):
        self.set_up()
        self.relay.messages.append(dict(self.relay.messages[0], update_id=800, message_id=10, date=1790003600 - 86401))
        with self.assertRaises(adm.Refusal) as e:
            self.comment(source={'kind': 'telegram', 'update_id': 800})
        self.assertEqual(e.exception.code, 'source_stale')
        self.assertEqual(self.comment(source={'kind': 'telegram', 'update_id': 900})['op']['state'], 'running')

    def test_operations_read_plainly_with_their_result(self):
        import om_hermes_broker as b
        self.set_up()
        failed = self.settle(self.comment(body='one'), {'ok': False, 'outcome': 'failed', 'verdict': 'GitHub said 404'})
        running = self.comment(body='two')['op']
        out = b.admin_ops(self.admin, {'op': failed['id']})
        self.assertEqual(out['operations'][0]['status'], 'failed')
        self.assertEqual(out['result']['verdict'], 'GitHub said 404')
        self.assertEqual([o['id'] for o in b.admin_ops(self.admin, {'open': True})['operations']], [running['id']])
        ticks = []
        out = b.admin_ops(self.admin, {'op': running['id'], 'wait_seconds': 10}, sleep=ticks.append,
                          clock=iter(range(0, 100, 3)).__next__)
        self.assertEqual(out['operations'][0]['status'], 'running')
        self.assertEqual(len(ticks), 3, 'it watched for about ten seconds, then answered')


class StopControlFailClosedTests(AdminCase):
    """#686: missing or unreadable protected Stop/control state fails closed across write paths."""

    def _inject_state_open_error(self, error, *, when=lambda: True, once=False):
        real_open = os.open
        failed = False

        def failing_open(path, flags, *args, **kwargs):
            nonlocal failed
            if pathlib.Path(path) == self.store.state_path and (not once or not failed) and when():
                failed = True
                raise error
            return real_open(path, flags, *args, **kwargs)

        return patch.object(st.os, 'open', side_effect=failing_open)

    def _comment_repo(self, repo, body, number=62):
        return self.ask({'v': 3, 'capability': 'github.issue.comment',
                         'args': {'repo': repo, 'number': number, 'body': body},
                         'source': {'kind': 'telegram'}})

    def _sealed_input_fd(self, payload=b'secret-input-fixture'):
        import fcntl
        fd = os.memfd_create('om-test-input', os.MFD_ALLOW_SEALING)
        os.write(fd, payload)
        os.lseek(fd, 0, os.SEEK_SET)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW)
        self.addCleanup(lambda: os.close(fd))
        return fd

    def test_enoent_and_eio_after_setup_refuse_every_write_path_without_side_effects(self):
        self.set_up()
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}

        # Prepare real writer-path fixtures before injecting state faults.
        running = self.comment(body='running-op')['op']
        waiting_resp = self.comment(body='waiting-op')
        self.assertEqual(waiting_resp['run'], 'waiting')
        waiting = waiting_resp['op']

        # Prepare a real unknown op for resolve/readback/reconcile.
        unknown = self._comment_repo(POD_REPO, 'unknown-op')['op']
        state_root = self.tmp / 'exec-state-unknown'
        state_root.mkdir()
        self.admin.settle(unknown['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(self.store.read(unknown['id'])['state'], 'unknown')

        # Prepare a real waiting-input op for input_deliver.
        input_op = self.store.create({
            'capability': 'secrets.input', 'class': 'M',
            'args': {'alias': 'vault-x', 'field': 'token'},
            'state': 'running', 'epoch': self.store.state()['epoch'],
            'plan': {'capability': 'secrets.input', 'class': 'M', 'family': 'X',
                     'args': {'alias': 'vault-x', 'field': 'token'}, 'targets': 'vault', 'effect': 'save',
                     'locks': [], 'audience': []},
            'steps': [],
            'input': {'state': 'waiting', 'prompt': 77, 'expires_at': int(self.admin.wall()) + 600},
            'initiator': {'kind': 'hermes-gateway', 'peer': 'hermes'},
            'source': {'kind': 'telegram', 'update_id': 900},
        })
        input_op = self.store.update(input_op['id'], lambda o: o.update(plan_digest=adm.plan_digest(o['plan'])))

        # Prepare a real executor receipt for settle() testing.
        settle_root = self.tmp / 'exec-state-settle'
        settle_folder = settle_root / (running['id'][3:] + '-1')
        settle_folder.mkdir(parents=True)
        (settle_folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'commented'}))

        # Prepare a real complete() front op.
        front_op = self.store.create({
            'capability': 'task.read_file', 'class': 'O', 'args': {}, 'state': 'starting',
            'epoch': self.store.state()['epoch'], 'steps': [],
            'initiator': {'kind': 'owner', 'peer': 'owner'}, 'source': {'kind': 'owner-cli'},
        })

        saved_state = self.store.state_path.read_bytes()
        for fault_kind in ('enoent', 'eio'):
            with self.subTest(fault=fault_kind):
                # Snapshot before injecting fault.
                before_ops = {p.name: p.read_bytes() for p in sorted(self.store.ops.glob('*'))}
                before_launches = len(self.launches())
                src_dir = self.store.root / 'src'
                before_src = sorted(p.name for p in src_dir.glob('*')) if src_dir.exists() else []

                if fault_kind == 'enoent':
                    self.store.state_path.unlink()
                    ctx = contextlib.nullcontext()
                else:
                    self.store.state_path.write_bytes(saved_state)
                    ctx = self._inject_state_open_error(OSError(errno.EIO, 'synthetic disk I/O error'))

                try:
                    with ctx:
                        # 1. Ordinary request admission.
                        with self.assertRaises(adm.Refusal) as e:
                            self._comment_repo(f'{adm.c.GITHUB_USER}/example.com', 'must-refuse-' + fault_kind)
                        self.assertEqual(e.exception.code, 'control_state_unavailable')
                        self.assertIn('setup apply', str(e.exception))

                        # launch_step() normal and readback.
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.launch_step(self.store.read(running['id']), caps.get('github.issue.comment'))
                        self.assertEqual(e.exception.code, 'control_state_unavailable')
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.launch_step(self.store.read(unknown['id']), caps.get('github.issue.comment'), kind='readback')
                        self.assertEqual(e.exception.code, 'control_state_unavailable')

                        # 4. complete().
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.complete(front_op['id'], True, 'done', {'ok': True})
                        self.assertEqual(e.exception.code, 'control_state_unavailable')

                        # 5. settle() retains the executor folder. An I/O fault also records a deferred settlement.
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.settle(running['id'], 1, service_result='success', exit_status='0', state_root=settle_root)
                        self.assertEqual(e.exception.code, 'control_state_unavailable')
                        self.assertTrue((settle_folder / 'result.json').is_file())

                        # 6. resolve() — must fail closed with control_state_unavailable (never settlement_binding_changed).
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
                        self.assertEqual(e.exception.code, 'control_state_unavailable')

                        # 7. reconcile() and readback_remote().
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.reconcile()
                        self.assertEqual(e.exception.code, 'control_state_unavailable')
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.readback_remote(unknown['id'], force=True)
                        self.assertEqual(e.exception.code, 'control_state_unavailable')

                        # 8. Control writes: stop, resume, cancel, start_waiting, /os_stop, /om_resume.
                        for fn in (
                            lambda: self.admin.stop('owner', 'test stop'),
                            lambda: self.admin.resume('owner', 'test resume'),
                            lambda: self.admin.cancel(running['id'], owner),
                            lambda: self.admin.command({'v': 1, 'op': 'relay.command', 'update_id': 910, 'from_id': OWNER_TG,
                                                        'chat_id': OWNER_TG, 'message_id': 1, 'command': 'os_stop', 'received_at': 1}),
                            lambda: self.admin.command({'v': 1, 'op': 'relay.command', 'update_id': 911, 'from_id': OWNER_TG,
                                                        'chat_id': OWNER_TG, 'message_id': 2, 'command': 'om_resume', 'received_at': 1}),
                        ):
                            with self.assertRaises(adm.Refusal) as e:
                                fn()
                            self.assertEqual(e.exception.code, 'control_state_unavailable')

                        # 9. input_deliver().
                        fd = self._sealed_input_fd()
                        delivered = self.admin.input_deliver(
                            {'v': 1, 'op': 'pm.input.deliver', 'request_id': input_op['id'],
                             'update_id': 950, 'prompt_message_id': 77}, [fd])
                        self.assertEqual((delivered['ok'], delivered['used'], delivered['error']),
                                         (False, False, 'control_state_unavailable'))

                        # 10. Direct Store writers and init().
                        for store_fn in (
                            lambda: self.store.update_state(lambda s: s.update(mode='normal')),
                            lambda: self.store.update_state_if_changed(lambda s: s.update(mode='normal')),
                            lambda: self.store.set_mode('stopped', by='test'),
                            lambda: self.store.bump_epoch(by='test', reason='bump'),
                            lambda: self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'args': {}, 'state': 'requested'}),
                            lambda: self.store.prune(),
                            lambda: self.store.init(),
                        ):
                            with self.assertRaises(st.ControlStateError) as se:
                                store_fn()
                            self.assertIn('setup apply', str(se.exception))

                        if fault_kind == 'enoent':
                            self.assertFalse(self.store.state_path.exists())
                        after_ops = {p.name: p.read_bytes() for p in sorted(self.store.ops.glob('*'))}
                        if fault_kind == 'eio':
                            held = self.store.read(running['id'])
                            self.assertEqual(held['state'], 'unknown')
                            self.assertTrue(held['reserved'])
                            self.assertNotIn('settled_at', held['steps'][0])
                            self.assertEqual(self.admin.result(running['id'], 1)['verdict'], 'commented')
                            del after_ops[running['id'] + '.result.1.json']
                            del after_ops[running['id'] + '.json']
                            del before_ops[running['id'] + '.json']
                        self.assertEqual(after_ops, before_ops)
                        self.assertEqual(len(self.launches()), before_launches)
                        after_src = sorted(p.name for p in src_dir.glob('*')) if src_dir.exists() else []
                        self.assertEqual(after_src, before_src)
                        self.assertEqual(waiting['state'], 'planned')
                finally:
                    self.store.state_path.write_bytes(saved_state)

    def test_malformed_symlink_and_fifo_control_state_fail_closed_without_blocking(self):
        self.set_up()
        saved_state = self.store.state_path.read_bytes()
        try:
            # Bogus mode rejected by both Store.state() and Admin._gate().
            bad = json.loads(saved_state)
            bad['mode'] = 'bogus'
            st.write_atomic(self.store.state_path, st.canonical(bad))
            with self.assertRaises(st.ControlStateError):
                self.store.state()
            with self.assertRaises(adm.Refusal) as e:
                self.comment(body='bogus-mode')
            self.assertEqual(e.exception.code, 'control_state_unavailable')

            # Symlink rejected.
            target = self.tmp / 'elsewhere.json'
            target.write_bytes(saved_state)
            self.store.state_path.unlink()
            self.store.state_path.symlink_to(target)
            with self.assertRaises(st.ControlStateError):
                self.store.state()

            # FIFO rejected without blocking.
            self.store.state_path.unlink()
            os.mkfifo(self.store.state_path)
            with self.assertRaises(st.ControlStateError):
                self.store.state()
        finally:
            if os.path.lexists(self.store.state_path):
                self.store.state_path.unlink()
            self.store.state_path.write_bytes(saved_state)

    def test_ordinary_settlement_preserves_outcomes_before_stop_sweep_and_refuses_missing_state(self):
        self.set_up()
        state_root = self.tmp / 'pending-sweep-state'
        state_root.mkdir()

        # Without a recorded cancellation, ordinary outcomes still follow the executor receipt.
        op1 = self._comment_repo(OS_REPO, 'stop-no-dispatch')['op']
        f1 = state_root / (op1['id'][3:] + '-1')
        f1.mkdir()
        (f1 / 'result.json').write_text(json.dumps({'ok': False, 'outcome': 'not-dispatched', 'verdict': 'stopped before send'}))
        self.store.set_mode('stopped', by='owner', reason='durable stop before sweep')
        self.assertEqual(self.store.read(op1['id'])['state'], 'running')  # sweep still pending
        settled1 = self.admin.settle(op1['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(settled1['state'], 'failed')
        self.assertNotIn('cancel', self.store.read(op1['id']))
        self.store.set_mode('normal', by='owner', reason='resume 1')

        # The success receipt also settles using the ordinary outcome.
        op2 = self._comment_repo(POD_REPO, 'stop-after-effect')['op']
        f2 = state_root / (op2['id'][3:] + '-1')
        f2.mkdir()
        (f2 / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'comment posted'}))
        self.store.set_mode('stopped', by='owner', reason='durable stop before sweep 2')
        self.assertEqual(self.store.read(op2['id'])['state'], 'running')
        settled2 = self.admin.settle(op2['id'], 1, service_result='success', exit_status='0', state_root=state_root)
        self.assertEqual(settled2['state'], 'succeeded')
        self.assertNotIn('cancel', self.store.read(op2['id']))

        # 3. Missing state.json while durable Stop + pending sweep are active refuses settle with zero write effects.
        self.store.set_mode('normal', by='owner', reason='resume 2')
        op3 = self._comment_repo(f'{adm.c.GITHUB_USER}/example.com', 'stop-then-enoent')['op']
        f3 = state_root / (op3['id'][3:] + '-1')
        f3.mkdir()
        (f3 / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'comment posted'}))
        self.store.set_mode('stopped', by='owner', reason='durable stop before enoent')
        saved_stopped = self.store.state_path.read_bytes()
        before_op3 = self.store.path_of(op3['id']).read_bytes()
        self.store.state_path.unlink()
        try:
            with self.assertRaises(adm.Refusal) as e:
                self.admin.settle(op3['id'], 1, service_result='success', exit_status='0', state_root=state_root)
            self.assertEqual(e.exception.code, 'control_state_unavailable')
            self.assertEqual(self.store.path_of(op3['id']).read_bytes(), before_op3)
            self.assertFalse((self.store.ops / (op3['id'] + '.result.1.json')).exists())
            self.assertTrue((f3 / 'result.json').is_file())
        finally:
            self.store.state_path.write_bytes(saved_stopped)

    def test_eagain_on_protected_state_read_is_needs_check_and_distinct_from_real_lock_busy(self):
        from om_admin_fam_pod import exclusive
        self.set_up()
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}

        unknown = self.comment(body='eagain-target')['op']
        state_root = self.tmp / 'eagain-unknown'
        state_root.mkdir()
        self.admin.settle(unknown['id'], 1, service_result='exit-code', exit_status='1', state_root=state_root)
        self.assertEqual(self.store.read(unknown['id'])['state'], 'unknown')
        before_unknown = self.store.path_of(unknown['id']).read_bytes()

        # 1. EAGAIN opening state.json -> needs-a-check, NEVER BlockingIOError / settlement_busy.
        with self._inject_state_open_error(BlockingIOError(errno.EAGAIN, 'resource temporarily unavailable')):
            with self.assertRaises(st.ControlStateError) as se:
                self.store.state()
            self.assertEqual(se.exception.reason, 'read_eagain')
            self.assertTrue(se.exception.needs_check)
            self.assertNotIsInstance(se.exception, BlockingIOError)
            self.assertIn('needs a check', str(se.exception))
            self.assertEqual(adm.internal_refusal(se.exception)['error'], 'control_state_needs_check')

            with self.assertRaises(adm.Refusal) as e:
                self._comment_repo(POD_REPO, 'eagain-admit')
            self.assertEqual(e.exception.code, 'control_state_needs_check')

            with self.assertRaises(adm.Refusal) as e:
                self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
            self.assertEqual(e.exception.code, 'control_state_needs_check')
            self.assertIn('needs a check', str(e.exception))
            self.assertEqual(self.store.path_of(unknown['id']).read_bytes(), before_unknown)

        # A store lock open fault does not reach flock.
        real_open = os.open

        def lock_open_eagain(path, flags, *args, **kwargs):
            if pathlib.Path(path) == self.store.lock_path:
                raise BlockingIOError(errno.EAGAIN, 'lock open eagain')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(st.os, 'open', side_effect=lock_open_eagain):
            res = self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
        self.assertEqual((res['outcome'], res['reason']['code']), ('refused', 'settlement_binding_changed'))
        self.assertEqual(self.store.path_of(unknown['id']).read_bytes(), before_unknown)

        # 3. Genuine nonblocking flock contention -> st.LockBusy -> settlement_busy.
        with self.store.lock():
            with self.assertRaises(st.LockBusy):
                with self.store.lock(_blocking=False):
                    self.fail('contended try-lock must raise LockBusy')
            res = self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
        self.assertEqual((res['outcome'], res['reason']['code']), ('refused', 'settlement_busy'))
        with exclusive(self.admin, unknown['id']) as held:
            self.assertTrue(held)
            res = self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
        self.assertEqual((res['outcome'], res['reason']['code']), ('refused', 'settlement_busy'))
        self.assertEqual(self.store.path_of(unknown['id']).read_bytes(), before_unknown)

        # 4. Healthy resolve still commits, and its recorded receipt stays readable even if state.json later disappears.
        settled = self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
        self.assertEqual(settled['outcome'], 'failed')
        saved_state = self.store.state_path.read_bytes()
        self.store.state_path.unlink()
        try:
            replay = self.admin.resolve(unknown['id'], 'failed', owner, 'replay')
            self.assertEqual((replay['outcome'], replay['reason']['code']), ('failed', 'settlement_already_recorded'))
        finally:
            self.store.state_path.write_bytes(saved_state)

    def test_ordinary_settle_checks_state_under_lock_before_writing_result_sidecar(self):
        """An unreadable locked Stop record leaves the executor receipt available for settlement."""
        self.set_up()
        state_root = self.tmp / 'a61-results'
        state_root.mkdir()
        for idx, (fault_kind, fault, expected_code) in enumerate((
            ('enoent', FileNotFoundError(errno.ENOENT, 'missing'), 'control_state_unavailable'),
            ('eio', OSError(errno.EIO, 'io error'), 'control_state_unavailable'),
            ('eagain', BlockingIOError(errno.EAGAIN, 'try again'), 'control_state_needs_check'),
        ), start=1):
            with self.subTest(fault=fault_kind):
                if self.store.state()['mode'] != 'normal':
                    self.store.set_mode('normal', by='owner', reason='resume ' + fault_kind)
                op = self._comment_repo(POD_REPO, 'a61-' + fault_kind)['op']
                folder = state_root / (op['id'][3:] + '-1')
                folder.mkdir()
                (folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'comment posted'}))
                # Durable Stop committed with sweep held.
                self.store.set_mode('stopped', by='owner', reason='stop before sweep ' + fault_kind)
                before_op = self.store.path_of(op['id']).read_bytes()
                sidecar = self.store.ops / (op['id'] + '.result.1.json')
                real_open = os.open
                opens = {'count': 0}

                def fail_first_state_open(path, *args, **kwargs):
                    if pathlib.Path(path) == self.store.state_path:
                        opens['count'] += 1
                        if opens['count'] == 1:
                            raise fault
                    return real_open(path, *args, **kwargs)

                with patch.object(st.os, 'open', side_effect=fail_first_state_open):
                    with self.assertRaises(adm.Refusal) as e:
                        self.admin.settle(op['id'], 1, service_result='success', exit_status='0', state_root=state_root)
                self.assertEqual(e.exception.code, expected_code)
                if fault_kind == 'enoent':
                    self.assertEqual(opens['count'], 1)
                    self.assertEqual(self.store.path_of(op['id']).read_bytes(), before_op)
                    self.assertFalse(sidecar.exists())
                else:
                    held = self.store.read(op['id'])
                    self.assertEqual(held['state'], 'unknown')
                    self.assertNotIn('settled_at', held['steps'][0])
                    self.assertTrue(sidecar.exists())
                self.assertTrue((folder / 'result.json').is_file())

                # A healthy read allows the normal settlement to write the sidecar.
                settled = self.admin.settle(op['id'], 1, service_result='success', exit_status='0', state_root=state_root)
                self.assertEqual(settled['state'], 'succeeded')
                self.assertTrue(sidecar.is_file())

    def test_real_stop_preserves_an_ahead_witness_when_its_open_fails(self):
        self.set_up()
        current = self.store.state()
        replace = os.replace

        def fail_state_replace(src, dst):
            if pathlib.Path(dst) == self.store.state_path:
                raise OSError(errno.EIO, 'state rename failed')
            return replace(src, dst)

        with patch.object(os, 'replace', side_effect=fail_state_replace), self.assertRaises(OSError):
            self.admin.stop('owner', 'initial stop')
        witness = self.store.witness_path.read_bytes()
        self.assertEqual(json.loads(witness)['epoch'], current['epoch'] + 1)
        self.assertEqual(self.store.state(), current)
        real_open = os.open

        def fail_witness_open(path, flags, *args, **kwargs):
            if pathlib.Path(path) == self.store.witness_path:
                raise OSError(errno.EIO, 'witness read failed')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=fail_witness_open):
            with self.assertRaises(st.ControlStateError) as sync_refused:
                self.store.update_state_if_changed(lambda state: None)
            with self.assertRaises(adm.Refusal):
                self.admin.stop('owner', 'stop with unreadable witness')
        self.assertEqual(sync_refused.exception.reason, 'unreadable')
        self.assertEqual(self.store.witness_path.read_bytes(), witness)
        self.assertEqual(self.store.state(), current)

        self.admin.stop('owner', 'healthy retry')
        state = self.store.state()
        self.assertEqual((state['mode'], state['epoch']), ('stopped', current['epoch'] + 1))
        self.assertEqual(self.store.witness_path.read_bytes(), witness)

    def test_damaged_or_foreign_witness_refuses_new_effects_before_launch(self):
        self.set_up()
        good = self.store.witness_path.read_bytes()
        before = self.launches()
        foreign = json.dumps(dict(json.loads(good), instance='f' * 32)).encode()
        for label, bad in (('damaged', b'{not json'), ('foreign', foreign)):
            with self.subTest(label):
                st.write_atomic(self.store.witness_path, bad)
                with self.assertRaises(adm.Refusal):
                    self.comment(body='witness ' + label)
                self.assertEqual(self.launches(), before)
        st.write_atomic(self.store.witness_path, good)

    def test_admission_refuses_before_launch_if_first_publication_cannot_read_control(self):
        self.set_up()
        before = self.launches()
        for err_no in (errno.EAGAIN, errno.EIO):
            with self.subTest(errno=err_no):
                body = 'new comment ' + str(err_no)
                requested = lambda: [op for op in self.store.list(states={'requested'})
                                     if op['args']['body'] == body]
                with self._inject_state_open_error(OSError(err_no, 'admission publication'),
                                                   when=requested, once=True):
                    with self.assertRaises(adm.Refusal) as refused:
                        self.comment(body=body)
                self.assertEqual(refused.exception.code, 'control_state_needs_check')
                [op] = requested()
                self.assertEqual(op['steps'], [])
                self.assertNotIn('reserved', op)
        self.assertEqual(self.launches(), before)

    def test_step_booking_publication_fault_refuses_launch_and_preserves_reservation(self):
        self.set_up()
        before = self.launches()
        cap = caps.get('github.issue.comment')
        for reserved in (False, True):
            with self.subTest(reserved=reserved):
                with patch.object(self.admin, '_start', side_effect=lambda op, cap, **kw: op):
                    op = self.comment(body='book a comment ' + str(reserved))
                if reserved:
                    op = self.store.update(op['id'], lambda o: o.update(reserved=True))
                booked = lambda: bool(self.store.read(op['id'])['steps'])
                with self._inject_state_open_error(BlockingIOError(errno.EAGAIN, 'step publication'),
                                                   when=booked, once=True):
                    with self.assertRaises(adm.Refusal) as refused:
                        self.admin.launch_step(op, cap)
                self.assertEqual(refused.exception.code, 'control_state_needs_check')
                persisted = self.store.read(op['id'])
                self.assertEqual(persisted.get('reserved'), op.get('reserved'))
                self.assertEqual([step['state'] for step in persisted['steps']], ['starting'])
                self.assertEqual(self.launches(), before)

    def test_reservation_survives_its_own_best_effort_publication_fault(self):
        self.set_up()
        faults = []

        def reserved():
            rows = self.store.list(states={'planned'})
            if rows and rows[0].get('reserved') and not faults:
                faults.append(rows[0]['id'])
                return True
            return False

        with self._inject_state_open_error(BlockingIOError(errno.EAGAIN, 'reserve publication'), when=reserved):
            op = self.comment(body='reserve a comment')['op']
        self.assertEqual(faults, [op['id']])
        self.assertEqual(self.store.read(op['id'])['state'], 'running')
        self.assertEqual(len(self.launches()), 1)

    def test_post_reservation_front_publication_remains_best_effort(self):
        self.set_up()
        chat = dict(self.hermes('hermes-chat'), unit='om-hermes-chat-1.service')
        faults = []

        def starting():
            rows = self.store.list(states={'starting'})
            if rows and not faults:
                faults.append(rows[0]['id'])
                return True
            return False

        with self._inject_state_open_error(BlockingIOError(errno.EAGAIN, 'front publication'), when=starting):
            reply = self.ask({'v': 3, 'capability': 'work.handover', 'source': {'kind': 'chat'},
                              'args': {'summary': 'Please handle the requested work.'}}, chat)
        self.assertEqual(faults, [reply['op']['id']])
        self.assertEqual((reply['run'], reply['started']), ('front-detached', True))
        self.assertEqual(len(self.launches()), 1)

    def test_resolve_still_starts_waiters_when_publication_cannot_read_stop_state(self):
        self.set_up()
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}
        unknown = self.comment(body='blocker')['op']
        self.admin.settle(unknown['id'], 1, service_result='exit-code', exit_status='1', state_root=self.tmp / 'absent')
        waiting = self.comment(body='waiter')
        self.assertEqual(waiting['run'], 'waiting')
        before = self.launches()
        publish = self.store._publish
        faults = []

        def publish_with_fault(*args):
            if not faults and self.store.read(unknown['id']).get('settlement'):
                faults.append(True)
                with self._inject_state_open_error(BlockingIOError(errno.EAGAIN, 'settlement publication')):
                    return publish(*args)
            return publish(*args)

        with patch.object(self.store, '_publish', side_effect=publish_with_fault):
            settled = self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
        self.assertEqual(faults, [True])
        self.assertEqual(settled['outcome'], 'failed')
        self.assertEqual(len(self.launches()), len(before) + 1)
        self.assertEqual(self.store.read(waiting['op']['id'])['state'], 'running')
        self.assertEqual(self.store.read(unknown['id'])['state'], 'failed')
        replay = self.admin.resolve(unknown['id'], 'failed', owner, 'checked')
        self.assertEqual(replay['reason']['code'], 'settlement_already_recorded')
        self.assertEqual(len(self.launches()), len(before) + 1)

    def test_resolve_preserves_durability_readback_after_directory_open_eagain(self):
        self.set_up()
        owner = {'kind': 'owner', 'peer': 'owner', 'session': 'session-7.scope'}
        op = self.comment(body='resolution durability')['op']
        self.admin.settle(op['id'], 1, service_result='exit-code', exit_status='1', state_root=self.tmp / 'absent')
        real_open = os.open

        def fail_ops_open(path, flags, *args, **kwargs):
            if pathlib.Path(path) == self.store.ops and flags & os.O_DIRECTORY:
                raise BlockingIOError(errno.EAGAIN, 'settlement directory open fault')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=fail_ops_open):
            result = self.admin.resolve(op['id'], 'failed', owner, 'checked')
        self.assertEqual((result['outcome'], result['reason']['code']),
                         ('pending', 'settlement_durability_unconfirmed'))
        self.assertEqual(self.store.read(op['id'])['state'], 'failed')
        replay = self.admin.resolve(op['id'], 'failed', owner, 'checked')
        self.assertEqual((replay['outcome'], replay['reason']['code']), ('failed', 'settlement_already_recorded'))

    def _run_post_reservation_waiter_eio(self):
        """Settle a real blocker and inject one-shot state.json EIO at the waiter's second replan (after reserve())."""
        import errno
        self.set_up()
        first = self.comment(body='blocker')['op']['id']
        second_reply = self.comment(body='waiter')
        self.assertEqual(second_reply['run'], 'waiting')
        second = second_reply['op']['id']
        self.assertEqual(self.store.read(second)['waiting_on'], [first])

        state_root = self.tmp / 'a92-results'
        folder = state_root / (first[3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'blocker posted'}))

        real_effect = self.admin.effect_binding
        real_open = os.open
        state = {'fault_on': False, 'injected': False}

        def fail_state_open(path, *args, **kw):
            if pathlib.Path(path) == self.store.state_path and state['fault_on']:
                state['fault_on'] = False
                raise OSError(errno.EIO, 'injected post-reservation state EIO')
            return real_open(path, *args, **kw)

        def effect_after_reserve(op, cap, *, replan=False, locked=False, **kw):
            if (op['id'] == second and replan and not locked
                    and op.get('reserved') is True and not state['injected']):
                state['injected'] = True
                state['fault_on'] = True
            return real_effect(op, cap, replan=replan, locked=locked, **kw)

        launches_before = len(self.launches())
        with patch.object(st.os, 'open', side_effect=fail_state_open), \
                patch.object(self.admin, 'effect_binding', side_effect=effect_after_reserve):
            self.admin.settle(first, 1, service_result='success', exit_status='0', state_root=state_root)
        state['fault_on'] = False

        self.assertTrue(state['injected'])
        self.assertEqual(self.store.read(first)['state'], 'succeeded')
        self.assertEqual(len(self.launches()), launches_before)
        return first, second

    def test_post_reservation_waiter_eio_recovers_via_reconcile(self):
        """a9.2: one-shot EIO after reserve() recovers through healthy reconcile as well, without duplicate launch."""
        first, second = self._run_post_reservation_waiter_eio()
        waiter = self.store.read(second)
        self.assertEqual(waiter['state'], 'planned')
        self.assertTrue(waiter['reserved'])
        self.assertIn('needs a check', waiter['needs_check'])
        self.assertEqual(self.admin.start_waiting(), [])
        self.assertEqual(waiter.get('waiting_on'), [first])

        launches_before = len(self.launches())
        active = lambda argv, timeout=20: (0, 'ActiveState=active\nInvocationID=inv-1\n', '')
        reconciled = self.admin.reconcile(runner=active)
        self.assertEqual([o['id'] for o in reconciled], [second])
        after = self.store.read(second)
        self.assertIn(after['state'], ('starting', 'running'))
        self.assertEqual(len(after['steps']), 1)
        self.assertNotIn('waiting_on', after)
        self.assertEqual(len(self.launches()) - launches_before, 1)
        self.assertEqual(self.admin.reconcile(runner=active), [])
        self.assertEqual(self.admin.start_waiting(), [])
        self.assertEqual(len(self.store.read(second)['steps']), 1)
        self.assertEqual(len(self.launches()) - launches_before, 1)

    def test_first_waiter_read_eio_keeps_it_waiting_for_reconcile(self):
        self.set_up()
        first = self.comment(body='blocker')['op']['id']
        waiter = self.comment(body='waiter')['op']['id']
        self.store.update(first, lambda o: o.update(state='succeeded'))
        launches = len(self.launches())
        with self._inject_state_open_error(OSError(errno.EIO, 'waiter control read'), once=True):
            self.assertEqual(self.admin.start_waiting(), [])
        held = self.store.read(waiter)
        self.assertEqual((held['state'], held['waiting_on'], held['steps']), ('planned', [first], []))
        self.assertIn('needs a check', held['needs_check'])
        self.assertEqual(len(self.launches()), launches)
        [recovered] = self.admin.reconcile()
        self.assertEqual((recovered['id'], recovered['state']), (waiter, 'running'))
        self.assertEqual(len(self.launches()), launches + 1)

    def test_control_fault_before_finish_leaves_the_step_open_for_receipt_recovery(self):
        self.set_up()
        op_id = self.comment(body='settle gap')['op']['id']
        state_root = self.tmp / 'settle-gap'
        folder = state_root / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        receipt = {'ok': True, 'verdict': 'posted from its own receipt'}
        (folder / 'result.json').write_text(json.dumps(receipt))
        update = self.store.update

        def fail_at_finish(ident, mutate):
            if ident == op_id and mutate.__name__ == 'finish':
                with self._inject_state_open_error(OSError(errno.EIO, 'settle control read')):
                    return update(ident, mutate)
            return update(ident, mutate)

        with patch.object(self.store, 'update', side_effect=fail_at_finish):
            with self.assertRaises(adm.Refusal):
                self.admin.settle(op_id, 1, service_result='success', state_root=state_root)
            held = self.store.read(op_id)
            self.assertEqual(held['state'], 'unknown')
            self.assertTrue(held['reserved'])
            self.assertNotIn('settled_at', held['steps'][0])
            self.assertEqual(self.admin.result(op_id, 1), receipt)
            with self.assertRaises(adm.Refusal):
                self.admin.reconcile()
            self.assertEqual(self.store.read(op_id), held)
        # The executor's transient result directory is gone. Reconcile consumes the retained receipt.
        (folder / 'result.json').unlink()
        folder.rmdir()
        launches = len(self.launches())
        [settled] = self.admin.reconcile()
        self.assertEqual((settled['state'], settled['verdict']), ('succeeded', receipt['verdict']))
        self.assertEqual(settled['steps'][0]['state'], 'succeeded')
        self.assertNotIn('pending_settle', settled)
        self.assertEqual(len(self.launches()), launches)

    def test_cancel_stops_owner_unit_before_a_failed_control_read(self):
        self.set_up()
        unit = 'om-admin-0123456789ab.service'
        op_id = self.owner_run(unit)
        running = self.store.read(op_id)
        with self._inject_state_open_error(OSError(errno.EIO, 'cancel control read')):
            with self.assertRaises(adm.Refusal) as failure:
                self.admin.cancel(op_id, {'kind': 'owner'})
        self.assertEqual(failure.exception.code, 'control_state_unavailable')
        self.assertIn(['systemctl', 'stop', '--no-block', unit], self.runner.argvs)
        held = self.store.read(op_id)
        self.assertEqual(held['state'], 'unknown')
        self.assertEqual(held['steps'], running['steps'])
        self.assertIn('needs a check', held['needs_check'])

    def test_stop_ignores_corrupt_operation_records_and_stops_healthy_owner_units(self):
        self.set_up()
        unit = 'om-admin-0123456789ab.service'
        op_id = self.owner_run(unit)
        bad = {'op-111111111111': '{corrupt json', 'op-222222222222': '[]',
               'op-333333333333': '{"id":"op-333333333333","state":[],"capability":"owner.exec"}'}
        for bad_id, contents in bad.items():
            self.store.path_of(bad_id).write_text(contents)

        stopped = self.admin.stop('root', 'emergency stop')

        self.assertEqual(stopped['mode'], 'stopped')
        self.assertEqual(self.store.state()['mode'], 'stopped')
        self.assertIn(['systemctl', 'stop', '--no-block', unit], self.runner.argvs)
        self.assertEqual(self.store.read(op_id)['state'], 'cancel-requested')
        for bad_id, contents in bad.items():
            self.assertEqual(self.store.path_of(bad_id).read_text(), contents)

    def test_owner_receipt_settles_after_pacman_keeps_a_run_alive_during_a_failed_stop(self):
        self.set_up()
        unit = 'om-admin-0123456789ab.service'
        op_id = self.owner_run(unit)
        self.pacman_lock.write_text('')
        state_root = self.tmp / 'pacman-settle'
        folder = state_root / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        receipt = {'ok': True, 'verdict': 'package transaction finished'}
        (folder / 'result.json').write_text(json.dumps(receipt))

        with self._inject_state_open_error(OSError(errno.EIO, 'stop control read')):
            with self.assertRaises(adm.Refusal):
                self.admin.stop('root', 'emergency stop')
        held = self.store.read(op_id)
        self.assertIn('pacman', held['cancel']['left_running'])
        self.assertEqual(held['state'], 'running')
        self.assertIn('needs a check', held['needs_check'])
        self.assertIn(op_id, [op['id'] for op in self.store.open_ops()])
        self.assertNotIn(['systemctl', 'stop', '--no-block', unit], self.runner.argvs)

        settled = self.admin.settle(op_id, 1, service_result='success', state_root=state_root)

        self.assertEqual(settled['state'], 'completed-after-cancel')
        self.assertEqual(settled['cancel'], held['cancel'])
        self.assertEqual(settled['steps'][0]['state'], 'succeeded')
        self.assertNotIn('needs_check', settled)
        self.assertEqual(self.admin.result(op_id, 1), receipt)

    def test_reconcile_releases_a_direct_unbooked_reservation_after_control_recovers(self):
        self.set_up()
        binding = self.admin.effect_binding

        def fail_after_reservation(op, *args, **kwargs):
            if op.get('reserved'):
                with self._inject_state_open_error(OSError(errno.EIO, 'direct step control read')):
                    return binding(op, *args, **kwargs)
            return binding(op, *args, **kwargs)

        with patch.object(self.admin, 'effect_binding', side_effect=fail_after_reservation):
            with self.assertRaises(adm.Refusal) as failure:
                self.comment(body='direct unbooked reservation')
        self.assertEqual(failure.exception.code, 'control_state_unavailable')
        [held] = self.store.open_ops()
        self.assertEqual(held['state'], 'planned')
        self.assertTrue(held['reserved'])
        self.assertIn('needs a check', held['needs_check'])
        self.assertFalse(held.get('waiting_on'))
        self.assertFalse(held.get('steps'))
        contender = {'id': 'op-000000000000', 'plan': held['plan']}
        self.assertEqual(self.admin.blockers(contender), [held['id']])

        with self._inject_state_open_error(OSError(errno.EIO, 'reconcile control read')):
            with self.assertRaises(adm.Refusal):
                self.admin.reconcile()
        self.assertEqual(self.store.read(held['id']), held)

        [recovered] = self.admin.reconcile()
        self.assertEqual((recovered['id'], recovered['state']), (held['id'], 'interrupted'))
        self.assertNotIn('needs_check', recovered)
        self.assertNotIn('reserved', recovered)
        self.assertEqual(self.admin.blockers(contender), [])
        self.assertEqual(self.launches(), [])

    def test_reconcile_recovers_a_preupgrade_step_settled_before_its_operation(self):
        self.set_up()
        op_id = self.comment(body='preupgrade settle gap')['op']['id']
        receipt = {'ok': True, 'verdict': 'posted before upgrade'}
        self.admin._store_result(op_id, 1, receipt)
        self.store.update(op_id, lambda o: o['steps'][0].update(
            state='succeeded', service_result='success', settled_at=adm.c.iso_now().isoformat()))
        ended = lambda argv, timeout: (0, 'ActiveState=inactive\nInvocationID=\n', '')
        launches = len(self.launches())
        [settled] = self.admin.reconcile(runner=ended)
        self.assertEqual((settled['state'], settled['verdict']), ('succeeded', receipt['verdict']))
        self.assertEqual(len(self.launches()), launches)

    def test_unknown_step_can_settle_from_its_own_late_receipt(self):
        self.set_up()
        op_id = self.comment(body='late receipt')['op']['id']
        state_root = self.tmp / 'late-receipt'
        self.assertEqual(self.admin.settle(op_id, 1, state_root=state_root)['state'], 'unknown')
        folder = state_root / (op_id[3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'posted'}))
        settled = self.admin.settle(op_id, 1, state_root=state_root)
        self.assertEqual((settled['state'], settled['steps'][0]['state']), ('succeeded', 'succeeded'))

    def test_post_reservation_waiter_eio_preserves_stop_and_epoch_fences(self):
        """a9.2: Stop or an epoch advance after post-reservation EIO interrupts the waiter and never launches it."""
        for fence, entry in (('stop_resume', 'start_waiting'), ('epoch_bump_only', 'reconcile')):
            with self.subTest(fence=fence, entry=entry):
                self.setUp()
                _, second = self._run_post_reservation_waiter_eio()
                launches_before = len(self.launches())
                if fence == 'stop_resume':
                    self.admin.stop('owner', 'stop before recovery')
                    self.admin.resume('owner', 'resume after stop')
                else:
                    # Simulate a Stop/resume epoch bump without stop_admitted sweep (e.g. repair/resume).
                    self.store.set_mode('stopped', by='owner', reason='bump')
                    self.store.set_mode('normal', by='owner', reason='resume')
                if entry == 'start_waiting':
                    self.assertEqual(self.admin.start_waiting(), [])
                else:
                    self.admin.reconcile()
                ended = self.store.read(second)
                self.assertEqual(ended['state'], 'interrupted')
                self.assertFalse(ended.get('reserved'))
                self.assertEqual(ended['steps'], [])
                self.assertEqual(len(self.launches()), launches_before)

    def test_post_book_control_eio_never_releases_or_relaunches_booked_step(self):
        """a9.2: a control EIO after launch_step books a step never releases the reservation or launches a duplicate step."""
        import errno
        self.set_up()
        first = self.comment(body='blocker')['op']['id']
        second = self.comment(body='waiter')['op']['id']
        state_root = self.tmp / 'a92-postbook-results'
        folder = state_root / (first[3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'blocker posted'}))

        real_update = self.store.update
        real_open = os.open
        injected = {'done': False}

        def fail_post_book_started_update(op_id, mutate):
            cur = self.store.read(op_id)
            if (op_id == second and cur.get('state') == 'starting' and len(cur.get('steps') or ()) == 1
                    and not injected['done']):
                injected['done'] = True
                def fail_once(path, *args, **kw):
                    if pathlib.Path(path) == self.store.state_path:
                        raise OSError(errno.EIO, 'post-book state EIO')
                    return real_open(path, *args, **kw)
                with patch.object(st.os, 'open', side_effect=fail_once):
                    return real_update(op_id, mutate)
            return real_update(op_id, mutate)

        launches_before = len(self.launches())
        with patch.object(self.store, 'update', side_effect=fail_post_book_started_update):
            self.admin.settle(first, 1, service_result='success', exit_status='0', state_root=state_root)

        self.assertTrue(injected['done'])
        self.assertEqual(len(self.launches()) - launches_before, 1)
        booked = self.store.read(second)
        self.assertEqual(booked['state'], 'unknown')
        self.assertTrue(booked.get('reserved'))
        self.assertEqual(len(booked['steps']), 1)
        self.assertNotIn('waiting_on', booked)

        # Neither start_waiting nor reconcile may release or duplicate the booked/in-flight step.
        active = lambda argv, timeout=20: (0, 'ActiveState=active\nInvocationID=inv-booked\n', '')
        self.assertEqual(self.admin.start_waiting(), [])
        self.assertEqual(self.admin.reconcile(runner=active), [])
        still_booked = self.store.read(second)
        self.assertEqual(still_booked['state'], 'unknown')
        self.assertTrue(still_booked.get('reserved'))
        self.assertEqual(len(still_booked['steps']), 1)
        self.assertEqual(len(self.launches()) - launches_before, 1)

    def _queue_detached_launcher_waiter(self):
        """Reserve a real waiter with a custom detached launcher (om-govf --launch) and return (first, second, handoff)."""
        self.set_up()
        first = self.comment(body='blocker')['op']['id']
        second_reply = self.comment(body='waiter')
        self.assertEqual(second_reply['run'], 'waiting')
        second = second_reply['op']['id']
        state_root = self.tmp / 'a112-results'
        folder = state_root / (first[3:] + '-1')
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'result.json').write_text(json.dumps({'ok': True, 'verdict': 'blocker posted'}))

        launch_fn = lambda admin, op, cap: admin.launch_step(op, cap)
        with patch.object(families, 'launcher', return_value=launch_fn):
            self.admin.settle(first, 1, service_result='success', exit_status='0', state_root=state_root)
        queued = self.store.read(second)
        self.assertEqual(queued['state'], 'planned')
        self.assertTrue(queued.get('reserved'))
        self.assertIsInstance(queued.get('launch_handoff'), dict)
        return first, second, dict(queued['launch_handoff'])

    def test_claimed_detached_launcher_keeps_reservation_when_ended_cannot_read_control(self):
        _, op_id, handoff = self._queue_detached_launcher_waiter()
        generation = handoff['token']
        launch_count = len(self.launches())

        def launch(admin, op, cap):
            self.assertTrue(op['launch_claimed'])
            with self._inject_state_open_error(OSError(errno.EIO, 'before claimed launcher books a step')):
                return admin.launch_step(op, cap)

        with patch.object(families, 'launcher', return_value=launch):
            with self.assertRaises(adm.Refusal):
                self.admin.run_launch(op_id, generation=generation)
        held = self.store.read(op_id)
        self.assertTrue(held['reserved'])
        self.assertIn('needs a check', held['needs_check'])
        self.assertFalse(held.get('steps'))
        self.assertNotIn('launch_handoff', held)
        with self._inject_state_open_error(OSError(errno.EIO, 'launcher exit control read')):
            with self.assertRaises(adm.Refusal) as failure:
                self.admin.ended(op_id, 'exit-code', generation=generation)
        self.assertEqual(failure.exception.code, 'control_state_unavailable')
        recorded = self.store.read(op_id)
        self.assertEqual(recorded, dict(held, launch_ended=generation, updated_at=recorded['updated_at']))
        self.assertEqual([op['id'] for op in self.store.open_ops()], [op_id])
        contender = {'id': 'op-000000000000', 'plan': held['plan']}
        self.assertEqual(self.admin.blockers(contender), [op_id])

        [recovered] = self.admin.reconcile(runner=lambda *a, **kw: self.fail('exit proof was saved'))
        self.assertEqual((recovered['id'], recovered['state']), (op_id, 'interrupted'))
        self.assertNotIn('needs_check', recovered)
        self.assertEqual(self.admin.blockers(contender), [])
        self.assertEqual(len(self.launches()), launch_count)

    def test_detached_waiter_persistent_eio_recovers_via_ended_and_reconcile_unit_check(self):
        """A protected read failure can outlive the launcher's exit callback and unit collection."""
        import errno
        launch_fn = lambda admin, op, cap: admin.launch_step(op, cap)
        real_open = os.open

        def always_eio(path, *args, **kw):
            if pathlib.Path(path) == self.store.state_path:
                raise OSError(errno.EIO, 'persistent state.json EIO')
            return real_open(path, *args, **kw)

        # 1. EIO persists across run_launch + cleanup, clears before ExecStopPost ended().
        first, second, handoff = self._queue_detached_launcher_waiter()
        with patch.object(families, 'launcher', return_value=launch_fn), \
                patch.object(st.os, 'open', side_effect=always_eio):
            with self.assertRaises(adm.Refusal) as e:
                self.admin.run_launch(second, generation=self.store.read(second)['reservation_generation'])
        self.assertEqual(e.exception.code, 'control_state_unavailable')
        still_reserved = self.store.read(second)
        self.assertTrue(still_reserved.get('reserved'))
        self.assertEqual(still_reserved.get('launch_handoff'), handoff)

        # Now healthy ended() requeues the exact unclaimed reservation.
        requeued = self.admin.ended(second, 'exit-code', generation=self.store.read(second)['reservation_generation'])
        self.assertEqual(requeued['state'], 'planned')
        self.assertFalse(requeued.get('reserved'))
        self.assertNotIn('launch_handoff', requeued)
        self.assertEqual(requeued.get('waiting_on'), [first])

        # 2. Control stays unreadable until after systemd collects the exited launcher.
        self.setUp()
        first2, second2, handoff2 = self._queue_detached_launcher_waiter()
        with patch.object(families, 'launcher', return_value=launch_fn), \
                patch.object(st.os, 'open', side_effect=always_eio):
            with self.assertRaises(adm.Refusal):
                self.admin.run_launch(second2, generation=handoff2['token'])
        self.assertTrue(self.store.read(second2).get('reserved'))

        # While om-govf is still active, reconcile leaves it alone (no duplicate unit).
        launches_before = len(self.launches())
        def active(argv, timeout=20):
            unit = adm.front_unit_name(second2, handoff2['token']) + '.service'
            self.assertEqual(argv, ['systemctl', 'show', unit, '--all', '-p', 'ActiveState', '-p', 'InvocationID',
                                    '-p', 'LoadState'])
            return 0, 'ActiveState=active\nInvocationID=inv-live\nLoadState=loaded\n', ''
        with patch.object(families, 'launcher', return_value=launch_fn):
            self.assertEqual(self.admin.reconcile(runner=active), [])
        self.assertEqual(len(self.launches()), launches_before)
        self.assertEqual(self.store.read(second2).get('launch_handoff'), handoff2)

        # Without exit evidence, collection leaves the reservation held.
        missing = lambda argv, timeout=20: (1, 'ActiveState=inactive\nInvocationID=\n', '')
        self.assertEqual(self.admin.reconcile(runner=missing), [])
        with patch.object(st.os, 'open', side_effect=always_eio):
            with self.assertRaises(adm.Refusal):
                self.admin.ended(second2, 'exit-code', generation=handoff2['token'])
        self.assertEqual(self.store.read(second2)['launch_ended'], handoff2['token'])
        with patch.object(families, 'launcher', return_value=launch_fn):
            reconciled = self.admin.reconcile(runner=missing)
        self.assertEqual([o['id'] for o in reconciled], [second2])
        attempt2 = self.store.read(second2)
        self.assertEqual(attempt2['state'], 'planned')
        self.assertTrue(attempt2.get('reserved'))
        self.assertEqual(attempt2['launch_handoff']['attempt'], 2)
        self.assertNotIn('launch_ended', attempt2)
        self.assertEqual(self.admin.ended(second2, 'exit-code', generation=handoff2['token']), attempt2)
        old_unit = adm.front_unit_name(second2, handoff2['token'])
        new_unit = adm.front_unit_name(second2, attempt2['reservation_generation'])
        self.assertNotEqual(old_unit, new_unit)
        self.assertIn('--unit=' + new_unit, self.launches()[-1])
        self.assertEqual(len(self.launches()) - launches_before, 1)

    def test_retained_legacy_launcher_must_prove_the_current_reservation(self):
        unit_name = adm.front_unit_name
        with patch.object(adm, 'front_unit_name', side_effect=lambda op_id, generation=None: unit_name(op_id)):
            _, op_id, handoff = self._queue_detached_launcher_waiter()
        self.assertIn('--unit=' + unit_name(op_id), self.launches()[-1])
        generation = handoff['token']
        launch = lambda admin, op, cap: admin.launch_step(op, cap)
        with patch.object(families, 'launcher', return_value=launch), \
                self._inject_state_open_error(OSError(errno.EIO, 'legacy launcher control read')):
            with self.assertRaises(adm.Refusal):
                self.admin.run_launch(op_id, generation=generation)
        self.assertIn('needs a check', self.store.read(op_id)['needs_check'])

        def show(*tokens):
            def runner(argv, timeout):
                if argv[2] == unit_name(op_id, generation) + '.service':
                    return 1, 'ActiveState=inactive\nInvocationID=\nLoadState=not-found\n', ''
                self.assertEqual(argv[2], unit_name(op_id) + '.service')
                self.assertIn('Environment', argv)
                environment = ' '.join(adm.LAUNCH_GENERATION_ENV + '=' + token for token in tokens)
                return 0, ('ActiveState=failed\nInvocationID=retained\nLoadState=loaded\n'
                           f'Environment=LANG=C.UTF-8 {environment}\n'), ''
            return runner

        other_generation = '0' * 16 if generation != '0' * 16 else '1' * 16
        for tokens in ((), (other_generation,), (generation, other_generation)):
            self.assertEqual(self.admin.reconcile(runner=show(*tokens)), [])
            self.assertEqual(self.store.read(op_id)['launch_handoff'], handoff)
        with patch.object(families, 'launcher', return_value=launch):
            [recovered] = self.admin.reconcile(runner=show(generation))
        self.assertEqual(recovered['launch_handoff']['attempt'], 2)
        self.assertNotEqual(recovered['reservation_generation'], generation)

    def test_stale_launcher_callbacks_leave_the_new_reservation_untouched(self):
        _, second, handoff = self._queue_detached_launcher_waiter()
        first_generation = handoff['token']
        requeued = self.admin.ended(second, 'exit-code', generation=first_generation)
        self.assertFalse(requeued.get('reserved'))

        with patch.object(families, 'launcher', return_value=lambda admin, op, cap: admin.launch_step(op, cap)):
            self.admin.start_waiting()
            current = self.store.read(second)
            generation = current['reservation_generation']
            self.assertNotEqual(generation, first_generation)
            self.assertEqual(current['launch_handoff']['token'], generation)
            self.assertEqual(self.admin.ended(second, 'exit-code', generation=first_generation), current)
            with self.assertRaises(adm.Refusal):
                self.admin.run_launch(second, generation=first_generation)
            self.assertEqual(self.store.read(second), current)
            with patch.dict(os.environ, {adm.LAUNCH_GENERATION_ENV: generation}):
                self.admin.run_launch(second)
        self.assertEqual(self.store.read(second)['state'], 'running')

    def test_detached_waiter_recovery_fences_stop_epoch_live_claim_newer_attempt_and_bound(self):
        """a11.2: requeue is fenced against Stop, epoch bump, live launch_claimed, newer attempt, definite refusal and retry cap."""
        launch_fn = lambda admin, op, cap: admin.launch_step(op, cap)

        # 1. Stop/epoch fence: ended() never requeues across a Stop or epoch advance.
        for fence in ('stopped', 'epoch_bump'):
            with self.subTest(fence=fence):
                self.setUp()
                _, second, _ = self._queue_detached_launcher_waiter()
                if fence == 'stopped':
                    self.store.set_mode('stopped', by='owner', reason='stop before ended')
                else:
                    self.store.set_mode('stopped', by='owner', reason='bump')
                    self.store.set_mode('normal', by='owner', reason='resume')
                ended = self.admin.ended(second, 'exit-code', generation=self.store.read(second)['reservation_generation'])
                self.assertEqual(ended['state'], 'interrupted')
                self.assertFalse(ended.get('reserved'))
                self.assertNotIn('launch_handoff', ended)
                self.assertNotIn('waiting_on', ended)

        # 2. Live claim fence & newer attempt fence: stale handoff cannot release either.
        self.setUp()
        _, second, old_handoff = self._queue_detached_launcher_waiter()
        old_snap = self.store.read(second)
        with patch.object(families, 'launcher', return_value=launch_fn):
            self.admin.run_launch(second, generation=self.store.read(second)['reservation_generation'])
        claimed_snap = self.store.read(second)
        self.assertTrue(claimed_snap.get('launch_claimed'))
        changed, after = self.admin._recover_unclaimed_launcher(old_snap, old_handoff)
        self.assertFalse(changed)
        self.assertEqual(after, claimed_snap)

        self.setUp()
        _, second2, old_handoff2 = self._queue_detached_launcher_waiter()
        old_snap2 = self.store.read(second2)
        # Advance to a newer attempt token.
        self.store.update(second2, lambda o: o.update(
            launch_attempts=2, launch_handoff={'attempt': 2, 'token': 'newer00000000000',
                                               'waiting_on': old_handoff2['waiting_on']}))
        newer_snap = self.store.read(second2)
        changed2, after2 = self.admin._recover_unclaimed_launcher(old_snap2, old_handoff2)
        self.assertFalse(changed2)
        self.assertEqual(after2, newer_snap)

        # 3. Definite pre-claim refusal ends interrupted (never requeued).
        self.setUp()
        _, second3, handoff3 = self._queue_detached_launcher_waiter()
        with patch.object(families, 'launcher', return_value=launch_fn), \
                patch.object(self.admin, 'effect_binding',
                             side_effect=adm.Refusal('binding', 'plan changed')):
            with self.assertRaises(adm.Refusal) as e:
                self.admin.run_launch(second3, generation=handoff3['token'])
        self.assertEqual(e.exception.code, 'binding')
        ended3 = self.admin.ended(second3, 'exit-code', generation=handoff3['token'])
        self.assertEqual(ended3['state'], 'interrupted')
        self.assertFalse(ended3.get('reserved'))
        self.assertNotIn('waiting_on', ended3)

        # 4. Retry bound: reaching MAX_DETACHED_LAUNCH_ATTEMPTS ends interrupted rather than looping.
        self.setUp()
        _, second4, handoff4 = self._queue_detached_launcher_waiter()
        capped = dict(handoff4, attempt=adm.MAX_DETACHED_LAUNCH_ATTEMPTS)
        self.store.update(second4, lambda o: o.update(launch_attempts=adm.MAX_DETACHED_LAUNCH_ATTEMPTS,
                                                      launch_handoff=capped))
        ended4 = self.admin.ended(second4, 'exit-code', generation=handoff4['token'])
        self.assertEqual(ended4['state'], 'interrupted')
        self.assertFalse(ended4.get('reserved'))
        self.assertNotIn('waiting_on', ended4)


class SettleMountNamespaceTests(unittest.TestCase):
    MOUNT_RESTRICTING_PREFIXES = (
        'TemporaryFileSystem=',
        'InaccessiblePaths=',
        'ProtectSystem=',
        'ProtectHome=',
        'RootDirectory=',
        'RootImage=',
    )

    def _load_settle_module(self):
        import importlib.machinery
        import importlib.util
        path = support.ROOT / 'kit/bin/om-admin-settle'
        loader = importlib.machinery.SourceFileLoader('om_admin_settle_bin', str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        # Like the installer, loading the script runs its entry point. Use the
        # no-argument usage path so no operation is started during setup.
        with patch.object(sys, 'argv', [str(path)]), patch.object(sys, 'path', list(sys.path)), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
            loader.exec_module(mod)
        self.assertEqual(exit.exception.code, 2)
        return mod

    def test_govx_settle_leaves_worker_mount_view_while_keeping_worker_protection(self):
        for cap_id in ('dev.journal', 'edge.health', 'git.push'):
            with self.subTest(cap_id=cap_id):
                props = adm.govx_props('op-0123456789ab', 1, caps.get(cap_id))
                self.assertIn('TemporaryFileSystem=/etc/om:ro', props)
                self.assertIn('BindReadOnlyPaths=-/etc/om/settings.toml', props)
                self.assertIn(
                    'InaccessiblePaths=-/run/dbus -/run/systemd/private -/run/user -/root -/var/lib/om',
                    props,
                )
                self.assertIn('ProtectSystem=strict', props)
                self.assertIn('ProtectHome=yes', props)
                self.assertIn('DynamicUser=yes', props)
                self.assertIn('NoNewPrivileges=yes', props)
                stop_posts = [p for p in props if p.startswith('ExecStopPost=')]
                self.assertEqual(
                    stop_posts,
                    [
                        'ExecStopPost=+/usr/bin/nsenter --mount=/proc/1/ns/mnt -- '
                        + adm.PYTHON + ' -I ' + str(adm.SETTLE_BIN) + ' op-0123456789ab 1'
                    ],
                )

    def test_root_props_and_front_argv_have_no_mount_restrictions_hiding_settle_paths(self):
        cases = [
            ('root_props', adm.root_props('op-0123456789ab', 1, caps.get('dev.release.plan'))),
            ('front_argv(--front)', [
                arg.removeprefix('--property=')
                for arg in adm.front_argv('op-0123456789ab', caps.get('work.handover'))
                if arg.startswith('--property=')
            ]),
            ('front_argv(--launch)', [
                arg.removeprefix('--property=')
                for arg in adm.front_argv('op-0123456789ab', caps.get('git.push'), mode='--launch')
                if arg.startswith('--property=')
            ]),
        ]
        for label, props in cases:
            with self.subTest(label=label):
                restrictive = [p for p in props if p.startswith(self.MOUNT_RESTRICTING_PREFIXES)]
                stop_posts = [p for p in props if p.startswith('ExecStopPost=+')]
                self.assertEqual(len(stop_posts), 1)
                self.assertIn(str(adm.SETTLE_BIN), stop_posts[0])
                self.assertTrue(stop_posts[0].startswith('ExecStopPost=+' + adm.PYTHON + ' -I '))
                if restrictive:
                    self.assertTrue(
                        stop_posts[0].startswith('ExecStopPost=+/usr/bin/nsenter --mount=/proc/1/ns/mnt -- '),
                        f'{label} sets {restrictive!r} without entering PID 1 mount namespace in ExecStopPost',
                    )
                else:
                    self.assertEqual(restrictive, [])

    def test_om_admin_settle_prints_readable_redacted_error_line(self):
        import io
        mod = self._load_settle_module()
        missing = FileNotFoundError(2, 'No such file or directory', '/etc/om/config.json')
        for argv, expected_prefix in (
            (['op-0123456789ab', '1'], 'om-admin-settle'),
            (['--init'], 'om-admin-settle --init'),
            (['--front', 'op-0123456789ab'], 'om-admin-settle --front'),
            (['--launch', 'op-0123456789ab'], 'om-admin-settle --launch'),
            (['--ended', 'op-0123456789ab'], 'om-admin-settle --ended'),
            (['--reconcile'], 'om-admin-settle --reconcile'),
        ):
            with self.subTest(argv=argv):
                buf = io.StringIO()
                with patch.object(mod.om_admin, 'Admin', side_effect=missing), \
                        patch.object(mod.sys, 'stderr', buf):
                    rc = mod.main(argv)
                self.assertEqual(rc, 1)
                lines = buf.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith(expected_prefix + ': FileNotFoundError: '), lines[0])
                self.assertIn('[Errno 2]', lines[0])
                self.assertIn('/etc/om/config.json', lines[0])

        # Secrets and newlines are scrubbed into one readable line.
        token = 'ghp_' + 'A' * 36
        secret_err = RuntimeError(f'failed talking to host\nAuthorization: Bearer {token}\npassword=supersecretvalue')
        buf = io.StringIO()
        with patch.object(mod.om_admin, 'Admin', side_effect=secret_err), \
                patch.object(mod.sys, 'stderr', buf):
            rc = mod.main(['op-0123456789ab', '1'])
        self.assertEqual(rc, 1)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('om-admin-settle: RuntimeError: '), lines[0])
        self.assertNotIn(token, lines[0])
        self.assertNotIn('supersecretvalue', lines[0])
        self.assertIn('[REDACTED]', lines[0])

        # An unlabelled secret must stay out even when redaction is unavailable.
        import om_redact
        buf = io.StringIO()
        with patch.object(mod.om_admin, 'Admin', side_effect=RuntimeError('unlabelled-value ' + token)), \
                patch.object(om_redact, 'sanitize', side_effect=RuntimeError('boom')), \
                patch.object(mod.sys, 'stderr', buf):
            rc = mod.main(['op-0123456789ab', '1'])
        self.assertEqual(rc, 1)
        self.assertNotIn('unlabelled-value', buf.getvalue())
        self.assertEqual(buf.getvalue().strip(), 'om-admin-settle: RuntimeError: operation failed [REDACTED]')
        err = OSError(13, 'unlabelled-value', '/private/unlabelled-value')
        self.assertNotIn('unlabelled-value', mod._format_error('om-admin-settle', err))


class AdminGithubUserIdentityTests(unittest.TestCase):
    def test_validate_policy_requires_exact_github_user_not_linux_owner(self):
        import om_core as c

        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            ok = adm.validate_policy({'owner': {'login': 'alex-dev', 'github_id': 42}}, ['app'])
            self.assertEqual(ok['owner'], {'login': 'alex-dev', 'github_id': 42})
            for bad_login in ('alex', 'Alex-Dev', 'other-dev', ''):
                with self.subTest(login=bad_login), self.assertRaises(adm.Refusal) as err:
                    adm.validate_policy({'owner': {'login': bad_login, 'github_id': 42}}, ['app'])
                self.assertEqual(err.exception.code, 'policy')
                self.assertIn('alex-dev', str(err.exception))
            for bad_id in (True, '42', 0, -1, None):
                with self.subTest(github_id=bad_id), self.assertRaises(adm.Refusal) as err:
                    adm.validate_policy({'owner': {'login': 'alex-dev', 'github_id': bad_id}}, ['app'])
                self.assertEqual(err.exception.code, 'policy')

        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
            ok = adm.validate_policy({'owner': {'login': 'j3w1', 'github_id': 42}}, ['app'])
            self.assertEqual(ok['owner']['login'], 'j3w1')

    def test_label_card_scope_and_operation_project_strip_only_github_user(self):
        import om_core as c

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            admin = adm.Admin(store, registered=['app'], relay=lambda _r: {'ok': True})
            with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
                admin.github_label_card_scope({'repo': 'alex-dev/app'})
                for bad_repo in ('alex/app', 'Alex-Dev/app', 'other/app'):
                    with self.subTest(repo=bad_repo), self.assertRaises(adm.Refusal) as err:
                        admin.github_label_card_scope({'repo': bad_repo})
                    self.assertEqual(err.exception.code, 'card_scope')
                self.assertEqual(adm.operation_project({'args': {'repo': 'alex-dev/app'}}), 'app')
                self.assertEqual(adm.operation_project({'args': {'repo': 'alex/app'}}), 'alex/app')

            with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
                admin.github_label_card_scope({'repo': 'j3w1/app'})
                self.assertEqual(adm.operation_project({'args': {'repo': 'j3w1/app'}}), 'app')


if __name__ == '__main__':
    unittest.main()
