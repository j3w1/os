"""OM Browser sharing, mocked: pure clocks, fake relay/display, and the controller's own state machine.

No installed socket, browser, viewer, relay or Orca process is called. API/facade gates live in their existing modules.
"""
import asyncio
import json
import pathlib
import tempfile
import types
import unittest

import support  # noqa: F401
from ce_browser_ctl import Config, auth, mcp, policy, server, tools
from ce_browser_ctl.control import (ACTIVE_INPUT_S, DEFER_S, FAIR_TURN, GRANT_TTL, REQUEST_TTL, WAIT_TTL,
                                    Refused, Session, sanitize_identity, who)
from test_browser_controller import Clock, FakeDesktop, FakeRelay, P, payload


class SharingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.clock = Clock()
        self.relay = FakeRelay()
        self.ctl = server.Controller(Config(state=self.root, home=self.root, downloads=self.root / 'downloads',
                                            cert_window_reader=lambda: ([], 0)),
                                     relay=self.relay, desktop=FakeDesktop(), log_fn=lambda text: None)
        self.c = self.ctl.control
        self.c.clock, self.c.wall = self.clock, lambda: 1700000000 + self.clock()
        self.c.events.wall = self.c.wall
        self.ctl.auth.wall = self.c.wall
        self.a = self.session('a', role='Coordinator', task='Browser viewer', project='os', issue=192)
        self.b = self.session('b', role='Analyst', task='Order list', worktree='Order list')
        self.d = self.session('d', role='Implementer', task='Forms')

    async def asyncTearDown(self):
        for task in list(self.ctl._tasks):
            task.cancel()
        await asyncio.gather(*list(self.ctl._tasks), return_exceptions=True)
        self.tmp.cleanup()

    def session(self, sid, kind='orca_agent', **identity):
        session = Session(sid, P(kind), 'codex term_private_' + sid, identity=sanitize_identity(identity))
        self.ctl.sessions[sid] = session
        return session

    async def settle(self):
        for _ in range(12):
            await asyncio.sleep(0)

    def advance(self, seconds):
        self.clock.now += seconds
        self.c.tick()

    def cards(self):
        return [r for r in self.relay.requests if r['op'] == 'auth.request']

    def conn(self, session):
        return types.SimpleNamespace(session=session, peer=types.SimpleNamespace(check=lambda: None))

    async def tool(self, session, name, args=None):
        return await tools.call(self.ctl, self.conn(session), {'name': name, 'arguments': args or {}}, 1)

    async def run_input(self, session, purpose='opening the order list', fn=None, **kwargs):
        async def done():
            return 'done'
        return await self.c.run_input(session, purpose, fn or done, **kwargs)

    def owner(self, *, held=False, stopped=False, visible=True):
        self.c.takeover('owner_ui')
        if held:
            self.c.hold_owner(True)
        if stopped:
            self.c.stop_agents('owner_ui')
        if visible:
            viewer = self.c.viewer_open()
            self.c.viewer_report(viewer, 'hello', True, True)
            return viewer

    async def test_requests_never_change_owner_modes_and_coalesce_per_session(self):
        for mode in ('owner', 'held', 'stopped'):
            with self.subTest(mode):
                self.c.resume('reset')
                self.owner(held=mode == 'held', stopped=mode == 'stopped')
                before = self.c.mode, self.c.epoch, self.c.owner_held, self.c.last_owner_input
                first = self.c.request_control(self.a, 'inspect the order list')
                again = self.c.request_control(self.a, 'check the next order')
                self.assertEqual(first['request_id'], again['request_id'])
                self.assertEqual((self.c.mode, self.c.epoch, self.c.owner_held, self.c.last_owner_input), before)
                self.assertEqual(len(self.c.requests), 1)
                self.assertEqual(self.c.state()['requests'][0]['purpose'], 'check the next order')
                self.c.answer_request(first['request_id'], 'not_now')
                self.assertEqual(self.c.request_control(self.a, 'again'), {'state': 'not_now'})
                self.assertFalse(self.c.requests)

    async def test_request_mode_table_free_own_other_and_credential_flow(self):
        first = payload(await self.tool(self.a, 'browser_request_control', {'purpose': 'inspect orders'}))
        self.assertEqual(first['state'], 'granted')
        self.assertIs(self.c.lease.session, self.a)
        self.assertEqual(self.c.request_control(self.a, 'inspect another order')['state'], 'granted')
        waiting = self.c.request_control(self.b, 'check a form')
        self.assertEqual((waiting['state'], waiting['place']), ('waiting', 1))
        flow = self.c.begin_flow(self.a, 'T1', 'sign in')
        self.assertEqual(self.c.request_control(self.d, 'check the dashboard')['place'], 2)
        self.assertEqual(self.c.request_control(self.a, 'finish the login')['state'], 'granted')
        self.assertIs(self.c.flow, flow)
        self.assertEqual(self.cards(), [])

    async def test_request_limit_expiry_and_disconnect_withdraw_cards(self):
        self.owner(visible=False)
        sessions = [self.session('r' + str(i), task='Task ' + str(i)) for i in range(9)]
        for session in sessions[:8]:
            self.c.request_control(session, 'look at a page')
        with self.assertRaises(Refused) as refused:
            self.c.request_control(sessions[-1], 'one more')
        self.assertEqual(refused.exception.code, 'request_limit')
        await self.settle()
        self.assertEqual(len(self.cards()), 8)
        rid = self.c.requests[sessions[0].id].id
        self.ctl.session_closed(sessions[0])
        await self.settle()
        self.assertNotIn(sessions[0].id, self.c.requests)
        self.assertIn({'v': 1, 'op': 'auth.cancel', 'request_id': rid}, self.relay.requests)
        self.advance(REQUEST_TTL)
        await self.settle()
        self.assertFalse(self.c.requests)
        self.assertEqual(len([r for r in self.relay.requests if r['op'] == 'auth.cancel']), 8)

    async def test_one_card_only_when_no_viewer_visible_and_viewer_answers_withdraw_it(self):
        viewer = self.owner()
        rid = self.c.request_control(self.a, 'open the order list')['request_id']
        self.c.request_control(self.a, 'inspect the order list')
        await self.settle()
        self.assertEqual(self.cards(), [])
        self.c.viewer_report(viewer, 'visibility', False, False)
        await self.settle()
        [card] = self.cards()
        self.assertEqual(card, {'v': 1, 'op': 'auth.request', 'request_id': rid, 'kind': 'control',
                                'agent_label': who(self.a), 'purpose_label': 'inspect the order list',
                                'expires_in_s': REQUEST_TTL})
        self.assertEqual(self.c.state()['requests'][0]['telegram'], 'sent')
        self.c.request_control(self.a, 'inspect one more order')
        self.c.viewer_report(viewer, 'visibility', True, True)
        self.c.viewer_report(viewer, 'visibility', False, False)
        await self.settle()
        self.assertEqual(len(self.cards()), 1)
        await self.ctl.answer_request(rid, 'not_now')
        await self.settle()
        self.assertIn({'v': 1, 'op': 'auth.cancel', 'request_id': rid, 'reason': 'answered'}, self.relay.requests)

    async def test_relay_refusal_stays_viewer_only_without_retry(self):
        self.relay.reply = {'ok': False, 'code': 'rate_limited'}
        self.owner(visible=False)
        self.c.request_control(self.a, 'open the order list')
        await self.settle()
        self.assertEqual(self.c.state()['requests'][0]['telegram'], 'refused')
        for _ in range(3):
            self.c.request_control(self.a, 'try the same purpose')
            self.c.tick()
        await self.settle()
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(self.c.mode, 'owner')

    async def test_relay_answers_are_bound_once_and_map_to_all_three_owner_answers(self):
        for decision, answer in (('approve', 'let'), ('decline', 'not_now'), ('defer', 'later')):
            with self.subTest(decision):
                self.c.resume('reset')
                if self.c.lease:
                    self.c.release(self.c.lease.session)
                self.owner(stopped=True, visible=False)
                rid = self.c.request_control(self.a, 'open the order list')['request_id']
                await self.settle()
                doc = {'v': 1, 'op': 'auth.deliver', 'request_id': rid, 'kind': 'control',
                       'value': None, 'decision': decision, 'update_id': 42}
                self.assertEqual(await self.ctl.auth.deliver(doc), {'ok': True})
                self.assertEqual((await self.ctl.auth.deliver(doc))['code'], 'not_pending')
                await self.settle()
                if answer == 'let':
                    self.assertEqual(self.c.mode, 'agents')
                    self.assertIs(self.c.lease.session, self.a)
                    self.assertTrue(self.c.lease.granted)
                elif answer == 'not_now':
                    self.assertEqual(self.c.mode, 'stopped')
                    self.assertEqual(self.c.request_control(self.a, 'again')['state'], 'not_now')
                else:
                    self.assertEqual((self.c.mode, self.c.requests[self.a.id].state), ('stopped', 'deferred'))
                    self.advance(DEFER_S)
                    await self.settle()
                    self.assertEqual(self.c.mode, 'agents')
                    self.assertIs(self.c.lease.session, self.a)

    async def test_let_uses_safe_resume_clears_hold_and_stop_and_ends_other_requests(self):
        for mode in ('owner', 'held', 'stopped'):
            with self.subTest(mode):
                self.c.resume('reset')
                if self.c.lease:
                    self.c.release(self.c.lease.session)
                self.owner(held=mode == 'held', stopped=mode == 'stopped')
                a = self.c.request_control(self.a, 'open orders')['request_id']
                b = self.c.request_control(self.b, 'inspect forms')['request_id']
                inflight = asyncio.get_running_loop().create_future()
                self.ctl.owner_fill.inflight.add(inflight)
                inflight.add_done_callback(self.ctl.owner_fill.inflight.discard)
                result = asyncio.create_task(self.ctl.answer_request(a, 'let'))
                await self.settle()
                self.assertFalse(result.done())
                self.assertFalse(self.c.owner_input())
                self.assertNotEqual(self.c.mode, 'agents')
                inflight.set_result(None)
                await result
                self.assertEqual((self.c.mode, self.c.owner_held, self.c.epoch_reason), ('agents', False, 'resume'))
                self.assertIs(self.c.lease.session, self.a)
                self.assertFalse(self.c.requests)
                ended = [e for e in self.c.events.items if e.get('request') == b and e.get('change') == 'request_ended']
                self.assertEqual(ended[-1]['reason'], 'resumed')

    async def test_later_uses_sixty_seconds_and_owner_actions_cancel_the_deferral(self):
        for action in ('hold', 'unhold', 'stop', 'keep', 'answer', 'resume'):
            with self.subTest(action):
                self.c.resume('reset')
                self.owner()
                rid = self.c.request_control(self.a, 'open orders')['request_id']
                self.c.answer_request(rid, 'later', viewer=True)
                self.advance(DEFER_S - 1)
                self.assertEqual(self.c.state()['requests'][0]['resume_in_s'], 1)
                if action in ('hold', 'unhold'):
                    self.c.hold_owner(action == 'hold')
                elif action == 'stop':
                    self.c.stop_agents('owner_ui')
                elif action == 'keep':
                    self.c.cancel_idle()
                elif action == 'answer':
                    other = self.c.request_control(self.b, 'inspect forms')['request_id']
                    self.c.answer_request(other, 'not_now')
                else:
                    await self.ctl.resume('owner_ui')
                self.advance(1)
                await self.settle()
                self.assertEqual(self.c.mode, 'agents' if action == 'resume' else 'stopped' if action == 'stop' else 'owner')
                self.assertIsNone(self.c.lease)
                if action != 'resume':
                    self.assertEqual(self.c.requests[self.a.id].state, 'pending')
        self.c.resume('reset')
        self.owner()
        rid = self.c.request_control(self.a, 'open orders')['request_id']
        self.c.answer_request(rid, 'later')
        self.advance(DEFER_S)
        await self.settle()
        self.assertEqual(self.c.mode, 'agents')
        self.assertIs(self.c.lease.session, self.a)

    async def test_first_let_survives_another_answer_in_either_order_during_panel_fill(self):
        for second_answer in ('let', 'not_now', 'later', 'keep'):
            for first in ('let', 'other'):
                with self.subTest(second_answer=second_answer, first=first):
                    if self.c.lease:
                        self.c.release(self.c.lease.session)
                    self.owner()
                    a = self.c.request_control(self.a, 'open orders')['request_id']
                    b = self.c.request_control(self.b, 'inspect forms')['request_id']
                    fill = asyncio.get_running_loop().create_future()
                    self.ctl.owner_fill.inflight.add(fill)
                    fill.add_done_callback(self.ctl.owner_fill.inflight.discard)
                    answering = None
                    winner = self.b if first == 'other' and second_answer == 'let' else self.a
                    try:
                        if first == 'other':
                            if second_answer == 'keep':
                                self.c.cancel_idle()
                            elif second_answer == 'let':
                                answering = asyncio.create_task(self.ctl.answer_request(b, 'let'))
                                await self.settle()
                            else:
                                await self.ctl.answer_request(b, second_answer)
                        if answering is None:
                            answering = asyncio.create_task(self.ctl.answer_request(a, 'let'))
                            await self.settle()
                        token = self.c.resuming
                        self.assertIsNotNone(token)
                        self.assertFalse(answering.done())
                        if first == 'let' or second_answer == 'let':
                            if second_answer == 'keep':
                                self.c.cancel_idle()
                            else:
                                with self.assertRaises(Refused) as refused:
                                    await asyncio.wait_for(self.ctl.answer_request(b if first == 'let' else a,
                                                                                  second_answer), 1)
                                self.assertEqual(refused.exception.code, 'not_pending')
                        self.assertIs(self.c.resuming, token)
                        self.assertEqual(self.c.mode, 'owner')
                        self.assertFalse(self.c.requests)
                    finally:
                        fill.set_result(None)
                        if answering is not None:
                            await asyncio.wait_for(answering, 1)
                    self.assertEqual(self.c.mode, 'agents')
                    self.assertIs(self.c.lease.session, winner)
                    self.assertTrue(self.c.lease.granted)

    async def test_keep_control_cancels_only_a_deferral_that_has_not_converted_to_let(self):
        for fired in (False, True):
            with self.subTest(fired=fired):
                if self.c.lease:
                    self.c.release(self.c.lease.session)
                self.owner()
                rid = self.c.request_control(self.a, 'open orders')['request_id']
                await self.ctl.answer_request(rid, 'later')
                fill = asyncio.get_running_loop().create_future()
                self.ctl.owner_fill.inflight.add(fill)
                fill.add_done_callback(self.ctl.owner_fill.inflight.discard)
                try:
                    self.advance(DEFER_S if fired else DEFER_S - 1)
                    await self.settle()
                    self.c.cancel_idle()
                    self.advance(1)
                    if fired:
                        self.assertIsNotNone(self.c.resuming)
                        self.assertFalse(self.c.requests)
                    else:
                        self.assertIsNone(self.c.resuming)
                        self.assertEqual(self.c.requests[self.a.id].state, 'pending')
                finally:
                    fill.set_result(None)
                    await self.settle()
                self.assertEqual(self.c.mode, 'agents' if fired else 'owner')
                self.assertIs(self.c.lease.session if self.c.lease else None, self.a if fired else None)
                if not fired:
                    await self.ctl.resume('owner_ui')

    async def test_cancelled_accepted_resume_restores_the_request_without_a_second_card(self):
        for action in ('takeover', 'hold', 'stop'):
            with self.subTest(action=action):
                self.c.resume('reset')
                self.owner(visible=False)
                rid = self.c.request_control(self.a, 'open orders')['request_id']
                await self.settle()
                cards = len(self.cards())
                fill = asyncio.get_running_loop().create_future()
                self.ctl.owner_fill.inflight.add(fill)
                fill.add_done_callback(self.ctl.owner_fill.inflight.discard)
                answering = asyncio.create_task(self.ctl.answer_request(rid, 'let'))
                try:
                    await self.settle()
                    if action == 'hold':
                        self.c.hold_owner(True)
                    elif action == 'stop':
                        self.c.stop_agents('owner_ui')
                    else:
                        self.c.takeover('owner_ui')
                finally:
                    fill.set_result(None)
                    await asyncio.wait_for(answering, 1)
                await self.settle()
                self.assertIsNone(self.c.lease)
                self.assertEqual(self.c.find_request(rid).state, 'pending')
                self.assertEqual(len(self.cards()), cards)
                self.assertEqual(self.c.mode, 'stopped' if action == 'stop' else 'owner')

    async def test_deferred_resume_is_journaled_with_the_original_owner_answer_principal(self):
        for by in ('owner_ui', 'owner_telegram'):
            with self.subTest(by=by):
                if self.c.lease:
                    self.c.release(self.c.lease.session)
                self.owner()
                rid = self.c.request_control(self.a, 'open orders')['request_id']
                await self.ctl.answer_request(rid, 'later', by=by)
                before = len([r for r in self.ctl.journal.tail(100) if r.get('op') == 'control.resume'])
                self.advance(DEFER_S)
                await self.settle()
                resumes = [r for r in self.ctl.journal.tail(100) if r.get('op') == 'control.resume']
                self.assertEqual(len(resumes), before + 1)
                self.assertEqual({k: resumes[-1][k] for k in ('principal', 'detail', 'outcome', 'epoch')},
                                 {'principal': by, 'detail': 'request', 'outcome': 'ok', 'epoch': self.c.epoch})
                self.assertEqual(self.c.mode_by, 'owner_request', 'the status field keeps its existing meaning')
                self.assertIs(self.c.lease.session, self.a)

    async def test_stop_or_disconnect_while_resume_waits_never_grants_a_stale_request(self):
        for action in ('stop', 'disconnect'):
            with self.subTest(action):
                self.c.resume('reset')
                self.a.closed = False
                self.owner()
                rid = self.c.request_control(self.a, 'open orders')['request_id']
                inflight = asyncio.get_running_loop().create_future()
                self.ctl.owner_fill.inflight.add(inflight)
                inflight.add_done_callback(self.ctl.owner_fill.inflight.discard)
                answering = asyncio.create_task(self.ctl.answer_request(rid, 'let'))
                await self.settle()
                if action == 'stop':
                    self.c.stop_agents('owner_ui')
                else:
                    self.ctl.session_closed(self.a)
                inflight.set_result(None)
                await answering
                self.assertIsNone(self.c.lease)
                self.assertEqual(self.c.mode, 'stopped' if action == 'stop' else 'agents')

    async def test_simultaneous_inputs_have_one_holder_one_waiter_and_readable_refusal(self):
        results = await asyncio.gather(self.run_input(self.a), self.run_input(self.b), return_exceptions=True)
        self.assertEqual(sum(r == 'done' for r in results), 1)
        [refusal] = [r for r in results if isinstance(r, Refused)]
        self.assertEqual((refusal.code, refusal.details['place']), ('lease_held', 1))
        self.assertEqual(refusal.details['holder']['who'], who(self.a))
        self.assertEqual(refusal.details['holder']['purpose'], 'opening the order list')
        self.assertIn('number 1', str(refusal))
        self.assertIn(who(self.a), str(refusal))
        self.assertIn(refusal.details['holder']['since'], str(refusal))
        self.assertNotIn(self.a.label, str(refusal))
        self.assertEqual(refusal.details['holder']['session'], 'a')

    async def test_fifo_grants_wake_browser_wait_without_polling_and_reset_views(self):
        self.c.acquire(self.a, 'orders')
        self.c.request_control(self.b, 'forms')
        self.c.request_control(self.d, 'downloads')
        self.c.request_control(self.b, 'updated forms')
        self.assertEqual([w['session'] for w in self.c.waiting_state()], ['b', 'd'])
        self.b.page_epoch = self.b.desktop_epoch = self.c.epoch
        wait = asyncio.create_task(tools.wait(self.ctl, {'events': ['lease'], 'since': self.c.events.seq}))
        await asyncio.sleep(0)
        self.c.release(self.a)
        result = await asyncio.wait_for(wait, 1)
        self.assertEqual((result['events'][-1]['change'], result['events'][-1]['holder']['session']), ('granted', 'b'))
        self.assertIs(self.c.lease.session, self.b)
        self.assertEqual(self.c.activity()['who'], who(self.b))
        self.assertIsNone(self.b.page_epoch)
        self.assertIsNone(self.b.desktop_epoch)
        with self.assertRaises(Refused) as refused:
            await self.run_input(self.b, view='page')
        self.assertEqual(refused.exception.code, 'stale_view')
        old_epoch = self.c.epoch
        self.advance(GRANT_TTL)
        self.assertEqual(self.c.epoch, old_epoch)
        self.assertIs(self.c.lease.session, self.d)
        self.assertTrue(self.c.lease.granted)

    async def test_waiters_refresh_expire_and_disconnect_without_reordering(self):
        self.c.acquire(self.a, 'orders', 300)
        self.c.request_control(self.b, 'forms')
        self.advance(WAIT_TTL - 1)
        await self.tool(self.b, 'browser_status')
        self.c.request_control(self.d, 'downloads')
        self.advance(2)
        self.assertEqual([w['session'] for w in self.c.waiting_state()], ['b', 'd'])
        self.c.session_closed(self.b)
        self.assertEqual([w['session'] for w in self.c.waiting_state()], ['d'])
        self.advance(WAIT_TTL)
        self.assertFalse(self.c.waiting)

    async def test_fair_turn_finishes_current_input_and_renewals_do_not_restart_it(self):
        self.c.acquire(self.a, 'orders', 300)
        self.c.request_control(self.b, 'forms')
        self.clock.now += FAIR_TURN - 1
        self.c.refresh_waiter(self.b)
        self.c.renew(self.a, 300)
        entered, finish = asyncio.Event(), asyncio.Event()
        async def current():
            entered.set()
            await finish.wait()
        running = asyncio.create_task(self.run_input(self.a, fn=current))
        await entered.wait()
        self.advance(2)
        self.assertIs(self.c.lease.session, self.a)
        finish.set()
        await running
        self.assertIs(self.c.lease.session, self.b)
        passed = [e for e in self.c.events.items if e.get('change') == 'passed'][-1]
        self.assertEqual((passed['from']['who'], passed['to']['who']), (who(self.a), who(self.b)))
        notices = self.c.holder_notices(self.a)
        self.assertEqual(len(notices), 1)
        self.assertIn('your turn passed to ' + who(self.b), notices[0]['text'])
        self.assertIn('browser_request_control', notices[0]['text'])

    async def test_fair_turn_never_cuts_a_flow_or_attributed_download(self):
        for protected in ('flow', 'download'):
            with self.subTest(protected):
                if self.c.lease:
                    self.c.release(self.c.lease.session)
                self.c.acquire(self.a, 'orders', 300)
                if protected == 'flow':
                    flow = self.c.begin_flow(self.a, 'T1', 'sign in')
                else:
                    self.ctl._engine_event('event.download', {'guid': protected, 'state': 'in_progress'})
                self.c.request_control(self.b, 'forms')
                self.clock.now += FAIR_TURN + 1
                if protected == 'download':
                    self.c.transfer(protected, 'in_progress')
                self.c.refresh_waiter(self.b)
                self.c.tick()
                self.assertIs(self.c.lease.session, self.a)
                if protected == 'flow':
                    self.assertIs(self.c.flow, flow)
                    flow.end()
                else:
                    self.ctl._engine_event('event.download', {'guid': protected, 'state': 'completed'})
                self.c.tick()
                self.assertIs(self.c.lease.session, self.b)
                self.c.waiting.clear()

    async def test_download_activity_uses_the_amended_conservative_attribution(self):
        self.c.acquire(self.a, 'download reports')
        self.c.transfer('agent', 'in_progress')
        self.c.release(self.a)
        activity = self.c.activity()
        self.assertEqual((activity['kind'], activity['who'], activity['what']), ('transfer', who(self.a), 'download reports'))
        self.c.transfer('agent', 'completed')
        self.c.transfer('free', 'in_progress')
        self.assertEqual(self.c.activity()['who'], 'an agent')
        self.c.transfer('free', 'completed')
        self.owner()
        self.c.transfer('owner', 'in_progress')
        self.c.resume('owner_ui')
        self.c.transfer('owner', 'in_progress')
        self.assertIsNone(self.c.activity(), 'owner download progress after Resume is still owner-started')

    async def test_lost_download_end_expires_activity_and_the_idle_lease(self):
        self.c.acquire(self.a, 'download reports', 5)
        self.c.transfer('lost', 'in_progress')
        self.advance(29)
        self.assertIs(self.c.lease.session, self.a)
        self.assertEqual(self.c.activity()['kind'], 'transfer')
        self.advance(1)
        self.assertIsNone(self.c.lease)
        self.assertIsNone(self.c.activity())
        self.assertEqual(self.c.epoch_reason, 'lease_expired')
        self.c.transfer('anonymous', 'in_progress')
        self.clock.now += 30
        self.assertIsNone(self.c.activity(), 'the takeover gate expires transfers without waiting for the ticker')

    async def test_lost_download_end_releases_a_fair_turn_or_pending_release(self):
        for pending_release in (False, True):
            with self.subTest(pending_release=pending_release):
                self.c.acquire(self.a, 'download reports', 300)
                if not pending_release:
                    self.advance(FAIR_TURN - 1)
                entered, finish = asyncio.Event(), asyncio.Event()
                async def current():
                    entered.set()
                    await finish.wait()
                running = asyncio.create_task(self.run_input(self.a, fn=current))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    self.c.transfer('lost-' + str(pending_release), 'in_progress')
                    self.c.request_control(self.b, 'inspect forms')
                    if pending_release:
                        self.c.release(self.a)
                    finish.set()
                    await asyncio.wait_for(running, 1)
                    self.advance(29)
                    self.assertIs(self.c.lease.session, self.a)
                    epoch = self.c.epoch
                    self.advance(1)
                    self.assertIs(self.c.lease.session, self.b)
                    self.assertEqual(self.c.epoch, epoch)
                    self.c.release(self.b)
                finally:
                    finish.set()
                    await asyncio.wait_for(running, 1)

    async def test_transfer_progress_refreshes_the_bound_without_changing_its_attribution(self):
        self.c.acquire(self.a, 'download reports', 5)
        self.c.transfer('moving', 'in_progress')
        since = self.c.activity()['since']
        for _ in range(8):
            self.advance(29)
            self.c.transfer('moving', 'in_progress')
            self.assertIs(self.c.lease.session, self.a)
            self.assertEqual((self.c.activity()['who'], self.c.activity()['since']), (who(self.a), since))
        self.advance(30)
        self.assertIsNone(self.c.lease)
        self.assertIsNone(self.c.activity())

    async def test_transfer_activity_is_dropped_on_owner_and_engine_epochs_and_disconnect(self):
        for reason in ('takeover', 'stop', 'resume', 'controller_start', 'engine_reconnect'):
            with self.subTest(reason=reason):
                self.c.transfer(reason, 'in_progress')
                self.assertEqual(self.c.activity()['kind'], 'transfer')
                self.c.advance(reason)
                self.assertIsNone(self.c.activity())
                self.assertFalse(self.c.transfers)
        self.c.transfer('disconnect', 'in_progress')
        await self.ctl._disconnected(1, 1)
        self.assertIsNone(self.c.activity())
        self.assertIn('disconnect', self.c.transfer_seen, 'the browser keeps its downloads across an engine restart')
        self.c.acquire(self.a, 'download reports')
        self.c.transfer('takeover', 'in_progress')
        self.c.takeover('owner_ui')
        self.c.resume('owner_ui')
        self.assertIsNone(self.c.activity())

    async def test_an_owner_download_stays_owner_started_across_an_engine_restart(self):
        """Boundary review 2 N1: Chromium keeps reporting a download the owner began after the engine reconnects; it must
        not become the lease holder's transfer (contract A1)."""
        self.owner()
        self.c.transfer('owner-file', 'in_progress')          # begun under owner control
        self.c.resume('owner_ui')
        self.c.acquire(self.a, 'orders')
        await self.ctl._disconnected(1, 1)                       # a hung agent call or a crash restarts the engine
        self.c.advance('engine_reconnect')
        self.c.acquire(self.a, 'orders')
        self.c.transfer('owner-file', 'in_progress')          # re-reported by the browser after the reconnect
        self.assertFalse(self.c.transfers, 'an owner download never becomes an agent transfer')
        self.assertEqual(self.c.activity()['kind'], 'lease')
        self.assertFalse(self.c.transferring(self.a))
        self.c.transfer('agent-file', 'in_progress')           # a new download begun in agent mode is still attributed
        self.assertTrue(self.c.transferring(self.a))

    async def test_finished_download_guids_are_forgotten_and_unfinished_history_is_bounded(self):
        for i in range(1025):
            self.c.transfer(str(i), 'in_progress')
            self.c.transfer(str(i), 'completed' if i % 2 else 'canceled')
        self.assertFalse(self.c.transfer_seen)
        self.assertFalse(self.c.transfers)
        self.owner()
        for i in range(1025):
            self.c.transfer(str(i), 'in_progress')
        self.assertLessEqual(len(self.c.transfer_seen), 1024)
        self.assertFalse(self.c.transfers, 'owner downloads are never attributed to an agent')
        self.c.resume('owner_ui')
        self.c.transfer('1024', 'in_progress')
        self.assertIsNone(self.c.activity(), 'remembered owner progress remains owner-started after Resume')

    async def test_epoch_reasons_clear_waiters_but_lease_expiry_preserves_fifo(self):
        for reason in ('takeover', 'resume', 'stop', 'controller_start'):
            self.c.acquire(self.a, 'orders')
            self.c.request_control(self.b, 'forms')
            self.c.advance(reason)
            self.assertFalse(self.c.waiting, reason)
            self.c.release(self.a)
        self.c.acquire(self.a, 'orders', 5)
        self.c.request_control(self.b, 'forms')
        self.c.request_control(self.d, 'downloads')
        self.advance(6)
        self.assertIs(self.c.lease.session, self.b)
        self.assertEqual([w['session'] for w in self.c.waiting_state()], ['d'])
        self.assertEqual(self.c.epoch_reason, 'lease_expired')

    async def test_holder_notice_once_per_new_waiter_on_any_next_tool_result(self):
        self.c.acquire(self.a, 'orders')
        self.c.request_control(self.b, 'inspect forms')
        self.c.request_control(self.b, 'inspect forms')
        result = await self.tool(self.a, 'browser_status')
        self.assertEqual(len(result['content']), 2)
        self.assertIn(who(self.b) + ' is waiting', result['content'][1]['text'])
        self.assertIn('inspect forms', result['content'][1]['text'])
        self.assertEqual(len((await self.tool(self.a, 'browser_guide'))['content']), 1)
        self.c.request_control(self.d, 'check downloads')
        self.assertEqual(len((await self.tool(self.a, 'browser_guide'))['content']), 2)

    async def test_fair_pass_invalidates_both_holders_views_including_reads_already_started(self):
        self.c.acquire(self.a, 'orders', 300)
        self.clock.now += FAIR_TURN
        self.a.page_epoch = self.a.desktop_epoch = self.a.dialog_epoch = self.a.chooser_epoch = self.c.epoch
        self.b.page_epoch = self.b.desktop_epoch = self.c.epoch
        generations = self.a.view_generation, self.b.view_generation
        self.c.request_control(self.b, 'forms')
        self.c.tick()
        self.assertIs(self.c.lease.session, self.b)
        self.assertIsNone(self.b.page_epoch)
        self.assertIsNone(self.b.desktop_epoch)
        self.c.release(self.b)
        for view in ('page', 'desktop', 'dialog', 'chooser'):
            with self.subTest(view=view):
                self.c.observed(self.a, view, self.c.epoch, generations[0])
                with self.assertRaises(Refused) as refused:
                    await self.run_input(self.a, view=view)
                self.assertEqual(refused.exception.code, 'stale_view')
        self.c.observed(self.a, 'desktop', self.c.epoch, self.a.view_generation)
        await self.run_input(self.a, view='desktop')

    async def test_holder_notices_follow_a_fair_pass_and_name_existing_waiters_once(self):
        self.c.acquire(self.a, 'orders', 300)
        self.clock.now += FAIR_TURN - 1
        self.c.request_control(self.b, 'inspect forms')
        self.c.request_control(self.d, 'check downloads')
        self.advance(1)
        previous = await self.tool(self.a, 'browser_status')
        self.assertEqual(len(previous['content']), 2)
        self.assertIn('your turn passed to ' + who(self.b), previous['content'][1]['text'])
        self.assertNotIn('Release it', previous['content'][1]['text'])
        current = await self.tool(self.b, 'browser_guide')
        self.assertEqual(len(current['content']), 2)
        self.assertIn(who(self.d) + ' is waiting', current['content'][1]['text'])
        self.assertEqual(len((await self.tool(self.b, 'browser_guide'))['content']), 1)

    async def test_purpose_validation_and_latest_purpose_for_auto_leases(self):
        for purpose in ('', ' ', 'bad\nline', 'bad\u202eline', 1, 'x' * 121):
            result = await self.tool(self.a, 'browser_request_control', {'purpose': purpose})
            self.assertEqual(payload(result)['refused'], 'invalid')
            self.assertIsNone(self.c.lease)
        await self.tool(self.a, 'browser_lease', {'action': 'acquire', 'purpose': 'inspect orders'})
        self.c.release(self.a)
        await self.run_input(self.a, 'browser_navigate')
        self.assertEqual(self.c.lease.purpose, 'inspect orders')
        self.assertIn('browser_request_control', policy.CE_TOOL_NAMES)

    async def test_unsendable_control_purposes_are_refused_before_any_request_or_card(self):
        import ce_telegram_relay as relay
        self.owner(visible=False)
        for purpose in ('log in 👩\u200d💻 for T7', 'log\u200bin', 'log\u2028in', '\ufefflog in',
                        'log\u200cin', 'log\u2029in'):
            with self.subTest(purpose=purpose):
                with self.assertRaises(relay._Bad):
                    relay._label(purpose, 120)
                result = await self.tool(self.a, 'browser_request_control', {'purpose': purpose})
                self.assertEqual(payload(result)['refused'], 'invalid')
                self.assertFalse(self.c.requests)
                with self.assertRaises(auth.AuthRefused) as refused:
                    await self.ctl.auth.register(kind='control', session=self.a, agent_label=who(self.a),
                                                 purpose_label=purpose)
                self.assertEqual(refused.exception.code, 'invalid')
        await self.settle()
        self.assertEqual(self.cards(), [])

    async def test_identity_and_fallback_who_are_sendable_by_the_strict_relay_rule(self):
        import ce_telegram_relay as relay
        for ch in ('\u200b', '\u200c', '\u200d', '\u2028', '\u2029', '\ufeff'):
            with self.subTest(ch=ch):
                identity = sanitize_identity({'role': 'Analyst' + ch, 'task': 'Orders' + ch,
                                              'project': 'shop' + ch, 'worktree': 'Orders' + ch})
                self.a.identity = identity
                self.assertNotIn(ch, who(self.a))
                self.assertEqual(relay._label(who(self.a), 120), who(self.a))
                self.a.identity = {}
                self.a.cwd = '/work/orders' + ch
                shown = who(self.a)
                self.assertEqual(relay._label(shown, 120), shown)
                with self.assertRaises(auth.AuthRefused):
                    await self.ctl.auth.register(kind='control', session=self.a, agent_label='Analyst' + ch,
                                                 purpose_label='inspect orders')

    async def test_activity_after_input_uses_ten_second_monotonic_window(self):
        await self.run_input(self.a)
        self.c.release(self.a)
        self.advance(ACTIVE_INPUT_S - 1)
        self.assertEqual(self.c.activity()['kind'], 'input')
        self.advance(2)
        self.assertIsNone(self.c.activity())

    async def test_paging_session_releases_activity_immediately_and_bounds_abandoned_or_stalled_reads(self):
        paging = Session('fixture-paging', P('controller'), identity={'role': 'Page reader'},
                         recent_input_window=False, max_busy_s=90.0)
        in_flight = asyncio.Event()
        finish = asyncio.Event()

        async def work():
            in_flight.set()
            await finish.wait()

        self.c.acquire(paging, 'Read the selected page', 30.0)
        task = asyncio.create_task(self.c.run_input(paging, 'Read the selected page', work,
                                                    arrival=self.c.epoch, required_lease=self.c.lease))
        await in_flight.wait()
        self.assertEqual(self.c.activity()['session'], 'fixture-paging')
        self.assertEqual(self.c.activity()['kind'], 'input')
        finish.set()
        await task
        self.c.release(paging)
        self.assertIsNone(self.c.lease)
        self.assertIsNone(self.c.activity())

        # An abandoned idle paging lease expires at its bounded TTL and clears activity.
        self.c.acquire(paging, 'Read a page', 30.0)
        self.advance(29)
        self.assertIsNotNone(self.c.state()['lease'])
        self.advance(1)
        state = self.c.state()
        self.assertIsNone(state['lease'])
        self.assertIsNone(state['activity'])

        # A stalled busy paging read expires at max_busy_s, advancing epoch so late unwinding stays fenced.
        stuck_in = asyncio.Event()
        release_stuck = asyncio.Event()

        async def stalled():
            stuck_in.set()
            await release_stuck.wait()

        self.c.acquire(paging, 'Read the selected page', 30.0)
        lease = self.c.lease
        epoch_before = self.c.epoch
        stuck_task = asyncio.create_task(self.c.run_input(paging, 'Read the selected page', stalled,
                                                          arrival=epoch_before, required_lease=lease))
        await stuck_in.wait()
        self.advance(89)
        self.assertEqual(self.c.state()['activity']['session'], 'fixture-paging')
        self.advance(1)
        # Cancellation is requested and epoch advances, while activity stays visible until settlement.
        cancelling = self.c.state()
        self.assertEqual(cancelling['activity']['session'], 'fixture-paging')
        self.assertGreater(self.c.epoch, epoch_before)
        with self.assertRaises(asyncio.CancelledError):
            await stuck_task
        self.assertFalse(self.c.lock.locked())
        self.assertEqual(lease.busy, 0)
        settled = self.c.state()
        self.assertIsNone(settled['lease'])
        self.assertIsNone(settled['activity'])

        # Ordinary agent sessions keep their full guard (no max_busy_s expiry while busy).
        agent_in = asyncio.Event()
        agent_done = asyncio.Event()

        async def agent_work():
            agent_in.set()
            await agent_done.wait()

        self.c.acquire(self.a, 'Real agent work')
        agent_task = asyncio.create_task(self.c.run_input(self.a, 'Real agent work', agent_work,
                                                          arrival=self.c.epoch, required_lease=self.c.lease))
        await agent_in.wait()
        self.advance(120)
        self.assertEqual(self.c.state()['activity']['session'], self.a.id)
        agent_done.set()
        await agent_task
        self.c.release(self.a)
        self.assertEqual(self.c.activity()['kind'], 'input')

        # a2.5: a recent_input_window=False read (e.g. page-search) preserves a prior settled
        # non-passive agent's recent-input window while it remains valid.
        search = Session('page-search', P('controller'), identity={'role': 'Search adapter'},
                         recent_input_window=False, max_busy_s=90.0)
        self.c.acquire(search, 'Search the page')
        await self.c.run_input(search, 'Search the page', lambda: asyncio.sleep(0),
                               arrival=self.c.epoch, required_lease=self.c.lease)
        self.c.release(search)
        self.assertEqual(self.c.activity()['session'], self.a.id)
        self.assertEqual(self.c.activity()['kind'], 'input')
        self.advance(ACTIVE_INPUT_S)
        self.assertIsNone(self.c.activity())

    async def test_stalled_paging_task_and_blocked_engine_drain_settle_for_restart(self):
        import ce_release
        from ce_browser_ctl.engine import EngineProcess

        # 1. Blocked EngineProcess stdin.drain() is bounded by timeout and cleans up pending.
        drain_stuck = asyncio.Event()

        class StuckStdin:
            def is_closing(self):
                return False

            def write(self, data):
                pass

            async def drain(self):
                await drain_stuck.wait()

        ep = EngineProcess(None, None, lambda *a: None)
        ep.proc = types.SimpleNamespace(stdin=StuckStdin())
        with self.assertRaises(TimeoutError):
            await ep.call('cdp.send', {'method': 'Page.getFrameTree'}, timeout=0.05)
        self.assertEqual(ep.pending, {})

        # 2. A stalled tracked paging task holding Control.lock (including during shielded cleanup)
        #    keeps lease/activity visible while cleanup is still blocked, then releases Control.lock,
        #    lease, activity, and the tracked read once cancellation settles.
        paging = Session('fixture-paging', P('controller'), identity={'role': 'Page reader'},
                         recent_input_window=False, max_busy_s=90.0)
        tracked = {'task': None}
        entered = asyncio.Event()
        cleanup_entered = asyncio.Event()
        cleanup_done = asyncio.Event()

        async def stalled_with_shielded_cleanup():
            entered.set()
            try:
                await drain_stuck.wait()
            except asyncio.CancelledError:
                cleanup_entered.set()
                await cleanup_done.wait()
                raise

        async def tracked_page_read():
            try:
                self.c.acquire(paging, 'Read a page', 30.0)
                await self.c.run_input(
                    paging, 'Read a page',
                    stalled_with_shielded_cleanup,
                    arrival=self.c.epoch, required_lease=self.c.lease,
                )
            finally:
                if tracked['task'] is asyncio.current_task():
                    tracked['task'] = None
                self.c.release(paging)

        tracked['task'] = asyncio.create_task(tracked_page_read())
        await entered.wait()
        self.assertTrue(self.c.lock.locked())

        def status_snapshot():
            return {
                'source': 'socket',
                'controller': {'pid': 101},
                'control': self.c.state(),
                'auth_waits': [],
                'downloads': {'in_progress': 0},
                'sessions': [],
                'logins': [],
            }

        self.advance(89)
        self.assertIsNotNone(ce_release._controller_status_deferral(status_snapshot()))
        self.advance(1)
        self.c.tick()
        await asyncio.wait_for(cleanup_entered.wait(), 1)
        # Repeated status reads while shielded cleanup is still blocked must keep reporting activity and hold.
        for _ in range(2):
            mid = status_snapshot()
            self.assertEqual(mid['control']['activity']['session'], 'fixture-paging')
            self.assertIsNotNone(mid['control']['lease'])
            self.assertTrue(self.c.lock.locked())
            self.assertIsNotNone(ce_release._controller_status_deferral(mid))
        cleanup_done.set()
        with self.assertRaises(asyncio.CancelledError):
            await tracked['task']
        self.assertIsNone(tracked['task'])
        self.assertFalse(self.c.lock.locked())
        snap = status_snapshot()
        self.assertIsNone(snap['control']['lease'])
        self.assertIsNone(snap['control']['activity'])
        self.assertIsNone(ce_release._controller_status_deferral(snap))

    async def test_auth_control_shape_and_no_tab_check_preserve_code_and_human_validation(self):
        self.ctl.auth.observe = lambda target: self.fail('control consulted a tab')
        wait = await self.ctl.auth.register(kind='control', session=self.a, agent_label=who(self.a),
                                           purpose_label='inspect forms')
        doc = {'v': 1, 'op': 'auth.deliver', 'request_id': wait.request_id, 'kind': 'control',
               'value': None, 'decision': 'defer', 'update_id': 3}
        for bad in (dict(doc, value='anything'), dict(doc, decision='yes'), dict(doc, extra=True)):
            self.assertEqual((await self.ctl.auth.deliver(bad))['code'], 'invalid')
        self.assertEqual(await self.ctl.auth.deliver(doc), {'ok': True})
        self.assertEqual(wait.take().decision, 'defer')
        for kind in ('human', 'code'):
            self.assertEqual((await self.ctl.auth.deliver(dict(doc, kind=kind)))['code'], 'invalid')

    async def test_hello_identity_is_sanitized_and_raw_diagnostics_are_retained(self):
        async def empty():
            return b''
        async def drained():
            pass
        output = []
        reader = types.SimpleNamespace(readline=empty, _limit=1)
        writer = types.SimpleNamespace(write=output.append, drain=drained)
        peer = types.SimpleNamespace(check=lambda: None)
        await self.ctl._mcp_session(self.a, peer, {'hints': {
            'agent': 'codex', 'orca_terminal': 'term_private', 'cwd': '/work/orders',
            'identity': {'role': 'Coordinator\n\u202e', 'task': 'Browser viewer', 'issue': True,
                         'project': ['wrong'], 'source': 'orca', 'authority': 'owner'}}}, reader, writer)
        self.assertEqual(self.a.identity, {'role': 'Coordinator', 'task': 'Browser viewer', 'source': 'orca'})
        self.assertEqual(self.a.describe()['who'], 'Coordinator · Browser viewer')
        self.assertEqual(self.a.label, 'codex term_private')
        self.assertEqual(self.a.cwd, '/work/orders')
        self.assertEqual(json.loads(output[0])['session'], 'a')

    async def test_agent_cannot_forge_a_relay_control_answer(self):
        self.owner(visible=False)
        rid = self.c.request_control(self.a, 'open orders')['request_id']
        await self.settle()
        doc = {'v': 1, 'op': 'auth.deliver', 'request_id': rid, 'kind': 'control',
               'value': None, 'decision': 'approve', 'update_id': 42}
        self.a.identity = {'role': 'owner', 'task': 'forged display label'}
        peer = types.SimpleNamespace(check=lambda: None)
        self.assertEqual((await self.ctl.plain(self.a, peer, doc))['code'], 'not_allowed')
        self.assertEqual(self.c.mode, 'owner')
        relay = self.session('relay', kind='relay')
        self.assertTrue((await self.ctl.plain(relay, peer, doc))['ok'])
        await self.settle()
        self.assertEqual(self.c.mode, 'agents')

    async def test_slow_relay_receipt_cannot_resurrect_a_viewer_answered_request(self):
        sent, receipt = asyncio.Event(), asyncio.Event()
        async def slow(payload):
            self.relay.requests.append(payload)
            if payload['op'] == 'auth.request':
                sent.set()
                await receipt.wait()
            return {'ok': True, 'message_id': 77}
        self.relay.request = slow
        self.owner(visible=False)
        rid = self.c.request_control(self.a, 'open orders')['request_id']
        await sent.wait()
        await self.ctl.answer_request(rid, 'let')
        self.assertEqual(self.c.mode, 'agents')
        self.assertIs(self.c.lease.session, self.a)
        receipt.set()
        await self.settle()
        self.assertEqual(len(self.cards()), 1)
        self.assertFalse(self.c.requests)
        self.assertEqual(self.ctl.auth.waits[rid].state, 'cancelled')
        self.assertIn({'v': 1, 'op': 'auth.cancel', 'request_id': rid, 'reason': 'answered'}, self.relay.requests)

    async def test_fair_turn_after_long_download_passes_without_an_idle_expiry_epoch(self):
        self.c.acquire(self.a, 'download reports')
        self.c.transfer('g1', 'in_progress')
        self.c.request_control(self.b, 'inspect forms')
        self.clock.now += FAIR_TURN + 1
        self.c.transfer('g1', 'in_progress')
        self.c.refresh_waiter(self.b)
        self.c.tick()
        self.assertIs(self.c.lease.session, self.a)
        epoch = self.c.epoch
        self.c.transfer('g1', 'completed')
        self.c.tick()
        self.assertIs(self.c.lease.session, self.b)
        self.assertEqual(self.c.epoch, epoch)
        self.assertIn('passed', [e.get('change') for e in self.c.events.items])

    async def test_disconnection_does_not_grant_an_already_expired_waiter(self):
        self.c.acquire(self.a, 'orders', 300)
        self.c.request_control(self.b, 'forms')
        self.clock.now += WAIT_TTL + 1
        self.c.session_closed(self.a)
        self.assertIsNone(self.c.lease)
        self.assertFalse(self.c.waiting)

    async def test_existing_credential_label_validation_and_lease_purpose_limits_stay(self):
        for kind in ('code', 'human'):
            wait = await self.ctl.auth.register(kind=kind, session=self.a, account='A1', task_label=' ',
                                               service_label=' ', account_label=' ', target_id='T1', loader_id='L1',
                                               **({'factor': 'other'} if kind == 'human' else {}))
            self.assertEqual(wait.state, 'pending')
            self.ctl.auth.cancel(wait.request_id, 'test ended')
        result = payload(await self.tool(self.a, 'browser_lease', {'action': 'acquire', 'purpose': 'x' * 121}))
        self.assertEqual(result['lease']['purpose'], 'x' * 120)

    async def test_internal_checks_and_flow_retries_never_join_but_actual_input_does(self):
        flow = self.c.begin_flow(self.a, 'T1', 'sign in')
        for probe in (lambda: self.c.check(self.b, mutating=True), lambda: self.c.begin_flow(self.b, 'T2')):
            with self.assertRaises(Refused) as refused:
                probe()
            self.assertEqual(refused.exception.code, 'credential_flow')
            self.assertFalse(self.c.waiting)
        with self.assertRaises(Refused) as refused:
            await self.run_input(self.b, 'inspect forms')
        self.assertEqual(refused.exception.details['place'], 1)
        self.assertIs(self.c.flow, flow)

    async def test_read_started_before_a_grant_cannot_refresh_the_new_holders_view(self):
        self.c.acquire(self.a, 'orders')
        self.c.request_control(self.b, 'forms')
        old_generation = self.b.view_generation
        self.c.release(self.a)
        self.c.observed(self.b, 'page', self.c.epoch, old_generation)
        with self.assertRaises(Refused) as refused:
            await self.run_input(self.b, view='page')
        self.assertEqual(refused.exception.code, 'stale_view')
        self.c.observed(self.b, 'page', self.c.epoch, self.b.view_generation)
        await self.run_input(self.b, view='page')
        self.assertFalse(self.c.lease.granted)


class IdentityTests(unittest.TestCase):
    def test_who_format_table_raw_fields_and_120_character_formatter(self):
        for kind, identity, cwd, expected in (
                ('orca_agent', {'role': 'Coordinator', 'task': 'Browser viewer', 'project': 'os', 'issue': 192},
                 '', 'Coordinator · Browser viewer (os #192)'),
                ('orca_agent', {'task': 'Orders', 'issue': 10}, '', 'Orders (#10)'),
                ('orca_agent', {'role': 'Analyst', 'project': 'shop'}, '', 'Analyst (shop)'),
                ('orca_agent', {'worktree': 'Order list'}, '', 'an agent in Order list'),
                ('orca_agent', {}, '/home/j3w1/worktrees/shop/orders', 'an agent in orders'),
                ('hermes', {'role': 'fake'}, '', 'OM Hermes'),
                ('owner', {}, '', 'you (terminal)'),
                ('coding_worker', {}, '/work/forms', 'a coding worker in forms')):
            with self.subTest(kind=kind, identity=identity):
                session = Session('s123', P(kind), 'raw term_private', identity=sanitize_identity(identity), cwd=cwd)
                self.assertEqual(who(session), expected)
                self.assertEqual(session.describe()['who'], expected)
                self.assertEqual(session.describe()['label'], 'raw term_private')
                self.assertEqual(session.describe()['session'], 's123')
        identity = sanitize_identity({'role': 'R' * 40, 'task': 'T' * 80, 'project': 'P' * 60, 'issue': 192})
        shown = who(Session('s', P('orca_agent'), identity=identity))
        self.assertLessEqual(len(shown), 120)
        self.assertIn('...', shown)
        self.assertTrue(shown.endswith('(' + 'P' * 60 + ' #192)'))

    def test_identity_sanitizes_controls_bidi_types_limits_and_unknown_fields(self):
        identity = sanitize_identity({'role': 'Analyst\n\u202e role', 'task': 'T' * 90, 'project': 'P' * 80,
                                      'worktree': ['wrong'], 'issue': True, 'source': 'orca', 'authority': 'owner'})
        self.assertEqual(identity, {'role': 'Analyst role', 'task': 'T' * 80, 'project': 'P' * 60, 'source': 'orca'})
        self.assertEqual(sanitize_identity(None), {})
        for issue in (0, -1, '192', 1.0, False):
            self.assertNotIn('issue', sanitize_identity({'issue': issue}))

    def test_identity_notifications_are_sanitized_and_limited_to_twenty_per_minute(self):
        clock = Clock()
        session = Session('s', P('orca_agent'))
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(uploads=pathlib.Path('/unused')),
                                    control=types.SimpleNamespace(clock=clock))
        conn = mcp.McpConnection(ctl, session, None, None, None)
        for i in range(21):
            conn._notification({'method': 'notifications/ce_browser/identity',
                                'params': {'identity': {'task': 'Task ' + str(i) + '\u202e'}}})
        self.assertEqual(session.identity, {'task': 'Task 19'})
        clock.now += 60
        conn._notification({'method': 'notifications/ce_browser/identity', 'params': {'identity': {'role': 'Analyst'}}})
        self.assertEqual(session.identity, {'role': 'Analyst'})
        conn._notification({'method': 'notifications/unknown', 'params': {'identity': {'role': 'forged'}}})
        self.assertEqual(session.identity, {'role': 'Analyst'})


if __name__ == '__main__':
    unittest.main()
