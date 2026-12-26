"""The owner's fill from the private viewer's Password Manager panel (#137, R9 and R13): the controller puts an
account's username and password into a tab's login form through the engine, and the owner submits it.

The CE extension holds no password: DevTools stays in OM Browser (the owner's decision), so code an agent runs there
can run as the extension. The panel (facade.UiFacade, owner_ui) asks:

    tabs()                                  the browser's tabs, each with its origin, title and `active`: true for the
                                            one tab whose document.visibilityState is "visible" (Chromium reports no
                                            selected tab over CDP; one Runtime.evaluate per tab asks the page, at most
                                            four at once under one deadline for the whole list), false for the rest.
                                            Each tab reads visible, hidden or unknown (no answer in time, an engine
                                            error, a page exception, anything else); all are false unless exactly one
                                            reads visible and none unknown. A tab closed during the read is left out.
                                            A page's own script can misreport it: it only preselects, the owner picks.
    accounts(tab)                           the accounts whose origins include an origin of the tab's login fields,
                                            as the engine reads them (page.login_fields: CDP's frame origins, never
                                            the page's word), with the control epoch and the document (the main
                                            frame's loader) that answer holds for
    fill(tab, account, epoch, document)     the fill: no value in the answer

A fill runs only in an owner mode (Take control or Stop agents, and no resume under way: Control.owner_input), in
the control epoch the panel looked in and on the document it looked at; anything else is refused with a plain
reason, checked again after every wait and right before each value goes in. A field in a plain http frame is filled
only when the address Chromium reports for that frame's document is private, as for browser_login (login.lan_refusal:
address_unknown, address_public), before the vault is asked; so is an https frame whose document loaded through a
certificate exception (R12 c). certs.for_fill checks a fresh acceptance for each error document's own leaf before every
credential primitive (pending, missing and unknown private certificates refuse). Every vault request is made on behalf
of owner_ui. The values go from pm.fill straight into
page.fill_secret, into the field of the frame whose origin the account lists, with that origin and that frame's
document as the engine's expectations: the engine refuses a frame that changed, and redacts the value while the tab
is open. Nothing is submitted: the owner submits. A value never appears in the fill answer, an event, a log line
or the journal.

The owner's Resume waits for a fill the engine is still doing (idle); page fields keep their values. From the
moment Resume is pressed no further value goes in (server.Controller.resume). A fill whose
answer timed out or was lost may still be running in the engine: that engine is killed, and Resume waits until it has
exited (_ended), so a fill held by the page (an alert on focus) sends nothing more once agents have control (a command
the engine had already sent is the browser's).
"""
from __future__ import annotations

import asyncio

import ce_secrets as s

from .control import Refused
from .engine import EngineError, EngineUnavailable
from .login import Ended, Page, _unsafe_form, lan_refusal
from .native import NativeRefused

PRINCIPAL = 'owner_ui'
#: The most accounts the panel lists for one tab.
MAX_ACCOUNTS = 50
#: How long the controller waits for the engine's answer to one page.fill_secret.
FILL_TIMEOUT = 30
#: How long the tab list waits for all its tabs' visibility reads together (seconds), and how many run at once.
VISIBILITY_BUDGET = 3
VISIBILITY_CONCURRENCY = 4
#: Compared in the page, so only a short string comes back, whatever a page's own getter returns.
VISIBILITY = {'expression': "(() => { const v = document.visibilityState; "
                            "return v === 'visible' ? 'visible' : v === 'hidden' ? 'hidden' : 'other'; })()",
              'returnByValue': True}
VISIBLE, HIDDEN, UNKNOWN = 'visible', 'hidden', 'unknown'
#: Engine refusals of page.fill_secret after which nothing was written.
NOT_WRITTEN = frozenset({'navigated', 'origin_mismatch', 'target_gone', 'not_a_page', 'hidden', 'disabled',
                         'not_an_input', 'focus_failed', 'capture_active', 'certificate_pending',
                         'certificate_unaccepted', 'certificate_unknown'})


class OwnerFill:
    def __init__(self, ctl):
        self.ctl = ctl
        self.lock = asyncio.Lock()          # one fill at a time
        self.inflight: set = set()          # page.fill_secret calls the engine is doing now

    @property
    def native(self):
        return self.ctl.native

    def _journal(self, outcome: str, origin=None):
        self.ctl.journal(op='ui.fill', principal=PRINCIPAL, outcome=outcome, origin=origin, epoch=self.ctl.control.epoch)

    # ---------- what the panel shows ----------

    def _listed(self) -> list:
        """The open tabs that show a web page (http or https), with origin and title; never the browser's own pages."""
        return [{'tab': target, 'origin': info['url_origin'], 'title': str(info.get('title') or '')}
                for target, info in self.ctl.targets.items()
                if isinstance(info.get('url_origin'), str) and not info.get('reserved') and not info.get('extension')]

    async def tabs(self) -> list:
        """_listed(), each with `active`: true only for the one still-listed tab read as visible when no other is
        unknown. A tab is left out only when the browser no longer lists it after the reads: a failed read, even
        target_gone (a detached session can say so for a live tab), is unknown. Never fails for this check."""
        listed = self._listed()
        states = await self._states([t['tab'] for t in listed])
        still = {t['tab'] for t in self._listed()}
        listed = [t for t in listed if t['tab'] in still]
        front = [t['tab'] for t in listed if states[t['tab']] == VISIBLE]
        sure = len(front) == 1 and all(states[t['tab']] != UNKNOWN for t in listed)
        for t in listed:
            t['active'] = sure and t['tab'] == front[0]
        return listed

    async def _states(self, targets: list) -> dict:
        """{target: visible, hidden or unknown}: VISIBILITY_CONCURRENCY reads at a time, all within one
        VISIBILITY_BUDGET; a read not finished (or not started) by then, or answered after it, is unknown."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + VISIBILITY_BUDGET
        gate = asyncio.Semaphore(VISIBILITY_CONCURRENCY)

        async def read(target):
            async with gate:
                left = deadline - loop.time()
                if left <= 0:
                    return UNKNOWN
                state = await self._visibility(target, left)
                return state if loop.time() <= deadline else UNKNOWN
        reads = {target: asyncio.ensure_future(read(target)) for target in targets}
        try:
            if reads:
                await asyncio.wait(reads.values(), timeout=max(0.0, deadline - loop.time()))
        finally:
            late = [task for task in reads.values() if not task.done()]
            for task in late:            # past the deadline, or the listing itself was cancelled
                task.cancel()
        if late:
            await asyncio.gather(*late, return_exceptions=True)
        return {target: task.result() if not task.cancelled() and task.exception() is None else UNKNOWN
                for target, task in reads.items()}

    async def _visibility(self, target: str, left: float) -> str:
        try:
            got = await self.ctl.engine.call('cdp.send', {'target': target, 'method': 'Runtime.evaluate',
                                                          'params': dict(VISIBILITY),
                                                          'timeout_ms': max(1, int(left * 1000))}, timeout=left)
        except (EngineError, EngineUnavailable, TimeoutError):
            return UNKNOWN                   # closure is judged from the tab list afterwards, never from a failed read
        result = got.get('result') if isinstance(got, dict) else None
        if not isinstance(result, dict) or 'exceptionDetails' in result:
            return UNKNOWN                   # the page threw: it may be the one in front
        value = result.get('result')
        state = value.get('value') if isinstance(value, dict) and value.get('type') == 'string' else None
        return state if state in (VISIBLE, HIDDEN) else UNKNOWN

    def _tab(self, tab) -> str:
        if not isinstance(tab, str) or tab not in {t['tab'] for t in self._listed()}:
            raise Refused('unknown_tab', 'OM Browser shows no such web page tab now: look at the tab list again.')
        return tab

    async def _look(self, target: str) -> Page:
        try:
            got = await self.ctl.engine.call('page.login_fields', {'target_id': target}, timeout=20)
        except EngineError as e:
            if e.reason in ('target_gone', 'not_a_page'):
                raise Refused('tab_gone', 'The tab is gone.') from None
            raise Refused('unavailable', 'The browser engine could not read the tab (' + e.reason + ').') from None
        except (EngineUnavailable, TimeoutError):
            raise Refused('unavailable', 'The browser engine did not answer.') from None
        return Page.of(got if isinstance(got, dict) else {})

    async def _records(self) -> list:
        try:
            return await self.native.records()
        except NativeRefused as r:
            raise Refused(r.code, str(r)) from None

    async def accounts(self, tab) -> dict:
        """The tab's login fields' origins and the accounts that list one of them, metadata only."""
        target = self._tab(tab)
        epoch = self.ctl.control.epoch
        self.ctl.control.owner_credential_work()
        page = await self._look(target)
        origins = sorted({f['origin'] for f in page.usable('password') + page.usable('username')
                          if isinstance(f.get('origin'), str)})
        found = []
        if origins:
            for _, path, record, _ in await self._records():
                listed = [o for o in origins if o in (record.get('origins') or [])]
                if listed and isinstance(record.get('id'), str):
                    found.append({'account_id': record['id'], 'label': record.get('label'), 'path': path,
                                  'username': record.get('username'), 'auth': record.get('auth'), 'origins': listed})
        return {'tab': target, 'origin': page.origin, 'document': page.loader, 'epoch': epoch,
                'login_origins': origins, 'accounts': found[:MAX_ACCOUNTS]}

    # ---------- the fill ----------

    def _hold(self, epoch: int):
        control = self.ctl.control
        if not control.owner_input():
            raise Refused('agent_in_control', 'Take control (or Stop agents) in the viewer first: OS fills a login only '
                          'while no agent can act. Nothing more was filled.')
        if control.epoch != epoch:
            raise Refused('control_changed', 'Control of OM Browser changed since the panel looked at this tab ('
                          + control.epoch_reason + '): nothing more was filled. Look at the tab again.')

    async def idle(self):
        """Return once the engine is doing no fill of the panel's."""
        while self.inflight:
            await asyncio.wait(set(self.inflight))

    async def _ended(self, call, proc):
        """Until the engine is known to be done with a page.fill_secret: it answered, or never got it. The engine runs
        each request on its own, and the controller's timeout does not stop it: a page's alert on focus can hold a fill
        until after Resume, and the value would then go in. So when the answer timed out or was lost, the engine that
        has it is killed, and this ends once it has exited and the supervisor has dropped it (Engine.run): it sends the
        browser nothing more. A command it had already sent is the browser's."""
        await asyncio.wait({call})
        error = None if call.cancelled() else call.exception()
        lost = isinstance(error, TimeoutError) or (isinstance(error, EngineUnavailable) and error.sent)
        if proc is None or not lost:
            return
        self.ctl.log('<4>ce-browser-controller: a fill from the viewer\'s panel did not answer; the engine is restarted '
                     'so that it puts nothing in later')
        proc.kill()
        await proc.wait()
        while self.ctl.engine.proc is proc:
            await asyncio.sleep(0.05)

    async def fill(self, tab, account_id, epoch, document) -> dict:
        """Fill the tab's login form for the account; the task goes on if the caller leaves."""
        if type(epoch) is not int or not isinstance(document, str) or not document:
            raise Refused('invalid', 'A fill names the epoch and the document the panel looked at.')
        if self.ctl.control.owner_input() and self.ctl.control.epoch == epoch:
            self.ctl.control.owner_credential_work()
        task = self.ctl.spawn_task(self._fill(tab, account_id, epoch, document))
        task.add_done_callback(lambda done: done.cancelled() or done.exception())   # retrieved when nobody waits
        return await asyncio.shield(task)

    async def _fill(self, tab, account_id, epoch, document) -> dict:
        origin = None
        try:
            async with self.lock:
                result = await self._filling(tab, account_id, epoch, document)
            origin = result.get('origin')
        except Refused as r:
            self._journal('refused:' + r.code)
            raise
        finally:
            # Completion may be in an absence that began after this fill started. Recheck then too;
            # an earlier empty-page observation cannot shorten the filled password's grace.
            if self.ctl.control.epoch == epoch:
                self.ctl.control.owner_credential_work()
        self._journal('ok', origin=origin)
        return result

    async def _filling(self, tab, account_id, epoch, document) -> dict:
        self._hold(epoch)
        target = self._tab(tab)
        try:
            alias, path, record, _ = await self.native.account(account_id)
        except NativeRefused as r:
            raise Refused(r.code, str(r)) from None
        self._hold(epoch)
        page = await self._look(target)
        self._hold(epoch)
        if page.loader != document:
            raise Refused('document_changed', 'The tab shows another page than the one the panel looked at: nothing was '
                          'filled. Look at the tab again.')
        origins = tuple(o for o in record.get('origins') or () if isinstance(o, str))
        passwords, usernames = page.usable('password', origins), page.usable('username', origins)
        if passwords:
            password = passwords[0]
            same = [f for f in usernames if f['frame_id'] == password['frame_id']
                    and f.get('form_index') == password.get('form_index')]
            username = same[-1] if same else None
            try:
                _unsafe_form(password)
            except Ended as e:
                raise Refused(e.signal, str(e)) from None
            if record.get('auth') != 'password':
                raise Refused('no_password', str(record.get('label') or 'This account') + ' has no saved password (sign-in '
                              'method ' + str(record.get('auth')) + '): nothing was filled.')
        elif usernames:
            password, username = None, usernames[0]
        elif page.usable('password') or page.usable('username'):
            raise Refused('origin_mismatch', 'No login field of this tab is on one of the account\'s sites: nothing was '
                          'filled.')
        else:
            raise Refused('no_login_form', 'The tab shows no login field: nothing was filled.')
        for f in (username, password):
            if f is not None:
                await self.ctl.certs.for_fill(f, PRINCIPAL)
                self._hold(epoch)
            refusal = lan_refusal(f, alias) if f is not None else None
            if refusal is not None:
                raise Refused(refusal.signal, str(refusal))
        values = {}
        try:
            if username is not None:
                values['USERNAME'] = await self._value(alias, path, 'USERNAME', username['origin'], optional=True)
                self._hold(epoch)
            if password is not None:
                values['PASSWORD'] = await self._value(alias, path, 'PASSWORD', password['origin'])
                self._hold(epoch)
            steps = [(f, values.get(what), what) for f, what in ((username, 'USERNAME'), (password, 'PASSWORD'))
                     if f is not None and values.get(what)]
            if not steps:
                raise Refused('no_password', 'The account has no username or password for this form: nothing was filled.')
            return await self._put(target, page, steps, epoch)
        finally:
            values = steps = None

    async def _value(self, alias, path, field, origin, optional=False):
        code = None
        try:
            got = await self.ctl.broker.call({'operation': 'pm.fill', 'alias': alias, 'account': path, 'field': field,
                                              'origin': origin}, on_behalf=PRINCIPAL)
        except s.Coded as e:
            code = e.code
        if code is not None:
            if code == 'absent' and optional:
                return None
            if code == 'absent':
                raise Refused('no_password', 'The account has no saved ' + field.lower() + ': nothing was filled.')
            raise Refused('unavailable' if code in ('unavailable', 'busy', 'rate_limited', 'not_bound') else 'refused',
                          'The Password Manager did not give the ' + field.lower() + ' (' + code + '): nothing was filled.')
        value = got.get('value') if isinstance(got, dict) else None
        got = None
        if not isinstance(value, str) or not value:
            raise Refused('unavailable', 'The Password Manager gave no ' + field.lower() + ': nothing was filled.')
        return value

    async def _put(self, target: str, page: Page, steps: list, epoch: int) -> dict:
        """Each value into its field, right after a last check of control."""
        filled = []
        for field, value, what in steps:
            certificate = await self.ctl.certs.for_fill(field, PRINCIPAL)
            self._hold(epoch)
            ids = {'target_id': target, 'frame_id': field['frame_id'], 'backend_node_id': field['backend_node_id'],
                   'expected_origin': field['origin'], 'loader_id': field['loader_id']}
            proc = self.ctl.engine.proc
            call = asyncio.ensure_future(self.ctl.engine.call('page.fill_secret', {**ids, **certificate, 'value': value},
                                                              timeout=FILL_TIMEOUT))
            ended = self.ctl.spawn_task(self._ended(call, proc))
            self.inflight.add(ended)
            ended.add_done_callback(self.inflight.discard)
            try:
                await asyncio.shield(call)
            except EngineError as e:
                if e.kind == 'refused' and e.reason == 'not_filled':
                    # The field took part of the value: emptied, as an aborted login's field is.
                    await self._clear(ids)
                    raise Refused('not_filled', 'The field did not take the whole ' + what.lower() + ' (the site may allow '
                                  'fewer characters): OM Browser emptied it.') from None
                if e.kind == 'refused' and e.reason in NOT_WRITTEN:
                    if e.reason in ('certificate_pending', 'certificate_unaccepted', 'certificate_unknown'):
                        raise Refused(e.reason, 'The document certificate could not authorize this fill (' + e.reason
                                      + '); nothing more was filled. Look at the tab again.') from None
                    raise Refused('document_changed' if e.reason in ('navigated', 'origin_mismatch') else
                                  'tab_gone' if e.reason in ('target_gone', 'not_a_page') else 'refused',
                                  'The field could not be filled (' + e.reason + ')' + (': the ' + ', '.join(filled).lower()
                                  + ' was filled' if filled else '') + '. Look at the tab again.') from None
                raise Refused('unknown', 'The fill failed part way. Look at the tab before trying again.') from None
            except (EngineUnavailable, TimeoutError):
                raise Refused('unknown', 'The fill was sent but its answer was lost. Look at the tab before trying again.') from None
            else:
                filled.append(what)
                if what == 'PASSWORD':
                    # The extension's offer of this password, when the owner submits it, is the vault's own.
                    self.native.viewer_filled(field['origin'], value)
            finally:
                value = None
        return {'tab': target, 'origin': steps[-1][0]['origin'], 'filled': [w.lower() for w in filled],
                'submitted': False, 'note': 'Filled. Submit the form yourself.'}

    async def _clear(self, ids: dict):
        try:
            await self.ctl.engine.call('page.clear_field', ids, timeout=15)
        except (EngineError, EngineUnavailable, TimeoutError):
            pass
