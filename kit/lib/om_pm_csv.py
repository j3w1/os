"""The Password Manager's CSV import engine (R3, OD8): an Edge-style export read exactly, grouped into accounts and
planned against one partition's accounts. Pure: no IO, no store, no network. The broker applies a plan in one store
write (om_pm_store), all or nothing, and never syncs what it imports.

parse(data) reads the file: RFC 4180 records of `name,url,username,password[,note]`, with or without that header
(Chrome's export reads the same). A malformed record is refused alone, by its row number and a fixed reason; the
whole file is refused (ImportRefused) when it is too large, not UTF-8, or holds no valid row.

plan(parsed, accounts, ...) groups the rows into accounts and says what the import adds: new accounts, new history
entries and note text on existing ones, the counts the preview shows, and the refused rows. An existing account's
Default, label, path and sync never change. Planning the same file against the result of its own plan changes
nothing.

Exact values: nothing is trimmed, Unicode-normalized or case-folded, and no escaping is read beyond RFC 4180's
quotes. No value, note or other field text ever appears in an exception, a refusal or a count: a refused row is a
row number and a fixed word.
"""
from __future__ import annotations

import hmac
import re
import unicodedata
import urllib.parse

import om_pm_api as api

#: The columns, in order. A header names them exactly, ASCII case-insensitively; `note` may be missing.
COLUMNS = ('name', 'url', 'username', 'password', 'note')
UTF8_BOM = b'\xef\xbb\xbf'
#: The byte-order marks of UTF-32 and UTF-16 (UTF-32 LE first: it begins with UTF-16 LE's mark).
FOREIGN_BOMS = (b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff', b'\xff\xfe', b'\xfe\xff')
#: The store's limits on account text, in UTF-8 bytes. A label or service is 1..MAX_LABEL bytes without control
#: characters or lone surrogates (Cc, Cs); a username and the site text may be empty.
MAX_LABEL = 1024
MAX_USERNAME = 1024
MAX_SITE = 4096
#: What separates note text an import appends from the note before it: a blank line.
NOTE_SEPARATOR = '\n\n'

#: Why one row is refused: fixed words, never the row's content.
ROW_REASONS = (
    'bad_quoting',         # an unterminated quote, text after a closing quote, a quote or CR in an unquoted field
    'field_count',         # without a header, not 4 or 5 fields; with one, not the header's count
    'invalid_utf8',
    'nul',
    'no_site',             # an empty url: grouping by site would merge unrelated rows
    'url_credentials',     # user:password@ in the url, which would be kept as nonsecret site text
    'ambiguous_account',   # more than one existing account has this site and username; never guessed
    'password_too_long', 'username_too_long', 'site_too_long', 'note_too_long',
    'history_full',        # the account would hold more than om_pm_api.MAX_HISTORY entries
    'too_many_accounts',   # the partition would hold more than om_pm_api.MAX_ACCOUNTS accounts
)
#: Why a whole file is refused (ImportRefused.code).
FILE_REASONS = ('too_large', 'not_utf8', 'no_valid_row')
SITE_KINDS = ('https', 'private_http', 'public_http', 'non_web', 'invalid')
COUNT_KEYS = ('records', 'rows_valid', 'rows_refused', 'accounts_new', 'accounts_updated', 'entries_new',
              'duplicates_skipped', 'notes_added', 'provisional_defaults', 'sites')
SOURCE = 'import'

UNQUOTED = re.compile(rb'[^,\r\n"]*')


class ImportRefused(ValueError):
    """The whole file is refused; .code is one of FILE_REASONS. It never carries file content."""

    def __init__(self, code):
        if code not in FILE_REASONS:
            raise ValueError('Unknown import refusal.')
        super().__init__('Import refused: ' + code + '.')
        self.code = code


def appended(note, text) -> str:
    """The note after an import appends text to it: after a blank line, or text alone when the note is empty. The
    store builds the note exactly this way, so the plan's size check holds for what it writes."""
    return note + NOTE_SEPARATOR + text if note else text


def _utf8_size(text) -> int:
    return len(text.encode('utf-8'))


# ---------- parse: RFC 4180 ----------

def _next_line(data, at) -> int:
    """Where parsing resumes after a malformed record: just past the first LF at or after `at`."""
    end = data.find(b'\n', at)
    return len(data) if end < 0 else end + 1


def _records(data):
    """Yields (row, fields, error) in file order: fields are the raw bytes of each field, None when error names why
    the record is malformed. Records end at CRLF or LF outside quotes. A blank line takes a row number (a spreadsheet
    shows it as a row) and yields no record. A generator, so parse() can stop at its record bound before the rest of
    the file is split."""
    i, n, row = 0, len(data), 0
    while i < n:
        row += 1
        if data.startswith(b'\n', i):
            i += 1
            continue
        if data.startswith(b'\r\n', i):
            i += 2
            continue
        fields, error = [], None
        while True:
            if data.startswith(b'"', i):
                opening, j, parts, closed = i, i + 1, [], False
                while True:
                    q = data.find(b'"', j)
                    if q < 0:
                        break
                    parts.append(data[j:q])
                    if data.startswith(b'""', q):
                        parts.append(b'"')
                        j = q + 2
                        continue
                    j, closed = q + 1, True
                    break
                if not closed:
                    # Unterminated: the record is refused up to the end of the line its quote opened on, so one bad
                    # quote does not swallow the rest of the file.
                    error, i = 'bad_quoting', _next_line(data, opening)
                    break
                fields.append(b''.join(parts))
                i = j
            else:
                j = UNQUOTED.match(data, i).end()
                fields.append(data[i:j])
                i = j
            if i >= n:
                break
            if data.startswith(b',', i):
                i += 1
                continue
            if data.startswith(b'\r\n', i):
                i += 2
                break
            if data.startswith(b'\n', i):
                i += 1
                break
            # A quote inside an unquoted field, a CR without its LF, or text after a closing quote.
            error, i = 'bad_quoting', _next_line(data, i)
            break
        yield row, None if error else fields, error


def _decoded(fields):
    """(texts, None), or (None, reason) when a field is not UTF-8 or holds NUL. The bytes never leave here."""
    texts = []
    for raw in fields:
        try:
            texts.append(raw.decode('utf-8'))
        except UnicodeDecodeError:       # it holds the bytes: nothing is raised from here
            return None, 'invalid_utf8'
    if any('\x00' in text for text in texts):
        return None, 'nul'
    return texts, None


def _valid_utf8(data) -> bool:
    try:
        data.decode('utf-8')
    except UnicodeDecodeError:
        return False
    return True


def _is_header(texts) -> bool:
    return (len(texts) in (4, 5)
            and all(text.isascii() and text.lower() == column for text, column in zip(texts, COLUMNS)))


def parse(data) -> dict:
    """{reading: header | no_header, rows: [{row, name, url, username, password, note}], refused: [{row, reason}],
    records: n}. Row numbers count CSV records from 1, the header included, as a spreadsheet shows them; `records`
    counts the data records, valid and refused. Raises ImportRefused: too_large (over om_pm_api.MAX_CSV bytes or
    om_pm_api.MAX_CSV_RECORDS records),
    not_utf8 (a UTF-16 or UTF-32 file, or one in which no data record is UTF-8) or no_valid_row."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError('parse() reads the file as bytes.')
    data = bytes(data)
    if len(data) > api.MAX_CSV:
        raise ImportRefused('too_large')
    # UTF-16 and UTF-32, with a byte-order mark or without one (then at least a quarter of the bytes are NUL).
    if data.startswith(FOREIGN_BOMS) or (data and data.count(0) * 4 >= len(data)):
        raise ImportRefused('not_utf8')
    if data.startswith(UTF8_BOM):
        data = data[len(UTF8_BOM):]
    records = []
    for row, fields, error in _records(data):
        texts = None
        if error is None:
            texts, error = _decoded(fields)
        records.append((row, texts, error))
        if len(records) > api.MAX_CSV_RECORDS:
            # Many tiny records would take more memory than the broker has, whatever the byte size.
            raise ImportRefused('too_large')
    reading, widths = 'no_header', (4, 5)
    if records and records[0][1] is not None and _is_header(records[0][1]):
        reading, widths = 'header', (len(records[0][1]),)
        records = records[1:]
    # Another encoding: invalid UTF-8 and not one data record that decodes.
    if not _valid_utf8(data) and not any(error in (None, 'nul') for _, _, error in records):
        raise ImportRefused('not_utf8')
    rows, refused = [], []
    for row, texts, error in records:
        if error is None and len(texts) not in widths:
            error = 'field_count'
        if error is not None:
            refused.append({'row': row, 'reason': error})
            continue
        rows.append({'row': row, 'name': texts[0], 'url': texts[1], 'username': texts[2], 'password': texts[3],
                     'note': texts[4] if len(texts) == 5 else ''})
    if not rows:
        raise ImportRefused('no_valid_row')
    return {'reading': reading, 'rows': rows, 'refused': refused, 'records': len(records)}


# ---------- plan: grouping and accounts ----------

def _has_credentials(url) -> bool:
    """Whether the url's authority holds user:password@. Android entries (android://HASH@package/) hold no password
    there and are kept."""
    if '://' not in url:
        return False
    authority = re.split(r'[/?#]', url.partition('://')[2], maxsplit=1)[0]
    userinfo, at, _ = authority.rpartition('@')
    return bool(at) and ':' in userinfo


def _row_refusal(row):
    """The first reason a row cannot be imported, judged on the row alone; None when it can."""
    url = row['url']
    if not url:
        return 'no_site'
    if _has_credentials(url):
        return 'url_credentials'
    if _utf8_size(row['password']) > api.MAX_PASSWORD:
        return 'password_too_long'
    if _utf8_size(row['username']) > MAX_USERNAME:
        return 'username_too_long'
    if _utf8_size(url) > MAX_SITE:
        return 'site_too_long'
    if _utf8_size(row['note']) > api.MAX_NOTE:
        return 'note_too_long'
    return None


def _text_ok(text) -> bool:
    """A label or service the store accepts."""
    return (isinstance(text, str) and 0 < _utf8_size(text) <= MAX_LABEL
            and not any(unicodedata.category(c) in ('Cc', 'Cs') for c in text))


def _host(site, url):
    if site['origin']:
        return api.origin_host(site['origin'])
    try:
        return urllib.parse.urlsplit(url).hostname
    except ValueError:
        return None


def _same(a, b) -> bool:
    """Exact equality of two values, compared privately."""
    return hmac.compare_digest(a.encode('utf-8'), b.encode('utf-8'))


class _Target:
    """One account an import adds to: an existing one, or a new one this plan creates."""

    def __init__(self, existing=None, row=None, site=None):
        self.existing, self.row, self.site = existing, row, site
        self.values = [entry['value'] for entry in existing['history']] if existing else []
        self.note = (existing.get('note') or '') if existing else ''
        self.entries, self.notes, self.path = [], [], None

    def holds(self, value) -> bool:
        return any(_same(held, value) for held in self.values)


def plan(parsed, accounts, *, partition, now, principal, new_id, new_entry_id) -> dict:
    """What importing `parsed` into a partition whose accounts are `accounts` ({id: ACCOUNT}) adds, as
    {counts, refused, creates: [ACCOUNT], updates: [{account, add_entries, append_note, default,
    default_confirmed}]}.

    Rows group by site key (the fill origin of `url`, else its exact text) and exact username. An existing account
    with that origin among its origins or that site text, and that username, gains the passwords and note text it
    lacks; otherwise a new account is created at om_pm_api.suggested_path. A new account's Default is its only
    password, or the first in file order flagged default_confirmed false (OD8); an existing account that had no
    Default gets one the same way (`default`), and every other keeps its own (`default` None). Notes are appended
    with appended(). `now` is the timestamp text the store records; new_id() gives an account id and
    new_entry_id() an entry id, called in file order. Raises ImportRefused('no_valid_row') when no row remains."""
    if partition not in ('prod', 'dev'):
        raise ValueError('Unknown partition.')
    refused = list(parsed['refused'])
    taken = {account['path'] for account in accounts.values()}
    index = {}                           # (site key, username) -> the existing accounts it matches
    for account in accounts.values():
        for origin in account.get('origins') or ():
            index.setdefault((('origin', origin), account.get('username')), {})[account['id']] = account
        index.setdefault((('text', account.get('site')), account.get('username')), {})[account['id']] = account
    groups, by_account, created, sites = {}, {}, [], {}
    duplicates = 0
    for row in parsed['rows']:
        reason = _row_refusal(row)
        site = key = target = None
        if reason is None:
            site = api.site_of(row['url'], partition)
            key = (('origin', site['origin']) if site['origin'] else ('text', row['url']), row['username'])
            target = groups.get(key)
            if target is None:
                matches = {**index.get(key, {}), **index.get((('text', row['url']), row['username']), {})}
                matches = list(matches.values())
                if len(matches) > 1:
                    target = groups[key] = 'ambiguous'
                elif matches:
                    target = by_account.get(matches[0]['id']) or _Target(existing=matches[0])
                elif len(accounts) + len(created) >= api.MAX_ACCOUNTS:
                    reason = 'too_many_accounts'
                else:
                    target = _Target(row=row, site=site)
            if target == 'ambiguous':
                reason = 'ambiguous_account'
        new_value = new_note = None
        if reason is None:
            if row['password'] and not target.holds(row['password']):
                new_value = row['password']
                if len(target.values) >= api.MAX_HISTORY:
                    reason = 'history_full'
            if reason is None and row['note'] and row['note'] not in target.note:
                new_note = appended(target.note, row['note'])
                if _utf8_size(new_note) > api.MAX_NOTE:
                    reason = 'note_too_long'
        if reason is not None:
            refused.append({'row': row['row'], 'reason': reason})
            continue
        sites.setdefault(key[0], site['kind'])
        fresh = key not in groups
        if fresh:
            groups[key] = target
            if target.existing is not None:
                by_account[target.existing['id']] = target
            elif target.row is row:
                created.append(target)
                target.path = api.suggested_path(site, row['username'], taken, name=row['name'])
                taken.add(target.path)
        if new_value is not None:
            target.values.append(new_value)
            target.entries.append({'id': new_entry_id(), 'value': new_value, 'added_at': now,
                                   'added_by': {'source': SOURCE, 'principal': principal}, 'last_login': None})
        if new_note is not None:
            target.note = new_note
            target.notes.append(row['note'])
        if new_value is None and new_note is None and not (fresh and target.row is row):
            duplicates += 1
    refused.sort(key=lambda item: item['row'])
    records = parsed['records']
    if records - len(refused) <= 0:
        raise ImportRefused('no_valid_row')
    creates = [_new_account(target, now, new_id) for target in created]
    updates = []
    for target in by_account.values():
        if not target.entries and not target.notes:
            continue
        first = not target.existing.get('history') and target.existing.get('default') is None and target.entries
        updates.append({'account': target.existing['id'], 'add_entries': target.entries,
                        'append_note': NOTE_SEPARATOR.join(target.notes) if target.notes else None,
                        'default': target.entries[0]['id'] if first else None,
                        'default_confirmed': len(target.entries) == 1 if first else None})
    counts = {
        'records': records,
        'rows_valid': records - len(refused),
        'rows_refused': len(refused),
        'accounts_new': len(creates),
        'accounts_updated': len(updates),
        'entries_new': sum(len(t.entries) for t in created) + sum(len(u['add_entries']) for u in updates),
        'duplicates_skipped': duplicates,
        'notes_added': sum(len(t.notes) for t in created) + sum(len(t.notes) for t in by_account.values()),
        'provisional_defaults': (sum(1 for a in creates if a['default_confirmed'] is False)
                                 + sum(1 for u in updates if u['default_confirmed'] is False)),
        'sites': {kind: sum(1 for k in sites.values() if k == kind) for kind in SITE_KINDS},
    }
    return {'counts': counts, 'refused': refused, 'creates': creates, 'updates': updates}


def _new_account(target, now, new_id) -> dict:
    """The ACCOUNT a new group becomes (contract section 2), unmarked and with the first row's site."""
    row, site = target.row, target.site
    host = _host(site, row['url'])
    service_segment = target.path.split('/')[2]
    label = next(text for text in (row['name'], host, row['url'], service_segment) if _text_ok(text))
    service = host if _text_ok(host) else label
    entries = target.entries
    return {
        'id': new_id(), 'path': target.path, 'label': label, 'service': service, 'username': row['username'],
        'site': row['url'], 'origins': [site['origin']] if site['origin'] else [], 'login_url': None,
        'auth': 'password', 'idp_account': None, 'totp': {'seed': None, 'auto': False}, 'note': target.note,
        'history': entries, 'default': entries[0]['id'] if entries else None,
        'default_confirmed': len(entries) <= 1,
        'sync': {'marked': False, 'state': 'unmarked', 'last': None, 'remote': None},
        'cert_exceptions': [], 'created_at': now, 'updated_at': now, 'revision': 1, 'last_use': None,
    }
