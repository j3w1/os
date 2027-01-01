"""Private-host certificate exceptions in OM Browser (PES #149 R12 c): the policy window flow, the guard, the agents'
backstop and browser_cert_accept.

Nobody clicks through a certificate error by default: OM Browser's managed policy sets SSLErrorOverrideAllowed false,
and while a tab shows a certificate interstitial the controller refuses agents every tool that could click through one
(tools.py, the backstop to the policy). The Password Manager's ledger is the list of exceptions: each names a private
host of one account's origins and the SHA-256 of the leaf certificate that was accepted (om_pm_store). The engine
reports what Chromium shows (event.certificate): a main frame's certificate interstitial, and every document that loads
although its certificate has an error, in any frame.

The flow (apply), one at a time: when a tab shows a certificate interstitial whose host and leaf the ledger holds
(pm.cert_check),

1. the broker prepares a durable, single-use permit for that host/leaf and consumes it before opening its policy
   window (pm.cert_window prepare/open);
2. the tab is reloaded until Chromium lets its interstitial proceed (Chromium reloads its policy about 5 s after the
   window changes), for at most CERT_WINDOW_S;
3. the engine reads the chain again on that same tab and proceeds by Chromium's own controller only while it is still
   that leaf for that host (page.cert_proceed);
4. the permit is retired before the window is closed again (pm.cert_window close), in a finally, on every path.

The agents' backstop starts before draining input and requesting a window. A successful close holds for another
20 s (an allowance based on measured Chromium policy reload lag, not a Chromium guarantee); a failed close covers
the window's deadline and expiry tick plus that allowance. The broker durably consumes a single-use permit before
open and retires it before close: close can overtake a queued open without letting it reopen. Unknown close/reset
holds input until a successful reconciliation, with no timer escape. A restart first resets the broker fence, then
recovers the root policy file, holding
open or unknown state closed to agents. A reconnect holds input until that generation's scan succeeds; status failures
get bounded retries and visible exhaustion. Timed holds use the monotonic clock.

Chromium then keeps the decision (host, error, chain) for about 7 days. When it lapses, or the owner clears it, the
interstitial shows again and the flow runs again by itself (auto) as long as the ledger holds the exception.

The guard: a document that loaded with a certificate error without a private connected address Chromium reported,
or whose host and leaf the ledger does not hold (an exception
revoked while Chromium still remembers its decision, a decision made before this release, a public host, a leaf
Chromium did not report) closes its tab, with an event and a journal line that hold no value. An agent that held the
lease is told on its next call (certificate_guard).

browser_cert_accept (agents and Hermes): on a tab showing a certificate interstitial for a private host, pm.cert accept
as the controller for that agent (the agent's label in the audit), for the account whose origins hold that host, then
the flow. The owner accepts from the private UI's panel the same way (facade.cert_accept). Nothing here ever holds or
answers a value: hosts, digests and account metadata only.
"""
from __future__ import annotations

import asyncio
import collections
import json
import math
import os
import pathlib
import re
import stat
import time
import urllib.parse

import om_browser_instances as instances
import om_pm_api
import om_secrets as s

from .control import Refused, iso
from .engine import EngineError, EngineUnavailable
from .peers import AGENTS

ALIASES = ('password-manager', 'password-manager-dev')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
NET_ERROR = re.compile(r'(?:net::)?ERR_[A-Z0-9_]{1,64}\Z')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
PATH = re.compile(r'(?:/[a-z0-9][a-z0-9_-]{0,62}){3}/\Z')
#: How long the flow lets Chromium reload its policy before the first reload, and waits after each reload.
POLICY_WAIT = 2.0
RELOAD_WAIT = 1.5
#: Seconds the flow stops short of the window's own end (the broker closes an older window by itself).
WINDOW_MARGIN = 3.0
#: Chromium can retain an old managed policy for 10-12 s after close. Keep agents out for at least 20 s, on a
#: monotonic clock; a failed close also allows the expiry guard's next one-second tick after the broker deadline.
POLICY_RELOAD_MARGIN = 20.0
LOOK_TIMEOUT = 15
SCAN_ATTEMPTS = 3
SCAN_RETRY_WAIT = 1.0
#: A tab whose automatic flow did not proceed is not tried again for that host and leaf for this long.
AUTO_PAUSE = 60.0
#: Guard closures kept for status, and agents' notices per session.
KEPT = 20
MAX_CANDIDATES = 50
#: The audit labels of the controller's own requests (no agent asked for them).
LEDGER_LABEL = 'certificate_ledger'
GUARD_LABEL = 'certificate_guard'
FILL_LABEL = 'certificate_fill'
ADDRESS_REFUSALS = {
    'address_public': ('The host resolves to a public address, possibly mixed with private addresses. OS applies '
                       'certificate exceptions only on private addresses. Nothing was proceeded; tell the owner '
                       'and check the device address and DNS before trying again.'),
    'address_unknown': ('OS could not resolve the host to private addresses. No certificate exception was applied '
                        'and nothing was proceeded. Check the device address and DNS, then load the page again.'),
}


def audit_label(text) -> str | None:
    """A client label the broker accepts (short printable text), from a session's label."""
    label = re.sub(r'[^\x20-\x7e]', '?', str(text or '')).strip()[:120]
    return label or None


def read_window(path=om_pm_api.CERT_WINDOW_FILE, *, trusted_uid=0) -> tuple:
    """Read only a safe, complete root-owned policy file. Absence and uncertain reads are unknown, never closed.
    trusted_uid is for synthetic filesystem fixtures; production always requires root."""
    path = pathlib.Path(path)
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        parent = os.fstat(folder)
        if parent.st_uid != trusted_uid or parent.st_mode & 0o022:
            raise ValueError('unsafe policy folder')
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_uid != trusted_uid or before.st_nlink != 1 \
                    or stat.S_IMODE(before.st_mode) != 0o644 or not 0 < before.st_size <= 4096:
                raise ValueError('unsafe policy window')
            data = json.loads(os.read(fd, 4097))
            after = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
            def identity(st):
                return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if identity(before) != identity(os.fstat(fd)) or identity(before) != identity(after):
                raise ValueError('policy window changed during read')
        finally:
            os.close(fd)
    finally:
        os.close(folder)
    hosts = data.get(om_pm_api.CERT_WINDOW_KEY) if isinstance(data, dict) else None
    if set(data or ()) != {om_pm_api.CERT_WINDOW_KEY} or not isinstance(hosts, list) or len(hosts) > 1:
        raise ValueError('unknown policy window')
    for host in hosts:
        if not isinstance(host, str) or not om_pm_api.private_host(host.strip('[]')):
            raise ValueError('unknown policy host')
    return hosts, before.st_mtime


class Certs:
    def __init__(self, ctl, *, clock=time.monotonic, wall=time.time, window_reader=None):
        self.ctl, self.clock, self.wall = ctl, clock, wall
        self.instance = getattr(getattr(ctl, 'config', None), 'instance', instances.MAIN)
        #: target -> {host, sha256, error, loader, private}: the tabs that show a certificate interstitial now.
        self.tabs: dict = {}
        self.pending: dict = {}                # HTTPS error documents not yet classified, never UI certificate cards
        self.documents: dict = {}              # target -> current main loader, including ordinary documents
        self.lock = asyncio.Lock()             # one flow (one policy window) at a time
        self.busy: set = set()                 # tabs a flow works on now
        self.paused: dict = {}                 # (target, host, sha256) -> when an automatic flow did not proceed
        self.closed = collections.deque(maxlen=KEPT)
        self.notices: dict = {}                # session id -> [guard closures not told yet]
        self.scanning = True                  # no agent input before the reconnect's certificate scan
        self.scan_token = None                # only this connection/scan may release its hold
        self.scan_attempts = 0
        self.scan_error = None
        self.scan_exhausted = False
        self.window_active = False            # includes the open/close requests before their answers
        self.hold_until = 0.0                  # monotonic: survives navigation, tab close and engine reconnect
        self.fence_ready = not self.instance.cert_window  # only an instance with a window needs broker reconciliation
        self.fence_error = None
        self.window_reader = window_reader or getattr(getattr(ctl, 'config', None), 'cert_window_reader', None) or read_window
        self.recovering = self.instance.cert_window  # a restart must account for this instance's prior window
        self.recovery_state = 'unread' if self.instance.cert_window else 'not_on_this_instance'
        self.closed_observed_until = None      # safe CLOSED with unknown age: one monotonic allowance, not per read
        self.closed_observed_mtime = None      # a newly written close needs its own allowance

    def require_window(self):
        """Gate acceptance before any tab, account or broker lookup, also for the owner's facade entry point."""
        if not self.instance.cert_window:
            raise Refused('not_on_this_instance', 'Certificate exceptions are not available on ' + self.instance.title + '.')

    async def window_call(self, state, on_behalf='controller', **fields):
        self.require_window()
        result = await self.ctl.broker.call({'operation': 'pm.cert_window', 'state': state, **fields}, on_behalf=on_behalf)
        if not isinstance(result, dict) or result.get('state') != state or (state == 'prepare' and (
                not isinstance(result.get('permit'), str) or re.fullmatch(r'[0-9a-f]{32}', result['permit']) is None)):
            raise s.Coded('unknown_outcome')
        return result

    async def reconcile_window(self):
        # The same lock covers the entire apply flow. A reset receipt from an earlier scan cannot mark a later
        # unknown/cancelled flow ready; no reconciliation acknowledgement can overlap that flow.
        async with self.lock:
            return await self._reconcile_window()

    async def _reconcile_window(self):
        """Startup and recovery barrier: the broker invalidates every prior permit and closes policy under the
        write lock before acknowledging. A late old request can no longer open. Uncertainty stays fail closed."""
        if not self.instance.cert_window or self.fence_ready:
            return True
        self.fence_error = 'pending'
        try:
            await self.window_call('reset')
        except s.Coded as e:
            self.fence_error = e.code
            return False
        # Read AFTER the barrier, even if an earlier status read saw an old CLOSED file. The ordinary safe
        # policy read supplies the reload allowance; unknown/unsafe state still cannot admit input.
        self.recovering = True
        self.recover_window()
        self.fence_ready = True
        self.fence_error = None
        return True

    def recover_window(self):
        if not self.instance.cert_window or not self.recovering:
            return
        try:
            hosts, modified = self.window_reader()
            age = self.wall() - modified
        except (OSError, ValueError, TypeError):
            self.recovery_state = 'unknown'
            self.closed_observed_until = None
            return                             # missing, unreadable, malformed or unsafe: keep admission closed
        allowance = om_pm_api.CERT_WINDOW_S + 1 + POLICY_RELOAD_MARGIN
        if hosts:
            self.closed_observed_until = None
            self.recovery_state = 'open'
        elif not math.isfinite(age) or age < -5:
            # The validated file proves CLOSED, but a wall clock correction prevents dating it. Observe once:
            # even the entire window lifetime, guard tick and reload lag will have elapsed after this allowance.
            observed_mtime = modified if math.isfinite(modified) else None
            if self.closed_observed_until is None or observed_mtime != self.closed_observed_mtime:
                self.closed_observed_mtime = observed_mtime
                self.closed_observed_until = self.clock() + allowance
                self.hold_until = max(self.hold_until, self.closed_observed_until)
            self.recovery_state = 'closed_clock_anomaly'
            self.recovering = self.clock() < self.closed_observed_until
            return
        else:
            self.recovery_state = 'closed'
        if not math.isfinite(age) or age < -5:
            return                             # an OPEN file cannot recover on a clock anomaly
        remaining = max(0.0, allowance - age)
        if remaining > 0:
            self.hold_until = max(self.hold_until, self.clock() + remaining)
        # An open file stays held even beyond its deadline until the root guard's close is actually observed.
        self.recovering = bool(hosts)

    # ---------- what the engine reports ----------

    def event(self, params: dict):
        """event.certificate: a certificate interstitial on a tab's main frame, or a document that loaded although its
        certificate has an error."""
        if not isinstance(params, dict):
            return
        state, target, host = params.get('state'), params.get('target_id'), params.get('host')
        loader = params.get('loader_id')
        if state in ('none', 'interstitial') and isinstance(target, str):
            if not isinstance(loader, str) or not loader or (target in self.documents and self.documents[target] != loader):
                return
            if state == 'none':
                for entries in (self.pending, self.tabs):
                    if entries.get(target, {}).get('loader') == loader:
                        entries.pop(target, None)
                return
        if not isinstance(host, str) or not host:
            return
        if state == 'interstitial' and isinstance(target, str):
            sha = params.get('leaf_sha256')
            error = params.get('error')
            info = {'host': host, 'sha256': sha if isinstance(sha, str) and SHA256.fullmatch(sha) else None,
                    'error': error if isinstance(error, str) and NET_ERROR.fullmatch(error) else None,
                    'loader': params.get('loader_id') if isinstance(params.get('loader_id'), str) else None,
                    'private': om_pm_api.private_host(host)}
            self.tabs[target] = info
            self.pending.pop(target, None)
            self.ctl.control.events.add('certificate', {'change': 'interstitial', 'target': target, 'host': host,
                                                        'private': info['private']})
            if self.instance.cert_window and info['private'] and info['sha256']:
                self.ctl.spawn_task(self.auto(target, dict(info)))
        elif state == 'loaded':
            self.ctl.spawn_task(self.guard(params))

    def navigated(self, target, url, unreachable_url=None, loader=None):
        """A tab that leaves its error page shows no interstitial any more (its own reload stays on one)."""
        self.documents[target] = loader
        self.pending.pop(target, None)
        self.tabs.pop(target, None)
        if str(url or '').startswith('chrome-error://'):
            try:
                parsed = urllib.parse.urlsplit(unreachable_url or '')
                host = parsed.hostname if parsed.scheme == 'https' else None
            except ValueError:
                host = None
            if host:
                # Synchronous pending warning: do not wait for Security.enable and the leaf lookup (B1).
                self.pending[target] = {'host': host, 'sha256': None, 'error': None, 'loader': loader,
                                     'private': om_pm_api.private_host(host)}

    def gone(self, target):
        self.tabs.pop(target, None)
        self.pending.pop(target, None)
        self.documents.pop(target, None)

    def reset(self):
        self.tabs.clear()
        self.pending.clear()
        self.documents.clear()
        self.begin_scan(None)

    def begin_scan(self, generation):
        self.scan_token = (generation, object())
        self.scanning = True
        self.scan_attempts = 0
        self.scan_error = None
        self.scan_exhausted = False
        return self.scan_token

    def blocked(self) -> bool:
        """Agents' backstop: pending warnings, a reconnect scan, and the full policy window plus reload lag."""
        self.recover_window()
        return bool(self.tabs or self.pending) or self.scanning or self.recovering or self.window_active \
            or not self.fence_ready or self.clock() < self.hold_until

    def showing(self) -> list:
        """Confirmed warnings and unclassified HTTPS error documents that hold agent input."""
        return sorted(self.tabs.keys() | self.pending.keys())

    def status(self) -> dict:
        self.recover_window()
        now = self.clock()
        return {'interstitials': [{'target': t, 'host': v['host'], 'private': v['private'], 'error': v['error']}
                                  for t, v in sorted(self.tabs.items())],
                'guard_closed': list(self.closed), 'scanning': self.scanning, 'scan_attempts': self.scan_attempts,
                'scan_error': self.scan_error, 'scan_exhausted': self.scan_exhausted,
                'recovering': self.recovering, 'recovery_state': self.recovery_state,
                'window_active': self.window_active, 'unresolved_open': not self.fence_ready,
                'unresolved_open_remaining_s': None if not self.fence_ready else 0,
                'fence_ready': self.fence_ready, 'fence_error': self.fence_error,
                'hold_remaining_s': max(0, math.ceil(self.hold_until - now))}

    async def rescan(self, token=None):
        """After an engine connection: interstitials and existing documents in every frame (B4). The engine verifies
        what it can from Chromium; a private HTTPS document it cannot verify stays ineligible until reload."""
        if token is None:
            token = self.begin_scan(self.ctl.engine.generation)
        if token != self.scan_token:
            return
        await self.reconcile_window()
        if token != self.scan_token:
            return
        self.recover_window()
        while self.scan_attempts < SCAN_ATTEMPTS:
            if token != self.scan_token:
                return
            self.scan_attempts += 1
            try:
                status = await self.ctl.engine.call('engine.status', {}, timeout=LOOK_TIMEOUT)
                if not isinstance(status, dict) or not isinstance(status.get('targets'), list):
                    raise EngineUnavailable('invalid status')
            except (EngineError, EngineUnavailable, TimeoutError) as e:
                if token != self.scan_token:
                    return
                self.scan_error = ('engine_timeout' if isinstance(e, TimeoutError) else
                                   e.reason if isinstance(e, EngineError) else 'engine_unavailable')
                if self.scan_attempts == SCAN_ATTEMPTS:
                    self.scan_exhausted = True
                    self.ctl.log('<4>om-browser-controller: certificate reconnect scan exhausted after '
                                 + str(SCAN_ATTEMPTS) + ' attempts (' + self.scan_error
                                 + '); agent input stays held until a new engine connection is scanned.')
                    return
                await asyncio.sleep(SCAN_RETRY_WAIT)
                continue
            break
        else:
            return                             # exhausted token: only a new connection gets a new retry budget
        if token != self.scan_token:
            return
        self.scan_error = None
        for t in (status.get('targets') or [])[:64]:
            target = t.get('target_id') if isinstance(t, dict) else None
            if not isinstance(target, str):
                continue
            try:
                result = await self.ctl.engine.call('page.certificate_documents', {'target_id': target}, timeout=LOOK_TIMEOUT)
                if token != self.scan_token:
                    return
                for doc in (result.get('documents') or []) if isinstance(result, dict) else []:
                    if isinstance(doc, dict) and doc.get('certificate_error') is True:
                        self.event({**doc, 'state': 'loaded'})
            except (EngineError, EngineUnavailable, TimeoutError):
                pass
            try:
                now = await self.look(target)
            except Refused:
                continue
            if token != self.scan_token:
                return
            if now.get('interstitial'):
                self.event({'state': 'interstitial', 'target_id': target, 'host': now.get('host'),
                            'leaf_sha256': now.get('leaf_sha256'), 'error': now.get('error'),
                            'loader_id': now.get('loader_id')})
            elif now.get('document_verified') is True:
                self.event({'state': 'none', 'target_id': target, 'loader_id': now.get('loader_id')})
        if token == self.scan_token:
            self.scanning = False

    # ---------- the ledger ----------

    async def check(self, host, sha256, on_behalf: str, label=None) -> bool:
        """pm.cert_check: whether an account of either partition holds an exception for exactly this host and leaf.
        Anything but a clear yes is no."""
        if not isinstance(sha256, str) or not SHA256.fullmatch(sha256) or not om_pm_api.private_host(host):
            return False
        request = {'operation': 'pm.cert_check', 'host': host, 'sha256': sha256}
        if label:
            request['label'] = label
        try:
            result = await self.ctl.broker.call(request, on_behalf=on_behalf)
        except s.Coded:
            return False
        return isinstance(result, dict) and result.get('accepted') is True

    async def for_fill(self, field: dict, on_behalf: str) -> dict:
        """Fresh authorization for this field's document, never the background guard's eventual answer (B3/B4).
        The expectation travels with its frame/loader to the engine's last fill check. No positive result is cached."""
        origin = field.get('origin')
        if not isinstance(origin, str) or not origin.startswith('https://'):
            return {}
        try:
            host = om_pm_api.origin_host(origin)
        except (TypeError, ValueError):
            host = None
        error, state, leaf = field.get('certificate_error'), field.get('certificate_state'), field.get('leaf_sha256')
        if error is not True:
            if om_pm_api.private_host(host) and (error is not False or state == 'unknown'):
                raise Refused('certificate_unknown', 'OS did not verify this private HTTPS document (it may have loaded '
                              'before the engine attached). Load the login page again; nothing was filled.')
            return {}
        if state == 'pending':
            raise Refused('certificate_pending', 'The certificate lookup for this document is still running. Wait for '
                          'it to finish and look again; nothing was filled.')
        if not isinstance(leaf, str) or not SHA256.fullmatch(leaf) or not await self.check(host, leaf, on_behalf, FILL_LABEL):
            raise Refused('certificate_unaccepted', 'This document has a certificate error without a current accepted '
                          'host and leaf. Nothing was filled. Tell the owner; use browser_cert_accept on a private '
                          'host warning only when the owner wants that certificate.')
        return {'certificate': {'host': host, 'sha256': leaf}}

    async def accounts(self, host: str, on_behalf: str) -> tuple:
        """The accounts (both partitions) whose origins hold `host`, as pm.accounts gives them, and the partitions that
        could not be read."""
        found, failed = [], []
        for alias in ALIASES:
            try:
                result = await self.ctl.broker.call({'operation': 'pm.accounts', 'alias': alias}, on_behalf=on_behalf)
            except s.Coded as e:
                if e.code != 'not_bound':
                    failed.append(e.code)
                continue
            for row in result.get('accounts') or []:
                if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                    continue
                hosts = set()
                for origin in row.get('origins') or ():
                    try:
                        hosts.add(om_pm_api.origin_host(origin))
                    except Exception:
                        continue
                if host in hosts:
                    found.append({'alias': alias, 'id': row['id'], 'path': str(row.get('path') or ''),
                                  'label': str(row.get('label') or ''), 'username': row.get('username') or ''})
        return found[:MAX_CANDIDATES], failed

    # ---------- the engine ----------

    async def look(self, target) -> dict:
        """page.certificate: what the tab's main frame shows of its certificate, as the engine reads it from Chromium."""
        try:
            got = await self.ctl.engine.call('page.certificate', {'target_id': target}, timeout=LOOK_TIMEOUT)
        except EngineError as e:
            if e.reason in ('target_gone', 'not_a_page'):
                raise Refused('tab_gone', 'The tab is gone (or is not a page).') from None
            raise Refused('engine_failed', 'The browser engine could not read the tab (' + e.reason + ').') from None
        except (EngineUnavailable, TimeoutError):
            raise Refused('engine_unavailable', 'The browser engine did not answer.') from None
        return got if isinstance(got, dict) else {}

    async def _engine(self, method: str, params: dict, timeout: float = LOOK_TIMEOUT):
        return await self.ctl.engine.call(method, params, timeout=timeout)

    # ---------- the flow ----------

    async def apply(self, target: str, host: str, sha256: str, *, on_behalf: str, label=None, expect=None,
                    session=None) -> dict:
        """The flow for one tab: {proceeded, why}. With `expect` (an automatic run), only while the tab still shows
        that interstitial once the flow's turn comes."""
        self.require_window()
        arrival = self.ctl.control.epoch
        async with self.lock:
            if expect is not None:
                now = self.tabs.get(target)
                if not now or now.get('host') != host or now.get('sha256') != sha256:
                    return {'proceeded': False, 'why': 'not_interstitial'}
            self.busy.add(target)
            # Close admission first. Every opener (automatic, owner and agent) then drains input under the same
            # lock before it can ask the broker for a window. Desktop typing stops at its next bounded chunk.
            self.window_active = True
            try:
                async with self.ctl.control.lock:
                    if session is not None:
                        if self.ctl.control.epoch != arrival:
                            raise Refused('dropped', 'Control changed while the certificate flow waited; nothing proceeded.')
                        self.ctl.control.check(session, mutating=True)
                    result = await self._apply(target, host, sha256, on_behalf, label)
            finally:
                self.window_active = False
                self.busy.discard(target)
        self.ctl.journal(op='certificate.apply', principal=on_behalf, outcome='proceeded' if result['proceeded']
                         else 'not_proceeded', detail=result['why'], origin=None)
        self.ctl.control.events.add('certificate', {'change': 'applied' if result['proceeded'] else 'not_applied',
                                                    'target': target, 'host': host, 'why': result['why'],
                                                    **({'message': result['message']} if 'message' in result else {})})
        return result

    async def _apply(self, target, host, sha256, on_behalf, label) -> dict:
        self.require_window()
        if not await self._reconcile_window():
            return {'proceeded': False, 'why': 'window_' + self.fence_error}
        if not await self.check(host, sha256, on_behalf, label):
            return {'proceeded': False, 'why': 'not_accepted'}
        window = {'host': host, 'sha256': sha256, **({'label': label} if label else {})}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + om_pm_api.CERT_WINDOW_S - WINDOW_MARGIN
        previous_hold = self.hold_until
        permit = None
        # Closing admission precedes the first request. Cancellation cannot cancel a broker thread, so cleanup
        # retires the permit, or resets all permits when prepare's answer was lost. Neither relies on queue time.
        self.fence_ready = False
        self.fence_error = 'pending'
        try:
            try:
                permit = (await self.window_call('prepare', on_behalf, **window))['permit']
                await self.window_call('open', on_behalf, permit=permit, **window)
            except s.Coded as e:
                if e.code in ADDRESS_REFUSALS:
                    return {'proceeded': False, 'why': e.code, 'message': ADDRESS_REFUSALS[e.code]}
                return {'proceeded': False, 'why': 'window_' + e.code}
            await asyncio.sleep(POLICY_WAIT)
            while True:
                try:
                    await self._engine('cdp.send', {'target': target, 'method': 'Page.reload', 'params': {}})
                    await asyncio.sleep(RELOAD_WAIT)
                    now = await self.look(target)
                except Refused as r:
                    return {'proceeded': False, 'why': r.code}
                except EngineError as e:
                    return {'proceeded': False, 'why': e.reason}
                except (EngineUnavailable, TimeoutError):
                    return {'proceeded': False, 'why': 'engine_unavailable'}
                if not now.get('interstitial'):
                    return {'proceeded': False, 'why': 'not_interstitial'}
                if now.get('host') != host or now.get('leaf_sha256') != sha256:
                    return {'proceeded': False, 'why': 'certificate_changed'}
                if now.get('overridable') is True:
                    break
                if loop.time() >= deadline:
                    return {'proceeded': False, 'why': 'window_timeout'}
            try:
                # The engine reads the chain again on this same tab and proceeds only for this host and leaf.
                await self._engine('page.cert_proceed', {'target_id': target, 'host': host, 'sha256': sha256})
            except EngineError as e:
                return {'proceeded': False, 'why': e.reason}
            except (EngineUnavailable, TimeoutError):
                return {'proceeded': False, 'why': 'engine_unavailable'}
            return {'proceeded': True, 'why': 'proceeded'}
        finally:
            # Retirement is durable before the close write, including close-before-open. An unknown or cancelled
            # close leaves the independent fence barrier engaged indefinitely, even after expiry/reload timers.
            self.hold_until = max(previous_hold, self.clock() + om_pm_api.CERT_WINDOW_S + 1 + POLICY_RELOAD_MARGIN)
            try:
                if permit is None:
                    await self.window_call('reset', on_behalf)
                else:
                    await self.window_call('close', on_behalf, permit=permit, **window)
                self.fence_ready = True
                self.fence_error = None
                self.hold_until = max(previous_hold, self.clock() + POLICY_RELOAD_MARGIN)
            except s.Coded as e:
                self.fence_ready = False
                self.fence_error = e.code
                self.ctl.log('<4>om-browser-controller: the certificate window could not be closed (' + e.code
                             + '); agent input stays held until broker reconciliation succeeds.')

    async def auto(self, target: str, info: dict):
        """A certificate interstitial whose host and leaf the ledger holds: the flow again, by itself (Chromium's
        decision lapsed after about 7 days, or the owner cleared it)."""
        if not self.instance.cert_window:
            return
        host, sha256 = info['host'], info['sha256']
        key = (target, host, sha256)
        if target in self.busy or self.clock() - self.paused.get(key, float('-inf')) < AUTO_PAUSE:
            return
        if not await self.check(host, sha256, 'controller', LEDGER_LABEL):
            return
        try:
            result = await self.apply(target, host, sha256, on_behalf='controller', label=LEDGER_LABEL, expect=info)
        except Exception as e:              # a bug: logged, never raised into the event loop
            self.ctl.log('<3>om-browser-controller: the certificate flow failed (' + type(e).__name__ + ')')
            result = {'proceeded': False}
        if not result.get('proceeded'):
            self.paused[key] = self.clock()

    # ---------- the guard ----------

    async def guard(self, params: dict):
        """An error document needs a private connected address and a host/leaf in the ledger; otherwise close the tab.
        Neither a private suffix nor an earlier acceptance stands in for the actual connection (B5)."""
        target, host, sha256 = params.get('target_id'), params.get('host'), params.get('leaf_sha256')
        address = params.get('remote_address')
        if isinstance(address, str) and address.startswith('[') and address.endswith(']'):
            address = address[1:-1]
        if not om_pm_api.private_host(host):
            why = 'public_host'
        elif not isinstance(address, str) or not address:
            why = 'address_unknown'
        elif not om_pm_api.private_address(address):
            why = 'address_public'
        elif not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
            why = 'certificate_unknown'
        elif await self.check(host, sha256, 'controller', GUARD_LABEL):
            return
        else:
            why = 'not_in_ledger'
        closed = False
        if isinstance(target, str):
            try:
                await self._engine('cdp.send', {'target': 'browser', 'method': 'Target.closeTarget',
                                                'params': {'targetId': target}})
                closed = True
            except (EngineError, EngineUnavailable, TimeoutError):
                closed = False
        entry = {'target': target, 'host': host, 'frame': 'main' if params.get('main_frame') is True else 'subframe',
                 'why': why, 'closed': closed, 'at': iso(self.wall())}
        self.closed.append(entry)
        self.gone(target)
        self.ctl.control.events.add('certificate', {'change': 'closed' if closed else 'not_closed', 'target': target,
                                                    'host': host, 'why': why})
        self.ctl.journal(op='certificate.guard', outcome='closed' if closed else 'failed', detail=why, origin=None)
        if not closed:
            self.ctl.log('<3>om-browser-controller: a tab that loaded a page with a certificate error OS does not '
                         'accept (' + why + ') could not be closed.')
        lease = self.ctl.control.lease
        if lease is not None and lease.session.principal.kind in AGENTS:
            notes = self.notices.setdefault(lease.session.id, [])
            notes.append(entry)
            del notes[:-KEPT]

    def take_notice(self, session):
        """The guard's closures an agent was not told yet: a refusal on its next call (once)."""
        notes = self.notices.pop(session.id, None)
        if notes:
            raise Refused('certificate_guard', 'OS closed ' + str(len(notes)) + ' tab(s) that loaded a page with a '
                          'certificate error the Password Manager does not accept (a revoked exception, a public host, '
                          'or a decision made outside OS): nothing was filled or written there. Tell the owner; accept '
                          'a private host\'s certificate with browser_cert_accept only when the owner wants it.',
                          closed=[{k: n[k] for k in ('target', 'host', 'why', 'closed')} for n in notes])

    # ---------- browser_cert_accept ----------

    async def tool(self, session, args: dict) -> dict:
        """browser_cert_accept {tab, account?, task_label?}: accept the certificate the tab's interstitial shows for a
        private host, for the account whose origins hold the host, then apply it. Never a value."""
        self.require_window()
        if set(args) - {'tab', 'account', 'task_label'}:
            raise Refused('invalid', 'browser_cert_accept takes tab, and optionally account and task_label.')
        tab, ref = args.get('tab'), args.get('account')
        if not isinstance(tab, str) or not 1 <= len(tab) <= 64:
            raise Refused('invalid', 'tab is the tab\'s target id (browser_status lists the tabs).')
        if ref is not None and not (isinstance(ref, str) and (UUID.fullmatch(ref) or PATH.fullmatch(ref))):
            raise Refused('invalid', 'account is an account id (a UUID) or path (/category/service/account/).')
        if session.principal.kind not in AGENTS:
            raise Refused('not_allowed', 'This context does not drive the browser.')
        kind = session.principal.kind
        self.ctl.control.check(session, mutating=True)
        now = await self.look(tab)
        host, sha256 = now.get('host'), now.get('leaf_sha256')
        if not now.get('interstitial') or not isinstance(host, str):
            raise Refused('no_certificate_interstitial', 'The tab shows no certificate warning; nothing was accepted.')
        if not om_pm_api.private_host(host):
            raise Refused('public_host', 'OS accepts a certificate exception only for a private host (an address in '
                          '10/8, 172.16/12, 192.168/16, 169.254/16, fd00::/8, fe80::/10, or a .local, .lan or .home.arpa '
                          'name): ' + host + ' is public. Nothing was accepted; a public site needs a valid certificate.',
                          host=host)
        if not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
            raise Refused('certificate_unknown', 'Chromium reported no certificate for this warning; nothing was '
                          'accepted. Load the page again and retry once.')
        found, failed = await self.accounts(host, kind)
        if ref is not None:
            found = [a for a in found if ref in (a['id'], a['path'])]
        if failed:
            raise Refused('unavailable', 'The Password Manager could not be read (' + failed[0] + '); nothing was '
                          'accepted.')
        if not found:
            raise Refused('no_account', 'No Password Manager account has an origin on ' + host + '. Add the account '
                          'first (omctl secrets account add ... --origin https://' + bracketed(host)
                          + '), then accept its certificate. Nothing was accepted.', host=host)
        if len(found) > 1:
            raise Refused('ambiguous_account', 'Several accounts have an origin on ' + host + ': name one with account. '
                          'Nothing was accepted.', candidates=[{k: a[k] for k in ('id', 'label', 'username', 'path')}
                                                              for a in found])
        account = found[0]
        label = audit_label(args.get('task_label') or session.label)
        request = {'operation': 'pm.cert', 'alias': account['alias'], 'account': account['id'], 'action': 'accept',
                   'host': host, 'sha256': sha256, **({'error': now['error']} if isinstance(now.get('error'), str)
                                                     and NET_ERROR.fullmatch(now['error']) else {}),
                   **({'label': label} if label else {})}
        try:
            await self.ctl.broker.call(request, on_behalf=kind)
            accepted = 'added'
        except s.Coded as e:
            if e.code != 'exists':
                raise Refused(e.code, ADDRESS_REFUSALS.get(e.code,
                              'The Password Manager did not record the exception (' + e.code + ').')) from None
            accepted = 'exists'

        # The flow reloads and proceeds on that one tab: serialized with agents' input, and only while this agent may
        # still act (the owner's takeover or stop always wins, as for every input).
        # apply owns both locks in a fixed order for every caller; taking control.lock here too would deadlock.
        result = await self.apply(tab, host, sha256, on_behalf=kind, label=label, session=session)
        try:
            shown = not (await self.look(tab)).get('interstitial')
        except Refused:
            shown = False
        return {'host': host, 'sha256': sha256, 'error': now.get('error'),
                'account': {k: account[k] for k in ('alias', 'id', 'label', 'path')}, 'accepted': accepted,
                'proceeded': result['proceeded'], 'why': result['why'], 'page_shown': shown,
                **({'message': result['message']} if 'message' in result else {}),
                'note': 'The exception is the account\'s: it trusts whichever device presents this certificate on '
                        + host + ', on every port and scheme. A changed certificate needs a new acceptance.'}


def bracketed(host: str) -> str:
    """A host as an origin names it (an IPv6 literal in brackets)."""
    return '[' + host + ']' if ':' in host else host
