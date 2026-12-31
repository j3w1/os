"""Saved-password logins (#137 B3b, PES #149 R10 and R12): the browser_login tool, reply-bound 2FA codes, optional
TOTP and human-required steps, from the tab's real origin to a verified outcome.

A login is a controller task bound to {requester session and principal, account, entry, tab, task label}:

1. The tab first: a tab that shows no login field needs nothing (a signed-in session stays as it is, and
   the vault is not asked).
2. The account comes from pm.accounts (metadata only), from both Password Manager partitions. Named, it is
   that account (an id, or a path that names one account). Left out, it is the one account whose origins
   include the tab's main-frame origin, where every login starts: several are `ambiguous_account` (with
   candidates), none is `no_account`, and nothing is guessed. The tab's main-frame origin, as the engine
   reads it from the browser (page.login_fields, never a title or the agent's word), must be one of the
   account's origins or one of its identity provider's (idp_account); a field is filled only for the account
   that lists its own frame's origin. A password account needs its password; an SSO account (auth sso)
   needs an identity provider account in the same partition instead, and a password is read only from the
   account whose frame asks for one.
3. No approval (OD3): every principal that drives the browser logs in with the Default, or with the history
   entry the request names (`entry`, passed to pm.fill), without asking anyone. Every broker request
   names the requester (on_behalf).
4. Each fill-and-submit segment holds a credential flow from the first fill to the verified outcome of its
   submit; every value goes from pm.fill (or the owner's reply, or pm.totp) straight into page.fill_secret,
   whose filled text the engine silently masks. Nothing is held while the owner is asked something.
   A frame whose origin is plain http is filled only when the address Chromium reports for its document is
   private (R12: ce_pm_api.private_address; the controller has no network and resolves nothing): no address
   is `address_unknown`, a public one `address_public`, both before anything is filled. The dev partition's
   http://localhost and http://127.0.0.1 forms stay as they were.
5. The login is bound to the document it started on: a new document is taken only after the login's own
   submit or the owner's continuation of a human step, and must stay on the allowed origins; any other
   navigation, a closed tab or a document that changed under a pending fill ends the login (invalidated).
6. The outcome is what the page shows after the submit: success (the login document was left and no login
   field remains, or the form went away, or a sign-out control shows), failure (an error appeared on the
   same document, or the login form came back), a code challenge (the owner is asked for the code, or
   TOTP answers it), a human-required step (a passkey, a device approval, a CAPTCHA: a Telegram card),
   or unknown. A fill or a tool return is never reported as a login. The result
   names the entry whose password was filled ({id, default}); a failure names the entry that failed and
   changes nothing, and nothing ever tries another entry (OD6: the agent stops and tells the owner).
7. Afterwards, a login that filled a password records its outcome for that entry (pm.login_result), best
   effort: it never delays or changes the login's outcome.

A value never leaves its flow: no result, log, journal entry, event, status or MCP output holds one.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import re
import secrets
import time

import ce_pm_api
import ce_secrets as s
from ce_shared_fmt import short_time

from .auth import LABEL, AuthRefused, device_challenge
from .control import Refused, iso
from .engine import EngineError, EngineUnavailable
from .peers import AGENTS

ALIASES = ('password-manager', 'password-manager-dev')
DEV_ALIAS = ALIASES[1]
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
PATH = re.compile(r'(?:/[a-z0-9][a-z0-9_-]{0,62}){3}/\Z')
#: A history entry's id, as pm.tree and pm.accounts show it.
ENTRY = re.compile(r'e[0-9a-f]{16}\Z')
#: The most candidates an ambiguous account names.
MAX_CANDIDATES = 50
CODE_EXPIRY = 300
HUMAN_EXPIRY = 600
#: After a submit: how long the page has to show what happened, and how often it is looked at.
STEP_TIMEOUT = 20.0
POLL = 0.4
#: A new document is judged once it is loaded and the same for this many looks in a row.
STABLE_LOOKS = 2
SETTLE_TIMEOUT = 8.0
MAX_STEPS = 8
#: How long a login waits for another agent's lease or flow to end before it fills.
FLOW_WAIT = 60.0
TOOL_WAIT = 45.0
MAX_TOOL_WAIT = 55.0
#: Finished logins stay in status this long.
KEEP = 3600
MAX_LOGINS = 64
#: How long recording a login's outcome for its entry (pm.login_result) may take; nothing waits for it.
RESULT_TIMEOUT = 15.0
#: The outcomes pm.login_result records (the login's own word): signed_in and no_login_form fill nothing.
LOGIN_OUTCOMES = frozenset(ce_pm_api.LOGIN_OUTCOMES)

OUTCOMES = {
    'success': 'Signed in: the page left the login and shows no login field.',
    'failure': 'The site did not accept the login (an error on the page, or the login form again). Nothing is retried, '
               'with this entry or another: tell the owner which entry failed and wait for them to name the next.',
    'challenge': 'The site asks for a one-time code that OS could not get. Nothing more was filled.',
    'human_required': 'The site needs a human sign-in step. Read its prompt and report to the lead; nothing more was filled.',
    'signed_in': 'Nothing to do: the tab shows no login form and a sign-out control.',
    'no_login_form': 'Nothing was filled: the tab shows no login form. If the site is signed in, nothing is needed; '
                     'otherwise open its login page first.',
    'declined': 'The owner cancelled the code or the human step. Nothing more was filled.',
    'expired': 'The owner did not answer in time. Nothing more was filled.',
    'invalidated': 'The tab navigated, closed or left the account\'s origins before the fill: nothing more was filled.',
    'cancelled': 'The owner took over or stopped agents, or the requester left: the login stopped.',
    'unavailable': 'The vault or the Telegram relay could not be reached; nothing was filled and the profile is untouched.',
    'invalid_code': 'The code given does not fit the site\'s field; it was not filled. Nothing is guessed or retried.',
    'refused': 'OS refused the login.',
    'unknown': 'The page did not show what happened. Look at it (browser_snapshot) before doing anything else; '
               'never repeat the login blindly.',
}


#: Why a page that asks for a code brought no prompt, in j3w1's words (code.notice), by the refusal's signal.
NO_PROMPT_REASONS = {
    'no_account': 'No saved account lists this site.',
    'ambiguous_account': 'More than one saved account could match, and the agent did not name one.',
    'ambiguous_path': 'More than one saved account could match, and the agent did not name one.',
    'unknown_account': 'The agent named an account the Password Manager does not have.',
    'unknown_entry': 'The agent named a password entry, and this page asks for a code.',
    'origin_mismatch': 'The account the agent named does not list this site.',
    'starts_at_provider': 'The tab is on the sign-in provider\'s page, not on the site\'s own login page.',
}


def no_prompt_reason(signal) -> str:
    signal = str(signal or 'unknown')
    if signal.startswith('vault_'):
        return 'The Password Manager could not be read (' + signal[6:] + ').'
    if signal.startswith('relay_'):
        return 'The Telegram code prompt could not be sent (' + signal[6:] + ').'
    return NO_PROMPT_REASONS.get(signal) or 'OM Browser refused this page (' + signal + ').'


class Ended(Exception):
    """How a login ended: an outcome, a signal (what showed it) and details for the agent."""

    def __init__(self, outcome: str, signal: str | None = None, message: str | None = None, **details):
        super().__init__(message or OUTCOMES[outcome])
        self.outcome, self.signal, self.details = outcome, signal, details


@dataclasses.dataclass(frozen=True)
class Account:
    """An account's metadata as pm.accounts gives it: never a value or a note."""
    alias: str
    id: str
    path: str
    label: str
    service: str
    username: str
    origins: tuple
    auth: str
    has_password: bool
    has_totp: bool
    idp_account: str | None
    totp_auto: bool
    default: str | None
    entries: tuple

    @classmethod
    def of(cls, alias: str, row: dict):
        return cls(alias, str(row['id']), str(row['path']), str(row.get('label') or ''), str(row.get('service') or ''),
                   row.get('username') if isinstance(row.get('username'), str) else '',
                   tuple(o for o in row.get('origins') or () if isinstance(o, str)), str(row.get('auth') or ''),
                   row.get('has_password') is True, row.get('has_totp') is True,
                   row.get('idp_account') if isinstance(row.get('idp_account'), str) else None,
                   row.get('totp_auto') is True,
                   row.get('default') if isinstance(row.get('default'), str) else None,
                   tuple(e for e in row.get('entries') or () if isinstance(e, str)))

    def describe(self) -> dict:
        return {'id': self.id, 'label': self.label, 'service': self.service}

    def candidate(self) -> dict:
        """How an ambiguous login names it (R10): enough for the agent, or the owner, to name the account."""
        return {'id': self.id, 'label': self.label, 'username': self.username, 'path': self.path}


def lan_refusal(field: dict, alias: str):
    """R12 (a), (d), as Ended, for a field in a frame whose origin is plain http: the origin must be a private host
    (ce_pm_api.checked_origin in the account's partition: a public http origin is never a fill origin), and the address
    Chromium reports for that frame's document (page.login_fields' remote_address, kept by (frame, document)) must be
    private, so a .lan name that resolved to a public address is refused. The controller has no network
    (PrivateNetwork=yes): it never resolves a name itself, so no address means no fill. The dev partition's
    http://localhost and http://127.0.0.1 forms are the browser's own loopback and stay as they were.

    R12 c: an https frame whose document loaded although its certificate has an error (through an accepted private-host
    exception: page.login_fields' certificate_error) is checked exactly the same way, since its certificate no longer
    proves which device answered: a private host, at a private address Chromium reported for that document. Unknown
    private HTTPS is refused until reload (B4); certs.for_fill also requires the document's fresh ledger acceptance."""
    origin = field.get('origin')
    if isinstance(origin, str) and origin.startswith('https://') and field.get('certificate_error') is not False:
        try:
            host = ce_pm_api.origin_host(origin)
        except (TypeError, ValueError):
            host = None
        if ce_pm_api.private_host(host) and field.get('certificate_error') is not True:
            return Ended('refused', 'certificate_unknown', 'OS did not verify this private HTTPS document. Load the '
                         'login page again (browser_navigate), then call browser_login again; nothing was filled.')
    excepted = isinstance(origin, str) and origin.startswith('https://') and field.get('certificate_error') is True
    if not isinstance(origin, str) or not (origin.startswith('http://') or excepted):
        return None
    kind = 'page loaded through a certificate exception' if excepted else 'plain http page'
    try:
        host = ce_pm_api.origin_host(origin)
    except (TypeError, ValueError):
        host = None
    if not excepted and alias == DEV_ALIAS and host in ce_pm_api.DEV_LOCAL_HOSTS:
        return None
    try:
        ce_pm_api.checked_origin(origin, 'dev' if alias == DEV_ALIAS else 'prod')
        if excepted and not ce_pm_api.private_host(host):
            raise ValueError('public')
    except ValueError:
        return Ended('refused', 'address_public', 'This ' + kind + ' (' + origin + ') is not on a private host: OS '
                     'fills it only on private addresses and .local, .lan or .home.arpa names. Nothing was filled.')
    address = field.get('remote_address')
    if isinstance(address, str) and address.startswith('[') and address.endswith(']'):
        address = address[1:-1]
    if not isinstance(address, str) or not address:
        return Ended('refused', 'address_unknown', 'OM Browser reported no network address for this ' + kind + ' ('
                     + origin + '), so OS cannot tell that it is on the private network: nothing was filled. Load '
                     'the login page again (browser_navigate) and call browser_login again.')
    if not ce_pm_api.private_address(address):
        return Ended('refused', 'address_public', 'This ' + kind + ' (' + origin + ') was loaded from a public '
                     'address: OS fills it only on private addresses (10/8, 172.16/12, 192.168/16, '
                     '169.254/16, fd00::/8, fe80::/10). Nothing was filled.', address=address)
    return None


def _unsafe_form(field: dict):
    """A password field whose form sends its fields in the address (method GET, also a form that names no method but
    names where it goes, or whose page runs no script to send it: page.login_fields) is never filled: the URL, password
    included, would stay in the browser's history after the tab closes (DELTAB-4, FINALB-9). Nor is one whose form
    opens its response in another window or frame by name (target, formtarget, <base target>): that window may already
    exist, and its request log would show the password unmarked (FINALB-8)."""
    if field.get('form_method') == 'get':
        raise Ended('refused', 'get_form', 'This login form sends its fields in the address (method GET), where the '
                    'browser\'s history would keep the password: OS does not fill it. Nothing was filled.')
    if field.get('form_target') == 'other':
        raise Ended('refused', 'form_target', 'This login form sends its fields into another window or frame (its '
                    'target), where OS could not keep the password from agents: OS does not fill it. Nothing was '
                    'filled.')


def _form(field: dict) -> tuple:
    """The form a field belongs to: its frame and form index (fields outside any form share one)."""
    return (field.get('frame_id'), field.get('form_index'))


#: A name or id that says a field takes the account's login name (#336).
USERNAME_HINT = re.compile(r'user|login|e-?mail|account', re.I)


def _autocomplete(field: dict) -> list:
    attributes = field.get('attributes') if isinstance(field.get('attributes'), dict) else {}
    return str(attributes.get('autocomplete') or '').lower().split()


def _username_class(field: dict, login_form: bool) -> int:
    """How surely a username-kind field is the login username: 0 autocomplete username (or email, in a form that asks
    for the password), 1 a name or id hint, 2 anything else (#336)."""
    tokens = _autocomplete(field)
    if 'username' in tokens or (login_form and 'email' in tokens):
        return 0
    attributes = field.get('attributes') if isinstance(field.get('attributes'), dict) else {}
    if any(USERNAME_HINT.search(str(attributes.get(k) or '')) for k in ('name', 'id')):
        return 1
    return 2


def _pick_username(pool: list, login_form: bool):
    """The one field of the best class in the pool, or None for an empty pool. Two or more in the best class are
    ambiguous: nothing is guessed and nothing is filled (#336)."""
    if not pool:
        return None
    best = min(_username_class(f, login_form) for f in pool)
    top = [f for f in pool if _username_class(f, login_form) == best]
    if len(top) > 1:
        raise Ended('refused', 'ambiguous_username', 'This page has ' + str(len(top)) + ' fields that could each be the '
                    'login username, and none says so more clearly than the others: OS does not guess. Nothing was '
                    'filled. Report this ambiguity to the lead.')
    return top[0]


@dataclasses.dataclass
class Page:
    """What the tab shows, from page.login_fields: the main frame's origin and document, the login fields of every
    frame (ids and attributes, never a value) and signals (including bounded visible device-challenge facts)."""
    origin: str | None
    loader: str | None
    fields: list
    signals: dict

    @classmethod
    def of(cls, got: dict):
        signals = got.get('signals') if isinstance(got.get('signals'), dict) else {}
        return cls(got.get('origin') if isinstance(got.get('origin'), str) else None,
                   got.get('loader_id') if isinstance(got.get('loader_id'), str) else None,
                   [f for f in got.get('fields') or [] if isinstance(f, dict)], signals)

    def usable(self, kind: str, origins=None) -> list:
        """Visible, enabled fields of a kind, outside sign-up and change-password forms: a form with a new-password
        field or with more than one password field is never filled (a saved password would become a new one). A code
        field in a dialog is the step the page is on: code-like fields behind the dialog are not (#1250)."""
        found = [f for f in self.fields if f.get('kind') == kind and f.get('visible') and f.get('enabled')
                 and (origins is None or f.get('origin') in origins)
                 and (_form(f) not in self._not_signin or self._code_dialog(f))]
        return ([f for f in found if self._code_dialog(f)] or found) if kind == 'code' else found

    def two_login_boxes(self, origins, *targets) -> bool:
        """Whether a dialog asks for a password while there is another login box beside it, on the page or in another
        dialog: a password field, one that says it takes the username, or a field this step would fill (targets). Which
        box is meant is never guessed: every drawn field counts, also moved aside, covered or disabled (#1312)."""
        def dialog(f):
            return (f.get('frame_id'), f.get('dialog_index')) if f.get('dialog') is True else None

        def names(f):
            attributes = f.get('attributes') if isinstance(f.get('attributes'), dict) else {}
            return 'username' in _autocomplete(f) or any(re.search('user|login', str(attributes.get(k) or ''), re.I)
                                                         for k in ('name', 'id'))
        shown = [f for f in self.fields if f.get('visible') and f.get('origin') in origins]
        passwords = {dialog(f) for f in shown if f.get('kind') == 'password'}
        boxes = passwords | {dialog(f) for f in shown if f.get('kind') == 'username' and names(f)}
        return bool(passwords - {None}) and len(boxes | {dialog(f) for f in targets if f}) > 1

    def _code_dialog(self, field: dict) -> bool:
        """A code field of a dialog that asks for a sign-in code, while no dialog holds a password field: password
        fields of the page behind it, in the same form or outside any, do not make it a change-password form. One
        field that says so speaks for the dialog's others in its form: often only the first of six boxes does."""
        held = [f for f in self.fields if f.get('dialog') is True and f.get('visible')]
        return field.get('kind') == 'code' and field.get('dialog') is True \
            and any(f.get('dialog_code') is True and _form(f) == _form(field) for f in held) \
            and not any(f.get('kind') == 'password' for f in held)

    def in_dialog(self, kind: str, origins=None) -> bool:
        return any(self._code_dialog(f) if kind == 'code' else f.get('dialog') is True
                   for f in self.usable(kind, origins))

    @functools.cached_property
    def _not_signin(self) -> set:
        passwords: dict = {}
        out = set()
        for f in self.fields:
            if f.get('kind') != 'password' or not f.get('visible'):
                continue
            passwords[_form(f)] = passwords.get(_form(f), 0) + 1
            attributes = f.get('attributes') if isinstance(f.get('attributes'), dict) else {}
            if 'new-password' in str(attributes.get('autocomplete') or '').lower().split():
                out.add(_form(f))
        return out | {form for form, n in passwords.items() if n > 1}

    def username_for(self, password: dict, origins=None):
        """The username field for a password field (#336): of the usable username fields in its form, those BEFORE it in
        document order (those after it only when none is before), then the best class; None when the form has none.
        A whole-page form (or fields outside any form) also holds a header search box or a footer newsletter field:
        the field closest before the password with the clearest signs wins, and a tie refuses."""
        position = {id(f): i for i, f in enumerate(self.fields)}
        at = position[id(password)]
        same = [f for f in self.usable('username', origins) if _form(f) == _form(password)]
        before = [f for f in same if position[id(f)] < at]
        return _pick_username(before or [f for f in same if position[id(f)] > at], login_form=True)

    def login_username(self, origins=None, after_submit: bool = False) -> list:
        """The username fields a username-only step may use (#336). Before the login's own first submit, every usable
        one (the agent started the login on this page); after it, only those that say autocomplete=username: a lone
        email box on the page a submit led to (a dashboard's newsletter) is no login step."""
        usable = self.usable('username', origins)
        return [f for f in usable if 'username' in _autocomplete(f)] if after_submit else usable

    @property
    def errors(self) -> int:
        n = self.signals.get('error_count')
        return n if type(n) is int else 0

    def asks(self, origins=None) -> str:
        """What the page asks for now: password, code, username, a human factor, or nothing. A dialog that asks for a
        sign-in code and no password comes before a password field of the page behind it (#1250)."""
        if self.in_dialog('code', origins):
            return 'code'
        for kind in ('password', 'code', 'username'):
            if self.usable(kind, origins):
                return kind
        for factor in ('passkey', 'device_approval', 'captcha'):
            if self.signals.get(factor) is True:
                return factor
        return 'nothing'

    def code_only(self, tab: str) -> dict | None:
        node = self.signals.get('code_only')
        fields = self.usable('code')
        if type(node) is not int or len(fields) != 1 or not self.ready or not self.loader:
            return None
        field = fields[0]
        if (field.get('backend_node_id'), field.get('frame_id'), field.get('origin'), field.get('loader_id')) \
                != (node, tab, self.origin, self.loader):
            return None
        if any(f is not field and (f.get('visible') or f.get('kind') == 'password') for f in self.fields):
            return None
        return field

    @property
    def ready(self) -> bool:
        return self.signals.get('ready') is not False

    @property
    def observation_incomplete(self) -> bool:
        return self.signals.get('observation_incomplete') is True

    def awaiting_login_fields(self) -> bool:
        asks = self.asks()
        return self.observation_incomplete or (asks == 'nothing' and self.signals.get('signed_in') is not True) \
            or (asks == 'code' and not self.ready)


@dataclasses.dataclass(eq=False)
class Login:
    id: str
    session: object
    tab: str
    account_ref: str | None
    entry_ref: str | None
    task_label: str
    started: float
    state: str = 'starting'
    outcome: str | None = None
    signal: str | None = None
    message: str | None = None
    account: Account | None = None
    origin: str | None = None
    #: The history entry whose password was filled last, as pm.fill named it: {id, default}.
    entry: dict | None = None
    totp: str | None = None
    wait: dict | None = None
    steps: list = dataclasses.field(default_factory=list)
    details: dict = dataclasses.field(default_factory=dict)
    finished: float | None = None
    code_requests: int = 0
    code_attempts: int = 0
    #: The page last looked at, when it asks for a code: its origin and the account it belongs to (None before one is
    #: chosen). A refusal there is told to j3w1 when no code prompt was sent.
    code_page: tuple | None = None
    task: asyncio.Task | None = None
    done: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    #: Fields filled in the current document and not yet submitted: what an aborted login clears.
    unsubmitted: list = dataclasses.field(default_factory=list)
    #: The origins a field may be filled on, with the account each serves (the account's and its provider's).
    allowed: dict = dataclasses.field(default_factory=dict)
    #: (account, entry id) of every password filled: what pm.login_result records once the login ended.
    used: list = dataclasses.field(default_factory=list)

    def result(self) -> dict:
        out = {'login_id': self.id, 'state': self.state, 'outcome': self.outcome, 'signal': self.signal,
               'message': self.message or (OUTCOMES.get(self.outcome) if self.outcome else
                                           'Running: waiting for the owner or for the page. browser_login '
                                           '{"login_id": "' + self.id + '"} waits for its outcome.'),
               'account': self.account.describe() if self.account else None, 'entry': self.entry, 'tab': self.tab,
               'origin': self.origin, 'steps': list(self.steps), 'started': iso(self.started),
               'finished': iso(self.finished)}
        for key in ('totp', 'wait'):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        out.update({k: v for k, v in self.details.items() if not k.startswith('_')})
        return out

    def describe(self) -> dict:
        return {'login_id': self.id, 'session': self.session.id, 'principal': self.session.principal.kind,
                'account': self.account.label if self.account else None, 'tab': self.tab, 'state': self.state,
                'outcome': self.outcome, 'signal': self.signal, 'started': iso(self.started),
                'finished': iso(self.finished), **({'wait': self.wait} if self.wait else {})}


class Logins:
    """The logins the controller runs: at most one per tab and one per session at a time."""

    def __init__(self, ctl, *, clock=time.monotonic, wall=time.time):
        self.ctl, self.clock, self.wall = ctl, clock, wall
        self.items: dict = {}

    # ---------- the tool ----------

    async def tool(self, session, args: dict) -> dict:
        """browser_login: start a login and wait (at most wait_s) for its outcome, or wait for one already started
        (login_id). A login that is still running answers its state; it keeps running."""
        wait_s = args.get('wait_s', TOOL_WAIT)
        if not isinstance(wait_s, (int, float)) or isinstance(wait_s, bool) or not 0 <= wait_s <= MAX_TOOL_WAIT:
            raise Refused('invalid', 'wait_s is a number of seconds from 0 to ' + str(int(MAX_TOOL_WAIT)) + '.')
        if 'login_id' in args:
            if set(args) - {'login_id', 'wait_s'}:
                raise Refused('invalid', 'With login_id, browser_login takes only wait_s besides it.')
            login = self.items.get(args['login_id']) if isinstance(args['login_id'], str) else None
            if login is None or login.session is not session:
                raise Refused('unknown_login', 'No login of this session has that id.')
        else:
            login = self.start(session, args)
        try:
            await asyncio.wait_for(asyncio.shield(login.done.wait()), wait_s)
        except TimeoutError:
            pass
        return login.result()

    def start(self, session, args: dict) -> Login:
        account, entry, tab, task = args.get('account'), args.get('entry'), args.get('tab'), args.get('task_label')
        if set(args) - {'account', 'entry', 'tab', 'task_label', 'wait_s'}:
            raise Refused('invalid', 'browser_login takes tab, task_label, and optionally account, entry and wait_s (or '
                                     'login_id).')
        if account is not None and not (isinstance(account, str) and (UUID.fullmatch(account) or PATH.fullmatch(account))):
            raise Refused('invalid', 'account is an account id (a UUID) or path (/category/service/account/), as '
                                     '`omctl secrets tree password-manager` shows it; leave it out to use the one '
                                     'account that lists the tab\'s origin.')
        if entry is not None and not (isinstance(entry, str) and ENTRY.fullmatch(entry)):
            raise Refused('invalid', 'entry is a history entry id (e and 16 hex digits), as the Password Manager shows '
                                     'it; leave it out to use the Default.')
        if not isinstance(tab, str) or not 1 <= len(tab) <= 64:
            raise Refused('invalid', 'tab is the tab\'s target id (browser_status lists the tabs).')
        if not isinstance(task, str) or not LABEL.fullmatch(task) or len(task) > 120:
            raise Refused('invalid', 'task_label says, in a few plain words on one line (at most 120 characters), '
                                     'what the login is for; the owner reads it.')
        if session.principal.kind not in AGENTS:
            raise Refused('not_allowed', 'This context does not log in.')
        control = self.ctl.control
        if control.mode != 'agents':
            raise Refused('owner_control' if control.mode == 'owner' else 'stopped',
                          'The owner ' + ('holds' if control.mode == 'owner' else 'stopped agents in') + ' OM Browser; '
                          'no login starts until the owner resumes agents.')
        if self.ctl.engine.state != 'connected':
            raise Refused('engine_unavailable', 'The browser engine is ' + self.ctl.engine.state + '.')
        for other in self.items.values():
            if other.outcome is None and (other.tab == tab or other.session is session):
                raise Refused('login_in_progress', 'A login is already running for this ' + (
                    'tab' if other.tab == tab else 'session') + ': ' + other.id + '.', login_id=other.id)
        self._forget()
        login = Login(secrets.token_urlsafe(12), session, tab, account, entry, task, self.wall())
        self.items[login.id] = login
        login.task = self.ctl.spawn_task(self._run(login))
        self._event(login, 'started')
        return login

    def _forget(self):
        now = self.wall()
        for lid, login in list(self.items.items()):
            if login.finished is not None and (now - login.finished > KEEP or len(self.items) > MAX_LOGINS):
                del self.items[lid]

    def session_closed(self, session):
        for login in self.items.values():
            if login.session is session and login.outcome is None and login.task is not None:
                login.task.cancel()

    def status(self) -> list:
        return [login.describe() for login in sorted(self.items.values(), key=lambda x: x.started)]

    def _event(self, login: Login, change: str):
        self.ctl.control.events.add('login', {'change': change, 'login': login.id, 'session': login.session.id,
                                              'state': login.state, 'outcome': login.outcome})

    def _state(self, login: Login, state: str):
        login.state = state
        self._event(login, 'state')

    # ---------- the task ----------

    async def _run(self, login: Login):
        ended = Ended('cancelled', 'requester_gone')
        try:
            await self._login(login)
            raise Ended('unknown', 'no_outcome')          # never reached: every path ends with Ended
        except Ended as e:
            ended = e
        except Refused as r:
            ended = Ended('cancelled' if r.code in ('flow_revoked', 'owner_control', 'stopped') else 'refused',
                          r.code, str(r))
        except asyncio.CancelledError:
            pass
        except Exception as e:            # a bug: answered, journaled, never a hang
            self.ctl.log('<3>ce-browser-controller: a login failed: ' + type(e).__name__)
            ended = Ended('unknown', 'internal_error')
        finally:
            # What was filled and not submitted is emptied first (the credential flow, when the login holds one,
            # still keeps other input out), then the outcome is published with what the cleanup did.
            try:
                await self._clear_unsubmitted(login)
            finally:
                self._end(login, ended)
                self._record(login)
                self._tell_no_prompt(login)

    def _tell_no_prompt(self, login: Login):
        """A code step never ends silently (#1250): when OS refused a page that asks for a code and sent no code
        prompt, j3w1 is told why on Telegram. Best effort, after the outcome is published; it changes nothing."""
        automatic = login.totp == 'used'
        if login.code_page is None or (login.wait or {}).get('kind') == 'code' or not (
                login.outcome in ('refused', 'unavailable', 'challenge')
                or automatic and (login.outcome == 'invalid_code' or login.signal in ('fill_failed', 'fill_lost'))):
            return
        origin, account = login.code_page
        if automatic and login.signal == 'code_attempts_used':
            reason = 'The page still asks for a code after two that OS made itself.'
        elif automatic:
            reason = 'OS made the code itself, but could not enter it (' + str(login.signal) + ').'
        else:
            reason = no_prompt_reason(login.signal)
        try:
            self.ctl.spawn_task(self.ctl.auth.tell_no_prompt(
                login.id, task_label=login.task_label, service_label=self._service(account or login.account),
                origin=origin, reason_label=reason))
        except RuntimeError:                # no running loop: the controller is stopping
            pass

    @staticmethod
    def _service(account: Account | None) -> str:
        return (account.service or account.label)[:80] if account else 'this page'

    def _record(self, login: Login):
        """pm.login_result for every entry whose password the login filled (R9, R10): the entry's last login, the
        account's last use. Best effort, after the outcome is published: it never delays, fails or changes the login,
        and nothing is retried; how it went is journaled (never a value)."""
        used = list(dict.fromkeys(login.used))
        if not used or login.outcome not in LOGIN_OUTCOMES:
            return
        principal = login.session.principal.kind

        async def send(account: Account, entry: str):
            outcome = 'ok'
            try:
                await asyncio.wait_for(self.ctl.broker.call(
                    {'operation': 'pm.login_result', 'alias': account.alias, 'account': account.path, 'entry': entry,
                     'outcome': login.outcome}, on_behalf=principal), RESULT_TIMEOUT)
            except s.Coded as e:
                outcome = 'refused:' + e.code
            except Exception as e:          # a timeout or a bug: the login stays as it ended
                outcome = 'failed:' + type(e).__name__
            self.ctl.journal(op='login.result', principal=principal, session=login.session.id, outcome=outcome,
                             detail=login.outcome)
        for account, entry in used:
            try:
                self.ctl.spawn_task(send(account, entry))
            except RuntimeError:            # no running loop: the controller is stopping
                pass

    def _end(self, login: Login, e: Ended):
        if login.outcome is not None:
            return
        self._end_flow(login)
        login.outcome, login.signal, login.message = e.outcome, e.signal, str(e)
        login.details.update({k: v for k, v in e.details.items() if not k.startswith('_')})
        login.state, login.finished = 'finished', self.wall()
        self.ctl.journal(op='login', principal=login.session.principal.kind, session=login.session.id,
                         origin=login.origin, outcome=e.outcome, detail=e.signal)
        self._event(login, 'finished')
        login.done.set()

    async def _login(self, login: Login):
        page = await self._initial_page(login)
        login.code_page = (page.origin, None) if page.asks() == 'code' else None
        if code_field := page.code_only(login.tab):
            await self._code_only_login(login, page, code_field)
        if page.asks() == 'nothing':
            raise Ended('signed_in' if page.signals.get('signed_in') is True else 'no_login_form',
                        'signed_in' if page.signals.get('signed_in') is True else 'no_login_field')
        account, allowed = await self._account(login, page)
        if page.origin not in account.origins:
            # A login starts on the account's own page; its identity provider is reached only through the login's own
            # submit. Started on the provider, it would sign in to the provider for whatever comes next.
            if page.origin in allowed:
                raise Ended('refused', 'starts_at_provider', 'The tab is on the identity provider\'s page ('
                            + str(page.origin) + '). Open ' + account.label + '\'s own login page; OS follows its '
                            'redirect to the provider. Nothing was filled.')
            raise Ended('refused', 'origin_mismatch', 'The tab is on ' + str(page.origin) + ', which is not one of '
                        + account.label + '\'s origins. Nothing was filled.')
        if page.asks(allowed) == 'password':
            _unsafe_form(page.usable('password', allowed)[0])       # before anything is read from the vault
        # The document the login may act on: the one it started on, then only one its own submit (or the owner's
        # continuation of a human step) led to. Any other navigation is not this login's.
        document, moved = page.loader, False
        last = dialog = None
        for _ in range(MAX_STEPS):
            page = await self._look(login, settle=last is not None)
            if page.loader != document:
                if not moved:
                    raise Ended('invalidated', 'navigated', 'The tab navigated to a document this login did not submit '
                                'to: nothing was filled there.')
                document = page.loader
            moved = False
            asks = page.asks(allowed)
            if asks == 'username' and last is not None and not page.login_username(allowed, after_submit=True):
                # After the login's own submit, a lone username-kind field that does not say autocomplete=username is
                # not a login step (#336: a dashboard's newsletter box after the code): the login page was left.
                asks = 'nothing'
            if dialog is not None and dialog == page.loader and asks in ('password', 'code', 'username') \
                    and not page.in_dialog(asks, allowed):
                # The dialog took the code and closed: the fields of the page behind it are not a login step (#1250).
                asks = 'nothing'
            dialog = page.loader if asks == 'code' and page.in_dialog('code', allowed) else None
            login.code_page = (page.origin, allowed.get(page.origin)) if asks == 'code' else None
            if page.origin not in allowed:
                if last is not None and page.asks() == 'nothing':
                    if page.signals.get('signed_in') is True:
                        raise Ended('success', 'signed_in')
                    raise Ended('unknown', 'left_origins', 'After the submit the tab went to ' + str(page.origin)
                                + ', outside the account\'s origins, and shows no sign-in. Look at it before doing '
                                'anything else.')
                raise Ended('invalidated', 'origin_left', 'The login moved to ' + str(page.origin) + ', which is not '
                            'one of the account\'s origins or its identity provider\'s: nothing was filled there.')
            if asks == 'nothing':
                if last is None:
                    raise Ended('no_login_form', 'no_login_field')
                if page.signals.get('signed_in') is True:
                    raise Ended('success', 'signed_in')
                if page.errors:
                    raise Ended('unknown', 'error_after_submit', 'The login page was left, but the new page shows an '
                                'error. Look at it before doing anything else.')
                raise Ended('success', 'left_login')
            if asks in ('passkey', 'device_approval', 'captcha'):
                await self._human(login, page, asks, account)
                last, moved = 'human', True
                continue
            if asks == last:
                # The same step came back after its own submit: the login form again, or the code page again.
                raise Ended('failure', 'code_rejected' if asks == 'code' else 'login_form_again')
            last = await self._segment(login, page, asks, allowed, after_submit=last is not None)
            moved = True
        raise Ended('unknown', 'too_many_steps')

    async def _code_only_login(self, login: Login, page: Page, field: dict):
        """Handle a single site challenge, without continuing to another login step or asking again."""
        try:
            ce_pm_api.checked_origin(page.origin, 'dev')
        except ValueError:
            raise Ended('refused', 'origin_mismatch', 'The code page has no usable web origin.') from None
        _unsafe_form(field)
        _, allowed = await self._account(login, page, code_only=True)
        await self._check_code_only(login, page, field)
        await self._code(login, page, allowed, code_only=True)
        after = await self._look(login, settle=True)
        if after.asks() == 'code':
            raise Ended('failure', 'code_rejected')
        if after.asks() != 'nothing' or after.errors:
            raise Ended('unknown', 'error_after_submit')
        if after.signals.get('signed_in') is True:
            raise Ended('success', 'signed_in')
        if after.origin == page.origin:
            raise Ended('success', 'left_login')
        raise Ended('unknown', 'left_origins')

    async def _check_code_only(self, login: Login, page: Page, field: dict):
        now = await self._fields(login)
        if (now.origin, now.loader) != (page.origin, page.loader) or now.code_only(login.tab) != field \
                or self._challenge_key(now) != self._challenge_key(page):
            raise Ended('invalidated', 'navigated', 'The code page changed while waiting: the code was not used.')

    # ---------- looking ----------

    async def _initial_page(self, login: Login) -> Page:
        epoch = self.ctl.control.epoch
        page = await self._fields(login)
        login.origin = page.origin
        if not page.awaiting_login_fields():
            return page
        # A provider can leave a loaded shell that renders its challenge later. Do not follow any navigation
        # while waiting for it: this login may only start on the tab, origin and document it first observed.
        identity = (page.origin, page.loader)
        reads = 1
        if all(identity):
            def check_control():
                if self.ctl.control.epoch != epoch:
                    raise Ended('cancelled', 'flow_revoked', 'Browser control changed while OS was '
                                'waiting for the login field: nothing was filled.')

            try:
                async with asyncio.timeout(SETTLE_TIMEOUT):
                    while page.awaiting_login_fields():
                        await asyncio.sleep(POLL)
                        fresh = await self._fields(login)
                        check_control()
                        if (fresh.origin, fresh.loader) != identity:
                            raise Ended('invalidated', 'navigated', 'The tab navigated while OS was waiting '
                                        'for the login field: nothing was filled.')
                        page = fresh
                        reads += 1
            except TimeoutError:
                check_control()
        self.ctl.journal(op='login.observe', request_id=login.id, session=login.session.id,
                         principal=login.session.principal.kind, origin=login.origin,
                         detail=f'reads={reads} fields={len(page.fields)} codes={len(page.usable("code"))} '
                                f'ready={page.ready} incomplete={page.observation_incomplete}')
        if page.observation_incomplete:
            raise Ended('unknown', 'engine_cdp_error', 'The browser could not finish reading the login fields.')
        # A visible code on a document that stays loading can still take the regular account-bound
        # path. Page.code_only requires the document to be ready before allowing the accountless path.
        return page

    async def _look(self, login: Login, settle: bool = False) -> Page:
        """The tab as the engine reads it; with settle, once its document is loaded and looks the same twice."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT
        last, same = None, 0
        while True:
            page = await self._fields(login)
            if not settle:
                return page
            key = (page.loader, page.asks(), page.errors)
            same = same + 1 if key == last and page.ready else (1 if page.ready else 0)
            last = key
            if same >= STABLE_LOOKS or loop.time() >= deadline:
                return page
            await asyncio.sleep(POLL)

    async def _fields(self, login: Login) -> Page:
        try:
            got = await self.ctl.engine.call('page.login_fields', {'target_id': login.tab}, timeout=20)
        except EngineError as e:
            if e.reason in ('target_gone', 'not_a_page'):
                raise Ended('invalidated', 'tab_gone', 'The tab is gone (or is not a page).') from None
            raise Ended('unknown', 'engine_' + e.reason) from None
        except (EngineUnavailable, TimeoutError):
            raise Ended('unknown', 'engine_unavailable', 'The browser engine did not answer; look at the page before '
                        'anything else.') from None
        return Page.of(got if isinstance(got, dict) else {})

    # ---------- the account ----------

    async def _accounts(self, login: Login, origin, path=None) -> tuple:
        """Every account of the bound Password Manager partitions (metadata), the vault codes that failed, the ids of
        the accounts that still hold `origin` though removed or edited away (4.5.0 review F19), and with `path` the ids
        of the accounts that left that path in the last 30 days (security review R3)."""
        found, failed, held, held_path = [], [], set(), set()
        for alias in ALIASES:
            try:
                result = await self.ctl.broker.call({'operation': 'pm.accounts', 'alias': alias,
                                                     **({'origin': origin} if origin is not None else {}),
                                                     **({'path': path} if path is not None else {})},
                                                    on_behalf=login.session.principal.kind)
            except s.Coded as e:
                if e.code != 'not_bound':
                    failed.append(e.code)
                continue
            for row in result.get('accounts') or []:
                if isinstance(row, dict) and isinstance(row.get('id'), str) and isinstance(row.get('path'), str):
                    found.append(Account.of(alias, row))
            held.update(i for i in result.get('held') or [] if isinstance(i, str))
            held_path.update(i for i in result.get('held_path') or [] if isinstance(i, str))
        return found, failed, held, held_path

    async def _account(self, login: Login, page: Page, *, code_only: bool = False) -> tuple:
        ref = login.account_ref
        by_path = ref is not None and not UUID.fullmatch(ref)
        accounts, failed, held, held_path = await self._accounts(login, page.origin, ref if by_path else None)
        if ref is None:
            # R10: the one account, in either partition, whose origins include the tab's main-frame origin (a login
            # starts on the account's own page). A partition that could not be read might hold another: nothing is
            # picked then.
            match = [a for a in accounts if page.origin is not None and page.origin in a.origins]
            if failed:
                raise Ended('unavailable', 'vault_' + failed[0], 'The Password Manager could not be read (' + failed[0]
                            + '), so OS cannot tell which account lists ' + str(page.origin) + '; nothing was filled.')
            if not match:
                if code_only and not held and login.entry_ref is None:
                    return None, {page.origin: None}
                raise Ended('refused', 'no_account', 'No Password Manager account lists ' + str(page.origin) + ', the '
                            'origin this tab shows. Nothing was filled. Name the account (account) if it should '
                            'sign in here.')
            if len(match) > 1:
                raise Ended('refused', 'ambiguous_account', str(len(match)) + ' Password Manager accounts list '
                            + str(page.origin) + ': OS does not pick one. Nothing was filled. Call browser_login again '
                            'with account set to the id of the one your task means; if the task does not say, ask the '
                            'owner which one.', candidates=[a.candidate() for a in match][:MAX_CANDIDATES])
            if held - {match[0].id}:
                # Another account listed this origin until it was removed or edited away in the recovery window: CE
                # does not let a newer account answer for it by origin alone (4.5.0 review F19).
                raise Ended('refused', 'ambiguous_account', 'Another Password Manager account listed ' + str(page.origin)
                            + ' until it was removed or edited away in the last 30 days: OS does not pick a different '
                            'one by origin alone. Nothing was filled. Call browser_login again with account set to the id '
                            'of the one your task means; if the task does not say, ask the owner.',
                            candidates=[a.candidate() for a in match][:MAX_CANDIDATES])
        else:
            match = [a for a in accounts if (a.id if UUID.fullmatch(ref) else a.path) == ref]
            if not match:
                if failed:
                    raise Ended('unavailable', 'vault_' + failed[0], 'The Password Manager could not be read ('
                                + failed[0] + '); nothing was filled and the profile is untouched.')
                candidates = [{**a.describe(), 'path': a.path} for a in accounts if page.origin in a.origins][:10]
                raise Ended('refused', 'unknown_account', 'No Password Manager account is ' + ref + '.',
                            candidates=candidates)
            if len(match) > 1:
                raise Ended('refused', 'ambiguous_path', 'That path names an account in both Password Manager '
                            'partitions; use its id.', candidates=[a.candidate() for a in match])
            if by_path and failed:
                # The partition that could not be read may hold the same path (security review R5).
                raise Ended('unavailable', 'vault_' + failed[0], 'The Password Manager could not be read ('
                            + failed[0] + '), so OS cannot tell whether another account has the path ' + ref
                            + '; nothing was filled. Use the account\'s id.')
            if by_path and held_path - {match[0].id}:
                # Another account had this path until it was removed or moved in the recovery window, in either
                # partition: CE does not let a newer account answer for it by its path (security review R3).
                raise Ended('refused', 'ambiguous_path', 'Another Password Manager account had the path ' + ref
                            + ' until it was removed or moved in the last 30 days: OS does not pick a different one by '
                            'its path. Nothing was filled. Use the id of the account your task means; if the task '
                            'does not say, ask the owner.', candidates=[a.candidate() for a in match])
        account = login.account = match[0]
        if code_only:
            if page.origin not in account.origins:
                raise Ended('refused', 'origin_mismatch')
            if login.entry_ref is not None:
                raise Ended('refused', 'unknown_entry', 'This page asks for a code, so no password entry can be used.')
            return account, {page.origin: account}
        # A page that asks for a code needs no password (#1250): the account's TOTP or the Telegram prompt answers it,
        # and a password step that follows is still refused where the account has none (_segment).
        code_step = page.asks(account.origins) == 'code'
        # The identity provider's account, in the same partition: an SSO account signs in through it.
        idp = next((a for a in accounts if a.id == account.idp_account and a.alias == account.alias), None) \
            if account.idp_account else None
        if account.auth == 'sso':
            if (idp is None or idp.id == account.id) and not code_step:
                raise Ended('refused', 'no_provider', account.label + ' signs in through an identity provider whose '
                            'account is not in the same Password Manager partition: OS does not fill it.')
        elif (account.auth != 'password' or not account.has_password) and not code_step:
            raise Ended('refused', 'no_password', account.label + ' has no saved password (sign-in method '
                        + account.auth + '): OS does not fill it.')
        if login.entry_ref is not None and not any(a is not None and login.entry_ref in a.entries for a in (account, idp)):
            # Before anything is filled: a named entry is one of the password entries of the account (or of its
            # identity provider's account, whose password an SSO login fills).
            raise Ended('refused', 'unknown_entry', 'Entry ' + login.entry_ref + ' is not a password entry of '
                        + account.label + (' or of its identity provider\'s account' if idp is not None else '')
                        + '. Nothing was filled.')
        allowed = {origin: account for origin in account.origins}
        if idp is not None:
            login.details['_idp'] = idp
            for origin in idp.origins:
                allowed.setdefault(origin, idp)
        login.allowed = allowed
        return account, allowed

    # ---------- the owner's answers ----------

    async def _register(self, login: Login, kind: str, account: Account | None, loader, expires: int,
                        factor=None, challenge=None, origin=None, device_number=None):
        service = self._service(account)
        label = (account.username if factor == 'device_approval' and account.username else account.label)[:80] \
            if account else 'No saved account'
        try:
            wait = await self.ctl.auth.register(
                kind=kind, account=account.path if account else '', task_label=login.task_label,
                service_label=service, account_label=label,
                session=login.session, target_id=login.tab, loader_id=loader or '', expires_in_s=expires, factor=factor,
                challenge=challenge, origin=origin, device_number=device_number)
        except AuthRefused as e:
            raise Ended('challenge' if kind == 'code' else 'unavailable', e.code,
                        'The owner could not be asked (' + e.code + '): nothing was filled.') from None
        login.wait = {'request_id': wait.request_id, 'kind': kind, 'state': 'pending', 'expires': iso(wait.expires)}
        self._event(login, 'waiting')
        return wait

    async def _answer(self, login: Login, wait):
        """The owner's answer to a wait; its end otherwise, as the login's outcome."""
        try:
            await wait.future
            delivery = wait.take()
        except AuthRefused as e:
            login.wait['state'] = wait.state
            reason = wait.reason or ''
            if e.code == 'expired' or wait.state == 'expired':
                raise Ended('expired', wait.kind + '_expired') from None
            if reason.startswith('the tab navigated'):
                raise Ended('invalidated', 'navigated') from None
            if reason.startswith('the tab is gone'):
                raise Ended('invalidated', 'tab_gone') from None
            raise Ended('cancelled', reason.replace(' ', '_')[:40] or e.code) from None
        login.wait['state'] = wait.state
        return delivery

    # ---------- one fill-and-submit segment ----------

    async def _flow(self, login: Login):
        """Hold the browser from the first fill, or the code-only prompt, to the login outcome. Other input
        cannot run between a submit and the next step. Taking the flow waits (bounded) for another agent."""
        held = login.details.get('_flow')
        if held is not None:
            held.check()            # a takeover, a stop or the flow's expiry: Refused('flow_revoked')
            return held
        events, loop = self.ctl.control.events, asyncio.get_running_loop()
        deadline = loop.time() + FLOW_WAIT
        while True:
            seq = events.seq
            lease = self.ctl.control.lease
            try:
                flow = self.ctl.control.begin_flow(login.session, login.tab, 'login: ' + (login.account.label
                                                                                           if login.account else ''))
                login.details['_flow'] = flow
                # A lease the login took for its flow goes with it; one the requester held before stays.
                login.details['_took_lease'] = self.ctl.control.lease is not lease
                return flow
            except Refused as r:
                if r.code not in ('lease_held', 'credential_flow') or loop.time() >= deadline:
                    raise
            await events.wait(seq, ['lease', 'control'], max(0.1, min(5.0, deadline - loop.time())))

    def _end_flow(self, login: Login):
        flow = login.details.pop('_flow', None)
        if flow is not None:
            flow.end()
            if login.details.pop('_took_lease', False):
                with contextlib.suppress(Refused):
                    self.ctl.control.release(login.session)

    async def _segment(self, login: Login, page: Page, asks: str, allowed: dict, after_submit: bool = False) -> str:
        """Fill what the page asks for, submit it once and see what the page does. Returns the step submitted, or
        raises the login's end. The submit is Enter in the step's own field (the password, or the chosen username on a
        username step): no other field is filled or gets Enter (#336)."""
        if asks == 'code':
            return await self._code(login, page, allowed)
        self._state(login, 'filling')
        password = page.usable('password', allowed)
        target = password[0] if password else _pick_username(page.login_username(allowed, after_submit), login_form=False)
        if asks == 'password' and not allowed[target['origin']].has_password:
            # A password comes only from the account whose frame asks for one: an SSO account's own page asking for a
            # password it does not have is not filled at all (its username neither).
            owner = allowed[target['origin']]
            raise Ended('refused', 'no_password', owner.label + ' has no saved password for ' + str(target['origin'])
                        + ' (sign-in method ' + owner.auth + '): OS does not fill it.')
        if asks == 'password' and login.entry_ref is not None \
                and login.entry_ref not in allowed[target['origin']].entries:
            # The entry named is the other account's (the identity provider's, or the reverse): this page's password
            # would be that account's Default, which is not what the login was asked to use. Nothing is filled.
            owner = allowed[target['origin']]
            raise Ended('refused', 'unknown_entry', 'This page (' + str(target['origin']) + ') asks for the password of '
                        + owner.label + ', and entry ' + login.entry_ref + ' is not one of its entries. Nothing was '
                        'filled.')
        username = None
        if asks == 'password':
            username = page.username_for(target, allowed)
            _unsafe_form(target)
        else:
            username = target
        if page.two_login_boxes(allowed, username, target):
            raise Ended('unknown' if after_submit else 'refused', 'ambiguous_dialog', 'A dialog on this page asks for a '
                        'password, and there is another login box beside it; one of them may be hidden. OS does not '
                        'choose between them: nothing was filled in this step. If the dialog is open and not needed, '
                        'close it and call again. Otherwise report to the lead: this sign-in needs hand steps.')
        for f in (username, target):
            if f is not None:
                await self._certificate(f, login.session.principal.kind)
            refusal = lan_refusal(f, allowed[f['origin']].alias) if f is not None else None
            if refusal is not None:
                raise refusal               # before the vault is asked and before anything is filled
        flow = await self._flow(login)
        if username is not None:
            await self._fill(login, flow, page, username, allowed[username['origin']], 'USERNAME',
                             optional=asks == 'password')
        if asks == 'password':
            await self._fill(login, flow, page, target, allowed[target['origin']], 'PASSWORD')
        await self._submit_and_settle(login, flow, page, target, asks)
        return asks

    async def _certificate(self, field: dict, principal: str) -> dict:
        try:
            return await self.ctl.certs.for_fill(field, principal)
        except Refused as r:
            raise Ended('refused', r.code, str(r)) from None

    async def _fill(self, login: Login, flow, page: Page, field: dict, account: Account | None, what: str, *,
                    value: str | None = None, optional: bool = False):
        """One value straight from the vault (or the owner's code) into page.fill_secret. A password is
        the account's Default, or the entry the login names when it is this account's."""
        used = None
        if value is None:
            named = login.entry_ref if what == 'PASSWORD' and login.entry_ref in account.entries else None
            request = {'operation': 'pm.fill', 'alias': account.alias, 'account': account.path, 'field': what,
                       'origin': field['origin'], **({'entry': named} if named else {}),
                       **({'browser_login': True} if what == 'PASSWORD' else {})}
            try:
                got = await self.ctl.broker.call(request, on_behalf=login.session.principal.kind)
            except s.Coded as e:
                if e.code == 'absent' and optional:
                    return
                if e.code == 'absent':
                    raise Ended('refused', 'no_' + what.lower(), account.label + ' has no saved ' + what.lower()
                                + '; nothing was filled.') from None
                if e.code == 'login_failed_before' and what == 'PASSWORD':
                    details = (ce_pm_api.login_failure_details(e.entry, e.at)
                               if isinstance(e, s.LoginFailedBefore) else None) or {}
                    entry_id = details.get('failed_entry')
                    when = short_time(details.get('failed_at'), self.wall())
                    who = ('Password entry ' + entry_id) if entry_id else 'This password entry'
                    at = (' at ' + when) if when else ''
                    raise Ended('refused', 'login_failed_before',
                                who + ' already failed login' + at + '. The password stayed in the Password Manager. '
                                'To continue, ' + ce_pm_api.FAILED_LOGIN_FIX, **details) from None
                raise Ended('unavailable' if e.code in ('unavailable', 'busy', 'rate_limited', 'not_bound') else 'refused',
                            'vault_' + e.code) from None
            value = got.get('value') if isinstance(got, dict) else None
            if what == 'PASSWORD':
                entry = got.get('entry') if isinstance(got, dict) and isinstance(got.get('entry'), str) else None
                if named is not None and entry != named:
                    value = None            # not the entry asked for: never filled
                used = {'id': entry, 'default': got.get('default') is True} if entry else None
            got = None
            if not isinstance(value, str) or not value:
                value = None
                raise Ended('unavailable', 'vault_malformed')

        def tried():
            # The page may hold this entry's password now: the result names it, and pm.login_result records the
            # login's outcome for it, whatever happens next. An engine refusal that wrote nothing used no entry.
            if used is not None:
                login.entry = used
                login.used.append((account, used['id']))
        ids = {'target_id': login.tab, 'frame_id': field['frame_id'], 'backend_node_id': field['backend_node_id'],
               'expected_origin': field['origin'], 'loader_id': field['loader_id']}
        if what == 'CODE' and field.get('transparent_otp') is True:
            ids['transparent_otp'] = True
        sent = False
        try:
            async def put():
                nonlocal sent
                certificate = await self._certificate(field, login.session.principal.kind)
                flow.check()
                sent = True
                return await self.ctl.engine.call('page.fill_secret', {**ids, **certificate, 'value': value}, timeout=30)
            await flow.step(put)
        except asyncio.CancelledError:
            if sent and what == 'CODE':
                login.unsubmitted.append(ids)
            raise
        except EngineError as e:
            if e.kind == 'refused' and e.reason == 'not_filled':
                # The text went in, but the field did not take all of it (a maxlength cut it, say): part of the value
                # may be there. It is handled as a fill that was not submitted, then emptied.
                tried()
                login.unsubmitted.append(ids)
                raise Ended('refused', 'fill_not_filled', 'The field did not take the whole value (the site may allow '
                            'fewer characters than the saved one has). OM Browser empties what it filled; nothing was '
                            'submitted.') from None
            if e.kind == 'refused':
                if e.reason in ('certificate_pending', 'certificate_unaccepted', 'certificate_unknown'):
                    raise Ended('refused', e.reason, 'The document certificate could not authorize this fill ('
                                + e.reason + '); nothing more was filled.') from None
                if e.reason in ('navigated', 'origin_mismatch', 'target_gone'):
                    raise Ended('invalidated', e.reason, 'The page changed under the fill: nothing was filled.') from None
                raise Ended('refused', 'fill_' + e.reason, 'The field could not be filled (' + e.reason + ').') from None
            tried()
            if what == 'CODE':
                login.unsubmitted.append(ids)
            raise Ended('unknown', 'fill_failed') from None
        except (EngineUnavailable, TimeoutError):
            tried()
            if what == 'CODE':
                login.unsubmitted.append(ids)
            raise Ended('unknown', 'fill_lost', 'The fill was sent but its answer was lost. Look at the page before trying again.') from None
        finally:
            value = None
        tried()
        login.unsubmitted.append(ids)
        flow.check()
        login.steps.append({'step': what.lower(), 'origin': field['origin'],
                            'frame': 'main' if field['frame_id'] == login.tab else 'frame'})

    async def _submit_and_settle(self, login: Login, flow, page: Page, field: dict, step: str):
        """Submit once (Enter in the field), then wait for the page to show what happened."""
        ids = {'target_id': login.tab, 'frame_id': field['frame_id'], 'backend_node_id': field['backend_node_id'],
               'expected_origin': field['origin'], 'loader_id': field['loader_id']}
        if step == 'code' and field.get('transparent_otp') is True:
            ids['transparent_otp'] = True
        self._state(login, 'submitted')
        try:
            # Enter while the tab is shown, the form's own submit control while it is in the background (the engine
            # chooses: Chromium drops key events for a document that loaded in a background tab).
            got = await flow.step(lambda: self.ctl.engine.call('page.submit', ids, timeout=30))
            if isinstance(got, dict) and got.get('get_stopped') is True:
                # CE's guard (page.fill_secret) stopped a native GET submission no page handler cancelled, or emptied
                # its password entries (VIEWER2-1): not submitted, so what was filled is emptied.
                raise Ended('refused', 'get_form', 'This login form sends its fields in the address (method GET): OS '
                            'stopped the submission, so the password never went into the address or the history. OS '
                            'empties what it filled.')
            method = got.get('method') if isinstance(got, dict) and got.get('method') in ('enter', 'control') else None
            login.steps.append({'step': 'submit', 'origin': field['origin'], **({'method': method} if method else {})})
        except EngineError as e:
            if e.kind == 'refused' and e.reason == 'background_tab':
                raise Ended('refused', 'submit_background_tab', 'The tab is in the background and its form has no submit '
                            'button OS can press there. Bring the tab to the front, then call browser_login again; '
                            'OS empties the fields it filled.') from None
            if e.kind == 'refused' and e.reason not in ('navigated', 'target_gone'):
                raise Ended('refused', 'submit_' + e.reason, 'The form could not be submitted (' + e.reason + ').') from None
            # navigated: the page went on by itself after the fill (an auto-submit); failed: it may have gone out.
            login.steps.append({'step': 'submit', 'origin': field['origin'], 'note': e.reason})
        except (EngineUnavailable, TimeoutError):
            login.steps.append({'step': 'submit', 'origin': field['origin'], 'note': 'answer_lost'})
        login.unsubmitted.clear()
        self._state(login, 'verifying')
        change, after = await self._settle(login, page, field)
        if change == 'error':
            raise Ended('failure', 'code_rejected' if step == 'code' else 'error_shown')
        if change == 'unchanged':
            if after.signals.get('captcha') is True:
                # A CAPTCHA kept the submit from going through: the owner solves it (and submits) in the viewer.
                await self._human(login, after, 'captcha', login.account)
                return
            raise Ended('unknown', 'no_change', 'The page did not change within ' + str(int(STEP_TIMEOUT))
                        + ' s after the submit. Look at it before doing anything else.')

    async def _settle(self, login: Login, before: Page, field: dict) -> tuple:
        """('navigated' | 'changed' | 'error' | 'unchanged', the page) after a submit. A change is a new document,
        a new error on the same one, the submitted field going away, or a new kind of login field appearing;
        a field that is only disabled while the site works (a spinner) is not one."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STEP_TIMEOUT
        kinds = {f.get('kind') for f in before.fields if f.get('visible') and f.get('enabled')}
        while True:
            await asyncio.sleep(POLL)
            try:
                page = await self._fields(login)
            except Ended as e:
                if e.signal != 'engine_unavailable' or loop.time() >= deadline:
                    raise
                continue
            if page.loader != before.loader:
                return 'navigated', page
            if page.errors > before.errors:
                return 'error', page
            present = any(f.get('backend_node_id') == field['backend_node_id'] and f.get('frame_id') == field['frame_id']
                          and f.get('visible') for f in page.fields)
            appeared = {f.get('kind') for f in page.fields if f.get('visible') and f.get('enabled')} - kinds
            if not present or appeared:
                return 'changed', page
            if loop.time() >= deadline:
                return 'unchanged', page

    # ---------- codes ----------

    async def _code(self, login: Login, page: Page, allowed: dict, *, code_only: bool = False) -> str:
        fields = page.usable('code', allowed)
        if fields[0].get('transparent_otp') is True:
            # The opacity exception always uses the exact-page code prompt, including after a password submit.
            _unsafe_form(fields[0])
            code_only = True
        account = allowed[fields[0]['origin']]
        same = [f for f in fields if f['frame_id'] == fields[0]['frame_id']
                and f.get('form_index') == fields[0].get('form_index')]
        for f in same:
            await self._certificate(f, login.session.principal.kind)
            refusal = lan_refusal(f, account.alias if account else ALIASES[0])
            if refusal is not None:
                raise refusal               # before TOTP is made or the owner is asked
        code = None
        if login.code_attempts >= 2:
            raise Ended('challenge', 'code_attempts_used', 'The code page is still there after a second code: nothing '
                        'more is asked or guessed.')
        login.code_attempts += 1
        if account and account.totp_auto and account.has_totp:
            # The flow first: once the code exists, nothing (another agent's lease) may delay its fill.
            await self._flow(login)
            try:
                got = await self.ctl.broker.call({'operation': 'pm.totp', 'alias': account.alias,
                                                  'account': account.path, 'origin': fields[0]['origin']},
                                                 on_behalf=login.session.principal.kind)
                code = got.get('code') if isinstance(got, dict) else None
                got = None
                login.totp = 'used'
            except s.Coded as e:
                login.totp = e.code             # clock_unsynchronized, refused, unavailable: the owner is asked
        if not isinstance(code, str) or not code:
            if login.code_requests >= 2:
                raise Ended('challenge', 'code_requests_used', 'The code page is still there after a fresh request: '
                            'nothing more is asked or guessed.')
            login.code_requests += 1
            if code_only:
                flow = await self._flow(login)
                await self._check_code_only(login, page, same[0])
                flow.check()
            else:
                self._end_flow(login)           # the regular code prompt waits without holding the browser
            self._state(login, 'waiting_code')
            challenge = self._challenge(page) if code_only else None
            wait = await self._register(login, 'code', account, page.loader, CODE_EXPIRY,
                                        origin=page.origin if code_only else None,
                                        device_number=challenge['number'] if challenge else None)
            delivery = await self._answer(login, wait)
            if delivery.decision == 'decline':
                raise Ended('declined', 'code_cancelled')
            code = delivery.value
            delivery = None
            # Bound to the document it was asked on: the relay checked it at delivery; check again now.
            now = await self._fields(login)
            if now.loader != page.loader:
                code = None
                raise Ended('invalidated', 'navigated', 'The tab navigated after the code was asked: it was not used.')
        try:
            if code_only and len(code) < 4:
                raise Ended('invalid_code', 'code_length', 'OS masks codes of at least four characters.')
            if code_only and not code.isprintable():
                raise Ended('invalid_code', 'code_characters', 'The code contains non-printing characters.')
            boxes = [f for f in same if f.get('max_length') == 1]
            if len(boxes) > 1:
                if len(code) != len(boxes):
                    raise Ended('invalid_code', 'code_length', 'The code has ' + str(len(code)) + ' characters; the '
                                'site has ' + str(len(boxes)) + ' boxes.')
                targets = list(zip(boxes, code))
            else:
                limit = same[0].get('max_length')
                if type(limit) is int and 0 < limit < len(code):
                    raise Ended('invalid_code', 'code_length', 'The code has ' + str(len(code)) + ' characters; the '
                                'site\'s field takes ' + str(limit) + '.')
                targets = [(same[0], code)]
            if any(ord(c) < 0x20 or ord(c) == 0x7f for c in code):
                raise Ended('invalid_code', 'code_characters', 'The code holds a line break or a control character.')
            self._state(login, 'filling')
            flow = await self._flow(login)
            if code_only:
                await self._check_code_only(login, page, same[0])
            for field, part in targets:
                await self._fill(login, flow, page, field, account, 'CODE', value=part)
            code = targets = None
            last = boxes[-1] if len(boxes) > 1 else same[0]
            try:
                await self._submit_and_settle(login, flow, page, last, 'code')
            except Ended as e:
                if code_only or e.outcome != 'unknown' or e.signal != 'no_change':
                    raise
                # Lost or unclear: look at the challenge again; ask once more only when it is still there.
                again = await self._fields(login)
                if again.loader == page.loader and again.usable('code', allowed) and again.errors == page.errors:
                    login.steps.append({'step': 'recheck', 'origin': page.origin})
                    return 'recheck'           # the next look may ask once more (code_attempts bounds it)
                raise
        finally:
            code = targets = None
        return 'code'

    # ---------- human-required steps ----------

    @staticmethod
    def _challenge(page: Page):
        try:
            return device_challenge(page.signals.get('device_challenge'))
        except AuthRefused:
            return None

    @classmethod
    def _challenge_key(cls, page: Page):
        challenge = cls._challenge(page)
        if challenge is None:
            return None, None
        # Normalize only timer values, never whole expiry lines: those can also carry instructions.
        # Whitespace joining covers split timers; the original exact quote stays intact for display.
        prompt = ' '.join(challenge['prompt'].split())
        prompt = re.sub(r'\b[0-9]+:[0-9]{2}(?::[0-9]{2})?\b', '<countdown>', prompt)
        prompt = re.sub(r'\b[0-9]+\s*(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|segundos?|minutos?)\b',
                        '<countdown>', prompt, flags=re.I)
        prompt = re.sub(r'(\b(?:expir(?:e[sd]?|ing|y|ation)|time left|remaining|countdown)\s*'
                        r'(?:(?:in|after)\s*)?(?:[:(-]\s*)?)[0-9]+\b', r'\1<countdown>', prompt, flags=re.I)
        prompt = re.sub(r'<countdown>(?:[\s.,]*(?:(?:and|y)\s*)?<countdown>)+', '<countdown>', prompt, flags=re.I)
        return challenge['number'], prompt

    async def _human(self, login: Login, page: Page, factor: str, account: Account):
        """A Telegram human-step card, with one replacement for a fresh device challenge; no new sign-in trigger."""
        self._end_flow(login)
        login.details['human_factor'] = factor
        events = self.ctl.control.events
        device = factor == 'device_approval'
        for attempt in range(2):
            challenge = self._challenge(page) if device else None
            challenge_key = self._challenge_key(page) if device else None
            if device:
                login.details['device_challenge'] = challenge
            self._state(login, 'waiting_human')
            wait = await self._register(login, 'human', login.allowed.get(page.origin, account), page.loader,
                                        HUMAN_EXPIRY, factor=factor if factor in ('passkey', 'device_approval', 'captcha')
                                        else 'other', challenge=challenge, origin=page.origin if device else None)
            seq = events.seq

            async def changed():
                mark = seq
                read_errors = 0
                while True:
                    for event in await events.wait(mark, ['control'], POLL if device else 60.0):
                        mark = max(mark, event['seq'])
                        if event.get('change') == 'epoch' and event.get('reason') == 'resume':
                            return None
                    if device:
                        try:
                            now = await self._fields(login)
                        except Ended as e:
                            # A read-only CDP observation can race a document update. Retry once, with the
                            # same wait still bound; disconnection, a lost tab and repeated errors end it.
                            if e.signal != 'engine_cdp_error' or read_errors:
                                raise
                            read_errors += 1
                            continue
                        read_errors = 0
                        if now.asks() == 'device_approval':
                            if now.origin != page.origin or now.origin not in login.allowed:
                                raise Ended('invalidated', 'origin_left')
                            if self._challenge_key(now) != challenge_key:
                                return now

            watcher = asyncio.create_task(changed())
            answered = asyncio.ensure_future(wait.future)
            fresh = None
            try:
                done, _ = await asyncio.wait({watcher, answered}, return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    fresh = watcher.result()
                    self.ctl.auth.cancel(wait.request_id, 'the device challenge changed' if fresh else
                                         'the owner resumed agents in the viewer')
                    login.wait['state'] = wait.state
                else:
                    try:
                        delivery = await self._answer(login, wait)
                    except Ended as e:
                        if not device or e.outcome != 'expired':
                            raise
                        now = await self._fields(login)
                        if now.origin != page.origin or now.asks() != 'device_approval' \
                                or self._challenge_key(now) == challenge_key:
                            raise
                        fresh = now
                    else:
                        if device and delivery.decision not in ('approve', 'decline'):
                            now = await self._fields(login)
                            login.details.update(human_answer=delivery.decision, device_challenge=self._challenge(now))
                            raise Ended('human_required', factor, 'The owner chose ' + delivery.decision
                                        + '. Read the page and offer only its actual alternatives; do not repeat the login.')
                        if delivery.decision != 'approve':
                            raise Ended('declined', 'human_cancelled')
                        if device:
                            now = await self._fields(login)
                            if now.asks() == 'device_approval' and self._challenge_key(now) != challenge_key:
                                fresh = now
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                if wait.state == 'pending':
                    self.ctl.auth.cancel(wait.request_id, 'the human step ended')
            if fresh is None:
                break
            if fresh.origin != page.origin or fresh.origin not in login.allowed:
                raise Ended('invalidated', 'origin_left')
            if attempt:
                raise Ended('human_required', factor, 'The device challenge changed again after one replacement. '
                            'Stopped; report the current page and wait.', device_challenge=self._challenge(fresh))
            page = fresh
        self._state(login, 'verifying')
        after = await self._look(login, settle=True)
        asks = after.asks()
        if asks == 'nothing':
            # Done is the owner's word that the step is finished, not that the login worked: a sign-out control, or a
            # page on the account's origins without an error that left the step, says so.
            if after.signals.get('signed_in') is True or (
                    after.origin in login.allowed and not after.errors
                    and (after.loader != page.loader or page.asks() in ('password', 'username', 'code'))):
                raise Ended('success', 'owner_finished')
            raise Ended('unknown', 'owner_finished_unclear', 'The owner is done, but the page does not show a sign-in. '
                        'Look at it before doing anything else.')
        if asks == 'code' and self.ctl.control.mode == 'agents':
            return
        raise Ended('human_required', factor, 'The site still needs the owner (' + factor + ').')

    # ---------- cleanup ----------

    async def _clear_unsubmitted(self, login: Login):
        """An aborted login empties the fields it filled and did not submit (best effort)."""
        filled, login.unsubmitted = list(login.unsubmitted), []
        if not filled:
            return
        cleared = 0
        for ids in filled:
            try:
                await self.ctl.engine.call('page.clear_field', ids, timeout=15)
                cleared += 1
            except (EngineError, EngineUnavailable, TimeoutError):
                pass
        login.details['cleared_fields'] = cleared
