"""The Password Manager extension's requests, from its native-messaging host (#137 B3a/B3b), and the save offers
they make, which the owner saves or dismisses in the private viewer's Password Manager panel.

kit/browser/extension/PROTOCOL.md is the contract. The host (principal native_host: the browser's own cgroup)
sends one request per connection; the controller answers it here:

    native.hello         {extension_version}                     -> controller_version, owner_has_control, epoch
    native.save_offer    {frame_origin, username, password,
                          form_signature}                         -> offer_id, expires_in (owner control)
    native.login_result  {offer_id, outcome, signal}             -> (nothing)
    native.dismiss       {offer_id}                              -> (nothing)

No answer carries a password, a username from the vault or an account. The extension does
read a password a page submits, in that frame's content script, and passes it to its own worker, which offers it
here; code running as the extension would therefore see every password submitted in any http(s) frame. So the
extension has no page, and OM Browser's policy blocks its chrome-extension:// pages and the service-worker list:
DevTools, which stays (the owner's decision), cannot run code in its worker, though DevTools on an ordinary page still
reaches the extension's content script there (docs/site/BROWSER.md, Limits). An offer is saved only by the owner, in the
viewer's panel (owner_offers, owner_confirm), never through the extension. The owner fills a login from that panel
too, through the controller and the engine (fill.py).

Owner control is a control mode in which no agent can send input and the viewer forwards the owner's
(control.OWNER_INPUT_MODES): `owner` (Take control) and `stopped` (Stop agents), with no resume under way
(Control.owner_input). A save offer carries a password the owner typed into a page; it is taken only under owner
control, and only within the control epoch it was admitted in: after every await, the epoch must be the same and
the mode still one of those, or nothing is kept (`agent_in_control`); a resume, a takeover, a stop or an engine
reconnect each advance the epoch.

Every save offer first asks the engine which extension holds the CE id: it must be enabled and loaded from the
installed folder (files.CE_EXTENSION), otherwise nothing is taken.

Values (a password offered) live only in the request that carries them and in the offer's memory: never on disk,
in a log, the journal, an event or status. A password the owner's
viewer fill just put into a page (fill.py) is the vault's own: its offer is taken and answered exactly like any other
(an answer that differed would tell code running as the extension whether a guess is the vault's password), but it
keeps no password and the panel never lists it.

An offer holds its password in memory for at most OFFER_TTL seconds, MAX_OFFERS at a time; an offer being saved is
kept, past its time and past MAX_OFFERS, until its save settles (a new offer then pushes out the oldest other one, and
is refused when every offer is being saved), so what the save leaves stays in the panel. Only a login reported as
`success` may be saved; `failure` and `unknown` drop the password at once. An offer from a plain http origin that is
not a private host (R12: ce_pm_api.checked_origin) is refused: it is no fill origin, and
nothing keeps its password.

The owner saves from the panel (PES #149 R4, R18), on behalf of owner_ui, with one write through the vault broker
(pm.write: its lock, readback and journal):
- **Update** adds the offered password to the account's history (add_entry): the Default never changes. It names the
  account and the revision the panel showed (`password_version`, the account's revision: an account changed since is
  a `conflict`, and nothing is written). A password the history already holds is `unchanged`.
- **Save as Default** (`default: true`, the owner's explicit choice; only the panel sends it, never the extension) adds
  it as the Default (add_entry with as_default); one the history already holds becomes the Default with set PASSWORD,
  which finds it there.
- A new account is created with the password as its first entry, which is its Default (add_account with value_b64:
  creating an account with its first password is no Default change). It goes where ce_pm_api.suggested_path puts it
  unless the owner changes the path; an http://localhost or http://127.0.0.1 login goes to the dev partition, every
  other one (a private-network http origin included) to prod.
Any answer that reached the broker but the ones below consumes the offer's password, so one offer is saved at most
once:
- saved: the offer goes;
- the vault wrote nothing: it could not be reached (`unavailable`), the account changed since the panel looked
  (`conflict`), the new account's folder exists (`exists`), or the account has an earlier write whose outcome is
  unknown (`unresolved_unknown`): the offer stays as it was, password and expiry included, so the owner can save
  again before it expires;
- refused, or an outcome the broker could not confirm: the password is dropped and never written again; the
  offer stays in the panel and in status, without a value, for the owner to see (the site may already use the new
  password).
Status lists open and partial offers without their values or usernames; the panel shows the owner the usernames.
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import re
import secrets
import time
import unicodedata

import ce_password_manager as pm
import ce_pm_api
import ce_secrets as s

from . import VERSION, files
from .control import iso
from .engine import EngineError, EngineUnavailable
from .login import ALIASES, DEV_ALIAS

OFFER_TTL = 300
#: A saved-but-partial offer (the site changed, the vault did not, or not certainly) waits this long for the owner.
PARTIAL_TTL = 3600
MAX_OFFERS = 16
#: How long the engine has to say which extension holds the CE id.
EXT_LIST_TIMEOUT = 5
#: The accounts' metadata (pm.tree) is reused for this long.
TREE_TTL = 30
CODES = ('agent_in_control', 'origin_mismatch', 'unknown_account', 'no_offer', 'expired', 'conflict', 'exists',
         'unresolved_unknown', 'unavailable', 'refused')
#: Vault answers after which nothing was written: the offer keeps its password for another save.
NOTHING_WRITTEN = {'unavailable': 'the vault could not be reached', 'conflict': 'the account changed since the '
                   'panel showed it', 'exists': 'an account already has that folder',
                   'unresolved_unknown': 'an earlier write to that account has an unknown outcome: check it in the '
                   'Password Manager'}
ORIGIN = re.compile(r'https?://(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?\Z')
#: The panel's actions are the owner's own: every vault request of the native side is made on behalf of owner_ui.
PRINCIPAL = ce_pm_api.OWNER_UI
#: The audit label of the writes that save an offer: the broker records the entry's source as browser_save (R2).
SAVE_LABEL = 'browser_save'
ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
VERSION_RE = re.compile(r'[0-9]{1,9}(?:\.[0-9]{1,9}){0,3}\Z')
SIGNATURE = re.compile(r'[A-Za-z0-9:_-]{1,64}\Z')
SIGNAL = re.compile(r'[a-z_]{1,32}\Z')
#: A new account's label and username: what the vault stores in ACCOUNT (checked here, so the vault never refuses
#: them and consumes the offer's password).
LABEL_MAX = pm.TEXT_LIMITS['label']
USERNAME_MAX = pm.TEXT_LIMITS['username']
#: Exactly these request fields per op (besides v and op).
FIELDS = {
    'native.hello': {'extension_version'},
    'native.save_offer': {'frame_origin', 'username', 'password', 'form_signature'},
    'native.login_result': {'offer_id', 'outcome', 'signal'},
    'native.dismiss': {'offer_id'},
}
OWNER_CONTROL = frozenset({'native.save_offer'})
#: How many of the owner's recent viewer fills an offer is compared with (fill.py), each for OFFER_TTL seconds.
RECENT_FILLS = 32


class NativeRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code if code in CODES else 'refused'


class Offer:
    """A password the owner typed into a login form, waiting for the login's outcome and the owner's save."""

    def __init__(self, frame_origin: str, username: str, password: str, form_signature: str, now: float):
        self.id = secrets.token_urlsafe(16)               # 128 bits, [A-Za-z0-9_-]
        self.frame_origin, self.username, self.password = frame_origin, username, password
        self.form_signature = form_signature
        self.created, self.expires = now, now + OFFER_TTL
        self.outcome: str | None = None
        self.signal: str | None = None
        self.state = 'open'           # open | saving | not_saved | unknown
        self.note: str | None = None

    def forget(self):
        self.password = None

    def describe(self, now: float) -> dict:
        return {'offer_id': self.id, 'frame_origin': self.frame_origin, 'state': self.state, 'login': self.outcome,
                'since': iso(self.created), 'expires_in_s': max(0, round(self.expires - now)),
                **({'note': self.note} if self.note else {})}


def _text(value, limit) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= limit
            and not any(unicodedata.category(c) in ('Cc', 'Cs') for c in value))


def _origin(value) -> str:
    if not isinstance(value, str) or len(value) > 300 or not ORIGIN.fullmatch(value):
        raise NativeRefused('refused', 'An origin is scheme://host[:port], lowercase, http or https.')
    return value


def alias_for(frame_origin: str) -> str:
    """The partition a login's account belongs to: the dev partition for http://localhost and http://127.0.0.1 (the 4.4
    forms), prod for everything else, a private-network http origin included (R12)."""
    scheme, _, rest = frame_origin.partition('://')
    host = rest.rsplit(':', 1)[0] if not rest.startswith('[') else None
    return DEV_ALIAS if scheme == 'http' and host in ce_pm_api.DEV_LOCAL_HOSTS else ALIASES[0]


def fill_origin(frame_origin: str) -> bool:
    """Whether an account may fill on this origin (ce_pm_api.checked_origin in its partition): https, plain http only
    for a private host (or the dev partition's localhost forms)."""
    try:
        ce_pm_api.checked_origin(frame_origin, 'dev' if alias_for(frame_origin) == DEV_ALIAS else 'prod')
    except ValueError:
        return False
    return True


def suggested(frame_origin: str, username: str, taken=()) -> dict:
    """Where a new account goes unless the owner changes it: ce_pm_api.suggested_path (/web/<host>/<username>/, -2,
    -3, ... when that path is taken in its partition), labelled `host (username)`."""
    host = frame_origin.split('://', 1)[1]
    label = (host[4:] if host.startswith('www.') else host) + (' (' + username + ')' if username else '')
    return {'path': ce_pm_api.suggested_path(frame_origin, username, taken), 'label': label[:LABEL_MAX].strip()}


class Native:
    def __init__(self, ctl, *, wall=time.time):
        self.ctl, self.wall = ctl, wall
        self.offers: collections.OrderedDict = collections.OrderedDict()
        self._tree: dict = {}          # alias -> (fetched, [records])
        # The owner's recent viewer fills (fill.py): (frame origin, keyed digest of the password, until). An offer of
        # one of them is the vault's own password coming back, not something to save. The key never leaves memory.
        self._key = secrets.token_bytes(32)
        self._fills: collections.deque = collections.deque(maxlen=RECENT_FILLS)

    # ---------- dispatch ----------

    async def handle(self, session, request: dict) -> dict:
        op = request.get('op')
        # The control epoch this request is admitted in: what it does under owner control holds only while that lasts.
        epoch = self.ctl.control.epoch
        try:
            if op not in FIELDS:
                raise NativeRefused('refused', 'Not an operation of the OS extension.')
            want = FIELDS[op]
            if set(request) - {'v', 'op'} != want:
                raise NativeRefused('refused', op + ' takes exactly ' + ', '.join(sorted(want)) + '.')
            if op in OWNER_CONTROL:
                if not self.owner_has_control():
                    raise NativeRefused('agent_in_control', 'Take control of OM Browser in the viewer first: while an '
                                        'agent may act, the extension offers nothing.')
                await self._installed()
                self._hold(epoch)
            result = await getattr(self, '_' + op.split('.', 1)[1])(request, epoch)
        except NativeRefused as r:
            self.ctl.journal(op=op if isinstance(op, str) and op in FIELDS else 'native', principal='native_host',
                             session=session.id, outcome='refused:' + r.code)
            return {'v': 1, 'ok': False, 'code': r.code, 'message': str(r)}
        if op != 'native.hello':
            self.ctl.journal(op=op, principal='native_host', session=session.id, outcome='ok',
                             origin=request.get('frame_origin') if isinstance(request.get('frame_origin'), str) else None)
        return {'v': 1, 'ok': True, **result}

    def owner_has_control(self) -> bool:
        return self.ctl.control.owner_input()

    def _holds(self, epoch: int) -> bool:
        """Whether the owner has held control without a break since `epoch`: the same epoch, still a mode in which no
        agent can send input, and no resume under way."""
        control = self.ctl.control
        return control.epoch == epoch and control.owner_input()

    async def _installed(self):
        """The CE id must be held by the installed Password Manager: loaded from files.CE_EXTENSION and enabled, as
        the engine lists it now. Anything else under that id (a folder loaded with Load unpacked from elsewhere, say)
        gets no answer."""
        try:
            listed = await self.ctl.engine.call('ext.list', {}, timeout=EXT_LIST_TIMEOUT)
        except (EngineError, EngineUnavailable, TimeoutError):
            raise NativeRefused('unavailable', 'OM Browser could not check which extension holds the OS Password '
                                'Manager\'s id (the browser engine did not answer): nothing was offered.') from None
        found = [e for e in (listed.get('extensions') if isinstance(listed, dict) else None) or []
                 if isinstance(e, dict) and e.get('id') in files.RESERVED_EXTENSION_IDS]
        if not found:
            raise NativeRefused('refused', 'The OS Password Manager is not loaded in OM Browser: nothing was offered.')
        if any(e.get('path') != str(files.CE_EXTENSION) for e in found):
            self.ctl.log('<3>ce-browser-controller: the OS Password Manager\'s id is held by an extension loaded from '
                         'another folder; the extension\'s requests are refused.')
            raise NativeRefused('refused', 'The OS Password Manager\'s id is held by an extension loaded from another '
                                'folder than the installed one (' + str(files.CE_EXTENSION) + '): nothing was '
                                'offered. Restart OM Browser.')
        if any(e.get('enabled') is not True for e in found):
            raise NativeRefused('refused', 'The OS Password Manager is disabled in OM Browser: nothing was offered. '
                                'Restart OM Browser.')

    def _hold(self, epoch: int, what: str = 'nothing was offered'):
        """After every await: refuse once control changed."""
        if not self._holds(epoch):
            raise NativeRefused('agent_in_control', 'Control of OM Browser changed while this request waited (an agent '
                                'may act now): ' + what + '.')

    # ---------- accounts ----------

    async def records(self) -> list:
        """(alias, path, record, versions) of every readable account, from pm.tree (metadata; the controller is served
        it for the owner's own UI), reused for TREE_TTL seconds."""
        now, out, failed = self.wall(), [], []
        for alias in ALIASES:
            cached = self._tree.get(alias)
            if cached is None or now - cached[0] > TREE_TTL:
                try:
                    tree = await self.ctl.broker.call({'operation': 'pm.tree', 'alias': alias}, on_behalf=PRINCIPAL)
                except s.Coded as e:
                    if e.code != 'not_bound':
                        failed.append(e.code)
                    self._tree.pop(alias, None)
                    continue
                rows = [(alias, row['path'], row['record'],
                         row['versions'] if isinstance(row.get('versions'), dict) else {})
                        for row in tree.get('accounts') or []
                        if isinstance(row, dict) and row.get('status') == 'ok' and isinstance(row.get('record'), dict)
                        and isinstance(row.get('path'), str)]
                cached = self._tree[alias] = (now, rows)
            out.extend(cached[1])
        if not out and failed:
            raise NativeRefused('unavailable', 'The Password Manager could not be read.')
        return out

    def forget_tree(self, alias=None):
        if alias is None:
            self._tree.clear()
        else:
            self._tree.pop(alias, None)

    async def account(self, account_id) -> tuple:
        if not isinstance(account_id, str) or not ID.fullmatch(account_id):
            raise NativeRefused('refused', 'account_id is an account id.')
        found = [r for r in await self.records() if r[2].get('id') == account_id]
        if not found:
            raise NativeRefused('unknown_account', 'No account has that id.')
        return found[0]

    async def _hello(self, request, epoch) -> dict:
        if not isinstance(request['extension_version'], str) or not VERSION_RE.fullmatch(request['extension_version']):
            raise NativeRefused('refused', 'extension_version is 1 to 4 dot-separated numbers.')
        return {'controller_version': VERSION, 'owner_has_control': self.owner_has_control(), 'epoch': epoch}

    # ---------- the owner's viewer fills ----------

    def _digest(self, value: str) -> bytes:
        return hmac.new(self._key, value.encode('utf-8', 'surrogatepass'), hashlib.sha256).digest()

    def viewer_filled(self, frame_origin: str, value: str):
        """The owner's viewer fill put this password into a page of `frame_origin` (fill.py)."""
        self._fills.append((frame_origin, self._digest(value), self.wall() + OFFER_TTL))

    def _was_filled(self, frame_origin: str, value: str) -> bool:
        digest, now = self._digest(value), self.wall()
        return any(origin == frame_origin and now < until and hmac.compare_digest(d, digest)
                   for origin, d, until in list(self._fills))

    # ---------- offers ----------

    def _expire(self):
        now = self.wall()
        for oid, offer in list(self.offers.items()):
            if now >= offer.expires and offer.state != 'saving':      # a save under way keeps it until it settles
                offer.forget()
                del self.offers[oid]

    def _offer(self, offer_id) -> Offer:
        if not isinstance(offer_id, str) or not ID.fullmatch(offer_id):
            raise NativeRefused('refused', 'offer_id is an offer id.')
        offer = self.offers.get(offer_id)
        if offer is None:
            raise NativeRefused('no_offer', 'No offer has that id (never made, dismissed, saved or dropped).')
        if self.wall() >= offer.expires and offer.state != 'saving':
            offer.forget()
            del self.offers[offer_id]
            raise NativeRefused('expired', 'The offer\'s time ran out.')
        return offer

    async def _save_offer(self, request, epoch) -> dict:
        frame = _origin(request['frame_origin'])
        username, password = request['username'], request['password']
        if not isinstance(username, str) or len(username) > 1024 or any(c in username for c in '\0\r\n'):
            raise NativeRefused('refused', 'username is text without NUL or line breaks, at most 1024 characters.')
        try:
            ok = isinstance(password, str) and '\0' not in password and 0 < len(password.encode('utf-8')) <= pm.MAX_PASSWORD
        except UnicodeEncodeError:
            ok = False
        if not ok:
            raise NativeRefused('refused', 'password is 1 to 4096 bytes of UTF-8 without NUL.')
        if not isinstance(request['form_signature'], str) or not SIGNATURE.fullmatch(request['form_signature']):
            raise NativeRefused('refused', 'form_signature is [A-Za-z0-9:_-], 1 to 64 characters.')
        self._hold(epoch)
        if not fill_origin(frame):
            raise NativeRefused('refused', 'Plain http is a login origin only for a private host (R12): OS does not '
                                'offer to save a password typed into ' + frame + '.')
        own = self._was_filled(frame, password)
        self._expire()
        while len(self.offers) >= MAX_OFFERS:
            oldest = next((o for o in self.offers.values() if o.state != 'saving'), None)
            if oldest is None:
                raise NativeRefused('unavailable', 'Every waiting login is being saved: this one is not kept.')
            oldest.forget()
            del self.offers[oldest.id]
        offer = Offer(frame, username, password, request['form_signature'], self.wall())
        password = request = None
        if own:
            offer.forget()                             # kept without it: never listed, never saved
        self.offers[offer.id] = offer
        return {'offer_id': offer.id, 'expires_in': OFFER_TTL}

    async def _login_result(self, request, epoch) -> dict:
        if request['outcome'] not in ('success', 'failure', 'unknown'):
            raise NativeRefused('refused', 'outcome is success, failure or unknown.')
        if not isinstance(request['signal'], str) or not SIGNAL.fullmatch(request['signal']):
            raise NativeRefused('refused', 'signal is [a-z_], 1 to 32 characters.')
        offer = self._offer(request['offer_id'])
        if offer.outcome is None:                      # the first report decides; later ones are ignored
            offer.outcome, offer.signal = request['outcome'], request['signal']
            if offer.outcome != 'success':
                offer.forget()                         # never saved: a failed login's value never overwrites
            else:
                # The viewer's panel shows it now (its event names nothing: no origin, no username).
                self.ctl.control.events.add('offer', {'change': 'savable'})
        return {}

    async def _dismiss(self, request, epoch) -> dict:
        offer = self._offer(request['offer_id'])
        if offer.state != 'open':
            # Being saved, or a partial save the owner should see: the panel's own Dismiss drops it, not the extension.
            raise NativeRefused('refused', 'The owner deals with this offer in the viewer\'s Password Manager panel.')
        offer.forget()
        self.offers.pop(offer.id, None)
        self.ctl.control.events.add('offer', {'change': 'dismissed'})
        return {}

    # ---------- the owner's panel ----------

    async def owner_offers(self) -> dict:
        """The offers the owner may act on in the viewer's panel: logins that worked and wait to be saved, with the
        accounts an update may go to (the site's password accounts with the same username, and each one's revision
        now, as password_version) and where a new account would go; and partial ones, which only say what happened.
        Usernames, never a value."""
        self._expire()
        now = self.wall()
        shown = [o for o in self.offers.values() if (o.outcome == 'success' and o.password is not None)
                 or o.state in ('not_saved', 'unknown')]
        records, unread = [], None
        if any(o.state == 'open' for o in shown):
            try:
                records = await self.records()
            except NativeRefused as r:
                unread = r.code
        out = []
        for o in shown:
            row = {**o.describe(now), 'username': o.username}
            if o.state == 'open':
                name = o.username.strip().casefold()
                row['update'] = [{'account_id': r['id'], 'label': r.get('label'), 'path': path,
                                  'password_version': _revision(versions)}
                                 for _, path, r, versions in records
                                 if name and o.frame_origin in (r.get('origins') or []) and r.get('auth') == 'password'
                                 and isinstance(r.get('id'), str)
                                 and str(r.get('username') or '').strip().casefold() == name][:10]
                alias = alias_for(o.frame_origin)
                row['create'] = suggested(o.frame_origin, o.username, {path for al, path, _, _ in records if al == alias})
                row['action'] = 'update' if row['update'] else 'create'
            out.append(row)
        return {'offers': out, **({'accounts_unread': unread} if unread else {})}

    async def owner_confirm(self, request: dict) -> dict:
        """The owner's Update, Save as Default or Save in the panel: {offer_id, account, expected_version} or {offer_id,
        new: {path, label}}, with `default: true` for Save as Default. Writes once (above); answers {outcome: created |
        updated | unchanged | unknown, account_id, default}."""
        if not isinstance(request, dict) or 'offer_id' not in request:
            raise NativeRefused('refused', 'A save names its offer.')
        rest = set(request) - {'offer_id', 'default'}
        if rest not in ({'account', 'expected_version'}, {'new'}) or type(request.get('default', False)) is not bool:
            raise NativeRefused('refused', 'A save is {offer_id, account, expected_version} or {offer_id, new}, with '
                                'default true for Save as Default.')
        offer = self._offer(request['offer_id'])
        if offer.state == 'saving':
            raise NativeRefused('refused', 'This offer is being saved.')
        if offer.state == 'unknown':
            raise NativeRefused('refused', 'An earlier save of this offer has an unknown outcome: check the account in '
                                'the Password Manager; OS does not write it again.')
        if offer.state == 'not_saved':
            raise NativeRefused('refused', 'This offer was already answered by the vault (' + (offer.note or 'not saved')
                                + '); OS does not write it again.')
        if offer.outcome != 'success' or offer.password is None:
            raise NativeRefused('refused', 'Only a login that worked is saved.')
        offer.state = 'saving'          # before the first await: a second save meanwhile is refused
        try:
            return await self._save(offer, request)
        finally:
            if offer.state == 'saving':
                offer.state = 'open'
            self.ctl.control.events.add('offer', {'change': offer.state if offer.id in self.offers else 'saved'})

    def owner_dismiss(self, offer_id) -> dict:
        offer = self._offer(offer_id)
        if offer.state == 'saving':
            raise NativeRefused('refused', 'This offer is being saved.')
        offer.forget()
        self.offers.pop(offer.id, None)
        self.ctl.control.events.add('offer', {'change': 'dismissed'})
        return {}

    async def _save(self, offer: 'Offer', request) -> dict:
        as_default = request.get('default') is True
        if 'account' in request:
            expected = request['expected_version']
            if type(expected) is not int or not 0 <= expected < 2 ** 31:
                raise NativeRefused('refused', 'expected_version is the account revision the panel showed.')
            alias, path, record, _ = await self.account(request['account'])
            if offer.frame_origin not in (record.get('origins') or []):
                raise NativeRefused('origin_mismatch', 'The login\'s origin is not one of that account\'s origins.')
            if record.get('auth') != 'password':
                raise NativeRefused('refused', 'That account signs in another way (' + str(record.get('auth'))
                                    + '): OS saves a password only to an account that signs in with one.')
            return await self._add_entry(offer, alias, path, record['id'], expected, as_default)
        new = request['new']
        if not isinstance(new, dict) or set(new) != {'path', 'label'} or not _text(new.get('label'), LABEL_MAX) \
                or not isinstance(new.get('path'), str) or len(new['path']) > 256:
            raise NativeRefused('refused', 'new is {path, label}: a vault path and a label of 1 to ' + str(LABEL_MAX)
                                + ' characters.')
        try:
            parts = pm.account_path(new['path'])
        except s.Refusal:
            raise NativeRefused('refused', 'The path is /<category>/<service>/<account>/ in lowercase slugs.') from None
        if offer.username and not _text(offer.username, USERNAME_MAX):
            raise NativeRefused('refused', 'The username is not one the Password Manager keeps (at most '
                                + str(USERNAME_MAX) + ' characters, no control characters): save the password to an '
                                'existing account, or add this one in the Password Manager.')
        path = '/' + '/'.join(parts) + '/'
        alias = alias_for(offer.frame_origin)
        record = {'label': new['label'], 'origins': [offer.frame_origin], 'auth': 'password'}
        if offer.username:
            record['username'] = offer.username
        # One write: the account with its first password, which is its Default (no Default change).
        offer.state = 'saving'
        try:
            added = await self.ctl.broker.call({'operation': 'pm.write', 'alias': alias, 'action': 'add_account',
                                                'account': path, 'record': record, 'label': SAVE_LABEL,
                                                'value_b64': ce_pm_api.to_b64(offer.password)}, on_behalf=PRINCIPAL)
        except s.Coded as e:
            self._tree.pop(alias, None)
            return self._failed(offer, e)
        account_id = _account_id(added) or await self._created_id(alias, path)
        return self._saved(offer, alias, 'created', account_id, True)

    async def _add_entry(self, offer: Offer, alias, path, account_id, expected: int, as_default: bool) -> dict:
        """Update: the offered password joins the account's history, never as the Default. Save as Default: it becomes
        the Default (a value the history holds already is found there by set PASSWORD, the owner's own change)."""
        offer.state = 'saving'
        write = {'operation': 'pm.write', 'alias': alias, 'action': 'add_entry', 'account': path, 'label': SAVE_LABEL,
                 'value_b64': ce_pm_api.to_b64(offer.password), 'expected_version': expected,
                 **({'as_default': True} if as_default else {})}
        try:
            try:
                done = await self.ctl.broker.call(write, on_behalf=PRINCIPAL)
            except s.Coded as e:
                if e.code != 'duplicate_value':
                    raise
                if not as_default:
                    # The history holds it already: nothing to write, and nothing was.
                    return self._saved(offer, alias, 'unchanged', account_id, False)
                done = await self.ctl.broker.call({'operation': 'pm.write', 'alias': alias, 'action': 'set',
                                                   'account': path, 'field': 'PASSWORD', 'label': SAVE_LABEL,
                                                   'value_b64': ce_pm_api.to_b64(offer.password),
                                                   'expected_version': expected}, on_behalf=PRINCIPAL)
        except s.Coded as e:
            self._tree.pop(alias, None)                # the account may have changed: the panel reads it again
            return self._failed(offer, e)
        finally:
            write = None
        return self._saved(offer, alias, 'updated', _account_id(done) or account_id, as_default)

    async def _created_id(self, alias, path):
        self._tree.pop(alias, None)
        try:
            found = [r for r in await self.records() if r[0] == alias and r[1] == path]
        except NativeRefused:
            return None
        return found[0][2].get('id') if found else None

    def _saved(self, offer: Offer, alias, outcome: str, account_id, default: bool) -> dict:
        offer.forget()
        self.offers.pop(offer.id, None)
        self._tree.pop(alias, None)
        return {'outcome': outcome, 'account_id': account_id, 'default': default}

    def _failed(self, offer: Offer, error) -> dict:
        """A save that did not apply, or not certainly. The login worked, so the site has the new password.

        The vault wrote nothing (NOTHING_WRITTEN): the offer stays as it was, password and expiry included, so the owner
        can save again before it expires. Any other answer consumes the password (PROTOCOL.md): it is dropped, never
        written again, and the offer stays in the panel and status without a value until the owner dismisses it or
        PARTIAL_TTL passes. Its lifetime is extended only once it holds no password."""
        if error.code in NOTHING_WRITTEN:
            offer.state = 'open'
            raise NativeRefused(error.code, 'Not saved: ' + NOTHING_WRITTEN[error.code] + '. Save again before the offer '
                                'expires.')
        offer.forget()
        offer.expires = self.wall() + PARTIAL_TTL
        if error.code in ('unknown_outcome', 'unresolved_unknown', 'readback_mismatch'):
            offer.state, offer.note = 'unknown', ('the site has the new password; the vault write is not confirmed ('
                                                  + error.code + '): check the account before saving again')
            return {'outcome': 'unknown'}
        offer.state = 'not_saved'
        offer.note = 'the site has the new password; the vault refused it (' + error.code + ')'
        raise NativeRefused('unavailable' if error.code in ('unavailable', 'busy', 'rate_limited') else 'refused',
                            'Not saved: ' + offer.note + '.')

    # ---------- status ----------

    def status(self) -> dict:
        self._expire()
        now = self.wall()
        return {'owner_has_control': self.owner_has_control(),
                'offers': [o.describe(now) for o in self.offers.values()]}


def _revision(versions: dict) -> int:
    """An account's revision as pm.tree shows it (its ACCOUNT version is its revision)."""
    value = versions.get('ACCOUNT', 0) if isinstance(versions, dict) else 0
    return value if type(value) is int and value >= 0 else 0


def _account_id(answer) -> str | None:
    if not isinstance(answer, dict):
        return None
    found = answer.get('account_id', answer.get('id'))
    return found if isinstance(found, str) else None


def safe(obj) -> str:
    """JSON for tests and logs: offers never show their values."""
    return json.dumps(obj, default=lambda o: o.describe(time.time()) if isinstance(o, Offer) else str(o))
