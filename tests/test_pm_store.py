"""The Password Manager's local store (om_pm_store) and the broker's pm.* operations on it (PES #149, W1a).

Mocked throughout: a temporary state folder stands in for /var/lib/om-secrets-broker, peers are classified by the
real om_context.classify and om_pm_api.principal from synthetic /proc facts, the Infisical project is
test_password_manager's in-memory FakeInfisical, and om_pm_sync, om_pm_csv and the Telegram relay are small fakes
that follow the contract (contract.md sections 4 and 5). No network, no live catalog, store or relay.

Values are synthetic and carry a token (sntl-...) that survives JSON escaping, so a scan finds them wherever no value
may go: the state folder (store.json excepted), the audit, every answer that is not a value's, and every error.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import base64
import contextlib
import copy
import hashlib
import json
import os
import pathlib
import stat
import sys
import tempfile
import time
import types
import unittest
import uuid
from unittest.mock import patch

import om_password_manager as pm
import om_pm_api as api
import om_pm_store as pms
import om_secrets as s
import om_secrets_broker as b
from test_password_manager import PROJECT, RFC6238_SEED, FakeClient, FakeInfisical, fake_pyotp, pm_catalog

PROD, DEV = 'password-manager', 'password-manager-dev'
PW1 = ' P@ss-1 #+>"":),\\ ${X} é \U0001F600 ‮sntl-pw1 '
PW2 = 'sntl-pw2 second'
PW3 = 'sntl-pw3 third'
NOTE = 'line one\nsntl-note Straße\nline three'
SEED = RFC6238_SEED
VALUES = (PW1, PW2, PW3, NOTE, SEED)
TOKENS = ('sntl-pw1', 'sntl-pw2', 'sntl-pw3', 'sntl-note', SEED)
NOW = 1_790_000_000.0
EXAMPLE = '/web/example-test/user1/'
UIDS = {support.c.OWNER: 1000, 'om-telegram': 965}

#: Kernel facts of each served context: (cgroup, uid, NoNewPrivileges). om_context.classify and om_pm_api.principal
#: map them; the broker's facts() checks uid and NNP.
CONTEXTS = {
    'owner': ('0::/user.slice/user-1000.slice/session-3.scope', 1000, 0),
    'admin_agent': ('0::/om.slice/om-workloads.slice/om-admin-0123456789ab.service', 1000, 0),
    'orca_agent': ('0::/om.slice/om-workloads.slice/orca-serve.service', 1000, 0),
    'coding_worker': ('0::/om.slice/om-workloads.slice/om-agent-0123456789ab.service', 1000, 1),
    'hermes': ('0::/om.slice/om-gov.slice/om-govr-0123456789ab-7.service', 0, 1),
    'controller': ('0::/om.slice/om-browser.slice/om-browser-controller.service', 1000, 1),
    'owner_ui': ('0::/om.slice/om-browser.slice/om-browser-controller.service', 1000, 1),
    'relay': ('0::/system.slice/om-telegram-relay.service', 965, 1),
}
PRINCIPALS = tuple(CONTEXTS)
AGENTS = ('hermes', 'admin_agent', 'orca_agent', 'coding_worker')
#: Contexts the Password Manager serves nothing (R8): the om-hermes account and its units, the browser and its native
#: host, typed executor steps, other root, isolation mismatches, unclassified sessions, and served names elsewhere.
REFUSED = {
    'om-hermes service': ('0::/system.slice/om-hermes.service', 1001, 1),
    'om-hermes chat': ('0::/om.slice/om-hermes-chat-0123456789ab.service', 1001, 1),
    'hermes as the owner': ('0::/om.slice/om-hermes-task-0123456789ab.service', 1000, 1),
    'browser': ('0::/om.slice/om-browser.slice/om-browser.service', 1000, 1),
    'native host': ('0::/om.slice/om-browser.slice/om-browser.service/app.scope', 1000, 1),
    'typed executor step': ('0::/om.slice/om-gov.slice/om-govx-0123456789ab-7.service', 1000, 1),
    'executor step as root': ('0::/om.slice/om-gov.slice/om-govx-0123456789ab-7.service', 0, 1),
    'root shell': ('0::/user.slice/user-0.slice/session-1.scope', 0, 0),
    'root step without NNP': ('0::/om.slice/om-gov.slice/om-govr-0123456789ab-7.service', 0, 0),
    'controller mismatch': ('0::/om.slice/om-browser.slice/om-browser-controller.service', 1000, 0),
    'orca wrong account': ('0::/om.slice/om-workloads.slice/orca-serve.service', 1001, 0),
    'unclassified': ('0::/system.slice/cron.service', 1000, 1),
    'unclassified session': ('0::/system.slice/cron.service', 1000, 0),
    'orca name elsewhere': ('0::/user.slice/user-1000.slice/user@1000.service/app.slice/orca-serve.service', 1000, 1),
    'coding name elsewhere': ('0::/user.slice/user-1000.slice/user@1000.service/om-agent-0123456789ab.service', 1000, 1),
    'relay on the broker socket': ('0::/system.slice/om-telegram-relay.service', 965, 1),
    'relay as the owner': ('0::/system.slice/om-telegram-relay.service', 1000, 1),
}


def getpwnam(name):
    if name not in UIDS:
        raise KeyError(name)
    return types.SimpleNamespace(pw_uid=UIDS[name])


class Peer:
    """A connector as the broker sees it: facts read through the real b.facts from synthetic /proc files."""

    def __init__(self, cgroup, uid, nnp, kind=b.BROKER):
        self.kind, self.ctx = kind, (cgroup, uid, nnp)
        self.credentials = (4242, uid, uid)
        self.initial = self.facts()

    def facts(self):
        cgroup, uid, nnp = self.ctx
        status = 'Name:\tpython3\nUid:\t{0}\t{0}\t{0}\t{0}\nNoNewPrivs:\t{1}\n'.format(uid, nnp)

        def read_text(path, *args, **kwargs):
            return status if path.name == 'status' else cgroup + '\n'
        with patch.object(b.pathlib.Path, 'read_text', new=read_text), \
                patch.object(b.pwd, 'getpwnam', side_effect=getpwnam):
            return b.facts(4242, uid, self.kind)

    def check(self):
        if self.facts() != self.initial:
            raise s.Refusal('Peer exited or changed context.')


def peer(principal, kind=None):
    cgroup, uid, nnp = CONTEXTS[principal]
    return Peer(cgroup, uid, nnp, kind or (b.RELAY if principal == 'relay' else b.BROKER))


def new_account(path=EXAMPLE, *, label='Example', username='user1', origins=('https://example.test',),
                passwords=(PW1,), seed=None, auto=False, note='', partition='prod', account_id=None, now=NOW,
                auth='password', site='https://example.test'):
    account = pms.new_account(account_id=account_id or str(uuid.uuid4()), path=path, label=label,
                              service=path.strip('/').split('/')[1], now=now, username=username, site=site,
                              origins=list(origins), auth=auth, totp_seed=seed, totp_auto=auto, note=note)
    for value in passwords:
        pms.add_entry(account, value, source='import', principal='owner', now=now)
    pms.validate_account(account, partition)
    return account


def assert_clean(test, blob, what='output'):
    """No value, in plain text or as base64, in `blob`."""
    text = blob.decode('utf-8', 'replace') if isinstance(blob, bytes) else blob if isinstance(blob, str) \
        else json.dumps(blob, ensure_ascii=False)
    for token in TOKENS:
        test.assertNotIn(token, text, what + ' holds a value')
    for value in VALUES:
        test.assertNotIn(api.to_b64(value), text, what + ' holds a value as base64')


class StoreCase(unittest.TestCase):
    """A temporary broker state folder (0700) as om_password_manager.STATE, with a controllable clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        os.chmod(self.base, 0o700)
        self.now = [NOW]
        self.enterContext(patch.object(pm, 'STATE', self.base))
        self.enterContext(patch.object(pm, 'store', side_effect=lambda: self.store()))
        self.server = FakeInfisical()
        self.catalog = pm_catalog()
        self.deferred = []
        self.answers = []
        self.relay = []
        self.relay_answer = {'ok': True, 'message_id': 77}
        self.enterContext(patch.object(pm, 'relay_control', side_effect=self.fake_relay))
        # The certificate policy window (R12 c) in a folder of its own, never /etc.
        (self.base / 'browser-policies').mkdir()
        self.window = self.base / 'browser-policies' / 'om-cert-window.json'
        self.enterContext(patch.object(pm, 'CERT_WINDOW', self.window))

    def store(self):
        return pms.Store(self.base, clock=lambda: self.now[0], lock_seconds=0.3)

    def fake_relay(self, request, fds=()):
        """The relay's control socket: records the request and the sealed memory file's exact bytes."""
        fd = fds[0]
        seals = __import__('fcntl').fcntl(fd, __import__('fcntl').F_GET_SEALS)
        size = os.fstat(fd).st_size
        data = os.pread(fd, size, 0)
        self.relay.append({'request': copy.deepcopy(request), 'values': json.loads(data.decode('utf-8')),
                           'sealed': seals})
        if isinstance(self.relay_answer, Exception):
            raise self.relay_answer
        return copy.deepcopy(self.relay_answer)

    def seed(self, *accounts, partition='prod', adoption='complete'):
        with self.store().writing(create=True) as tx:
            for account in accounts:
                tx.partition(partition)['accounts'][account['id']] = account
            for name in pms.PARTITIONS:
                tx.partition(name)['adoption'].update(state=adoption, at=pms.iso(NOW))
            tx.commit(force=True)
        return accounts[0] if accounts else None

    def body(self):
        return self.store().body()

    def account(self, account_id, partition='prod'):
        return self.body()['partitions'][partition]['accounts'].get(account_id)

    def generation(self):
        return self.store().load()['generation']

    def call(self, principal, request, *, peer_obj=None, on_behalf=None, catalog=None):
        """One request through the broker's handle(), as `principal`; returns the result."""
        request = dict(request)
        if principal == 'owner_ui':
            request['on_behalf'] = 'owner_ui'
        elif on_behalf is not None:
            request['on_behalf'] = on_behalf
        defer = []
        with patch.object(s, 'protected_json', return_value=catalog or self.catalog), \
                patch.object(s, 'Client', side_effect=self.client):
            out = b.handle(request, peer_obj or peer(principal), defer)
        self.deferred.extend(defer)
        self.answers.append(out)
        return out['result']

    def refused(self, principal, request, code, **kw):
        with self.assertRaises(s.Coded) as caught:
            self.call(principal, request, **kw)
        self.assertEqual(caught.exception.code, code)
        assert_clean(self, str(caught.exception), 'an error')
        self.assertEqual(b.failure(request, caught.exception), json.dumps({'ok': False, 'code': code}).encode())
        return caught.exception

    def write(self, principal, action, account=EXAMPLE, alias=PROD, **fields):
        return self.call(principal, {'operation': 'pm.write', 'alias': alias, 'action': action, 'account': account,
                                     **fields})

    def audit(self):
        return self.store().audit_entries()

    def client(self, endpoint):
        """s.Client in the broker: the fake Infisical (a test replaces it to make the vault unreachable)."""
        return FakeClient(self.server)

    def run_deferred(self, seconds=60):
        """What the broker runs after it answered, in the same process (its vault client included)."""
        steps, self.deferred = self.deferred, []
        with patch.object(s, 'Client', side_effect=self.client):
            b.run_deferred(steps, time.monotonic() + seconds)

    def state_files(self, *, store=False):
        """Every file under the state folder (the store document only when asked)."""
        out = b''
        for path in sorted(self.base.rglob('*')):
            if path.is_file() and (store or path.name != pms.STORE):
                out += path.read_bytes()
        return out


# ---------- the document on disk ----------

class Document(StoreCase):
    def test_only_a_creating_transaction_starts_a_store(self):
        st = self.store()
        with self.assertRaises(s.Coded) as caught:
            st.load()
        self.assertEqual(caught.exception.code, 'store_not_initialized')
        with self.assertRaises(s.Coded) as caught, st.writing():
            pass
        self.assertEqual(caught.exception.code, 'store_not_initialized')
        self.assertFalse(st.initialized())
        with st.writing(create=True) as tx:
            self.assertEqual(tx.generation, 0)
            self.assertEqual(tx.commit(force=True), 1)
        folder = self.base / 'pm'
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for name in ('store.json', 'initialized'):
            self.assertEqual(stat.S_IMODE((folder / name).stat().st_mode), 0o600)
        document = st.load()
        self.assertEqual(set(document), {'format', 'schema_version', 'store_id', 'generation', 'written_at',
                                         'body_sha256', 'body'})
        self.assertEqual((document['format'], document['schema_version'], document['generation']),
                         ('om-password-manager-store', 1, 1))
        self.assertEqual(document['body'], pms.empty_body())
        self.assertTrue(st.initialized())

    def test_the_digest_covers_the_canonical_body_and_each_commit_adds_one(self):
        account = self.seed(new_account(note=NOTE))
        raw = (self.base / 'pm' / 'store.json').read_bytes()
        document = json.loads(raw)
        canonical = json.dumps(document['body'], sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        self.assertEqual(document['body_sha256'], hashlib.sha256(canonical.encode('utf-8')).hexdigest())
        self.assertEqual(raw, pms.canonical(document).encode('utf-8'))
        store_id = document['store_id']
        with self.store().writing() as tx:
            self.assertEqual(tx.commit(), 1, 'an unchanged body is not written')
            tx.partition('prod')['accounts'][account['id']]['label'] = 'Renamed'
            self.assertEqual(tx.commit(), 2)
            tx.partition('prod')['accounts'][account['id']]['label'] = 'Again'
            self.assertEqual(tx.commit(), 3)
        document = self.store().load()
        self.assertEqual((document['generation'], document['store_id']), (3, store_id))

    def test_a_failure_at_each_step_of_a_write_leaves_the_previous_or_the_new_document(self):
        account = self.seed(new_account())
        steps = ('created', 'written', 'synced', 'renamed', 'dir_synced')
        for n, step in enumerate(steps):
            before = self.store().load()

            def fail(name, step=step):
                if name == step:
                    raise OSError(28, 'No space left on device (synthetic)')
            with self.subTest(step=step), patch.object(pms, '_STEP', fail):
                with self.assertRaises(OSError), self.store().writing() as tx:
                    tx.partition('prod')['accounts'][account['id']]['label'] = 'Label ' + str(n)
                    tx.commit()
                after = self.store().load()
                if steps.index(step) < steps.index('renamed'):
                    self.assertEqual(after, before, 'the previous document, complete')
                else:
                    self.assertEqual(after['generation'], before['generation'] + 1, 'the new document, complete')
                    self.assertEqual(after['body']['partitions']['prod']['accounts'][account['id']]['label'],
                                     'Label ' + str(n))
                self.assertEqual([p.name for p in (self.base / 'pm').iterdir() if p.name.endswith('.tmp')], [])
        # A crash that left a torn temporary file behind: readers never see it, and the next write removes it.
        torn = self.base / 'pm' / ('.store.' + uuid.uuid4().hex + '.tmp')
        torn.write_bytes(b'{"format": "om-password-manager-store", "bo')
        os.chmod(torn, 0o600)
        self.assertEqual(self.store().load()['generation'], self.generation())
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][account['id']]['label'] = 'After the crash'
            tx.commit()
        self.assertFalse(torn.exists())

    def test_a_failure_after_the_rename_never_reuses_a_generation_in_the_same_transaction(self):
        """4.5.0 review F12: once the new document is in place, a failure of the folder's fsync still leaves the
        transaction knowing its new generation, so a second commit in it writes the next one."""
        account = self.seed(new_account())
        before = self.generation()

        def fail(name):
            if name == 'dir_synced':
                raise OSError(5, 'Input/output error (synthetic)')
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][account['id']]['label'] = 'First'
            with patch.object(pms, '_STEP', fail), self.assertRaises(OSError):
                tx.commit()
            self.assertEqual(self.store().load()['generation'], before + 1, 'the first commit is in place')
            tx.partition('prod')['accounts'][account['id']]['label'] = 'Second'
            self.assertEqual(tx.commit(), before + 2)
            self.assertEqual(tx.commit(), before + 2, 'and it knows the second is written')
        document = self.store().load()
        self.assertEqual((document['generation'], document['body']['partitions']['prod']['accounts'][account['id']]
                          ['label']), (before + 2, 'Second'))

    def test_a_reader_that_opened_the_store_before_a_commit_reads_the_previous_document(self):
        # Integration (PES #149 W7): readers take no lock, so a commit may replace store.json while one holds it open;
        # that file then has no name (link count 0). It is the complete previous document, never a refusal: a login's
        # pm.accounts racing the previous login's pm.login_result was refused, and the login with it.
        account = self.seed(new_account())
        before = self.generation()
        real_open, fired = os.open, []

        def racing_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if not fired and pathlib.Path(path).name == pms.STORE and not flags & (os.O_WRONLY | os.O_RDWR):
                fired.append(True)
                with self.store().writing() as tx:
                    tx.partition('prod')['accounts'][account['id']]['label'] = 'Changed meanwhile'
                    tx.commit()
            return fd
        with patch.object(pms.os, 'open', racing_open):
            document = self.store().load()
        self.assertEqual((fired, document['generation']), ([True], before))
        self.assertEqual(self.generation(), before + 1)
        # A second name is still refused.
        os.link(self.base / 'pm' / pms.STORE, self.base / 'pm' / 'second-name')
        with self.assertRaises(s.Coded) as caught:
            self.store().load()
        self.assertEqual(caught.exception.code, 'refused')

    def test_refusal_states_are_never_replaced(self):
        account = self.seed(new_account(note=NOTE))
        path = self.base / 'pm' / 'store.json'
        good = path.read_bytes()
        document = json.loads(good)
        corrupt = {
            'not json': good[:-10],
            'trailing garbage': good + b'x',
            'another format': pms.canonical(dict(document, format='other')).encode(),
            'digest mismatch': pms.canonical(dict(document, body_sha256='0' * 64)).encode(),
            'edited body': good.replace(b'Example', b'Exampl3'),
            'invalid body': pms.canonical(dict(document, body={'partitions': {}, 'proposals': {}},
                                               body_sha256=pms.digest({'partitions': {}, 'proposals': {}}))).encode(),
            'generation zero': pms.canonical(dict(document, generation=0)).encode(),
            'empty file': b'',
        }
        newer = pms.canonical(dict(document, schema_version=2, extra='x')).encode()
        cases = [(name, data, 'store_corrupt') for name, data in corrupt.items()] + [('newer', newer, 'store_newer')]
        for name, data, code in cases:
            with self.subTest(name):
                path.write_bytes(data)
                self.assertEqual(self.store().state(), code)
                with self.assertRaises(s.Coded) as caught, self.store().writing(create=True):
                    pass
                self.assertEqual(caught.exception.code, code)
                self.refused('owner', {'operation': 'pm.tree', 'alias': PROD}, code)
                self.refused('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'account': account['id'],
                                            'field': 'PASSWORD'}, code)
                self.refused('owner', {'operation': 'pm.status'}, code)
                with self.assertRaises(s.Coded) as caught:
                    pm.adopt(self.catalog, lambda: FakeClient(self.server), store=self.store())
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(path.read_bytes(), data, 'never replaced')
        path.unlink()                                   # the marker stays: the store went missing
        self.assertEqual(self.store().state(), 'store_missing')
        self.refused('owner', {'operation': 'pm.tree', 'alias': PROD}, 'store_missing')
        with self.assertRaises(s.Coded) as caught:
            pm.adopt(self.catalog, lambda: FakeClient(self.server), store=self.store())
        self.assertEqual(caught.exception.code, 'store_missing')
        self.assertFalse(path.exists())
        (self.base / 'pm' / 'initialized').unlink()
        self.assertEqual(self.store().state(), 'store_not_initialized')
        self.refused('owner', {'operation': 'pm.tree', 'alias': PROD}, 'store_not_initialized')
        status = self.call('owner', {'operation': 'pm.status'})
        self.assertEqual((status['initialized'], status['generation']), (False, None))
        for code in ('store_missing', 'store_corrupt', 'store_newer', 'store_not_initialized'):
            self.assertIn(code, api.MESSAGES)

    def test_text_that_cannot_be_stored_is_refused_and_nothing_written(self):
        account = self.seed(new_account())
        before = (self.base / 'pm' / 'store.json').read_bytes()
        with self.assertRaises(s.Coded) as caught, self.store().writing() as tx:
            tx.partition('prod')['accounts'][account['id']]['cert_exceptions'] = [{'host': 'lone \ud800 surrogate'}]
            tx.commit()
        self.assertEqual(caught.exception.code, 'refused')
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual((self.base / 'pm' / 'store.json').read_bytes(), before)
        self.assertFalse(pms.Store(self.base / 'never-ran').initialized())

    def test_unsafe_folders_and_files_are_refused(self):
        self.seed(new_account())
        os.chmod(self.base / 'pm' / 'store.json', 0o640)
        self.refused('owner', {'operation': 'pm.tree', 'alias': PROD}, 'refused')
        os.chmod(self.base / 'pm' / 'store.json', 0o600)
        os.chmod(self.base / 'pm', 0o750)
        self.refused('owner', {'operation': 'pm.tree', 'alias': PROD}, 'refused')
        os.chmod(self.base / 'pm', 0o700)
        os.chmod(self.base, 0o755)
        self.refused('owner', {'operation': 'pm.tree', 'alias': PROD}, 'refused')
        os.chmod(self.base, 0o700)
        self.call('owner', {'operation': 'pm.tree', 'alias': PROD})

    def test_writes_are_serialized_by_the_brokers_lock(self):
        account = self.seed(new_account())
        import fcntl
        fd = os.open(self.base / 'write.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'meta', 'account': account['id'],
                                   'changes': {'label': 'x'}}, 'busy')
            # Reads take no lock: a value is served while a write holds it.
            self.assertEqual(self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'account': account['id'],
                                                      'field': 'PASSWORD'})['value'], PW1)
        finally:
            os.close(fd)
        self.write('owner', 'meta', account['id'], changes={'label': 'x'})

    def test_a_snapshot_is_the_documents_bytes_and_generation_and_status_counts_unsaved_changes(self):
        import om_hermes_paths as hp
        self.enterContext(patch.object(hp, 'read_settings', return_value={'state_repo': 'j3w1/test-state'}))
        self.seed(new_account())
        raw, generation = self.store().snapshot()
        self.assertEqual((raw, generation), ((self.base / 'pm' / 'store.json').read_bytes(), 1))
        self.assertEqual(self.store().backup_state(1), {'generation': 1, 'backed_up_generation': None,
                                                        'pending_changes': None})
        import om_pm_preserve
        own_id = json.loads((self.base / 'pm' / 'store.json').read_text())['store_id']
        om_pm_preserve.write_backed_up(self.store(), own_id, 1, 'c' * 40, 'a' * 64)      # the lane's own writer
        self.assertEqual(stat.S_IMODE((self.base / 'pm' / 'backup.json').stat().st_mode), 0o600)
        self.assertFalse(hasattr(pms.Store, 'record_backup'), 'one backup.json writer: the backup lane')
        self.write('owner', 'meta', EXAMPLE, changes={'label': 'Changed'})
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['backup'],
                         {'generation': 2, 'backed_up_generation': 1, 'pending_changes': 1})
        self.assertEqual(self.call('owner', {'operation': 'pm.tree', 'alias': PROD})['backup']['pending_changes'], 1)
        # A backup the lane recorded for another store (re-adopted, restored elsewhere) counts as never backed up.
        store_id = self.body_document()['store_id'] if hasattr(self, 'body_document') else json.loads(
            (self.base / 'pm' / 'store.json').read_text())['store_id']
        (self.base / 'pm' / 'backup.json').write_text(json.dumps({'schema_version': 1, 'store_id': 'another-store',
                                                                  'generation': 2, 'at': '2026-10-16T00:00:00Z',
                                                                  'commit': None, 'sha256': None}))
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['backup'],
                         {'generation': 2, 'backed_up_generation': None, 'pending_changes': None})
        # 4.5.0 review F16: one that names no store at all counts as never backed up too.
        (self.base / 'pm' / 'backup.json').write_text(json.dumps({'generation': 2, 'at': '2026-10-16T00:00:00Z'}))
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['backup'],
                         {'generation': 2, 'backed_up_generation': None, 'pending_changes': None})
        (self.base / 'pm' / 'backup.json').write_text(json.dumps({'schema_version': 1, 'store_id': store_id,
                                                                  'repo': 'j3w1/test-state', 'branch': 'om-password-manager',
                                                                  'generation': 2, 'at': '2026-10-16T00:00:00Z',
                                                                  'commit': None, 'sha256': None}))
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['backup'],
                         {'generation': 2, 'backed_up_generation': None, 'pending_changes': 0,
                          'backup_warning': 'Changes counted from restore. No verified backup at this destination.'})


# ---------- validation of every field ----------

class Validation(unittest.TestCase):
    def base(self, partition='prod', **change):
        account = new_account(partition=partition)
        account.update(change)
        return account

    def invalid(self, account, partition='prod'):
        with self.assertRaises(pms.Invalid):
            pms.validate_account(account, partition)

    def test_each_field_against_its_rule(self):
        valid = self.base()
        pms.validate_account(valid, 'prod')
        other = str(uuid.uuid4())
        bad = {
            'id': ['not-a-uuid', str(uuid.uuid4()).upper(), str(uuid.uuid1())],
            'path': ['/web/example/', '/web/example/user1', '/Web/example/user1/', '/web/ex ample/user1/',
                     '/web/example/user1/x/', '/-web/example/user1/'],
            'label': ['', 'tab\there', 'bell\x07', 'x' * 1025, '\ud800'],
            'service': ['', 'new\nline', 'y' * 1025],
            'username': ['nul\x00', 'u' * 1025, None],
            'site': ['nul\x00', 's' * 4097],
            'origins': [['http://example.test'], ['https://Example.test'], ['https://example.test:443'],
                        ['https://example.test/'], ['http://localhost:3000'], ['https://example.test'] * 2,
                        ['https://a%d.example.test' % i for i in range(17)], 'https://example.test',
                        ['http://[fe80::1%25eth0]']],
            'login_url': ['https://elsewhere.test/login', 'https://example.test/ login', 'javascript:alert(1)', ''],
            'auth': ['magic', None],
            'idp_account': ['nope', valid['id']],
            'totp': [{'seed': 'lowercase', 'auto': False}, {'seed': None, 'auto': 'yes'}, {'seed': 'A' * 257, 'auto': False},
                     {'seed': None}],
            'note': ['n' * (api.MAX_NOTE + 1), 'nul\x00', None],
            'default': [None, 'e' + '0' * 16],
            'default_confirmed': ['yes'],
            'sync': [{'marked': True, 'state': 'unmarked', 'last': None, 'remote': None},
                     {'marked': False, 'state': 'synced', 'last': None, 'remote': None},
                     {'marked': False, 'state': 'unmarked', 'last': {'outcome': 'invented'}, 'remote': None},
                     {'marked': False, 'state': 'unmarked', 'last': None, 'remote': {'path': '/bad/'}}],
            'cert_exceptions': [{}, ['x'] * 2],
            'revision': [0, '1', True],
            'last_use': [{'at': 'yesterday', 'principal': 'owner', 'op': 'login'}],
            'created_at': ['2026-10-16'],
        }
        for field, values in bad.items():
            for value in values:
                with self.subTest(field=field, value=repr(value)[:40]):
                    self.invalid(dict(copy.deepcopy(valid), **{field: value}))
        good = {
            'username': ['', ' user\twith\x01controls ', 'u' * 1024],
            'label': ['étiquette \U0001F600', 'l' * 1024],
            'site': ['', 'android://com.example.app', 'http://public.example.test/login'],
            'origins': [[], ['http://192.168.99.1'], ['http://[fd00::1]:8080'], ['http://camera.lan'],
                        ['http://nas.home.arpa', 'https://example.test'], ['https://[2001:db8::1]']],
            'idp_account': [other],
            'note': ['', 'n' * api.MAX_NOTE, NOTE],
            'cert_exceptions': [[]],
            'last_use': [{'at': pms.iso(NOW), 'principal': 'orca_agent', 'op': 'login'}],
        }
        for field, values in good.items():
            for value in values:
                with self.subTest(field=field, value=repr(value)[:40]):
                    pms.validate_account(dict(copy.deepcopy(valid), **{field: value}), 'prod')
        pms.validate_account(dict(copy.deepcopy(valid), origins=['http://localhost:5173']), 'dev')
        for extra in ({'password': 'x'}, {}):
            account = dict(copy.deepcopy(valid), **extra)
            if not extra:
                del account['last_use']
            with self.subTest(extra=extra):
                self.invalid(account)

    def test_history_and_the_default(self):
        account = self.base()
        pms.add_entry(account, PW2, source='owner', principal='owner', now=NOW)
        pms.validate_account(account, 'prod')
        twin = copy.deepcopy(account)
        twin['history'][1]['value'] = twin['history'][0]['value']
        self.invalid(twin)                                  # one value twice
        twin = copy.deepcopy(account)
        twin['history'][1]['id'] = twin['history'][0]['id']
        self.invalid(twin)                                  # one id twice
        twin = copy.deepcopy(account)
        twin['history'] = []
        self.invalid(twin)                                  # a Default without history
        twin['default'] = None
        pms.validate_account(twin, 'prod')
        twin['default_confirmed'] = False
        self.invalid(twin)                                  # provisional without a Default
        for entry_change in ({'value': ''}, {'value': 'x' * (api.MAX_PASSWORD + 1)}, {'id': 'x'},
                             {'added_by': {'source': 'invented', 'principal': 'owner'}},
                             {'added_by': {'source': 'owner', 'principal': 'Owner!'}},
                             {'last_login': {'at': pms.iso(NOW), 'outcome': 'invented', 'principal': 'owner'}}):
            twin = copy.deepcopy(account)
            twin['history'][1].update(entry_change)
            with self.subTest(entry=entry_change):
                self.invalid(twin)
        full = self.base(history=[], default=None)
        for n in range(api.MAX_HISTORY):
            pms.add_entry(full, 'value-' + str(n), source='owner', principal='owner', now=NOW)
        pms.validate_account(full, 'prod')
        with self.assertRaises(s.Coded) as caught:
            pms.add_entry(full, 'one more', source='owner', principal='owner', now=NOW)
        self.assertEqual(caught.exception.code, 'too_large')
        with self.assertRaises(s.Coded) as caught:
            pms.add_entry(account, PW2, source='owner', principal='owner', now=NOW)
        self.assertEqual(caught.exception.code, 'duplicate_value')
        # Byte for byte: an NFC and an NFD spelling are two values.
        pms.add_entry(account, 'café', source='owner', principal='owner', now=NOW)
        pms.add_entry(account, 'café', source='owner', principal='owner', now=NOW)

    def test_the_body_and_its_partitions(self):
        body = pms.empty_body()
        pms.validate_body(body)
        one, two = new_account(), new_account()
        two['path'] = one['path']
        body['partitions']['prod']['accounts'] = {one['id']: one, two['id']: two}
        with self.assertRaises(pms.Invalid):
            pms.validate_body(body)                         # a path twice in one partition
        body = pms.empty_body()
        body['partitions']['dev']['accounts'] = {one['id']: one}
        pms.validate_body(body)                             # the same account shape in dev
        body['partitions']['prod']['accounts'] = {'wrong-key': one}
        with self.assertRaises(pms.Invalid):
            pms.validate_body(body)
        body = pms.empty_body()
        body['partitions']['staging'] = body['partitions']['dev']
        with self.assertRaises(pms.Invalid):
            pms.validate_body(body)
        self.assertEqual(set(pms.LIMITS), {'label', 'service', 'username', 'site', 'login_url', 'note', 'totp_seed'})
        self.assertEqual(pms.LIMITS['note'], api.MAX_NOTE)


# ---------- who may call what (R8, contract section 1) ----------

def requests(principal, ids):
    """One valid request per operation for `principal` (ids: the seeded account, entry and proposal)."""
    account, entry, proposal, nonce = ids['account'], ids['entry'], ids['proposal'], ids['nonce']
    channel = 'telegram' if principal == 'relay' else 'ui'
    return {
        'pm.tree': {'alias': PROD},
        'pm.accounts': {'alias': PROD},
        'pm.search': {'alias': PROD, 'query': 'example'},
        'pm.status': {},
        'pm.audit': {'alias': PROD, 'account': account, 'limit': 5},
        'pm.removed': {'alias': PROD},
        'pm.proposal': {'alias': PROD, 'proposal': proposal},
        'pm.get': {'alias': PROD, 'account': account, 'field': 'PASSWORD'},
        'pm.fill': {'alias': PROD, 'account': account, 'field': 'PASSWORD', 'origin': 'https://example.test'},
        'pm.totp': {'alias': PROD, 'account': account, 'origin': 'https://example.test'},
        'pm.login_result': {'alias': PROD, 'account': account, 'entry': entry, 'outcome': 'success'},
        'pm.write': {'alias': PROD, 'action': 'meta', 'account': account, 'changes': {'label': 'Changed'}},
        'pm.propose': {'alias': PROD, 'account': account, 'kind': 'switch', 'entry': ids['other']},
        'pm.confirm': {'alias': PROD, 'proposal': proposal, 'decision': 'decline', 'channel': channel,
                       'binding': {'account': account, 'old_entry': entry, 'new_entry': ids['other'], 'nonce': nonce}},
        'pm.import': {'alias': PROD, 'mode': 'preview', 'csv_b64': api.to_b64('name,url,username,password\n')},
        'pm.resolve': {'alias': PROD, 'names': ['example']},
        'pm.sync': {'alias': PROD, 'account': account, 'action': 'off'},
        'pm.purge': {'alias': PROD, 'items': ['r' + '0' * 16]},
        # R12 c (PR B): a revoke of a host the account holds no exception for (not_found), a check, a closed window.
        'pm.cert': {'alias': PROD, 'account': account, 'action': 'revoke', 'host': '192.168.99.20'},
        'pm.cert_check': {'host': '192.168.99.20', 'sha256': '0' * 64},
        'pm.cert_window': {'state': 'reset'},
    }


def fake_csv():
    module = types.ModuleType('om_pm_csv')

    class ImportRefused(ValueError):
        def __init__(self, code):
            super().__init__(code)
            self.code = code
    module.ImportRefused = ImportRefused
    module.parsed = {'reading': 'header', 'rows': [], 'refused': [], 'records': 1}
    module.plans = []
    module.parse = lambda data: copy.deepcopy(module.parsed)

    def plan(parsed, accounts, **kw):
        module.plans.append(kw)
        return {'counts': {'records': 1, 'rows_valid': 0, 'rows_refused': 0}, 'refused': [], 'creates': [],
                'updates': []} if not module.next else module.next(parsed, accounts, **kw)
    module.next = None
    module.plan = plan
    module.appended = lambda note, text: note + '\n\n' + text if note else text
    return module


class Fixtures(StoreCase):
    """An account with two passwords (PW1 the Default), a TOTP seed and a note, and one pending proposal."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(sys.modules, {'pyotp': fake_pyotp(), 'om_pm_csv': fake_csv()}))
        self.enterContext(patch.object(pm, 'clock_synchronized', return_value=True))
        self.example = new_account(passwords=(PW1, PW2), seed=SEED, auto=True, note=NOTE)
        self.seed(self.example)
        self.ids = {'account': self.example['id'], 'entry': self.example['history'][0]['id'],
                    'other': self.example['history'][1]['id'], 'proposal': 'p' + '0' * 16, 'nonce': '0' * 32}

    def propose(self, principal='orca_agent', kind='switch', account=None, **fields):
        if kind == 'switch' and 'entry' not in fields:
            fields['entry'] = self.ids['other']
        return self.call(principal, {'operation': 'pm.propose', 'alias': PROD, 'account': account or EXAMPLE,
                                     'kind': kind, **fields})

    def offer_on_the_ui(self, result):
        """The private UI's card offers every proposal Telegram shows (PR B), so this only restates it; kept so the
        tests written before PR B read the same."""
        with self.store().writing() as tx:
            tx.body['proposals'][result['proposal']['id']]['channels'] = ['telegram', 'ui']
            tx.commit()
        return result


class Principals(Fixtures):
    def test_every_operation_for_every_principal(self):
        result = self.offer_on_the_ui(self.propose('hermes'))
        self.ids.update(proposal=result['proposal']['id'], nonce=self.relay[-1]['request']['nonce'])
        for op, (required, optional, served) in api.OPERATIONS.items():
            for principal in PRINCIPALS:
                request = dict(requests(principal, self.ids)[op], operation=op)
                with self.subTest(op=op, principal=principal):
                    if principal in served:
                        try:
                            self.call(principal, request)
                        except s.Coded as e:   # served, then refused for its content: never the context
                            self.assertNotEqual(e.code, 'refused', op + ' was refused to ' + principal)
                            self.assertIn(e.code, ('proposal_pending', 'proposal_used', 'absent', 'not_found'))
                    else:
                        with patch.object(s, 'protected_json') as config, self.assertRaises(s.Coded) as caught:
                            b.handle(dict(request, **({'on_behalf': 'owner_ui'} if principal == 'owner_ui' else {})),
                                     peer(principal), [])
                        self.assertEqual(caught.exception.code, 'refused')
                        config.assert_not_called()

    def test_the_table_is_the_contracts(self):
        served = {op: set(spec[2]) for op, spec in api.OPERATIONS.items()}
        readers = {'owner', 'owner_ui', 'controller', 'hermes', 'admin_agent', 'orca_agent', 'coding_worker'}
        writers = readers - {'controller'}
        self.assertEqual(served, {
            'pm.tree': readers, 'pm.accounts': readers, 'pm.search': readers, 'pm.status': readers,
            'pm.audit': readers, 'pm.removed': readers, 'pm.proposal': readers, 'pm.get': writers,
            'pm.fill': {'controller', 'owner_ui'}, 'pm.totp': {'controller'}, 'pm.login_result': {'controller'},
            'pm.write': writers, 'pm.propose': set(AGENTS), 'pm.confirm': {'relay', 'owner_ui'},
            'pm.import': writers, 'pm.resolve': readers, 'pm.sync': writers, 'pm.purge': writers,
            'pm.cert': writers | {'controller'}, 'pm.cert_check': {'controller', 'owner_ui'},
            'pm.cert_window': {'controller', 'owner_ui'}})
        for principal in PRINCIPALS:
            self.assertEqual(api.principal(*self.mode_of(principal)), principal)

    @staticmethod
    def mode_of(principal):
        cgroup, uid, nnp = CONTEXTS[principal]
        return (b.classify(cgroup, nnp, uid), cgroup, 'owner_ui' if principal == 'owner_ui' else 'orca_agent')

    def test_refused_contexts_get_nothing_on_either_socket(self):
        for name, (cgroup, uid, nnp) in REFUSED.items():
            for kind in (b.BROKER, b.RELAY):
                if name == 'relay on the broker socket' and kind == b.RELAY:
                    continue
                with self.subTest(context=name, socket=kind):
                    try:
                        p = Peer(cgroup, uid, nnp, kind)
                    except (s.Refusal, KeyError):
                        continue                           # refused by its kernel facts
                    with patch.object(s, 'protected_json') as config, self.assertRaises(s.Coded) as caught:
                        b.handle({'operation': 'pm.tree', 'alias': PROD}, p, [])
                    self.assertEqual(caught.exception.code, 'refused')
                    config.assert_not_called()
        # The served contexts on the wrong socket.
        for principal in PRINCIPALS:
            other = b.BROKER if principal == 'relay' else b.RELAY
            with self.subTest(principal=principal, socket=other), self.assertRaises((s.Refusal, KeyError)):
                peer(principal, other)

    def test_on_behalf_and_label_grant_nothing(self):
        for principal in AGENTS + ('owner',):
            with self.subTest(principal=principal):
                self.refused(principal, {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                                         'origin': 'https://example.test', 'on_behalf': 'owner_ui'}, 'refused')
                self.refused(principal, {'operation': 'pm.confirm', 'alias': PROD, 'proposal': 'p' + '0' * 16,
                                         'decision': 'confirm', 'channel': 'ui', 'on_behalf': 'owner_ui',
                                         'binding': {'account': 'x', 'old_entry': None, 'new_entry': None,
                                                     'nonce': '0' * 32}}, 'refused')
        # The controller for a login is not the owner's UI: no pm.get, no writes.
        self.refused('controller', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD'},
                     'refused', on_behalf='orca_agent')
        self.refused('controller', {'operation': 'pm.write', 'alias': PROD, 'action': 'note', 'account': EXAMPLE,
                                    'note_b64': None}, 'refused', on_behalf='Owner UI')
        for bad in ('', 'x' * 201, 'tab\there', 7):
            with self.subTest(label=bad):
                self.refused('owner', {'operation': 'pm.tree', 'alias': PROD, 'label': bad}, 'refused')

    def test_request_fields_are_exact(self):
        cases = [
            {'operation': 'pm.tree', 'alias': PROD, 'path': '/'},
            {'operation': 'pm.accounts', 'alias': PROD, 'project_id': PROJECT},
            {'operation': 'pm.get', 'alias': PROD},
            {'operation': 'pm.get', 'alias': PROD, 'name': 'EXAMPLE_TEST_USER1_PASSWORD', 'account': EXAMPLE,
             'field': 'PASSWORD'},
            {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE},
            {'operation': 'pm.get', 'alias': PROD, 'name': 'EXAMPLE_TEST_USER1', 'field': 'PASSWORD'},
            {'operation': 'pm.write', 'alias': PROD, 'action': 'set', 'account': EXAMPLE, 'field': 'PASSWORD',
             'value_b64': 'eA==', 'command': ['id']},
            {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_account', 'account': EXAMPLE,
             'expected_version': 1},
            {'operation': 'pm.write', 'alias': PROD, 'action': 'format', 'account': EXAMPLE},
            {'operation': 'pm.write', 'alias': PROD, 'action': 'set', 'account': EXAMPLE, 'field': 'TOTP_SEED',
             'value_b64': api.to_b64(SEED), 'acknowledge_unknown': False},
            {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE, 'kind': 'switch'},
            {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE, 'kind': 'switch', 'entry': 'x',
             'value_b64': 'eA=='},
            {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE, 'kind': 'replace_everything'},
            {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE, 'kind': ['switch']},
            {'operation': 'pm.write', 'alias': PROD, 'action': {'set': 1}, 'account': EXAMPLE},
            {'operation': 'pm.tree', 'alias': 'fixture'},
            {'operation': 'pm.tree', 'alias': 'password-manager-staging'},
            {'operation': 'pm.fetch', 'alias': PROD},
            {'operation': 'pm.search', 'alias': PROD, 'query': ''},
            {'operation': 'pm.search', 'alias': PROD, 'query': 'q' * 201},
            {'operation': 'pm.audit', 'alias': PROD, 'limit': 1001},
            {'operation': 'pm.resolve', 'alias': PROD, 'names': []},
            {'operation': 'pm.resolve', 'alias': PROD, 'names': ['x'], 'all': 'yes'},
        ]
        before = self.generation()
        for request in cases:
            principal = 'orca_agent' if request['operation'] == 'pm.propose' else 'owner'
            with self.subTest(request=request), self.assertRaises(s.Coded) as caught:
                self.call(principal, request)
            self.assertIn(caught.exception.code, ('refused', 'not_bound'))
        self.assertEqual(self.generation(), before)

    def test_unbound_aliases_are_refused_before_the_store(self):
        for catalog, alias in ((pm_catalog(('prod',)), DEV), (pm_catalog(None), PROD)):
            with self.subTest(alias=alias), patch.object(pms.Store, 'load', side_effect=AssertionError('read')):
                self.refused('owner', {'operation': 'pm.tree', 'alias': alias}, 'not_bound', catalog=catalog)


# ---------- the Default (R4, OD14) ----------

class DefaultChanges(Fixtures):
    def agent_changes(self):
        """Every direct Default change pm.write offers, for the seeded account (PW1 Default, PW2 another entry)."""
        return [('set', {'field': 'PASSWORD', 'value_b64': api.to_b64(PW3)}),
                ('set', {'field': 'PASSWORD', 'value_b64': api.to_b64(PW2)}),
                ('add_entry', {'value_b64': api.to_b64(PW3), 'as_default': True}),
                ('set_default', {'entry': self.ids['other']}),
                ('remove_field', {'field': 'PASSWORD', 'successor': self.ids['other']}),
                ('remove_entry', {'entry': self.ids['entry'], 'successor': self.ids['other']})]

    def test_agents_are_refused_every_direct_default_change(self):
        before = self.store().load()
        for principal in AGENTS:
            for action, fields in self.agent_changes():
                with self.subTest(principal=principal, action=action):
                    self.refused(principal, {'operation': 'pm.write', 'alias': PROD, 'action': action,
                                             'account': EXAMPLE, **fields}, 'confirmation_required')
        self.assertEqual(self.store().load(), before, 'nothing was written')
        refusals = [e for e in self.audit() if e['outcome'] == 'confirmation_required']
        self.assertEqual(len(refusals), len(AGENTS) * len(self.agent_changes()))
        self.assertEqual({e['principal'] for e in refusals}, set(AGENTS))
        self.assertIn('Propose it', api.MESSAGES['confirmation_required'])

    def test_the_owner_and_the_owners_ui_change_it_directly(self):
        for principal in ('owner', 'owner_ui'):
            with self.subTest(principal=principal):
                self.setUp()
                for action, fields in self.agent_changes():
                    account = self.account(self.ids['account'])
                    entries = {e['value']: e['id'] for e in account['history']}
                    fields = dict(fields)
                    another = next(e for e in entries.values() if e != account['default'])
                    if 'successor' in fields:
                        fields['successor'] = another
                    if action == 'remove_entry':
                        fields['entry'] = account['default']
                    if action == 'set_default':
                        fields['entry'] = another
                    if action == 'add_entry' and pms.entry_with_value(account, PW3):
                        continue
                    result = self.write(principal, action, **fields)
                    self.assertTrue(result['changed'])
                    after = self.account(self.ids['account'])
                    self.assertTrue(after['default_confirmed'])
                    self.assertEqual(result['default'], after['default'])
                    self.assertEqual(result['revision'], after['revision'])
                self.assertFalse([e for e in self.audit() if e['outcome'] != 'ok'])

    def test_an_owner_removing_the_default_names_a_successor_while_others_remain(self):
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_field', 'account': EXAMPLE,
                               'field': 'PASSWORD'}, 'refused')
        self.write('owner', 'remove_field', field='PASSWORD', successor=self.ids['other'])
        account = self.account(self.ids['account'])
        self.assertEqual(([e['id'] for e in account['history']], account['default']), ([self.ids['other']],
                                                                                         self.ids['other']))
        self.write('owner', 'remove_field', field='PASSWORD')       # the last one: no successor, no Default
        account = self.account(self.ids['account'])
        self.assertEqual((account['history'], account['default'], account['default_confirmed']), ([], None, True))
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_field', 'account': EXAMPLE,
                               'field': 'PASSWORD'}, 'absent')

    def test_a_browser_save_is_recorded_as_one_only_for_the_owners_panel(self):
        # Integration (PES #149 W7, the coordinator's decision): the panel's save-offer writes carry the audit label
        # browser_save, and the entry's source says so for owner_ui only; anyone else sending it keeps its principal.
        cases = (('owner_ui', 'browser_save', 'browser_save'), ('owner_ui', 'panel', 'owner_ui'),
                 ('orca_agent', 'browser_save', 'orca_agent'), ('owner', 'browser_save', 'owner'))
        for n, (principal, label, source) in enumerate(cases):
            with self.subTest(principal=principal, label=label):
                value = 'sntl-pw3 browser ' + str(n)
                result = self.write(principal, 'add_entry', value_b64=api.to_b64(value), label=label)
                entry = pms.entry_of(self.account(self.ids['account']), result['entry'])
                self.assertEqual(entry['added_by'], {'source': source, 'principal': principal, 'label': label})
        result = self.write('owner_ui', 'add_account', '/web/shop/buyer/', record={'label': 'Shop', 'origins': []},
                            value_b64=api.to_b64(PW3), label='browser_save')
        self.assertEqual(self.account(result['account_id'])['history'][0]['added_by']['source'], 'browser_save')
        self.assertEqual(self.audit()[-1]['label'], 'browser_save')

    def test_what_is_not_a_default_change(self):
        # Creating an account with its first password, any writer; the first password of an account without one.
        for principal in AGENTS:
            path = '/web/' + principal.replace('_', '-') + '/user1/'
            result = self.write(principal, 'add_account', path, record={'label': 'New', 'origins': []},
                                value_b64=api.to_b64(PW3))
            account = self.account(result['account_id'])
            self.assertEqual((account['default'], account['default_confirmed']), (result['entry'], True))
            self.assertEqual(account['history'][0]['added_by'], {'source': principal, 'principal': principal})
            empty = self.write(principal, 'add_account', path.replace('user1', 'empty'), record={'label': 'Empty'})
            self.write(principal, 'set', empty['account_id'], field='PASSWORD', value_b64=api.to_b64(PW1))
            self.assertEqual(self.account(empty['account_id'])['history'][0]['value'], PW1)
            self.write(principal, 'add_entry', empty['account_id'], value_b64=api.to_b64(PW2))
            self.assertEqual(self.account(empty['account_id'])['history'][0]['value'], PW1, 'still the Default')
        # Setting the value the Default already holds changes nothing; adding a non-Default entry is allowed.
        result = self.write('orca_agent', 'set', field='PASSWORD', value_b64=api.to_b64(PW1))
        self.assertFalse(result['changed'])
        result = self.write('coding_worker', 'add_entry', value_b64=api.to_b64(PW3))
        account = self.account(self.ids['account'])
        self.assertEqual((account['default'], len(account['history'])), (self.ids['entry'], 3))
        self.refused('coding_worker', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_entry',
                                       'account': EXAMPLE, 'value_b64': api.to_b64(PW3)}, 'duplicate_value')
        # Removing a non-Default entry, and removing the whole account, need no confirmation.
        self.write('hermes', 'remove_entry', entry=result['entry'])
        self.write('admin_agent', 'remove_account')
        self.assertIsNone(self.account(self.ids['account']))

    def test_expected_version_is_the_revision_and_zero_means_absent(self):
        revision = self.account(self.ids['account'])['revision']
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'meta', 'account': EXAMPLE,
                               'changes': {'label': 'x'}, 'expected_version': revision + 1}, 'conflict')
        self.write('owner', 'meta', changes={'label': 'x'}, expected_version=revision)
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'set', 'account': EXAMPLE,
                               'field': 'TOTP_SEED', 'value_b64': api.to_b64(SEED), 'expected_version': 0}, 'conflict')
        new = self.write('owner', 'add_account', '/web/zero/user1/', record={'label': 'Zero'})
        self.write('owner_ui', 'set', new['account_id'], field='PASSWORD', value_b64=api.to_b64(PW2),
                   expected_version=0)                       # the 4.4 private UI's first value
        self.write('owner_ui', 'remove_field', new['account_id'], field='PASSWORD',
                   expected_version=self.account(new['account_id'])['revision'])


# ---------- values, fill, TOTP and logins ----------

class Values(Fixtures):
    def test_get_by_account_or_name_and_any_history_entry(self):
        for principal in ('owner', 'owner_ui', *AGENTS):
            with self.subTest(principal=principal):
                got = self.call(principal, {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE,
                                            'field': 'PASSWORD'})
                self.assertEqual(got, {'value': PW1, 'account_id': self.ids['account'], 'field': 'PASSWORD',
                                       'entry': self.ids['entry'], 'default': True})
                got = self.call(principal, {'operation': 'pm.get', 'alias': PROD, 'account': self.ids['account'],
                                            'field': 'PASSWORD', 'entry': self.ids['other']})
                self.assertEqual((got['value'], got['default']), (PW2, False))
        by_name = {'EXAMPLE_TEST_USER1_PASSWORD': PW1, 'WEB_EXAMPLE_TEST_USER1_TOTP_SEED': SEED,
                   'EXAMPLE_TEST_USER1_NOTE': NOTE, 'EXAMPLE_TEST_USER1_USERNAME': 'user1'}
        for name, value in by_name.items():
            self.assertEqual(self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'name': name})['value'],
                             value)
        record = json.loads(self.call('owner', {'operation': 'pm.get', 'alias': PROD,
                                                'name': 'EXAMPLE_TEST_USER1_ACCOUNT'})['value'])
        self.assertEqual(record, {'schema_version': 1, 'id': self.ids['account'], 'label': 'Example',
                                  'service': 'example-test', 'username': 'user1', 'origins': ['https://example.test'],
                                  'auth': 'password', 'totp_auto': True})
        self.assertEqual(self.call('owner', {'operation': 'pm.get', 'alias': PROD, 'name': 'EXAMPLE_TEST_USER1_PASSWORD',
                                             'entry': self.ids['other']})['value'], PW2)
        other = new_account('/work/example-test/user1/', passwords=(PW3,), username='')
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][other['id']] = other
            tx.commit()
        self.refused('owner', {'operation': 'pm.get', 'alias': PROD, 'name': 'EXAMPLE_TEST_USER1_PASSWORD'}, 'ambiguous')
        self.refused('owner', {'operation': 'pm.get', 'alias': PROD, 'name': 'NOBODY_HERE_PASSWORD'}, 'absent')
        self.refused('owner', {'operation': 'pm.get', 'alias': PROD, 'account': other['id'], 'field': 'USERNAME'},
                     'absent')
        self.refused('owner', {'operation': 'pm.get', 'alias': PROD, 'account': other['id'], 'field': 'NOTE'}, 'absent')
        self.refused('owner', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'NOTE',
                               'entry': self.ids['entry']}, 'refused')
        self.refused('owner', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                               'entry': 'e' + 'f' * 16}, 'absent')
        self.refused('owner', {'operation': 'pm.get', 'alias': DEV, 'account': EXAMPLE, 'field': 'PASSWORD'}, 'absent')

    def test_fill_checks_the_origin_the_sign_in_method_and_the_entry(self):
        def fill(field='PASSWORD', origin='https://example.test', account=EXAMPLE, **extra):
            return self.call('controller', {'operation': 'pm.fill', 'alias': PROD, 'account': account, 'field': field,
                                            'origin': origin, **extra}, on_behalf='orca_agent')
        self.assertEqual(fill(), {'value': PW1, 'account_id': self.ids['account'], 'field': 'PASSWORD',
                                  'entry': self.ids['entry'], 'default': True})
        self.assertEqual(fill(entry=self.ids['other'])['value'], PW2)
        self.assertEqual(fill('USERNAME')['value'], 'user1')
        for field, origin in (('PASSWORD', 'https://evil.example.net'), ('PASSWORD', 'https://example.test/'),
                              ('PASSWORD', 'http://example.test'), ('TOTP_SEED', 'https://example.test'),
                              ('NOTE', 'https://example.test'), ('PASSWORD', 'http://localhost:3000')):
            with self.subTest(field=field, origin=origin):
                with self.assertRaises(s.Coded) as caught:
                    fill(field, origin)
                self.assertEqual(caught.exception.code, 'refused')
        lan = new_account('/web/router/admin/', username='admin', origins=('http://192.168.99.1',), passwords=(PW3,))
        sso = new_account('/web/sso/user1/', origins=('https://example.test',), passwords=(), auth='sso')
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'].update({lan['id']: lan, sso['id']: sso})
            tx.commit()
        self.assertEqual(fill(origin='http://192.168.99.1', account=lan['id'])['value'], PW3)
        with self.assertRaises(s.Coded):
            fill(account=sso['id'])
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE,
                                                'field': 'PASSWORD', 'origin': 'https://example.test'})['value'], PW1)

    def test_totp_codes_come_from_the_stored_seed(self):
        with patch.object(pm, '_wall', return_value=1111111111.0):
            got = self.call('controller', {'operation': 'pm.totp', 'alias': PROD, 'account': EXAMPLE,
                                           'origin': 'https://example.test'})
        self.assertEqual(got, {'code': '050471', 'valid_for_s': 29, 'account_id': self.ids['account']})
        self.write('owner', 'meta', changes={'totp_auto': False})
        self.refused('controller', {'operation': 'pm.totp', 'alias': PROD, 'account': EXAMPLE,
                                    'origin': 'https://example.test'}, 'refused')
        self.write('owner', 'meta', changes={'totp_auto': True})
        self.write('owner', 'remove_field', field='TOTP_SEED')
        self.refused('controller', {'operation': 'pm.totp', 'alias': PROD, 'account': EXAMPLE,
                                    'origin': 'https://example.test'}, 'absent')
        with patch.object(pm, 'clock_synchronized', return_value=False), \
                patch.object(pms.Store, 'load', side_effect=AssertionError('read before the clock check')):
            self.refused('controller', {'operation': 'pm.totp', 'alias': PROD, 'account': EXAMPLE,
                                        'origin': 'https://example.test'}, 'clock_unsynchronized')

    def test_login_results_record_the_entry_and_never_change_the_default(self):
        for outcome in ('success', 'failure'):
            result = self.call('controller', {'operation': 'pm.login_result', 'alias': PROD, 'account': EXAMPLE,
                                              'entry': self.ids['other'], 'outcome': outcome}, on_behalf='orca_agent')
            self.assertEqual(result, {'account_id': self.ids['account'], 'entry': self.ids['other'], 'recorded': True})
            account = self.account(self.ids['account'])
            entry = next(e for e in account['history'] if e['id'] == self.ids['other'])
            self.assertEqual(entry['last_login'], {'at': pms.iso(NOW), 'outcome': outcome, 'principal': 'orca_agent'})
            self.assertEqual(account['last_use'], {'at': pms.iso(NOW), 'principal': 'orca_agent', 'op': 'login'})
            self.assertEqual(account['default'], self.ids['entry'])
        self.refused('controller', {'operation': 'pm.login_result', 'alias': PROD, 'account': EXAMPLE,
                                    'entry': self.ids['other'], 'outcome': 'logged-in'}, 'refused')
        # One vocabulary, om_pm_api's: the controller sends it and the store keeps it (no copy in om_pm_store).
        self.assertEqual(api.LOGIN_OUTCOMES, ('success', 'failure', 'challenge', 'human_required', 'declined', 'expired',
                                              'invalidated', 'cancelled', 'unavailable', 'invalid_code', 'refused',
                                              'unknown'))
        self.assertFalse(hasattr(pms, 'LOGIN_OUTCOMES'))

    def test_values_never_touch_the_network(self):
        with patch.object(s, 'Client', side_effect=AssertionError('the vault was reached')), \
                patch.object(pm, 'Vault', side_effect=AssertionError('the vault was reached')), \
                patch.object(pm, 'relay_control', side_effect=AssertionError('the relay was reached')), \
                patch('socket.socket.connect', side_effect=AssertionError('a socket connected')), \
                patch.object(pm, '_wall', return_value=1111111111.0):
            peer_get, peer_fill = peer('orca_agent'), peer('controller')
            for request, p in (({'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD'}, peer_get),
                               ({'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                                 'origin': 'https://example.test'}, peer_fill),
                               ({'operation': 'pm.totp', 'alias': PROD, 'account': EXAMPLE,
                                 'origin': 'https://example.test'}, peer_fill)):
                with self.subTest(op=request['operation']), patch.object(s, 'protected_json', return_value=self.catalog):
                    self.assertTrue(b.handle(request, p, [])['ok'])

    def test_values_cross_as_canonical_base64_of_exact_text(self):
        for bad in ('not base64!', 'eA', base64.b64encode(b'\xff').decode(), '', base64.b64encode(b'x' * 4097).decode(),
                    base64.b64encode(b'a\x00b').decode(), None, 7):
            with self.subTest(bad=repr(bad)[:20]):
                self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_entry',
                                       'account': EXAMPLE, 'value_b64': bad}, 'refused')
        exact = [' leading', 'trailing ', '\ttab', 'crlf\r\n', '${REF}', 'om-enc:b64:aGk=', '‮RTL', 'x' * 4096]
        for value in exact:
            with self.subTest(value=repr(value[:12])):
                result = self.write('owner', 'add_entry', value_b64=api.to_b64(value))
                got = self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE,
                                               'field': 'PASSWORD', 'entry': result['entry']})
                self.assertEqual(got['value'], value)


# ---------- proposals and confirmations (R4, OD14, contract sections 3 and 5) ----------

class FakeSync:
    """om_pm_sync.reconcile as the contract describes it: one outcome per call, persist_history before an overwrite."""

    def __init__(self):
        self.calls, self.outcome, self.raises, self.infisical = [], None, None, []

    def module(self):
        module = types.ModuleType('om_pm_sync')
        module.reconcile = self.reconcile
        return module

    def reconcile(self, vault, account, *, target, remote, persist_history, check, persist_note=None, save=None):
        check()
        self.calls.append({'target': target, 'remote': copy.deepcopy(remote), 'default': account['default'],
                           'path': account['path'], 'environment': vault.environment})
        if self.raises is not None:
            raise self.raises
        added = persist_history(list(self.infisical)) if self.infisical else []
        outcome = self.outcome or ('removed' if target == 'absent' else 'added' if remote is None else 'updated')
        return {'outcome': outcome, 'changed': {'password': True, 'fields': ['label']},
                'versions': {'before': {'PASSWORD': None, 'ACCOUNT': None}, 'after': {'PASSWORD': 2, 'ACCOUNT': 1}},
                'history_added': added, 'foreign_keys': ['OTHER_KEY'],
                'remote': None if target == 'absent' else {'path': account['path'],
                                                           'password': {'id': 'secret-p', 'version': 2},
                                                           'account': {'id': 'secret-a', 'version': 1},
                                                           'folder_id': 'folder-1'}}


class ProposalRetention(StoreCase):
    """Cross the retention budget at test scale, through the real writer, schema and ten-pending limit."""

    def setUp(self):
        super().setUp()
        self.assertEqual((pms.MAX_PROPOSALS, api.MAX_PENDING_PROPOSALS), (2000, 10))
        # Still exceeds the ten-pending limit, spans both partitions and includes every closed state.
        self.enterContext(patch.object(pms, 'MAX_PROPOSALS', 20))
        self.targets = {}
        for alias, partition in ((PROD, 'prod'), (DEV, 'dev')):
            account = new_account('/web/retention-target/user1/', passwords=(PW1, PW2), partition=partition)
            self.seed(account, partition=partition)
            self.targets[alias] = account

    def full_map(self, pending=0, expires_in=api.PROPOSAL_EXPIRY_S):
        now = self.now[0]
        with self.store().writing() as tx:
            tx.body['proposals'] = {}
            accounts_by_path = {partition: {a['path']: a for a in tx.partition(partition)['accounts'].values()}
                                for partition in pms.PARTITIONS}
            for n in range(pms.MAX_PROPOSALS):
                alias, partition = (PROD, 'prod') if n % 2 == 0 else (DEV, 'dev')
                is_pending = n < pending
                account = self.targets[alias]
                if is_pending:
                    path = '/web/retention-legacy/user%d/' % n
                    account = accounts_by_path[partition].get(path) or new_account(
                        path, username='user%d' % n, passwords=(PW1,), partition=partition)
                    tx.partition(partition)['accounts'][account['id']] = account
                state = 'pending' if is_pending else ('applied', 'declined', 'expired', 'stale', 'undelivered')[n % 5]
                decision = {'applied': 'confirm', 'declined': 'decline', 'expired': 'expired', 'stale': 'stale'}
                # Pending records alternate older/newer than the closed records: age must never make them evictable.
                created = now - ((800 if n % 2 else 1) if is_pending else 500 + n % 200)
                proposal = {'id': 'p%016x' % n, 'nonce': '%032x' % n, 'partition': partition,
                            'account': account['id'], 'kind': 'add_default', 'old_entry': account['default'],
                            'new_entry': 'e%016x' % n, 'proposer': {'principal': 'orca_agent'},
                            'created_at': pms.iso(created), 'expires_at': pms.iso(now + expires_in),
                            'state': state, 'channels': ['ui'] if n % 2 else ['telegram', 'ui'], 'telegram': None,
                            'decided': None if state in ('pending', 'undelivered') else
                                {'channel': 'expiry' if state == 'expired' else 'ui',
                                 'decision': decision[state], 'at': pms.iso(now)},
                            'applied': {'revision': 1} if state == 'applied' else None, 'sync': None}
                if is_pending:
                    proposal['value'] = PW3
                tx.body['proposals'][proposal['id']] = proposal
            tx.commit()
        proposals = self.body()['proposals']
        self.assertEqual(len(proposals), pms.MAX_PROPOSALS)
        return proposals

    def request(self, alias):
        return {'operation': 'pm.propose', 'alias': alias, 'account': self.targets[alias]['id'], 'kind': 'add_default',
                'value_b64': api.to_b64(PW3)}

    def assert_targets_unchanged(self):
        for alias, account in self.targets.items():
            self.assertTrue(self.account(account['id'], s.PM_ALIASES[alias]) == account,
                            'retention and proposal admission preserve exact account values, Defaults and history')

    def test_full_closed_map_admits_and_evicts_only_the_oldest_closed_record(self):
        for alias in (PROD, DEV):
            with self.subTest(alias=alias):
                before = self.full_map()
                oldest = min(before, key=lambda key: before[key]['created_at'])
                partitions = self.body()['partitions']
                result = self.call('orca_agent', self.request(alias))
                stored = self.body()['proposals']
                self.assertEqual((result['proposal']['state'], len(stored)), ('pending', pms.MAX_PROPOSALS))
                self.assertEqual(set(before) - set(stored), {oldest})
                self.assertTrue(all(stored[key] == proposal for key, proposal in before.items() if key != oldest),
                                'every other closed record is retained exactly')
                self.assertTrue(self.body()['partitions'] == partitions, 'no account or recovery history changes')
                self.assert_targets_unchanged()

    def test_full_newly_expired_legacy_map_admits_cleans_values_and_audits_every_expiry_once(self):
        for alias in (PROD, DEV):
            with self.subTest(alias=alias):
                before = self.full_map(pending=pms.MAX_PROPOSALS, expires_in=1)
                self.now[0] += 1
                self.assertEqual(self.call('owner_ui', {'operation': 'pm.status'})['proposals_pending'], 0)
                self.assertTrue(all(p['state'] == 'pending' for p in self.body()['proposals'].values()), 'unswept')
                audit_before = sum(e['outcome'] == 'proposal_expired' for e in self.audit())
                result = self.call('hermes', self.request(alias))
                stored = self.body()['proposals']
                oldest = min(before, key=lambda key: before[key]['created_at'])
                self.assertEqual((result['proposal']['state'], len(stored)), ('pending', pms.MAX_PROPOSALS))
                self.assertEqual(set(before) - set(stored), {oldest})
                self.assertTrue(all(p['state'] == 'expired' and 'value' not in p
                                    for key, p in stored.items() if key in before), 'expired values are cleared')
                expiries = [e for e in self.audit() if e['outcome'] == 'proposal_expired']
                self.assertEqual(len(expiries) - audit_before, pms.MAX_PROPOSALS, 'even the evicted expiry is diagnosed')
                self.assertEqual({e['proposal'] for e in expiries}, set(before))
                with self.store().writing() as tx:
                    tx.commit()
                self.assertEqual(sum(e['outcome'] == 'proposal_expired' for e in self.audit()), len(expiries))
                self.assert_targets_unchanged()
                assert_clean(self, self.state_files(), 'the expiry audit and other non-store state')

    def test_full_mixed_age_map_preserves_every_pending_record_and_the_global_ten_cap(self):
        for alias in (PROD, DEV):
            with self.subTest(alias=alias):
                before = self.full_map(pending=9)
                pending = {key: p for key, p in before.items() if p['state'] == 'pending'}
                closed = {key: p for key, p in before.items() if p['state'] != 'pending'}
                oldest = min(closed, key=lambda key: closed[key]['created_at'])
                result = self.call('hermes', self.request(alias))
                stored = self.body()['proposals']
                self.assertEqual((result['proposal']['state'], len(stored)), ('pending', pms.MAX_PROPOSALS))
                self.assertEqual(set(before) - set(stored), {oldest})
                self.assertTrue(all(stored[key] == proposal for key, proposal in pending.items()),
                                'all legacy pending records, bindings and exact staged values survive')
                self.assertEqual(self.call('owner_ui', {'operation': 'pm.status'})['proposals_pending'], 10)
                raw, relayed = self.store().raw(), len(self.relay)
                other = DEV if alias == PROD else PROD
                self.refused('orca_agent', self.request(other), 'proposal_limit')
                self.assertTrue(self.store().raw() == raw, 'cap refusal does not commit maintenance or eviction')
                self.assertEqual(len(self.relay), relayed)
                self.assert_targets_unchanged()

    def test_full_unexpired_legacy_map_remains_readable_decidable_and_refuses_atomically(self):
        before = self.full_map(pending=pms.MAX_PROPOSALS)
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.status'})['proposals_pending'], pms.MAX_PROPOSALS)
        raw, relayed = self.store().raw(), len(self.relay)
        for alias in (PROD, DEV):
            self.assertEqual(len(self.call('owner_ui', {'operation': 'pm.tree', 'alias': alias})['proposals']),
                             pms.MAX_PROPOSALS // 2)
            self.refused('orca_agent', self.request(alias), 'proposal_limit')
            self.assertTrue(self.store().raw() == raw, 'every legacy pending record survives byte for byte')
            self.assertEqual(len(self.relay), relayed, 'refuse before delivery')
        proposal = next(iter(before.values()))
        alias = PROD if proposal['partition'] == 'prod' else DEV
        self.call('owner_ui', {'operation': 'pm.confirm', 'alias': alias, 'proposal': proposal['id'], 'decision': 'decline',
                               'channel': 'ui', 'binding': {key: proposal[key] for key in api.BINDING_FIELDS}})
        stored = self.body()['proposals']
        self.assertEqual((len(stored), stored[proposal['id']]['state']), (pms.MAX_PROPOSALS, 'declined'))
        self.assertTrue(all(stored[key] == p for key, p in before.items() if key != proposal['id']),
                        'deciding one legacy proposal never erases its siblings')
        self.assert_targets_unchanged()

    def test_the_writer_cannot_evict_pending_records_or_hide_invalid_records_or_bypass_the_byte_bound(self):
        self.full_map(pending=pms.MAX_PROPOSALS)
        raw = self.store().raw()
        with self.assertRaises(s.Coded) as caught, self.store().writing() as tx:
            extra = dict(next(iter(tx.body['proposals'].values())), id='p%016x' % pms.MAX_PROPOSALS)
            tx.body['proposals'][extra['id']] = extra
            tx.commit()
        self.assertEqual(caught.exception.code, 'refused', 'the schema still refuses more than MAX_PROPOSALS pending records')
        self.assertTrue(self.store().raw() == raw)
        for invalid in (True, False):
            with self.subTest(invalid=invalid):
                before = self.full_map()
                raw = self.store().raw()
                with self.assertRaises(s.Coded) as caught, self.store().writing() as tx:
                    extra = dict(next(iter(before.values())), id='p%016x' % pms.MAX_PROPOSALS)
                    tx.body['proposals'][extra['id']] = extra
                    if invalid:
                        oldest = min(before, key=lambda key: before[key]['created_at'])
                        tx.body['proposals'][oldest]['unexpected'] = True
                    tx.commit(reserve=0 if invalid else pms.MAX_STORE)
                self.assertEqual(caught.exception.code, 'refused' if invalid else 'too_large')
                self.assertTrue(self.store().raw() == raw, 'failed commits preserve even eligible closed history')


class Proposals(Fixtures):
    def setUp(self):
        super().setUp()
        self.sync = FakeSync()
        self.enterContext(patch.dict(sys.modules, {'om_pm_sync': self.sync.module()}))

    def confirm(self, result, decision='confirm', principal='relay', **change):
        proposal = result['proposal']
        binding = {'account': proposal['account']['id'], 'old_entry': proposal['old_entry'],
                   'new_entry': proposal['new_entry'], 'nonce': self.nonce(proposal['id'])}
        binding.update(change.pop('binding', {}))
        request = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal['id'], 'decision': decision,
                   'binding': binding, 'channel': 'telegram' if principal == 'relay' else 'ui', **change}
        if principal == 'relay':
            request.setdefault('evidence', {'update_id': 11, 'prompt_message_id': 77, 'reply_message_id': 12})
        return self.call(principal, request)

    def nonce(self, proposal_id):
        return next(r['request']['nonce'] for r in self.relay if r['request']['request_id'] == proposal_id)

    def refused_confirm(self, result, code, **kw):
        with self.assertRaises(s.Coded) as caught:
            self.confirm(result, **kw)
        self.assertEqual(caught.exception.code, code)

    def test_a_proposal_shows_the_owner_both_values_and_returns_them_to_the_agent(self):
        result = self.propose('orca_agent', label='term_synthetic')
        proposal = result['proposal']
        self.assertEqual((proposal['state'], proposal['kind'], proposal['old_entry'], proposal['new_entry']),
                         ('pending', 'switch', self.ids['entry'], self.ids['other']))
        self.assertEqual((result['old_b64'], result['new_b64']), (api.to_b64(PW1), api.to_b64(PW2)))
        self.assertEqual(result['account'], {'id': self.ids['account'], 'path': EXAMPLE, 'label': 'Example',
                                             'site': 'https://example.test', 'username': 'user1'})
        self.assertEqual(proposal['proposer'], {'principal': 'orca_agent', 'label': 'term_synthetic'})
        self.assertEqual(pms.epoch(proposal['expires_at']) - pms.epoch(proposal['created_at']), 900)
        sent = self.relay[-1]
        request = sent['request']
        self.assertEqual(set(request), {'v', 'op', 'request_id', 'alias', 'nonce', 'expires_in_s', 'binding', 'labels'})
        self.assertEqual((request['v'], request['op'], request['request_id'], request['alias'], request['expires_in_s']),
                         (1, 'confirm.request', proposal['id'], PROD, 900))
        self.assertRegex(request['nonce'], r'\A[0-9a-f]{32}\Z')
        self.assertEqual(request['binding'], {'account': self.ids['account'], 'old_entry': self.ids['entry'],
                                              'new_entry': self.ids['other']})
        self.assertEqual(request['labels'], {'proposer': 'an Orca agent', 'account': 'Example',
                                             'site': 'https://example.test', 'username': 'user1', 'kind': 'switch'})
        self.assertEqual(sent['values'], {'old': PW1, 'new': PW2}, 'exact, in the sealed memory file only')
        import fcntl
        self.assertEqual(sent['sealed'] & (fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW
                                           | fcntl.F_SEAL_SEAL),
                         fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        assert_clean(self, request, 'the relay request')
        stored = self.body()['proposals'][proposal['id']]
        self.assertEqual((stored['state'], stored['telegram'], stored['channels']), ('pending', {'message_id': 77},
                                                                                    ['telegram', 'ui']))
        for principal in ('hermes', 'admin_agent', 'coding_worker'):
            self.assertEqual(PRINCIPALS.index(principal) >= 0, True)
        self.assertEqual(pm.PROPOSERS, {'hermes': 'Hermes', 'orca_agent': 'an Orca agent',
                                        'coding_worker': 'a coding worker', 'admin_agent': 'an admin agent'})
        view = self.call('owner', {'operation': 'pm.proposal', 'alias': PROD, 'proposal': proposal['id']})
        self.assertEqual(view, self.call('hermes', {'operation': 'pm.proposal', 'alias': PROD,
                                                    'proposal': proposal['id']}))
        self.assertEqual(view['state'], 'pending')
        assert_clean(self, view, 'pm.proposal')
        tree = self.call('owner', {'operation': 'pm.tree', 'alias': PROD})
        self.assertEqual([p['id'] for p in tree['proposals']], [proposal['id']])

    def test_one_pending_proposal_per_account_and_a_real_change_only(self):
        first = self.propose('hermes')
        self.refused('orca_agent', {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE, 'kind': 'switch',
                                    'entry': self.ids['other']}, 'proposal_pending')
        self.confirm(first, 'decline')
        self.refused('orca_agent', {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE, 'kind': 'switch',
                                    'entry': self.ids['entry']}, 'refused')          # the Default already
        self.refused('orca_agent', {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE,
                                    'kind': 'confirm_provisional'}, 'refused')       # confirmed already
        self.refused('orca_agent', {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE,
                                    'kind': 'add_default', 'value_b64': api.to_b64(PW1)}, 'refused')
        self.refused('orca_agent', {'operation': 'pm.propose', 'alias': PROD, 'account': EXAMPLE,
                                    'kind': 'remove_default'}, 'refused')            # a successor is needed
        empty = self.write('owner', 'add_account', '/web/empty/user1/', record={'label': 'Empty'})
        self.refused('orca_agent', {'operation': 'pm.propose', 'alias': PROD, 'account': empty['account_id'],
                                    'kind': 'add_default', 'value_b64': api.to_b64(PW3)}, 'refused')
        self.assertEqual(len(self.relay), 1, 'only real changes reach the owner')

    def test_add_default_holds_the_value_in_the_proposal_until_the_owner_confirms(self):
        """R4 and PoD#5 (4.5.0 review F2): the new password joins the history only when the owner confirms. A decline,
        an expiry or staleness leaves the account exactly as it was; a proposal Telegram cannot show waits on the
        private UI's card with its value (PR B), and leaves the account as it was until the owner answers there."""
        before = self.account(self.ids['account'])
        result = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW3))
        self.assertEqual(self.account(self.ids['account']), before, 'proposing changes nothing')
        self.assertEqual(self.relay[-1]['values'], {'old': PW1, 'new': PW3})
        self.assertEqual((api.from_b64(result['old_b64']), api.from_b64(result['new_b64'])), (PW1, PW3))
        self.assertNotIn('value', result['proposal'])
        self.assertEqual(self.body()['proposals'][result['proposal']['id']]['value'], PW3, 'it waits in the proposal')
        assert_clean(self, self.call('orca_agent', {'operation': 'pm.proposal', 'alias': PROD,
                                                    'proposal': result['proposal']['id']}), 'pm.proposal')
        self.confirm(result, 'decline')
        self.assertEqual(self.account(self.ids['account']), before, 'a decline changes nothing')
        self.assertNotIn('value', self.body()['proposals'][result['proposal']['id']], 'the value goes with the decision')
        # Expired: the same, and the value goes with the expiry.
        result = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW3))
        self.now[0] += api.PROPOSAL_EXPIRY_S + 1
        self.refused_confirm(result, 'proposal_expired')
        self.assertEqual(self.account(self.ids['account']), before)
        self.assertNotIn('value', self.body()['proposals'][result['proposal']['id']])
        # Telegram cannot show it: it waits on the private UI's card, the value still held, and a decline there drops it.
        self.relay_answer = OSError(111, 'Connection refused')
        result = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW3))
        self.relay_answer = {'ok': True, 'message_id': 77}
        self.assertEqual(result['telegram'], 'relay_unavailable')
        stored = self.body()['proposals'][result['proposal']['id']]
        self.assertEqual((stored['state'], stored['channels'], stored['value']), ('pending', ['ui'], PW3))
        self.assertEqual(self.account(self.ids['account']), before)
        self.confirm(result, 'decline', principal='owner_ui', binding={'nonce': stored['nonce']})
        self.assertEqual(self.account(self.ids['account']), before)
        self.assertFalse([p for p in self.body()['proposals'].values() if 'value' in p])
        # Stale: the history gained that value meanwhile.
        result = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW3))
        self.write('owner', 'add_entry', value_b64=api.to_b64(PW3))
        self.refused_confirm(result, 'proposal_stale')
        self.assertNotIn('value', self.body()['proposals'][result['proposal']['id']])
        self.write('owner', 'remove_entry', entry=pms.entry_with_value(self.account(self.ids['account']), PW3)['id'])
        # Confirmed: the value joins the history under the id the binding named, with the proposer as its source.
        result = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW3))
        self.assertEqual(self.confirm(result)['state'], 'applied')
        account = self.account(self.ids['account'])
        entry = pms.entry_of(account, result['new_entry'])
        self.assertEqual((entry['value'], entry['added_by']['source'], account['default'], account['default_confirmed']),
                         (PW3, 'admin_agent', result['new_entry'], True))
        self.assertNotIn('value', self.body()['proposals'][result['proposal']['id']])
        # A value the history holds proposes switching to that entry.
        again = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW1))
        self.assertEqual((again['proposal']['kind'], again['new_entry']), ('switch', self.ids['entry']))

    def test_a_held_value_is_only_ever_a_pending_add_default_proposals(self):
        result = self.propose('admin_agent', 'add_default', value_b64=api.to_b64(PW3))
        stored = dict(self.body()['proposals'][result['proposal']['id']])
        pms.validate_proposal(stored)
        for change in ({'state': 'declined'}, {'kind': 'switch'}, {'new_entry': None}, {'value': ''},
                       {'value': 'x' * (api.MAX_PASSWORD + 1)}, {'value': 'nul\x00'}):
            with self.subTest(change=change):
                with self.assertRaises(pms.Invalid):
                    pms.validate_proposal(dict(stored, **change))

    def test_confirm_from_the_relay_applies_once(self):
        result = self.propose('hermes')
        before = self.account(self.ids['account'])['revision']
        answer = self.confirm(result)
        self.assertEqual(answer, {'state': 'applied', 'account': self.ids['account'], 'revision': before + 1,
                                  'sync': None})
        account = self.account(self.ids['account'])
        self.assertEqual((account['default'], account['default_confirmed']), (self.ids['other'], True))
        stored = self.body()['proposals'][result['proposal']['id']]
        self.assertEqual((stored['state'], stored['applied'], stored['decided']['channel'], stored['decided']['decision'],
                          stored['decided']['evidence']),
                         ('applied', {'revision': before + 1}, 'telegram', 'confirm',
                          {'update_id': 11, 'prompt_message_id': 77, 'reply_message_id': 12}))
        self.refused_confirm(result, 'proposal_used')                         # replayed
        self.refused_confirm(result, 'proposal_used', decision='decline')
        self.assertEqual(self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE,
                                                  'field': 'PASSWORD'})['value'], PW2)
        entries = [e for e in self.audit() if e.get('proposal') == result['proposal']['id']]
        self.assertEqual([(e['op'], e['principal'], e['outcome'], e.get('channel')) for e in entries],
                         [('pm.propose', 'hermes', 'ok', None), ('pm.confirm', 'relay', 'ok', 'telegram'),
                          ('pm.confirm', 'relay', 'proposal_used', 'telegram'),
                          ('pm.confirm', 'relay', 'proposal_used', 'telegram')])

    def test_decline_and_confirm_from_the_owners_ui(self):
        result = self.offer_on_the_ui(self.propose('coding_worker'))
        self.assertEqual(self.confirm(result, 'decline', principal='owner_ui')['state'], 'declined')
        self.assertEqual(self.account(self.ids['account'])['default'], self.ids['entry'])
        self.assertEqual(self.body()['proposals'][result['proposal']['id']]['decided']['channel'], 'ui')
        result = self.offer_on_the_ui(self.propose('coding_worker'))
        self.assertEqual(self.confirm(result, principal='owner_ui')['state'], 'applied')
        self.assertEqual(self.account(self.ids['account'])['default'], self.ids['other'])

    def test_each_channel_belongs_to_its_caller_and_no_agent_confirms(self):
        result = self.propose('hermes')
        binding = {'account': self.ids['account'], 'old_entry': self.ids['entry'], 'new_entry': self.ids['other'],
                   'nonce': self.nonce(result['proposal']['id'])}
        base = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': result['proposal']['id'], 'decision': 'confirm',
                'binding': binding}
        self.refused('relay', dict(base, channel='ui'), 'refused')
        self.refused('owner_ui', dict(base, channel='telegram'), 'refused')
        for principal in AGENTS + ('owner', 'controller'):
            with self.subTest(principal=principal):
                self.refused(principal, dict(base, channel='ui'), 'refused')
                self.refused(principal, dict(base, channel='telegram'), 'refused')
        self.assertEqual(self.body()['proposals'][result['proposal']['id']]['state'], 'pending')
        self.assertEqual(self.account(self.ids['account'])['default'], self.ids['entry'])

    def test_a_confirmation_for_anything_else_is_a_binding_mismatch(self):
        result = self.propose('orca_agent')
        other = self.write('owner', 'add_account', '/web/other/user1/', record={'label': 'Other'},
                           value_b64=api.to_b64(PW3))
        for change in ({'account': other['account_id']}, {'old_entry': self.ids['other']},
                       {'new_entry': self.ids['entry']}, {'new_entry': None}, {'nonce': '0' * 32},
                       {'nonce': self.nonce(result['proposal']['id']).upper()}):
            with self.subTest(change=change):
                self.refused_confirm(result, 'binding_mismatch', binding=change)
        self.refused_confirm(result, 'binding_mismatch',
                             evidence={'update_id': 11, 'prompt_message_id': 78, 'reply_message_id': 12})
        for binding in ({'account': self.ids['account']}, dict.fromkeys(('account', 'old_entry', 'new_entry', 'nonce',
                                                                          'extra'))):
            request = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': result['proposal']['id'],
                       'decision': 'confirm', 'binding': binding, 'channel': 'telegram'}
            self.refused('relay', request, 'refused')
        self.refused('relay', {'operation': 'pm.confirm', 'alias': PROD, 'proposal': 'p' + 'a' * 16, 'decision':
                               'confirm', 'binding': {'account': 'x', 'old_entry': None, 'new_entry': None,
                                                      'nonce': '0' * 32}, 'channel': 'telegram'}, 'absent')
        self.refused('relay', {'operation': 'pm.confirm', 'alias': DEV, 'proposal': result['proposal']['id'],
                               'decision': 'confirm', 'binding': {'account': self.ids['account'],
                                                                  'old_entry': self.ids['entry'],
                                                                  'new_entry': self.ids['other'],
                                                                  'nonce': self.nonce(result['proposal']['id'])},
                               'channel': 'telegram'}, 'absent')
        self.assertEqual(self.confirm(result)['state'], 'applied', 'a mismatch did not use the proposal up')

    def test_an_expired_proposal_changes_nothing(self):
        result = self.propose('hermes')
        self.now[0] += api.PROPOSAL_EXPIRY_S + 1
        self.refused_confirm(result, 'proposal_expired')
        stored = self.body()['proposals'][result['proposal']['id']]
        self.assertEqual((stored['state'], stored['decided']['channel']), ('expired', 'expiry'))
        self.refused_confirm(result, 'proposal_expired')
        self.assertEqual(self.account(self.ids['account'])['default'], self.ids['entry'])
        expiries = [e for e in self.audit() if e.get('action') == 'expired']
        self.assertEqual([(e['proposal'], e['outcome']) for e in expiries],
                         [(result['proposal']['id'], 'proposal_expired')])
        # An expiry nobody answered is recorded by the next write.
        late = self.propose('hermes')
        self.now[0] += api.PROPOSAL_EXPIRY_S + 1
        self.assertEqual(self.call('owner', {'operation': 'pm.proposal', 'alias': PROD,
                                             'proposal': late['proposal']['id']})['state'], 'expired')
        self.write('owner', 'note', note_b64=None)
        self.assertEqual(self.body()['proposals'][late['proposal']['id']]['state'], 'expired')
        self.assertEqual(len([e for e in self.audit() if e.get('action') == 'expired']), 2)

    def test_a_stale_proposal_changes_nothing(self):
        cases = {
            'the Default changed': lambda: self.write('owner', 'add_entry', value_b64=api.to_b64(PW3), as_default=True),
            'the new entry was removed': lambda: self.write('owner', 'remove_entry', entry=self.ids['other']),
            'the account was removed': lambda: self.write('owner', 'remove_account'),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.setUp()
                result = self.propose('orca_agent')
                change()
                self.refused_confirm(result, 'proposal_stale')
                self.assertEqual(self.body()['proposals'][result['proposal']['id']]['state'], 'stale')
                self.refused_confirm(result, 'proposal_used')
        # A provisional Default the owner confirmed meanwhile.
        self.setUp()
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][self.ids['account']]['default_confirmed'] = False
            tx.commit()
        result = self.propose('orca_agent', 'confirm_provisional')
        self.assertEqual((result['old_entry'], result['new_entry']), (self.ids['entry'], self.ids['entry']))
        self.write('owner', 'set_default', entry=self.ids['entry'])
        self.refused_confirm(result, 'proposal_stale')

    def test_remove_default_moves_the_old_entry_to_the_removed_items(self):
        result = self.propose('hermes', 'remove_default', successor=self.ids['other'])
        self.assertEqual(self.relay[-1]['values'], {'old': PW1, 'new': PW2})
        self.confirm(result)
        account = self.account(self.ids['account'])
        self.assertEqual(([e['id'] for e in account['history']], account['default']),
                         ([self.ids['other']], self.ids['other']))
        removed = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items']
        self.assertEqual([(i['kind'], i['entry']['id'], i['entry']['was_default'], i['removed_by'])
                          for i in removed], [('entry', self.ids['entry'], True, {'principal': 'hermes'})])
        # The last password goes only with nothing left: new is none.
        result = self.propose('hermes', 'remove_default')
        self.assertEqual((result['new_entry'], result['new_b64'], self.relay[-1]['values']),
                         (None, None, {'old': PW2, 'new': None}))
        self.confirm(result)
        account = self.account(self.ids['account'])
        self.assertEqual((account['history'], account['default']), ([], None))

    def test_a_proposal_telegram_cannot_show_waits_on_the_private_ui_card(self):
        """PR B (R4): the private UI's card is the second channel. A proposal Telegram cannot show stays pending there
        only: the agent gets the values and the reason, the relay can never confirm it, and the owner's UI can."""
        for answer, code in ((OSError(111, 'Connection refused'), 'relay_unavailable'),
                             ({'ok': False, 'sent': False, 'error': 'too_long'}, 'too_long'),
                             ({'ok': False, 'sent': None, 'error': 'Telegram is unreachable'}, 'relay_unavailable'),
                             ({'ok': True}, 'relay_unavailable'), (ValueError('bad reply'), 'relay_unavailable')):
            with self.subTest(answer=answer):
                for p in self.body()['proposals'].values():
                    if p['state'] == 'pending':
                        self.call('owner_ui', {'operation': 'pm.confirm', 'alias': PROD, 'proposal': p['id'],
                                               'decision': 'decline', 'channel': 'ui',
                                               'binding': {'account': p['account'], 'old_entry': p['old_entry'],
                                                           'new_entry': p['new_entry'], 'nonce': p['nonce']}})
                self.relay_answer = answer
                result = self.propose('orca_agent', 'add_default', value_b64=api.to_b64(PW3))
                self.assertEqual(result['telegram'], code)
                self.assertEqual(result['proposal']['channels'], ['ui'])
                self.assertEqual(api.from_b64(result['new_b64']), PW3)
                stored = self.body()['proposals'][result['proposal']['id']]
                self.assertEqual((stored['state'], stored['channels'], stored['telegram']), ('pending', ['ui'], None))
                self.assertEqual(self.account(self.ids['account'])['default'], self.ids['entry'])
        binding = {'account': stored['account'], 'old_entry': stored['old_entry'], 'new_entry': stored['new_entry'],
                   'nonce': stored['nonce']}
        relay = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': stored['id'], 'decision': 'confirm',
                 'binding': binding, 'channel': 'telegram'}
        self.refused('relay', relay, 'refused')
        self.assertEqual(self.account(self.ids['account'])['default'], self.ids['entry'])
        answer = self.call('owner_ui', dict(relay, channel='ui'))
        self.assertEqual(answer['state'], 'applied')
        self.assertEqual(self.account(self.ids['account'])['default'], stored['new_entry'])
        self.assertEqual(self.body()['proposals'][stored['id']]['decided']['channel'], 'ui')

    def test_only_the_owners_ui_reads_a_proposals_binding(self):
        result = self.propose('orca_agent')
        stored = self.body()['proposals'][result['proposal']['id']]
        self.assertEqual(stored['channels'], ['telegram', 'ui'])
        request = {'operation': 'pm.proposal', 'alias': PROD, 'proposal': stored['id']}
        view = self.call('owner_ui', request)
        self.assertEqual(view['binding'], {'account': stored['account'], 'old_entry': stored['old_entry'],
                                           'new_entry': stored['new_entry'], 'nonce': stored['nonce']})
        for principal in ('owner', 'controller', 'hermes', 'admin_agent', 'orca_agent', 'coding_worker'):
            with self.subTest(principal=principal):
                answer = self.call(principal, request)
                self.assertNotIn('binding', answer)
                self.assertNotIn(stored['nonce'], json.dumps(answer))
        tree = self.call('owner_ui', {'operation': 'pm.tree', 'alias': PROD})
        self.assertNotIn(stored['nonce'], json.dumps(tree))

    def test_the_owners_ui_reads_a_cards_two_values_in_one_snapshot(self):
        """PR B review B7: an add_default proposal's new password is held in the proposal, not the history, so the
        card reads both values through pm.proposal (owner_ui only, audited as a read), never through pm.get."""
        self.relay_answer = {'ok': False, 'sent': False, 'error': 'too_long'}
        result = self.propose('orca_agent', 'add_default', value_b64=api.to_b64(PW3))
        self.assertEqual(result['proposal']['channels'], ['ui'], 'the card is its only channel')
        request = {'operation': 'pm.proposal', 'alias': PROD, 'proposal': result['proposal']['id'], 'values': True}
        view = self.call('owner_ui', request)
        self.assertEqual((api.from_b64(view['old_b64']), api.from_b64(view['new_b64'])), (PW1, PW3))
        reads = [e for e in self.audit() if e['op'] == 'pm.proposal']
        self.assertEqual([(e['principal'], e.get('action'), e['outcome']) for e in reads], [('owner_ui', 'values', 'ok')])
        for principal in ('owner', 'controller', 'hermes', 'admin_agent', 'orca_agent', 'coding_worker'):
            with self.subTest(principal=principal):
                self.refused(principal, request, 'refused')
        self.refused('owner_ui', dict(request, values=1), 'refused')
        plain = self.call('owner_ui', {k: v for k, v in request.items() if k != 'values'})
        self.assertNotIn('new_b64', plain)
        self.confirm(result, 'decline', principal='owner_ui',
                     binding={'nonce': self.body()['proposals'][result['proposal']['id']]['nonce']})
        self.assertNotIn('new_b64', self.call('owner_ui', request), 'a decided proposal carries no value')

    def test_status_counts_pending_proposals_per_partition(self):
        self.propose('orca_agent')
        status = self.call('owner_ui', {'operation': 'pm.status'})
        self.assertEqual(status['proposals_pending_by_partition'], {'prod': 1, 'dev': 0})
        self.assertEqual(status['proposals_pending'], 1)

    def proposal_accounts(self, count):
        """Existing owner accounts in both partitions; every proposal below holds a new password outside history."""
        rows = []
        for n in range(count):
            partition = pms.PARTITIONS[n % 2]
            account = new_account('/web/pending-test/user%d/' % n, username='user%d' % n, partition=partition)
            self.seed(account, partition=partition)
            rows.append((PROD if partition == 'prod' else DEV, account))
        return rows

    @staticmethod
    def proposal_request(alias, account):
        return {'operation': 'pm.propose', 'alias': alias, 'account': account['id'], 'kind': 'add_default',
                'value_b64': api.to_b64(PW3)}

    def test_ten_pending_proposals_span_partitions_and_all_delivery_channels(self):
        rows = self.proposal_accounts(11)
        deliveries = [({'ok': True, 'message_id': 77}, ['telegram', 'ui']),
                      (OSError(111, 'synthetic relay down'), ['ui']),
                      ({'ok': False, 'sent': False, 'error': 'too_long'}, ['ui'])]
        for delivery, channels in deliveries:
            with self.subTest(channels=channels, delivery=str(delivery)):
                self.relay_answer = delivery
                for n, (alias, account) in enumerate(rows[:10]):
                    answer = self.call(AGENTS[n % len(AGENTS)], self.proposal_request(alias, account))
                    self.assertEqual(answer['proposal']['channels'], channels)
                status = self.call('owner_ui', {'operation': 'pm.status'})
                self.assertEqual(status['proposals_pending_by_partition'], {'prod': 5, 'dev': 5})
                before = (self.base / 'pm' / pms.STORE).read_bytes()
                relayed = len(self.relay)
                alias, account = rows[10]
                self.refused('hermes', self.proposal_request(alias, account), 'proposal_limit')
                self.assertEqual((self.base / 'pm' / pms.STORE).read_bytes(), before,
                                 'excess admission cannot change the store, its generation or any proposal')
                self.assertEqual(len(self.relay), relayed, 'refuse before contacting the relay')
                for proposal in self.body()['proposals'].values():
                    if proposal['state'] == 'pending':
                        alias = PROD if proposal['partition'] == 'prod' else DEV
                        binding = {key: proposal[key] for key in api.BINDING_FIELDS}
                        self.call('owner_ui', {'operation': 'pm.confirm', 'alias': alias, 'proposal': proposal['id'],
                                               'decision': 'decline', 'channel': 'ui', 'binding': binding})
                for alias, account in rows:
                    self.assertEqual(self.account(account['id'], s.PM_ALIASES[alias]), account,
                                     'no admission, fallback or decline changes a Default or history')

    def test_expired_pending_proposals_free_the_cap_without_erasing_their_records(self):
        rows = self.proposal_accounts(11)
        self.relay_answer = OSError(111, 'synthetic relay down')
        for alias, account in rows[:10]:
            self.call('orca_agent', self.proposal_request(alias, account))
        old = self.body()['proposals']
        self.now[0] += api.PROPOSAL_EXPIRY_S
        self.assertTrue(all(p['state'] == 'pending' for p in self.body()['proposals'].values()), 'unswept')
        alias, account = rows[10]
        answer = self.call('hermes', self.proposal_request(alias, account))
        self.assertEqual(answer['proposal']['state'], 'pending')
        stored = self.body()['proposals']
        self.assertEqual(len(stored), 11)
        for pid in old:
            self.assertEqual(stored[pid]['state'], 'expired')
            self.assertNotIn('value', stored[pid])
        for alias, account in rows:
            self.assertEqual(self.account(account['id'], s.PM_ALIASES[alias]), account)

    def test_legacy_oversized_pending_queues_stay_readable_and_decidable(self):
        rows = self.proposal_accounts(31)
        alias, account = rows[0]
        answer = self.call('orca_agent', self.proposal_request(alias, account))
        template = self.body()['proposals'][answer['proposal']['id']]
        with self.store().writing() as tx:
            tx.body['proposals'] = {}
            for alias, account in rows[:30]:
                proposal = dict(template, id=pms.new_proposal_id(), account=account['id'],
                                old_entry=account['default'], partition=s.PM_ALIASES[alias])
                tx.body['proposals'][proposal['id']] = proposal
            tx.commit()
        before = (self.base / 'pm' / pms.STORE).read_bytes()
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.status'})['proposals_pending'], 30)
        for alias in (PROD, DEV):
            self.assertEqual(len(self.call('owner_ui', {'operation': 'pm.tree', 'alias': alias})['proposals']), 15)
        alias, account = rows[-1]
        self.refused('orca_agent', self.proposal_request(alias, account), 'proposal_limit')
        self.assertEqual((self.base / 'pm' / pms.STORE).read_bytes(), before)
        for proposal in self.body()['proposals'].values():
            alias = PROD if proposal['partition'] == 'prod' else DEV
            self.call('owner_ui', {'operation': 'pm.confirm', 'alias': alias, 'proposal': proposal['id'],
                                   'decision': 'decline', 'channel': 'ui',
                                   'binding': {key: proposal[key] for key in api.BINDING_FIELDS}})
        self.assertEqual(len(self.body()['proposals']), 30, 'decisions preserve all proposal records')
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.status'})['proposals_pending'], 0)
        self.assertEqual(self.call('hermes', self.proposal_request(*rows[-1]))['proposal']['state'], 'pending')

    def test_relay_rate_limit_refuses_without_a_ui_fallback_even_during_delivery(self):
        before = self.account(self.ids['account'])
        self.confirm(self.propose('hermes'), 'decline')
        alias, other = self.proposal_accounts(2)[1]
        self.call('hermes', self.proposal_request(alias, other))
        retained = self.body()['proposals']
        attempts = []

        def limited(request, fds):
            self.fake_relay(request, fds)
            attempts.append(request['request_id'])
            # A concurrently read UI card must not make a proposal confirmable before the relay's refusal arrives.
            proposal = self.body()['proposals'][request['request_id']]
            self.assertNotIn('ui', proposal['channels'])
            self.refused('owner_ui', {'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal['id'],
                                      'decision': 'confirm', 'channel': 'ui',
                                      'binding': {key: proposal[key] for key in api.BINDING_FIELDS}}, 'refused')
            return {'ok': False, 'sent': False, 'error': 'rate_limited'}

        with patch.object(pm, 'relay_control', side_effect=limited):
            for n in range(50):
                self.refused(AGENTS[n % len(AGENTS)], self.proposal_request(PROD, before), 'rate_limited')
                self.assertTrue(self.body()['proposals'] == retained,
                                'no refused record or value accumulates; unrelated pending and history survive')
        self.assertTrue(self.account(self.ids['account']) == before, 'Default and history are unchanged')
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.tree', 'alias': PROD})['proposals'], [])
        self.refused('owner_ui', {'operation': 'pm.proposal', 'alias': PROD, 'proposal': attempts[-1],
                                  'values': True}, 'absent')
        refusals = [e for e in self.audit() if e['op'] == 'pm.propose' and e['outcome'] == 'rate_limited']
        self.assertEqual([e['proposal'] for e in refusals], attempts,
                         'each refusal keeps its nonsecret diagnosis and proposal id')
        self.assertEqual(len(attempts), 50)
        result = self.propose('hermes', 'add_default', value_b64=api.to_b64(PW3))
        self.assertEqual((result['proposal']['state'], result['proposal']['channels']),
                         ('pending', ['telegram', 'ui']), 'legitimate proposal still succeeds')
        self.assertEqual(len(self.body()['proposals']), len(retained) + 1)
        self.assertTrue(self.account(self.ids['account']) == before, 'a successful proposal still changes no history')
        assert_clean(self, self.state_files(), 'the refusal audit and other non-store state')

    def test_a_never_delivered_proposal_expiring_during_the_relay_refusal_leaves_only_audit_diagnosis(self):
        before = self.account(self.ids['account'])
        attempted = []

        def limited(request, fds):
            attempted.append(request['request_id'])
            self.now[0] += api.PROPOSAL_EXPIRY_S
            return {'ok': False, 'sent': False, 'error': 'rate_limited'}

        with patch.object(pm, 'relay_control', side_effect=limited):
            self.refused('orca_agent', self.proposal_request(PROD, before), 'rate_limited')
        self.assertEqual(self.body()['proposals'], {})
        self.assertTrue(self.account(self.ids['account']) == before)
        events = [e for e in self.audit() if e.get('proposal') == attempted[0]]
        self.assertEqual([e['outcome'] for e in events], ['proposal_expired', 'rate_limited'])

    def test_a_failed_delivery_state_write_stays_fail_closed_without_resending_the_request(self):
        """S2 remains an availability limitation: a lost write cannot safely infer delivery from elapsed time."""
        writing = pms.Store.writing
        for verdict in ({'ok': True, 'message_id': 77}, OSError(111, 'synthetic relay down'),
                        {'ok': False, 'error': 'rate_limited', 'sent': False}):
            with self.subTest(verdict=str(verdict)):
                writes = []

                @contextlib.contextmanager
                def busy_second(store, *args, **kwargs):
                    writes.append(True)
                    if len(writes) == 2:
                        raise s.Coded('busy')
                    with writing(store, *args, **kwargs) as tx:
                        yield tx

                self.relay_answer = verdict
                before, sent = self.account(self.ids['account']), len(self.relay)
                with patch.object(pms.Store, 'writing', busy_second):
                    self.refused('orca_agent', self.proposal_request(PROD, before), 'busy')
                self.assertEqual(len(self.relay), sent + 1, 'the relay request is sent once')
                pending = [p for p in self.body()['proposals'].values() if p['state'] == 'pending']
                self.assertEqual(len(pending), 1)
                proposal = pending[0]
                self.assertEqual((proposal['channels'], proposal['telegram']), (['telegram'], None))
                self.refused('owner_ui', {'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal['id'],
                                          'decision': 'confirm', 'channel': 'ui',
                                          'binding': {key: proposal[key] for key in api.BINDING_FIELDS}}, 'refused')
                self.assertTrue(self.account(self.ids['account']) == before, 'no storage failure changes history')
                self.now[0] += api.PROPOSAL_EXPIRY_S

    def test_unswept_expiry_returns_neither_values_nor_a_confirmation_binding(self):
        answer = self.propose('orca_agent', 'add_default', value_b64=api.to_b64(PW3))
        pid = answer['proposal']['id']
        request = {'operation': 'pm.proposal', 'alias': PROD, 'proposal': pid, 'values': True}
        pending = self.call('owner_ui', request)
        self.assertEqual((api.from_b64(pending['old_b64']), api.from_b64(pending['new_b64'])), (PW1, PW3))
        self.assertIn('binding', pending)
        self.now[0] += api.PROPOSAL_EXPIRY_S
        raw = (self.base / 'pm' / pms.STORE).read_bytes()
        self.assertEqual(self.body()['proposals'][pid]['state'], 'pending', 'nothing has swept expiry')
        for values in (True, None):
            view = self.call('owner_ui', request if values else {k: v for k, v in request.items() if k != 'values'})
            self.assertEqual(view['state'], 'expired')
            self.assertFalse({'binding', 'old_b64', 'new_b64'} & set(view))
        self.assertEqual((self.base / 'pm' / pms.STORE).read_bytes(), raw, 'metadata reads never rewrite recovery state')
        reads = [e for e in self.audit() if e['op'] == 'pm.proposal' and e.get('action') == 'values']
        self.assertEqual(len(reads), 1, 'only the authorized pending read used values')

    def test_a_confirmed_change_of_a_marked_account_syncs_after_the_answer(self):
        self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': EXAMPLE, 'action': 'on'})
        self.sync.calls.clear()
        result = self.propose('orca_agent')
        answer = self.confirm(result)
        self.assertEqual(answer['sync'], 'pending')
        self.assertEqual(self.sync.calls, [], 'nothing synced before the answer')
        self.assertEqual(self.account(self.ids['account'])['sync']['state'], 'pending')
        self.run_deferred()
        self.assertEqual([(c['target'], c['default']) for c in self.sync.calls], [('present', self.ids['other'])])
        account = self.account(self.ids['account'])
        self.assertEqual((account['sync']['state'], account['sync']['last']['outcome']), ('synced', 'updated'))
        self.assertEqual(self.body()['proposals'][result['proposal']['id']]['sync']['outcome'], 'updated')
        # Unmarked between the confirmation and its follow-up: the follow-up writes nothing.
        result = self.propose('orca_agent', entry=self.ids['entry'])
        self.confirm(result)
        self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': EXAMPLE, 'action': 'off'})
        calls = len(self.sync.calls)
        self.run_deferred()
        self.assertEqual(len(self.sync.calls), calls, 'an unmarked account is never written')
        self.assertEqual(self.body()['proposals'][result['proposal']['id']]['sync']['outcome'], 'refused')
        self.assertEqual(self.account(self.ids['account'])['sync']['marked'], False)
        self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': EXAMPLE, 'action': 'on'})
        # A follow-up out of time leaves the account pending, recorded, for the next sync.
        result = self.propose('orca_agent', entry=self.ids['other'])
        self.confirm(result)
        self.run_deferred(seconds=-1)
        account = self.account(self.ids['account'])
        self.assertEqual(account['sync']['state'], 'failed')
        self.assertTrue(account['sync']['last']['pending'])

    def test_a_follow_up_syncs_audit_entry_is_its_own(self):
        # Integration (PES #149 W7): the follow-up's entry names the proposal it follows, never the confirmation's
        # channel, evidence or entries, which belong to the pm.confirm entry (an audit view would show a second
        # Telegram confirmation otherwise).
        self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': EXAMPLE, 'action': 'on'})
        result = self.propose('orca_agent')
        self.confirm(result)
        self.run_deferred()
        confirm = [e for e in self.audit() if e['op'] == 'pm.confirm'][-1]
        follow = self.audit()[-1]
        self.assertEqual((confirm['channel'], confirm['entries']), ('telegram', [self.ids['entry'], self.ids['other']]))
        self.assertEqual({k: follow[k] for k in ('principal', 'op', 'action', 'account', 'outcome', 'proposal')},
                         {'principal': 'relay', 'op': 'pm.sync', 'action': 'present', 'account': self.ids['account'],
                          'outcome': 'updated', 'proposal': result['proposal']['id']})
        self.assertEqual(set(follow) & {'channel', 'evidence', 'entries'}, set())
        # An inline sync after a write: the write's entries stay on the write's entry.
        self.write('owner', 'set_default', entry=self.ids['entry'])
        write, sync = self.audit()[-1], self.audit()[-2]
        self.assertEqual((write['op'], write['entries'], sync['op']), ('pm.write', [self.ids['entry']], 'pm.sync'))
        self.assertNotIn('entries', sync)


# ---------- sync (R6) ----------

class Sync(Fixtures):
    def setUp(self):
        super().setUp()
        self.sync = FakeSync()
        self.enterContext(patch.dict(sys.modules, {'om_pm_sync': self.sync.module()}))

    def sync_call(self, action, principal='orca_agent', account=EXAMPLE):
        return self.call(principal, {'operation': 'pm.sync', 'alias': PROD, 'account': account, 'action': action})

    def test_marking_unmarking_and_now(self):
        self.refused('orca_agent', {'operation': 'pm.sync', 'alias': PROD, 'account': EXAMPLE, 'action': 'now'},
                     'refused')
        result = self.sync_call('off')
        self.assertEqual((result['outcome'], result['marked'], self.sync.calls), ('unchanged', False, []))
        result = self.sync_call('on')
        self.assertEqual(set(result), {'account', 'path', 'outcome', 'changed', 'versions', 'history_added',
                                       'foreign_keys', 'marked', 'pending', 'at'})
        self.assertEqual((result['outcome'], result['marked'], result['pending'], result['foreign_keys']),
                         ('added', True, False, ['OTHER_KEY']))
        self.assertEqual(self.sync.calls[-1], {'target': 'present', 'remote': None, 'default': self.ids['entry'],
                                               'path': EXAMPLE, 'environment': 'prod'})
        account = self.account(self.ids['account'])
        self.assertEqual((account['sync']['marked'], account['sync']['state'], account['sync']['remote']['path']),
                         (True, 'synced', EXAMPLE))
        self.assertEqual(self.sync_call('now')['outcome'], 'updated')
        self.assertEqual(self.sync.calls[-1]['remote']['password'], {'id': 'secret-p', 'version': 2})
        # Views carry the last result in brief; pm.sync answers, proposals and the audit keep it whole.
        view = self.call('owner', {'operation': 'pm.tree', 'alias': PROD})['accounts'][0]
        last = self.account(self.ids['account'])['sync']['last']
        self.assertEqual(view['sync'], {'marked': True, 'state': 'synced', 'last': {
            'outcome': 'updated', 'at': last['at'], 'pending': False}})
        found = self.call('owner', {'operation': 'pm.search', 'alias': PROD, 'query': 'example'})['accounts'][0]
        self.assertEqual(found['sync'], view['sync'])
        result = self.sync_call('off')
        self.assertEqual((result['outcome'], result['marked']), ('removed', False))
        self.assertEqual(self.account(self.ids['account'])['sync'],
                         {'marked': False, 'state': 'unmarked', 'last': result, 'remote': None})
        self.assertEqual(self.sync.calls[-1]['target'], 'absent')
        assert_clean(self, result, 'a sync result')

    def test_a_default_or_mirrored_field_change_follows_and_others_do_not(self):
        self.sync_call('on')
        self.sync.calls.clear()
        result = self.write('owner', 'set_default', entry=self.ids['other'])
        self.assertEqual(result['sync']['outcome'], 'updated')
        result = self.write('orca_agent', 'meta', changes={'label': 'Renamed'})
        self.assertEqual(result['sync']['outcome'], 'updated')
        result = self.write('orca_agent', 'note', note_b64=api.to_b64('sntl-note other'))
        self.assertEqual(result['sync']['outcome'], 'updated')
        for action, fields in (('add_entry', {'value_b64': api.to_b64(PW3)}),
                               ('meta', {'changes': {'totp_auto': False}}),
                               ('set', {'field': 'TOTP_SEED', 'value_b64': api.to_b64('JBSWY3DPEHPK3PXP')})):
            with self.subTest(action=action):
                self.assertNotIn('sync', self.write('orca_agent', action, **fields))
        moved = self.write('hermes', 'move_account', to='/web/moved/user1/')
        self.assertEqual((moved['sync']['outcome'], self.sync.calls[-1]['path'], self.sync.calls[-1]['remote']['path']),
                         ('updated', '/web/moved/user1/', EXAMPLE))
        self.assertEqual(len(self.sync.calls), 4)

    def test_a_value_infisical_holds_joins_the_history_and_never_becomes_the_default(self):
        self.sync_call('on')
        self.sync.infisical = ['sntl-pw-edited-in-infisical']
        result = self.sync_call('now')
        account = self.account(self.ids['account'])
        entry = pms.entry_of(account, result['history_added'][0])
        self.assertEqual((entry['value'], entry['added_by']['source'], account['default']),
                         ('sntl-pw-edited-in-infisical', 'infisical', self.ids['entry']))

    def test_an_identity_sync_may_have_written_is_kept(self):
        # om_pm_sync: {id: null, version: null} means sync may have written that key; the store keeps it so the next
        # sync reconciles, and never drops the identity for being incomplete.
        self.sync_call('on')
        maybe = {'path': EXAMPLE, 'password': {'id': None, 'version': None}, 'account': {'id': 'secret-a', 'version': 1},
                 'folder_id': None}
        real = self.sync.reconcile

        def lost(*args, **kw):
            return dict(real(*args, **kw), outcome='unknown', remote=copy.deepcopy(maybe))
        with patch.object(self.sync, 'reconcile', side_effect=lost):
            sys.modules['om_pm_sync'].reconcile = self.sync.reconcile
            self.assertEqual(self.sync_call('now')['outcome'], 'unknown')
        sys.modules['om_pm_sync'].reconcile = real
        account = self.account(self.ids['account'])
        self.assertEqual((account['sync']['state'], account['sync']['remote']), ('failed', maybe))
        self.sync_call('now')
        self.assertEqual(self.sync.calls[-1]['remote'], maybe)

    def test_values_infisical_holds_are_kept_all_or_none(self):
        self.sync_call('on')
        with self.store().writing() as tx:
            account = tx.partition('prod')['accounts'][self.ids['account']]
            for n in range(api.MAX_HISTORY - 3):
                pms.add_entry(account, 'filler-' + str(n), source='import', principal='owner', now=NOW)
            tx.commit()
        before = self.account(self.ids['account'])
        self.sync.infisical = ['sntl-pw-remote-1', 'sntl-pw-remote-2']
        self.assertEqual(self.sync_call('now')['outcome'], 'refused')
        after = self.account(self.ids['account'])
        self.assertEqual((after['history'], after['revision']), (before['history'], before['revision']))
        self.assertEqual(after['sync']['state'], 'failed')

    def test_a_failure_leaves_the_account_marked_and_pending(self):
        self.sync_call('on')
        for raised, outcome in ((None, 'unavailable'), (s.VaultStatus(429), 'rate_limited'),
                                (s.Coded('unknown_outcome'), 'unknown'), (s.Refusal('Vault unreachable'), 'unavailable'),
                                (s.Coded('conflict'), 'conflict'), (s.VaultStatus(403), 'refused'),
                                (KeyError('an engine fault'), 'unknown')):
            with self.subTest(outcome=outcome):
                self.sync.outcome, self.sync.raises = ('unavailable' if raised is None else None), raised
                result = self.sync_call('now')
                self.assertEqual((result['outcome'], result['marked'], result['pending']), (outcome, True, True))
                self.assertEqual(self.account(self.ids['account'])['sync']['state'], 'failed')
        self.sync.outcome = self.sync.raises = None
        with patch.object(self, 'client', side_effect=s.Refusal('Vault unreachable; nothing was sent.')):
            self.assertEqual(self.sync_call('now')['outcome'], 'unavailable')
        # A local write still succeeds while Infisical is unreachable; only its sync reports it.
        self.sync.raises = s.Refusal('Vault unreachable')
        result = self.write('owner', 'set_default', entry=self.ids['other'])
        self.assertEqual((result['changed'], result['sync']['outcome']), (True, 'unavailable'))
        self.assertEqual(self.account(self.ids['account'])['default'], self.ids['other'])

    def test_removing_a_synced_account_unsyncs_it_first(self):
        self.sync_call('on')
        self.sync.raises = s.VaultStatus(429)
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_account',
                                    'account': EXAMPLE}, 'rate_limited')
        self.assertIsNotNone(self.account(self.ids['account']), 'the account stays')
        self.sync.raises = s.Coded('unknown_outcome')
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_account',
                                    'account': EXAMPLE}, 'unknown_outcome')
        self.sync.raises = None
        result = self.write('orca_agent', 'remove_account')
        self.assertEqual((result['sync']['outcome'], self.sync.calls[-1]['target']), ('removed', 'absent'))
        removed = self.body()['partitions']['prod']['removed'][-1]
        self.assertEqual((removed['kind'], removed['account']['sync']['marked']), ('account', False))

    def test_an_unmarked_account_is_never_written(self):
        for action, fields in (('set_default', {'entry': self.ids['other']}), ('meta', {'changes': {'label': 'x'}}),
                               ('move_account', {'to': '/web/elsewhere/user1/'}), ('remove_account', {})):
            self.write('owner', action, account=self.ids['account'], **fields)
        self.assertEqual(self.sync.calls, [])


# ---------- import (R3): the broker's side ----------

class Import(Fixtures):
    CSV = 'name,url,username,password\nExample,https://example.test,user1,x\n'

    def setUp(self):
        super().setUp()
        self.csv = sys.modules['om_pm_csv']

    def request(self, mode='preview', data=CSV, **extra):
        return {'operation': 'pm.import', 'alias': PROD, 'mode': mode, 'csv_b64': api.to_b64(data), **extra}

    def plan_with(self, creates=(), updates=(), counts=None):
        def plan(parsed, accounts, **kw):
            return {'counts': counts or {'records': 2, 'accounts_new': len(creates), 'entries_new': 1},
                    'refused': [{'row': 3, 'reason': 'bad_quoting'}], 'creates': copy.deepcopy(list(creates)),
                    'updates': copy.deepcopy(list(updates))}
        self.csv.next = plan

    def test_preview_counts_without_changing_anything(self):
        before = self.store().load()
        self.plan_with([new_account('/web/new/user2/', passwords=(PW3,))])
        result = self.call('orca_agent', self.request())
        digest = hashlib.sha256(self.CSV.encode()).hexdigest()
        self.assertEqual(result, {'mode': 'preview', 'csv_sha256': digest, 'reading': 'header',
                                  'counts': {'records': 2, 'accounts_new': 1, 'entries_new': 1},
                                  'refused': [{'row': 3, 'reason': 'bad_quoting'}], 'values_emitted': False})
        self.assertEqual(self.store().load(), before)
        call = self.csv.plans[-1]
        self.assertEqual((call['partition'], call['principal'], call['now']), ('prod', 'orca_agent', pms.iso(NOW)))
        self.assertRegex(call['new_id'](), pms.UUID4)
        self.assertRegex(call['new_entry_id'](), pms.ENTRY_ID)
        entry = [e for e in self.audit() if e['op'] == 'pm.import'][-1]
        self.assertEqual((entry['action'], entry['counts']), ('preview', {'records': 2, 'accounts_new': 1,
                                                                          'entries_new': 1}))

    def test_apply_needs_the_previewed_file_and_is_all_or_nothing(self):
        digest = hashlib.sha256(self.CSV.encode()).hexdigest()
        self.refused('owner', self.request('apply'), 'refused')
        self.refused('owner', self.request('apply', preview_sha256='0' * 64), 'refused')
        self.refused('owner', self.request('preview', preview_sha256=digest), 'refused')
        created = new_account('/web/new/user2/', passwords=(PW3, 'sntl-pw4'))
        created['default_confirmed'] = False
        added = pms.new_entry('sntl-pw5 imported', source='import', principal='owner', now=NOW)
        self.plan_with([created], [{'account': self.ids['account'], 'add_entries': [added],
                                    'append_note': 'sntl-note appended', 'default': None,
                                    'default_confirmed': None}])
        generation = self.generation()
        result = self.call('owner', self.request('apply', preview_sha256=digest))
        self.assertEqual((result['applied'], result['changed'], result['generation']), (True, True, generation + 1))
        body = self.body()['partitions']['prod']['accounts']
        self.assertEqual(body[created['id']]['default_confirmed'], False)
        self.assertEqual([e['value'] for e in body[created['id']]['history']], [PW3, 'sntl-pw4'])
        account = body[self.ids['account']]
        self.assertEqual((account['history'][-1]['value'], account['default'], account['note']),
                         ('sntl-pw5 imported', self.ids['entry'], NOTE + '\n\nsntl-note appended'))
        # The same file again: the plan finds nothing new and nothing is written.
        self.plan_with()
        result = self.call('owner', self.request('apply', preview_sha256=digest))
        self.assertEqual((result['changed'], self.generation()), (False, generation + 1))
        # Any inconsistency refuses the whole import.
        bad = copy.deepcopy(created)
        bad.update(id=str(uuid.uuid4()), path='/web/bad/user2/', origins=['http://public.example.test'])
        fine = new_account('/web/fine/user3/', passwords=('sntl-pw6',))
        for creates, updates, code in (([fine, bad], [], 'malformed'),
                                       ([fine], [{'account': str(uuid.uuid4()), 'add_entries': []}], 'conflict'),
                                       ([fine], [{'account': self.ids['account'], 'add_entries': [
                                           pms.new_entry(PW1, source='import', principal='owner', now=NOW)]}],
                                        'conflict'),
                                       ([fine, dict(copy.deepcopy(fine), id=str(uuid.uuid4()))], [], 'conflict'),
                                       ([], [{'account': self.ids['account'], 'add_entries': [],
                                              'default': self.ids['entry'], 'default_confirmed': True}], 'conflict')):
            with self.subTest(code=code):
                self.plan_with(creates, updates)
                before = self.store().load()
                self.refused('owner', self.request('apply', preview_sha256=digest), code)
                self.assertEqual(self.store().load(), before)

    def test_a_plan_that_changes_the_stores_accounts_is_refused(self):
        def plan(parsed, accounts, **kw):
            next(iter(accounts.values()))['label'] = 'Changed by the plan'
            return {'counts': {}, 'refused': [], 'creates': [], 'updates': []}
        self.csv.next = plan
        before = self.store().load()
        digest = hashlib.sha256(self.CSV.encode()).hexdigest()
        self.refused('owner', self.request('apply', preview_sha256=digest), 'refused')
        self.assertEqual(self.store().load(), before)

    def test_an_update_may_give_an_account_without_passwords_its_first_default(self):
        empty = self.write('owner', 'add_account', '/web/empty/user1/', record={'label': 'Empty'})
        entries = [pms.new_entry(v, source='import', principal='owner', now=NOW) for v in (PW2, PW3)]
        self.plan_with([], [{'account': empty['account_id'], 'add_entries': entries, 'default': entries[0]['id'],
                             'default_confirmed': False}])
        digest = hashlib.sha256(self.CSV.encode()).hexdigest()
        self.call('hermes', self.request('apply', preview_sha256=digest))
        account = self.account(empty['account_id'])
        self.assertEqual((account['default'], account['default_confirmed']), (entries[0]['id'], False))

    def test_whole_file_refusals_and_limits(self):
        for code in ('too_large', 'not_utf8', 'no_valid_row'):
            with self.subTest(code=code):
                def parse(data, code=code):
                    raise self.csv.ImportRefused(code)
                with patch.object(self.csv, 'parse', side_effect=parse):
                    self.refused('owner', self.request(), code)    # each word is a om_pm_api code
        big = base64.b64encode(b'x' * (api.MAX_CSV + 1)).decode()
        with patch.object(self.csv, 'parse', side_effect=AssertionError('parsed')):
            self.refused('owner', {'operation': 'pm.import', 'alias': PROD, 'mode': 'preview', 'csv_b64': big},
                         'too_large')
            with patch.object(api, 'MAX_CSV', 10):
                self.refused('owner', self.request(data='x' * 11), 'too_large')
            self.refused('owner', {'operation': 'pm.import', 'alias': PROD, 'mode': 'preview', 'csv_b64': 'eA'},
                         'refused')
        with patch.dict(sys.modules, {'om_pm_csv': None}):
            self.refused('owner', self.request(), 'unavailable')


# ---------- removal, restore and the 30-day purge (R4) ----------

class Removed(Fixtures):
    def test_an_agents_removal_is_restored_exactly_by_the_owner_and_by_another_agent(self):
        self.write('orca_agent', 'remove_entry', entry=self.ids['other'])
        items = self.call('hermes', {'operation': 'pm.removed', 'alias': PROD})['items']
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual((item['kind'], item['account'], item['entry']['id'], item['entry']['was_default'],
                          item['removed_by']),
                         ('entry', {'id': self.ids['account'], 'path': EXAMPLE, 'label': 'Example', 'username': 'user1'},
                          self.ids['other'], False, {'principal': 'orca_agent'}))
        self.assertEqual(pms.epoch(item['purge_after']) - pms.epoch(item['removed_at']), 30 * 86400)
        assert_clean(self, items, 'pm.removed')
        result = self.write('owner', 'restore', self.ids['account'], item=item['item'])
        self.assertEqual((result['kind'], result['entry']), ('entry', self.ids['other']))
        account = self.account(self.ids['account'])
        self.assertEqual(([e['value'] for e in account['history']], account['default']), ([PW1, PW2],
                                                                                         self.ids['entry']))
        # A whole account, removed by one agent and restored by another, with its own Default and id.
        self.write('coding_worker', 'remove_account')
        self.assertIsNone(self.account(self.ids['account']))
        item = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items'][0]
        self.write('hermes', 'restore', EXAMPLE, item=item['item'])
        account = self.account(self.ids['account'])
        self.assertEqual((account['path'], account['default'], [e['value'] for e in account['history']], account['note']),
                         (EXAMPLE, self.ids['entry'], [PW1, PW2], NOTE))
        self.assertEqual(self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items'], [])
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'restore', 'account': EXAMPLE,
                               'item': item['item']}, 'absent')

    def test_restoring_onto_a_taken_path_or_the_wrong_account_is_refused(self):
        self.write('owner', 'remove_account')
        item = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items'][0]
        taken = self.write('owner', 'add_account', EXAMPLE, record={'label': 'Newcomer'})
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'restore',
                               'account': self.ids['account'], 'item': item['item']}, 'exists')
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'restore',
                               'account': taken['account_id'], 'item': item['item']}, 'absent')
        self.write('owner', 'move_account', taken['account_id'], to='/web/newcomer/user1/')
        self.write('owner', 'restore', self.ids['account'], item=item['item'])

    def test_an_entry_restored_into_an_account_without_passwords_is_a_provisional_default(self):
        self.write('owner', 'remove_field', field='PASSWORD', successor=self.ids['other'])
        self.write('owner', 'remove_field', field='PASSWORD')
        items = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items']
        self.write('orca_agent', 'restore', item=next(i['item'] for i in items if i['entry']['id'] == self.ids['entry']))
        account = self.account(self.ids['account'])
        self.assertEqual((account['default'], account['default_confirmed']), (self.ids['entry'], False))
        self.write('orca_agent', 'restore', item=next(i['item'] for i in items if i['entry']['id'] == self.ids['other']))
        account = self.account(self.ids['account'])
        self.assertEqual((account['default'], [e['id'] for e in account['history']]),
                         (self.ids['entry'], [self.ids['entry'], self.ids['other']]))
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'set_default',
                                    'account': EXAMPLE, 'entry': self.ids['entry']}, 'confirmation_required')

    def test_removed_items_are_purged_at_the_first_write_after_thirty_days(self):
        self.write('orca_agent', 'remove_entry', entry=self.ids['other'])
        self.now[0] += 30 * 86400 - 1
        self.write('owner', 'note', note_b64=None)
        self.assertEqual(len(self.body()['partitions']['prod']['removed']), 1, 'kept for thirty days')
        self.now[0] += 2
        self.assertEqual(len(self.body()['partitions']['prod']['removed']), 1, 'reads purge nothing')
        self.write('owner', 'meta', changes={'label': 'Later'})
        self.assertEqual(self.body()['partitions']['prod']['removed'], [])
        self.assertNotIn(PW2.encode(), (self.base / 'pm' / 'store.json').read_bytes())


# ---------- search, notes and the other views (R5) ----------

class Views(Fixtures):
    def test_search_covers_notes_without_returning_them(self):
        other = new_account('/work/gitlab/someone/', label='GitLab', username='someone@example.test',
                            origins=('http://192.168.99.2:8080',), passwords=(PW3,), site='http://192.168.99.2:8080/')
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][other['id']] = other
            tx.commit()
        cases = {'STRASSE': {self.ids['account']: ['note']},          # casefold: ß matches SS
                 'Example': {self.ids['account']: ['label', 'service', 'site', 'origins', 'path'],
                             other['id']: ['username']},
                 'gitlab': {other['id']: ['label', 'service', 'path']},
                 '192.168.99.2': {other['id']: ['site', 'origins']},
                 '@EXAMPLE.TEST': {other['id']: ['username']},
                 '/work/': {other['id']: ['path']},
                 'sntl-pw1': {}}                                         # passwords are never searched
        for query, matched in cases.items():
            with self.subTest(query=query):
                result = self.call('coding_worker', {'operation': 'pm.search', 'alias': PROD, 'query': query})
                self.assertEqual(result['matched'], matched)
                self.assertEqual([a['id'] for a in result['accounts']], list(matched))
                assert_clean(self, result, 'pm.search')
        note = self.call('owner', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'NOTE'})['value']
        self.assertEqual(note, NOTE)

    def test_a_note_written_by_an_agent_round_trips_exactly(self):
        for note in ('', ' edge \r\n spaces \t', '‮RTL \U0001F600 sntl-note x', 'n' * api.MAX_NOTE):
            with self.subTest(note=repr(note[:12])):
                self.write('orca_agent', 'note', note_b64=api.to_b64(note) if note else None)
                account = self.account(self.ids['account'])
                self.assertEqual(account['note'], note)
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'note', 'account': EXAMPLE,
                                    'note_b64': api.to_b64('n' * (api.MAX_NOTE + 1))}, 'refused')
        # The 4.4 private UI sends the note with the account's other fields.
        self.write('owner_ui', 'meta', changes={'note': NOTE, 'label': 'With note'})
        self.assertEqual(self.account(self.ids['account'])['note'], NOTE)
        self.write('owner_ui', 'meta', changes={'note': None})
        self.assertEqual(self.account(self.ids['account'])['note'], '')

    def test_the_tree_holds_the_contracts_view_and_the_4_4_fields(self):
        tree = self.call('controller', {'operation': 'pm.tree', 'alias': PROD})
        self.assertEqual(set(tree), {'source', 'fetched_at', 'complete', 'partial_reasons', 'adoption', 'accounts',
                                     'proposals', 'removed_count', 'backup', 'unresolved_writes', 'base',
                                     'foreign_keys', 'foreign_folders'})
        self.assertEqual((tree['source']['store'], tree['source']['partition'], tree['source']['alias'],
                          tree['source']['generation'], tree['complete'], tree['base']),
                         ('local', 'prod', PROD, 1, True, 'present'))
        view = tree['accounts'][0]
        self.assertEqual(set(view), {'id', 'path', 'label', 'service', 'username', 'site', 'origins', 'login_url', 'auth',
                                     'idp_account', 'totp', 'has_note', 'history', 'default', 'default_confirmed',
                                     'sync', 'cert_exceptions', 'last_use', 'revision', 'created_at', 'updated_at',
                                     'names', 'short_unique', 'status', 'record', 'versions', 'has_password',
                                     'has_totp'})
        self.assertEqual((view['totp'], view['has_note'], view['names'], view['short_unique'], view['status']),
                         ({'has_seed': True, 'auto': True}, True, ['EXAMPLE_TEST_USER1', 'WEB_EXAMPLE_TEST_USER1'],
                          True, 'ok'))
        self.assertEqual([(h['id'], h['default'], h['source']) for h in view['history']],
                         [(self.ids['entry'], True, 'import'), (self.ids['other'], False, 'import')])
        self.assertEqual(view['record'], {'schema_version': 1, 'id': self.ids['account'], 'label': 'Example',
                                          'service': 'example-test', 'username': 'user1',
                                          'origins': ['https://example.test'], 'auth': 'password', 'totp_auto': True})
        self.assertEqual(view['versions'], {'ACCOUNT': 1, 'PASSWORD': 1, 'TOTP_SEED': 1})
        self.assertEqual((view['has_password'], view['has_totp']), (True, True))
        assert_clean(self, tree, 'pm.tree')
        # An incomplete adoption shows, and blocks nothing.
        with self.store().writing() as tx:
            tx.partition('prod')['adoption'].update(state='incomplete', failed=[{'path': '/web/x/y/',
                                                                                 'reason': 'rate_limited'}])
            tx.commit()
        tree = self.call('owner', {'operation': 'pm.tree', 'alias': PROD})
        self.assertEqual((tree['complete'], tree['partial_reasons']), (False, [{'reason': 'adoption_incomplete'}]))
        self.assertEqual(tree['adoption']['failed'], [{'path': '/web/x/y/', 'reason': 'rate_limited'}])
        self.write('hermes', 'meta', changes={'label': 'Still writable'})

    def test_accounts_status_resolve_and_audit(self):
        accounts = self.call('controller', {'operation': 'pm.accounts', 'alias': PROD})
        self.assertEqual(accounts['accounts'], [{
            'id': self.ids['account'], 'path': EXAMPLE, 'label': 'Example', 'service': 'example-test',
            'username': 'user1', 'origins': ['https://example.test'], 'auth': 'password', 'has_password': True,
            'has_totp': True, 'idp_account': None, 'totp_auto': True, 'default': self.ids['entry'],
            'entries': [self.ids['entry'], self.ids['other']]}])
        status = self.call('orca_agent', {'operation': 'pm.status'})
        self.assertEqual(set(status), {'initialized', 'store_id', 'generation', 'partitions', 'adoption', 'backup',
                                       'proposals_pending', 'proposals_pending_by_partition', 'sync_pending', 'audit'})
        self.assertEqual((status['initialized'], status['generation'], status['partitions']['prod'],
                          status['partitions']['dev'], status['proposals_pending'], status['sync_pending']),
                         (True, 1, {'bound': True, 'alias': PROD, 'accounts': 1, 'removed': 0},
                          {'bound': True, 'alias': DEV, 'accounts': 0, 'removed': 0}, 0, 0))
        self.assertEqual(set(status['audit']), {'entries', 'oldest', 'write_failures'})
        for other in ('github-com', 'github-enterprise', 'google'):
            account = new_account('/web/' + other + '/user1/', label=other.title(), passwords=(PW3,), site='',
                                  origins=('https://' + other.replace('-', '.') + '.test',))
            with self.store().writing() as tx:
                tx.partition('prod')['accounts'][account['id']] = account
                tx.commit()
        result = self.call('hermes', {'operation': 'pm.resolve', 'alias': PROD,
                                      'names': ['github', 'GOOGLE', 'example', 'nowhere']})['resolution']
        self.assertEqual([(r['name'], r['status'], len(r['accounts'])) for r in result],
                         [('github', 'ambiguous', 2), ('GOOGLE', 'ok', 1), ('example', 'ok', 1),
                          ('nowhere', 'not_found', 0)])
        self.assertEqual(set(result[0]['accounts'][0]), {'id', 'path', 'label', 'site', 'username'})
        every = self.call('hermes', {'operation': 'pm.resolve', 'alias': PROD, 'names': ['github'], 'all': True})
        self.assertEqual(every['resolution'][0]['status'], 'ok')
        self.write('orca_agent', 'meta', changes={'label': 'One'}, label='term_synthetic_1')
        self.write('orca_agent', 'meta', changes={'label': 'Two'})
        entries = self.call('owner', {'operation': 'pm.audit', 'alias': PROD, 'account': EXAMPLE, 'limit': 2})['entries']
        self.assertEqual([(e['op'], e['action'], e.get('label')) for e in entries],
                         [('pm.write', 'meta', None), ('pm.write', 'meta', 'term_synthetic_1')])
        self.assertEqual((entries[0]['principal'], entries[0]['unit'], entries[0]['mode']),
                         ('orca_agent', 'orca-serve.service', 'ORCA TRUSTED OWNER'))


# ---------- the audit trail (R9) ----------

class Audit(Fixtures):
    def test_every_operation_is_recorded_without_values(self):
        sync = FakeSync()
        self.enterContext(patch.dict(sys.modules, {'om_pm_sync': sync.module()}))
        with patch.object(pm, '_wall', return_value=1111111111.0):
            proposal = self.propose('hermes', label='synthetic-hermes-row')
            ids = dict(self.ids, proposal=proposal['proposal']['id'], nonce=self.nonce(proposal))
            for op in api.OPERATIONS:
                for principal in sorted(api.OPERATIONS[op][2]):
                    request = dict(requests(principal, ids)[op], operation=op)
                    if op == 'pm.confirm':
                        request.update(decision='confirm', binding=dict(request['binding'], old_entry=ids['entry'],
                                                                        new_entry=ids['other']))
                    with self.subTest(op=op, principal=principal):
                        try:
                            self.call(principal, request)
                        except s.Coded:
                            pass
        recorded = {(e['op'], e['principal']) for e in self.audit()}
        quiet = pm.QUIET_OPS
        for op, (_, _, served) in api.OPERATIONS.items():
            for principal in served:
                if op not in quiet:
                    self.assertIn((op, principal), recorded)
        # A refusal of a quiet operation is recorded; its success is not.
        self.refused('orca_agent', {'operation': 'pm.tree', 'alias': PROD, 'path': '/'}, 'refused')
        self.assertIn(('pm.tree', 'orca_agent'), {(e['op'], e['principal']) for e in self.audit()})
        # R12 c (PR B) adds the certificate exceptions' host and leaf digest (and the hosts an origin change revoked):
        # nonsecret facts the brief asks the audit to name for pm.cert and the policy window.
        for entry in self.audit():
            self.assertLessEqual(set(entry), {'at', 'principal', 'mode', 'unit', 'label', 'on_behalf', 'op', 'action',
                                              'partition', 'account', 'entries', 'proposal', 'outcome', 'channel',
                                              'evidence', 'counts', 'ns', 'host', 'sha256', 'hosts'})
        # The values are where the contract puts them, and nowhere else.
        assert_clean(self, self.state_files(), 'the state folder (store.json aside)')
        value_answers = []
        for answer in self.answers:
            result = answer['result']
            if 'value' in result:
                value_answers.append(result)
                continue
            if 'notes' in result:
                self.assertEqual(set(result), {'accounts', 'matched', 'notes'}, 'only search carries private notes')
                self.assertEqual(result['notes'], {self.ids['account']: NOTE})
            assert_clean(self, {k: v for k, v in result.items() if k not in ('old_b64', 'new_b64', 'notes')}, 'an answer')
        self.assertTrue(value_answers)
        self.assertIn(b'sntl-pw1', (self.base / 'pm' / 'store.json').read_bytes(), 'the store holds the values')

    def nonce(self, result):
        return next(r['request']['nonce'] for r in self.relay if r['request']['request_id'] == result['proposal']['id'])

    def test_a_flood_of_reads_or_refusals_never_pushes_out_the_record_of_changes(self):
        """4.5.0 review F5: the audit's three streams rotate on their own, so an agent's searches, value reads and
        refused writes push out only their own kind, never the line that recorded its change."""
        with patch.object(pms, 'AUDIT_ROTATE', 5):
            self.write('orca_agent', 'meta', changes={'label': 'Changed by an agent'})
            for _ in range(30):
                self.call('orca_agent', {'operation': 'pm.search', 'alias': PROD, 'query': 'x'})
                self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD'})
                with self.assertRaises(s.Coded):
                    self.write('orca_agent', 'set_default', entry=self.ids['other'])
        entries = self.audit()
        self.assertEqual([(e['principal'], e['action']) for e in entries if e['op'] == 'pm.write' and e['outcome'] == 'ok'],
                         [('orca_agent', 'meta')], 'the change is still recorded')
        self.assertEqual({pms.audit_stream(e) for e in entries}, {'changes', 'reads', 'other'})
        self.assertLessEqual(len([e for e in entries if pms.audit_stream(e) == 'reads']), 10)
        self.assertEqual([e['ns'] for e in entries], sorted(e['ns'] for e in entries), 'read back in write order')
        folder = self.base / 'pm'
        self.assertEqual(sorted(p.name for p in folder.iterdir() if p.name.startswith('audit')),
                         ['audit-other.1.jsonl', 'audit-other.jsonl', 'audit-reads.1.jsonl', 'audit-reads.jsonl',
                          'audit.jsonl'])
        for name in ('audit-other.jsonl', 'audit-reads.jsonl'):
            self.assertEqual(stat.S_IMODE((folder / name).stat().st_mode), 0o600)
        for entry, stream in (({'op': 'pm.get', 'outcome': 'ok', 'principal': 'orca_agent'}, 'reads'),
                              ({'op': 'pm.login_result', 'outcome': 'ok', 'principal': 'controller'}, 'reads'),
                              ({'op': 'pm.get', 'outcome': 'refused', 'principal': 'orca_agent'}, 'other'),
                              ({'op': 'pm.write', 'outcome': 'ok', 'principal': 'hermes'}, 'changes'),
                              ({'op': 'pm.write', 'outcome': 'confirmation_required', 'principal': 'hermes'}, 'other'),
                              ({'op': 'pm.sync', 'outcome': 'updated', 'principal': 'relay'}, 'changes'),
                              ({'op': 'pm.sync', 'outcome': 'unchanged', 'principal': 'orca_agent'}, 'other'),
                              ({'op': 'pm.import', 'action': 'preview', 'outcome': 'ok', 'principal': 'owner'}, 'other'),
                              ({'op': 'pm.import', 'action': 'apply', 'outcome': 'ok', 'principal': 'owner'}, 'changes'),
                              ({'op': 'pm.search', 'outcome': 'ok', 'principal': 'owner'}, 'other'),
                              ({'op': 'pm.propose', 'outcome': 'proposal_expired', 'principal': None}, 'other')):
            with self.subTest(entry=entry):
                self.assertEqual(pms.audit_stream(entry), stream)

    def test_only_om_and_changes_that_took_effect_reach_the_changes_stream(self):
        """4.5.0 review F10 and D4: a refusal CE could not attribute (a non-string on_behalf) and a write that changed
        nothing go to `other`; CE's own events (an expiry) and a sync that wrote go to `changes`."""
        folder = self.base / 'pm'

        def changes():
            return [json.loads(line) for line in (folder / 'audit.jsonl').read_text().splitlines()] \
                if (folder / 'audit.jsonl').exists() else []
        before = len(changes())
        for _ in range(3):
            with self.assertRaises(s.Refusal):
                b.handle({'operation': 'pm.tree', 'alias': PROD, 'on_behalf': 0}, peer('orca_agent'), [])
        note = self.account(self.ids['account'])['note']
        unchanged = self.write('orca_agent', 'note', note_b64=api.to_b64(note))
        self.assertFalse(unchanged['changed'])
        self.assertEqual(len(changes()), before, 'nothing reached the changes stream')
        self.write('orca_agent', 'note', note_b64=api.to_b64(note + ' changed'))
        self.assertEqual(len(changes()), before + 1)
        proposal = self.propose('hermes')
        self.now[0] += api.PROPOSAL_EXPIRY_S + 1
        self.write('owner', 'meta', changes={'label': 'Expiry is recorded by this write'})
        expired = [e for e in changes() if e.get('outcome') == 'proposal_expired']
        self.assertEqual([e['proposal'] for e in expired], [proposal['proposal']['id']])

    def test_reading_the_audit_stays_small_however_full_its_streams_are(self):
        """4.5.0 review F9 and D1: pm.status counts lines without parsing them, and pm.audit keeps only the newest
        `limit` lines per stream, so neither grows with the streams (the old reader loaded all six files whole)."""
        import tracemalloc
        folder = self.base / 'pm'
        folder.mkdir(mode=0o700, exist_ok=True)
        line = {'at': '2026-10-16T00:00:00Z', 'principal': 'orca_agent', 'mode': 'x', 'op': 'pm.get', 'partition': 'prod',
                'account': self.ids['account'], 'outcome': 'ok', 'label': 'l' * 600}
        written = 0
        for current, older in pms.AUDIT_STREAMS.values():
            for name in (older, current):
                with open(folder / name, 'w') as f:
                    for n in range(5000):
                        f.write(json.dumps(dict(line, ns=written)) + '\n')
                        written += 1
                os.chmod(folder / name, 0o600)
        size = sum((folder / n).stat().st_size for pair in pms.AUDIT_STREAMS.values() for n in pair)
        self.assertGreater(size, 20 * 1024 * 1024)
        tracemalloc.start()
        try:
            summary = self.store().audit_summary()
            entries = self.store().audit_entries(limit=100, match=lambda e: e.get('partition') == 'prod')
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(summary['entries'], written)
        self.assertEqual([e['ns'] for e in entries], list(range(written - 100, written)))
        self.assertLess(peak, 4 * 1024 * 1024, 'bounded by the window, not by %d bytes of streams' % size)
        status = self.call('owner', {'operation': 'pm.status'})
        self.assertEqual(status['audit']['entries'], written)
        self.assertEqual(len(self.call('owner', {'operation': 'pm.audit', 'alias': PROD, 'limit': 7})['entries']), 7)

    def test_a_line_longer_than_om_writes_is_skipped_unread(self):
        """4.5.0 review E4: a damaged file's over-long line is skipped a bounded piece at a time, and the lines around it
        are read."""
        folder = self.base / 'pm'
        folder.mkdir(mode=0o700, exist_ok=True)
        good = {'at': '2026-10-16T00:00:00Z', 'principal': 'owner', 'op': 'pm.write', 'outcome': 'ok', 'partition': 'prod'}
        # The long line ends in what would parse as an entry if its last piece were read as a line of its own.
        tail = json.dumps(dict(good, ns=99))
        with open(folder / 'audit.jsonl', 'w') as f:
            f.write(json.dumps(dict(good, ns=1)) + '\n' + 'x' * (3 * (pms.AUDIT_LINE + 2)) + tail + '\n'
                    + json.dumps(dict(good, ns=2)) + '\n')
        os.chmod(folder / 'audit.jsonl', 0o600)
        self.assertEqual([e['ns'] for e in self.store().audit_entries()], [1, 2])
        self.assertEqual(self.store().audit_summary()['entries'], 3)

    def test_the_audit_is_bounded_and_never_blocks_an_operation(self):
        with patch.object(pms, 'AUDIT_ROTATE', 5):
            for n in range(23):
                self.write('owner', 'meta', changes={'label': 'Label ' + str(n)})
        folder = self.base / 'pm'
        self.assertEqual(sorted(p.name for p in folder.iterdir() if p.name.startswith('audit')),
                         ['audit.1.jsonl', 'audit.jsonl'])
        self.assertLessEqual(len(self.audit()), 10)
        self.assertEqual(self.audit()[-1]['outcome'], 'ok')
        self.assertEqual(stat.S_IMODE((folder / 'audit.1.jsonl').stat().st_mode), 0o600)
        # A failed audit write is counted and the operation goes on.
        os.chmod(folder / 'audit.jsonl', 0o644)
        result = self.write('owner', 'meta', changes={'label': 'Audit refused'})
        self.assertTrue(result['changed'])
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['audit']['write_failures'], 1)
        os.chmod(folder / 'audit.jsonl', 0o600)
        import fcntl
        fd = os.open(folder / 'audit.jsonl', os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            started = time.monotonic()
            self.write('owner', 'meta', changes={'label': 'Audit busy'})
            self.assertLess(time.monotonic() - started, 1.0, 'the audit never waits long')
        finally:
            os.close(fd)
        self.assertEqual(self.store().audit_failures(), 2)


# ---------- adoption (R1 migration) ----------

class StandIn(Fixtures):
    """4.5.0 review F1, the owner's choice A: an agent cannot replace an account's Default by standing another account
    in for it, by re-adding a removed one, moving one aside, editing one into its place or importing it back."""

    RECORD = {'label': 'Again', 'username': 'user1', 'site': 'https://example.test', 'origins': ['https://example.test']}

    def add(self, principal, path=EXAMPLE, record=None, value=PW3):
        return self.write(principal, 'add_account', account=path, record=record or self.RECORD,
                          **({'value_b64': api.to_b64(value)} if value is not None else {}))

    def test_removing_and_adding_again_with_a_password_is_the_owners(self):
        self.write('orca_agent', 'remove_account')
        before = (self.base / 'pm' / 'store.json').read_bytes()
        self.assertTrue(self.call('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account', 'account': EXAMPLE,
                                               'record': self.RECORD, 'value_b64': api.to_b64(PW3)})['changed'])
        self.assertNotEqual((self.base / 'pm' / 'store.json').read_bytes(), before, 'removed slot reused')
        self.assertIn('omctl secrets restore', s.MESSAGES['replaces_account'])
        # The same at another path, the same site and username; and a passwordless account given its first one.
        self.refused('hermes', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account',
                                'account': '/web/example-test/user1-b/', 'record': self.RECORD,
                                'value_b64': api.to_b64(PW3)}, 'replaces_account')
        bare = self.add('coding_worker', '/web/example-test/user1-c/', value=None)
        self.refused('coding_worker', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_entry',
                                       'account': bare['account_id'], 'value_b64': api.to_b64(PW3)}, 'replaces_account')
        self.refused('coding_worker', {'operation': 'pm.write', 'alias': PROD, 'action': 'set',
                                       'account': bare['account_id'], 'field': 'PASSWORD', 'value_b64': api.to_b64(PW3)},
                     'replaces_account')
        # The owner may; and an agent may restore the removed account itself.
        self.assertTrue(self.add('owner', '/web/example-test/user1-d/')['changed'])

    def test_a_stand_in_in_the_other_partition_is_refused_too(self):
        """4.5.0 delta review I1: a login without an account resolves across both partitions, so an agent cannot stand
        a dev-partition account in for a removed production one either; nor, since F19, under another username (the
        login resolves by origin alone); another origin stays free."""
        self.write('orca_agent', 'remove_account')
        request = {'operation': 'pm.write', 'alias': DEV, 'action': 'add_account', 'account': EXAMPLE,
                   'record': self.RECORD, 'value_b64': api.to_b64(PW3)}
        made = self.call('orca_agent', request)
        self.assertTrue(made['changed'])
        self.write('orca_agent', 'remove_account', alias=DEV, account=made['account_id'])
        made = self.call('orca_agent', dict(request, record=dict(self.RECORD, username='user9')))
        self.assertTrue(made['changed'])
        self.write('orca_agent', 'remove_account', alias=DEV, account=made['account_id'])
        other = dict(request, record=dict(self.RECORD, site='https://other.example.test',
                                          origins=['https://other.example.test']))
        self.assertTrue(self.call('orca_agent', other)['changed'])
        self.assertTrue(self.call('owner', dict(request, account='/web/example-test/user1-o/'))['changed'],
                        'the owner may')

    def test_the_rule_is_over_places_so_no_variant_or_order_gets_around_it(self):
        """4.5.0 review F18: a username differing in case, edge space or an invisible character; editing the owner's
        account out of its place first (origins, or username, then removing it); swapping two owner accounts; and
        restoring the agent's own earlier account: each is refused, since a login resolves by origin and most sites
        compare usernames loosely."""
        add = lambda username, path: {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account', 'account': path,
                                      'record': dict(self.RECORD, username=username), 'value_b64': api.to_b64(PW3)}
        self.write('orca_agent', 'remove_account')
        for n, username in enumerate(('User1', 'USER1', 'user1 ', ' user1', 'user1\u200b', '\uff55ser1')):
            with self.subTest(username=repr(username)):
                made = self.call('orca_agent', add(username, '/web/example-test/user1-v%d/' % n))
                self.assertTrue(made['changed'])
                self.write('orca_agent', 'remove_account', account=made['account_id'])
        item = next(i['item'] for i in self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items']
                    if i['account']['id'] == self.ids['account'])
        self.write('owner', 'restore', account=self.ids['account'], item=item)
        # Edited out of its place first, by origins or by username: the place stays the owner's for 30 days.
        self.write('orca_agent', 'meta', account=self.ids['account'], changes={'origins': []})
        self.refused('orca_agent', add('user1', '/web/example-test/user1-b/'), 'replaces_account')
        self.write('owner', 'meta', account=self.ids['account'], changes={'origins': ['https://example.test']})
        self.write('orca_agent', 'meta', account=self.ids['account'], changes={'username': 'tmp'})
        self.refused('orca_agent', add('user1', '/web/example-test/user1-c/'), 'replaces_account')
        # Nor may another owner account be edited into that place.
        record = {'label': 'Two', 'username': 'user2', 'site': 'https://two.example.test',
                  'origins': ['https://two.example.test']}
        two = self.write('owner', 'add_account', account='/web/two-example-test/user2/', record=record,
                         value_b64=api.to_b64(PW2))
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'meta', 'account': two['account_id'],
                                    'changes': {'username': 'user1', 'origins': ['https://example.test']}},
                     'replaces_account')
        # The owner may, and the vacated places expire with the recovery window.
        self.assertTrue(self.write('owner', 'meta', account=two['account_id'],
                                   changes={'username': 'user1', 'origins': ['https://example.test']})['changed'])
        self.assertTrue(any(v['place'] == 'o:https://example.test' and v['by'] == 'agent'
                            for v in self.body()['partitions']['prod']['vacated']))
        with self.store().writing() as tx:
            pms.maintain(tx.body, self.now[0] + api.RECOVERY_DAYS * pms.DAY + 1)
            tx.commit()
        self.assertEqual(self.body()['partitions']['prod'].get('vacated'), [])

    def test_a_login_alias_or_a_moved_path_gets_no_way_around(self):
        """4.5.0 reviews F19, F20: places left by an edit are held by origin and site alone, so a login alias (the
        owner's email) cannot take them; a moved-away path keeps its names from another account."""
        alias = lambda path, username='user1@mail.example.test': {
            'operation': 'pm.write', 'alias': PROD, 'action': 'add_account', 'account': path,
            'record': dict(self.RECORD, username=username), 'value_b64': api.to_b64(PW3)}
        # Edited away (its origins cleared): an alias at that origin is refused.
        self.write('orca_agent', 'meta', account=self.ids['account'], changes={'origins': []})
        self.refused('orca_agent', alias('/web/example-test/alias-a/'), 'replaces_account')
        self.write('owner', 'meta', account=self.ids['account'], changes={'origins': ['https://example.test']})
        # Moved aside: another account with a password at its old path is refused (F20).
        self.write('orca_agent', 'move_account', account=self.ids['account'], to='/web/example-test/user1-moved/')
        other = {'label': 'Elsewhere', 'username': 'user5', 'site': 'https://five.example.test',
                 'origins': ['https://five.example.test']}
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account', 'account': EXAMPLE,
                                    'record': other, 'value_b64': api.to_b64(PW3)}, 'replaces_account')
        self.assertTrue(self.add('owner', EXAMPLE, other)['changed'], 'the owner may')

    def test_a_cleared_or_changed_username_leaves_its_places(self):
        """4.5.0 review J1: an agent that clears or changes a live account's username cannot then give its old name
        there to an account with a password, though the account lives on at that origin."""
        self.write('orca_agent', 'remove_field', field='USERNAME')
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account',
                                    'account': '/web/example-test/again-a/', 'record': self.RECORD,
                                    'value_b64': api.to_b64(PW3)}, 'replaces_account')
        two = {'label': 'Two', 'username': 'user2', 'site': 'https://two.example.test',
               'origins': ['https://two.example.test']}
        made = self.add('owner', '/web/two-example-test/user2/', two)
        self.write('orca_agent', 'meta', account=made['account_id'], changes={'username': 'renamed'})
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account',
                                    'account': '/web/two-example-test/again/', 'record': two,
                                    'value_b64': api.to_b64(PW3)}, 'replaces_account')

    def test_accounts_name_the_holders_of_one_origin_only(self):
        """4.5.0 review F19: pm.accounts given a login's origin returns the ids of the accounts that still hold it though
        removed or edited away, and only for that origin, so the answer stays small; without one it is unchanged."""
        rows = lambda **kw: self.call('controller', dict({'operation': 'pm.accounts', 'alias': PROD}, **kw))
        two = {'label': 'Two', 'username': 'user2', 'site': 'https://two.example.test',
               'origins': ['https://two.example.test']}
        made = self.add('owner', '/web/two-example-test/user2/', two)
        self.write('orca_agent', 'remove_account')
        self.write('orca_agent', 'meta', account=made['account_id'], changes={'origins': []})
        self.assertNotIn('held', rows())
        self.assertEqual(rows(origin='https://example.test')['held'], [self.ids['account']])
        self.assertEqual(rows(origin='https://two.example.test')['held'], [made['account_id']])
        self.assertEqual(rows(origin='https://three.example.test')['held'], [])
        self.refused('controller', {'operation': 'pm.accounts', 'alias': PROD, 'origin': 7}, 'refused')
        self.refused('controller', {'operation': 'pm.accounts', 'alias': PROD, 'origin': 'h' * 301}, 'refused')

    def test_clearing_a_username_into_another_accounts_place_is_refused(self):
        """4.5.0 data review R1: clearing a username is checked for the identity it takes, as meta is: with another live
        account holding a password under an empty username at the same origin, an agent's clear is refused and
        changes nothing; the owner's is not limited."""
        self.add('owner', '/web/example-test/no-name/', dict(self.RECORD, username=''))
        before = self.body()
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_field',
                                    'account': self.ids['account'], 'field': 'USERNAME'}, 'replaces_account')
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'meta', 'account': self.ids['account'],
                                    'changes': {'username': ''}}, 'replaces_account')
        self.assertEqual(self.body(), before, 'nothing half written')
        self.write('owner', 'remove_field', field='USERNAME')

    def test_holders_count_only_inside_the_window(self):
        """4.5.0 data review R2: a read runs no maintenance, so pm.accounts applies the 30-day window itself: a removed
        account and a place left by an edit stop counting at the window's end, with no write in between."""
        two = {'label': 'Two', 'username': 'user2', 'site': 'https://two.example.test',
               'origins': ['https://two.example.test']}
        made = self.add('owner', '/web/two-example-test/user2/', two)
        self.write('orca_agent', 'remove_account')
        self.write('orca_agent', 'meta', account=made['account_id'], changes={'origins': []})
        held = lambda origin: self.call('controller', {'operation': 'pm.accounts', 'alias': PROD, 'origin': origin})['held']
        start = self.now[0]
        self.now[0] = start + api.RECOVERY_DAYS * pms.DAY - 1
        self.assertEqual((held('https://example.test'), held('https://two.example.test')),
                         ([self.ids['account']], [made['account_id']]), 'inside the window')
        self.now[0] = start + api.RECOVERY_DAYS * pms.DAY
        self.assertEqual((held('https://example.test'), held('https://two.example.test')), ([], []), 'at its end')

    def test_vacated_records_are_checked_by_meaning(self):
        """4.5.0 data review R3: a vacated record's time must be a real instant and its place an origin the partition
        allows, a canonical path or site text within its limit, so maintenance never meets one it cannot read."""
        part = self.body()['partitions']['prod']
        good = {'place': 'o:https://example.test', 'account': self.ids['account'], 'at': '2026-02-28T00:00:00Z', 'by': 'agent'}
        pms.validate_partition(dict(part, vacated=[good]), 'prod')
        for bad in ({'at': '2026-02-30T00:00:00Z'}, {'place': 'o:example.test'}, {'place': 'o:http://localhost:8080'},
                    {'place': 'p:/web/example-test/'}, {'place': 'p:/Web/x/y/'}, {'place': 's:a\x00b'}, {'place': 's:'},
                    {'place': 'x:anything'}):
            with self.subTest(bad=bad), self.assertRaises(pms.Invalid):
                pms.validate_partition(dict(part, vacated=[dict(good, **bad)]), 'prod')

    def sso(self):
        """The owner's identity provider account (a password) and an SSO account that signs in through it."""
        g = self.add('owner', '/web/idp-example-test/owner/', {
            'label': 'Provider', 'username': 'owner@mail.example.test', 'site': 'https://accounts.example.test',
            'origins': ['https://accounts.example.test']})['account_id']
        z = self.add('owner', '/web/app-example-test/user3/', {
            'label': 'App', 'username': 'user3', 'site': 'https://app.example.test', 'origins': ['https://app.example.test'],
            'auth': 'sso', 'idp_account': g}, value=None)['account_id']
        return g, z

    def test_an_agent_cannot_choose_which_password_a_login_fills(self):
        """4.5.0 security review R1: re-pointing an SSO account's provider, or switching the sign-in method of an account
        whose login fills a password, would stand another account in for it, so an agent's change is refused and
        changes nothing; a removed provider counts while it can be restored. Setting a method where the login fills
        nothing, and the owner's changes, stay free."""
        g, z = self.sso()
        mine = self.add('orca_agent', '/web/idp-example-test/agent/', {
            'label': 'Mine', 'username': 'agent@mail.example.test', 'site': 'https://accounts.example.test',
            'origins': ['https://accounts.example.test']})['account_id']
        meta = lambda account, **changes: {'operation': 'pm.write', 'alias': PROD, 'action': 'meta', 'account': account,
                                           'changes': changes}
        before = self.body()
        for account, changes in ((z, {'idp_account': mine}), (z, {'auth': 'password'}), (z, {'auth': 'passkey'}),
                                 (self.ids['account'], {'auth': 'sso', 'idp_account': mine}),
                                 (self.ids['account'], {'auth': 'other'})):
            with self.subTest(changes=changes):
                self.refused('orca_agent', meta(account, **changes), 'replaces_account')
        self.assertEqual(self.body(), before, 'nothing written')
        self.write('orca_agent', 'remove_account', account=g)
        self.refused('orca_agent', meta(z, idp_account=mine), 'replaces_account')
        bare = self.add('orca_agent', '/web/app-example-test/new/', {
            'label': 'New', 'username': 'user4', 'site': 'https://app2.example.test',
            'origins': ['https://app2.example.test']}, value=None)['account_id']
        self.write('orca_agent', 'meta', account=bare, changes={'auth': 'sso', 'idp_account': mine})
        self.write('owner', 'meta', account=z, changes={'idp_account': mine})

    def test_an_sso_accounts_places_are_held(self):
        """4.5.0 security review R2: an SSO account with a provider fills a password the owner confirmed, so its places
        are held like a password account's: edited away, an agent's account cannot take them and an unnamed login
        counts it; nor can an agent make a passwordless account at a held place start filling one."""
        g, z = self.sso()
        self.write('orca_agent', 'meta', account=z, changes={'origins': []})
        record = {'label': 'Agent', 'username': 'agent', 'site': 'https://other.example.test',
                  'origins': ['https://app.example.test']}
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account',
                                    'account': '/web/app-example-test/agent/', 'record': record,
                                    'value_b64': api.to_b64(PW3)}, 'replaces_account')
        held = self.call('controller', {'operation': 'pm.accounts', 'alias': PROD, 'origin': 'https://app.example.test'})
        self.assertEqual(held['held'], [z])
        bare = self.add('orca_agent', '/web/app-example-test/agent/', record, value=None)['account_id']
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'meta', 'account': bare,
                                    'changes': {'auth': 'sso', 'idp_account': g}}, 'replaces_account')

    def test_the_longest_site_is_recorded_within_the_bounds(self):
        """4.5.0 review J2: the records' bounds follow the record limits, so the longest site text an account may have
        is recorded when it is left, and the store still reads."""
        site = 'https://example.test/' + 'a' * (pms.LIMITS['site'] - len('https://example.test/'))
        self.write('owner', 'meta', account=self.ids['account'], changes={'site': site})
        self.write('orca_agent', 'meta', account=self.ids['account'], changes={'site': ''})
        self.assertIn('s:' + site, {v['place'] for v in self.body()['partitions']['prod']['vacated']})

    def test_an_agents_import_indexes_the_places_once(self):
        """4.5.0 review J3: an agent's import checks every row against one index of places built for the request, not a
        scan of the store per row, so a large import holds the write lock briefly."""
        rows = ''.join('Site%d,https://s%d.example.test,user%d,%s\n' % (n, n, n, PW3) for n in range(12))
        data = ('name,url,username,password\n' + rows).encode()
        request = {'operation': 'pm.import', 'alias': PROD, 'csv_b64': api.to_b64(data.decode()), 'mode': 'apply',
                   'preview_sha256': hashlib.sha256(data).hexdigest()}
        built, real = [], pms.StandIns
        with patch.dict(sys.modules):
            del sys.modules['om_pm_csv']               # the fixtures' fake: this test needs the real reader
            import om_pm_csv  # noqa: F401
            with patch.object(pms, 'StandIns', side_effect=lambda body: built.append(1) or real(body)):
                self.assertEqual(self.call('orca_agent', request)['counts']['accounts_new'], 12)
        self.assertEqual(len(built), 1)

    def test_each_originator_has_its_own_share_of_records(self):
        """4.5.0 review F21: an agent at its share is refused, and the owner's edits evict only the owner's own oldest
        records, so a flood never pushes out the record of an agent's edit."""
        with patch.object(pms, 'MAX_VACATED_AGENT', 1), patch.object(pms, 'MAX_VACATED_OWNER', 2):
            self.write('orca_agent', 'meta', account=self.ids['account'], changes={'origins': []})
            agent_record = [v for v in self.body()['partitions']['prod']['vacated'] if v['by'] == 'agent']
            self.assertEqual([v['place'] for v in agent_record], ['o:https://example.test'], 'the origin it left')
            self.write('owner', 'meta', account=self.ids['account'], changes={'origins': ['https://a.example.test']})
            self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'meta',
                                        'account': self.ids['account'], 'changes': {'origins': []}}, 'too_large')
            for n in range(3):
                self.write('owner', 'meta', account=self.ids['account'],
                           changes={'origins': ['https://o%d.example.test' % n]})
            vacated = self.body()['partitions']['prod']['vacated']
            self.assertEqual([v for v in vacated if v['by'] == 'agent'], agent_record, 'the agent\'s record stays')
            self.assertEqual(len([v for v in vacated if v['by'] == 'owner']), 2)

    def test_an_agents_restore_may_not_stand_in(self):
        """4.5.0 review F18: an agent's own earlier account restored while the owner's holds the place."""
        mine = self.write('orca_agent', 'add_account', account='/web/example-test/mine/',
                          record=dict(self.RECORD, username='user7'), value_b64=api.to_b64(PW3))
        self.write('orca_agent', 'remove_account', account=mine['account_id'])
        item = [i for i in self.call('orca_agent', {'operation': 'pm.removed', 'alias': PROD})['items']
                if i['account']['id'] == mine['account_id']][0]['item']
        with self.store().writing() as tx:          # as if its username had been user1 when it was removed
            for i in tx.partition('prod')['removed']:
                if i['item'] == item:
                    i['account']['username'] = 'user1'
            tx.commit()
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'restore',
                                    'account': mine['account_id'], 'item': item}, 'replaces_account')
        self.assertTrue(self.write('owner', 'restore', account=mine['account_id'], item=item)['changed'], 'the owner may')

    def test_restoring_is_free_and_new_sites_are_free(self):
        self.write('orca_agent', 'remove_account')
        item = self.call('orca_agent', {'operation': 'pm.removed', 'alias': PROD})['items'][0]['item']
        self.assertTrue(self.write('orca_agent', 'restore', account=self.ids['account'], item=item)['changed'])
        record = {'label': 'New', 'username': 'user1', 'site': 'https://new.example.test',
                  'origins': ['https://new.example.test']}
        self.assertTrue(self.add('orca_agent', '/web/new-example-test/user1/', record=record)['changed'])

    def test_moving_aside_and_adding_in_its_place(self):
        self.write('orca_agent', 'move_account', to='/web/example-test/user1-aside/')
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'add_account', 'account': EXAMPLE,
                                    'record': self.RECORD, 'value_b64': api.to_b64(PW3)}, 'replaces_account')

    def test_editing_or_moving_another_account_into_its_place(self):
        record = {'label': 'Other', 'username': 'user2', 'site': 'https://other.example.test',
                  'origins': ['https://other.example.test']}
        other = self.add('orca_agent', '/web/other-example-test/user2/', record=record)
        self.write('orca_agent', 'remove_account')
        self.assertTrue(self.write('orca_agent', 'meta', account=other['account_id'],
                                   changes={'username': 'user1', 'origins': ['https://example.test']})['changed'])
        self.assertTrue(self.write('orca_agent', 'move_account', account=other['account_id'], to=EXAMPLE)['changed'])

    def test_importing_it_back(self):
        self.write('orca_agent', 'remove_account')
        data = ('name,url,username,password\nAgain,https://example.test,user1,' + PW3 + '\n').encode()
        request = {'operation': 'pm.import', 'alias': PROD, 'csv_b64': api.to_b64(data.decode()), 'mode': 'apply',
                   'preview_sha256': hashlib.sha256(data).hexdigest()}
        with patch.dict(sys.modules):
            del sys.modules['om_pm_csv']               # the fixtures' fake: this test needs the real reader
            import om_pm_csv  # noqa: F401
            self.assertEqual(self.call('orca_agent', request)['counts']['accounts_new'], 1)
            created = next(iter(self.body()['partitions']['prod']['accounts']))
            self.write('orca_agent', 'remove_account', account=created)
            self.assertEqual(self.call('owner', request)['counts']['accounts_new'], 1, 'the owner may import it')


class Bounds(Fixtures):
    """4.5.0 review F11, D2 and D7: an agent cannot lock the owner out at the store's bound. Agents' writes stop
    AGENT_RESERVE below it, the owner's OWNER_RESERVE below it, CE's bookkeeping may use the rest, and the owner can
    purge removed items early to reclaim the room they hold."""

    def test_agents_stop_first_and_the_owner_can_still_remove_and_purge(self):
        size = (self.base / 'pm' / 'store.json').stat().st_size
        bound = size + pms.AGENT_RESERVE + 6000            # room for about one 4096-byte entry before the agents' stop
        with patch.object(pms, 'MAX_STORE', bound):
            added = []
            with self.assertRaises(s.Coded) as caught:
                for n in range(10):
                    added.append(self.write('orca_agent', 'add_entry', value_b64=api.to_b64('x' * 4000 + str(n)))['entry'])
            self.assertEqual(caught.exception.code, 'too_large')
            self.assertTrue(added, 'agents write until their own stop')
            # The owner still writes, removes and purges in the room agents cannot use.
            self.assertTrue(self.write('owner', 'add_entry', value_b64=api.to_b64('o' * 4000))['changed'])
            removed = self.write('owner', 'remove_entry', entry=added[0])
            self.assertTrue(removed['changed'])
            items = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items']
            self.assertEqual([i['entry']['id'] for i in items if i.get('entry')], [added[0]])
            for principal in ('controller',):
                self.refused(principal, {'operation': 'pm.purge', 'alias': PROD, 'items': [items[0]['item']]},
                             'refused')
            purged = self.call('owner', {'operation': 'pm.purge', 'alias': PROD, 'items': [items[0]['item']]})
            self.assertEqual(purged['purged'], [items[0]['item']])
            self.assertEqual(self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items'], [])
            self.refused('owner', {'operation': 'pm.purge', 'alias': PROD, 'items': [items[0]['item']]}, 'absent')
            for wrong in ('all', [], ['nope'], [items[0]['item']] * 2, ['r' + '1' * 16] * (api.MAX_PURGE_ITEMS + 1)):
                with self.subTest(items=wrong):
                    self.refused('owner_ui', {'operation': 'pm.purge', 'alias': PROD, 'items': wrong}, 'refused')

    def test_a_purged_account_keeps_its_id_for_adoption(self):
        self.write('owner', 'remove_account')
        item = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items'][0]['item']
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.purge', 'alias': PROD, 'items': [item]})['purged'],
                         [item])
        self.assertEqual(self.body()['partitions']['prod']['purged'], [self.ids['account']])

    def test_bookkeeping_commits_use_the_reserve_callers_leave(self):
        st = self.store()
        size = (self.base / 'pm' / 'store.json').stat().st_size
        with patch.object(pms, 'MAX_STORE', size + 100):
            st.reserve = pms.OWNER_RESERVE
            with st.writing() as tx:
                tx.partition('prod')['accounts'][self.ids['account']]['label'] = 'Longer label for the bound'
                with self.assertRaises(s.Coded):
                    tx.commit()
                self.assertGreater(tx.commit(reserve=0), 0, 'CE\'s own bookkeeping may use the reserve')


class SyncBookkeeping(StoreCase):
    """4.5.0 review F1, F3 and F4, through the broker with the real sync engine and the fake vault: sync never loses
    an object it wrote, and a marked account whose Default changed reads pending until Infisical holds it."""

    def marked(self, path='/web/move-test/user1/', passwords=(PW1, PW2)):
        account = new_account(path, passwords=passwords)
        self.seed(account)
        self.assertEqual(self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                             'action': 'on'})['outcome'], 'added')
        return account

    def held(self):
        return sorted((folder, key) for folder, key in self.server.envs['prod']['secrets'])

    def test_a_second_move_waits_for_the_first_to_finish_and_nothing_is_left_behind(self):
        from test_pm_sync import on
        account = self.marked()
        self.server.fault(on('DELETE', 'PASSWORD', '/web/move-test/user1'), 'status:429')
        moved = self.write('owner', 'move_account', account=account['id'], to='/web/move-test/user1-b/')
        self.assertEqual(moved['sync']['outcome'], 'rate_limited')
        self.refused('owner', {'operation': 'pm.write', 'alias': PROD, 'action': 'move_account',
                               'account': account['id'], 'to': '/web/move-test/user1-c/'}, 'move_pending')
        self.assertIn('secrets sync now', s.MESSAGES['move_pending'], 'the guidance reaches every client (F13)')
        self.assertEqual(self.account(account['id'])['path'], '/web/move-test/user1-b/', 'nothing moved')
        finished = self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                       'action': 'now'})
        self.assertEqual(finished['outcome'], 'updated')
        moved = self.write('owner', 'move_account', account=account['id'], to='/web/move-test/user1-c/')
        self.assertEqual(moved['sync']['outcome'], 'updated')
        self.assertEqual({folder for folder, _ in self.held()}, {'/web/move-test/user1-c'})
        off = self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'], 'action': 'off'})
        self.assertEqual(off['outcome'], 'removed')
        self.assertEqual(self.held(), [], 'nothing of the account stays in Infisical')

    def test_unmarking_or_removing_after_a_move_whose_cleanup_failed_leaves_infisical_empty(self):
        from test_pm_sync import on
        for action in ('off', 'remove_account'):
            with self.subTest(action=action):
                self.server = type(self.server)()
                account = self.marked(path='/web/move-%s/user1/' % action.replace('_', '-'))
                self.server.fault(on('DELETE', 'PASSWORD', '/web/move-%s/user1' % action.replace('_', '-')),
                                  'status:429')
                self.write('owner', 'move_account', account=account['id'],
                           to='/web/move-%s/user1-b/' % action.replace('_', '-'))
                if action == 'off':
                    self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                        'action': 'off'})
                else:
                    self.write('owner', 'remove_account', account=account['id'])
                self.assertEqual(self.held(), [])

    def test_only_syncs_that_wrote_reach_the_changes_stream(self):
        """4.5.0 review E1: a sync request's own line and a sync that changed nothing go to `other`; a sync that wrote,
        even one stopped by a rate limit during a move, is a change."""
        from test_pm_sync import on
        account = self.marked()

        def changes():
            path = self.base / 'pm' / 'audit.jsonl'
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        before = len(changes())
        for _ in range(3):
            self.assertEqual(self.call('orca_agent', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                                      'action': 'now'})['outcome'], 'unchanged')
        self.assertEqual(len(changes()), before, 'syncs that changed nothing are no changes')
        self.server.fault(on('DELETE', 'PASSWORD', '/web/move-test/user1'), 'status:429')
        moved = self.write('orca_agent', 'move_account', account=account['id'], to='/web/move-test/user1-b/')
        self.assertEqual(moved['sync']['outcome'], 'rate_limited')
        added = changes()[before:]
        self.assertEqual(sorted((e['op'], e.get('action'), e['outcome']) for e in added),
                         [('pm.sync', 'present', 'rate_limited'), ('pm.write', 'move_account', 'ok')])

    def test_marking_without_room_marks_nothing(self):
        """4.5.0 review G1: sync on without room for its record is refused before the mark, so nothing changes."""
        account = new_account('/web/room-test/user1/', passwords=(PW1,))
        self.seed(account)
        size = (self.base / 'pm' / 'store.json').stat().st_size
        calls = len(self.server.calls)
        with patch.object(pms, 'MAX_STORE', size + pms.AGENT_RESERVE + pm.SYNC_ROOM - 1):
            self.refused('orca_agent', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                        'action': 'on'}, 'too_large')
        self.assertEqual(self.account(account['id'])['sync'], account['sync'], 'not marked')
        self.assertEqual([c for c in self.server.calls[calls:] if c[0] != 'GET'], [], 'nothing sent')

    def test_marking_and_unmarking_are_changes_even_when_the_sync_fails(self):
        """4.5.0 review F17: a sync on whose sync fails still marked the account; the request's own line records that
        in the changes stream, and so does an unmark when Infisical held nothing."""
        account = new_account('/web/mark-test/user1/', passwords=(PW1,))
        self.seed(account)

        def changes():
            path = self.base / 'pm' / 'audit.jsonl'
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        before = len(changes())
        self.client = lambda endpoint: (_ for _ in ()).throw(OSError(111, 'Connection refused'))
        failed = self.call('orca_agent', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'], 'action': 'on'})
        self.assertEqual(failed['outcome'], 'unavailable')
        self.assertTrue(self.account(account['id'])['sync']['marked'])
        marked = [e for e in changes()[before:] if e['op'] == 'pm.sync']
        self.assertEqual([(e['principal'], e.get('action'), e['outcome']) for e in marked], [('orca_agent', 'on', 'ok')])

    def test_a_removal_that_does_not_fit_unsyncs_nothing(self):
        """4.5.0 review E2: a synced account's removal is checked for room before the unsync, so a refusal leaves it
        marked, synced and in Infisical."""
        account = self.marked()
        size = (self.base / 'pm' / 'store.json').stat().st_size
        with patch.object(pms, 'MAX_STORE', size + pms.AGENT_RESERVE + 1000):
            self.refused('orca_agent', {'operation': 'pm.write', 'alias': PROD, 'action': 'remove_account',
                                        'account': account['id']}, 'too_large')
        stored = self.account(account['id'])
        self.assertEqual((stored['sync']['marked'], stored['sync']['state']), (True, 'synced'))
        self.assertIsNotNone(self.server.stored('/web/move-test/user1', 'PASSWORD'))

    def test_a_removal_keeps_what_infisical_held_and_still_completes(self):
        """4.5.0 review H1: just above REMOVAL_ROOM, the unsync keeps a long value Infisical held that the history
        lacked; that is CE's bookkeeping, so the removal still completes instead of stopping half done."""
        account = self.marked()
        item = self.server.envs['prod']['secrets'][('/web/move-test/user1', 'PASSWORD')]
        edited = '\x01' * 4000                  # about 24 KB once JSON-escaped in the store
        item.update(value=pm.encode(edited), version=item['version'] + 1)
        size = (self.base / 'pm' / 'store.json').stat().st_size
        with patch.object(pms, 'MAX_STORE', size + pms.OWNER_RESERVE + pm.REMOVAL_ROOM + 512):
            out = self.write('owner', 'remove_account', account=account['id'])
        self.assertTrue(out['removed'])
        self.assertNotIn(account['id'], self.body()['partitions']['prod']['accounts'])
        self.assertIsNone(self.server.stored('/web/move-test/user1', 'PASSWORD'))
        removed = self.body()['partitions']['prod']['removed'][-1]['account']
        self.assertIn(edited, [e['value'] for e in removed['history']], 'the value Infisical held is kept')

    def test_a_sync_without_room_to_record_it_writes_nothing_to_infisical(self):
        """4.5.0 review F15: a sync's record uses CE's reserve, so the sync first needs room under the caller's own;
        without it nothing is sent to Infisical and the store does not grow past the caller's reserve."""
        account = self.marked()
        self.write('owner', 'set_default', account=account['id'], entry=account['history'][1]['id'])
        size = (self.base / 'pm' / 'store.json').stat().st_size
        calls = len(self.server.calls)
        last = self.account(account['id'])['sync']
        with patch.object(pms, 'MAX_STORE', size + pms.AGENT_RESERVE + pm.SYNC_ROOM - 1):
            result = self.write('orca_agent', 'meta', account=account['id'], changes={'label': 'Relabelled'})['sync']
        self.assertEqual(result['outcome'], 'refused')
        self.assertEqual([c for c in self.server.calls[calls:] if c[0] != 'GET'], [], 'nothing written to Infisical')
        stored = self.account(account['id'])
        self.assertEqual((stored['sync']['state'], stored['sync']['last'], stored['sync']['remote']),
                         ('pending', last['last'], last['remote']), 'no sync record; the change waits, pending')
        self.assertEqual(result['code'], 'too_large', 'the reason reaches the caller (G1)')
        with patch.object(pms, 'MAX_STORE', size + pms.AGENT_RESERVE + pm.SYNC_ROOM - 1):
            self.refused('orca_agent', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                        'action': 'now'}, 'too_large')
            # Unmarking is exempt (4.5.0 review G1): it only removes, so it never needs that room.
            off = self.call('orca_agent', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                           'action': 'off'})
        self.assertEqual(off['outcome'], 'removed')
        self.assertIsNone(self.server.stored('/web/move-test/user1', 'PASSWORD'))

    def test_a_default_change_reads_pending_until_its_follow_up_ends(self):
        account = self.marked()

        class Killed(FakeClient):
            def send(self, method, path, body=None):
                if method == 'PATCH':
                    raise SystemExit('the instance is stopped before Infisical is updated')
                return super().send(method, path, body)
        self.client = lambda endpoint: Killed(self.server)
        with self.assertRaises(SystemExit):
            self.write('owner', 'set_default', account=account['id'], entry=account['history'][1]['id'])
        self.client = lambda endpoint: FakeClient(self.server)
        stored = self.account(account['id'])
        self.assertEqual((stored['default'], stored['sync']['state']), (account['history'][1]['id'], 'pending'))
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['sync_pending'], 1)
        self.assertEqual(self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'],
                                             'action': 'now'})['outcome'], 'updated')
        self.assertEqual(self.account(account['id'])['sync']['state'], 'synced')

    def test_import_and_restore_into_a_marked_account_without_a_password(self):
        import om_pm_csv
        account = self.marked(path='/web/example-test/user1/', passwords=())
        data = b'name,url,username,password\nEx,https://example.test,user1,' + PW3.encode() + b'\n'
        request = {'operation': 'pm.import', 'alias': PROD, 'csv_b64': api.to_b64(data.decode())}
        with patch.dict(sys.modules, {'om_pm_csv': om_pm_csv}):
            self.call('owner', dict(request, mode='preview'))
            applied = self.call('owner', dict(request, mode='apply',
                                              preview_sha256=hashlib.sha256(data).hexdigest()))
        self.assertEqual(applied['sync_pending'], 1)
        stored = self.account(account['id'])
        self.assertIsNotNone(stored['default'])
        self.assertEqual(stored['sync']['state'], 'pending', 'import never syncs, and says it waits')
        self.assertEqual(self.call('owner', {'operation': 'pm.status'})['sync_pending'], 1)
        # Restore: the Default goes, then the entry comes back as a provisional Default and Infisical follows it.
        self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': account['id'], 'action': 'now'})
        entry = self.account(account['id'])['default']
        self.write('owner', 'remove_entry', account=account['id'], entry=entry)
        self.assertIsNone(self.server.stored('/web/example-test/user1', 'PASSWORD'))
        item = self.call('owner', {'operation': 'pm.removed', 'alias': PROD})['items'][0]['item']
        restored = self.write('orca_agent', 'restore', account=account['id'], item=item)
        self.assertEqual(restored['sync']['outcome'], 'updated')
        self.assertEqual(self.account(account['id'])['sync']['state'], 'synced')
        self.assertIsNotNone(self.server.stored('/web/example-test/user1', 'PASSWORD'))


class Adoption(StoreCase):
    def adopt(self, catalog=None):
        return pm.adopt(catalog or self.catalog, lambda: FakeClient(self.server), store=self.store())

    def test_accounts_are_adopted_exactly_with_their_ids_and_infisical_is_unchanged(self):
        github = self.server.account(('web', 'github', 'user1'), password=PW1, totp=SEED, label='GitHub',
                                     origins=['https://github.example.test'], username='user1', note='sntl-note old',
                                     login_url='https://github.example.test/login', totp_auto=True)
        nopass = self.server.account(('web', 'sso', 'user1'), auth='sso', origins=['https://sso.example.test'])
        local = self.server.account(('web', 'local', 'dev'), env='dev', password=PW2, origins=['http://localhost:5173'])
        self.server.put('prod', '/web/github/user1', 'OTHER_KEY', 'synthetic-foreign')
        self.server.put('prod', '/', 'ROOT_KEY', 'synthetic-foreign')
        summary = self.adopt()
        self.assertEqual(summary['partitions'], {
            'prod': {'state': 'complete', 'adopted_now': 2, 'adopted': 2, 'failed': 0, 'unmanaged': 3},
            'dev': {'state': 'complete', 'adopted_now': 1, 'adopted': 1, 'failed': 0, 'unmanaged': 0}})
        assert_clean(self, summary, 'the adoption summary')
        self.assertFalse([c for c in self.server.calls if c[0] != 'GET'], 'Infisical is never changed')
        body = self.body()
        adopted = body['partitions']['prod']['accounts'][github['id']]
        self.assertEqual((adopted['path'], adopted['label'], adopted['username'], adopted['origins'],
                          adopted['login_url'], adopted['note'], adopted['totp'], adopted['default_confirmed']),
                         ('/web/github/user1/', 'GitHub', 'user1', ['https://github.example.test'],
                          'https://github.example.test/login', 'sntl-note old', {'seed': SEED, 'auto': True}, True))
        self.assertEqual([(e['value'], e['added_by']) for e in adopted['history']],
                         [(PW1, {'source': 'adopted', 'principal': None})])
        self.assertEqual(adopted['default'], adopted['history'][0]['id'])
        remote = adopted['sync']['remote']
        self.assertEqual((adopted['sync']['marked'], adopted['sync']['state'], remote['path'], remote['password']['version'],
                          remote['account']['version']), (True, 'synced', '/web/github/user1/', 1, 1))
        self.assertTrue(remote['password']['id'] and remote['account']['id'] and remote['folder_id'])
        sso = body['partitions']['prod']['accounts'][nopass['id']]
        self.assertEqual((sso['history'], sso['default'], sso['sync']['marked'], sso['sync']['state']),
                         ([], None, False, 'unmarked'))
        self.assertIn(local['id'], body['partitions']['dev']['accounts'])
        self.assertEqual(body['partitions']['dev']['accounts'][local['id']]['history'][0]['value'], PW2)
        adoption = body['partitions']['prod']['adoption']
        self.assertEqual(sorted((u['path'], u['key']) for u in adoption['unmanaged']),
                         [('/', 'ROOT_KEY'), ('/web/github/user1/', 'OTHER_KEY'), ('/web/github/user1/', 'TOTP_SEED')])
        self.assertEqual(adoption['source'], {'endpoint': 'https://app.infisical.com', 'project_id': PROJECT,
                                              'environment': 'prod'})
        # Served from the store at once, Infisical no longer asked.
        with patch.object(s, 'Client', side_effect=AssertionError('the vault was reached')):
            self.assertEqual(self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD,
                                                      'name': 'GITHUB_USER1_PASSWORD'})['value'], PW1)

    def test_values_the_vault_trims_or_expands_are_adopted_exactly(self):
        values = [' leading', 'trailing ', '\ttab\n', '${REF}', 'om-enc:literal', 'emoji \U0001F600', 'x' * 4096]
        ids = {}
        for n, value in enumerate(values):
            record = self.server.account(('web', 'exact', 'u' + str(n)), password=value)
            ids[record['id']] = value
        self.adopt()
        accounts = self.body()['partitions']['prod']['accounts']
        for account_id, value in ids.items():
            self.assertEqual(accounts[account_id]['history'][0]['value'], value)

    def test_a_rerun_changes_nothing(self):
        self.server.account(('web', 'github', 'user1'), password=PW1)
        self.adopt()
        raw = (self.base / 'pm' / 'store.json').read_bytes()
        self.server.calls.clear()
        summary = self.adopt()
        self.assertEqual(summary['partitions']['prod']['adopted_now'], 0)
        self.assertEqual((self.base / 'pm' / 'store.json').read_bytes(), raw)
        self.assertFalse([c for c in self.server.calls if c[1].endswith('/PASSWORD')], 'adopted values are not read again')
        # Local changes are never overwritten by Infisical, and a removed account is not brought back.
        account_id = next(iter(self.body()['partitions']['prod']['accounts']))
        self.write('owner', 'add_entry', account_id, value_b64=api.to_b64(PW2), as_default=True)
        self.adopt()
        account = self.account(account_id)
        self.assertEqual(pms.default_entry(account)['value'], PW2)

    def write(self, principal, action, account, **fields):
        with patch.object(s, 'protected_json', return_value=self.catalog):
            return b.handle({'operation': 'pm.write', 'alias': PROD, 'action': action, 'account': account, **fields},
                            peer(principal), [])['result']

    def test_a_sync_written_schema_2_account_is_discovered_and_a_rerun_skips_it(self):
        record = self.server.account(('web', 'github', 'user1'), password=PW1)
        self.adopt()
        synced = {'schema_version': 2, 'id': record['id'], 'label': 'GitHub', 'service': 'github', 'username': '',
                  'origins': ['https://github.example.test', 'http://192.168.99.20'], 'login_url': None,
                  'auth': 'password'}
        item = self.server.envs['prod']['secrets'][('/web/github/user1', 'ACCOUNT')]
        item.update(value=pm.encode(pm.canonical(synced)), version=item['version'] + 1)
        vault = pm.Vault(FakeClient(self.server), 'https://app.infisical.com', PROJECT, 'prod')
        vault.open()
        found = pm.discover(vault, lambda: None)
        self.assertTrue(found['complete'])
        self.assertEqual(found['accounts'][0]['record'], {
            'schema_version': 2, 'id': record['id'], 'label': 'GitHub', 'service': 'github',
            'origins': ['https://github.example.test', 'http://192.168.99.20'], 'auth': 'password', 'totp_auto': False})
        raw = (self.base / 'pm' / 'store.json').read_bytes()
        summary = self.adopt()
        self.assertEqual((summary['partitions']['prod']['state'], summary['partitions']['prod']['adopted_now']),
                         ('complete', 0))
        self.assertEqual((self.base / 'pm' / 'store.json').read_bytes(), raw, 'a rerun changes nothing')
        for n, bad in enumerate((dict(synced, username=None), dict(synced, origins=['http://public.example.test']),
                                 dict(synced, extra='x'), {k: v for k, v in synced.items() if k != 'login_url'},
                                 dict(synced, label='tab\there'), dict(synced, login_url='https://elsewhere.test/'))):
            with self.subTest(case=n):
                with self.assertRaises(s.Coded) as caught:
                    pm.parsed_record(pm.canonical(bad), 'prod')
                self.assertEqual(caught.exception.code, 'malformed')
        # The 4.4 write path for Hermes's rows still takes schema 1 only.
        with self.assertRaises(s.Coded):
            pm.checked_record(synced, 'prod')

    def test_adoption_stops_at_the_stores_bound_and_a_crossing_write_is_refused(self):
        """4.5.0 review F7: the store's bound is one every instance can load, so adoption takes what room is left
        and reports the rest store_full (incomplete), and a write that would cross it is refused too_large."""
        ids = [self.server.account(('web', 'site%d' % n, 'user1'), password=PW1, note='n' * 400)['id']
               for n in range(20)]
        with patch.object(pms, 'MAX_STORE', 16 * 1024), patch.object(pm, 'ADOPTION_HEADROOM', 2 * 1024):
            summary = self.adopt()
            prod = summary['partitions']['prod']
            self.assertEqual(prod['state'], 'incomplete')
            self.assertTrue(0 < prod['adopted_now'] < len(ids))
            failed = self.body()['partitions']['prod']['adoption']['failed']
            self.assertEqual({f['reason'] for f in failed}, {'store_full'})
            self.assertEqual(prod['adopted_now'] + len(failed), len(ids))
            self.assertLessEqual((self.base / 'pm' / 'store.json').stat().st_size, pms.MAX_STORE)
            before = (self.base / 'pm' / 'store.json').read_bytes()
            adopted = next(iter(self.body()['partitions']['prod']['accounts']))
            with self.assertRaises(s.Coded) as caught:
                self.write('owner', 'note', adopted, note_b64=api.to_b64('m' * api.MAX_NOTE))
                self.write('owner', 'note', next(i for i in self.body()['partitions']['prod']['accounts']
                                                 if i != adopted), note_b64=api.to_b64('m' * api.MAX_NOTE))
            self.assertEqual(caught.exception.code, 'too_large')
        self.assertLessEqual(len(before), pms.MAX_STORE)

    def test_a_purged_adopted_account_is_not_adopted_again_and_its_infisical_copy_is_named(self):
        """4.5.0 review F8: an account adopted without a password is never marked, so its ACCOUNT record stays in
        Infisical; removing it says so, and after the purge adoption still never brings it back."""
        sso = self.server.account(('web', 'sso', 'user1'), auth='sso', origins=['https://sso.example.test'])
        self.adopt()
        removed = self.write('owner', 'remove_account', sso['id'])
        self.assertEqual(removed['infisical_copy'], {'path': '/web/sso/user1/', 'kept': True})
        self.now[0] += (api.RECOVERY_DAYS + 1) * 86400
        self.write('owner', 'add_account', '/web/other/user1/', record={'label': 'Other', 'username': 'user1'})
        part = self.body()['partitions']['prod']
        self.assertEqual((part['removed'], part['purged']), ([], [sso['id']]), 'purged, its id kept')
        summary = self.adopt()
        self.assertEqual(summary['partitions']['prod']['adopted_now'], 0)
        self.assertIsNone(self.account(sso['id']))

    def test_unmarking_an_adopted_account_with_a_totp_seed_leaves_adoption_complete(self):
        """4.5.0 review F9: the TOTP seed an unmark leaves (a foreign key) makes a folder without ACCOUNT or
        PASSWORD, which is unmanaged, never a failure that keeps adoption incomplete."""
        github = self.server.account(('web', 'github', 'user1'), password=PW1, totp=SEED)
        self.assertEqual(self.adopt()['partitions']['prod']['state'], 'complete')
        off = self.call('owner', {'operation': 'pm.sync', 'alias': PROD, 'account': github['id'], 'action': 'off'})
        self.assertEqual(off['outcome'], 'removed')
        self.assertIn('TOTP_SEED', off['foreign_keys'])
        summary = self.adopt()
        self.assertEqual(summary['partitions']['prod']['state'], 'complete')
        adoption = self.body()['partitions']['prod']['adoption']
        self.assertEqual(adoption['failed'], [])
        self.assertIn({'path': '/web/github/user1/', 'key': 'TOTP_SEED'}, adoption['unmanaged'])
        self.assertTrue(self.call('owner', {'operation': 'pm.tree', 'alias': PROD})['complete'])

    def test_a_removed_account_is_not_adopted_again(self):
        record = self.server.account(('web', 'github', 'user1'))
        self.adopt()
        self.write('owner', 'remove_account', record['id'])
        self.adopt()
        self.assertIsNone(self.account(record['id']))

    def test_a_rate_limit_ends_the_run_incomplete_and_the_next_run_continues(self):
        first = self.server.account(('web', 'a', 'user1'), password=PW1)
        second = self.server.account(('web', 'b', 'user1'), password=PW2)
        self.server.fault(lambda m, r, q, body: r == '/api/v4/secrets/PASSWORD' and q['secretPath'] == '/web/b/user1',
                          'status:429')
        summary = self.adopt()
        self.assertEqual(summary['partitions']['prod']['state'], 'incomplete')
        adoption = self.body()['partitions']['prod']['adoption']
        self.assertEqual(adoption['failed'], [{'path': '/web/b/user1/', 'reason': 'rate_limited'}])
        self.assertIn(first['id'], self.body()['partitions']['prod']['accounts'])
        status = self.call('owner', {'operation': 'pm.status'})
        self.assertEqual(status['adoption']['prod']['state'], 'incomplete')
        tree = self.call('owner', {'operation': 'pm.tree', 'alias': PROD})
        self.assertFalse(tree['complete'])
        self.assertEqual(self.call('orca_agent', {'operation': 'pm.get', 'alias': PROD, 'account': first['id'],
                                                  'field': 'PASSWORD'})['value'], PW1, 'blocks nothing else')
        summary = self.adopt()
        self.assertEqual((summary['partitions']['prod']['state'], summary['partitions']['prod']['adopted']),
                         ('complete', 2))
        self.assertEqual(self.account(second['id'])['history'][0]['value'], PW2)
        # A rate-limited listing is incomplete too, and changes nothing.
        self.server.fault(lambda m, r, q, body: r == '/api/v2/folders', 'status:429')
        raw = (self.base / 'pm' / 'store.json').read_bytes()
        summary = self.adopt()
        self.assertEqual(summary['partitions']['prod']['state'], 'incomplete')
        self.assertEqual(self.body()['partitions']['prod']['accounts'].keys(), {first['id'], second['id']})
        self.assertNotEqual((self.base / 'pm' / 'store.json').read_bytes(), raw)

    def test_what_cannot_be_adopted_is_reported_without_values(self):
        good = self.server.account(('web', 'good', 'user1'), password=PW1)
        self.server.put('prod', '/web/broken/one', 'ACCOUNT', '{"schema_version": 1}')
        self.server.mkdir('prod', '/web/empty/two')
        self.server.account(('web', 'badvalue', 'user1'))
        self.server.put('prod', '/web/badvalue/user1', 'PASSWORD', 'om-enc:b64:!!sntl-pw1')
        self.server.account(('web', 'public', 'user1'), origins=['https://public.example.test', 'https://01.2.3.4'])
        taken = self.server.account(('web', 'taken', 'user1'), password=PW2)
        local = new_account('/web/taken/user1/', passwords=(PW3,))
        self.seed(local, adoption='not_started')
        self.adopt()
        adoption = self.body()['partitions']['prod']['adoption']
        self.assertEqual(adoption['state'], 'incomplete')
        self.assertEqual(sorted((f['path'], f['reason']) for f in adoption['failed']), [
            ('/web/badvalue/user1/', 'malformed_value'), ('/web/broken/one/', 'malformed'),
            ('/web/public/user1/', 'invalid_record'), ('/web/taken/user1/', 'path_taken')])
        # 4.5.0 review F9: a folder with neither ACCOUNT nor PASSWORD is no account to adopt: unmanaged, not failed.
        self.assertIn({'path': '/web/empty/two/', 'key': '(folder)'}, adoption['unmanaged'])
        self.assertIn(good['id'], self.body()['partitions']['prod']['accounts'])
        self.assertNotIn(taken['id'], self.body()['partitions']['prod']['accounts'])
        assert_clean(self, adoption, 'the adoption record')
        assert_clean(self, self.state_files(), 'the state folder')

    def test_names_the_store_cannot_hold_are_reported_unprintable(self):
        self.server.account(('web', 'github', 'user1'), password=PW1)
        self.server.put('prod', '/web/github/user1', 'BAD\x07KEY', 'synthetic-foreign')
        summary = self.adopt()
        self.assertEqual(summary['partitions']['prod']['state'], 'complete')
        self.assertIn({'path': '/web/github/user1/', 'key': '(unprintable)'},
                      self.body()['partitions']['prod']['adoption']['unmanaged'])
        self.assertEqual(pm.nameable('ok key'), 'ok key')
        self.assertEqual(pm.nameable('lone \udc80'), '(unprintable)')

    def test_adoption_needs_a_binding_and_creates_the_store_even_when_empty(self):
        with self.assertRaises(s.Coded) as caught:
            self.adopt(pm_catalog(None))
        self.assertEqual(caught.exception.code, 'not_bound')
        self.assertFalse(self.store().initialized())
        summary = self.adopt(pm_catalog(('prod',)))
        self.assertEqual((summary['generation'], summary['partitions']['prod']['state']), (1, 'complete'))
        self.assertEqual(self.body()['partitions']['dev']['adoption']['state'], 'not_started')
        self.assertTrue((self.base / 'pm' / 'initialized').exists())
        self.assertEqual(self.call('owner', {'operation': 'pm.tree', 'alias': PROD})['accounts'], [])
        with patch.object(self, 'server', FakeInfisical(('prod',))):
            self.server.envs.pop('prod')
            summary = self.adopt(pm_catalog(('prod',)))
        self.assertEqual(summary['partitions']['prod']['state'], 'incomplete')


class FailedLoginGuard(Fixtures):
    """#590 R7.4: guarded browser_login PASSWORD fill refuses a failed entry until owner_ui allows one retry."""

    def guarded_fill(self, entry=None, **extra):
        request = {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                   'origin': 'https://example.test', 'browser_login': True, **extra}
        if entry is not None:
            request['entry'] = entry
        return self.call('controller', request, on_behalf='orca_agent')

    def assert_guarded_failure(self, entry=None):
        with self.assertRaises(s.LoginFailedBefore) as refusal:
            self.guarded_fill(entry=entry)
        self.assertEqual(refusal.exception.entry, entry or self.ids['entry'])

    def record(self, outcome, entry=None):
        return self.call('controller', {'operation': 'pm.login_result', 'alias': PROD, 'account': EXAMPLE,
                                        'entry': entry or self.ids['entry'], 'outcome': outcome},
                         on_behalf='orca_agent')

    def test_refused_failure_new_and_named_entries_and_nonfailure_outcomes(self):
        # All non-failure outcomes (and fresh last_login=None) are allowed on guarded browser_login fill.
        self.assertEqual(self.guarded_fill()['value'], PW1)
        for outcome in api.LOGIN_OUTCOMES:
            if outcome == 'failure':
                continue
            with self.subTest(outcome=outcome):
                self.record(outcome)
                self.assertEqual(self.guarded_fill()['value'], PW1)
                self.assertNotIn('login_retry', self.account(self.ids['account'])['history'][0])

        # Recorded failure refuses guarded PASSWORD fill on Default and explicitly named failed entry.
        self.record('failure')
        failed_at = pms.iso(NOW)
        request = {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                   'origin': 'https://example.test', 'browser_login': True}
        with self.assertRaises(s.LoginFailedBefore) as refusal:
            self.call('controller', request, on_behalf='orca_agent')
        response = b.failure(request, refusal.exception)
        self.assertEqual(json.loads(response), {'ok': False, 'code': 'login_failed_before',
                                               'failed_entry': self.ids['entry'], 'failed_at': failed_at})
        with self.assertRaises(s.LoginFailedBefore) as decoded:
            api.call(request, exchange=lambda payload: response)
        self.assertEqual((decoded.exception.entry, decoded.exception.at), (self.ids['entry'], failed_at))
        self.assert_guarded_failure(entry=self.ids['entry'])
        # Refusal goes to the audit's other stream.
        refusals = [e for e in self.audit() if e.get('op') == 'pm.fill' and e.get('outcome') == 'login_failed_before']
        self.assertEqual(len(refusals), 2)
        self.assertEqual(refusals[0]['entries'], [self.ids['entry']])

        # Another explicitly named entry and a newly added entry are both allowed.
        self.assertEqual(self.guarded_fill(entry=self.ids['other'])['value'], PW2)
        added = self.write('orca_agent', 'add_entry', value_b64=api.to_b64(PW3))
        self.assertEqual(self.guarded_fill(entry=added['entry'])['value'], PW3)

        # Unguarded pm.fill (owner viewer Fill and other pm.fill flows) and USERNAME remain unaffected.
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE,
                                                'field': 'PASSWORD', 'origin': 'https://example.test'})['value'], PW1)
        self.assertEqual(self.call('controller', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE,
                                                  'field': 'PASSWORD', 'origin': 'https://example.test'},
                                   on_behalf='orca_agent')['value'], PW1)
        self.assertEqual(self.call('controller', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE,
                                                  'field': 'USERNAME', 'origin': 'https://example.test'},
                                   on_behalf='orca_agent')['value'], 'user1')

        # Malformed or misplaced browser_login flag is refused.
        for principal, req in (
            ('controller', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'USERNAME',
                            'origin': 'https://example.test', 'browser_login': True}),
            ('owner_ui', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                          'origin': 'https://example.test', 'browser_login': True}),
            ('controller', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE, 'field': 'PASSWORD',
                            'origin': 'https://example.test', 'browser_login': 'yes'}),
        ):
            with self.subTest(principal=principal, field=req['field'], flag=req['browser_login']):
                self.refused(principal, req, 'refused', on_behalf='orca_agent' if principal == 'controller' else None)
        assert_clean(self, self.audit(), 'audit')
        assert_clean(self, self.state_files(), 'state')

    def test_guarded_default_with_grant_is_selected_once(self):
        self.record('failure')
        entry = self.account(self.ids['account'])['history'][0]
        self.call('owner_ui', {'operation': 'pm.write', 'alias': PROD, 'action': 'allow_retry',
                               'account': self.ids['account'], 'entry': entry['id'],
                               'failed_at': entry['last_login']['at'], 'failure_id': entry['login_retry']['id']})
        select = pm.Operation.value_entry
        with patch.object(pm.Operation, 'value_entry', autospec=True, side_effect=select) as chosen:
            result = self.guarded_fill()
        self.assertEqual((result['entry'], result['default']), (entry['id'], True))
        self.assertEqual(chosen.call_count, 1)
        self.assertEqual(self.account(self.ids['account'])['history'][0]['login_retry']['state'], 'consumed')

    def test_owner_ui_allow_retry_only_idempotent_single_consume_and_stale_regrant_denied(self):
        self.record('failure')
        entry = self.account(self.ids['account'])['history'][0]
        failed_at = entry['last_login']['at']
        failure_id = entry['login_retry']['id']
        allow_req = {'operation': 'pm.write', 'alias': PROD, 'action': 'allow_retry', 'account': self.ids['account'],
                     'entry': self.ids['entry'], 'failed_at': failed_at, 'failure_id': failure_id}

        # Explicit negative: only owner_ui may allow a retry; owner CLI, every agent, controller and relay are refused.
        for principal in ('owner', 'admin_agent', 'orca_agent', 'coding_worker', 'hermes', 'controller', 'relay'):
            with self.subTest(principal=principal):
                self.refused(principal, allow_req, 'refused',
                             on_behalf='orca_agent' if principal == 'controller' else None)
                if principal in ('owner', *AGENTS):
                    self.refused(principal, dict(allow_req, on_behalf='owner_ui'), 'refused')

        # Metadata-only account edits bump revision without clearing the failure or blocking owner allow_retry.
        self.write('orca_agent', 'meta', changes={'label': 'Edited Label'})
        self.assert_guarded_failure()

        # Owner allows one retry via owner_ui pm.write; repeat allow for same failure is idempotent and does not accumulate.
        first = self.call('owner_ui', allow_req)
        self.assertEqual((first['action'], first['changed'], first['retry_state']), ('allow_retry', True, 'allowed'))
        gen_after_allow = self.generation()
        repeat = self.call('owner_ui', allow_req)
        self.assertEqual((repeat['changed'], repeat['retry_state']), (False, 'allowed'))
        self.assertEqual(self.generation(), gen_after_allow, 'idempotent repeat writes nothing')

        # Metadata-only edit and owner viewer Fill do not invalidate or consume the retry grant.
        self.write('orca_agent', 'meta', changes={'label': 'Edited Again'})
        self.assertEqual(self.call('owner_ui', {'operation': 'pm.fill', 'alias': PROD, 'account': EXAMPLE,
                                                'field': 'PASSWORD', 'origin': 'https://example.test'})['value'], PW1)
        self.assertEqual(self.account(self.ids['account'])['history'][0]['login_retry']['state'], 'allowed')

        # One guarded browser_login PASSWORD fill atomically consumes the grant; failure record stays intact.
        got = self.guarded_fill()
        self.assertEqual((got['value'], got['entry'], got['default']), (PW1, self.ids['entry'], True))
        after = self.account(self.ids['account'])['history'][0]
        self.assertEqual(after['last_login']['outcome'], 'failure', 'failure record is preserved')
        self.assertEqual(after['login_retry']['state'], 'consumed')

        # Immediate repeat guarded fill is denied; regrant after consumption for the same failure is refused conflict.
        self.assert_guarded_failure()
        self.refused('owner_ui', allow_req, 'conflict')

        # A new failure even at the exact same second produces a fresh failure_id: stale request is refused, fresh works.
        self.record('failure')
        fresh_entry = self.account(self.ids['account'])['history'][0]
        fresh_id = fresh_entry['login_retry']['id']
        self.assertNotEqual(fresh_id, failure_id)
        self.refused('owner_ui', allow_req, 'conflict')
        self.refused('owner_ui', {**allow_req, 'failure_id': None}, 'conflict')
        fresh_allow = self.call('owner_ui', {**allow_req, 'failure_id': fresh_id})
        self.assertEqual((fresh_allow['changed'], fresh_allow['retry_state']), (True, 'allowed'))
        # Concurrent consumption race: another writer consumes the grant between snapshot and writing() lock.
        real_writing = pms.Store.writing
        raced = []

        @contextlib.contextmanager
        def racing_writing(store_self, *args, **kw):
            if not raced:
                raced.append(True)
                with real_writing(store_self, *args, **kw) as other_tx:
                    other_tx.partition('prod')['accounts'][self.ids['account']]['history'][0]['login_retry']['state'] = 'consumed'
                    other_tx.commit(reserve=0)
            with real_writing(store_self, *args, **kw) as tx:
                yield tx

        with patch.object(pms.Store, 'writing', racing_writing):
            self.assert_guarded_failure()
        self.assertEqual(raced, [True])

        # Stale failure time after a newer failure or a success is refused conflict.
        self.now[0] += 60
        self.record('failure')
        self.refused('owner_ui', {**allow_req, 'failure_id': fresh_id}, 'conflict')
        self.record('success')
        self.refused('owner_ui', {**allow_req, 'failed_at': pms.iso(self.now[0]), 'failure_id': None}, 'conflict')
        assert_clean(self, self.audit(), 'audit')
        assert_clean(self, self.state_files(), 'state')

    def test_legacy_failed_entry_without_marker_is_backward_compatible(self):
        # Existing pre-upgrade store record: last_login failure with no login_retry field at all.
        failed_at = pms.iso(NOW)
        with self.store().writing() as tx:
            entry = tx.partition('prod')['accounts'][self.ids['account']]['history'][0]
            entry['last_login'] = {'at': failed_at, 'outcome': 'failure', 'principal': 'orca_agent'}
            entry.pop('login_retry', None)
            tx.commit()
        self.assertNotIn('login_retry', self.account(self.ids['account'])['history'][0])
        self.assert_guarded_failure()
        allow_req = {'operation': 'pm.write', 'alias': PROD, 'action': 'allow_retry', 'account': self.ids['account'],
                     'entry': self.ids['entry'], 'failed_at': failed_at}
        self.assertTrue(self.call('owner_ui', allow_req)['changed'])
        self.assertFalse(self.call('owner_ui', allow_req)['changed'], 'idempotent for legacy failure')
        self.assertEqual(self.guarded_fill()['value'], PW1)
        self.assert_guarded_failure()
        self.refused('owner_ui', allow_req, 'conflict')
        # Schema rejects invalid login_retry markers.
        base_entry = copy.deepcopy(self.account(self.ids['account'])['history'][1])
        for bad in (
            dict(base_entry, login_retry={'failed_at': failed_at, 'state': 'allowed'}),
            dict(base_entry, last_login={'at': failed_at, 'outcome': 'success', 'principal': 'orca_agent'},
                 login_retry={'failed_at': failed_at, 'state': 'allowed'}),
            dict(base_entry, last_login={'at': failed_at, 'outcome': 'failure', 'principal': 'orca_agent'},
                 login_retry={'failed_at': pms.iso(NOW + 1), 'state': 'allowed'}),
            dict(base_entry, last_login={'at': failed_at, 'outcome': 'failure', 'principal': 'orca_agent'},
                 login_retry={'failed_at': failed_at, 'state': 'bogus'}),
            dict(base_entry, last_login={'at': failed_at, 'outcome': 'failure', 'principal': 'orca_agent'},
                 login_retry={'failed_at': failed_at, 'state': 'allowed', 'id': 'bad'}),
        ):
            with self.subTest(bad=bad.get('login_retry')), self.assertRaises(pms.Invalid):
                pms.validate_entry(bad)


if __name__ == '__main__':
    unittest.main()
