"""Authentication waits for a browser tab or the admitted phone pairing operation.

A credential flow (the login track) registers a wait: {request_id, kind, account, labels, the
session and principal it acts for, the tab and its navigation (loader id), expiry}. The registry
asks the relay to prompt the owner (auth.request on /run/om-telegram/browser.sock, one request per
connection), and the relay delivers the reply to control.sock as auth.deliver. A delivery is
accepted only from the relay, only for a pending, unexpired wait of the same kind, once, and only
while the wait's tab is still on the same document; otherwise it is refused and the value dropped.
The owner's Cancel on a code prompt arrives as a code delivery with no value and decision decline:
the wait ends declined. A human-required step (kind human: a passkey, a device approval, a CAPTCHA) is
settled by the owner's Done (approve) or Cancel (decline); it is bound to its tab but not to its document,
because the owner finishing it in the viewer navigates the tab, and a takeover keeps it.

Saved-password logins ask nobody (PES #149, OD3): there is no approval wait and no auth.source check.

A value never leaves the wait it was delivered to: it is not logged, journaled, put in an event or
returned to any client. The consumer (the flow) takes it from wait.result() and fills it.

phone pairing uses the same protected Telegram delivery. A still-admitted phone lease and epoch
bind its reply in place of the tab and document checks.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import secrets
import time

import om_pm_api
from om_phone_cards import PHONE_ID

from .control import iso

KINDS = ('code', 'human', 'control')
#: What a human-required step needs; the relay words each one itself.
FACTORS = ('passkey', 'device_approval', 'captcha', 'other')
DECISIONS = ('approve', 'decline')
DEVICE_DECISIONS = (*DECISIONS, 'no_prompt', 'number_differs', 'another_way')
CONTROL_DECISIONS = (*DECISIONS, 'defer')
MAX_EXPIRY = 900
MAX_CODE = 256
DEVICE_CANCEL_RETRY_S = 5
#: Plain one-line text the relay accepts: no control, invisible joiner, line separator or bidi characters.
LABEL = re.compile(r'[^\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]+\Z')
LABEL_LIMITS = {'task_label': 120, 'service_label': 80, 'account_label': 80}
#: The relay's own refusals of auth.request (impl-b2): passed on as relay_<code>.
RELAY_CODES = frozenset({'invalid', 'rate_limited', 'exists', 'unknown_request', 'unavailable', 'refused'})
#: Exactly the fields of auth.deliver; anything else is refused.
DELIVER_FIELDS = frozenset({'v', 'op', 'request_id', 'kind', 'value', 'decision', 'update_id'})
#: Why a prompt is withdrawn, when the relay should say more than that CE no longer needs it: `answered`, the owner
#: answered in the private viewer.
WITHDRAW_REASONS = ('answered',)


class AuthRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def device_challenge(value):
    """Bounded, nonsecret page facts; no form values or invented number when reading fails."""
    if not isinstance(value, dict) or set(value) != {'prompt', 'number', 'device', 'expiry'}:
        raise AuthRefused('invalid', 'A device challenge has prompt, number, device and expiry.')
    for name, limit in (('prompt', 1600), ('device', 160), ('expiry', 160)):
        text = value[name]
        if text is None and name != 'prompt':
            continue
        if not isinstance(text, str) or len(text) > limit or (name == 'prompt' and not text.strip()) \
                or any(not LABEL.fullmatch(line) for line in text.split('\n') if line):
            raise AuthRefused('invalid', 'Invalid device challenge ' + name + '.')
    if value['number'] is not None and (not isinstance(value['number'], str)
                                      or not re.fullmatch(r'[0-9]{1,3}', value['number'])):
        raise AuthRefused('invalid', 'A match number is one to three ASCII digits or null.')
    return dict(value)


@dataclasses.dataclass(frozen=True, repr=False)
class Delivery:
    """What the owner gave. repr and str never show the value."""
    kind: str
    value: str | None
    decision: str | None
    update_id: int | None

    def __repr__(self):
        return 'Delivery(' + self.kind + (', value=…' if self.kind == 'code' else ', decision=' + str(self.decision)) + ')'

    __str__ = __repr__


@dataclasses.dataclass(eq=False)
class Wait:
    request_id: str
    kind: str
    account: str
    task_label: str
    service_label: str
    account_label: str
    session_id: str
    principal: str
    target_id: str
    loader_id: str
    created: float
    expires: float           # wall clock
    state: str = 'pending'   # pending | delivered | declined | cancelled | expired | undeliverable
    message_id: int | None = None
    reason: str = ''
    future: asyncio.Future | None = None
    factor: str | None = None
    agent_label: str = ''
    purpose_label: str = ''
    challenge: dict | None = None
    origin: str | None = None
    phone_guard: object = None

    def describe(self) -> dict:
        if self.kind == 'control':
            return {'request_id': self.request_id, 'kind': self.kind, 'agent': self.agent_label,
                    'purpose': self.purpose_label, 'session': self.session_id, 'principal': self.principal,
                    'state': self.state, 'reason': self.reason or None,
                    'created': iso(self.created), 'expires': iso(self.expires)}
        return {'request_id': self.request_id, 'kind': self.kind, 'task': self.task_label, 'service': self.service_label,
                'account': self.account_label, 'session': self.session_id, 'principal': self.principal,
                'target': self.target_id, 'state': self.state, 'reason': self.reason or None,
                'created': iso(self.created), 'expires': iso(self.expires),
                **({'factor': self.factor} if self.factor else {}),
                **({'device_challenge': self.challenge} if self.challenge is not None else {})}

    def take(self) -> 'Delivery':
        """The delivery, once: the consumer takes it and the wait keeps no value afterwards."""
        future, self.future = self.future, None
        return future.result()

    def discard(self):
        """Release an untaken private reply when its admitted consumer ends."""
        self.future = None


class RelayUnavailable(Exception):
    pass


class RelayClient:
    """One request per connection to the relay's browser socket; the relay answers one JSON line."""

    def __init__(self, path, timeout: float = 10.0):
        self.path, self.timeout = str(path), timeout

    async def request(self, payload: dict) -> dict:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.path, limit=65536), self.timeout)
        except (OSError, TimeoutError) as e:
            raise RelayUnavailable('the Telegram relay is not reachable (' + type(e).__name__ + ')') from None
        try:
            writer.write((json.dumps(payload) + '\n').encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), self.timeout)
            reply = json.loads(line) if line else None
        except (OSError, TimeoutError, ValueError) as e:
            raise RelayUnavailable('the Telegram relay did not answer (' + type(e).__name__ + ')') from None
        finally:
            writer.close()
        if not isinstance(reply, dict):
            raise RelayUnavailable('the Telegram relay gave no answer')
        return reply


class AuthWaits:
    def __init__(self, relay, events, *, observe=None, wall=time.time, journal=None):
        """observe(target_id) -> the tab's current {'loader_id'} (the engine's page.observe), or raises."""
        self.relay, self.events, self.observe, self.wall = relay, events, observe, wall
        self.journal = journal or (lambda **record: None)
        self.waits: dict = {}

    def has_pending_fold_setup(self) -> bool:
        self.expire()
        return any(
            wait.state == 'pending' and wait.target_id == PHONE_ID and wait.phone_guard is not None
            for wait in self.waits.values()
        )

    def _event(self, wait: Wait, change: str):
        # The event's own kind is `auth` (browser_wait {events: [auth]}); the wait's kind is wait_kind.
        self.events.add('auth', {'change': change, 'request_id': wait.request_id, 'wait_kind': wait.kind,
                                 'target': wait.target_id, 'session': wait.session_id})

    async def register(self, *, kind: str, session, account: str = '', task_label: str = '', service_label: str = '',
                       account_label: str = '', target_id: str = '', loader_id: str = '', expires_in_s: int = 300,
                       factor: str | None = None, agent_label: str = '', purpose_label: str = '',
                       request_id: str | None = None, challenge: dict | None = None,
                       origin: str | None = None, device_number: str | None = None,
                       phone_guard=None, fold_setup: bool | str = False) -> Wait:
        """Register a wait and ask the relay to prompt the owner. Raises AuthRefused when the input is invalid or
        the relay cannot take it (the wait is then undeliverable, never pending)."""
        if kind not in KINDS:
            raise AuthRefused('invalid', 'kind is code, human or control.')
        if phone_guard is not None and (
                kind != 'code' or target_id != PHONE_ID or origin is None or not callable(phone_guard)):
            raise AuthRefused('invalid', 'A phone pairing code needs its admitted phone scope.')
        if (type(fold_setup) is not bool and fold_setup != 'port') or (fold_setup and phone_guard is None):
            raise AuthRefused('invalid', 'phone setup needs its protected pairing scope.')
        if (factor is not None) != (kind == 'human') or (factor is not None and factor not in FACTORS):
            raise AuthRefused('invalid', 'A human-required step names its factor (' + ', '.join(FACTORS) + '), and only it does.')
        if challenge is not None:
            if kind != 'human' or factor != 'device_approval':
                raise AuthRefused('invalid', 'Only a device-approval human step carries a challenge.')
            challenge = device_challenge(challenge)
        if origin is not None:
            if not (kind == 'code' or factor == 'device_approval'):
                raise AuthRefused('invalid', 'Only a code or device-approval request carries an origin.')
            try:
                om_pm_api.checked_origin(origin, 'dev')
            except ValueError:
                raise AuthRefused('invalid', 'Invalid authentication page origin.') from None
        if device_number is not None and (kind != 'code' or origin is None
                or not isinstance(device_number, str) or not re.fullmatch(r'[0-9]{1,3}', device_number)):
            raise AuthRefused('invalid', 'Invalid device match number.')
        labels = ({'agent_label': agent_label, 'purpose_label': purpose_label} if kind == 'control' else
                  {'task_label': task_label, 'service_label': service_label, 'account_label': account_label})
        if kind == 'control' and any((account, task_label, service_label, account_label, target_id, loader_id)):
            raise AuthRefused('invalid', 'A control request has agent_label and purpose_label, with no account or tab.')
        if kind != 'control' and (agent_label or purpose_label or request_id is not None):
            raise AuthRefused('invalid', 'Only a control request supplies agent_label, purpose_label or request_id.')
        for name, value in labels.items():
            limit = LABEL_LIMITS.get(name, 120)
            if not isinstance(value, str) or not LABEL.fullmatch(value) or len(value) > limit \
                    or (kind == 'control' and not value.strip()):
                raise AuthRefused('invalid', name + ' is plain one-line text of at most ' + str(limit)
                                  + ' characters.')
        if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,64}', request_id)
                                       or request_id in self.waits):
            raise AuthRefused('invalid', 'A control request_id is a fresh request identifier.')
        if not isinstance(expires_in_s, int) or isinstance(expires_in_s, bool) or not 30 <= expires_in_s <= MAX_EXPIRY:
            raise AuthRefused('invalid', 'expires_in_s is from 30 to ' + str(MAX_EXPIRY) + ' seconds.')
        if fold_setup and self.has_pending_fold_setup():
            import om_settings
            raise AuthRefused('fold_setup_open', f"A phone setup request for {om_settings.core_snapshot()['owner_name']} is already open.")
        now = self.wall()
        wait = Wait(request_id or secrets.token_urlsafe(18), kind, account, task_label, service_label, account_label, session.id,
                    session.principal.kind, target_id, loader_id, now, now + expires_in_s,
                    future=asyncio.get_running_loop().create_future(), factor=factor,
                    agent_label=agent_label, purpose_label=purpose_label, challenge=challenge, origin=origin,
                    phone_guard=phone_guard)
        self.waits[wait.request_id] = wait
        try:
            reply = await self.relay.request({'v': 1, 'op': 'auth.request', 'request_id': wait.request_id, 'kind': kind,
                                              **labels, 'expires_in_s': expires_in_s,
                                              **({'factor': factor} if factor else {}),
                                              **({'challenge': challenge} if challenge is not None else {}),
                                              **({'origin': origin} if origin is not None else {}),
                                              **({'fold_setup': fold_setup} if fold_setup else {}),
                                              **({'device_number': device_number} if device_number is not None else {})})
        except asyncio.CancelledError:
            if phone_guard is not None:
                self.cancel(wait.request_id, 'the phone pairing call ended')
                wait.discard()
            raise
        except RelayUnavailable as e:
            self._finish(wait, 'undeliverable', str(e))
            if phone_guard is not None:
                wait.discard()
                self._cancel_at_relay(wait)
            raise AuthRefused('relay_unavailable', str(e)) from None
        if not reply.get('ok'):
            code = reply.get('code') if reply.get('code') in RELAY_CODES else 'refused'
            self._finish(wait, 'undeliverable', 'the relay refused the request (' + code + ')')
            if phone_guard is not None:
                wait.discard()
            raise AuthRefused('relay_' + code, wait.reason)
        wait.message_id = reply.get('message_id') if isinstance(reply.get('message_id'), int) else None
        if kind == 'control' and wait.state != 'pending':
            if wait.state not in ('delivered', 'declined'):
                self._cancel_at_relay(wait, 'answered' if wait.reason == 'answered' else None)
            return wait
        self._event(wait, 'pending')
        self.journal(op='auth.request', request_id=wait.request_id, kind=kind, outcome='pending')
        return wait

    async def tell_no_prompt(self, request_id: str, *, task_label: str, service_label: str, origin: str | None,
                             reason_label: str):
        """code.notice: tell j3w1 why a page that asks for a code brought no code prompt. Asks nothing, never raises."""
        try:
            reply = await self.relay.request({
                'v': 1, 'op': 'code.notice', 'request_id': request_id, 'task_label': task_label,
                'service_label': service_label, 'reason_label': reason_label,
                **({'origin': origin} if origin is not None else {})})
            outcome = 'ok' if isinstance(reply, dict) and reply.get('ok') else 'refused:relay'
        except Exception as e:
            outcome = 'failed:' + type(e).__name__
        self.journal(op='code.notice', request_id=request_id, outcome=outcome)

    def _finish(self, wait: Wait, state: str, reason: str = '', result=None):
        wait.state, wait.reason = state, reason
        if wait.future is not None and not wait.future.done():
            if result is not None:
                wait.future.set_result(result)
            else:
                wait.future.set_exception(AuthRefused(state, reason or ('the wait was ' + state)))
                wait.future.exception()       # retrieved: an unawaited cancelled wait is not an error
        self._event(wait, state)

    def expire(self):
        """Pending waits past their expiry end now (the relay drops its prompt on its own as well)."""
        now = self.wall()
        for wait in list(self.waits.values()):
            if wait.state == 'pending' and now >= wait.expires:
                self._finish(wait, 'expired', 'nobody answered in time')
                self._cancel_at_relay(wait)
        # Keep finished waits for status a while, then forget them.
        for rid, wait in list(self.waits.items()):
            if wait.state != 'pending' and now - wait.expires > 3600:
                del self.waits[rid]

    def cancel(self, request_id: str, reason: str) -> bool:
        wait = self.waits.get(request_id)
        if wait is None or wait.state != 'pending':
            return False
        self._finish(wait, 'cancelled', reason)
        self._cancel_at_relay(wait, 'answered' if reason == 'answered' else None)
        self.journal(op='auth.cancel', request_id=request_id, outcome=reason)
        return True

    def cancel_all(self, reason: str, session_id: str | None = None, keep: tuple = (),
                   *, keep_phone: bool = False) -> int:
        """A takeover or a stop cancels every pending wait (a session ending, its own); kinds in `keep` stay
        (a takeover keeps human-required steps: taking over is how the owner does them)."""
        n = 0
        for wait in list(self.waits.values()):
            if keep_phone and wait.phone_guard is not None:
                continue
            if wait.state == 'pending' and wait.kind not in keep and (session_id is None or wait.session_id == session_id):
                n += self.cancel(wait.request_id, reason)
        return n

    async def withdraw(self, request_id: str, reason: str | None = None) -> str:
        """Close the relay's prompt for a wait that ended outside Telegram (the owner answered in the private viewer,
        or the wait ended there navigated, tab_gone or expired), whatever its state here: auth.cancel, so a reply
        that still arrives on Telegram is answered as not used. `answered` makes the prompt say so. Returns ok,
        refused:relay or failed:<error type>; never raises."""
        if reason is not None and reason not in WITHDRAW_REASONS:
            raise ValueError('unknown withdrawal reason')
        try:
            reply = await self.relay.request({'v': 1, 'op': 'auth.cancel', 'request_id': request_id,
                                              **({'reason': reason} if reason else {})})
        except Exception as e:
            return 'failed:' + type(e).__name__
        return 'ok' if isinstance(reply, dict) and reply.get('ok') else 'refused:relay'

    def report_fold_port_timeout(self, wait: Wait):
        self._cancel_at_relay(wait, 'fold_port_timeout')

    def _cancel_at_relay(self, wait: Wait, reason: str | None = None):
        async def tell():
            payload = {'v': 1, 'op': 'auth.cancel', 'request_id': wait.request_id,
                       **({'reason': reason} if reason else {})}
            loop = asyncio.get_running_loop()
            retry_until = loop.time() + (wait.expires - self.wall())
            while True:
                try:
                    await self.relay.request(payload)
                    return
                except RelayUnavailable:
                    if wait.factor != 'device_approval' or wait.state != 'cancelled':
                        return
                # The wait is already closed here. Once it expires, the relay retires the card itself.
                if loop.time() + DEVICE_CANCEL_RETRY_S >= retry_until:
                    break
                await asyncio.sleep(DEVICE_CANCEL_RETRY_S)
                if loop.time() >= retry_until:
                    break
            self.journal(op='auth.cancel', request_id=wait.request_id, outcome='relay_unavailable')
        try:
            asyncio.get_running_loop().create_task(tell())
        except RuntimeError:
            pass

    async def deliver(self, request: dict) -> dict:
        """The relay's auth.deliver. Every refusal drops the value: it is never stored, logged or echoed."""
        try:
            wait = await self._accept(request)
        except AuthRefused as e:
            rid = request.get('request_id') if isinstance(request.get('request_id'), str) else None
            self.journal(op='auth.deliver', request_id=(rid or '')[:64] or None, outcome='refused:' + e.code)
            return {'ok': False, 'code': e.code, 'message': str(e)}
        self.journal(op='auth.deliver', request_id=wait.request_id, kind=wait.kind, outcome=wait.state)
        return {'ok': True}

    async def _accept(self, request: dict) -> Wait:
        if set(request) != DELIVER_FIELDS or request.get('v') != 1:
            raise AuthRefused('invalid', 'auth.deliver holds exactly v, op, request_id, kind, value, decision, update_id.')
        rid, kind, value, decision, update_id = (request['request_id'], request['kind'], request['value'],
                                                 request['decision'], request['update_id'])
        if not isinstance(rid, str) or kind not in KINDS or (update_id is not None and (
                not isinstance(update_id, int) or isinstance(update_id, bool))):
            raise AuthRefused('invalid', 'Malformed delivery.')
        if kind == 'code' and not ((isinstance(value, str) and 0 < len(value) <= MAX_CODE and decision is None)
                                   or (value is None and decision == 'decline')):
            raise AuthRefused('invalid', 'A code delivery carries the code as value and no decision (or no value and '
                              'decline: the owner cancelled).')
        if kind == 'human' and not (decision in DEVICE_DECISIONS and value is None):
            raise AuthRefused('invalid', 'A human step carries approve or decline and no value.')
        if kind == 'control' and not (decision in CONTROL_DECISIONS and value is None):
            raise AuthRefused('invalid', 'A control answer carries approve, decline or defer and no value.')
        wait = self.waits.get(rid)
        if wait is None:
            raise AuthRefused('unknown_request', 'No such authentication request.')
        if wait.state != 'pending':
            raise AuthRefused('not_pending', 'The request was already ' + wait.state + '.')
        if self.wall() >= wait.expires:
            self._finish(wait, 'expired', 'the answer came after the expiry')
            raise AuthRefused('expired', 'The request expired.')
        if kind != wait.kind:
            raise AuthRefused('kind_mismatch', 'The request asked for a different kind of answer.')
        if kind == 'code' and wait.origin is not None and value is not None and update_id is None:
            raise AuthRefused('refused', 'Reply to the protected Telegram code prompt.')
        if kind == 'human' and decision not in DECISIONS and wait.factor != 'device_approval':
            raise AuthRefused('invalid', 'Device-approval answers are only for a device-approval wait.')
        # Bound to the tab and the document it was asked for: a page that navigated or closed gets nothing. A human
        # step is the exception: the owner doing it moves the tab on, and the flow looks at the tab again anyway.
        if wait.phone_guard is not None:
            if not wait.phone_guard():
                self._finish(wait, 'cancelled', 'the phone pairing window ended')
                raise AuthRefused('refused', 'The phone pairing window ended.')
        elif kind not in ('human', 'control'):
            try:
                current = await self.observe(wait.target_id) if self.observe else None
            except Exception:
                current = None
            # Anything may have ended the wait while the tab was checked (the relay, the private viewer, a takeover,
            # the expiry): only a wait that is still pending is ended here, for its tab.
            if wait.state != 'pending':
                raise AuthRefused('not_pending', 'The request was already ' + wait.state + '.')
            if current is None:
                self._finish(wait, 'cancelled', 'the tab is gone or cannot be checked')
                raise AuthRefused('tab_gone', 'The tab the request was for is gone or cannot be checked.')
            if current.get('loader_id') != wait.loader_id or (
                    wait.origin is not None and (current.get('target_id'), current.get('origin'))
                    != (wait.target_id, wait.origin)):
                self._finish(wait, 'cancelled', 'the tab navigated')
                raise AuthRefused('navigated', 'The tab navigated since the request; the answer is not used.')
            if self.wall() >= wait.expires:
                self._finish(wait, 'expired', 'the answer came after the expiry')
                raise AuthRefused('expired', 'The request expired.')
        if wait.state != 'pending':         # anything may have happened while the tab was checked
            raise AuthRefused('not_pending', 'The request was already ' + wait.state + '.')
        declined = decision == 'decline'
        self._finish(wait, 'declined' if declined else 'delivered',
                     result=Delivery(kind, value if kind == 'code' and not declined else None, decision, update_id))
        return wait

    def status(self) -> list:
        self.expire()
        return [w.describe() for w in sorted(self.waits.values(), key=lambda w: w.created)]
