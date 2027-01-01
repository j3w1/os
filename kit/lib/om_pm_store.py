"""The Password Manager's local store of record (PES #149, R1 and R2), owned by the root secrets broker.

Everything lives in /var/lib/om-secrets-broker/pm/ (root, 0700), beside the broker's write.lock:

- store.json (root 0600): {format, schema_version, store_id, generation, written_at, body_sha256, body}. body_sha256
  is the sha256 of body's canonical JSON (sorted keys, compact separators, UTF-8). Every committed write adds one to
  generation and replaces the file atomically: a temporary file in the same folder, fsync, rename, fsync of the
  folder, so an interruption leaves the complete previous or the complete new document.
- initialized: written once the first store exists. Without store.json beside it, the store went missing.
- The nonsecret audit trail (R9), root 0600, in three streams that each rotate at 10,000 lines into one older file:
  audit.jsonl (what changed), audit-reads.jsonl (which values were used) and audit-other.jsonl (searches, refusals,
  syncs that changed nothing). A flood of reads or refusals pushes out only its own kind, never the record of changes.
  A line that cannot be written adds one byte to audit.failures; the operation goes on.
- backup.json (root 0600): the generation the owner last backed up (R14), written by the backup lane.

A store that is missing, unreadable, corrupt, from a newer schema or fails validation is refused with its own code
(store_missing, store_corrupt, store_newer; store_not_initialized before adoption ran) and is never replaced by an
empty or fresh one. Only adoption (om_password_manager.adopt) creates the store.

The broker's write.lock serializes every store write and every Infisical write. Reads take no lock: the rename is
atomic, so a reader always sees one complete document.

Values (passwords, notes, TOTP seeds) live only in store.json. Nothing else here holds one or anything derived from
one: errors carry fixed messages, and the audit records ids, principals, codes and counts.
"""
from __future__ import annotations

import collections
import contextlib
import copy
import datetime
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import pathlib
import re
import secrets
import stat
import time
import unicodedata
import urllib.parse
import uuid

import om_pm_api as api
import om_secrets as s

FORMAT = 'ce-password-manager-store'
SCHEMA = 1
PARTITIONS = ('prod', 'dev')
#: The reserved aliases and their partitions (password-manager -> prod, password-manager-dev -> dev).
PARTITION_OF = dict(s.PM_ALIASES)
STATE = pathlib.Path('/var/lib/om-secrets-broker')
FOLDER = 'pm'
STORE, MARKER, BACKUP = 'store.json', 'initialized', 'backup.json'
BACKUP_BRANCH = 'ce-password-manager'
BACKUP_WARNING = 'The last backup is not bound to the current destination. Make a fresh backup.'
RESTORE_WARNING = 'Changes counted from restore. No verified backup at this destination.'
AUDIT, AUDIT_OLD, AUDIT_FAILURES = 'audit.jsonl', 'audit.1.jsonl', 'audit.failures'
#: The audit's streams and their (current, older) files, each bounded on its own (4.5.0 review F5).
AUDIT_STREAMS = {'changes': (AUDIT, AUDIT_OLD), 'reads': ('audit-reads.jsonl', 'audit-reads.1.jsonl'),
                 'other': ('audit-other.jsonl', 'audit-other.1.jsonl')}
#: Uses of a value: a successful one is a line of the reads stream.
#: A certificate window is a use of an exception, like a fill of a password: each navigation to the host opens one.
USE_OPS = frozenset({'pm.get', 'pm.fill', 'pm.totp', 'pm.login_result', 'pm.cert_window'})
#: Outcomes that changed something (a sync's added, updated or removed included).
CHANGED_OUTCOMES = frozenset({'ok', 'added', 'updated', 'removed'})
#: The broker's lock file (om_password_manager.write_lock locks the same file for its Infisical writes).
LOCK = 'write.lock'
LOCK_SECONDS = 20
AUDIT_ROTATE = 10_000
AUDIT_LINE = 8192
#: Bytes of store.json read at most, and written at most (a write that would cross it is refused as too_large).
#: Measured on the heaviest legal shape, a store of 100-entry histories (4.5.0 review F7, D3): pm.tree and search need
#: about 27 MiB plus 6.5 times the store, and an import of MAX_CSV_RECORDS records about 105 MiB at 8 MiB, so every
#: request stays inside MemoryMax=128M. Callers' writes stop AGENT_RESERVE or OWNER_RESERVE below it.
MAX_STORE = 8 * 1024 * 1024
#: Removed items per partition, and proposals kept (decided ones go after RECOVERY_DAYS, the oldest first).
MAX_REMOVED = 20_000
#: Ids of purged accounts kept per partition (the newest), so adoption never brings one back (4.5.0 review F8).
MAX_PURGED = 10_000
#: Places (a fill origin, site text or path) an account with a password left in the last RECOVERY_DAYS, per
#: partition (4.5.0 reviews F18-F21): an agent's account may not take one over. Agents and the owner each have their
#: own share: beyond its share an agent's edit is too_large, and the owner's evicts the owner's oldest only.
MAX_VACATED_AGENT = 8_000
MAX_VACATED_OWNER = 2_000
#: Bytes below MAX_STORE a caller's writes leave free (4.5.0 review F11, D2, D7): agents' writes stop first, then the
#: owner's and CE's components'; CE's own bookkeeping (a sync's record, a confirmed change) may use the rest.
AGENT_RESERVE = 1024 * 1024
OWNER_RESERVE = 256 * 1024
#: Characters of a client's label or on_behalf an audit line keeps (4.5.0 review F9).
AUDIT_LABEL = 64
MAX_PROPOSALS = 2_000
DAY = 86400

#: The account's text limits, documented once (UTF-8 bytes; nothing is ever cut to fit, a longer text is refused):
#: label and service 1..1024 without control (Cc) or surrogate (Cs) characters, as in 4.4; username 0..1024 and site
#: 0..4096, stored exactly (any UTF-8 without NUL or lone surrogates); login_url at most 2048 characters on one of the
#: account's origins; the note om_pm_api.MAX_NOTE; a TOTP seed 256 base32 characters. Every display surface (the
#: relay's message, the UI) neutralizes control and bidi characters itself; answers return the exact text.
LIMITS = {'label': 1024, 'service': 1024, 'username': 1024, 'site': 4096, 'login_url': 2048, 'note': api.MAX_NOTE,
          'totp_seed': 256}
DISPLAY = ('label', 'service')
MAX_LOGIN_URL = LIMITS['login_url']
MAX_TOTP = LIMITS['totp_seed']
#: The longest vacated place: a site text, an origin (300) or a path (200) behind its two-character prefix (4.5.0 review
#: J2: the bound follows the record limits).
MAX_PLACE = 2 + max(LIMITS['site'], 300, 200)
MAX_CLIENT_LABEL = 200
MAX_EXCEPTIONS = api.MAX_CERT_EXCEPTIONS
#: The most one certificate exception takes in canonical JSON: a 253-character host, the digest, a net error name,
#: two principal words, MAX_CLIENT_LABEL four-byte characters and a time, with their keys, measure 1,382 bytes. The
#: list's byte budget follows it, so MAX_EXCEPTIONS is the only limit a caller meets (4.5.1 data review R1).
MAX_EXCEPTION_BYTES = 1_536
SYNC_STATES = ('unmarked', 'synced', 'pending', 'failed')
ADOPTION_STATES = ('not_started', 'complete', 'incomplete')

UUID4 = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
ENTRY_ID = re.compile(r'e[0-9a-f]{16}\Z')
FAILURE_ID = re.compile(r'f[0-9a-f]{16}\Z')
ITEM_ID = re.compile(r'r[0-9a-f]{16}\Z')
PROPOSAL_ID = re.compile(r'p[0-9a-f]{16}\Z')
NONCE = re.compile(r'[0-9a-f]{32}\Z')
WORD = re.compile(r'[a-z][a-z0-9_]{0,31}\Z')
ISO = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z')
KEY = re.compile(r'[^\x00-\x1f\x7f\ud800-\udfff]{1,500}\Z')
#: A certificate exception's leaf digest (the SHA-256 of the DER, lowercase hex) and Chromium's net error name as it
#: reports it (net::ERR_CERT_AUTHORITY_INVALID).
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
NET_ERROR = re.compile(r'(?:net::)?ERR_[A-Z0-9_]{1,64}\Z')

ACCOUNT_KEYS = frozenset({'id', 'path', 'label', 'service', 'username', 'site', 'origins', 'login_url', 'auth',
                          'idp_account', 'totp', 'note', 'history', 'default', 'default_confirmed', 'sync',
                          'cert_exceptions', 'created_at', 'updated_at', 'revision', 'last_use'})
ENTRY_KEYS = frozenset({'id', 'value', 'added_at', 'added_by', 'last_login'})
ENTRY_OPTIONAL = frozenset({'login_retry'})
RETRY_STATES = ('none', 'allowed', 'consumed')
CERT_KEYS = frozenset({'host', 'sha256', 'error', 'accepted_by', 'accepted_at'})
PROPOSAL_KEYS = frozenset({'id', 'nonce', 'partition', 'account', 'kind', 'old_entry', 'new_entry', 'proposer',
                           'created_at', 'expires_at', 'state', 'channels', 'telegram', 'decided', 'applied', 'sync'})
#: The fields pm.write meta may change (plus note, which the 4.4 private UI sends with them).
META_FIELDS = ('label', 'service', 'username', 'site', 'origins', 'login_url', 'auth', 'idp_account', 'totp_auto')


class Invalid(ValueError):
    """A document or an input that fails validation; the message is fixed and never holds a value."""


#: A test seam: called with the name of each step of an atomic write (created, written, synced, renamed, dir_synced).
_STEP = None


def _step(name):
    if _STEP is not None:
        _STEP(name)


# ---------- time and ids ----------

def iso(t) -> str:
    return datetime.datetime.fromtimestamp(int(t), datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def epoch(text) -> float:
    return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc).timestamp()


def new_entry_id() -> str:
    return 'e' + secrets.token_hex(8)


def new_failure_id() -> str:
    return 'f' + secrets.token_hex(8)


def new_item_id() -> str:
    return 'r' + secrets.token_hex(8)


def new_proposal_id() -> str:
    return 'p' + secrets.token_hex(8)


def new_nonce() -> str:
    return secrets.token_hex(16)


def canonical(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(body) -> str:
    return hashlib.sha256(canonical(body).encode('utf-8')).hexdigest()


# ---------- validation (every field, against om_pm_api) ----------

def _exact(obj, required, optional=()):
    if not isinstance(obj, dict) or not set(required) <= set(obj) or set(obj) - set(required) - set(optional):
        raise Invalid('Missing or unknown fields.')


def _text(value, limit, *, allow_empty=False):
    try:
        return api.checked_text(value, limit, allow_empty=allow_empty)
    except ValueError:
        raise Invalid('Text is UTF-8 without NUL, within its limit.') from None


def _display(value, limit):
    """A label or a service name: nonempty, no control or surrogate characters."""
    _text(value, limit)
    if any(unicodedata.category(c) in ('Cc', 'Cs') for c in value):
        raise Invalid('Labels and service names hold no control characters.')
    return value


def _iso(value):
    if not isinstance(value, str) or not ISO.fullmatch(value):
        raise Invalid('A time is YYYY-MM-DDTHH:MM:SSZ.')
    return value


def _instant(value):
    """A time that names a real instant, not only one shaped like one, so maintenance can always read it (4.5.0 data
    review R3)."""
    _iso(value)
    try:
        epoch(value)
    except ValueError:
        raise Invalid('A time is a real UTC instant.') from None
    return value


def _place(place, partition):
    """A vacated place as the account held it: an origin the partition allows, a canonical path, or site text within
    its limit (4.5.0 data review R3)."""
    kind, _, text = place.partition(':')
    if kind == 'o':
        checked_origins([text], partition)
    elif kind == 'p':
        if checked_path(text) != text:
            raise Invalid('A vacated path is canonical.')
    elif kind == 's':
        _text(text, LIMITS['site'])
    else:
        raise Invalid('A vacated place is an origin, a path or site text.')


def _int(value, low=0):
    if type(value) is not int or value < low or value >= 2 ** 53:
        raise Invalid('A whole number is expected.')
    return value


def _word(value, *, none=False):
    if value is None and none:
        return value
    if not isinstance(value, str) or not WORD.fullmatch(value):
        raise Invalid('A word is expected.')
    return value


def _client_label(value):
    if not isinstance(value, str) or not value or len(value) > MAX_CLIENT_LABEL or any(
            ord(c) < 32 or ord(c) == 127 for c in value):
        raise Invalid('A label is short printable text.')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise Invalid('A label is short printable text.') from None
    return value


def _small(value, limit=16384):
    """Nonsecret JSON (a sync result, an exception record) within a size bound."""
    try:
        size = len(canonical(value).encode('utf-8'))
    except (TypeError, ValueError, UnicodeEncodeError):
        raise Invalid('Unserializable record.') from None
    if size > limit:
        raise Invalid('Record exceeds its limit.')
    return value


def checked_path(text) -> str:
    """/category/service/account/ (om_pm_api.SEGMENT segments), with or without its trailing slash, as stored."""
    if not isinstance(text, str) or len(text) > 200 or not text.startswith('/'):
        raise Invalid('An account path is /CATEGORY/SERVICE/ACCOUNT/.')
    parts = text[1:].removesuffix('/').split('/')
    if len(parts) != 3 or not all(api.SEGMENT.fullmatch(p) for p in parts):
        raise Invalid('An account path is /CATEGORY/SERVICE/ACCOUNT/ in lowercase slugs.')
    return '/' + '/'.join(parts) + '/'


def checked_origins(origins, partition):
    if not isinstance(origins, list) or len(origins) > 16 or len(set(map(str, origins))) != len(origins):
        raise Invalid('Origins are a list of at most 16 distinct origins.')
    for origin in origins:
        try:
            if api.checked_origin(origin, partition) != origin:
                raise ValueError
        except ValueError:
            raise Invalid('An origin this partition does not allow.') from None
    return origins


def checked_login_url(url, origins):
    if url is None:
        return url
    try:
        parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        parsed = None
    if (parsed is None or not url or len(url) > MAX_LOGIN_URL
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
            or '@' in parsed.netloc or parsed.scheme + '://' + parsed.netloc not in origins):
        raise Invalid('The login URL is a URL on one of the account\'s origins.')
    return url


def checked_seed(seed):
    """A TOTP seed: uppercase base32 (A-Z, 2-7, optional padding), at most 256 characters."""
    import base64
    import binascii
    if not isinstance(seed, str) or not seed or len(seed) > MAX_TOTP or not re.fullmatch(r'[A-Z2-7]+=*', seed):
        raise Invalid('A TOTP seed is uppercase base32.')
    try:
        valid = bool(base64.b32decode(seed + '=' * (-len(seed) % 8)))
    except (binascii.Error, ValueError):
        valid = False
    if not valid:
        raise Invalid('A TOTP seed is valid base32.')
    return seed


def validate_entry(entry):
    _exact(entry, ENTRY_KEYS, ENTRY_OPTIONAL)
    if not isinstance(entry['id'], str) or not ENTRY_ID.fullmatch(entry['id']):
        raise Invalid('An entry id is e and 16 hex digits.')
    _text(entry['value'], api.MAX_PASSWORD)
    _iso(entry['added_at'])
    by = entry['added_by']
    _exact(by, {'source', 'principal'}, {'label'})
    if by['source'] not in api.SOURCES:
        raise Invalid('Unknown entry source.')
    _word(by['principal'], none=True)
    if 'label' in by:
        _client_label(by['label'])
    login = entry['last_login']
    if login is not None:
        _exact(login, {'at', 'outcome', 'principal'})
        _iso(login['at'])
        if login['outcome'] not in api.LOGIN_OUTCOMES:
            raise Invalid('Unknown login outcome.')
        _word(login['principal'], none=True)
    if 'login_retry' in entry:
        retry = entry['login_retry']
        if login is None or login['outcome'] != 'failure':
            raise Invalid('A login retry marker belongs to a recorded failure.')
        _exact(retry, {'failed_at', 'state'}, {'id'})
        _iso(retry['failed_at'])
        if retry['failed_at'] != login['at']:
            raise Invalid('A login retry marker matches the recorded failure time.')
        if retry['state'] not in RETRY_STATES:
            raise Invalid('Unknown login retry state.')
        if 'id' in retry and (not isinstance(retry['id'], str) or not FAILURE_ID.fullmatch(retry['id'])):
            raise Invalid('A failure id is f and 16 hex digits.')


def validate_result(result):
    if not isinstance(result, dict) or result.get('outcome') not in api.SYNC_OUTCOMES:
        raise Invalid('A sync result names its outcome.')
    _small(result)


def validate_remote(remote):
    """The identity sync recorded (om_pm_sync): {path, password, account, folder_id}, plus note and totp_seed while sync
    holds those keys. A key's identity is {id, version}
    when sync wrote and verified it, {id: null, version: null} when sync may have written it, null when it holds
    nothing under that name."""
    if remote is None:
        return
    _exact(remote, {'path'}, {'password', 'account', 'folder_id', 'note', 'totp_seed'})
    checked_path(remote['path'])
    for key in ('password', 'account', 'note', 'totp_seed'):
        item = remote.get(key)
        if item is not None:
            _exact(item, {'id', 'version'})
            if not isinstance(item['id'], (str, type(None))) or (item['id'] is not None and len(item['id']) > 200):
                raise Invalid('A remote id is short text.')
            if item['version'] is not None:
                _int(item['version'], 1)
    folder_id = remote.get('folder_id')
    if folder_id is not None and (not isinstance(folder_id, str) or not folder_id or len(folder_id) > 200):
        raise Invalid('A folder id is short text.')


def validate_sync(sync):
    _exact(sync, {'marked', 'state', 'last', 'remote'}, {'seed', 'sent'})
    if type(sync['marked']) is not bool or sync['state'] not in SYNC_STATES:
        raise Invalid('Invalid sync settings.')
    if (sync['state'] == 'unmarked') == sync['marked']:
        raise Invalid('A marked account is synced, pending or failed; an unmarked one is unmarked.')
    if 'seed' in sync and not (sync['seed'] is True and sync['marked']):
        raise Invalid('The seed switch is there only while it is on, on a marked account.')
    if 'sent' in sync:                   # sha256 of the notes and seeds sync sent and has not confirmed (om_pm_sync)
        _exact(sync['sent'], set(), {'note', 'totp_seed'})
        if not sync['marked'] or not all(isinstance(held, list) and 0 < len(held) <= 3 and all(
                isinstance(d, str) and re.fullmatch('[0-9a-f]{64}', d) for d in held) for held in sync['sent'].values()):
            raise Invalid('An unconfirmed write is kept as its sha256, on a marked account.')
    if sync['last'] is not None:
        validate_result(sync['last'])
    validate_remote(sync['remote'])


def validate_account(account, partition):
    _exact(account, ACCOUNT_KEYS)
    if not isinstance(account['id'], str) or not UUID4.fullmatch(account['id']):
        raise Invalid('An account id is a lowercase UUIDv4.')
    if checked_path(account['path']) != account['path']:
        raise Invalid('An account path is stored with its trailing slash.')
    _display(account['label'], LIMITS['label'])
    _display(account['service'], LIMITS['service'])
    _text(account['username'], LIMITS['username'], allow_empty=True)
    _text(account['site'], LIMITS['site'], allow_empty=True)
    checked_origins(account['origins'], partition)
    checked_login_url(account['login_url'], account['origins'])
    if account['auth'] not in api.AUTH:
        raise Invalid('Unknown sign-in method.')
    idp = account['idp_account']
    if idp is not None and (not isinstance(idp, str) or not UUID4.fullmatch(idp) or idp == account['id']):
        raise Invalid('The identity provider account is another account\'s id.')
    _exact(account['totp'], {'seed', 'auto'})
    if account['totp']['seed'] is not None:
        checked_seed(account['totp']['seed'])
    if type(account['totp']['auto']) is not bool:
        raise Invalid('Automatic TOTP is true or false.')
    _text(account['note'], LIMITS['note'], allow_empty=True)
    history = account['history']
    if not isinstance(history, list) or len(history) > api.MAX_HISTORY:
        raise Invalid('History holds at most MAX_HISTORY entries.')
    ids, values = set(), set()
    for entry in history:
        validate_entry(entry)
        ids.add(entry['id'])
        values.add(entry['value'])
    if len(ids) != len(history) or len(values) != len(history):
        raise Invalid('History entries have distinct ids and distinct values.')
    if (account['default'] is None) != (not history) or (history and account['default'] not in ids):
        raise Invalid('An account with history has exactly one Default, one of its entries.')
    if type(account['default_confirmed']) is not bool or (account['default'] is None
                                                           and not account['default_confirmed']):
        raise Invalid('Only an existing Default may be provisional.')
    validate_sync(account['sync'])
    exceptions = account['cert_exceptions']
    if not isinstance(exceptions, list) or len(exceptions) > MAX_EXCEPTIONS or any(
            not isinstance(e, dict) for e in exceptions):
        raise Invalid('Certificate exceptions are a short list of records.')
    _small(exceptions, MAX_EXCEPTIONS * MAX_EXCEPTION_BYTES)
    hosts = origin_hosts(account)
    for item in exceptions:
        validate_cert_exception(item, hosts)
    if len({(e['host'], e['sha256']) for e in exceptions}) != len(exceptions):
        raise Invalid('An account holds each host and certificate once.')
    _iso(account['created_at'])
    _iso(account['updated_at'])
    _int(account['revision'], 1)
    use = account['last_use']
    if use is not None:
        _exact(use, {'at', 'principal', 'op'})
        _iso(use['at'])
        _word(use['principal'], none=True)
        _word(use['op'])


def host_form(text) -> str:
    """A host as a certificate exception, a ledger check and the policy window name it: a lowercase DNS name or a
    canonical address literal (IPv6 without brackets or zone), with no port, nothing normalized here. Invalid
    otherwise; whether it is private is private_cert_host's question."""
    if not isinstance(text, str) or not 1 <= len(text) <= 253:
        raise Invalid('A host is a lowercase DNS name or an address literal, without a port.')
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        address = None
    if address is not None:
        if str(address) != text:
            raise Invalid('An address literal is in its canonical form.')
        return text
    if re.fullmatch(r'[0-9]+(?:\.[0-9]+){3}', text) or not api.DNS_NAME.fullmatch(text):
        raise Invalid('A host is a lowercase DNS name or an address literal, without a port.')
    return text


def cert_host(text) -> str:
    """The host of a certificate exception (R12 c): a private host by om_pm_api.private_host, canonical (host_form).
    Chromium's decision covers every port and scheme of a host, so an exception does too."""
    host = host_form(text)
    if not api.private_host(host):
        raise Invalid('Certificate exceptions are for private hosts only.')
    return host


def origin_hosts(account) -> set:
    """The hosts of an account's origins, without brackets or ports."""
    hosts = set()
    for origin in account.get('origins') or ():
        with contextlib.suppress(Exception):
            hosts.add(api.origin_host(origin))
    return hosts


def validate_cert_exception(item, hosts):
    """{host, sha256, error, accepted_by, accepted_at}: a private host among the account's origin hosts, the leaf's
    SHA-256, Chromium's net error name as reported (or null), who accepted it and when."""
    _exact(item, CERT_KEYS)
    cert_host(item['host'])
    if item['host'] not in hosts:
        raise Invalid('An exception names a host of one of its account\'s origins.')
    if not isinstance(item['sha256'], str) or not SHA256.fullmatch(item['sha256']):
        raise Invalid('An exception names the leaf certificate by its SHA-256.')
    if item['error'] is not None and (not isinstance(item['error'], str) or not NET_ERROR.fullmatch(item['error'])):
        raise Invalid('An exception\'s error is Chromium\'s net error name.')
    by = item['accepted_by']
    _exact(by, {'principal'}, {'label', 'on_behalf'})
    _word(by['principal'])
    if 'on_behalf' in by:
        _word(by['on_behalf'])
    if 'label' in by:
        _client_label(by['label'])
    _iso(item['accepted_at'])


def validate_removed(item, partition):
    _exact(item, {'item', 'kind', 'removed_at', 'removed_by', 'purge_after', 'account'})
    if not isinstance(item['item'], str) or not ITEM_ID.fullmatch(item['item']):
        raise Invalid('A removed item id is r and 16 hex digits.')
    _iso(item['removed_at'])
    _iso(item['purge_after'])
    _exact(item['removed_by'], {'principal'}, {'label'})
    _word(item['removed_by']['principal'], none=True)
    if 'label' in item['removed_by']:
        _client_label(item['removed_by']['label'])
    if item['kind'] == 'account':
        validate_account(item['account'], partition)
    elif item['kind'] == 'entry':
        _exact(item['account'], {'account_id', 'entry', 'was_default'})
        if not isinstance(item['account']['account_id'], str) or not UUID4.fullmatch(item['account']['account_id']):
            raise Invalid('A removed entry names its account.')
        validate_entry(item['account']['entry'])
        if type(item['account']['was_default']) is not bool:
            raise Invalid('was_default is true or false.')
    else:
        raise Invalid('A removed item is an account or an entry.')


def validate_adoption(adoption):
    _exact(adoption, {'state', 'at', 'adopted', 'failed', 'unmanaged', 'source'})
    if adoption['state'] not in ADOPTION_STATES:
        raise Invalid('Unknown adoption state.')
    if adoption['at'] is not None:
        _iso(adoption['at'])
    _int(adoption['adopted'])
    if not isinstance(adoption['failed'], list) or not isinstance(adoption['unmanaged'], list) or len(
            adoption['failed']) + len(adoption['unmanaged']) > 40_000:
        raise Invalid('Adoption reports are bounded lists.')
    for item in adoption['failed']:
        _exact(item, {'path', 'reason'})
        if not isinstance(item['path'], str) or not KEY.fullmatch(item['path']):
            raise Invalid('A failed adoption names a path.')
        _word(item['reason'])
    for item in adoption['unmanaged']:
        _exact(item, {'path', 'key'})
        if not all(isinstance(item[k], str) and KEY.fullmatch(item[k]) for k in ('path', 'key')):
            raise Invalid('An unmanaged key names its path and key.')
    source = adoption['source']
    if source is not None:
        _exact(source, {'endpoint', 'project_id', 'environment'})
        if not all(isinstance(source[k], str) and KEY.fullmatch(source[k]) for k in source):
            raise Invalid('An adoption source is nonsecret text.')


def validate_proposal(proposal):
    _exact(proposal, PROPOSAL_KEYS, {'value'})
    if 'value' in proposal:
        # An add_default proposal's new password waits here, not in the history, until the owner confirms it (R4: a
        # decline, expiry or staleness changes nothing); it goes the moment the proposal is decided.
        if proposal['kind'] != 'add_default' or proposal['state'] != 'pending' or proposal['new_entry'] is None:
            raise Invalid('Only a pending add_default proposal holds its new password.')
        try:
            api.checked_text(proposal['value'])
        except ValueError:
            raise Invalid('A proposed password is UTF-8 text within the limit.') from None
    if not isinstance(proposal['id'], str) or not PROPOSAL_ID.fullmatch(proposal['id']):
        raise Invalid('A proposal id is p and 16 hex digits.')
    if not isinstance(proposal['nonce'], str) or not NONCE.fullmatch(proposal['nonce']):
        raise Invalid('A nonce is 32 hex digits.')
    if proposal['partition'] not in PARTITIONS or not isinstance(proposal['account'], str) or not UUID4.fullmatch(
            proposal['account']):
        raise Invalid('A proposal names its partition and account.')
    if proposal['kind'] not in api.PROPOSE_FIELDS or proposal['state'] not in api.PROPOSAL_STATES:
        raise Invalid('Unknown proposal kind or state.')
    for key in ('old_entry', 'new_entry'):
        if proposal[key] is not None and (not isinstance(proposal[key], str) or not ENTRY_ID.fullmatch(proposal[key])):
            raise Invalid('A proposal names entries by id.')
    _exact(proposal['proposer'], {'principal'}, {'label'})
    _word(proposal['proposer']['principal'])
    if 'label' in proposal['proposer']:
        _client_label(proposal['proposer']['label'])
    _iso(proposal['created_at'])
    _iso(proposal['expires_at'])
    if (not isinstance(proposal['channels'], list) or not proposal['channels']
            or any(c not in api.CHANNELS for c in proposal['channels'])):
        raise Invalid('A proposal names its channels.')
    if proposal['telegram'] is not None:
        _exact(proposal['telegram'], {'message_id'})
        _int(proposal['telegram']['message_id'], 1)
    decided = proposal['decided']
    if decided is not None:
        _exact(decided, {'channel', 'decision', 'at'}, {'evidence'})
        if decided['channel'] not in api.CHANNELS + ('expiry', 'broker') or decided['decision'] not in api.DECISIONS + (
                'expired', 'stale'):
            raise Invalid('Unknown decision.')
        _iso(decided['at'])
        if 'evidence' in decided:
            _evidence(decided['evidence'])
    if proposal['applied'] is not None:
        _exact(proposal['applied'], {'revision'})
        _int(proposal['applied']['revision'], 1)
    if proposal['sync'] is not None:
        validate_result(proposal['sync'])


def _evidence(evidence):
    """What the relay cites for a Telegram decision: ids only."""
    if not isinstance(evidence, dict) or len(evidence) > 8 or any(
            not isinstance(k, str) or not WORD.fullmatch(k) or type(v) is not int or not 0 <= v < 2 ** 53
            for k, v in evidence.items()):
        raise Invalid('Evidence is a few named ids.')
    return evidence


def validate_partition(part, name):
    _exact(part, {'accounts', 'removed', 'adoption'}, {'purged', 'vacated'})
    vacated = part.get('vacated', [])
    if not isinstance(vacated, list) or len(vacated) > MAX_VACATED_AGENT + MAX_VACATED_OWNER:
        raise Invalid('Vacated places are a bounded list.')
    for v in vacated:
        _exact(v, {'place', 'account', 'at', 'by'}, set())
        if (not isinstance(v['place'], str) or len(v['place']) > MAX_PLACE or not v['place'].startswith(('o:', 's:', 'p:'))
                or v['by'] not in ('agent', 'owner')
                or not isinstance(v['account'], str) or not UUID4.fullmatch(v['account'])):
            raise Invalid('A vacated place is an origin, site or path, an account id and who left it.')
        _place(v['place'], name)
        _instant(v['at'])
    if vacated_count(part, 'agent') > MAX_VACATED_AGENT or vacated_count(part, 'owner') > MAX_VACATED_OWNER:
        raise Invalid('Vacated places stay within each share.')
    purged = part.get('purged', [])
    if (not isinstance(purged, list) or len(purged) > MAX_PURGED
            or not all(isinstance(i, str) and UUID4.fullmatch(i) for i in purged)):
        raise Invalid('Purged account ids are a bounded list of ids.')
    accounts = part['accounts']
    if not isinstance(accounts, dict) or len(accounts) > api.MAX_ACCOUNTS:
        raise Invalid('A partition holds at most MAX_ACCOUNTS accounts.')
    paths = set()
    for key, account in accounts.items():
        validate_account(account, name)
        if key != account['id']:
            raise Invalid('Accounts are keyed by their id.')
        paths.add(account['path'])
    if len(paths) != len(accounts):
        raise Invalid('Account paths are unique in their partition.')
    if not isinstance(part['removed'], list) or len(part['removed']) > MAX_REMOVED:
        raise Invalid('Removed items are a bounded list.')
    items = set()
    for item in part['removed']:
        validate_removed(item, name)
        items.add(item['item'])
    if len(items) != len(part['removed']):
        raise Invalid('Removed items have distinct ids.')
    validate_adoption(part['adoption'])


def validate_body(body):
    _exact(body, {'partitions', 'proposals'})
    _exact(body['partitions'], PARTITIONS)
    for name in PARTITIONS:
        validate_partition(body['partitions'][name], name)
    proposals = body['proposals']
    if not isinstance(proposals, dict) or len(proposals) > MAX_PROPOSALS:
        raise Invalid('Proposals are a bounded map.')
    for key, proposal in proposals.items():
        validate_proposal(proposal)
        if key != proposal['id']:
            raise Invalid('Proposals are keyed by their id.')


# ---------- new records ----------

def adoption_not_started():
    return {'state': 'not_started', 'at': None, 'adopted': 0, 'failed': [], 'unmanaged': [], 'source': None}


def empty_body():
    return {'partitions': {p: {'accounts': {}, 'removed': [], 'adoption': adoption_not_started()} for p in PARTITIONS},
            'proposals': {}}


def unmarked():
    return {'marked': False, 'state': 'unmarked', 'last': None, 'remote': None}


def seed_synced(account) -> bool:
    """Whether the account's TOTP seed goes to Infisical: only when marked and its own switch is on."""
    return account['sync']['marked'] and account['sync'].get('seed') is True


def notes_unsynced(body) -> list:
    """[(partition, account id)] of the marked accounts whose note Infisical does not hold yet: what an account
    synced before notes were (#1252) still lacks."""
    return [(name, account['id']) for name in PARTITIONS for account in
            (body['partitions'].get(name) or {}).get('accounts', {}).values()
            if account['sync']['marked'] and account['note']
            and not ((account['sync']['remote'] or {}).get('note') or {}).get('id')]


def new_account(*, account_id, path, label, service, now, username='', site='', origins=(), login_url=None,
                auth='password', idp_account=None, totp_seed=None, totp_auto=False, note=''):
    stamp = iso(now)
    return {'id': account_id, 'path': path, 'label': label, 'service': service, 'username': username, 'site': site,
            'origins': list(origins), 'login_url': login_url, 'auth': auth, 'idp_account': idp_account,
            'totp': {'seed': totp_seed, 'auto': totp_auto}, 'note': note, 'history': [], 'default': None,
            'default_confirmed': True, 'sync': unmarked(), 'cert_exceptions': [], 'created_at': stamp,
            'updated_at': stamp, 'revision': 1, 'last_use': None}


def new_entry(value, *, source, principal, now, label=None, entry_id=None):
    by = {'source': source, 'principal': principal}
    if label is not None:
        by['label'] = label
    return {'id': entry_id or new_entry_id(), 'value': value, 'added_at': iso(now), 'added_by': by, 'last_login': None}


# ---------- accounts, history and the Default ----------

def word(segment):
    return segment.upper().replace('-', '_')


def names(path):
    """[short, qualified]: SERVICE_ACCOUNT and CATEGORY_SERVICE_ACCOUNT, the 4.4 names."""
    category, service, account = path.strip('/').split('/')
    short = word(service) + '_' + word(account)
    return [short, word(category) + '_' + short]


def account_ref(part, ref):
    """The account a reference names: its id, or its path with or without the trailing slash."""
    if isinstance(ref, str) and UUID4.fullmatch(ref):
        account = part['accounts'].get(ref)
    else:
        try:
            path = checked_path(ref)
        except Invalid:
            raise s.Coded('refused', 'An account is its path (/category/service/account/) or its id.') from None
        account = next((a for a in part['accounts'].values() if a['path'] == path), None)
    if account is None:
        raise s.Coded('absent', 'No such account.')
    return account


def entry_of(account, entry_id):
    entry = next((e for e in account['history'] if e['id'] == entry_id), None) if isinstance(entry_id, str) else None
    if entry is None:
        raise s.Coded('absent', 'No such entry in this account.')
    return entry


def entry_with_value(account, value):
    """The history entry holding exactly this value (byte for byte), or None; compared without a timing hint."""
    raw = value.encode('utf-8')
    found = None
    for entry in account['history']:
        if hmac.compare_digest(entry['value'].encode('utf-8'), raw):
            found = entry
    return found


def default_entry(account):
    return entry_of(account, account['default']) if account['default'] else None


def login_failed_before(entry) -> bool:
    """Whether `entry` has an existing recorded login failure (last_login.outcome == 'failure')."""
    login = entry.get('last_login')
    return isinstance(login, dict) and login.get('outcome') == 'failure'


def retry_allowed(entry) -> bool:
    """Whether `entry` holds an unconsumed one-time owner retry grant bound to its current recorded failure."""
    if not login_failed_before(entry):
        return False
    retry = entry.get('login_retry')
    return (isinstance(retry, dict) and retry.get('state') == 'allowed'
            and retry.get('failed_at') == entry['last_login']['at'])


def touch(account, now):
    account['revision'] += 1
    account['updated_at'] = iso(now)


def add_entry(account, value, *, source, principal, now, label=None):
    """A new non-Default history entry; the first entry of an account becomes its Default (no Default existed)."""
    if entry_with_value(account, value) is not None:
        raise s.Coded('duplicate_value')
    if len(account['history']) >= api.MAX_HISTORY:
        raise s.Coded('too_large', 'The account holds MAX_HISTORY passwords; remove one first.')
    entry = new_entry(value, source=source, principal=principal, now=now, label=label)
    account['history'].append(entry)
    if account['default'] is None:
        account['default'], account['default_confirmed'] = entry['id'], True
    return entry


def removed_by(principal, label):
    by = {'principal': principal}
    if label is not None:
        by['label'] = label
    return by


def remove_entry(part, account, entry_id, *, successor, principal, label, now):
    """Move one entry to the removed items. Removing the Default needs a successor while other entries remain
    (the successor becomes the confirmed Default); the caller has already decided whether it may."""
    entry = entry_of(account, entry_id)
    was_default = account['default'] == entry_id
    others = [e for e in account['history'] if e['id'] != entry_id]
    if was_default:
        if others and successor is None:
            raise s.Coded('refused', 'Name the entry that becomes the Default (successor).')
        if successor is not None:
            if successor == entry_id:
                raise s.Coded('refused', 'The successor is another entry.')
            entry_of(account, successor)
    elif successor is not None:
        raise s.Coded('refused', 'A successor is named only when the Default goes.')
    account['history'] = others
    if was_default:
        account['default'] = successor if others else None
        account['default_confirmed'] = True
    if isinstance(entry.get('login_retry'), dict) and entry['login_retry'].get('state') == 'allowed':
        entry['login_retry']['state'] = 'none'
    part['removed'].append({'item': new_item_id(), 'kind': 'entry', 'removed_at': iso(now),
                            'removed_by': removed_by(principal, label),
                            'purge_after': iso(now + api.RECOVERY_DAYS * DAY),
                            'account': {'account_id': account['id'], 'entry': entry, 'was_default': was_default}})
    touch(account, now)
    return entry


def remove_account(part, account, *, principal, label, now):
    del part['accounts'][account['id']]
    item = {'item': new_item_id(), 'kind': 'account', 'removed_at': iso(now), 'removed_by': removed_by(principal, label),
            'purge_after': iso(now + api.RECOVERY_DAYS * DAY), 'account': account}
    part['removed'].append(item)
    return item


#: Characters a username comparison ignores besides edge spaces: format characters (category Cf) and the other
#: default-ignorable code points, so an invisible character does not make a new identity.
_IGNORABLE = frozenset([0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, *range(0x180B, 0x1810), *range(0xFE00, 0xFE10),
                        *range(0xE0100, 0xE01F0)])


def norm_username(username) -> str:
    """A username as most sites compare it, for the stand-in rule only (stored usernames stay exact): NFKC, case
    folded, without edge spaces or invisible characters (4.5.0 review F18)."""
    text = unicodedata.normalize('NFKC', username or '')
    text = ''.join(c for c in text if unicodedata.category(c) != 'Cf' and ord(c) not in _IGNORABLE)
    return unicodedata.normalize('NFKC', text).casefold().strip()


def places(account) -> set:
    """The places a live account fills as an identity: its normalised username at each of its fill origins, and at
    its site text when it has one."""
    name = norm_username(account.get('username'))
    found = {(name, 'o:' + origin) for origin in account.get('origins') or ()}
    if account.get('site'):
        found.add((name, 's:' + account['site']))
    return found


def origin_places(account) -> set:
    """The places an account answers for a login that names no account, whatever its username: each fill origin, and
    its site text when it has one (4.5.0 review F19: such a login resolves by origin alone)."""
    found = {'o:' + origin for origin in account.get('origins') or ()}
    if account.get('site'):
        found.add('s:' + account['site'])
    return found


def answers(account) -> bool:
    """Whether a login on the account fills a password the owner confirmed: its own Default, or for an SSO account its
    identity provider's account's (4.5.0 security review R2). Such an account's places are held like any other."""
    return account.get('default') is not None or (account.get('auth') == 'sso' and account.get('idp_account') is not None)


def fills(part, account) -> bool:
    """Whether the account's sign-in now fills a password: a password account with a Default, or an SSO account whose
    identity provider's account is in the partition, live or removed and still restorable. An agent may not change
    such an account's sign-in method or provider, since that chooses which password its login fills (4.5.0 security
    review R1); setting one where the login fills nothing, or repairing a provider that is gone, stays free."""
    if account.get('auth') == 'password':
        return account.get('default') is not None
    idp = account.get('idp_account')
    if account.get('auth') != 'sso' or idp is None:
        return False
    return idp in part['accounts'] or any(i['kind'] == 'account' and i['account']['id'] == idp for i in part['removed'])


def vacated_count(part, by) -> int:
    return sum(1 for v in part.get('vacated', ()) if v['by'] == by)


def vacate(part, before, after, now, *, by):
    """Record what `before` held and `after` no longer does, when the account held a password, for RECOVERY_DAYS:
    the fill origins and site text an edit drops (all of them when the username changes or is cleared, review J1),
    and its path (a move). An agent's account may not take them over meanwhile (4.5.0 reviews F18-F20). Each
    originator has its own share (F21): an agent's write over the agents' share is refused too_large, and the owner's
    evicts only the owner's oldest records, so neither can push out a record the other made."""
    if not answers(before):
        return
    gone = origin_places(before)
    if norm_username(before.get('username')) == norm_username(after.get('username')):
        gone -= origin_places(after)
    gone = sorted(gone)
    if before.get('path') != after.get('path'):
        gone.append('p:' + before['path'])
    if not gone:
        return
    vacated = part.setdefault('vacated', [])
    if by == 'agent':
        if vacated_count(part, 'agent') + len(gone) > MAX_VACATED_AGENT:
            raise s.Coded('too_large', 'Too many places were left recently; the owner can make this change.')
    else:
        excess = vacated_count(part, 'owner') + len(gone) - MAX_VACATED_OWNER
        if excess > 0:
            mine = [i for i, v in enumerate(vacated) if v['by'] == 'owner'][:excess]
            for i in reversed(mine):
                del vacated[i]
    stamp = iso(now)
    vacated.extend({'place': place, 'account': before['id'], 'at': stamp, 'by': by} for place in gone)


class StandIns:
    """Who holds what, across both partitions, built once per request so a check costs one lookup per place (4.5.0
    review J3): live accounts by username and place, and their vacated origins/paths. Removed slots are free (#289)."""

    def __init__(self, body):
        self.named, self.any, self.paths = {}, {}, {}
        for name, part in body['partitions'].items():
            for a in part['accounts'].values():
                for place in places(a):
                    self.named.setdefault(place, set()).add(a['id'])
            for v in part.get('vacated', ()):
                # A removed account's slot may be reused (#289). Holds still protect live accounts moved/edited
                # aside, including a live account in the other partition.
                if not any(v['account'] in p['accounts'] for p in body['partitions'].values()):
                    continue
                if v['place'].startswith('p:'):
                    self.paths.setdefault((name, v['place'][2:]), set()).add(v['account'])
                else:
                    self.any.setdefault(v['place'], set()).add(v['account'])

    def holder(self, account, partition):
        """The id of the account `account` would stand in for, or None: another account, live with the same
        normalised username at one of its places, or live but recently edited away from one of
        its origins or its site text whatever its username, in either partition (a login resolves across both); or a
        live moved-away account's path in its own partition. An agent's password there replaces that account's
        Default in all but name (4.5.0 reviews F1, F18-F20, I1, J1)."""
        mine = account['id']
        for place in places(account):
            other = self.named.get(place, set()) - {mine}
            if other:
                return min(other)
        for place in origin_places(account):
            other = self.any.get(place, set()) - {mine}
            if other:
                return min(other)
        other = self.paths.get((partition, account['path']), set()) - {mine}
        return min(other) if other else None


def held_path(part, path, now) -> set:
    """The ids of the accounts that left `path` in this partition within the 30 days before `now`: removed ones still
    restorable, and ones moved away. A login that names the path counts them in either partition, so an account
    standing in there is never picked by its path alone (4.5.0 security review R3)."""
    held = {i['account']['id'] for i in part['removed'] if i['kind'] == 'account' and epoch(i['purge_after']) > now
            and i['account']['path'] == path}
    held |= {v['account'] for v in part.get('vacated', ())
             if v['place'] == 'p:' + path and epoch(v['at']) + api.RECOVERY_DAYS * DAY > now}
    return held


def held_at(part, origin, now) -> set:
    """The ids of the accounts that still hold `origin` as a fill origin though they no longer fill there: removed
    ones still restorable at `now`, and ones that left it by an edit within the 30 days before `now`. A login that names
    no account counts them (4.5.0 review F19); asked per origin, the answer stays small whatever the store holds. A read
    does not run maintenance, so the window is applied here, as maintain() applies it (data review R2)."""
    held = {i['account']['id'] for i in part['removed'] if i['kind'] == 'account' and epoch(i['purge_after']) > now
            and origin in i['account']['origins']}
    held |= {v['account'] for v in part.get('vacated', ())
             if v['place'] == 'o:' + origin and epoch(v['at']) + api.RECOVERY_DAYS * DAY > now}
    return held


def purge(part, item_ids):
    """Drop the named removed items now (a writer's pm.purge), all of them or none: an id that is not removed is
    absent. The ids of purged accounts are kept, as the 30-day purge keeps them, so adoption never brings one back.
    Returns the purged ids."""
    ids = set(item_ids)
    gone = [i for i in part['removed'] if i['item'] in ids]
    if len(gone) != len(ids):
        raise s.Coded('absent', 'No such removed item.')
    part['removed'] = [i for i in part['removed'] if i['item'] not in ids]
    accounts = [i['account']['id'] for i in gone if i['kind'] == 'account']
    if accounts:
        part['purged'] = (part.get('purged', []) + accounts)[-MAX_PURGED:]
    return [i['item'] for i in gone]


def restore(part, item_id, *, now):
    """Bring a removed item back. An account returns with its own Default (not a Default change), never onto a taken
    path; an entry returns as a history entry, never as the Default: into an account without passwords it becomes
    a provisional Default (default_confirmed false), which only the owner confirms."""
    item = next((i for i in part['removed'] if i['item'] == item_id), None) if isinstance(item_id, str) else None
    if item is None:
        raise s.Coded('absent', 'No such removed item.')
    if item['kind'] == 'account':
        account = item['account']
        if account['id'] in part['accounts'] or any(a['path'] == account['path'] for a in part['accounts'].values()):
            raise s.Coded('exists', 'An account holds that id or path now.')
        if len(part['accounts']) >= api.MAX_ACCOUNTS:
            raise s.Coded('too_large')
        part['accounts'][account['id']] = account
        touch(account, now)
        result = {'kind': 'account', 'account': account, 'entry': None}
    else:
        account = part['accounts'].get(item['account']['account_id'])
        if account is None:
            raise s.Coded('absent', 'The entry\'s account is not here; restore the account first.')
        entry = item['account']['entry']
        if entry_with_value(account, entry['value']) is not None or any(
                e['id'] == entry['id'] for e in account['history']):
            raise s.Coded('duplicate_value')
        if len(account['history']) >= api.MAX_HISTORY:
            raise s.Coded('too_large')
        account['history'].append(entry)
        if account['default'] is None:
            account['default'], account['default_confirmed'] = entry['id'], False
        touch(account, now)
        result = {'kind': 'entry', 'account': account, 'entry': entry}
    part['removed'] = [i for i in part['removed'] if i['item'] != item_id]
    return result


# ---------- private-host certificate exceptions (R12 c) ----------

def cert_accept(account, host, sha256, error, *, by, now):
    """A new exception for (host, sha256) on this account. The same pair again is `exists`; a host that is not
    private or not among the account's origins is `refused`; a full list is `too_large`. A new certificate for a
    host keeps the older records, so the history shows; revoke clears them all. Not a Default change."""
    try:
        cert_host(host)
    except Invalid:
        raise s.Coded('refused', 'Certificate exceptions are for private hosts only.') from None
    if host not in origin_hosts(account):
        raise s.Coded('refused', 'The host is not one of the account\'s origins; add the origin first.')
    if any(e['host'] == host and e['sha256'] == sha256 for e in account['cert_exceptions']):
        raise s.Coded('exists')
    if len(account['cert_exceptions']) >= MAX_EXCEPTIONS:
        raise s.Coded('too_large', 'The account holds MAX_CERT_EXCEPTIONS exceptions; revoke one first.')
    record = {'host': host, 'sha256': sha256, 'error': error, 'accepted_by': dict(by), 'accepted_at': iso(now)}
    validate_cert_exception(record, origin_hosts(account))
    account['cert_exceptions'].append(record)
    touch(account, now)
    return record


def cert_revoke(account, host, *, now):
    """Remove every exception of `host` from this account: their number; not_found when it holds none."""
    kept = [e for e in account['cert_exceptions'] if e['host'] != host]
    removed = len(account['cert_exceptions']) - len(kept)
    if not removed:
        raise s.Coded('not_found', 'The account holds no exception for that host.')
    account['cert_exceptions'] = kept
    touch(account, now)
    return removed


def cert_holds(body, host, sha256) -> bool:
    """Whether any account of either partition holds an exception for exactly this host and leaf (removed accounts
    hold none until they are restored)."""
    for part in body['partitions'].values():
        for account in part['accounts'].values():
            for item in account['cert_exceptions']:
                if item['host'] == host and hmac.compare_digest(item['sha256'], sha256):
                    return True
    return False


def prune_cert_exceptions(account) -> list:
    """After the account's origins changed: the exceptions whose host is no longer among them go (the hosts that
    went, sorted). An exception always names a host of its account's origins."""
    hosts = origin_hosts(account)
    gone = sorted({e['host'] for e in account['cert_exceptions'] if e['host'] not in hosts})
    if gone:
        account['cert_exceptions'] = [e for e in account['cert_exceptions'] if e['host'] in hosts]
    return gone


# ---------- maintenance at each write: purge and expiry ----------

def maintain(body, now):
    """Purge removed items past purge_after; expire pending proposals past expires_at; drop decided proposals after
    RECOVERY_DAYS. Returns the proposals that expired now; commit trims the retained map after changes."""
    for part in body['partitions'].values():
        gone = [i['account']['id'] for i in part['removed'] if epoch(i['purge_after']) <= now and i['kind'] == 'account']
        part['removed'] = [i for i in part['removed'] if epoch(i['purge_after']) > now]
        if part.get('vacated'):
            part['vacated'] = [v for v in part['vacated'] if epoch(v['at']) + api.RECOVERY_DAYS * DAY > now]
        if gone:
            # An account adopted without a password keeps its ACCOUNT record in Infisical, so its id is kept after
            # the purge and adoption skips it, instead of bringing back an account the owner removed (F8).
            part['purged'] = (part.get('purged', []) + gone)[-MAX_PURGED:]
    expired = []
    for proposal in body['proposals'].values():
        if proposal['state'] == 'pending' and epoch(proposal['expires_at']) <= now:
            proposal['state'] = 'expired'
            proposal['decided'] = {'channel': 'expiry', 'decision': 'expired', 'at': iso(now)}
            proposal.pop('value', None)
            expired.append(proposal)
    keep = {}
    for key, proposal in sorted(body['proposals'].items(), key=lambda kv: kv[1]['created_at'], reverse=True):
        closed = proposal['state'] != 'pending'
        stamp = (proposal['decided'] or {}).get('at') or proposal['expires_at']
        if closed and epoch(stamp) + api.RECOVERY_DAYS * DAY <= now:
            continue
        keep[key] = proposal
    body['proposals'] = keep
    return expired


def trim_proposals(body):
    """Make room after insertion, under the write lock: keep every pending record, then the newest closed records
    that fit MAX_PROPOSALS. The pending admission limit is separate, so legacy queues are never trimmed."""
    proposals = body['proposals']
    if not isinstance(proposals, dict):
        raise Invalid('Proposals are a bounded map.')
    excess = len(proposals) - MAX_PROPOSALS
    if excess <= 0:
        return
    closed = []
    for key, proposal in proposals.items():
        # Eviction must not hide an invalid record from commit's schema validation.
        validate_proposal(proposal)
        if key != proposal['id']:
            raise Invalid('Proposals are keyed by their id.')
        if proposal['state'] != 'pending':
            closed.append((key, proposal))
    for key, _ in sorted(closed, key=lambda kv: kv[1]['created_at'])[:excess]:
        del proposals[key]


def proposal_state(proposal, now):
    """The state a reader sees: a pending proposal past its expiry is expired, written or not."""
    if proposal['state'] == 'pending' and epoch(proposal['expires_at']) <= now:
        return 'expired'
    return proposal['state']


def pending_for(body, partition, account_id, now):
    return [p for p in body['proposals'].values() if p['partition'] == partition and p['account'] == account_id
            and proposal_state(p, now) == 'pending']


# ---------- views: never a value or a note ----------

def legacy_record(account):
    """The schema-1 ACCOUNT shape the 4.4 private UI and native.records() read, without the note."""
    record = {'schema_version': 1, 'id': account['id'], 'label': account['label'], 'service': account['service'],
              'origins': list(account['origins']), 'auth': account['auth'], 'totp_auto': account['totp']['auto']}
    if account['username']:
        record['username'] = account['username']
    if account['login_url']:
        record['login_url'] = account['login_url']
    if account['idp_account']:
        record['idp_account'] = account['idp_account']
    return record


def schema1_record(account):
    """pm.get ACCOUNT: the schema-1 record JSON as in 4.4 (the note is NOTE's)."""
    return canonical(legacy_record(account))


def entry_view(account, entry):
    out = {'id': entry['id'], 'source': entry['added_by']['source'], 'added_at': entry['added_at'],
           'added_by': dict(entry['added_by']), 'last_login': copy.deepcopy(entry['last_login']),
           'default': entry['id'] == account['default']}
    if 'login_retry' in entry:
        out['login_retry'] = dict(entry['login_retry'])
    return out


def view(account, short_counts):
    """pm.tree's VIEW, with the 4.4 fields (record, versions, has_password, has_totp, names, short_unique)."""
    revision = account['revision']
    versions = {'ACCOUNT': revision}
    if account['default'] is not None:
        versions['PASSWORD'] = revision
    if account['totp']['seed'] is not None:
        versions['TOTP_SEED'] = revision
    short, qualified = names(account['path'])
    return {'id': account['id'], 'path': account['path'], 'label': account['label'], 'service': account['service'],
            'username': account['username'], 'site': account['site'], 'origins': list(account['origins']),
            'login_url': account['login_url'], 'auth': account['auth'], 'idp_account': account['idp_account'],
            'totp': {'has_seed': account['totp']['seed'] is not None, 'auto': account['totp']['auto']},
            'has_note': bool(account['note']), 'history': [entry_view(account, e) for e in account['history']],
            'default': account['default'], 'default_confirmed': account['default_confirmed'],
            'sync': {'marked': account['sync']['marked'], 'state': account['sync']['state'],
                     'last': last_brief(account['sync']['last']), **({'seed': True} if seed_synced(account) else {})},
            'cert_exceptions': copy.deepcopy(account['cert_exceptions']), 'last_use': copy.deepcopy(account['last_use']),
            'revision': revision, 'created_at': account['created_at'], 'updated_at': account['updated_at'],
            'names': [short, qualified], 'short_unique': short_counts.get(short, 0) == 1, 'status': 'ok',
            'record': legacy_record(account), 'versions': versions, 'has_password': account['default'] is not None,
            'has_totp': account['totp']['seed'] is not None}


def last_brief(result):
    """A view's sync.last: {outcome, at, pending}. The full RESULT stays in pm.sync answers, proposals and the
    audit, so a tree of MAX_ACCOUNTS accounts fits om_pm_api.MAX_RESPONSE."""
    return None if result is None else {k: result.get(k) for k in ('outcome', 'at', 'pending')}


def short_counts(part):
    counts = {}
    for account in part['accounts'].values():
        short = names(account['path'])[0]
        counts[short] = counts.get(short, 0) + 1
    return counts


def sorted_accounts(part):
    return sorted(part['accounts'].values(), key=lambda a: a['path'])


def account_brief(account):
    return {'id': account['id'], 'path': account['path'], 'label': account['label'], 'site': account['site'],
            'username': account['username']}


def proposal_view(proposal, account, now):
    brief = account_brief(account) if account is not None else {'id': proposal['account'], 'path': None,
                                                                  'label': None, 'site': None, 'username': None}
    return {'id': proposal['id'], 'state': proposal_state(proposal, now), 'kind': proposal['kind'], 'account': brief,
            'old_entry': proposal['old_entry'], 'new_entry': proposal['new_entry'],
            'proposer': dict(proposal['proposer']), 'created_at': proposal['created_at'],
            'expires_at': proposal['expires_at'], 'channels': list(proposal['channels']),
            'decided': copy.deepcopy(proposal['decided']), 'applied': copy.deepcopy(proposal['applied']),
            'sync': copy.deepcopy(proposal['sync'])}


def accounts_row(account):
    """pm.accounts: the rows logins resolve from."""
    return {'id': account['id'], 'path': account['path'], 'label': account['label'], 'service': account['service'],
            'username': account['username'], 'origins': list(account['origins']), 'auth': account['auth'],
            'has_password': account['default'] is not None, 'has_totp': account['totp']['seed'] is not None,
            'idp_account': account['idp_account'], 'totp_auto': account['totp']['auto'], 'default': account['default'],
            'entries': [e['id'] for e in account['history']]}


def removed_view(part, item):
    if item['kind'] == 'account':
        account = item['account']
        entry = None
    else:
        account_id = item['account']['account_id']
        account = part['accounts'].get(account_id) or next(
            (i['account'] for i in part['removed'] if i['kind'] == 'account' and i['account']['id'] == account_id),
            {'id': account_id, 'path': None, 'label': None, 'username': None})
        e = item['account']['entry']
        entry = {'id': e['id'], 'source': e['added_by']['source'], 'added_at': e['added_at'],
                 'was_default': item['account']['was_default']}
    out = {'item': item['item'], 'kind': item['kind'],
           'account': {k: account.get(k) for k in ('id', 'path', 'label', 'username')},
           'removed_at': item['removed_at'], 'removed_by': dict(item['removed_by']), 'purge_after': item['purge_after']}
    if entry is not None:
        out['entry'] = entry
    return out


# ---------- search (R5) ----------

SEARCHED = ('label', 'service', 'site', 'origins', 'username', 'path', 'note')
MAX_QUERY = 200


def search(part, query):
    """Case-insensitive (casefold), Unicode-aware substring search over label, service, site, origins, username,
    path and note: [(account, [fields that matched])]. The note is searched, never returned."""
    if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY or '\x00' in query:
        raise s.Coded('refused', 'A query is 1 to 200 characters.')
    try:
        query.encode('utf-8')
    except UnicodeEncodeError:
        raise s.Coded('refused', 'A query is UTF-8 text.') from None
    needle = query.casefold()
    found = []
    for account in sorted_accounts(part):
        fields = []
        for field in SEARCHED:
            value = account[field]
            texts = value if isinstance(value, list) else [value]
            if any(needle in text.casefold() for text in texts):
                fields.append(field)
        if fields:
            found.append((account, fields))
    return found


# ---------- the store on disk ----------

class Store:
    """The store under `base` (the broker's state folder). clock() gives the time in seconds."""

    def __init__(self, base=None, *, clock=None, lock_seconds=None, reserve=0):
        self.base = pathlib.Path(base) if base is not None else STATE
        self.clock = clock or time.time
        self.lock_seconds = LOCK_SECONDS if lock_seconds is None else lock_seconds
        #: Bytes below MAX_STORE this store's commits leave free unless a commit says otherwise: the broker sets the
        #: caller's reserve (AGENT_RESERVE or OWNER_RESERVE); CE's own bookkeeping commits pass reserve=0.
        self.reserve = reserve
        self._held = 0
        self._lock_fd = -1

    @property
    def folder(self) -> pathlib.Path:
        return self.base / FOLDER

    @staticmethod
    def _private_dir(path):
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise s.Coded('refused', 'Unsafe Password Manager state folder.')

    def _folder(self, create=False) -> pathlib.Path:
        try:
            self._private_dir(self.base)
        except FileNotFoundError:
            raise s.Coded('refused', 'The broker has no state folder.') from None
        try:
            self._private_dir(self.folder)
        except FileNotFoundError:
            if not create:
                raise
            with contextlib.suppress(FileExistsError):
                os.mkdir(self.folder, 0o700)
            os.chmod(self.folder, 0o700)
            self._private_dir(self.folder)
        return self.folder

    # -- the lock --

    @contextlib.contextmanager
    def locked(self):
        """The broker's write lock (reentrant within this process)."""
        if self._held:
            self._held += 1
            try:
                yield
            finally:
                self._held -= 1
            return
        try:
            self._private_dir(self.base)
        except FileNotFoundError:
            raise s.Coded('refused', 'The broker has no state folder.') from None
        fd = os.open(self.base / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or st.st_mode & 0o077:
                raise s.Coded('refused', 'Unsafe write lock.')
            deadline = time.monotonic() + self.lock_seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise s.Coded('busy') from None
                    time.sleep(0.05)
            self._held = 1
            try:
                yield
            finally:
                self._held = 0
        finally:
            os.close(fd)

    # -- reading --

    def _read_private(self, name, limit):
        """(bytes, stat) of a private file in the folder; FileNotFoundError when it is not there."""
        fd = os.open(self.folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            # No link count above one (a second name is never the broker's). Zero is a file a commit replaced after this
            # open (readers take no lock): the complete previous document, which a lock-free reader may read.
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink > 1 or st.st_mode & 0o077:
                raise s.Coded('refused', 'Unsafe Password Manager state file.')
            raw = f.read(limit + 1)
        return raw, st

    def room(self, reserve=None) -> int:
        """Bytes a commit may still add under this store's reserve (or `reserve`), from store.json's size now."""
        try:
            size = os.lstat(self.folder / STORE).st_size
        except OSError:
            size = 0
        return MAX_STORE - (self.reserve if reserve is None else reserve) - size

    def state(self) -> str:
        """ok, store_not_initialized, store_missing, store_corrupt or store_newer, without raising."""
        try:
            self.load()
        except s.Coded as e:
            return e.code
        return 'ok'

    def _absent(self):
        try:
            self._folder()
            os.lstat(self.folder / MARKER)
        except FileNotFoundError:
            return s.Coded('store_not_initialized')
        return s.Coded('store_missing')

    def raw(self) -> bytes:
        try:
            self._folder()
            raw, _ = self._read_private(STORE, MAX_STORE)
        except FileNotFoundError:
            raise self._absent() from None
        if len(raw) > MAX_STORE:
            raise s.Coded('store_corrupt', 'The store exceeds its size bound.')
        return raw

    def load(self) -> dict:
        """The verified document: {format, schema_version, store_id, generation, written_at, body_sha256, body}."""
        return decode(self.raw())

    def body(self) -> dict:
        return self.load()['body']

    def snapshot(self):
        """(document bytes, generation) read under the write lock, for the backup lane (R14)."""
        with self.locked():
            raw = self.raw()
            document = decode(raw)
        return raw, document['generation']

    def initialized(self) -> bool:
        """Whether a store exists or once existed; False on a machine where the broker never ran."""
        if not self.base.exists():
            return False
        try:
            self._folder()
        except FileNotFoundError:
            return False
        return (self.folder / STORE).exists() or (self.folder / MARKER).exists()

    # -- writing --

    @contextlib.contextmanager
    def writing(self, *, create=False):
        """Hold the lock and yield a Transaction on a private copy of the current body. Nothing is written unless
        the transaction commits. `create` (adoption only) starts a new store when none was ever initialized; a
        missing, corrupt or newer store is refused even then."""
        with self.locked():
            try:
                document = self.load()
            except s.Coded as e:
                if not (create and e.code == 'store_not_initialized'):
                    raise
                document = {'store_id': str(uuid.uuid4()), 'generation': 0, 'body': empty_body()}
            yield Transaction(self, document)

    def _write(self, chunks, renamed=None):
        """Replace store.json with the concatenation of `chunks` (bytes), atomically. `renamed` runs the moment the new
        document is in place, before the folder's fsync and the marker, so a failure after that point never leaves the
        caller believing the previous document is still the store."""
        folder = self._folder(create=True)
        for stale in folder.glob('.store.*.tmp'):
            with contextlib.suppress(OSError):
                os.unlink(stale)
        temporary = folder / ('.store.' + uuid.uuid4().hex + '.tmp')
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                _step('created')
                for chunk in chunks:
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(fd, view):]
                    view = None
                _step('written')
                os.fsync(fd)
                _step('synced')
            finally:
                os.close(fd)
            os.replace(temporary, folder / STORE)
            if renamed is not None:
                renamed()
            _step('renamed')
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        self._sync_folder()
        _step('dir_synced')
        if not (folder / MARKER).exists():
            marker = os.open(folder / MARKER, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.fsync(marker)
            finally:
                os.close(marker)
            self._sync_folder()

    def _sync_folder(self):
        dfd = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def backup_state(self, generation, store_id=None):
        """The backup count for pm.status and pm.tree. Only the backup lane writes backup.json (om_pm_preserve,
        write_backed_up); one it wrote for another store (a re-adopted or restored one: another store_id), or one
        that names no store, means this store was never backed up (4.5.0 review F16)."""
        backed = baseline = None
        warning = {}
        with contextlib.suppress(OSError, ValueError, s.Refusal):
            raw, _ = self._read_private(BACKUP, 4096)
            data = json.loads(raw)
            if (isinstance(data, dict) and type(data.get('generation')) is int and data['generation'] >= 1
                    and store_id is not None and data.get('store_id') == store_id):
                warning = {'backup_warning': BACKUP_WARNING}
                from om_core import preserve_state_settings
                repo = preserve_state_settings(refused_cls=ValueError)['state_repo']
                if data.get('repo') == repo and data.get('branch') == BACKUP_BRANCH:
                    if (re.fullmatch('[0-9a-f]{40}', str(data.get('commit')))
                            and re.fullmatch('[0-9a-f]{64}', str(data.get('sha256')))):
                        backed = baseline = data['generation']
                        warning = {}
                    elif data.get('commit', '') is None and data.get('sha256', '') is None:
                        baseline = data['generation']
                        warning = {'backup_warning': RESTORE_WARNING}
        return {'generation': generation, 'backed_up_generation': backed,
                'pending_changes': None if baseline is None or generation is None else max(generation - baseline, 0), **warning}

    # -- the audit (R9): never blocks, never fails the operation --

    def audit(self, entry: dict, stream=None):
        """Append one nonsecret line to its stream: `stream` when CE's own code names it (`changes` for its own
        events), else the one audit_stream() chooses. A failure is counted in audit.failures and otherwise ignored.
        `ns`, the write time in nanoseconds, orders the streams' lines when they are read together."""
        try:
            line = (canonical(dict(entry, ns=time.time_ns())) + '\n').encode('utf-8')
            if len(line) > AUDIT_LINE:
                raise ValueError('audit line too long')
            folder = self._folder(create=True)
            current, older = AUDIT_STREAMS[stream if stream in AUDIT_STREAMS else audit_stream(entry)]
            fd = os.open(folder / current, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                    raise OSError('unsafe audit file')
                for _ in range(20):
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(0.005)
                else:
                    raise OSError('audit busy')
                if st.st_size >= AUDIT_ROTATE * 64 and _lines(folder / current) >= AUDIT_ROTATE:
                    os.replace(folder / current, folder / older)
                    rotated = os.open(folder / current, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL
                                      | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                    try:
                        os.write(rotated, line)
                    finally:
                        os.close(rotated)
                else:
                    os.write(fd, line)
            finally:
                os.close(fd)
        except Exception:
            with contextlib.suppress(Exception):
                fd = os.open(self.folder / AUDIT_FAILURES, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                             | os.O_CLOEXEC, 0o600)
                try:
                    os.write(fd, b'x')
                finally:
                    os.close(fd)

    def _audit_lines(self, name):
        """Each line of one audit file, as a dict, oldest first, read a line at a time (never the whole file); nothing
        when the file is absent or unsafe. Unreadable lines are skipped."""
        try:
            fd = os.open(self.folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink > 1 or st.st_mode & 0o077:
                return
            while True:
                line = f.readline(AUDIT_LINE + 2)
                if not line:
                    return
                if not line.endswith(b'\n') and len(line) > AUDIT_LINE:
                    # A line longer than any CE writes (a damaged file): skip to its end, never reading it whole.
                    while line and not line.endswith(b'\n'):
                        line = f.readline(AUDIT_LINE + 2)
                    continue
                with contextlib.suppress(ValueError):
                    item = json.loads(line)
                    if isinstance(item, dict):
                        yield item

    def audit_entries(self, *, limit=None, match=None):
        """The kept audit lines of every stream that `match` accepts, oldest first by write time; with `limit`, only
        the newest `limit` of them. Read a line at a time and kept in a bounded window per stream, so a reader stays
        within MemoryMax however full the streams are (4.5.0 review F9, D1)."""
        kept = []
        for current, older in AUDIT_STREAMS.values():
            window = collections.deque(maxlen=limit) if limit is not None else []
            for name in (older, current):
                for item in self._audit_lines(name):
                    if match is None or match(item):
                        window.append(item)
            kept.extend(window)
        kept.sort(key=lambda item: item.get('ns') if type(item.get('ns')) is int else 0)
        return kept[-limit:] if limit is not None else kept

    def audit_summary(self) -> dict:
        """{entries, oldest} without parsing the streams: newlines are counted in chunks, and only each file's first
        line is read for the oldest time."""
        entries, oldest = 0, None
        for current, older in AUDIT_STREAMS.values():
            for name in (older, current):
                try:
                    fd = os.open(self.folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                except OSError:
                    continue
                with os.fdopen(fd, 'rb') as f:
                    st = os.fstat(f.fileno())
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink > 1 \
                            or st.st_mode & 0o077:
                        continue
                    first = f.readline(AUDIT_LINE + 1)
                    lines = first.count(b'\n')
                    while True:
                        chunk = f.read(1 << 16)
                        if not chunk:
                            break
                        lines += chunk.count(b'\n')
                entries += lines
                with contextlib.suppress(ValueError):
                    item = json.loads(first)
                    if isinstance(item, dict) and type(item.get('ns')) is int and isinstance(item.get('at'), str) \
                            and (oldest is None or item['ns'] < oldest[0]):
                        oldest = (item['ns'], item['at'])
        return {'entries': entries, 'oldest': oldest[1] if oldest else None}

    def audit_failures(self) -> int:
        try:
            return os.lstat(self.folder / AUDIT_FAILURES).st_size
        except OSError:
            return 0


def audit_stream(entry) -> str:
    """Which stream a caller's audit line belongs to: a successful use of a value is `reads`; a change that took
    effect is `changes`; searches, import previews, refusals, errors and syncs that changed nothing are `other`. CE's
    own events (expiry, adoption, backups) and a write that changed nothing name their stream when they audit."""
    op, outcome = entry.get('op'), entry.get('outcome')
    if op in USE_OPS and outcome == 'ok':
        return 'reads'
    if entry.get('principal') is None:
        return 'other'       # a caller CE could not classify; CE's own events name the changes stream themselves
    if (outcome in CHANGED_OUTCOMES and op not in USE_OPS and op not in ('pm.search', 'pm.resolve')
            and not (op == 'pm.import' and entry.get('action') == 'preview')):
        return 'changes'
    return 'other'


def _lines(path) -> int:
    count = 0
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                return count
            count += chunk.count(b'\n')


class Transaction:
    """The current body under the write lock, this transaction's own (each writing() loads it afresh), changed in
    place. commit() validates it and writes it as the next generation when its digest differs from the one on disk
    (or when forced); maintenance (purge, proposal expiry) is applied first and its expired proposals are listed in
    `expired`. An exception inside writing() discards every change: nothing is written unless commit() is called.
    No second copy of the body is kept: a full-size store is the broker's largest allocation (MemoryMax)."""

    def __init__(self, store, document):
        self.store = store
        self.store_id = document['store_id']
        self.generation = document['generation']
        self.body = document['body']
        self.sha256 = document.get('body_sha256')
        self.now = store.clock()
        self.expired = maintain(self.body, self.now)

    def partition(self, name):
        return self.body['partitions'][name]

    def commit(self, *, force=False, reserve=None) -> int:
        """Write the body when it changed (or force). Returns the generation now on disk. The write is refused
        too_large when it would leave less than `reserve` bytes (the store's own by default) below MAX_STORE."""
        try:
            trim_proposals(self.body)             # after insertion, before validation or serialization
        except Invalid:
            raise s.Coded('refused', 'The change would leave the store invalid; nothing was written.') from None
        blob = None
        try:
            blob = canonical(self.body).encode('utf-8')
        except UnicodeEncodeError:
            blob = None                          # its .object is the whole store text: refused below, outside
        if blob is None:
            raise s.Coded('refused', 'The change would leave the store invalid; nothing was written.')
        sha256 = hashlib.sha256(blob).hexdigest()
        if not force and sha256 == self.sha256:
            return self.generation
        try:
            validate_body(self.body)
        except Invalid:
            raise s.Coded('refused', 'The change would leave the store invalid; nothing was written.') from None
        generation = self.generation + 1
        rest = canonical({'format': FORMAT, 'schema_version': SCHEMA, 'store_id': self.store_id,
                          'generation': generation, 'written_at': iso(self.store.clock()), 'body_sha256': sha256})
        # canonical(document), written in pieces without serializing or copying the body twice: "body" sorts first.
        chunks = (b'{"body":', blob, b',' + rest[1:].encode('utf-8'))
        if sum(map(len, chunks)) > MAX_STORE - (self.store.reserve if reserve is None else reserve):
            raise s.Coded('too_large', 'The store would exceed its size bound; nothing was written.')
        def renamed():
            # 4.5.0 review F12: the new document is the store from here on, even if the folder's fsync then fails.
            self.generation, self.sha256 = generation, sha256
        self.store._write(chunks, renamed)
        blob = chunks = None
        for proposal in self.expired:            # recorded once, by the write that first stored the expiry
            self.store.audit({'at': iso(self.store.clock()), 'principal': None, 'mode': 'expiry', 'op': 'pm.propose',
                              'action': 'expired', 'partition': proposal['partition'], 'account': proposal['account'],
                              'proposal': proposal['id'], 'outcome': 'proposal_expired'}, stream='changes')
        self.expired = []
        return generation


def decode(raw: bytes) -> dict:
    """The verified document from its bytes; store_corrupt or store_newer otherwise."""
    document = None
    try:
        document = json.loads(raw, object_pairs_hook=s.no_duplicates)
    except (ValueError, s.Refusal):
        document = None                  # the JSONDecodeError holds the document (values): refused below
    raw = None
    if not isinstance(document, dict) or document.get('format') != FORMAT:
        raise s.Coded('store_corrupt')
    version = document.get('schema_version')
    if type(version) is not int or version < 1:
        raise s.Coded('store_corrupt')
    if version > SCHEMA:
        raise s.Coded('store_newer')
    if (set(document) != {'format', 'schema_version', 'store_id', 'generation', 'written_at', 'body_sha256', 'body'}
            or not isinstance(document['store_id'], str) or not UUID4.fullmatch(document['store_id'])
            or type(document['generation']) is not int or document['generation'] < 1
            or not isinstance(document['written_at'], str) or not ISO.fullmatch(document['written_at'])
            or not isinstance(document['body_sha256'], str)):
        raise s.Coded('store_corrupt')
    try:
        matches = hmac.compare_digest(digest(document['body']), document['body_sha256'])
    except (TypeError, ValueError):
        matches = False
    if not matches:
        raise s.Coded('store_corrupt')
    try:
        validate_body(document['body'])
    except Invalid:
        raise s.Coded('store_corrupt') from None
    return document
