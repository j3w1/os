"""The engine child (kit/browser/engine): one process at a time, the only client of the CDP socket.

EngineProcess speaks the engine's newline-delimited JSON-RPC 2.0 over its stdin and stdout; its
stderr (method names, fixed reasons and the host of a page that crashed or blocks the attach, never
parameters) goes to the journal of this unit.

Engine supervises it:
- start `node engine.js --modules DIR` with NODE_OPTIONS empty and an environment built from nothing;
- engine.init on the launcher's socket. connect_failed (the browser is stopped, or still starting) is
  retried with backoff; connect_blocked means a JavaScript dialog was open when the engine attached
  (or a page hung; the engine itself opens a crashed page again, once per connect):
  only a person can close it in the viewer, so the blocking pages are shown in status and init is
  tried again every few seconds; modules_missing waits for a release to install the dependencies;
- exit 3 (the CDP connection was lost: the browser restarted) and a crash are restarted with backoff.
  Each new connection is an engine reconnect for the control epoch.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import sys
import time


#: The largest line either side writes: a full-page screenshot inside an MCP answer is tens of MiB.
MAX_LINE = 256 * 1024 * 1024
BACKOFF = (1, 2, 5, 10, 30)
BLOCKED_RETRY = 5
FAILED_RETRY = 60
#: A connection that lasted this long resets the backoff.
STABLE = 60
EXIT_USAGE, EXIT_CONNECTION_LOST = 2, 3


class EngineError(Exception):
    """The engine answered with an error: refused (nothing done), failed (attempted) or another JSON-RPC error."""

    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code, self.data = code, data if isinstance(data, dict) else {}

    @property
    def kind(self) -> str:
        return {-32000: 'not_connected', -32001: 'refused', -32002: 'failed'}.get(self.code, 'error')

    @property
    def reason(self) -> str:
        return str(self.data.get('refusal') or self.data.get('reason') or self.data.get('state') or self.kind)


class EngineUnavailable(Exception):
    """No connected engine: before the call was sent (`sent` False) or while it ran (outcome unknown)."""

    def __init__(self, state: str, sent: bool = False):
        super().__init__('the browser engine is ' + state)
        self.state, self.sent = state, sent


def engine_env(config) -> dict:
    """The child's environment, from nothing: no NODE_OPTIONS (the engine cannot undo it once Node started),
    no DEBUG switches, no proxy or preload variables of whoever started the controller."""
    return {'PATH': '/usr/bin', 'HOME': str(config.home), 'LANG': 'C.UTF-8', 'NODE_OPTIONS': ''}


class EngineProcess:
    def __init__(self, argv: list, env: dict, on_event, log=None):
        self.argv, self.env, self.on_event = argv, env, on_event
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.ids = itertools.count(1)
        self.pending: dict = {}
        self.proc = None
        self.closed = False
        self._tasks: list = []

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self.env, limit=MAX_LINE, cwd='/')
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._stderr())]

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    async def _read(self):
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.log('<4>ce-browser-engine wrote a line that is not JSON; ignored')
                    continue
                if not isinstance(msg, dict):
                    continue
                if 'id' in msg and msg.get('id') in self.pending:
                    future = self.pending.pop(msg['id'])
                    if not future.done():
                        future.set_result(msg)
                elif isinstance(msg.get('method'), str) and 'id' not in msg:
                    try:
                        self.on_event(msg['method'], msg.get('params') or {})
                    except Exception as e:      # an event handler must never stop the reader
                        self.log('<3>ce-browser-controller: event handler failed: ' + type(e).__name__)
        except (asyncio.LimitOverrunError, ValueError):
            self.log('<3>ce-browser-engine wrote a line over the limit; the engine is restarted')
            self.kill()
        finally:
            self.closed = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(EngineUnavailable('gone', sent=True))
            self.pending.clear()

    async def _stderr(self):
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self.log(line.decode('utf-8', 'replace').rstrip()[:2000])

    async def call(self, method: str, params: dict | None = None, timeout: float | None = 60.0):
        if self.closed or self.proc is None or self.proc.stdin.is_closing():
            raise EngineUnavailable('gone')
        ident = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            self.proc.stdin.write((json.dumps({'jsonrpc': '2.0', 'id': ident, 'method': method,
                                               'params': params or {}}) + '\n').encode())
            await asyncio.wait_for(self.proc.stdin.drain(), timeout)
        except (ConnectionError, RuntimeError):
            self.pending.pop(ident, None)
            raise EngineUnavailable('gone', sent=True) from None
        except BaseException:
            self.pending.pop(ident, None)
            raise
        try:
            msg = await asyncio.wait_for(future, timeout)
        except BaseException:
            self.pending.pop(ident, None)
            raise
        if 'error' in msg:
            err = msg['error'] if isinstance(msg['error'], dict) else {}
            raise EngineError(err.get('code', -32603), str(err.get('message', 'error'))[:300], err.get('data'))
        return msg.get('result')

    async def wait(self) -> int:
        rc = await self.proc.wait()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        return rc

    def kill(self):
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass

    async def shutdown(self, timeout: float = 10.0):
        """Ask the engine to disconnect (it never closes the browser), then make sure it is gone."""
        if self.proc is None:
            return
        if self.proc.returncode is None and not self.closed:
            try:
                await self.call('engine.shutdown', {}, timeout=timeout)
            except (EngineError, EngineUnavailable, TimeoutError):
                pass
        try:
            if self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), timeout)
        except TimeoutError:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.kill()
                await self.proc.wait()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class Engine:
    """The supervisor: keeps one engine connected, says what state it is in, and tells the controller when a
    connection begins (on_connected) or ends (on_disconnected)."""

    def __init__(self, config, allowed_tools, *, on_event, on_connected, on_disconnected, spawn=EngineProcess,
                 log=None, clock=time.monotonic):
        self.config, self.allowed_tools = config, sorted(allowed_tools)
        self.on_event, self.on_connected, self.on_disconnected = on_event, on_connected, on_disconnected
        self.spawn, self.clock = spawn, clock
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.state, self.detail = 'stopped', ''
        self.generation = 0
        self.proc: EngineProcess | None = None
        self.info: dict = {}
        self.blocked: list = []
        self.restarts, self.last_exit, self.since = 0, None, None
        self.stopping = False
        self._failures = 0
        self._wake = asyncio.Event()

    def argv(self) -> list:
        return [str(self.config.node), str(self.config.engine), '--modules', str(self.config.engine_modules), '--verbose']

    def init_params(self) -> dict:
        state = self.config.state
        return {'endpoint': self.config.cdp_endpoint, 'downloads_dir': str(self.config.downloads),
                'output_dir': str(state / 'engine/output'), 'cache_dir': str(state / 'engine/cache'),
                'allowed_tools': self.allowed_tools, 'connect_timeout_ms': self.config.connect_timeout_ms}

    def _event(self, method: str, params: dict):
        if method == 'event.connection' and params.get('state') == 'blocked':
            self.blocked = [{k: t.get(k) for k in ('target_id', 'url', 'title')}
                            for t in params.get('targets') or [] if isinstance(t, dict)][:20]
        self.on_event(method, params)

    def _set(self, state: str, detail: str = ''):
        self.state, self.detail, self.since = state, detail, time.time()

    async def run(self):
        while not self.stopping:
            self.generation += 1
            self._set('starting')
            proc = self.spawn(self.argv(), engine_env(self.config), self._event, self.log)
            try:
                await proc.start()
            except OSError as e:
                self._set('failed', 'the engine could not start (' + type(e).__name__ + ')')
                await self._sleep(FAILED_RETRY)
                continue
            self.proc = proc
            delay = await self._connect(proc)
            if delay is not None:
                await proc.shutdown()
                self.proc = None
                await self._sleep(delay)
                continue
            connected_at = self.clock()
            self._set('connected')
            self.blocked = []
            await self._hook(self.on_connected, self.generation)
            rc = await proc.wait()
            self.proc = None
            self.last_exit = rc
            if self.stopping:
                break
            self.restarts += 1
            self._failures = 0 if self.clock() - connected_at >= STABLE else self._failures + 1
            what = ('the browser connection was lost' if rc == EXIT_CONNECTION_LOST
                    else 'the engine exited (' + str(rc) + ')')
            self._set('backoff', what)
            self.log('<4>ce-browser-controller: ' + what + '; restarting the engine')
            await self._hook(self.on_disconnected, self.generation, rc)
            await self._sleep(FAILED_RETRY if rc == EXIT_USAGE else self._backoff())
        self._set('stopped')

    async def _hook(self, fn, *args):
        try:
            await fn(*args)
        except Exception as e:          # the supervisor outlives any one connection's bookkeeping
            self.log('<3>ce-browser-controller: ' + getattr(fn, '__name__', 'hook') + ' failed: ' + type(e).__name__
                     + ': ' + str(e)[:200])

    async def _connect(self, proc) -> float | None:
        """engine.init; None when connected, otherwise how long to wait before the next try."""
        try:
            self.info = await proc.call('engine.init', self.init_params(),
                                        timeout=self.config.connect_timeout_ms / 1000 + 30)
            return None
        except EngineError as e:
            reason = e.reason
            if reason == 'connect_blocked':
                unresponsive = e.data.get('unresponsive') or []
                if unresponsive:
                    self.blocked = [{k: t.get(k) for k in ('target_id', 'url', 'title')}
                                    for t in unresponsive if isinstance(t, dict)][:20]
                self._set('blocked', 'a JavaScript dialog (or a hung or crashed page) blocks the engine: a person must '
                                     'close it in the viewer')
                return BLOCKED_RETRY
            if reason == 'modules_missing':
                self._set('failed', 'the installed engine dependencies are not the versions this engine needs (the '
                                    'engine\'s log names them; a release installs them)' if e.data.get('mismatch') is True
                          else 'the engine dependencies are not installed (a release installs them)')
                return FAILED_RETRY
            self._failures += 1
            self._set('backoff', 'the browser is not reachable (' + reason + ')')
            return self._backoff()
        except (EngineUnavailable, TimeoutError):
            self._failures += 1
            self._set('backoff', 'the engine did not answer engine.init')
            return self._backoff()

    def _backoff(self) -> float:
        return BACKOFF[min(self._failures, len(BACKOFF) - 1)]

    async def _sleep(self, seconds: float):
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except TimeoutError:
            pass

    def poke(self):
        """Retry now (a person closed the blocking dialog, or the browser was started)."""
        self._wake.set()

    async def call(self, method: str, params: dict | None = None, timeout: float | None = 60.0):
        proc = self.proc
        if self.state != 'connected' or proc is None:
            raise EngineUnavailable(self.state)
        return await proc.call(method, params, timeout)

    def restart(self, why: str):
        """Kill the engine (a call hung): its in-flight calls end, and run() connects a new one."""
        if self.proc is not None:
            self.log('<4>ce-browser-controller: restarting the engine: ' + why)
            self.proc.kill()

    async def stop(self):
        self.stopping = True
        self._wake.set()
        proc, self.proc = self.proc, None
        if proc is not None:
            await proc.shutdown()
        self._set('stopped')

    def status(self) -> dict:
        info = self.info if self.state == 'connected' else {}
        return {'state': self.state, 'detail': self.detail, 'generation': self.generation, 'restarts': self.restarts,
                'last_exit': self.last_exit, 'pid': self.proc.pid if self.proc else None,
                'blocking_pages': self.blocked,
                'browser_version': info.get('browser_version'), 'engine_version': info.get('engine_version'),
                'playwright_core': info.get('playwright_core'), 'playwright_mcp': info.get('playwright_mcp'),
                'protocol_version': info.get('protocol_version')}
