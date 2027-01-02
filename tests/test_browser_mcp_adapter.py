"""kit/bin/om-browser-mcp, the stdio MCP adapter agents start, mocked: a fake controller on a socket in a
temporary folder, pipes for the agent's stdin and stdout.

What must hold: after the hello the adapter relays MCP lines unchanged both ways, and its hints are labels
taken from its own environment; when the controller cannot be reached (no socket, refused, gone) it still
serves MCP, and its browser_status says why; a call lost with the connection is answered as unknown, and
the next request reconnects, replaying the client's initialize so the agent sees only a changed tool list.
"""
import ast
import contextlib
import io
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time
import unittest
from importlib import machinery, util
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT

ADAPTER_PATH = ROOT / 'kit/bin/om-browser-mcp'


def load_adapter():
    loader = machinery.SourceFileLoader('om_browser_mcp_adapter', str(ADAPTER_PATH))
    spec = util.spec_from_loader(loader.name, loader)
    module = util.module_from_spec(spec)
    loader.exec_module(module)
    return module


mcp = load_adapter()


class FakeController:
    """Accepts connections one at a time; answers the hello, then answers MCP requests by echoing them."""

    def __init__(self, path, hello_reply=None, tools=None):
        self.path, self.hello_reply = str(path), hello_reply or {'v': 1, 'ok': True, 'session': 's1'}
        self.tools = tools
        self.received, self.hellos, self.conns = [], [], []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(4)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self.talk, args=(conn,), daemon=True).start()

    def talk(self, conn):
        f = conn.makefile('rb')
        first = f.readline()
        if not first:
            return
        self.hellos.append(json.loads(first))
        conn.sendall((json.dumps(self.hello_reply) + '\n').encode())
        if not self.hello_reply.get('ok'):
            conn.close()
            return
        for line in f:
            msg = json.loads(line)
            self.received.append(msg)
            if msg.get('params', {}).get('name') == 'hang':
                continue
            if 'id' in msg and 'method' in msg:
                if msg['method'] == 'tools/list' and self.tools is not None:
                    result = {'tools': [dict(t) for t in self.tools]}
                else:
                    result = {'echo': msg['method']}
                conn.sendall((json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}) + '\n').encode())

    def drop(self):
        for conn in self.conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.conns = []

    def close(self):
        # Closing alone leaves the blocked accept() able to take one more connection; shutdown wakes it (#1354).
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.drop()


class Pipes:
    """The adapter running in a thread, with the agent's side of its stdin and stdout."""

    def __init__(self, path, environ=None, clock=time.monotonic, scope=None, lazy_tools=None):
        self.in_r, self.in_w = os.pipe()
        self.out_r, self.out_w = os.pipe()
        self.adapter = mcp.Adapter(path=str(path), stdin_fd=self.in_r, stdout_fd=self.out_w,
                                   environ=environ if environ is not None else {'ORCA_TERMINAL_HANDLE': 'term_abc',
                                                                                'CLAUDECODE': '1'},
                                   clock=clock, scope=scope, lazy_tools=lazy_tools)
        self.buf = b''
        self.code = None
        self.closed = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        self.code = self.adapter.run()

    def send(self, msg):
        os.write(self.in_w, (json.dumps(msg) + '\n').encode())

    def recv(self, timeout=5):
        deadline = time.monotonic() + timeout
        while b'\n' not in self.buf:
            if time.monotonic() > deadline:
                raise AssertionError('no output from the adapter')
            import select
            ready, _, _ = select.select([self.out_r], [], [], 0.05)
            if ready:
                self.buf += os.read(self.out_r, 65536)
        line, _, self.buf = self.buf.partition(b'\n')
        return json.loads(line)

    def until(self, ident, timeout=5):
        seen = []
        while True:
            msg = self.recv(timeout)
            if msg.get('id') == ident:
                return msg, seen
            seen.append(msg)

    def close(self):
        if self.closed:
            return self.code
        self.closed = True
        os.close(self.in_w)
        self.thread.join(5)
        for fd in (self.in_r, self.out_r, self.out_w):
            try:
                os.close(fd)
            except OSError:
                pass
        return self.code


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory(prefix='cem')
        self.path = pathlib.Path(self.t.name) / 'control.sock'

    def tearDown(self):
        self.t.cleanup()

    def test_without_a_controller_it_serves_a_status_that_says_why(self):
        p = Pipes(self.path)
        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        init = p.recv()['result']
        self.assertEqual(init['serverInfo']['title'], 'OM Browser (unavailable)')
        self.assertIn('not running', init['instructions'])
        p.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        self.assertEqual([t['name'] for t in p.recv()['result']['tools']], ['browser_status'])
        p.send({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'browser_status', 'arguments': {}}})
        status = p.recv()['result']
        self.assertFalse(status['isError'])
        text = json.loads(status['content'][0]['text'])
        self.assertFalse(text['available'])
        self.assertIn('sudo omctl host browser start apply', text['reason'])
        p.send({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'browser_click', 'arguments': {}}})
        self.assertTrue(p.recv()['result']['isError'])
        p.send({'jsonrpc': '2.0', 'id': 5, 'method': 'ping'})
        self.assertEqual(p.recv()['result'], {})
        p.send({'jsonrpc': '2.0', 'id': 6, 'method': 'resources/read'})
        self.assertEqual(p.recv()['error']['code'], -32601)
        self.assertEqual(p.close(), 0)

    def test_after_the_hello_it_relays_both_ways_unchanged(self):
        fake = FakeController(self.path)
        try:
            p = Pipes(self.path)
            p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
            self.assertEqual(p.recv(), {'jsonrpc': '2.0', 'id': 1, 'result': {'echo': 'initialize'}})
            p.send({'jsonrpc': '2.0', 'id': 'x7', 'method': 'tools/call', 'params': {'name': 'browser_snapshot'}})
            self.assertEqual(p.recv()['id'], 'x7')
            hello = fake.hellos[0]
            self.assertEqual((hello['v'], hello['op'], hello['client']['name']), (1, 'mcp.hello', 'om-browser-mcp'))
            self.assertEqual(hello['hints']['orca_terminal'], 'term_abc')
            self.assertEqual(hello['hints']['agent'], 'claude-code')
            self.assertEqual(hello['hints']['cwd'], os.getcwd())
            self.assertEqual([m['id'] for m in fake.received], [1, 'x7'])
            self.assertEqual(p.close(), 0)
        finally:
            fake.close()

    def test_a_refused_hello_is_explained(self):
        fake = FakeController(self.path, {'v': 1, 'ok': False, 'code': 'not_allowed',
                                          'message': 'This context (relay) does not drive the browser.'})
        try:
            p = Pipes(self.path, environ={})
            p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'browser_status'}})
            text = json.loads(p.recv()['result']['content'][0]['text'])
            self.assertIn('refused this context: This context (relay) does not drive the browser.', text['reason'])
            self.assertNotIn('agent', fake.hellos[0]['hints'])
            p.close()
        finally:
            fake.close()

    def test_a_lost_connection_answers_pending_calls_and_the_next_request_reconnects(self):
        fake = FakeController(self.path)
        try:
            p = Pipes(self.path)
            p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
            p.recv()
            p.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
            p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'hang'}})
            deadline = time.monotonic() + 5
            while len(fake.received) < 3:
                self.assertLess(time.monotonic(), deadline, 'the controller never received all 3 messages')
                time.sleep(0.02)
            fake.drop()
            lost, seen = p.until(2)
            self.assertTrue(lost['result']['isError'])
            self.assertIn('outcome is unknown', lost['result']['content'][0]['text'])
            notification = p.recv()
            self.assertEqual(notification['method'], 'notifications/tools/list_changed')
            p.adapter.last_try = None                     # no wait before the retry
            p.send({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})
            reply, seen = p.until(3)
            self.assertEqual(reply['result'], {'echo': 'tools/list'})
            self.assertIn('notifications/tools/list_changed', [m.get('method') for m in seen])
            self.assertEqual(len(fake.hellos), 2)
            replayed = [m for m in fake.received if m.get('id') == mcp.REPLAY_ID]
            self.assertEqual(replayed[0]['method'], 'initialize')
            self.assertNotIn(mcp.REPLAY_ID, json.dumps(seen) + json.dumps(reply), 'the replayed answer is not passed on')
            p.close()
        finally:
            fake.close()

    def _initialized(self, p, fake):
        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        p.until(1)
        p.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        # The adapter notes this message before it passes it on. A connection cut earlier owes no list_changed (#1354).
        deadline = time.monotonic() + 5
        while not any(m.get('method') == 'notifications/initialized' for m in fake.received):
            self.assertLess(time.monotonic(), deadline, 'the controller never received notifications/initialized')
            time.sleep(0.01)

    def test_a_controller_away_longer_than_the_wait_brings_the_full_list_back_without_a_request(self):
        tools = [{'name': name, 'inputSchema': {'type': 'object'}} for name in ('browser_status', 'browser_tabs')]
        with patch.object(mcp, 'RETRY', 0.05), patch.object(mcp, 'RETRY_MAX', 0.2), patch.object(mcp, 'HELLO_TIMEOUT', 0.2):
            fake = FakeController(self.path, tools=tools)
            p = Pipes(self.path, lazy_tools=False)
            try:
                self._initialized(p, fake)
                fake.close()
                self.assertEqual(p.recv()['method'], 'notifications/tools/list_changed')
                self.path.unlink()
                silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)      # systemd holds the socket, nobody answers
                self.addCleanup(silent.close)
                silent.bind(str(self.path))
                silent.listen(8)
                p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
                short, _ = p.until(2)
                self.assertEqual([tool['name'] for tool in short['result']['tools']], ['browser_status'])
                time.sleep(0.5)
                silent.close()
                self.path.unlink()
                fake = FakeController(self.path, tools=tools)
                self.assertEqual(p.recv()['method'], 'notifications/tools/list_changed')
                p.send({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})
                full, _ = p.until(3)
                self.assertEqual([tool['name'] for tool in full['result']['tools']], ['browser_status', 'browser_tabs'])
            finally:
                p.close()
                fake.close()

    def test_a_controller_that_stays_away_is_tried_with_growing_pauses_until_the_session_ends(self):
        clock = [100.0]
        adapter = mcp.Adapter(path=str(self.path), environ={}, clock=lambda: clock[0])
        adapter.identity.job = None
        tries = []
        with patch.object(adapter, '_connect', side_effect=lambda: tries.append(clock[0])):
            adapter.last_try = clock[0]
            adapter.connect()                   # the try at the start
            for _ in range(12):
                pause = adapter.pause()
                self.assertGreater(pause, 0, 'the loop sleeps between two tries')
                clock[0] += pause
                adapter.retry()
        self.assertEqual([b - a for a, b in zip(tries, tries[1:])], [2, 4, 8, 16] + [30] * 8)
        with contextlib.redirect_stderr(io.StringIO()) as noise:
            p = Pipes(self.path)
            time.sleep(0.1)
            started = time.monotonic()
            self.assertEqual(p.close(), 0)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(noise.getvalue(), '')

    def test_a_lost_connection_answers_each_pending_request_in_its_own_shape(self):
        fake = FakeController(self.path)
        try:
            p = Pipes(self.path)
            p.send({'jsonrpc': '2.0', 'id': [1], 'method': 'tools/call', 'params': {'name': 'hang'}})
            p.send({'jsonrpc': '2.0', 'id': 'l', 'method': 'tools/list', 'params': {'name': 'hang'}})
            deadline = time.monotonic() + 5
            while len(fake.received) < 2:
                self.assertLess(time.monotonic(), deadline, 'the controller never received all 2 messages')
                time.sleep(0.02)
            fake.drop()
            replies = {json.dumps(m.get('id')): m for m in (p.recv(), p.recv())}
            self.assertTrue(replies['[1]']['result']['isError'], 'an unhashable id does not stop the adapter')
            self.assertEqual(replies['"l"']['error']['code'], -32603, 'not a tool result for tools/list')
            p.close()
        finally:
            fake.close()

    def test_the_agent_label_comes_from_the_environment(self):
        self.assertEqual(mcp.agent_name({'CLAUDECODE': '1'}), 'claude-code')
        self.assertEqual(mcp.agent_name({'CODEX_THREAD_ID': 't'}), 'codex')
        self.assertEqual(mcp.agent_name({'USER': 'om-hermes'}), 'hermes')
        self.assertEqual(mcp.agent_name({}), '')
        self.assertEqual(mcp.SOCKET, '/run/om-browser-api/control.sock')
        first = ADAPTER_PATH.read_text().splitlines()[0]
        self.assertEqual(first, '#!/usr/bin/env python3')
        # The unit-bound instance registry and card texts are pure data with stdlib dependencies.
        # The bridge must remain usable under every admitted account without optional packages.
        def imports(path):
            tree = ast.parse(path.read_text())
            return {name.split('.')[0] for node in ast.walk(tree)
                    for name in ([a.name for a in node.names] if isinstance(node, ast.Import)
                                 else [node.module or ''] if isinstance(node, ast.ImportFrom) else [])}
        self.assertEqual(imports(ADAPTER_PATH) - sys.stdlib_module_names, {'om_browser_instances', 'om_phone_cards'})
        for module in ('om_phone_cards', 'om_browser_instances'):
            self.assertEqual(imports(ROOT / f'kit/lib/{module}.py') - sys.stdlib_module_names, {'om_settings'})
        self.assertFalse(imports(ROOT / 'kit/lib/om_settings.py') - sys.stdlib_module_names)


class IdentityTests(unittest.TestCase):
    """Mocked Orca CLI, matching native 1.4.230 records; no live Orca or browser is called."""

    HANDLE = 'term_fixture_identity'
    WORKTREE = '/home/j3w1/worktrees/os/browser-viewer'
    EXPECTED = {'role': 'Coordinator', 'task': 'Browser viewer', 'project': 'os', 'issue': 192,
                'worktree': 'Browser viewer (#192)', 'source': 'orca'}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cemi')
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.data = {'terminal': {'handle': self.HANDLE, 'title': '◐ Coordinator · checking',
                                  'worktreePath': self.WORKTREE},
                     'worktree': {'path': self.WORKTREE, 'displayName': 'Browser viewer (#192)',
                                  'linkedIssue': 192, 'repoId': 'repo_internal_id'}}
        self.write_data()
        self.now = 0.0
        self.environ = {'PATH': str(self.bin), 'ORCA_TERMINAL_HANDLE': self.HANDLE, 'CODEX_THREAD_ID': 'fixture'}
        self.cli('orca-ide')

    def write_data(self):
        (self.root / 'data.json').write_text(json.dumps(self.data))

    def cli(self, name):
        script = self.bin / name
        script.write_text('''#!/usr/bin/python3
import json, pathlib, sys, time
root = pathlib.Path(__file__).resolve().parent.parent
word = sys.argv[1]
with (root / 'calls.jsonl').open('a') as calls:
    calls.write(json.dumps([pathlib.Path(sys.argv[0]).name, *sys.argv[1:]]) + '\\n')
data = json.loads((root / 'data.json').read_text())
while (root / ('gate-' + word)).exists():
    time.sleep(0.01)
mode = data.get(word + '_mode')
if mode == 'timeout':
    time.sleep(10)
if mode == 'exit':
    sys.exit(2)
if mode == 'json':
    print('not JSON')
else:
    print(json.dumps({'ok': mode != 'refused', 'result': {word: data[word]}}))
''')
        script.chmod(0o700)
        return script

    def calls(self):
        path = self.root / 'calls.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def wait_for(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail('identity readback did not finish')
            time.sleep(0.01)

    def bridge(self, suffix=''):
        fake = FakeController(self.root / ('control' + suffix + '.sock'))
        self.addCleanup(fake.close)
        p = Pipes(fake.path, environ=self.environ, clock=lambda: self.now)
        self.addCleanup(p.close)
        return p, fake

    def ping(self, p, ident=1):
        p.send({'jsonrpc': '2.0', 'id': ident, 'method': 'ping'})
        self.assertEqual(p.until(ident, timeout=1)[0]['result'], {'echo': 'ping'})

    def identity_messages(self, fake):
        return [m for m in fake.received if m.get('method') == mcp.IDENTITY_METHOD]

    def wait_identity(self, p, fake, expected=None):
        expected = self.EXPECTED if expected is None else expected
        self.wait_for(lambda: p.adapter.identity.current == expected and p.adapter.identity.job is None)
        self.wait_for(lambda: any(h['hints'].get('identity') == expected for h in fake.hellos)
                      or any(m['params']['identity'] == expected for m in self.identity_messages(fake)))

    def test_cached_identity_is_in_hello_with_existing_hints_and_exact_read_commands(self):
        fake = FakeController(self.root / 'cached.sock')
        self.addCleanup(fake.close)
        adapter = mcp.Adapter(fake.path, environ=self.environ)
        self.wait_for(lambda: not adapter.identity.job.is_alive())
        self.assertTrue(adapter.connect())
        self.addCleanup(adapter.sock.close)
        hints = fake.hellos[0]['hints']
        self.assertEqual(hints['identity'], self.EXPECTED)
        self.assertEqual((hints['orca_terminal'], hints['cwd'], hints['agent'], hints['pid'], hints['ppid']),
                         (self.HANDLE, os.getcwd(), 'codex', os.getpid(), os.getppid()))
        self.assertEqual(self.calls(), [['orca-ide', 'terminal', 'show', '--terminal', self.HANDLE, '--json'],
                                       ['orca-ide', 'worktree', 'show', '--worktree', 'path:' + self.WORKTREE, '--json']])
        self.assertEqual(self.identity_messages(fake), [], 'hello already carries the completed identity')

    def test_slow_initial_read_never_delays_hello_or_client_and_notifies_when_ready(self):
        gate = self.root / 'gate-terminal'
        gate.touch()
        p, fake = self.bridge()
        self.ping(p)
        self.assertNotIn('identity', fake.hellos[0]['hints'])
        self.assertEqual(self.identity_messages(fake), [])
        gate.unlink()
        self.wait_identity(p, fake)
        self.assertEqual(self.identity_messages(fake), [{'jsonrpc': '2.0', 'method': mcp.IDENTITY_METHOD,
                                                        'params': {'identity': self.EXPECTED}}])
        self.assertEqual([m.get('id') for m in fake.received if 'id' in m], [1])

    def test_traffic_refreshes_at_most_every_minute_and_only_changes_notify(self):
        p, fake = self.bridge()
        self.wait_identity(p, fake)
        initial_messages = len(self.identity_messages(fake))
        self.now = 59.9
        self.ping(p)
        self.assertEqual(len(self.calls()), 2)
        self.now = 60
        self.ping(p, 2)
        self.wait_for(lambda: len(self.calls()) == 4 and p.adapter.identity.job is None)
        self.assertEqual(len(self.identity_messages(fake)), initial_messages)
        self.data['terminal']['title'] = '◐ Analyst'
        self.write_data()
        self.now = 120
        self.ping(p, 3)
        changed = dict(self.EXPECTED, role='Analyst')
        self.wait_identity(p, fake, changed)
        self.assertEqual(self.identity_messages(fake)[-1]['params'], {'identity': changed})
        self.assertEqual(len(self.calls()), 6)
        self.now = 180
        time.sleep(0.1)
        self.assertEqual(len(self.calls()), 6, 'idle time never starts a refresh')

    def test_reconnect_hello_uses_cache_and_refreshes_even_before_one_minute(self):
        p, fake = self.bridge()
        self.wait_identity(p, fake)
        self.data['terminal']['title'] = 'Reviewer · round 2'
        self.write_data()
        fake.drop()
        self.wait_for(lambda: p.adapter.sock is None)
        self.now = 3
        self.ping(p)
        self.assertEqual(fake.hellos[-1]['hints']['identity'], self.EXPECTED)
        self.wait_identity(p, fake, dict(self.EXPECTED, role='Reviewer'))
        self.assertEqual(len(self.calls()), 4)

    def test_only_one_resolution_runs_while_client_traffic_keeps_arriving(self):
        gate = self.root / 'gate-terminal'
        gate.touch()
        p, fake = self.bridge()
        self.wait_for(lambda: len(self.calls()) == 1)
        for ident in range(1, 11):
            self.now += 60
            self.ping(p, ident)
        self.assertEqual(len(self.calls()), 1, 'traffic never overlaps another native readback')
        gate.unlink()
        self.wait_identity(p, fake)
        self.assertEqual(len(self.calls()), 2)

    def test_each_native_read_timeout_exit_bad_json_or_refusal_leaves_mcp_available(self):
        self.assertEqual(mcp.IDENTITY_TIMEOUT, 3)
        for word in ('terminal', 'worktree'):
            for mode in ('timeout', 'exit', 'json', 'refused'):
                with self.subTest(word=word, mode=mode):
                    self.data.pop('terminal_mode', None)
                    self.data.pop('worktree_mode', None)
                    self.data[word + '_mode'] = mode
                    self.write_data()
                    p, fake = self.bridge(word + mode)
                    self.ping(p)
                    self.assertNotIn('identity', fake.hellos[0]['hints'])
                    self.wait_for(lambda: p.adapter.identity.job is None)
                    self.assertEqual(p.adapter.identity.current, {})
                    self.assertEqual(self.identity_messages(fake), [])
                    self.ping(p, 2)
                    self.assertEqual(p.close(), 0)

    def test_missing_handle_or_cli_never_reads_or_delays_mcp(self):
        (self.bin / 'orca-ide').unlink()
        for index, environ in enumerate((dict(self.environ), {'PATH': str(self.bin)})):
            with self.subTest(environ=environ):
                self.environ = environ
                p, fake = self.bridge(str(index))
                self.ping(p)
                self.wait_for(lambda: p.adapter.identity.job is None)
                self.assertNotIn('identity', fake.hellos[0]['hints'])
                self.assertEqual(self.identity_messages(fake), [])
        self.assertEqual(self.calls(), [])

    def test_orca_ide_is_preferred_and_a_path_orca_cli_is_the_fallback(self):
        self.cli('orca')
        self.assertEqual(mcp.orca_cli(self.environ), str(self.bin / 'orca-ide'))
        (self.bin / 'orca-ide').unlink()
        p, fake = self.bridge()
        self.wait_identity(p, fake)
        self.assertEqual([c[0] for c in self.calls()], ['orca', 'orca'])

    def test_only_absolute_path_entries_are_consulted_for_the_orca_cli(self):
        environ = dict(self.environ, PATH=os.pathsep.join(('', '.', 'bin', './bin', '../bin', str(self.bin))))
        with patch.object(mcp.shutil, 'which', wraps=mcp.shutil.which) as which:
            self.assertEqual(mcp.orca_cli(environ), str(self.bin / 'orca-ide'))
        self.assertEqual(which.call_args_list, [unittest.mock.call('orca-ide', path=str(self.bin))])
        self.cli('orca')
        (self.bin / 'orca-ide').unlink()
        with patch.object(mcp.shutil, 'which', wraps=mcp.shutil.which) as which:
            self.assertEqual(mcp.orca_cli(environ), str(self.bin / 'orca'))
        self.assertEqual([call.kwargs['path'] for call in which.call_args_list], [str(self.bin), str(self.bin)])
        relative = dict(environ, PATH=os.pathsep.join(('', '.', 'bin', './bin', '../bin')))
        with patch.object(mcp.shutil, 'which', side_effect=AssertionError('relative PATH entry was consulted')):
            self.assertIsNone(mcp.orca_cli(relative))

    def test_the_screen_reader_and_links_to_it_are_never_executed(self):
        with patch.object(mcp.shutil, 'which', return_value='/usr/bin/orca'), \
                patch.object(mcp.subprocess, 'run', side_effect=AssertionError('must never execute screen reader')) as run:
            p, fake = self.bridge()
            self.ping(p)
            self.wait_for(lambda: p.adapter.identity.job is None)
            self.assertEqual(p.adapter.identity.current, {})
            run.assert_not_called()
        with patch.object(mcp.shutil, 'which', return_value='/fixture/orca'), \
                patch.object(mcp.os.path, 'realpath', return_value='/usr/bin/orca'):
            self.assertIsNone(mcp.orca_cli(self.environ), 'a symlink does not disguise the screen reader')

    def test_failed_refresh_clears_the_previous_identity_with_one_notification(self):
        p, fake = self.bridge()
        self.wait_identity(p, fake)
        self.data['terminal_mode'] = 'json'
        self.write_data()
        self.now = 60
        self.ping(p)
        self.wait_for(lambda: bool(self.identity_messages(fake))
                      and self.identity_messages(fake)[-1]['params'] == {'identity': {}})
        self.assertEqual(p.adapter.identity.current, {})
        count = len(self.identity_messages(fake))
        self.now = 120
        self.ping(p, 2)
        self.wait_for(lambda: p.adapter.identity.job is None)
        self.assertEqual(len(self.identity_messages(fake)), count, 'a repeated failure is unchanged')

    def test_role_task_issue_and_project_parsing_table_never_uses_native_ids(self):
        cases = [('Coordinator', 'Browser viewer (#192)', 192, 'Coordinator', 'Browser viewer', 192),
                 ('◐ Reviewer · round 2', 'X (repo#12)', 12, 'Reviewer', 'X', 12),
                 ('Analyst', 'Router comparison', None, 'Analyst', 'Router comparison', None),
                 ('Unknown title', 'Browser viewer (#192)', None, None, 'Browser viewer', None),
                 ('Follow-up reviewer · round 2', 'X', True, 'Follow-up reviewer', 'X', None),
                 ('Implementerish', 'X', 0, None, 'X', None),
                 ('Lead ' + 'x' * 50, '', -1, ('Lead ' + 'x' * 50)[:40], None, None)]
        for title, display, issue, role, task, number in cases:
            with self.subTest(title=title, display=display, issue=issue):
                worktree = dict(self.data['worktree'], displayName=display, linkedIssue=issue)
                got = mcp.orca_identity(dict(self.data['terminal'], title=title), worktree)
                self.assertEqual((got.get('role'), got.get('task'), got.get('issue')), (role, task, number))
                self.assertEqual(got['project'], 'os')
                self.assertNotIn(self.HANDLE, json.dumps(got))
                self.assertNotIn('repo_internal_id', json.dumps(got))
        for path, project in (('/home/j3w1/dev/demo', 'demo'), ('/tmp/demo/task', None)):
            got = mcp.orca_identity(self.data['terminal'], dict(self.data['worktree'], path=path))
            self.assertEqual(got.get('project'), project)

    def test_orca_identity_accepts_operator_tab_title(self):
        worktree = dict(self.data['worktree'], displayName='Task (#42)', linkedIssue=42)
        for prefix in ('Coordinator', 'Operator'):
            got = mcp.orca_identity(dict(self.data['terminal'], title=f'{prefix} · neon/med'), worktree)
            self.assertEqual(got.get('role'), prefix)
            self.assertEqual(got.get('issue'), 42)
            got_pipe = mcp.orca_identity(dict(self.data['terminal'], title=f'{prefix} │ neon/med │ #42'), worktree)
            self.assertEqual(got_pipe.get('role'), f'{prefix} │ neon/med │ #42')

    def test_orca_identity_accepts_orchestrator_tab_title(self):
        worktree = dict(self.data['worktree'], displayName='Task (#42)', linkedIssue=42)
        got = mcp.orca_identity(dict(self.data['terminal'], title='Orchestrator · neon/med'), worktree)
        self.assertEqual(got.get('role'), 'Orchestrator')
        self.assertEqual(got.get('issue'), 42)
        got_pipe = mcp.orca_identity(dict(self.data['terminal'], title='Orchestrator │ neon/med │ #42'), worktree)
        self.assertEqual(got_pipe.get('role'), 'Orchestrator │ neon/med │ #42')


class InstanceBindingTests(unittest.TestCase):
    def test_command_line_selects_the_registry_socket_without_a_client_field(self):
        for argv, instance in (([], mcp.instances.MAIN),):
            with self.subTest(instance=instance.name), patch.object(mcp, 'Adapter') as constructor:
                constructor.return_value.run.return_value = 0
                self.assertEqual(mcp.main(argv), 0)
                constructor.assert_called_once_with(path=str(instance.control_socket), instance=instance)
        with patch.object(mcp, 'Adapter') as constructor, self.assertRaises(SystemExit):
            mcp.main(['--instance', 'unknown'])
        constructor.assert_not_called()


class LazyToolsTests(unittest.TestCase):
    FULL_TOOLS = [
        {'name': 'browser_status',
         'description': 'OM Browser state: browser and engine, key store, who holds control (lease), '
                        'the control epoch, your view, auth waits, downloads and dialogs. Read first.',
         'inputSchema': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}},
        {'name': 'browser_guide',
         'description': 'OM Browser guide. Omit topic for a compact index; pass topic to read one section.',
         'inputSchema': {'type': 'object', 'properties': {'topic': {'type': 'string', 'maxLength': 64}},
                         'required': [], 'additionalProperties': False}},
        {'name': 'browser_lease',
         'description': 'Hold control of the browser for a series of actions.',
         'inputSchema': {'type': 'object', 'properties': {'action': {'type': 'string'}}, 'required': ['action']}},
        {'name': 'browser_snapshot',
         'description': 'Capture accessibility snapshot of the current page.',
         'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
        {'name': 'browser_click',
         'description': 'Click an element on the page.',
         'inputSchema': {'type': 'object', 'properties': {'ref': {'type': 'string'}}, 'required': ['ref']}},
    ]

    def setUp(self):
        self.t = tempfile.TemporaryDirectory(prefix='ceml')
        self.addCleanup(self.t.cleanup)
        self.path = pathlib.Path(self.t.name) / 'control.sock'

    def _init(self, p):
        p.send({'jsonrpc': '2.0', 'id': 'init', 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        p.until('init')
        p.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})

    def test_default_lazy_tools_advertises_minimal_bootstrap_under_1536_bytes_and_activates_explicitly(self):
        fake = FakeController(self.path, tools=self.FULL_TOOLS)
        self.addCleanup(fake.close)
        p = Pipes(self.path, environ={'CODEX_THREAD_ID': 't1'})
        self.addCleanup(p.close)
        self._init(p)

        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        listed = p.until(1)[0]['result']['tools']
        self.assertEqual([t['name'] for t in listed], ['browser_status', 'browser_guide', 'browser_activate_tools'])
        self.assertLessEqual(len(json.dumps(listed).encode('utf-8')), 1536)

        # browser_status does not expand tools or emit list_changed.
        p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'browser_status', 'arguments': {}}})
        _, seen = p.until(2)
        self.assertEqual(seen, [])
        p.send({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})
        self.assertEqual([t['name'] for t in p.until(3)[0]['result']['tools']],
                         ['browser_status', 'browser_guide', 'browser_activate_tools'])

        # Explicit activation is handled by the adapter and emits notifications/tools/list_changed.
        p.send({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                'params': {'name': 'browser_activate_tools', 'arguments': {}}})
        act = p.until(4)[0]['result']
        self.assertFalse(act['isError'])
        payload = json.loads(act['content'][0]['text'])
        self.assertEqual(payload, {'activated': True, 'scope': 'full', 'already_active': False})
        notif = p.recv()
        self.assertEqual(notif, {'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})
        self.assertFalse(any(m.get('params', {}).get('name') == 'browser_activate_tools' for m in fake.received))

        # Subsequent tools/list returns the full tool list without browser_activate_tools.
        p.send({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/list'})
        full = p.until(5)[0]['result']['tools']
        self.assertEqual([t['name'] for t in full], [t['name'] for t in self.FULL_TOOLS])

        # Second activation reports already_active and does not emit a duplicate notification.
        p.send({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
                'params': {'name': 'browser_activate_tools', 'arguments': {}}})
        act2 = json.loads(p.until(6)[0]['result']['content'][0]['text'])
        self.assertTrue(act2['already_active'])
        p.send({'jsonrpc': '2.0', 'id': 7, 'method': 'ping'})
        _, seen_after = p.until(7)
        self.assertEqual(seen_after, [])

    def test_browser_guide_implicitly_activates_full_tools_and_emits_list_changed(self):
        fake = FakeController(self.path, tools=self.FULL_TOOLS)
        self.addCleanup(fake.close)
        p = Pipes(self.path, environ={'ANTIGRAVITY_AGENT': '1'})
        self.addCleanup(p.close)
        self._init(p)

        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual([t['name'] for t in p.until(1)[0]['result']['tools']],
                         ['browser_status', 'browser_guide', 'browser_activate_tools'])

        p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'browser_guide', 'arguments': {}}})
        reply = p.until(2)[0]
        self.assertEqual(reply['result'], {'echo': 'tools/call'})
        notif = p.recv()
        self.assertEqual(notif, {'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})

        p.send({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})
        self.assertEqual([t['name'] for t in p.until(3)[0]['result']['tools']], [t['name'] for t in self.FULL_TOOLS])

    def test_eager_opt_out_via_env_and_cli_flag_returns_full_tools_immediately(self):
        for val in ('0', 'false', 'off', 'no', 'eager'):
            self.assertFalse(mcp.lazy_tools_enabled({'OM_BROWSER_LAZY_TOOLS': val}))
        for val in ('1', 'true', 'on', 'yes', 'lazy', ''):
            self.assertTrue(mcp.lazy_tools_enabled({'OM_BROWSER_LAZY_TOOLS': val}))
        self.assertTrue(mcp.lazy_tools_enabled({}))

        fake = FakeController(self.path, tools=self.FULL_TOOLS)
        self.addCleanup(fake.close)
        p = Pipes(self.path, environ={'OM_BROWSER_LAZY_TOOLS': '0'})
        self.addCleanup(p.close)
        self._init(p)
        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual([t['name'] for t in p.until(1)[0]['result']['tools']], [t['name'] for t in self.FULL_TOOLS])

        with patch.object(mcp, 'Adapter') as constructor:
            constructor.return_value.run.return_value = 0
            self.assertEqual(mcp.main(['--no-lazy-tools']), 0)
            constructor.assert_called_once_with(path=str(mcp.instances.MAIN.control_socket),
                                                instance=mcp.instances.MAIN, lazy_tools=False)
        with patch.object(mcp, 'Adapter') as constructor:
            constructor.return_value.run.return_value = 0
            self.assertEqual(mcp.main(['--lazy-tools']), 0)
            constructor.assert_called_once_with(path=str(mcp.instances.MAIN.control_socket),
                                                instance=mcp.instances.MAIN, lazy_tools=True)

    def test_scope_none_returns_empty_tools_connected_and_disconnected_and_refuses_activate(self):
        # Connected with env OM_BROWSER_SCOPE=none.
        fake = FakeController(self.path, tools=self.FULL_TOOLS)
        self.addCleanup(fake.close)
        p = Pipes(self.path, environ={'OM_BROWSER_SCOPE': 'none'})
        self.addCleanup(p.close)
        self._init(p)
        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual(p.until(1)[0]['result']['tools'], [])
        p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'browser_activate_tools', 'arguments': {}}})
        res = p.until(2)[0]['result']
        self.assertTrue(res['isError'])
        self.assertEqual(json.loads(res['content'][0]['text'])['code'], 'scope_refused')
        p.send({'jsonrpc': '2.0', 'id': 3, 'method': 'ping'})
        _, seen = p.until(3)
        self.assertEqual(seen, [])

        # Connected with controller hello returning scope='none'.
        path2 = pathlib.Path(self.t.name) / 'control2.sock'
        fake2 = FakeController(path2, hello_reply={'v': 1, 'ok': True, 'session': 's2', 'scope': 'none'},
                               tools=self.FULL_TOOLS)
        self.addCleanup(fake2.close)
        p2 = Pipes(path2, environ={})
        self.addCleanup(p2.close)
        self._init(p2)
        p2.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual(p2.until(1)[0]['result']['tools'], [])

        # Disconnected fallback with OM_BROWSER_SCOPE=none also returns [].
        p3 = Pipes(pathlib.Path(self.t.name) / 'missing.sock', environ={'OM_BROWSER_SCOPE': 'none'})
        self.addCleanup(p3.close)
        p3.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual(p3.recv()['result']['tools'], [])

    def test_reconnect_after_activation_keeps_full_tools_active(self):
        fake = FakeController(self.path, tools=self.FULL_TOOLS)
        self.addCleanup(fake.close)
        p = Pipes(self.path, environ={'CODEX_THREAD_ID': 't1'})
        self.addCleanup(p.close)
        self._init(p)
        p.send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'browser_activate_tools', 'arguments': {}}})
        p.until(1)
        self.assertEqual(p.recv()['method'], 'notifications/tools/list_changed')
        fake.drop()
        self.assertEqual(p.recv()['method'], 'notifications/tools/list_changed')
        p.adapter.last_try = None
        p.send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        reply, _ = p.until(2)
        self.assertEqual([t['name'] for t in reply['result']['tools']], [t['name'] for t in self.FULL_TOOLS])


if __name__ == '__main__':
    unittest.main()
