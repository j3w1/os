"""The private UI's facade over the controller (om_browser_ctl.facade) and the controller's listener routing, mocked:
a real Controller with the controller tests' fake engine and fake relay, a fake vault broker behind CE's own broker
client (om_pm_api.call -> om_secrets.exchange), and, end to end, the real UI (om_browser_ui.serve) on a
Unix socket in a temporary folder, driven with Tailscale's headers, a session and a fake TigerVNC.

What must hold: Take control, Resume agent and Stop agents are the owner's control.* operations, journaled as
owner_ui; owner_has_control is true only in the modes in which no agent can send input, and costs one attribute
read; events reach the UI as type words only; files are regular files directly in the downloads folder, an upload
never overwrites anything and one that ends early is never kept; a private code reaches its wait once, through every
AuthWaits check, and the Telegram prompt is withdrawn; pm.* requests go to the broker from the controller with the
production alias, on behalf of owner_ui (PES #149), which the UI can never set itself. No value (a code, a password) appears in a log line, the journal, an event, the status or an
exception's text. Nothing of this machine is read or changed: sockets, folders and settings are in the test folder.
"""
import asyncio
import base64
import builtins
import contextlib
import errno
import hashlib
import io
import json
import logging
import os
import pathlib
import re
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT
import om_pm_api
import om_secrets
import om_ws
import om_browser_ui
from om_browser_ctl import facade as F, server
from om_browser_ctl.control import Control, Refused, Session, iso
from om_browser_ui import rfb, server as ui_server, web
from test_browser_controller import FakeDesktop, FakeRelay, Harness, P, fast_engine, refusal
import test_browser_ui as U
from test_browser_ui import (ACCOUNT_ID, ENTRY_NEW, ENTRY_OLD, HOST, ORIGIN, OWNER_NODE, PEER, PROPOSAL_ID,
                             SETTINGS, FakeVNC, LogCapture, Viewer, fb_request, key_event, read_response, request_bytes)


class WorkboardAnswersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=pathlib.Path('/unused')), broker=None)
        self.facade = F.UiFacade(ctl)

    async def test_answers_use_one_fixed_request_and_preserve_whole_rows(self):
        from om_owner_requests import SOCKET

        row = {'title': None, 'answer': 'Exact heading\n  <draft> 看\t\n', 'answered_at': 1_795_764_600,
               'state': 'unknown', 'delivery_status': 'unknown', 'overdue': True, 'card_proof': 'a' * 64}
        legacy = {key: value for key, value in row.items() if key != 'card_proof'}
        answers = {'answers': [row, legacy], 'coverage': 'partial', 'omitted_answers': 2}
        with patch('om_telegram_relay.exchange', return_value={'ok': True, 'answers': answers}) as exchange:
            self.assertEqual(await self.facade.om_answers(), answers)
        exchange.assert_called_once_with(SOCKET, {'v': 1, 'op': 'board.read', 'part': 'answers'})
        row['card_proof'] = 'b' * 64 + '\n'
        with patch('om_telegram_relay.exchange', return_value={'ok': True, 'answers': answers}):
            with self.assertRaises(Refused):
                await self.facade.om_answers()

    async def test_answers_refuse_socket_and_invalid_replies_with_fixed_text(self):
        failure = 'Private fixture in the underlying failure'
        unexpected = {'answers': [{'answer': failure, 'private': failure}], 'coverage': 'complete', 'omitted_answers': 0}
        for reply in (OSError(failure), ValueError(failure), {'ok': False, 'message': failure}, {'ok': True},
                      {'ok': True, 'answers': unexpected},
                      {'ok': True, 'answers': {'answers': [], 'coverage': 'unavailable',
                                               'omitted_answers': 0, 'reason': failure}}):
            with self.subTest(kind=type(reply).__name__), patch('om_telegram_relay.exchange', side_effect=[reply]):
                with self.assertRaises(Refused) as caught:
                    await self.facade.om_answers()
                self.assertEqual(caught.exception.payload(), {
                    'refused': 'unavailable', 'message': 'Stored Workboard answers are unavailable.',
                })
                self.assertIsNone(caught.exception.__context__)


class ActivityGateTests(unittest.IsolatedAsyncioTestCase):
    """PoD#1: stale viewer status cannot bypass the authoritative gate; confirmed input is the existing takeover."""

    async def test_each_activity_and_first_gesture_gate_without_mutating_control(self):
        for kind in ('lease', 'grant', 'credential_flow', 'transfer', 'input_busy', 'input_9s', 'input_11s', 'none'):
            for action in ('takeover', 'confirmed', 'input', 'input_confirmed', 'stop'):
                with self.subTest(activity=kind, action=action), tempfile.TemporaryDirectory() as tmp:
                    now = [1000.0]
                    control = Control(pathlib.Path(tmp) / 'epoch.json', clock=lambda: now[0], wall=lambda: now[0])
                    session = Session('s1', P('orca_agent'), 'raw term_private',
                                      identity={'role': 'Analyst', 'task': 'Order list'})
                    ctl = types.SimpleNamespace(control=control, config=types.SimpleNamespace(downloads=pathlib.Path(tmp)),
                                                broker=None, journal=lambda **record: None)
                    facade = F.UiFacade(ctl)
                    viewer = await facade.viewer_open()
                    await facade.viewer_report(viewer, 'hello', True, True)
                    finish, started = asyncio.Event(), asyncio.Event()
                    running = pending = None
                    if kind == 'lease':
                        control.acquire(session, 'inspect orders')
                    elif kind == 'grant':
                        control.grant(session, 'inspect orders')
                    elif kind == 'credential_flow':
                        control.begin_flow(session, 'T1', 'sign in')
                    elif kind == 'transfer':
                        control.acquire(session, 'download reports')
                        control.transfer('g1', 'in_progress')
                        control.release(session)
                    elif kind in ('input_busy', 'input_9s', 'input_11s'):
                        async def input_call():
                            started.set()
                            await finish.wait()
                        running = asyncio.create_task(control.run_input(session, 'inspect orders', input_call))
                        await asyncio.wait_for(started.wait(), 1)
                        if kind != 'input_busy':
                            finish.set()
                            await asyncio.wait_for(running, 1)
                            control.release(session)
                            now[0] += 9 if kind == 'input_9s' else 11
                    active = kind not in ('none', 'input_11s')
                    before = (control.mode, control.epoch, control.lease, control.flow, control.owner_held)
                    try:
                        if active and action in ('takeover', 'input'):
                            with self.assertRaises(Refused) as refused:
                                if action == 'takeover':
                                    await asyncio.wait_for(facade.takeover(), 1)
                                else:
                                    await asyncio.wait_for(facade.viewer_report(viewer, 'input', True, True), 1)
                            self.assertEqual(refused.exception.code, 'agent_active')
                            self.assertEqual((control.mode, control.epoch, control.lease, control.flow,
                                              control.owner_held), before)
                            self.assertFalse(await facade.owner_has_control())
                        else:
                            if action == 'stop':
                                await facade.stop_agents()
                                self.assertEqual(control.mode, 'stopped')
                            elif action in ('input', 'input_confirmed'):
                                # Simulate the input ending once its already-synchronous takeover has revoked it.
                                pending = asyncio.create_task(facade.viewer_report(viewer, action, True, True))
                                await asyncio.sleep(0)
                                self.assertEqual(control.mode, 'owner')
                                finish.set()
                                await asyncio.wait_for(pending, 1)
                            else:
                                call = facade.takeover(confirm=action == 'confirmed')
                                with self.assertRaises(StopIteration):
                                    call.send(None)      # gate and takeover finish without a suspension
                                self.assertEqual(control.mode, 'owner')
                            self.assertIsNone(control.lease)
                            self.assertIsNone(control.flow)
                    finally:
                        finish.set()
                        if pending is not None:
                            await asyncio.wait_for(pending, 1)
                        if running is not None:
                            await asyncio.wait_for(running, 1)

CODE = '602214-FACADE-CODE'
PASSWORD = 'S3NT1NEL-facade-pw-é'
#: What every leak check searches for. JSON (the journal, status, events, state files, the UI's answers) writes the
#: password's é as \u00e9, so PASSWORD itself is never found there: its ASCII stem, which JSON never escapes, is.
VALUES = (CODE, PASSWORD[:-1], base64.b64encode(PASSWORD.encode()).decode())
ACCOUNT = '/personal/example/demo/'
TREE = {'source': {'environment': 'prod'}, 'fetched_at': '2026-10-14T10:00:00Z', 'complete': True,
        'partial_reasons': [], 'unresolved_writes': [],
        'accounts': [{'path': ACCOUNT, 'status': 'ok', 'has_password': True, 'has_totp': False,
                      'versions': {'ACCOUNT': 1, 'PASSWORD': 3}}]}
WRITTEN = {'action': 'set', 'account': ACCOUNT, 'verified': True, 'values_emitted': False, 'version': 4}


def b64(text):
    return base64.b64encode(text.encode()).decode()


class FakeBroker:
    """The root vault broker as CE's client meets it: om_secrets.exchange(payload bytes) -> the answer's bytes."""

    def __init__(self):
        self.requests = []
        self.on_loop = []                   # whether each request was made on the event loop's thread
        self.answers = {'pm.tree': {'ok': True, 'result': TREE}, 'pm.get': {'ok': True, 'result': {'value': PASSWORD}},
                        'pm.write': {'ok': True, 'result': WRITTEN}}

    def exchange(self, payload):
        request = json.loads(payload)
        if request == {'operation': 'pm.cert_window', 'state': 'reset', 'on_behalf': 'controller'}:
            return json.dumps({'ok': True, 'result': {'state': 'reset'}}).encode()
        self.requests.append(request)
        self.on_loop.append(threading.current_thread() is threading.main_thread())
        answer = self.answers.get(request.get('operation'), {'ok': False})
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, bytes):           # the raw answer: empty, cut short
            return answer
        return json.dumps(answer).encode()


async def chunks_of(*parts, gate=None, fail=None):
    """An upload body as the UI streams it; `gate` holds the second chunk back, `fail` ends it with an error."""
    for i, part in enumerate(parts):
        if gate is not None and i == 1:
            await gate.wait()
        yield part
    if fail is not None:
        raise fail


def listing(folder):
    """The downloads folder's names, without the controller's own staging folder."""
    return sorted(n for n in os.listdir(folder) if n != '.ce-uploads')


def listener(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(path))
    s.listen(16)
    s.setblocking(False)
    return s


def free_fds(count, start=600):
    """`count` consecutive descriptor numbers nothing in this process uses."""
    def used(fd):
        try:
            os.fstat(fd)
            return True
        except OSError:
            return False
    n = start
    while any(used(n + i) for i in range(count)):
        n += count
    return n


class UiHarness(Harness):
    """The controller tests' harness, started with named listeners as systemd passes them."""

    async def start_named(self, named, **run):
        self.relay = FakeRelay()
        # A fake display, as in the controller tests: nothing here runs xclip or xdotool on this machine's display.
        from om_browser_ctl.broker import Broker
        default_broker_call = Broker()._call
        def window_barrier(request):
            if request == {'operation': 'pm.cert_window', 'state': 'reset', 'on_behalf': 'controller'}:
                return {'state': 'reset'}
            return default_broker_call(request)
        self.ctl = server.Controller(self.config, peer_factory=self.peer, relay=self.relay, log_fn=self.logs.append,
                                     desktop=FakeDesktop(), broker=Broker(window_barrier))
        self.task = asyncio.get_running_loop().create_task(self.ctl.run(named, signals=False, **run))
        await self.until(lambda: self.ctl.engine.state == 'connected' and self.ctl.engine_tools)
        return self.ctl

    def journal(self):
        try:
            return [json.loads(line) for line in (self.config.state / 'journal.jsonl').read_text().splitlines()]
        except FileNotFoundError:
            return []


class Base(unittest.IsolatedAsyncioTestCase):
    """A running controller (fake engine and relay), the fake broker behind CE's broker client, and the facade."""

    loaders = {'T1': 'L1', 'T2': 'L2'}

    async def asyncSetUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(fast_engine())
        self.broker = FakeBroker()
        self.stack.enter_context(patch.object(om_secrets, 'exchange', self.broker.exchange))
        self.h = UiHarness(loaders=self.loaders)
        self.ctl = await self.h.start()
        self.f = F.UiFacade(self.ctl)

    async def asyncTearDown(self):
        try:
            self.assert_no_value()
        finally:
            await self.h.stop()
            self.stack.close()

    def assert_no_value(self, *more):
        seen = ['\n'.join(self.h.logs), json.dumps(self.h.journal()), json.dumps(self.ctl.status()),
                json.dumps(list(self.ctl.control.events.items)), json.dumps(self.h.relay.requests), *more]
        for path in self.h.config.state.rglob('*'):
            if path.is_file():
                seen.append(path.read_text(errors='replace'))
        for text in seen:
            for value in VALUES:
                self.assertNotIn(value, text)

    def ops(self, prefix=''):
        return [(e['op'], e.get('principal'), e.get('outcome')) for e in self.h.journal() if e.get('op', '').startswith(prefix)]

    async def refused(self, coro) -> Refused:
        with self.assertRaises(Refused) as r:
            await coro
        for value in VALUES:
            self.assertNotIn(value, str(r.exception) + repr(r.exception))
        # Raised outside any except block: no earlier error (which may hold a request) rides along as a context.
        self.assertIsNone(r.exception.__context__)
        self.assertIsNone(r.exception.__cause__)
        return r.exception


# ======================================================================================================
# Control
# ======================================================================================================

class ControlTests(Base):
    async def test_focus_or_a_first_gesture_cannot_cancel_the_owners_bound_resume_answer(self):
        control = self.ctl.control
        await self.f.takeover()
        await self.f.hold_control(True)
        agent = await self.h.agent('orca_agent', tab=False, look=False)
        asked = json.loads((await agent.tool('browser_request_control', {'purpose': 'open orders'}))['content'][0]['text'])
        inflight = asyncio.get_running_loop().create_future()
        self.ctl.owner_fill.inflight.add(inflight)
        inflight.add_done_callback(self.ctl.owner_fill.inflight.discard)
        answering = asyncio.create_task(self.f.answer_request(asked['request_id'], 'let'))
        await self.h.until(lambda: control.resuming is not None)
        token = control.resuming
        viewer = await self.f.viewer_open()
        await self.f.viewer_report(viewer, 'focus', True, True)
        self.assertIs(control.resuming, token)
        with self.assertRaises(Refused) as refused:
            await self.f.viewer_report(viewer, 'input', True, True)
        self.assertEqual(refused.exception.code, 'control_changed')
        self.assertIs(control.resuming, token)
        inflight.set_result(None)
        await answering
        self.assertEqual(control.mode, 'agents')
        self.assertEqual(control.lease.purpose, 'open orders')

    async def test_the_controls_are_the_owners_operations_journaled_as_owner_ui(self):
        agent = await self.h.agent('orca_agent')
        self.assertFalse(await self.f.owner_has_control())
        epoch = self.ctl.control.epoch
        taken = await self.f.takeover(confirm=True)
        self.assertEqual((taken['mode'], taken['mode_by'], taken['epoch']), ('owner', 'owner_ui', epoch + 1))
        self.assertIn('not undone', taken['note'])
        self.assertIsNone(taken['lease'], 'the agent\'s lease was revoked')
        self.assertTrue(await self.f.owner_has_control())
        self.assertEqual(refusal(await agent.tool('browser_navigate', {'url': 'https://example.com/'})), 'owner_control')
        stopped = await self.f.stop_agents()
        self.assertEqual((stopped['mode'], stopped['mode_by']), ('stopped', 'owner_ui'))
        self.assertTrue(await self.f.owner_has_control(), 'after Stop agents the owner holds the input')
        self.assertEqual(refusal(await agent.tool('browser_snapshot')), 'stopped')
        resumed = await self.f.resume()
        self.assertEqual((resumed['mode'], resumed['mode_by']), ('agents', 'owner_ui'))
        self.assertFalse(await self.f.owner_has_control())
        # The owner's terminal takes over through control.sock: the same workspace, journaled apart.
        owner = await self.h.client('owner')
        self.assertTrue((await owner.call({'v': 1, 'op': 'control.takeover'}))['ok'])
        self.assertTrue(await self.f.owner_has_control())
        self.assertEqual(self.ops('control.'), [('control.takeover', 'owner_ui', 'ok'),
                                                ('control.stop_agents', 'owner_ui', 'ok'),
                                                ('control.resume', 'owner_ui', 'ok'),
                                                ('control.takeover', 'owner', 'ok')])
        self.assertTrue(self.ctl.control.mode_by.startswith('owner pid '))

    async def test_resume_ends_the_owners_input_at_once_and_waits_for_the_panels_fill_in_progress(self):
        # The viewer forwards nothing more from the moment Resume is pressed (and the panel fills nothing more), and
        # agents get control only once the engine has finished the panel's fill.
        await self.f.takeover()
        filling = asyncio.get_running_loop().create_future()      # page.fill_secret, as the engine still does it
        self.ctl.owner_fill.inflight.add(filling)
        filling.add_done_callback(self.ctl.owner_fill.inflight.discard)
        resume = asyncio.ensure_future(self.f.resume())
        await asyncio.sleep(0.2)
        self.assertFalse(resume.done())
        self.assertFalse(await self.f.owner_has_control(), 'the RFB proxy drops the owner\'s input now')
        self.assertEqual(self.ctl.control.mode, 'owner')
        self.assertEqual(self.h.calls('page.clear_passwords'), [], 'nothing is emptied while a value is going in')
        filling.set_result({'filled': True})
        resumed = await asyncio.wait_for(resume, 5)
        self.assertFalse(self.h.calls('page.clear_passwords'), 'page fields are preserved')
        self.assertEqual((resumed['mode'], resumed['mode_by']), ('agents', 'owner_ui'))
        self.assertEqual(self.ops('control.'), [('control.takeover', 'owner_ui', 'ok'), ('control.resume', 'owner_ui', 'ok')])

    async def test_owner_has_control_is_one_attribute_read(self):
        # No tick, no status, no lock, no wait: the RFB proxy asks it for every input message.
        with patch.object(self.ctl.control, 'tick', side_effect=AssertionError('ticked')), \
                patch.object(self.ctl, 'status', side_effect=AssertionError('read the status')):
            for mode, expected in (('agents', False), ('owner', True), ('stopped', True)):
                self.ctl.control.mode = mode
                call = self.f.owner_has_control()
                with self.assertRaises(StopIteration) as done:
                    call.send(None)             # it finishes without ever suspending
                self.assertIs(done.exception.value, expected, mode)
            started = time.perf_counter()
            for _ in range(20000):
                with contextlib.suppress(StopIteration):
                    self.f.owner_has_control().send(None)
            self.assertLess(time.perf_counter() - started, 1.0)
        self.ctl.control.mode = 'agents'

    async def test_status_is_the_controllers_as_the_owner_sees_it(self):
        status = await self.f.status()
        self.assertEqual(set(status), set(self.ctl.status()))
        self.assertNotIn('you', status, 'the UI is no session of the controller')
        self.assertEqual(status['control']['mode'], 'agents')
        self.assertEqual(status['engine']['state'], 'connected')
        for key in ('epoch', 'lease', 'mode_since', 'mode_by', 'credential_flow'):
            self.assertIn(key, status['control'])
        for key in ('backend', 'detail'):
            self.assertIn(key, status['key_store'])
        self.assertEqual(set(status['downloads']), {'folder', 'tracked', 'in_progress'})


class EventTests(Base):
    async def test_events_are_type_words_once_per_batch_and_never_their_content(self):
        events = self.f.subscribe()
        first = asyncio.ensure_future(events.__anext__())
        await asyncio.sleep(0.05)
        self.assertFalse(first.done(), 'events from before the subscription are not replayed')
        log = self.ctl.control.events
        log.add('auth', {'change': 'pending', 'request_id': 'r1', 'value': CODE})
        log.add('lease', {'change': 'acquired', 'purpose': PASSWORD})
        log.add('control', {'change': 'epoch', 'reason': 'takeover'})
        log.add('download', {'guid': 'g1', 'suggested_filename': 'statement.pdf'})
        log.add('auth', {'change': 'delivered'})
        log.add('Not A Word ' + CODE, {})
        got = [await asyncio.wait_for(first, 5)] + [await asyncio.wait_for(events.__anext__(), 5) for _ in range(3)]
        self.assertEqual(got, [{'type': 'auth'}, {'type': 'control'}, {'type': 'download'}, {'type': 'changed'}])
        quiet = asyncio.ensure_future(events.__anext__())
        await asyncio.sleep(0.05)
        self.assertFalse(quiet.done(), 'each type once per batch')
        # The real changes: a takeover is a control event; a wait registered is an auth event.
        await self.f.takeover()
        self.assertEqual(await asyncio.wait_for(quiet, 5), {'type': 'control'})
        await self.f.resume()
        self.assertEqual(await asyncio.wait_for(events.__anext__(), 5), {'type': 'control'})
        await self.ctl.auth.register(kind='code', account='a', task_label='t', service_label='s', account_label='a',
                                     session=Session('s-flow', P('orca_agent')), target_id='T1', loader_id='L1')
        self.assertEqual(await asyncio.wait_for(events.__anext__(), 5), {'type': 'auth'})
        self.ctl._engine_event('event.download', {'guid': 'g2', 'state': 'in_progress', 'suggested_filename': 'x.zip'})
        self.assertEqual(await asyncio.wait_for(events.__anext__(), 5), {'type': 'download'})
        await events.aclose()
        log.items.clear()                       # the values this test put in the log itself

    def test_event_types(self):
        for kind, expected in (('control', 'control'), ('lease', 'control'), ('auth', 'auth'), ('engine', 'engine'),
                               ('download', 'download'), ('Bad', 'changed'),
                               (None, 'changed'), ('x' * 49, 'changed')):
            self.assertEqual(F.event_type({'seq': 1, 'kind': kind}), expected, kind)
        # AuthWaits logs a wait's change as kind `auth`, the wait's own kind as wait_kind (F1).
        self.assertEqual(F.event_type({'seq': 1, 'kind': 'auth', 'change': 'pending', 'request_id': 'r1',
                                       'wait_kind': 'code'}), 'auth')


# ======================================================================================================
# Files
# ======================================================================================================

class UploadVisibilityTests(Base):
    async def test_moved_unfinished_upload_is_hidden_and_replacement_is_preserved(self):
        d = self.h.config.downloads
        (d / 'contested.pdf').write_bytes(b'ours')
        os.setxattr(d / 'contested.pdf', 'user.ce_fixture_upload', b'1')
        (d / 'contested.pdf').rename(d / 'moved.pdf')
        (d / 'contested.pdf').write_bytes(b'replacement')
        restarted = F.UiFacade(self.ctl)
        self.assertEqual((d / 'contested.pdf').read_bytes(), b'replacement')
        self.assertEqual((d / 'moved.pdf').read_bytes(), b'ours')
        self.assertIsNone(await restarted.download_path('moved.pdf'))

    async def test_unfinished_upload_is_hidden_until_the_marker_is_removed(self):
        from om_browser_ctl import files

        d = self.h.config.downloads
        (d / 'recover.pdf').write_bytes(b'ours')
        os.setxattr(d / 'recover.pdf', 'user.ce_fixture_upload', b'1')
        self.assertEqual(await self.f.downloads(), [])
        with self.assertRaises(Refused) as check:
            files.verify_download(self.h.config, str(d / 'recover.pdf'))
        self.assertEqual(check.exception.code, 'download_unfinished')
        config = self.h.config
        path = d / 'recover.pdf'
        staging = config.uploads / 'session-test'
        admissions = (
            lambda: os.close(files.open_upload(config, 'orca_agent', str(path))),
            lambda: files.stage_uploads(config, 'orca_agent', staging, [str(path)]),
            lambda: files.stage_file_urls(config, staging, path.as_uri()),
        )
        for admit in admissions:
            with self.assertRaises(Refused):
                admit()

        os.removexattr(path, 'user.ce_fixture_upload')
        restarted = F.UiFacade(self.ctl)
        self.assertEqual(files.verify_download(self.h.config, str(d / 'recover.pdf'))['size'], 4)
        for admit in admissions:
            admit()
        os.setxattr(path, 'user.ce_fixture_upload', b'1')
        path.rename(d / 'replaced.pdf')
        (d / 'recover.pdf').write_bytes(b'foreign')
        self.assertIsNone(await restarted.download_path('replaced.pdf'))


class FileTests(Base):
    def folder(self):
        return self.h.config.downloads

    async def test_downloads_are_regular_files_directly_in_the_folder(self):
        d = self.folder()
        (d / 'report.pdf').write_bytes(b'12345')
        (d / 'Unconfirmed 81.crdownload').write_bytes(b'xx')
        (d / '.org.chromium.Chromium.Ab12').write_bytes(b'temporary')
        (d / 'sub').mkdir()
        (d / 'sub' / 'inner.txt').write_text('x')
        outside = self.h.d / 'outside.txt'
        outside.write_text('outside')
        (d / 'link.txt').symlink_to(outside)
        os.mkfifo(d / 'pipe')
        (d / '.ce-uploads').mkdir(exist_ok=True)
        (d / 'big.iso.part').write_bytes(b'left by an upload the controller did not finish')
        rows = await self.f.downloads()
        self.assertEqual({r['name']: r['state'] for r in rows}, {'report.pdf': 'complete',
                                                                 'Unconfirmed 81.crdownload': 'in_progress',
                                                                 'big.iso.part': 'partial'})
        report = next(r for r in rows if r['name'] == 'report.pdf')
        self.assertEqual((report['size'], set(report)), (5, {'name', 'size', 'state', 'completed_at'}))
        self.assertTrue(report['completed_at'].startswith('20'))
        self.assertEqual(await self.f.download_path('report.pdf'), str(d / 'report.pdf'))
        for name in ('link.txt', 'pipe', 'sub', 'sub/inner.txt', '../report.pdf', '.org.chromium.Chromium.Ab12',
                     'Unconfirmed 81.crdownload', 'big.iso.part', 'absent', '', '.', '..', 'a\x00b', 'x\ny',
                     '.ce-uploads', None, 7):
            with self.subTest(name=name):
                self.assertIsNone(await self.f.download_path(name))
        self.assertEqual(self.ops('ui.download'), [('ui.download', 'owner_ui', 'ok')])

    async def test_a_missing_or_linked_downloads_folder_is_refused(self):
        d = self.folder()
        moved = d.with_name('moved')
        d.rename(moved)
        try:
            self.assertEqual((await self.refused(self.f.downloads())).code, 'unavailable')
            d.symlink_to(moved)
            self.assertEqual((await self.refused(self.f.downloads())).code, 'unavailable')
            self.assertEqual((await self.refused(self.f.accept_upload('a.txt', chunks_of(b'x'), 1))).code, 'unavailable')
            self.assertIsNone(await self.f.download_path('a.txt'))
            self.assertEqual(listing(moved), [])
        finally:
            d.unlink(missing_ok=True)
            moved.rename(d)

    async def test_an_upload_streams_into_a_part_file_off_the_loop_and_is_renamed_when_complete(self):
        d = self.folder()
        gate = asyncio.Event()
        data = [os.urandom(1000), os.urandom(2000)]
        threads = []
        real = F.write_all

        def write_all(fd, chunk):
            threads.append(threading.current_thread() is threading.main_thread())
            real(fd, chunk)
        with patch.object(F, 'write_all', write_all):
            task = asyncio.ensure_future(self.f.accept_upload('photo.jpg', chunks_of(*data, gate=gate), 3000))
            part = d / 'photo.jpg.part'
            await self.h.until(lambda: part.exists() and part.stat().st_size == 1000)
            self.assertFalse((d / 'photo.jpg').exists(), 'the name appears only when the file is complete')
            self.assertEqual(stat.S_IMODE(part.stat().st_mode), 0o600)
            rows = {r['name']: r['state'] for r in await self.f.downloads()}
            self.assertEqual(rows, {'photo.jpg.part': 'uploading'})
            self.assertIsNone(await self.f.download_path('photo.jpg.part'))
            gate.set()
            final = await asyncio.wait_for(task, 5)
        self.assertEqual(threads, [False, False], 'every write runs off the event loop')
        self.assertEqual(final, str(d / 'photo.jpg'))
        self.assertEqual((d / 'photo.jpg').read_bytes(), b''.join(data))
        self.assertEqual(listing(d), ['photo.jpg'])
        self.assertEqual(self.f.uploading, set())
        self.assertEqual(self.ops('ui.upload'), [('ui.upload', 'owner_ui', 'ok')])

    async def test_an_upload_never_overwrites_and_takes_a_free_name(self):
        d = self.folder()
        (d / 'report.pdf').write_bytes(b'old')
        (d / 'report (1).pdf').write_bytes(b'old 1')
        (d / 'report.pdf.part').write_bytes(b'another upload')
        outside = self.h.d / 'outside.txt'
        outside.write_text('outside')
        (d / 'notes.txt').symlink_to(outside)
        (d / 'notes.txt.part').symlink_to(outside)
        self.assertEqual(await self.f.accept_upload('report.pdf', chunks_of(b'new'), 3), str(d / 'report (2).pdf'))
        self.assertEqual(await self.f.accept_upload('notes.txt', chunks_of(b'new'), 3), str(d / 'notes (1).txt'))
        self.assertEqual(await self.f.accept_upload('README', chunks_of(b'a'), None), str(d / 'README'))
        self.assertEqual(await self.f.accept_upload('README', chunks_of(b'b'), None), str(d / 'README (1)'))
        self.assertEqual([(d / n).read_bytes() for n in ('report.pdf', 'report (1).pdf', 'report.pdf.part')],
                         [b'old', b'old 1', b'another upload'])
        self.assertEqual(((d / 'report (2).pdf').read_bytes(), (d / 'README (1)').read_bytes()), (b'new', b'b'))
        self.assertEqual(outside.read_text(), 'outside', 'nothing was written through a link')
        self.assertTrue((d / 'notes.txt').is_symlink() and (d / 'notes.txt.part').is_symlink())
        self.assertEqual(sorted(n for n in os.listdir(d) if n.endswith('.part')), ['notes.txt.part', 'report.pdf.part'])
        self.assertIsNone(await self.f.download_path('report.pdf.part'), 'a part file is never served')
        for bad in ('x.part', 'archive.tar.part', '../x', 'a/b', '.hidden', '', '.', '..', 'é' * 101, 'a\x00b',
                    'line\nbreak', None):
            with self.subTest(bad=bad):
                self.assertEqual((await self.refused(self.f.accept_upload(bad, chunks_of(b'x'), 1))).code,
                                 'invalid_name')
        self.assertEqual([n for _, n in zip(range(3), F.free_names('archive.tar.gz'))],
                         ['archive.tar.gz', 'archive.tar (1).gz', 'archive.tar (2).gz'])
        self.assertEqual([n for _, n in zip(range(2), F.free_names('notes.' + 'x' * 17))],
                         ['notes.' + 'x' * 17, 'notes.' + 'x' * 17 + ' (1)'])

    async def test_an_upload_that_ends_early_is_never_kept(self):
        d = self.folder()
        for name, failure in (('cut.bin', web.BodyIncomplete()), ('odd.bin', ValueError('boom ' + PASSWORD))):
            with self.subTest(name):
                r = await self.refused(self.f.accept_upload(name, chunks_of(b'x' * 10, b'y' * 10, fail=failure), 1000))
                self.assertEqual(r.code, 'partial')
                self.assertEqual(listing(d), [])
        r = await self.refused(self.f.accept_upload('short.bin', chunks_of(b'x' * 10), 1000))
        self.assertEqual(r.code, 'partial', 'a body shorter than announced')

        def full(fd, data):
            raise OSError(errno.ENOSPC, 'No space left on device')
        with patch.object(F, 'write_all', full):
            self.assertEqual((await self.refused(self.f.accept_upload('big.bin', chunks_of(b'x'), 1))).code, 'no_space')
        self.assertEqual(listing(d), [])
        # The controller stopping in the middle (the request task is cancelled): nothing is kept either.
        gate = asyncio.Event()
        task = asyncio.ensure_future(self.f.accept_upload('c.bin', chunks_of(b'1', b'2', gate=gate), 2))
        await self.h.until(lambda: (d / 'c.bin.part').exists())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(listing(d), [])
        self.assertEqual(self.f.uploading, set())
        self.assertEqual(self.ops('ui.upload'), [('ui.upload', 'owner_ui', 'refused:partial')] * 3
                         + [('ui.upload', 'owner_ui', 'refused:no_space')])

    async def test_a_cancellation_waits_for_the_running_write_before_cleaning_up(self):
        d = self.folder()
        started, seen = threading.Event(), []

        def slow(fd, data):
            started.set()
            time.sleep(0.3)
            seen.append(os.fstat(fd).st_size)  # the descriptor is still this upload's: nobody closed it meanwhile
            os.write(fd, data)
            seen.append('written')
        with patch.object(F, 'write_all', slow):
            task = asyncio.ensure_future(self.f.accept_upload('slow.bin', chunks_of(b'abc', b'def'), 6))
            await self.h.until(started.is_set)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(seen, [0, 'written'], 'the write finished before the cleanup')
        self.assertEqual(listing(d), [])
        self.assertEqual(self.f.uploading, set())


# ======================================================================================================
# Authentication waits
# ======================================================================================================

class AuthTests(Base):
    async def register(self, kind='code', target='T1', loader='L1', expires=300):
        return await self.ctl.auth.register(kind=kind, account='/personal/github/j3w1/', task_label='review PR 12',
                                            service_label='GitHub', account_label='j3w1',
                                            session=Session('s-flow', P('orca_agent')), target_id=target,
                                            loader_id=loader, expires_in_s=expires)

    def withdrawals(self, wait):
        return [r for r in self.h.relay.requests if r.get('op') == 'auth.cancel' and r.get('request_id') == wait.request_id]

    def withdrawn(self, wait, reason='answered'):
        """The relay was told once; with `answered` when the private code was used (its prompt says so)."""
        return self.withdrawals(wait) == [{'v': 1, 'op': 'auth.cancel', 'request_id': wait.request_id,
                                           **({'reason': reason} if reason else {})}]

    async def test_waits_are_listed_in_the_uis_shape_without_values(self):
        w = await self.register()
        self.assertEqual(await self.f.auth_waits(), [
            {'request_id': w.request_id, 'kind': 'code', 'state': 'pending', 'service_label': 'GitHub',
             'account_label': 'j3w1', 'task_label': 'review PR 12', 'expires_at': iso(w.expires)}])

    async def test_a_private_code_reaches_its_wait_once_and_the_telegram_prompt_is_withdrawn(self):
        w = await self.register()
        result = await self.f.submit_auth_input(w.request_id, CODE)
        self.assertEqual(result, {'request_id': w.request_id, 'state': 'delivered'})
        got = await w.future
        self.assertEqual((got.kind, got.value, got.decision, got.update_id), ('code', CODE, None, None))
        await self.h.until(lambda: self.withdrawn(w))
        self.assertEqual((await self.refused(self.f.submit_auth_input(w.request_id, CODE))).code, 'not_pending')
        # A Telegram reply that still arrives is not used either.
        relay = await self.h.client('relay')
        late = await relay.call({'v': 1, 'op': 'auth.deliver', 'request_id': w.request_id, 'kind': 'code',
                                 'value': CODE, 'decision': None, 'update_id': 5})
        self.assertEqual((late['ok'], late['code']), (False, 'not_pending'))
        self.assertEqual(self.ops('ui.auth_input'), [('ui.auth_input', 'owner_ui', 'ok'),
                                                     ('ui.auth_input', 'owner_ui', 'refused:not_pending')])
        await self.h.until(lambda: self.ops('auth.withdraw') == [('auth.withdraw', 'owner_ui', 'ok')])

    async def test_a_wait_ended_by_something_else_meanwhile_is_not_withdrawn_twice(self):
        checking, release = asyncio.Event(), asyncio.Event()
        observe = self.ctl.auth.observe

        async def slow(target):
            checking.set()
            await release.wait()
            return await observe(target)
        self.ctl.auth.observe = slow
        # Two submits at once (a double click, two devices): one delivery, one withdrawal.
        w = await self.register()
        both = [asyncio.ensure_future(self.f.submit_auth_input(w.request_id, CODE)) for _ in range(2)]
        await checking.wait()
        await asyncio.sleep(0.05)
        release.set()
        results = await asyncio.gather(*both, return_exceptions=True)
        self.assertEqual(sorted(r['state'] if isinstance(r, dict) else r.code for r in results),
                         ['delivered', 'not_pending'])
        # A takeover while the tab is checked: the takeover cancels the wait and tells the relay; the facade does not.
        checking.clear()
        release.clear()
        taken = await self.register()
        submit = asyncio.ensure_future(self.f.submit_auth_input(taken.request_id, CODE))
        await checking.wait()
        await self.f.takeover()
        release.set()
        self.assertEqual((await self.refused(submit)).code, 'not_pending')
        await asyncio.sleep(0.1)
        self.assertTrue(self.withdrawn(w), 'the delivered one: answered in the private viewer')
        self.assertTrue(self.withdrawn(taken, reason=None), 'the takeover\'s own cancel only')

    async def test_every_check_of_auth_waits_applies_to_a_private_code(self):
        self.assertEqual((await self.refused(self.f.submit_auth_input('nope', CODE))).code, 'unknown_request')
        self.assertEqual((await self.refused(self.f.submit_auth_input(None, CODE))).code, 'invalid')
        # A human step takes no code (and there is no approval kind any more, PES #149).
        human = await self.ctl.auth.register(kind='human', account='/personal/github/j3w1/', task_label='review PR 12',
                                             service_label='GitHub', account_label='j3w1',
                                             session=Session('s-flow', P('orca_agent')), target_id='T1', loader_id='L1',
                                             factor='passkey')
        self.assertEqual((await self.refused(self.f.submit_auth_input(human.request_id, CODE))).code, 'kind_mismatch')
        self.assertEqual(human.state, 'pending')
        with self.assertRaises(Exception) as caught:
            await self.register(kind='approval')
        self.assertEqual(caught.exception.code, 'invalid')
        w = await self.register()
        for value in ('', 'x' * 257, None, 12345):
            with self.subTest(value=value):
                self.assertEqual((await self.refused(self.f.submit_auth_input(w.request_id, value))).code, 'invalid')
        self.assertEqual(w.state, 'pending', 'malformed input leaves the wait alone')
        moved = await self.register(target='T2', loader='L-old')
        self.assertEqual((await self.refused(self.f.submit_auth_input(moved.request_id, CODE))).code, 'navigated')
        gone = await self.register(target='T9', loader='L9')
        self.assertEqual((await self.refused(self.f.submit_auth_input(gone.request_id, CODE))).code, 'tab_gone')
        late = await self.register(expires=30)
        late.expires = time.time() - 1
        self.assertEqual((await self.refused(self.f.submit_auth_input(late.request_id, CODE))).code, 'expired')
        # Ended by this call (navigated, tab_gone, expired): withdrawn without `answered`, nothing was used.
        await self.h.until(lambda: all(self.withdrawn(x, reason=None) for x in (moved, gone, late)))
        self.assertFalse(self.withdrawals(human) or self.withdrawals(w), 'a wait still pending keeps its prompt')
        # A takeover from the UI cancels pending code waits, as the owner's terminal takeover does; a human step stays
        # (taking over is how the owner does it).
        await self.f.takeover()
        self.assertEqual((w.state, human.state), ('cancelled', 'pending'))
        self.assertEqual((await self.refused(self.f.submit_auth_input(w.request_id, CODE))).code, 'not_pending')
        await self.h.until(lambda: self.withdrawn(w, reason=None))


# ======================================================================================================
# The Password Manager
# ======================================================================================================

class PasswordManagerTests(Base):
    async def test_account_removal_never_accepts_a_path_as_its_target(self):
        r = await self.refused(self.f.pm_write({'action': 'remove_account', 'account': ACCOUNT}))
        self.assertEqual(r.code, 'invalid')
        self.assertEqual(self.broker.requests, [])

    async def test_tree_get_and_write_go_to_the_broker_from_the_controller(self):
        self.assertEqual(await self.f.pm_tree(), TREE)
        self.assertEqual(await self.f.pm_get(ACCOUNT, 'PASSWORD'), {'value': PASSWORD})
        await self.f.pm_get('/work/my-site/j-doe', 'TOTP_SEED')
        await self.f.pm_get(ACCOUNT, 'NOTE')
        write = {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD', 'value_b64': b64(PASSWORD),
                 'expected_version': 3}
        self.assertEqual(await self.f.pm_write(dict(write)), WRITTEN)
        ui = {'on_behalf': 'owner_ui'}
        self.assertEqual(self.broker.requests, [
            {'operation': 'pm.tree', 'alias': 'password-manager', **ui},
            {'operation': 'pm.tree', 'alias': 'password-manager-dev', **ui},
            # The account form (F4): exactly the account shown, in its canonical folder, never a name it answers to.
            {'operation': 'pm.get', 'alias': 'password-manager', 'account': ACCOUNT, 'field': 'PASSWORD', **ui},
            {'operation': 'pm.get', 'alias': 'password-manager', 'account': '/work/my-site/j-doe/', 'field': 'TOTP_SEED',
             **ui},
            {'operation': 'pm.get', 'alias': 'password-manager', 'account': ACCOUNT, 'field': 'NOTE', **ui},
            {**write, 'operation': 'pm.write', 'alias': 'password-manager', **ui}])
        self.assertEqual(self.broker.on_loop, [False] * 6, 'the blocking broker client runs off the event loop')
        self.assertEqual([(e['op'], e['principal'], e['outcome'], e.get('detail')) for e in self.h.journal()
                          if e['op'].startswith('pm.')],
                         [('pm.tree', 'owner_ui', 'ok', None), ('pm.tree', 'owner_ui', 'ok', None),
                          ('pm.get', 'owner_ui', 'ok', 'PASSWORD'),
                          ('pm.get', 'owner_ui', 'ok', 'TOTP_SEED'), ('pm.get', 'owner_ui', 'ok', 'NOTE'),
                          ('pm.write', 'owner_ui', 'ok', 'set')])

    async def test_refusals_carry_a_code_and_never_a_value(self):
        self.broker.answers['pm.write'] = {'ok': False, 'code': 'conflict'}
        r = await self.refused(self.f.pm_write({'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD',
                                                'value_b64': b64(PASSWORD), 'expected_version': 1}))
        self.assertEqual(r.code, 'conflict')
        self.broker.answers['pm.get'] = FileNotFoundError(2, 'No such file or directory')
        self.assertEqual((await self.refused(self.f.pm_get(ACCOUNT, 'PASSWORD'))).code, 'unavailable')
        self.broker.answers['pm.tree'] = {'ok': True, 'result': {'value': PASSWORD}, 'extra': PASSWORD}
        self.assertEqual((await self.refused(self.f.pm_tree())).code, 'unavailable')
        # A request the broker client cannot encode (a lone surrogate): its UnicodeEncodeError holds the whole request,
        # value_b64 included, and must not ride along with the refusal (refused() checks the context). It was never
        # sent, so it is refused, not unknown.
        r = await self.refused(self.f.pm_write({'action': 'set', 'account': '/a/b/\ud800', 'field': 'PASSWORD',
                                                'value_b64': b64(PASSWORD)}))
        self.assertEqual(r.code, 'refused')
        asked = len(self.broker.requests)
        for call in (self.f.pm_get(ACCOUNT, 'USERNAME'), self.f.pm_get(ACCOUNT, 'ACCOUNT'),
                     self.f.pm_get('/../etc/passwd', 'PASSWORD'), self.f.pm_get(None, 'PASSWORD'),
                     self.f.pm_write({'action': 'set', 'account': ACCOUNT, 'alias': 'password-manager-dev'}),
                     self.f.pm_write({'action': 'set', 'account': ACCOUNT, 'on_behalf': 'orca_agent'}),
                     self.f.pm_write({'operation': 'pm.get', 'name': 'X_Y_PASSWORD'}), self.f.pm_write('set')):
            self.assertEqual((await self.refused(call)).code, 'invalid')
        self.assertEqual(len(self.broker.requests), asked, 'nothing malformed reaches the broker')
        self.assertEqual([e['outcome'] for e in self.h.journal() if e.get('op', '').startswith('pm.')],
                         ['refused:conflict', 'refused:unavailable', 'refused:unavailable', 'refused:refused'])

    async def test_a_write_whose_answer_was_lost_is_unknown_and_one_never_sent_is_unavailable(self):
        # PM-10 / CTL-8: the UI's pm.* requests go through the controller's one broker client (Controller.broker), so
        # a write that may have reached the broker and lost its answer (a reset, a timeout, an empty or cut answer) is
        # unknown_outcome, never "not available": the owner is told to check before writing again.
        self.assertIs(self.f.broker, self.ctl.broker, 'one broker client: the controller\'s')
        write = {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD', 'value_b64': b64(PASSWORD),
                 'expected_version': 3}
        lost = (ConnectionResetError(104, 'Connection reset by peer'), TimeoutError('timed out'),
                BrokenPipeError(32, 'Broken pipe'), b'', b'{"ok": true, "res')
        for answer in lost:
            with self.subTest(answer=answer):
                self.broker.answers['pm.write'] = answer
                self.assertEqual((await self.refused(self.f.pm_write(dict(write)))).code, 'unknown_outcome')
        # Definitely not sent (no socket, nobody listening, not allowed to connect): unavailable, nothing changed.
        for answer in (FileNotFoundError(2, 'No such file or directory'), ConnectionRefusedError(111, 'Connection refused'),
                       PermissionError(13, 'Permission denied')):
            with self.subTest(answer=answer):
                self.broker.answers['pm.write'] = answer
                self.assertEqual((await self.refused(self.f.pm_write(dict(write)))).code, 'unavailable')
        # A read that lost its answer changed nothing: unavailable.
        self.broker.answers['pm.get'] = ConnectionResetError(104, 'Connection reset by peer')
        self.assertEqual((await self.refused(self.f.pm_get(ACCOUNT, 'PASSWORD'))).code, 'unavailable')
        self.assertEqual([e['outcome'] for e in self.h.journal() if e.get('op', '').startswith('pm.')],
                         ['refused:unknown_outcome'] * len(lost) + ['refused:unavailable'] * 4)

    async def test_the_broker_client_keeps_no_earlier_error_as_a_context(self):
        # The shared client raises its refusal outside the except block that saw the failure: the client's error (a
        # UnicodeEncodeError holds the whole request, value_b64 included) never rides along.
        for answer, code in ((ConnectionResetError(104, 'reset ' + PASSWORD), 'unknown_outcome'),
                             (FileNotFoundError(2, 'No such file ' + PASSWORD), 'unavailable')):
            self.broker.answers['pm.write'] = answer
            with self.assertRaises(om_secrets.Coded) as r:
                await self.ctl.broker.call({'operation': 'pm.write', 'alias': F.ALIAS, 'action': 'set', 'account': ACCOUNT,
                                            'field': 'PASSWORD', 'value_b64': b64(PASSWORD)}, on_behalf='owner_ui')
            self.assertEqual(r.exception.code, code)
            self.assertIsNone(r.exception.__context__)
            self.assertIsNone(r.exception.__cause__)
        with self.assertRaises(om_secrets.Coded) as r:
            await self.ctl.broker.call({'operation': 'pm.write', 'alias': F.ALIAS, 'action': 'set', 'account': '/a/b/\ud800',
                                        'field': 'PASSWORD', 'value_b64': b64(PASSWORD)}, on_behalf='owner_ui')
        self.assertEqual(r.exception.code, 'refused')
        self.assertIsNone(r.exception.__context__)

    async def test_every_broker_request_names_whom_the_controller_acts_for(self):
        # PES #149: the broker serves the controller as owner_ui or as controller by its on_behalf; a request without
        # one (or with one that is no principal word) is refused before anything is sent.
        asked = len(self.broker.requests)
        for bad in ({}, {'on_behalf': ''}, {'on_behalf': 'Owner UI'}, {'on_behalf': None}, {'on_behalf': 'x' * 40}):
            with self.subTest(bad=bad), self.assertRaises((om_secrets.Coded, TypeError)) as r:
                await self.ctl.broker.call({'operation': 'pm.tree', 'alias': F.ALIAS}, **bad)
            if isinstance(r.exception, om_secrets.Coded):
                self.assertEqual(r.exception.code, 'refused')
        self.assertEqual(len(self.broker.requests), asked, 'nothing was sent')
        await self.ctl.broker.call({'operation': 'pm.tree', 'alias': F.ALIAS, 'on_behalf': 'hermes'}, on_behalf='orca_agent')
        self.assertEqual(self.broker.requests[-1]['on_behalf'], 'orca_agent', 'the keyword decides, never the request')


NONCE = '0123456789abcdef0123456789abcdef'
PROPOSAL = {'id': PROPOSAL_ID, 'state': 'pending', 'kind': 'switch',
            'account': {'id': ACCOUNT_ID, 'path': ACCOUNT, 'label': 'Demo', 'site': '', 'username': 'user1'},
            'old_entry': ENTRY_OLD, 'new_entry': ENTRY_NEW, 'proposer': {'principal': 'hermes'},
            'created_at': '2026-10-16T05:00:00Z', 'expires_at': '2026-10-16T05:15:00Z', 'channels': ['telegram', 'ui'],
            'decided': None, 'applied': None, 'sync': None}
BINDING = {'account': ACCOUNT_ID, 'old_entry': ENTRY_OLD, 'new_entry': ENTRY_NEW, 'nonce': NONCE}
SHOWN = {k: BINDING[k] for k in ('account', 'old_entry', 'new_entry')}
RESULT = {'account': ACCOUNT_ID, 'path': ACCOUNT, 'outcome': 'updated', 'changed': {'password': True, 'fields': []},
          'versions': {'before': {'PASSWORD': 1, 'ACCOUNT': 1}, 'after': {'PASSWORD': 2, 'ACCOUNT': 1}},
          'history_added': [], 'foreign_keys': [], 'marked': True, 'pending': False, 'at': '2026-10-16T05:00:00Z'}


class PasswordsPageTests(Base):
    """The Passwords page's facade methods (PES #149 R18): the exact pm.* requests, on behalf of owner_ui, with the
    production alias; values only in the answers that carry one; a CSV import held in memory and never in a file;
    a confirmation sent only with the binding the broker gave, which no page ever sees."""

    def sent(self, op):
        return [r for r in self.broker.requests if r.get('operation') == op]

    async def test_search_values_audit_removed_and_sync_are_these_requests(self):
        ui = {'alias': 'password-manager', 'on_behalf': 'owner_ui'}
        self.broker.answers.update({
            'pm.search': {'ok': True, 'result': {'accounts': [], 'matched': {}}},
            'pm.get': {'ok': True, 'result': {'value': PASSWORD, 'account_id': ACCOUNT_ID, 'field': 'PASSWORD',
                                              'entry': ENTRY_NEW, 'default': False}},
            'pm.audit': {'ok': True, 'result': {'entries': []}}, 'pm.removed': {'ok': True, 'result': {'items': []}},
            'pm.sync': {'ok': True, 'result': RESULT}})
        self.assertEqual(await self.f.pm_search('Exämple'), {'accounts': [], 'matched': {}})
        self.assertEqual(await self.f.pm_value(ACCOUNT_ID, 'PASSWORD', ENTRY_NEW),
                         {'value': PASSWORD, 'field': 'PASSWORD', 'entry': ENTRY_NEW, 'default': False})
        await self.f.pm_value('/personal/example/demo', 'NOTE')
        await self.f.pm_audit(ACCOUNT_ID, 20)
        await self.f.pm_audit()
        await self.f.pm_removed()
        self.assertEqual(await self.f.pm_sync(ACCOUNT_ID, 'on'), RESULT)
        self.assertEqual(self.broker.requests, [
            {'operation': 'pm.search', 'query': 'Exämple', **ui},
            {'operation': 'pm.get', 'account': ACCOUNT_ID, 'field': 'PASSWORD', 'entry': ENTRY_NEW, **ui},
            {'operation': 'pm.get', 'account': ACCOUNT, 'field': 'NOTE', **ui},
            {'operation': 'pm.audit', 'account': ACCOUNT_ID, 'limit': 20, **ui}, {'operation': 'pm.audit', **ui},
            {'operation': 'pm.removed', **ui}, {'operation': 'pm.sync', 'account': ACCOUNT_ID, 'action': 'on', **ui}])
        self.assertEqual(self.broker.on_loop, [False] * 7)
        self.assertEqual(self.ops('pm.'), [('pm.get', 'owner_ui', 'ok'), ('pm.get', 'owner_ui', 'ok'),
                                           ('pm.audit', 'owner_ui', 'ok'), ('pm.audit', 'owner_ui', 'ok'),
                                           ('pm.removed', 'owner_ui', 'ok'), ('pm.sync', 'owner_ui', 'ok')],
                         'a search is journaled only when refused: the page searches as the owner types')
        self.broker.answers['pm.search'] = {'ok': False, 'code': 'store_corrupt'}
        self.assertEqual((await self.refused(self.f.pm_search('x'))).code, 'store_corrupt')
        self.assertEqual(self.ops('pm.search'), [('pm.search', 'owner_ui', 'refused:store_corrupt')])

    async def test_malformed_page_requests_never_reach_the_broker(self):
        calls = (self.f.pm_search(''), self.f.pm_search('x' * 201), self.f.pm_search(None),
                 self.f.pm_value(ACCOUNT_ID, 'USERNAME'), self.f.pm_value(ACCOUNT_ID, 'ACCOUNT'),
                 self.f.pm_value(ACCOUNT_ID, 'NOTE', ENTRY_OLD), self.f.pm_value(ACCOUNT_ID, 'PASSWORD', 'e12'),
                 self.f.pm_value('DEMO_PASSWORD', 'PASSWORD'), self.f.pm_value('/../etc/', 'PASSWORD'),
                 self.f.pm_audit(limit=0), self.f.pm_audit('x'), self.f.pm_sync(ACCOUNT_ID, 'push'),
                 self.f.pm_sync_bulk([], 'on'), self.f.pm_sync_bulk([ACCOUNT_ID, ACCOUNT_ID], 'on'),
                 self.f.pm_sync_bulk([ACCOUNT], 'on'), self.f.pm_sync_bulk(ACCOUNT_ID, 'on'),
                 self.f.pm_sync_bulk([ACCOUNT_ID] + ['x'] * 100, 'on'),
                 self.f.pm_proposal_card('p1'), self.f.pm_confirm(PROPOSAL_ID, 'yes', SHOWN),
                 self.f.pm_confirm(PROPOSAL_ID, 'confirm', dict(SHOWN, nonce=NONCE)),
                 self.f.pm_confirm(PROPOSAL_ID, 'confirm', dict(SHOWN, old_entry=None)),
                 self.f.pm_write({'action': 'add_entry', 'account': ACCOUNT_ID, 'value_b64': b64(PASSWORD),
                                  'label': 'browser_save'}))
        for call in calls:
            self.assertEqual((await self.refused(call)).code, 'invalid')
        self.assertEqual(self.broker.requests, [], 'nothing malformed reaches the broker')

    async def test_the_pending_count_is_the_production_partitions_and_read_once_for_every_page(self):
        status = {'initialized': True, 'proposals_pending': 3, 'proposals_pending_by_partition': {'prod': 2, 'dev': 1}}
        self.broker.answers['pm.status'] = {'ok': True, 'result': status}
        counts = await asyncio.gather(*(self.f.pm_pending() for _ in range(5)))
        self.assertEqual(counts, [{'proposals': 2}] * 5)
        self.assertEqual(await self.f.pm_pending(), {'proposals': 2})
        self.assertEqual(self.broker.requests, [{'operation': 'pm.status', 'on_behalf': 'owner_ui'}],
                         'one quiet pm.status, without an alias (it takes none), for every page that asks')
        self.assertEqual(self.ops('pm.'), [], 'the poll is not journaled')
        self.f.pending_answer = None
        self.broker.answers['pm.status'] = {'ok': True, 'result': {'proposals_pending': 4}}
        self.assertEqual(await self.f.pm_pending(), {'proposals': 4}, 'a broker without the per-partition count')
        self.f.pending_answer = None
        self.broker.answers['pm.status'] = {'ok': False, 'code': 'store_missing'}
        self.assertEqual((await self.refused(self.f.pm_pending())).code, 'store_missing')
        self.assertEqual(self.ops('pm.'), [('pm.status', 'owner_ui', 'refused:store_missing')])

    async def test_bulk_sync_gives_one_result_per_account_and_a_failure_stops_nothing(self):
        accounts = [ACCOUNT_ID[:-1] + str(i) for i in range(4)]
        answers = iter([{'ok': True, 'result': dict(RESULT, account=accounts[0])}, {'ok': False, 'code': 'rate_limited'},
                        ConnectionResetError(104, 'reset'), {'ok': True, 'result': dict(RESULT, account=accounts[3])}])
        exchange = self.broker.exchange

        def one(payload):
            self.broker.answers['pm.sync'] = next(answers)
            return exchange(payload)
        with patch.object(om_secrets, 'exchange', one):
            doc = await self.f.pm_sync_bulk(accounts, 'now')
        self.assertEqual(doc, {'action': 'now', 'results': [
            {'account': accounts[0], 'ok': True, 'result': dict(RESULT, account=accounts[0])},
            {'account': accounts[1], 'ok': False, 'code': 'rate_limited'},
            {'account': accounts[2], 'ok': False, 'code': 'unknown_outcome'},
            {'account': accounts[3], 'ok': True, 'result': dict(RESULT, account=accounts[3])}]})
        self.assertEqual([(r['account'], r['action']) for r in self.sent('pm.sync')], [(a, 'now') for a in accounts])
        self.assertEqual([e[2] for e in self.ops('pm.sync')], ['ok', 'refused:rate_limited', 'refused:unknown_outcome',
                                                               'ok'])

    async def test_an_import_is_held_in_memory_only_and_sent_whole(self):
        csv = ('name,url,username,password,note\r\nExample,https://example.test,user1,"' + PASSWORD
               + ' #+>"":)",\r\n').encode('utf-8')
        answer = {'mode': 'preview', 'csv_sha256': 'f' * 64, 'reading': 'header', 'counts': {'records': 2},
                  'refused': [], 'values_emitted': False}
        self.broker.answers['pm.import'] = {'ok': True, 'result': answer}
        U.WRITES = []
        try:
            got = await self.f.pm_import('preview', chunks_of(csv[:20], csv[20:41], csv[41:]))
            writes, U.WRITES = U.WRITES, None
        finally:
            U.WRITES = None
        self.assertEqual(got, answer)
        [request] = self.sent('pm.import')
        self.assertEqual(request, {'operation': 'pm.import', 'alias': 'password-manager', 'mode': 'preview',
                                   'csv_b64': base64.b64encode(csv).decode(), 'on_behalf': 'owner_ui'})
        journal = str(self.h.config.state / 'journal.jsonl')
        self.assertEqual(set(writes), {journal}, 'nothing but the journal line (which holds no value) is written')
        self.assertEqual(listing(self.h.config.downloads), [], 'never in the downloads folder')
        self.assertEqual(self.ops('pm.import'), [('pm.import', 'owner_ui', 'ok')])
        digest = hashlib.sha256(csv).hexdigest()
        await self.f.pm_import('apply', chunks_of(csv), digest)
        self.assertEqual(self.sent('pm.import')[1]['preview_sha256'], digest)

    async def test_an_import_past_the_limit_or_cut_short_sends_nothing(self):
        import om_pm_api
        read = []

        async def big():
            for _ in range(om_pm_api.MAX_CSV // 65536 + 4):
                read.append(1)
                yield b'x' * 65536
        self.assertEqual((await self.refused(self.f.pm_import('preview', big()))).code, 'too_large')
        self.assertEqual(len(read), om_pm_api.MAX_CSV // 65536 + 1, 'reading stopped at the limit')
        self.assertEqual((await self.refused(self.f.pm_import('preview', chunks_of(b'a,b', fail=OSError('cut'))))).code,
                         'partial')
        for mode, digest in (('apply', None), ('preview', 'a' * 64), ('apply', 'A' * 64), ('merge', None)):
            with self.subTest(mode=mode, digest=digest):
                self.assertEqual((await self.refused(self.f.pm_import(mode, chunks_of(b'a'), digest))).code, 'invalid')
        self.assertEqual(self.sent('pm.import'), [])
        self.assertEqual([e[2] for e in self.ops('pm.import')], ['refused:too_large', 'refused:partial']
                         + ['refused:invalid'] * 4)

    async def test_a_proposal_card_reads_both_passwords_in_one_snapshot_and_drops_the_binding(self):
        """PR B review B7: one pm.proposal read with values (owner_ui only), so an add_default proposal's new password,
        held in the proposal and not in the history, shows too; never pm.get by entry."""
        encoded = {'old_b64': om_pm_api.to_b64(PASSWORD + '-old'), 'new_b64': om_pm_api.to_b64(PASSWORD)}
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': dict(PROPOSAL, binding=BINDING, **encoded)}
        card = await self.f.pm_proposal_card(PROPOSAL_ID)
        self.assertEqual(card, {'proposal': PROPOSAL, 'old': {'entry': ENTRY_OLD, 'value': PASSWORD + '-old'},
                                'new': {'entry': ENTRY_NEW, 'value': PASSWORD}})
        ui = {'alias': 'password-manager', 'on_behalf': 'owner_ui'}
        self.assertEqual(self.broker.requests, [{'operation': 'pm.proposal', 'proposal': PROPOSAL_ID, 'values': True, **ui}])
        self.broker.requests.clear()
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': dict(PROPOSAL, state='applied', binding=BINDING)}
        self.assertEqual(await self.f.pm_proposal_card(PROPOSAL_ID),
                         {'proposal': dict(PROPOSAL, state='applied'), 'old': None, 'new': None})
        self.assertEqual([r['operation'] for r in self.broker.requests], ['pm.proposal'], 'no value once decided')
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': dict(PROPOSAL, new_entry=None, binding=BINDING,
                                                                         old_b64=encoded['old_b64'], new_b64=None)}
        self.assertEqual((await self.f.pm_proposal_card(PROPOSAL_ID))['new'], None, 'remove_default to no password')
        # A pending proposal without its values is malformed: the card fails rather than show a half.
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': dict(PROPOSAL, binding=BINDING)}
        self.assertEqual((await self.refused(self.f.pm_proposal_card(PROPOSAL_ID))).code, 'failed')
        self.assertNotIn(NONCE, json.dumps(self.h.journal()))
        self.assertNotIn(PASSWORD, json.dumps(self.h.journal()))

    async def test_a_confirmation_is_sent_with_the_brokers_binding_and_only_for_what_the_card_showed(self):
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': dict(PROPOSAL, binding=BINDING)}
        self.broker.answers['pm.confirm'] = {'ok': True, 'result': {'state': 'applied', 'account': ACCOUNT_ID,
                                                                    'revision': 6, 'sync': 'pending'}}
        self.assertEqual(await self.f.pm_confirm(PROPOSAL_ID, 'confirm', dict(SHOWN)),
                         {'state': 'applied', 'account': ACCOUNT_ID, 'revision': 6, 'sync': 'pending'})
        self.assertEqual(self.sent('pm.confirm'), [{'operation': 'pm.confirm', 'alias': 'password-manager',
                                                    'proposal': PROPOSAL_ID, 'decision': 'confirm', 'binding': BINDING,
                                                    'channel': 'ui', 'on_behalf': 'owner_ui'}])
        # The card showed another entry than the proposal binds (it changed, or the page is not the owner's): nothing
        # is sent.
        for shown in (dict(SHOWN, old_entry=ENTRY_NEW), dict(SHOWN, new_entry=None),
                      dict(SHOWN, account=ACCOUNT_ID[:-1] + '9')):
            with self.subTest(shown=shown):
                self.assertEqual((await self.refused(self.f.pm_confirm(PROPOSAL_ID, 'decline', shown))).code,
                                 'binding_mismatch')
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': PROPOSAL}
        self.assertEqual((await self.refused(self.f.pm_confirm(PROPOSAL_ID, 'confirm', dict(SHOWN)))).code, 'refused',
                         'a broker that gives no binding')
        self.assertEqual(len(self.sent('pm.confirm')), 1)
        self.broker.answers['pm.proposal'] = {'ok': True, 'result': dict(PROPOSAL, binding=BINDING)}
        self.broker.answers['pm.confirm'] = {'ok': False, 'code': 'proposal_stale'}
        self.assertEqual((await self.refused(self.f.pm_confirm(PROPOSAL_ID, 'confirm', dict(SHOWN)))).code,
                         'proposal_stale')
        self.assertEqual([(e['op'], e['outcome'], e.get('detail')) for e in self.h.journal() if e['op'] == 'pm.confirm'],
                         [('pm.confirm', 'ok', 'confirm'), ('pm.confirm', 'refused:binding_mismatch', 'decline'),
                          ('pm.confirm', 'refused:binding_mismatch', 'decline'),
                          ('pm.confirm', 'refused:binding_mismatch', 'decline'), ('pm.confirm', 'refused:refused', 'confirm'),
                          ('pm.confirm', 'refused:proposal_stale', 'confirm')])
        self.assertNotIn(NONCE, json.dumps(self.h.journal()) + '\n'.join(self.h.logs))


# ======================================================================================================
# Listener routing
# ======================================================================================================

class CertificateTests(Base):
    """Private-host certificate exceptions from the private UI (PES #149 R12 c): Revoke is one pm.cert, the Browser
    page's offer lists the tabs that show a certificate warning with the accounts a private host belongs to, and Accept
    this certificate reads the warning again from the browser, records it as owner_ui for that account and applies it
    through the window flow. Metadata only: hosts, digests and account ids."""

    LAN = '192.168.99.20'
    LEAF = 'a' * 64
    ROWS = [{'id': ACCOUNT_ID, 'path': '/lan/nas/admin/', 'label': 'NAS', 'username': 'admin', 'service': 'nas',
             'origins': ['https://192.168.99.20:8443'], 'auth': 'password', 'has_password': True, 'has_totp': False,
             'idp_account': None, 'totp_auto': False, 'default': ENTRY_NEW, 'entries': [ENTRY_NEW]},
            {'id': '6c1e1c1e-0000-4000-8000-0000000000ff', 'path': '/web/other/user1/', 'label': 'Other',
             'username': 'user1', 'service': 'other', 'origins': ['https://example.test'], 'auth': 'password',
             'has_password': True, 'has_totp': False, 'idp_account': None, 'totp_auto': False, 'default': None,
             'entries': []}]

    def sent(self, op):
        return [r for r in self.broker.requests if r.get('operation') == op]

    def warning(self, host=None, interstitial=True, leaf=None):
        return {'target_id': 'T1', 'loader_id': 'L-ERR', 'interstitial': interstitial, 'host': host or self.LAN,
                'error': 'net::ERR_CERT_AUTHORITY_INVALID', 'leaf_sha256': leaf or self.LEAF, 'chain_length': 2,
                'overridable': False}

    async def test_certificate_accept_explains_public_and_unknown_resolution_without_broker_text(self):
        self.broker.answers['pm.accounts'] = {'ok': True, 'result': {'accounts': self.ROWS}}
        for code in ('address_public', 'address_unknown'):
            with self.subTest(code=code):
                self.broker.answers['pm.cert'] = {'ok': False, 'code': code}
                with patch.object(self.ctl.certs, 'look', return_value=self.warning()), \
                        patch.object(self.ctl.certs, 'apply', side_effect=AssertionError('no window after refusal')):
                    refused = await self.refused(self.f.cert_accept('T1', ACCOUNT_ID))
                self.assertEqual(refused.code, code)
                self.assertEqual(str(refused), om_pm_api.MESSAGES[code])

    async def test_revoke_resolves_the_partition_then_writes_once_and_rejects_malformed_hosts(self):
        exchange = self.broker.exchange

        def partitioned(payload):
            request = json.loads(payload)
            if request.get('operation') == 'pm.accounts':
                self.broker.answers['pm.accounts'] = ({'ok': False, 'code': 'not_bound'}
                    if request['alias'] == 'password-manager-dev' else {'ok': True, 'result': {'accounts': self.ROWS}})
            return exchange(payload)

        self.stack.enter_context(patch.object(om_secrets, 'exchange', side_effect=partitioned))
        self.broker.answers['pm.cert'] = {'ok': True, 'result': {'action': 'revoke', 'removed': 2}}
        self.assertEqual(await self.f.pm_cert_revoke(ACCOUNT_ID, self.LAN), {'action': 'revoke', 'removed': 2})
        self.assertEqual(self.sent('pm.cert'), [{'operation': 'pm.cert', 'account': ACCOUNT_ID, 'action': 'revoke',
                                                 'host': self.LAN, 'alias': 'password-manager', 'on_behalf': 'owner_ui'}])
        for host in ('', 'NAS.lan', '192.168.99.20/x', None, 'h' * 254):
            with self.subTest(host=host):
                self.assertEqual((await self.refused(self.f.pm_cert_revoke(ACCOUNT_ID, host))).code, 'invalid')
        self.assertEqual(len(self.sent('pm.cert')), 1)
        self.assertEqual(self.ops('pm.cert'), [('pm.cert', 'owner_ui', 'ok')])

    async def test_revoke_refuses_an_ambiguous_id_or_an_unread_partition_without_writing(self):
        # The page cannot choose an alias, and a read failure cannot be treated as an empty partition.
        self.broker.answers['pm.accounts'] = {'ok': True, 'result': {'accounts': self.ROWS}}
        self.assertEqual((await self.refused(self.f.pm_cert_revoke(ACCOUNT_ID, self.LAN))).code, 'ambiguous')
        self.broker.answers['pm.accounts'] = {'ok': False, 'code': 'unavailable'}
        self.assertEqual((await self.refused(self.f.pm_cert_revoke(ACCOUNT_ID, self.LAN))).code, 'unavailable')
        self.assertEqual(self.sent('pm.cert'), [])
        self.broker.answers['pm.tree'] = {'ok': False, 'code': 'unavailable'}
        self.assertEqual((await self.refused(self.f.pm_cert_list())).code, 'unavailable')

    async def test_the_offer_lists_each_warning_and_the_accounts_a_private_host_belongs_to(self):
        self.broker.answers['pm.accounts'] = {'ok': True, 'result': {'accounts': self.ROWS}}
        self.ctl.certs.tabs = {'T1': {'host': self.LAN, 'sha256': self.LEAF, 'error': 'net::ERR_CERT_AUTHORITY_INVALID',
                                      'loader': 'L-ERR', 'private': True},
                               'T2': {'host': 'example.test', 'sha256': 'b' * 64, 'error': None, 'loader': 'L2',
                                      'private': False}}
        got = await self.f.cert_tabs()
        first, second = got['tabs']
        self.assertEqual((first['tab'], first['host'], first['sha256'], first['private']), ('T1', self.LAN, self.LEAF, True))
        self.assertEqual([a['id'] for a in first['accounts']], [ACCOUNT_ID, ACCOUNT_ID],
                         'both partitions are asked (the fake answers both alike)')
        self.assertEqual({a['alias'] for a in first['accounts']}, {'password-manager', 'password-manager-dev'})
        self.assertEqual((second['private'], second['accounts']), (False, []), 'a public host gets no offer')
        self.assertEqual({r['on_behalf'] for r in self.sent('pm.accounts')}, {'owner_ui'})

    async def test_accept_reads_the_warning_again_records_it_as_the_owner_and_applies_it(self):
        self.broker.answers['pm.accounts'] = {'ok': True, 'result': {'accounts': self.ROWS}}
        self.broker.answers['pm.cert'] = {'ok': True, 'result': {'action': 'accept'}}
        looks = [self.warning(), {**self.warning(), 'interstitial': False}]
        applied = []

        async def look(tab):
            return looks.pop(0)

        async def apply(tab, host, sha256, *, on_behalf, label=None, expect=None):
            applied.append((tab, host, sha256, on_behalf))
            return {'proceeded': True, 'why': 'proceeded'}
        with patch.object(self.ctl.certs, 'look', side_effect=look), patch.object(self.ctl.certs, 'apply', side_effect=apply):
            got = await self.f.cert_accept('T1', ACCOUNT_ID)
        self.assertEqual(got, {'host': self.LAN, 'sha256': self.LEAF, 'account': {'alias': 'password-manager',
                               'id': ACCOUNT_ID, 'label': 'NAS', 'path': '/lan/nas/admin/'}, 'accepted': 'added',
                               'proceeded': True, 'why': 'proceeded', 'page_shown': True})
        self.assertEqual(self.sent('pm.cert'), [{'operation': 'pm.cert', 'alias': 'password-manager', 'account': ACCOUNT_ID,
                                                 'action': 'accept', 'host': self.LAN, 'sha256': self.LEAF,
                                                 'error': 'net::ERR_CERT_AUTHORITY_INVALID', 'on_behalf': 'owner_ui'}])
        self.assertEqual(applied, [('T1', self.LAN, self.LEAF, 'owner_ui')])
        # Already accepted: the flow still runs.
        self.broker.answers['pm.cert'] = {'ok': False, 'code': 'exists'}
        looks[:] = [self.warning(), self.warning()]
        with patch.object(self.ctl.certs, 'look', side_effect=look), patch.object(self.ctl.certs, 'apply', side_effect=apply):
            got = await self.f.cert_accept('T1', ACCOUNT_ID)
        self.assertEqual((got['accepted'], got['page_shown']), ('exists', False))

    async def test_accept_refuses_a_public_host_another_account_or_a_tab_without_a_warning(self):
        self.broker.answers['pm.accounts'] = {'ok': True, 'result': {'accounts': self.ROWS}}
        cases = {'public_host': self.warning(host='example.test'),
                 'no_certificate_interstitial': self.warning(interstitial=False),
                 'certificate_unknown': {**self.warning(), 'leaf_sha256': None},
                 'unknown_account': self.warning()}
        for code, seen in cases.items():
            with self.subTest(code):
                async def look(tab, seen=seen):
                    return dict(seen)
                account = '6c1e1c1e-0000-4000-8000-0000000000ff' if code == 'unknown_account' else ACCOUNT_ID
                with patch.object(self.ctl.certs, 'look', side_effect=look), \
                        patch.object(self.ctl.certs, 'apply', side_effect=AssertionError('never applied')):
                    self.assertEqual((await self.refused(self.f.cert_accept('T1', account))).code, code)
        for bad in (('T1', 'not-an-id'), (None, ACCOUNT_ID), ('t' * 129, ACCOUNT_ID)):
            self.assertEqual((await self.refused(self.f.cert_accept(*bad))).code, 'invalid')
        self.assertEqual(self.sent('pm.cert'), [], 'nothing was recorded')


class ListenerTests(unittest.TestCase):
    def test_listen_fdnames_names_each_descriptor(self):
        with contextlib.ExitStack() as stack:
            d = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='cebl')))
            ui, control = listener(d / 'ui.sock'), listener(d / 'c.sock')
            stack.callback(ui.close)
            stack.callback(control.close)
            for names, expected in (('ui:control', ['ui', 'control']), (None, ['', '']), ('control', ['control', ''])):
                with self.subTest(names=names):
                    first = free_fds(2)
                    os.dup2(ui.fileno(), first, inheritable=False)
                    os.dup2(control.fileno(), first + 1, inheritable=False)
                    env = {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '2'}
                    if names is not None:
                        env['LISTEN_FDNAMES'] = names
                    got = server.listen_sockets(env, start=first)
                    try:
                        self.assertEqual([n for n, _ in got], expected)
                        self.assertEqual([s.getsockname() for _, s in got], [str(d / 'ui.sock'), str(d / 'c.sock')])
                        self.assertEqual(env, {}, 'the variables are not passed on to the engine')
                    finally:
                        for _, s in got:
                            s.close()
            self.assertEqual(server.listen_sockets({'LISTEN_PID': '1', 'LISTEN_FDS': '2'}), [])

    def test_names_route_to_control_ui_or_closed(self):
        logs = []
        socks = {name: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                 for name in ('control', '', 'unknown', 'om-browser-controller.socket', 'ui', 'ui-tls', 'stray', 'bare')}
        try:
            control, ui, ui_tls = server.route_listeners([(n, s) for n, s in socks.items() if n != 'bare'] + [socks['bare']],
                                                         logs.append)
            self.assertEqual(control, [socks[n] for n in ('control', '', 'unknown', 'om-browser-controller.socket', 'bare')])
            self.assertEqual(ui, [socks['ui']])
            self.assertEqual(ui_tls, [socks['ui-tls']])
            self.assertEqual(socks['stray'].fileno(), -1, 'closed')
            self.assertEqual(logs, ["<4>om-browser-controller: closed a listening socket it does not serve (name 'stray')."])
        finally:
            for s in socks.values():
                s.close()

    def test_without_a_control_socket_the_controller_refuses_and_closes_what_it_got(self):
        ui = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with patch('os.geteuid', return_value=1000), patch.object(server, 'listen_sockets', return_value=[('ui', ui)]), \
                patch.object(server, 'log'):
            self.assertEqual(server.main([]), server.EXIT_NO_SOCKET)
        self.assertEqual(ui.fileno(), -1)

    def test_the_uis_log_lines_reach_the_journal_with_a_priority(self):
        logger = logging.getLogger('om_browser_ui')
        before = (logger.level, logger.propagate, list(logger.handlers))
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                server.journal_ui_logs()
                logger.info('ui: GET / 200')
                logger.warning('ui: refused a connection from uid 1000')
                logger.error('ui: internal error (ValueError at server.py:1)')
                logger.debug('ui: not shown')
            self.assertEqual(err.getvalue().splitlines(), [
                '<6>om-browser-controller ui: GET / 200',
                '<4>om-browser-controller ui: refused a connection from uid 1000',
                '<3>om-browser-controller ui: internal error (ValueError at server.py:1)'])
        finally:
            logger.setLevel(before[0])
            logger.propagate = before[1]
            logger.handlers[:] = before[2]


class RunRoutingTests(unittest.IsolatedAsyncioTestCase):
    """Controller.run with named listeners: control.sock always served; the UI started beside it, never instead."""

    async def asyncSetUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(fast_engine())
        self.stack.enter_context(patch.object(ui_server, 'PEER_UID', os.getuid()))
        self.h = UiHarness()
        self.ui_path = self.h.d / 'ui.sock'

    async def asyncTearDown(self):
        await self.h.stop()
        self.stack.close()

    async def start(self, *extra, settings=SETTINGS):
        self.ui = listener(self.ui_path)
        return await self.h.start_named([('control', listener(self.h.d / 'c.sock')), ('ui', self.ui), *extra],
                                        ui_settings=settings, ui_options={'downloads': self.h.config.downloads,
                                                                          'local_addresses': lambda: [],
                                                                          'whois': lambda client: dict(OWNER_NODE)})

    async def page(self):
        reader, writer = await asyncio.open_unix_connection(str(self.ui_path))
        try:
            writer.write(request_bytes('GET', '/browser'))
            await writer.drain()
            return (await asyncio.wait_for(read_response(reader), 10))[0]
        finally:
            writer.close()

    async def control_status(self):
        reply = await (await self.h.client('owner')).call({'v': 1, 'op': 'status'})
        return reply['ok'] and reply['status']['control']['mode']

    async def test_startup_reconciles_without_contacting_the_live_broker(self):
        attempts = []
        connect = socket.socket.connect
        def observed(conn, address):
            if isinstance(address, (str, bytes)) and os.fsdecode(address) in support.LIVE_BROKER_SOCKETS:
                attempts.append(os.fsdecode(address))
                raise AssertionError('live endpoint blocked by the test observer')
            return connect(conn, address)
        with patch.object(socket.socket, 'connect', observed):
            await self.start()
            await self.h.until(lambda: self.h.ctl.certs.fence_ready or bool(attempts))
        self.assertEqual(attempts, [])
        self.assertTrue(self.h.ctl.certs.fence_ready)

    async def test_control_and_ui_are_served_and_a_stray_socket_is_closed(self):
        stray = listener(self.h.d / 'stray.sock')
        await self.start(('stray', stray))
        self.assertEqual(await self.control_status(), 'agents')
        self.assertEqual(await self.page(), 200)
        self.assertEqual(stray.fileno(), -1)
        self.assertIn("<4>om-browser-controller: closed a listening socket it does not serve (name 'stray').", self.h.logs)

    async def test_named_ui_accepts_proxy_but_refuses_the_serve_transport(self):
        from test_browser_ui_proxy import NAME, proxy_frame
        proxy_path = self.h.d / 'ui-tls.sock'
        await self.start(('ui-tls', listener(proxy_path)), settings=dict(SETTINGS, names=[NAME]))
        self.assertEqual(await self.control_status(), 'agents')
        self.assertEqual(await self.page(), 403)
        reader, writer = await asyncio.open_unix_connection(str(proxy_path))
        try:
            writer.write(proxy_frame() + request_bytes('GET', '/browser', host=NAME, login=None, forwarded_for=None))
            await writer.drain()
            status, headers, _ = await asyncio.wait_for(read_response(reader), 10)
            self.assertEqual(status, 200)
            self.assertEqual(headers['strict-transport-security'], ['max-age=31536000'])
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_without_the_ui_module_both_ui_sockets_close_and_control_is_served(self):
        proxy = listener(self.h.d / 'ui-tls.sock')
        with patch.dict(sys.modules, {'om_browser_ui': None}):
            await self.start(('ui-tls', proxy))
            await self.h.until(lambda: self.ui.fileno() == -1 and proxy.fileno() == -1)
        self.assertEqual(await self.control_status(), 'agents')

    async def test_without_the_ui_module_control_is_served(self):
        with patch.dict(sys.modules, {'om_browser_ui': None}):
            await self.start()
            await self.h.until(lambda: self.ui.fileno() == -1)
        self.assertEqual(await self.control_status(), 'agents')
        self.assertTrue(any('the private UI is not available (ModuleNotFoundError); control.sock is served without it' in line
                            for line in self.h.logs))

    async def test_a_broken_lazy_ui_server_is_reported_once_as_unavailable(self):
        original_import = builtins.__import__

        def broken_server(name, globals=None, locals=None, fromlist=(), level=0):
            # Fail both the explicit server import and the lazy package export's relative import.
            # The package itself still imports successfully, as when a UI dependency is broken.
            if name == 'om_browser_ui.server' or (level == 1 and (globals or {}).get('__name__') == 'om_browser_ui'
                                                  and 'server' in fromlist):
                raise ImportError('broken dependency details must not be logged')
            return original_import(name, globals, locals, fromlist, level)

        with patch.object(builtins, '__import__', broken_server), patch.object(server, 'UI_RETRY', (.01,)):
            await self.start()
            await self.h.until(lambda: any('the private UI' in line for line in self.h.logs), timeout=2)
            self.assertEqual(self.ui.fileno(), -1, 'an unavailable UI closes the controller\'s descriptor')
            await asyncio.sleep(.04)
        lines = [line for line in self.h.logs if 'the private UI' in line]
        self.assertEqual(lines, ['<3>om-browser-controller: the private UI is not available (ImportError); '
                                  'control.sock is served without it.'])
        self.assertEqual(await self.control_status(), 'agents')
        self.assertTrue(self.ui_path.exists(), 'systemd keeps the socket file')

    async def test_a_ui_that_fails_is_started_again_and_control_is_served_meanwhile(self):
        real, calls = om_browser_ui.serve, []

        async def flaky(sock, facade, settings, **options):
            calls.append(type(facade).__name__)
            if len(calls) == 1:                 # serves, then fails: its server closed the socket it was given
                await asyncio.wait_for(real(sock, facade, settings, **options), 0.2)
            await real(sock, facade, settings, **options)
        with patch.object(om_browser_ui, 'serve', flaky), patch.object(server, 'UI_RETRY', (0.05,)):
            await self.start()
            await self.h.until(lambda: len(calls) == 2)
            self.assertEqual(await self.control_status(), 'agents')
            self.assertEqual(await self.page(), 200)
        self.assertEqual(calls, ['UiFacade', 'UiFacade'])
        self.assertTrue(self.ui_path.exists(), 'the socket file systemd made is never removed')
        self.assertTrue(any(line.startswith('<3>om-browser-controller: the private UI stopped (TimeoutError at ')
                            and 'control.sock is unaffected' in line for line in self.h.logs))


# ======================================================================================================
# End to end: the real UI on its socket, the real facade, the real controller
# ======================================================================================================

class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(fast_engine())
        self.broker = FakeBroker()
        self.stack.enter_context(patch.object(om_secrets, 'exchange', self.broker.exchange))
        self.stack.enter_context(patch.object(ui_server, 'PEER_UID', os.getuid()))
        self.uilog = LogCapture()
        logger = logging.getLogger('om_browser_ui')
        logger.addHandler(self.uilog)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, self.uilog)
        self.h = UiHarness(loaders={'T1': 'L1'})
        self.vnc = FakeVNC(self.h.d / 'vnc.sock')
        await self.vnc.start()
        self.ui_path = self.h.d / 'ui.sock'
        self.sockets = []
        self.answers = []
        self.ctl = await self.h.start_named(
            [('control', listener(self.h.d / 'c.sock')), ('ui', listener(self.ui_path))], ui_settings=SETTINGS,
            ui_options={'downloads': self.h.config.downloads, 'connect_vnc': lambda: rfb.open_vnc(str(self.vnc.path)),
                        'local_addresses': lambda: [], 'whois': lambda client: dict(OWNER_NODE)})

    async def asyncTearDown(self):
        try:
            for ws in self.sockets:
                if not ws.closed:
                    await ws.close(timeout=1)
            seen = ['\n'.join(self.uilog.lines), '\n'.join(self.h.logs), json.dumps(self.h.journal()),
                    json.dumps(self.h.relay.requests), json.dumps(list(self.ctl.control.events.items)), *self.answers]
            for text in seen:
                for value in VALUES:
                    self.assertNotIn(value, text)
        finally:
            await self.h.stop()
            await self.vnc.stop()
            self.stack.close()

    async def call(self, method, path, **kw):
        reader, writer = await asyncio.open_unix_connection(str(self.ui_path))
        try:
            writer.write(request_bytes(method, path, **kw))
            await writer.drain()
            return await asyncio.wait_for(read_response(reader), 10)
        finally:
            writer.close()

    async def session(self):
        status, headers, body = await self.call('GET', '/browser')
        self.assertEqual(status, 200)
        return headers['set-cookie'][0].split(';')[0], re.search(rb'name="om-csrf" content="([^"]+)"', body).group(1).decode()

    async def api(self, method, path, doc=None, *, cookie, csrf, keep=True):
        body = json.dumps(doc).encode() if doc is not None else b''
        status, headers, raw = await self.call(method, path, cookie=cookie, csrf=csrf,
                                               origin=ORIGIN if method != 'GET' else None, body=body,
                                               content_type='application/json' if doc is not None else None)
        if keep:
            self.answers.append(raw.decode('utf-8', 'replace'))
        return status, json.loads(raw)

    async def websocket(self, path, cookie):
        reader, writer = await asyncio.open_unix_connection(str(self.ui_path))
        request, key = om_ws.client_request(path, HOST)
        extra = ('X-Forwarded-For: ' + PEER + '\r\nTailscale-User-Login: ' + SETTINGS['owner_login'] + '\r\nOrigin: ' + ORIGIN
                 + '\r\nCookie: ' + cookie + '\r\n')
        writer.write(request[:-2] + extra.encode() + b'\r\n')
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
        self.assertEqual(int(head.split(b' ')[1]), 101)
        om_ws.check_response(head, key)
        ws = om_ws.AsyncConnection(reader, writer, client=True)
        self.sockets.append(ws)
        return ws

    async def arrived(self, marker):
        client = self.vnc.clients[0]
        await self.h.until(lambda: bytes(client['received']).endswith(marker))
        data = bytes(client['received'])
        client['received'].clear()
        return data

    async def test_a_takeover_through_the_api_is_what_the_rfb_filter_sees(self):
        cookie, csrf = await self.session()
        agent = await self.h.agent('orca_agent')
        status, doc = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['status']['control']['mode'], doc['owner_has_control']), (200, 'agents', False))
        self.assertEqual(doc['status']['control']['lease']['principal'], 'orca_agent')
        events = await self.websocket('/ws/events', cookie)
        self.assertEqual(json.loads(await asyncio.wait_for(events.recv(), 5))['type'], 'status')
        viewer = Viewer(await self.websocket('/ws/vnc', cookie))
        await viewer.handshake()
        await viewer.ws.send(key_event(1, 0x61) + fb_request(0))
        self.assertEqual(await self.arrived(fb_request(0)), fb_request(0), 'watching never types')

        status, doc = await self.api('POST', '/api/control/takeover', {'confirm': True}, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['owner_has_control']), (200, True))
        self.assertEqual((doc['result']['mode'], doc['result']['mode_by']), ('owner', 'owner_ui'))
        pushed = json.loads(await asyncio.wait_for(events.recv(), 5))
        self.assertEqual((pushed['type'], pushed['owner_has_control']), ('control', True))
        await viewer.ws.send(key_event(1, 0x62) + fb_request(0))
        self.assertEqual(await self.arrived(fb_request(0)), key_event(1, 0x62) + fb_request(0))
        self.assertEqual(refusal(await agent.tool('browser_navigate', {'url': 'https://example.com/'})), 'owner_control')

        status, doc = await self.api('POST', '/api/control/resume', {}, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['owner_has_control'], doc['status']['control']['mode']), (200, False, 'agents'))
        await viewer.ws.send(key_event(1, 0x63) + fb_request(0))
        self.assertEqual(await self.arrived(fb_request(0)), fb_request(0))
        status, doc = await self.api('POST', '/api/control/stop', {}, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['owner_has_control'], doc['status']['control']['mode']), (200, True, 'stopped'))
        self.assertEqual([(e['op'], e['principal']) for e in self.h.journal() if e.get('op', '').startswith('control.')],
                         [('control.takeover', 'owner_ui'), ('control.resume', 'owner_ui'),
                          ('control.stop_agents', 'owner_ui')])

    async def test_owner_request_api_answers_are_bound_and_journaled(self):
        cookie, csrf = await self.session()
        agent = await self.h.agent('orca_agent', tab=False, look=False)
        self.ctl.control.takeover('owner_ui')
        self.ctl.control.hold_owner(True)
        viewer = self.ctl.control.viewer_open()
        self.ctl.control.viewer_report(viewer, 'hello', True, True)
        asked = json.loads((await agent.tool('browser_request_control', {'purpose': 'inspect the order list'}))['content'][0]['text'])
        rid = asked['request_id']
        status, doc = await self.api('POST', '/api/control/request', {'request_id': 'missing', 'answer': 'let'},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'unknown_request'}))
        status, doc = await self.api('POST', '/api/control/request', {'request_id': rid, 'answer': 'later'},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['status']['control']['mode']), (200, 'owner'))
        self.assertEqual(doc['status']['control']['requests'][0]['state'], 'deferred')
        status, doc = await self.api('POST', '/api/control/request', {'request_id': rid, 'answer': 'let'},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['status']['control']['mode']), (200, 'agents'))
        lease = doc['status']['control']['lease']
        self.assertTrue(lease['granted'])
        self.assertEqual(lease['purpose'], 'inspect the order list')
        self.assertFalse(doc['status']['control']['presence']['held'])
        status, doc = await self.api('POST', '/api/control/request', {'request_id': rid, 'answer': 'not_now'},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'not_pending'}))
        records = [r for r in self.h.journal() if r.get('op') == 'control.request' and r['outcome'] == 'ok']
        self.assertEqual([(r['principal'], r['detail']) for r in records], [('owner_ui', 'later'), ('owner_ui', 'let')])

    async def test_an_upload_lands_as_a_file_and_downloads_back(self):
        cookie, csrf = await self.session()
        body = os.urandom(3 * web.CHUNK + 17)

        async def upload(name, data, *, cut=False):
            reader, writer = await asyncio.open_unix_connection(str(self.ui_path))
            head = request_bytes('POST', '/api/files/upload', cookie=cookie, csrf=csrf, origin=ORIGIN, length=False,
                                 headers=[('Content-Length', str(len(data))), ('X-OM-Filename', name),
                                          ('Content-Type', 'application/octet-stream')])
            writer.write(head + (data[:100] if cut else data))
            await writer.drain()
            if cut:
                writer.close()
                return None
            try:
                status, _, raw = await asyncio.wait_for(read_response(reader), 10)
                return status, json.loads(raw)
            finally:
                writer.close()
        d = self.h.config.downloads
        self.assertEqual(await upload('report.pdf', body), (200, {
            'ok': True, 'complete': True, 'name': 'report.pdf', 'size': len(body), 'free_bytes': unittest.mock.ANY}))
        self.assertEqual((d / 'report.pdf').read_bytes(), body)
        status, doc = await upload('report.pdf', b'second')
        self.assertEqual((status, doc['name']), (200, 'report (1).pdf'))
        status, doc = await self.api('GET', '/api/files', cookie=cookie, csrf=csrf)
        self.assertEqual({r['name']: (r['size'], r['state']) for r in doc['downloads']},
                         {'report.pdf': (len(body), 'complete'), 'report (1).pdf': (6, 'complete')})
        status, headers, raw = await self.call('GET', '/files/download/report.pdf', cookie=cookie)
        self.assertEqual((status, raw), (200, body))
        self.assertEqual(headers['content-disposition'][0][:10], 'attachment')
        await upload('cut.bin', b'z' * 100000, cut=True)
        await self.h.until(lambda: any('interrupted after' in line and '(partial)' in line for line in self.uilog.lines))
        self.assertEqual(listing(d), ['report (1).pdf', 'report.pdf'])
        self.assertEqual([e['outcome'] for e in self.h.journal() if e.get('op') == 'ui.upload'],
                         ['ok', 'ok', 'refused:partial'])

    async def test_a_csv_upload_reaches_the_broker_whole_and_touches_no_file_on_the_way(self):
        # R3: the page's upload streams through the UI into the controller's memory and on to pm.import; nothing of it
        # is written anywhere (the audit hook sees every open for writing in this process: the journal line only).
        cookie, csrf = await self.session()
        row = 'Example,https://example.test,user1,"' + PASSWORD + ' #+>"":)",\r\n'
        csv = ('name,url,username,password,note\r\n' + row * (3 * web.CHUNK // len(row))).encode('utf-8')
        self.broker.answers['pm.import'] = {'ok': True, 'result': {
            'mode': 'preview', 'csv_sha256': hashlib.sha256(csv).hexdigest(), 'reading': 'header',
            'counts': {'records': 2, 'rows_valid': 1, 'duplicates_skipped': 1}, 'refused': [], 'values_emitted': False}}
        head = request_bytes('POST', '/api/pm/import', cookie=cookie, csrf=csrf, origin=ORIGIN, length=False,
                             headers=[('Content-Length', str(len(csv))), ('Content-Type', 'text/csv'),
                                      ('X-OM-Import', 'preview')])
        U.WRITES = []
        try:
            reader, writer = await asyncio.open_unix_connection(str(self.ui_path))
            writer.write(head + csv)
            await writer.drain()
            status, headers, raw = await asyncio.wait_for(read_response(reader), 10)
            writer.close()
            writes, U.WRITES = U.WRITES, None
        finally:
            U.WRITES = None
        self.answers.append(raw.decode())
        self.assertEqual((status, headers['cache-control']), (200, ['no-store']), raw)
        self.assertEqual(json.loads(raw)['result']['counts']['duplicates_skipped'], 1)
        [sent] = [r for r in self.broker.requests if r['operation'] == 'pm.import']
        self.assertEqual(base64.b64decode(sent['csv_b64']), csv, 'the exact bytes, in one request')
        self.assertEqual((sent['mode'], sent['on_behalf']), ('preview', 'owner_ui'))
        self.assertEqual(set(writes), {str(self.h.config.state / 'journal.jsonl')})
        self.assertEqual(listing(self.h.config.downloads), [])

    async def test_the_owners_card_shows_both_values_and_its_confirm_carries_the_binding(self):
        cookie, csrf = await self.session()
        values = {'old_b64': om_pm_api.to_b64(PASSWORD), 'new_b64': om_pm_api.to_b64(PASSWORD)}
        self.broker.answers.update({'pm.proposal': {'ok': True, 'result': dict(PROPOSAL, binding=BINDING, **values)},
                                    'pm.confirm': {'ok': True, 'result': {'state': 'applied', 'account': ACCOUNT_ID,
                                                                          'revision': 7, 'sync': None}}})
        status, card = await self.api('POST', '/api/pm/proposal', {'proposal': PROPOSAL_ID}, cookie=cookie, csrf=csrf,
                                      keep=False)
        self.assertEqual((status, card['old']['value'], card['new']['value']), (200, PASSWORD, PASSWORD))
        self.assertNotIn(NONCE, json.dumps(card))
        shown = {'proposal': PROPOSAL_ID, 'decision': 'confirm', **SHOWN}
        self.assertEqual(await self.api('POST', '/api/pm/confirm', shown, cookie=cookie, csrf=csrf),
                         (200, {'ok': True, 'result': {'state': 'applied', 'account': ACCOUNT_ID, 'revision': 7,
                                                       'sync': None}}))
        [sent] = [r for r in self.broker.requests if r['operation'] == 'pm.confirm']
        self.assertEqual((sent['binding'], sent['channel'], sent['on_behalf']), (BINDING, 'ui', 'owner_ui'))
        # Only the owner's session confirms: no CSRF token, another origin, or a request from this machine (an agent).
        for kw in ({'cookie': cookie, 'origin': ORIGIN}, {'cookie': cookie, 'csrf': csrf, 'origin': 'https://evil.example'},
                   {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'forwarded_for': SETTINGS['self_addresses'][0]}):
            with self.subTest(kw=kw):
                status, _, _ = await self.call('POST', '/api/pm/confirm', body=json.dumps(shown).encode(),
                                               content_type='application/json', **kw)
                self.assertEqual(status, 403)
        self.assertEqual(len([r for r in self.broker.requests if r['operation'] == 'pm.confirm']), 1)

    async def test_a_private_code_reaches_the_pending_wait_once_and_the_relay_withdraws_its_prompt(self):
        cookie, csrf = await self.session()
        wait = await self.ctl.auth.register(kind='code', account='/personal/github/j3w1/', task_label='review PR 12',
                                            service_label='GitHub', account_label='j3w1',
                                            session=Session('s-flow', P('orca_agent')), target_id='T1', loader_id='L1')
        status, doc = await self.api('GET', '/api/auth/waits', cookie=cookie, csrf=csrf)
        self.assertEqual(doc['waits'], [{'request_id': wait.request_id, 'kind': 'code', 'state': 'pending',
                                         'service_label': 'GitHub', 'account_label': 'j3w1',
                                         'task_label': 'review PR 12', 'expires_at': iso(wait.expires)}])
        status, doc = await self.api('POST', '/api/auth/submit', {'request_id': wait.request_id, 'value': CODE},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (200, {'ok': True, 'result': {'request_id': wait.request_id,
                                                                      'state': 'delivered'}}))
        self.assertEqual((await wait.future).value, CODE)
        cancel = {'v': 1, 'op': 'auth.cancel', 'request_id': wait.request_id, 'reason': 'answered'}
        await self.h.until(lambda: cancel in self.h.relay.requests)
        status, doc = await self.api('POST', '/api/auth/submit', {'request_id': wait.request_id, 'value': CODE},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'not_pending'}))
        self.assertEqual(self.h.relay.requests.count(cancel), 1)

    async def test_a_reveal_and_a_write_go_through_the_broker_and_no_value_is_logged(self):
        cookie, csrf = await self.session()
        status, doc = await self.api('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['tree']['accounts'][0]['path']), (200, ACCOUNT))
        status, doc = await self.api('POST', '/api/pm/reveal', {'account': ACCOUNT, 'field': 'PASSWORD'},
                                     cookie=cookie, csrf=csrf, keep=False)
        self.assertEqual((status, doc), (200, {'ok': True, 'field': 'PASSWORD', 'value': PASSWORD}))
        write = {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD', 'value_b64': b64(PASSWORD),
                 'expected_version': 3}
        status, doc = await self.api('POST', '/api/pm/write', write, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['result']['version']), (200, 4))
        self.broker.answers['pm.get'] = {'ok': False, 'code': 'absent'}
        status, doc = await self.api('POST', '/api/pm/reveal', {'account': ACCOUNT, 'field': 'TOTP_SEED'},
                                     cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'absent'}))
        ui = {'on_behalf': 'owner_ui'}
        self.assertEqual(self.broker.requests, [
            {'operation': 'pm.tree', 'alias': 'password-manager', **ui},
            {'operation': 'pm.tree', 'alias': 'password-manager-dev', **ui},
            {'operation': 'pm.get', 'alias': 'password-manager', 'account': ACCOUNT, 'field': 'PASSWORD', **ui},
            {**write, 'operation': 'pm.write', 'alias': 'password-manager', **ui},
            {'operation': 'pm.get', 'alias': 'password-manager', 'account': ACCOUNT, 'field': 'TOTP_SEED', **ui}])
        self.assertEqual([(e['op'], e['principal'], e['outcome']) for e in self.h.journal() if e.get('op', '').startswith('pm.')],
                         [('pm.tree', 'owner_ui', 'ok'), ('pm.tree', 'owner_ui', 'ok'),
                          ('pm.get', 'owner_ui', 'ok'), ('pm.write', 'owner_ui', 'ok'),
                          ('pm.get', 'owner_ui', 'refused:absent')])

    async def test_a_write_whose_answer_was_lost_reaches_the_page_as_unknown(self):
        # PM-10: the page gets unknown_outcome, for which om-passwords.js has its unknown-outcome guidance (check before
        # writing again), never `unavailable` ("The vault is not available now").
        cookie, csrf = await self.session()
        write = {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD', 'value_b64': b64(PASSWORD),
                 'expected_version': 3}
        self.broker.answers['pm.write'] = ConnectionResetError(104, 'Connection reset by peer')
        status, doc = await self.api('POST', '/api/pm/write', write, cookie=cookie, csrf=csrf)
        self.assertEqual(doc, {'ok': False, 'code': 'unknown_outcome'})
        self.assertRegex((ROOT / 'kit/browser/ui/static/om-passwords.js').read_text(),
                         r"unknown_outcome: 'The vault did not answer: this write may or may not have been applied")
        self.assertEqual([(e['op'], e['outcome']) for e in self.h.journal() if e.get('op', '').startswith('pm.')],
                         [('pm.write', 'refused:unknown_outcome')])


class StableRemovalTests(unittest.TestCase):
    def test_dev_certificate_accept_list_and_revoke_use_the_account_partition(self):
        # Function review B4; adapted from broker_probe.py, with a private literal so no DNS/network is needed.
        from test_pm_store import StoreCase, new_account, DEV
        from types import SimpleNamespace
        case = StoreCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        host = '192.168.99.20'
        account = new_account(path='/lan/nas/user1/', partition='dev', passwords=(), origins=('https://' + host,))
        case.seed(account, partition='dev')
        opened = [False]

        async def look(tab):
            return {'interstitial': not opened[0], 'host': host, 'leaf_sha256': 'a' * 64,
                    'error': 'net::ERR_CERT_AUTHORITY_INVALID'}

        async def accounts(host, principal):
            return ([dict(account, alias=DEV)], [])

        async def apply(*args, **kw):
            opened[0] = True
            return {'proceeded': True, 'why': None}

        ctl = SimpleNamespace(config=SimpleNamespace(downloads=case.base), control=SimpleNamespace(epoch=1),
                              journal=lambda **kw: None)
        ctl.certs = server.Certs(ctl)
        ctl.certs.look, ctl.certs.accounts, ctl.certs.apply = look, accounts, apply
        facade = F.UiFacade(ctl, broker=lambda req: case.call('owner_ui', req))

        async def exercise():
            accepted = await facade.cert_accept('T1', account['id'])
            self.assertEqual(accepted['account']['alias'], DEV)
            listed = (await facade.pm_cert_list())['accounts']
            self.assertEqual([(a['id'], a['alias'], a['partition']) for a in listed], [(account['id'], DEV, 'dev')])
            self.assertEqual(len(listed[0]['cert_exceptions']), 1)
            result = await facade.pm_cert_revoke(account['id'], host)
            self.assertEqual(result['removed'], 1)
            self.assertEqual((await facade.pm_cert_list())['accounts'], [])

        asyncio.run(exercise())
        self.assertEqual(case.account(account['id'], partition='dev')['cert_exceptions'], [])

    def test_a_moved_selected_account_is_removed_and_the_replacement_at_its_old_path_is_untouched(self):
        # Function review B2; the review's broker_probe.py scenario, through the real server parser/facade/store.
        from test_pm_store import StoreCase, PROD
        case = StoreCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.seed()
        path = '/web/example-test/user1/'
        original = case.write('owner_ui', 'add_account', account=path, record={'label': 'Selected'})
        stale = {'action': 'remove_account', 'account': original['account_id'],
                 'displayed_path': path, 'confirm': path}
        case.write('orca_agent', 'move_account', account=original['account_id'], to='/web/example-test/moved/')
        replacement = case.write('orca_agent', 'add_account', account=path, record={'label': 'Replacement'})
        from types import SimpleNamespace
        ctl = SimpleNamespace(config=SimpleNamespace(downloads=case.base), control=SimpleNamespace(epoch=1),
                              journal=lambda **kw: None)
        facade = F.UiFacade(ctl, broker=lambda req: case.call('owner_ui', req))
        removed = asyncio.run(facade.pm_write(ui_server.pm_request(stale)))
        self.assertEqual(removed['account_id'], original['account_id'])
        remaining = case.call('owner_ui', {'operation': 'pm.accounts', 'alias': PROD})['accounts']
        self.assertNotIn(original['account_id'], [a['id'] for a in remaining])
        self.assertIn(replacement['account_id'], [a['id'] for a in remaining])


if __name__ == '__main__':
    unittest.main()
