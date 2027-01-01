"""PES #162, mocked: presence time, controller cleanup, authenticated socket reports and first-input ordering.

No live display, owner device, vault or service is touched. Password observations are booleans, never values.
"""
import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
import pathlib
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import om_ws
from om_browser_ctl.control import Control, Refused, OWNER_IDLE, PASSWORD_AWAY, VIEWER_SILENT
from test_browser_controller import Clock, P, Session, payload, refusal
from om_browser_ctl.auth import AuthRefused
from om_browser_ctl.facade import UiFacade
from om_browser_ctl.fold import FoldPhone
from om_browser_ctl.phone import Phone
from om_browser_ctl.server import Controller
from test_browser_facade import Base
import test_browser_ui as U


class PresenceClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.c = Control(pathlib.Path(self.tmp.name) / 'control.json', clock=self.clock)
        self.v = self.c.viewer_open()
        self.report()
        self.c.takeover('owner_ui')

    def report(self, event='heartbeat', *, viewer=None, visible=True, focused=True):
        self.c.viewer_report(viewer or self.v, event, visible, focused)

    def advance(self, seconds, *, heartbeat=False):
        for _ in range(seconds):
            self.clock.now += 1
            if heartbeat:
                self.report()
            self.c.tick()

    def away(self, reason):
        if reason == 'closed':
            self.c.viewer_close(self.v)
        else:
            self.report(reason, visible=reason != 'hidden', focused=False)
        self.c.absence['password'] = False

    def test_every_absence_grace_and_return_cancel(self):
        for reason, grace in [('closed', 10), ('hidden', 3), ('blurred', 3)]:
            with self.subTest(reason=reason):
                self.away(reason)
                # A hidden/blurred browser keeps its heartbeat; it must not reset its absence timer.
                for i in range(grace - 1):
                    self.clock.now += 1
                    if reason != 'closed':
                        self.report(visible=reason != 'hidden', focused=False)
                    self.c.tick()
                self.assertIsNone(self.c.release_due())
                self.clock.now += 1
                self.assertEqual(self.c.release_due(), reason)
                if self.v not in self.c.viewers:
                    self.v = self.c.viewer_open()
                self.report('focus')
                self.assertIsNone(self.c.release_due())
                self.assertIsNone(self.c.absence)
                self.assertEqual(self.c.presence_state()['release_in_s'], OWNER_IDLE)

    def test_two_viewers_aggregate_focus_and_expire_only_the_silent_one(self):
        other = self.c.viewer_open()
        self.report(viewer=other)
        self.report('blur', focused=False)
        self.assertTrue(self.c.presence_state()['present'])
        self.advance(VIEWER_SILENT, heartbeat=True)
        self.assertEqual(self.c.presence_state()['viewers'], 1)
        self.assertNotIn(other, self.c.viewers)
        self.assertTrue(self.c.presence_state()['present'])
        self.advance(VIEWER_SILENT)
        self.assertEqual(self.c.presence_state()['viewers'], 0)
        self.c.absence['password'] = False
        self.advance(9)
        self.assertIsNone(self.c.release_due())
        self.advance(1)
        self.assertEqual(self.c.release_due(), 'closed')
        with self.assertRaises(Refused):
            self.report()                       # an expired connection cannot silently resurrect itself

    def test_hidden_and_blurred_viewers_do_not_mask_each_others_absence(self):
        other = self.c.viewer_open()
        self.report(viewer=other, visible=False, focused=False)
        self.report('blur', focused=False)
        self.assertEqual(self.c.presence_state()['release_reason'], 'blurred')
        self.c.viewer_close(self.v)
        self.assertEqual(self.c.presence_state()['release_reason'], 'hidden')
        self.c.viewer_close(other)
        self.assertEqual(self.c.presence_state()['release_reason'], 'closed')

    def test_close_during_hidden_grace_does_not_backdate_or_extend_handoff(self):
        self.away('hidden')
        self.advance(1)
        self.c.viewer_close(self.v)
        self.assertEqual(self.c.presence_state()['release_in_s'], 2, 'close cannot extend the 3-second deadline')
        self.advance(1)
        self.assertIsNone(self.c.release_due())
        self.advance(1)
        self.assertEqual(self.c.release_due(), 'hidden')
        self.v = self.c.viewer_open()
        self.report('focus')
        self.away('closed')
        self.advance(1)
        self.v = self.c.viewer_open()
        self.report('blur', focused=False)
        self.assertEqual(self.c.presence_state()['release_in_s'], 9, 'a background reconnect cannot restart grace')

    def test_idle_countdown_one_tap_cancel_and_real_input_only(self):
        self.advance(270, heartbeat=True)
        self.assertEqual(self.c.presence_state()['idle_countdown'], 30)
        epoch = self.c.epoch
        self.c.cancel_idle()
        self.assertEqual(self.c.epoch, epoch)
        self.assertIsNone(self.c.presence_state()['idle_countdown'])
        self.advance(299, heartbeat=True)
        self.report('input')
        self.advance(299, heartbeat=True)
        self.assertIsNone(self.c.release_due())
        self.advance(1, heartbeat=True)
        self.assertEqual(self.c.release_due(), 'idle')

    def test_stop_and_hold_are_sticky_unpin_restarts_grace_and_resume_clears_hold(self):
        self.c.hold_owner(True)
        self.c.viewer_close(self.v)
        self.advance(1000)
        self.assertIsNone(self.c.release_due())
        self.c.hold_owner(False)
        self.c.absence['password'] = False
        self.advance(10)
        self.assertEqual(self.c.release_due(), 'closed')
        self.c.hold_owner(True)
        self.c.stop_agents('owner_ui')
        epoch = self.c.epoch
        self.c.takeover('gesture')
        self.advance(1000)
        self.assertEqual((self.c.mode, self.c.epoch), ('stopped', epoch))
        self.assertIsNone(self.c.release_due())
        self.c.resume('owner_ui')
        self.assertFalse(self.c.owner_held)
        self.assertEqual(self.c.presence_state()['last_reason'], 'button')

    def test_password_grace_is_bounded_across_absence_reason_changes(self):
        self.away('hidden')
        self.c.absence['password'] = True
        self.advance(19)
        # This viewer went silent; the absence continues, with the original 120-second password deadline.
        self.assertEqual(self.c.presence_state()['release_in_s'], PASSWORD_AWAY - 19)
        self.advance(100)
        self.assertIsNone(self.c.release_due())
        self.advance(1)
        self.assertEqual(self.c.release_due(), 'closed')
        self.v = self.c.viewer_open()
        self.report('focus')
        self.assertFalse(self.c.presence_state()['password_grace'])


class ControllerPresenceTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock()
        self.ctl.control.clock = self.clock
        self.v = await self.f.viewer_open()
        await self.f.viewer_report(self.v, 'hello', True, True)

    async def absent(self, *, typed=False, reason='closed', **conf):
        self.h.set_conf(loaders=self.loaders, typed={'T1': typed}, **conf)
        await self.f.takeover()
        if reason == 'closed':
            await self.f.viewer_close(self.v)
        else:
            await self.f.viewer_report(self.v, 'visibility', reason != 'hidden', False)
        episode = self.ctl.control.absence
        await self.ctl._password_in_progress(episode)
        return episode

    async def test_closed_hidden_blurred_and_idle_all_use_full_resume_epoch_and_clipboard_cleanup(self):
        for reason, seconds in [('closed', 10), ('hidden', 3), ('blurred', 3), ('idle', 300)]:
            with self.subTest(reason=reason):
                await self.f.viewer_close(self.v)
                self.v = await self.f.viewer_open()
                await self.f.viewer_report(self.v, 'hello', True, True)
                if reason == 'idle':
                    await self.f.takeover()
                else:
                    await self.absent(reason=reason)
                before = len(self.h.calls('page.clear_passwords'))
                epoch = self.ctl.control.epoch
                self.clock.now += seconds
                if reason in ('hidden', 'blurred'):
                    self.ctl.control.viewers[self.v]['seen'] = self.clock.now
                elif reason == 'idle':
                    self.ctl.control.viewers[self.v]['seen'] = self.clock.now
                    await self.f.viewer_report(self.v, 'heartbeat', True, True)
                self.ctl.check_presence()
                await self.h.until(lambda: self.ctl.control.mode == 'agents')
                await self.h.until(lambda: not self.ctl.control.pending)
                self.assertEqual(len(self.h.calls('page.clear_passwords')), before)
                self.assertEqual(self.ctl.control.epoch, epoch + 1)
                self.assertEqual(self.ctl.control.presence_state()['last_reason'], reason)
                self.assertTrue(any('xclip' in call[0][0] for call in self.h.desktop.calls))
                await self.f.viewer_close(self.v)

    async def test_typed_and_filled_password_absence_gets_120_seconds_then_releases_without_emptying(self):
        for source in ('typed', 'filled'):
            with self.subTest(source=source):
                await self.f.viewer_close(self.v)
                self.v = await self.f.viewer_open()
                await self.f.viewer_report(self.v, 'hello', True, True)
                episode = await self.absent(typed=True)
                self.assertTrue(episode['password'])
                self.clock.now += 119
                self.ctl.check_presence()
                await asyncio.sleep(0)
                self.assertEqual(self.ctl.control.mode, 'owner')
                self.clock.now += 1
                self.ctl.check_presence()
                await self.h.until(lambda: self.ctl.control.mode == 'agents')
                self.ctl.control.check(Session('a', P('orca_agent')), mutating=False, reads_page=True)
                self.assertFalse(self.h.calls('page.clear_passwords'))

    async def test_unknown_password_observation_keeps_full_presence_grace(self):
        episode = await self.absent(typed='fail', clear={'T1': 'fail'})
        self.assertTrue(episode['password'])
        self.clock.now += PASSWORD_AWAY
        self.ctl.check_presence()
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        self.assertFalse(self.h.calls('page.clear_passwords'))

    async def test_return_hold_stop_and_idle_cancel_invalidate_queued_automatic_resume(self):
        for action in ('return', 'hold', 'stop', 'idle_cancel'):
            with self.subTest(action=action):
                await self.f.viewer_close(self.v)
                self.v = await self.f.viewer_open()
                await self.f.viewer_report(self.v, 'hello', True, True)
                if self.ctl.control.mode == 'stopped':
                    await self.f.resume()
                await self.f.takeover()
                reason = 'idle' if action == 'idle_cancel' else 'closed'
                if reason == 'closed':
                    await self.f.viewer_close(self.v)
                    self.ctl.control.absence['password'] = False
                self.clock.now += 300 if reason == 'idle' else 10
                if reason == 'idle':
                    self.ctl.control.viewers[self.v]['seen'] = self.clock.now
                    await self.f.viewer_report(self.v, 'heartbeat', True, True)
                self.ctl.check_presence()        # starts only after this callback gives back the event loop
                if action == 'return':
                    self.v = await self.f.viewer_open()
                    await self.f.viewer_report(self.v, 'focus', True, True)
                elif action == 'hold':
                    await self.f.hold_control(True)
                elif action == 'stop':
                    await self.f.stop_agents()
                else:
                    await self.f.cancel_idle()
                await asyncio.sleep(0.02)
                self.assertNotEqual(self.ctl.control.mode, 'agents')
                if self.ctl.control.owner_held and self.ctl.control.mode == 'owner':
                    await self.f.hold_control(False)
                await self.f.viewer_close(self.v)

    async def test_first_input_ack_waits_for_agent_input_and_refuses_stale_focus_or_epoch(self):
        control = self.ctl.control
        for change in ('none', 'blur', 'close', 'resume'):
            with self.subTest(change=change):
                if control.mode != 'agents':
                    await self.f.resume()
                self.v = await self.f.viewer_open()
                await self.f.viewer_report(self.v, 'hello', True, True)
                # The lock is held by the earlier call; disconnected engine avoids a simulated restart here.
                await control.lock.acquire()
                with patch.object(self.ctl.engine, 'state', 'disconnected'):
                    answer = asyncio.create_task(self.f.viewer_report(self.v, 'input', True, True))
                    await asyncio.sleep(0)
                    self.assertFalse(answer.done())
                    self.assertEqual(control.mode, 'owner')
                    if change == 'blur':
                        await self.f.viewer_report(self.v, 'blur', True, False)
                    elif change == 'close':
                        await self.f.viewer_close(self.v)
                    elif change == 'resume':
                        await self.f.resume()
                    control.lock.release()
                    if change == 'none':
                        self.assertTrue((await answer)['owner_has_control'])
                    else:
                        with self.assertRaises(Refused):
                            await answer
                await self.f.viewer_close(self.v)

    async def test_gesture_takeover_keeps_queued_drop_unknown_input_code_cancel_and_read_refusal(self):
        agent = await self.h.agent('orca_agent')
        session = next(s for s in self.ctl.sessions.values() if s.kind == 'mcp')
        wait = await self.ctl.auth.register(kind='code', account='a', task_label='t', service_label='s',
            account_label='a', session=session, target_id='T1', loader_id='L1')
        first = await agent.start_tool('browser_click', {'target': 'e1', 'delay_ms': 600})
        queued = await agent.start_tool('browser_click', {'target': 'e1', 'n': 2})
        await asyncio.sleep(0.05)
        try:
            # An agent is active here (a click is in flight): the owner's confirmed gesture takes over (PES 192 R1).
            await self.f.viewer_report(self.v, 'input_confirmed', True, True)
        except Refused as e:
            self.assertEqual(e.code, 'control_changed')  # a reconnect can change the epoch while confirming
        replies = {}
        while len(replies) < 2:
            doc = await agent.recv()
            if 'id' in doc:
                replies[doc['id']] = doc['result']
        self.assertEqual(payload(replies[first])['outcome'], 'unknown')
        self.assertEqual(refusal(replies[queued]), 'dropped')
        self.assertEqual(wait.state, 'cancelled')
        with self.assertRaises(AuthRefused):
            await wait.future
        await self.h.until(lambda: self.ctl.engine.state == 'connected' and self.ctl.targets_known)
        self.assertFalse((await agent.tool('browser_snapshot')).get('isError'))

    async def test_automatic_resume_without_engine_adds_no_page_read_restriction(self):
        await self.f.takeover()
        await self.f.viewer_close(self.v)
        with patch.object(self.ctl.engine, 'state', 'disconnected'):
            await self.ctl._password_in_progress(self.ctl.control.absence)
            self.clock.now += PASSWORD_AWAY
            self.ctl.check_presence()
            await self.h.until(lambda: self.ctl.control.mode == 'agents')
            self.ctl.control.check(Session('a', P('orca_agent')), mutating=False, reads_page=True)
            self.assertFalse(self.h.calls('page.clear_passwords'))

    async def test_first_input_and_rfb_gate_wait_for_proven_engine_exit_after_reply_pipe_closed(self):
        await self.f.takeover()
        ended = asyncio.get_running_loop().create_future()
        self.ctl.control.before_owner_input(ended)
        self.assertFalse(await self.f.owner_has_control())
        answer = asyncio.create_task(self.f.viewer_report(self.v, 'input', True, True))
        await asyncio.sleep(0)
        self.assertFalse(answer.done(), 'releasing the input lock alone is not an exit receipt')
        ended.set_result(0)
        self.assertTrue((await answer)['owner_has_control'])
        self.assertTrue(await self.f.owner_has_control())

    async def test_leaving_during_takeover_does_not_cancel_the_engine_exit_barrier(self):
        await self.f.takeover()
        ended = asyncio.get_running_loop().create_future()
        self.ctl.control.before_owner_input(ended)
        answer = asyncio.create_task(self.f.viewer_report(self.v, 'input', True, True))
        await asyncio.sleep(0)
        answer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await answer
        self.assertFalse(ended.done(), 'socket cancellation cannot turn an unknown engine exit into input permission')
        self.assertFalse(await self.f.owner_has_control())
        ended.set_result(0)
        await asyncio.sleep(0)
        self.assertTrue(await self.f.owner_has_control())

    async def test_return_or_idle_cancel_while_automatic_resume_waits_for_a_fill(self):
        for reason in ('closed', 'idle'):
            with self.subTest(reason=reason):
                await self.f.takeover()
                if reason == 'closed':
                    await self.f.viewer_close(self.v)
                    self.ctl.control.absence['password'] = False
                self.clock.now += 10 if reason == 'closed' else 300
                if reason == 'idle':
                    self.ctl.control.viewers[self.v]['seen'] = self.clock.now
                filling = asyncio.get_running_loop().create_future()
                self.ctl.owner_fill.inflight.add(filling)
                filling.add_done_callback(self.ctl.owner_fill.inflight.discard)
                resume = asyncio.create_task(self.ctl.resume('owner_presence', reason=reason))
                await asyncio.sleep(0.01)
                self.assertIsNotNone(self.ctl.control.resuming)
                if reason == 'closed':
                    self.v = await self.f.viewer_open()
                    await self.f.viewer_report(self.v, 'focus', True, True)
                else:
                    await self.f.viewer_report(self.v, 'cancel_idle', True, True)
                filling.set_result({})
                await resume
                self.assertEqual(self.ctl.control.mode, 'owner')

    async def test_pending_owner_fill_and_stale_password_observation_keep_their_own_absence(self):
        await self.f.takeover()
        await self.f.viewer_close(self.v)
        old = self.ctl.control.absence
        await self.ctl.owner_fill.lock.acquire()       # still fetching the fill, before page.fill_secret is in flight
        try:
            await self.ctl._password_in_progress(old)
            self.assertTrue(old['password'])
        finally:
            self.ctl.owner_fill.lock.release()
        self.v = await self.f.viewer_open()
        await self.f.viewer_report(self.v, 'focus', True, True)
        await self.f.viewer_close(self.v)
        current = self.ctl.control.absence
        await self.ctl._password_in_progress(old)
        self.assertIsNone(current['password'], 'an observation from before the return cannot shorten the new grace')


class PhonePresenceTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock()
        adb = SimpleNamespace(interrupt=lambda: None, stop=lambda: None)
        dev = Phone(self.ctl.config, adb=adb)
        fold = FoldPhone(self.ctl.config, None, adb=adb)
        self.ctl.phones = {phone.name: phone for phone in (dev, fold)}
        for phone in self.ctl.phones.values():
            phone.control.clock = self.clock

    async def test_phone_focus_grace_and_return_apply_only_to_the_selected_phone(self):
        browser = await self.f.viewer_open()
        await self.f.viewer_report(browser, 'focus', True, True)
        for name, phone in self.ctl.phones.items():
            for event, grace in (('blur', 3), ('visibility', 3), ('close', 10)):
                with self.subTest(phone=name, event=event):
                    viewer = await self.f.viewer_open(name)
                    await self.f.viewer_report(viewer, 'focus', True, True, name)
                    phone.owner_change('takeover')

                    async def leave(viewer):
                        if event == 'close':
                            await self.f.viewer_close(viewer, name)
                        else:
                            await self.f.viewer_report(viewer, event, event == 'blur', False, name)

                    await leave(viewer)
                    other_phone = next(p for p in self.ctl.phones.values() if p is not phone)
                    other = await self.f.viewer_open(other_phone.name)
                    await self.f.viewer_report(other, 'focus', True, True, other_phone.name)
                    self.assertEqual(phone.control.presence_state()['release_in_s'], grace)
                    self.clock.now += grace - 1
                    phone.check_presence()
                    self.assertEqual(phone.control.mode, 'owner')
                    if event == 'close':
                        viewer = await self.f.viewer_open(name)
                    await self.f.viewer_report(viewer, 'focus', True, True, name)
                    self.clock.now += 1
                    phone.check_presence()
                    self.assertEqual(phone.control.mode, 'owner')
                    await self.f.viewer_report(other, 'heartbeat', True, True, other_phone.name)
                    await leave(viewer)
                    before = phone.control.epoch
                    self.clock.now += grace
                    phone.check_presence()
                    self.assertEqual(phone.control.mode, 'agents')
                    self.assertEqual(phone.control.epoch, before + 1)
                    self.assertTrue(other_phone.control.viewer_present(other))
                    await self.f.viewer_close(other, other_phone.name)
                    await self.f.viewer_close(viewer, name)
                    await self.f.viewer_report(browser, 'heartbeat', True, True)
        self.assertTrue(self.ctl.control.viewer_present(browser))

    async def test_phone_presence_never_takes_control_and_stop_is_sticky(self):
        name, phone = next(iter(self.ctl.phones.items()))
        viewer = await self.f.viewer_open(name)
        await self.f.viewer_report(viewer, 'focus', True, True, name)
        with self.assertRaises(Refused):
            await self.f.viewer_report(viewer, 'input', True, True, name)
        self.assertEqual(phone.control.mode, 'agents')
        phone.owner_change('stop')
        await self.f.viewer_close(viewer, name)
        self.clock.now += 30
        phone.check_presence()
        self.assertEqual(phone.control.mode, 'stopped')

    def browser_and_dev_phone(self):
        config = replace(self.ctl.config, state=self.h.d / 'scope', phone=True)
        adb = SimpleNamespace(interrupt=lambda: None, stop=lambda: None)
        with patch('om_browser_ctl.server.Phone', side_effect=lambda config: Phone(config, adb=adb)):
            ctl = Controller(config, desktop=self.ctl.desktop, relay=self.ctl.auth.relay, broker=self.broker)
        ctl.control.clock = ctl.phone.control.clock = self.clock
        return ctl, UiFacade(ctl)

    async def test_dev_phone_absence_cannot_end_browser_origin_control(self):
        ctl, facade = self.browser_and_dev_phone()
        viewer = await facade.viewer_open()
        await facade.viewer_report(viewer, 'focus', True, True)
        await facade.takeover()
        phone = ctl.phone
        self.assertEqual(phone.control.mode, 'owner')
        epoch = phone.control.epoch
        phone.check_presence()
        self.clock.now += 10
        self.assertIsNone(phone.check_presence())
        self.assertEqual((phone.control.mode, phone.control.epoch), ('owner', epoch))
        self.assertTrue(ctl.control.viewer_present(viewer))
        async with aclosing(facade.viewer_updates(phone.name)) as updates:
            self.assertIsNone((await anext(updates))['presence']['release_in_s'])

        await facade.viewer_report(viewer, 'blur', True, False)
        ctl.control.absence['password'] = False
        self.clock.now += 3
        ctl.check_presence()
        await self.h.until(lambda: ctl.control.mode == 'agents')
        self.assertEqual((phone.control.mode, phone.control.epoch), ('agents', epoch + 1))

    async def test_browser_automatic_resume_leaves_independent_phone_control_and_stop_alone(self):
        for mode in ('owner', 'stopped'):
            with self.subTest(phone_mode=mode):
                ctl, facade = self.browser_and_dev_phone()
                browser = await facade.viewer_open()
                await facade.viewer_report(browser, 'focus', True, True)
                await facade.takeover()
                phone = ctl.phone
                viewer = await facade.viewer_open(phone.name)
                await facade.viewer_report(viewer, 'focus', True, True, phone.name)
                phone.owner_change('resume')
                phone.owner_change('takeover' if mode == 'owner' else 'stop')
                epoch = phone.control.epoch

                await facade.viewer_report(browser, 'blur', True, False)
                ctl.control.absence['password'] = False
                self.clock.now += 3
                ctl.check_presence()
                await self.h.until(lambda: ctl.control.mode == 'agents')
                self.assertEqual((phone.control.mode, phone.control.epoch), (mode, epoch))
                self.assertTrue(phone.control.viewer_present(viewer))

                await facade.takeover()
                await facade.resume()
                self.assertEqual(phone.control.mode, 'agents', 'Explicit Browser Resume still delegates to the dev phone.')


class PresenceSocketCase(U.Harness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.control = Control(self.tmp / 'presence.json')
        async def opened():
            return self.control.viewer_open()
        async def closed(viewer):
            self.control.viewer_close(viewer)
        async def report(viewer, event, visible, focused):
            self.control.viewer_report(viewer, event, visible, focused)
            return {'epoch': self.control.epoch, 'owner_has_control': self.control.owner_input()}
        self.facade.viewer_open, self.facade.viewer_close, self.facade.viewer_report = opened, closed, report


class PresenceSocketTests(PresenceSocketCase):
    async def test_presence_has_the_existing_login_cookie_origin_and_node_boundary(self):
        cookie, _ = await self.session()
        for kwargs in ({'cookie': ''}, {'cookie': cookie, 'origin': 'https://elsewhere.test'},
                       {'cookie': cookie, 'login': 'other@example.com'},
                       {'cookie': cookie, 'forwarded_for': '100.64.0.10'}):
            self.assertEqual((await self.websocket('/ws/presence', **kwargs))[0], 403)
        self.assertEqual(self.control.viewers, {})

    async def test_two_sockets_report_only_their_own_presence_pagehide_and_malformed_close(self):
        cookie, _ = await self.session()
        _, one = await self.websocket('/ws/presence', cookie=cookie)
        _, two = await self.websocket('/ws/presence', cookie=cookie)
        for ws in (one, two):
            await ws.send(json.dumps({'seq': 1, 'event': 'hello', 'visible': True, 'focused': True}))
            self.assertTrue(json.loads(await ws.recv())['ok'])
        self.assertEqual(self.control.presence_state()['focused'], 2)
        await one.send(json.dumps({'seq': 2, 'event': 'pagehide', 'visible': False, 'focused': False}))
        await one.recv()
        self.assertEqual(self.control.presence_state()['focused'], 1)
        await two.send(json.dumps({'seq': 2, 'event': 'input', 'visible': True, 'focused': True, 'key': 'forbidden'}))
        await two.recv()
        self.assertEqual(self.control.viewers, {})

    async def test_selected_phone_socket_reuses_auth_and_reports_handoff(self):
        clock = Clock()
        config = SimpleNamespace(state=self.tmp, downloads=self.downloads)
        phone = Phone(config)
        phone.control.clock = clock
        bound = UiFacade(SimpleNamespace(control=self.control, phones={phone.name: phone}, config=config, broker=None))
        for method in ('viewer_open', 'viewer_report', 'viewer_close', 'viewer_updates'):
            setattr(self.facade, method, getattr(bound, method))
        cookie, _ = await self.session()
        path = '/ws/presence?phone=dev%20phone'
        self.assertEqual((await self.websocket(path, cookie=''))[0], 403)
        self.assertEqual((await self.websocket(path + '&phone=phone', cookie=cookie))[0], 400)
        self.assertEqual((await self.websocket('/ws/presence?phone=unknown', cookie=cookie))[0], 409)
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)

        async def read(match):
            async with asyncio.timeout(1):
                while raw := await ws.recv():
                    value = json.loads(raw)
                    if match(value):
                        return value
            self.fail('Phone presence socket closed before the expected report.')

        await read(lambda doc: doc.get('mode') == 'agents')
        await ws.send(json.dumps({'seq': 1, 'event': 'focus', 'visible': True, 'focused': True}))
        await read(lambda doc: doc.get('seq') == 1)
        phone.owner_change('takeover')
        await read(lambda doc: doc.get('mode') == 'owner')
        await ws.send(json.dumps({'seq': 2, 'event': 'blur', 'visible': True, 'focused': False}))
        away = await read(lambda doc: doc.get('presence', {}).get('release_reason') == 'blurred')
        self.assertEqual(away['presence']['release_in_s'], 3)
        self.assertEqual(self.control.viewers, {})
        clock.now += 3
        phone.check_presence()
        await read(lambda doc: doc.get('mode') == 'agents')
        await ws.send(json.dumps({'seq': 3, 'event': 'pagehide', 'visible': False, 'focused': False}))
        self.assertIsNone(await ws.recv())
        self.assertEqual(phone.control.viewers, {})

    async def test_phone_publisher_write_failure_closes_and_unregisters_the_viewer(self):
        config = SimpleNamespace(state=self.tmp, downloads=self.downloads)
        phone = Phone(config)
        bound = UiFacade(SimpleNamespace(control=self.control, phones={phone.name: phone}, config=config, broker=None))
        for method in ('viewer_open', 'viewer_report', 'viewer_close', 'viewer_updates'):
            setattr(self.facade, method, getattr(bound, method))
        cookie, _ = await self.session()
        path = '/ws/presence?phone=dev%20phone'
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        self.assertEqual(json.loads(await ws.recv())['mode'], 'agents')
        self.assertEqual(len(phone.control.viewers), 1)

        send = om_ws.AsyncConnection.send

        async def fail_owner_status(socket, message, **kwargs):
            if json.loads(message).get('mode') == 'owner':
                raise ConnectionError('mock status write failed')
            return await send(socket, message, **kwargs)

        with patch.object(om_ws.AsyncConnection, 'send', fail_owner_status):
            phone.owner_change('takeover')
            self.assertIsNone(await asyncio.wait_for(ws.recv(), 1))
            self.assertEqual(phone.control.viewers, {})
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        self.assertEqual(json.loads(await ws.recv())['mode'], 'owner')
        await ws.send(json.dumps({'seq': 1, 'event': 'pagehide', 'visible': False, 'focused': False}))
        self.assertIsNone(await ws.recv())

    async def test_silent_socket_expires_without_a_close_frame(self):
        cookie, _ = await self.session()
        # Only the socket timeout is shortened. Controller time/expiry has its own deterministic fixtures above.
        with patch('om_browser_ctl.control.VIEWER_SILENT', 0.05):
            _, ws = await self.websocket('/ws/presence', cookie=cookie)
            await asyncio.sleep(0.1)
            self.assertIsNone(await ws.recv())
            self.assertEqual(self.control.viewers, {})


FIRST_INPUT = r"""
import assert from 'node:assert/strict';
import { FirstInput } from './presence.mjs';
const turn = () => new Promise((r) => setImmediate(r));
for (const kind of ['pointer', 'touch', 'key']) {
  for (const change of ['none', 'owner-wait', 'reject', 'focus', 'connection', 'epoch', 'resume', 'overflow']) {
    const sent = []; let owned = false, valid = true, resolve, reject;
    const response = new Promise((a, b) => { resolve = a; reject = b; });
    const make = () => ({ viewOnly: true, sendKey(...a) { if (!this.viewOnly) sent.push(['key', ...a]); },
      _sendMouse(...a) { if (!this.viewOnly) sent.push(['pointer', ...a]); } });
    const gate = new FirstInput({ take: () => response, valid: () => valid, owned: () => owned,
      grant: () => { owned = true; gate.rfb.viewOnly = false; }, failed() {} });
    const rfb = make(); gate.attach(rfb); gate.status(false, 1);
    rfb._sendMouse(1, 2, 0); assert.deepEqual(sent, []);   // hover/load send nothing and never ask to take control
    gate.begin();
    if (kind === 'key') { rfb.sendKey(97, 'KeyA', true); rfb.sendKey(97, 'KeyA', false); }
    else { rfb._sendMouse(1, 2, 1); rfb._sendMouse(1, 2, 0); } // quick release before the acknowledgement
    await turn(); assert.deepEqual(sent, []);
    if (change === 'focus') { valid = false; gate.cancel(); }
    if (change === 'connection') gate.attach(make());
    if (change === 'epoch') gate.status(false, 3);
    if (change === 'owner-wait') gate.status(false, 2, false, 'owner');
    if (change === 'resume') gate.status(false, 1, true);
    if (change === 'overflow') for (let i = 0; i < 520; i++) rfb.sendKey(97, 'KeyA', true);
    if (change === 'reject') reject(new Error('refused'));
    else resolve({ epoch: 2, owner_has_control: true });
    await turn();
    if (change === 'none' || change === 'owner-wait') { assert.equal(sent.length, 2); assert.equal(sent[0].at(-1), kind === 'key' ? true : 1);
      assert.equal(sent[1].at(-1), kind === 'key' ? false : 0); }
    else assert.deepEqual(sent, [], kind + '/' + change);
    assert.equal(gate.pending, null);
  }
}
console.log('first-input ordering, releases and stale/failure drops passed');
"""

TRANSPORT = r"""
import assert from 'node:assert/strict';
import { startPresence } from './presence.mjs';
const listeners = {}, reports = [], connections = [], sockets = [];
let focused = true, beat;
globalThis.setInterval = (fn, ms) => { assert.equal(ms, 5000); beat = fn; return 1; };
globalThis.clearInterval = () => {};
const screen = { contains: node => node === screen };
globalThis.document = { visibilityState: 'visible', hasFocus: () => focused, activeElement: screen,
  getElementById: id => id === 'screen' ? screen : { contains: () => false },
  addEventListener: (kind, fn) => { listeners[kind] = fn; } };
globalThis.window = { addEventListener: (kind, fn) => { listeners[kind] = fn; } };
globalThis.location = { protocol: 'https:', host: 'dev.example.ts.net' };
globalThis.WebSocket = class {
  constructor(url) { assert.equal(url, 'wss://dev.example.ts.net/ws/presence'); this.readyState = 0; this.listeners = {}; sockets.push(this); }
  addEventListener(k, fn) { this.listeners[k] = fn; }
  send(text) { reports.push(JSON.parse(text)); }
  open() { this.readyState = 1; this.listeners.open(); }
  close() { this.readyState = 3; this.listeners.close(); }
  ack(doc) { this.listeners.message({ data: JSON.stringify(doc) }); }
};
const presence = startPresence((s) => connections.push(s), () => assert.fail('malformed ack'));
const first = sockets[0]; first.open();
assert.equal(reports.at(-1).event, 'hello'); assert.equal(reports.at(-1).focused, true);
beat(); assert.equal(reports.at(-1).event, 'heartbeat');
focused = false; listeners.blur(); assert.equal(reports.at(-1).event, 'blur'); assert.equal(reports.at(-1).focused, false);
document.visibilityState = 'hidden'; listeners.visibilitychange(); assert.equal(reports.at(-1).visible, false);
focused = true; document.visibilityState = 'visible'; listeners.focus();
const takeover = presence.input(), seq = reports.at(-1).seq;
assert.equal(reports.at(-1).event, 'input');
first.ack({ seq, ok: true, epoch: 4, owner_has_control: true });
assert.equal((await takeover).epoch, 4);
const cancelled = assert.rejects(presence.input());
listeners.pagehide(); await cancelled;
assert.equal(reports.at(-1).event, 'pagehide'); assert.equal(connections.at(-1), false);
listeners.pageshow(); assert.equal(sockets.length, 2); sockets[1].open();
assert.equal(reports.at(-1).event, 'hello');
for (const doc of reports) assert.deepEqual(Object.keys(doc).sort(), ['event', 'focused', 'seq', 'visible']);
assert.ok(reports.every((d, i) => i === 0 || d.seq > reports[i-1].seq));
presence.pause(); assert.equal(connections.at(-1), false);
presence.resume(); assert.equal(sockets.length, 3); sockets[2].open(); presence.stop();
console.log('presence reports, heartbeat, pagehide, cancellation and reconnect passed');
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class FirstInputTests(unittest.TestCase):
    def test_presence_transport_reports_lifecycle_and_heartbeat_without_values_or_client_times(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / 'presence.mjs').write_text((ROOT / 'kit/browser/ui/static/presence.js').read_text())
            (root / 'run.mjs').write_text(TRANSPORT)
            p = subprocess.run(['node', str(root / 'run.mjs')], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        self.assertIn('passed', p.stdout)

    def test_translated_gestures_wait_for_confirmed_takeover_or_drop_as_one_unit(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / 'presence.mjs').write_text((ROOT / 'kit/browser/ui/static/presence.js').read_text())
            (root / 'run.mjs').write_text(FIRST_INPUT)
            p = subprocess.run(['node', str(root / 'run.mjs')], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        self.assertIn('passed', p.stdout)

    def test_viewer_wires_only_genuine_viewport_gestures_and_cancels_on_presence_changes(self):
        prefix = U.VIEWER_STUBS['run.mjs'].split("await import('./static/viewer.js');")[0]
        script = prefix + r"""
import assert from 'node:assert/strict';
globalThis.__focused = true;
document.visibilityState = 'visible'; document.hasFocus = () => globalThis.__focused;
const listen = (key, fn) => { const old = listeners.get(key);
  listeners.set(key, old ? (e) => { old(e); fn(e); } : fn); };
document.addEventListener = (type, fn) => listen('document:' + type, fn);
window.addEventListener = (type, fn) => listen('window:' + type, fn);
await import('./static/viewer.js');
const rfb = globalThis.__rfb;
rfb._listeners.connect();
globalThis.__events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 1 } } });
const event = (trusted, buttons = 1) => ({ isTrusted: trusted, pointerType: 'mouse', pointerId: 1,
  button: 0, buttons, touches: [{ identifier: 1, clientX: 10, clientY: 20 }] });
listeners.get('screen:pointermove')(event(true, 0));
listeners.get('screen:wheel')(event(true, 0));
listeners.get('screen:pointerdown')(event(false));
await new Promise((r) => setImmediate(r));
assert.equal(__log.filter((e) => e[0] === 'take-request').length, 0, 'hover/synthetic events never take control');
const kind = process.argv[2], change = process.argv[3];
listeners.get('screen:' + ({ pointer: 'pointerdown', touch: 'touchstart', key: 'keydown' }[kind]))(event(true));
if (kind === 'key') { rfb._keyboard.press('KeyA', 97); rfb._keyboard._allKeysUp(); }
else { rfb._sendMouse(10, 20, 1); rfb._sendMouse(10, 20, 0); }
// Pointer takeover now waits for completion, before requesting control. Preserve every ACK/race assertion.
if (kind === 'pointer') listeners.get('window:pointerup')(event(true, 0));
if (kind === 'touch') listeners.get('screen:touchend')({ isTrusted: true, touches: [] });
await new Promise((r) => setImmediate(r));
assert.equal(__log.filter((e) => e[0] === 'take-request').length, 1);
assert.equal(__log.filter((e) => ['key', 'pointer'].includes(e[0])).length, 0, 'held before acknowledgement');
// The takeover event can arrive before its ack, while the old engine still exits. It must not drop the gesture.
globalThis.__events({ owner_has_control: false, status: { control: { mode: 'owner', epoch: 2 } } });
if (change === 'blur') { globalThis.__focused = false; listeners.get('window:blur')(); }
if (change === 'hidden') { document.visibilityState = 'hidden'; listeners.get('document:visibilitychange')(); }
if (change === 'connection') rfb._listeners.disconnect({ detail: { clean: true } });
if (change === 'control') globalThis.__events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 3 } } });
if (change === 'reject') globalThis.__reject(new Error('refused'));
else globalThis.__resolve({ owner_has_control: true, epoch: 2 });
await new Promise((r) => setImmediate(r));
const sent = __log.filter((e) => ['key', 'pointer'].includes(e[0]));
assert.equal(sent.length, change === 'none' ? 2 : 0, kind + '/' + change);
console.log('viewer first-input wiring passed');
process.exit(0);
"""
        presence = r"""
export { AGENTS_CONTROL, FirstInput, controlCountdown } from './presence-real.js';
export function startPresence(connected) { connected(true); return { report() {},
  focused: () => document.visibilityState === 'visible' && document.hasFocus() && document.getElementById('screen').contains(document.activeElement),
  screenInput() {},
  input: () => { globalThis.__note(['take-request']); return new Promise((a,b) => { globalThis.__resolve = a; globalThis.__reject = b; }); },
  cancelIdle: async () => ({}), pause() { connected(false); }, resume() { connected(true); } }; }
"""
        for kind in ('pointer', 'touch', 'key'):
            for change in ('none', 'reject', 'blur', 'hidden', 'connection', 'control'):
                with self.subTest(kind=kind, change=change), tempfile.TemporaryDirectory() as d:
                    root = pathlib.Path(d)
                    for rel, content in dict(U.VIEWER_STUBS, **{'run.mjs': script, 'static/presence.js': presence}).items():
                        (root / rel).parent.mkdir(parents=True, exist_ok=True)
                        (root / rel).write_text(content)
                    (root / 'static/viewer.js').write_text((ROOT / 'kit/browser/ui/static/viewer.js').read_text())
                    p = subprocess.run(['node', str(root / 'run.mjs'), kind, change], capture_output=True, text=True,
                                       timeout=30)
                    self.assertEqual(p.returncode, 0, p.stderr[-3000:])


if __name__ == '__main__':
    unittest.main()
