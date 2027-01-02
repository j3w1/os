"""Ordinary-domain discovery and writes, served only inside the root secrets broker.

The catalog supplies identities and grants. All writes share the Password Manager's lock; the ordinary journal
and recovery copies are separate private files. Only a private get response carries a value, note or tags.
"""
from __future__ import annotations

import copy
import datetime
import json
import time
import urllib.parse
import uuid

import om_password_manager as pm
import om_pm_api as principals
import om_secrets as s
import om_vault_api as api

JOURNAL = 'vault-journal.json'
RECOVERY = 'vault-recovery.json'
JOURNAL_LIMIT = 8 * 1024 * 1024
METADATA = ('secretComment', 'tags', 'secretMetadata')
clock = time.time


def stamp(seconds=None):
    return datetime.datetime.fromtimestamp(clock() if seconds is None else seconds,
                                            datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def timestamp(text):
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        pass
    raise s.Coded('unavailable')


class Wire:
    """Keep the current response only long enough to extract private metadata or pagination facts."""
    def __init__(self, client):
        self.client, self.last = client, None

    def authenticate(self):
        self.client.authenticate()

    def send(self, *args):
        self.last = None
        self.last = self.client.send(*args)
        return self.last

    def take(self):
        data, self.last = self.last, None
        return data or {}


def more(data, length):
    """Infisical versions have used both pagination objects and top-level count/hasMore fields."""
    for container in (data, data.get('pagination', {})):
        if not isinstance(container, dict):
            continue
        if container.get('hasMore') is True or container.get('nextPage') not in (None, False, 0, ''):
            return True
        for name in ('totalCount', 'total', 'totalSecrets', 'totalFolders'):
            if type(container.get(name)) is int and container[name] > length:
                return True
        if type(container.get('totalPages')) is int and container['totalPages'] > 1:
            return True
    return False


class Vault(pm.Vault):
    """The shared read/write transport with ordinary paths and private metadata equality."""
    def __init__(self, client, endpoint, project_id, environment):
        super().__init__(Wire(client), endpoint, project_id, environment)
        self.paginated = False
        self.may_have_effect = False

    def folders(self, path, recursive):
        rows = super().folders(path, recursive)
        self.paginated |= more(self.client.take(), len(rows))
        return rows

    def keys(self, path, recursive):
        rows = super().keys(path, recursive)
        self.paginated |= more(self.client.take(), len(rows))
        return rows

    def read(self, path, key):
        try:
            row = super().read(path, key)
            secret = self.client.take()['secret']
            row['metadata'] = {name: copy.deepcopy(secret.get(name)) for name in METADATA}
            return row
        finally:
            self.client.take()

    def _write(self, *args):
        # Arguments and restore metadata have already been validated. From this send onward an unexpected
        # exception is uncertain. A definite refusal only excludes this request, never an earlier mkdir.
        previous = self.may_have_effect
        self.may_have_effect = True
        try:
            return super()._write(*args)
        except s.Refusal as error:
            definite = (not isinstance(error, s.Coded) or
                        isinstance(error, s.VaultStatus) and 400 <= error.status < 500 or
                        type(error) is s.Coded and error.code == 'refused')
            if definite:
                self.may_have_effect = previous
            raise
        finally:
            self.client.take()

    def mkdir(self, path):
        api.checked_path(path)
        parent, name = path.rsplit('/', 1)
        if not name:
            raise s.Coded('unknown_target')
        return self._write('POST', '/api/v2/folders', self._body(name=name, path=parent or '/'), 'folder')

    def recreate(self, path, key, row):
        # A restore after deletion recreates the kept metadata too. A set always sends the value alone.
        metadata = {name: row['metadata'][name] for name in ('secretComment', 'secretMetadata')
                    if row['metadata'][name] is not None}
        tags = row['metadata']['tags']
        if tags is not None:
            if not isinstance(tags, list) or any(not isinstance(tag, dict) or not isinstance(tag.get('id'), str)
                                                 for tag in tags):
                raise s.Coded('malformed')
            metadata['tagIds'] = [tag['id'] for tag in tags]
        return self._write('POST', '/api/v4/secrets/' + urllib.parse.quote(key, safe=''),
                           self._body(secretPath=path, secretValue=row['stored'], type='shared', **metadata), 'secret')


def grant(catalog, domain):
    return catalog.get('domain_access', {}).get(domain) if catalog['schema_version'] == 5 else None


def domain_checked(catalog, domain):
    if domain == api.OWNER_RECOVERY:
        raise s.Coded('excluded')
    if not isinstance(domain, str) or domain not in api.DOMAINS or domain not in catalog['domains']:
        raise s.Coded('unknown_target')
    return domain


def environments(catalog, domain):
    access = grant(catalog, domain)
    if access:
        return list(access['environments'])
    return sorted({i['environment'] for profile in catalog['aliases'].values()
                   for i in profile['secrets'].values() if i['domain'] == domain})


def resolve(request, catalog, *, writing=True):
    try:
        form = api.target_form(request)
        if form == frozenset({'target'}):
            target = api.parse_target(request['target'])
        elif form == frozenset({'target_ref'}):
            target = api.from_ref(request['target_ref'])
        else:
            alias, name = request['alias'], request['name']
            if not isinstance(alias, str) or not isinstance(name, str):
                raise s.Coded('unknown_target')
            if alias in s.PM_ALIASES:
                raise s.Coded('excluded')
            profile = catalog['aliases'].get(alias)
            item = profile['secrets'].get(name) if profile else None
            if item is None:
                raise s.Coded('unknown_target')
            target = api.parse_target(api.canonical(item['domain'], item['environment'], item['path'], item['key']))
    except api.TargetError as e:
        raise s.Coded(e.code) from None
    domain_checked(catalog, target['domain'])
    access = grant(catalog, target['domain'])
    if writing and (not access or not access['writable']):
        raise s.Coded('not_granted')
    if target['environment'] not in environments(catalog, target['domain']):
        raise s.Coded('unknown_target')
    return target


def shown(target):
    return api.canonical(target['domain'], target['environment'], target['path'], target['key'])


def checked_request(request, context):
    op = request.get('operation') if isinstance(request, dict) else None
    spec = api.OPERATIONS.get(op) if isinstance(op, str) else None
    if spec is None or context.get('principal') not in spec[2] or context.get('socket', 'broker') != 'broker':
        raise s.Coded('refused')
    fields = set(request) - {'operation'}
    if not spec[0] <= fields or fields - spec[0] - spec[1] - api.COMMON_OPTIONAL:
        raise s.Coded('refused')
    if 'label' in request and (not isinstance(request['label'], str) or len(request['label']) > 120
                             or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in request['label'])):
        raise s.Coded('refused')
    if 'expected_version' in request and (type(request['expected_version']) is not int
                                          or request['expected_version'] < 0):
        raise s.Coded('refused')
    for field in ('create_folders', 'acknowledge_unknown'):
        if field in request and type(request[field]) is not bool:
            raise s.Coded('refused')
    if len(json.dumps(request, ensure_ascii=True).encode()) > api.MAX_REQUEST_BY_OP.get(op, api.MAX_REQUEST):
        raise s.Coded('too_large')
    return op.removeprefix('vault.')


class Journal:
    def __init__(self):
        data = pm.read_private(JOURNAL, JOURNAL_LIMIT)
        if data is None:
            data = {'schema_version': 1, 'entries': []}
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'entries'} or data['schema_version'] != 1
                or not isinstance(data['entries'], list)
                or any(not isinstance(e, dict) or set(e) - set(api.JOURNAL_FIELDS)
                       or e.get('status') not in api.JOURNAL_STATUSES or not isinstance(e.get('target'), str)
                       for e in data['entries'])):
            raise s.Coded('unavailable')
        self.entries = data['entries']

    def blocking(self, target):
        return [e for e in self.entries if e['target'] == target and e['status'] in api.OPEN]

    def save(self):
        settled = [e for e in self.entries if e['status'] not in api.OPEN][-api.MAX_JOURNAL_SETTLED:]
        kept = {id(e) for e in settled}
        self.entries = [e for e in self.entries if e['status'] in api.OPEN or id(e) in kept]
        data = {'schema_version': 1, 'entries': self.entries}
        if len(json.dumps(data).encode()) > JOURNAL_LIMIT:
            raise s.Coded('too_large')
        pm.write_private(JOURNAL, data)

    def start(self, context, op, target, version, request):
        entry = {'id': uuid.uuid4().hex, 'time': stamp(), 'principal': context['principal'],
                 'mode': context.get('mode'), 'unit': context.get('unit'), 'op': op, 'target': target,
                 'version_before': version, 'status': 'pending'}
        for name in ('label', 'item'):
            if name in request:
                entry[name] = request[name]
        self.entries.append(entry)
        self.save()
        return entry

    def update(self, entry, **facts):
        entry.update(facts)
        if entry['status'] not in api.OPEN:
            entry['settled_at'] = stamp()
        self.save()

    def acknowledge(self, target, *, exclude=None):
        for entry in self.blocking(target):
            if entry is exclude:
                continue
            entry.update(status='failed', code='unresolved_unknown', acknowledged=True, settled_at=stamp())
        self.save()


class Recovery:
    def __init__(self):
        data = pm.read_private(RECOVERY, api.MAX_RECOVERY_BYTES)
        if data is None:
            data = {'schema_version': 1, 'items': []}
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'items'} or data['schema_version'] != 1
                or not isinstance(data['items'], list) or len(data['items']) > api.MAX_RECOVERY_ITEMS):
            raise s.Coded('unavailable')
        self.items = data['items']
        seen = set()
        for item in self.items:
            if (not isinstance(item, dict) or set(item) != set(api.RECOVERY_FIELDS) | {'stored', 'metadata'}
                    or not isinstance(item.get('id'), str) or not api.RECOVERY_ITEM.fullmatch(item['id'])
                    or item['id'] in seen or not isinstance(item['metadata'], dict)
                    or set(item['metadata']) != set(METADATA) or type(item['version']) is not int
                    or item['version'] < 1 or item['op'] not in ('set', 'delete', 'restore')):
                raise s.Coded('unavailable')
            try:
                api.parse_target(item['target'])
            except (api.TargetError, TypeError):
                raise s.Coded('unavailable') from None
            pm.decode(item['stored'])
            timestamp(item['saved_at']); timestamp(item['purge_after'])
            seen.add(item['id'])

    def live(self):
        return [i for i in self.items if timestamp(i['purge_after']) > clock()]

    def save(self):
        data = {'schema_version': 1, 'items': self.items}
        if len(self.items) > api.MAX_RECOVERY_ITEMS or len(json.dumps(data, sort_keys=True).encode()) > api.MAX_RECOVERY_BYTES:
            raise s.Coded('recovery_full')
        pm.write_private(RECOVERY, data)

    def purge_expired(self):
        live = self.live()
        if live != self.items:
            self.items = live
            self.save()

    def get(self, item_id):
        if not isinstance(item_id, str) or not api.RECOVERY_ITEM.fullmatch(item_id):
            raise s.Coded('not_found')
        item = next((i for i in self.live() if i['id'] == item_id), None)
        if item is None:
            raise s.Coded('not_found')
        return item

    def candidate(self, target, op, row, who):
        return {'id': 'v' + uuid.uuid4().hex[:16], 'target': target, 'op': op, 'version': row['version'],
                'stored': row['stored'], 'metadata': copy.deepcopy(row['metadata']), 'saved_at': stamp(),
                'purge_after': stamp(clock() + api.RECOVERY_DAYS * 86400), 'by': who, 'outcome': 'pending',
                'restored': False}

    def room(self, item):
        data = {'schema_version': 1, 'items': self.live() + [item]}
        if (len(data['items']) > api.MAX_RECOVERY_ITEMS
                or len(json.dumps(data, sort_keys=True).encode()) > api.MAX_RECOVERY_BYTES):
            raise s.Coded('recovery_full')

    def keep(self, item):
        self.room(item)
        self.items.append(item)
        self.save()

    def drop(self, item):
        self.items.remove(item)
        self.save()

    def public(self, domain=None):
        return [{k: i[k] for k in api.RECOVERY_FIELDS} for i in self.live()
                if domain is None or api.parse_target(i['target'])['domain'] == domain]


def read_optional(vault, target, check):
    check()
    try:
        row = vault.read(target['path'], target['key'])
    except s.VaultStatus as e:
        if e.status == 404:
            return None
        raise
    pm.decode(row['stored'])  # Refuse a broken stored form before replacing it or retaining it.
    return row


def missing_folders(vault, path, check):
    parts = path.strip('/').split('/') if path != '/' else []
    parent, missing = '/', []
    for name in parts:
        check()
        children = vault.folders(parent, False) if not missing else []
        child = parent.rstrip('/') + '/' + name
        if not any(f['name'] == name for f in children):
            missing.append(child)
        parent = child
    if vault.paginated:
        raise s.Coded('unavailable')  # Cannot infer absence from an incomplete listing.
    return missing


def inspect_write(vault, target, op, request, journal, recovery, who, check, *, restored=None):
    blocks = journal.blocking(shown(target))
    if blocks and not request.get('acknowledge_unknown'):
        raise s.Coded('unresolved_unknown')
    missing = missing_folders(vault, target['path'], check)
    if missing and not request.get('create_folders'):
        raise s.Coded('folder_missing')
    row = read_optional(vault, target, check) if not missing else None
    version = row['version'] if row else 0
    expected = request.get('expected_version')
    if expected is not None and expected != version:
        raise s.Coded('conflict')
    if op == 'create' and row:
        raise s.Coded('exists')
    if op in ('set', 'delete') and row is None:
        raise s.Coded('absent')
    if restored is not None:
        pm.decode(restored['stored'])
    candidate = recovery.candidate(shown(target), op, row, who) if row else None
    if candidate:
        recovery.room(candidate)
    return row, missing, candidate


def partial_code(error):
    if isinstance(error, s.VaultStatus):
        return {429: 'rate_limited', 403: 'denied', 400: 'missing_environment',
                404: 'missing_environment'}.get(error.status, 'unavailable')
    return 'rate_limited' if isinstance(error, s.Coded) and error.code == 'rate_limited' else 'unavailable'


def annotations(catalog, target):
    return [{'alias': alias, 'name': name, 'class': item['class'], 'admitted': item['admitted'],
             'runtime': sorted(k for k, n in profile['runtime'].items() if n == name), 'audience': s.audience(profile)}
            for alias, profile in sorted(catalog['aliases'].items()) for name, item in sorted(profile['secrets'].items())
            if all(item[k] == target[k] for k in ('domain', 'environment', 'path', 'key'))]


def readable(catalog, target):
    return not api.reserved(target['key']) and not s.protected_ordinary(catalog, target)


def get(request, catalog, context, open_vault, check):
    field = request.get('field', 'VALUE')
    if field not in ('VALUE', 'NOTE', 'TAGS'):
        raise s.Coded('refused')
    target = resolve(request, catalog, writing=False)
    if not readable(catalog, target):
        raise s.Coded('excluded')
    vault = open_vault(target['domain'], target['environment'])
    row = read_optional(vault, target, check)
    if row is None:
        raise s.Coded('absent')
    value = pm.decode(row['stored'])
    # Key material remains protected even if it was put under an ordinary-looking name.
    if s.private_key_value(value):
        raise s.Coded('excluded')
    value = value if field == 'VALUE' else row['metadata']['secretComment' if field == 'NOTE' else 'tags']
    if value is None:
        value = [] if field == 'TAGS' else ''
    if (field == 'TAGS' and (not isinstance(value, list) or any(not isinstance(tag, dict) or
            any(k in tag and not isinstance(tag[k], str) for k in ('id', 'name'))
            or any(tag.get(k) is not None and not isinstance(tag[k], str) for k in ('slug', 'color')) for tag in value))
            or field != 'TAGS' and (not isinstance(value, str) or '\x00' in value)):
        raise s.Coded('malformed')
    if len((json.dumps(value, ensure_ascii=False) if field == 'TAGS' else value).encode('utf-8')) > api.MAX_VALUE:
        raise s.Coded('too_large')
    texts = (v for tag in value for v in tag.values() if isinstance(v, str)) if field == 'TAGS' else (value,)
    if any(s.private_key_value(text) for text in texts):
        raise s.Coded('excluded')
    check()
    return {'target': shown(target), 'field': field, 'value': value}


def tree(request, catalog, context, open_vault, check):
    domain = request.get('domain')
    if domain is not None:
        domain_checked(catalog, domain)
    environment = request.get('environment')
    if environment is not None and (domain is None or not isinstance(environment, str)
                                    or environment not in environments(catalog, domain)):
        raise s.Coded('unknown_target')
    journal, recovery = Journal(), Recovery()
    result = {'schema': api.TREE_SCHEMA, 'observed_at': stamp(), 'source': 'live', 'complete': True,
              'partial': [], 'caller': context['principal'], 'domains': [],
              'excluded': [{'domain': api.OWNER_RECOVERY, 'reason': 'excluded'}],
              'unresolved': [{k: e.get(k) for k in ('id', 'time', 'op', 'target', 'status')}
                             for e in journal.entries if e['status'] in api.OPEN],
              'recovery': {'items': len(recovery.live()),
                           'oldest_purge_after': min((i['purge_after'] for i in recovery.live()), default=None)},
              'password_manager': {'aliases': [a for a, e in s.pm_aliases().items()
                                               if e in catalog.get('password_manager', {}).get('environments', [])],
                                   'see': 'omctl secrets tree password-manager'}}

    def partial(d, env, reason):
        result['complete'] = False
        entry = {'domain': d, **({'environment': env} if env else {}), 'reason': reason}
        if entry not in result['partial']:
            result['partial'].append(entry)

    for d in ([domain] if domain else api.DOMAINS):
        access = grant(catalog, d)
        writable = bool(access and access['writable'])
        branch = {'domain': d, 'writable': writable, 'environments': []}
        result['domains'].append(branch)
        if not access:
            partial(d, None, 'environments_unrecorded')
        for env in ([environment] if environment else environments(catalog, d)):
            leaf = {'environment': env, 'complete': True, 'reserved_hidden': 0, 'folders': [], 'keys': []}
            branch['environments'].append(leaf)
            reasons = [] if access else ['environments_unrecorded']
            try:
                vault = open_vault(d, env)
                check()
                folders = pm.structure(vault.folders('/', True))
                check()
                keys = vault.keys('/', True)
                if vault.paginated:
                    reasons.append('paginated')
                if any(len(f['parts']) >= api.MAX_DEPTH for f in folders.values()):
                    reasons.append('depth_limit')
                folder_paths = {'/', *folders}
                for row in keys:
                    if row['type'] not in pm.SHARED:
                        continue
                    if api.reserved(row['key']):
                        leaf['reserved_hidden'] += 1
                        continue
                    path = row['path']
                    folder_paths.add(path)
                    target = {'domain': d, 'environment': env, 'path': path, 'key': row['key']}
                    addressable = True
                    try:
                        api.checked_path(path); api.checked_key(row['key'])
                    except api.TargetError:
                        addressable = False
                    aliases = annotations(catalog, target)
                    ops = []
                    if addressable:
                        if context['principal'] in api.RAW_READERS and readable(catalog, target):
                            ops.append('get')
                        if aliases and context['principal'] == principals.HERMES:
                            if any(a['admitted'] and a['class'] in s.SERVABLE and a['audience'] == s.ADMIN for a in aliases):
                                ops.append('reveal')
                        if writable and context['principal'] in api.WRITERS:
                            ops += ['set', 'delete']
                    canonical = shown(target)
                    leaf['keys'].append({'target': canonical, 'target_ref': api.target_ref(canonical) if addressable else None,
                                         'path': path, 'key': row['key'], 'id': row['id'], 'version': row['version'],
                                         'addressable': addressable, 'aliases': aliases or 'unmapped', 'ops': ops})
                for path in sorted(folder_paths):
                    try:
                        api.checked_path(path)
                        addressable = True
                    except api.TargetError:
                        addressable = False
                    leaf['folders'].append({'path': path, 'keys': sum(k['path'] == path for k in leaf['keys']),
                                            'addressable': addressable,
                                            'ops': ['create'] if writable and addressable else []})
                leaf['keys'].sort(key=lambda k: (k['path'], k['key']))
            except (s.Refusal, OSError, ValueError) as error:
                # Exception details never leave this process. Keep the other domains discoverable.
                reasons.append(partial_code(error))
                if isinstance(error, s.SignInFailed):
                    result['sign_in'] = 'failed (' + error.reason + ')'
            if reasons:
                leaf['complete'] = False
                leaf['reason'] = reasons[0]
                for reason in dict.fromkeys(reasons):
                    partial(d, None if reason == 'denied' else env, reason)
    check()
    return result


def write(request, catalog, context, target, op, open_vault, check, *, restore_id=None):
    with pm.write_lock():
        check()
        journal, recovery = Journal(), Recovery()
        recovery.purge_expired()
        restored = recovery.get(restore_id) if restore_id else None
        if restored and restored['target'] != shown(target):
            raise s.Coded('unknown_target')
        if journal.blocking(shown(target)) and not request.get('acknowledge_unknown'):
            raise s.Coded('unresolved_unknown')
        vault = open_vault(target['domain'], target['environment'])
        row, missing, candidate = inspect_write(vault, target, op, request, journal, recovery,
                                                 context['principal'], check, restored=restored)
        if candidate:
            recovery.keep(candidate)
        entry = journal.start(context, op, shown(target), row['version'] if row else 0, request)
        failure_code = None
        restored_before = restored['restored'] if restored else None
        try:
            for path in missing:
                check()
                vault.mkdir(path)
            # Recheck immediately before the secret write, after any folder creation. No CAS is claimed.
            latest = read_optional(vault, target, check)
            if (latest['version'] if latest else 0) != (row['version'] if row else 0):
                raise s.Coded('conflict')
            check()
            if op == 'delete':
                vault.delete(target['path'], target['key'])
            else:
                stored = restored['stored'] if restored else pm.encode(api.value_from_b64(request['value_b64']))
                if row:
                    vault.update(target['path'], target['key'], stored)
                elif restored:
                    vault.recreate(target['path'], target['key'], restored)
                else:
                    vault.create(target['path'], target['key'], stored)
            code = None
            after = None
            concurrent = False
            metadata_preserved = None
            try:
                check()
                if op == 'delete':
                    keys = vault.keys(target['path'], False)
                    if vault.paginated or any(k['key'] == target['key'] and k['type'] in pm.SHARED for k in keys):
                        code = 'readback_mismatch'
                else:
                    after = read_optional(vault, target, check)
                    expected_value = pm.decode(restored['stored']) if restored else api.value_from_b64(request['value_b64'])
                    if after is None or pm.decode(after['stored']) != expected_value:
                        code = 'readback_mismatch'
                    else:
                        concurrent = after['version'] != (row['version'] + 1 if row else 1)
                        if row:
                            metadata_preserved = row['metadata'] == after['metadata']
                            if not metadata_preserved:
                                code = 'readback_mismatch'
                        elif restored:
                            metadata_preserved = restored['metadata'] == after['metadata']
                            if not metadata_preserved:
                                code = 'readback_mismatch'
            except (s.Refusal, OSError, ValueError):
                code = 'readback_mismatch'
            if code:
                raise s.Coded(code)
            facts = {'version_after': after['version'] if after else None, 'concurrent_change': concurrent}
            if metadata_preserved is not None:
                facts['metadata_preserved'] = metadata_preserved
            if candidate:
                candidate['outcome'] = 'applied'
            if restored:
                restored['restored'] = True
            # Keep the durable pending intent through every recovery write. In particular a failed recovery
            # save must never leave an applied journal entry that would permit an automatic replay.
            if candidate or restored:
                recovery.save()
            if request.get('acknowledge_unknown'):
                journal.acknowledge(shown(target), exclude=entry)
            journal.update(entry, status='applied', **facts)
        except Exception as error:
            failure_code = error.code if isinstance(error, s.Coded) else 'unavailable'
            if isinstance(error, s.VaultStatus) and error.status == 409:
                failure_code = 'exists' if row is None else 'conflict'
            if vault.may_have_effect:
                failure_code = 'readback_mismatch' if failure_code == 'readback_mismatch' else 'unknown_outcome'
            elif isinstance(error, s.Refusal) and not isinstance(error, s.Coded):
                failure_code = 'refused'
        if failure_code is not None:
            unknown = failure_code in ('unknown_outcome', 'readback_mismatch')
            # Best effort cannot replace the original classification or erase its saved recovery copy.
            # If these writes fail, the pre-send pending intent and recovery item remain diagnostic state.
            try:
                journal.update(entry, status='unknown' if unknown else 'failed', code=failure_code)
            except Exception:
                pass
            try:
                if restored:
                    restored['restored'] = restored_before
                if candidate:
                    if unknown:
                        candidate['outcome'] = 'unknown'
                        recovery.save()
                    else:
                        recovery.drop(candidate)
                elif restored:
                    recovery.save()
            except Exception:
                pass
            raise s.Coded(failure_code)
        return {'target': shown(target), 'op': op, 'version_before': row['version'] if row else 0,
                **facts, **({'recovery_item': candidate['id']} if candidate else {}), 'journal_id': entry['id']}


def uncertain_receipt(result):
    """A broker-side failure delivering a completed write must block its target too (best effort)."""
    try:
        with pm.write_lock():
            journal = Journal()
            entry = next(e for e in journal.entries if e['id'] == result['journal_id']
                         and e['target'] == result['target'])
            journal.update(entry, status='unknown', code='unknown_outcome')
    except Exception:
        pass


def plan(request, catalog, context, target, action, open_vault, check, restored=None):
    canonical = shown(target)
    access = grant(catalog, target['domain'])
    allowed = bool(access and access['writable'] and context['principal'] in
                   (api.RESTORERS if action == 'restore' else api.WRITERS))
    result = {'op': action, 'target': canonical, 'target_ref': api.target_ref(canonical),
              **({'item': request['item']} if restored else {}), 'exists': None, 'version': None,
              'expected_version_ok': None, 'folders_missing': [], 'blocking': [],
              **({'recovery_room': True} if action in ('set', 'delete', 'restore') else {}),
              'allowed': allowed, 'code': None}
    if not allowed:
        result['code'] = 'not_granted' if not access or not access['writable'] else 'refused'
        return result  # No authentication for a refused grant or caller.
    journal, recovery = Journal(), Recovery()
    result['blocking'] = [{k: e.get(k) for k in ('id', 'op', 'status', 'time')}
                          for e in journal.blocking(canonical)]
    vault = open_vault(target['domain'], target['environment'])
    try:
        missing = missing_folders(vault, target['path'], check)
        result['folders_missing'] = missing
        row = read_optional(vault, target, check) if not missing else None
        version = row['version'] if row else 0
        result.update(exists=row is not None, version=row['version'] if row else None)
        expected = request.get('expected_version')
        result['expected_version_ok'] = None if expected is None else expected == version
        if row and action in ('set', 'delete', 'restore'):
            try:
                recovery.room(recovery.candidate(canonical, action, row, context['principal']))
            except s.Coded as e:
                if e.code != 'recovery_full':
                    raise
                result['recovery_room'] = False
        if result['blocking']:
            result['code'] = 'unresolved_unknown'
        elif missing and not request.get('create_folders'):
            result['code'] = 'folder_missing'
        elif result['expected_version_ok'] is False or (action == 'create' and expected not in (None, 0)):
            result['code'] = 'conflict'
        elif action == 'create' and row:
            result['code'] = 'exists'
        elif action in ('set', 'delete') and row is None:
            result['code'] = 'absent'
        elif result.get('recovery_room') is False:
            result['code'] = 'recovery_full'
    except s.Coded as e:
        result['code'] = e.code if e.code in api.CODES else 'unavailable'
    check()
    return result


def serve(request, catalog, context, check, client_factory):
    op = checked_request(request, context)
    check()
    client = None

    def open_vault(domain, environment):
        nonlocal client
        check()
        if client is None:
            client = client_factory()
        vault = Vault(client, catalog['endpoint'], catalog['domains'][domain], environment)
        vault.open()
        check()
        return vault

    if op == 'get':
        return get(request, catalog, context, open_vault, check)
    if op == 'tree':
        return tree(request, catalog, context, open_vault, check)
    if op == 'recovery':
        domain = request.get('domain')
        if domain is not None:
            domain_checked(catalog, domain)
        return {'items': Recovery().public(domain)}
    if op == 'purge':
        items = request['items']
        if (not isinstance(items, list) or not 1 <= len(items) <= api.MAX_PURGE_ITEMS
                or any(not isinstance(i, str) or not api.RECOVERY_ITEM.fullmatch(i) for i in items)
                or len(set(items)) != len(items)):
            raise s.Coded('refused')
        with pm.write_lock():
            check()
            recovery = Recovery()
            for item_id in items:
                recovery.get(item_id)
            recovery.items = [i for i in recovery.items if i['id'] not in items]
            recovery.save()
        return {'purged': items}
    action = request.get('op') if op == 'plan' else op
    if action not in api.PLAN_OPS:
        raise s.Coded('refused')
    restored = None
    if action == 'restore':
        if op != 'plan' and context['principal'] not in api.RESTORERS:
            raise s.Coded('refused')
        if api.TARGET_FIELDS & set(request) or 'item' not in request:
            raise s.Coded('ambiguous')
        restored = Recovery().get(request['item'])
        target = resolve({'target': restored['target']}, catalog, writing=op != 'plan')
    else:
        if 'item' in request:
            raise s.Coded('ambiguous')
        target = resolve(request, catalog, writing=op != 'plan')
    if op != 'plan' and action == 'create' and request.get('expected_version', 0) != 0:
        raise s.Coded('conflict')
    if op in ('create', 'set'):
        invalid = False
        too_large = False
        try:
            api.value_from_b64(request['value_b64'])  # Before authentication; never journaled.
        except ValueError as error:
            invalid = True
            too_large = str(error) == 'A value exceeds its limit.'
        if invalid:
            code = 'too_large' if too_large or (isinstance(request['value_b64'], str) and len(request['value_b64']) > 4 * ((api.MAX_VALUE + 2) // 3)) else 'refused'
            raise s.Coded(code)
    if op == 'plan':
        return plan(request, catalog, context, target, action, open_vault, check, restored)
    return write(request, catalog, context, target, action, open_vault, check,
                 restore_id=request.get('item') if action == 'restore' else None)
