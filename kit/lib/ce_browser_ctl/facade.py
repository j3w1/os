"""The private UI's facade: the running Controller acting as the authenticated owner, with no state of its own.

The controller serves the UI (ce_browser_ui) on /run/ce-browser-api/ui.sock:

    await ce_browser_ui.serve(ui_listen_socket, UiFacade(controller), None)

The UI calls these coroutines only after it checked the peer (uid 0: tailscaled), the owner's Tailscale
login, its own session, the CSRF token and the origin. They act as the principal `owner_ui`, which the
journal keeps apart from the owner's terminal sessions:

    status, subscribe, owner_has_control         what the owner sees (reads: not journaled)
    takeover, resume, stop_agents                the owner's control.* operations, by owner_ui
    downloads, download_path, accept_upload      regular files directly in ~/Downloads/ce-browser
    auth_waits, submit_auth_input                the sign-in waits; a private code is delivered as the
                                                 relay's auth.deliver would be, then the Telegram prompt
                                                 is withdrawn (auth.cancel)
    pm_tree, pm_get, pm_write                    pm.* requests to the vault broker (alias password-manager),
                                                 made by this process (the CE BROWSER CONTROLLER peer) on behalf of
                                                 owner_ui, through the controller's one broker client: a write that
                                                 may have reached the broker without an answer is unknown_outcome.
                                                 The broker keeps the 4.4 tree fields this UI reads.
    pm_search, pm_value, pm_code, pm_pending,    the Passwords page (PES #149 R18): search as the owner types, one
    pm_audit, pm_removed, pm_sync, pm_sync_bulk, value (the Default, a history entry, the note or the TOTP seed) for
    pm_import, pm_proposal_card, pm_confirm      Copy and Reveal, an account's current TOTP code (#530: computed here
                                                 from the seed, which never leaves the controller), the
                                                 pending-proposal count, audit, removed items,
                                                 sync and bulk sync (one result per account), CSV import held in
                                                 memory only (never on disk), and the Default proposals' cards with
                                                 the owner's Confirm or Decline (pm.confirm, channel ui, with the
                                                 binding the broker gives owner_ui, which never reaches the page)
    pm_offers, pm_offer_save, pm_offer_dismiss   the viewer panel's save offers: logins the CE extension saw work,
                                                 saved (once) or dismissed by the owner here, never by the extension
                                                 (native.Native.owner_offers, owner_confirm, owner_dismiss). Update
                                                 adds the password to the account's history; `default: true` is
                                                 Save as Default
    fill_tabs, fill_accounts, fill_login         the viewer panel's fill: the controller fills a tab's login form
                                                 in an owner mode, bound to the control epoch and the document the
                                                 panel looked at (fill.OwnerFill)

A refusal raises control.Refused with a lower-case code. A value (a code, a password, a note, an imported file) is
never logged, journaled, put in an event or an exception's text: pm_get and pm_value return one to the UI's Copy and
Reveal, pm_code a TOTP code (never its seed), and pm_proposal_card the old and new passwords of a Default proposal
(R13: the card shows them to the owner); those are the only places one leaves the controller (a fill puts one into
the page through the engine, never into an answer).
"""
from __future__ import annotations

import asyncio
import base64
import errno
import os
import re
import stat
import time
import unicodedata

import ce_pm_api

from .broker import Broker
from .certs import NET_ERROR
from .control import Refused, iso
from .files import upload_visible
from .native import NativeRefused

PRINCIPAL = 'owner_ui'
#: The Password Manager's production alias; the UI never names an alias or an operation itself.
ALIAS = 'password-manager'
DEV_ALIAS = 'password-manager-dev'
PM_ALIASES = ((ALIAS, 'prod'), (DEV_ALIAS, 'dev'))
REVEALED = ('PASSWORD', 'TOTP_SEED', 'NOTE')
#: EventLog kinds the UI sees as one `control` event: epoch, mode, credential-flow and lease changes.
CONTROL_EVENTS = frozenset({'control', 'lease'})
WORD = re.compile(r'[a-z][a-z0-9_]{0,47}\Z')
#: UTF-8 bytes of an upload's name (the UI's own limit): room for the `.N.part` and ` (N)` suffixes below 255.
MAX_NAME = 200
SUFFIXES = 1000
PART = '.part'
#: Chromium's download in progress; a name beginning with a dot (Chromium's temporary files, the staging
#: folder) is never listed or served.
IN_PROGRESS = '.crdownload'
#: AuthWaits refusals after which the wait is over because of this delivery (it checked the tab or the time).
ENDED_BY_DELIVERY = frozenset({'navigated', 'tab_gone', 'expired'})
UPLOAD_REFUSALS = {
    'partial': 'The upload ended before the whole file arrived, or is not as long as announced; nothing was kept.',
    'no_space': 'The disk is full; nothing was kept.',
    'write_failed': 'The upload could not be written; nothing was kept.',
    'name_taken': 'No free name for the upload; nothing was kept.',
}
MAX_LISTED = 2000
#: The ids the Passwords page names things by (ce_pm_store's forms): never a value, never a name an account answers to.
ACCOUNT_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
ENTRY_ID = re.compile(r'e[0-9a-f]{16}\Z')
PROPOSAL_ID = re.compile(r'p[0-9a-f]{16}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
#: A certificate exception's host as the page names it: a lowercase name or an address literal (no port).
HOST = re.compile(r'[0-9a-z.:-]{1,253}\Z')
#: The values Copy and Reveal read: the Default or a history entry, the note and the TOTP seed. USERNAME is metadata.
VALUE_FIELDS = ('PASSWORD', 'NOTE', 'TOTP_SEED')
#: The period of the codes pm_code shows: ce_password_manager.totp_code's (RFC 6238, python-pyotp's default).
TOTP_PERIOD = 30
#: The audit label of pm_code's seed read (a label grants nothing): the broker's line says the read was for a code.
TOTP_CODE_LABEL = 'totp_code'
#: Bulk sync from the page's multi-select: at most this many accounts per request (the page sends batches).
MAX_BULK = 100
#: How long the pending-proposal count is reused: every page polls it, and each broker call starts a broker process.
PENDING_SECONDS = 10
#: Reads the page repeats (every keystroke of a search, the shell's poll) are journaled only when refused: the journal
#: is bounded (journal.LIMIT) and would otherwise lose the operations that matter.
QUIET = frozenset({'pm.search', 'pm.status'})


def event_type(event: dict) -> str:
    """The word the UI gets for an EventLog event: never its content."""
    kind = event.get('kind')
    if kind in CONTROL_EVENTS:
        return 'control'
    return kind if isinstance(kind, str) and WORD.match(kind) else 'changed'


def plain_name(name) -> bool:
    """One visible file name directly in the downloads folder: no path, no link target, no hidden file."""
    return (isinstance(name, str) and bool(name) and name not in ('.', '..') and not name.startswith('.')
            and '/' not in name and '\0' not in name and len(name.encode('utf-8', 'surrogatepass')) <= 255
            and not any(unicodedata.category(c) in ('Cc', 'Cs') for c in name))


def free_names(name: str):
    """`name`, then `stem (1).ext`, `stem (2).ext`, ...: the names an upload may take, in order."""
    yield name
    stem, dot, ext = name.rpartition('.')
    for n in range(1, SUFFIXES):
        yield (stem + ' (' + str(n) + ')' + dot + ext) if dot and stem and len(ext) <= 16 else name + ' (' + str(n) + ')'


def broker_code(error) -> str:
    """The code a broker failure is reported by: the broker client's nonsecret code (broker.Broker gives one for every
    failure, unknown_outcome included), else what kind of failure."""
    code = getattr(error, 'code', None)
    if isinstance(code, str) and WORD.match(code):
        return code
    if isinstance(error, (OSError, TimeoutError)):
        return 'unavailable'
    return 'failed'


class UiFacade:
    def __init__(self, controller, *, broker=None):
        self.ctl = controller
        self.downloads_dir = controller.config.downloads
        #: The controller's broker client (broker.Broker, shared with the logins and the native host); a test may
        #: give call(request) -> result instead, which gets the same client around it.
        self.broker = Broker(broker) if broker is not None else controller.broker
        #: The `.part` names of uploads being written: listed as uploading, never served.
        self.uploading: set = set()
        #: (monotonic time, answer) of the last pending-proposal count, and the read in flight.
        self.pending_answer = None
        self.pending_read = None

    def _journal(self, op: str, outcome: str = 'ok', **record):
        self.ctl.journal(op=op, principal=PRINCIPAL, outcome=outcome, epoch=self.ctl.control.epoch, **record)

    # ---------- status and control ----------

    async def om_status(self) -> dict:
        """Read the generated projection through the existing owner read socket."""
        from ce_owner_requests import SOCKET
        from ce_telegram_relay import exchange
        try:
            reply = await asyncio.to_thread(exchange, SOCKET, {'v': 1, 'op': 'work.status'})
        except (OSError, ValueError):
            raise Refused('unavailable', 'OS OM status is unavailable.') from None
        if not isinstance(reply, dict) or reply.get('ok') is not True or not isinstance(reply.get('text'), str):
            raise Refused('unavailable', 'OS OM status is unavailable.')
        return {'ok': True, 'text': reply['text']}

    async def om_board(self, initial=False) -> dict:
        """The Workboard page datasets `tasks board build` writes (#440), through the same owner read socket: datasets only.
        The names are ce_work.board.DATASETS, spelled here so the controller loads no status or board module."""
        request = {'v': 1, 'op': 'board.read', 'part': 'page'}
        if initial:
            request['initial'] = True
        return await self._om_datasets(request)

    async def om_now(self) -> dict:
        return await self._om_datasets({'v': 1, 'op': 'board.read', 'part': 'now'})

    async def om_answers(self) -> dict:
        """Read the private, whole-row answer projection through the pinned controller peer."""
        from ce_owner_requests import SOCKET
        from ce_telegram_relay import exchange

        try:
            reply = await asyncio.to_thread(exchange, SOCKET, {'v': 1, 'op': 'board.read', 'part': 'answers'})
        except (OSError, ValueError):
            reply = None
        data = reply.get('answers') if isinstance(reply, dict) and reply.get('ok') is True else None
        if isinstance(data, dict):
            rows, coverage, omitted = (data.get(key) for key in ('answers', 'coverage', 'omitted_answers'))
            fields = {'title', 'answer', 'answered_at', 'state', 'delivery_status', 'overdue'}
            if (isinstance(rows, list) and all(isinstance(row, dict) and row.keys() - {'card_proof'} == fields
                                              and isinstance(row['answer'], str)
                                              and ('card_proof' not in row or isinstance(row['card_proof'], str)
                                                   and SHA256.fullmatch(row['card_proof'])) for row in rows)
                    and type(omitted) is int and omitted >= 0):
                result = {'answers': rows, 'coverage': coverage, 'omitted_answers': omitted}
                if coverage in ('complete', 'partial'):
                    return result
                reason = data.get('reason')
                if (coverage == 'unavailable' and not rows and omitted == 0
                        and reason in ('store', 'control', 'stopped', 'owner', 'busy')):
                    return dict(result, reason=reason)
        raise Refused('unavailable', 'Stored Workboard answers are unavailable.')

    async def om_tab(self, tab) -> dict:
        from ce_owner_requests import SOCKET
        from ce_telegram_relay import exchange

        try:
            reply = await asyncio.to_thread(exchange, SOCKET, {'v': 1, 'op': 'board.read', 'part': 'tab-' + tab}, 30)
        except (OSError, ValueError):
            raise Refused('unavailable', 'The OS Workboard tab is unavailable.') from None
        data = reply.get('tab') if isinstance(reply, dict) and reply.get('ok') is True else None
        if not isinstance(data, dict) or not isinstance(data.get('build'), dict):
            raise Refused('unavailable', 'The OS Workboard tab is unavailable.')
        return data

    async def _om_datasets(self, request):
        from ce_owner_requests import SOCKET
        from ce_telegram_relay import exchange

        DATASETS = ('work', 'releases', 'agents', 'steps', 'build')
        try:
            reply = await asyncio.to_thread(exchange, SOCKET, request, 30)
        except (OSError, ValueError):
            raise Refused('unavailable', 'The OS Workboard is unavailable.') from None
        board = reply.get('board') if isinstance(reply, dict) and reply.get('ok') is True else None
        if not isinstance(board, dict) or not all(isinstance(board.get(name), list) for name in DATASETS):
            raise Refused('unavailable', 'The OS Workboard is unavailable.')
        return {name: board[name] for name in DATASETS}

    async def status(self) -> dict:
        """The controller's status: what the owner's status op shows, without `you` (the UI is no session)."""
        status = self.ctl.status()
        # Only the authenticated owner's UI sees viewer counts. Plain socket status, browser_status and
        # browser_wait use the controller's shared summary and events, which never contain those counts.
        status['control']['presence'] = self.ctl.control.presence_state()
        return status

    async def owner_has_control(self) -> bool:
        """True while no agent can send input. The RFB proxy asks before every input message: one attribute read."""
        return self.ctl.control.owner_input()

    def _takeover(self, confirm: bool = False) -> dict:
        activity = self.ctl.control.activity()
        if activity is not None and not confirm:
            self._journal('control.takeover', outcome='refused:agent_active')
            raise Refused('agent_active', activity['who'] + ' is using OM Browser to ' + activity['what']
                          + '. Confirm Take over to interrupt it.', activity=activity)
        result = self.ctl.control.takeover(PRINCIPAL)
        self._journal('control.takeover')
        return {**result, 'note': 'Agents\' input already sent was not undone; queued input was dropped.'}

    async def takeover(self, confirm: bool = False) -> dict:
        return self._takeover(confirm)

    async def answer_request(self, request_id: str, answer: str) -> dict:
        try:
            return await self.ctl.answer_request(request_id, answer, by=PRINCIPAL)
        except Refused as r:
            self._journal('control.request', outcome='refused:' + r.code)
            raise

    async def stop_agents(self) -> dict:
        result = self.ctl.control.stop_agents(PRINCIPAL)
        self._journal('control.stop_agents')
        return {**result, 'note': 'Agents\' input already sent was not undone; queued input was dropped.'}

    async def resume(self) -> dict:
        result = await self.ctl.resume(PRINCIPAL)
        self._journal('control.resume')
        return result

    async def hold_control(self, held: bool) -> dict:
        result = self.ctl.control.hold_owner(held)
        self._journal('control.hold' if held else 'control.unhold')
        return result

    async def cancel_idle(self) -> dict:
        return self.ctl.control.cancel_idle()

    def presence_control(self, phone):
        if phone is None:
            return self.ctl.control
        selected = self.ctl.phones.get(phone)
        if selected is None:
            raise Refused('phone_unavailable', 'Choose an available phone.')
        return selected.control

    async def viewer_open(self, phone=None):
        return self.presence_control(phone).viewer_open()

    async def viewer_close(self, viewer, phone=None):
        self.presence_control(phone).viewer_close(viewer)

    async def viewer_updates(self, phone):
        control = self.presence_control(phone)
        selected = self.ctl.phones[phone] if phone is not None else None
        while True:
            seen = control.events.seq
            presence = control.presence_summary()
            if selected is not None and selected.browser_owns_control:
                presence.update(release_reason=None, release_in_s=None, idle_countdown=None)
            yield {'mode': control.mode, 'epoch': control.epoch, 'presence': presence}
            await control.events.wait(seen, ('control',), timeout=300)

    async def viewer_report(self, viewer, event: str, visible: bool, focused: bool, phone=None) -> dict:
        control = self.presence_control(phone)
        if phone is not None and event in ('input', 'input_confirmed', 'cancel_idle'):
            raise Refused('invalid', 'Use the selected Phone controls.')
        control.viewer_report(viewer, event, visible, focused)
        if event in ('input', 'input_confirmed'):
            if control.resuming is not None and control.resume_reason in ('button', 'request'):
                raise Refused('control_changed', 'Resume agent is in progress; that gesture was dropped.')
            if not control.viewer_present(viewer):
                raise Refused('viewer_absent', 'Focus the visible viewer before sending input.')
            # Uses the same takeover as the button/terminal: queued input drops, running input is ended with
            # an unknown result, code waits cancel and page reads refuse. Stop and Hold remain sticky.
            if not control.owner_input():
                # Authoritative activity check and takeover are one synchronous section, even if status was stale.
                self._takeover(confirm=event == 'input_confirmed')
            epoch = control.epoch
            while control.owner_pending:
                await asyncio.shield(asyncio.gather(*control.owner_pending))
            async with control.lock:       # confirm that the earlier agent input actually ended
                if control.epoch != epoch or not control.owner_input() or not control.viewer_present(viewer):
                    raise Refused('control_changed', 'Control or viewer presence changed before input could run.')
        elif event == 'cancel_idle':
            if not control.viewer_present(viewer):
                raise Refused('viewer_absent', 'Focus the visible viewer before cancelling idle handoff.')
            control.cancel_idle()
        return {'epoch': control.epoch, 'owner_has_control': control.owner_input()}

    def subscribe(self):
        """Capture the cursor now so changes during the initial status send reach the async iterator.

        Yield type words once per batch so the UI can re-read status without receiving EventLog content.
        """
        events = self.ctl.control.events

        async def updates(seen):
            while True:
                found = await events.wait(seen, timeout=300)
                if not found:
                    continue
                seen = found[-1]['seq']
                kinds = []
                for event in found:
                    kind = event_type(event)
                    if kind not in kinds:
                        kinds.append(kind)
                for kind in kinds:
                    yield {'type': kind}

        return updates(events.seq)

    # ---------- files ----------

    def _folder(self) -> int:
        return os.open(self.downloads_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)

    def _state(self, name: str) -> str:
        """complete; in_progress (Chromium's .crdownload); uploading (a .part being written now); partial (any other
        .part: an upload the controller did not finish, never served)."""
        if name in self.uploading:
            return 'uploading'
        if name.endswith(PART):
            return 'partial'
        return 'in_progress' if name.endswith(IN_PROGRESS) else 'complete'

    async def downloads(self) -> list:
        """Visible regular files directly in the downloads folder, newest first: name, size, state (_state) and
        completed_at."""
        try:
            return await asyncio.to_thread(self._list)
        except OSError:
            pass
        raise Refused('unavailable', 'The downloads folder cannot be read.')

    def _list(self) -> list:
        folder = self._folder()
        found = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not plain_name(entry.name):
                        continue
                    try:
                        fd = os.open(entry.name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
                        try:
                            st = os.fstat(fd)
                            if not stat.S_ISREG(st.st_mode) or not upload_visible(fd):
                                continue
                        finally:
                            os.close(fd)
                    except OSError:
                        continue
                    state = self._state(entry.name)
                    row = {'name': entry.name, 'size': st.st_size, 'state': state,
                           'completed_at': iso(st.st_mtime) if state == 'complete' else None}
                    found.append((st.st_mtime, row))
        finally:
            os.close(folder)
        found.sort(key=lambda item: item[0], reverse=True)
        return [row for _, row in found[:MAX_LISTED]]

    async def download_path(self, name):
        """`<downloads>/<name>` when that is a finished regular file directly in the folder, else None. The UI opens
        the file itself (O_NOFOLLOW below a descriptor of the folder) and serves only a regular file."""
        if not plain_name(name) or self._state(name) != 'complete':
            return None
        found = await asyncio.to_thread(self._regular, name)
        if found:
            self._journal('ui.download')
        return str(self.downloads_dir / name) if found else None

    def _regular(self, name: str) -> bool:
        try:
            folder = self._folder()
        except OSError:
            return False
        try:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
            try:
                return stat.S_ISREG(os.fstat(fd).st_mode) and upload_visible(fd)
            finally:
                os.close(fd)
        except OSError:
            return False
        finally:
            os.close(folder)

    async def accept_upload(self, name, chunks, size_hint):
        """Stream an upload into a new `<name>.part` in the downloads folder, then give it a free name: `name`, or
        `stem (N).ext` when that is taken; nothing is ever overwritten. When the body ends early (the iterator
        raises: ce_browser_ui.web.BodyIncomplete or anything else) or is not `size_hint` long, the part file is
        removed and Refused('partial') raised. Writes run off the event loop. Returns the final path."""
        if not plain_name(name) or name.endswith(PART) or len(name.encode('utf-8')) > MAX_NAME:
            raise Refused('invalid_name', 'An upload is one visible file name of at most ' + str(MAX_NAME)
                          + ' bytes, not ending in ' + PART + '.')
        try:
            folder = self._folder()
        except OSError:
            folder = None
        if folder is None:
            raise Refused('unavailable', 'The downloads folder cannot be written.')
        part = fd = final = failure = None
        written = 0
        try:
            # Opening is quick and stays here; writing and publishing run in a thread that a cancellation waits for
            # (off_loop), so the descriptors are never closed under it.
            part, fd = create_part(folder, name)
            self.uploading.add(part)
            stream = chunks.__aiter__()
            while True:
                try:
                    chunk = await stream.__anext__()
                except StopAsyncIteration:
                    break
                except Exception:
                    failure = 'partial'         # set, not raised here: the body's error is not kept as a context
                    break
                await off_loop(write_all, fd, chunk)
                written += len(chunk)
            if failure is None and size_hint is not None and written != size_hint:
                failure = 'partial'
            if failure is None:
                final = await off_loop(publish, folder, fd, part, name)
        except OSError as e:
            failure = 'no_space' if e.errno == errno.ENOSPC else 'write_failed'
        except Refused as r:
            failure = r.code
        finally:
            if fd is not None:
                os.close(fd)
            if part is not None:
                # Kept, the part name is a second name of the file; not kept, the only one: it goes either way.
                self.uploading.discard(part)
                try:
                    os.unlink(part, dir_fd=folder)
                except OSError:
                    pass
            os.close(folder)
            close = getattr(chunks, 'aclose', None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass
        if failure is not None:
            self._journal('ui.upload', 'refused:' + failure)
            raise Refused(failure, UPLOAD_REFUSALS.get(failure, 'The upload was not kept.'))
        self._journal('ui.upload', detail=str(written) + ' bytes')
        return str(self.downloads_dir / final)

    # ---------- authentication waits ----------

    async def auth_waits(self) -> list:
        auth = self.ctl.auth
        auth.expire()
        return [{'request_id': w.request_id, 'kind': w.kind, 'state': w.state, 'service_label': w.service_label,
                 'account_label': w.account_label, 'task_label': w.task_label, 'expires_at': iso(w.expires)}
                for w in sorted(auth.waits.values(), key=lambda w: w.created)
                if w.kind != 'control' and not (w.kind == 'code' and w.origin is not None)]

    async def submit_auth_input(self, request_id, value) -> dict:
        """The owner's code from the private UI, delivered exactly as the relay's auth.deliver would be (kind code,
        no update id), with every AuthWaits check: pending, unexpired, the same tab and document, once. A wait this
        ended (delivered, or refused navigated, tab_gone or expired) has its Telegram prompt withdrawn, so a late
        reply there is answered as not used instead of being delivered."""
        auth = self.ctl.auth
        wait = auth.waits.get(request_id) if isinstance(request_id, str) else None
        reply = await auth.deliver({'v': 1, 'op': 'auth.deliver', 'request_id': request_id, 'kind': 'code',
                                    'value': value, 'decision': None, 'update_id': None})
        value = None
        rid = wait.request_id if wait is not None else None
        code = None if reply.get('ok') else (reply.get('code') if isinstance(reply.get('code'), str)
                                             and WORD.match(reply['code']) else 'refused')
        # Decided by this call's own answer, never by the wait's state afterwards: anything else (a takeover, another
        # submit, the relay) may have ended the wait meanwhile, and told the relay itself.
        if wait is not None and (code is None or code in ENDED_BY_DELIVERY):
            self.ctl.spawn_task(self._withdraw(wait.request_id, answered=code is None))
        if code is not None:
            self._journal('ui.auth_input', 'refused:' + code, request_id=rid)
            raise Refused(code, 'The code was not used (' + code + ').')
        self._journal('ui.auth_input', request_id=rid, kind='code')
        return {'request_id': rid, 'state': wait.state if wait is not None else 'delivered'}

    async def _withdraw(self, request_id: str, answered: bool):
        """The relay's prompt closes ("Answered in the private viewer." when the code was used), and a reply that
        still comes is not used."""
        outcome = await self.ctl.auth.withdraw(request_id, 'answered' if answered else None)
        self._journal('auth.withdraw', outcome, request_id=request_id)

    # ---------- the Password Manager ----------

    async def _pm(self, op: str, fields: dict, detail: str | None = None, *, alias: bool = True) -> dict:
        code = None
        try:
            # Off the event loop (Broker.call runs the blocking client in a thread). A write sent without an answer is
            # unknown_outcome, which the UI answers with its unknown-outcome guidance; not sent at all, unavailable.
            request = {**fields, 'operation': op, **({'alias': ALIAS} if alias else {})}
            result = await self.broker.call(request, on_behalf=PRINCIPAL)
        except Exception as e:
            code = broker_code(e)
        request = None
        if code is not None:
            # Raised outside the except block: the broker client's error (a UnicodeEncodeError holds the whole
            # request, a value included) is not kept as this refusal's __context__.
            self._journal(op, 'refused:' + code, detail=detail)
            explanation = (ce_pm_api.MESSAGES[code] if op == 'pm.cert' and fields.get('action') == 'accept'
                           and code in ('address_public', 'address_unknown')
                           else 'The Password Manager did not do that (' + code + ').')
            raise Refused(code, explanation)
        if not isinstance(result, dict):
            self._journal(op, 'failed:answer', detail=detail)
            raise Refused('failed', 'The Password Manager gave no answer.')
        if op not in QUIET:
            self._journal(op, detail=detail)
        return result

    async def pm_tree(self) -> dict:
        tree = await self._pm('pm.tree', {})
        try:
            dev = await self._pm('pm.tree', {'alias': DEV_ALIAS}, alias=False)
        except Refused as error:
            if error.code != 'not_bound':
                tree['dev_retry_unavailable'] = True
            return tree
        failures = []
        for account in dev.get('accounts', []):
            failed = [{key: entry[key] for key in ('id', 'last_login', 'login_retry') if key in entry}
                      for entry in account.get('history', []) if (entry.get('last_login') or {}).get('outcome') == 'failure']
            if failed:
                failures.append({'id': account['id'], 'label': account['label'], 'history': failed})
        if failures:
            tree['dev_login_failures'] = failures
        return tree

    async def pm_get(self, account, field) -> dict:
        """One value, by the account's folder (/category/service/account/) and PASSWORD (the Default), TOTP_SEED or NOTE:
        pm.get's account form, which reads exactly that account (never one that merely answers to its name)."""
        import ce_password_manager as pm
        import ce_secrets
        if field not in REVEALED:
            raise Refused('invalid', 'The UI reveals PASSWORD, TOTP_SEED or NOTE.')
        try:
            parts = pm.account_path(account)
        except ce_secrets.Refusal:
            parts = None
        if parts is None:
            raise Refused('invalid', 'An account is its folder: /category/service/account/.')
        result = await self._pm('pm.get', {'account': pm.shown(parts), 'field': field}, detail=field)
        if not isinstance(result.get('value'), str):
            raise Refused('failed', 'The Password Manager gave no value.')
        return {'value': result['value']}

    async def pm_write(self, request) -> dict:
        """pm.write with the UI's {action, account, ...}; the operation, the alias and whom it acts for are the
        controller's to add."""
        if not isinstance(request, dict) or {'operation', 'alias', 'on_behalf', 'label'} & set(request):
            raise Refused('invalid', 'A write is {action, account, ...} without operation, alias, on_behalf or label.')
        action = request.get('action')
        if action == 'remove_account' and (not isinstance(request.get('account'), str)
                                            or not ACCOUNT_ID.fullmatch(request['account'])):
            raise Refused('invalid', 'Removal names the selected account id.')
        if action == 'allow_retry':
            account, entry = request.get('account'), request.get('entry')
            if (not isinstance(account, str) or not ACCOUNT_ID.fullmatch(account)
                    or not isinstance(entry, str) or not ENTRY_ID.fullmatch(entry)):
                raise Refused('invalid', 'A retry names the selected account and entry IDs.')
            aliases = [alias for alias, _, rows in await self._pm_partitions('pm.tree')
                       for row in rows if row.get('id') == account
                       and any(candidate.get('id') == entry for candidate in row.get('history', []))]
            if len(aliases) != 1:
                raise Refused('ambiguous' if aliases else 'absent', 'The entry has no unique owning partition.')
            alias = aliases[0]
            result = await self._pm('pm.write', {**request, 'alias': alias}, detail=action, alias=False)
            if alias == DEV_ALIAS:
                return {key: result[key] for key in ('action', 'changed', 'verified', 'retry_state') if key in result}
            return result
        return await self._pm('pm.write', request, detail=action if isinstance(action, str) and WORD.match(action) else None)

    # ---------- the Passwords page (PES #149 R18) ----------

    @staticmethod
    def _account_ref(account) -> str:
        """An account the page names: its id, or its folder in canonical form (never a name it merely answers to)."""
        import ce_password_manager as pm
        import ce_secrets
        if isinstance(account, str) and ACCOUNT_ID.fullmatch(account):
            return account
        try:
            parts = pm.account_path(account)
        except ce_secrets.Refusal:
            parts = None
        if parts is None:
            raise Refused('invalid', 'An account is its id or its folder: /category/service/account/.')
        return pm.shown(parts)

    async def pm_search(self, query) -> dict:
        """pm.search: the accounts whose label, service, site, origins, username, path or note holds `query` (casefold
        substring), with the fields that matched; never a note. Journaled only when refused (QUIET)."""
        if not isinstance(query, str) or not 1 <= len(query) <= 200 or '\x00' in query:
            raise Refused('invalid', 'A search is 1 to 200 characters.')
        return await self._pm('pm.search', {'query': query})

    async def pm_value(self, account, field, entry=None) -> dict:
        """One value for Copy or Reveal: PASSWORD (the Default, or the history entry `entry`), NOTE or TOTP_SEED.
        {value, field, entry, default}; the only answers besides a proposal's card that carry a value."""
        if field not in VALUE_FIELDS or (entry is not None and (field != 'PASSWORD' or not isinstance(entry, str)
                                                                or not ENTRY_ID.fullmatch(entry))):
            raise Refused('invalid', 'A value is PASSWORD (optionally one history entry), NOTE or TOTP_SEED.')
        fields = {'account': self._account_ref(account), 'field': field, **({'entry': entry} if entry else {})}
        result = await self._pm('pm.get', fields, detail=field)
        got_entry, default = result.get('entry'), result.get('default')
        if not isinstance(result.get('value'), str) or not (got_entry is None or isinstance(got_entry, str)) \
                or not (default is None or isinstance(default, bool)):
            raise Refused('failed', 'The Password Manager gave no value.')
        return {'value': result['value'], 'field': field, 'entry': got_entry, 'default': default}

    async def pm_code(self, account) -> dict:
        """{code, remaining, period}: the account's current TOTP code, for the viewer panel's live codes (#530). The
        seed is read as pm_value reads it (pm.get TOTP_SEED as owner_ui, audited, labelled totp_code), turned into the
        code by ce_password_manager.totp_code here and dropped: it is never in an answer, a log line, the journal or a
        refusal. An account that does not exist is unknown_account, one without a seed no_totp. As the broker's
        pm.totp, a clock that is not synchronized is clock_unsynchronized, before the seed is read."""
        import ce_password_manager as pm
        ref = self._account_ref(account)
        if not pm.clock_synchronized():
            raise Refused('clock_unsynchronized', 'The system clock is not synchronized: no TOTP code is shown.')
        refusal = None
        try:
            result = await self._pm('pm.get', {'account': ref, 'field': 'TOTP_SEED', 'label': TOTP_CODE_LABEL},
                                    detail='TOTP_CODE')
        except Refused as r:
            if r.code != 'absent':
                raise
            refusal = 'absent'
        if refusal is not None:
            # Absent is the broker's word for both an unknown account and a missing field: its record says which.
            try:
                await self._pm('pm.get', {'account': ref, 'field': 'ACCOUNT', 'label': TOTP_CODE_LABEL},
                               detail='ACCOUNT')
            except Refused as r:
                refusal = 'unknown_account' if r.code == 'absent' else r.code
            else:
                refusal = 'no_totp'
            raise Refused(refusal, 'No such account.' if refusal == 'unknown_account' else
                          'This account has no TOTP.' if refusal == 'no_totp' else
                          'The Password Manager did not do that (' + refusal + ').')
        failure = 'failed'
        code = left = seed = None
        try:
            seed = result.get('value')
            result = None
            if isinstance(seed, str) and seed:
                try:
                    # Off the event loop: totp_code waits for the next period when this one is about to end.
                    code, left = await asyncio.to_thread(pm.totp_code, seed)
                except Exception as e:
                    # Only the helper's documented codes are public; anything else is failed.
                    failure = broker_code(e) if broker_code(e) in ('unavailable', 'malformed') else 'failed'
                    e = None
        finally:
            seed = result = None             # a cancellation propagates, without the seed in this frame
        if not isinstance(code, str) or not code.isdigit() or type(left) is not int or not 0 < left <= TOTP_PERIOD:
            raise Refused(failure, 'The Password Manager gave no code (' + failure + ').')
        return {'code': code, 'remaining': left, 'period': TOTP_PERIOD}

    async def pm_pending(self) -> dict:
        """{proposals: n}: the production partition's pending Default proposals, for the status area of every page.
        One pm.status (quiet: never audited, never journaled unless refused) per PENDING_SECONDS, whoever asks."""
        cached = self.pending_answer
        if cached is not None and time.monotonic() - cached[0] < PENDING_SECONDS:
            return dict(cached[1])
        if self.pending_read is None or self.pending_read.done():
            self.pending_read = asyncio.ensure_future(self._read_pending())
        return dict(await asyncio.shield(self.pending_read))

    async def _read_pending(self) -> dict:
        status = await self._pm('pm.status', {}, alias=False)
        by = status.get('proposals_pending_by_partition')
        count = by.get('prod') if isinstance(by, dict) else status.get('proposals_pending')
        if type(count) is not int or count < 0:
            raise Refused('failed', 'The Password Manager gave no proposal count.')
        answer = {'proposals': count}
        self.pending_answer = (time.monotonic(), answer)
        return answer

    async def pm_audit(self, account=None, limit=None) -> dict:
        """pm.audit, newest first: the whole partition's, or one account's (R9). Entries hold no value."""
        fields = {}
        if account is not None:
            fields['account'] = self._account_ref(account)
        if limit is not None:
            if type(limit) is not int or not 1 <= limit <= 1000:
                raise Refused('invalid', 'An audit limit is 1 to 1000.')
            fields['limit'] = limit
        return await self._pm('pm.audit', fields)

    async def pm_removed(self) -> dict:
        """pm.removed: the accounts and entries removed in the last 30 days, restorable (pm.write restore)."""
        return await self._pm('pm.removed', {})

    async def pm_sync(self, account, action) -> dict:
        """pm.sync for one account (ce_pm_api.SYNC_ACTIONS): its one R6 result."""
        if action not in ce_pm_api.SYNC_ACTIONS:
            raise Refused('invalid', 'Sync is on, off, now, seed-on or seed-off.')
        return await self._pm('pm.sync', {'account': self._account_ref(account), 'action': action}, detail=action)

    async def pm_sync_bulk(self, accounts, action) -> dict:
        """R7 from the page's multi-select: one pm.sync per account, in order, each on its own: a refusal is that
        account's result and neither stops nor undoes the others. {action, results: [{account, ok, result | code}]}."""
        if action not in ce_pm_api.SYNC_ACTIONS or action in ce_pm_api.SEED_ACTIONS or not isinstance(accounts, list) \
                or not 1 <= len(accounts) <= MAX_BULK or len(set(map(str, accounts))) != len(accounts) \
                or not all(isinstance(a, str) and ACCOUNT_ID.fullmatch(a) for a in accounts):
            raise Refused('invalid', 'Bulk sync is on, off or now for 1 to ' + str(MAX_BULK) + ' distinct account ids.')
        results = []
        for account in accounts:
            try:
                results.append({'account': account, 'ok': True, 'result': await self.pm_sync(account, action)})
            except Refused as r:
                results.append({'account': account, 'ok': False, 'code': r.code})
        return {'action': action, 'results': results}

    async def pm_import(self, mode, chunks, preview_sha256=None) -> dict:
        """CSV import from the page's upload (R3): the body is read into memory only, at most ce_pm_api.MAX_CSV bytes,
        and goes to the broker's pm.import in one request; nothing of it is ever written to a file. `preview` answers
        the counts and the file's sha256; `apply` needs that sha256 and applies exactly that file. The copy here is
        zeroed once the request is built. Refused too_large past the limit (the caller closes the connection, the
        rest of the body unread) and partial when the body ends early."""
        valid = mode in ce_pm_api.IMPORT_MODES and (mode == 'apply') == (preview_sha256 is not None) and (
            preview_sha256 is None or (isinstance(preview_sha256, str) and re.fullmatch(r'[0-9a-f]{64}', preview_sha256)))
        data = bytearray()
        failure = None if valid else 'invalid'
        try:
            stream = chunks.__aiter__()
            while failure is None:
                try:
                    chunk = await stream.__anext__()
                except StopAsyncIteration:
                    break
                except Exception:
                    failure = 'partial'         # set, not raised here: the body's error is not kept as a context
                    break
                if len(data) + len(chunk) > ce_pm_api.MAX_CSV:
                    failure = 'too_large'
                    break
                data += chunk
                chunk = None
        finally:
            close = getattr(chunks, 'aclose', None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass
        if failure is not None:
            data[:] = bytes(len(data))
            self._journal('pm.import', 'refused:' + failure, detail=mode if mode in ce_pm_api.IMPORT_MODES else None)
            raise Refused(failure, {'invalid': 'An import is preview, or apply with the preview\'s sha256.',
                                    'partial': 'The file ended before it was all sent; nothing was imported.',
                                    'too_large': 'The file is larger than the import limit; nothing was imported.'}
                          [failure])
        fields = {'mode': mode, 'csv_b64': base64.b64encode(data).decode('ascii'),
                  **({'preview_sha256': preview_sha256} if mode == 'apply' else {})}
        data[:] = bytes(len(data))
        try:
            return await self._pm('pm.import', fields, detail=mode)
        finally:
            fields = None

    async def pm_proposal_card(self, proposal) -> dict:
        """A pending Default proposal as the owner's card shows it (R4, R18): the proposal (pm.proposal, without the
        binding the broker gives owner_ui) and, while it is pending, its old and new passwords from the same read
        (pm.proposal values, owner_ui only: an add_default proposal's new password is held in the proposal until it is
        confirmed, never in the history, review B7), {proposal, old: {entry, value} | None, new: {entry, value} | None}.
        A decided one carries no value."""
        if not isinstance(proposal, str) or not PROPOSAL_ID.fullmatch(proposal):
            raise Refused('invalid', 'A proposal is its id.')
        view = await self._pm('pm.proposal', {'proposal': proposal, 'values': True})
        card = {'proposal': {k: v for k, v in view.items() if k not in ('binding', 'old_b64', 'new_b64')},
                'old': None, 'new': None}
        if view.get('state') != 'pending':
            return card
        for side, key in (('old', 'old_entry'), ('new', 'new_entry')):
            entry, encoded = view.get(key), view.get(side + '_b64')
            if entry is None and side == 'new' and encoded is None:
                continue
            if not (isinstance(entry, str) and ENTRY_ID.fullmatch(entry) and isinstance(encoded, str)):
                raise Refused('failed', 'The Password Manager gave a malformed proposal.')
            try:
                value = ce_pm_api.from_b64(encoded)
            except ValueError:
                raise Refused('failed', 'The Password Manager gave a malformed value.') from None
            card[side] = {'entry': entry, 'value': value}
        view = None
        return card

    async def pm_confirm(self, proposal, decision, shown) -> dict:
        """The owner's Confirm or Decline from the card (R4, OD14): pm.confirm with channel ui and the proposal's exact
        binding, which the broker gives owner_ui in pm.proposal and which never reaches the page. `shown` is what the
        card showed, {account, old_entry, new_entry}: when the binding differs, nothing is sent (binding_mismatch)."""
        valid = (isinstance(proposal, str) and PROPOSAL_ID.fullmatch(proposal) and decision in ce_pm_api.DECISIONS
                 and isinstance(shown, dict) and set(shown) == {'account', 'old_entry', 'new_entry'}
                 and isinstance(shown['account'], str) and ACCOUNT_ID.fullmatch(shown['account'])
                 and isinstance(shown['old_entry'], str) and ENTRY_ID.fullmatch(shown['old_entry'])
                 and (shown['new_entry'] is None or (isinstance(shown['new_entry'], str)
                                                     and ENTRY_ID.fullmatch(shown['new_entry']))))
        if not valid:
            raise Refused('invalid', 'A decision is confirm or decline for one proposal, with what its card showed.')
        view = await self._pm('pm.proposal', {'proposal': proposal})
        binding = view.get('binding')
        if not isinstance(binding, dict) or set(binding) != ce_pm_api.BINDING_FIELDS:
            binding = None
            self._journal('pm.confirm', 'refused:refused', detail=decision)
            raise Refused('refused', 'The Password Manager gave no binding for this proposal; nothing was decided.')
        if any(binding.get(k) != shown[k] for k in ('account', 'old_entry', 'new_entry')):
            binding = None
            self._journal('pm.confirm', 'refused:binding_mismatch', detail=decision)
            raise Refused('binding_mismatch', 'The proposal is not the one the card showed; nothing was decided.')
        request = {'proposal': proposal, 'decision': decision, 'binding': dict(binding), 'channel': 'ui'}
        binding = view = None
        try:
            result = await self._pm('pm.confirm', request, detail=decision)
        finally:
            request = None
        return {k: result.get(k) for k in ('state', 'account', 'revision', 'sync')}


    # ---------- the viewer panel: save offers and the fill ----------

    async def _offers(self, op: str, call):
        code = None
        try:
            result = await call
        except NativeRefused as r:
            code, message = r.code, str(r)
        if code is not None:
            self._journal(op, 'refused:' + code)
            raise Refused(code, message)
        self._journal(op, outcome='unknown' if isinstance(result, dict) and result.get('outcome') == 'unknown' else 'ok')
        return result

    async def pm_offers(self) -> dict:
        """The save offers the owner may act on: site, username, update or create, and partial ones; never a value."""
        try:
            return await self.ctl.native.owner_offers()
        except NativeRefused as r:
            raise Refused(r.code, str(r)) from None

    async def pm_offer_save(self, request) -> dict:
        """Save an offer: {offer_id, account, expected_version} (Update: a history entry) or {offer_id, new: {path,
        label}}, with `default: true` for Save as Default."""
        return await self._offers('ui.offer_save', self.ctl.native.owner_confirm(request))

    async def pm_offer_dismiss(self, offer_id) -> dict:
        async def dismiss():
            return self.ctl.native.owner_dismiss(offer_id)
        return await self._offers('ui.offer_dismiss', dismiss())

    # ---------- private-host certificate exceptions (PES #149 R12 c) ----------

    async def _pm_partitions(self, op):
        """Read the two broker aliases; an unbound optional dev partition is absent, any other failure is a failure.
        Never guess the owning alias from the page, a path, or an unread partition."""
        partitions = []
        for alias, partition in PM_ALIASES:
            try:
                result = await self._pm(op, {'alias': alias}, alias=False)
            except Refused as r:
                if alias != ALIAS and r.code == 'not_bound':
                    continue
                raise
            rows = result.get('accounts')
            if not isinstance(rows, list):
                raise Refused('failed', 'The Password Manager gave no account list.')
            partitions.append((alias, partition, rows))
        return partitions

    async def pm_cert_list(self) -> dict:
        """The reachable certificate-management view: exception records from both partitions, metadata only."""
        accounts = []
        for alias, partition, rows in await self._pm_partitions('pm.tree'):
            for row in rows:
                if isinstance(row, dict) and row.get('cert_exceptions'):
                    accounts.append({**{k: row.get(k) for k in ('id', 'path', 'label', 'cert_exceptions')},
                                     'alias': alias, 'partition': partition})
        return {'accounts': accounts}

    async def pm_cert_revoke(self, account, host) -> dict:
        """Revoke every exception of `host` on one account (the account view's Revoke): the owner's own change, no
        confirmation. A tab Chromium still lets through on that host closes at its next load (the guard)."""
        if not isinstance(host, str) or not 1 <= len(host) <= 253 or not HOST.fullmatch(host) \
                or not isinstance(account, str) or not ACCOUNT_ID.fullmatch(account):
            raise Refused('invalid', 'Revoke names the account id and a lowercase host without a port.')
        aliases = [alias for alias, _, rows in await self._pm_partitions('pm.accounts')
                   for row in rows if isinstance(row, dict) and row.get('id') == account]
        if len(aliases) != 1:
            raise Refused('ambiguous' if aliases else 'absent', 'The account has no unique owning partition.')
        return await self._pm('pm.cert', {'alias': aliases[0], 'account': account, 'action': 'revoke', 'host': host},
                              detail='revoke', alias=False)

    async def cert_tabs(self) -> dict:
        """The Browser page's certificate offer: the tabs that show a certificate warning now, each with its host, the
        leaf's SHA-256, Chromium's error, whether the host is private, and, for a private host, the accounts (both
        partitions) whose origins hold it. Metadata only."""
        out = []
        for target, info in sorted(self.ctl.certs.tabs.items()):
            item = {'tab': target, 'host': info['host'], 'sha256': info['sha256'], 'error': info['error'],
                    'private': info['private'], 'accounts': []}
            if info['private']:
                found, failed = await self.ctl.certs.accounts(info['host'], PRINCIPAL)
                item['accounts'] = found
                if failed:
                    item['accounts_unread'] = failed[0]
            out.append(item)
        return {'tabs': out}

    async def cert_accept(self, tab, account) -> dict:
        """Accept this certificate: the tab's warning read again from Chromium (never the page), a private host, one
        account whose origins hold it; pm.cert accept as owner_ui, then the policy window flow (certs.Certs.apply).
        {host, sha256, account, accepted, proceeded, why, page_shown}: no value."""
        self.ctl.certs.require_window()
        if not isinstance(tab, str) or not 1 <= len(tab) <= 128 or not isinstance(account, str) \
                or not ACCOUNT_ID.fullmatch(account):
            raise Refused('invalid', 'Accept names the tab and an account id.')
        certs = self.ctl.certs
        now = await certs.look(tab)
        host, sha256 = now.get('host'), now.get('leaf_sha256')
        if not now.get('interstitial') or not isinstance(host, str):
            raise Refused('no_certificate_interstitial', 'The tab shows no certificate warning now.')
        if not ce_pm_api.private_host(host):
            raise Refused('public_host', 'OS accepts certificate exceptions for private hosts only.')
        if not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
            raise Refused('certificate_unknown', 'Chromium reported no certificate for this warning.')
        found, _ = await certs.accounts(host, PRINCIPAL)
        chosen = next((a for a in found if a['id'] == account), None)
        if chosen is None:
            raise Refused('unknown_account', 'That account has no origin on this host.')
        error = now.get('error') if isinstance(now.get('error'), str) and NET_ERROR.fullmatch(now['error']) else None
        try:
            await self._pm('pm.cert', {'alias': chosen['alias'], 'account': chosen['id'], 'action': 'accept',
                                       'host': host, 'sha256': sha256, **({'error': error} if error else {})},
                           detail='accept', alias=False)
            accepted = 'added'
        except Refused as r:
            if r.code != 'exists':
                raise
            accepted = 'exists'
        result = await certs.apply(tab, host, sha256, on_behalf=PRINCIPAL)
        try:
            shown = not (await certs.look(tab)).get('interstitial')
        except Refused:
            shown = False
        return {'host': host, 'sha256': sha256, 'account': {k: chosen[k] for k in ('alias', 'id', 'label', 'path')},
                'accepted': accepted, 'proceeded': result['proceeded'], 'why': result['why'], 'page_shown': shown}

    async def fill_tabs(self) -> list:
        return await self.ctl.owner_fill.tabs()

    async def fill_accounts(self, tab) -> dict:
        return await self.ctl.owner_fill.accounts(tab)

    async def fill_login(self, tab, account_id, epoch, document) -> dict:
        return await self.ctl.owner_fill.fill(tab, account_id, epoch, document)


# ---------- file operations ----------

async def off_loop(fn, *args, on_cancel=None):
    """fn(*args) in a thread. A cancellation waits until the thread is done before it goes on, so whatever the caller
    cleans up next (closing descriptors, removing the part file) never happens under a running write or link."""
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        if on_cancel is not None:
            on_cancel()
        while not work.done():
            try:
                await asyncio.wait({work})
            except asyncio.CancelledError:
                pass
        if not work.cancelled():
            work.exception()                    # retrieved: the cancellation is what the caller gets
        raise


def create_part(folder: int, name: str):
    """(part name, descriptor) of a new, empty `<name>.part` (or `<name>.N.part`) in the folder, never through a
    link and never over an existing file."""
    for n in range(SUFFIXES):
        part = name + ('' if n == 0 else '.' + str(n)) + PART
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder)
        except FileExistsError:
            continue
        return part, fd
    raise Refused('name_taken', 'No free name for the upload.')


def write_all(fd: int, data: bytes):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def publish(folder: int, fd: int, part: str, name: str):
    """fsync the part file, then give it the first free name: a hard link fails when the name exists, so nothing is
    ever replaced (a rename would replace it). The caller removes the part name. Returns the final name."""
    os.fsync(fd)
    for candidate in free_names(name):
        try:
            os.link(part, candidate, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
        except FileExistsError:
            continue
        os.fsync(folder)
        return candidate
    raise Refused('name_taken', 'No free name for the upload.')
