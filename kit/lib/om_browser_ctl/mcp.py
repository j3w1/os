"""MCP on control.sock: after `mcp.hello`, the connection is newline-delimited MCP JSON-RPC both ways,
and the controller is the agent's MCP server.

tools/list is the CE tools plus the engine's Playwright MCP tools the policy allows. Each agent
connection gets its own Playwright MCP session in the engine (mcp.open), which the controller drives
as an MCP client: it answers that server's own requests itself (ping, and roots/list with the
session's upload staging folder), and it forwards nothing of the agent's but tool calls that passed
the checks in tools.py.
"""
from __future__ import annotations

import asyncio
import collections
import itertools
import json
import secrets

from . import VERSION, files
from .control import Refused, sanitize_identity

PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')


def _instructions() -> str:
    import om_settings
    user = om_settings.core_snapshot()['linux_user']
    return (f'OM Browser: the owner\'s own Chromium ({user} profile), shared with the owner and other agents. Read '
            'browser_guide once before acting. Open your own tab (browser_tabs new); take browser_snapshot before '
            'you click; on stale_view or lease_held, observe or wait instead of retrying.')


class McpError(Exception):
    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code, self.data = code, data


def text_result(value, *, error: bool = False) -> dict:
    text = value if isinstance(value, str) else json.dumps(value, indent=1)
    return {'content': [{'type': 'text', 'text': text}], 'isError': error}


class FoldReadResult(dict):
    """Carry the exact phone observation to the MCP writer without serializing its scope."""

    def __init__(self, result, observation):
        super().__init__(result)
        self.observation = observation


class EngineSession:
    """The engine-side Playwright MCP session of one agent connection. It is opened on first use and again
    after every engine restart (a new engine generation has no sessions)."""

    def __init__(self, ctl, session, conn=None):
        self.ctl, self.session, self.conn = ctl, session, conn
        self.name: str | None = None
        self.generation: int | None = None
        self.lock = asyncio.Lock()
        self.ids = itertools.count(1)
        self.opens = itertools.count(1)
        # The native policy permits this prefix, but denies its parent directory listing.
        self.staging = ctl.config.uploads / ('session-' + secrets.token_hex(32))

    async def ensure(self):
        async with self.lock:
            engine = self.ctl.engine
            if self.name is not None and self.generation == engine.generation and engine.state == 'connected':
                return
            self._forget()
            # A new Playwright session has no current tab and no refs of the old one: the agent chooses its tab
            # and looks at the page again.
            self.session.tab_generation = None
            self.session.page_epoch = self.session.dialog_epoch = self.session.chooser_epoch = None
            self.generation = engine.generation
            # A name of its own for every open: a failed or abandoned open never blocks the next one.
            self.name = self.session.id + '.' + str(engine.generation) + '.' + str(next(self.opens))
            self.staging.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.ctl.engine_sessions[self.name] = self
            try:
                await engine.call('mcp.open', {'session': self.name}, timeout=30)
                response = await self.request('initialize', {
                    'protocolVersion': PROTOCOLS[1], 'capabilities': {'roots': {'listChanged': False}},
                    'clientInfo': {'name': 'om-browser-controller', 'version': VERSION}}, timeout=30)
                if not isinstance(response, dict) or 'result' not in response:
                    raise McpError(-32603, 'The browser engine did not start an MCP session.')
                await self.notify('notifications/initialized')
            except BaseException:
                failed, generation = self.name, self.generation
                self._forget()
                asyncio.get_running_loop().create_task(self._close_engine(failed, generation))
                raise

    async def _close_engine(self, name: str, generation: int):
        if generation == self.ctl.engine.generation and self.ctl.engine.state == 'connected':
            try:
                await self.ctl.engine.call('mcp.close', {'session': name}, timeout=10)
            except Exception:
                pass

    def _forget(self):
        if self.name is not None:
            self.ctl.engine_sessions.pop(self.name, None)
        self.name, self.generation = None, None

    async def request(self, method: str, params: dict, timeout: float | None, *, ident=None):
        message = {'jsonrpc': '2.0', 'id': next(self.ids) if ident is None else ident, 'method': method, 'params': params}
        result = await self.ctl.engine.call('mcp.message', {'session': self.name, 'message': message}, timeout=timeout)
        return (result or {}).get('response')

    async def notify(self, method: str, params: dict | None = None):
        message = {'jsonrpc': '2.0', 'method': method, **({'params': params} if params else {})}
        await self.ctl.engine.call('mcp.message', {'session': self.name, 'message': message}, timeout=30)

    def server_message(self, message: dict):
        """A request or notification from the engine's MCP server (event.mcp)."""
        if not isinstance(message, dict) or not isinstance(message.get('method'), str):
            return
        if 'id' in message:
            asyncio.get_running_loop().create_task(self._answer(message))
        elif message['method'] == 'notifications/tools/list_changed':
            pass        # the controller's own list is what agents see; it changes with the engine's cache
        elif self.conn is not None and message['method'] in ('notifications/progress', 'notifications/message'):
            asyncio.get_running_loop().create_task(self.conn.send(message))

    async def _answer(self, message: dict):
        method = message['method']
        if method == 'ping':
            reply = {'jsonrpc': '2.0', 'id': message['id'], 'result': {}}
        elif method == 'roots/list':
            # Upload inputs use this staging root. The engine independently confines every output filename to its private output folder.
            reply = {'jsonrpc': '2.0', 'id': message['id'],
                     'result': {'roots': [{'uri': self.staging.as_uri(), 'name': 'uploads'}]}}
        else:
            # Sampling, elicitation and anything else: the agent is never asked on the engine's behalf.
            reply = {'jsonrpc': '2.0', 'id': message['id'], 'error': {'code': -32601, 'message': 'Not supported'}}
        try:
            await self.ctl.engine.call('mcp.message', {'session': self.name, 'message': reply}, timeout=10)
        except Exception:
            pass

    async def close(self):
        name, generation = self.name, self.generation
        self._forget()
        if name is not None:
            await self._close_engine(name, generation)
        files.clear_staging(self.staging)


class McpConnection:
    def __init__(self, ctl, session, peer, reader, writer):
        self.ctl, self.session, self.peer = ctl, session, peer
        self.reader, self.writer = reader, writer
        self.engine = EngineSession(ctl, session, self)
        self.write_lock = asyncio.Lock()
        self.tasks: dict = {}
        self.sent: set = set()          # request ids whose call reached the engine: no longer cancellable
        self.client: dict = {}
        self.closed = False
        self.identity_updates = collections.deque()

    def begin_close(self):
        if self.closed:
            return
        self.closed = True

    async def send(self, message: dict, *, phone_stop_scope=None, app_route_scope=None):
        if self.closed:
            return
        async with self.write_lock:
            if self.closed:
                return
            if phone_stop_scope is not None:
                phone, stop_periods = phone_stop_scope
                result = message['result']
                observed = phone is self.ctl.fold and isinstance(result, FoldReadResult)
                if observed:
                    phone.control.tick()
                stopped = phone.control.mode == 'stopped' or phone.control.stop_periods != stop_periods
                if stopped and (not result.get('isError') or '_meta' in result):
                    resume = 'phone Resume' if phone is self.ctl.fold else 'Resume'
                    refusal = Refused('stopped', f'The owner stopped agents on {phone.name}. Observe again after {resume}.')
                    message = dict(message, result=text_result(refusal.payload(), error=True))
                elif observed and (self.session.closed or not phone.observation_current(result.observation)):
                    refusal = Refused('stale_view', 'The phone observation expired. Read the phone screen again.')
                    message = dict(message, result=text_result(refusal.payload(), error=True))
            if app_route_scope is not None and (not message['result'].get('isError') or '_meta' in message['result']):
                try:
                    self.ctl.phone_routes.check(*app_route_scope)
                except Refused as refusal:
                    message = dict(message, result=text_result(refusal.payload(), error=True))
            try:
                frame = (json.dumps(message) + '\n').encode()
                self.writer.write(frame)
                await self.writer.drain()
                result = message.get('result')
                if not self.closed and isinstance(result, FoldReadResult):
                    self.ctl.fold.publish_observation(result.observation)
            except (ConnectionError, RuntimeError):
                self.begin_close()

    async def notify(self, method: str, params: dict | None = None):
        await self.send({'jsonrpc': '2.0', 'method': method, **({'params': params} if params else {})})

    async def serve(self):
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    await self.send({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}})
                    continue
                if not isinstance(msg, dict):
                    await self.send({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid request'}})
                    continue
                method = msg.get('method')
                if isinstance(method, str) and 'id' in msg:
                    ident = msg['id']
                    key = json.dumps(ident)
                    if not isinstance(ident, (str, int)) or isinstance(ident, bool) or key in self.tasks:
                        await self.send({'jsonrpc': '2.0', 'id': ident if isinstance(ident, (str, int)) else None,
                                         'error': {'code': -32600, 'message': 'Invalid or duplicate request id'}})
                        continue
                    task = asyncio.get_running_loop().create_task(self._request(msg))
                    self.tasks[key] = task
                    task.add_done_callback(lambda t, k=key: self.tasks.pop(k, None) if self.tasks.get(k) is t else None)
                elif isinstance(method, str):
                    self._notification(msg)
        finally:
            self.begin_close()
            # Queued calls go; a call that reached the engine runs to its end (tool_timeout bounds it, and a hung input
            # restarts the engine), so the input lock and the lease are not freed under it: input stays one at a time.
            for key, task in list(self.tasks.items()):
                if key not in self.sent:
                    task.cancel()
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
            await self.engine.close()

    def _notification(self, msg: dict):
        if msg['method'] == 'notifications/om_browser/identity':
            now = self.ctl.control.clock()
            while self.identity_updates and now - self.identity_updates[0] >= 60:
                self.identity_updates.popleft()
            if len(self.identity_updates) >= 20:
                return
            self.identity_updates.append(now)
            params = msg.get('params')
            if isinstance(params, dict) and isinstance(params.get('identity'), dict):
                self.session.identity = sanitize_identity(params['identity'])
            return
        if msg['method'] == 'notifications/cancelled':
            ident = (msg.get('params') or {}).get('requestId')
            key = json.dumps(ident)
            # Input that already reached the engine runs to its end (the queue stays strict); queued input goes.
            if key in self.tasks and key not in self.sent:
                self.tasks[key].cancel()

    def mark_sent(self, ident):
        self.sent.add(json.dumps(ident))

    async def _request(self, msg: dict):
        ident, method, params = msg['id'], msg['method'], msg.get('params') or {}
        phone_stop_scope = app_route_scope = None
        if method == 'tools/call' and isinstance(params, dict):
            if params.get('name') == 'browser_phone':
                args = params.get('arguments')
                if isinstance(args, dict):
                    name = args.get('phone')
                    target = None
                    if args.get('action') == 'connect' and 'package' in args:
                        from .tools import app_phone_target
                        try:
                            target = app_phone_target(self.ctl, args)
                        except Refused:
                            target = None  # Let tools/call return its normal validation result.
                        if target is not None:
                            name, _, app_route_scope = target
                    phone = self.ctl.phones.get(name) if isinstance(name, str) else None
                    if phone is not None:
                        package = phone.connected_app
                        if package is not None and args.get('action') not in ('connect', 'setup_adb'):
                            app_route_scope = package, self.ctl.phone_routes.version(package)
                        if (args.get('action') in ('screenshot', 'ui_text')
                                or target is not None or phone is self.ctl.fold or app_route_scope is not None):
                            # Connect advances the epoch itself. Stop periods also catch a quick Stop and Resume.
                            phone_stop_scope = phone, phone.control.stop_periods
        try:
            result = await self._dispatch(method, params, ident)
            reply = {'jsonrpc': '2.0', 'id': ident, 'result': result}
        except McpError as e:
            reply = {'jsonrpc': '2.0', 'id': ident, 'error': {'code': e.code, 'message': str(e),
                                                                **({'data': e.data} if e.data is not None else {})}}
        except asyncio.CancelledError:
            return
        except Exception as e:      # never leave a request unanswered
            self.ctl.log('<3>om-browser-controller: ' + str(msg.get('method'))[:40] + ' failed: ' + type(e).__name__)
            reply = {'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32603, 'message': 'Internal error'}}
        finally:
            self.sent.discard(json.dumps(ident))
        if (phone_stop_scope is not None or app_route_scope is not None) and 'result' in reply:
            await self.send(reply, phone_stop_scope=phone_stop_scope, app_route_scope=app_route_scope)
        else:
            await self.send(reply)

    async def _dispatch(self, method: str, params, ident):
        if not isinstance(params, dict):
            raise McpError(-32602, 'Invalid params')
        if method == 'initialize':
            self.client = params.get('clientInfo') if isinstance(params.get('clientInfo'), dict) else {}
            asked = params.get('protocolVersion')
            return {'protocolVersion': asked if asked in PROTOCOLS else PROTOCOLS[0],
                    'capabilities': {'tools': {'listChanged': True}},
                    'serverInfo': {'name': self.ctl.config.instance.mcp_name,
                                   'title': self.ctl.config.instance.title, 'version': VERSION},
                    'instructions': _instructions()}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            listed = self.ctl.tool_list(self.session)
            if self.ctl.fold is not None:
                phone = next((tool for tool in listed if tool['name'] == 'browser_phone'), None)
                if phone is not None:
                    from .fold import UI_TEXT_FORMATS
                    schema = phone['inputSchema']
                    phone['inputSchema'] = {**schema, 'properties': {**schema['properties'],
                        'format': {'type': 'string', 'enum': list(UI_TEXT_FORMATS),
                                   'description': 'phone ADB ui_text format. Defaults to raw XML.'}}}
            return {'tools': listed}
        if method == 'tools/call':
            from . import tools
            return await tools.call(self.ctl, self, params, ident)
        if method in ('resources/list', 'resources/templates/list', 'prompts/list'):
            return {{'resources/list': 'resources', 'resources/templates/list': 'resourceTemplates',
                     'prompts/list': 'prompts'}[method]: []}
        if method == 'logging/setLevel':
            return {}
        raise McpError(-32601, 'Method not found')
