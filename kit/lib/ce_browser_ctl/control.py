"""Who may act on the browser, and when. Pure state: no browser, no sockets, one small epoch file.

The owner's browser is one workspace with:

- a control EPOCH, monotonic across controller restarts, that advances on takeover, resume, stop,
  lease expiry, controller restart and engine reconnect. Whatever a client saw before an advance
  may be gone: the owner may have clicked, another agent may have navigated;
- a MODE: `agents` (agents act under the lease), `owner` (the owner took control in the viewer) or
  `stopped` (the owner's model-independent stop: no agent tool runs until resume);
- at most one LEASE {session, purpose, since, expires}: renewable, short, taken by the first input
  call when free; other sessions join a first-come waiting list and receive short grants;
- one input LOCK: input calls run one at a time, and a call that waited while the epoch advanced is
  dropped, never sent. Nothing that queued before a takeover runs after it;
- per session, the epoch of its last look at the page and at the desktop. An action that points at
  a snapshot ref or a coordinate from an older look is refused (stale_view): observe again first;
- credential FLOWS, which hold the lease from a fill to its verified submit.

While the owner holds control (Take control), agents may read pages but cannot send input. Stop blocks both.
Resume waits for the viewer's fill in progress and empties the display clipboard, then advances the epoch.
Page fields keep their values. Passwords cause no additional refusal; the engine silently masks text it filled.

A released or revoked lease never undoes what was already sent: the browser keeps every effect.
"""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import datetime
import json
import math
import os
import pathlib
import secrets
import time

LEASE_TTL = 60.0
MAX_LEASE_TTL = 300.0
_AUTO_LEASE = object()
#: A credential flow may wait for a 2FA code; the relay's prompts last at most 15 minutes.
FLOW_TTL = 1200.0
EVENTS = 500
#: The modes in which no agent can send input: the owner's Take control and Stop agents.
OWNER_INPUT_MODES = frozenset({'owner', 'stopped'})
# Viewer liveness and handoff use the controller's monotonic clock, never a device timestamp.
VIEWER_HEARTBEAT = 5
VIEWER_SILENT = 15
OWNER_CLOSED = 10
OWNER_AWAY = 3
OWNER_IDLE = 300
IDLE_WARNING = 30
PASSWORD_AWAY = 120
ACTIVE_INPUT_S = 10
WAIT_TTL = 120
GRANT_TTL = 30
FAIR_TURN = 180
REQUEST_TTL = 600
REQUEST_LIMIT = 8
DEFER_S = 60
# Download progress arrives at least once a second while moving. A lost end event holds activity and
# a lease for at most 30 seconds without progress; the most recent 1024 GUIDs prevent re-attribution.
TRANSFER_IDLE_S = 30
TRANSFER_SEEN_LIMIT = 1024


def plain_label(value, limit: int) -> str:
    """Display text only. Use the relay's one-line rule; labels never carry authority."""
    from .auth import LABEL
    from ce_redact import credential_literals
    if not isinstance(value, str) or credential_literals(value):
        return ''
    cleaned = ' '.join(''.join(c if LABEL.fullmatch(c) else ' ' for c in value).split())[:limit].strip()
    return '' if credential_literals(cleaned) else cleaned


def sanitize_identity(value) -> dict:
    if not isinstance(value, dict):
        return {}
    result = {key: text for key, limit in (('role', 40), ('task', 80), ('project', 60),
                                          ('worktree', 80), ('source', 80))
              if (text := plain_label(value.get(key), limit))}
    if type(value.get('issue')) is int and value['issue'] > 0:
        result['issue'] = value['issue']
    return result


def who(session: 'Session | None') -> str:
    """The one WHO formatter, shared by status, events, refusals and Telegram (at most 120 characters)."""
    if session is None:
        return 'an agent'
    kind, identity = session.principal.kind, session.identity
    folder = identity.get('worktree') or plain_label(pathlib.Path(session.cwd).name, 80) or 'this worktree'
    if kind == 'hermes':
        return 'OM Hermes'
    if kind == 'owner':
        return 'you (terminal)'
    if kind == 'coding_worker':
        return ('a coding worker in ' + folder)[:120]
    role, task = identity.get('role', ''), identity.get('task', '')
    if not role and not task:
        return ('an agent in ' + folder)[:120]
    project = identity.get('project', '')
    issue = '#' + str(identity['issue']) if 'issue' in identity else ''
    context = ' '.join(p for p in (project, issue) if p)
    def render():
        return ' · '.join(p for p in (role, task) if p) + (' (' + context + ')' if context else '')
    for part in ('task', 'role'):
        excess = len(render()) - 120
        if excess > 0:
            value = task if part == 'task' else role
            length = max(3, len(value) - excess)
            shortened = value[:length - 3] + '...' if value else ''
            if part == 'task':
                task = shortened
            else:
                role = shortened
    return render()[:120]


def purpose_label(value) -> str:
    from .auth import LABEL
    if not isinstance(value, str) or not value.strip() or len(value) > 120 or not LABEL.fullmatch(value):
        raise Refused('invalid', 'purpose is plain one-line text of 1–120 characters.')
    return value.strip()


def iso(wall: float | None) -> str | None:
    return None if wall is None else datetime.datetime.fromtimestamp(wall, datetime.timezone.utc).isoformat(timespec='seconds')


class Refused(Exception):
    """A call the controller did not run: nothing was sent to the browser. The message is for the caller."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details

    def payload(self) -> dict:
        return {'refused': self.code, 'message': str(self), **self.details}


@dataclasses.dataclass(eq=False)
class Session:
    """One client connection: an agent's MCP session or a plain API connection."""
    id: str
    principal: object                      # peers.Principal: .kind, .mode, .uid, .pid
    label: str = ''
    kind: str = 'mcp'
    page_epoch: int | None = None          # the epoch of its last look at the page (snapshot, screenshot)
    desktop_epoch: int | None = None       # ... and at the desktop (screenshot, window list)
    dialog_epoch: int | None = None        # ... and at an open dialog only (the answer every tool gets while one is)
    chooser_epoch: int | None = None       # ... and at an open file chooser only (the same answer, for an upload)
    tab_generation: int | None = None      # the engine generation in which it chose its own tab
    created: float = dataclasses.field(default_factory=time.time)
    identity: dict = dataclasses.field(default_factory=dict)
    purpose: str = ''
    cwd: str = ''
    scope: str = 'full'
    tools: frozenset | None = None         # the only tools this seat may use, None for no such list
    closed: bool = False
    view_generation: int = 0
    notices: list = dataclasses.field(default_factory=list)
    recent_input_window: bool = True
    max_busy_s: float | None = None

    def describe(self) -> dict:
        return {'session': self.id, 'principal': self.principal.kind, 'label': self.label,
                'who': who(self), 'identity': dict(self.identity)}


class Lease:
    def __init__(self, session: Session, purpose: str, ttl: float, now: float, wall: float, *, auto=False, granted=False):
        self.session, self.purpose, self.ttl, self.auto = session, purpose, ttl, auto
        self.acquired = wall
        self.started = now
        self.granted = granted
        self.release_pending = False
        self.expires = now + ttl
        self.busy = 0                      # input calls of the holder in flight: the lease cannot expire under them
        self.busy_since: float | None = None
        self.busy_task: asyncio.Task | None = None
        self.stall_cancelled = False
        self.flow = False

    def describe(self, now: float) -> dict:
        return {**self.session.describe(), 'purpose': self.purpose, 'since': iso(self.acquired),
                'expires_in_s': None if self.busy else max(0, round(self.expires - now)), 'credential_flow': self.flow,
                'granted': self.granted}


@dataclasses.dataclass
class Waiting:
    session: Session
    purpose: str
    since: float
    seen: float

    def describe(self, place: int) -> dict:
        return {**self.session.describe(), 'purpose': self.purpose, 'since': iso(self.since), 'place': place}


@dataclasses.dataclass
class Request:
    session: Session
    purpose: str
    since: float
    created: float
    id: str = dataclasses.field(default_factory=lambda: secrets.token_urlsafe(12))
    state: str = 'pending'
    telegram: str = 'none'
    deadline: float | None = None
    telegram_attempted: bool = False
    resuming: bool = False
    answered_by: str = 'owner_ui'          # retained for the deferred Resume journal; never display authority

    def describe(self, now: float) -> dict:
        return {'id': self.id, **self.session.describe(), 'purpose': self.purpose, 'since': iso(self.since),
                'state': self.state, 'telegram': self.telegram,
                **({'resume_in_s': max(0, math.ceil((self.deadline or now) - now))}
                   if self.state == 'deferred' else {})}


@dataclasses.dataclass
class Transfer:
    session: Session | None
    purpose: str
    since: float
    seen: float                           # last progress event, on the controller's monotonic clock


class Flow:
    """A credential flow (the login track): it holds the lease from fill to verified submit. Every step
    calls check(); a takeover, a stop or the flow's expiry revokes it, and the next check refuses."""

    def __init__(self, control: 'Control', session: Session, target_id: str, purpose: str, expires: float):
        self.control, self.session, self.target_id, self.purpose = control, session, target_id, purpose
        self.epoch = control.epoch
        self.expires = expires
        self.revoked: str | None = None

    def check(self):
        c = self.control
        if self.revoked or c.flow is not self or c.epoch != self.epoch or c.mode != 'agents':
            raise Refused('flow_revoked', 'The credential flow was interrupted (' + (self.revoked or c.epoch_reason)
                          + '); nothing more is filled or submitted.')

    async def step(self, fn):
        """One fill or submit: serialized with every other input, and only while the flow still holds."""
        async with self.control.lock:
            self.check()
            return await fn()

    def end(self):
        self.control.end_flow(self)


class EventLog:
    """The last EVENTS control, lease, auth, download, engine and login events, numbered, for browser_wait.
    Never a value: an auth event names its request, never the code."""

    def __init__(self, size: int = EVENTS, wall=time.time):
        self.items = collections.deque(maxlen=size)
        self.seq = 0
        self.wall = wall
        self._changed = asyncio.Event()

    def add(self, kind: str, data: dict) -> dict:
        self.seq += 1
        event = {'seq': self.seq, 'at': iso(self.wall()), 'kind': kind, **data}
        self.items.append(event)
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
        return event

    def since(self, seq: int, kinds=None) -> list:
        return [e for e in self.items if e['seq'] > seq and (not kinds or e['kind'] in kinds)]

    async def wait(self, seq: int, kinds=None, timeout: float = 30.0) -> list:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while True:
            found = self.since(seq, kinds)
            remaining = deadline - loop.time()
            if found or remaining <= 0:
                return found
            changed = self._changed
            try:
                await asyncio.wait_for(changed.wait(), remaining)
            except TimeoutError:
                pass


class Control:
    def __init__(self, epoch_file: pathlib.Path, *, clock=time.monotonic, wall=time.time, lease_ttl: float = LEASE_TTL,
                 log=lambda text: None):
        self.epoch_file = pathlib.Path(epoch_file)
        self.clock, self.wall, self.lease_ttl, self.log = clock, wall, lease_ttl, log
        self._unsaved = False              # the last epoch write failed (logged once until one succeeds)
        self.events = EventLog(wall=wall)
        self.listeners: list = []          # fn(reason) after every advance
        # A controller restart is an epoch change: nothing a client saw before it is trusted.
        self.epoch = self._read_epoch()
        self.epoch_reason = ''
        self.mode, self.mode_since, self.mode_by = 'agents', wall(), None
        self.lease: Lease | None = None
        self.flow: Flow | None = None
        self.waiting: dict[str, Waiting] = {}
        self.requests: dict[str, Request] = {}
        self.ended_requests = collections.deque(maxlen=128)
        self.not_now: set = set()
        self.transfers: dict[str, Transfer] = {}
        self.transfer_seen: dict = {}    # bounded, insertion-ordered GUID history, including owner downloads
        self.last_input: dict | None = None
        self.sharing_changed = None
        self.request_ended = None
        self.deferred_ready = None
        self.lock = asyncio.Lock()
        self.pending: set = set()          # the owner's clean-up after its control: agents' input waits for it
        self.owner_pending: set = set()    # input killed by takeover: viewer input waits for proven engine exit too
        self.resuming: object | None = None  # a resume waiting for the owner's fill (its token)
        self.resume_reason = 'button'
        self.stop_periods = 0              # a read spanning Stop is withheld even after a quick Resume
        # Run before any agent's input, after the owner's clean-up (pending); it may refuse (a hook: the clipboard clearing
        # is not one, it never refuses agents' input, #335).
        self.input_gate = None
        self.viewers: dict = {}            # opaque, server-created connection handles; no cookie or device identity
        self.owner_held = False            # a deliberate Hold; Stop has its own existing mode
        self.last_owner_input = self.clock()
        self.last_release_reason = None
        self.absence = None               # one continuous absence, including its value-free password check
        self.absence_started = None       # controller schedules the value-free check immediately
        self._presence_shown = None
        self.advance('controller_start')

    # ---------- the epoch ----------

    def _read_epoch(self) -> int:
        try:
            value = json.loads(self.epoch_file.read_text()).get('epoch')
        except (OSError, ValueError, AttributeError):
            return 0
        return value if type(value) is int and value >= 0 else 0

    def _write_epoch(self):
        """Best effort: the epoch in memory is the authority, and the file only carries it across a controller restart
        (which is itself an advance, and no session survives it). A full disk or an unwritable state folder never stops
        a takeover, a stop, a resume or an expiry; the first failure is logged."""
        try:
            self.epoch_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.epoch_file.with_name('.' + self.epoch_file.name + '.new')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as f:
                json.dump({'epoch': self.epoch, 'reason': self.epoch_reason}, f)
            os.replace(tmp, self.epoch_file)
        except OSError as e:
            if not self._unsaved:
                self.log('<4>ce-browser-controller: the control epoch could not be saved (' + type(e).__name__
                         + '); it holds in memory.')
            self._unsaved = True
            return
        self._unsaved = False

    def advance(self, reason: str) -> int:
        if reason in ('takeover', 'resume', 'stop', 'controller_start', 'engine_reconnect'):
            # Download GUIDs belong to the browser session, not the engine process: only a controller start forgets them.
            self.clear_transfers(forget=reason == 'controller_start')
        if reason in ('takeover', 'resume', 'stop', 'controller_start'):
            for waiter in list(self.waiting.values()):
                self._leave(waiter.session, reason)
        self.epoch += 1
        self.epoch_reason = reason
        self._write_epoch()
        self.events.add('control', {'change': 'epoch', 'epoch': self.epoch, 'reason': reason})
        for listener in list(self.listeners):
            listener(reason)
        return self.epoch

    # ---------- time ----------

    def tick(self):
        """All time-based sharing transitions run here, on the controller's monotonic clock."""
        now = self.clock()
        self._expire_transfers(now)
        for viewer, info in list(self.viewers.items()):
            if now - info['seen'] >= VIEWER_SILENT:
                del self.viewers[viewer]
        self._presence_changed()
        for waiter in list(self.waiting.values()):
            if waiter.session.closed or now - waiter.seen >= WAIT_TTL:
                self._leave(waiter.session, 'expired')
        for request in list(self.requests.values()):
            if request.session.closed or (request.state == 'pending' and now - request.created >= REQUEST_TTL):
                self.end_request(request, 'requester_gone' if request.session.closed else 'expired')
            elif request.state == 'deferred' and request.deadline is not None and now >= request.deadline \
                    and not request.resuming and self.deferred_ready is not None:
                request.resuming = True
                self.deferred_ready(request)
        if self.flow is not None and now >= self.flow.expires:
            self._revoke('flow_expired')
            self.advance('lease_expired')
        lease = self.lease
        if (self.mode == 'agents' and lease is not None and lease.busy and not lease.flow
                and not lease.stall_cancelled
                and lease.session.max_busy_s is not None and lease.busy_since is not None
                and now - lease.busy_since >= lease.session.max_busy_s):
            stalled_task = lease.busy_task
            if stalled_task is None and self.last_input is not None and self.last_input['session'] is lease.session and self.last_input['busy']:
                stalled_task = self.last_input.get('task')
            lease.stall_cancelled = True
            lease.release_pending = True
            if self.last_input is not None and self.last_input['session'] is lease.session and self.last_input['busy']:
                self.last_input['stall_cancelled'] = True
            self.events.add('lease', {'change': 'expiring', 'holder': lease.describe(now),
                                      'purpose': lease.purpose, 'reason': 'stalled'})
            if not lease.granted:
                self.advance('lease_expired')
            if stalled_task is not None and not stalled_task.done():
                stalled_task.cancel()
        if (self.last_input is not None and self.last_input['busy']
                and not self.last_input.get('stall_cancelled')
                and self._input_stalled(now)):
            stalled_task = self.last_input.get('task')
            self.last_input['stall_cancelled'] = True
            if stalled_task is not None and not stalled_task.done():
                stalled_task.cancel()
        if self.mode == 'agents' and lease is not None and not lease.busy and not lease.flow \
                and not self.transferring(lease.session):
            if lease.release_pending or (self.waiting and now - lease.started >= FAIR_TURN):
                self.lease = None
                if lease.release_pending:
                    self.events.add('lease', {'change': 'released', 'holder': lease.describe(now),
                                              'purpose': lease.purpose, 'reason': 'drained'})
                else:
                    self._reset_views(lease.session)
                    new = self.grant_next()
                    if new is not None:
                        self.events.add('lease', {'change': 'passed', 'from': lease.describe(now),
                                                  'to': new, 'purpose': lease.purpose})
                        lease.session.notices.append({'type': 'text', 'text': 'OM Browser: your turn passed to '
                            + new['who'] + ' to ' + new['purpose'] + '. You can ask for another turn with '
                            'browser_request_control {purpose: "..."}.'})
                    else:
                        self.events.add('lease', {'change': 'released', 'holder': lease.describe(now),
                                                  'purpose': lease.purpose, 'reason': 'fair_turn'})
                        lease.session.notices.append({'type': 'text', 'text': 'OM Browser: your turn ended.'
                            ' You can ask for another turn with '
                            'browser_request_control {purpose: "..."}.'})
            elif now >= lease.expires:
                self.lease = None
                self.events.add('lease', {'change': 'expired', 'holder': lease.describe(now), 'purpose': lease.purpose})
                if not lease.granted:
                    self.advance('lease_expired')
        self.grant_next()
        self._sharing_changed()

    # ---------- activity, requests and fair sharing ----------

    def _sharing_changed(self):
        if self.sharing_changed is not None:
            self.sharing_changed()

    def _input_stalled(self, now: float) -> bool:
        last = self.last_input
        if last is None or not last['busy']:
            return False
        limit = last['session'].max_busy_s
        return limit is not None and now - last.get('started', last['ended']) >= limit

    def activity(self) -> dict | None:
        now = self.clock()
        self._expire_transfers(now)
        if self.mode != 'agents':
            return None
        session, what, kind, since = None, '', '', None
        if self.transfers:
            transfer = next(iter(self.transfers.values()))
            session, what, since = transfer.session, transfer.purpose, transfer.since
            kind = 'transfer'
        elif self.flow is not None:
            session, what, kind = self.flow.session, self.flow.purpose, 'credential_flow'
            since = self.lease.acquired if self.lease else session.created
        elif self.last_input is not None and (self.last_input['busy'] or (
                self.lease is None and not self.last_input.get('passive') and now - self.last_input['ended'] < ACTIVE_INPUT_S)):
            session, what, since = (self.last_input[k] for k in ('session', 'purpose', 'since'))
            kind = 'input'
        elif self.lease is not None:
            session, what, kind, since = self.lease.session, self.lease.purpose, 'lease', self.lease.acquired
        if not kind:
            return None
        return {'who': who(session), 'identity': dict(session.identity) if session else {},
                **({'session': session.id, 'principal': session.principal.kind} if session else {}),
                'what': what, 'kind': kind, 'since': iso(since)}

    def transfer(self, guid: str, state: str):
        """Only a download first seen in agent mode is attributed. Lost end events expire after 30 s idle."""
        if state != 'in_progress':
            self.transfers.pop(guid, None)
            self.transfer_seen.pop(guid, None)
            return
        transfer = self.transfers.get(guid)
        if transfer is not None:
            transfer.seen = self.clock()
        elif guid not in self.transfer_seen and self.mode == 'agents':
            session = self.lease.session if self.lease else None
            self.transfers[guid] = Transfer(session, self.lease.purpose if self.lease else 'download',
                                            self.wall(), self.clock())
        self._remember_transfer(guid)

    def _remember_transfer(self, guid: str):
        self.transfer_seen.pop(guid, None)
        self.transfer_seen[guid] = None
        if len(self.transfer_seen) > TRANSFER_SEEN_LIMIT:
            self.transfer_seen.pop(next(iter(self.transfer_seen)))

    def _expire_transfers(self, now: float):
        for guid, transfer in list(self.transfers.items()):
            if now - transfer.seen >= TRANSFER_IDLE_S:
                del self.transfers[guid]
                self._remember_transfer(guid)

    def clear_transfers(self, *, forget=False):
        """Owner and engine epochs drop attribution. The GUID history (owner-started downloads included) survives an
        engine disconnect or reconnect, because Chromium keeps reporting the same downloads; only a controller start
        (a new Control) begins with none."""
        for guid in self.transfers:
            self._remember_transfer(guid)
        self.transfers.clear()
        if forget:
            self.transfer_seen.clear()

    def transferring(self, session: Session) -> bool:
        self._expire_transfers(self.clock())
        return any(info.session is session for info in self.transfers.values())

    def refresh_waiter(self, session: Session):
        if session.id in self.waiting:
            self.waiting[session.id].seen = self.clock()

    def waiting_state(self) -> list:
        return [w.describe(i) for i, w in enumerate(self.waiting.values(), 1)]

    def join(self, session: Session, purpose: str) -> dict:
        waiter = self.waiting.get(session.id)
        if waiter is None:
            waiter = Waiting(session, purpose, self.wall(), self.clock())
            self.waiting[session.id] = waiter
            self.events.add('lease', {'change': 'joined', 'holder': waiter.describe(len(self.waiting)), 'purpose': purpose})
            if self.lease is not None and self.lease.session is not session:
                self.lease.session.notices.append(waiter)
        else:
            waiter.purpose, waiter.seen = purpose, self.clock()
        return self.waiting_details(session)

    def waiting_details(self, session: Session) -> dict:
        waiting = self.waiting_state()
        return {'holder': self.lease.describe(self.clock()) if self.lease else None, 'waiting': waiting,
                'place': next((w['place'] for w in waiting if w['session'] == session.id), None)}

    def _leave(self, session: Session, reason: str):
        waiter = self.waiting.pop(session.id, None)
        if waiter is not None:
            self.events.add('lease', {'change': 'left', 'holder': {**session.describe(), 'since': iso(waiter.since),
                                                                'purpose': waiter.purpose}, 'purpose': waiter.purpose,
                                      'reason': reason})

    def grant(self, session: Session, purpose: str) -> dict | None:
        if self.mode != 'agents' or self.lease is not None or session.closed:
            return None
        self.waiting.pop(session.id, None)
        self._reset_views(session)
        session.notices = [notice for notice in session.notices if isinstance(notice, dict)]
        session.notices.extend(self.waiting.values())
        self.lease = Lease(session, purpose, self.lease_ttl, self.clock(), self.wall(), granted=True)
        self.lease.expires = self.clock() + GRANT_TTL
        holder = self.lease.describe(self.clock())
        self.events.add('lease', {'change': 'granted', 'holder': holder, 'purpose': purpose})
        return holder

    @staticmethod
    def _reset_views(session: Session):
        session.view_generation += 1
        session.page_epoch = session.desktop_epoch = session.dialog_epoch = session.chooser_epoch = None

    def grant_next(self) -> dict | None:
        if self.mode != 'agents' or self.lease is not None:
            return None
        while self.waiting:
            waiter = next(iter(self.waiting.values()))
            if waiter.session.closed:
                self._leave(waiter.session, 'disconnected')
            else:
                return self.grant(waiter.session, waiter.purpose)
        return None

    def holder_notices(self, session: Session) -> list:
        notices, session.notices = session.notices, []
        result = []
        for notice in notices:
            if isinstance(notice, dict):
                result.append(notice)
            elif self.lease is not None and self.lease.session is session \
                    and self.waiting.get(notice.session.id) is notice:
                result.append({'type': 'text', 'text': 'OM Browser: ' + who(notice.session)
                               + ' is waiting for the browser to ' + notice.purpose + ' (since '
                               + str(iso(notice.since)) + '). Release it with browser_lease {action: release} '
                               'when you can; after 3 minutes of holding the lease passes.'})
        return result

    def request_control(self, session: Session, purpose: str) -> dict:
        purpose = purpose_label(purpose)
        session.purpose = purpose
        self.tick()
        if self.mode == 'agents':
            if self.flow is not None and self.flow.session is session:
                return {'state': 'granted', 'lease': self.lease.describe(self.clock()), 'epoch': self.epoch}
            if (self.lease is not None and self.lease.session is not session) or self.flow is not None:
                details = self.join(session, purpose)
                return {'state': 'waiting', **details, 'next': 'browser_wait {events:[lease]} for your grant.'}
            return {'state': 'granted', 'lease': self.acquire(session, purpose), 'epoch': self.epoch}
        if session.id in self.not_now:
            return {'state': 'not_now'}
        request = self.requests.get(session.id)
        if request is None:
            if len(self.requests) >= REQUEST_LIMIT:
                raise Refused('request_limit', 'Eight OM Browser requests are already waiting for you.')
            request = Request(session, purpose, self.wall(), self.clock())
            self.requests[session.id] = request
        else:
            request.purpose = purpose
        self.events.add('control', {'change': 'request', 'request': request.id, **session.describe(), 'purpose': purpose})
        self._sharing_changed()
        return {'state': 'asked', 'request_id': request.id, 'since': iso(request.since),
                'next': 'browser_wait {events:[control]} for the owner’s answer.'}

    def find_request(self, request_id: str) -> Request:
        for request in self.requests.values():
            if request.id == request_id:
                return request
        if request_id in self.ended_requests:
            raise Refused('not_pending', 'That OM Browser request has ended.')
        raise Refused('unknown_request', 'No such OM Browser request.')

    def end_request(self, request: Request, reason: str, *, answered=False):
        if self.requests.get(request.session.id) is not request:
            return
        del self.requests[request.session.id]
        self.ended_requests.append(request.id)
        self.events.add('control', {'change': 'request_ended', 'request': request.id,
                                    **request.session.describe(), 'reason': reason})
        if self.request_ended is not None:
            self.request_ended(request, 'answered' if answered else reason)

    def cancel_deferrals(self):
        # Once Let it has committed (including a fired timer), its Resume is the owner's explicit action.
        # Keep control and other answers cancel only timers that have not converted to that action.
        for request in self.requests.values():
            if request.state == 'deferred':
                request.state, request.deadline, request.resuming = 'pending', None, False
                self.events.add('control', {'change': 'request', 'request': request.id,
                                            **request.session.describe(), 'reason': 'deferral_cancelled'})

    def answer_request(self, request_id: str, answer: str, *, viewer=False, by='owner_ui') -> Request:
        if not isinstance(request_id, str) or answer not in ('let', 'not_now', 'later'):
            raise Refused('invalid', 'An answer names a request_id and let, not_now or later.')
        self.tick()
        request = self.find_request(request_id)
        if self.resuming is not None and self.resume_reason == 'request':
            self.end_request(request, 'resumed')
            raise Refused('not_pending', 'An accepted OM Browser request is already resuming agents.')
        self.cancel_deferrals()
        request.answered_by = by
        self.events.add('control', {'change': 'request_answered', 'request': request.id,
                                    **request.session.describe(), 'answer': answer})
        if answer == 'later':
            request.state, request.deadline = 'deferred', self.clock() + DEFER_S
            if viewer and self.request_ended is not None:
                self.request_ended(request, 'answered')   # withdraw only the card; the deferred request stays
        elif answer == 'let':
            self.commit_request_resume(request, viewer=viewer)
        else:
            self.not_now.add(request.session.id)
            self.end_request(request, answer, answered=viewer)
        return request

    def commit_request_resume(self, request: Request, *, viewer=False):
        """The first bound Let it owns the Resume; later answers to other requests are no longer pending."""
        self.end_request(request, 'let', answered=viewer)
        for other in list(self.requests.values()):
            self.end_request(other, 'resumed')

    def restore_request(self, request: Request):
        """A genuine owner action cancelled an accepted Resume: keep its original prompt/id, without a new card."""
        if request.session.closed or self.mode == 'agents' or request.session.id in self.requests:
            return
        try:
            self.ended_requests.remove(request.id)
        except ValueError:
            pass
        request.state, request.deadline, request.resuming = 'pending', None, False
        self.requests[request.session.id] = request
        self.events.add('control', {'change': 'request', 'request': request.id,
                                    **request.session.describe(), 'purpose': request.purpose})
        self._sharing_changed()

    # ---------- checks ----------

    def _held(self, session: Session | None = None) -> Refused:
        info = self.lease.describe(self.clock())
        details = self.waiting_details(session) if session is not None else {'holder': info}
        waiting = details.get('waiting', [])
        ahead = [w['who'] for w in waiting if w['place'] < (details.get('place') or 1)]
        message = ('The browser is in use by ' + info['who'] + ' to ' + info['purpose'] + ' since '
                   + str(info['since']) + '. ')
        if details.get('place'):
            message += 'You are number ' + str(details['place']) + ' in the waiting list (after ' \
                + ', '.join([info['who'], *ahead]) + '). '
        return Refused('lease_held', message + 'Wait with browser_wait {events: [lease]}: '
                       'OM Browser gives you the lease when your turn comes.', **details)

    def _may_act(self, session: Session):
        if self.mode == 'owner':
            raise Refused('owner_control', 'The owner took control of the browser at ' + str(iso(self.mode_since))
                          + '. Wait for the owner to resume agents (browser_wait for control events).',
                          since=iso(self.mode_since))
        if self.mode == 'stopped':
            raise Refused('stopped', 'The owner stopped all agents at ' + str(iso(self.mode_since))
                          + '. Nothing runs until the owner resumes them.', since=iso(self.mode_since))
        if self.flow is not None:
            details = self.waiting_details(session) if session is not None else {}
            raise Refused('credential_flow', 'A credential flow holds the browser until its submit is verified. '
                          + who(self.flow.session) + ' is working on ' + self.flow.purpose + '. '
                          'Wait with browser_wait {events: [lease]}.', target=self.flow.target_id, **details)

    def check(self, session: Session, *, mutating: bool, reads_page: bool = False, view: str | None = None):
        """Raise Refused unless this call may run now. Read-only calls need no lease; input calls need the
        lease free or theirs, and a fresh view when they point at refs or coordinates."""
        self.tick()
        if self.mode == 'stopped':
            self._may_act(session)
        if not mutating:
            return
        self._may_act(session)
        if self.lease is not None and self.lease.session is not session:
            raise self._held(session)
        self._check_input_view(session, view)

    def _check_input_view(self, session, view):
        page_now = session.page_epoch == self.epoch
        seen = {'page': session.page_epoch, 'desktop': session.desktop_epoch,
                'dialog': session.page_epoch if page_now else session.dialog_epoch,
                'chooser': session.page_epoch if page_now else session.chooser_epoch}.get(view)
        if view is not None and seen != self.epoch:
            what, how = ('desktop', 'take a browser_desktop screenshot') if view == 'desktop' else ('page', 'take browser_snapshot')
            why = ('You have no current view of the ' + what if seen is None else
                   'Your view of the ' + what + ' is older than the control epoch (' + self.epoch_reason + ')')
            raise Refused('stale_view', why + ': ' + how + ' first; refs and coordinates from before are not used.',
                          epoch=self.epoch, observed=seen)

    def _require_input_lease(self, session, arrival, required_lease):
        self.tick()
        self._may_act(session)
        if (self.epoch != arrival or required_lease is None or self.lease is not required_lease
                or required_lease.session is not session or required_lease.release_pending or session.closed):
            raise Refused('dropped', 'The browser input lease changed before forwarding.', epoch=self.epoch)

    async def run_input(self, session: Session, purpose: str, fn, *, view: str | None = None, reads_page: bool = False,
                        arrival: int | None = None, required_lease=_AUTO_LEASE):
        """Run one input call: refused early when it cannot run, then serialized behind the lock. A call that
        waited while the epoch advanced (since `arrival`, the epoch it arrived in, when it did work before
        getting here) is dropped without being sent. A required lease must be the original object; ordinary input
        takes a free lease."""
        if required_lease is not _AUTO_LEASE:
            self._require_input_lease(session, arrival, required_lease)
        if arrival is None:
            self.tick()
            arrival = self.epoch
        def admit():
            if required_lease is _AUTO_LEASE:
                self._check_input(session, purpose, view=view, reads_page=reads_page)
            else:
                self._require_input_lease(session, arrival, required_lease)
                self._check_input_view(session, view)

        await self._wait_input_drain()
        if self.input_gate is not None:
            await self.input_gate()
        if self.epoch != arrival:
            raise Refused('dropped', 'The control epoch changed (' + self.epoch_reason + ') before this input could '
                          'run: it was not sent.', epoch=self.epoch)
        admit()
        async with self.lock:
            await self._wait_input_drain()
            if self.epoch != arrival:
                raise Refused('dropped', 'The control epoch changed (' + self.epoch_reason + ') while this input waited '
                              'in the queue: it was not sent.', epoch=self.epoch)
            admit()
            if self.lease is None:
                purpose = session.purpose or purpose
                self.lease = Lease(session, purpose, self.lease_ttl, self.clock(), self.wall(), auto=True)
                self.events.add('lease', {'change': 'acquired', 'holder': self.lease.describe(self.clock()), 'purpose': purpose})
            lease = self.lease
            now = self.clock()
            current_task = asyncio.current_task()
            if lease.busy == 0:
                lease.busy_since = now
            lease.busy_task = current_task
            lease.busy += 1
            passive = not session.recent_input_window
            prior = (self.last_input if passive and self.last_input is not None
                     and not self.last_input['busy'] and not self.last_input.get('passive')
                     and now - self.last_input['ended'] < ACTIVE_INPUT_S else None)
            activity = {'session': session, 'purpose': lease.purpose or purpose, 'since': self.wall(),
                        'busy': True, 'started': now, 'ended': now, 'task': current_task,
                        **({'passive': True} if passive else {})}
            self.last_input = activity
            if lease.granted:
                lease.granted = False
                self.events.add('lease', {'change': 'started'})
            try:
                return await fn()
            finally:
                lease.busy = max(0, lease.busy - 1)
                if lease.busy == 0:
                    lease.busy_since = None
                    lease.busy_task = None
                ended = self.clock()
                activity.update(busy=False, ended=ended, task=None)
                if (prior is not None and self.epoch == arrival and self.last_input is activity
                        and ended - prior['ended'] < ACTIVE_INPUT_S):
                    self.last_input = prior
                if self.lease is lease and not lease.flow:
                    lease.expires = ended + lease.ttl
                self.tick()

    async def _wait_input_drain(self):
        while self.pending:
            await asyncio.wait(set(self.pending))

    async def forward_input(self, session, dispatch, *, arrival, required_lease, expires_at_ms, verify=None):
        """Forward one bounded renderer command inside strict run_input.

        expires_at_ms uses host event-loop monotonic time. The caller must bound its fixed
        renderer callback by a corresponding renderer-monotonic deadline at each effect.
        Dispatch returns a proved renderer reply or raises. It may raise dropped only
        with proof that the command never reached the renderer. A lost reply holds
        both input paths through the host deadline and leaves the effect uncertain.
        """
        forwarded = False

        async def command():
            nonlocal forwarded
            self._require_input_lease(session, arrival, required_lease)
            if not self.lock.locked() or not required_lease.busy or self.pending or self.owner_pending:
                raise Refused('dropped', 'The browser input fence is unavailable.')
            if verify is not None:
                verify()
                self._require_input_lease(session, arrival, required_lease)
            loop = asyncio.get_running_loop()
            remaining = expires_at_ms - loop.time() * 1000 if type(expires_at_ms) is int else 0
            if not 0 < remaining <= required_lease.ttl * 1000:
                raise Refused('dropped', 'The renderer input deadline is outside the lease.')
            deadline = expires_at_ms / 1000
            settled = loop.create_future()
            self.before_input(settled)
            self.before_owner_input(settled)
            forwarded = True
            try:
                try:
                    reply = await dispatch()
                except (Exception, asyncio.CancelledError) as error:
                    if isinstance(error, Refused) and error.code == 'dropped':
                        raise
                    await asyncio.sleep(max(0, deadline - loop.time()))
                    raise Refused('effect_unknown', 'The renderer input effect could not be verified.') from error
                try:
                    self._require_input_lease(session, arrival, required_lease)
                except Refused as error:
                    raise Refused('effect_unknown', 'Browser control changed after input was forwarded.') from error
                return reply
            finally:
                settled.set_result(None)

        task = asyncio.create_task(command())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if not forwarded:
                task.cancel()
            drained = asyncio.gather(task, return_exceptions=True)
            while not drained.done():
                try:
                    await asyncio.shield(drained)
                except asyncio.CancelledError:
                    continue
            if not forwarded:
                raise Refused('dropped', 'The input was cancelled before forwarding.') from error
            raise

    def _check_input(self, session: Session, purpose: str, **checks):
        """Only an actual refused input joins; internal checks and credential-flow retries are probes."""
        try:
            self.check(session, mutating=True, **checks)
        except Refused as refusal:
            if refusal.code in ('lease_held', 'credential_flow') and self.lease is not None \
                    and self.lease.session is not session:
                refusal.details.update(self.join(session, session.purpose or purpose))
                if refusal.code == 'lease_held':
                    raise self._held(session) from None
            raise

    def observed(self, session: Session, what: str, epoch: int, generation: int | None = None):
        """A look at the page or the desktop that began at `epoch`; it counts only if nothing changed since."""
        if epoch == self.epoch and (generation is None or generation == session.view_generation):
            setattr(session, what + '_epoch', epoch)

    def owner_input(self) -> bool:
        """Whether the owner holds the input now: Take control or Stop agents, and no resume under way (from the moment
        the owner presses Resume, the viewer forwards nothing more and the panel fills nothing more)."""
        return self.mode in OWNER_INPUT_MODES and self.resuming is None and not self.owner_pending

    # ---------- the lease ----------

    def acquire(self, session: Session, purpose: str, ttl: float | None = None) -> dict:
        purpose = plain_label(purpose, 120) or 'agent'
        session.purpose = purpose
        self.tick()
        self._may_act(session)
        ttl = self._ttl(ttl)
        if self.lease is not None and self.lease.session is not session:
            raise self._held(session)
        if self.lease is None:
            self.lease = Lease(session, purpose, ttl, self.clock(), self.wall())
            self.events.add('lease', {'change': 'acquired', 'holder': self.lease.describe(self.clock()), 'purpose': purpose})
        else:
            self.lease.purpose, self.lease.ttl = purpose, ttl
            if not self.lease.granted:
                self.lease.expires = self.clock() + ttl
        return self.lease.describe(self.clock())

    def renew(self, session: Session, ttl: float | None = None) -> dict:
        self.tick()
        if self.lease is None or self.lease.session is not session:
            raise Refused('not_holder', 'You do not hold the browser (it expired, was taken over or was never yours).')
        if not self.lease.flow and not self.lease.granted:
            self.lease.ttl = self._ttl(ttl)
            self.lease.expires = self.clock() + self.lease.ttl
        return self.lease.describe(self.clock())

    def release(self, session: Session) -> bool:
        self.tick()
        lease = self.lease
        if lease is None or lease.session is not session:
            return False
        if lease.flow:
            raise Refused('credential_flow', 'A credential flow holds the browser for you until its submit is verified.')
        if lease.busy:
            lease.release_pending = True
        else:
            self.lease = None
        self.events.add('lease', {'change': 'released', 'holder': lease.describe(self.clock()), 'purpose': lease.purpose})
        self.grant_next()
        return True

    def session_closed(self, session: Session):
        """A connection ended: its lease is released (no epoch change) and a flow it asked for stops."""
        session.closed = True
        self.tick()
        self._leave(session, 'disconnected')
        if session.id in self.requests:
            self.end_request(self.requests[session.id], 'requester_gone')
        self.not_now.discard(session.id)
        if self.flow is not None and self.flow.session is session:
            self.flow.revoked = 'requester_gone'
            self.flow = None
        if self.lease is not None and self.lease.session is session:
            lease = self.lease
            self.lease = None
            self.events.add('lease', {'change': 'released', 'holder': lease.describe(self.clock()),
                                      'purpose': lease.purpose, 'reason': 'disconnected'})
        self.grant_next()

    def _ttl(self, ttl) -> float:
        if ttl is None:
            return self.lease_ttl
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or not 5 <= ttl <= MAX_LEASE_TTL:
            raise Refused('invalid', 'ttl_s is a number of seconds from 5 to ' + str(int(MAX_LEASE_TTL)) + '.')
        return float(ttl)

    # ---------- the owner ----------

    def _revoke(self, reason: str):
        if self.flow is not None:
            self.flow.revoked = reason
            self.events.add('control', {'change': 'flow_revoked', 'reason': reason, 'target': self.flow.target_id})
            self.flow = None
        if self.lease is not None:
            self.events.add('lease', {'change': 'revoked', 'holder': self.lease.describe(self.clock()),
                                      'purpose': self.lease.purpose, 'reason': reason})
            self.lease = None

    def takeover(self, by: str) -> dict:
        """The owner takes control. Always wins and needs no agent's cooperation: the lease and any flow are
        revoked, queued input is dropped (epoch), and agents' input is refused until resume."""
        if self.mode == 'stopped':
            return self.state()            # a gesture or Take control never undoes a deliberate Stop
        self.resuming = None                # a resume still waiting does not happen: the owner took control again
        self.cancel_deferrals()
        if self.mode != 'owner':
            self._revoke('takeover')
            self.mode, self.mode_since, self.mode_by = 'owner', self.wall(), by
            self.last_owner_input = self.clock()
            self.absence = None
            self.advance('takeover')
        return self.state()

    def stop_agents(self, by: str) -> dict:
        """The owner's stop, independent of any model: like a takeover, and no agent tool runs at all
        (status, the guide and waiting excepted) until resume."""
        self.resuming = None
        self.cancel_deferrals()
        self.absence = None
        if self.mode != 'stopped':
            self._revoke('stop')
            self.stop_periods += 1
            self.mode, self.mode_since, self.mode_by = 'stopped', self.wall(), by
            self.advance('stop')
        return self.state()

    def before_input(self, task):
        """Work that must end before any agent's input runs again (clearing the clipboard after the owner's control)."""
        self.pending.add(task)
        def ended(done):
            self.pending.discard(done)
        task.add_done_callback(ended)

    def before_owner_input(self, task):
        """A killed engine can close its reply pipe before its process exits. Confirm exit before viewer input."""
        self.owner_pending.add(task)
        def ended(done):
            if done.cancelled() or done.exception() is not None:
                self.log('<3>ce-browser-controller: engine exit after takeover was not confirmed; viewer input stays held.')
                return
            self.owner_pending.discard(done)
            self.events.add('control', {'change': 'input_ready'})
        task.add_done_callback(ended)

    def resume(self, by: str, reason: str = 'button') -> dict:
        """Agents act again. The owner's Resume goes through server.Controller.resume, which first waits for the
        panel's fill in progress (and a killed engine's exit); page fields keep their values."""
        if self.mode != 'agents':
            self.last_input = None
            self.not_now.clear()
            for request in list(self.requests.values()):
                self.end_request(request, 'resumed')
            self.owner_held = False
            self.absence = None
            self.last_release_reason = reason
            self.mode, self.mode_since, self.mode_by = 'agents', self.wall(), by
            self.advance('resume')
            self.events.add('control', {'change': 'released', 'reason': reason})
        return self.state()

    def begin_resume(self, reason: str = 'button') -> object:
        """A resume starts: the owner's input ends (owner_input) and the panel starts no fill from now on. A takeover
        or a stop meanwhile cancels it (resuming is no longer this token)."""
        self.cancel_deferrals()
        self.resuming = token = object()
        self.resume_reason = reason
        return token

    def end_resume(self, token):
        if self.resuming is token:
            self.resuming = None

    # ---------- authenticated viewer presence (no new agent operation) ----------

    def viewer_open(self):
        self.tick()
        if len(self.viewers) >= 64:
            raise Refused('viewer_limit', 'Too many viewer presence connections.')
        viewer = object()
        self.viewers[viewer] = {'seen': self.clock(), 'visible': False, 'focused': False}
        self._presence_changed()
        return viewer

    def viewer_report(self, viewer, event: str, visible: bool, focused: bool):
        self.tick()
        info = self.viewers.get(viewer)
        if info is None:
            raise Refused('viewer_expired', 'The viewer connection expired; reconnect before acting.')
        was_present = self.presence_state()['present']
        info.update(seen=self.clock(), visible=visible, focused=focused and visible)
        if not was_present and visible and focused and self.resuming is not None \
                and self.resume_reason not in ('button', 'request'):
            self.resuming = None
        # Ordinary activity refreshes an already-owned viewer only. It never takes control or cancels
        # an explicit Resume; `input` is reserved for the first gesture's acknowledged takeover.
        if event in ('input', 'input_confirmed', 'activity') and visible and focused and self.owner_input():
            self.last_owner_input = self.clock()
        self._presence_changed()

    def viewer_close(self, viewer):
        self.viewers.pop(viewer, None)
        self._presence_changed()

    def viewer_present(self, viewer) -> bool:
        info = self.viewers.get(viewer)
        return bool(info and info['visible'] and info['focused'] and self.clock() - info['seen'] < VIEWER_SILENT)

    def hold_owner(self, held: bool) -> dict:
        if self.mode != 'owner' or (self.resuming is not None and self.resume_reason == 'button'):
            raise Refused('owner_control_required', 'Take control before changing Hold control.')
        if self.resuming is not None:
            self.resuming = None
        self.cancel_deferrals()
        self.owner_held = held
        self.last_owner_input = self.clock()
        self.absence = None
        self._presence_changed()
        self.events.add('control', {'change': 'held' if held else 'unheld'})
        return self.state()

    def cancel_idle(self) -> dict:
        self.cancel_deferrals()
        if self.resuming is not None and self.resume_reason == 'idle':
            self.resuming = None
        if self.mode == 'owner' and self.resuming is None:
            self.last_owner_input = self.clock()
            self._presence_changed()
            self.events.add('control', {'change': 'idle_cancelled'})
        return self.state()

    def owner_credential_work(self):
        """Authenticated panel Look/Fill, never a page presence claim. Grace belongs to this episode only."""
        self.presence_state()
        if self.owner_input() and self.absence is not None:
            self.absence.update(credential=True, password=None, check=object())
            if self.absence_started is not None:
                self.absence_started(self.absence)
            self._presence_changed()

    def presence_state(self) -> dict:
        now = self.clock()
        viewers = list(self.viewers.values())
        visible = sum(v['visible'] for v in viewers)
        focused = sum(v['visible'] and v['focused'] for v in viewers)
        reason = None if focused else 'closed' if not viewers else 'hidden' if not visible else 'blurred'
        if self.mode == 'owner' and not self.owner_held:
            if reason is None:
                if self.absence is not None:
                    self.last_owner_input = now       # returning within grace cancels that handoff
                self.absence = None
            elif self.absence is None:
                self.absence = {'since': now, 'password': None, 'reason': reason,
                                'deadline': now + (OWNER_CLOSED if reason == 'closed' else OWNER_AWAY),
                                'credential': False, 'check': object()}
                if self.absence_started is not None:
                    self.absence_started(self.absence)
            else:
                # A close can shorten an existing hidden/blurred grace, never backdate its 10 seconds or
                # extend the earlier handoff. Only a foreground return cancels an absence episode.
                if reason == 'closed' and now + OWNER_CLOSED < self.absence['deadline']:
                    self.absence.update(deadline=now + OWNER_CLOSED, reason='closed')
                elif reason != 'closed' and self.absence['reason'] != 'closed':
                    self.absence['reason'] = reason
        else:
            self.absence = None
        remaining = None
        password = False
        if self.mode == 'owner' and not self.owner_held and self.resuming is None:
            if self.absence is not None:
                # Show the ordinary countdown until the check answers. release_due keeps the conservative
                # bound internally. Authenticated credential work selects grace for this whole episode.
                password = self.absence['password'] is True or self.absence['credential']
                deadline = self.absence['since'] + PASSWORD_AWAY if password else self.absence['deadline']
                reason = reason if password or self.absence['password'] is None else self.absence['reason']
                remaining = max(0, math.ceil(deadline - now))
            else:
                reason = 'idle'
                remaining = max(0, math.ceil(self.last_owner_input + OWNER_IDLE - now))
        return {'viewers': len(viewers), 'visible': visible, 'focused': focused, 'present': bool(focused),
                'state': ('stopped' if self.mode == 'stopped' else 'agents' if self.mode == 'agents'
                          else 'owner_held' if self.owner_held else 'owner_presence'),
                'held': self.owner_held, 'last_reason': self.last_release_reason,
                'release_reason': reason if remaining is not None else None,
                'release_in_s': remaining, 'password_grace': password,
                'password_check_pending': self.absence is not None and self.absence['password'] is None,
                'idle_countdown': remaining if reason == 'idle' and remaining is not None and remaining <= IDLE_WARNING else None}

    def presence_summary(self) -> dict:
        """Shared status/events name control and handoff policy, never who is watching. Counts are UI-only."""
        shown = self.presence_state()
        return {k: shown[k] for k in ('state', 'held', 'last_reason', 'release_reason', 'release_in_s',
                                     'password_grace', 'idle_countdown')}

    def _presence_changed(self):
        shown = self.presence_summary()
        # Shared control events describe transitions, not seconds or watching. The owner's UI counts down
        # locally from a transition's status sample; a warning begins/cancels once, whatever its duration.
        marker = {k: v for k, v in shown.items() if k not in ('release_in_s', 'idle_countdown')}
        marker['idle_warning'] = shown['idle_countdown'] is not None
        marker['password_check_pending'] = self.absence is not None and self.absence['password'] is None
        if self.absence is not None and shown['release_reason'] is not None:
            marker['deadline'] = (self.absence['since'] + PASSWORD_AWAY if shown['password_grace']
                                  else self.absence['deadline'])
        if marker != self._presence_shown:
            self._presence_shown = marker
            if self.mode == 'owner':
                self.events.add('control', {'change': 'presence', **shown})
        self._sharing_changed()

    def release_due(self) -> str | None:
        self.tick()
        shown = self.presence_state()
        # Pending is displayed as the ordinary countdown, but cannot release a possible password early.
        if self.absence is not None and self.absence['password'] is None \
                and self.clock() < self.absence['since'] + PASSWORD_AWAY:
            return None
        return shown['release_reason'] if shown['release_in_s'] == 0 else None

    # ---------- credential flows ----------

    def begin_flow(self, session: Session, target_id: str, purpose: str = 'credential_flow',
                   ttl: float = FLOW_TTL) -> Flow:
        """Hold the browser for a credential flow on `session`'s behalf: from now on nobody's input runs, the
        requester's included, until the flow ends, expires or the owner takes over."""
        self.tick()
        purpose = session.purpose or plain_label(purpose, 120) or 'credential_flow'
        self._may_act(session)
        if self.lease is not None and self.lease.session is not session:
            raise self._held(session)
        if self.lease is None:
            self.lease = Lease(session, purpose, self.lease_ttl, self.clock(), self.wall())
            self.events.add('lease', {'change': 'acquired', 'holder': self.lease.describe(self.clock()), 'purpose': purpose})
        self.lease.flow = True
        self.lease.purpose = purpose
        self.lease.granted = False
        flow = Flow(self, session, target_id, purpose, self.clock() + ttl)
        self.flow = flow
        self.events.add('control', {'change': 'flow_started', 'target': target_id, 'holder': session.describe()})
        return flow

    def end_flow(self, flow: Flow):
        if self.flow is not flow:
            return
        self.flow = None
        if self.lease is not None and self.lease.session is flow.session:
            self.lease.flow = False
            self.lease.expires = self.clock() + self.lease.ttl
        self.events.add('control', {'change': 'flow_ended', 'target': flow.target_id})

    # ---------- reporting ----------

    def state(self) -> dict:
        self.tick()
        now = self.clock()
        return {'epoch': self.epoch, 'epoch_reason': self.epoch_reason, 'mode': self.mode,
                'mode_since': iso(self.mode_since), 'mode_by': self.mode_by,
                'presence': self.presence_summary(),
                'activity': self.activity(), 'waiting': self.waiting_state(),
                'requests': [r.describe(now) for r in self.requests.values()],
                'lease': self.lease.describe(now) if self.lease else None,
                'credential_flow': ({'target': self.flow.target_id, **self.flow.session.describe()}
                                    if self.flow else None),
                **({'takeover_waiting': True} if self.owner_pending else {}),
                **({'resuming': True} if self.resuming is not None else {})}
