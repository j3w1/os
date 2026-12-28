"""The Password Manager CLI (om_pm_cli) against a fake broker that follows the contract (om_pm_api).

Covered: every verb in plan and apply; the owner's direct Default changes and an agent's proposals for each kind of
Default change, with the labelled plaintext, the bounded wait and each outcome; import preview then apply binding
the same bytes; bulk sync with ambiguous, missing and --all names and an injected failure; the refusal message of
every code; that no value reaches argv, a plan, an error or JSON other than get's and an agent's proposal; the 4.4
verbs' syntax through the real command line; adoption as root.

Mocked: om_pm_api.call is FakeBroker, which checks each request against om_pm_api's tables and the caller matrix;
the catalog, the host check and the kernel context are patched; adoption's systemctl and journalctl are patched.
No socket, network, Telegram, store or service. Accounts and values are synthetic.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import base64
import copy
import hashlib
import io
import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

import om_pm_api as api
import om_pm_cli as cli
import om_secrets as s
import om_settings
from test_secrets_admission import v3

PROJECT = '00000000-0000-0000-0000-0000000000a7'
DEMO = '/personal/example/demo/'
DEMO_ID = '11111111-1111-4111-8111-111111111111'
OTHER = '/web/example-test/user1/'
OTHER_ID = '22222222-2222-4222-8222-222222222222'
SENTINEL = 'synthetic-sentinel-value-7Q'
# Synthetic values with the characters the exact-value contract cares about; each carries a marker to search for.
OLD = 'P@ss-1 #+>":) old-7Q'
NEW = ' P@ss-2 ${x} ü 🙂 new-7Q'
THIRD = 'P@ss-3 third-7Q'
NOTE = 'line one\nnote-7Q'
TYPED = 'P@ss-4 typed-7Q'
MARKERS = ('old-7Q', 'new-7Q', 'third-7Q', 'note-7Q', 'typed-7Q')
AGENT = api.ORCA_AGENT


def E(n):
    return 'e%016x' % n


def pm_catalog(environments=('prod', 'dev')):
    c = v3()
    c['schema_version'] = 4
    c['password_manager'] = {'project_id': PROJECT, 'environments': list(environments)}
    return c


def b64(text):
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


class FakeBroker:
    """The root broker as the CLI meets it: om_pm_api.call(request) -> result, or a Coded refusal.

    Each request is checked against om_pm_api.OPERATIONS, WRITE_FIELDS and PROPOSE_FIELDS (exact fields) and the
    principal matrix, so a request the real broker would refuse as malformed fails the test. It keeps values apart
    from the views it answers with, as the contract does."""

    def __init__(self, principal=api.OWNER):
        self.principal = principal
        self.requests = []
        self.accounts = {}       # id -> VIEW without values
        self.values = {}         # entry id -> value
        self.notes = {}          # account id -> note
        self.proposals = {}
        self.answers = []        # what the owner does next, one state per pm.proposal read
        self.removed = []
        self.refuse = {}         # operation, or (operation, account id) -> code
        self.sync_outcomes = {}  # account id -> RESULT outcome
        self.audit = []
        self.serial = 100
        self.imported = set()

    # ---------- the contract ----------

    def check(self, request):
        op = request['operation']
        assert op in api.OPERATIONS, op
        required, optional, served = api.OPERATIONS[op]
        fields = set(request) - {'operation'} - api.COMMON_OPTIONAL
        if op == 'pm.write':
            need, may = api.WRITE_FIELDS[request['action']]
            assert {'alias', 'action', 'account'} | need <= fields <= {'alias', 'action', 'account'} | need | may, request
        elif op == 'pm.propose':
            need, may = api.PROPOSE_FIELDS[request['kind']]
            assert {'alias', 'account', 'kind'} | need <= fields <= {'alias', 'account', 'kind'} | need | may, request
        else:
            assert required <= fields <= required | optional, request
        assert request['alias'] in s.PM_ALIASES if 'alias' in request else True
        if self.principal not in served:
            raise s.Coded('refused')

    def __call__(self, request, *, exchange=None):
        request = copy.deepcopy(request)
        self.requests.append(request)
        self.check(request)
        op = request['operation']
        code = self.refuse.get((op, request.get('account'))) or self.refuse.get(op)
        if code:
            raise s.Coded(code)
        result = getattr(self, op.replace('pm.', 'op_'))(request)
        assert isinstance(result, dict)
        return copy.deepcopy(result)

    # ---------- state ----------

    def next_id(self, prefix):
        self.serial += 1
        return prefix + '%016x' % self.serial

    def add(self, account_id, path, label, values=(), *, confirmed=True, username='user1', site='', origins=(),
            marked=False):
        history = []
        for value in values:
            entry = self.next_id('e')
            self.values[entry] = value
            history.append({'id': entry, 'source': 'import', 'added_at': '2026-10-01T00:00:00Z',
                            'added_by': {'source': 'import', 'principal': 'owner'}, 'last_login': None})
        view = {'id': account_id, 'path': path, 'label': label, 'service': path.split('/')[2], 'username': username,
                'site': site, 'origins': list(origins), 'login_url': None, 'auth': 'password', 'idp_account': None,
                'totp': {'has_seed': False, 'auto': False}, 'has_note': False, 'history': history,
                'default': history[0]['id'] if history else None, 'default_confirmed': confirmed,
                'sync': {'marked': marked, 'state': 'synced' if marked else 'unmarked', 'last': None},
                'cert_exceptions': [], 'last_use': None, 'revision': 1, 'created_at': '2026-10-01T00:00:00Z',
                'updated_at': '2026-10-01T00:00:00Z', 'status': 'ok', 'short_unique': True}
        self.accounts[account_id] = view
        return [e['id'] for e in history]

    def view(self, account):
        view = copy.deepcopy(account)
        for entry in view['history']:
            entry['default'] = entry['id'] == view['default']
        view['has_password'] = view['default'] is not None
        view['has_totp'] = view['totp']['has_seed']
        return view

    def find(self, reference):
        found = [a for a in self.accounts.values() if reference in (a['id'], a['path'])]
        if not found:
            raise s.Coded('absent')
        return found[0]

    def brief(self, account):
        return {k: account[k] for k in ('id', 'path', 'label', 'site', 'username')}

    def pending(self, account_id):
        return [p for p in self.proposals.values() if p['account']['id'] == account_id and p['state'] == 'pending']

    def agent(self):
        return self.principal in api.AGENTS

    # ---------- operations ----------

    def op_tree(self, request):
        return {'source': {'store': 'local', 'store_id': 'synthetic-store', 'generation': 7, 'partition': 'prod',
                           'alias': request['alias']},
                'fetched_at': '2026-10-16T00:00:00Z', 'complete': True, 'partial_reasons': [],
                'adoption': {'state': 'complete', 'adopted': 0, 'failed': [], 'unmanaged': []},
                'accounts': [self.view(a) for a in self.accounts.values()],
                'proposals': [p for p in self.proposals.values() if p['state'] == 'pending'],
                'removed_count': len(self.removed), 'backup': {'generation': 7, 'backed_up_generation': 5,
                                                               'pending_changes': 2},
                'unresolved_writes': [], 'base': 'present', 'foreign_keys': [], 'foreign_folders': []}

    def op_accounts(self, request):
        return {'accounts': [{'id': a['id'], 'path': a['path'], 'label': a['label'], 'service': a['service'],
                              'username': a['username'], 'origins': a['origins'], 'auth': a['auth'],
                              'has_password': a['default'] is not None, 'has_totp': a['totp']['has_seed'],
                              'idp_account': None, 'totp_auto': False, 'default': a['default'],
                              'entries': [e['id'] for e in a['history']]} for a in self.accounts.values()]}

    def op_search(self, request):
        query = request['query'].casefold()
        rows, matched = [], {}
        for a in self.accounts.values():
            fields = [f for f in ('label', 'service', 'site', 'username', 'path') if query in str(a[f]).casefold()]
            fields += ['origins'] if any(query in o.casefold() for o in a['origins']) else []
            fields += ['note'] if query in self.notes.get(a['id'], '').casefold() else []
            if fields:
                rows.append(self.view(a))
                matched[a['id']] = fields
        # The notes of a broker from before #1361: the command line shows them nowhere.
        return {'accounts': rows, 'matched': matched, 'notes': {a['id']: self.notes[a['id']] for a in rows if self.notes.get(a['id'])}}

    def op_get(self, request):
        if 'name' in request:
            stem, field = cli.split_field(request['name'])
            found = [a for a in self.accounts.values() if stem in cli.names(a)]
            if len(found) != 1:
                raise s.Coded('ambiguous' if found else 'absent')
            account = found[0]
        else:
            account, field = self.find(request['account']), request['field']
        if field == 'NOTE':
            value = self.notes.get(account['id'])
        elif field == 'PASSWORD':
            value = self.values.get(request.get('entry') or account['default'])
        elif field == 'USERNAME':
            value = account['username']
        else:
            value = None
        if not value:
            raise s.Coded('absent')
        return {'value': value, 'account_id': account['id'], 'field': field, 'entry': request.get('entry'),
                'default': request.get('entry') in (None, account['default'])}

    def answer(self, account, request, **extra):
        account['revision'] += 1
        self.audit.append({'at': '2026-10-16T00:00:00Z', 'principal': self.principal, 'op': 'pm.write',
                           'action': request['action'], 'account': account['id'], 'outcome': 'ok'})
        return {'action': request['action'], 'account': account['path'], 'account_id': account['id'],
                'revision': account['revision'], 'changed': True, 'verified': True, 'values_emitted': False, **extra}

    def new_entry(self, account, value):
        if value in [self.values[e['id']] for e in account['history']]:
            raise s.Coded('duplicate_value')
        entry = self.next_id('e')
        self.values[entry] = value
        account['history'].append({'id': entry, 'source': self.principal, 'added_at': '2026-10-16T00:00:00Z',
                                   'added_by': {'source': self.principal, 'principal': self.principal},
                                   'last_login': None})
        if account['default'] is None:
            account['default'], account['default_confirmed'] = entry, True
        return entry

    def drop_entry(self, account, entry, successor):
        others = [e['id'] for e in account['history'] if e['id'] != entry]
        if entry == account['default']:
            if self.agent():
                raise s.Coded('confirmation_required')
            if others and successor not in others:
                raise s.Coded('refused')
            account['default'] = successor
        kept = [e for e in account['history'] if e['id'] != entry]
        self.removed.append({'item': self.next_id('r'), 'kind': 'entry', 'account': self.brief(account),
                             'entry': {'id': entry, 'source': 'import', 'added_at': '2026-10-01T00:00:00Z'},
                             'removed_at': '2026-10-16T00:00:00Z', 'removed_by': {'principal': self.principal},
                             'purge_after': '2026-11-15T00:00:00Z'})
        account['history'] = kept

    def op_write(self, request):
        action = request['action']
        if action == 'add_account':
            account_id = '33333333-3333-4333-8333-%012d' % len(self.accounts)
            self.add(account_id, request['account'], request['record'].get('label', 'new'))
            account = self.accounts[account_id]
            if 'value_b64' in request:
                self.new_entry(account, api.from_b64(request['value_b64']))
            return self.answer(account, request)
        account = self.find(request['account'])
        if 'expected_version' in request and request['expected_version'] != account['revision']:
            raise s.Coded('conflict')
        if action == 'set' and request['field'] == 'PASSWORD':
            if self.agent() and account['default'] is not None:
                raise s.Coded('confirmation_required')
            value = api.from_b64(request['value_b64'])
            found = [e['id'] for e in account['history'] if self.values[e['id']] == value]
            account['default'] = found[0] if found else self.new_entry(account, value)
            account['default_confirmed'] = True
        elif action == 'set':
            account['totp']['has_seed'] = True
        elif action == 'meta':
            for key, value in request['changes'].items():
                account[key] = '' if value is None and key == 'username' else value
        elif action == 'remove_field' and request['field'] == 'PASSWORD':
            self.drop_entry(account, account['default'], request.get('successor'))
        elif action == 'remove_field':
            account['totp']['has_seed'] = False
        elif action == 'add_entry':
            if request.get('as_default') and self.agent():
                raise s.Coded('confirmation_required')
            entry = self.new_entry(account, api.from_b64(request['value_b64']))
            if request.get('as_default'):
                account['default'], account['default_confirmed'] = entry, True
            return self.answer(account, request, entry=entry, default=account['default'])
        elif action == 'remove_entry':
            self.drop_entry(account, request['entry'], request.get('successor'))
        elif action == 'set_default':
            if self.agent():
                raise s.Coded('confirmation_required')
            account['default'], account['default_confirmed'] = request['entry'], True
        elif action == 'note':
            if request['note_b64'] is None:
                self.notes.pop(account['id'], None)
            else:
                self.notes[account['id']] = api.from_b64(request['note_b64'], api.MAX_NOTE)
            account['has_note'] = account['id'] in self.notes
        elif action == 'remove_account':
            self.removed.append({'item': self.next_id('r'), 'kind': 'account', 'account': self.brief(account),
                                 'removed_at': '2026-10-16T00:00:00Z', 'removed_by': {'principal': self.principal},
                                 'purge_after': '2026-11-15T00:00:00Z'})
            del self.accounts[account['id']]
            return {'action': action, 'account': account['path'], 'account_id': account['id'], 'changed': True,
                    'verified': True, 'values_emitted': False}
        elif action == 'move_account':
            account['path'] = request['to']
        elif action == 'restore':
            raise AssertionError('restore names the removed item\'s account id, which is not in the store')
        return self.answer(account, request)

    def op_removed(self, request):
        return {'items': self.removed}

    def op_purge(self, request):
        gone = [i['item'] for i in self.removed if i['item'] in request['items']]
        self.removed = [i for i in self.removed if i['item'] not in gone]
        return {'purged': gone, 'values_emitted': False}

    def op_propose(self, request):
        account = self.find(request['account'])
        if self.pending(account['id']):
            raise s.Coded('proposal_pending')
        kind, old = request['kind'], account['default']
        if kind == 'switch':
            new = request['entry']
        elif kind == 'add_default':
            value = api.from_b64(request['value_b64'])
            found = [e['id'] for e in account['history'] if self.values[e['id']] == value]
            new = found[0] if found else self.new_entry(account, value)
        elif kind == 'remove_default':
            new = request.get('successor')
        else:
            new = request.get('entry', old)
        view = {'id': self.next_id('p'), 'state': 'pending', 'kind': kind, 'account': self.brief(account),
                'old_entry': old, 'new_entry': new, 'proposer': {'principal': self.principal},
                'created_at': '2026-10-16T05:00:00Z', 'expires_at': '2026-10-16T05:15:00Z', 'channels': ['telegram'],
                'decided': None, 'applied': None, 'sync': None}
        self.proposals[view['id']] = view
        return {'proposal': view, 'account': self.brief(account), 'old_entry': old, 'new_entry': new,
                'old_b64': b64(self.values[old]) if old else None, 'new_b64': b64(self.values[new]) if new else None}

    def op_proposal(self, request):
        view = self.proposals.get(request['proposal'])
        if view is None:
            raise s.Coded('absent')
        if view['state'] == 'pending' and self.answers:
            state = self.answers.pop(0)
            view['state'] = state
            if state in ('applied', 'declined'):
                view['decided'] = {'channel': 'telegram', 'decision': 'confirm' if state == 'applied' else 'decline',
                                   'at': '2026-10-16T05:02:00Z'}
            if state == 'applied':
                account = self.accounts[view['account']['id']]
                account['default'], account['default_confirmed'] = view['new_entry'], True
                view['applied'] = {'revision': account['revision'] + 1}
                if account['sync']['marked']:
                    view['sync'] = {'account': account['id'], 'path': account['path'], 'outcome': 'updated',
                                    'changed': {'password': True, 'fields': []},
                                    'versions': {'before': {'PASSWORD': 3, 'ACCOUNT': 1},
                                                 'after': {'PASSWORD': 4, 'ACCOUNT': 1}},
                                    'history_added': [], 'foreign_keys': [], 'marked': True, 'pending': False,
                                    'at': '2026-10-16T05:02:01Z'}
        return view

    def op_import(self, request):
        data = base64.b64decode(request['csv_b64'])
        digest = hashlib.sha256(data).hexdigest()
        rows = data.decode('utf-8').splitlines()[1:]
        refused = [{'row': n + 2, 'reason': 'field_count'} for n, row in enumerate(rows) if row.count(',') < 3]
        valid = len(rows) - len(refused)
        repeat = digest in self.imported
        counts = {'records': len(rows) + 1, 'rows_valid': valid, 'rows_refused': len(refused),
                  'accounts_new': 0 if repeat else valid, 'accounts_updated': 0, 'entries_new': 0 if repeat else valid,
                  'duplicates_skipped': valid if repeat else 0, 'notes_added': 0, 'provisional_defaults': 0,
                  'sites': {'https': valid, 'private_http': 0, 'public_http': 0, 'non_web': 0, 'invalid': 0}}
        answer = {'mode': request['mode'], 'reading': 'header', 'counts': counts, 'refused': refused,
                  'csv_sha256': digest, 'creates': [{'value': r} for r in rows]}   # the CLI must never print this
        if request['mode'] == 'apply':
            if request.get('preview_sha256') != digest:
                raise s.Coded('conflict')
            self.imported.add(digest)
            answer.update(changed=not repeat, generation=8)
        return answer

    def op_resolve(self, request):
        resolution = []
        for name in request['names']:
            needle = name.casefold()
            found = [self.brief(a) for a in self.accounts.values()
                     if any(needle in str(a[f]).casefold() for f in ('label', 'service', 'site', 'path'))
                     or any(needle in o.casefold() for o in a['origins'])]
            status = 'not_found' if not found else 'ok' if len(found) == 1 or request.get('all') else 'ambiguous'
            resolution.append({'name': name, 'status': status, 'accounts': found})
        return {'resolution': resolution}

    def op_sync(self, request):
        account = self.find(request['account'])
        outcome = self.sync_outcomes.get(account['id'], {'on': 'added', 'off': 'removed', 'now': 'unchanged'}[
            request['action']])
        return {'account': account['id'], 'path': account['path'], 'outcome': outcome,
                'changed': {'password': outcome in ('added', 'updated'), 'fields': ['label'] if outcome == 'updated'
                            else []},
                'versions': {'before': {'PASSWORD': None, 'ACCOUNT': None},
                             'after': {'PASSWORD': 1, 'ACCOUNT': 1} if outcome == 'added' else {'PASSWORD': None,
                                                                                                'ACCOUNT': None}},
                'history_added': [], 'foreign_keys': [], 'marked': request['action'] != 'off',
                'pending': outcome in api.SYNC_FAILURES, 'at': '2026-10-16T05:00:00Z'}

    def op_cert(self, request):
        view = self.accounts.get(request['account'])
        if view is None:
            raise s.Coded('absent')
        held = view['cert_exceptions']
        if request['action'] == 'accept':
            if any(e['host'] == request['host'] and e['sha256'] == request['sha256'] for e in held):
                raise s.Coded('exists')
            held.append({'host': request['host'], 'sha256': request['sha256'], 'error': request.get('error'),
                         'accepted_by': {'principal': self.principal}, 'accepted_at': '2026-10-16T05:00:00Z'})
            view['revision'] += 1
            return {'action': 'accept', 'account': view['path'], 'account_id': view['id'], 'host': request['host'],
                    'sha256': request['sha256'], 'exceptions': len(held), 'changed': True, 'values_emitted': False}
        kept = [e for e in held if e['host'] != request['host']]
        if len(kept) == len(held):
            raise s.Coded('not_found')
        removed = len(held) - len(kept)
        view['cert_exceptions'] = kept
        return {'action': 'revoke', 'account': view['path'], 'account_id': view['id'], 'host': request['host'],
                'removed': removed, 'exceptions': len(kept), 'changed': True, 'values_emitted': False}

    def op_audit(self, request):
        rows = [r for r in self.audit if request.get('account') in (None, r['account'])]
        return {'entries': rows[::-1][:request.get('limit', 100)]}


class Harness(unittest.TestCase):
    """om_secrets.main with a FakeBroker, a schema 4 catalog, this host and a kernel context the test chooses."""

    principal = api.OWNER

    def setUp(self):
        self.broker = FakeBroker(self.principal)
        self.e1, self.e2, self.e3 = self.broker.add(DEMO_ID, DEMO, 'Demo', (OLD, NEW, THIRD), username='demo-user',
                                                    site='https://example.com', origins=('https://example.com',))
        self.broker.add(OTHER_ID, OTHER, 'Example', (), site='https://example.test',
                        origins=('https://example.test',))
        self.now = 1000.0
        self.slept = []
        for target, name, value in ((s, 'require_host', Mock()), (s, 'protected_json', Mock(return_value=pm_catalog())),
                                    (api, 'call', self.broker), (cli, 'sleep', self.tick),
                                    (cli, 'clock', lambda: self.now),
                                    (cli, 'caller', lambda: self.broker.principal),
                                    (s.resource, 'setrlimit', Mock())):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tick(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def as_(self, principal):
        self.broker.principal = principal

    @staticmethod
    def stdin(data=b'', tty=False):
        stream = io.TextIOWrapper(io.BytesIO(data))
        stream.isatty = lambda: tty
        return stream

    def main(self, *argv, stdin=None, prompts=None):
        out, err = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err), patch('sys.stdin', stdin or self.stdin()), \
                patch.object(cli.getpass, 'getpass', side_effect=list(prompts or ())):
            try:
                code = s.main(list(argv))
            except SystemExit as e:          # an argparse usage error: exit 2, before any request
                code = e.code
        out.flush()
        return code, out.buffer.getvalue().decode('utf-8'), err.getvalue()

    def ops(self, start=0):
        return [r['operation'] + ('/' + r['action'] if r['operation'] == 'pm.write' else '')
                + ('/' + r['kind'] if r['operation'] == 'pm.propose' else '') for r in self.broker.requests[start:]]

    def writes(self):
        return [r for r in self.broker.requests if r['operation'] in ('pm.write', 'pm.propose', 'pm.sync')
                or (r['operation'] == 'pm.import' and r['mode'] == 'apply')]

    def assert_no_values(self, text):
        for marker in MARKERS:
            self.assertNotIn(marker, text)


# ---------- the 4.4 CLI, ported from test_password_manager.py (coordinator-approved, PES #149) ----------

class Cli44(unittest.TestCase):
    """The 4.4 verbs keep their syntax and exact requests. Where OD4/OD5 change the policy (agents now read and write;
    every context the broker serves gets pm.tree), the 4.4 restricted-context refusals became agent-path assertions."""

    def setUp(self):
        for target, value in ((s, 'require_host'),):
            patcher = patch.object(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(s, 'protected_json', return_value=pm_catalog())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.who = api.OWNER
        patcher = patch.object(cli, 'caller', side_effect=lambda: self.who)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.requests = []
        self.answers = {}

        def fake_call(request, *, exchange=None):
            self.requests.append(request)
            answer = self.answers.get(request['operation'])
            if isinstance(answer, Exception):
                raise answer
            return copy.deepcopy(answer) if answer is not None else {'ok': 'synthetic'}
        patcher = patch.object(api, 'call', side_effect=fake_call)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tree = {'source': {'store': 'local', 'store_id': 'synthetic', 'generation': 3, 'partition': 'prod',
                                'alias': 'password-manager'},
                     'fetched_at': '2026-01-01T00:00:00Z', 'base': 'present', 'complete': True, 'partial_reasons': [],
                     'foreign_keys': [], 'foreign_folders': [], 'unresolved_writes': [], 'proposals': [],
                     'accounts': [{'id': DEMO_ID, 'path': DEMO, 'status': 'ok', 'label': 'Demo', 'service': 'example',
                                   'username': 'demo-user', 'origins': ['https://example.com'], 'auth': 'password',
                                   'history': [{'id': E(1), 'source': 'owner', 'added_at': '2026-01-01T00:00:00Z',
                                                'default': True}],
                                   'default': E(1), 'default_confirmed': True,
                                   'record': {'id': 'x', 'label': 'Demo', 'service': 'example', 'username': 'demo-user',
                                              'origins': ['https://example.com'], 'auth': 'password'},
                                   'versions': {'ACCOUNT': 1, 'PASSWORD': 3}, 'has_password': True, 'has_totp': False,
                                   'names': ['EXAMPLE_DEMO', 'PERSONAL_EXAMPLE_DEMO'], 'short_unique': True}]}
        self.answers['pm.tree'] = self.tree

    @staticmethod
    def stdin(data, tty=False):
        stream = io.TextIOWrapper(io.BytesIO(data))
        stream.isatty = lambda: tty
        return stream

    def main(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err), patch('sys.stdin', stdin or self.stdin(b'')):
            try:
                code = s.main(list(argv))
            except SystemExit as e:          # an argparse usage error: exit 2, before any request
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_set_without_apply_is_a_plan_that_reads_nothing(self):
        for who, route in ((api.OWNER, 'direct'), (AGENT, 'proposal')):
            self.who = who
            with self.subTest(who=who), patch.object(cli.getpass, 'getpass') as prompt:
                code, out, _ = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD')
                self.assertEqual(code, 0)
                plan = json.loads(out)
                self.assertEqual((plan['mode'], plan['default_change']), ('plan', route))
                prompt.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_remove_without_apply_is_a_plan_that_sends_nothing(self):
        """DELTAB-15: `secrets remove` and `secrets account remove` without apply name the change and send no
        request, not even the read that resolves the name (test_cli.py relies on this test)."""
        for name, field in (('EXAMPLE_DEMO_TOTP_SEED', 'TOTP_SEED'), ('EXAMPLE_DEMO_PASSWORD', 'PASSWORD'),
                            ('PERSONAL_EXAMPLE_DEMO_USERNAME', 'USERNAME')):
            with self.subTest(name=name):
                code, out, err = self.main('remove', 'password-manager', name, '--acknowledge-unknown')
                self.assertEqual(code, 0, err)
                expected = {'mode': 'plan', 'verb': 'remove', 'alias': 'password-manager', 'name': name,
                            'field': field, 'value_from': None, 'values_emitted': False}
                if field == 'PASSWORD':
                    expected['default_change'] = 'direct'
                self.assertEqual(json.loads(out), expected)
        code, out, err = self.main('account', 'remove', 'password-manager', DEMO)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {'mode': 'plan', 'verb': 'account remove', 'values_emitted': False,
                                           'request': {'alias': 'password-manager', 'account': DEMO,
                                                       'action': 'remove_account'}})
        self.assertEqual(self.requests, [])

    def test_set_from_stdin_sends_the_exact_bytes(self):
        stdin = self.stdin(' exact value\n'.encode())
        self.answers['pm.write'] = {'action': 'set', 'account': DEMO, 'field': 'PASSWORD', 'revision': 4,
                                    'verified': True, 'values_emitted': False}
        code, out, err = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--stdin', '--expect-version', '3',
                                   'apply', stdin=stdin)
        self.assertEqual(code, 0, err)
        write = self.requests[-1]
        self.assertEqual({k: v for k, v in write.items() if k != 'value_b64'},
                         {'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                          'field': 'PASSWORD', 'expected_version': 3})
        self.assertEqual(base64.b64decode(write['value_b64']), b' exact value\n')
        self.assertEqual(json.loads(out)['mode'], 'applied')
        self.assertNotIn('exact value', out + err)

    def test_set_from_a_hidden_prompt_twice(self):
        tty = self.stdin(b'', tty=True)
        with patch.object(cli.getpass, 'getpass', side_effect=['synthetic', 'synthetic']):
            self.assertEqual(self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', 'apply', stdin=tty)[0], 0)
        self.assertEqual(base64.b64decode(self.requests[-1]['value_b64']), b'synthetic')
        self.requests.clear()
        with patch.object(cli.getpass, 'getpass', side_effect=['synthetic', 'different']):
            code, out, err = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', 'apply', stdin=tty)
        self.assertEqual(code, 3)
        self.assertEqual([r['operation'] for r in self.requests], ['pm.tree'])
        self.assertNotIn('synthetic', out + err)
        self.assertIn('differ', err)
        code, _, err = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', 'apply')      # no tty, no --stdin
        self.assertEqual(code, 3)
        self.assertIn('--stdin', err)

    def test_username_set_and_field_removal(self):
        stdin = self.stdin(b'new-user')
        self.main('set', 'password-manager', 'EXAMPLE_DEMO_USERNAME', '--stdin', 'apply', stdin=stdin)
        self.assertEqual(self.requests[-1]['action'], 'meta')
        self.assertEqual(self.requests[-1]['changes'], {'username': 'new-user'})
        self.main('remove', 'password-manager', 'EXAMPLE_DEMO_TOTP_SEED', '--acknowledge-unknown', 'apply')
        self.assertEqual(self.requests[-1], {'operation': 'pm.write', 'alias': 'password-manager', 'account': DEMO,
                                             'action': 'remove_field', 'field': 'TOTP_SEED', 'acknowledge_unknown': True})
        self.main('remove', 'password-manager', 'EXAMPLE_DEMO_USERNAME', 'apply')
        self.assertEqual(self.requests[-1]['changes'], {'username': None})
        for name in ('EXAMPLE_DEMO_ACCOUNT', 'EXAMPLE_DEMO', 'example_demo_password', 'EXAMPLE_DEMO_NOTE'):
            with self.subTest(name=name):
                self.assertEqual(self.main('set', 'password-manager', name, '--stdin', 'apply')[0], 3)

    def test_account_actions_build_exact_requests(self):
        self.main('account', 'add', 'password-manager', '/personal/example/demo', '--label', 'Demo', '--username',
                  'demo-user', '--origin', 'https://example.com', '--origin', 'https://login.example.com',
                  '--login-url', 'https://login.example.com/x', '--auth-method', 'password', '--totp-auto', 'yes',
                  '--site', 'https://example.com/login', 'apply')
        self.assertEqual(self.requests[-1], {
            'operation': 'pm.write', 'alias': 'password-manager', 'account': DEMO, 'action': 'add_account',
            'record': {'label': 'Demo', 'username': 'demo-user', 'origins': ['https://example.com', 'https://login.example.com'],
                       'login_url': 'https://login.example.com/x', 'auth': 'password', 'totp_auto': True,
                       'site': 'https://example.com/login'}})
        self.main('account', 'edit', 'password-manager', DEMO, '--label', 'New', '--clear', 'site', '--expect-version', '2', 'apply')
        self.assertEqual(self.requests[-1], {'operation': 'pm.write', 'alias': 'password-manager', 'account': DEMO,
                                             'action': 'meta', 'changes': {'label': 'New', 'site': None}, 'expected_version': 2})
        self.main('account', 'move', 'password-manager', DEMO, '--to', '/work/example/demo', 'apply')
        self.assertEqual(self.requests[-1]['to'], '/work/example/demo/')
        self.main('account', 'remove', 'password-manager-dev', DEMO, 'apply')
        self.assertEqual(self.requests[-1]['action'], 'remove_account')
        count = len(self.requests)
        for argv in (('edit', 'password-manager', DEMO, 'apply'), ('move', 'password-manager', DEMO, 'apply'),
                     ('remove', 'password-manager', DEMO, '--label', 'x', 'apply'),
                     ('add', 'password-manager', '/Bad/path/x', 'apply'), ('add', 'fixture', DEMO, 'apply'),
                     ('edit', 'password-manager', DEMO, '--label', 'x', '--clear', 'label', 'apply'),
                     # A note is a value now (R5, R13): never an argument, so the 4.4 --note is refused.
                     ('add', 'password-manager', DEMO, '--note', 'synthetic', 'apply'),
                     ('edit', 'password-manager', DEMO, '--clear', 'note', 'apply')):
            with self.subTest(argv=argv):
                self.assertNotEqual(self.main('account', *argv)[0], 0)
        self.assertEqual(len(self.requests), count)
        # --note is no option any more (its 4.4 parser is gone): a usage error that never repeats what followed it.
        code, out, err = self.main('account', 'add', 'password-manager', DEMO, '--note', 'synthetic', 'apply')
        self.assertEqual(code, 2)
        self.assertNotIn('synthetic', out + err)
        self.assertEqual(len(self.requests), count)
        code, out, _ = self.main('account', 'add', 'password-manager', DEMO, '--label', 'Demo')
        self.assertEqual((code, json.loads(out)['mode']), (0, 'plan'))
        self.assertEqual(len(self.requests), count)

    def test_tree_json_and_human_show_the_same_accounts(self):
        code, out, _ = self.main('tree', 'password-manager', '--json')
        self.assertEqual((code, json.loads(out)), (0, self.tree))
        code, out, _ = self.main('tree', 'password-manager')
        self.assertIn('demo/', out)
        self.assertIn('1 password entry · Default ' + E(1), out)
        self.assertIn('names: EXAMPLE_DEMO_<FIELD>, PERSONAL_EXAMPLE_DEMO_<FIELD>', out)
        # An agent gets the same pm.tree (OD4, R8); a partial one exits 1.
        self.who = AGENT
        self.answers['pm.tree'] = dict(self.tree, complete=False, partial_reasons=[{'reason': 'adoption_incomplete'}])
        code, out, _ = self.main('tree', 'password-manager')
        self.assertEqual(code, 1)
        self.assertIn('PARTIAL', out)
        self.assertEqual({r['operation'] for r in self.requests}, {'pm.tree'})

    def test_get_list_info_and_run_on_a_reserved_alias(self):
        self.answers['pm.get'] = {'value': ' exact\n'}
        stdout = io.TextIOWrapper(io.BytesIO())
        with patch('sys.stdout', stdout), patch.object(s.resource, 'setrlimit'):
            self.assertEqual(s.main(['get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD']), 0)
        self.assertEqual(stdout.buffer.getvalue(), b' exact\n')
        self.assertEqual(self.requests[-1], {'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_DEMO_PASSWORD'})
        self.answers['pm.accounts'] = {'accounts': [{k: v for k, v in self.tree['accounts'][0].items()
                                                     if k in ('id', 'path', 'label', 'service', 'username', 'origins',
                                                              'auth', 'has_password', 'has_totp', 'default')}]}
        code, out, _ = self.main('list', 'password-manager')
        self.assertEqual(json.loads(out)[0]['names'], ['EXAMPLE_DEMO', 'PERSONAL_EXAMPLE_DEMO'])
        code, out, _ = self.main('info', 'password-manager', 'EXAMPLE_DEMO_PASSWORD')
        self.assertEqual(json.loads(out)['record']['username'], 'demo-user')
        count = len(self.requests)
        self.assertEqual(self.main('run', 'password-manager', '--', '/usr/bin/true')[0], 3)
        self.assertEqual(len(self.requests), count)
        # 4.4 refused get and set here; an agent now reads values (OD4) and proposes a Default change (OD14).
        self.who = AGENT
        stdout = io.TextIOWrapper(io.BytesIO())
        with patch('sys.stdout', stdout), patch.object(s.resource, 'setrlimit'):
            self.assertEqual(s.main(['get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD']), 0)
        self.assertEqual(stdout.buffer.getvalue(), b' exact\n')
        self.answers['pm.propose'] = s.Coded('relay_unavailable')
        code, _, err = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--stdin', 'apply',
                                 stdin=self.stdin(b'synthetic'))
        self.assertEqual((code, err.strip()), (3, s.MESSAGES['relay_unavailable']))
        self.assertEqual([r['operation'] for r in self.requests[-2:]], ['pm.tree', 'pm.propose'])

    def test_refusals_print_a_fixed_message_never_a_value(self):
        for code in sorted(s.CODES):
            self.answers['pm.write'] = s.Coded(code, SENTINEL)
            stdin = self.stdin(SENTINEL.encode())
            with self.subTest(code=code):
                status, out, err = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--stdin', 'apply', stdin=stdin)
                self.assertEqual((status, err.strip()), (3, s.MESSAGES[code]))
                self.assertNotIn(SENTINEL, out + err)
        self.assertEqual(set(s.MESSAGES), set(s.CODES))
        self.answers['pm.tree'] = s.Coded('not_bound')
        self.assertIn('not bound', self.main('tree', 'password-manager')[2])


# ---------- reads ----------

class Reads(Harness):
    def test_tree_distinguishes_changes_since_restore_from_a_verified_backup(self):
        reply = self.broker.op_tree({'alias': 'password-manager'})
        reply['backup'] = {'generation': 7, 'backed_up_generation': None, 'pending_changes': 2,
                           'backup_warning': 'Changes counted from restore. No verified backup at this destination.'}
        with patch.object(self.broker, 'op_tree', return_value=reply):
            code, out, _ = self.main('tree', 'password-manager')
        self.assertEqual(code, 0)
        self.assertIn(reply['backup']['backup_warning'], out)
        self.assertIn('changes not backed up: 2', out)
        self.assertNotIn('never backed up', out)

    def test_get_by_name_entry_and_field(self):
        code, out, _ = self.main('get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD')
        self.assertEqual((code, out), (0, OLD))
        code, out, _ = self.main('get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--entry', self.e2)
        self.assertEqual((code, out), (0, NEW))
        self.assertEqual(self.broker.requests[-1]['entry'], self.e2)
        self.broker.notes[DEMO_ID] = NOTE
        code, out, _ = self.main('get', 'password-manager', DEMO, '--field', 'NOTE')
        self.assertEqual((code, out), (0, NOTE))
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.get', 'alias': 'password-manager',
                                                    'account': DEMO, 'field': 'NOTE'})
        code, out, _ = self.main('get', 'password-manager', DEMO_ID, '--field', 'PASSWORD', '--entry', self.e3)
        self.assertEqual((code, out), (0, THIRD))
        count = len(self.broker.requests)
        for argv in (('EXAMPLE_DEMO',), ('EXAMPLE_DEMO_PASSWORD', '--entry', 'e1'), ('EXAMPLE_DEMO', '--field', 'NOTE'),
                     (DEMO, '--field', 'SECRET')):
            with self.subTest(argv=argv):
                self.assertNotEqual(self.main('get', 'password-manager', *argv)[0], 0)
        self.assertEqual(len(self.broker.requests), count)
        code, out, err = self.main('get', 'password-manager', 'EXAMPLE_TEST_USER1_PASSWORD')
        self.assertEqual((code, out, err.strip()), (3, '', s.MESSAGES['absent']))

    def test_search_show_audit_removed_and_proposal_show_never_print_values(self):
        self.broker.notes[DEMO_ID] = NOTE
        self.broker.accounts[DEMO_ID]['has_note'] = True
        code, out, _ = self.main('search', 'password-manager', 'NOTE-7q')
        self.assertEqual(code, 0)
        self.assertIn(DEMO, out)
        self.assertIn('matched: note', out)
        self.assertIn('has a note (read it with omctl secrets get password-manager ' + DEMO + ' --field NOTE)', out)
        self.assert_no_values(out)
        code, out, _ = self.main('search', 'password-manager', 'example', '--json')
        self.assertEqual([bool(a['has_note']) for a in json.loads(out)['accounts']].count(True), 1)
        self.assertEqual(len(json.loads(out)['accounts']), 2)
        self.assert_no_values(out)
        code, out, _ = self.main('show', 'password-manager', 'EXAMPLE_DEMO')
        self.assertEqual(code, 0)
        for text in (self.e1 + '  Default', self.e2, self.e3, 'Password history (3)', 'Sync to Infisical: not marked'):
            self.assertIn(text, out)
        self.assert_no_values(out)
        code, out, _ = self.main('show', 'password-manager', DEMO_ID, '--json')
        self.assertEqual(json.loads(out)['account']['id'], DEMO_ID)
        self.assert_no_values(out)
        self.main('note', 'password-manager', DEMO, '--stdin', 'apply', stdin=self.stdin(NOTE.encode()))
        code, out, _ = self.main('audit', 'password-manager', 'EXAMPLE_DEMO', '--limit', '5')
        self.assertEqual(code, 0)
        self.assertIn('pm.write note', out)
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.audit', 'alias': 'password-manager',
                                                    'account': DEMO_ID, 'limit': 5})
        self.assertNotEqual(self.main('audit', 'password-manager', '--limit', '0')[0], 0)
        code, out, _ = self.main('removed', 'password-manager')
        self.assertIn('Nothing removed', out)
        self.assertEqual(self.main('search', 'password-manager', 'x' * 201)[0], 3)

    def test_tree_explains_an_unbound_backup(self):
        reply = self.broker.op_tree({'alias': 'password-manager'})
        reply['backup'] = {'generation': 7, 'backed_up_generation': None, 'pending_changes': None,
                           'backup_warning': 'The last backup is not bound to the current destination.'}
        with patch.object(self.broker, 'op_tree', return_value=reply):
            code, out, _ = self.main('tree', 'password-manager')
        self.assertEqual(code, 0)
        self.assertIn(reply['backup']['backup_warning'], out)

    def test_tree_human_shows_entries_sync_proposals_and_backup(self):
        self.broker.accounts[DEMO_ID]['default_confirmed'] = False
        self.broker.accounts[DEMO_ID]['sync'] = {'marked': True, 'state': 'pending', 'last': None}
        self.as_(AGENT)
        self.main('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--wait', '0', 'apply')
        code, out, _ = self.main('tree', 'password-manager')
        self.assertEqual(code, 0)
        for text in ('3 password entries · Default ' + self.e1 + ' (Default not confirmed)', 'sync pending',
                     'pending Default proposal p', 'changes not backed up: 2'):
            self.assertIn(text, out)
        self.assert_no_values(out)


# ---------- the owner's direct changes ----------

class OwnerChanges(Harness):
    def test_default_switch_is_one_direct_write(self):
        code, out, _ = self.main('default', 'password-manager', 'EXAMPLE_DEMO', self.e2)
        plan = json.loads(out)
        self.assertEqual((code, plan['route'], plan['request'], plan['old_entry']),
                         (0, 'direct', {'action': 'set_default', 'entry': self.e2}, self.e1))
        self.assertEqual(self.writes(), [])
        code, out, _ = self.main('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--expect-version', '1', 'apply')
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.write', 'alias': 'password-manager',
                                                    'account': DEMO, 'action': 'set_default', 'entry': self.e2,
                                                    'expected_version': 1})
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], self.e2)
        self.assertNotIn('pm.propose', self.ops())
        self.assert_no_values(out)
        code, out, _ = self.main('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, 'apply')
        self.assertEqual((code, json.loads(out)['mode']), (0, 'unchanged'))

    def test_a_provisional_default_is_confirmed_by_naming_it(self):
        self.broker.accounts[DEMO_ID]['default_confirmed'] = False
        code, _, _ = self.main('default', 'password-manager', DEMO, self.e1, 'apply')
        self.assertEqual((code, self.broker.requests[-1]['action'], self.broker.requests[-1]['entry']),
                         (0, 'set_default', self.e1))
        self.assertTrue(self.broker.accounts[DEMO_ID]['default_confirmed'])

    def test_password_add_as_default_and_set_password(self):
        code, out, _ = self.main('password', 'add', 'password-manager', 'EXAMPLE_DEMO', '--default')
        self.assertEqual(json.loads(out)['request'], {'action': 'add_entry', 'as_default': True})
        code, out, _ = self.main('password', 'add', 'password-manager', 'EXAMPLE_DEMO', '--stdin', '--default', 'apply',
                                 stdin=self.stdin(TYPED.encode()))
        self.assertEqual(code, 0)
        write = self.broker.requests[-1]
        self.assertEqual((write['action'], write['as_default'], api.from_b64(write['value_b64'])),
                         ('add_entry', True, TYPED))
        self.assertEqual(self.broker.values[self.broker.accounts[DEMO_ID]['default']], TYPED)
        self.assert_no_values(out)
        code, out, _ = self.main('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--stdin', 'apply',
                                 stdin=self.stdin(NEW.encode()))
        self.assertEqual((code, self.broker.accounts[DEMO_ID]['default']), (0, self.e2))
        self.assertNotIn('pm.propose', self.ops())

    def test_removing_the_default_needs_a_successor_while_others_remain(self):
        count = len(self.broker.requests)
        code, _, err = self.main('password', 'remove', 'password-manager', 'EXAMPLE_DEMO', self.e1, 'apply')
        self.assertEqual(code, 3)
        self.assertIn('--successor', err)
        self.assertEqual(self.writes(), [])
        code, _, _ = self.main('password', 'remove', 'password-manager', 'EXAMPLE_DEMO', self.e1, '--successor', self.e3,
                               'apply')
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.write', 'alias': 'password-manager', 'account': DEMO,
                                                    'action': 'remove_entry', 'entry': self.e1, 'successor': self.e3})
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], self.e3)
        code, _, _ = self.main('remove', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--successor', self.e2, 'apply')
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.write', 'alias': 'password-manager', 'account': DEMO,
                                                    'action': 'remove_field', 'field': 'PASSWORD', 'successor': self.e2})
        self.assertNotIn('pm.propose', self.ops(count))


# ---------- an agent's Default changes (OD14) ----------

class AgentProposals(Harness):
    principal = AGENT

    def propose(self, *argv, stdin=None, answers=(), wait=None):
        self.broker.answers = list(answers)
        extra = ('--wait', str(wait)) if wait is not None else ()
        return self.main(*argv, *extra, 'apply', stdin=stdin)

    def assert_labelled(self, out, old, new):
        self.assertIn('old (current Default): ' + cli.shown_value(old, 'none: the account has no Default yet'), out)
        self.assertIn('new (proposed Default): ' + cli.shown_value(new, 'none: the account keeps no password'), out)
        self.assertRegex(out, r'proposal p[0-9a-f]{16}')
        self.assertIn('expires at 2026-10-16T05:15:00Z', out)
        self.assertIn('OS asked the owner in Telegram', out)

    def assert_no_direct_default_write(self, first_password=()):
        """No pm.write an agent sends changes a Default; `first_password` lists accounts that had no password."""
        for request in self.broker.requests:
            if request['operation'] == 'pm.write':
                self.assertNotIn(request['action'], ('set_default', 'remove_field'))
                self.assertNotIn('as_default', request)
                if request['action'] == 'set' and request.get('field') == 'PASSWORD':
                    self.assertIn(request['account'], first_password)

    def test_each_kind_of_default_change_is_proposed_with_labelled_plaintext(self):
        cases = [
            ('switch', ('default', 'password-manager', 'EXAMPLE_DEMO', self.e2), None, OLD, NEW),
            ('add_default', ('password', 'add', 'password-manager', 'EXAMPLE_DEMO', '--stdin', '--default'), TYPED, OLD,
             TYPED),
            ('add_default', ('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--stdin'), TYPED + '-b', OLD,
             TYPED + '-b'),
            ('remove_default', ('remove', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--successor', self.e3), None,
             OLD, THIRD),
            ('remove_default', ('password', 'remove', 'password-manager', DEMO, self.e1, '--successor', self.e2), None,
             OLD, NEW),
        ]
        for kind, argv, typed, old, new in cases:
            with self.subTest(kind=kind, argv=argv[:2]):
                self.broker.proposals.clear()
                start = len(self.broker.requests)
                code, out, err = self.propose(*argv, stdin=self.stdin(typed.encode()) if typed else None,
                                              answers=['pending', 'applied'])
                self.assertEqual(code, 0, err)
                self.assert_labelled(out, old, new)
                self.assertIn('Outcome: applied. The owner confirmed in Telegram', out)
                propose = [r for r in self.broker.requests[start:] if r['operation'] == 'pm.propose']
                self.assertEqual([p['kind'] for p in propose], [kind])
                self.assertEqual(self.broker.accounts[DEMO_ID]['default'], self.broker.proposals[
                    next(iter(self.broker.proposals))]['new_entry'])
                self.broker.accounts[DEMO_ID]['default'] = self.e1      # back to the fixture's Default
        self.assert_no_direct_default_write()

    def test_an_account_without_site_text_is_named_by_its_first_origin_as_the_relay_names_it(self):
        # Integration (PES #149 W7): pm.propose's account names the site text only, which an adopted or CLI-made
        # account leaves empty; the relay shows the owner the site or the first origin, so the agent shows the same.
        self.broker.accounts[DEMO_ID]['site'] = ''
        code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, answers=['applied'])
        self.assertEqual(code, 0)
        self.assertIn('Account: Demo — https://example.com, user demo-user (' + DEMO + ')', out)
        code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e1, '--json',
                                    answers=['applied'])
        self.assertEqual(json.loads(out)['account']['origins'], ['https://example.com'])

    def test_a_provisional_default_is_confirmed_or_replaced(self):
        self.broker.accounts[DEMO_ID]['default_confirmed'] = False
        code, out, _ = self.main('default', 'password-manager', DEMO, self.e1)
        self.assertEqual((json.loads(out)['route'], json.loads(out)['kind']), ('proposal', 'confirm_provisional'))
        code, out, _ = self.propose('default', 'password-manager', DEMO, self.e1, answers=['applied'])
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.requests[-2], {'operation': 'pm.propose', 'alias': 'password-manager',
                                                    'account': DEMO, 'kind': 'confirm_provisional'})
        self.assertIn('provisional (Default not confirmed)', out)
        self.broker.accounts[DEMO_ID]['default_confirmed'] = False
        self.propose('default', 'password-manager', DEMO, self.e3, answers=['declined'])
        self.assertEqual(self.broker.requests[-2]['entry'], self.e3)

    def test_each_outcome_has_its_exit_code(self):
        for answers, state, code_ in ((['declined'], 'declined', 5), (['expired'], 'expired', 6),
                                      (['stale'], 'stale', 7), (['undelivered'], 'undelivered', 8),
                                      (['pending'] * 200, 'pending', 4)):
            with self.subTest(state=state):
                self.broker.proposals.clear()
                self.slept.clear()
                code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, answers=answers)
                self.assertEqual(code, code_)
                self.assertIn('Outcome: ' + ('still pending' if state == 'pending' else state), out)
                self.assertEqual(self.broker.accounts[DEMO_ID]['default'], self.e1)
        # The wait is bounded: 300 s by default, read every POLL_SECONDS, never a second proposal.
        self.assertEqual(sum(self.slept), cli.DEFAULT_WAIT)
        self.assertEqual(self.ops().count('pm.propose/switch'), 5)
        self.assertIn('omctl secrets proposal wait password-manager p', out)

    def test_wait_zero_returns_at_once_and_proposal_wait_follows_up(self):
        code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, wait=0)
        self.assertEqual((code, self.slept), (4, []))
        self.assertNotIn('pm.proposal', self.ops())
        proposal = re.search(r'p[0-9a-f]{16}', out).group(0)
        self.broker.answers = ['pending', 'applied']
        code, out, _ = self.main('proposal', 'wait', 'password-manager', proposal, '--wait', '60')
        self.assertEqual(code, 0)
        self.assertIn('Outcome: applied', out)
        self.assert_no_values(out)
        code, out, _ = self.main('proposal', 'show', 'password-manager', proposal, '--json')
        self.assertEqual((code, json.loads(out)['state']), (0, 'applied'))
        self.assertEqual(self.main('proposal', 'show', 'password-manager', 'p123')[0], 3)
        self.assertEqual(self.main('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--wait', '901', 'apply')[0], 3)

    def test_json_carries_both_values_once_after_the_wait(self):
        self.broker.accounts[DEMO_ID]['sync'] = {'marked': True, 'state': 'synced', 'last': None}
        code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--json',
                                    answers=['applied'])
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((data['mode'], data['outcome'], data['values_emitted']), ('proposed', 'applied', True))
        self.assertEqual(data['old'], {'label': 'old (current Default)', 'entry': self.e1, 'value': OLD})
        self.assertEqual(data['new'], {'label': 'new (proposed Default)', 'entry': self.e2, 'value': NEW})
        self.assertEqual(data['proposal']['sync']['outcome'], 'updated')

    def test_a_read_failure_during_the_wait_keeps_what_was_shown(self):
        self.broker.refuse['pm.proposal'] = 'unavailable'
        code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--json')
        data = json.loads(out)
        self.assertEqual((code, data['outcome'], data['code'], data['new']['value']), (3, 'unknown', 'unavailable', NEW))
        self.broker.proposals.clear()
        code, out, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2)
        self.assertEqual(code, 3)
        self.assertIn('It may still be pending: omctl secrets proposal wait', out)
        # busy only means a write holds the lock (perhaps the confirmation): the wait reads again.
        self.broker.proposals.clear()
        self.broker.refuse.clear()
        calls = {'n': 0}
        original = self.broker.op_proposal

        def busy_once(request):
            calls['n'] += 1
            if calls['n'] == 1:
                raise s.Coded('busy')
            return original(request)
        self.broker.op_proposal = busy_once
        code, _, _ = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, answers=['applied'])
        self.assertEqual(code, 0)

    def test_refusals_are_reported_and_never_retried(self):
        for code_ in ('proposal_pending', 'relay_unavailable', 'too_long', 'confirmation_required', 'proposal_stale'):
            with self.subTest(code=code_):
                self.broker.refuse['pm.propose'] = code_
                start = len(self.broker.requests)
                code, out, err = self.propose('default', 'password-manager', 'EXAMPLE_DEMO', self.e2)
                self.assertEqual((code, err.strip()), (3, s.MESSAGES[code_]))
                self.assertEqual(self.ops(start), ['pm.tree', 'pm.propose/switch'])
                self.assert_no_values(out + err)

    def test_other_changes_need_no_confirmation(self):
        code, out, _ = self.main('password', 'add', 'password-manager', 'EXAMPLE_DEMO', '--stdin', 'apply',
                                 stdin=self.stdin(TYPED.encode()))
        self.assertEqual((code, self.ops()[-1]), (0, 'pm.write/add_entry'))
        self.assertNotIn('as_default', self.broker.requests[-1])
        code, out, _ = self.main('password', 'remove', 'password-manager', 'EXAMPLE_DEMO', self.e3, 'apply')
        self.assertEqual((code, self.ops()[-1]), (0, 'pm.write/remove_entry'))
        # The first password of an account without one is no Default change (R4), whichever verb gives it.
        self.broker.add('55555555-5555-4555-8555-555555555555', '/web/empty/user1/', 'Empty', ())
        code, out, _ = self.main('set', 'password-manager', 'EXAMPLE_TEST_USER1_PASSWORD', '--stdin', 'apply',
                                 stdin=self.stdin(TYPED.encode()))
        self.assertEqual((code, self.ops()[-1]), (0, 'pm.write/set'))
        self.assertEqual(self.broker.values[self.broker.accounts[OTHER_ID]['default']], TYPED)
        code, out, _ = self.main('password', 'add', 'password-manager', '/web/empty/user1/', '--stdin', '--default',
                                 'apply', stdin=self.stdin(THIRD.encode()))
        self.assertEqual((code, self.ops()[-1]), (0, 'pm.write/add_entry'))
        self.assertNotIn('as_default', self.broker.requests[-1])
        self.assertNotIn('pm.propose', self.ops())
        self.assert_no_direct_default_write(first_password=(OTHER,))
        self.assert_no_values(out)


# ---------- the remaining verbs, plan then apply ----------

class Verbs(Harness):
    def test_plans_change_nothing(self):
        self.broker.removed.append({'item': 'r' + '0' * 15 + '1', 'kind': 'entry', 'account': self.broker.brief(
            self.broker.accounts[DEMO_ID]), 'entry': {'id': E(9)}, 'removed_at': 'x', 'removed_by': {}, 'purge_after': 'y'})
        with tempfile.TemporaryDirectory() as folder:
            csv = pathlib.Path(folder, 'passwords.csv')
            csv.write_bytes(b'name,url,username,password\nExample,https://example.test,user1,' + THIRD.encode() + b'\n')
            plans = [('password', 'add', 'password-manager', 'EXAMPLE_DEMO'),
                     ('password', 'remove', 'password-manager', 'EXAMPLE_DEMO', self.e2),
                     ('default', 'password-manager', 'EXAMPLE_DEMO', self.e2),
                     ('note', 'password-manager', 'EXAMPLE_DEMO'), ('note', 'password-manager', DEMO, '--clear-note'),
                     ('restore', 'password-manager', 'r' + '0' * 15 + '1'),
                     ('import', 'password-manager', str(csv)), ('sync', 'on', 'password-manager', 'example'),
                     ('sync', 'off', 'password-manager', 'demo'), ('sync', 'now', 'password-manager', 'demo'),
                     ('account', 'add', 'password-manager', '/web/new/user1/', '--with-password'),
                     ('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD'), ('remove', 'password-manager',
                                                                            'EXAMPLE_DEMO_TOTP_SEED')]
            for principal in (api.OWNER, AGENT):
                self.as_(principal)
                for argv in plans:
                    with self.subTest(principal=principal, argv=argv):
                        code, out, err = self.main(*argv)
                        self.assertIn(code, (0, 1), err)
                        self.assertIn('plan', out.lower())
                        self.assert_no_values(out + err)
        self.assertEqual(self.writes(), [])

    def test_note_set_and_clear(self):
        code, out, _ = self.main('note', 'password-manager', 'EXAMPLE_DEMO', 'apply', stdin=self.stdin(tty=True),
                                 prompts=[NOTE, NOTE])
        self.assertEqual(code, 0)
        self.assertEqual(api.from_b64(self.broker.requests[-1]['note_b64'], api.MAX_NOTE), NOTE)
        self.assertEqual(self.broker.notes[DEMO_ID], NOTE)
        self.main('note', 'password-manager', 'EXAMPLE_DEMO', '--clear-note', 'apply')
        self.assertIsNone(self.broker.requests[-1]['note_b64'])
        self.assertNotIn(DEMO_ID, self.broker.notes)
        code, _, _ = self.main('note', 'password-manager', 'EXAMPLE_DEMO', '--stdin', 'apply',
                               stdin=self.stdin(b'x' * (api.MAX_NOTE + 1)))
        self.assertEqual(code, 3)
        self.assertEqual(self.main('note', 'password-manager', DEMO, '--stdin', '--clear-note', 'apply')[0], 3)

    def test_remove_and_restore(self):
        self.as_(AGENT)
        self.main('password', 'remove', 'password-manager', 'EXAMPLE_DEMO', self.e2, 'apply')
        self.main('account', 'remove', 'password-manager', OTHER, 'apply')
        code, out, _ = self.main('removed', 'password-manager', '--json')
        items = json.loads(out)['items']
        self.assertEqual([i['kind'] for i in items], ['entry', 'account'])
        self.broker.op_write = lambda request: {'action': request['action'], 'account': request['account'],
                                                'changed': True, 'verified': True, 'values_emitted': False}
        code, out, _ = self.main('restore', 'password-manager', items[1]['item'])
        self.assertEqual(json.loads(out)['request'], {'action': 'restore', 'account': OTHER_ID,
                                                      'item': items[1]['item']})
        code, out, _ = self.main('restore', 'password-manager', items[0]['item'], 'apply')
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.write', 'alias': 'password-manager',
                                                    'account': DEMO_ID, 'action': 'restore', 'item': items[0]['item']})
        self.assertEqual(self.main('restore', 'password-manager', 'r' + 'f' * 16, 'apply')[2].strip(),
                         s.MESSAGES['absent'])

    def test_the_owner_purges_the_items_named_or_all_the_plan_listed(self):
        """4.5.0 reviews F11 and E3: secrets purge, the owner only (the broker refuses everyone else). --all apply needs
        the plan's digest, so it never purges an item removed after the owner looked."""
        self.main('password', 'remove', 'password-manager', 'EXAMPLE_DEMO', self.e2, 'apply')
        self.main('account', 'remove', 'password-manager', OTHER, 'apply')
        items = json.loads(self.main('removed', 'password-manager', '--json')[1])['items']
        ids = [i['item'] for i in items]
        code, out, _ = self.main('purge', 'password-manager', ids[0])
        plan = json.loads(out)
        self.assertEqual((code, plan['mode'], [i['item'] for i in plan['items']]), (0, 'plan', [ids[0]]))
        self.assertIn('can never be restored', plan['note'])
        self.main('purge', 'password-manager', ids[0], 'apply')
        self.assertEqual(self.broker.requests[-1], {'operation': 'pm.purge', 'alias': 'password-manager',
                                                    'items': [ids[0]]})
        # --all: the plan's digest binds apply to exactly the items it listed.
        plan = json.loads(self.main('purge', 'password-manager', '--all')[1])
        self.assertEqual([i['item'] for i in plan['items']], [ids[1]])
        self.assertIn('--all --digest ' + plan['digest'] + ' apply', plan['apply'])
        self.broker.removed = self.broker.removed + [dict(items[0], item='r' + 'e' * 16)]   # removed after the plan
        code, out, err = self.main('purge', 'password-manager', '--all', '--digest', plan['digest'], 'apply')
        self.assertNotEqual(code, 0)
        self.assertIn('not the ones your plan listed', out + err)
        self.assertNotEqual(self.broker.requests[-1]['operation'], 'pm.purge', 'nothing was sent')
        self.assertNotEqual(self.main('purge', 'password-manager', '--all', 'apply')[0], 0, 'the digest is required')
        plan = json.loads(self.main('purge', 'password-manager', '--all')[1])
        self.assertEqual(self.main('purge', 'password-manager', '--all', '--digest', plan['digest'], 'apply')[0], 0)
        self.assertEqual(sorted(self.broker.requests[-1]['items']), sorted([ids[1], 'r' + 'e' * 16]))
        for wrong in (('purge', 'password-manager'), ('purge', 'password-manager', ids[1], '--all'),
                      ('purge', 'password-manager', 'not-an-item'), ('purge', 'password-manager', ids[1], ids[1])):
            with self.subTest(argv=wrong):
                self.assertNotEqual(self.main(*wrong)[0], 0)
        self.as_(AGENT)
        self.broker.removed = list(items)
        code, out, err = self.main('purge', 'password-manager', ids[0], 'apply')
        self.assertEqual((code, json.loads(out)['purged']), (0, [ids[0]]))

    def test_account_add_with_its_first_password(self):
        self.as_(AGENT)
        code, out, _ = self.main('account', 'add', 'password-manager', '/web/new-site/user1/', '--label', 'New',
                                 '--with-password', '--stdin', 'apply', stdin=self.stdin(TYPED.encode()))
        self.assertEqual(code, 0)
        request = self.broker.requests[-1]
        self.assertEqual((request['action'], api.from_b64(request['value_b64'])), ('add_account', TYPED))
        self.assertNotEqual(self.main('account', 'add', 'password-manager', '/web/x/y/', '--stdin', 'apply')[0], 0)
        self.assertNotEqual(self.main('account', 'edit', 'password-manager', DEMO, '--with-password', 'apply')[0], 0)
        self.assert_no_values(out)


class Import(Harness):
    principal = AGENT

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.csv = self.folder / 'passwords.csv'
        self.data = ('name,url,username,password,note\nExample,https://example.test,user1,"' + OLD.replace('"', '""')
                     + '",' + NOTE.replace('\n', ' ') + '\nbroken row\n').encode()
        self.csv.write_bytes(self.data)

    def test_preview_then_apply_binds_the_same_bytes(self):
        code, out, _ = self.main('import', 'password-manager', str(self.csv))
        digest = hashlib.sha256(self.data).hexdigest()
        self.assertEqual(code, 1)                     # a refused row
        self.assertIn('refused rows: 3 (field_count)', out)
        self.assertIn('--sha256 ' + digest + ' apply', out)
        self.assertIn('Delete the exported CSV', out)
        self.assertNotIn('erased', out)
        self.assert_no_values(out)
        self.assertEqual(self.ops(), ['pm.import'])
        self.assertEqual(self.broker.requests[0]['mode'], 'preview')
        code, out, _ = self.main('import', 'password-manager', str(self.csv), '--sha256', digest, '--json', 'apply')
        data = json.loads(out)
        preview, applied = self.broker.requests[-2:]
        self.assertEqual((preview['mode'], applied['mode']), ('preview', 'apply'))
        self.assertEqual(base64.b64decode(applied['csv_b64']), self.data)
        self.assertEqual(applied['csv_b64'], preview['csv_b64'])
        self.assertEqual(applied['preview_sha256'], digest)
        self.assertEqual((data['mode'], data['file_sha256'], data['result']['changed']), ('applied', digest, True))
        self.assertNotIn('creates', json.dumps(data))
        self.assert_no_values(out)
        # The same file again changes nothing.
        code, out, _ = self.main('import', 'password-manager', str(self.csv), '--json', 'apply')
        self.assertEqual(json.loads(out)['result']['changed'], False)

    def test_a_changed_file_too_large_a_file_or_no_file_sends_nothing(self):
        code, _, err = self.main('import', 'password-manager', str(self.csv), '--sha256', '0' * 64, 'apply')
        self.assertEqual(code, 3)
        self.assertIn('changed since its plan', err)
        big = self.folder / 'big.csv'
        with open(big, 'wb') as f:
            f.truncate(api.MAX_CSV + 1)
        self.assertEqual(self.main('import', 'password-manager', str(big))[2].strip(), s.MESSAGES['too_large'])
        for path in (self.folder / 'missing.csv', self.folder):
            with self.subTest(path=path):
                code, _, err = self.main('import', 'password-manager', str(path))
                self.assertEqual(code, 3)
                self.assertIn('regular file', err)
        fifo = self.folder / 'fifo'
        os.mkfifo(fifo)
        self.assertEqual(self.main('import', 'password-manager', str(fifo))[0], 3)
        self.assertEqual(self.broker.requests, [])

    def test_a_preview_answer_for_other_bytes_is_refused(self):
        original = self.broker.op_import
        self.broker.op_import = lambda request: dict(original(request), csv_sha256='0' * 64)
        self.assertEqual(self.main('import', 'password-manager', str(self.csv), 'apply')[0], 3)
        self.assertEqual([r['mode'] for r in self.broker.requests], ['preview'])


class Sync(Harness):
    principal = AGENT

    def setUp(self):
        super().setUp()
        for n, (path, label, site) in enumerate((('/web/github-com/user1/', 'GitHub', 'https://github.com'),
                                                 ('/web/vercel-com/user1/', 'Vercel', 'https://vercel.com'),
                                                 ('/web/vercel-com/team/', 'Vercel team', 'https://vercel.com'),
                                                 ('/web/neon-tech/user1/', 'Neon', 'https://neon.tech'),
                                                 ('/web/unifi-lan/admin/', 'UniFi', 'http://unifi.lan'))):
            self.broker.add('44444444-4444-4444-8444-%012d' % n, path, label, (THIRD + str(n),), site=site,
                            origins=(site,))
        self.ids = {a['label']: a['id'] for a in self.broker.accounts.values()}

    def test_plan_resolves_names_ambiguous_and_missing(self):
        code, out, _ = self.main('sync', 'on', 'password-manager', 'github.com', 'vercel', 'neon', 'unifi', 'google')
        self.assertEqual(code, 1)
        self.assertIn('github.com → GitHub', out)
        self.assertIn('vercel → ambiguous, not included', out)
        self.assertIn('google → not found', out)
        self.assertIn('3 account(s) would get sync on', out)
        self.assertEqual(self.ops(), ['pm.resolve'])
        self.assertEqual(self.broker.requests[0]['names'], ['github.com', 'vercel', 'neon', 'unifi', 'google'])
        self.assertNotIn('all', self.broker.requests[0])
        code, out, _ = self.main('sync', 'on', 'password-manager', 'vercel', '--all', '--json')
        data = json.loads(out)
        self.assertEqual((code, len(data['accounts'])), (0, 2))
        self.assertIs(self.broker.requests[-1]['all'], True)

    def test_apply_gives_one_result_per_account_and_a_failure_stops_nothing(self):
        self.broker.sync_outcomes[self.ids['Neon']] = 'rate_limited'
        self.broker.refuse[('pm.sync', self.ids['UniFi'])] = 'refused'
        code, out, _ = self.main('sync', 'on', 'password-manager', 'github.com', 'vercel', 'neon', 'unifi', 'google',
                                 '--all', '--json', 'apply')
        data = json.loads(out)
        self.assertEqual(code, 1)
        outcomes = {r['path']: r['outcome'] for r in data['results']}
        self.assertEqual(outcomes, {'/web/github-com/user1/': 'added', '/web/vercel-com/user1/': 'added',
                                    '/web/vercel-com/team/': 'added', '/web/neon-tech/user1/': 'rate_limited',
                                    '/web/unifi-lan/admin/': 'refused'})
        self.assertEqual(self.ops().count('pm.sync'), 5)
        self.assertEqual([r['account'] for r in self.broker.requests if r['operation'] == 'pm.sync'],
                         [self.ids[k] for k in ('GitHub', 'Vercel', 'Vercel team', 'Neon', 'UniFi')])
        # A lost answer is that account's unknown outcome, never the end of the run.
        original = self.broker.op_sync

        def lost(request):
            if request['account'] == self.ids['GitHub']:
                raise s.Refusal('Broker returned an invalid response.')
            return original(request)
        self.broker.op_sync = lost
        self.broker.refuse.clear()
        self.broker.sync_outcomes.clear()
        code, out, _ = self.main('sync', 'now', 'password-manager', 'github.com', 'neon', 'apply')
        self.assertEqual(code, 1)
        self.assertIn('/web/github-com/user1/: unknown', out)
        self.assertIn('/web/neon-tech/user1/: unchanged', out)
        self.assertIn('1 of 2 account(s) done; 1 failed and stay pending.', out)
        self.broker.op_sync = original
        code, out, _ = self.main('sync', 'off', 'password-manager', 'github.com', 'apply')
        self.assertEqual((code, out.strip()), (0, '/web/github-com/user1/: removed\n1 of 1 account(s) done.'))


# ---------- refusals, values and syntax ----------

class Refusals(Harness):
    principal = AGENT

    def test_every_code_prints_its_fixed_message(self):
        self.assertEqual(set(s.MESSAGES), set(s.CODES))
        commands = (('default', 'password-manager', 'EXAMPLE_DEMO', E(2)), ('tree', 'password-manager'), ('search', 'password-manager', 'x'),
                    ('sync', 'on', 'password-manager', 'example', 'apply'))
        for code in sorted(api.CODES):
            for argv in commands:
                with self.subTest(code=code, verb=argv[0]):
                    self.broker.refuse = {op: code for op in ('pm.tree', 'pm.search', 'pm.resolve')}
                    status, out, err = self.main(*argv)
                    self.assertEqual((status, err.strip()), (3, s.MESSAGES[code]))
                    self.assertNotIn(SENTINEL, out + err)
        self.broker.refuse.clear()
        for code in sorted(api.CODES):
            with self.subTest(code=code, verb='propose'):
                self.broker.refuse = {'pm.propose': code}
                status, _, err = self.main('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, 'apply')
                self.assertEqual((status, err.strip()), (3, s.MESSAGES[code]))

    def test_a_request_over_its_bound_is_refused_before_it_is_sent(self):
        names = ['site-%03d' % n for n in range(400)]
        code, _, err = self.main('sync', 'on', 'password-manager', *names)
        self.assertEqual(code, 3)
        self.assertIn('Too many names', err)
        code, _, err = self.main('search', 'password-manager', 'x' * 200)
        self.assertEqual(code, 0)
        with patch.object(api, 'MAX_REQUEST', 100):
            code, _, err = self.main('search', 'password-manager', 'x' * 200)
        self.assertEqual((code, err.strip()), (3, s.MESSAGES['too_large']))
        self.assertEqual([r['query'] for r in self.broker.requests if r['operation'] == 'pm.search'], ['x' * 200])

    def test_not_bound_is_refused_before_any_request(self):
        with patch.object(s, 'protected_json', return_value=pm_catalog(('prod',))):
            for argv in (('tree', 'password-manager-dev'), ('get', 'password-manager-dev', 'EXAMPLE_DEMO_PASSWORD'),
                         ('default', 'password-manager-dev', 'X', E(1), 'apply'), ('sync', 'on', 'password-manager-dev',
                                                                                  'x', 'apply')):
                with self.subTest(argv=argv):
                    self.assertEqual(self.main(*argv)[2].strip(), s.MESSAGES['not_bound'])
        self.assertEqual(self.broker.requests, [])

    def test_an_argument_mistaken_for_a_value_is_never_echoed(self):
        for argv in (('set', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', SENTINEL, 'apply'),
                     ('password', 'add', 'password-manager', 'EXAMPLE_DEMO', '--password', SENTINEL, 'apply'),
                     ('note', 'password-manager', 'EXAMPLE_DEMO', SENTINEL), ('get', 'password-manager', SENTINEL, 'x'),
                     ('default', 'password-manager', 'EXAMPLE_DEMO', E(1), '--wait', SENTINEL)):
            with self.subTest(argv=argv[:2]):
                code, out, err = self.main(*argv)
                self.assertNotEqual(code, 0)
                self.assertNotIn(SENTINEL, out + err)
                self.assertEqual(code, 2)
                self.assertTrue(err.startswith('Incorrect arguments; see omctl help secrets '), err)
        self.assertEqual(self.writes(), [])


class Values(Harness):
    """No value in argv, a plan, an error or JSON other than get's and an agent's proposal (R13, PoD#18)."""

    def test_values_appear_only_in_get_and_the_agents_proposal(self):
        self.broker.notes[DEMO_ID] = NOTE
        self.broker.accounts[DEMO_ID]['has_note'] = True
        with tempfile.TemporaryDirectory() as folder:
            csv = pathlib.Path(folder, 'p.csv')
            csv.write_bytes(('name,url,username,password\nX,https://example.test,user1,' + THIRD + '\n').encode())
            battery = [
                (('tree', 'password-manager', '--json'), None, ()), (('tree', 'password-manager'), None, ()), (('list', 'password-manager'), None, ()),
                (('info', 'password-manager', 'EXAMPLE_DEMO'), None, ()),
                (('search', 'password-manager', 'demo', '--json'), None, ()), (('search', 'password-manager', 'demo'), None, ()),
                (('show', 'password-manager', 'EXAMPLE_DEMO', '--json'), None, ()),
                (('get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD'), None, ('old-7Q',)),
                (('get', 'password-manager', 'EXAMPLE_DEMO_NOTE'), None, ('note-7Q',)),
                (('set', 'password-manager', 'EXAMPLE_DEMO_TOTP_SEED', '--stdin', 'apply'), 'JBSWY3DP', ()),
                (('password', 'add', 'password-manager', 'EXAMPLE_DEMO', '--stdin', 'apply'), TYPED, ()),
                (('note', 'password-manager', 'EXAMPLE_DEMO', '--stdin', 'apply'), NOTE + 'x', ()),
                (('import', 'password-manager', str(csv), '--json', 'apply'), None, ()),
                (('import', 'password-manager', str(csv)), None, ()),
                (('sync', 'on', 'password-manager', 'demo', '--json', 'apply'), None, ()),
                (('audit', 'password-manager', '--json'), None, ()),
                (('default', 'password-manager', 'EXAMPLE_DEMO', self.e2), None, ()),
                (('default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--json', '--wait', '0', 'apply'), None,
                 'proposal'),
            ]
            for principal in (api.OWNER, AGENT):
                self.as_(principal)
                for argv, typed, allowed in battery:
                    self.broker.proposals.clear()
                    if allowed == 'proposal':
                        allowed = ('old-7Q', 'new-7Q') if principal == AGENT else ()
                    with self.subTest(principal=principal, argv=argv):
                        start = len(self.broker.requests)
                        typed_ = typed and typed + ('' if principal == api.OWNER else ' 2')   # never a duplicate
                        code, out, err = self.main(*argv, stdin=self.stdin(typed_.encode()) if typed_ else None)
                        self.assertIn(code, (0, 1, 4), err)
                        shown = {m for m in MARKERS if m in out + err}
                        self.assertLessEqual(shown, set(allowed))
                        if allowed:
                            self.assertEqual(shown, set(allowed))
                        for request in self.broker.requests[start:]:
                            # Values travel only as *_b64 fields of the request body, never as a name or argument.
                            bare = {k: v for k, v in request.items() if not k.endswith('_b64')}
                            self.assert_no_values(json.dumps(bare, ensure_ascii=False))
                        self.assertFalse(any(m in ' '.join(argv) for m in MARKERS))
                        self.broker.accounts[DEMO_ID]['default'] = self.e1

    def test_shown_values_survive_a_terminal_exactly(self):
        self.assertEqual(cli.shown_value('P@ss-1 #+>":)', 'x'), 'P@ss-1 #+>":)')
        for value in (' lead', 'trail ', 'tab\tin', 'bell\x07', 'rtl‮ltr', 'new\nline'):
            with self.subTest(value=value):
                text = cli.shown_value(value, 'x')
                self.assertEqual(json.loads(text.split('   (a JSON string')[0]), value)
        self.assertEqual(cli.shown_value(None, 'none: x'), '(none: x)')


class Syntax(Harness):
    """The 4.4 verbs, unchanged, and the new ones, through the real command line (registry, gate and dispatch)."""

    def run_cli(self, *words, stdin=b''):
        from omctl import cli as devbox
        out, err = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True), io.StringIO()
        with patch.object(devbox, 'detect_role', return_value='dev'), patch('sys.stdout', out), \
                patch('sys.stderr', err), patch('sys.stdin', self.stdin(stdin)):
            try:
                code = devbox.run(list(words))
            except SystemExit as e:
                code = e.code
        return code, out.buffer.getvalue().decode(), err.getvalue()

    def test_the_44_command_lines_still_run(self):
        commands = [
            (('secrets', 'tree', 'password-manager'), 0), (('secrets', 'tree', 'password-manager', '--json'), 0),
            (('secrets', 'get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD'), 0),
            (('secrets', 'list', 'password-manager'), 0), (('secrets', 'info', 'password-manager', 'EXAMPLE_DEMO_PASSWORD'), 0),
            (('secrets', 'set', 'password-manager', 'EXAMPLE_DEMO_TOTP_SEED', '--stdin', '--expect-version', '1',
              '--acknowledge-unknown', 'apply'), 0),
            (('secrets', 'remove', 'password-manager', 'EXAMPLE_DEMO_TOTP_SEED', '--acknowledge-unknown', 'apply'), 0),
            (('secrets', 'account', 'add', 'password-manager', '/web/new/user1/', '--label', 'New', '--username', 'u',
              '--origin', 'https://example.test', '--login-url', 'https://example.test/l', '--auth-method', 'password',
              '--idp-account', DEMO_ID, '--totp-auto', 'no', 'apply'), 0),
            (('secrets', 'account', 'edit', 'password-manager', DEMO, '--clear', 'login_url', '--expect-version', '3',
              'apply'), 0),
            (('secrets', 'account', 'move', 'password-manager', OTHER, '--to', '/web/moved/user1/', 'apply'), 0),
            (('secrets', 'account', 'remove', 'password-manager', '/web/moved/user1/', 'apply'), 0),
        ]
        for words, expected in commands:
            with self.subTest(words=words):
                code, out, err = self.run_cli(*words, stdin=b'JBSWY3DP')
                self.assertEqual(code, expected, err)
        actions = [r.get('action') for r in self.broker.requests if r['operation'] == 'pm.write']
        self.assertEqual(actions, ['set', 'remove_field', 'add_account', 'meta', 'move_account', 'remove_account'])

    def test_the_new_command_lines_run_and_plan_first(self):
        code, out, _ = self.run_cli('secrets', 'default', 'password-manager', 'EXAMPLE_DEMO', self.e2)
        self.assertEqual(code, 0)
        self.assertIn('PLAN ONLY: omctl secrets default', out)
        self.assertEqual(json.loads(out[out.index('{'):])['route'], 'direct')
        code, out, _ = self.run_cli('secrets', 'default', 'password-manager', 'EXAMPLE_DEMO', self.e2, '--wait', '0',
                                    'apply')
        self.assertEqual((code, self.broker.accounts[DEMO_ID]['default']), (0, self.e2))
        code, out, _ = self.run_cli('secrets', 'sync', 'now', 'password-manager', 'demo', 'example', '--all', '--json')
        self.assertEqual(json.loads(out)['mode'], 'plan')
        self.assertEqual(self.run_cli('secrets', 'proposal', 'show', 'password-manager', 'p' + '0' * 16, 'apply')[0], 2)
        self.assertEqual(self.run_cli('secrets', 'show', 'password-manager', DEMO, '--json')[0], 0)
        # The 4.4 --note is no option of secrets account now (only of tasks board step): a usage error, before any request.
        code, _, err = self.run_cli('secrets', 'account', 'add', 'password-manager', DEMO, '--note', 'x', 'apply')
        self.assertEqual(code, 2)
        self.assertEqual(err, 'error: --note is not supported for this operation\n\nRun: omctl help secrets account\n')
        self.assertEqual(self.writes()[-1]['action'], 'set_default')


# ---------- who is asking, adoption ----------

def der(tag, body):
    """One DER element."""
    n = len(body)
    length = bytes([n]) if n < 128 else bytes([0x80 | ((n.bit_length() + 7) // 8)]) + n.to_bytes((n.bit_length() + 7) // 8, 'big')
    return bytes([tag]) + length + body


def der_oid(text):
    parts = [int(x) for x in text.split('.')]
    out = bytes([40 * parts[0] + parts[1]])
    for part in parts[2:]:
        chunk = [part & 0x7f]
        part >>= 7
        while part:
            chunk.insert(0, 0x80 | (part & 0x7f))
            part >>= 7
        out += bytes(chunk)
    return der(0x06, out)


def synthetic_certificate(cn, *, issuer='Synthetic Test CA', names=(), ips=()):
    """A certificate-shaped DER for the plan's reader: a subject, an issuer, a validity and subjectAltName names. No
    key and no signature: nothing verifies it, and it is no secret."""
    import ipaddress

    def name(text):
        return der(0x30, der(0x31, der(0x30, der_oid('2.5.4.3') + der(0x0c, text.encode()))) +
                   der(0x31, der(0x30, der_oid('2.5.4.10') + der(0x0c, b'Example Devices'))))
    alg = der(0x30, der_oid('1.2.840.113549.1.1.11') + b'\x05\x00')
    san = der(0x30, b''.join(der(0x82, n.encode()) for n in names)
              + b''.join(der(0x87, ipaddress.ip_address(i).packed) for i in ips))
    extensions = der(0xa3, der(0x30, der(0x30, der_oid('2.5.29.17') + der(0x04, san))))
    tbs = der(0x30, der(0xa0, der(0x02, b'\x02')) + der(0x02, b'\x01') + alg + name(issuer)
              + der(0x30, der(0x17, b'261016000000Z') + der(0x18, b'20271016000000Z')) + name(cn)
              + der(0x30, alg + der(0x03, b'\x00synthetic-public-key')) + extensions)
    return der(0x30, tbs + alg + der(0x03, b'\x00synthetic-signature'))


#: The real network read, kept before any test patches it.
REAL_FETCH_LEAF = cli.fetch_leaf
NAS = '/lan/nas/admin/'
NAS_ID = '33333333-3333-4333-8333-333333333333'


class Certificates(Harness):
    """secrets cert list | accept | revoke (PES #149 R12 c): the plan reads the certificate a private host presents
    now (from the caller's own context, no verification, private addresses only, refused before connecting
    otherwise) and prints its sha256, subject, issuer, validity and names; apply records exactly the certificate a
    fresh read still shows; revoke drops every exception of the host. Never a value."""

    principal = AGENT

    def setUp(self):
        super().setUp()
        self.broker.add(NAS_ID, NAS, 'NAS', (OLD,), origins=('https://192.168.99.20:8443', 'http://192.168.99.20',
                                                            'https://nas.lan', 'https://[fd00::5]'))
        self.leaf = synthetic_certificate('192.168.99.20', names=('nas.lan',), ips=('192.168.99.20',))
        self.sha = hashlib.sha256(self.leaf).hexdigest()
        self.fetched = []

        def fetch(host, port):
            self.fetched.append((host, port))
            return self.leaf
        patcher = patch.object(cli, 'fetch_leaf', side_effect=fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_plan_reads_the_certificate_and_apply_binds_exactly_it(self):
        code, out, _ = self.main('cert', 'accept', 'password-manager', NAS, '192.168.99.20:8443')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fetched, [('192.168.99.20', 8443)])
        for piece in ('leaf sha256: ' + self.sha, 'subject: CN=192.168.99.20, O=Example Devices',
                      'issuer: CN=Synthetic Test CA, O=Example Devices', 'valid: 2026-10-16T00:00:00Z to 2027-10-16T00:00:00Z',
                      'names: nas.lan, 192.168.99.20', 'every port and', '--sha256 ' + self.sha + ' apply'):
            self.assertIn(piece, out)
        self.assertEqual(self.writes(), [])
        self.assertNotIn('pm.cert', self.ops(), 'a plan writes nothing')
        code, out, err = self.main('cert', 'accept', 'password-manager', NAS, '192.168.99.20:8443', 'apply')
        self.assertEqual(code, 3, 'apply needs the digest its plan printed')
        self.assertIn('--sha256', err)
        code, out, err = self.main('cert', 'accept', 'password-manager', NAS, '192.168.99.20:8443', '--sha256', '0' * 64,
                                   'apply')
        self.assertEqual(code, 3)
        self.assertIn('differs from the one its plan printed', err)
        self.assertNotIn('pm.cert', self.ops())
        code, out, _ = self.main('cert', 'accept', 'password-manager', NAS, '192.168.99.20:8443', '--sha256', self.sha,
                                 'apply')
        self.assertEqual(code, 0, out)
        accept = [r for r in self.broker.requests if r['operation'] == 'pm.cert']
        self.assertEqual(accept, [{'operation': 'pm.cert', 'alias': 'password-manager', 'account': NAS_ID,
                                   'action': 'accept', 'host': '192.168.99.20', 'sha256': self.sha}])
        self.assertIn('Accepted this certificate of 192.168.99.20', out)
        self.assertEqual(len(self.fetched), 4, 'every run reads the certificate again')
        code, out, _ = self.main('cert', 'accept', 'password-manager', NAS, '192.168.99.20', '--sha256', self.sha, 'apply')
        self.assertEqual((code, 'accepted already' in out), (0, True), 'the same certificate again: exists')
        code, out, _ = self.main('cert', 'accept', 'password-manager', NAS, '[fd00::5]', '--json')
        self.assertEqual(json.loads(out)['certificate']['sha256'], self.sha)
        self.assertEqual(self.fetched[-1], ('fd00::5', 443))
        code, out, _ = self.main('cert', 'list', 'password-manager', '--json')
        rows = json.loads(out)['exceptions']
        self.assertEqual([(r['account']['path'], r['host'], r['sha256']) for r in rows], [(NAS, '192.168.99.20', self.sha)])
        code, out, _ = self.main('cert', 'list', 'password-manager', NAS)
        self.assertIn('192.168.99.20  sha256 ' + self.sha, out)
        self.assert_no_values(out)

    def test_public_unknown_and_malformed_hosts_are_refused_before_anything_connects(self):
        for host in ('example.test', '8.8.8.8', '100.64.0.35', '127.0.0.1', 'NAS.lan', '192.168.99.21', 'nas.lan:99999',
                     '[fd00::5', '[fd00::5]x', 'nas.lan:0', '[2001:db8::1]', 'fe80::1%eth0'):
            with self.subTest(host=host):
                code, _, err = self.main('cert', 'accept', 'password-manager', NAS, host)
                self.assertEqual(code, 3, err)
        self.assertEqual(self.fetched, [], 'nothing was contacted')
        self.assertNotIn('pm.cert', self.ops())

    def test_a_name_must_resolve_to_private_addresses_only(self):
        connects = []

        def connect(*args, **kw):
            connects.append(args)
            raise OSError('no route in this test')
        with patch.object(cli.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('203.0.113.9', 443))]), \
                patch.object(cli.socket, 'create_connection', side_effect=connect):
            with self.assertRaises(s.Explained) as caught:
                REAL_FETCH_LEAF('nas.lan', 443)
            self.assertIn('outside the private ranges', str(caught.exception))
        self.assertEqual(connects, [], 'nothing was contacted')
        with patch.object(cli.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('192.168.99.28', 443))]), \
                patch.object(cli.socket, 'create_connection', side_effect=connect):
            with self.assertRaises(s.Explained) as caught:
                REAL_FETCH_LEAF('nas.lan', 443)
            self.assertIn('could not read a certificate', str(caught.exception))
        self.assertEqual(connects, [(('192.168.99.28', 443),)], 'the resolved private address, never the name again')
        self.assertEqual(cli.CERT_TIMEOUT, 10)

    def test_revoke_plans_then_removes_every_exception_of_the_host(self):
        self.broker.accounts[NAS_ID]['cert_exceptions'] = [
            {'host': '192.168.99.20', 'sha256': 'a' * 64, 'error': None, 'accepted_by': {'principal': 'owner'},
             'accepted_at': '2026-10-15T05:00:00Z'},
            {'host': '192.168.99.20', 'sha256': 'b' * 64, 'error': None, 'accepted_by': {'principal': 'hermes'},
             'accepted_at': '2026-10-16T05:00:00Z'}]
        code, out, _ = self.main('cert', 'revoke', 'password-manager', NAS, '192.168.99.20')
        plan = json.loads(out)
        self.assertEqual((code, plan['mode'], len(plan['exceptions'])), (0, 'plan', 2))
        self.assertNotIn('pm.cert', self.ops())
        code, out, _ = self.main('cert', 'revoke', 'password-manager', NAS, '192.168.99.20', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('Revoked 2 certificate exception(s) for 192.168.99.20', out)
        code, _, err = self.main('cert', 'revoke', 'password-manager', NAS, '192.168.99.20', 'apply')
        self.assertEqual(code, 3, 'none left: not_found')
        code, _, err = self.main('cert', 'revoke', 'password-manager', NAS, '192.168.99.20:8443', 'apply')
        self.assertEqual(code, 3)
        self.assertIn('host alone', err)
        self.assertEqual(self.fetched, [], 'revoke contacts nothing')

    def test_the_certificate_reader(self):
        info = cli.describe_certificate(self.leaf)
        self.assertEqual(info, {'sha256': self.sha, 'subject': 'CN=192.168.99.20, O=Example Devices',
                                'issuer': 'CN=Synthetic Test CA, O=Example Devices', 'not_before': '2026-10-16T00:00:00Z',
                                'not_after': '2027-10-16T00:00:00Z', 'names': ['nas.lan', '192.168.99.20']})
        hostile = cli.describe_certificate(synthetic_certificate('evil\u202e\x1b[2Jname', names=('a\x07b.lan',)))
        self.assertEqual(hostile['subject'], 'CN=evil??[2Jname, O=Example Devices', 'controls and bidi are shown as ?')
        self.assertEqual(hostile['names'], ['a?b.lan'])
        broken = cli.describe_certificate(b'\x30\x82\xff\xff' + b'\x00' * 10)
        self.assertEqual((broken['unreadable'], broken['sha256']), (True, hashlib.sha256(b'\x30\x82\xff\xff' + b'\x00' * 10).hexdigest()))


class Caller(unittest.TestCase):
    def facts(self, cgroup, mode, nnp=0, euid=1000, name=None, uid=1000, error=False):
        name = support.c.OWNER if name is None else name
        d = {'mode': mode, 'cgroup': cgroup, 'no_new_privileges': nnp, 'euid': euid}
        if error:
            d['error'] = 'synthetic'
        with patch.object(cli, 'inspect', return_value=d), patch.object(cli.os, 'getuid', return_value=uid), \
                patch.object(cli.os, 'geteuid', return_value=1000), \
                patch.object(cli.pwd, 'getpwuid', return_value=Mock(pw_name=name)):
            return cli.caller()

    def test_the_owner_is_only_the_login_session_with_kernel_facts(self):
        login = '0::/user.slice/user-1000.slice/session-3.scope'
        self.assertEqual(self.facts(login, api.MODE_LOGIN), api.OWNER)
        for change in ({'nnp': 1}, {'name': 'om-hermes'}, {'euid': 0}, {'uid': 0}, {'error': True}):
            with self.subTest(change=change):
                self.assertIsNone(self.facts(login, api.MODE_LOGIN, **change))
        self.assertIsNone(self.facts('0::/user.slice/user-1000.slice/user@1000.service/x.scope', api.MODE_LOGIN))
        self.assertEqual(self.facts('0::/om.slice/om-workloads.slice/orca-serve.service', api.MODE_ORCA, nnp=1), AGENT)
        self.assertEqual(self.facts('0::/om.slice/om-workloads.slice/om-admin-0123456789ab.service',
                                    api.MODE_ADMIN_AGENT), api.ADMIN_AGENT)
        self.assertEqual(self.facts('0::/om.slice/om-workloads.slice/om-agent-0123456789ab.service', api.MODE_CODING,
                                    nnp=1), api.CODING_WORKER)


class Adopt(unittest.TestCase):
    def setUp(self):
        for target, name, value in ((s, 'require_host', Mock()), (s, 'protected_json', Mock(return_value=pm_catalog())),
                                    (api, 'call', Mock(side_effect=AssertionError('adoption never calls the broker')))):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runs = []

    def systemd(self, result='success', start=0):
        def run(argv, **kwargs):
            self.runs.append(argv)
            if argv[:2] == ['systemctl', 'show']:
                return Mock(stdout='LoadState=loaded\nResult=' + result + '\nExecMainStatus=0\nInvocationID=abc\n',
                            returncode=0)
            if argv[:2] == ['systemctl', 'start']:
                return Mock(stdout='', stderr='Job for om-pm-adopt.service failed.\n' if start else '',
                            returncode=start)
            return Mock(stdout='adopted 0 accounts (prod), 0 (dev)\n', returncode=0)
        return run

    def main(self, *argv, euid=0, **kw):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli.os, 'geteuid', return_value=euid), patch.object(cli.subprocess, 'run',
                                                                              side_effect=self.systemd(**kw)), \
                patch('sys.stdout', out), patch('sys.stderr', err):
            code = s.main(['adopt', *argv])
        return code, out.getvalue(), err.getvalue()

    def test_plan_starts_nothing_and_apply_starts_the_unit_once(self):
        code, out, _ = self.main()
        self.assertEqual(code, 0)
        self.assertIn('plan only', out)
        self.assertIn('environments prod, dev', out)
        self.assertNotIn(['systemctl', 'start', cli.ADOPT_UNIT], self.runs)
        code, out, _ = self.main('apply')
        self.assertEqual(code, 0)
        self.assertEqual(self.runs.count(['systemctl', 'start', cli.ADOPT_UNIT]), 1)
        self.assertIn('Adoption finished', out)
        self.assertIn('adopted 0 accounts', out)
        code, out, _ = self.main('apply', result='exit-code', start=1)
        self.assertEqual(code, 1)
        self.assertIn('Adoption FAILED', out)
        self.assertIn('Job for om-pm-adopt.service failed.', out)

    def test_adoption_keeps_the_password_manager_binding_after_domain_grants(self):
        catalog = pm_catalog()
        catalog['schema_version'] = 5
        catalog['domain_access'] = {om_settings.core_snapshot()['secrets']['main_project']: {'environments': ['dev'], 'writable': True}}
        with patch.object(s, 'protected_json', return_value=catalog):
            code, out, _ = self.main('apply')
        self.assertEqual(code, 0)
        self.assertEqual(self.runs.count(['systemctl', 'start', cli.ADOPT_UNIT]), 1)
        self.assertIn('Adoption finished', out)
        self.assertIn('omctl secrets tree password-manager', out)

    def test_refused_without_root_or_a_binding(self):
        code, _, err = self.main('apply', euid=1000)
        self.assertEqual(code, 3)
        self.assertIn('root-only', err)
        with patch.object(s, 'protected_json', return_value=v3()):
            self.assertEqual(self.main('apply')[2].strip(), s.MESSAGES['not_bound'])
        self.assertEqual(self.runs, [])


if __name__ == '__main__':
    unittest.main()
