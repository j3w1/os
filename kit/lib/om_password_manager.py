"""The Password Manager: the owner's accounts, held in the root broker's local store, reached only through the broker.

The store of record is local (om_pm_store, PES #149 R1): accounts with their password history and Default, notes,
TOTP seeds, proposals and the audit. Infisical's `password-manager` project mirrors only marked accounts (R6): one
folder per account, /<category>/<service>/<account>/, holding PASSWORD (the Default), ACCOUNT (nonsecret JSON), NOTE and,
only while the account's own switch is on, TOTP_SEED.
Three parts live here:

- serve(): the root broker's pm.* operations (om_pm_api.OPERATIONS) for a kernel-classified principal, from the
  local store. pm.get, pm.fill and pm.totp never touch the network; sync goes through om_pm_sync, and Default
  proposals through the Telegram relay.
- The 4.4 Infisical layer: Vault (exactly the allowlisted calls), discover(), read_field(), encode() / decode(), the
  journal and write(). Adoption (adopt(), the R1 migration) reads through it; sync and Hermes's rows use it.
- adopt(): the R1 migration, run by om-pm-adopt.service (om_secrets_broker adopt).

The CLI is om_pm_cli, a client of the broker (om_pm_api.call).

Values cross the broker socket as base64 of their UTF-8 bytes. Values stored in Infisical follow the exact-value
contract in encode() / decode(), because Infisical trims the edges of what it stores. docs/secure/SECRETS.md is the contract.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import stat
import time
import unicodedata
import urllib.parse
import uuid

import om_pm_api as api
import om_pm_store as pms
import om_secrets as s

ALIASES = s.PM_ALIASES
SEGMENT = re.compile(r'[a-z0-9][a-z0-9_-]{0,62}\Z')
SECRET_KEYS = ('PASSWORD', 'TOTP_SEED')
RECORD = 'ACCOUNT'
KEYS = SECRET_KEYS + (RECORD, 'NOTE')
#: What a name may end with; USERNAME is ACCOUNT.username.
FIELDS = ('PASSWORD', 'TOTP_SEED', 'USERNAME', 'ACCOUNT')
NAME = re.compile(r'[A-Z0-9][A-Z0-9_]{0,255}\Z')
AUTH = ('password', 'sso', 'passkey', 'other')
UUID4 = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
MAX_PASSWORD = 4096           # UTF-8 bytes, before encoding
MAX_TOTP = 256                # base32 characters
MAX_RECORD = 4096             # UTF-8 bytes of the canonical ACCOUNT JSON
MAX_DEPTH = 20                # the vault lists secrets 20 folders deep; deeper is reported partial
MAX_ITEMS = 20000
TEXT_LIMITS = {'label': 120, 'service': 120, 'username': 320, 'note': 500}
MAX_ORIGINS = 16
#: A listed secret without a type is shared: a machine identity has no personal secrets, and none are requested.
SHARED = ('shared', None)
ENCODED = 'ce-enc:'
B64 = 'ce-enc:b64:'
#: Beyond what Python calls whitespace: what JavaScript's trim also removes. Encoding more than needed is harmless.
TRIM_EXTRA = frozenset('\ufeff\u180e')

STATE = pathlib.Path('/var/lib/om-secrets-broker')
SIGN_IN = 'sign-in.json'                 # the last Infisical sign-in (om_secrets.record_sign_in), read by the monitor
LOCK_SECONDS = 20
JOURNAL_LIMIT = 1024 * 1024
JOURNAL_KEEP = 200
OPEN = ('pending', 'unknown', 'interrupted')
CACHE_LIMIT = 4 * 1024 * 1024
CACHE_ENTRIES = 4096

#: pm.totp: a code with less than this many seconds left is not handed out; the broker waits for the next one.
TOTP_MIN_VALID = 5
#: systemd-timesyncd creates this once the clock is synchronized.
TIMESYNC_FLAG = pathlib.Path('/run/systemd/timesync/synchronized')
#: What timedatectl reports as NTPSynchronized: the kernel's maximum clock error (adjtimex) below 16 s.
MAX_CLOCK_ERROR_US = 16_000_000

#: Who may call what is om_pm_api's: principals mapped from the kernel (om_pm_api.principal), never a mode table here.
#: The 4.4 Infisical write (write(), for Hermes's root rows until they reach the broker): what each action takes
#: beside operation, alias, action and account (required, optional). The private UI's server checks its requests
#: against this table too.
WRITE_FIELDS = {
    'add_account': ({'record'}, {'acknowledge_unknown'}),
    'set': ({'field', 'value_b64'}, {'expected_version', 'acknowledge_unknown'}),
    'meta': ({'changes'}, {'expected_version', 'acknowledge_unknown'}),
    'remove_field': ({'field'}, {'expected_version', 'acknowledge_unknown'}),
    'remove_account': (set(), {'acknowledge_unknown'}),
    'move_account': ({'to'}, {'acknowledge_unknown'}),
}
WRITE_BASE = frozenset({'operation', 'alias', 'action', 'account'})
WRITE_OPTIONAL = frozenset(f for required, optional in WRITE_FIELDS.values() for f in required | optional)


# ---------- exact values ----------

def checked_text(value):
    """UTF-8 text without NUL, nonempty; refuses lone surrogates rather than altering them."""
    valid = isinstance(value, str) and bool(value) and '\x00' not in value
    if valid:
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:       # its .object is the value: refused below, outside this except
            valid = False
    if not valid:
        raise s.Coded('refused', 'A value is nonempty UTF-8 text without NUL.')
    return value


def trimmable(char):
    return char.isspace() or char in TRIM_EXTRA or unicodedata.category(char) == 'Zs'


def encode(value):
    """The stored form: verbatim, or om-enc:b64: + base64(UTF-8) when the vault would alter or misread it."""
    text = checked_text(value)
    if trimmable(text[0]) or trimmable(text[-1]) or '${' in text or text.startswith(ENCODED):
        return B64 + base64.b64encode(text.encode('utf-8')).decode('ascii')
    return text


def decode(stored):
    """The exact value of a stored form; a malformed om-enc: value is refused, never passed through."""
    if not isinstance(stored, str) or not stored or '\x00' in stored:
        raise s.Coded('malformed', 'Missing, empty or nonrepresentable stored value.')
    if not stored.startswith(ENCODED):
        return stored
    payload = stored[len(B64):] if stored.startswith(B64) else None
    text = None
    try:
        raw = base64.b64decode(payload.encode('ascii'), validate=True) if payload else b''
        if raw and base64.b64encode(raw).decode('ascii') == payload:
            text = raw.decode('utf-8')
    except (binascii.Error, UnicodeError, ValueError, AttributeError):
        text = None                      # a UnicodeDecodeError holds the bytes: refused below, outside this except
    raw = None
    if text is None or '\x00' in text:
        raise s.Coded('malformed', 'Malformed om-enc value.')
    return text


def checked_value(field, value):
    """A value CE stores under PASSWORD or TOTP_SEED, within its limits."""
    checked_text(value)
    if field == 'PASSWORD':
        if len(value.encode('utf-8')) > MAX_PASSWORD:
            raise s.Coded('refused', 'PASSWORD is at most 4096 UTF-8 bytes.')
    elif field == 'TOTP_SEED':
        if len(value) > MAX_TOTP or not re.fullmatch(r'[A-Z2-7]+=*', value):
            raise s.Coded('refused', 'TOTP_SEED is uppercase base32 (A-Z, 2-7), at most 256 characters.')
        try:
            valid = bool(base64.b32decode(value + '=' * (-len(value) % 8)))
        except (binascii.Error, ValueError):
            valid = False
        if not valid:
            raise s.Coded('refused', 'TOTP_SEED is not valid base32.')
    else:
        raise s.Coded('refused', 'Only PASSWORD and TOTP_SEED hold secret values.')
    return value


def value_from_b64(text):
    if not isinstance(text, str) or len(text) > 4 * (MAX_PASSWORD + 2) // 3 + 4:
        raise s.Coded('refused', 'Invalid value encoding.')
    value = None
    try:
        raw = base64.b64decode(text.encode('ascii'), validate=True)
        if base64.b64encode(raw).decode('ascii') == text:
            value = raw.decode('utf-8')
    except (binascii.Error, UnicodeError, ValueError):
        value = None                     # a UnicodeDecodeError holds the bytes: refused below, outside this except
    raw = None
    if value is None:
        raise s.Coded('refused', 'Invalid value encoding.')
    return value


def value_to_b64(value):
    return base64.b64encode(checked_text(value).encode('utf-8')).decode('ascii')


# ---------- account paths and names ----------

def account_path(text):
    """('category', 'service', 'account') from '/category/service/account' with or without a trailing slash."""
    if not isinstance(text, str) or len(text) > 200 or not text.startswith('/'):
        raise s.Coded('refused', 'An account path is /CATEGORY/SERVICE/ACCOUNT/.')
    parts = text[1:].removesuffix('/').split('/')
    if len(parts) != 3 or not all(SEGMENT.fullmatch(p) for p in parts):
        raise s.Coded('refused', 'An account path is /CATEGORY/SERVICE/ACCOUNT/ in lowercase slugs.')
    return tuple(parts)


def shown(parts):
    """The account path as CE prints it."""
    return '/' + '/'.join(parts) + '/'


def folder(parts):
    """The account path as the vault's secretPath."""
    return '/' + '/'.join(parts)


def word(segment):
    return segment.upper().replace('-', '_')


def short_name(parts):
    return word(parts[1]) + '_' + word(parts[2])


def qualified_name(parts):
    return word(parts[0]) + '_' + short_name(parts)


def matching(prefix, paths):
    return {p for p in paths if prefix in (short_name(p), qualified_name(p))}


def resolve_name(name, paths):
    """(account parts, field) for SERVICE_ACCOUNT_FIELD or CATEGORY_SERVICE_ACCOUNT_FIELD; never guessed."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise s.Coded('refused', 'A name is uppercase letters, digits and underscores.')
    field = next((f for f in FIELDS if name.endswith('_' + f)), None)
    if field is None:
        raise s.Coded('refused', 'A name ends with _PASSWORD, _TOTP_SEED, _USERNAME or _ACCOUNT.')
    found = matching(name[:-len(field) - 1], paths)
    if not found:
        raise s.Coded('absent', 'No account answers to that name.')
    if len(found) > 1:
        raise s.Coded('ambiguous', 'That name matches more than one account.')
    return found.pop(), field


def resolve_account(reference, paths):
    """An account from its path, or from any name of it with or without a _FIELD suffix."""
    if isinstance(reference, str) and reference.startswith('/'):
        parts = account_path(reference)
        if parts not in set(paths):
            raise s.Coded('absent', 'No such account.')
        return parts
    if not isinstance(reference, str) or not NAME.fullmatch(reference):
        raise s.Coded('refused', 'Give an account path or a name.')
    found = matching(reference, paths)
    field = next((f for f in FIELDS if reference.endswith('_' + f)), None)
    if field:
        found |= matching(reference[:-len(field) - 1], paths)
    if not found:
        raise s.Coded('absent', 'No account answers to that name.')
    if len(found) > 1:
        raise s.Coded('ambiguous', 'That name matches more than one account.')
    return found.pop()


# ---------- the ACCOUNT record ----------

HOST = r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
HTTPS_ORIGIN = re.compile(r'https://' + HOST + r'(?::([1-9][0-9]{0,4}))?\Z')
LOCAL_ORIGIN = re.compile(r'http://(?:localhost|127\.0\.0\.1)(?::([1-9][0-9]{0,4}))?\Z')
RECORD_REQUIRED = frozenset({'schema_version', 'id', 'label', 'service', 'origins', 'auth'})
RECORD_OPTIONAL = frozenset({'username', 'login_url', 'idp_account', 'totp_auto', 'note'})
#: What a caller may set; id and schema_version belong to CE.
EDITABLE = (RECORD_REQUIRED | RECORD_OPTIONAL) - {'schema_version', 'id'}
CLEARABLE = RECORD_OPTIONAL - {'totp_auto'}


def checked_origin(origin, environment):
    """An https origin, canonical (lowercase, no default port, no path); http://localhost and
    http://127.0.0.1 only in the dev environment."""
    if not isinstance(origin, str) or len(origin) > 300:
        raise s.Coded('refused', 'Invalid origin.')
    match = HTTPS_ORIGIN.fullmatch(origin)
    default = '443'
    if match is None and environment == 'dev':
        match = LOCAL_ORIGIN.fullmatch(origin)
        default = '80'
    if match is None or (match.group(1) and (int(match.group(1)) > 65535 or match.group(1) == default)):
        raise s.Coded('refused', 'An origin is https://HOST[:PORT] (http://localhost only in dev).')
    return origin


def checked_record_text(name, value):
    if (not isinstance(value, str) or not value or len(value) > TEXT_LIMITS[name]
            or any(unicodedata.category(c) in ('Cc', 'Cs') for c in value)):
        raise s.Coded('malformed', 'ACCOUNT.' + name + ' is short text without control characters.')
    return value


def checked_record(record, environment):
    """Validate an ACCOUNT record, schema v1; returns it with totp_auto made explicit."""
    if (not isinstance(record, dict) or not RECORD_REQUIRED <= set(record)
            or set(record) - RECORD_REQUIRED - RECORD_OPTIONAL):
        raise s.Coded('malformed', 'ACCOUNT has missing or unknown fields.')
    if type(record['schema_version']) is not int or record['schema_version'] != 1:
        raise s.Coded('malformed', 'Unsupported ACCOUNT schema.')
    if not isinstance(record['id'], str) or not UUID4.fullmatch(record['id']):
        raise s.Coded('malformed', 'ACCOUNT.id is a lowercase UUIDv4.')
    for name in ('label', 'service', 'username', 'note'):
        if name in record:
            checked_record_text(name, record[name])
    origins = record['origins']
    if (not isinstance(origins, list) or len(origins) > MAX_ORIGINS or len(set(map(str, origins))) != len(origins)):
        raise s.Coded('malformed', 'ACCOUNT.origins is a list of at most 16 distinct origins.')
    try:
        for origin in origins:
            checked_origin(origin, environment)
    except s.Coded:
        raise s.Coded('malformed', 'ACCOUNT.origins holds an origin this environment does not allow.') from None
    if record['auth'] not in AUTH:
        raise s.Coded('malformed', 'ACCOUNT.auth is password, sso, passkey or other.')
    if 'login_url' in record:
        url = record['login_url']
        try:
            parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        except ValueError:
            parsed = None
        if (parsed is None or len(url) > 2048 or any(c.isspace() or unicodedata.category(c) == 'Cc' for c in url)
                or '@' in parsed.netloc or parsed.scheme + '://' + parsed.netloc not in origins):
            raise s.Coded('malformed', 'ACCOUNT.login_url is a URL on one of the account\'s origins.')
    if 'idp_account' in record and (not isinstance(record['idp_account'], str)
                                    or not UUID4.fullmatch(record['idp_account']) or record['idp_account'] == record['id']):
        raise s.Coded('malformed', 'ACCOUNT.idp_account is another account\'s id.')
    result = dict(record)
    result.setdefault('totp_auto', False)
    if type(result['totp_auto']) is not bool:
        raise s.Coded('malformed', 'ACCOUNT.totp_auto is true or false.')
    if len(canonical(result).encode('utf-8')) > MAX_RECORD:
        raise s.Coded('malformed', 'ACCOUNT is at most 4096 bytes.')
    return result


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def parsed_record(stored, environment):
    """A stored ACCOUNT, for discovery and adoption: schema 1 (4.4), or schema 2, the record sync writes for a marked
    account (PES #149), returned in the schema-1 row shape."""
    text, record = decode(stored), None
    try:
        record = json.loads(text, object_pairs_hook=s.no_duplicates)
    except (ValueError, TypeError):
        record = None                    # a JSONDecodeError holds the text as .doc: refused below
    text = None
    if record is None:
        raise s.Coded('malformed', 'ACCOUNT is not a JSON object.')
    if isinstance(record, dict) and type(record.get('schema_version')) is int and record['schema_version'] == 2:
        return synced_record(record, environment)
    return checked_record(record, environment)


def synced_record(record, environment):
    """A schema-2 ACCOUNT (om_pm_api.SYNCED_ACCOUNT_FIELDS, every field present), validated by the store's rules
    (om_pm_api origins, om_pm_store limits), in the schema-1 row shape discovery returns: no username when it is
    empty, no login_url when it is null, totp_auto false (sync never writes TOTP settings). checked_record and the 4.4
    write() stay schema 1."""
    try:
        if not isinstance(record, dict) or set(record) != set(api.SYNCED_ACCOUNT_FIELDS):
            raise pms.Invalid('fields')
        if not isinstance(record['id'], str) or not pms.UUID4.fullmatch(record['id']):
            raise pms.Invalid('id')
        pms._display(record['label'], pms.LIMITS['label'])
        pms._display(record['service'], pms.LIMITS['service'])
        pms._text(record['username'], pms.LIMITS['username'], allow_empty=True)
        pms.checked_origins(record['origins'], environment)
        pms.checked_login_url(record['login_url'], record['origins'])
        if record['auth'] not in api.AUTH:
            raise pms.Invalid('auth')
    except pms.Invalid:
        raise s.Coded('malformed', 'ACCOUNT does not follow schema 2.') from None
    result = {'schema_version': 2, 'id': record['id'], 'label': record['label'], 'service': record['service'],
              'origins': list(record['origins']), 'auth': record['auth'], 'totp_auto': False}
    if record['username']:
        result['username'] = record['username']
    if record['login_url'] is not None:
        result['login_url'] = record['login_url']
    return result


def new_record(fields, parts, environment):
    """A fresh record from caller fields: CE assigns id and schema_version; service defaults to the folder."""
    if not isinstance(fields, dict) or set(fields) - EDITABLE:
        raise s.Coded('refused', 'Unknown ACCOUNT field.')
    record = {'schema_version': 1, 'id': str(uuid.uuid4()), 'service': parts[1], 'origins': [],
              'auth': 'password', 'totp_auto': False}
    record.update({k: v for k, v in fields.items() if v is not None})
    try:
        return checked_record(record, environment)
    except s.Coded as e:
        raise s.Coded('refused', str(e)) from None


def changed_record(record, changes, environment):
    """record with changes applied: a value sets a field, null clears an optional one."""
    if not isinstance(changes, dict) or not changes or set(changes) - EDITABLE:
        raise s.Coded('refused', 'Unknown or empty ACCOUNT change.')
    result = dict(record)
    for name, value in changes.items():
        if value is None:
            if name not in CLEARABLE:
                raise s.Coded('refused', 'Only optional ACCOUNT fields can be cleared.')
            result.pop(name, None)
        else:
            result[name] = value
    try:
        return checked_record(result, environment)
    except s.Coded as e:
        raise s.Coded('refused', str(e)) from None


# ---------- the vault: exactly these Infisical calls ----------

class Vault:
    """The Password Manager project in one environment. Secret reads always disable reference expansion and
    imports; every secret call is type shared; values are never logged, cached or compared outside a write's
    private readback. A folder listing of an unknown base is [], so existence is checked on the parent."""

    def __init__(self, client, endpoint, project_id, environment):
        self.client, self.endpoint = client, endpoint
        self.project_id, self.environment = project_id, environment

    def open(self):
        self.client.authenticate()

    def _query(self, **extra):
        return urllib.parse.urlencode({'projectId': self.project_id, 'environment': self.environment, **extra})

    def _secret_query(self, path, **extra):
        return self._query(secretPath=path, type='shared', expandSecretReferences='false', includeImports='false',
                           **extra)

    def _body(self, **extra):
        return {'projectId': self.project_id, 'environment': self.environment, **extra}

    def folders(self, path, recursive):
        """[{id, name, parent}] below path: every descendant when recursive, else the children."""
        result = self.client.send('GET', '/api/v2/folders?' + self._query(path=path, recursive=str(recursive).lower()))
        items = result.get('folders')
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise s.Coded('unavailable', 'Invalid folder listing.')
        out = []
        for item in items:
            if (not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id']
                    or not isinstance(item.get('name'), str) or not item['name'] or '/' in item['name']
                    or not isinstance(item.get('parentId'), (str, type(None)))):
                raise s.Coded('unavailable', 'Invalid folder listing.')
            out.append({'id': item['id'], 'name': item['name'], 'parent': item.get('parentId')})
        return out

    def keys(self, path, recursive):
        """[{key, version, path, type}] without values. Comments and metadata in the answer are never kept."""
        result = self.client.send('GET', '/api/v4/secrets?' + self._secret_query(
            path, recursive=str(recursive).lower(), viewSecretValue='false', includePersonalOverrides='false'))
        items = result.get('secrets')
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise s.Coded('unavailable', 'Invalid secret listing.')
        out = []
        for item in items:
            where = item.get('secretPath', path) if isinstance(item, dict) else None
            if (not isinstance(item, dict) or not isinstance(item.get('secretKey'), str) or not item['secretKey']
                    or len(item['secretKey']) > 500 or type(item.get('version')) is not int or item['version'] < 1
                    or not isinstance(where, str) or not where.startswith('/')):
                raise s.Coded('unavailable', 'Invalid secret listing.')
            out.append({'key': item['secretKey'], 'version': item['version'], 'path': where.rstrip('/') or '/',
                        'type': item.get('type'), 'id': item.get('id') if isinstance(item.get('id'), str) else None})
        return out

    def read(self, path, key):
        """{stored, version, id} of one shared secret, exactly as stored."""
        result = self.client.send('GET', '/api/v4/secrets/' + urllib.parse.quote(key, safe='') + '?'
                                  + self._secret_query(path, viewSecretValue='true'))
        secret = result.get('secret')
        if (not isinstance(secret, dict) or secret.get('secretKey') != key
                or secret.get('environment', self.environment) != self.environment
                or secret.get('type') != 'shared' or secret.get('secretValueHidden') is True
                or type(secret.get('version')) is not int or secret['version'] < 1):
            raise s.Coded('unavailable', 'Vault response does not match the account.')
        value = secret.get('secretValue')
        if not isinstance(value, str) or not value or '\x00' in value:
            raise s.Coded('malformed', 'Missing, empty or nonrepresentable stored value.')
        return {'stored': value, 'version': secret['version'],
                'id': secret.get('id') if isinstance(secret.get('id'), str) else None}

    def _write(self, method, path, body, expect):
        """A write: a lost answer or a 5xx is an unknown outcome; a 4xx, a 429 or an approval was not applied."""
        try:
            result = self.client.send(method, path, body)
        except s.VaultLost:
            raise s.Coded('unknown_outcome') from None
        except s.VaultStatus as e:
            if e.status >= 500:
                raise s.Coded('unknown_outcome') from None
            raise
        if expect not in result and 'approval' in result:
            raise s.Coded('refused', 'The vault queued the write for approval instead of applying it.')
        if not isinstance(result.get(expect), dict):
            raise s.Coded('unknown_outcome')
        return result[expect]

    def create(self, path, key, stored):
        """Create-only: the vault refuses a key that exists."""
        return self._write('POST', '/api/v4/secrets/' + urllib.parse.quote(key, safe=''),
                           self._body(secretPath=path, secretValue=stored, type='shared'), 'secret')

    def update(self, path, key, stored):
        """Update-only, by name; nothing else of the secret is sent, so nothing else changes."""
        return self._write('PATCH', '/api/v4/secrets/' + urllib.parse.quote(key, safe=''),
                           self._body(secretPath=path, secretValue=stored, type='shared'), 'secret')

    def delete(self, path, key):
        return self._write('DELETE', '/api/v4/secrets/' + urllib.parse.quote(key, safe=''),
                           self._body(secretPath=path, type='shared'), 'secret')

    def mkdir(self, parts):
        """Create an account folder; the vault creates missing parents, so only a checked layout path gets here."""
        account_path(shown(parts))
        return self._write('POST', '/api/v2/folders', self._body(name=parts[-1], path=folder(parts[:-1])), 'folder')

    def rmdir(self, folder_id, parts):
        """Delete an empty account folder; forceDelete is never sent, so the vault refuses a nonempty one."""
        account_path(shown(parts))
        return self._write('DELETE', '/api/v2/folders/' + urllib.parse.quote(folder_id, safe=''),
                           self._body(path=folder(parts[:-1])), 'folder')


# ---------- broker state: the write lock, the journal and the ACCOUNT cache ----------

def state_dir():
    """The broker's StateDirectory: the broker's own, with no group or other access."""
    try:
        st = os.lstat(STATE)
    except FileNotFoundError:
        raise s.Coded('refused', 'The broker has no state directory.') from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise s.Coded('refused', 'Unsafe broker state directory.')
    return STATE


@contextlib.contextmanager
def write_lock():
    """Serialize every Password Manager write on this machine."""
    fd = os.open(state_dir() / 'write.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or st.st_mode & 0o077:
            raise s.Coded('refused', 'Unsafe write lock.')
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise s.Coded('busy') from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def read_private(name, limit):
    """A JSON object from the state directory, or None when it is not there."""
    try:
        fd = os.open(state_dir() / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        # No link count above one. Zero is a file write_private replaced after this open: the complete previous
        # version, which a reader without the lock (pm.tree reading the journal) may read.
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink > 1 or st.st_mode & 0o077:
            raise s.Coded('refused', 'Unsafe broker state file.')
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise s.Coded('refused', 'Broker state file exceeds its bound.')
    return json.loads(raw, object_pairs_hook=s.no_duplicates)


def write_private(name, data):
    directory = state_dir()
    temporary = '.' + name + '.' + uuid.uuid4().hex
    fd = os.open(directory / temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(json.dumps(data, sort_keys=True).encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(directory / temporary, directory / name)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(directory / temporary)
        raise
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


ENTRY_FIELDS = frozenset({'id', 'time', 'project_id', 'environment', 'action', 'accounts', 'field', 'step', 'status',
                          'code', 'version_before', 'version_after', 'concurrent_change', 'acknowledged_by'})


class Journal:
    """Nonsecret write records: never a value or anything derived from one. An entry in an OPEN status blocks
    later writes to its accounts (and field) until the owner writes again with acknowledge_unknown."""

    NAME = 'journal.json'

    def __init__(self, project_id, environment):
        self.project_id, self.environment = project_id, environment
        data = read_private(self.NAME, JOURNAL_LIMIT)
        if data is None:
            data = {'schema_version': 1, 'entries': []}
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'entries'} or data['schema_version'] != 1
                or not isinstance(data['entries'], list)
                or any(not isinstance(e, dict) or set(e) - ENTRY_FIELDS for e in data['entries'])):
            # Fail closed: an unreadable journal may hold an unknown outcome.
            raise s.Coded('refused', 'The broker journal is unreadable; writes stay refused until it is repaired.')
        self.entries = data['entries']

    def mine(self, entry):
        return entry.get('project_id') == self.project_id and entry.get('environment') == self.environment

    def blocking(self, accounts, field):
        return [e for e in self.entries if self.mine(e) and e.get('status') in OPEN
                and set(e.get('accounts') or ()) & set(accounts)
                and (field is None or e.get('field') in (None, field))]

    def start(self, action, accounts, field=None, **facts):
        entry = {'id': uuid.uuid4().hex, 'time': now(), 'project_id': self.project_id,
                 'environment': self.environment, 'action': action, 'accounts': list(accounts), 'field': field,
                 'status': 'pending', **facts}
        self.entries.append(entry)
        self.save()
        return entry

    def update(self, entry, **facts):
        entry.update(facts)
        self.save()

    def save(self):
        keep = [e for e in self.entries if e.get('status') in OPEN]
        rest = [e for e in self.entries if e.get('status') not in OPEN][-JOURNAL_KEEP:]
        kept = set(map(id, keep + rest))
        self.entries = [e for e in self.entries if id(e) in kept]
        write_private(self.NAME, {'schema_version': 1, 'entries': self.entries})


def unresolved(project_id, environment):
    """Open journal entries for this project and environment, for tree; empty when there is no journal."""
    if not STATE.exists():
        return []
    try:
        journal = Journal(project_id, environment)
    except (OSError, s.Refusal):
        return [{'status': 'journal_unreadable'}]
    return [{k: e.get(k) for k in ('id', 'time', 'action', 'accounts', 'field', 'step', 'status')}
            for e in journal.entries if journal.mine(e) and e.get('status') in OPEN]


class RecordCache:
    """ACCOUNT stored forms by secret id and version, so discovery reads only records that changed. ACCOUNT is
    nonsecret metadata by contract; PASSWORD and TOTP_SEED are never read for discovery, so never cached."""

    NAME = 'accounts.cache.json'

    def __init__(self, project_id, environment):
        self.prefix = project_id + '/' + environment + '/'
        self.entries, self.changed = {}, False
        with contextlib.suppress(OSError, ValueError, s.Refusal):
            data = read_private(self.NAME, CACHE_LIMIT)
            if isinstance(data, dict) and isinstance(data.get('entries'), dict):
                self.entries = {k: v for k, v in data['entries'].items()
                                if isinstance(v, dict) and set(v) == {'version', 'stored'}
                                and type(v['version']) is int and isinstance(v['stored'], str)}

    def get(self, secret_id, version):
        hit = self.entries.get(self.prefix + secret_id) if secret_id else None
        return hit['stored'] if hit and hit['version'] == version else None

    def put(self, secret_id, version, stored):
        if secret_id:
            self.entries[self.prefix + secret_id] = {'version': version, 'stored': stored}
            self.changed = True

    def save(self):
        if self.changed:
            entries = dict(list(self.entries.items())[-CACHE_ENTRIES:])
            with contextlib.suppress(OSError, s.Refusal):
                write_private(self.NAME, {'schema_version': 1, 'entries': entries})


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# ---------- discovery ----------

def structure(items, base='/'):
    """{path: {'id', 'parts'}} from a recursive folder listing, rebuilt from parent ids."""
    by_id = {f['id']: f for f in items}
    out = {}
    for item in items:
        names, current, seen = [], item, set()
        while current is not None:
            if current['id'] in seen or len(names) > 64:
                raise s.Coded('unavailable', 'Inconsistent folder listing.')
            seen.add(current['id'])
            names.insert(0, current['name'])
            current = by_id.get(current['parent'])
        parts = tuple(base.strip('/').split('/') if base != '/' else ()) + tuple(names)
        out['/' + '/'.join(parts)] = {'id': item['id'], 'parts': parts}
    return out


def is_layout(parts):
    return len(parts) <= 3 and all(SEGMENT.fullmatch(p) for p in parts)


def account_folders(vault):
    """Every account folder (three valid slugs deep), from one recursive folder listing."""
    try:
        tree = structure(vault.folders('/', True))
    except s.VaultStatus as e:
        if e.status == 404:
            raise s.Coded('absent', 'The Password Manager environment is absent.') from None
        raise
    return sorted(f['parts'] for f in tree.values() if len(f['parts']) == 3 and is_layout(f['parts']))


def discover(vault, check, identity=None):
    """One structure read: folders and secrets (no values), then ACCOUNT records only, cached by version.

    complete is false, with reasons, when the environment is absent, the vault rate-limits, folders reach the
    listing depth, or a record is missing, unreadable, malformed or duplicated. `identity`, when given, receives each
    account folder's Infisical identity, {'/c/s/a': {'folder_id', 'keys': {KEY: {'id', 'version'}}}}, for adoption."""
    result = {'source': {'endpoint': vault.endpoint, 'project_id': vault.project_id, 'environment': vault.environment},
              'fetched_at': now(), 'base': 'present', 'complete': True, 'partial_reasons': [], 'accounts': [],
              'foreign_keys': [], 'foreign_folders': []}

    def partial(reason, path=None):
        result['complete'] = False
        entry = {'reason': reason, **({'path': path} if path else {})}
        if entry not in result['partial_reasons']:
            result['partial_reasons'].append(entry)

    check()
    try:
        tree = structure(vault.folders('/', True))
    except s.VaultStatus as e:
        if e.status not in (404, 429):
            raise
        result['base'] = 'absent' if e.status == 404 else 'unknown'
        partial('absent' if e.status == 404 else 'rate_limited')
        return result
    check()
    try:
        listed = vault.keys('/', True)
    except s.VaultStatus as e:
        if e.status != 429:
            raise
        partial('rate_limited')
        listed = None
    accounts = {}
    for path, item in sorted(tree.items()):
        parts = item['parts']
        if len(parts) >= MAX_DEPTH:
            partial('depth', path + '/')
        if not is_layout(parts):
            if is_layout(parts[:-1]):          # report the topmost folder outside the layout only
                result['foreign_folders'].append(path + '/')
        elif len(parts) == 3:
            accounts[parts] = {'keys': {}, 'foreign': []}
            if identity is not None:
                identity[path] = {'folder_id': item['id'], 'keys': accounts[parts]['keys']}
    for item in listed or ():
        parts = tuple(item['path'].strip('/').split('/')) if item['path'] != '/' else ()
        account = accounts.get(parts)
        if account is not None and item['key'] in KEYS and item['type'] in SHARED:
            account['keys'][item['key']] = {'version': item['version'], 'id': item['id']}
        else:
            result['foreign_keys'].append({'path': '/' + '/'.join(parts) + ('/' if parts else ''), 'key': item['key']})
    cache = RecordCache(vault.project_id, vault.environment)
    limited, ids = listed is None, {}
    shorts = {}
    for parts in accounts:
        shorts.setdefault(short_name(parts), []).append(parts)
    for parts, account in sorted(accounts.items()):
        keys = account['keys']
        row = {'path': shown(parts), 'status': 'ok', 'record': None,
               'versions': {k: v['version'] for k, v in sorted(keys.items())},
               'has_password': 'PASSWORD' in keys, 'has_totp': 'TOTP_SEED' in keys,
               'names': [short_name(parts), qualified_name(parts)], 'short_unique': len(shorts[short_name(parts)]) == 1}
        if listed is None:
            row['status'] = 'unread'
        elif RECORD not in keys:
            row['status'] = 'missing_record'
            partial('missing_account_record', row['path'])
        elif limited:
            row['status'] = 'unread'
        else:
            meta = keys[RECORD]
            stored = cache.get(meta['id'], meta['version'])
            try:
                if stored is None:
                    check()
                    read = vault.read(folder(parts), RECORD)
                    stored = read['stored']
                    cache.put(read['id'] or meta['id'], read['version'], stored)
                row['record'] = parsed_record(stored, vault.environment)
            except s.VaultStatus as e:
                limited = limited or e.status == 429
                row['status'] = 'unread'
                partial({429: 'rate_limited', 404: 'changed_during_read'}.get(e.status, 'unreadable_account'),
                        None if e.status == 429 else row['path'])
            except s.Coded as e:
                row['status'] = 'malformed' if e.code == 'malformed' else 'unread'
                partial('malformed_account' if e.code == 'malformed' else 'unreadable_account', row['path'])
        if row['record'] is not None:
            if row['record']['id'] in ids:
                partial('duplicate_id', row['path'])
            ids[row['record']['id']] = parts
        result['accounts'].append(row)
    cache.save()
    return result


# ---------- the broker's pm.* operations, from the local store (PES #149) ----------
#
# The broker has classified the peer from the kernel and mapped it to a om_pm_api principal; serve() repeats the
# operation's principal rule, checks every field, and answers from the local store (om_pm_store). Only pm.sync, the
# sync follow-up of a marked account, pm.propose (the relay) and adoption leave this machine; pm.get, pm.fill and
# pm.totp never touch the network.

#: Successful metadata reads the audit does not record: the private UI and the extension's host poll them, and they
#: carry no value. Their refusals are recorded like every other operation's.
QUIET_OPS = frozenset({'pm.tree', 'pm.accounts', 'pm.status', 'pm.audit', 'pm.removed', 'pm.proposal',
                       'pm.cert_check'})
#: How the relay's message names who proposes (OD14).
PROPOSERS = {api.HERMES: 'Hermes', api.ORCA_AGENT: 'an Orca agent', api.CODING_WORKER: 'a coding worker',
             api.ADMIN_AGENT: 'an admin agent'}
#: The ACCOUNT fields a marked account mirrors; a change to one of them runs the sync follow-up.
SYNCED_FIELDS = frozenset(api.SYNCED_ACCOUNT_FIELDS) - {'schema_version', 'id'}
#: A sync outcome's refusal code (pm.write remove_account answers with it when unsyncing fails).
SYNC_CODES = {'unavailable': 'unavailable', 'rate_limited': 'rate_limited', 'conflict': 'conflict',
              'refused': 'refused', 'unknown': 'unknown_outcome'}
MAX_NAMES = 100
RELAY_TIMEOUT = 15
#: Bytes a removal adds at most: the removed item's wrapper around the account it moves (4.5.0 review E2).
REMOVAL_ROOM = 4096
#: Room a sync needs under the caller's reserve before it writes Infisical: its record of what it wrote (the result,
#: the remote identity, a value Infisical held that the history lacked) is committed with CE's reserve (F15).
SYNC_ROOM = 32 * 1024
#: Room adoption leaves below the store's bound for the header and the adoption reports themselves.
ADOPTION_HEADROOM = pms.AGENT_RESERVE + 1024 * 1024
#: The source of an entry the owner saved from the panel's save offer (the controller's label for those writes).
BROWSER_SAVE = 'browser_save'
AUDIT_LIMIT, AUDIT_MAX = 100, 1000
#: Operations that name no alias: a certificate check and the policy window span both partitions.
UNPARTITIONED = frozenset({'pm.cert_check', 'pm.cert_window'})
#: The one managed-policy file the broker writes (om_pm_api.CERT_WINDOW_FILE): Chromium reads every file of CE
#: Browser's managed-policy folder and reloads about 5 s after one changes (docs/secure/SECURITY.md).
CERT_WINDOW = pathlib.Path(api.CERT_WINDOW_FILE)


def store():
    """The local store under the broker's state folder."""
    return pms.Store(STATE)


def audit_refusal(request, context, code):
    """A pm.* request the broker refused before serving it (its context or its fields): recorded like any refusal,
    by its operation and partition when it names known ones, never by its content."""
    op = request.get('operation') if isinstance(request, dict) else None
    alias = request.get('alias') if isinstance(request, dict) else None
    entry = {'at': pms.iso(time.time()), 'principal': context.get('principal'), 'mode': context.get('mode'),
             'op': op if isinstance(op, str) and op in api.OPERATIONS else 'invalid',
             'partition': pms.PARTITION_OF.get(alias) if isinstance(alias, str) else None, 'outcome': code}
    if context.get('unit'):
        entry['unit'] = context['unit']
    with contextlib.suppress(Exception):
        store().audit(entry)


def serve(request, catalog, context, check, client_factory, defer=None):
    """One pm.* request for a classified peer. context: {principal, mode, unit, socket}; `defer` collects work the
    broker runs after it answered (the sync follow-up of a confirmed Default change). Returns the result object or
    raises s.Coded with one code from om_pm_api.CODES; never a value in an error."""
    return Operation(request, catalog, context, check, client_factory, defer).run()


class Operation:
    def __init__(self, request, catalog, context, check, client_factory, defer):
        self.request, self.catalog, self.context = request, catalog, context
        self.check, self.client_factory = check, client_factory
        self.defer = defer if defer is not None else []
        self.principal = context.get('principal')
        self.op = request.get('operation') if isinstance(request, dict) else None
        self.store = store()
        # Agents' writes stop furthest below the store's bound, the owner's and CE's components' before it, and CE's
        # own bookkeeping commits (a sync's record, a confirmed change) may use the rest: an agent can neither lock
        # the owner out nor make CE lose track of what it wrote to Infisical (4.5.0 review F11, D2, D7).
        # The controller accepts a certificate exception only for the agent whose tab shows it, so that is an agent's.
        agents = self.principal in api.AGENTS or (self.principal == api.CONTROLLER and self.op == 'pm.cert')
        self.store.reserve = pms.AGENT_RESERVE if agents else pms.OWNER_RESERVE
        self.partition = self.remote_environment = self.alias = self.project_id = None
        self.facts = {}
        self.marked_change = False           # a pm.sync turned the account's mark on or off

    # -- admission, audit --

    def run(self):
        outcome, error = 'ok', None
        try:
            result = self.dispatch()
        except s.Coded as e:
            outcome, error = e.code, e
        except s.Refusal:
            outcome, error = 'refused', s.Coded('refused')
        except Exception:
            self.audit('error')
            raise
        if outcome != 'ok' or self.op not in QUIET_OPS:
            # A write that changed nothing is no change (4.5.0 review F10, E1): it goes with the reads and refusals.
            # So does a sync request's own line, since each sync records its own line, in changes when it wrote.
            unchanged = outcome == 'ok' and isinstance(result, dict) and (
                result.get('changed') is False or (self.op == 'pm.sync' and not self.marked_change)
                or self.op == 'pm.purge' and not result.get('purged'))
            self.audit(outcome, stream='other' if unchanged else None)
        if error is not None:
            raise error
        return result

    def audit(self, outcome, *, inherit=True, stream=None, **extra):
        """One audit entry for this request: its caller, operation and outcome, the facts the request gathered (unless
        `inherit` is false: an entry of its own, such as a sync this request ran), then `extra`."""
        entry = {'at': pms.iso(time.time()), 'principal': self.principal, 'mode': self.context.get('mode'),
                 'op': self.op if isinstance(self.op, str) and self.op in api.OPERATIONS else 'invalid',
                 'partition': self.partition, 'outcome': outcome}
        if self.context.get('unit'):
            entry['unit'] = self.context['unit']
        request = self.request if isinstance(self.request, dict) else {}
        for key in ('label', 'on_behalf'):
            if isinstance(request.get(key), str):
                with contextlib.suppress(pms.Invalid):
                    # At most AUDIT_LABEL characters in the audit, so a caller cannot make its lines large (F9).
                    entry[key] = pms._client_label(request[key])[:pms.AUDIT_LABEL]
        if inherit:
            entry.update(self.facts)
        entry.update(extra)
        self.store.audit(entry, stream=stream)

    def dispatch(self):
        request = self.request
        spec = api.OPERATIONS.get(self.op) if isinstance(self.op, str) else None
        if not isinstance(request, dict) or spec is None:
            raise s.Coded('refused', 'Unknown operation.')
        required, optional, principals = spec
        if self.principal not in principals:
            raise s.Coded('refused', 'Not served to this context.')
        keys = set(request) - {'operation'}
        if not required <= keys or (optional is not None and keys - required - optional - api.COMMON_OPTIONAL):
            raise s.Coded('refused', 'Unexpected request field.')
        for key in ('label', 'on_behalf'):
            if key in request:
                try:
                    pms._client_label(request[key])
                except pms.Invalid:
                    raise s.Coded('refused', 'label and on_behalf are short printable text.') from None
        if self.op == 'pm.status':
            return self.status()
        if self.op in UNPARTITIONED:
            # A certificate check and the policy window span both partitions: no alias, no binding.
            return getattr(self, 'op_' + self.op[3:])()
        self.alias = request['alias']
        if not isinstance(self.alias, str):
            raise s.Coded('refused', 'Invalid alias.')
        self.project_id, self.remote_environment = s.pm_binding(self.catalog, self.alias)
        self.partition = pms.PARTITION_OF[self.alias]
        return getattr(self, 'op_' + self.op[3:])()

    # -- helpers --

    def body(self):
        return self.store.body()

    def part(self, body):
        return body['partitions'][self.partition]

    def account(self, part, field='account'):
        account = pms.account_ref(part, self.request.get(field))
        self.facts['account'] = account['id']
        return account

    def now(self):
        return self.store.clock()

    def source(self):
        """Where an entry this caller adds came from (om_pm_api.SOURCES): the caller's principal, and browser_save for
        the owner's panel saving a login the browser saw work (the controller labels those writes so; a label grants
        nothing, and any other caller sending it keeps its own principal as the source)."""
        if self.principal == api.OWNER_UI and self.request.get('label') == BROWSER_SAVE:
            return BROWSER_SAVE
        return self.principal if self.principal in api.SOURCES else 'owner_ui'

    def by_label(self):
        label = self.request.get('label')
        return label if isinstance(label, str) else None

    def owner(self):
        return self.principal in api.OWNERS

    def confirmation(self):
        """An agent's direct Default change: nothing is written; the agent proposes it instead (OD14)."""
        raise s.Coded('confirmation_required')

    def vault(self, check=None):
        (check or self.check)()
        v = Vault(self.client_factory(), self.catalog['endpoint'], self.project_id, self.remote_environment)
        v.open()
        return v

    def no_stand_in(self, body, account, index=None):
        """An agent's write may not leave an account that fills a password (its own Default, or an SSO account's
        provider's, security review R2) where it stands in for another live account. Moving or editing a live account
        aside keeps its places protected. Removed slots may be reused (#289); Default changes still require the
        owner's confirmation. The owner's writes remain unrestricted."""
        if self.principal not in api.AGENTS or not pms.answers(account):
            return
        # Both partitions (a login without an account resolves across them, I1), live holders by username, live
        # edited-away holders by origin alone (F19), paths in their own partition (F20); one index per request (J3).
        if (index or pms.StandIns(body)).holder(account, self.partition):
            raise s.Coded('replaces_account')

    def originator(self):
        """Whose share a vacated record takes (4.5.0 review F21): an agent's, or the owner's and CE components'."""
        return 'agent' if self.principal in api.AGENTS else 'owner'

    def written(self, action, account, *, changed, entry=None, default=None, sync=None, **legacy):
        result = {'action': action, 'account': account['path'], 'account_id': account['id'],
                  'revision': account['revision'], 'changed': changed, 'verified': True, 'values_emitted': False}
        if entry is not None:
            result['entry'] = entry
        if default is not None:
            result['default'] = account['default']
        if sync is not None:
            result['sync'] = sync
        result.update(legacy)
        return result

    # -- metadata --

    def adoption(self, part):
        return copy.deepcopy(part['adoption'])

    def op_tree(self):
        document = self.store.load()
        part = self.part(document['body'])
        counts = pms.short_counts(part)
        adoption = part['adoption']
        now = self.now()
        pending = [pms.proposal_view(p, part['accounts'].get(p['account']), now)
                   for p in document['body']['proposals'].values()
                   if p['partition'] == self.partition and pms.proposal_state(p, now) == 'pending']
        return {'source': {'store': 'local', 'store_id': document['store_id'], 'generation': document['generation'],
                           'partition': self.partition, 'alias': self.alias},
                'fetched_at': pms.iso(now), 'complete': adoption['state'] == 'complete',
                'partial_reasons': [] if adoption['state'] == 'complete' else [{'reason': 'adoption_' + adoption['state']}],
                'adoption': self.adoption(part),
                'accounts': [pms.view(a, counts) for a in pms.sorted_accounts(part)],
                'proposals': pending, 'removed_count': len(part['removed']),
                'backup': self.store.backup_state(document['generation'], document['store_id']),
                'unresolved_writes': unresolved(self.project_id, self.remote_environment),
                'base': 'present', 'foreign_keys': [], 'foreign_folders': []}

    def op_accounts(self):
        origin = self.request.get('origin')
        if origin is not None and (not isinstance(origin, str) or not 0 < len(origin) <= 300):
            raise s.Coded('refused', 'origin is the origin a login is on, at most 300 characters.')
        path = self.request.get('path')
        if path is not None and (not isinstance(path, str) or not 0 < len(path) <= 200):
            raise s.Coded('refused', 'path is the account path a login names, at most 200 characters.')
        document = self.store.load()
        part = self.part(document['body'])
        complete = part['adoption']['state'] == 'complete'
        return {'source': {'store': 'local', 'store_id': document['store_id'], 'generation': document['generation'],
                           'partition': self.partition, 'alias': self.alias},
                'fetched_at': pms.iso(self.now()), 'base': 'present', 'complete': complete,
                'partial_reasons': [] if complete else [{'reason': 'adoption_' + part['adoption']['state']}],
                'accounts': [pms.accounts_row(a) for a in pms.sorted_accounts(part)],
                # With the origin a login is on: the accounts that still hold it though removed or edited away. A
                # login that names no account counts them, so an account standing in there is never picked by origin
                # alone (4.5.0 review F19).
                **({'held': sorted(pms.held_at(part, origin, self.now()))} if origin is not None else {}),
                # With the path a login names: the accounts that left it here in the last 30 days (security review R3).
                **({'held_path': sorted(pms.held_path(part, path, self.now()))} if path is not None else {})}

    def op_search(self):
        part = self.part(self.body())
        found = pms.search(part, self.request['query'])
        counts = pms.short_counts(part)
        return {'accounts': [pms.view(a, counts) for a, _ in found], 'matched': {a['id']: f for a, f in found}}

    def status(self):
        try:
            document = self.store.load()
        except s.Coded as e:
            if e.code != 'store_not_initialized':
                raise
            document = None
        bound = {}
        binding = self.catalog.get('password_manager') if self.catalog.get('schema_version') in (4, 5) else None
        bound_aliases = s.pm_aliases(binding)
        for alias, partition in pms.PARTITION_OF.items():
            bound[partition] = alias in bound_aliases
        audit = self.store.audit_summary()
        out = {'initialized': document is not None, 'store_id': None, 'generation': None,
               'partitions': {p: {'bound': bound[p], 'alias': next(a for a, q in pms.PARTITION_OF.items() if q == p),
                                  'accounts': 0, 'removed': 0} for p in pms.PARTITIONS},
               'adoption': {p: pms.adoption_not_started() for p in pms.PARTITIONS},
               'backup': self.store.backup_state(None), 'proposals_pending': 0,
               'proposals_pending_by_partition': {p: 0 for p in pms.PARTITIONS}, 'sync_pending': 0,
               'audit': {'entries': audit['entries'], 'oldest': audit['oldest'],
                         'write_failures': self.store.audit_failures()}}
        if document is None:
            return out
        body, now = document['body'], self.now()
        out.update(store_id=document['store_id'], generation=document['generation'],
                   backup=self.store.backup_state(document['generation'], document['store_id']),
                   proposals_pending=sum(1 for p in body['proposals'].values()
                                         if pms.proposal_state(p, now) == 'pending'),
                   proposals_pending_by_partition={q: sum(1 for p in body['proposals'].values()
                                                          if p['partition'] == q and pms.proposal_state(p, now) == 'pending')
                                                   for q in pms.PARTITIONS},
                   sync_pending=sum(1 for part in body['partitions'].values() for a in part['accounts'].values()
                                    if a['sync']['state'] in ('pending', 'failed')))
        for name, part in body['partitions'].items():
            out['partitions'][name].update(accounts=len(part['accounts']), removed=len(part['removed']))
            out['adoption'][name] = copy.deepcopy(part['adoption'])
        return out

    def op_audit(self):
        limit = self.request.get('limit', AUDIT_LIMIT)
        if type(limit) is not int or not 1 <= limit <= AUDIT_MAX:
            raise s.Coded('refused', 'limit is 1 to 1000.')
        account_id = None
        if 'account' in self.request:
            ref = self.request['account']
            if isinstance(ref, str) and pms.UUID4.fullmatch(ref):
                account_id = ref
            else:
                account_id = self.account(self.part(self.body()))['id']
        entries = self.store.audit_entries(limit=limit, match=lambda e: e.get('partition') == self.partition and (
            account_id is None or e.get('account') == account_id))
        return {'entries': list(reversed(entries))}

    def op_purge(self):
        """A writer's early purge of named removed items: they can no longer be restored."""
        items = self.request['items']
        if (not isinstance(items, list) or not 1 <= len(items) <= api.MAX_PURGE_ITEMS
                or not all(isinstance(i, str) and pms.ITEM_ID.fullmatch(i) for i in items) or len(set(items)) != len(items)):
            raise s.Coded('refused', 'items: 1 to MAX_PURGE_ITEMS distinct item ids (r and 16 hex digits).')
        with self.store.writing() as tx:
            purged = pms.purge(tx.partition(self.partition), items)
            tx.commit(reserve=0)                  # it only ever frees room
        self.facts['counts'] = {'purged': len(purged)}
        return {'purged': purged, 'values_emitted': False}

    def op_removed(self):
        part = self.part(self.body())
        return {'items': [pms.removed_view(part, i) for i in reversed(part['removed'])]}

    def op_proposal(self):
        body = self.body()
        proposal = body['proposals'].get(self.request['proposal']) if isinstance(self.request['proposal'], str) else None
        if proposal is None or proposal['partition'] != self.partition:
            raise s.Coded('absent', 'No such proposal.')
        self.facts.update(proposal=proposal['id'], account=proposal['account'])
        view = pms.proposal_view(proposal, self.part(body)['accounts'].get(proposal['account']), self.now())
        values = self.request.get('values')
        if values is not None and (values is not True or self.principal != api.OWNER_UI):
            raise s.Coded('refused', 'values is true, and only for the owner\'s UI.')
        if self.principal == api.OWNER_UI and view['state'] == 'pending':
            # Only the owner's authenticated UI builds a confirmation (channel ui); its controller compares the ids its
            # card showed with this binding at the click and never passes the nonce to the page.
            view['binding'] = {'account': proposal['account'], 'old_entry': proposal['old_entry'],
                               'new_entry': proposal['new_entry'], 'nonce': proposal['nonce']}
        if values and view['state'] == 'pending':
            # The card's two passwords from this one read (review B7): the old one from the history, the new one held
            # in an add_default proposal until it is confirmed, else from the history; a use of both, audited.
            account = self.part(body)['accounts'].get(proposal['account'])
            if account is None:
                raise s.Coded('proposal_stale', 'The proposal\'s account is gone.')
            old = pms.entry_of(account, proposal['old_entry'])['value']
            new = proposal.get('value')
            if new is None and proposal['new_entry'] is not None:
                new = pms.entry_of(account, proposal['new_entry'])['value']
            view['old_b64'] = api.to_b64(old)
            view['new_b64'] = api.to_b64(new) if new is not None else None
            old = new = None
            self.facts.update(action='values', entries=[e for e in (proposal['old_entry'], proposal['new_entry']) if e])
            self.audit('ok', stream='reads')
        return view

    def op_resolve(self):
        names, every = self.request['names'], self.request.get('all', False)
        if (not isinstance(names, list) or not 1 <= len(names) <= MAX_NAMES or type(every) is not bool
                or any(not isinstance(n, str) or not 1 <= len(n) <= pms.MAX_QUERY or '\x00' in n for n in names)):
            raise s.Coded('refused', 'names is a list of 1 to 100 names of 1 to 200 characters; all is true or false.')
        part = self.part(self.body())
        resolution = []
        for name in names:
            needle = name.casefold()
            found = [a for a in pms.sorted_accounts(part)
                     if any(needle in text.casefold() for text in
                            [a['label'], a['service'], a['site'], a['path']] + [api.origin_host(o) for o in a['origins']])]
            status = 'not_found' if not found else 'ok' if len(found) == 1 or every else 'ambiguous'
            resolution.append({'name': name, 'status': status, 'accounts': [pms.account_brief(a) for a in found]})
        return {'resolution': resolution}

    # -- values: never the network --

    def value_entry(self, account, entry_id):
        if entry_id is None:
            entry = pms.default_entry(account)
            if entry is None:
                raise s.Coded('absent', 'This account holds no password.')
        else:
            entry = pms.entry_of(account, entry_id)
        self.facts['entries'] = [entry['id']]
        return entry

    def field_value(self, account, field, entry_id):
        """(value, entry id, default) of one field; absent when there is none."""
        if entry_id is not None and field != 'PASSWORD':
            raise s.Coded('refused', 'An entry names a password.')
        if field == 'PASSWORD':
            entry = self.value_entry(account, entry_id)
            return entry['value'], entry['id'], entry['id'] == account['default']
        value = {'TOTP_SEED': account['totp']['seed'], 'NOTE': account['note'] or None,
                 'USERNAME': account['username'] or None,
                 'ACCOUNT': pms.schema1_record(account)}.get(field) if field in api.FIELDS else None
        if field not in api.FIELDS:
            raise s.Coded('refused', 'A field is PASSWORD, TOTP_SEED, NOTE, USERNAME or ACCOUNT.')
        if value is None:
            raise s.Coded('absent', 'This account has no such field.')
        return value, None, None

    def op_get(self):
        request = self.request
        form = set(request) - {'operation', 'alias', 'label', 'on_behalf', 'entry'}
        part = self.part(self.body())
        if form == {'account', 'field'}:
            account, field = self.account(part), request['field']
        elif form == {'name'}:
            account, field = self.by_name(part, request['name'])
        else:
            raise s.Coded('refused', 'pm.get takes a name, or an account and a field.')
        self.facts['action'] = field if field in api.FIELDS else None
        value, entry, default = self.field_value(account, field, request.get('entry'))
        return {'value': value, 'account_id': account['id'], 'field': field, 'entry': entry, 'default': default}

    def by_name(self, part, name):
        """[CATEGORY_]SERVICE_ACCOUNT_FIELD, never guessed: one account answers, or absent, or ambiguous."""
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise s.Coded('refused', 'A name is uppercase letters, digits and underscores.')
        field = next((f for f in api.FIELDS if name.endswith('_' + f)), None)
        if field is None:
            raise s.Coded('refused', 'A name ends with _PASSWORD, _TOTP_SEED, _NOTE, _USERNAME or _ACCOUNT.')
        prefix = name[:-len(field) - 1]
        found = [a for a in part['accounts'].values() if prefix in pms.names(a['path'])]
        if not found:
            raise s.Coded('absent', 'No account answers to that name.')
        if len(found) > 1:
            raise s.Coded('ambiguous', 'That name matches more than one account.')
        self.facts['account'] = found[0]['id']
        return found[0], field

    def checked_page_origin(self, account):
        try:
            origin = api.checked_origin(self.request['origin'], self.partition)
        except ValueError:
            raise s.Coded('refused', 'Invalid origin.') from None
        if origin not in account['origins']:
            raise s.Coded('refused', 'The page origin is not one of the account\'s origins.')
        return origin

    def op_fill(self):
        field = self.request['field']
        if field not in ('USERNAME', 'PASSWORD'):
            raise s.Coded('refused', 'Fill serves USERNAME or PASSWORD.')
        guard = self.request.get('browser_login', False)
        if type(guard) is not bool:
            raise s.Coded('refused', 'browser_login is true or false.')
        if guard and (field != 'PASSWORD' or self.principal != api.CONTROLLER):
            raise s.Coded('refused', 'browser_login applies only to controller PASSWORD fills.')
        self.facts['action'] = field
        entry_id = self.request.get('entry')
        # Select the guarded entry and consume any grant in the same locked store view.
        access = self.store.writing() if guard else contextlib.nullcontext()
        with access as tx:
            part = tx.partition(self.partition) if guard else self.part(self.body())
            account = self.account(part)
            self.checked_page_origin(account)
            if field == 'PASSWORD' and account['auth'] != 'password':
                raise s.Coded('refused', 'This account does not sign in with a password.')
            if not guard:
                value, entry, default = self.field_value(account, field, entry_id)
                return {'value': value, 'account_id': account['id'], 'field': field, 'entry': entry, 'default': default}
            selected = self.value_entry(account, entry_id)
            if pms.login_failed_before(selected):
                if not pms.retry_allowed(selected):
                    raise s.LoginFailedBefore(selected['id'], selected['last_login']['at'])
                selected['login_retry']['state'] = 'consumed'
                tx.commit(reserve=0)
            value = selected['value']
            chosen = selected['id']
            is_default = chosen == account['default']
            account_id = account['id']
        return {'value': value, 'account_id': account_id, 'field': field, 'entry': chosen, 'default': is_default}

    def op_totp(self):
        if not clock_synchronized():
            raise s.Coded('clock_unsynchronized', 'The system clock is not synchronized.')
        part = self.part(self.body())
        account = self.account(part)
        self.checked_page_origin(account)
        if account['totp']['auto'] is not True:
            raise s.Coded('refused', 'Automatic TOTP is not enabled for this account.')
        if account['totp']['seed'] is None:
            raise s.Coded('absent', 'This account has no TOTP seed.')
        code, valid_for = totp_code(account['totp']['seed'])
        return {'code': code, 'valid_for_s': valid_for, 'account_id': account['id']}

    def op_login_result(self):
        """The controller's report of a login that filled a password entry: the entry's last_login and the account's
        last_use, attributed to the login's requester (on_behalf). It never changes the Default."""
        outcome = self.request['outcome']
        if outcome not in api.LOGIN_OUTCOMES:
            raise s.Coded('refused', 'Unknown login outcome.')
        on_behalf = self.request.get('on_behalf')
        who = on_behalf if isinstance(on_behalf, str) and pms.WORD.fullmatch(on_behalf) else self.principal
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            entry = pms.entry_of(account, self.request['entry'])
            self.facts.update(entries=[entry['id']], action=outcome)
            stamp = pms.iso(tx.now)
            entry['last_login'] = {'at': stamp, 'outcome': outcome, 'principal': who}
            if outcome == 'failure':
                entry['login_retry'] = {'failed_at': stamp, 'id': pms.new_failure_id(), 'state': 'none'}
            else:
                entry.pop('login_retry', None)
            account['last_use'] = {'at': stamp, 'principal': who, 'op': 'login'}
            tx.commit()
        return {'account_id': account['id'], 'entry': entry['id'], 'recorded': True}

    # -- writes --

    def op_write(self):
        request = self.request
        action = request['action']
        if not isinstance(action, str) or action not in api.WRITE_FIELDS:
            raise s.Coded('refused', 'Unknown write action.')
        self.facts['action'] = action
        required, optional = api.WRITE_FIELDS[action]
        keys = set(request)
        if not api.WRITE_BASE | required <= keys or keys - api.WRITE_BASE - required - optional - api.COMMON_OPTIONAL:
            raise s.Coded('refused', 'Unexpected request field.')
        expected = request.get('expected_version')
        if 'expected_version' in request and (type(expected) is not int or not 0 <= expected < 2 ** 31):
            raise s.Coded('refused', 'expected_version is the account\'s revision (0: the field is absent).')
        if 'acknowledge_unknown' in request and request['acknowledge_unknown'] is not True:
            raise s.Coded('refused', 'acknowledge_unknown is true when given.')
        with self.store.locked():
            return getattr(self, 'write_' + action)()

    def expect(self, account, present):
        """expected_version: the account's revision; 0 (4.4 compatibility) means the field must be absent."""
        expected = self.request.get('expected_version')
        if expected is None:
            return
        if (expected == 0 and present) or (expected != 0 and expected != account['revision']):
            raise s.Coded('conflict')

    def value(self, key='value_b64', limit=api.MAX_PASSWORD):
        try:
            return api.from_b64(self.request[key], limit)
        except ValueError:
            raise s.Coded('refused', 'A value is canonical base64 of nonempty UTF-8 text without NUL.') from None

    def record_fields(self, fields, account, partition, *, creating):
        """Apply caller fields (add_account's record, meta's changes) to an account; refused when the result is
        invalid. null clears an optional field (username, site, login_url, idp_account, note)."""
        allowed = set(pms.META_FIELDS) | {'note'}
        if not isinstance(fields, dict) or (not fields and not creating) or set(fields) - allowed:
            raise s.Coded('refused', 'Unknown or empty account fields.')
        clear = {'username': '', 'site': '', 'login_url': None, 'idp_account': None, 'note': ''}
        for name, value in fields.items():
            if value is None:
                if name not in clear:
                    raise s.Coded('refused', 'Only username, site, login_url, idp_account and note can be cleared.')
                value = clear[name]
            if name == 'totp_auto':
                if type(value) is not bool:
                    raise s.Coded('refused', 'totp_auto is true or false.')
                account['totp']['auto'] = value
            elif name == 'origins':
                account['origins'] = list(value) if isinstance(value, list) else value
            else:
                account[name] = value
        if 'origins' in fields:
            # An exception names a host of its account's origins: an origin that goes takes its host's exceptions.
            gone = pms.prune_cert_exceptions(account)
            if gone:
                self.facts['hosts'] = gone
        try:
            pms.validate_account(account, partition)
        except pms.Invalid:
            raise s.Coded('refused', 'Invalid account fields.') from None

    def write_add_account(self):
        request = self.request
        try:
            path = pms.checked_path(request['account'])
        except pms.Invalid:
            raise s.Coded('refused', 'An account path is /CATEGORY/SERVICE/ACCOUNT/.') from None
        value = self.value() if 'value_b64' in request else None
        record = request['record']
        if not isinstance(record, dict) or 'label' not in record:
            raise s.Coded('refused', 'A new account has at least a label.')
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            if any(a['path'] == path for a in part['accounts'].values()):
                raise s.Coded('exists')
            if len(part['accounts']) >= api.MAX_ACCOUNTS:
                raise s.Coded('too_large')
            account = pms.new_account(account_id=str(uuid.uuid4()), path=path, label='x',
                                      service=path.strip('/').split('/')[1], now=tx.now)
            self.record_fields(record, account, self.partition, creating=True)
            entry = None
            if value is not None:
                entry = pms.add_entry(account, value, source=self.source(), principal=self.principal, now=tx.now,
                                      label=self.by_label())
            self.no_stand_in(tx.body, account)
            part['accounts'][account['id']] = account
            tx.commit()
        self.facts['account'] = account['id']
        if entry:
            self.facts['entries'] = [entry['id']]
        return self.written('add_account', account, changed=True, entry=entry and entry['id'], default=entry,
                            id=account['id'], field=RECORD, version=account['revision'], concurrent_change=False)

    def write_set(self):
        field = self.request['field']
        if field not in SECRET_KEYS:
            raise s.Coded('refused', 'Only PASSWORD and TOTP_SEED are written as values; usernames are account fields.')
        if field == 'TOTP_SEED':
            value = self.value(limit=pms.MAX_TOTP)
            try:
                pms.checked_seed(value)
            except pms.Invalid:
                raise s.Coded('refused', 'TOTP_SEED is uppercase base32 (A-Z, 2-7), at most 256 characters.') from None
        else:
            value = self.value()
        sync = None
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            self.expect(account, account['default'] is not None if field == 'PASSWORD' else
                        account['totp']['seed'] is not None)
            if field == 'TOTP_SEED':
                changed = account['totp']['seed'] != value
                account['totp']['seed'] = value
                entry = None
            else:
                entry = pms.entry_with_value(account, value)
                current = account['default']
                if current is not None and not (entry is not None and entry['id'] == current
                                                and account['default_confirmed']) and not self.owner():
                    self.confirmation()
                if entry is None:
                    entry = pms.add_entry(account, value, source=self.source(), principal=self.principal, now=tx.now,
                                          label=self.by_label())
                changed = current != entry['id'] or not account['default_confirmed']
                account['default'], account['default_confirmed'] = entry['id'], True
                self.facts['entries'] = [entry['id']]
            if changed:
                if field == 'PASSWORD' and current is None:
                    self.no_stand_in(tx.body, account)
                pms.touch(account, tx.now)
                mirrored = account['sync']['marked'] if field == 'PASSWORD' else pms.seed_synced(account)
                if mirrored:
                    follow_pending(account)
                tx.commit()
        if changed and mirrored:
            sync = self.sync_account(account['id'], 'present')
        return self.written('set', account, changed=changed, entry=entry and entry['id'], default=entry, sync=sync,
                            field=field, version=account['revision'], concurrent_change=False)

    def write_meta(self):
        changes = self.request['changes']
        sync = None
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            self.expect(account, True)
            before = copy.deepcopy(account)
            self.record_fields(changes, account, self.partition, creating=False)
            changed = account != before
            method = changed and (account['auth'], account['idp_account']) != (before['auth'], before['idp_account'])
            if method and self.principal in api.AGENTS and pms.fills(tx.partition(self.partition), before):
                # Which password a login fills is the owner's: re-pointing an SSO account's provider, or switching the
                # sign-in method of an account that fills one, would stand another account in for it (security
                # review R1). The owner changes it; nothing was written.
                raise s.Coded('replaces_account')
            mirrored = changed and any(account[f] != before[f] for f in SYNCED_FIELDS | {'note'})
            identity = changed and any(account[f] != before[f] for f in ('username', 'origins', 'site'))
            if identity:
                pms.vacate(tx.partition(self.partition), before, account, tx.now, by=self.originator())
            if identity or method:
                # A method that starts filling a password (an SSO provider set where none was) is checked where the
                # account stands, as an edit is (security review R2).
                self.no_stand_in(tx.body, account)
            if changed:
                pms.touch(account, tx.now)
                if mirrored:
                    follow_pending(account)
                tx.commit()
        if mirrored and account['sync']['marked']:
            sync = self.sync_account(account['id'], 'present')
        revoked = {'revoked_exceptions': self.facts['hosts']} if self.facts.get('hosts') else {}
        return self.written('meta', account, changed=changed, sync=sync, field=RECORD, version=account['revision'],
                            concurrent_change=False, **revoked)

    def remove_default(self, tx, part, account, successor):
        """The owner removes the Default entry (successor required while others remain); an agent proposes it."""
        if not self.owner():
            self.confirmation()
        removed = pms.remove_entry(part, account, account['default'], successor=successor, principal=self.principal,
                                   label=self.by_label(), now=tx.now)
        self.facts['entries'] = [removed['id']] + ([successor] if successor else [])
        return removed

    def write_remove_field(self):
        field = self.request['field']
        successor = self.request.get('successor')
        if field not in ('PASSWORD', 'TOTP_SEED', 'USERNAME'):
            raise s.Coded('refused', 'remove_field takes PASSWORD, TOTP_SEED or USERNAME.')
        if successor is not None and field != 'PASSWORD':
            raise s.Coded('refused', 'A successor replaces the Default password only.')
        sync = None
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            account = self.account(part)
            present = {'PASSWORD': account['default'] is not None, 'TOTP_SEED': account['totp']['seed'] is not None,
                       'USERNAME': bool(account['username'])}[field]
            if not present:
                raise s.Coded('absent', 'The account has no such field.')
            self.expect(account, True)
            if field == 'PASSWORD':
                self.remove_default(tx, part, account, successor)
            elif field == 'TOTP_SEED':
                account['totp']['seed'] = None
                pms.touch(account, tx.now)
            else:
                before = copy.deepcopy(account)
                account['username'] = ''
                pms.vacate(part, before, account, tx.now, by=self.originator())    # the identity it left (J1)
                self.no_stand_in(tx.body, account)        # and the one it takes, as meta checks it (data review R1)
                pms.touch(account, tx.now)
            mirrored = pms.seed_synced(account) if field == 'TOTP_SEED' else account['sync']['marked']
            if mirrored:
                follow_pending(account)
            tx.commit()
        if mirrored:
            sync = self.sync_account(account['id'], 'present')
        return self.written('remove_field', account, changed=True, sync=sync, field=field, removed=True,
                            default=True if field == 'PASSWORD' else None)

    def write_remove_account(self):
        sync = None
        with self.store.locked():
            with self.store.writing() as tx:
                account = self.account(tx.partition(self.partition))
                marked = account['sync']['marked']
            # Under the lock, before anything happens: the removal must fit the caller's room, so a refused removal
            # never leaves a synced account already unsynced (4.5.0 review E2).
            if self.store.room() < REMOVAL_ROOM:
                raise s.Coded('too_large', 'The store has no room for the removal; nothing was done.')
            if marked:
                # A synced account is unsynced first; if that fails, nothing is removed and the sync's code answers.
                sync = self.sync_account(account['id'], 'absent')
                if sync['outcome'] in api.SYNC_FAILURES:
                    self.facts['sync'] = sync['outcome']
                    raise s.Coded(SYNC_CODES[sync['outcome']])
            with self.store.writing() as tx:
                part = tx.partition(self.partition)
                account = self.account(part)
                item = pms.remove_account(part, account, principal=self.principal, label=self.by_label(), now=tx.now)
                # Its room was checked above; what the unsync kept from Infisical meanwhile (values the history
                # lacked) is CE's bookkeeping, so it can never leave the removal refused half done (4.5.0 review H1).
                tx.commit(reserve=0 if sync is not None else None)
        result = self.written('remove_account', account, changed=True, sync=sync, item=item['item'], removed=True)
        remote = account['sync']['remote']
        if not marked and remote is not None:
            # Adopted without a password, so never marked: its Infisical copy is not sync's to delete, and it stays
            # there, said here rather than silently (4.5.0 review F8).
            result['infisical_copy'] = {'path': remote['path'], 'kept': True}
        return result

    def write_move_account(self):
        try:
            destination = pms.checked_path(self.request['to'])
        except pms.Invalid:
            raise s.Coded('refused', 'An account path is /CATEGORY/SERVICE/ACCOUNT/.') from None
        sync = None
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            account = self.account(part)
            if destination == account['path']:
                raise s.Coded('refused', 'The destination is the account itself.')
            if any(a['path'] == destination for a in part['accounts'].values()):
                raise s.Coded('exists')
            remote = account['sync']['remote']
            if account['sync']['marked'] and remote is not None and remote.get('path') != account['path']:
                # 4.5.0 review F1: an earlier move's cleanup has not finished, so Infisical still has this account at
                # the recorded path; a second move would leave the first one's copy where nothing records it.
                raise s.Coded('move_pending')
            source = account['path']
            before = copy.deepcopy(account)
            account['path'] = destination
            pms.vacate(part, before, account, tx.now, by=self.originator())     # the path it left (F20)
            self.no_stand_in(tx.body, account)
            pms.touch(account, tx.now)
            follow_pending(account)
            tx.commit()
        if account['sync']['marked']:
            sync = self.sync_account(account['id'], 'present')
        return self.written('move_account', account, changed=True, sync=sync, to=destination, **{'from': source})

    def write_add_entry(self):
        value = self.value()
        as_default = self.request.get('as_default', False)
        if type(as_default) is not bool:
            raise s.Coded('refused', 'as_default is true or false.')
        sync = None
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            self.expect(account, True)
            first = account['default'] is None
            if as_default and not first and not self.owner():
                self.confirmation()
            entry = pms.add_entry(account, value, source=self.source(), principal=self.principal, now=tx.now,
                                  label=self.by_label())
            if as_default:
                account['default'], account['default_confirmed'] = entry['id'], True
            if first:
                self.no_stand_in(tx.body, account)
            self.facts['entries'] = [entry['id']]
            pms.touch(account, tx.now)
            if as_default or first:
                follow_pending(account)
            tx.commit()
        if (as_default or first) and account['sync']['marked']:
            sync = self.sync_account(account['id'], 'present')
        return self.written('add_entry', account, changed=True, entry=entry['id'], default=entry, sync=sync)

    def write_remove_entry(self):
        entry_id, successor = self.request['entry'], self.request.get('successor')
        sync = None
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            account = self.account(part)
            self.expect(account, True)
            entry = pms.entry_of(account, entry_id)
            was_default = entry['id'] == account['default']
            if was_default:
                self.remove_default(tx, part, account, successor)
            else:
                pms.remove_entry(part, account, entry['id'], successor=successor, principal=self.principal,
                                 label=self.by_label(), now=tx.now)
                self.facts['entries'] = [entry['id']]
            if was_default:
                follow_pending(account)
            tx.commit()
        if was_default and account['sync']['marked']:
            sync = self.sync_account(account['id'], 'present')
        return self.written('remove_entry', account, changed=True, entry=entry['id'], default=True, sync=sync)

    def write_set_default(self):
        sync = None
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            self.expect(account, True)
            entry = pms.entry_of(account, self.request['entry'])
            self.facts['entries'] = [entry['id']]
            if not self.owner():
                self.confirmation()
            moved = account['default'] != entry['id']
            changed = moved or not account['default_confirmed']
            account['default'], account['default_confirmed'] = entry['id'], True
            if changed:
                pms.touch(account, tx.now)
                if moved:
                    follow_pending(account)
                tx.commit()
        if moved and account['sync']['marked']:
            sync = self.sync_account(account['id'], 'present')
        return self.written('set_default', account, changed=changed, entry=entry['id'], default=True, sync=sync)

    def write_allow_retry(self):
        """Allow one guarded browser_login retry for a password entry with a recorded failure; owner_ui only."""
        if self.principal != api.OWNER_UI:
            raise s.Coded('refused', 'Only the owner\'s authenticated UI may allow a retry of a failed password entry.')
        entry_id = self.request['entry']
        failed_at = self.request['failed_at']
        failure_id = self.request.get('failure_id')
        if not isinstance(entry_id, str) or not pms.ENTRY_ID.fullmatch(entry_id):
            raise s.Coded('refused', 'An entry id is e and 16 hex digits.')
        if not isinstance(failed_at, str) or not pms.ISO.fullmatch(failed_at):
            raise s.Coded('refused', 'failed_at is the recorded failure time (YYYY-MM-DDTHH:MM:SSZ).')
        if failure_id is not None and (not isinstance(failure_id, str) or not pms.FAILURE_ID.fullmatch(failure_id)):
            raise s.Coded('refused', 'failure_id is f and 16 hex digits.')
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            self.expect(account, True)
            entry = pms.entry_of(account, entry_id)
            self.facts['entries'] = [entry['id']]
            login = entry['last_login']
            if login is None or login['outcome'] != 'failure' or login['at'] != failed_at:
                raise s.Coded('conflict', 'That recorded login failure is no longer current; refresh first.')
            retry = entry.get('login_retry')
            current_id = retry.get('id') if isinstance(retry, dict) else None
            if failure_id != current_id:
                raise s.Coded('conflict', 'A newer login failure was recorded for this entry; refresh first.')
            state = retry['state'] if isinstance(retry, dict) else 'none'
            if state == 'consumed':
                raise s.Coded('conflict', 'The one allowed retry for this recorded failure was already used.')
            changed = state != 'allowed'
            if changed:
                updated = {'failed_at': failed_at, 'state': 'allowed'}
                if current_id is not None:
                    updated['id'] = current_id
                entry['login_retry'] = updated
                tx.commit()
        return self.written('allow_retry', account, changed=changed, entry=entry['id'], retry_state='allowed')

    def write_note(self):
        encoded = self.request['note_b64']
        if encoded is None:
            note = ''
        else:
            try:
                note = api.from_b64(encoded, api.MAX_NOTE, allow_empty=True)
            except ValueError:
                raise s.Coded('refused', 'A note is canonical base64 of UTF-8 text without NUL, within its limit.') \
                    from None
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            self.expect(account, True)
            changed = account['note'] != note
            account['note'] = note
            if changed:
                pms.touch(account, tx.now)
                follow_pending(account)
                tx.commit()
        sync = self.sync_account(account['id'], 'present') if changed and account['sync']['marked'] else None
        return self.written('note', account, changed=changed, sync=sync)

    def write_restore(self):
        item_id = self.request['item']
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            item = next((i for i in part['removed'] if i['item'] == item_id), None)
            if item is None or not _restores(part, item, self.request['account']):
                raise s.Coded('absent', 'No such removed item for that account.')
            restored = pms.restore(part, item_id, now=tx.now)
            account = restored['account']
            # An entry restored into an account without a password becomes its Default (a provisional one): a
            # marked account then follows it like a first password (4.5.0 review F4).
            gained = restored['entry'] is not None and account['default'] == restored['entry']['id']
            if restored['kind'] == 'account' or gained:
                self.no_stand_in(tx.body, account)      # an agent's restore may not stand in either (F18)
            if gained:
                follow_pending(account)
            tx.commit()
        sync = self.sync_account(account['id'], 'present') if gained and account['sync']['marked'] else None
        self.facts.update(account=account['id'], entries=[restored['entry']['id']] if restored['entry'] else None)
        if self.facts['entries'] is None:
            del self.facts['entries']
        return self.written('restore', account, changed=True, entry=restored['entry'] and restored['entry']['id'],
                            default=True, item=item_id, kind=restored['kind'], sync=sync)

    # -- sync (R6): only a marked account, under the write lock --

    def sync_account(self, account_id, target, *, check=None, proposal=None, room_checked=False):
        """One reconcile of one account through om_pm_sync, under the write lock: persist_history commits values
        Infisical holds that the history lacks (source infisical, never the Default) before any overwrite. Records and
        returns one RESULT; a failure leaves the account marked, its state failed. Its audit entry is its own: the
        entries Infisical added, and the proposal it follows up, never the request's entries, channel or evidence."""
        check = check or self.check
        own = {'proposal': proposal} if proposal is not None else {}
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            account = part['accounts'].get(account_id)
            if account is None:
                raise s.Coded('absent', 'No such account.')
            if target == 'present' and not account['sync']['marked']:
                # Unmarked meanwhile (a follow-up after sync off): an unmarked account is never written by any path.
                self.audit('refused', inherit=False, op='pm.sync', action=target, account=account_id, **own)
                return sync_result(account, None, 'refused', tx.now)
            if target == 'present' and not room_checked and self.store.room() < SYNC_ROOM:
                # Too little room under the caller's reserve to record what a sync writes: nothing is sent to
                # Infisical, so the record that uses CE's reserve stays small and never lets a caller (an agent
                # syncing over and over, say) grow the store past its own reserve (4.5.0 review F15, D2). Unmarking
                # is exempt: its record shrinks the account (4.5.0 review G1).
                self.audit('too_large', inherit=False, op='pm.sync', action=target, account=account_id, **own)
                return dict(sync_result(account, None, 'refused', tx.now), code='too_large')

            def persist_history(values):
                saved = copy.deepcopy({k: account[k] for k in ('history', 'default', 'default_confirmed')})
                ids = []
                try:
                    for value in values:
                        api.checked_text(value, api.MAX_PASSWORD)
                        entry = pms.entry_with_value(account, value)
                        if entry is None:
                            provisional = account['default'] is None
                            entry = pms.add_entry(account, value, source='infisical', principal=self.principal,
                                                  now=tx.now)
                            if provisional:
                                account['default_confirmed'] = False
                        ids.append(entry['id'])
                except BaseException:
                    account.update(saved)            # all of them or none, so the revision tells every change
                    raise
                pms.touch(account, tx.now)
                tx.commit(reserve=0)                 # CE's own bookkeeping: before Infisical is overwritten
                return ids

            def persist_note(text):
                api.checked_text(text, api.MAX_NOTE)
                account['note'] = text
                pms.touch(account, tx.now)
                tx.commit(reserve=0)                 # as persist_history: kept before Infisical is overwritten

            raw, sign_in = None, {}
            before_remote = copy.deepcopy(account['sync']['remote'])
            try:
                import om_pm_sync
                vault = self.vault(check)
                raw = om_pm_sync.reconcile(vault, account, target=target, remote=account['sync']['remote'],
                                           persist_history=persist_history, check=check,
                                           persist_note=persist_note, save=lambda: tx.commit(reserve=0))
                outcome = raw.get('outcome') if isinstance(raw, dict) else None
                if outcome not in api.SYNC_OUTCOMES:
                    raw, outcome = None, 'unknown'
            except s.Coded as e:
                outcome = {'rate_limited': 'rate_limited', 'unknown_outcome': 'unknown', 'conflict': 'conflict',
                           'unavailable': 'unavailable', 'readback_mismatch': 'conflict'}.get(e.code, 'refused')
            except s.SignInFailed as e:
                outcome, sign_in = 'unavailable', {'sign_in': e.reason}
            except (s.Refusal, OSError, ImportError):
                outcome = 'unavailable'
            except Exception:
                # Whatever stopped the engine may have stopped it after a write: unknown, and the next sync reads
                # and compares again before any write.
                outcome = 'unknown'
            account = tx.partition(self.partition)['accounts'].get(account_id) or account
            failed = outcome in api.SYNC_FAILURES
            if target == 'absent' and not failed:
                account['sync'] = {'marked': False, 'state': 'unmarked', 'last': None, 'remote': None}
            else:
                account['sync']['state'] = 'failed' if failed else 'synced'
                if raw is not None and 'remote' in raw:
                    with contextlib.suppress(pms.Invalid):
                        pms.validate_remote(raw['remote'])
                        account['sync']['remote'] = copy.deepcopy(raw['remote'])
            result = sync_result(account, raw, outcome, tx.now)
            account['sync']['last'] = result
            # What sync wrote to Infisical is recorded even at the store's bound (4.5.0 review D2).
            tx.commit(reserve=0)
        # A sync that wrote, or may have written, is a change, whatever its outcome (D4).
        wrote = (outcome in ('added', 'updated', 'removed', 'unknown') or bool(result['history_added'])
                 or 'merged' in result
                 or (raw is not None and (raw.get('wrote') is True or raw.get('remote') != before_remote)))
        self.audit(outcome, inherit=False, op='pm.sync', action=target, account=account_id, **own,
                   stream='changes' if wrote else 'other',
                   **({'entries': result['history_added']} if result['history_added'] else {}), **sign_in)
        return {**result, **sign_in}             # answered and audited, never stored

    def op_sync(self):
        action = self.request['action']
        if action not in api.SYNC_ACTIONS:
            raise s.Coded('refused', 'action is on, off, now, seed-on or seed-off.')
        self.facts['action'] = action
        with self.store.locked():
            with self.store.writing() as tx:
                account = self.account(tx.partition(self.partition))
                if action not in ('on', 'off') and not account['sync']['marked']:
                    raise s.Coded('refused', 'Only a marked account is synced; turn sync on first.')
                if action == 'off' and not account['sync']['marked']:
                    return sync_result(account, None, 'unchanged', tx.now)
                if action != 'off' and self.store.room() < SYNC_ROOM:
                    # Checked before the mark as well, so a refusal for room changes nothing (4.5.0 review G1).
                    raise s.Coded('too_large', 'No room in the store to record a sync; nothing was sent or marked.')
                if action == 'on' and not account['sync']['marked']:
                    account['sync'].update(marked=True, state='pending')
                    tx.commit()
                    self.marked_change = True     # the mark is a change, whatever the sync then does (F17)
                if action in api.SEED_ACTIONS and pms.seed_synced(account) != (action == 'seed-on'):
                    account['sync'].pop('seed', None)
                    if action == 'seed-on':
                        account['sync']['seed'] = True
                    follow_pending(account)
                    tx.commit()
                    self.marked_change = True
            # The room was checked above under the same lock; the mark itself may add a byte (4.5.0 review H2).
            result = self.sync_account(account['id'], 'absent' if action == 'off' else 'present', room_checked=True)
        if action == 'off' and result['outcome'] not in api.SYNC_FAILURES:
            self.marked_change = True             # unmarked, even when Infisical held nothing
        self.facts['sync'] = result['outcome']
        if result.get('code') == 'too_large':
            raise s.Coded('too_large', 'No room in the store to record a sync; nothing was sent.')
        return result

    # -- private-host certificate exceptions (R12 c) --

    def cert_fields(self, *, private):
        """host (and sha256) of a pm.cert, pm.cert_check or pm.cert_window request, recorded in the audit."""
        request = self.request
        try:
            host = pms.cert_host(request['host']) if private else pms.host_form(request['host'])
        except pms.Invalid:
            raise s.Coded('refused', 'A host is a private host (an address in R12\'s ranges or a .local, .lan or '
                          '.home.arpa name), lowercase, without a port.' if private else
                          'A host is a lowercase DNS name or an address literal, without a port.') from None
        self.facts['host'] = host
        sha256 = request.get('sha256')
        if sha256 is not None:
            if not isinstance(sha256, str) or not pms.SHA256.fullmatch(sha256):
                raise s.Coded('refused', 'sha256 is the leaf certificate\'s SHA-256: 64 lowercase hex digits.')
            self.facts['sha256'] = sha256
        return host, sha256

    def accepted_by(self):
        """Who accepted an exception, as the audit names callers: the principal, the client's label, and for the
        controller whom it accepted for (the agent whose tab shows the certificate)."""
        by = {'principal': self.principal}
        for key in ('label', 'on_behalf'):
            value = self.request.get(key)
            if not isinstance(value, str) or (key == 'on_behalf' and (self.principal != api.CONTROLLER
                                                                      or not pms.WORD.fullmatch(value))):
                continue
            with contextlib.suppress(pms.Invalid):
                by[key] = pms._client_label(value)
        return by

    def op_cert(self):
        """accept: a new exception (host, leaf SHA-256) on one account; revoke: every exception of that host on it.
        Neither is a Default change, neither asks anyone (OD4, OD5); a store write with the account's revision raised."""
        request = self.request
        action = request['action']
        if action not in api.CERT_ACTIONS:
            raise s.Coded('refused', 'action is accept or revoke.')
        self.facts['action'] = action
        if action == 'accept':
            host, sha256 = self.cert_fields(private=True)
            error = request.get('error')
            if sha256 is None:
                raise s.Coded('refused', 'accept names the leaf certificate\'s sha256.')
            if error is not None and (not isinstance(error, str) or not pms.NET_ERROR.fullmatch(error)):
                raise s.Coded('refused', 'error is Chromium\'s net error name (net::ERR_CERT_...).')
            private_resolution(host)
        else:
            if 'sha256' in request or 'error' in request:
                raise s.Coded('refused', 'revoke names the account and the host only: it removes every exception of '
                              'that host.')
            host, sha256 = self.cert_fields(private=False)
        with self.store.writing() as tx:
            account = self.account(tx.partition(self.partition))
            if action == 'accept':
                pms.cert_accept(account, host, sha256, error, by=self.accepted_by(), now=tx.now)
                removed = None
            else:
                removed = pms.cert_revoke(account, host, now=tx.now)
            tx.commit()
        extra = {'host': host, 'exceptions': len(account['cert_exceptions'])}
        if action == 'accept':
            extra['sha256'] = sha256
        else:
            extra['removed'] = removed
        return self.written(action, account, changed=True, **extra)

    def op_cert_check(self):
        """{accepted}: whether an account of either partition holds an exception for exactly this host and leaf. A
        public host never does."""
        host, sha256 = self.cert_fields(private=False)
        if sha256 is None:
            raise s.Coded('refused', 'sha256 is required.')
        return {'accepted': api.private_host(host) and pms.cert_holds(self.body(), host, sha256)}

    def op_cert_window(self):
        """One durable, single-use permit. A close/reset fences an open still in the socket queue or DNS/store
        wait. No send-to-service-start time bound is needed. The ledger and private resolution still gate open."""
        state = self.request['state']
        if state not in api.CERT_WINDOW_STATES:
            raise s.Coded('refused', 'Unknown window state.')
        self.facts['action'] = state
        fields = set(self.request) - {'operation', 'state'} - api.COMMON_OPTIONAL
        expected = set() if state == 'reset' else {'host', 'sha256'} | ({'permit'} if state != 'prepare' else set())
        if fields != expected:
            raise s.Coded('refused', 'Unexpected window fields.')
        host, sha256 = (None, None) if state == 'reset' else self.cert_fields(private=state in ('open', 'prepare'))
        if state != 'reset' and sha256 is None:
            raise s.Coded('refused', 'sha256 is required.')
        permit = self.request.get('permit')
        if state in ('open', 'close') and not window_permit(permit):
            raise s.Coded('refused', 'Invalid window permit.')
        if state == 'open':
            private_resolution(host)          # before the lock: a name's lookup may take a while
        with self.store.locked():
            if state in ('open', 'prepare') and not pms.cert_holds(self.body(), host, sha256):
                raise s.Coded('refused', 'No account holds an exception for that host and certificate.')
            failed = False
            try:
                with window_lock():
                    fence = read_window_fence(allow_missing=state == 'reset')
                    if state in ('open', 'close') and (fence['permit'] != permit or fence['host'] != host
                            or fence['sha256'] != sha256 or fence['state'] not in ('ready', 'used')
                            or state == 'open' and fence['state'] != 'ready'):
                        raise s.Coded('refused', 'Stale or consumed window permit.')
                    self.check()             # recheck the pinned caller at the mutation, after DNS/lock waits
                    if state == 'prepare':
                        fence = dict(schema_version=1, state='ready', permit=uuid.uuid4().hex, host=host, sha256=sha256)
                    elif state == 'open':
                        fence['state'] = 'used'
                    else:
                        fence = closed_window_fence()
                    # Persist retirement/consumption BEFORE policy. A crash at any subsequent instruction can
                    # leave a window needing close, but can never leave its old permit able to open again.
                    write_window_fence(fence)
                    self.check()
                    write_window([host] if state == 'open' else [])
            except OSError:
                failed = True               # no OM Browser policy folder here, or it cannot be written
            if failed:
                raise s.Coded('unavailable', 'The certificate window could not be written.')
        if state == 'prepare':
            return {'state': state, 'permit': fence['permit']}
        if state == 'reset':
            return {'state': state}
        if state == 'open':
            return {'state': 'open', 'host': host, 'sha256': sha256, 'until': pms.iso(time.time() + api.CERT_WINDOW_S)}
        return {'state': 'close', 'host': host, 'sha256': sha256}

    # -- Default proposals and confirmations (R4, OD14) --

    def op_propose(self):
        request = self.request
        kind = request['kind']
        if not isinstance(kind, str) or kind not in api.PROPOSE_FIELDS:
            raise s.Coded('refused', 'Unknown proposal kind.')
        required, optional = api.PROPOSE_FIELDS[kind]
        base = {'operation', 'alias', 'account', 'kind'}
        if not base | required <= set(request) or set(request) - base - required - optional - api.COMMON_OPTIONAL:
            raise s.Coded('refused', 'Unexpected request field.')
        self.facts['action'] = kind
        value = self.value() if kind == 'add_default' else None
        with self.store.locked():
            with self.store.writing() as tx:
                part = tx.partition(self.partition)
                account = self.account(part)
                if pms.pending_for(tx.body, self.partition, account['id'], tx.now):
                    raise s.Coded('proposal_pending')
                # Admission, not a schema limit: old oversized queues remain readable and decidable. The write lock
                # makes this one cap across partitions and channels, including proposals awaiting relay delivery.
                if sum(pms.proposal_state(p, tx.now) == 'pending' for p in tx.body['proposals'].values()) \
                        >= api.MAX_PENDING_PROPOSALS:
                    raise s.Coded('proposal_limit')
                old = account['default']
                if old is None:
                    raise s.Coded('refused', 'The account holds no password; set its first one directly.')
                held = None
                if kind == 'add_default':
                    entry = pms.entry_with_value(account, value)
                    if entry is None:
                        # The new password waits in the proposal, under the id its entry will take, and joins the
                        # history only when the owner confirms: a decline, expiry, staleness or delivery refusal
                        # changes nothing (R4, PoD#5).
                        if len(account['history']) >= api.MAX_HISTORY:
                            raise s.Coded('too_large', 'The account holds MAX_HISTORY passwords; remove one first.')
                        new, held = pms.new_entry_id(), value
                    else:
                        kind, new = 'switch', entry['id']
                elif kind == 'switch':
                    new = pms.entry_of(account, request['entry'])['id']
                elif kind == 'confirm_provisional':
                    if account['default_confirmed']:
                        raise s.Coded('refused', 'The Default is confirmed already.')
                    new = pms.entry_of(account, request['entry'])['id'] if 'entry' in request else old
                else:
                    successor = request.get('successor')
                    others = [e['id'] for e in account['history'] if e['id'] != old]
                    if others and successor is None:
                        raise s.Coded('refused', 'Name the entry that becomes the Default (successor).')
                    new = pms.entry_of(account, successor)['id'] if successor is not None else None
                    if new == old:
                        raise s.Coded('refused', 'The successor is another entry.')
                if kind in ('switch', 'add_default') and new == old and account['default_confirmed']:
                    raise s.Coded('refused', 'That entry is the Default already.')
                proposal = {'id': pms.new_proposal_id(), 'nonce': pms.new_nonce(), 'partition': self.partition,
                            'account': account['id'], 'kind': kind, 'old_entry': old, 'new_entry': new,
                            'proposer': pms.removed_by(self.principal, self.by_label()),
                            'created_at': pms.iso(tx.now), 'expires_at': pms.iso(tx.now + api.PROPOSAL_EXPIRY_S),
                            # Enable the UI only after the relay's verdict: a rate limit must never expose a
                            # confirmable fallback while delivery is in flight.
                            'state': 'pending', 'channels': ['telegram'], 'telegram': None, 'decided': None,
                            'applied': None, 'sync': None}
                if held is not None:
                    proposal['value'] = held
                tx.body['proposals'][proposal['id']] = proposal
                tx.commit()
            self.facts.update(proposal=proposal['id'], entries=[e for e in (old, new) if e])
            old_value = pms.entry_of(account, old)['value']
            new_value = held if held is not None else pms.entry_of(account, new)['value'] if new else None
            held = None
        delivered = self.ask_relay(proposal, account, old_value, new_value)
        with self.store.writing() as tx:
            stored = tx.body['proposals'].get(proposal['id'])
            if stored is not None and delivered == 'rate_limited' and stored['state'] in ('pending', 'expired'):
                # Nothing reached the owner: retain neither this record nor its held value, even if it just expired.
                # The nonsecret refusal/expiry audits keep the diagnosis; Default, history and legacy records stay.
                del tx.body['proposals'][proposal['id']]
                tx.commit(reserve=0)
            elif stored is not None and stored['state'] == 'pending':
                if isinstance(delivered, int):
                    stored['telegram'] = {'message_id': delivered}
                    stored['channels'] = ['telegram', 'ui']
                else:
                    # The private UI's card still shows it to the owner (R4): the proposal waits there only, its new
                    # password still held in it until the owner answers.
                    stored['channels'] = ['ui']
                tx.commit(reserve=0)
            proposal = stored or proposal
        if delivered == 'rate_limited':
            raise s.Coded('rate_limited')
        proposal = {k: v for k, v in proposal.items() if k != 'value'}    # the stored proposal keeps it until decided
        view = pms.proposal_view(proposal, account, self.now())
        answer = {'proposal': view, 'account': pms.account_brief(account), 'old_entry': old, 'new_entry': new,
                  'old_b64': api.to_b64(old_value), 'new_b64': api.to_b64(new_value) if new_value is not None else None}
        if not isinstance(delivered, int):
            answer['telegram'] = delivered    # too_long or relay_unavailable: shown on the private UI's card only
        return answer

    def ask_relay(self, proposal, account, old_value, new_value):
        """confirm.request to the relay with the two values in one sealed memory file: the message id once Telegram's
        copy is checked exact, else rate_limited (no fallback), too_long or relay_unavailable (UI fallback)."""
        fd = -1
        try:
            fd = sealed(json.dumps({'old': old_value, 'new': new_value}, ensure_ascii=False).encode('utf-8'))
            request = {'v': 1, 'op': 'confirm.request', 'request_id': proposal['id'], 'alias': self.alias,
                       'nonce': proposal['nonce'], 'expires_in_s': api.PROPOSAL_EXPIRY_S,
                       'binding': {'account': account['id'], 'old_entry': proposal['old_entry'],
                                   'new_entry': proposal['new_entry']},
                       'labels': {'proposer': PROPOSERS.get(self.principal, 'an agent'), 'account': account['label'],
                                  'site': account['site'] or (account['origins'][0] if account['origins'] else ''),
                                  'username': account['username'], 'kind': proposal['kind']}}
            answer = relay_control(request, fds=[fd])
        except (OSError, ValueError):
            answer = None
        finally:
            if fd >= 0:
                os.close(fd)
        if isinstance(answer, dict) and answer.get('ok') is True and type(answer.get('message_id')) is int \
                and answer['message_id'] > 0:
            return answer['message_id']
        if isinstance(answer, dict) and answer.get('ok') is False and answer.get('error') in ('too_long', 'rate_limited'):
            return answer['error']
        return 'relay_unavailable'

    def op_confirm(self):
        request = self.request
        channel, decision, binding = request['channel'], request['decision'], request['binding']
        expected = {api.RELAY: 'telegram', api.OWNER_UI: 'ui'}.get(self.principal)
        if channel != expected:
            raise s.Coded('refused', 'This caller does not record that channel.')
        self.facts['channel'] = channel
        if decision not in api.DECISIONS or not isinstance(binding, dict) or set(binding) != api.BINDING_FIELDS:
            raise s.Coded('refused', 'A decision is confirm or decline, with the exact binding.')
        evidence = request.get('evidence')
        if evidence is not None:
            try:
                pms._evidence(evidence)
            except pms.Invalid:
                raise s.Coded('refused', 'Evidence is a few named ids.') from None
            self.facts['evidence'] = evidence
        self.facts['action'] = decision
        follow = None
        with self.store.locked():
            with self.store.writing() as tx:
                proposal = tx.body['proposals'].get(request['proposal']) if isinstance(request['proposal'], str) \
                    else None
                if proposal is None or proposal['partition'] != self.partition:
                    raise s.Coded('absent', 'No such proposal.')
                self.facts.update(proposal=proposal['id'], account=proposal['account'])
                for expired in tx.expired:
                    if expired['id'] == proposal['id']:
                        tx.commit()
                if proposal['state'] == 'expired':
                    raise s.Coded('proposal_expired')
                if proposal['state'] in ('applied', 'declined', 'stale'):
                    raise s.Coded('proposal_used')
                if proposal['state'] != 'pending' or channel not in proposal['channels']:
                    raise s.Coded('refused', 'That proposal was never shown to the owner on this channel.')
                if not _same_binding(proposal, binding) or (
                        channel == 'telegram' and evidence is not None and proposal['telegram'] is not None
                        and evidence.get('prompt_message_id', proposal['telegram']['message_id'])
                        != proposal['telegram']['message_id']):
                    raise s.Coded('binding_mismatch')
                decided = {'channel': channel, 'decision': decision, 'at': pms.iso(tx.now)}
                if evidence is not None:
                    decided['evidence'] = evidence
                proposal['decided'] = decided
                part = tx.partition(self.partition)
                account = part['accounts'].get(proposal['account'])
                self.facts['entries'] = [e for e in (proposal['old_entry'], proposal['new_entry']) if e]
                if decision == 'decline':
                    proposal['state'] = 'declined'
                    proposal.pop('value', None)
                    tx.commit(reserve=0)
                    return {'state': 'declined', 'account': proposal['account'],
                            'revision': account['revision'] if account else None, 'sync': None}
                if _stale(proposal, account):
                    proposal['state'] = 'stale'
                    proposal.pop('value', None)
                    tx.commit(reserve=0)
                    raise s.Coded('proposal_stale')
                if 'value' in proposal:
                    # The confirmed new password joins the history now, under the id the binding named.
                    proposer = proposal['proposer']
                    account['history'].append(pms.new_entry(proposal.pop('value'), source=proposer['principal'],
                                                            principal=proposer['principal'], now=tx.now,
                                                            label=proposer.get('label'),
                                                            entry_id=proposal['new_entry']))
                if proposal['kind'] == 'remove_default':
                    pms.remove_entry(part, account, proposal['old_entry'], successor=proposal['new_entry'],
                                     principal=proposal['proposer']['principal'],
                                     label=proposal['proposer'].get('label'), now=tx.now)
                else:
                    account['default'] = proposal['new_entry']
                    pms.touch(account, tx.now)
                account['default_confirmed'] = True
                proposal['state'] = 'applied'
                proposal['applied'] = {'revision': account['revision']}
                moved = proposal['old_entry'] != proposal['new_entry']
                if moved and account['sync']['marked']:
                    account['sync']['state'] = 'pending'
                    follow = account['id']
                tx.commit(reserve=0)            # the owner's answer is recorded even at the store's bound
        if follow is not None:
            self.defer.append(lambda check: self.confirm_followup(proposal['id'], follow, check))
        return {'state': 'applied', 'account': account['id'], 'revision': account['revision'],
                'sync': 'pending' if follow else None}

    def confirm_followup(self, proposal_id, account_id, check):
        """After the answer: the sync follow-up of the confirmed account, recorded in the proposal and the account."""
        with self.store.locked():
            result = self.sync_account(account_id, 'present', check=check, proposal=proposal_id)
            result.pop('sign_in', None)
            with self.store.writing() as tx:
                proposal = tx.body['proposals'].get(proposal_id)
                if proposal is not None:
                    proposal['sync'] = result
                    tx.commit(reserve=0)

    # -- import (R3) --

    def op_import(self):
        request = self.request
        mode = request['mode']
        if mode not in api.IMPORT_MODES or (mode == 'preview') == ('preview_sha256' in request):
            raise s.Coded('refused', 'preview, or apply with the preview\'s sha256.')
        self.facts['action'] = mode
        data = csv_bytes(request['csv_b64'])
        request['csv_b64'] = None                # the base64 copy goes at once: a full store is near MemoryMax
        csv_sha256 = hashlib.sha256(data).hexdigest()
        if mode == 'apply' and not (isinstance(request['preview_sha256'], str)
                                    and hmac.compare_digest(request['preview_sha256'], csv_sha256)):
            raise s.Coded('refused', 'Apply exactly the file you previewed.')
        try:
            import om_pm_csv
        except ImportError:
            raise s.Coded('unavailable', 'The CSV reader is not installed.') from None
        refused = None
        try:
            parsed = om_pm_csv.parse(data)
        except om_pm_csv.ImportRefused as e:
            refused = e.code if isinstance(getattr(e, 'code', None), str) else 'refused'
        if refused is not None:
            # too_large, not_utf8 or no_valid_row: a whole-file refusal by its word, never by content.
            raise s.Coded(refused)
        data = None
        if mode == 'preview':
            plan = self.import_plan(om_pm_csv, parsed, self.part(self.body()), self.now())
            self.facts['counts'] = _counts(plan)
            return {'mode': 'preview', 'csv_sha256': csv_sha256, 'reading': parsed.get('reading'),
                    'counts': copy.deepcopy(plan.get('counts')), 'refused': _refused_rows(plan),
                    'values_emitted': False}
        with self.store.writing() as tx:
            part = tx.partition(self.partition)
            plan = self.import_plan(om_pm_csv, parsed, part, tx.now, guard=True)
            parsed = None
            changed, pending, gained = apply_import(part, plan, self.partition, tx.now, om_pm_csv.appended)
            # An agent's import may not bring back, with a password, an account another stands for (F1).
            index = pms.StandIns(tx.body) if self.principal in api.AGENTS else None
            for account_id in [a['id'] for a in plan['creates']] + gained:
                self.no_stand_in(tx.body, part['accounts'][account_id], index)
            generation = tx.commit() if changed else tx.generation
        self.facts['counts'] = _counts(plan)
        return {'mode': 'apply', 'csv_sha256': csv_sha256, 'reading': plan.get('reading'),
                'counts': copy.deepcopy(plan.get('counts')), 'refused': _refused_rows(plan), 'applied': True,
                'changed': changed, 'generation': generation, 'sync_pending': pending, 'values_emitted': False}

    def import_plan(self, csv_module, parsed, part, now, *, guard=False):
        """om_pm_csv.plan against the partition's accounts, which it only reads. With `guard` (apply, inside the write
        transaction) a plan that changed them refuses the import: a digest before and after, rather than a second
        copy of every account (MemoryMax)."""
        accounts = part['accounts']
        before = pms.digest(accounts) if guard else None
        refused_type = getattr(csv_module, 'ImportRefused', None)
        try:
            plan = csv_module.plan(parsed, accounts, partition=self.partition, now=pms.iso(now),
                                   principal=self.principal, new_id=lambda: str(uuid.uuid4()),
                                   new_entry_id=pms.new_entry_id)
        except Exception as e:
            if refused_type is None or not isinstance(e, refused_type):
                raise
            code = getattr(e, 'code', None)
            # no_valid_row when the plan refuses every row: a whole-file refusal by its word (4.5.0 review F5).
            raise s.Coded(code if isinstance(code, str) and code in api.CODES else 'refused') from None
        if guard and pms.digest(accounts) != before:
            raise s.Coded('refused', 'The import plan changed the store\'s accounts; nothing was written.')
        if not isinstance(plan, dict) or not isinstance(plan.get('creates'), list) or not isinstance(
                plan.get('updates'), list):
            raise s.Coded('malformed', 'The import plan is invalid.')
        plan.setdefault('reading', parsed.get('reading'))
        return plan


def _restores(part, item, ref):
    """Whether `ref` (an id or a path) names the account a removed item belongs to."""
    if item['kind'] == 'account':
        account_id, path = item['account']['id'], item['account']['path']
    else:
        account_id = item['account']['account_id']
        path = (part['accounts'].get(account_id) or {}).get('path')
    if ref == account_id:
        return True
    try:
        return path is not None and pms.checked_path(ref) == path
    except pms.Invalid:
        return False


def _same_binding(proposal, binding):
    nonce = binding.get('nonce')
    return (binding.get('account') == proposal['account'] and binding.get('old_entry') == proposal['old_entry']
            and binding.get('new_entry') == proposal['new_entry'] and isinstance(nonce, str)
            and hmac.compare_digest(nonce.encode('utf-8', 'surrogatepass'), proposal['nonce'].encode('ascii')))


def _stale(proposal, account):
    """The account is gone (or moved partition), its Default is no longer the old entry, an entry left, or a
    provisional Default was confirmed meanwhile."""
    if account is None or account['default'] != proposal['old_entry']:
        return True
    ids = {e['id'] for e in account['history']}
    if 'value' in proposal:
        # A proposed new password: the history must still have room, and must not have gained the same value.
        if len(ids) >= api.MAX_HISTORY or pms.entry_with_value(account, proposal['value']) is not None:
            return True
    elif proposal['new_entry'] is not None and proposal['new_entry'] not in ids:
        return True
    if proposal['kind'] == 'confirm_provisional' and account['default_confirmed']:
        return True
    if proposal['kind'] == 'remove_default' and proposal['new_entry'] is None and len(ids) > 1:
        return True
    return False


def sync_result(account, raw, outcome, now):
    """RESULT: one per account and call, nonsecret by construction (only these keys, of these types)."""
    raw = raw if isinstance(raw, dict) else {}
    changed = raw.get('changed') if isinstance(raw.get('changed'), dict) else {}
    fields = changed.get('fields') if isinstance(changed.get('fields'), list) else []
    versions = raw.get('versions') if isinstance(raw.get('versions'), dict) else {}

    def side(name):
        item = versions.get(name) if isinstance(versions.get(name), dict) else {}
        return {k: item.get(k) if type(item.get(k)) is int else None
                for k in ('PASSWORD', 'ACCOUNT', 'NOTE', 'TOTP_SEED') if k in ('PASSWORD', 'ACCOUNT') or k in item}
    return {'account': account['id'], 'path': account['path'], 'outcome': outcome,
            'changed': {'password': changed.get('password') is True,
                        'fields': [f for f in fields if isinstance(f, str) and pms.WORD.fullmatch(f)][:16]},
            'versions': {'before': side('before'), 'after': side('after')},
            'history_added': [e for e in raw.get('history_added') or [] if isinstance(e, str)
                              and pms.ENTRY_ID.fullmatch(e)][:api.MAX_HISTORY],
            'foreign_keys': [k for k in raw.get('foreign_keys') or [] if isinstance(k, str)
                             and pms.KEY.fullmatch(k)][:100],
            **({'merged': ['note']} if raw.get('merged') == ['note'] else {}),
            **({'seed_left': True} if raw.get('seed_left') is True else {}),
            'marked': account['sync']['marked'], 'pending': outcome in api.SYNC_FAILURES, 'at': pms.iso(now)}


def csv_bytes(encoded):
    """The imported file's bytes from canonical base64, within MAX_CSV; never decoded as text here."""
    import base64
    import binascii
    if not isinstance(encoded, str) or len(encoded) > 4 * ((api.MAX_CSV + 2) // 3) + 4:
        raise s.Coded('too_large')
    data = None
    try:
        data = base64.b64decode(encoded.encode('ascii'), validate=True)
        if base64.b64encode(data).decode('ascii') != encoded:
            data = None
    except (binascii.Error, ValueError, UnicodeError):
        data = None
    if data is None or not data:
        raise s.Coded('refused', 'The file is canonical base64.')
    if len(data) > api.MAX_CSV:
        raise s.Coded('too_large')
    return data


def _counts(plan):
    counts = plan.get('counts') if isinstance(plan, dict) else None
    return {k: v for k, v in counts.items() if isinstance(k, str) and type(v) is int} if isinstance(counts, dict) \
        else {}


def follow_pending(account):
    """In the commit that changes what Infisical mirrors of a marked account: its sync reads pending until the
    follow-up records synced or failed, so an instance that dies first leaves it pending, never synced with a stale
    copy (4.5.0 review F3)."""
    if account['sync']['marked']:
        account['sync']['state'] = 'pending'


def _refused_rows(plan):
    """Refused rows by number and reason only, never by content: the first om_pm_api.MAX_REFUSED_LISTED of them
    (counts.rows_refused has the total), so an answer stays small whatever the file."""
    rows = []
    for item in plan.get('refused') or []:
        if len(rows) >= api.MAX_REFUSED_LISTED:
            break
        if isinstance(item, dict) and type(item.get('row')) is int and isinstance(item.get('reason'), str) \
                and pms.WORD.fullmatch(item['reason']):
            rows.append({'row': item['row'], 'reason': item['reason']})
    return rows


def apply_import(part, plan, partition, now, appended):
    """Commit a plan into the partition: new accounts and the entries and note text existing ones lack. All or
    nothing: any inconsistency refuses the whole import before the store is written. An update's `default` and
    `default_confirmed` (only for an account that had no Default) apply while it still has none; otherwise the
    store moved on since the plan and the apply is refused as a conflict (preview again). `appended(note, text)`
    is om_pm_csv's, so the note is the one the plan measured."""
    creates, updates = plan['creates'], plan['updates']
    pending, gained_ids = 0, []
    if len(part['accounts']) + len(creates) > api.MAX_ACCOUNTS:
        raise s.Coded('too_large')
    paths = {a['path'] for a in part['accounts'].values()}
    for account in creates:
        try:
            pms.validate_account(account, partition)
        except pms.Invalid:
            raise s.Coded('malformed', 'The import would create an invalid account.') from None
        if account['id'] in part['accounts'] or account['path'] in paths or account['sync']['marked']:
            raise s.Coded('conflict', 'The import plan does not match the store.')
        paths.add(account['path'])
        part['accounts'][account['id']] = account
    for update in updates:
        if not isinstance(update, dict) or set(update) - {'account', 'add_entries', 'append_note', 'default',
                                                          'default_confirmed'}:
            raise s.Coded('malformed', 'The import plan is invalid.')
        account = part['accounts'].get(update.get('account'))
        entries = update.get('add_entries') or []
        if account is None or not isinstance(entries, list):
            raise s.Coded('conflict', 'The import plan does not match the store.')
        added = []
        for entry in entries:
            try:
                pms.validate_entry(entry)
            except pms.Invalid:
                raise s.Coded('malformed', 'The import plan is invalid.') from None
            if pms.entry_with_value(account, entry['value']) is not None or any(
                    e['id'] == entry['id'] for e in account['history']):
                raise s.Coded('conflict', 'The import plan does not match the store.')
            if len(account['history']) >= api.MAX_HISTORY:
                raise s.Coded('too_large')
            account['history'].append(entry)
            added.append(entry)
        if update.get('default') is not None:
            if account['default'] is not None:
                raise s.Coded('conflict', 'The account gained a Default since the preview; preview again.')
            if type(update.get('default_confirmed')) is not bool or update['default'] not in {
                    e['id'] for e in account['history']}:
                raise s.Coded('malformed', 'The import plan is invalid.')
            account['default'], account['default_confirmed'] = update['default'], update['default_confirmed']
            gained = True
        elif added and account['default'] is None:
            # An existing account without passwords gains a Default as a new account would (OD8).
            account['default'], account['default_confirmed'] = added[0]['id'], len(added) == 1
            gained = True
        else:
            gained = False
        if gained:
            gained_ids.append(account['id'])
        if (gained or update.get('append_note') is not None) and account['sync']['marked']:
            # Import never syncs (R3), so a marked account that gained a Default or note text waits for sync, pending,
            # never reading synced while Infisical lacks it (4.5.0 review F4).
            follow_pending(account)
            pending += 1
        note = update.get('append_note')
        if note is not None:
            if not isinstance(note, str) or not note:
                raise s.Coded('malformed', 'The import plan is invalid.')
            account['note'] = appended(account['note'], note)
        if added or note is not None:
            try:
                pms.validate_account(account, partition)
            except pms.Invalid:
                raise s.Coded('too_large', 'The import would exceed an account\'s limits.') from None
            pms.touch(account, now)
    changed = bool(creates) or any(u.get('add_entries') or u.get('append_note') is not None for u in updates)
    return changed, pending, gained_ids


# ---------- the certificate policy window (R12 c) ----------
# OM Browser's managed policy sets SSLErrorOverrideAllowed false: nobody clicks through a certificate error. While the
# controller applies an exception, the broker writes CERT_WINDOW, beside that policy, as exactly
# {"SSLErrorOverrideAllowedForOrigins": [host]} for one host, and closes it ([]) right after, or after CERT_WINDOW_S
# at the next broker request. It writes no other file there and no other key. Chromium remembers the decision the
# controller then makes in the tab (host, error, chain) for about 7 days; the window itself never stays open.

def window_pattern(host: str) -> str:
    """How SSLErrorOverrideAllowedForOrigins names a host: the host itself (any scheme and port), an IPv6 literal in
    brackets."""
    return '[' + host + ']' if ':' in host else host


def window_text(hosts) -> bytes:
    """The window file's exact bytes: one key, the hosts' patterns (none when closed)."""
    return (json.dumps({api.CERT_WINDOW_KEY: [window_pattern(h) for h in hosts]}, separators=(',', ':')) + '\n').encode()


WINDOW_CLOSED = window_text([])
# A larger backwards wall-clock correction expires an open file instead of extending its deadline (re-check B3).
WINDOW_CLOCK_SKEW = 5


def write_window(hosts, path=None):
    """Replace the window file atomically: a temporary file in the same folder, fsync, rename, fsync of the folder;
    root 0644 (Chromium reads it as the owner). A temporary file an interrupted write left is removed first."""
    path = pathlib.Path(path or CERT_WINDOW)
    folder = path.parent
    data = window_text(hosts)
    for stale in folder.glob('.' + path.name + '.*.tmp'):
        with contextlib.suppress(OSError):
            os.unlink(stale)
    temporary = folder / ('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def private_resolution(host):
    """A named host's addresses must all be private before an exception is accepted for it or a window opens for it
    (PR B review B5): the broker resolves it itself. An address literal passes as it is."""
    try:
        api.private_resolution(host)
    except ValueError as e:
        raise s.Coded('address_unknown' if str(e) == 'unknown' else 'address_public') from None


#: The window's own lock in the broker's state folder (root 0600).
WINDOW_LOCK = 'window.lock'
WINDOW_FENCE = 'window-fence.json'


def window_permit(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value) is not None


def closed_window_fence():
    return dict(schema_version=1, state='closed', permit=None, host=None, sha256=None)


def read_window_fence(*, allow_missing=False):
    """Bounded no-follow read under window_lock. Only reset initializes an absent record: open/prepare cannot
    mistake lost state for a live permit. Corrupt or unsafe state refuses reset too, retaining it for diagnosis."""
    path = pathlib.Path(STATE) / WINDOW_FENCE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        if allow_missing:
            return closed_window_fence()
        raise s.Coded('refused', 'Missing window fence.') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 \
                or stat.S_IMODE(st.st_mode) != 0o600 or not 0 < st.st_size <= 1024:
            raise s.Coded('refused', 'Unsafe window fence.')
        raw = os.read(fd, 1025)
    finally:
        os.close(fd)
    valid = False
    try:
        data = json.loads(raw, object_pairs_hook=s.no_duplicates)
        valid = (isinstance(data, dict) and set(data) == set(closed_window_fence())
                 and type(data['schema_version']) is int and data['schema_version'] == 1)
        if valid and data['state'] == 'closed':
            valid = data == closed_window_fence()
        elif valid:
            valid = (data['state'] in ('ready', 'used') and window_permit(data['permit'])
                     and pms.cert_host(data['host']) == data['host'] and isinstance(data['sha256'], str)
                     and pms.SHA256.fullmatch(data['sha256']) is not None)
    except (ValueError, TypeError, KeyError, pms.Invalid):
        valid = False
    if not valid:
        raise s.Coded('refused', 'Invalid window fence.')
    return data


def write_window_fence(data):
    """Atomic, fsynced singleton in the broker's private state; bounded independently of request history. The
    policy folder still holds only Chromium's one policy key. Callers hold window_lock through both writes."""
    path = pathlib.Path(STATE) / WINDOW_FENCE
    temporary = path.with_name('.window-fence.tmp')
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            raw = memoryview((json.dumps(data, separators=(',', ':')) + '\n').encode())
            while raw:
                raw = raw[os.write(fd, raw):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
        raise


@contextlib.contextmanager
def window_lock(seconds=2):
    """The certificate window's own lock, held only around a look at the window file and its write: by the broker's
    open and close (inside the store lock) and by an expiry (alone). An expiry so never waits behind a long store
    write such as a sync, and stays within a second of the deadline (PR B review B14). `busy` when it is not free."""
    pms.Store._private_dir(pathlib.Path(STATE))
    fd = os.open(pathlib.Path(STATE) / WINDOW_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or st.st_mode & 0o077:
            raise s.Coded('refused', 'Unsafe window lock.')
        deadline = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise s.Coded('busy', 'The certificate window is being written.') from None
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)


def expire_window(path=None, *, now=None) -> bool:
    """Close a window older than CERT_WINDOW_S or timestamped too far ahead; whether it did. Every request asks first;
    while no window is
    open this is one stat (a closed window file has WINDOW_CLOSED's size, an absent one is closed too)."""
    path = pathlib.Path(path or CERT_WINDOW)
    def fresh(st):
        age = (now if now is not None else time.time()) - st.st_mtime
        return -WINDOW_CLOCK_SKEW <= age < api.CERT_WINDOW_S
    try:
        st = os.stat(path)
    except OSError:
        return False
    if st.st_size == len(WINDOW_CLOSED) or fresh(st):
        return False
    with window_lock():
        st = os.stat(path)
        if st.st_size == len(WINDOW_CLOSED) or fresh(st):
            return False
        write_window([], path)
    with contextlib.suppress(Exception):
        store().audit({'at': pms.iso(time.time()), 'principal': None, 'mode': 'expiry', 'op': 'pm.cert_window',
                       'action': 'expired', 'partition': None, 'outcome': 'ok'}, stream='reads')   # with its opening
    return True


def window_guard(path=None, *, clock=time.time, sleep=time.sleep, rounds=None) -> int:
    """om-browser-cert-window.service: closes an open window at its CERT_WINDOW_S deadline whether or not a broker
    request comes (PR B review B6), so a controller that died before its close, or a close that never arrived, leaves
    a host in the file for at most about a minute. Chromium's policy reload can lag close by 10-12 s; the controller's
    agents' backstop covers that lag. A stat each second while a window is open, each 5 s while none is.
    expire_window looks again under the broker's lock before it writes, so a window opened since is never closed
    early. `rounds` bounds the loop for tests."""
    path = pathlib.Path(path or CERT_WINDOW)
    done = 0
    while rounds is None or done < rounds:
        done += 1
        try:
            open_ = os.stat(path).st_size != len(WINDOW_CLOSED)
        except OSError:
            open_ = False
        if open_:
            with contextlib.suppress(Exception):     # a failed close is tried again next second
                expire_window(path, now=clock())
        sleep(1 if open_ else 5)
    return 0


def sealed(data: bytes) -> int:
    """A memory file holding exactly `data`, sealed against any change; the caller closes it."""
    fd = os.memfd_create('om-pm-proposal', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        return fd
    except BaseException:
        os.close(fd)
        raise


def relay_control(request, fds=()):
    """One control request to the Telegram relay (/run/om-telegram/control.sock), a test seam."""
    import om_telegram_relay
    return om_telegram_relay.control(request, timeout=RELAY_TIMEOUT, fds=fds)


# ---------- adoption (R1 migration): Infisical accounts into the local store ----------

def adopt(catalog, client_factory, *, store=None, check=None):
    """Adopt every account of each bound environment into the local store: exact values, ACCOUNT metadata and TOTP
    seeds, ids kept, accounts with a PASSWORD marked synced (their remote identity recorded). Changes nothing in
    Infisical; reads only through the 4.4 discovery and read code. Idempotent: an account whose id the store holds
    (or holds as removed) is left as it is, so a rerun changes nothing. Rate-limit aware: a 429 ends the run as
    incomplete with what was read committed, and the next run continues. Returns a summary without values."""
    binding = catalog.get('password_manager') if catalog.get('schema_version') in (4, 5) else None
    if not binding:
        raise s.Coded('not_bound', 'The Password Manager is not bound.')
    st = store or pms.Store(STATE)
    state = st.state()
    if state not in ('ok', 'store_not_initialized'):
        raise s.Coded(state)                    # missing, corrupt or newer: never replaced, never merged into
    check = check or (lambda: None)
    known = {p: set() for p in pms.PARTITIONS}
    if state == 'ok':
        body = st.body()
        for name, part in body['partitions'].items():
            known[name] = (set(part['accounts']) | {i['account']['id'] for i in part['removed'] if i['kind'] == 'account'}
                           | set(part.get('purged', ())))
        body = None
    read = {}
    for alias, remote_environment in s.pm_aliases(binding).items():
        partition = pms.PARTITION_OF[alias]
        vault = Vault(client_factory(), catalog['endpoint'], binding['project_id'], remote_environment)
        try:
            vault.open()
            read[partition] = read_environment(vault, known[partition], check)
        except (s.Refusal, OSError):
            read[partition] = {'accounts': [], 'failed': [{'path': '/', 'reason': 'unavailable'}], 'unmanaged': [],
                               'complete': False, 'source': vault_source(vault)}
    summary = {}
    with st.writing(create=True) as tx:
        # The store's size bound (4.5.0 review F7): adopted accounts take what room is left, and those that do not fit
        # are reported store_full, so the run ends incomplete instead of refusing everything at the commit.
        room = pms.MAX_STORE - len(pms.canonical(tx.body).encode('utf-8')) - ADOPTION_HEADROOM
        for partition, found in read.items():
            part = tx.partition(partition)
            adopted = 0
            failed = list(found['failed'])
            for account in found['accounts']:
                if account['id'] in part['accounts'] or account['id'] in part.get('purged', ()) or any(
                        i['kind'] == 'account' and i['account']['id'] == account['id'] for i in part['removed']):
                    continue
                if any(a['path'] == account['path'] for a in part['accounts'].values()):
                    failed.append({'path': account['path'], 'reason': 'path_taken'})
                    continue
                if len(part['accounts']) >= api.MAX_ACCOUNTS:
                    failed.append({'path': account['path'], 'reason': 'too_many_accounts'})
                    continue
                size = len(pms.canonical(account).encode('utf-8')) + 64          # its key and separators too
                if size > room:
                    failed.append({'path': account['path'], 'reason': 'store_full'})
                    continue
                part['accounts'][account['id']] = account
                room -= size
                adopted += 1
            previous = part['adoption']
            record = {'state': 'complete' if found['complete'] and not failed else 'incomplete',
                      'at': previous['at'], 'adopted': previous['adopted'] + adopted, 'failed': failed,
                      'unmanaged': found['unmanaged'], 'source': found['source']}
            if adopted or {k: v for k, v in record.items() if k != 'at'} != {
                    k: v for k, v in previous.items() if k != 'at'}:
                record['at'] = pms.iso(tx.now)
            part['adoption'] = record
            summary[partition] = {'state': record['state'], 'adopted_now': adopted, 'adopted': record['adopted'],
                                  'failed': len(failed), 'unmanaged': len(found['unmanaged'])}
        generation = tx.commit(force=tx.generation == 0)
    for partition, item in summary.items():
        st.audit({'at': pms.iso(time.time()), 'principal': None, 'mode': 'CE PASSWORD MANAGER ADOPTION',
                  'op': 'pm.adopt', 'partition': partition, 'outcome': item['state'],
                  'counts': {k: item[k] for k in ('adopted_now', 'adopted', 'failed', 'unmanaged')}}, stream='changes')
    return {'generation': generation, 'partitions': summary, 'values_emitted': False}


def sync_notes(catalog, client_factory, *, check=None):
    """The pass a release runs over an existing store (#1252): each marked account whose note Infisical does not hold
    yet is synced once, on its own; a failure stays pending like any sync's. TOTP seeds are never part of it, and an
    unmarked account is never touched. Returns counts only."""
    aliases = {partition: alias for alias, partition in pms.PARTITION_OF.items()}
    counts = {'synced': 0, 'failed': 0}
    for partition, account_id in pms.notes_unsynced(store().body()):
        operation = Operation({'operation': 'pm.sync'}, catalog, {'principal': None, 'mode': 'CE PASSWORD MANAGER NOTES'},
                              check or (lambda: None), client_factory, None)
        try:
            operation.project_id, operation.remote_environment = s.pm_binding(catalog, aliases[partition])
            operation.partition = partition
            outcome = operation.sync_account(account_id, 'present')['outcome']
        except s.Refusal:
            outcome = 'refused'
        counts['failed' if outcome in api.SYNC_FAILURES else 'synced'] += 1
    return {**counts, 'values_emitted': False}


def unsynced():
    """How many accounts' newest sync failed, from the nonsecret audit; never which ones."""
    newest = {}
    for entry in store().audit_entries(match=lambda e: e.get('op') == 'pm.sync' and e.get('action') in ('present', 'absent')):
        key, now = (entry.get('partition'), entry.get('account')), (entry['action'], entry.get('outcome'))
        last = newest.get(key)
        if now == ('present', 'refused') and last and last[0] == 'absent' and last[1] not in api.SYNC_FAILURES:
            continue                             # a late follow-up after sync off: nothing was due
        newest[key] = now
    return sum(outcome in api.SYNC_FAILURES or outcome == 'too_large' for _, outcome in newest.values())


def nameable(text):
    """A key or folder name as the adoption report keeps it; one it cannot store (control or surrogate characters,
    over 500 characters) is reported as unprintable rather than refusing the whole adoption."""
    return text if isinstance(text, str) and pms.KEY.fullmatch(text) else '(unprintable)'


def vault_source(vault):
    return {'endpoint': vault.endpoint, 'project_id': vault.project_id, 'environment': vault.environment}


def read_environment(vault, known, check):
    """Every account of one environment as a store ACCOUNT, through the 4.4 discovery and reads. Accounts whose id is
    in `known` are not read again."""
    identity = {}
    found = discover(vault, check, identity=identity)
    failed, unmanaged, accounts = [], [], []
    for reason in found['partial_reasons']:
        if reason['reason'] in ('absent', 'rate_limited', 'depth'):
            failed.append({'path': reason.get('path', '/'), 'reason': reason['reason']})
    for item in found['foreign_keys']:
        unmanaged.append({'path': nameable(item['path']), 'key': nameable(item['key'])})
    for path in found['foreign_folders']:
        unmanaged.append({'path': nameable(path), 'key': '(folder)'})
    seen = set()
    limited = False
    # A folder that holds neither ACCOUNT nor PASSWORD (the TOTP seed an unmark leaves, say) is no account to adopt:
    # its keys are reported unmanaged, and it does not make the adoption incomplete (4.5.0 review F9).
    keys_only = {row['path'] for row in found['accounts'] if row['status'] == 'missing_record' and not row['has_password']}
    for row in found['accounts']:
        path = row['path']
        if row['has_totp']:
            unmanaged.append({'path': path, 'key': 'TOTP_SEED'})
        if path in keys_only:
            if 'NOTE' in row['versions']:
                unmanaged.append({'path': path, 'key': 'NOTE'})
            if not row['versions']:
                unmanaged.append({'path': path, 'key': '(folder)'})        # an empty folder in the account layout
            continue
        if row['status'] != 'ok' or row['record'] is None:
            failed.append({'path': path, 'reason': row['status'] if pms.WORD.fullmatch(row['status']) else 'unread'})
            continue
        record = row['record']
        if record['id'] in seen:
            failed.append({'path': path, 'reason': 'duplicate_id'})
            continue
        seen.add(record['id'])
        if record['id'] in known:
            continue
        if limited:
            failed.append({'path': path, 'reason': 'rate_limited'})
            continue
        try:
            accounts.append(adopted_account(vault, row, identity.get(path.rstrip('/')) or {}, check))
        except s.VaultStatus as e:
            limited = limited or e.status == 429
            failed.append({'path': path, 'reason': {429: 'rate_limited', 404: 'changed_during_read'}.get(
                e.status, 'unreadable')})
        except pms.Invalid:
            failed.append({'path': path, 'reason': 'invalid_record'})
        except s.Coded as e:
            failed.append({'path': path, 'reason': 'malformed_value' if e.code == 'malformed' else 'unreadable'})
    complete = all(r['reason'] == 'missing_account_record' and r.get('path') in keys_only
                   for r in found['partial_reasons'])
    return {'accounts': accounts, 'failed': failed, 'unmanaged': unmanaged, 'source': vault_source(vault),
            'complete': complete and not limited}


def adopted_account(vault, row, identity, check):
    """One store ACCOUNT from a discovered account: its PASSWORD (adopted, the confirmed Default), TOTP_SEED and NOTE
    read exactly; synced when it has a PASSWORD, its remote identity being what was read."""
    record = row['record']
    parts = account_path(row['path'])
    environment = vault.environment
    now = time.time()
    keys = identity.get('keys') or {}
    password = seed = None
    password_identity = None
    if row['has_password']:
        check()
        read = vault.read(folder(parts), 'PASSWORD')
        password = checked_value('PASSWORD', decode(read['stored']))
        password_identity = {'id': read['id'] or (keys.get('PASSWORD') or {}).get('id'), 'version': read['version']}
        read = None
    if row['has_totp']:
        check()
        read = vault.read(folder(parts), 'TOTP_SEED')
        seed = checked_value('TOTP_SEED', decode(read['stored']))
        read = None
    note, note_identity = record.get('note', ''), None
    if 'NOTE' in keys:
        import om_pm_sync
        check()
        read = vault.read(folder(parts), 'NOTE')
        note = om_pm_sync.merged_note(note, decode(read['stored']))
        note_identity = {'id': read['id'] or keys['NOTE'].get('id'), 'version': read['version']}
        read = None
    account = pms.new_account(account_id=record['id'], path=pms.checked_path(row['path']), label=record['label'],
                              service=record['service'], now=now, username=record.get('username', ''),
                              origins=record['origins'], login_url=record.get('login_url'), auth=record['auth'],
                              idp_account=record.get('idp_account'), totp_seed=seed,
                              totp_auto=record.get('totp_auto') is True, note=note)
    if password is not None:
        account['history'].append(pms.new_entry(password, source='adopted', principal=None, now=now))
        account['default'] = account['history'][0]['id']
    password = None
    record_identity = keys.get(RECORD)
    remote = {'path': account['path'],
              'password': password_identity,
              'account': {'id': record_identity.get('id'), 'version': record_identity['version']}
              if record_identity else None,
              'folder_id': identity.get('folder_id'), **({'note': note_identity} if note_identity else {})}
    marked = account['default'] is not None
    account['sync'] = {'marked': marked, 'state': 'synced' if marked else 'unmarked', 'last': None, 'remote': remote}
    pms.validate_account(account, environment)
    return account


# ---------- TOTP (pm.totp) ----------

def _kernel_max_error():
    """adjtimex(2) read-only (modes 0): the kernel's maximum clock error in microseconds."""
    import ctypes

    class Timex(ctypes.Structure):
        _fields_ = [('modes', ctypes.c_uint), ('offset', ctypes.c_long), ('freq', ctypes.c_long),
                    ('maxerror', ctypes.c_long), ('esterror', ctypes.c_long), ('status', ctypes.c_int),
                    ('constant', ctypes.c_long), ('precision', ctypes.c_long), ('tolerance', ctypes.c_long),
                    ('time_sec', ctypes.c_long), ('time_usec', ctypes.c_long), ('tick', ctypes.c_long),
                    ('ppsfreq', ctypes.c_long), ('jitter', ctypes.c_long), ('shift', ctypes.c_int),
                    ('stabil', ctypes.c_long), ('jitcnt', ctypes.c_long), ('calcnt', ctypes.c_long),
                    ('errcnt', ctypes.c_long), ('stbcnt', ctypes.c_long), ('tai', ctypes.c_int),
                    ('padding', ctypes.c_int * 11)]
    libc = ctypes.CDLL(None, use_errno=True)
    timex = Timex()
    if libc.adjtimex(ctypes.byref(timex)) < 0:
        raise OSError(ctypes.get_errno(), 'adjtimex')
    return timex.maxerror


def clock_synchronized(flag=None, max_error=None) -> bool:
    """Whether the system clock is synchronized: systemd-timesyncd's flag file, or what timedatectl reports as
    NTPSynchronized (the kernel's maximum error below 16 s; timedatectl itself needs D-Bus, which the broker's
    unit hides). Anything that cannot be read counts as not synchronized."""
    try:
        if (flag or TIMESYNC_FLAG).exists():
            return True
    except OSError:
        pass
    try:
        error = (max_error or _kernel_max_error)()
    except (OSError, AttributeError, ValueError, TypeError):
        return False
    return type(error) is int and 0 <= error < MAX_CLOCK_ERROR_US


def _wall():
    return time.time()


def _wait(seconds):
    time.sleep(seconds)


def totp_code(seed, *, clock=None, sleep=None):
    """(code, seconds it stays valid) for an RFC 6238 seed: six digits, 30 seconds, SHA-1 (python-pyotp). A code
    about to expire is never handed out: within TOTP_MIN_VALID of the period's end, the next period's code is
    computed once it begins."""
    try:
        import pyotp
    except ImportError:
        raise s.Coded('unavailable', 'python-pyotp is not installed.') from None
    clock, sleep = clock or _wall, sleep or _wait
    code = None
    try:
        totp = pyotp.TOTP(seed)
        now = clock()
        left = totp.interval - now % totp.interval
        if left < TOTP_MIN_VALID:
            sleep(left + 0.25)
            now = clock()
            left = totp.interval - now % totp.interval
        # An aware time: pyotp then counts periods from UTC, whatever the local time zone does.
        code = totp.at(datetime.datetime.fromtimestamp(int(now), datetime.timezone.utc))
    except Exception:
        code = None                      # the library's error may name the seed: refused below, outside this except
    seed = totp = None
    if not isinstance(code, str) or not code.isdigit():
        raise s.Coded('malformed', 'The stored TOTP seed could not be used.')
    return code, int(left)


def read_record(vault, parts):
    """(record, version) of an account's ACCOUNT."""
    try:
        read = vault.read(folder(parts), RECORD)
    except s.VaultStatus as e:
        if e.status == 404:
            raise s.Coded('absent', 'No such account.') from None
        raise
    return parsed_record(read['stored'], vault.environment), read['version']


def read_field(vault, parts, field, record=None):
    """One field's exact value."""
    if field in ('USERNAME', 'ACCOUNT'):
        record = record or read_record(vault, parts)[0]
        if field == 'ACCOUNT':
            return canonical(record)
        if 'username' not in record:
            raise s.Coded('absent', 'This account has no username.')
        return record['username']
    try:
        read = vault.read(folder(parts), field)
    except s.VaultStatus as e:
        if e.status == 404:
            raise s.Coded('absent', 'This account has no such field.') from None
        raise
    value = decode(read['stored'])
    try:
        return checked_value(field, value)
    except s.Coded:
        value = None
    raise s.Coded('malformed', 'The stored value is outside its limits.')


# ---------- writes ----------

def checked_write(request):
    action = request.get('action')
    if action not in WRITE_FIELDS:
        raise s.Coded('refused', 'Unknown write action.')
    required, optional = WRITE_FIELDS[action]
    keys = set(request)
    if not WRITE_BASE | required <= keys or keys - WRITE_BASE - required - optional:
        raise s.Coded('refused', 'Unexpected request field.')
    if 'expected_version' in request and (type(request['expected_version']) is not int
                                          or not 0 <= request['expected_version'] < 2 ** 31):
        raise s.Coded('refused', 'expected_version is a whole number; 0 means the key must not exist.')
    if 'acknowledge_unknown' in request and request['acknowledge_unknown'] is not True:
        raise s.Coded('refused', 'acknowledge_unknown is true when given.')
    return action


def account_state(vault, parts):
    """The account folder as it is now: {id, keys {key: version}, foreign [keys], subfolders}, or None."""
    try:
        children = vault.folders(folder(parts[:-1]), False)
    except s.VaultStatus as e:
        if e.status == 404:
            return None
        raise
    match = [f for f in children if f['name'] == parts[-1]]
    if not match:
        return None
    if len(match) > 1:
        raise s.Coded('unavailable', 'Inconsistent folder listing.')
    keys, foreign = {}, []
    for item in vault.keys(folder(parts), False):
        if item['path'] != folder(parts):
            continue
        if item['key'] in KEYS and item['type'] in SHARED:
            keys[item['key']] = item['version']
        else:
            foreign.append(item['key'])
    return {'id': match[0]['id'], 'keys': keys, 'foreign': foreign,
            'subfolders': bool(vault.folders(folder(parts), False))}


def failed(journal, entry, error, multi):
    """Record why a sent step stopped: unknown when it may have applied; interrupted when an earlier step of the
    same operation did; refused when nothing changed."""
    status = 'unknown' if error.code == 'unknown_outcome' else 'interrupted' if multi else 'refused'
    journal.update(entry, status=status, code=error.code)


def put(vault, journal, entry, parts, key, stored, before, multi=False):
    """Create (before is None) or update one key, then read it back privately.

    Returns (version, concurrent_change). A refusal, an unknown outcome or a readback that differs is recorded
    in entry and raised."""
    journal.update(entry, step=('create:' if before is None else 'update:') + key, version_before=before or 0)
    try:
        if before is None:
            vault.create(folder(parts), key, stored)
        else:
            vault.update(folder(parts), key, stored)
    except s.Coded as e:
        code = 'conflict' if before is None and isinstance(e, s.VaultStatus) and e.status in (400, 409) else e.code
        failed(journal, entry, s.Coded(code), multi)
        raise s.Coded(code) from None
    try:
        after = vault.read(folder(parts), key)
    except s.Refusal:
        # Answered as applied, but not verifiable now: an unknown outcome.
        failed(journal, entry, s.Coded('unknown_outcome'), multi)
        raise s.Coded('unknown_outcome') from None
    if not hmac.compare_digest(after['stored'].encode('utf-8'), stored.encode('utf-8')):
        journal.update(entry, status='mismatch', code='readback_mismatch', version_after=after['version'])
        raise s.Coded('readback_mismatch')
    concurrent = after['version'] != (before or 0) + 1
    journal.update(entry, version_after=after['version'], concurrent_change=concurrent)
    return after['version'], concurrent


def listed(vault, parts, key):
    """(version, id) of one key in an account folder, from a listing without values; None when it is not there."""
    match = [item for item in vault.keys(folder(parts), False) if item['path'] == folder(parts) and item['key'] == key]
    return (match[0]['version'], match[0]['id']) if len(match) == 1 else None


def remove_key(vault, journal, entry, parts, key, multi=False, copied=None):
    """Delete one key, then confirm it is gone. copied is the (version, id) a move copied: the key is listed again
    first, and a different version or id (or none) stops the move as a conflict with the key left in place. Without
    compare-and-swap, a change between that listing and the delete is still lost."""
    journal.update(entry, step='delete:' + key)
    if copied is not None:
        try:
            now = listed(vault, parts, key)
        except s.Refusal as e:
            failed(journal, entry, e if isinstance(e, s.Coded) else s.Coded('unavailable'), multi)
            raise
        if now is None or now[0] != copied[0] or (now[1] and copied[1] and now[1] != copied[1]):
            failed(journal, entry, s.Coded('conflict'), multi)
            raise s.Coded('conflict', 'The account changed while it was moved; OS kept the changed key and stopped.')
    try:
        vault.delete(folder(parts), key)
    except s.Coded as e:
        failed(journal, entry, e, multi)
        raise
    try:
        vault.read(folder(parts), key)
    except s.VaultStatus as e:
        if e.status == 404:
            return
        failed(journal, entry, s.Coded('unknown_outcome'), multi)
        raise s.Coded('unknown_outcome') from None
    except s.Refusal:
        failed(journal, entry, s.Coded('unknown_outcome'), multi)
        raise s.Coded('unknown_outcome') from None
    journal.update(entry, status='mismatch', code='readback_mismatch')
    raise s.Coded('readback_mismatch')


def write(request, project_id, environment, open_vault, check):
    """pm.write: validated, serialized, checked against the journal and the stored version, then verified."""
    action = checked_write(request)
    parts = account_path(request['account'])
    target = shown(parts)
    expected = request.get('expected_version')
    # Everything the caller sent is validated before the lock, the journal or the network.
    destination = stored = record = None
    if action in ('set', 'remove_field') and request['field'] not in SECRET_KEYS:
        raise s.Coded('refused', 'Only PASSWORD and TOTP_SEED are written as values; usernames are ACCOUNT metadata.')
    if action == 'set':
        stored = encode(checked_value(request['field'], value_from_b64(request['value_b64'])))
    elif action == 'add_account':
        record = new_record(request['record'], parts, environment)
    elif action == 'move_account':
        destination = account_path(request['to'])
        if destination == parts:
            raise s.Coded('refused', 'The destination is the account itself.')
    elif action == 'meta' and (not isinstance(request['changes'], dict) or not request['changes']
                               or set(request['changes']) - EDITABLE):
        raise s.Coded('refused', 'Unknown or empty ACCOUNT change.')
    if expected is not None and action not in ('set', 'meta', 'remove_field'):
        raise s.Coded('refused', 'expected_version applies to one field.')
    field = request['field'] if action in ('set', 'remove_field') else RECORD if action == 'meta' else None
    accounts = [target] + ([shown(destination)] if destination else [])
    with write_lock():
        journal = Journal(project_id, environment)
        blockers = journal.blocking(accounts, field)
        if blockers and request.get('acknowledge_unknown') is not True:
            raise s.Coded('unresolved_unknown')
        vault = open_vault()
        state = account_state(vault, parts)
        check()
        if action == 'add_account':
            result, entry = add_account(vault, journal, parts, state, record)
        elif state is None:
            raise s.Coded('absent', 'No such account folder.')
        elif action == 'set':
            if RECORD not in state['keys']:
                raise s.Coded('absent', 'The folder has no ACCOUNT record; add the account first.')
            before = state['keys'].get(field)
            if expected is not None and (before or 0) != expected:
                raise s.Coded('conflict')
            entry = journal.start('set', accounts, field)
            version, concurrent = put(vault, journal, entry, parts, field, stored, before)
            result = {'field': field, 'version': version, 'concurrent_change': concurrent}
        elif action == 'meta':
            current, before = read_record(vault, parts)
            if expected is not None and before != expected:
                raise s.Coded('conflict')
            changed = changed_record(current, request['changes'], environment)
            entry = None
            result = {'field': RECORD, 'version': before, 'concurrent_change': False, 'changed': changed != current}
            if changed != current:
                entry = journal.start('meta', accounts, RECORD)
                version, concurrent = put(vault, journal, entry, parts, RECORD, encode(canonical(changed)), before)
                result.update(version=version, concurrent_change=concurrent)
        elif action == 'remove_field':
            before = state['keys'].get(field)
            if before is None:
                raise s.Coded('absent', 'The account has no such field.')
            if expected is not None and before != expected:
                raise s.Coded('conflict')
            entry = journal.start('remove_field', accounts, field, version_before=before)
            remove_key(vault, journal, entry, parts, field)
            result = {'field': field, 'removed': True}
        elif action == 'remove_account':
            result, entry = remove_account(vault, journal, parts, state)
        else:
            result, entry = move_account(vault, journal, parts, state, destination)
        if entry is not None:
            journal.update(entry, status='applied', step=None)
        if blockers:
            for blocker in blockers:
                blocker.update(status='acknowledged', acknowledged_by=entry['id'] if entry else 'unchanged')
            journal.save()
    return {'action': action, 'account': target, 'verified': True, 'values_emitted': False, **result}


def add_account(vault, journal, parts, state, record):
    """The folder, then its ACCOUNT record; a folder left without a record blocks the path until acknowledged."""
    if state is not None:
        raise s.Coded('exists')
    entry = journal.start('add_account', [shown(parts)], None)
    journal.update(entry, step='folder')
    try:
        vault.mkdir(parts)
    except s.Coded as e:
        code = 'exists' if isinstance(e, s.VaultStatus) and e.status in (400, 409) else e.code
        failed(journal, entry, s.Coded(code), False)
        raise s.Coded(code) from None
    if account_state(vault, parts) is None:
        failed(journal, entry, s.Coded('unknown_outcome'), True)
        raise s.Coded('unknown_outcome')
    version, concurrent = put(vault, journal, entry, parts, RECORD, encode(canonical(record)), None, multi=True)
    return {'id': record['id'], 'field': RECORD, 'version': version, 'concurrent_change': concurrent}, entry


def removable(state):
    if state['foreign'] or state['subfolders']:
        raise s.Coded('foreign_keys')


def remove_account(vault, journal, parts, state):
    """Secret values first, then the record, then the empty folder; each deletion confirmed."""
    removable(state)
    entry = journal.start('remove_account', [shown(parts)], None)
    removed = []
    for key in ('PASSWORD', 'TOTP_SEED', RECORD):
        if key in state['keys']:
            remove_key(vault, journal, entry, parts, key, multi=bool(removed))
            removed.append(key)
    remove_folder(vault, journal, entry, parts, state['id'], multi=bool(removed))
    return {'removed': removed, 'folder_removed': True}, entry


def remove_folder(vault, journal, entry, parts, folder_id, multi):
    journal.update(entry, step='folder')
    try:
        vault.rmdir(folder_id, parts)
    except s.Coded as e:
        failed(journal, entry, e, multi)
        raise
    if account_state(vault, parts) is not None:
        failed(journal, entry, s.Coded('unknown_outcome'), multi)
        raise s.Coded('unknown_outcome')


def move_account(vault, journal, parts, state, destination):
    """Copy every CE key to the new folder and verify each, then delete the old keys and folder. The vault has
    no move a machine identity may use; an interruption leaves both paths blocked until acknowledged."""
    removable(state)
    if RECORD not in state['keys']:
        raise s.Coded('absent', 'The folder has no ACCOUNT record.')
    there = account_state(vault, destination)
    if there is not None and (there['keys'] or there['foreign'] or there['subfolders']):
        raise s.Coded('exists')
    entry = journal.start('move_account', [shown(parts), shown(destination)], None)
    if there is None:
        journal.update(entry, step='folder')
        try:
            vault.mkdir(destination)
        except s.Coded as e:
            failed(journal, entry, e, False)
            raise
    copied = {}
    for key in (RECORD, 'PASSWORD', 'TOTP_SEED'):
        if key in state['keys']:
            journal.update(entry, step='read:' + key)
            try:
                read = vault.read(folder(parts), key)
            except s.Refusal as e:
                failed(journal, entry, e if isinstance(e, s.Coded) else s.Coded('unavailable'), True)
                raise
            put(vault, journal, entry, destination, key, read['stored'], None, multi=True)
            copied[key] = (read['version'], read['id'])
            read = None
    # Each source key is deleted only while it is still the version that was copied (PM-6).
    for key in ('PASSWORD', 'TOTP_SEED', RECORD):
        if key in copied:
            remove_key(vault, journal, entry, parts, key, multi=True, copied=copied[key])
    remove_folder(vault, journal, entry, parts, state['id'], multi=True)
    return {'to': shown(destination), 'copied': list(copied)}, entry

