"""The controller process: the API socket, plain operations, status, and the wiring of everything else.

control.sock speaks newline-delimited JSON. A connection's first line decides what it is:

    {"v":1,"op":"mcp.hello","client":{...},"hints":{...}}   -> {"v":1,"ok":true,...}, then MCP both ways
    {"v":1,"op":"status"}                                    -> {"v":1,"ok":true,"status":{...}}

and a plain connection may send more requests, one per line. Plain operations by principal:

    status                                   every principal but the relay and the native host
    lease.acquire | renew | release | status the agents' principals (a plain connection is its own session)
    control.takeover | resume | stop_agents  the owner only: a takeover and a stop always win, model-free; a resume
                                             waits for the viewer panel's fill in progress, empties the display
                                             clipboard and advances the epoch (resume)
    control.stop_agents | resume             with phone "phone": the owner only, within that phone's control scope
                                             the untargeted Stop is an emergency Stop for Chromium and both phones;
                                             untargeted Takeover and Resume cover Chromium and the dev phone
    auth.deliver | fold.port_hint            the relay only
    native.*                                 the native host only: the CE extension's requests (native.py)

Logins (browser_login, login.py) run as controller tasks; the vault broker is reached through broker.py.

Exit codes: 0 after SIGTERM; 20 refused (run as root); 21 refused (no listening socket from systemd).
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import logging
import os
import re
import signal
import socket
import sys
import time

import ce_peer
import ce_browser_instances as instances
import ce_browser_launch as launch
from . import KIT, Config, VERSION, files, policy
from .auth import AuthRefused, AuthWaits, RelayClient
from .broker import Broker
from .certs import Certs
from .control import Control, REQUEST_TTL, Refused, Session, iso, plain_label, sanitize_identity, who
from .desktop import Desktop
from .engine import Engine, EngineError, EngineProcess, EngineUnavailable
from .fill import OwnerFill
from .journal import Journal, origin_of
from .login import Logins
from .mcp import EngineSession, McpConnection
from .native import Native
from .peers import AGENTS, SCOPE_RANK, Facts, PinnedPeer, Principal, check_agent_process, effective_scope
from .phone import ADB_SOCKET, Phone, PhoneRoutes
from .fold import FOLD, FoldPhone, FoldSpec
from .fold_vnc import FoldVnc

EXIT_ROOT, EXIT_NO_SOCKET = 20, 21
#: Refusals of an agent's extension folder itself (not of the moment): a registered one that gets one is uninstalled.
UNCHECKED_EXTENSION = frozenset({'extension_path', 'extension_manifest', 'extension_reserved', 'extension_file_access'})
#: Why the native host is not served after an agent's load took the CE extension's id and could not be undone.
SUSPECT = ('An agent\'s extension load took the OS Password Manager\'s id and could not be undone: the extension\'s native '
           'host is not served (it takes no save offer) until OM Browser restarts with the installed extension.')
#: Connections per principal, each its own pool: no principal's clients can crowd out another's, and the owner's
#: MCP sessions leave room for the owner's own takeover and stop.
CONNECTIONS = {'owner': 64, 'orca_agent': 64, 'coding_worker': 32, 'hermes': 16, 'relay': 8, 'native_host': 8,
               'root': 4}
MCP_SESSIONS = {'owner': 48, 'orca_agent': 64, 'coding_worker': 32, 'hermes': 16}
MAX_PLAIN_LINE = 1024 * 1024
MAX_MCP_LINE = 8 * 1024 * 1024
#: A plain connection says something within this long, or it is closed.
IDLE_TIMEOUT = 30
#: Timeout for the value-free password observation used by owner presence.
CHECK_TIMEOUT = 5
#: Each xclip call of a clipboard clearing finishes within this long (#335: a clearing never holds agents long).
CLEAR_TIMEOUT = 2.0
#: How often (in ticker seconds) the controller checks that a new X client can still reach its display.
DISPLAY_PROBE_EVERY = 60
#: The display probe's connect finishes within this long.
PROBE_TIMEOUT = 1.0
OWNER_CONTROL_OPS = frozenset({'control.takeover', 'control.resume', 'control.stop_agents'})
OWNER_OPS = frozenset({'status', 'lease.acquire', 'lease.renew', 'lease.release', 'lease.status'}) | OWNER_CONTROL_OPS
AGENT_OPS = frozenset({'status', 'lease.acquire', 'lease.renew', 'lease.release', 'lease.status'})
PLAIN_OPS = {'owner': OWNER_OPS, 'orca_agent': AGENT_OPS, 'coding_worker': AGENT_OPS, 'hermes': AGENT_OPS,
             'relay': frozenset({'auth.deliver', 'fold.port_hint'}), 'native_host': frozenset(), 'root': frozenset({'status'})}
LABEL = re.compile(r'[^\x20-\x7e]')
PAUSE_OPS = frozenset({'control.stop_agents', 'control.resume'})


def _read_kit_version() -> str | None:
    for path in (KIT / 'VERSION', KIT.parent / 'VERSION'):
        try:
            if path.is_file():
                text = path.read_text(encoding='utf-8').strip()
                if text:
                    return text
        except OSError:
            continue
    return None
def log(text: str):
    print(text, file=sys.stderr, flush=True)


class BrowserControl(Control):
    fold_control: Control | None = None

    def stop_agents(self, by: str) -> dict:
        # The emergency Stop reaches phone even if Chromium was already stopped and phone resumed separately.
        if self.fold_control is not None:
            self.fold_control.stop_agents(by)
        super().stop_agents(by)
        return self.state()


class Controller:
    #: The waits before each attempt to empty the display's selections: at once, then again within 3 s. With
    #: CLEAR_TIMEOUT per xclip call and the display probe after a failure, agents' input waits at most 20 s, after
    #: which it runs whatever the result (#335; the owner's rule: OM Browser never blocks agents).
    CLEAR_DELAYS = (0, 0.5, 1.0, 1.5)
    #: Agents' input waits for the latest requested clearing at most this long; then it runs, and the clearing goes on.
    CLEAR_WAIT_CAP = 20.0

    def __init__(self, config: Config | None = None, *, peer_factory=None, spawn=EngineProcess, relay=None,
                 desktop=None, log_fn=log, broker=None):
        self.config = config or Config()
        self.log = log_fn
        self.kit_version = _read_kit_version()
        self.plain_ops = PLAIN_OPS.copy()
        state = self.config.state
        self.control = BrowserControl(state / 'control.json', log=log_fn)
        self.journal = Journal(state / 'journal.jsonl')
        self.engine = Engine(self.config, policy.ENGINE_TOOLS, on_event=self._engine_event,
                             on_connected=self._connected, on_disconnected=self._disconnected, spawn=spawn, log=log_fn)
        self.auth = AuthWaits(relay or RelayClient(self.config.relay_socket), self.control.events,
                              observe=self._observe_tab, journal=self.journal)
        self.desktop = desktop or Desktop(self.config)
        # The vault broker (pm.*): logins, the extension's native host and the owner's private UI share this client.
        self.broker = broker or Broker()
        self.phone = Phone(self.config) if self.config.phone else None
        self.fold = (FoldPhone(self.config, self.auth, vnc=FoldVnc(self.config, self.config.fold, self.broker, log=log_fn, profile='saver'))
                     if self.config.fold is not None else None)
        self.phones = {phone.name: phone for phone in (self.phone, self.fold) if phone is not None}
        self.phone_routes = PhoneRoutes(state / 'phone-routes.json') if self.phones else None
        if self.phone is not None:
            self.control.listeners.append(self._browser_phone_change)
        if self.fold is not None:
            self.control.fold_control = self.fold.control
        self.logins = Logins(self)
        self.native = Native(self)
        self.owner_fill = OwnerFill(self)      # the owner's fill from the viewer's Password Manager panel
        self.certs = Certs(self)               # private-host certificate exceptions: the window flow and the guard
        self.extensions = files.ExtensionRegistry(state / 'extensions.json')
        # An agent's extension load in flight, or one that took the CE extension's id and could not be undone (kept
        # across restarts in native-suspect.json): the native host is not served meanwhile (tools.load_extension).
        self.extension_loads = 0
        self.extension_locks: dict = {}    # one copy and load at a time per extension folder (tools.load_extension)
        self.native_suspect = bool(files.read_json(state / 'native-suspect.json'))
        self._facts = None
        self.peer_factory = peer_factory or self._pin
        self.sessions: dict = {}
        self.connections: dict = {}
        self.engine_sessions: dict = {}
        cached = files.read_json(state / 'engine-tools.json', {}) or {}
        self.engine_tools = [t for t in cached.get('tools', []) if isinstance(t, dict) and t.get('name') in policy.ENGINE_TOOLS] \
            if isinstance(cached, dict) else []
        self.targets: dict = {}
        self.targets_known = False         # the open tabs were read since the engine (re)connected (reserved pages)
        self.dialogs: dict = {}
        self.downloads: dict = {}
        self.oscrypt = files.read_json(state / 'oscrypt.json')
        self.ids = itertools.count(1)
        self.started = time.time()
        self.connected_once = False
        self._open: dict = {}
        self._mcp_open: dict = {}
        self._tasks: set = set()
        self._stop = asyncio.Event()
        self._resume = None                # the owner's resume while it waits (resume)
        self._presence_check = None        # value-free typed-password observation for one absence episode
        self._check = None                 # a tab-list read the ticker started again
        self.clipboard_failed: str | None = None   # what the last clearing of the display's clipboard did not clear
        self.clear_state: dict = {'state': 'pending', 'attempts': 0}   # the last clearing, as status shows it
        self._clear_generation = 0         # the newest clearing; only it publishes clear_state (clear_clipboard)
        # One single-flight clearing (request_clear): requests counted, how many are done, the one runner, and the one
        # gate agents' input waits on, "the latest requested clearing is done" (or CLEAR_WAIT_CAP passed).
        self._clear_requests, self._clear_done, self._clear_when = 0, 0, ''
        self._clear_runner = None
        self._clear_gate = None
        self.display_state: dict = {'reachable': None}   # whether a new X client reaches the display (probe_display)
        self.control.listeners.append(self._advanced)
        self.control.absence_started = self._start_password_check
        self.control.sharing_changed = self._deliver_control_requests
        self.control.request_ended = self._control_request_ended
        self.control.deferred_ready = lambda request: self.spawn_task(self._deferred_request(request))

    # ---------- the owner's bound answers to agents' control requests ----------

    def _deliver_control_requests(self):
        if self.control.presence_state()['visible']:
            return
        for request in self.control.requests.values():
            if request.state == 'pending' and not request.telegram_attempted:
                request.telegram_attempted = True   # reserve before the first await: one card, including refusals
                self.spawn_task(self._control_card(request))

    def _control_request_ended(self, request, reason: str):
        self.auth.cancel(request.id, reason)

    async def _control_card(self, request):
        control = self.control
        if control.requests.get(request.session.id) is not request or request.state != 'pending':
            return
        try:
            wait = await self.auth.register(kind='control', session=request.session, request_id=request.id,
                                            agent_label=who(request.session), purpose_label=request.purpose,
                                            expires_in_s=max(30, min(900, int(REQUEST_TTL -
                                                                 (control.clock() - request.created)))))
        except AuthRefused:
            request.telegram = 'refused'
            if control.requests.get(request.session.id) is request:
                control.events.add('control', {'change': 'request', 'request': request.id,
                                               **request.session.describe(), 'telegram': 'refused'})
            return
        request.telegram = 'sent'
        if control.requests.get(request.session.id) is request:
            control.events.add('control', {'change': 'request', 'request': request.id,
                                           **request.session.describe(), 'telegram': 'sent'})
        try:
            await wait.future
            delivery = wait.take()
        except AuthRefused:
            return
        answer = {'approve': 'let', 'decline': 'not_now', 'defer': 'later'}[delivery.decision]
        try:
            await self.answer_request(request.id, answer, by='owner_telegram')
        except Refused:
            pass                            # an expired, disconnected or already answered request grants nothing

    async def answer_request(self, request_id: str, answer: str, *, by: str = 'owner_ui') -> dict:
        request = self.control.answer_request(request_id, answer, viewer=by == 'owner_ui', by=by)
        self.journal(op='control.request', principal=by, session=request.session.id, detail=answer,
                     outcome='ok', epoch=self.control.epoch)
        if answer == 'let':
            return await self.resume(by, reason='request', request=request)
        return self.control.state()

    async def _deferred_request(self, request):
        control = self.control
        if control.requests.get(request.session.id) is not request or request.state != 'deferred' \
                or request.deadline is None or control.clock() < request.deadline:
            return
        control.commit_request_resume(request)
        await self.resume('owner_request', reason='request', request=request)

    def _pin(self, sock) -> PinnedPeer:
        if self._facts is None:
            self._facts = Facts(instance=self.config.instance)  # the accounts' uids, resolved once
        return PinnedPeer(sock, self._facts)

    # ---------- background work ----------

    def spawn_task(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def ticker(self):
        n = 0
        while True:
            await asyncio.sleep(1)
            self.control.tick()
            for phone in self.phones.values():
                reason = phone.check_presence()
                if reason is not None:
                    self.journal(op='phone.owner.resume', principal='owner_presence', detail=phone.name, outcome='ok',
                                 epoch=phone.control.epoch)
            self.check_presence()
            self.auth.expire()
            idle = self._check is None or self._check.done()
            if idle and self.engine.state == 'connected' and not self.targets_known:
                # The tabs could not be read after a connection: until they are, agents' engine tools wait.
                self._check = self.spawn_task(self._read_targets_quietly())
            n += 1
            if n % DISPLAY_PROBE_EVERY == 1:
                self.spawn_task(self.probe_display())
            if n % 10 == 0:
                self.write_status()

    def write_status(self):
        try:
            files.atomic_json(self.config.state / 'status.json', {**self.status(), 'written_at': iso(time.time())})
        except OSError:
            pass

    # ---------- the epoch, the engine ----------

    def _advanced(self, reason: str):
        self.journal(op='epoch', detail=reason, epoch=self.control.epoch)
        if reason == 'resume':
            # What the owner pasted into the display through the viewer does not outlive the owner's control. Agents'
            # input waits for the latest requested clearing, at most CLEAR_WAIT_CAP; then it runs whatever the result.
            self.request_clear('after the owner\'s control')
            self.control.before_input(self.spawn_task(self.desktop.restore_size(still=lambda: self.control.mode == 'agents')))
        if reason in ('takeover', 'stop'):
            # A takeover keeps human-required steps and leaves a separate phone pairing wait in place.
            if reason == 'takeover':
                self.auth.cancel_all(reason, keep=('human', 'control'), keep_phone=True)
            else:
                self.auth.cancel_all(reason, keep=('control',))
            # Input that is running ends too: desktop input is killed, and an agent's call in the engine ends with the
            # engine, which restarts (the browser and its pages stay; the agent gets `unknown`).
            self.desktop.kill_all()
            if self.control.lock.locked() and self.engine.state == 'connected':
                proc = self.engine.proc
                self.engine.restart('the owner ' + ('took over' if reason == 'takeover' else 'stopped agents')
                                    + ' while an agent\'s input ran')
                if proc is not None:
                    self.control.before_owner_input(self.spawn_task(proc.wait()))

    def request_clear(self, when: str):
        """Ask for the display's selections to be emptied, and make agents' input wait for it. Single-flight (#335): one
        runner clears at a time and, when newer requests came while it ran, clears once more; nothing is cancelled, so
        at most one clearing and one xclip child exist. Agents' input waits on ONE gate, "the latest requested clearing
        is done", which also opens CLEAR_WAIT_CAP after it was made: agents always continue within 20 s."""
        self._clear_requests += 1
        self._clear_when = when
        if self._clear_gate is None or self._clear_gate.done():
            loop = asyncio.get_running_loop()
            self._clear_gate = gate = loop.create_future()
            self.control.before_input(gate)
            loop.call_later(self.CLEAR_WAIT_CAP, self._open_gate, gate)
        if self._clear_runner is None or self._clear_runner.done():
            self._clear_runner = self.spawn_task(self._run_clears())
        return self._clear_gate

    async def _run_clears(self):
        try:
            while self._clear_done < self._clear_requests:
                target = self._clear_requests
                await self.clear_clipboard(self._clear_when)
                self._clear_done = target
        finally:
            if self._clear_done >= self._clear_requests:
                self._open_gate(self._clear_gate)

    def _open_gate(self, gate):
        if gate is not None and not gate.done():
            gate.set_result(None)

    async def clear_clipboard(self, when: str) -> bool:
        """Empty the display's clipboard and primary selection, each on its own, trying again a bounded number of times
        (CLEAR_DELAYS, each xclip call within CLEAR_TIMEOUT). Hygiene, never a gate (#335): agents' input waits only
        for this bounded clearing and then runs, clipboard_get included (the owner's rules of 2026-10-19 and
        2026-11-01). What could not be emptied is kept in clipboard_failed and clear_state (status shows both) and
        logged once, with the display probe's answer: a lost X bind fails every attempt.

        In the controller only request_clear's single runner calls it, one clearing at a time. Overlapping calls stay
        consistent anyway: each keeps its result to itself, and only the newest one publishes the state and logs."""
        self._clear_generation = generation = self._clear_generation + 1
        self.clear_state = {'state': 'pending', 'attempts': 0}
        failed, attempts = {}, 0
        for attempts, delay in enumerate(self.CLEAR_DELAYS, 1):
            if delay:
                await asyncio.sleep(delay)
            try:
                failed = await self.desktop.clipboard_clear(timeout=CLEAR_TIMEOUT)
            except Exception as e:
                failed = {'clipboard': type(e).__name__, 'primary': type(e).__name__}
            if generation == self._clear_generation:
                self.clear_state = {'state': 'pending', 'attempts': attempts}
            if not failed:
                break
        reason = ', '.join(name + ' (' + str(why) + ')' for name, why in sorted(failed.items())) if failed else None
        reachable, why = (await self.probe_display()) if failed else (True, None)
        if generation != self._clear_generation:
            return not failed
        self.clipboard_failed = reason
        self.clear_state = {'state': 'failed' if failed else 'ok', 'attempts': attempts,
                            **({'reason': reason} if failed else {}), 'at': iso(time.time())}
        if failed:
            self.log('<4>ce-browser-controller: the display\'s ' + reason + ' could not be cleared ' + when + ' after '
                     + str(attempts) + ' attempts' + ('' if reachable else '; the display is unreachable (' + str(why) + ')')
                     + '; agents continue (browser_status shows it).')
        return not failed

    async def probe_display(self) -> tuple:
        """Whether a new X client (xclip, xdotool) reaches the display now: (reachable, reason). Status shows it, and
        the doctor fails on it: the unit's X folder bind can be lost while the display itself runs (#335)."""
        try:
            reachable, reason = await self.desktop.display_reachable(timeout=PROBE_TIMEOUT)
        except Exception as e:
            reachable, reason = False, 'probe_failed:' + type(e).__name__
        self.display_state = {'reachable': bool(reachable), **({} if reachable else {'reason': str(reason)[:80]}),
                              'at': iso(time.time())}
        return bool(reachable), reason

    def _engine_event(self, method: str, params: dict):
        events = self.control.events
        if method == 'event.target':
            target = params.get('target_id')
            if params.get('change') == 'destroyed':
                self.targets.pop(target, None)
                self.dialogs.pop(target, None)
                self.certs.gone(target)
            elif params.get('type') == 'page' and isinstance(target, str):
                self.targets[target] = self._target(params)
        elif method == 'event.navigation':
            target = params.get('target_id')
            if target in self.targets:
                self.targets[target].update(url_origin=origin_of(params.get('url')), **self._page(params.get('url')))
            self.certs.navigated(target, params.get('url'), params.get('unreachable_url'), params.get('loader_id'))
        elif method == 'event.certificate':
            self.certs.event(params)
        elif method == 'event.download':
            guid = params.get('guid')
            if isinstance(guid, str):
                row = dict(params)
                self.control.transfer(guid, row.get('state'))
                self._set_download(guid, row)
        elif method == 'event.dialog':
            target = params.get('target_id')
            if params.get('state') == 'opened':
                self.dialogs[target] = {'type': params.get('type'), 'opened_at': params.get('opened_at')}
            else:
                self.dialogs.pop(target, None)
            events.add('engine', {'change': 'dialog_' + str(params.get('state')), 'target': target,
                                  'type': params.get('type')})
        elif method == 'event.connection':
            events.add('engine', {'change': str(params.get('state')),
                                  'targets': [t.get('target_id') for t in params.get('targets') or [] if isinstance(t, dict)]})
        elif method == 'event.mcp':
            session = self.engine_sessions.get(params.get('session'))
            if session is not None:
                session.server_message(params.get('message'))

    # ---------- the owner's resume ----------

    def _browser_phone_change(self, change):
        # Explicit Browser controls also address the dev phone. Presence can end only the owner mode
        # that Browser started, even if that phone has since been taken over separately or stopped.
        reason = self.control.last_release_reason if change == 'resume' else 'button'
        if reason in ('button', 'request'):
            self.phone.owner_change(change, from_browser=True)
        elif self.phone.browser_owns_control:
            self.phone.owner_change('resume', by='owner_presence', release_reason=reason)

    def check_presence(self):
        """Timers choose when to ask for the existing safe Resume; they never grant agents control themselves."""
        control = self.control
        control.tick()
        absence = control.absence
        if absence is not None and absence['password'] is None:
            self._start_password_check(absence)
        reason = control.release_due()
        if reason is not None:
            self.spawn_task(self.resume('owner_presence', reason=reason))

    def _start_password_check(self, absence):
        check = absence['check']
        if self._presence_check is not check:
            self._presence_check = check
            self.spawn_task(self._password_in_progress(absence, check))

    async def _password_in_progress(self, absence, check=None):
        """Only a boolean leaves each page. Filled AND typed passwords get the same bounded absence grace.
        An unavailable engine, blocked page or failed observation gets that grace too; no secret is inspected here."""
        if absence is None or absence['password'] is not None:
            return
        check = absence['check'] if check is None else check
        password = True
        try:
            if self.engine.state == 'connected' and not self.owner_fill.inflight and not self.owner_fill.lock.locked():
                status = await self.engine.call('engine.status', {}, timeout=CHECK_TIMEOUT)
                targets = set(self.targets) | {t['target_id'] for t in status.get('targets', [])
                                               if isinstance(t, dict) and isinstance(t.get('target_id'), str)}
                async def one(target):
                    if target in self.dialogs:
                        return True
                    got = await self.engine.call('page.typed_password', {'target_id': target}, timeout=CHECK_TIMEOUT)
                    return not (isinstance(got, dict) and got.get('typed') is False)
                password = any(await asyncio.gather(*(one(t) for t in targets)))
        except (EngineError, EngineUnavailable, TimeoutError):
            pass
        if self.control.absence is absence and absence['check'] is check and absence['password'] is None:
            absence['password'] = password or absence['credential']
            self.control._presence_changed()

    async def resume(self, by: str, *, reason: str = 'button', request=None) -> dict:
        """The owner's resume (control.resume, the private UI's Resume agent). From the moment it is asked the owner's
        input ends and the viewer's panel fills nothing more (Control.owner_input); agents get control only once a fill
        the engine was still doing for the panel ended (an engine that gave one no answer was killed and has exited:
        OwnerFill._ended). Page fields keep their values. A takeover or a stop while it waits cancels it.
        Callers share one resume; clipboard emptying and the new epoch use the existing control path."""
        control = self.control
        # An automatic request queued by the ticker may already be stale (return, input, Hold or Stop).
        if reason not in ('button', 'request') and control.release_due() != reason:
            return control.state()
        if control.mode == 'agents':
            return control.state()
        if ((reason == 'request' and control.resume_reason != 'request')
                or self._resume is None
                or control.resuming is not self._resume[0]):
            # None under way, or the one under way was cancelled by a takeover or a stop: this is a new resume.
            token = control.begin_resume(reason)
            self._resume = (token, self.spawn_task(self._resuming(by, token, reason, request)))
        return await asyncio.shield(self._resume[1])

    async def _resuming(self, by: str, token, reason: str = 'button', request=None) -> dict:
        control = self.control
        try:
            await self.owner_fill.idle()
            if control.resuming is not token:
                if request is not None:
                    control.restore_request(request)
                return control.state()          # the owner took control again, or stopped agents, meanwhile
            result = control.resume(by, reason)
            if request is not None and not request.session.closed:
                control.grant(request.session, request.purpose)
                result = control.state()
            if reason != 'button':
                self.journal(op='control.resume', principal=request.answered_by if request is not None else 'owner_presence',
                             detail=reason, outcome='ok',
                             epoch=control.epoch)
            return result
        finally:
            control.end_resume(token)
            if self._resume is not None and self._resume[0] is token:
                self._resume = None

    async def _read_targets_quietly(self):
        try:
            await self.read_targets()
        except (EngineError, EngineUnavailable, TimeoutError):
            pass

    async def read_targets(self):
        """The browser's open tabs, read again (after a connection, or by the ticker when that read failed)."""
        status = await self.engine.call('engine.status', {}, timeout=15)
        raw_targets = [t for t in status.get('targets') or [] if isinstance(t, dict) and t.get('target_id')]
        self.targets = {t['target_id']: self._target(t) for t in raw_targets}
        self.targets_known = True

    async def _connected(self, generation: int):
        cert_scan = self.certs.begin_scan(generation)
        self.targets_known = False
        # A new engine is a new view of the browser: an engine reconnect is an epoch change.
        if self.connected_once:
            self.control.advance('engine_reconnect')
        self.connected_once = True
        self.control.events.add('engine', {'change': 'connected', 'generation': generation})
        self.journal(op='engine.connected', detail=str(self.engine.info.get('browser_version')), epoch=self.control.epoch)
        try:
            await self.read_targets()
            dialogs = await self.engine.call('page.dialogs', {}, timeout=15)
            self.dialogs = {d['target_id']: {'type': d.get('type'), 'opened_at': d.get('opened_at')}
                            for d in dialogs.get('dialogs') or [] if isinstance(d, dict) and d.get('target_id')}
        except (EngineError, EngineUnavailable, TimeoutError):
            pass
        await self.certs.rescan(cert_scan)
        self.spawn_task(self.refresh_tools())
        self.spawn_task(self.check_ce_extension())
        self.spawn_task(self.reapply_extensions())
        self.spawn_task(self.observe_oscrypt())

    @classmethod
    def _target(cls, info: dict) -> dict:
        """A tab as the controller tracks it: its origin (never the URL) and title, and what kind of page it shows."""
        target = {'url_origin': origin_of(info.get('url')), 'title': str(info.get('title') or '')[:120],
                  **cls._page(info.get('url'))}
        return target

    @staticmethod
    def _page(url) -> dict:
        """reserved: a page of a reserved extension or one of the browser's own pages and tools (chrome:, devtools:),
        where no agent runs code; extension: the id of the extension whose page it is, where only the principal that
        loaded it does (tools._reserved_open); devtools: a DevTools window, which Playwright lists as no tab."""
        url = str(url or '')
        kind = policy.browser_page(url)
        return {'reserved': policy.reserved_extension(url) or kind is not None, 'devtools': kind == 'devtools',
                'extension': policy.extension_of(url)}

    def native_host_state(self) -> str:
        if self.native_suspect:
            return 'suspended: ' + SUSPECT
        return 'paused: an agent\'s extension load runs' if self.extension_loads else 'served'

    def mark_native_suspect(self, value: bool):
        self.native_suspect = value
        try:
            files.atomic_json(self.config.state / 'native-suspect.json', value)
        except OSError:
            pass

    def _set_download(self, guid: str, row: dict):
        self.downloads[guid] = row
        event = {key: row.get(key) for key in ('state', 'suggested_filename', 'received_bytes', 'total_bytes')}
        if 'reason' in row:
            event['reason'] = row['reason']
        self.control.events.add('download', {'guid': guid, **event})

    async def _disconnected(self, generation: int, rc: int):
        self.control.clear_transfers()      # attribution ends; the browser's download history is kept
        self.targets_known = False
        self.targets.clear()
        self.dialogs.clear()
        self.certs.reset()
        self.control.events.add('engine', {'change': 'disconnected', 'exit': rc})
        self.journal(op='engine.disconnected', detail='exit ' + str(rc), epoch=self.control.epoch)

    async def _observe_tab(self, target_id: str):
        return await self.engine.call('page.observe', {'target_id': target_id}, timeout=5)

    async def refresh_tools(self, attempts: int = 3):
        """The engine's tool list, through a short probe session; agents are told when it changed."""
        generation = self.engine.generation
        for attempt in range(attempts):
            probe = EngineSession(self, Session(id='probe', principal=Principal('owner', 'controller', os.getuid(),
                                                                                os.getpid())))
            try:
                await probe.ensure()
                response = await probe.request('tools/list', {}, timeout=30)
                tools = (response or {}).get('result', {}).get('tools') or []
                break
            except Exception as e:
                self.log('<4>ce-browser-controller: could not list the engine tools: ' + type(e).__name__)
                if attempt + 1 == attempts or self.engine.generation != generation:
                    return
                await asyncio.sleep(1)
            finally:
                await probe.close()
        found = [t for t in tools if isinstance(t, dict) and t.get('name') in policy.ENGINE_TOOLS]
        if found and found != self.engine_tools:
            self.engine_tools = found
            files.atomic_json(self.config.state / 'engine-tools.json', {'tools': found})
            for conn in list(self.connections.values()):
                await conn.notify('notifications/tools/list_changed')

    async def reapply_extensions(self):
        """Unpacked extensions loaded over CDP last only for the browser's session: load them again, with the same
        checks as an agent's load (the folder's key may have changed since)."""
        from . import tools
        listed = None
        for item in list(self.extensions.items):
            try:
                folder = files.check_extension(self.config, item['path'])
                # Loaded for the principal that loaded it (DELTA2B-2): a key since changed to another principal's id is
                # refused, as that principal's own reload is.
                principal = str(item.get('loaded_by') or '').split(' ', 1)[0] or None
                if principal != 'owner':
                    # Reconnect loads obey the same owner-control and Stop gates as an agent's reload.
                    # The browser keeps its current copy; an absent extension waits for the next reload.
                    try:
                        self.control._may_act(None)  # a reconnect load is input, never a page read
                    except Refused as r:
                        if listed is None:
                            listed = {e.get('id') for e in (await tools._engine(self, 'ext.list', {})).get('extensions')
                                      or [] if isinstance(e, dict)}
                        if item.get('id') not in listed:
                            self.extensions.errors[item['path']] = r.code
                        continue
                loaded, _ = await tools.load_extension(self, folder, principal)
                if loaded != item.get('id'):
                    item['id'] = loaded
                    self.extensions.save()
                self.extensions.errors.pop(item['path'], None)
            except Refused as r:
                self.extensions.errors[item['path']] = r.code
                if r.code in UNCHECKED_EXTENSION and isinstance(item.get('id'), str) \
                        and item['id'] not in files.RESERVED_EXTENSION_IDS:
                    # Its folder fails the checks now: what an earlier load let in does not stay loaded either.
                    await self._unload(item['id'])
                if r.code == 'extension_reserved':        # it never comes back
                    self.extensions.drop(item['path'])
            except tools.Unknown:
                return

    async def _unload(self, ext_id: str):
        """Uninstall an agent's extension that is loaded now (best effort; nothing when it is not loaded)."""
        try:
            listed = (await self.engine.call('ext.list', {}, timeout=15)).get('extensions') or []
            if ext_id in {e.get('id') for e in listed if isinstance(e, dict)}:
                await self.engine.call('ext.uninstall', {'id': ext_id}, timeout=60)
        except (EngineError, EngineUnavailable, TimeoutError):
            self.log('<4>ce-browser-controller: extension ' + ext_id[:40] + ' failed its checks and could not be '
                     'uninstalled.')

    async def check_ce_extension(self):
        """After a load that took the CE extension's id could not be undone, the native host is served again only
        once the engine shows that id loaded from the installed folder, or not loaded at all."""
        if not self.native_suspect:
            return
        try:
            loaded = (await self.engine.call('ext.list', {}, timeout=15)).get('extensions') or []
        except (EngineError, EngineUnavailable, TimeoutError):
            return
        if all(e.get('path') == str(files.CE_EXTENSION) for e in loaded
               if isinstance(e, dict) and e.get('id') in files.RESERVED_EXTENSION_IDS):
            self.mark_native_suspect(False)

    async def observe_oscrypt(self):
        """Which key Chromium encrypts cookies and passwords with, as it reports it (Browser.getHistograms)."""
        try:
            reply = await self.engine.call('cdp.send', {'target': 'browser', 'method': 'Browser.getHistograms',
                                                        'params': {'query': 'OSCrypt'}}, timeout=15)
        except (EngineError, EngineUnavailable, TimeoutError):
            return
        histograms = ((reply or {}).get('result') or {}).get('histograms') or []
        import ce_browser
        verdict = ce_browser.oscrypt_backend(histograms)
        self.oscrypt = {'backend': verdict['backend'], 'detail': verdict['detail'], 'values': verdict['values'],
                        'observed_at': iso(time.time())}
        try:
            files.atomic_json(self.config.state / 'oscrypt.json', self.oscrypt)
        except OSError:
            pass

    # ---------- what clients see ----------

    def tool_list(self, session: Session) -> list:
        if session.scope == 'none':
            return []
        scoped = []
        if self.phones:
            tool = policy.PHONE_TOOL
            scoped.append({**tool, 'description': tool['description'] +
                           ' Use the exact Android package with status to see its route, or with connect to open it.'})
        all_tools = ([dict(t) for t in policy.CE_TOOLS] + scoped
                     + [dict(t) for t in self.engine_tools])
        if session.tools is not None:
            all_tools = [t for t in all_tools if t['name'] in session.tools]
        if session.scope == 'full':
            return all_tools
        return [t for t in all_tools if policy.tool_visible_in_scope(session.scope, t['name'])]

    def guide(self, topic: str | None = None) -> str:
        try:
            text = self.config.guide.read_text()
        except OSError:
            return 'The OM Browser guide is not installed (' + str(self.config.guide) + ').'
        try:
            return policy.render_guide(text, topic)
        except ValueError as error:
            raise Refused('invalid', str(error)) from None

    def status(self, session: Session | None = None) -> dict:
        engine = self.engine.status()
        items = list(self.downloads.values())
        out = {
            'controller': {
                'version': VERSION,
                **({'kit_version': self.kit_version} if self.kit_version else {}),
                'since': iso(self.started),
                'pid': os.getpid(),
            },
            'browser': {'version': engine['browser_version'], 'pages': len(self.targets),
                        'open_dialogs': [{'target': t, **d} for t, d in sorted(self.dialogs.items(), key=lambda x: str(x[0]))],
                        # The tabs by target id and origin (browser_login names its tab so).
                        'tabs': [{'target': t, 'origin': v.get('url_origin')} for t, v in sorted(self.targets.items())][:50]},
            'engine': engine,
            'key_store': self.oscrypt or {'backend': 'unknown', 'detail': 'not observed yet'},
            'control': self.control.state(),
            'auth_waits': self.auth.status(),
            'logins': self.logins.status(),
            'certificates': self.certs.status(),
            'extension': {**self.native.status(), 'native_host': self.native_host_state()},
            'desktop': {'clipboard_cleared': self.clipboard_failed is None,
                        **({'not_cleared': self.clipboard_failed} if self.clipboard_failed else {}),
                        'clipboard_clear': dict(self.clear_state),
                        'reachable': self.display_state.get('reachable'),
                        **({'unreachable_reason': self.display_state['reason']}
                           if self.display_state.get('reason') else {})},
            'downloads': {'folder': str(self.config.downloads), 'tracked': len(items),
                          'in_progress': sum(1 for d in items if d.get('state') == 'in_progress')},
            'extensions': {'registered': self.extensions.items, 'errors': self.extensions.errors},
            'sessions': [s.describe() for s in self.sessions.values()],
            'events': self.control.events.seq,
        }
        if engine['state'] == 'blocked':
            out['attention'] = ('A JavaScript dialog blocks the browser engine: close it in the viewer '
                                '(pages: ' + ', '.join(str(p.get('url_origin') or p.get('url') or p.get('target_id'))
                                                        for p in engine['blocking_pages']) + ').')
        elif self.native_suspect:
            out['attention'] = SUSPECT
        if session is not None:
            control = self.control
            out['you'] = {**session.describe(),
                          'holds_lease': control.lease is not None and control.lease.session is session,
                          'page_view': ('fresh' if session.page_epoch == control.epoch else
                                        'stale' if session.page_epoch is not None else 'none'),
                          'desktop_view': ('fresh' if session.desktop_epoch == control.epoch else
                                           'stale' if session.desktop_epoch is not None else 'none'),
                          'own_tab': session.tab_generation == self.engine.generation}
        return out

    # ---------- connections ----------

    @staticmethod
    def _take(pool: dict, limits: dict, kind: str) -> bool:
        if pool.get(kind, 0) >= limits.get(kind, 0):
            return False
        pool[kind] = pool.get(kind, 0) + 1
        return True

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        sock = writer.get_extra_info('socket')
        peer = None
        session = None
        admitted = None
        try:
            try:
                peer = self.peer_factory(sock)
            except (ce_peer.Refusal, OSError, KeyError, ValueError) as e:
                await self._reply(writer, {'v': 1, 'ok': False, 'code': 'refused_peer',
                                           'message': str(e) if isinstance(e, ce_peer.Refusal) else 'Unknown peer.'})
                return
            principal = peer.principal
            if not self._take(self._open, CONNECTIONS, principal.kind):
                await self._reply(writer, {'v': 1, 'ok': False, 'code': 'busy', 'message': 'Too many connections.'})
                return
            admitted = principal.kind
            session = Session(id='s' + str(next(self.ids)), principal=principal, kind='plain')
            self.sessions[session.id] = session
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
                except (TimeoutError, ValueError):
                    return
                if not line:
                    return
                try:
                    request = json.loads(line)
                except ValueError:
                    request = None
                if isinstance(request, dict) and request.get('op') == 'mcp.hello':
                    await self._mcp(session, peer, request, reader, writer)
                    return
                reply = await self.plain(session, peer, request)
                await self._reply(writer, reply)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            if session is not None:
                self.session_closed(session)
            if admitted is not None:
                self._open[admitted] -= 1
            if peer is not None:
                peer.close()
            writer.close()

    async def _reply(self, writer, value: dict):
        frame = (json.dumps(value) + '\n').encode()
        writer.write(frame)
        await writer.drain()

    async def _mcp(self, session, peer, hello, reader, writer):
        kind = session.principal.kind
        if hello.get('v') != 1 or kind not in AGENTS:
            await self._reply(writer, {'v': 1, 'ok': False, 'code': 'not_allowed',
                                       'message': 'This context (' + kind + ') does not drive the browser.'})
            return
        if not self._take(self._mcp_open, MCP_SESSIONS, kind):
            await self._reply(writer, {'v': 1, 'ok': False, 'code': 'busy', 'message': 'Too many MCP sessions.'})
            return
        try:
            await self._mcp_session(session, peer, hello, reader, writer)
        finally:
            self._mcp_open[kind] -= 1

    async def _mcp_session(self, session, peer, hello, reader, writer):
        kind = session.principal.kind
        hints = hello.get('hints') if isinstance(hello.get('hints'), dict) else {}
        client = hello.get('client') if isinstance(hello.get('client'), dict) else {}
        label = ' '.join(str(v) for v in (hints.get('agent') or client.get('name'), hints.get('orca_terminal')) if v)
        session.kind, session.label = 'mcp', LABEL.sub('', label)[:80]
        session.identity = sanitize_identity(hints.get('identity'))
        session.cwd = plain_label(hints.get('cwd'), 4096)
        scopes = [effective_scope(kind, None)]
        if 'scope' in hello:
            scopes.append(effective_scope(kind, hello['scope']))
        if 'scope' in hints:
            scopes.append(effective_scope(kind, hints['scope']))
        try:
            check_agent_process(session.principal)
            peer.check()
        except (OSError, ValueError, ce_peer.Refusal):
            self.journal(op='mcp.hello', principal=kind, session=session.id, outcome='refused:agent_unproved')
            await self._reply(writer, {'v': 1, 'ok': False, 'code': 'agent_unproved',
                                       'message': 'OS could not read which folder this agent runs in, so no tool was '
                                                  'opened. Send the request again to retry.'})
            return
        session.scope = min(scopes, key=SCOPE_RANK.__getitem__)
        # Plain requests are small; an MCP line may carry large arguments. asyncio's StreamReader reads its
        # limit at every readline, so the connection's limit grows only after the hello.
        reader._limit = MAX_MCP_LINE
        conn = McpConnection(self, session, peer, reader, writer)
        self.connections[session.id] = conn
        detail = session.label + (f' scope={session.scope}' if session.scope != 'full' else '')
        self.journal(op='mcp.hello', principal=kind, session=session.id, detail=detail.strip())
        try:
            await self._reply(writer, {'v': 1, 'ok': True, 'op': 'mcp.hello', 'session': session.id, 'principal': kind,
                                       'scope': session.scope, 'epoch': self.control.epoch,
                                       **({'eager': True} if session.tools else {})})
            await conn.serve()
        finally:
            self.connections.pop(session.id, None)

    def session_closed(self, session: Session):
        self.sessions.pop(session.id, None)
        self.control.session_closed(session)
        for phone in self.phones.values():
            phone.session_closed(session)
        self.auth.cancel_all('requester_gone', session.id)
        self.logins.session_closed(session)

    # ---------- plain operations ----------

    def deliver_fold_port_hint(self, request: dict) -> dict:
        """Accept a protected phone debugging port hint from the relay. Never logs or echoes the port."""
        if (set(request) != {'v', 'op', 'port', 'update_id'} or request.get('v') != 1
                or type(request.get('port')) is not int or type(request.get('update_id')) is not int):
            self.journal(op='phone.port_hint', outcome='refused:invalid')
            return {'ok': False, 'code': 'invalid', 'message': 'Malformed phone port hint.'}
        if self.fold is None:
            self.journal(op='phone.port_hint', outcome='refused:unavailable')
            return {'ok': False, 'code': 'unavailable', 'message': 'phone is not configured.'}
        if not self.fold.accept_port_hint(request['port'], update_id=request['update_id']):
            self.journal(op='phone.port_hint', outcome='refused:invalid_port')
            return {'ok': False, 'code': 'invalid', 'message': 'Invalid phone debugging port.'}
        self.journal(op='phone.port_hint', outcome='accepted')
        return {'ok': True}

    async def plain(self, session: Session, peer, request) -> dict:
        if not isinstance(request, dict) or request.get('v') != 1 or not isinstance(request.get('op'), str):
            return {'v': 1, 'ok': False, 'code': 'invalid', 'message': 'A request is one JSON object with v 1 and op.'}
        op, kind = request['op'], session.principal.kind
        echo = {'id': request['id']} if 'id' in request and op not in ('auth.deliver', 'fold.port_hint') else {}
        native = op.startswith('native.') and kind == 'native_host'
        if op not in self.plain_ops.get(kind, ()) and not native:
            return {'v': 1, **echo, 'ok': False, 'code': 'not_allowed', 'message': op + ' is not served to ' + kind + '.'}
        try:
            peer.check()
        except Exception:
            if native:
                return {'v': 1, 'ok': False, 'code': 'refused', 'message': 'The caller exited or changed context.'}
            return {'v': 1, **echo, 'ok': False, 'code': 'peer_changed', 'message': 'The caller exited or changed context.'}
        control_fields = request.keys() - {'v', 'id', 'op'} if op in OWNER_CONTROL_OPS else set()
        if not control_fields:
            self.control.tick()
            self.control.refresh_waiter(session)
        if native:
            if self.native_suspect:
                # An agent's load took the CE id and could not be undone (tools.load_extension): nothing that holds it is
                # trusted until the browser restarts with the installed extension.
                return {'v': 1, 'ok': False, 'code': 'unavailable', 'message': SUSPECT}
            if self.extension_loads:
                # Whatever holds the CE id during an agent's extension load is not trusted (tools.load_extension).
                return {'v': 1, 'ok': False, 'code': 'unavailable', 'message': 'An extension is being loaded; try again.'}
            # The extension's requests, from the browser's own cgroup only (PROTOCOL.md); never a value in a log.
            return await self.native.handle(session, request)
        if op == 'auth.deliver':
            return await self.auth.deliver(request)
        if op == 'fold.port_hint':
            return self.deliver_fold_port_hint(request)
        control = self.control
        try:
            if control_fields:
                if kind != 'owner' or op not in PAUSE_OPS or control_fields != {'phone'} or request['phone'] != FOLD:
                    raise Refused('invalid', 'Only owner Stop and Resume accept a phone target, exactly "phone".')
                if self.fold is None or self.config.instance != instances.MAIN:
                    raise Refused('phone_unavailable', 'phone is unavailable on this controller.')
                control = self.fold.control
                by = kind + ' pid ' + str(session.principal.pid)
                state = control.stop_agents(by) if op == 'control.stop_agents' else control.resume(by)
                result = {'phone': FOLD, **state}
            elif op == 'control.resume':
                result = await self.resume(session.principal.kind + ' pid ' + str(session.principal.pid))
            else:
                result = self._plain(session, op, request)
        except Refused as r:
            if op == 'lease.acquire' and r.code in ('lease_held', 'credential_flow') and self.control.lease is not None \
                    and self.control.lease.session is not session:
                r.details.update(self.control.join(session, session.purpose or 'use the browser'))
                if r.code == 'lease_held':
                    r = self.control._held(session)
            self.journal(op=op, principal=kind, session=session.id, outcome='refused:' + r.code)
            return {'v': 1, **echo, 'ok': False, 'code': r.code, 'message': str(r), **r.details}
        if op != 'status':
            detail = FOLD if control is not self.control else None
            self.journal(op=op, principal=kind, session=session.id, outcome='ok', epoch=control.epoch, detail=detail)
        return {'v': 1, **echo, 'ok': True, **result}

    def _plain(self, session: Session, op: str, request: dict) -> dict:
        control, by = self.control, session.principal.kind + ' pid ' + str(session.principal.pid)
        if op == 'status':
            return {'status': self.status(session if session.principal.kind in AGENTS else None)}
        if op == 'lease.acquire':
            purpose = request.get('purpose') if isinstance(request.get('purpose'), str) else 'plain client'
            return {'lease': control.acquire(session, purpose[:120], request.get('ttl_s')), 'epoch': control.epoch}
        if op == 'lease.renew':
            return {'lease': control.renew(session, request.get('ttl_s')), 'epoch': control.epoch}
        if op == 'lease.release':
            return {'released': control.release(session), 'note': 'Releasing undoes nothing already sent.'}
        if op == 'lease.status':
            return {'lease': control.state()['lease'], 'epoch': control.epoch, 'mode': control.mode}
        note = {'note': 'Agents\' input already sent was not undone; queued input was dropped.'}
        if op == 'control.takeover':
            return {**control.takeover(by), **note}
        if op == 'control.stop_agents':
            if self.phones:
                note['note'] = 'Emergency Stop covers ' + ', '.join(['OM Browser', *self.phones]) + '. ' + note['note']
            return {**control.stop_agents(by), **note}
        raise Refused('not_allowed', op)

    # ---------- life ----------

    def stop(self):
        self._stop.set()

    async def serve_ui(self, sock, settings=None, **options):
        """The owner's private UI on ui.sock or ui-tls.sock, with its transport, for as long as the controller runs.
        If the UI server or its dependencies cannot be imported, close this socket descriptor and serve control.sock
        without it. A UI that fails while running is started again later; control.sock stays available."""
        try:
            import ce_browser_ui.server
            from ce_browser_ui.system_view import SystemView
            from .facade import UiFacade
        except Exception as e:
            self.log('<3>ce-browser-controller: the private UI is not available (' + type(e).__name__
                     + '); control.sock is served without it.')
            sock.close()
            return
        facade = UiFacade(self)
        transport = options.get('transport', 'serve')
        options.setdefault('session_state', self.config.state / f'viewer-sessions-{transport}.json')
        if self.config.instance == instances.MAIN:
            if not hasattr(self, '_system_view'):
                fold_address = self.config.fold.address if self.config.fold is not None else None
                self._system_view = SystemView(
                    om_path=lambda: ce_browser_ui.server.OM_PROJECTION_PATH,
                    fold_address=fold_address,
                )
            options.setdefault('system_view', self._system_view)
        try:
            for pause in itertools.chain(UI_RETRY, itertools.repeat(UI_RETRY[-1])):
                attempt = None
                try:
                    # The server closes the socket it served when it ends: each start gets its own descriptor.
                    attempt = sock.dup()
                    attempt.setblocking(False)
                    await ce_browser_ui.serve(attempt, facade, settings, **options)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.log('<3>ce-browser-controller: the private UI stopped (' + type(e).__name__ + ' at '
                             + _where(e) + '); starting it again in ' + str(pause) + ' s. control.sock is unaffected.')
                finally:
                    if attempt is not None:
                        attempt.close()
                await asyncio.sleep(pause)
        finally:
            sock.close()

    async def run(self, listeners: list, *, signals: bool = True, ui_settings=None, ui_options=None):
        """Serve until stop(). listeners: listening sockets for control.sock, or (name, socket) pairs from
        listen_sockets(): `control` (or an unnamed one) is control.sock, `ui` the Serve UI, `ui-tls` the proxy UI;
        any other is closed."""
        self.config.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.fold is not None:
            try:
                self.fold.adb.prepare_home()
            except (OSError, Refused):
                self.log('The controller could not prepare the private phone ADB directory.')
        files.clear_staging(self.config.uploads)
        files.clear_partial_copies(self.config)
        control, ui, ui_tls = route_listeners(listeners, self.log)
        servers = [await asyncio.start_unix_server(self.handle, sock=s, limit=MAX_PLAIN_LINE, **KEEP_SOCKET_FILE)
                   for s in control]
        loop = asyncio.get_running_loop()
        if signals:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, self.stop)
        supervisor = loop.create_task(self.engine.run())
        ticker = loop.create_task(self.ticker())
        # A restart comes up with agents in control: nothing pasted under an owner's control before it is left.
        self.request_clear('at the controller\'s start')
        self.control.before_input(self.spawn_task(self.desktop.restore_size(still=lambda: self.control.mode == 'agents')))
        for transport, sockets in (('serve', ui), ('proxy', ui_tls)):
            for sock in sockets:
                self.spawn_task(self.serve_ui(sock, ui_settings, **dict(ui_options or {}, transport=transport)))
        notify('READY=1\nSTATUS=listening on ' + ', '.join(str(s.getsockname()) for s in control + ui + ui_tls))
        self.log('ce-browser-controller ' + VERSION + ' listening; epoch ' + str(self.control.epoch))
        await self._stop.wait()
        notify('STOPPING=1')
        for server in servers:
            server.close()
        if self.phone is not None:
            self.phone.owner_change('stop')
            async with self.phone.control.lock:
                pass                    # the admitted operation has reaped its child
        if self.fold is not None:
            await self.fold.shutdown()
        ticker.cancel()
        await self.engine.stop()
        supervisor.cancel()
        await asyncio.gather(supervisor, ticker, return_exceptions=True)
        for task in list(self._tasks):
            task.cancel()
        self.write_status()
        files.clear_staging(self.config.uploads)
        return 0


def notify(text: str) -> bool:
    """sd_notify(3) without libsystemd; nothing happens outside a Type=notify unit."""
    address = os.environ.get('NOTIFY_SOCKET')
    if not address:
        return False
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as s:
        s.connect(address)
        s.sendall(text.encode())
    return True


#: The listening sockets by FileDescriptorName=: control.sock (also when unnamed: systemd's `unknown`, or the socket
#: unit's default name) and the private UI's ui.sock (Serve) and ui-tls.sock (PROXY v2).
CONTROL_NAME, UI_NAME, UI_TLS_NAME = 'control', 'ui', 'ui-tls'
CONTROL_NAMES = frozenset({CONTROL_NAME, '', 'unknown', 'ce-browser-controller.socket'})
#: Seconds before the private UI is started again after it failed.
UI_RETRY = (2, 5, 15, 60)
#: systemd made the socket files and keeps them: asyncio (3.13+) would otherwise remove one when its server closes.
KEEP_SOCKET_FILE = {'cleanup_socket': False} if sys.version_info >= (3, 13) else {}


def listen_sockets(environ=os.environ, start: int = 3) -> list:
    """The listening sockets systemd passed (socket activation, LISTEN_FDS from fd 3), as (name, socket) pairs
    named by LISTEN_FDNAMES (FileDescriptorName= of each socket unit); '' when systemd gave no name."""
    if environ.get('LISTEN_PID') != str(os.getpid()):
        return []
    count = int(environ.get('LISTEN_FDS', '0') or 0)
    names = (environ.get('LISTEN_FDNAMES') or '').split(':')
    socks = []
    for i, fd in enumerate(range(start, start + count)):
        s = socket.socket(fileno=fd)
        s.setblocking(False)
        socks.append((names[i] if i < len(names) else '', s))
    for key in ('LISTEN_PID', 'LISTEN_FDS', 'LISTEN_FDNAMES'):
        environ.pop(key, None)
    return socks


def route_listeners(listeners, log_fn=log) -> tuple:
    """([control sockets], [Serve UI sockets], [proxy UI sockets]) from listen_sockets() pairs or bare sockets (control).
    An unnamed socket, systemd's `unknown` and the socket unit's default name are control.sock, as before the UI had its own; any
    other name is closed and logged."""
    control, ui, ui_tls = [], [], []
    for item in listeners:
        name, sock = item if isinstance(item, tuple) else (CONTROL_NAME, item)
        if name in CONTROL_NAMES:
            control.append(sock)
        elif name == UI_NAME:
            ui.append(sock)
        elif name == UI_TLS_NAME:
            ui_tls.append(sock)
        else:
            log_fn('<4>ce-browser-controller: closed a listening socket it does not serve (name '
                   + repr(LABEL.sub('?', name)[:64]) + ').')
            sock.close()
    return control, ui, ui_tls


def _where(error) -> str:
    """file:line where an error was raised: for a log line that must not carry the error's text."""
    tb = error.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    return (os.path.basename(tb.tb_frame.f_code.co_filename) + ':' + str(tb.tb_lineno)) if tb else '?'


def journal_ui_logs():
    """The private UI's log lines (logger ce_browser_ui) on stderr with a syslog priority, so the journal has them."""
    class JournalLines(logging.Handler):
        def emit(self, record):
            priority = 3 if record.levelno >= logging.ERROR else 4 if record.levelno >= logging.WARNING else 6
            try:
                print('<' + str(priority) + '>ce-browser-controller ' + record.getMessage(), file=sys.stderr, flush=True)
            except Exception:
                pass

    logger = logging.getLogger('ce_browser_ui')
    logger.setLevel(logging.INFO)
    logger.addHandler(JournalLines())
    logger.propagate = False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='ce-browser-controller', description='OM Browser controller (socket-activated).')
    ap.add_argument('--listen', help='development only: bind this socket path instead of using systemd\'s')
    ap.add_argument('--instance', choices=instances.NAMES, default='main', help='unit-bound browser instance')
    a = ap.parse_args(argv)
    if os.geteuid() == 0:
        log('<3>ce-browser-controller REFUSED to start (exit 20): it runs as the owner, never as root.')
        return EXIT_ROOT
    socks = listen_sockets()
    if a.listen and not any(name in CONTROL_NAMES for name, _ in socks):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(a.listen)
        os.chmod(a.listen, 0o600)
        s.listen(16)
        s.setblocking(False)
        socks.append((CONTROL_NAME, s))
    if not any(name in CONTROL_NAMES for name, _ in socks):
        log('<3>ce-browser-controller REFUSED to start (exit 21): no listening socket (start it through '
            'ce-browser-controller.socket).')
        for _, s in socks:
            s.close()
        return EXIT_NO_SOCKET
    os.umask(0o077)
    config = Config.for_instance(a.instance)
    if config.instance == instances.MAIN:
        config.phone = ADB_SOCKET.is_socket()
        try:
            with instances.selected(config.instance):
                config.fold = FoldSpec.from_settings(launch.read_settings().get('phones', []))
        except (launch.Refusal, OSError, ValueError):
            log('<4>ce-browser-controller: phone routes are disabled because the phone list is unavailable or invalid.')
    journal_ui_logs()
    controller = Controller(config)
    return asyncio.run(controller.run(socks))
