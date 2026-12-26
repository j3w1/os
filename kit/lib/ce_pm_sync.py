"""The Password Manager's sync engine (R6, R7, OD9): one marked account mirrored to Infisical, or its mirror removed.

The local store is the record (OD1). Sync writes up to four keys in the account's folder of the `password-manager`
project: PASSWORD, the account's Default; ACCOUNT, the schema-2 record of ce_pm_api.SYNCED_ACCOUNT_FIELDS; NOTE, the
note while it has one (#1252); and TOTP_SEED, only while the account's own seed switch (sync.seed) is on. Never the
history, certificate exceptions or audit. Every other key in that folder, a TOTP_SEED sync did not write while the
switch is off included, is foreign: never written, left in place and reported by name. Only the calls of
ce_password_manager.Vault are made, with its exact-value encoding.

reconcile() reads before it writes, every time. It compares privately, writes only what differs and verifies every
write by private readback, so after an unknown outcome the next call reconciles instead of replaying. A PASSWORD
value Infisical holds that the history lacks (edited in Infisical's web UI) goes to persist_history() before
anything overwrites or deletes it. A NOTE edited there is merged into the local note through persist_note() first
(merged_note). A TOTP_SEED changed there is left as it is and reported, and never stops the other keys: with the
switch on the outcome is conflict until both agree; turning the switch or sync off goes through. Nothing here logs, and no value is ever part of a result or an exception.

The recorded identity (`remote`, kept by the store as the account's sync.remote) says what sync wrote:
{path, password, account, folder_id}, and note and totp_seed while sync holds those keys. A key's identity is {id, version} of the object sync last wrote and verified,
{id: None, version: None} when sync may have written it (an unknown outcome or a write that a concurrent change
overtook), or None when sync holds no object under that name. A PASSWORD whose id and version are the recorded ones
is sync's own write, so it is never re-persisted, even after its entry left the history (a removed Default stays
removed).

sync saves that identity through save() before it makes the folder or a key, the key as {id: None, version: None}, with
what it wrote so far. So a first sync whose broker died has recorded its path and every
key it may have written (#1330), and sync off or the next sync, also after a move, cleans up there. A folder whose
ACCOUNT holds another account's id is never sync's, whatever is recorded.

A NOTE or TOTP_SEED is also sync's own while account.sync.sent holds its sha256: sync adds that through save() before
it sends the value and drops it once a call finished. So a write whose answer was lost, or that a move or a dead broker
left unconfirmed, is not taken for an edit made in Infisical.
"""
from __future__ import annotations

import hashlib
import hmac
import json

import ce_password_manager as pm
import ce_pm_api as api
import ce_pm_csv
import ce_secrets as s

#: The keys sync manages in an account folder, in the order it deletes them: ACCOUNT last, because it tells whose
#: folder it is. EXTRA are the ones an account may not have; results and the recorded identity name them only then.
MANAGED = ('PASSWORD', 'NOTE', 'TOTP_SEED', 'ACCOUNT')
EXTRA = ('NOTE', 'TOTP_SEED')
RECORD_SCHEMA = 2
TARGETS = ('present', 'absent')
#: A key sync may have written without learning its identity.
MAYBE = {'id': None, 'version': None}


class _Stop(Exception):
    """Ends one reconcile with its one outcome."""

    def __init__(self, outcome):
        super().__init__(outcome)
        self.outcome = outcome


def synced_record(account) -> dict:
    """The schema-2 ACCOUNT record sync writes: exactly ce_pm_api.SYNCED_ACCOUNT_FIELDS, every field present."""
    return {'schema_version': RECORD_SCHEMA, 'id': account['id'], 'label': account['label'],
            'service': account['service'], 'username': account.get('username') or '',
            'origins': list(account.get('origins') or ()), 'login_url': account.get('login_url'),
            'auth': account['auth']}


def default_value(account):
    """The exact value of the account's Default, or None when it has none."""
    default = account.get('default')
    if default is None:
        return None
    for entry in account.get('history') or ():
        if entry.get('id') == default:
            return entry['value']
    raise ValueError('The account names a Default that is not in its history.')


def merged_note(local, found) -> str:
    """The local note with a note Infisical held: the longer one when it contains the other, else both, the local
    one first, joined as an import joins them. No text of either is ever dropped."""
    if found in local:
        return local
    return found if local in found else ce_pm_csv.appended(local, found)


def _digest(value) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _same(a, b) -> bool:
    return hmac.compare_digest(a.encode('utf-8'), b.encode('utf-8'))


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _parsed(text):
    """The JSON object a stored ACCOUNT holds, or None."""
    record = None
    try:
        record = json.loads(text, object_pairs_hook=s.no_duplicates)
    except (ValueError, TypeError):
        record = None                    # a JSONDecodeError holds the text as .doc: nothing is raised from here
    return record if isinstance(record, dict) else None


def _record_changes(before, desired) -> list:
    """Which synced fields differ between a stored ACCOUNT text (None: no record) and the desired record. `record`
    names a record that is missing, is not a JSON object, or holds fields sync does not write."""
    record = None if before is None else _parsed(before)
    if record is None:
        return ['record']
    fields = [f for f in api.SYNCED_ACCOUNT_FIELDS if f not in record or _json(record[f]) != _json(desired[f])]
    if set(record) - set(api.SYNCED_ACCOUNT_FIELDS):
        fields.append('record')
    return fields


def _failure(error) -> str:
    """The outcome of a failed read or a write that was not applied: 429 rate_limited, another 4xx refused, anything
    else (5xx, no answer, nothing sent, an answer that does not fit) unavailable."""
    if isinstance(error, s.VaultStatus):
        if error.status == 429:
            return 'rate_limited'
        if 400 <= error.status < 500:
            return 'refused'
    return 'unavailable'


def _parts(path):
    try:
        return pm.account_path(path)
    except s.Refusal:
        raise ValueError('An account path is /CATEGORY/SERVICE/ACCOUNT/.') from None


class _Sync:
    def __init__(self, vault, account, remote, persist_history, check, persist_note, save):
        self.vault, self.account, self.remote = vault, account, remote
        self.persist_history, self.check, self.persist_note = persist_history, check, persist_note
        self.save = save
        #: {note|totp_seed: [sha256 of a value sync sent and has not confirmed]}, and those read back in this call.
        self.sent, self.seen = (account.get('sync') or {}).get('sent') or {}, set()
        #: Whether TOTP_SEED is sync's here: the account's switch is on, or sync wrote one, recorded or unconfirmed.
        self.seed_on = (account.get('sync') or {}).get('seed') is True
        self.managed = tuple(k for k in MANAGED if k != 'TOTP_SEED' or self.seed_on or (remote or {}).get('totp_seed')
                             or 'totp_seed' in self.sent)
        self.merged = []
        self.seed_left = False
        self.history = [entry['value'] for entry in account.get('history') or ()]
        self.wrote = False               # a write was answered as applied, or may have been
        self.history_added = []
        self.foreign = set()
        self.before = {key: None for key in self.managed}
        self.after = {key: None for key in self.managed}
        self.changed = {'password': False, 'fields': []}
        self.result_remote = remote
        self.path = self.folder_id = None        # where present() writes, unless a move's old path stays recorded

    # ---------- reads ----------

    def observe(self, parts, verifying=False):
        """The account folder as it is: None when there is none, else {id, keys: {key: {id, version}}, foreign:
        [names]} (foreign holds every other key and each subfolder as NAME/)."""
        where = pm.folder(parts)
        try:
            try:
                children = self.vault.folders(pm.folder(parts[:-1]), False)
            except s.VaultStatus as e:
                if e.status != 404:
                    raise
                children = []
            match = [f for f in children if f['name'] == parts[-1]]
            if not match:
                return None
            if len(match) > 1:
                raise s.Coded('unavailable', 'Inconsistent folder listing.')
            keys, foreign = {}, []
            for item in self.vault.keys(where, False):
                if item['path'] != where:
                    continue
                if item['key'] in self.managed and item['type'] in pm.SHARED and item['key'] not in keys:
                    keys[item['key']] = {'id': item['id'], 'version': item['version']}
                else:
                    foreign.append(item['key'])
            foreign += [f['name'] + '/' for f in self.vault.folders(where, False)]
        except s.Refusal as e:
            raise _Stop('unknown' if verifying else _failure(e)) from None
        return {'id': match[0]['id'], 'keys': keys, 'foreign': foreign}

    def value(self, parts, key):
        """(exact text, {id, version}) of one key. A key that vanished since it was listed, or that holds a value CE
        cannot read exactly (empty, NUL, a malformed ce-enc: form), is a conflict: CE leaves it as it is."""
        text = None
        try:
            read = self.vault.read(pm.folder(parts), key)
        except s.VaultStatus as e:
            raise _Stop('conflict' if e.status == 404 else _failure(e)) from None
        except s.Coded as e:
            raise _Stop('conflict' if e.code == 'malformed' else 'unavailable') from None
        except s.Refusal:
            raise _Stop('unavailable') from None
        ident = {'id': read['id'], 'version': read['version']}
        try:
            text = pm.decode(read['stored'])
        except s.Refusal:
            text = None
        read = None
        if text is None:
            raise _Stop('conflict')
        return text, ident

    def listed(self, parts, key, verifying=False):
        """{id, version} of one managed key from a listing without values, or None."""
        state = self.observe(parts, verifying)
        return None if state is None else state['keys'].get(key)

    def in_history(self, value) -> bool:
        return any(_same(held, value) for held in self.history)

    @staticmethod
    def own(ident, recorded) -> bool:
        """Whether an object is exactly sync's own recorded write."""
        return (recorded is not None and recorded.get('id') is not None and recorded.get('version') is not None
                and recorded['id'] == ident['id'] and recorded['version'] == ident['version'])

    def explained(self, value, ident, recorded) -> bool:
        """Whether a PASSWORD value Infisical holds is known: sync's own recorded write, or in the history."""
        return self.own(ident, recorded) or self.in_history(value)

    @staticmethod
    def owned(recorded, ident) -> bool:
        """Whether a key at the recorded path is sync's, by its recorded identity. Another object under that name
        (a different id) is a conflict: CE neither deletes nor adopts it."""
        if recorded is None:
            return False
        if recorded.get('id') is None or recorded['id'] == ident['id']:
            return True
        raise _Stop('conflict')

    def persist(self, values):
        """Hand unexplained values to the store's history before anything overwrites or deletes them."""
        if not values:
            return
        ids = None
        try:
            ids = self.persist_history(list(values))
        except (ValueError, OSError):    # the store refused (s.Refusal is one): nothing is written to Infisical
            ids = None
        if not isinstance(ids, list) or len(ids) != len(values) or not all(isinstance(i, str) for i in ids):
            raise _Stop('refused')
        self.history_added = list(ids)
        self.history += values

    def seed(self):
        return (self.account.get('totp') or {}).get('seed')

    def take(self, parts, key, recorded):
        """value() of one managed key, or None for a TOTP_SEED that is neither sync's own write nor the account's seed:
        an account holds one seed, so CE leaves that one in Infisical, reports it (seed_left) and goes on."""
        try:
            got = self.value(parts, key)
        except _Stop as stop:
            if key != 'TOTP_SEED' or stop.outcome != 'conflict':
                raise
            got = None
        sent = got is not None and key in EXTRA and _digest(got[0]) in self.sent.get(key.lower(), ())
        if sent:
            self.seen.add(_digest(got[0]))
        if key == 'TOTP_SEED' and (got is None or not sent and not self.own(got[1], recorded) and not (
                self.seed() and _same(got[0], self.seed()))):
            self.foreign.add(key)
            self.seed_left = True
            return None
        return got

    def others(self, parts, state) -> bool:
        """Whether the recorded folder now is another account's: its ACCOUNT, unless it is exactly the
        write sync recorded, holds another id. The same object in a newer version may be another account's, and an
        identity saved before a write names no object, so neither alone makes that folder sync's."""
        ident = state['keys'].get('ACCOUNT')
        if ident is None or self.own(ident, self.remote.get('account')):
            return False
        found = _parsed(self.value(parts, 'ACCOUNT')[0])
        return found is not None and 'id' in found and found['id'] != self.account['id']

    @staticmethod
    def still(listed, read):
        if listed['id'] != read['id']:
            raise _Stop('conflict')

    def mine(self, key, ident) -> bool:
        """owned() by the recorded identity, or perhaps an unconfirmed write (take() then tells by the value); another
        object named TOTP_SEED is left rather than a conflict."""
        if key.lower() in self.sent:
            return True
        try:
            return self.owned(self.remote.get(key.lower()), ident)
        except _Stop:
            if key != 'TOTP_SEED':
                raise
            self.seed_left = True
            return False

    def merge_notes(self, found):
        """Merge every NOTE [(value, identity, recorded)] sync did not write into the local note, through the store,
        before anything overwrites or deletes it."""
        note = self.account.get('note') or ''
        for value, ident, recorded in found:
            if _digest(value) not in self.seen and not self.own(ident, recorded):
                note = merged_note(note, value)
        if note == (self.account.get('note') or ''):
            return
        try:
            self.persist_note(note)
        except (ValueError, OSError):    # the store refused (too long, say): nothing is written to Infisical
            raise _Stop('refused') from None
        self.account['note'] = note
        self.merged.append('note')

    @staticmethod
    def identity(path, idents, folder_id):
        """The recorded identity: NOTE and TOTP_SEED only while sync holds, or may hold, them."""
        return {'path': path, 'password': idents['PASSWORD'], 'account': idents['ACCOUNT'], 'folder_id': folder_id,
                **{key.lower(): idents[key] for key in EXTRA if idents.get(key) is not None}}

    # ---------- writes ----------

    def record(self, idents, key=None, stored=None, current=None):
        """Before the folder (no key) or one key is sent: save what the store must know if no answer is ever recorded,
        the path with each identity so far (MAYBE for a key to create), and for an EXTRA key the digest of its value.
        Nothing is sent unless it is saved."""
        sync, changed = self.account['sync'], False
        if key in EXTRA:                 # what is there now, if sync sent it, and what is about to be
            self.sent = {**self.sent, key.lower(): sorted(self.seen.intersection(self.sent.get(key.lower(), ()))
                                                          | {_digest(pm.decode(stored))})}
            sync['sent'], changed = self.sent, True
        if self.path is not None:
            after = {} if key is None else {key: current and idents[key] or MAYBE}
            remote = self.identity(self.path, {**idents, **after}, self.folder_id)
            if remote != sync['remote']:
                sync['remote'], changed = remote, True
        if changed:
            try:
                self.save()
            except (ValueError, OSError):
                raise _Stop('refused') from None

    def send(self, method, args, conflict=(), gone=False):
        """One write. A definite refusal stops the call with its outcome; an unknown outcome stops it as unknown.
        check() runs first: whatever it raises (the client went away, the deferred deadline passed) stops the call as
        unavailable before this write is sent, so the result still records every object written so far and a later
        unmark removes it (4.5.0 review F2)."""
        try:
            self.check()
        except Exception:
            raise _Stop('unavailable') from None
        try:
            method(*args)
        except s.VaultStatus as e:
            if gone and e.status == 404:
                self.wrote = True
                return
            raise _Stop('conflict' if e.status in conflict else _failure(e)) from None
        except s.Coded as e:
            if e.code == 'unknown_outcome':
                self.wrote = True
                raise _Stop('unknown') from None
            raise _Stop('refused' if e.code == 'refused' else 'unavailable') from None
        except s.Refusal:
            raise _Stop('unavailable') from None
        self.wrote = True

    def sending(self, key, idents, after, write):
        """One write of key. idents holds sync's identity of each key and after (the account path's only) its version:
        MAYBE and None while the outcome is open, both kept when the write was definitely not applied. An EXTRA key
        keeps the identity it had, so a write that never arrived is not later taken for an edit made in Infisical."""
        prior = idents[key], after.get(key)
        idents[key], after[key] = (idents[key] if key in EXTRA and idents[key] else MAYBE), None
        try:
            write()
        except _Stop as stop:
            if stop.outcome != 'unknown':
                idents[key], after[key] = prior
            raise

    def put(self, parts, key, stored, current, idents, after):
        """Create (current None) or update one key, then verify it privately: the stored form is what was sent, and
        the object is the one written (version + 1, 1 when new; the same id). Anything else is a conflict."""
        self.record(idents, key, stored, current)
        if current is None:
            self.sending(key, idents, after, lambda: self.send(self.vault.create, (pm.folder(parts), key, stored),
                                                               conflict=(400, 409)))
        else:
            self.sending(key, idents, after, lambda: self.send(self.vault.update, (pm.folder(parts), key, stored),
                                                               conflict=(404,)))
        try:
            read = self.vault.read(pm.folder(parts), key)
        except s.Refusal:
            raise _Stop('unknown') from None
        same = hmac.compare_digest(read['stored'].encode('utf-8'), stored.encode('utf-8'))
        ident = {'id': read['id'], 'version': read['version']}
        read = None
        moved = ident['version'] != (1 if current is None else current['version'] + 1)
        replaced = current is not None and current['id'] is not None and ident['id'] != current['id']
        if not same or moved or replaced:
            raise _Stop('conflict')
        idents[key], after[key] = ident, ident['version']

    def delete(self, parts, key, observed, idents, after):
        """Delete one key while it is still the object observed (same id and version), then confirm it is gone.
        Returns whether this call deleted it."""
        now = self.listed(parts, key)
        if now is None:
            idents[key], after[key] = None, None
            return False
        if now != observed:
            raise _Stop('conflict')
        self.sending(key, idents, after, lambda: self.send(self.vault.delete, (pm.folder(parts), key), gone=True))
        if self.listed(parts, key, verifying=True) is not None:
            raise _Stop('conflict')
        idents[key] = None
        return True

    def remove_folder(self, parts, recorded_id) -> bool:
        """Delete the account folder when it is empty (and is the recorded one, when one is recorded). forceDelete
        is never sent, so the vault refuses a folder that is not empty. Returns whether this call deleted it."""
        state = self.observe(parts)
        if state is None:
            return False
        self.foreign.update(state['foreign'])
        if state['keys'] or state['foreign'] or (recorded_id is not None and recorded_id != state['id']):
            return False
        self.send(self.vault.rmdir, (state['id'], parts), conflict=(400, 409), gone=True)
        if self.observe(parts, verifying=True) is not None:
            raise _Stop('unknown')
        return True

    def unexplained(self, found):
        """The distinct PASSWORD values among found [(value or None, identity, recorded)] that are not known."""
        out = []
        for value, ident, recorded in found:
            if value is not None and not self.explained(value, ident, recorded) \
                    and not any(_same(value, other) for other in out):
                out.append(value)
        return out

    # ---------- the two targets ----------

    def present(self):
        account, remote = self.account, self.remote
        if (account.get('sync') or {}).get('marked') is not True:
            raise _Stop('refused')       # an unmarked account is never written by any path
        here = _parts(account['path'])
        old = _parts(remote['path']) if remote and remote.get('path') != account['path'] else None
        recorded = remote if remote and old is None else {}
        desired = default_value(account)
        record = synced_record(account)
        record_text = pm.canonical(record)

        # 1. Read everything first: the folder at the account's path and, for a moved account, the recorded one.
        state = self.observe(here)
        values = {}
        if state is not None:
            self.foreign.update(state['foreign'])
            for key in self.managed:
                if key in state['keys']:
                    got = self.take(here, key, recorded.get(key.lower()))
                    if got is not None:
                        values[key] = got
        blocked = self.seed_left         # the account's own TOTP_SEED there is another seed: not written
        if 'ACCOUNT' in values:
            found = _parsed(values['ACCOUNT'][0])
            if found is not None and 'id' in found and found['id'] != account['id']:
                raise _Stop('conflict')  # another account's record at this path
        old_values = {}
        if old is not None:
            old_state = self.observe(old)
            if old_state is not None:
                self.foreign.update(old_state['foreign'])
                others = self.others(old, old_state)
                for key in self.managed:
                    if key in old_state['keys']:
                        if not others and self.mine(key, old_state['keys'][key]):
                            got = self.take(old, key, remote.get(key.lower()))
                            if got is not None:
                                old_values[key] = got
                                self.still(old_state['keys'][key], got[1])
                        else:
                            self.foreign.add(key)
        # What Infisical held for this account before this call: the recorded path's objects for a move (the new
        # path's where a move that did not finish already removed them), else the account path's.
        source = values if old is None else {key: old_values.get(key) or values.get(key) for key in self.managed
                                             if key in old_values or key in values}
        for key in self.managed:
            self.before[key] = source[key][1]['version'] if key in source else None
            self.after[key] = values[key][1]['version'] if key in values else None

        # 2. Nothing is lost: a PASSWORD value the history lacks and a NOTE edited in Infisical are kept first. An
        #    account without a Default has no value to replace an unexplained one with, so CE leaves it.
        def held(key):
            return ([(*values[key], recorded.get(key.lower()))] if key in values else []) + (
                [(*old_values[key], remote.get(key.lower()))] if key in old_values else [])
        unknown = self.unexplained(held('PASSWORD'))
        if unknown and desired is None:
            raise _Stop('conflict')
        self.persist(unknown)
        unknown = None
        self.merge_notes(held('NOTE'))

        wanted = {'PASSWORD': desired, 'NOTE': account.get('note') or None}
        if not blocked:
            wanted['TOTP_SEED'] = self.seed() if self.seed_on else None
        desired = None
        fields = _record_changes(source.get('ACCOUNT', (None,))[0], record) + (['path'] if old is not None else [])
        differs = dict.fromkeys(MANAGED, False)
        for key in wanted:
            before = source.get(key, (None,))[0]
            differs[key] = (before is None) != (wanted[key] is None) or (
                before is not None and not _same(before, wanted[key]))
        before = None

        # 3. Write the difference at the account's path, the record first, verifying each write; then, for a moved
        #    account, remove the recorded path's objects.
        idents = {key: recorded.get(key.lower()) for key in MANAGED}
        if blocked and not self.seed_on:
            idents['TOTP_SEED'] = None   # switched off: what Infisical holds is no longer sync's
        self.path = account['path'] if old is None else None
        self.folder_id = recorded.get('folder_id')
        done = dict.fromkeys(MANAGED, False)
        try:
            if state is None:
                self.folder_id = None    # a recorded one is gone
                self.record(idents)
                self.send(self.vault.mkdir, (here,), conflict=(400, 409))
                state = self.observe(here, verifying=True)
                if state is None:
                    raise _Stop('unknown')
            self.folder_id = state['id']
            current = values.get('ACCOUNT')
            if current is not None and self.same_record(current[0], record_text):
                idents['ACCOUNT'] = current[1]
            else:
                self.put(here, 'ACCOUNT', pm.encode(record_text), current and current[1], idents, self.after)
                done['ACCOUNT'] = True
            for key, value in wanted.items():
                current = values.get(key)
                if value is None:
                    if current is not None:
                        done[key] = self.delete(here, key, current[1], idents, self.after)
                    idents[key] = None
                elif current is not None and _same(current[0], value):
                    idents[key] = current[1]
                else:
                    self.put(here, key, pm.encode(value), current and current[1], idents, self.after)
                    done[key] = True
            current = value = None
            if old is not None:
                for key in self.managed:
                    if key in old_values:
                        self.delete(old, key, old_values[key][1], {key: old_values[key][1]}, {})
                self.remove_folder(old, remote.get('folder_id'))
        except _Stop:
            # A move that did not finish keeps the recorded path, so the next call finishes it; otherwise what sync
            # may now hold at this path is recorded (MAYBE where the outcome is open).
            if self.wrote and old is None:
                self.result_remote = self.identity(account['path'], idents, self.folder_id)
            self.changed = {'password': done['PASSWORD'] and differs['PASSWORD'],
                            'fields': ([f for f in fields if f != 'path'] if done['ACCOUNT'] else [])
                            + [key.lower() for key in EXTRA if done[key] and differs[key]]}
            raise
        self.result_remote = self.identity(account['path'], idents, self.folder_id)
        account['sync'].pop('sent', None)            # all of it is confirmed
        if old is None and not self.wrote and not self.merged:
            return 'conflict' if blocked and self.seed_on else 'unchanged'
        self.changed = {'password': differs['PASSWORD'],
                        'fields': fields + [key.lower() for key in EXTRA if differs[key] or key.lower() in self.merged]}
        if blocked and self.seed_on:
            return 'conflict'            # everything but the seed is in place
        return 'added' if old is None and not values else 'updated'

    @staticmethod
    def same_record(text, record_text) -> bool:
        record = _parsed(text)
        return record is not None and _same(pm.canonical(record), record_text)

    def absent(self):
        """Remove what sync wrote, by its recorded identity: PASSWORD, NOTE, TOTP_SEED, ACCOUNT, then the empty folder.
        When the account's path differs from the recorded one (a move that did not finish), its path is cleaned too,
        but only when the ACCOUNT there is this account's own record."""
        remote, account = self.remote, self.account
        if remote is None:
            return 'unchanged'           # sync holds nothing for this account
        recorded = _parts(remote['path'])
        here = _parts(account['path'])

        # 1. Read first: which keys at the recorded path are sync's, and a moved account's own record at its path.
        state = self.observe(recorded)
        owned = {}
        if state is not None:
            self.foreign.update(state['foreign'])
            others = self.others(recorded, state)
            for key in self.managed:
                if key in state['keys']:
                    if not others and self.mine(key, state['keys'][key]):
                        owned[key] = state['keys'][key]
                    else:
                        self.foreign.add(key)
        held = {key: [] for key in MANAGED}            # {key: [(value, identity, recorded)]}, never ACCOUNT's
        for key in list(owned):
            if key != 'ACCOUNT':
                got = self.take(recorded, key, remote.get(key.lower()))
                if got is None:
                    del owned[key]
                    continue
                self.still(owned[key], got[1])
                value, owned[key] = got
                held[key].append((value, owned[key], remote.get(key.lower())))
        stray = {}
        if here != recorded:
            other = self.observe(here)
            if other is not None and 'ACCOUNT' in other['keys']:
                text, ident = self.value(here, 'ACCOUNT')
                found = _parsed(text)
                if found is not None and found.get('id') == account['id']:
                    stray = {'ACCOUNT': ident}
                    for key in self.managed:
                        if key != 'ACCOUNT' and key in other['keys']:
                            got = self.take(here, key, None)
                            if got is not None:
                                value, stray[key] = got
                                held[key].append((value, stray[key], None))
        value = got = None
        for key in self.managed:
            self.before[key] = self.after[key] = owned[key]['version'] if key in owned else None

        # 2. Nothing is lost: a PASSWORD value the history lacks and an edited NOTE are kept before they are deleted.
        self.persist(self.unexplained(held['PASSWORD']))
        self.merge_notes(held['NOTE'])
        held = None

        # 3. Delete, each step verified.
        removed = []
        idents = {key: remote.get(key.lower()) for key in MANAGED}
        where, folder_id = remote['path'], remote.get('folder_id')

        def changes():
            return {'password': 'PASSWORD' in removed, 'fields': (['record'] if 'ACCOUNT' in removed else [])
                    + [key.lower() for key in EXTRA if key in removed or key.lower() in self.merged]}
        try:
            for key in self.managed:
                if key in owned and self.delete(recorded, key, owned[key], idents, self.after):
                    removed.append(key)
            if self.remove_folder(recorded, folder_id):
                removed.append('folder')
            if stray:
                where, folder_id = account['path'], None
                idents = {key: (MAYBE if key in stray else None) for key in MANAGED}
                for key in self.managed:
                    if key in stray and self.delete(here, key, stray[key], idents, {}):
                        removed.append(key)
                if self.remove_folder(here, None):
                    removed.append('folder')
        except _Stop:
            if self.wrote:
                self.result_remote = self.identity(where, idents, folder_id)
            self.changed = changes()
            raise
        self.result_remote = None
        self.changed = changes()
        return 'removed' if removed else 'unchanged'

    def result(self, outcome) -> dict:
        shown = [k for k in self.before if k not in EXTRA or self.before[k] is not None or self.after[k] is not None]
        return {'outcome': outcome, 'changed': self.changed,
                'versions': {'before': {k: self.before[k] for k in shown}, 'after': {k: self.after[k] for k in shown}},
                'history_added': list(self.history_added), 'foreign_keys': sorted(self.foreign),
                'remote': self.result_remote, 'wrote': self.wrote,
                **({'merged': list(self.merged)} if self.merged else {}),
                **({'seed_left': True} if self.seed_left else {})}


def _no_note(_text):
    raise ValueError('This caller keeps no notes.')


def reconcile(vault, account, *, target, remote, persist_history, check, persist_note=_no_note,
              save=lambda: None) -> dict:
    """Make Infisical match one account and return its one result: {outcome, changed: {password, fields}, versions:
    {before: {PASSWORD, ACCOUNT}, after: {...}}, history_added, foreign_keys, remote, wrote} (wrote: a write was
    answered as applied, or may have been). `versions` names NOTE and TOTP_SEED only where one existed, `changed.fields`
    says note or totp_seed, and `merged` (['note']) is there only when an edit made in Infisical joined the local note.
    `seed_left` (true) is there only when Infisical keeps a TOTP_SEED that is not this account's.

    target `present` (a marked account): ensure the folder at account.path, write the Default as PASSWORD, the
    schema-2 ACCOUNT, the note as NOTE and, with the seed switch on, TOTP_SEED where they differ, verify each, and for a moved account then remove the managed objects at the
    recorded path. Outcomes: added (nothing of sync's was at the path), updated (changed names the password and/or the
    fields, `path` for a move), unchanged. An account that is not marked is refused with no vault call.

    target `absent` (unmarking or removing): delete those keys, ACCOUNT last, then the folder if it is empty, by the
    recorded identity; never forceDelete. removed, or unchanged when sync held nothing (no vault call without a
    recorded identity).

    Failures, each leaving the account marked and pending: rate_limited (429), unavailable (a read failed, or a write
    was definitely not applied for want of an answer), refused (another 4xx, a write queued for approval, or the store
    refusing persist_history), conflict (an object changed under the sync, belongs to another account, or holds a
    value CE cannot keep exactly), unknown (a write without a valid answer, or one that could not be verified).

    `remote` is the recorded identity (module docstring); the result's `remote` replaces it. persist_history(values)
    stores values the history lacks (source infisical, never as Default) and returns their entry ids. persist_note(text)
    stores the merged note, or raises ValueError when it cannot. save() stores account.sync
    (sent and remote) before a write. check() runs before every write; whatever it raises ends the call as unavailable, with what was written recorded."""
    if target not in TARGETS:
        raise ValueError('target is present or absent.')
    sync = _Sync(vault, account, remote, persist_history, check, persist_note, save)
    try:
        outcome = sync.present() if target == 'present' else sync.absent()
    except _Stop as stop:
        outcome = stop.outcome
    return sync.result(outcome)
