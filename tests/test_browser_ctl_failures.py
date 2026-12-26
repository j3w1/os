"""Mocked. Failure handlers of the OM Browser controller, asserted directly on the real methods.

Repeated coverage runs for PES #179's guardrail found four kit lines, in three exception handlers, that the suite ran
on main but no longer ran after the slow-test changes; the cause was not established. Each handler is asserted here
with a fake desktop or engine, so its behaviour no longer depends on another test happening to reach it.
"""
import asyncio
import os
import pathlib
import socket
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401  (first: guards pwd and the network)
from ce_browser_ctl import desktop, server
from ce_browser_ctl.engine import EngineError, EngineUnavailable


def run(coro):
    return asyncio.run(coro)


class DesktopClipboardClearTests(unittest.TestCase):
    """desktop.Desktop.clipboard_clear: each selection is cleared on its own and a failure is named."""

    def test_a_selection_whose_clearing_raises_is_named_by_its_error_and_the_other_is_still_cleared(self):
        for failing in ('clipboard', 'primary'):
            with self.subTest(failing=failing):
                calls = []

                async def runner(argv, *, stdin=None, failing=failing, **kw):
                    selection = argv[argv.index('-selection') + 1]
                    calls.append(selection)
                    if selection == failing:
                        raise OSError('xclip could not start')
                    return 0, b'', b''

                failed = run(desktop.Desktop(None, runner=runner).clipboard_clear())
                self.assertEqual(failed, {failing: 'OSError'})
                self.assertEqual(calls, ['clipboard', 'primary'], 'each selection is tried, whichever one fails')

    def test_a_refusing_tool_is_named_by_its_refusal_code(self):
        async def runner(argv, *, stdin=None, **kw):
            return (1, b'', b'no display') if argv[argv.index('-selection') + 1] == 'clipboard' else (0, b'', b'')

        self.assertEqual(run(desktop.Desktop(None, runner=runner).clipboard_clear()), {'clipboard': 'desktop_failed'})

    def test_each_xclip_call_gets_the_given_timeout(self):
        seen = []

        async def runner(argv, *, stdin=None, timeout=10.0, **kw):
            seen.append(timeout)
            return 0, b'', b''

        self.assertEqual(run(desktop.Desktop(None, runner=runner).clipboard_clear(timeout=2.0)), {})
        self.assertEqual(seen, [2.0, 2.0])


class ControllerClearClipboardTests(unittest.TestCase):
    """server.Controller.clear_clipboard with a desktop that raises: a bounded retry, then agents continue (#335 L1)."""

    def controller(self, clear, reach=(True, None)):
        logged, slept = [], []

        async def display_reachable(timeout=1.0):
            return reach

        stub = types.SimpleNamespace(desktop=types.SimpleNamespace(clipboard_clear=clear,
                                                                   display_reachable=display_reachable),
                                     log=logged.append, clipboard_failed=None, clear_state={'state': 'pending'},
                                     _clear_generation=0,
                                     display_state={'reachable': None}, CLEAR_DELAYS=server.Controller.CLEAR_DELAYS)
        stub.clear_clipboard = types.MethodType(server.Controller.clear_clipboard, stub)
        stub.probe_display = types.MethodType(server.Controller.probe_display, stub)

        async def sleep(delay):
            slept.append(delay)
        return stub, logged, slept, sleep

    def test_a_desktop_that_raises_is_retried_within_the_bound_then_agents_continue(self):
        broken, timeouts = True, []

        async def clear(*, timeout=None):
            timeouts.append(timeout)
            if broken:
                raise RuntimeError('display gone')
            return {}

        ctl, logged, slept, sleep = self.controller(clear, reach=(False, 'x11_folder_missing'))
        with patch.object(server.asyncio, 'sleep', sleep):
            self.assertFalse(run(ctl.clear_clipboard('after the owner\'s control')))
        self.assertEqual(len(timeouts), len(server.Controller.CLEAR_DELAYS), 'one attempt per bounded delay')
        self.assertEqual(set(timeouts), {server.CLEAR_TIMEOUT}, 'every xclip call is bounded')
        self.assertEqual(slept, [d for d in server.Controller.CLEAR_DELAYS if d])
        self.assertEqual(ctl.clipboard_failed, 'clipboard (RuntimeError), primary (RuntimeError)')
        self.assertEqual((ctl.clear_state['state'], ctl.clear_state['attempts']), ('failed', 4))
        self.assertEqual(ctl.display_state, {'reachable': False, 'reason': 'x11_folder_missing',
                                             'at': ctl.display_state['at']})
        self.assertEqual(len(logged), 1)
        self.assertIn('could not be cleared after the owner\'s control after 4 attempts', logged[0])
        self.assertIn('the display is unreachable (x11_folder_missing)', logged[0])
        self.assertIn('agents continue', logged[0])
        # Nothing refuses agents' input for it: the gate is gone, and its refusal code with it.
        self.assertFalse(hasattr(server.Controller, '_clipboard_gate'))
        broken = False
        with patch.object(server.asyncio, 'sleep', sleep):
            self.assertTrue(run(ctl.clear_clipboard('before an agent\'s input')))
        self.assertIsNone(ctl.clipboard_failed)
        self.assertEqual((ctl.clear_state['state'], ctl.clear_state['attempts']), ('ok', 1))

    def test_a_stale_failed_clear_never_overwrites_a_newer_one(self):
        """Review finding (review-1): a resume during a failing clear starts a second clear. The older one, still
        failing, must not publish its result (or crash building its log line) after the newer one succeeded."""
        broken = {'old'}

        async def clear(*, timeout=None):
            return {'clipboard': 'desktop_failed'} if 'old' in broken else {}

        async def go():
            ctl, logged, slept, sleep = self.controller(clear)
            gate, reached = asyncio.Event(), asyncio.Event()

            async def slow_probe(timeout=1.0):
                reached.set()
                await gate.wait()                  # the older clear waits here while the newer one runs
                return False, 'x11_folder_missing'
            ctl.desktop.display_reachable = slow_probe
            with patch.object(server.asyncio, 'sleep', sleep):
                old = asyncio.ensure_future(ctl.clear_clipboard('at the controller\'s start'))
                await reached.wait()                   # the older clear failed every attempt and is probing
                broken.clear()
                self.assertTrue(await ctl.clear_clipboard('after the owner\'s control'))
                gate.set()
                self.assertFalse(await old, 'the older clear still failed, as itself')
            return ctl, logged

        ctl, logged = run(go())
        self.assertIsNone(ctl.clipboard_failed, 'the newer, successful clear owns the state')
        self.assertEqual((ctl.clear_state['state'], ctl.clear_state['attempts']), ('ok', 1))
        self.assertEqual(logged, [], 'a superseded clear logs nothing')

    def test_every_order_of_an_overlapping_start_and_resume_clear_leaves_the_newest_result(self):
        """Lead condition (b): a resume during the start's clearing, for each result of each clearing and each order in
        which they finish. The newest result wins, a failed state always has a reason, only the newest logs, and nothing
        raises."""
        import itertools
        for old_ok, new_ok, old_first in itertools.product((True, False), repeat=3):
            with self.subTest(old_ok=old_ok, new_ok=new_ok, old_first=old_first):
                calls = []

                async def clear(*, timeout=None):
                    entered, release, ok = calls[len([c for c in calls if c[0].is_set()])]
                    entered.set()
                    await release.wait()
                    return {} if ok else {'clipboard': 'desktop_failed', 'primary': 'desktop_failed'}

                async def go():
                    ctl, logged, slept, sleep = self.controller(clear, reach=(False, 'x11_folder_missing'))
                    ctl.CLEAR_DELAYS = (0,)
                    for ok in (old_ok, new_ok):
                        calls.append((asyncio.Event(), asyncio.Event(), ok))
                    old = asyncio.ensure_future(ctl.clear_clipboard('at the controller\'s start'))
                    await calls[0][0].wait()
                    new = asyncio.ensure_future(ctl.clear_clipboard('after the owner\'s control'))
                    await calls[1][0].wait()
                    for index in ((0, 1) if old_first else (1, 0)):
                        calls[index][1].set()
                        await (old if index == 0 else new)
                    return ctl, logged, old.result(), new.result()

                ctl, logged, old_result, new_result = run(go())
                self.assertEqual((old_result, new_result), (old_ok, new_ok), 'each clearing returns its own result')
                self.assertEqual(ctl.clear_state['state'], 'ok' if new_ok else 'failed')
                if new_ok:
                    self.assertIsNone(ctl.clipboard_failed)
                    self.assertNotIn('reason', ctl.clear_state)
                    self.assertEqual(logged, [])
                else:
                    self.assertEqual(ctl.clear_state['reason'], 'clipboard (desktop_failed), primary (desktop_failed)')
                    self.assertEqual(ctl.clipboard_failed, ctl.clear_state['reason'])
                    self.assertEqual(len(logged), 1)
                    self.assertIn('after the owner\'s control', logged[0], 'only the newest clearing logs')

    def test_the_worst_case_wait_for_agents_is_bounded_to_twenty_seconds(self):
        # Each attempt runs two xclip calls (clipboard, primary), each bounded by CLEAR_TIMEOUT; a failure then runs
        # the display probe, bounded by PROBE_TIMEOUT. Agents' input waits for all of it, and no longer.
        worst = (sum(server.Controller.CLEAR_DELAYS) + len(server.Controller.CLEAR_DELAYS) * 2 * server.CLEAR_TIMEOUT
                 + server.PROBE_TIMEOUT)
        self.assertLessEqual(worst, 20.0)
        self.assertGreaterEqual(len(server.Controller.CLEAR_DELAYS), 2, 'a failure is tried again')
        self.assertEqual(server.Controller.CLEAR_DELAYS[0], 0, 'the first attempt is at once')


class FakeChild:
    """An xclip child under Desktop._run: communicate() blocks until released; after a kill its exit readback (wait())
    can be held, as review-1 completion 2 did to show replaced clearings piling up."""
    started = []

    def __init__(self, hold_exit):
        self.returncode, self.hold_exit, self.release = None, hold_exit, asyncio.Event()
        FakeChild.started.append(self)

    async def communicate(self, stdin=None):
        await self.release.wait()
        self.returncode = 0
        return b'', b''

    def kill(self):
        pass

    async def wait(self):
        await self.hold_exit.wait()
        self.returncode = -9
        return self.returncode


def single_flight_stub(clear=None, tmp=None):
    """The real clearing model of server.Controller on a stub: request_clear, its runner, the gate and the real Control."""
    from ce_browser_ctl.control import Control
    stub = types.SimpleNamespace(
        log=lambda line: None, clipboard_failed=None, clear_state={'state': 'pending'}, display_state={'reachable': None},
        CLEAR_DELAYS=(0,), CLEAR_WAIT_CAP=server.Controller.CLEAR_WAIT_CAP, _clear_generation=0, _clear_requests=0,
        _clear_done=0, _clear_when='', _clear_runner=None, _clear_gate=None, _tasks=set(),
        control=Control(pathlib.Path(tmp) / 'control.json'))
    if clear is not None:
        async def display_reachable(timeout=1.0):
            return True, None
        stub.desktop = types.SimpleNamespace(clipboard_clear=clear, display_reachable=display_reachable)
    for name in ('clear_clipboard', 'probe_display', 'spawn_task', 'request_clear', '_run_clears', '_open_gate'):
        setattr(stub, name, types.MethodType(getattr(server.Controller, name), stub))
    return stub


class SingleFlightClearTests(unittest.TestCase):
    """The simplified model (lead rule after R1-R3): ONE single-flight clearing that runs again once when a newer request
    came while it ran, and ONE gate, 'latest requested clear done', which agents' input waits on, within 20 s."""

    def test_requests_during_a_clearing_never_start_another_and_nothing_accumulates(self):
        """R3 / condition (c), with the real Desktop._run and only subprocess creation mocked: while a clearing's child
        hangs (and its exit readback is held), more requests start no clearing, child or gate; they coalesce into one
        more clearing after it."""
        async def go():
            FakeChild.started = []
            hold = asyncio.Event()

            async def spawn(*argv, **kw):
                return FakeChild(hold)
            with tempfile.TemporaryDirectory() as t:
                real = desktop.Desktop(types.SimpleNamespace(home=pathlib.Path(t)), display=':47')
                real.x11_dir = pathlib.Path(t)
                stub = single_flight_stub(tmp=t)
                stub.desktop = real
                with patch.object(desktop.asyncio, 'create_subprocess_exec', spawn):
                    gate = stub.request_clear('at the controller\'s start')
                    for _ in range(5):
                        await asyncio.sleep(0)
                    self.assertEqual(len(FakeChild.started), 1, 'the first clearing runs its first xclip')
                    for _ in range(8):
                        self.assertIs(stub.request_clear('after the owner\'s control'), gate, 'one gate')
                        await asyncio.sleep(0)
                    self.assertEqual(len(FakeChild.started), 1, 'no other clearing or child started')
                    self.assertEqual([task for task in stub._tasks if not task.done()], [stub._clear_runner])
                    self.assertEqual(stub.control.pending, {gate})
                    while not gate.done():                 # release each xclip as it starts: this run, then one more
                        for child in FakeChild.started:
                            child.release.set()
                        await asyncio.sleep(0)
                    self.assertEqual(len(FakeChild.started), 4, 'two clearings in all: the running one and one more')
                    self.assertEqual(stub._clear_done, stub._clear_requests)
                    self.assertEqual(stub.clear_state['state'], 'ok')
                    await asyncio.sleep(0)                   # the gate's done callback leaves Control.pending
                    self.assertEqual(stub.control.pending, set())
                    hold.set()
        run(go())

    def test_input_already_waiting_is_admitted_by_the_latest_clear_only(self):
        """R2 / condition (a): input that was waiting before newer requests runs as soon as the latest requested
        clearing is done, and the gate never opens early for an older one."""
        from ce_browser_ctl.control import Session
        from ce_browser_ctl.peers import Principal

        async def go():
            releases = []

            async def clear(*, timeout=None):
                release = asyncio.Event()
                releases.append(release)
                await release.wait()
                return {}

            with tempfile.TemporaryDirectory() as t:
                stub = single_flight_stub(clear, t)
                gate = stub.request_clear('at the controller\'s start')
                await asyncio.sleep(0)
                ran = asyncio.Event()

                async def fn():
                    ran.set()
                    return 'ok'
                agent = Session('a', Principal('orca_agent', 'ORCA_AGENT', os.getuid(), os.getpid()), 'agent A')
                waiting = asyncio.ensure_future(stub.control.run_input(agent, 'open a tab', fn))
                await asyncio.sleep(0)
                stub.request_clear('after the owner\'s control')
                releases[0].set()                          # the older clearing ends: the latest is not done yet
                for _ in range(10):
                    await asyncio.sleep(0)
                self.assertFalse(gate.done())
                self.assertFalse(ran.is_set(), 'input waits for the latest requested clearing')
                self.assertEqual(len(releases), 2, 'the newer request runs once, after the running clearing')
                releases[1].set()
                self.assertEqual(await asyncio.wait_for(waiting, 2), 'ok')
                self.assertEqual(stub._clear_runner.done(), True)
        run(go())

    def test_a_clearing_that_never_ends_still_admits_input_at_the_cap(self):
        """The 20 s bound holds even when a newer request waits behind a clearing that does not finish: the gate opens
        CLEAR_WAIT_CAP after it was made and agents continue; the clearing goes on in the background."""
        async def go():
            async def clear(*, timeout=None):
                await asyncio.Event().wait()

            with tempfile.TemporaryDirectory() as t:
                stub = single_flight_stub(clear, t)
                stub.CLEAR_WAIT_CAP = 0.05
                started = time.monotonic()
                gate = stub.request_clear('after the owner\'s control')

                async def agent_wait():                   # Control.run_input's wait for pending work
                    while stub.control.pending:
                        await asyncio.wait(set(stub.control.pending))
                await asyncio.wait_for(agent_wait(), 2)
                self.assertTrue(gate.done())
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertFalse(stub._clear_runner.done(), 'the clearing itself is not cut short')
                newer = stub.request_clear('after the owner\'s control')
                self.assertIsNot(newer, gate, 'a request after the cap waits on a new gate, with its own cap')
                stub._clear_runner.cancel()
        run(go())

    def test_a_clearing_that_ends_after_the_cap_still_publishes_its_final_state_once(self):
        """Lead addition: after the cap opened the gate, the clearing goes on; when it ends it publishes its result and
        logs once, so status never stays 'pending'."""
        for ok in (False, True):
            with self.subTest(ok=ok):
                async def go():
                    release, logged = asyncio.Event(), []

                    async def clear(*, timeout=None):
                        await release.wait()
                        return {} if ok else {'clipboard': 'desktop_failed'}

                    with tempfile.TemporaryDirectory() as t:
                        stub = single_flight_stub(clear, t)
                        stub.log = logged.append
                        stub.CLEAR_WAIT_CAP = 0.05
                        gate = stub.request_clear('after the owner\'s control')
                        await asyncio.wait_for(asyncio.shield(gate), 2)
                        self.assertEqual(stub.clear_state['state'], 'pending', 'agents continued; the clearing runs on')
                        release.set()
                        await asyncio.wait_for(stub._clear_runner, 2)
                        return stub, logged
                stub, logged = run(go())
                self.assertEqual(stub.clear_state['state'], 'ok' if ok else 'failed')
                self.assertEqual(stub._clear_done, stub._clear_requests)
                self.assertEqual(len(logged), 0 if ok else 1)
                if not ok:
                    self.assertEqual(stub.clear_state['reason'], 'clipboard (desktop_failed)')

    def test_the_cap_is_the_pinned_twenty_seconds(self):
        self.assertEqual(server.Controller.CLEAR_WAIT_CAP, 20.0)


class DisplayProbeTests(unittest.TestCase):
    """desktop.Desktop.display_reachable: the X folder and socket the unit's bind gives, a bounded connect, no X bytes."""

    def probe(self, folder, display=':47'):
        d = desktop.Desktop(None, display=display)
        d.x11_dir = pathlib.Path(folder)
        return run(d.display_reachable(timeout=1.0))

    def test_a_missing_folder_a_missing_socket_and_a_refused_connect_are_named(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(self.probe(pathlib.Path(t) / 'gone'), (False, 'x11_folder_missing'))
            self.assertEqual(self.probe(t), (False, 'x_socket_missing'))
            (pathlib.Path(t) / 'X47').write_text('')
            self.assertEqual(self.probe(t), (False, 'x_socket_missing'), 'a file that is not a socket')
            os.unlink(pathlib.Path(t) / 'X47')
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(str(pathlib.Path(t) / 'X47'))
            s.close()                                   # a socket file nobody listens on
            self.assertEqual(self.probe(t), (False, 'connect_failed:ECONNREFUSED'))
            self.assertEqual(self.probe(t, display='bogus'), (False, 'no_display'))

    def test_a_listening_display_is_reachable_and_receives_no_bytes(self):
        with tempfile.TemporaryDirectory() as t:
            server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server_sock.bind(str(pathlib.Path(t) / 'X48'))
            server_sock.listen(1)
            try:
                self.assertEqual(self.probe(t, display=':48'), (True, None))
                conn, _ = server_sock.accept()
                conn.settimeout(2)
                self.assertEqual(conn.recv(16), b'', 'the probe closes without sending any X protocol bytes')
                conn.close()
            finally:
                server_sock.close()

    def test_a_connect_that_does_not_finish_is_bounded(self):
        async def stuck(sock, address):
            await asyncio.sleep(30)

        with tempfile.TemporaryDirectory() as t:
            server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server_sock.bind(str(pathlib.Path(t) / 'X47'))
            server_sock.listen(1)
            try:
                d = desktop.Desktop(None, display=':47')
                d.x11_dir = pathlib.Path(t)

                async def go():
                    loop = asyncio.get_running_loop()
                    with patch.object(loop, 'sock_connect', stuck):
                        started = time.monotonic()
                        result = await d.display_reachable(timeout=0.2)
                        return result, time.monotonic() - started
                result, took = run(go())
                self.assertEqual(result, (False, 'connect_timeout'))
                self.assertLess(took, 2.0)
            finally:
                server_sock.close()


class CheckCeExtensionTests(unittest.TestCase):
    """server.Controller.check_ce_extension keeps the native host suspect while the engine cannot list extensions."""

    def test_an_engine_that_cannot_list_extensions_leaves_the_native_host_suspect(self):
        for error in (EngineError(-32002, 'failed'), EngineUnavailable('stopped', sent=True), TimeoutError()):
            with self.subTest(error=type(error).__name__):
                marks = []

                async def call(method, params, timeout=None, error=error):
                    self.assertEqual((method, timeout), ('ext.list', 15))
                    raise error

                stub = types.SimpleNamespace(native_suspect=True, engine=types.SimpleNamespace(call=call),
                                             mark_native_suspect=marks.append)
                self.assertIsNone(run(server.Controller.check_ce_extension(stub)))
                self.assertEqual(marks, [], 'nothing is cleared without a listing')
                self.assertIs(stub.native_suspect, True, 'the native host stays refused while the engine cannot list')


if __name__ == '__main__':
    unittest.main()
