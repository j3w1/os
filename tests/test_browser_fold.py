"""phone setup uses the protected relay and a separate phone control scope."""
from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, Mock, call, patch

import support  # noqa: F401
import om_settings

from om_browser_ctl import Config, tools
from om_browser_ctl.auth import RelayUnavailable
from om_browser_ctl.control import Refused, Session
from om_browser_ctl.fold import DISPLAY_QUERY, FOLD, FoldSpec, compact_nodes
from om_browser_ctl.fold_adb import FoldAdb
from om_browser_ctl.mcp import FoldReadResult, McpConnection, McpError
from om_browser_ctl.phone import Adb, ShellExit
from om_browser_ctl.server import Controller
from test_browser_phone import PNG


OWNER_NAME = om_settings.core_snapshot()['owner_name']
FOLD_DISPLAY_COMMAND = 'cmd display get-displays android.hardware.display.category.ALL_INCLUDING_DISABLED'


def display_row(logical=0, physical=1000, size=(12, 10), rotation=0, state='ON', display_type='INTERNAL', committed=None):
    return (f' Display id {logical}: DisplayInfo{{"[redacted]", displayId {logical}, '
            f'real {size[0]} x {size[1]}, rotation {rotation}, type {display_type}, state {state}, '
            f'committedState {committed or state}, uniqueId "local:{physical}"}}, isValid=true\n').encode()


def display_listing(*rows):
    return b'Displays:\n' + b''.join(rows)


async def adb_admit(before_dispatch, *, before_write=None, **options):
    if before_write is not None:
        await before_write()
    before_dispatch()


def fold_layout(cover=True):
    # phone on 4.6.299, with physical identifiers replaced and the inner-on transition simulated.
    return display_listing(
        display_row(0, 1000, (1080, 2520), state='ON' if cover else 'OFF'),
        display_row(1, 1001, (1968, 2184), state='OFF' if cover else 'ON'),
        display_row(32, 1002, (540, 1260), display_type='VIRTUAL', committed='UNKNOWN').replace(
            b'local:1002', b'virtual:org.example.viewer,10042,Screen,0'),
    )


def display_window(hierarchy, display=0):
    if hierarchy.startswith(b'<?xml'):
        hierarchy = hierarchy.split(b'?>', 1)[1]
    return (f'<display id="{display}"><window active="true">'.encode() + hierarchy +
            b'</window></display>')


HIERARCHY = b'''<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
 <node enabled="true" bounds="[0,0][12,10]">
  <node text="Wi-Fi &amp; Internet" enabled="true" bounds="[0,0][12,2]" />
  <node content-desc="Explore" enabled="true" clickable="true" bounds="[2,2][8,6]" />
  <node enabled="true" scrollable="true" bounds="[0,2][12,8]" />
  <node text="Auto-connect" enabled="false" checkable="true" checked="false" bounds="[0,6][12,8]" />
  <node text="Hidden" visible-to-user="false" bounds="[0,0][2,2]" />
  <node text="Off screen" bounds="[0,0][0,0]" />
  <node text="password fixture" content-desc="sensitive description fixture" password="true"
        enabled="true" focusable="true" bounds="[0,8][12,10]" />
 </node>
</hierarchy>
'''


class FoldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        spec = FoldSpec('100.64.0.33', 5900, '11111111-1111-4111-8111-111111111111')
        settings = Config(state=root, home=root, phone=True, fold=spec)
        self.requested = asyncio.Event()
        self.payload = None

        async def relay(payload):
            if payload['op'] == 'auth.request':
                self.payload = payload
                self.requested.set()
            return {'ok': True, 'message_id': 1}

        self.ctl = Controller(settings, relay=SimpleNamespace(request=relay), log_fn=lambda message: None)
        self.ctl.fold.adb = SimpleNamespace(generation=Mock(return_value=('fold', 1)), paired=Mock(return_value=False),
                                           stop=Mock(), interrupt=Mock(), connect=AsyncMock(return_value=True),
                                           remember_debugging_port=AsyncMock(), remembered_debugging_port=Mock(return_value=None),
                                           switch_to_5555=AsyncMock(return_value=True),
                                           reachable=AsyncMock(return_value=True), forget_pairing=Mock(),
                                           arm=AsyncMock(), shell=AsyncMock(side_effect=self.adb_shell))
        self.ctl.phone.ready = root / 'dev.ready'
        self.ctl.phone.ready.touch()
        self.ctl.phone.adb = SimpleNamespace(interrupt=Mock(), connect=AsyncMock(return_value=True))
        self.actor = Session('fold-user', SimpleNamespace(kind='orca_agent'))
        self.dev_actor = Session('dev-user', SimpleNamespace(kind='orca_agent'))
        self.display = display_listing(display_row())
        self.display_output = None
        self.hierarchy = HIERARCHY
        self.display_hierarchy = None
        self.display_status = 0
        self.effects = []

    async def adb_shell(self, command, *, before_dispatch, **kwargs):
        await adb_admit(before_dispatch, **kwargs)
        if 'uiautomator dump' in command:
            if self.display_hierarchy is not None:
                return self.display_hierarchy
            if '--windows' in command:
                return b'<displays>' + display_window(self.hierarchy) + b'</displays>'
            return self.hierarchy
        if command == DISPLAY_QUERY:
            if self.display_status:
                raise ShellExit(self.display_status)
            return self.display if self.display_output is None else self.display_output
        if command == 'screencap -p -d 1000':
            return PNG
        if command.startswith('input tap '):
            self.effects.append(command.removeprefix('input tap '))
            return b''
        raise AssertionError(command)

    async def tool(self, action, *, session=None, **args):
        connection = SimpleNamespace(session=session or self.actor, peer=SimpleNamespace(check=lambda: None))
        params = {'name': 'browser_phone', 'arguments': {'action': action, **args}}
        result = await tools.call(self.ctl, connection, params, action)
        if action == 'screenshot' and isinstance(result, FoldReadResult):
            self.ctl.fold.publish_observation(result.observation)
        return result

    async def compact(self):
        reply = await self.tool('ui_text', phone=FOLD, format='compact')
        return json.loads(reply['content'][0]['text'])

    async def test_fold_picture_chooses_the_active_internal_panel_after_unfold(self):
        cover = True

        async def shell(command, *, before_dispatch, **options):
            before_dispatch()
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            size = (1080, 2520) if command == 'screencap -p -d 1000' else (1968, 2184)
            return PNG[:16] + struct.pack('>II', *size)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        picture = await self.tool('screenshot', phone=FOLD)
        self.assertIn('1080 x 2520', picture['content'][1]['text'])
        cover = False
        picture = await self.tool('screenshot', phone=FOLD)
        self.assertIn('1968 x 2184', picture['content'][1]['text'])
        self.assertIn('screencap -p -d 1001', [call.args[0] for call in self.ctl.fold.adb.shell.await_args_list])

    async def test_fold_picture_refuses_a_panel_switch_during_screencap(self):
        cover = True

        async def shell(command, *, before_dispatch, **options):
            nonlocal cover
            before_dispatch()
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            cover = False
            return PNG[:16] + struct.pack('>II', 1080, 2520)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        picture = await self.tool('screenshot', phone=FOLD)
        self.assertTrue(picture['isError'])
        self.assertEqual(json.loads(picture['content'][0]['text'])['refused'], 'stale_view')

    async def test_fold_aims_tap_and_swipe_at_the_panel_in_the_picture(self):
        cover = False
        sent = []

        async def shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            if command.startswith('screencap '):
                return PNG[:16] + struct.pack('>II', 1968, 2184)
            sent.append(command)
            return b''

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        await self.tool('screenshot', phone=FOLD)
        tap = await self.tool('tap', phone=FOLD, x=1, y=2)
        self.assertFalse(tap['isError'])
        swipe = await self.tool('swipe', phone=FOLD, x=1, y=2, end_x=40, end_y=50)
        self.assertFalse(swipe['isError'])
        self.assertEqual(sent, ['input -d 1 tap 1 2', 'input -d 1 swipe 1 2 40 50'])

    async def test_fold_refuses_a_panel_switch_between_picture_and_tap(self):
        cover = False
        sent = []

        async def shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            if command.startswith('screencap '):
                return PNG[:16] + struct.pack('>II', 1968, 2184)
            sent.append(command)
            return b''

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        await self.tool('screenshot', phone=FOLD)
        cover = True
        tap = await self.tool('tap', phone=FOLD, x=1, y=2)
        body = json.loads(tap['content'][0]['text'])
        self.assertEqual((body.get('refused'), body.get('reason')), ('stale_view', 'display_changed'))
        self.assertEqual(sent, [])

    async def test_a_fold_switch_during_write_transport_admission_refuses_the_tap(self):
        cover = True
        written = []

        async def shell(command, *, before_dispatch, **options):
            nonlocal cover
            if command.startswith('input '):
                # The device changes after the controller starts selecting the write transport.
                cover = False
            await adb_admit(before_dispatch, **options)
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            if command.startswith('screencap '):
                return PNG[:16] + struct.pack('>II', 1080, 2520)
            written.append(command)
            return b''

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        await self.tool('screenshot', phone=FOLD)
        result = await self.tool('tap', phone=FOLD, x=1, y=2)
        body = json.loads(result['content'][0]['text'])
        self.assertEqual((body.get('refused'), body.get('reason')), ('stale_view', 'display_changed'))
        self.assertEqual(written, [])

    async def test_failed_refresh_retires_the_previous_picture_even_when_the_old_panel_returns(self):
        cover, change_during_capture = True, False

        async def shell(command, *, before_dispatch, **options):
            nonlocal cover
            await adb_admit(before_dispatch, **options)
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            if command.startswith('screencap '):
                if change_during_capture:
                    cover = False
                return PNG[:16] + struct.pack('>II', 1080, 2520)
            return b''

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        self.assertFalse((await self.tool('screenshot', phone=FOLD))['isError'])
        change_during_capture = True
        self.assertTrue((await self.tool('screenshot', phone=FOLD))['isError'])
        cover = True
        refused = json.loads((await self.tool('tap', phone=FOLD, x=1, y=2))['content'][0]['text'])
        self.assertEqual(refused['refused'], 'stale_view')

    async def test_fold_refuses_two_launcher_activities_before_opening_an_app(self):
        package = 'org.example.twoactivities'

        async def shell(command, *, before_dispatch, **options):
            before_dispatch()
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout()
            if command.startswith('cmd package query-activities '):
                return f'{package}/.First\n{package}/.Second\n'.encode()
            return b''

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        result = await self.tool('launch', phone=FOLD, package=package)
        self.assertTrue(result['isError'])
        self.assertIn('more than one launcher activity', result['content'][0]['text'])
        commands = [call.args[0] for call in self.ctl.fold.adb.shell.await_args_list]
        self.assertFalse(any(command.startswith(('am start ', 'monkey ')) for command in commands))

    async def test_fold_reads_and_launches_on_the_active_inner_display(self):
        package = 'org.example.reader'
        self.display_output = fold_layout(cover=False)
        wrong = display_window(HIERARCHY.replace(b'Explore', b'Other display'))
        right = display_window(HIERARCHY, display=1)
        self.display_hierarchy = b'<displays>' + wrong + right + b'</displays>'

        async def shell(command, **options):
            if command.startswith(('cmd package query-activities ', 'am start ')):
                await adb_admit(**options)
                if command.startswith('cmd '):
                    return f'{package}/.Launcher\n'.encode()
                return f'Status: ok\nActivity: {package}/{package}.Launcher\nDisplay ID: 1\nComplete\n'.encode()
            return await self.adb_shell(command, **options)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        reading = await self.compact()
        self.assertEqual((reading['width'], reading['height']), (1968, 2184))
        self.assertIn('Explore', [node.get('description') for node in reading['nodes']])
        self.assertNotIn('Other display', [node.get('description') for node in reading['nodes']])
        result = await self.tool('launch', phone=FOLD, package=package)
        self.assertFalse(result['isError'])
        started = [call.args[0] for call in self.ctl.fold.adb.shell.await_args_list if call.args[0].startswith('am start ')]
        self.assertEqual(started, ['am start -W --display 1 -a android.intent.action.MAIN '
                                  f'-c android.intent.category.LAUNCHER -n {package}/.Launcher'])

    async def test_fold_reports_an_android_chooser_as_a_failed_launch(self):
        package = 'org.example.reader'

        async def shell(command, **options):
            if command.startswith('cmd package query-activities '):
                await adb_admit(**options)
                return f'{package}/.Launcher\n'.encode()
            if command.startswith('am start '):
                await adb_admit(**options)
                return b'Status: ok\nActivity: android/com.android.internal.app.ResolverActivity\n'
            return await self.adb_shell(command, **options)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        result = await self.tool('launch', phone=FOLD, package=package)
        self.assertTrue(result['isError'])
        self.assertIn('Android reported an app chooser', result['content'][0]['text'])
        self.assertIn('phase=launch exit_status=0 reason=launcher_chooser', self.ctl.journal.tail(1)[0]['detail'])

    async def test_fold_launch_accepts_the_warm_settings_receipt_from_the_fold(self):
        package = 'com.android.settings'
        launcher = f'{package}/.Settings'
        # Scrubbed LF output from the phone cover display on OS 4.6.303.
        receipt = (b'Status: ok\nLaunchState: WARM\n'
                   b'Activity: com.android.settings/.homepage.SettingsHomepageActivity\n'
                   b'TotalTime: 76\nWaitTime: 78\nComplete\n')

        async def shell(command, **options):
            if command.startswith('cmd package query-activities '):
                await adb_admit(**options)
                return (launcher + '\n').encode()
            if command.startswith('am start '):
                await adb_admit(**options)
                self.assertTrue(command.endswith(f' -n {launcher}'))
                return receipt
            return await self.adb_shell(command, **options)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        result = await self.tool('launch', phone=FOLD, package=package)
        self.assertFalse(result['isError'])
        self.assertEqual(json.loads(result['content'][0]['text'])['done'], 'launch')

    async def test_fold_launch_requires_an_ok_receipt_for_the_selected_activity_and_display(self):
        package = 'org.example.reader'
        await self.tool('connect', phone=FOLD, route='adb')
        for receipt in (
            f'Status: timeout\nActivity: {package}/.Launcher\nComplete\n',
            f'Status: ok\nActivity: {package}.other/.Launcher\nComplete\n',
            f'Status: ok\nActivity: {package}/.Launcher\nDisplay ID: 1\nComplete\n',
            f'Status: ok\nActivity: {package}/.Launcher\n',
            'Status: ok\nComplete\n',
        ):
            with self.subTest(receipt=receipt):
                async def shell(command, **options):
                    if command.startswith(('cmd package query-activities ', 'am start ')):
                        await adb_admit(**options)
                        return (f'{package}/.Launcher\n' if command.startswith('cmd ') else receipt).encode()
                    return await self.adb_shell(command, **options)

                self.ctl.fold.adb.shell.side_effect = shell
                result = await self.tool('launch', phone=FOLD, package=package)
                refused = json.loads(result['content'][0]['text'])
                self.assertEqual((refused.get('phase'), refused.get('reason')), ('launch', 'launcher_receipt_invalid'))

    async def test_launch_failure_journals_a_bounded_scrubbed_copy_of_android_receipt(self):
        package = 'org.example.reader'
        private = 'arbitrary private fixture'

        async def shell(command, **options):
            if command.startswith(('cmd package query-activities ', 'am start ')):
                await adb_admit(**options)
                if command.startswith('cmd '):
                    return f'{package}/.Launcher\n'.encode()
                return (f'Starting: Intent {{ extra={private} }}\r\n'
                        f'Status:  ok\r\nLaunchState: HOT\r\nActivity: {package}/FixturePrivateToken\r\n'
                        + 'Display ID: ' + ' ' * 400 + '1\r\n'
                        + ('Note: ' + private + '\n') * 30).encode()
            return await self.adb_shell(command, **options)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        result = await self.tool('launch', phone=FOLD, package=package)
        self.assertEqual(json.loads(result['content'][0]['text']), {
            'refused': 'phone_adb', 'message': 'Android did not confirm the selected launcher and display.',
            'phase': 'launch', 'reason': 'launcher_receipt_invalid', 'exit_status': 0,
        })
        detail = self.ctl.journal.tail(1)[0]['detail']
        self.assertIn('receipt=Status:  ok\\r\\nLaunchState: HOT\\r\\n', detail)
        self.assertIn('Activity: [scrubbed]\\r\\n', detail)
        self.assertIn('Display ID: [scrubbed]', detail)
        self.assertNotIn('FixturePrivateToken', detail)
        self.assertNotIn(private, detail)
        self.assertLessEqual(len(detail), 200)

    async def test_screencap_logs_the_stage_exit_status_and_scrubbed_stderr(self):
        async def shell(command, **options):
            if command.startswith('screencap '):
                options['before_dispatch']()
                options['stderr'].extend(b'screencap: Permission denied: private fixture\n')
                raise ShellExit(17)
            return await self.adb_shell(command, **options)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        result = await self.tool('screenshot', phone=FOLD)
        self.assertTrue(result['isError'])
        self.assertEqual(self.ctl.journal.tail(1)[0]['detail'], 'phase=screencap exit_status=17 stderr=Permission denied.')
        self.assertNotIn('private fixture', str(result))

    async def test_adb_raw_defaults_to_the_existing_result_and_does_not_grant_geometry(self):
        await self.tool('connect', phone=FOLD, route='adb')
        for extra in ({}, {'format': 'raw'}):
            with self.subTest(extra=extra):
                result = await self.tool('ui_text', phone=FOLD, **extra)
                self.assertFalse(result['isError'])
                self.assertEqual(json.loads(result['content'][0]['text']), {
                    'done': 'ui_text', 'output': HIERARCHY.decode(), 'epoch': self.ctl.fold.control.epoch,
                })
                command = self.ctl.fold.adb.shell.await_args.args[0]
                self.assertNotIn('--compressed', command)
                view = await self.tool('tap', phone=FOLD, x=1, y=2)
                self.assertEqual(json.loads(view['content'][0]['text'])['refused'], 'stale_view')

    async def test_compact_text_keeps_visible_labels_actions_and_bounds_in_order(self):
        await self.tool('connect', phone=FOLD, route='adb')
        result = await self.compact()
        self.assertEqual((result['width'], result['height'], result['rotation'], result['truncated']), (12, 10, 0, False))
        self.assertEqual(result['nodes'], [
            {'text': 'Wi-Fi & Internet', 'enabled': True, 'bounds': [0, 0, 12, 2]},
            {'description': 'Explore', 'enabled': True, 'clickable': True, 'bounds': [2, 2, 8, 6]},
            {'enabled': True, 'scrollable': True, 'bounds': [0, 2, 12, 8]},
            {'text': 'Auto-connect', 'enabled': False, 'checkable': True, 'checked': False, 'bounds': [0, 6, 12, 8]},
            {'enabled': True, 'focusable': True, 'bounds': [0, 8, 12, 10]},
        ])
        commands = [call.args[0] for call in self.ctl.fold.adb.shell.await_args_list]
        self.assertIn('uiautomator dump --compressed ', commands[1])
        self.assertIn('trap ', commands[1])
        self.assertIn('rm -f ', commands[1])
        self.assertNotIn('screencap', '\n'.join(commands))

    async def test_compact_bad_input_has_no_raw_details_and_retires_the_old_view(self):
        await self.tool('connect', phone=FOLD, route='adb')
        for hierarchy in (
            b'<hierarchy rotation="0"><node text="private fixture">',
            b'<!DOCTYPE hierarchy [<!ENTITY x "private fixture">]><hierarchy rotation="0"/>',
            b'<hierarchy rotation="0"><node text="private fixture" bounds="unknown"/></hierarchy>',
            b'private fixture' + b' ' * (512 * 1024),
        ):
            with self.subTest(size=len(hierarchy)):
                self.hierarchy = HIERARCHY
                self.assertIn('nodes', await self.compact())
                self.hierarchy = hierarchy
                result = await self.compact()
                self.assertEqual(result['refused'], 'phone_adb')
                self.assertNotIn('private fixture', repr(result))
                tap = await self.tool('tap', phone=FOLD, x=1, y=2)
                self.assertEqual(json.loads(tap['content'][0]['text'])['refused'], 'stale_view')
        self.assertEqual(self.effects, [])

    async def test_compact_text_uses_its_own_lease_and_requires_a_new_picture_for_a_tap(self):
        await self.ctl.phone.tool(self.dev_actor, {'action': 'connect', 'phone': 'dev phone'})
        dev_lease = self.ctl.phone.control.lease
        await self.tool('connect', phone=FOLD, route='adb')
        fold_lease = self.ctl.fold.control.lease
        await self.tool('screenshot', phone=FOLD)
        result = await self.compact()
        self.assertIn('nodes', result)
        self.assertNotIn('observation_id', result)
        coords = {'x': 5, 'y': 4}
        denied = await self.tool('tap', session=self.dev_actor, phone=FOLD, **coords)
        self.assertEqual(json.loads(denied['content'][0]['text'])['refused'], 'lease_held')
        refused = await self.tool('tap', phone=FOLD, **coords)
        self.assertEqual(json.loads(refused['content'][0]['text'])['refused'], 'stale_view')
        self.assertEqual(self.effects, [])

        await self.tool('screenshot', phone=FOLD)
        self.assertFalse((await self.tool('tap', phone=FOLD, **coords))['isError'])
        self.assertEqual(self.effects, ['5 4'])
        self.assertIs(self.ctl.phone.control.lease, dev_lease)
        self.assertIs(self.ctl.fold.control.lease, fold_lease)
        self.assertIsNone(dev_lease.session.desktop_epoch)

    async def test_compact_refuses_display_changes_during_read(self):
        await self.tool('connect', phone=FOLD, route='adb')

        async def resized_during_dump(command, **kwargs):
            result = await self.adb_shell(command, **kwargs)
            if 'uiautomator dump' in command:
                self.display = display_listing(display_row(size=(16, 10)))
            return result

        self.ctl.fold.adb.shell.side_effect = resized_during_dump
        self.assertEqual((await self.compact())['refused'], 'stale_view')

    async def test_compact_uses_only_the_single_active_internal_display(self):
        await self.tool('connect', phone=FOLD, route='adb')
        self.display_output = display_listing(display_row(), display_row(7, 1007, (16, 10), display_type='VIRTUAL'))
        result = await self.compact()
        self.assertEqual((result.get('width'), result.get('height')), (12, 10))
        self.display_output = display_listing(display_row(), display_row(1, 1001))
        self.assertEqual((await self.compact())['refused'], 'phone_adb')

    async def test_display_refusals_explain_the_missing_or_ambiguous_active_panel(self):
        await self.tool('connect', phone=FOLD, route='adb')
        for committed, reason in (('OFF', 'display_missing'), ('ON', 'display_ambiguous')):
            with self.subTest(committed=committed):
                self.display_output = display_listing(
                    display_row(0, 1000, committed=committed), display_row(1, 1001, committed=committed),
                    display_row(32, 1002, display_type='VIRTUAL', committed='UNKNOWN'),
                )
                self.assertEqual((await self.compact())['refused'], 'phone_adb')
                detail = self.ctl.journal.tail(1)[0]['detail']
                self.assertIn(f'phase=display_before exit_status=0 reason={reason}', detail)
                self.assertIn(f'0 INTERNAL ON/{committed} 12x10', detail)
                self.assertIn('32 VIRTUAL ON/UNKNOWN 12x10', detail)
                self.assertNotIn('local:', detail)

    async def test_display_refuses_unclassified_internal_rows_and_duplicate_ids(self):
        await self.tool('connect', phone=FOLD, route='adb')
        for row in (
            display_row(1, 1001).replace(b', committedState ON', b''),
            display_row(0, 1001, state='OFF'),
            display_row(1, 1000, state='OFF'),
            display_row(2147483648, 1002, display_type='VIRTUAL'),
            display_row(1, 1001, state='OFF').replace(b'displayId 1', b'displayId, displayId 1'),
            display_row(1, 1000, state='OFF', display_type='EXTERNAL'),
        ):
            with self.subTest(row=row):
                self.display_output = display_listing(display_row(), row)
                result = await self.compact()
                self.assertEqual(result.get('reason'), 'display_listing_invalid')

    async def test_compact_requires_a_display_label_and_reads_only_the_default_display(self):
        await self.tool('connect', phone=FOLD, route='adb')
        wrong = display_window(HIERARCHY.replace(b'Explore', b'Other display'), display=7)
        for hierarchy in (HIERARCHY, b'<displays>' + wrong + b'</displays>'):
            with self.subTest(hierarchy=hierarchy[:42]):
                self.display_hierarchy = hierarchy
                result = await self.compact()
                self.assertEqual(result.get('refused'), 'phone_adb')
                self.assertNotIn('Explore', repr(result))
                tap = await self.tool('tap', phone=FOLD, x=5, y=4)
                self.assertEqual(json.loads(tap['content'][0]['text'])['refused'], 'stale_view')
        self.display_hierarchy = b'<displays>' + wrong + display_window(HIERARCHY) + b'</displays>'
        result = await self.compact()
        self.assertIn('Explore', repr(result))
        self.assertNotIn('Other display', repr(result))
        self.assertEqual(self.effects, [])

    async def test_compact_rejects_utf16_nul_and_dtd_before_entering_the_xml_parser(self):
        dtd = '<!DOCTYPE hierarchy [<!ENTITY fixture "fixture">]><hierarchy rotation="0"/>'
        for data in (dtd.encode('utf-16-le'), dtd.encode('utf-16-be'), dtd.encode(),
                     HIERARCHY + b'\x00', HIERARCHY + b'\xff',
                     HIERARCHY.replace(b'UTF-8', b'ISO-8859-1')):
            with self.subTest(prefix=data[:30]):
                with patch('om_browser_ctl.fold.ElementTree.fromstring') as parse:
                    with self.assertRaises(Refused):
                        compact_nodes(data, 12, 10)
                    parse.assert_not_called()

    async def run_dump_shell(self, command, *, before_dispatch, script, cap, stderr=None, **kwargs):
        if 'uiautomator dump' not in command:
            return await self.adb_shell(command, before_dispatch=before_dispatch, **kwargs)
        before_dispatch()
        command = command.replace('/data/local/tmp/', str(self.ctl.config.state) + '/')
        fixture = ('uiautomator() { for dest do :; done; printf "%s" "$OM_TEST_FOLD_XML" > "$dest"; }; ')
        hierarchy = (b'<displays>' + display_window(HIERARCHY) + b'</displays>'
                     if '--windows' in command else HIERARCHY)
        self.dump_process = subprocess.run(['/bin/sh', '-c', fixture + script + command], capture_output=True,
                                           env={**os.environ, 'OM_TEST_FOLD_XML': hierarchy.decode()}, timeout=5)
        reader = asyncio.StreamReader()
        code = self.dump_process.returncode
        for kind, data in ((1, self.dump_process.stdout), (2, self.dump_process.stderr),
                           (3, bytes([code if code >= 0 else 128 - code]))):
            reader.feed_data(struct.pack('<BI', kind, len(data)) + data)
        reader.feed_eof()
        return await Adb.shell_output(reader, cap, stderr=stderr)

    async def test_ui_text_reports_actual_dump_status_and_only_safe_bounded_stderr(self):
        await self.tool('connect', phone=FOLD, route='adb')
        diagnostic = 'ERROR: could not get idle state.'
        private = 'arbitrary sensitive fixture'
        for fmt, status, line, expected, reason in (
            ('compact', 74, diagnostic, diagnostic + ' (other stderr omitted)', 'ui_dump_not_idle'),
            ('raw', 0, diagnostic, diagnostic + ' (other stderr omitted)', None),
            ('compact', 7, f'{diagnostic} {private}', 'other stderr omitted', None),
        ):
            with self.subTest(format=fmt, status=status):
                script = (f'uiautomator() {{ printf "%s\\n" "{line}" "{private}" >&2; '
                          f'printf "%0600000d" 0 >&2; return {status}; }}; ')

                async def shell(command, **kwargs):
                    return await self.run_dump_shell(command, script=script, **kwargs)

                self.ctl.fold.adb.shell.side_effect = shell
                reply = await self.tool('ui_text', phone=FOLD, format=fmt)
                self.assertTrue(reply['isError'])
                result = json.loads(reply['content'][0]['text'])
                journal = self.ctl.journal.tail(1)[0]
                self.assertEqual(result['refused'], 'phone_adb')
                self.assertEqual(result.get('phase'), 'dump')
                self.assertEqual(result.get('dump_status'), status)
                self.assertEqual(result.get('stderr'), expected)
                self.assertEqual(result.get('reason'), reason)
                self.assertEqual(journal['outcome'], 'refused:phone_adb')
                expected_detail = f'phase=dump dump_status={status} stderr={result["stderr"]}'
                if reason is not None:
                    expected_detail += f' reason={reason}'
                self.assertEqual(journal.get('detail'), expected_detail)
                self.assertNotIn(private, repr(result) + repr(journal))
                self.assertLess(len(self.dump_process.stderr), 1024)
                self.assertEqual(list(self.ctl.config.state.glob('om-fold-ui.*')), [])

    async def test_compact_ui_text_explains_idle_dump_failure_and_keeps_other_failures_distinct(self):
        await self.tool('connect', phone=FOLD, route='adb')
        idle = 'ERROR: could not get idle state.'
        null_root = 'ERROR: null root node returned by UiTestAutomationBridge.'
        idle_message = ('Android could not get idle long enough for the phone UI dump. '
                        'Let the current screen settle before retrying.')
        generic_zero = 'phone uiautomator exited with status 0 without writing Android UI XML.'
        cases = (
            ('compact', idle, idle, 'ui_dump_not_idle', idle_message),
            ('raw', idle, idle, None, generic_zero),
            ('compact', null_root, null_root, None, generic_zero),
            ('compact', f'{idle} extra', 'other stderr omitted', None, generic_zero),
            ('compact', '', None, None, generic_zero),
        )
        for fmt, line, expected_stderr, expected_reason, expected_message in cases:
            with self.subTest(format=fmt, line=line):
                emit = f'printf "%s\\n" "{line}" >&2; ' if line else ''
                script = f'uiautomator() {{ {emit}return 0; }}; '

                async def shell(command, **kwargs):
                    return await self.run_dump_shell(command, script=script, **kwargs)

                self.ctl.fold.adb.shell.side_effect = shell
                reply = await self.tool('ui_text', phone=FOLD, format=fmt)
                self.assertTrue(reply['isError'])
                result = json.loads(reply['content'][0]['text'])
                journal = self.ctl.journal.tail(1)[0]
                self.assertEqual(result['refused'], 'phone_adb')
                self.assertEqual(result.get('phase'), 'dump')
                self.assertEqual(result.get('dump_status'), 0)
                self.assertEqual(result.get('stderr'), expected_stderr)
                self.assertEqual(result.get('reason'), expected_reason)
                self.assertEqual(result['message'], expected_message)
                self.assertNotIn('lock', result['message'].lower())
                self.assertEqual(journal['outcome'], 'refused:phone_adb')
                parts = ['phase=dump', 'dump_status=0']
                if expected_stderr is not None:
                    parts.append(f'stderr={expected_stderr}')
                if expected_reason is not None:
                    parts.append(f'reason={expected_reason}')
                self.assertEqual(journal.get('detail'), ' '.join(parts))
                self.assertEqual(list(self.ctl.config.state.glob('om-fold-ui.*')), [])

    async def test_ui_text_marks_failures_before_the_dump_and_when_validating_xml(self):
        await self.tool('connect', phone=FOLD, route='adb')
        self.display_status = 1
        result = await self.compact()
        self.assertEqual(result.get('phase'), 'display_before')
        self.assertNotIn('dump_status', result)
        self.assertEqual(self.ctl.journal.tail(1)[0].get('detail'), 'phase=display_before exit_status=1')

        self.display_status = 0
        self.display_hierarchy = b'<node text="private validation fixture">'
        result = await self.compact()
        self.assertEqual(result.get('phase'), 'validate_xml')
        self.assertEqual(result.get('dump_status'), 0)
        self.assertEqual(self.ctl.journal.tail(1)[0].get('detail'), 'phase=validate_xml dump_status=0')
        self.assertNotIn('private validation fixture', repr(result))

    async def test_default_raw_dump_cleans_the_exact_path_on_early_hup(self):
        await self.tool('connect', phone=FOLD, route='adb')
        script = ('mktemp() { dest=$(command mktemp "$@") || return; kill -HUP "$$"; printf "%s\n" "$dest"; }; '
                  'mkdir() { command mkdir "$@" || return; kill -HUP "$$"; }; ')

        async def shell(command, **kwargs):
            return await self.run_dump_shell(command, script=script, **kwargs)

        self.ctl.fold.adb.shell.side_effect = shell
        result = (await self.tool('ui_text', phone=FOLD))['content'][0]['text']
        self.assertEqual(json.loads(result).get('refused'), 'phone_adb')
        self.assertEqual(list(self.ctl.config.state.glob('om-fold-ui.*')), [])

    async def test_default_raw_dump_refuses_cleanup_failure_and_keeps_raw_xml_shape(self):
        await self.tool('connect', phone=FOLD, route='adb')

        async def shell(command, **kwargs):
            return await self.run_dump_shell(command, script='rm() { return 1; }; ', **kwargs)

        self.ctl.fold.adb.shell.side_effect = shell
        result = json.loads((await self.tool('ui_text', phone=FOLD))['content'][0]['text'])
        self.assertNotEqual(self.dump_process.returncode, 0)
        self.assertEqual(result.get('refused'), 'phone_adb')
        self.assertIn('clean up', result['message'])
        self.assertNotIn('Explore', repr(result))

        async def clean(command, **kwargs):
            return await self.run_dump_shell(command, script='', **kwargs)

        self.ctl.fold.adb.shell.side_effect = clean
        result = json.loads((await self.tool('ui_text', phone=FOLD))['content'][0]['text'])
        self.assertEqual(result, {'done': 'ui_text', 'output': HIERARCHY.decode(), 'epoch': self.ctl.fold.control.epoch})
        self.assertEqual(len(list(self.ctl.config.state.glob('om-fold-ui.*/ui.xml'))), 1)

    async def test_compact_discards_viewport_after_a_later_dump_failure_timeout_or_truncation(self):
        await self.tool('connect', phone=FOLD, route='adb')
        dump = display_listing(display_row())
        for name, output, status in (
            ('exit', dump, 1),
            ('timeout', dump + b'*** DUMP TIMEOUT (display) ***\n', 0),
            ('truncated', dump.partition(b'}, isValid=')[0], 0),
        ):
            with self.subTest(name=name):
                self.display_output, self.display_status = output, status
                self.ctl.fold.adb.shell.reset_mock()
                result = await self.compact()
                self.assertEqual(result.get('refused'), 'phone_adb')
                self.assertFalse(any('uiautomator' in call.args[0] for call in self.ctl.fold.adb.shell.await_args_list))

    async def test_compact_dump_cleans_an_owned_directory_on_early_hup(self):
        await self.tool('connect', phone=FOLD, route='adb')
        script = ('mktemp() { dest=$(command mktemp "$@") || return; kill -HUP "$$"; printf "%s\\n" "$dest"; }; '
                  'mkdir() { command mkdir "$@" || return; kill -HUP "$$"; }; ')

        async def shell(command, **kwargs):
            return await self.run_dump_shell(command, script=script, **kwargs)

        self.ctl.fold.adb.shell.side_effect = shell
        result = await self.compact()
        self.assertEqual(result.get('refused'), 'phone_adb')
        self.assertNotEqual(self.dump_process.returncode, 0)
        self.assertFalse(self.dump_process.stdout)
        self.assertEqual(list(self.ctl.config.state.glob('om-fold-ui.*')), [])

    async def test_compact_dump_reports_cleanup_failure_and_preserves_the_exact_path(self):
        await self.tool('connect', phone=FOLD, route='adb')

        async def shell(command, **kwargs):
            return await self.run_dump_shell(command, script='rm() { return 1; }; ', **kwargs)

        self.ctl.fold.adb.shell.side_effect = shell
        result = await self.compact()
        self.assertNotEqual(self.dump_process.returncode, 0)
        self.assertEqual(result.get('refused'), 'phone_adb')
        self.assertIn('clean up', result['message'])
        self.assertNotIn('Explore', repr(result))
        self.assertEqual(len(list(self.ctl.config.state.glob('om-fold-ui.*/ui.xml'))), 1)

    async def test_compact_reply_is_fenced_after_reconnect_or_replacement(self):
        for reconnect in (True, False):
            with self.subTest(reconnect=reconnect):
                await self.tool('connect', phone=FOLD, route='adb')
                self.hierarchy = HIERARCHY
                writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
                conn = McpConnection(self.ctl, self.actor, SimpleNamespace(check=Mock()), None, writer)
                queued = asyncio.Future()
                send = conn.send

                async def queued_send(message, **scope):
                    queued.set_result(json.loads(message['result']['content'][0]['text']))
                    await send(message, **scope)

                with patch.object(conn, 'send', side_effect=queued_send):
                    async with conn.write_lock:
                        request = asyncio.create_task(conn._request({
                            'id': 2, 'method': 'tools/call',
                            'params': {'name': 'browser_phone',
                                       'arguments': {'phone': FOLD, 'action': 'ui_text', 'format': 'compact'}},
                        }))
                        self.addCleanup(request.cancel)
                        old = await asyncio.wait_for(queued, 2)
                        self.assertIn('Explore', repr(old))
                        if reconnect:
                            self.ctl.fold.adb.generation.return_value = ('fold', 2)
                            await self.tool('connect', phone=FOLD, route='adb')
                        self.hierarchy = HIERARCHY.replace(b'Explore', b'New control')
                        new = await self.compact()
                        self.assertIn('New control', repr(new))
                    await request
                result = json.loads(writer.write.call_args.args[0])['result']
                self.assertEqual(json.loads(result['content'][0]['text']).get('refused'), 'stale_view')
                self.assertNotIn('Explore', repr(result))
                tap = await self.tool('tap', phone=FOLD, x=5, y=4)
                self.assertEqual(json.loads(tap['content'][0]['text'])['refused'], 'stale_view')
        self.assertEqual(self.effects, [])

    async def test_queued_fold_picture_cannot_publish_after_a_new_panel_is_captured(self):
        cover = True

        async def shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            size = (1080, 2520) if command == 'screencap -p -d 1000' else (1968, 2184)
            return PNG[:16] + struct.pack('>II', *size)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        conn = McpConnection(self.ctl, self.actor, SimpleNamespace(check=Mock()), None, writer)
        queued = asyncio.Event()
        send = conn.send

        async def queued_send(message, **scope):
            queued.set()
            await send(message, **scope)

        with patch.object(conn, 'send', side_effect=queued_send):
            async with conn.write_lock:
                request = asyncio.create_task(conn._request({
                    'id': 1, 'method': 'tools/call',
                    'params': {'name': 'browser_phone', 'arguments': {'phone': FOLD, 'action': 'screenshot'}},
                }))
                self.addCleanup(request.cancel)
                await asyncio.wait_for(queued.wait(), 2)
                cover = False
                newer = await self.tool('screenshot', phone=FOLD)
                self.assertIn('1968 x 2184', newer['content'][1]['text'])
            await request
        result = json.loads(writer.write.call_args.args[0])['result']
        self.assertTrue(result['isError'])
        self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'stale_view')

    async def test_tap_queued_while_an_inner_picture_is_unpublished_cannot_aim_at_it(self):
        cover = True
        writes = []

        async def shell(command, *, before_dispatch, **options):
            await adb_admit(before_dispatch, **options)
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(cover)
            if command.startswith('screencap '):
                size = (1080, 2520) if cover else (1968, 2184)
                return PNG[:16] + struct.pack('>II', *size)
            writes.append(command)
            return b''

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        conn = McpConnection(self.ctl, self.actor, SimpleNamespace(check=Mock()), None, writer)

        def picture(ident):
            return conn._request({'id': ident, 'method': 'tools/call', 'params': {
                'name': 'browser_phone', 'arguments': {'phone': FOLD, 'action': 'screenshot'},
            }})

        await picture(1)
        cover = False
        awaiting_write, queued_tap = asyncio.Event(), asyncio.Event()
        send = conn.send
        control = self.ctl.fold.control
        run = control.run_input

        async def watch_write(message, **scope):
            awaiting_write.set()
            await send(message, **scope)

        async def watch_tap(*arguments, **options):
            queued_tap.set()
            return await run(*arguments, **options)

        with patch.object(conn, 'send', side_effect=watch_write):
            async with conn.write_lock:
                pending = asyncio.create_task(picture(2))
                self.addCleanup(pending.cancel)
                await asyncio.wait_for(awaiting_write.wait(), 2)
                await control.lock.acquire()
                with patch.object(control, 'run_input', side_effect=watch_tap):
                    tap = asyncio.create_task(self.tool('tap', phone=FOLD, x=1, y=2))
                    self.addCleanup(tap.cancel)
                    await asyncio.wait_for(queued_tap.wait(), 2)
            try:
                await asyncio.wait_for(pending, 2)
            finally:
                control.lock.release()
        result = json.loads((await tap)['content'][0]['text'])
        self.assertEqual(result.get('refused'), 'stale_view')
        self.assertEqual(writes, [])
        self.assertFalse((await self.tool('tap', phone=FOLD, x=1, y=2))['isError'])
        self.assertEqual(writes, ['input -d 1 tap 1 2'])

    async def test_mcp_advertises_optional_format_and_withholds_queued_text_across_stop(self):
        await self.tool('connect', phone=FOLD, route='adb')
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        peer = SimpleNamespace(check=Mock())
        conn = McpConnection(self.ctl, self.actor, peer, None, writer)
        advertised = await conn._dispatch('tools/list', {}, 1)
        tool = next(tool for tool in advertised['tools'] if tool['name'] == 'browser_phone')
        schema = tool['inputSchema']
        self.assertEqual(schema['properties']['format']['enum'], ['raw', 'compact'])
        self.assertNotIn('format', schema['required'])
        self.assertNotIn('observation_id', schema['properties'])

        queued = asyncio.Future()
        send = conn.send

        async def queued_send(message, **scope):
            queued.set_result(message['result'])
            await send(message, **scope)

        with patch.object(conn, 'send', side_effect=queued_send):
            async with conn.write_lock:
                request = asyncio.create_task(conn._request({
                    'id': 2, 'method': 'tools/call',
                    'params': {'name': 'browser_phone',
                               'arguments': {'phone': FOLD, 'action': 'ui_text', 'format': 'compact'}},
                }))
                self.addCleanup(request.cancel)
                self.assertIn('Explore', (await asyncio.wait_for(queued, 2))['content'][0]['text'])
                self.ctl.fold.owner_change('stop')
                self.ctl.fold.owner_change('resume')
            await request
        result = json.loads(writer.write.call_args.args[0])['result']
        self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'stopped')
        self.assertNotIn('Explore', repr(result))

    async def test_fold_and_dev_phone_keep_separate_leases_and_status(self):
        self.assertFalse((await self.ctl.phone.tool(self.dev_actor, {'action': 'connect', 'phone': 'dev phone'}))['isError'])
        self.assertFalse((await self.tool('connect', phone=FOLD))['isError'])
        status = json.loads((await self.tool('status'))['content'][0]['text'])
        self.assertEqual([entry['phone'] for entry in status['phones']], ['dev phone', 'phone'])
        self.assertEqual(status['phones'][1]['network'], 'Wi-Fi only')
        self.assertEqual(self.ctl.phone.control.lease.session.id, self.dev_actor.id)
        self.assertEqual(self.ctl.fold.control.lease.session.id, self.actor.id)
        self.ctl.control.stop_agents('owner')
        self.assertIsNone(self.ctl.phone.control.lease)
        self.assertIsNone(self.ctl.fold.control.lease)

    async def test_controller_start_creates_missing_private_fold_key_directories(self):
        root = self.ctl.config.state
        config = Config(state=root / 'state', downloads=root / 'downloads', fold=self.ctl.fold.spec)
        ctl = Controller(config, log_fn=lambda message: None)
        ctl.engine.run = AsyncMock()
        ctl.request_clear = Mock()
        ctl.stop()
        self.assertFalse(ctl.fold.adb.home.exists())
        with patch('om_browser_ctl.server.notify'):
            await ctl.run([], signals=False)
        for directory in (ctl.fold.adb.home, ctl.fold.adb.home / '.android'):
            info = directory.stat()
            self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.geteuid(), 0o700))

    async def test_pairing_value_comes_only_from_the_protected_owner_prompt(self):
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        self.assertIs(self.payload['fold_setup'], True)
        request = {'v': 1, 'op': 'auth.deliver', 'request_id': self.payload['request_id'],
                   'kind': 'code', 'value': '12345 23456 345678', 'decision': None, 'update_id': None}
        self.assertFalse((await self.ctl.auth.deliver(request))['ok'])
        request['update_id'] = 42
        self.assertTrue((await self.ctl.auth.deliver(request))['ok'])
        result = await setup
        self.assertFalse(result['isError'])
        self.assertNotIn('345678', repr(result))
        self.ctl.fold.adb.arm.assert_awaited_once_with(23456, pair_port=12345, code='345678')
        self.assertIsNone(self.ctl.fold.control.lease)
        records = [json.loads(line) for line in (self.ctl.config.state / 'journal.jsonl').read_text().splitlines()]
        self.assertEqual([row['detail'] for row in records if row.get('op') == 'phone.setup_ports'],
                         ['phone pairing port 12345, debugging port 23456'])

    async def test_owner_stop_drops_a_late_pairing_reply(self):
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        self.ctl.control.stop_agents('owner')
        response = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                              'request_id': self.payload['request_id'], 'kind': 'code',
                                              'value': '12345 23456 345678', 'decision': None, 'update_id': 42})
        self.assertFalse(response['ok'])
        self.assertIn('phone_interrupted', (await setup)['content'][0]['text'])
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def test_bad_private_reply_identifies_format_before_adb_starts(self):
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': self.payload['request_id'],
                                                'kind': 'code', 'value': '192.0.2.1 code 345678',
                                                'decision': None, 'update_id': 42})
        self.assertTrue(delivered['ok'])
        payload = json.loads((await setup)['content'][0]['text'])
        self.assertEqual((payload['refused'], payload['stage'], payload['reason']),
                         ('phone_pairing', 'protected_reply', 'invalid_format'))
        self.assertNotIn('345678', payload['message'])
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def protected_setup_reply(self, value):
        self.requested.clear()
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': self.payload['request_id'],
                                                'kind': 'code', 'value': value, 'decision': None, 'update_id': 42})
        self.assertTrue(delivered['ok'])
        return await setup

    async def test_pairing_accepts_numbers_copied_from_android(self):
        for text in (
            '100.64.0.52:37121 41993 482915',
            '37121, 41993, 482915',
            'pair 37121 connect 41993 code 482915',
            'Pair 37121, connect 41993, code 482915.',
            '100.64.0.52 37121 41993 482915',
            'Wi-Fi pairing code: 482915\nIPv4: 192.0.2.1:37121\nIP address & Port: 192.0.2.1:41993',
        ):
            with self.subTest(form=text):
                self.ctl.fold.adb.arm.reset_mock()
                self.assertFalse((await self.protected_setup_reply(text))['isError'])
                self.ctl.fold.adb.arm.assert_awaited_once_with(41993, pair_port=37121, code='482915')

    async def test_pairing_dialog_reply_pairs_and_uses_discovery(self):
        self.ctl.fold.adb.arm.return_value = True
        result = await self.protected_setup_reply('192.0.2.1:37121 code 482915')
        self.assertFalse(result['isError'])
        self.ctl.fold.adb.arm.assert_awaited_once_with(None, pair_port=37121, code='482915')
        records = [json.loads(line) for line in (self.ctl.config.state / 'journal.jsonl').read_text().splitlines()]
        discovery = [record for record in records if record.get('op') == 'phone.setup_discovery']
        self.assertEqual([(record['outcome'], record.get('detail')) for record in discovery], [('connected', None)])

    async def test_failed_discovery_asks_for_the_connection_port_once(self):
        self.ctl.fold.adb.arm.side_effect = [False, True]
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        first_id = self.payload['request_id']
        self.requested.clear()
        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': first_id,
                                                'kind': 'code', 'value': '192.0.2.1:37121 code 482915',
                                                'decision': None, 'update_id': 42})
        self.assertTrue(delivered['ok'])
        await asyncio.wait_for(self.requested.wait(), 1)
        self.assertEqual(self.payload['fold_setup'], 'port')
        self.assertNotEqual(self.payload['request_id'], first_id)
        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': self.payload['request_id'],
                                                'kind': 'code', 'value': '41993', 'decision': None, 'update_id': 43})
        self.assertTrue(delivered['ok'])
        self.assertFalse((await setup)['isError'])
        self.assertEqual(self.ctl.fold.adb.arm.await_count, 2)
        self.ctl.fold.adb.arm.assert_awaited_with(41993)

    async def test_bad_replies_name_the_problem_and_journal_only_structure(self):
        cases = (
            ('pair 37121 41993', 'No 6-digit code.', 'numbers=2 digit_lengths=5,5'),
            ('code 482915', 'Found 0 ports, need 1.', 'numbers=1 digit_lengths=6'),
            ('37121 41993 482915 588916', 'Found 2 six-digit numbers, need 1 code.', 'numbers=4 digit_lengths=5,5,6,6'),
            ('37121 41993 482915 54444', 'Found 3 ports, need 2.', 'numbers=4 digit_lengths=5,5,6,5'),
            ('65536 41993 482915', 'A port is outside 1–65535.', 'numbers=3 digit_lengths=5,5,6'),
            ('0 41993 482915', 'A port is outside 1–65535.', 'numbers=3 digit_lengths=1,5,6'),
            ('pair -136 connect 41993 code 482915', 'A port is outside 1–65535.', 'numbers=3 digit_lengths=3,5,6'),
        )
        for text, message, shape in cases:
            with self.subTest(form=text):
                result = await self.protected_setup_reply(text)
                payload = json.loads(result['content'][0]['text'])
                self.assertEqual(payload['stage'], 'protected_reply')
                self.assertEqual(payload['message'], message)
                self.ctl.fold.adb.arm.assert_not_awaited()
                journal = (self.ctl.config.state / 'journal.jsonl').read_text()
                records = [json.loads(line) for line in journal.splitlines()]
                refusals = [record for record in records if record.get('op') == 'phone.setup_reply']
                self.assertEqual(refusals[-1]['detail'], shape)
                for private in ('37121', '41993', '482915', '588916', '54444', '65536', '136'):
                    self.assertNotIn(private, refusals[-1]['detail'])

    async def test_expired_card_reports_the_protected_reply_stage(self):
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        wait = self.ctl.auth.waits[self.payload['request_id']]
        self.ctl.auth.wall = lambda: wait.expires + 1
        self.ctl.auth.expire()
        payload = json.loads((await setup)['content'][0]['text'])
        self.assertEqual((payload['refused'], payload['stage'], payload['reason']),
                         ('phone_pairing', 'protected_reply', 'expired'))
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def test_port_timeout_notifies_the_existing_protected_card(self):
        relay = AsyncMock(wraps=self.ctl.auth.relay.request)
        self.ctl.auth.relay.request = relay
        self.ctl.fold.adb.arm.side_effect = Refused('phone_pairing', 'Fixture timeout', stage='pairing_port',
                                                   reason='target_timeout')
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': self.payload['request_id'],
                                                'kind': 'code', 'value': '12345 23456 345678',
                                                'decision': None, 'update_id': 42})
        self.assertTrue(delivered['ok'])
        self.assertTrue((await setup)['isError'])
        relay.assert_any_await({'v': 1, 'op': 'auth.cancel', 'request_id': self.payload['request_id'],
                                'reason': 'fold_port_timeout'})

    async def test_stop_during_arm_releases_the_lease_without_a_timeout_notice(self):
        started = asyncio.Event()

        async def hold(*args, **kwargs):
            started.set()
            await asyncio.Future()

        self.ctl.fold.adb.arm.side_effect = hold
        self.ctl.auth.report_fold_port_timeout = Mock()
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        self.assertTrue((await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                                    'request_id': self.payload['request_id'], 'kind': 'code',
                                                    'value': '12345 23456 345678', 'decision': None,
                                                    'update_id': 42}))['ok'])
        await started.wait()
        self.ctl.fold.owner_change('stop')
        self.assertIn('phone_interrupted', (await setup)['content'][0]['text'])
        self.assertIsNone(self.ctl.fold.control.lease)
        self.ctl.auth.report_fold_port_timeout.assert_not_called()

    async def test_stop_discards_a_delivered_code_before_its_consumer_resumes(self):
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        wait = self.ctl.auth.waits[self.payload['request_id']]
        response = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                              'request_id': wait.request_id, 'kind': 'code',
                                              'value': '12345 23456 345678', 'decision': None, 'update_id': 42})
        self.assertTrue(response['ok'])
        self.ctl.fold.owner_change('stop')
        self.assertIn('phone_interrupted', (await setup)['content'][0]['text'])
        self.assertIsNone(wait.future)
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def test_stop_discards_a_code_received_before_relay_admission_returns(self):
        async def slow_relay(payload):
            if payload['op'] == 'auth.request':
                self.payload = payload
                self.requested.set()
                await asyncio.Future()
            return {'ok': True}

        self.ctl.auth.relay.request = slow_relay
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        wait = self.ctl.auth.waits[self.payload['request_id']]
        response = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                              'request_id': wait.request_id, 'kind': 'code',
                                              'value': '12345 23456 345678', 'decision': None, 'update_id': 42})
        self.assertTrue(response['ok'])
        self.ctl.fold.owner_change('stop')
        self.assertIn('phone_interrupted', (await setup)['content'][0]['text'])
        self.assertIsNone(wait.future)
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def test_re_pair_uses_the_protected_first_setup_even_with_an_old_pairing_marker(self):
        self.ctl.fold.adb.paired.return_value = True
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD, re_pair=True))
        await self.requested.wait()
        self.assertIs(self.payload['fold_setup'], True)
        response = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                              'request_id': self.payload['request_id'], 'kind': 'code',
                                              'value': '12345 23456 345678', 'decision': None, 'update_id': 42})
        self.assertTrue(response['ok'])
        self.assertFalse((await setup)['isError'])
        self.ctl.fold.adb.arm.assert_awaited_once_with(23456, pair_port=12345, code='345678')

    async def test_failed_relay_receipt_discards_a_delivered_setup_code(self):
        fail = asyncio.Event()

        async def lost_receipt(payload):
            if payload['op'] == 'auth.request':
                self.payload = payload
                self.requested.set()
                await fail.wait()
                raise RelayUnavailable('fixture lost the request receipt')
            return {'ok': True}

        self.ctl.auth.relay.request = lost_receipt
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await self.requested.wait()
        wait = self.ctl.auth.waits[self.payload['request_id']]
        response = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': wait.request_id,
                                               'kind': 'code', 'value': '12345 23456 345678',
                                               'decision': None, 'update_id': 42})
        self.assertTrue(response['ok'])
        fail.set()
        self.assertIn('phone_pairing', (await setup)['content'][0]['text'])
        self.assertIsNone(wait.future)
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def test_takeover_preserves_the_live_vnc_display_but_stop_closes_it(self):
        generation = object()
        self.ctl.fold.route = 'vnc'
        self.ctl.fold.vnc = SimpleNamespace(generation=Mock(return_value=generation), stop=Mock(), input_started=False)
        control = self.ctl.fold.control
        control.takeover('owner')
        self.assertEqual(control.mode, 'owner')
        self.assertIs(self.ctl.fold.generation(), generation)
        self.ctl.fold.vnc.stop.assert_not_called()
        control.stop_agents('owner')
        self.ctl.fold.vnc.stop.assert_called_once()

    async def test_adb_first_and_vnc_fallback_share_the_same_fold_lease(self):
        fold = self.ctl.fold
        desktop = SimpleNamespace(screenshot=AsyncMock(return_value=(b'png', 20, 30)), click=AsyncMock())
        fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(return_value=True),
                                   stop=Mock(), generation=Mock(return_value=('vnc', 1)), desktop=desktop,
                                   screenshot=desktop.screenshot, display_points=lambda points: points)
        first = json.loads((await self.tool('connect', phone=FOLD))['content'][0]['text'])
        self.assertEqual(first['route'], 'adb')
        fold.vnc.connect.assert_not_awaited()
        lease = fold.control.lease
        fold.adb.connect.return_value = False
        second = json.loads((await self.tool('connect', phone=FOLD))['content'][0]['text'])
        self.assertEqual(second['route'], 'vnc')
        self.assertIs(fold.control.lease, lease)
        self.assertGreater(second['epoch'], first['epoch'])
        self.assertTrue((await self.tool('tap', phone=FOLD, x=1, y=2))['isError'])
        self.assertEqual((await self.tool('screenshot', phone=FOLD))['content'][0]['type'], 'image')
        self.assertFalse((await self.tool('tap', phone=FOLD, x=1, y=2))['isError'])
        desktop.click.assert_awaited_once_with(1, 2)
        fold.adb.connect.reset_mock()
        self.assertFalse((await self.tool('connect', phone=FOLD, route='vnc'))['isError'])
        fold.adb.connect.assert_not_awaited()

    async def test_vnc_translates_android_navigation_and_types_over_the_same_desktop(self):
        fold = self.ctl.fold
        desktop = SimpleNamespace(screenshot=AsyncMock(return_value=(b'png', 20, 30)),
                                  key=AsyncMock(), type=AsyncMock())
        fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(return_value=True),
                                   stop=Mock(), generation=Mock(return_value=('vnc', 1)), desktop=desktop,
                                   screenshot=desktop.screenshot, display_points=lambda points: points)
        await self.tool('connect', phone=FOLD, route='vnc')
        await self.tool('screenshot', phone=FOLD, route='vnc')
        for android, vnc in (('KEYCODE_HOME', 'Home'), ('KEYCODE_APP_SWITCH', 'ctrl+shift+Escape'),
                             ('KEYCODE_BACK', 'Escape')):
            with self.subTest(key=android):
                result = await self.tool('key', phone=FOLD, route='vnc', key=android)
                self.assertFalse(result['isError'])
                self.assertEqual(desktop.key.await_args.args, (vnc,))
        typed = await self.tool('type', phone=FOLD, route='vnc', text='x')
        self.assertFalse(typed['isError'])
        self.assertEqual(desktop.type.await_args.args, ('x',))

    async def test_all_routes_unavailable_make_one_fold_owner_advice(self):
        from om_phone_cards import FOLD_ADB_PAIR_PROMPT, FOLD_START_REFERENCE
        self.ctl.fold.adb.connect.return_value = False
        self.ctl.fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(return_value=False),
                                            stop=Mock(), generation=Mock(return_value=None))
        result = await self.tool('connect', phone=FOLD)
        self.assertTrue(result['isError'])
        notice = result['_meta']['ce/phone-start']
        self.assertEqual((notice['reference'], notice['prompt']), (FOLD_START_REFERENCE, FOLD_ADB_PAIR_PROMPT))
        self.assertIsNone(self.ctl.fold.control.lease)

    async def test_disconnected_fold_agent_reply_journals_connection_cause_and_releases_lease(self):
        self.ctl.fold.adb.connect.return_value = False
        self.ctl.fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                                   reason='connection_refused', errno='ECONNREFUSED')
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertTrue(result['isError'])
        self.assertNotIn('_meta', result)
        refusal = json.loads(result['content'][0]['text'])
        self.assertEqual(refusal['reason'], 'pairing_required')
        self.assertIn(f"pairing code from {OWNER_NAME}", refusal['message'])
        journal = self.ctl.journal.tail(1)[0]
        self.assertEqual(journal['outcome'], 'refused:phone_adb')
        self.assertEqual(journal['detail'], 'phase=connect_port reason=connection_refused errno=ECONNREFUSED')
        self.assertIsNone(self.ctl.fold.control.lease)

    async def test_refused_5555_connects_to_the_supplied_fold_port_with_the_stored_key(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.connect.side_effect = [False, True, True]
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=46387)
        self.assertTrue(json.loads(result['content'][0]['text'])['connected'])
        self.assertEqual(adb.connect.await_args_list, [call(), call(port=46387), call()])
        adb.arm.assert_not_awaited()
        self.assertIsNone(self.payload)

    async def test_fold_recovers_through_the_remembered_port_without_a_supplied_port(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.connect.side_effect = [False, True, True]
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertTrue(json.loads(result['content'][0]['text'])['connected'])
        self.assertEqual(adb.connect.await_args_list, [call(), call(port=46387), call()])
        self.assertEqual(adb.remember_debugging_port.await_args_list,
                         [call(46387, before_dispatch=ANY), call(before_dispatch=ANY)])
        adb.switch_to_5555.assert_awaited_once_with(before_dispatch=ANY)
        adb.arm.assert_not_awaited()
        self.assertIsNone(self.payload)

    async def test_fold_tries_the_supplied_port_after_the_remembered_port_fails(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.connect.side_effect = [False, False, True, True]
        stages = Mock()
        stages.attach_mock(adb.connect, 'connect')
        stages.attach_mock(adb.remember_debugging_port, 'remember')
        stages.attach_mock(adb.switch_to_5555, 'switch')
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=38247)
        self.assertTrue(json.loads(result['content'][0]['text'])['connected'])
        self.assertEqual(stages.mock_calls, [call.connect(), call.connect(port=46387), call.connect(port=38247),
                                            call.remember(38247, before_dispatch=ANY), call.switch(before_dispatch=ANY),
                                            call.connect(), call.remember(before_dispatch=ANY)])
        adb.arm.assert_not_awaited()
        self.assertIsNone(self.payload)

    async def test_duplicate_alternate_port_is_tried_once_and_its_fault_is_journaled(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.remembered_debugging_port.return_value = 46387

        async def fail(*, port=5555):
            if port == 5555:
                adb.connect_failure = Refused('phone_adb', 'The phone refused port 5555.',
                                              phase='connect_port', reason='connection_refused')
            else:
                adb.connect_failure = Refused('phone_adb', 'The phone transport closed.', phase='adb_transport',
                                              reason='transport_closed', stderr='ADB connection terminated: read failed')
            return False

        adb.connect.side_effect = fail
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=46387)
        self.assertEqual(json.loads(result['content'][0]['text'])['reason'], 'transport_closed')
        self.assertIn('stderr=ADB connection terminated: read failed', self.ctl.journal.tail(1)[0]['detail'])
        self.assertEqual(adb.connect.await_args_list, [call(), call(port=46387)])
        self.assertNotIn('_meta', result)
        self.assertIsNone(self.ctl.fold.control.lease)
        adb.switch_to_5555.assert_not_awaited()
        adb.arm.assert_not_awaited()

    async def test_working_5555_is_tried_before_the_alternate_pair_check(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = False
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=46387)
        self.assertTrue(json.loads(result['content'][0]['text'])['connected'])
        adb.connect.assert_awaited_once_with()
        adb.remember_debugging_port.assert_awaited_once_with(before_dispatch=ANY)
        adb.switch_to_5555.assert_not_awaited()
        adb.arm.assert_not_awaited()

    async def test_local_socket_refusal_never_dials_a_supplied_port_or_sends_a_card(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect.return_value = False
        adb.connect_failure = Refused('phone_adb', 'The local Tailnet socket refused the connection.',
                                      phase='connect_port', reason='local_connection_refused')
        for fields in ({}, {'debugging_port': 46387}):
            with self.subTest(fields=fields):
                adb.connect.reset_mock()
                result = await self.tool('connect', phone=FOLD, route='adb', **fields)
                self.assertEqual(json.loads(result['content'][0]['text'])['reason'], 'local_connection_refused')
                self.assertNotIn('_meta', result)
                adb.connect.assert_awaited_once_with()
        adb.arm.assert_not_awaited()

    async def test_paired_recovery_needs_a_current_port_and_does_not_ask_the_owner(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect.return_value = False
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        result = await self.tool('connect', phone=FOLD, route='adb')
        refusal = json.loads(result['content'][0]['text'])
        self.assertEqual(refusal['reason'], 'debugging_port_needed')
        self.assertNotIn('_meta', result)
        self.assertIsNone(self.ctl.fold.control.lease)
        self.assertIsNone(self.payload)

    async def test_rejected_stored_key_never_starts_pairing_or_a_card(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.connect.side_effect = [False, Refused('phone_adb', 'The stored key was rejected.',
                                                reason='authentication_failed')]
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=46387)
        self.assertEqual(json.loads(result['content'][0]['text'])['reason'], 'authentication_failed')
        self.assertNotIn('_meta', result)
        self.assertIsNone(self.ctl.fold.control.lease)
        adb.arm.assert_not_awaited()
        self.assertIsNone(self.payload)

    async def test_stale_remembered_tls_refusal_does_not_block_a_distinct_supplied_port(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.', phase='connect_port',
                                      reason='connection_refused')
        rejected = Refused('phone_adb', 'The stored key was rejected.', reason='authentication_failed')
        adb.connect.side_effect = [False, rejected, True, True]
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=38247)
        self.assertTrue(json.loads(result['content'][0]['text'])['connected'])
        self.assertEqual(adb.connect.await_args_list, [call(), call(port=46387), call(port=38247), call()])
        adb.arm.assert_not_awaited()

    async def test_rearm_only_returns_connected_after_5555_is_verified(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.switch_to_5555 = AsyncMock(return_value=True)
        for verified in (False, True):
            with self.subTest(verified=verified):
                adb.connect.reset_mock()
                adb.switch_to_5555.reset_mock()
                adb.connect.side_effect = [False, True, verified]
                result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=46387, rearm_5555=True)
                body = json.loads(result['content'][0]['text'])
                if verified:
                    self.assertTrue(body['connected'])
                else:
                    self.assertEqual(body['reason'], 'rearm_failed')
                    self.assertNotIn('_meta', result)
                self.assertEqual(adb.connect.await_args_list, [call(), call(port=46387), call()])
                adb.switch_to_5555.assert_awaited_once_with(before_dispatch=ANY)
        adb.arm.assert_not_awaited()

    async def test_fallback_options_cannot_supply_a_host_or_a_non_debugging_port(self):
        fold = self.ctl.fold
        for options in ({'debugging_port': 1023}, {'debugging_port': 65536}, {'debugging_port': True},
                        {'debugging_port': 5555}, {'debugging_port': fold.spec.port},
                        {'debugging_port': 46387, 'host': '100.64.0.34'}, {'rearm_5555': True}):
            with self.subTest(options=options):
                result = await self.tool('connect', phone=FOLD, route='adb', **options)
                self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'invalid')
                self.assertNotIn('_meta', result)
        fold.adb.connect.assert_not_awaited()

    async def test_stop_interrupts_the_paired_fallback_without_a_card(self):
        fold = self.ctl.fold
        fold.adb.paired.return_value = True
        fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                           reason='connection_refused')
        entered = asyncio.Event()

        async def connect(*, port=5555):
            if port == 5555:
                return False
            entered.set()
            await asyncio.Future()

        fold.adb.connect.side_effect = connect
        pending = asyncio.create_task(self.tool('connect', phone=FOLD, route='adb', debugging_port=46387))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            fold.owner_change('stop')
            result = await pending
        finally:
            if not pending.done():
                pending.cancel()
        self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'phone_interrupted')
        self.assertNotIn('_meta', result)
        self.assertIsNone(fold.control.lease)
        self.assertIsNone(self.payload)

    async def test_cancelled_rearm_stops_the_alternate_transport_and_releases_lease(self):
        fold = self.ctl.fold
        fold.adb.paired.return_value = True
        fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                           reason='connection_refused')
        fold.adb.connect.side_effect = [False, True]
        switching = asyncio.Event()

        async def switch(*, before_dispatch):
            before_dispatch()
            switching.set()
            await asyncio.Future()

        fold.adb.switch_to_5555 = AsyncMock(side_effect=switch)
        pending = asyncio.create_task(self.tool('connect', phone=FOLD, route='adb',
                                                debugging_port=46387, rearm_5555=True))
        await asyncio.wait_for(switching.wait(), 1)
        stops = fold.adb.stop.call_count
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertGreater(fold.adb.stop.call_count, stops)
        self.assertIsNone(fold.control.lease)

    async def test_cancelling_either_port_read_closes_the_unfinished_adb_transport(self):
        fold, adb = self.ctl.fold, self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.', phase='connect_port',
                                      reason='connection_refused')
        for target in (46387, None):
            with self.subTest(connected_port=target):
                adb.connect.side_effect = [False, True, True]
                waiting = asyncio.Event()

                async def remember(port=None, **fields):
                    if port == target:
                        waiting.set()
                        await asyncio.Future()

                adb.remember_debugging_port.side_effect = remember
                pending = asyncio.create_task(self.tool('connect', phone=FOLD, route='adb', debugging_port=46387))
                try:
                    await asyncio.wait_for(waiting.wait(), 1)
                    stops = adb.stop.call_count
                finally:
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                self.assertGreater(adb.stop.call_count, stops)
                self.assertIsNone(fold.control.lease)

    async def test_port_save_failure_closes_adb_before_vnc_fallback(self):
        fold, adb = self.ctl.fold, self.ctl.fold.adb
        adb.paired.return_value = True
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.', phase='connect_port',
                                      reason='connection_refused')
        connected = False

        async def connect(*, port=5555):
            nonlocal connected
            connected = port == 46387
            return connected

        def stop():
            nonlocal connected
            connected = False

        async def vnc_connect(session, *, before_dispatch):
            self.assertFalse(connected)
            return True

        adb.connect.side_effect = connect
        adb.stop.side_effect = stop
        adb.remember_debugging_port.side_effect = Refused('phone_adb', 'Could not save the phone port.',
                                                          phase='remember_port', reason='debugging_port_store_failed')
        fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(side_effect=vnc_connect),
                                   generation=Mock(return_value=('vnc', 1)))
        result = await self.tool('connect', phone=FOLD)
        self.assertEqual(json.loads(result['content'][0]['text'])['route'], 'vnc')
        adb.switch_to_5555.assert_not_awaited()
        adb.arm.assert_not_awaited()

    async def test_failed_port_property_read_does_not_admit_the_adb_connection(self):
        fold, adb = self.ctl.fold, self.ctl.fold.adb
        transport = FoldAdb(self.ctl.config, fold.spec.address, dial=AsyncMock())
        transport.shell = AsyncMock(side_effect=Refused('phone_adb', 'The phone ADB operation timed out.',
                                                        reason='adb_timeout'))
        adb.remember_debugging_port = transport.remember_debugging_port
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertEqual(json.loads(result['content'][0]['text'])['reason'], 'adb_timeout')
        self.assertEqual(adb.stop.call_count, 2)
        self.assertIsNone(fold.control.lease)

    async def test_rearm_verification_keeps_the_same_attempt_daemon_stderr(self):
        fold, adb = self.ctl.fold, self.ctl.fold.adb
        adb.paired.return_value = True
        attempts = iter((False, True, False))

        async def connect(*, port=5555):
            result = next(attempts)
            if port == 5555 and not result:
                if adb.switch_to_5555.await_count:
                    adb.connect_failure = Refused('phone_adb', 'The phone went offline.', phase='adb_transport',
                                                  reason='transport_closed', stderr='ADB connection terminated: read failed')
                else:
                    adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.', phase='connect_port',
                                                  reason='connection_refused')
            return result

        adb.connect.side_effect = connect
        result = await self.tool('connect', phone=FOLD, route='adb', debugging_port=46387)
        body = json.loads(result['content'][0]['text'])
        self.assertEqual((body['phase'], body['reason'], body['cause']),
                         ('switch_to_5555', 'rearm_failed', 'transport_closed'))
        self.assertIn('stderr=ADB connection terminated: read failed', self.ctl.journal.tail(1)[0]['detail'])

    async def test_vnc_fallback_keeps_failed_rearm_diagnostic_with_either_public_result(self):
        for vnc_ready in (True, False):
            with self.subTest(vnc_ready=vnc_ready):
                fold, adb = self.ctl.fold, self.ctl.fold.adb
                adb.paired.return_value = True
                adb.remembered_debugging_port.return_value = 46387
                attempts = iter((False, True, False))
                adb.switch_to_5555.reset_mock()

                async def connect(*, port=5555):
                    result = next(attempts)
                    if port == 5555 and not result:
                        if adb.switch_to_5555.await_count:
                            adb.connect_failure = Refused('phone_adb', 'The phone transport closed.',
                                                          phase='adb_transport', reason='transport_closed',
                                                          stderr='ADB connection terminated: read failed')
                        else:
                            adb.connect_failure = Refused('phone_adb', 'The phone refused 5555.',
                                                          phase='connect_port', reason='connection_refused')
                    return result

                adb.connect.side_effect = connect
                password_refusal = Refused('phone_password', 'The phone VNC password is unavailable.')
                fold.vnc = SimpleNamespace(reset=AsyncMock(), generation=Mock(return_value=('vnc', 1)),
                                           connect=AsyncMock(return_value=True, side_effect=None if vnc_ready else password_refusal))
                result = await self.tool('connect', phone=FOLD)
                public = json.loads(result['content'][0]['text'])
                expected = 'vnc' if vnc_ready else 'phone_password'
                self.assertEqual(public.get('route', public.get('refused')), expected)
                if not vnc_ready:
                    self.assertEqual(public, password_refusal.payload())
                journal = self.ctl.journal.tail(1)[0]
                self.assertEqual(journal['outcome'], 'ok' if vnc_ready else 'refused:phone_password')
                for phrase in ('phase=switch_to_5555', 'reason=rearm_failed', 'cause=transport_closed',
                               'stderr=ADB connection terminated: read failed'):
                    self.assertIn(phrase, journal['detail'])

    async def test_both_rearm_verification_failures_keep_the_switch_phase_in_the_journal(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.switch_to_5555 = AsyncMock(return_value=True)
        refused = Refused('phone_adb', 'ADB did not connect.', phase='connect_port', reason='connection_refused')
        for final in (False, Refused('phone_adb', 'The ADB socket is unavailable.')):
            with self.subTest(final=final):
                adb.connect_failure = refused
                adb.connect.side_effect = [False, True, final]
                result = await self.tool('connect', phone=FOLD, route='adb',
                                         debugging_port=46387, rearm_5555=True)
                body = json.loads(result['content'][0]['text'])
                self.assertEqual((body['phase'], body['reason']), ('switch_to_5555', 'rearm_failed'))
                detail = self.ctl.journal.tail(1)[0]['detail']
                self.assertIn('phase=switch_to_5555 reason=rearm_failed', detail)
                self.assertIn('cause=', detail)
                self.assertNotIn('_meta', result)

    async def test_raising_vnc_fallback_keeps_the_adb_cause_without_changing_the_reply(self):
        fold = self.ctl.fold
        fold.adb.connect.return_value = False
        fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                          reason='deadline')
        fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(side_effect=Refused(
            'phone_password', 'phone VNC password is not available.')), stop=Mock())
        result = await self.tool('connect', phone=FOLD)
        self.assertEqual(json.loads(result['content'][0]['text']), {
            'refused': 'phone_password', 'message': 'phone VNC password is not available.',
        })
        journal = self.ctl.journal.tail(1)[0]
        self.assertEqual(journal['outcome'], 'refused:phone_password')
        self.assertEqual(journal['detail'], 'phase=connect_port reason=deadline')

    async def test_vnc_cleanup_io_error_keeps_the_adb_cause_and_internal_error_reply(self):
        fold = self.ctl.fold
        fold.adb.connect.return_value = False
        fold.adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                          reason='connection_refused', errno='ECONNREFUSED')
        fold.vnc = SimpleNamespace(reset=AsyncMock(),
                                   connect=AsyncMock(side_effect=OSError(errno.EIO, 'private cleanup fixture')),
                                   stop=Mock())
        with self.assertRaises(McpError) as failure:
            await self.tool('connect', phone=FOLD)
        self.assertEqual(failure.exception.code, -32603)
        self.assertEqual(str(failure.exception), 'Internal error (OSError); nothing more is known about its effect.')
        journal = self.ctl.journal.tail(1)[0]
        self.assertEqual(journal['outcome'], 'failed:internal')
        self.assertEqual(journal['detail'], 'OSError phase=connect_port reason=connection_refused errno=ECONNREFUSED')
        self.assertIsNone(fold.control.lease)

    async def test_route_local_adb_refusal_only_falls_back_for_automatic_connect(self):
        fold = self.ctl.fold
        fold.adb.connect.side_effect = Refused('phone_adb', 'wire version')
        fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(return_value=True),
                                   stop=Mock(), generation=Mock(return_value=('vnc', 1)))
        result = json.loads((await self.tool('connect', phone=FOLD))['content'][0]['text'])
        self.assertEqual(result['route'], 'vnc')
        fold.vnc.connect.assert_awaited_once_with(self.actor, before_dispatch=ANY)
        fold.vnc.connect.reset_mock()
        explicit = await self.tool('connect', phone=FOLD, route='adb')
        self.assertIn('wire version', explicit['content'][0]['text'])
        fold.vnc.connect.assert_not_awaited()

    async def test_setup_adb_uses_five_minute_window_for_port_and_pair_cards(self):
        for paired, expected_mode in ((True, 'port'), (False, True)):
            with self.subTest(paired=paired):
                self.requested.clear()
                self.ctl.fold.adb.paired.return_value = paired
                self.ctl.fold.adb.arm.reset_mock()
                now = 1_790_000_000.0
                self.ctl.auth.wall = lambda: now
                setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
                await self.requested.wait()
                self.assertEqual(self.payload['fold_setup'], expected_mode)
                self.assertEqual(self.payload['expires_in_s'], 300)
                wait = self.ctl.auth.waits[self.payload['request_id']]
                self.assertEqual(wait.expires - wait.created, 300)
                # Still open after 250 s (past the old 120 s timeout).
                now = 1_790_000_250.0
                self.ctl.auth.expire()
                self.assertEqual(wait.state, 'pending')
                value = '41993' if paired else '12345 41993 482915'
                delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                                        'request_id': wait.request_id, 'kind': 'code',
                                                        'value': value, 'decision': None, 'update_id': 77})
                self.assertTrue(delivered['ok'])
                self.assertFalse((await setup)['isError'])

    async def test_connect_adb_uses_upfront_port_hint_and_clears_it(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.switch_to_5555 = AsyncMock(return_value=True)
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.connect.side_effect = [False, True, True]
        accepted = self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993, 'update_id': 91})
        self.assertEqual(accepted, {'ok': True})
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertFalse(result['isError'])
        self.assertEqual(adb.connect.await_args_list[1].kwargs, {'port': 41993})
        self.assertIsNone(self.ctl.fold.take_port_hint())
        journal = (self.ctl.config.state / 'journal.jsonl').read_text()
        self.assertNotIn('41993', journal)
        self.assertNotIn('41993', repr(result))

    async def test_connect_adb_stale_port_hint_fails_closed_to_debugging_port_needed(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        adb.connect.side_effect = [False, False]
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 92}), {'ok': True})
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual((payload['refused'], payload['phase'], payload['reason']),
                         ('phone_adb', 'connect_port', 'debugging_port_needed'))
        self.assertIsNone(self.ctl.fold.take_port_hint())
        self.assertNotIn('41993', repr(result))
        self.assertNotIn('41993', (self.ctl.config.state / 'journal.jsonl').read_text())

    async def test_setup_adb_uses_upfront_port_hint_without_sending_card(self):
        self.ctl.fold.adb.paired.return_value = True
        self.ctl.fold.adb.arm.return_value = True
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 93}), {'ok': True})
        result = await self.tool('setup_adb', phone=FOLD)
        self.assertFalse(result['isError'])
        self.ctl.fold.adb.arm.assert_awaited_once_with(41993)
        self.assertFalse(self.requested.is_set())
        self.assertIsNone(self.ctl.fold.take_port_hint())
        self.assertNotIn('41993', repr(result))
        self.assertNotIn('41993', (self.ctl.config.state / 'journal.jsonl').read_text())

    async def test_setup_adb_stale_port_hint_falls_back_to_normal_port_card(self):
        self.ctl.fold.adb.paired.return_value = True
        stale = Refused('phone_pairing', 'The connection was refused during phone setup.',
                        stage='debugging_port', reason='connection_refused')
        self.ctl.fold.adb.arm.side_effect = [stale, True]
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 94}), {'ok': True})
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await asyncio.wait_for(self.requested.wait(), 1)
        self.assertEqual(self.payload['fold_setup'], 'port')
        self.assertEqual(self.payload['expires_in_s'], 300)
        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                                'request_id': self.payload['request_id'], 'kind': 'code',
                                                'value': '45678', 'decision': None, 'update_id': 95})
        self.assertTrue(delivered['ok'])
        self.assertFalse((await setup)['isError'])
        self.assertEqual([call.args for call in self.ctl.fold.adb.arm.await_args_list], [(41993,), (45678,)])
        journal = (self.ctl.config.state / 'journal.jsonl').read_text()
        self.assertNotIn('41993', journal)
        self.assertNotIn('45678', journal)

    async def test_expired_port_hint_is_ignored_and_invalid_hints_are_refused(self):
        now = 1_790_000_000.0
        self.ctl.auth.wall = lambda: now
        for bad in (
            {'v': 1, 'op': 'fold.port_hint', 'port': 5555, 'update_id': 1},
            {'v': 1, 'op': 'fold.port_hint', 'port': 5900, 'update_id': 2},
            {'v': 1, 'op': 'fold.port_hint', 'port': True, 'update_id': 3},
            {'v': 1, 'op': 'fold.port_hint', 'port': 41993, 'update_id': 4, 'extra': 1},
        ):
            self.assertFalse(self.ctl.deliver_fold_port_hint(bad)['ok'])
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 96}), {'ok': True})
        now += 901.0
        self.assertIsNone(self.ctl.fold.take_port_hint())
        self.ctl.fold.adb.paired.return_value = True
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await asyncio.wait_for(self.requested.wait(), 1)
        self.assertEqual(self.payload['fold_setup'], 'port')
        self.ctl.fold.owner_change('stop')
        await setup
        self.ctl.fold.adb.arm.assert_not_awaited()

    async def test_connect_adb_raises_auth_failed_on_final_remembered_port_after_hint(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        auth_failed = Refused('phone_adb', 'ADB TLS certificate rejected.', phase='connect_port',
                              reason='authentication_failed')
        adb.connect.side_effect = [False, False, auth_failed]
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 97}), {'ok': True})
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual((payload['refused'], payload['reason']), ('phone_adb', 'authentication_failed'))

    async def test_connect_adb_preserves_local_failure_when_hint_is_only_port(self):
        adb = self.ctl.fold.adb
        adb.paired.return_value = True
        local_failure = Refused('phone_adb', 'Local ADB daemon failed.', phase='adb_server',
                                reason='local_connection_refused')
        def connect(*, port=None):
            adb.connect_failure = (Refused('phone_adb', 'Refused.', phase='connect_port', reason='connection_refused')
                                   if port is None else local_failure)
            return False
        adb.connect.side_effect = connect
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 98}), {'ok': True})
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual((payload['phase'], payload['reason']), ('adb_server', 'local_connection_refused'))

    async def test_plain_fold_port_hint_is_relay_only_on_main(self):
        from om_browser_ctl.control import Session
        from om_browser_ctl.server import PLAIN_OPS
        self.assertIn('fold.port_hint', PLAIN_OPS['relay'])
        peer = SimpleNamespace(check=Mock())
        req = {'v': 1, 'op': 'fold.port_hint', 'port': 41993, 'update_id': 99}
        agent_session = Session('s-agent', SimpleNamespace(kind='orca_agent', pid=1, uid=1000, cgroup='agent'))
        refused = await self.ctl.plain(agent_session, peer, req)
        self.assertEqual((refused['ok'], refused['code']), (False, 'not_allowed'))
        relay_session = Session('s-relay', SimpleNamespace(kind='relay', pid=2, uid=1000, cgroup='relay'))
        accepted = await self.ctl.plain(relay_session, peer, req)
        self.assertEqual(accepted, {'ok': True})
        self.assertEqual(self.ctl.fold.take_port_hint(), 41993)

    async def test_setup_adb_refuses_without_card_when_phone_tailscale_does_not_answer(self):
        self.ctl.fold.adb.reachable = AsyncMock(return_value=False)
        for paired in (True, False):
            with self.subTest(paired=paired):
                self.payload = None
                self.requested.clear()
                self.ctl.fold.adb.paired.return_value = paired
                result = await asyncio.wait_for(self.tool('setup_adb', phone=FOLD), 1)
                self.assertTrue(result['isError'])
                body = json.loads(result['content'][0]['text'])
                self.assertEqual((body['refused'], body['reason']), ('phone_pairing', 'tailscale_unreachable'))
                self.assertIn("The phone's Tailscale does not answer", body['message'])
                self.assertIsNone(self.payload)
                self.assertFalse(self.requested.is_set())
                self.assertIsNone(self.ctl.fold.control.lease)

    async def test_connect_refuses_without_start_card_when_phone_tailscale_does_not_answer(self):
        self.ctl.fold.adb.reachable = AsyncMock(return_value=False)
        self.ctl.fold.adb.connect.return_value = False
        self.ctl.fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(return_value=False),
                                            stop=Mock(), generation=Mock(return_value=None))
        for reason in ('target_timeout', 'deadline'):
            self.ctl.fold.adb.connect_failure = Refused(
                'phone_adb', 'phone wireless ADB did not connect.', phase='connect_port', reason=reason,
            )
            for extra in ({}, {'route': 'adb'}, {'route': 'vnc'}):
                with self.subTest(reason=reason, extra=extra):
                    result = await self.tool('connect', phone=FOLD, **extra)
                    self.assertTrue(result['isError'])
                    self.assertNotIn('_meta', result)
                    body = json.loads(result['content'][0]['text'])
                    self.assertEqual(body['reason'], 'tailscale_unreachable')
                    self.assertIn("The phone's Tailscale does not answer", body['message'])
                    self.assertIsNone(self.ctl.fold.control.lease)

    async def test_lost_pairing_clears_paired_state_and_reuses_pairing_route_not_port_card(self):
        adb = self.ctl.fold.adb
        paired_state = {'paired': True}
        adb.paired = Mock(side_effect=lambda: paired_state['paired'])
        adb.forget_pairing = Mock(side_effect=lambda: paired_state.__setitem__('paired', False))
        adb.reachable = AsyncMock(return_value=True)
        adb.remembered_debugging_port.return_value = 46387
        adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                      reason='connection_refused')
        rejected = Refused(
            'phone_adb',
            f"The phone rejected the stored ADB key. A pairing code from {OWNER_NAME} "
            "is needed to pair again. Tell the Director.",
            reason='authentication_failed',
        )
        adb.connect.side_effect = [False, rejected]
        first = await self.tool('connect', phone=FOLD, route='adb')
        first_body = json.loads(first['content'][0]['text'])
        self.assertEqual(first_body['reason'], 'authentication_failed')
        self.assertIn('pair again', first_body['message'].lower())
        adb.forget_pairing.assert_called_once_with()
        self.assertFalse(adb.paired())

        # Second connect sees unpaired -> pairing_required, never debugging_port_needed.
        adb.connect.side_effect = [False]
        second = await self.tool('connect', phone=FOLD, route='adb')
        second_body = json.loads(second['content'][0]['text'])
        self.assertEqual(second_body['reason'], 'pairing_required')

        # setup_adb without re_pair reuses the pairing route (fold_setup=True), never a port card.
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await asyncio.wait_for(self.requested.wait(), 1)
        self.assertIs(self.payload['fold_setup'], True)
        self.ctl.fold.owner_change('stop')
        await setup

    async def test_setup_adb_port_hint_auth_failure_never_asks_for_another_port(self):
        adb = self.ctl.fold.adb
        paired_state = {'paired': True}
        adb.paired = Mock(side_effect=lambda: paired_state['paired'])
        adb.forget_pairing = Mock(side_effect=lambda: paired_state.__setitem__('paired', False))
        adb.reachable = AsyncMock(return_value=True)
        adb.arm.side_effect = Refused(
            'phone_pairing',
            f"The phone rejected the stored ADB key. A pairing code from {OWNER_NAME} "
            "is needed to pair again. Tell the Director.",
            stage='debugging_port', reason='authentication_failed',
        )
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 101}), {'ok': True})
        result = await asyncio.wait_for(self.tool('setup_adb', phone=FOLD), 1)
        self.assertTrue(result['isError'])
        body = json.loads(result['content'][0]['text'])
        self.assertEqual((body['refused'], body['reason']), ('phone_pairing', 'authentication_failed'))
        self.assertIn('pair again', body['message'].lower())
        self.assertIsNone(self.payload)
        self.assertFalse(adb.paired())

    async def test_two_helpers_calling_setup_adb_at_once_send_only_one_request_to_j3w1(self):
        sent_requests = []
        orig_relay = self.ctl.auth.relay.request

        async def counting_relay(payload):
            if payload['op'] == 'auth.request':
                sent_requests.append(payload)
            return await orig_relay(payload)

        self.ctl.auth.relay.request = counting_relay
        self.ctl.fold.adb.paired.return_value = True
        self.ctl.fold.adb.reachable = AsyncMock(return_value=True)
        self.ctl.fold.adb.arm.return_value = True

        first = asyncio.create_task(self.tool('setup_adb', phone=FOLD, session=self.actor))
        await asyncio.wait_for(self.requested.wait(), 1)
        self.assertEqual(len(sent_requests), 1)

        # Second helper (different session) and same helper both see the open request and send nothing.
        other = Session('fold-helper-2', SimpleNamespace(kind='orca_agent'))
        for caller in (other, self.actor):
            second = await asyncio.wait_for(self.tool('setup_adb', phone=FOLD, session=caller), 1)
            self.assertTrue(second['isError'])
            body = json.loads(second['content'][0]['text'])
            self.assertEqual((body['refused'], body['reason']), ('phone_pairing', 'setup_in_progress'))
        self.assertEqual(len(sent_requests), 1)

        delivered = await self.ctl.auth.deliver({'v': 1, 'op': 'auth.deliver',
                                                'request_id': sent_requests[0]['request_id'],
                                                'kind': 'code', 'value': '41993',
                                                'decision': None, 'update_id': 102})
        self.assertTrue(delivered['ok'])
        self.assertFalse((await first)['isError'])

    async def test_fold_adb_screencap_size_mismatch_names_fold_screen_and_both_sizes(self):
        async def shell(command, *, before_dispatch, **options):
            before_dispatch()
            if command == FOLD_DISPLAY_COMMAND:
                return fold_layout(True)
            return PNG[:16] + struct.pack('>II', 1968, 2184)

        self.ctl.fold.adb.shell.side_effect = shell
        await self.tool('connect', phone=FOLD, route='adb')
        picture = await self.tool('screenshot', phone=FOLD)
        self.assertTrue(picture['isError'])
        body = json.loads(picture['content'][0]['text'])
        self.assertEqual((body['refused'], body['reason']), ('stale_view', 'display_changed'))
        self.assertIn('phone screen', body['message'])
        self.assertIn('1968x2184', body['message'])
        self.assertIn('1080x2520', body['message'])

    async def test_hinted_port_auth_failure_ahead_of_stale_remembered_port_clears_pairing(self):
        adb = self.ctl.fold.adb
        paired_state = {'paired': True}
        remembered = {'port': 46387}
        adb.paired = Mock(side_effect=lambda: paired_state['paired'])
        adb.remembered_debugging_port = Mock(side_effect=lambda: remembered['port'])

        def forget():
            paired_state['paired'] = False
            remembered['port'] = None

        adb.forget_pairing = Mock(side_effect=forget)
        adb.reachable = AsyncMock(return_value=True)
        rejected = Refused(
            'phone_adb',
            f"The phone rejected the stored ADB key. A pairing code from {OWNER_NAME} "
            "is needed to pair again. Tell the Director.",
            reason='authentication_failed',
        )

        async def connect(*, port=None):
            if port == 41993:
                raise rejected
            adb.connect_failure = Refused('phone_adb', 'ADB did not connect.', phase='connect_port',
                                          reason='connection_refused')
            return False

        adb.connect.side_effect = connect
        self.assertEqual(self.ctl.deliver_fold_port_hint({'v': 1, 'op': 'fold.port_hint', 'port': 41993,
                                                          'update_id': 103}), {'ok': True})
        result = await self.tool('connect', phone=FOLD, route='adb')
        self.assertTrue(result['isError'])
        body = json.loads(result['content'][0]['text'])
        self.assertEqual((body['refused'], body['reason']), ('phone_adb', 'authentication_failed'))
        self.assertIn('pair again', body['message'].lower())
        adb.forget_pairing.assert_called_once_with()
        self.assertFalse(adb.paired())
        self.assertIs(adb.connect_failure, rejected)

        # Next setup_adb reuses the pairing route rather than asking for a port.
        setup = asyncio.create_task(self.tool('setup_adb', phone=FOLD))
        await asyncio.wait_for(self.requested.wait(), 1)
        self.assertIs(self.payload['fold_setup'], True)
        self.ctl.fold.owner_change('stop')
        await setup

    async def test_connect_route_tailscale_unreachable_applies_to_non_ui_mcp_and_drops_stale_adb_detail(self):
        self.ctl.fold.adb.reachable = AsyncMock(return_value=False)
        self.ctl.fold.adb.connect.return_value = False
        self.ctl.fold.adb.connect_failure = Refused(
            'phone_adb', 'phone wireless ADB did not connect.', phase='connect_port', reason='connection_refused',
        )
        self.ctl.fold.vnc = SimpleNamespace(reset=AsyncMock(), connect=AsyncMock(return_value=False),
                                            stop=Mock(), generation=Mock(return_value=None))
        owner = Session('owner-mcp', SimpleNamespace(kind='owner'))
        vnc_res = await self.tool('connect', phone=FOLD, route='vnc', session=owner)
        self.assertTrue(vnc_res['isError'])
        vnc_body = json.loads(vnc_res['content'][0]['text'])
        self.assertEqual((vnc_body['refused'], vnc_body['reason']), ('phone_display', 'tailscale_unreachable'))

        auto_res = await self.tool('connect', phone=FOLD, session=owner)
        self.assertTrue(auto_res['isError'])
        auto_body = json.loads(auto_res['content'][0]['text'])
        self.assertEqual((auto_body['refused'], auto_body['reason']), ('phone_adb', 'tailscale_unreachable'))
        journal = self.ctl.journal.tail(1)[0]
        self.assertEqual(journal['detail'], 'phase=tailscale_ping reason=tailscale_unreachable')


if __name__ == '__main__':
    unittest.main()
