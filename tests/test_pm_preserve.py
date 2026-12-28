"""The Password Manager store's backup lane and its restore (om_pm_preserve, PES #149 R14), mocked.

A temporary folder stands in for /var/lib/om-secrets-broker (a real om_pm_store store with synthetic values) and for
the lane's root-only state; the state repository is a real bare repository with Git LFS over file:// beside a real CE
Hermes preservation on main and a real OM Browser backup on om-browser (test_hermes_preserve.ApplyCase); age, zstd and
tar are real (skipped when absent). Nothing of this machine is read, and no network is used.

What must hold: a plan changes nothing; a backup is refused for a store in a refused state or a broker journal with
an open entry; the store's document is read under the broker's write lock and no plaintext reaches the disk; the
payload lands on its own branch with no history and leaves main and om-browser untouched; backup.json names a
generation only once a fresh clone read it back; the laptop-1 round trip prints the same digest on both sides; a scratch
import verifies in memory and writes nothing; a live import asks the owner's word, keeps a rollback copy, refuses when
the store changed meanwhile, and restores a fresh copy exactly; the transport key goes after any apply that decrypted.

Values are synthetic and carry a token (sntl-...) a scan finds wherever no value may go.
"""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid
from unittest.mock import patch

import support  # noqa: F401  (first: kit/lib on the path, pwd and the network guarded)
import om_browser_preserve as P
import om_hermes_paths as hp
import om_hermes_preserve as pr
import om_manage
import om_password_manager as pm
import om_pm_api as api
import om_pm_preserve as X
import om_pm_store as pms
import test_browser_preserve as browser_tests
import test_hermes_preserve as hermes_tests
from omctl import model

AGE = all(shutil.which(t) for t in ('age', 'age-keygen', 'zstd'))
LFS = bool(shutil.which('git-lfs'))
TOOL_ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
NOW = 1_790_000_000.0
PW1 = 'P@ss-1 sntl-bk1 é'
PW2 = 'sntl-bk2 second'
PW3 = 'sntl-bk3 dev'
NOTE = 'line one\nsntl-bknote\nline three'
SEED = 'JBSWY3DPEHPK3PXPSNTLBKSEED234567'
VALUES = (PW1, PW2, PW3, NOTE, SEED)
TOKENS = ('sntl-bk1', 'sntl-bk2', 'sntl-bk3', 'sntl-bknote', SEED)

#: While a list, every path this process opens for writing, however it opens it: an audit hook sees them all, also a
#: file written and removed again before a scan could find it.
WRITES = None
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _audit(event, args):
    if event == 'open' and WRITES is not None and isinstance(args[0], (str, bytes, os.PathLike)):
        path, mode, flags = args
        if (isinstance(mode, str) and set(mode) & set('wax+')) or (isinstance(flags, int) and flags & WRITING):
            WRITES.append(os.fsdecode(path))


sys.addaudithook(_audit)
#: The real confirmation seam, kept before any test patches it.
ASK_WORD = X.ask_word


class Stdin:
    def __init__(self, tty):
        self.tty = tty

    def isatty(self):
        return self.tty


@contextlib.contextmanager
def writes():
    global WRITES
    seen = []
    WRITES = seen
    try:
        yield seen
    finally:
        WRITES = None


def assert_clean(test, blob, what):
    """No value, in plain text or as base64, in `blob`."""
    text = blob.decode('utf-8', 'replace') if isinstance(blob, bytes) else blob
    for token in TOKENS:
        test.assertNotIn(token, text, what + ' holds a value')
    for value in VALUES:
        test.assertNotIn(api.to_b64(value), text, what + ' holds a value as base64')


def account(path, username, passwords, *, origins, note='', seed=None, partition='prod'):
    a = pms.new_account(account_id=str(uuid.uuid4()), path=path, label='Example', service=path.strip('/').split('/')[1],
                        now=NOW, username=username, site=origins[0], origins=list(origins), totp_seed=seed, note=note)
    for value in passwords:
        pms.add_entry(a, value, source='import', principal='owner', now=NOW)
    pms.validate_account(a, partition)
    return a


def run_main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = X.main(['backup', *argv])
    return code, out.getvalue() + err.getvalue()


class Machine:
    """The broker's state folder with a real store, the lane's root-only state, the owner's recipient and the
    settings, in one temporary folder; the tools run for real and are watched."""

    def __init__(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.t.name)
        self.broker = self.root / 'var/lib/om-secrets-broker'
        self.broker.mkdir(parents=True)
        os.chmod(self.broker, 0o700)
        self.recipient = None
        self.settings = {}
        self.spawned = []
        self.asked = []
        self.answer = X.CONFIRM

    def __enter__(self):
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        e(patch.object(pms, 'STATE', self.broker))
        e(patch.object(pm, 'STATE', self.broker))
        e(patch.object(X, 'STATE', self.root / 'var/lib/om/password-manager'))
        e(patch.object(X, 'require_host'))
        e(patch.object(X, 'om_version', return_value='4.5.0'))
        e(patch.object(X, 'ask_word', side_effect=self.ask_word))
        e(patch.object(X, 'is_root', return_value=True))
        e(patch.object(hp, 'read_settings', side_effect=lambda repos=None: dict(hp.SETTINGS_DEFAULT, **dict(
            {'state_repo': f'{support.c.GITHUB_USER}/private-state', **self.settings}, age_recipient=self.recipient or ''))))
        real_popen, real_run = subprocess.Popen, subprocess.run

        def popen(args, *a, **kw):
            self.spawned.append((list(map(str, args)), None if kw.get('env') is None else dict(kw['env'])))
            return real_popen(args, *a, **kw)

        def run(args, *a, **kw):
            self.spawned.append((list(map(str, args)), None if kw.get('env') is None else dict(kw['env'])))
            return real_run(args, *a, **kw)
        e(patch.object(X.subprocess, 'Popen', side_effect=popen))
        e(patch.object(X.subprocess, 'run', side_effect=run))
        return self

    def __exit__(self, *exc):
        self.stack.close()
        self.t.cleanup()

    def ask_word(self, message):
        self.asked.append(message)
        if self.answer != X.CONFIRM:
            raise X.Refused('Cancelled: the confirmation did not match. Nothing was changed.')

    # fixtures
    def owner_key(self):
        key, self.recipient = browser_tests.owner_key(self.root)
        return key

    def store(self):
        return pms.Store(self.broker, clock=lambda: NOW, lock_seconds=0.3)

    def seed(self):
        """Two prod accounts (one with a history, a note and a TOTP seed) and one dev account: generation 1."""
        accounts = {'prod': [account('/web/example-test/user1/', 'user1', (PW1, PW2), origins=('https://example.test',),
                                     note=NOTE, seed=SEED),
                             account('/web/example-test/user9/', 'user9', (), origins=('https://example.test',))],
                    'dev': [account('/web/localhost/user2/', 'user2', (PW3,), origins=('http://localhost:8080',),
                                    partition='dev')]}
        with self.store().writing(create=True) as tx:
            for name, items in accounts.items():
                for a in items:
                    tx.partition(name)['accounts'][a['id']] = a
                tx.partition(name)['adoption'].update(state='complete', at=pms.iso(NOW))
            tx.commit(force=True)
        self.first = accounts['prod'][0]['id']

    def change(self, label='Changed'):
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][self.first]['label'] = label
            tx.commit()

    def generation(self):
        return self.store().load()['generation']

    def live(self) -> bytes:
        return (self.broker / 'pm' / 'store.json').read_bytes()

    def backed(self):
        path = self.broker / 'pm' / 'backup.json'
        return json.loads(path.read_text()) if path.exists() else None

    def journal(self, *statuses):
        entries = [{'id': uuid.uuid4().hex, 'time': '2026-10-16T05:00:00Z', 'project_id': 'p', 'environment': 'prod',
                    'action': 'set', 'accounts': ['/web/example-test/user1/'], 'field': 'PASSWORD', 'status': status}
                   for status in statuses]
        path = self.broker / 'journal.json'
        path.write_text(json.dumps({'schema_version': 1, 'entries': entries}))
        path.chmod(0o600)

    def backup_file(self) -> pathlib.Path:
        """A payload as backup apply writes it, without the repository: the capture streamed into a folder."""
        folder = self.root / 'backups'
        folder.mkdir(exist_ok=True)
        name = 'b-' + os.urandom(3).hex() + '.tar.zst.age'
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            X.write_payload(fd, name, X.capture(self.store()), self.recipient)
        finally:
            os.close(fd)
        return folder / name

    def workstation_probe(self, backup, identity, recipient) -> pathlib.Path:
        """What Export-BrowserRestore.ps1 -Store password-manager does on laptop-1: decrypt with the owner's identity,
        re-encrypt at once to the transport recipient (in memory here), write the file to copy back."""
        plain = subprocess.run(['age', '-d', '-i', str(identity), str(backup)], capture_output=True, check=True).stdout
        out = self.root / ('password-manager-import-' + os.urandom(3).hex() + '.age')
        out.write_bytes(subprocess.run(['age', '-r', recipient], input=plain, capture_output=True, check=True).stdout)
        return out

    def scan(self, test, skip=()):
        """No value anywhere under the temporary root but the live store (and `skip`)."""
        live = self.broker / 'pm' / 'store.json'
        for path in self.root.rglob('*'):
            if path.is_file() and not path.is_symlink() and path != live and path not in skip:
                assert_clean(test, path.read_bytes(), str(path))


def members(path, identity) -> dict:
    with tarfile.open(fileobj=io.BytesIO(browser_tests.decrypt(path, identity)), mode='r') as tar:
        return {i.name: tar.extractfile(i).read() for i in tar.getmembers()}


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the backup tests')
class CaptureTests(unittest.TestCase):
    """The capture and its stream, without the repository."""

    def setUp(self):
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.key = self.m.owner_key()
        self.m.seed()

    def test_the_stream_holds_the_manifest_then_the_store_exactly(self):
        path = self.m.backup_file()
        self.assertTrue(path.read_bytes().startswith(b'age-encryption.org/v1'))
        got = members(path, self.key)
        self.assertEqual(list(got), [X.MANIFEST, X.MEMBER])
        self.assertEqual(got[X.MEMBER], self.m.live())
        manifest = json.loads(got[X.MANIFEST])
        document = self.m.store().load()
        self.assertEqual((manifest['kind'], manifest['store_id'], manifest['generation'], manifest['store_schema']),
                         (X.KIND, document['store_id'], 1, 1))
        self.assertEqual(manifest['members'], [{'name': 'store.json', 'size': len(self.m.live()),
                                                'sha256': hashlib.sha256(self.m.live()).hexdigest()}])
        self.assertEqual((manifest['accounts'], manifest['entries']), ({'prod': 2, 'dev': 1}, 3))
        assert_clean(self, got[X.MANIFEST], 'the manifest')
        self.assertFalse([p for p in path.parent.iterdir() if p.name.endswith('.part')])

    def test_the_snapshot_and_the_journal_check_are_under_the_brokers_write_lock(self):
        held = []
        real = X.open_journal_entries

        def check():
            # Another opener of write.lock (another broker instance, a CLI write) gets busy meanwhile.
            with self.assertRaises(pm.s.Coded) as e, pms.Store(self.m.broker, lock_seconds=0).locked():
                pass
            held.append(e.exception.code)
            return real()
        with patch.object(X, 'open_journal_entries', side_effect=check):
            X.capture(self.m.store())
        self.assertEqual(held, ['busy'])
        with pms.Store(self.m.broker, lock_seconds=0).locked():
            pass  # released afterwards

    def test_nothing_unencrypted_is_written_and_the_tools_get_nothing_of_a_value(self):
        folder = self.m.root / 'backups'
        folder.mkdir()
        self.m.spawned.clear()
        with writes() as seen:
            made = X.capture(self.m.store())
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                X.write_payload(fd, 'p.tar.zst.age', made, self.m.recipient)
            finally:
                os.close(fd)
        self.assertEqual(seen, [str(self.m.broker / 'write.lock'), 'p.tar.zst.age.part'],
                         'the capture opens the broker\'s lock and writes nothing but the encrypted .part')
        self.assertEqual((self.m.broker / 'write.lock').stat().st_size, 0)
        self.m.scan(self, skip={self.m.root / 'owner.key'})
        self.assertEqual({a[0].rsplit('/', 1)[-1] for a, _ in self.m.spawned}, {'age', 'zstd'})
        for argv, env in self.m.spawned:
            self.assertEqual(env, TOOL_ENV, argv[0] + ' runs in an environment built from nothing')
            assert_clean(self, ' '.join(argv) + json.dumps(env), 'a command line')

    def test_a_failed_stream_leaves_no_file(self):
        folder = self.m.root / 'backups'
        folder.mkdir()
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with patch.object(X, 'program', side_effect=lambda name: '/bin/false' if name == 'age' else name), \
                    self.assertRaisesRegex(X.Refused, 'could not be written'):
                X.write_payload(fd, 'p.tar.zst.age', X.capture(self.m.store()), self.m.recipient)
        finally:
            os.close(fd)
        self.assertEqual(list(folder.iterdir()), [])


class RefusalTests(unittest.TestCase):
    """What a backup refuses before anything is captured; each refusal changes nothing."""

    def setUp(self):
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.m.recipient = 'age1' + 'q' * 58
        e = self.m.stack.enter_context
        e(patch.object(hp, 'DEPLOY_KEY', self.m.root / 'no-deploy-key'))
        self.create = e(patch.object(pr, 'create_deploy_key'))

    def test_a_store_in_a_refused_state_is_refused(self):
        with self.assertRaisesRegex(X.Refused, 'adopt apply'):
            run_main()
        self.m.seed()
        pmdir = self.m.broker / 'pm'
        good = self.m.live()
        cases = {'store_corrupt': lambda: (pmdir / 'store.json').write_bytes(good.replace(b'"Example"', b'"Exampel"')),
                 'store_newer': lambda: (pmdir / 'store.json').write_text(json.dumps(
                     {'format': pms.FORMAT, 'schema_version': 99})),
                 'store_missing': lambda: (pmdir / 'store.json').unlink()}
        words = {'store_corrupt': 'integrity check', 'store_newer': 'newer OS release', 'store_missing': 'is missing'}
        for state, damage in cases.items():
            with self.subTest(state):
                damage()
                if (pmdir / 'store.json').exists():
                    (pmdir / 'store.json').chmod(0o600)
                self.assertEqual(self.m.store().state(), state)
                for argv in ((), ('apply',)):
                    with self.assertRaisesRegex(X.Refused, words[state]):
                        run_main(*argv)
                (pmdir / 'store.json').write_bytes(good)
                (pmdir / 'store.json').chmod(0o600)
        self.assertFalse((pmdir / 'backup.json').exists())
        self.assertFalse(X.records().exists())

    def test_an_open_journal_entry_or_an_unreadable_journal_is_refused(self):
        self.m.seed()
        self.m.journal('applied', 'failed')
        with patch.object(X, 'publish_apply', return_value=0) as publish:
            self.assertEqual(run_main('apply')[0], 1, 'settled entries do not block (the plan stops at the deploy key)')
        publish.assert_not_called()
        self.create.assert_called_once()
        for status in pm.OPEN:
            with self.subTest(status):
                self.m.journal('applied', status)
                with self.assertRaisesRegex(X.Refused, '1 open entry'):
                    run_main('apply')
        (self.m.broker / 'journal.json').write_text('{"not": "a journal"}')
        with self.assertRaisesRegex(X.Refused, 'journal cannot be read'):
            run_main('apply')

    def test_the_journal_is_checked_again_under_the_lock(self):
        self.m.seed()
        st = self.m.store()
        self.m.journal('unknown')
        with self.assertRaisesRegex(X.Refused, 'open entry'):
            X.capture(st)

    def test_a_backup_needs_a_recipient_kept_off_dev(self):
        self.m.seed()
        self.m.recipient = None
        with self.assertRaises(X.Refused) as e:
            run_main()
        self.assertIn('age_recipient', str(e.exception))
        self.assertIn('never only in this Password Manager', str(e.exception))

    def test_no_destination_refuses_before_any_store_or_transport_change(self):
        self.m.settings['state_repo'] = ''
        with patch.object(X, 'store') as store, patch.object(X, 'destroy_transport') as destroy:
            for args in (('apply',), ('restore',), ('restore', '--import-prepare'),
                         ('restore', '--import', 'file', '--target', 'live', 'apply')):
                with self.subTest(args=args), self.assertRaisesRegex(X.Refused, 'state_repo'):
                    run_main(*args)
        store.assert_not_called()
        destroy.assert_not_called()


HOOK = browser_tests.HOOK.replace('refs/heads/om-browser', 'refs/heads/om-password-manager')


@unittest.skipUnless(AGE and LFS, 'age, zstd and git-lfs are needed for the repository tests')
class RepositoryTests(hermes_tests.ApplyCase):
    """The lane on a real bare repository with Git LFS over file://, beside OM Hermes's main and OM Browser's
    om-browser branch."""

    def setUp(self):
        # ApplyCase supplies its own repository literal before Machine can supply our settings.
        validate = hp.validate_settings
        state_repo = support.c.owner_repo('private-state')

        def pm_settings(data, repos=None):
            return validate(dict(data, state_repo=state_repo), repos)

        with patch.object(hp, 'validate_settings', pm_settings):
            super().setUp()
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.key = self.m.owner_key()
        self.m.seed()
        self.m.settings = {'lfs_cap_bytes': 1024 ** 3}
        deploy = self.base / 'deploy_key'
        deploy.write_text('a key file\n')
        e = self.stack.enter_context
        e(patch.object(hp, 'DEPLOY_KEY', deploy))
        e(patch.object(pr, 'private', return_value=True))

    def apply(self):
        repo = self.settings['state_repo']
        return pr.apply(self.settings, {'remote_head': pr.remote_head(repo, 'main')})

    def publish(self):
        return run_main('apply')

    def ref(self, name):
        return self.remote('rev-parse', '--verify', '-q', 'refs/heads/' + name).strip() or None

    def tree(self, ref=X.BRANCH):
        return sorted(self.remote('ls-tree', '-r', '--name-only', ref).split())

    def payloads(self):
        return [n for n in self.tree() if n.endswith('.tar.zst.age')]

    def oid(self, rel, ref=X.BRANCH):
        return self.remote('show', ref + ':' + rel).split('sha256:')[1].split()[0]

    def obj(self, oid):
        return self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid

    def lane_rows(self, kind='backup'):
        return [r for r in X.rows() if r.get('kind') == kind]

    def browser_backup(self):
        """A real OM Browser backup on om-browser, through the browser lane's own command."""
        b = browser_tests.Machine().__enter__()
        self.addCleanup(b.__exit__, None, None, None)
        b.recipient, b.settings = self.m.recipient, self.m.settings
        b.browser()
        code, _ = browser_tests.run_main('backup', 'apply')
        self.assertEqual(code, 0)
        return b

    def hook(self, on=True):
        path = self.bare / 'hooks/pre-receive'
        if on:
            path.write_text(HOOK)
            path.chmod(0o755)
        else:
            path.unlink()

    def test_the_plan_names_the_branch_the_generation_and_changes_nothing(self):
        with writes() as seen:
            code, out = run_main()
        self.assertEqual(code, 0)
        for words in (f'to {support.c.GITHUB_USER}/private-state, branch om-password-manager', 'at generation 1: 3 accounts (prod 2, dev 1), '
                      '3 passwords', 'never (no verified backup of this store)', 'a new branch', '(private)',
                      'main (OM Hermes) and om-browser are never touched', 'GitHub meters LFS storage',
                      'Run sudo omctl secrets backup apply'):
            self.assertIn(words, out)
        self.assertIsNone(self.ref(X.BRANCH))
        self.assertFalse([p for p in seen if 'known_hosts' not in p], seen)
        self.assertIsNone(self.m.backed())
        assert_clean(self, out, 'the plan')

    def test_a_backup_lands_on_its_own_branch_leaves_main_and_om_browser_alone_and_is_counted(self):
        self.assertEqual(self.apply(), 0)
        self.browser_backup()
        main, browser = self.ref('main'), self.ref('om-browser')
        browser_tree = self.tree('om-browser')
        before = self.m.live()
        code, out = self.publish()
        self.assertEqual(code, 0, out)
        self.assertEqual((self.ref('main'), self.ref('om-browser')), (main, browser), 'main and om-browser untouched')
        self.assertEqual(self.tree('om-browser'), browser_tree)
        [payload] = self.payloads()
        stamp = pathlib.PurePosixPath(payload).name[:-len('.tar.zst.age')]
        self.assertRegex(stamp, r'^\d{8}T\d{6}Z$')
        self.assertEqual(self.tree(), ['om-password-manager/.gitattributes', 'om-password-manager/README.md',
                                       'om-password-manager/payload/' + stamp + '.json', payload])
        self.assertEqual(self.remote('rev-list', '--count', X.BRANCH).strip(), '1', 'a branch with no other history')
        self.assertEqual(self.remote('show', X.BRANCH + ':om-password-manager/.gitattributes'), P.LFS_ATTRIBUTES)
        oid = self.oid(payload)
        sidecar = json.loads(self.remote('show', X.BRANCH + ':om-password-manager/payload/' + stamp + '.json'))
        self.assertEqual(set(sidecar), {'schema', 'kind', 'created_at', 'om_version', 'generation', 'store_schema',
                                        'accounts', 'entries', 'members', 'bytes', 'encrypted_bytes', 'sha256'},
                         'numbers only: no id, path, name or recipient')
        self.assertEqual((sidecar['sha256'], sidecar['encrypted_bytes'], sidecar['generation'], sidecar['accounts']),
                         (oid, self.obj(oid).stat().st_size, 1, {'prod': 2, 'dev': 1}))
        self.assertEqual(hashlib.sha256(self.obj(oid).read_bytes()).hexdigest(), oid)
        got = members(self.obj(oid), self.key)
        self.assertEqual(got[X.MEMBER], before, 'the published store is the live store, byte for byte')
        # Every lane is metered as one: Hermes's accounting counts this payload too.
        pr.checkout('r', 'main')
        self.assertIn(oid, pr.pointer_sizes('r'))
        # backup.json, written only after the read-back: the store counts no change.
        backed = self.m.backed()
        self.assertEqual(backed, {'schema_version': 1, 'store_id': self.m.store().load()['store_id'], 'generation': 1,
                                  'repo': f'{support.c.GITHUB_USER}/private-state', 'branch': 'om-password-manager',
                                  'at': backed['at'], 'commit': self.ref(X.BRANCH), 'sha256': oid})
        self.assertEqual(stat.S_IMODE((self.m.broker / 'pm/backup.json').stat().st_mode), 0o600)
        self.assertEqual(self.m.store().backup_state(1, self.m.store().load()['store_id'])['pending_changes'], 0)
        self.assertEqual(X.status()['pending_changes'], 0)
        row = self.lane_rows()[-1]
        self.assertEqual((row['result'], row['commit'], row['generation'], row['sha256']),
                         ('published', self.ref(X.BRANCH), 1, oid))
        self.assertFalse(X.pending_path().exists())
        self.assertFalse((X.repo_dir() / payload).exists(), 'the local copy goes once it is read back')
        self.assertIn('SHA-256 ' + oid, out)
        audit = [e for e in self.m.store().audit_entries() if e.get('op') == 'pm.backup']
        self.assertEqual(sorted(e['partition'] for e in audit), ['dev', 'prod'])
        # Every place but the live store: no value, in the repository, the checkouts, the records or the output.
        assert_clean(self, out + self.remote('log', '--format=%B', X.BRANCH), 'the output and the commit')
        for path in [*self.base.rglob('*'), *X.repo_dir().rglob('*')]:
            if path.is_file() and not path.is_symlink():
                assert_clean(self, path.read_bytes(), str(path))
        self.m.scan(self, skip={self.m.root / 'owner.key'})
        # Two changes, then a second backup: on top of the first, counted from its generation.
        self.m.change('one')
        self.m.change('two')
        own = self.m.store().load()['store_id']
        self.assertEqual((X.status()['pending_changes'], self.m.store().backup_state(3, own)['pending_changes']), (2, 2))
        first = self.ref(X.BRANCH)
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(self.remote('rev-parse', X.BRANCH + '~1').strip(), first)
        self.assertEqual(len(self.payloads()), 2)
        self.assertEqual((self.m.backed()['generation'], X.status()['pending_changes']), (3, 0))
        self.assertEqual((self.ref('main'), self.ref('om-browser')), (main, browser))

    def test_the_backup_writes_no_plaintext_anywhere(self):
        with writes() as seen:
            code, out = self.publish()
        self.assertEqual(code, 0, out)
        pmdir = str(self.m.broker / 'pm') + '/'
        broker = [p for p in seen if p.startswith(str(self.m.broker))]
        self.assertTrue(all(p.startswith(pmdir + '.backup.') or p in (pmdir + 'audit.jsonl', str(self.m.broker)
                                                                       + '/write.lock') for p in broker), broker)
        self.assertNotIn(pmdir + 'store.json', seen, 'a backup never writes the store')
        payload = [p for p in seen if p.endswith('.tar.zst.age.part')]
        self.assertEqual(len(payload), 1)
        for path in seen:
            if os.path.isfile(path):
                assert_clean(self, pathlib.Path(path).read_bytes(), path)

    def switch_repository(self):
        self.bare = self.base / 'second.git'
        shutil.copytree(self._bare_template, self.bare)
        self.m.settings['state_repo'] = f'{support.c.GITHUB_USER}/second'
        url = self.bare.as_uri()
        config = pr.lfs_config
        self.stack.enter_context(patch.object(pr, 'remote_url', return_value=url))
        self.stack.enter_context(patch.object(pr, 'lfs_config', side_effect=lambda repo: [
            'lfs.url=' + url if arg.startswith('lfs.url=') else arg for arg in config(repo)]))

    def test_switch_keeps_the_old_checkout_and_needs_a_first_backup(self):
        self.assertEqual(self.publish()[0], 0)
        old = self.ref(X.BRANCH)
        self.switch_repository()
        self.assertIsNone(X.status()['last_backup'])
        self.assertIsNone(X.status()['backed_up'])
        self.assertIsNone(self.m.store().backup_state(1, self.m.backed()['store_id'])['pending_changes'])
        self.assertNotIn('apply publishes nothing', run_main()[1])
        with self.assertRaisesRegex(X.Refused, 'inspect'):
            run_main('restore')
        with self.assertRaisesRegex(X.Refused, 'inspect'):
            self.publish()
        self.assertIsNone(self.ref(X.BRANCH))
        self.assertEqual(P.local_head('r', X.repo_dir(), X.lane()), old)
        with patch.object(X, 'repo_dir', return_value=self.base / 'fresh'):
            self.assertEqual(self.publish()[0], 0)
        self.assertNotEqual(self.ref(X.BRANCH), old)
        self.assertEqual(self.remote('rev-list', '--count', X.BRANCH).strip(), '1')
        self.assertEqual(self.m.backed()['commit'], self.ref(X.BRANCH))

    def test_an_unbound_receipt_is_explained_and_replaced_only_by_apply(self):
        self.assertEqual(self.publish()[0], 0)
        path = self.m.broker / 'pm/backup.json'
        doc = self.m.backed()
        for key in ('repo', 'branch'):
            doc.pop(key, None)
        path.write_text(json.dumps(doc))
        self.assertIn('not bound', X.status()['backup_warning'])
        self.assertIn('not bound', run_main()[1])
        self.assertEqual(self.m.backed(), doc)
        self.assertEqual(self.publish()[0], 0)
        self.assertNotEqual(self.m.backed()['commit'], doc['commit'])
        self.assertIn('Nothing changed', self.publish()[1])

    def test_pending_publish_cannot_follow_a_repository_switch(self):
        self.hook()
        with self.assertRaisesRegex(X.Refused, 'GH006'):
            self.publish()
        pending = X.pending_path().read_bytes()
        self.switch_repository()
        with patch.object(X, 'repo_dir', return_value=self.base / 'fresh'):
            with self.assertRaisesRegex(X.Refused, 'inspect'):
                self.publish()
        self.assertEqual(X.pending_path().read_bytes(), pending)
        self.assertIsNone(self.ref(X.BRANCH))

    def test_a_partial_receipt_is_not_proof(self):
        self.assertEqual(self.publish()[0], 0)
        doc = self.m.backed()
        path = self.m.broker / 'pm/backup.json'
        for key in ('commit', 'sha256'):
            path.write_text(json.dumps({k: v for k, v in doc.items() if k != key}))
            self.assertNotIn('apply publishes nothing', run_main()[1])
            self.assertIsNone(X.status()['backed_up'])

    def test_a_pointer_without_its_record_cannot_skip_publication(self):
        self.assertEqual(self.publish()[0], 0)
        [payload] = self.payloads()
        repo, folder = self.m.backed()['repo'], X.repo_dir()
        pr.git(repo, folder, 'rm', payload.replace('.tar.zst.age', '.json'))
        pr.git(repo, folder, 'commit', '-qm', 'Remove the record')
        pr.git(repo, folder, 'push', 'origin', X.BRANCH)
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(len(self.payloads()), 2)

    def test_a_commit_on_another_branch_is_not_a_current_backup(self):
        self.assertEqual(self.publish()[0], 0)
        old = self.ref(X.BRANCH)
        self.remote('update-ref', 'refs/heads/other', old)
        self.remote('update-ref', '-d', 'refs/heads/' + X.BRANCH)
        with patch.object(X, 'repo_dir', return_value=self.base / 'fresh'):
            self.assertNotIn('apply publishes nothing', run_main()[1])
            self.assertEqual(self.publish()[0], 0)
        self.assertNotEqual(self.ref(X.BRANCH), old)
        self.assertEqual(self.ref('other'), old)
        self.assertEqual(self.remote('rev-list', '--count', X.BRANCH).strip(), '1')

    def test_nothing_changed_publishes_nothing(self):
        self.assertEqual(self.publish()[0], 0)
        head = self.ref(X.BRANCH)
        code, out = run_main()
        self.assertIn('0 changes since', out)
        self.assertIn('apply publishes nothing', out)
        code, out = self.publish()
        self.assertEqual(code, 0)
        self.assertIn('Nothing changed since the last verified backup (generation 1)', out)
        self.assertEqual(self.ref(X.BRANCH), head)

    def restore_object(self, oid):
        run_main('restore', '--import-prepare')
        path = self.m.workstation_probe(self.obj(oid), self.key, X.transport()['recipient'])
        self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)

    def test_backup_finishing_during_same_generation_restore_keeps_the_restored_count(self):
        self.assertEqual(self.publish()[0], 0)
        original = self.m.backed()['sha256']
        self.m.change('File only')
        imported = self.m.backup_file()
        expected = self.m.live()
        self.restore_object(original)
        self.m.change('Being published')
        self.assertEqual(self.m.generation(), 2)

        def restore():
            run_main('restore', '--import-prepare')
            path = self.m.workstation_probe(imported, self.key, X.transport()['recipient'])
            self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)

        # Pause publication after the live comparison. A separate opener either restores
        # now or hits the broker lock and retries as soon as publication finishes.
        write = X.write_backed_up
        deferred = False

        def overlap(st, store_id, generation, commit, sha256, *, repo):
            nonlocal deferred
            if commit:
                with patch.object(X, 'store', return_value=pms.Store(self.m.broker, lock_seconds=0)):
                    try:
                        restore()
                    except X.Refused as error:
                        self.assertIn('(busy)', str(error))
                        deferred = True
            write(st, store_id, generation, commit, sha256, repo=repo)

        with patch.object(X, 'write_backed_up', overlap):
            self.assertEqual(self.publish()[0], 0)
        if deferred:
            restore()
        self.assertEqual(self.m.live(), expected)
        receipt = self.m.backed()
        self.assertEqual((receipt['generation'], receipt['commit'], receipt['sha256']), (2, None, None))
        status = X.status()
        self.assertIsNone(status['backed_up'])
        self.assertEqual(status['pending_changes'], 0)
        self.assertEqual(status['backup_warning'], pms.RESTORE_WARNING)
        previous = self.ref(X.BRANCH)
        self.assertEqual(self.publish()[0], 0)
        self.assertNotEqual(self.ref(X.BRANCH), previous)
        self.assertEqual(members(self.obj(self.m.backed()['sha256']), self.key)[X.MEMBER], expected)
        self.assertNotIn('backup_warning', X.status())

    def test_retry_after_restore_does_not_skip_a_different_snapshot_of_the_same_generation(self):
        self.assertEqual(self.publish()[0], 0)
        original = self.oid(self.payloads()[0])
        self.m.change('First change')
        with patch.object(pr, 'readback', side_effect=pr.Refused('offline')), self.assertRaises(X.Unverified):
            self.publish()
        interrupted = self.ref(X.BRANCH)
        self.restore_object(original)
        self.m.change('Different change')
        self.assertEqual(self.m.generation(), 2)
        self.assertEqual(self.publish()[0], 0)
        self.assertNotEqual(self.ref(X.BRANCH), interrupted)
        latest = self.m.backed()['sha256']
        self.assertEqual(members(self.obj(latest), self.key)[X.MEMBER], self.m.live())
        self.assertIn('Nothing changed', self.publish()[1])

    def test_snapshot_proof_stays_in_the_private_commit_record(self):
        digest = hashlib.sha256(self.m.live()).hexdigest()
        code, out = self.publish()
        self.assertEqual(code, 0)
        st = X.records().stat()
        self.assertEqual((st.st_uid, stat.S_IMODE(st.st_mode)), (os.geteuid(), 0o600))
        self.assertEqual(self.lane_rows('commit')[0]['store_sha256'], digest)
        public = out + self.remote('log', '--format=%B', X.BRANCH)
        public += ''.join(self.remote('show', X.BRANCH + ':' + path) for path in self.tree())
        self.assertNotIn(digest, public + json.dumps([self.m.backed(), X.status(), list(self.m.store().audit_entries())]))
        rows = X.rows()
        for row in rows:
            row.pop('store_sha256', None)
        X.records().write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(len(self.payloads()), 2)

    def test_restoring_an_earlier_snapshot_with_the_same_generation_selects_its_own_commit(self):
        self.assertEqual(self.publish()[0], 0)
        original = self.m.backed()['sha256']
        self.m.change('Before restore')
        self.assertEqual(self.publish()[0], 0)
        first = self.m.backed()
        self.restore_object(original)
        self.m.change('After restore')
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(self.m.backed()['generation'], first['generation'])
        self.assertNotEqual(self.m.backed()['commit'], first['commit'])
        self.restore_object(first['sha256'])
        self.assertEqual(self.m.backed()['commit'], first['commit'])

    def test_restored_file_counts_changes_without_claiming_a_destination_backup(self):
        self.assertEqual(self.publish()[0], 0)
        oid = self.oid(self.payloads()[0])
        original = self.obj(oid)
        self.m.change()
        self.switch_repository()
        run_main('restore', '--import-prepare')
        path = self.m.workstation_probe(original, self.key, X.transport()['recipient'])
        self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
        self.m.change('After restore')
        status = X.status()
        self.assertIsNone(status['backed_up'])
        self.assertEqual(status['pending_changes'], 1)
        self.assertIn('No verified backup', status['backup_warning'])
        plan = run_main()[1]
        self.assertIn('No verified backup', plan)
        self.assertNotIn('Last backup        generation', plan)
        with patch.object(X, 'repo_dir', return_value=self.base / 'fresh'):
            self.assertEqual(self.publish()[0], 0)
        self.assertNotIn('backup_warning', X.status())

    def test_an_unverified_publish_does_not_count_and_the_next_backup_finishes_it(self):
        real = pr.readback
        with patch.object(pr, 'readback', side_effect=pr.Refused('the network went away')), \
                self.assertRaisesRegex(X.Unverified, 'not reported as a verified backup') as e:
            self.publish()
        self.assertNotIsInstance(e.exception, model.Refused, 'published but unverified is an error, not a refusal')
        landed = self.ref(X.BRANCH)
        self.assertTrue(landed)
        self.assertIsNone(self.m.backed(), 'an unverified publish does not count as backed up')
        self.assertIsNone(X.status()['pending_changes'])
        self.assertEqual(self.lane_rows()[-1]['result'], 'unverified')
        self.assertTrue(X.pending_path().exists())
        with patch.object(pr, 'readback', side_effect=real):
            code, out = self.publish()
        self.assertEqual(code, 0)
        self.assertIn('Reading back ' + landed[:12], out)
        self.assertIn('Nothing changed since the last verified backup', out)
        self.assertEqual((self.m.backed()['commit'], self.m.backed()['generation']), (landed, 1))
        self.assertEqual(len(self.payloads()), 1)

    def test_a_rejected_push_says_why_and_is_published_first_once_accepted(self):
        self.hook()
        with self.assertRaisesRegex(X.Refused, 'GH006') as e:
            self.publish()
        self.assertIn('branch protection', str(e.exception))
        self.assertIsNone(self.ref(X.BRANCH))
        self.assertIsNone(self.m.backed())
        waiting = P.local_head('r', X.repo_dir(), X.lane())
        self.assertTrue(waiting)
        self.hook(False)
        self.m.change()
        code, out = self.publish()
        self.assertEqual(code, 0)
        self.assertIn('Publishing the backup an earlier backup apply committed but did not publish (' + waiting[:12], out)
        self.assertEqual(self.remote('rev-parse', X.BRANCH + '~1').strip(), waiting)
        self.assertEqual(len(self.payloads()), 2, 'the waiting generation 1, then generation 2')
        self.assertEqual((self.m.backed()['generation'], self.m.backed()['commit']), (2, self.ref(X.BRANCH)))
        self.assertEqual([r.get('reconciled') for r in self.lane_rows() if r['result'] == 'published'], [True, None])
        audit = [entry for entry in self.m.store().audit_entries() if entry.get('op') == 'pm.backup']
        self.assertEqual(sorted(entry['partition'] for entry in audit), ['dev', 'dev', 'prod', 'prod'])
        self.assertTrue(all(entry['action'] == 'backup' and entry['outcome'] == 'ok' for entry in audit))

    def test_the_cap_is_shared_and_om_hermes_keeps_its_reserve(self):
        self.assertEqual(self.apply(), 0)
        hermes = sum(pr.commit_objects('r', 'main').values())
        pr.checkout('r', 'main')
        self.m.settings = {'lfs_cap_bytes': pr.lfs_usage('r')['total'] + 2 * hermes}
        with self.assertRaisesRegex(X.Refused, 'kept for OM Hermes'):
            self.publish()
        self.assertIsNone(self.ref(X.BRANCH), 'nothing was pushed')
        self.assertIsNone(P.local_head('r', X.repo_dir(), X.lane()), 'no commit waits')
        self.assertIsNone(self.m.backed())

    def test_no_cap_or_no_deploy_key_publishes_nothing(self):
        self.m.settings = {'lfs_cap_bytes': None}
        code, out = run_main()
        self.assertEqual(code, 1)
        self.assertIn('✕ lfs_cap_bytes is not set', out)
        with self.assertRaisesRegex(X.Refused, 'nothing was captured'):
            self.publish()
        self.m.settings = {'lfs_cap_bytes': 1024 ** 3}
        hp.DEPLOY_KEY.unlink()
        with patch.object(pr, 'create_deploy_key') as create:
            self.assertEqual(self.publish()[0], 1)
        self.assertEqual(create.call_args.kwargs['rerun'], 'sudo omctl secrets backup apply')
        self.assertIsNone(self.ref(X.BRANCH))

    def test_hermes_and_the_browser_lane_never_read_this_lane(self):
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.publish()[0], 0)
        oid = self.oid(self.payloads()[0])
        fetched, real = [], shutil.rmtree

        def rmtree(path, *a, **k):
            objects = pathlib.Path(path) / 'c/.git/lfs/objects'
            if objects.is_dir():
                fetched.extend(p.name for p in objects.rglob('*') if p.is_file())
            return real(path, *a, **k)
        with patch.object(pr.shutil, 'rmtree', rmtree):
            pr.readback('r', self.head())
        self.assertNotIn(oid, fetched)
        browser = self.base / 'browser-checkout'
        pr.checkout('r', 'om-browser', browser)
        self.assertEqual(P.published_backups('r', browser), [])
        self.change()
        self.assertEqual(self.apply(), 0)
        self.assertFalse([n for n in self.remote('ls-tree', '-r', '--name-only', 'main').split() if X.FOLDER in n])

    def test_restore_lists_the_published_backups_and_the_workstation_steps(self):
        with self.assertRaisesRegex(X.Refused, 'No Password Manager backup is published'):
            run_main('restore')
        self.assertEqual(self.publish()[0], 0)
        self.m.change()
        with patch.object(X.time, 'gmtime', return_value=X.time.gmtime(X.time.time() + 5)):
            self.assertEqual(self.publish()[0], 0)
        first, newest = sorted(pathlib.PurePosixPath(n).name for n in self.payloads())
        code, out = run_main('restore')
        self.assertEqual(code, 0)
        self.assertIn('→ ' + newest, out)
        self.assertIn('  ' + first, out)
        self.assertIn('generation 2, 3 accounts', out)
        self.assertIn('Export-BrowserRestore.ps1 -Store password-manager -Recipient', out)
        self.assertNotIn('-Payload', out)
        self.assertIn('-Payload ' + first, run_main('restore', '--payload', first)[1])
        with self.assertRaisesRegex(X.Refused, 'needs the owner-side re-encryption'):
            run_main('restore', 'apply')
        with self.assertRaisesRegex(X.Refused, 'is not on om-password-manager'):
            run_main('restore', '--payload', '20000101T000000Z.tar.zst.age')

    def test_the_workstation_round_trip_from_the_branch_prints_the_same_digest_and_restores_a_fresh_copy_exactly(self):
        """PoD#16: published encrypted, re-encrypted on laptop-1, restored on a fresh copy, an exact match."""
        self.assertEqual(self.publish()[0], 0)
        published = self.m.live()
        [payload] = self.payloads()
        oid = self.oid(payload)
        sidecar = json.loads(self.remote('show', X.BRANCH + ':' + payload.replace('.tar.zst.age', '.json')))
        # The laptop-1 checks: the record's sha256, the LFS oid and the fetched object's hash agree.
        self.assertEqual((sidecar['sha256'], hashlib.sha256(self.obj(oid).read_bytes()).hexdigest()), (oid, oid))
        run_main('restore', '--import-prepare')
        path = self.m.workstation_probe(self.obj(oid), self.key, X.transport()['recipient'])
        workstation_digest = hashlib.sha256(path.read_bytes()).hexdigest()   # what the script prints as IMPORT SHA-256
        # A fresh copy: the broker's folder holds no store at all.
        shutil.rmtree(self.m.broker / 'pm')
        code, out = run_main('restore', '--import', str(path), '--target', 'scratch')
        self.assertEqual(code, 0)
        self.assertIn('Import SHA-256       ' + workstation_digest, out)
        self.assertIn('i live', out)
        code, out = run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(code, 0, out)
        self.assertIn('Import SHA-256       ' + workstation_digest, out)
        self.assertEqual(self.m.live(), published, 'restored byte for byte')
        self.assertEqual(self.m.store().state(), 'ok')
        self.assertTrue((self.m.broker / 'pm/initialized').exists())
        self.assertEqual(stat.S_IMODE((self.m.broker / 'pm/store.json').stat().st_mode), 0o600)
        self.assertEqual((self.m.backed()['generation'], self.m.backed()['commit'], self.m.backed()['sha256']),
                         (1, self.ref(X.BRANCH), oid), 'the restored generation is the published one')
        self.assertEqual(self.m.store().backup_state(1, self.m.store().load()['store_id'])['pending_changes'], 0)
        self.assertIn('There was no previous store to keep', out)
        self.assertFalse(X.transport_dir().joinpath('transport.key').exists())
        assert_clean(self, out, 'the output')


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the restore tests')
class RestoreTests(unittest.TestCase):
    """A backup written as backup apply writes it; the laptop-1 step re-encrypts it to the transport key; import here."""

    def setUp(self):
        self.m = Machine().__enter__()
        self.addCleanup(self.m.__exit__, None, None, None)
        self.key = self.m.owner_key()
        self.m.seed()
        self.backup = self.m.backup_file()
        self.backed_up = self.m.live()

    def prepare(self):
        code, out = run_main('restore', '--import-prepare')
        self.assertEqual(code, 0)
        return X.transport()['recipient'], out

    def imported(self, backup=None):
        recipient, _ = self.prepare()
        return self.m.workstation_probe(backup or self.backup, self.key, recipient)

    def key_kept(self):
        return (X.transport_dir() / 'transport.key').exists()

    def rollbacks(self):
        root = X.rollback_root()
        return sorted(root.iterdir()) if root.is_dir() else []

    def test_restore_holds_the_store_lock_through_receipt_replacement(self):
        self.m.change()
        write = X.write_backed_up

        def observe(*args, **kwargs):
            with self.assertRaises(pm.s.Coded) as error, pms.Store(self.m.broker, lock_seconds=0).locked():
                pass
            self.assertEqual(error.exception.code, 'busy')
            write(*args, **kwargs)

        with patch.object(X, 'write_backed_up', side_effect=observe) as receipt:
            self.assertEqual(run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')[0], 0)
        receipt.assert_called_once()

    def test_import_prepare_keeps_the_key_root_only_and_prints_only_its_recipient(self):
        recipient, out = self.prepare()
        folder = X.transport_dir()
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((folder / 'transport.key').stat().st_mode), 0o600)
        self.assertIn(recipient, out)
        self.assertNotIn('AGE-SECRET-KEY', out)
        self.assertIn('Export-BrowserRestore.ps1 -Store password-manager -Recipient ' + recipient, out)
        self.assertIn('sudo omctl secrets backup restore --import <file> --target scratch', out)
        self.assertEqual(self.prepare()[1].count('Destroyed the earlier transport key'), 1)

    def test_an_expired_or_missing_key_is_refused_and_destroyed(self):
        path = self.imported()
        meta = json.loads((X.transport_dir() / 'transport.json').read_text())
        meta['created'] -= X.TRANSPORT_TTL + 60
        (X.transport_dir() / 'transport.json').write_text(json.dumps(meta))
        with self.assertRaisesRegex(X.Refused, 'expired or malformed'):
            run_main('restore', '--import', str(path), '--target', 'scratch')
        self.assertFalse(self.key_kept())
        with self.assertRaisesRegex(X.Refused, 'No transport key is prepared'):
            run_main('restore', '--import', str(path), '--target', 'scratch')

    def test_a_scratch_preview_verifies_in_memory_writes_nothing_and_keeps_the_key(self):
        path = self.imported()
        with writes() as seen:
            code, out = run_main('restore', '--import', str(path), '--target', 'scratch')
        self.assertEqual(code, 0)
        self.assertEqual(seen, [], 'the decrypted store stays in memory')
        self.assertIn('Import SHA-256       ' + hashlib.sha256(path.read_bytes()).hexdigest(), out)
        for check in ('members', 'integrity', 'identity'):
            self.assertRegex(out, '✓ ' + check)
        self.assertIn('✓ live               identical to the live store at generation 1', out)
        self.assertTrue(self.key_kept(), 'a preview keeps the key')
        assert_clean(self, out, 'the output')

    def test_a_scratch_apply_records_the_verdict_only_and_destroys_the_key(self):
        path = self.imported()
        with writes() as seen:
            code, out = run_main('restore', '--import', str(path), '--target', 'scratch', 'apply')
        self.assertEqual(code, 0)
        self.assertEqual(set(seen), {str(X.records())}, 'the verdict is all that is written')
        self.assertIn('Nothing was written: the decrypted store stayed in memory', out)
        row = X.rows()[-1]
        self.assertEqual((row['kind'], row['target'], row['result'], row['generation']), ('import', 'scratch',
                                                                                         'verified', 1))
        self.assertFalse(self.key_kept())
        self.assertIn('Destroyed the transport key', out)
        self.assertEqual(self.m.live(), self.backed_up)
        self.m.scan(self, skip={self.m.root / 'owner.key'})

    def test_a_scratch_import_of_another_generation_says_how_it_differs(self):
        self.m.change()
        self.m.change('again')
        out = run_main('restore', '--import', str(self.imported()), '--target', 'scratch')[1]
        self.assertIn('! live               the live store is 2 changes ahead (generation 3)', out)
        with self.m.store().writing() as tx:
            tx.store_id = str(uuid.uuid4())
            tx.commit(force=True)
        out = run_main('restore', '--import', str(self.imported()), '--target', 'scratch')[1]
        self.assertIn('the live store is another store', out)

    def test_a_live_import_when_the_live_store_is_ahead_asks_the_word_and_keeps_a_rollback_copy(self):
        self.m.change()
        self.m.change('again')
        ahead = self.m.live()
        path = self.imported()
        code, out = run_main('restore', '--import', str(path), '--target', 'live')
        self.assertEqual(code, 0)
        self.assertIn('2 changes ahead', out)
        self.assertIn('Applying asks ' + X.CONFIRM, out)
        self.assertEqual(self.m.asked, [], 'a preview asks nothing')
        # Declined: refused, nothing changed, and the key that decrypted for an apply is gone.
        self.m.answer = 'no'
        with self.assertRaisesRegex(X.Refused, 'Cancelled'):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(self.m.live(), ahead)
        self.assertEqual(self.rollbacks(), [])
        self.assertFalse(self.key_kept())
        self.assertIn('2 changes AHEAD of this backup', self.m.asked[-1])
        # Confirmed: the live store is copied aside first, then replaced.
        self.m.answer = X.CONFIRM
        code, out = run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.m.live(), self.backed_up)
        [rollback] = self.rollbacks()
        self.assertEqual((rollback / 'store.json').read_bytes(), ahead, 'the replaced store is kept whole')
        self.assertEqual(stat.S_IMODE(rollback.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((rollback / 'store.json').stat().st_mode), 0o600)
        self.assertEqual(self.m.store().load()['generation'], 1)
        self.assertEqual((self.m.backed()['generation'], self.m.backed()['commit']), (1, None),
                         'counted from the restored generation; no published commit is known for a file backup')
        self.assertEqual(self.m.store().backup_state(1, self.m.store().load()['store_id'])['pending_changes'], 0)
        self.m.change()
        self.assertEqual(X.status()['pending_changes'], 1, 'a write after the restore is a change not backed up')
        self.assertEqual(X.rows()[-1]['result'], 'restored')
        self.assertEqual(sorted(e['partition'] for e in self.m.store().audit_entries()
                                if e.get('op') == 'pm.backup' and e.get('action') == 'restore'), ['dev', 'prod'])
        self.assertFalse(list((self.m.broker / 'pm').glob('.store.*.tmp')))
        # A second restore keeps the first rollback: nothing is ever deleted.
        run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')
        self.assertEqual(len(self.rollbacks()), 2)

    def test_a_store_that_changed_while_the_owner_confirmed_is_not_replaced(self):
        path = self.imported()
        self.m.change()
        changed = []

        def meanwhile(message):
            self.m.change('meanwhile')
            changed.append(self.m.live())
        with patch.object(X, 'ask_word', side_effect=meanwhile), \
                self.assertRaisesRegex(X.Refused, 'changed while you confirmed'):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual(self.m.live(), changed[0])
        self.assertEqual(self.rollbacks(), [])
        self.assertFalse(self.key_kept())

    def test_an_identical_live_store_is_left_as_it_is(self):
        code, out = run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('identical to this backup at generation 1; nothing was changed', out)
        self.assertEqual(self.m.asked, [])
        self.assertEqual(self.rollbacks(), [])

    def test_a_corrupt_live_store_is_restored_and_kept_as_it_was(self):
        bad = self.backed_up.replace(b'"Example"', b'"Exampel"')
        (self.m.broker / 'pm/store.json').write_bytes(bad)
        path = self.imported()
        out = run_main('restore', '--import', str(path), '--target', 'live')[1]
        self.assertIn('i live               the live store is store_corrupt', out)
        self.assertEqual(run_main('restore', '--import', str(path), '--target', 'live', 'apply')[0], 0)
        self.assertEqual(self.m.live(), self.backed_up)
        [rollback] = self.rollbacks()
        self.assertEqual((rollback / 'store.json').read_bytes(), bad)

    def test_a_newer_or_unsafe_live_store_is_refused_before_the_question(self):
        newer = json.dumps({'format': pms.FORMAT, 'schema_version': 99}).encode()
        (self.m.broker / 'pm/store.json').write_bytes(newer)
        path = self.imported()
        out = run_main('restore', '--import', str(path), '--target', 'live')[1]
        self.assertIn('! Before applying: the live store is from a newer OS release', out)
        with self.assertRaisesRegex(X.Refused, 'newer OS release'):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertEqual((self.m.asked, self.m.live(), self.rollbacks()), ([], newer, []))

    def test_a_failure_while_replacing_leaves_the_live_store_and_its_copy(self):
        self.m.change()
        live = self.m.live()
        with patch.object(X, 'replace_store', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaises(OSError):
            run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')
        self.assertEqual(self.m.live(), live)
        [rollback] = self.rollbacks()
        self.assertEqual((rollback / 'store.json').read_bytes(), live)
        self.assertEqual((X.rows()[-1]['kind'], X.rows()[-1]['result']), ('restore', 'failed'))
        # A restored store that does not read back as written puts the previous one back.
        real = X.replace_store
        calls = []

        def torn(folder, data):
            calls.append(len(data))
            real(folder, data[:-2] if len(calls) == 1 else data)
        with patch.object(X, 'replace_store', side_effect=torn), \
                self.assertRaisesRegex(ValueError, 'previous store was put back'):
            run_main('restore', '--import', str(self.imported()), '--target', 'live', 'apply')
        self.assertEqual(self.m.live(), live)
        self.assertEqual(len(calls), 2)

    def test_a_file_for_another_key_is_refused_and_the_key_kept(self):
        other, recipient = browser_tests.keygen(self.m.root, 'other')
        self.prepare()
        path = self.m.workstation_probe(self.backup, self.key, recipient)
        with self.assertRaisesRegex(X.Refused, 'not encrypted to this machine'):
            run_main('restore', '--import', str(path), '--target', 'live', 'apply')
        self.assertTrue(self.key_kept(), 'nothing was decrypted, so the key stays')
        self.assertEqual(self.m.live(), self.backed_up)

    def test_malformed_or_unverifiable_archives_are_refused_and_change_nothing(self):
        self.m.change()
        live = self.m.live()
        good = json.loads(members(self.backup, self.key)[X.MANIFEST])
        store = members(self.backup, self.key)[X.MEMBER]
        torn = store.replace(b'"Example"', b'"Exampel"')

        def manifest(**change):
            return json.dumps(dict(good, **change)).encode()

        def entry(data):
            return [{'name': X.MEMBER, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}]
        cases = {
            'not a tar': (b'not a tar stream at all', 'malformed'),
            'empty': (browser_tests.tar_bytes([]), 'empty'),
            'no manifest first': (browser_tests.tar_bytes([(X.MEMBER, store), (X.MANIFEST, manifest())]),
                                  'does not begin with'),
            'another kind': (browser_tests.tar_bytes([(X.MANIFEST, manifest(kind='ce-browser-backup'))]), 'not one'),
            'a member it does not name': (browser_tests.tar_bytes([(X.MANIFEST, manifest()), ('notes.txt', b'x')]),
                                          'does not name once'),
            'twice': (browser_tests.tar_bytes([(X.MANIFEST, manifest()), (X.MEMBER, store), (X.MEMBER, store)]),
                      'does not name once'),
            'a link': (browser_tests.tar_bytes([(X.MANIFEST, manifest()), (X.MEMBER, ('link', '/etc/passwd'))]),
                       'does not name once'),
            'another size': (browser_tests.tar_bytes([(X.MANIFEST, manifest()), (X.MEMBER, store + b' ')]),
                             'not the size'),
            'no store': (browser_tests.tar_bytes([(X.MANIFEST, manifest())]), 'lacks store.json'),
            'another digest': (browser_tests.tar_bytes([(X.MANIFEST, manifest(members=entry(torn))), (X.MEMBER, store)]),
                               r'did not verify \(members'),
            'a torn store': (browser_tests.tar_bytes([(X.MANIFEST, manifest(members=entry(torn))), (X.MEMBER, torn)]),
                             r'did not verify \(integrity'),
            'another generation': (browser_tests.tar_bytes([(X.MANIFEST, manifest(generation=7)), (X.MEMBER, store)]),
                                   r'did not verify \(identity'),
        }
        for name, (data, why) in cases.items():
            with self.subTest(name):
                recipient, _ = self.prepare()
                path = self.m.root / ('bad-' + os.urandom(3).hex() + '.age')
                path.write_bytes(browser_tests.encrypt(data, recipient))
                with self.assertRaisesRegex(X.Refused, why):
                    run_main('restore', '--import', str(path), '--target', 'live', 'apply')
                self.assertEqual(self.m.live(), live)
                self.assertEqual(self.rollbacks(), [])
                self.assertEqual(self.m.asked, [])

    def test_the_word_is_typed_at_a_terminal_and_never_pre_authorized(self):
        quiet = contextlib.redirect_stdout(io.StringIO())
        with patch.object(om_manage, 'AUTO', {X.CONFIRM}), patch.object(X.sys, 'stdin', Stdin(False)), \
                self.assertRaisesRegex(X.Refused, 'at a terminal is required'):
            ASK_WORD('Replace?')
        with patch.object(X.sys, 'stdin', Stdin(True)), patch('builtins.input', return_value='yes'), quiet, \
                self.assertRaisesRegex(X.Refused, 'Cancelled'):
            ASK_WORD('Replace?')
        with patch.object(X.sys, 'stdin', Stdin(True)), patch('builtins.input', return_value=X.CONFIRM) as typed, \
                contextlib.redirect_stdout(io.StringIO()):
            ASK_WORD('Replace?')
        self.assertIn(X.CONFIRM, typed.call_args.args[0])


class StatusTests(unittest.TestCase):
    def test_the_status_fields(self):
        with Machine() as m:
            with patch.object(X, 'is_root', return_value=False):
                self.assertEqual(X.status(), {'last_backup': 'not-inspectable', 'backed_up': 'not-inspectable',
                                              'pending_changes': None, 'transport_key': 'not-inspectable',
                                              'restore_rollbacks': 'not-inspectable'})
            with patch.object(X, 'is_root', return_value=True):
                self.assertEqual(X.status(), {'branch': X.BRANCH, 'last_backup': None, 'backed_up': None,
                                              'generation': None, 'pending_changes': None, 'restore_rollbacks': [],
                                              'transport_key': 'none'})
                m.seed()
                st = m.store()
                store_id = st.load()['store_id']
                X.write_backed_up(st, store_id, 1, 'a' * 40, 'b' * 64)
                m.change()
                s = X.status()
                self.assertEqual((s['generation'], s['pending_changes'], s['backed_up']['commit']), (2, 1, 'a' * 40))
                # Another store's record counts as never backed up.
                X.write_backed_up(st, str(uuid.uuid4()), 1, None, None)
                self.assertIsNone(X.status()['pending_changes'])
                # Only a record this release wrote counts: an unknown schema, a link or a loose mode does not.
                path = m.broker / 'pm/backup.json'
                path.write_text(json.dumps({'schema_version': 2, 'store_id': store_id, 'generation': 1}))
                self.assertIsNone(X.read_backed_up(st))
                X.write_backed_up(st, store_id, 1, None, None)
                path.chmod(0o640)
                self.assertIsNone(X.read_backed_up(st))

    def test_backup_json_is_what_the_store_reads(self):
        with Machine() as m:
            m.seed()
            st = m.store()
            X.write_backed_up(st, st.load()['store_id'], 1, None, None)
            m.change()
            self.assertEqual(st.backup_state(2, st.load()['store_id']),
                             {'generation': 2, 'backed_up_generation': None, 'pending_changes': 1,
                              'backup_warning': 'Changes counted from restore. No verified backup at this destination.'})
            self.assertEqual(st.backup_state(2, 'another-store')['backed_up_generation'], None)


class CommandTests(unittest.TestCase):
    def test_argument_rules(self):
        with patch.object(X, 'require_host'):
            for argv, why in ((['backup', 'restore', '--target', 'live'], 'belongs to'),
                              (['backup', 'restore', '--import', 'x'], 'needs --target'),
                              (['backup', 'restore', '--import-prepare', '--import', 'x'], 'takes no'),
                              (['backup', 'restore', '--import-prepare', '--payload', 'x'], 'takes no'),
                              (['backup', 'restore', '--import', 'x', '--payload', 'y', '--target', 'live'],
                               'chooses what'),
                              (['backup', '/mnt/file'], 'takes no arguments'), (['restore'], 'Use:'), ([], 'Use:')):
                with self.subTest(argv), self.assertRaisesRegex(X.Refused, why):
                    X.main(argv)
            with patch.object(X, 'state_settings', return_value=dict(hp.SETTINGS_DEFAULT)), \
                    self.assertRaisesRegex(X.Refused, 'is a backup name'):
                X.main(['backup', 'restore', '--payload', '../x'])
            for argv in (['backup', 'restore', '--import', 'x', '--target', 'elsewhere'],
                         ['backup', 'restore', '--yes']):
                with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    X.main(argv)

    def test_it_runs_on_dev_as_root_only_and_refusals_are_the_cli_s(self):
        self.assertTrue(issubclass(X.Refused, model.Refused))
        self.assertFalse(issubclass(X.Unverified, model.Refused))
        with patch.object(X.os, 'geteuid', return_value=1000), self.assertRaises(model.Refused) as e:
            X.main(['backup', 'restore', '--import-prepare'])
        self.assertEqual(str(e.exception), 'Run this command with sudo.')

    def test_the_lane_is_its_own(self):
        lane = X.lane()
        self.assertEqual((lane.branch, lane.folder, lane.payloads), ('om-password-manager', 'om-password-manager',
                                                                     'om-password-manager/payload'))
        with tempfile.TemporaryDirectory() as d, patch.object(hp, 'PRESERVE', pathlib.Path(d)):
            self.assertEqual((lane.checkout(), lane.marker()), (pathlib.Path(d) / 'pm-repo',
                                                                pathlib.Path(d) / 'pm-publishing.json'))
            self.assertNotEqual(lane.checkout(), P.repo_dir())
            self.assertNotEqual(lane.marker(), P.pending_path())
        self.assertIsNone(P.BROWSER.verified)
        self.assertTrue(pr.lfs_payload('om-password-manager/payload/20261016T000000Z.tar.zst.age'),
                        'Hermes meters this lane with the others')
        self.assertEqual(X.MEMBERS, (pms.STORE,))


class ExportScriptTests(unittest.TestCase):
    """machines/windows/Export-BrowserRestore.ps1 cannot run here (no pwsh): its -Store option is checked from the text."""

    script = (support.ROOT / 'machines/windows/Export-BrowserRestore.ps1').read_text()

    def test_printed_export_command_names_the_configured_repository(self):
        command = next(line for line in X.export_steps(repo=f'{support.c.GITHUB_USER}/restore-fixture').splitlines() if 'pwsh -NoProfile' in line)
        self.assertIn(f'-Repository {support.c.GITHUB_USER}/restore-fixture', command)
        for option in ('-Recipient ', '-Identity ', '-Out ', '-Apply'):
            self.assertIn(option, command)
        self.assertIn("-Store password-manager", command)

    def test_store_chooses_the_lane_and_browser_stays_the_default(self):
        self.assertIn("[ValidateSet('browser','password-manager',IgnoreCase=$false)][string]$Store='browser'",
                      self.script)
        block = self.script[self.script.index("if ($Store -ceq 'password-manager') {"):]
        block = block[:block.index('\n}\n')]
        self.assertIn("$Branch='" + X.BRANCH + "'", block)
        self.assertIn("$Payloads='" + X.PAYLOADS + "/'", block)
        self.assertIn("$ImportCommand='" + X.RESTORE + "'", block)
        self.assertLess(self.script.index("$Branch='om-browser'"), self.script.index("if ($Store -ceq"))

    def test_the_branch_lookup_follows_the_store(self):
        self.assertIn("'ls-tree','--name-only',$Commit,$Payloads)", self.script)
        self.assertIn('$Rel="$Payloads$Payload"', self.script)
        self.assertNotIn("'om-browser/payload/')", self.script)
        self.assertIn("if ($Record['sha256'] -cne $Oid) {throw", self.script)
        self.assertIn('if ($Fetched -cne $Oid) {throw', self.script)
        self.assertIn('IMPORT SHA-256: $Digest', self.script)
        self.assertIn('"  $ImportCommand --import ~/Downloads/$ImportName --target scratch"', self.script)
        self.assertEqual(X.lane().payloads, X.PAYLOADS)
        self.assertEqual(P.PAYLOAD_NAME.pattern, r'(\d{8}T\d{6}Z)(?:-\d+)?\.tar\.zst\.age\Z')

    def test_the_commands_dev_prints_name_the_option(self):
        self.assertIn('Export-BrowserRestore.ps1 -Store password-manager', X.export_steps())
        self.assertIn('Export-BrowserRestore.ps1 -Store password-manager', X.README)


if __name__ == '__main__':
    unittest.main()
