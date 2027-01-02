"""OM Hermes recovery under the administrator (#62 PoD#23, ledger D4).

A restore proves search and lineage on the decrypted candidate before it replaces anything and
again on the result, validates the plaintext against the manifest, keeps old schedules and queued
deliveries as data, moves the administrator's epoch, and imports what the owner decrypted on laptop-1
through a transport key that never outlives its import. The session databases carry the real
schema subset of the pinned Hermes (hermes_state_common.py, v2026.9.24), read from its source and
never imported. age runs for real, with throwaway identities made here: never a real one."""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import om_hermes_paths as hp
import om_hermes_preserve as pr
import om_hermes_state as st
from test_hermes_preserve import NoAdmin, PreserveRepoCase

AGE = bool(shutil.which('age') and shutil.which('age-keygen') and shutil.which('zstd'))
REAL_SEAL = st.seal
REAL_COPYFILE = shutil.copyfile

#: The real schema subset: sessions with their lineage, messages, the state_meta markers, and the
#: v23+ external-content FTS5 index read through its stable projection view, with Hermes's insert
#: trigger (hermes_state_common.SCHEMA_SQL and FTS_SQL).
SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT, parent_session_id TEXT,
    started_at REAL NOT NULL, ended_at REAL, end_reason TEXT, message_count INTEGER DEFAULT 0,
    FOREIGN KEY (parent_session_id) REFERENCES sessions(id));
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL, content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, compacted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX idx_sessions_parent ON sessions(parent_session_id);
CREATE VIEW messages_fts_src AS SELECT id,
    CASE WHEN role = 'tool' THEN substr(COALESCE(content, ''), 1, 8192) ELSE content END AS content, tool_name, tool_calls
    FROM messages;
CREATE VIRTUAL TABLE messages_fts USING fts5(content, tool_name, tool_calls, content='messages_fts_src', content_rowid='id');
CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages
WHEN (new.id > COALESCE((SELECT CAST(value AS INTEGER) FROM state_meta WHERE key = 'fts_rebuild_high_water'), -1)
   OR new.id <= COALESCE((SELECT CAST(value AS INTEGER) FROM state_meta WHERE key = 'fts_rebuild_progress'), -1))
BEGIN
    INSERT INTO messages_fts(rowid, content, tool_name, tool_calls) VALUES (new.id,
        CASE WHEN new.role = 'tool' THEN substr(COALESCE(new.content, ''), 1, 8192) ELSE new.content END,
        new.tool_name, new.tool_calls);
END;
"""
#: The pre-v23 inline layout Hermes keeps searching until `hermes db optimize` (LEGACY_FTS_SQL).
LEGACY = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, parent_session_id TEXT, started_at REAL NOT NULL);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL NOT NULL);
CREATE VIRTUAL TABLE messages_fts USING fts5(content);
CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, COALESCE(new.content, '') || ' '
        || COALESCE(new.tool_name, '') || ' ' || COALESCE(new.tool_calls, ''));
END;
"""
#: A compaction chain three deep, a branch, and an unrelated session.
SESSIONS = (('s-root', 'telegram', None), ('s-compact-1', 'telegram', 's-root'), ('s-compact-2', 'telegram', 's-compact-1'),
            ('s-branch', 'cli', 's-root'), ('s-other', 'cli', None))
WORDS = ('Zanzibarian', 'lighthouse', 'preservation', 'spreadsheet', 'migration', 'quarterly', 'dashboard')


def messages(n=30):
    """User, assistant and tool turns spread over the sessions; each user and assistant turn has a
    distinctive word, sentinel text and some non-ASCII prose."""
    rows = []
    for i in range(n):
        session = SESSIONS[i % len(SESSIONS)][0]
        role = ('user', 'assistant', 'tool')[i % 3]
        text = ('Turn ' + str(i) + ': the ' + WORDS[i % len(WORDS)] + str(i) + ' plan, naïve café notes, '
                'OM-SENTINEL-TRANSCRIPT-' + str(i))
        rows.append((session, role, text, None, 'terminal' if role == 'tool' else None, float(i)))
    return rows


def session_db(path, schema=SCHEMA, rows=None):
    con = sqlite3.connect(path)
    con.executescript(schema)
    if schema is SCHEMA:
        con.executemany('INSERT INTO sessions(id, source, parent_session_id, started_at) VALUES (?,?,?,?)',
                        [(s, src, p, float(n)) for n, (s, src, p) in enumerate(SESSIONS)])
    else:
        con.executemany('INSERT INTO sessions VALUES (?,?,?,?)', [(s, src, p, float(n)) for n, (s, src, p) in enumerate(SESSIONS)])
    con.executemany('INSERT INTO messages(session_id, role, content, tool_calls, tool_name, timestamp) VALUES (?,?,?,?,?,?)',
                    messages() if rows is None else rows)
    con.commit()
    con.close()
    return path


def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


class ProbeTests(unittest.TestCase):
    """D4: search and lineage, measured on the data with queries read from the data."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.db = session_db(pathlib.Path(self.t.name) / 'state.db')

    def tearDown(self):
        self.t.cleanup()

    def sql(self, *statements):
        con = sqlite3.connect(self.db)
        for s in statements:
            con.execute(*s) if isinstance(s, tuple) else con.execute(s)
        con.commit()
        con.close()

    def test_known_rows_come_back_and_the_lineage_holds(self):
        probe = st.search_probe(self.db)
        self.assertEqual(len(probe['probed']), st.PROBE_SAMPLES)
        self.assertEqual(probe['found'], st.PROBE_SAMPLES)
        self.assertEqual((probe['sessions'], probe['children'], probe['max_depth'], probe['messages'], probe['searchable']),
                         (5, 3, 3, 30, 20))
        self.assertEqual(probe['index'], 'stored')
        self.assertEqual(st.search_probe(self.db), probe, 'deterministic: the same queries, the same answer')
        text = json.dumps(probe)
        for word in ('Zanzibarian', 'lighthouse', 'SENTINEL', 'naïve', 's-root'):
            self.assertNotIn(word, text, 'nothing of a message or a session id leaves the probe')

    def test_a_word_that_touches_a_combining_accent_is_never_the_query_word(self):
        # SQLite keeps "cafe", its accent and "table" as one word, so a search for "table" alone finds nothing.
        self.assertEqual(st.probe_word('cafe\u0301table fine'), 'fine')
        self.assertIsNone(st.probe_word('cafe\u0301table ok'))
        with tempfile.TemporaryDirectory() as t:
            db = session_db(pathlib.Path(t) / 'state.db', rows=[('s-root', 'user', 'cafe\u0301table ' + word, None, None, 1.0)
                                                                for word in ('ok', 'fine')])
            self.assertEqual(st.search_probe(db)['found'], 1)

    def test_the_samples_spread_over_the_whole_history(self):
        probe = st.search_probe(self.db)
        con = sqlite3.connect(self.db)
        ids = [r[0] for r in con.execute("SELECT id FROM messages WHERE role IN ('user', 'assistant') ORDER BY id")]
        con.close()
        self.assertEqual((probe['probed'][0], probe['probed'][-1]), (ids[0], ids[-1]), 'the oldest and the newest')

    def test_a_message_the_index_lost_is_named(self):
        lost = st.search_probe(self.db)['probed'][2]
        self.sql(("INSERT INTO messages_fts(messages_fts, rowid, content, tool_name, tool_calls) "
                  "SELECT 'delete', id, content, tool_name, tool_calls FROM messages_fts_src WHERE id = ?", (lost,)))
        with self.assertRaisesRegex(ValueError, r'search did not return 1 of 5 known messages .*ids ' + str(lost)):
            st.search_probe(self.db)

    def test_a_broken_lineage_is_refused(self):
        for name, statements, reason in (
                ('a missing parent', ["UPDATE sessions SET parent_session_id = 'gone' WHERE id = 's-branch'"],
                 'name a parent session that does not exist'),
                ('a loop', ["UPDATE sessions SET parent_session_id = 's-compact-2' WHERE id = 's-root'"], 'loops'),
                ('a message without its session', ["INSERT INTO messages(session_id, role, content, timestamp) "
                                                    "VALUES ('nowhere', 'user', 'orphan text', 99)"], 'belong to no session')):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                self.sql(*statements)
                with self.assertRaisesRegex(ValueError, reason):
                    st.search_probe(self.db)

    def unindexed_newest(self):
        """Hermes's fail-open: triggers dropped, rows written after it are not in the index."""
        self.sql('DROP TRIGGER messages_fts_insert',
                 "INSERT INTO messages(session_id, role, content, timestamp) VALUES ('s-other', 'user', "
                 "'written while the index was detached: Quixotically', 100)")

    def test_an_index_with_a_gap_fails_unless_hermes_marked_it_for_rebuild(self):
        self.unindexed_newest()
        with self.assertRaisesRegex(ValueError, 'search did not return'):
            st.search_probe(self.db)
        self.sql("INSERT INTO state_meta VALUES ('fts_stale', '1')")
        before = digest(self.db)
        probe = st.search_probe(self.db)
        self.assertEqual((probe['index'], probe['found']), ('rebuilt', st.PROBE_SAMPLES))
        self.assertEqual(digest(self.db), before, 'the rebuild happens in a scratch copy, never in the candidate')

    def test_a_rebuild_in_progress_is_finished_in_a_scratch_copy(self):
        self.tearDown()
        self.t = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.t.name) / 'state.db'
        con = sqlite3.connect(self.db)
        con.executescript(SCHEMA)
        con.executemany('INSERT INTO state_meta VALUES (?, ?)', [('fts_rebuild_high_water', '20'), ('fts_rebuild_progress', '8')])
        con.commit()
        con.close()
        session_db_rows(self.db)
        probe = st.search_probe(self.db)
        self.assertEqual((probe['index'], probe['found']), ('rebuilt', st.PROBE_SAMPLES))

    def test_the_legacy_inline_index_is_searched_too(self):
        self.tearDown()
        self.t = tempfile.TemporaryDirectory()
        self.db = session_db(pathlib.Path(self.t.name) / 'state.db', schema=LEGACY)
        probe = st.search_probe(self.db)
        self.assertEqual((probe['found'], probe['max_depth']), (st.PROBE_SAMPLES, 3))

    def test_a_database_hermes_could_not_search_is_refused(self):
        self.sql('DROP TABLE messages_fts')
        with self.assertRaisesRegex(ValueError, 'has no messages_fts'):
            st.search_probe(self.db)

    def test_an_empty_history_proves_its_lineage_and_searches_nothing(self):
        self.tearDown()
        self.t = tempfile.TemporaryDirectory()
        self.db = session_db(pathlib.Path(self.t.name) / 'state.db', rows=[])
        probe = st.search_probe(self.db)
        self.assertEqual((probe['messages'], probe['searchable'], probe['probed'], probe['found']), (0, 0, [], 0))

    def test_the_query_word_is_cut_where_unicode61_cuts(self):
        cases = {'a naïve approach': 'approach', 'snake_case_identifier': 'identifier', 'ab cd': None,
                 '日本語のテキスト and words': 'words', 'x' * (st.PROBE_TEXT + 5): None, 'tie1 tie2': 'tie1',
                 'résumé résumés': None, 'path/to/somewhere.txt': 'somewhere', None: None}
        con = sqlite3.connect(':memory:')
        self.addCleanup(con.close)
        con.execute('CREATE VIRTUAL TABLE t USING fts5(content)')
        for text, want in cases.items():
            with self.subTest(text=str(text)[:30]):
                word = st.probe_word(text)
                self.assertEqual(word, want)
                if word:
                    con.execute('DELETE FROM t')
                    con.execute('INSERT INTO t VALUES (?)', (text,))
                    self.assertTrue(con.execute('SELECT 1 FROM t WHERE t MATCH ?', ('"' + word + '"',)).fetchone(),
                                    'SQLite itself finds the row for the word')


def session_db_rows(path):
    con = sqlite3.connect(path)
    con.executemany('INSERT INTO sessions(id, source, parent_session_id, started_at) VALUES (?,?,?,?)',
                    [(s, src, p, float(n)) for n, (s, src, p) in enumerate(SESSIONS)])
    con.executemany('INSERT INTO messages(session_id, role, content, tool_calls, tool_name, timestamp) VALUES (?,?,?,?,?,?)',
                    messages())
    con.commit()
    con.close()


def keypair(folder, name):
    """A throwaway age identity made for this test, and its recipient."""
    path = pathlib.Path(folder) / name
    subprocess.run([*hp.classic_age_keygen(), '-o', str(path)], capture_output=True, check=True)
    recipient = subprocess.run(['age-keygen', '-y', str(path)], capture_output=True, text=True, check=True).stdout.strip()
    identity = next(line for line in path.read_text().splitlines() if line.startswith('AGE-SECRET-KEY-'))
    return identity, recipient


JOBS = {'jobs': [{'id': 'daily-brief', 'schedule': {'kind': 'cron', 'expr': '0 7 * * *'}},
                 {'id': 'weekly', 'schedule': {'kind': 'interval', 'seconds': 604800}}]}


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the real decryption tests')
class RecoveryRepoCase(PreserveRepoCase):
    """The preservation repository fixture with real age to a throwaway owner identity, and a Hermes
    home whose state.db carries the real schema subset, old cron jobs and a queued delivery."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._published = pathlib.Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        # Build the identical, real encrypted publication once. Each test gets independent bytes,
        # including the Git/LFS objects, home and throwaway key; none writes to this template.
        seed = RecoveryRepoCase()
        seed._bare_template = cls._bare_template
        seed.setUp()
        try:
            seed.assertEqual(seed.preserve(), 0)
            cls._revision = seed.remote('rev-parse', 'main').strip()
            fetched = seed.fetched(cls._revision)
            # Client and receiving Git maintenance ran in the foreground before copying.
            for repo in (seed.bare, pr.REPO_DIR, fetched):
                seed.assertEqual(list(repo.rglob('*.lock')), [])
            for name, source in (('remote.git', seed.bare), ('hermes', seed.home), ('fetched', fetched)):
                shutil.copytree(source, cls._published / name)
            shutil.copyfile(seed.base / 'owner.key', cls._published / 'owner.key')
            cls._owner, cls._settings = seed.owner, dict(seed.settings)
        finally:
            seed.tearDown()

    def make_home(self):
        super().make_home()
        (self.home / 'state.db').unlink()
        session_db(self.home / 'state.db')
        (self.home / 'cron').mkdir()
        (self.home / 'cron/jobs.json').write_text(json.dumps(JOBS))
        con = sqlite3.connect(self.home / 'cron/deliveries.db')
        con.execute('CREATE TABLE deliveries (id TEXT, state TEXT, payload TEXT)')
        con.execute("INSERT INTO deliveries VALUES ('d1', 'queued', 'old brief')")
        con.commit()
        con.close()

    def setUp(self):
        super().setUp()
        e = self.stack.enter_context
        lfs_config = pr.lfs_config
        e(patch.object(pr, 'lfs_config', side_effect=lambda repo: [*lfs_config(repo),
            '-c', 'maintenance.autoDetach=false', '-c', 'gc.autoDetach=false']))
        e(patch.object(st, 'seal', side_effect=REAL_SEAL))
        e(patch.object(st, 'RESTORE_TMP', self.base / 'unit-tmp/om-hermes-restore'))
        (self.base / 'unit-tmp').mkdir()
        if hasattr(type(self), '_published'):
            for name, target in (('remote.git', self.bare), ('hermes', self.home)):
                shutil.rmtree(target)
                shutil.copytree(self._published / name, target)
            shutil.copyfile(self._published / 'owner.key', self.base / 'owner.key')
            self.owner, self.settings = self._owner, dict(self._settings)
        else:                                   # the class fixture's one real capture/publication
            for name in ('maintenance.autoDetach', 'gc.autoDetach'):
                subprocess.run(['git', '--git-dir', str(self.bare), 'config', name, 'false'],
                               env=pr.git_env(), check=True, capture_output=True)
            self.owner, recipient = keypair(self.base, 'owner.key')
            self.settings = dict(self.settings, age_recipient=recipient)

    def published(self):
        return self._revision

    def fetched(self, revision):
        """An independent copy of the class fixture's real fetch, with every LFS object."""
        if hasattr(type(self), '_published'):
            self.assertEqual(revision, self._revision)
            clone = self.base / ('fetched-' + os.urandom(4).hex())
            # Faults injected into restore's copyfile must reach restore, after a valid candidate exists.
            return pathlib.Path(shutil.copytree(self._published / 'fetched', clone, copy_function=REAL_COPYFILE))
        return pr.fetch_revision('j3w1/private-state', revision)

    def encrypt(self, plain, recipient=None):
        z = subprocess.run(['zstd', '-q', '-c'], input=plain, capture_output=True, check=True).stdout
        return subprocess.run(['age', '-r', recipient or self.settings['age_recipient']], input=z, capture_output=True,
                              check=True).stdout

    def older(self):
        """The published copy in format version 2, as 0.6.634 and earlier wrote it: readable files, one component per
        database, and names in the manifest. Only its restore still exists."""
        clone, plain = self.fetched(self.published()), {}
        manifest = json.loads((clone / 'manifest.json').read_text())
        for name, c in manifest['components'].items():
            data = subprocess.run(['age', '-d', '-i', str(self.base / 'owner.key'), str(clone / c['file'])], capture_output=True,
                                  check=True).stdout
            data = subprocess.run(['zstd', '-q', '-d', '-c'], input=data, capture_output=True, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                plain[name] = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.name != st.LINKS}
            (clone / c['file']).unlink()
        groups = {'sessions': plain['sessions'], 'supporting': plain['supporting'],
                  **{'db-' + rel.replace('/', '__'): {rel: data} for rel, data in plain['databases'].items()}}
        rows = []
        for rel, data in plain['personal'].items():
            path = clone / 'readable' / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            rows.append({'path': rel, 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)})
        manifest.update(schema_version=2, layout='readable/ + payload/*.tar.zst.age (Git LFS)', readable=rows, reconstructible=[],
                        stock_earlier=[], excluded=[], links=[],
                        components={name: {'file': 'payload/' + name + '.tar.zst.age'} for name, files in groups.items() if files})
        (clone / 'manifest.json').write_text(json.dumps(manifest))
        for name in manifest['components']:
            self.forge(clone, name, groups[name])
        manifest = json.loads((clone / 'manifest.json').read_text())
        for name, c in manifest['components'].items():
            if name.startswith('db-'):
                rel = next(iter(groups[name]))
                c.update(paths=[rel], digest='rows:' + st.db_digest(self.base / 'forge' / rel))
                c.pop('files')
        (clone / 'manifest.json').write_text(json.dumps(manifest))
        self.assertEqual(pr.manifest_problem(manifest), 'older schema_version 2')
        return clone

    def forge(self, clone, name, members, files=None):
        """Replace one component by other plaintext, with a manifest that matches it, as someone
        holding the deploy key and the public recipient could."""
        paths = []
        for rel, data in members.items():
            path = self.base / 'forge' / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            paths.append((rel, path))
        plain = st.tar_bytes(paths)
        manifest = json.loads((clone / 'manifest.json').read_text())
        entry = manifest['components'][name]
        entry['digest'] = 'tar:' + hashlib.sha256(plain).hexdigest()
        entry['files'] = len(members) if files is None else files
        (clone / 'manifest.json').write_text(json.dumps(manifest))
        (clone / entry['file']).write_bytes(self.encrypt(plain))


class PlainTests(RecoveryRepoCase):
    """validate_plain and validate_readable: the decrypted state is exactly what the manifest recorded."""

    def apply_with_fixture_capture(self):
        import om_hermes_update as upd
        branch = self.settings['branch']
        head = pr.remote_head('j3w1/private-state', branch)
        with patch.object(upd, 'management', side_effect=contextlib.nullcontext), \
             patch.object(upd, 'chats', return_value=[]), \
             patch.object(pr, 'capture', side_effect=st.capture):
            return pr.apply(self.settings, {'remote_head': head})

    def test_interrupted_first_publication_cannot_supply_reuse_proof(self):
        self.settings = dict(self.settings, branch='first-backup')
        real_git, real_atomic = pr.git, pr.atomic

        def interrupt_before_add(repo, cwd, *args, **kwargs):
            if args == ('add', '-u'):
                raise KeyboardInterrupt
            return real_git(repo, cwd, *args, **kwargs)

        def interrupt_before_manifest(path, *args, **kwargs):
            if path == pr.REPO_DIR / 'manifest.json':
                raise KeyboardInterrupt
            return real_atomic(path, *args, **kwargs)

        # A process that exits before cleanup leaves both the manifest and ciphertext untracked.
        with patch.object(pr, 'reset_checkout'), patch.object(pr, 'git', side_effect=interrupt_before_add):
            with self.assertRaises(KeyboardInterrupt):
                self.apply_with_fixture_capture()
        original_recipient = self.settings['age_recipient']
        _, recipient = keypair(self.base, 'other.key')
        self.settings = dict(self.settings, age_recipient=recipient)
        # The next interrupted write replaces the ciphertext, leaving the prior manifest.
        with patch.object(pr, 'reset_checkout'), patch.object(pr, 'atomic', side_effect=interrupt_before_manifest):
            with self.assertRaises(KeyboardInterrupt):
                self.apply_with_fixture_capture()
        self.assertIsNone(pr.remote_head('j3w1/private-state', 'first-backup'))
        self.settings = dict(self.settings, age_recipient=original_recipient)
        (self.home / 'sessions/saved/a.json').write_text('{"title": "after interruption"}')
        self.assertEqual(self.apply_with_fixture_capture(), 0)
        revision = pr.remote_head('j3w1/private-state', 'first-backup')
        clone = pr.fetch_revision('j3w1/private-state', revision)
        manifest = json.loads((clone / 'manifest.json').read_text())
        self.assertGreater(st.read_copy(clone, self.owner)['files'], len(manifest['components']))

    def test_a_pending_snapshot_rechecks_the_current_storage_cap(self):
        _, recipient = keypair(self.base, 'other.key')
        self.settings = dict(self.settings, age_recipient=recipient)
        path = self.bare / 'lfs/objects'
        objects = {p.relative_to(path): p.stat().st_size for p in path.rglob('*') if p.is_file()}
        with patch.object(pr, 'push', side_effect=pr.Refused('push interrupted')):
            with self.assertRaisesRegex(pr.Refused, 'push interrupted'):
                self.preserve()
        marker = pr.pending_path().read_bytes()
        self.settings = dict(self.settings, lfs_cap_bytes=sum(objects.values()))
        with self.assertRaisesRegex(pr.Refused, 'over lfs_cap_bytes'):
            self.apply_with_fixture_capture()
        self.assertEqual(self.remote('rev-parse', 'main').strip(), self.published())
        self.assertEqual(pr.pending_path().read_bytes(), marker)
        self.assertEqual({p.relative_to(path): p.stat().st_size for p in path.rglob('*') if p.is_file()}, objects)

    def test_a_recipient_change_reencrypts_unchanged_components_and_keeps_history(self):
        before = self.fetched(self.published())
        previous = json.loads((before / 'manifest.json').read_text())
        other, recipient = keypair(self.base, 'other.key')
        self.settings = dict(self.settings, age_recipient=recipient)
        (self.home / 'sessions/saved/a.json').write_text('{"title": "updated"}')
        self.assertEqual(self.preserve(), 0)
        revision = self.remote('rev-parse', 'main').strip()
        after = pr.fetch_revision('j3w1/private-state', revision)
        manifest = json.loads((after / 'manifest.json').read_text())
        self.assertNotEqual(manifest['components']['sessions']['digest'], previous['components']['sessions']['digest'])
        self.assertEqual(manifest['components']['databases']['digest'], previous['components']['databases']['digest'])
        self.assertGreater(st.read_copy(after, other)['files'], len(manifest['components']))
        self.assertEqual(manifest['recipient_sha256'], hashlib.sha256(recipient.encode('ascii')).hexdigest())
        # These schema 2 reader paths also run in 80b0d030 and v0.6.630.
        self.assertIsNone(pr.manifest_problem(manifest))
        self.assertGreater(st.read_copy(before, self.owner)['files'], len(previous['components']))
        self.assertEqual(self.remote('rev-parse', 'main^').strip(), self.published())

    def test_a_legacy_manifest_is_refused_for_restore_and_refreshed_to_v3_on_next_preserve(self):
        before, newest = self.older(), self.fetched(self.published())
        path = before / 'manifest.json'
        legacy = json.loads(path.read_text())
        legacy.pop('recipient_sha256', None)
        path.write_text(json.dumps(legacy))
        self.assertEqual(pr.manifest_problem(legacy), 'older schema_version 2')
        with patch.object(pr, 'previous_manifest', return_value=legacy):
            self.assertEqual(self.preserve(), 0)
        revision = self.remote('rev-parse', 'main').strip()
        self.assertNotEqual(revision, self.published())
        refreshed = pr.fetch_revision('j3w1/private-state', revision)
        for name in st.PARTS:
            rel = 'payload/' + name + '.tar.zst.age'
            self.assertNotEqual((refreshed / rel).read_bytes(), (newest / rel).read_bytes())
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), revision)
        self.assertEqual(self.records()[-1]['result'], 'no-change')

    def test_publish_refuses_a_reuse_claim_without_published_recipient_proof(self):
        self.assertEqual(self.preserve(), 0)
        previous = pr.previous_manifest('j3w1/private-state', self.published())
        staging = pr.STAGING / 'reuse-claim'
        result = st.capture(staging, self.settings['age_recipient'],
                            pr.capture_previous('j3w1/private-state', self.published()))
        self.assertTrue(any(entry.get('reused') for entry in result['components'].values()))
        previous.pop('recipient_sha256')
        with patch.object(pr, 'previous_manifest', return_value=previous):
            with self.assertRaisesRegex(pr.Refused, 'without proof of its recovery recipient'):
                pr.publish('j3w1/private-state', 'main', self.published(), staging, result, self.settings)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), self.published())

    def test_a_recipient_change_over_budget_keeps_the_previous_snapshot(self):
        _, recipient = keypair(self.base, 'other.key')
        before = self.fetched(self.published())
        manifest = json.loads((before / 'manifest.json').read_text())
        objects = sorted(p.relative_to(self.bare) for p in (self.bare / 'lfs/objects').rglob('*') if p.is_file())
        self.settings = dict(self.settings, age_recipient=recipient,
                             lfs_cap_bytes=sum(entry['bytes'] for entry in manifest['components'].values()) + 1)
        with self.assertRaisesRegex(pr.Refused, 'over lfs_cap_bytes'):
            self.preserve()
        self.assertEqual(self.remote('rev-parse', 'main').strip(), self.published())
        self.assertEqual(sorted(p.relative_to(self.bare) for p in (self.bare / 'lfs/objects').rglob('*')
                                if p.is_file()), objects)

    def test_a_pending_snapshot_for_another_recipient_is_kept_without_pushing(self):
        import om_hermes_update as upd
        # Leave a valid local commit at the exact boundary before upload.
        (self.home / 'sessions/saved/a.json').write_text('{"title": "pending"}')
        with patch.object(pr, 'push', side_effect=pr.Refused('push interrupted')):
            with self.assertRaisesRegex(pr.Refused, 'push interrupted'):
                self.preserve()
        marker = pr.pending_path().read_bytes()
        _, recipient = keypair(self.base, 'other.key')
        self.settings = dict(self.settings, age_recipient=recipient)
        with patch.object(upd, 'management', side_effect=contextlib.nullcontext), \
             patch.object(upd, 'chats', return_value=[]), \
             patch.object(pr, 'capture', side_effect=AssertionError('a pending refusal must precede capture')):
            with self.assertRaisesRegex(pr.Refused, 'recovery recipient'):
                pr.apply(self.settings, {'remote_head': self.published()})
        self.assertEqual(self.remote('rev-parse', 'main').strip(), self.published())
        self.assertEqual(pr.pending_path().read_bytes(), marker)
        self.assertEqual(pr.git('j3w1/private-state', pr.REPO_DIR, 'rev-parse', 'main').stdout.strip(),
                         json.loads(marker)['commit'])


class NewFolderTests(RecoveryRepoCase):
    """A version 3 copy, sealed and opened with real age keys, read into a new and empty folder."""

    def test_a_backup_comes_back_complete_and_old_jobs_stay_data(self):
        home = self.base / 'new'
        result = st.read_copy(self.fetched(self.published()), self.owner, home)
        self.assertEqual(result['probe'], st.search_probe(self.home / 'state.db'), 'the sessions answer as at home')
        self.assertEqual((result['jobs'], result['kept'], result['databases']), (2, 2, 2))
        moved = {'cron/jobs.json': 'cron/restored-inert/1/jobs.json', 'cron/deliveries.db': 'cron/restored-inert/1/deliveries.db'}
        kept = {rel: p for p, rel in st.walk(self.home) if st.classify(rel)[0] != 'excluded'}
        self.assertEqual({rel for _, rel in st.walk(home)}, {moved.get(rel, rel) for rel in kept} | {'cron/jobs.json'})
        self.assertEqual((home / 'cron/jobs.json').read_text(), hp.INERT_JOBS_TEXT, 'nothing restored runs')
        for rel, path in kept.items():
            back = home / moved.get(rel, rel)
            with self.subTest(rel):
                self.assertEqual(stat.S_IMODE(back.stat().st_mode), 0o600)
                if rel.endswith('.db'):
                    self.assertEqual(st.db_digest(back), st.db_digest(path))
                else:
                    self.assertEqual(back.read_bytes(), path.read_bytes())

    def test_another_key_and_a_changed_part_are_refused_without_a_name(self):
        other, _ = keypair(self.base, 'other.key')
        with self.assertRaisesRegex(st.Said, 'The part databases does not decrypt with this key'):
            st.read_copy(self.fetched(self.published()), other, self.base / 'a')
        clone = self.fetched(self.published())
        path = clone / 'payload/sessions.tar.zst.age'
        path.write_bytes(self.encrypt(st.tar_bytes([('sessions/saved/a.json', self.home / 'SOUL.md')])))
        with self.assertRaisesRegex(st.Said, 'The part sessions does not hold what its manifest records'):
            st.read_copy(clone, self.owner, self.base / 'b')


class InertTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.t.name) / 'home'
        (self.home / 'cron').mkdir(parents=True)

    def tearDown(self):
        self.t.cleanup()

    def test_each_restore_keeps_its_own_folder(self):
        (self.home / 'cron/restored-inert/1').mkdir(parents=True)
        (self.home / 'cron/jobs.json').write_text(json.dumps([{'id': 'legacy-list'}]))
        self.assertEqual(st.make_inert(self.home), {'moved': ['cron/jobs.json'], 'jobs': 1, 'folder': 'cron/restored-inert/2'})
        self.assertEqual(st.make_inert(self.home), {'moved': [], 'jobs': 0, 'folder': None}, 'the empty store stays')

    def test_a_link_or_unreadable_store_is_moved_and_replaced(self):
        (self.home / 'cron/jobs.json').symlink_to('/etc/hostname')
        out = st.make_inert(self.home)
        self.assertTrue((self.home / out['folder'] / 'jobs.json').is_symlink(), 'moved as the link it was')
        self.assertFalse((self.home / 'cron/jobs.json').is_symlink())
        self.assertEqual((self.home / 'cron/jobs.json').read_text(), hp.INERT_JOBS_TEXT)
        (self.home / 'cron/jobs.json').write_text('{not json')
        self.assertIsNone(st.make_inert(self.home)['jobs'], 'counted as unreadable, still kept')


class Store:
    """The administrator's store, recording what restore asks of it."""

    def __init__(self, activation=True, fail=False):
        self.activation, self.fail, self.calls = activation, fail, []

    def state(self):
        return {'activation': {'release': '3.0.0'} if self.activation else None, 'epoch': 4}

    def bump_epoch(self, *, by, reason):
        import om_admin_store
        self.calls.append(('bump', by, reason))
        if self.fail:
            raise om_admin_store.StoreError('store lock unavailable')
        return {'epoch': 5}


class EpochTests(unittest.TestCase):
    """§0.2: a restore must void every approval and grant issued against the state it replaces."""

    def restore(self, store, effect=0):
        import om_hermes_update as upd
        order, calls = [], []
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            live_parent = base / 'om-hermes'
            live_parent.mkdir()
            (live_parent / '.hermes').mkdir()
            staged = live_parent / '.hermes-restore-stage-001122334455'
            staged.mkdir()

            def advance(state):
                order.append(list(store.calls))
                pr.record(dict({'kind': 'restore', 'result': 'restored', 'commit': state['revision']},
                               **({'epoch': state['epoch']} if state.get('epoch') else {})))
                return effect

            with patch.object(hp, 'HOME', live_parent), patch.object(hp, 'HERMES_HOME', live_parent / '.hermes'), \
                 patch.object(hp, 'STATE', base / 'state'), \
                 patch.object(upd, 'management', return_value=contextlib.nullcontext()), \
                 patch.object(upd, 'chats', return_value=[]), patch.object(upd, 'running', return_value={'state': 'active'}), \
                 patch.object(pr, '_run_live_preflight', return_value={'exists': True, 'live_bytes': 0, 'credentials': 0, 'credentials_bytes': 0}), \
                 patch.object(pr, '_unit_enabled', return_value=True), \
                 patch.object(pr, '_stage_live_candidate', return_value=(staged, {'files': 1, 'links': 0, 'databases': 0, 'jobs': 0, 'waiting': 0, 'kept': 0, 'probe': None, 'candidate_digest': '0' * 64, 'inert_folder': None})), \
                 patch.object(pr, 'admin_store', return_value=store), \
                 patch.object(pr, '_advance_live_restore', side_effect=advance), \
                 patch.object(pr, 'run', side_effect=lambda argv, **kw: calls.append(argv)), \
                 patch.object(pr, 'record') as recorded, contextlib.redirect_stdout(io.StringIO()):
                try:
                    code = pr.live_restore_apply(base / 'clone', 'AGE-SECRET-KEY-1X', 'e' * 40, 'd' * 64, {'bytes': 10})
                except pr.Refused as e:
                    code = e
        return code, order, calls, [c[0][0] for c in recorded.call_args_list]

    def test_an_activated_administrator_moves_its_epoch_before_anything_is_replaced(self):
        store = Store()
        code, order, _, rows = self.restore(store)
        self.assertEqual(code, 0)
        self.assertEqual(order, [[('bump', 'omctl host hermes restore', 'restore of eeeeeeeeeeee')]],
                         'moved before the replacement started')
        self.assertEqual(rows[-1], {'kind': 'restore', 'result': 'restored', 'commit': 'e' * 40, 'epoch': 5})

    def test_without_an_administrator_nothing_moves(self):
        code, order, _, rows = self.restore(Store(activation=False))
        self.assertEqual((code, order), (0, [[]]))
        self.assertNotIn('epoch', rows[-1])

    def test_an_epoch_that_cannot_move_stops_the_restore_before_it_starts(self):
        code, order, calls, rows = self.restore(Store(fail=True))
        self.assertIsInstance(code, pr.Refused)
        self.assertIn('epoch could not be moved', str(code))
        self.assertEqual((order, calls, rows), ([], [], []), 'nothing replaced, stopped or disabled')


class AgeKeygenTests(unittest.TestCase):
    def test_classic_command_for_current_and_older_help(self):
        executable = '/usr/bin/age-keygen'
        env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
        for option, flags in ((b'    -pq=false   Generate a classic key\n', ['-pq=false']),
                              (b'    -pq         Generate a post-quantum key\n', ['-pq=false']),
                              (b'    -o OUTPUT   Write to a file\n', [])):
            with self.subTest(option=option):
                with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                        [executable, '--help'], 0, stdout=b'Options:\n' + option)) as run:
                    self.assertEqual(hp.classic_age_keygen(executable, env=env), [executable, *flags])
                self.assertEqual(run.call_args.args[0], [executable, '--help'])
                self.assertEqual(run.call_args.kwargs['env'], env)


@unittest.skipUnless(shutil.which('age-keygen'), 'age-keygen is needed for the transport key')
class TransportTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.state = pathlib.Path(self.t.name) / 'state'
        self.state.mkdir(mode=0o700)
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(hp, 'STATE', self.state))
        self.stack.enter_context(patch.object(hp, 'read_settings', return_value={'state_repo': 'j3w1/test-state'}))

    def tearDown(self):
        self.stack.close()
        self.t.cleanup()

    def prepare(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pr.import_prepare('f' * 40), 0)
        return out.getvalue()

    def test_only_the_recipient_is_shown_and_the_key_is_root_only(self):
        out = self.prepare()
        key = pr.transport()
        self.assertRegex(key['recipient'], hp.AGE_RECIPIENT)
        self.assertIn(key['recipient'], out)
        self.assertIn('-Revision ' + 'f' * 40, out)
        self.assertNotIn('AGE-SECRET-KEY', out)
        self.assertTrue(key['identity'].startswith('AGE-SECRET-KEY-'))
        folder = pr.transport_dir()
        for path, mode in ((folder, 0o700), (folder / 'transport.key', 0o600), (folder / 'transport.json', 0o600)):
            info = os.lstat(path)
            self.assertEqual((stat.S_IMODE(info.st_mode), info.st_uid), (mode, os.geteuid()), path)

    def test_a_new_key_replaces_the_old_one(self):
        self.prepare()
        first = pr.transport()
        out = self.prepare()
        self.assertIn('Destroyed the earlier transport key', out)
        self.assertNotEqual(pr.transport()['recipient'], first['recipient'])

    def test_an_expired_or_malformed_key_is_destroyed_never_used(self):
        for name, edit in (('expired', lambda meta: dict(meta, created=meta['created'] - pr.TRANSPORT_TTL - 60)),
                           ('from the future', lambda meta: dict(meta, created=meta['created'] + 3600)),
                           ('malformed', lambda meta: dict(meta, recipient='age1nope'))):
            with self.subTest(name):
                self.prepare()
                record = pr.transport_dir() / 'transport.json'
                record.write_text(json.dumps(edit(json.loads(record.read_text()))))
                with self.assertRaisesRegex(pr.Refused, 'is destroyed'):
                    pr.transport()
                self.assertEqual(sorted(os.listdir(pr.transport_dir())), [])

    def test_nothing_prepared_says_what_to_run(self):
        with self.assertRaisesRegex(pr.Refused, 'restore --import-prepare'):
            pr.transport()

    def test_a_linked_folder_is_refused(self):
        elsewhere = pathlib.Path(self.t.name) / 'elsewhere'
        elsewhere.mkdir()
        pr.transport_dir().symlink_to(elsewhere)
        with self.assertRaisesRegex(pr.Refused, 'not a folder owned by this account'):
            self.prepare()
        self.assertEqual(os.listdir(elsewhere), [])


def export_doc(files, recipient='age1' + 'q' * 58, revision='a' * 40, manifest_sha256='b' * 64):
    return {'kind': pr.EXPORT_KIND, 'schema': 1, 'repo': 'j3w1/private-state', 'revision': revision,
            'recipient': recipient, 'manifest_sha256': manifest_sha256, 'files': files,
            'exported_at': '2026-10-03T10:00:00.0000000Z'}


class ExportFolderTests(unittest.TestCase):
    """What root reads from the owner's export folder, and how."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.folder, self.clone = base / 'export', base / 'clone'
        (self.folder / 'payload').mkdir(parents=True)
        (self.clone / 'payload').mkdir(parents=True)
        self.data = {'payload/db-state.db.tar.zst.age': b'ciphertext one', 'payload/sessions.tar.zst.age': b'ciphertext two'}
        for rel, data in self.data.items():
            (self.folder / rel).write_bytes(data)
            (self.clone / rel).write_text('version https://git-lfs.github.com/spec/v1\n')
        self.manifest = {'components': {'db-state.db': {'file': 'payload/db-state.db.tar.zst.age'},
                                        'sessions': {'file': 'payload/sessions.tar.zst.age'}}}
        self.files = {rel: {'sha256': hashlib.sha256(d).hexdigest(), 'bytes': len(d)} for rel, d in self.data.items()}

    def tearDown(self):
        self.t.cleanup()

    def write(self, doc):
        text = json.dumps(doc, indent=2).replace('\n', '\r\n')       # PowerShell writes CRLF
        (self.folder / pr.EXPORT).write_text(text)
        return hashlib.sha256(text.encode()).hexdigest()

    def test_a_good_export_is_read_with_the_digest_the_owner_compares(self):
        want = self.write(export_doc(self.files))
        doc, got = pr.read_export(self.folder)
        self.assertEqual((got, doc['revision']), (want, 'a' * 40))

    def test_anything_else_is_refused(self):
        for name, doc in (('another kind', dict(export_doc(self.files), kind='x')),
                          ('a short revision', export_doc(self.files, revision='abc')),
                          ('a bad recipient', export_doc(self.files, recipient='age1x')),
                          ('another repository', dict(export_doc(self.files), repo='someone/else')),
                          ('a path outside payload', export_doc({'../x.tar.zst.age': self.files['payload/sessions.tar.zst.age']})),
                          ('no files', export_doc({})),
                          ('a size as text', export_doc({'payload/sessions.tar.zst.age': {'sha256': 'c' * 64, 'bytes': '14'}}))):
            with self.subTest(name):
                self.write(doc)
                with self.assertRaisesRegex(pr.Refused, 'not an export'):
                    pr.read_export(self.folder)

    def test_links_are_never_followed(self):
        target = pathlib.Path(self.t.name) / 'real.json'
        target.write_text(json.dumps(export_doc(self.files)))
        (self.folder / pr.EXPORT).symlink_to(target)
        with self.assertRaisesRegex(pr.Refused, 'a link is never followed'):
            pr.read_export(self.folder)
        linked = pathlib.Path(self.t.name) / 'linked'
        linked.symlink_to(self.folder)
        with self.assertRaisesRegex(pr.Refused, 'is not a folder'):
            pr.read_export(linked)

    def test_each_component_is_copied_at_its_recorded_digest(self):
        pr.stage_import(self.folder, export_doc(self.files), self.clone, self.manifest)
        for rel, data in self.data.items():
            self.assertEqual((self.clone / rel).read_bytes(), data)
            self.assertEqual(stat.S_IMODE((self.clone / rel).stat().st_mode), 0o644, 'readable by the om-hermes unit')

    def test_a_component_that_differs_is_refused_and_nothing_half_copied_stays(self):
        for name, edit in (('other bytes', lambda: (self.folder / 'payload/sessions.tar.zst.age').write_bytes(b'ciphertext 2wo')),
                           ('more bytes', lambda: (self.folder / 'payload/sessions.tar.zst.age').write_bytes(b'ciphertext two!')),
                           ('a link', lambda: ((self.folder / 'payload/sessions.tar.zst.age').unlink(),
                                               (self.folder / 'payload/sessions.tar.zst.age').symlink_to(
                                                   self.folder / 'payload/db-state.db.tar.zst.age')))):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                edit()
                with self.assertRaises(pr.Refused):
                    pr.stage_import(self.folder, export_doc(self.files), self.clone, self.manifest)
                self.assertEqual([p.name for p in (self.clone / 'payload').iterdir() if p.name.startswith('.')], [])

    def test_the_components_must_be_exactly_the_revisions(self):
        extra = dict(self.files, **{'payload/ZZSECRET_EXTRA.tar.zst.age': self.files['payload/sessions.tar.zst.age']})
        missing = {k: v for k, v in self.files.items() if 'sessions' not in k}
        for files in (extra, missing):
            with self.subTest(len(files)), self.assertRaisesRegex(pr.Refused, 'exactly the components') as caught:
                pr.stage_import(self.folder, export_doc(files), self.clone, self.manifest)
            self.assertNotIn('ZZSECRET_EXTRA', str(caught.exception))


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the import tests')
class ImportFixtureCase(RecoveryRepoCase):
    """Shared fixture setup for import and staged live-restore tests (no test methods of its own)."""

    def setUp(self):
        super().setUp()
        import om_hermes_update as upd
        e = self.stack.enter_context
        e(patch.object(hp, 'STATE', self.base / 'state'))
        e(patch.object(hp, 'DEPLOY_KEY', self.base / 'owner.key'))          # any file: the fixture uses file://
        e(patch.object(hp, 'read_settings', side_effect=lambda: self.settings))
        e(patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())))
        e(patch.object(upd, 'chats', return_value=[]))
        e(patch.object(upd, 'as_hermes', side_effect=self.unit))
        e(patch.object(pr, 'admin_store', return_value=NoAdmin()))
        self.units = []
        self.revision = self.published()
        self.live = self.tree(self.home)

    def tree(self, root):
        return {rel: digest(p) for p, rel in st.walk(root) if p.is_file() and not p.is_symlink()}

    def unit(self, argv, *, env=None, props=None, stdin=None, **kw):
        """A om-hermes unit, in-process: the state program sees the home the unit's environment names."""
        self.units.append({'argv': [str(a) for a in argv], 'env': env, 'props': props})
        if str(argv[0]) == '/usr/bin/du':
            return 1, '', ''
        home = pathlib.Path(env['OM_HERMES_SOURCE']) if env and 'OM_HERMES_SOURCE' in env else self.base / 'no-home-here'
        out = io.StringIO()
        with patch.object(st, 'HERMES_HOME', home), patch('sys.stdin', io.StringIO(stdin or '')), \
             contextlib.redirect_stdout(out):
            rc = st.main([str(a) for a in argv[3:]])
        return rc, out.getvalue(), ''

    def prepare(self):
        with contextlib.redirect_stdout(io.StringIO()):
            pr.import_prepare(self.revision)
        return pr.transport()['recipient']

    def workstation_probe(self, recipient, folder=None, tamper=None, clone=None):
        """What Export-HermesRestore.ps1 writes: every component decrypted with the owner's identity
        and re-encrypted to the transport recipient, plus EXPORT.json."""
        folder = folder or self.base / ('export-' + os.urandom(3).hex())
        manifest_bytes = subprocess.run(['git', '--git-dir', str(self.bare), 'show', self.revision + ':manifest.json'],
                                        capture_output=True, check=True).stdout
        if clone:
            manifest_bytes = (clone / 'manifest.json').read_bytes()
        manifest = json.loads(manifest_bytes)
        files = {}
        for name, c in sorted(manifest['components'].items()):
            if clone:
                blob = (clone / c['file']).read_bytes()
            else:
                pointer = self.remote('show', self.revision + ':' + c['file'])
                oid = pointer.split('sha256:')[1].split()[0]
                blob = (self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid).read_bytes()
            plain = subprocess.run(['age', '-d', '-i', str(self.base / 'owner.key')], input=blob, capture_output=True,
                                   check=True).stdout
            if tamper and name == tamper:
                plain = subprocess.run(['zstd', '-q', '-c'], input=st.tar_bytes([('sessions/saved/a.json', self.home / 'SOUL.md')]),
                                       capture_output=True, check=True).stdout
            out = folder / c['file']
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(subprocess.run(['age', '-r', recipient], input=plain, capture_output=True, check=True).stdout)
            files[c['file']] = {'sha256': digest(out), 'bytes': out.stat().st_size}
        doc = export_doc(files, recipient=recipient, revision=self.revision,
                         manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest())
        (folder / pr.EXPORT).write_text(json.dumps(doc, indent=2))
        return folder

    def from_older(self, clone):
        """Root's own fetch of the revision, answered with a version 2 copy."""
        def fetch(repo, revision, check=None, lfs=True):
            fetched = self.base / ('fetch-' + os.urandom(3).hex()) / 'c'
            shutil.copytree(clone, fetched, copy_function=REAL_COPYFILE)
            check(fetched)
            return fetched
        return patch.object(pr, 'fetch_revision', side_effect=fetch)

    def run_import(self, folder, target='scratch', apply=True, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = pr.restore_import(folder, target, apply, **kw)
        return code, out.getvalue()

    def scratch_home(self):
        homes = list(pr.scratch_root().glob('*/home'))
        self.assertEqual(len(homes), 1)
        return homes[0]


class ImportTests(ImportFixtureCase):
    """The whole §0.7 path on fixtures: preserve to the owner's recipient, the owner's export
    re-encrypted to the transport key (what Export-HermesRestore.ps1 does on laptop-1), and the import
    into an isolated scratch home. The om-hermes units run in-process; the live home is never
    touched."""

    def test_the_preview_proves_everything_and_changes_nothing(self):
        folder = self.workstation_probe(self.prepare())
        code, out = self.run_import(folder, apply=False)
        self.assertEqual(code, 0)
        self.assertIn('Export SHA-256       ' + digest(folder / pr.EXPORT), out)
        self.assertIn('Search and lineage   5 of 5 sampled messages found by search', out)
        self.assertIn('lineage intact (depth 3)', out)
        self.assertNotIn('AGE-SECRET-KEY', out)
        self.assertTrue(pr.transport(), 'a preview keeps the transport key')
        self.assertFalse(pr.scratch_root().exists())
        self.assertEqual(self.tree(self.home), self.live)

    def test_an_import_into_scratch_is_proven_there_and_touches_nothing_live(self):
        folder = self.workstation_probe(self.prepare())
        code, out = self.run_import(folder)
        self.assertEqual(code, 0)
        scratch = self.scratch_home()
        self.assertEqual((scratch / 'SOUL.md').read_text(), (self.home / 'SOUL.md').read_text())
        self.assertEqual((scratch / 'memories/MEMORY.md').read_text(), (self.home / 'memories/MEMORY.md').read_text())
        self.assertEqual(st.search_probe(scratch / 'state.db'), st.search_probe(self.home / 'state.db'),
                         'old sessions, their lineage and search came back')
        self.assertEqual((scratch / 'cron/jobs.json').read_text(), hp.INERT_JOBS_TEXT)
        self.assertEqual(json.loads((scratch / 'cron/restored-inert/1/jobs.json').read_text()), JOBS)
        self.assertIn('Kept as data only    2 store(s) archived: 2 job(s), 1 waiting message(s); none of them runs', out)
        self.assertIn('The live home and Hermes were not touched', out)
        self.assertEqual(self.tree(self.home), self.live, 'the live home is untouched')
        with self.assertRaisesRegex(pr.Refused, 'No transport key'):
            pr.transport()
        self.assertNotIn('AGE-SECRET-KEY', out)
        row = self.records()[-1]
        self.assertEqual((row['kind'], row['target'], row['result'], row['commit']), ('import', 'scratch', 'imported',
                                                                                       self.revision))
        for unit in self.units:
            self.assertIn('PrivateNetwork=yes', unit['props'])
            self.assertNotIn('BindPaths=' + str(hp.HOME), unit['props'], 'no unit sees the live home')
            self.assertFalse([p for p in unit['props'] if str(hp.HERMES_HOME) in p])

    def test_an_unmarked_earlier_scratch_import_is_replaced_and_says_so(self):
        stale = pr.scratch_root() / 'failed000001'
        (stale / 'home').mkdir(parents=True)
        code, out = self.run_import(self.workstation_probe(self.prepare()))
        self.assertEqual(code, 0)
        self.assertIn('Removed the earlier scratch import ' + str(stale), out)
        self.assertNotEqual(self.scratch_home().parent, stale)

    def test_a_restored_version_3_copy_is_never_deleted_by_the_next_import(self):
        self.run_import(self.workstation_probe(self.prepare()))
        first = self.scratch_home()
        before, folder = self.tree(first), self.workstation_probe(self.prepare())
        with self.assertRaisesRegex(pr.Refused, 'may be needed.*sudo rm -r ' + str(first.parent)):
            self.run_import(folder)
        self.assertEqual(self.tree(first), before)
        self.assertTrue(pr.transport(), 'the key is still unused')
        shutil.rmtree(first.parent)
        self.assertEqual(self.run_import(folder)[0], 0)

    def test_scratch_imports_run_one_at_a_time_and_none_removes_a_marked_copy(self):
        import argparse
        import om_hermes_update as upd
        a = pr.restore_options(argparse.ArgumentParser()).parse_args(['--import', 'x', '--target', 'scratch'])
        a.revision, held = None, []
        with patch.object(hp, 'LOCK', str(self.base / 'hermes.lock')), \
             patch.object(pr, 'restore_import', side_effect=lambda *_: held.append(upd._depth()) or 0):
            self.assertEqual((pr.restore_dispatch(a, True), pr.restore_dispatch(a, False)), (0, 0))
        self.assertEqual(held, [1, 0], 'only an apply holds the lock')
        self.run_import(self.workstation_probe(self.prepare()))
        first = self.scratch_home()
        before = self.tree(first)
        with self.assertRaisesRegex(pr.Refused, 'still in ' + str(first.parent)):
            pr.import_scratch(self.base / 'clone', 'AGE-SECRET-KEY-1X', self.revision)
        self.assertEqual(self.tree(first), before)

    def test_the_live_target_refuses_a_legacy_version_2_copy(self):
        older = self.older()
        folder = self.workstation_probe(self.prepare(), clone=older)
        live_parent = self.base / 'live-v2'
        live_parent.mkdir()
        with patch.object(hp, 'HOME', live_parent), patch.object(hp, 'HERMES_HOME', live_parent / '.hermes'), \
             patch.object(pr, '_blob', side_effect=lambda r, c, rev, p: (c / p).read_text()), \
             self.from_older(older):
            with self.assertRaisesRegex(pr.Refused, 'older schema_version 2'):
                self.run_import(folder, target='live', apply=True)
        self.assertTrue(pr.transport(), 'an unused key is kept when the manifest is refused')

    def test_an_export_for_another_key_is_refused_before_anything_decrypts(self):
        folder = self.workstation_probe(keypair(self.base, 'stranger.key')[1])
        self.prepare()
        with self.assertRaisesRegex(pr.Refused, 'another transport recipient'):
            self.run_import(folder)
        self.assertEqual(self.units, [])
        self.assertTrue(pr.transport(), 'an unused key is kept')

    def test_a_tampered_component_fails_validation_and_the_used_key_is_destroyed(self):
        folder = self.workstation_probe(self.prepare(), tamper='sessions')
        with self.assertRaisesRegex(pr.Refused, 'did not decrypt and validate: .*The part sessions does not hold'):
            self.run_import(folder)
        with self.assertRaisesRegex(pr.Refused, 'No transport key'):
            pr.transport()
        self.assertFalse(pr.scratch_root().exists())

    def test_an_export_of_another_manifest_or_revision_is_refused(self):
        folder = self.workstation_probe(self.prepare())
        doc = json.loads((folder / pr.EXPORT).read_text())
        with self.assertRaisesRegex(pr.Refused, 'not ' + 'c' * 12):
            self.run_import(folder, revision='c' * 40)
        (folder / pr.EXPORT).write_text(json.dumps(dict(doc, manifest_sha256='d' * 64)))
        with self.assertRaisesRegex(pr.Refused, 'another manifest'):
            self.run_import(folder)

    def test_the_live_target_confirms_and_runs_v3_live_restore_apply(self):
        folder = self.workstation_probe(self.prepare())
        identity = pr.transport()['identity']
        live_parent = self.base / 'live-v3'
        live_parent.mkdir()
        seen = []
        import om_manage
        with patch.object(hp, 'HOME', live_parent), patch.object(hp, 'HERMES_HOME', live_parent / '.hermes'), \
             patch.object(om_manage, 'confirm', side_effect=lambda message, phrase: seen.append(phrase)), \
             patch.object(pr, 'live_restore_apply', side_effect=lambda clone, ident, rev, dig, chk: seen.append(
                 (ident == identity, (clone / 'manifest.json').is_file(), rev, dig, chk['files'])) or 0):
            code, _ = self.run_import(folder, target='live')
        self.assertEqual(code, 0)
        self.assertEqual(seen[0], 'RESTORE-HERMES')
        self.assertEqual(seen[1][0:3], (True, True, self.revision))
        self.assertEqual(seen[1][3], digest(folder / pr.EXPORT))
        self.assertGreater(seen[1][4], 0)
        with self.assertRaisesRegex(pr.Refused, 'No transport key'):
            pr.transport()

    def test_restore_without_an_import_never_asks_for_the_identity_or_fetches_lfs(self):
        seen = []
        real = pr.git

        def git(repo, cwd, *args, **kw):
            seen.append(args[:2])
            return real(repo, cwd, *args, **kw)
        with patch.object(pr, 'git', side_effect=git), patch('getpass.getpass', side_effect=AssertionError('prompted')), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pr.restore_main(self.revision, False), 0)
            with self.assertRaisesRegex(pr.Refused, 'needs the owner-side export'):
                pr.restore_main(self.revision, True)
        self.assertNotIn(('lfs', 'fetch'), seen)
        self.assertIn('Export-HermesRestore.ps1 -Revision ' + self.revision, out.getvalue())
        self.assertEqual(list((hp.PRESERVE / 'restore').iterdir()), [], 'the fetched clone is removed')


class StagedLiveRestoreTests(ImportFixtureCase):
    """os#337: staged v3 live restore, preflight checks, credential preservation, inert schedules,
    fault injection at every swap stage, continue, and rollback — all on invented fixture state."""

    def setUp(self):
        super().setUp()
        import om_hermes_update as upd
        import om_manage
        self.live_parent = self.base / 'live-parent'
        self.live_parent.mkdir(mode=0o700)
        self.live_home = self.live_parent / '.hermes'
        shutil.copytree(self.home, self.live_home)
        (self.live_home / 'SOUL.md').write_text('Live newer Hermes soul.\n')
        (self.live_home / 'user.env').write_text('CUSTOM_KEY=OM-SENTINEL-USERENV-9\n')
        (self.live_home / 'platforms/whatsapp/session').mkdir(parents=True)
        (self.live_home / 'platforms/whatsapp/session/creds.json').write_text('{"wa":"OM-SENTINEL-WA-8"}')
        self.live_snapshot = self.tree(self.live_home)
        self.service_active = True
        self.service_enabled = True
        self.service_state_override = None
        self.enabled_state_override = None
        self.start_stays_inactive = False
        self.open_chats = []
        self.ctl_calls = []
        self.pause_calls = []
        self.confirms = []
        self.ctl_hook = None
        self.pause_hook = None
        self._real_pr_run = pr.run
        self._real_confirm = om_manage.confirm
        e = self.stack.enter_context
        e(patch.object(hp, 'HOME', self.live_parent))
        e(patch.object(hp, 'HERMES_HOME', self.live_home))
        e(patch.object(upd, 'management', side_effect=contextlib.nullcontext))
        e(patch.object(upd, 'chats', side_effect=lambda: list(self.open_chats)))
        e(patch.object(upd, 'running', side_effect=lambda: {
            'state': self.service_state_override if self.service_state_override is not None
            else ('active' if self.service_active else 'inactive')
        }))
        e(patch.object(pr, 'run', side_effect=self.fake_run))
        e(patch.object(om_manage, 'confirm', side_effect=lambda msg, phrase: self.confirms.append(phrase)))

    def fake_run(self, argv, **kw):
        cmd = [str(a) for a in argv]
        if cmd[:1] != ['systemctl']:
            return self._real_pr_run(argv, **kw)
        self.ctl_calls.append(cmd)
        if self.ctl_hook is not None:
            self.ctl_hook(cmd)
        if cmd[:2] == ['systemctl', 'is-enabled']:
            if self.enabled_state_override is not None:
                return subprocess.CompletedProcess(cmd, 1, self.enabled_state_override, '')
            return subprocess.CompletedProcess(
                cmd, 0 if self.service_enabled else 1,
                ('enabled\n' if self.service_enabled else 'disabled\n'), '')
        if cmd[:2] == ['systemctl', 'disable']:
            self.service_enabled = False
        elif cmd[:2] == ['systemctl', 'enable']:
            self.service_enabled = True
        elif cmd[:2] == ['systemctl', 'stop']:
            self.service_active = False
        elif cmd[:2] == ['systemctl', 'start']:
            if not self.start_stays_inactive:
                self.service_active = True
        return subprocess.CompletedProcess(cmd, 0, '', '')

    def unit(self, argv, *, env=None, props=None, stdin=None, **kw):
        words = [str(a) for a in argv]
        if 'guarded' in words:
            self.pause_calls.append(words)
            if self.pause_hook is not None:
                return self.pause_hook(words)
            return 0, '', ''
        return super().unit(argv, env=env, props=props, stdin=stdin, **kw)

    def test_end_to_end_live_restore_preview_apply_and_rollback(self):
        folder = self.workstation_probe(self.prepare())
        code, preview = self.run_import(folder, target='live', apply=False)
        self.assertEqual(code, 0)
        self.assertIn('5 login/pairing file(s) will be preserved', preview)
        self.assertIn('No changes made', preview)
        self.assertTrue(pr.transport(), 'preview keeps the transport key')
        self.assertEqual(self.tree(self.live_home), self.live_snapshot)
        self.assertEqual(self.ctl_calls, [])
        self.assertFalse(pr.live_restore_state_path().exists())

        code, out = self.run_import(folder, target='live', apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.confirms, ['RESTORE-HERMES'])
        self.assertIn('Restored ' + self.revision[:12] + ' into live Hermes', out)
        self.assertIn('Previous Hermes kept', out)
        self.assertIn('sudo omctl host hermes restore --rollback apply', out)
        self.assertIn('Logins & pairings    5 file(s) preserved (never printed)', out)
        self.assertIn('Kept as data only    2 store(s) archived: 2 job(s), 1 waiting message(s); none of them runs', out)
        leaked = out + (hp.PRESERVATIONS.read_text() if hp.PRESERVATIONS.exists() else '')
        for secret in ('OM-SENTINEL', 'SOUL.md', 'MEMORY.md', 'creds.json', 'AGE-SECRET-KEY'):
            self.assertNotIn(secret, leaked)
        # Restored state is live, schedules inert, mount points present, and all 5 logins/pairings preserved.
        self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'You are OM Hermes.\n')
        self.assertEqual((self.live_home / 'memories/MEMORY.md').read_text(), 'Casey prefers short answers.\n')
        self.assertEqual(st.search_probe(self.live_home / 'state.db'), st.search_probe(self.home / 'state.db'))
        self.assertEqual((self.live_home / 'cron/jobs.json').read_text(), hp.INERT_JOBS_TEXT)
        self.assertFalse((self.live_home / 'cron/deliveries.db').exists())
        self.assertEqual(json.loads((self.live_home / 'cron/restored-inert/1/jobs.json').read_text()), JOBS)
        self.assertTrue((self.live_home / 'cron/restored-inert/1/deliveries.db').is_file())
        for rel in ('.env', '.op.env', 'profiles', 'skills/ce-operator'):
            self.assertTrue((self.live_home / rel).exists(), rel)
        self.assertEqual((self.live_home / '.env').read_text(), 'OPENAI_API_KEY=OM-SENTINEL-ENV-1\n')
        self.assertEqual((self.live_home / 'user.env').read_text(), 'CUSTOM_KEY=OM-SENTINEL-USERENV-9\n')
        self.assertEqual((self.live_home / 'auth.json').read_text(), '{"t": "OM-SENTINEL-AUTH-2"}')
        self.assertEqual((self.live_home / 'platforms/pairing/p.json').read_text(), 'OM-SENTINEL-PAIR-3')
        self.assertEqual((self.live_home / 'platforms/whatsapp/session/creds.json').read_text(), '{"wa":"OM-SENTINEL-WA-8"}')
        mut_ctl = [c[:2] for c in self.ctl_calls if c[:2] != ['systemctl', 'is-enabled']]
        self.assertEqual(mut_ctl, [['systemctl', 'disable'], ['systemctl', 'stop'], ['systemctl', 'start'], ['systemctl', 'enable']])
        self.assertTrue(self.service_enabled)
        self.assertEqual(len(self.pause_calls), 1)
        state = json.loads(pr.live_restore_state_path().read_text())
        self.assertEqual(state['stage'], 'done')
        self.assertTrue(state.get('completed_at'))
        prev = pathlib.Path(state['previous_path'])
        self.assertTrue(prev.is_dir())
        self.assertEqual(self.tree(prev), self.live_snapshot, 'previous Hermes kept complete beside live')
        with self.assertRaisesRegex(pr.Refused, 'No transport key'):
            pr.transport()

        # Rollback preview changes nothing and warns with the restore time; rollback apply asks ROLLBACK-HERMES and restores exact previous Hermes.
        with contextlib.redirect_stdout(io.StringIO()) as rb_plan:
            self.assertEqual(pr.restore_rollback(False), 0)
        expected_warn = ('Rolling back deletes the restored Hermes and everything written since the restore at '
                         + pr.local_time(state['completed_at']) + '.')
        self.assertIn(expected_warn, rb_plan.getvalue())
        self.assertIn('No changes made', rb_plan.getvalue())
        self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'You are OM Hermes.\n')
        with contextlib.redirect_stdout(io.StringIO()) as rb_out:
            self.assertEqual(pr.restore_rollback(True), 0)
        self.assertEqual(self.confirms, ['RESTORE-HERMES', 'ROLLBACK-HERMES'])
        self.assertIn('Rolled back live restore', rb_out.getvalue())
        self.assertEqual(self.tree(self.live_home), self.live_snapshot)
        self.assertFalse(prev.exists())
        self.assertTrue(self.service_active)
        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rolled_back')
        with self.assertRaisesRegex(pr.Refused, 'No live restore is available to roll back'):
            pr.restore_rollback(True)

    def test_rebuilt_server_without_existing_live_home_restores_and_rolls_back(self):
        shutil.rmtree(self.live_home)
        self.service_active = False
        self.service_enabled = False
        folder = self.workstation_probe(self.prepare())
        code, preview = self.run_import(folder, target='live', apply=False)
        self.assertEqual(code, 0)
        self.assertIn('absent (rebuilt server)', preview)
        self.assertFalse(self.live_home.exists())

        code, out = self.run_import(folder, target='live', apply=True)
        self.assertEqual(code, 0)
        self.assertNotIn('Previous Hermes kept', out)
        self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'You are OM Hermes.\n')
        self.assertEqual((self.live_home / 'cron/jobs.json').read_text(), hp.INERT_JOBS_TEXT)
        mut_ctl = [c[:2] for c in self.ctl_calls if c[:2] != ['systemctl', 'is-enabled']]
        self.assertEqual(mut_ctl, [], 'inactive disabled unit on rebuilt server is not stopped, disabled, or started')
        self.assertEqual(len(self.pause_calls), 1)
        state = json.loads(pr.live_restore_state_path().read_text())
        self.assertEqual((state['stage'], state['had_previous_home']), ('done', False))

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pr.restore_rollback(True), 0)
        self.assertFalse(self.live_home.exists())
        self.assertFalse(self.service_enabled)
        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rolled_back')

    def test_preflight_refuses_all_faults_before_any_mutation(self):
        folder = self.workstation_probe(self.prepare())

        def run_refused(reason, extra_ctx=None):
            with (extra_ctx if extra_ctx is not None else contextlib.nullcontext()):
                with self.assertRaisesRegex(pr.Refused, reason) as caught:
                    self.run_import(folder, target='live', apply=True)
            self.assertFalse(pr.live_restore_state_path().exists())
            self.assertEqual(self.ctl_calls, [])
            self.assertEqual([p.name for p in self.live_parent.iterdir() if p.name.startswith('.hermes-restore-')], [])
            return str(caught.exception)

        # Fault 1: unreadable file in live Hermes -> refused in preflight without leaking its filename.
        bad_log = self.live_home / 'logs/ZZSECRET_UNREADABLE.log'
        bad_log.parent.mkdir(parents=True, exist_ok=True)
        bad_log.write_text('secret log')
        os.chmod(bad_log, 0o000)
        try:
            real_open = os.open

            def deny_if_root(path, *a, **kw):
                if os.geteuid() == 0 and pathlib.Path(path) == bad_log:
                    raise PermissionError(13, 'Permission denied', str(path))
                return real_open(path, *a, **kw)

            msg = run_refused('cannot be read; nothing was changed', patch.object(os, 'open', side_effect=deny_if_root))
            self.assertNotIn('ZZSECRET_UNREADABLE', msg)
            self.assertTrue(pr.transport(), 'preflight refusal leaves the transport key unused')
        finally:
            os.chmod(bad_log, 0o600)
            bad_log.unlink()
            bad_log.parent.rmdir()

        # Fault 2: symlinked cron in live Hermes -> refused in preflight, target untouched.
        outside = self.base / 'outside-cron'
        outside.mkdir()
        (outside / 'sentinel.txt').write_text('keep')
        shutil.rmtree(self.live_home / 'cron')
        (self.live_home / 'cron').symlink_to(outside)
        try:
            run_refused('symlink; nothing was changed')
            self.assertEqual((outside / 'sentinel.txt').read_text(), 'keep')
        finally:
            (self.live_home / 'cron').unlink()
            shutil.copytree(self.home / 'cron', self.live_home / 'cron')

        # Fault 2b: symlinked login path in live Hermes -> refused in preflight.
        outside_auth = self.base / 'outside-auth.json'
        outside_auth.write_text('{}')
        auth_bytes = (self.live_home / 'auth.json').read_bytes()
        (self.live_home / 'auth.json').unlink()
        (self.live_home / 'auth.json').symlink_to(outside_auth)
        try:
            run_refused('symlink; nothing was changed')
        finally:
            (self.live_home / 'auth.json').unlink()
            (self.live_home / 'auth.json').write_bytes(auth_bytes)

        # Cross-mount live home -> refused before mutation.
        real_lstat = os.lstat

        def diff_dev(path, *a, **kw):
            res = real_lstat(path, *a, **kw)
            if pathlib.Path(path) == self.live_home:
                return os.stat_result((res.st_mode, res.st_ino, res.st_dev + 1, *res[3:]))
            return res

        run_refused('another filesystem', patch.object(os, 'lstat', side_effect=diff_dev))

        # Low free space -> refused before mutation.
        tiny = os.statvfs_result((4096, 4096, 100, 1, 1, 100, 100, 100, 0, 255))
        run_refused('Not enough free space', patch.object(os, 'statvfs', return_value=tiny))

        # Open chat -> refused in preview AND apply BEFORE using or destroying the transport key (a1.7).
        self.open_chats = ['chat-1']
        try:
            folder2 = self.workstation_probe(self.prepare())
            for do_apply in (False, True):
                with self.subTest(chat_apply=do_apply), self.assertRaisesRegex(pr.Refused, 'chat is open'):
                    self.run_import(folder2, target='live', apply=do_apply)
                self.assertTrue(pr.transport(), 'open-chat refusal leaves transport key unused')
            self.assertFalse(pr.live_restore_state_path().exists())
            self.assertEqual(self.tree(self.live_home), self.live_snapshot)
        finally:
            self.open_chats = []

        # Same-device bind mount at live home -> refused before mutation (a1.8).
        mountinfo = '10 1 8:1 / ' + str(self.live_home) + ' rw,relatime - ext4 /dev/sda1 rw\n'
        run_refused('is a mount point', patch.object(pr, '_read_mountinfo', return_value=mountinfo))

        # Runtime FIFO in live home does not block preflight (a1.16).
        fifo = self.live_home / 'logs/runtime.fifo'
        fifo.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(fifo)
        try:
            res = st.live_preflight(self.live_home)
            self.assertTrue(res['exists'])
        finally:
            fifo.unlink()
            fifo.parent.rmdir()

    def test_staging_verifies_inert_destination_and_refuses_collisions_without_leaking_names(self):
        clone = self.fetched(self.published())
        real_read_copy = st.read_copy

        # Fault 3: tampered cron/jobs.json, stray active deliveries.db, or missing inert archive fails before swap.
        for label, tamper, pattern in (
                ('active jobs', lambda d, r: (d / 'cron/jobs.json').write_text(json.dumps(JOBS)), 'not the verified empty store'),
                ('active delivery', lambda d, r: (d / 'cron/deliveries.db').write_bytes(b'x'), 'waiting-message store remained active'),
                ('missing inert file', lambda d, r: (d / r['inert_folder'] / 'jobs.json').unlink(), 'does not hold every disabled store')):
            with self.subTest(label):
                staged = self.live_parent / ('stage-f3-' + label.replace(' ', '-'))
                staged.mkdir(mode=0o700)

                def tampered_read(payload, identity, dest=None):
                    res = real_read_copy(payload, identity, dest=dest)
                    tamper(dest, res)
                    return res

                with patch.object(st, 'read_copy', side_effect=tampered_read):
                    with self.assertRaisesRegex(st.Said, pattern):
                        st.stage_live_copy(clone, self.owner, staged, self.live_home)
                shutil.rmtree(staged)

        # Fault 4: preserved credential path colliding with a restored symlink/file refuses instead of skipping.
        for label, add_collision, pattern in (
                ('symlink over credential parent', lambda d: (d / 'platforms').mkdir(exist_ok=True) or (d / 'platforms/whatsapp').symlink_to('/tmp'),
                 'symlink'),
                ('file over credential parent', lambda d: (d / 'platforms').mkdir(exist_ok=True) or (d / 'platforms/whatsapp').write_text('x'),
                 'collides with a restored file or link'),
                ('symlink at guide mount point', lambda d: (d / 'skills/ce-operator').symlink_to('/tmp'),
                 'symlink')):
            with self.subTest(label):
                staged = self.live_parent / ('stage-f4-' + label.replace(' ', '-'))
                staged.mkdir(mode=0o700)

                def colliding_read(payload, identity, dest=None):
                    res = real_read_copy(payload, identity, dest=dest)
                    add_collision(dest)
                    return res

                with patch.object(st, 'read_copy', side_effect=colliding_read):
                    with self.assertRaisesRegex(st.Said, pattern):
                        st.stage_live_copy(clone, self.owner, staged, self.live_home)
                shutil.rmtree(staged)

        # No backup filenames leak in stage-live JSON errors even on unfit() errors.
        bad_clone = self.fetched(self.published())
        manifest = json.loads((bad_clone / 'manifest.json').read_text())
        links_file = self.base / 'empty-links.json'
        links_file.write_text('[]')
        plain = st.tar_bytes([(st.LINKS, links_file),
                              ('cron/restored-inert/1/ZZSECRET_BACKUP_NAME', self.home / 'SOUL.md')])
        sealed = self.encrypt(plain)
        manifest['components']['supporting'].update(
            digest='tar:' + hashlib.sha256(plain).hexdigest(), files=2,
            bytes=len(sealed), sha256=hashlib.sha256(sealed).hexdigest())
        (bad_clone / 'manifest.json').write_text(json.dumps(manifest))
        (bad_clone / 'payload/supporting.tar.zst.age').write_bytes(sealed)
        staged = self.live_parent / 'stage-noleak'
        staged.mkdir(mode=0o700)
        out = io.StringIO()
        with patch('sys.stdin', io.StringIO(self.owner + '\n')), contextlib.redirect_stdout(out):
            rc = st.main(['stage-live', str(bad_clone), str(staged), str(self.live_home)])
        self.assertEqual(rc, 1)
        self.assertNotIn('ZZSECRET_BACKUP_NAME', out.getvalue())
        self.assertEqual(json.loads(out.getvalue())['names'], [])
        self.assertIn('cannot be backed up or restored', json.loads(out.getvalue())['error'])

    def test_fault_injection_at_every_swap_stage_supports_continue_and_rollback(self):
        real_rename = os.rename
        real_write_state = pr._write_live_state

        def inject_fault(kind):
            stack = contextlib.ExitStack()
            if kind == 'stop':
                def fail_stop(cmd):
                    if cmd[:2] == ['systemctl', 'stop']:
                        raise RuntimeError('simulated stop crash')
                self.ctl_hook = fail_stop
            elif kind == 'before_park':
                def fail_park(src, dst):
                    if pathlib.Path(src) == self.live_home:
                        raise OSError('simulated park crash')
                    return real_rename(src, dst)
                stack.enter_context(patch.object(os, 'rename', side_effect=fail_park))
            elif kind == 'after_park_before_state':
                def fail_write_park(doc):
                    if doc.get('stage') == 'parked_old':
                        raise OSError('simulated crash after park rename')
                    return real_write_state(doc)
                stack.enter_context(patch.object(pr, '_write_live_state', side_effect=fail_write_park))
            elif kind == 'before_swap':
                def fail_swap(src, dst):
                    if pathlib.Path(dst) == self.live_home:
                        raise OSError('simulated swap crash')
                    return real_rename(src, dst)
                stack.enter_context(patch.object(os, 'rename', side_effect=fail_swap))
            elif kind == 'after_swap_before_state':
                def fail_write_swap(doc):
                    if doc.get('stage') == 'swapped':
                        raise OSError('simulated crash after swap rename')
                    return real_write_state(doc)
                stack.enter_context(patch.object(pr, '_write_live_state', side_effect=fail_write_swap))
            elif kind == 'pause':
                # Fault 5: pause fails with a secret backup filename in stderr; it must never leak.
                self.pause_hook = lambda words: (1, '', 'failed reading ZZSECRET_PAUSE_FILENAME.md')
            elif kind == 'start':
                def fail_start(cmd):
                    if cmd[:2] == ['systemctl', 'start']:
                        raise RuntimeError('simulated start crash')
                self.ctl_hook = fail_start
            return stack

        faults = ('stop', 'before_park', 'after_park_before_state', 'before_swap',
                  'after_swap_before_state', 'pause', 'start')
        for fault in faults:
            for recovery in ('continue', 'rollback'):
                with self.subTest(fault=fault, recovery=recovery):
                    self.tearDown()
                    self.setUp()
                    folder = self.workstation_probe(self.prepare())
                    with inject_fault(fault), self.assertRaises(pr.Refused) as caught:
                        self.run_import(folder, target='live', apply=True)
                    self.ctl_hook = None
                    self.pause_hook = None
                    if fault == 'pause':
                        self.assertIn('exit 1', str(caught.exception))
                        self.assertNotIn('ZZSECRET_PAUSE_FILENAME', str(caught.exception))
                        self.assertIn(['systemctl', 'disable', hp.UNIT], self.ctl_calls)
                    state = json.loads(pr.live_restore_state_path().read_text())
                    staged, prev = pathlib.Path(state['staged_path']), pathlib.Path(state['previous_path'])
                    # At every single fault point, one complete original Hermes and one complete restored Hermes exist.
                    complete_old = self.live_home if self.live_home.exists() and (self.live_home / 'SOUL.md').read_text().startswith('Live') else prev
                    self.assertEqual(self.tree(complete_old), self.live_snapshot, 'complete previous Hermes present')
                    complete_new = staged if staged.exists() else self.live_home
                    self.assertEqual((complete_new / 'SOUL.md').read_text(), 'You are OM Hermes.\n', 'complete restored Hermes present')
                    # A brand-new --target live import is refused while unfinished.
                    folder2 = self.workstation_probe(self.prepare())
                    with self.assertRaisesRegex(pr.Refused, 'already in progress'):
                        self.run_import(folder2, target='live', apply=True)
                    # --continue preview changes nothing.
                    with contextlib.redirect_stdout(io.StringIO()) as plan_out:
                        self.assertEqual(pr.restore_continue(False), 0)
                    self.assertIn('No changes made', plan_out.getvalue())

                    if recovery == 'continue':
                        with contextlib.redirect_stdout(io.StringIO()) as cont_out:
                            self.assertEqual(pr.restore_continue(True), 0)
                        self.assertIn('Restored ' + self.revision[:12] + ' into live Hermes', cont_out.getvalue())
                        self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'You are OM Hermes.\n')
                        self.assertEqual(self.tree(prev), self.live_snapshot)
                        self.assertTrue(self.service_active)
                        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'done')
                    else:
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(pr.restore_rollback(True), 0)
                        self.assertEqual(self.tree(self.live_home), self.live_snapshot)
                        self.assertFalse(staged.exists())
                        self.assertFalse(prev.exists())
                        self.assertTrue(self.service_active)
                        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rolled_back')

    def test_missing_previous_home_refuses_rollback_and_next_restore_cleans_older_previous(self):
        folder1 = self.workstation_probe(self.prepare())
        self.assertEqual(self.run_import(folder1, target='live', apply=True)[0], 0)
        first_prev = pathlib.Path(json.loads(pr.live_restore_state_path().read_text())['previous_path'])
        self.assertTrue(first_prev.is_dir())
        # A second live restore supersedes the first previous Hermes folder.
        folder2 = self.workstation_probe(self.prepare())
        self.assertEqual(self.run_import(folder2, target='live', apply=True)[0], 0)
        second_prev = pathlib.Path(json.loads(pr.live_restore_state_path().read_text())['previous_path'])
        self.assertFalse(first_prev.exists(), 'superseded previous folder cleaned after newer restore completes')
        self.assertTrue(second_prev.is_dir())
        # If the owner removes the kept previous folder, rollback refuses cleanly without stopping Hermes.
        shutil.rmtree(second_prev)
        self.ctl_calls.clear()
        for do_apply in (False, True):
            with self.subTest(do_apply), self.assertRaisesRegex(pr.Refused, 'kept previous Hermes folder is missing'):
                pr.restore_rollback(do_apply)
        self.assertEqual(self.ctl_calls, [], 'rollback refusal never stops Hermes')
        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'done')

    def test_disabled_unit_stays_disabled_and_unknown_service_state_fails_closed(self):
        # a1.1, a2.2, a2.11, a2.12: transitional/unknown states, runtime-only enablement, and unreadable
        # mountinfo fail closed before mutation; originally disabled stays disabled.
        for bad_state in ('unknown', 'deactivating', 'activating', 'reloading'):
            with self.subTest(bad_state=bad_state):
                folder = self.workstation_probe(self.prepare())
                self.service_state_override = bad_state
                with self.assertRaisesRegex(pr.Refused, 'transitional or unknown state'):
                    self.run_import(folder, target='live', apply=True)
                self.assertFalse(pr.live_restore_state_path().exists())
                self.service_state_override = None

        for bad_enabled in ('garbage-state\n', 'enabled-runtime\n'):
            with self.subTest(bad_enabled=bad_enabled.strip()):
                folder2 = self.workstation_probe(self.prepare())
                self.enabled_state_override = bad_enabled
                with self.assertRaisesRegex(pr.Refused, 'enablement state is unsupported or unknown'):
                    self.run_import(folder2, target='live', apply=True)
                self.assertFalse(pr.live_restore_state_path().exists())
                self.enabled_state_override = None

        # a2.11: unreadable mountinfo fails closed before mutation.
        folder_m = self.workstation_probe(self.prepare())
        with patch.object(pathlib.Path, 'read_text', side_effect=OSError('no proc')):
            with self.assertRaisesRegex(pr.Refused, 'Cannot read /proc/self/mountinfo'):
                pr._check_home_mount()
        self.assertTrue(pr.transport())
        self.assertFalse(pr.live_restore_state_path().exists())
        del folder_m

        self.service_enabled = False
        self.service_active = True
        folder3 = self.workstation_probe(self.prepare())
        self.assertEqual(self.run_import(folder3, target='live', apply=True)[0], 0)
        self.assertFalse(self.service_enabled, 'originally disabled unit is not enabled by restore')
        self.assertTrue(self.service_active)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pr.restore_rollback(True), 0)
        self.assertFalse(self.service_enabled, 'originally disabled unit is not enabled by rollback')
        self.assertTrue(self.service_active)

    def test_exec_condition_skipped_start_does_not_commit_done_or_prune_previous(self):
        # a1.5 + a2.9: zero exit from systemctl start with inactive unit stays at paused, keeps unit disabled
        # and older prev intact, and retries cleanly.
        older_prev = self.live_parent / '.hermes-restore-previous-000000000001'
        older_prev.mkdir()
        (older_prev / 'marker').write_text('keep')
        folder = self.workstation_probe(self.prepare())
        self.start_stays_inactive = True
        with self.assertRaisesRegex(pr.Refused, 'did not come up active'):
            self.run_import(folder, target='live', apply=True)
        state = json.loads(pr.live_restore_state_path().read_text())
        self.assertEqual(state['stage'], 'paused')
        self.assertFalse(self.service_enabled, 'failed start leaves unit disabled')
        self.assertTrue(older_prev.exists(), 'older previous copy is not pruned until start is verified')
        self.start_stays_inactive = False
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pr.restore_continue(True), 0)
        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'done')
        self.assertTrue(self.service_enabled)
        self.assertFalse(older_prev.exists())

    def test_credentials_refreshed_during_shutdown_and_tampered_stage_before_continue(self):
        # a1.2: credential refreshed during stop is reconciled into promoted home before swap.
        def refresh_on_stop(cmd):
            if cmd[:2] == ['systemctl', 'stop']:
                (self.live_home / 'auth.json').write_text('{"t": "OM-SENTINEL-REFRESHED-TOKEN"}')
                (self.live_home / 'platforms/pairing/new-pair.json').write_text('OM-SENTINEL-NEW-PAIR')
        self.ctl_hook = refresh_on_stop
        folder = self.workstation_probe(self.prepare())
        self.assertEqual(self.run_import(folder, target='live', apply=True)[0], 0)
        self.ctl_hook = None
        self.assertEqual((self.live_home / 'auth.json').read_text(), '{"t": "OM-SENTINEL-REFRESHED-TOKEN"}')
        self.assertEqual((self.live_home / 'platforms/pairing/new-pair.json').read_text(), 'OM-SENTINEL-NEW-PAIR')

        # a1.3 + a2.5: tampered SOUL.md OR tampered .op.env before --continue is refused (never promoted).
        for rel, content in (('SOUL.md', 'TAMPERED AFTER STAGING\n'), ('.op.env', 'INJECTED=1\n')):
            with self.subTest(tampered=rel):
                self.tearDown()
                self.setUp()

                def stop_fail(cmd):
                    if cmd[:2] == ['systemctl', 'stop']:
                        raise RuntimeError('stop failed')
                self.ctl_hook = stop_fail
                folder2 = self.workstation_probe(self.prepare())
                with self.assertRaises(pr.Refused):
                    self.run_import(folder2, target='live', apply=True)
                self.ctl_hook = None
                state = json.loads(pr.live_restore_state_path().read_text())
                staged = pathlib.Path(state['staged_path'])
                (staged / rel).write_text(content)
                with self.assertRaisesRegex(pr.Refused, 'changed since verification'):
                    pr.restore_continue(True)
                self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'Live newer Hermes soul.\n')

    def test_rollback_moves_admin_epoch_and_refuses_when_epoch_cannot_move(self):
        # a1.6: rollback replacing live home bumps admin epoch and refuses if bump fails.
        store = Store()
        with patch.object(pr, 'admin_store', return_value=store):
            folder = self.workstation_probe(self.prepare())
            self.assertEqual(self.run_import(folder, target='live', apply=True)[0], 0)
            self.assertEqual(len(store.calls), 1)
            store.fail = True
            with self.assertRaisesRegex(pr.Refused, 'epoch could not be moved'):
                pr.restore_rollback(True)
            self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'You are OM Hermes.\n', 'live home untouched on epoch refusal')
            store.fail = False
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pr.restore_rollback(True), 0)
            self.assertEqual(len(store.calls), 3, 'attempted failing bump, then succeeded before rollback')
            self.assertEqual(self.tree(self.live_home), self.live_snapshot)

    def test_candidate_safety_scan_protected_layout_on_rebuild_and_waiting_counts(self):
        # a1.9: malformed config.yaml in backup fails preview & staging without leaking filenames.
        (self.home / 'config.yaml').write_text('model: [unclosed\n')
        self.assertEqual(self.preserve(), 0)
        self.revision = self.remote('rev-parse', 'main').strip()
        folder = self.workstation_probe(self.prepare())
        with self.assertRaisesRegex(pr.Refused, 'failed safety scan.*unparseable config.yaml'):
            self.run_import(folder, target='live', apply=False)
        self.assertTrue(pr.transport(), 'preview refusal keeps key')

        # a1.10: backup symlink at platforms/ refused even on rebuilt server with no live credentials.
        (self.home / 'config.yaml').unlink()
        shutil.rmtree(self.home / 'platforms')
        (self.home / 'platforms').symlink_to('/tmp/outside')
        self.assertEqual(self.preserve(), 0)
        self.revision = self.remote('rev-parse', 'main').strip()
        shutil.rmtree(self.live_home)
        self.service_active = False
        folder2 = self.workstation_probe(self.prepare())
        with self.assertRaisesRegex(pr.Refused, 'protected folder or login path is a symlink'):
            self.run_import(folder2, target='live', apply=False)

        # a1.11 + a2.7 + a2.8: real SQLite deliveries.db fixtures exercising 0, known waiting, unsupported
        # schema (no state/status column), and unrecognized state values -> unknown (None).
        for label, ddl, rows, want in (
                ('empty table', 'CREATE TABLE deliveries (id TEXT, state TEXT)', [], 0),
                ('sent only', 'CREATE TABLE deliveries (id TEXT, state TEXT)', [('d1', 'sent'), ('d2', 'delivered')], 0),
                ('queued and done', 'CREATE TABLE deliveries (id TEXT, status TEXT)', [('d1', 'queued'), ('d2', 'sent'), ('d3', 'retry')], 2),
                ('unsupported schema', 'CREATE TABLE deliveries (id TEXT, delivered_at TEXT)', [('d1', '2026-01-01')], None),
                ('unknown state value', 'CREATE TABLE deliveries (id TEXT, state TEXT)', [('d1', 'mystery')], None),
                ('missing table', 'CREATE TABLE other (id TEXT)', [('x',)], None)):
            with self.subTest(deliveries=label):
                db_path = self.base / ('deliv-' + label.replace(' ', '-') + '.db')
                con = sqlite3.connect(db_path)
                con.execute(ddl)
                if rows:
                    marks = ','.join('?' for _ in rows[0])
                    con.executemany('INSERT INTO ' + ddl.split()[2] + ' VALUES (' + marks + ')', rows)
                con.commit()
                con.close()
                got = st.count_waiting_messages(db_path)
                self.assertEqual(got, want)
                line = '\n'.join(pr.copy_lines({'files': 1, 'links': 0, 'databases': 1, 'kept': 1, 'jobs': 0, 'waiting': got, 'probe': None}))
                expect = 'unknown waiting message(s)' if want is None else str(want) + ' waiting message(s)'
                self.assertIn(expect, line)

    def test_hard_kill_and_rollback_interruptions_from_exact_on_disk_boundaries(self):
        # a1.4 + a1.13 + a2.1-a2.4 + a2.6 + a2.8: every journal-state table row from exact on-disk state.
        def seed_staged(rebuilt=False, stage='stopped'):
            self.tearDown()
            self.setUp()
            if rebuilt:
                shutil.rmtree(self.live_home)
                self.service_active = False
                self.service_enabled = False
            clone = self.fetched(self.published())
            op_id = 'aabbccddeeff'
            staged = self.live_parent / ('.hermes-restore-stage-' + op_id)
            staged.mkdir(mode=0o700)
            prev = self.live_parent / ('.hermes-restore-previous-' + op_id)
            counts = st.stage_live_copy(clone, self.owner, staged, self.live_home if not rebuilt else None)
            state = {
                'schema_version': 1, 'id': op_id, 'revision': self.revision, 'digest': '0' * 64,
                'stage': stage, 'staged_path': str(staged), 'previous_path': str(prev),
                'had_previous_home': not rebuilt, 'was_active': not rebuilt, 'was_enabled': not rebuilt,
                'epoch': None, 'candidate_digest': counts['candidate_digest'],
                'inert_folder': counts['inert_folder'], 'counts': counts,
            }
            self.service_active = False
            self.service_enabled = False
            pr._write_live_state(state)
            return state, staged, prev

        # Row 1 (a2.1): lost disable write — was_enabled=True, unit already disabled on disk, stage still 'staged'.
        for action in ('continue', 'rollback'):
            with self.subTest(lost_disable_write=action):
                seed_staged(rebuilt=False, stage='staged')
                self.service_active = True
                self.service_enabled = False  # systemctl disable already ran before crash!
                if action == 'continue':
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(pr.restore_continue(True), 0)
                    self.assertTrue(self.service_enabled, 'boot enablement reconciled and restored')
                    self.assertTrue(self.service_active)
                else:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(pr.restore_rollback(True), 0)
                    self.assertTrue(self.service_enabled, 'boot enablement reconciled and restored on rollback')
                    self.assertTrue(self.service_active)

        # a2.2: deactivating transitional state on --continue refuses before swap.
        seed_staged(rebuilt=False, stage='stopped')
        self.service_state_override = 'deactivating'
        with self.assertRaisesRegex(pr.Refused, 'transitional or unknown state'):
            pr.restore_continue(True)
        self.service_state_override = None

        # a2.3: source layout mismatch — missing parked previous on retry at parked_old, or appeared live home on rebuild.
        state, staged, prev = seed_staged(rebuilt=False, stage='parked_old')
        shutil.rmtree(self.live_home)  # live moved away, prev missing!
        with self.assertRaisesRegex(pr.Refused, 'parked previous Hermes folder is missing'):
            pr.restore_continue(True)
        state, staged, prev = seed_staged(rebuilt=True, stage='stopped')
        self.live_home.mkdir()  # unexpected live home appeared on rebuilt server!
        with self.assertRaisesRegex(pr.Refused, 'live Hermes folder appeared on this rebuilt server'):
            pr.restore_continue(True)

        # a2.4: rebuilt server credential injection into staged candidate before --continue is refused.
        state, staged, prev = seed_staged(rebuilt=True, stage='stopped')
        (staged / 'auth.json').write_text('{"injected": true}')
        with self.assertRaisesRegex(pr.Refused, 'Unexpected login or pairing entry'):
            pr.restore_continue(True)

        # a2.6: missing live directory at paused or rollback_swapped refuses without committing or pruning.
        state, staged, prev = seed_staged(rebuilt=False, stage='paused')
        os.rename(self.live_home, prev)  # live disappeared, prev exists
        with self.assertRaisesRegex(pr.Refused, 'restored live Hermes folder is missing'):
            pr.restore_continue(True)
        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'paused')
        self.assertTrue(prev.exists())

        state, staged, prev = seed_staged(rebuilt=False, stage='rollback_swapped')
        discard = self.live_parent / '.hermes-restore-stage-112233445566'
        discard.mkdir()
        state.update(rollback_from='done', rollback_discard_path=str(discard))
        pr._write_live_state(state)
        shutil.rmtree(self.live_home)  # live disappeared at rollback_swapped!
        with self.assertRaisesRegex(pr.Refused, 'live Hermes folder is missing during rollback'):
            pr.restore_rollback(True)
        self.assertTrue(discard.exists(), 'discard copy is not deleted when live dir is missing')
        self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rollback_swapped')

        # Hard-kill boundaries (Rows 3, 4, 6, 7) on both running and rebuilt servers.
        for rebuilt in (False, True):
            for boundary in ('after_park', 'after_swap'):
                for action in ('continue', 'rollback'):
                    with self.subTest(rebuilt=rebuilt, boundary=boundary, action=action):
                        state, staged, prev = seed_staged(rebuilt=rebuilt)
                        if boundary == 'after_park':
                            if not rebuilt:
                                os.rename(self.live_home, prev)
                        else:
                            if not rebuilt:
                                os.rename(self.live_home, prev)
                            state['stage'] = 'parked_old'
                            pr._write_live_state(state)
                            os.rename(staged, self.live_home)
                        if action == 'continue':
                            with contextlib.redirect_stdout(io.StringIO()):
                                self.assertEqual(pr.restore_continue(True), 0)
                            self.assertEqual((self.live_home / 'SOUL.md').read_text(), 'You are OM Hermes.\n')
                            self.assertEqual(self.service_active, not rebuilt)
                            self.assertEqual(self.service_enabled, not rebuilt)
                            self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'done')
                        else:
                            with contextlib.redirect_stdout(io.StringIO()):
                                self.assertEqual(pr.restore_rollback(True), 0)
                            if rebuilt:
                                self.assertFalse(self.live_home.exists())
                            else:
                                self.assertEqual(self.tree(self.live_home), self.live_snapshot)
                            self.assertEqual(self.service_active, not rebuilt)
                            self.assertEqual(self.service_enabled, not rebuilt)
                            self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rolled_back')

        # Rollback interrupted at EVERY rollback boundary (Rows 11-16, including actual rollback_stopped with
        # live already moved to discard, and post-swap failed restart), with --continue refused throughout.
        real_rename = os.rename
        real_ws = pr._write_live_state
        for rb_fault in ('rb_stop', 'rb_park_new', 'rb_after_park_new_kill', 'rb_move_prev',
                         'rb_after_move_prev_kill', 'rb_start_fail', 'rb_start_exec_skip'):
            with self.subTest(rb_fault=rb_fault):
                self.tearDown()
                self.setUp()
                folder = self.workstation_probe(self.prepare())
                self.assertEqual(self.run_import(folder, target='live', apply=True)[0], 0)
                stack = contextlib.ExitStack()
                if rb_fault == 'rb_stop':
                    self.ctl_hook = lambda cmd: (_ for _ in ()).throw(RuntimeError('stop boom')) if cmd[:2] == ['systemctl', 'stop'] else None
                elif rb_fault == 'rb_park_new':
                    stack.enter_context(patch.object(os, 'rename', side_effect=lambda s, d: (_ for _ in ()).throw(OSError('park boom')) if pathlib.Path(s) == self.live_home else real_rename(s, d)))
                elif rb_fault == 'rb_after_park_new_kill':
                    stack.enter_context(patch.object(pr, '_write_live_state', side_effect=lambda doc: (_ for _ in ()).throw(OSError('kill after park_new')) if doc.get('stage') == 'rollback_parked_new' else real_ws(doc)))
                elif rb_fault == 'rb_move_prev':
                    stack.enter_context(patch.object(os, 'rename', side_effect=lambda s, d: (_ for _ in ()).throw(OSError('prev boom')) if pathlib.Path(d) == self.live_home else real_rename(s, d)))
                elif rb_fault == 'rb_after_move_prev_kill':
                    stack.enter_context(patch.object(pr, '_write_live_state', side_effect=lambda doc: (_ for _ in ()).throw(OSError('kill after prev move')) if doc.get('stage') == 'rollback_swapped' else real_ws(doc)))
                elif rb_fault == 'rb_start_fail':
                    self.ctl_hook = lambda cmd: (_ for _ in ()).throw(RuntimeError('start boom')) if cmd[:2] == ['systemctl', 'start'] else None
                elif rb_fault == 'rb_start_exec_skip':
                    self.start_stays_inactive = True
                with stack, self.assertRaises(pr.Refused):
                    pr.restore_rollback(True)
                self.ctl_hook = None
                self.start_stays_inactive = False
                if rb_fault == 'rb_after_park_new_kill':
                    cur = json.loads(pr.live_restore_state_path().read_text())
                    self.assertEqual(cur['stage'], 'rollback_stopped')
                    self.assertFalse(self.live_home.exists())
                    self.assertTrue(pathlib.Path(cur['rollback_discard_path']).is_dir())
                # --continue MUST refuse while rollback is in progress.
                with self.assertRaisesRegex(pr.Refused, 'rollback is already in progress'):
                    pr.restore_continue(True)
                # Retrying --rollback apply completes cleanly from every boundary without re-prompting!
                confirms_before_retry = len(self.confirms)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(pr.restore_rollback(True), 0)
                self.assertEqual(len(self.confirms), confirms_before_retry)
                self.assertEqual(self.tree(self.live_home), self.live_snapshot)
                self.assertTrue(self.service_active)
                self.assertTrue(self.service_enabled)
                self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rolled_back')

    def test_rollback_from_done_warns_with_restore_time_and_requires_typed_confirmation(self):
        import om_manage
        folder = self.workstation_probe(self.prepare())
        code, _ = self.run_import(folder, target='live', apply=True)
        self.assertEqual(code, 0)
        # Simulate new data written after the restore completed.
        (self.live_home / 'memories/post-restore.md').write_text('Written after restore.\n')
        state = json.loads(pr.live_restore_state_path().read_text())
        self.assertEqual(state['stage'], 'done')
        completed_at = state['completed_at']
        self.assertTrue(completed_at)

        # 1. Plan output states in one plain line (with restore time) that rolling back deletes the restored Hermes and everything written since.
        with contextlib.redirect_stdout(io.StringIO()) as plan_out:
            self.assertEqual(pr.restore_rollback(False), 0)
        warn_lines = [line for line in plan_out.getvalue().splitlines() if 'deletes the restored Hermes' in line]
        self.assertEqual(len(warn_lines), 1)
        self.assertIn('everything written since the restore at ' + pr.local_time(completed_at) + '.', warn_lines[0])

        # Fallback when an older state file has stage 'done' without completed_at.
        without_ts = dict(state)
        without_ts.pop('completed_at', None)
        pr._write_live_state(without_ts)
        with contextlib.redirect_stdout(io.StringIO()) as fallback_out:
            self.assertEqual(pr.restore_rollback(False), 0)
        self.assertIn('everything written since the restore (time unknown).', fallback_out.getvalue())
        pr._write_live_state(state)

        # 2. Apply from stage 'done' enforces real typed confirmation (ROLLBACK-HERMES); refusal mutates nothing.
        self.ctl_calls.clear()
        epoch_calls = []

        def fake_stdin(tty: bool):
            return type('Tty', (io.StringIO,), {'isatty': lambda _s: tty})()

        with patch.object(om_manage, 'AUTO', set()), \
                patch.object(om_manage, 'confirm', side_effect=self._real_confirm), \
                patch.object(pr, 'bump_admin_epoch', side_effect=lambda *a: epoch_calls.append(a) or 9):
            # Non-TTY refuses cleanly without mutating live Hermes, service, or epoch.
            with patch.object(sys, 'stdin', fake_stdin(False)), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(om_manage.ConfirmationRequired) as err:
                    pr.restore_rollback(True)
            self.assertEqual(err.exception.phrase, 'ROLLBACK-HERMES')
            self.assertEqual(self.ctl_calls, [])
            self.assertEqual(epoch_calls, [])
            self.assertTrue((self.live_home / 'memories/post-restore.md').is_file())
            self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'done')

            # TTY with wrong typed phrase refuses cleanly without mutating anything.
            with patch.object(sys, 'stdin', fake_stdin(True)), \
                    patch('builtins.input', return_value='WRONG-PHRASE'), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(om_manage.ConfirmationRequired) as err:
                    pr.restore_rollback(True)
            self.assertEqual(err.exception.phrase, 'ROLLBACK-HERMES')
            self.assertEqual(self.ctl_calls, [])
            self.assertEqual(epoch_calls, [])
            self.assertTrue((self.live_home / 'memories/post-restore.md').is_file())
            self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'done')

            # TOCTOU: if a newer restore completes while waiting at the prompt, rollback refuses cleanly.
            def mutate_id_during_prompt(_msg, _phrase):
                changed = json.loads(pr.live_restore_state_path().read_text())
                changed['id'] = '000000000000' if changed['id'] != '000000000000' else '111111111111'
                pr._write_live_state(changed)

            with patch.object(om_manage, 'confirm', side_effect=mutate_id_during_prompt), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(pr.Refused, 'changed while waiting for confirmation'):
                    pr.restore_rollback(True)
            self.assertEqual(self.ctl_calls, [])
            self.assertEqual(epoch_calls, [])
            pr._write_live_state(state)

            # TTY with exact 'ROLLBACK-HERMES' completes rollback and restores the previous Hermes.
            with patch.object(sys, 'stdin', fake_stdin(True)), \
                    patch('builtins.input', return_value='ROLLBACK-HERMES'), \
                    contextlib.redirect_stdout(io.StringIO()) as ok_out:
                self.assertEqual(pr.restore_rollback(True), 0)
            self.assertIn('Rolled back live restore', ok_out.getvalue())
            self.assertEqual(self.tree(self.live_home), self.live_snapshot)
            self.assertFalse((self.live_home / 'memories/post-restore.md').exists())
            self.assertEqual(json.loads(pr.live_restore_state_path().read_text())['stage'], 'rolled_back')

        # 3. Interrupted restore stage (not 'done') rolls back without asking for ROLLBACK-HERMES.
        folder2 = self.workstation_probe(self.prepare())
        real_ws = pr._write_live_state

        def stop_at_swapped(doc):
            real_ws(doc)
            if doc.get('stage') == 'swapped':
                raise OSError('simulated stop at swapped')

        with patch.object(pr, '_write_live_state', side_effect=stop_at_swapped):
            with self.assertRaises(pr.Refused):
                self.run_import(folder2, target='live', apply=True)
        self.confirms.clear()
        with contextlib.redirect_stdout(io.StringIO()) as int_plan:
            self.assertEqual(pr.restore_rollback(False), 0)
        self.assertNotIn('deletes the restored Hermes', int_plan.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pr.restore_rollback(True), 0)
        self.assertEqual(self.confirms, [])
        self.assertEqual(self.tree(self.live_home), self.live_snapshot)


class ParserTests(unittest.TestCase):
    """The restore options, against om_hermes's own parser with the requested two-line hookup."""

    def parse(self, *words):
        import argparse
        import om_hermes
        from om_core import take_apply
        argv, do_apply = take_apply(list(words))
        ap = om_hermes.parser()
        with contextlib.suppress(argparse.ArgumentError):
            pr.restore_options(ap)          # until om_hermes.parser() makes this call itself
        return ap.parse_args(argv), do_apply

    def dispatch(self, *words):
        import om_hermes_update as upd
        a, do_apply = self.parse(*words)
        calls = []
        with patch.object(upd, 'management', side_effect=contextlib.nullcontext), \
             patch.object(pr, 'import_prepare', side_effect=lambda: calls.append('prepare') or 0), \
             patch.object(pr, 'restore_continue', side_effect=lambda app: calls.append(('continue', app)) or 0), \
             patch.object(pr, 'restore_rollback', side_effect=lambda app: calls.append(('rollback', app)) or 0), \
             patch.object(pr, 'restore_import', side_effect=lambda *x: calls.append(('import',) + x) or 0), \
             patch.object(pr, 'restore_main', side_effect=lambda *x: calls.append(('main',) + x) or 0):
            pr.restore_dispatch(a, do_apply)
        return calls

    def test_each_form_reaches_its_step(self):
        self.assertEqual(self.dispatch('restore', '--import-prepare'), ['prepare'])
        self.assertEqual(self.dispatch('restore', '--continue'), [('continue', False)])
        self.assertEqual(self.dispatch('restore', '--continue', 'apply'), [('continue', True)])
        self.assertEqual(self.dispatch('restore', '--rollback'), [('rollback', False)])
        self.assertEqual(self.dispatch('restore', '--rollback', 'apply'), [('rollback', True)])
        self.assertEqual(self.dispatch('restore', '--import', '/home/j3w1/hermes-export', '--target', 'scratch', 'apply'),
                         [('import', '/home/j3w1/hermes-export', 'scratch', True, None)])
        self.assertEqual(self.dispatch('restore', 'a' * 40, '--import', '/x', '--target', 'live'),
                         [('import', '/x', 'live', False, 'a' * 40)])
        self.assertEqual(self.dispatch('restore', 'a' * 40), [('main', 'a' * 40, False)])

    def test_mixed_or_missing_options_are_refused_by_name(self):
        for words, reason in ((('restore', '--import', '/x'), '--import needs --target'),
                              (('restore', '--target', 'scratch'), '--target belongs to --import'),
                              (('restore', '--import-prepare', 'a' * 40), '--import-prepare takes no REVISION'),
                              (('restore', '--import-prepare', '--import', '/x'), '--import-prepare takes no'),
                              (('restore', '--continue', '--rollback'), 'not both'),
                              (('restore', '--continue', '--target', 'live'), 'takes no REVISION'),
                              (('restore', '--rollback', 'a' * 40), 'takes no REVISION'),
                              (('restore',), 'needs the REVISION')):
            with self.subTest(words), self.assertRaisesRegex(pr.Refused, reason):
                self.dispatch(*words)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parse('restore', '--import', '/x', '--target', 'elsewhere')

    @unittest.skipUnless(AGE, 'age-keygen is needed for --import-prepare')
    def test_omctl_import_prepare_has_no_plan_only_and_prints_exactly_one_key(self):
        import re
        from omctl import cli, model, registry
        spec = registry.by_path(('host', 'hermes'))
        inv = model.Invocation(role='dev')
        with tempfile.TemporaryDirectory() as tmp:
            import om_hermes as hm
            buf = io.StringIO()
            with patch.object(hm, 'require_host'), \
                    patch.object(hp, 'STATE', pathlib.Path(tmp)), \
                    patch.object(hp, 'read_settings', return_value={'state_repo': 'j3w1/restore-fixture', 'branch': 'main'}), \
                    patch('sys.stdout', buf):
                rc = cli.public_dispatch(spec, ['restore', '--import-prepare'], inv)
            out = buf.getvalue()
            self.assertEqual(rc, 0, out)
            self.assertNotIn('PLAN ONLY', out)
            keys = [m.group(1) for line in out.splitlines()
                    for m in (re.match(r'^\s*(age1[02-9ac-hj-np-z]{58})\s*$', line),) if m]
            self.assertEqual(len(keys), 1, out)
            # Preview of --import without apply still shows PLAN ONLY.
            preview_buf = io.StringIO()
            with patch.object(hm, 'require_host'), patch('sys.stdout', preview_buf), \
                    patch.object(pr, 'restore_import', return_value=0):
                rc2 = cli.public_dispatch(spec, ['restore', '--import', '/synthetic/export', '--target', 'scratch'], inv)
            self.assertEqual(rc2, 0)
            self.assertIn('PLAN ONLY:', preview_buf.getvalue())


#: ssh and scp as the script calls them: each hands its words to the test, which answers as the server.
CALL = """#!/usr/bin/python3 -I
import json, os, pathlib, socket, sys
with socket.socket(socket.AF_UNIX) as s:
    s.connect(str(pathlib.Path(sys.argv[0]).with_name('answer')))
    s.sendall(json.dumps([pathlib.Path(sys.argv[0]).name, os.getcwd(), *sys.argv[1:]]).encode() + b'\\n')
    try:
        reply = json.loads(s.makefile().readline())
    except KeyboardInterrupt:
        sys.exit(130)
sys.stdout.write(reply['out'])
sys.stderr.write(reply['err'])
sys.exit(reply['rc'])
"""


@unittest.skipUnless(AGE, 'age, age-keygen and zstd are needed for the read-back tests')
class ReadBackScriptTests(RecoveryRepoCase):
    """Export-HermesRestore.ps1 -ReadBack in real PowerShell, with real git, LFS and age, an invented key and an
    invented copy. Only ssh and scp are stand-ins, answered by the server's own code. This does not show Windows
    itself, its ssh client, the owner's key or the size of a real copy."""

    prepare_unit, tree, run_import = ImportTests.unit, ImportTests.tree, ImportTests.run_import

    def setUp(self):
        pwsh = os.environ.get('OM_PWSH') or shutil.which('pwsh')
        if not pwsh:
            self.skipTest('pwsh unavailable; the read-back script was not run (set OM_PWSH)')
        super().setUp()
        # A second publication: main's tip is not the only backup there.
        (self.home / 'SOUL.md').write_text('the newer persona')
        self.assertEqual(self.preserve(), 0)
        self.newest = self.remote('rev-parse', 'main').strip()
        self.assertNotEqual(self.newest, self.published())
        self.pwsh, self.units, self.calls, self.break_at = pwsh, [], [], {}
        self.options, self.sizes, self.interruptions = [], {}, 0
        import om_hermes_update as upd
        e = self.stack.enter_context
        e(patch.object(hp, 'STATE', self.base / 'state'))
        e(patch.object(hp, 'DEPLOY_KEY', self.base / 'owner.key'))
        e(patch.object(hp, 'read_settings', side_effect=lambda: self.settings))
        e(patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())))
        e(patch.object(upd, 'as_hermes', side_effect=self.prepare_unit))
        self.tools, self.pc = self.base / 'tools', self.base / 'pc'
        self.tools.mkdir()
        self.pc.mkdir()
        for name in ('ssh', 'scp', 'delay'):
            (self.tools / name).write_text(CALL)
            (self.tools / name).chmod(0o700)

    def server(self, words):
        """One ssh or scp call, answered as the server would: (exit code, output, error)."""
        name, cwd, *args = words
        if name == 'delay':
            self.calls.append('delay ' + args[0])
            return 0, '', ''
        options = []
        while args[:1] == ['-o']:
            options.append(args[1])
            args = args[2:]
        self.options.append((name, options))
        if name == 'scp':
            quiet, source, target = args
            self.assertEqual((quiet, target.split(':')[0]), ('-q', 'dev-server'))
            self.calls.append('scp ' + source)
            local = pathlib.Path(cwd) / source
            self.sizes[source] = local.stat().st_size
            if self.interruptions and source.startswith('payload/'):
                self.interruptions -= 1
                with local.open('rb') as f:
                    pathlib.Path(target.split(':', 1)[1]).write_bytes(f.read(self.sizes[source] // 2))
                return 255, '', 'connection lost ZZMARK\n'
            shutil.copyfile(pathlib.Path(cwd) / source, target.split(':', 1)[1])
            return 0, '', ''
        self.assertEqual(args[:2], ['-T', 'dev-server'])
        self.assertEqual(len(args), 3)
        command = args[2]
        self.assertTrue(command.isascii() and '"' not in command and '\r' not in command and '\n' not in command, command)
        self.calls.append(command)
        for text, action in self.break_at.items():
            if text in command:
                changed = action(command)
                if changed is not None:
                    return changed
        if command == 'sudo -n omctl host hermes restore --import-prepare':
            with contextlib.redirect_stdout(io.StringIO()) as out:
                return pr.import_prepare(), out.getvalue(), ''
        if command.startswith('sudo '):
            before, folder, *after = command.partition('--import ')[0], *command.partition('--import ')[2].split()
            self.assertEqual((before, after), ('sudo -n omctl host hermes restore ', ['--target', 'scratch']), 'a preview only')
            try:
                code, out = self.run_import(folder, apply=False)
                return code, out, ''
            except pr.Refused as error:
                return 1, '', str(error) + '\n'
        p = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def read_back(self, repository='j3w1/private-state', server='dev-server', identity=None, timeout=240):
        import signal
        import socket
        import threading
        settings = [w for w in pr.lfs_config('j3w1/private-state') if w != '-c']
        env = {**os.environ, 'PATH': str(self.tools) + ':' + os.environ['PATH'], 'TMPDIR': str(self.pc), 'HOME': str(self.pc),
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_COUNT': str(len(settings)),
               'POWERSHELL_TELEMETRY_OPTOUT': '1'}
        for n, word in enumerate(settings):
            env['GIT_CONFIG_KEY_' + str(n)], env['GIT_CONFIG_VALUE_' + str(n)] = word.split('=', 1)
        script = ROOT / 'machines/windows/Export-HermesRestore.ps1'
        if self.interruptions:
            # Record sleeps alongside the copy calls, without waiting or changing the shipped script.
            env['READ_BACK_SCRIPT'] = str(script)
            script = self.tools / 'record-delays.ps1'
            script.write_text("""param([switch]$ReadBack, [string]$Server, [string]$Repository, [string]$Url, [string]$Identity)
function Start-Sleep([int]$Seconds) { & "$PSScriptRoot/delay" $Seconds }
& $env:READ_BACK_SCRIPT @PSBoundParameters
exit $LASTEXITCODE
""")
        result = {}
        try:
            with socket.socket(socket.AF_UNIX) as door:
                door.bind(str(self.tools / 'answer'))
                door.listen()
                door.settimeout(0.2)
                self.process = subprocess.Popen(
                    [self.pwsh, '-NoLogo', '-NoProfile', '-NonInteractive', '-File',
                     str(script), '-ReadBack', '-Server', server,
                     '-Repository', repository, '-Url', 'file://' + str(self.bare),
                     '-Identity', identity if identity is not None else str(self.base / 'owner.key')],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)

                def collect():
                    try:
                        result['out'] = self.process.communicate(timeout=timeout)[0]
                    except subprocess.TimeoutExpired as error:
                        result['timeout'] = error
                        with contextlib.suppress(OSError):
                            os.killpg(self.process.pid, signal.SIGKILL)
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            out = self.process.communicate(timeout=5)[0]
                            result['out'] = out if isinstance(out, str) else (out or b'').decode('utf-8', 'replace')

                waiting = threading.Thread(target=collect)
                waiting.start()
                while waiting.is_alive():
                    try:
                        line, _ = door.accept()
                    except TimeoutError:
                        continue
                    with line:
                        rc, out, err = self.server(json.loads(line.makefile().readline()))
                        with contextlib.suppress(OSError):
                            line.sendall(json.dumps({'rc': rc, 'out': out, 'err': err}).encode() + b'\n')
                waiting.join()
        finally:
            if getattr(self, 'process', None) is not None and self.process.poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(self.process.pid, signal.SIGKILL)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    self.process.wait(timeout=5)
            (self.tools / 'answer').unlink(missing_ok=True)
        if 'timeout' in result:
            self.fail(f'pwsh -ReadBack timed out after {timeout}s (calls: {self.calls}):\n{result.get("out", "")}')
        return self.process.returncode, result.get('out', '')

    def folder(self):
        return next(c for c in self.calls if c.startswith('mkdir ')).split()[1].rpartition('/')[0]

    def assert_nothing_left(self, out):
        self.assertFalse(os.path.lexists(self.folder()), out)
        self.assertEqual([p.name for p in self.pc.iterdir() if 'hermes' in p.name], [], out)
        self.assertFalse(st.RESTORE_TMP.exists())
        self.assertFalse(pr.scratch_root().exists())

    def export(self, command):
        return json.loads((pathlib.Path(command.split('--import ')[1].split()[0]) / pr.EXPORT).read_text())

    def test_one_command_reads_the_newest_backup_back(self):
        live, sent = self.tree(self.home), []
        self.break_at = {'--target scratch': lambda c: sent.append(self.export(c))}
        code, out = self.read_back()
        self.assertEqual(code, 0, out)
        self.assertRegex(out.rstrip().splitlines()[-1], r'^PASSED: [1-9][0-9,]* files read back and compared$')
        self.assertEqual([doc['revision'] for doc in sent], [self.newest], 'the tip of main, not an older backup')
        self.assertIn('ends by itself within 24 hours', out)
        self.assertNotIn('AGE-SECRET-KEY', out)
        for name in ('SOUL.md', 'state.db', 'sessions/saved'):
            self.assertNotIn(name, out)
        self.assertEqual([c for c in self.calls if 'rm -r' in c or ' apply' in c], [])
        self.assertEqual(self.tree(self.home), live)
        self.assert_nothing_left(out)

    def test_pasted_answers_keep_spaces_inside_the_path(self):
        key = self.base / 'key with spaces'
        shutil.copyfile(self.base / 'owner.key', key)
        code, out = self.read_back(identity=f'  "{key}"  ', repository=" 'j3w1/private-state' ", server=' "dev-server" ')
        self.assertEqual(code, 0, out)
        self.assertNotIn(str(key), out)
        self.assert_nothing_left(out)

    def test_interrupted_file_restarts_without_repeating_the_other_files(self):
        self.interruptions = 1
        code, out = self.read_back()
        self.assertEqual(code, 0, out)
        self.assertIn('PASSED:', out)
        self.assertNotIn('ZZMARK', out)
        sources = [c[4:] for c in self.calls if c.startswith('scp ')]
        self.assertEqual(sources, [pr.EXPORT, sources[1], *list(self.sizes)[1:]])
        self.assertTrue(sources[1].startswith('payload/'))
        self.assert_retry_delays(out, [5])
        self.assertEqual([line for line in out.splitlines() if line.startswith('Copying ')],
                         [f'Copying {i} of {len(self.sizes)} ({size} bytes)' for i, size in enumerate(self.sizes.values(), 1)])
        for name, options in self.options:
            self.assertEqual(options, ['ServerAliveInterval=15', 'ServerAliveCountMax=4'], name)
        self.assert_nothing_left(out)

    def assert_retry_delays(self, out, delays):
        first = next(c for c in self.calls if c.startswith('scp payload/'))
        self.assertEqual([c for c in self.calls if c == first or c.startswith('delay ')],
                         [first] + [c for seconds in delays for c in (f'delay {seconds}', first)])
        self.assertEqual([line for line in out.splitlines() if line.startswith('Copy failed.')],
                         [f'Copy failed. Trying file 2 again in {seconds} seconds.' for seconds in delays])

    def test_three_broken_copies_stop_and_clean_up_or_name_the_leftover(self):
        for disconnected in (False, True):
            with self.subTest(disconnected=disconnected):
                self.calls.clear()
                self.interruptions = 4
                if disconnected:
                    self.break_at = {'rm -f ': lambda c: (255, '', 'still down ZZMARK\n')}
                code, out = self.read_back()
                folder = pathlib.Path(self.folder())
                self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
                copies = [c for c in self.calls if c.startswith('scp payload/')]
                self.assertEqual(len(copies), 3, out)
                self.assertEqual(len(set(copies)), 1)
                self.assert_retry_delays(out, [5, 15])
                self.assertFalse(any('--target scratch' in c for c in self.calls))
                self.assertEqual((code, out.rstrip().splitlines()[-1]), (1, 'FAILED at: copying to the server'), out)
                self.assertIn('after 3 attempts', out)
                self.assertNotIn('PASSED', out)
                self.assertNotIn('ZZMARK', out)
                if disconnected:
                    self.assertTrue((folder / copies[0][4:]).is_file())
                    self.assertIn('May still be on the server, encrypted: ' + str(folder), out)
                else:
                    self.assert_nothing_left(out)

    def test_an_extra_blank_line_is_not_a_single_folder_reply(self):
        self.break_at = {'mktemp': lambda c: (0, '/tmp/hermes-read-back.Abcdef0123\r\n\r\n', '')}
        code, out = self.read_back()
        self.assertEqual((code, out.rstrip().splitlines()[-1]), (1, 'FAILED at: copying to the server'), out)
        self.assertIn('The server did not make the folder', out)
        self.assertFalse(any('Abcdef0123' in c for c in self.calls))

    def test_a_failure_names_its_step_and_leaves_nothing(self):
        def spoil(command):
            part = pathlib.Path(command.split('--import ')[1].split()[0]) / 'payload/personal.tar.zst.age'
            data = part.read_bytes()
            part.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))

        def other_print(command):
            return 0, self.proof('a' * 64) + self.READ + '\n', ''

        def phrase_in_a_name(command):
            digest_ = digest(pathlib.Path(command.split('--import ')[1].split()[0]) / pr.EXPORT)
            return 0, self.proof(digest_) + '  no release ships    skills/x' + self.READ + '\n', ''
        for text, action, step in (('--target scratch', spoil, 'reading back on the server'),
                                   ('--target scratch', other_print, 'reading back on the server'),
                                   ('--target scratch', phrase_in_a_name, 'reading back on the server'),
                                   ('--target scratch', lambda c: (1, 'ZZMARK\n', 'refused: ZZMARK\n'), 'reading back on the server'),
                                   ('--import-prepare', lambda c: (1, '', 'sudo: a password is required\n'),
                                    'asking the server for a one-time key'),
                                   ('mktemp', lambda c: (0, '/home/x\n', ''), 'copying to the server')):
            with self.subTest(step=step, action=getattr(action, '__name__', '')):
                self.calls.clear()
                self.break_at = {text: action}
                code, out = self.read_back()
                self.assertEqual(code, 1, out)
                self.assertEqual(out.rstrip().splitlines()[-1], 'FAILED at: ' + step)
                self.assertNotIn('PASSED', out)
                self.assertNotIn('ZZMARK', out, 'what the server prints is not shown')
                self.assertNotIn('/home/x', ' '.join(self.calls), 'a folder this run did not make is never touched')
                if any(c.startswith('mkdir ') for c in self.calls):
                    self.assert_nothing_left(out)
                self.assertEqual([p.name for p in self.pc.iterdir() if 'hermes' in p.name], [], out)

    READ = '  Read back            3 files, 0 links and 1 databases, exactly as backed up'

    def proof(self, value):
        return '  Export SHA-256       ' + value + ' (compare with what Export-HermesRestore.ps1 printed)\n'

    def test_a_backup_in_the_older_form_is_refused_on_the_pc(self):
        manifest = {**json.loads(self.remote('show', 'main:manifest.json')), 'schema_version': 2}
        env = {**os.environ, **pr.git_env(), 'GIT_INDEX_FILE': str(self.base / 'older.index')}

        def bare(*args, text=None):
            return subprocess.run(['git', '--git-dir', str(self.bare), '-c', 'user.name=t', '-c', 'user.email=t@x', *args], env=env,
                                  input=text, capture_output=True, text=True, check=True).stdout.strip()
        bare('read-tree', 'main')
        bare('update-index', '--add', '--cacheinfo', '100644,' + bare('hash-object', '-w', '--stdin', text=json.dumps(manifest)) + ',manifest.json')
        bare('update-ref', 'refs/heads/main', bare('commit-tree', bare('write-tree'), '-p', 'main', '-m', 'older form'))
        code, out = self.read_back()
        self.assertEqual((code, out.rstrip().splitlines()[-1]), (1, 'FAILED at: exporting on this PC'), out)
        self.assertIn('older form', out)
        self.assertEqual([c for c in self.calls if 'mktemp' in c or 'scp' in c], [], 'nothing went to the server')

    def test_a_wrong_repository_ends_like_every_failure(self):
        code, out = self.read_back(repository='someone/else')
        self.assertEqual((code, out.rstrip().splitlines()[-1]), (1, 'FAILED at: checking what was entered'), out)
        self.assertEqual(self.calls, [])

    def test_a_folder_the_pc_cannot_remove_stops_neither_the_server_cleanup_nor_the_result(self):
        self.break_at = {'--target scratch': lambda c: self.pc.chmod(0o500)}
        try:
            code, out = self.read_back()
        finally:
            self.pc.chmod(0o700)                # before the fixture removes its folders
        self.assertFalse(os.path.lexists(self.folder()), out)
        self.assertIn('Left on this PC, encrypted: ' + str(self.pc), out)
        self.assertRegex(out.rstrip().splitlines()[-1], '^PASSED: ')
        self.assertEqual(code, 0, out)

    def test_a_file_that_is_not_ours_keeps_the_folder(self):
        def lay(command):
            (pathlib.Path(command.split('--import ')[1].split()[0]) / 'theirs').write_text('x')
        self.break_at = {'--target scratch': lay}
        code, out = self.read_back()
        folder = pathlib.Path(self.folder())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.assertEqual(code, 0, out)
        self.assertEqual([p.name for p in folder.iterdir()], ['theirs'], out)
        self.assertIn(str(folder), out)

    def test_an_abort_leaves_nothing(self):
        import signal

        def abort(command):
            os.killpg(self.process.pid, signal.SIGINT)
            return 130, '', ''
        self.break_at = {'--target scratch': abort}
        _, out = self.read_back()                       # the code is PowerShell's own after Ctrl+C: 0
        self.assertEqual(out.rstrip().splitlines()[-1], 'FAILED at: reading back on the server', out)
        self.assertNotIn('PASSED', out)
        self.assert_nothing_left(out)

    def test_abort_during_remote_cleanup_after_failure_prints_failed(self):
        import signal

        def abort_cleanup(command):
            os.killpg(self.process.pid, signal.SIGINT)
            return 130, '', ''
        self.break_at = {'--target scratch': lambda c: (1, '', 'refused\n'), 'rm -f ': abort_cleanup}
        _, out = self.read_back()
        folder = pathlib.Path(self.folder())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.assertEqual(out.rstrip().splitlines()[-1], 'FAILED at: reading back on the server', out)
        self.assertNotIn('PASSED', out)
        self.assertIn('Could not confirm removal', out)
        self.assertIn(str(folder), out)

    def test_abort_during_remote_cleanup_after_success_preserves_passed(self):
        import signal

        def abort_cleanup(command):
            os.killpg(self.process.pid, signal.SIGINT)
            return 130, '', ''
        self.break_at = {'rm -f ': abort_cleanup}
        _, out = self.read_back()
        folder = pathlib.Path(self.folder())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.assertRegex(out.rstrip().splitlines()[-1], r'^PASSED: [1-9][0-9,]* files read back and compared$', out)
        self.assertIn('Could not confirm removal', out)
        self.assertIn(str(folder), out)

    def test_retry_announces_file_and_attempt_number_without_names(self):
        self.interruptions = 1
        code, out = self.read_back()
        self.assertEqual(code, 0, out)
        retry_lines = [line for line in out.splitlines() if line.startswith('Retrying file ')]
        self.assertEqual(retry_lines, ['Retrying file 2 (attempt 2 of 3).'], out)
        self.assert_nothing_left(out)

    def test_stalled_powershell_is_stopped_and_reports_timeout(self):
        import time

        def stall(command):
            time.sleep(5)
            return 0, '', ''
        self.break_at = {'--import-prepare': stall}
        with self.assertRaisesRegex(AssertionError, r'pwsh -ReadBack timed out after 1s'):
            self.read_back(timeout=1)
        self.assertIsNotNone(self.process.poll(), 'stalled PowerShell must be stopped')


class ExportScriptTests(unittest.TestCase):
    """machines/windows/Export-HermesRestore.ps1 cannot run here (no pwsh); its contract with dev is checked
    from the text: what it writes is what read_export accepts, and the plaintext never reaches disk."""

    script = (ROOT / 'machines/windows/Export-HermesRestore.ps1').read_text()

    def test_printed_export_command_names_the_configured_repository(self):
        command = next(line for line in pr.import_steps('a' * 40, repo='j3w1/restore-fixture').splitlines() if 'pwsh -NoProfile' in line)
        self.assertIn('-Repository j3w1/restore-fixture', command)
        for option in ('-Recipient ', '-Identity ', '-Out ', '-Apply'):
            self.assertIn(option, command)
        self.assertIn("-Revision " + "a" * 40, command)

    def test_export_repository_guidance_keeps_the_builtin_as_a_placeholder(self):
        fallback = hp.SETTINGS_DEFAULT['state_repo']
        for settings in ({}, {'state_repo': fallback}):
            with self.subTest(settings=settings), patch.object(hp, 'read_settings', lambda: settings):
                self.assertIn('-Repository "<your state repository>"', hp.restore_repository_option())
        with patch.object(hp, 'read_settings', side_effect=OSError):
            self.assertIn('state_repo from /etc/om/hermes.json', hp.restore_repository_option())
        with patch.object(hp, 'read_settings', lambda: {'state_repo': 'j3w1/restore-fixture'}):
            self.assertIn('-Repository j3w1/restore-fixture', hp.restore_repository_option())

    def test_it_writes_what_dev_reads(self):
        for field in ("kind='" + pr.EXPORT_KIND + "'", 'schema=1', 'repo=$Repository', 'revision=$Revision',
                      'recipient=$Recipient', 'manifest_sha256=$ManifestSha', 'files=$Files', 'sha256=', 'bytes='):
            self.assertIn(field, self.script)
        self.assertIn("'^payload/[A-Za-z0-9._-]+\\.tar\\.zst\\.age$'", self.script)
        self.assertEqual(pr.COMPONENT_FILE.pattern, r'payload/[A-Za-z0-9._-]+\.tar\.zst\.age\Z')
        self.assertIn("'^" + hp.AGE_RECIPIENT.pattern.replace('\\Z', '$') + "'", self.script, 'the same recipient rule')

    def test_plan_by_default_and_the_plaintext_stays_in_a_pipe(self):
        self.assertIn('#requires -Version 7.2', self.script)
        self.assertLess(self.script.index("if (-not $Apply) {Write-Host 'No changes made."), self.script.index('Invoke-Git @('))
        self.assertIn('$D.StandardOutput.BaseStream.CopyTo($E.StandardInput.BaseStream)', self.script)
        for forbidden in ('Out-File', 'Set-Content', '--decrypt --output', 'Get-Content -LiteralPath $Identity',
                          'Get-Content $Identity'):
            self.assertNotIn(forbidden, self.script)

    def test_it_exports_only_the_published_objects_from_a_fresh_clone(self):
        self.assertIn("'clone','-q','--no-checkout','--config','core.autocrlf=false'", self.script)
        self.assertIn("if ($Fetched -cne $Oid) {throw", self.script)
        self.assertIn("if ($Head -cne $Revision)", self.script)
        self.assertIn('EXPORT SHA-256: $Digest', self.script)
        self.assertIn('Remove-Item -LiteralPath $Work -Recurse -Force', self.script)
        self.assertIn('throw "Refusing reparse point: $Path"', self.script)

    def test_every_native_call_checks_its_exit_status(self):
        self.assertIn('if ($LASTEXITCODE -ne 0) {throw "git $($Arguments[0]) failed', self.script)
        self.assertIn('if ($D.ExitCode -ne 0)', self.script)
        self.assertIn('if ($E.ExitCode -ne 0)', self.script)
        self.assertIn('Retrying file $Index (attempt $Attempt of 3).', self.script)

    def test_readback_finally_uses_net_cleanup_so_ctrl_c_cannot_drop_result(self):
        block = self.script.split('if ($ReadBack) {', 1)[1].split('if ($Revision -notmatch', 1)[0]
        finally_part = block.split('    finally {', 1)[1]
        for cmdlet in ('Test-Path', 'Remove-Item', 'Write-Host'):
            self.assertNotIn(cmdlet, finally_part)
        self.assertIn('[IO.Directory]::Exists($Local)', finally_part)
        self.assertIn('[IO.Directory]::Delete($Local,$true)', finally_part)


if __name__ == '__main__':
    unittest.main()
