"""Issue #220 PoD2 fixture, prepared by a worker and executed only by Root.

This is NOT a test_ module, mocked acceptance, an installer, or live-owner evidence.
Native modules are loaded only from --release/src; no third-party byte is written.
CE's supported constructor/reader parameters bind a private synthetic profile. The
only substituted host facts are the CE systemctl adapter (the actual child PID)
and CE policy/owner paths. No Hermes function, store row or clock is patched.

Root must review and commit the combined candidate first, seal the pristine and
previous patched releases, create an EMPTY 0700 task scratch and a new evidence
filename, and run the tool with the pristine venv Python in a transient unit:
PrivateNetwork=yes, PrivatePIDs=yes, ProtectHome=tmpfs, ProtectSystem=strict, PrivateTmp=yes,
NoNewPrivileges=yes, UMask=0077, KillMode=control-group, RuntimeMaxSec=45min;
bind the exact candidate read-only, BOTH sealed releases read-only, and only the
chosen scratch/evidence directories writable. The CE candidate must be an
existing ce_kit protected copy (its source.json beside tree is bound read-only),
with its committed manifest valid. Bind the unchanged old CE relay file from
the protected 884207769a130ff4960eb312908277d7afdb3d1b copy read-only at
/run/ce220-legacy-relay.py; this packet checks its exact SHA-256 before loading.
Hide /etc/hermes,
/etc/ce-dev/hermes{,.json}, /etc/ce-dev/telegram, /var/lib/ce-dev/admin,
/var/lib/ce-dev/hermes,
/var/lib/ce-telegram, /run/ce-admin, /run/ce-telegram, /run/ce-hermes,
/run/dbus, /run/systemd/private and /run/user. No live home/config is inspected.
Only loopback fakes run in the unit; no provider credentials are inherited.
Bind the chosen --scratch directory writable at /run/ce220-synthetic and
read-only at /run/ce220-confirmation in that unit. Both binds name the same inode.
The native gateway uses the writable view; confirmation and direct SQL observations
use the read-only view, matching the real admission unit. This also prevents
SQLite's Root ownership checks from touching WAL metadata. Root-owned private
aliases preserve the actual safe-file reader's ancestor ownership checks.

The native profile necessarily holds synthetic transcripts. Never export it,
native logs, provider requests, HTTP bodies, or exception text as evidence.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

OWNER = 1000000001
BOT = 123456789
BOT_TOKEN = str(BOT) + ':' + 'TEST-fake-bot-token-' + 'a' * 20
CLIENT_TOKEN = str(BOT) + ':' + 'c' * 43
LEGACY_CE_COMMIT = '884207769a130ff4960eb312908277d7afdb3d1b'
LEGACY_RELAY_PATH = Path('/run/ce220-legacy-relay.py')
LEGACY_RELAY_SHA256 = 'ddb1eedeec02389e094b46fe6249c1ae6dd5334c98e34e989e354a9557714198'
SYNTHETIC_ROOT = Path('/run/ce220-synthetic')
CONFIRMATION_ROOT = Path('/run/ce220-confirmation')
COMPRESSION_SEED_EXCHANGES = 5
COMPRESSION_ASSISTANT_BYTES = 8000
CONFIRMATION_UNKNOWN_REASONS = {
    'managed store schema, lock or read is unavailable': 'read_unavailable',
    'managed store directory entries changed during read': 'directory_entries_changed',
    'managed store contents changed during read': 'contents_changed',
    'managed store is not read-only': 'writable_directory',
    'managed store file is not read-only': 'writable_file',
    'managed store files are unsafe or unreadable': 'unsafe_or_changed_files',
    'unsafe managed store directory': 'unsafe_directory',
    'unsafe or unreadable managed store file': 'unsafe_file',
    'managed store identity is unavailable': 'identity_unavailable',
    'managed store is missing': 'missing_store',
    'managed store schema is unavailable': 'unsafe_schema',
    'WAL read requires existing WAL and shared-memory files': 'missing_sidecars',
    'synthetic managed bot identity unavailable': 'bot_identity',
}
SYSTEMCTL = ['systemctl', 'show', 'ce-hermes.service', '-p', 'LoadState', '-p', 'ActiveState',
             '-p', 'MainPID', '-p', 'InvocationID']
PNG = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489'
                    '0000000d4944415478da63f8cfc0f01f0005000201ffa3a8b2b10000000049454e44ae426082')


def check(value):
    if not value:
        raise AssertionError('scenario assertion')


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def mid(update):
    return (update.get('message') or update['edited_message'])['message_id']


def message_date(update):
    return (update.get('message') or update['edited_message'])['date']


def native_env(home):
    """Construct, rather than filter, the environment; never consult the owner's credentials."""
    return {'PATH': '/usr/bin', 'LANG': 'C.UTF-8', 'TZ': 'UTC', 'TERM': 'dumb', 'NO_COLOR': '1',
            'HOME': str(home), 'HERMES_HOME': str(home / '.hermes'),
            'HERMES_MANAGED_DIR': str(home / 'managed'), 'XDG_CONFIG_HOME': str(home / '.config'),
            'XDG_DATA_HOME': str(home / '.local/share'), 'XDG_STATE_HOME': str(home / '.local/state'),
            'XDG_CACHE_HOME': str(home / '.cache'), 'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1',
            'HERMES_DISABLE_LAZY_INSTALLS': '1', 'TELEGRAM_BOT_TOKEN': CLIENT_TOKEN,
            'TELEGRAM_ALLOWED_USERS': str(OWNER), 'TELEGRAM_HOME_CHANNEL': str(OWNER),
            'HERMES_TELEGRAM_DISABLE_FALLBACK_IPS': '1',
            'HERMES_TELEGRAM_TEXT_BATCH_DELAY_SECONDS': '0',
            'HERMES_TELEGRAM_TEXT_BATCH_SPLIT_DELAY_SECONDS': '0',
            'AWS_EC2_METADATA_DISABLED': 'true', 'NO_PROXY': '127.0.0.1,localhost'}


class LossGate:
    """External loopback transport fault, never a replacement for a native handler.

    Normally bytes pass unchanged. A selected inbound message may be withheld from
    Bot API responses, after CE persisted its offer, while controls still arrive.
    Native offset requests and actually returned served identities are counted.
    """
    def __init__(self):
        self.target_port = None
        self.block_mid = None
        self.dropped = 0
        self.delivered = []
        self.last_updates = {}
        self.replay_mid = None
        self.wire_replays = 0
        self.offset = 0
        self.lock = threading.Lock()
        gate = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                conn = http.client.HTTPConnection('127.0.0.1', gate.target_port, timeout=65)
                try:
                    conn.request(self.command, self.path, body, {'Content-Type': self.headers.get('Content-Type', '')})
                    if self.path.endswith('/getUpdates'):
                        from fake_telegram import fields_of
                        request = fields_of(self.headers.get('Content-Type'), body)
                        with gate.lock:
                            # The acknowledgement is the actual native request, not a later long-poll answer.
                            gate.offset = max(gate.offset, int(request.get('offset') or 0))
                    response = conn.getresponse()
                    status, data, content_type = response.status, response.read(), response.getheader('Content-Type')
                finally:
                    conn.close()
                if self.path.endswith('/getUpdates') and status == 200:
                    doc = json.loads(data)
                    kept = []
                    with gate.lock:
                        for update in doc.get('result') or []:
                            msg = update.get('message') or update.get('edited_message') or {}
                            ident = msg.get('message_id')
                            if ident == gate.block_mid:
                                gate.dropped += 1
                            else:
                                kept.append(update)
                                gate.delivered.append((update['update_id'], ident))
                                gate.last_updates[ident] = update
                        if gate.replay_mid is not None:
                            replay = gate.last_updates[gate.replay_mid]
                            kept.append(replay)
                            gate.delivered.append((replay['update_id'], gate.replay_mid))
                            gate.wire_replays += 1
                            gate.replay_mid = None
                        kept.sort(key=lambda update: update['update_id'])
                    doc['result'] = kept
                    data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type or 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(data)

            do_GET = do_POST

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base(self):
        return 'http://127.0.0.1:' + str(self.server.server_port)

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def acknowledged(self, served_ids):
        with self.lock:
            return any(served in served_ids and self.offset > served for served, _ in self.delivered)


class NativeFixture:
    def __init__(self, repo, release, legacy, root):
        self.repo, self.release, self.legacy, self.root = repo, release, legacy, root
        self.home, self.profile = root / 'home', root / 'home/.hermes'
        self.proc = None
        self.relay = None
        self.release_in_use = release
        self.seq = 0
        self.block_next = False
        self.provider_entered = threading.Event()
        self.provider_waiting = threading.Event()
        self.provider_release = threading.Event()
        self.provider_release.set()
        self.confirmation_held = threading.Event()
        self.confirmation_withheld = 0
        self.stack = contextlib.ExitStack()
        self.reads = 0
        self.native_starts = 0
        self.native_code_checks = 0
        self.final_seen = {}
        self.registry_checks = 0
        self.observation_unknowns = {}

    def __enter__(self):
        try:
            self.setup()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def setup(self):
        self.root.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        # AF_UNIX has a 108-byte limit; these sockets live only in the unit's PrivateTmp.
        self.sockets = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix='ce220-')))
        (self.home / 'managed').mkdir(mode=0o700)
        self.profile.mkdir(mode=0o700)
        self.state = self.root / 'relay'
        self.state.mkdir(mode=0o700)
        sys.path.insert(0, str(self.repo / 'kit/lib'))
        sys.path.insert(0, str(self.release / 'src'))
        fake = load_file('fake_telegram', self.repo / 'tests/fake_telegram.py')
        self.llm = load_file('ce_native_fake_llm', self.release / 'src/tests/fakes/fake_llm_provider.py')
        from tests.fakes.platforms.telegram_standin import TelegramStandin
        self.standin = TelegramStandin(token=CLIENT_TOKEN)
        self.fake = fake.FakeTelegram(BOT_TOKEN, clock=time.time).start()
        self.stack.callback(self.fake.stop)
        self.model = self.llm.FakeLLMServer(self.model_response, aux=self.aux_response)
        self.model.start()
        self.stack.callback(self.model.stop)
        self.gate = LossGate()
        self.gate.start()
        self.stack.callback(self.gate.stop)
        self.write_config()
        self.registry_checks = check_registry(self.release)
        self.new_relay()
        self.start()

    def model_response(self, record):
        if self.block_next:
            self.block_next = False
            self.provider_waiting.set()
            self.provider_entered.set()
            try:
                check(self.provider_release.wait(180))
            finally:
                self.provider_waiting.clear()
        return self.llm.Text(getattr(self, 'compression_history_reply', 'CE220FIXTURE'))

    def aux_response(self, record):
        return self.llm.Text('## Goal\nExercise synthetic input continuity.\n## Progress\n'
                             '### Done\n- Read and answered the synthetic inputs.\n'
                             '## Next Steps\n- Continue from the latest input.\n')

    def write_config(self):
        import hermes_yaml as yaml
        self.llm.write_hermes_home(self.profile, self.model.base_url)
        path = self.profile / 'config.yaml'
        config = yaml.safe_load(path.read_text())
        config.update({
            'updates': {'check': False}, 'agent': {'api_max_retries': 1, 'environment_probe': False},
            'approvals': {'mode': 'manual', 'destructive_slash_confirm': False},
            'display': {'busy_input_mode': 'queue'}, 'skills': {'auto_load': []},
            'auxiliary': {'title_generation': {'enabled': False}},
            'platforms': {'telegram': {'enabled': True, 'extra': {
                'base_url': self.gate.base + '/bot', 'base_file_url': self.gate.base + '/file/bot'}}},
            'stt': {'provider': 'ce_fixture', 'enabled': True, 'providers': {'ce_fixture': {
                'type': 'command', 'normalize': False, 'output_format': 'txt',
                'command': ' '.join(shlex.quote(str(p)) for p in
                    (self.release / 'venv/bin/python', '-B', '-I', self.repo / 'tests/hermes_pristine_fixture.py',
                     '--stt-root', self.root, '--stt-input')) + ' {input_path}'}}},
        })
        path.write_text(yaml.safe_dump(config, sort_keys=False))

    def new_relay(self, *, legacy=False):
        self.seq += 1
        if legacy:
            # Start the old history before the new relay upgrades this same directory.
            check(not self.relay._held and not self.relay._ingress
                  and not self.gate.delivered and not self.fake.queue)
            legacy_state = self.root / 'legacy-relay'
            legacy_state.mkdir(mode=0o700)
            self.state = legacy_state
            # CE source, not third-party source: use the exact reviewed pre-custody implementation.
            source = LEGACY_RELAY_PATH.read_bytes()
            check(hashlib.sha256(source).hexdigest() == LEGACY_RELAY_SHA256)
            import types
            module = types.ModuleType('ce_legacy_relay_fixture')
            sys.modules[module.__name__] = module
            exec(compile(source, '<reviewed-legacy-ce-relay>', 'exec'), module.__dict__)
            probes = {'busy_probe': lambda: self.runtime().get('busy')}
        else:
            import ce_telegram_relay as module
            probes = {'runtime_probe': self.runtime, 'confirm_probe': self.relay_confirm}
        self.relay = module.Relay(bot_token=BOT_TOKEN, client_token=CLIENT_TOKEN, owner_id=OWNER,
            hermes_uid=os.getuid(), state_dir=self.state, upstream=self.fake.base, port=0,
            control_path=self.sockets / ('control-' + str(self.seq) + '.sock'),
            admission_path=self.sockets / 'unused-admission.sock', control_uids=(os.getuid(),),
            control_gid=os.getgid, browser_path=self.sockets / 'unused-browser.sock',
            broker_path=self.sockets / 'unused-broker.sock', busy_mode='queue', long_poll=0, short_wait=0.2,
            log=lambda _: None, **probes)
        self.relay.start(poll=False)
        self.gate.target_port = self.relay.port

    def start(self, release=None, *, ready=None):
        self.release_in_use = release or self.release
        self.proc = subprocess.Popen([str(self.release_in_use / 'venv/bin/python'), '-B', '-I', '-m',
            'hermes_cli.main', 'gateway', 'run'], cwd=self.home, env=native_env(self.home),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.native_starts += 1
        self.wait(lambda: self.runtime().get('busy') is False and (ready is None or ready()), timeout=90)
        self.wait(lambda: bool(self.fake.called('getMe')))
        if self.release_in_use == self.release:
            doc = json.loads((self.profile / 'gateway_state.json').read_text())
            check('ce_delivery' not in doc and doc.get('code_sha') == self.native_commit())
            self.native_code_checks += 1

    def native_commit(self):
        return json.loads((self.release / 'VERSION.json').read_text())['pin']['commit']

    def runner(self, argv, timeout=10):
        check(argv == SYSTEMCTL)
        alive = self.proc is not None and self.proc.poll() is None
        if not alive:
            return 0, 'LoadState=loaded\nActiveState=inactive\nMainPID=0\nInvocationID=\n', ''
        # A synthetic binding of the *actual* child, never a query of the live ce-hermes unit.
        check(Path('/proc/' + str(self.proc.pid) + '/stat').is_file())
        return 0, ('LoadState=loaded\nActiveState=active\nMainPID=' + str(self.proc.pid)
                   + '\nInvocationID=' + format(self.proc.pid, '032x') + '\n'), ''

    def runtime(self):
        import ce_admin
        return ce_admin.hermes_runtime(self.profile, runner=self.runner)

    def confirmation_profile(self):
        relative = self.root.relative_to(SYNTHETIC_ROOT)
        home = CONFIRMATION_ROOT / relative / 'home/.hermes'
        check(os.path.samefile(home, self.profile))
        check(os.statvfs(home).f_flag & os.ST_RDONLY)
        return home

    def confirm(self, messages):
        import ce_admin
        self.reads += 1
        if self.relay.status().get('identity') != 'ok':
            return {'ok': True, 'store': {'state': 'unknown', 'reason': 'synthetic managed bot identity unavailable'}}
        return {'ok': True, 'store': ce_admin.hermes_confirm(messages, owner=str(OWNER),
                                                          home=self.confirmation_profile(), uid=os.getuid())}

    def observed_count(self, update):
        store = self.confirm([{'message_id': mid(update), 'date': message_date(update)}])['store']
        if store.get('state') == 'unknown':
            kind = CONFIRMATION_UNKNOWN_REASONS.get(store.get('reason'), 'other_unknown')
            reasons = getattr(self, 'observation_unknowns', None)
            if reasons is None:
                self.observation_unknowns = reasons = {}
            reasons[kind] = reasons.get(kind, 0) + 1
            check(kind in ('read_unavailable', 'directory_entries_changed', 'contents_changed'))
            # Every count remains unknown; unsafe-file/identity failures are never retried.
            return None
        check(store['state'] == 'ok')
        count = store['counts'][str(mid(update))]
        check(type(count) is int and count >= 0)
        return count

    def count(self, update):
        observed = {}
        def snapshot():
            count = self.observed_count(update)
            if count is None:
                return False
            observed['count'] = count
            return True
        # Use the normal bounded observation loop, including an enclosing phase's
        # original deadline. Unknown is never a zero or a confirmation.
        self.wait(snapshot)
        return observed['count']

    def relay_confirm(self, messages):
        """Read R3 unchanged; optionally withhold CE's response after native exposure.

        The loss gate records delivery before writing the native HTTP response.
        Before that boundary, genuine reads still supply the saved baseline. A
        read racing delivery is checked here *after* R3 returns, so it cannot
        confirm the native row while this external CE response gate is held.
        Direct count observations always use confirm(), outside this gate.
        """
        reply = self.confirm(messages)
        with self.gate.lock:
            delivered = {ident for _, ident in self.gate.delivered}
            if self.confirmation_held.is_set() and any(m['message_id'] in delivered for m in messages):
                self.confirmation_withheld += 1
                return {'ok': True, 'store': {'state': 'unknown',
                        'reason': 'synthetic CE confirmation response withheld after exposure'}}
        return reply

    def pulse(self):
        self.relay.poll_once()
        self.relay.tick_held()

    def wait(self, predicate, timeout=60):
        previous = getattr(self, '_wait_deadline', None)
        deadline = time.monotonic() + timeout
        if previous is not None:
            deadline = min(deadline, previous)
        self._wait_deadline = deadline
        try:
            while time.monotonic() < deadline:
                self.pulse()
                if time.monotonic() >= deadline:
                    break
                ready = predicate()
                if time.monotonic() >= deadline:
                    break
                if ready:
                    return
                if self.proc is not None:
                    check(self.proc.poll() is None)
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        finally:
            self._wait_deadline = previous
        raise TimeoutError('scenario deadline')

    def control(self, op, **fields):
        reply = self.relay.control_request({'v': 1, 'op': op, **fields})
        check(reply.get('ok') is True)
        return reply

    def ingress(self, update, *, persisted=False):
        if persisted:
            return json.loads((self.state / 'ingress.json').read_text()).get(str(update['update_id'])) or {}
        return self.control('ingress.get', update_id=update['update_id']).get('message') or {}

    def pending(self, update):
        try:
            doc = json.loads((self.state / 'pending.json').read_text())
        except FileNotFoundError:
            return None
        return doc.get(str(update['update_id']))

    def served(self, update):
        doc = json.loads((self.state / 'pending.json').read_text())
        return {int(number): value for number, value in doc['_meta']['served'].items()
                if value['update_id'] == update['update_id']}

    def acknowledged(self, update):
        # Edits share their message_id with the original. Only this input's
        # actual wire numbers can prove that the native adapter advanced past it.
        if type(self.relay).__module__ == 'ce_legacy_relay_fixture':
            served_ids = {update['update_id']}
        else:
            served_ids = set(self.served(update))
        return self.gate.acknowledged(served_ids)

    def taken(self, update, baseline=0):
        observed = {}
        def confirmed():
            if (self.ingress(update).get('delivery') or {}).get('state') != 'confirmed':
                return False
            observed['count'] = self.count(update)
            check(observed['count'] > baseline and self.pending(update) is None)
            return True
        self.wait(confirmed)
        self.wait(lambda: self.runtime().get('busy') is False)
        # active_agents drops before reply delivery; prove the adapter's final same-message send as well.
        self.wait(lambda: self.acknowledged(update))
        def finals():
            return sum('CE220FIXTURE' in str(call.fields.get('text', ''))
                and (call.fields.get('reply_parameters') or {}).get('message_id') == mid(update)
                for call in self.fake.called('sendMessage') + self.fake.called('sendRichMessage'))
        def finished():
            if finals() <= self.final_seen.get(mid(update), 0):
                return False
            time.sleep(0.1)
            observed['count'] = self.count(update)
            return True
        self.wait(finished)
        self.final_seen[mid(update)] = finals()
        return {'confirmed': 1, 'baseline': baseline, 'distinct_uids': observed['count']}

    def text(self, text='Synthetic acceptance input.'):
        native = self.standin.dm(OWNER, text)
        return self.fake.push('message', native['message'])

    def command(self, command):
        return self.fake.command(OWNER, command)

    def block_model(self):
        self.provider_entered.clear()
        self.provider_release.clear()
        self.block_next = True

    def release_model(self):
        self.provider_release.set()

    def stop(self, *, planned=False):
        if self.proc is None or self.proc.poll() is not None:
            return
        if planned:
            result = subprocess.run([str(self.release_in_use / 'venv/bin/python'), '-B', '-I', '-m',
                'hermes_cli.main', 'gateway', 'stop'], cwd=self.home, env=native_env(self.home),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            check(result.returncode == 0)
            self.proc.wait(timeout=60)
        else:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(timeout=15)

    def restart(self, *, planned=False):
        pid = self.proc.pid
        self.stop(planned=planned)
        self.start()
        check(self.proc.pid != pid)

    def spool_count(self):
        path = self.profile / 'pending_messages'
        if not path.exists():
            return 0
        check(not path.is_symlink())
        entries = list(path.iterdir())
        check(all(p.is_file() and not p.is_symlink() for p in entries))
        return len(entries)

    def rows(self, update):
        # Counts only, fixed read-only SQL. Only the native gateway ever writes this database.
        conn = sqlite3.connect(self.confirmation_profile().joinpath('state.db').as_uri()
                               + '?mode=ro&readonly_shm=1', uri=True)
        try:
            return conn.execute("SELECT COUNT(*) FROM messages m JOIN sessions s ON s.id=m.session_id "
                "WHERE m.role='user' AND m.platform_message_id=? AND s.source='telegram' "
                "AND s.chat_id=? AND s.user_id=?", (str(mid(update)), str(OWNER), str(OWNER))).fetchone()[0]
        finally:
            conn.close()

    def __exit__(self, *exc):
        self.provider_release.set()
        with contextlib.suppress(Exception):
            self.stop()
        if self.relay is not None:
            with contextlib.suppress(Exception):
                self.relay.stop()
        self.stack.close()


def photo(fixture, *, caption=None, album=None):
    ident = 'photo-' + str(fixture.fake.next_message + 1)
    fixture.fake.add_file(ident, 'photos/' + ident + '.png', PNG)
    media = [{'file_id': ident, 'file_unique_id': 'u-' + ident, 'width': 1, 'height': 1, 'file_size': len(PNG)}]
    return fixture.fake.attachment(OWNER, 'photo', media, caption=caption,
                                   **({'media_group_id': album} if album else {}))


def basic(fixture, command=False):
    update = fixture.command('/queue Synthetic acceptance input.') if command else fixture.text()
    return fixture.taken(update)


def text_edit(fixture):
    original = fixture.text()
    fixture.taken(original)
    baseline = fixture.count(original)
    edited = fixture.fake.edit(original, text='Synthetic edited acceptance input.')
    check(mid(edited) == mid(original) and message_date(edited) == message_date(original))
    counts = fixture.taken(edited, baseline)
    check(counts['distinct_uids'] >= 2)
    return counts


def media_edit(fixture):
    original = photo(fixture, caption='Synthetic photo.')
    fixture.taken(original)
    before = fixture.count(original)
    model_calls = len(fixture.model.main_requests())
    edited = fixture.fake.edit(original, caption='Synthetic edited caption.')
    fixture.wait(lambda: fixture.acknowledged(edited))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        fixture.pulse()
        check(fixture.runtime().get('busy') is False)
        time.sleep(0.05)
    check(fixture.count(edited) == before and len(fixture.model.main_requests()) == model_calls)
    return {'confirmed': 1, 'control_offset_acknowledged': 1, 'native_new_turns': 0, 'distinct_uids': before}


def album(fixture):
    # All three arrive together, with one Telegram album identity; CE must serialize them.
    updates = [photo(fixture, caption='Synthetic album.' if i == 0 else None, album='synthetic-album') for i in range(3)]
    result = []
    for update in updates:
        counts = fixture.taken(update)
        check(counts['distinct_uids'] == 1)
        result.append(counts)
    offered = [fixture.ingress(update)['delivery']['served_id'] for update in updates]
    check(offered == sorted(set(offered)))
    return result


def captionless(fixture):
    update = photo(fixture)
    check('text' not in update['message'] and 'caption' not in update['message'])
    counts = fixture.taken(update)
    counts['download_calls'] = len(fixture.fake.called('getFile'))
    check(counts['download_calls'] > 0)
    return counts


def voice(fixture):
    # A real, deterministic Ogg/Opus input, produced locally; the configured command STT is the fake.
    data = subprocess.check_output(['/usr/bin/ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=0.2', '-c:a', 'libopus', '-f', 'ogg', 'pipe:1'],
        stderr=subprocess.DEVNULL, timeout=15)
    check(data.startswith(b'OggS'))
    fixture.fake.add_file('voice-fixture', 'voice/fixture.ogg', data)
    update = fixture.fake.attachment(OWNER, 'voice', {'file_id': 'voice-fixture', 'file_unique_id': 'u-voice',
                                                    'duration': 1, 'mime_type': 'audio/ogg', 'file_size': len(data)})
    counts = fixture.taken(update)
    counts['stt_calls'] = (fixture.root / 'stt-invoked').stat().st_size
    check(counts['stt_calls'] >= 1)
    return counts


def document(fixture):
    native = fixture.standin.dm_document(OWNER, 'fixture.txt', b'Synthetic document input.', 'text/plain')
    descriptor = native['message']['document']
    file_id = descriptor['file_id']
    fixture.fake.add_file(file_id, fixture.standin.file_paths[file_id], fixture.standin.files[file_id])
    update = fixture.fake.push('message', native['message'])
    counts = fixture.taken(update)
    counts['download_calls'] = len(fixture.fake.called('getFile'))
    check(counts['download_calls'] >= 1)
    return counts


def location(fixture):
    update = fixture.fake.attachment(OWNER, 'location', {'latitude': 0.0, 'longitude': 0.0})
    return fixture.taken(update)


def busy(fixture, cancellation=None):
    fixture.block_model()
    first = fixture.text()
    fixture.wait(lambda: fixture.provider_entered.is_set() and fixture.runtime().get('busy') is True)
    waiting = [fixture.text() for _ in range(3)]
    fixture.wait(lambda: all((fixture.pending(u) or {}).get('state') == 'kept' for u in waiting))
    check(all(fixture.count(u) == 0 for u in waiting))
    if cancellation:
        control = fixture.command(cancellation)
        fixture.wait(lambda: all((fixture.ingress(u).get('delivery') or {}).get('state') == 'cancelled' for u in waiting))
        fixture.wait(lambda: fixture.acknowledged(control))
        check(all(fixture.pending(u) is None and fixture.count(u) == 0 for u in waiting))
        fixture.release_model()
        fixture.wait(lambda: fixture.runtime().get('busy') is False)
        fixture.taken(fixture.text())
        return {'confirmed': 2, 'cancelled': len(waiting), 'waiting_distinct_uids': 0, 'later_confirmed': 1}
    fixture.release_model()
    fixture.taken(first)
    for update in waiting:
        fixture.taken(update)
        check(fixture.count(update) == 1)
    return {'confirmed': 4, 'busy_arrivals': 3, 'distinct_uids': sum(fixture.count(u) for u in waiting)}


def planned_restart(fixture):
    # Hold a later arrival in CE while a real native turn is busy; never spool it into Hermes.
    fixture.block_model()
    first = fixture.text()
    fixture.wait(lambda: fixture.provider_entered.is_set())
    waiting = fixture.text()
    fixture.wait(lambda: (fixture.pending(waiting) or {}).get('state') == 'kept')
    fixture.control('custody.cutover', action='hold')
    fixture.release_model()
    fixture.taken(first)
    fixture.stop(planned=True)
    check(fixture.spool_count() == 0)
    fixture.relay.stop()
    fixture.new_relay()
    check(fixture.control('custody.status')['custody']['held'] is True)
    fixture.start()
    fixture.control('custody.cutover', action='release')
    counts = fixture.taken(waiting)
    counts.update(spool_files=fixture.spool_count(), confirmed=2)
    check(counts['spool_files'] == 0)
    return counts


def lose_then_reoffer(fixture, *, planned=False):
    # CE actually exposes the offer over HTTP. Only the external transport drops it.
    original = fixture.text()
    fixture.gate.block_mid = mid(original)
    fixture.wait(lambda: fixture.gate.dropped > 0 and (fixture.pending(original) or {}).get('state') == 'offered')
    pending = fixture.pending(original)
    baseline, first_served = pending['baseline'], pending['served_id']
    check(baseline == 0 and fixture.count(original) == 0)
    fixture.stop(planned=planned)
    fixture.gate.block_mid = None
    fixture.start()
    fixture.taken(original)
    entry = fixture.ingress(original)
    check(entry['update_id'] == original['update_id'] and entry['message_id'] == mid(original))
    check(entry['delivery']['served_id'] > first_served >= 900_000_000_000)
    check(entry['delivery']['reoffered'] is True and fixture.count(original) >= 1)
    offers = fixture.served(original)
    return original, {'confirmed': 1, 'baseline': baseline, 'distinct_uids': fixture.count(original),
                      'transport_drops': fixture.gate.dropped,
                      'reoffers': sum(row['reoffered'] is True for row in offers.values()),
                      'original_identity_preserved': 1, 'served_numbers_increased': 1}


def killed(fixture):
    # Keep the actual provider unfinished and withhold only CE's confirmation
    # response. The native gateway receives the offer and writes its own row.
    fixture.block_model()
    fixture.confirmation_held.set()
    calls_before = len(fixture.model.main_requests())
    original = fixture.text()
    observed, unknown_reads = {}, 0
    def snapshot(*, initial=False):
        nonlocal unknown_reads
        count = fixture.observed_count(original)
        if count is None:
            unknown_reads += 1
            offers = fixture.served(original)
            check(len(offers) == 1 and not any(row['reoffered'] for row in offers.values()))
            check(len(fixture.model.main_requests()) == calls_before + 1)
            with fixture.gate.lock:
                check(sum(ident == mid(original) for _, ident in fixture.gate.delivered) == 1)
            delivery = fixture.ingress(original, persisted=True)['delivery']['state']
            if fixture.confirmation_held.is_set():
                pending = fixture.pending(original)
                check(isinstance(pending, dict) and pending['state'] == 'offered' and delivery == 'offered')
            else:
                check(fixture.pending(original) is None and delivery == 'confirmed')
            return False
        if initial and count != 1:
            return False
        rows = fixture.rows(original)
        if initial:
            check(rows >= count)
        else:
            check(count == before_count and rows == before_rows)
        observed.update(count=count, rows=rows)
        return True
    def handed():
        offers = fixture.served(original)
        return len(offers) == 1 and all('handed_at' in row and row.get('write_pending', False) is False
                                      for row in offers.values())
    fixture.wait(lambda: fixture.provider_entered.is_set() and fixture.provider_waiting.is_set()
                 and fixture.runtime().get('busy') is True and snapshot(initial=True) and handed()
                 and fixture.confirmation_withheld > 0)
    pending = fixture.pending(original)
    check(isinstance(pending, dict) and pending['state'] == 'offered' and pending['baseline'] == 0)
    offers = fixture.served(original)
    check(len(offers) == 1 and not any(row['reoffered'] for row in offers.values()))
    with fixture.gate.lock:
        delivered = sum(ident == mid(original) for _, ident in fixture.gate.delivered)
    check(delivered == 1 and fixture.gate.dropped == 0)
    before_count, before_rows = observed['count'], observed['rows']
    calls_at_kill = len(fixture.model.main_requests())
    check(before_count == 1 and before_rows >= before_count and calls_at_kill == calls_before + 1)
    check(fixture.provider_waiting.is_set() and not fixture.provider_release.is_set()
          and fixture.runtime().get('busy') is True)
    fixture.stop()
    check(fixture.proc.returncode == -signal.SIGKILL)
    check(fixture.pending(original)['state'] == 'offered')
    check(fixture.ingress(original, persisted=True)['delivery']['state'] == 'offered')
    fixture.release_model()
    # Reuse the existing startup readiness deadline for a stable, actual R3
    # snapshot. A concurrent native write is unknown, never a zero or failure.
    fixture.start(ready=snapshot)
    # The old offer must still be durable on the new idle gateway. Do not call
    # taken(): the killed turn intentionally never sends its final reply.
    check(fixture.pending(original)['state'] == 'offered')
    check(observed['count'] == before_count and observed['rows'] == before_rows)
    fixture.confirmation_held.clear()
    fixture.wait(lambda: fixture.ingress(original)['delivery']['state'] == 'confirmed')
    check(fixture.pending(original) is None)
    barrier = fixture.command('/status')
    # Offset acknowledgement does not fence native SQLite metadata writes.
    # Retry only unknown reads inside this same existing barrier deadline.
    fixture.wait(lambda: fixture.acknowledged(barrier) and snapshot())
    check(fixture.runtime().get('busy') is False)
    check(fixture.ingress(original, persisted=True)['delivery']['state'] == 'confirmed')
    after_count, after_rows = observed['count'], observed['rows']
    calls_after = len(fixture.model.main_requests())
    check(after_count == before_count and after_rows == before_rows and calls_after == calls_at_kill)
    check(fixture.served(original) == offers)
    with fixture.gate.lock:
        delivered_after = sum(ident == mid(original) for _, ident in fixture.gate.delivered)
    check(delivered_after == delivered)
    check(fixture.spool_count() == 0)
    return {'confirmed': 1, 'durable_confirmed': 1, 'baseline': pending['baseline'], 'distinct_uids': after_count,
            'native_rows_before_kill': before_rows, 'native_rows_after_restart': after_rows,
            'provider_calls_before_kill': calls_at_kill - calls_before,
            'additional_native_turns': calls_after - calls_at_kill,
            'additional_native_uids': after_count - before_count, 'additional_offers': len(fixture.served(original)) - len(offers),
            'additional_wire_offers': delivered_after - delivered,
            'confirmation_responses_withheld': fixture.confirmation_withheld,
            'transport_drops': fixture.gate.dropped, 'spool_files': 0,
            'snapshot_unknown_reads': unknown_reads, 'handed_before_kill': 1,
            **{'observation_unknown_' + kind: number for kind, number in fixture.observation_unknowns.items()}}


def duplicate(fixture):
    original, counts = lose_then_reoffer(fixture)
    before = fixture.count(original)
    fixture.fake.redeliver(original)
    fixture.pulse()
    fixture.gate.replay_mid = mid(original)
    # Round-trip a later control to prove the native adapter has advanced beyond the replay.
    barrier = fixture.command('/status')
    fixture.wait(lambda: fixture.acknowledged(barrier))
    check(fixture.gate.wire_replays == 1)
    check(fixture.count(original) == before and fixture.pending(original) is None)
    return dict(counts, telegram_redeliveries=1, duplicate_wire_offers=fixture.gate.wire_replays,
                additional_native_uids=fixture.count(original) - before)


def compression_precondition(history, observed=None):
    """Pinned here2/lean plain-text window; a conservative bound, never native execution proof."""
    check([role for role, _, _ in history] == ['user', 'assistant'] * (COMPRESSION_SEED_EXCHANGES + 1))
    users = [index for index, row in enumerate(history) if row[0] == 'user']
    head = history[:users[-2]]
    check(len(head) == 8 and len(head) > 3 + 3 + 1)
    middle = head[3:-3]
    check([row[0] for row in middle] == ['assistant', 'user'])
    before = sum(min(content, api) if api else content for _, content, api in middle)
    # The pinned prefix is 1,970 UTF-8 bytes. Reserve 4 KiB for that prefix, the
    # fixed fake summary, quote/merge delimiters and plain-text metadata; user text stays verbatim.
    after = sum(max(content, api) for role, content, api in middle if role == 'user') + 4096
    metrics = {'compression_head_rows': len(head), 'compression_middle_before_min_bytes': before,
               'compression_middle_after_upper_bytes': after}
    if observed is not None:
        observed.update(metrics)
    check(before > after)
    return metrics


def compression(fixture):
    # With the protected tail, six exchanges leave eight rows after /compress
    # keeps two exchanges; the pinned compressor needs more than seven rows.
    observed = fixture.compression_counts = {'compression_seeds_completed': 0}
    had_reply = hasattr(fixture, 'compression_history_reply')
    previous_reply = getattr(fixture, 'compression_history_reply', None)
    fixture.compression_history_reply = ('CE220FIXTURE Synthetic assistant history. ' * 256)[:COMPRESSION_ASSISTANT_BYTES]
    try:
        for _ in range(COMPRESSION_SEED_EXCHANGES):
            fixture.taken(fixture.text('Synthetic compression seed. ' * 80))
            observed['compression_seeds_completed'] += 1
    finally:
        if had_reply:
            fixture.compression_history_reply = previous_reply
        else:
            del fixture.compression_history_reply
    original = fixture.text('Synthetic protected tail. ' * 80)
    fixture.taken(original)
    observed['compression_original_taken'] = 1
    before_rows = fixture.rows(original)
    before_count = fixture.count(original)
    observed['compression_original_rows_before'] = before_rows
    fixture.gate.block_mid = mid(original)
    edited = fixture.fake.edit(original, text='Synthetic edited compression tail.')
    fixture.wait(lambda: fixture.gate.dropped > 0 and (fixture.pending(edited) or {}).get('state') == 'offered')
    observed['compression_edit_offered'] = 1
    check(fixture.pending(edited)['baseline'] == before_count)
    with contextlib.closing(sqlite3.connect(fixture.confirmation_profile().joinpath('state.db').as_uri()
                                           + '?mode=ro&readonly_shm=1', uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('BEGIN')
        history = db.execute("SELECT m.role,length(CAST(m.content AS BLOB)),"
            "coalesce(length(CAST(m.api_content AS BLOB)),0) FROM messages m "
            "JOIN sessions s ON s.id=m.session_id WHERE m.active=1 "
            "AND m.role IN ('user','assistant','tool') AND s.source='telegram' AND s.chat_id=? AND s.user_id=? "
            "ORDER BY m.id", (str(OWNER), str(OWNER))).fetchall()
    observed['compression_native_history_rows'] = len(history)
    compression_precondition(history, observed)
    aux_before = len(fixture.model.aux_requests())
    observed['compression_aux_before'] = observed['compression_aux_after'] = aux_before
    compress = fixture.command('/compress here 2')
    observed['compression_control_created'] = 1
    fixture.wait(lambda: fixture.acknowledged(compress))
    observed['compression_control_acknowledged'] = 1
    def copied():
        observed['compression_aux_after'] = len(fixture.model.aux_requests())
        if observed['compression_aux_after'] <= aux_before:
            return False
        observed['compression_original_rows_after'] = fixture.rows(original)
        return observed['compression_original_rows_after'] > before_rows
    fixture.wait(copied)
    observed['compression_copy_observed'] = 1
    check(fixture.count(edited) == before_count)
    check(fixture.pending(edited)['baseline'] == before_count)
    check(fixture.ingress(edited)['delivery']['state'] != 'confirmed')
    after_rows = fixture.rows(original)
    observed['compression_stop_entered'] = 1
    fixture.stop(planned=True)
    fixture.gate.block_mid = None
    observed['compression_restart_entered'] = 1
    fixture.start()
    counts = fixture.taken(edited, before_count)
    counts.update(native_rows_before=before_rows, native_rows_after_compression=after_rows,
                  distinct_after_compression=before_count, compression_calls=len(fixture.model.aux_requests()) - aux_before)
    counts.update(observed)
    return counts


@contextlib.contextmanager
def recording_admin(fixture):
    """Actual CE source verification and stores; substitute CE host bindings only."""
    import ce_admin
    import ce_admin_store as store_module
    import ce_admin_capabilities as capabilities
    import ce_telegram_results as results_mod
    policy = fixture.root / 'synthetic-policy.json'
    policy.write_text(json.dumps({'schema_version': 1, 'owner': {'login': ce_admin.c.OWNER, 'github_id': 1},
                                 'edge': None}))
    store = store_module.Store(fixture.root / 'admin', fixture.root / 'anchor/instance')
    store.init()
    store.update_state(lambda state: state.update(setup={'release': 'synthetic'}, mode='normal'))
    launches = []
    def runner(argv, timeout=60):
        # This supported CE launcher seam recognizes only this private store's exact front argv.
        check(any(argv == ce_admin.front_argv(row['id'], capabilities.get('work.handover'))
                  for row in store.list() if row['capability'] == 'work.handover'))
        launches.append(1)
        return 0, '', ''
    with patch.object(ce_admin, 'POLICY', policy), patch.object(ce_admin, 'owner_telegram_id', return_value=str(OWNER)):
        admin = ce_admin.Admin(store, registered=['synthetic'], relay=fixture.relay.control_request,
                               runner=runner)
        admin.fixture_launches = launches
        records = results_mod.ResultStore(store.root / 'telegram-results')
        yield admin, records, results_mod, capabilities


def handed_source(admin, capabilities, update_id=None):
    return admin.verify_source({'kind': 'telegram', **({'update_id': update_id} if update_id is not None else {})},
        {'kind': 'hermes-gateway', 'peer': 'hermes', 'unit': 'ce-hermes.service', 'scope': None},
        capabilities.get('work.handover'))


def handover(fixture):
    original, counts = lose_then_reoffer(fixture)
    served = fixture.ingress(original)['delivery']['served_id']
    with recording_admin(fixture) as (admin, records, results_mod, capabilities):
        source = handed_source(admin, capabilities, served)
        check(source['update_id'] == original['update_id'] and source['reoffered'] is True)
        op_id = seed_operation(admin, served)
        counts.update(operation_replay(admin, source, records, op_id))
        counts.update(canonical_source_checks=1)
    return counts


def seed_operation(admin, served):
    request = {'v': 3, 'capability': 'work.handover', 'client_ref': 'synthetic-reused-ref',
               'source': {'kind': 'telegram', 'update_id': served}, 'args': {'summary': 'Synthetic request.'}}
    who = {'kind': 'hermes-gateway', 'peer': 'hermes', 'unit': 'ce-hermes.service', 'scope': None}
    # Keep actual request validation, source verification, plan and unique operation insertion.
    # Only CE's executor launch is intercepted; no native/third-party function is replaced.
    with patch.object(admin, '_start', side_effect=lambda op, cap, **kw: {'op': admin.view(op)}):
        reply = admin.request(request, who)
    op_id = reply['op']['id']
    check(admin.store.read(op_id)['state'] == 'planned')
    admin.store.update(op_id, lambda row: row.update(state='starting'))
    admin.store.update(op_id, lambda row: row.update(state='running'))
    return op_id


def operation_replay(admin, source, records, op_id):
    """Exercise actual admission before any executor/card/native effect can be reached."""
    import ce_telegram_results as results_mod
    request = {'v': 3, 'capability': 'work.handover', 'client_ref': 'synthetic-reused-ref',
               'source': {'kind': 'telegram', 'update_id': source['served_id']},
               'args': {'summary': 'Synthetic changed admission request.', 'project': 'synthetic', 'task': 'changed'}}
    who = {'kind': 'hermes-gateway', 'peer': 'hermes', 'unit': 'ce-hermes.service', 'scope': None}
    original_op = admin.store.read(op_id)
    for reference, summary in (('synthetic-reused-ref', 'Synthetic replay one.'),
                               ('synthetic-reused-ref', 'Synthetic replay two.'),
                               ('synthetic-reused-ref', 'Synthetic replay one.'),
                               ('synthetic-new-ref', 'Synthetic replay three.')):
        request['client_ref'], request['args']['summary'] = reference, summary
        result = admin.request(request, who)
        if result.get('run') == 'front-detached':
            result = results_mod._front_work(result['op'], request['args'], who, admin=admin)
        check(result.get('duplicate') is True)
        check(admin.store.read(op_id) == original_op)
    operations = admin.store.list()
    check(len(operations) == 4)
    check(all(row['source']['update_id'] == source['update_id'] for row in operations))
    return {'admission_duplicates': 4, 'admitted_operations': len(operations),
            'derived_reoffer_refs': sum(row['client_ref'].startswith('reoffer:') for row in operations),
            'synthetic_front_launches': len(admin.fixture_launches)}


def implicit_source(fixture):
    fixture.block_model()
    handed = fixture.text()
    fixture.wait(lambda: fixture.provider_entered.is_set())
    newer = fixture.text()
    fixture.wait(lambda: (fixture.pending(newer) or {}).get('state') == 'kept')
    with recording_admin(fixture) as (admin, _, _, capabilities):
        source = handed_source(admin, capabilities)
        check(source['update_id'] == handed['update_id'] and source['message_id'] == mid(handed))
        check(source['update_id'] != newer['update_id'] and fixture.count(newer) == 0)
    fixture.release_model()
    fixture.taken(handed)
    fixture.taken(newer)
    return {'confirmed': 2, 'implicit_bound_handed': 1, 'newer_held_during_binding': 1}


def legacy_upgrade(fixture):
    fixture.stop(planned=True)
    fixture.relay.stop()
    fixture.new_relay(legacy=True)
    fixture.start(fixture.legacy)
    fixture.block_model()
    active = fixture.text()
    fixture.wait(lambda: fixture.provider_entered.is_set())
    ordinary = fixture.text()
    fixture.wait(lambda: fixture.acknowledged(ordinary))
    check(fixture.count(ordinary) == 0 and fixture.runtime()['busy'] is True)
    # An old edit can have a matching id from the original while still being unprovable itself.
    old_edit = fixture.fake.edit(active, text='Synthetic legacy edit.')
    fixture.wait(lambda: fixture.acknowledged(old_edit))
    fixture.relay.busy_mode = 'ask'  # supported old preference, ordinary input above already entered native queue
    ask = fixture.text()
    fixture.wait(lambda: (fixture.pending(ask) or {}).get('state') == 'held')
    fixture.relay.stop()
    fixture.new_relay()
    report_start = len(fixture.fake.called('sendMessage'))
    fixture.control('custody.cutover', action='hold')
    fixture.pulse()
    check((fixture.pending(ask) or {}).get('custody_v') == 1)
    status = fixture.control('custody.status')
    missing = [row for row in status['legacy'] if row['message_id'] == mid(ordinary) and row.get('native_count') == 0]
    edits = [row for row in status['legacy'] if row['kind'] == 'edit']
    proved = [row for row in status['legacy'] if row['kind'] == 'plain' and (row.get('native_count') or 0) >= 1]
    check(missing and edits and proved)
    check(status['custody']['held'] is True)
    metadata = json.loads((fixture.state / 'pending.json').read_text())['_meta']
    check(all(str(row['update_id']) in metadata['legacy_noted'] for row in [*missing, *edits]))
    from fake_telegram import render

    sends = fixture.fake.called('sendMessage')[report_start:]
    for row in [*missing, *edits]:
        notice = (f"OS cannot confirm legacy Telegram message {row['message_id']} (update {row['update_id']}); "
                  "Hermes activation is held for the owner to resolve.")
        reports = [call for call in sends
                   if (call.fields.get('reply_parameters') or {}).get('message_id') == row['message_id']
                   and notice in render(call.fields['text'], call.fields.get('parse_mode'))[0].splitlines()]
        check(len(reports) == 1 and 'protect_content' not in reports[0].fields)
    # A root hold fences every HTTP exposure, including controls. Release only to deliver the synthetic stop.
    fixture.control('custody.cutover', action='release')
    # Native /stop cancels the old gateway's in-memory queue and the migrated durable ask input.
    stop = fixture.command('/stop')
    fixture.wait(lambda: fixture.acknowledged(stop))
    fixture.wait(lambda: (fixture.ingress(ask).get('delivery') or {}).get('state') == 'cancelled')
    cancelled_legacy = [*missing, *edits]
    check(all((fixture.relay._ingress[row['update_id']].get('delivery') or {}).get('state') == 'cancelled'
              for row in cancelled_legacy))
    fixture.release_model()
    fixture.wait(lambda: fixture.runtime().get('busy') is False)
    check(fixture.count(ordinary) == 0 and fixture.pending(ask) is None)
    fixture.control('custody.cutover', action='hold')
    final_status = fixture.control('custody.status')
    check(final_status['custody']['held'] is True)
    check(not any(row['update_id'] in {item['update_id'] for item in cancelled_legacy}
                  for row in final_status['legacy']))
    fixture.stop(planned=True)
    check(fixture.spool_count() == 0)
    return {'confirmed': 1, 'cancelled': 1 + len(cancelled_legacy),
            'held_reported_before_cancel': len(cancelled_legacy),
            'old_plain_proved': len(proved), 'old_missing_held': len(missing), 'old_edit_held': len(edits),
            'legacy_ask_migrated': 1, 'owner_reports': len(reports), 'spool_files': 0}


def check_registry(release):
    """Inspect the actual sealed native registry as data, without importing native runtime code."""
    import ce_telegram_relay as relay
    raw = (release / 'src/hermes_cli/commands.py').read_bytes()
    check(hashlib.sha256(raw).hexdigest() == 'ea8a8ff56486c7a6006d592c3c1f12a36f8d42a2fc9d418ade6a9bd6a495c475')
    tree = ast.parse(raw)
    registry = next(node.value for node in tree.body if isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name) and node.target.id == 'COMMAND_REGISTRY')
    check(isinstance(registry, ast.List))
    names = []
    for call in registry.elts:
        check(isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'CommandDef')
        names.append(ast.literal_eval(call.args[0]))
        names.extend(next((ast.literal_eval(k.value) for k in call.keywords if k.arg == 'aliases'), ()))
    producing = {'queue', 'q', 'steer', 's', 'goal', 'learn', 'plan', 'init', 'moa'}
    check(relay.TURN_COMMANDS == producing - {'q', 's'} and producing <= set(names))
    for name in names:
        check(relay.custody_kind({'message': {'text': '/' + name + ' fixture task'}})
              == ('plain' if name in producing else 'control'))
        check(relay.custody_kind({'message': {'text': '/' + name}}) == 'control')
    return len(names) * 2


def scenario_plan():
    return [
        (('text',), basic),
        (('queue-text',), lambda f: basic(f, command=True)),
        (('text-edit',), text_edit),
        (('media-edit-no-turn',), media_edit),
        (('album-photo-1', 'album-photo-2', 'album-photo-3'), album),
        (('captionless-photo',), captionless),
        (('voice',), voice),
        (('document',), document),
        (('location',), location),
        (('busy-arrivals',), busy),
        (('stop-waiting',), lambda f: busy(f, cancellation='/stop')),
        (('new-waiting',), lambda f: busy(f, cancellation='/new')),
        (('planned-restart',), planned_restart),
        (('killed-inflight',), killed),
        (('compression-edit',), compression),
        (('duplicate-offer',), duplicate),
        (('reoffered-handover',), handover),
        (('implicit-source-held-newer',), implicit_source),
        (('old-relay-queued-and-ask',), legacy_upgrade),
    ]


def result_row(name, counts, elapsed):
    check(isinstance(counts, dict) and counts)
    check(all(type(value) is int and value >= 0 for value in counts.values()))
    check(any(counts.get(k, 0) > 0 for k in ('confirmed', 'cancelled', 'held_reported')))
    end = 'held-reported' if counts.get('held_reported') else 'cancelled' if counts.get('cancelled') else 'confirmed'
    return {'scenario': name, 'verdict': 'PASS', 'end_state': end,
            'counts': counts, 'elapsed_s': round(elapsed, 3)}


def run(repo, release, legacy, scratch, scenarios):
    plan = scenario_plan()
    check(tuple(name for names, _ in plan for name in names) == tuple(scenarios))
    results = []
    for number, (names, exercise) in enumerate(plan):
        began = time.monotonic()
        fixture = NativeFixture(repo, release, legacy, scratch / ('case-' + str(number)))
        try:
            with fixture:
                counts = exercise(fixture)
                counters = counts if isinstance(counts, list) else [counts]
                check(len(counters) == len(names))
                for value in counters:
                    value.update(getattr(fixture, 'compression_counts', {}))
                    value.update(native_starts=fixture.native_starts, native_code_checks=fixture.native_code_checks,
                                 confirmation_reads=fixture.reads, registry_checks=fixture.registry_checks)
                elapsed = time.monotonic() - began
                rows = [result_row(name, value, elapsed) for name, value in zip(names, counters)]
        except Exception as error:
            # Exception strings may include native transcripts/HTTP headers; emit only this fixed verdict.
            blocked = isinstance(error, (ImportError, FileNotFoundError, NotImplementedError, TypeError, KeyError,
                                         AttributeError))
            rows = [{'scenario': name, 'verdict': 'BLOCKED' if blocked else 'FAIL',
                     'elapsed_s': round(time.monotonic() - began, 3), 'counts': {'confirmation_reads': fixture.reads,
                     'native_starts': fixture.native_starts, 'native_code_checks': fixture.native_code_checks,
                     **getattr(fixture, 'compression_counts', {}),
                     **{'observation_unknown_' + kind: number for kind, number
                        in getattr(fixture, 'observation_unknowns', {}).items()}}}
                    for name in names]
        results.extend(rows)
    check(len(results) == len(scenarios))
    return results


def self_check(scenarios):
    """Pure helper checks: no native imports, sockets, profiles, providers or service queries."""
    repo = Path(__file__).resolve().parents[1]
    fake = load_file('fake_telegram', repo / 'tests/fake_telegram.py')
    f = object.__new__(fake.FakeTelegram)
    f.cond, f.clock = threading.Condition(), fake.Clock()
    f.next_message, f.next_update, f.queue, f._replays = 100, 5000, [], set()
    f.files = {}
    f.webhook, f.poll_gen = '', 0
    original = f.message(OWNER, 'Synthetic helper input.')
    edit = f.edit(original, text='Synthetic helper edit.')
    check(mid(edit) == mid(original) and message_date(edit) == message_date(original))
    check(edit['update_id'] > original['update_id'])
    attachment = f.attachment(OWNER, 'location', {'latitude': 0, 'longitude': 0})
    check('text' not in attachment['message'] and 'caption' not in attachment['message'])
    f.redeliver(original)
    check(f.queue[-1][1] == original)
    _, replay = f._m_getUpdates({'offset': f.next_update + 1})
    check(replay['result'] == [original])
    _, settled = f._m_getUpdates({'offset': f.next_update + 1})
    check(settled['result'] == [])
    env = native_env(Path('/synthetic/home'))
    check(env['HERMES_HOME'] == '/synthetic/home/.hermes' and 'SSH_AUTH_SOCK' not in env)
    check(env['TELEGRAM_BOT_TOKEN'] == CLIENT_TOKEN and 'OPENAI_API_KEY' not in env)
    check(tuple(name for names, _ in scenario_plan() for name in names) == tuple(scenarios))
    check(len(set(scenarios)) == len(scenarios) == 21)
    # here2 withholds two user/assistant exchanges from the compressor; the
    # pinned structural minimum is protected head(3) + tail(3) + boundary(1).
    check(2 * (COMPRESSION_SEED_EXCHANGES + 1 - 2) > 3 + 3 + 1)
    compression_precondition([row for _ in range(COMPRESSION_SEED_EXCHANGES + 1)
                             for row in (('user', 2240, 0), ('assistant', COMPRESSION_ASSISTANT_BYTES, 0))])
    row = result_row('synthetic-helper', {'confirmed': 1, 'distinct_uids': 1}, 0)
    check(row['verdict'] == 'PASS' and row['end_state'] == 'confirmed')


def stt_command(root, input_path):
    """Configured native command STT fake, only for this unit's generated audio."""
    root, input_path = Path(root), Path(input_path)
    check(root.is_absolute() and root.parent == Path('/run/ce220-synthetic'))
    check(input_path.is_absolute() and input_path.is_relative_to(root / 'home/.hermes'))
    check(root.resolve(strict=True) == root and input_path.resolve(strict=True) == input_path)
    check(input_path.is_file() and input_path.stat().st_uid == os.getuid())
    with input_path.open('rb') as stream:
        check(stream.read(4) == b'OggS')
    fd = os.open(root / 'stt-invoked', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(b'1')
    # This stdout is consumed as the fake STT provider result, never emitted in the evidence report.
    print('Synthetic voice acceptance input.')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Configured synthetic local command STT provider.')
    parser.add_argument('--stt-root', required=True)
    parser.add_argument('--stt-input', required=True)
    args = parser.parse_args()
    try:
        stt_command(args.stt_root, args.stt_input)
    except Exception:
        sys.exit(1)
