"""Per-app Phone routing through the agent tool and authenticated owner view."""
import asyncio
from functools import partial
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401

from ce_browser_ctl import Config, tools
from ce_browser_ctl.control import Refused
from ce_browser_ctl.fold import DISPLAY_QUERY, FOLD, FoldSpec
from ce_browser_ctl.mcp import FoldReadResult, McpConnection
from ce_browser_ctl.phone import NAME as DEV, PhoneRoutes
from ce_browser_ctl.phone_view import PhoneView
from ce_browser_ctl.server import Controller
from test_browser_phone import PNG, actor
from test_browser_fold import adb_admit, display_listing, display_row
from test_browser_ui import Harness

META = 'com.example.metaapp'
WHATSAPP = 'com.whatsapp'
OTHER = 'org.example.reader'


class PhoneRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.agent = actor('phone-agent')
        self.peer = SimpleNamespace(check=Mock())
        self.start_controller()

    def start_controller(self):
        config = Config(state=self.root, home=self.root, phone=True,
                        fold=FoldSpec('198.51.100.33', 5900, '11111111-1111-4111-8111-111111111111'))
        self.ctl = Controller(config, log_fn=lambda _: None)
        self.dev, self.fold = self.ctl.phone, self.ctl.fold
        self.view = PhoneView(self.ctl)
        self.sent = {DEV: [], FOLD: []}
        self.dev.ready = self.root / 'ready'
        self.dev.ready.touch()

        async def shell(phone, command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            self.sent[phone].append(command)
            if command == DISPLAY_QUERY:
                return display_listing(display_row())
            if command.startswith('cmd package query-activities '):
                return (command.rsplit(' ', 1)[1] + '/.Main\n').encode()
            if command.startswith('am start '):
                return f'Status: ok\nActivity: {command.rsplit(" ", 1)[1]}\nComplete\n'.encode()
            return PNG if command in ('screencap -p', 'screencap -p -d 1000') else b''

        self.dev.adb = SimpleNamespace(connect=AsyncMock(return_value=True), interrupt=Mock(),
                                       shell=AsyncMock(side_effect=partial(shell, DEV)))
        self.fold.adb = SimpleNamespace(connect=AsyncMock(return_value=True), paired=Mock(return_value=True),
                                        remember_debugging_port=AsyncMock(),
                                        shell=AsyncMock(side_effect=partial(shell, FOLD)), generation=Mock(return_value='adb'),
                                        stop=Mock(), interrupt=Mock())
        desktop = SimpleNamespace(screenshot=AsyncMock(return_value=(PNG, 12, 10)),
                                  click=AsyncMock(), key=AsyncMock())
        self.fold.vnc = SimpleNamespace(connect=AsyncMock(return_value=True), reset=AsyncMock(), stop=Mock(),
                                        generation=Mock(return_value='vnc'), input_started=False,
                                        desktop=desktop, screenshot=desktop.screenshot, display_points=lambda points: points)

    @staticmethod
    def call(action, **fields):
        return {'name': 'browser_phone', 'arguments': {'action': action, **fields}}

    async def tool(self, action, **fields):
        conn = SimpleNamespace(session=self.agent, peer=self.peer)
        result = await tools.call(self.ctl, conn, self.call(action, **fields), action)
        if isinstance(result, FoldReadResult):
            self.fold.publish_observation(result.observation)
        if result['content'][0]['type'] == 'image':
            return result['content'][0]
        return json.loads(result['content'][0]['text'])

    async def owner(self, action, **fields):
        return await self.view.request({'action': action, **fields})

    async def save(self, package, phone, route):
        lookup = await self.owner('route', package=package)
        return await self.owner('set_route', package=package, phone=phone, route=route,
                                route_version=lookup['route_version'])

    async def test_exact_defaults_on_both_surfaces_and_status_does_not_connect(self):
        for package, expected in ((META, (FOLD, 'vnc')), (WHATSAPP, (FOLD, 'adb')),
                                  (OTHER, (FOLD, 'vnc')), (WHATSAPP + '.extra', (FOLD, 'vnc'))):
            with self.subTest(package=package):
                for result in (await self.tool('status', package=package), await self.owner('route', package=package)):
                    self.assertEqual((result.get('phone'), result.get('route')), expected)
        self.dev.adb.connect.assert_not_awaited()
        self.fold.adb.connect.assert_not_awaited()
        self.fold.vnc.connect.assert_not_awaited()
        for value in ('WhatsApp', 'com..example', [], None):
            self.assertEqual((await self.tool('connect', package=value))['refused'], 'invalid')

    async def test_saved_meta_route_on_both_surfaces(self):
        await self.save(META, DEV, 'adb')
        self.start_controller()
        for result in (await self.tool('status', package=META), await self.owner('route', package=META)):
            self.assertEqual((result['phone'], result['route']), (DEV, 'adb'))

    def test_vnc_quality_is_saved_per_device_without_replacing_app_routes(self):
        routes = self.ctl.phone_routes
        self.assertEqual(routes.vnc_quality(FOLD), 'lq')
        self.assertEqual(routes.vnc_quality_version(FOLD), 0)
        self.assertIsNone(routes.vnc_quality(DEV))
        self.assertIsNone(routes.vnc_quality_version(DEV))
        with self.assertRaises(TypeError):
            routes.save_vnc_quality(FOLD, 'hq')
        self.assertEqual(routes.save_vnc_quality(FOLD, 'hq', expected_version=0), ('hq', 1))
        self.assertEqual(routes.vnc_quality_version(FOLD), 1)
        # Idempotent accepted CAS write still bumps and persists version monotonically.
        self.assertEqual(routes.save_vnc_quality(FOLD, 'hq', expected_version=1), ('hq', 2))
        self.assertEqual(routes.vnc_quality_version(FOLD), 2)
        for stale_version in (0, 1):
            with self.subTest(stale_version=stale_version), self.assertRaises(Refused) as stale:
                routes.save_vnc_quality(FOLD, 'lq', expected_version=stale_version)
            self.assertEqual(stale.exception.code, 'stale_quality')
        routes.save(WHATSAPP, DEV, 'adb')
        self.start_controller()
        routes = self.ctl.phone_routes
        self.assertEqual(routes.vnc_quality(FOLD), 'hq')
        self.assertEqual(routes.vnc_quality_version(FOLD), 2)
        self.assertEqual(routes.resolve(WHATSAPP), (DEV, 'adb'))
        for stale_version in (0, 1):
            with self.subTest(post_restart_stale=stale_version), self.assertRaises(Refused) as stale:
                routes.save_vnc_quality(FOLD, 'lq', expected_version=stale_version)
            self.assertEqual(stale.exception.code, 'stale_quality')
        for phone, value, version in (
            (DEV, 'mq', 0), (FOLD, 'other', 2), (FOLD, [], 2), (FOLD, None, 2),
            (FOLD, 'mq', None), (FOLD, 'mq', True), (FOLD, 'mq', False), (FOLD, 'mq', '2'),
            (FOLD, 'mq', 2.0), (FOLD, 'mq', 2 ** 53), (FOLD, 'mq', -(2 ** 53)),
        ):
            with self.subTest(phone=phone, value=value, version=version), self.assertRaises(Refused) as err:
                routes.save_vnc_quality(phone, value, expected_version=version)
            self.assertEqual(err.exception.code, 'invalid')
        with patch('ce_browser_ctl.phone.files.atomic_json', side_effect=OSError), self.assertRaises(Refused) as failed:
            routes.save_vnc_quality(FOLD, 'mq', expected_version=2)
        self.assertEqual(failed.exception.code, 'phone_quality_save')
        self.assertEqual(routes.vnc_quality(FOLD), 'hq')
        self.assertEqual(routes.vnc_quality_version(FOLD), 2)
        self.assertEqual(routes.resolve(WHATSAPP), (DEV, 'adb'))

    def test_legacy_unversioned_vnc_quality_store_migrates_without_accepting_old_versions(self):
        path = self.root / 'phone-routes.json'
        path.write_text(json.dumps({META: [FOLD, 'adb'], '_vnc_quality': {FOLD: 'mq'}}))
        self.start_controller()
        routes = self.ctl.phone_routes
        self.assertEqual(routes.vnc_quality(FOLD), 'mq')
        migrated = routes.vnc_quality_version(FOLD)
        self.assertNotIn(migrated, (0, 1))
        for guess in (0, 1):
            with self.assertRaises(Refused) as stale:
                routes.save_vnc_quality(FOLD, 'hq', expected_version=guess)
            self.assertEqual(stale.exception.code, 'stale_quality')
        self.assertEqual(routes.save_vnc_quality(FOLD, 'hq', expected_version=migrated), ('hq', migrated + 1))
        self.start_controller()
        routes = self.ctl.phone_routes
        self.assertEqual((routes.vnc_quality(FOLD), routes.vnc_quality_version(FOLD)), ('hq', migrated + 1))
        self.assertEqual(routes.resolve(META), (FOLD, 'adb'))
        with self.assertRaises(Refused) as old_migrated:
            routes.save_vnc_quality(FOLD, 'lq', expected_version=migrated)
        self.assertEqual(old_migrated.exception.code, 'stale_quality')

    def test_vnc_quality_max_safe_version_refuses_before_write_and_does_not_rewind(self):
        path = self.root / 'phone-routes.json'
        max_safe = 2 ** 53 - 1
        path.write_text(json.dumps({
            META: [FOLD, 'adb'],
            '_vnc_quality': {FOLD: 'hq'},
            '_vnc_quality_versions': {FOLD: max_safe - 1},
        }))
        self.start_controller()
        routes = self.ctl.phone_routes
        self.assertEqual((routes.vnc_quality(FOLD), routes.vnc_quality_version(FOLD)), ('hq', max_safe - 1))
        self.assertEqual(routes.save_vnc_quality(FOLD, 'mq', expected_version=max_safe - 1), ('mq', max_safe))
        with self.assertRaises(Refused) as stale:
            routes.save_vnc_quality(FOLD, 'lq', expected_version=max_safe - 1)
        self.assertEqual(stale.exception.code, 'stale_quality')
        before_bytes = path.read_bytes()
        with patch('ce_browser_ctl.phone.files.atomic_json', side_effect=AssertionError('must refuse before write')), \
                self.assertRaises(Refused) as limit:
            routes.save_vnc_quality(FOLD, 'lq', expected_version=max_safe)
        self.assertEqual(limit.exception.code, 'phone_quality_save')
        self.assertEqual(limit.exception.details.get('reason'), 'quality_version_limit')
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual((routes.vnc_quality(FOLD), routes.vnc_quality_version(FOLD)), ('mq', max_safe))
        self.start_controller()
        reloaded = self.ctl.phone_routes
        self.assertEqual((reloaded.vnc_quality(FOLD), reloaded.vnc_quality_version(FOLD)), ('mq', max_safe))
        self.assertEqual(reloaded.resolve(META), (FOLD, 'adb'))

    async def test_agent_uses_the_existing_launcher_or_the_vnc_screen(self):
        await self.save(META, DEV, 'adb')
        for package, phone in ((META, self.dev), (WHATSAPP, self.fold)):
            result = await self.tool('connect', package=package)
            self.assertEqual((result.get('phone'), result.get('route')), (phone.name, 'adb'))
            self.assertEqual(self.sent[phone.name][-1],
                             (f'am start -W --display 0 -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n {package}/.Main'
                              if phone is self.fold else f'monkey -p {package} -c android.intent.category.LAUNCHER 1'))
            if phone is self.fold:
                self.assertEqual(self.sent[FOLD][-2], DISPLAY_QUERY)
        self.fold.adb.shell.reset_mock()
        result = await self.tool('connect', package=OTHER)
        self.assertEqual((result.get('phone'), result.get('route')), (FOLD, 'vnc'))
        self.assertEqual((await self.tool('launch', phone=FOLD, package=OTHER))['refused'], 'phone_adb')
        self.assertEqual((await self.tool('screenshot', phone=FOLD, route='vnc'))['type'], 'image')
        self.assertEqual((await self.tool('tap', phone=FOLD, route='vnc', x=1, y=1))['done'], 'tap')
        self.fold.vnc.desktop.click.assert_awaited_once_with(1, 1)
        self.fold.adb.shell.assert_not_awaited()

    async def test_owner_open_app_uses_the_selected_adb_route_under_the_current_view(self):
        selected = await self.owner('route', package=WHATSAPP)
        scope = {'phone': FOLD, 'package': WHATSAPP, 'route_version': selected['route_version']}
        view = {'view': 'a' * 32, 'lifetime': 1}
        elsewhere = {'view': 'b' * 32, 'lifetime': 1}
        await self.owner('takeover', **scope)
        picture = await self.owner('frame', refresh=True, select_route=True, **scope, **view)
        other = await self.owner('frame', refresh=True, **scope, **elsewhere)
        self.assertEqual(await self.owner('launch', epoch=picture['frame']['epoch'], **scope, **view), {'done': True})
        self.assertEqual(self.sent[FOLD][-1],
                         f'am start -W --display 0 -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n {WHATSAPP}/.Main')
        self.assertEqual(self.sent[FOLD][-2], DISPLAY_QUERY)
        before = self.fold.adb.shell.await_count
        with self.assertRaises(Refused) as stale:
            await self.owner('launch', epoch=picture['frame']['epoch'], **scope, **view)
        self.assertEqual(stale.exception.code, 'stale_view')
        with self.assertRaises(Refused) as stale_in_other_view:
            await self.owner('launch', epoch=other['frame']['epoch'], **scope, **elsewhere)
        self.assertEqual(stale_in_other_view.exception.code, 'stale_view')
        self.assertEqual(self.fold.adb.shell.await_count, before)
        current = await self.owner('frame', **scope, **view)
        call_shell = self.fold.adb.shell.side_effect

        async def lost_after_write(command, *, before_dispatch, **options):
            if command.startswith('am start '):
                before_dispatch()
                raise Refused('phone_adb', 'The launch reply was lost.')
            return await call_shell(command, before_dispatch=before_dispatch, **options)

        with patch.object(self.fold.adb.shell, 'side_effect', lost_after_write):
            with self.assertRaisesRegex(Refused, 'The launch reply was lost'):
                await self.owner('launch', epoch=current['frame']['epoch'], **scope, **view)
        with self.assertRaises(Refused) as stale_after_loss:
            await self.owner('tap', x=1, y=1, epoch=current['frame']['epoch'], **scope, **view)
        self.assertEqual(stale_after_loss.exception.code, 'stale_view')
        current = await self.owner('frame', **scope, **view)
        before = self.fold.adb.shell.await_count
        async with self.fold.control.lock:
            queued = asyncio.create_task(self.owner('launch', epoch=current['frame']['epoch'], **scope, **view))
            await asyncio.sleep(0)
            await self.owner('stop', phone=FOLD)
        with self.assertRaises(Refused) as stopped:
            await queued
        self.assertEqual(stopped.exception.code, 'phone_interrupted')
        self.assertEqual(self.fold.adb.shell.await_count, before)

    async def test_owner_override_persists_across_reopen_and_controller_restart(self):
        await self.save(META, DEV, 'adb')
        await self.save(META, FOLD, 'vnc')
        self.view = PhoneView(self.ctl)
        result = await self.owner('route', package=META)
        self.assertEqual((result.get('phone'), result.get('route')), (FOLD, 'vnc'))
        self.start_controller()
        result = await self.owner('route', package=META)
        self.assertEqual((result.get('phone'), result.get('route')), (FOLD, 'vnc'))
        path = self.root / 'phone-routes.json'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        reply = await self.owner('frame', package=META, phone=FOLD, route_version=result['route_version'],
                                 view='a' * 32, lifetime=1, refresh=True, select_route=True)
        self.assertEqual((reply.get('route'), reply.get('status')), ('vnc', 'ready'))
        self.fold.vnc.desktop.screenshot.assert_awaited_once()
        self.fold.adb.shell.assert_not_awaited()
        result = await self.tool('connect', package=META)
        self.assertEqual((result.get('phone'), result.get('route')), (FOLD, 'vnc'))
        explicit = await self.tool('connect', package=META, phone=DEV, route='adb')
        self.assertEqual((explicit.get('phone'), explicit.get('route')), (DEV, 'adb'))
        explicit = await self.tool('connect', package=META, route='adb')
        self.assertEqual((explicit.get('phone'), explicit.get('route')), (FOLD, 'adb'))
        self.assertEqual((await self.tool('status', package=META))['route'], 'vnc')
        self.assertEqual((await self.tool('status', package=WHATSAPP))['route'], 'adb')

    async def test_route_edit_interrupts_old_calls_and_leaves_the_other_phone_and_browser_alone(self):
        await self.tool('connect', package=WHATSAPP)
        await self.tool('connect', phone=DEV)
        await self.tool('screenshot', phone=FOLD)
        self.ctl.control.acquire(actor('browser'), 'keep browser')
        browser = self.ctl.control.lease, self.ctl.control.epoch
        dev = self.dev.connected, self.dev.control.epoch
        entered = asyncio.Event()
        sample = self.fold.adb.shell.side_effect

        async def tap(command, *, before_dispatch, **options):
            if command == DISPLAY_QUERY:
                return await sample(command, before_dispatch=before_dispatch, **options)
            if options.get('before_write') is not None:
                await options['before_write']()
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                before_dispatch()  # a late transport callback also sees the fence
                self.fail('dispatch after route change')

        self.fold.adb.shell.side_effect = tap
        operation = asyncio.create_task(self.tool('tap', phone=FOLD, x=1, y=1))
        await asyncio.wait_for(entered.wait(), 2)
        await self.save(WHATSAPP, DEV, 'adb')
        self.assertIn((await operation)['refused'], ('phone_interrupted', 'stale_route'))
        self.assertEqual((await self.tool('tap', phone=FOLD, x=1, y=1))['refused'], 'phone_disconnected')
        self.assertEqual((self.ctl.control.lease, self.ctl.control.epoch), browser)
        self.assertEqual((self.dev.connected, self.dev.control.epoch), dev)

    async def test_an_explicit_adb_route_loses_its_lease_when_the_saved_phone_moves(self):
        result = await self.tool('connect', package=WHATSAPP, route='adb')
        self.assertEqual((result.get('phone'), result.get('route')), (FOLD, 'adb'))
        await self.tool('screenshot', phone=FOLD)
        lease = self.fold.control.lease

        await self.save(WHATSAPP, FOLD, 'vnc')
        self.assertIs(self.fold.control.lease, lease)
        self.assertEqual((await self.tool('tap', phone=FOLD, x=1, y=1)).get('done'), 'tap')

        await self.save(WHATSAPP, DEV, 'adb')
        self.assertIsNone(self.fold.control.lease)
        self.assertEqual((await self.tool('tap', phone=FOLD, x=1, y=1)).get('refused'), 'phone_disconnected')

    async def test_an_explicit_fold_phone_loses_its_lease_when_its_resolved_transport_changes(self):
        await self.save(META, DEV, 'adb')
        result = await self.tool('connect', package=META, phone=FOLD)
        self.assertEqual((result.get('phone'), result.get('route')), (FOLD, 'adb'))
        await self.tool('screenshot', phone=FOLD)
        lease = self.fold.control.lease

        await self.save(META, FOLD, 'adb')
        self.assertIs(self.fold.control.lease, lease)
        await self.save(META, FOLD, 'vnc')
        self.assertIsNone(self.fold.control.lease)

        await self.tool('connect', package=META, phone=FOLD, route='vnc')
        explicit_lease = self.fold.control.lease
        self.assertIsNotNone(explicit_lease)
        await self.save(META, DEV, 'adb')
        self.assertIs(self.fold.control.lease, explicit_lease)

    async def test_partial_connect_reply_waiting_to_publish_is_version_fenced(self):
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        conn = McpConnection(self.ctl, self.agent, self.peer, None, writer)
        completed = asyncio.Event()
        send = conn.send

        async def reply(*args, **kwargs):
            completed.set()
            await send(*args, **kwargs)

        with patch.object(conn, 'send', side_effect=reply):
            async with conn.write_lock:
                call = asyncio.create_task(conn._request({'id': 1, 'method': 'tools/call',
                                                          'params': self.call('connect', package=WHATSAPP, route='adb')}))
                await asyncio.wait_for(completed.wait(), 2)
                self.assertIsNotNone(self.fold.control.lease)
                await self.save(WHATSAPP, DEV, 'adb')
                await self.save(WHATSAPP, FOLD, 'adb')
            await call

        result = json.loads(writer.write.call_args.args[0])['result']
        self.assertEqual(json.loads(result['content'][0]['text']).get('refused'), 'stale_route')

    async def test_a_route_save_queued_before_restart_cannot_overwrite_a_newer_save(self):
        before = await self.owner('route', package=META)
        saved = await self.save(META, FOLD, 'adb')
        self.start_controller()

        with self.assertRaises(Refused) as failure:
            await self.owner('set_route', package=META, phone=FOLD, route='vnc',
                             route_version=before['route_version'])
        self.assertEqual(failure.exception.code, 'stale_route')
        current = await self.owner('route', package=META)
        self.assertEqual((current['phone'], current['route'], current['route_version']),
                         (FOLD, 'adb', saved['route_version']))
        self.assertEqual((await self.save(META, FOLD, 'vnc'))['route'], 'vnc')

    async def test_a_legacy_override_remains_readable_and_rejects_versions_from_before_migration(self):
        path = self.root / 'phone-routes.json'
        path.write_text(json.dumps({META: [FOLD, 'adb']}))
        self.start_controller()

        current = await self.owner('route', package=META)
        self.assertEqual((current['phone'], current['route']), (FOLD, 'adb'))
        for version in (0, 1):
            with self.assertRaises(Refused) as stale:
                await self.owner('set_route', package=META, phone=DEV, route='adb', route_version=version)
            self.assertEqual(stale.exception.code, 'stale_route')
        saved = await self.save(META, DEV, 'adb')
        self.start_controller()
        self.assertEqual((await self.owner('route', package=META))['route_version'], saved['route_version'])

    async def test_background_frames_cannot_switch_the_transport_selected_by_another_tab(self):
        await self.owner('takeover', phone=FOLD)
        adb = {'phone': FOLD, 'package': WHATSAPP, 'route_version': 0, 'view': 'a' * 32, 'lifetime': 1}
        vnc = {**adb, 'package': OTHER, 'view': 'b' * 32}
        old = (await self.owner('frame', **adb, refresh=True, select_route=True))['frame']['epoch']
        self.assertEqual((await self.owner('frame', **vnc, refresh=True, select_route=True))['status'], 'ready')
        self.fold.vnc.reset.assert_awaited_once()

        for fields in ({}, {'refresh': True, 'select_route': True}):
            busy = await self.owner('frame', **adb, **fields)
            self.assertEqual((busy['status'], busy['active_route'], busy['frame']), ('busy', 'vnc', None))
        self.fold.adb.connect.assert_not_awaited()
        self.fold.vnc.reset.assert_awaited_once()
        with self.assertRaises(Refused) as outdated:
            await self.owner('type', **adb, epoch=old, text='x')
        self.assertEqual(outdated.exception.code, 'stale_view')

        await self.owner('close', view=adb['view'], lifetime=2)
        fresh = await self.owner('frame', **{**adb, 'lifetime': 3}, refresh=True, select_route=True)
        self.assertEqual(fresh['status'], 'ready')
        self.fold.adb.connect.assert_awaited_once()
        busy = await self.owner('frame', **vnc)
        self.assertEqual((busy['status'], busy['active_route']), ('busy', 'adb'))
        self.fold.vnc.connect.assert_awaited_once()

    async def test_deliberate_offline_vnc_view_retries_when_fold_returns(self):
        await self.owner('takeover', phone=FOLD)
        self.fold.adb.generation.return_value = None
        self.fold.vnc.generation.return_value = None
        vnc = {'phone': FOLD, 'package': OTHER, 'route_version': 0, 'view': 'a' * 32, 'lifetime': 1}
        adb = {**vnc, 'package': WHATSAPP, 'view': 'b' * 32}
        self.fold.vnc.connect.return_value = False
        offline = await self.owner('frame', **vnc, refresh=True, select_route=True)
        self.assertEqual((offline['status'], offline['frame']), ('offline', None))
        again = await self.owner('frame', **vnc, refresh=True)
        self.assertEqual((again['status'], again['frame']), ('offline', None))
        busy = await self.owner('frame', **adb, refresh=True)
        self.assertEqual((busy['status'], busy['active_route']), ('busy', 'vnc'))
        self.fold.adb.connect.assert_not_awaited()

        async def returns(_view, *, before_dispatch):
            before_dispatch()
            self.fold.vnc.generation.return_value = 'vnc'
            return True

        self.fold.vnc.connect.side_effect = returns
        ready = await self.owner('frame', **vnc, refresh=True)
        self.assertEqual((ready['status'], ready['route']), ('ready', 'vnc'))
        self.assertIsNotNone(ready['frame'])
        self.assertEqual(self.fold.vnc.connect.await_count, 3)

    async def test_a_conflicting_background_frame_cannot_replace_a_disconnected_transport(self):
        vnc = {'phone': FOLD, 'package': OTHER, 'route_version': 0}
        await self.owner('frame', **vnc, view='a' * 32, lifetime=1, refresh=True, select_route=True)
        self.fold.vnc.generation.return_value = None

        busy = await self.owner('frame', **{**vnc, 'package': WHATSAPP}, view='b' * 32, lifetime=1, refresh=True)
        self.assertEqual((busy['status'], busy.get('active_route')), ('busy', 'vnc'))
        self.fold.adb.connect.assert_not_awaited()
        self.fold.vnc.reset.assert_awaited_once()

    async def test_owner_stale_input_is_refused_after_route_switch_and_switch_back(self):
        original = await self.owner('route', package=OTHER)
        old = {'package': OTHER, 'phone': FOLD, 'route_version': original['route_version']}
        await self.owner('takeover', **old)
        viewport = {'view': 'a' * 32, 'lifetime': 1}
        frame = (await self.owner('frame', **old, **viewport, refresh=True, select_route=True))['frame']
        await self.save(OTHER, DEV, 'adb')
        await self.save(OTHER, FOLD, 'vnc')
        with self.assertRaises(Refused) as failure:
            await self.owner('tap', **old, **viewport, epoch=frame['epoch'], x=1, y=1)
        self.assertEqual(failure.exception.code, 'stale_route')
        with self.assertRaises(Refused) as failure:
            await self.owner('set_route', package=OTHER, phone=DEV, route='adb', route_version=old['route_version'])
        self.assertEqual(failure.exception.code, 'stale_route')
        current = await self.owner('route', package=OTHER)
        fresh = {**old, 'route_version': current['route_version']}
        with self.assertRaises(Refused) as failure:
            await self.owner('tap', **fresh, **viewport, epoch=frame['epoch'], x=1, y=1)
        self.assertEqual(failure.exception.code, 'stale_view')
        self.fold.vnc.desktop.click.assert_not_awaited()

    async def test_owner_switch_retires_the_old_phone_frame_and_in_flight_input(self):
        await self.owner('takeover', phone=DEV)
        old = (await self.owner('frame', phone=DEV))['frame']['epoch']
        entered = asyncio.Event()

        async def input_withheld(command, *, before_dispatch):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                before_dispatch()
                self.fail('input dispatched on the phone after its frame was retired')

        self.dev.adb.shell.side_effect = input_withheld
        tap = {'phone': DEV, 'epoch': old, 'x': 1, 'y': 1}
        task = asyncio.create_task(self.owner('tap', **tap))
        await asyncio.wait_for(entered.wait(), 2)
        await self.owner('forget_frame', phone=DEV, epoch=old)
        fold_version = (await self.owner('route', package=OTHER))['route_version']
        frame = await self.owner('frame', phone=FOLD, package=OTHER, route_version=fold_version,
                                 view='a' * 32, lifetime=1, refresh=True, select_route=True)
        self.assertEqual(frame['status'], 'ready')
        for attempt in (task, self.owner('tap', **tap)):
            with self.assertRaises(Refused) as failure:
                await attempt
            self.assertEqual(failure.exception.code, 'stale_view')

    async def test_routed_keyboard_is_fenced_by_both_view_lifetime_and_saved_route(self):
        await self.save(META, DEV, 'adb')
        await self.owner('takeover', phone=DEV)
        route = await self.owner('route', package=META)
        first = {'phone': DEV, 'package': META, 'route_version': route['route_version'],
                 'view': 'a' * 32, 'lifetime': 1}
        second = {**first, 'view': 'b' * 32}
        first_token = (await self.owner('frame', **first, refresh=True))['frame']['epoch']
        second_token = (await self.owner('frame', **second, refresh=True))['frame']['epoch']

        await self.owner('close', view=first['view'], lifetime=2)
        with self.assertRaises(Refused) as closed:
            await self.owner('type', **first, epoch=first_token, text='x')
        self.assertEqual(closed.exception.code, 'stale_view')
        self.assertEqual(await self.owner('type', **second, epoch=second_token, text='a'), {'done': True})

        await self.save(META, FOLD, 'vnc')
        await self.save(META, DEV, 'adb')
        with self.assertRaises(Refused) as outdated:
            await self.owner('type', **second, epoch=second_token, text='y')
        self.assertEqual(outdated.exception.code, 'stale_route')
        current = await self.owner('route', package=META)
        second['route_version'] = current['route_version']
        with self.assertRaises(Refused) as stale:
            await self.owner('type', **second, epoch=second_token, text='z')
        self.assertEqual(stale.exception.code, 'stale_view')
        fresh = (await self.owner('frame', **second))['frame']['epoch']
        self.assertEqual(await self.owner('type', **second, epoch=fresh, text='b'), {'done': True})
        typed = [call.args[0] for call in self.dev.adb.shell.await_args_list if call.args[0].startswith('input text ')]
        self.assertEqual(typed, ['input text a', 'input text b'])

    async def test_mcp_stop_covers_a_queued_app_selected_fold_reply(self):
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        conn = McpConnection(self.ctl, self.agent, self.peer, None, writer)
        done = asyncio.Event()
        shell = self.fold.adb.shell.side_effect

        async def observe_launch(command, **kwargs):
            result = await shell(command, **kwargs)
            if command.startswith('am start '):
                done.set()
            return result

        self.fold.adb.shell.side_effect = observe_launch
        async with conn.write_lock:
            call = asyncio.create_task(conn._request({'id': 1, 'method': 'tools/call',
                                                      'params': self.call('connect', package=WHATSAPP)}))
            await asyncio.wait_for(done.wait(), 2)
            await self.owner('stop', phone=FOLD)
            version = self.fold.control.epoch
            await self.owner('resume', phone=FOLD, control_version=version)
        await call
        result = json.loads(writer.write.call_args.args[0])['result']
        self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'stopped')

    async def test_mcp_dev_screenshot_with_both_routes_explicit_cannot_publish_after_stop(self):
        connected = await self.tool('connect', package=META, phone=DEV, route='adb')
        self.assertTrue(connected.get('connected'))
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        connection = McpConnection(self.ctl, self.agent, self.peer, None, writer)
        computed = asyncio.Future()
        send = connection.send

        async def queued(reply, **scope):
            computed.set_result(reply)
            await send(reply, **scope)

        with patch.object(connection, 'send', side_effect=queued):
            async with connection.write_lock:
                call = asyncio.create_task(connection._request({'id': 1, 'method': 'tools/call',
                                                                  'params': self.call('screenshot', phone=DEV)}))
                reply = await asyncio.wait_for(computed, 2)
                self.assertEqual(reply['result']['content'][0]['type'], 'image')
                await self.owner('stop', phone=DEV)
                await self.owner('resume', phone=DEV, control_version=self.dev.control.epoch)
            await call
        result = json.loads(writer.write.call_args.args[0])['result']
        self.assertEqual(result['content'][0]['type'], 'text')
        self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'stopped')

    async def test_persistence_failure_leaves_the_old_route(self):
        await self.save(META, DEV, 'adb')
        with patch('ce_browser_ctl.phone.files.atomic_json', side_effect=OSError('mock write failure')):
            with self.assertRaises(Refused):
                await self.save(META, FOLD, 'vnc')
        self.assertEqual((await self.owner('route', package=META))['phone'], DEV)


class PhoneRoutesHTTPTests(Harness):
    async def test_only_the_checked_owner_api_can_save_a_route(self):
        self.facade.ctl = Controller(Config(state=self.tmp, home=self.tmp, phone=True), log_fn=lambda _: None)
        cookie, csrf = await self.session()
        override = {'action': 'set_route', 'package': OTHER, 'phone': DEV, 'route': 'adb', 'route_version': 0}
        status, _, _ = await self.api('POST', '/api/phone', override, cookie=cookie, csrf='wrong')
        self.assertEqual(status, 403)
        self.assertFalse((self.tmp / 'phone-routes.json').exists())
        status, headers, response = await self.api('POST', '/api/phone', override, cookie=cookie, csrf=csrf)
        self.assertEqual((status, response['phone'], response['route']), (200, DEV, 'adb'))
        self.assertEqual(headers['cache-control'], ['no-store'])
        self.assertTrue((self.tmp / 'phone-routes.json').exists())

    async def test_authenticated_fold_quality_cas_is_independent_of_route_enrollment_and_lease(self):
        ctl = Controller(Config(state=self.tmp, home=self.tmp, phone=True,
                                fold=FoldSpec('198.51.100.33', 5900, '11111111-1111-4111-8111-111111111111')),
                         log_fn=lambda _: None)
        ctl.fold.adb = SimpleNamespace(paired=Mock(return_value=True), generation=Mock(return_value='adb'),
                                       stop=Mock(), interrupt=Mock())
        ctl.fold.vnc = SimpleNamespace(connected_profile='lq', profile='lq', view_size=(270, 630),
                                       profile_notice=None, timed_out_quality=None, generation=Mock(return_value='vnc'),
                                       can_encode=Mock(return_value=True), stop=Mock(),
                                       screenshot=AsyncMock(return_value=(PNG, 270, 630)))
        ctl.fold.route = 'adb'
        ctl.fold.control.acquire(actor('route-agent'), 'busy lease')
        self.facade.ctl = ctl
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()

        # CSRF/Origin and phone-only guards hold; old unversioned quality write is refused with 400.
        status, _, _ = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                      cookie=cookie_a, csrf='wrong')
        self.assertEqual(status, 403)
        for bad_doc in (
            {'action': 'quality', 'phone': DEV},
            {'action': 'set_quality', 'phone': DEV, 'quality': 'hq', 'expected_version': 0},
            {'action': 'quality', 'phone': FOLD, 'quality': 'hq'},
            {'action': 'quality', 'phone': FOLD, 'quality': 'hq', 'view': 'a' * 32, 'lifetime': 1},
            {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq'},
            {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': '0'},
            {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': True},
            {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 0, 'view': 'a' * 32},
        ):
            with self.subTest(bad_doc=bad_doc):
                status, _, err = await self.api('POST', '/api/phone', bad_doc, cookie=cookie_a, csrf=csrf_a)
                self.assertEqual((status, err['code']), (400, 'invalid'))
        self.assertEqual(ctl.phone_routes.vnc_quality(FOLD), 'lq')
        self.assertEqual(ctl.phone_routes.vnc_quality_version(FOLD), 0)

        # Authenticated read/write work without enrollment, view, route or frame state, even during ADB agent lease.
        status, _, initial = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, initial['phone'], initial['quality'], initial['version']), (200, FOLD, 'lq', 0))
        status, _, saved = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 0},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, saved['done'], saved['quality'], saved['version']), (200, True, 'hq', 1))
        self.assertEqual((ctl.fold.route, ctl.phone_routes.vnc_quality(FOLD)), ('adb', 'hq'))
        ctl.fold.vnc.stop.assert_not_called()

        # Competing session with stale expected_version gets 409 with no mutation.
        status, _, conflict = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 0},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, conflict['code']), (409, 'stale_quality'))
        self.assertEqual((ctl.phone_routes.vnc_quality(FOLD), ctl.phone_routes.vnc_quality_version(FOLD)), ('hq', 1))

    async def test_fold_frame_requests_require_enrolled_session_and_scope_before_touching_producer(self):
        ctl = Controller(Config(state=self.tmp, home=self.tmp, phone=True,
                                fold=FoldSpec('198.51.100.33', 5900, '11111111-1111-4111-8111-111111111111')),
                         log_fn=lambda _: None)
        ctl.fold.adb = SimpleNamespace(paired=Mock(return_value=True), generation=Mock(return_value='adb'),
                                       stop=Mock(), interrupt=Mock())
        ctl.fold.vnc = SimpleNamespace(fenced=True, connected_profile='lq', profile='lq', view_size=(270, 630),
                                       profile_notice=None, generation=Mock(return_value='vnc'),
                                       can_encode=Mock(return_value=True), stop=Mock(), cancel_pointer=Mock(),
                                       screenshot=AsyncMock(return_value=(PNG, 270, 630)))
        ctl.fold.route = 'vnc'
        ctl.fold.control.acquire(actor('route-agent'), 'stream lease')
        self.facade.ctl = ctl
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()
        tab = 'f' * 32
        scope_a = {'phone': FOLD, 'view': tab, 'lifetime': 1, 'package': OTHER, 'route_version': 0}

        status, _, opened = await self.api(
            'POST', '/api/phone', {**scope_a, 'action': 'frame', 'refresh': True, 'stream': True},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, opened['status'], opened['frame']['stream']), (200, 'ready', True))
        view = ctl.owner_phone_view
        producer = view.streams[(FOLD, tab)]

        # Wrong-session still frame request is refused and leaves enrolled producer untouched.
        status, _, bad_sess = await self.api(
            'POST', '/api/phone', {**scope_a, 'action': 'frame', 'stream': False},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, bad_sess['code']), (409, 'stale_view'))
        self.assertIs(view.streams.get((FOLD, tab)), producer)

        # Same-session wrong-app ordinary frame is refused and leaves enrollment & producer untouched.
        status, _, bad_app = await self.api(
            'POST', '/api/phone', {**scope_a, 'package': 'org.example.other', 'action': 'frame', 'stream': True},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, bad_app['code']), (409, 'stale_view'))
        self.assertIs(view.streams.get((FOLD, tab)), producer)

        # Authenticated CAS quality write succeeds without disturbing the enrolled stream producer.
        status, _, saved = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 0},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, saved['quality'], saved['version']), (200, 'mq', 1))
        self.assertIs(view.streams.get((FOLD, tab)), producer)

        # Explicit fresh selection (newer lifetime) succeeds and switches enrollment to the new app scope.
        scope_b = {**scope_a, 'lifetime': 2, 'package': 'org.example.other'}
        status, _, switched = await self.api(
            'POST', '/api/phone', {**scope_b, 'action': 'frame', 'refresh': True, 'stream': True},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, switched['status'], switched['frame']['stream']), (200, 'ready', True))
        self.assertIsNot(view.streams.get((FOLD, tab)), producer)
        self.assertEqual(view.enrollments[tab][3], ('org.example.other', 0))

    async def test_preexisting_non_default_fold_quality_is_read_applied_on_vnc_startup_and_stays_stored(self):
        store_path = self.tmp / 'phone-routes.json'
        self.assertEqual(PhoneRoutes(store_path).save_vnc_quality(FOLD, 'mq', expected_version=0), ('mq', 1))
        self.assertEqual(PhoneRoutes(store_path).vnc_quality(FOLD), 'mq')

        ctl = Controller(Config(state=self.tmp, home=self.tmp, phone=True,
                                fold=FoldSpec('198.51.100.33', 5900, '11111111-1111-4111-8111-111111111111')),
                         log_fn=lambda _: None)
        async def adb_shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            if command == DISPLAY_QUERY:
                return display_listing(display_row())
            return PNG if command in ('screencap -p', 'screencap -p -d 1000') else b''

        ctl.fold.adb = SimpleNamespace(
            paired=Mock(return_value=True), generation=Mock(return_value=('adb', 1)),
            shell=AsyncMock(side_effect=adb_shell), stop=Mock(), interrupt=Mock(),
            remember_debugging_port=AsyncMock(), remembered_debugging_port=Mock(return_value=None),
        )
        vnc_gen = 0
        connect_calls = []

        def stop_vnc():
            nonlocal vnc_gen
            vnc_gen = 0
            vnc.connected_profile = None

        async def vnc_screenshot(*, jpeg=False):
            if vnc.profile == 'sharp':
                return (PNG, 1080, 2520)
            return (PNG, 540, 1260)

        vnc = SimpleNamespace(
            fenced=True, input_started=False, connected_profile=None, profile=None, view_size=None,
            profile_notice=None, timed_out_quality=None,
            generation=Mock(side_effect=lambda: ('vnc', vnc_gen) if vnc_gen else None),
            can_encode=Mock(return_value=True), stop=Mock(side_effect=stop_vnc),
            interrupt=Mock(), reset=AsyncMock(), cancel_pointer=Mock(),
            screenshot=AsyncMock(side_effect=vnc_screenshot),
        )

        async def connect_route(_view, options, *, before_dispatch):
            nonlocal vnc_gen
            before_dispatch()
            connect_calls.append(dict(options))
            if options['route'] == 'vnc':
                vnc_gen += 1
                chosen = options['profile']
                vnc.connected_profile = vnc.profile = chosen
                vnc.view_size = (1080, 2520) if chosen == 'sharp' else (540, 1260) if chosen == 'mq' else (270, 630)
                ctl.fold.route = 'vnc'
            else:
                ctl.fold.route = 'adb'
            return True

        ctl.fold.vnc = vnc
        ctl.fold.route = 'vnc'
        ctl.fold.connect_route = AsyncMock(side_effect=connect_route)
        self.facade.ctl = ctl

        cookie, csrf = await self.session()
        tab = 'd' * 32
        vnc_scope = {'phone': FOLD, 'view': tab, 'lifetime': 1, 'package': OTHER, 'route_version': 0}

        # Pre-existing non-default MQ setting is read and applied unchanged on real mocked VNC startup.
        status, _, started = await self.api(
            'POST', '/api/phone', {**vnc_scope, 'action': 'frame', 'refresh': True, 'stream': True},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, started['status'], started['route']), (200, 'ready', 'vnc'))
        self.assertEqual(connect_calls, [{'route': 'vnc', 'profile': 'mq'}])
        self.assertEqual((started['vnc_quality'], started['vnc_effective_quality'], started['vnc_quality_pending']),
                         ('mq', 'mq', False))
        self.assertEqual(PhoneRoutes(store_path).vnc_quality(FOLD), 'mq')

        # Ordinary Sharpen works on eligible MQ without mutating the stored preset, and the next frame resumes MQ.
        status, _, taken = await self.api(
            'POST', '/api/phone', {'action': 'takeover', 'phone': FOLD, 'package': OTHER, 'route_version': 0},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, taken['mode']), (200, 'owner'))
        status, _, owned_frame = await self.api(
            'POST', '/api/phone', {**vnc_scope, 'action': 'frame', 'stream': False},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, owned_frame['status'], owned_frame['vnc_quality']), (200, 'ready', 'mq'))
        status, _, sharp = await self.api(
            'POST', '/api/phone', {**vnc_scope, 'action': 'profile', 'profile': 'sharp',
                                   'epoch': owned_frame['frame']['epoch']},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, sharp['done'], sharp['frame']['width'], sharp['frame']['height']),
                         (200, True, 1080, 2520))
        status, _, resumed = await self.api(
            'POST', '/api/phone', {**vnc_scope, 'action': 'frame', 'stream': False},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, resumed['vnc_quality'], resumed['vnc_effective_quality']), (200, 'mq', 'mq'))
        self.assertEqual(connect_calls[-2:], [{'route': 'vnc', 'profile': 'sharp'}, {'route': 'vnc', 'profile': 'mq'}])
        self.assertEqual(PhoneRoutes(store_path).vnc_quality(FOLD), 'mq')

        # phone ADB omits VNC quality metadata, refuses unversioned quality writes, and keeps the stored MQ untouched.
        adb_scope = {'phone': FOLD, 'view': 'e' * 32, 'lifetime': 1, 'package': WHATSAPP, 'route_version': 0}
        ctl.fold.route = 'adb'
        status, _, adb_frame = await self.api(
            'POST', '/api/phone', {**adb_scope, 'action': 'frame', 'refresh': True, 'stream': False},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, adb_frame['status'], adb_frame['route']), (200, 'ready', 'adb'))
        for key in ('vnc_quality', 'vnc_effective_quality', 'vnc_quality_pending', 'vnc_quality_revision'):
            self.assertNotIn(key, adb_frame)
        status, _, adb_refused = await self.api(
            'POST', '/api/phone', {**adb_scope, 'action': 'quality', 'quality': 'hq'},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, adb_refused['code']), (400, 'invalid'))
        status, _, rec_refused = await self.api(
            'POST', '/api/phone', {**vnc_scope, 'action': 'reconnect', 'control_version': resumed['control_version']},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, rec_refused['code']), (400, 'invalid'))
        self.assertEqual(PhoneRoutes(store_path).vnc_quality(FOLD), 'mq')
        # Authenticated CAS read and write on ADB stay on ADB without dialing VNC, and apply on next VNC connect.
        status, _, read_adb = await self.api(
            'POST', '/api/phone', {'action': 'quality', 'phone': FOLD}, cookie=cookie, csrf=csrf)
        self.assertEqual((status, read_adb['quality'], read_adb['version']), (200, 'mq', 1))
        before_connects = len(connect_calls)
        status, _, saved_adb = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 1},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, saved_adb['quality'], saved_adb['version']), (200, 'hq', 2))
        self.assertEqual(ctl.fold.route, 'adb')
        self.assertEqual(len(connect_calls), before_connects)
        self.assertEqual((PhoneRoutes(store_path).vnc_quality(FOLD), PhoneRoutes(store_path).vnc_quality_version(FOLD)),
                         ('hq', 2))

    def _make_fold_ctl(self):
        ctl = Controller(Config(state=self.tmp, home=self.tmp, phone=True,
                                fold=FoldSpec('198.51.100.33', 5900, '11111111-1111-4111-8111-111111111111')),
                         log_fn=lambda _: None)
        ctl.fold.adb = SimpleNamespace(
            paired=Mock(return_value=True), generation=Mock(return_value=('adb', 1)),
            connect=AsyncMock(return_value=True), stop=Mock(), interrupt=Mock(),
            remember_debugging_port=AsyncMock(), remembered_debugging_port=Mock(return_value=None),
        )
        ctl.fold.vnc = SimpleNamespace(
            fenced=True, connected_profile='lq', profile='lq', view_size=(270, 630),
            profile_notice=None, timed_out_quality=None, generation=Mock(return_value=('vnc', 1)),
            can_encode=Mock(return_value=True), stop=Mock(), reset=AsyncMock(), cancel_pointer=Mock(),
            screenshot=AsyncMock(return_value=(PNG, 270, 630)),
        )
        ctl.fold.connect_route = AsyncMock(return_value=True)
        ctl.fold.route = 'vnc'
        self.facade.ctl = ctl
        return ctl

    async def test_a13_vnc_adb_vnc_bounce_competing_cas_delayed_write_gets_409(self):
        ctl = self._make_fold_ctl()
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()

        # Both authenticated sessions read the common prior version 0 on VNC.
        for auth in ((cookie_a, csrf_a), (cookie_b, csrf_b)):
            status, _, read = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                             cookie=auth[0], csrf=auth[1])
            self.assertEqual((status, read['quality'], read['version']), (200, 'lq', 0))

        # Session A prepares VNC -> MQ on version 0 (delayed). phone switches to ADB; Session B saves HQ on ADB.
        delayed_vnc_write = {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 0}
        ctl.fold.route = 'adb'
        status, _, adb_saved = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 0},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, adb_saved['quality'], adb_saved['version']), (200, 'hq', 1))
        self.assertEqual(ctl.fold.route, 'adb')
        ctl.fold.connect_route.assert_not_awaited()

        # phone bounces back to VNC; Session A's delayed VNC write on version 0 is refused with 409 and no mutation.
        ctl.fold.route = 'vnc'
        status, _, rejected = await self.api('POST', '/api/phone', delayed_vnc_write, cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, rejected['code']), (409, 'stale_quality'))
        self.assertEqual((ctl.phone_routes.vnc_quality(FOLD), ctl.phone_routes.vnc_quality_version(FOLD)), ('hq', 1))

        # Reloading and writing with the current version 1 succeeds.
        status, _, current = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, current['quality'], current['version']), (200, 'hq', 1))
        status, _, fresh = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 1},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, fresh['quality'], fresh['version']), (200, 'mq', 2))

    async def test_a13_stale_after_refresh_frameless_when_another_save_advanced_version(self):
        ctl = self._make_fold_ctl()
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()

        status, _, read_a = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                           cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, read_a['quality'], read_a['version']), (200, 'lq', 0))

        # Session A hits stale_view and receives a frameless offline refresh while Session B advances version to 1.
        tab = 'a' * 32
        status, _, stale = await self.api(
            'POST', '/api/phone', {'action': 'frame', 'phone': FOLD, 'view': tab, 'lifetime': 1},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, stale['code']), (409, 'stale_view'))
        ctl.fold.vnc.generation.return_value = None
        ctl.fold.connect_route = AsyncMock(return_value=False)
        status, _, frameless = await self.api(
            'POST', '/api/phone', {'action': 'frame', 'phone': FOLD, 'view': tab, 'lifetime': 1, 'refresh': True},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, frameless['status'], frameless['frame']), (200, 'offline', None))
        status, _, saved_b = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 0},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, saved_b['quality'], saved_b['version']), (200, 'hq', 1))

        # Session A's old version 0 gets 409; current version 1 saves cleanly even while frameless/offline.
        status, _, conflict = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 0},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, conflict['code']), (409, 'stale_quality'))
        status, _, ok_frameless = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'lq', 'expected_version': 1},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, ok_frameless['quality'], ok_frameless['version']), (200, 'lq', 2))

    async def test_a15_incarnation_change_and_restart_refuses_delayed_old_cas_version(self):
        ctl1 = self._make_fold_ctl()
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()

        # Session A captures version 0 on incarnation 1; Session B advances to HQ(1).
        status, _, read_a = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                           cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, read_a['quality'], read_a['version']), (200, 'lq', 0))
        incarnation_1 = ctl1.owner_phone_view.incarnation
        status, _, saved_b = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 0},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, saved_b['quality'], saved_b['version']), (200, 'hq', 1))

        # Controller restarts with a brand-new native incarnation reading the same persistent store.
        ctl2 = self._make_fold_ctl()
        status, _, read_inc2 = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                              cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, read_inc2['quality'], read_inc2['version']), (200, 'hq', 1))
        self.assertNotEqual(ctl2.owner_phone_view.incarnation, incarnation_1)

        # Delayed CAS write from incarnation 1 carrying version 0 is refused with 409 on incarnation 2.
        status, _, conflict = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 0},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, conflict['code']), (409, 'stale_quality'))
        self.assertEqual((ctl2.phone_routes.vnc_quality(FOLD), ctl2.phone_routes.vnc_quality_version(FOLD)), ('hq', 1))

        # Current-version save succeeds independently of incarnation change.
        status, _, fresh = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 1},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, fresh['quality'], fresh['version']), (200, 'mq', 2))

    async def test_a15_frameless_adb_rotating_stop_and_offline_refuse_old_version_and_allow_current(self):
        ctl = self._make_fold_ctl()
        cookie_a, csrf_a = await self.session()
        cookie_b, csrf_b = await self.session()
        expected = 0

        # Advance version to 1 first so version 0 is stale.
        status, _, first = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 0},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, first['version']), (200, 1))
        expected = 1

        # 1. Frameless ADB rotating
        ctl.fold.route = 'adb'
        ctl.owner_phone_view.rotations[FOLD] = (1, ctl.fold.control.clock() + 5, None)
        status, _, rot_stale = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': 0},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, rot_stale['code']), (409, 'stale_quality'))
        status, _, rot_ok = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'hq', 'expected_version': expected},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, rot_ok['quality'], rot_ok['version']), (200, 'hq', 2))
        self.assertEqual(ctl.fold.route, 'adb')
        self.assertIn(FOLD, ctl.owner_phone_view.rotations)
        del ctl.owner_phone_view.rotations[FOLD]
        expected = 2

        # 2. Stopped
        status, _, stopped = await self.api('POST', '/api/phone', {'action': 'stop', 'phone': FOLD},
                                            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, stopped['mode']), (200, 'stopped'))
        status, _, stop_stale = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'lq', 'expected_version': 1},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, stop_stale['code']), (409, 'stale_quality'))
        status, _, stop_ok = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'lq', 'expected_version': expected},
            cookie=cookie_b, csrf=csrf_b)
        self.assertEqual((status, stop_ok['quality'], stop_ok['version']), (200, 'lq', 3))
        self.assertEqual(ctl.fold.control.mode, 'stopped')
        expected = 3

        # 3. Offline (both ADB and VNC disconnected)
        ctl.fold.adb.generation.return_value = None
        ctl.fold.vnc.generation.return_value = None
        status, _, off_stale = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': 2},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, off_stale['code']), (409, 'stale_quality'))
        status, _, off_ok = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'mq', 'expected_version': expected},
            cookie=cookie_a, csrf=csrf_a)
        self.assertEqual((status, off_ok['quality'], off_ok['version']), (200, 'mq', 4))
        ctl.fold.connect_route.assert_not_awaited()
        self.assertEqual(ctl.fold.control.mode, 'stopped')

    async def test_authenticated_fold_quality_max_safe_version_refuses_without_mutating_or_rewinding(self):
        store_path = self.tmp / 'phone-routes.json'
        max_safe = 2 ** 53 - 1
        store_path.write_text(json.dumps({
            '_vnc_quality': {FOLD: 'hq'},
            '_vnc_quality_versions': {FOLD: max_safe},
        }))
        ctl1 = self._make_fold_ctl()
        cookie, csrf = await self.session()

        status, _, current = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                            cookie=cookie, csrf=csrf)
        self.assertEqual((status, current['quality'], current['version']), (200, 'hq', max_safe))

        status, _, stale = await self.api(
            'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'lq',
                                   'expected_version': max_safe - 1},
            cookie=cookie, csrf=csrf)
        self.assertEqual((status, stale['code']), (409, 'stale_quality'))

        before_bytes = store_path.read_bytes()
        with patch('ce_browser_ctl.phone.files.atomic_json', side_effect=AssertionError('must refuse before write')):
            status, _, refused = await self.api(
                'POST', '/api/phone', {'action': 'set_quality', 'phone': FOLD, 'quality': 'lq',
                                       'expected_version': max_safe},
                cookie=cookie, csrf=csrf)
        self.assertEqual((status, refused['code']), (409, 'phone_quality_save'))
        self.assertEqual(store_path.read_bytes(), before_bytes)
        self.assertEqual((ctl1.phone_routes.vnc_quality(FOLD), ctl1.phone_routes.vnc_quality_version(FOLD)),
                         ('hq', max_safe))

        ctl2 = self._make_fold_ctl()
        status, _, reloaded = await self.api('POST', '/api/phone', {'action': 'quality', 'phone': FOLD},
                                             cookie=cookie, csrf=csrf)
        self.assertEqual((status, reloaded['quality'], reloaded['version']), (200, 'hq', max_safe))
        self.assertEqual((ctl2.phone_routes.vnc_quality(FOLD), ctl2.phone_routes.vnc_quality_version(FOLD)),
                         ('hq', max_safe))


if __name__ == '__main__':
    unittest.main()
