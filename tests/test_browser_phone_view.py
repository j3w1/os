"""Owner Phone UI operations share the existing phone's lock, control and transport."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
import shlex
import string
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

import support  # noqa: F401

import ce_ws
from ce_browser_ctl import Config
from ce_browser_ctl.control import Refused, Session
from ce_browser_ctl.fold import DISPLAY_QUERY, FoldPhone, FoldSpec
from ce_browser_ctl.fold_rfb import FENCE, PIXEL_FORMAT, TIGHT, CompressedWire
from ce_browser_ctl.fold_vnc import FoldPaint, FoldVnc
from ce_browser_ctl.phone import Phone, PhoneRoutes
from ce_browser_ctl.phone_view import PHONE_ACTIONS, PhoneView, api_phone
from ce_browser_ctl import phone_stream
from ce_browser_ctl.phone_stream import rectangle
from ce_browser_ui import web
from ce_browser_ui.server import API, App
from test_browser_fold import adb_admit, display_listing, display_row
from test_browser_ui import Harness


PNG = b'\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR' + struct.pack('>II', 360, 640)
PERCENT_S_NOTE = "This text has %s, which the phone's input would turn into a space. Type those two characters with the keyboard."


class PhoneViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.ready = root / 'ready'
        self.ready.touch()
        self.calls = []

        async def shell(command, *, before_dispatch, **kwargs):
            await adb_admit(before_dispatch, **kwargs)
            self.calls.append(command)
            if command == DISPLAY_QUERY:
                return display_listing(display_row(size=(360, 640)))
            return PNG if command in ('screencap -p', 'screencap -p -d 1000') else b''

        self.adb = SimpleNamespace(shell=AsyncMock(side_effect=shell), interrupt=Mock(), connect=AsyncMock())
        self.dev = Phone(Config(state=root), adb=self.adb, ready=self.ready)
        self.fold = SimpleNamespace(adb=SimpleNamespace(paired=Mock(return_value=False)))
        self.controller = SimpleNamespace(phone=self.dev, phones={'dev phone': self.dev, 'phone': self.fold},
                                          journal=Mock())
        self.view = PhoneView(self.controller)

    async def ask(self, action, **fields):
        return await self.view.request({'phone': 'dev phone', 'action': action, **fields})

    def test_link_history_expires_at_five_minutes(self):
        clock = Mock(return_value=10.0)
        history = phone_stream.LinkHistory(clock)
        for offset in range(0, 300, 2):
            history.samples.append((10.0 + offset, 20 if offset else None))
        clock.return_value = 309.99
        full = history.snapshot()
        self.assertEqual(len(full['samples']), 150)
        self.assertEqual(full['samples'][0], {'at_ms': full['started_ms'], 'rtt_ms': None})
        clock.return_value = 310.0
        self.assertEqual(history.snapshot()['samples'], full['samples'][1:])
        clock.return_value = 608.0
        self.assertEqual(history.snapshot()['samples'], [])

    def paired_fold(self):
        self.adb.paired = Mock(return_value=True)
        self.adb.generation = Mock(return_value=('adb', 1))
        vnc = SimpleNamespace(generation=Mock(return_value=('vnc', 1)), stop=Mock(),
                              input_started=False, screenshot=AsyncMock(return_value=(PNG, 360, 640)))
        self.adb.stop = Mock()
        self.adb.remember_debugging_port = AsyncMock()
        self.adb.remembered_debugging_port = Mock(return_value=None)
        fold = FoldPhone(self.dev.config, None, adb=self.adb, vnc=vnc)
        self.controller.phones['phone'] = fold
        return fold

    async def test_quality_saves_during_an_agent_lease_and_applies_at_the_safe_reconnect(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.connected_profile, vnc.profile, vnc.view_size = 'lq', 'lq', (295, 327)
        vnc.profile_notice = None
        vnc.can_encode = Mock(return_value=True)
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        agent = Session('agent', SimpleNamespace(kind='orca_agent'))
        fold.control.acquire(agent, 'phone fixture')
        vnc.stop.reset_mock()

        async def reconnect(_view, options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = vnc.profile = options['profile']
            vnc.view_size = (540, 1260)
            vnc.generation.return_value = ('vnc', 2)
            return True

        fold.connect_route = AsyncMock(side_effect=reconnect)
        tab, session = 'a' * 32, object()
        selection = {'phone': fold.name, 'view': tab, 'lifetime': 1}
        frame = {**selection, 'action': 'frame'}
        ready = await self.view.request({**frame, 'refresh': True}, session=session)
        self.assertEqual((ready['vnc_quality'], ready['vnc_quality_size']), ('lq', '295×327'))
        self.assertEqual((ready['vnc_profile'], ready['frame']['mime']), ('saver', 'image/jpeg'))
        self.assertEqual(ready['vnc_incarnation'], self.view.incarnation)
        self.assertEqual(ready['vnc_quality_revision'], 0)
        vnc.screenshot.assert_awaited_once_with(jpeg=True)
        quality = {'phone': fold.name, 'action': 'set_quality', 'quality': 'mq', 'expected_version': 0}
        saved = await self.view.request(quality, session=session)
        self.assertEqual(saved, {'done': True, 'phone': fold.name, 'quality': 'mq', 'version': 1})
        self.assertEqual(PhoneRoutes(self.controller.phone_routes.path).vnc_quality(fold.name), 'mq')
        self.assertEqual(PhoneRoutes(self.controller.phone_routes.path).vnc_quality_version(fold.name), 1)
        while_held = await self.view.request(frame, session=session)
        self.assertEqual(while_held['frame']['epoch'], ready['frame']['epoch'])
        self.assertTrue(while_held['vnc_quality_pending'])
        self.assertEqual((while_held['vnc_quality'], while_held['vnc_effective_quality']), ('mq', 'lq'))
        self.assertEqual((while_held['vnc_quality_revision'], while_held['vnc_incarnation']), (1, self.view.incarnation))
        vnc.stop.assert_not_called()
        fold.connect_route.assert_not_awaited()

        fold.control.release(agent)
        vnc.stop.reset_mock()
        applied = await self.view.request(frame, session=session)
        vnc.stop.assert_called_once_with()
        self.assertFalse(applied['vnc_quality_pending'])
        self.assertEqual((applied['vnc_quality'], applied['vnc_effective_quality']), ('mq', 'mq'))
        self.assertEqual(applied['vnc_applied_revision'], 1)
        self.assertNotEqual(applied['frame']['epoch'], ready['frame']['epoch'])
        self.assertNotIn('vnc_quality_size', applied)
        self.assertEqual(fold.connect_route.await_args.args, (self.view.views[fold.name], {'route': 'vnc', 'profile': 'mq'}))

    async def test_planned_preset_apply_links_predecessor_stream_only_when_saved_revision_applies(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.fenced = True
        vnc.connected_profile = vnc.profile = 'lq'
        vnc.view_size = (270, 630)
        vnc.profile_notice = None
        vnc.can_encode = Mock(return_value=True)
        vnc.cancel_pointer = Mock()
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        tab, session = 'a' * 32, object()
        selection = {'phone': fold.name, 'view': tab, 'lifetime': 1}
        first = await self.view.request({**selection, 'action': 'frame', 'refresh': True, 'stream': True}, session=session)
        first_id = first['frame']['stream_id']
        self.assertEqual(first['vnc_incarnation'], self.view.incarnation)
        self.assertNotIn('vnc_replaced_stream_id', first)

        # Positively attached live relay of the current VNC generation earns retirement credit when saved revision applies.
        first_stream = self.view.streams[(fold.name, tab)]
        first_stream.attached = True
        first_stream.connection = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        first_stream.egress = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        first_stream.session_live = lambda: True
        saved = await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'mq', 'expected_version': 0}, session=session)
        self.assertEqual(saved['version'], 1)

        async def apply_mq(_view, options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = vnc.profile = options['profile']
            vnc.view_size = (540, 1260)
            vnc.generation.return_value = ('vnc', 2)
            return True

        fold.connect_route = AsyncMock(side_effect=apply_mq)
        second = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertNotEqual(second['frame']['stream_id'], first_id)
        self.assertEqual(second['vnc_applied_revision'], 1)
        self.assertEqual(second['vnc_replaced_stream_id'], first_id)

        # Frameless rotating response never reports controller incarnation or applied-revision proof.
        self.view.rotations[fold.name] = (1, fold.control.clock() + 5, None)
        rotating = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual((rotating['status'], rotating['frame']), ('rotating', None))
        for field in ('vnc_incarnation', 'vnc_applied_revision', 'vnc_replaced_stream_id'):
            self.assertNotIn(field, rotating)
        del self.view.rotations[fold.name]

        # Never-attached registration (attached=False, connection=None) never earns retirement credit.
        await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'hq', 'expected_version': 1}, session=session)

        async def apply_hq(_view, options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = vnc.profile = options['profile']
            vnc.view_size = (1080, 2520)
            vnc.generation.return_value = ('vnc', 3)
            return True

        fold.connect_route = AsyncMock(side_effect=apply_hq)
        third = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual(third['vnc_applied_revision'], 2)
        self.assertNotIn('vnc_replaced_stream_id', third)

        # Already-disconnected stream (attached=True, no connection/egress) never earns retirement credit.
        stream = self.view.streams[(fold.name, tab)]
        stream.attached = True
        stream.connection = stream.egress = None
        await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'lq', 'expected_version': 2}, session=session)

        async def apply_lq(_view, options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = vnc.profile = options['profile']
            vnc.view_size = (270, 630)
            vnc.generation.return_value = ('vnc', 4)
            return True

        fold.connect_route = AsyncMock(side_effect=apply_lq)
        fourth = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual(fourth['vnc_applied_revision'], 3)
        self.assertNotIn('vnc_replaced_stream_id', fourth)

        # Attached stream from an unrelated/old source generation never earns retirement credit.
        stale_gen_stream = self.view.streams[(fold.name, tab)]
        stale_gen_stream.attached = True
        stale_gen_stream.connection = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        stale_gen_stream.egress = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        stale_gen_stream.session_live = lambda: True
        stale_gen_stream.generation = ('vnc', 999)
        await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'mq', 'expected_version': 3}, session=session)
        fold.connect_route = AsyncMock(side_effect=apply_mq)
        fifth = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual(fifth['vnc_applied_revision'], 4)
        self.assertNotIn('vnc_replaced_stream_id', fifth)

        # Suspended relay teardown interval (egress and session_live cleared while connection/attached still set)
        # and an ended session_live never earn retirement credit.
        teardown_stream = self.view.streams[(fold.name, tab)]
        teardown_stream.attached = True
        teardown_stream.connection = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        teardown_stream.egress = None
        teardown_stream.session_live = None
        await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'hq', 'expected_version': 4}, session=session)
        fold.connect_route = AsyncMock(side_effect=apply_hq)
        during_teardown = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual(during_teardown['vnc_applied_revision'], 5)
        self.assertNotIn('vnc_replaced_stream_id', during_teardown)

        closed_sess_stream = self.view.streams[(fold.name, tab)]
        closed_sess_stream.attached = True
        closed_sess_stream.connection = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        closed_sess_stream.egress = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        closed_sess_stream.session_live = lambda: False
        await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'lq', 'expected_version': 5}, session=session)
        fold.connect_route = AsyncMock(side_effect=apply_lq)
        after_sess_end = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual(after_sess_end['vnc_applied_revision'], 6)
        self.assertNotIn('vnc_replaced_stream_id', after_sess_end)

        # Standard negotiation fallback keeps visible size/notice but cannot claim HQ applied or forgive predecessor.
        fallback_stream = self.view.streams[(fold.name, tab)]
        fallback_stream.attached = True
        fallback_stream.connection = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        fallback_stream.egress = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        fallback_stream.session_live = lambda: True
        await self.view.request({'phone': fold.name, 'action': 'set_quality', 'quality': 'hq', 'expected_version': 6}, session=session)

        async def fallback_standard(_view, options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = options['profile']  # requested 'hq'
            vnc.profile = 'standard'                    # effective fallback is Standard, not HQ
            vnc.view_size = (720, 1680)
            vnc.profile_notice = 'Showing Standard because the phone could not negotiate the selected quality.'
            vnc.generation.return_value = ('vnc', 5)
            return True

        fold.connect_route = AsyncMock(side_effect=fallback_standard)
        sixth = await self.view.request({**selection, 'action': 'frame', 'stream': True}, session=session)
        self.assertEqual(sixth['vnc_quality'], 'hq')
        self.assertFalse(sixth['vnc_quality_pending'])
        self.assertEqual(sixth['vnc_quality_size'], '720×1680')
        self.assertIn('Showing Standard', sixth['vnc_notice'])
        self.assertNotIn('vnc_effective_quality', sixth)
        self.assertNotIn('vnc_applied_revision', sixth)
        self.assertNotIn('vnc_replaced_stream_id', sixth)

    async def test_fold_frame_enrollment_and_quality_cas_separation(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.fenced = True
        vnc.connected_profile = vnc.profile = 'lq'
        vnc.view_size = (270, 630)
        vnc.profile_notice = None
        vnc.timed_out_quality = None
        vnc.can_encode = Mock(return_value=True)
        vnc.cancel_pointer = Mock()
        routes = self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        session_a, session_b = object(), object()
        pkg_a, pkg_b = 'org.example.alpha', 'org.example.beta'

        # 1. Still path: close and legacy 'profile' still require exact enrolled session; unversioned 'quality' write is 400.
        tab_still = '1' * 32
        base_still = {'phone': fold.name, 'view': tab_still, 'lifetime': 1}
        still = await self.view.request({**base_still, 'action': 'frame', 'refresh': True}, session=session_a)
        self.assertEqual(still['status'], 'ready')
        self.assertNotIn((fold.name, tab_still), self.view.streams)
        with self.assertRaises(Refused) as unversioned:
            await self.view.request({**base_still, 'action': 'quality', 'quality': 'mq'}, session=session_a)
        self.assertEqual(unversioned.exception.code, 'invalid')
        with self.assertRaises(Refused) as no_sess_read:
            await self.view.request({'action': 'quality', 'phone': fold.name}, session=None)
        self.assertEqual(no_sess_read.exception.code, 'invalid')
        with self.assertRaises(Refused) as foreign_close:
            await self.view.request({'action': 'close', 'view': tab_still, 'lifetime': 2}, session=session_b)
        self.assertEqual((foreign_close.exception.code, foreign_close.exception.details['reason']),
                         ('stale_view', 'session_mismatch'))
        # Legacy 'profile' on an enrolled still tab still enforces session authority.
        await self.view.request({'action': 'takeover', 'phone': fold.name})
        still_owned = await self.view.request({**base_still, 'action': 'frame'}, session=session_a)
        with self.assertRaises(Refused) as legacy_other:
            await self.view.request({**base_still, 'action': 'profile', 'profile': 'standard',
                                     'epoch': still_owned['frame']['epoch']}, session=session_b)
        self.assertEqual((legacy_other.exception.code, legacy_other.exception.details['reason']),
                         ('stale_view', 'session_mismatch'))
        # Authenticated CAS read/write succeed independently of view/enrollment, even after close.
        self.assertEqual(await self.view.request({'action': 'close', 'view': tab_still, 'lifetime': 2},
                                                 session=session_a), {'done': True})
        read0 = await self.view.request({'action': 'quality', 'phone': fold.name}, session=session_a)
        self.assertEqual(read0, {'phone': fold.name, 'quality': 'lq', 'version': 0})
        ok_cas = await self.view.request(
            {'action': 'set_quality', 'phone': fold.name, 'quality': 'mq', 'expected_version': 0}, session=session_a)
        self.assertEqual(ok_cas, {'done': True, 'phone': fold.name, 'quality': 'mq', 'version': 1})
        with self.assertRaises(Refused) as stale_cas:
            await self.view.request(
                {'action': 'set_quality', 'phone': fold.name, 'quality': 'hq', 'expected_version': 0}, session=session_b)
        self.assertEqual(stale_cas.exception.code, 'stale_quality')

        # 2. Busy ADB path with agent lease: CAS write succeeds without switching route or interrupting lease.
        await self.view.request({'action': 'resume', 'phone': fold.name, 'control_version': fold.control.epoch})
        fold.route = 'adb'
        agent = Session('agent', SimpleNamespace(kind='orca_agent'))
        fold.control.acquire(agent, 'busy fixture')
        tab_busy = '2' * 32
        scope_a = {'phone': fold.name, 'view': tab_busy, 'lifetime': 1, 'package': pkg_a, 'route_version': 0}
        busy = await self.view.request({**scope_a, 'action': 'frame', 'refresh': True}, session=session_a)
        self.assertEqual((busy['status'], busy['active_route']), ('busy', 'adb'))
        ok_busy = await self.view.request(
            {'action': 'set_quality', 'phone': fold.name, 'quality': 'hq', 'expected_version': 1}, session=session_a)
        self.assertEqual((ok_busy['quality'], ok_busy['version']), ('hq', 2))
        self.assertEqual((fold.route, routes.vnc_quality(fold.name)), ('adb', 'hq'))

        # 3. Offline path: CAS write succeeds independently of offline status.
        fold.control.release(agent)
        fold.route = 'vnc'
        vnc.generation.return_value = None
        fold.connect_route = AsyncMock(return_value=False)
        tab_off = '3' * 32
        off_scope = {'phone': fold.name, 'view': tab_off, 'lifetime': 1, 'package': pkg_a, 'route_version': 0}
        offline = await self.view.request({**off_scope, 'action': 'frame', 'refresh': True}, session=session_a)
        self.assertEqual(offline['status'], 'offline')
        ok_off = await self.view.request(
            {'action': 'set_quality', 'phone': fold.name, 'quality': 'lq', 'expected_version': 2}, session=session_a)
        self.assertEqual((ok_off['quality'], ok_off['version']), ('lq', 3))

        # 4. Streaming path with agent lease: frame authority still requires exact enrolled session & scope.
        vnc.generation.return_value = ('vnc', 2)
        vnc.connected_profile = vnc.profile = 'lq'
        fold.control.acquire(agent, 'stream lease')
        tab_stream = '4' * 32
        stream_scope = {'phone': fold.name, 'view': tab_stream, 'lifetime': 1, 'package': pkg_a, 'route_version': 0}
        streaming = await self.view.request({**stream_scope, 'action': 'frame', 'refresh': True, 'stream': True},
                                            session=session_a)
        self.assertTrue(streaming['frame']['stream'])
        producer = self.view.streams[(fold.name, tab_stream)]
        enrolled_before = self.view.enrollments[tab_stream]
        with self.assertRaises(Refused) as wrong_sess_still:
            await self.view.request({**stream_scope, 'action': 'frame', 'stream': False}, session=session_b)
        self.assertEqual((wrong_sess_still.exception.code, wrong_sess_still.exception.details['reason']),
                         ('stale_view', 'session_mismatch'))
        self.assertIs(self.view.streams.get((fold.name, tab_stream)), producer)
        self.assertEqual(self.view.enrollments[tab_stream], enrolled_before)

        for bad_frame in (
            {**stream_scope, 'package': pkg_b, 'action': 'frame', 'stream': True},
            {**stream_scope, 'package': pkg_b, 'action': 'frame', 'stream': False},
            {**stream_scope, 'package': pkg_b, 'action': 'frame', 'refresh': True, 'stream': True},
            {'phone': fold.name, 'view': tab_stream, 'lifetime': 1, 'action': 'frame', 'stream': True},
        ):
            with self.subTest(bad_frame=bad_frame), self.assertRaises(Refused) as wrong_app_frame:
                await self.view.request(bad_frame, session=session_a)
            self.assertEqual((wrong_app_frame.exception.code, wrong_app_frame.exception.details['reason']),
                             ('stale_view', 'scope_mismatch'))
            self.assertIs(self.view.streams.get((fold.name, tab_stream)), producer)
            self.assertEqual(self.view.enrollments[tab_stream], enrolled_before)

        ok_stream = await self.view.request(
            {'action': 'set_quality', 'phone': fold.name, 'quality': 'mq', 'expected_version': 3}, session=session_a)
        self.assertEqual((ok_stream['quality'], ok_stream['version']), ('mq', 4))
        # Legacy no-view frame still works and leaves enrolled producer untouched.
        no_view = await self.view.request({'action': 'frame', 'phone': fold.name})
        self.assertEqual(no_view['status'], 'ready')
        self.assertIs(self.view.streams.get((fold.name, tab_stream)), producer)
        # Explicit fresh selection (newer lifetime from same session) succeeds and updates scope.
        fresh_scope = {**stream_scope, 'lifetime': 2, 'package': pkg_b}
        fresh_selected = await self.view.request({**fresh_scope, 'action': 'frame', 'refresh': True, 'stream': True},
                                                 session=session_a)
        self.assertTrue(fresh_selected['frame']['stream'])
        self.assertEqual(self.view.enrollments[tab_stream][3], (pkg_b, 0))
        self.assertIsNot(self.view.streams[(fold.name, tab_stream)], producer)
        fold.control.release(agent)

        # 5. Bounded enrollment table evicts oldest entry at VIEW_LIMIT.
        for i in range(70):
            tab_i = f'{i + 10:032x}'
            await self.view.request({'phone': fold.name, 'view': tab_i, 'lifetime': 1, 'action': 'frame',
                                     'refresh': True}, session=session_a)
        self.assertLessEqual(len(self.view.enrollments), 64)
        self.assertNotIn(tab_stream, self.view.enrollments)

    async def test_failed_hq_start_keeps_the_vnc_quality_controls_available_for_lq(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.connected_profile = vnc.profile = vnc.view_size = None
        vnc.profile_notice = None
        vnc.timed_out_quality = None
        vnc.generation.return_value = None
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        self.controller.phone_routes.save_vnc_quality(fold.name, 'hq', expected_version=0)
        fold.connect_route = AsyncMock(side_effect=Refused('phone_display', 'phone viewer timed out.'))
        selection = {'phone': fold.name, 'view': 'a' * 32, 'lifetime': 1}
        session = object()
        frame = await self.view.request({**selection, 'action': 'frame', 'refresh': True}, session=session)
        self.assertEqual((frame['route'], frame['status'], frame['vnc_quality']), ('vnc', 'refused', 'hq'))
        self.assertEqual(frame['vnc_notice'], 'phone viewer timed out.')
        self.assertIsNone(frame['frame'])
        self.assertNotIn('vnc_applied_revision', frame)
        self.assertEqual(fold.connect_route.await_args.args, (self.view.views[fold.name], {'route': 'vnc', 'profile': 'hq'}))
        result = await self.view.request(
            {'phone': fold.name, 'action': 'set_quality', 'quality': 'lq', 'expected_version': 1}, session=session)
        self.assertEqual((result['quality'], result['version']), ('lq', 2))
        self.assertEqual(self.controller.phone_routes.vnc_quality(fold.name), 'lq')
        self.assertEqual(self.controller.phone_routes.vnc_quality_version(fold.name), 2)

    async def test_open_legacy_saver_control_changes_the_same_saved_quality(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.connected_profile = vnc.profile = 'lq'
        vnc.view_size = (270, 630)
        vnc.profile_notice = None
        vnc.can_encode = Mock(return_value=True)
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        session = object()
        await self.view.request({'action': 'takeover', 'phone': fold.name})
        selection = {'phone': fold.name, 'view': 'a' * 32, 'lifetime': 1}
        shown = await self.view.request({**selection, 'action': 'frame', 'refresh': True}, session=session)
        self.assertEqual(shown['vnc_profile'], 'saver')
        await self.view.request({**selection, 'action': 'profile', 'profile': 'standard',
                                 'epoch': shown['frame']['epoch']}, session=session)
        self.assertEqual(self.controller.phone_routes.vnc_quality(fold.name), 'hq')
        self.assertEqual(self.controller.phone_routes.vnc_quality_version(fold.name), 1)
        # Persisted version monotonicity refuses an older CAS attempt after legacy Saver/profile mutation.
        reloaded = PhoneRoutes(self.controller.phone_routes.path)
        self.assertEqual((reloaded.vnc_quality(fold.name), reloaded.vnc_quality_version(fold.name)), ('hq', 1))
        with self.assertRaises(Refused) as stale:
            await self.view.request(
                {'action': 'set_quality', 'phone': fold.name, 'quality': 'mq', 'expected_version': 0}, session=session)
        self.assertEqual(stale.exception.code, 'stale_quality')

    async def test_legacy_profile_without_view_changes_runtime_and_saved_quality(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.requested_profile = vnc.connected_profile = vnc.profile = 'saver'
        vnc.view_size = (270, 630)
        vnc.profile_notice = None
        vnc.stop.side_effect = lambda: setattr(vnc.generation, 'return_value', None)
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')

        async def reconnect(_view, _options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = vnc.profile = vnc.requested_profile
            vnc.generation.return_value = ('vnc', 2)
            return True

        fold.connect_route = AsyncMock(side_effect=reconnect)
        selection = {'phone': fold.name}
        await self.view.request({**selection, 'action': 'takeover'})
        shown = await self.view.request({**selection, 'action': 'frame'})
        self.assertEqual(shown['vnc_profile'], 'saver')
        await self.view.request({**selection, 'action': 'profile', 'profile': 'standard',
                                 'epoch': shown['frame']['epoch']})
        changed = await self.view.request({**selection, 'action': 'frame'})
        self.assertEqual(changed['vnc_profile'], 'standard')
        self.assertEqual(self.controller.phone_routes.vnc_quality(fold.name), 'hq')
        self.assertEqual(self.controller.phone_routes.vnc_quality_version(fold.name), 1)
        self.assertEqual(fold.connect_route.await_args.args, (self.view.views[fold.name], {'route': 'vnc'}))

    async def test_unscoped_fold_frame_reports_adb_after_route_switch_and_disconnect(self):
        fold = self.paired_fold()
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        fold.route = 'adb'
        fold.adb.generation.return_value = None
        fold.adb.connect.return_value = False
        fold.vnc.reset = AsyncMock()
        frame = await self.view.request({'action': 'frame', 'phone': fold.name, 'view': 'a' * 32,
                                         'lifetime': 1, 'refresh': True}, session=object())
        self.assertEqual((frame.get('route'), frame['status']), ('adb', 'offline'))
        self.assertNotIn('vnc_quality', frame)

    async def test_reconnect_action_is_absent_and_refused(self):
        self.assertNotIn('reconnect', PHONE_ACTIONS)
        fold = self.paired_fold()
        fold.vnc.fenced = True
        fold.vnc.connected_profile = fold.vnc.profile = 'lq'
        fold.vnc.view_size = (270, 630)
        fold.vnc.profile_notice = None
        fold.vnc.can_encode = Mock(return_value=True)
        fold.vnc.cancel_pointer = Mock()
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        session = object()
        tab = 'a' * 32
        for route in ('vnc', 'adb'):
            fold.route = route
            first = await self.view.request(
                {'action': 'frame', 'phone': fold.name, 'view': tab, 'lifetime': 1 if route == 'vnc' else 2,
                 'refresh': True, 'stream': True},
                session=session,
            )
            self.assertEqual(first['route'], route)
            stream = self.view.streams[(fold.name, tab)]
            frame = self.view.frames[(fold.name, tab)]
            fold.vnc.stop.reset_mock()
            fold.adb.stop.reset_mock()
            with self.assertRaises(Refused) as err:
                await self.view.request(
                    {'action': 'reconnect', 'phone': fold.name, 'view': tab,
                     'lifetime': 1 if route == 'vnc' else 2, 'route': route,
                     'control_version': fold.control.epoch},
                    session=session,
                )
            self.assertEqual(err.exception.code, 'invalid')
            self.assertIs(self.view.streams.get((fold.name, tab)), stream)
            self.assertEqual(self.view.frames.get((fold.name, tab)), frame)
            fold.vnc.stop.assert_not_called()
            fold.adb.stop.assert_not_called()

    async def test_stop_preempts_quality_reconnect_and_preserves_the_saved_choice(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.connected_profile = vnc.profile = 'lq'
        vnc.view_size = (270, 630)
        vnc.profile_notice = None
        vnc.stop.side_effect = lambda: setattr(vnc.generation, 'return_value', None)
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        self.controller.phone_routes.save_vnc_quality(fold.name, 'mq', expected_version=0)
        entered = asyncio.Event()

        async def reconnect(_view, options, *, before_dispatch):
            before_dispatch()
            self.assertEqual(options, {'route': 'vnc', 'profile': 'mq'})
            entered.set()
            await asyncio.Future()

        fold.connect_route = AsyncMock(side_effect=reconnect)
        session = object()
        doc = {'action': 'frame', 'phone': fold.name, 'view': 'a' * 32, 'lifetime': 1, 'refresh': True}
        task = asyncio.create_task(self.view.request(doc, session=session))
        await asyncio.wait_for(entered.wait(), 1)
        await self.view.request({'action': 'stop', 'phone': fold.name})
        with self.assertRaises(Refused) as interrupted:
            await asyncio.wait_for(task, 1)
        self.assertEqual(interrupted.exception.code, 'phone_interrupted')
        stopped = await self.view.request(doc, session=session)
        self.assertEqual((stopped['mode'], stopped['route'], stopped['vnc_quality']), ('stopped', 'vnc', 'mq'))
        self.assertIsNone(stopped['frame'])

    async def test_closed_view_cannot_dispatch_fold_sharp_startup(self):
        fold = self.paired_fold()
        vnc = fold.vnc
        fold.route = 'vnc'
        vnc.connected_profile = vnc.profile = 'mq'
        vnc.view_size = (540, 1260)
        vnc.profile_notice = None
        vnc.can_encode = Mock(return_value=True)
        self.controller.phone_routes = PhoneRoutes(fold.config.state / 'phone-routes.json')
        self.controller.phone_routes.save_vnc_quality(fold.name, 'mq', expected_version=0)
        entered, release = asyncio.Event(), asyncio.Event()

        async def connect(_view, options, *, before_dispatch):
            self.assertEqual(options, {'route': 'vnc', 'profile': 'sharp'})
            entered.set()
            await release.wait()
            before_dispatch()
            self.fail('sharp startup dispatched after close')

        fold.connect_route = AsyncMock(side_effect=connect)
        await self.view.request({'action': 'takeover', 'phone': fold.name})
        tab, session = 'a' * 32, object()
        shown = await self.view.request({'action': 'frame', 'phone': fold.name, 'view': tab,
                                         'lifetime': 1, 'refresh': True}, session=session)
        sharp = asyncio.create_task(self.view.request({'action': 'profile', 'phone': fold.name, 'view': tab,
                                                       'lifetime': 1, 'profile': 'sharp',
                                                       'epoch': shown['frame']['epoch']}, session=session))
        self.addCleanup(sharp.cancel)
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2}, session=session)
        finally:
            release.set()
        with self.assertRaises(Refused) as refused:
            await asyncio.wait_for(sharp, 1)
        self.assertEqual(refused.exception.code, 'stale_view')
        vnc.stop.assert_called_once_with()

    async def test_closed_view_cannot_save_or_rearm_after_a_remembered_port_dial(self):
        fold = self.paired_fold()
        adb = fold.adb
        adb.generation.return_value = None
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.', phase='connect_port',
                                      reason='connection_refused')
        adb.switch_to_5555 = AsyncMock(return_value=True)
        fold.vnc.reset = AsyncMock()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def connect(*, port=5555):
            if port == 5555:
                return bool(adb.switch_to_5555.await_count)
            entered.set()
            await finish.wait()
            return True

        adb.connect.side_effect = connect
        tab = 'f' * 32
        pending = asyncio.create_task(self.view.request({'action': 'frame', 'phone': 'phone',
                                                         'view': tab, 'lifetime': 1, 'refresh': True}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2})
        finally:
            finish.set()
        with self.assertRaises(Refused) as refusal:
            await pending
        self.assertEqual(refusal.exception.code, 'stale_view')
        self.assertEqual(adb.connect.await_args_list, [call(), call(port=46387)])
        adb.remember_debugging_port.assert_not_awaited()
        adb.switch_to_5555.assert_not_awaited()
        self.assertGreaterEqual(adb.stop.call_count, 2)

    async def test_closed_view_refuses_stale_recovery_when_switch_or_dial_fails(self):
        for stage in ('alternate', 'switch', 'verification'):
            with self.subTest(stage=stage):
                fold = self.paired_fold()
                adb = fold.adb
                adb.generation.return_value = None
                adb.remembered_debugging_port.return_value = 46387
                adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.', phase='connect_port',
                                              reason='connection_refused')
                fold.vnc.reset = AsyncMock()
                entered, finish = asyncio.Event(), asyncio.Event()

                async def blocked():
                    entered.set()
                    await finish.wait()

                async def connect(*, port=5555):
                    if port == 46387:
                        if stage == 'alternate':
                            await blocked()
                            raise Refused('phone_adb', 'The saved key was rejected.', reason='authentication_failed')
                        return True
                    if adb.switch_to_5555.await_count:
                        await blocked()
                    return False

                async def switch(*, before_dispatch):
                    before_dispatch()
                    if stage == 'switch':
                        await blocked()
                        raise Refused('phone_adb', 'The 5555 switch failed.')
                    return True

                adb.connect = AsyncMock(side_effect=connect)
                adb.switch_to_5555 = AsyncMock(side_effect=switch)
                tab = f'{len(self.view.selections):032x}'
                pending = asyncio.create_task(self.view.request({'action': 'frame', 'phone': 'phone',
                                                                 'view': tab, 'lifetime': 1, 'refresh': True}))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertEqual(await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2}),
                                     {'done': True})
                finally:
                    finish.set()
                with self.assertRaises(Refused) as failure:
                    await pending
                self.assertEqual(failure.exception.code, 'stale_view')
                self.assertGreaterEqual(adb.stop.call_count, 2)

    async def test_fold_stream_retires_on_a_same_size_active_panel_switch(self):
        fold = self.paired_fold()
        panel = (0, 1000)

        async def shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            self.calls.append(command)
            if command == DISPLAY_QUERY:
                return display_listing(display_row(*panel, size=(360, 640)))
            self.assertEqual(command, f'screencap -p -d {panel[1]}')
            return PNG

        self.adb.shell.side_effect = shell
        tab, session = 'a' * 32, object()
        doc = {'action': 'frame', 'phone': fold.name, 'view': tab, 'lifetime': 1, 'stream': True}
        first = await self.view.request({**doc, 'refresh': True}, session=session)
        frame_key = (fold.name, tab)
        stream = self.view.streams[frame_key]
        self.assertEqual(stream.display.panel, (0, '1000'))
        self.assertEqual(await self.view.capture_stream(stream, 0), (PNG, (360, 640)))
        self.assertEqual(self.calls[-3:], [DISPLAY_QUERY, 'screencap -p -d 1000', DISPLAY_QUERY])

        panel = (1, 1001)
        with self.assertRaises(Refused) as error:
            await self.view.capture_stream(stream, 0)
        self.assertEqual((error.exception.code, error.exception.details['reason']), ('stale_view', 'display_changed'))
        self.assertNotIn(frame_key, self.view.frames)
        self.assertNotIn(frame_key, self.view.streams)

        second = await self.view.request(doc, session=session)
        self.assertNotEqual(second['frame']['stream_id'], first['frame']['stream_id'])
        self.assertNotEqual(second['frame']['epoch'], first['frame']['epoch'])
        self.assertEqual(self.view.streams[frame_key].display.panel, (1, '1001'))

    async def test_rotate_fence_waits_across_vnc_and_deadline_for_a_stable_default_display(self):
        fold = self.paired_fold()
        first, second = {'view': 'a' * 32, 'lifetime': 1}, {'view': 'b' * 32, 'lifetime': 1}
        now = 10
        fold.control.clock = lambda: now
        rotation, size, picture = 0, (360, 640), PNG
        after_capture = None
        readback = 'dumpsys window displays'

        async def shell(command, *, before_dispatch, **options):
            nonlocal rotation
            await adb_admit(before_dispatch, **options)
            self.calls.append(command)
            if command == readback:
                return (f'Display: mDisplayId=7\n cur=640x360 mRotation=1\n'
                        f'Display: mDisplayId=0\n cur={size[0]}x{size[1]} mRotation={rotation}\n').encode()
            if command == DISPLAY_QUERY:
                return display_listing(display_row(size=size, rotation=rotation))
            if command == 'screencap -p -d 1000':
                if after_capture is not None:
                    rotation = after_capture
                return picture
            if command == 'cmd window user-rotation lock 1':
                fold.route = 'vnc'  # the write was admitted before the selected transport changed
            return b''

        async def ask(action, **fields):
            return await self.view.request({'action': action, 'phone': 'phone', **fields})

        self.adb.shell.side_effect = shell
        await ask('takeover')
        old = (await ask('frame', refresh=True, **first))['frame']['epoch']
        other = (await ask('frame', refresh=True, **second))['frame']['epoch']
        capturing, finish_capture = asyncio.Event(), asyncio.Event()

        async def capture():
            capturing.set()
            await finish_capture.wait()
            return PNG, 360, 640

        fold.vnc.screenshot.side_effect = capture
        fold.route = 'vnc'
        in_progress = asyncio.create_task(ask('frame', **second))
        try:
            await asyncio.wait_for(capturing.wait(), 2)
            fold.route = 'adb'
            with self.assertRaises(Refused) as interrupted:
                await ask('rotate', epoch=old, **first)
            now += 10
        finally:
            finish_capture.set()
            late_vnc = await in_progress
        self.assertEqual(interrupted.exception.code, 'stale_view')
        self.assertIn('cmd window user-rotation lock 1', self.calls)
        self.assertEqual((late_vnc['status'], late_vnc['route'], late_vnc['frame']), ('rotating', 'vnc', None))
        vnc = await ask('frame', **second)
        self.assertEqual((vnc['status'], vnc['route'], vnc['frame']), ('rotating', 'vnc', None))
        self.assertEqual(fold.vnc.screenshot.await_count, 1)
        fold.route = 'adb'
        with self.assertRaises(Refused) as stale:
            await ask('key', key='home', epoch=other, **second)
        self.assertEqual(stale.exception.code, 'stale_view')

        rotation, size = 1, (640, 360)
        self.assertEqual((await ask('frame', **second))['status'], 'rotating')  # PNG still portrait
        picture = PNG[:16] + struct.pack('>II', *size)
        after_capture = 2
        self.assertEqual((await ask('frame', **first))['status'], 'rotating')  # rotation changed during capture
        rotation, after_capture = 1, None
        ready = await ask('frame', **second)
        self.assertEqual((ready['status'], ready['route']), ('ready', 'adb'))
        self.assertEqual((ready['frame']['width'], ready['frame']['height']), size)
        self.assertNotEqual(ready['frame']['epoch'], other)
        self.assertEqual(self.calls[-5:], [readback, DISPLAY_QUERY, 'screencap -p -d 1000', DISPLAY_QUERY, readback])

    async def test_rotate_can_report_a_verified_unchanged_display_after_the_deadline(self):
        now = 10
        self.dev.control.clock = lambda: now
        first = {'view': 'a' * 32, 'lifetime': 1}
        original_shell = self.adb.shell.side_effect

        async def shell(command, *, before_dispatch, **options):
            result = await original_shell(command, before_dispatch=before_dispatch, **options)
            if command == 'dumpsys window displays':
                return b'Display: mDisplayId=0\n cur=360x640 mRotation=0\n'
            return result

        self.adb.shell.side_effect = shell
        await self.ask('takeover')
        token = (await self.ask('frame', refresh=True, **first))['frame']['epoch']
        self.assertEqual(await self.ask('rotate', epoch=token, **first), {'done': True})
        self.assertEqual((await self.ask('frame', **first))['status'], 'rotating')
        now += 10
        frame = await self.ask('frame', **first)
        self.assertEqual((frame['status'], frame['rotation']), ('ready', 'unchanged'))
        self.assertNotEqual(frame['frame']['epoch'], token)
        self.assertEqual(self.calls[-3:], ['dumpsys window displays', 'screencap -p', 'dumpsys window displays'])

    async def test_rotate_addresses_the_inner_panel_and_confirms_its_picture(self):
        self.paired_fold()
        fields = {'view': 'a' * 32, 'lifetime': 1}
        rotation = 0

        async def shell(command, *, before_dispatch, **options):
            nonlocal rotation
            await adb_admit(before_dispatch, **options)
            self.calls.append(command)
            size = (1968, 2184) if rotation == 0 else (2184, 1968)
            if command == DISPLAY_QUERY:
                return display_listing(display_row(state='OFF'), display_row(1, 1001, size, rotation))
            if command == 'dumpsys window displays':
                return (f'Display: mDisplayId=0\n cur=1080x2520 mRotation=0\n'
                        f'Display: mDisplayId=1\n cur={size[0]}x{size[1]} mRotation={rotation}\n').encode()
            if command == 'screencap -p -d 1001':
                return PNG[:16] + struct.pack('>II', *size)
            if command == 'cmd window user-rotation -d 1 lock 1':
                rotation = 1
                return b''
            raise AssertionError(command)

        async def ask(action, **body):
            return await self.view.request({'action': action, 'phone': 'phone', **body})

        self.adb.shell.side_effect = shell
        await ask('takeover')
        first = (await ask('frame', refresh=True, **fields))['frame']
        self.assertTrue((await ask('rotate', epoch=first['epoch'], **fields))['done'])
        self.assertIn('cmd window user-rotation -d 1 lock 1', self.calls)
        second = (await ask('frame', **fields))['frame']
        self.assertEqual((second['width'], second['height']), (2184, 1968))
        self.assertNotEqual(second['epoch'], first['epoch'])

    async def test_fold_rotate_waits_when_the_captured_rotation_disagrees_with_window_manager(self):
        self.paired_fold()
        fields = {'phone': 'phone', 'view': 'a' * 32, 'lifetime': 1}
        window_rotation = display_rotation = 0

        async def shell(command, *, before_dispatch, **options):
            nonlocal window_rotation
            await adb_admit(before_dispatch, **options)
            if command == DISPLAY_QUERY:
                return display_listing(display_row(size=(360, 640), rotation=display_rotation))
            if command == 'dumpsys window displays':
                return f'Display: mDisplayId=0\n cur=360x640 mRotation={window_rotation}\n'.encode()
            if command == 'screencap -p -d 1000':
                return PNG
            if command == 'cmd window user-rotation lock 1':
                window_rotation = 1
                return b''
            raise AssertionError(command)

        self.adb.shell.side_effect = shell
        await self.view.request({'action': 'takeover', 'phone': 'phone'})
        request = {'action': 'frame', **fields}
        token = (await self.view.request({**request, 'refresh': True}))['frame']['epoch']
        await self.view.request({'action': 'rotate', **fields, 'epoch': token})
        self.assertEqual((await self.view.request(request))['status'], 'rotating')
        display_rotation = 1
        self.assertEqual((await self.view.request(request))['status'], 'ready')

    async def test_frame_deadline_applies_only_to_fold_adb_capture(self):
        fold = self.paired_fold()
        for name, route in (('dev phone', 'adb'), ('phone', 'vnc'), ('phone', 'adb')):
            with self.subTest(phone=name, route=route):
                entered, finish = asyncio.Event(), asyncio.Event()
                fold.route = route
                phone = self.controller.phones[name]
                method = 'screenshot' if route == 'vnc' else ('capture_display_picture' if name == 'phone' else 'capture')
                target = fold.vnc if route == 'vnc' else phone
                original = getattr(target, method)

                async def wait_capture(*args, **kwargs):
                    entered.set()
                    await finish.wait()
                    if route == 'vnc':
                        return PNG, 360, 640
                    return await original(*args, **kwargs)

                deadline = 0.025
                hook = patch.object(target, method, side_effect=wait_capture)
                with hook, patch('ce_browser_ctl.phone_view.FRAME_TIMEOUT', deadline):
                    request = asyncio.create_task(self.view.request({'action': 'frame', 'phone': name}))
                    self.addCleanup(request.cancel)
                    await asyncio.wait_for(entered.wait(), 1)
                    if name == 'phone' and route == 'adb':
                        with self.assertRaises(Refused) as refused:
                            await asyncio.wait_for(request, 1)
                        self.assertEqual(refused.exception.code, 'phone_frame_timeout')
                    else:
                        done, _ = await asyncio.wait({request}, timeout=deadline * 2)
                        self.assertFalse(done)
                        finish.set()
                        self.assertEqual((await request)['status'], 'ready')

    async def test_drafts_are_validated_whole_and_use_one_adb_text_call_on_each_phone(self):
        fold = self.paired_fold()
        await self.ask('takeover')
        fold.owner_change('takeover')
        for index, phone in enumerate(('dev phone', 'phone'), start=1):
            fields = {'phone': phone, 'view': 'a' * 32, 'lifetime': index}
            reply = await self.view.request({'action': 'frame', 'refresh': True, **fields})
            self.assertEqual(reply['route'], 'adb')
            fields['epoch'] = reply['frame']['epoch']
            with self.subTest(phone=phone):
                for draft in ('%', ' ' + string.punctuation, ' ' * 4000):
                    before = len(self.calls)
                    reply = await self.view.request({'action': 'type_draft', 'text': draft, **fields})
                    self.assertEqual(reply, {'done': True})
                    self.assertEqual(len(self.calls), before + 1)
                    self.assertEqual(shlex.split(self.calls[-1]), ['input', 'text', draft.replace(' ', '%s')])
                before = list(self.calls)
                for draft, code in (('', 'invalid'), ('q' * 4001, 'invalid'), ('q\n', 'phone_text_unsupported'),
                                    ('qé', 'phone_text_unsupported'), ('%s' * 2000, 'phone_text_percent_s')):
                    with self.assertRaises(Refused) as rejected:
                        await self.view.request({'action': 'type_draft', 'text': draft, **fields})
                    self.assertEqual(rejected.exception.code, code)
                    if code == 'phone_text_percent_s':
                        self.assertEqual(str(rejected.exception), PERCENT_S_NOTE)
                self.assertEqual(await self.view.request({'action': 'key', 'key': 'tab', **fields}), {'done': True})
                self.assertEqual(self.calls, before + ['input keyevent KEYCODE_TAB'])

    async def test_draft_close_before_dispatch_and_failure_after_dispatch_have_distinct_results(self):
        await self.ask('takeover')
        tab = 'a' * 32
        token = (await self.ask('frame', view=tab, lifetime=1, refresh=True))['frame']['epoch']
        entered, release = asyncio.Event(), asyncio.Event()
        shell = self.adb.shell.side_effect

        async def deferred(command, *, before_dispatch, **options):
            if command != 'screencap -p':
                entered.set()
                await release.wait()
            await shell(command, before_dispatch=before_dispatch, **options)
            if command != 'screencap -p':
                raise Refused('phone_adb', 'The acknowledgement timed out.')
            return PNG

        self.adb.shell.side_effect = deferred
        send = asyncio.create_task(self.ask('type_draft', view=tab, lifetime=1, epoch=token, text='whole draft'))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2})
        finally:
            release.set()
            with self.assertRaises(Refused) as before_write:
                await send
        self.assertEqual(before_write.exception.code, 'stale_view')
        self.assertNotIn('input text whole%sdraft', self.calls)

        token = (await self.ask('frame', view=tab, lifetime=3, refresh=True))['frame']['epoch']
        with self.assertRaises(Refused) as after_write:
            await self.ask('type_draft', view=tab, lifetime=3, epoch=token, text='whole draft')
        self.assertEqual(after_write.exception.code, 'phone_text_unknown')
        self.assertEqual(self.calls.count('input text whole%sdraft'), 1)

    async def test_picker_exposes_the_dev_phone_and_only_includes_a_paired_fold(self):
        expected = {'name': 'dev phone', 'platform': 'Android 15'}
        self.assertEqual(await self.view.request({'action': 'list'}), {'phones': [expected]})
        self.fold.adb.paired.return_value = True
        self.assertEqual(await self.view.request({'action': 'list'}), {'phones': [expected, {'name': 'phone'}]})
        self.adb.connect.assert_not_awaited()

    async def test_frame_observes_an_agent_without_taking_its_lease_and_input_requires_takeover(self):
        agent = Session('agent', SimpleNamespace(kind='orca_agent'), identity={'role': 'Scout'})
        self.dev.control.acquire(agent, 'test')
        lease = self.dev.control.lease
        result = await self.ask('frame')
        self.assertEqual((result['status'], result['mode']), ('ready', 'agents'))
        self.assertEqual(result['agent_label'], 'Scout')
        frame = result['frame']
        self.assertEqual((frame['width'], frame['height']), (360, 640))
        self.assertIs(self.dev.control.lease, lease)
        with self.assertRaises(Refused) as failure:
            await self.ask('key', key='home', epoch=frame['epoch'])
        self.assertEqual(failure.exception.code, 'owner_control')
        owner = await self.ask('takeover')
        self.assertEqual(owner, {'mode': 'owner', 'control_version': self.dev.control.epoch})
        self.assertIsNone(self.dev.control.lease)
        with self.assertRaises(Refused) as failure:
            await self.ask('key', key='home', epoch=frame['epoch'])
        self.assertEqual(failure.exception.code, 'stale_view')
        fresh = await self.ask('frame')
        self.assertEqual(fresh['control_version'], owner['control_version'])
        self.assertNotIn('agent_label', fresh)
        self.assertEqual(await self.ask('key', key='home', epoch=fresh['frame']['epoch']), {'done': True})
        self.assertEqual(self.calls[-1], 'input keyevent KEYCODE_HOME')

    async def test_frame_starts_device_on_demand_and_a_stop_leaves_it_alone(self):
        self.ready.unlink()
        self.adb.connect.return_value = False
        starting = await self.ask('frame')
        self.assertEqual(starting, {'mode': 'agents', 'control_version': self.dev.control.epoch,
                                   'status': 'starting', 'frame': None})
        self.adb.connect.assert_awaited_once()
        stopped = await self.ask('stop')
        self.assertEqual(stopped, {'mode': 'stopped', 'control_version': self.dev.control.epoch})
        self.assertEqual(await self.ask('frame'), {**stopped, 'status': 'offline', 'frame': None})
        self.adb.connect.assert_awaited_once()

    async def test_a_delayed_resume_cannot_undo_stop_but_a_fresh_resume_works(self):
        await self.ask('takeover')
        old_version = self.dev.control.epoch
        waiting, admit = asyncio.Event(), asyncio.Event()

        async def delayed_resume():
            waiting.set()
            await admit.wait()
            await self.ask('resume', control_version=old_version)

        resume = asyncio.create_task(delayed_resume())
        await asyncio.wait_for(waiting.wait(), 2)
        stopped = await self.ask('stop')
        admit.set()
        with self.assertRaises(Refused) as rejected:
            await resume
        self.assertEqual(rejected.exception.code, 'stale_control')
        self.assertEqual(self.dev.control.mode, 'stopped')
        stopped_frame = await self.ask('frame')
        self.assertEqual(stopped_frame['control_version'], stopped['control_version'])
        self.assertNotEqual(stopped['control_version'], old_version)
        self.assertEqual(stopped_frame['mode'], 'stopped')
        self.assertIsNone(stopped_frame['frame'])
        with self.assertRaises(Refused) as unversioned:
            await self.ask('resume')
        self.assertEqual(unversioned.exception.code, 'invalid')
        self.assertEqual(self.dev.control.mode, 'stopped')
        resumed = await self.ask('resume', control_version=stopped_frame['control_version'])
        self.assertEqual(resumed['mode'], 'agents')

    async def test_phone_view_admits_only_navigation_keys_and_pointer_input(self):
        await self.ask('takeover')
        token = (await self.ask('frame'))['frame']['epoch']
        for key, expected in (('back', 'KEYCODE_BACK'), ('home', 'KEYCODE_HOME'), ('recents', 'KEYCODE_APP_SWITCH')):
            with self.subTest(key=key):
                self.assertEqual(await self.ask('key', key=key, epoch=token), {'done': True})
                self.assertEqual(self.calls[-1], 'input keyevent ' + expected)
        self.assertEqual(await self.ask('tap', epoch=token, x=1, y=2), {'done': True})
        self.assertEqual(self.calls[-1], 'input tap 1 2')
        self.assertEqual(await self.ask('swipe', epoch=token, x=5, y=6, end_x=20, end_y=30), {'done': True})
        self.assertEqual(self.calls[-1], 'input swipe 5 6 20 30')
        before = list(self.calls)
        for action, fields in (('rotate', {}), ('type', {'text': 'draft'}), ('key', {'key': 'enter'})):
            with self.subTest(action=action), self.assertRaises(Refused) as rejected:
                await self.ask(action, epoch=token, **fields)
            self.assertEqual(rejected.exception.code, 'invalid')
        self.assertEqual(self.calls, before)

    async def test_vnc_capture_does_not_hold_input_and_cannot_publish_after_stop(self):
        self.dev.route_name = Mock(return_value='vnc')
        capture_started, release_capture = asyncio.Event(), asyncio.Event()

        async def capture():
            capture_started.set()
            await release_capture.wait()
            return PNG, 360, 640

        self.dev.vnc = SimpleNamespace(screenshot=AsyncMock(return_value=(PNG, 360, 640)))
        await self.ask('takeover')
        epoch = (await self.ask('frame'))['frame']['epoch']
        self.dev.vnc.screenshot.side_effect = capture
        frame = asyncio.create_task(self.ask('frame'))
        self.addCleanup(frame.cancel)
        await asyncio.wait_for(capture_started.wait(), 2)
        key = await asyncio.wait_for(self.ask('key', key='home', epoch=epoch), 2)
        self.assertEqual(key, {'done': True})
        self.assertEqual(self.calls[-1], 'input keyevent KEYCODE_HOME')
        await self.ask('stop')
        release_capture.set()
        with self.assertRaises(Refused) as refused:
            await frame
        self.assertEqual(refused.exception.code, 'phone_interrupted')

    async def test_close_cannot_publish_an_in_progress_vnc_picture(self):
        self.dev.route_name = Mock(return_value='vnc')
        tab = 'a' * 32
        capturing, resume = asyncio.Event(), asyncio.Event()

        async def capture():
            capturing.set()
            await resume.wait()
            return PNG, 360, 640

        self.dev.vnc = SimpleNamespace(screenshot=AsyncMock(side_effect=capture))
        frame = asyncio.create_task(self.ask('frame', view=tab, lifetime=1, refresh=True))
        self.addCleanup(frame.cancel)
        await asyncio.wait_for(capturing.wait(), 2)
        await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2})
        resume.set()
        with self.assertRaises(Refused) as refused:
            await frame
        self.assertEqual(refused.exception.code, 'stale_view')
        self.assertNotIn(('dev phone', tab), self.view.frames)
        reopened = await self.ask('frame', view=tab, lifetime=3, refresh=True)
        self.assertEqual(reopened['status'], 'ready')

    async def test_takeover_reconnects_the_vnc_route_the_owner_was_viewing(self):
        self.dev.route_name = Mock(return_value='vnc')
        self.dev.vnc = SimpleNamespace(screenshot=AsyncMock(return_value=(PNG, 360, 640)))
        await self.ask('frame')
        await self.ask('takeover')
        self.ready.unlink()

        async def reconnect(view, args):
            self.ready.touch()
            return True

        self.dev.connect_route = AsyncMock(side_effect=reconnect)
        frame = await self.ask('frame')
        self.assertEqual(frame['status'], 'ready')
        self.dev.connect_route.assert_awaited_once_with(self.view.views['dev phone'], {'route': 'vnc'})

    async def test_owner_typing_uses_one_character_and_requires_the_reopened_view_frame(self):
        await self.ask('takeover')
        first_view, second_view = 'a' * 32, 'b' * 32
        old = (await self.ask('frame', view=first_view, lifetime=1, refresh=True))['frame']['epoch']
        other = (await self.ask('frame', view=second_view, lifetime=1, refresh=True))['frame']['epoch']
        self.assertNotEqual(old, other)
        self.assertEqual(await self.ask('type', view=first_view, lifetime=1, text='a', epoch=old), {'done': True})
        fresh = (await self.ask('frame', view=first_view, lifetime=2, refresh=True))['frame']['epoch']
        self.assertNotEqual(old, fresh)
        with self.assertRaises(Refused) as rejected:
            await self.ask('type', view=first_view, lifetime=2, text='x', epoch=old)
        self.assertEqual(rejected.exception.code, 'stale_view')
        self.assertEqual(await self.ask('type', view=second_view, lifetime=1, text='b', epoch=other), {'done': True})
        before = list(self.calls)
        with self.assertRaises(Refused):
            await self.ask('type', view=first_view, lifetime=2, text='xy', epoch=fresh)
        self.assertEqual(self.calls, before)
        self.assertEqual(await self.ask('type', view=first_view, lifetime=2, text='x', epoch=fresh), {'done': True})
        self.assertEqual(self.calls[-1], 'input text x')

    async def test_failed_frame_clears_the_token_before_a_waiting_key(self):
        await self.ask('takeover')
        old = (await self.ask('frame'))['frame']['epoch']
        capture_started, release_capture, input_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
        shell = self.adb.shell.side_effect

        async def failed_capture(command, *, before_dispatch, **options):
            if command != 'screencap -p':
                return await shell(command, before_dispatch=before_dispatch, **options)
            before_dispatch()
            capture_started.set()
            await release_capture.wait()
            raise Refused('phone_adb', 'Capture failed.')

        async def type_behind_capture():
            input_waiting.set()
            return await self.ask('type', text='x', epoch=old)

        self.adb.shell.side_effect = failed_capture
        frame = asyncio.create_task(self.ask('frame'))
        await asyncio.wait_for(capture_started.wait(), 2)
        queued = asyncio.create_task(type_behind_capture())
        await asyncio.wait_for(input_waiting.wait(), 2)
        release_capture.set()
        with self.assertRaises(Refused) as failed:
            await frame
        self.assertEqual(failed.exception.code, 'phone_adb')
        with self.assertRaises(Refused) as rejected:
            await queued
        self.assertEqual(rejected.exception.code, 'stale_view')
        self.assertEqual(self.adb.shell.await_count, 2)
        self.adb.shell.side_effect = shell
        fresh = (await self.ask('frame'))['frame']['epoch']
        self.assertNotEqual(old, fresh)
        self.assertEqual(await self.ask('type', text='x', epoch=fresh), {'done': True})
        self.assertEqual(self.calls[-1], 'input text x')

    async def test_phone_switch_revokes_input_queued_for_the_previous_phone(self):
        await self.ask('takeover')
        fold_state = self.ready.parent / 'fold'
        fold_state.mkdir()
        fold = Phone(Config(state=fold_state), adb=self.adb, ready=self.ready)
        self.adb.paired = Mock(return_value=True)
        self.controller.phones['phone'] = fold
        tab = 'a' * 32
        token = (await self.ask('frame', view=tab, lifetime=1, refresh=True))['frame']['epoch']
        waiting = asyncio.Event()

        async def old_key():
            waiting.set()
            return await self.ask('type', view=tab, lifetime=1, text='x', epoch=token)

        async with self.dev.control.lock:
            queued = asyncio.create_task(old_key())
            await asyncio.wait_for(waiting.wait(), 2)
            await self.view.request({'action': 'frame', 'phone': 'phone', 'view': tab, 'lifetime': 2, 'refresh': True})

        with self.assertRaises(Refused) as rejected:
            await queued
        self.assertEqual(rejected.exception.code, 'stale_view')
        self.assertNotIn('input text x', self.calls)

    async def test_close_invalidates_an_admitted_key_before_adb_dispatch(self):
        await self.ask('takeover')
        tab = 'a' * 32
        token = (await self.ask('frame', view=tab, lifetime=1, refresh=True))['frame']['epoch']
        waiting, dispatch = asyncio.Event(), asyncio.Event()
        shell = self.adb.shell.side_effect

        async def delayed_shell(command, *, before_dispatch, **options):
            waiting.set()
            await dispatch.wait()
            return await shell(command, before_dispatch=before_dispatch, **options)

        self.adb.shell.side_effect = delayed_shell
        queued = asyncio.create_task(self.ask('type', view=tab, lifetime=1, text='x', epoch=token))
        await asyncio.wait_for(waiting.wait(), 2)
        await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2})
        dispatch.set()

        with self.assertRaises(Refused) as rejected:
            await queued
        self.assertEqual(rejected.exception.code, 'stale_view')
        self.assertNotIn('input text x', self.calls)

        with self.assertRaises(Refused) as late:
            await self.ask('frame', view=tab, lifetime=1, refresh=True)
        self.assertEqual(late.exception.code, 'stale_view')
        self.adb.shell.side_effect = shell
        fresh = (await self.ask('frame', view=tab, lifetime=3, refresh=True))['frame']['epoch']
        await self.view.request({'action': 'close', 'view': tab, 'lifetime': 2})
        self.assertEqual(await self.ask('type', view=tab, lifetime=3, text='y', epoch=fresh), {'done': True})

    async def test_a_second_tabs_resize_cannot_revalidate_an_old_picture(self):
        await self.ask('takeover')
        first, second = 'a' * 32, 'b' * 32
        picture = PNG

        async def shell(command, *, before_dispatch, **options):
            before_dispatch()
            self.calls.append(command)
            return picture if command == 'screencap -p' else b''

        self.adb.shell.side_effect = shell
        token = (await self.ask('frame', view=first, lifetime=1, refresh=True))['frame']['epoch']
        picture = PNG[:16] + struct.pack('>II', 640, 360)
        await self.ask('frame', view=second, lifetime=1, refresh=True)
        with self.assertRaises(Refused):
            await self.ask('tap', view=first, lifetime=1, epoch=token, x=1, y=2)
        picture = PNG
        await self.ask('frame', view=second, lifetime=1)

        with self.assertRaises(Refused) as rejected:
            await self.ask('tap', view=first, lifetime=1, epoch=token, x=1, y=2)
        self.assertEqual(rejected.exception.code, 'stale_view')
        self.assertNotIn('input tap 1 2', self.calls)

    async def test_unavailable_route_stays_on_its_selected_transport(self):
        self.ready.unlink()
        self.dev.route_name = Mock()
        self.dev.connect_route = AsyncMock(return_value=False)
        for route in ('adb', 'vnc'):
            with self.subTest(route=route):
                self.dev.route_name.return_value = route
                self.dev.connect_route.reset_mock()
                reply = await self.ask('frame')
                self.assertIsNone(reply['frame'])
                self.dev.connect_route.assert_awaited_once_with(self.view.views['dev phone'], {'route': route})

    async def test_viewer_failed_adb_connect_journals_the_cause_once_and_stays_offline(self):
        fold = self.paired_fold()
        fold.adb.generation.return_value = None
        fold.adb.connect.return_value = False
        fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='adb_transport',
                                         reason='transport_refused')
        fold.vnc.reset = AsyncMock()
        doc = {'action': 'frame', 'phone': 'phone'}
        for _ in range(3):
            self.assertEqual((await self.view.request(doc))['status'], 'offline')
        self.controller.journal.assert_called_once_with(
            op='phone.owner.failure', principal='owner_viewer', kind='connect',
            outcome='refused:phone_adb', detail='phone=phone phase=adb_transport reason=transport_refused',
        )

    async def test_paired_owner_view_remains_offline_after_exact_5555_refusal(self):
        fold = self.paired_fold()
        fold.adb.generation.return_value = None
        fold.adb.connect.return_value = False
        fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                          reason='connection_refused')
        fold.vnc.reset = AsyncMock()
        doc = {'action': 'frame', 'phone': 'phone'}
        for _ in range(2):
            self.assertEqual((await self.view.request(doc))['status'], 'offline')
        self.controller.journal.assert_called_once_with(
            op='phone.owner.failure', principal='owner_viewer', kind='connect',
            outcome='refused:phone_adb', detail='phone=phone phase=connect_port reason=connection_refused',
        )

    async def test_stop_interrupts_the_selected_vnc_reconnect(self):
        self.ready.unlink()
        self.dev.route_name = Mock(return_value='vnc')
        entered = asyncio.Event()

        async def reconnect(view, options):
            self.assertEqual(options, {'route': 'vnc'})
            entered.set()
            await asyncio.Future()

        self.dev.connect_route = AsyncMock(side_effect=reconnect)
        waiting = asyncio.create_task(self.ask('frame'))
        await asyncio.wait_for(entered.wait(), 2)
        await self.ask('stop')
        with self.assertRaises(Refused) as refused:
            await waiting
        self.assertEqual(refused.exception.code, 'phone_interrupted')
        self.dev.connect_route.assert_awaited_once()
        self.assertIsNone(self.dev.active)

    async def test_stop_interrupts_in_flight_phone_input(self):
        await self.ask('takeover')
        token = (await self.ask('frame'))['frame']['epoch']
        entered = asyncio.Event()

        async def interrupted(command, *, before_dispatch):
            before_dispatch()
            entered.set()
            await asyncio.Future()

        self.adb.shell.side_effect = interrupted
        operation = asyncio.create_task(self.ask('key', key='recents', epoch=token))
        await asyncio.wait_for(entered.wait(), 2)
        await self.ask('stop')
        with self.assertRaises(Refused) as failure:
            await operation
        self.assertEqual(failure.exception.code, 'phone_interrupted')
        self.assertIsNone(self.dev.active)
        self.adb.interrupt.assert_called()

    async def assert_vnc_frame_releases_input_lock(self, *, reconnect):
        capture_started = asyncio.Event()
        release_capture = asyncio.Event()

        async def capture(*_args):
            capture_started.set()
            await release_capture.wait()
            return PNG, 360, 640

        async def prior_screenshot(view, action, args, epoch, check):
            await capture()
            return self.dev.observed_screenshot(view, PNG, 360, 640, epoch)

        self.dev.vnc = SimpleNamespace(screenshot=AsyncMock(side_effect=capture))
        self.dev.action = prior_screenshot
        if reconnect:
            self.dev.route_name = Mock(return_value='vnc')
            self.ready.unlink()

            async def connect(*_args):
                self.ready.touch()
                return True

            self.dev.connect_route = connect
            frame = asyncio.create_task(self.ask('frame'))
        else:
            self.dev.route_name = Mock(return_value='adb')
            async with self.dev.control.lock:
                frame = asyncio.create_task(self.ask('frame'))
                await asyncio.sleep(0)
                self.dev.route_name.return_value = 'vnc'
        self.addCleanup(frame.cancel)
        try:
            await asyncio.wait_for(capture_started.wait(), 2)
            self.assertFalse(self.dev.control.lock.locked())
        finally:
            release_capture.set()
            result = await frame
        self.assertEqual(result['status'], 'ready')
        self.dev.vnc.screenshot.assert_awaited_once()

    async def test_vnc_reconnect_releases_input_lock_before_capture(self):
        await self.assert_vnc_frame_releases_input_lock(reconnect=True)

    async def test_frame_queued_before_route_change_releases_input_lock_for_vnc_capture(self):
        await self.assert_vnc_frame_releases_input_lock(reconnect=False)

    async def test_sharp_picture_returns_to_requester_ahead_of_a_queued_saver_frame(self):
        self.dev.route_name = Mock(return_value='vnc')
        vnc = self.dev.vnc = SimpleNamespace(profile='saver', requested_profile='saver', sharp_shown=False)
        started, ready = asyncio.Event(), asyncio.Event()

        def stop():
            self.ready.unlink(missing_ok=True)

        async def connect(_view, args):
            vnc.profile = args.get('profile', vnc.requested_profile)
            if vnc.profile == 'sharp':
                started.set()
                await ready.wait()
            self.ready.touch()
            return True

        async def picture(*, jpeg=False):
            return (b'jpeg', 270, 630) if jpeg else (PNG, 540, 1260)

        vnc.stop = Mock(side_effect=stop)
        vnc.screenshot = AsyncMock(side_effect=picture)
        self.dev.connect_route = AsyncMock(side_effect=connect)
        await self.ask('takeover')
        one = {'view': 'a' * 32, 'lifetime': 1}
        two = {'view': 'b' * 32, 'lifetime': 1}
        before = await self.ask('frame', refresh=True, **one)
        self.assertEqual((before['vnc_profile'], before['frame']['mime']), ('saver', 'image/jpeg'))
        sharp = asyncio.create_task(self.ask('profile', profile='sharp', epoch=before['frame']['epoch'], **one))
        self.addCleanup(sharp.cancel)
        await asyncio.wait_for(started.wait(), 2)
        waiting = asyncio.create_task(self.ask('frame', refresh=True, **two))
        self.addCleanup(waiting.cancel)
        await asyncio.sleep(0)
        ready.set()

        result = await sharp
        self.assertEqual((result['frame']['width'], result['frame']['height']), (540, 1260))
        auto = await waiting
        self.assertEqual((auto['vnc_profile'], auto['frame']['width'], auto['frame']['height']), ('saver', 270, 630))
        for rejected_token in (before['frame']['epoch'], result['frame']['epoch']):
            with self.assertRaises(Refused) as rejected:
                await self.ask('tap', epoch=rejected_token, x=1, y=1, **one)
            self.assertEqual(rejected.exception.code, 'stale_view')
        self.assertEqual(vnc.screenshot.await_count, 3)
        self.assertEqual([call.args[1] for call in self.dev.connect_route.await_args_list],
                         [{'route': 'vnc', 'profile': 'sharp'}, {'route': 'vnc'}])

    async def test_close_cancels_sharp_start_and_stops_the_temporary_stream(self):
        self.dev.route_name = Mock(return_value='vnc')
        vnc = self.dev.vnc = SimpleNamespace(profile='saver', sharp_shown=False)
        starting = asyncio.Event()

        async def connect(_view, _args):
            vnc.profile = 'sharp'
            starting.set()
            await asyncio.Future()

        vnc.stop = Mock(side_effect=lambda: self.ready.unlink(missing_ok=True))
        vnc.screenshot = AsyncMock(return_value=(b'jpeg', 270, 630))
        self.dev.connect_route = AsyncMock(side_effect=connect)
        await self.ask('takeover')
        scope = {'view': 'a' * 32, 'lifetime': 1}
        before = await self.ask('frame', refresh=True, **scope)
        sharp = asyncio.create_task(self.ask('profile', profile='sharp', epoch=before['frame']['epoch'], **scope))
        self.addCleanup(sharp.cancel)
        await asyncio.wait_for(starting.wait(), 2)
        await self.view.request({'action': 'close', **scope, 'lifetime': 2})
        with self.assertRaises(Refused) as refused:
            await asyncio.wait_for(asyncio.shield(sharp), 0.2)
        self.assertEqual(refused.exception.code, 'stale_view')
        vnc.stop.assert_called_once_with()
        self.assertIsNone(self.dev.generation())

    async def test_api_is_post_only_and_serves_the_main_viewer(self):
        self.assertIs(API[('POST', '/api/phone')], api_phone)
        self.assertNotIn(('GET', '/api/phone'), API)
        app = SimpleNamespace(instance=SimpleNamespace(name='unknown'))
        with self.assertRaises(web.HTTPError) as failure:
            await api_phone(app, None, None, None)
        self.assertEqual(failure.exception.status, 404)

    async def test_pending_rotation_and_fold_vnc_still_validate_before_shared_mutation(self):
        fold = self.paired_fold()
        now = 10
        fold.control.clock = lambda: now
        panel = (0, 1000)
        rotation, size = 0, (360, 640)
        wm_rotation, wm_size = 0, (360, 640)
        hold_command = None
        hold_count = 0
        held = asyncio.Event()
        release = asyncio.Event()

        async def shell(command, *, before_dispatch, **options):
            nonlocal hold_command, hold_count
            await adb_admit(before_dispatch, **options)
            self.calls.append(command)
            if command == hold_command:
                hold_count -= 1
                if hold_count == 0:
                    hold_command = None
                    held.set()
                    await release.wait()
            if command == DISPLAY_QUERY:
                return display_listing(display_row(*panel, size=size, rotation=rotation))
            if command == 'dumpsys window displays':
                return f'Display: mDisplayId=0\n cur={wm_size[0]}x{wm_size[1]} mRotation={wm_rotation}\n'.encode()
            if command == f'screencap -p -d {panel[1]}':
                return PNG[:16] + struct.pack('>II', *size)
            if command == 'cmd window user-rotation lock 1':
                return b''
            raise AssertionError(command)

        self.adb.shell.side_effect = shell
        session = object()
        tab_a, tab_b = 'a' * 31 + '1', 'a' * 31 + '2'
        await self.view.request({'action': 'takeover', 'phone': fold.name})
        first = await self.view.request({'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                         'refresh': True}, session=session)
        view_session = self.view.views[fold.name]
        obs_before = fold.picture_displays[view_session]
        await self.view.request({'action': 'rotate', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                 'epoch': first['frame']['epoch']}, session=session)
        pending_rot = self.view.rotations[fold.name]

        # 1. Stale tab closing during pre-capture display_geometry panel check cannot clear shared self.rotations.
        panel = (1, 1001)
        hold_command, hold_count = DISPLAY_QUERY, 1
        held.clear()
        release.clear()
        stale_panel = asyncio.create_task(self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_b, 'lifetime': 1, 'refresh': True}, session=session,
        ))
        try:
            await asyncio.wait_for(held.wait(), 2)
            await self.view.request({'action': 'close', 'view': tab_b, 'lifetime': 2}, session=session)
        finally:
            release.set()
        with self.assertRaises(Refused) as err1:
            await asyncio.wait_for(stale_panel, 2)
        self.assertEqual(err1.exception.code, 'stale_view')
        self.assertEqual(self.view.rotations.get(fold.name), pending_rot)
        self.assertIs(fold.picture_displays.get(view_session), obs_before)
        self.assertEqual(fold.bounds.get(view_session), (360, 640))

        # 2. Rotation still settling (post-capture dumpsys disagrees) returns rotating without mutating shared bounds/observation.
        panel = (0, 1000)
        rotation, size = 1, (640, 360)
        wm_rotation, wm_size = 1, (640, 360)
        dumpsys_calls = 0
        original_shell = shell

        async def disagreeing_shell(command, *, before_dispatch, **options):
            nonlocal dumpsys_calls
            result = await original_shell(command, before_dispatch=before_dispatch, **options)
            if command == 'dumpsys window displays':
                dumpsys_calls += 1
                if dumpsys_calls == 2:
                    return b'Display: mDisplayId=0\n cur=640x360 mRotation=2\n'
            return result

        self.adb.shell.side_effect = disagreeing_shell
        rotating = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual(rotating['status'], 'rotating')
        self.assertEqual(self.view.rotations.get(fold.name), pending_rot)
        self.assertIs(fold.picture_displays.get(view_session), obs_before)
        self.assertEqual(fold.bounds.get(view_session), (360, 640))

        # 3. Stale tab closing during post-capture dumpsys cannot clear self.rotations or mutate shared bounds/observation.
        self.adb.shell.side_effect = shell
        hold_command, hold_count = 'dumpsys window displays', 2
        held.clear()
        release.clear()
        stale_post = asyncio.create_task(self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_b, 'lifetime': 3, 'refresh': True}, session=session,
        ))
        try:
            await asyncio.wait_for(held.wait(), 2)
            await self.view.request({'action': 'close', 'view': tab_b, 'lifetime': 4}, session=session)
        finally:
            release.set()
        with self.assertRaises(Refused) as err2:
            await asyncio.wait_for(stale_post, 2)
        self.assertEqual(err2.exception.code, 'stale_view')
        self.assertEqual(self.view.rotations.get(fold.name), pending_rot)
        self.assertIs(fold.picture_displays.get(view_session), obs_before)
        self.assertEqual(fold.bounds.get(view_session), (360, 640))

        # Fresh current rotation poll completes cleanly and commits the new bounds & observation.
        ready = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual((ready['status'], ready['frame']['width'], ready['frame']['height']), ('ready', 640, 360))
        self.assertNotIn(fold.name, self.view.rotations)
        self.assertEqual(fold.bounds.get(view_session), (640, 360))
        self.assertEqual(fold.picture_display(view_session).rotation, 1)

        # 4. Owner phone VNC still path refuses eviction + recreation of identical (tab, lifetime) without mutating shared bounds.
        fold.route = 'vnc'
        fold.vnc.view_size = (360, 640)
        fold.vnc.screenshot = AsyncMock(return_value=(PNG, 360, 640))
        tab_evict, tab_pad, tab_keep = 'c' * 31 + '0', 'c' * 31 + 'f', 'c' * 31 + '1'
        await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_evict, 'lifetime': 1, 'refresh': True}, session=session,
        )
        self.view.select(tab_pad, 1, fold.name, session=session, route='vnc')
        vnc_keep = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_keep, 'lifetime': 1, 'refresh': True}, session=session,
        )
        self.assertEqual((vnc_keep['status'], vnc_keep['frame']['width'], vnc_keep['frame']['height']), ('ready', 360, 640))
        geom_vnc_before = self.view.geometry[fold.name]
        vnc_entered, vnc_release = asyncio.Event(), asyncio.Event()

        async def held_vnc_shot():
            vnc_entered.set()
            await vnc_release.wait()
            return PNG[:16] + struct.pack('>II', 640, 360), 640, 360

        fold.vnc.screenshot = AsyncMock(side_effect=held_vnc_shot)
        late_vnc = asyncio.create_task(self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_evict, 'lifetime': 1}, session=session,
        ))
        try:
            await asyncio.wait_for(vnc_entered.wait(), 2)
            for i in range(70):
                if tab_evict not in self.view.selections:
                    break
                self.view.select(f'{i + 100:032x}', 1, fold.name, session=session, route='vnc')
            self.assertNotIn(tab_evict, self.view.selections)
            self.assertIn(tab_keep, self.view.selections)
            self.view.select(tab_evict, 1, fold.name, session=session, route='vnc')
        finally:
            vnc_release.set()
        with self.assertRaises(Refused) as err3:
            await asyncio.wait_for(late_vnc, 2)
        self.assertEqual((err3.exception.code, err3.exception.details.get('reason')), ('stale_view', 'view_unregistered'))
        self.assertEqual(fold.bounds.get(view_session), (360, 640))
        self.assertEqual(self.view.committed_geometry[fold.name], ((360, 640), None))
        self.assertEqual(self.view.geometry[fold.name], geom_vnc_before)
        self.assertEqual(self.view.frames[(fold.name, tab_keep)][1], vnc_keep['frame']['epoch'])

    async def test_fold_preliminary_panel_mismatch_close_during_capture_preserves_peer_rotation(self):
        fold = self.paired_fold()
        now = 10
        fold.control.clock = lambda: now
        panel = (0, 1000)
        rotation, size = 0, (360, 640)
        wm_rotation, wm_size = 0, (360, 640)
        hold_command = None
        held, release = asyncio.Event(), asyncio.Event()
        shell_calls = 0
        max_shell_calls = 40

        async def shell(command, *, before_dispatch, **options):
            nonlocal hold_command, shell_calls
            await adb_admit(before_dispatch, **options)
            shell_calls += 1
            if shell_calls > max_shell_calls:
                raise RuntimeError(f'adb shell exceeded cap {max_shell_calls}')
            self.calls.append(command)
            if command == hold_command:
                hold_command = None
                held.set()
                await release.wait()
            if command == DISPLAY_QUERY:
                return display_listing(display_row(*panel, size=size, rotation=rotation))
            if command == 'dumpsys window displays':
                return f'Display: mDisplayId=0\n cur={wm_size[0]}x{wm_size[1]} mRotation={wm_rotation}\n'.encode()
            if command == f'screencap -p -d {panel[1]}':
                return PNG[:16] + struct.pack('>II', *size)
            if command in ('cmd window user-rotation lock 1', 'cmd window user-rotation lock 2'):
                return b''
            raise AssertionError(command)

        self.adb.shell.side_effect = shell
        session = object()
        tab_a, tab_b = 'd' * 31 + '1', 'd' * 31 + '2'
        await self.view.request({'action': 'takeover', 'phone': fold.name})
        first = await self.view.request({'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                         'refresh': True}, session=session)
        view_session = self.view.views[fold.name]
        obs_before = fold.picture_displays[view_session]
        await self.view.request({'action': 'rotate', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                 'epoch': first['frame']['epoch']}, session=session)
        pending_rot = self.view.rotations[fold.name]
        geom_before = self.view.geometry[fold.name]

        # Tab B probes Panel 1, proceeds into capture, waits in screencap, and is closed before completion.
        panel = (1, 1001)
        size = (1968, 2184)
        hold_command = 'screencap -p -d 1001'
        held.clear()
        release.clear()
        stale_tab_b = asyncio.create_task(self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_b, 'lifetime': 1, 'refresh': True}, session=session,
        ))
        try:
            await asyncio.wait_for(held.wait(), 2)
            # Preliminary mismatch must not have cleared Tab A's phone-wide pending rotation while in flight.
            self.assertIs(self.view.rotations.get(fold.name), pending_rot)
            await self.view.request({'action': 'close', 'view': tab_b, 'lifetime': 2}, session=session)
        finally:
            release.set()
        with self.assertRaises(Refused) as err:
            await asyncio.wait_for(stale_tab_b, 2)
        self.assertEqual((err.exception.code, err.exception.details.get('reason')), ('stale_view', 'lifetime_changed'))
        self.assertIs(self.view.rotations.get(fold.name), pending_rot)
        self.assertIs(fold.picture_displays.get(view_session), obs_before)
        self.assertEqual(fold.bounds.get(view_session), (360, 640))
        self.assertEqual(self.view.geometry.get(fold.name), geom_before)

        # Tab A's pending Panel 0 rotation still completes normally once Panel 0 reports rotation 1.
        panel = (0, 1000)
        rotation, size = 1, (640, 360)
        wm_rotation, wm_size = 1, (640, 360)
        ready = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual((ready['status'], ready['frame']['width'], ready['frame']['height']), ('ready', 640, 360))
        self.assertNotIn(fold.name, self.view.rotations)
        self.assertEqual(fold.picture_display(view_session).panel, (0, '1000'))
        self.assertEqual(fold.picture_display(view_session).rotation, 1)

        # Positive valid panel switch: a validated Panel 1 capture consumes the Panel 0 pending rotation on commit.
        await self.view.request({'action': 'rotate', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                 'epoch': ready['frame']['epoch']}, session=session)
        self.assertIn(fold.name, self.view.rotations)
        panel = (1, 1001)
        rotation, size = 0, (1968, 2184)
        switched = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual((switched['status'], switched['frame']['width'], switched['frame']['height']),
                         ('ready', 1968, 2184))
        self.assertNotIn('rotation', switched)
        self.assertNotIn(fold.name, self.view.rotations)
        self.assertEqual(fold.picture_display(view_session).panel, (1, '1001'))

    async def test_fold_preliminary_panel_mismatch_returning_to_unrotated_panel_retries_until_valid_readback(self):
        fold = self.paired_fold()
        now = 10
        fold.control.clock = lambda: now
        panel = (0, 1000)
        rotation, size = 0, (360, 640)
        wm_rotation, wm_size = 0, (360, 640)
        transient_mismatch = False
        shell_calls = 0
        max_shell_calls = 40

        async def shell(command, *, before_dispatch, **options):
            nonlocal transient_mismatch, shell_calls
            await adb_admit(before_dispatch, **options)
            shell_calls += 1
            if shell_calls > max_shell_calls:
                raise RuntimeError(f'adb shell exceeded cap {max_shell_calls}')
            self.calls.append(command)
            if command == DISPLAY_QUERY:
                if transient_mismatch:
                    transient_mismatch = False
                    return display_listing(display_row(1, 1001, size=(1968, 2184), rotation=0))
                return display_listing(display_row(*panel, size=size, rotation=rotation))
            if command == 'dumpsys window displays':
                return f'Display: mDisplayId=0\n cur={wm_size[0]}x{wm_size[1]} mRotation={wm_rotation}\n'.encode()
            if command == f'screencap -p -d {panel[1]}':
                return PNG[:16] + struct.pack('>II', *size)
            if command == 'cmd window user-rotation lock 1':
                return b''
            raise AssertionError(command)

        self.adb.shell.side_effect = shell
        session = object()
        tab_a = 'e' * 31 + '1'
        await self.view.request({'action': 'takeover', 'phone': fold.name})
        first = await self.view.request({'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                         'refresh': True}, session=session)
        view_session = self.view.views[fold.name]
        obs_before = fold.picture_displays[view_session]
        await self.view.request({'action': 'rotate', 'phone': fold.name, 'view': tab_a, 'lifetime': 1,
                                 'epoch': first['frame']['epoch']}, session=session)
        pending_rot = self.view.rotations[fold.name]
        geom_before = self.view.geometry[fold.name]

        # Preliminary probe sees Panel 1, then capture reverts to still-unrotated Panel 0 before target-1 deadline.
        transient_mismatch = True
        calls_before = len(self.calls)
        reverted = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual((reverted['status'], reverted['route'], reverted['frame']), ('rotating', 'adb', None))
        self.assertNotIn('dumpsys window displays', self.calls[calls_before:])
        self.assertIs(self.view.rotations.get(fold.name), pending_rot)
        self.assertIs(fold.picture_displays.get(view_session), obs_before)
        self.assertEqual(fold.bounds.get(view_session), (360, 640))
        self.assertEqual(self.view.geometry.get(fold.name), geom_before)

        # Follow-up poll while still unrotated before deadline keeps pending and returns rotating.
        still_waiting = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual((still_waiting['status'], still_waiting['frame']), ('rotating', None))
        self.assertIs(self.view.rotations.get(fold.name), pending_rot)

        # Once Panel 0 reaches the target rotation with matching readback, pending is consumed and ready publishes.
        rotation, size = 1, (640, 360)
        wm_rotation, wm_size = 1, (640, 360)
        ready = await self.view.request(
            {'action': 'frame', 'phone': fold.name, 'view': tab_a, 'lifetime': 1}, session=session,
        )
        self.assertEqual((ready['status'], ready['route'], ready['frame']['width'], ready['frame']['height']),
                         ('ready', 'adb', 640, 360))
        self.assertNotEqual(ready['frame']['epoch'], first['frame']['epoch'])
        self.assertNotIn(fold.name, self.view.rotations)
        self.assertEqual(fold.bounds.get(view_session), (640, 360))
        self.assertEqual(fold.picture_display(view_session).rotation, 1)
        self.assertEqual(self.view.committed_geometry[fold.name][0], (640, 360))


class PhoneViewHTTPTests(Harness):
    async def test_phone_api_requires_the_owner_session_origin_and_csrf(self):
        self.facade.ctl = SimpleNamespace(phones={}, phone=None)
        shown = {'action': 'list'}
        cookie, csrf = await self.session()
        for change in ({'cookie': None}, {'csrf': 'wrong'}, {'origin': 'https://elsewhere.invalid'}):
            with self.subTest(change=change):
                auth = dict(cookie=cookie, csrf=csrf)
                auth.update(change)
                result = await self.api('POST', '/api/phone', shown, **auth)
                self.assertEqual(result[0], 403)
        status, headers, result = await self.api('POST', '/api/phone', shown, cookie=cookie, csrf=csrf)
        self.assertEqual((status, result), (200, {'ok': True, 'phones': []}))
        self.assertEqual(headers['cache-control'], ['no-store'])

    async def test_authenticated_close_retires_a_still_and_cannot_close_its_newer_enrollment(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        phone = Phone(Config(state=self.tmp), adb=SimpleNamespace(shell=AsyncMock(return_value=PNG)), ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        other_cookie, other_csrf = await self.session()
        tab = '4' * 32
        still = {'action': 'frame', 'phone': phone.name, 'view': tab, 'lifetime': 1, 'refresh': True}
        close = {'action': 'close', 'view': tab, 'lifetime': 2}

        async def post(body, *, auth=(cookie, csrf)):
            status, _, result = await self.api('POST', '/api/phone', body, cookie=auth[0], csrf=auth[1])
            return status, result

        status, result = await post(still)
        self.assertEqual(status, 200)
        self.assertTrue(result['frame']['data'])
        view = self.facade.ctl.owner_phone_view
        key = (phone.name, tab)
        self.assertNotIn(key, view.streams)
        self.assertEqual((await post(close, auth=(cookie, 'wrong')))[0], 403)
        self.assertEqual((await post(close, auth=(other_cookie, other_csrf)))[0], 409)
        self.assertIn(key, view.frames)
        self.assertEqual(await post(close), (200, {'ok': True, 'done': True}))
        self.assertNotIn(key, view.frames)
        self.assertNotIn(tab, view.enrollments)
        self.assertEqual((await post(still))[0], 409)
        self.assertEqual((await post({**still, 'lifetime': 3}))[0], 200)
        self.assertEqual(await post(close), (200, {'ok': True, 'done': True}))
        self.assertIn(key, view.frames)
        self.assertEqual(view.selections[tab], (3, phone.name))

    async def test_owner_refusals_journal_once_per_action_phone_reason_burst(self):
        error = Refused('stale_view', 'Refresh the phone picture.', reason='display_changed')
        request = AsyncMock(side_effect=error)
        self.facade.ctl = SimpleNamespace(journal=Mock())
        viewer = self.facade.ctl.owner_phone_view = PhoneView(self.facade.ctl)
        viewer.request = request
        cookie, csrf = await self.session()
        auth = dict(cookie=cookie, csrf=csrf)
        body = {'action': 'frame', 'phone': 'phone'}
        for _ in range(8):
            status, _, result = await self.api('POST', '/api/phone', body, **auth)
            self.assertEqual((status, result['code']), (409, 'stale_view'))
        await self.api('POST', '/api/phone', {**body, 'phone': 'dev phone'}, **auth)
        await self.api('POST', '/api/phone', {**body, 'action': 'tap'}, **auth)
        request.side_effect = Refused('stale_view', 'Refresh the phone picture.', reason='another_reason')
        await self.api('POST', '/api/phone', body, **auth)
        journal = self.facade.ctl.journal
        self.assertEqual(journal.call_count, 4)
        self.assertEqual([entry.kwargs['kind'] for entry in journal.call_args_list], ['frame', 'frame', 'tap', 'frame'])
        self.assertEqual(journal.call_args_list[0].kwargs['outcome'], 'refused:stale_view')
        self.assertIn('phone=dev phone', journal.call_args_list[1].kwargs['detail'])
        self.assertIn('reason=another_reason', journal.call_args_list[3].kwargs['detail'])

    async def test_phone_audit_keeps_distinct_validation_reasons_and_the_forget_frame_action(self):
        phone = SimpleNamespace(control=SimpleNamespace())
        self.facade.ctl = SimpleNamespace(phone=phone, phones={'dev phone': phone}, journal=Mock())
        cookie, csrf = await self.session()
        frame = {'action': 'frame', 'phone': 'dev phone'}
        invalid_view = {**frame, 'view': 'invalid', 'lifetime': 1}
        for body in (invalid_view, {**frame, 'extra': True}, {**frame, 'action': 'forget_frame'}, invalid_view):
            status, _, doc = await self.api('POST', '/api/phone', body, cookie=cookie, csrf=csrf)
            self.assertEqual((status, doc['code']), (400, 'invalid'))
        rows = [call.kwargs for call in self.facade.ctl.journal.call_args_list]
        self.assertEqual([(row['kind'], row['detail'].split()[-1]) for row in rows], [
            ('frame', 'reason=invalid_view'), ('frame', 'reason=invalid_fields'), ('forget_frame', 'reason=invalid_fields'),
        ])

    async def test_fold_frame_failure_is_journaled_with_its_display_stage(self):
        failure = Refused('phone_adb', 'phone has no active internal display.', phase='display_before',
                          exit_status=0, reason='display_missing', display_listing='0 INTERNAL OFF/OFF 1080x2520')
        self.facade.ctl = SimpleNamespace(journal=Mock())
        viewer = self.facade.ctl.owner_phone_view = PhoneView(self.facade.ctl)
        viewer.request = AsyncMock(side_effect=failure)
        cookie, csrf = await self.session()
        status, _, result = await self.api('POST', '/api/phone', {'action': 'frame', 'phone': 'phone'},
                                           cookie=cookie, csrf=csrf)
        self.assertEqual((status, result['code'], result['message']), (409, 'phone_adb', str(failure)))
        self.facade.ctl.journal.assert_called_once_with(
            op='phone.owner.failure', principal='owner_viewer', kind='frame', outcome='refused:phone_adb',
            detail='phone=phone phase=display_before exit_status=0 reason=display_missing '
                   'display_listing=0 INTERNAL OFF/OFF 1080x2520')

    async def test_fold_adb_timeout_keeps_its_stage_in_the_refusal_journal(self):
        self.facade.ctl = SimpleNamespace(journal=Mock())
        viewer = self.facade.ctl.owner_phone_view = PhoneView(self.facade.ctl)
        viewer.request = AsyncMock(side_effect=Refused('phone_adb', 'The phone did not finish the ADB operation in time.',
                                                       phase='screencap', reason='adb_timeout'))
        cookie, csrf = await self.session()
        status, _, result = await self.api('POST', '/api/phone', {'action': 'frame', 'phone': 'phone'},
                                           cookie=cookie, csrf=csrf)
        self.assertEqual((status, result['code']), (409, 'phone_frame_timeout'))
        self.facade.ctl.journal.assert_called_once_with(
            op='phone.owner.failure', principal='owner_viewer', kind='frame', outcome='refused:phone_frame_timeout',
            detail='phone=phone phase=screencap reason=adb_timeout')

    async def test_phone_stream_requires_its_original_session_and_keeps_the_picture_across_takeover(self):
        stopped = asyncio.Event()
        presence = object()
        hub = Mock()
        hub.add_presence.return_value = presence
        hub.remove_presence.side_effect = lambda _token: stopped.set()
        self.enterContext(patch.object(App, '_link_latency_hub_for', return_value=hub))
        ready = self.tmp / 'phone-ready'
        ready.touch()

        async def capture(command, *, before_dispatch, **options):
            before_dispatch()
            self.assertEqual(command, 'screencap -p')
            return PNG

        adb = SimpleNamespace(shell=AsyncMock(side_effect=capture), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        other_cookie, _ = await self.session()
        tab = 'a' * 32
        path = f'/ws/phone?view={tab}&lifetime=1'
        frame = {'action': 'frame', 'phone': phone.name, 'stream': True, 'view': tab, 'lifetime': 1}

        async def api(doc):
            status, _, reply = await self.api('POST', '/api/phone', doc, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            return reply

        shown = await api({**frame, 'refresh': True})
        self.assertEqual(set(shown['frame']), {'stream', 'stream_id', 'width', 'height', 'epoch'})
        self.assertEqual((await self.websocket(path, cookie=other_cookie))[0], 409)
        self.assertEqual((await self.websocket(path, cookie=cookie, origin='https://elsewhere.invalid'))[0], 403)
        self.assertEqual((await self.websocket(path + '&lifetime=2', cookie=cookie))[0], 400)
        hub.add_presence.assert_not_called()
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'RFB 003.008\n')
        hub.add_presence.assert_called_once_with()
        await ws.send(b'RFB 003.008\n')
        self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'\x01\x01')
        await ws.send(b'\x01')
        self.assertEqual(await asyncio.wait_for(ws.recv(), 1), bytes(4))
        await ws.send(b'\x01')
        init = await asyncio.wait_for(ws.recv(), 1)
        self.assertEqual(init[:4], struct.pack('>HH', 360, 640))
        request = struct.pack('>BB4H', 3, 0, 0, 0, 360, 640)
        await ws.send(request)
        marker = f"phone:{shown['frame']['stream_id']}:{shown['frame']['epoch']}".encode()
        image = rectangle(0, 0, 360, 640, PNG, png=True)
        received = await asyncio.wait_for(ws.recv(), 1)
        self.assertEqual(received, image[:2] + b'\x00\x02' + image[4:] +
                         struct.pack('>4HiI', 0, 0, 0, 0, -307, len(marker)) + marker)
        self.assertEqual((await self.websocket(path, cookie=cookie))[0], 409)

        original = self.facade.ctl.owner_phone_view.streams[(phone.name, tab)]
        await api({'action': 'takeover', 'phone': phone.name})
        current = await api(frame)
        self.assertNotEqual(current['frame']['epoch'], shown['frame']['epoch'])
        self.assertEqual(current['frame']['stream_id'], shown['frame']['stream_id'])
        self.assertIs(self.facade.ctl.owner_phone_view.streams[(phone.name, tab)], original)
        self.assertEqual(adb.shell.await_count, 1)
        paint = {'action': 'paint', 'phone': phone.name, 'view': tab, 'lifetime': 1,
                 'epoch': current['frame']['epoch']}
        refused = await self.api('POST', '/api/phone', paint, cookie=cookie, csrf=csrf)
        self.assertEqual(refused[0], 409)
        await ws.send(request[:1] + b'\x01' + request[2:])
        fresh = await asyncio.wait_for(ws.recv(), 1)
        self.assertTrue(fresh.endswith(f"phone:{current['frame']['stream_id']}:{paint['epoch']}".encode()))
        self.assertEqual(await api(paint), {'ok': True, 'done': True})

        ready.unlink()
        ready.touch()
        phone.control.advance('source_replaced')
        replacement = await api(frame)
        self.assertEqual(replacement['frame']['stream_id'], current['frame']['stream_id'])
        self.assertNotEqual(replacement['frame']['epoch'], paint['epoch'])
        self.assertEqual((await self.api('POST', '/api/phone', paint, cookie=cookie, csrf=csrf))[0], 409)
        await ws.send(request[:1] + b'\x01' + request[2:])
        replaced = await asyncio.wait_for(ws.recv(), 1)
        self.assertTrue(replaced.endswith(
            f"phone:{replacement['frame']['stream_id']}:{replacement['frame']['epoch']}".encode()))
        await api({'action': 'stop', 'phone': phone.name})
        try:
            self.assertIsNone(await asyncio.wait_for(ws.recv(), 1))
        except asyncio.IncompleteReadError as error:
            self.assertEqual(error.partial, b'')
        self.assertEqual((await self.websocket(path, cookie=cookie))[0], 409)
        await asyncio.wait_for(stopped.wait(), 1)
        hub.remove_presence.assert_called_once_with(presence)


    async def test_replacing_only_the_socket_retires_the_old_paint_and_input_epoch(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        adb = SimpleNamespace(shell=AsyncMock(return_value=PNG), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        phone.control.takeover('fixture')
        cookie, csrf = await self.session()
        tab = 'b' * 32
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status, _, shown = await post('frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        old = shown['frame']
        status, first = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        self.assertEqual(await asyncio.wait_for(first.recv(), 1), b'RFB 003.008\n')
        await first.close()
        await asyncio.sleep(0)
        status, second = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        self.assertEqual(await asyncio.wait_for(second.recv(), 1), b'RFB 003.008\n')
        status, _, shown = await post('frame', stream=True)
        self.assertEqual(status, 200)
        self.assertEqual(shown['frame']['stream_id'], old['stream_id'])
        self.assertNotEqual(shown['frame']['epoch'], old['epoch'])
        self.assertEqual((await post('paint', epoch=old['epoch']))[0], 409)
        self.assertEqual((await post('tap', epoch=old['epoch'], x=1, y=1))[0], 409)

    async def test_stale_view_audit_classifies_distinct_paint_and_view_reasons_without_guessing(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        adb = SimpleNamespace(shell=AsyncMock(return_value=PNG), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        phone.control.takeover('fixture')
        cookie, csrf = await self.session()
        other_cookie, other_csrf = await self.session()
        tab = 'd' * 32
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        async def post(action, *, auth=(cookie, csrf), **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=auth[0], csrf=auth[1])

        def last_reason():
            call = self.facade.ctl.journal.call_args_list[-1].kwargs
            self.assertEqual(call['outcome'], 'refused:stale_view')
            return call['detail']

        # 1. Unregistered view
        self.assertEqual((await post('paint', epoch=1))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=view_unregistered')

        # 2. Registered still frame (no stream)
        status, _, still = await post('frame', refresh=True)
        self.assertEqual(status, 200)
        self.assertEqual((await post('paint', epoch=still['frame']['epoch']))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=no_stream')

        # 3. Stream registered, but another session tries to paint
        status, _, shown = await post('frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        epoch = shown['frame']['epoch']
        self.assertEqual((await post('paint', epoch=epoch, auth=(other_cookie, other_csrf)))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=session_mismatch')

        # 4. Same session, but RFB socket not connected yet
        self.assertEqual((await post('paint', epoch=epoch))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=stream_disconnected')

        # 5. Connected RFB, but picture not sent yet, and tap before paint acknowledged
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        for incoming, outgoing in ((b'RFB 003.008\n', b'RFB 003.008\n'), (b'\x01\x01', b'\x01'), (bytes(4), b'\x01')):
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), incoming)
            await ws.send(outgoing)
        await asyncio.wait_for(ws.recv(), 1)  # ServerInit
        self.assertEqual((await post('paint', epoch=epoch))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=picture_not_sent')
        self.assertEqual((await post('tap', epoch=epoch, x=1, y=1))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=tap reason=paint_unacknowledged')

        # 6. Unknown token on a connected stream
        status, _, body = await post('paint', epoch=epoch + 1)
        self.assertEqual((status, body['code']), (409, 'stale_view'))
        self.assertEqual(last_reason(),
                         f'phone={phone.name} phase=paint reason=paint_token_mismatch cause=token_mismatch')

        # An attached ADB stream can acknowledge paint but has no pointer transport.
        await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
        self.assertTrue((await asyncio.wait_for(ws.recv(), 1)).endswith(
            f"phone:{shown['frame']['stream_id']}:{epoch}".encode()))
        status, _, body = await post('paint', epoch=epoch)
        self.assertEqual((status, body), (200, {'ok': True, 'done': True}))
        owner_view = self.facade.ctl.owner_phone_view
        self.assertEqual(owner_view.streams[(phone.name, tab)].acknowledged, epoch)
        with self.subTest('pointer transport'):
            self.assertEqual((await post('pointer', epoch=epoch, state='down', x=1, y=1,
                                         press_id='1' * 16))[0], 409)
            self.assertEqual(last_reason(), f'phone={phone.name} phase=pointer reason=pointer_unsupported')

        # Losing input bounds leaves the frame record and its token intact.
        view = owner_view.views[phone.name]
        bounds = phone.bounds.pop(view)
        with self.subTest('input bounds'):
            try:
                self.assertEqual((await post('tap', epoch=epoch, x=1, y=1))[0], 409)
                self.assertEqual(last_reason(), f'phone={phone.name} phase=tap reason=bounds_missing')
            finally:
                phone.bounds[view] = bounds

        # 7. Control epoch changed before new frame polled
        phone.control.resume('fixture')
        self.assertEqual((await post('paint', epoch=epoch))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=control_changed')

        # 8. Socket replacement retires frame before next frame poll
        await ws.close()
        await asyncio.sleep(0)
        status, ws2 = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        await asyncio.wait_for(ws2.recv(), 1)
        self.assertNotIn((phone.name, tab), owner_view.frames)
        owner_view.refusals.clear()
        status, _, body = await post('paint', epoch=epoch)
        self.assertEqual((status, body['code']), (409, 'stale_view'))
        self.assertEqual(last_reason(),
                         f'phone={phone.name} phase=paint reason=paint_token_mismatch cause=token_mismatch')
        await ws2.close()

        # 9. View closed and lifetime superseded
        status, _, _ = await self.api('POST', '/api/phone', {'action': 'close', 'view': tab, 'lifetime': 2},
                                      cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual((await post('paint', epoch=epoch))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=lifetime_changed')
        self.assertEqual((await self.api('POST', '/api/phone',
                                         {'action': 'paint', 'phone': phone.name, 'view': tab, 'lifetime': 2,
                                          'epoch': epoch}, cookie=cookie, csrf=csrf))[0], 409)
        self.assertEqual(last_reason(), f'phone={phone.name} phase=paint reason=view_closed')

    async def test_fold_vnc_http_stream_positive_attachment_and_authenticated_quality_scope(self):
        adb = SimpleNamespace(paired=Mock(return_value=True), generation=Mock(return_value=('adb', 1)),
                              stop=Mock(), interrupt=Mock(), remember_debugging_port=AsyncMock(),
                              remembered_debugging_port=Mock(return_value=None))
        vnc = SimpleNamespace(
            generation=Mock(return_value=('vnc', 1)), stop=Mock(), input_started=False,
            fenced=True, connected_profile='lq', profile='lq', view_size=(270, 630),
            profile_notice=None, can_encode=Mock(return_value=True), cancel_pointer=Mock(),
            watch=Mock(), unwatch=Mock(),
            screenshot=AsyncMock(return_value=(PNG, 270, 630)),
            stream_sample=AsyncMock(side_effect=lambda *_args: asyncio.Future()),
        )
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'vnc'
        routes = PhoneRoutes(self.tmp / 'phone-routes.json')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, phone_routes=routes, journal=Mock())
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()
        tab = 'e' * 32
        path = f'/ws/phone?view={tab}&lifetime=1'
        scope_a = {'phone': fold.name, 'view': tab, 'lifetime': 1, 'package': 'org.example.one', 'route_version': 0}

        async def post(doc, *, auth=(cookie_a, csrf_a)):
            return await self.api('POST', '/api/phone', doc, cookie=auth[0], csrf=auth[1])

        # Enroll and positively attach over real /ws/phone.
        status, _, first = await post({**scope_a, 'action': 'frame', 'refresh': True, 'stream': True})
        self.assertEqual(status, 200)
        ws_status, ws = await self.websocket(path, cookie=cookie_a)
        self.assertEqual(ws_status, 101)
        self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'RFB 003.008\n')

        # Unversioned quality write is refused with 400; stale CAS version is refused with 409.
        self.assertEqual((await post({**scope_a, 'action': 'quality', 'quality': 'mq'}, auth=(cookie_b, csrf_b)))[0], 400)
        self.assertEqual((await post({'action': 'set_quality', 'phone': fold.name, 'quality': 'mq', 'expected_version': 99}))[0], 409)
        self.assertEqual(routes.vnc_quality(fold.name), 'lq')

        # Authenticated CAS write saves MQ; preset apply links the positively attached predecessor.
        status, _, saved = await post({'action': 'set_quality', 'phone': fold.name, 'quality': 'mq', 'expected_version': 0})
        self.assertEqual((status, saved['quality'], saved['version']), (200, 'mq', 1))

        async def apply_mq(_view, options, *, before_dispatch):
            before_dispatch()
            vnc.connected_profile = vnc.profile = options['profile']
            vnc.view_size = (540, 1260)
            vnc.generation.return_value = ('vnc', 2)
            return True

        fold.connect_route = AsyncMock(side_effect=apply_mq)
        status, _, second = await post({**scope_a, 'action': 'frame', 'stream': True})
        self.assertEqual(status, 200)
        self.assertEqual(second['vnc_applied_revision'], 1)
        self.assertEqual(second['vnc_replaced_stream_id'], first['frame']['stream_id'])
        await ws.close()

        # Real phone_stream.relay suspended teardown interval: egress and session_live are cleared while
        # serve()'s producer cancellation is still awaited (attached=True, connection!=None). Preset switch
        # during this interval must NOT grant vnc_replaced_stream_id.
        teardown_entered = asyncio.Event()
        release_teardown = asyncio.Event()

        async def sample_with_suspended_teardown(*_args):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                teardown_entered.set()
                await release_teardown.wait()
                raise

        vnc.stream_sample = AsyncMock(side_effect=sample_with_suspended_teardown)
        ws_status2, ws2 = await self.websocket(path, cookie=cookie_a)
        self.assertEqual(ws_status2, 101)
        for incoming, outgoing in ((b'RFB 003.008\n', b'RFB 003.008\n'), (b'\x01\x01', b'\x01'), (bytes(4), b'\x01')):
            self.assertEqual(await asyncio.wait_for(ws2.recv(), 1), incoming)
            await ws2.send(outgoing)
        await asyncio.wait_for(ws2.recv(), 1)  # ServerInit
        await ws2.send(struct.pack('>BB4H', 3, 0, 0, 0, 540, 1260))
        await asyncio.sleep(0.05)

        second_stream = self.facade.ctl.owner_phone_view.streams[(fold.name, tab)]
        self.assertTrue(second_stream.attached)
        self.assertIsNotNone(second_stream.connection)
        self.assertIsNotNone(second_stream.egress)
        self.assertIsNotNone(second_stream.session_live)

        # Wrong-session still request and same-session wrong-app ordinary frame leave live producer untouched.
        status, _, bad_sess_frame = await post({**scope_a, 'action': 'frame', 'stream': False}, auth=(cookie_b, csrf_b))
        self.assertEqual((status, bad_sess_frame['code']), (409, 'stale_view'))
        status, _, bad_app_frame = await post({**scope_a, 'package': 'org.example.two', 'action': 'frame', 'stream': True})
        self.assertEqual((status, bad_app_frame['code']), (409, 'stale_view'))
        self.assertIs(self.facade.ctl.owner_phone_view.streams.get((fold.name, tab)), second_stream)

        try:
            await ws2.close()
            await asyncio.wait_for(teardown_entered.wait(), 2)
            # Confirm we are inside the exact suspended teardown interval.
            self.assertTrue(second_stream.attached)
            self.assertIsNotNone(second_stream.connection)
            self.assertIsNone(second_stream.egress)
            self.assertIsNone(second_stream.session_live)

            status, _, saved_hq = await post({'action': 'set_quality', 'phone': fold.name, 'quality': 'hq', 'expected_version': 1})
            self.assertEqual((status, saved_hq['version']), (200, 2))

            async def apply_hq(_view, options, *, before_dispatch):
                before_dispatch()
                vnc.connected_profile = vnc.profile = options['profile']
                vnc.view_size = (1080, 2520)
                vnc.generation.return_value = ('vnc', 3)
                return True

            fold.connect_route = AsyncMock(side_effect=apply_hq)
            status, _, third = await post({**scope_a, 'action': 'frame', 'stream': True})
            self.assertEqual(status, 200)
            self.assertEqual(third['vnc_applied_revision'], 2)
            self.assertNotIn('vnc_replaced_stream_id', third)
        finally:
            release_teardown.set()

        # Real phone_stream.relay idle timeout (stream_idle) with held stream_sample cancellation:
        # phone proof eligibility is revoked synchronously once rfb.relay returns stream_idle, while
        # WebSocket egress reservation and truthful session_live remain intact until teardown finishes.
        idle_entered = asyncio.Event()
        release_idle = asyncio.Event()

        async def sample_with_idle_teardown(*_args):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                idle_entered.set()
                await release_idle.wait()
                raise

        vnc.stream_sample = AsyncMock(side_effect=sample_with_idle_teardown)
        with patch.object(phone_stream, 'QUIET_TIMEOUT', 0.15):
            ws_status3, ws3 = await self.websocket(path, cookie=cookie_a)
            self.assertEqual(ws_status3, 101)
            for incoming, outgoing in ((b'RFB 003.008\n', b'RFB 003.008\n'), (b'\x01\x01', b'\x01'), (bytes(4), b'\x01')):
                self.assertEqual(await asyncio.wait_for(ws3.recv(), 1), incoming)
                await ws3.send(outgoing)
            await asyncio.wait_for(ws3.recv(), 1)  # ServerInit
            await ws3.send(struct.pack('>BB4H', 3, 0, 0, 0, 1080, 2520))
            third_stream = self.facade.ctl.owner_phone_view.streams[(fold.name, tab)]
            try:
                await asyncio.wait_for(idle_entered.wait(), 2)
                # Confirm suspended idle teardown state: connection already closing, egress & session_live preserved.
                self.assertTrue(third_stream.attached)
                self.assertIsNotNone(third_stream.connection)
                self.assertTrue(third_stream.connection.is_closing())
                self.assertIsNotNone(third_stream.egress)
                self.assertFalse(third_stream.egress.is_closing())
                self.assertIsNotNone(third_stream.session_live)
                self.assertTrue(third_stream.session_live())
                # Continued egress reservation refuses a concurrent attach while teardown is suspended.
                dup_status, _ = await self.websocket(path, cookie=cookie_a)
                self.assertEqual(dup_status, 409)

                # Exact saved/applied preset during idle teardown must NOT link this ended relay as predecessor.
                status, _, saved_lq = await post({'action': 'set_quality', 'phone': fold.name, 'quality': 'lq', 'expected_version': 2})
                self.assertEqual((status, saved_lq['version']), (200, 3))

                async def apply_lq(_view, options, *, before_dispatch):
                    before_dispatch()
                    vnc.connected_profile = vnc.profile = options['profile']
                    vnc.view_size = (270, 630)
                    vnc.generation.return_value = ('vnc', 4)
                    return True

                fold.connect_route = AsyncMock(side_effect=apply_lq)
                status, _, fourth = await post({**scope_a, 'action': 'frame', 'stream': True})
                self.assertEqual(status, 200)
                self.assertEqual(fourth['vnc_applied_revision'], 3)
                self.assertNotIn('vnc_replaced_stream_id', fourth)
            finally:
                release_idle.set()
                await ws3.close()

        # Ordinary quiet idle teardown on phone VNC preserves #572 reservation order and GOING_AWAY close reason.
        idle_order_entered = asyncio.Event()
        release_idle_order = asyncio.Event()

        async def sample_with_idle_order(*_args):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                idle_order_entered.set()
                await release_idle_order.wait()
                raise

        vnc.stream_sample = AsyncMock(side_effect=sample_with_idle_order)
        with patch.object(phone_stream, 'QUIET_TIMEOUT', 0.15):
            ws_status4, ws4 = await self.websocket(path, cookie=cookie_a)
            self.assertEqual(ws_status4, 101)
            for incoming, outgoing in ((b'RFB 003.008\n', b'RFB 003.008\n'), (b'\x01\x01', b'\x01'), (bytes(4), b'\x01')):
                self.assertEqual(await asyncio.wait_for(ws4.recv(), 1), incoming)
                await ws4.send(outgoing)
            await asyncio.wait_for(ws4.recv(), 1)  # ServerInit
            await ws4.send(struct.pack('>BB4H', 3, 0, 0, 0, 270, 630))
            try:
                await asyncio.wait_for(idle_order_entered.wait(), 2)
                dup_status, _ = await self.websocket(path, cookie=cookie_a)
                self.assertEqual(dup_status, 409)
                self.assertFalse(ws4.closed)
            finally:
                release_idle_order.set()
            self.assertIsNone(await asyncio.wait_for(ws4.recv(), 2))
            self.assertEqual(ws4.close_code, ce_ws.GOING_AWAY)
            self.assertEqual(ws4.state.close_reason, 'phone stream idle')
            vnc.stream_sample = AsyncMock(side_effect=lambda *_args: asyncio.Future())
            ws_status5, ws5 = await self.websocket(path, cookie=cookie_a)
            self.assertEqual(ws_status5, 101)
            await ws5.close()


class PhoneSocketDeadlineTests(Harness):
    async def start_ui(self):
        self.sessions = web.Sessions()
        with patch.object(web, 'Sessions', return_value=self.sessions):
            await super().start_ui()

    async def prepare_stream(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        adb = SimpleNamespace(shell=AsyncMock(return_value=PNG), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab = 'c' * 32
        frame = {'action': 'frame', 'phone': phone.name, 'stream': True, 'view': tab, 'lifetime': 1}
        return cookie, csrf, f'/ws/phone?view={tab}&lifetime=1', frame

    async def frame(self, cookie, csrf, doc, *, refresh=False):
        status, _, reply = await self.api('POST', '/api/phone', {**doc, 'refresh': refresh}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        return reply['frame']

    async def open_stream(self, path, cookie):
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        for incoming, outgoing in ((b'RFB 003.008\n', b'RFB 003.008\n'), (b'\x01\x01', b'\x01'),
                                   (bytes(4), b'\x01')):
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), incoming)
            await ws.send(outgoing)
        self.assertEqual((await asyncio.wait_for(ws.recv(), 1))[:4], struct.pack('>HH', 360, 640))
        return ws

    async def receive_picture(self, ws, frame):
        await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
        picture = await asyncio.wait_for(ws.recv(), 1)
        self.assertIn(PNG, picture)
        self.assertTrue(picture.endswith(f"phone:{frame['stream_id']}:{frame['epoch']}".encode()))

    async def test_quiet_stream_disconnects_and_the_same_view_can_reconnect(self):
        cookie, csrf, path, request = await self.prepare_stream()
        first_frame = await self.frame(cookie, csrf, request, refresh=True)
        closing = asyncio.Event()
        finish_close = asyncio.Event()
        shut = ce_ws.AsyncConnection._shut

        async def slow_first_server_close(ws):
            if not ws.state.client and not closing.is_set():
                closing.set()
                await finish_close.wait()
            await shut(ws)

        with patch.object(ce_ws.AsyncConnection, '_shut', slow_first_server_close):
            try:
                with patch.object(phone_stream, 'QUIET_TIMEOUT', 0.75):
                    first = await self.open_stream(path, cookie)
                    await self.receive_picture(first, first_frame)
                    await first.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                    self.assertIsNone(await asyncio.wait_for(first.recv(), 2))
                    self.assertEqual(first.close_code, ce_ws.GOING_AWAY)
                    self.assertEqual(first.state.close_reason, 'phone stream idle')
                    await asyncio.wait_for(closing.wait(), 1)
                second = await self.open_stream(path, cookie)
                replacement = await self.frame(cookie, csrf, request)
                self.assertEqual(replacement['stream_id'], first_frame['stream_id'])
                self.assertNotEqual(replacement['epoch'], first_frame['epoch'])
                await self.receive_picture(second, replacement)
            finally:
                finish_close.set()

    async def test_quiet_stream_closes_at_the_session_idle_deadline(self):
        self.sessions.idle = 0.125
        with patch.object(web.time, 'time', return_value=10_000) as clock:
            cookie, csrf, path, request = await self.prepare_stream()
            frame = await self.frame(cookie, csrf, request, refresh=True)
            ws = await self.open_stream(path, cookie)
            await self.receive_picture(ws, frame)
            await ws.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
            clock.return_value += self.sessions.idle
            self.assertIsNone(await asyncio.wait_for(ws.recv(), 2))
            self.assertEqual(ws.close_code, ce_ws.POLICY)
            self.assertEqual(ws.state.close_reason, 'session idle expired')
            self.assertEqual((await self.websocket(path, cookie=cookie))[0], 403)


class PhoneProducerLifecycleTests(Harness):
    async def start_ui(self):
        self.sessions = web.Sessions()
        with patch.object(web, 'Sessions', return_value=self.sessions):
            await super().start_ui()

    async def open_rfb(self, path, cookie, size=(360, 640)):
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        for incoming, outgoing in ((b'RFB 003.008\n', b'RFB 003.008\n'), (b'\x01\x01', b'\x01'), (bytes(4), b'\x01')):
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), incoming)
            await ws.send(outgoing)
        init = await asyncio.wait_for(ws.recv(), 1)
        self.assertEqual(init[:4], struct.pack('>HH', *size))
        return ws

    async def recv_eof(self, ws, timeout=2):
        try:
            self.assertIsNone(await asyncio.wait_for(ws.recv(), timeout))
        except asyncio.IncompleteReadError as error:
            self.assertEqual(error.partial, b'')

    async def test_fold_link_history_requires_the_attached_stream_and_its_session(self):
        async def shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            if command == DISPLAY_QUERY:
                return display_listing(display_row(size=(360, 640)))
            return PNG

        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              shell=shell, stop=lambda: None, interrupt=lambda: None,
                              remember_debugging_port=self._noop, remembered_debugging_port=lambda: None)
        spec = FoldSpec('100.64.0.20', 5900, 'fixture')
        fold = FoldPhone(Config(state=self.tmp, fold=spec), None, adb=adb)
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()
        other_cookie, other_csrf = await self.session()
        tab = '8' * 32
        frame = {'action': 'frame', 'phone': fold.name, 'view': tab, 'lifetime': 1, 'stream': True}
        second_probe, cancelled = asyncio.Event(), asyncio.Event()
        calls = []

        async def ping(address, *, before_dispatch):
            before_dispatch()
            calls.append(address)
            if len(calls) == 1:
                return 83.0
            second_probe.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        with patch.object(phone_stream, 'ping_tailnet', side_effect=ping), patch.object(phone_stream, 'LINK_STEP', 0.01):
            status, _, reply = await self.api('POST', '/api/phone', {**frame, 'refresh': True},
                                               cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertNotIn('phone_link', reply)
            self.assertEqual(calls, [])
            ws = await self.open_rfb(f'/ws/phone?view={tab}&lifetime=1', cookie)
            try:
                await asyncio.wait_for(second_probe.wait(), 1)
                status, _, reply = await self.api('POST', '/api/phone', frame, cookie=cookie, csrf=csrf)
                self.assertEqual(status, 200)
                history = reply['phone_link']
                self.assertEqual([sample['rtt_ms'] for sample in history['samples']], [83.0])
                self.assertLessEqual(history['started_ms'], history['samples'][0]['at_ms'])
                self.assertLessEqual(history['samples'][0]['at_ms'], history['observed_ms'])
                self.assertEqual(calls, [spec.address, spec.address])

                status, _, refused = await self.api('POST', '/api/phone', frame,
                                                     cookie=other_cookie, csrf=other_csrf)
                self.assertEqual(status, 409)
                self.assertNotIn('phone_link', refused)
            finally:
                await ws.close()
            await asyncio.wait_for(cancelled.wait(), 1)
            status, _, reply = await self.api('POST', '/api/phone', frame, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertNotIn('phone_link', reply)

    def last_journal_detail(self):
        call = self.facade.ctl.journal.call_args_list[-1].kwargs
        self.assertEqual(call['outcome'], 'refused:stale_view')
        return call['detail']

    @staticmethod
    async def _noop(*_args, **_kwargs):
        return None

    @staticmethod
    async def _no_connect(*_args, **_kwargs):
        return False

    @contextmanager
    def bounded_stream_sleep(self, *, limit=12):
        real_sleep = asyncio.sleep
        state = SimpleNamespace(calls=0, cap_error=None)

        async def sleep(_delay=0, result=None):
            state.calls += 1
            if state.calls > limit:
                state.cap_error = f'phone_stream.asyncio.sleep exceeded cap {limit}'
                raise AssertionError(state.cap_error)
            await real_sleep(0)
            return result

        class ScopedAsyncio:
            def __init__(self, sleep_fn):
                self.sleep = sleep_fn

            def __getattr__(self, name):
                return getattr(asyncio, name)

        with patch.object(phone_stream, 'asyncio', ScopedAsyncio(sleep)):
            try:
                yield state
            finally:
                if state.cap_error is not None:
                    self.fail(state.cap_error)

    async def test_compatible_poll_preserves_stamp_full_picture_and_paint_success(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        adb = SimpleNamespace(shell=AsyncMock(return_value=PNG), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab = '1' * 32
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status, _, shown = await post('frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        epoch = shown['frame']['epoch']
        stream_id = shown['frame']['stream_id']
        stream = self.facade.ctl.owner_phone_view.streams[(phone.name, tab)]
        ws = await self.open_rfb(path, cookie)
        try:
            await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            picture = await asyncio.wait_for(ws.recv(), 1)
            self.assertIn(PNG, picture)
            self.assertTrue(picture.endswith(f'phone:{stream_id}:{epoch}'.encode()))
            self.assertEqual(stream.sent, epoch)

            # Compatible poll preserves stamp, sent state, and does not wake the live producer.
            before_changed = stream.changed
            before_picture = stream.picture
            status, _, polled = await post('frame', stream=True)
            self.assertEqual(status, 200)
            self.assertEqual((polled['frame']['stream_id'], polled['frame']['epoch']), (stream_id, epoch))
            self.assertIs(stream.changed, before_changed)
            self.assertEqual(stream.picture, before_picture)
            self.assertEqual(stream.sent, epoch)

            # Paint succeeds and remains preserved across a subsequent compatible poll.
            status, _, painted = await post('paint', epoch=epoch)
            self.assertEqual((status, painted), (200, {'ok': True, 'done': True}))
            self.assertEqual(stream.acknowledged, epoch)
            status, _, polled_again = await post('frame', stream=True)
            self.assertEqual(status, 200)
            self.assertEqual(polled_again['frame']['epoch'], epoch)
            self.assertEqual((stream.sent, stream.acknowledged), (epoch, epoch))

            # Still-image path keeps its contract on another selection.
            still_tab = '2' * 32
            status, _, still = await self.api('POST', '/api/phone',
                                              {'phone': phone.name, 'action': 'frame', 'view': still_tab,
                                               'lifetime': 1, 'refresh': True},
                                              cookie=cookie, csrf=csrf)
            self.assertEqual((status, still['status']), (200, 'ready'))
            self.assertIn('data', still['frame'])
            self.assertNotIn('stream', still['frame'])
        finally:
            await ws.close()

    async def test_adb_source_loss_offline_and_restart_attribute_once_and_survive_eof_and_reconnect(self):
        for cause in ('offline', 'restarted'):
            with self.subTest(cause=cause):
                ready = self.tmp / f'phone-ready-{cause}'
                ready.touch()
                capture_entered, release_capture = asyncio.Event(), asyncio.Event()
                max_captures = 12
                capture_calls = 0
                cap_error = None

                async def shell(command, *, before_dispatch, **options):
                    nonlocal capture_calls, cap_error
                    before_dispatch()
                    capture_calls += 1
                    if capture_calls > max_captures:
                        cap_error = f'adb shell exceeded cap {max_captures}'
                        raise RuntimeError(cap_error)
                    if capture_calls == 2:
                        capture_entered.set()
                        await release_capture.wait()
                        raise Refused('phone_adb', 'The dev phone ADB connection ended during the operation.')
                    return PNG

                adb = SimpleNamespace(shell=shell, interrupt=lambda: None, connect=self._no_connect)
                phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
                gen_value = ('adb', 1)
                gen_calls = 0

                def generation():
                    nonlocal gen_calls
                    gen_calls += 1
                    return gen_value

                phone.generation = generation
                phone.control.takeover('fixture')
                self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
                cookie, csrf = await self.session()
                tab = '3' * 32 if cause == 'offline' else '4' * 32
                path = f'/ws/phone?view={tab}&lifetime=1'
                fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

                async def post(action, **kw):
                    return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                          cookie=cookie, csrf=csrf)

                status, _, first = await post('frame', stream=True, refresh=True)
                self.assertEqual(status, 200)
                token1 = first['frame']['epoch']
                stream1 = self.facade.ctl.owner_phone_view.streams[(phone.name, tab)]
                ws = await self.open_rfb(path, cookie)
                try:
                    await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
                    first_pic = await asyncio.wait_for(ws.recv(), 1)
                    self.assertTrue(first_pic.endswith(f"phone:{first['frame']['stream_id']}:{token1}".encode()))

                    with self.bounded_stream_sleep():
                        await ws.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                        await asyncio.wait_for(capture_entered.wait(), 2)
                        gen_calls_before = gen_calls
                        gen_value = None if cause == 'offline' else ('adb', 2)
                        release_capture.set()
                        await self.recv_eof(ws)
                    self.assertEqual(gen_calls - gen_calls_before, 1)
                finally:
                    release_capture.set()
                    await ws.close()
                    self.assertIsNone(cap_error)

                # Matching frame authority was removed and attribution persisted before EOF/cleanup.
                view = self.facade.ctl.owner_phone_view
                self.assertIsNone(stream1.connection)
                self.assertIsNone(stream1.sent)
                self.assertNotIn((phone.name, tab), view.frames)
                view.refusals.clear()
                self.assertEqual((await post('paint', epoch=token1))[0], 409)
                self.assertEqual(self.last_journal_detail(),
                                 f'phone={phone.name} phase=paint reason=service_generation_changed cause={cause}')

                # Even if source later looks identical to the original generation, token1 has no authority
                # and cannot be reused or accepted; first supported reason stays write-once.
                gen_value = ('adb', 1)
                view.refusals.clear()
                self.assertEqual((await post('paint', epoch=token1))[0], 409)
                self.assertEqual(self.last_journal_detail(),
                                 f'phone={phone.name} phase=paint reason=service_generation_changed cause={cause}')
                view.refusals.clear()
                self.assertEqual((await post('tap', epoch=token1, x=1, y=1))[0], 409)
                self.assertEqual(self.last_journal_detail(),
                                 f'phone={phone.name} phase=tap reason=service_generation_changed cause={cause}')

                # Disconnected poll + reconnect + same-selection publication preserves token1's supported reason
                # while delivering a new marked picture on token2.
                if cause == 'offline':
                    gen_value = None
                    status, _, offline = await post('frame', stream=True)
                    self.assertEqual((status, offline['frame']), (200, None))
                    self.assertIn(offline['status'], ('offline', 'starting'))
                    view.refusals.clear()
                    self.assertEqual((await post('paint', epoch=token1))[0], 409)
                    self.assertEqual(self.last_journal_detail(),
                                     f'phone={phone.name} phase=paint reason=service_generation_changed cause=offline')
                gen_value = ('adb', 3)
                status, _, recovered = await post('frame', stream=True)
                self.assertEqual((status, recovered['status']), (200, 'ready'))
                token2 = recovered['frame']['epoch']
                self.assertNotEqual(token2, token1)
                view.refusals.clear()
                self.assertEqual((await post('paint', epoch=token1))[0], 409)
                self.assertEqual(self.last_journal_detail(),
                                 f'phone={phone.name} phase=paint reason=service_generation_changed cause={cause}')

                ws2 = await self.open_rfb(path, cookie)
                try:
                    status, _, after_attach = await post('frame', stream=True)
                    self.assertEqual(status, 200)
                    token3 = after_attach['frame']['epoch']
                    await ws2.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
                    pic3 = await asyncio.wait_for(ws2.recv(), 1)
                    self.assertTrue(pic3.endswith(f"phone:{after_attach['frame']['stream_id']}:{token3}".encode()))
                    self.assertEqual((await post('paint', epoch=token3))[0], 200)
                    view.refusals.clear()
                    self.assertEqual((await post('paint', epoch=token1))[0], 409)
                    self.assertEqual(self.last_journal_detail(),
                                     f'phone={phone.name} phase=paint reason=service_generation_changed cause={cause}')
                finally:
                    await ws2.close()
                    self.assertIsNone(cap_error)

    async def test_pointer_release_fences_held_fold_rectangles_before_and_after_encoding(self):
        size = (2, 2)
        full = struct.pack('>BB4H', 3, 0, 0, 0, *size)
        incremental = struct.pack('>BB4H', 3, 1, 0, 0, *size)
        raw_header = struct.pack('>BBH4Hi', 0, 0, 1, 0, 0, *size, 0)
        upstream, viewer = asyncio.StreamReader(), asyncio.StreamReader()
        commands, fences = asyncio.Queue(), asyncio.Queue()
        shade = 1
        encoding, finish_encode = asyncio.Event(), asyncio.Event()

        def paint_chunk(data):
            nonlocal shade
            if data[0] == 248:
                fences.put_nowait(data)
            elif len(data) == 16:
                shade = data[0]

        upstream_writer = SimpleNamespace(write=commands.put_nowait, drain=AsyncMock(), is_closing=lambda: False)
        viewer_writer = SimpleNamespace(write=paint_chunk, drain=AsyncMock())
        config = Config(state=self.tmp)
        vnc = FoldVnc(config, None, None)
        vnc._upstream = upstream_writer
        vnc.generation = lambda: source
        vnc.fenced = True
        vnc.profile = vnc.connected_profile = 'standard'
        vnc.view_size = size
        vnc.can_encode = lambda: True
        source = object()

        async def capture(**_options):
            return [bytes([shade] * 6)] * 2, *size

        async def encode(rows, *_options):
            color = rows[0][0]
            if color == 2:
                encoding.set()
                await finish_encode.wait()
            return b'\xff\xd8' + bytes([color])

        vnc.desktop.capture = capture
        vnc.encode_jpeg = encode
        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1), stop=Mock(), interrupt=Mock())
        fold = FoldPhone(config, None, adb=adb, vnc=vnc)
        fold.route = 'vnc'
        fold.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()
        tab = '5' * 32
        fields = {'phone': fold.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            status, _, result = await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                               cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200, result)
            return result

        async def command(expected):
            self.assertEqual(await asyncio.wait_for(commands.get(), 2), expected)

        async def release_frame(data):
            before = vnc.paint
            upstream.feed_data(data)
            fence = await asyncio.wait_for(fences.get(), 2)
            self.assertIs(vnc.paint, before)
            viewer.feed_data(struct.pack('>B3xIB', 248, 1, len(fence[9:])) + fence[9:])
            await asyncio.wait_for(before.wait(), 2)

        wire = CompressedWire(*size, *size, PIXEL_FORMAT, (TIGHT, FENCE))
        latest = asyncio.get_running_loop().time()
        bridge = asyncio.create_task(vnc._bridge((upstream, upstream_writer), (viewer, viewer_writer), wire, latest))
        try:
            frame = (await post('frame', refresh=True, stream=True))['frame']
            marker = f"phone:{frame['stream_id']}:{frame['epoch']}".encode()
            ws = await self.open_rfb(f'/ws/phone?view={tab}&lifetime=1', cookie, size=size)
            try:
                await ws.send(full)
                self.assertTrue((await asyncio.wait_for(ws.recv(), 2)).endswith(marker))
                await post('paint', epoch=frame['epoch'])

                await ws.send(incremental)
                viewer.feed_data(incremental)
                await command(incremental)
                await release_frame(raw_header + bytes([2] * 16))
                await asyncio.wait_for(encoding.wait(), 2)

                viewer.feed_data(incremental)
                await command(incremental)
                held_before_up = raw_header + bytes([3] * 16)
                press = {'epoch': frame['epoch'], 'press_id': 'a' * 16, 'x': 1, 'y': 1}
                await post('pointer', state='down', **press)
                await command(struct.pack('>BBHH', 5, 1, 1, 1))
                reply = await post('pointer', state='up', **press)
                await command(struct.pack('>BBHH', 5, 0, 1, 1))

                finish_encode.set()
                encoded_before = await asyncio.wait_for(ws.recv(), 2)
                self.assertTrue(encoded_before.endswith(b'\xff\xd8\x02'))
                self.assertNotIn(b'phone-release:', encoded_before)

                await ws.send(incremental)
                viewer.feed_data(incremental)
                self.assertTrue(commands.empty())
                await release_frame(held_before_up)
                held_picture = await asyncio.wait_for(ws.recv(), 2)
                self.assertTrue(held_picture.endswith(b'\xff\xd8\x03'))
                self.assertNotIn(b'phone-release:', held_picture)

                await command(full)
                await ws.send(incremental)
                # Even if the first post-release picture has the same pixels, it carries its own fence.
                await release_frame(held_before_up)
                eligible = await asyncio.wait_for(ws.recv(), 2)
                self.assertIn(b'\xff\xd8\x03', eligible)
                self.assertTrue(eligible.endswith(
                    f"phone-release:{frame['stream_id']}:{frame['epoch']}:{reply['release']}".encode()))
            finally:
                await ws.close()
        finally:
            bridge.cancel()
            await asyncio.gather(bridge, return_exceptions=True)

    async def test_vnc_capture_loss_vs_encoder_failure_cancellation_and_fold_quality_and_pointer(self):
        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              stop=Mock(), interrupt=Mock(), remember_debugging_port=AsyncMock(),
                              remembered_debugging_port=lambda: None)
        rows = [bytes([10, 20, 30] * 16) for _ in range(16)]
        vnc_gen = ('vnc', 1)
        sample_entered, release_sample = asyncio.Event(), asyncio.Event()
        sample_mode = 'ok'
        encode_mode = 'ok'
        max_iterations = 12
        sample_calls = 0
        encode_calls = 0
        seen_qualities = []
        cap_error = None

        async def stream_sample(gen, after):
            nonlocal sample_calls, cap_error
            sample_calls += 1
            if sample_calls > max_iterations:
                cap_error = f'stream_sample exceeded cap {max_iterations}'
                raise RuntimeError(cap_error)
            if sample_mode == 'block_cancel':
                sample_entered.set()
                await asyncio.Future()
            if sample_mode == 'fail':
                sample_entered.set()
                await release_sample.wait()
                raise Refused('phone_display', 'phone VNC disconnected.')
            if after is not None:
                sample_entered.set()
                await asyncio.Future()
            return FoldPaint(), rows, 16, 16

        async def encode_jpeg(cropped, width, height, quality):
            nonlocal encode_calls, cap_error
            encode_calls += 1
            if encode_calls > max_iterations:
                cap_error = f'encode_jpeg exceeded cap {max_iterations}'
                raise RuntimeError(cap_error)
            seen_qualities.append(quality)
            self.assertEqual(quality, '45')  # negotiated MQ quality preserved
            if encode_mode == 'fail':
                raise Refused('phone_display', 'The phone JPEG could not be encoded.')
            return b'\xff\xd8jpeg'

        vnc = SimpleNamespace(
            generation=lambda: vnc_gen, stop=Mock(), input_started=False,
            fenced=True, connected_profile='mq', profile='mq', view_size=(16, 16),
            profile_notice=None, can_encode=lambda: True, cancel_pointer=Mock(),
            pointer=AsyncMock(), watch=lambda: None, unwatch=lambda: None,
            screenshot=AsyncMock(return_value=(PNG, 16, 16)),
            stream_sample=stream_sample,
            encode_jpeg=encode_jpeg,
        )
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'vnc'
        fold.control.takeover('fixture')
        routes = PhoneRoutes(self.tmp / 'phone-routes.json')
        routes.save_vnc_quality(fold.name, 'mq', expected_version=0)
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, phone_routes=routes, journal=Mock())
        cookie, csrf = await self.session()
        tab = '5' * 32
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': fold.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        try:
            # 1. Encoder failure alone (source still alive) establishes neither offline nor restarted.
            status, _, first = await post('frame', stream=True, refresh=True)
            self.assertEqual((status, first['vnc_quality']), (200, 'mq'))
            token1 = first['frame']['epoch']
            encode_mode = 'fail'
            ws1 = await self.open_rfb(path, cookie, size=(16, 16))
            try:
                await ws1.send(struct.pack('>BB4H', 3, 0, 0, 0, 16, 16))
                await self.recv_eof(ws1)
            finally:
                await ws1.close()
            self.assertIsNone(cap_error)
            self.assertNotIn(tab, self.facade.ctl.owner_phone_view.retirements)
            self.assertEqual((await post('paint', epoch=token1))[0], 409)
            self.assertEqual(self.last_journal_detail(), f'phone={fold.name} phase=paint reason=stream_disconnected')

            # 2. Cancellation alone establishes neither offline nor restarted; pointer cancel keeps its contract.
            encode_mode = 'ok'
            sample_mode = 'ok'
            ws2 = await self.open_rfb(path, cookie, size=(16, 16))
            try:
                status, _, second = await post('frame', stream=True)
                self.assertEqual(status, 200)
                token2 = second['frame']['epoch']
                await ws2.send(struct.pack('>BB4H', 3, 0, 0, 0, 16, 16))
                pic2 = await asyncio.wait_for(ws2.recv(), 1)
                self.assertTrue(pic2.endswith(f"phone:{second['frame']['stream_id']}:{token2}".encode()))
                self.assertEqual((await post('paint', epoch=token2))[0], 200)
                press_id = 'a' * 16
                self.assertEqual((await post('pointer', epoch=token2, state='cancel', x=0, y=0, press_id=press_id))[0], 200)
                stream2 = self.facade.ctl.owner_phone_view.streams[(fold.name, tab)]
                vnc.cancel_pointer.assert_called_with(stream2, press_id)
                sample_mode = 'block_cancel'
                sample_entered.clear()
                release_sample.clear()
                await ws2.send(struct.pack('>BB4H', 3, 1, 0, 0, 16, 16))
                await asyncio.wait_for(sample_entered.wait(), 2)
            finally:
                await ws2.close()
            for _ in range(20):
                if stream2.connection is None and stream2.egress is None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNone(cap_error)
            self.assertIsNone(stream2.connection)
            self.assertNotIn(tab, self.facade.ctl.owner_phone_view.retirements)

            # 3. Supported VNC capture loss attributes restarted when generation changes on the same route.
            sample_mode = 'fail'
            sample_entered.clear()
            release_sample.clear()
            ws3 = await self.open_rfb(path, cookie, size=(16, 16))
            try:
                status, _, third = await post('frame', stream=True)
                self.assertEqual(status, 200)
                token3 = third['frame']['epoch']
                await ws3.send(struct.pack('>BB4H', 3, 0, 0, 0, 16, 16))
                await asyncio.wait_for(sample_entered.wait(), 2)
                vnc_gen = ('vnc', 2)
                release_sample.set()
                await self.recv_eof(ws3)
            finally:
                await ws3.close()
            self.assertIsNone(cap_error)
            self.assertEqual((await post('paint', epoch=token3))[0], 409)
            self.assertEqual(self.last_journal_detail(),
                             f'phone={fold.name} phase=paint reason=service_generation_changed cause=restarted')
            self.assertEqual(seen_qualities, ['45', '45'])
            self.assertLessEqual(sample_calls, max_iterations)
            self.assertLessEqual(encode_calls, max_iterations)
        finally:
            self.assertIsNone(cap_error)

    async def test_retirement_evidence_is_scoped_bounded_and_cleared_on_selection_retirement_or_eviction(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        adb = SimpleNamespace(shell=AsyncMock(return_value=PNG), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        routes = PhoneRoutes(self.tmp / 'phone-routes.json')
        package = 'com.example.metaapp'
        routes.save(package, phone.name, 'adb')
        version = routes.version(package)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, phone_routes=routes, journal=Mock())
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()
        tab = '6' * 32
        scope_a = {'phone': phone.name, 'view': tab, 'lifetime': 1, 'package': package, 'route_version': version}

        status, _, shown = await self.api('POST', '/api/phone', {**scope_a, 'action': 'frame', 'stream': True, 'refresh': True},
                                          cookie=cookie_a, csrf=csrf_a)
        self.assertEqual(status, 200)
        view = self.facade.ctl.owner_phone_view
        stream = view.streams[(phone.name, tab)]
        writer = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        attachment = object()
        stream.connection, stream.attachment = writer, attachment
        # Record more than RETIREMENT_LIMIT (8) tokens to verify bounded storage.
        tokens = []
        for idx in range(10):
            tok = shown['frame']['epoch'] + idx + 1
            ident = (phone.control.epoch, phone.generation(), (360, 640), 0, (package, version))
            stream.publish(phone.generation(), tok, None, identity=ident)
            stamp = stream.capture_stamp(writer, attachment)
            self.assertTrue(view.record_retirement(stamp, 'service_generation_changed', 'offline'))
            tokens.append(tok)
        self.assertEqual(len(view.retirements[tab][4]), 8)
        self.assertNotIn(tokens[0], view.retirements[tab][4])
        self.assertIn(tokens[-1], view.retirements[tab][4])

        # Matching authenticated session/lifetime/phone/scope reads the reason; mismatched session or scope cannot.
        self.assertEqual((await self.api('POST', '/api/phone', {**scope_a, 'action': 'paint', 'epoch': tokens[-1]},
                                         cookie=cookie_a, csrf=csrf_a))[0], 409)
        self.assertEqual(self.last_journal_detail(),
                         f'phone={phone.name} phase=paint reason=service_generation_changed cause=offline')
        self.assertEqual((await self.api('POST', '/api/phone', {**scope_a, 'action': 'paint', 'epoch': tokens[-1]},
                                         cookie=cookie_b, csrf=csrf_b))[0], 409)
        self.assertEqual(self.last_journal_detail(), f'phone={phone.name} phase=paint reason=session_mismatch')
        self.assertEqual((await self.api('POST', '/api/phone',
                                         {'phone': phone.name, 'view': tab, 'lifetime': 1, 'action': 'paint',
                                          'epoch': tokens[-1]},
                                         cookie=cookie_a, csrf=csrf_a))[0], 409)
        self.assertEqual(self.last_journal_detail(), f'phone={phone.name} phase=paint reason=scope_mismatch')

        # A later attachment cannot replace the retained token's first cause.
        other_writer = SimpleNamespace(transport=SimpleNamespace(abort=Mock()))
        other_attachment = object()
        stream.connection, stream.attachment = other_writer, other_attachment
        self.assertFalse(view.record_retirement(stream.capture_stamp(other_writer, other_attachment),
                                                'service_generation_changed', 'restarted'))
        stream.connection = stream.attachment = None
        frame_key = (phone.name, tab)
        saved_frame = view.frames[frame_key]
        saved_records = view.retirements[tab][4].copy()
        for registration, expected_frame in ((stream, saved_frame), (None, None)):
            if registration is None:
                view.retire_frame(frame_key)
            with self.subTest(has_registration=registration is not None):
                with patch.object(phone, 'generation', wraps=phone.generation) as generation:
                    for token, reason in (
                        (tokens[-1], 'service_generation_changed cause=offline'),
                        (tokens[0], 'paint_token_mismatch cause=token_mismatch'),
                        (tokens[-1] + 1, 'paint_token_mismatch cause=token_mismatch'),
                    ):
                        view.refusals.clear()  # Require a journal entry for each request.
                        status, _, body = await self.api(
                            'POST', '/api/phone', {**scope_a, 'action': 'paint', 'epoch': token},
                            cookie=cookie_a, csrf=csrf_a,
                        )
                        self.assertEqual((status, body), (409, {
                            'ok': False, 'code': 'stale_view', 'message': 'Wait for the current Phone picture.',
                        }))
                        self.assertEqual(self.last_journal_detail(), f'phone={phone.name} phase=paint reason={reason}')
                    generation.assert_not_called()
                self.assertIs(view.streams.get(frame_key), registration)
                self.assertIs(view.frames.get(frame_key), expected_frame)
                self.assertEqual(view.retirements[tab][4], saved_records)
                self.assertIsNone(stream.acknowledged)

        # Selection retirement clears the evidence.
        self.assertEqual((await self.api('POST', '/api/phone', {'action': 'close', 'view': tab, 'lifetime': 2},
                                         cookie=cookie_a, csrf=csrf_a))[0], 200)
        self.assertNotIn(tab, view.retirements)

        # Selection eviction at VIEW_LIMIT clears the oldest tab's evidence.
        first_tab = f'{1:032x}'
        status, _, first = await self.api('POST', '/api/phone',
                                          {'phone': phone.name, 'view': first_tab, 'lifetime': 1, 'action': 'frame',
                                           'stream': True, 'refresh': True},
                                          cookie=cookie_a, csrf=csrf_a)
        self.assertEqual(status, 200)
        first_stream = view.streams[(phone.name, first_tab)]
        first_stream.connection, first_stream.attachment = writer, attachment
        self.assertTrue(view.record_retirement(first_stream.capture_stamp(writer, attachment),
                                               'service_generation_changed', 'offline'))
        self.assertIn(first_tab, view.retirements)
        for i in range(2, 68):
            other_tab = f'{i:032x}'
            await self.api('POST', '/api/phone',
                           {'phone': phone.name, 'view': other_tab, 'lifetime': 1, 'action': 'frame', 'refresh': True},
                           cookie=cookie_a, csrf=csrf_a)
        self.assertNotIn(first_tab, view.retirements)

    async def test_obsolete_producer_writes_suppressed_and_marked_recovery_on_next_valid_geometry(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        png_a = PNG
        png_obsolete = PNG + b'OBSOLETE'
        png_recovery = PNG + b'RECOVERED'
        png_wide = PNG[:16] + struct.pack('>II', 640, 360)
        current_png = png_a
        prepared_ready, release_prepared = asyncio.Event(), asyncio.Event()
        reentered_after_reject = asyncio.Event()
        hold_prepared = False
        awaiting_reentry = False
        max_captures = 12
        capture_count = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal capture_count, cap_error
            before_dispatch()
            capture_count += 1
            if capture_count > max_captures:
                cap_error = f'adb shell exceeded cap {max_captures}'
                raise RuntimeError(cap_error)
            return current_png if command == 'screencap -p' else b''

        adb = SimpleNamespace(shell=shell, interrupt=lambda: None)
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        phone.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab_a, tab_b = '7' * 32, '8' * 32
        path_a = f'/ws/phone?view={tab_a}&lifetime=1'
        fields_a = {'phone': phone.name, 'view': tab_a, 'lifetime': 1}
        fields_b = {'phone': phone.name, 'view': tab_b, 'lifetime': 1}

        async def post(fields, action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status, _, first_a = await post(fields_a, 'frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        token1 = first_a['frame']['epoch']
        stream_id = first_a['frame']['stream_id']
        view = self.facade.ctl.owner_phone_view
        stream_a = view.streams[(phone.name, tab_a)]
        original_next_update = stream_a.next_update

        async def gated_next_update(*args, **kwargs):
            nonlocal hold_prepared, awaiting_reentry
            if awaiting_reentry:
                awaiting_reentry = False
                reentered_after_reject.set()
            result = await original_next_update(*args, **kwargs)
            if hold_prepared:
                hold_prepared = False
                prepared_ready.set()
                await release_prepared.wait()
                awaiting_reentry = True
            return result

        stream_a.next_update = gated_next_update

        ws_a = await self.open_rfb(path_a, cookie)
        try:
            await ws_a.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic1 = await asyncio.wait_for(ws_a.recv(), 1)
            self.assertTrue(pic1.endswith(f'phone:{stream_id}:{token1}'.encode()))
            self.assertEqual((await post(fields_a, 'paint', epoch=token1))[0], 200)

            # Prepare an incremental update on Tab A and hold AFTER next_update returns its prepared update,
            # directly at serve()'s synchronous write boundary.
            current_png = png_obsolete
            hold_prepared = True
            with self.bounded_stream_sleep():
                await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                await asyncio.wait_for(prepared_ready.wait(), 2)

                # Drive geometry retirement through production admission (Tab B resize 640x360).
                current_png = png_wide
                status_b, _, wide = await post(fields_b, 'frame', refresh=True)
                self.assertEqual((status_b, wide['frame']['width'], wide['frame']['height']), (200, 640, 360))
                self.assertIsNone(stream_a.sent)
                self.assertIsNone(stream_a.picture)

                # Release the prepared obsolete update directly into serve()'s final synchronous write check.
                release_prepared.set()
                await asyncio.wait_for(reentered_after_reject.wait(), 2)
                self.assertIsNone(stream_a.sent)
                self.assertEqual((await post(fields_a, 'paint', epoch=token1))[0], 409)

                # Drive recovery through production admission; the very next wire message must be the full marked update.
                current_png = png_recovery
                status_b2, _, back = await post(fields_b, 'frame')
                self.assertEqual((status_b2, back['frame']['width'], back['frame']['height']), (200, 360, 640))
                status_a2, _, second_a = await post(fields_a, 'frame', stream=True)
                self.assertEqual(status_a2, 200)
                token2 = second_a['frame']['epoch']
                self.assertEqual(second_a['frame']['stream_id'], stream_id)
                self.assertNotEqual(token2, token1)

                pic2 = await asyncio.wait_for(ws_a.recv(), 1)
                self.assertIn(png_recovery, pic2)
                self.assertNotIn(b'OBSOLETE', pic2)
                self.assertEqual(struct.unpack('>BBH4H', pic2[:12]), (0, 0, 2, 0, 0, 360, 640))
                self.assertTrue(pic2.endswith(f'phone:{stream_id}:{token2}'.encode()))
                self.assertEqual(stream_a.sent, token2)
                self.assertEqual((await post(fields_a, 'paint', epoch=token2))[0], 200)
        finally:
            release_prepared.set()
            await ws_a.close()
            self.assertIsNone(cap_error)

    async def test_fold_vnc_mid_encode_geometry_change_suppresses_write_and_recovers_marked(self):
        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              stop=Mock(), interrupt=Mock(), remember_debugging_port=AsyncMock(),
                              remembered_debugging_port=lambda: None)
        rows1 = [bytes([1, 2, 3] * 16) for _ in range(16)]
        # Only rows 2..5, columns 8..15 change -> cropped 8x4 incremental update.
        rows_crop = list(rows1)
        for row_idx in range(2, 6):
            rows_crop[row_idx] = bytes([1, 2, 3] * 8 + [9, 8, 7] * 8)
        rows_obsolete = [bytes([4, 5, 6] * 16) for _ in range(16)]
        rows_recovery = [bytes([7, 8, 9] * 16) for _ in range(16)]
        sample_index = 0
        max_iterations = 12
        encode_calls = 0
        encode_sizes = []
        cap_error = None
        prepared_ready, release_prepared = asyncio.Event(), asyncio.Event()
        reentered_after_reject = asyncio.Event()
        hold_prepared = False
        awaiting_reentry = False
        still_sample = (PNG, 16, 16)

        async def stream_sample(gen, after):
            nonlocal sample_index, cap_error
            sample_index += 1
            if sample_index > max_iterations:
                cap_error = f'stream_sample exceeded cap {max_iterations}'
                raise RuntimeError(cap_error)
            if sample_index == 1:
                return FoldPaint(), rows1, 16, 16
            if sample_index == 2:
                return FoldPaint(), rows_crop, 16, 16
            if sample_index == 3:
                return FoldPaint(), rows_obsolete, 16, 16
            return FoldPaint(), rows_recovery, 16, 16

        async def encode_jpeg(cropped, width, height, quality):
            nonlocal encode_calls, cap_error
            encode_calls += 1
            if encode_calls > max_iterations:
                cap_error = f'encode_jpeg exceeded cap {max_iterations}'
                raise RuntimeError(cap_error)
            encode_sizes.append((width, height))
            if sample_index == 2:
                return b'\xff\xd8CROP'
            if sample_index == 3:
                return b'\xff\xd8OBSOLETE'
            return b'\xff\xd8FULL' + bytes([len(cropped)])

        async def screenshot(**_kw):
            return still_sample

        vnc = SimpleNamespace(
            generation=lambda: ('vnc', 1), stop=Mock(), input_started=False,
            fenced=True, connected_profile='lq', profile='lq', view_size=(16, 16),
            profile_notice=None, can_encode=lambda: True, cancel_pointer=Mock(),
            watch=lambda: None, unwatch=lambda: None, screenshot=screenshot,
            stream_sample=stream_sample, encode_jpeg=encode_jpeg,
        )
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'vnc'
        routes = PhoneRoutes(self.tmp / 'phone-routes.json')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, phone_routes=routes, journal=Mock())
        cookie, csrf = await self.session()
        tab_a, tab_b = '9' * 32, '9' * 31 + 'b'
        path = f'/ws/phone?view={tab_a}&lifetime=1'
        fields_a = {'phone': fold.name, 'view': tab_a, 'lifetime': 1}
        fields_b = {'phone': fold.name, 'view': tab_b, 'lifetime': 1}

        async def post(fields, action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status, _, first = await post(fields_a, 'frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        token1 = first['frame']['epoch']
        stream_id = first['frame']['stream_id']
        view = self.facade.ctl.owner_phone_view
        stream = view.streams[(fold.name, tab_a)]
        original_next_update = stream.next_update

        async def gated_next_update(*args, **kwargs):
            nonlocal hold_prepared, awaiting_reentry
            if awaiting_reentry:
                awaiting_reentry = False
                reentered_after_reject.set()
            result = await original_next_update(*args, **kwargs)
            if hold_prepared:
                hold_prepared = False
                prepared_ready.set()
                await release_prepared.wait()
                awaiting_reentry = True
            return result

        stream.next_update = gated_next_update
        ws = await self.open_rfb(path, cookie, size=(16, 16))
        try:
            # 1. Initial full marked update.
            await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 16, 16))
            pic1 = await asyncio.wait_for(ws.recv(), 1)
            self.assertEqual(struct.unpack('>BBH4Hi', pic1[:16]), (0, 0, 2, 0, 0, 16, 16, 7))
            self.assertTrue(pic1.endswith(f'phone:{stream_id}:{token1}'.encode()))
            self.assertEqual((await post(fields_a, 'paint', epoch=token1))[0], 200)

            # 2. Positive valid cropped, unmarked incremental update.
            await ws.send(struct.pack('>BB4H', 3, 1, 0, 0, 16, 16))
            inc_pic = await asyncio.wait_for(ws.recv(), 1)
            self.assertEqual(struct.unpack('>BBH4Hi', inc_pic[:16]), (0, 0, 1, 8, 2, 8, 4, 7))
            self.assertIn(b'\xff\xd8CROP', inc_pic)
            self.assertNotIn(b'phone:', inc_pic)
            self.assertEqual(encode_sizes[-1], (8, 4))
            self.assertEqual((stream.sent, stream.acknowledged), (token1, token1))

            # 3. Hold a prepared incremental update right after next_update returns, at serve()'s write boundary.
            hold_prepared = True
            await ws.send(struct.pack('>BB4H', 3, 1, 0, 0, 16, 16))
            await asyncio.wait_for(prepared_ready.wait(), 2)

            # Drive geometry retirement through production admission (Tab B still capture with 32x16 size).
            still_sample = (PNG[:16] + struct.pack('>II', 32, 16), 32, 16)
            status_b, _, wide = await post(fields_b, 'frame', refresh=True)
            self.assertEqual((status_b, wide['frame']['width'], wide['frame']['height']), (200, 32, 16))
            self.assertIsNone(stream.sent)
            self.assertIsNone(stream.picture)

            # Release prepared obsolete update; serve()'s final synchronous fence rejects it before write/sent.
            release_prepared.set()
            await asyncio.wait_for(reentered_after_reject.wait(), 2)
            self.assertIsNone(stream.sent)

            # Drive recovery through production admission (geometry returns to 16x16, then Tab A polls).
            still_sample = (PNG, 16, 16)
            status_b2, _, back = await post(fields_b, 'frame')
            self.assertEqual((status_b2, back['frame']['width'], back['frame']['height']), (200, 16, 16))
            status, _, second = await post(fields_a, 'frame', stream=True)
            self.assertEqual(status, 200)
            token2 = second['frame']['epoch']
            self.assertNotEqual(token2, token1)
            pic2 = await asyncio.wait_for(ws.recv(), 1)
            self.assertEqual(struct.unpack('>BBH4Hi', pic2[:16]), (0, 0, 2, 0, 0, 16, 16, 7))
            self.assertIn(b'\xff\xd8FULL\x10', pic2)
            self.assertNotIn(b'OBSOLETE', pic2)
            self.assertTrue(pic2.endswith(f'phone:{stream_id}:{token2}'.encode()))
            self.assertEqual(stream.sent, token2)
            self.assertEqual((await post(fields_a, 'paint', epoch=token2))[0], 200)
        finally:
            release_prepared.set()
            await ws.close()
            self.assertIsNone(cap_error)

    async def test_fold_same_size_panel_switch_retires_other_selection_and_recovers_marked(self):
        panel = (0, 1000)
        max_shell_calls = 24
        shell_calls = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal shell_calls, cap_error
            await adb_admit(before_dispatch, **options)
            shell_calls += 1
            if shell_calls > max_shell_calls:
                cap_error = f'adb shell exceeded cap {max_shell_calls}'
                raise RuntimeError(cap_error)
            if command == DISPLAY_QUERY:
                return display_listing(display_row(*panel, size=(360, 640)))
            return PNG if command == f'screencap -p -d {panel[1]}' else b''

        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              shell=shell, stop=lambda: None, interrupt=lambda: None,
                              remember_debugging_port=self._noop, remembered_debugging_port=lambda: None)
        vnc = SimpleNamespace(generation=lambda: ('vnc', 1), stop=lambda: None, input_started=False)
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'adb'
        fold.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()
        tab_a, tab_b = 'a' * 31 + '1', 'b' * 31 + '2'
        fields_a = {'phone': fold.name, 'view': tab_a, 'lifetime': 1}
        fields_b = {'phone': fold.name, 'view': tab_b, 'lifetime': 1}

        async def post(fields, action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status_a, _, first_a = await post(fields_a, 'frame', stream=True, refresh=True)
        status_b, _, first_b = await post(fields_b, 'frame', stream=True, refresh=True)
        self.assertEqual((status_a, status_b), (200, 200))
        view = self.facade.ctl.owner_phone_view
        stream_a = view.streams[(fold.name, tab_a)]
        stream_b = view.streams[(fold.name, tab_b)]

        ws_a = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
        ws_b = await self.open_rfb(f'/ws/phone?view={tab_b}&lifetime=1', cookie)
        try:
            await ws_a.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            await ws_b.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            self.assertTrue((await asyncio.wait_for(ws_a.recv(), 1)).endswith(
                f"phone:{first_a['frame']['stream_id']}:{first_a['frame']['epoch']}".encode()))
            self.assertTrue((await asyncio.wait_for(ws_b.recv(), 1)).endswith(
                f"phone:{first_b['frame']['stream_id']}:{first_b['frame']['epoch']}".encode()))
            self.assertEqual((await post(fields_a, 'paint', epoch=first_a['frame']['epoch']))[0], 200)
            self.assertEqual((await post(fields_b, 'paint', epoch=first_b['frame']['epoch']))[0], 200)

            # Switch to same-size Panel 1; Tab A's incremental capture retires Panel 0's stream, bumps geometry,
            # and retires Tab B's picture authority too.
            panel = (1, 1001)
            with self.bounded_stream_sleep():
                await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                await self.recv_eof(ws_a)
            self.assertNotIn((fold.name, tab_a), view.streams)
            self.assertNotIn((fold.name, tab_a), view.frames)
            self.assertIsNone(stream_b.picture)
            self.assertIsNone(stream_b.sent)

            # Even if Panel 0 returns, Tab A's old token has no authority and Tab B's old token is rejected.
            panel = (0, 1000)
            self.assertEqual((await post(fields_a, 'tap', epoch=first_a['frame']['epoch'], x=1, y=1))[0], 409)
            self.assertEqual((await post(fields_b, 'tap', epoch=first_b['frame']['epoch'], x=1, y=1))[0], 409)

            # Tab A recovers on Panel 1 with a new stream and complete marked picture.
            panel = (1, 1001)
            status_a2, _, second_a = await post(fields_a, 'frame', stream=True)
            self.assertEqual(status_a2, 200)
            self.assertNotEqual(second_a['frame']['stream_id'], first_a['frame']['stream_id'])
            self.assertEqual(view.streams[(fold.name, tab_a)].display.panel, (1, '1001'))
            ws_a2 = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
            try:
                await ws_a2.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
                pic2 = await asyncio.wait_for(ws_a2.recv(), 1)
                self.assertTrue(pic2.endswith(
                    f"phone:{second_a['frame']['stream_id']}:{second_a['frame']['epoch']}".encode()))
                self.assertEqual((await post(fields_a, 'paint', epoch=second_a['frame']['epoch']))[0], 200)
            finally:
                await ws_a2.close()
        finally:
            await ws_a.close()
            await ws_b.close()
            self.assertIsNone(cap_error)

    async def test_cleanup_and_sample_publication_cannot_alter_replacement_selection_or_writer(self):
        # 1. Detached producer cleanup cannot clear a replacement attachment's writer, sent, acknowledged, or pointer.
        adb = SimpleNamespace(paired=Mock(return_value=True), generation=Mock(return_value=('adb', 1)),
                              stop=Mock(), interrupt=Mock(), remember_debugging_port=AsyncMock(),
                              remembered_debugging_port=Mock(return_value=None))
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked_sample(*_args):
            entered.set()
            await release.wait()
            raise Refused('phone_display', 'old sample aborted')

        vnc = SimpleNamespace(
            generation=Mock(return_value=('vnc', 1)), stop=Mock(), input_started=False,
            fenced=True, connected_profile='lq', profile='lq', view_size=(16, 16),
            profile_notice=None, can_encode=Mock(return_value=True), cancel_pointer=Mock(),
            watch=Mock(), unwatch=Mock(), screenshot=AsyncMock(return_value=(PNG, 16, 16)),
            stream_sample=AsyncMock(side_effect=blocked_sample),
        )
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'vnc'
        routes = PhoneRoutes(self.tmp / 'phone-routes.json')
        ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, phone_routes=routes, journal=Mock())
        view = PhoneView(ctl)
        tab, session = 'c' * 31 + '1', object()
        first = await view.request({'action': 'frame', 'phone': fold.name, 'view': tab,
                                    'lifetime': 1, 'refresh': True, 'stream': True}, session=session)
        stream = view.streams[(fold.name, tab)]
        first_sock, second_sock = phone_stream.socket.socketpair()
        try:
            client_r, client_w = await asyncio.open_connection(sock=first_sock)
            server_r, server_w = await asyncio.open_connection(sock=second_sock)
        except BaseException:
            first_sock.close()
            second_sock.close()
            raise
        serve_task = asyncio.create_task(stream.serve(server_r, server_w))
        try:
            self.assertEqual(await asyncio.wait_for(client_r.readexactly(12), 1), b'RFB 003.008\n')
            client_w.write(b'RFB 003.008\n')
            self.assertEqual(await asyncio.wait_for(client_r.readexactly(2), 1), b'\x01\x01')
            client_w.write(b'\x01')
            self.assertEqual(await asyncio.wait_for(client_r.readexactly(4), 1), bytes(4))
            client_w.write(b'\x01')
            await asyncio.wait_for(client_r.readexactly(29), 1)
            client_w.write(struct.pack('>BB4H', 3, 0, 0, 0, 16, 16))
            await client_w.drain()
            await asyncio.wait_for(entered.wait(), 2)

            # Simulate replacement writer/attachment taking ownership before old producer finishes finally:.
            replacement_writer, replacement_attachment = object(), object()
            stream.connection = replacement_writer
            stream.attachment = replacement_attachment
            stream.sent = stream.acknowledged = 999
            stream.sent_attachment = replacement_attachment
            vnc.cancel_pointer.reset_mock()
            vnc.unwatch.reset_mock()
            release.set()
            await asyncio.wait_for(serve_task, 2)

            self.assertIs(stream.connection, replacement_writer)
            self.assertIs(stream.attachment, replacement_attachment)
            self.assertEqual((stream.sent, stream.acknowledged), (999, 999))
            self.assertIs(stream.sent_attachment, replacement_attachment)
            vnc.cancel_pointer.assert_not_called()
            vnc.unwatch.assert_called_once_with()
            self.assertNotIn(tab, view.retirements)
        finally:
            client_w.close()
            if not serve_task.done():
                serve_task.cancel()
                await asyncio.gather(serve_task, return_exceptions=True)

        # 2. Stale capture_stream cannot overwrite adb_samples, retire a replacement stream, or record evidence.
        ready = self.tmp / 'phone-ready-stale'
        ready.touch()
        cap_entered, cap_release = asyncio.Event(), asyncio.Event()
        cap_calls = 0

        async def dev_shell(command, *, before_dispatch, **options):
            nonlocal cap_calls
            before_dispatch()
            cap_calls += 1
            if cap_calls == 2:
                cap_entered.set()
                await cap_release.wait()
                return PNG + b'STALE'
            return PNG

        dev_adb = SimpleNamespace(shell=AsyncMock(side_effect=dev_shell), interrupt=Mock())
        dev = Phone(Config(state=self.tmp), adb=dev_adb, ready=ready)
        dev_ctl = SimpleNamespace(phone=dev, phones={dev.name: dev}, journal=Mock())
        dev_view = PhoneView(dev_ctl)
        tab2, sess2 = 'c' * 31 + '2', object()
        await dev_view.request({'action': 'frame', 'phone': dev.name, 'view': tab2,
                                'lifetime': 1, 'refresh': True, 'stream': True}, session=sess2)
        old_stream = dev_view.streams[(dev.name, tab2)]
        old_w, old_att = SimpleNamespace(transport=SimpleNamespace(abort=Mock())), object()
        old_stream.connection, old_stream.attachment = old_w, old_att
        old_stamp = old_stream.capture_stamp(old_w, old_att)
        stale_cap = asyncio.create_task(dev_view.capture_stream(old_stream, 0, stamp=old_stamp))
        await asyncio.wait_for(cap_entered.wait(), 2)

        # Replace the selection (lifetime=2) before stale capture finishes.
        dev_view.select(tab2, 2, dev.name, session=sess2, route='adb')
        replacement_stream = phone_stream.PhoneStream(dev_view, dev, (tab2, 2), sess2, None,
                                                      dev.generation(), 'adb', (360, 640))
        dev_view.streams[(dev.name, tab2)] = replacement_stream
        sentinel_sample = (('sentinel',), 0.0, (PNG, (360, 640)))
        dev_view.adb_samples[dev.name] = sentinel_sample
        cap_release.set()
        with self.assertRaises(Refused) as err:
            await asyncio.wait_for(stale_cap, 2)
        self.assertEqual(err.exception.details['reason'], 'stream_retired')
        self.assertIs(dev_view.streams.get((dev.name, tab2)), replacement_stream)
        self.assertEqual(dev_view.adb_samples.get(dev.name), sentinel_sample)
        self.assertNotIn(tab2, dev_view.retirements)

    async def test_paint_old_or_unknown_token_does_not_observe_or_abort_current_issuance_source(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        max_captures = 12
        capture_calls = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal capture_calls, cap_error
            before_dispatch()
            capture_calls += 1
            if capture_calls > max_captures:
                cap_error = f'adb shell exceeded cap {max_captures}'
                raise RuntimeError(cap_error)
            return PNG if command == 'screencap -p' else b''

        adb = SimpleNamespace(shell=shell, interrupt=lambda: None)
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        gen_value = ('adb', 1)
        gen_calls = 0

        def generation():
            nonlocal gen_calls
            gen_calls += 1
            return gen_value

        phone.generation = generation
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab = 'd' * 31 + '1'
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status1, _, first = await post('frame', stream=True, refresh=True)
        self.assertEqual(status1, 200)
        token1 = first['frame']['epoch']
        # Supersede token1 with token2 on the same selection/stream.
        status2, _, second = await post('frame', stream=True, refresh=True)
        self.assertEqual(status2, 200)
        token2 = second['frame']['epoch']
        self.assertNotEqual(token2, token1)
        view = self.facade.ctl.owner_phone_view
        stream = view.streams[(phone.name, tab)]
        ws = await self.open_rfb(path, cookie)
        try:
            await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic2 = await asyncio.wait_for(ws.recv(), 1)
            self.assertTrue(pic2.endswith(f"phone:{second['frame']['stream_id']}:{token2}".encode()))
            self.assertEqual(stream.sent, token2)

            # Current source now becomes unavailable while token2 is live and has not observed loss.
            gen_value = None
            gen_calls_before = gen_calls
            # Queue old token1 and an unknown token behind the lock; neither may observe source or abort token2.
            lock_held = asyncio.Event()
            release_lock = asyncio.Event()

            async def hold_lock():
                async with phone.control.lock:
                    lock_held.set()
                    await release_lock.wait()

            holder = asyncio.create_task(hold_lock())
            await asyncio.wait_for(lock_held.wait(), 1)
            old_paint = asyncio.create_task(post('paint', epoch=token1))
            unknown_paint = asyncio.create_task(post('paint', epoch=token2 + 999))
            await asyncio.sleep(0)
            release_lock.set()
            await holder

            for request in (old_paint, unknown_paint):
                status, _, body = await asyncio.wait_for(request, 2)
                self.assertEqual((status, body['code']), (409, 'stale_view'))
            self.assertEqual(self.last_journal_detail(),
                             f'phone={phone.name} phase=paint reason=paint_token_mismatch cause=token_mismatch')

            self.assertEqual(gen_calls, gen_calls_before)
            self.assertNotIn(tab, view.retirements)
            self.assertIsNotNone(stream.connection)
            self.assertEqual(view.frames[(phone.name, tab)][1], token2)

            # Submitting the actual current token2 observes its offline source loss and retires token2.
            view.refusals.clear()
            cur_status, _, _ = await post('paint', epoch=token2)
            self.assertEqual(cur_status, 409)
            self.assertEqual(self.last_journal_detail(),
                             f'phone={phone.name} phase=paint reason=service_generation_changed cause=offline')
            self.assertEqual(view.retirements[tab][4][token2], ('service_generation_changed', 'offline'))
            await self.recv_eof(ws)
        finally:
            await ws.close()
            self.assertIsNone(cap_error)

    async def test_queued_paint_spanning_source_loss_and_control_advance_preserves_retained_reason(self):
        ready = self.tmp / 'phone-ready'
        ready.touch()
        capture_entered, release_capture = asyncio.Event(), asyncio.Event()
        max_captures = 12
        capture_calls = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal capture_calls, cap_error
            before_dispatch()
            capture_calls += 1
            if capture_calls > max_captures:
                cap_error = f'adb shell exceeded cap {max_captures}'
                raise RuntimeError(cap_error)
            if capture_calls == 2:
                capture_entered.set()
                await release_capture.wait()
                raise Refused('phone_adb', 'The dev phone ADB connection ended during the operation.')
            return PNG

        adb = SimpleNamespace(shell=shell, interrupt=lambda: None, connect=self._no_connect)
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        gen_value = ('adb', 1)
        phone.generation = lambda: gen_value
        phone.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab = 'd' * 31 + '2'
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status, _, first = await post('frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        token1 = first['frame']['epoch']
        view = self.facade.ctl.owner_phone_view
        paint_entered = asyncio.Event()
        original_paint = view.paint

        async def gated_paint(*args, **kwargs):
            paint_entered.set()
            return await original_paint(*args, **kwargs)

        view.paint = gated_paint
        original_record = view.record_retirement
        advanced = False

        def record_then_advance(*args, **kwargs):
            nonlocal advanced
            recorded = original_record(*args, **kwargs)
            if recorded and not advanced:
                advanced = True
                phone.control.resume('fixture')
            return recorded

        view.record_retirement = record_then_advance

        ws = await self.open_rfb(path, cookie)
        try:
            await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic1 = await asyncio.wait_for(ws.recv(), 1)
            self.assertTrue(pic1.endswith(f"phone:{first['frame']['stream_id']}:{token1}".encode()))

            with self.bounded_stream_sleep():
                await ws.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                await asyncio.wait_for(capture_entered.wait(), 2)
                # Queue paint for token1 while capture holds control.lock.
                queued_paint = asyncio.create_task(post('paint', epoch=token1))
                await asyncio.wait_for(paint_entered.wait(), 2)
                await asyncio.sleep(0)
                gen_value = None
                release_capture.set()
                paint_status, _, paint_body = await asyncio.wait_for(queued_paint, 2)

            self.assertTrue(advanced)
            self.assertEqual((paint_status, paint_body['code']), (409, 'stale_view'))
            self.assertEqual(self.last_journal_detail(),
                             f'phone={phone.name} phase=paint reason=service_generation_changed cause=offline')
            self.assertNotIn((phone.name, tab), view.frames)
            self.assertEqual(view.retirements[tab][4][token1], ('service_generation_changed', 'offline'))

            # Only the current token gets phone_interrupted when both paints span a control advance.
            gen_value = ('adb', 2)
            status, _, recovered = await post('frame', stream=True, refresh=True)
            self.assertEqual(status, 200)
            current_token = recovered['frame']['epoch']
            self.assertEqual(view.frames[(phone.name, tab)][1], current_token)
            self.assertNotIn(current_token, view.retirements[tab][4])
            lock_held, release_lock = asyncio.Event(), asyncio.Event()

            async def hold_lock():
                async with phone.control.lock:
                    lock_held.set()
                    await release_lock.wait()

            paint_entered.clear()
            holder = asyncio.create_task(hold_lock())
            await asyncio.wait_for(lock_held.wait(), 1)
            interrupted_paint = asyncio.create_task(post('paint', epoch=current_token))
            await asyncio.wait_for(paint_entered.wait(), 2)
            paint_entered.clear()
            unknown_paint = asyncio.create_task(post('paint', epoch=0))
            await asyncio.wait_for(paint_entered.wait(), 2)
            phone.control.takeover('fixture')
            release_lock.set()
            await holder
            int_status, _, int_body = await asyncio.wait_for(interrupted_paint, 2)
            self.assertEqual((int_status, int_body['code']), (409, 'phone_interrupted'))
            status, _, body = await asyncio.wait_for(unknown_paint, 2)
            self.assertEqual((status, body['code']), (409, 'stale_view'))
            self.assertEqual(self.last_journal_detail(),
                             f'phone={phone.name} phase=paint reason=paint_token_mismatch cause=token_mismatch')
        finally:
            release_capture.set()
            await ws.close()
            self.assertIsNone(cap_error)

    async def test_closed_writer_and_relay_teardown_suppress_write_and_sent_publication(self):
        ready = self.tmp / 'phone-ready-writer'
        ready.touch()
        adb = SimpleNamespace(shell=AsyncMock(return_value=PNG), interrupt=Mock())
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        view = PhoneView(ctl)
        tab, session = 'd' * 31 + '3', object()

        async def make_client_reader():
            reader = asyncio.StreamReader()
            reader.feed_data(b'RFB 003.008\n\x01\x01' + struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            return reader

        # 1. Mocked writer/transport whose write() marks transport closing without raising synchronously:
        #    sent must NEVER be published.
        shown1 = await view.request({'action': 'frame', 'phone': phone.name, 'view': tab,
                                     'lifetime': 1, 'refresh': True, 'stream': True}, session=session)
        token1 = shown1['frame']['epoch']
        stream1 = view.streams[(phone.name, tab)]
        sent_snapshots = []

        class SilentCloseWriter:
            def __init__(self):
                self.closing = False
                self.writes = []
                self.transport = SimpleNamespace(
                    is_closing=lambda: self.closing,
                    abort=lambda: setattr(self, 'closing', True),
                )

            def is_closing(self):
                return self.closing

            def write(self, data):
                self.writes.append(data)
                if len(self.writes) == 5:
                    # 5th write is the framebuffer update after the 4 handshake writes:
                    # simulate asyncio StreamWriter.write marking transport closing without raising.
                    self.closing = True

            async def drain(self):
                sent_snapshots.append(stream1.sent)

            def close(self):
                self.closing = True

            async def wait_closed(self):
                pass

        writer1 = SilentCloseWriter()
        reader1 = await make_client_reader()
        await asyncio.wait_for(stream1.serve(reader1, writer1), 2)
        self.assertEqual(len(writer1.writes), 5)
        self.assertEqual(sent_snapshots, [None])  # only handshake drain ran; update drain was never reached
        self.assertIsNone(stream1.sent)
        self.assertIsNone(stream1.sent_attachment)
        self.assertIsNone(stream1.connection)
        with self.assertRaises(Refused) as paint_err:
            await view.request({'action': 'paint', 'phone': phone.name, 'view': tab,
                                'lifetime': 1, 'epoch': token1}, session=session)
        self.assertEqual(paint_err.exception.details['reason'], 'stream_disconnected')

        # 2. Relay starts closing its socketpair end while producer holds a prepared update at serve()'s write fence:
        #    writer.write is never called for the update and sent stays None.
        shown2 = await view.request({'action': 'frame', 'phone': phone.name, 'view': tab,
                                     'lifetime': 2, 'refresh': True, 'stream': True}, session=session)
        stream2 = view.streams[(phone.name, tab)]
        prepared_ready, release_prepared = asyncio.Event(), asyncio.Event()
        original_next = stream2.next_update

        async def hold_after_next(*args, **kwargs):
            result = await original_next(*args, **kwargs)
            prepared_ready.set()
            await release_prepared.wait()
            return result

        stream2.next_update = hold_after_next
        writer2 = SilentCloseWriter()
        relay_closing = False
        relay_writer = SimpleNamespace(
            is_closing=lambda: relay_closing,
            transport=SimpleNamespace(is_closing=lambda: relay_closing, abort=lambda: None),
        )
        egress = SimpleNamespace(
            is_closing=lambda: False,
            transport=SimpleNamespace(is_closing=lambda: False, abort=lambda: None),
        )
        stream2.egress = egress
        stream2.relay_writer = relay_writer
        reader2 = await make_client_reader()
        serve_task = asyncio.create_task(stream2.serve(reader2, writer2, egress=egress, relay_writer=relay_writer))
        try:
            await asyncio.wait_for(prepared_ready.wait(), 2)
            self.assertEqual(len(writer2.writes), 4)  # handshake only
            # Simulate rfb.relay closing its socketpair end on viewer EOF before releasing the prepared update.
            relay_closing = True
            release_prepared.set()
            await asyncio.wait_for(serve_task, 2)
            self.assertEqual(len(writer2.writes), 4)  # update bytes were NEVER written
            self.assertIsNone(stream2.sent)
            self.assertIsNone(stream2.connection)
        finally:
            release_prepared.set()
            if not serve_task.done():
                serve_task.cancel()
                await asyncio.gather(serve_task, return_exceptions=True)

    async def test_fold_mid_capture_display_changed_retires_all_tabs_and_forces_fresh_geometry_on_other_tab_repoll(self):
        panel_before = (0, 1000)
        panel_after = (0, 1000)
        switch_mid_capture = False
        display_queries = 0
        last_screencap_cmd = None
        max_shell_calls = 24
        shell_calls = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal display_queries, switch_mid_capture, panel_before, last_screencap_cmd, shell_calls, cap_error
            await adb_admit(before_dispatch, **options)
            shell_calls += 1
            if shell_calls > max_shell_calls:
                cap_error = f'adb shell exceeded cap {max_shell_calls}'
                raise RuntimeError(cap_error)
            if command == DISPLAY_QUERY:
                display_queries += 1
                if switch_mid_capture:
                    # First query of the capture returns Panel 0, second query returns Panel 1.
                    if last_screencap_cmd != 'mid':
                        return display_listing(display_row(*panel_before, size=(360, 640)))
                    switch_mid_capture = False
                    panel_before = panel_after
                    return display_listing(display_row(*panel_after, size=(360, 640)))
                return display_listing(display_row(*panel_before, size=(360, 640)))
            if command.startswith('screencap -p -d '):
                last_screencap_cmd = 'mid' if switch_mid_capture else command
                return PNG
            return b''

        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              shell=shell, stop=lambda: None, interrupt=lambda: None,
                              remember_debugging_port=self._noop, remembered_debugging_port=lambda: None)
        vnc = SimpleNamespace(generation=lambda: ('vnc', 1), stop=lambda: None, input_started=False)
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'adb'
        fold.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()
        tab_a, tab_b = 'e' * 31 + '1', 'e' * 31 + '2'
        fields_a = {'phone': fold.name, 'view': tab_a, 'lifetime': 1}
        fields_b = {'phone': fold.name, 'view': tab_b, 'lifetime': 1}

        async def post(fields, action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status_a, _, first_a = await post(fields_a, 'frame', stream=True, refresh=True)
        status_b, _, first_b = await post(fields_b, 'frame', stream=True, refresh=True)
        self.assertEqual((status_a, status_b), (200, 200))
        view = self.facade.ctl.owner_phone_view
        view_session = view.views[fold.name]
        stream_b = view.streams[(fold.name, tab_b)]

        ws_a = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
        ws_b = await self.open_rfb(f'/ws/phone?view={tab_b}&lifetime=1', cookie)
        try:
            await ws_a.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            await ws_b.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            self.assertTrue((await asyncio.wait_for(ws_a.recv(), 1)).endswith(
                f"phone:{first_a['frame']['stream_id']}:{first_a['frame']['epoch']}".encode()))
            self.assertTrue((await asyncio.wait_for(ws_b.recv(), 1)).endswith(
                f"phone:{first_b['frame']['stream_id']}:{first_b['frame']['epoch']}".encode()))
            self.assertEqual((await post(fields_a, 'paint', epoch=first_a['frame']['epoch']))[0], 200)
            self.assertEqual((await post(fields_b, 'paint', epoch=first_b['frame']['epoch']))[0], 200)

            # Switch between the two real DISPLAY_QUERY calls inside capture_display_picture -> exception path.
            panel_after = (1, 1001)
            switch_mid_capture = True
            with self.bounded_stream_sleep():
                await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                await self.recv_eof(ws_a)

            self.assertNotIn((fold.name, tab_a), view.streams)
            self.assertNotIn((fold.name, tab_a), view.frames)
            self.assertNotIn((fold.name, tab_b), view.frames)
            self.assertIsNone(stream_b.picture)
            self.assertIsNone(stream_b.sent)
            self.assertIsNone(stream_b.acknowledged)
            self.assertIsNone(fold.picture_display(view_session))
            self.assertIsNone(fold.bounds.get(view_session))
            self.assertNotIn(fold.name, view.committed_geometry)

            # Repoll Tab B BEFORE Tab A recovers: must NOT reuse cached Panel 0 fast path; must query fresh Panel 1.
            queries_before_b = display_queries
            status_b2, _, second_b = await post(fields_b, 'frame', stream=True)
            self.assertEqual(status_b2, 200)
            self.assertGreater(display_queries, queries_before_b)
            self.assertEqual(last_screencap_cmd, 'screencap -p -d 1001')
            self.assertNotEqual(second_b['frame']['stream_id'], first_b['frame']['stream_id'])
            self.assertNotEqual(second_b['frame']['epoch'], first_b['frame']['epoch'])
            self.assertEqual(view.streams[(fold.name, tab_b)].display.panel, (1, '1001'))

            # Now Tab A recovers on Panel 1 with a new stream and complete marked picture.
            status_a2, _, second_a = await post(fields_a, 'frame', stream=True)
            self.assertEqual(status_a2, 200)
            self.assertNotEqual(second_a['frame']['stream_id'], first_a['frame']['stream_id'])
            self.assertEqual(view.streams[(fold.name, tab_a)].display.panel, (1, '1001'))
            ws_a2 = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
            try:
                await ws_a2.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
                pic2 = await asyncio.wait_for(ws_a2.recv(), 1)
                self.assertTrue(pic2.endswith(
                    f"phone:{second_a['frame']['stream_id']}:{second_a['frame']['epoch']}".encode()))
                self.assertEqual((await post(fields_a, 'paint', epoch=second_a['frame']['epoch']))[0], 200)
            finally:
                await ws_a2.close()
        finally:
            await ws_a.close()
            await ws_b.close()
            self.assertIsNone(cap_error)

    async def test_fold_other_tab_capture_preserves_attached_stream_on_unchanged_and_forbids_retired_token_reuse(self):
        panel = (0, 1000)
        current_png = PNG
        b_capture_entered, release_b_capture = asyncio.Event(), asyncio.Event()
        hold_next_display = False
        max_shell_calls = 30
        shell_calls = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal hold_next_display, shell_calls, cap_error
            await adb_admit(before_dispatch, **options)
            shell_calls += 1
            if shell_calls > max_shell_calls:
                cap_error = f'adb shell exceeded cap {max_shell_calls}'
                raise RuntimeError(cap_error)
            if command == DISPLAY_QUERY:
                if hold_next_display:
                    hold_next_display = False
                    b_capture_entered.set()
                    await release_b_capture.wait()
                return display_listing(display_row(*panel, size=(360, 640)))
            return current_png if command == f'screencap -p -d {panel[1]}' else b''

        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              shell=shell, stop=lambda: None, interrupt=lambda: None,
                              remember_debugging_port=self._noop, remembered_debugging_port=lambda: None)
        vnc = SimpleNamespace(generation=lambda: ('vnc', 1), stop=lambda: None, input_started=False)
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'adb'
        fold.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()
        tab_a, tab_b = 'f' * 31 + '1', 'f' * 31 + '2'
        fields_a = {'phone': fold.name, 'view': tab_a, 'lifetime': 1}
        fields_b = {'phone': fold.name, 'view': tab_b, 'lifetime': 1}

        async def post(fields, action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status_a, _, first_a = await post(fields_a, 'frame', stream=True, refresh=True)
        self.assertEqual(status_a, 200)
        token_a1 = first_a['frame']['epoch']
        stream_id_a = first_a['frame']['stream_id']
        view = self.facade.ctl.owner_phone_view
        view_session = view.views[fold.name]
        stream_a = view.streams[(fold.name, tab_a)]

        ws_a = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
        try:
            await ws_a.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic1 = await asyncio.wait_for(ws_a.recv(), 1)
            self.assertTrue(pic1.endswith(f'phone:{stream_id_a}:{token_a1}'.encode()))
            self.assertEqual((await post(fields_a, 'paint', epoch=token_a1))[0], 200)
            geom_before = view.geometry[fold.name]

            # 1. Unchanged still capture on Tab B keeps shared fold bounds/display intact during its read;
            #    Tab A's producer checking during this await must NOT retire Tab A's picture.
            obs_a1 = fold.picture_displays[view_session]
            hold_next_display = True
            b_task = asyncio.create_task(post(fields_b, 'frame', refresh=True))
            await asyncio.wait_for(b_capture_entered.wait(), 2)
            # Confirm owner phone ADB capture did not clear the shared internal view's bounds or display before reading.
            self.assertEqual(fold.bounds.get(view_session), (360, 640))
            self.assertIs(fold.picture_displays.get(view_session), obs_a1)

            # Run Tab A's live producer mid-poll through a pending incremental FBUR while Tab B's await holds the lock.
            producer_checked = asyncio.Event()
            original_capture_stream = view.capture_stream

            async def gated_capture_stream(*args, **kwargs):
                producer_checked.set()
                return await original_capture_stream(*args, **kwargs)

            view.capture_stream = gated_capture_stream
            try:
                with self.bounded_stream_sleep():
                    await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                    await asyncio.wait_for(producer_checked.wait(), 2)
                    self.assertEqual(fold.bounds.get(view_session), (360, 640))
                    self.assertIs(fold.picture_displays.get(view_session), obs_a1)
                    self.assertEqual(stream_a.picture[1], token_a1)
                    self.assertEqual((stream_a.sent, stream_a.acknowledged), (token_a1, token_a1))
                    self.assertEqual(view.frames[(fold.name, tab_a)][1], token_a1)

                    current_png = PNG + b'UNCHANGED_GEOM'
                    release_b_capture.set()
                    status_b, _, still_b = await asyncio.wait_for(b_task, 2)
                    self.assertEqual((status_b, still_b['status']), (200, 'ready'))
                    self.assertEqual(view.geometry[fold.name], geom_before)
                    inc_a = await asyncio.wait_for(ws_a.recv(), 1)
                    self.assertIn(current_png, inc_a)
                    self.assertNotIn(b'phone:', inc_a)
            finally:
                view.capture_stream = original_capture_stream
            # Compatible poll on Tab A preserves token_a1, sent, and acknowledged.
            status_poll, _, polled_a = await post(fields_a, 'frame', stream=True)
            self.assertEqual((status_poll, polled_a['frame']['epoch']), (200, token_a1))
            self.assertEqual((stream_a.sent, stream_a.acknowledged), (token_a1, token_a1))

            # 2. Changed capture on Tab B (Panel 1) bumps geometry and retires Tab A's picture & token eligibility.
            panel = (1, 1001)
            status_b2, _, still_b2 = await post(fields_b, 'frame', refresh=True)
            self.assertEqual((status_b2, still_b2['status']), (200, 'ready'))
            self.assertGreater(view.geometry[fold.name], geom_before)
            self.assertIsNone(stream_a.picture)
            self.assertIsNone(stream_a.sent)
            self.assertIsNone(stream_a.acknowledged)
            self.assertNotIn((fold.name, tab_a), view.frames)

            # Even if Panel 0 returns on Tab B, Tab A's next poll mints a fresh token and rejects late ACK of token_a1.
            panel = (0, 1000)
            status_b3, _, _ = await post(fields_b, 'frame', refresh=True)
            self.assertEqual(status_b3, 200)
            status_a2, _, second_a = await post(fields_a, 'frame', stream=True)
            self.assertEqual(status_a2, 200)
            token_a2 = second_a['frame']['epoch']
            self.assertNotEqual(token_a2, token_a1)
            await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
            pic2 = await asyncio.wait_for(ws_a.recv(), 1)
            self.assertTrue(pic2.endswith(f'phone:{stream_id_a}:{token_a2}'.encode()))
            self.assertEqual((await post(fields_a, 'paint', epoch=token_a1))[0], 409)
            self.assertEqual((await post(fields_a, 'paint', epoch=token_a2))[0], 200)

            # 3. Real picture retirement without a geometry bump also removes token-reuse eligibility.
            stream_a.retire_picture()
            status_a3, _, third_a = await post(fields_a, 'frame', stream=True)
            self.assertEqual(status_a3, 200)
            token_a3 = third_a['frame']['epoch']
            self.assertNotEqual(token_a3, token_a2)
            self.assertEqual((await post(fields_a, 'paint', epoch=token_a2))[0], 409)
        finally:
            release_b_capture.set()
            await ws_a.close()
            self.assertIsNone(cap_error)

    async def test_adb_source_loss_invalidates_matching_cache_without_clearing_replacement_sample(self):
        ready = self.tmp / 'phone-ready-cache'
        ready.touch()
        png_initial = PNG
        png_pre_loss = PNG + b'PRELOSS'
        png_post_loss = PNG + b'POSTLOSS'
        current_png = png_initial
        gen_value = ('adb', 1)
        max_captures = 12
        capture_calls = 0
        cap_error = None

        async def shell(command, *, before_dispatch, **options):
            nonlocal capture_calls, cap_error
            before_dispatch()
            capture_calls += 1
            if capture_calls > max_captures:
                cap_error = f'adb shell exceeded cap {max_captures}'
                raise RuntimeError(cap_error)
            return current_png if command == 'screencap -p' else b''

        adb = SimpleNamespace(shell=shell, interrupt=lambda: None, connect=self._no_connect)
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        phone.generation = lambda: gen_value
        phone.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab = 'f' * 31 + '3'
        path = f'/ws/phone?view={tab}&lifetime=1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        async def post(action, **kw):
            return await self.api('POST', '/api/phone', {**fields, 'action': action, **kw},
                                  cookie=cookie, csrf=csrf)

        status, _, first = await post('frame', stream=True, refresh=True)
        self.assertEqual(status, 200)
        token1 = first['frame']['epoch']
        stream_id = first['frame']['stream_id']
        view = self.facade.ctl.owner_phone_view
        stream1 = view.streams[(phone.name, tab)]

        ws1 = await self.open_rfb(path, cookie)
        try:
            await ws1.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic1 = await asyncio.wait_for(ws1.recv(), 1)
            self.assertIn(png_initial, pic1)
            self.assertTrue(pic1.endswith(f'phone:{stream_id}:{token1}'.encode()))

            # Incremental capture populates adb_samples with PNG_PRE_LOSS inside its reuse interval.
            current_png = png_pre_loss
            with self.bounded_stream_sleep():
                await ws1.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                inc = await asyncio.wait_for(ws1.recv(), 1)
                self.assertIn(png_pre_loss, inc)
            self.assertIn(phone.name, view.adb_samples)
            self.assertEqual(view.adb_samples[phone.name][2][0], png_pre_loss)
            stale_stamp = stream1.capture_stamp(stream1.connection, stream1.attachment)

            # Pre-capture source check observes loss while the pre-loss cache entry is still live.
            gen_value = None
            with self.bounded_stream_sleep():
                await ws1.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                await self.recv_eof(ws1)
            self.assertNotIn(phone.name, view.adb_samples)
        finally:
            await ws1.close()
            self.assertIsNone(cap_error)

        # Source returns with the IDENTICAL generation and geometry within the reuse interval, now showing PNG_POST_LOSS.
        gen_value = ('adb', 1)
        current_png = png_post_loss
        ws2 = await self.open_rfb(path, cookie)
        try:
            status2, _, second = await post('frame', stream=True)
            self.assertEqual(status2, 200)
            token2 = second['frame']['epoch']
            self.assertEqual(second['frame']['stream_id'], stream_id)
            self.assertNotEqual(token2, token1)
            await ws2.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic2 = await asyncio.wait_for(ws2.recv(), 1)
            self.assertIn(png_post_loss, pic2)
            self.assertNotIn(b'PRELOSS', pic2)
            self.assertTrue(pic2.endswith(f'phone:{stream_id}:{token2}'.encode()))
            self.assertEqual((await post('paint', epoch=token2))[0], 200)

            # Stale failure for the detached pre-loss stamp must NOT clear the replacement sample.
            replacement_sample = view.adb_samples[phone.name]
            self.assertEqual(replacement_sample[2][0], png_post_loss)
            gen_value = None
            self.assertIsNone(view.observe_source_loss(stale_stamp))
            self.assertEqual(view.adb_samples.get(phone.name), replacement_sample)
        finally:
            await ws2.close()
            self.assertIsNone(cap_error)

    async def test_bounded_stream_sleep_yields_scopes_and_fails_observably_past_cap(self):
        real_sleep = asyncio.sleep
        ready = self.tmp / 'phone-ready-cap'
        ready.touch()
        shell_calls = 0

        async def shell(command, *, before_dispatch, **options):
            nonlocal shell_calls
            before_dispatch()
            shell_calls += 1
            return PNG if command == 'screencap -p' else b''

        adb = SimpleNamespace(shell=shell, interrupt=lambda: None, connect=self._no_connect)
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        view = PhoneView(ctl)
        tab, session = 'f' * 31 + '4', object()
        await view.request({'action': 'frame', 'phone': phone.name, 'view': tab,
                            'lifetime': 1, 'refresh': True, 'stream': True}, session=session)
        stream = view.streams[(phone.name, tab)]
        writer = SimpleNamespace(is_closing=lambda: False,
                                 transport=SimpleNamespace(is_closing=lambda: False, abort=lambda: None))
        attachment = object()
        stream.connection, stream.attachment = writer, attachment
        stream.initial = None
        stamp = stream.capture_stamp(writer, attachment)
        self.assertIsNotNone(stamp)
        key = (stamp.generation, stamp.control_epoch, stamp.geometry, stamp.display)
        view.adb_samples[phone.name] = (key, asyncio.get_running_loop().time(), (PNG, (360, 640)))
        shell_calls_before = shell_calls
        peer_turns = 0

        async def peer():
            nonlocal peer_turns
            for _ in range(2):
                peer_turns += 1
                await real_sleep(0)

        with self.assertRaisesRegex(AssertionError, 'exceeded cap 3'):
            with self.bounded_stream_sleep(limit=3) as sleeper:
                self.assertIs(asyncio.sleep, real_sleep)
                self.assertIs(phone_stream.asyncio.Event, asyncio.Event)
                await asyncio.sleep(0)
                self.assertEqual(sleeper.calls, 0)

                spin_task = asyncio.create_task(stream.adb_update(PNG, stamp))
                peer_task = asyncio.create_task(peer())
                results = await asyncio.gather(spin_task, return_exceptions=True)
                self.assertEqual(peer_turns, 2)
                await peer_task

                self.assertEqual(shell_calls, shell_calls_before)
                self.assertEqual(sleeper.calls, 4)
                self.assertIsInstance(results[0], AssertionError)
                self.assertIsNotNone(sleeper.cap_error)

        self.assertIs(phone_stream.asyncio, asyncio)

    async def test_set_route_retires_stale_stream_ledger_and_orphan_proof_while_preserving_unaffected_scopes(self):
        ready = self.tmp / 'phone-ready-route'
        ready.touch()

        async def dev_shell(command, *, before_dispatch, **options):
            before_dispatch()
            return PNG if command == 'screencap -p' else b''

        dev_adb = SimpleNamespace(shell=dev_shell, interrupt=lambda: None, connect=self._no_connect)
        dev = Phone(Config(state=self.tmp), adb=dev_adb, ready=ready)
        fold_adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                                   stop=lambda: None, interrupt=lambda: None)
        rows = [bytes([10, 20, 30] * 16) for _ in range(16)]
        sample_calls = 0

        async def fold_stream_sample(_gen, after):
            nonlocal sample_calls
            sample_calls += 1
            if sample_calls > 4:
                raise RuntimeError('fold_stream_sample exceeded cap 4')
            if after is not None:
                await asyncio.Future()
            return FoldPaint(), rows, 16, 16

        async def fold_encode_jpeg(*_args):
            return b'\xff\xd8\xff\xd9'

        fold_vnc = SimpleNamespace(
            generation=lambda: ('vnc', 1), stop=lambda: None, input_started=False,
            fenced=True, view_size=(16, 16), profile='lq', connected_profile='lq',
            profile_notice='', can_encode=lambda: True, cancel_pointer=lambda *_: None,
            watch=lambda *_: None, unwatch=lambda *_: None,
            stream_sample=fold_stream_sample,
            encode_jpeg=fold_encode_jpeg,
        )
        fold = FoldPhone(Config(state=self.tmp), None, adb=fold_adb, vnc=fold_vnc)
        fold.connect_route = AsyncMock(return_value=True)
        fold.route = 'vnc'
        routes = PhoneRoutes(self.tmp / 'phone-routes.json')
        meta = 'com.example.metaapp'
        routes.save(meta, dev.name, 'adb')
        original_version = routes.version(meta)
        changed_version = original_version + 1
        self.facade.ctl = SimpleNamespace(
            phone=dev, phones={dev.name: dev, fold.name: fold}, phone_routes=routes, journal=Mock(),
        )
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()

        async def post(doc, *, auth=(cookie_a, csrf_a)):
            return await self.api('POST', '/api/phone', doc, cookie=auth[0], csrf=auth[1])

        other_pkg = 'org.example.other'
        tab_affected = 'a' * 31 + '1'
        tab_unscoped = 'a' * 31 + '2'
        tab_other = 'a' * 31 + '3'
        tab_orphan_proof = 'a' * 31 + '4'
        tab_retired_ledger = 'a' * 31 + '5'

        # Enroll affected scope (dev phone, original meta route), an independent affected tab whose ledger survives retire_frame,
        # an unscoped dev tab, an other-package phone tab, and a live phone tab that will hold an orphan phone preset
        # proof with the obsolete meta route scope.
        status, _, shown_affected = await post({
            'action': 'frame', 'phone': dev.name, 'view': tab_affected, 'lifetime': 1,
            'package': meta, 'route_version': original_version, 'stream': True, 'refresh': True,
        })
        self.assertEqual(status, 200)
        status, _, _ = await post({
            'action': 'frame', 'phone': dev.name, 'view': tab_retired_ledger, 'lifetime': 1,
            'package': meta, 'route_version': original_version, 'stream': True, 'refresh': True,
        })
        self.assertEqual(status, 200)
        status, _, shown_unscoped = await post({
            'action': 'frame', 'phone': dev.name, 'view': tab_unscoped, 'lifetime': 1,
            'stream': True, 'refresh': True,
        })
        self.assertEqual(status, 200)
        status, _, _ = await post({
            'action': 'frame', 'phone': fold.name, 'view': tab_other, 'lifetime': 1,
            'package': other_pkg, 'route_version': 0, 'stream': True, 'refresh': True, 'select_route': True,
        })
        self.assertEqual(status, 200)
        status, _, _ = await post({
            'action': 'frame', 'phone': fold.name, 'view': tab_orphan_proof, 'lifetime': 1,
            'stream': True, 'refresh': True,
        })
        self.assertEqual(status, 200)

        view = self.facade.ctl.owner_phone_view
        session_a = view.enrollments[tab_affected][2]
        affected_stream = view.streams[(dev.name, tab_affected)]
        affected_stream.stop = Mock(wraps=affected_stream.stop)
        retired_ledger_stream = view.streams[(dev.name, tab_retired_ledger)]
        unscoped_stream = view.streams[(dev.name, tab_unscoped)]
        other_stream = view.streams[(fold.name, tab_other)]
        orphan_live_stream = view.streams[(fold.name, tab_orphan_proof)]

        # Simulate producer source loss: frame already popped while unattached stream registration and ledger remain.
        writer = SimpleNamespace(transport=SimpleNamespace(abort=lambda: None))
        attachment = object()
        affected_stream.connection, affected_stream.attachment = writer, attachment
        stamp_affected = affected_stream.capture_stamp(writer, attachment)
        self.assertTrue(view.record_retirement(stamp_affected, 'service_generation_changed', 'offline'))
        affected_stream.connection = affected_stream.attachment = None
        view.frames.pop((dev.name, tab_affected))
        self.assertNotIn((dev.name, tab_affected), view.frames)
        self.assertIn((dev.name, tab_affected), view.streams)
        self.assertIsNone(affected_stream.connection)
        self.assertIsNone(affected_stream.attachment)
        self.assertIn(tab_affected, view.retirements)

        # Independent enrolled tab: retirement evidence survives retire_frame after both frame and stream disappear.
        retired_ledger_stream.connection, retired_ledger_stream.attachment = writer, attachment
        stamp_retired_ledger = retired_ledger_stream.capture_stamp(writer, attachment)
        self.assertTrue(view.record_retirement(stamp_retired_ledger, 'service_generation_changed', 'offline'))
        retired_ledger_stream.connection = retired_ledger_stream.attachment = None
        view.retire_frame((dev.name, tab_retired_ledger))
        self.assertNotIn((dev.name, tab_retired_ledger), view.frames)
        self.assertNotIn((dev.name, tab_retired_ledger), view.streams)
        self.assertIn(tab_retired_ledger, view.retirements)

        # Unaffected ledgers and phone preset replacement proofs.
        unscoped_stream.connection, unscoped_stream.attachment = writer, attachment
        self.assertTrue(view.record_retirement(unscoped_stream.capture_stamp(writer, attachment),
                                               'service_generation_changed', 'offline'))
        other_stream.connection, other_stream.attachment = writer, attachment
        self.assertTrue(view.record_retirement(other_stream.capture_stamp(writer, attachment),
                                               'service_generation_changed', 'offline'))
        view.preset_retired[(fold.name, tab_orphan_proof)] = (
            'old-orphan', (tab_orphan_proof, 1), session_a, (meta, original_version), 1,
        )
        view.preset_retired[(fold.name, tab_other)] = (
            'old-other', (tab_other, 1), session_a, (other_pkg, 0), 1,
        )
        view.preset_retired[(fold.name, tab_unscoped)] = (
            'old-unscoped', (tab_unscoped, 1), session_a, None, 1,
        )

        # Active in-scope operation on dev phone should be cancelled on changed save, not on no-op/refused.
        active_task = Mock()
        view.active[dev.name] = ((meta, original_version), shown_affected['frame']['epoch'], active_task)

        # 1. No-op set_route save is inert.
        status, _, noop_body = await post({
            'action': 'set_route', 'package': meta, 'phone': dev.name, 'route': 'adb', 'route_version': original_version,
        })
        self.assertEqual((status, noop_body['route_version']), (200, original_version))
        self.assertIn((dev.name, tab_affected), view.streams)
        self.assertIn(tab_affected, view.retirements)
        self.assertIn(tab_retired_ledger, view.retirements)
        self.assertIn((fold.name, tab_orphan_proof), view.preset_retired)
        active_task.cancel.assert_not_called()

        # 2. Stale CAS set_route save is refused and inert.
        status, _, stale_save = await post({
            'action': 'set_route', 'package': meta, 'phone': fold.name, 'route': 'vnc', 'route_version': 99,
        })
        self.assertEqual((status, stale_save['code']), (409, 'stale_route'))
        self.assertIn((dev.name, tab_affected), view.streams)
        self.assertIn(tab_affected, view.retirements)
        self.assertIn(tab_retired_ledger, view.retirements)
        self.assertIn((fold.name, tab_orphan_proof), view.preset_retired)
        active_task.cancel.assert_not_called()

        # 3. Changed set_route save retires obsolete stream, ledgers, orphan proof, and active task.
        status, _, saved = await post({
            'action': 'set_route', 'package': meta, 'phone': fold.name, 'route': 'vnc', 'route_version': original_version,
        })
        self.assertEqual(status, 200)
        self.assertEqual((saved['package'], saved['phone'], saved['route'], saved['route_version']),
                         (meta, fold.name, 'vnc', changed_version))
        self.assertNotIn((dev.name, tab_affected), view.streams)
        affected_stream.stop.assert_called_once()
        self.assertNotIn(tab_affected, view.retirements)
        self.assertNotIn(tab_retired_ledger, view.retirements)
        self.assertNotIn((fold.name, tab_orphan_proof), view.preset_retired)
        # Orphan proof removal did NOT retire the live phone selection/frame/stream.
        self.assertIn((fold.name, tab_orphan_proof), view.frames)
        self.assertIs(view.streams.get((fold.name, tab_orphan_proof)), orphan_live_stream)
        active_task.cancel.assert_called_once_with('phone route changed')
        view.active.pop(dev.name, None)

        # Selection lifetime and enrollment ownership fences remain intact.
        self.assertEqual(view.selections[tab_affected], (1, dev.name))
        self.assertIs(view.enrollments[tab_affected][2], session_a)
        status, _, hijacked = await post({
            'action': 'frame', 'phone': fold.name, 'view': tab_affected, 'lifetime': 2,
            'package': meta, 'route_version': changed_version, 'refresh': True,
        }, auth=(cookie_b, csrf_b))
        self.assertEqual((status, hijacked['code']), (409, 'stale_view'))
        self.assertEqual(self.last_journal_detail(), f'phone={fold.name} phase=frame reason=session_mismatch')

        # Unscoped and other-package registrations, ledgers, and phone proofs are preserved.
        self.assertIn((dev.name, tab_unscoped), view.frames)
        self.assertIs(view.streams.get((dev.name, tab_unscoped)), unscoped_stream)
        self.assertIn(tab_unscoped, view.retirements)
        self.assertIn((fold.name, tab_unscoped), view.preset_retired)
        self.assertIn((fold.name, tab_other), view.frames)
        self.assertIs(view.streams.get((fold.name, tab_other)), other_stream)
        self.assertIn(tab_other, view.retirements)
        self.assertIn((fold.name, tab_other), view.preset_retired)

        # 4. Old route version is still refused with stale_route.
        status, _, old_paint = await post({
            'action': 'paint', 'phone': dev.name, 'view': tab_affected, 'lifetime': 1,
            'package': meta, 'route_version': original_version, 'epoch': shown_affected['frame']['epoch'],
        })
        self.assertEqual((status, old_paint['code']), (409, 'stale_route'))

        # 5. Live fresh scope recovery on phone VNC streams and paints cleanly.
        status, _, recovered = await post({
            'action': 'frame', 'phone': fold.name, 'view': tab_affected, 'lifetime': 2,
            'package': meta, 'route_version': changed_version, 'stream': True, 'refresh': True, 'select_route': True,
        })
        self.assertEqual((status, recovered['status'], recovered['route']), (200, 'ready', 'vnc'))
        new_token = recovered['frame']['epoch']
        ws = await self.open_rfb(f'/ws/phone?view={tab_affected}&lifetime=2', cookie_a, size=(16, 16))
        try:
            await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 16, 16))
            pic = await asyncio.wait_for(ws.recv(), 2)
            self.assertTrue(pic.endswith(f"phone:{recovered['frame']['stream_id']}:{new_token}".encode()))
            paint_status, _, paint_body = await post({
                'action': 'paint', 'phone': fold.name, 'view': tab_affected, 'lifetime': 2,
                'package': meta, 'route_version': changed_version, 'epoch': new_token,
            })
            self.assertEqual((paint_status, paint_body), (200, {'ok': True, 'done': True}))
            self.assertEqual(view.streams[(fold.name, tab_affected)].acknowledged, new_token)
        finally:
            await ws.close()

    async def test_queued_http_paint_rejects_revoked_or_expired_session_under_lock_without_relay_or_ledger_lookup(self):
        ready = self.tmp / 'phone-ready-paint-session'
        ready.touch()

        async def shell(command, *, before_dispatch, **options):
            before_dispatch()
            return PNG if command == 'screencap -p' else b''

        adb = SimpleNamespace(shell=shell, interrupt=lambda: None, connect=self._no_connect)
        phone = Phone(Config(state=self.tmp), adb=adb, ready=ready)
        self.facade.ctl = SimpleNamespace(phone=phone, phones={phone.name: phone}, journal=Mock())
        cookie, csrf = await self.session()
        tab = 'b' * 31 + '1'
        fields = {'phone': phone.name, 'view': tab, 'lifetime': 1}

        status, _, shown = await self.api('POST', '/api/phone', {**fields, 'action': 'frame', 'stream': True, 'refresh': True},
                                          cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        token = shown['frame']['epoch']
        view = self.facade.ctl.owner_phone_view
        stream = view.streams[(phone.name, tab)]
        # No relay attached, but retained retirement evidence exists for this token.
        self.assertIsNone(stream.session_live)
        self.assertIsNone(stream.connection)
        writer = SimpleNamespace(transport=SimpleNamespace(abort=lambda: None))
        attachment = object()
        stream.connection, stream.attachment = writer, attachment
        self.assertTrue(view.record_retirement(stream.capture_stamp(writer, attachment),
                                               'service_generation_changed', 'offline'))
        stream.connection = stream.attachment = None

        retirement_calls = 0
        original_retirement = view.retirement_reason

        def spy_retirement(*args, **kwargs):
            nonlocal retirement_calls
            retirement_calls += 1
            return original_retirement(*args, **kwargs)

        view.retirement_reason = spy_retirement
        refusals = []
        original_journal_refusal = view.journal_refusal

        def spy_journal_refusal(doc, error):
            refusals.append((doc.get('action'), error))
            return original_journal_refusal(doc, error)

        view.journal_refusal = spy_journal_refusal
        paint_entered = asyncio.Event()
        original_paint = view.paint

        async def gated_paint(*args, **kwargs):
            paint_entered.set()
            return await original_paint(*args, **kwargs)

        view.paint = gated_paint

        # 1. Revoke the authenticated session while paint is queued on phone.control.lock.
        lock_held, release_lock = asyncio.Event(), asyncio.Event()

        async def hold_lock():
            async with phone.control.lock:
                lock_held.set()
                await release_lock.wait()

        holder = asyncio.create_task(hold_lock())
        await asyncio.wait_for(lock_held.wait(), 1)
        try:
            queued = asyncio.create_task(
                self.api('POST', '/api/phone', {**fields, 'action': 'paint', 'epoch': token},
                         cookie=cookie, csrf=csrf)
            )
            await asyncio.wait_for(paint_entered.wait(), 2)
            await asyncio.sleep(0)
            self.assertTrue(self.sessions._replace({}))
        finally:
            release_lock.set()
            await holder

        paint_status, _, paint_body = await asyncio.wait_for(queued, 2)
        self.assertEqual(paint_status, 409)
        self.assertEqual(paint_body, {'ok': False, 'code': 'stale_view', 'message': 'Open the current Phone view.'})
        self.assertEqual(len(refusals), 1)
        self.assertEqual((refusals[0][0], refusals[0][1].code, refusals[0][1].details.get('reason')),
                         ('paint', 'stale_view', 'session_closed'))
        self.assertEqual(self.last_journal_detail(), f'phone={phone.name} phase=paint reason=session_closed')
        self.assertEqual(retirement_calls, 0)
        self.assertIsNone(stream.acknowledged)

        # 2. Live HTTP paint held under lock succeeds without renewing session.seen beyond the dispatcher touch,
        # and expired queued paint rejects cleanly with its own audited refusal.
        self.sessions.idle = 10
        with patch.object(web.time, 'time', return_value=10_000) as clock:
            cookie2, csrf2 = await self.session()
            tab2 = 'b' * 31 + '2'
            fields2 = {'phone': phone.name, 'view': tab2, 'lifetime': 1}
            status, _, shown2 = await self.api('POST', '/api/phone',
                                               {**fields2, 'action': 'frame', 'stream': True, 'refresh': True},
                                               cookie=cookie2, csrf=csrf2)
            self.assertEqual(status, 200)
            token2 = shown2['frame']['epoch']
            session2 = view.enrollments[tab2][2]
            ws = await self.open_rfb(f'/ws/phone?view={tab2}&lifetime=1', cookie2)
            try:
                await ws.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
                pic2 = await asyncio.wait_for(ws.recv(), 2)
                self.assertTrue(pic2.endswith(f"phone:{shown2['frame']['stream_id']}:{token2}".encode()))
                clock.return_value = 10_001
                paint_entered.clear()
                lock_held.clear()
                release_lock.clear()
                holder_live = asyncio.create_task(hold_lock())
                await asyncio.wait_for(lock_held.wait(), 1)
                try:
                    live_paint = asyncio.create_task(
                        self.api('POST', '/api/phone', {**fields2, 'action': 'paint', 'epoch': token2},
                                 cookie=cookie2, csrf=csrf2)
                    )
                    await asyncio.wait_for(paint_entered.wait(), 2)
                    await asyncio.sleep(0)
                    self.assertEqual(session2.seen, 10_001)
                    clock.return_value = 10_005
                finally:
                    release_lock.set()
                    await holder_live
                ok_status, _, ok_body = await asyncio.wait_for(live_paint, 2)
                self.assertEqual((ok_status, ok_body), (200, {'ok': True, 'done': True}))
                self.assertEqual(view.streams[(phone.name, tab2)].acknowledged, token2)
                self.assertEqual(session2.seen, 10_001)
            finally:
                await ws.close()

            # Direct controller-only caller omitting session_live keeps existing contract.
            direct_session = view.enrollments[tab2][2]
            with self.assertRaises(Refused) as err:
                await view.request({**fields2, 'action': 'paint', 'epoch': token2}, session=direct_session)
            self.assertEqual(err.exception.details.get('reason'), 'stream_disconnected')

            # Queue paint with no relay and retained evidence, then expire idle deadline before lock release.
            tab3 = 'b' * 31 + '3'
            fields3 = {'phone': phone.name, 'view': tab3, 'lifetime': 1}
            status, _, shown3 = await self.api('POST', '/api/phone',
                                               {**fields3, 'action': 'frame', 'stream': True, 'refresh': True},
                                               cookie=cookie2, csrf=csrf2)
            self.assertEqual(status, 200)
            token3 = shown3['frame']['epoch']
            stream3 = view.streams[(phone.name, tab3)]
            stream3.connection, stream3.attachment = writer, attachment
            self.assertTrue(view.record_retirement(stream3.capture_stamp(writer, attachment),
                                                   'service_generation_changed', 'offline'))
            stream3.connection = stream3.attachment = None

            retirement_calls = 0
            paint_entered.clear()
            lock_held.clear()
            release_lock.clear()
            holder2 = asyncio.create_task(hold_lock())
            await asyncio.wait_for(lock_held.wait(), 1)
            try:
                queued2 = asyncio.create_task(
                    self.api('POST', '/api/phone', {**fields3, 'action': 'paint', 'epoch': token3},
                             cookie=cookie2, csrf=csrf2)
                )
                await asyncio.wait_for(paint_entered.wait(), 2)
                await asyncio.sleep(0)
                clock.return_value += self.sessions.idle
            finally:
                release_lock.set()
                await holder2

            exp_status, _, exp_body = await asyncio.wait_for(queued2, 2)
            self.assertEqual(exp_status, 409)
            self.assertEqual(exp_body, {'ok': False, 'code': 'stale_view', 'message': 'Open the current Phone view.'})
            self.assertEqual(len(refusals), 2)
            self.assertIsNot(refusals[1][1], refusals[0][1])
            self.assertEqual((refusals[1][0], refusals[1][1].code, refusals[1][1].details.get('reason')),
                             ('paint', 'stale_view', 'session_closed'))
            self.assertEqual(retirement_calls, 0)
            self.assertIsNone(stream3.acknowledged)

    async def test_late_size_changing_dev_adb_capture_cannot_corrupt_current_tab_across_close_supersession_or_eviction(self):
        ready = self.tmp / 'phone-ready-late-dev'
        ready.touch()
        png_360 = PNG
        png_640 = PNG[:16] + struct.pack('>II', 640, 360)
        current_png = png_360
        hold_capture = False
        capture_entered, release_capture = asyncio.Event(), asyncio.Event()
        max_shell_calls = 40
        shell_calls = 0
        cap_error = None
        taps = []

        async def shell(command, *, before_dispatch, **options):
            nonlocal hold_capture, shell_calls, cap_error
            before_dispatch()
            shell_calls += 1
            if shell_calls > max_shell_calls:
                cap_error = f'adb shell exceeded cap {max_shell_calls}'
                raise RuntimeError(cap_error)
            if command == 'screencap -p':
                if hold_capture:
                    hold_capture = False
                    capture_entered.set()
                    await release_capture.wait()
                return current_png
            if command.startswith('input tap '):
                taps.append(command)
            return b''

        dev_adb = SimpleNamespace(shell=shell, interrupt=lambda: None, connect=self._no_connect)
        dev = Phone(Config(state=self.tmp), adb=dev_adb, ready=ready)
        dev.control.takeover('fixture')
        fold_adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                                   shell=AsyncMock(return_value=b''), stop=lambda: None, interrupt=lambda: None,
                                   remember_debugging_port=self._noop, remembered_debugging_port=lambda: None)
        fold_vnc = SimpleNamespace(generation=lambda: ('vnc', 1), stop=lambda: None, input_started=False)
        fold = FoldPhone(Config(state=self.tmp), None, adb=fold_adb, vnc=fold_vnc)
        self.facade.ctl = SimpleNamespace(phone=dev, phones={dev.name: dev, fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()

        async def post(doc):
            return await self.api('POST', '/api/phone', doc, cookie=cookie, csrf=csrf)

        tab_a = 'd' * 31 + '1'
        fields_a = {'phone': dev.name, 'view': tab_a, 'lifetime': 1}
        status_a, _, first_a = await post({**fields_a, 'action': 'frame', 'stream': True, 'refresh': True})
        self.assertEqual(status_a, 200)
        token_a = first_a['frame']['epoch']
        stream_id_a = first_a['frame']['stream_id']
        view = self.facade.ctl.owner_phone_view
        view_session = view.views[dev.name]
        stream_a = view.streams[(dev.name, tab_a)]

        ws_a = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
        try:
            await ws_a.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic1 = await asyncio.wait_for(ws_a.recv(), 2)
            self.assertTrue(pic1.endswith(f'phone:{stream_id_a}:{token_a}'.encode()))
            self.assertEqual((await post({**fields_a, 'action': 'paint', 'epoch': token_a}))[0], 200)

            # Populate adb_samples so we prove stale captures never disturb sample state either.
            current_png = png_360 + b'SAMPLE'
            with self.bounded_stream_sleep():
                await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                inc = await asyncio.wait_for(ws_a.recv(), 2)
                self.assertIn(current_png, inc)
            sample_before = view.adb_samples[dev.name]
            geom_before = view.geometry[dev.name]
            committed_before = view.committed_geometry[dev.name]

            # Hold a size-changing (640x360) dev ADB capture on Tab B across close and supersession.
            for idx, mode in enumerate(('close', 'supersede'), start=1):
                with self.subTest(mode=mode):
                    tab_b = f'e{idx}' + '0' * 30
                    fields_b = {'phone': dev.name, 'view': tab_b, 'lifetime': 1}
                    current_png = png_640
                    hold_capture = True
                    capture_entered.clear()
                    release_capture.clear()
                    stale_task = asyncio.create_task(post({**fields_b, 'action': 'frame', 'refresh': True}))
                    try:
                        await asyncio.wait_for(capture_entered.wait(), 2)
                        if mode == 'close':
                            close_status, _, _ = await post({'action': 'close', 'view': tab_b, 'lifetime': 2})
                            self.assertEqual(close_status, 200)
                        else:
                            session_obj = view.enrollments[tab_b][2]
                            self.assertTrue(view.select(tab_b, 2, fold.name, session=session_obj, route='adb'))
                    finally:
                        release_capture.set()

                    stale_status, _, stale_body = await asyncio.wait_for(stale_task, 2)
                    self.assertEqual((stale_status, stale_body['code']), (409, 'stale_view'))
                    # Tab A's shared bounds, committed geometry, geometry counter, sample, frame, and stream stay intact.
                    self.assertEqual(dev.bounds.get(view_session), (360, 640))
                    self.assertEqual(view.committed_geometry.get(dev.name), committed_before)
                    self.assertEqual(view.geometry.get(dev.name), geom_before)
                    self.assertEqual(view.adb_samples.get(dev.name), sample_before)
                    self.assertEqual(view.frames[(dev.name, tab_a)][1], token_a)
                    self.assertEqual(stream_a.picture[1], token_a)
                    self.assertEqual((stream_a.sent, stream_a.acknowledged), (token_a, token_a))

            # Tab A's picture remains usable for live input and compatible polling.
            tap_status, _, _ = await post({**fields_a, 'action': 'tap', 'epoch': token_a, 'x': 10, 'y': 20})
            self.assertEqual(tap_status, 200)
            self.assertEqual(taps[-1], 'input tap 10 20')
            poll_status, _, polled_a = await post({**fields_a, 'action': 'frame', 'stream': True})
            self.assertEqual((poll_status, polled_a['frame']['epoch']), (200, token_a))

            # Fresh current capture on Tab A at (640, 360) still publishes cleanly and bumps geometry.
            current_png = png_640
            fresh_status, _, fresh_a = await post({**fields_a, 'action': 'frame', 'refresh': True})
            self.assertEqual((fresh_status, fresh_a['status']), (200, 'ready'))
            self.assertEqual((fresh_a['frame']['width'], fresh_a['frame']['height']), (640, 360))
            self.assertEqual(dev.bounds.get(view_session), (640, 360))
            self.assertEqual(view.committed_geometry.get(dev.name), ((640, 360), None))
            self.assertGreater(view.geometry.get(dev.name), geom_before)
        finally:
            release_capture.set()
            await ws_a.close()
            self.assertIsNone(cap_error)

        # Eviction + recreation with identical (tab, lifetime) on dev ADB while a newer tab_c remains current.
        tab_evict = '1' * 31 + '0'
        tab_pad = '1' * 31 + 'f'
        tab_c = '1' * 31 + '2'
        current_png = png_360
        self.assertEqual((await post({'phone': dev.name, 'view': tab_evict, 'lifetime': 1, 'action': 'frame',
                                      'refresh': True}))[0], 200)
        view.select(tab_pad, 1, dev.name, session=view.enrollments[tab_evict][2], route='adb')
        status_c, _, first_c = await post({'phone': dev.name, 'view': tab_c, 'lifetime': 1, 'action': 'frame',
                                           'refresh': True})
        self.assertEqual(status_c, 200)
        token_c = first_c['frame']['epoch']
        geom_c = view.geometry[dev.name]
        session_c = view.enrollments[tab_c][2]

        current_png = png_640
        hold_capture = True
        capture_entered.clear()
        release_capture.clear()
        evicted_task = asyncio.create_task(post({'phone': dev.name, 'view': tab_evict, 'lifetime': 1,
                                                 'action': 'frame'}))
        try:
            await asyncio.wait_for(capture_entered.wait(), 2)
            # Evict tab_evict (which is older than tab_c), then recreate identical (tab_evict, lifetime=1, dev phone).
            for i in range(70):
                if tab_evict not in view.selections:
                    break
                view.select(f'{i + 200:032x}', 1, dev.name, session=session_c, route='adb')
            self.assertNotIn(tab_evict, view.selections)
            self.assertIn(tab_c, view.selections)
            view.select(tab_evict, 1, dev.name, session=session_c, route='adb')
        finally:
            release_capture.set()
        ev_status, _, ev_body = await asyncio.wait_for(evicted_task, 2)
        self.assertEqual((ev_status, ev_body['code']), (409, 'stale_view'))
        self.assertEqual(self.last_journal_detail(), f'phone={dev.name} phase=frame reason=view_unregistered')
        self.assertEqual(dev.bounds.get(view_session), (360, 640))
        self.assertEqual(view.committed_geometry.get(dev.name), ((360, 640), None))
        self.assertEqual(view.geometry.get(dev.name), geom_c)
        self.assertEqual(view.frames[(dev.name, tab_c)][1], token_c)
        self.assertEqual((await post({'phone': dev.name, 'view': tab_c, 'lifetime': 1, 'action': 'tap',
                                      'epoch': token_c, 'x': 5, 'y': 6}))[0], 200)
        self.assertIsNone(cap_error)

    async def test_late_fold_adb_same_size_panel_observation_and_stale_failures_preserve_current_tab(self):
        panel_before = (0, 1000)
        panel_after = (0, 1000)
        current_png = PNG
        hold_stage = None
        stage_entered, release_stage = asyncio.Event(), asyncio.Event()
        fail_display = False
        switch_mid_capture = False
        last_screencap = False
        max_shell_calls = 50
        shell_calls = 0
        cap_error = None
        taps = []

        async def shell(command, *, before_dispatch, **options):
            nonlocal hold_stage, last_screencap, shell_calls, cap_error
            await adb_admit(before_dispatch, **options)
            shell_calls += 1
            if shell_calls > max_shell_calls:
                cap_error = f'adb shell exceeded cap {max_shell_calls}'
                raise RuntimeError(cap_error)
            if command == DISPLAY_QUERY:
                if fail_display:
                    raise Refused('phone_adb', 'phone has no active internal display.',
                                  phase='display_before', reason='display_missing')
                if switch_mid_capture and last_screencap:
                    if hold_stage == 'display_after':
                        hold_stage = None
                        stage_entered.set()
                        await release_stage.wait()
                    last_screencap = False
                    return display_listing(display_row(*panel_after, size=(360, 640)))
                return display_listing(display_row(*panel_before, size=(360, 640)))
            if command.startswith('screencap -p -d '):
                last_screencap = True
                if hold_stage == 'screencap':
                    hold_stage = None
                    stage_entered.set()
                    await release_stage.wait()
                return current_png
            if command.startswith('input '):
                taps.append(command)
            return b''

        adb = SimpleNamespace(paired=lambda: True, generation=lambda: ('adb', 1),
                              shell=shell, stop=lambda: None, interrupt=lambda: None,
                              remember_debugging_port=self._noop, remembered_debugging_port=lambda: None)
        vnc = SimpleNamespace(generation=lambda: ('vnc', 1), stop=lambda: None, input_started=False)
        fold = FoldPhone(Config(state=self.tmp), None, adb=adb, vnc=vnc)
        fold.route = 'adb'
        fold.control.takeover('fixture')
        self.facade.ctl = SimpleNamespace(phone=None, phones={fold.name: fold}, journal=Mock())
        cookie, csrf = await self.session()

        async def post(doc):
            return await self.api('POST', '/api/phone', doc, cookie=cookie, csrf=csrf)

        tab_a, tab_b = '2' * 31 + '1', '2' * 31 + '2'
        fields_a = {'phone': fold.name, 'view': tab_a, 'lifetime': 1}
        status_a, _, first_a = await post({**fields_a, 'action': 'frame', 'stream': True, 'refresh': True})
        self.assertEqual(status_a, 200)
        token_a = first_a['frame']['epoch']
        stream_id_a = first_a['frame']['stream_id']
        view = self.facade.ctl.owner_phone_view
        view_session = view.views[fold.name]
        stream_a = view.streams[(fold.name, tab_a)]

        ws_a = await self.open_rfb(f'/ws/phone?view={tab_a}&lifetime=1', cookie)
        try:
            await ws_a.send(struct.pack('>BB4H', 3, 0, 0, 0, 360, 640))
            pic1 = await asyncio.wait_for(ws_a.recv(), 2)
            self.assertTrue(pic1.endswith(f'phone:{stream_id_a}:{token_a}'.encode()))
            self.assertEqual((await post({**fields_a, 'action': 'paint', 'epoch': token_a}))[0], 200)

            current_png = PNG + b'FOLD_SAMPLE'
            with self.bounded_stream_sleep():
                await ws_a.send(struct.pack('>BB4H', 3, 1, 0, 0, 360, 640))
                inc = await asyncio.wait_for(ws_a.recv(), 2)
                self.assertIn(current_png, inc)
            obs_a = fold.picture_displays[view_session]
            committed_a = view.committed_geometry[fold.name]
            geom_a = view.geometry[fold.name]
            sample_a = view.adb_samples[fold.name]

            def assert_tab_a_intact():
                self.assertIs(fold.picture_displays.get(view_session), obs_a)
                self.assertEqual(fold.bounds.get(view_session), (360, 640))
                self.assertEqual(view.committed_geometry.get(fold.name), committed_a)
                self.assertEqual(view.geometry.get(fold.name), geom_a)
                self.assertEqual(view.adb_samples.get(fold.name), sample_a)
                self.assertEqual(view.frames[(fold.name, tab_a)][1], token_a)
                self.assertEqual(stream_a.picture[1], token_a)
                self.assertEqual((stream_a.sent, stream_a.acknowledged), (token_a, token_a))

            # 1. Late same-size Panel 1 observation after Tab B closes during screencap cannot clobber Tab A.
            panel_before = panel_after = (1, 1001)
            hold_stage = 'screencap'
            stage_entered.clear()
            release_stage.clear()
            stale_obs = asyncio.create_task(post({'phone': fold.name, 'view': tab_b, 'lifetime': 1,
                                                  'action': 'frame', 'refresh': True}))
            try:
                await asyncio.wait_for(stage_entered.wait(), 2)
                self.assertEqual((await post({'action': 'close', 'view': tab_b, 'lifetime': 2}))[0], 200)
            finally:
                release_stage.set()
            s1, _, b1 = await asyncio.wait_for(stale_obs, 2)
            self.assertEqual((s1, b1['code']), (409, 'stale_view'))
            assert_tab_a_intact()

            # 2. Stale phone same-size Panel 1 capture that completes capture_display_picture after close
            #    still fails check() before observe_picture() and leaves Tab A untouched.
            original_capture = fold.capture_display_picture
            post_entered, post_release = asyncio.Event(), asyncio.Event()

            async def delayed_panel1_return(before_dispatch):
                result = await original_capture(before_dispatch)
                post_entered.set()
                await post_release.wait()
                return result

            with patch.object(fold, 'capture_display_picture', side_effect=delayed_panel1_return):
                late_return = asyncio.create_task(post({'phone': fold.name, 'view': tab_b, 'lifetime': 3,
                                                        'action': 'frame', 'refresh': True}))
                try:
                    await asyncio.wait_for(post_entered.wait(), 2)
                    self.assertEqual((await post({'action': 'close', 'view': tab_b, 'lifetime': 4}))[0], 200)
                finally:
                    post_release.set()
                s2, _, b2 = await asyncio.wait_for(late_return, 2)
            self.assertEqual((s2, b2['code']), (409, 'stale_view'))
            assert_tab_a_intact()

            # 3. Stale phone mid-capture display_changed failure (both natural and post-barrier) cannot invalidate Tab A.
            panel_before = (0, 1000)
            panel_after = (1, 1001)
            switch_mid_capture = True
            last_screencap = False
            hold_stage = 'display_after'
            stage_entered.clear()
            release_stage.clear()
            stale_mid = asyncio.create_task(post({'phone': fold.name, 'view': tab_b, 'lifetime': 5,
                                                  'action': 'frame', 'refresh': True}))
            try:
                await asyncio.wait_for(stage_entered.wait(), 2)
                self.assertEqual((await post({'action': 'close', 'view': tab_b, 'lifetime': 6}))[0], 200)
            finally:
                release_stage.set()
            s3, _, b3 = await asyncio.wait_for(stale_mid, 2)
            self.assertEqual((s3, b3['code']), (409, 'stale_view'))
            switch_mid_capture = False
            assert_tab_a_intact()

            # Direct display_changed raised after Tab B is superseded cannot trigger invalidate_geometry.
            dc_entered, dc_release = asyncio.Event(), asyncio.Event()

            async def stale_display_changed(_before_dispatch):
                dc_entered.set()
                await dc_release.wait()
                raise Refused('stale_view', 'phone display changed during the picture. Refresh the phone screen.',
                              phase='screencap', reason='display_changed')

            with patch.object(fold, 'capture_display_picture', side_effect=stale_display_changed):
                late_dc = asyncio.create_task(post({'phone': fold.name, 'view': tab_b, 'lifetime': 7,
                                                    'action': 'frame', 'refresh': True}))
                try:
                    await asyncio.wait_for(dc_entered.wait(), 2)
                    self.assertEqual((await post({'action': 'close', 'view': tab_b, 'lifetime': 8}))[0], 200)
                finally:
                    dc_release.set()
                s4, _, b4 = await asyncio.wait_for(late_dc, 2)
            self.assertEqual((s4, b4['code']), (409, 'stale_view'))
            assert_tab_a_intact()

            # 4. Ordinary phone ADB failure on Tab B preserves Tab A's observation/bounds/sample while retiring Tab B's token.
            panel_before = panel_after = (0, 1000)
            ok_b_status, _, ok_b = await post({'phone': fold.name, 'view': tab_b, 'lifetime': 9,
                                               'action': 'frame', 'refresh': True})
            self.assertEqual(ok_b_status, 200)
            token_b = ok_b['frame']['epoch']
            obs_a = fold.picture_displays[view_session]
            fail_display = True
            s5, _, b5 = await post({'phone': fold.name, 'view': tab_b, 'lifetime': 9, 'action': 'frame'})
            fail_display = False
            self.assertEqual((s5, b5['code']), (409, 'phone_adb'))
            self.assertNotIn((fold.name, tab_b), view.frames)
            assert_tab_a_intact()
            # Tab B's old token is retired even though Tab A's stays valid.
            self.assertEqual((await post({'phone': fold.name, 'view': tab_b, 'lifetime': 9, 'action': 'tap',
                                          'epoch': token_b, 'x': 1, 'y': 2}))[0], 409)

            # 4b. phone ADB timeout on Tab B also preserves Tab A's observation, bounds, committed geometry, and sample.
            hold_stage = 'screencap'
            stage_entered.clear()
            release_stage.clear()
            with patch('ce_browser_ctl.phone_view.FRAME_TIMEOUT', 0.02):
                s_to, _, b_to = await post({'phone': fold.name, 'view': tab_b, 'lifetime': 10,
                                            'action': 'frame', 'refresh': True})
            release_stage.set()
            self.assertEqual((s_to, b_to['code']), (409, 'phone_frame_timeout'))
            assert_tab_a_intact()

            # 5. Tab A's picture remains usable for live input and compatible polling.
            tap_status, _, _ = await post({**fields_a, 'action': 'tap', 'epoch': token_a, 'x': 12, 'y': 34})
            self.assertEqual(tap_status, 200)
            self.assertEqual(taps[-1], 'input tap 12 34')
            poll_status, _, polled_a = await post({**fields_a, 'action': 'frame', 'stream': True})
            self.assertEqual((poll_status, polled_a['frame']['epoch']), (200, token_a))

            # 6. Fresh current phone capture on Panel 1 publishes cleanly and updates observation & geometry.
            panel_before = panel_after = (1, 1001)
            fresh_status, _, fresh_a = await post({'phone': fold.name, 'view': tab_a, 'lifetime': 2,
                                                   'action': 'frame', 'stream': True, 'refresh': True})
            self.assertEqual((fresh_status, fresh_a['status']), (200, 'ready'))
            self.assertNotEqual(fresh_a['frame']['stream_id'], stream_id_a)
            self.assertNotEqual(fresh_a['frame']['epoch'], token_a)
            self.assertEqual(fold.picture_display(view_session).panel, (1, '1001'))
            self.assertEqual(view.committed_geometry[fold.name][1].panel, (1, '1001'))
            self.assertGreater(view.geometry[fold.name], geom_a)
        finally:
            release_stage.set()
            await ws_a.close()
            self.assertIsNone(cap_error)


if __name__ == '__main__':
    unittest.main()
