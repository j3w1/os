"""The Password Manager through OM Hermes (#137, #149 W3b), mocked.

Every row is a root step and a client of the root secrets broker. The broker here is FakeBroker, which follows
contract.md section 3 for principal `hermes` (a CE GOVERNED ROOT STEP): it is reached through ce_secrets.exchange,
the transport ce_pm_api.call sends every request on, so the tests see each request exactly as it is sent.

Values travel one of four ways and no other: in as the owner's Telegram reply or a row's ephemeral input (one
sealed memory file on the step's stdin), out to the relay (secrets.reveal) or as the row's ephemeral output (printed
on the pipe of the caller waiting on the step, returned once in its reply). After every row a sentinel scan reads
the whole admin state tree (operations, digests, plans, results, published status, the step's result folder), the
step's instructions, the relay's calls, every launch argv and the step's stderr. systemd-run runs the executor in
this process, as --wait --pipe would. No unit starts, nothing reaches the network, and every value is synthetic.
"""
import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import pathlib
import select
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from test_admin import AdminCase
import ce_admin as adm
import ce_admin_capabilities as caps
import ce_admin_credential as cred
import ce_admin_exec as ex
import ce_admin_families as families
import ce_admin_fam_owner as fam
import ce_admin_store as st
import ce_delivery
import ce_peer
import ce_pm_api as api
import ce_secrets as s
import ce_telegram_relay as relay

#: Synthetic values, each with an ASCII core the scan looks for in every encoding a record could use.
PASS1 = 'P@ss-1-sentinel  ü'            # the demo account's Default: edge spaces and non-ASCII kept exactly
PASS2 = 'P@ss-2-sentinel'               # the demo account's second entry
GIVEN = ' P@ss-3-sentinel given in chat 😀'
TELEGRAM = '  P@ss-4-sentinel pässwörd 😀 '
NOTE = 'note-sentinel: synthetic memo\nsecond line'
GH1, GH2 = 'P@ss-5-sentinel', 'P@ss-6-sentinel'
SENTINELS = (PASS1, PASS2, GIVEN, TELEGRAM, NOTE, GH1, GH2)
CSV = ('name,url,username,password\nExample,https://example.test,user1,P@ss-7-sentinel\n'
       'Router,http://192.168.99.1,admin,P@ss-8-sentinel\n')
CSV_VALUES = ('P@ss-7-sentinel', 'P@ss-8-sentinel')
CSV_SHA = hashlib.sha256(CSV.encode()).hexdigest()

DEMO, DEMO_ID = '/personal/example/demo/', '11111111-1111-4111-8111-111111111111'
GITHUB, GITHUB_ID = '/personal/github/user1/', '22222222-2222-4222-8222-222222222222'
E1, E2, EG1, EG2 = 'e1111111111111111', 'e2222222222222222', 'e3333333333333333', 'e4444444444444444'
PROMPT = 501
NOW = '2026-10-16T05:00:00Z'


class Code(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class FakeBroker:
    """The root secrets broker for one principal, hermes, as contract.md section 3 describes it: exact fields
    (ce_pm_api's tables), the agent rules (no Default change: confirmation_required), the answers the contract
    names. Its store is in memory; `requests` keeps each request as it was sent, values included, so a test can
    say exactly what a row asked for. `faults` injects a refusal code, or 'lost' (the answer never arrives,
    after the effect was applied), for one (operation[, account id])."""

    def __init__(self):
        self.requests, self.faults, self.audit, self.removed = [], {}, [], []
        self.accounts, self.proposals, self.polls = {}, {}, 0
        self.applied_after = None              # pm.proposal: answer applied after this many polls
        self.proposal_channels = ['telegram', 'ui']
        self.proposal_telegram = None
        self.ids = iter('%016x' % (0xa0 + n) for n in range(10_000))
        self.add('/personal/example/demo/', DEMO_ID, 'Example demo', 'https://example.test', 'user1',
                 [(E1, PASS1), (E2, PASS2)], note=NOTE)
        self.add(GITHUB, GITHUB_ID, 'GitHub user1', 'https://github.example.test', 'user1', [(EG1, GH1), (EG2, GH2)],
                 marked=True)
        for n, (path, site) in enumerate((('/dev/vercel/user1/', 'https://vercel.example.test'),
                                          ('/home/unifi/admin/', 'https://unifi.example.test'),
                                          ('/personal/google/user1/', 'https://accounts.google.example.test'),
                                          ('/work/google/user2/', 'https://mail.google.example.test'))):
            self.add(path, '3333333%d-3333-4333-8333-333333333333' % n, path.split('/')[2].title(), site,
                     path.split('/')[3], [('e5%015x' % n, 'P@ss-9%d-sentinel' % n)])

    def add(self, path, aid, label, site, username, entries, *, note='', marked=False):
        self.accounts[aid] = {
            'id': aid, 'path': path, 'label': label, 'service': path.split('/')[2], 'username': username,
            'site': site, 'origins': [site], 'auth': 'password', 'note': note, 'revision': 1,
            'history': [{'id': e, 'value': v, 'source': 'owner', 'added_at': NOW} for e, v in entries],
            'default': entries[0][0] if entries else None, 'default_confirmed': True,
            'sync': {'marked': marked, 'state': 'synced' if marked else 'unmarked', 'last': None},
            'cert_exceptions': []}

    # ---- the wire: ce_secrets.exchange ----

    def exchange(self, payload: bytes) -> bytes:
        request = json.loads(payload)
        self.requests.append(request)
        fault = self.faults.get((request.get('operation'), request.get('account'))) or \
            self.faults.get((request.get('operation'), None))
        if fault and fault != 'lost':
            return json.dumps({'ok': False, 'code': fault}).encode()
        try:
            answer = {'ok': True, 'result': self.serve(request)}
        except Code as e:
            answer = {'ok': False, 'code': e.code}
        if fault == 'lost':
            raise OSError('the broker connection closed before its answer')
        return json.dumps(answer).encode()

    def serve(self, req):
        op = req.get('operation')
        if op not in api.OPERATIONS:
            raise Code('malformed')
        required, optional, served = api.OPERATIONS[op]
        if api.HERMES not in served:
            raise Code('refused')
        if op == 'pm.write':
            if req.get('action') not in api.WRITE_FIELDS:
                raise Code('malformed')
            extra_required, optional = api.WRITE_FIELDS[req['action']]
            required = required | extra_required
        elif op == 'pm.propose':
            if req.get('kind') not in api.PROPOSE_FIELDS:
                raise Code('malformed')
            extra_required, optional = api.PROPOSE_FIELDS[req['kind']]
            required = required | extra_required
        keys = set(req) - {'operation'}
        if not required <= keys or keys - required - set(optional) - api.COMMON_OPTIONAL:
            raise Code('malformed')
        if 'alias' in req and req['alias'] not in s.PM_ALIASES:
            raise Code('not_bound')
        self.audit.append({'at': NOW, 'principal': 'hermes', 'op': op, 'label': req.get('label'),
                           'account': req.get('account'), 'outcome': 'ok'})
        return getattr(self, op.replace('pm.', 'op_'))(req)

    # ---- the store ----

    def find(self, ref):
        for account in self.accounts.values():
            if ref in (account['id'], account['path']):
                return account
        raise Code('absent')

    def view(self, a):
        return {'id': a['id'], 'path': a['path'], 'label': a['label'], 'service': a['service'],
                'username': a['username'], 'site': a['site'], 'origins': a['origins'], 'auth': a['auth'],
                'has_note': bool(a['note']), 'default': a['default'], 'default_confirmed': a['default_confirmed'],
                'history': [{'id': e['id'], 'source': e['source'], 'added_at': e['added_at'],
                             'default': e['id'] == a['default']} for e in a['history']],
                'sync': dict(a['sync']), 'revision': a['revision'], 'status': 'ok',
                'cert_exceptions': [dict(e) for e in a['cert_exceptions']],
                'names': [a['path'].strip('/').replace('/', '_').upper()]}

    def entry(self, a, entry_id):
        for e in a['history']:
            if e['id'] == entry_id:
                return e
        raise Code('absent')

    def written(self, a, action, **extra):
        a['revision'] += 1
        return {'action': action, 'account': a['path'], 'account_id': a['id'], 'revision': a['revision'],
                'changed': True, 'verified': True, 'values_emitted': False, **extra}

    def new_entry(self, a, value):
        if any(e['value'] == value for e in a['history']):
            raise Code('duplicate_value')
        entry = {'id': 'e' + next(self.ids), 'value': value, 'source': 'hermes', 'added_at': NOW}
        a['history'].append(entry)
        return entry

    # ---- operations ----

    def op_tree(self, req):
        accounts = [self.view(a) for a in self.accounts.values()]
        return {'source': {'store': 'local', 'store_id': 'fixture', 'generation': 3, 'partition': 'prod',
                           'alias': req['alias']}, 'fetched_at': NOW, 'complete': True, 'partial_reasons': [],
                'adoption': {'state': 'complete'}, 'accounts': accounts,
                'proposals': [self.proposal_view(p) for p in self.proposals.values() if p['state'] == 'pending'],
                'removed_count': len(self.removed), 'backup': {'generation': 3}, 'unresolved_writes': [],
                'base': 'present', 'foreign_keys': [], 'foreign_folders': []}

    def op_cert(self, req):
        if req['action'] != 'revoke':
            raise Code('malformed')
        a = self.find(req['account'])
        kept = [e for e in a['cert_exceptions'] if e['host'] != req['host']]
        removed = len(a['cert_exceptions']) - len(kept)
        if not removed:
            raise Code('not_found')
        a['cert_exceptions'] = kept
        return self.written(a, 'revoke', host=req['host'], removed=removed, exceptions=len(kept))

    def op_search(self, req):
        q = req['query'].casefold()
        hits = [a for a in self.accounts.values()
                if any(q in str(a[k]).casefold() for k in ('label', 'site', 'username', 'path', 'note'))]
        return {'accounts': [self.view(a) for a in hits],
                'matched': {a['id']: [k for k in ('label', 'site', 'username', 'path', 'note')
                                      if q in str(a[k]).casefold()] for a in hits}}

    def op_get(self, req):
        if 'name' in req:
            name = req['name']
            field = 'PASSWORD' if name.endswith('_PASSWORD') else 'NOTE' if name.endswith('_NOTE') else None
            a = next((a for a in self.accounts.values() if a['path'].strip('/').replace('/', '_').upper()
                      == name.rsplit('_', 1)[0]), None)
            if a is None or field is None:
                raise Code('absent')
        else:
            a, field = self.find(req['account']), req['field']
        if field == 'NOTE':
            return {'value': a['note'], 'account_id': a['id'], 'field': 'NOTE', 'entry': None, 'default': None}
        e = self.entry(a, req.get('entry') or a['default'])
        return {'value': e['value'], 'account_id': a['id'], 'field': field, 'entry': e['id'],
                'default': e['id'] == a['default']}

    def op_audit(self, req):
        rows = [r for r in self.audit if not req.get('account') or r.get('account') == req['account']]
        return {'entries': list(reversed(rows))[:req.get('limit', 100)]}

    def op_removed(self, req):
        return {'items': [{k: v for k, v in item.items() if k != 'stored'} for item in self.removed]}

    def proposal_view(self, p):
        return {**{k: p[k] for k in ('id', 'state', 'kind', 'account', 'old_entry', 'new_entry', 'expires_at',
                                     'decided', 'applied', 'sync')},
                'channels': list(p.get('channels', ['telegram', 'ui']))}

    def op_proposal(self, req):
        p = self.proposals.get(req['proposal'])
        if p is None:
            raise Code('absent')
        self.polls += 1
        if self.applied_after is not None and self.polls >= self.applied_after and p['state'] == 'pending':
            p.update(state='applied', decided={'channel': 'telegram', 'decision': 'confirm', 'at': NOW},
                     applied={'revision': 9})
        return self.proposal_view(p)

    def op_write(self, req):
        action = req['action']
        if action == 'add_account':
            if any(a['path'] == req['account'] for a in self.accounts.values()):
                raise Code('exists')
            aid = '44444444-4444-4444-8444-%012x' % len(self.accounts)
            record = req['record']
            self.add(req['account'], aid, record['label'], record.get('site', ''), record.get('username', ''), [])
            a = self.accounts[aid]
            a['origins'] = record.get('origins', [])
            return self.written(a, action)
        if action == 'restore':
            item = next((i for i in self.removed if i['item'] == req['item'] and i['account']['id'] == req['account']),
                        None)
            if item is None:
                raise Code('absent')
            self.removed.remove(item)
            if item['kind'] == 'account':
                self.accounts[item['account']['id']] = item['stored']
                return self.written(item['stored'], action)
            a = self.find(req['account'])
            a['history'].append(item['stored'])
            return self.written(a, action, entry=item['stored']['id'])
        a = self.find(req['account'])
        if action == 'set':
            value = api.from_b64(req['value_b64'])
            if req['field'] == 'PASSWORD':
                if a['history']:
                    raise Code('confirmation_required')
                e = self.new_entry(a, value)
                a['default'] = e['id']
                return self.written(a, action, entry=e['id'], default=e['id'])
            if not value.isalnum():
                raise Code('malformed')
            a['totp'] = value
            return self.written(a, action)
        if action == 'add_entry':
            if req.get('as_default'):
                raise Code('confirmation_required')
            e = self.new_entry(a, api.from_b64(req['value_b64']))
            return self.written(a, action, entry=e['id'], default=a['default'])
        if action in ('remove_entry', 'remove_field') and (req.get('entry') == a['default']
                                                           or req.get('field') == 'PASSWORD'):
            raise Code('confirmation_required')
        if action == 'remove_entry':
            e = self.entry(a, req['entry'])
            a['history'].remove(e)
            self.removed.append({'item': 'r' + next(self.ids), 'kind': 'entry', 'removed_at': NOW,
                                 'account': {'id': a['id'], 'path': a['path'], 'label': a['label'],
                                             'username': a['username']},
                                 'entry': {'id': e['id'], 'source': e['source'], 'added_at': e['added_at']},
                                 'stored': e})
            return self.written(a, action, entry=e['id'])
        if action == 'remove_field':
            a.pop('totp', None)
            return self.written(a, action)
        if action == 'remove_account':
            del self.accounts[a['id']]
            self.removed.append({'item': 'r' + next(self.ids), 'kind': 'account', 'removed_at': NOW,
                                 'account': {'id': a['id'], 'path': a['path'], 'label': a['label'],
                                             'username': a['username']}, 'stored': a})
            return {'action': action, 'account': a['path'], 'account_id': a['id'], 'changed': True, 'verified': True}
        if action == 'move_account':
            a['path'] = req['to']
            return self.written(a, action, sync={'account': a['id'], 'outcome': 'updated'} if a['sync']['marked']
                                else None)
        if action == 'note':
            a['note'] = '' if req['note_b64'] is None else api.from_b64(req['note_b64'], api.MAX_NOTE)
            return self.written(a, action)
        if action == 'meta':
            for k, v in req['changes'].items():
                a[k] = v
            return self.written(a, action)
        raise Code('malformed')

    def op_propose(self, req):
        a = self.find(req['account'])
        if any(p['account']['id'] == a['id'] and p['state'] == 'pending' for p in self.proposals.values()):
            raise Code('proposal_pending')
        old = self.entry(a, a['default'])
        if req['kind'] == 'add_default':
            value = api.from_b64(req['value_b64'])
            new = next((e for e in a['history'] if e['value'] == value), None) or self.new_entry(a, value)
        elif req['kind'] == 'switch':
            new = self.entry(a, req['entry'])
        elif req['kind'] == 'remove_default':
            new = self.entry(a, req['successor']) if req.get('successor') else None
        else:
            new = self.entry(a, req['entry']) if req.get('entry') else old
        pid = 'p' + next(self.ids)
        account = {'id': a['id'], 'path': a['path'], 'label': a['label'], 'site': a['site'], 'username': a['username']}
        self.proposals[pid] = {'id': pid, 'state': 'pending', 'kind': req['kind'], 'account': account,
                               'old_entry': old['id'], 'new_entry': new and new['id'], 'expires_at': NOW,
                               'decided': None, 'applied': None, 'sync': None, 'channels': list(self.proposal_channels)}
        return {'proposal': self.proposal_view(self.proposals[pid]), 'account': account, 'old_entry': old['id'],
                'new_entry': new and new['id'], 'old_b64': api.to_b64(old['value']),
                'new_b64': new and api.to_b64(new['value']),
                **({'telegram': self.proposal_telegram} if self.proposal_telegram else {})}

    def op_import(self, req):
        data = base64.b64decode(req['csv_b64'])
        digest = hashlib.sha256(data).hexdigest()
        rows = data.decode().strip().splitlines()[1:]
        counts = {'records': len(rows) + 1, 'rows_valid': len(rows), 'rows_refused': 0, 'accounts_new': len(rows),
                  'accounts_updated': 0, 'entries_new': len(rows)}
        if req['mode'] == 'preview':
            return {'mode': 'preview', 'reading': 'header', 'counts': counts, 'refused': [], 'csv_sha256': digest}
        if req.get('preview_sha256') != digest:
            raise Code('conflict')
        return {'mode': 'apply', 'counts': counts, 'refused': [], 'applied': True}

    def op_resolve(self, req):
        out = []
        for name in req['names']:
            hits = [a for a in self.accounts.values() if name.casefold() in (a['site'] + a['label'] + a['path']).casefold()]
            short = [{k: a[k] for k in ('id', 'path', 'label', 'site', 'username')} for a in hits]
            status = 'not_found' if not hits else 'ambiguous' if len(hits) > 1 and not req.get('all') else 'ok'
            out.append({'name': name, 'status': status, 'accounts': short})
        return {'resolution': out}

    def op_sync(self, req):
        a = self.find(req['account'])
        if req['action'] == 'now' and not a['sync']['marked']:
            raise Code('refused')
        a['sync']['marked'] = req['action'] != 'off'
        outcome = {'on': 'added', 'off': 'removed', 'now': 'unchanged'}[req['action']]
        return {'account': a['id'], 'path': a['path'], 'outcome': outcome,
                'changed': {'password': outcome != 'unchanged', 'fields': []},
                'versions': {'before': {'PASSWORD': 1, 'ACCOUNT': 1}, 'after': {'PASSWORD': 2, 'ACCOUNT': 2}},
                'history_added': [], 'foreign_keys': [], 'marked': a['sync']['marked'], 'pending': False, 'at': NOW}


class StepRunner:
    """systemd-run as admission uses it. A root step runs ce_admin_exec in this process with the instructions the
    credential service would deliver (fd 0 is the descriptor --pipe passes; stdout is the waiting caller's pipe
    for --wait --pipe and the journal otherwise), then its ExecStopPost settles it. A detached unit runs at once,
    as a fast one does."""

    def __init__(self, case):
        self.case, self.argvs, self.stdins, self.printed, self.errors, self.steps = case, [], [], [], [], []
        self.journal, self.no_caller = [], False

    def __call__(self, argv, timeout=60, stdin=b'', stdin_fd=None):
        self.argvs.append(list(argv))
        self.stdins.append(stdin_fd)
        if argv[:2] == ['systemctl', 'show']:
            return 0, b'0123456789abcdef0123456789abcdef\n', b''
        if argv and argv[0] == 'systemd-run':
            piped = '--pipe' in argv and not self.no_caller
            printed = self.run(argv[-2], int(argv[-1]), stdin_fd, piped=piped)
            if not piped:
                self.journal.append(printed)
            return 0, printed.encode() if '--pipe' in argv else b'', b''
        return 0, b'', b''

    def run(self, op_id, n, stdin_fd, *, piped=True):
        admin = self.case.admin
        unit = adm.GOVR + op_id[3:] + '-' + str(n) + '.service'
        instructions = cred.deliver(unit, 'step', self.case.store)
        self.steps.append(instructions.decode())
        folder = self.case.tmp / 'govr' / (op_id[3:] + '-' + str(n))
        folder.mkdir(parents=True)
        saved = os.dup(0)
        try:
            if stdin_fd is not None:
                os.dup2(stdin_fd, 0)
            with patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=instructions), \
                    patch.object(ex, 'waiting_caller', return_value=piped), \
                    patch.dict(os.environ, STATE_DIRECTORY=str(folder)), \
                    contextlib.redirect_stdout(io.StringIO()) as printed, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                ex.main([op_id, str(n)])
        finally:
            os.dup2(saved, 0)
            os.close(saved)
        self.printed.append(printed.getvalue())
        self.errors.append(errors.getvalue())
        self.case.results_seen.append((folder / 'result.json').read_text())
        admin.settle(op_id, n, service_result='success', state_root=folder.parent)
        return printed.getvalue()


def encodings(value):
    """The forms a record could hold a value in: its ASCII core as text, JSON-escaped, and base64 at each of the
    three byte alignments it can have inside a larger base64 text (a whole CSV, a JSON document), so a value is found
    wherever it sits. A digest of it cannot be scanned for; CSV_SHA, the one CE could have, is checked by name."""
    core = value.strip().split(' ')[0]
    raw = value.encode()
    found = {core, json.dumps(value)[1:-1], api.to_b64(value)}
    for k in range(3):
        text = base64.b64encode(b'A' * k + raw).decode()
        found.add(text[4:-4])        # the groups made of the value's bytes alone
    return {form for form in found if len(form) >= 8}


class Case(AdminCase):
    """Installed-root admission to actual PM steps; the broker's principal stays hermes.

    These fixtures prove the value and confirmation seams, not native caller admission.
    """
    def setUp(self):
        super().setUp()
        self.set_up()
        self.broker = FakeBroker()
        self.results_seen, self.refs = [], iter(range(1, 10_000))
        self.runner = self.admin.runner = StepRunner(self)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(s, 'exchange', side_effect=self.broker.exchange))
        plain = self.admin.relay

        def relay_(req):
            if req['op'] in ('input.request', 'input.cancel'):
                self.relay.calls.append(req)
                return ({'ok': True, 'message_id': PROMPT, 'expires_at': 0} if req['op'] == 'input.request'
                        else {'ok': True, 'state': 'cancelled'})
            return plain(req)
        self.admin.relay = relay_

    RELAY = {'kind': 'relay', 'peer': 'relay', 'unit': 'ce-telegram-relay.service'}

    def instruction(self):
        """A new owner message in the DM, so the next change is a new instruction (one is acted on once)."""
        last = self.relay.messages[-1]
        self.relay.messages.append(dict(last, update_id=last['update_id'] + 1, message_id=last['message_id'] + 1))
        return {'kind': 'telegram'}

    def row(self, cid, args=None, ephemeral=None, client_ref=None):
        """One internal row: a change cites the owner's latest message and names its action."""
        req = {'v': 3, 'capability': cid, 'args': dict(args or {})}
        if caps.get(cid).cls != 'O':
            req['source'] = self.instruction()
            req['client_ref'] = client_ref or (cid.replace('.', '-') + '-' + str(next(self.refs)))
        if ephemeral is not None:
            req['ephemeral'] = ephemeral
        return self.admin.request(req, self.integration())

    def requests(self, operation=None):
        return [r for r in self.broker.requests if operation is None or r['operation'] == operation]

    def deliver(self, op_id, value=TELEGRAM, *, prompt=PROMPT, update_id=9001, fd=None):
        fd = ce_delivery.sealed(value.encode('utf-8')) if fd is None else fd
        try:
            return self.admin.internal({'v': 1, 'op': 'pm.input.deliver', 'request_id': op_id, 'update_id': update_id,
                                        'prompt_message_id': prompt}, self.RELAY, None, [fd])
        finally:
            os.close(fd)

    def records(self) -> str:
        """Everything CE keeps or logs: the whole admin state tree and the step folders on disk, the step's
        instructions and stored results, the relay's calls, every launch argv, the journal (a detached step's
        stdout) and the step's stderr."""
        disk = b''.join(p.read_bytes() for p in self.tmp.rglob('*') if p.is_file())
        return '\n'.join([disk.decode('utf-8', 'replace'), '\n'.join(self.runner.steps), '\n'.join(self.results_seen),
                          json.dumps(self.relay.calls), json.dumps(self.runner.argvs), '\n'.join(self.runner.journal),
                          '\n'.join(self.runner.errors)])

    def assertNoValue(self, text, values=SENTINELS + CSV_VALUES):
        for value in values:
            for form in encodings(value):
                self.assertNotIn(form, text, 'a value reached a record')

    def assertClean(self, *also):
        """The sentinel scan after a row: no value in any record (and in `also`, what Hermes sees besides the
        ephemeral output)."""
        self.assertNoValue(self.records() + json.dumps(also))
        for op in self.store.list():
            self.assertNotIn('ephemeral', op.get('args') or {})


# ---------- the rows ----------

PM_ROWS = ('secrets.pm.tree', 'secrets.pm.search', 'secrets.pm.show', 'secrets.pm.value', 'secrets.pm.password',
           'secrets.pm.entry.add', 'secrets.pm.entry.remove', 'secrets.pm.restore', 'secrets.pm.account.move',
           'secrets.pm.note', 'secrets.pm.default.propose', 'secrets.pm.proposal', 'secrets.pm.sync',
           'secrets.pm.import', 'secrets.pm.audit', 'secrets.pm.removed', 'secrets.pm.account.add',
           'secrets.pm.account.edit', 'secrets.pm.account.remove', 'secrets.pm.field.remove', 'secrets.pm.cert.list',
           'secrets.pm.cert.revoke')


class RowTests(unittest.TestCase):
    def test_every_password_manager_row_is_a_root_step_and_no_input_is_a_value(self):
        self.assertEqual({c.id for c in caps.CAPABILITIES if c.id.startswith('secrets.pm.')}, set(PM_ROWS))
        classes = {'secrets.pm.tree': 'O', 'secrets.pm.search': 'O', 'secrets.pm.show': 'O', 'secrets.pm.value': 'O',
                   'secrets.pm.proposal': 'O', 'secrets.pm.audit': 'O', 'secrets.pm.removed': 'O',
                   'secrets.pm.entry.remove': 'D', 'secrets.pm.account.remove': 'D', 'secrets.pm.field.remove': 'D',
                   'secrets.pm.cert.list': 'O', 'secrets.pm.cert.revoke': 'D'}
        allowed = {'alias', 'account', 'field', 'acknowledge_unknown', 'label', 'service', 'username', 'site',
                   'origins', 'login_url', 'auth', 'idp_account', 'totp_auto', 'clear', 'query', 'entry', 'item', 'to',
                   'kind', 'successor', 'proposal', 'wait_seconds', 'names', 'action', 'all', 'path', 'mode', 'limit',
                   'host'}
        for cid in PM_ROWS:
            cap = caps.get(cid)
            with self.subTest(cid):
                self.assertEqual((cap.family, cap.profile, cap.cls), ('X', 'root', classes.get(cid, 'M')))
                self.assertTrue(cap.implemented)
                self.assertNotIn('monitor', cap.peers)
                self.assertEqual(cap.locks, (), 'the broker serializes; an ephemeral row never waits for a lock')
                self.assertLessEqual(set(cap.inputs), allowed, 'a value never travels as an input')
                self.assertNotIn('note', cap.inputs, 'notes are values (R5): secrets.pm.note, ephemeral')
                self.assertTrue(families.steps()[cid][0].__module__ == 'ce_admin_fam_owner')
                if cap.cls == 'D':
                    self.assertTrue(cap.notice)
                if cap.ephemeral_in or cap.ephemeral_out:
                    self.assertIsNone(families.launcher(cid), 'admission starts and waits on it itself')
        self.assertEqual({c.id for c in caps.CAPABILITIES if c.ephemeral_in},
                         {'secrets.pm.entry.add', 'secrets.pm.note', 'secrets.pm.default.propose', 'secrets.pm.import'})
        self.assertEqual({c.id for c in caps.CAPABILITIES if c.ephemeral_out},
                         {'secrets.pm.value', 'secrets.pm.default.propose', 'secrets.pm.import'})
        self.assertIs(families.launcher('secrets.pm.password'), fam.launch_input)
        self.assertIs(families.readback('secrets.pm.password'), fam.readback_input)
        self.assertEqual(adm.INPUT_ROWS, frozenset({'secrets.pm.password', 'secrets.input'}))
        self.assertEqual(adm.cap_timeout(caps.get('secrets.pm.password')), adm.INPUT_STEP_S)
        self.assertLess(adm.INPUT_STEP_S + 60, 300, 'inside the admission instance\'s own RuntimeMaxSec')
        self.assertEqual(adm.cap_timeout(caps.get('secrets.pm.proposal'), {'wait_seconds': 120}), 180)

    def test_a_note_on_the_44_metadata_rows_is_refused_naming_secrets_pm_note(self):
        # A documented change (PES #149 R5, R16; coordinator-approved): notes are values and never enter a record.
        for cid, args in (('secrets.pm.account.add', {'label': 'x', 'note': NOTE}),
                          ('secrets.pm.account.edit', {'note': NOTE}),
                          ('secrets.pm.account.edit', {'clear': ['note']})):
            with self.subTest(cid=cid, args=sorted(args)), self.assertRaises(caps.Invalid) as e:
                caps.get(cid).validate({'alias': 'password-manager', 'account': DEMO, **args}, {})
            self.assertEqual(e.exception.code, 'moved')
            self.assertIn('secrets.pm.note', str(e.exception))
            self.assertNoValueIn(str(e.exception))

    def test_metadata_inputs_refuse_credential_shaped_text_and_public_http_origins(self):
        cap = caps.get('secrets.pm.account.add')
        with self.assertRaises(caps.Invalid) as e:
            cap.validate({'alias': 'password-manager', 'account': DEMO, 'label': 'x',
                          'login_url': 'https://user:hunter2@example.com/login'}, {})
        self.assertEqual(e.exception.code, 'secret_shaped')
        for origin, ok in (('https://example.test', True), ('http://192.168.99.1', True), ('http://nas.lan:8080', True),
                           ('http://[fd00::1]', True), ('http://example.test', False), ('https://Example.test', False),
                           ('http://localhost:3000', False)):
            with self.subTest(origin):
                args = {'alias': 'password-manager', 'account': DEMO, 'label': 'x', 'origins': [origin]}
                if ok:
                    cap.validate(args, {})
                else:
                    with self.assertRaises(caps.Invalid) as e:
                        cap.validate(args, {})
                    self.assertEqual(e.exception.code, 'format')
        cap.validate({'alias': 'password-manager-dev', 'account': DEMO, 'label': 'x',
                      'origins': ['http://localhost:3000']}, {})

    def test_ephemeral_inputs_are_checked_without_their_values_in_any_refusal(self):
        add = caps.get('secrets.pm.entry.add')
        args = add.validate({'alias': 'password-manager', 'account': DEMO}, {})
        self.assertEqual(add.ephemeral_values({'value': GIVEN}, args), {'value': GIVEN}, 'exact, never trimmed')
        for given, code in (({}, 'missing'), (None, 'missing'), ({'value': ''}, 'value'),
                            ({'value': GIVEN + '\x00'}, 'value'), ({'value': GIVEN + 'x' * 4097}, 'value'),
                            ({'value': 7}, 'value'),
                            ({'value': GIVEN, 'other': GIVEN}, 'ephemeral'), ([GIVEN], 'ephemeral')):
            with self.subTest(given=str(given)[:20]), self.assertRaises(caps.Invalid) as e:
                add.ephemeral_values(given, args)
            self.assertEqual(e.exception.code, code)
            self.assertNoValueIn(str(e.exception))
        with self.assertRaises(caps.Invalid) as e:
            caps.get('secrets.pm.tree').ephemeral_values({'value': GIVEN}, {})
        self.assertEqual(e.exception.code, 'ephemeral')
        with self.assertRaises(caps.Invalid) as e:
            add.validate({'alias': 'password-manager', 'account': DEMO, 'value': GIVEN}, {})
        self.assertEqual(e.exception.code, 'ephemeral')
        self.assertNoValueIn(str(e.exception))
        note, propose, imp = (caps.get(c) for c in ('secrets.pm.note', 'secrets.pm.default.propose', 'secrets.pm.import'))
        for cap, args, given, ok in (
                (note, {'alias': 'password-manager', 'account': DEMO}, {'note': NOTE}, True),
                (note, {'alias': 'password-manager', 'account': DEMO, 'clear': True}, {}, True),
                (note, {'alias': 'password-manager', 'account': DEMO, 'clear': True}, {'note': NOTE}, False),
                (note, {'alias': 'password-manager', 'account': DEMO}, {}, False),
                (propose, {'alias': 'password-manager', 'account': DEMO, 'kind': 'add_default'}, {'value': GIVEN}, True),
                (propose, {'alias': 'password-manager', 'account': DEMO, 'kind': 'add_default'}, {}, False),
                (propose, {'alias': 'password-manager', 'account': DEMO, 'kind': 'switch', 'entry': E2}, {}, True),
                (propose, {'alias': 'password-manager', 'account': DEMO, 'kind': 'switch', 'entry': E2},
                 {'value': GIVEN}, False),
                (imp, {'alias': 'password-manager', 'path': '~/archive/a.csv', 'mode': 'preview'}, {}, True),
                (imp, {'alias': 'password-manager', 'path': '~/archive/a.csv', 'mode': 'apply'},
                 {'preview_sha256': CSV_SHA}, True),
                (imp, {'alias': 'password-manager', 'path': '~/archive/a.csv', 'mode': 'apply'}, {}, False),
                (imp, {'alias': 'password-manager', 'path': '~/archive/a.csv', 'mode': 'preview'},
                 {'preview_sha256': CSV_SHA}, False)):
            with self.subTest(cap=cap.id, args=args, given=sorted(given)):
                if ok:
                    cap.ephemeral_values(given, cap.validate(args, {}))
                else:
                    with self.assertRaises(caps.Invalid):
                        cap.ephemeral_values(given, cap.validate(args, {}))

    def assertNoValueIn(self, text):
        for value in SENTINELS:
            for form in encodings(value):
                self.assertNotIn(form, text)

    def test_the_table_documents_ephemeral_inputs_and_outputs_where_hermes_reads_them(self):
        row = next(r for r in caps.table() if r['id'] == 'secrets.pm.entry.add')
        self.assertEqual(row['inputs']['value']['ephemeral'], True)
        self.assertIn('`ephemeral`', row['inputs']['value']['help'])
        self.assertIn('`ephemeral`', row['summary'])
        value = next(r for r in caps.table() if r['id'] == 'secrets.pm.value')
        self.assertTrue(value['ephemeral_output'])
        self.assertIn('never kept', value['summary'])


# ---------- the broker requests each row sends ----------

class BrokerRequestTests(Case):
    """Each row's exact request: ce_pm_api's fields, the hermes principal's own rows, the operation as the audit
    label, nothing else."""

    def test_each_row_sends_exactly_its_broker_requests(self):
        cases = (
            ('secrets.pm.tree', {}, None, [{'operation': 'pm.tree', 'alias': 'password-manager'}]),
            ('secrets.pm.search', {'query': 'example'}, None,
             [{'operation': 'pm.search', 'alias': 'password-manager', 'query': 'example'}]),
            ('secrets.pm.show', {'account': DEMO}, None,
             [{'operation': 'pm.tree', 'alias': 'password-manager'},
              {'operation': 'pm.audit', 'alias': 'password-manager', 'account': DEMO_ID, 'limit': 20}]),
            ('secrets.pm.value', {'account': '/personal/example/demo', 'field': 'PASSWORD', 'entry': E2}, None,
             [{'operation': 'pm.get', 'alias': 'password-manager', 'account': DEMO, 'field': 'PASSWORD', 'entry': E2}]),
            ('secrets.pm.audit', {'account': DEMO, 'limit': 5}, None,
             [{'operation': 'pm.audit', 'alias': 'password-manager', 'account': DEMO, 'limit': 5}]),
            ('secrets.pm.removed', {'alias': 'password-manager-dev'}, None,
             [{'operation': 'pm.removed', 'alias': 'password-manager-dev'}]),
            ('secrets.pm.proposal', {'proposal': 'p0000000000000000'}, None,
             [{'operation': 'pm.proposal', 'alias': 'password-manager', 'proposal': 'p0000000000000000'}]),
            ('secrets.pm.entry.remove', {'alias': 'password-manager', 'account': DEMO_ID, 'entry': E2}, None,
             [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'remove_entry', 'account': DEMO_ID,
               'entry': E2}]),
            ('secrets.pm.account.move', {'alias': 'password-manager', 'account': DEMO_ID, 'to': '/work/example/demo'},
             None, [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'move_account', 'account': DEMO_ID,
                     'to': '/work/example/demo/'}]),
            ('secrets.pm.note', {'alias': 'password-manager', 'account': GITHUB, 'clear': True}, None,
             [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'note', 'account': GITHUB,
               'note_b64': None}]),
            ('secrets.pm.account.add', {'alias': 'password-manager', 'account': '/home/router/admin/', 'label': 'Router',
                                        'origins': ['http://192.168.99.1'], 'auth': 'password'}, None,
             [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'add_account',
               'account': '/home/router/admin/',
               'record': {'label': 'Router', 'origins': ['http://192.168.99.1'], 'auth': 'password'}}]),
            ('secrets.pm.account.edit', {'alias': 'password-manager', 'account': GITHUB, 'username': 'user9',
                                         'clear': ['login_url']}, None,
             [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'meta', 'account': GITHUB,
               'changes': {'username': 'user9', 'login_url': None}}]),
            ('secrets.pm.field.remove', {'alias': 'password-manager', 'account': GITHUB, 'field': 'TOTP_SEED'}, None,
             [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'remove_field', 'account': GITHUB,
               'field': 'TOTP_SEED'}]),
            ('secrets.pm.account.remove', {'alias': 'password-manager', 'account': '/home/unifi/admin'}, None,
             [{'operation': 'pm.write', 'alias': 'password-manager', 'action': 'remove_account',
               'account': '/home/unifi/admin/'}]),
        )
        self.broker.proposals['p0000000000000000'] = {
            'id': 'p0000000000000000', 'state': 'declined', 'kind': 'switch', 'account': {'id': DEMO_ID},
            'old_entry': E1, 'new_entry': E2, 'expires_at': NOW, 'decided': None, 'applied': None, 'sync': None}
        for cid, args, ephemeral, expected in cases:
            with self.subTest(cid):
                before = len(self.broker.requests)
                reply = self.row(cid, args, ephemeral)
                op_id = reply['op']['id']
                result = reply.get('result') or self.admin.result(op_id, 1)
                self.assertTrue(result.get('ok'), result)
                sent = self.broker.requests[before:]
                self.assertEqual({r['label'] for r in sent}, {op_id}, 'every request names its operation for the audit')
                if expected is not None:
                    self.assertEqual([{k: v for k, v in r.items() if k != 'label'} for r in sent], expected)
                launch = [a for a in self.runner.argvs if a[0] == 'systemd-run'][-1]
                self.assertIn('--wait' if caps.get(cid).cls == 'O' else '--no-block', launch)
                self.assertIn('--unit=' + adm.GOVR + op_id[3:] + '-1', launch)
                self.assertClean({k: v for k, v in reply.items() if k != 'ephemeral'})
        self.assertEqual(self.broker.accounts[DEMO_ID]['path'], '/work/example/demo/')

    def test_nothing_reaches_the_password_manager_except_through_the_broker(self):
        """Contract section 7: no row opens the store, takes the broker's lock or journal, or reaches the project."""
        import ce_password_manager as pm
        source = pathlib.Path(fam.__file__).read_text()
        for word in ('ce_password_manager', 'pm.Vault', 'Journal(', 'write.lock', 'ce_pm_store', 'pm_binding'):
            self.assertNotIn(word, source)
        boom = AssertionError('the Password Manager was reached directly')
        with patch.object(pm, 'Vault', side_effect=boom), patch.object(pm, 'write', side_effect=boom), \
                patch.object(s, 'Client', side_effect=boom), patch.object(s, 'protected_json', side_effect=boom):
            for cid, args in (('secrets.pm.tree', {}), ('secrets.pm.value', {'account': DEMO, 'field': 'NOTE'}),
                              ('secrets.pm.entry.remove', {'alias': 'password-manager', 'account': DEMO, 'entry': E2})):
                with self.subTest(cid):
                    reply = self.row(cid, args)
                    self.assertTrue((reply.get('result') or {}).get('ok') or
                                    self.admin.result(reply['op']['id'], 1)['ok'])

    def test_a_refusal_is_a_definite_failure_with_the_brokers_code_and_no_value(self):
        for code in ('refused', 'busy', 'conflict', 'store_corrupt', 'store_not_initialized', 'not_bound'):
            with self.subTest(code):
                self.broker.faults = {('pm.write', None): code}
                reply = self.row('secrets.pm.entry.remove', {'alias': 'password-manager', 'account': DEMO, 'entry': E2})
                op = self.store.read(reply['op']['id'])
                result = self.admin.result(op['id'], 1)
                self.assertEqual((op['state'], result['code'], result['outcome']), ('failed', code, 'failed'))
                self.assertIn(s.MESSAGES[code][:30], result['verdict'])
                self.assertClean(reply)
        self.broker.faults = {('pm.tree', None): 'store_missing'}
        reply = self.row('secrets.pm.tree')
        self.assertEqual((reply['op']['state'], reply['result']['code']), ('failed', 'store_missing'))
        # An uncertain code is uncertain only after a write: a read that got one changed nothing.
        self.broker.faults = {('pm.tree', None): 'unknown_outcome', ('pm.write', None): 'unknown_outcome'}
        reply = self.row('secrets.pm.tree')
        self.assertEqual((reply['op']['state'], reply['result']['code']), ('failed', 'unknown_outcome'))
        reply = self.row('secrets.pm.note', {'alias': 'password-manager', 'account': DEMO, 'clear': True})
        self.assertEqual(self.store.read(reply['op']['id'])['state'], 'unknown')

    def test_a_lost_answer_to_a_write_is_unknown_and_never_repeated(self):
        self.broker.faults = {('pm.write', None): 'lost'}
        reply = self.row('secrets.pm.account.move', {'alias': 'password-manager', 'account': DEMO,
                                                     'to': '/work/example/demo/'})
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'unknown')
        self.assertEqual(self.admin.result(op['id'], 1)['outcome'], 'unknown')
        self.assertIn('does not repeat it', op['verdict'])
        self.assertEqual(len(self.requests('pm.write')), 1)
        self.assertEqual(self.broker.accounts[DEMO_ID]['path'], '/work/example/demo/', 'the effect was applied')
        # A lost answer to a read changed nothing: it fails definitely and may simply be asked again.
        self.broker.faults = {('pm.tree', None): 'lost'}
        reply = self.row('secrets.pm.tree')
        self.assertEqual((reply['op']['state'], reply['result']['outcome']), ('failed', 'failed'))

    def test_a_broker_that_is_not_listening_changes_nothing(self):
        for error in (FileNotFoundError('no socket'), ConnectionRefusedError('not listening'),
                      PermissionError('no access')):
            with self.subTest(type(error).__name__), patch.object(s, 'exchange', side_effect=error):
                reply = self.row('secrets.pm.note', {'alias': 'password-manager', 'account': DEMO, 'clear': True})
            self.assertEqual(self.store.read(reply['op']['id'])['state'], 'failed')
            self.assertEqual(self.admin.result(reply['op']['id'], 1)['code'], 'unavailable')


# ---------- tree, search, show ----------

class ReadTests(Case):
    def test_the_tree_and_search_have_accounts_and_entry_ids_but_no_values_or_notes(self):
        reply = self.row('secrets.pm.tree')
        data = reply['result']['data']
        demo = next(a for a in data['accounts'] if a['path'] == DEMO)
        self.assertEqual((demo['has_note'], demo['default'], [e['id'] for e in demo['history']]), (True, E1, [E1, E2]))
        self.assertEqual(reply['result']['native'], {'alias': 'password-manager', 'accounts': 6, 'complete': True})
        self.assertEqual(data['adoption'], {'state': 'complete'})
        found = self.row('secrets.pm.search', {'query': 'SYNTHETIC memo'})
        self.assertEqual([a['id'] for a in found['result']['data']['accounts']], [DEMO_ID])
        self.assertEqual(found['result']['data']['matched'], {DEMO_ID: ['note']})
        self.assertTrue(found['result']['data']['accounts'][0]['has_note'])
        self.assertNotIn('ephemeral', found)
        self.assertClean(reply, found)

    def test_show_is_one_account_with_its_pending_proposal_and_recent_audit(self):
        self.broker.proposals['p1111111111111111'] = {
            'id': 'p1111111111111111', 'state': 'pending', 'kind': 'switch',
            'account': {'id': DEMO_ID, 'path': DEMO}, 'old_entry': E1, 'new_entry': E2, 'expires_at': NOW,
            'decided': None, 'applied': None, 'sync': None}
        reply = self.row('secrets.pm.show', {'account': DEMO_ID})
        data = reply['result']['data']
        self.assertEqual((data['account']['path'], [p['id'] for p in data['proposals']]), (DEMO, ['p1111111111111111']))
        self.assertTrue(data['recent'])
        self.assertIn('a Default change pending', reply['result']['verdict'])
        absent = self.row('secrets.pm.show', {'account': '/personal/none/here/'})
        self.assertEqual((absent['op']['state'], absent['result']['code']), ('failed', 'absent'))
        self.assertClean(reply, absent)

    def test_a_value_in_an_answer_never_reaches_a_record_even_from_a_broker_that_sent_one(self):
        """_clean is the second line: a metadata answer that wrongly carried a value loses it before storage."""
        tree = self.broker.op_tree

        def leaky(req):
            out = tree(req)
            out['accounts'][0]['note'] = NOTE
            out['accounts'][0]['history'][0]['value_b64'] = api.to_b64(PASS1)
            return out
        self.broker.op_tree = leaky
        reply = self.row('secrets.pm.tree')
        self.assertTrue(reply['result']['ok'])
        self.assertClean(reply)


# ---------- reading a value into Hermes's context: the ephemeral output ----------

class ValueTests(Case):
    def test_the_value_comes_back_once_to_the_waiting_caller_and_nowhere_else(self):
        reply = self.row('secrets.pm.value', {'account': DEMO, 'field': 'PASSWORD'})
        self.assertEqual(reply['ephemeral'], {'value': PASS1}, 'exact: edge spaces and non-ASCII kept')
        result = reply['result']
        self.assertEqual(result['native'], {'account_id': DEMO_ID, 'field': 'PASSWORD', 'entry': E1, 'default': True,
                                            'alias': 'password-manager', 'account': DEMO})
        self.assertEqual(result['ephemeral'], 'returned once to the waiting caller; not kept')
        self.assertEqual(json.dumps(reply).count(json.dumps(PASS1)[1:-1]), 1, 'once, in `ephemeral` only')
        self.assertIn('--pipe', self.launches()[-1])
        self.assertClean({k: v for k, v in reply.items() if k != 'ephemeral'})
        # What Hermes can ask for later holds no value: the operation's view and result, and admin.ops.
        import ce_hermes_broker as hb
        later = hb.admin_ops(self.admin, {'op': reply['op']['id']})
        self.assertNoValue(json.dumps(later))
        entry = self.row('secrets.pm.value', {'account': DEMO_ID, 'field': 'PASSWORD', 'entry': E2})
        self.assertEqual((entry['ephemeral'], entry['result']['native']['default']), ({'value': PASS2}, False))
        note = self.row('secrets.pm.value', {'account': DEMO, 'field': 'NOTE'})
        self.assertEqual(note['ephemeral'], {'value': NOTE})
        self.assertClean()

    def test_a_step_with_no_caller_on_its_pipe_drops_the_output(self):
        """Stdout that is not a waiting caller's pipe (a detached unit's is the journal) never gets a value."""
        self.runner.no_caller = True
        reply = self.row('secrets.pm.value', {'account': DEMO, 'field': 'PASSWORD'})
        self.assertNotIn('ephemeral', reply)
        self.assertNotIn('ephemeral', json.loads(self.runner.journal[-1]))
        self.assertEqual(reply['result']['ephemeral'], 'not returned: no caller was waiting on this step; not kept')
        self.assertTrue(reply['result']['ok'])
        self.assertClean(reply)
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        self.assertTrue(ex.waiting_caller(write))
        with tempfile.TemporaryFile() as plain:
            self.assertFalse(ex.waiting_caller(plain.fileno()))

    def test_admission_takes_the_output_only_from_a_settled_ok_step_and_only_for_its_row(self):
        self.assertEqual(adm.handed_over(b'{"ok":true,"ephemeral":{"value":"x"}}\n'), {'value': 'x'})
        for out in (b'', b'not json\n', b'{"ok":true}\n', b'\xff\xfe\n', b'{"ephemeral":"x"}\n', None):
            with self.subTest(out=out):
                self.assertIsNone(adm.handed_over(out))
        # A row without an ephemeral output never forwards one, whatever its step printed.
        runner = self.admin.runner
        self.admin.runner = lambda argv, **k: (runner(argv, **k)[0], b'{"ok":true,"ephemeral":{"value":"x"}}\n', b'')
        reply = self.row('secrets.pm.tree')
        self.assertNotIn('ephemeral', reply)
        self.broker.faults = {('pm.get', None): 'absent'}
        self.admin.runner = lambda argv, **k: (runner(argv, **k)[0], b'{"ok":true,"ephemeral":{"value":"x"}}\n', b'')
        failed = self.row('secrets.pm.value', {'account': DEMO, 'field': 'PASSWORD'})
        self.assertEqual(failed['result']['code'], 'absent')
        self.assertNotIn('ephemeral', failed)

    def test_a_read_asked_again_under_one_instruction_reads_again_and_a_retry_never_returns_values(self):
        # Explicit internal action names, with the owner's message as their source.
        source = self.instruction()
        req = {'v': 3, 'capability': 'secrets.pm.value', 'source': source,
               'args': {'account': DEMO, 'field': 'PASSWORD'}}
        first = self.admin.request(dict(req, client_ref='read-1'), self.integration())
        again = self.admin.request(dict(req, client_ref='read-2'), self.integration())
        self.assertNotEqual(first['op']['id'], again['op']['id'])
        self.assertEqual((first['ephemeral'], again['ephemeral']), ({'value': PASS1}, {'value': PASS1}))
        retried = self.admin.request(dict(req, client_ref='read-2'), self.integration())
        self.assertTrue(retried['duplicate'])
        self.assertNotIn('ephemeral', retried)
        self.assertIn('new client_ref', retried['note'])
        self.assertNoValue(json.dumps(retried))
        req = {'v': 3, 'capability': 'secrets.pm.default.propose', 'source': self.instruction(), 'client_ref': 'prop-1',
               'args': {'alias': 'password-manager', 'account': DEMO, 'kind': 'switch', 'entry': E2}}
        proposed = self.admin.request(req, self.integration())
        self.assertIn('ephemeral', proposed)
        duplicate = self.admin.request(req, self.integration())
        self.assertTrue(duplicate['duplicate'])
        self.assertNotIn('ephemeral', duplicate)
        self.assertIn('kept nowhere', duplicate['note'])
        self.assertNoValue(json.dumps(duplicate))
        self.assertEqual(len(self.requests('pm.propose')), 1)


# ---------- secrets.reveal of a Password Manager name ----------

class RevealTests(Case):
    def sent(self):
        sent = []

        def control(req, fds=()):
            sent.append((req, relay.sealed_bytes(fds[0], req['utf8_size'], 1 << 16).decode('utf-8')))
            return {'ok': True, 'sent': True, 'message_id': 88, 'exact': True}
        return sent, control

    def test_a_name_is_read_through_the_broker_and_goes_to_the_dm_exactly(self):
        sent, control = self.sent()
        step = {'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.reveal',
                'args': {'alias': 'password-manager', 'name': 'PERSONAL_EXAMPLE_DEMO_PASSWORD'}}
        out = fam.reveal(step, control=control)
        [(req, value)] = sent
        self.assertEqual(value, PASS1)
        self.assertEqual(self.requests(), [{'operation': 'pm.get', 'alias': 'password-manager',
                                            'name': 'PERSONAL_EXAMPLE_DEMO_PASSWORD', 'label': 'op-0123456789ab'}])
        self.assertEqual(req['label'], 'password-manager/PERSONAL_EXAMPLE_DEMO_PASSWORD (you asked OM Hermes for it):')
        self.assertEqual((out['native']['entry'], out['native']['default']), (E1, True))
        self.assertNoValue(json.dumps(out) + json.dumps(req))

    def test_reveal_takes_a_history_entry_and_still_never_returns_the_value(self):
        sent, control = self.sent()
        out = fam.reveal({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.reveal',
                          'args': {'alias': 'password-manager', 'name': 'PERSONAL_EXAMPLE_DEMO_PASSWORD', 'entry': E2}},
                         control=control)
        self.assertEqual(sent[0][1], PASS2)
        self.assertEqual(self.requests()[-1]['entry'], E2)
        self.assertIn(', history entry ' + E2, sent[0][0]['label'])
        self.assertEqual(out['native']['default'], False)
        self.assertNoValue(json.dumps(out))

    def test_an_unknown_name_sends_nothing(self):
        sent, control = self.sent()
        for name in ('NOPE_NOPE_PASSWORD', 'PERSONAL_EXAMPLE_DEMO_NOTHING'):
            with self.subTest(name), self.assertRaises(ex.StepError) as e:
                fam.reveal({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.reveal',
                            'args': {'alias': 'password-manager', 'name': name}}, control=control)
            self.assertEqual(e.exception.code, 'secret')
            self.assertIn('absent', str(e.exception))
        self.assertEqual(sent, [])

    def test_through_admission_the_record_never_holds_the_revealed_value(self):
        sent, control = self.sent()
        with patch.object(relay, 'control', side_effect=control):
            reply = self.row('secrets.reveal', {'alias': 'password-manager', 'name': 'PERSONAL_EXAMPLE_DEMO_PASSWORD',
                                                'entry': E2})
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'succeeded', op.get('verdict'))
        self.assertEqual(sent[0][1], PASS2)
        self.assertNotIn('ephemeral', reply, 'a reveal goes to the owner, never back to Hermes')
        self.assertClean(reply)


# ---------- adding passwords: the owner's Telegram reply and an ephemeral input ----------

class TelegramInputTests(Case):
    def enrol(self, account=DEMO, **extra):
        return self.row('secrets.pm.password', {'alias': 'password-manager', 'account': account, **extra})

    def test_a_reply_for_an_account_with_a_default_joins_its_history_and_the_default_stays(self):
        reply = self.enrol()
        op_id = reply['op']['id']
        self.assertEqual((reply['run'], reply['op']['status']), ('waiting-input', 'waiting'))
        self.assertEqual(self.requests(), [], 'nothing reaches the broker before the owner answers')
        out = self.deliver(op_id)
        self.assertEqual((out['ok'], out['used'], out['outcome']), (True, True, 'saved'), out)
        sets, adds = self.requests('pm.write')
        self.assertEqual({k: v for k, v in sets.items() if k != 'value_b64'},
                         {'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                          'field': 'PASSWORD', 'label': op_id})
        self.assertEqual(adds['action'], 'add_entry')
        self.assertEqual(api.from_b64(adds['value_b64']), TELEGRAM, 'exactly the owner\'s bytes')
        self.assertNotIn('as_default', adds, 'never a Default change')
        demo = self.broker.accounts[DEMO_ID]
        self.assertEqual((demo['default'], demo['history'][-1]['value']), (E1, TELEGRAM))
        result = self.admin.result(op_id, 1)
        self.assertEqual((result['native']['field'], result['native']['action']), ('PASSWORD', 'add_entry'))
        self.assertIn('the Default is unchanged', out['message'])
        self.assertIsInstance(self.runner.stdins[-1], int, 'the sealed file went to the step as its stdin')
        self.assertClean(reply, out)

    def test_an_accounts_first_password_becomes_its_default(self):
        self.broker.add('/personal/new/user1/', '55555555-5555-4555-8555-555555555555', 'New', 'https://new.example.test',
                        'user1', [])
        op_id = self.enrol('/personal/new/user1/')['op']['id']
        out = self.deliver(op_id)
        self.assertEqual(out['outcome'], 'saved')
        self.assertEqual([r['action'] for r in self.requests('pm.write')], ['set'])
        self.assertIn('as its Default (its first password)', out['message'])
        self.assertClean(out)

    def test_a_totp_seed_is_set_and_a_refused_one_fails_definitely(self):
        op_id = self.enrol(field='TOTP_SEED')['op']['id']
        self.assertEqual(self.deliver(op_id, 'JBSWY3DPEHPK3PXP')['outcome'], 'saved')
        op_id = self.row('secrets.pm.password', {'alias': 'password-manager', 'account': DEMO,
                                                 'field': 'TOTP_SEED'})['op']['id']
        out = self.deliver(op_id, 'not a seed P@ss-1-sentinel')
        self.assertEqual(out['outcome'], 'refused')
        self.assertEqual(self.store.read(op_id)['state'], 'failed')
        self.assertClean(out)

    def test_a_second_answer_a_wrong_prompt_or_an_expired_request_is_refused_unused(self):
        op_id = self.enrol()['op']['id']
        self.assertEqual(self.deliver(op_id, prompt=PROMPT + 1)['error'], 'prompt')
        self.admin.wall = lambda: 1790003600 + 601
        self.assertEqual(self.deliver(op_id)['error'], 'expired')
        self.admin.wall = lambda: 1790003600
        self.assertEqual(self.deliver(op_id)['outcome'], 'saved')
        again = self.deliver(op_id, update_id=9002)
        self.assertEqual((again['ok'], again['used'], again['error']), (False, False, 'state'))
        self.assertEqual(len([a for a in self.runner.argvs if a and a[0] == 'systemd-run']), 1)
        self.assertEqual(self.deliver('op-ffffffffffff')['error'], 'op')

    def test_only_a_sealed_file_within_the_limit_is_passed_on(self):
        op_id = self.enrol()['op']['id']
        with tempfile.TemporaryFile() as plain:
            plain.write(b'plain-file')
            plain.flush()
            self.assertEqual(self.deliver(op_id, fd=os.dup(plain.fileno()))['error'], 'file')
        self.assertEqual(self.deliver(op_id, 'x' * (adm.MAX_INPUT_BYTES + 1))['error'], 'file')
        sneaked = self.admin.internal({'v': 1, 'op': 'pm.input.deliver', 'request_id': op_id, 'update_id': 1,
                                       'prompt_message_id': PROMPT, 'value': 'x'}, self.RELAY, None, [])
        self.assertEqual((sneaked['used'], sneaked['error']), (False, 'request'), 'a value is never JSON text')
        self.assertEqual(self.store.read(op_id)['input']['state'], 'waiting')
        self.assertEqual(self.runner.argvs, [])

    def test_the_owner_cancelling_expiry_and_a_stop_end_it_with_nothing_written(self):
        for i, (end, state) in enumerate(((lambda op: self.admin.internal({'v': 1, 'op': 'pm.input.closed',
                                                                         'request_id': op, 'state': 'expired'},
                                                                        self.RELAY), 'failed'),
                                          (lambda op: self.admin.cancel(op, self.hermes()), 'safely-stopped'))):
            with self.subTest(i):
                op_id = self.enrol()['op']['id']
                end(op_id)
                op = self.store.read(op_id)
                self.assertEqual((op['state'], op['input']['state']), (state, 'closed'))
                self.assertEqual(self.deliver(op_id)['error'], 'state')
        op_id = self.enrol()['op']['id']
        self.admin.stop('telegram-owner', '/ce_stop')
        self.assertEqual(self.store.read(op_id)['state'], 'safely-stopped')
        self.assertEqual(self.requests(), [])

    def test_enrolment_needs_the_owners_instruction_and_never_takes_a_value_as_an_input(self):
        req = {'v': 3, 'capability': 'secrets.pm.password', 'client_ref': 'enrol-x',
               'args': {'alias': 'password-manager', 'account': DEMO}}
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request(req, self.integration())
        self.assertEqual(e.exception.code, 'source')
        with self.assertRaises(adm.Refusal) as e:
            self.admin.request(dict(req, source={'kind': 'telegram'}, ephemeral={'value': GIVEN}), self.integration())
        self.assertEqual(e.exception.code, 'ephemeral', 'this row takes its value from the owner\'s reply')
        self.assertEqual(self.store.list(), [])


class EphemeralInputTests(Case):
    def add(self, value=GIVEN, account=DEMO, client_ref=None):
        return self.row('secrets.pm.entry.add', {'alias': 'password-manager', 'account': account}, {'value': value},
                        client_ref=client_ref)

    def test_a_password_the_owner_gave_hermes_reaches_the_step_in_a_sealed_file_and_no_record(self):
        reply = self.add()
        op_id = reply['op']['id']
        self.assertTrue(reply['result']['ok'], reply['result'])
        [launch] = [a for a in self.runner.argvs if a and a[0] == 'systemd-run']
        self.assertIn('--pipe', launch)
        self.assertIsInstance(self.runner.stdins[-1], int)
        sets, adds = self.requests('pm.write')
        self.assertEqual(sets['action'], 'set')
        self.assertEqual((adds['action'], api.from_b64(adds['value_b64'])), ('add_entry', GIVEN))
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], E1, 'never a Default change')
        op = self.store.read(op_id)
        self.assertEqual(op['args'], {'alias': 'password-manager', 'account': DEMO})
        self.assertEqual(op['request_digest'], st.digest({
            'capability': 'secrets.pm.entry.add', 'args': op['args'], 'initiator': 'admission',
            'source': {k: op['source'][k] for k in ('kind', 'update_id')}, 'client_ref': op['client_ref']}),
            'the digest covers args and the action\'s name, never the value')
        self.assertFalse(op['once'], 'its record cannot tell two values apart')
        self.assertClean(reply)

    def test_two_values_under_one_instruction_are_two_actions_named_by_their_client_refs(self):
        source = self.instruction()
        for ref, value in (('given-1', GIVEN), ('given-2', TELEGRAM)):
            reply = self.admin.request({'v': 3, 'capability': 'secrets.pm.entry.add', 'source': source,
                                        'client_ref': ref, 'ephemeral': {'value': value},
                                        'args': {'alias': 'password-manager', 'account': DEMO}}, self.integration())
            self.assertTrue(reply['result']['ok'])
        self.assertEqual([e['value'] for e in self.broker.accounts[DEMO_ID]['history'][-2:]], [GIVEN, TELEGRAM])
        retry = self.admin.request({'v': 3, 'capability': 'secrets.pm.entry.add', 'source': source,
                                    'client_ref': 'given-1', 'ephemeral': {'value': GIVEN},
                                    'args': {'alias': 'password-manager', 'account': DEMO}}, self.integration())
        self.assertTrue(retry['duplicate'], 'a retry of the same action does it once')
        self.assertEqual(len(self.broker.accounts[DEMO_ID]['history']), 4)
        self.assertClean(retry)

    def test_an_ephemeral_direct_step_keeps_its_reservation_when_control_cannot_be_read(self):
        source = self.instruction()
        req = {'v': 3, 'capability': 'secrets.pm.entry.add', 'source': source, 'client_ref': 'eio-1',
               'args': {'alias': 'password-manager', 'account': DEMO}, 'ephemeral': {'value': GIVEN}}
        binding = self.admin.effect_binding
        real_open = os.open

        def failing_open(path, flags, *args, **kwargs):
            if pathlib.Path(path) == self.store.state_path:
                raise OSError(errno.EIO, 'ephemeral direct step control read')
            return real_open(path, flags, *args, **kwargs)

        def fail_after_reservation(op, *args, **kwargs):
            if op.get('reserved'):
                with patch.object(st.os, 'open', side_effect=failing_open):
                    return binding(op, *args, **kwargs)
            return binding(op, *args, **kwargs)

        with patch.object(self.admin, 'effect_binding', side_effect=fail_after_reservation):
            with self.assertRaises(adm.Refusal) as failure:
                self.admin.request(dict(req), self.integration())
        self.assertEqual(failure.exception.code, 'control_state_unavailable')
        [held] = self.store.open_ops()
        self.assertEqual((held['state'], bool(held.get('reserved'))), ('planned', True))
        self.assertIn('needs a check', held['needs_check'])
        self.assertFalse(held.get('steps'))
        [recovered] = self.admin.reconcile()
        self.assertEqual((recovered['id'], recovered['state']), (held['id'], 'interrupted'))
        self.assertNotIn('reserved', recovered)

    def test_a_second_value_is_never_taken_for_an_open_or_unknown_first_one(self):
        self.broker.faults = {('pm.write', None): 'lost'}
        source = self.instruction()
        req = {'v': 3, 'capability': 'secrets.pm.entry.add', 'source': source,
               'args': {'alias': 'password-manager', 'account': GITHUB}}
        first = self.admin.request(dict(req, client_ref='add-1', ephemeral={'value': GIVEN}), self.integration())
        self.assertEqual(self.store.read(first['op']['id'])['state'], 'unknown')
        self.broker.faults = {}
        second = self.admin.request(dict(req, client_ref='add-2', ephemeral={'value': TELEGRAM}), self.integration())
        self.assertNotIn('duplicate', second)
        self.assertNotEqual(first['op']['id'], second['op']['id'])
        self.assertTrue(second['result']['ok'], second['result'])
        values = [e['value'] for e in self.broker.accounts[GITHUB_ID]['history']]
        self.assertEqual(values[-1], TELEGRAM, 'the second password was saved, not taken for the first')
        self.assertNotIn(GIVEN, values, 'the lost first request reached the broker once and was never repeated')
        self.assertEqual(len([r for r in self.requests('pm.write') if r['account'] == GITHUB]), 3)
        self.assertClean(first, second)

    def test_a_value_already_held_is_refused_definitely(self):
        reply = self.add(PASS2)
        self.assertEqual((self.store.read(reply['op']['id'])['state'], reply['result']['code']),
                         ('failed', 'duplicate_value'))
        self.assertClean(reply)

    def test_a_missing_misplaced_or_invalid_value_is_refused_before_anything_is_recorded(self):
        base = {'v': 3, 'capability': 'secrets.pm.entry.add', 'client_ref': 'x-1',
                'args': {'alias': 'password-manager', 'account': DEMO}}
        for req, code in ((dict(base, source=self.instruction()), 'missing'),
                          (dict(base, source=self.instruction(), ephemeral={'value': 'a\x00' + GIVEN}), 'value'),
                          (dict(base, source=self.instruction(), args=dict(base['args'], value=GIVEN)), 'ephemeral'),
                          (dict(base, source=self.instruction(), ephemeral={'note': GIVEN}), 'ephemeral'),
                          (dict(base, source=self.instruction(), ephemeral=GIVEN), 'ephemeral')):
            with self.subTest(code=code), self.assertRaises(adm.Refusal) as e:
                self.admin.request(req, self.integration())
            self.assertEqual(e.exception.code, code)
            self.assertNoValue(str(e.exception))
        self.assertEqual((self.store.list(), self.requests()), ([], []))
        self.assertClean()

    def test_a_step_without_its_sealed_file_changes_nothing(self):
        """The executor reads only a sealed memory file: a pipe (systemd-run's stdin without one) is refused."""
        read, write = os.pipe()
        os.write(write, json.dumps({'value': GIVEN}).encode())
        os.close(write)
        try:
            with self.assertRaises(ex.StepError) as e:
                fam.pm_entry_add({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.pm.entry.add',
                                  'args': {'alias': 'password-manager', 'account': DEMO}}, stdin=read)
        finally:
            os.close(read)
        self.assertEqual((e.exception.code, e.exception.definite), ('input', True))
        for doc in (b'[1]', b'{"value": 7}', b'\xff', b'{"other": "x"}'):
            fd = ce_delivery.sealed(doc)
            try:
                with self.subTest(doc), self.assertRaises(ex.StepError) as e:
                    fam.pm_entry_add({'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.pm.entry.add',
                                      'args': {'alias': 'password-manager', 'account': DEMO}}, stdin=fd)
                self.assertEqual(e.exception.code, 'input')
            finally:
                os.close(fd)
        self.assertEqual(self.requests(), [])

    def test_notes_are_set_and_cleared_with_the_note_in_no_record(self):
        reply = self.row('secrets.pm.note', {'alias': 'password-manager', 'account': GITHUB}, {'note': NOTE + ' v2'})
        self.assertTrue(reply['result']['ok'], reply['result'])
        [sent] = self.requests('pm.write')
        self.assertEqual((sent['action'], api.from_b64(sent['note_b64'], api.MAX_NOTE)), ('note', NOTE + ' v2'))
        self.assertEqual(self.broker.accounts[GITHUB_ID]['note'], NOTE + ' v2')
        self.assertClean(reply)
        cleared = self.row('secrets.pm.note', {'alias': 'password-manager', 'account': GITHUB, 'clear': True})
        self.assertEqual(self.requests('pm.write')[-1]['note_b64'], None)
        self.assertEqual(self.broker.accounts[GITHUB_ID]['note'], '')
        self.assertClean(cleared)


# ---------- removals and restores ----------

class RemovalTests(Case):
    def test_a_history_entry_is_removed_with_a_notice_and_restored(self):
        before = len(self.relay.notices())
        reply = self.row('secrets.pm.entry.remove', {'alias': 'password-manager', 'account': DEMO, 'entry': E2})
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'succeeded', op.get('verdict'))
        self.assertIn('restorable for 30 days', self.relay.notices()[before]['text_html'], 'a notice, never a question')
        self.assertNotIn(E2, [e['id'] for e in self.broker.accounts[DEMO_ID]['history']])
        removed = self.row('secrets.pm.removed')
        [item] = removed['result']['data']['items']
        self.assertEqual((item['kind'], item['entry']['id']), ('entry', E2))
        restored = self.row('secrets.pm.restore', {'alias': 'password-manager', 'item': item['item']})
        self.assertEqual(self.store.read(restored['op']['id'])['state'], 'succeeded')
        restore = self.requests('pm.write')[-1]
        self.assertEqual({k: v for k, v in restore.items() if k != 'label'},
                         {'operation': 'pm.write', 'alias': 'password-manager', 'action': 'restore', 'account': DEMO_ID,
                          'item': item['item']})
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], E1, 'a restored entry is never the Default')
        self.assertClean(reply, removed, restored)

    def test_certificate_exceptions_are_listed_and_revoked_with_a_notice(self):
        """R8 (PR B): Hermes lists and revokes private-host certificate exceptions with typed rows; accepting one is
        browser_cert_accept, on the tab that shows the certificate."""
        exception = {'host': '192.168.99.20', 'sha256': 'a' * 64, 'error': 'net::ERR_CERT_AUTHORITY_INVALID',
                     'accepted_by': {'principal': 'owner_ui'}, 'accepted_at': NOW}
        self.broker.accounts[DEMO_ID]['cert_exceptions'] = [dict(exception), dict(exception, host='fd00::5')]
        listed = self.row('secrets.pm.cert.list')
        rows = listed['result']['data']['exceptions']
        self.assertEqual([(r['account']['id'], r['host'], r['sha256']) for r in rows],
                         [(DEMO_ID, '192.168.99.20', 'a' * 64), (DEMO_ID, 'fd00::5', 'a' * 64)])
        one = self.row('secrets.pm.cert.list', {'account': GITHUB})
        self.assertEqual(one['result']['data']['exceptions'], [])
        before = len(self.relay.notices())
        reply = self.row('secrets.pm.cert.revoke', {'alias': 'password-manager', 'account': DEMO, 'host': '[fd00::5]'})
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'succeeded', op.get('verdict'))
        self.assertIn('certificate exception', self.relay.notices()[before]['text_html'], 'a notice, never a question')
        sent = self.requests('pm.cert')[-1]
        self.assertEqual({k: v for k, v in sent.items() if k != 'label'},
                         {'operation': 'pm.cert', 'alias': 'password-manager', 'account': DEMO, 'action': 'revoke',
                          'host': 'fd00::5'})
        self.assertEqual([e['host'] for e in self.broker.accounts[DEMO_ID]['cert_exceptions']], ['192.168.99.20'])
        again = self.row('secrets.pm.cert.revoke', {'alias': 'password-manager', 'account': DEMO, 'host': 'fd00::5'})
        self.assertEqual(self.admin.result(again['op']['id'], 1)['code'], 'not_found')
        self.assertClean(listed, one, reply, again)

    def test_the_default_entry_and_the_default_password_are_never_removed_by_hermes(self):
        for cid, args in (('secrets.pm.entry.remove', {'entry': E1}), ('secrets.pm.field.remove', {'field': 'PASSWORD'})):
            with self.subTest(cid):
                reply = self.row(cid, {'alias': 'password-manager', 'account': DEMO, **args})
                op = self.store.read(reply['op']['id'])
                result = self.admin.result(op['id'], 1)
                self.assertEqual((op['state'], result['code']), ('failed', 'confirmation_required'))
                self.assertIn('secrets.pm.default.propose kind remove_default', result['verdict'])
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], E1)

    def test_an_account_is_removed_recoverably_and_restored_with_its_own_default(self):
        reply = self.row('secrets.pm.account.remove', {'alias': 'password-manager', 'account': DEMO})
        self.assertEqual(self.store.read(reply['op']['id'])['state'], 'succeeded')
        self.assertNotIn(DEMO_ID, self.broker.accounts)
        [item] = self.broker.removed
        restored = self.row('secrets.pm.restore', {'alias': 'password-manager', 'item': item['item']})
        self.assertEqual(self.store.read(restored['op']['id'])['state'], 'succeeded')
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], E1)
        missing = self.row('secrets.pm.restore', {'alias': 'password-manager', 'item': 'r9999999999999999'})
        self.assertEqual(self.admin.result(missing['op']['id'], 1)['code'], 'absent')
        self.assertClean(reply, restored, missing)


# ---------- Default proposals ----------

class ProposalTests(Case):
    def propose(self, kind='switch', ephemeral=None, **args):
        return self.row('secrets.pm.default.propose', {'alias': 'password-manager', 'account': DEMO, 'kind': kind,
                                                       **args}, ephemeral)

    def test_a_proposal_returns_the_labelled_old_and_new_passwords_once_and_changes_nothing(self):
        reply = self.propose(entry=E2)
        self.assertEqual(reply['ephemeral'], {'old': {'label': 'old (current Default)', 'value': PASS1},
                                              'new': {'label': 'new (proposed Default)', 'value': PASS2}})
        [sent] = self.requests('pm.propose')
        self.assertEqual({k: v for k, v in sent.items() if k != 'label'},
                         {'operation': 'pm.propose', 'alias': 'password-manager', 'account': DEMO, 'kind': 'switch',
                          'entry': E2})
        result = reply['result']
        self.assertEqual((result['native']['state'], result['native']['old_entry'], result['native']['new_entry']),
                         ('pending', E1, E2))
        self.assertIn('labelled old and new', result['verdict'])
        self.assertIn('Telegram and the private UI', result['verdict'])
        self.assertEqual(result['native']['channels'], ['telegram', 'ui'])
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], E1, 'only the owner\'s confirmation changes it')
        self.assertIn('--pipe', self.launches()[-1], 'a row with an ephemeral output waits')
        self.assertClean({k: v for k, v in reply.items() if k != 'ephemeral'})

    def test_add_default_takes_the_new_password_as_an_ephemeral_input(self):
        reply = self.propose('add_default', {'value': GIVEN})
        self.assertEqual(reply['ephemeral']['new']['value'], GIVEN)
        self.assertEqual(api.from_b64(self.requests('pm.propose')[0]['value_b64']), GIVEN)
        self.assertEqual(self.broker.accounts[DEMO_ID]['default'], E1)
        self.assertClean({k: v for k, v in reply.items() if k != 'ephemeral'})

    def test_remove_default_without_a_successor_proposes_no_new_password(self):
        self.broker.accounts[DEMO_ID]['history'] = self.broker.accounts[DEMO_ID]['history'][:1]
        reply = self.propose('remove_default')
        self.assertEqual(reply['ephemeral']['new'], {'label': 'new (proposed Default)', 'value': None})
        self.assertEqual(reply['ephemeral']['old']['value'], PASS1)

    def test_a_refused_proposal_fails_definitely_without_values(self):
        for code in ('proposal_pending', 'proposal_limit', 'rate_limited', 'relay_unavailable', 'too_long'):
            with self.subTest(code):
                self.broker.faults = {('pm.propose', None): code}
                reply = self.propose(entry=E2)
                self.assertEqual((reply['op']['state'], reply['result']['code']), ('failed', code))
                self.assertNotIn('ephemeral', reply)
                self.assertClean(reply)

    def test_a_ui_only_proposal_names_the_passwords_page_and_never_claims_telegram_delivery(self):
        self.broker.proposal_channels = ['ui']
        for why in ('relay_unavailable', 'too_long'):
            with self.subTest(telegram=why):
                self.broker.proposals = {}
                self.broker.proposal_telegram = why
                reply = self.propose(entry=E2)
                result = reply['result']
                self.assertEqual(result['native']['channels'], ['ui'])
                self.assertEqual(result['data']['telegram'], why)
                self.assertIn('OS asked the owner in the private UI', result['verdict'])
                self.assertIn('Open the Passwords page', result['verdict'])
                self.assertNotIn('Telegram', result['verdict'])
                self.assertEqual(reply['ephemeral']['old']['value'], PASS1)
                self.assertEqual(reply['ephemeral']['new']['value'], PASS2)
                self.assertClean({k: v for k, v in reply.items() if k != 'ephemeral'})

    def test_the_status_row_waits_boundedly_and_reports_the_outcome_without_values(self):
        pid = self.propose(entry=E2)['result']['native']['proposal']
        sleeps, now = [], [0.0]

        def sleep(n):
            sleeps.append(n)
            now[0] += n
        with patch('time.sleep', side_effect=sleep), patch('time.monotonic', side_effect=lambda: now[0]):
            self.broker.applied_after = 3
            reply = self.row('secrets.pm.proposal', {'proposal': pid, 'wait_seconds': 30})
        self.assertEqual(reply['result']['native']['state'], 'applied')
        self.assertEqual(reply['result']['data']['decided']['channel'], 'telegram')
        self.assertEqual(len(self.requests('pm.proposal')), 3)
        self.assertTrue(sleeps and all(0 < n <= fam.PROPOSAL_POLL_S for n in sleeps))
        self.assertIn('--property=RuntimeMaxSec=90', self.launches()[-1], 'its own wait plus the broker\'s answer')
        self.broker.applied_after = None
        self.broker.proposals[pid]['state'] = 'pending'
        now[0], polls = 0.0, len(self.requests('pm.proposal'))
        with patch('time.sleep', side_effect=sleep), patch('time.monotonic', side_effect=lambda: now[0]):
            still = self.row('secrets.pm.proposal', {'proposal': pid, 'wait_seconds': 9})
        self.assertEqual(len(self.requests('pm.proposal')) - polls, 4, 'asked at 0, 3, 6 and 9 seconds')
        self.assertEqual(still['result']['native']['state'], 'pending', 'a bounded wait answers pending at its end')
        once = self.row('secrets.pm.proposal', {'proposal': pid})
        self.assertEqual(once['result']['native']['state'], 'pending')
        self.assertClean(reply, still, once)


# ---------- bulk sync ----------

class SyncTests(Case):
    NAMES = ['github.example.test', 'vercel', 'neon', 'unifi', 'google']

    def test_a_five_name_request_gives_one_result_per_account_and_reports_ambiguity_and_absence(self):
        self.broker.faults = {('pm.sync', '33333331-3333-4333-8333-333333333333'): 'unavailable'}   # unifi fails
        reply = self.row('secrets.pm.sync', {'alias': 'password-manager', 'action': 'on', 'names': self.NAMES})
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'succeeded', op.get('verdict'))
        result = self.admin.result(op['id'], 1)
        data = result['data']
        self.assertEqual({r['name']: r['status'] for r in data['resolution']},
                         {'github.example.test': 'ok', 'vercel': 'ok', 'neon': 'not_found', 'unifi': 'ok',
                          'google': 'ambiguous'})
        google = next(r for r in data['resolution'] if r['name'] == 'google')
        self.assertEqual(len(google['accounts']), 2, 'an ambiguous name names its candidates')
        self.assertEqual([(r['path'], r['outcome']) for r in data['results']],
                         [(GITHUB, 'added'), ('/dev/vercel/user1/', 'added'), ('/home/unifi/admin/', 'unavailable')])
        self.assertEqual(data['counts'], {'added': 2, 'unavailable': 1})
        self.assertEqual([r['account'] for r in self.requests('pm.sync')],
                         [GITHUB_ID, '33333330-3333-4333-8333-333333333333', '33333331-3333-4333-8333-333333333333'])
        self.assertEqual(self.requests('pm.resolve')[0]['names'], self.NAMES)
        for words in ('3 accounts', 'not found: neon', 'ambiguous: google'):
            self.assertIn(words, op['verdict'])
        self.assertClean(reply)

    def test_all_takes_every_match_and_a_lost_answer_on_one_account_is_unknown_for_it_alone(self):
        self.broker.faults = {('pm.sync', '33333332-3333-4333-8333-333333333333'): 'lost'}
        for account in self.broker.accounts.values():
            account['sync']['marked'] = True
        reply = self.row('secrets.pm.sync', {'alias': 'password-manager', 'action': 'now', 'names': ['google'],
                                             'all': True})
        data = self.admin.result(reply['op']['id'], 1)['data']
        self.assertEqual([r['outcome'] for r in data['results']], ['unknown', 'unchanged'])
        self.assertTrue(self.requests('pm.resolve')[0]['all'])
        self.assertEqual(self.store.read(reply['op']['id'])['state'], 'succeeded')

    def test_sync_now_on_an_unmarked_account_is_refused_for_that_account_only(self):
        reply = self.row('secrets.pm.sync', {'alias': 'password-manager', 'action': 'now',
                                             'names': ['github.example.test', 'vercel']})
        data = self.admin.result(reply['op']['id'], 1)['data']
        self.assertEqual([(r['outcome'], r.get('code')) for r in data['results']],
                         [('unchanged', None), ('refused', 'refused')])

    def test_a_long_bulk_sync_stops_starting_accounts_before_its_limit(self):
        ticks = iter([0, 0, fam.SYNC_BUDGET_S + 1])
        step = {'op': 'op-0123456789ab', 'n': 1, 'capability': 'secrets.pm.sync',
                'args': {'alias': 'password-manager', 'action': 'on', 'names': ['github.example.test', 'vercel']}}
        out = fam.pm_sync(step, clock=lambda: next(ticks))
        self.assertEqual([r['outcome'] for r in out['data']['results']], ['added', 'not_attempted'])


# ---------- import ----------

class ImportTests(Case):
    def owner_file(self, data=CSV.encode()):
        seen = []
        real = fam.read_as_owner

        class Proc:
            returncode, stdout, stderr = 0, data, b''

        def read(path, **kwargs):
            def run(argv, **k):
                seen.append(argv)
                return Proc
            return real(path, run=run, **kwargs)
        return seen, read

    def test_a_file_is_read_as_the_owner_previewed_then_applied_exactly(self):
        import ce_core as c
        seen, read = self.owner_file()
        with patch.object(fam, 'read_as_owner', side_effect=read):
            preview = self.row('secrets.pm.import', {'alias': 'password-manager', 'mode': 'preview',
                                                     'path': '~/.cache/ce-dev/tasks/x/import/edge.csv'})
        self.assertEqual(seen[0], c.as_owner([fam.PYTHON, '-I', str(c.INSTALLED / 'lib/ce_delivery.py'), 'read',
                                              '~/.cache/ce-dev/tasks/x/import/edge.csv']))
        self.assertEqual(preview['ephemeral'], {'csv_sha256': CSV_SHA})
        self.assertEqual(preview['result']['native']['counts']['accounts_new'], 2)
        [sent] = self.requests('pm.import')
        self.assertEqual((sent['mode'], base64.b64decode(sent['csv_b64']).decode()), ('preview', CSV))
        self.assertNotIn(CSV_SHA, self.records(), 'nothing derived from the file is recorded')
        with patch.object(fam, 'read_as_owner', side_effect=read):
            applied = self.row('secrets.pm.import', {'alias': 'password-manager', 'mode': 'apply',
                                                     'path': '~/.cache/ce-dev/tasks/x/import/edge.csv'},
                               {'preview_sha256': preview['ephemeral']['csv_sha256']})
        self.assertTrue(applied['result']['ok'], applied['result'])
        self.assertEqual(self.requests('pm.import')[-1]['preview_sha256'], CSV_SHA)
        self.assertNotIn(CSV_SHA, self.records())
        self.assertClean({k: v for k, v in preview.items() if k != 'ephemeral'}, applied)

    def test_only_counts_and_refused_row_numbers_are_kept_whatever_the_broker_echoes(self):
        seen, read = self.owner_file()
        plain = self.broker.op_import

        def echoing(req):
            out = plain(req)
            out.update(rows=[{'row': 2, 'password': CSV_VALUES[0], 'note': NOTE}],
                       updates=[{'account': DEMO_ID, 'append_note': NOTE}], creates=[{'history': [{'v': GIVEN}]}],
                       refused=[{'row': 3, 'reason': 'bad_quoting', 'text': CSV_VALUES[1]}])
            return out
        self.broker.op_import = echoing
        with patch.object(fam, 'read_as_owner', side_effect=read):
            preview = self.row('secrets.pm.import', {'alias': 'password-manager', 'mode': 'preview',
                                                     'path': '~/archive/e.csv'})
        self.assertEqual(preview['result']['data']['refused'], [{'row': 3, 'reason': 'bad_quoting'}])
        self.assertEqual(set(preview['result']['data']), {'mode', 'reading', 'counts', 'refused'})
        self.assertNotIn(base64.b64encode(CSV.encode()).decode()[8:40], self.records())
        self.assertClean({k: v for k, v in preview.items() if k != 'ephemeral'})

    def test_a_changed_file_too_large_a_file_or_a_refused_read_imports_nothing(self):
        seen, read = self.owner_file((CSV + 'Other,https://o.example.test,u,P@ss-7-sentinel-b\n').encode())
        with patch.object(fam, 'read_as_owner', side_effect=read):
            changed = self.row('secrets.pm.import', {'alias': 'password-manager', 'mode': 'apply', 'path': '~/archive/e.csv'},
                               {'preview_sha256': CSV_SHA})
        self.assertEqual(changed['result']['code'], 'conflict')
        self.assertIn('changed since its preview', changed['result']['verdict'])
        self.assertEqual(self.requests('pm.import'), [], 'refused by the row before anything is sent, as the CLI does')
        seen, read = self.owner_file(b'x' * (api.MAX_CSV + 1))
        with patch.object(fam, 'read_as_owner', side_effect=read):
            large = self.row('secrets.pm.import', {'alias': 'password-manager', 'mode': 'preview',
                                                   'path': '~/archive/e.csv'})
        self.assertEqual(large['result']['code'], 'too_large')

        class Refused:
            returncode, stdout = 3, b''
            stderr = json.dumps({'refused': 'CE sends files from ~/archive only.'}).encode()
        with patch.object(fam, 'read_as_owner', side_effect=lambda path, **k: _real_read(
                path, run=lambda argv, **kk: Refused, **k)):
            refused = self.row('secrets.pm.import', {'alias': 'password-manager', 'mode': 'preview',
                                                     'path': '~/Downloads/e.csv'})
        self.assertEqual(refused['result']['code'], 'refused')
        self.assertIn('Nothing was imported.', refused['result']['verdict'])
        self.assertEqual(self.requests('pm.import'), [])
        self.assertClean(changed, large, refused)


_real_read = fam.read_as_owner


# ---------- the existing rows keep their syntax ----------

class ExistingRowTests(Case):
    def test_the_44_rows_keep_their_inputs_and_answer_through_the_broker(self):
        add = self.row('secrets.pm.account.add', {'alias': 'password-manager', 'account': '/personal/github/user9/',
                                                  'label': 'GitHub user9', 'username': 'user9',
                                                  'origins': ['https://github.example.test'],
                                                  'login_url': 'https://github.example.test/login'})
        self.assertEqual(self.store.read(add['op']['id'])['state'], 'succeeded')
        edit = self.row('secrets.pm.account.edit', {'alias': 'password-manager', 'account': '/personal/github/user9/',
                                                    'username': 'user9-new', 'clear': ['login_url']})
        self.assertEqual(self.store.read(edit['op']['id'])['state'], 'succeeded')
        account = next(a for a in self.broker.accounts.values() if a['path'] == '/personal/github/user9/')
        self.assertEqual((account['username'], account.get('login_url', 'gone')), ('user9-new', None))
        exists = self.row('secrets.pm.account.add', {'alias': 'password-manager', 'account': DEMO, 'label': 'Again'})
        self.assertEqual((self.store.read(exists['op']['id'])['state'], self.admin.result(exists['op']['id'], 1)['code']),
                         ('failed', 'exists'))
        tree = self.row('secrets.pm.tree', {'alias': 'password-manager-dev'})
        self.assertEqual(self.requests('pm.tree')[-1]['alias'], 'password-manager-dev')
        self.assertTrue(tree['result']['ok'])
        self.assertClean(add, edit, exists, tree)


# ---------- the admission socket: descriptors and peers ----------

class PeerStub:
    def __init__(self, credentials):
        self.credentials = credentials
        self.checks = 0

    def check(self):
        self.checks += 1


class ReceiveTests(unittest.TestCase):
    def pair(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        b.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        return a, b, PeerStub((os.getpid(), os.getuid(), os.getgid()))

    def test_a_request_may_carry_one_descriptor_with_the_connectors_credentials(self):
        a, b, peer = self.pair()
        fd = ce_delivery.sealed(b'synthetic')
        socket.send_fds(a, [b'{"op":"x"}\n'], [fd])
        os.close(fd)
        raw, fds = adm.receive_internal(b, peer, 4096)
        self.assertEqual(raw, b'{"op":"x"}\n')
        self.assertEqual(len(fds), 1)
        self.assertEqual(relay.sealed_bytes(fds[0], 9, 64), b'synthetic')
        os.close(fds[0])
        self.assertEqual(peer.checks, 1)

    def test_two_descriptors_or_another_senders_credentials_are_refused_and_nothing_is_left_open(self):
        a, b, peer = self.pair()
        one, two = ce_delivery.sealed(b'1'), ce_delivery.sealed(b'2')
        socket.send_fds(a, [b'{}\n'], [one, two])
        with self.assertRaises(ce_peer.Refusal):
            adm.receive_internal(b, peer, 4096)
        for fd in (one, two):
            os.close(fd)
        a, b, _ = self.pair()
        a.sendall(b'{}\n')
        with self.assertRaises(ce_peer.Refusal):
            adm.receive_internal(b, PeerStub((os.getpid(), os.getuid() + 1, os.getgid())), 4096)

    def test_a_plain_request_still_works(self):
        a, b, peer = self.pair()
        a.sendall(b'{"v":1}\n')
        self.assertEqual(adm.receive_internal(b, peer, 4096), (b'{"v":1}\n', []))


class ClassifyTests(AdminCase):
    """peer.classify: the relay passes the OM Browser controller's pidfd; admission reads that process (the relay
    cannot) and classifies it with ce_context.classify."""

    def fake_proc(self, pid, fd, *, cgroup, nnp=1, uids=(1000, 1000, 1000, 1000)):
        root = self.tmp / 'proc'
        (root / 'self/fdinfo').mkdir(parents=True, exist_ok=True)
        (root / 'self/fdinfo' / str(fd)).write_text('pos:\t0\nflags:\t02000002\nPid:\t' + str(pid) + '\n')
        (root / str(pid)).mkdir(exist_ok=True)
        (root / str(pid) / 'status').write_text('Name:\tpython3\nUid:\t' + '\t'.join(map(str, uids)) +
                                                '\nNoNewPrivs:\t' + str(nnp) + '\n')
        (root / str(pid) / 'cgroup').write_text('0::' + cgroup + '\n')
        return root

    def child(self):
        proc = subprocess.Popen(['sleep', '30'])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        fd = os.pidfd_open(proc.pid)
        self.addCleanup(lambda: _close(fd))
        return proc, fd

    def test_the_controller_cgroup_with_no_new_privileges_classifies_as_the_controller(self):
        proc, fd = self.child()
        controller = '/ce.slice/ce-browser.slice/ce-browser-controller.service'
        for cgroup, nnp, uids, mode in (
                (controller, 1, (1000,) * 4, 'CE BROWSER CONTROLLER'),
                (controller, 0, (1000,) * 4, 'CE BROWSER CONTROLLER — ISOLATION MISMATCH'),
                ('/ce.slice/ce-browser.slice/ce-browser.service', 1, (1000,) * 4, 'CE BROWSER'),
                ('/user.slice/user-1000.slice/session-3.scope', 0, (1000,) * 4,
                 'ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED'),
                (controller, 1, (1000, 1000, 0, 1000), 'INCONSISTENT CREDENTIALS')):
            with self.subTest(mode):
                root = self.fake_proc(proc.pid, fd, cgroup=cgroup, nnp=nnp, uids=uids)
                self.assertEqual(adm.classify_pidfd(fd, root), {'mode': mode, 'uid': uids[0], 'cgroup': cgroup})

    def test_an_exited_process_or_a_descriptor_that_is_no_pidfd_is_refused(self):
        proc, fd = self.child()
        root = self.fake_proc(proc.pid, fd, cgroup='/ce.slice/ce-browser.slice/ce-browser-controller.service')
        proc.kill()
        proc.wait()
        select.select([fd], [], [], 5)
        with self.assertRaises(adm.Refusal):
            adm.classify_pidfd(fd, root)
        (root / 'self/fdinfo' / str(fd)).write_text('pos:\t0\nflags:\t02\n')
        with self.assertRaises(adm.Refusal):
            adm.classify_pidfd(fd, root)

    def test_only_the_relay_asks_and_only_with_one_descriptor(self):
        relay_ = {'kind': 'relay', 'peer': 'relay'}
        with patch.object(adm, 'classify_pidfd', return_value={'mode': 'CE BROWSER CONTROLLER', 'uid': 1000,
                                                               'cgroup': '/x'}):
            self.assertEqual(self.admin.internal({'v': 1, 'op': 'peer.classify'}, relay_, None, [7]),
                             {'ok': True, 'mode': 'CE BROWSER CONTROLLER', 'uid': 1000, 'cgroup': '/x'})
            for who, fds in ((relay_, []), (relay_, [7, 8]), ({'kind': 'monitor', 'peer': 'monitor'}, [7])):
                with self.subTest(who=who['kind'], fds=fds), self.assertRaises(adm.Refusal):
                    self.admin.internal({'v': 1, 'op': 'peer.classify'}, who, None, fds)
        with self.assertRaises(adm.Refusal):
            self.admin.internal({'v': 1, 'op': 'hermes.busy'}, relay_, None, [7])


def _close(fd):
    try:
        os.close(fd)
    except OSError:
        pass


if __name__ == '__main__':
    unittest.main()
