"""The Password Manager's broker interface: who may call what, the request shapes, the refusal codes and the
pure rules every side shares (origins, private hosts, sites, paths, exact values).

The root secrets broker is the only process that opens the Password Manager's local store (ce_pm_store) or
reaches the Infisical `password-manager` project. Its clients are the CLI (ce_pm_cli), the OM Browser controller,
Hermes's typed rows and the Telegram relay. They all build requests from this module, and the broker checks them
against it, so one table says who may do what (docs/secure/SECRETS.md is the prose contract).

Callers are classified from the kernel only (ce_context.classify: uid, cgroup, NoNewPrivileges, the pinned
peer). No field of a request grants authority. The controller's `on_behalf` and a client's `label` are recorded
in the audit as labels, never as authority.

The broker client and the protected neighbour lookup use external state.
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import re
import socket
import unicodedata
import urllib.parse
from ce_context import ORCA_OWNER, ORCA_CONFINED
import ce_browser_instances as instances
import ce_neighbour
from types import SimpleNamespace

# ---------- principals ----------

OWNER = 'owner'                  # the owner's login shell (ORDINARY LOGIN SESSION)
OWNER_UI = 'owner_ui'            # the OM Browser controller acting for the owner's authenticated private UI
CONTROLLER = 'controller'        # the OM Browser controller acting for a login it performs for another principal
HERMES = 'hermes'                # Hermes's typed rows (CE GOVERNED ROOT STEP)
ADMIN_AGENT = 'admin_agent'      # CE ADMIN AGENT units: Hermes's internal owner.exec
ORCA_AGENT = 'orca_agent'        # Orca terminals and agents (trusted or pre-activation confined Orca)
CODING_WORKER = 'coding_worker'  # CE's sandboxed coding workers (CE CODING SANDBOX)
RELAY = 'relay'                  # the Telegram relay on its own broker socket: records a Telegram confirmation only

#: Agents: full control except the Default, which changes only on the owner's confirmation (OD5, OD14).
AGENTS = frozenset({HERMES, ADMIN_AGENT, ORCA_AGENT, CODING_WORKER})
#: Callers that change the Default directly: the owner's own changes (the controller only for owner_ui).
OWNERS = frozenset({OWNER, OWNER_UI})
#: Every principal that reads metadata, searches, reads values and writes (other than the Default).
READERS = OWNERS | AGENTS | {CONTROLLER}
WRITERS = OWNERS | AGENTS

#: ce_context.classify labels the broker serves, and the principal each one is. The controller is one mode;
#: whether it acts for owner_ui or for a login is its own `on_behalf` declaration (it is CE's root-installed code
#: in its own unit, trusted with owner-level Password Manager access, as before).
MODE_LOGIN = 'ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED'
MODE_ADMIN_AGENT = 'CE ADMIN AGENT — FULL OWNER PRIVILEGE'
MODE_CONTROLLER = 'CE BROWSER CONTROLLER'
MODE_NEIGHBOUR = 'NEIGHBOUR CONTROLLER'
CONTROLLER_MODES = frozenset({MODE_CONTROLLER, MODE_NEIGHBOUR})
MODE_ORCA = ORCA_OWNER
MODE_ORCA_CONFINED = ORCA_CONFINED
MODE_CODING = 'CE CODING SANDBOX'
MODE_ROOT_STEP = 'CE GOVERNED ROOT STEP — ROOT, ONE REQUESTED STEP'
MODE_RELAY = 'CE TELEGRAM RELAY'


#: Where systemd starts each served kind of unit. ce_context.classify matches some of these names anywhere in a
#: cgroup path; the Password Manager also requires the place, so a unit of the same name elsewhere (a user unit
#: named orca-serve.service, a nested cgroup) is served nothing.
ANCHORS = {
    MODE_LOGIN: re.compile(r'^(?:0::)?/user\.slice/user-[0-9]+\.slice/session-[^/]+\.scope(?:/|$)'),
    MODE_ADMIN_AGENT: re.compile(r'^(?:0::)?/ce\.slice/ce-workloads\.slice/ce-admin-[0-9a-f]{12}\.service(?:/|$)'),
    MODE_ORCA: re.compile(r'^(?:0::)?/ce\.slice/ce-workloads\.slice/orca-serve\.service(?:/|$)'),
    MODE_CODING: re.compile(r'^(?:0::)?/ce\.slice/ce-workloads\.slice/ce-agent-[0-9a-f]{12}\.service(?:/|$)'),
    MODE_ROOT_STEP: re.compile(r'^(?:0::)?/ce\.slice/ce-gov\.slice/ce-govr-[0-9a-f]{12}-[0-9]+\.service(?:/|$)'),
    MODE_CONTROLLER: re.compile(r'^(?:0::)?/ce\.slice/ce-browser\.slice/ce-browser-controller\.service(?:/|$)'),
    MODE_RELAY: re.compile(r'^(?:0::)?/system\.slice/ce-telegram-relay\.service(?:/|$)'),
}
ANCHORS[MODE_ORCA_CONFINED] = ANCHORS[MODE_ORCA]


def controller_instance(mode, cgroup=None):
    """The kernel-classified controller's instance for admission/audit, never a caller-supplied name."""
    if mode == MODE_NEIGHBOUR:
        return SimpleNamespace(name='neighbour', cert_window=False) if ce_neighbour.listed(cgroup) else None
    instance = instances.of_context(mode)
    if instance is None or mode != instance.controller_context:
        return None
    if cgroup is not None and (not isinstance(cgroup, str) or not ANCHORS[mode].search(cgroup.strip())):
        return None
    return instance


def certificate_window_allowed(mode, cgroup=None) -> bool:
    instance = controller_instance(mode, cgroup)
    return bool(instance and instance.cert_window)


def principal(mode: str, cgroup: str, on_behalf: str | None = None) -> str | None:
    """The principal of a classified peer, or None when the Password Manager serves it nothing (the ce-hermes
    account, the browser and its native host, typed executor steps, ambiguous contexts, a served name in the wrong
    place). The broker checks the uid and NoNewPrivileges that go with each mode before it asks (j3w1 for every
    mode but the root step, which is uid 0, and the relay, which is uid ce-telegram on the relay socket only)."""
    if mode == MODE_NEIGHBOUR:
        return CONTROLLER if ce_neighbour.listed(cgroup) else None
    anchor = ANCHORS.get(mode)
    if anchor is None or not isinstance(cgroup, str) or not anchor.search(cgroup.strip()):
        return None
    if mode == MODE_LOGIN:
        return OWNER
    if mode == MODE_ADMIN_AGENT:
        # Hermes's owner.exec units and the owner's admin agents are the same kernel class (ce-admin-<12 hex>,
        # ce_agent.unit_argv); a client may add its own audit label, which grants nothing.
        return ADMIN_AGENT
    if mode in (MODE_ORCA, MODE_ORCA_CONFINED):
        return ORCA_AGENT
    if mode == MODE_CODING:
        return CODING_WORKER
    if mode == MODE_ROOT_STEP:
        return HERMES
    if mode in CONTROLLER_MODES:
        return OWNER_UI if on_behalf == OWNER_UI else CONTROLLER
    if mode == MODE_RELAY:
        return RELAY
    return None


# ---------- operations ----------
# Each operation: exactly these fields (required, optional) and the principals it serves. pm.write's and
# pm.propose's per-kind fields are below. The broker refuses any other field before reading the store.

COMMON_OPTIONAL = frozenset({'label', 'on_behalf'})   # label: a client's own note for the audit (terminal, task)
OPERATIONS = {
    # Metadata, never a value or a note: every account of a partition with its history entries' ids, sources,
    # dates and last login outcomes, its Default, sync state, certificate exceptions and last use; pending
    # proposals; the store's status. Also the legacy fields the 4.4 private UI reads (record, versions,
    # has_password, has_totp, names).
    'pm.tree': ({'alias'}, set(), READERS),
    'pm.accounts': ({'alias'}, {'origin', 'path'}, READERS),       # the restricted rows logins resolve from
    'pm.search': ({'alias', 'query'}, set(), READERS),             # searches notes too, never returns one (#1361)
    'pm.status': (set(), set(), READERS),                          # the store, adoption, backup, pending work
    'pm.audit': ({'alias'}, {'account', 'limit'}, READERS),
    'pm.removed': ({'alias'}, set(), READERS),
    # One proposal's state, never a value, except `values: true` for the owner's UI only: the pending proposal's old
    # and new passwords as one snapshot (the new one may be held in the proposal, never yet in the history) for its
    # card (PR B, review B7).
    'pm.proposal': ({'alias', 'proposal'}, {'values'}, READERS),
    # A value: PASSWORD (the Default unless `entry` names a history entry), TOTP_SEED, NOTE, USERNAME or ACCOUNT;
    # by name ([CATEGORY_]SERVICE_ACCOUNT_FIELD) or by account (path or id) and field, exactly one form.
    'pm.get': ({'alias'}, {'name', 'account', 'field', 'entry'}, READERS - {CONTROLLER}),
    'pm.fill': ({'alias', 'account', 'field', 'origin'}, {'entry', 'browser_login'}, frozenset({CONTROLLER, OWNER_UI})),
    'pm.totp': ({'alias', 'account', 'origin'}, set(), frozenset({CONTROLLER})),
    'pm.login_result': ({'alias', 'account', 'entry', 'outcome'}, set(), frozenset({CONTROLLER})),
    'pm.write': ({'alias', 'action', 'account'}, None, WRITERS),  # fields per action: WRITE_FIELDS
    'pm.propose': ({'alias', 'account', 'kind'}, None, AGENTS),   # fields per kind: PROPOSE_FIELDS
    'pm.confirm': ({'alias', 'proposal', 'decision', 'binding', 'channel'}, {'evidence'},
                   frozenset({RELAY, OWNER_UI})),
    'pm.import': ({'alias', 'mode', 'csv_b64'}, {'preview_sha256'}, WRITERS),
    'pm.resolve': ({'alias', 'names'}, {'all'}, READERS),         # bulk sync names -> accounts
    'pm.sync': ({'alias', 'account', 'action'}, set(), WRITERS),  # one account: SYNC_ACTIONS
    # Any writer purges named removed items, all or nothing; never a moving "everything removed" target (#289).
    'pm.purge': ({'alias', 'items'}, set(), WRITERS),
    # Private-host certificate exceptions (R12 c, PR B). An exception belongs to one account and names a private host
    # among that account's origins and the SHA-256 of the leaf certificate's DER that was accepted. accept needs
    # `sha256` (64 lowercase hex) and may carry `error` (Chromium's net error name); revoke drops every exception of
    # that host from the account. The controller may accept for the agent whose tab shows the certificate.
    'pm.cert': ({'alias', 'account', 'action', 'host'}, {'sha256', 'error'}, WRITERS | {CONTROLLER}),
    # Whether any account of either partition holds an exception for exactly this host and leaf: {accepted: bool}.
    'pm.cert_check': ({'host', 'sha256'}, set(), frozenset({CONTROLLER, OWNER_UI})),
    # A single-use broker permit orders window writes independently of socket/service start order. prepare binds
    # a new permit to host/leaf; open consumes it before writing; close retires it even before open arrives.
    # Startup reset retires every old permit and closes policy before acknowledging. Per-state fields are checked
    # again in op_cert_window; no caller besides the classified controller can reach this protocol.
    'pm.cert_window': ({'state'}, {'host', 'sha256', 'permit'}, frozenset({CONTROLLER, OWNER_UI})),
}

#: pm.write: what each action takes beside alias, action and account (required, optional). `expected_version` is
#: the account's revision as pm.tree showed it; a different revision is a `conflict` and nothing is written.
WRITE_FIELDS = {
    # 4.4 actions, kept: add_account may now carry the first password (not a Default change).
    'add_account': ({'record'}, {'value_b64'}),
    'set': ({'field', 'value_b64'}, {'expected_version', 'acknowledge_unknown'}),
    'meta': ({'changes'}, {'expected_version', 'acknowledge_unknown'}),
    'remove_field': ({'field'}, {'expected_version', 'acknowledge_unknown', 'successor'}),
    'remove_account': (set(), {'acknowledge_unknown'}),
    'move_account': ({'to'}, {'acknowledge_unknown'}),
    # New in 4.5.
    'add_entry': ({'value_b64'}, {'as_default', 'expected_version'}),
    'remove_entry': ({'entry'}, {'successor', 'expected_version'}),
    'set_default': ({'entry'}, {'expected_version'}),
    'allow_retry': ({'entry', 'failed_at'}, {'failure_id', 'expected_version'}),
    'note': ({'note_b64'}, {'expected_version'}),                  # note_b64 null clears the note
    'restore': ({'item'}, set()),                                  # account is the removed item's account id
}
WRITE_BASE = frozenset({'operation', 'alias', 'action', 'account'})
WRITE_OPTIONAL = frozenset(f for required, optional in WRITE_FIELDS.values() for f in required | optional)

#: pm.propose kinds and their fields. Every proposal names the old entry (the current Default, possibly a
#: provisional one) and the new entry (or none, when the account's last password goes).
PROPOSE_FIELDS = {
    'switch': ({'entry'}, set()),                  # make an existing history entry the Default
    'add_default': ({'value_b64'}, set()),         # a new password, held in the proposal; joins the history as the
                                                   # Default only when the owner confirms
    'remove_default': (set(), {'successor'}),      # remove the Default; successor required while others remain
    'confirm_provisional': (set(), {'entry'}),     # confirm the provisional Default, or replace it with `entry`
}
DECISIONS = ('confirm', 'decline')
CHANNELS = ('telegram', 'ui')
#: The binding a confirmation carries; it must equal the proposal's exactly.
BINDING_FIELDS = frozenset({'account', 'old_entry', 'new_entry', 'nonce'})
#: seed-on and seed-off are a marked account's own switch for its TOTP seed, off until someone turns it on (#1252).
SEED_ACTIONS = ('seed-on', 'seed-off')
SYNC_ACTIONS = ('on', 'off', 'now') + SEED_ACTIONS
IMPORT_MODES = ('preview', 'apply')
CERT_ACTIONS = ('accept', 'revoke')
CERT_WINDOW_STATES = ('prepare', 'open', 'close', 'reset')

# ---------- vocabularies ----------

#: Where a history entry came from.
SOURCES = ('import', 'owner', 'owner_ui', 'browser_save', 'infisical', 'adopted', HERMES, ADMIN_AGENT, ORCA_AGENT,
           CODING_WORKER)
#: Proposal states. pending -> applied | declined | expired | stale. A definitively recorded relay rate limit
#: removes the never-delivered proposal, with no UI fallback; undelivered remains readable in legacy stores.
PROPOSAL_STATES = ('pending', 'applied', 'declined', 'expired', 'stale', 'undelivered')
#: One result per account for marking, unmarking, sync now and every follow-up (R6).
SYNC_OUTCOMES = ('unchanged', 'added', 'updated', 'removed', 'unavailable', 'rate_limited', 'conflict', 'refused',
                 'unknown')
SYNC_FAILURES = frozenset({'unavailable', 'rate_limited', 'conflict', 'refused', 'unknown'})
#: pm.login_result: the controller's outcome word for a login that filled a password entry (signed_in and
#: no_login_form never fill one).
LOGIN_OUTCOMES = ('success', 'failure', 'challenge', 'human_required', 'declined', 'expired', 'invalidated',
                  'cancelled', 'unavailable', 'invalid_code', 'refused', 'unknown')
#: The nonsecret ACCOUNT record sync writes (OD9): schema 2, never notes, TOTP, history, exceptions or audit. The
#: note and an opted-in TOTP seed are keys of their own (ce_pm_sync.MANAGED).
SYNCED_ACCOUNT_FIELDS = ('schema_version', 'id', 'label', 'service', 'username', 'origins', 'login_url', 'auth')
AUTH = ('password', 'sso', 'passkey', 'other')
FIELDS = ('PASSWORD', 'TOTP_SEED', 'NOTE', 'USERNAME', 'ACCOUNT')

#: Refusal codes a pm.* answer may carry ({"ok":false,"code":...}); fixed words, never a value. The 4.4 codes stay.
CODES = frozenset({
    'not_on_this_instance',
    'refused', 'unavailable', 'busy', 'not_bound', 'conflict', 'exists', 'absent', 'ambiguous', 'rate_limited',
    'foreign_keys', 'malformed', 'unknown_outcome', 'unresolved_unknown', 'readback_mismatch', 'clock_unsynchronized',
    # 4.5
    'confirmation_required', 'proposal_pending', 'proposal_limit', 'proposal_expired', 'proposal_stale', 'proposal_used',
    'binding_mismatch', 'relay_unavailable', 'too_long', 'duplicate_value', 'store_missing', 'store_corrupt',
    'store_newer', 'store_not_initialized', 'too_large', 'not_found', 'not_utf8', 'no_valid_row', 'move_pending',
    'replaces_account',
    # PR B: a certificate exception's named host must resolve to private addresses only (review B5).
    'address_public', 'address_unknown',
    # R7.4: guarded browser_login PASSWORD fill refused because the selected entry's last_login failed.
    'login_failed_before',
})
FAILED_LOGIN_FIX = ("the owner adds a new entry or names another; "
                    "the outcome, signal and message are in the first worker's report.")

MESSAGES = {
    'not_on_this_instance': 'Certificate policy windows are available only on OM Browser.',
    'confirmation_required': ('Propose it with omctl secrets default ... apply. Keep both passwords out of agent chat. '
                              'Report the account, proposal ID and actual confirmation channels. Only the owner confirms, '
                              'on the private UI\'s Passwords page or in OS\'s Telegram message when delivered. '
                              'Nothing was written.'),
    'proposal_pending': 'This account already has a Default change waiting for the owner; nothing was proposed.',
    'proposal_limit': ('Ten Default changes are already waiting for the owner across both partitions and all '
                       'channels; nothing was proposed. Wait for an answer or expiry before proposing again.'),
    'proposal_expired': 'The proposal expired before the owner answered; nothing changed.',
    'proposal_stale': 'The Default or an entry changed since the proposal; nothing changed. Propose again.',
    'proposal_used': 'That confirmation was already used; nothing changed.',
    'binding_mismatch': 'The confirmation is for another account, entry or proposal; nothing changed.',
    'relay_unavailable': ('OS could not show the proposal in Telegram. Check its state and channels; a pending '
                          'UI-only proposal waits on the Passwords page.'),
    'too_long': ('The old and new passwords do not fit in one Telegram message. Check the proposal\'s state and '
                 'channels; a pending UI-only proposal waits on the Passwords page.'),
    'rate_limited': ('This request was rate-limited; nothing was changed. Wait before retrying; open requests may '
                     'need an answer or expiry.'),
    'duplicate_value': 'The account already holds that password in its history; nothing was written.',
    'store_missing': ('The Password Manager store is missing although it was set up; OS does not replace it. '
                      'Restore it from a backup (docs/secure/SECRETS.md).'),
    'store_corrupt': 'The Password Manager store failed its integrity check; OS does not replace it. Restore it.',
    'store_newer': 'The Password Manager store is from a newer release; install that release again.',
    'store_not_initialized': 'The Password Manager store is not set up yet: sudo omctl secrets adopt apply.',
    'too_large': 'The file or value exceeds its documented limit; nothing was read or written.',
    'not_found': 'No account matches that name.',
    'not_utf8': 'The file is not UTF-8 text; nothing was imported. Export it again as CSV (UTF-8).',
    'no_valid_row': 'The file has no row that can be imported; nothing was imported.',
    'address_public': ('That name resolves to an address outside the private ranges, so it is not a private host: '
                       'no certificate exception applies to it. Nothing was accepted or opened.'),
    'address_unknown': ('That name does not resolve here, so OS cannot tell that it is on the private network. '
                        'Nothing was accepted or opened.'),
    'move_pending': ('An earlier move of this account has not finished in Infisical; nothing moved. Finish it first: '
                     'omctl secrets sync now ALIAS ACCOUNT apply.'),
    'replaces_account': ('Another live account fills here (this username at this site, or one edited away or '
                         'moved from this site or path in the last 30 days), or this would choose which password a '
                         'login fills. Nothing was written. Restore it (omctl secrets restore) and propose, or ask '
                         'the owner.'),
    'login_failed_before': 'That password entry already failed login. To continue, ' + FAILED_LOGIN_FIX,
}

# ---------- limits ----------

MAX_PASSWORD = 4096                  # UTF-8 bytes of one password
MAX_NOTE = 16384                     # UTF-8 bytes of one note (Chromium-family exports cap notes at 1000 chars)
MAX_HISTORY = 100                    # entries per account, removed ones not counted
MAX_PENDING_PROPOSALS = 10           # broker-wide, both partitions and all delivery channels; legacy stores stay valid
MAX_ACCOUNTS = 5000                  # per partition
MAX_CSV = 1024 * 1024                # bytes of one imported file: thousands of rows, while the broker's
                                     # instance (MemoryMax=128M) stays well inside its limit with a full partition
MAX_CSV_RECORDS = 10_000             # CSV records of one file, the header included: a file of tiny records stays
                                     # inside MemoryMax too (4.5.0 review F6)
MAX_REFUSED_LISTED = 200             # refused rows an import answer lists by number; counts.rows_refused has them all
MAX_REQUEST = 4096                   # every request but these:
MAX_PURGE_ITEMS = 1000               # removed items one pm.purge names
MAX_REQUEST_BY_OP = {'pm.write': 64 * 1024, 'pm.propose': 16 * 1024, 'pm.confirm': 8 * 1024, 'pm.purge': 32 * 1024,
                     'pm.import': 4 * ((MAX_CSV + 2) // 3) + 4096}
MAX_RESPONSE = 16 * 1024 * 1024    # a full partition's tree (MAX_ACCOUNTS accounts) fits with room for long histories
PROPOSAL_EXPIRY_S = 900              # a Default proposal waits 15 minutes for the owner
CERT_WINDOW_S = 60                   # the longest a certificate policy window stays open
MAX_CERT_EXCEPTIONS = 64             # per account
#: The one managed-policy file the broker writes, beside OM Browser's own policy, and the only key it may hold.
CERT_WINDOW_FILE = '/etc/ce-dev/browser-policies/ce-cert-window.json'
CERT_WINDOW_KEY = 'SSLErrorOverrideAllowedForOrigins'
RECOVERY_DAYS = 30                   # removed accounts and entries stay restorable at least this long

# ---------- exact values ----------


def checked_text(value, limit=MAX_PASSWORD, *, allow_empty=False):
    """UTF-8 text without NUL within `limit` bytes; lone surrogates are refused, never altered. Raises ValueError
    with a fixed message (the caller maps it to a code); the value is never part of an error."""
    valid = isinstance(value, str) and (allow_empty or bool(value)) and '\x00' not in value
    size = None
    if valid:
        try:
            size = len(value.encode('utf-8'))
        except UnicodeEncodeError:
            valid = False
    if not valid:
        raise ValueError('A value is nonempty UTF-8 text without NUL.')
    if size > limit:
        raise ValueError('A value exceeds its limit.')
    return value


def to_b64(value) -> str:
    """Base64 of a value's exact UTF-8 bytes, as requests and the propose and reveal answers carry it (pm.get and
    pm.fill answer an exact JSON string: JSON escapes are exact, and NUL and lone surrogates are refused)."""
    return base64.b64encode(value.encode('utf-8')).decode('ascii')


def from_b64(text, limit=MAX_PASSWORD, *, allow_empty=False) -> str:
    """The exact text of canonical base64; ValueError for anything else (noncanonical, not UTF-8, NUL, too long)."""
    if not isinstance(text, str) or len(text) > 4 * ((limit + 2) // 3) + 4:
        raise ValueError('Invalid value encoding.')
    value = None
    try:
        raw = base64.b64decode(text.encode('ascii'), validate=True)
        if base64.b64encode(raw).decode('ascii') == text:
            value = raw.decode('utf-8')
    except (binascii.Error, UnicodeError, ValueError):
        value = None                 # a UnicodeDecodeError holds the bytes: refused below, outside this except
    raw = None
    if value is None:
        raise ValueError('Invalid value encoding.')
    return checked_text(value, limit, allow_empty=allow_empty)


# ---------- private hosts and origins (R12) ----------

PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',   # RFC 1918
    '169.254.0.0/16',                                  # IPv4 link-local
    'fd00::/8',                                        # IPv6 unique local, the locally assigned half
    'fe80::/10',                                       # IPv6 link-local
))
#: Names whose address is checked at fill time: it must be private then.
PRIVATE_SUFFIXES = ('.local', '.lan', '.home.arpa')
LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
DNS_NAME = re.compile(r'(?:' + LABEL + r'\.)*' + LABEL + r'\Z')
DEV_LOCAL_HOSTS = ('localhost', '127.0.0.1')


def private_address(text) -> bool:
    """Whether an address literal is in R12's private ranges. Everything else is public, the tailnet's
    100.64.0.0/10 included; a zone index (fe80::1%eth0) is never accepted."""
    if not isinstance(text, str) or '%' in text:
        return False
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in PRIVATE_NETWORKS if network.version == address.version)


def private_name(host) -> bool:
    """A DNS name ending in .local, .lan or .home.arpa (its address is checked when a page is filled)."""
    return (isinstance(host, str) and DNS_NAME.fullmatch(host) is not None
            and any(host.endswith(suffix) and len(host) > len(suffix) for suffix in PRIVATE_SUFFIXES))


def private_host(host) -> bool:
    """R12: a private address literal (IPv6 without brackets) or a private-network name."""
    return private_address(host) or private_name(host)


def private_resolution(host, port=443) -> list:
    """The addresses a private host is reached at, every one private (R12: .local, .lan and .home.arpa names that
    resolve to the private ranges). ValueError('unknown') when a name does not resolve, ValueError('public') when any
    address it resolves to is outside the ranges: a .lan name pointed at a public server is no private host (PR B
    review B5). An address literal is its own answer."""
    if private_address(host):
        return [host]
    if not private_name(host):
        raise ValueError('public')
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ValueError('unknown') from None
    addresses = sorted({info[4][0] for info in infos})
    if not addresses:
        raise ValueError('unknown')
    if not all(private_address(a) for a in addresses):
        raise ValueError('public')
    return addresses


def _host_of(netloc: str):
    """(host, port text, bracketed) of a canonical netloc, or None."""
    if netloc.startswith('['):
        end = netloc.find(']')
        if end < 0:
            return None
        host, rest = netloc[1:end], netloc[end + 1:]
        if rest and not rest.startswith(':'):
            return None
        return host, rest[1:] if rest else '', True
    host, sep, port = netloc.partition(':')
    return host, port if sep else '', False


def checked_origin(origin, partition='prod'):
    """A canonical origin an account may fill on, else ValueError:

    - https://HOST[:PORT]: a lowercase DNS name or IPv4 literal, or a bracketed IPv6 literal (canonical form);
    - http://HOST[:PORT] only for a private host: a private IPv4 or IPv6 literal, or a .local/.lan/.home.arpa name;
    - http://localhost and http://127.0.0.1 in the dev partition only (the 4.4 rule).

    No path, user, query, trailing dot, default port (443/80) or zone index; nothing is normalized here."""
    if not isinstance(origin, str) or len(origin) > 300:
        raise ValueError('Invalid origin.')
    scheme, sep, netloc = origin.partition('://')
    if not sep or scheme not in ('https', 'http') or not netloc or any(c in netloc for c in '/?#@ \\'):
        raise ValueError('An origin is https://HOST[:PORT], or http:// for a private host.')
    parts = _host_of(netloc)
    if parts is None:
        raise ValueError('Invalid origin.')
    host, port, bracketed = parts
    if port and (not re.fullmatch(r'[1-9][0-9]{0,4}', port) or int(port) > 65535
                 or port == ('443' if scheme == 'https' else '80')):
        raise ValueError('An origin names no default or invalid port.')
    if bracketed:
        try:
            address = ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError('Invalid IPv6 literal.') from None
        if str(address) != host or '%' in host:
            raise ValueError('An IPv6 literal is in canonical lowercase form, without a zone.')
        if scheme == 'http' and not private_address(host):
            raise ValueError('Plain http only for private hosts.')
        return origin
    if not DNS_NAME.fullmatch(host):
        raise ValueError('A host is a lowercase DNS name or an address literal.')
    literal = re.fullmatch(r'[0-9]+(?:\.[0-9]+){3}', host) is not None
    if literal:
        try:
            canonical = str(ipaddress.IPv4Address(host))
        except ValueError:
            raise ValueError('Invalid IPv4 literal.') from None
        if canonical != host:
            raise ValueError('An IPv4 literal is in canonical form.')
    if scheme == 'http':
        if partition == 'dev' and host in DEV_LOCAL_HOSTS:
            return origin
        if not (private_address(host) if literal else private_name(host)):
            raise ValueError('Plain http only for private hosts.')
    return origin


def origin_host(origin) -> str:
    """The host of a checked origin, without brackets or port."""
    host, _, _ = _host_of(origin.partition('://')[2])
    return host


def site_of(url, partition='prod') -> dict:
    """How an imported or saved site is kept (R3, R12): {'kind', 'origin', 'text'}. kind is `https` or
    `private_http` (both give a fill origin), `public_http` or `non_web` (kept as text with no fill origin), or
    `invalid`. The origin is canonicalized: lowercase host, IDNA, IPv4 dotted-decimal, compressed IPv6, no default
    port. Nothing is guessed: a URL that does not parse cleanly is text only."""
    text = url if isinstance(url, str) else ''
    try:
        parts = urllib.parse.urlsplit(text)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port
    except ValueError:
        return {'kind': 'invalid', 'origin': None, 'text': text}
    if scheme not in ('http', 'https'):
        return {'kind': 'non_web' if scheme else 'invalid', 'origin': None, 'text': text}
    if not host or parts.username is not None or parts.password is not None:
        return {'kind': 'invalid', 'origin': None, 'text': text}
    try:
        address = ipaddress.ip_address(host)
        literal = '[' + str(address) + ']' if address.version == 6 else str(address)
    except ValueError:
        try:
            literal = host.rstrip('.').encode('idna').decode('ascii').lower()
        except UnicodeError:
            return {'kind': 'invalid', 'origin': None, 'text': text}
    default = 443 if scheme == 'https' else 80
    origin = scheme + '://' + literal + ('' if port in (None, default) else ':' + str(port))
    try:
        checked_origin(origin, partition)
    except ValueError:
        kind = 'public_http' if scheme == 'http' else 'invalid'
        return {'kind': kind, 'origin': None, 'text': text}
    return {'kind': 'https' if scheme == 'https' else 'private_http', 'origin': origin, 'text': text}


# ---------- paths (the one slug rule, R2) ----------

SEGMENT = re.compile(r'[a-z0-9][a-z0-9_-]{0,62}\Z')
DEFAULT_CATEGORY = 'web'


def slug(text, fallback):
    """A path segment ([a-z0-9][a-z0-9_-]{0,62}) from a host or a username; `fallback` when nothing is left."""
    out = ''.join(c for c in unicodedata.normalize('NFKD', str(text or '').lower()) if not unicodedata.combining(c))
    out = re.sub(r'-{2,}', '-', re.sub(r'[^a-z0-9_-]+', '-', out.replace('@', '-'))).strip('-_')
    out = out[:63].rstrip('-_')
    return out if re.match(r'[a-z0-9]', out) else fallback


def suggested_path(site, username, taken=(), *, name=None, category=DEFAULT_CATEGORY) -> str:
    """Where a new account goes (browser save offers, CSV import, agents): /<category>/<host>/<username>/, the host
    without a leading www. and with -PORT for a port, `default` for an empty username. A site without a host uses
    `name` (the CSV's name column) or `site`. When the path is taken, the account segment gets -2, -3, ... in order,
    so the same inputs and the same taken paths always give the same path."""
    origin = site.get('origin') if isinstance(site, dict) else site
    host = None
    port = ''
    if isinstance(origin, str) and '://' in origin:
        host, port, _ = _host_of(origin.partition('://')[2])
        host = host[4:] if host.startswith('www.') else host
    service = slug((host + ('-' + port if port else '')) if host else name, 'site')
    account = slug(username, 'default')
    taken = set(taken)
    path = '/' + category + '/' + service + '/' + account + '/'
    n = 2
    while path in taken:
        suffix = '-' + str(n)
        path = '/' + category + '/' + service + '/' + account[:63 - len(suffix)].rstrip('-_') + suffix + '/'
        n += 1
    return path


# ---------- the broker client ----------

def login_failure_details(entry, at):
    """Validate the exact nonsecret failure fields accepted on the guarded fill wire."""
    if (isinstance(entry, str) and re.fullmatch(r'e[0-9a-f]{16}', entry)
            and isinstance(at, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', at)):
        return {'failed_entry': entry, 'failed_at': at}
    return None


def call(request, *, exchange=None):
    """One pm.* request to the root broker; returns its result or raises its refusal code (ce_secrets.Coded)."""
    import ce_secrets as s
    payload = json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    response = s.broker_answer((exchange or s.exchange)(payload))
    payload = None
    if (isinstance(response, dict) and response.get('ok') is True and set(response) == {'ok', 'result'}
            and isinstance(response['result'], dict)):
        return response['result']
    if (isinstance(response, dict) and response.get('ok') is False
            and response.get('code') == 'login_failed_before'
            and set(response) == {'ok', 'code', 'failed_entry', 'failed_at'}
            and request.get('operation') == 'pm.fill' and request.get('browser_login') is True
            and request.get('field') == 'PASSWORD'
            and login_failure_details(response['failed_entry'], response['failed_at']) is not None):
        raise s.LoginFailedBefore(response['failed_entry'], response['failed_at'])
    if isinstance(response, dict) and response.get('ok') is False and set(response) <= {'ok', 'code'}:
        code = response.get('code')
        raise s.Coded(code) if isinstance(code, str) and code in s.CODES else s.Refusal('Broker refused.')
    raise s.Refusal('Broker returned an invalid response.')
