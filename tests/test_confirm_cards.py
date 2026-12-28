"""OS status confirmation cards (#403 WP5), mocked end to end.

Flow A through the real code: a verified role agent proposes on the typed endpoint (Admin.internal ->
operation_internal -> propose_card), root records one `confirm` decision row, the relay's own endpoints claim, bind
and answer the card (owner.card.claim, owner.card.bind, owner.answer), and owner.deliver admits the operation once
(Service._confirm -> Admin.admit_card -> Admin._admit) as initiator `owner-card` with no typed caller. Only native
Orca reads and sends, planners that read this machine, executor processes and Telegram transport are fixtures.
"""
import contextlib
import copy
import dataclasses
import html
import io
import json
import os
import pathlib
import re
import shlex
import time
import unittest
from functools import partial
from unittest.mock import patch

import support
import om_admin as adm
import om_admin_callers as callers
import om_admin_capabilities as caps
import om_admin_store as st
import om_core as c
import om_decisions as decisions
import om_owner_requests as q
import om_telegram_results as work
from om_roles_thin import RoleRecords, lifecycle as real_role_lifecycle
import test_admin
import test_admin_callers as admin_callers


def real_status(roles, role, project=None, *, route=None):
    import om_roles_thin as om_roles
    record = roles.get(role, project=project)
    return om_roles._result('status', role, project, record, native_state='live',
                            effective_route=dict(route or support.role_route(role)), observed_at=time.time())

OWNER = int(test_admin.OWNER_TG)
OWNER_NAME = test_admin.OWNER_NAME
RELAY = {'kind': 'relay', 'peer': 'relay', 'unit': 'om-telegram-relay.service'}
REASON = 'Kernel 6.18.61 is installed; 6.18.60 runs.'
PROJECT_ADD = {'argv': ['omctl', 'projects', 'add', 'new-repo', 'apply'], 'as': 'root'}
#: Planners that read this machine (package state, Orca) answer fixed facts here; every other planner is real.
PLANNED = {'dev.reboot': {'boot_id': 'boot-1', 'reboot_pending': False},
           'dev.orca.maintain': {'version': '1.4.251', 'busy': []},
           'dev.system.maintain': {'packages': 2}}
LIB = pathlib.Path(adm.__file__).resolve().parent


class Native(admin_callers.Native):
    """Native role reads plus the existing Run mail courier's transport fixture."""
    def __init__(self, case):
        super().__init__(case)
        self.sent, self.ledger = [], {}

    def orca(self, *args, **kw):
        if args[:2] == ('orchestration', 'run-current'):
            self.unlocked()
            run = next((run for run, handle in self.runs.items() if handle == args[-1]), None)
            return {'ok': True, 'result': {'run': {'id': run, 'coordinator_handle': args[-1]}}}
        if args[:2] == ('terminal', 'send'):
            raise AssertionError('Owner outcomes must never type into a terminal')
        return super().orca(*args, **kw)


class CardCase(test_admin.AdminCase):
    _role = admin_callers.CallerTests._role
    _terminal = admin_callers.CallerTests._terminal
    sender = admin_callers.CallerTests.sender
    send = admin_callers.CallerTests.send
    handover = admin_callers.CallerTests.handover
    one_off = admin_callers.CallerTests.one_off

    def setUp(self):
        super().setUp()
        self.set_up()
        self.now = 1790003600.0
        self.admin.wall = lambda: self.now
        relay = self.admin.relay
        self.admin.relay = lambda req: dict(relay(req), **({'message_id': 501} if req.get('op') == 'notice.send' else {}))
        self.roles = RoleRecords(self.store)
        self.native, self.peer = Native(self), admin_callers.Peer()
        self.flow = callers.CallerFlow(self.admin, roles=self.roles, native=self.native)
        self.admin._caller_flow = self.flow
        self._role('director')
        self._role('director')
        for project in self.admin.registered:
            self._role('lead', project)
        self.requests = q.Requests(self.store, clock=lambda: self.now)
        self.message, self.update, self.launched = 700, 9000, []
        planner = adm.families.planner
        launcher = adm.families.launcher
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('om_roles_thin.lifecycle', side_effect=self.status))
        stack.enter_context(patch.object(q.Service, '_native', lambda service, project: self.native))
        def mail(native, to, subject, body, *, retry_request=None, sender_handle=None):
            self.native.sent.append((to, body))
            return {'state': 'verified', 'to': to, 'message': 'msg_card', 'read': False}
        stack.enter_context(patch('om_admin_fam_pod.send_to_run', side_effect=mail))
        stack.enter_context(patch.object(adm.families, 'planner', side_effect=lambda cap_id: (
            (lambda args, ctx: dict(PLANNED[cap_id])) if cap_id in PLANNED else planner(cap_id))))
        stack.enter_context(patch.object(adm.families, 'launcher', side_effect=lambda cap_id: (
            self.launch if cap_id == 'owner.exec' else launcher(cap_id))))

    def status(self, action, role, project=None, **kw):
        self.native.unlocked()
        row = self.roles.get(role, project=project)
        return real_status(self.roles, role, project, route=self.native.routes.get(row['terminal']))

    def launch(self, admin, op, cap):
        """owner.exec at its native process seam: the exact command the unit would run, never run."""
        import om_admin_fam_owner as owner
        self.launched.append(owner._command(op)[0])
        return {'op': admin.view(op), 'run': 'native-fixture'}

    # ---- the three parties ----

    def propose(self, capability, args=None, *, reason=REASON, client_ref='card-1', role='director', project=None,
                sender=None, authority=None):
        """The asking agent: `omctl tasks operation request --json` with a card authority."""
        return self.send({'v': 1, 'op': 'operation.request', 'sender': sender or self.sender(role, project),
                          'capability': capability, 'args': {} if args is None else args, 'client_ref': client_ref,
                          'authority': {'card': reason} if authority is None else authority})['result']

    def as_relay(self, req):
        return self.admin.internal(req, dict(RELAY), self.peer)

    def shown(self, ident):
        """The relay claims the card, sends it and binds Telegram's message id."""
        row = self.requests.get(ident)
        self.as_relay({'v': 1, 'op': 'owner.card.claim', 'id': ident})
        self.message += 1
        return self.as_relay({'v': 1, 'op': 'owner.card.bind', 'id': ident, 'nonce': row['card']['nonce'],
                           'status': 'sent', 'message_id': self.message, 'owner': OWNER})['request']

    def tap(self, row, option=0):
        """j3w1 taps Confirm (0) or Decline (1) on the bound card."""
        self.update += 1
        return self.as_relay({'v': 1, 'op': 'owner.answer', 'nonce': row['card']['nonce'],
                           'message_id': row['card']['message_id'], 'owner': OWNER, 'chat': OWNER, 'option': option,
                           'source': {'kind': 'telegram', 'update_id': self.update,
                                      'message_id': row['card']['message_id'], 'date': int(self.now)}})['request']

    def deliver(self, ident):
        return self.as_relay({'v': 1, 'op': 'owner.deliver', 'id': ident})['request']

    def approved(self, capability='dev.reboot', args=None, **kw):
        """A card proposed, shown and approved by j3w1; not yet delivered."""
        return self.tap(self.shown(self.propose(capability, args, **kw)['card']))

    def card_ops(self):
        return [op for op in self.store.list() if (op.get('initiator') or {}).get('kind') == 'owner-card']

    def changing(self):
        """Every operation that could change something, whoever admitted it."""
        return [op for op in self.store.list() if op.get('class') != 'O']

    def cards(self):
        return [row for row in self.requests.rows() if row['kind'] == 'decision']

    def unknown(self, repo=test_admin.OS_REPO):
        """An operation whose outcome no machine reading proves: its executor unit ended without a result."""
        self.issue = getattr(self, 'issue', 61) + 1
        op = self.ask({'v': 3, 'capability': 'github.issue.comment', 'source': {'kind': 'telegram'},
                       'args': {'repo': repo, 'number': self.issue, 'body': 'Status: done.'}})['op']['id']
        self.admin.settle(op, 1, service_result='signal', state_root=self.tmp / 'none')
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        return op


class MailFollowupTests(CardCase):
    def test_confirmation_subject_and_courtesy_cap_cleanup(self):
        row = self.approved()
        orig_orca = self.native.orca
        def orca(*args, **kw):
            if args[:2] == ('orchestration', 'request-show'):
                return {'ok': False}
            return orig_orca(*args, **kw)
        with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'uncertain'}) as send, \
                patch.object(self.native, 'orca', side_effect=orca):
            self.deliver(row['id'])
            self.assertEqual(send.call_args.args[2], 'CE confirmation outcome: ' + row['id'])
            self.requests.update(row['id'], lambda r: r['delivery'].update(checks=6))
            self.now += 1000
            final = self.deliver(row['id'])
            self.assertTrue(final['delivery']['final'])

    def test_replacing_confirmation_supersedes_old_card(self):
        row = self.approved('dev.reboot')
        with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'uncertain'}):
            pending = self.deliver(row['id'])
            self.propose('dev.reboot', client_ref='replacement')
            final = self.requests.get(row['id'])
            self.assertEqual(final['state'], 'superseded')
            self.assertEqual(final['confirm_operation'], pending['confirm_operation'])



class ProposalTests(CardCase):
    def test_label_delete_card_lists_the_full_batch_for_one_repo_without_a_lead(self):
        self.admin.registered.append('no-lead')
        args = {'repo': f'{adm.c.GITHUB_USER}/no-lead', 'names': [f'area:legacy-{i:02d}' for i in range(94)],
                'reason': '#991'}
        row = self.requests.get(self.propose('github.labels.delete', args)['card'])
        self.assertEqual(row['decision']['args'], args)
        self.assertGreater(len(decisions.operation_line('github.labels.delete', args)), 700)
        self.assertIn(decisions.operation_line('github.labels.delete', args), row['question'])
        self.assertIn('archive', row['question'].lower())
        self.assertEqual(self.card_ops(), [])

    def test_label_delete_card_refuses_a_repo_with_a_lead_or_protected_names(self):
        self.admin.registered.append('no-lead')
        args = {'repo': test_admin.POD_REPO, 'names': ['area:legacy'], 'reason': '#991'}
        with self.assertRaisesRegex(adm.Refusal, 'assigned lead'):
            self.propose('github.labels.delete', args)
        with self.assertRaisesRegex(adm.Refusal, 'protected'):
            self.propose('github.labels.delete', dict(args, repo=f'{adm.c.GITHUB_USER}/no-lead', names=['priority:next']))
        with self.assertRaisesRegex(adm.Refusal, 'exact registered repository'):
            self.propose('github.labels.delete', dict(args, repo=f'{adm.c.GITHUB_USER}/No-Lead'))
        with self.assertRaisesRegex(adm.Refusal, 'card_scope'):
            self.propose('github.labels.delete', dict(args, repo=f'{adm.c.GITHUB_USER}/no-lead'), role='lead', project='pod')
        self.assertEqual(self.cards(), [])

    def test_lead_switch_rejects_other_providers_before_proposing_a_card(self):
        for agent in ('codex', 'antigravity'):
            target = {'role': 'lead', 'project': 'pod', 'agent': agent, 'model': 'example', 'effort': 'high'}
            with self.subTest(agent=agent), self.assertRaisesRegex(adm.Refusal, 'Repository leads use Claude'):
                self.propose('dev.roles.switch', {'targets': [target]})
        self.assertEqual((self.cards(), self.changing(), self.native.sent), ([], [], []))

    def test_lead_switch_card_omits_handoff_and_legacy_decision_remains_readable(self):
        lead = {'role': 'lead', 'project': 'pod', 'model': 'claude-sonnet-5-5', 'effort': 'high'}
        for targets in ([lead], [lead, {'role': 'director'}]):
            with self.subTest(targets=targets):
                row = self.requests.get(self.propose('dev.roles.switch', {'targets': targets},
                                        client_ref=f'lead-switch-{len(targets)}')['card'])
                self.assertNotIn('handoff', row['question'].lower())
                self.assertNotIn('handoff', row['decision']['effect'].lower())
                old = dict(row['decision'], effect=(
                    'Save a handoff and replace each listed role on its chosen or retained route after verifying the old session '
                    'and shell have exited. A role with uncertain proof stays held.'))
                decisions.confirm(old)

    def test_largest_switch_card_shows_every_target_generation_and_the_whole_reason(self):
        projects = [str(index) + 'p' * 99 for index in range(8)]
        self.admin.registered.extend(projects)
        targets = [{'role': 'lead', 'project': project, 'agent': 'claude', 'model': 'm' * 50,
                    'effort': 'high'} for project in projects]
        args = {'targets': targets}
        capability = 'dev.roles.switch'
        extra = 1900 - len(decisions.operation_line(capability, args))
        targets[-1]['model'] += 'm' * extra
        from om_roles_thin import placement
        template = self.roles.get('lead', 'pod')
        for index, project in enumerate(projects):
            saved = dict(template, **placement('lead', project), terminal=f'term_large-{index}',
                         run=f'run_large-{index}', incarnation=f'inc-large-{index}', positive_ends=2**63 - 1)
            self.roles.change('lead', project, lambda row: None, create=saved)
        reason = '"' * 200
        self.assertEqual(len(decisions.operation_line(capability, args)), 1900)
        result = self.propose(capability, args, reason=reason)
        row = self.requests.get(result['card'])
        self.assertIn(decisions.operation_line(capability, args), row['question'])
        self.assertIn(', '.join([str(2**63 - 1)] * 8), row['question'])
        self.assertIn(reason, row['question'])
        self.assertLessEqual(len(row['question']), 2400)

    def test_the_director_proposes_and_root_records_one_sealed_card_and_admits_nothing(self):
        calls = len(self.relay_calls('owner.requests.refresh'))
        reply = self.propose('dev.reboot')
        self.assertEqual(reply, {'card': reply['card'], 'state': 'waiting_card', 'expires_at': self.now + 3600})
        row = self.requests.get(reply['card'])
        value = row['decision']
        self.assertEqual((row['kind'], row['state'], row['options'], row['decision_origin'], row['epoch']),
                         ('decision', 'open', ['Approve', 'Decline'], 'owner-card', self.store.state()['epoch']))
        self.assertEqual(row['decision_seal'], st.digest(value))
        self.assertEqual(value, {'type': 'confirm', 'capability': 'dev.reboot', 'args': {}, 'binding': None,
                                 'effect': decisions.confirm_row('dev.reboot', {})[1], 'reason': REASON,
                                 'proposer': work.target_ref(self.roles.get('director'))})
        self.assertEqual(row['question'], decisions.confirm_text(value))
        self.assertEqual(row['thread'], {'project': 'os', 'task': 'Director', 'route': 'standalone'})
        seat = self.roles.get('director')
        self.assertEqual(row['source']['observed'], {
            'handle': seat['terminal'], 'incarnationId': seat['incarnation'], 'worktreePath': seat['worktree'],
            'executionHostId': 'local', 'agentIdentity': seat['effective_route']['agent']})
        self.assertEqual(self.changing(), [])
        self.assertEqual(self.launches(), [])
        self.assertEqual(len(self.relay_calls('owner.requests.refresh')), calls + 1)
        self.assertEqual([r['id'] for r in q.needs_you(self.requests.rows())], [row['id']])

    def relay_calls(self, op):
        return [call for call in self.relay.calls if call['op'] == op]

    def test_every_class_is_proposable_by_the_director_with_its_expiry(self):
        settle = {'op': self.unknown(), 'outcome': 'failed', 'evidence': 'No comment by this operation on #62.'}
        before = len(self.changing())
        for index, (capability, args, expires) in enumerate((
                ('dev.orca.maintain', {'action': 'restart'}, 3600),
                ('dev.system.maintain', {'plan_digest': 'sha256:' + 'c' * 64}, 3600),
                ('dev.roles.start', {'role': 'lead', 'project': 'pod', 'model': 'claude-opus-5-5', 'effort': 'high'}, 86400),
                ('dev.roles.retire', {'role': 'director'}, 86400),
                ('dev.roles.resume', {'role': 'lead', 'project': 'pod', 'effort': 'high'}, 86400),
                ('dev.roles.reestablish', {'role': 'lead', 'project': 'pod', 'agent': 'claude', 'model': 'claude-sonnet-5-5',
                                           'effort': 'high'}, 86400),
                ('owner.exec', PROJECT_ADD, 86400), ('admin.resolve', settle, 86400))):
            with self.subTest(capability=capability):
                reply = self.propose(capability, args, client_ref='class-' + str(index))
                row = self.requests.get(reply['card'])
                self.assertEqual((reply['state'], reply['expires_at'] - self.now), ('waiting_card', expires))
                self.assertEqual((row['decision']['capability'], row['decision']['args']), (capability, args))
                self.tap(self.shown(row['id']), option=1)       # declined: keeps the three-card limit out of this test
        self.assertEqual(len(self.changing()), before)

    def test_no_card_can_name_the_retired_supervisor_role(self):
        """Old supervisor role id is retired; only director and lead are accepted."""
        before = len(self.cards())
        for capability in ('dev.roles.retire', 'dev.roles.start', 'dev.roles.resume', 'dev.roles.reestablish'):
            with self.subTest(capability=capability), self.assertRaises(adm.Refusal):
                self.propose(capability, {'role': 'supervisor'})
        self.assertEqual(len(self.cards()), before)

    def test_only_the_director_and_a_lead_for_its_own_settlement_may_propose(self):
        mine, foreign = self.unknown(test_admin.POD_REPO), self.unknown(test_admin.OS_REPO)
        before = len(self.cards())
        settle = lambda op: {'op': op, 'outcome': 'failed', 'evidence': 'Checked on GitHub: absent.'}
        for name, refusal, request in (
                ('a lead asking for a reboot', 'card_scope', dict(capability='dev.reboot', role='lead', project='pod')),
                ('a lead asking for a role start', 'card_scope', dict(
                    capability='dev.roles.start', args={'role': 'lead', 'project': 'pod'}, role='lead', project='pod')),
                ('a lead asking for a project', 'card_scope', dict(
                    capability='owner.exec', args=PROJECT_ADD, role='lead', project='pod')),
                ('a lead settling another repository\'s operation', 'card_scope', dict(
                    capability='admin.resolve', args=settle(foreign), role='lead', project='pod')),
                ('a plain tab', 'Orca did not prove', dict(
                    capability='dev.reboot', sender={'handle': 'term_plain', 'pane': 'tab:term_plain'}))):
            with self.subTest(name), self.assertRaisesRegex(adm.Refusal, refusal):
                self.propose(**request)
        self.native.terminals['term_worker'] = dict(self.native.terminals['term_director'], handle='term_worker',
                                                    incarnationId='inc-worker', leafId='term_worker',
                                                    worktreePath=f'{adm.c.HOME}/worktrees/pod/worker')
        with self.assertRaisesRegex(adm.Refusal, 'Caller is not a verified current role terminal'):
            self.propose('dev.reboot', sender={'handle': 'term_worker', 'pane': 'tab:term_worker'})
        self.assertEqual(len(self.cards()), before)
        reply = self.propose('admin.resolve', settle(mine), role='lead', project='pod')
        row = self.requests.get(reply['card'])
        self.assertEqual(row['thread'], {'project': 'pod', 'task': 'pod lead', 'route': 'standalone'})
        self.assertTrue(row['question'].startswith('The pod lead asks: Settle operation ' + mine + ' as failed'))
        self.assertEqual(row['decision']['binding']['capability'], 'github.issue.comment')

    def test_only_a_listed_operation_is_ever_a_card(self):
        for capability, args in (('dev.host.check', {}), ('dev.orca.maintain', {'action': 'drain'}),
                                 ('dev.orca.maintain', {'action': 'resume'}),
                                 ('dev.orca.maintain', {'action': 'update'}),
                                 ('dev.roles.resume', {'role': 'lead', 'project': 'pod'}),
                                 ('dev.roles.park', {'role': 'lead', 'project': 'pod'}),
                                 ('dev.release.install', {}), ('owner.exec', {'argv': ['true']}),
                                 ('owner.exec', {'argv': ['omctl', 'projects', 'rename', 'a', 'apply'], 'as': 'root'}),
                                 ('owner.exec', {'argv': [*PROJECT_ADD['argv'], '--allow-similar'], 'as': 'root'}),
                                 ('owner.exec', {'argv': PROJECT_ADD['argv'], 'as': 'owner'}),
                                 ('owner.exec', {'argv': PROJECT_ADD['argv'], 'as': 'root', 'cwd': '/tmp'}),
                                 ('owner.exec', {'script': 'omctl projects add new-repo apply', 'as': 'root'}),
                                 ('secrets.tree', {}), ('github.identity', {})):
            with self.subTest(capability=capability, args=args), self.assertRaisesRegex(adm.Refusal, 'card_not_listed'):
                self.propose(capability, args)
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.changing(), [])

    def test_the_authority_is_exactly_one_of_request_duty_or_card(self):
        for authority in ({}, {'card': REASON, 'duty': callers.DIRECTOR_DUTY}, {'card': REASON, 'request': 'wm-' + 'a' * 24},
                          {'source': {'kind': 'telegram'}}, {'role': 'owner'}):
            with self.subTest(authority=authority), self.assertRaisesRegex(
                    adm.Refusal, 'Supply one recorded request, one enumerated own standing duty, or a card'):
                self.propose('dev.reboot', authority=authority)
        with self.assertRaisesRegex(adm.Refusal, 'A card authority holds only your one-line reason'):
            self.propose('dev.reboot', authority={'card': REASON, 'expires_in_s': 604800})
        for reason in ('', '   ', 'x' * 201, 'two\nlines', 'tab\there', 'override \u202e', ['a list'], None):
            with self.subTest(reason=reason), self.assertRaisesRegex(adm.Refusal, 'one line of plain ASCII'):
                self.propose('dev.reboot', reason=reason)
        self.assertEqual(self.cards(), [])

    def test_at_most_three_cards_wait_and_a_retry_or_a_new_ask_of_the_same_operation_is_not_a_fourth(self):
        roles = [{'role': 'lead', 'project': project} for project in self.admin.registered]
        cards = [self.propose('dev.roles.retire', args, client_ref='retire-' + str(i))['card']
                 for i, args in enumerate(roles)]
        self.assertEqual(len(set(cards)), 3)
        with self.assertRaisesRegex(adm.Refusal, f'card_limit: three confirmation cards already wait for {re.escape(OWNER_NAME)}'):
            self.propose('dev.reboot', client_ref='fourth')
        self.assertEqual(self.propose('dev.roles.retire', roles[0], client_ref='retire-0')['card'], cards[0])
        again = self.propose('dev.roles.retire', roles[0], client_ref='retire-0b')['card']     # replaces its own card
        self.assertNotEqual(again, cards[0])
        self.assertEqual(self.requests.get(cards[0])['state'], 'superseded')
        self.assertEqual(len([r for r in self.cards() if r['state'] == 'open']), 3)
        self.tap(self.shown(cards[1]), option=1)                # one is answered: room for one more
        fourth = self.propose('dev.reboot', client_ref='fourth')
        self.assertEqual(fourth['state'], 'waiting_card')
        with self.assertRaisesRegex(adm.Refusal, 'card_limit'):
            self.propose('dev.roles.start', {'role': 'lead', 'project': 'pod'}, client_ref='fifth')
        self.now += 3601                                         # the reboot card expired: it no longer counts
        self.assertEqual(self.propose('dev.roles.start', {'role': 'lead', 'project': 'pod'},
                                      client_ref='fifth')['state'], 'waiting_card')
        self.assertEqual(self.changing(), [])

    def test_the_same_client_ref_returns_its_card_with_what_became_of_it(self):
        first = self.propose('dev.reboot', client_ref='reboot-kernel-1113')
        self.assertEqual(self.propose('dev.reboot', client_ref='reboot-kernel-1113'), first)
        self.assertEqual(len(self.cards()), 1)
        with self.assertRaisesRegex(adm.Refusal, 'already names different content'):
            self.propose('dev.reboot', client_ref='reboot-kernel-1113', reason='Another reason.')
        done = self.deliver(self.tap(self.shown(first['card']))['id'])
        again = self.propose('dev.reboot', client_ref='reboot-kernel-1113')
        self.assertEqual((again['card'], again['state'], again['operation']),
                         (first['card'], 'card_' + done['state'], done['confirm_operation']))
        self.assertEqual(len(self.card_ops()), 1)

    def test_a_card_whose_operation_cannot_start_now_is_never_asked(self):
        def busy(cap_id):
            def planner(args, ctx):
                raise adm.families.PlanError('busy', 'A release transaction is running (install); reboot after it ends.')
            return planner
        with patch.object(adm.families, 'planner', side_effect=busy), self.assertRaisesRegex(
                adm.Refusal, 'card_plan: A release transaction is running'):
            self.propose('dev.reboot')
        self.admin.stop('fixture', 'stop for the test')
        with self.assertRaisesRegex(adm.Refusal, 'card_plan: Administration is stopped'):
            self.propose('dev.reboot')
        self.assertEqual(self.cards(), [])

    def test_only_an_ordinary_unknown_outcome_is_settled_by_a_card(self):
        done = self.ask({'v': 3, 'capability': 'github.issue.comment', 'source': {'kind': 'telegram'},
                         'args': {'repo': f'{adm.c.GITHUB_USER}/example.com', 'number': 7, 'body': 'Status: done.'}})['op']['id']
        with self.assertRaisesRegex(adm.Refusal, r'card_settlement: the preview does not select a settlement eligible for a card\. '
                                                 rf'Check the result with {re.escape(OWNER_NAME)}\'s SSH command \(settlement_state_not_unknown\)'):
            self.propose('admin.resolve', {'op': done, 'outcome': 'failed', 'evidence': 'x'})
        op = self.unknown()
        restoring = self.admin.preview_resolution(op, 'failed')
        restoring['reason'] = dict(restoring['reason'], action='begin_restore')
        with patch.object(self.admin, 'preview_resolution', return_value=restoring), \
                self.assertRaisesRegex(adm.Refusal, 'card_settlement'):
            self.propose('admin.resolve', {'op': op, 'outcome': 'failed', 'evidence': 'x'})
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.store.read(op)['state'], 'unknown')


class AdmissionTests(CardCase):
    def test_label_delete_card_approval_admits_only_the_sealed_scope_once(self):
        self.admin.registered.append('no-lead')
        args = {'repo': f'{adm.c.GITHUB_USER}/no-lead', 'names': ['area:legacy', 'case/Sensitive'], 'reason': '#991'}
        row = self.approved('github.labels.delete', args)
        with patch.object(self.admin, 'launch_step',
                          side_effect=lambda op, cap, **kwargs: {'op': self.admin.view(op)}) as launch:
            done = self.deliver(row['id'])
            self.assertEqual(self.deliver(row['id'])['confirm_operation'], done['confirm_operation'])
            op, = self.card_ops()
            launch.assert_not_called()
            self.admin.run_launch(op['id'], generation=op['reservation_generation'])
        self.assertEqual(op['args'], args)
        self.assertEqual(op['source']['id'], row['id'])
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs['kind'], 'label_snapshot')
        self.admin.effect_binding(op, adm.caps.get(op['capability']))
        self._role('lead', 'no-lead')
        with self.assertRaisesRegex(adm.Refusal, 'assigned lead'):
            self.admin.effect_binding(op, adm.caps.get(op['capability']))

    def test_label_delete_card_refuses_when_a_lead_is_assigned_before_delivery(self):
        self.admin.registered.append('no-lead')
        args = {'repo': f'{adm.c.GITHUB_USER}/no-lead', 'names': ['area:legacy'], 'reason': '#991'}
        row = self.approved('github.labels.delete', args)
        self._role('lead', 'no-lead')
        done = self.deliver(row['id'])
        self.assertIn('assigned lead', done['confirm_refused'])
        self.assertEqual(self.card_ops(), [])

    def test_ordinary_reconcile_cannot_make_or_admit_a_card(self):
        with self.assertRaisesRegex(adm.Refusal, 'card_not_listed'):
            self.propose('dev.roles.reconcile', {'role': 'director'})
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.card_ops(), [])

    def test_the_retired_director_branch_card_is_neither_listed_nor_planned(self):
        import om_admin_capabilities as caps
        import om_roles_thin as rt
        args = {'role': 'director', 'branch': 'orca/ce-director'}
        with self.assertRaisesRegex(adm.Refusal, 'Unknown input: branch'):
            self.propose('dev.roles.reconcile', args)
        self.assertNotIn('branch', caps.BY_ID['dev.roles.reconcile'].inputs)
        with self.assertRaisesRegex(caps.Invalid, 'Unexpected role arguments'):
            rt.check_args('dev.roles.reconcile', args, {'projects': ('os',)})
        self.assertEqual(self.cards(), [])

    def test_one_card_admits_the_entire_switch_batch_once(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod', 'agent': 'claude',
                             'model': 'claude-sonnet-5-5', 'effort': 'high'},
                            {'role': 'lead', 'project': 'os'},
                            {'role': 'director'}]}
        capability = 'dev.roles.switch'
        proposed = self.propose(capability, args)
        self.assertEqual(self.propose(capability, args)['card'], proposed['card'])
        with self.assertRaises(adm.Refusal):
            self.propose(capability, {'targets': [{'role': 'director'}]})
        approved = self.tap(self.shown(proposed['card']))
        operation = self.deliver(approved['id'])['confirm_operation']
        self.assertEqual(self.deliver(approved['id'])['confirm_operation'], operation)
        self.assertEqual(self.store.read(operation)['args'], args)
        self.assertEqual((len(self.cards()), len(self.card_ops()), len(self.launches())), (1, 1, 1))

    def test_approve_admits_the_exact_operation_once_and_tells_the_asking_agent_once(self):
        row = self.approved('dev.reboot')
        self.assertEqual(self.card_ops(), [])                       # the tap itself runs nothing: deliver admits
        done = self.deliver(row['id'])
        op = self.store.read(done['confirm_operation'])
        self.assertEqual((op['capability'], op['args'], op['class']), ('dev.reboot', {}, 'D'))
        self.assertEqual(op['initiator'], {'kind': 'owner-card', 'unit': None, 'scope': None})
        self.assertEqual(op['client_ref'], 'card:' + row['id'])
        self.assertEqual(op['source'], {'kind': 'owner-card', 'id': row['id'], 'update_id': self.update,
                                        'message_id': row['card']['message_id'],
                                        'run': self.roles.get('director')['run']})
        self.assertNotIn('verified_caller', op)                      # no typed caller: nothing for a credential check
        self.assertEqual(op['epoch'], self.store.state()['epoch'])
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual((done['state'], done['confirm_operation']), ('delivered', op['id']))
        self.assertEqual([handle for handle, _ in self.native.sent], ['run:run_director'])
        notice = self.native.sent[0][1]
        self.assertIn(f'{OWNER_NAME} approved your confirmation card ' + row['id'] + ' (dev.reboot). OS admitted it as '
                      + op['id'] + '; read its state and result with: omctl tasks operation show ' + op['id']
                      + ' --json', notice)
        self.assertIn('This notice authorizes nothing.', notice)
        for _ in range(3):                                           # a retried delivery admits and sends nothing more
            self.assertEqual(self.deliver(row['id'])['confirm_operation'], op['id'])
        self.assertEqual((len(self.card_ops()), len(self.launches()), len(self.native.sent)), (1, 1, 1))
        self.assertEqual(q.needs_you(self.requests.rows()), [])

    def test_single_use_holds_across_a_crash_between_admission_and_the_row_write(self):
        row = self.approved('dev.reboot')
        admitted = self.admin.admit_card(row['id'])                  # deliver died here: the row never got its outcome
        self.assertNotIn('confirm_operation', self.requests.get(row['id']))
        self.assertEqual(self.admin.admit_card(row['id']), admitted)
        self.now += decisions.CONFIRM_TAP_SECONDS + 60                # the retry comes late: the truth, not `card_stale`
        done = self.deliver(row['id'])
        self.assertEqual(done['confirm_operation'], admitted)
        self.assertEqual(self.admin.admit_card(row['id']), admitted)  # a used card only ever names its one operation
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))
        self.store.path_of(admitted).unlink()                        # even with its record pruned, a used card is spent
        with self.assertRaisesRegex(adm.Refusal, 'card_changed: this confirmation card was already used'):
            self.admin.admit_card(row['id'])
        self.assertEqual((self.card_ops(), len(self.launches())), ([], 1))

    def test_a_start_that_dies_after_the_record_exists_never_becomes_a_second_operation(self):
        row = self.approved('dev.reboot')
        with patch.object(self.admin, '_start', side_effect=OSError('systemd went away')):
            waiting = self.deliver(row['id'])                        # not an answer: deliver records nothing and retries
        self.assertEqual(waiting['state'], 'answered')
        self.assertNotIn('confirm_operation', waiting)
        self.assertNotIn('confirm_refused', waiting)
        recorded = self.card_ops()
        self.assertEqual((len(recorded), recorded[0]['state'], self.launches()), (1, 'planned', []))
        self.now += 60
        done = self.deliver(row['id'])
        self.assertEqual(done['confirm_operation'], recorded[0]['id'])
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))     # the same record, started once
        self.assertEqual(self.deliver(row['id'])['confirm_operation'], recorded[0]['id'])
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))

    def test_a_definite_refusal_at_admission_spends_the_card_and_runs_nothing(self):
        row = self.approved('dev.reboot')

        def busy(cap_id):
            def planner(args, ctx):
                raise adm.families.PlanError('busy', 'A package transaction holds pacman\'s lock; reboot after it ends.')
            return planner
        with patch.object(adm.families, 'planner', side_effect=busy):
            done = self.deliver(row['id'])
        self.assertEqual(done['confirm_refused'], 'A package transaction holds pacman\'s lock; reboot after it ends.')
        self.assertEqual(self.deliver(row['id']).get('confirm_operation'), None)     # the planner is free again: still spent
        self.assertEqual((self.card_ops(), self.launches()), ([], []))
        self.assertIn(', but nothing ran: A package transaction holds', self.native.sent[0][1])
        self.assertEqual(len(self.native.sent), 1)

    def test_a_decline_runs_nothing_and_tells_the_agent(self):
        row = self.tap(self.shown(self.propose('dev.reboot')['card']), option=1)
        done = self.deliver(row['id'])
        self.assertEqual((done['answer'], done['state']), ('Decline', 'delivered'))
        self.assertNotIn('confirm_operation', done)
        self.assertEqual((self.changing(), self.launches()), ([], []))
        self.assertIn(f'{OWNER_NAME} declined your confirmation card ' + row['id'] + ' (dev.reboot); nothing ran.',
                      self.native.sent[0][1])
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(row['id'])
        self.assertEqual(self.changing(), [])

    def test_an_expired_card_takes_no_tap_and_runs_nothing(self):
        row = self.shown(self.propose('dev.reboot')['card'])
        self.now += 3600
        with self.assertRaisesRegex(adm.Refusal, 'expired|already expired'):
            self.tap(row)
        self.assertEqual(self.requests.get(row['id'])['state'], 'expired')
        self.assertEqual(self.deliver(row['id'])['state'], 'expired')
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(row['id'])
        self.assertEqual((self.changing(), self.native.sent), ([], []))

    def test_a_stale_tap_runs_nothing(self):
        row = self.approved('dev.reboot')
        self.now += decisions.CONFIRM_TAP_SECONDS + 1
        done = self.deliver(row['id'])
        self.assertEqual(done['confirm_refused'], 'card_stale: the approval is older than 15 minutes; nothing ran. Ask again.')
        self.assertEqual((self.changing(), self.launches()), ([], []))
        fresh = self.approved('dev.reboot', client_ref='card-2')     # exactly 15 minutes is still the owner's approval
        self.now += decisions.CONFIRM_TAP_SECONDS
        self.assertIn('confirm_operation', self.deliver(fresh['id']))

    def test_a_stop_between_the_tap_and_the_delivery_retires_the_card(self):
        row = self.approved('dev.reboot')
        self.admin.stop('fixture', f'{OWNER_NAME} said stop')                         # a stop starts a new epoch
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(row['id'])                                  # even called directly: stopped
        done = self.deliver(row['id'])
        self.assertEqual((done['state'], done['delivery']['final']), ('superseded', True))
        self.admin.resume('fixture', f'{OWNER_NAME} said resume')
        self.assertEqual(self.deliver(row['id'])['state'], 'superseded')
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(row['id'])
        self.assertEqual((self.changing(), self.launches(), self.native.sent), ([], [], []))

    def test_a_tap_is_refused_while_administration_is_stopped(self):
        row = self.shown(self.propose('dev.reboot')['card'])
        self.admin.stop('fixture', f'{OWNER_NAME} said stop')
        with self.assertRaisesRegex(adm.Refusal, 'Administration is stopped'):
            self.tap(row)
        self.assertEqual(self.requests.get(row['id'])['answer'], None)

    def test_a_changed_card_list_or_capability_table_runs_nothing(self):
        cases = {
            'the capability left the list': {k: v for k, v in decisions.CONFIRM.items() if k != 'dev.orca.maintain'},
            'its arguments left the list': dict(decisions.CONFIRM, **{'dev.orca.maintain': (
                lambda args: args.get('action') == 'update', 3600, decisions.CONFIRM['dev.orca.maintain'][2])}),
            'the effect text changed': dict(decisions.CONFIRM, **{'dev.orca.maintain': (
                decisions.CONFIRM['dev.orca.maintain'][0], 3600, lambda args: 'Restart Orca at once.')})}
        for index, (name, table) in enumerate(cases.items()):
            with self.subTest(name):
                row = self.approved('dev.orca.maintain', {'action': 'restart'}, client_ref='list-' + str(index))
                with patch.object(decisions, 'CONFIRM', table):
                    done = self.deliver(row['id'])
                self.assertEqual(done['confirm_refused'], 'card_changed: the operation or the card list changed since '
                                                          'this card; nothing ran.')
        row = self.approved('dev.orca.maintain', {'action': 'restart'}, client_ref='list-args')
        get, real = caps.get, caps.get('dev.orca.maintain')
        narrowed = dataclasses.replace(real, inputs=dict(real.inputs, action=caps.F('choice', choices=('drain', 'resume'))))
        with patch.object(caps, 'get', side_effect=lambda cap_id: narrowed if cap_id == real.id else get(cap_id)):
            done = self.deliver(row['id'])
        self.assertIn('card_changed', done['confirm_refused'])       # its sealed arguments no longer validate
        self.assertEqual((self.card_ops(), self.launches()), ([], []))
        fresh = self.approved('dev.orca.maintain', {'action': 'restart'}, client_ref='list-same')
        self.assertIn('confirm_operation', self.deliver(fresh['id']))        # the unchanged list still admits

    def test_only_j3w1s_authentic_tap_on_a_sealed_confirm_row_admits(self):
        """Admin.admit_card takes a row id and reads everything from root's records; a non-authentic row runs nothing."""
        open_row = self.shown(self.propose('dev.reboot')['card'])
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(open_row['id'])                    # no tap
        with self.assertRaises((adm.Refusal, q.Refused, OSError)):
            self.admin.admit_card('oq-' + '0' * 24)                   # no such card
        approved = self.tap(open_row)
        path = self.requests._path(approved['id'])
        forged = {
            'a reboot rewritten into a root command': lambda r: r.update(decision=dict(
                r['decision'], capability='owner.exec', args={'argv': ['true'], 'as': 'root'})),
            'new arguments under the old seal': lambda r: r.update(decision=dict(r['decision'], args={'consequence': 'x'})),
            'another decision type': lambda r: r['decision'].update(type='default'),
            'an agent-written origin': lambda r: r.update(decision_origin='om-derived'),
            'an answer that was not a card tap': lambda r: r.update(answer_source={'kind': 'chat'}),
            'a typed answer': lambda r: r.update(answer_option=None),
            'another Telegram message': lambda r: r['answer_source'].update(message_id=1),
            'another owner on the card': lambda r: r['card'].update(owner=OWNER + 1),
            'a card that was never sent': lambda r: r['card'].update(status='unsent'),
            'an invalidated row': lambda r: r['delivery'].update(invalidated='superseded'),
            'another epoch': lambda r: r.update(epoch=r['epoch'] + 1),
            'a question relabelled': lambda r: r.update(kind='question'),
            'a Decline': lambda r: r.update(answer='Decline', answer_option=1)}
        for name, change in forged.items():
            with self.subTest(name):
                row = copy.deepcopy(approved)
                change(row)
                st.write_atomic(path, st.canonical(row))
                with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
                    self.admin.admit_card(approved['id'])
        with self.subTest('a resealed forgery keeps the receipt but not the owner account'):
            row = copy.deepcopy(approved)
            row['card'].update(owner=OWNER + 1)
            row['decision_receipt'].update(owner=OWNER + 1, chat=OWNER + 1)
            st.write_atomic(path, st.canonical(row))
            self.assertTrue(decisions.authentic(row))
            with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
                self.admin.admit_card(approved['id'])
        self.assertEqual((self.changing(), self.launches()), ([], []))
        st.write_atomic(path, st.canonical(approved))
        self.assertIn('confirm_operation', self.deliver(approved['id']))

    def test_the_operation_runs_when_the_asking_agent_is_gone(self):
        row = self.approved('dev.reboot')
        del self.native.terminals['term_director']                 # its tab closed after it asked
        done = self.deliver(row['id'])
        self.assertEqual(len(self.card_ops()), 1)
        self.assertEqual(done['confirm_operation'], self.card_ops()[0]['id'])
        self.assertEqual((len(self.launches()), self.native.sent), (1, []))
        self.assertEqual(q.needs_you(self.requests.rows()), [])      # nothing is owed by j3w1
        for _ in range(8):                                           # the notice is retried with an end, never the operation
            self.requests.update(row['id'], lambda r: r['delivery'].update(next_check_at=0))
            done = self.deliver(row['id'])
        self.assertEqual((done['delivery']['final'], len(self.card_ops()), len(self.launches())), (True, 1, 1))

    def test_a_card_asked_again_before_delivery_supersedes_the_approved_one(self):
        row = self.approved('dev.reboot')
        newer = self.propose('dev.reboot', client_ref='card-2')
        done = self.deliver(row['id'])
        self.assertEqual(done['state'], 'superseded')
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(row['id'])
        self.assertEqual(self.changing(), [])
        self.assertIn('confirm_operation', self.deliver(self.tap(self.shown(newer['card']))['id']))

    def test_the_asking_agent_may_withdraw_its_open_card(self):
        row = self.shown(self.propose('dev.reboot')['card'])
        self.send({'v': 1, 'op': 'owner.close', 'id': row['id'], 'sender': {'handle': 'term_director', 'pane': 'tab:leaf'}})
        self.assertEqual(self.requests.get(row['id'])['state'], 'closed')
        with self.assertRaisesRegex(adm.Refusal, 'already closed'):
            self.tap(row)
        self.assertEqual(self.changing(), [])
        approved = self.approved('dev.reboot', client_ref='card-2')   # withdrawn after the tap, before the delivery
        self.send({'v': 1, 'op': 'owner.close', 'id': approved['id'], 'sender': {'handle': 'term_director', 'pane': 'tab:leaf'}})
        self.assertEqual(self.deliver(approved['id'])['state'], 'closed')
        with self.assertRaisesRegex(adm.Refusal, 'card_changed'):
            self.admin.admit_card(approved['id'])                     # even called directly
        self.assertEqual((self.changing(), self.launches(), self.native.sent), ([], [], []))

    def test_the_projects_card_runs_exactly_the_shown_root_command(self):
        done = self.deliver(self.approved('owner.exec', PROJECT_ADD)['id'])
        op = self.store.read(done['confirm_operation'])
        self.assertEqual((op['args'], op['plan']['facts']['as'], op['initiator']['kind']),
                         (PROJECT_ADD, 'root', 'owner-card'))
        self.assertEqual(self.launched, [['sudo', '-n', '--', 'omctl', 'projects', 'add', 'new-repo', 'apply']])

    def test_route_options_on_a_card_are_j3w1s_choice_for_the_role_admission(self):
        import om_roles_thin as om_roles
        self.assertEqual(om_roles.OWNER_ADMITTED, ('owner', 'owner-card'))
        args = {'role': 'lead', 'project': 'pod', 'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'high'}
        done = self.deliver(self.approved('dev.roles.resume', args)['id'])
        op = self.store.read(done['confirm_operation'])
        self.assertEqual((op['capability'], op['args'], op['initiator']['kind']), ('dev.roles.resume', args, 'owner-card'))
        self.assertIn(adm.front_argv(op['id'], caps.get('dev.roles.resume')), self.runner.argvs)   # its detached front


class AdmissionRaceTests(CardCase):
    """Review 2, findings 1 to 4: what may change while admission plans, a crash at the first persistence
    boundary, and a table whose expiry changed."""

    def planning(self, effect):
        """Run `effect` once, inside the planner of the next plan: the wait in which things change."""
        planner, state = adm.families.planner, {'armed': True}

        def during(cap_id):
            real = planner(cap_id)

            def plan(args, ctx):
                if state['armed']:
                    state['armed'] = False
                    effect()
                return real(args, ctx)
            return plan
        return patch.object(adm.families, 'planner', side_effect=during)

    def assert_nothing_ran(self, row):
        done = self.requests.get(row['id'])
        self.assertNotIn('confirm_operation', done)
        self.assertEqual((self.card_ops(), self.launches()), ([], []))
        return done

    def test_switch_card_refuses_if_any_target_changes_during_approval_planning(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod'}, {'role': 'director'}]}
        row = self.approved('dev.roles.switch', args)
        self.assertIn('Binding generations (target order): 0, 0', decisions.confirm_text(row['decision']))
        with self.planning(lambda: self.roles.change(
                'lead', 'pod', lambda current: current.update(incarnation='inc-replacement'))):
            self.deliver(row['id'])
        done = self.assert_nothing_ran(row)
        self.assertIn('card_changed', done['confirm_refused'])

    def test_switch_card_refuses_if_a_target_changes_after_admission_before_front(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod'}, {'role': 'director'}]}
        row = self.approved('dev.roles.switch', args)
        ident = self.deliver(row['id'])['confirm_operation']
        self.roles.change('lead', 'pod', lambda current: current.update(incarnation='inc-replacement'))
        with patch('om_admin.Admin', return_value=self.admin), patch('om_roles_thin.lifecycle') as lifecycle:
            result = self.admin.run_front(ident)
        lifecycle.assert_not_called()
        self.assertEqual(result['op']['state'], 'failed')
        self.assertEqual([target['outcome'] for target in result['role_result']['results']], ['held', 'held'])

    def test_switch_front_records_unknown_close_and_leaves_director_available(self):
        import om_roles_thin as roles
        from test_roles_thin import RunWriterNative

        lead = self.roles.change('lead', 'pod', lambda row: row.update(
            host='local', boot_id=st.boot_id(), orca_runtime=RunWriterNative.runtime, run_generation=3))
        native = RunWriterNative(lead, live=True)
        native.overrides[('terminal', 'close')] = lambda _: {'ok': False, 'code': 'runtime_timeout'}
        args = {'targets': [{'role': 'director'}, {'role': 'lead', 'project': 'pod'}]}
        card = self.approved('dev.roles.switch', args)
        ident = self.deliver(card['id'])['confirm_operation']
        with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
              patch.object(roles, 'lifecycle', real_role_lifecycle)):
            result = self.admin.run_front(ident)
        self.assertFalse(result['ok'])
        saved = self.store.read(ident)
        self.assertEqual(saved['state'], 'unknown')
        self.assertEqual(saved['role_result']['outcome'], 'unknown')
        self.assertEqual([(row['role'], row['outcome']) for row in saved['role_result']['results']],
                         [('lead', 'unknown'), ('director', 'held')])
        self.assertEqual(native.mutations(), [('terminal', 'close')])

    def test_switch_batch_records_mixed_results_and_runs_later_leads(self):
        import om_roles_thin as roles

        projects = ('pod', 'os', 'example.com')
        overrides = {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'high'}
        args = {'targets': [dict(role='lead', project=projects[0], **overrides),
                            {'role': 'lead', 'project': projects[1], 'action': 'bring-back'},
                            {'role': 'lead', 'project': projects[2]}]}
        for failure, state in (('held', 'failed'), ('failed', 'failed'), ('store', 'failed'), ('unknown', 'unknown')):
            with self.subTest(failure=failure):
                approved = self.approved('dev.roles.switch', args, client_ref='batch-' + failure)
                operation = self.deliver(approved['id'])['confirm_operation']

                def run(action, role, project, **kwargs):
                    if project == projects[1]:
                        self.assertEqual(action, 'bring-back')
                        if failure == 'store':
                            raise st.StoreError('Unreadable protected record.')
                        raise roles.RoleProblem(failure, 'fixture_problem', 'The role did not complete.')
                    self.assertEqual(action, 'switch')
                    if project == projects[0]:
                        self.assertEqual({key: kwargs[key] for key in overrides}, overrides)
                    return roles._result(action, role, project, None)

                with patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'lifecycle', side_effect=run):
                    result = self.admin.run_front(operation)
                saved = self.store.read(operation)
                self.assertEqual(saved['state'], state)
                self.assertFalse(result['ok'])
                self.assertEqual(self.admin.view(saved)['role_result'], result['role_result'])
                self.assertEqual([(r['project'], r['outcome']) for r in saved['role_result']['results']],
                                 list(zip(projects, ('succeeded', 'held' if failure == 'store' else failure, 'succeeded'))))

    def test_switch_card_stop_fences_later_targets_and_preserves_the_completed_prefix(self):
        import om_roles_thin as roles

        args = {'targets': [{'role': 'lead', 'project': 'pod'}, {'role': 'director'}]}
        card = self.approved('dev.roles.switch', args)
        operation = self.deliver(card['id'])['confirm_operation']

        def run(action, role, project, **kwargs):
            self.admin.stop('fixture', 'The owner stopped administration.')
            return roles._result(action, role, project, None)

        with patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'lifecycle', side_effect=run) as lifecycle:
            result = self.admin.run_front(operation)
        lifecycle.assert_called_once()
        self.assertEqual(result['op']['state'], 'safely-stopped')
        self.assertEqual([r['outcome'] for r in result['role_result']['results']], ['succeeded', 'held'])

    def test_approved_first_run_switch_checks_authority_and_record_at_every_write(self):
        support.role_folders(self)
        import om_roles_thin as roles
        from test_roles_thin import FakeNative

        args = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        for stop_after, expected in (
            ('no_stop', 'succeeded'), ('preparation', 'safely-stopped'),
            ('create', 'safely-stopped'), ('run-create', 'unknown'), ('competing_record', 'failed'),
        ):
            with self.subTest(stop_after=stop_after):
                self.admin.resume('fixture', 'Begin the next mocked operation.')
                self.roles.change('lead', 'pod', lambda row: row.update(
                    state='parked', terminal=None, incarnation=None, run=None, pending=None, advisor_enabled=True))
                native = FakeNative('pod', live=False)
                card = self.approved('dev.roles.switch', args, client_ref='first-run-' + stop_after)
                operation = self.deliver(card['id'])['confirm_operation']
                spec, native_call = roles._role_launch_spec, roles._local_role_call

                def prepare(*args, **kwargs):
                    draft = spec(*args, **kwargs)
                    if stop_after == 'preparation':
                        self.admin.stop('fixture', 'The owner stopped before the first pane.')
                    return draft

                def call(adapter, *words, **kwargs):
                    if words[:2] == ('orchestration', 'run-create') and stop_after == 'competing_record':
                        self.roles.change('lead', 'pod', lambda row: row.update(advisor_enabled=False))
                    reply = native_call(adapter, *words, **kwargs)
                    if kwargs.get('write') and words[1] == stop_after:
                        self.admin.stop('fixture', 'The owner stopped after the native write.')
                    return reply

                with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
                      patch.object(roles, 'lifecycle', real_role_lifecycle), patch.object(roles, '_role_launch_spec', side_effect=prepare),
                      patch.object(roles, '_local_role_call', side_effect=call)):
                    result = self.admin.run_front(operation)
                self.assertEqual(result['op']['state'], expected, result['role_result'])
                writes = [words[:2] for words, write in native.calls if write]
                row = self.roles.get('lead', 'pod')
                if stop_after == 'preparation':
                    self.assertEqual(writes, [])
                    self.assertIsNone(row['pending'])
                elif stop_after == 'no_stop':
                    self.assertEqual(writes, [('terminal', 'create'), ('orchestration', 'run-create')])
                    self.assertEqual((row['state'], row['run']), ('running', native.next_run_id))
                    self.assertIsNone(row['pending'])
                else:
                    self.assertEqual(writes, [('terminal', 'create')] +
                                     ([('orchestration', 'run-create')] if stop_after == 'run-create' else []))
                    self.assertIsNone(row['terminal'])
                    self.assertEqual(row['pending']['pane']['terminal'], native.pane['handle'])
                    self.assertTrue(native.live)
                    if stop_after == 'run-create':
                        self.assertEqual(row['pending']['run'], native.next_run_id)
                    if stop_after == 'competing_record':
                        self.assertIs(row['advisor_enabled'], False)

    @patch('om_admin_store.boot_id', new=lambda: '12345678-1234-4234-8234-123456789abc')
    def test_1304_a_first_start_by_card_with_a_lost_create_reply_is_cleared_and_then_starts_once(self):
        """R1.11: this start saved neither session nor Orca start, so nothing could ever clear it."""
        support.role_folders(self)
        import om_roles_thin as roles
        from test_roles_thin import FakeNative

        self.roles.change('lead', 'pod', lambda row: row.update(
            state='parked', terminal=None, incarnation=None, run=None, pending=None))
        native = FakeNative('pod', live=False)
        orca, lose = native.orca, [True]

        def reply(*words, **kwargs):
            if words[:2] == ('terminal', 'create') and lose:
                lose.clear()
                return {}
            return orca(*words, **kwargs)

        def switch(ref):
            card = self.approved('dev.roles.switch', {'targets': [{'role': 'lead', 'project': 'pod'}]}, client_ref=ref)
            return self.admin.run_front(self.deliver(card['id'])['confirm_operation'])['role_result']['results'][0]

        def reconcile(seconds):
            with patch.object(roles, '_scan_owner_processes', return_value=[]), \
                    patch.object(roles.time, 'time', return_value=time.time() + seconds):
                return real_role_lifecycle('reconcile', 'lead', 'pod', store=self.admin.store, native=native, rebind=True)

        with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
              patch.object(roles, 'lifecycle', real_role_lifecycle), patch.object(native, 'orca', side_effect=reply)):
            self.assertEqual(switch('first-lost')['code'], 'role_create_unverified')
            self.assertFalse(switch('first-blocked')['ok'])
            self.assertEqual(native.creates, 0)
            self.assertEqual(reconcile(60)['code'], 'role_launch_pending')
            settled = reconcile(121)
            self.assertEqual(settled['code'], 'first_launch_settled', settled)
            self.assertTrue(switch('first-again')['ok'])
            self.assertEqual(native.creates, 1)
            self.assertEqual((self.roles.get('lead', 'pod')['state'], self.roles.get('lead', 'pod')['pending']),
                             ('running', None))

            # A reply that names the new tab but not the Orca start proves no more than a lost one.
            self.roles.change('lead', 'pod', lambda row: row.update(
                state='parked', terminal=None, incarnation=None, run=None, pending=None))
            native.live = False
            native.runs.clear()

            def without_runtime(*words, **kwargs):
                answer = orca(*words, **kwargs)
                return {k: v for k, v in answer.items() if k != '_meta'} if words[:2] == ('terminal', 'create') else answer

            with patch.object(native, 'orca', side_effect=without_runtime):
                self.assertEqual(switch('second-nameless')['code'], 'role_create_unverified')
            self.assertEqual((native.creates, native.runs), (2, {}))
            self.assertFalse(switch('second-blocked')['ok'])
            self.assertNotEqual(reconcile(121)['code'], 'first_launch_settled', 'its tab is still open')
            self.assertIsNotNone(self.roles.get('lead', 'pod')['pending'])
            native.live = False
            self.assertEqual(reconcile(121)['code'], 'first_launch_settled')
            self.assertTrue(switch('second-again')['ok'])
            self.assertEqual(native.creates, 3)

    @patch('om_admin_store.boot_id', new=lambda: '12345678-1234-4234-8234-123456789abc')
    def test_1304_what_becomes_of_a_first_start_by_card_that_stopped_at_its_run(self):
        """R1.11 a1.3: the card saved neither a refused Run request nor the new Run, so reconcile could settle neither.

        Orca answers for a closed tab until it restarts, frees that tab's Run, and never marks a Run as ended."""
        support.role_folders(self)
        import om_roles_thin as roles
        from test_roles_thin import FakeNative, release_run_holder

        change, pending = roles._RoleLaunch.change, 'role_launch_pending'

        def stopped(attempt, *args, **kwargs):
            if ((attempt.saved or {}).get('pending') or {}).get('run_receipt'):
                raise OSError('stopped before the role was published')
            return change(attempt, *args, **kwargs)

        for name, tab_open, codes in (('refused', False, (pending, 'first_launch_settled')),
                                      ('created', False, (pending, pending)),
                                      ('created', True, ('first_launch_recovered',))):
            with self.subTest(name, tab_open=tab_open):
                self.roles.change('lead', 'pod', lambda row: row.update(
                    state='parked', terminal=None, incarnation=None, run=None, pending=None))
                native = FakeNative('pod', live=False, fail_run_bind=name == 'refused')
                orca = native.orca

                def reply(*words, **kwargs):
                    answer = {'_meta': {'runtimeId': native.runtime}, **orca(*words, **kwargs)}
                    if words[:2] == ('orchestration', 'run-show') and answer.get('ok'):
                        answer['result']['run'].pop('status')
                    return answer

                native.orca = reply

                def switch(ref):
                    card = self.approved('dev.roles.switch', {'targets': [{'role': 'lead', 'project': 'pod'}]},
                                         client_ref=f'{name}-{tab_open}-{ref}')
                    return self.admin.run_front(self.deliver(card['id'])['confirm_operation'])['role_result']['results'][0]

                def reconcile():
                    process = {'process': {'pid': 700, 'start_ticks': '11'}, 'handle': native.pane['handle']} if tab_open else None
                    with patch.object(roles, '_scan_owner_processes', return_value=[]), \
                            patch.object(roles, 'standing_role_process', return_value=process), \
                            patch.object(roles.time, 'time', return_value=time.time() + 121):
                        return real_role_lifecycle('reconcile', 'lead', 'pod', store=self.admin.store, native=native,
                                                   rebind=True)['code']

                with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
                      patch.object(roles, 'lifecycle', real_role_lifecycle)):
                    with patch.object(roles._RoleLaunch, 'change', stopped if name == 'created' else change):
                        self.assertFalse(switch('first')['ok'])
                    self.assertIsNotNone(self.roles.get('lead', 'pod')['pending'])
                    if not tab_open:
                        native.live = native.fail_run_bind = False
                        for run in native.runs.values():
                            release_run_holder(run, native.pane['handle'])
                    seen = [reconcile()]
                    if not tab_open:                                        # Orca restarts and forgets the closed tab.
                        native.runtime, native.pane = 'rt-next', None
                        seen.append(reconcile())
                    self.assertEqual(tuple(seen), codes)
                    again = None if tab_open else switch('again')  # A role taken over needs no other start.
                saved = self.roles.get('lead', 'pod')
                self.assertEqual((native.creates, len(native.runs)), {'refused': (2, 1), 'created': (1, 1)}[name], again)
                if codes[-1] == pending:
                    self.assertEqual(again['code'], pending)
                else:
                    self.assertEqual((saved['state'], saved['pending'], saved['run']), ('running', None, 'run_real-orca-001'))

    def test_first_role_switch_clears_only_its_own_definitively_refused_create(self):
        support.role_folders(self)
        import om_roles_thin as roles
        from om_admin_fam_pod import parse_orca
        from test_roles_thin import FakeNative

        args = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        for case in ('refused', 'ambiguous', 'competing'):
            with self.subTest(case=case):
                original = self.roles.change('lead', 'pod', lambda row: row.update(
                    state='parked', terminal=None, incarnation=None, run=None, pending=None, advisor_enabled=True))
                native = FakeNative('pod', live=False)
                orca, native_call = native.orca, roles._local_role_call
                card = self.approved('dev.roles.switch', args, client_ref='first-create-' + case)
                operation = self.deliver(card['id'])['confirm_operation']
                competing = None

                def create_reply(*words, **kwargs):
                    if words[:2] != ('terminal', 'create'):
                        return orca(*words, **kwargs)
                    if case == 'ambiguous':
                        orca(*words, **kwargs)
                        code = 'runtime_error'
                    else:
                        native.calls.append((words, kwargs['write']))
                        code = 'invalid_argument'
                    return parse_orca(1, json.dumps({'ok': False, 'error': {'code': code}}).encode(), b'')

                def call(adapter, *words, **kwargs):
                    nonlocal competing
                    reply = native_call(adapter, *words, **kwargs)
                    if case == 'competing' and words[:2] == ('terminal', 'create'):
                        competing = self.roles.change('lead', 'pod', lambda row: row.update(
                            pending=dict(row['pending'], attempt='a' * 32), advisor_enabled=False))
                    return reply

                with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
                      patch.object(roles, 'lifecycle', real_role_lifecycle), patch.object(native, 'orca', side_effect=create_reply),
                      patch.object(roles, '_local_role_call', side_effect=call)):
                    result = self.admin.run_front(operation)
                self.assertEqual([words[:2] for words, write in native.calls if write], [('terminal', 'create')])
                self.assertEqual(native.runs, {})
                target = result['role_result']['results'][0]
                row = self.roles.get('lead', 'pod')
                if case == 'ambiguous':
                    self.assertEqual((target['outcome'], target['code']), ('unknown', 'role_create_unverified'))
                    self.assertTrue(native.live)
                    self.assertEqual(row['pending']['kind'], 'role_launch')
                    self.assertIsNone(row['terminal'])
                elif case == 'competing':
                    self.assertEqual((target['outcome'], target['code']), ('held', 'role_record_changed'))
                    self.assertIsNotNone(competing)
                    self.assertEqual(row, competing)
                else:
                    self.assertEqual((target['outcome'], target['code']), ('held', 'role_create_refused'))
                    self.assertEqual(row, dict(original, updated_at=row['updated_at']))
                    self.assertIsNone(native.pane)
                    retry = self.approved('dev.roles.switch', args, client_ref='first-create-retry')
                    retry_operation = self.deliver(retry['id'])['confirm_operation']
                    with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
                          patch.object(roles, 'lifecycle', real_role_lifecycle)):
                        retried = self.admin.run_front(retry_operation)
                    self.assertTrue(retried['ok'], retried['role_result'])
                    self.assertEqual(self.roles.get('lead', 'pod')['run'], native.next_run_id)

    @patch('om_admin_store.boot_id', new=lambda: '12345678-1234-4234-8234-123456789abc')
    def bring_back_card(self, problem=None, *, exit_evidence='pane', release_run=False, reconcile=None):
        import om_roles_thin as roles
        from om_hermes_broker import Refusal as BrokerRefusal
        from test_roles_thin import RunWriterNative

        session = '11111111-2222-3333-4444-555555555555'
        route = {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'high'}

        def park(row):
            row.update(state='parked', boot_id=st.boot_id(), orca_runtime=RunWriterNative.runtime, run_generation=3,
                       terminal='term_lead-pod', incarnation='inc-lead-pod', pending=None,
                       provider_process=None, session_observation=None,
                       requested_route=route, effective_route=dict(route, effort='low') if problem == 'route' else route,
                       provider_session=None if problem == 'session' else session)
            if exit_evidence == 'process':
                row.update(provider_process={'pid': 42, 'start_ticks': '1'}, session_observation={
                    'id': session, 'source': 'claude-statusline', 'terminal': row['terminal'], 'agent': 'claude',
                    'orca_runtime': row['orca_runtime'], 'observed_at': self.now,
                    'incarnation': 'inc-stale' if problem == 'stale' else row['incarnation'],
                })

        saved = self.roles.change('lead', 'pod', park)
        lifecycle_action, _, lifecycle_evidence = exit_evidence.partition('-')
        native = RunWriterNative(saved, live=exit_evidence == 'pane' or bool(lifecycle_evidence))
        if exit_evidence == 'pane':
            native.old.update(connected=False, exitCause={'kind': 'exited'})
        if lifecycle_evidence:
            def show_exit(words):
                pane = native.panes.get(words[words.index('--terminal') + 1])
                return native.reply(terminal=pane) if pane else {'ok': False, 'code': 'terminal_not_found'}

            if lifecycle_evidence == 'exited':
                native.old.update(connected=False, exitCause={'kind': 'exited'})
            native.overrides[('terminal', 'show')] = show_exit
            lifecycle = real_role_lifecycle(lifecycle_action, 'lead', 'pod', store=self.store, native=native)
            self.assertTrue(lifecycle['ok'], lifecycle)
            saved = lifecycle['record']
            self.assertEqual(saved['exit_proof']['binding'], roles.runtime_binding(saved))
            self.assertEqual(saved['exit_proof']['kind'], 'terminal_' + lifecycle_evidence)
            native.panes.clear()
            native.calls.clear()

        if release_run:
            native.run['coordinator_handle'] = None
        command = []
        process = {'pid': 43, 'start_ticks': '2'}
        recovering = False

        def create(words):
            argv = shlex.split(words[words.index('--command') + 1])
            command[:] = argv[argv.index(roles.agent_executable(route['agent'])):]
            native.panes[native.new['handle']] = native.new
            if problem == 'create_lost':
                return {'ok': False, 'code': 'runtime_timeout'}
            return native.reply(terminal=native.new)

        def provider(pane, *, role):
            if problem == 'shell':
                return real_provider(pane, role=role, proc=self.store.root / 'empty-proc')
            argv = list(command)
            if problem == 'fresh':
                argv[argv.index('--resume')] = '--session-id'
            if native.run['coordinator_handle'] == native.new['handle']:
                if problem == 'post_provider_holder':
                    native.run['coordinator_handle'] = 'term_competing'
                elif problem == 'post_provider_generation':
                    native.run['consumer_generation'] += 1
                elif problem == 'post_conflict' and not recovering:
                    self.roles.change('lead', 'pod', lambda row: row.update(advisor_enabled=False))
            return process, argv

        def provider_status(_path):
            if problem in ('startup', 'missing_status') and not recovering:
                raise FileNotFoundError
            return {'schema': 1, 'observed_at': time.time(),
                    'session_id': native.request if problem == 'wrong_status' else session}

        def current(_):
            if problem == 'holder':
                native.run['coordinator_handle'] = 'term_competing'
            elif problem == 'generation':
                native.run['consumer_generation'] += 1
            elif problem == 'competing_write':
                self.roles.change('lead', 'pod', lambda row: row.update(advisor_enabled=False))
            elif problem == 'bind_drift' and native.run['coordinator_handle'] == native.new['handle']:
                return native.reply(run=dict(native.run, consumer_generation=5))
            elif native.run['coordinator_handle'] == native.new['handle']:
                if problem == 'wrong_pane_key':
                    return native.reply(run=dict(native.run, coordinator_pane_key='wrong:leaf'))
                if problem == 'post_broker_refusal':
                    raise BrokerRefusal('fixture', 'Broker refused native readback.')
                return native.reply(run=dict(native.run))
            return native.reply(run=None)

        def show(words):
            handle = words[words.index('--terminal') + 1]
            if handle == native.new['handle']:
                return {'ok': False, 'code': 'runtime_timeout'}
            return native.reply(terminal=native.panes.get(handle))

        native.overrides[('terminal', 'create')] = create
        if problem in ('holder', 'generation', 'competing_write', 'bind_drift', 'wrong_pane_key', 'post_broker_refusal'):
            native.overrides[('orchestration', 'run-current')] = current
        if problem == 'wrong_shown_key':
            def show_run(_):
                run = dict(native.run)
                if run['coordinator_handle'] == native.new['handle']:
                    run['coordinator_pane_key'] = 'wrong:leaf'
                return native.reply(run=run)

            native.overrides[('orchestration', 'run-show')] = show_run
        if problem == 'unreadable':
            native.overrides[('terminal', 'show')] = show
        if problem == 'occupied':
            native.old['connected'] = True
        if problem in ('bind_lost', 'bind_lost_conflict'):
            def lost_use(_):
                native.run.update(coordinator_handle=native.new['handle'], consumer_generation=4)
                return {'ok': False, 'code': 'runtime_timeout', 'run_request': native.request}

            native.overrides[('orchestration', 'run-use')] = lost_use
        if problem == 'partial_inventory':
            native.overrides[('terminal', 'list')] = lambda _: native.reply(
                terminals=[], totalCount=0, truncated=True, hostScope={'hostIds': ['local'], 'omittedHostIds': []})
        args = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'bring-back'}]}
        if problem in ('create_lost', 'bind_lost', 'bind_lost_conflict', 'post_conflict', 'post_broker_refusal'):
            args['targets'].insert(0, {'role': 'director'})
        card = self.approved('dev.roles.switch', args, client_ref=f'bring-back-{problem or exit_evidence}-{self.message}')
        self.assertIn('"action": "bring-back"', decisions.confirm_text(card['decision']))
        operation = self.deliver(card['id'])['confirm_operation']
        real_provider = roles._reopened_provider
        call = roles._local_role_call

        def native_call(adapter, *words, **kwargs):
            reply = call(adapter, *words, **kwargs)
            if problem == 'bind_lost_conflict' and words[:2] == ('orchestration', 'run-use'):
                self.roles.change('lead', 'pod', lambda row: row.update(advisor_enabled=False))
            if problem == 'stop_after_create' and words[:2] == ('terminal', 'create'):
                self.admin.stop('fixture', 'The owner stopped after creating the bring-back pane.')
            return reply

        (self.store.root / 'empty-proc').mkdir(exist_ok=True)
        with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
              patch.object(roles, 'lifecycle', real_role_lifecycle), patch.object(roles, '_reopened_provider', side_effect=provider),
              patch.object(roles, 'standing_role_process', return_value=None),
              patch.object(roles, '_prove_session_absent',
                           partial(roles._prove_session_absent, proc=self.store.root / 'empty-proc')),
              patch.object(roles, 'read_status_file', side_effect=provider_status),
              patch.object(roles, '_local_role_call', side_effect=native_call),
              patch.object(roles, 'orca_service_group_before', return_value=(111, '/om.slice/om-workloads.slice/orca-serve.service')), patch.object(roles, 'process_stat', return_value={}),
              patch.object(roles.c, 'uidgid', return_value=(1000, 1000)),
              patch.object(roles, '_rebind_live_process', return_value=saved['provider_process'] if problem == 'live' else None),
              patch('om_orca_proc.session_file', return_value=problem != 'file') as session_file):
            result = self.admin.run_front(operation)
            if reconcile is not None:
                recovering = True
                reconcile(native, result)
        if problem not in ('route', 'session', 'stale'):
            self.assertEqual(session_file.call_args.args[0]['session'], session)
        return result, native, command, saved

    def test_bring_back_card_resumes_same_session_and_route_with_exact_same_boot_exit(self):
        for evidence in ('pane', 'process'):
            with self.subTest(evidence=evidence):
                result, native, command, saved = self.bring_back_card(exit_evidence=evidence, release_run=evidence == 'process')
                self.assertEqual(result['op']['state'], 'succeeded', result['role_result'])
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
                session, route = saved['provider_session'], saved['requested_route']
                self.assertEqual(command[command.index('--resume') + 1], session)
                self.assertEqual(command[command.index('--model') + 1], route['model'])
                self.assertEqual(command[command.index('--effort') + 1], route['effort'])
                self.assertNotIn('--session-id', command)
                row = self.roles.get('lead', 'pod')
                self.assertEqual((row['provider_session'], row['effective_route'], row['run'], row['run_generation']),
                                 (session, route, saved['run'], 4))
                self.assertEqual(row['session_observation']['incarnation'], native.new['incarnationId'])
                self.assertEqual(row['provider_process'], {'pid': 43, 'start_ticks': '2'})

    def test_bring_back_card_holds_without_proof_before_create(self):
        cases = (('route', 'pane', 'retained_binding_unproved'), ('session', 'pane', 'retained_binding_unproved'),
                 ('stale', 'process', 'retained_binding_unproved'), ('file', 'pane', 'retained_session_unproved'),
                 ('occupied', 'pane', 'role_pane_conflict'), ('live', 'process', 'rebind_old_process_unverified'),
                 ('vacant_only', 'none', 'retained_exit_unproved'))
        for problem, evidence, code in cases:
            with self.subTest(problem=problem):
                result, native, _, saved = self.bring_back_card(problem, exit_evidence=evidence)
                self.assertEqual(result['op']['state'], 'failed')
                target, = result['role_result']['results']
                self.assertEqual((target['outcome'], target['code']), ('held', code))
                self.assertEqual(native.mutations(), [])
                self.assertEqual(self.roles.get('lead', 'pod'), saved)

    def test_bring_back_card_holds_a_shell_fresh_session_or_unreadable_pane_before_bind(self):
        for problem, code in (('shell', 'rebind_process_unverified'), ('fresh', 'rebind_session_unavailable'),
                              ('unreadable', 'rebind_native_unavailable')):
            with self.subTest(problem=problem):
                result, native, _, saved = self.bring_back_card(problem)
                target, = result['role_result']['results']
                self.assertEqual((target['outcome'], target['code']), ('held', code))
                self.assertEqual(native.mutations(), [('terminal', 'create')])
                row = self.roles.get('lead', 'pod')
                self.assertEqual((row['state'], row['terminal']), ('starting', saved['terminal']))
                self.assertEqual(row['pending']['pane']['terminal'], native.new['handle'])

    def test_bring_back_card_holds_run_drift_and_preserves_competing_writes(self):
        for problem, code in (('holder', 'run_holder_unverified'), ('generation', 'run_generation_changed'),
                              ('competing_write', 'role_record_changed')):
            with self.subTest(problem=problem):
                result, native, _, saved = self.bring_back_card(problem)
                target, = result['role_result']['results']
                self.assertEqual((target['outcome'], target['code']), ('held', code))
                self.assertEqual(native.mutations(), [('terminal', 'create')])
                row = self.roles.get('lead', 'pod')
                self.assertEqual(row['terminal'], saved['terminal'])
                self.assertEqual(row['pending']['run_generation'], 3)
                if problem == 'competing_write':
                    self.assertIs(row['advisor_enabled'], False)

    def test_bring_back_card_lost_native_reply_preserves_recovery_and_director(self):
        for problem in ('create_lost', 'bind_lost'):
            with self.subTest(problem=problem):
                result, native, _, saved = self.bring_back_card(problem)
                self.assertEqual(result['op']['state'], 'unknown')
                self.assertEqual([(r['role'], r['outcome']) for r in result['role_result']['results']],
                                 [('lead', 'unknown'), ('director', 'held')])
                row = self.roles.get('lead', 'pod')
                self.assertEqual(row['terminal'], saved['terminal'])
                self.assertEqual(row['pending']['previous']['terminal'], saved['terminal'])
                expected = [('terminal', 'create')]
                if problem == 'bind_lost':
                    expected.append(('orchestration', 'run-use'))
                    self.assertEqual(row['pending']['run_request'], native.request)
                    self.assertEqual(row['pending']['pane']['terminal'], native.new['handle'])
                self.assertEqual(native.mutations(), expected)
                self.assertIn(native.new['handle'], native.panes)

    def test_bring_back_card_requires_run_generation_readback_after_use(self):
        result, native, _, saved = self.bring_back_card('bind_drift')
        self.assertEqual(result['op']['state'], 'unknown')
        target, = result['role_result']['results']
        self.assertEqual((target['outcome'], target['code']), ('unknown', 'run_use_unverified'))
        row = self.roles.get('lead', 'pod')
        self.assertEqual(row['terminal'], saved['terminal'])
        self.assertEqual(row['pending']['pane']['terminal'], native.new['handle'])
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_bring_back_checks_run_after_provider_proof_and_requires_the_native_pane_key(self):
        for problem in ('post_provider_holder', 'post_provider_generation', 'wrong_pane_key', 'wrong_shown_key'):
            with self.subTest(problem=problem):
                result, native, _, saved = self.bring_back_card(problem)
                target, = result['role_result']['results']
                self.assertEqual((target['outcome'], target['code']), ('unknown', 'run_use_unverified'))
                row = self.roles.get('lead', 'pod')
                self.assertEqual(row['terminal'], saved['terminal'])
                self.assertEqual(row['pending']['pane']['terminal'], native.new['handle'])
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_post_run_conflict_and_broker_refusal_are_unknown_and_fence_director(self):
        for problem, evidence in (('post_conflict', 'run_receipt'), ('post_broker_refusal', 'run_receipt'),
                                  ('bind_lost_conflict', 'run_request')):
            with self.subTest(problem=problem):
                result, native, _, saved = self.bring_back_card(problem)
                self.assertEqual(result['op']['state'], 'unknown')
                self.assertEqual([(target['role'], target['outcome']) for target in result['role_result']['results']],
                                 [('lead', 'unknown'), ('director', 'held')])
                row = self.roles.get('lead', 'pod')
                self.assertEqual(row['terminal'], saved['terminal'])
                self.assertEqual(row['pending']['pane']['terminal'], native.new['handle'])
                self.assertEqual(native.run['coordinator_handle'], native.new['handle'])
                self.assertEqual(row['pending'][evidence], native.request if evidence == 'run_request' else {
                    'terminal': native.new['handle'], 'generation': 4})
                self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
                if problem != 'post_broker_refusal':
                    self.assertIs(row['advisor_enabled'], False)

    def test_bring_back_consumes_positive_lifecycle_exit_only_with_complete_inventory(self):
        for lifecycle in ('park-close', 'retire-close', 'park-exited', 'retire-exited'):
            for problem in (None, 'partial_inventory'):
                with self.subTest(lifecycle=lifecycle, problem=problem):
                    result, native, _, saved = self.bring_back_card(problem, exit_evidence=lifecycle)
                    target, = result['role_result']['results']
                    row = self.roles.get('lead', 'pod')
                    if problem:
                        self.assertEqual((target['outcome'], target['code']), ('held', 'rebind_inventory_unavailable'))
                        self.assertEqual(native.mutations(), [])
                        self.assertEqual(row, saved)
                    else:
                        self.assertTrue(target['ok'], target)
                        self.assertEqual(row['provider_session'], saved['provider_session'])
                        self.assertNotIn('exit_proof', row)
                        self.assertEqual(row['runtime_history'][-1]['exit'], saved['exit_proof'])
                        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

    def test_bring_back_needs_fresh_session_proof_from_the_launched_claude(self):
        for problem, code in (('missing_status', 'rebind_session_unavailable'),
                              ('wrong_status', 'rebind_session_mismatch')):
            with self.subTest(problem=problem):
                result, native, _, _ = self.bring_back_card(problem)
                target, = result['role_result']['results']
                self.assertEqual((target['outcome'], target['code']), ('held', code))
                self.assertEqual(native.mutations(), [('terminal', 'create')])
                self.assertEqual(self.roles.get('lead', 'pod')['pending']['pane']['terminal'], native.new['handle'])

    def test_standing_reconcile_only_reads_back_dispatched_bring_back_run_use(self):
        import om_roles_thin as roles

        for problem in ('stop_after_create', 'bind_lost'):
            with self.subTest(problem=problem):
                def reconcile(native, switch):
                    before = self.roles.get('lead', 'pod')
                    pending = before['pending']
                    self.assertEqual(pending['pane']['terminal'], native.new['handle'])
                    self.assertEqual(before['state'], 'starting')
                    stopped = problem == 'stop_after_create'
                    if stopped:
                        self.assertEqual(switch['op']['state'], 'safely-stopped')
                        self.assertEqual(switch['role_result']['results'][0]['code'], 'cancelled')
                        self.assertNotIn('run_use', pending)
                        self.assertEqual(self.admin.resume('fixture', 'Administration resumed.')['mode'], 'normal')
                    else:
                        self.assertEqual(switch['op']['state'], 'unknown')
                        self.assertIs(pending['run_use'], True)
                    writes = [('terminal', 'create')] + ([] if stopped else [('orchestration', 'run-use')])
                    self.assertEqual(native.mutations(), writes)

                    request = self.send({'v': 1, 'op': 'operation.request', 'sender': self.sender(),
                                         'capability': 'dev.roles.reconcile', 'args': {'role': 'lead', 'project': 'pod'},
                                         'client_ref': 'standing-reconcile-' + problem,
                                         'authority': {'duty': callers.DIRECTOR_DUTY}})['result']
                    operation = request['op']['id']
                    result = self.admin.run_front(operation)['role_result']
                    self.assertEqual(self.store.read(operation)['initiator']['kind'], 'typed-caller')
                    self.assertEqual(native.mutations(), writes)
                    if stopped:
                        self.assertEqual((result['outcome'], result['code']), ('held', 'rebind_run_not_dispatched'))
                        self.assertIn('Run use was not dispatched', result['message'])
                        self.assertEqual(self.roles.get('lead', 'pod'), before)
                        self.assertEqual(native.panes[native.new['handle']], native.new)
                        self.assertEqual((native.run['coordinator_handle'], native.run['consumer_generation']),
                                         (pending['run_holder'], pending['run_generation']))

                        cli = ['lead', 'pod', 'reconcile', '--json']
                        with patch.object(st, 'Store', return_value=self.store):
                            with contextlib.redirect_stdout(io.StringIO()) as output:
                                self.assertEqual(roles.main(cli), 0)
                            self.assertTrue(json.loads(output.getvalue())['plan'])
                            self.assertEqual(native.mutations(), writes)
                            self.assertEqual(self.roles.get('lead', 'pod'), before)
                            with contextlib.redirect_stdout(io.StringIO()) as output:
                                self.assertEqual(roles.main([*cli, 'apply']), 0)
                            result = json.loads(output.getvalue())

                    self.assertEqual(result['code'], 'reconciled_rebound', result)
                    row = self.roles.get('lead', 'pod')
                    self.assertEqual((row['terminal'], row['run'], row['run_generation'], row['provider_session']),
                                     (native.new['handle'], before['run'], 4, before['provider_session']))
                    self.assertIsNone(row['pending'])
                    self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

                self.bring_back_card(problem, reconcile=reconcile)

    def test_explicit_reconcile_settles_only_the_same_bring_back_pane_and_run(self):
        for problem, rebind in (('startup', True), ('bind_lost', False), ('bind_lost', True)):
            with self.subTest(problem=problem, rebind=rebind):
                def recover(native, result):
                    before = self.roles.get('lead', 'pod')
                    self.assertEqual(result['role_result']['results'][0]['outcome'],
                                     'held' if problem == 'startup' else 'unknown')
                    again = real_role_lifecycle('bring-back', 'lead', 'pod', store=self.store, native=native)
                    self.assertEqual(again['code'], 'role_launch_pending')
                    fixed = real_role_lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=rebind)
                    self.assertEqual(fixed['code'], 'reconciled_rebound', fixed)
                    row = fixed['record']
                    self.assertEqual((row['terminal'], row['run'], row['run_generation'], row['provider_session']),
                                     (native.new['handle'], before['run'], 4, before['provider_session']))
                    self.assertIsNone(row['pending'])
                    self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

                self.bring_back_card(problem, reconcile=recover)

    def test_explicit_reconcile_keeps_unproved_bring_back_evidence_pending(self):
        for change in ('wrong_generation', 'wrong_incarnation', 'unreadable_run'):
            with self.subTest(change=change):
                def refuse(native, _result):
                    before = self.roles.get('lead', 'pod')
                    if change == 'wrong_generation':
                        native.run['consumer_generation'] = 5
                    if change == 'wrong_incarnation':
                        native.new['incarnationId'] = 'other-incarnation'
                    if change == 'unreadable_run':
                        native.overrides[('orchestration', 'run-show')] = lambda _: {'ok': False, 'code': 'runtime_timeout'}
                    result = real_role_lifecycle('reconcile', 'lead', 'pod', store=self.store, native=native, rebind=True)
                    self.assertFalse(result['ok'])
                    self.assertEqual(self.roles.get('lead', 'pod'), before)
                    self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

                self.bring_back_card('bind_lost', reconcile=refuse)

    @patch('om_admin_store.boot_id', new=lambda: '12345678-1234-4234-8234-123456789abc')
    def test_bring_back_card_handles_running_live_shell_only_and_unfenced_panes(self):
        import om_roles_thin as roles
        from test_roles_thin import RunWriterNative

        session = '11111111-2222-3333-4444-555555555555'
        route = {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'high'}
        shell_bin = next(p for p in (pathlib.Path('/usr/bin/zsh'), pathlib.Path('/usr/bin/bash'),
                                     pathlib.Path('/bin/sh')) if p.exists())
        claude_bin = self.store.root / 'fake-claude'
        claude_bin.touch()

        def write_proc(proc_root, pid, parent, *, exe, cmdline, environ, cwd, tty=42, group=None,
                       sess=None, foreground=None, children=b''):
            path = proc_root / str(pid)
            path.mkdir()
            grp = pid if group is None else group
            sid = pid if sess is None else sess
            fg = grp if foreground is None else foreground
            (path / 'stat').write_text(f'{pid} (p) S {parent} {grp} {sid} {tty} {fg}' + ' 0' * 11 + ' 1 0 550')
            (path / 'cgroup').write_text('0::/om.slice/om-workloads.slice/orca-serve.service\n')
            (path / 'cwd').symlink_to(cwd, target_is_directory=True)
            (path / 'exe').symlink_to(exe)
            (path / 'cmdline').write_bytes(b'\0'.join(os.fsencode(a) for a in cmdline) + b'\0')
            (path / 'environ').write_bytes(b'\0'.join(os.fsencode(w) for w in environ) + (b'\0' if environ else b''))
            (path / 'fd').mkdir()
            tdir = path / 'task' / str(pid)
            tdir.mkdir(parents=True)
            (tdir / 'children').write_bytes(children)

        for case in ('live_fenced', 'unfenced', 'session_elsewhere', 'shell_only'):
            with self.subTest(case=case):
                saved = self.roles.change('lead', 'pod', lambda row: row.update(
                    state='running', boot_id=st.boot_id(), orca_runtime=RunWriterNative.runtime, run_generation=3,
                    terminal='term_lead-pod', incarnation='inc-lead-pod', pending=None, retire_close=None,
                    exit_proof=None, provider_process=None, session_observation=None,
                    requested_route=route, effective_route=route,
                    provider_session=session, requested_provider_session=session,
                ))
                native = RunWriterNative(saved, live=True)
                proc_root = self.store.root / f'proc-{case}'
                proc_root.mkdir()
                write_proc(proc_root, 100, 1, exe=shell_bin, cmdline=['/usr/bin/orca-serve'],
                           environ=[], cwd=self.store.root, tty=0)
                pane_env = ['ORCA_TERMINAL_HANDLE=term_lead-pod', 'ORCA_PANE_KEY=tab-old:leaf-old']
                if case == 'live_fenced':
                    write_proc(proc_root, 200, 100, exe=shell_bin, cmdline=['-zsh'], environ=pane_env,
                               cwd=saved['worktree'], group=200, sess=200, foreground=201, children=b'201')
                    write_proc(proc_root, 201, 200, exe=claude_bin,
                               cmdline=[str(claude_bin), '--model', route['model'], '--effort', route['effort'],
                                        '--name', roles.launch_title(saved), '--resume', session,
                                        '--settings', '{}', *roles.role_mcp_flags('lead', 'claude')],
                               environ=[*pane_env, 'OM_BROWSER_SCOPE=none'], cwd=saved['worktree'],
                               group=201, sess=200, foreground=201)
                elif case == 'unfenced':
                    write_proc(proc_root, 200, 100, exe=shell_bin, cmdline=['-zsh'], environ=pane_env,
                               cwd=saved['worktree'], group=200, sess=200, foreground=201, children=b'201')
                    write_proc(proc_root, 201, 200, exe=claude_bin,
                               cmdline=[str(claude_bin), '--resume', session], environ=pane_env,
                               cwd=saved['worktree'], group=201, sess=200, foreground=201)
                elif case == 'session_elsewhere':
                    write_proc(proc_root, 200, 100, exe=shell_bin, cmdline=['-zsh'], environ=pane_env,
                               cwd=saved['worktree'], group=200, sess=200, foreground=200)
                    write_proc(proc_root, 305, 1, exe=claude_bin, cmdline=[str(claude_bin), '--resume', session],
                               environ=[], cwd=self.store.root, tty=99, group=305, sess=305, foreground=305)
                else:
                    write_proc(proc_root, 200, 100, exe=shell_bin, cmdline=['-zsh'], environ=pane_env,
                               cwd=saved['worktree'], group=200, sess=200, foreground=200)

                command = []

                def create(words):
                    argv = shlex.split(words[words.index('--command') + 1])
                    command[:] = argv[argv.index(str(claude_bin)):]
                    native.panes[native.new['handle']] = native.new
                    return native.reply(terminal=native.new)

                native.overrides[('terminal', 'create')] = create
                args = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'bring-back'}]}
                card = self.approved('dev.roles.switch', args, client_ref=f'bb-764-{case}-{self.message}')
                operation = self.deliver(card['id'])['confirm_operation']
                real_inspect = roles._inspect_live_role_pane

                with (patch('om_admin.Admin', return_value=self.admin),
                      patch.object(roles, 'Native', return_value=native),
                      patch.object(roles, 'lifecycle', real_role_lifecycle),
                      patch.object(roles, 'agent_executable', return_value=str(claude_bin)),
                      patch.object(roles, 'orca_service_group_before', return_value=(100, '/om.slice/om-workloads.slice/orca-serve.service')),
                      patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
                      patch.object(roles, '_inspect_live_role_pane',
                                   side_effect=lambda a, r, p, rec, rt_arg: real_inspect(a, r, p, rec, rt_arg, proc=proc_root)),
                      patch.object(roles, '_prove_session_absent', partial(roles._prove_session_absent, proc=proc_root)),
                      patch.object(roles, '_reopened_provider', side_effect=lambda pane, *, role: ({'pid': 43, 'start_ticks': '2'}, list(command))),
                      patch.object(roles, 'read_status_file', return_value={'schema': 1, 'observed_at': time.time(), 'session_id': session}),
                      patch('om_orca_proc.session_file', return_value=True)):
                    result = self.admin.run_front(operation)

                target, = result['role_result']['results']
                if case == 'live_fenced':
                    self.assertEqual(result['op']['state'], 'succeeded')
                    self.assertEqual((target['outcome'], target['code']), ('succeeded', 'already_running'))
                    self.assertEqual(native.mutations(), [])
                elif case == 'unfenced':
                    self.assertEqual(result['op']['state'], 'failed')
                    self.assertEqual((target['outcome'], target['code']), ('held', 'role_provider_unfenced'))
                    self.assertEqual(native.mutations(), [])
                elif case == 'session_elsewhere':
                    self.assertEqual(result['op']['state'], 'failed')
                    self.assertEqual((target['outcome'], target['code']), ('held', 'role_session_live_elsewhere'))
                    self.assertEqual(native.mutations(), [])
                else:
                    self.assertEqual(result['op']['state'], 'succeeded', result['role_result'])
                    self.assertEqual(native.mutations(), [('terminal', 'close'), ('terminal', 'create'),
                                                          ('orchestration', 'run-use')])
                    self.assertEqual(command[command.index('--resume') + 1], session)
                    self.assertIn('--strict-mcp-config', command)
                    row = self.roles.get('lead', 'pod')
                    self.assertEqual((row['terminal'], row['run'], row['run_generation'], row['provider_session']),
                                     (native.new['handle'], saved['run'], 5 if case == 'shell_only' else 4, session))
                    self.assertEqual(row['runtime_history'][-1]['exit']['kind'], 'terminal_close')

    @patch('om_admin_store.boot_id', new=lambda: '12345678-1234-4234-8234-123456789abc')
    def test_bring_back_card_accepts_verified_stale_retire_proof_and_refuses_incomplete_receipts(self):
        import om_roles_thin as roles
        from test_roles_thin import RunWriterNative

        session = '11111111-2222-3333-4444-555555555555'
        route = {'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'high'}
        saved = self.roles.change('lead', 'pod', lambda row: row.update(
            state='running', boot_id=st.boot_id(), orca_runtime=RunWriterNative.runtime, run_generation=3,
            terminal='term_lead-pod', incarnation='inc-lead-pod', pending=None, retire_close=None,
            exit_proof=None, provider_process=None, session_observation=None,
            requested_route=route, effective_route=route,
            provider_session=session, requested_provider_session=session,
        ))
        native = RunWriterNative(saved, live=True)
        disconnected = dict(native.old, connected=False)
        shows = [native.reply(terminal=native.old), native.reply(terminal=disconnected)]
        native.overrides[('terminal', 'show')] = lambda _: shows.pop(0)
        first = real_role_lifecycle('retire', 'lead', 'pod', store=self.store, native=native)
        self.assertEqual((first['outcome'], first['code']), ('unknown', 'terminal_close_unverified'))

        empty_proc = self.store.root / 'empty-proc-retire'
        empty_proc.mkdir()
        native.panes.clear()
        stale = {'ok': False, 'code': 'terminal_handle_stale', 'outage': False, 'message': 'stale handle'}
        native.overrides[('terminal', 'show')] = lambda _: stale
        real_stale = roles._retire_stale_absence_proof
        real_absent = roles._prove_session_absent
        with (patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
              patch.object(roles, '_prove_session_absent', side_effect=lambda r, *, proc=None: real_absent(r, proc=empty_proc)),
              patch.object(roles, '_retire_stale_absence_proof', side_effect=lambda a, r, b, s, *, proc=None: real_stale(a, r, b, s, proc=empty_proc))):
            retired = real_role_lifecycle('retire', 'lead', 'pod', store=self.store, native=native)
        self.assertTrue(retired['ok'], retired)
        saved_retired = retired['record']
        self.assertNotIn('retire_close', saved_retired)
        self.assertEqual(saved_retired['exit_proof']['kind'], 'terminal_stale_absent')

        # Forged/incomplete stale receipt is refused by governed bring-back.
        forged_proof = copy.deepcopy(saved_retired['exit_proof'])
        forged_proof['readback']['provider_absent'] = False
        self.roles.change('lead', 'pod', lambda row: row.update(exit_proof=forged_proof))
        del native.overrides[('terminal', 'show')]
        native.calls.clear()
        args = {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'bring-back'}]}
        bad_card = self.approved('dev.roles.switch', args, client_ref='bb-stale-forged')
        bad_op = self.deliver(bad_card['id'])['confirm_operation']
        with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
              patch.object(roles, 'lifecycle', real_role_lifecycle), patch('om_orca_proc.session_file', return_value=True)):
            bad_res = self.admin.run_front(bad_op)
        self.assertEqual((bad_res['role_result']['results'][0]['outcome'], bad_res['role_result']['results'][0]['code']),
                         ('held', 'retained_exit_unproved'))
        self.assertEqual(native.mutations(), [])

        # Restoring the verified stale-retire receipt lets governed bring-back complete cleanly.
        self.roles.change('lead', 'pod', lambda row: row.update(exit_proof=saved_retired['exit_proof']))
        command = []

        def create(words):
            argv = shlex.split(words[words.index('--command') + 1])
            command[:] = argv[argv.index(roles.agent_executable(route['agent'])):]
            native.panes[native.new['handle']] = native.new
            return native.reply(terminal=native.new)

        native.overrides[('terminal', 'create')] = create
        good_card = self.approved('dev.roles.switch', args, client_ref='bb-stale-verified')
        good_op = self.deliver(good_card['id'])['confirm_operation']
        with (patch('om_admin.Admin', return_value=self.admin), patch.object(roles, 'Native', return_value=native),
              patch.object(roles, 'lifecycle', real_role_lifecycle),
              patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
              patch.object(roles, '_prove_session_absent', partial(roles._prove_session_absent, proc=empty_proc)),
              patch.object(roles, '_reopened_provider', side_effect=lambda pane, *, role: ({'pid': 43, 'start_ticks': '2'}, list(command))),
              patch.object(roles, 'read_status_file', return_value={'schema': 1, 'observed_at': time.time(), 'session_id': session}),
              patch('om_orca_proc.session_file', return_value=True)):
            good_res = self.admin.run_front(good_op)
        self.assertEqual(good_res['op']['state'], 'succeeded', good_res['role_result'])
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])
        row = self.roles.get('lead', 'pod')
        self.assertEqual(row['runtime_history'][-1]['exit'], saved_retired['exit_proof'])

    def test_switch_retry_returns_the_original_card_after_a_target_changes(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        row = self.approved('dev.roles.switch', args)
        ident = self.deliver(row['id'])['confirm_operation']
        self.roles.change('lead', 'pod', lambda current: current.update(incarnation='inc-replacement'))
        retry = self.propose('dev.roles.switch', args)
        self.assertEqual((retry['card'], retry['operation']), (row['id'], ident))
        self.assertEqual(len(self.cards()), 1)

    def test_interrupted_switch_card_admission_settles_the_record_if_a_target_changes(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        row = self.approved('dev.roles.switch', args)
        with patch.object(self.store, 'update', side_effect=OSError('admission ended before planning')):
            waiting = self.deliver(row['id'])
        self.assertNotIn('confirm_operation', waiting)
        operation, = self.card_ops()
        self.assertEqual(operation['state'], 'requested')
        self.roles.change('lead', 'pod', lambda current: current.update(incarnation='inc-replacement'))
        done = self.deliver(row['id'])
        settled = self.store.read(operation['id'])
        self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
        self.assertEqual(done['confirm_operation'], operation['id'])
        self.assertEqual(self.deliver(row['id'])['confirm_operation'], operation['id'])

    def test_expired_switch_approval_settles_only_the_unstarted_operation(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        row = self.approved('dev.roles.switch', args)
        with patch.object(self.store, 'update', side_effect=OSError('admission ended before planning')):
            waiting = self.deliver(row['id'])
        self.assertNotIn('confirm_operation', waiting)
        operation, = self.card_ops()
        self.assertEqual(operation['state'], 'requested')

        self.roles.change('lead', 'pod', lambda current: current.update(incarnation='inc-replacement'))
        self.now += decisions.CONFIRM_TAP_SECONDS + 60
        done = self.deliver(row['id'])
        settled, = self.card_ops()
        self.assertEqual(settled['id'], operation['id'])
        self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
        self.assertIn('card_stale', settled['verdict'])
        self.assertEqual(settled['failure']['code'], 'card_stale')
        self.assertTrue(settled['failure']['message'])
        self.assertEqual(done['confirm_operation'], operation['id'])
        self.assertEqual(self.deliver(row['id'])['confirm_operation'], operation['id'])
        self.assertEqual(self.card_ops(), [settled])
        self.assertEqual(self.launches(), [])

    def test_expired_switch_approval_stays_blocked_if_the_clock_moves_back(self):
        tap_time = self.now

        def move_clock_back(_):
            self.now = tap_time

        with self.expired_switch_recovery(move_clock_back) as (card, operation):
            done = self.deliver(card)
        self.assertEqual(done['confirm_operation'], operation['id'])
        settled = self.store.read(operation['id'])
        self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
        self.assertIn('card_stale', settled['verdict'])
        self.assertEqual(settled['failure']['code'], 'card_stale')
        self.assertTrue(settled['failure']['message'])

    @contextlib.contextmanager
    def expired_switch_recovery(self, change, *, client_ref='card-1'):
        row = self.approved('dev.roles.switch', {'targets': [{'role': 'lead', 'project': 'pod'}]},
                            client_ref=client_ref)
        with patch.object(self.store, 'update', side_effect=OSError('admission ended before planning')):
            self.deliver(row['id'])
        operation = self.admin.card_operation(row)
        self.assertEqual(operation['state'], 'requested')
        self.now += decisions.CONFIRM_TAP_SECONDS + 60
        update = self.store.update

        def before_update(ident, mutate):
            if ident == operation['id']:
                change(row['id'])
            return update(ident, mutate)

        with patch.object(self.store, 'update', side_effect=before_update):
            yield row['id'], operation

    def test_expired_switch_recovery_preserves_a_withdrawn_or_replaced_card(self):
        def withdraw(ident):
            self.requests.retire(ident, 'closed')

        def replace(_):
            self.propose('dev.roles.switch', {'targets': [{'role': 'lead', 'project': 'pod'}]}, client_ref='replacement')

        for state, reason, change in (('closed', 'withdrawn', withdraw), ('superseded', 'replaced', replace)):
            with self.subTest(state=state):
                with self.expired_switch_recovery(change, client_ref=state) as (card, operation):
                    done = self.deliver(card)
                self.assertEqual(done['state'], state)
                self.assertNotIn('confirm_operation', done)
                self.assertIn(reason, q.confirm_label(done))
                settled = self.store.read(operation['id'])
                self.assertIn('card_changed', settled['verdict'])
                self.assertIn(reason, settled['verdict'])
                self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
                self.assertEqual(self.deliver(card), done)
        self.assertEqual(self.native.sent, [])

    def test_expired_switch_recovery_reports_stop_seen_at_the_locked_check(self):
        with self.expired_switch_recovery(lambda _: self.admin.stop('fixture', f'{OWNER_NAME} said stop')) as (card, operation):
            done = self.deliver(card)
        settled = self.store.read(operation['id'])
        self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
        self.assertIn('administration stopped', settled['verdict'])
        self.assertIn('administration stopped', q.confirm_label(done))
        self.assertNotIn('confirm_operation', done)
        self.assertEqual(self.deliver(card)['state'], 'superseded')
        self.assertEqual(self.store.read(operation['id']), settled)
        self.assertEqual(self.native.sent, [])

    def test_expired_switch_recovery_settles_if_stop_arrives_before_the_start_gate(self):
        validate = decisions.validate

        def validate_after_stop(value):
            self.admin.stop('fixture', f'{OWNER_NAME} said stop')
            return validate(value)

        with self.expired_switch_recovery(lambda _: None) as (card, operation):
            with patch.object(decisions, 'validate', side_effect=validate_after_stop):
                done = self.deliver(card)
        settled = self.store.read(operation['id'])
        self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
        self.assertIn('administration stopped', settled['verdict'])
        self.assertIn('administration stopped', q.confirm_label(done))
        self.assertNotIn('confirm_operation', done)
        self.assertEqual(self.native.sent, [])

    def test_interrupted_switch_stays_blocked_after_a_failed_expiry_write(self):
        args = {'targets': [{'role': 'lead', 'project': 'pod'}]}
        row = self.approved('dev.roles.switch', args)
        with patch.object(self.store, 'update', side_effect=OSError('admission ended before planning')):
            self.deliver(row['id'])
        operation, = self.card_ops()
        tap_time = self.now
        self.now += decisions.CONFIRM_TAP_SECONDS + 60
        with patch.object(self.store, 'update', side_effect=OSError('the expiry verdict was not saved')):
            waiting = self.deliver(row['id'])
        self.assertNotIn('confirm_operation', waiting)
        self.assertEqual(self.store.read(operation['id'])['state'], 'requested')

        self.now = tap_time
        done = self.deliver(row['id'])
        settled, = self.card_ops()
        self.assertEqual(done['confirm_operation'], operation['id'])
        self.assertEqual(settled['id'], operation['id'])
        self.assertEqual((settled['state'], settled['steps'], self.launches()), ('failed', [], []))
        self.assertIn('Ask again with a new card.', settled['verdict'])

    def test_a_stop_and_resume_while_admission_plans_admits_nothing(self):
        row = self.approved('dev.reboot')
        epoch = self.store.state()['epoch']

        def stop_resume():
            self.admin.stop('fixture', f'{OWNER_NAME} said stop')
            self.admin.resume('fixture', f'{OWNER_NAME} said resume')
        with self.planning(stop_resume):
            self.deliver(row['id'])
        self.assertGreater(self.store.state()['epoch'], epoch)
        done = self.assert_nothing_ran(row)
        self.assertIn('card_changed', done.get('confirm_refused', 'card_changed: retired'))

    def test_a_withdrawal_or_supersession_while_admission_plans_admits_nothing(self):
        def withdrawn(ident):
            self.requests.retire(ident, 'closed')

        def superseded(ident):
            def change(r):
                r.update(state='superseded')
                r['delivery'].update(invalidated='superseded', final=True)
            self.requests.update(ident, change)
        for index, change in enumerate((withdrawn, superseded)):
            with self.subTest(change=change.__name__):
                row = self.approved('dev.reboot', client_ref='race-' + str(index))
                with self.planning(lambda: change(row['id'])):
                    self.deliver(row['id'])
                self.assert_nothing_ran(row)

    def test_the_fifteen_minutes_are_checked_again_after_planning(self):
        row = self.approved('dev.reboot')

        def slow():
            self.now += decisions.CONFIRM_TAP_SECONDS + 1
        with self.planning(slow):
            self.deliver(row['id'])
        done = self.assert_nothing_ran(row)
        self.assertIn('card_stale', done['confirm_refused'])

    def test_the_operation_carries_the_cards_epoch(self):
        row = self.approved('dev.reboot')
        op = self.store.read(self.deliver(row['id'])['confirm_operation'])
        self.assertEqual(op['epoch'], row['epoch'])

    def test_a_withdrawal_while_the_settlement_is_previewed_settles_nothing(self):
        op = self.unknown()
        row = self.approved('admin.resolve', {'op': op, 'outcome': 'failed', 'evidence': 'Checked: absent.'})
        settle = adm.Admin.card_settlement

        def previewed(admin, args):
            found = settle(admin, args)
            self.requests.retire(row['id'], 'closed')            # the asking agent withdrew during the read
            return found
        with patch.object(adm.Admin, 'card_settlement', previewed):
            self.deliver(row['id'])
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        self.assertNotIn('resolved', self.store.read(op))
        self.assertNotIn('confirm_operation', self.requests.get(row['id']))

    def test_a_crash_between_the_record_and_its_plan_never_spends_the_card_for_an_unstarted_operation(self):
        row = self.approved('dev.reboot')
        update, state = self.store.update, {'crash': True}

        def crashing(op_id, mutate):
            if state['crash']:
                state['crash'] = False
                raise OSError('the admission unit died')        # after create_unique, before `planned`
            return update(op_id, mutate)
        with patch.object(self.store, 'update', side_effect=crashing):
            waiting = self.deliver(row['id'])
        self.assertNotIn('confirm_operation', waiting)
        recorded = self.card_ops()
        self.assertEqual((len(recorded), recorded[0]['state'], self.launches()), (1, 'requested', []))
        self.now += 60
        done = self.deliver(row['id'])
        op = self.store.read(done['confirm_operation'])
        self.assertEqual(op['id'], recorded[0]['id'])
        self.assertIn(op['state'], ('starting', 'running'))
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))
        self.assertEqual(self.deliver(row['id'])['confirm_operation'], op['id'])
        self.assertEqual((len(self.card_ops()), len(self.launches())), (1, 1))

    def test_an_unstarted_record_whose_card_went_stale_is_never_reported_as_admitted(self):
        row = self.approved('dev.reboot')
        update, state = self.store.update, {'crash': True}

        def crashing(op_id, mutate):
            if state['crash']:
                state['crash'] = False
                raise OSError('the admission unit died')
            return update(op_id, mutate)
        with patch.object(self.store, 'update', side_effect=crashing):
            self.deliver(row['id'])
        self.now += decisions.CONFIRM_TAP_SECONDS + 60
        done = self.deliver(row['id'])
        self.assertNotIn('confirm_operation', done)
        self.assertIn('card_stale', done['confirm_refused'])
        self.assertEqual(self.launches(), [])

    def test_a_changed_expiry_in_the_table_invalidates_an_older_card(self):
        args = {'role': 'director'}
        row = self.shown(self.propose('dev.roles.retire', args)['card'])
        self.assertEqual(row['expires_in_s'], 86400)
        listed, _, effect = decisions.CONFIRM['dev.roles.retire']
        self.now += 2 * 3600                                     # two hours old under a table that now says one hour
        with patch.object(decisions, 'CONFIRM', dict(decisions.CONFIRM, **{'dev.roles.retire': (listed, 3600, effect)})):
            done = self.deliver(self.tap(row)['id'])
        self.assertIn('card_changed', done['confirm_refused'])
        self.assertEqual(self.card_ops(), [])

    def test_a_card_operation_is_marked_for_watch_while_the_mark_is_absent_and_never_rewritten(self):
        row = self.approved('dev.reboot')
        op = self.store.read(self.deliver(row['id'])['confirm_operation'])
        self.assertIs(op.get('watch'), True)
        self.assertEqual(op['source']['run'], self.roles.get('director')['run'])
        self.assertEqual(self.admin.admit_card(row['id']), op['id'])
        self.assertEqual(self.store.read(op['id']), op, 'a retry never rewrites a marked operation')
        self.store.update(op['id'], lambda o: o.update(watch=False))    # Watch queued its mail
        handled = self.store.read(op['id'])
        self.deliver(row['id'])
        self.assertEqual(self.admin.admit_card(row['id']), op['id'])
        self.assertEqual(self.store.read(op['id']), handled, 'a retry after the mail never marks again')
        self.store.update(op['id'], lambda o: o.pop('watch'))           # an admission cut off before the mark
        other = self.approved('dev.roles.retire', {'role': 'director'}, client_ref='card-2')
        with patch.object(self.admin, '_admit', return_value={'op': {'id': op['id']}, 'duplicate': True}):
            self.assertEqual(self.admin.admit_card(other['id']), op['id'])     # an operation it did not create
        self.assertNotIn('watch', self.store.read(op['id']))
        self.assertEqual(self.admin.admit_card(row['id']), op['id'])            # its own card's retry marks it
        self.assertIs(self.store.read(op['id'])['watch'], True)


class ProposalRaceTests(CardCase):
    """Review 2, finding 2: the proposer is verified again after the dry plan and bound under the store lock."""
    planning = AdmissionRaceTests.planning

    def replace_seat(self):
        self.roles.change('director', None, lambda row: row.update(incarnation='inc-director2'))

    def test_a_seat_replaced_while_the_dry_plan_runs_records_no_card(self):
        with self.planning(self.replace_seat), self.assertRaises(adm.Refusal):
            self.propose('dev.reboot')
        self.assertEqual(self.cards(), [])

    def test_a_seat_that_stopped_running_while_the_dry_plan_runs_records_no_card(self):
        def parked():
            self.roles.change('director', None, lambda row: row.update(state='parked'))
        with self.planning(parked), self.assertRaisesRegex(
                adm.Refusal, 'No exact running role and effective fixed route bind this operation recipient'):
            self.propose('dev.reboot')
        self.assertEqual(self.roles.get('director')['state'], 'parked')
        self.assertEqual(self.cards(), [])

    def test_a_stop_and_resume_while_the_dry_plan_runs_records_no_card(self):
        def stop_resume():
            self.admin.stop('fixture', f'{OWNER_NAME} said stop')
            self.admin.resume('fixture', f'{OWNER_NAME} said resume')
        with self.planning(stop_resume), self.assertRaises(adm.Refusal):
            self.propose('dev.reboot')
        self.assertEqual(self.cards(), [])

    def test_a_proposal_that_spans_stop_and_resume_never_retires_a_card_of_the_new_epoch(self):
        # Correction review: the refused proposal still holds the OLD epoch; it must not sweep requests with it.
        def stop_resume_then_a_new_card():
            self.admin.stop('fixture', f'{OWNER_NAME} said stop')
            self.admin.resume('fixture', f'{OWNER_NAME} said resume')
            self.fresh = self.propose('dev.reboot', client_ref='card-after-resume')['card']
        with self.planning(stop_resume_then_a_new_card), self.assertRaises(adm.Refusal):
            self.propose('dev.reboot')
        row = self.requests.get(self.fresh)
        self.assertEqual((row['state'], row['epoch']), ('open', self.admin.state()['epoch']))
        self.assertEqual([card['id'] for card in self.cards()], [self.fresh])

    def test_the_binding_is_checked_under_the_store_lock_after_the_second_native_check(self):
        check, calls = callers._native_check, []

        def then_replaced(*args, **kw):
            check(*args, **kw)
            calls.append(1)
            if len(calls) == 2:                                  # the check after the plan passed; then the seat changed
                self.replace_seat()
        with patch.object(callers, '_native_check', then_replaced), self.assertRaisesRegex(
                adm.Refusal, 'changed|recipient'):
            self.propose('dev.reboot')
        self.assertEqual((len(calls), self.cards()), (2, []))


class SettlementTests(CardCase):
    def settle(self, op, outcome='failed'):
        return {'op': op, 'outcome': outcome, 'evidence': 'No comment by this operation on #62.'}

    def test_approve_settles_the_ordinary_unknown_once_on_j3w1s_word(self):
        op = self.unknown()
        row = self.approved('admin.resolve', self.settle(op))
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        self.store.update(op, lambda o: o.setdefault('steps', []).append(
            {'n': 2, 'kind': 'readback', 'unit': 'om-govx-readback.service', 'state': 'failed'}))   # a later readback step
        done = self.deliver(row['id'])
        record = self.store.read(op)
        self.assertEqual((record['state'], done['confirm_operation']), ('failed', op))
        self.assertEqual((record['resolved']['by'], record['resolved']['session'], record['resolved']['evidence']),
                         ('owner-card', row['id'], 'No comment by this operation on #62.'))
        self.assertEqual(self.card_ops(), [])                        # a settlement creates no operation
        self.assertIn('OS settled ' + op + ' as failed.', self.native.sent[0][1])
        import om_telegram_relay as telegram
        self.assertIn('<b>Result</b> Approved; settled <code>' + op + '</code> as failed',
                      telegram.Relay._owner_text(done).splitlines())
        before = self.store.read(op)
        self.assertEqual(self.deliver(row['id'])['confirm_operation'], op)
        self.assertEqual(self.store.read(op), before)

    def test_a_tap_is_settled_although_another_process_holds_the_store_briefly(self):
        import subprocess
        import sys
        op = self.unknown()
        row = self.approved('admin.resolve', self.settle(op))
        resolve = self.admin.resolve
        holders = []

        def contended(*args, **kw):     # another OS process takes the lock right before the settlement write
            holder = subprocess.Popen([sys.executable, '-c', 'import fcntl, sys, time\n'
                                       'f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX)\n'
                                       'print("held", flush=True); time.sleep(0.6)', str(self.store.lock_path)],
                                      stdout=subprocess.PIPE, text=True)
            self.addCleanup(holder.stdout.close)
            self.addCleanup(holder.wait)
            self.assertEqual(holder.stdout.readline(), 'held\n')
            holders.append(holder)
            return resolve(*args, **kw)

        with patch.object(self.admin, 'resolve', side_effect=contended):
            done = self.deliver(row['id'])
        self.assertEqual(len(holders), 1)
        self.assertEqual((self.store.read(op)['state'], done.get('confirm_operation')), ('failed', op))
        self.assertNotIn('confirm_refused', done)

    def test_a_tap_that_meets_a_long_busy_store_is_kept_and_retried_without_a_new_card(self):
        op = self.unknown()
        row = self.approved('admin.resolve', self.settle(op))
        before = self.store.read(op)
        lock = self.store.lock

        def busy(*, _blocking=True):
            if _blocking:
                return lock()
            raise st.LockBusy(11, 'busy')

        with patch.object(adm, 'SETTLEMENT_LOCK_WAIT_S', 0.1), patch.object(self.store, 'lock', side_effect=busy):
            kept = self.deliver(row['id'])
        self.assertEqual(kept['state'], 'answered')
        self.assertNotIn('confirm_refused', kept)
        self.assertNotIn('confirm_operation', kept)
        self.assertIn('LockBusy; nothing sent', kept['delivery']['detail'])
        self.assertEqual(self.store.read(op), before)
        self.assertEqual(self.native.sent, [])                       # nobody is told it failed
        self.now = kept['delivery']['next_check_at'] + 1
        done = self.deliver(row['id'])
        self.assertEqual((self.store.read(op)['state'], done['confirm_operation']), ('failed', op))
        self.assertEqual(self.store.read(op)['resolved']['session'], row['id'])

    def test_a_kept_tap_still_ends_with_its_tap_window(self):
        op = self.unknown()
        row = self.approved('admin.resolve', self.settle(op))
        with patch.object(self.admin, 'resolve', return_value={'outcome': 'refused', 'reason': {'code': 'settlement_busy'}}):
            self.assertNotIn('confirm_refused', self.deliver(row['id']))
        self.now += 86400 * 2
        self.assertIn('card_stale', self.deliver(row['id'])['confirm_refused'])
        self.assertEqual(self.store.read(op)['state'], 'unknown')

    def test_a_crash_after_the_settlement_is_the_same_settlement(self):
        op = self.unknown()
        row = self.approved('admin.resolve', self.settle(op))
        self.assertEqual(self.admin.admit_card(row['id']), op)       # deliver died before the row write
        before = self.store.read(op)
        self.assertEqual(self.deliver(row['id'])['confirm_operation'], op)
        self.assertEqual(self.store.read(op), before)

    def test_a_settlement_that_changed_since_the_card_records_nothing(self):
        for repo, name, change in (                # an unknown outcome keeps its repository's lock: one repository each
                (test_admin.OS_REPO, 'it was settled meanwhile',
                 lambda op: self.admin.resolve(op, 'succeeded', {'kind': 'owner', 'session': '7'})),
                (test_admin.POD_REPO, 'it is another operation under the same id', lambda op: self.store.update(
                    op, lambda o: o.update(created_at='2026-01-01T00:00:00+00:00'))),
                (f'{adm.c.GITHUB_USER}/example.com', 'it now restores a role', None)):
            with self.subTest(name):
                op = self.unknown(repo)
                row = self.approved('admin.resolve', self.settle(op), client_ref='settle-' + name.replace(' ', '-')[:20])
                if change is None:
                    restoring = self.admin.preview_resolution(op, 'failed')
                    restoring['reason'] = dict(restoring['reason'], action='begin_restore')
                    with patch.object(adm.Admin, 'preview_resolution', return_value=restoring):
                        done = self.deliver(row['id'])
                else:
                    change(op)
                    done = self.deliver(row['id'])
                self.assertRegex(done['confirm_refused'], 'card_changed|card_settlement')
                self.assertNotEqual((self.store.read(op).get('resolved') or {}).get('by'), 'owner-card')

    def test_a_lead_settles_only_its_own_repositorys_operation_at_admission_too(self):
        op = self.unknown(test_admin.POD_REPO)
        row = self.approved('admin.resolve', self.settle(op), role='lead', project='pod')
        with patch.object(adm, 'operation_project', return_value='os'):
            done = self.deliver(row['id'])
        self.assertIn('card_changed', done['confirm_refused'])
        self.assertEqual(self.store.read(op)['state'], 'unknown')
        again = self.approved('admin.resolve', self.settle(op), role='lead', project='pod', client_ref='card-2')
        self.assertEqual(self.deliver(again['id'])['confirm_operation'], op)
        self.assertEqual(self.native.sent[-1][0], 'run:run_lead-pod')


class ReadersTests(CardCase):
    """Every reader of the new principal: who may read a card operation, how its end is told, where it is made."""

    def test_only_the_proposing_seat_reads_a_card_operation(self):
        done = self.deliver(self.approved('dev.reboot')['id'])
        show = lambda role, project=None: self.send({'v': 1, 'op': 'operation.show', 'id': done['confirm_operation'],
                                                     'sender': self.sender(role, project)})
        self.assertEqual(show('director')['result']['op']['id'], done['confirm_operation'])
        for role, project in (('lead', 'os'), ('lead', 'pod')):
            with self.subTest(role=role, project=project), self.assertRaisesRegex(adm.Refusal, 'another exact caller'):
                show(role, project)
        # The next incarnation of the same seat reads it: the cards for an Orca restart end the session that asked.
        self.roles.change('director', None, lambda row: row.update(terminal='term_director2', run='run_director2',
                                                                     incarnation='inc-director2'))
        seat = self.roles.get('director')
        self._terminal(seat, seat['effective_route']['agent'])
        self.native.routes[seat['terminal']] = seat['effective_route']
        self.assertEqual(show('director')['result']['op']['id'], done['confirm_operation'])

    def test_the_end_of_a_card_operation_is_always_told_as_a_reply_to_its_card(self):
        from datetime import datetime

        row = self.approved('dev.roles.retire', {'role': 'director'})
        op = self.store.read(self.deliver(row['id'])['confirm_operation'])
        self.assertIsNone(adm.announcement(op))                      # still running
        for state, heading, words, result in (
                ('succeeded', '✅ <b>Delivered · Retire the Director or one repository lead</b>', 'completed.',
                 '<b>Result</b> Completed.'),
                ('failed', '❌ <b>Failed · Retire the Director or one repository lead</b>', 'failed: the role is busy',
                 '<b>Why</b> the role is busy'),
                ('unknown', '⚠️ <b>Needs a check · Retire the Director or one repository lead</b>',
                 'ended with an unknown outcome (OS does not repeat it).',
                 '<b>Result</b> Ended with an unknown outcome (OS does not repeat it).')):
            ended = dict(op, state=state, verdict='the role is busy' if state == 'failed' else None)
            with self.subTest(state=state):
                # No transition proves when this copy reached the state, so the small line shows no time.
                self.assertEqual(adm.announcement(ended).splitlines(), [
                    heading.partition(' · ')[0] + '</b>', '<b>What</b> Retire the Director or one repository lead',
                    result, '', '<i>OS</i>'])
                self.assertEqual(adm.announcement(ended, released=True).splitlines(), [
                    heading, '<b>Result</b> The confirmed operation dev.roles.retire (' + op['id'] + ') ' + words,
                    '<b>Operation</b> <code>' + op['id'] + '</code>'])
        self.assertIsNone(adm.announcement(dict(op, state='succeeded', initiator={'kind': 'typed-caller'})))
        self.store.update(op['id'], lambda o: o.update(state='running'))
        changed_at = datetime.fromisoformat('2026-11-28T17:14:00+00:00')
        with patch.object(adm.c, 'iso_now', return_value=changed_at):
            self.store.update(op['id'], lambda o: o.update(state='succeeded'))
        self.admin.announce(self.store.read(op['id']))
        sent = self.relay.notices()[-1]
        self.assertEqual(sent['reply_to'], row['card']['message_id'])
        self.assertEqual(sent['text_html'], '✅ <b>Delivered</b>\n<b>What</b> Retire the Director or one repository lead\n'
                         f'<b>Result</b> Completed.\n\n<i>OS · Changed {support.configured_time(changed_at).day_hhmm}</i>')
        self.assertNotIn(op['id'], sent['text_html'])

    def test_the_owner_card_principal_is_made_in_one_place(self):
        """`owner-card` as an initiator or source kind is written only by Admin.admit_card; every other mention reads."""
        made = re.compile(r"""['"]kind['"]\s*:\s*['"]owner-card['"]""")
        found = {}
        for path in sorted(LIB.rglob('*.py')):
            lines = [n for n, line in enumerate(path.read_text().splitlines(), 1) if made.search(line)]
            if lines:
                found[path.name] = lines
        self.assertEqual(set(found), {'om_admin.py'})
        source = (LIB / 'om_admin.py').read_text().splitlines()
        start = next(n for n, line in enumerate(source, 1) if line.startswith('    def admit_card('))
        end = next(n for n, line in enumerate(source, 1) if n > start and line.startswith('    def '))
        self.assertTrue(found['om_admin.py'] and all(start < n < end for n in found['om_admin.py']), found)

    def test_no_request_field_or_peer_becomes_the_owner_card_principal(self):
        """The public entries derive `who` from the pinned peer; a claimed card principal admits nothing."""
        for who in ({'kind': 'owner-card', 'peer': 'owner'}, {'kind': 'owner-card', 'peer': 'hermes'}):
            with self.subTest(who=who), self.assertRaises(adm.Refusal):
                self.admin.request({'v': 3, 'capability': 'dev.reboot', 'args': {}, 'client_ref': 'claimed'}, who)
        for req in ({'v': 1, 'op': 'owner.deliver', 'id': 'oq-' + '0' * 24},
                    {'v': 1, 'op': 'owner.answer', 'nonce': 'x', 'message_id': 1, 'owner': OWNER, 'chat': OWNER,
                     'option': 0, 'source': {'kind': 'telegram', 'update_id': 1, 'message_id': 1, 'date': int(self.now)}}):
            with self.subTest(op=req['op']), self.assertRaises(adm.Refusal):
                self.send(req)                                       # an Orca agent is not the relay
        self.assertEqual(self.changing(), [])

    def test_the_card_as_the_relay_renders_it(self):
        import om_telegram_relay as telegram
        row = self.requests.get(self.propose('dev.roles.retire', {'role': 'director'})['card'])
        text = telegram.Relay._owner_text(row)
        lines = text.split('\n')
        self.assertEqual(lines[0], '🟡 <b>Confirm · Retire role</b>')
        self.assertEqual(lines[2], '<b>What</b> ' + html.escape(row['question'].splitlines()[0]))
        self.assertEqual(lines[-1], '<blockquote expandable>Operation: dev.roles.retire {&quot;role&quot;: &quot;director&quot;}</blockquote>')
        self.assertEqual(lines[4], '<b>Why</b> &quot;' + REASON + '&quot; (the asking agent\'s words)')
        self.assertRegex(lines[6], r'\A<b>Expires</b> (\w{3} )?\d\d:\d\d\Z')
        self.assertEqual(len(lines), 13)
        self.assertTrue(telegram.Relay._owner_shaped({'text': lines[0].replace('<b>', '').replace('</b>', '')}))
        done = self.deliver(self.tap(self.shown(row['id']))['id'])
        self.assertIn('<b>Result</b> Approved; admitted as <code>' + done['confirm_operation'] + '</code>',
                      telegram.Relay._owner_text(done).splitlines())
        self.assertNotIn('Expires', telegram.Relay._owner_text(done))

    def test_unknown_outcome_operation_notice_says_needs_a_check_never_unavailable(self):
        """#658: unknown-outcome operation notices say 'Needs a check' rather than 'Unavailable'."""
        row = self.approved('dev.roles.retire', {'role': 'director'})
        op = self.store.read(self.deliver(row['id'])['confirm_operation'])
        for initiator, expected_footer in (
                (op['initiator'], '<i>OS</i>'),
                ({'kind': 'hermes-gateway'}, '<i>OM Hermes</i>'),
        ):
            ended = dict(op, state='unknown', verdict=None, initiator=initiator, steps=[{'state': 'unknown'}])
            visible = adm.announcement(ended)
            self.assertIsNotNone(visible)
            self.assertEqual(visible.splitlines()[0], '⚠️ <b>Needs a check</b>')
            self.assertEqual(visible.splitlines()[-1], expected_footer)
            self.assertNotIn('Unavailable', visible)
            released = adm.announcement(ended, released=True)
            self.assertIsNotNone(released)
            self.assertTrue(released.startswith('⚠️ <b>Needs a check'), released)
            self.assertNotIn('Unavailable', released)


class _FakeOrcaDrain:
    """Deterministic Orca fixture for DRAINED card tests (supports census, ordering, busy state, automations)."""
    def __init__(self, *, runtime='rt-drain-1'):
        self.runtime = runtime
        self.terminals = [
            {'handle': 'term_director', 'title': 'Director', 'worktreePath': f'{adm.c.HOME}/worktrees/os/director',
             'agentIdentity': 'claude', 'incarnationId': 'inc-dir-1', 'executionHostId': 'local',
             'worktreeId': 'wt-1', 'ptyId': 'pty-1', 'tabId': 'tab-1', 'leafId': 'leaf-1', 'connected': True, 'orphaned': False},
            {'handle': 'term_pod-lead', 'title': 'pod lead', 'worktreePath': f'{adm.c.HOME}/worktrees/pod/lead',
             'agentIdentity': 'claude', 'incarnationId': 'inc-pod-1', 'executionHostId': 'local',
             'worktreeId': 'wt-2', 'ptyId': 'pty-2', 'tabId': 'tab-2', 'leafId': 'leaf-2', 'connected': True, 'orphaned': False},
        ]
        self.pids = {'term_director': 4243, 'term_pod-lead': 4244}      # Orca's process for each awake tab
        self.runs = []
        self.workers = []
        self.automations = [
            {'id': 'auto-1', 'name': 'Nightly check', 'enabled': True, 'updatedAt': 'v1'},
            {'id': 'auto-2', 'name': 'Hourly sweep', 'enabled': True, 'updatedAt': 'v1'},
        ]
        self.truncated = False
        self.omit_runtime = False
        self.omit_total_count = False
        self.omit_local_scope = False
        self.fail_on = set()
        self.edits = []
        self.calls = []
        self.on_call = None

    def __call__(self, *words):
        self.calls.append(tuple(words))
        if self.on_call is not None:
            self.on_call(words)
        key = ' '.join(words[:2])
        if key in self.fail_on:
            return {'ok': False, 'code': 'orca_unavailable', 'message': 'simulated outage'}
        meta = {} if self.omit_runtime else {'_meta': {'runtimeId': self.runtime}}
        if words[:2] == ('terminal', 'list'):
            scope = {'hostIds': ['remote-1'], 'omittedHostIds': ['local']} if self.omit_local_scope else {
                'hostIds': ['local'], 'omittedHostIds': []}
            res = {
                'terminals': copy.deepcopy(self.terminals),
                'truncated': self.truncated,
                'hostScope': scope,
            }
            if not self.omit_total_count:
                res['totalCount'] = len(self.terminals)
            return {'ok': True, **meta, 'result': res}
        if words[:1] == ('status',):
            return {'ok': True, **meta, 'result': {'runtime': {'runtimeId': self.runtime, 'appVersion': '1.5.0'}}}
        if words[:2] == ('diagnostics', 'memory'):
            return {'ok': True, **meta, 'result': {'worktrees': [
                {'worktreeId': t['worktreeId'], 'sessions': [{'sessionId': t['ptyId'], 'pid': self.pids[t['handle']],
                                                              'paneKey': t['tabId'] + ':' + t['leafId']}]}
                for t in self.terminals if t['handle'] in self.pids]}}
        if words[:2] == ('orchestration', 'run-list'):
            return {'ok': True, **meta, 'result': {
                'runs': copy.deepcopy(self.runs), 'nextCursor': None, 'truncated': False,
                'page': {'hasMore': False, 'returned': len(self.runs)},
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            }}
        if words[:2] == ('orchestration', 'worker-list'):
            return {'ok': True, **meta, 'result': {
                'workers': copy.deepcopy(self.workers), 'truncated': False,
                'page': {'limit': 50, 'total': len(self.workers), 'hasMore': False, 'nextCursor': None},
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}, 'scope': {'source': 'all'},
            }}
        if words[:2] == ('automations', 'list'):
            return {'ok': True, **meta, 'result': {
                'automations': copy.deepcopy(self.automations), 'truncated': False, 'totalCount': len(self.automations),
            }}
        if words[:2] == ('automations', 'show'):
            aid = words[2]
            auto = next((a for a in self.automations if str(a['id']) == str(aid)), None)
            return {'ok': True, 'result': {'automation': copy.deepcopy(auto)}} if auto else {'ok': False, 'code': 'not_found'}
        if words[:2] == ('automations', 'edit'):
            aid, flag = words[2], words[3]
            for auto in self.automations:
                if str(auto['id']) == str(aid):
                    auto['enabled'] = (flag == '--enabled')
                    auto['updatedAt'] = 'v2' if flag == '--disabled' else 'v3'
                    self.edits.append((aid, flag))
                    return {'ok': True, 'result': {'automation': copy.deepcopy(auto)}}
            return {'ok': False, 'code': 'not_found'}
        if words[:2] == ('terminal', 'show'):
            handle = words[-1]
            term = next((t for t in self.terminals if t['handle'] == handle), None)
            return {'ok': True, 'result': {'terminal': copy.deepcopy(term)}}
        if words[:2] == ('terminal', 'wait'):
            return {'ok': False, 'code': 'timeout', 'message': 'turn is busy'}
        return {'ok': False, 'code': 'unknown', 'message': ' '.join(words)}


class DrainCardTests(CardCase):
    """End-to-end verified card tap tests for DRAINED exercising real window/grant/resume boundaries."""

    def setUp(self):
        import om_roles_thin
        self.real_role_lifecycle = om_roles_thin.lifecycle
        real_planner = adm.families.planner
        super().setUp()
        import os
        import om_orca
        import om_orca_maintenance as om
        import om_orca_resume as resume
        import om_orca_update
        import om_orca_window as ow
        self.real_cgroup_census = om._cgroup_session_census
        self._os = os
        self.orca = _FakeOrcaDrain()
        self.service_state = {
            'ActiveState': 'active', 'InvocationID': 'inv-before-1', 'MainPID': '4242',
            'ControlGroup': '/system.slice/orca-serve.service',
        }
        self.cgroup_census = {
            'processes': {'4242': 100, '4243': 101, '4244': 102},
            'tty_sessions': 2,
            'tty_leaders': {4243, 4244},
            'fg_agents': 2,
            'detached_agents': [],
        }
        self.proc_starts = {'4242': 100, '4243': 101, '4244': 102}
        self.pod_paused, self.pod_drained, self.pod_commands = {}, {}, []

        def hold_metadata(holds):
            return {agent: {'agent': agent, 'reason': None, 'ttl': None, 'until': None, **hold}
                    for agent, hold in holds.items()}

        def pod_models(argv, **kwargs):
            from om_orca_window import utc
            words = argv[argv.index('models') + 1:]
            self.pod_commands.append(words)
            if words == ['status', '--json']:
                return 0, json.dumps({'schema': 'pod-models/v1', 'status': {'preferences': {
                    'status': 'ok', 'paused_agents': list(self.pod_paused),
                    'paused_meta': hold_metadata(self.pod_paused),
                    'soft_drained_agents': list(self.pod_drained),
                    'soft_drained_meta': hold_metadata(self.pod_drained)}}})
            action = words[0]
            agents = [words[i + 1] for i, word in enumerate(words) if word == action]
            owner = words[words.index('--owner') + 1]
            for agent in agents:
                for holds in (self.pod_paused, self.pod_drained):
                    existing = holds.get(agent, {}).get('owner')
                    if existing is not None and existing != owner:
                        return 2, 'pool_hold_owned'
            if '--drain' in words:
                ttl = int(words[words.index('--ttl') + 1])
                for agent in agents:
                    self.pod_paused.pop(agent, None)
                    self.pod_drained[agent] = {'owner': owner, 'reason': words[words.index('--reason') + 1],
                                               'ttl': ttl, 'until': utc(self.now + ttl)}
            else:
                for agent in agents:
                    self.pod_paused.pop(agent, None)
                    self.pod_drained.pop(agent, None)
            return 0, ''

        def _dir_open(root, *, owner=None):
            return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(adm.families, 'planner', side_effect=real_planner))
        stack.enter_context(patch.object(om, 'broker_reader', return_value=self.orca))
        stack.enter_context(patch.object(om, 'not_running', side_effect=lambda: self.service_state['ActiveState'] != 'active'))
        stack.enter_context(patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 2}))
        stack.enter_context(patch.object(om, '_service', side_effect=lambda: dict(self.service_state)))
        stack.enter_context(patch.object(om, '_cgroup_session_census', side_effect=lambda _cg: copy.deepcopy(self.cgroup_census)))
        stack.enter_context(patch.object(om, '_journal_id', return_value=None))
        capture = adm.c.capture
        stack.enter_context(patch.object(adm.c, 'capture', side_effect=lambda argv, **kw:
                                         pod_models(argv, **kw) if 'models' in argv else capture(argv, **kw)))
        stack.enter_context(patch.object(om, 'interrupted', return_value=False))
        stack.enter_context(patch.object(ow, 'ROOT', self.store.root / 'orca-windows'))
        stack.enter_context(patch.object(ow, '_service', side_effect=lambda: dict(self.service_state)))
        stack.enter_context(patch.object(ow, '_processes', side_effect=lambda cg: dict(self.proc_starts) if cg else {}))
        stack.enter_context(patch.object(ow, '_start', side_effect=lambda pid: self.proc_starts.get(str(pid))))
        stack.enter_context(patch.object(ow, '_boot_id', return_value='boot-test-1'))
        stack.enter_context(patch.object(ow, 'executor_identity',
                                         side_effect=lambda store, op_id: {'uid': 0, 'op': op_id,
                                                                           'unit': 'om-govr-' + op_id[3:] + '-1.service',
                                                                           'invocation': 'a' * 32, 'boot': 'boot-test-1'}))
        stack.enter_context(patch.object(resume, 'ROOT', self.store.root / 'orca-resume'))
        stack.enter_context(patch.object(resume, '_OWNER_UID', os.geteuid()))
        stack.enter_context(patch.object(resume, '_directory', side_effect=_dir_open))
        stack.enter_context(patch.object(om_orca_update, 'read_journal', return_value={
            'id': 'tx-drain-1', 'selected': {'version': '1.6.0'}, 'previous': '1.5.0',
            'policy': 'pol-1', 'launchers': {}, 'allow_pending': True,
        }))
        stack.enter_context(patch.object(om_orca, 'latest_ready', side_effect=lambda: {'runtimeId': self.orca.runtime}))
        stack.enter_context(patch('om_hold.assert_no_hold'))
        self.drain_list_dir = self.tmp / 'drain-lists'
        self.drain_list_dir.mkdir(exist_ok=True)
        stack.enter_context(patch.object(om, 'DRAIN_LIST_DIR', self.drain_list_dir))

    def _one_tap(self, seats, *, failed_source=None, runtime=None, reason=REASON, client_ref='card-1'):
        import om_orca_maintenance as om
        sources = {name: {'ok': name != failed_source, 'code': None, 'detail': None}
                   for name in ('roles', 'terminals', 'worktrees', 'pod', 'analysts', 'claude_launch_settings')}
        complete = not failed_source and all(s['status'] != 'UNKNOWN' for s in seats)
        report = {'runtime': runtime or self.orca.runtime, 'seats': seats, 'sources': sources,
                  'ok': complete, 'complete': complete}
        with (patch('om_seat_report.build_report', return_value=report),
              patch('om_maintenance_inputs.load_plan', return_value={'plan': {}}),
              patch.object(om, '_read_pod_implement_hold', return_value=None),
              patch('om_neighbour_restart.restart_blocker', return_value=None),
              patch.object(adm.families, 'planner', return_value=lambda args, ctx: dict(PLANNED['dev.system.maintain']))):
            return self.propose('dev.system.maintain', {'plan_digest': 'sha256:' + 'c' * 64, 'reboot': True},
                                reason=reason, client_ref=client_ref)

    def test_settled_restart_cards_do_not_block_a_reader_with_the_old_binding_keys(self):
        import om_seat_report as sr
        from om_work.status import _live_owner_card

        parked = sr._classify_role(dict(self.roles.get('lead', 'os'), state='parked'),
                                   [], set(), None, None, self.admin.registered)
        confirm = decisions.confirm

        def old_confirm(value):
            if value['capability'] == 'dev.system.maintain' and value['args'].get('reboot'):
                decisions.exact(value['binding'], {'down', 'runtime', 'count', 'names', 'digest', 'rows'})
            return confirm(value)

        for state in ('delivered', 'expired'):
            with self.subTest(state=state):
                card = self._one_tap([parked], client_ref='restart-' + state)['card']
                row = self.shown(card)
                if state == 'delivered':
                    self.tap(row, option=1)
                    self.deliver(card)
                else:
                    self.now += 3600
                    self.requests.expire()
                saved = self.requests.get(card)
                self.assertEqual(saved['state'], state)
                self.assertEqual(saved['decision']['binding']['inactive_seats'], ['os lead'])
                with patch.object(decisions, 'confirm', side_effect=old_confirm):
                    with self.assertRaises(q.Refused):
                        decisions.validate(saved['decision'])
                    self.assertIsNone(_live_owner_card(saved, saved['epoch'], self.now))
                    self.assertEqual(self.admin.reconcile().unreadable, 0)
                    other = self.propose('dev.reboot', client_ref='other-' + state)['card']
                    listed = self.as_relay({'v': 1, 'op': 'owner.cards'})['requests']
                    self.assertIn(other, [item['id'] for item in listed])
                    self.assertEqual(self.shown(other)['card']['status'], 'sent')
                    self.assertEqual(self.requests.get(card)['decision'], saved['decision'])

    def test_one_tap_claim_publishes_when_package_count_pushes_names_over_limit(self):
        import om_orca_maintenance as om
        import om_seat_report as sr
        parked = sr._classify_role(dict(self.roles.get('lead', 'pod'), state='parked'),
                                   [], set(), None, None, self.admin.registered)
        self.orca.terminals = [
            dict(self.orca.terminals[0], handle=f'term_agent{i}', ptyId=f'pty-{i}', tabId=f'tab-{i}',
                 worktreePath=f'/tasks/{i}/work', worktreeId=f'wt-{i}', title=f'Task {i:02d} ' + 'x' * 51)
            for i in range(50)]
        self.cgroup_census.update(tty_sessions=50, fg_agents=50)
        card = self._one_tap([parked], reason='Update.')['card']
        self.assertFalse(om.drain_names_need_workboard(self.requests.get(card)))
        with patch('om_maintenance_inputs.load_plan', return_value={'plan': {'upgrades': ['tool'] * 12}}):
            sent, _ = self._deliver_card_via_relay(card)
        self.assertIn('12 packages', sent[0]['body'])
        self.assertIn('All names: Workboard', sent[0]['body'])
        data = om.read_drain_list(q.workboard_card_id(card), directory=self.drain_list_dir)
        self.assertIsNotNone(data)
        self.assertEqual(data['inactive_seats'], ['pod lead'])
        self.assertEqual(data['names'], self.requests.get(card)['decision']['binding']['names'])

    def test_one_tap_names_inactive_seats_separately_from_live_sessions(self):
        import om_seat_report as sr
        import om_telegram_relay as telegram
        leads = [sr._classify_role(dict(self.roles.get('lead', project), state=state),
                                   [], set(), None, None, self.admin.registered)
                 for project, state in (('os', 'parked'), ('example.com', 'retired'))]
        idle = sr._seat('coordinator', 'coordinator:os:demo', 'coordinator os demo', 'UNKNOWN',
                        worktree='/work/demo', run='run_demo', run_state='live',
                        reason='coordinator_association_unproved', detail='run_holder_unbound')
        reply = self._one_tap([*leads, idle])
        self.assertEqual([c[:2] for c in self.orca.calls].count(('terminal', 'list')), 1)
        self.assertIn(idle['seat'], [item.get('seat') for item in reply['notices']])
        row = self.requests.get(reply['card'])
        self.assertEqual(row['decision']['binding']['count'], 2)
        self.assertEqual(row['decision_seal'], st.digest(row['decision']))
        for message in (row['question'], telegram.Relay._update_restart_card_html(row)):
            self.assertIn('coordinator os demo', message)
            self.assertIn('pod lead', message)
        self.assertEqual(self._one_tap([])['card'], reply['card'])

    def test_one_tap_refuses_live_or_unproved_seats(self):
        import om_seat_report as sr
        parked = sr._classify_role(dict(self.roles.get('lead', 'os'), state='parked'),
                                   [], set(), None, None, self.admin.registered)
        live = sr._classify_role(dict(self.roles.get('lead', 'pod'), state='parked'),
                                 [], set(), None, None, self.admin.registered)
        for seat, options in (
                (live, {}), (dict(live, status='DUPLICATE'), {}),
                (dict(parked, run_holder='term_director'), {}),
                (dict(parked, recorded_handle='term_director'), {}),
                (dict(parked, status='UNKNOWN', reason='rebind_launch_unverified'), {}),
                (parked, {'failed_source': 'roles'}), (parked, {'failed_source': 'terminals'}),
                (parked, {'runtime': 'other-runtime'})):
            with self.subTest(seat=seat, options=options), self.assertRaisesRegex(adm.Refusal, 'card_plan'):
                self._one_tap([seat], **options)
        self.cgroup_census = None
        with self.assertRaisesRegex(adm.Refusal, 'cgroup process census'):
            self._one_tap([parked])
        self.assertEqual(self.cards(), [])

    def test_one_tap_long_notice_keeps_the_complete_list_on_workboard(self):
        import om_browser_ui.server as ui
        import om_orca_maintenance as om
        import om_seat_report as sr
        import om_telegram_relay as telegram
        seats = [sr._seat('analyst', f'analyst:{i}', f'analyst <{i}> ' + 'example ' * 7, 'OWED',
                          worktree='/work/lab', run=f'run_{i}', run_state='live') for i in range(80)]
        row = self.requests.get(self._one_tap(seats)['card'])
        self.assertTrue(om.drain_names_need_workboard(row))
        message = telegram.Relay._update_restart_card_html(row)
        self.assertLessEqual(telegram._utf16_len(telegram._TelegramHTML(message).text), 4096)
        self.assertIn('80 seats', message)
        card_id = q.workboard_card_id(row['id'])
        om.publish_drain_list(card_id, row['decision']['binding'], directory=self.drain_list_dir)
        data = om.read_drain_list(card_id, directory=self.drain_list_dir)
        self.assertEqual(data['count'], 2)
        self.assertEqual(data['inactive_seats'], [s['label'] for s in seats])
        self.assertIn('analyst &lt;79&gt;', ui.render_drain_list_html(data))

    def _run_real_maintain_step(self, op_id, *, systemctl_calls, update_calls=None, before_ready=None,
                                native_ports=False, update_runner=None):
        """Exercise real maintain_step, real om_orca_window.unit/begin/LifecycleGrant/om_orca_resume."""
        import om_orca
        import om_orca_maintenance as om
        import om_orca_update as update
        import om_orca_window as ow
        op = self.store.read(op_id)
        self.store.update(op_id, lambda o: o.update(state='running'))
        step = {'op': op_id, 'n': 1, 'capability': op['capability'], 'args': op['args'],
                'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}

        order = []
        census, lifecycle_check = om.drain_census, ow.lifecycle_check

        def after_census(*args, **kwargs):
            result = census(*args, **kwargs)
            order.append('final_census')
            return result

        def check_lifecycle(*args, **kwargs):
            order.append('lifecycle_check')
            return lifecycle_check(*args, **kwargs)

        def fake_systemctl(argv, **kwargs):
            if argv[0] == 'systemctl' and argv[1] in ('start', 'stop', 'restart'):
                systemctl_calls.append(list(argv))
            if argv[:2] in (['systemctl', 'stop'], ['systemctl', 'restart']):
                self.assertEqual(order[-1], 'final_census')
                if before_ready is not None:
                    before_ready(ow.lifecycle().state()['root'])
                # Native adapter: simulate old invocation ending and new invocation starting.
                self.proc_starts.clear()
                if argv[1] == 'restart':
                    self.service_state.update(ActiveState='active', InvocationID='inv-after-2', MainPID='9001')
                    self.proc_starts['9001'] = 500
                    self.orca.runtime = 'rt-after-2'
                else:
                    self.service_state.update(ActiveState='inactive', InvocationID='', MainPID='0', ControlGroup='')
            elif argv[:2] == ['systemctl', 'start']:
                self.service_state.update(ActiveState='active', InvocationID='inv-after-3', MainPID='9100',
                                          ControlGroup='/system.slice/orca-serve.service')
                self.proc_starts.clear()
                self.proc_starts['9100'] = 600
                self.orca.runtime = 'rt-after-3'
            return 0, ''

        def real_restart_adapter(gate):
            # Uses real om_orca_window.control + om_orca_window.unit + real LifecycleGrant!
            gate.check()
            with ow.control(gate.window):
                res = ow.unit('restart', runner=fake_systemctl, window=gate.window)
            # Exercise post-stop grant.check() via real _authority (Finding 1)!
            gate.lifecycle.check()
            return {'action': 'restart', 'activated_policy': False, 'before': 'inv-before-1',
                    'runtime_id': self.orca.runtime, 'version': '1.5.0', 'window': res['window']}

        def real_update_adapter(target, gate):
            gate.check()
            if update_calls is not None:
                update_calls.append(target)
            with ow.control(gate.window):
                ow.unit('stop', runner=fake_systemctl, window=gate.window)
                # Exercise post-stop lifecycle_effect('start') + grant.check() with real owner-card verifier!
                with ow.lifecycle_effect('start'):
                    ow.unit('start', runner=fake_systemctl, window=gate.window)
            return {'action': 'update', 'previous': '1.5.0', 'version': '1.6.0',
                    'before': 'inv-before-1', 'target': target, 'runtime_id': self.orca.runtime}

        def update_transaction(target, gate):
            update_calls.append(target)
            with ow.control(gate.window):
                update.stop()
                with ow.lifecycle_effect('start'):
                    ow.unit('start', runner=update.checked_command)
            return {'action': 'updated', 'version': '1.6.0', 'runtime': {'invocation_id': self.orca.runtime}}

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(om_orca, 'latest_ready', side_effect=lambda: {'runtimeId': self.orca.runtime}))
            stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                        'invocation_changed': True, 'terminals_after': 2}))
            stack.enter_context(patch.object(om, 'already', return_value=None))
            stack.enter_context(patch.object(om, 'drain_census', side_effect=after_census))
            stack.enter_context(patch.object(ow, 'lifecycle_check', side_effect=check_lifecycle))
            if native_ports:
                stack.enter_context(patch.object(om_orca, 'management', side_effect=contextlib.nullcontext))
                stack.enter_context(patch.object(om_orca, 'lifecycle_guard'))
                stack.enter_context(patch.object(om_orca, '_guard'))
                stack.enter_context(patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}))
                stack.enter_context(patch.object(om_orca, 'status', return_value={'inspected': True, 'errors': []}))
                stack.enter_context(patch.object(om_orca, 'pending', return_value=False))
                stack.enter_context(patch.object(om_orca, 'record_generation'))
                stack.enter_context(patch.object(om_orca, '_native_run', side_effect=fake_systemctl))
                stack.enter_context(patch.object(om, '_version', return_value='1.5.0'))
                stack.enter_context(patch.object(update, 'apply_governed', side_effect=update_runner or update_transaction))
                stack.enter_context(patch.object(update, 'service', side_effect=lambda: dict(self.service_state)))
                stack.enter_context(patch.object(update, 'capture', side_effect=fake_systemctl))
                stack.enter_context(patch.object(ow, 'prune_stopped_status'))
            else:
                stack.enter_context(patch.object(om, 'restart', side_effect=real_restart_adapter))
                stack.enter_context(patch.object(om, 'update', side_effect=real_update_adapter))
            try:
                res = om.maintain_step(step, read=self.orca, store=self.store, sleep=lambda _s: None,
                                       clock=lambda: self.now)
            except BaseException:
                self.store.update(op_id, lambda o: o.update(state='failed'))
                raise
            self.store.update(op_id, lambda o: o.update(state='succeeded'))
            return res

    def test_open_drain_card_holds_governed_dispatches_and_discloses_last_moment_gap(self):
        """Hold governed dispatches and disclose that a terminal opened in the last moment before the stop may also end."""
        import om_telegram_relay as telegram
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True},
                            reason='Drain with dispatch hold.', client_ref='drain-hold-dispatches-1')
        row = self.requests.get(prop['card'])
        expected_note = 'a terminal opened in the last moment before the stop may also end'
        self.assertIn(expected_note, row['question'])
        self.assertIn(expected_note, telegram.Relay._owner_text(row))
        # While the drain card is open, governed session starts and work dispatches are held by Admin._gate.
        with self.assertRaisesRegex(adm.Refusal, 'drain_card_pending'):
            self.admin._gate(caps.get('dev.roles.start'))
        with self.assertRaisesRegex(adm.Refusal, 'drain_card_pending'):
            self.admin._gate(caps.get('work.handover'))
        # Unrelated capabilities (e.g. admin.ops / dev.orca.maintain itself) are not blocked by the dispatch hold.
        self.admin._gate(caps.get('dev.orca.maintain'))
        # Once the drain card is withdrawn/closed, governed dispatches are permitted again.
        self.requests.update(row['id'], lambda r: r.update(state='closed'))
        self.admin._gate(caps.get('dev.roles.start'))
        self.admin._gate(caps.get('work.handover'))

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_real_unit_window_grant_preserves_two_real_seats_launch_ops_and_owed_manifest(self):
        """Exercise real unit/window/grant/_authority/resume; snapshot 2 real seats, launch ops & owed entries."""
        support.role_folders(self)
        import om_admin_fam_pod as pod
        import om_orca_resume as resume
        import om_orca_window as ow
        import om_roles_thin as roles
        import om_telegram_relay as telegram
        from test_roles_thin import FakeNative

        # Confirm shared Pod OWNER_SOURCES was NOT widened to include owner-card.
        self.assertNotIn('owner-card', pod.OWNER_SOURCES)

        def start_seat(role, project=None):
            existing = self.roles.get(role, project)
            args = {'role': role, **({'project': project} if project else {})}
            approved = self.approved('dev.roles.start', args, client_ref='start-' + role)
            admitted = self.deliver(approved['id'])
            op = self.store.read(admitted['confirm_operation'])
            route = roles.default_route(role, project)
            terminal = self.orca.terminals[0 if role == 'director' else 1]
            runtime = self.orca.runtime
            # The shared seeded seats admit the cards. The launch fixture starts each seat's first Run.
            self.roles.change(role, project, lambda r: r.update(
                state='unstarted', terminal=None, incarnation=None, run=None,
                requested_route=route, effective_route=route))

            class SeatNative(FakeNative):
                def orca(self, *words, **kwargs):
                    if words[:2] == ('terminal', 'create'):
                        self.live = True
                        self.pane = terminal
                        return self.reply(terminal=terminal)
                    return super().orca(*words, **kwargs)

            native = SeatNative(project or 'os', live=False)
            native.runtime = runtime
            native.next_run_id = existing['run']
            with (patch.object(roles, 'Native', return_value=native),
                  patch.object(roles, 'lifecycle', self.real_role_lifecycle)):
                result = roles.FRONT['dev.roles.start'](op, args, op['initiator'], admin=self.admin)
            receipt = result['role_result']
            self.assertEqual(receipt['code'], 'started')
            self.assertEqual(receipt['record'], self.roles.get(role, project))
            self.assertTrue(receipt['record']['provider_session'])
            self._terminal(receipt['record'], route['agent'])
            self.native.routes[terminal['handle']] = route
            return result['op']

        dir_op = start_seat('director')
        lead_op = start_seat('lead', 'pod')

        dir_record = self.roles._path('director')
        lead_record = self.roles._path('lead', 'pod')
        dir_before = dir_record.read_bytes()
        lead_before = lead_record.read_bytes()
        dir_op_before = (self.store.root / 'ops' / (dir_op['id'] + '.json')).read_bytes()
        lead_op_before = (self.store.root / 'ops' / (lead_op['id'] + '.json')).read_bytes()

        # Propose drain restart card (sessions are busy: terminal wait times out).
        args = {'action': 'restart', 'drain': True}
        prop = self.propose('dev.orca.maintain', args, reason='Drain for Orca restart.', client_ref='drain-restart-real')
        row = self.requests.get(prop['card'])
        self.assertIn('Drain and restart Orca (DRAINED)', row['question'])
        self.assertIn('Live sessions ending (2):', row['question'])
        self.assertIn('Claude in director (Director)', row['question'])
        self.assertIn('Claude in lead (pod lead)', row['question'])
        rendered = telegram.Relay._owner_text(row)
        self.assertIn('🛑 This stops 2 sessions.', rendered)
        self.assertIn('<blockquote expandable>', rendered)
        self.assertIn('Claude in director (Director)', rendered)
        self.assertIn('Claude in lead (pod lead)', rendered)

        done = self.deliver(self.tap(self.shown(row['id']))['id'])
        op_id = done['confirm_operation']

        systemctl_calls = []
        def owed_before_ready(window):
            captured = resume.load(window['id'])
            self.assertIsNone(captured['ready'])
            self.assertTrue(resume.owed(captured))

        result = self._run_real_maintain_step(op_id, systemctl_calls=systemctl_calls, before_ready=owed_before_ready)
        self.assertEqual(systemctl_calls, [['systemctl', 'restart', 'orca-serve.service']])
        self.assertIn('Orca restarted', result['verdict'])

        # Verify real window event and real om_orca_resume owed manifest entries exist and authenticate!
        events = ow._events(self.store.root / 'orca-windows')
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertIsNone(ow._authority(ev['intent'], self.admin, self.store.state()))
        self.assertEqual(ev['intent']['live_handles'], ['term_director', 'term_pod-lead'])
        manifest = resume.load(ev['intent']['id'], root=self.store.root / 'orca-resume')
        self.assertEqual(sorted(e['handle'] for e in manifest['entries']), ['term_director', 'term_pod-lead'])
        self.assertTrue(all(e['state'] == 'held' for e in manifest['entries']))
        self.assertTrue(manifest['ready'])
        self.assertTrue(all(e['reason'] == 'manual_resume' for e in manifest['entries']))
        self.assertFalse(resume.owed(manifest))

        # Snapshot check: both REAL seat records and both REAL launch/admission op records are completely unchanged!
        self.assertEqual(dir_record.read_bytes(), dir_before)
        self.assertEqual(lead_record.read_bytes(), lead_before)
        self.assertEqual((self.store.root / 'ops' / (dir_op['id'] + '.json')).read_bytes(), dir_op_before)
        self.assertEqual((self.store.root / 'ops' / (lead_op['id'] + '.json')).read_bytes(), lead_op_before)

        # Also exercise real update with post-stop lifecycle_effect('start') verifying crossed owner-card grant!
        self.service_state.update(ActiveState='active', InvocationID='inv-before-2', MainPID='9001',
                                  ControlGroup='/system.slice/orca-serve.service')
        self.cgroup_census['processes'] = {'9001': 500, '9002': 501, '9003': 502}
        self.proc_starts = {'9001': 500, '9002': 501, '9003': 502}
        u_prop = self.propose('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True},
                              reason='Drain for Orca update.', client_ref='drain-update-real')
        u_done = self.deliver(self.tap(self.shown(u_prop['card']))['id'])
        u_calls, updates = [], []
        u_res = self._run_real_maintain_step(u_done['confirm_operation'], systemctl_calls=u_calls, update_calls=updates,
                                             native_ports=True)
        self.assertEqual(updates, ['reviewed'])
        self.assertEqual(u_calls, [['systemctl', 'stop', 'orca-serve.service'], ['systemctl', 'start', 'orca-serve.service']])
        self.assertIn('Orca updated', u_res['verdict'])

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_executor_running_during_systemd_run_already_has_durable_card_binding(self):
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='fast-executor')
        row = self.tap(self.shown(prop['card']))
        calls = []
        actual_runner = self.admin.runner

        def launch(argv, **kwargs):
            if argv[0] == 'systemd-run':
                op_id = argv[-2]
                self.assertEqual(self.requests.get(row['id'])['confirm_operation'], op_id)
                result = self._run_real_maintain_step(op_id, systemctl_calls=calls, native_ports=True)
                self.assertIn('Orca restarted', result['verdict'])
            return actual_runner(argv, **kwargs)

        with patch.object(self.admin, 'runner', side_effect=launch):
            done = self.deliver(row['id'])
            self.deliver(row['id'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(done['confirm_operation'], self.card_ops()[0]['id'])

    def test_word_card_recovers_saved_operation_before_any_executor_starts(self):
        approved = self.approved('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='torn-spend')
        first = self.admin._mark_card_spent_locked

        with patch.object(self.admin, '_mark_card_spent_locked', side_effect=OSError('fixture card write failed')):
            self.deliver(approved['id'])
        created, = self.card_ops()
        self.assertEqual(created['state'], 'requested')
        self.assertFalse(any(argv[0] == 'systemd-run' for argv in self.runner.argvs))

        with patch.object(self.admin, '_mark_card_spent_locked', wraps=first) as mark:
            recovered = self.deliver(approved['id'])
            self.assertEqual(mark.call_count, 1)
        self.assertEqual(recovered['confirm_operation'], created['id'])
        self.assertEqual(len(self.card_ops()), 1)
        self.assertEqual(sum(argv[0] == 'systemd-run' for argv in self.runner.argvs), 1)

    def test_decline_releases_only_our_pod_holds_even_when_courtesy_mail_is_unknown(self):
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='pod-hold')
        row = self.shown(prop['card'])
        expected = ['--drain', 'codex', '--drain', 'claude', '--drain', 'antigravity',
                    '--owner', 'om-drained', '--reason', 'DRAINED card ' + row['id'] + ' out', '--ttl', '3600']
        self.assertIn(expected, self.pod_commands)
        self.pod_paused['codex'] = {'reason': 'an independent owner pause'}
        self.pod_drained.pop('codex')
        declined = self.tap(row, option=1)
        with patch('om_admin_fam_pod.send_to_run', return_value={'state': 'unknown'}):
            self.deliver(declined['id'])
        self.assertIn(['--unpause', 'claude', '--unpause', 'antigravity', '--owner', 'om-drained'],
                      self.pod_commands)
        self.assertIn('codex', self.pod_paused)
        self.admin._gate(caps.get('dev.roles.start'))

    def test_existing_pod_hold_counts_as_held_and_is_never_changed(self):
        # #1297: a quota or owner pause on one provider refused every DRAINED card.
        import om_orca_maintenance as om
        from om_orca_window import utc

        hold = {'owner': 'om-quota', 'reason': 'quota pause', 'ttl': 600, 'until': utc(self.now + 600)}
        self.pod_paused['claude'] = dict(hold)
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='pod-conflict')
        row = self.shown(prop['card'])
        self.assertEqual(row['card']['status'], 'sent')
        self.assertEqual([words[:4] for words in self.pod_commands if '--drain' in words],
                         [['--drain', 'codex', '--drain', 'antigravity']])
        self.assertEqual(self.pod_paused, {'claude': hold})
        om.check_pod_drain_hold(self.store, row['id'], now=self.now)

        # The last step reads the hold again: one that expired, or was lifted early, no longer holds Pod.
        with self.assertRaisesRegex(ValueError, 'start work again on claude, because its pause ended'):
            om.check_pod_drain_hold(self.store, row['id'], now=self.now + 601)
        del self.pod_paused['claude']
        with self.assertRaisesRegex(ValueError, 'start work again on claude, because its pause ended'):
            om.check_pod_drain_hold(self.store, row['id'], now=self.now)
        self.pod_paused['claude'] = dict(hold)

        self.requests.update(row['id'], lambda r: r.update(state='closed'))
        om.reconcile_pod_drain_hold(self.admin)
        self.assertEqual((self.pod_paused, self.pod_drained), ({'claude': hold}, {}))

    def test_drain_card_goes_out_when_every_provider_is_already_held(self):
        for agent in ('codex', 'claude', 'antigravity'):
            self.pod_paused[agent] = {'owner': 'director', 'reason': f'{OWNER_NAME} pause'}
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='pod-all-held')
        self.assertEqual(self.shown(prop['card'])['card']['status'], 'sent')
        self.assertFalse([words for words in self.pod_commands if '--drain' in words])
        self.assertEqual(set(self.pod_paused), {'codex', 'claude', 'antigravity'})

    def test_sleeping_tab_is_named_apart_and_ends_nothing(self):
        # #1297: one sleeping Sample job tab refused the card; after an Orca restart 59 of 60 tabs sleep.
        import om_decisions
        import om_orca_maintenance as om

        base = om.drain_census(self.orca, store=self.store, include_snapshot=True)
        desk = {'handle': 'term_desk', 'title': 'Sample job', 'worktreePath': f'{adm.c.HOME}/worktrees/os/desk',
                'agentIdentity': 'claude', 'incarnationId': None, 'ptyId': None, 'executionHostId': 'local',
                'tabId': 'tab-3', 'leafId': 'leaf-3', 'connected': False, 'writable': False, 'verdict': 'exited',
                'orphaned': False}
        self.orca.terminals.append(desk)
        census = om.drain_census(self.orca, store=self.store, include_snapshot=True)
        self.assertEqual((census['count'], census['live_handles']), (3, base['live_handles']))
        self.assertNotEqual(census['digest'], base['digest'])
        live, asleep = om_decisions.drain_names(census)
        self.assertEqual((live, asleep), (base['names'], ['sleeping: Claude in desk (Sample job)']))
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='sleeping')
        question = self.shown(prop['card'])['question']
        self.assertIn('Live sessions ending (2):', question)
        self.assertIn('Sleeping tabs without a terminal session (1): sleeping: Claude in desk (Sample job)', question)

        def refuses(message, *, tab={}, leaders={4243, 4244}, pids={}):
            with patch.dict(desk, tab), patch.dict(self.orca.pids, pids), \
                    patch.dict(self.cgroup_census, {'tty_leaders': leaders, 'tty_sessions': len(leaders)}), \
                    self.assertRaisesRegex(om.DrainCensusError, message):
                om.drain_census(self.orca, store=self.store)

        for change in ({'orphaned': True}, {'ptyId': 'pty-3'}, {'verdict': 'unverifiable'}):
            with self.subTest(change=change):
                refuses('disconnected or orphaned|identity is incomplete', tab=change)
        with self.subTest('a process on the sleeping tab'):
            refuses('more active terminal sessions', leaders={4243, 4244, 4299})
        with self.subTest('an awake tab without a process'):
            refuses('without a complete cgroup TTY census', leaders={4243})
        with self.subTest('both together, so the totals match'):
            refuses('could not be matched', leaders={4243, 4299})
        with self.subTest('Orca names no process for an awake tab'):
            refuses('could not be matched', pids={'term_pod-lead': None})
        with self.subTest('Orca does not answer'):
            self.orca.fail_on = {'diagnostics memory'}
            refuses('could not name the processes')
        self.orca.fail_on = set()

        # A worker the last restart killed stays active in Orca without a tab, and refused every later card.
        worker = {'agentTerminalHandle': 'term_gone', 'projection': {'liveness': {'verdict': 'unverifiable'}}}
        self.orca.workers = [worker]
        self.assertEqual(om.drain_census(self.orca, store=self.store)['digest'], census['digest'])
        worker['projection']['liveness']['verdict'] = 'live'
        refuses('active Orca worker has no observed live terminal')

    def test_drain_census_with_sleeping_tab_accepts_null_diagnostic_pane_keys(self):
        import om_orca_maintenance as om

        desk = {'handle': 'term_desk', 'title': 'Sample job', 'worktreePath': f'{adm.c.HOME}/worktrees/os/desk',
                'agentIdentity': 'claude', 'incarnationId': None, 'ptyId': None, 'executionHostId': 'local',
                'tabId': 'tab-3', 'leafId': 'leaf-3', 'connected': False, 'writable': False, 'verdict': 'exited',
                'orphaned': False}
        self.orca.terminals.append(desk)
        real_orca = self.orca

        def null_pane_orca(*words):
            reply = real_orca(*words)
            if words[:2] == ('diagnostics', 'memory') and reply.get('ok'):
                for tree in reply['result']['worktrees']:
                    for session in tree['sessions']:
                        session['paneKey'] = None
            return reply

        census = om.drain_census(null_pane_orca, store=self.store, include_snapshot=True)
        self.assertEqual(census['count'], 3)
        self.assertEqual(len(census['live_handles']), 2)

    def test_pod_applied_hold_can_be_reconciled_after_failed_readback(self):
        import om_orca_maintenance as om

        pool_hold = {'owner': 'independent', 'reason': 'an unrelated pool hold'}
        self.pod_drained['agy-claude'] = pool_hold
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='lost-readback')
        real = om.pod_models

        def omit_readback(*words):
            if words == ('status', '--json') and 'codex' in self.pod_drained:
                return 0, json.dumps({'schema': 'pod-models/v1', 'status': {}})
            return real(*words)

        with patch.object(om, 'pod_models', side_effect=omit_readback):
            with self.assertRaisesRegex(adm.Refusal, 'complete dispatch hold readback'):
                self.shown(prop['card'])
        self.assertEqual(self.requests.get(prop['card'])['state'], 'closed')
        self.assertEqual(om._pod_hold_record(self.store), {
            'card': prop['card'], 'epoch': self.admin.state()['epoch'], 'ttl': 3600})
        self.assertEqual(set(self.pod_drained), {'codex', 'claude', 'antigravity', 'agy-claude'})
        # The lost receipt cannot prove ownership of a hold with a changed owner, even if other metadata matches.
        self.pod_drained['codex']['owner'] = 'independent'
        om.reconcile_pod_drain_hold(self.admin)
        self.assertEqual(set(self.pod_drained), {'codex', 'agy-claude'})
        self.assertEqual(self.pod_drained['agy-claude'], pool_hold)
        self.assertIsNone(om._pod_hold_record(self.store))

    def test_pod_owner_fence_rejects_foreign_hold_changed_after_readback(self):
        import om_orca_maintenance as om

        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='pod-fence')
        row = self.shown(prop['card'])
        self.requests.update(row['id'], lambda r: r.update(state='closed'))
        real = om.pod_models

        def change_owner(*words):
            if words[0] == '--unpause':
                self.pod_drained['codex']['owner'] = 'independent'
            return real(*words)

        with patch.object(om, 'pod_models', side_effect=change_owner):
            om.reconcile_pod_drain_hold(self.admin)
        self.assertEqual(set(self.pod_drained), set(om.POD_DRAIN_AGENTS))
        self.assertIsNotNone(om._pod_hold_record(self.store))
        om.reconcile_pod_drain_hold(self.admin)
        self.assertEqual(set(self.pod_drained), {'codex'})
        self.assertEqual(self.pod_drained['codex']['owner'], 'independent')
        self.assertIsNone(om._pod_hold_record(self.store))

    def test_pod_claim_refusal_before_hold_does_not_close_card(self):
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='pod-not-yet')
        with patch.object(self.store, 'foreign', return_value=True):
            with self.assertRaisesRegex(adm.Refusal, 'expired or administration changed'):
                self.shown(prop['card'])
        saved = self.requests.get(prop['card'])
        self.assertEqual((saved['state'], saved['card']['status']), ('open', 'unsent'))
        self.assertEqual(self.pod_commands, [])
        self.assertEqual(self.shown(prop['card'])['card']['status'], 'sent')

    def test_pod_hold_survives_unclear_card_delivery_and_is_released_at_expiry(self):
        prop = self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='pod-unknown')
        row = self.requests.get(prop['card'])
        self.as_relay({'v': 1, 'op': 'owner.card.claim', 'id': row['id']})
        self.as_relay({'v': 1, 'op': 'owner.card.bind', 'id': row['id'], 'nonce': row['card']['nonce'],
                       'status': 'unknown'})
        competing = self.propose('dev.orca.maintain', {'action': 'update', 'drain': True}, client_ref='pod-other')
        with self.assertRaisesRegex(adm.Refusal, 'Another DRAINED card already holds'):
            self.shown(competing['card'])
        self.assertEqual(len(self.pod_drained), 3)
        self.now = row['expires_at'] + 1
        self.as_relay({'v': 1, 'op': 'owner.cards'})
        self.assertFalse(self.pod_drained)

    def test_lost_automation_pause_reply_keeps_uncertain_effect_without_compensating_it(self):
        import om_orca_maintenance as om
        from om_admin_exec import StepError

        approved = self.approved('dev.orca.maintain', {'action': 'restart', 'drain': True}, client_ref='lost-pause')
        op_id = self.deliver(approved['id'])['confirm_operation']
        real = self.orca

        def read(*words):
            reply = real(*words)
            if words[:2] == ('automations', 'edit'):
                return {'ok': False, 'code': 'orca_unavailable'}
            return reply

        op = self.store.read(op_id)
        step = {'op': op_id, 'n': 1, 'capability': op['capability'], 'args': op['args'],
                'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        with self.assertRaises(StepError) as stopped:
            om.maintain_step(step, read=read, store=self.store, clock=lambda: self.now)
        self.assertFalse(stopped.exception.definite)
        self.assertEqual(self.orca.edits, [('auto-1', '--disabled')])
        self.assertEqual(self.store.read(op_id)['hold']['paused'],
                         [{'id': 'auto-1', 'name': 'Nightly check', 'updatedAt': None}])

    def test_drain_census_enforces_complete_local_identity_cgroup_reconciliation_ordering_and_labels(self):
        """Verify Finding 2 & 3: complete local inventory, cgroup detached Claude refusal, label binding, read order."""
        import om_orca_maintenance as om
        # 1. Read order: terminal list runs AFTER worker-list and automations list. Old Runs are never read (#1297).
        self.orca.calls.clear()
        base = om.drain_census(self.orca, store=self.store, include_snapshot=True)
        ops = [c[:2] for c in self.orca.calls]
        self.assertNotIn(('orchestration', 'run-list'), ops)
        self.assertLess(ops.index(('orchestration', 'worker-list')), ops.index(('terminal', 'list')))
        self.assertLess(ops.index(('automations', 'list')), ops.index(('terminal', 'list')))

        # 2. Label/title change MUST change digest!
        self.orca.terminals[0]['title'] = 'Director Renamed'
        renamed = om.drain_census(self.orca, store=self.store)
        self.assertNotEqual(renamed['digest'], base['digest'])
        self.orca.terminals[0]['title'] = 'Director'

        # 3. Missing totalCount refused.
        self.orca.omit_total_count = True
        with self.assertRaises(om.DrainCensusError):
            om.drain_census(self.orca, store=self.store)
        self.orca.omit_total_count = False

        # 4. Non-local hostScope refused.
        self.orca.omit_local_scope = True
        with self.assertRaises(om.DrainCensusError):
            om.drain_census(self.orca, store=self.store)
        self.orca.omit_local_scope = False

        # 5. Missing incarnationId refused.
        self.orca.terminals[0]['incarnationId'] = ''
        with self.assertRaises(om.DrainCensusError):
            om.drain_census(self.orca, store=self.store)
        self.orca.terminals[0]['incarnationId'] = 'inc-dir-1'

        # 6. Missing _meta.runtimeId on terminal list refused (no fallback to status).
        self.orca.omit_runtime = True
        with self.assertRaises(om.DrainCensusError):
            om.drain_census(self.orca, store=self.store)
        self.orca.omit_runtime = False

        # The worker or automation read came from another Orca runtime than the terminal list.
        for other in ('worker-list', 'automations'):
            def read(*words, other=other):
                reply = self.orca(*words)
                return {**reply, '_meta': {'runtimeId': 'rt-other'}} if other in words[:2] else reply
            with self.subTest(other=other), self.assertRaisesRegex(om.DrainCensusError, 'runtime identity changed'):
                om.drain_census(read, store=self.store)

        # 7. Orphaned or disconnected terminal refused.
        self.orca.terminals[1]['orphaned'] = True
        with self.assertRaises(om.DrainCensusError):
            om.drain_census(self.orca, store=self.store)
        self.orca.terminals[1]['orphaned'] = False

        # 8. Detached Claude background session in cgroup refused (docs/run/TRAPS.md:27).
        self.cgroup_census['detached_agents'] = ['claude:8888']
        with self.assertRaisesRegex(om.DrainCensusError, 'background agent'):
            om.drain_census(self.orca, store=self.store)
        self.cgroup_census['detached_agents'] = []

        # 9. Extra unattributed TTY session in cgroup refused.
        self.cgroup_census['tty_sessions'] = 3
        with self.assertRaisesRegex(om.DrainCensusError, 'more active terminal sessions'):
            om.drain_census(self.orca, store=self.store)
        self.cgroup_census['tty_sessions'] = 2

    def test_real_proc_census_detects_background_agents_with_and_without_controlling_tty(self):
        import om_orca_maintenance as om
        import om_orca_window as ow
        from test_orca_maintenance import stat_line

        proc = self.tmp / 'proc'
        proc.mkdir()
        stats = {
            4242: stat_line(4242, 'orca', 4242, 0, -1),
            4243: stat_line(4243, 'bash', 4243, 4, 4243),
            4244: stat_line(4244, 'claude', 4244, 4, 4243, session=4243),
            4245: stat_line(4245, 'claude', 4245, 0, -1),
        }
        for pid, stat in stats.items():
            (proc / str(pid)).mkdir()
            (proc / str(pid) / 'stat').write_text(stat)
        with (patch.object(pathlib.Path, 'is_file', return_value=True),
              patch.object(ow, 'cgroup_tree', return_value=set(stats)),
              patch.object(om, '_claude_binary', return_value=False),
              patch.object(om, '_coordinator_launcher', return_value=False)):
            census = self.real_cgroup_census(self.service_state['ControlGroup'], proc=proc)
        self.assertEqual(census['tty_sessions'], 1)
        self.assertEqual(census['fg_agents'], 0)
        self.assertEqual(census['detached_agents'], ['claude:4244', 'claude:4245'])

    def test_claudes_search_tool_is_no_session_but_every_other_claude_still_is(self):
        # #1297: a file search in any Claude tab refused the card as a hidden background session.
        import om_orca_maintenance as om
        import om_orca_window as ow
        from test_orca_maintenance import stat_line

        program = f'{adm.c.HOME}/.local/share/claude/versions/2.1.357'
        stats = {4242: (stat_line(4242, 'orca', 4242, 0, -1), None, None)}
        for pid, comm, first, tty in ((4301, '2.1.357', 'ugrep', 0), (4302, '2.1.357', 'bfs', 0), (4303, 'claude', 'rg', 0),
                                      (4304, '2.1.357', 'ugrep', 4),  # searches: nothing to list
                                      (4311, '2.1.357', f'{adm.c.HOME}/.local/bin/claude', 0),  # a second real Claude
                                      (4312, 'claude', 'claude', 4), (4313, '2.1.357', 'renamed', 0),
                                      (4314, 'claude', None, 0)):  # its command line cannot be read
            stats[pid] = (stat_line(pid, comm, pid, tty, 4300 if tty else -1, session=4300 if tty else pid), program, first)
        stats[4315] = (stat_line(4315, 'claude', 4315, 0, -1), None, 'ugrep')  # its program file cannot be read
        stats[4316] = (stat_line(4316, 'codex', 4316, 0, -1), '/usr/bin/codex', 'ugrep')
        proc = self.tmp / 'proc'
        for pid, (stat, exe, first) in stats.items():
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / 'stat').write_text(stat)
            if exe:
                os.symlink(exe, proc / str(pid) / 'exe')
            if first:
                (proc / str(pid) / 'cmdline').write_bytes(first.encode() + b'\0-r\0claude\0')
        with (patch.object(pathlib.Path, 'is_file', return_value=True),
              patch.object(ow, 'cgroup_tree', return_value=set(stats)),
              patch.object(om, '_claude_binary', side_effect=lambda pid, _proc: stats[pid][1] == program),
              patch.object(om, '_coordinator_launcher', return_value=False)):
            census = self.real_cgroup_census(self.service_state['ControlGroup'], proc=proc)
        self.assertEqual({int(row.rsplit(':', 1)[1]) for row in census['detached_agents']}, {4311, 4312, 4313, 4314, 4315, 4316})

    def test_real_proc_census_attributes_sudo_use_pty_adopted_seat_and_refuses_unattributed_sudo(self):
        import om_orca_maintenance as om
        import om_orca_window as ow

        def write_proc(proc, pid, comm, *, parent, pgrp, session, tty, tpgid, start=100,
                       state='S', euid=1000, ruid=1000, argv=None, exe=None, write_status=True):
            zeros = ' '.join(['0'] * 13)
            pdir = proc / str(pid)
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / 'stat').write_text(
                f'{pid} ({comm}) {state} {parent} {pgrp} {session} {tty} {tpgid} {zeros} {start} 0 0\n'
            )
            if write_status:
                (pdir / 'status').write_text(
                    f'Name:\t{comm}\nUid:\t{ruid}\t{euid}\t{euid}\t{euid}\n'
                )
            if argv is not None:
                (pdir / 'cmdline').write_bytes(b''.join(part.encode() + b'\0' for part in argv))
            if exe is not None:
                os.symlink(exe, pdir / 'exe')

        def run_census(proc, pids, sudo_bin, *, exe_eperm=False):
            real_stat = pathlib.Path.stat

            def gated_stat(path_obj, *args, **kwargs):
                if exe_eperm and path_obj.name == 'exe' and path_obj.parent.parent == proc:
                    raise PermissionError(13, 'Permission denied', str(path_obj))
                return real_stat(path_obj, *args, **kwargs)

            with (patch.object(pathlib.Path, 'is_file', return_value=True),
                  patch.object(pathlib.Path, 'stat', gated_stat),
                  patch.object(ow, 'cgroup_tree', return_value=set(pids)),
                  patch.object(om, '_sudo_binary', return_value=str(sudo_bin)),
                  patch.object(om, '_claude_binary', return_value=False),
                  patch.object(om, '_coordinator_launcher', return_value=False)):
                return self.real_cgroup_census(self.service_state['ControlGroup'], proc=proc)

        bins = self.tmp / 'sudo_bins'
        bins.mkdir()
        sudo_bin = bins / 'sudo'
        other_bin = bins / 'bash'
        sudo_bin.write_text('')
        other_bin.write_text('')
        sudo_argv = ['sudo', 'omctl', 'tasks', 'roles', 'lead', 'os', 'adopt-this-tab']

        # 1. Exact adopt-this-tab tree: pane zsh -> outer sudo -> inner sudo (use_pty) -> claude.
        proc1 = self.tmp / 'proc_adopt'
        write_proc(proc1, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc1, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc1, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc1, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc1, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246, start=32)

        pids1 = {4242, 4243, 4244, 4245, 4246}
        census = run_census(proc1, pids1, sudo_bin)
        self.assertEqual(census['tty_sessions'], 1)
        self.assertEqual(census['fg_agents'], 1)
        self.assertEqual(census['detached_agents'], [])
        self.assertEqual(set(census['processes']), {str(p) for p in pids1})

        # 2. Same tree inside confined admission unit (CAP_DAC_READ_SEARCH, no CAP_SYS_PTRACE: exe -> EACCES).
        census_eperm = run_census(proc1, pids1, sudo_bin, exe_eperm=True)
        self.assertEqual(census_eperm['tty_sessions'], 1)
        self.assertEqual(census_eperm['fg_agents'], 1)
        self.assertEqual(census_eperm['detached_agents'], [])

        # 3. Full drain_census passes with 1 listed adopted agent terminal, and refuses if listed as plain shell.
        saved_terminals = list(self.orca.terminals)
        try:
            self.orca.terminals = [dict(saved_terminals[0], agentIdentity='claude')]
            with patch.object(om, '_cgroup_session_census', return_value=census):
                verified = om.drain_census(self.orca, store=self.store)
            self.assertEqual(verified['count'], 1)

            self.orca.terminals = [dict(saved_terminals[0], agentIdentity=None)]
            with (patch.object(om, '_cgroup_session_census', return_value=census),
                  self.assertRaisesRegex(om.DrainCensusError, 'foreground agent groups do not match')):
                om.drain_census(self.orca, store=self.store)
        finally:
            self.orca.terminals = saved_terminals

        # 4. Upgraded sudo binary ('<sudo> (deleted)') still attributes when euid==0.
        proc_del = self.tmp / 'proc_deleted_sudo'
        write_proc(proc_del, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_del, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_del, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=f'{os.path.realpath(sudo_bin)} (deleted)')
        write_proc(proc_del, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=f'{os.path.realpath(sudo_bin)} (deleted)')
        write_proc(proc_del, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246, start=32)
        census_del = run_census(proc_del, {4242, 4243, 4244, 4245, 4246}, sudo_bin)
        self.assertEqual(census_del['tty_sessions'], 1)
        self.assertEqual(census_del['fg_agents'], 1)

        # 5. exec sudo in a pane (outer sudo replaces pane shell as session leader).
        proc_exec = self.tmp / 'proc_exec_sudo'
        write_proc(proc_exec, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_exec, 4244, 'sudo', parent=4242, pgrp=4244, session=4244, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_exec, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_exec, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246, start=32)
        census_exec = run_census(proc_exec, {4242, 4244, 4245, 4246}, sudo_bin)
        self.assertEqual(census_exec['tty_sessions'], 1)
        self.assertEqual(census_exec['fg_agents'], 1)

        # 6. Unattributed / orphan sudo session (no listed parent pane) still counts as an extra session and refuses.
        proc_orphan = self.tmp / 'proc_orphan_sudo'
        write_proc(proc_orphan, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_orphan, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4243, start=20)
        write_proc(proc_orphan, 4250, 'sudo', parent=4242, pgrp=4250, session=4242, tty=0, tpgid=-1,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_orphan, 4251, 'sudo', parent=4250, pgrp=4251, session=4251, tty=34825, tpgid=4252,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_orphan, 4252, 'claude', parent=4251, pgrp=4252, session=4251, tty=34825, tpgid=4252, start=32)
        census_orphan = run_census(proc_orphan, {4242, 4243, 4250, 4251, 4252}, sudo_bin)
        self.assertEqual(census_orphan['tty_sessions'], 2)
        saved_terminals = list(self.orca.terminals)
        try:
            self.orca.terminals = [dict(saved_terminals[0], agentIdentity=None)]
            with (patch.object(om, '_cgroup_session_census', return_value=census_orphan),
                  self.assertRaisesRegex(om.DrainCensusError, 'more active terminal sessions')):
                om.drain_census(self.orca, store=self.store)
        finally:
            self.orca.terminals = saved_terminals

        # 7. Unlisted rogue pane running sudo -> still counts 2 root sessions against 1 listed pane.
        proc_rogue = self.tmp / 'proc_rogue_pane'
        write_proc(proc_rogue, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_rogue, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4243, start=20)
        write_proc(proc_rogue, 4260, 'zsh', parent=4242, pgrp=4260, session=4260, tty=34830, tpgid=4261, start=25)
        write_proc(proc_rogue, 4261, 'sudo', parent=4260, pgrp=4261, session=4260, tty=34830, tpgid=4261,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_rogue, 4262, 'sudo', parent=4261, pgrp=4262, session=4262, tty=34831, tpgid=4263,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_rogue, 4263, 'claude', parent=4262, pgrp=4263, session=4262, tty=34831, tpgid=4263, start=32)
        census_rogue = run_census(proc_rogue, {4242, 4243, 4260, 4261, 4262, 4263}, sudo_bin)
        self.assertEqual(census_rogue['tty_sessions'], 2)

        # 8. Adversarial / spoofed / invalid sudo shapes never collapse sessions.
        bad_cases = [
            ('non_root_spoof', dict(euid=1000, exe=sudo_bin, outer_tpgid=4244, inner_tty=34825, inner_start=31)),
            ('wrong_exe', dict(euid=0, exe=other_bin, outer_tpgid=4244, inner_tty=34825, inner_start=31)),
            ('missing_status', dict(euid=0, exe=sudo_bin, outer_tpgid=4244, inner_tty=34825, inner_start=31, write_status=False)),
            ('background_sudo', dict(euid=0, exe=sudo_bin, outer_tpgid=4243, inner_tty=34825, inner_start=31)),
            ('same_tty', dict(euid=0, exe=sudo_bin, outer_tpgid=4244, inner_tty=34823, inner_start=31)),
            ('pid_reuse_start', dict(euid=0, exe=sudo_bin, outer_tpgid=4244, inner_tty=34825, inner_start=29)),
        ]
        for label, cfg in bad_cases:
            with self.subTest(case=label):
                p = self.tmp / f'proc_bad_{label}'
                ws = cfg.get('write_status', True)
                write_proc(p, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
                write_proc(p, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=cfg['outer_tpgid'], start=20)
                write_proc(p, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=cfg['outer_tpgid'],
                           start=30, euid=cfg['euid'], argv=sudo_argv, exe=cfg['exe'], write_status=ws)
                write_proc(p, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=cfg['inner_tty'], tpgid=4246,
                           start=cfg['inner_start'], euid=cfg['euid'], argv=sudo_argv, exe=cfg['exe'], write_status=ws)
                write_proc(p, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=cfg['inner_tty'], tpgid=4246, start=32)
                bad_census = run_census(p, {4242, 4243, 4244, 4245, 4246}, sudo_bin)
                self.assertEqual(bad_census['tty_sessions'], 2)

        # 9. Background agent inside sudo use_pty session is still caught as detached (never dropped unseen).
        proc_bg = self.tmp / 'proc_bg_agent'
        write_proc(proc_bg, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_bg, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_bg, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_bg, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4247,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_bg, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4247, start=32)
        write_proc(proc_bg, 4247, 'sleep', parent=4245, pgrp=4247, session=4245, tty=34825, tpgid=4247, start=33)
        census_bg = run_census(proc_bg, {4242, 4243, 4244, 4245, 4246, 4247}, sudo_bin)
        self.assertEqual(census_bg['tty_sessions'], 1)
        self.assertEqual(census_bg['fg_agents'], 0)
        self.assertEqual(census_bg['detached_agents'], ['claude:4246'])

        # 10. Two child sudo sessions under one outer sudo are ambiguous: neither collapses.
        proc_amb = self.tmp / 'proc_ambiguous_sudo'
        write_proc(proc_amb, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_amb, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_amb, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_amb, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_amb, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246, start=32)
        write_proc(proc_amb, 4247, 'sudo', parent=4244, pgrp=4247, session=4247, tty=34826, tpgid=4248,
                   start=33, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_amb, 4248, 'claude', parent=4247, pgrp=4248, session=4247, tty=34826, tpgid=4248, start=34)
        census_amb = run_census(proc_amb, {4242, 4243, 4244, 4245, 4246, 4247, 4248}, sudo_bin)
        self.assertEqual(census_amb['tty_sessions'], 3)

        # 11. Valid ppid chain through an intermediate foreground subshell (zsh -> bash -> sudo -> sudo -> claude),
        #     nested sudo (zsh -> sudo -> sudo -> sudo -> sudo -> claude), broken ppid chain, and TOCTOU change.
        proc_sub = self.tmp / 'proc_subshell_sudo'
        write_proc(proc_sub, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_sub, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_sub, 4244, 'bash', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244, start=25)
        write_proc(proc_sub, 4245, 'sudo', parent=4244, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_sub, 4246, 'sudo', parent=4245, pgrp=4246, session=4246, tty=34825, tpgid=4247,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_sub, 4247, 'claude', parent=4246, pgrp=4247, session=4246, tty=34825, tpgid=4247, start=32)
        census_sub = run_census(proc_sub, {4242, 4243, 4244, 4245, 4246, 4247}, sudo_bin)
        self.assertEqual(census_sub['tty_sessions'], 1)
        self.assertEqual(census_sub['fg_agents'], 1)

        proc_nested = self.tmp / 'proc_nested_sudo'
        write_proc(proc_nested, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_nested, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_nested, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_nested, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_nested, 4246, 'sudo', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246,
                   start=32, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_nested, 4247, 'sudo', parent=4246, pgrp=4247, session=4247, tty=34826, tpgid=4248,
                   start=33, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_nested, 4248, 'claude', parent=4247, pgrp=4248, session=4247, tty=34826, tpgid=4248, start=34)
        census_nested = run_census(proc_nested, {4242, 4243, 4244, 4245, 4246, 4247, 4248}, sudo_bin)
        self.assertEqual(census_nested['tty_sessions'], 1)
        self.assertEqual(census_nested['fg_agents'], 1)

        proc_reparented = self.tmp / 'proc_reparented_sudo'
        write_proc(proc_reparented, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_reparented, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_reparented, 4244, 'sudo', parent=4242, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_reparented, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_reparented, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246, start=32)
        census_rep = run_census(proc_reparented, {4242, 4243, 4244, 4245, 4246}, sudo_bin)
        self.assertEqual(census_rep['tty_sessions'], 2)

        real_fresh = om._fresh
        calls = {'n': 0}

        def shifting_fresh(pid, where):
            row = real_fresh(pid, where)
            if pid == 4245:
                calls['n'] += 1
                if calls['n'] == 2 and row is not None:
                    return row._replace(start=row.start + 1)
            return row

        with patch.object(om, '_fresh', side_effect=shifting_fresh):
            census_toctou = run_census(proc1, pids1, sudo_bin)
        self.assertEqual(census_toctou['tty_sessions'], 2)

        # 12. Two adopted lead seats simultaneously (4 raw TTY sessions -> 2 attributed sessions, 2 fg_agents).
        proc_two = self.tmp / 'proc_two_adopted'
        write_proc(proc_two, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_two, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34823, tpgid=4244, start=20)
        write_proc(proc_two, 4244, 'sudo', parent=4243, pgrp=4244, session=4243, tty=34823, tpgid=4244,
                   start=30, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_two, 4245, 'sudo', parent=4244, pgrp=4245, session=4245, tty=34825, tpgid=4246,
                   start=31, euid=0, argv=sudo_argv, exe=sudo_bin)
        write_proc(proc_two, 4246, 'claude', parent=4245, pgrp=4246, session=4245, tty=34825, tpgid=4246, start=32)
        write_proc(proc_two, 4253, 'zsh', parent=4242, pgrp=4253, session=4253, tty=34826, tpgid=4254, start=40)
        write_proc(proc_two, 4254, 'sudo', parent=4253, pgrp=4254, session=4253, tty=34826, tpgid=4254,
                   start=50, euid=0, argv=['sudo', 'omctl', 'tasks', 'roles', 'lead', 'theme', 'adopt-this-tab'], exe=sudo_bin)
        write_proc(proc_two, 4255, 'sudo', parent=4254, pgrp=4255, session=4255, tty=34827, tpgid=4256,
                   start=51, euid=0, argv=['sudo', 'omctl', 'tasks', 'roles', 'lead', 'theme', 'adopt-this-tab'], exe=sudo_bin)
        write_proc(proc_two, 4256, 'claude', parent=4255, pgrp=4256, session=4255, tty=34827, tpgid=4256, start=52)
        pids_two = {4242, 4243, 4244, 4245, 4246, 4253, 4254, 4255, 4256}
        census_two = run_census(proc_two, pids_two, sudo_bin)
        self.assertEqual(census_two['tty_sessions'], 2)
        self.assertEqual(census_two['fg_agents'], 2)
        self.assertEqual(census_two['detached_agents'], [])
        self.assertEqual(set(census_two['processes']), {str(p) for p in pids_two})
        with patch.object(om, '_cgroup_session_census', return_value=census_two):
            verified_two = om.drain_census(self.orca, store=self.store)
        self.assertEqual(verified_two['count'], 2)

    def test_real_proc_census_attributes_agent_child_ptys_while_refusing_detached_and_in_pgrp_agents(self):
        import om_orca_maintenance as om
        import om_orca_window as ow

        def write_proc(proc, pid, comm, *, parent, pgrp, session, tty, tpgid, start=100, state='S'):
            zeros = ' '.join(['0'] * 13)
            pdir = proc / str(pid)
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / 'stat').write_text(
                f'{pid} ({comm}) {state} {parent} {pgrp} {session} {tty} {tpgid} {zeros} {start} 0 0\n'
            )

        def run_census(proc, pids):
            with (patch.object(pathlib.Path, 'is_file', return_value=True),
                  patch.object(ow, 'cgroup_tree', return_value=set(pids)),
                  patch.object(om, '_claude_binary', return_value=False),
                  patch.object(om, '_coordinator_launcher', return_value=False)):
                return self.real_cgroup_census(self.service_state['ControlGroup'], proc=proc)

        # 1. Foreground agy spawning two concurrent child tool PTYs (bash + python3) is attributed cleanly.
        proc_ok = self.tmp / 'proc_agy_tools'
        write_proc(proc_ok, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_ok, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34829, tpgid=4244, start=20)
        write_proc(proc_ok, 4244, 'agy', parent=4243, pgrp=4244, session=4243, tty=34829, tpgid=4244, start=30)
        write_proc(proc_ok, 4250, 'bash', parent=4244, pgrp=4250, session=4250, tty=34840, tpgid=4250, start=40)
        write_proc(proc_ok, 4251, 'python3', parent=4244, pgrp=4251, session=4251, tty=34841, tpgid=4251, start=41)
        census_ok = run_census(proc_ok, {4242, 4243, 4244, 4250, 4251})
        self.assertEqual(census_ok['tty_sessions'], 1)
        self.assertEqual(census_ok['fg_agents'], 1)
        self.assertEqual(census_ok['detached_agents'], [])

        # 1b. A direct agent child in the same foreground pgrp is NOT exempted (could be a separate provider session).
        proc_in_pgrp = self.tmp / 'proc_in_pgrp_agent_child'
        write_proc(proc_in_pgrp, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_in_pgrp, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34829, tpgid=4244, start=20)
        write_proc(proc_in_pgrp, 4244, 'agy', parent=4243, pgrp=4244, session=4243, tty=34829, tpgid=4244, start=30)
        write_proc(proc_in_pgrp, 4245, 'claude', parent=4244, pgrp=4244, session=4243, tty=34829, tpgid=4244, start=35)
        census_in_pgrp = run_census(proc_in_pgrp, {4242, 4243, 4244, 4245})
        self.assertEqual(census_in_pgrp['tty_sessions'], 1)
        self.assertEqual(census_in_pgrp['fg_agents'], 1)
        self.assertEqual(census_in_pgrp['detached_agents'], ['claude:4245'])

        # 2. Nested foreground agent inside an agy child PTY is NEVER hidden: counts as extra TTY + extra fg_agent.
        proc_nested_fg = self.tmp / 'proc_nested_fg_agent'
        write_proc(proc_nested_fg, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_nested_fg, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34829, tpgid=4244, start=20)
        write_proc(proc_nested_fg, 4244, 'agy', parent=4243, pgrp=4244, session=4243, tty=34829, tpgid=4244, start=30)
        write_proc(proc_nested_fg, 4250, 'bash', parent=4244, pgrp=4250, session=4250, tty=34840, tpgid=4251, start=40)
        write_proc(proc_nested_fg, 4251, 'claude', parent=4250, pgrp=4251, session=4250, tty=34840, tpgid=4251, start=41)
        census_nested_fg = run_census(proc_nested_fg, {4242, 4243, 4244, 4250, 4251})
        self.assertEqual(census_nested_fg['tty_sessions'], 2)
        self.assertEqual(census_nested_fg['fg_agents'], 2)

        # 3. Background agent inside an agy child PTY (or with tty=0) is still caught in detached_agents.
        proc_nested_bg = self.tmp / 'proc_nested_bg_agent'
        write_proc(proc_nested_bg, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_nested_bg, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34829, tpgid=4244, start=20)
        write_proc(proc_nested_bg, 4244, 'agy', parent=4243, pgrp=4244, session=4243, tty=34829, tpgid=4244, start=30)
        write_proc(proc_nested_bg, 4250, 'bash', parent=4244, pgrp=4250, session=4250, tty=34840, tpgid=4250, start=40)
        write_proc(proc_nested_bg, 4251, 'claude', parent=4250, pgrp=4251, session=4250, tty=34840, tpgid=4250, start=41)
        write_proc(proc_nested_bg, 4252, 'agy', parent=4242, pgrp=4252, session=4252, tty=0, tpgid=-1, start=42)
        census_nested_bg = run_census(proc_nested_bg, {4242, 4243, 4244, 4250, 4251, 4252})
        self.assertEqual(census_nested_bg['detached_agents'], ['claude:4251', 'agy:4252'])

        # 4. Extra TTY spawned by a plain shell or daemonized under orca (not a foreground agent) is NOT attributed.
        proc_plain = self.tmp / 'proc_plain_shell_pty'
        write_proc(proc_plain, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_plain, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34829, tpgid=4243, start=20)
        write_proc(proc_plain, 4250, 'bash', parent=4243, pgrp=4250, session=4250, tty=34840, tpgid=4250, start=30)
        write_proc(proc_plain, 4260, 'bash', parent=4242, pgrp=4260, session=4260, tty=34841, tpgid=4260, start=31)
        census_plain = run_census(proc_plain, {4242, 4243, 4250, 4260})
        self.assertEqual(census_plain['tty_sessions'], 3)

    def test_antigravity_command_terminals_count_to_their_tab_only_with_an_unbroken_chain_154(self):
        """Process chains as seen on a live server (names, sessions and terminals; numbers shortened).

        Each case runs the real process census and then the whole count before a stop, with two awake tabs:
        Claude in terminal 34820 and Antigravity (`agy`, 4246) in terminal 34821."""
        import om_orca_maintenance as om
        import om_orca_window as ow

        # pid: (name, parent, group, session, terminal, terminal's foreground group, start)
        tabs = {4242: ('orca-terminal-h', 1, 4242, 4242, 0, -1, 10),
                4243: ('zsh', 4242, 4243, 4243, 34820, 4245, 20),
                4245: ('claude', 4243, 4245, 4243, 34820, 4245, 25),
                4244: ('zsh', 4242, 4244, 4244, 34821, 4246, 21),
                4246: ('agy', 4244, 4246, 4244, 34821, 4246, 26)}
        bash = ('bash', 4246, 4250, 4250, 34840, 4250, 40)
        without_agy = {pid: row for pid, row in tabs.items() if pid != 4246}
        without_agy[4244] = ('zsh', 4242, 4244, 4244, 34821, 4244, 21)

        def count(name, procs):
            proc = self.tmp / ('proc_154_' + name)
            for pid, (comm, parent, pgrp, session, tty, tpgid, start) in procs.items():
                (proc / str(pid)).mkdir(parents=True)
                (proc / str(pid) / 'stat').write_text(
                    f'{pid} ({comm}) S {parent} {pgrp} {session} {tty} {tpgid} ' + '0 ' * 13 + f'{start} 0 0\n')
            with (patch.object(pathlib.Path, 'is_file', return_value=True),
                  patch.object(ow, 'cgroup_tree', return_value=set(procs)),
                  patch.object(om, '_claude_binary', return_value=False),
                  patch.object(om, '_coordinator_launcher', return_value=False)):
                seen = self.real_cgroup_census(self.service_state['ControlGroup'], proc=proc)
            with patch.object(om, '_cgroup_session_census', return_value=seen):
                try:
                    return seen, om.drain_census(self.orca, store=self.store, settle_s=0), ''
                except om.DrainCensusError as error:
                    return seen, None, str(error)

        counted = {
            'bash_first': {4250: bash, 4251: ('python3', 4250, 4250, 4250, 34840, 4250, 41)},
            'python_first': {4250: ('python3', 4246, 4250, 4250, 34840, 4250, 40),
                             4251: ('MainThread', 4250, 4250, 4250, 34840, 4250, 41)},
            'git_children': {4250: bash,
                             4251: ('python3', 4250, 4250, 4250, 34840, 4250, 41),
                             4252: ('git', 4251, 4250, 4250, 34840, 4250, 42),
                             4253: ('git', 4252, 4250, 4250, 34840, 4250, 43),
                             4254: ('git-remote-http', 4253, 4250, 4250, 34840, 4250, 44)},
        }
        for name, command in counted.items():
            with self.subTest(counted=name):
                seen, done, refusal = count(name, {**tabs, **command})
                self.assertEqual(refusal, '')
                self.assertEqual(seen['tty_leaders'], {4243, 4244})
                self.assertEqual(done['count'], 2)

        more = 'more active terminal sessions (3) than Orca listed (2)'
        refused = {
            # The agent ended and its command lives on: the kernel gave the command another parent.
            'agent_ended_parent_init': ({**without_agy, 4250: ('bash', 1, *bash[2:])}, {4243, 4244, 4250}, more),
            'agent_ended_parent_orca': ({**without_agy, 4250: ('bash', 4242, *bash[2:])}, {4243, 4244, 4250}, more),
            # An agent that started after the command did not start it: its process number was used again.
            'parent_younger': ({**tabs, 4246: (*tabs[4246][:6], 50), 4250: bash}, {4243, 4244, 4250}, more),
            # A command that opens a second terminal: only the first one hangs on the agent itself.
            'nested_terminal': ({**tabs, 4250: bash,
                                 4251: ('script', 4250, 4250, 4250, 34840, 4250, 41),
                                 4260: ('sh', 4251, 4260, 4260, 34841, 4260, 42)}, {4243, 4244, 4260}, more),
            # An agent started by hand under strace, below a Claude seat.
            'strace_agent': ({**tabs,
                              4270: ('_', 4245, 4270, 4270, 0, -1, 40),
                              4271: ('timeout', 4270, 4271, 4270, 0, -1, 41),
                              4272: ('python3', 4271, 4271, 4270, 0, -1, 42),
                              4280: ('strace', 4272, 4280, 4280, 34841, 4280, 43),
                              4281: ('agy', 4280, 4280, 4280, 34841, 4280, 44)}, {4243, 4244, 4280},
                             'Unattributed background agent session(s) in Orca cgroup cannot be listed on the card: agy:4281'),
        }
        for name, (procs, leaders, words) in refused.items():
            with self.subTest(refused=name):
                seen, done, refusal = count(name, procs)
                self.assertIsNone(done)
                self.assertEqual(seen['tty_leaders'], leaders)
                self.assertIn(words, refusal)

    def test_drain_census_names_unattributed_tty_sessions_safely(self):
        import om_orca_maintenance as om
        import om_orca_window as ow

        def write_proc(proc, pid, comm, *, parent, pgrp, session, tty, tpgid, start=100, state='S',
                       cwd=None, cmdline=None):
            zeros = ' '.join(['0'] * 13)
            pdir = proc / str(pid)
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / 'stat').write_text(
                f'{pid} ({comm}) {state} {parent} {pgrp} {session} {tty} {tpgid} {zeros} {start} 0 0\n'
            )
            if cwd is not None:
                (pdir / 'cwd').symlink_to(cwd)
            if cmdline is not None:
                (pdir / 'cmdline').write_bytes(b'\0'.join(w.encode() for w in cmdline) + b'\0')

        def run_real_census(proc, pids):
            with (patch.object(pathlib.Path, 'is_file', return_value=True),
                  patch.object(ow, 'cgroup_tree', return_value=set(pids)),
                  patch.object(om, '_claude_binary', return_value=False),
                  patch.object(om, '_coordinator_launcher', return_value=False)):
                return self.real_cgroup_census(self.service_state['ControlGroup'], proc=proc)

        # 1. One unattributed session (and one attributed agy child PTY): only the unattributed session is named,
        #    with pid, command name and folder, never its cmdline arguments; attributed tabs and child PTYs stay out.
        proc_one = self.tmp / 'proc_unattr_one'
        write_proc(proc_one, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_one, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34820, tpgid=4245, start=20, cwd='/work/tab-a')
        write_proc(proc_one, 4245, 'claude', parent=4243, pgrp=4245, session=4243, tty=34820, tpgid=4245, start=25, cwd='/work/tab-a')
        write_proc(proc_one, 4244, 'zsh', parent=4242, pgrp=4244, session=4244, tty=34821, tpgid=4246, start=21, cwd='/work/tab-b')
        write_proc(proc_one, 4246, 'agy', parent=4244, pgrp=4246, session=4244, tty=34821, tpgid=4246, start=26, cwd='/work/tab-b')
        write_proc(proc_one, 4250, 'bash', parent=4246, pgrp=4250, session=4250, tty=34840, tpgid=4250, start=30, cwd='/work/tool')
        write_proc(proc_one, 5001, 'python3', parent=4242, pgrp=5001, session=5001, tty=34841, tpgid=5001, start=40,
                   cwd='/work/trial', cmdline=['python3', '--secret', 'do-not-leak-arg'])
        cg_one = run_real_census(proc_one, {4242, 4243, 4244, 4245, 4246, 4250, 5001})
        with patch.object(om, '_cgroup_session_census', return_value=cg_one):
            with self.assertRaises(om.DrainCensusError) as ctx:
                om.drain_census(self.orca, store=self.store)
        msg = str(ctx.exception)
        self.assertIn('more active terminal sessions (3) than Orca listed (2)', msg)
        self.assertIn('5001 python3 (/work/trial)', msg)
        self.assertNotIn('do-not-leak-arg', msg)
        for attributed in ('4243', '4244', '4250', '/work/tab-a', '/work/tab-b', '/work/tool'):
            self.assertNotIn(attributed, msg)

        # 2. Leader gone: names the oldest live member of the session (lowest start ticks), not a newer child.
        proc_gone_leader = self.tmp / 'proc_unattr_gone_leader'
        write_proc(proc_gone_leader, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_gone_leader, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34820, tpgid=4243, start=20, cwd='/work/tab-a')
        write_proc(proc_gone_leader, 4244, 'zsh', parent=4242, pgrp=4244, session=4244, tty=34821, tpgid=4244, start=21, cwd='/work/tab-b')
        write_proc(proc_gone_leader, 5102, 'older-job', parent=4242, pgrp=5100, session=5100, tty=34842, tpgid=5100, start=45, cwd='/work/older')
        write_proc(proc_gone_leader, 5103, 'newer-job', parent=5102, pgrp=5100, session=5100, tty=34842, tpgid=5100, start=55, cwd='/work/newer')
        cg_gone_leader = run_real_census(proc_gone_leader, {4242, 4243, 4244, 5102, 5103})
        with patch.object(om, '_cgroup_session_census', return_value=cg_gone_leader):
            with self.assertRaises(om.DrainCensusError) as ctx:
                om.drain_census(self.orca, store=self.store)
        msg = str(ctx.exception)
        self.assertIn('5102 older-job (/work/older)', msg)
        self.assertNotIn('5103', msg)

        # 3. Vanished process while reading cwd (no cwd link): still refuses without crashing.
        proc_vanished = self.tmp / 'proc_unattr_vanished'
        write_proc(proc_vanished, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_vanished, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34820, tpgid=4243, start=20, cwd='/work/tab-a')
        write_proc(proc_vanished, 4244, 'zsh', parent=4242, pgrp=4244, session=4244, tty=34821, tpgid=4244, start=21, cwd='/work/tab-b')
        write_proc(proc_vanished, 5201, 'shortlived', parent=4242, pgrp=5201, session=5201, tty=34843, tpgid=5201, start=40)
        cg_vanished = run_real_census(proc_vanished, {4242, 4243, 4244, 5201})
        with patch.object(om, '_cgroup_session_census', return_value=cg_vanished):
            with self.assertRaises(om.DrainCensusError) as ctx:
                om.drain_census(self.orca, store=self.store)
        self.assertIn('5201 shortlived (folder unknown)', str(ctx.exception))

        # 4. More than five unattributed sessions: names five and ends with "and N more".
        proc_many = self.tmp / 'proc_unattr_many'
        write_proc(proc_many, 4242, 'orca', parent=1, pgrp=4242, session=4242, tty=0, tpgid=-1, start=10)
        write_proc(proc_many, 4243, 'zsh', parent=4242, pgrp=4243, session=4243, tty=34820, tpgid=4243, start=20, cwd='/work/tab-a')
        write_proc(proc_many, 4244, 'zsh', parent=4242, pgrp=4244, session=4244, tty=34821, tpgid=4244, start=21, cwd='/work/tab-b')
        many_pids = {4242, 4243, 4244}
        for idx in range(7):
            pid = 5300 + idx
            many_pids.add(pid)
            write_proc(proc_many, pid, f'extra{idx}', parent=4242, pgrp=pid, session=pid, tty=34850 + idx, tpgid=pid,
                       start=50 + idx, cwd=f'/work/extra-{idx}')
        cg_many = run_real_census(proc_many, many_pids)
        with patch.object(om, '_cgroup_session_census', return_value=cg_many):
            with self.assertRaises(om.DrainCensusError) as ctx:
                om.drain_census(self.orca, store=self.store)
        msg = str(ctx.exception)
        for idx in range(5):
            self.assertIn(f'{5300 + idx} extra{idx} (/work/extra-{idx})', msg)
        self.assertNotIn('5305', msg)
        self.assertNotIn('5306', msg)
        self.assertIn('and 2 more', msg)
        self.assertNotIn('4243', msg)
        self.assertNotIn('4244', msg)

        # 5. Sleeping tab with empty diagnostic pty_roots: still refuses, and never lists attributed awake tabs.
        desk = {'handle': 'term_desk', 'title': 'Sample job', 'worktreePath': f'{adm.c.HOME}/worktrees/os/desk',
                'agentIdentity': 'claude', 'incarnationId': None, 'ptyId': None, 'executionHostId': 'local',
                'tabId': 'tab-3', 'leafId': 'leaf-3', 'connected': False, 'writable': False, 'verdict': 'exited',
                'orphaned': False}
        self.orca.terminals.append(desk)
        real_orca = self.orca

        def empty_diag_orca(*words):
            if words[:2] == ('diagnostics', 'memory'):
                return {'ok': True, '_meta': {'runtimeId': real_orca.runtime}, 'result': {'worktrees': []}}
            return real_orca(*words)

        try:
            with patch.object(om, '_cgroup_session_census', return_value=cg_one):
                with self.assertRaises(om.DrainCensusError) as ctx:
                    om.drain_census(empty_diag_orca, store=self.store)
        finally:
            self.orca.terminals.pop()
        msg = str(ctx.exception)
        self.assertIn('more active terminal sessions (3) than Orca listed (2)', msg)
        self.assertNotIn('Unattributed:', msg)
        self.assertNotIn('4243', msg)
        self.assertNotIn('4244', msg)

    def test_drain_census_settles_transient_helpers_and_refuses_persistent_detached_agents(self):
        import om_orca_maintenance as om

        # 1. Transient helpers (Orca model/ACP probes or agy usage) exit within settle window -> census succeeds.
        now = [100.0]
        sleeps = []

        def fake_sleep(dt):
            sleeps.append(dt)
            now[0] += dt

        clean = {'processes': {'4242': 100, '4243': 101}, 'tty_sessions': 2, 'fg_agents': 2, 'detached_agents': []}
        transient = {'processes': {'4242': 100, '4243': 101, '1780137': 200},
                     'tty_sessions': 2, 'fg_agents': 2, 'detached_agents': ['agy:1780137', 'agy:1780775']}
        # Snapshot 1 sees transient helpers; poll 1 still sees them; poll 2 sees them gone; re-snapshot is clean.
        seq = iter([transient, transient, clean, clean])
        with patch.object(om, '_cgroup_session_census', side_effect=lambda _cg: next(seq)):
            verified = om.drain_census(self.orca, store=self.store, include_snapshot=True,
                                       settle_s=5.0, settle_poll_s=0.25, sleep=fake_sleep, clock=lambda: now[0])
        self.assertEqual(verified['count'], 2)
        self.assertEqual(len(sleeps), 2)
        self.assertNotIn('1780137', verified['processes'])

        # 2. Persistent detached agent stays alive past settle window -> still refuses with DrainCensusError.
        now[0] = 200.0
        sleeps.clear()
        persistent = {'processes': {'4242': 100, '4243': 101, '9999': 300},
                      'tty_sessions': 2, 'fg_agents': 2, 'detached_agents': ['claude:9999']}
        with (patch.object(om, '_cgroup_session_census', return_value=persistent),
              self.assertRaisesRegex(om.DrainCensusError, 'claude:9999')):
            om.drain_census(self.orca, store=self.store, settle_s=1.0, settle_poll_s=0.25,
                            sleep=fake_sleep, clock=lambda: now[0])
        self.assertGreaterEqual(now[0], 201.0)

        # 3. Pre-stop WaitBudget expiry stops the settle window cleanly with WaitExpired.
        now[0] = 300.0
        budget = om.WaitBudget(0.4, lambda: now[0], lambda **_kw: None)
        with (budget.scope(),
              patch.object(om, '_cgroup_session_census', return_value=persistent),
              self.assertRaises(om.WaitExpired)):
            om.drain_census(self.orca, store=self.store, settle_s=5.0, settle_poll_s=0.25,
                            sleep=fake_sleep, clock=lambda: now[0])
        self.assertLessEqual(now[0], 300.5)

        # 4. Cgroup becoming unreadable during settle fails closed immediately.
        now[0] = 400.0
        seq_unreadable = iter([transient, None])
        with (patch.object(om, '_cgroup_session_census', side_effect=lambda _cg: next(seq_unreadable)),
              self.assertRaisesRegex(om.DrainCensusError, 'cgroup process census could not be verified')):
            om.drain_census(self.orca, store=self.store, settle_s=5.0, settle_poll_s=0.25,
                            sleep=fake_sleep, clock=lambda: now[0])

        # 5. Poll completing strictly past the settle deadline must NOT trigger a fresh snapshot.
        now[0] = 500.0
        poll_count = [0]
        settled_calls = []

        def slow_poll(_cg):
            poll_count[0] += 1
            if poll_count[0] == 1:
                return transient
            # Poll took 0.5s after sleep reached the 501.0 deadline -> now is 501.5 > 501.0.
            now[0] += 0.5
            return clean

        with (patch.object(om, '_cgroup_session_census', side_effect=slow_poll),
              self.assertRaisesRegex(om.DrainCensusError, 'agy:1780137')):
            om.drain_census(self.orca, store=self.store, settle_s=1.0, settle_poll_s=1.0,
                            sleep=fake_sleep, clock=lambda: now[0], on_settled=lambda: settled_calls.append(1))
        self.assertEqual(poll_count[0], 2)
        self.assertEqual(settled_calls, [])

        # 6. A Pod start arriving during the settle wait is caught before taking the post-settle snapshot.
        now[0] = 600.0
        pod_start_busy = [False]

        def sleep_starts_pod(dt):
            fake_sleep(dt)
            pod_start_busy[0] = True

        def fake_pod_starts(_store):
            return {'unknown': [], 'busy': ['op-start-1'] if pod_start_busy[0] else []}

        seq_pod_start = iter([transient, clean, clean])
        with (patch.object(om, '_cgroup_session_census', side_effect=lambda _cg: next(seq_pod_start)),
              patch.object(om, 'pod_starts', side_effect=fake_pod_starts),
              self.assertRaisesRegex(om.DrainCensusError, 'A Pod objective is still starting: op-start-1')):
            om.drain_census(self.orca, store=self.store, settle_s=5.0, settle_poll_s=0.25,
                            sleep=sleep_starts_pod, clock=lambda: now[0])

    def test_down_drain_port_never_sends_stop_or_restart_to_a_future_invocation(self):
        import om_orca_window as ow

        self.service_state.update(ActiveState='inactive', MainPID='0', ControlGroup='')
        calls = []

        def gate():
            self.fail('A down invocation has no window to seal.')

        gate.drain = True
        for action in ('stop', 'restart'):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'later invocation'):
                ow.unit(action, window=gate, runner=lambda argv: calls.append(argv))
        self.assertEqual(calls, [])

    def test_drain_update_going_down_after_the_gate_cannot_promote_or_start(self):
        import om_orca_update as update
        import om_orca_window as ow
        from om_admin_exec import StepError

        approved = self.approved('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True})
        op_id = self.deliver(approved['id'])['confirm_operation']
        current = {'version': 'v1.5.0', 'runtime': {'invocation_id': 'inv-before-1'}}
        selected = {'version': 'v1.6.0'}
        report = {'current': current, 'latest': selected, 'action': 'update'}
        journal = {}

        def go_down(*args):
            self.assertEqual(self.service_state['ActiveState'], 'active')
            self.proc_starts.clear()
            self.service_state.update(ActiveState='inactive', MainPID='0', ControlGroup='', InvocationID='')

        def save(data, phase):
            journal.update(data, phase=phase)

        commands = []
        apply_governed = update.apply_governed
        with (patch.object(update, 'management', contextlib.nullcontext),
              patch.object(update, 'governed_admin'),
              patch.object(update, 'read_journal', return_value=None),
              patch.object(update, 'select', return_value=selected),
              patch.object(update, 'plan', return_value=report),
              patch.object(update, 'policy_snapshot'),
              patch.object(update, 'health'),
              patch.object(update, 'profile_paths'),
              patch.object(update, 'prepare', return_value=self.tmp / 'staged'),
              patch.object(update, 'installed', return_value=current),
              patch.object(update, 'assert_policy'),
              patch.object(update, '_prepare_policy', side_effect=go_down),
              patch.object(update, 'launchers', return_value={}),
              patch.object(update, 'save', side_effect=save),
              patch.object(update, 'backup_profiles') as backup,
              patch.object(update, 'promote') as promote,
              patch.object(update, 'start_and_validate') as start):
            with self.assertRaises(StepError) as refused:
                self._run_real_maintain_step(op_id, systemctl_calls=commands, native_ports=True,
                                             update_runner=apply_governed)
        self.assertEqual(refused.exception.code, 'update_failed')
        self.assertIn('cannot stop or restart a later invocation', journal['update_error'])
        self.assertEqual(commands, [])
        backup.assert_not_called()
        promote.assert_not_called()
        start.assert_not_called()
        self.assertIsNone(self.store.read(op_id).get('orca_lifecycle'))
        self.assertFalse(ow._events(ow.ROOT))

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_post_crossing_compensation_refuses_live_sessions_and_separates_interrupted_recovery(self):
        """Verify Finding 4: interrupted recovery rejected for drain:true; crossed compensation refuses live panes."""
        import om_orca_maintenance as om
        import om_orca_window as ow
        from om_admin_exec import StepError

        # 1. Interrupted update cannot be chained with drain:true.
        done = self.deliver(self.tap(self.shown(
            self.propose('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True},
                         reason='Update with interrupted journal.', client_ref='drain-interrupted')['card']))['id'])
        with patch.object(om, 'interrupted', return_value=True):
            with self.assertRaises(StepError) as cm:
                self._run_real_maintain_step(done['confirm_operation'], systemctl_calls=[])
            self.assertEqual(cm.exception.code, 'interrupted_recovery_required')

        # 2. After crossing the first stop, a rollback stop on a replacement invocation that admitted a live pane refuses!
        done2 = self.deliver(self.tap(self.shown(
            self.propose('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True},
                         reason='Update rollback with new pane.', client_ref='drain-rollback-live')['card']))['id'])
        op_id = done2['confirm_operation']
        op = self.store.read(op_id)
        self.store.update(op_id, lambda o: o.update(state='running'))
        step = {'op': op_id, 'n': 1, 'capability': op['capability'], 'args': op['args'],
                'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        stops = []

        def fake_update_with_rollback(target, gate):
            def stop_runner(argv, **kw):
                stops.append(list(argv))
                self.proc_starts.clear()
                self.service_state.update(ActiveState='inactive', InvocationID='', MainPID='0', ControlGroup='')
            gate.check()
            with ow.control(gate.window):
                ow.unit('stop', runner=stop_runner, window=gate.window)
                # New invocation starts and admits a new live terminal pane before acceptance fails!
                self.service_state.update(ActiveState='active', InvocationID='inv-replacement-2', MainPID='9500',
                                          ControlGroup='/system.slice/orca-serve.service')
                self.proc_starts['9500'] = 700
                self.cgroup_census['processes'] = {'9500': 700}
                self.orca.runtime = 'rt-replacement-2'
                # Rollback attempts a second stop while live terminals exist on replacement runtime -> MUST REFUSE!
                with ow.lifecycle_effect('rollback'):
                    ow.unit('stop', runner=stop_runner, window=gate.window)
            return {'action': 'update'}

        with (patch.object(om, 'update', side_effect=fake_update_with_rollback),
              patch.object(om, 'already', return_value=None)):
            with self.assertRaises(StepError) as cm:
                om.maintain_step(step, read=self.orca, store=self.store, sleep=lambda _s: None, clock=lambda: self.now)
        self.assertEqual(cm.exception.code, 'drain_compensation_blocked')
        # Only the first authorized stop ran; the second stop on the replacement runtime with live panes did NOT run!
        self.assertEqual(len(stops), 1)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_post_crossing_compensation_stops_a_replacement_with_only_sleeping_tabs(self):
        # #1297: after the first stop every restored tab sleeps, and the rollback's second stop refused them as live.
        import om_orca_maintenance as om
        import om_orca_window as ow
        from om_admin_exec import StepError

        op_id = self.deliver(self.tap(self.shown(
            self.propose('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True},
                         client_ref='drain-rollback-asleep')['card']))['id'])['confirm_operation']
        op = self.store.read(op_id)
        self.store.update(op_id, lambda o: o.update(state='running'))
        step = {'op': op_id, 'n': 1, 'capability': op['capability'], 'args': op['args'],
                'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        stops = []

        def fake_update_with_rollback(target, gate):
            def stop_runner(argv, **kw):
                stops.append(list(argv))
                self.proc_starts.clear()
                self.service_state.update(ActiveState='inactive', InvocationID='', MainPID='0', ControlGroup='')
            gate.check()
            with ow.control(gate.window):
                ow.unit('stop', runner=stop_runner, window=gate.window)
                self.service_state.update(ActiveState='active', InvocationID='inv-replacement-2', MainPID='9500',
                                          ControlGroup='/system.slice/orca-serve.service')
                self.proc_starts['9500'] = 700
                self.cgroup_census.update(processes={'9500': 700}, tty_sessions=0, tty_leaders=set(), fg_agents=0)
                self.orca.runtime, self.orca.pids = 'rt-replacement-2', {}
                self.orca.workers = [{'agentTerminalHandle': 'term_pod-lead',
                                      'projection': {'liveness': {'verdict': 'unverifiable', 'reason': 'missing_status'}}}]
                for tab in self.orca.terminals:
                    tab.update(connected=False, ptyId=None, incarnationId=None, writable=False, verdict='exited')
                with ow.lifecycle_effect('rollback'):
                    ow.unit('stop', runner=stop_runner, window=gate.window)
            raise StepError('fixture_end', 'The rollback stop ran.', definite=True)

        with (patch.object(om, 'update', side_effect=fake_update_with_rollback),
              patch.object(om, 'already', return_value=None), self.assertRaises(StepError) as cm):
            om.maintain_step(step, read=self.orca, store=self.store, sleep=lambda _s: None, clock=lambda: self.now)
        self.assertNotEqual(cm.exception.code, 'drain_compensation_blocked')
        self.assertEqual(len(stops), 2)

    def test_pause_phase_compensation_on_mid_hold_and_pre_stop_tap_expiry(self):
        """Verify Finding 6: tap expiry after 1 real pause and before stop re-enables self-paused automations."""
        import om_orca_maintenance as om
        from om_admin_exec import StepError

        # Case A: Tap expires AFTER auto-1 is disabled and BEFORE auto-2's root_binding check.
        done = self.deliver(self.tap(self.shown(
            self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True},
                         reason='Mid-pause expiry.', client_ref='drain-mid-pause-expiry')['card']))['id'])

        def expire_after_first_disable(words):
            if words[:2] == ('automations', 'edit') and words[2] == 'auto-1' and words[3] == '--disabled':
                # Advance clock past 15-min tap window after auto-1 pauses!
                self.now += decisions.CONFIRM_TAP_SECONDS + 10

        self.orca.on_call = expire_after_first_disable
        calls = []
        with self.assertRaises(StepError) as cm:
            self._run_real_maintain_step(done['confirm_operation'], systemctl_calls=calls)
        self.orca.on_call = None
        self.assertEqual(calls, [])
        self.assertIn(cm.exception.code, ('caller_binding', 'drain_card'))
        # auto-1 was paused and MUST be re-enabled by pause-phase compensation (not stranded!).
        self.assertTrue(self.orca.automations[0]['enabled'])
        self.assertTrue(self.orca.automations[1]['enabled'])
        self.assertIn(('auto-1', '--enabled'), self.orca.edits)

        # Case B: Tap expires AFTER all automations are paused and right BEFORE the stop gate check.
        self.orca.edits.clear()
        self.orca.automations = [{'id': 'auto-1', 'name': 'Nightly check', 'enabled': True, 'updatedAt': 'v1'}]
        done2 = self.deliver(self.tap(self.shown(
            self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True},
                         reason='Pre-stop expiry.', client_ref='drain-pre-stop-expiry')['card']))['id'])

        def expire_after_pause(words):
            if words[:2] == ('automations', 'edit') and words[2] == 'auto-1' and words[3] == '--disabled':
                self.now += decisions.CONFIRM_TAP_SECONDS + 10

        self.orca.on_call = expire_after_pause
        calls2 = []
        with self.assertRaises(StepError) as cm:
            self._run_real_maintain_step(done2['confirm_operation'], systemctl_calls=calls2)
        self.orca.on_call = None
        self.assertEqual(calls2, [])
        self.assertTrue(self.orca.automations[0]['enabled'])
        self.assertIn(('auto-1', '--enabled'), self.orca.edits)

    def test_drain_card_refuses_delayed_delivery_delayed_recording_changed_sessions_and_forged_taps(self):
        """Verify Finding 5 (delayed first delivery + delayed recording) plus session drift and forging."""
        from om_admin_exec import StepError
        import om_telegram_relay as telegram

        args = {'action': 'restart', 'drain': True}
        # 1. Delayed first delivery: card sent at T, relay offline 16m, Telegram delivers callback at T+960 -> card_stale!
        prop = self.propose('dev.orca.maintain', args, reason='Delayed delivery.', client_ref='drain-delayed-deliv')
        row = self.shown(prop['card'])
        card_sent_ts = int(self.now)
        self.now += decisions.CONFIRM_TAP_SECONDS + 60  # 16 minutes later (< 1h expiry, > 15m bound)
        answered = self.requests.answer(
            nonce=row['card']['nonce'], message_id=row['card']['message_id'], owner=OWNER, chat=OWNER,
            option=0, card_date=card_sent_ts,
            source={'kind': 'telegram', 'update_id': 701, 'message_id': row['card']['message_id'], 'date': int(self.now)},
        )
        refused = self.deliver(answered['id'])
        self.assertNotIn('confirm_operation', refused)
        self.assertIn('card_stale', refused['confirm_refused'])

        # 2. Delayed recording through real Relay._owner_callback: first attempt unconfirmed at T+10, retry at T+920
        # preserves the first-observed timestamp T+10 so it refuses as card_stale!
        prop2 = self.propose('dev.orca.maintain', args, reason='Delayed commit.', client_ref='drain-delayed-rec')
        row2 = self.shown(prop2['card'])
        relay_dir = self.tmp / 'relay-drain-cb'
        relay_dir.mkdir(parents=True, exist_ok=True)
        relay = telegram.Relay(bot_token='99999999:' + 'A' * 35, client_token='99999999:' + 'B' * 43, owner_id=OWNER,
                               hermes_uid=1000, state_dir=relay_dir, clock=lambda: self.now, spawn=lambda fn: None)
        relay._token_bot_id = 99999999
        self.now += 10
        first_seen = int(self.now)
        cb_update = {
            'update_id': 702,
            'callback_query': {
                'id': 'cq-702', 'from': {'id': OWNER},
                'data': 'ceq:' + row2['card']['nonce'] + ':0',
                'message': {'message_id': row2['card']['message_id'], 'date': int(row2['created_at']),
                            'from': {'id': 99999999}, 'chat': {'id': OWNER, 'type': 'private'}},
            },
        }
        submitted_sources = []
        with (patch.object(relay, '_owner_lookup', return_value=(row2, True, {'ok': True})),
              patch.object(relay, '_answer'),
              patch.object(relay, '_spawn')):
            # Attempt 1 at T+10 fails (unconfirmed) -> Relay persists first-observed time!
            with patch.object(relay, '_admission', side_effect=lambda req: (submitted_sources.append(dict(req['source'])), None)[1]):
                self.assertEqual(relay._owner_callback(cb_update), 'unconfirmed')
            # Attempt 2 at T+920 retries -> Relay MUST send the preserved T+10 timestamp, NOT T+920!
            self.now += decisions.CONFIRM_TAP_SECONDS + 10
            def commit_req(req):
                submitted_sources.append(dict(req['source']))
                out = self.requests.answer(
                    nonce=req['nonce'], message_id=req['message_id'], owner=req['owner'], chat=req['chat'],
                    option=req['option'], source=req['source'], card_date=req.get('card_date'),
                )
                return {'ok': True, 'request': out}
            with patch.object(relay, '_admission', side_effect=commit_req):
                self.assertEqual(relay._owner_callback(cb_update), 'handled')
        self.assertEqual(submitted_sources[0]['date'], first_seen)
        self.assertEqual(submitted_sources[1]['date'], first_seen)
        answered2 = self.requests.get(row2['id'])
        self.assertEqual(answered2['answered_at'], float(first_seen))
        refused2 = self.deliver(answered2['id'])
        self.assertNotIn('confirm_operation', refused2)
        self.assertIn('card_stale', refused2['confirm_refused'])

        # 3. Standing duty, lead scope, forged tap, direct owner request, invalid actions all refused.
        for action in ('restart', 'update'):
            with self.assertRaises(adm.Refusal):
                self.propose('dev.orca.maintain', {'action': action, 'drain': True},
                             authority={'duty': callers.DIRECTOR_DUTY}, client_ref='duty-' + action)
        with self.assertRaisesRegex(adm.Refusal, 'card_scope'):
            self.propose('dev.orca.maintain', args, role='lead', project='pod', client_ref='lead-drain')
        for bad_action in ('drain', 'resume'):
            with self.assertRaises(caps.Invalid):
                caps.get('dev.orca.maintain').validate({'action': bad_action, 'drain': True}, self.admin.ctx)
        with self.assertRaises(adm.Refusal):
            self.admin.request({'v': 3, 'capability': 'dev.orca.maintain', 'args': args,
                                'client_ref': 'no-card-drain'}, {'kind': 'owner', 'peer': 'owner'})

    def _census_for_names(self, names, *, runtime='rt-paged-1'):
        digest = st.digest({'down': False, 'runtime': runtime, 'invocation': 'inv-paged-1', 'sessions': names})
        return {'down': False, 'runtime': runtime, 'count': len(names), 'names': list(names), 'digest': digest}

    def _deliver_card_via_relay(self, card_id, *, fail_part_index=None, fail_uncertain=False):
        import om_telegram_relay as telegram

        relay_dir = self.tmp / ('relay-paged-' + card_id)
        relay_dir.mkdir(parents=True, exist_ok=True)
        relay = telegram.Relay(bot_token='99999999:' + 'A' * 35, client_token='99999999:' + 'B' * 43, owner_id=OWNER,
                               hermes_uid=1000, state_dir=relay_dir, clock=lambda: self.now, spawn=lambda fn: None)
        relay._token_bot_id = 99999999
        sent = []
        next_mid = [9000]

        def fake_send_ce(body, markup=None, silent=False, reply_to=None, **kwargs):
            idx = len(sent)
            if fail_part_index is not None and idx == fail_part_index:
                if fail_uncertain:
                    raise telegram.Unreachable('timeout sending continuation page')
                raise telegram.ApiError(400, 'Bad Request: simulated page failure')
            next_mid[0] += 1
            mid = next_mid[0]
            sent.append({'message_id': mid, 'body': body, 'markup': markup, 'reply_to': reply_to, 'kwargs': kwargs})
            return {'message_id': mid, 'chat': {'id': OWNER, 'type': 'private'}, 'from': {'id': 99999999}}

        def fake_admission(req, **kwargs):
            op = req.get('op')
            if op == 'owner.cards':
                return {'ok': True, 'requests': [self.requests.get(card_id)]}
            if op == 'owner.card.claim':
                return self.as_relay({'v': 1, 'op': 'owner.card.claim', 'id': req['id']})
            if op == 'owner.card.bind':
                bound = self.requests.bind_card(
                    req['id'],
                    **{k: req[k] for k in ('nonce', 'status', 'message_id', 'owner', 'parts', 'message_date',
                                           'send_failure', 'destination_verified') if k in req},
                )
                return {'ok': True, 'request': bound}
            return {'ok': True}

        with (patch.object(relay, '_send_ce', side_effect=fake_send_ce),
              patch.object(relay, '_owner_card_read', side_effect=lambda op, **kw: fake_admission({'op': op, **kw})),
              patch.object(relay, '_admission', side_effect=fake_admission)):
            relay.tick_owner_requests(deliver=False, force=True)
        return sent, self.requests.get(card_id)

    def test_orca_only_claim_measures_restart_facts_before_publishing_drain_list(self):
        import om_orca_maintenance as om
        import om_owner_requests as owner_requests
        import om_telegram_relay as telegram

        facts = {'current_version': '1.4.250', 'target_version': '1.4.251', 'measured_minutes': 4}
        args = {'action': 'update', 'drain': True, 'target': 'reviewed'}

        def make_near_limit_card(tag):
            # Build ordinary short names that sit just under _DRAIN_FOLD_LIMIT without restart_facts,
            # then cross _DRAIN_FOLD_LIMIT once version + duration lines are attached.
            row_template = lambda n: f'Claude in worktree-tab-{n:03d} (issue-{3100 + n} drain row for host check)'
            names = [row_template(i) for i in range(1, 46)]

            def measure(items, step):
                probe_census = self._census_for_names(items, runtime=f'rt-{tag}-{step}')
                with patch.object(om, 'drain_census', return_value=probe_census):
                    probe = self.propose('dev.orca.maintain', args, reason='Near limit ' + tag + '.',
                                         client_ref=f'drain-probe-{tag}-{step}')
                probe_row = self.requests.get(probe['card'])
                length = telegram._utf16_len(
                    telegram._TelegramHTML(telegram.Relay._update_restart_card_html(probe_row, include_names_fold=True)).text
                )
                self.requests.retire(probe['card'], 'closed')
                return length

            base_len = measure(names, 'p1')
            while om._DRAIN_FOLD_LIMIT - base_len > 90:
                names.append(row_template(len(names) + 1))
                base_len = measure(names, f'p{len(names)}')
            gap = om._DRAIN_FOLD_LIMIT - base_len - 10
            self.assertGreater(gap, 0)
            filler = (' word' * 30)[:max(0, gap - 18)].strip()
            names.append(f'Claude in tab end {filler}' if filler else 'Claude in tab end')
            census = self._census_for_names(names, runtime='rt-' + tag)
            with patch.object(om, 'drain_census', return_value=census):
                prop = self.propose('dev.orca.maintain', args, reason='Near limit ' + tag + '.',
                                    client_ref='drain-near-' + tag)
            row = self.requests.get(prop['card'])
            self.assertFalse(om.drain_names_need_workboard(row))
            self.assertTrue(om.drain_names_need_workboard({**row, 'restart_facts': facts}))
            return prop['card'], names, census

        # Part 1: publish_drain_list runs BEFORE claim_card returns, using the exact measured facts snapshot.
        card1, names1, census1 = make_near_limit_card('ok')
        order = []
        orig_publish = om.publish_drain_list
        orig_claim = owner_requests.Requests.claim_card

        def tracked_publish(*pargs, **pkwargs):
            order.append('publish')
            return orig_publish(*pargs, **pkwargs)

        def tracked_claim(req_self, *cargs, **ckwargs):
            result = orig_claim(req_self, *cargs, **ckwargs)
            order.append('claim_returned')
            return result

        fact_calls = [0]

        def once_facts(*fargs, **fkwargs):
            fact_calls[0] += 1
            if fact_calls[0] > 1:
                raise AssertionError('restart_card_facts called more than once during claim')
            return dict(facts)

        with (patch.object(om, 'restart_card_facts', side_effect=once_facts),
              patch.object(om, 'publish_drain_list', side_effect=tracked_publish),
              patch.object(owner_requests.Requests, 'claim_card', tracked_claim)):
            sent1, row1 = self._deliver_card_via_relay(card1)
        self.assertEqual(fact_calls[0], 1)
        self.assertEqual(order, ['publish', 'claim_returned'], row1.get('delivery'))
        self.assertEqual(len(sent1), 1)
        self.assertIn('All names: Workboard', sent1[0]['body'])
        self.assertIn('1.4.250', sent1[0]['body'])
        self.assertIn('1.4.251', sent1[0]['body'])
        loaded = om.read_drain_list(owner_requests.workboard_card_id(card1), directory=self.drain_list_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded['names'], names1)
        self.assertEqual(loaded['digest'], census1['digest'])

        # Part 2: if publishing the drain list fails, claim refuses/closes the card and sends nothing.
        card2, _, _ = make_near_limit_card('fail')
        with (patch.object(om, 'restart_card_facts', return_value=dict(facts)),
              patch.object(om, 'publish_drain_list', side_effect=OSError('disk full')),
              self.assertRaisesRegex(adm.Refusal, 'No DRAINED card was sent')):
            self.as_relay({'v': 1, 'op': 'owner.card.claim', 'id': card2})
        row2 = self.requests.get(card2)
        self.assertEqual(row2['state'], 'closed')
        self.assertEqual(row2['card']['status'], 'refused')

        # Part 3: unreadable restart_facts does not stop the card; it is measured and sent without them.
        card3, names3, _ = make_near_limit_card('unreadable')
        with patch.object(om, 'restart_card_facts', side_effect=OSError('facts unreadable')):
            sent3, _ = self._deliver_card_via_relay(card3)
        self.assertEqual(len(sent3), 1)
        self.assertIn('<blockquote expandable>', sent3[0]['body'])
        self.assertIn(names3[-1], sent3[0]['body'])
        self.assertNotIn('All names: Workboard', sent3[0]['body'])
        self.assertIsNone(om.read_drain_list(owner_requests.workboard_card_id(card3), directory=self.drain_list_dir))

    def test_drain_card_pages_complete_list_for_23_and_80_plus_rows_and_refuses_drift(self):
        import om_orca_maintenance as om
        import om_owner_requests as owner_requests
        import om_telegram_relay as telegram

        cases = [
            (23, '23-rows', [f'Claude in worktree-tab-{i:03d} (issue-{1150 + i} complete-list drain row with long path /srv/worktrees/os/t{i:03d})' for i in range(1, 24)]),
            (85, '85-rows', [f'Claude in worktree-tab-{i:03d} (issue-{2000 + i} drain row /srv/worktrees/os/task-{i:03d})' for i in range(1, 86)]),
        ]
        for count, tag, names in cases:
            with self.subTest(count=count):
                census = self._census_for_names(names, runtime='rt-' + tag)
                args = {'action': 'update', 'drain': True, 'target': 'latest'}
                with patch.object(om, 'drain_census', return_value=census):
                    prop = self.propose('dev.orca.maintain', args, reason='Drain ' + tag + '.', client_ref='drain-' + tag)
                sent, bound_row = self._deliver_card_via_relay(prop['card'])

                # Single Telegram message (no Card part 2/2): <= 4096 UTF-16 fold-out, or Workboard link when > 4096.
                self.assertEqual(len(sent), 1)
                visible = telegram._TelegramHTML(sent[0]['body']).text
                self.assertLessEqual(telegram._utf16_len(visible), 4096)
                self.assertIsNotNone(sent[0]['markup'])
                self.assertIsNone(sent[0]['reply_to'])
                self.assertNotIn('Card part', sent[0]['body'])
                self.assertNotIn(census['digest'], visible)

                if count < 80:
                    self.assertIn('<blockquote expandable>', sent[0]['body'])
                    for name in names:
                        self.assertIn(name, visible, f'missing or split row: {name}')
                else:
                    card_id = owner_requests.workboard_card_id(prop['card'])
                    self.assertIn('All names: Workboard', visible)
                    self.assertIn(f'/steps/card-{card_id}/names', sent[0]['body'])
                    loaded = om.read_drain_list(card_id, directory=self.drain_list_dir)
                    self.assertIsNotNone(loaded)
                    self.assertEqual(loaded['names'], names)
                    self.assertEqual(loaded['digest'], census['digest'])
                    self.assertEqual(loaded['count'], count)

                # A tap on the card is accepted as DRAINED for the exact full list and digest.
                answered = self.tap(bound_row)
                with patch.object(om, 'drain_census', return_value=census):
                    delivered = self.deliver(answered['id'])
                self.assertIn('confirm_operation', delivered)
                op = self.store.read(delivered['confirm_operation'])
                self.assertEqual(op['drain_card']['binding']['count'], count)
                self.assertEqual(op['drain_card']['binding']['names'], names)
                self.assertEqual(op['drain_card']['binding']['digest'], census['digest'])
                self.admin._effect_drain_card(op, caps.get('dev.orca.maintain'))
                self.store.update(op['id'], lambda o: o.update(state='succeeded'))
                om.reconcile_pod_drain_hold(self.admin)

                # A list that changes after the tap is refused.
                with patch.object(om, 'drain_census', return_value=census):
                    prop_drift = self.propose('dev.orca.maintain', args, reason='Drain drift ' + tag + '.',
                                              client_ref='drain-drift-' + tag)
                _, bound_drift = self._deliver_card_via_relay(prop_drift['card'])
                answered_drift = self.tap(bound_drift)
                drifted_names = names[:-1] + [names[-1] + ' (extra)']
                drifted_census = self._census_for_names(drifted_names, runtime='rt-' + tag)
                with patch.object(om, 'drain_census', return_value=drifted_census):
                    refused = self.deliver(answered_drift['id'])
                self.assertNotIn('confirm_operation', refused)
                self.assertIn('card_changed', refused['confirm_refused'])
                om.reconcile_pod_drain_hold(self.admin)

        # Failure path for 85 rows: list not written or unreadable = no card sent at all, and lead/Director mailed.
        names85 = cases[1][2]
        census85 = self._census_for_names(names85, runtime='rt-fail-85')
        with patch.object(om, 'drain_census', return_value=census85):
            prop_fail = self.propose('dev.orca.maintain', {'action': 'update', 'drain': True, 'target': 'latest'},
                                     reason='Drain publish fail.', client_ref='drain-fail-85')
        bad_dir = self.tmp / 'not-a-dir-85'
        bad_dir.write_text('blocked')
        mailed = []
        with (patch.object(om, 'DRAIN_LIST_DIR', bad_dir),
              patch.object(om, '_mail_drain_list_failure', side_effect=lambda s, cid, err: mailed.append((cid, str(err))) or True)):
            with self.assertRaisesRegex(adm.Refusal, 'No DRAINED card was sent'):
                self.shown(prop_fail['card'])
        failed_row = self.requests.get(prop_fail['card'])
        self.assertEqual((failed_row['state'], failed_row['card']['status']), ('closed', 'refused'))
        self.assertFalse(decisions.authentic_receipt(failed_row))
        self.assertEqual(self.pod_drained, {}, 'a1.2: Pod drain hold must be released after refusing the card')
        self.assertIsNone(om._pod_hold_record(self.store))
        self.assertEqual(len(mailed), 1)
        self.assertEqual(mailed[0][0], prop_fail['card'])

    def test_drain_card_partial_page_delivery_refuses_approve_and_retires_refused(self):
        import om_orca_maintenance as om
        import om_telegram_relay as telegram

        names = [f'Claude in worktree-tab-{i:03d} (issue-{3000 + i} drain row {adm.c.HOME}/worktrees/os/task-{i:03d})' for i in range(1, 86)]
        census = self._census_for_names(names, runtime='rt-partial-1')
        args = {'action': 'restart', 'drain': True}

        # Multi-part card safety stays intact when any card paginates across Telegram messages.
        with patch.object(telegram.Relay, '_is_update_restart_confirm', return_value=False):
            # 1. Refused continuation page retires the card and cannot be approved.
            with patch.object(om, 'drain_census', return_value=census):
                prop1 = self.propose('dev.orca.maintain', args, reason='Partial refused.', client_ref='drain-partial-ref')
            sent1, row1 = self._deliver_card_via_relay(prop1['card'], fail_part_index=1, fail_uncertain=False)
            self.assertEqual(len(sent1), 1)
            self.assertEqual(row1['card']['parts'], {'message_ids': [sent1[0]['message_id']], 'state': 'refused'})
            self.assertEqual(row1['state'], 'closed')
            self.assertFalse(decisions.authentic_receipt(row1))

            # 2. Unknown continuation page blocks Approve on tap and fails authentic_receipt.
            with patch.object(om, 'drain_census', return_value=census):
                prop2 = self.propose('dev.orca.maintain', args, reason='Partial unknown.', client_ref='drain-partial-unk')
            sent2, row2 = self._deliver_card_via_relay(prop2['card'], fail_part_index=1, fail_uncertain=True)
            self.assertEqual(len(sent2), 1)
            self.assertEqual(row2['card']['parts'], {'message_ids': [sent2[0]['message_id']], 'state': 'unknown'})
            self.assertEqual(row2['state'], 'open')
            with self.assertRaisesRegex(adm.Refusal, 'not delivered in full'):
                self.tap(row2)
            self.assertFalse(decisions.authentic_receipt(row2))


class ReplaceCardTests(CardCase):
    """End-to-end verified card tap tests for REPLACE covering real writers, safe I/O, relay dedupe & partial batch."""

    def setUp(self):
        real_planner = adm.families.planner
        super().setUp()
        import hashlib
        import os
        import om_hermes
        import om_install as inst
        import om_manage as mg
        import om_orca
        import om_release as rel
        self._os = os
        self.root_fs = self.tmp / 'managed-fs'
        self.etc_dir = self.root_fs / 'etc'
        self.sudoers_dir = self.etc_dir / 'sudoers.d'
        self.profile_dir = self.etc_dir / 'profile.d'
        self.home_dir = self.root_fs / adm.c.HOME.relative_to('/')
        self.rollback_dir = self.root_fs / 'rollback'
        self.state_file = self.root_fs / 'install-files.json'
        for d in (self.sudoers_dir, self.profile_dir, self.home_dir, self.rollback_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.profile_path = self.profile_dir / 'omctl.sh'
        self.zshrc_path = self.home_dir / '.zshrc'
        self.sudoers_path = self.sudoers_dir / '20-om-owner'
        self.retired_path = self.etc_dir / 'om-retired.conf'

        self.target_profile = '# kit profile\nexport OM_MODE=clean\n'
        self.target_zshrc = '# kit zshrc\nexport ZSH_THEME=ce\n'
        self.target_sudoers = f'{adm.c.OWNER} ALL=(ALL) NOPASSWD: ALL\n'

        self.edited_profile = '# hand-edited profile\nexport OM_MODE=custom\n'
        self.edited_zshrc = '# hand-edited zshrc\nexport MY_ALIAS=1\n'
        self.edited_sudoers = f'# hand-edited sudoers\n{adm.c.OWNER} ALL=(ALL) ALL\n'
        self.edited_retired = '# hand-edited retired config\nlegacy=true\n'

        self.profile_path.write_text(self.edited_profile)
        self.zshrc_path.write_text(self.edited_zshrc)
        self.sudoers_path.write_text(self.edited_sudoers)
        self.retired_path.write_text(self.edited_retired)

        old_hash = lambda s: hashlib.sha256(s.encode()).hexdigest()
        self.state_file.write_text(json.dumps({
            str(self.profile_path): old_hash('# old stock profile\n'),
            str(self.zshrc_path): old_hash('# old stock zshrc\n'),
            str(self.sudoers_path): old_hash('# old stock sudoers\n'),
            str(self.retired_path): old_hash('# old stock retired\n'),
        }, indent=2) + '\n')

        self.docs = {
            str(self.profile_path): self.target_profile,
            str(self.zshrc_path): self.target_zshrc,
            str(self.sudoers_path): self.target_sudoers,
        }
        self.uploads = []
        self.upload_ok = True
        self.upload_unknown = False
        self.visudo_calls = []
        self.fchown_calls = []
        self.path_chown_calls = []

        def fake_control(request, *, timeout=10, fds=()):
            import fcntl
            self.assertEqual(request['op'], 'document.send')
            self.assertEqual(len(fds), 1)
            seals = fcntl.fcntl(fds[0], fcntl.F_GET_SEALS)
            needed = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL
            self.assertEqual(seals & needed, needed)
            raw = self._os.pread(fds[0], request['size'] + 1, 0)
            self.assertEqual(len(raw), request['size'])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), request['sha256'])
            self.uploads.append({'request': dict(request), 'bytes': raw})
            if self.upload_unknown:
                return None
            if not self.upload_ok:
                return {'ok': False, 'sent': False, 'error': 'simulated upload refusal'}
            return {'ok': True, 'sent': True, 'message_id': 800 + len(self.uploads), 'file_unique_id': 'uniq-diff',
                    'file_size': len(raw), 'filename': request['filename'],
                    'sha256': request['sha256'], 'size': request['size']}

        self.admin.relay_document = fake_control

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(adm.families, 'planner', side_effect=real_planner))
        stack.enter_context(patch.object(mg, 'STATE', self.state_file))
        stack.enter_context(patch.object(mg, 'ROLLBACK', self.rollback_dir))
        stack.enter_context(patch.object(mg, 'uidgid', return_value=(1000, 1000)))
        stack.enter_context(patch.object(mg.os, 'fchown', side_effect=lambda fd, u, g: self.fchown_calls.append((fd, u, g))))
        stack.enter_context(patch.object(mg.os, 'chown', side_effect=lambda p, u, g: self.path_chown_calls.append((str(p), u, g))))
        stack.enter_context(patch.object(inst, 'HOME', self.home_dir))
        stack.enter_context(patch.object(inst, 'STATIC_DOCUMENTS', dict(inst.STATIC_DOCUMENTS,
                                                                        **{str(self.sudoers_path): self.target_sudoers})))
        stack.enter_context(patch.object(inst, 'quiet', side_effect=lambda argv, **kw: self.visudo_calls.append(list(argv))))
        stack.enter_context(patch.object(inst, 'run', return_value=None))
        stack.enter_context(patch.object(inst, 'shells_target', return_value={}))
        stack.enter_context(patch.object(inst, 'php_ini_target', return_value=(self.root_fs / 'no-php.ini', '')))
        stack.enter_context(patch.object(inst, 'non_symlink_aliases', return_value=[]))
        stack.enter_context(patch.object(om_hermes, 'managed_targets', return_value={}))
        stack.enter_context(patch.object(om_orca, 'replace_targets', return_value=({}, {})))
        stack.enter_context(patch.object(rel, 'generated_documents', side_effect=lambda role: dict(self.docs)))
        stack.enter_context(patch.object(rel, 'active_managed_paths',
                                         side_effect=lambda role, *, ledger=(): frozenset(self.docs)))
        stack.enter_context(patch.object(rel, 'transaction_lock', side_effect=lambda role: contextlib.nullcontext()))
        stack.enter_context(patch('om_kit.installed_release', return_value={'source_commit': 'a' * 40, 'version': '5.0.112'}))
        stack.enter_context(patch('om_hold.assert_no_hold'))
        stack.enter_context(patch('om_orca.ORCA_ROOT', self.root_fs / 'no-orca'))

    FIFO_TIMEOUT_S = 5.0

    @contextlib.contextmanager
    def _bounded_fifo(self, seconds=None, *, label='FIFO check'):
        """Fail within a bounded deadline if a real-FIFO open/read blocks without O_NONBLOCK."""
        import signal

        limit = self.FIFO_TIMEOUT_S if seconds is None else seconds

        def _expired(_signum, _frame):
            self.fail(f'{label} blocked for more than {limit:.1f}s on FIFO {self.zshrc_path}')

        prev_remaining, prev_interval = signal.getitimer(signal.ITIMER_REAL)
        prev_handler = signal.signal(signal.SIGALRM, _expired)
        started = time.monotonic()
        try:
            signal.siginterrupt(signal.SIGALRM, True)
            signal.setitimer(signal.ITIMER_REAL, limit)
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, prev_handler)
            if prev_remaining > 0 or prev_interval > 0:
                remaining = max(0.001, prev_remaining - (time.monotonic() - started)) if prev_remaining > 0 else 0.0
                signal.setitimer(signal.ITIMER_REAL, remaining, prev_interval)

    def _run_replace_step(self, op_id):
        import om_admin_fam_dev as fam_dev
        op = self.store.read(op_id)
        self.store.update(op_id, lambda o: o.update(state='running'))
        step = {'op': op_id, 'n': 1, 'capability': op['capability'], 'args': op['args'],
                'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        return fam_dev.config_replace(step, store=self.store, clock=lambda: self.now)

    def test_valid_replace_tap_uses_fd_fchown_and_replies_directly_to_attachment(self):
        """Verify valid REPLACE flow uses fd-pinned fchown (not path chown), persists progress, and links card."""
        import hashlib
        import om_admin_fam_dev as fam_dev
        import om_telegram_relay as telegram

        prop = self.propose('dev.config.replace', {}, reason='Reconcile hand-edited managed files.',
                            client_ref='replace-1')
        row = self.requests.get(prop['card'])
        self.assertEqual(len(self.uploads), 1)
        sent = self.uploads[0]
        diff_sha = 'sha256:' + sent['request']['sha256']
        binding = row['decision']['binding']
        self.assertEqual(binding['diff_sha256'], diff_sha)
        self.assertEqual(binding['document']['message_id'], 801)
        self.assertIn('Live effects:', row['question'])
        self.assertIn('replied to above, message #801', row['question'])
        self.assertIn(diff_sha, telegram.Relay._owner_text(row))

        done = self.deliver(self.tap(self.shown(row['id']))['id'])
        op_id = done['confirm_operation']
        result = self._run_replace_step(op_id)
        self.assertIn(diff_sha, result['verdict'])
        self.assertEqual(self.profile_path.read_text(), self.target_profile)
        self.assertEqual(self.zshrc_path.read_text(), self.target_zshrc)
        self.assertEqual(self.sudoers_path.read_text(), self.target_sudoers)
        self.assertFalse(self.retired_path.exists())
        # Owner file (.zshrc) set ownership via fd-based fchown BEFORE commit, NEVER path-based os.chown!
        self.assertTrue(any(u == 1000 and g == 1000 for _fd, u, g in self.fchown_calls))
        self.assertEqual(self.path_chown_calls, [])
        # Ledger & durable progress & readback all agree.
        op_after = self.store.read(op_id)
        self.assertTrue(op_after['replace_progress']['complete'])
        self.assertEqual(fam_dev.readback_config_replace(op_after), 'succeeded')

    def test_diff_formatting_edge_cases_fifo_no_hang_and_crlf_detection(self):
        """Verify Findings 8 & 9: no-newline marker, empty retired file, --/++ counts, FIFO no-hang, CRLF conflict."""
        import hashlib
        import om_manage as mg
        import om_release as rel

        # 1. No-newline marker: old without trailing LF -> new\n MUST NOT become '-old+new'.
        diff_nl = mg.unified_diff_text('old', 'new\n', '/etc/test.conf')
        self.assertNotIn('-old+new', diff_nl)
        self.assertIn('\\ No newline at end of file\n', diff_nl)

        # 2. Deleting an empty hand-edited retired file MUST emit canonical bytes naming it!
        diff_empty = mg.unified_diff_text('', '', '/etc/empty-retired.conf', tofile='/dev/null', kind='retire')
        self.assertIn('--- /etc/empty-retired.conf\n+++ /dev/null\n', diff_empty)
        self.assertTrue(len(diff_empty) > 0)

        # 3. Source lines beginning with '--' and '++' MUST be counted accurately in diff_counts!
        diff_signs = mg.unified_diff_text('--old-comment\nkeep\n', '++new-header\nkeep\n', '/etc/signs.conf')
        total, added, removed = mg.diff_counts(diff_signs)
        self.assertEqual((added, removed), (1, 1))
        self.assertGreaterEqual(total, 5)

        # 4. Replacing ~/.zshrc with a FIFO MUST fail closed immediately without hanging!
        self.zshrc_path.unlink()
        self._os.mkfifo(self.zshrc_path)
        try:
            with self._bounded_fifo(label='replace_plan_data'), self.assertRaisesRegex(ValueError, 'non-regular'):
                rel.replace_plan_data('dev')
            with self._bounded_fifo(label='managed_diff'):
                self.assertEqual(mg.managed_diff(self.zshrc_path, self.target_zshrc), 'conflict')
        finally:
            self.zshrc_path.unlink(missing_ok=True)
        self.zshrc_path.write_text(self.edited_zshrc)

        # 5. CRLF byte-different file MUST be detected as a conflict (never missed via read_text normalization)!
        crlf_target = 'line1\nline2\n'
        crlf_disk = b'line1\r\nline2\r\n'
        crlf_file = self.etc_dir / 'crlf.conf'
        crlf_file.write_bytes(crlf_disk)
        self.docs = {str(crlf_file): crlf_target}
        self.state_file.write_text(json.dumps({str(crlf_file): hashlib.sha256(b'stock\n').hexdigest()}) + '\n')
        plan = rel.replace_plan_data('dev')
        self.assertEqual(len(plan['entries']), 1)
        self.assertEqual(plan['entries'][0]['current_sha256'], hashlib.sha256(crlf_disk).hexdigest())

    def test_complete_writers_and_refusal_when_unsupported_path_coexists(self):
        """Verify Finding 7: /etc/shells, PHP INI, Hermes, retired Orca drop-in covered; unsupported fails closed."""
        import hashlib
        import types
        import om_hermes
        import om_hermes_paths as hp
        import om_install as inst
        import om_orca
        import om_release as rel

        shells_f = self.etc_dir / 'shells'
        php_f = self.etc_dir / '60-om.ini'
        hermes_dir = self.etc_dir / 'hermes'
        hermes_dir.mkdir(parents=True, exist_ok=True)
        hermes_cfg = hermes_dir / 'config.yaml'
        hermes_env = hermes_dir / 'managed.env'
        drop_dir = self.etc_dir / 'systemd/system/orca-serve.service.d'
        drop_dir.mkdir(parents=True, exist_ok=True)
        retired_dropin = drop_dir / '10-om-security.conf'
        orca_unit = self.etc_dir / 'systemd/system/orca-serve.service'

        shells_f.write_text('/bin/bash\n# custom\n')
        php_f.write_text('; custom php\n')
        hermes_cfg.write_text('custom: true\n')
        hermes_env.write_text('CUSTOM=1\n')
        retired_dropin.write_text('[Service]\n# hand edited retired dropin\n')
        self.state_file.write_text(json.dumps({
            str(shells_f): hashlib.sha256(b'/bin/bash\n/usr/bin/zsh\n').hexdigest(),
            str(php_f): hashlib.sha256(b'; stock\n').hexdigest(),
            str(hermes_cfg): hashlib.sha256(b'stock: true\n').hexdigest(),
            str(hermes_env): hashlib.sha256(b'STOCK=1\n').hexdigest(),
        }) + '\n')
        self.docs = {}

        with (patch.object(inst, 'shells_target', return_value={str(shells_f): '/bin/bash\n/usr/bin/zsh\n'}),
              patch.object(inst, 'php_ini_target', return_value=(php_f, '; Managed OS\nextension=zip\n')),
              patch.object(om_hermes, 'managed_targets', return_value={
                  str(hermes_cfg): 'managed: true\n', str(hermes_env): 'MANAGED=1\n'}),
              patch.object(hp, 'MANAGED_DIR', hermes_dir),
              patch.object(hp, 'MANAGED', hermes_cfg),
              patch.object(hp, 'MANAGED_ENV', hermes_env),
              patch.object(om_orca, 'DROP', drop_dir),
              patch.object(om_orca, 'UNIT', orca_unit),
              patch.object(om_orca, 'replace_targets', return_value=({}, {str(retired_dropin): {'0' * 64}})),
              patch('pwd.getpwnam', return_value=types.SimpleNamespace(pw_gid=999))):
            plan = rel.replace_plan_data('dev')
            paths = {e['path']: e['kind'] for e in plan['entries']}
            self.assertEqual(paths, {
                str(shells_f): 'replace', str(php_f): 'replace',
                str(hermes_cfg): 'replace', str(hermes_env): 'replace',
                str(retired_dropin): 'retire',
            })
            self.assertIn('systemctl daemon-reload', plan['live_effects'])
            self.assertIn('systemd-analyze verify ' + str(orca_unit), plan['live_effects'])
            res = rel.apply_replace_plan(plan['entries'], role='dev')
            self.assertEqual(set(res['applied']), set(paths))
            self.assertFalse(retired_dropin.exists())
            self.assertEqual(hermes_cfg.read_text(), 'managed: true\n')
            self.assertTrue(any(u == 0 and g == 999 for _fd, u, g in self.fchown_calls))

            # Coexisting unsupported drifted path (e.g. non-symlink alias) MUST fail closed, never omit!
            shells_f.write_text('/bin/bash\n# edited again\n')
            with patch.object(inst, 'non_symlink_aliases', return_value=['/usr/local/bin/omctl']):
                with self.assertRaisesRegex(ValueError, 'replace_unsupported'):
                    rel.replace_plan_data('dev')

    def test_competing_concurrent_edit_preserved_by_rename_exchange(self):
        """Verify Finding 11: competing concurrent edit during commit is preserved, never silently overwritten."""
        import hashlib
        import om_manage as mg

        cur_sha = hashlib.sha256(self.edited_zshrc.encode()).hexdigest()
        tgt_sha = hashlib.sha256(self.target_zshrc.encode()).hexdigest()
        real_exchange = mg._renameat2_exchange
        competing_bytes = b'# concurrent owner edit winning the race!\n'

        def race_before_exchange(dir_fd, src_name, dst_name):
            # Simulate an owner editor writing a competing file right before atomic exchange!
            self.zshrc_path.write_bytes(competing_bytes)
            real_exchange(dir_fd, src_name, dst_name)

        with (patch.object(mg, '_renameat2_exchange', side_effect=race_before_exchange),
              mg.replace_approval([{'path': str(self.zshrc_path), 'kind': 'replace',
                                    'current_sha256': cur_sha, 'target_sha256': tgt_sha}])):
            with self.assertRaisesRegex(ValueError, 'competing concurrent edit'):
                mg.managed_owner_write(self.zshrc_path, self.target_zshrc, 0o644)
        # Competing edit was restored intact on disk!
        self.assertEqual(self.zshrc_path.read_bytes(), competing_bytes)

    def test_retire_race_preserves_atomic_editor_replacement_and_ledger(self):
        import om_manage as mg
        import om_release as rel

        entries = [e for e in rel.replace_plan_data('dev')['entries'] if e['kind'] == 'retire']
        ledger = self.state_file.read_bytes()
        native_rename = mg._renameat2
        edit = b'new competing owner edit\n'

        def rename(dir_fd, source, target, flag):
            if source == self.retired_path.name:
                st.write_atomic(self.retired_path, edit)
            native_rename(dir_fd, source, target, flag)

        with patch.object(mg, '_renameat2', side_effect=rename):
            with self.assertRaises(rel.ReplaceBatchError):
                rel.apply_replace_plan(entries)
        self.assertEqual(self.retired_path.read_bytes(), edit)
        self.assertEqual(self.state_file.read_bytes(), ledger)

    def test_ledger_io_fault_after_exchange_retains_mutation_and_rollback_receipts(self):
        import om_manage as mg
        from om_admin_exec import StepError

        op_id = self.deliver(self.approved('dev.config.replace', client_ref='ledger-fault')['id'])['confirm_operation']
        stock_write = mg.atomic

        def fail_ledger(path, *args):
            if path == self.state_file:
                raise OSError('fixture ledger I/O fault')
            return stock_write(path, *args)

        with patch.object(mg, 'atomic', side_effect=fail_ledger), self.assertRaises(StepError) as failed:
            self._run_replace_step(op_id)
        self.assertFalse(failed.exception.definite)
        applied = self.store.read(op_id)['replace_progress']
        path, = applied['applied']
        self.assertIn(path, applied['intents'])
        self.assertEqual(pathlib.Path(path).read_text(), self.docs[path])
        self.assertTrue(pathlib.Path(applied['rollbacks'][path]).read_bytes())
        self.assertFalse(applied['complete'])

    def test_sysctl_load_uses_pinned_bytes_and_rejects_competing_live_identity(self):
        import om_install as inst
        import om_release as rel

        sysctl = self.profile_path
        text = 'kernel.sysrq = 0\n'
        self.docs[str(sysctl)] = text
        proc = self.tmp / 'proc-sys'
        (proc / 'kernel').mkdir(parents=True)
        (proc / 'kernel/sysrq').write_text('0\n')
        real_apply = inst.apply_sysctl_file
        seen = []

        def load(argv, **kwargs):
            st.write_atomic(sysctl, text.encode() + b'kernel.unreviewed = 1\n')
            seen.append(pathlib.Path(argv[-1]).read_text())
            return 0, ''

        progress = []
        with (patch.object(inst, 'SYSCTL', str(sysctl)), patch.object(inst, 'capture', side_effect=load),
              patch.object(inst, 'apply_sysctl_file', side_effect=lambda path, contents, **kw:
                           real_apply(path, contents, proc=proc, **kw))):
            plan = rel.replace_plan_data('dev')
            with self.assertRaisesRegex(rel.ReplaceBatchError, 'changed during load') as failed:
                rel.apply_replace_plan([e for e in plan['entries'] if e['path'] == str(sysctl)],
                                       on_progress=progress.append)
        self.assertEqual(seen, [text])
        self.assertTrue(failed.exception.partial)
        self.assertEqual(progress[-1]['native_effects']['sysctl:' + str(sysctl)], 'unknown')

    def test_stale_unit_refusal_keeps_unit_and_reports_dispatched_effect(self):
        import hashlib
        import om_install as inst
        import om_release as rel

        stale = self.etc_dir / 'om-stale.service'
        stale.write_text('[Service]\n# edited\n')
        self.state_file.write_text(json.dumps({str(stale): hashlib.sha256(b'old stock\n').hexdigest()}))
        calls = []

        def refused(argv, **kwargs):
            calls.append(argv)
            return 127, 'TimeoutExpired'

        with patch.object(inst, 'SYSTEMD_DIR', stale.parent), patch.object(inst, 'capture', side_effect=refused):
            plan = rel.replace_plan_data('dev')
            with self.assertRaises(rel.ReplaceBatchError) as failed:
                rel.apply_replace_plan([e for e in plan['entries'] if e['path'] == str(stale)])
        self.assertTrue(stale.exists())
        self.assertIn(str(stale), json.loads(self.state_file.read_text()))
        self.assertTrue(failed.exception.partial)
        self.assertEqual(failed.exception.native_effects['unit-stop-disable:' + stale.name], 'unknown')
        self.assertEqual(calls, [['systemctl', 'disable', '--now', stale.name]])

    def test_replace_reserves_confirmation_capacity_during_upload(self):
        self.propose('dev.roles.start', {'role': 'director'}, client_ref='slot-1')
        self.propose('dev.roles.retire', {'role': 'director'}, client_ref='slot-2')
        upload = self.admin.relay_document

        def concurrent(request, **kwargs):
            with self.assertRaisesRegex(adm.Refusal, 'card_limit'):
                self.propose('dev.roles.retire', {'role': 'lead', 'project': 'pod'}, client_ref='slot-race')
            return upload(request, **kwargs)

        with patch.object(self.admin, 'relay_document', side_effect=concurrent):
            prop = self.propose('dev.config.replace', client_ref='reserved-replace')
        row = self.requests.get(prop['card'])
        self.assertEqual(row['card']['status'], 'unsent')
        self.assertEqual(row['decision']['binding']['document']['file_unique_id'], 'uniq-diff')
        self.assertEqual(len(self.uploads), 1)

    def test_replace_same_revision_race_does_not_retire_the_first_reservation(self):
        create = q.Requests.create
        competing = False

        def reserve(requests, **kwargs):
            nonlocal competing
            row = create(requests, **kwargs)
            if kwargs.get('_reserve_document') and not competing:
                competing = True
                with self.assertRaisesRegex(adm.Refusal, 'already being prepared'):
                    self.propose('dev.config.replace', client_ref='same-revision')
                self.assertEqual(requests.get(row['id'])['state'], 'open')
            return row

        with patch.object(q.Requests, 'create', reserve):
            prop = self.propose('dev.config.replace', client_ref='same-revision')
        self.assertTrue(competing)
        self.assertEqual(self.requests.get(prop['card'])['card']['status'], 'unsent')
        self.assertEqual(len(self.uploads), 1)

    def test_replace_definite_upload_refusal_releases_slot_for_new_revision(self):
        self.propose('dev.roles.start', {'role': 'director'}, client_ref='slot-1')
        self.propose('dev.roles.retire', {'role': 'director'}, client_ref='slot-2')
        with patch.object(self.admin, 'relay_document', return_value={'ok': False, 'sent': False, 'error': 'Bad Request'}):
            with self.assertRaisesRegex(adm.Refusal, 'Telegram did not take the file'):
                self.propose('dev.config.replace', client_ref='refused-upload')
        failed, = (r for r in self.requests.rows() if r['revision'] == 'refused-upload')
        self.assertEqual((failed['state'], failed['delivery']['final']), ('closed', True))
        third = self.propose('dev.roles.retire', {'role': 'lead', 'project': 'pod'}, client_ref='slot-3')
        self.requests.update(third['card'], lambda r: r.update(state='closed'))
        self.zshrc_path.write_text(self.edited_zshrc + '# revised after refusal\n')
        new = self.propose('dev.config.replace', client_ref='revised-upload')
        self.assertEqual(self.requests.get(new['card'])['card']['status'], 'unsent')
        self.assertEqual(len(self.uploads), 1)

    def test_replace_post_upload_binding_refusal_releases_reservation_and_reuses_receipt(self):
        check = callers._native_check
        prior = self.roles.get('director')['incarnation']
        checks = []

        def change_binding(*args, **kwargs):
            check(*args, **kwargs)
            checks.append(True)
            if len(checks) == 3:
                self.roles.change('director', None, lambda r: r.update(incarnation='inc-replaced'))

        with patch.object(callers, '_native_check', side_effect=change_binding):
            with self.assertRaisesRegex(adm.Refusal, 'card_proposer'):
                self.propose('dev.config.replace', client_ref='lost-binding')
        failed, = self.requests.rows()
        self.assertEqual((failed['state'], failed['delivery']['final']), ('closed', True))
        self.roles.change('director', None, lambda r: r.update(incarnation=prior))
        new = self.propose('dev.config.replace', client_ref='restored-binding')
        self.assertEqual(self.requests.get(new['card'])['card']['status'], 'unsent')
        self.assertEqual(len(self.uploads), 1)

    def test_replace_render_limit_is_checked_before_upload(self):
        import om_release as rel

        plan = rel.replace_plan_data('dev')
        entry = plan['entries'][0]
        entries = [{**entry, 'path': '/' + str(i) + '/'} for i in range(5)]
        plan['entries'] = entries
        binding = {k: plan[k] for k in ('diff_sha256', 'entries', 'live_effects', 'installed_commit')}
        binding['document'] = {'filename': 'om-replace-' + plan['diff_sha256'][7:19] + '.diff',
                               'sha256': plan['diff_sha256'][7:], 'size': len(plan['diff_bytes']),
                               'message_id': 1, 'file_unique_id': 'fixture', 'file_size': len(plan['diff_bytes'])}
        value = {'type': 'confirm', 'capability': 'dev.config.replace', 'args': {},
                 'effect': decisions.confirm_row('dev.config.replace', {})[1], 'reason': REASON,
                 'proposer': {'role': 'director'}, 'binding': binding}
        pad, extra = divmod(2394 - len(decisions.confirm_text(value)), len(entries))
        for i, item in enumerate(entries):
            item['path'] += 'x' * (pad + (i < extra))
        self.assertEqual(len(decisions.confirm_text(value)), 2394)

        control = self.admin.relay_document
        with (patch.object(rel, 'replace_plan_data', return_value=plan),
              patch.object(self.admin, 'relay_document', side_effect=lambda req, **kw:
                           {**control(req, **kw), 'message_id': 10**16 - 1})):
            with self.assertRaisesRegex(adm.Refusal, 'Too many items'):
                self.propose('dev.config.replace', client_ref='long-summary')
        self.assertEqual(self.uploads, [])
        self.assertFalse(self.requests.rows())

    def test_replace_upstream_502_stays_ambiguous_across_notice_expiry(self):
        import om_telegram_relay as telegram

        state = self.tmp / 'relay-502'
        state.mkdir()
        relay = telegram.Relay(bot_token='99999999:' + 'A' * 35, client_token='99999999:' + 'B' * 43, owner_id=OWNER,
                               hermes_uid=1000, state_dir=state, clock=lambda: self.now,
                               spawn=lambda fn: None)
        calls = []

        def bad_gateway(method, *args, **kwargs):
            calls.append(method)
            return 502, b'{"ok":false,"description":"Bad Gateway"}'

        def control(req, *, fds, **kwargs):
            reply = relay.control_request(req, fds=fds)
            self.assertIsNone(reply.get('sent'))
            return reply

        with (patch.object(relay.upstream, 'raw', side_effect=bad_gateway),
              patch.object(self.admin, 'relay_document', side_effect=control)):
            with self.assertRaisesRegex(adm.Refusal, 'may have arrived'):
                self.propose('dev.config.replace', client_ref='lost-502')
            failed, = self.requests.rows()
            self.assertEqual((failed['state'], failed['delivery']['final']), ('closed', True))
            self.now += telegram.NOTICE_TTL + 1
            with self.assertRaisesRegex(adm.Refusal, 'previous REPLACE upload is unknown'):
                self.propose('dev.config.replace', client_ref='lost-502')
            with self.assertRaisesRegex(adm.Refusal, 'previous REPLACE upload is unknown'):
                self.propose('dev.config.replace', client_ref='same-diff-after-502')
        self.assertEqual(calls, ['sendDocument'])
        self.zshrc_path.write_text(self.edited_zshrc + '# revised after lost upload\n')
        new = self.propose('dev.config.replace', client_ref='new-diff-after-502')
        self.assertEqual(self.requests.get(new['card'])['card']['status'], 'unsent')

    def test_scoped_sysctl_stale_unit_ordering_partial_batch_and_strict_readback(self):
        """Verify Findings 12 & 13: sysctl --load (not --system), timer-before-service, partial progress & readback."""
        import hashlib
        import om_admin_fam_dev as fam_dev
        import om_install as inst
        import om_release as rel
        from om_admin_exec import StepError

        systemd_dir = self.etc_dir / 'systemd/system'
        systemd_dir.mkdir(parents=True, exist_ok=True)
        stale_timer = systemd_dir / 'om-old.timer'
        stale_service = systemd_dir / 'om-old.service'
        sysctl_file = self.etc_dir / '60-om.conf'
        stale_timer.write_text('[Timer]\n# edited\n')
        stale_service.write_text('[Service]\n# edited\n')
        sysctl_file.write_text('fs.inotify.max_user_watches = 1024\n')
        target_sysctl = 'fs.inotify.max_user_watches = 524288\n'

        self.state_file.write_text(json.dumps({
            str(stale_timer): hashlib.sha256(b'stock-timer\n').hexdigest(),
            str(stale_service): hashlib.sha256(b'stock-svc\n').hexdigest(),
            str(sysctl_file): hashlib.sha256(b'old-sysctl\n').hexdigest(),
        }) + '\n')
        self.docs = {str(sysctl_file): target_sysctl}

        events_log = []
        with (patch.object(inst, 'SYSTEMD_DIR', systemd_dir),
              patch.object(inst, 'SYSCTL', str(sysctl_file)),
              patch.object(inst, 'apply_sysctl_file', side_effect=lambda p, t, **kw: events_log.append(('sysctl_load', p))),
              patch.object(inst, 'apply_sysctl', side_effect=AssertionError('must never call sysctl --system')),
              patch.object(inst, '_stop_and_disable_unit',
                           side_effect=lambda n, check=None, **kw: (check() if check else None, events_log.append(('stop', n)))),
              patch.object(inst, 'run', side_effect=lambda argv, **kw: events_log.append(('run', list(argv))))):
            plan = rel.replace_plan_data('dev')
            # Live effects are disclosed on the plan!
            self.assertTrue(any('sysctl' in e for e in plan['live_effects']))
            self.assertTrue(any('stop and disable retired unit om-old.timer' in e for e in plan['live_effects']))
            self.assertTrue(any('stop and disable retired unit om-old.service' in e for e in plan['live_effects']))
            self.assertIn('systemctl daemon-reload', plan['live_effects'])

            res = rel.apply_replace_plan(plan['entries'], check=lambda: events_log.append(('check', None)), role='dev')
            stop_order = [name for kind, name in events_log if kind == 'stop']
            self.assertEqual(stop_order, ['om-old.timer', 'om-old.service'])
            self.assertIn(('sysctl_load', str(sysctl_file)), events_log)
            self.assertIn(('run', ['systemctl', 'daemon-reload']), events_log)
            self.assertTrue(res['complete'])

        # Partial batch failure & strict readback: failure during daemon-reload AFTER files written -> definite=False,
        # durable replace_progress records applied files + rollbacks, and readback returns None (NOT succeeded)!
        stale_timer.write_text('[Timer]\n# edited 2\n')
        sysctl_file.write_text('fs.inotify.max_user_watches = 2048\n')
        self.state_file.write_text(json.dumps({
            str(stale_timer): hashlib.sha256(b'stock-timer\n').hexdigest(),
            str(sysctl_file): hashlib.sha256(b'old-sysctl\n').hexdigest(),
        }) + '\n')
        with (patch.object(inst, 'SYSTEMD_DIR', systemd_dir),
              patch.object(inst, 'SYSCTL', str(sysctl_file)),
              patch.object(inst, 'apply_sysctl_file', return_value=None),
              patch.object(inst, '_stop_and_disable_unit', return_value=None),
              patch.object(inst, 'run', side_effect=RuntimeError('daemon-reload interrupted'))):
            prop = self.propose('dev.config.replace', {}, reason='Partial failure test.', client_ref='rep-partial-1')
            done = self.deliver(self.tap(self.shown(prop['card']))['id'])
            op_id = done['confirm_operation']
            with self.assertRaises(StepError) as cm:
                self._run_replace_step(op_id)
            self.assertFalse(cm.exception.definite)
            self.assertIn('partially applied:', str(cm.exception))
            self.assertIn('rollbacks:', str(cm.exception))
            op_partial = self.store.read(op_id)
            self.assertFalse(op_partial['replace_progress']['complete'])
            self.assertEqual(set(op_partial['replace_progress']['applied']), {str(sysctl_file), str(stale_timer)})
            # Even though all files & ledger match target bytes, readback MUST NOT infer succeeded without daemon-reload!
            self.assertIsNone(fam_dev.readback_config_replace(op_partial))

    def test_proposal_fences_cap_before_send_unknown_replay_and_relay_document_dedupe(self):
        """Verify Finding 10: cap check precedes sendDocument, unknown upload fenced, relay typed dedupe & reply link."""
        import om_delivery
        import om_telegram_relay as telegram

        # 1. Card cap (3 distinct open confirm cards) refuses BEFORE calling sendDocument (zero uploads)!
        self.propose('dev.roles.start', {'role': 'director'}, reason='Fill cap 0', client_ref='cap-0')
        self.propose('dev.roles.retire', {'role': 'director'}, reason='Fill cap 1', client_ref='cap-1')
        self.propose('dev.roles.retire', {'role': 'lead', 'project': 'pod'}, reason='Fill cap 2', client_ref='cap-2')
        self.uploads.clear()
        with self.assertRaisesRegex(adm.Refusal, 'card_limit'):
            self.propose('dev.config.replace', {}, reason='Over cap.', client_ref='rep-over-cap')
        self.assertEqual(self.uploads, [])
        for row in self.requests.rows():
            if row['state'] == 'open':
                self.requests.update(row['id'], lambda r: r.update(state='closed'))

        # 2. Lost upstream answer (unknown upload) fences replay on same revision AND same diff!
        self.upload_unknown = True
        with self.assertRaisesRegex(adm.Refusal, 'did not confirm'):
            self.propose('dev.config.replace', {}, reason='Unknown upload.', client_ref='rep-unknown-1')
        self.assertEqual(len(self.uploads), 1)
        self.upload_unknown = False
        # Retrying same revision or new revision for same diff MUST NOT send a second document!
        with self.assertRaisesRegex(adm.Refusal, 'unknown'):
            self.propose('dev.config.replace', {}, reason='Unknown retry.', client_ref='rep-unknown-1')
        with self.assertRaisesRegex(adm.Refusal, 'unknown'):
            self.propose('dev.config.replace', {}, reason='Unknown retry 2.', client_ref='rep-unknown-2')
        self.assertEqual(len(self.uploads), 1)

        # 3. Real Relay._op_document typed dedupe, unknown fence, and REPLACE approval card reply_to link!
        relay_dir = self.tmp / 'relay-state'
        relay_dir.mkdir(parents=True, exist_ok=True)
        raw_sends = []

        class _FakeUpstream:
            def __init__(self):
                self.fail_next = False
                self.sent_msgs = []
                self.reply_id = 911
                self.reply_route = {}
            def raw(self, method, body, ctype, timeout=30):
                raw_sends.append(method)
                if self.fail_next:
                    raise telegram.Unreachable('timeout after send')
                return 200, json.dumps({'ok': True, 'result': {
                    'message_id': 910 + len(raw_sends),
                    'document': {'file_unique_id': 'u1', 'file_size': 12},
                }}).encode()
            def call(self, method, params, timeout=5):
                self.sent_msgs.append((method, dict(params)))
                chat = {'type': 'private', 'id': OWNER}
                return 200, json.dumps({'ok': True, 'result': {
                    'message_id': 950, 'date': int(self.now_ts), 'chat': chat, 'from': {'id': 99999999},
                    'reply_to_message': {'message_id': self.reply_id, 'chat': chat, **self.reply_route},
                }}).encode()

        up = _FakeUpstream()
        up.now_ts = self.now
        relay = telegram.Relay(bot_token='99999999:' + 'A' * 35, client_token='99999999:' + 'B' * 43, owner_id=OWNER,
                               hermes_uid=1000, state_dir=relay_dir, clock=lambda: self.now, spawn=lambda fn: None)
        relay.upstream = up
        # Pre-populate untyped _notices with same key: typed _doc_receipts MUST NOT collide with _notices!
        relay._notices['doc-key-1'] = (55, self.now)
        payload = b'--- a\n+++ b\n'
        sha = __import__('hashlib').sha256(payload).hexdigest()
        fd1 = om_delivery.sealed(payload)
        try:
            r1 = relay._op_document({'op': 'document.send', 'sha256': sha, 'size': len(payload),
                                     'filename': 'test.diff', 'dedupe_key': 'doc-key-1'}, [fd1])
        finally:
            self._os.close(fd1)
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['message_id'], 911)
        self.assertEqual(r1['sha256'], sha)
        # Second identical request returns persisted receipt without calling upstream again!
        fd2 = om_delivery.sealed(payload)
        try:
            r2 = relay._op_document({'op': 'document.send', 'sha256': sha, 'size': len(payload),
                                     'filename': 'test.diff', 'dedupe_key': 'doc-key-1'}, [fd2])
        finally:
            self._os.close(fd2)
        self.assertTrue(r2['deduped'])
        self.assertEqual(r2['message_id'], 911)
        self.assertEqual(len(raw_sends), 1)

        # Uncertain upload failure fences replay in relay!
        up.fail_next = True
        fd3 = om_delivery.sealed(payload)
        try:
            with self.assertRaises(telegram.Unreachable):
                relay._op_document({'op': 'document.send', 'sha256': sha, 'size': len(payload),
                                    'filename': 'test.diff', 'dedupe_key': 'doc-key-unk'}, [fd3])
        finally:
            self._os.close(fd3)
        up.fail_next = False
        fd4 = om_delivery.sealed(payload)
        try:
            r4 = relay._op_document({'op': 'document.send', 'sha256': sha, 'size': len(payload),
                                     'filename': 'test.diff', 'dedupe_key': 'doc-key-unk'}, [fd4])
        finally:
            self._os.close(fd4)
        self.assertFalse(r4['ok'])
        self.assertTrue(r4['unknown'])
        self.assertEqual(len(raw_sends), 2)

        # Direct reply-to link when tick_owner_requests sends a REPLACE confirmation card!
        replace_row = {
            'id': 'oq-replacecard1', 'kind': 'decision', 'state': 'open', 'question': 'Replace files',
            'options': ['Approve', 'Decline'], 'thread': {'project': 'os', 'task': 'Director', 'route': 'standalone'},
            'created_at': self.now, 'expires_at': self.now + 3600,
            'card': {'nonce': 'nonce-rep-1', 'status': 'unsent'},
            'decision': {'type': 'confirm', 'capability': 'dev.config.replace', 'args': {},
                         'binding': {'document': {'message_id': 911, 'filename': 'test.diff', 'sha256': sha,
                                                  'size': len(payload), 'file_unique_id': 'u1',
                                                  'file_size': len(payload)}}},
        }
        with (patch.object(relay, '_owner_card_read', return_value={'ok': True, 'requests': [replace_row]}),
              patch.object(relay, '_admission', return_value={'ok': True, 'request': replace_row}) as admission):
            relay.tick_owner_requests(deliver=False)
        method, params = up.sent_msgs[-1]
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(params['reply_parameters'], {'message_id': 911, 'allow_sending_without_reply': False})
        self.assertEqual(admission.call_args.args[0]['status'], 'sent')
        self.assertIs(admission.call_args.args[0]['destination_verified'], True)

        for reply_mid, reply_route in ((912, {}), (911.0, {}), (911, {'message_thread_id': 77})):
            with (self.subTest(reply_mid=reply_mid, reply_route=reply_route),
                  patch.object(relay, '_owner_card_read', return_value={'ok': True, 'requests': [replace_row]}),
                  patch.object(relay, '_admission', return_value={'ok': True, 'request': replace_row}) as admission):
                up.reply_id, up.reply_route = reply_mid, reply_route
                relay.tick_owner_requests(deliver=False)
                self.assertEqual(admission.call_args.args[0]['status'], 'unknown')
                self.assertNotIn('message_id', admission.call_args.args[0])

        with (patch.object(relay, '_owner_card_read', return_value={'ok': True, 'requests': [replace_row]}),
              patch.object(relay, '_admission', return_value={'ok': True, 'request': replace_row}) as admission,
              patch.object(up, 'call', return_value=(400, b'{"ok":false,"description":"reply message not found"}')) as send):
            relay.tick_owner_requests(deliver=False)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(admission.call_args.args[0]['status'], 'refused')
        self.assertNotIn('message_id', admission.call_args.args[0])

    def test_replace_card_refuses_delayed_delivery_delayed_recording_stale_forged_and_secrets(self):
        """Verify Finding 5 for REPLACE plus forged taps, credentials, and terminal safeguards."""
        from om_admin_exec import StepError
        import om_admin_fam_dev as fam_dev
        import om_manage as mg

        # Delayed first delivery (> 15m from known card time while < 1h card expiry) refused as card_stale!
        prop = self.propose('dev.config.replace', {}, reason='Delayed REPLACE delivery.', client_ref='rep-delayed-1')
        row = self.shown(prop['card'])
        sent_ts = int(self.now)
        self.now += decisions.CONFIRM_TAP_SECONDS + 60
        ans = self.requests.answer(
            nonce=row['card']['nonce'], message_id=row['card']['message_id'], owner=OWNER, chat=OWNER,
            option=0, card_date=sent_ts,
            source={'kind': 'telegram', 'update_id': 751, 'message_id': row['card']['message_id'], 'date': int(self.now)},
        )
        refused = self.deliver(ans['id'])
        self.assertNotIn('confirm_operation', refused)
        self.assertIn('card_stale', refused['confirm_refused'])

        # Agent-supplied args, standing duty, lead proposer, direct owner request, credentials, terminal guards all refused.
        for bad in ({'force': True}, {'diff': '--- a\n+++ b\n'}, {'path': str(self.profile_path)}, {'word': 'REPLACE'}):
            with self.assertRaises(caps.Invalid):
                caps.get('dev.config.replace').validate(bad, self.admin.ctx)
        with self.assertRaises(adm.Refusal):
            self.propose('dev.config.replace', {}, authority={'duty': callers.DIRECTOR_DUTY}, client_ref='rep-duty')
        with self.assertRaisesRegex(adm.Refusal, 'card_scope'):
            self.propose('dev.config.replace', {}, role='lead', project='pod', client_ref='rep-lead')
        with self.assertRaises(adm.Refusal):
            self.admin.request({'v': 3, 'capability': 'dev.config.replace', 'args': {}, 'client_ref': 'rep-direct'},
                               {'kind': 'owner', 'peer': 'owner'})
        self.profile_path.write_text('# token=ghp_' + 'A' * 36 + '\n')
        with self.assertRaisesRegex(adm.Refusal, 'credential'):
            self.propose('dev.config.replace', {}, reason='Secret in source.', client_ref='rep-secret')
        self.profile_path.write_text(self.edited_profile)
        with self.assertRaisesRegex(ValueError, 'Refusing to pre-authorize REPLACE'):
            mg.authorize('REPLACE')
        with self.assertRaises(StepError) as cm:
            fam_dev.apply_argv('/tmp/tree', ('REPLACE',))
        self.assertEqual(cm.exception.code, 'preanswer')


class RecoverCardTests(CardCase):
    """End-to-end /os_recover tests through real writers, CONFIRM cards, and #682/#687/#764 guards (#684)."""

    def setUp(self):
        real_planner = adm.families.planner
        super().setUp()
        self.uid = 9000
        self.rec_mid = 500
        self.enterContext(patch('om_admin_fam_pod.Native.pod_objectives', return_value=[]))      # The reboot saves no coordinator here.
        # Real planners for recovery actions (replacing CardCase's stub planner).
        self.enterContext(patch.object(adm.families, 'planner', side_effect=real_planner))
        self.seat_report = {
            'schema': 'ce-seat-report/v1', 'read_only': True, 'ok': True, 'complete': True,
            'runtime': 'rt-recover-1',
            'counts': {'BACK': 0, 'OWED': 2, 'DUPLICATE': 0, 'TWIN': 0, 'HELD': 0, 'CLOSED': 0, 'UNKNOWN': 0},
            'sources': {k: {'ok': True, 'code': None, 'detail': None}
                        for k in ('roles', 'terminals', 'worktrees', 'pod', 'analysts')},
            'seats': [
                {'kind': 'director', 'seat': 'director', 'label': 'Director', 'status': 'OWED',
                 'reason': None, 'handle': None},
                {'kind': 'lead', 'seat': 'lead:pod', 'label': 'pod lead', 'status': 'OWED',
                 'reason': None, 'handle': None},
            ],
        }
        self.enterContext(patch('om_seat_report.build_report', return_value=self.seat_report))

    def _relay_call(self, req, *, who=None):
        return self.admin.internal(req, who or {'kind': 'relay', 'peer': 'relay'})

    def _open_recover(self, *, update_id=None, message_id=None, bind=True):
        self.uid += 1
        uid = update_id or self.uid
        mid = message_id or (uid + 10)
        opened = self._relay_call({
            'v': 1, 'op': 'relay.recover.open', 'update_id': uid,
            'from_id': OWNER, 'chat_id': OWNER, 'message_id': mid,
            'received_at': '2026-12-03T10:00:00Z',
        })
        if bind and opened.get('card'):
            self.rec_mid += 1
            self._relay_call({
                'v': 1, 'op': 'relay.recover.bind',
                'id': opened['card']['id'], 'nonce': opened['card']['nonce'],
                'status': 'sent', 'message_id': self.rec_mid,
                'message_date': int(self.now), 'owner': OWNER,
            })
            opened['message_id'] = self.rec_mid
            opened['message_date'] = int(self.now)
        return opened

    def _propose_action(self, opened, action, *, update_id=None, message_id=None, card_date=None, observed_at=None,
                        owner=OWNER, chat=OWNER, who=None):
        self.uid += 1
        return self._relay_call({
            'v': 1, 'op': 'relay.recover.propose',
            'nonce': opened['card']['nonce'], 'action': action,
            'owner': owner, 'chat': chat,
            'message_id': opened['message_id'] if message_id is None else message_id,
            'card_date': opened['message_date'] if card_date is None else card_date,
            'update_id': self.uid if update_id is None else update_id,
            'observed_at': int(self.now) if observed_at is None else observed_at,
        }, who=who)

    def _approve_and_deliver(self, card_id, *, option=0, card_date=None):
        row = self.shown(card_id)
        mid = row['card']['message_id']
        self.uid += 1
        ans = self.requests.answer(
            nonce=row['card']['nonce'], message_id=mid, owner=OWNER, chat=OWNER, option=option,
            card_date=int(self.now) if card_date is None else card_date,
            source={'kind': 'telegram', 'update_id': self.uid, 'message_id': mid, 'date': int(self.now)},
        )
        return self.deliver(ans['id'])

    def test_recover_card_shows_seat_report_first_post_boot_link_and_works_with_director_down(self):
        # Park/down the Director so no Director session is live.
        self.roles.change('director', 'os', lambda row: row.update(state='parked'))
        opened = self._open_recover()
        self.assertTrue(opened['ok'])
        self.assertIsNotNone(opened['card'])
        html_body = opened['reply_html']
        self.assertLess(html_body.index('<b>Seat report</b>'), html_body.index('Post-boot seat report (Agent Map)'))
        self.assertIn(f'https://{c.VIEWER_NAME}/agents', html_body)
        self.assertIn('<b>Director</b>: OWED', html_body)
        self.assertIn('Seats come back by themselves after an Orca start.', html_body)
        self.assertIn('15-minute confirmation card', html_body)

        # While administration is stopped, seat report still renders read-only with no actionable card.
        self.admin.stop('owner', 'test stop')
        stopped = self._open_recover(bind=False)
        self.assertTrue(stopped['ok'])
        self.assertIsNone(stopped['card'])
        self.assertIn('<b>Seat report</b>', stopped['reply_html'])
        self.assertIn('Administration stopped', stopped['reply_html'])
        with self.assertRaises(adm.Refusal) as cm:
            self._propose_action(opened, 'reboot')
        self.assertEqual(cm.exception.code, 'stopped')

    def test_recover_card_without_viewer_keeps_the_cli_report_in_both_states(self):
        import om_telegram_relay

        with patch.object(om_telegram_relay, 'WORKBOARD', ''):
            active = self._open_recover()
            self.admin.stop('owner', 'test stop')
            stopped = self._open_recover(bind=False)

        self.assertIsNotNone(active['card'])
        self.assertIsNone(stopped['card'])
        for result in (active, stopped):
            self.assertTrue(result['ok'])
            self.assertNotIn('Post-boot seat report (Agent Map)', result['reply_html'])
            self.assertIn('<code>sudo omctl tasks roles report</code>', result['reply_html'])

    @patch('om_admin_store.boot_id', new=lambda: '12345678-1234-4234-8234-123456789abc')
    def test_recover_director_bring_back_uses_retained_session_and_764_guards_with_director_down(self):
        import om_roles_thin as roles
        from test_roles_thin import RunWriterNative

        session = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}
        shell_bin = next(p for p in (pathlib.Path('/usr/bin/zsh'), pathlib.Path('/usr/bin/bash'),
                                     pathlib.Path('/bin/sh')) if p.exists())
        claude_bin = self.store.root / 'fake-claude-dir'
        claude_bin.touch()

        def write_proc(proc_root, pid, parent, *, exe, cmdline, environ, cwd, tty=42, group=None,
                       sess=None, foreground=None, children=b''):
            path = proc_root / str(pid)
            path.mkdir()
            grp = pid if group is None else group
            sid = pid if sess is None else sess
            fg = grp if foreground is None else foreground
            (path / 'stat').write_text(f'{pid} (p) S {parent} {grp} {sid} {tty} {fg}' + ' 0' * 11 + ' 1 0 550')
            (path / 'cgroup').write_text('0::/om.slice/om-workloads.slice/orca-serve.service\n')
            (path / 'cwd').symlink_to(cwd, target_is_directory=True)
            (path / 'exe').symlink_to(exe)
            (path / 'cmdline').write_bytes(b'\0'.join(os.fsencode(a) for a in cmdline) + b'\0')
            (path / 'environ').write_bytes(b'\0'.join(os.fsencode(w) for w in environ) + (b'\0' if environ else b''))
            (path / 'fd').mkdir()
            tdir = path / 'task' / str(pid)
            tdir.mkdir(parents=True)
            (tdir / 'children').write_bytes(children)

        for case in ('shell_only', 'unfenced'):
            with self.subTest(case=case):
                saved = self.roles.change('director', 'os', lambda row: row.update(
                    state='running', boot_id=st.boot_id(), orca_runtime=RunWriterNative.runtime, run_generation=3,
                    terminal='term_dir', incarnation='inc-dir', pending=None, retire_close=None,
                    exit_proof=None, provider_process=None, session_observation=None,
                    requested_route=route, effective_route=route,
                    provider_session=session, requested_provider_session=session,
                ))
                native = RunWriterNative(saved, live=True)
                proc_root = self.store.root / f'proc-rec-{case}'
                proc_root.mkdir()
                write_proc(proc_root, 100, 1, exe=shell_bin, cmdline=['/usr/bin/orca-serve'],
                           environ=[], cwd=self.store.root, tty=0)
                pane_env = ['ORCA_TERMINAL_HANDLE=term_dir', 'ORCA_PANE_KEY=tab-old:leaf-old']
                if case == 'shell_only':
                    write_proc(proc_root, 200, 100, exe=shell_bin, cmdline=['-zsh'], environ=pane_env,
                               cwd=saved['worktree'], group=200, sess=200, foreground=200)
                else:
                    write_proc(proc_root, 200, 100, exe=shell_bin, cmdline=['-zsh'], environ=pane_env,
                               cwd=saved['worktree'], group=200, sess=200, foreground=201, children=b'201')
                    write_proc(proc_root, 201, 200, exe=claude_bin,
                               cmdline=[str(claude_bin), '--resume', session], environ=pane_env,
                               cwd=saved['worktree'], group=201, sess=200, foreground=201)

                command = []

                def create(words):
                    argv = shlex.split(words[words.index('--command') + 1])
                    command[:] = argv[argv.index(str(claude_bin)):]
                    native.panes[native.new['handle']] = native.new
                    return native.reply(terminal=native.new)

                native.overrides[('terminal', 'create')] = create
                opened = self._open_recover()
                prop = self._propose_action(opened, 'director')
                self.assertTrue(prop['ok'])
                row = self.requests.get(prop['card'])
                self.assertTrue(decisions.is_recover_confirm(row))
                self.assertEqual(row['expires_in_s'], decisions.CONFIRM_TAP_SECONDS)
                self.assertEqual(row['decision']['capability'], 'dev.roles.switch')
                self.assertEqual(row['decision']['args'], {'targets': [{'role': 'director', 'action': 'bring-back'}]})
                self.assertIn('plan_digest', row['decision'])
                self.assertIn('Bring back the Director on its retained session', row['question'])

                done = self._approve_and_deliver(prop['card'])
                self.assertEqual(done['state'], 'delivered')
                self.assertIn('confirm_operation', done)
                self.assertEqual(self.native.sent, [], 'relay recovery settles directly without Orca mail')
                op_id = done['confirm_operation']
                op = self.store.read(op_id)
                self.assertNotIn('watch', op)
                self.assertNotIn('run', op['source'])

                real_inspect = roles._inspect_live_role_pane
                with (patch('om_admin.Admin', return_value=self.admin),
                      patch.object(roles, 'Native', return_value=native),
                      patch.object(roles, 'lifecycle', real_role_lifecycle),
                      patch.object(roles, 'standing_role_process', return_value=None),
                      patch.object(roles, 'agent_executable', return_value=str(claude_bin)),
                      patch.object(roles, 'orca_service_group_before', return_value=(100, '/om.slice/om-workloads.slice/orca-serve.service')),
                      patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())),
                      patch.object(roles, '_inspect_live_role_pane',
                                   side_effect=lambda a, r, p, rec, rt_arg: real_inspect(a, r, p, rec, rt_arg, proc=proc_root)),
                      patch.object(roles, '_prove_session_absent', partial(roles._prove_session_absent, proc=proc_root)),
                      patch.object(roles, '_reopened_provider', side_effect=lambda pane, *, role: ({'pid': 43, 'start_ticks': '2'}, list(command))),
                      patch.object(roles, 'read_status_file', return_value={'schema': 1, 'observed_at': time.time(), 'session_id': session}),
                      patch('om_orca_proc.session_file', return_value=True)):
                    result = self.admin.run_front(op_id)

                target, = result['role_result']['results']
                if case == 'shell_only':
                    self.assertEqual(result['op']['state'], 'succeeded', result['role_result'])
                    self.assertEqual(native.mutations(), [('terminal', 'close'), ('terminal', 'create'),
                                                          ('orchestration', 'run-use')])
                    self.assertEqual(command[command.index('--resume') + 1], session)
                    self.assertIn('--strict-mcp-config', command)
                    row_after = self.roles.get('director', 'os')
                    self.assertEqual((row_after['terminal'], row_after['run'], row_after['provider_session']),
                                     (native.new['handle'], saved['run'], session))
                else:
                    self.assertEqual(result['op']['state'], 'failed')
                    self.assertEqual((target['outcome'], target['code']), ('held', 'role_provider_unfenced'))
                    self.assertEqual(native.mutations(), [])

    def test_recover_drain_restart_uses_complete_list_drained_and_refuses_changed_sessions(self):
        import om_orca_maintenance as om

        census_a = {
            'down': False, 'runtime': 'rt-drain-1', 'count': 2,
            'names': ['the Pod coordinator dev', f'shell {adm.c.HOME}'],
            'digest': 'sha256:' + '1' * 64,
        }
        census_b = {
            'down': False, 'runtime': 'rt-drain-1', 'count': 3,
            'names': ['the Pod coordinator dev', f'shell {adm.c.HOME}', 'new worker'],
            'digest': 'sha256:' + '2' * 64,
        }
        pod_state = {'paused': {}, 'drained': {}}

        def fake_pod_models(*words):
            if words == ('status', '--json'):
                return 0, json.dumps({
                    'schema': 'pod-models/v1',
                    'status': {'preferences': {
                        'status': 'ok',
                        'paused_agents': sorted(pod_state['paused']),
                        'paused_meta': dict(pod_state['paused']),
                        'soft_drained_agents': sorted(pod_state['drained']),
                        'soft_drained_meta': dict(pod_state['drained']),
                    }},
                })
            if '--drain' in words:
                reason = words[words.index('--reason') + 1]
                ttl = int(words[words.index('--ttl') + 1])
                owner = words[words.index('--owner') + 1]
                until = '2099-01-01T00:00:00Z'
                for i, w in enumerate(words):
                    if w == '--drain':
                        agent = words[i + 1]
                        pod_state['drained'][agent] = {
                            'agent': agent, 'owner': owner, 'reason': reason, 'ttl': ttl, 'until': until,
                        }
                return 0, '{}'
            if '--unpause' in words:
                for i, w in enumerate(words):
                    if w == '--unpause':
                        pod_state['drained'].pop(words[i + 1], None)
                return 0, '{}'
            return 1, ''

        opened = self._open_recover()
        with patch.object(om, 'pod_models', side_effect=fake_pod_models):
            with patch.object(om, 'drain_census', return_value=census_a):
                prop = self._propose_action(opened, 'drain_restart')
            row = self.requests.get(prop['card'])
            self.assertTrue(decisions.is_drain_confirm(row))
            self.assertTrue(decisions.is_recover_confirm(row))
            self.assertIn(f'Live sessions ending (2): the Pod coordinator dev, shell {adm.c.HOME}', row['question'])
            self.assertIn('Session plan digest: ' + census_a['digest'], row['question'])

            # If live sessions change before Approve delivery, admission refuses with card_changed.
            with patch.object(om, 'drain_census', return_value=census_b):
                refused = self._approve_and_deliver(prop['card'])
            self.assertNotIn('confirm_operation', refused)
            self.assertIn('card_changed', refused['confirm_refused'])
            self.assertEqual(self.launched, [])

            # When live sessions match, Approve admits the real dev.orca.maintain drain op with drain_card binding.
            with patch.object(om, 'drain_census', return_value=census_a):
                prop2 = self._propose_action(opened, 'drain_restart')
                done = self._approve_and_deliver(prop2['card'])
            self.assertIn('confirm_operation', done)
            op = self.store.read(done['confirm_operation'])
            self.assertEqual(op['capability'], 'dev.orca.maintain')
            self.assertEqual(op['args'], {'action': 'restart', 'drain': True})
            self.assertEqual(op['drain_card']['binding']['digest'], census_a['digest'])

    def test_recover_reboot_scoped_guard_distinguishes_existing_callers_and_blocks_late_busy_or_unreadable_census(self):
        import om_admin_exec as ex
        import om_admin_fam_dev as fam_dev
        import om_orca_maintenance as om
        import subprocess

        idle_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': ['shell'], 'terminals': 1, 'automations': []}
        busy_inv = {'complete': True, 'orca_complete': True, 'busy': ['active worker term_9'], 'unknown': [],
                    'waiting': [], 'idle': [], 'terminals': 1, 'automations': []}
        unproved_inv = {'complete': False, 'orca_complete': False, 'busy': [], 'unknown': ['terminals: offline'],
                        'waiting': [], 'idle': [], 'terminals': 0, 'automations': []}
        hung_reader = lambda *w: {'ok': False, 'code': 'orca_unavailable', 'message': 'Orca timed out'}
        opened = self._open_recover()

        with (patch.object(fam_dev, 'PACMAN_LOCK', self.store.root / 'no.lck'),
              patch.object(fam_dev, '_transaction', return_value={}),
              patch.object(fam_dev, '_json', return_value={})):
            # 1) Existing callers (Director confirm card and owner CLI) preserve prior dev.reboot contract
            #    even when Orca is hung (orca_unavailable) or busy!
            with (patch.object(om, 'broker_reader', return_value=hung_reader),
                  patch.object(om, 'owner_reader', return_value=hung_reader),
                  patch.object(om, '_service', return_value={'ActiveState': 'active', 'SubState': 'running'})):
                dir_prop = self.propose('dev.reboot', {}, reason='Kernel upgrade reboot.', client_ref='dir-reb-1')
                dir_done = self.deliver(self.tap(self.shown(dir_prop['card']))['id'])
                dir_op = self.store.read(dir_done['confirm_operation'])
                self.assertEqual(dir_op['capability'], 'dev.reboot')
                self.assertNotIn('recover_card', dir_op)
                self.assertNotIn('recover_idle_guard', (dir_op.get('plan') or {}).get('facts') or {})
                # Revalidation + real executor succeed for Director card with hung Orca.
                self.admin.effect_binding(dir_op, caps.get('dev.reboot'), replan=True)
                dir_step = {'op': dir_op['id'], 'n': 1, 'capability': 'dev.reboot', 'args': dir_op['args'],
                            'facts': dir_op['plan']['facts']}
                with patch.object(fam_dev, '_run', return_value=subprocess.CompletedProcess(['systemctl', 'reboot'], 0, b'', b'')) as run_cmd:
                    res = fam_dev.reboot(dir_step, store=self.store, read=hung_reader)
                self.assertEqual(res['native'], {'requested': True})
                run_cmd.assert_called_once()
                self.store.update(dir_op['id'], lambda o: o.update(state='succeeded'))

                # Owner CLI with consequence also plans/admits cleanly with hung Orca.
                owner_reply = self.admin.request(
                    {'v': 3, 'capability': 'dev.reboot', 'args': {'consequence': 'CI restarts later.'},
                     'client_ref': 'owner-reb-1'},
                    {'kind': 'owner', 'peer': 'owner'},
                )
                owner_op = self.store.read(owner_reply['op']['id'])
                self.assertNotIn('recover_card', owner_op)
                self.assertNotIn('recover_idle_guard', (owner_op.get('plan') or {}).get('facts') or {})
                self.store.update(owner_op['id'], lambda o: o.update(state='succeeded'))

            # 2) /os_recover reboot fails closed at proposal when Orca is busy, unproved, or hung.
            for label, inv in (('busy', busy_inv), ('unproved', unproved_inv)):
                with self.subTest(propose=label), patch.object(om, 'inventory', return_value=inv), \
                        patch.object(om, 'broker_reader', return_value=lambda *w: {'ok': True, 'result': {}}):
                    with self.assertRaises(adm.Refusal) as cm:
                        self._propose_action(opened, 'reboot')
                    self.assertEqual(cm.exception.code, 'busy')
            with (patch.object(om, 'broker_reader', return_value=hung_reader),
                  patch.object(om, '_service', return_value={'ActiveState': 'active', 'SubState': 'running'})):
                with self.assertRaises(adm.Refusal) as cm:
                    self._propose_action(opened, 'reboot')
                self.assertEqual(cm.exception.code, 'busy')

            # 3) Idle at proposal, then late busy or unreadable census before Approve refuses admission!
            with patch.object(om, 'broker_reader', return_value=lambda *w: {'ok': True, 'result': {}}):
                with patch.object(om, 'inventory', return_value=idle_inv):
                    prop_reb_busy = self._propose_action(opened, 'reboot')
                with patch.object(om, 'inventory', return_value=busy_inv):
                    ref_busy = self._approve_and_deliver(prop_reb_busy['card'])
                self.assertNotIn('confirm_operation', ref_busy)
                self.assertIn('busy', ref_busy['confirm_refused'].lower())
                with patch.object(om, 'inventory', return_value=idle_inv):
                    prop_reb_unr = self._propose_action(opened, 'reboot')
                with patch.object(om, 'inventory', side_effect=OSError('census unreadable')):
                    ref_unr = self._approve_and_deliver(prop_reb_unr['card'])
                self.assertNotIn('confirm_operation', ref_unr)
                self.assertIn('census could not be verified', ref_unr['confirm_refused'].lower())

                # 4) Idle at proposal and admission -> seals recover_card and recover_idle_guard=True;
                #    late busy or unreadable census STILL blocks both effect_binding(replan=True) and dev.reboot(step)!
                with patch.object(om, 'inventory', return_value=idle_inv):
                    prop_reb_ok = self._propose_action(opened, 'reboot')
                    done_reb = self._approve_and_deliver(prop_reb_ok['card'])
                op_id = done_reb['confirm_operation']
                op = self.store.read(op_id)
                self.assertEqual(op['capability'], 'dev.reboot')
                self.assertEqual(op['recover_card'], {'id': prop_reb_ok['card'], 'binding': None})
                self.assertIs(op['plan']['facts']['recover_idle_guard'], True)
                rec_step = {'op': op_id, 'n': 1, 'capability': 'dev.reboot', 'args': op['args'],
                            'facts': op['plan']['facts']}
                for label, inv_patch in (
                    ('late-busy', patch.object(om, 'inventory', return_value=busy_inv)),
                    ('late-unproved', patch.object(om, 'inventory', return_value=unproved_inv)),
                    ('late-unreadable', patch.object(om, 'inventory', side_effect=OSError('ipc dropped'))),
                ):
                    with self.subTest(late=label), inv_patch:
                        with self.assertRaises(adm.Refusal) as cm:
                            self.admin.effect_binding(op, caps.get('dev.reboot'), replan=True)
                        self.assertEqual(cm.exception.code, 'binding')
                        with patch.object(fam_dev, '_run') as run_cmd, patch('om_admin_exec.dispatch') as disp:
                            with self.assertRaises(ex.StepError) as se:
                                fam_dev.reboot(rec_step, store=self.store, read=lambda *w: {'ok': True, 'result': {}})
                            self.assertEqual((se.exception.code, se.exception.definite), ('busy', True))
                            disp.assert_not_called()
                            run_cmd.assert_not_called()

                # Cleanly idle at effect time executes systemctl reboot.
                with (patch.object(om, 'inventory', return_value=idle_inv),
                      patch.object(fam_dev, '_run',
                                   return_value=subprocess.CompletedProcess(['systemctl', 'reboot'], 0, b'', b'')) as run_cmd):
                    self.admin.effect_binding(op, caps.get('dev.reboot'), replan=True)
                    out = fam_dev.reboot(rec_step, store=self.store, read=lambda *w: {'ok': True, 'result': {}})
                self.assertEqual(out['native'], {'requested': True})
                run_cmd.assert_called_once()
                self.store.update(op_id, lambda o: o.update(state='succeeded'))

                # 5) Retry/settlement cannot strip or bypass recover_card or recover_idle_guard!
                with patch.object(om, 'inventory', return_value=idle_inv):
                    prop_retry = self._propose_action(opened, 'reboot')
                    shown_retry = self.shown(prop_retry['card'])
                    self.uid += 1
                    ans_retry = self.requests.answer(
                        nonce=shown_retry['card']['nonce'], message_id=shown_retry['card']['message_id'],
                        owner=OWNER, chat=OWNER, option=0, card_date=int(self.now),
                        source={'kind': 'telegram', 'update_id': self.uid,
                                'message_id': shown_retry['card']['message_id'], 'date': int(self.now)},
                    )
                    # Simulate an unstarted op whose recover_card or recover_idle_guard was stripped before retry.
                    with patch.object(self.admin, '_start', side_effect=RuntimeError('crash before start')):
                        with self.assertRaises(RuntimeError):
                            self.admin.admit_card(ans_retry['id'])
                    created = self.admin.card_operation(self.requests.get(ans_retry['id']))
                    self.assertEqual(created['state'], 'planned')
                    self.store.update(created['id'], lambda o: o.pop('recover_card', None))
                    with self.assertRaises(adm.Refusal) as cm:
                        self.admin.admit_card(ans_retry['id'])
                    self.assertEqual(cm.exception.code, 'card_changed')

    def test_recover_restart_idle_reuses_wait_to_idle_and_never_cuts_off_busy_sessions(self):
        import om_admin_exec as ex
        import om_orca_maintenance as om

        busy_inv = {'complete': True, 'orca_complete': True, 'busy': ['active worker term_9'], 'unknown': [],
                    'waiting': [], 'idle': [], 'terminals': 1, 'automations': []}
        idle_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': ['shell'], 'terminals': 1, 'automations': []}
        opened = self._open_recover()

        # Busy at proposal AND approval -> admits dev.orca.maintain restart without eager idle refusal!
        with (patch.object(om, 'broker_reader', return_value=lambda *w: {'ok': True, 'result': {}}),
              patch.object(om, 'inventory', return_value=busy_inv)):
            prop_idle = self._propose_action(opened, 'restart_idle')
            done_idle = self._approve_and_deliver(prop_idle['card'])
        self.assertIn('confirm_operation', done_idle)
        op = self.store.read(done_idle['confirm_operation'])
        self.assertEqual((op['capability'], op['args']), ('dev.orca.maintain', {'action': 'restart'}))

        # Running maintain_step while busy waits out the busy session and restarts only once idle;
        # if it stays busy until wait deadline, it fails closed without stopping Orca.
        now = [1000.0]
        step = {'op': op['id'], 'n': 1, 'capability': 'dev.orca.maintain', 'args': {'action': 'restart', 'wait_minutes': 1},
                'facts': op['plan']['facts']}
        with (patch.object(om, 'root_binding', return_value=None),
              patch.object(om, 'inventory', return_value=busy_inv),
              patch.object(om, 'restart') as do_restart,
              patch.object(om, 'progress'),
              patch.object(om, '_record_hold'),
              patch.object(om, 'adoptable', return_value=([], None, [])),
              patch.object(om, 'mark_adopted'),
              patch.object(om, 'release_holds', return_value=[])):
            with self.assertRaises(ex.StepError) as se:
                om.maintain_step(step, read=lambda *w: {'ok': True, 'result': {}}, store=self.store,
                                 sleep=lambda dt: now.__setitem__(0, now[0] + dt), clock=lambda: now[0])
            self.assertEqual((se.exception.code, se.exception.definite), ('blocked', True))
            do_restart.assert_not_called()

        # Transitions from busy -> idle during wait: waits out the busy turn and then restarts.
        seq = iter([busy_inv, idle_inv, idle_inv])
        now[0] = 2000.0
        with (patch.object(om, 'root_binding', return_value=None),
              patch.object(om, 'interrupted', return_value=False),
              patch('om_orca_update.read_journal', return_value=None),
              patch('om_orca_window.step', return_value=None),
              patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                       'terminals_after': 1, 'invocation_changed': True}),
              patch.object(om, 'inventory', side_effect=lambda *a, **k: next(seq, idle_inv)),
              patch.object(om, 'restart', return_value={'action': 'restart', 'version': '1.0', 'invocation': 'inv-2'}) as do_restart,
              patch.object(om, '_service', return_value={'InvocationID': 'inv-1'}),
              patch.object(om, '_journal_id', return_value='j-1'),
              patch.object(om, 'progress'),
              patch.object(om, '_required_progress'),
              patch.object(om, '_record_hold'),
              patch.object(om, 'adoptable', return_value=([], None, [])),
              patch.object(om, 'mark_adopted'),
              patch.object(om, 'release_holds', return_value=[]),
              patch.object(om, 'reopen', return_value=([], []))):
            result = om.maintain_step(step, read=lambda *w: {'ok': True, 'result': {}}, store=self.store,
                                      sleep=lambda dt: now.__setitem__(0, now[0] + dt), clock=lambda: now[0])
        do_restart.assert_called_once()
        self.assertIn('restarted', result['verdict'].lower())

    def test_recover_card_retention_prunes_stale_closed_records_while_preserving_inflight_and_replay(self):
        import om_admin_fam_dev as fam_dev
        import om_orca_maintenance as om

        # Create an old card (> 1 day ago), then advance clock and open a fresh card -> old superseded card pruned.
        old = self._open_recover()
        old_id = old['card']['id']
        self.now += self.admin.RECOVER_CARD_RETENTION + 3600
        fresh = self._open_recover(update_id=55555, message_id=55565)
        fresh_id = fresh['card']['id']
        rec_dir = self.store.root / 'recover-cards'
        self.assertFalse((rec_dir / (old_id + '.json')).exists(), 'superseded card older than 1 day must be pruned')
        self.assertTrue((rec_dir / (fresh_id + '.json')).exists(), 'active in-flight open card must be preserved')

        # Retrying exact same command_update_id returns the same open card and preserves replay taps!
        idle_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': [], 'terminals': 0, 'automations': [], 'down': True}
        with (patch.object(om, 'inventory', return_value=idle_inv),
              patch.object(om, 'broker_reader', return_value=lambda *w: {'ok': True, 'result': {}}),
              patch.object(fam_dev, 'PACMAN_LOCK', self.store.root / 'no.lck'),
              patch.object(fam_dev, '_transaction', return_value={}),
              patch.object(fam_dev, '_json', return_value={})):
            tap1 = self._propose_action(fresh, 'reboot', update_id=77771)
            reopened = self._open_recover(update_id=55555, message_id=55565, bind=False)
            self.assertEqual(reopened['card']['id'], fresh_id)
            tap_dup = self._propose_action(fresh, 'reboot', update_id=77771)
            self.assertEqual(tap_dup['card'], tap1['card'])
            self.assertTrue(tap_dup.get('duplicate'))

        # Burst of opens stays bounded to RECOVER_CARD_MAX_RETAINED non-open + 1 open card.
        with patch.object(self.admin, 'RECOVER_CARD_MAX_RETAINED', 4):
            for i in range(10):
                self.now += 1
                last = self._open_recover()
        files = sorted(rec_dir.glob('rec-*.json'))
        self.assertLessEqual(len(files), 5)
        self.assertTrue((rec_dir / (last['card']['id'] + '.json')).exists())

    def test_recover_refuses_spoof_agent_cross_chat_stale_replay_and_changed_plan(self):
        import om_admin_fam_dev as fam_dev
        import om_orca_maintenance as om

        idle_inv = {'complete': True, 'orca_complete': True, 'busy': [], 'unknown': [], 'waiting': [],
                    'idle': [], 'terminals': 0, 'automations': [], 'down': True}
        opened = self._open_recover()

        # Non-relay peers (agents, owner-question-view, monitor) cannot call relay.recover.*.
        for who in ({'kind': 'orca-question', 'peer': 'owner'},
                    {'kind': 'owner-question-view', 'peer': 'owner'},
                    {'kind': 'monitor', 'peer': 'monitor'}):
            with self.subTest(who=who), self.assertRaises(adm.Refusal) as cm:
                self._propose_action(opened, 'reboot', who=who)
            self.assertEqual(cm.exception.code, 'peer')

        # Account spoof / cross-chat refused on both open and propose.
        for bad_from, bad_chat in ((999999, OWNER), (OWNER, -100500), (999999, 999999)):
            with self.subTest(open=(bad_from, bad_chat)), self.assertRaises(adm.Refusal) as cm:
                self._relay_call({'v': 1, 'op': 'relay.recover.open', 'update_id': 77,
                                  'from_id': bad_from, 'chat_id': bad_chat, 'message_id': 78,
                                  'received_at': '2026-12-03T10:00:00Z'})
            self.assertEqual(cm.exception.code, 'caller')
            with self.subTest(propose=(bad_from, bad_chat)), self.assertRaises(adm.Refusal) as cm:
                self._propose_action(opened, 'reboot', owner=bad_from, chat=bad_chat)
            self.assertEqual(cm.exception.code, 'caller')

        # Agents still cannot propose as relay or supply DRAINED/REPLACE without owner tap.
        with self.assertRaises(adm.Refusal):
            self.propose('dev.orca.maintain', {'action': 'restart', 'drain': True},
                         authority={'duty': callers.DIRECTOR_DUTY}, client_ref='agent-drain-duty')

        # Replay of exact same tap update_id is idempotent; different action on same update_id refuses.
        with patch.object(om, 'inventory', return_value=idle_inv), \
                patch.object(om, 'broker_reader', return_value=lambda *w: {'ok': True, 'result': {}}), \
                patch.object(fam_dev, 'PACMAN_LOCK', self.store.root / 'no.lck'), \
                patch.object(fam_dev, '_transaction', return_value={}), \
                patch.object(fam_dev, '_json', return_value={}):
            first = self._propose_action(opened, 'reboot', update_id=4444)
            dup = self._propose_action(opened, 'reboot', update_id=4444)
            self.assertEqual(dup['card'], first['card'])
            self.assertTrue(dup.get('duplicate'))
            with self.assertRaises(adm.Refusal) as cm:
                self._propose_action(opened, 'restart_idle', update_id=4444)
            self.assertEqual(cm.exception.code, 'card_changed')

            # Changed plan_digest before Approve refuses admission!
            row = self.requests.get(first['card'])
            with patch('om_core.boot_id', return_value='different-boot-id'):
                ref_plan = self._approve_and_deliver(row['id'])
            self.assertNotIn('confirm_operation', ref_plan)
            self.assertIn('no longer matches the operation plan', ref_plan['confirm_refused'])

            # Changed Director role binding before Approve refuses admission!
            prop_dir = self._propose_action(opened, 'director')
            self.roles.change('director', 'os', lambda r: r.update(positive_ends=r.get('positive_ends', 0) + 1))
            ref_dir = self._approve_and_deliver(prop_dir['card'])
            self.assertNotIn('confirm_operation', ref_dir)
            self.assertIn('card_changed', ref_dir['confirm_refused'])

            # Stale (>15m) tap on /os_recover card refuses.
            self.now += decisions.CONFIRM_TAP_SECONDS + 1
            with self.assertRaises(adm.Refusal) as cm:
                self._propose_action(opened, 'reboot')
            self.assertEqual(cm.exception.code, 'card_stale')

            # Stale (>15m) tap on CONFIRM card refuses even if card was proposed freshly.
            fresh_open = self._open_recover()
            prop_stale = self._propose_action(fresh_open, 'reboot')
            card_ts = int(self.now)
            shown = self.shown(prop_stale['card'])
            self.now += decisions.CONFIRM_TAP_SECONDS + 30
            with self.assertRaisesRegex(q.Refused, 'expired'):
                self.requests.answer(
                    nonce=shown['card']['nonce'], message_id=shown['card']['message_id'],
                    owner=OWNER, chat=OWNER, option=0, card_date=card_ts,
                    source={'kind': 'telegram', 'update_id': 9898, 'message_id': shown['card']['message_id'],
                            'date': int(self.now)},
                )

    def test_recover_drain_restart_pages_80_plus_rows_and_refuses_drift(self):
        import om_orca_maintenance as om
        import om_telegram_relay as telegram

        names = [f'Claude in recover-tab-{i:03d} (issue-{4000 + i} {adm.c.HOME}/worktrees/os/rec-{i:03d})' for i in range(1, 86)]
        census_a = {
            'down': False, 'runtime': 'rt-rec-85', 'count': len(names), 'names': names,
            'digest': st.digest({'down': False, 'runtime': 'rt-rec-85', 'invocation': 'inv-rec-85', 'sessions': names}),
        }
        drifted_names = names + [f'shell {adm.c.HOME}/extra']
        census_b = {
            'down': False, 'runtime': 'rt-rec-85', 'count': len(drifted_names), 'names': drifted_names,
            'digest': st.digest({'down': False, 'runtime': 'rt-rec-85', 'invocation': 'inv-rec-85', 'sessions': drifted_names}),
        }
        opened = self._open_recover()
        pod_state = {'paused': {}, 'drained': {}}

        def fake_pod_models(*words, **_kw):
            if words == ('status', '--json'):
                return 0, json.dumps({
                    'schema': 'pod-models/v1',
                    'status': {'preferences': {
                        'status': 'ok',
                        'paused_agents': sorted(pod_state['paused']),
                        'paused_meta': dict(pod_state['paused']),
                        'soft_drained_agents': sorted(pod_state['drained']),
                        'soft_drained_meta': dict(pod_state['drained']),
                    }},
                })
            if '--drain' in words:
                reason = words[words.index('--reason') + 1]
                ttl = int(words[words.index('--ttl') + 1])
                owner = words[words.index('--owner') + 1]
                until = '2099-01-01T00:00:00Z'
                for i, w in enumerate(words):
                    if w == '--drain':
                        agent = words[i + 1]
                        pod_state['drained'][agent] = {
                            'agent': agent, 'owner': owner, 'reason': reason, 'ttl': ttl, 'until': until,
                        }
                return 0, '{}'
            if '--unpause' in words:
                for i, w in enumerate(words):
                    if w == '--unpause':
                        pod_state['drained'].pop(words[i + 1], None)
                return 0, '{}'
            return 1, ''

        recover_list_dir = self.tmp / 'recover-drain-lists'
        recover_list_dir.mkdir(exist_ok=True)
        with (patch.object(om, 'pod_models', side_effect=fake_pod_models),
              patch.object(om, 'DRAIN_LIST_DIR', recover_list_dir)):
            with patch.object(om, 'drain_census', return_value=census_a):
                prop = self._propose_action(opened, 'drain_restart')
            row = self.requests.get(prop['card'])
            parts = telegram.telegram_parts(telegram.Relay._owner_text(row))
            self.assertEqual(len(parts), 1)
            visible = telegram._TelegramHTML(parts[0][0]).text
            self.assertLessEqual(telegram._utf16_len(visible), 4096)
            self.assertIn('All names: Workboard', visible)
            self.assertNotIn('Card part', parts[0][0])

            with patch.object(om, 'drain_census', return_value=census_b):
                refused = self._approve_and_deliver(prop['card'])
            self.assertNotIn('confirm_operation', refused)
            self.assertIn('card_changed', refused['confirm_refused'])

            with patch.object(om, 'drain_census', return_value=census_a):
                prop2 = self._propose_action(opened, 'drain_restart')
                done = self._approve_and_deliver(prop2['card'])
            self.assertIn('confirm_operation', done)
            op = self.store.read(done['confirm_operation'])
            self.assertEqual(op['drain_card']['binding']['digest'], census_a['digest'])
            import om_owner_requests as owner_requests
            loaded = om.read_drain_list(owner_requests.workboard_card_id(prop2['card']), directory=recover_list_dir)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded['names'], names)
            self.assertEqual(loaded['digest'], census_a['digest'])


if __name__ == '__main__':
    unittest.main()
