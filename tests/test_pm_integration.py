"""The Password Manager's tracks wired together (PES #149 W7): what the parallel tracks each proved against their own
fakes, proved again with the real pieces talking to each other.

Real: the CLI (om_secrets.main -> om_pm_cli), the broker client (om_pm_api.call), the broker (om_secrets_broker's
receive, handle, answer, failure and run_deferred, as its serve() runs them, and om_password_manager.serve), the local
store (om_pm_store) in a temporary state folder, the engines (om_pm_csv, om_pm_sync), the R1 adoption, and the CE
Browser controller's broker client, logins, save offers and private-UI facade.

Fake only:
- the socket: a socketpair carries each request and its answer, with the kernel's own SCM_CREDENTIALS;
- the kernel facts: each context's /proc status and cgroup and the account database, read by the real
  om_secrets_broker.facts, om_context.classify and om_pm_api.principal (the CLI asks the same facts);
- Infisical: test_password_manager's in-memory FakeInfisical;
- the Telegram relay's control socket: it records confirm.request with its sealed values, and the test answers as the
  relay principal on the relay socket (pm.confirm, channel telegram);
- the controller's engine: test_browser_login's scripted site.

Values are synthetic and carry a token (sntl-...) a scan finds wherever no value may go: every answer that is not a
value's, the audit, the state folder except store.json, every error and every output that is not a value's.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import asyncio
import base64
import contextlib
import copy
import fcntl
import hashlib
import io
import json
import os
import pathlib
import socket
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

import om_password_manager as pm
import om_pm_api as api
import om_pm_cli as cli
import om_pm_store as pms
import om_secrets as s
import om_secrets_broker as b
from om_context import classify
from test_password_manager import RFC6238_SEED, FakeClient, FakeInfisical, pm_catalog

PROD, DEV = 'password-manager', 'password-manager-dev'
NOW = 1_790_000_000.0
# Synthetic values with what the exact-value contract cares about: edge spaces, quotes, commas, backslashes, ${},
# non-ASCII letters, emoji and right-to-left text. Each carries a token to search for.
PW1 = ' P@ss-1 #+>"":),\\ ${X} é \U0001F600 ‮sntl-pw1 '
PW2 = 'P@ss-2 sntl-pw2'
PW3 = 'P@ss-3 «sntl-pw3»'
PW4 = 'P@ss-4 sntl-pw4 typed'
NOTE = 'line one\nsntl-note Straße\nline three'
NOTE2 = 'second\tnote sntl-note2 שלום'
SEED = RFC6238_SEED
CSV1, CSV2, CSV3, CSV4 = 'sntl-csv1 "q", c', 'sntl-csv2 ${y}', 'sntl-csv3 ünï', '  sntl-csv4 edge  '
CSV_NOTE = 'sntl-csvnote line\nnext'
TOKENS = ('sntl-pw1', 'sntl-pw2', 'sntl-pw3', 'sntl-pw4', 'sntl-note', 'sntl-csv', SEED)
VALUES = (PW1, PW2, PW3, PW4, NOTE, NOTE2, SEED, CSV1, CSV2, CSV3, CSV4, CSV_NOTE)
#: Operations whose answer is a value (or, for pm.propose, the old and new values OD14 sends the proposing agent).
VALUE_OPS = frozenset({'pm.get', 'pm.fill', 'pm.propose'})
EXAMPLE = '/web/example-test/user1/'
EXAMPLE_NAME = 'EXAMPLE_TEST_USER1'

#: Kernel facts of each context: (cgroup, uid, NoNewPrivileges).
CONTEXTS = {
    'owner': ('0::/user.slice/user-1000.slice/session-3.scope', 1000, 0),
    'admin_agent': ('0::/om.slice/om-workloads.slice/om-admin-0123456789ab.service', 1000, 0),
    'orca_agent': ('0::/om.slice/om-workloads.slice/orca-serve.service', 1000, 1),
    'coding_worker': ('0::/om.slice/om-workloads.slice/om-agent-0123456789ab.service', 1000, 1),
    'hermes': ('0::/om.slice/om-gov.slice/om-govr-0123456789ab-7.service', 0, 1),
    'controller': ('0::/om.slice/om-browser.slice/om-browser-controller.service', 1000, 1),
    'relay': ('0::/system.slice/om-telegram-relay.service', 965, 1),
    'browser': ('0::/om.slice/om-browser.slice/om-browser.service', 1000, 1),
    'om-hermes': ('0::/system.slice/om-hermes.service', 1001, 1),
}
ACCOUNTS = {support.c.OWNER: 1000, 'om-telegram': 965, 'om-hermes': 1001}


def b64(text):
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


# ---------- the fakes: kernel facts, the socket, the relay ----------

class Kernel:
    """/proc/PID/status and /proc/PID/cgroup of synthetic peers, as om_secrets_broker.facts reads them (its `pathlib`),
    and the account database (its `pwd`). One table for every thread, patched once per test."""

    def __init__(self):
        self.peers, self.pid = {}, 40000
        self.lock = threading.Lock()            # the controller's requests connect from several threads at once

    def add(self, principal):
        with self.lock:
            self.pid += 1
            self.peers[str(self.pid)] = CONTEXTS[principal]
            return self.pid

    # om_secrets_broker's pathlib
    def Path(self, root):
        return ProcPath(self, (root,))

    # om_secrets_broker's pwd
    @staticmethod
    def getpwnam(name):
        if name not in ACCOUNTS:
            raise KeyError(name)
        return types.SimpleNamespace(pw_uid=ACCOUNTS[name])


class ProcPath:
    def __init__(self, kernel, parts):
        self.kernel, self.parts = kernel, parts

    def __truediv__(self, other):
        return ProcPath(self.kernel, self.parts + (str(other),))

    def read_text(self, *args, **kwargs):
        root, pid, name = self.parts
        assert root == '/proc', self.parts
        cgroup, uid, nnp = self.kernel.peers[pid]
        if name == 'status':
            return 'Name:\tpython3\nUid:\t{0}\t{0}\t{0}\t{0}\nNoNewPrivs:\t{1}\n'.format(uid, nnp)
        assert name == 'cgroup', self.parts
        return cgroup + '\n'


class Connector:
    """om_secrets_broker.Peer for a synthetic context: its facts through the real b.facts (and checked again on every
    peer.check), and the credentials SCM_CREDENTIALS carries over the test's socketpair (this process's)."""

    def __init__(self, kernel, principal, kind):
        self.kind, self.principal = kind, principal
        self.pid = kernel.add(principal)
        self.uid = CONTEXTS[principal][1]
        self.credentials = (os.getpid(), os.getuid(), os.getgid())
        self.initial = b.facts(self.pid, self.uid, kind)

    def check(self):
        if b.facts(self.pid, self.uid, self.kind) != self.initial:
            raise s.Refusal('Peer exited or changed context.')

    def close(self):
        pass


class Wiring:
    """The wiring every test here shares: a temporary broker state folder with a clock the test moves, the kernel
    facts, the socket, FakeInfisical and the relay. `self.who` is the context the CLI and the broker client run in."""

    def wire(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cepm')
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        os.chmod(self.base, 0o700)
        self.now = [NOW]
        self.mono = [1000.0]
        self.kernel = Kernel()
        self.server = FakeInfisical()
        self.catalog = pm_catalog()
        self.who = 'owner'
        self.answers = []        # (operation, answer bytes) of every request the broker answered
        self.errors = []         # every refusal the broker raised, as it would leave the process
        self.crashes = []        # anything else: a defect, reported at the end of the test
        self.relayed = []        # what the relay's control socket received
        self.relay_answer = None
        self.ticks = []          # what happens while the CLI waits: one callable per tick
        self.outputs = []        # (argv, (code, stdout, stderr)) of every CLI run
        self.message_id = 500
        for target, name, value in (
                (pm, 'STATE', self.base), (pm, 'store', self.store),
                (pm, 'relay_control', self.fake_relay),
                (b, 'pathlib', self.kernel), (b, 'pwd', self.kernel),
                (s, 'exchange', self.exchange), (s, 'protected_json', lambda *a, **k: copy.deepcopy(self.catalog)),
                (s, 'Client', lambda endpoint: FakeClient(self.server)), (s, 'require_host', Mock()),
                (cli, 'inspect', self.cli_facts), (cli, 'sleep', self.tick), (cli, 'clock', lambda: self.mono[0]),
                (cli, 'pwd', types.SimpleNamespace(getpwuid=lambda uid: types.SimpleNamespace(pw_name=support.c.OWNER))),
                (cli.resource, 'setrlimit', Mock())):
            self.enterContext(patch.object(target, name, value))
        self.addCleanup(lambda: self.assertEqual(self.crashes, [], 'the broker side failed unexpectedly'))

    def store(self):
        return pms.Store(self.base, clock=lambda: self.now[0], lock_seconds=5)

    def advance(self, seconds):
        self.now[0] += seconds
        self.mono[0] += seconds

    # -- the kernel as the CLI asks it (om_context.inspect) --

    def cli_facts(self, pid=None):
        cgroup, uid, nnp = CONTEXTS[self.who]
        return {'pid': pid, 'mode': classify(cgroup, nnp, uid), 'cgroup': cgroup, 'no_new_privileges': nnp,
                'euid': os.geteuid()}

    # -- the socket: one connection per request, the broker's side as om_secrets_broker.serve runs it --

    def exchange(self, payload):
        """om_secrets.exchange for the context in self.who."""
        return self.converse(payload, self.who, b.BROKER)

    def converse(self, payload, who, kind):
        limit = s.response_limit(payload)
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        server.settimeout(10)
        client.settimeout(60)
        broker = threading.Thread(target=self.serve_one, args=(server, who, kind), daemon=True)
        broker.start()
        chunks, count = [], 0
        try:
            try:
                client.sendall(payload)
                client.shutdown(socket.SHUT_WR)
            except (BrokenPipeError, ConnectionResetError):
                pass                        # a peer refused before its request was read: its answer is still there
            while True:
                try:
                    part = client.recv(min(65536, limit + 1 - count))
                except ConnectionResetError:
                    break                   # refused before its request was read, and reset: no answer at all
                if not part:
                    break
                count += len(part)
                if count > limit:
                    raise s.Refusal('Broker response exceeds limit.')
                chunks.append(part)
        finally:
            client.close()
            broker.join(90)
        if broker.is_alive():
            self.crashes.append('the broker side did not finish')
        return b''.join(chunks)

    def serve_one(self, conn, who, kind):
        """om_secrets_broker.serve after its socket set-up: the peer, receive, handle, answer (or the fixed failure),
        then the deferred work once the client has its answer. The instance's own stdin and stdout are the test
        runner's, so release() is the shutdown alone."""
        started = time.monotonic()
        request, defer, handled = None, [], False
        try:
            peer = Connector(self.kernel, who, kind)
            request = b.receive(conn, peer, b.MAX_RECEIVE if kind == b.BROKER else api.MAX_REQUEST_BY_OP['pm.confirm'])
            result = b.handle(request, peer, defer)
            handled = True
            payload = b.answer(request, result)
            result = None
            peer.check()
            conn.sendall(payload)
            self.answers.append((request.get('operation'), payload))
        except Exception as e:
            if not handled:
                defer = []
            self.errors.append(e)
            if not isinstance(e, s.Refusal):
                self.crashes.append(repr(e))
            failure = b.failure(request, e)
            self.answers.append((request.get('operation') if isinstance(request, dict) else None, failure))
            try:
                conn.sendall(failure)
            except OSError:
                pass
        finally:
            request = None
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        if defer:
            try:
                b.run_deferred(defer, started + b.DEFERRED_SECONDS)
            except Exception as e:              # run_deferred never raises; if it did, that is a defect
                self.crashes.append(repr(e))

    # -- the relay --

    def fake_relay(self, request, fds=()):
        """The relay's control socket: the request and the sealed memory file's exact contents."""
        fd = fds[0]
        data = os.pread(fd, os.fstat(fd).st_size, 0)
        record = {'request': copy.deepcopy(request), 'values': json.loads(data.decode('utf-8')),
                  'seals': fcntl.fcntl(fd, fcntl.F_GET_SEALS), 'message_id': None}
        self.relayed.append(record)
        if self.relay_answer is not None:
            return copy.deepcopy(self.relay_answer)
        self.message_id += 1
        record['message_id'] = self.message_id
        return {'ok': True, 'message_id': self.message_id}

    def relay(self, proposal_id, decision='confirm', *, binding=None, evidence=None, channel='telegram'):
        """The relay records the owner's Telegram reply: pm.confirm on the relay socket, as principal relay. The
        answer as the broker sent it ({ok, result} or {ok: false, code})."""
        asked = next(r for r in self.relayed if r['request']['request_id'] == proposal_id)
        request = {'operation': 'pm.confirm', 'alias': asked['request']['alias'], 'proposal': proposal_id,
                   'decision': decision, 'channel': channel,
                   'binding': binding or dict(asked['request']['binding'], nonce=asked['request']['nonce']),
                   'evidence': evidence or {'update_id': 7001, 'prompt_message_id': asked['message_id'],
                                            'reply_message_id': 7002}}
        payload = json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return s.broker_answer(self.converse(payload, 'relay', b.RELAY))

    def tick(self, seconds):
        """The CLI's wait: time passes, and whatever the test scheduled (the owner's answer) happens."""
        self.advance(seconds)
        if self.ticks:
            self.ticks.pop(0)()

    # -- the CLI --

    def cli(self, *argv, who=None, stdin=b''):
        """omctl secrets ARGV in the context `who`: (exit code, stdout text, stderr text)."""
        previous, self.who = self.who, who or self.who
        out, err = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True), io.StringIO()
        stream = io.TextIOWrapper(io.BytesIO(stdin))
        stream.isatty = lambda: False
        try:
            with patch('sys.stdout', out), patch('sys.stderr', err), patch('sys.stdin', stream):
                try:
                    code = s.main(list(argv))
                except SystemExit as e:
                    code = e.code
        finally:
            self.who = previous
        out.flush()
        result = (code, out.buffer.getvalue().decode('utf-8'), err.getvalue())
        self.outputs.append((argv, result))
        return result

    def ok(self, *argv, who=None, stdin=b'', code=0):
        got = self.cli(*argv, who=who, stdin=stdin)
        self.assertEqual(got[0], code, (argv, got[2]))
        return got[1]

    def json_ok(self, *argv, **kw):
        return json.loads(self.ok(*argv, **kw))

    def call(self, request, who=None):
        """One request through the broker client as `who` (what Hermes's rows and the controller send)."""
        previous, self.who = self.who, who or self.who
        try:
            return api.call(request)
        finally:
            self.who = previous

    def refused(self, request, code, who=None):
        with self.assertRaises(s.Coded) as caught:
            self.call(request, who)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    # -- what the store holds --

    def body(self):
        return self.store().body()

    def account(self, ref, partition='prod'):
        part = self.body()['partitions'][partition]
        return pms.account_ref(part, ref)

    def audit(self, **match):
        return [e for e in self.store().audit_entries() if all(e.get(k) == v for k, v in match.items())]

    def state_files(self):
        out = b''
        for path in sorted(self.base.rglob('*')):
            if path.is_file() and path.name != pms.STORE:
                out += path.read_bytes()
        return out

    # -- the scan: no value anywhere a value must not be --

    def assert_clean(self, blob, what):
        text = blob.decode('utf-8', 'replace') if isinstance(blob, bytes) else blob if isinstance(blob, str) \
            else json.dumps(blob, ensure_ascii=False)
        escaped = json.dumps(text)
        for token in TOKENS:
            self.assertNotIn(token, text, what + ' holds a value')
            self.assertNotIn(token, escaped, what + ' holds a value')
        for value in VALUES:
            self.assertNotIn(b64(value), text, what + ' holds a value as base64')
            self.assertNotIn(pm.encode(value), text, what + ' holds a value as Infisical stores it')

    def scan(self, *, value_commands=()):
        """Every answer that is not a value's, the audit, the state folder except store.json, every error the broker
        raised, every CLI error and every CLI output except the value commands' (get, an agent's proposal)."""
        for op, payload in self.answers:
            if op not in VALUE_OPS:
                self.assert_clean(payload, 'the ' + str(op) + ' answer')
        self.assert_clean(self.state_files(), 'the state folder')
        self.assert_clean(json.dumps(self.store().audit_entries(), ensure_ascii=False), 'the audit')
        for error in self.errors:
            self.assert_clean(str(error) + repr(error) + repr(error.__context__) + repr(error.__cause__), 'an error')
        for argv, (code, out, err) in self.outputs:
            self.assert_clean(' '.join(argv), 'a command line')
            self.assert_clean(err, 'the stderr of ' + ' '.join(argv))
            if argv[0] not in value_commands:
                self.assert_clean(out, 'the output of ' + ' '.join(argv))


class Case(Wiring, unittest.TestCase):
    """A store adopted from Infisical: one prod account (synced, with a TOTP seed and a note) and an empty dev."""

    def setUp(self):
        self.wire()
        self.adopted = self.server.account(('web', 'example-test', 'user1'), password=PW1, totp=SEED,
                                           label='Example', origins=['https://example.test'], username='user1',
                                           note='adopted note')
        summary = pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=self.store())
        self.assertEqual(summary['partitions']['prod'], {'state': 'complete', 'adopted_now': 1, 'adopted': 1,
                                                          'failed': 0, 'unmanaged': 1})
        self.server.calls.clear()
        self.e1 = self.account(EXAMPLE)['default']

    def tree(self, alias=PROD, who='owner'):
        return self.json_ok('tree', alias, '--json', who=who)

    def view(self, path=EXAMPLE, alias=PROD, who='owner'):
        return next(a for a in self.tree(alias, who)['accounts'] if a['path'] == path)

    def add_password(self, value, account=EXAMPLE_NAME, alias=PROD, who='owner', *extra):
        result = self.json_ok('password', 'add', alias, account, '--stdin', *extra, 'apply', who=who,
                              stdin=value.encode('utf-8'))
        self.assertEqual(result['mode'], 'applied')
        return result['entry']

    def get(self, *argv, who='owner'):
        code, out, err = self.cli('get', *argv, who=who)
        self.assertEqual(code, 0, err)
        return out


# ======================================================================================================
# Reads and writes from the shell: the owner and the agents
# ======================================================================================================

class OwnerReads(Case):
    def test_the_adoption_audit_keeps_its_context_style_mode(self):
        """#183: audit modes are upper-case context labels; the adoption keeps its pre-rename value."""
        [entry] = [e for e in self.store().audit_entries() if e.get('op') == 'pm.adopt' and e.get('partition') == 'prod']
        self.assertEqual(entry['mode'], 'CE PASSWORD MANAGER ADOPTION')

    def test_the_command_search_and_show_name_reads_the_note_when_two_accounts_share_a_short_name(self):
        self.ok('account', 'add', PROD, '/work/example-test/user1/', '--label', 'Twin', 'apply')
        self.ok('note', PROD, EXAMPLE, '--stdin', 'apply', stdin=NOTE.encode('utf-8'))
        self.assertNotEqual(self.cli('get', PROD, EXAMPLE_NAME + '_NOTE')[0], 0, 'the short name is ambiguous')
        for argv in (('search', PROD, 'STRASSE'), ('show', PROD, EXAMPLE)):
            with self.subTest(command=argv[0]):
                [command] = [line.split('omctl secrets ')[1].rstrip(')') for line in self.ok(*argv).splitlines()
                             if 'read it with' in line]
                self.assertEqual(self.ok(*command.split()), NOTE)

    def test_tree_search_show_get_with_and_without_entry_and_note(self):
        tree = self.tree()
        [row] = tree['accounts']
        self.assertEqual((row['id'], row['path'], row['label'], row['username'], row['origins']),
                         (self.adopted['id'], EXAMPLE, 'Example', 'user1', ['https://example.test']))
        self.assertEqual((row['sync']['marked'], row['sync']['state'], row['has_note'], row['totp']['has_seed']),
                         (True, 'synced', True, True))
        self.assertEqual(tree['source']['store'], 'local')
        self.assertTrue(tree['complete'])
        human = self.ok('tree', PROD)
        self.assertIn('user1/  Example · user user1 · password · sync synced', human)
        self.assertIn('1 password entry · Default ' + self.e1 + ' · TOTP seed · note', human)
        # The owner's values: the Default, a history entry, the note, the seed, exactly.
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD'), PW1)
        e2 = self.add_password(PW2)
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD'), PW1, 'the Default unless an entry is named')
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD', '--entry', e2), PW2)
        self.assertEqual(self.get(PROD, EXAMPLE, '--field', 'PASSWORD', '--entry', e2), PW2)
        self.assertEqual(self.get(PROD, self.adopted['id'], '--field', 'TOTP_SEED'), SEED)
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_NOTE'), 'adopted note')
        out = self.ok('note', PROD, EXAMPLE_NAME, '--stdin', 'apply', stdin=NOTE.encode('utf-8'))
        self.assertEqual(json.loads(out)['action'], 'note')
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_NOTE'), NOTE)
        # Search reaches the note, never returns it.
        found = self.json_ok('search', PROD, 'STRASSE', '--json')
        self.assertEqual([a['id'] for a in found['accounts']], [self.adopted['id']])
        self.assertEqual(found['matched'], {self.adopted['id']: ['note']})
        self.assertTrue(found['accounts'][0]['has_note'])
        self.assertNotIn('notes', found)
        self.assertIn('has a note (read it with omctl secrets get ' + PROD + ' ' + EXAMPLE + ' --field NOTE)',
                      self.ok('search', PROD, 'STRASSE'))
        self.assertIn('matched: path', self.ok('search', PROD, 'example-test/user1'))
        shown = self.json_ok('show', PROD, EXAMPLE_NAME, '--json')
        self.assertEqual([e['id'] for e in shown['account']['history']], [self.e1, e2])
        self.assertEqual([e['default'] for e in shown['account']['history']], [True, False])
        self.assertIn('Password history (2):', self.ok('show', PROD, EXAMPLE_NAME))
        # Every value read is in the audit, by principal and entry, never by value.
        reads = self.audit(op='pm.get')
        self.assertEqual([(e['principal'], e['action'], e.get('entries')) for e in reads],
                         [('owner', 'PASSWORD', [self.e1]), ('owner', 'PASSWORD', [self.e1]),
                          ('owner', 'PASSWORD', [e2]), ('owner', 'PASSWORD', [e2]), ('owner', 'TOTP_SEED', None),
                          ('owner', 'NOTE', None), ('owner', 'NOTE', None)])
        self.assertEqual({e['unit'] for e in reads}, {'session-3.scope'})
        self.scan(value_commands=('get',))


class AgentWrites(Case):
    def test_an_agent_reads_values_and_writes_everything_but_the_default(self):
        for who in ('orca_agent', 'coding_worker', 'admin_agent'):
            with self.subTest(who=who):
                self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD', who=who), PW1)        # OD4
        who = 'orca_agent'
        path = '/web/agent-test/user2/'
        made = self.json_ok('account', 'add', PROD, path, '--label', 'Agent site', '--username', 'user2', '--origin',
                            'https://agent.example.test', '--with-password', '--stdin', 'apply', who=who,
                            stdin=PW3.encode('utf-8'))
        self.assertEqual((made['action'], made['changed']), ('add_account', True))
        first = self.account(path)['default']
        self.assertEqual(made['entry'], first, 'a first password is no Default change')
        self.assertEqual(self.get(PROD, 'AGENT_TEST_USER2_PASSWORD', who=who), PW3)
        e2 = self.add_password(PW2, 'AGENT_TEST_USER2', PROD, who)
        self.json_ok('account', 'edit', PROD, path, '--label', 'Agent site 2', '--origin', 'https://agent.example.test',
                     '--origin', 'http://192.168.99.20:8080', 'apply', who=who)
        self.ok('note', PROD, 'AGENT_TEST_USER2', '--stdin', 'apply', who=who, stdin=NOTE2.encode('utf-8'))
        self.assertEqual(self.get(PROD, 'AGENT_TEST_USER2_NOTE', who='owner'), NOTE2, 'a note round-trips exactly')
        moved = self.json_ok('account', 'move', PROD, path, '--to', '/web/agent-test/user2-new/', 'apply', who=who)
        self.assertEqual((moved['from'], moved['to']), (path, '/web/agent-test/user2-new/'))
        path = '/web/agent-test/user2-new/'
        account = self.account(path)
        self.assertEqual((account['label'], account['origins'], account['default'], account['revision']),
                         ('Agent site 2', ['https://agent.example.test', 'http://192.168.99.20:8080'], first, 5))
        self.assertEqual([e['added_by'] for e in account['history']],
                         [{'source': 'orca_agent', 'principal': 'orca_agent'}] * 2)
        # A non-Default entry goes without a question; the Default never goes or moves directly (OD14).
        out = self.json_ok('password', 'remove', PROD, path, e2, 'apply', who=who)
        self.assertEqual(out['action'], 'remove_entry')
        for request in ({'action': 'set_default', 'entry': first},
                        {'action': 'add_entry', 'value_b64': b64(PW4), 'as_default': True},
                        {'action': 'set', 'field': 'PASSWORD', 'value_b64': b64(PW4)},
                        {'action': 'remove_field', 'field': 'PASSWORD'},
                        {'action': 'remove_entry', 'entry': first}):
            with self.subTest(request=request['action']):
                self.refused({'operation': 'pm.write', 'alias': PROD, 'account': path, **request},
                             'confirmation_required', who=who)
        self.assertEqual(self.account(path)['default'], first)
        self.assertEqual([e['id'] for e in self.account(path)['history']], [first])
        # Agents' writes are in the audit as theirs.
        writes = [(e['principal'], e.get('action'), e['outcome']) for e in self.audit(op='pm.write')
                  if e.get('principal') == 'orca_agent']
        self.assertEqual(writes, [('orca_agent', 'add_account', 'ok'), ('orca_agent', 'add_entry', 'ok'),
                                  ('orca_agent', 'meta', 'ok'), ('orca_agent', 'note', 'ok'),
                                  ('orca_agent', 'move_account', 'ok'), ('orca_agent', 'remove_entry', 'ok')]
                         + [('orca_agent', a, 'confirmation_required') for a in
                            ('set_default', 'add_entry', 'set', 'remove_field', 'remove_entry')])
        self.scan(value_commands=('get',))

    def test_contexts_the_password_manager_serves_nothing_are_refused_before_the_store(self):
        before = self.store().load()['generation']
        for who in ('browser', 'om-hermes'):
            with self.subTest(who=who):
                with self.assertRaises(s.Refusal):
                    self.call({'operation': 'pm.tree', 'alias': PROD}, who=who)
        # Hermes's typed rows (a governed root step) are served, as an agent.
        self.assertEqual(self.call({'operation': 'pm.get', 'alias': PROD, 'name': EXAMPLE_NAME + '_PASSWORD'},
                                   who='hermes')['value'], PW1)
        self.assertEqual(self.store().load()['generation'], before)
        self.assertEqual(self.audit(op='pm.get')[-1]['principal'], 'hermes')



# ======================================================================================================
# Import (R3): preview, then apply exactly that file; again, nothing changes
# ======================================================================================================

def edge_csv(rows, *, bom=True, crlf=True):
    """An Edge-style export (name,url,username,password,note) written by Python's csv module, as Edge writes one."""
    import csv
    out = io.StringIO(newline='')
    writer = csv.writer(out, lineterminator='\r\n' if crlf else '\n')
    writer.writerow(('name', 'url', 'username', 'password', 'note'))
    for row in rows:
        writer.writerow(row)
    return ('﻿' if bom else '').encode('utf-8') + out.getvalue().encode('utf-8')


class Import(Case):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory(prefix='cecsv')
        self.addCleanup(folder.cleanup)
        self.file = pathlib.Path(folder.name) / 'Microsoft Edge Passwords.csv'
        data = edge_csv([
            ('Example', 'https://example.test/login', 'user1', CSV1, ''),            # an existing account: one entry more
            ('Multi', 'https://multi.example.test', 'user3', CSV2, CSV_NOTE),        # new, two passwords: provisional
            ('Multi', 'https://multi.example.test/other', 'user3', CSV3, ''),
            ('Router', 'http://192.168.99.1', 'admin', CSV4, ''),                     # private http: a fill origin
            ('Public', 'http://shop.example.test', 'buyer', CSV1, ''),               # public http: site text only
            ('App', 'android://hash@com.example.app', 'user5', CSV2, ''),            # non-web: site text only
            ('Multi', 'https://multi.example.test', 'user3', CSV2, CSV_NOTE),        # a duplicate row
        ])
        # Row 9: bad quoting, refused alone by number and reason.
        self.file.write_bytes(data + b'Bad,"https://bad.example.test,user6,x\r\n')
        self.digest = hashlib.sha256(self.file.read_bytes()).hexdigest()

    def test_preview_then_apply_then_the_same_file_again_changes_nothing(self):
        before = self.store().load()['generation']
        plan = self.json_ok('import', PROD, str(self.file), '--json', code=1)             # 1: a row was refused
        self.assertEqual((plan['mode'], plan['file_sha256'], plan['preview']['csv_sha256']),
                         ('plan', self.digest, self.digest))
        self.assertEqual(plan['preview']['reading'], 'header')
        counts = {'records': 8, 'rows_valid': 7, 'rows_refused': 1, 'accounts_new': 4, 'accounts_updated': 1,
                  'entries_new': 6, 'duplicates_skipped': 1, 'notes_added': 1, 'provisional_defaults': 1,
                  'sites': {'https': 2, 'private_http': 1, 'public_http': 1, 'non_web': 1, 'invalid': 0}}
        self.assertEqual(plan['preview']['counts'], counts)
        self.assertEqual(plan['preview']['refused'], [{'row': 9, 'reason': 'bad_quoting'}])
        self.assertEqual(self.store().load()['generation'], before, 'a preview writes nothing')
        self.assertIn('Delete the exported CSV', plan['reminder'])
        human = self.ok('import', PROD, str(self.file), code=1)
        self.assertIn('--sha256 ' + self.digest + ' apply', human)
        # Apply exactly the previewed file, in one store write.
        done = self.json_ok('import', PROD, str(self.file), '--sha256', self.digest, '--json', 'apply', code=1)
        self.assertEqual((done['mode'], done['result']['changed'], done['result']['generation']),
                         ('applied', True, before + 1))
        self.assertEqual(done['result']['counts'], counts)
        tree = {a['path']: a for a in self.tree()['accounts']}
        self.assertEqual(sorted(tree), ['/web/192-168-99-1/admin/', '/web/app/user5/', EXAMPLE,
                                        '/web/multi-example-test/user3/', '/web/public/buyer/'])
        multi = tree['/web/multi-example-test/user3/']
        self.assertEqual((multi['label'], multi['origins'], multi['default_confirmed'], multi['has_note']),
                         ('Multi', ['https://multi.example.test'], False, True))
        [m1, m2] = [e['id'] for e in multi['history']]
        self.assertEqual(multi['default'], m1, 'the first password in file order is the provisional Default (OD8)')
        self.assertEqual(self.get(PROD, 'MULTI_EXAMPLE_TEST_USER3_PASSWORD'), CSV2)
        self.assertEqual(self.get(PROD, 'MULTI_EXAMPLE_TEST_USER3_PASSWORD', '--entry', m2), CSV3)
        self.assertEqual(self.get(PROD, 'MULTI_EXAMPLE_TEST_USER3_NOTE'), CSV_NOTE)
        self.assertEqual(self.get(PROD, '192_168_99_1_ADMIN_PASSWORD'), CSV4, 'edge spaces kept exactly')
        self.assertEqual(tree['/web/192-168-99-1/admin/']['origins'], ['http://192.168.99.1'])
        self.assertEqual((tree['/web/public/buyer/']['origins'], tree['/web/public/buyer/']['site']),
                         ([], 'http://shop.example.test'))
        self.assertEqual((tree['/web/app/user5/']['origins'], tree['/web/app/user5/']['site']),
                         ([], 'android://hash@com.example.app'))
        example = tree[EXAMPLE]
        self.assertEqual((example['default'], example['default_confirmed'], len(example['history'])),
                         (self.e1, True, 2), 'an existing account gains the entry, never a new Default')
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD'), PW1)
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD', '--entry', example['history'][1]['id']), CSV1)
        self.assertEqual(example['history'][1]['source'], 'import')
        self.assertFalse(multi['sync']['marked'])
        self.assertEqual(self.server.calls, [], 'import never reaches Infisical')
        # The same file again: zero changes, nothing written.
        generation = self.store().load()['generation']
        again = self.json_ok('import', PROD, str(self.file), '--sha256', self.digest, '--json', 'apply', code=1)
        zero = {'accounts_new': 0, 'accounts_updated': 0, 'entries_new': 0, 'notes_added': 0,
                'provisional_defaults': 0}
        self.assertEqual({k: again['preview']['counts'][k] for k in zero}, zero)
        self.assertEqual({k: again['result']['counts'][k] for k in zero}, zero)
        self.assertEqual((again['result']['changed'], again['result']['generation']), (False, generation))
        self.assertEqual(self.store().load()['generation'], generation)
        # The audit holds counts only.
        imports = self.audit(op='pm.import')
        self.assertEqual([(e['principal'], e['action'], e['outcome']) for e in imports],
                         [('owner', 'preview', 'ok')] * 3 + [('owner', 'apply', 'ok')]
                         + [('owner', 'preview', 'ok'), ('owner', 'apply', 'ok')])
        self.assertEqual(imports[3]['counts']['entries_new'], 6)
        self.scan(value_commands=('get',))

    def test_a_file_the_plan_refuses_whole_is_no_valid_row_and_a_long_refusal_list_is_capped(self):
        """4.5.0 review F5 and F6: rows that parse but that the plan refuses every one of answer no_valid_row by its
        code (never an uncoded error), and an answer lists at most MAX_REFUSED_LISTED refused rows, with the total in
        its counts."""
        self.file.write_bytes(edge_csv([('Nothing', '', 'user' + str(n), CSV1, '') for n in range(5)]))
        exc = self.refused({'operation': 'pm.import', 'alias': PROD, 'mode': 'preview',
                            'csv_b64': api.to_b64(self.file.read_text(encoding='utf-8'))}, 'no_valid_row')
        self.assertIsNone(exc.__context__)
        code, out, err = self.cli('import', PROD, str(self.file))
        self.assertEqual(code, 3, out + err)
        self.assertNotIn('Traceback', out + err)
        # Five rows with two fields each (field_count), then one unbalanced quote (bad_quoting).
        data = (edge_csv([('Good', 'https://good.example.test', 'user', CSV2, '')]) + b'x,y\r\n' * 5
                + b'Bad,"https://bad.example.test,user,x\r\n')
        self.file.write_bytes(data)
        with patch.object(api, 'MAX_REFUSED_LISTED', 2):
            plan = self.json_ok('import', PROD, str(self.file), '--json', code=1)
            human = self.ok('import', PROD, str(self.file), code=1)
        self.assertEqual(plan['preview']['refused'], [{'row': 3, 'reason': 'field_count'},
                                                      {'row': 4, 'reason': 'field_count'}])
        self.assertEqual(plan['preview']['counts']['rows_refused'], 6)
        self.assertIn('refused rows (the first 2 of 6): 3 (field_count), 4 (field_count)', human)
        plan = self.json_ok('import', PROD, str(self.file), '--json', code=1)
        self.assertIn({'row': 8, 'reason': 'bad_quoting'}, plan['preview']['refused'])
        self.assertIn('bad_quoting can make the rows after it read wrongly', self.ok('import', PROD, str(self.file),
                                                                                    code=1))

    def test_a_file_at_the_limit_crosses_the_socket_and_one_over_it_is_never_sent(self):
        rows, size = [], 0
        while True:
            row = ('Site %d' % len(rows), 'https://s%d.example.test' % len(rows), 'user%d' % len(rows),
                   'sntl-csv-bulk %d %s' % (len(rows), 'x' * 200), '')
            size += len(','.join(row)) + 2
            if size > api.MAX_CSV - 200:
                break
            rows.append(row)
        data = edge_csv(rows, bom=False)
        self.assertLessEqual(len(data), api.MAX_CSV)
        self.file.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        done = self.json_ok('import', PROD, str(self.file), '--sha256', digest, '--json', 'apply', who='orca_agent')
        self.assertEqual((done['result']['counts']['accounts_new'], done['result']['counts']['rows_refused']),
                         (len(rows), 0))
        self.assertEqual(len(self.json_ok('tree', PROD, '--json')['accounts']), len(rows) + 1)
        sent = len(self.answers)
        self.file.write_bytes(data + b'X' * (api.MAX_CSV + 1 - len(data)))
        code, _, err = self.cli('import', PROD, str(self.file), who='orca_agent')
        self.assertEqual((code, err.strip(), len(self.answers)), (3, api.MESSAGES['too_large'], sent))

    def test_an_agent_imports_and_a_changed_file_is_refused_before_anything_is_sent(self):
        self.json_ok('import', PROD, str(self.file), '--sha256', self.digest, '--json', 'apply', code=1,
                     who='coding_worker')
        self.assertEqual(self.account('/web/multi-example-test/user3/')['history'][0]['added_by'],
                         {'source': 'import', 'principal': 'coding_worker'})
        sent = len(self.answers)
        self.file.write_bytes(self.file.read_bytes() + b'More,https://more.example.test,u,sntl-csv5,\r\n')
        code, out, err = self.cli('import', PROD, str(self.file), '--sha256', self.digest, 'apply', who='orca_agent')
        self.assertEqual(code, 3)
        self.assertIn('The file changed since its plan', err)
        self.assertEqual(len(self.answers), sent, 'nothing was sent')
        # A file that is not UTF-8 at all, and one with no row to import: refused whole, by their own codes.
        self.file.write_bytes('name,url,username,password\r\nX,https://x.test,u,p\r\n'.encode('utf-16'))
        code, _, err = self.cli('import', PROD, str(self.file), who='orca_agent')
        self.assertEqual((code, err.strip()), (3, api.MESSAGES['not_utf8']))
        self.file.write_bytes(b'name,url,username,password,note\r\n')
        code, _, err = self.cli('import', PROD, str(self.file), who='orca_agent')
        self.assertEqual((code, err.strip()), (3, api.MESSAGES['no_valid_row']))
        self.scan()


# ======================================================================================================
# Sync (R6) and bulk sync (R7), checked against FakeInfisical by private readback
# ======================================================================================================

class Sync(Case):
    SITES = (('/web/github-com/dev1/', 'GitHub', 'https://github.com'),
             ('/web/vercel-com/dev1/', 'Vercel', 'https://vercel.com'),
             ('/web/neon-tech/dev1/', 'Neon', 'https://console.neon.tech'),
             ('/web/unifi/admin/', 'UniFi', 'http://192.168.99.3'),
             ('/web/google-com/dev1/', 'Google', 'https://accounts.google.com'),
             ('/web/example-org/user9/', 'Example Org', 'https://example.org'))

    def setUp(self):
        super().setUp()
        for n, (path, label, origin) in enumerate(self.SITES):
            self.json_ok('account', 'add', PROD, path, '--label', label, '--origin', origin, '--username',
                         path.split('/')[3], '--with-password', '--stdin', 'apply',
                         stdin=('P@ss-%d sntl-pw1 %s' % (n, label)).encode('utf-8'))
        self.ids = {path: self.account(path)['id'] for path, _, _ in self.SITES}

    def remote(self, path, key):
        stored = self.server.stored(path.rstrip('/'), key)
        return None if stored is None else pm.decode(stored)

    def test_on_now_off_for_one_account_follow_the_default_and_leave_foreign_keys(self):
        path = '/web/github-com/dev1/'
        value = self.get(PROD, 'GITHUB_COM_DEV1_PASSWORD')
        on = self.json_ok('sync', 'on', PROD, 'github', '--json', 'apply')
        [result] = on['results']
        self.assertEqual((result['outcome'], result['path'], result['marked']), ('added', path, True))
        self.assertEqual(self.remote(path, 'PASSWORD'), value)
        record = json.loads(self.remote(path, 'ACCOUNT'))
        self.assertEqual(record, {'schema_version': 2, 'id': self.ids[path], 'label': 'GitHub', 'service': 'github-com',
                                  'username': 'dev1', 'origins': ['https://github.com'], 'login_url': None,
                                  'auth': 'password'})
        self.assertEqual(self.json_ok('sync', 'now', PROD, 'github', '--json', 'apply')['results'][0]['outcome'],
                         'unchanged')
        # The owner's direct Default switch: the marked account follows at once.
        e2 = self.add_password(PW2, 'GITHUB_COM_DEV1')
        self.assertEqual(self.remote(path, 'PASSWORD'), value, 'a non-Default entry is never synced')
        switched = self.json_ok('default', PROD, 'GITHUB_COM_DEV1', e2, 'apply')
        self.assertEqual((switched['action'], switched['default'], switched['sync']['outcome']),
                         ('set_default', e2, 'updated'))
        self.assertEqual(switched['sync']['changed'], {'password': True, 'fields': []})
        self.assertEqual(switched['sync']['versions'], {'before': {'PASSWORD': 1, 'ACCOUNT': 1},
                                                        'after': {'PASSWORD': 2, 'ACCOUNT': 1}})
        self.assertEqual(self.remote(path, 'PASSWORD'), PW2)
        # A value edited in Infisical's web UI: kept in the history (not as the Default) before it is overwritten.
        self.server.envs['prod']['secrets'][(path.rstrip('/'), 'PASSWORD')].update(value=pm.encode(PW3), version=3)
        now = self.json_ok('sync', 'now', PROD, 'github', '--json', 'apply')['results'][0]
        self.assertEqual((now['outcome'], now['changed']['password'], len(now['history_added'])), ('updated', True, 1))
        account = self.account(path)
        self.assertEqual(account['default'], e2)
        [kept] = [e for e in account['history'] if e['id'] == now['history_added'][0]]
        self.assertEqual((kept['value'], kept['added_by']['source']), (PW3, 'infisical'))
        self.assertEqual(self.remote(path, 'PASSWORD'), PW2)
        # Off: PASSWORD, then ACCOUNT, by identity; a foreign key and its folder stay, reported.
        self.server.put('prod', path.rstrip('/'), 'OTHER_KEY', 'x')
        off = self.json_ok('sync', 'off', PROD, 'github', '--json', 'apply')['results'][0]
        self.assertEqual((off['outcome'], off['marked'], off['foreign_keys']), ('removed', False, ['OTHER_KEY']))
        self.assertIsNone(self.remote(path, 'PASSWORD'))
        self.assertIsNone(self.remote(path, 'ACCOUNT'))
        self.assertEqual(self.server.stored(path.rstrip('/'), 'OTHER_KEY'), 'x')
        self.assertEqual(self.account(path)['sync']['state'], 'unmarked')
        # Unmarked: never written, by any path.
        code, out, _ = self.cli('sync', 'now', PROD, 'github', '--json', 'apply')
        self.assertEqual((code, json.loads(out)['results'][0]['outcome']), (1, 'refused'))
        writes = [c for c in self.server.calls if c[0] in ('POST', 'PATCH', 'DELETE')]
        self.json_ok('default', PROD, 'GITHUB_COM_DEV1', account['history'][0]['id'], 'apply')
        self.assertEqual([c for c in self.server.calls if c[0] in ('POST', 'PATCH', 'DELETE')], writes)
        syncs = self.audit(op='pm.sync')
        self.assertEqual([(e['principal'], e['action'], e['outcome']) for e in syncs if e.get('account') == self.ids[path]],
                         [('owner', 'present', 'added'), ('owner', 'on', 'ok'), ('owner', 'present', 'unchanged'),
                          ('owner', 'now', 'ok'), ('owner', 'present', 'updated'), ('owner', 'present', 'updated'),
                          ('owner', 'now', 'ok'), ('owner', 'absent', 'removed'), ('owner', 'off', 'ok'),
                          ('owner', 'now', 'refused')])
        self.scan(value_commands=('get',))

    def test_a_first_sync_whose_broker_died_is_removed_at_its_own_path(self):
        """#1330: the store has the path and what may have been written before each send, so sync off, also after a
        move, finds it. The broker dies as a process does: nothing of the engine or the operation catches it."""
        class Died(BaseException):
            pass

        def die(_server):
            raise Died()
        path, new = '/web/github-com/dev1/', '/web/github-com/dev1-moved/'
        for key in ('ACCOUNT', 'PASSWORD'):
            for move in (False, True):
                with self.subTest(key=key, move=move):
                    self.server.fault(lambda m, r, q, b, key=key: m == 'POST' and r == '/api/v4/secrets/' + key,
                                      'then', then=die)
                    with patch.object(threading, 'excepthook', lambda args: None):
                        code, _, _ = self.cli('sync', 'on', PROD, path, '--json', 'apply')
                    self.assertNotEqual(code, 0)
                    self.assertIsNotNone(self.remote(path, key), 'Infisical has it')
                    sync = self.account(path)['sync']
                    self.assertEqual((sync['marked'], sync['remote']['path'], sync['remote'][key.lower()]),
                                     (True, path, {'id': None, 'version': None}))
                    if move:                      # the move syncs, and dies as well before it cleans the first path
                        self.server.fault(lambda m, r, q, b: m == 'DELETE', 'then', then=die)
                        with patch.object(threading, 'excepthook', lambda args: None):
                            self.cli('account', 'move', PROD, path, '--to', new, 'apply')
                        self.assertEqual(self.account(new)['sync']['remote']['path'], path)
                    here = new if move else path
                    off = self.json_ok('sync', 'off', PROD, here, '--json', 'apply')['results'][0]
                    self.assertEqual((off['outcome'], off['marked']), ('removed', False))
                    self.assertEqual([k for k in self.server.envs['prod']['secrets'] if 'github' in k[0]], [])
                    if move:
                        self.json_ok('account', 'move', PROD, new, '--to', path, 'apply')

    def test_what_sync_wrote_is_adopted_exactly_into_a_fresh_store(self):
        # om_pm_sync writes schema-2 ACCOUNT records; the R1 adoption (4.4 discovery and read code) reads them back,
        # ids and exact values kept, marked synced. A rerun changes nothing.
        self.json_ok('sync', 'on', PROD, 'github', 'unifi', '--json', 'apply')
        e2 = self.add_password(PW1, 'GITHUB_COM_DEV1')
        self.json_ok('default', PROD, 'GITHUB_COM_DEV1', e2, 'apply')
        fresh = tempfile.TemporaryDirectory(prefix='cepm2')
        self.addCleanup(fresh.cleanup)
        os.chmod(fresh.name, 0o700)
        other = pms.Store(fresh.name, clock=lambda: self.now[0])
        summary = pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=other)
        self.assertEqual(summary['partitions']['prod'], {'state': 'complete', 'adopted_now': 3, 'adopted': 3,
                                                          'failed': 0, 'unmanaged': 1})
        adopted = other.body()['partitions']['prod']['accounts']
        for path in ('/web/github-com/dev1/', '/web/unifi/admin/'):
            here, there = self.account(path), adopted[self.ids[path]]
            self.assertEqual({k: there[k] for k in ('path', 'label', 'service', 'username', 'origins', 'auth')},
                             {k: here[k] for k in ('path', 'label', 'service', 'username', 'origins', 'auth')})
            self.assertEqual(pms.default_entry(there)['value'], pms.default_entry(here)['value'])
            self.assertEqual((there['sync']['marked'], there['sync']['state']), (True, 'synced'))
            self.assertEqual(len(there['history']), 1, 'Infisical holds the Default only')
        self.assertEqual(pms.default_entry(adopted[self.ids['/web/github-com/dev1/']])['value'], PW1)
        generation = other.load()['generation']
        pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=other)
        self.assertEqual(other.load()['generation'], generation)

    def test_a_bulk_request_resolves_names_and_one_failure_leaves_the_others(self):
        names = ('github', 'vercel', 'neon', 'unifi', 'google', 'example', 'nosuchsite')
        plan = self.json_ok('sync', 'on', PROD, *names, '--json', code=1)
        status = {r['name']: (r['status'], len(r['accounts'])) for r in plan['resolution']}
        self.assertEqual(status, {'github': ('ok', 1), 'vercel': ('ok', 1), 'neon': ('ok', 1), 'unifi': ('ok', 1),
                                  'google': ('ok', 1), 'example': ('ambiguous', 2), 'nosuchsite': ('not_found', 0)})
        self.assertEqual(self.server.calls, [], 'a plan reaches nothing')
        self.server.fault(lambda m, r, q, body: 'neon-tech' in json.dumps([q, body]), 'status:429')
        for who in ('orca_agent', 'hermes'):
            if who == 'hermes':
                # Hermes's row is the same requests: pm.resolve, then one pm.sync per account.
                found = self.call({'operation': 'pm.resolve', 'alias': PROD, 'names': list(names)}, who='hermes')
                self.assertEqual([r['status'] for r in found['resolution']], [r['status'] for r in plan['resolution']])
                results = [self.call({'operation': 'pm.sync', 'alias': PROD, 'account': a['id'], 'action': 'now'},
                                     who='hermes') for r in found['resolution'] if r['status'] == 'ok'
                           for a in r['accounts']]
                self.assertEqual([r['outcome'] for r in results], ['unchanged'] * 5)
                continue
            done = self.json_ok('sync', 'on', PROD, *names, '--json', 'apply', code=1, who=who)
            outcomes = {r['path']: r['outcome'] for r in done['results']}
            self.assertEqual(outcomes, {'/web/github-com/dev1/': 'added', '/web/vercel-com/dev1/': 'added',
                                        '/web/neon-tech/dev1/': 'rate_limited', '/web/unifi/admin/': 'added',
                                        '/web/google-com/dev1/': 'added'})
            neon = self.account('/web/neon-tech/dev1/')['sync']
            self.assertEqual((neon['marked'], neon['state']), (True, 'failed'), 'marked and pending')
            self.assertIsNone(self.remote('/web/neon-tech/dev1/', 'PASSWORD'))
            for path in ('/web/github-com/dev1/', '/web/unifi/admin/'):
                self.assertEqual(self.remote(path, 'PASSWORD'), self.get(PROD, pms.names(path)[0] + '_PASSWORD'))
            retry = self.json_ok('sync', 'now', PROD, 'neon', '--json', 'apply', who=who)
            self.assertEqual(retry['results'][0]['outcome'], 'added')
            human = self.ok('sync', 'now', PROD, *names[:5], 'apply', who=who)
            self.assertIn('5 of 5 account(s) done.', human)
        # --all takes every match of an ambiguous name.
        both = {r['path']: r for r in self.json_ok('sync', 'on', PROD, 'example', '--all', '--json', 'apply')['results']}
        self.assertEqual(both['/web/example-org/user9/']['outcome'], 'added')
        # The adopted account was marked synced with its 4.4 (schema 1) record: its first sync rewrites the record
        # as schema 2 and leaves the password, which already matched.
        self.assertEqual((both[EXAMPLE]['outcome'], both[EXAMPLE]['changed']['password']), ('updated', False))
        self.assertIn('record', both[EXAMPLE]['changed']['fields'])
        self.assertEqual(json.loads(self.remote(EXAMPLE, 'ACCOUNT'))['schema_version'], 2)
        self.assertNotIn('note', json.loads(self.remote(EXAMPLE, 'ACCOUNT')), 'the 4.4 record\'s note is not mirrored')
        self.assertEqual(self.remote(EXAMPLE, 'PASSWORD'), PW1)
        self.scan(value_commands=('get',))



class NotesAndSeeds(Case):
    """Notes, and the seed behind its own switch, follow a synced account (#1252)."""

    def remote_value(self, key, path=EXAMPLE):
        stored = self.server.stored(path.rstrip('/'), key)
        return None if stored is None else pm.decode(stored)

    def note(self, *argv, stdin=b''):
        return self.json_ok('note', PROD, EXAMPLE_NAME, *argv, 'apply', stdin=stdin)

    def test_a_note_follows_every_edit_and_no_output_holds_it(self):
        self.assertEqual(self.note('--stdin', stdin=NOTE.encode())['sync']['outcome'], 'updated')
        self.assertEqual(self.remote_value('NOTE'), NOTE)
        self.assertEqual(self.note('--stdin', stdin=NOTE2.encode())['sync']['changed'], {'password': False, 'fields': ['note']})
        self.assertEqual(self.remote_value('NOTE'), NOTE2)
        self.assertNotIn('sync', self.note('--stdin', stdin=NOTE2.encode()), 'the same note is no change')
        item = self.server.envs['prod']['secrets'][(EXAMPLE.rstrip('/'), 'NOTE')]
        item.update(value=pm.encode(NOTE), version=item['version'] + 1)
        self.assertIn('the note edited in Infisical was merged', self.ok('sync', 'now', PROD, EXAMPLE, 'apply'))
        self.assertEqual(self.account(EXAMPLE)['note'], NOTE2 + '\n\n' + NOTE)
        self.assertEqual(self.remote_value('NOTE'), NOTE2 + '\n\n' + NOTE)
        self.assertEqual(self.note('--clear-note')['sync']['outcome'], 'updated')
        self.assertIsNone(self.remote_value('NOTE'))
        self.json_ok('sync', 'off', PROD, EXAMPLE, '--json', 'apply')
        self.assertNotIn('sync', self.note('--stdin', stdin=NOTE.encode()))
        self.assertIsNone(self.remote_value('NOTE'), 'an account that is not synced sends nothing')
        self.scan()

    def test_the_seed_switch_is_per_account_and_off_until_turned_on(self):
        self.server.envs['prod']['secrets'].pop((EXAMPLE.rstrip('/'), 'TOTP_SEED'))
        self.json_ok('sync', 'now', PROD, EXAMPLE, '--json', 'apply')
        self.assertIsNone(self.remote_value('TOTP_SEED'))
        self.assertNotIn('seed', self.view()['sync'])
        self.json_ok('sync', 'seed-on', PROD, EXAMPLE, '--json', 'apply')
        self.assertEqual((self.remote_value('TOTP_SEED'), self.view()['sync']['seed']), (SEED, True))
        self.assertIn('with the TOTP seed', self.ok('show', PROD, EXAMPLE_NAME))
        self.ok('remove', PROD, EXAMPLE_NAME + '_TOTP_SEED', 'apply')
        self.assertIsNone(self.remote_value('TOTP_SEED'))
        self.ok('set', PROD, EXAMPLE_NAME + '_TOTP_SEED', '--stdin', 'apply', stdin=SEED.encode())
        self.assertEqual(self.remote_value('TOTP_SEED'), SEED)
        self.json_ok('sync', 'seed-off', PROD, EXAMPLE, '--json', 'apply')
        self.assertIsNone(self.remote_value('TOTP_SEED'))
        self.assertEqual(self.account(EXAMPLE)['totp']['seed'], SEED, 'dev keeps it')
        self.json_ok('sync', 'seed-on', PROD, EXAMPLE, '--json', 'apply')
        self.json_ok('sync', 'off', PROD, EXAMPLE, '--json', 'apply')
        self.assertNotIn('seed', self.account(EXAMPLE)['sync'], 'turning sync off turns the switch off')
        self.refused({'operation': 'pm.sync', 'alias': PROD, 'account': EXAMPLE, 'action': 'seed-on'}, 'refused')
        # A different seed there: the account keeps syncing, the message names it, and sync can be turned off.
        for action in ('on', 'seed-on'):
            self.json_ok('sync', action, PROD, EXAMPLE, '--json', 'apply')
        item = self.server.envs['prod']['secrets'][(EXAMPLE.rstrip('/'), 'TOTP_SEED')]
        item.update(value=pm.encode('MFRGGZDF'), version=item['version'] + 1)
        self.assertEqual(self.note('--stdin', stdin=NOTE.encode())['sync']['outcome'], 'conflict')
        self.assertEqual(self.remote_value('NOTE'), NOTE)
        told = 'the TOTP seed Infisical holds for ' + EXAMPLE + ' is not the one here, so both stay'
        self.assertIn(told, self.ok('sync', 'now', PROD, EXAMPLE, 'apply', code=1))
        self.assertIn(told, self.ok('sync', 'off', PROD, EXAMPLE, 'apply'))
        self.assertEqual((self.remote_value('TOTP_SEED'), self.remote_value('PASSWORD')), ('MFRGGZDF', None))
        self.scan()

    def test_an_unconfirmed_note_and_seed_are_known_to_the_store_as_digests(self):
        self.server.envs['prod']['secrets'].pop((EXAMPLE.rstrip('/'), 'TOTP_SEED'))
        self.json_ok('sync', 'now', PROD, EXAMPLE, '--json', 'apply')
        self.server.fault(lambda m, r, q, b: m == 'PATCH' and r.endswith('/NOTE'), 'lost_after')
        self.cli('note', PROD, EXAMPLE_NAME, '--stdin', 'apply', stdin=NOTE.encode())
        self.assertEqual(self.remote_value('NOTE'), NOTE)
        self.assertEqual(self.account(EXAMPLE)['sync']['sent'], {'note': [hashlib.sha256(NOTE.encode()).hexdigest()]})
        self.assertNotIn('sent', self.view()['sync'])
        self.assertNotIn('merged', self.note('--clear-note')['sync'])
        self.assertEqual((self.account(EXAMPLE)['note'], self.remote_value('NOTE')), ('', None))
        self.assertNotIn('sent', self.account(EXAMPLE)['sync'])
        self.scan()

    def test_the_release_pass_writes_waiting_notes_once_and_no_seed(self):
        quiet = self.json_ok('account', 'add', PROD, '/web/quiet/user/', '--label', 'Quiet', 'apply')['account']
        self.ok('note', PROD, quiet, '--stdin', 'apply', stdin=NOTE2.encode())
        self.assertEqual(pms.notes_unsynced(self.body()), [('prod', self.adopted['id'])], 'marked accounts only')
        run = lambda: pm.sync_notes(self.catalog, lambda: s.Client(self.catalog['endpoint']))
        seed = self.server.envs['prod']['secrets'][(EXAMPLE.rstrip('/'), 'TOTP_SEED')]
        before = dict(seed)
        self.server.fault(lambda m, r, q, b: m == 'POST' and r.endswith('/NOTE'), 'status:429')
        self.assertEqual(run(), {'synced': 0, 'failed': 1, 'values_emitted': False})
        self.server.fault(lambda m, r, q, b: m == 'POST' and r.endswith('/NOTE'), 'lost')     # never arrived
        self.assertEqual(run(), {'synced': 0, 'failed': 1, 'values_emitted': False})
        self.assertEqual(pms.notes_unsynced(self.body()), [('prod', self.adopted['id'])], 'review a1.3: it still waits')
        self.assertEqual(run(), {'synced': 1, 'failed': 0, 'values_emitted': False})
        self.assertEqual((self.remote_value('NOTE'), seed), ('adopted note', before))
        self.assertIsNone(self.remote_value('NOTE', quiet))
        self.server.calls.clear()
        self.assertEqual(run(), {'synced': 0, 'failed': 0, 'values_emitted': False})
        self.assertEqual(self.server.calls, [])
        self.scan()

    def test_unsynced_counts_real_failures_only(self):
        for lines, count in (([('present', 'unavailable')], 1), ([('present', 'too_large')], 1),
                             ([('present', 'unavailable'), ('present', 'updated')], 0),
                             ([('absent', 'removed'), ('present', 'refused'), ('present', 'refused')], 0),
                             ([('absent', 'unavailable'), ('present', 'refused')], 1)):
            entries = [{'op': 'pm.sync', 'action': a, 'outcome': o, 'partition': 'p', 'account': 'x'} for a, o in lines]
            fake = types.SimpleNamespace(audit_entries=lambda match: [e for e in entries if match(e)])
            with self.subTest(lines), patch.object(pm, 'store', lambda: fake):
                self.assertEqual(pm.unsynced(), count)

    def test_a_sync_whose_sign_in_failed_says_so(self):
        with patch.object(FakeClient, 'authenticate', side_effect=s.SignInFailed(403)):
            code, out, _ = self.cli('sync', 'now', PROD, EXAMPLE, 'apply')
        self.assertEqual(code, 1)
        self.assertIn('unavailable: sign-in to Infisical failed (403)', out)
        self.assertEqual(pm.unsynced(), 1)
        self.assertEqual([e['sign_in'] for e in self.audit(op='pm.sync') if 'sign_in' in e], ['403'])
        self.assertNotIn('sign_in', json.dumps(self.body()), 'never stored')
        self.assertNotIn('sign_in', self.json_ok('sync', 'now', PROD, EXAMPLE, '--json', 'apply')['results'][0])
        self.assertEqual(pm.unsynced(), 0)
        self.scan()

    def test_a_release_pass_whose_broker_died_goes_on_from_what_it_recorded(self):
        """#1252 with #1330: through the real store. The account stays on the pass's list until its NOTE is confirmed,
        the next pass writes no second version of it, and sync off removes it."""
        class Died(BaseException):
            pass

        def die(_server):
            raise Died()
        run = lambda: pm.sync_notes(self.catalog, lambda: s.Client(self.catalog['endpoint']))
        seed = self.server.envs['prod']['secrets'][(EXAMPLE.rstrip('/'), 'TOTP_SEED')]
        before = dict(seed)
        self.server.fault(lambda m, r, q, b: m == 'POST' and r.endswith('/NOTE'), 'then', then=die)
        with self.assertRaises(Died):
            run()
        self.assertEqual(self.remote_value('NOTE'), 'adopted note', 'Infisical has it')
        sync = self.account(EXAMPLE)['sync']
        self.assertEqual((sync['remote']['path'], sync['remote']['note'], 'totp_seed' in sync['remote'], 'seed' in sync),
                         (EXAMPLE, {'id': None, 'version': None}, False, False))
        self.assertEqual(pms.notes_unsynced(self.body()), [('prod', self.adopted['id'])], 'it still waits')
        self.assertEqual(run(), {'synced': 1, 'failed': 0, 'values_emitted': False})
        self.assertEqual(pms.notes_unsynced(self.body()), [])
        self.assertEqual((self.account(EXAMPLE)['sync']['remote']['note']['version'], self.account(EXAMPLE)['note'], seed),
                         (1, 'adopted note', before))
        self.json_ok('sync', 'off', PROD, EXAMPLE, '--json', 'apply')
        self.assertEqual([k for k in self.server.envs['prod']['secrets'] if k[0] == EXAMPLE.rstrip('/')],
                         [(EXAMPLE.rstrip('/'), 'TOTP_SEED')])
        self.scan()

    def test_a_new_store_adopts_the_synced_note_with_its_identity(self):
        self.note('--stdin', stdin=NOTE.encode())
        fresh = pms.Store(self.base / 'fresh')
        with patch.object(pm, 'STATE', self.base / 'fresh'):
            (self.base / 'fresh').mkdir(mode=0o700)
            pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=fresh)
        body = fresh.body()
        [account] = body['partitions']['prod']['accounts'].values()
        self.assertEqual((account['note'], account['sync']['remote']['note']['version']), (NOTE, 1))
        self.assertEqual(pms.notes_unsynced(body), [])

    def test_an_imported_note_waits_as_pending(self):
        part = {'accounts': {self.adopted['id']: self.account(EXAMPLE)}}
        plan = {'creates': [], 'updates': [{'account': self.adopted['id'], 'append_note': 'more'}]}
        _, pending, _ = pm.apply_import(part, plan, 'prod', 1.0, lambda note, text: note + text)
        self.assertEqual((pending, part['accounts'][self.adopted['id']]['sync']['state']), (1, 'pending'))


# ======================================================================================================
# The Default (R4, OD14): the owner directly; an agent only by proposal, confirmed by the owner in Telegram
# ======================================================================================================

class Default(Case):
    def setUp(self):
        super().setUp()
        self.e2 = self.add_password(PW2)
        self.e3 = self.add_password(PW3)

    def remote_password(self):
        return pm.decode(self.server.stored(EXAMPLE.rstrip('/'), 'PASSWORD'))

    def test_the_owner_switches_the_default_of_an_account_with_three_entries_directly(self):
        plan = self.json_ok('default', PROD, EXAMPLE_NAME, self.e3)
        self.assertEqual((plan['mode'], plan['route'], plan['old_entry'], plan['new_entry']),
                         ('plan', 'direct', self.e1, self.e3))
        done = self.json_ok('default', PROD, EXAMPLE_NAME, self.e3, 'apply')
        self.assertEqual((done['mode'], done['action'], done['default'], done['sync']['outcome']),
                         ('applied', 'set_default', self.e3, 'updated'))
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD'), PW3, 'get follows the Default')
        self.assertEqual(self.remote_password(), PW3, 'the marked account follows without a question')
        self.assertEqual(self.relayed, [], 'nobody is asked')
        self.assertEqual(self.json_ok('default', PROD, EXAMPLE_NAME, self.e3, 'apply')['mode'], 'unchanged')
        [write] = self.audit(op='pm.write', action='set_default')
        self.assertEqual((write['principal'], write['entries'], write['outcome'], write.get('channel')),
                         ('owner', [self.e3], 'ok', None))
        self.scan(value_commands=('get',))

    def test_an_agents_proposal_shows_both_values_and_applies_only_on_the_owners_telegram_reply(self):
        def owner_confirms():
            [asked] = self.relayed
            self.reply = self.relay(asked['request']['request_id'])
        self.ticks.append(owner_confirms)
        code, out, err = self.cli('default', PROD, EXAMPLE_NAME, self.e2, 'apply', who='orca_agent')
        self.assertEqual((code, err), (0, ''))
        # What the agent shows the owner (OD14): the account and both passwords, labelled, exactly.
        [asked] = self.relayed
        proposal = asked['request']['request_id']
        self.assertIn('Default change proposed to the owner (proposal ' + proposal + ').', out)
        self.assertIn('Account: Example — https://example.test, user user1 (' + EXAMPLE + ')', out)
        self.assertIn('old (current Default): ' + json.dumps(PW1, ensure_ascii=False) + '   (a JSON string', out)
        self.assertIn('new (proposed Default): ' + PW2 + '\n', out)
        self.assertIn('OS asked the owner in Telegram and the private UI to confirm or decline', out)
        self.assertIn('Outcome: applied. The owner confirmed in Telegram at ', out)
        self.assertIn('the Default is now entry ' + self.e2 + '.', out)
        # The first sync after adoption also rewrites the 4.4 record as schema 2; the seed is no key sync manages.
        self.assertIn('Sync to Infisical: updated (password, schema_version, login_url, record, note); PASSWORD v1→v2, '
                      'ACCOUNT v1→v2, NOTE v-→v1; keys OS does not manage, left in place: TOTP_SEED', out)
        # What the relay was asked: the binding, the labels, and the two values in a sealed memory file.
        request = asked['request']
        self.assertEqual({k: request[k] for k in ('v', 'op', 'alias', 'expires_in_s', 'binding')},
                         {'v': 1, 'op': 'confirm.request', 'alias': PROD, 'expires_in_s': 900,
                          'binding': {'account': self.adopted['id'], 'old_entry': self.e1, 'new_entry': self.e2}})
        self.assertEqual(request['labels'], {'proposer': 'an Orca agent', 'account': 'Example',
                                             'site': 'https://example.test',
                                             'username': 'user1', 'kind': 'switch'})
        self.assertEqual(asked['values'], {'old': PW1, 'new': PW2})
        self.assertEqual(asked['seals'] & (fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW
                                           | fcntl.F_SEAL_SEAL), fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK
                         | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        self.assertNotIn(PW1, json.dumps(request, ensure_ascii=False))
        # The relay's answer, then the follow-up sync recorded in the proposal and the account.
        self.assertEqual(self.reply, {'ok': True, 'result': {'state': 'applied', 'account': self.adopted['id'],
                                                             'revision': self.account(EXAMPLE)['revision'],
                                                             'sync': 'pending'}})
        self.assertEqual(self.account(EXAMPLE)['default'], self.e2)
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD', who='orca_agent'), PW2)
        self.assertEqual(self.remote_password(), PW2)
        view = self.json_ok('proposal', 'show', PROD, proposal, '--json', who='orca_agent')
        self.assertEqual((view['state'], view['decided']['channel'], view['sync']['outcome']),
                         ('applied', 'telegram', 'updated'))
        self.assertEqual(self.account(EXAMPLE)['sync']['state'], 'synced')
        # The audit: the proposal by the agent, the confirmation by the relay on Telegram, the follow-up sync.
        [proposed] = self.audit(op='pm.propose')
        self.assertEqual((proposed['principal'], proposed['action'], proposed['entries'], proposed['proposal']),
                         ('orca_agent', 'switch', [self.e1, self.e2], proposal))
        [confirmed] = self.audit(op='pm.confirm')
        self.assertEqual((confirmed['principal'], confirmed['channel'], confirmed['action'], confirmed['entries'],
                          confirmed['outcome'], confirmed['evidence']['prompt_message_id']),
                         ('relay', 'telegram', 'confirm', [self.e1, self.e2], 'ok', asked['message_id']))
        self.assertEqual(self.audit(op='pm.sync')[-1]['outcome'], 'updated')
        self.scan(value_commands=('get', 'default'))

    def test_an_agents_proposal_declined_expired_or_stale_changes_nothing(self):
        # Declined: an add_default proposal. Its value waited in the proposal, so the account is exactly as it was.
        before = self.account(EXAMPLE)
        code, out, _ = self.cli('password', 'add', PROD, EXAMPLE_NAME, '--stdin', '--default', '--wait', '0', '--json',
                                'apply', who='coding_worker', stdin=PW4.encode('utf-8'))
        proposed = json.loads(out)
        self.assertEqual((code, proposed['outcome'], proposed['old']['value'], proposed['new']['value']),
                         (4, 'pending', PW1, PW4))
        proposal = proposed['proposal']['id']
        self.assertEqual(self.relay(proposal, 'decline'), {'ok': True, 'result': {
            'state': 'declined', 'account': self.adopted['id'], 'revision': self.account(EXAMPLE)['revision'],
            'sync': None}})
        code, out, _ = self.cli('proposal', 'wait', PROD, proposal, who='coding_worker')
        self.assertEqual(code, 5)
        self.assertIn('Outcome: declined. The owner declined; nothing changed.', out)
        self.assertEqual(self.account(EXAMPLE), before, 'a decline changes nothing (R4, PoD#5)')
        self.assertEqual(self.relay(proposal)['code'], 'proposal_used', 'single use')
        # Expired: nobody answered within 900 s.
        code, out, _ = self.cli('default', PROD, EXAMPLE_NAME, self.e3, '--wait', '0', '--json', 'apply',
                                who='admin_agent')
        proposal = json.loads(out)['proposal']['id']
        self.assertEqual(code, 4)
        self.advance(api.PROPOSAL_EXPIRY_S + 1)
        self.assertEqual(self.relay(proposal), {'ok': False, 'code': 'proposal_expired'})
        self.assertEqual(self.cli('proposal', 'wait', PROD, proposal, who='admin_agent')[0], 6)
        # Stale: the owner changed the Default meanwhile.
        code, out, _ = self.cli('default', PROD, EXAMPLE_NAME, self.e2, '--wait', '0', '--json', 'apply',
                                who='orca_agent')
        proposal = json.loads(out)['proposal']['id']
        self.json_ok('default', PROD, EXAMPLE_NAME, self.e3, 'apply')
        self.assertEqual(self.relay(proposal), {'ok': False, 'code': 'proposal_stale'})
        code, out, _ = self.cli('proposal', 'wait', PROD, proposal, who='orca_agent')
        self.assertEqual(code, 7)
        self.assertIn('Outcome: stale.', out)
        self.assertEqual(self.account(EXAMPLE)['default'], self.e3, "the owner's change, not the agent's")
        # Forged and mismatched confirmations: another account or entry, a nonce, an agent recording one itself.
        code, out, _ = self.cli('default', PROD, EXAMPLE_NAME, self.e1, '--wait', '0', '--json', 'apply',
                                who='orca_agent')
        proposal = json.loads(out)['proposal']['id']
        asked = self.relayed[-1]['request']
        binding = dict(asked['binding'], nonce=asked['nonce'])
        for wrong in ({'new_entry': self.e2}, {'old_entry': self.e1}, {'nonce': '0' * 32}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.relay(proposal, binding=dict(binding, **wrong)),
                                 {'ok': False, 'code': 'binding_mismatch'})
        self.assertEqual(self.relay(proposal, evidence={'update_id': 1, 'prompt_message_id': 9, 'reply_message_id': 2}),
                         {'ok': False, 'code': 'binding_mismatch'}, 'a reply to another message')
        for who in ('orca_agent', 'hermes'):
            with self.subTest(who=who):
                self.refused({'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal, 'decision': 'confirm',
                              'binding': binding, 'channel': 'telegram'}, 'refused', who=who)
        self.assertEqual(self.relay(proposal, channel='ui'), {'ok': False, 'code': 'refused'})
        self.assertEqual(self.account(EXAMPLE)['default'], self.e3)
        self.assertEqual(self.json_ok('proposal', 'show', PROD, proposal, '--json', code=4)['state'], 'pending')
        outcomes = [(e['principal'], e.get('action'), e['outcome'], e.get('channel')) for e in self.audit(op='pm.confirm')]
        self.assertEqual(outcomes, [('relay', 'decline', 'ok', 'telegram'), ('relay', 'confirm', 'proposal_used', 'telegram'),
                                    ('relay', 'confirm', 'proposal_expired', 'telegram'),
                                    ('relay', 'confirm', 'proposal_stale', 'telegram')]
                         + [('relay', 'confirm', 'binding_mismatch', 'telegram')] * 4
                         + [('orca_agent', None, 'refused', None), ('hermes', None, 'refused', None),
                            ('relay', None, 'refused', None)])
        self.scan(value_commands=('get', 'password', 'default'))

    def ui_confirm(self, proposal, decision='confirm'):
        """The owner's private UI deciding a proposal: the controller acting for owner_ui, channel ui."""
        request = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal['id'], 'decision': decision,
                   'channel': 'ui', 'on_behalf': 'owner_ui',
                   'binding': {'account': proposal['account'], 'old_entry': proposal['old_entry'],
                               'new_entry': proposal['new_entry'], 'nonce': proposal['nonce']}}
        answer = s.broker_answer(self.converse(json.dumps(request).encode('utf-8'), 'controller', b.BROKER))
        self.assertTrue(answer.get('ok'), answer)
        return answer['result']

    def test_a_proposal_telegram_cannot_show_waits_on_the_ui_card(self):
        """PR B: when Telegram cannot show a proposal, the agent still gets it with its labelled values and is told it
        waits on the private UI's card; the relay can never confirm it."""
        for answer, code in (({'ok': False, 'sent': False, 'error': 'too_long'}, 'too_long'),
                             (ConnectionRefusedError(111, 'synthetic'), 'relay_unavailable')):
            with self.subTest(code=code):
                known = set(self.body()['proposals'])
                failing = contextlib.nullcontext() if isinstance(answer, dict) else \
                    patch.object(pm, 'relay_control', side_effect=answer)
                self.relay_answer = answer if isinstance(answer, dict) else None
                with failing:
                    got = self.cli('default', PROD, EXAMPLE_NAME, self.e3, '--wait', '0', 'apply', who='orca_agent')
                self.assertIn('the private UI', got[1])
                [proposal] = [p for i, p in self.body()['proposals'].items() if i not in known]
                self.assertEqual((proposal['state'], proposal['channels'], proposal['telegram']), ('pending', ['ui'], None))
                request = {'operation': 'pm.confirm', 'alias': PROD, 'proposal': proposal['id'], 'decision': 'decline',
                           'channel': 'telegram', 'binding': {'account': proposal['account'],
                                                              'old_entry': proposal['old_entry'],
                                                              'new_entry': proposal['new_entry'],
                                                              'nonce': proposal['nonce']}}
                payload = json.dumps(request).encode('utf-8')
                self.assertEqual(s.broker_answer(self.converse(payload, 'relay', b.RELAY)),
                                 {'ok': False, 'code': 'refused'})
                self.assertEqual(self.ui_confirm(proposal, 'decline')['state'], 'declined')
        self.relay_answer = None
        self.assertEqual(self.account(EXAMPLE)['default'], self.e1)

    def test_an_agent_removes_the_default_only_by_proposal_and_the_owner_restores_it(self):
        def owner_confirms():
            self.relay(self.relayed[-1]['request']['request_id'])
        self.ticks.append(owner_confirms)
        code, out, _ = self.cli('password', 'remove', PROD, EXAMPLE_NAME, self.e1, '--successor', self.e3, 'apply',
                                who='orca_agent')
        self.assertEqual(code, 0, out)
        self.assertIn('new (proposed Default): ' + PW3, out)
        account = self.account(EXAMPLE)
        self.assertEqual((account['default'], [e['id'] for e in account['history']]), (self.e3, [self.e2, self.e3]))
        self.assertEqual(self.remote_password(), PW3)
        [item] = self.json_ok('removed', PROD, '--json')['items']
        self.assertEqual((item['kind'], item['entry']['id'], item['entry']['was_default'], item['removed_by']),
                         ('entry', self.e1, True, {'principal': 'orca_agent'}))
        # The owner restores it exactly: a history entry, never the Default.
        self.json_ok('restore', PROD, item['item'], 'apply')
        account = self.account(EXAMPLE)
        self.assertEqual((account['default'], [e['id'] for e in account['history']]),
                         (self.e3, [self.e2, self.e3, self.e1]))
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD', '--entry', self.e1), PW1)
        self.scan(value_commands=('get', 'password'))


# ======================================================================================================
# Remove and restore (R4): entries and accounts, by agents and the owner
# ======================================================================================================

class RemoveRestore(Case):
    def test_entries_and_accounts_come_back_exactly(self):
        e2 = self.add_password(PW2, who='orca_agent')
        self.json_ok('password', 'remove', PROD, EXAMPLE_NAME, e2, 'apply', who='orca_agent')
        [item] = self.json_ok('removed', PROD, '--json', who='orca_agent')['items']
        plan = self.json_ok('restore', PROD, item['item'], who='orca_agent')
        self.assertEqual((plan['mode'], plan['request']['account']), ('plan', self.adopted['id']))
        self.json_ok('restore', PROD, item['item'], 'apply', who='orca_agent')           # an agent restores
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD', '--entry', e2, who='orca_agent'), PW2)
        self.assertEqual(self.account(EXAMPLE)['default'], self.e1)
        # A synced account: unsynced first (its Infisical copy goes, by identity), then removed, recoverably.
        self.assertIsNotNone(self.server.stored(EXAMPLE.rstrip('/'), 'PASSWORD'))
        removed = self.json_ok('account', 'remove', PROD, EXAMPLE, 'apply', who='admin_agent')
        self.assertEqual((removed['action'], removed['sync']['outcome']), ('remove_account', 'removed'))
        self.assertIsNone(self.server.stored(EXAMPLE.rstrip('/'), 'PASSWORD'))
        self.assertIsNone(self.server.stored(EXAMPLE.rstrip('/'), 'ACCOUNT'))
        self.assertEqual(self.server.stored(EXAMPLE.rstrip('/'), 'TOTP_SEED'), pm.encode(SEED), 'not managed by sync')
        self.assertEqual(self.json_ok('tree', PROD, '--json')['accounts'], [])
        code, _, err = self.cli('get', PROD, EXAMPLE_NAME + '_PASSWORD')
        self.assertEqual((code, err.strip()), (3, s.MESSAGES['absent']))
        [item] = self.json_ok('removed', PROD, '--json')['items']
        self.assertEqual((item['kind'], item['account']['path'], item['removed_by']),
                         ('account', EXAMPLE, {'principal': 'admin_agent'}))
        # The owner restores it with its own Default and history; it is no longer marked for sync.
        self.json_ok('restore', PROD, item['item'], 'apply')
        account = self.account(EXAMPLE)
        self.assertEqual((account['id'], account['default'], [e['id'] for e in account['history']], account['note']),
                         (self.adopted['id'], self.e1, [self.e1, e2], 'adopted note'))
        self.assertFalse(account['sync']['marked'])
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD'), PW1)
        restores = [(e['principal'], e['outcome']) for e in self.audit(op='pm.write', action='restore')]
        self.assertEqual(restores, [('orca_agent', 'ok'), ('owner', 'ok')])
        self.assertEqual([(e['principal'], e['action'], e['outcome']) for e in self.audit(op='pm.sync')],
                         [('admin_agent', 'absent', 'removed')])
        self.scan(value_commands=('get',))




# ======================================================================================================
# The CLI's other reads against the real broker: audit, removed, list, info, the 4.4 verbs, the command line
# ======================================================================================================

class Reads(Case):
    def test_the_audit_verb_shows_what_the_store_recorded(self):
        e2 = self.add_password(PW2)
        self.get(PROD, EXAMPLE_NAME + '_PASSWORD', '--entry', e2, who='orca_agent')

        def owner_confirms():
            self.relay(self.relayed[-1]['request']['request_id'])
        self.ticks.append(owner_confirms)
        self.cli('default', PROD, EXAMPLE_NAME, e2, 'apply', who='orca_agent')
        audit = self.json_ok('audit', PROD, EXAMPLE_NAME, '--json')['entries']
        self.assertEqual(audit, list(reversed([e for e in self.store().audit_entries()
                                               if e.get('account') == self.adopted['id']])))
        ops = [(e['principal'], e['op'], e.get('action'), e.get('entries'), e.get('channel')) for e in audit]
        self.assertEqual(ops[:3], [('relay', 'pm.sync', 'present', None, None),
                                   ('relay', 'pm.confirm', 'confirm', [self.e1, e2], 'telegram'),
                                   ('orca_agent', 'pm.propose', 'switch', [self.e1, e2], None)])
        self.assertIn(('orca_agent', 'pm.get', 'PASSWORD', [e2], None), ops)
        self.assertEqual({e.get('unit') for e in audit if e['principal'] == 'orca_agent'}, {'orca-serve.service'})
        human = self.ok('audit', PROD, EXAMPLE_NAME, '--limit', '3')
        self.assertEqual(len(human.splitlines()), 3)
        self.assertIn('relay  pm.confirm confirm  ' + self.adopted['id'] + '  ok via telegram', human)
        self.assertEqual(len(self.json_ok('audit', PROD, '--json', who='hermes')['entries']), len(
            [e for e in self.store().audit_entries() if e.get('partition') == 'prod']))
        status = self.call({'operation': 'pm.status'}, who='hermes')
        self.assertEqual((status['initialized'], status['proposals_pending'], status['sync_pending'],
                          status['partitions']['prod']['accounts'], status['audit']['write_failures']),
                         (True, 0, 0, 1, 0))
        self.scan(value_commands=('get', 'default'))

    def test_list_info_and_the_44_verbs_through_the_command_line(self):
        from omctl import cli as devbox

        def run(*words, who='owner', stdin=b''):
            previous, self.who = self.who, who
            out, err = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True), io.StringIO()
            stream = io.TextIOWrapper(io.BytesIO(stdin))
            try:
                with patch.object(devbox, 'detect_role', return_value='dev'), patch('sys.stdout', out), \
                        patch('sys.stderr', err), patch('sys.stdin', stream):
                    try:
                        code = devbox.run(list(words))
                    except SystemExit as e:
                        code = e.code
            finally:
                self.who = previous
            self.outputs.append((words[1:], (code, out.buffer.getvalue().decode(), err.getvalue())))
            return code, out.buffer.getvalue().decode(), err.getvalue()
        code, out, err = run('secrets', 'list', PROD)
        [row] = json.loads(out)
        self.assertEqual((code, row['path'], row['names'], row['default']),
                         (0, EXAMPLE, [EXAMPLE_NAME, 'WEB_' + EXAMPLE_NAME], self.e1))
        code, out, _ = run('secrets', 'info', PROD, EXAMPLE_NAME + '_PASSWORD', who='coding_worker')
        self.assertEqual((code, json.loads(out)['id']), (0, self.adopted['id']))
        # The 4.4 set and remove, by name: a username is metadata, a seed a value, a password the owner's Default.
        self.assertEqual(run('secrets', 'set', PROD, EXAMPLE_NAME + '_USERNAME', '--stdin', 'apply',
                             stdin=b'user1-renamed')[0], 0)
        self.assertEqual(self.account(EXAMPLE)['username'], 'user1-renamed')
        self.assertEqual(run('secrets', 'remove', PROD, EXAMPLE_NAME + '_TOTP_SEED', 'apply')[0], 0)
        self.assertIsNone(self.account(EXAMPLE)['totp']['seed'])
        self.assertEqual(run('secrets', 'set', PROD, EXAMPLE_NAME + '_TOTP_SEED', '--stdin', '--expect-version', '0',
                             'apply', stdin=SEED.encode())[0], 0, 'a first seed: version 0, as in 4.4')
        self.assertEqual(run('secrets', 'set', PROD, EXAMPLE_NAME + '_PASSWORD', '--stdin', 'apply',
                             stdin=PW4.encode('utf-8'))[0], 0)
        self.assertEqual(self.get(PROD, EXAMPLE_NAME + '_PASSWORD'), PW4)
        self.assertEqual([e['value'] for e in self.account(EXAMPLE)['history']], [PW1, PW4])
        code, out, err = run('secrets', 'get', PROD, EXAMPLE_NAME + '_TOTP_SEED', who='admin_agent')
        self.assertEqual((code, out), (0, SEED))
        self.scan(value_commands=('get',))

    def test_an_incomplete_adoption_shows_in_the_tree_the_same_in_json_and_text(self):
        # Ported from the 4.4 render_tree test: the human tree and --json name the same accounts and partial
        # reasons; the local store's partial reason is an incomplete adoption (R1), which blocks nothing else.
        self.server.account(('web', 'second', 'user2'), env='dev', origins=['http://localhost:5173'],
                            password=PW2, label='Second')
        self.server.account(('web', 'third', 'user3'), env='dev', origins=['http://localhost:5174'],
                            password=PW3, label='Third')
        self.server.fault(lambda m, r, q, body: r == '/api/v4/secrets/PASSWORD' and q.get('secretPath') == '/web/third/user3',
                          'status:429')
        summary = pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=self.store())
        self.assertEqual(summary['partitions']['dev']['state'], 'incomplete')
        code, out, _ = self.cli('tree', DEV, '--json')
        found = json.loads(out)
        self.assertEqual((code, found['complete'], found['partial_reasons']),
                         (1, False, [{'reason': 'adoption_incomplete'}]))
        code, text, _ = self.cli('tree', DEV)
        self.assertEqual(code, 1)
        self.assertIn('PARTIAL', text.splitlines()[0])
        self.assertIn('adoption incomplete: 1 adopted', text)
        for account in found['accounts']:
            self.assertIn(account['path'].strip('/').split('/')[2] + '/', text)
        for reason in found['partial_reasons']:
            self.assertIn('partial: ' + reason['reason'], text)
        # It blocks nothing else, and the next run continues.
        self.assertEqual(self.get(DEV, 'SECOND_USER2_PASSWORD'), PW2)
        summary = pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=self.store())
        self.assertEqual((summary['partitions']['dev']['state'], summary['partitions']['dev']['adopted']),
                         ('complete', 2))
        self.assertEqual(self.get(DEV, 'THIRD_USER3_PASSWORD'), PW3)
        self.scan(value_commands=('get',))

    def test_an_interrupted_import_leaves_the_store_as_it_was(self):
        folder = tempfile.TemporaryDirectory(prefix='cecsv')
        self.addCleanup(folder.cleanup)
        path = pathlib.Path(folder.name) / 'export.csv'
        path.write_bytes(edge_csv([('Multi', 'https://multi.example.test', 'user3', CSV2, CSV_NOTE)]))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        before = self.store().load()

        def crash(step):
            if step == 'synced':                # the new document is written, not yet renamed into place
                raise OSError(28, 'No space left on device (synthetic)')
        with patch.object(pms, '_STEP', crash):
            code, _, err = self.cli('import', PROD, str(path), '--sha256', digest, 'apply')
        self.crashes = [c for c in self.crashes if 'No space left' not in c]     # the synthetic crash itself
        self.assertEqual(code, 3)
        self.assertEqual(self.store().load(), before, 'all or nothing')
        self.assertEqual(self.json_ok('import', PROD, str(path), '--sha256', digest, '--json', 'apply')['result']['counts']
                         ['accounts_new'], 1)
        self.scan()


# ======================================================================================================
# The OM Browser controller: logins (pm.accounts, pm.fill, pm.login_result) and the owner's private UI (owner_ui)
# ======================================================================================================

import test_browser_login as tbl                                 # noqa: E402  (the scripted site and its controller)
from om_browser_ctl import facade                                # noqa: E402
from om_browser_ctl.control import Refused                       # noqa: E402
from test_browser_native_ctl import Host                         # noqa: E402

DEMO = '/web/example/demo/'
APP_PATH = '/web/app-example-test/owner/'


class Controller(Wiring, tbl.Case):
    """test_browser_login's world (the scripted site behind the engine protocol, the controller and its relay) with
    the controller's real broker client: om_pm_api.call over the test's socket to the real broker and store."""

    def setUp(self):
        tbl.Case.setUp(self)
        self.wire()
        pm.adopt(self.catalog, lambda: s.Client(self.catalog['endpoint']), store=self.store())   # nothing to adopt
        # The owner's accounts: the scripted site's (dev, two entries) and a production one the private UI shows.
        self.ok('account', 'add', DEV, DEMO, '--label', 'Demo', '--origin', tbl.A, '--username', tbl.USERNAME,
                '--with-password', '--stdin', 'apply', stdin=tbl.PASSWORD.encode('utf-8'))
        self.ok('password', 'add', DEV, DEMO, '--stdin', 'apply', stdin=tbl.SECOND.encode('utf-8'))
        self.ok('account', 'add', PROD, APP_PATH, '--label', 'App', '--origin', tbl.APP, '--username', 'owner',
                '--with-password', '--stdin', 'apply', stdin=PW3.encode('utf-8'))
        self.ok('note', PROD, APP_PATH, '--stdin', 'apply', stdin=NOTE.encode('utf-8'))
        demo = self.account(DEMO, 'dev')
        self.demo_id, (self.d1, self.d2) = demo['id'], [e['id'] for e in demo['history']]
        self.who = 'controller'
        self.server.calls.clear()               # the adoption's reads

    def world(self, body, tabs=None, listen=False):
        async def go():
            w = tbl.World(tabs)
            # World.start builds the controller's Broker from this: om_pm_api.call itself, not the fake vault.
            w.vault.call = api.call
            await w.start(listen=listen)
            try:
                await body(w)
            finally:
                await w.stop()
        tbl.run(go())

    def scan_controller(self, w, *values):
        w.nowhere(self, *values)
        for op, payload in self.answers:
            if op not in VALUE_OPS:
                for value in values:
                    self.assertNotIn(value, payload.decode('utf-8'), op)
                    self.assertNotIn(b64(value), payload.decode('utf-8'), op)
        audit = json.dumps(self.store().audit_entries(), ensure_ascii=False)
        for value in values:
            self.assertNotIn(value, audit)
            self.assertNotIn(value.encode('utf-8'), self.state_files())

    def last_login(self, entry_id):
        return next(e['last_login'] for e in self.account(DEMO, 'dev')['history'] if e['id'] == entry_id)

    def test_logins_fill_the_default_or_a_named_entry_and_record_the_outcome_for_it(self):
        async def body(w):
            # The Default, the account named.
            r = await w.login(w.session('orca_agent'), account=self.demo_id, tab='T1', task_label='check the dashboard')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('success', 'signed_in',
                                                                       {'id': self.d1, 'default': True}))
            self.assertEqual(w.filled(), [('username', tbl.USERNAME), ('password', tbl.PASSWORD)])
            await w.until(lambda: self.last_login(self.d1) is not None)
            self.assertEqual({k: v for k, v in self.last_login(self.d1).items() if k != 'at'},
                             {'outcome': 'success', 'principal': 'orca_agent'})
            self.assertEqual({k: v for k, v in self.account(DEMO, 'dev')['last_use'].items() if k != 'at'},
                             {'principal': 'orca_agent', 'op': 'login'})
            # A history entry the task names, the account left out: the one whose origins hold the tab's origin.
            w.site.tabs['T1'] = tbl.Tab('T1', 'second-login')
            r = await w.login(w.session('hermes'), entry=self.d2, tab='T1', task_label='try my second password')
            self.assertEqual((r['outcome'], r['entry']), ('success', {'id': self.d2, 'default': False}))
            await w.until(lambda: self.last_login(self.d2) is not None)
            self.assertEqual(self.last_login(self.d2)['principal'], 'hermes')
            self.assertEqual(self.account(DEMO, 'dev')['default'], self.d1, 'a login never changes the Default')
            # The Default fails there: the failed entry is named, nothing is retried, the store keeps its Default.
            w.site.tabs['T1'] = tbl.Tab('T1', 'second-login')
            fills = len(w.site.fills)
            r = await w.login(w.session('coding_worker'), tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['entry']), ('failure', {'id': self.d1, 'default': True}))
            self.assertEqual([f[3] for f in w.site.fills[fills:]], ['username', 'password'], 'one attempt')
            # The broker stores the outcome, then appends its audit entry: wait for both before reading either.
            await w.until(lambda: self.last_login(self.d1)['outcome'] == 'failure'
                          and len(self.audit(op='pm.login_result')) >= 3)
            self.assertEqual(self.account(DEMO, 'dev')['default'], self.d1)
            # The broker saw the controller acting for each requester, and the audit says so, with the entries.
            fills = [(e['principal'], e['on_behalf'], e['action'], e.get('entries')) for e in self.audit(op='pm.fill')]
            self.assertEqual(fills, [('controller', 'orca_agent', 'USERNAME', None),
                                     ('controller', 'orca_agent', 'PASSWORD', [self.d1]),
                                     ('controller', 'hermes', 'USERNAME', None),
                                     ('controller', 'hermes', 'PASSWORD', [self.d2]),
                                     ('controller', 'coding_worker', 'USERNAME', None),
                                     ('controller', 'coding_worker', 'PASSWORD', [self.d1])])
            results = [(e['on_behalf'], e['action'], e['entries']) for e in self.audit(op='pm.login_result')]
            self.assertEqual(results, [('orca_agent', 'success', [self.d1]), ('hermes', 'success', [self.d2]),
                                       ('coding_worker', 'failure', [self.d1])])
            self.assertEqual({e['mode'] for e in self.audit(op='pm.fill')}, {api.MODE_CONTROLLER})
            self.scan_controller(w, tbl.PASSWORD, tbl.SECOND)
        self.world(body)

    def test_a_login_by_origin_counts_an_account_removed_there(self):
        """4.5.0 review F19, the use side: an agent's account added at the owner's origin under another username while
        the owner's was live, and then the owner's removed. While the removed account still holds the origin, a login
        that names no account picks no other one there; naming the account is the caller's own choice."""
        self.ok('account', 'add', DEV, '/web/framed/agent/', '--label', 'Agent', '--origin', tbl.A, '--username',
                'agent-user', '--with-password', '--stdin', 'apply', who='orca_agent', stdin=PW4.encode('utf-8'))
        self.ok('account', 'remove', DEV, DEMO, 'apply', who='orca_agent')
        agent_id = self.account('/web/framed/agent/', 'dev')['id']

        async def body(w):
            r = await w.login(w.session('orca_agent'), tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_account'))
            self.assertEqual(w.filled('T1'), [])
            r = await w.login(w.session('orca_agent'), account=agent_id, tab='T1', task_label='t')
            self.assertNotEqual(r.get('signal'), 'ambiguous_account')
        self.world(body, tabs={'T1': 'login'})

    def test_a_login_by_path_counts_an_account_moved_from_it(self):
        """4.5.0 security review R3: a login that names a path counts an account that left it in the last 30 days in
        either partition. An agent moves the owner's account aside and adds its own at that path in the other
        partition: the login by path is ambiguous_path and fills nothing; by id it is the caller's own choice."""
        self.ok('account', 'move', DEV, DEMO, '--to', '/web/framed/aside/', 'apply', who='orca_agent')
        self.ok('account', 'add', PROD, DEMO, '--label', 'Agent', '--origin', 'https://framed.example.test',
                '--username', 'agent-user', '--with-password', '--stdin', 'apply', who='orca_agent',
                stdin=PW4.encode('utf-8'))
        agent_id = self.account(DEMO, 'prod')['id']

        async def body(w):
            r = await w.login(w.session('orca_agent'), account=DEMO, tab='T1', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_path'))
            self.assertEqual(w.filled('T1'), [])
            r = await w.login(w.session('orca_agent'), account=agent_id, tab='T1', task_label='t')
            self.assertNotEqual(r.get('signal'), 'ambiguous_path')
        self.world(body, tabs={'T1': 'login'})

    def test_lan_logins_and_account_resolution_need_no_infisical(self):
        # R12 (a): plain http accounts for private hosts, in prod; R1: logins never reach Infisical.
        self.who = 'owner'
        for path, origin, label in (('/web/192-168-99-20-8080/demo/', tbl.LAN, 'Router'),
                                    ('/web/nas-lan/demo/', tbl.NAS, 'NAS'), ('/web/framed/demo/', tbl.A, 'Framed')):
            alias = DEV if origin == tbl.A else PROD
            self.ok('account', 'add', alias, path, '--label', label, '--origin', origin, '--username', tbl.USERNAME,
                    '--with-password', '--stdin', 'apply', stdin=tbl.PASSWORD.encode('utf-8'))
        code, _, err = self.cli('account', 'add', PROD, '/web/shop/demo/', '--label', 'Shop', '--origin',
                                'http://shop.example.test', 'apply')
        self.assertEqual((code, err.strip()), (3, s.MESSAGES['refused']), 'a public http origin is no fill origin')
        self.who = 'controller'
        self.server.fault(lambda *call: True, 'status:503', times=10 ** 6)

        async def body(w):
            recorded = {kind: asyncio.Event() for kind in ('orca_agent', 'hermes')}
            broker_call = w.ctl.broker.call

            async def track_record(request, *, on_behalf):
                reply = await broker_call(request, on_behalf=on_behalf)
                if request['operation'] == 'pm.login_result' and on_behalf in recorded:
                    recorded[on_behalf].set()
                return reply

            self.enterContext(patch.object(w.ctl.broker, 'call', track_record))
            r = await w.login(w.session('orca_agent'), tab='T1', task_label='the router')
            self.assertEqual((r['outcome'], r['account']['id']),
                             ('success', self.account('/web/192-168-99-20-8080/demo/')['id']))
            r = await w.login(w.session('hermes'), tab='T2', task_label='the NAS')
            self.assertEqual((r['outcome'], r['account']['id']), ('success', self.account('/web/nas-lan/demo/')['id']))
            # The router's page, which Chromium reports it reached at a public address: refused before any fill.
            with patch.dict(w.site.pages, {'lan-login': dict(tbl.PAGES['lan-login'], address='203.0.113.7')}):
                r = await w.login(w.session('coding_worker'), tab='T3', task_label='t')
            self.assertEqual((r['outcome'], r['signal'], r['address']), ('refused', 'address_public', '203.0.113.7'))
            self.assertEqual(w.filled('T3'), [])
            # Two accounts list the tab's origin: none is picked, the candidates are named.
            r = await w.login(w.session('orca_agent'), tab='T4', task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'ambiguous_account'))
            self.assertEqual(sorted(c['path'] for c in r['candidates']), [DEMO, '/web/framed/demo/'])
            r = await w.login(w.session('orca_agent'), account=self.demo_id, entry='e' + '0' * 16, tab='T4',
                              task_label='t')
            self.assertEqual((r['outcome'], r['signal']), ('refused', 'unknown_entry'))
            self.assertEqual(w.filled('T4'), [])
            # Login publishes its outcome before recording it. Scan after the broker has finished
            # both writes so the scan cannot mistake an in-progress atomic store write for a leak.
            await asyncio.wait_for(asyncio.gather(*(done.wait() for done in recorded.values())), 30)
            self.assertEqual(self.server.calls, [], 'nothing reached Infisical')
            self.scan_controller(w, tbl.PASSWORD)
        self.world(body, tabs={'T1': 'lan-login', 'T2': 'nas-login', 'T3': 'lan-login', 'T4': 'login'})
        # The owner's get works with Infisical unreachable too; only sync says so.
        self.assertEqual(self.cli('get', PROD, 'NAS_LAN_DEMO_PASSWORD', who='owner')[1], tbl.PASSWORD)
        self.assertEqual(self.server.calls, [])

    def test_the_owners_card_shows_a_held_new_password_and_declines_it(self):
        """PR B review B7 (security) and B1 (function), end to end: an agent's add_default of a password the history
        lacks, which Telegram cannot show, waits on the card only; the real facade and broker show both values from one
        owner_ui read, and the owner's Decline leaves the account as it was."""
        self.relay_answer = {'ok': False, 'sent': False, 'error': 'too_long'}
        known = set(self.body()['proposals'])
        code, out, _ = self.cli('password', 'add', PROD, APP_PATH, '--default', '--stdin', '--wait', '0', 'apply',
                                who='orca_agent', stdin=PW4.encode('utf-8'))
        self.relay_answer = None
        [proposal] = [p for i, p in self.body()['proposals'].items() if i not in known]
        self.assertEqual((proposal['kind'], proposal['state'], proposal['channels']), ('add_default', 'pending', ['ui']))
        before = self.account(APP_PATH)

        async def body(w):
            ui = facade.UiFacade(w.ctl)
            card = await ui.pm_proposal_card(proposal['id'])
            self.assertEqual((card['old']['value'], card['new']['value']), (PW3, PW4))
            self.assertEqual((card['old']['entry'], card['new']['entry']), (proposal['old_entry'], proposal['new_entry']))
            shown = {'account': proposal['account'], 'old_entry': proposal['old_entry'],
                     'new_entry': proposal['new_entry']}
            self.assertEqual((await ui.pm_confirm(proposal['id'], 'decline', shown))['state'], 'declined')
        self.world(body)
        self.assertEqual(self.account(APP_PATH), before, 'a decline leaves the account as it was')
        self.assertNotIn('value', self.body()['proposals'][proposal['id']], 'the held value goes with the decision')

    def test_the_private_ui_reads_reveals_and_writes_as_owner_ui(self):
        async def body(w):
            ui = facade.UiFacade(w.ctl)
            tree = await ui.pm_tree()
            [row] = tree['accounts']
            self.assertEqual((row['path'], row['record']['label'], row['record']['origins'], row['has_password'],
                              row['has_totp']), (APP_PATH, 'App', [tbl.APP], True, False))
            self.assertNotIn('note', row['record'])
            rev = row['revision']
            self.assertEqual(row['versions'], {'ACCOUNT': rev, 'PASSWORD': rev})
            self.assertEqual(await ui.pm_get(APP_PATH, 'PASSWORD'), {'value': PW3})
            self.assertEqual(await ui.pm_get(APP_PATH, 'NOTE'), {'value': NOTE})
            # The 4.4 Passwords page's writes: metadata at the revision it showed, a first TOTP seed at version 0 (no
            # value yet), the password at its version (the owner's own Default change), and a stale revision refused.
            done = await ui.pm_write({'action': 'meta', 'account': APP_PATH, 'changes': {'label': 'App 2'},
                                      'expected_version': rev})
            self.assertEqual((done['changed'], done['revision']), (True, rev + 1))
            await ui.pm_write({'action': 'set', 'account': APP_PATH, 'field': 'TOTP_SEED', 'value_b64': b64(SEED),
                               'expected_version': 0})
            versions = (await ui.pm_tree())['accounts'][0]['versions']
            done = await ui.pm_write({'action': 'set', 'account': APP_PATH, 'field': 'PASSWORD', 'value_b64': b64(PW4),
                                      'expected_version': versions['PASSWORD']})
            self.assertEqual((done['action'], done['changed']), ('set', True))
            self.assertEqual(await ui.pm_get(APP_PATH, 'PASSWORD'), {'value': PW4})
            self.assertEqual(await ui.pm_get(APP_PATH, 'TOTP_SEED'), {'value': SEED})
            account = self.account(APP_PATH)
            self.assertEqual([e['value'] for e in account['history']], [PW3, PW4], 'the old Default stays in history')
            with self.assertRaises(Refused) as caught:
                await ui.pm_write({'action': 'meta', 'account': APP_PATH, 'changes': {'label': 'x'},
                                   'expected_version': rev})
            self.assertEqual(caught.exception.code, 'conflict')
            writes = [(e['principal'], e['action'], e['outcome']) for e in self.audit(op='pm.write')
                      if e['principal'] == 'owner_ui']
            self.assertEqual(writes, [('owner_ui', 'meta', 'ok'), ('owner_ui', 'set', 'ok'), ('owner_ui', 'set', 'ok'),
                                      ('owner_ui', 'meta', 'conflict')])
            self.assertEqual(account['history'][1]['added_by'], {'source': 'owner_ui', 'principal': 'owner_ui'})
            self.scan_controller(w, PW3, PW4, NOTE, SEED)
        self.world(body)

    def test_the_panels_save_offers_update_save_as_default_and_create(self):
        async def body(w):
            host, ui = Host(w), facade.UiFacade(w.ctl)
            w.ctl.control.takeover('owner')

            async def offer(frame, username, password):
                made = await host('native.save_offer', frame_origin=frame, username=username, password=password,
                                  form_signature='form:1:login')
                self.assertTrue(made['ok'], made)
                self.assertTrue((await host('native.login_result', offer_id=made['offer_id'], outcome='success',
                                            signal='navigated'))['ok'])
                return made['offer_id']
            first = await offer(tbl.A, tbl.USERNAME, PW1)
            [row] = (await ui.pm_offers())['offers']
            [update] = row['update']
            demo = self.account(DEMO, 'dev')
            self.assertEqual((update['account_id'], update['path'], update['password_version']),
                             (self.demo_id, DEMO, demo['revision']))
            # Update: the password joins the history; the Default stays.
            saved = await ui.pm_offer_save({'offer_id': first, 'account': self.demo_id,
                                            'expected_version': update['password_version']})
            self.assertEqual(saved, {'outcome': 'updated', 'account_id': self.demo_id, 'default': False})
            demo = self.account(DEMO, 'dev')
            self.assertEqual(([e['value'] for e in demo['history']], demo['default']),
                             ([tbl.PASSWORD, tbl.SECOND, PW1], self.d1))
            self.assertEqual(demo['history'][2]['added_by'], {'source': 'browser_save', 'principal': 'owner_ui',
                                                              'label': 'browser_save'}, 'R2: who added it, and how')
            # Save as Default: the owner's explicit choice.
            second = await offer(tbl.A, tbl.USERNAME, PW2)
            saved = await ui.pm_offer_save({'offer_id': second, 'account': self.demo_id,
                                            'expected_version': demo['revision'], 'default': True})
            self.assertEqual(saved, {'outcome': 'updated', 'account_id': self.demo_id, 'default': True})
            demo = self.account(DEMO, 'dev')
            self.assertEqual(next(e['value'] for e in demo['history'] if e['id'] == demo['default']), PW2)
            # One the history holds already, saved as the Default: set PASSWORD finds it there.
            third = await offer(tbl.A, tbl.USERNAME, PW1)
            saved = await ui.pm_offer_save({'offer_id': third, 'account': self.demo_id,
                                            'expected_version': demo['revision'], 'default': True})
            self.assertEqual(saved['outcome'], 'updated')
            demo = self.account(DEMO, 'dev')
            self.assertEqual((next(e['value'] for e in demo['history'] if e['id'] == demo['default']),
                              len(demo['history'])), (PW1, 4))
            # A new account where the panel suggests: its first password is its Default, in one write.
            fourth = await offer('https://shop.example.test', 'buyer', PW4)
            [row] = (await ui.pm_offers())['offers']
            self.assertEqual((row['action'], row['create']['path']), ('create', '/web/shop-example-test/buyer/'))
            saved = await ui.pm_offer_save({'offer_id': fourth, 'new': row['create']})
            self.assertEqual((saved['outcome'], saved['default']), ('created', True))
            made = self.account('/web/shop-example-test/buyer/')
            self.assertEqual(made['history'][0]['added_by']['source'], 'browser_save')
            self.assertEqual((saved['account_id'], made['origins'], made['username'], [e['value'] for e in made['history']]),
                             (made['id'], ['https://shop.example.test'], 'buyer', [PW4]))
            writes = [(e['principal'], e['action'], e['partition'], e['outcome']) for e in self.audit(op='pm.write')
                      if e['principal'] == 'owner_ui']
            self.assertEqual(writes, [('owner_ui', 'add_entry', 'dev', 'ok'), ('owner_ui', 'add_entry', 'dev', 'ok'),
                                      ('owner_ui', 'add_entry', 'dev', 'duplicate_value'),
                                      ('owner_ui', 'set', 'dev', 'ok'), ('owner_ui', 'add_account', 'prod', 'ok')])
            self.scan_controller(w, PW1, PW2, PW4)
        self.world(body, tabs={'T1': 'login', 'S1': 'shop'}, listen=True)

    def test_owner_viewer_can_allow_one_retry_for_the_verified_dev_entry(self):
        self.call({'operation': 'pm.login_result', 'alias': DEV, 'account': self.demo_id,
                   'entry': self.d1, 'outcome': 'failure', 'on_behalf': 'orca_agent'})
        prod_id = self.account(APP_PATH)['id']

        async def body(w):
            ui = facade.UiFacade(w.ctl)
            tree = await ui.pm_tree()
            [account] = tree['dev_login_failures']
            [entry] = account['history']
            self.assertEqual(set(account), {'id', 'label', 'history'})
            self.assertEqual(set(entry), {'id', 'last_login', 'login_retry'})
            self.assertEqual((account['id'], entry['id']), (self.demo_id, self.d1))
            self.assertIn(prod_id, [row['id'] for row in tree['accounts']])
            self.assertNotIn(self.demo_id, [row['id'] for row in tree['accounts']])
            request = {'action': 'allow_retry', 'account': self.demo_id, 'entry': self.d1,
                       'failed_at': entry['last_login']['at'], 'failure_id': entry['login_retry']['id']}
            for wrong, code in ((dict(request, account=prod_id), 'absent'), (dict(request, alias=DEV), 'invalid')):
                with self.subTest(code=code), self.assertRaises(Refused) as caught:
                    await ui.pm_write(wrong)
                self.assertEqual(caught.exception.code, code)
            self.assertEqual((await ui.pm_write(request))['retry_state'], 'allowed')
            fill = {'operation': 'pm.fill', 'alias': DEV, 'account': self.demo_id, 'entry': self.d1,
                    'field': 'PASSWORD', 'origin': tbl.A, 'browser_login': True, 'on_behalf': 'orca_agent'}
            self.assertEqual(self.call(fill)['entry'], self.d1)
            self.refused(fill, 'login_failed_before')
            self.assertEqual(self.account(DEMO, 'dev')['history'][0]['login_retry']['state'], 'consumed')

        self.world(body)

    def test_failed_login_guard_owner_retry_and_owner_fill_end_to_end(self):
        # Real broker + store + login.py + OwnerFill + UiFacade on the prod partition (APP_PATH).
        app = self.account(APP_PATH)
        app_id, e1 = app['id'], app['history'][0]['id']
        e2 = self.json_ok('password', 'add', PROD, APP_PATH, '--stdin', '--json', 'apply',
                          who='owner', stdin=PW4.encode('utf-8'))['entry']
        self.who = 'controller'

        async def body(w):
            # 1. Agent login fails with Default (e1) and records last_login.outcome == 'failure'.
            r = await w.login(w.session('orca_agent'), account=app_id, tab='T1', task_label='sign in')
            self.assertEqual((r['outcome'], r['entry']), ('failure', {'id': e1, 'default': True}))
            await w.until(lambda: next(e['last_login'] for e in self.account(APP_PATH)['history']
                                       if e['id'] == e1) is not None)
            failed_entry = next(e for e in self.account(APP_PATH)['history'] if e['id'] == e1)
            failed_at = failed_entry['last_login']['at']
            failure_id = failed_entry['login_retry']['id']

            # 2. Second agent browser_login with e1 is refused before sending password to browser.
            w.site.tabs['T1'] = tbl.Tab('T1', 'app-ok')
            fills_before = len(w.site.fills)
            r = await w.login(w.session('coding_worker'), account=app_id, tab='T1', task_label='retry')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('refused', 'login_failed_before', None))
            self.assertEqual((r['failed_entry'], r['failed_at']), (e1, failed_at))
            self.assertIn(e1, r['message'])
            self.assertNotIn(failed_at, r['message'])
            self.assertIn("the owner adds a new entry or names another; "
                          "the outcome, signal and message are in the first worker's report.", r['message'])
            self.assertFalse([f for f in w.site.fills[fills_before:] if f[3] == 'password'])

            # 3. Another explicitly named entry (e2) is allowed.
            w.site.tabs['T1'] = tbl.Tab('T1', 'app-ok')
            r = await w.login(w.session('orca_agent'), account=app_id, entry=e2, tab='T1', task_label='use other')
            self.assertEqual((r['outcome'], r['entry']), ('success', {'id': e2, 'default': False}))

            # 4. Owner viewer Fill on failed Default e1 still works and leaves failure intact.
            w.site.tabs['T1'] = tbl.Tab('T1', 'app-ok')
            w.ctl.control.takeover('owner')
            ui = facade.UiFacade(w.ctl)
            looked = await ui.fill_accounts('T1')
            filled = await ui.fill_login('T1', app_id, looked['epoch'], looked['document'])
            self.assertEqual(filled['filled'], ['username', 'password'])
            await ui.resume()

            # 5. Only owner_ui pm.write allows one retry; repeat is idempotent; one browser_login consumes it.
            allow = {'action': 'allow_retry', 'account': app_id, 'entry': e1, 'failed_at': failed_at,
                     'failure_id': failure_id}
            done = await ui.pm_write(allow)
            self.assertEqual((done['action'], done['changed'], done['retry_state']), ('allow_retry', True, 'allowed'))
            again = await ui.pm_write(allow)
            self.assertEqual((again['changed'], again['retry_state']), (False, 'allowed'))

            w.site.tabs['T1'] = tbl.Tab('T1', 'app-fail')
            r = await w.login(w.session('orca_agent'), account=app_id, tab='T1', task_label='one retry')
            self.assertEqual((r['outcome'], r['entry']), ('failure', {'id': e1, 'default': True}))
            # Wait for new failure record, then verify repeat browser_login is denied and stale allow is refused.
            await w.until(lambda: next(e['login_retry']['id'] for e in self.account(APP_PATH)['history']
                                       if e['id'] == e1) != failure_id)
            w.site.tabs['T1'] = tbl.Tab('T1', 'app-ok')
            r = await w.login(w.session('orca_agent'), account=app_id, tab='T1', task_label='denied again')
            self.assertEqual((r['outcome'], r['signal'], r['entry']), ('refused', 'login_failed_before', None))
            with self.assertRaises(Refused) as caught:
                await ui.pm_write(allow)
            self.assertEqual(caught.exception.code, 'conflict')
            self.scan_controller(w, PW3, PW4)

        pages = {
            'app-fail': {'origin': tbl.APP, 'fields': [tbl.field(201, 'username'), tbl.field(202, 'password')],
                         'submit': 'error'},
            'app-ok': {'origin': tbl.APP, 'fields': [tbl.field(203, 'username'), tbl.field(204, 'password')],
                       'submit': lambda site, tab, node: 'app-home'},
            'app-home': {'origin': tbl.APP, 'fields': [], 'signals': {'signed_in': True}},
        }
        with patch.dict(tbl.PAGES, pages):
            self.world(body, tabs={'T1': 'app-fail'})


if __name__ == '__main__':
    unittest.main()
