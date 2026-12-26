"""Owner-authorized Orca windows (#224).

Mocked: a fake systemd and a fake Orca stand in for this machine's; records go to a temporary admin
store. Covers every covered stop path, every non-window case, the write-once records, an unreadable
final live read and the authorization check. Each test reads the recorded parts back (WindowCase.reading).
"""
import support
import concurrent.futures
import contextlib
import copy
import fcntl
import io
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

import ce_admin_exec as ex
import ce_admin_store as st
import ce_decisions as d
import ce_machine_update as mu
import ce_manage
import ce_orca as orca
import ce_orca_maintenance as om
import ce_orca_update as u
import ce_orca_window as w
import test_orca_maintenance as maintenance
import ce_orca_resume as resume_module
SEALED = w.sealed
CAPTURE = resume_module.capture
RESTORE = resume_module.restore
HOLD_OWED = resume_module.hold_owed

COORDINATOR = 'term_11111111-1111-4111-8111-111111111111'
WORKER = 'term_22222222-2222-4222-8222-222222222222'
LATER = 'term_33333333-3333-4333-8333-333333333333'


def runtime(n):
    return '00000000-0000-4000-8000-%012d' % n


class Systemd:
    """orca-serve as systemd reports it: one invocation at a time, each with its own main process and child.
    `survive` keeps the old child alive across the next stop or restart."""
    CG = '/ce-test.slice/orca-serve-fixture.service'      # a cgroup no real machine has

    def __init__(self, active=True):
        self.n, self.active, self.survive, self.leftover, self.hide_cgroup = 1, active, False, {}, False
        self.procs = self.spawn() if active else {}

    def spawn(self):
        # start times in clock ticks: each invocation's processes start after every earlier one's
        return {str(4000 + self.n): 1000 * self.n, str(6000 + self.n): 1000 * self.n + 1}

    def facts(self):
        if not self.active:
            return {'ActiveState': 'inactive', 'InvocationID': '', 'MainPID': '0',
                    'ControlGroup': self.CG if self.leftover and not self.hide_cgroup else ''}
        return {'ActiveState': 'active', 'InvocationID': 'inv%d' % self.n, 'MainPID': str(4000 + self.n),
                'ControlGroup': self.CG}

    def end(self):
        if self.survive:
            child = str(6000 + self.n)
            self.leftover[child] = self.procs[child]
        self.procs = {}

    def stop(self):
        if self.active:
            self.end()
        self.active = False

    def start(self):
        if not self.active:
            self.n, self.active = self.n + 1, True
            self.procs = self.spawn()

    def restart(self):
        self.end()
        self.n, self.active = self.n + 1, True
        self.procs = self.spawn()

    def revive(self, n):
        """The same invocation again (a fixture for one runtime recorded twice)."""
        self.n, self.active = n, True
        self.procs = self.spawn()

    def processes(self, control_group):
        return {**self.procs, **self.leftover} if control_group else {}

    def start_of(self, pid):
        return {**self.procs, **self.leftover}.get(str(pid))

    def live(self, props):
        return bool(props.get('ControlGroup')) and bool(self.processes(props['ControlGroup']))


class Orca:
    """orca-ide's raw JSON envelopes, _meta included; each invocation has its own runtime id."""

    def __init__(self, systemd):
        self.systemd = systemd
        self.terminals = [{'handle': h, 'incarnationId': 'inc-' + h[-4:], 'connected': c, 'orphaned': o}
                          for h, c, o in ((COORDINATOR, True, False), (WORKER, True, False),
                                          ('term_gone', False, False), ('term_orphan', True, True))]
        self.fail = set()
        self.result = {}
        self.calls = []

    def runtime(self):
        return runtime(self.systemd.n)

    def __call__(self, *words):
        self.calls.append(words)
        if not self.systemd.active or words[0] in self.fail:
            return {'ok': False, 'error': {'code': 'orca_unavailable', 'message': 'no answer'}}
        meta = {'runtimeId': self.runtime()}
        if words[:2] == ('terminal', 'list'):
            result = {'terminals': copy.deepcopy(self.terminals), 'truncated': False,
                      'totalCount': len(self.terminals), 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            result.update(self.result)
            return {'ok': True, 'result': result, '_meta': meta}
        if words[:1] == ('status',):
            return {'ok': True, 'result': {'runtime': {'runtimeId': self.runtime()}}, '_meta': meta}
        raise AssertionError('unexpected Orca read: ' + ' '.join(words))


class WindowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.store = st.Store(self.base / 'admin', self.base / 'anchor/instance')
        self.store.init()
        self.root = w.folder(self.store)
        self.systemd = Systemd()
        self.native = Orca(self.systemd)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        # Resume has its own disposable-file/native adapter suite. Window
        # contract tests exercise the call boundary without touching live state.
        self.resume_capture = self.stack.enter_context(patch('ce_orca_resume.capture'))
        self.resume_restore = self.stack.enter_context(patch('ce_orca_resume.restore'))
        self.stack.enter_context(patch('ce_orca_resume.hold_owed'))
        self.stack.enter_context(patch('ce_admin_fam_pod.Native.pod_objectives', return_value=[]))
        self.stack.enter_context(patch.object(w, 'sealed', return_value=True))
        for name, value in (('ROOT', self.root), ('_service', self.systemd.facts), ('_orca', self.native),
                            ('_default_store', lambda: self.store), ('_owner_shell', lambda: True),
                            ('_boot_id', lambda: 'boot-1'), ('_COMMAND', []), ('_RUN', []),
                            ('_processes', self.systemd.processes), ('_start', self.systemd.start_of)):
            self.stack.enter_context(patch.object(w, name, value))
        self.stack.enter_context(patch.object(u, '_live_processes', side_effect=self.systemd.live))
        self.stack.enter_context(patch.object(ce_manage, 'AUTO', set()))
        self.stack.enter_context(patch.object(orca, 'latest_ready', side_effect=lambda: {'runtimeId': self.native.runtime()}))
        self.stack.enter_context(patch.object(orca, 'status', return_value={
            'inspected': True, 'errors': [], 'limitations': []}))
        self.out = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.admin = types.SimpleNamespace(store=self.store, ready=lambda: True, state=self.store.state, wall=time.time)

    # ---------- reading back ----------

    def parts(self):
        return sorted(p.name.split('.', 2)[2] for p in self.root.iterdir()
                      if len(p.name.split('.')) == 4) if self.root.exists() else []

    def events(self):
        return w._events(self.root)

    def only(self):
        events = self.events()
        self.assertEqual(len(events), 1, events)
        return events[0]

    def reading(self, old, coordinator):
        """(the one complete, still authorized window of `old` that ended `coordinator`, None), or (None, why not).

        The recorded parts under that runtime's key, read with the module's own reader and authorization check."""
        events = [e for e in self.events() if pathlib.Path(e['path']).name.split('.')[0] == w._key(old)
                  and (e['bad'] or e['intent'].get('old_runtime') == old)]
        if not events:
            return None, 'window_not_found'
        done = [e for e in events if not e['bad'] and e['stopped'] is not None]
        if any(e['bad'] for e in events) or len(done) > 1:
            return None, 'window_ambiguous'
        event = done[0] if done else max(events, key=lambda e: e['intent'].get('captured_at') or '')
        condition = w._authority(event['intent'], self.admin, self.admin.state())
        if condition:
            return None, condition
        if event['stopped'] is None:
            return None, 'window_not_session_ending'
        handles = event['intent'].get('live_handles')
        if not isinstance(handles, list) or coordinator not in handles:
            return None, 'loss_unverified'
        return event, None

    def verified(self, old, current=None, coordinator=COORDINATOR):
        event, why = self.reading(old, coordinator)
        self.assertIsNone(why)
        intent = event['intent']
        return {'window': {'operation': intent['operation'], 'effect': intent['effect'], 'kind': intent['kind'],
                           'stopped_at': event['stopped']['stopped_at'], 'old_runtime': old,
                           'after_runtime': (event['after'] or {}).get('after_runtime')},
                'single_use': intent['operation'] + ':' + intent['effect'],
                'decided_at': intent['authorization']['decided_at'], 'authorization': intent['authorization']}

    def denied(self, old, condition, current=None, coordinator=COORDINATOR):
        self.assertEqual(self.reading(old, coordinator)[1], condition)

    # ---------- driving the owner-typed host commands ----------

    @contextlib.contextmanager
    def host(self, pending=None):
        phrases = []

        def confirm(_message, phrase='APPLY'):
            phrases.append(phrase)

        def capture(argv, timeout=20, **_):
            if argv[:2] == ['systemctl', 'is-active']:
                return (0, 'active') if self.systemd.active else (3, 'inactive')
            raise AssertionError('unexpected capture: ' + ' '.join(argv))

        def run(argv, **_):
            if argv == ['systemctl', 'stop', 'orca-serve.service']:
                self.systemd.stop()
            elif argv[:2] == ['systemctl', 'daemon-reload']:
                pass
            else:
                raise AssertionError('unexpected run: ' + ' '.join(argv))

        with patch.object(orca, 'require_host'), patch.object(orca, 'owner_admin'), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'lifecycle_guard'), patch.object(orca, 'confirm', side_effect=confirm), \
                patch.object(orca, 'capture', side_effect=capture), patch.object(orca, 'run', side_effect=run), \
                patch.object(orca, 'pending', return_value=pending), patch.object(orca, 'atomic'), \
                patch.object(orca, 'activate_now', side_effect=self.activate) as activate:
            yield types.SimpleNamespace(phrases=phrases, activate=activate)

    def activate(self, action, window=None):
        """activate_now's window contract (its own test runs the real function): stopped after the
        systemctl call, after once the new invocation is ready."""
        def runner(argv, **kwargs):
            getattr(self.systemd, argv[1])()
        effect = w.unit('start' if action == 'start' else 'restart', runner=runner, window=window)
        window = effect['window']
        ready = {'runtimeId': self.native.runtime(), 'advertisedEndpoint': 'ws://fixture',
                 'pairing': {'scope': 'mobile', 'available': True, 'url': 'fixture'}}
        w.after(window, ready['runtimeId'])
        w.settle_start(ready['runtimeId'])
        return ready


class StatusPruneTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        import sqlite3
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = pathlib.Path(temp.name)
        self.status = self.base / 'last-status.db'
        self.profile = self.base / 'profile-state.db'
        self.profile.with_suffix('.db.authority').write_bytes(b'sqlite\n')
        self.copy = self.base / 'last-status-before.db'
        self.tabs = [runtime(i + 1) for i in range(60)]
        with contextlib.closing(sqlite3.connect(self.status)) as db, db:
            db.executescript('''
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE rows (key TEXT PRIMARY KEY, seq INTEGER NOT NULL, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '202');
            ''')
            for i, tab in enumerate(self.tabs):
                path = self.base / 'worktrees/demo' / ('a' if i % 2 else 'b')
                db.execute('INSERT INTO rows VALUES (?, ?, ?)', ('entry\x00' + tab, i,
                    json.dumps({'tabId': tab, 'worktreeId': runtime(70) + '::' + str(path)})))
        with contextlib.closing(sqlite3.connect(self.profile)) as db, db:
            db.executescript('''
                PRAGMA user_version = 3;
                CREATE TABLE profile_state_documents (domain TEXT PRIMARY KEY, payload TEXT,
                    domain_version INTEGER, revision INTEGER, content_hash TEXT);
                CREATE TABLE profile_state_document_parts_meta (domain TEXT PRIMARY KEY,
                    domain_version INTEGER, legacy_revision INTEGER, content_hash TEXT);
                CREATE TABLE profile_state_document_parts (domain TEXT, part_key TEXT, ordinal INTEGER,
                    payload TEXT, content_hash TEXT);
            ''')
            documents = {'workspaceSession': {'tabsByWorktree': {'worktree': [{'id': t}
                         for t in self.tabs[:10]]}, 'terminalLayoutsByTabId': {}},
                         'workspaceSessionsByHostId': {'local': {'tabsByWorktree': {
                             'worktree': [{'id': t} for t in self.tabs[10:17]]},
                             'terminalLayoutsByTabId': {}}}}
            for domain, doc in documents.items():
                payload = json.dumps(doc, separators=(',', ':'))
                db.execute('INSERT INTO profile_state_documents VALUES (?, ?, 1, 1, ?)',
                           (domain, payload, hashlib.sha256(payload.encode()).hexdigest()))

    def count(self, path):
        import sqlite3
        with contextlib.closing(sqlite3.connect(path)) as db:
            return db.execute('SELECT count(*) FROM rows').fetchone()[0]

    def prune(self, authority=lambda: True):
        from ce_orca_status_prune import prune_database
        with self.copy.open('wb') as backup:
            return prune_database(self.status, [self.profile], self.tabs[17:28], backup, authority,
                                  owner_home=self.base)

    def test_60_rows_remove_only_32_absent_from_saved_and_live_tabs_after_copy(self):
        def authorize():
            self.assertEqual(self.count(self.copy), 60)
            return True

        result = self.prune(authorize)
        self.assertEqual(result['removed'], 32)
        self.assertEqual(result['worktrees'], {'demo/a': 16, 'demo/b': 16})
        self.assertEqual(self.count(self.status), 28)

    def test_offline_child_matches_only_the_configured_owner_home(self):
        import sqlite3
        import ce_orca_status_prune as prune

        owner_home = self.base / 'other.owner'
        locations = (owner_home / 'worktrees/demo/other-task', owner_home / 'dev/demo',
                     self.base / 'otherXowner/worktrees/demo/unrelated')
        with contextlib.closing(sqlite3.connect(self.status)) as db, db:
            for tab, path in zip(self.tabs[28:31], locations, strict=True):
                row = {'tabId': tab, 'worktreeId': runtime(70) + '::' + str(path)}
                db.execute('UPDATE rows SET value = ? WHERE key = ?', (json.dumps(row), 'entry\x00' + tab))
        with self.copy.open('wb') as backup:
            result = subprocess.run(
                ['/usr/bin/python3', '-I', prune.__file__, str(backup.fileno()),
                 str(self.status), json.dumps(self.tabs[17:28]), str(self.profile)],
                env={'HOME': str(owner_home), 'PATH': '/usr/bin'}, pass_fds=(backup.fileno(),),
                input='commit\n', text=True, capture_output=True, check=True, timeout=10)
        copied, receipt = result.stdout.splitlines()
        self.assertEqual(copied, 'copied')
        self.assertEqual(json.loads(receipt), {'state': 'pruned', 'removed': 2,
                                              'worktrees': {'demo': 1, 'demo/other-task': 1}})
        self.assertEqual(self.count(self.copy), 60)
        self.assertEqual(self.count(self.status), 58)

    def test_authoritative_split_workspace_keeps_newly_saved_tabs(self):
        import hashlib
        import sqlite3
        parts = {'tabsByWorktree': {'worktree': [{'id': t} for t in self.tabs[:10] + self.tabs[28:29]]},
                 'terminalLayoutsByTabId': {}}
        def encoded(value):
            return json.dumps(value, separators=(',', ':'))

        def digest(raw):
            return hashlib.sha256(raw.encode()).hexdigest()

        with contextlib.closing(sqlite3.connect(self.profile)) as db, db:
            db.execute("INSERT INTO profile_state_document_parts_meta VALUES ('workspaceSession', 1, 1, ?)",
                       (digest(encoded(parts)),))
            for seq, (key, value) in enumerate([
                    (['tabsByWorktree', 'worktree'], parts['tabsByWorktree']['worktree']),
                    (['terminalLayoutsByTabId'], {})]):
                payload = encoded(value)
                db.execute("INSERT INTO profile_state_document_parts VALUES ('workspaceSession', ?, ?, ?, ?)",
                           (encoded(key), seq, payload, digest(payload)))
        self.assertEqual(self.prune()['removed'], 31)
        self.assertEqual(self.count(self.status), 29)

    def test_wal_snapshot_keeps_every_row_and_prune_preserves_commitments_and_exits(self):
        import sqlite3
        writer = sqlite3.connect(self.status)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        retained = [('commitment\x00x', 60, '{}'), ('exits\x00', 61, '[]')]
        writer.executemany('INSERT INTO rows VALUES (?, ?, ?)', retained)
        writer.commit()
        self.assertEqual(self.prune()['removed'], 32)
        self.assertEqual(self.count(self.copy), 62)
        self.assertEqual(self.count(self.status), 30)
        self.assertEqual(writer.execute('SELECT * FROM rows WHERE seq >= 60 ORDER BY seq').fetchall(), retained)

    def test_unreadable_session_unknown_version_and_late_authority_loss_refuse(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.status)) as db, db:
            db.execute("UPDATE meta SET value='203' WHERE key='schema_version'")
        with self.assertRaises(ValueError):
            self.prune()
        self.assertEqual(self.copy.stat().st_size, 0)
        with contextlib.closing(sqlite3.connect(self.status)) as db, db:
            db.execute("UPDATE meta SET value='202' WHERE key='schema_version'")
        with self.assertRaises(ValueError):
            self.prune(lambda: False)
        self.assertEqual(self.count(self.copy), 60)
        with contextlib.closing(sqlite3.connect(self.profile)) as db, db:
            db.execute("UPDATE profile_state_documents SET payload='{' WHERE domain='workspaceSession'")
        with self.assertRaises(ValueError):
            self.prune()
        self.assertEqual(self.copy.stat().st_size, 0)
        self.assertEqual(self.count(self.status), 60)

    def test_missing_sqlite_authority_leaves_status_untouched(self):
        self.profile.with_suffix('.db.authority').unlink()
        with self.assertRaisesRegex(ValueError, 'SQLite authority'):
            self.prune()
        self.assertEqual(self.count(self.status), 60)

    def test_owner_child_copies_before_commit_and_holds_or_reports_unknown_on_failures(self):
        import shutil
        from unittest.mock import Mock
        import ce_core
        import ce_orca_status_prune as prune

        config = self.base / '.config/orca'
        profiles, hooks = config / 'profiles', config / 'agent-hooks'
        profile = profiles / 'fixture'
        profile.mkdir(parents=True)
        hooks.mkdir()
        shutil.copy2(self.profile, profile / self.profile.name)
        shutil.copy2(self.profile.with_suffix('.db.authority'), profile / 'profile-state.db.authority')
        window = {'path': str(self.base / 'fixture.intent.json')}
        backup = self.base / 'fixture.intent.last-status-before.db'
        status = hooks / 'last-status.db'
        popen = subprocess.Popen

        for mode in ('cancel', 'timeout_before', 'timeout_after', 'held_schema', 'commit'):
            with self.subTest(mode=mode):
                backup.unlink(missing_ok=True)
                shutil.copy2(self.status, status)

                def owner_child(argv, **kwargs):
                    self.assertEqual((kwargs.pop('user'), kwargs.pop('group'), kwargs.pop('extra_groups')),
                                     (os.getuid(), os.getgid(), ()))
                    self.assertEqual(len(kwargs['pass_fds']), 1)
                    self.assertEqual(os.fstat(kwargs['pass_fds'][0]).st_mode & 0o777, 0o600)
                    if mode == 'timeout_before':
                        os.write(kwargs['pass_fds'][0], b'partial SQLite image')
                    child = popen(argv, **kwargs)
                    if mode == 'timeout_after':
                        child.communicate = Mock(side_effect=subprocess.TimeoutExpired(argv, 1))
                    return child

                checks = []
                def check():
                    checks.append(True)
                    if len(checks) == 2:
                        self.assertEqual(self.count(backup), 60)
                        self.assertEqual(self.count(status), 60)
                        if mode == 'cancel':
                            raise ValueError('maintenance stopped')

                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(ce_core, 'HOME', self.base))
                    stack.enter_context(patch.object(ce_core, 'uidgid', return_value=(os.getuid(), os.getgid())))
                    stack.enter_context(patch.object(orca, 'PROFILES', profiles))
                    stack.enter_context(patch.object(orca, 'profile_path', return_value=profile / 'orca-data.json'))
                    stack.enter_context(patch.object(prune.subprocess, 'Popen', side_effect=owner_child))
                    if mode == 'timeout_before':
                        stack.enter_context(patch.object(prune.select, 'select', return_value=([], [], [])))
                    if mode == 'held_schema':
                        bad = profile / 'profile-state.db.authority'
                        bad.write_bytes(b'legacy\n')
                        stack.callback(bad.write_bytes, b'sqlite\n')
                    result = prune.maintenance_prune(window, self.tabs[17:28], check)
                self.assertEqual(result['state'], {'commit': 'pruned', 'timeout_after': 'unknown'}.get(mode, 'held'))
                self.assertEqual(len(checks), 1 if mode in ('timeout_before', 'held_schema') else 2)
                self.assertEqual(self.count(status), 28 if mode == 'commit' else 60)
                if mode in ('cancel', 'timeout_after', 'commit'):
                    self.assertEqual(result['backup'], str(backup))
                if mode == 'timeout_before':
                    self.assertNotIn('backup', result)
                    self.assertEqual(result['partial_copy'], str(backup))
                if mode == 'held_schema':
                    self.assertFalse(backup.exists())


class CaptureTests(WindowCase):
    def test_updater_calls_prune_only_after_successful_stop_verification(self):
        window = {'id': 'win-stop'}
        events = []
        with patch.object(w, 'unit', return_value={'window': window}), \
             patch.object(u, 'service', return_value={'ActiveState': 'inactive', 'MainPID': '0'}), \
             patch.object(u, 'stopped', side_effect=lambda: events.append('verified')), \
             patch.object(w, 'prune_stopped_status', side_effect=lambda handle: events.append(handle)):
            u.stop()
        self.assertEqual(events, ['verified', window])

    def test_status_tab_snapshot_checks_every_terminal_in_the_final_local_inventory(self):
        for i, row in enumerate(self.native.terminals):
            row['tabId'] = runtime(30 + i)
        reply = self.native('terminal', 'list')
        self.assertEqual(w.status_tab_snapshot(reply), (self.native.runtime(), [runtime(30 + i) for i in range(4)]))
        reply['result']['terminals'][-1].pop('tabId')
        self.assertIsNone(w.status_tab_snapshot(reply))

    def test_status_prune_requires_the_first_current_governed_stop(self):
        handle = {'id': 'win-first', 'old_runtime': self.native.runtime()}
        grant = types.SimpleNamespace(status_prune=None, status_tabs=(handle['old_runtime'], [runtime(10)]),
                                      state=lambda: {'root': handle}, check=lambda **kwargs: None)
        seen = []
        def prune(window, live, check):
            check()
            seen.append((window, live))
            return {'state': 'pruned', 'removed': 1, 'worktrees': {'demo/task': 1}}

        with patch.object(w, 'lifecycle', return_value=grant), \
             patch.object(w, 'ended', return_value=True), patch.object(w, '_part') as record, \
             patch('ce_orca_status_prune.maintenance_prune', side_effect=prune):
            with self.assertRaisesRegex(ValueError, 'proved stopped'):
                w.prune_stopped_status(handle)
            self.systemd.stop()
            w.prune_stopped_status(dict(handle, id='win-other'))
            self.assertEqual(seen, [])
            w.prune_stopped_status(handle)
            w.prune_stopped_status(handle)
        self.assertEqual(seen, [(handle, [runtime(10)])])
        record.assert_called_once_with(handle, 'status-prune', grant.status_prune)

    def test_resume_manifest_write_failure_refuses_before_the_authorized_stop(self):
        self.resume_capture.side_effect = PermissionError('synthetic companion record refusal')
        with self.host(), self.assertRaisesRegex(RuntimeError, 'resume manifest'):
            orca.main(['restart', 'apply'])
        self.assertTrue(self.systemd.active)
        self.assertEqual(self.systemd.n, 1)
        self.assertEqual(self.parts(), ['intent.json'])

    def test_host_orca_stop_records_a_stop_window_and_the_next_start_its_after_runtime(self):
        with self.host() as h:
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        self.assertEqual(h.phrases, ['DRAINED'])
        self.assertEqual(self.parts(), ['intent.json', 'stopped.json'])
        event = self.only()
        intent = event['intent']
        self.assertEqual((intent['kind'], intent['effect'], intent['old_runtime']), ('stop', 'host.orca.stop', runtime(1)))
        self.assertEqual(intent['live_handles'], sorted([COORDINATOR, WORKER]))     # connected, not orphaned
        self.assertEqual({k: intent['authorization'][k] for k in ('kind', 'command', 'confirmation', 'owner_shell',
                                                                    'epoch', 'mode')},
                         {'kind': 'owner_drained', 'command': 'host orca stop apply', 'confirmation': 'typed',
                          'owner_shell': True, 'epoch': 1, 'mode': 'normal'})
        verdict = self.verified(runtime(1))
        self.assertEqual(verdict['window']['kind'], 'stop')
        self.assertIsNone(verdict['window']['after_runtime'])       # a stop that has not been started again yet
        self.assertRegex(verdict['single_use'], r'^host-[0-9a-f]{12}:host\.orca\.stop$')
        with self.host() as h:
            self.assertEqual(orca.main(['start', 'apply']), 0)
        self.assertEqual(h.phrases, [])                             # a start ends nothing: no DRAINED, no window
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.verified(runtime(1))['window']['after_runtime'], runtime(2))

    def test_restart_activate_pair_and_pair_complete_record_restart_windows(self):
        for n, action in enumerate(('restart', 'activate', 'pair', 'pair-complete')):
            with self.subTest(action=action), self.host(pending={'generation': 'g'}) as h, \
                    patch.object(pathlib.Path, 'unlink'):
                argv = [action, 'mobile', 'apply'] if action == 'pair' else [action, 'apply']
                old = self.native.runtime()
                self.assertEqual(orca.main(argv), 0)
                self.assertEqual(h.phrases, ['DRAINED'])
                verdict = self.verified(old, current=self.native.runtime())
                self.assertEqual((verdict['window']['kind'], verdict['window']['effect']),
                                 ('restart', 'host.orca.' + action))
                self.assertEqual(verdict['window']['after_runtime'], self.native.runtime())
                self.assertTrue(any(e['intent']['old_runtime'] == old for e in self.events()))
        self.assertEqual(len(self.events()), 4)

    def test_the_real_activate_now_writes_the_stopped_part_after_the_restart_and_the_after_part_when_ready(self):
        pending = self.base / 'pending.json'
        pending.write_text('{"generation": "g"}')    # a staged marker (U2: an empty object is unknown)
        calls = []

        def run(argv, **_):
            calls.append(argv)
            if argv[:2] == ['systemctl', 'restart']:
                self.assertEqual(self.parts(), ['intent.json'])     # recorded before the stop
                self.systemd.restart()
        clean = {'service': {'ActiveState': 'active'}, 'errors': [], 'inspected': True, 'detail': ''}
        with patch.object(orca, 'status', return_value=clean), patch.object(orca, 'run', side_effect=run), \
                patch.object(orca, 'lifecycle_guard'), patch.object(orca, '_guard'), \
                patch.object(orca, 'record_generation'), patch.object(orca, 'PENDING', pending):
            window = w.step(w.owner_drained('host orca restart apply'), 'restart', w.command_id(), 'host.orca.restart')
            orca.activate_now('restart', window=window)
        self.assertEqual(self.parts(), ['after.json', 'intent.json', 'stopped.json'])
        self.assertEqual(self.verified(runtime(1), runtime(2))['window']['after_runtime'], runtime(2))

    def test_a_failed_restart_command_records_the_stop_only_when_the_old_invocation_is_gone(self):
        clean = {'service': {'ActiveState': 'active'}, 'errors': [], 'inspected': True, 'detail': ''}
        for gone in (True, False):
            def run(argv, **_):
                if argv[:2] == ['systemctl', 'restart']:
                    if gone:
                        self.systemd.stop()                          # stopped, then failed to start
                    raise ValueError('restart failed')
            with self.subTest(gone=gone), patch.object(orca, 'status', return_value=clean), \
                    patch.object(orca, 'lifecycle_guard'), patch.object(orca, '_guard'), \
                    patch.object(orca, 'run', side_effect=run), \
                    patch.object(orca, 'PENDING', self.base / 'orca-pending.json'):   # nothing staged (#349)
                old = self.native.runtime()
                window = w.step(w.owner_drained('host orca restart apply'), 'restart', w.command_id(), 'host.orca.restart')
                with self.assertRaises(ValueError):
                    orca.activate_now('restart', window=window)
                if gone:
                    self.verified(old)
                    self.systemd.start()
                else:
                    self.denied(old, 'window_not_session_ending')     # an incomplete step is no window

    def update_mocks(self, stack, *, journal=None, action='update'):
        if journal is not None:
            journal = dict(journal, policy=journal.get('policy', {}))
        current = {'version': 'v1.4.220', 'runtime': {'invocation_id': 'inv1'}, 'service': 'active'}
        report = {'current': current, 'latest': {'version': 'v1.4.221'}, 'action': action}
        mocks = {}
        for name in ('owner_admin', 'governed_admin', 'policy_snapshot', 'assert_policy', 'prepare', 'profile_paths', 'backup_profiles',
                     'promote', 'save', 'record_failure', '_note_lock', 'retire_rolled_back', 'health',
                     'restore_profiles', 'validate_release', 'replace_link', 'fsync_directory', 'atomic', '_prepare_policy'):
            mocks[name] = stack.enter_context(patch.object(u, name))
        stack.enter_context(patch.object(u, 'lock', side_effect=lambda *a: contextlib.nullcontext()))
        stack.enter_context(patch.object(u, 'read_journal', return_value=journal))
        stack.enter_context(patch.object(u, 'plan', return_value=report))
        stack.enter_context(patch.object(u, 'select', return_value={'version': 'v1.4.221'}))
        stack.enter_context(patch.object(u, 'installed', return_value=current))
        stack.enter_context(patch.object(u, 'launchers', return_value=[]))
        mocks['prepare'].return_value = self.base / 'stage'
        mocks['confirm'] = stack.enter_context(patch.object(u, 'confirm'))
        stack.enter_context(patch.object(u, 'service', side_effect=self.systemd.facts))
        def command(argv, **kwargs):
            if argv[1] in ('stop', 'start', 'restart'):
                getattr(self.systemd, argv[1])()
        stack.enter_context(patch.object(u, 'checked_command', side_effect=command))

        def start(_j, _version):
            self.assertIn('stopped.json', self.parts())            # recorded right after the stop
            self.systemd.start()
            return {'server': 'PASS', 'runtime': {'invocation_id': 'inv%d' % self.systemd.n}}
        mocks['start_and_validate'] = stack.enter_context(patch.object(u, 'start_and_validate', side_effect=start))
        return mocks

    def test_owner_update_records_one_restart_window_with_the_new_runtime(self):
        with contextlib.ExitStack() as stack:
            mocks = self.update_mocks(stack)
            self.assertEqual(u.apply()['action'], 'updated')
        mocks['confirm'].assert_called_once()
        verdict = self.verified(runtime(1), runtime(2))
        self.assertEqual((verdict['window']['kind'], verdict['window']['effect'], verdict['window']['after_runtime']),
                         ('restart', 'host.orca.update', runtime(2)))
        self.assertEqual(verdict['authorization']['command'], 'host orca update apply')

    def test_a_failed_update_rolled_back_stays_one_window_of_its_own_stop(self):
        with contextlib.ExitStack() as stack:
            mocks = self.update_mocks(stack)
            mocks['start_and_validate'].side_effect = [ValueError('new release failed acceptance'),
                                                       {'server': 'PASS'}]

            def restored(*_a):
                self.systemd.start()
                return {'server': 'PASS'}
            stack.enter_context(patch.object(u, 'rollback', side_effect=lambda j, window=None: restored()))
            with self.assertRaisesRegex(ValueError, 'previous release restored'):
                u.apply()
        self.assertEqual(len(self.events()), 1)                      # the rollback is no window of its own
        self.assertEqual(self.verified(runtime(1))['window']['after_runtime'], runtime(2))

    def test_update_recover_is_a_window_only_when_it_stops_a_running_orca(self):
        journal = {'id': 'j1', 'phase': 'promoting', 'previous': 'v1.4.220', 'launchers': {}, 'profiles': []}
        for running in (True, False):
            with self.subTest(running=running), contextlib.ExitStack() as stack:
                self.systemd.active = running
                old = self.native.runtime()
                mocks = self.update_mocks(stack, journal=copy.deepcopy(journal))
                mocks['start_and_validate'].side_effect = lambda *_: self.systemd.start()
                before = len(self.events())
                u.recover()
                mocks['confirm'].assert_called_once()
                if running:
                    self.assertEqual(len(self.events()), before + 1)
                    verdict = self.verified(old)
                    self.assertEqual(verdict['window']['effect'], 'host.orca.update-recover')
                else:
                    self.assertEqual(len(self.events()), before)         # nothing ran: nothing ended

    def test_host_update_records_its_activation_restart_and_its_system_stop_under_the_run_drained(self):
        w.remember_run_drained('host update apply')                   # preflight: the owner typed DRAINED
        decided = w._RUN[0]['decided_at']
        self.stack.enter_context(patch.object(ce_manage, 'AUTO', {'DRAINED'}))     # then authorized for the run
        with patch.object(orca, 'pending', return_value={'generation': 'g'}), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'activate_now', side_effect=self.activate), \
                patch.object(u, 'apply', return_value={'version': 'v1.4.221'}) as update:
            mu._apply_orca(None, {'tools': {}}, True, lambda *a: None)
        update.assert_called_once_with('host update apply')
        verdict = self.verified(runtime(1), runtime(2))
        self.assertEqual(verdict['window']['effect'], 'host.update.orca-activate')
        self.assertEqual([verdict['authorization'][k] for k in ('confirmation', 'owner_shell', 'command')],
                         ['typed', True, 'host update apply'])
        self.assertEqual(verdict['decided_at'], decided)               # the run's decision, not the step's reading
        self.assertEqual(w.owner_drained('host orca update apply'), w._RUN[0])   # the Orca update step too

        def run(argv, **_):
            if argv == ['systemctl', 'stop', 'orca-serve.service']:
                self.systemd.stop()
        with patch.object(mu, 'run', side_effect=run), patch.object(mu, 'governed_boundary'), \
                patch.object(mu, 'approved_pacman', return_value=['pacman']), patch.object(mu, '_install_user_tools'), \
                patch.object(mu, '_apply_hermes'), patch.object(u, 'stopped'), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'activate_now', side_effect=self.activate):
            mu._apply_system(None, {}, set(), True, lambda *a: None)
        verdict = self.verified(runtime(2), runtime(3))
        self.assertEqual((verdict['window']['kind'], verdict['window']['effect'], verdict['window']['after_runtime']),
                         ('stop', 'host.update.orca-stop', runtime(3)))

    def test_an_epoch_barrier_after_the_run_drained_makes_its_later_windows_stale(self):
        w.remember_run_drained('host update apply')
        self.store.set_mode('stopped', by='test')                      # the owner stopped administration
        self.store.set_mode('normal', by='test')                       # and resumed it, before the step
        self.stack.enter_context(patch.object(ce_manage, 'AUTO', {'DRAINED'}))
        with patch.object(orca, 'pending', return_value={'generation': 'g'}), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'activate_now', side_effect=self.activate), \
                patch.object(u, 'apply', return_value={'version': 'v1.4.221'}):
            mu._apply_orca(None, {'tools': {}}, True, lambda *a: None)
        self.denied(runtime(1), 'window_authority_stale')

    def test_a_host_update_run_without_drained_records_nothing(self):
        with patch.object(orca, 'pending', return_value={'generation': 'g'}), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'activate_now', side_effect=self.activate), \
                patch.object(u, 'apply', return_value={'version': 'v1.4.221'}), \
                self.assertRaisesRegex(ValueError, 'manifest'):
            mu._apply_orca(None, {'tools': {}}, True, lambda *a: None)
        self.assertEqual(self.events(), [])


class MaintenanceDeadlineTests(WindowCase):
    def setUp(self):
        super().setUp()
        import ce_admin
        import ce_core

        # Caller binding constructs an Admin even when effect_binding is mocked.
        config = self.base / 'config.json'
        config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
        policy = self.base / 'admin.json'
        policy.write_text('{}')
        self.stack.enter_context(patch.object(ce_core, 'CONFIG', config))
        self.stack.enter_context(patch.object(ce_admin, 'POLICY', policy))

    def check_deadline(self, *, native_floor=False, disk_failure=False, before_seal=False):
        import ce_admin
        from ce_admin_fam_pod import Native

        clock = maintenance.Clock()
        instruction = maintenance.step('update', wait_minutes=1)
        plan = {'facts': instruction['facts']}
        instruction['plan_digest'] = st.digest(plan)
        op_id = instruction['op']
        self.store.create({'id': op_id, 'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': 1,
                           'args': instruction['args'], 'plan': plan, 'plan_digest': instruction['plan_digest'],
                           'source': {'kind': 'telegram', 'update_id': 7}, 'initiator': {'kind': 'hermes-gateway'}})
        census = maintenance.FakeOrca()
        census.automation('a', True)
        current = {'version': 'v1.4.220', 'runtime': {'invocation_id': 'inv1'}}
        selected = {'version': 'v1.4.221'}
        previous = {'schema_version': 1, 'id': 'a' * 32, 'previous': 'v1.4.219',
                    'selected': {'version': current['version'], 'size': 3, 'sha256': 'f' * 64}}
        latest = {'action': 'update', 'current': current, 'latest': selected}
        staged = self.base / 'staged'
        staged.mkdir()
        state, public = self.base / 'update', self.base / 'update-status.json'
        real_stat, real_lstat, real_atomic = pathlib.Path.stat, pathlib.Path.lstat, u._native_atomic

        def journal_stat(path, result):
            if path in (state, state / 'transaction.json', public):
                fields = list(result)
                fields[4] = 0
                return os.stat_result(fields)
            return result

        def write(path, payload, mode):
            if disk_failure and clock.now == 1060 and path == public and json.loads(payload)['phase'] == 'accepted':
                raise OSError('fixture could not restore the public receipt')
            return real_atomic(path, payload, mode)

        native = Native('fixture', run=lambda *_args, **_kwargs: self.fail('no native admission read fits'))
        refused = []

        def bind(*_args, **_kwargs):
            if native_floor and st.admission_deadline() is not None and clock.now > 1059:
                from ce_peer import Refusal
                try:
                    native.call(['orca-ide', 'status', '--json'])
                except Refusal as error:
                    refused.append(error.code)
                    raise

        seal_seen = []

        def capture(argv, **_kwargs):
            self.assertEqual(argv[:3], ['systemctl', 'show', 'orca-serve.service'])
            grant = self.store.read(op_id).get('orca_lifecycle')
            if before_seal:
                self.assertIsNone(grant)
                self.assertEqual(u.read_journal()['phase'], 'stopping')
                clock.now = 1060
            elif grant:
                self.assertIsNone(grant['pending'])
                self.assertFalse(grant['crossed'])
                seal_seen.append(grant['targets']['id'])
                clock.now = 1059.9995 if native_floor else 1060
            return 0, '\n'.join(f'{k}={v}' for k, v in self.systemd.facts().items())

        for fixture in (
            patch.object(ce_admin.Admin, 'effect_binding', side_effect=bind),
            patch.object(native.hb, 'observe_props', return_value={}),
            patch.object(native.hb, 'env_values', return_value={}),
            patch.object(st.time, 'monotonic', side_effect=clock),
            patch.object(ex, 'dispatch'),
            patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
            patch.object(om, '_service', side_effect=self.systemd.facts),
            patch.object(om, '_version', return_value=current['version']),
            patch.object(w, 'executor_identity', return_value={'uid': 0, 'op': op_id}),
            patch.object(pathlib.Path, 'stat', autospec=True,
                         side_effect=lambda path, **kw: journal_stat(path, real_stat(path, **kw))),
            patch.object(pathlib.Path, 'lstat', autospec=True,
                         side_effect=lambda path: journal_stat(path, real_lstat(path))),
            patch.multiple(u, STATE=state, PUBLIC_STATE=public, _native_atomic=write),
            patch.object(u, 'boot_id', return_value='boot-1'),
            patch.object(u, 'process_stamp', return_value=1),
            patch.object(u, 'lock', return_value=contextlib.nullcontext()),
            patch.object(u, 'governed_admin'),
            patch.object(u, 'select', return_value=selected),
            patch.object(u, 'plan', return_value=latest),
            patch.object(u, 'policy_snapshot', return_value={}),
            patch.object(u, 'health'),
            patch.object(u, 'profile_paths'),
            patch.object(u, 'prepare', return_value=staged),
            patch.object(u, 'installed', return_value=current),
            patch.object(u, 'assert_policy'),
            patch.object(u, '_prepare_policy'),
            patch.object(u, 'launchers', return_value={}),
            patch.object(u, 'capture', side_effect=capture),
        ):
            self.stack.enter_context(fixture)
        with patch.object(u, 'rollback') as rollback:
            u.save(previous, 'accepted')
            old_public = u.public_state()
            with self.assertRaises(ex.StepError) as failure:
                om.maintain_step(instruction, store=self.store, read=census, clock=clock, sleep=clock.sleep)
            rollback.assert_not_called()
            op = self.store.read(op_id)
            self.assertIn('progress', op, str(failure.exception))
            self.assertEqual(len(seal_seen), 0 if before_seal else 1)
            self.assertEqual(refused, ['admission_deadline'] if native_floor else [])
            self.assertEqual(op['progress']['phase'], 'restarting')
            self.assertTrue(census.automations['a']['enabled'])
            self.assertEqual(self.systemd.facts()['InvocationID'], 'inv1')
            self.assertEqual(failure.exception.definite, not disk_failure)
            if disk_failure:
                self.assertEqual(failure.exception.code, 'journal_unsettled')
                self.assertNotIn('Nothing was restarted', str(failure.exception))
                self.assertIn('journal', str(failure.exception))
                self.assertTrue(staged.exists())
                self.assertEqual(u.read_journal()['phase'], 'stopping')
                self.assertIsNone(om.readback(op))
            else:
                self.assertEqual(failure.exception.code, 'blocked')
                self.assertIn('Nothing was restarted', str(failure.exception))
                self.assertEqual(u.read_journal(), previous)
                self.assertEqual(u.public_state(), old_public)
                self.assertEqual(json.loads((state / (seal_seen[0] + '.json')).read_text())['phase'], 'not-stopped')
                self.assertFalse(staged.exists())
                self.assertEqual(om.readback(op), 'failed')

    def test_deadline_after_seal_settles_update_without_dispatch(self):
        self.check_deadline()

    def test_native_admission_floor_settles_update_as_deadline(self):
        self.check_deadline(native_floor=True)

    def test_deadline_receipt_write_failure_is_unverified(self):
        self.check_deadline(disk_failure=True)

    def test_deadline_before_seal_with_failed_settlement_has_unknown_readback(self):
        self.check_deadline(disk_failure=True, before_seal=True)

    def test_down_orca_restart_finishes_after_its_wait_time(self):
        import ce_admin

        clock = maintenance.Clock()
        instruction = maintenance.step('restart', wait_minutes=1)
        plan = {'facts': instruction['facts']}
        instruction['plan_digest'] = st.digest(plan)
        op_id = instruction['op']
        self.store.create({'id': op_id, 'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': 1,
                           'args': instruction['args'], 'plan': plan, 'plan_digest': instruction['plan_digest'],
                           'source': {'kind': 'telegram', 'update_id': 7}, 'initiator': {'kind': 'hermes-gateway'}})
        self.systemd.stop()
        commands = []

        def run(argv, **_kwargs):
            commands.append(argv)
            if argv == ['systemctl', 'restart', 'orca-serve.service']:
                self.systemd.start()
                clock.sleep(61)

        with (
            patch.object(ce_admin.Admin, 'effect_binding'),
            patch.object(ex, 'dispatch'),
            patch.object(om, '_service', side_effect=self.systemd.facts),
            patch.object(om, '_version', return_value='v1.4.220'),
            patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT'}),
            patch.object(u, 'read_journal', return_value=None),
            patch.object(w, 'executor_identity', return_value={'uid': 0, 'op': op_id}),
            patch.object(orca, 'management', return_value=contextlib.nullcontext()),
            patch.object(orca, 'lifecycle_guard'),
            patch.object(orca, 'policy_state', return_value={'state': 'CURRENT'}),
            patch.object(orca, 'pending', return_value=None),
            patch.object(orca, '_guard'),
            patch.object(orca, 'run', side_effect=run),
            patch.object(orca, 'record_generation'),
        ):
            result = om.maintain_step(instruction, store=self.store, read=maintenance.FakeOrca(),
                                      clock=clock, sleep=clock.sleep)
        self.assertEqual(commands.count(['systemctl', 'restart', 'orca-serve.service']), 1)
        self.assertEqual(self.systemd.facts()['InvocationID'], 'inv2')
        self.assertEqual(result['data']['waited_s'], 61)
        self.assertEqual(self.store.read(op_id)['progress']['phase'], 'done')


class MaintenanceTests(maintenance.Harness):
    """dev.orca.maintain: the owner admission becomes a window at the gate, immediately before the stop."""

    def setUp(self):
        super().setUp()
        WindowCase.setUp(self)
        self.orca = maintenance.FakeOrca()       # the harness's reader; WindowCase's fake Orca is self.native
        # This backend calls gate() and changes its synthetic service directly;
        # it never enters the fixed-unit dispatch/cross port. Isolate that
        # absent backend contract, retaining all admission/window assertions.
        # Real grants and compensation use LifecycleGrantTests and I9 below.
        self.stack.enter_context(patch.object(w, 'LifecycleGrant', return_value=types.SimpleNamespace(
            crossed=False, seal=lambda handle: None, state=lambda: None, close=lambda: None)))
        self.store.create({'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': 1,
                           'args': {'action': 'restart'}, 'plan': {'facts': {'action': 'restart'}},
                           'source': {'kind': 'telegram', 'update_id': 7}, 'initiator': {'kind': 'hermes-gateway'}})
        self.stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                          'terminals_after': 2, 'invocation_changed': True}))
        # WindowCase stands in for the resume companion (capture/restore), so no manifest exists here; its
        # readback stands in the same way (RecoveryVerdictTests covers _recovery itself).
        self.stack.enter_context(patch.object(om, '_recovery', side_effect=lambda window: 'known' if window else None))
        pod_editor = maintenance.Issue1170PodDrainHoldTests._pod_editor(self.clock)[0]
        self.stack.enter_context(patch.object(om, 'pod_models', side_effect=pod_editor))

    parts = WindowCase.parts
    events = WindowCase.events
    reading = WindowCase.reading
    verified = WindowCase.verified
    denied = WindowCase.denied

    def action(self, action):
        self.store.update('op-aaaaaaaaaaaa', lambda o: o.update(args={'action': action}, plan={'facts': {'action': action}}))

    def effect(self, gate):
        gate()
        self.systemd.restart()
        return {'action': 'restart', 'version': 'v1.4.221', 'before': 'inv1'}

    def test_a_restart_records_the_operation_admission_as_its_window(self):
        with patch.object(om, 'restart', side_effect=self.effect):
            self.run_step('restart')
        verdict = self.verified(runtime(1), runtime(2))
        self.assertEqual(verdict['single_use'], 'op-aaaaaaaaaaaa:orca:restart')
        self.assertEqual((verdict['window']['kind'], verdict['window']['after_runtime']), ('restart', runtime(2)))
        self.assertEqual([verdict['authorization'][k] for k in ('kind', 'op', 'capability', 'action', 'source')],
                         ['owner_admission', 'op-aaaaaaaaaaaa', 'dev.orca.maintain', 'restart', 'telegram'])
        self.assertEqual(verdict['decided_at'], w.utc(d.instant(self.store.read('op-aaaaaaaaaaaa')['created_at'])))

    def test_an_update_that_restarted_orca_records_its_window(self):
        self.action('update')
        with patch.object(om, 'update', side_effect=lambda target, gate: self.effect(gate)):
            self.run_step('update')
        self.assertEqual(self.verified(runtime(1))['single_use'], 'op-aaaaaaaaaaaa:orca:update')

    def _update_with_prune(self, receipt):
        self.action('update')
        native = self.orca
        native.terminal(COORDINATOR)
        tab = runtime(30)

        def read(*words):
            reply = native(*words)
            if words[:2] == ('terminal', 'list'):
                reply['_meta'] = {'runtimeId': self.native.runtime()}
                reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
                reply['result']['terminals'][0].update(tabId=tab, incarnationId='inc-fixture', orphaned=False)
            return reply

        attempted = []
        outcome = {'action': 'update', 'before': 'inv1', 'previous': 'v1.4.261',
                   'version': 'v1.4.262', 'runtime_id': runtime(2), 'target': 'latest'}

        def update(target, gate):
            nonlocal tab
            attempted.append(target)
            if len(attempted) == 1:
                native.busy.add(COORDINATOR)
                tab = runtime(31)
                try:
                    gate()
                finally:
                    native.busy.clear()
            tab = runtime(32)
            gate()
            tab = runtime(33)
            gate.check()  # The fixed unit rechecks after the window capture, just before stopping.
            self.assertEqual(getattr(gate.lifecycle, 'status_tabs', None), (runtime(1), [runtime(33)]))
            gate.lifecycle.status_prune = receipt
            self.systemd.restart()
            return dict(outcome)

        self.orca = read
        with patch.object(om, 'update', side_effect=update):
            result = self.run_step('update')
        self.assertEqual(len(attempted), 2)
        return result, outcome

    def test_governed_update_uses_the_final_tab_list_after_busy_retry_and_reports_prune(self):
        receipt = {'state': 'pruned', 'removed': 32, 'worktrees': {'demo/task': 32}}
        result, outcome = self._update_with_prune(receipt)
        self.assertEqual(result['data']['outcome'], dict(outcome, status_prune=receipt))
        self.assertIn('removed 32 stale sidebar status rows', result['verdict'])

    def test_governed_update_preserves_its_outcome_without_a_typed_prune_receipt(self):
        result, outcome = self._update_with_prune('unreadable receipt')
        self.assertEqual(result['data']['outcome'], outcome)

    def test_drain_current_update_busy_gate_and_recovery_record_no_window(self):
        self.orca.terminal('t1')
        self.action('drain')
        self.run_step('drain')                                       # a drain or hold ends no session
        self.action('update')
        with patch.object(om, 'already', return_value='v1.4.221'):
            self.run_step('update')                                  # an update that found Orca current
        self.assertEqual(self.events(), [])
        self.action('update')
        recovered = []

        def recover(gate):
            gate()                                                   # the automatic recovery passes the same gate
            recovered.append(len(self.events()))
            self.systemd.restart()
            return {'action': 'recovered', 'version': 'v1.4.220', 'before': 'inv1'}
        flags = iter([True, True])                                   # skip the current check, then recover
        with patch.object(om, 'interrupted', side_effect=lambda: next(flags, False)), \
                patch.object(om, 'recover', side_effect=recover), \
                patch.object(om, 'update', side_effect=lambda target, gate: self.effect(gate)):
            self.run_step('update')
        self.assertEqual(recovered, [1])                             # recovery is covered by this current admission
        self.assertEqual(sorted(e['intent']['effect'] for e in self.events()), ['orca:recover', 'orca:update'])
        self.denied(runtime(1), 'window_not_session_ending')         # this synthetic recovery omits its stopped callback
        self.verified(runtime(2))                                    # the update's own stop

    def test_a_refusal_between_gate_and_stop_leaves_an_incomplete_step_that_never_verifies(self):
        self.action('update')

        def refused(target, gate):
            gate()
            raise ex.StepError('update_failed', 'Installed/runtime state changed during staging.', definite=True)
        with patch.object(om, 'update', side_effect=refused), self.assertRaises(ex.StepError):
            self.run_step('update')
        self.assertEqual(self.parts(), ['intent.json'])
        self.denied(runtime(1), 'window_not_session_ending')

    def test_a_cancelled_operation_no_longer_stands_behind_its_window(self):
        with patch.object(om, 'restart', side_effect=self.effect):
            self.run_step('restart')
        self.verified(runtime(1))
        self.store.update('op-aaaaaaaaaaaa', lambda o: o.update(state='cancel-requested'))
        self.denied(runtime(1), 'window_authority_stale')
        self.store.update('op-aaaaaaaaaaaa', lambda o: o.update(state='completed-after-cancel'))
        self.denied(runtime(1), 'window_authority_stale')


class RecordTests(WindowCase):
    def stop(self, **kw):
        auth = w.owner_drained('host orca stop apply')
        window = w.step(auth, 'stop', w.command_id(), 'host.orca.stop', **kw)
        self.systemd.stop()
        w.stopped(window)
        return window

    def _real_resume_storage(self):
        """Allow real ce_orca_resume capture/save/load/restore in the temp store as non-root."""
        real_fstat = os.fstat

        def temp_dir(root, *, owner=0):
            return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)

        def temp_fstat(fd):
            info = real_fstat(fd)
            root = resume_module.root_folder()
            if info.st_uid == os.geteuid() and root.exists():
                inodes = {p.lstat().st_ino for p in root.iterdir()}
                if info.st_ino in inodes:
                    row = list(info)
                    row[4] = 0
                    return os.stat_result(row)
            return info

        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(resume_module, 'capture', CAPTURE))
        stack.enter_context(patch.object(resume_module, 'restore', RESTORE))
        stack.enter_context(patch.object(resume_module, 'hold_owed', HOLD_OWED))
        stack.enter_context(patch.object(w, 'sealed', SEALED))
        stack.enter_context(patch.object(resume_module, '_directory', side_effect=temp_dir))
        stack.enter_context(patch.object(resume_module.os, 'fstat', side_effect=temp_fstat))
        return stack

    def test_host_update_batch_requires_final_readiness_before_lead_recovery(self):
        with (patch.object(u, 'read_journal', return_value={'phase': 'accepted'}),
              patch.object(orca, 'status', return_value={'inspected': True, 'errors': ['unhealthy']}) as status):
            with resume_module.batch(host_operation=w.command_id()):
                window = self.stop()
                self.systemd.start()
                self.assertTrue(w.after(window, self.native.runtime()))
            status.assert_called_once_with(allow_pending=False)
            resume_module.hold_owed.assert_called_once_with('final_runtime_unverified')
            self.assertIsNone(self.only()['after'])

    def test_host_update_batch_holds_after_failed_rollback_or_inactive_runtime(self):
        for failure in ('rollback-failed', 'inactive', 'changed-invocation', 'window-write'):
            with self.subTest(failure=failure):
                if not self.systemd.active:
                    self.systemd.start()
                before = self.systemd.facts()
                state = ('up', before)
                final = ('up', dict(before, InvocationID='changed')) if failure == 'changed-invocation' else state
                if failure == 'inactive':
                    state = final = ('down', {})
                with (patch.object(u, 'read_journal', return_value={
                          'phase': failure if failure == 'rollback-failed' else 'accepted'}),
                      patch.object(w, 'service_state', side_effect=[state, final]),
                      patch.object(w, 'after', return_value=False) as close):
                    resume_module.hold_owed.reset_mock()
                    with resume_module.batch(host_operation=w.command_id()):
                        resume_module.defer({'id': 'win-000000000001'}, runtime(2))
                    self.assertEqual(close.call_count, int(failure == 'window-write'))
                    resume_module.hold_owed.assert_called_once_with('final_runtime_unverified')

    def test_resume_owed_settles_real_capture_and_restore_manual_holds(self):
        with self._real_resume_storage():
            window = self.stop()
            before = resume_module.load(window['id'])
            self.assertIsNone(before['ready'])
            self.assertTrue(resume_module.owed(before))
            self.assertTrue(resume_module.has_owed())
            self.assertEqual([item['reason'] for item in before['entries']], ['manual_resume', 'manual_resume'])
            pending_left = resume_module.settlement()[0]
            self.assertTrue(any('readiness_pending' in title for title, _ in pending_left))
            self.assertFalse(any('roles agent' in cmd for _, cmd in pending_left))

            self.assertTrue(w.after(window, runtime(5)))
            after = resume_module.load(window['id'])
            self.assertEqual(after['ready'], runtime(5))
            self.assertEqual([(item['handle'], item['state'], item['reason']) for item in after['entries']],
                             [(COORDINATOR, 'held', 'manual_resume'), (WORKER, 'held', 'manual_resume')])
            self.assertFalse(resume_module.owed(after))
            self.assertFalse(resume_module.has_owed())
            self.assertEqual(resume_module.settlement()[0], [])
            self.assertEqual(len(resume_module.settlement()[1]), 2)

            with self.host(), patch.object(orca, 'latest_ready', side_effect=orca.NoReadiness('not ready')) as ready, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            ready.assert_not_called()
            text = out.getvalue()
            self.assertIn('2 captured entries remain held for manual recovery', text)
            self.assertIn(COORDINATOR, text)
            self.assertIn(window['id'] + '.json', text)
            self.assertIn('docs/agents/ROLES.md#orca-restart-and-reboot-recovery', text)
            self.assertIn('sudo omctl tasks roles director bring-back apply --json', text)
            self.assertIn('sudo omctl tasks roles lead PROJECT bring-back apply --json', text)
            self.assertNotIn('omctl tasks roles agent', text)
            self.assertNotIn('resume-owed apply again', text)

    def test_retire_resume_keeps_receipt_skips_old_stop_and_leaves_other_manifest(self):
        actor = {'kind': 'owner', 'user': 'fixture'}
        with self._real_resume_storage(), self.host(), \
                patch.object(resume_module, '_retirement_operator', return_value=actor), \
                patch.object(u, 'LOCK', str(self.base / 'orca-management.lock')), \
                patch.object(u, 'incomplete', return_value=False):
            old, old_path, _ = self._window_at(time.time() - 20, closed=False, remove_manifest=False)
            self.native.terminals = [{'handle': LATER, 'incarnationId': 'inc-later', 'connected': True}]
            other, other_path, _ = self._window_at(time.time() - 10, remove_manifest=False)
            original = old_path.read_bytes()
            other_before = other_path.read_bytes()
            command = ['retire-resume', old['id']]
            self.assertEqual(orca.main(command), 0)
            self.assertEqual(old_path.read_bytes(), original)
            self.assertEqual(orca.main(command + ['apply']), 0)
            retired = old_path.read_bytes()
            receipt = resume_module.load(old['id'])['retirement']
            self.assertEqual(receipt['manifest'], old['id'])
            self.assertEqual(receipt['handles'], [COORDINATOR, WORKER])
            self.assertEqual(receipt['operator'], actor)
            self.assertIsNotNone(w._instant(receipt['at']))
            self.assertEqual(receipt['runtime'], self.native.runtime())
            with patch.object(w, '_orca', side_effect=AssertionError('retirement already recorded')):
                self.assertEqual(orca.main(command + ['apply']), 0)
            with patch.object(orca, 'latest_ready', side_effect=AssertionError('readiness unnecessary')), \
                    patch.object(resume_module, 'resume_boot_owed', return_value={}):
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            self.assertFalse(w.settle_start(self.native.runtime()))
            self.assertIsNone(next(e['after'] for e in self.events() if e['intent']['id'] == old['id']))
            self.assertEqual(old_path.read_bytes(), retired)
            self.assertEqual(other_path.read_bytes(), other_before)
            self.assertEqual(resume_module.settlement()[0], [])
            self.assertEqual(resume_module.settlement()[1], [(f'{LATER} (manual_resume)', str(other_path))])
            self.assertEqual(other['id'], resume_module.load(other['id'])['id'])

    def test_retire_resume_refuses_connected_partial_and_busy(self):
        with self._real_resume_storage(), self.host(), \
                patch.object(resume_module, '_retirement_operator', return_value={'kind': 'owner'}), \
                patch.object(u, 'LOCK', str(self.base / 'orca-management.lock')), \
                patch.object(u, 'incomplete', return_value=False):
            window, path, _ = self._window_at(time.time() - 10, remove_manifest=False)
            before = path.read_bytes()
            command = ['retire-resume', window['id'], 'apply']
            self.native.terminals[0]['orphaned'] = True
            with self.assertRaisesRegex(resume_module.Hold, 'retirement_handle_connected'):
                orca.main(command)
            self.native.terminals = []
            self.native.result['truncated'] = True
            with self.assertRaisesRegex(resume_module.Hold, 'retirement_snapshot_incomplete'):
                orca.main(command)
            self.native.result.clear()
            with open(path.parent / 'recovery.lock', 'a') as writing:
                fcntl.flock(writing, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(resume_module.Hold, 'retirement_manifest_write_in_progress'):
                    orca.main(command)
            self.assertEqual(path.read_bytes(), before)

    def test_retire_resume_reads_connected_handles_after_the_invocation_check(self):
        with self._real_resume_storage(), self.host(), \
                patch.object(resume_module, '_retirement_operator', return_value={'kind': 'owner'}), \
                patch.object(u, 'LOCK', str(self.base / 'orca-management.lock')), \
                patch.object(u, 'incomplete', return_value=False):
            window, path, _ = self._window_at(time.time() - 10, remove_manifest=False)
            before = path.read_bytes()
            terminal = self.native.terminals[0]
            self.native.terminals = []
            facts = self.systemd.facts()

            def service_facts():
                if service.call_count == 2:
                    self.native.terminals = [terminal]
                return facts

            with patch.object(w, '_service', side_effect=service_facts) as service:
                with self.assertRaisesRegex(resume_module.Hold, 'retirement_handle_connected'):
                    orca.main(['retire-resume', window['id'], 'apply'])
                self.assertEqual(service.call_count, 2)
            self.assertEqual(path.read_bytes(), before)

    def test_retire_resume_owner_admission_checks_the_ssh_login(self):
        import ce_admin

        proc = self.base / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/loginuid').write_text('1000')
        (proc / 'self/cgroup').write_text('0::/user.slice/session-42.scope\n')
        owner_principal = ce_admin.owner_principal
        login = types.SimpleNamespace(returncode=0, stdout='Service=sshd\nRemote=yes\nState=active\nUser=1000\n')

        def principal():
            with patch.object(os, 'geteuid', return_value=0), patch.object(os, 'isatty', return_value=True), \
                    patch.object(os, 'ttyname', return_value='/dev/pts/42'), \
                    patch.dict(os.environ, {'SUDO_UID': '1000'}), patch.object(ce_admin.c, 'uidgid', return_value=(1000, 1000)):
                return owner_principal(proc=proc, run=lambda *_args, **_kwargs: login)

        with patch('ce_context.inspect', return_value={'euid': 0, 'no_new_privileges': 0, 'mode': 'ROOT ADMIN SESSION'}), \
                patch.object(ce_admin, 'owner_principal', side_effect=principal):
            self.assertEqual(resume_module._retirement_operator()['session'], '42')
            login.stdout = login.stdout.replace('State=active', 'State=closing')
            with self.assertRaises(ce_admin.Refusal):
                resume_module._retirement_operator()

    def test_retire_resume_admits_fresh_director_and_lead_via_live_provider(self):
        import ce_admin_callers
        import ce_context
        import ce_roles_thin as roles

        records = roles.RoleRecords(self.store)
        route = {'agent': 'claude', 'model': 'claude-opus-4-6', 'effort': 'medium'}
        session = 'aaaaaaaa-0000-4000-8000-000000000001'
        process = {'pid': 1234, 'start_ticks': '500'}
        for role in ('director', 'lead'):
            with self.subTest(role=role):
                place = roles.placement(role, 'os')
                row = roles._role_launch_record('start', None, place, route, session, 'a' * 32)
                row.update(run=f'run_{role}', terminal=WORKER)
                saved = records.change(role, place['project'], lambda _old: row, create=row)
                self.assertIsNone(saved['provider_process'])
                ctx = {'euid': 0, 'no_new_privileges': 0, 'mode': ce_context.ORCA_OWNER}
                with patch.object(ce_context, 'inspect', return_value=ctx), \
                        patch.object(roles, 'RoleRecords', return_value=records), \
                        patch.object(ce_admin_callers, '_standing_caller_observation',
                                     return_value={'process': process}), \
                        patch.object(roles, 'descendant', side_effect=[role == 'director', True]) as ancestry:
                    operator = resume_module._retirement_operator()
                    self.assertEqual((operator['kind'], operator['run'], operator['process']),
                                     (role, f'run_{role}', process))
                    ancestry.side_effect = None
                    ancestry.return_value = False
                    with self.assertRaisesRegex(resume_module.Hold, 'retirement_requires_owner_director_or_lead'):
                        resume_module._retirement_operator()

    def test_retire_resume_preserves_concurrent_readiness_write(self):
        with self._real_resume_storage(), self.host(), \
                patch.object(resume_module, '_retirement_operator', return_value={'kind': 'owner'}), \
                patch.object(u, 'LOCK', str(self.base / 'orca-management.lock')), \
                patch.object(u, 'incomplete', return_value=False):
            old, _, _ = self._window_at(time.time() - 20, closed=False, remove_manifest=False)
            other, _, _ = self._window_at(time.time() - 10, closed=False, remove_manifest=False)
            self.native.terminals = []
            self.assertIsNone(resume_module.load(other['id'])['ready'])
            snapshot_entered = threading.Event()
            release_snapshot = threading.Event()
            writer_entered = threading.Event()
            flock = fcntl.flock

            def read(*words):
                if words[:2] == ('terminal', 'list'):
                    snapshot_entered.set()
                    self.assertTrue(release_snapshot.wait(5))
                return self.native(*words)

            def observe_lock(fd, mode):
                if threading.current_thread().name.startswith('retirement-readiness'):
                    self.assertEqual(mode, fcntl.LOCK_EX)
                    # Prove the writer has reached the contended lock while retirement is paused.
                    with self.assertRaises(BlockingIOError):
                        flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    writer_entered.set()
                return flock(fd, mode)

            with patch.object(w, '_orca', side_effect=read), patch.object(fcntl, 'flock', side_effect=observe_lock), \
                    concurrent.futures.ThreadPoolExecutor(max_workers=1) as retirement_pool, \
                    concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='retirement-readiness') as writer_pool:
                retirement = retirement_pool.submit(orca.main, ['retire-resume', old['id'], 'apply'])
                try:
                    self.assertTrue(snapshot_entered.wait(5))
                    readiness = writer_pool.submit(resume_module.restore_owed, other, self.native.runtime())
                    self.assertTrue(writer_entered.wait(5))
                    self.assertFalse(readiness.done())
                    self.assertIsNone(resume_module.load(other['id'])['ready'])
                finally:
                    release_snapshot.set()
                self.assertEqual(retirement.result(timeout=5), 0)
                self.assertEqual(readiness.result(timeout=5)['id'], other['id'])
            self.assertIn('retirement', resume_module.load(old['id']))
            self.assertEqual(resume_module.load(other['id'])['ready'], self.native.runtime())

    def test_retire_resume_retries_directory_sync_after_receipt_replace(self):
        with self._real_resume_storage(), self.host(), \
                patch.object(resume_module, '_retirement_operator', return_value={'kind': 'owner'}), \
                patch.object(u, 'LOCK', str(self.base / 'orca-management.lock')), \
                patch.object(u, 'incomplete', return_value=False):
            window, path, _ = self._window_at(time.time() - 10, remove_manifest=False)
            self.native.terminals = []
            command = ['retire-resume', window['id'], 'apply']
            fsync = os.fsync

            def fail_directory(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError('fixture directory fsync failure')
                fsync(fd)

            with patch.object(os, 'fsync', side_effect=fail_directory):
                with self.assertRaisesRegex(OSError, 'fixture directory fsync failure'):
                    orca.main(command)
            published = path.read_bytes()
            self.assertIn('retirement', resume_module.load(window['id']))
            parent = path.parent.stat()

            def sync_parent(fd):
                actual = os.fstat(fd)
                self.assertTrue(stat.S_ISDIR(actual.st_mode))
                self.assertEqual((actual.st_dev, actual.st_ino), (parent.st_dev, parent.st_ino))
                fsync(fd)

            with patch.object(os, 'fsync', side_effect=sync_parent) as sync, \
                    patch.object(w, '_orca', side_effect=AssertionError('retry must reuse the saved receipt')):
                self.assertEqual(orca.main(command), 0)
                sync.assert_called_once()
            self.assertEqual(path.read_bytes(), published)

    def test_resume_owed_settles_stop_only_hold_and_exits_zero_for_manual_holds(self):
        with self._real_resume_storage():
            window = self.stop()
            resume_module.hold_owed('owner_stopped')
            stopped = resume_module.load(window['id'])
            self.assertIsNone(stopped['ready'])
            self.assertTrue(stopped['recovery_owed'])
            self.assertTrue(resume_module.owed(stopped))
            self.assertEqual([item['reason'] for item in stopped['entries']], ['manual_resume', 'manual_resume'])

            self.systemd.start()
            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            settled = resume_module.load(window['id'])
            self.assertEqual(settled['ready'], self.native.runtime())
            self.assertNotIn('recovery_owed', settled)
            self.assertFalse(resume_module.owed(settled))
            self.assertIn('remain held for manual recovery', out.getvalue())
            self.assertNotIn('omctl tasks roles agent', out.getvalue())

    def test_resume_owed_distinguishes_mixed_pending_and_manual_holds_and_preserves_errors(self):
        with self._real_resume_storage():
            window = self.stop()
            self.assertTrue(w.after(window, runtime(5)))
            manifest = resume_module.load(window['id'])
            pending_director = copy.deepcopy(manifest['entries'][0])
            pending_director.update(id='pendingdirector000000001', handle='term_director', title='Director',
                                    kind='director', state='pending', reason='awaiting_resume')
            pending_agent = copy.deepcopy(manifest['entries'][1])
            pending_agent.update(id='pendingagent000000000002', handle='term_generic', title='Generic',
                                 kind='agent', state='held', reason='activation_unverified')
            manifest['entries'].extend([pending_director, pending_agent])
            manifest['seal'] = st.digest([resume_module._entry_binding(row) for row in manifest['entries']])
            resume_module.save(manifest)

            self.assertTrue(resume_module.owed(resume_module.load(window['id'])))
            left = resume_module.settlement()[0]
            self.assertEqual(len(left), 2)
            self.assertTrue(any('Director (awaiting_resume)' == title
                                and cmd == 'sudo omctl tasks roles director bring-back apply --json'
                                for title, cmd in left))
            self.assertTrue(any('Generic (activation_unverified)' == title
                                and window['id'] + '.json' in cmd
                                for title, cmd in left))
            self.assertFalse(any('manual_resume' in title for title, _ in left))
            self.assertFalse(any('roles agent' in cmd for _, cmd in left))

            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 1)
            text = out.getvalue()
            self.assertIn('NOT RESUMED: 2 role sessions are not settled:', text)
            self.assertIn('MANUAL RECOVERY: 2 captured entries remain held for manual recovery (not owed):', text)
            self.assertNotIn('omctl tasks roles agent', text)

            # Capture error on an otherwise manual-only ready manifest still fails.
            manifest['entries'] = manifest['entries'][:2]
            manifest['capture_error'] = 'capture_unverified'
            manifest['seal'] = st.digest([resume_module._entry_binding(row) for row in manifest['entries']])
            resume_module.save(manifest)
            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 1)
            self.assertIn('capture_error: capture_unverified', out.getvalue())

            # A tampered seal raises Hold, and unreadable JSON raises ValueError, never succeeding silently.
            tampered = dict(manifest, seal='0' * 64)
            resume_module.save(tampered)
            with self.host(), self.assertRaises(resume_module.Hold):
                orca.main(['resume-owed', 'apply'])
            (resume_module.root_folder() / (window['id'] + '.json')).write_text('{bad json')
            with self.host(), self.assertRaises(ValueError):
                orca.main(['resume-owed', 'apply'])

    def test_resume_owed_requires_matching_sealed_companion_for_completed_window(self):
        with self._real_resume_storage():
            window = self.stop()
            self.assertTrue(w.after(window, runtime(5)))
            self.assertTrue(w.sealed(window))
            manifest_path = resume_module.root_folder() / (window['id'] + '.json')
            original_bytes = manifest_path.read_bytes()

            # 1. Present companion: completed manual holds exit 0 and skip readiness.
            with self.host(), patch.object(orca, 'latest_ready', side_effect=orca.NoReadiness('not ready')) as ready, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            ready.assert_not_called()
            self.assertIn('2 captured entries remain held for manual recovery', out.getvalue())

            # 2. Mismatched proof (valid seal/JSON, wrong window binding): fails closed with window + readback.
            mismatched = resume_module.load(window['id'])
            mismatched['window'] = dict(mismatched['window'], digest='0' * 64)
            resume_module.save(mismatched)
            self.assertFalse(w.sealed(window))
            with self.host(), self.assertRaises(w.Unknown) as cm:
                orca.main(['resume-owed', 'apply'])
            self.assertIn(window['id'], str(cm.exception))
            self.assertIn('does not match', str(cm.exception))
            self.assertIn(window['path'], str(cm.exception))
            self.assertIn(str(manifest_path), str(cm.exception))

            # 3. Unreadable companion JSON: fails closed.
            manifest_path.write_text('{unreadable json')
            with self.host(), self.assertRaises(ValueError):
                orca.main(['resume-owed', 'apply'])

            # 4. Removed companion file on a real completed window: fails closed even when Orca is ready.
            manifest_path.unlink()
            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                with self.assertRaises(w.Unknown) as cm:
                    orca.main(['resume-owed', 'apply'])
            self.assertIn(window['id'], str(cm.exception))
            self.assertIn('missing', str(cm.exception))
            self.assertIn(window['path'], str(cm.exception))
            self.assertIn(str(manifest_path), str(cm.exception))
            self.assertIn('orca-ide terminal list --json', str(cm.exception))
            self.assertEqual(out.getvalue(), '')

            # 5. Removed orca-resume directory altogether: still fails closed on the completed window.
            (resume_module.root_folder() / 'recovery.lock').unlink(missing_ok=True)
            resume_module.root_folder().rmdir()
            with self.host(), self.assertRaises(w.Unknown) as cm:
                orca.main(['resume-owed', 'apply'])
            self.assertIn(window['id'], str(cm.exception))
            self.assertIn('missing', str(cm.exception))

            # 6. Restore companion, then damage the recorded window part: fails closed naming the window.
            resume_module.root_folder().mkdir(mode=0o700, parents=True, exist_ok=True)
            manifest_path.write_bytes(original_bytes)
            manifest_path.chmod(0o600)
            after_path = pathlib.Path(window['path'][:-len('intent.json')] + 'after.json')
            after_path.chmod(0o600)
            after_path.write_text('{corrupt after part')
            after_path.chmod(0o400)
            with self.host(), self.assertRaises(w.Unknown) as cm:
                orca.main(['resume-owed', 'apply'])
            self.assertIn(window['id'], str(cm.exception))
            self.assertIn(window['path'], str(cm.exception))

    def test_resume_owed_allows_intent_only_aborted_window_without_companion(self):
        # An intent-only record (e.g. pre-stop refusal or capture failure before stop) never stopped Orca.
        with self._real_resume_storage():
            with patch.object(resume_module, 'capture', side_effect=OSError('disk full')):
                with self.assertRaises(RuntimeError):
                    w.begin(operation=w.command_id(), effect='host.orca.stop', kind='stop',
                            authorization=w.owner_drained('host orca stop apply'))
            events = self.events()
            self.assertEqual(len(events), 1)
            self.assertIsNone(events[0]['stopped'])
            self.assertIsNone(events[0]['after'])
            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            self.assertIn('no captured entries remain held', out.getvalue())

    def _window_at(self, stamp: float, *, closed: bool = True, remove_manifest: bool = True):
        auth = dict(w.owner_drained('host orca restart apply', clock=lambda: stamp - 2))
        window = w.step(auth, 'restart', w.command_id(), 'host.orca.restart', clock=lambda: stamp - 1)
        self.systemd.restart()
        self.assertTrue(w.stopped(window, clock=lambda: stamp))
        if closed:
            self.assertTrue(w.after(window, self.native.runtime(), clock=lambda: stamp + 1))
        manifest_path = resume_module.root_folder() / (window['id'] + '.json')
        if remove_manifest and manifest_path.exists():
            manifest_path.unlink()
        settled_path = pathlib.Path(window['path'][:-len('intent.json')] + 'settled.json')
        return window, manifest_path, settled_path

    def _clear_window_history(self):
        for folder in (self.root, resume_module.root_folder()):
            for path in list(folder.iterdir()) if folder.exists() else []:
                path.unlink()

    def test_resume_owed_settles_two_nov26_missing_manifests_superseded_by_dec1_dec2_windows(self):
        with self._real_resume_storage():
            nov26_am = w._instant('2026-11-26T04:00:00.000000Z')
            nov26_pm = w._instant('2026-11-26T16:00:00.000000Z')
            dec01 = w._instant('2026-12-01T12:00:00.000000Z')
            dec02 = w._instant('2026-12-02T18:00:00.000000Z')
            w1, m1, s1 = self._window_at(nov26_am, remove_manifest=True)
            w2, m2, s2 = self._window_at(nov26_pm, remove_manifest=True)
            w3, m3, s3 = self._window_at(dec01, remove_manifest=False)
            w4, m4, s4 = self._window_at(dec02, remove_manifest=False)

            # Read-only checks fail closed and write nothing.
            for check in (lambda: resume_module.has_owed(events=self.events()), resume_module.settlement):
                with self.assertRaises(w.Unknown):
                    check()
            self.assertFalse(s1.exists() or s2.exists())

            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            text = out.getvalue()
            for win, spath in ((w1, s1), (w2, s2)):
                self.assertIn(f'Settled closed Orca window {win["id"]} (superseded by {w4["id"]}; record: {spath}).', text)
            self.assertIn('4 captured entries remain held for manual recovery', text)

            dec2_ev = next(e for e in self.events() if e['intent']['id'] == w4['id'])
            expected_proof = w.successor_proof(dec2_ev, resume_module.load(w4['id']))
            for win, mpath, spath in ((w1, m1, s1), (w2, m2, s2)):
                self.assertEqual(spath.stat().st_mode & 0o777, 0o400)
                rec = json.loads(spath.read_text())
                self.assertEqual((rec['schema'], rec['part'], rec['id'], rec['reason'], rec['superseded_by'], rec['successor']),
                                 (w.PART, 'settled', win['id'], w.SUPERSEDED_MISSING_MANIFEST_REASON, w4['id'], expected_proof))
                self.assertFalse(mpath.exists() or w.sealed(win))
            self.assertFalse(s3.exists() or s4.exists())

            # Repeat apply skips readiness, rewrites nothing, and keeps manual holds.
            before = (s1.read_bytes(), s2.read_bytes())
            with self.host(), patch.object(orca, 'latest_ready', side_effect=orca.NoReadiness('rotated')) as ready, \
                    patch('sys.stdout', new_callable=io.StringIO) as out2:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            ready.assert_not_called()
            self.assertEqual((s1.read_bytes(), s2.read_bytes()), before)
            self.assertNotIn('Settled closed Orca window', out2.getvalue())

            # Legitimate owed entries in the verified successor retain normal owed handling (exit 1).
            self._clear_window_history()
            w1, _, s1 = self._window_at(nov26_am, remove_manifest=True)
            w4, _, _ = self._window_at(dec02, remove_manifest=False)
            succ = resume_module.load(w4['id'])
            owed = dict(succ['entries'][0], id='oweddirector000000000001', handle='term_director',
                        title='Director', kind='director', state='pending', reason='awaiting_resume')
            succ['entries'].append(owed)
            succ['seal'] = st.digest([resume_module._entry_binding(row) for row in succ['entries']])
            resume_module.save(succ)
            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out3:
                self.assertEqual(orca.main(['resume-owed', 'apply']), 1)
            self.assertTrue(s1.is_file())
            self.assertIn('NOT RESUMED: 1 role sessions are not settled:', out3.getvalue())
            self.assertIn('Director (awaiting_resume)', out3.getvalue())

    def test_resume_owed_refuses_lone_recent_open_wrong_order_incomplete_or_transitive_successor(self):
        with self._real_resume_storage():
            t0, t1, t2 = (w._instant(ts) for ts in ('2026-12-01T10:00:00.000000Z',
                                                    '2026-12-02T10:00:00.000000Z',
                                                    '2026-12-03T00:30:00.000000Z'))

            # 1. Lone recent absent manifest refuses with zero writes.
            w_lone, m_lone, s_lone = self._window_at(t2, remove_manifest=True)
            with self.host(), patch('sys.stdout', new_callable=io.StringIO) as out:
                with self.assertRaises(w.Unknown) as cm:
                    orca.main(['resume-owed', 'apply'])
            self.assertIn(w_lone['id'], str(cm.exception))
            self.assertFalse(s_lone.exists() or m_lone.exists() or out.getvalue())

            # 2. Earlier-only successor, overlapping timestamps, open window, and incomplete successors all refuse.
            for label in ('earlier_only', 'overlapping', 'open_old', 'capture_error', 'ready_none', 'incomplete_read'):
                with self.subTest(case=label):
                    self._clear_window_history()
                    if label == 'earlier_only':
                        self._window_at(t0, remove_manifest=False)
                        _, _, s_target = self._window_at(t1, remove_manifest=True)
                    elif label == 'overlapping':
                        _, _, s_target = self._window_at(t1, remove_manifest=True)
                        self._window_at(t1 + 1, remove_manifest=False)
                    elif label == 'open_old':
                        with patch.object(w, '_boot_id', return_value='boot-old'):
                            _, _, s_target = self._window_at(t0, closed=False, remove_manifest=True)
                        self._window_at(t1, remove_manifest=False)
                    else:
                        _, _, s_target = self._window_at(t0, remove_manifest=True)
                        if label == 'incomplete_read':
                            self.native.result = {'truncated': True}
                            try:
                                self._window_at(t1, remove_manifest=False)
                            finally:
                                self.native.result = {}
                        else:
                            w_succ, _, _ = self._window_at(t1, remove_manifest=False)
                            m_succ = resume_module.load(w_succ['id'])
                            if label == 'capture_error':
                                m_succ['capture_error'] = 'capture_unverified'
                            else:
                                m_succ['ready'] = None
                            resume_module.save(m_succ)
                    with self.host(), patch.object(w, 'ready_owed', return_value=False), self.assertRaises(w.Unknown):
                        orca.main(['resume-owed', 'apply'])
                    self.assertFalse(s_target.exists())

            # 3. No transitive trust: both settle directly to w_c, and forged settled.json pointing to w_b refuses.
            self._clear_window_history()
            _, _, s_a = self._window_at(t0, remove_manifest=True)
            w_b, _, s_b = self._window_at(t1, remove_manifest=True)
            w_c, _, _ = self._window_at(t2, remove_manifest=False)
            with self.host():
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            self.assertEqual((json.loads(s_a.read_text())['superseded_by'], json.loads(s_b.read_text())['superseded_by']),
                             (w_c['id'], w_c['id']))
            ev_b = next(e for e in self.events() if e['intent']['id'] == w_b['id'])
            forged = dict(json.loads(s_a.read_text()), superseded_by=w_b['id'], successor={
                'intent': st.digest(ev_b['intent']), 'stopped': st.digest(ev_b['stopped']),
                'after': st.digest(ev_b['after']), 'manifest_seal': 'sha256:' + 'a' * 64})
            s_a.chmod(0o600)
            s_a.write_text(json.dumps(forged))
            s_a.chmod(0o400)
            with self.host(), self.assertRaises(w.Unknown):
                orca.main(['resume-owed', 'apply'])

    def test_resume_owed_mixed_history_refuses_with_zero_writes_and_reports_partial_write_failure(self):
        with self._real_resume_storage():
            t0, t1, t2, t3 = (w._instant(ts) for ts in (
                '2026-11-26T04:00:00.000000Z', '2026-11-26T16:00:00.000000Z',
                '2026-12-01T12:00:00.000000Z', '2026-12-02T18:00:00.000000Z'))

            # 1. Mixed histories (unsuperseded tail, mismatched/corrupt/symlink manifest, bad part, duplicate id) -> 0 writes.
            for label in ('unsuperseded_tail', 'mismatched', 'corrupt', 'dangling_symlink', 'bad_part', 'duplicate_id'):
                with self.subTest(mixed=label):
                    self._clear_window_history()
                    _, m_nov, s_nov = self._window_at(t0, remove_manifest=True)
                    w_dec1, m_dec1, _ = self._window_at(t2, remove_manifest=False)
                    expected_exc = w.Unknown
                    if label == 'unsuperseded_tail':
                        self._window_at(t3, remove_manifest=True)
                    else:
                        self._window_at(t3, remove_manifest=False)
                        if label == 'mismatched':
                            bad = resume_module.load(w_dec1['id'])
                            bad['window'] = dict(bad['window'], digest='0' * 64)
                            resume_module.save(bad)
                        elif label == 'corrupt':
                            m_dec1.write_text('{corrupt')
                            expected_exc = ValueError
                        elif label == 'dangling_symlink':
                            m_nov.symlink_to(self.base / 'missing-target.json')
                            expected_exc = OSError
                        elif label == 'bad_part':
                            after_p = pathlib.Path(w_dec1['path'][:-len('intent.json')] + 'after.json')
                            after_p.chmod(0o600)
                            after_p.write_text('{bad')
                            after_p.chmod(0o400)
                        elif label == 'duplicate_id':
                            dup_intent = dict(json.loads(pathlib.Path(w_dec1['path']).read_text()), old_runtime=runtime(99))
                            w._write_once(self.root / f"{w._key(runtime(99))}.{w_dec1['id']}.intent.json", dup_intent)
                    with self.host(), self.assertRaises(expected_exc):
                        orca.main(['resume-owed', 'apply'])
                    self.assertFalse(s_nov.exists())

            # 2. Partial write failure reports the durable write even when the second write fails.
            self._clear_window_history()
            w1, _, s1 = self._window_at(t0, remove_manifest=True)
            w2, _, s2 = self._window_at(t1, remove_manifest=True)
            w4, m4, _ = self._window_at(t3, remove_manifest=False)
            real_write, calls = w.write_settled_record, []

            def fail_second(handle, fields):
                calls.append(handle['id'])
                if len(calls) == 2:
                    raise OSError('simulated disk full')
                return real_write(handle, fields)

            with self.host(), patch.object(w, 'write_settled_record', side_effect=fail_second), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                with self.assertRaisesRegex(OSError, 'simulated disk full'):
                    orca.main(['resume-owed', 'apply'])
            first_path, second_path = (s1, s2) if calls[0] == w1['id'] else (s2, s1)
            self.assertTrue(first_path.is_file() and not second_path.exists())
            self.assertIn(f'Settled closed Orca window {calls[0]} (superseded by {w4["id"]}; record: {first_path}).',
                          out.getvalue())

            # 3. After full settlement, removing the successor manifest or tampering settled.json fails closed.
            with self.host():
                self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
            saved_m4 = m4.read_bytes()
            m4.unlink()
            with self.host(), self.assertRaises(w.Unknown):
                orca.main(['resume-owed', 'apply'])
            m4.write_bytes(saved_m4)
            m4.chmod(0o600)
            s1.chmod(0o600)
            s1.write_text(json.dumps(dict(json.loads(s1.read_text()), after='sha256:' + '0' * 64)))
            s1.chmod(0o400)
            with self.host(), self.assertRaises(w.Unknown):
                orca.main(['resume-owed', 'apply'])

    def test_resume_owed_skips_readiness_for_settled_history(self):
        window = self.stop()
        self.assertTrue(w.after(window, runtime(5)))
        entries = [{'id': 'e1', 'state': 'verified'}]
        manifests = [{
            'id': window['id'],
            'window': dict(window),
            'ready': runtime(5),
            'entries': entries,
            'seal': st.digest([resume_module._entry_binding(row) for row in entries]),
        }]
        with self.host(), patch('ce_orca_resume._manifests', return_value=manifests), \
                patch.object(orca, 'latest_ready', side_effect=orca.NoReadiness('not ready')) as ready:
            self.assertEqual(orca.main(['resume-owed', 'apply']), 0)
        ready.assert_not_called()

    def test_resume_owed_checks_readiness_when_a_manifest_is_unverified(self):
        window = self.stop()
        self.assertTrue(w.after(window, runtime(5)))
        manifests = [{
            'id': window['id'],
            'window': dict(window),
            'ready': runtime(5),
            'capture_error': 'unverified',
            'entries': [],
            'seal': st.digest([]),
        }]
        with self.host(), patch('ce_orca_resume._manifests', return_value=manifests), \
                patch.object(orca, 'latest_ready', side_effect=orca.NoReadiness('not ready')) as ready:
            with self.assertRaises(orca.NoReadiness):
                orca.main(['resume-owed', 'apply'])
        ready.assert_called_once_with()

    def test_resume_owed_keeps_readiness_fallback_for_unreadable_manifests(self):
        import ce_orca_resume

        self.assertTrue(w.after(self.stop(), runtime(5)))
        with patch.object(ce_orca_resume, '_manifests', side_effect=OSError('unreadable recovery evidence')):
            with self.host(), patch.object(orca, 'latest_ready', side_effect=orca.NoReadiness('not ready')):
                with self.assertRaises(orca.NoReadiness):
                    orca.main(['resume-owed', 'apply'])
            with patch.object(orca, 'latest_ready', return_value={'runtimeId': runtime(5)}) as ready:
                with ce_orca_resume.batch():
                    self.assertFalse(w.ready_owed())
                    ready.assert_called_once_with()

    def test_parts_are_write_once_root_only_and_inside_the_admin_store(self):
        mode = self.store.root.stat().st_mode & 0o7777
        window = self.stop()
        self.assertEqual(self.store.root.stat().st_mode & 0o7777, mode)     # admin modes unchanged
        self.assertEqual(self.root, self.store.root / 'orca-windows')
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        for path in self.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o400)
            self.assertEqual(path.stat().st_uid, os.geteuid())
        intent = pathlib.Path(window['path'])
        before = intent.read_bytes()
        with self.assertRaises(FileExistsError):
            w._write_once(intent, {'rewritten': True})
        self.assertEqual(intent.read_bytes(), before)
        self.assertTrue(w.stopped(window))                           # already recorded: unchanged
        self.assertTrue(w.after(window, runtime(5)))
        self.assertFalse(w.after(window, runtime(6)))                # never rewritten
        self.assertEqual(self.verified(runtime(1))['window']['after_runtime'], runtime(5))
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name.startswith('.')), [])

    def test_a_tampered_foreign_or_unreadable_part_fails_closed(self):
        for damage in ('stopped', 'mode', 'json'):
            with self.subTest(damage=damage):
                window = self.stop()
                old = window['old_runtime']
                stopped = pathlib.Path(window['path'][:-len('intent.json')] + 'stopped.json')
                stopped.chmod(0o600)
                if damage == 'stopped':
                    stopped.write_text(json.dumps(dict(json.loads(stopped.read_text()), intent='sha256:' + '0' * 64)))
                elif damage == 'json':
                    stopped.write_text('{')
                stopped.chmod(0o644 if damage == 'mode' else 0o400)
                self.denied(old, 'window_ambiguous')
                self.systemd.start()

    def test_two_completed_events_for_one_runtime_are_ambiguous(self):
        first = self.stop()
        self.systemd.revive(1)                                     # the same runtime reported again
        self.stop()
        self.assertEqual(first['old_runtime'], runtime(1))
        self.denied(runtime(1), 'window_ambiguous')

    def test_an_unreadable_final_read_still_stops_and_denies_loss_unverified(self):
        cases = (('fail', None), ('truncated', {'truncated': True}),
                 ('omitted', {'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['remote']}}),
                 ('count', {'totalCount': 99}))
        for name, result in cases:
            with self.subTest(case=name):
                self.native.fail = {'terminal'} if name == 'fail' else set()
                self.native.result = result or {}
                old = self.native.runtime()
                with self.host() as h:
                    self.assertEqual(orca.main(['stop', 'apply']), 0)
                self.assertFalse(self.systemd.active)                # the stop went ahead
                self.assertEqual(h.phrases, ['DRAINED'])
                intent = [e['intent'] for e in self.events() if e['intent']['old_runtime'] == old][0]
                self.assertIsNone(intent['live_handles'])
                self.assertFalse(intent['final_read']['complete'])
                self.assertIn('not which terminals were live', self.out.getvalue())
                self.denied(old, 'loss_unverified')
                self.systemd.start()

    def test_an_unwritable_store_refuses_before_the_stop(self):
        self.stack.enter_context(patch.object(w, 'ROOT', self.base / 'missing/orca-windows'))
        with self.host(), self.assertRaisesRegex(ValueError, 'manifest'):
            orca.main(['stop', 'apply'])
        self.assertTrue(self.systemd.active)
        self.assertIn('could not record this Orca window', self.out.getvalue())
        self.denied(runtime(1), 'window_not_found')

    def test_no_window_without_owner_authorization_or_a_running_orca(self):
        self.assertIsNone(w.step(None, 'restart', w.command_id(), 'host.orca.restart'))
        self.systemd.stop()
        with self.host() as h:
            self.assertEqual(orca.main(['restart', 'apply']), 0)     # nothing ran: no DRAINED, nothing ended
        self.assertEqual(h.phrases, [])
        self.assertEqual(self.events(), [])


class AuthorityTests(WindowCase):
    def window(self, **auth):
        authorization = dict(w.owner_drained('host orca stop apply'), **auth)
        handle = w.step(authorization, 'stop', w.command_id(), 'host.orca.stop')
        self.systemd.stop()
        w.stopped(handle)
        return handle['old_runtime']

    def test_each_denial_condition(self):
        old = self.window()
        self.denied(runtime(77), 'window_not_found')
        self.denied(old, 'loss_unverified', coordinator=LATER)        # opened after the final read
        self.denied(old, 'loss_unverified', coordinator='term_gone')  # not live at the final read
        self.systemd.start()
        for auth, condition in (({'owner_shell': False}, 'window_not_authorized'),
                                ({'mode': 'stopped'}, 'window_not_authorized'),
                                ({'confirmation': 'agent'}, 'window_not_authorized'),
                                ({'kind': 'agent'}, 'window_not_authorized')):
            with self.subTest(auth=auth):
                self.denied(self.window(**auth), condition)
                self.systemd.start()
        current = self.window()
        self.verified(current)
        self.store.bump_epoch(by='test', reason='fixture')
        self.denied(current, 'window_authority_stale')                # an epoch barrier since the decision
        self.systemd.start()
        later = self.window()
        self.store.set_mode('stopped', by='test')
        self.denied(later, 'window_authority_stale')                  # administration stopped
        self.store.set_mode('normal', by='test')
        self.denied(later, 'window_authority_stale')                  # stop/resume moved the epoch on

    def test_a_maintenance_window_needs_its_admitted_operation(self):
        auth = {'kind': 'owner_admission', 'op': 'op-bbbbbbbbbbbb', 'capability': 'dev.orca.maintain',
                'action': 'restart', 'source': 'telegram', 'caller': None, 'decided_at': w.utc(time.time()),
                'epoch': 1, 'mode': 'normal', 'store_instance': self.store.meta()['instance']}
        handle = w.step(auth, 'restart', 'op-bbbbbbbbbbbb', 'orca:restart')
        self.systemd.restart()
        w.stopped(handle)
        self.denied(handle['old_runtime'], 'window_not_authorized')    # no such operation
        self.store.create({'id': 'op-bbbbbbbbbbbb', 'capability': 'dev.reboot', 'state': 'succeeded', 'epoch': 1,
                           'args': {'action': 'restart'}, 'source': {'kind': 'chat'}, 'initiator': {'kind': 'owner'}})
        self.denied(handle['old_runtime'], 'window_not_authorized')    # another capability
        self.store.update('op-bbbbbbbbbbbb', lambda o: o.update(capability='dev.orca.maintain'))
        self.verified(handle['old_runtime'])
        for source, initiator in (({'kind': 'monitor', 'by': 'duty'}, 'native'), ({'kind': 'chat'}, 'monitor'),
                                  ({}, 'owner')):
            with self.subTest(source=source, initiator=initiator):
                self.store.update('op-bbbbbbbbbbbb', lambda o: o.update(source=source, initiator={'kind': initiator}))
                self.denied(handle['old_runtime'], 'window_not_authorized')   # no verified owner source

    def standing_update(self):
        import ce_admin_callers as callers

        source = {'kind': 'monitor', 'by': callers.DIRECTOR_DUTY}
        director = {'role': 'director', 'runtime': {'terminal': 'term_director'}}
        proof = {'schema': callers.SCHEMA, 'caller': director, 'epoch': 1, 'source': source,
                 'authority': {'duty': callers.DIRECTOR_DUTY}}
        initiator = {'kind': 'typed-caller', 'scope': st.digest(director)}
        args = {'action': 'update', 'target': 'reviewed'}
        plan = {'facts': {'action': 'update'}}
        return self.store.create({'id': 'op-bbbbbbbbbbbb', 'capability': 'dev.orca.maintain',
                                  'state': 'running', 'epoch': 1, 'args': args, 'source': source,
                                  'initiator': initiator, 'verified_caller': proof,
                                  'plan': plan, 'plan_digest': st.digest(plan)})

    def test_standing_update_rejects_wrong_scope_at_first_stop(self):
        op = self.standing_update()
        op_id = op['id']
        step = {'op': op_id, 'args': op['args'], 'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        self.store.update(op_id, lambda row: row['initiator'].update(scope='wrong-scope'))
        grant = w.LifecycleGrant(self.store, step)
        with patch.object(w, 'executor_identity', return_value={'uid': 0, 'op': op_id}), \
                patch.object(om, 'root_binding') as root_binding:
            with self.assertRaisesRegex(ValueError, 'lifecycle_source_changed'):
                grant.before_stop()
        root_binding.assert_not_called()

    def test_maintenance_entry_refuses_wrong_standing_scope_before_any_effect(self):
        op = self.standing_update()
        op_id = op['id']
        step = {'op': op_id, 'args': op['args'], 'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        self.store.update(op_id, lambda row: row['initiator'].update(scope='wrong-scope'))
        native = maintenance.FakeOrca()
        native.automation('scheduled', True)
        clock = maintenance.Clock()
        with (patch('ce_admin.Admin') as admin,
              patch.object(om, '_assert_no_stage_d_hold'),
              patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
              patch.object(om, '_service', return_value=self.systemd.facts()),
              patch.object(om, 'already', return_value=None),
              patch.object(om, 'interrupted', return_value=False),
              patch.object(ex, 'dispatch') as dispatch,
              patch.object(om, 'update', side_effect=ex.StepError('fixture', 'Fixture update action.')) as update,
              self.assertRaises(ex.StepError) as refused):
            om.maintain_step(step, read=native, store=self.store, clock=clock, sleep=clock.sleep)
        self.assertEqual(refused.exception.code, 'caller_binding')
        self.assertEqual(native.calls, [])
        self.assertTrue(native.automations['scheduled']['enabled'])
        self.assertTrue(self.systemd.active)
        self.assertEqual(self.events(), [])
        admin.assert_not_called()
        dispatch.assert_not_called()
        update.assert_not_called()

    def test_a_standing_update_window_requires_its_exact_director_admission(self):
        op = self.standing_update()
        args, source, initiator, proof = (op[key] for key in ('args', 'source', 'initiator', 'verified_caller'))
        director = proof['caller']
        op_id = op['id']
        authorization = w.maintenance(self.store, op_id)
        self.assertEqual(authorization['standing_update_digest'], st.digest(w._lifecycle_admission(op)))
        handle = w.step(authorization, 'restart', op_id, 'orca:update')
        self.systemd.restart()
        w.stopped(handle)
        self.verified(handle['old_runtime'])

        lead = {**director, 'role': 'lead'}
        replaced = {**director, 'runtime': {'terminal': 'term_replacement'}}
        original = dict(args=args, source=source, initiator=initiator, verified_caller=proof)
        for changes in (
            {'initiator': {'kind': 'monitor'}},
            {'source': {'kind': 'chat'}, 'initiator': {'kind': 'owner'}, 'verified_caller': None},
            {'initiator': {**initiator, 'scope': st.digest(lead)}, 'verified_caller': {**proof, 'caller': lead}},
            {'args': {'action': 'restart'}},
            {'source': {'kind': 'monitor', 'by': 'another-duty'}},
            {'verified_caller': {**proof, 'epoch': 2}},
            {'initiator': {**initiator, 'scope': st.digest(replaced)},
             'verified_caller': {**proof, 'caller': replaced}},
        ):
            with self.subTest(changes=changes):
                self.store.update(op_id, lambda row: row.update({**original, **changes}))
                self.denied(handle['old_runtime'], 'window_not_authorized')
        self.store.update(op_id, lambda row: row.update(original))
        self.store.bump_epoch(by='test', reason='fixture')
        self.denied(handle['old_runtime'], 'window_authority_stale')


class ReviewRoundOneTests(WindowCase):
    """Regressions for the round-1 independent review findings R1-01..R1-06 (#224)."""

    def maintenance_window(self):
        op = self.store.create({'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'state': 'running',
                                'epoch': 1, 'args': {'action': 'restart'}, 'source': {'kind': 'telegram', 'update_id': 7},
                                'initiator': {'kind': 'hermes-gateway'}})
        handle = w.step(w.maintenance(self.store, op['id']), 'restart', op['id'], 'orca:restart')
        self.systemd.restart()
        w.stopped(handle)
        return op['id'], handle['old_runtime']

    def test_r1_01_a_cancel_stays_recorded_whatever_the_operation_then_settles_as(self):
        op_id, old = self.maintenance_window()
        self.verified(old)
        self.store.update(op_id, lambda o: o.update(state='cancel-requested', cancel={'by': 'owner', 'at': 'now'}))
        for state in (None, 'unknown', 'failed'):                    # CE's own transitions after a cancel
            with self.subTest(state=state):
                if state:
                    self.store.update(op_id, lambda o: o.update(state=state))
                self.denied(old, 'window_authority_stale')

    def test_r1_02_host_update_windows_carry_the_epoch_of_the_run_drained_through_the_real_preflight(self):
        import ce_kit
        import ce_network
        epochs = []

        def confirm(_message, phrase):
            if phrase == 'DRAINED':
                epochs.append(self.store.state()['epoch'])
        with patch.object(mu, 'refreshable_candidate'), patch.object(mu, '_orca_state', return_value=True), \
                patch.object(mu, 'confirm', side_effect=confirm), patch.object(u, 'owner_admin'), \
                patch.object(ce_kit, 'installed_release', return_value={'state': 'ok'}), \
                patch.object(ce_network, 'query', return_value={'healthy': True}):
            mu._preflight(None, 'dev', {}, {mu.ORCA})
        self.assertEqual((epochs, w._RUN[0]['epoch'], w._RUN[0]['confirmation']), ([1], 1, 'typed'))
        self.assertIn('DRAINED', ce_manage.AUTO)
        self.store.set_mode('stopped', by='owner')                     # an owner Stop after the DRAINED
        self.store.set_mode('normal', by='owner')
        with patch.object(orca, 'pending', return_value={'generation': 'g'}), \
                patch.object(orca, 'management', return_value=contextlib.nullcontext()), \
                patch.object(orca, 'activate_now', side_effect=self.activate), \
                patch.object(u, 'apply', return_value={'version': 'v1.4.221'}):
            mu._apply_orca(None, {'tools': {}}, True, lambda *_: None)
        self.assertEqual(self.only()['intent']['authorization']['epoch'], 1)
        self.denied(runtime(1), 'window_authority_stale')

    def test_r1_03_unproved_inventory_completeness_leaves_the_live_set_unknown(self):
        cases = ({'truncated': None}, {'totalCount': 'partial'}, {'hostScope': None},
                 {'hostScope': {'hostIds': [], 'omittedHostIds': []}}, {'hostScope': {'hostIds': ['local']}},
                 {'terminals': [{'handle': COORDINATOR, 'incarnationId': 'i1', 'connected': True, 'orphaned': False}] * 2,
                  'totalCount': 2},
                 {'terminals': [{'handle': COORDINATOR, 'incarnationId': 'i1', 'connected': True, 'orphaned': False},
                                {'handle': WORKER, 'incarnationId': 'i2', 'connected': 'yes', 'orphaned': False}],
                  'totalCount': 2},
                 {'terminals': [{'handle': COORDINATOR, 'incarnationId': 'i1', 'connected': True, 'orphaned': None}],
                  'totalCount': 1},
                 {'terminals': [{'handle': COORDINATOR, 'connected': True, 'orphaned': False}], 'totalCount': 1})
        for result in cases:
            with self.subTest(result=result):
                self.native.result = result
                old = self.native.runtime()
                with self.host():
                    self.assertEqual(orca.main(['stop', 'apply']), 0)   # the owner's stop still goes ahead
                self.assertFalse(self.systemd.active)
                self.denied(old, 'loss_unverified')
                self.systemd.start()

    def test_r1_04_the_final_read_binds_one_stable_invocation_and_a_failed_stop_proves_nothing(self):
        original, changes = self.native, []

        def read(*words):
            if len(changes) < 1:                                     # one automatic restart during the read
                changes.append(1)
                self.systemd.restart()
            return original(*words)
        error = subprocess.CalledProcessError(1, ['systemctl', 'stop', 'orca-serve.service'])
        with self.host(), patch.object(w, '_orca', side_effect=read), patch.object(orca, 'run', side_effect=error):
            with self.assertRaises(subprocess.CalledProcessError):
                orca.main(['stop', 'apply'])
        intent = self.only()['intent']
        self.assertEqual((intent['invocation'], intent['old_runtime']), ('inv2', runtime(2)))   # retried, one invocation
        self.assertIsNone(self.only()['stopped'])                    # the failed stop ended nothing
        self.systemd.restart()
        self.denied(runtime(2), 'window_not_session_ending')

        def unstable(*words):
            self.systemd.restart()                                   # never settles during the read
            return original(*words)
        with self.host(), patch.object(w, '_orca', side_effect=unstable), \
                self.assertRaisesRegex(ValueError, 'invocation changed'):
            orca.main(['stop', 'apply'])
        unbound = [e['intent'] for e in self.events() if e['intent']['old_runtime'] is None]
        self.assertEqual(len(unbound), 1)
        self.assertEqual((unbound[0]['invocation'], unbound[0]['live_handles'], unbound[0]['processes']),
                         (None, None, None))
        for n in range(3, 6):
            self.denied(runtime(n), 'window_not_found')

    def test_r1_05_a_surviving_process_is_no_completed_stop(self):
        self.stack.enter_context(patch.object(ce_manage, 'AUTO', {'DRAINED'}))
        w.remember_run_drained('host update apply')
        self.systemd.survive = True                                  # the old child outlives the stop

        def run(argv, **_):
            if argv == ['systemctl', 'stop', 'orca-serve.service']:
                self.systemd.stop()
        with patch.object(mu, 'run', side_effect=run), \
                patch.object(u, 'service', side_effect=lambda: dict(self.systemd.facts(), ControlGroup=Systemd.CG)):
            with self.assertRaisesRegex(ValueError, 'cgroup still contains live processes'):
                mu._apply_system(None, {}, set(), True, lambda *_: None)   # CE's existing clean-stop check
        self.assertIsNone(self.only()['stopped'])
        self.denied(runtime(1), 'window_not_session_ending')
        self.systemd.leftover.clear()
        self.systemd.start()
        old = self.native.runtime()                                  # a restart that leaves the old child
        handle = w.step(w.owner_drained('host orca restart apply'), 'restart', w.command_id(), 'host.orca.restart')
        self.systemd.restart()
        self.assertFalse(w.stopped(handle))
        self.denied(old, 'window_not_session_ending')

    def test_r1_05_a_process_started_after_the_final_read_that_survives_the_stop_is_no_completed_stop(self):
        handle = w.step(w.owner_drained('host orca stop apply'), 'stop', w.command_id(), 'host.orca.stop')
        self.systemd.leftover['7999'] = 1500                         # forked after the snapshot, outlives the stop
        self.systemd.stop()
        self.assertFalse(w.stopped(handle))                          # CE's clean-stop rule: the cgroup is not empty
        self.systemd.leftover.clear()
        self.assertTrue(w.stopped(handle))
        self.verified(runtime(1))

    def test_r1_05_a_process_tree_without_the_main_process_is_not_that_invocation(self):
        self.stack.enter_context(patch.object(w, '_processes', side_effect=lambda cg: {'6001': 1001}))
        handle = w.step(w.owner_drained('host orca stop apply'), 'stop', w.command_id(), 'host.orca.stop')
        self.assertIsNone(handle['processes'])
        self.systemd.stop()
        self.assertFalse(w.stopped(handle))
        self.denied(runtime(1), 'window_not_session_ending')

    def test_r1_05_an_unreadable_process_tree_never_completes(self):
        self.stack.enter_context(patch.object(w, '_processes', return_value=None))
        with self.host():
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        self.assertIsNone(self.only()['stopped'])
        self.assertIn('could not read the process tree', self.out.getvalue())
        self.denied(runtime(1), 'window_not_session_ending')

    def test_r1_06_records_never_carry_authority_into_another_admin_store(self):
        handle = w.step(w.owner_drained('host orca stop apply'), 'stop', w.command_id(), 'host.orca.stop')
        self.systemd.stop()
        w.stopped(handle)
        self.verified(runtime(1))
        other = st.Store(self.base / 'other-admin', self.base / 'other-anchor/instance')
        other.init()
        self.assertNotEqual(other.meta()['instance'], self.store.meta()['instance'])
        import shutil
        shutil.copytree(self.root, w.folder(other))
        self.assertFalse(other.foreign())
        self.admin = types.SimpleNamespace(store=other, ready=lambda: True, state=other.state)
        self.denied(runtime(1), 'window_not_authorized')
        self.systemd.start()                                         # a maintenance op from another store too
        self.admin = types.SimpleNamespace(store=self.store, ready=lambda: True, state=self.store.state)
        op_id, old = self.maintenance_window()
        self.verified(old)
        self.store.update(op_id, lambda o: o.update(store_instance=other.meta()['instance']))
        self.denied(old, 'window_not_authorized')


class ReviewRoundTwoTests(WindowCase):
    """Regressions for the round-2 delta review: completion proof across a restart, unreadable process
    facts, and damaged admin records never blocking the owner's stop."""

    def test_r2_a_late_child_left_behind_by_a_restart_is_no_completed_stop(self):
        old = self.native.runtime()
        handle = w.step(w.owner_drained('host orca restart apply'), 'restart', w.command_id(), 'host.orca.restart')
        self.systemd.leftover['7999'] = 1500                         # forked after the final read, before the stop
        self.systemd.restart()                                       # the new invocation runs beside it
        self.assertFalse(w.stopped(handle))
        self.denied(old, 'window_not_session_ending')
        self.systemd.leftover.clear()
        self.assertTrue(w.stopped(handle))                           # once it is gone, the restart is proved
        self.verified(old)

    def test_r2_a_stopped_unit_naming_no_cgroup_is_checked_at_the_recorded_one(self):
        handle = w.step(w.owner_drained('host orca stop apply'), 'stop', w.command_id(), 'host.orca.stop')
        self.assertEqual(handle['control_group'], Systemd.CG)
        self.systemd.leftover['7999'] = 1500
        self.systemd.hide_cgroup = True                              # systemd names no cgroup for the inactive unit
        self.systemd.stop()
        self.assertFalse(w.stopped(handle))
        self.systemd.leftover.clear()
        self.assertTrue(w.stopped(handle))

    def test_r2_an_unreadable_record_folder_never_fails_the_owner_start(self):
        with self.host():
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        with self.host(), patch.object(w.os, 'listdir', side_effect=PermissionError('folder')):
            self.assertEqual(orca.main(['start', 'apply']), 0)       # Orca started; after_runtime stays unset
        self.assertIsNone(self.verified(runtime(1))['window']['after_runtime'])

    def test_r2_an_unreadable_process_start_proves_neither_presence_nor_absence(self):
        handle = w.step(w.owner_drained('host orca stop apply'), 'stop', w.command_id(), 'host.orca.stop')
        self.systemd.stop()
        with patch.object(w, '_start', side_effect=PermissionError('stat')):
            self.assertFalse(w.stopped(handle))
        with patch.object(w, '_start', side_effect=ValueError('malformed stat')):
            self.assertFalse(w.stopped(handle))
        self.denied(runtime(1), 'window_not_session_ending')
        self.assertTrue(w.stopped(handle))                           # readable again: the proof holds

    def test_r2_the_real_process_readers_never_read_an_unreadable_stat_as_gone(self):
        proc = self.base / 'proc'
        (proc / '42').mkdir(parents=True)
        (proc / '42/stat').write_text('42 (orca (x)) S ' + ' '.join(['0'] * 18) + ' 777 0\n')
        (proc / '43').mkdir()
        (proc / '43/stat').write_text('43 (bad) S\n')
        cgroup = self.base / 'cgroup/unit'
        cgroup.mkdir(parents=True)
        (cgroup / 'cgroup.procs').write_text('42\n')
        start, processes = support.WINDOW_SEAMS['_start'], support.WINDOW_SEAMS['_processes']
        with patch.object(w, 'PROC', proc), patch.object(w, 'CGROUP', self.base / 'cgroup'), \
                patch.object(w, '_start', start):
            self.assertEqual(start(42), 777)
            self.assertIsNone(start(44))                             # gone
            with self.assertRaises(ValueError):
                start(43)                                            # malformed: unknown, never gone
            self.assertEqual(processes('/unit'), {'42': 777})
            (cgroup / 'cgroup.procs').write_text('42\n43\n')
            self.assertIsNone(processes('/unit'))
            (proc / '42/stat').chmod(0)
            if os.geteuid() != 0:
                with self.assertRaises(PermissionError):
                    start(42)

    def test_r2_damaged_admin_records_never_block_the_owner_stop(self):
        for damage in ('list', 'meta'):
            with self.subTest(damage=damage):
                path = self.store.state_path if damage == 'list' else self.store.meta_path
                saved = path.read_bytes()
                path.chmod(0o600)
                path.write_text('[]')
                old = self.native.runtime()
                with self.host() as h:
                    self.assertEqual(orca.main(['stop', 'apply']), 0)
                self.assertEqual(h.phrases, ['DRAINED'])
                self.assertFalse(self.systemd.active)                # the owner's stop went ahead
                path.write_bytes(saved)
                self.denied(old, 'window_not_authorized')            # recorded, but its authority is unproved
                self.systemd.start()
        w._RUN.clear()
        self.store.state_path.write_text('{')
        w.remember_run_drained('host update apply')                  # never raises either
        self.assertEqual(w._RUN[0]['epoch'], None)


class ReviewRoundThreeTests(WindowCase):
    """R3-01 (#225): damaged history never fails a start or misattributes its next runtime."""

    def test_r3_01_unordered_history_never_fails_or_settles_the_owner_start(self):
        cases = (('list', [1]), ('dict', {'bad': 'time'}), ('int', 1), ('null', None),
                 ('unparseable', '0000-invalid'), ('missing', None), ('naive', '2000-01-01T00:00:00'),
                 ('non_utc', '2000-01-01T00:00:00+01:00'), ('malformed_intent', []))
        # Each damage variant starts from the same two recorded stops. Do not
        # append an unrelated pair of windows for every trip through the loop.
        self.systemd.start()
        old = self.native.runtime()
        with self.host():
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        historical = next(e for e in self.events() if e['intent'].get('old_runtime') == old)
        self.systemd.start()
        valid = self.native.runtime()
        with self.host():
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        for damage, value in cases:
            with self.subTest(damage=damage):
                self.assertIsNone(self.verified(valid)['window']['after_runtime'])

                path = pathlib.Path(historical['path'])
                saved = path.read_bytes()
                intent = copy.deepcopy(historical['intent'])
                if damage == 'malformed_intent':
                    intent = value
                elif damage == 'missing':
                    intent.pop('captured_at')
                else:
                    intent['captured_at'] = value
                path.chmod(0o600)
                path.write_text(json.dumps(intent))                  # stopped still binds the original digest
                path.chmod(0o400)
                before = {p.name: p.read_bytes() for p in self.root.iterdir()}
                try:
                    self.denied(old, 'window_ambiguous')
                    with self.host():
                        self.assertEqual(orca.main(['start', 'apply']), 0)
                    self.assertTrue(self.systemd.active)
                    self.denied(old, 'window_ambiguous', current=self.native.runtime())
                    self.assertIsNone(self.verified(valid, self.native.runtime())['window']['after_runtime'])
                    self.assertEqual(before, {name: (self.root / name).read_bytes() for name in before})
                finally:
                    path.chmod(0o600)
                    path.write_bytes(saved)
                    path.chmod(0o400)
                    self.systemd.stop()  # Reset the fake service without recording another stop.

    def test_r4_01_a_damaged_latest_event_with_a_parseable_time_never_settles_an_older_stop(self):
        self.systemd.start()
        earlier = self.native.runtime()
        with self.host():
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        self.systemd.start()                                        # the next runtime, not recorded on `earlier`
        latest = self.native.runtime()
        with self.host():
            self.assertEqual(orca.main(['stop', 'apply']), 0)
        damaged = next(e for e in self.events() if e['intent'].get('old_runtime') == latest)
        path = pathlib.Path(damaged['path'])
        intent = dict(damaged['intent'], captured_at='1970-01-01T00:00:00.000000Z')
        path.chmod(0o600)
        path.write_text(json.dumps(intent))                         # parses, sorts first; stopped keeps the old digest
        path.chmod(0o400)
        self.assertTrue(next(e for e in self.events() if e['path'] == str(path))['bad'])
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with self.host():
            self.assertEqual(orca.main(['start', 'apply']), 0)
        self.assertTrue(self.systemd.active)
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in before})
        self.denied(latest, 'window_ambiguous', current=self.native.runtime())
        self.assertIsNone(self.verified(earlier, self.native.runtime())['window']['after_runtime'])


class FixedBoundaryTests(WindowCase):
    """A5: actual fixed-unit effects require a sealed window or positive native down."""

    def test_unknown_and_nonzero_is_active_never_donate_a_down_proof(self):
        for facts in ({}, {'ActiveState': 'unknown'}, {'ActiveState': 'inactive', 'MainPID': '42'},
                      {'ActiveState': 'failed', 'MainPID': '0'},
                      {'ActiveState': 'deactivating', 'MainPID': '0', 'ControlGroup': ''}):
            with self.subTest(facts=facts), patch.object(w, '_service', return_value=facts), \
                    patch.object(w, '_processes', return_value={}), self.assertRaises(ValueError):
                w.unit('stop', runner=lambda *_a, **_k: self.fail('unproved stop'))

    def test_missing_or_unsealed_manifest_refuses_before_the_unit_effect(self):
        handle = w.step(w.owner_drained('host orca restart apply'), 'restart', w.command_id(), 'host.orca.restart')
        with patch('ce_orca_resume.load', side_effect=ValueError('no sealed manifest')), \
                patch.object(w, 'sealed', side_effect=SEALED), \
                self.assertRaisesRegex(ValueError, 'manifest'):
            w.unit('restart', window=handle, runner=lambda *_a, **_k: self.fail('unsealed effect'))
        self.assertTrue(self.systemd.active)

    def test_start_already_up_is_a_noop_even_with_owed_history(self):
        calls = []
        result = w.unit('start', runner=lambda *a, **k: calls.append(a))
        self.assertFalse(result['changed'])
        self.assertEqual(calls, [])
        self.resume_capture.assert_not_called()
        self.resume_restore.assert_not_called()

    def test_stage_d_hold_blocks_unit_early_and_after_window_capture(self):
        import ce_stage_d as stage_d
        hold = stage_d.HOLD_ROOT / 'var/lib/ce-dev-stage-d/hold'
        hold.write_text('hold')
        calls = []
        for action in ('stop', 'start', 'restart'):
            with self.subTest(action=action), self.assertRaises(stage_d.StageDHoldError):
                w.unit(action, runner=lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])

        # Hold appearing inside window capture refuses before systemctl runner.
        hold.unlink()
        handle = {'id': 'win-000000000001', 'invocation': 'inv-1', 'digest': 'd' * 64, 'path': '/tmp/intent.json'}

        def capture_and_hold():
            hold.write_bytes(b'')
            return handle

        with patch.object(w, 'service_state', return_value=('up', {'InvocationID': 'inv-1'})), \
                patch.object(w, 'sealed', return_value=True), \
                patch.object(w, 'stopped') as stopped_fn:
            with self.assertRaises(stage_d.StageDHoldError):
                w.unit('stop', runner=lambda *a, **k: calls.append(a), window=capture_and_hold)
        self.assertEqual(calls, [])
        stopped_fn.assert_not_called()


class BootResume660Tests(unittest.TestCase):
    """Mocked regression tests for #660 boot resume from role records."""

    PRIOR_BOOT = '11111111-1111-4111-8111-111111111111'
    CURRENT_BOOT = '22222222-2222-4222-8222-222222222222'

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.store_root = self.tmp / 'admin'
        self.store_root.mkdir(mode=0o700)
        self.store = st.Store(self.store_root, self.tmp / 'anchor/instance')
        self.store.init()
        self.store.update_state(lambda s: s.update(mode='normal', epoch=3, setup={'at': 1}))
        self.manifest_root = self.store_root / 'orca-resume'
        self.manifest_root.mkdir(mode=0o700)
        self.stack.enter_context(patch.object(resume_module, '_OWNER_UID', os.getuid()))
        self.stack.enter_context(patch.object(
            resume_module, '_directory',
            side_effect=lambda root, *, owner=None: os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC),
        ))
        self.stack.enter_context(patch.object(st, 'boot_id', return_value=self.CURRENT_BOOT))
        self.stack.enter_context(patch('ce_stage_d.assert_no_hold'))
        self.stack.enter_context(patch('ce_orca_update.management', return_value=contextlib.nullcontext()))
        self.stack.enter_context(patch.object(self.store, 'foreign', return_value=False))
        self.stack.enter_context(patch('ce_coordinator_launch.scan_folder_analyst_records', return_value={
            'ok': True, 'records': [], 'errors': []}))
        self.stack.enter_context(patch('ce_coordinator_launch.relink_restored_analysts', return_value={
            'ok': True, 'items': [], 'errors': []}))
        self.coordinators = self.stack.enter_context(patch(
            'ce_coordinator_launch.recover_restored_coordinators', return_value={
                'ok': True, 'state': 'ran', 'items': [], 'errors': []}))

    def _seed_role(self, role: str, project: str, *, state: str = 'running', boot_id: str | None = None,
                   terminal: str = 'term_old-1', run_id: str = 'run_old1', runtime: str = 'rt-old'):
        import ce_roles_thin as rt
        place = rt.placement(role, project)
        row = {
            'schema': rt.SCHEMA,
            'role': role,
            'project': project,
            'worktree': place['worktree'],
            'branch': place['branch'],
            'host': 'local',
            'state': state,
            'boot_id': boot_id or self.PRIOR_BOOT,
            'terminal': terminal,
            'incarnation': 'inc-old',
            'orca_runtime': runtime,
            'run': run_id,
            'run_generation': 1,
            'requested_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            'effective_route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'},
            'provider_session': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
            'requested_provider_session': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        }
        rt.RoleRecords(self.store).change(role, project, lambda r: r.update(row), create=row)
        return row

    def _write_manifest(self, ident: str, entries: list[dict], *, old_runtime: str = 'rt-old'):
        manifest = {
            'schema': resume_module.SCHEMA,
            'id': ident,
            'window': {'id': ident, 'old_runtime': old_runtime, 'boot_id': self.PRIOR_BOOT},
            'authorization': {'epoch': 3},
            'operation': 'host.orca.restart',
            'store_instance': self.store.meta()['instance'],
            'epoch': 3,
            'entries': entries,
            'notice': None,
            'captured_at': 1700000000.0,
            'ready': 'rt-new',
        }
        manifest['seal'] = st.digest([resume_module._entry_binding(row) for row in manifest['entries']])
        resume_module.save(manifest, root=self.manifest_root)
        return manifest

    def _make_adapter(self, agents_by_wt: dict[str, list[dict]] | None = None, *,
                      show_by_sid: dict[str, dict] | None = None,
                      list_error: bool = False, truncated: bool = False):
        calls = []

        class _Adapter:
            def orca(self_inner, *args, write=False, timeout=None):
                calls.append((args, write))
                if args[:2] == ('agent', 'list'):
                    if list_error:
                        return {'ok': False, 'error': 'orca_unavailable'}
                    wt_arg = args[3] if len(args) > 3 else ''
                    wt = wt_arg[5:] if wt_arg.startswith('path:') else wt_arg
                    rows = list((agents_by_wt or {}).get(wt, []))
                    return {'ok': True, 'result': {'agents': rows, 'truncated': truncated,
                                                   'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}
                if args[:2] == ('agent', 'show'):
                    sid = args[2] if len(args) > 2 else ''
                    shown = (show_by_sid or {}).get(sid)
                    if shown is not None:
                        return {'ok': True, 'result': shown}
                    return {'ok': True, 'result': {'orcaSessionId': sid, 'kind': 'terminal',
                                                   'places': [{'kind': 'terminal'}]}}
                if args[:2] == ('terminal', 'show'):
                    return {'ok': False, 'outage': False, 'code': 'terminal_handle_stale', '_meta': {'runtimeId': 'rt-new'}}
                return {'ok': True, 'result': {}}

        return _Adapter(), calls

    def _one_route(self, start):
        """No restored pane is found, so the real recovery starts each role again through `start(role, project)`."""
        import ce_roles_thin as rt

        def fence(_records, _adapter, record, **_options):
            return {'ok': True, 'code': 'fenced_session_resumed', 'record': start(record['role'], record['project'])}

        gone = {'ok': False, 'outcome': 'held', 'code': 'rebind_pane_unverified', 'message': 'no live pane'}
        return patch.multiple(rt, _reconcile_reopened=Mock(return_value=gone), fence_in_place_standing_role=fence,
                              _refresh_lead_sidebar=lambda _adapter, result, **_: result)

    def _proved_readback(self):
        """Per-test readback helper for mock-lifecycle BootResume660Tests (approved edit #5, msg_77a98fbb8939)."""
        import ce_roles_thin as rt

        def _fake_readback(_adapter, record, *, proc=None):
            if (isinstance(record, dict)
                    and record.get('state') == 'running'
                    and record.get('boot_id') == self.CURRENT_BOOT
                    and record.get('terminal')
                    and record.get('run')):
                return {
                    'fenced': True,
                    'associated': True,
                    'terminal': record['terminal'],
                    'run': record['run'],
                }
            return {
                'fenced': False,
                'associated': False,
                'unproved': {'code': 'role_record_unsettled', 'message': 'Unproved mocked standing role.'},
            }

        return patch.object(rt, 'standing_role_readback', side_effect=_fake_readback)

    def test_empty_manifest_reboot_resumes_director_and_leads_then_the_coordinators(self):
        import ce_roles_thin as rt
        self._seed_role('director', 'os', terminal='term_dir-old', run_id='run_dir')
        self._seed_role('lead', 'demo', terminal='term_lead-old', run_id='run_lead')

        adapter, calls = self._make_adapter()

        def start(role, project):
            return rt.RoleRecords(self.store).change(
                role, project,
                lambda r: r.update(
                    boot_id=self.CURRENT_BOOT,
                    terminal=f'term_{role}-{project}-new',
                    runtime_history=[{'prior': {'terminal': r['terminal'], 'boot_id': self.PRIOR_BOOT, 'orca_runtime': 'rt-old'}}],
                ),
            )

        with self._one_route(start), \
                self._proved_readback():
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )

        self.assertEqual(out['status'], 'completed')
        self.assertEqual(out['trigger'], 'empty')
        # Director resumed before lead.
        self.assertEqual([(r['role'], r['project']) for r in out['resumed']],
                         [('director', 'os'), ('lead', 'demo')])
        self.assertEqual(out['owed'], [])
        self.coordinators.assert_called_once()      # They have one way back of their own.
        self.assertFalse(any(write for _, write in calls))
        self.assertIsNone(rt.RoleRecords(self.store).get('lead', 'orphan-proj', include_unstarted=True))
        # Second pass on same boot is idempotent (already_ran).
        second = resume_module.resume_boot_owed(
            self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
        )
        self.assertEqual(second['status'], 'already_ran')

    def test_bindingless_manifest_reboot_resumes_director_and_leads_and_settles_deferred(self):
        import ce_roles_thin as rt
        self._seed_role('director', 'os', terminal='term_dir-old', run_id='run_dir')
        self._seed_role('lead', 'demo', terminal='term_lead-old', run_id='run_lead')

        entries = [
            {
                'id': 'e1', 'handle': 'term_dir-old', 'incarnation': 'inc-old', 'title': 'Director',
                'worktree': None, 'project': None, 'kind': 'agent', 'agent': None, 'model': None,
                'effort': None, 'session': None, 'session_file': None, 'process': None,
                'binding': {}, 'provider_flags': [], 'reference': 'ref-1',
                'state': 'held', 'reason': 'activation_unverified',
            },
            {
                'id': 'e2', 'handle': 'term_lead-old', 'incarnation': 'inc-old', 'title': 'Lead demo',
                'worktree': None, 'project': None, 'kind': 'agent', 'agent': None, 'model': None,
                'effort': None, 'session': None, 'session_file': None, 'process': None,
                'binding': {}, 'provider_flags': [], 'reference': 'ref-2',
                'state': 'held', 'reason': 'activation_unverified',
            },
        ]
        self._write_manifest('win-000000000001', entries)
        before, = resume_module._manifests(self.manifest_root)
        self.assertEqual(len(resume_module._deferred_from(resume_module._manifests(self.manifest_root), self.manifest_root, store=self.store)), 2)

        adapter, _ = self._make_adapter()

        def start(role, project):
            return rt.RoleRecords(self.store).change(
                role, project,
                lambda r: r.update(
                    boot_id=self.CURRENT_BOOT,
                    terminal=f'term_{role}-new',
                    runtime_history=[{'prior': {'terminal': r['terminal'], 'boot_id': self.PRIOR_BOOT, 'orca_runtime': 'rt-old'}}],
                ),
            )

        with self._one_route(start), \
                self._proved_readback():
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )

        self.assertEqual(out['status'], 'completed')
        self.assertEqual(out['trigger'], 'bindingless')
        self.assertEqual(len(out['resumed']), 2)
        # What the stop captured stays as it was sealed; only the outcome of each entry is added.
        after, = resume_module._manifests(self.manifest_root)
        self.assertEqual(after['seal'], before['seal'])
        self.assertEqual([(row['state'], row['recovered_handle']) for row in after['entries']],
                         [('verified', 'term_director-new'), ('verified', 'term_lead-new')])
        # Both bindingless pre-boot entries are now settled by the resumed standing roles.
        self.assertEqual(resume_module._deferred_from(resume_module._manifests(self.manifest_root), self.manifest_root, store=self.store), [])

    def test_sleeping_or_restored_session_in_agent_list_holds_without_launching_beside_it(self):
        import ce_roles_thin as rt
        row = self._seed_role('lead', 'demo', terminal='term_lead-old', run_id='run_lead')
        sleeping_row = {
            'orcaSessionId': 'sess-asleep-1',
            'kind': 'terminal',
            'agent': 'claude',
            'state': 'done',
            'worktreeId': 'repo-1::' + row['worktree'],
            'hostId': 'local',
            'title': 'Lead demo',
        }
        adapter, calls = self._make_adapter(agents_by_wt={row['worktree']: [sleeping_row]})
        bring_back_called = []
        gone = {'ok': False, 'outcome': 'held', 'code': 'rebind_pane_unverified', 'message': 'asleep'}

        with patch.multiple(rt, _reconcile_reopened=Mock(return_value=gone), settled_standing_role=Mock(return_value=True),
                               _bring_back_session=Mock(return_value=row['provider_session']),
                               recovery_inventory=Mock(return_value=([], 'rt-new')), _fence_pane=Mock(return_value=None),
                               _prove_session_absent=Mock(return_value=True),
                               _launch_role=lambda *args, **_: bring_back_called.append(args) or row):
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )

        self.assertEqual(out['status'], 'completed')
        self.assertEqual(out['resumed'], [])
        self.assertEqual(bring_back_called, [])
        self.assertEqual(len(out['owed']), 1)
        self.assertEqual(out['owed'][0]['code'], 'restored_session_present')
        self.assertIn('sess-asleep-1', out['owed'][0]['message'])
        self.assertTrue(any(args[:2] == ('agent', 'list') for args, _ in calls))
        self.assertFalse(any(write for _, write in calls))

        # Truncated or unreadable agent list fails closed without launching.
        bad_adapter, _ = self._make_adapter(truncated=True)
        with self.assertRaises(rt.RoleProblem) as ctx:
            resume_module.check_no_restored_role_session(bad_adapter, row['worktree'])
        self.assertEqual(ctx.exception.code, 'restored_session_check_unverified')

        err_adapter, _ = self._make_adapter(list_error=True)
        with self.assertRaises(rt.RoleProblem) as ctx_err:
            resume_module.check_no_restored_role_session(err_adapter, row['worktree'])
        self.assertEqual(ctx_err.exception.code, 'restored_session_check_unverified')

        # Proven-dead sidebar row (done + empty places via #883 helper) does NOT block bring-back.
        dead_adapter, _ = self._make_adapter(
            agents_by_wt={row['worktree']: [sleeping_row]},
            show_by_sid={'sess-asleep-1': {'orcaSessionId': 'sess-asleep-1', 'kind': 'terminal', 'places': []}},
        )
        resume_module.check_no_restored_role_session(dead_adapter, row['worktree'])

    def test_a_back_seat_is_only_read_and_a_parked_one_is_left_alone_also_beside_a_bound_manifest(self):
        import ce_roles_thin as rt
        # One seat already BACK on current boot, one parked from prior boot.
        self._seed_role('director', 'os', state='running', boot_id=self.CURRENT_BOOT, terminal='term_dir-back')
        self._seed_role('lead', 'demo', state='parked', boot_id=self.PRIOR_BOOT, terminal='term_lead-parked')
        adapter, calls = self._make_adapter()
        live = {'ok': True, 'code': 'reconciled_live'}
        lifecycle_called = []

        def read_only(records, _adapter, row, _place, **_options):
            return dict(live, record=row)

        with patch.object(rt, 'lifecycle', side_effect=lambda *a, **k: lifecycle_called.append(a)), \
                patch.object(rt, '_reconcile_reopened', side_effect=read_only), self._proved_readback():
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )

        self.assertEqual(out['status'], 'completed')
        self.assertEqual(lifecycle_called, [])
        self.assertEqual([(row['role'], row['code']) for row in out['resumed']], [('director', 'reconciled_live')])
        self.assertFalse(any(write for _, write in calls))
        reasons = {(s['role'], s['project']): s['reason'] for s in out['skipped']}
        self.assertEqual(reasons, {('lead', 'demo'): 'parked'})

        # A manifest with a bound entry changes nothing in that: every seat is looked at from its own record.
        bound_entry = {
            'id': 'b1', 'handle': 'term_dir-old', 'incarnation': 'inc-old', 'title': 'Director',
            'worktree': '/home/j3w1/worktrees/os/director', 'project': 'os',
            'kind': 'director', 'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
            'session': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'session_file': None, 'process': None,
            'binding': {'project': 'os', 'route': {'agent': 'claude'}}, 'provider_flags': [],
            'reference': 'ref-b1', 'state': 'held', 'reason': 'activation_unverified',
        }
        self._write_manifest('win-000000000002', [bound_entry])
        with patch.object(rt, '_reconcile_reopened', side_effect=read_only), self._proved_readback():
            bound_out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, retry=True, use_management_lock=False,
            )
        self.assertEqual((bound_out['status'], bound_out['trigger']), ('completed', 'bound'))
        self.assertEqual([(row['role'], row['code']) for row in bound_out['resumed']], [('director', 'reconciled_live')])
        self.assertFalse(any(write for _, write in calls))

    def test_cross_boot_adoption_via_real_reconcile_updates_boot_id_and_prior_history(self):
        import ce_roles_thin as rt
        row = self._seed_role('lead', 'demo', terminal='term_lead-old', run_id='run_lead', runtime='rt-old')
        new_pane = {
            'handle': 'term_lead-restored',
            'incarnationId': 'inc-new',
            'worktreePath': row['worktree'],
            'worktreeId': 'repo-1::' + row['worktree'],
            'tabId': 'tab-1',
            'leafId': 'leaf-1',
            'ptyId': 'pty-1',
            'executionHostId': 'local',
            'connected': True,
            'orphaned': False,
            'agentIdentity': 'claude',
            'title': 'Lead demo',
        }
        adapter, calls = self._make_adapter()
        proc_info = {'pid': 9999, 'start_ticks': 12345}

        with patch.object(rt, '_rebind_inventory', return_value=({'term_lead-restored': new_pane}, 'rt-new')), \
                patch.object(rt, '_only_listed_role_tab', return_value=True), \
                patch.object(rt, '_rebind_endpoint', return_value='inst-1'), \
                patch.object(rt, '_rebind_prior_exited', side_effect=AssertionError('must not inspect /proc for prior boot')), \
                patch.object(rt, '_reopened_provider', return_value=(proc_info, ['claude', '--resume', row['provider_session']])), \
                patch.object(rt, '_rebind_provider_route', return_value=None), \
                patch.object(rt, '_rebind_run', return_value=2), \
                patch.object(rt, '_sidebar_best_effort', return_value=None), \
                patch.object(rt, '_lead_parent_best_effort', return_value=None), \
                self._proved_readback():
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )

        self.assertEqual(out['status'], 'completed')
        self.assertEqual(out['owed'], [])
        self.assertEqual(len(out['resumed']), 1)
        self.assertEqual(out['resumed'][0]['code'], 'reconciled_rebound')
        self.assertEqual(out['resumed'][0]['terminal'], 'term_lead-restored')
        updated = rt.RoleRecords(self.store).get('lead', 'demo', include_unstarted=True)
        self.assertEqual(updated['boot_id'], self.CURRENT_BOOT)
        self.assertEqual(updated['terminal'], 'term_lead-restored')
        self.assertEqual(updated['orca_runtime'], 'rt-new')
        self.assertTrue(any('prior' in h and h['prior'].get('terminal') == 'term_lead-old'
                            for h in updated.get('runtime_history') or ()))

    def test_settled_historical_bound_manifest_does_not_block_cold_reboot(self):
        import ce_roles_thin as rt
        self._seed_role('director', 'os', terminal='term_dir-old', run_id='run_dir')
        settled_entry = {
            'id': 's1', 'handle': 'term_dir-prev', 'incarnation': 'inc-prev', 'title': 'Director',
            'worktree': '/home/j3w1/worktrees/os/director', 'project': 'os',
            'kind': 'director', 'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium',
            'session': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'session_file': None, 'process': None,
            'binding': {'project': 'os', 'route': {'agent': 'claude'}}, 'provider_flags': [],
            'reference': 'ref-s1', 'state': 'verified', 'reason': None,
        }
        manifest = self._write_manifest('win-000000000003', [settled_entry])
        self.assertFalse(resume_module.owed(manifest))
        self.assertEqual(resume_module.manifest_binding_state([manifest]), 'empty')

        adapter, _ = self._make_adapter()

        def start(role, project):
            return rt.RoleRecords(self.store).change(
                role, project,
                lambda r: r.update(boot_id=self.CURRENT_BOOT, terminal='term_dir-new'),
            )

        with self._one_route(start), \
                self._proved_readback():
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )
        self.assertEqual(out['status'], 'completed')
        self.assertEqual(out['trigger'], 'empty')
        self.assertEqual(len(out['resumed']), 1)

    def test_empty_manifest_reboot_holds_role_in_owed_when_readback_unproved(self):
        import ce_roles_thin as rt
        self._seed_role('director', 'os', terminal='term_dir-old', run_id='run_dir')
        self._seed_role('lead', 'demo', terminal='term_lead-old', run_id='run_lead')
        adapter, _ = self._make_adapter()

        def start(role, project):
            return rt.RoleRecords(self.store).change(
                role, project,
                lambda r: r.update(
                    boot_id=self.CURRENT_BOOT,
                    terminal=f'term_{role}-{project}-new',
                    runtime_history=[{'prior': {'terminal': r['terminal'], 'boot_id': self.PRIOR_BOOT, 'orca_runtime': 'rt-old'}}],
                ),
            )

        with self._one_route(start):
            out = resume_module.resume_boot_owed(
                self.store, native=adapter, manifest_root=self.manifest_root, use_management_lock=False,
            )

        self.assertEqual(out['resumed'], [])
        self.assertEqual([(r['role'], r['project']) for r in out['owed']],
                         [('director', 'os'), ('lead', 'demo')])
        self.assertTrue(all(r['code'] == 'role_record_unsettled' for r in out['owed']))


if __name__ == '__main__':
    unittest.main()
