"""OM Hermes preservation and restore, against a real local bare repository with Git LFS over
file://. Encryption is replaced by a stand-in that, like age, never repeats its output and
carries no plaintext; everything else is the real capture, commit, push and read-back."""
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_hermes_paths as hp
import om_hermes_preserve as pr
import om_hermes_state as st

SENTINELS = ('OM-SENTINEL-ENV', 'OM-SENTINEL-AUTH', 'OM-SENTINEL-PAIR', 'OM-SENTINEL-TRANSCRIPT', 'OM-SENTINEL-TITLE')
RECIPIENT = 'age1' + 'q' * 58


SESSION_SCHEMA = """create table sessions(id text primary key, parent_session_id text);
create table messages(id integer primary key, session_id text, role text, content text);
create virtual table messages_fts using fts5(content);
create trigger messages_fts_insert after insert on messages begin
insert into messages_fts(rowid, content) values (new.id, new.content); end;
insert into sessions values('s1', null);"""


def say(home, text):
    """One more message in the session database of `home`, which is made when it is missing."""
    con = sqlite3.connect(home / 'state.db')
    if not con.execute("select 1 from sqlite_master where name = 'messages'").fetchone():
        con.executescript(SESSION_SCHEMA)
    con.execute("insert into messages(session_id, role, content) values('s1', 'user', ?)", (text,))
    con.commit()
    con.close()


def fake_seal(plain, recipient, out):
    out.write_bytes(b'age-encryption.org/v1\n-> X25519 FAKE\n' + hashlib.sha256(plain).digest() + os.urandom(32))


class ClassifyTests(unittest.TestCase):
    def test_credentials_are_excluded_and_every_other_file_has_its_part(self):
        cases = {'.env': 'excluded', 'auth.json': 'excluded', 'platforms/whatsapp/session/creds.json': 'excluded',
                 'platforms/pairing/x.json': 'excluded', 'state-snapshots/a/.env': 'excluded', 'logs/agent.log': 'excluded',
                 'state.db-wal': 'excluded', 'state.db': 'db', 'cron/executions.db': 'db', 'sessions/saved/a.json': 'sessions',
                 'SOUL.md': 'personal', 'memories/MEMORY.md': 'personal', 'skills/x/SKILL.md': 'personal',
                 'memories/travel-journal': 'personal', 'skills/x/uv.lock': 'personal', 'kanban/x.lock': 'excluded',
                 'skills/x/.git/config': 'personal', 'skills/x/.lfsconfig': 'personal', 'kanban/board.json': 'supporting',
                 'config.yaml': 'supporting',
                 # 2.28.1: the running gateway's bookkeeping is runtime; its durable neighbours are not.
                 'gateway-starts.log': 'excluded', 'spawn-ledger.json': 'excluded', 'state/gateway.heartbeat': 'excluded',
                 'state/gateway.lifecycle.json': 'excluded', 'cron/ticker_heartbeat': 'excluded',
                 'cron/ticker_last_success': 'excluded', 'channel_directory.json': 'excluded',
                 'runtime/active_sessions.json': 'excluded', 'channel_aliases.json': 'supporting',
                 'state/other.json': 'supporting', 'cron/jobs.json': 'personal', '.hermes_history': 'supporting',
                 'models_dev_cache.json': 'supporting'}
        for rel, want in cases.items():
            with self.subTest(rel):
                self.assertEqual(st.classify(rel)[0], want)


@unittest.skipUnless(shutil.which('git-lfs'), 'git-lfs is needed for the preservation repository tests')
class PreserveRepoCase(unittest.TestCase):
    """A real local bare repository with Git LFS, a Hermes home, and stand-in release trees for the
    skill sources, so no test reads this machine's installed Hermes or CE release."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        base = pathlib.Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls._bare_template = base / 'remote.git'
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(cls._bare_template)], check=True, env=env)
        # Git's automatic maintenance after the seed push runs in the foreground, so nothing still writes to the
        # template (objects/maintenance.lock) while a test copies it; the settings are removed again, leaving
        # the template's config exactly as git init wrote it.
        quiet = ('maintenance.autoDetach', 'gc.autoDetach')
        for key in quiet:
            subprocess.run(['git', '--git-dir', str(cls._bare_template), 'config', key, 'false'], check=True, env=env)
        seed = base / 'seed'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True, env=env)
        (seed / 'README.md').write_text('# om-assist-state\n')
        for args in (['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@x', 'commit', '-qm', 'init'],
                     ['push', '-q', str(cls._bare_template), 'main']):
            subprocess.run(['git', '-C', str(seed), *[w for k in quiet for w in ('-c', k + '=false')], *args],
                           check=True, env=env)
        for section in ('maintenance', 'gc'):
            subprocess.run(['git', '--git-dir', str(cls._bare_template), 'config', '--remove-section', section],
                           check=True, env=env)

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.base, self.bare, self.home = base, base / 'remote.git', base / 'hermes'
        # Every test pushes and may corrupt its remote: copy objects too, never share or hard-link them.
        shutil.copytree(self._bare_template, self.bare)
        self.make_home()
        url = 'file://' + str(self.bare)
        real_lfs = pr.lfs_config
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        for name, value in (('PRESERVE', base / 'preserve'), ('STATE', base / 'state'),
                            ('PRESERVATIONS', base / 'state/preservations.jsonl')):
            e(patch.object(hp, name, value))
        (base / 'preserve').mkdir()
        e(patch.object(pr, 'REPO_DIR', base / 'preserve/repo'))
        e(patch.object(pr, 'STAGING', base / 'preserve/staging'))
        e(patch.object(pr, 'KNOWN_HOSTS', base / 'preserve/known_hosts'))
        self.default_mem_root = pr.MEMORY_SCRATCH_ROOT
        self.mem_root = base / 'mem-scratch'
        e(patch.object(pr, 'MEMORY_SCRATCH_ROOT', self.mem_root))
        e(patch.object(pr, 'remote_url', return_value=url))
        e(patch.object(pr, 'lfs_config', side_effect=lambda repo: [w if not w.startswith('lfs.url=') else 'lfs.url=' + url
                                                                   for w in real_lfs(repo)]))
        e(patch.object(st, 'HERMES_HOME', self.home))
        e(patch.object(st, 'CAPTURE_TMP', base / 'capture-tmp'))
        e(patch.object(st, 'seal', side_effect=fake_seal))
        self.sources = {'hermes': base / 'release/src/skills', 'ce': base / 'kit/templates/hermes-seed/skills'}
        for root in self.sources.values():
            root.mkdir(parents=True)
        e(patch.dict(st.SKILL_SOURCES, self.sources, clear=True))
        e(contextlib.redirect_stdout(io.StringIO()))
        self.settings = hp.validate_settings({'state_repo': 'j3w1/private-state', 'age_recipient': RECIPIENT, 'lfs_cap_bytes': 10 * 1024**2})

    def tearDown(self):
        self.stack.close()
        self.t.cleanup()

    def make_home(self):
        h = self.home
        (h / 'memories').mkdir(parents=True)
        (h / 'SOUL.md').write_text('You are OM Hermes.\n')
        (h / 'memories/MEMORY.md').write_text('Casey prefers short answers.\n')
        (h / 'skills/om-example').mkdir(parents=True)
        (h / 'skills/om-example/SKILL.md').write_text('---\nname: om-example\n---\n')
        (h / '.env').write_text('OPENAI_API_KEY=OM-SENTINEL-ENV-1\n')
        (h / 'auth.json').write_text('{"t": "OM-SENTINEL-AUTH-2"}')
        (h / 'platforms/pairing').mkdir(parents=True)
        (h / 'platforms/pairing/p.json').write_text('OM-SENTINEL-PAIR-3')
        (h / 'sessions/saved').mkdir(parents=True)
        (h / 'sessions/saved/a.json').write_text('{"title": "OM-SENTINEL-TITLE-5"}')
        say(h, 'OM-SENTINEL-TRANSCRIPT-4')

    def preserve(self):
        """One preserve apply, with the om-hermes unit replaced by the same code in-process."""
        head = pr.remote_head('j3w1/private-state', 'main')
        pr.checkout('j3w1/private-state', 'main')
        pr.git('r', pr.REPO_DIR, 'checkout', '-q', '-B', 'main', head)
        pr.git('r', pr.REPO_DIR, 'reset', '-q', '--hard', head)
        staging = pr.STAGING / os.urandom(4).hex()
        staging.parent.mkdir(parents=True, exist_ok=True)
        result = st.capture(staging, self.settings['age_recipient'], pr.capture_previous('j3w1/private-state', head))
        try:
            return pr.publish('j3w1/private-state', 'main', head, staging, result, self.settings)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def remote(self, *args):
        return subprocess.run(['git', '--git-dir', str(self.bare), *args], capture_output=True, text=True,
                              env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null')).stdout

    def records(self):
        return [json.loads(l) for l in hp.PRESERVATIONS.read_text().splitlines()]


class PublishTests(PreserveRepoCase):
    def test_publish_reads_back_and_an_unchanged_state_commits_nothing(self):
        self.assertEqual(self.preserve(), 0)
        head = self.remote('rev-parse', 'main').strip()
        files = self.remote('ls-tree', '-r', '--name-only', 'main').split()
        self.assertIn('payload/databases.tar.zst.age', files); self.assertIn('manifest.json', files)
        pointer = self.remote('show', 'main:payload/databases.tar.zst.age')
        self.assertTrue(pointer.startswith('version https://git-lfs.github.com/spec/v1'))
        oid = pointer.split('sha256:')[1].split()[0]
        self.assertTrue((self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid).is_file(), 'the real object was uploaded')
        row = self.records()[-1]
        self.assertEqual((row['result'], row['branch']), ('published', 'main'))
        self.assertEqual(row['copied_at'], self.remote('show', '-s', '--format=%cI', head).strip())
        later = pr.iso_now() + dt.timedelta(days=5)
        with patch.object(pr, 'iso_now', return_value=later):
            self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head, 'no commit from timestamps or re-encryption')
        row = self.records()[-1]
        self.assertEqual((row['result'], row['branch'], row['copied_at']), ('no-change', 'main', later.isoformat()))

    def test_no_sentinel_reaches_git_history(self):
        self.preserve()
        say(self.home, 'more')
        self.preserve()
        history = self.remote('log', '-p', '--all') + self.remote('show', 'main:manifest.json')
        for sentinel in SENTINELS:
            self.assertNotIn(sentinel, history, sentinel)
        for p in (self.bare / 'lfs/objects').rglob('*'):
            if p.is_file():
                self.assertNotIn(b'OM-SENTINEL', p.read_bytes())
        manifest = json.loads(self.remote('show', 'main:manifest.json'))
        self.assertNotIn('created_at', json.dumps(manifest))

    def test_a_changed_store_replaces_only_its_component(self):
        self.preserve()
        before = json.loads(self.remote('show', 'main:manifest.json'))['components']
        say(self.home, 'new turn')
        self.preserve()
        after = json.loads(self.remote('show', 'main:manifest.json'))['components']
        self.assertNotEqual(before['databases']['digest'], after['databases']['digest'])
        self.assertEqual(before['sessions']['digest'], after['sessions']['digest'])
        self.assertEqual(len(pr.pointer_sizes('r')), 5, 'sizes come from distinct pointers across history')

    def test_over_the_cap_nothing_is_pushed(self):
        head = self.remote('rev-parse', 'main').strip()
        self.settings = dict(self.settings, lfs_cap_bytes=10)
        with self.assertRaisesRegex(pr.Refused, 'over lfs_cap_bytes'):
            self.preserve()
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head)

    def test_an_unexpected_remote_edit_is_never_overwritten(self):
        self.preserve()
        other = self.base / 'other'
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1')
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(other)], check=True, env=env)
        (other / 'NOTE.md').write_text('owner edit\n')
        subprocess.run(['git', '-C', str(other), 'add', 'NOTE.md'], check=True, env=env)
        subprocess.run(['git', '-C', str(other), '-c', 'user.name=o', '-c', 'user.email=o@x', 'commit', '-qm', 'owner'],
                       check=True, env=env)
        subprocess.run(['git', '-C', str(other), 'push', '-q', 'origin', 'main'], check=True, env=env)
        owner = self.remote('rev-parse', 'main').strip()
        say(self.home, 'x')
        staging = pr.STAGING / 'moved'
        staging.parent.mkdir(parents=True, exist_ok=True)
        stale = pr.git('r', pr.REPO_DIR, 'rev-parse', 'HEAD').stdout.strip()
        result = st.capture(staging, RECIPIENT, pr.capture_previous('r', stale))
        with self.assertRaisesRegex(pr.Refused, 'moved'):
            pr.publish('j3w1/private-state', 'main', stale, staging, result, self.settings)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), owner)

    def test_a_rejected_push_leaves_the_next_preserve_able_to_publish(self):
        # Review R1b m1: the stale local commit made every later preserve report a divergence.
        self.test_an_unexpected_remote_edit_is_never_overwritten()
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.records()[-1]['result'], 'published')
        self.assertIn('NOTE.md', self.remote('ls-tree', '--name-only', 'main'), 'the owner edit is kept')

    def test_a_fresh_checkout_of_unchanged_state_commits_nothing(self):
        # Review R1b m2: reused components are pointers in a fresh clone.
        self.preserve()
        head = self.remote('rev-parse', 'main').strip()
        shutil.rmtree(pr.REPO_DIR)
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head)
        self.assertEqual(self.records()[-1]['result'], 'no-change')

    def test_a_lost_push_answer_is_settled_by_reading_the_remote(self):
        real = pr.git
        def lossy(repo, cwd, *args, **kw):
            p = real(repo, cwd, *args, **kw)
            if args and args[0] == 'push':
                return subprocess.CompletedProcess(p.args, 128, '', 'fatal: the remote end hung up unexpectedly')
            return p
        with patch.object(pr, 'git', side_effect=lossy):
            self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.records()[-1]['result'], 'published')

    def test_an_incomplete_capture_never_reaches_publication(self):
        with patch.object(st, 'inventory', return_value={'rows': [], 'errors': ['kanban/x: unreadable']}):
            self.assertFalse(st.capture(self.base / 'st-x', RECIPIENT, {})['complete'])
        import om_hermes_update as upd
        with patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
             patch.object(upd, 'running', return_value={'state': 'inactive'}), \
             patch.object(upd, 'as_hermes', return_value=(0, json.dumps({'complete': False, 'errors': ['x']}), '')):
            with self.assertRaisesRegex(pr.Refused, 'incomplete'):
                pr.capture(self.base / 'st-y', RECIPIENT, {})


def sha(text):
    import hashlib
    return hashlib.sha256(text.encode()).hexdigest()


class RuntimeChurnTests(PreserveRepoCase):
    """2.28.1: the first live preserve apply published 448e8b5, and the one right after it published
    4c3c4fb, with only the encrypted supporting component changed. preserve apply stops Hermes to
    capture and starts it again before uploading; the start and ~100 s of running rewrote seven
    files of the gateway's own bookkeeping (docs/agents/HERMES.md). Two preserves with nothing done in
    between must now publish nothing, and a real change must still publish."""

    def durable(self):
        h = self.home
        (h / 'channel_aliases.json').write_text('{"whatsapp": {}}\n')
        (h / '.hermes_history').write_text('+/help\n')
        (h / 'kanban').mkdir(exist_ok=True)
        (h / 'kanban/board.json').write_text('{"cards": []}\n')

    def gateway_cycle(self, n):
        """What one Hermes start, a little running and a clean stop write, as Hermes writes them."""
        import time
        h, now = self.home, time.time() + n
        with open(h / 'gateway-starts.log', 'a') as f:
            f.write(repr(now) + '\n')
        (h / 'spawn-ledger.json').write_text(json.dumps([{'pid': 4000 + n, 'create_time': now, 'purpose': 'gateway'}]))
        (h / 'state').mkdir(exist_ok=True)
        (h / 'state/gateway.heartbeat').write_text(json.dumps({'pid': 4000 + n, 'updated_at': str(now),
                                                               'mem': {'rss_kib': 1000 + n}}))
        (h / 'state/gateway.lifecycle.json').write_text(json.dumps({'phase': 'exited', 'pid': 4000 + n,
                                                                    'started_at': str(now)}))
        (h / 'cron').mkdir(exist_ok=True)
        (h / 'cron/ticker_heartbeat').write_text(repr(now))
        (h / 'cron/ticker_last_success').write_text(repr(now))
        (h / 'channel_directory.json').write_text(json.dumps({'updated_at': str(now), 'platforms': {}}))
        (h / 'runtime').mkdir(exist_ok=True)
        (h / 'runtime/active_sessions.json').write_text(json.dumps({'entries': [] if n % 2 else [{'pid': n}]}))

    def lfs_objects(self):
        return sorted(p.name for p in (self.bare / 'lfs/objects').rglob('*') if p.is_file())

    def test_a_pause_and_resume_with_no_activity_publishes_nothing(self):
        self.durable()
        self.gateway_cycle(1)
        self.assertEqual(self.preserve(), 0)
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        for n in (2, 3):                        # resume after the capture, run, pause for the next
            self.gateway_cycle(n)
            self.assertEqual(self.preserve(), 0)
            self.assertEqual(self.remote('rev-parse', 'main').strip(), head, 'no commit')
            self.assertEqual(self.lfs_objects(), objects, 'no LFS object')
            self.assertEqual(self.records()[-1]['result'], 'no-change')

    def test_every_component_is_reused_across_the_cycle(self):
        self.durable()
        self.gateway_cycle(1)
        self.preserve()
        self.gateway_cycle(2)
        staging = pr.STAGING / 'cycle'
        staging.parent.mkdir(parents=True, exist_ok=True)
        result = st.capture(staging, RECIPIENT, pr.capture_previous('r', self.remote('rev-parse', 'main').strip()))
        self.assertTrue(result['components'])
        self.assertEqual({n for n, c in result['components'].items() if not c.get('reused')}, set())

    def test_a_real_change_to_a_durable_supporting_file_still_publishes(self):
        self.durable()
        self.gateway_cycle(1)
        self.preserve()
        head = self.remote('rev-parse', 'main').strip()
        before = json.loads(self.remote('show', 'main:manifest.json'))['components']['supporting']
        self.gateway_cycle(2)
        (self.home / 'channel_aliases.json').write_text('{"whatsapp": {"team": "a"}}\n')
        self.assertEqual(self.preserve(), 0)
        self.assertNotEqual(self.remote('rev-parse', 'main').strip(), head, 'a new preservation')
        after = json.loads(self.remote('show', 'main:manifest.json'))['components']['supporting']
        self.assertNotEqual(before['digest'], after['digest'])
        self.assertEqual(self.records()[-1]['changed_components'], ['payload/supporting.tar.zst.age'])

    def test_restore_leaves_the_runtime_files_for_hermes_to_rebuild(self):
        # Review L2: restore alone moves every non-credential file aside, so what proves the fix is
        # that no capture carries these files: nothing restorable holds them.
        self.durable()
        self.gateway_cycle(1)
        rows = {row['path']: row['class'] for row in st.inventory()['rows']}
        self.assertEqual({rows[rel] for rel in st.RUNTIME}, {'excluded'})
        self.assertEqual(rows['channel_aliases.json'], 'supporting')
        with tempfile.TemporaryDirectory() as t:
            base = pathlib.Path(t)
            payload, decrypted, rollback = base / 'p', base / 'd', base / 'rb'
            (payload / 'readable').mkdir(parents=True)
            (payload / 'manifest.json').write_text(json.dumps({'components': {}, 'links': []}))
            decrypted.mkdir()
            (decrypted / 'channel_aliases.json').write_text('{"whatsapp": {}}\n')
            with patch.object(st, 'restore_check', return_value={'at': str(decrypted), 'decrypted': [], 'rebuild': {}}):
                st.restore_apply(payload, 'AGE-SECRET-KEY-1X', rollback)
            for rel in st.RUNTIME:
                self.assertFalse((self.home / rel).exists(), rel + ' is not carried over')
                self.assertTrue((rollback / rel).exists(), rel + ' is kept in the rollback copy')
            self.assertTrue((self.home / 'channel_aliases.json').exists())

    def test_the_runtime_list_names_files_not_folders(self):
        for rel in st.RUNTIME:
            self.assertFalse(rel.endswith('/'), rel)
            self.assertIn(rel, st.EXCLUDED)
        self.assertEqual(st.EXCLUSION_REASONS['runtime'], st.RUNTIME)


class ProvenanceRecheckTests(unittest.TestCase):
    """The re-check of the review corrections."""

    def test_an_archived_script_comes_back_runnable(self):
        # R1: an earlier-stock script, like any archived file, keeps its owner-exec bit.
        with tempfile.TemporaryDirectory() as t:
            base = pathlib.Path(t)
            home, payload, decrypted = base / 'h', base / 'p', base / 'd'
            home.mkdir()
            (payload / 'readable').mkdir(parents=True)
            (payload / 'manifest.json').write_text(json.dumps({'components': {}, 'links': []}))
            (decrypted / 'skills/g/scripts').mkdir(parents=True)
            (decrypted / 'skills/g/scripts/run.sh').write_text('#!/bin/sh\n')
            os.chmod(decrypted / 'skills/g/scripts/run.sh', 0o755)
            (decrypted / 'skills/g/SKILL.md').write_text('# g\n')
            with patch.object(st, 'HERMES_HOME', home), \
                 patch.object(st, 'restore_check', return_value={'at': str(decrypted), 'decrypted': [], 'rebuild': {}}):
                st.restore_apply(payload, 'AGE-SECRET-KEY-1X', base / 'rb')
            self.assertEqual(stat.S_IMODE((home / 'skills/g/scripts/run.sh').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((home / 'skills/g/SKILL.md').stat().st_mode), 0o600)

    def test_a_malformed_previous_manifest_gives_nothing_to_reuse_and_no_error(self):
        for prev in ({'reconstructible': {}, 'components': []}, {'stock_earlier': [{'path': 'skills/a'}]},
                     {'reconstructible': [None, 'x']}):
            with self.subTest(prev), patch.object(pr, 'previous_manifest', return_value=prev):
                out = pr.capture_previous('r', None)
                self.assertIsInstance(out['components'], dict)


class ProvenanceWiringTests(unittest.TestCase):
    def test_a_version_2_copy_names_only_known_skill_sources(self):
        self.assertEqual(set(st.SKILL_SOURCES), set(pr.SKILL_SOURCE_NAMES))

    def test_the_state_program_runs_isolated_from_the_hermes_account_s_python_paths(self):
        # F6: a .pth in om-hermes's user site must not run inside capture or restore.
        import om_hermes_update as upd
        seen = []
        with patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
             patch.object(upd, 'running', return_value={'state': 'inactive'}), \
             patch.object(upd, 'as_hermes', side_effect=lambda argv, **kw: seen.append(argv) or (1, '', 'x')), \
             tempfile.TemporaryDirectory() as t, self.assertRaises(pr.Refused):
            pr.capture(pathlib.Path(t) / 's', RECIPIENT, {})
        self.assertEqual(seen[0][:2], ['/usr/bin/python3', '-I'])
        for path in ('kit/lib/om_hermes.py', 'kit/lib/om_hermes_update.py', 'kit/lib/om_hermes_preserve.py'):
            text = (pathlib.Path(__file__).resolve().parents[1] / path).read_text()
            self.assertNotRegex(text, r"python3?'\)?, str\((?:hp\.)?INSTALLED / 'bin/om-assist-state'")
            self.assertNotRegex(text, r"'/usr/bin/python3', str\(")


class RestoreApplyTests(unittest.TestCase):
    def test_a_stale_wal_moves_to_the_rollback_and_credentials_stay(self):
        # Review R1b M5: excluded -wal/-shm files stayed and replayed the old rows.
        with tempfile.TemporaryDirectory() as t:
            base = pathlib.Path(t)
            home, payload, decrypted, rollback = base / 'h', base / 'p', base / 'd', base / 'rb'
            (home / 'memories').mkdir(parents=True)
            (home / 'state.db').write_text('old'); (home / 'state.db-wal').write_text('old wal')
            (home / 'auth.json').write_text('{}')
            (payload / 'readable/memories').mkdir(parents=True)
            (payload / 'readable/memories/MEMORY.md').write_text('restored\n')
            (payload / 'manifest.json').write_text(json.dumps({'components': {}, 'links': [
                {'path': 'skills/x/link', 'target': 'SKILL.md'}]}))
            decrypted.mkdir(); (decrypted / 'state.db').write_text('restored db')
            with patch.object(st, 'HERMES_HOME', home), \
                 patch.object(st, 'restore_check', return_value={'at': str(decrypted), 'decrypted': []}):
                st.restore_apply(payload, 'AGE-SECRET-KEY-1X', rollback)
            self.assertFalse((home / 'state.db-wal').exists())
            self.assertEqual((rollback / 'state.db-wal').read_text(), 'old wal')
            self.assertEqual((home / 'state.db').read_text(), 'restored db')
            self.assertTrue((home / 'auth.json').exists(), 'credentials are never moved or restored')
            self.assertEqual(os.readlink(home / 'skills/x/link'), 'SKILL.md')


class NoAdmin:
    """The administrator's store before setup: a mocked test never reads this machine's."""
    def state(self):
        return {'setup': None, 'mode': 'normal', 'epoch': 1}

    def bump_epoch(self, **kw):
        raise AssertionError('no administrator is set up')


class AdminEpochTests(unittest.TestCase):
    def test_a_restore_moves_a_set_up_administrators_epoch_and_leaves_one_not_set_up_alone(self):
        import om_admin_store
        with tempfile.TemporaryDirectory() as d:
            store = om_admin_store.Store(pathlib.Path(d) / 'admin', pathlib.Path(d) / 'anchor/instance')
            store.init()
            with patch.object(pr, 'admin_store', return_value=store):
                self.assertIsNone(pr.bump_admin_epoch('a' * 40))
                epoch = store.state()['epoch']
                store.update_state(lambda s: s.update(setup={'release': '4.0.0'}))
                self.assertEqual(pr.bump_admin_epoch('a' * 40), epoch + 1)
                store.update_state(lambda s: s.update(setup=None, activation={'release': '3.2.1'}))   # not migrated yet
                self.assertEqual(pr.bump_admin_epoch('a' * 40), epoch + 2)


class RestoreFailureTests(unittest.TestCase):
    def lifecycle(self, chats=()):
        import om_hermes_update as upd
        return contextlib.ExitStack(), [patch.object(upd, 'management', return_value=contextlib.nullcontext()),
                                        patch.object(upd, 'chats', return_value=list(chats)),
                                        patch.object(upd, 'running', return_value={'state': 'active'}),
                                        patch.object(pr, 'admin_store', return_value=NoAdmin())]

    def test_any_failed_restore_leaves_hermes_disabled(self):
        # Review R2 N4: a timeout (ValueError from the unit runner) bypassed the disable.
        for error in (ValueError('did not finish within 1800 s'), KeyboardInterrupt()):
            with self.subTest(type(error).__name__):
                calls = []
                stack, patches = self.lifecycle()
                with stack:
                    for p in patches:
                        stack.enter_context(p)
                    stack.enter_context(patch.object(pr, '_restore_apply', side_effect=error))
                    stack.enter_context(patch.object(pr, 'run', side_effect=lambda argv, **kw: calls.append(argv)))
                    recorded = stack.enter_context(patch.object(pr, 'record'))
                    with self.assertRaises(type(error)):
                        pr.restore_apply(pathlib.Path('/x'), 'AGE-SECRET-KEY-1X', [], 'c' * 40)
                self.assertIn(['systemctl', 'disable', 'om-hermes.service'], calls)
                # The hold outlives the process, so status names it instead of an outage.
                row = recorded.call_args[0][0]
                self.assertEqual((row['kind'], row['result'], row['commit']), ('restore', 'held', 'c' * 40))
                self.assertNotIn('AGE-SECRET-KEY', json.dumps(row))

    def test_a_good_restore_ends_an_earlier_hold(self):
        stack, patches = self.lifecycle()
        with stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(patch.object(pr, '_restore_apply', return_value=0))
            recorded = stack.enter_context(patch.object(pr, 'record'))
            self.assertEqual(pr.restore_apply(pathlib.Path('/x'), 'AGE-SECRET-KEY-1X', [], 'd' * 40), 0)
        self.assertEqual(recorded.call_args[0][0], {'kind': 'restore', 'result': 'restored', 'commit': 'd' * 40})

    def test_a_refusal_before_anything_is_touched_leaves_hermes_enabled(self):
        # Review R3 NEW-1: a chat-open refusal disabled a running Hermes for the next boot.
        calls = []
        stack, patches = self.lifecycle(chats=['om-hermes-chat-0123456789ab.service'])
        with stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(patch.object(pr, 'run', side_effect=lambda argv, **kw: calls.append(argv)))
            with self.assertRaisesRegex(pr.Refused, 'chat is open'):
                pr.restore_apply(pathlib.Path('/x'), 'AGE-SECRET-KEY-1X', [])
        self.assertEqual(calls, [])


def disk_full(path='x'):
    import errno
    return OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))


class ApplyCase(PreserveRepoCase):
    """pr.apply itself, with the om-hermes unit replaced by the same state program in-process."""

    def setUp(self):
        super().setUp()
        import om_hermes_update as upd
        e = self.stack.enter_context
        e(patch.object(upd, 'management', return_value=contextlib.nullcontext()))
        e(patch.object(upd, 'chats', return_value=[]))
        e(patch.object(upd, 'running', return_value={'state': 'inactive'}))
        e(patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())))
        e(patch.object(upd, 'as_hermes', side_effect=self.unit))
        e(patch.object(pr, 'update_readable_copy', return_value=None))

    def unit(self, argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = st.main([str(a) for a in argv[3:]])
        return rc, out.getvalue(), ''

    def apply(self):
        return pr.apply(self.settings, {'remote_head': pr.remote_head('j3w1/private-state', 'main')})

    def change(self, text='a new turn'):
        say(self.home, text)

    def head(self):
        return self.remote('rev-parse', 'main').strip()

    def assert_delayed_copy(self, marker, later):
        row = next(r for r in self.records() if r.get(marker))
        self.assertEqual((row['branch'], row['at']), ('main', later.isoformat()))
        self.assertEqual(row['copied_at'], self.remote('show', '-s', '--format=%cI', row['commit']).strip())
        self.assertNotEqual(row['copied_at'], row['at'])

    def main_objects(self):
        """{oid: held} for every LFS object main's tree names: whether the remote really has it."""
        held = {}
        for line in self.remote('ls-tree', '-r', 'main', '--', 'payload').splitlines():
            oid = self.remote('cat-file', '-p', line.split()[2]).split('sha256:')[1].split()[0]
            held[oid] = (self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid).is_file()
        return held

    def stored(self):
        return sum(p.stat().st_size for p in (self.bare / 'lfs/objects').rglob('*') if p.is_file())

    def git_fails(self, match, stderr, rc=128):
        """pr.git, failing as git does for the commands `match` picks."""
        real = pr.git

        def fake(repo, cwd, *args, **kw):
            if match(args):
                if kw.get('check', True):
                    raise pr.Refused('git ' + args[0] + ' failed: ' + stderr)
                return subprocess.CompletedProcess(args, rc, '', stderr)
            return real(repo, cwd, *args, **kw)
        return patch.object(pr, 'git', side_effect=fake)


class CopyCase(ApplyCase):
    """os#263: copies written by hand in format version 2, so a change of the writing side cannot hide that an older
    copy no longer opens. The real check and restore run; only age and the search probe are replaced."""

    def file(self, root, rel, text, mode=0o644):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.chmod(path, mode)

    def archive(self, members):
        """A plain tar of (name, bytes, executable) files and (name, target) links."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w', format=tarfile.GNU_FORMAT) as tar:
            for member in members:
                info = tarfile.TarInfo(member[0])
                if len(member) == 2:
                    info.type, info.linkname = tarfile.SYMTYPE, member[1]
                    tar.addfile(info)
                else:
                    info.size, info.mode = len(member[1]), 0o755 if member[2] else 0o644
                    tar.addfile(info, io.BytesIO(member[1]))
        return buf.getvalue()

    def copy(self, name, parts, readable=(), **lists):
        """A fetched copy with the session database, the encrypted `parts` and the readable files."""
        payload = self.base / name
        (payload / 'payload').mkdir(parents=True)
        database = self.home / 'state.db'
        plain = {'db-state.db': self.archive([('state.db', database.read_bytes(), False)]),
                 **{part: self.archive(members) for part, members in parts.items()}}
        components = {}
        for part, data in plain.items():
            rel = 'payload/' + part + '.tar.zst.age'
            sealed = b'age-encryption.org/v1\n-> X25519 FAKE\n' + os.urandom(32)
            self.sealed[sealed] = data
            (payload / rel).write_bytes(sealed)
            components[part] = dict({'file': rel, 'bytes': len(sealed), 'digest': 'tar:' + hashlib.sha256(data).hexdigest()},
                                    **({'paths': ['state.db'], 'digest': 'rows:' + st.db_digest(database)}
                                       if part.startswith('db-') else {'files': len(parts[part])}))
        rows = []
        for rel, text, executable in readable:
            self.file(payload / 'readable', rel, text)
            rows.append(dict({'path': rel, 'sha256': sha(text), 'bytes': len(text)},
                             **({'executable': True} if executable else {})))
        manifest = dict({'schema_version': 2, 'layout': 'readable/ + payload/*.tar.zst.age (Git LFS)',
                         'recipient_sha256': hp.recipient_sha256(RECIPIENT), 'readable': rows, 'reconstructible': [],
                         'stock_earlier': [], 'components': components, 'excluded': [{'rule': '.env', 'files': 1}],
                         'links': [], 'missing_media_files': 0}, **lists)
        (payload / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
        self.assertIsNone(pr.manifest_problem(manifest))
        return payload

    def setUp(self):
        super().setUp()
        self.sealed = {}

    def bring_back(self, payload):
        """(home, result) of a restore into a home that keeps its own login and loses its other files."""
        home = self.base / ('restored-' + payload.name)
        self.file(home, 'auth.json', 'the login of this machine')
        self.file(home, 'memories/MEMORY.md', 'newer text')
        with patch.object(st, 'HERMES_HOME', home), patch.object(st, 'RESTORE_TMP', self.base / 'restore-tmp'), \
             patch.object(st, 'search_probe', return_value={'messages': 1}), \
             patch.object(st, '_decrypt', side_effect=lambda blob, identity, name: self.sealed[blob.read_bytes()]):
            result = st.restore_apply(payload, 'AGE-SECRET-KEY-1X', self.base / ('rollback-' + payload.name))
        return home, result

    def assert_home(self, home, files):
        for rel, (text, mode) in files.items():
            with self.subTest(rel):
                self.assertEqual((home / rel).read_text(), text)
                self.assertEqual(stat.S_IMODE((home / rel).stat().st_mode), mode)
        self.assertEqual((home / 'auth.json').read_text(), 'the login of this machine', 'a login is never replaced')
        con = sqlite3.connect(home / 'state.db')
        try:
            self.assertEqual(con.execute('select content from messages').fetchall(), [('OM-SENTINEL-TRANSCRIPT-4',)])
        finally:
            con.close()


class CopyFormatTests(CopyCase):
    def test_an_older_copy_with_readable_shipped_and_linked_files_still_restores(self):
        self.file(self.sources['hermes'], 'a/SKILL.md', 'shipped\n')
        self.file(self.sources['hermes'], 'b/SKILL.md', 'shipped, newer\n')
        self.file(self.sources['ce'], 'c/SKILL.md', 'seed\n')
        payload = self.copy('older', {
            'sessions': [('sessions/saved/a.json', b'{"title": "x"}', False)],
            'supporting': [('config.yaml', b'model: x\n', False), ('kanban/board.json', b'{}', False)],
            'skills-earlier': [('skills/dropped/SKILL.md', b'shipped once\n', False)]},
            readable=[('SOUL.md', 'You are OM Hermes.\n', False), ('memories/MEMORY.md', 'Short answers.\n', False),
                      ('scripts/run.sh', '#!/bin/sh\n', True), ('config.yaml.sanitized', 'model: x\n', False)],
            reconstructible=[{'path': 'skills/a/SKILL.md', 'sha256': sha('shipped\n'), 'source': 'hermes'},
                             {'path': 'skills/b/SKILL.md', 'sha256': sha('shipped\n'), 'source': 'hermes'},
                             {'path': 'skills/c/SKILL.md', 'sha256': sha('seed\n'), 'source': 'ce'}],
            stock_earlier=[{'path': 'skills/dropped/SKILL.md', 'sha256': sha('shipped once\n'), 'source': 'hermes'}],
            links=[{'path': 'scripts/again.sh', 'target': 'run.sh'}])
        home, result = self.bring_back(payload)
        self.assert_home(home, {
            'SOUL.md': ('You are OM Hermes.\n', 0o600), 'memories/MEMORY.md': ('Short answers.\n', 0o600),
            'scripts/run.sh': ('#!/bin/sh\n', 0o700), 'config.yaml': ('model: x\n', 0o600),
            'kanban/board.json': ('{}', 0o600), 'sessions/saved/a.json': ('{"title": "x"}', 0o600),
            'skills/a/SKILL.md': ('shipped\n', 0o644), 'skills/b/SKILL.md': ('shipped, newer\n', 0o644),
            'skills/c/SKILL.md': ('seed\n', 0o644), 'skills/dropped/SKILL.md': ('shipped once\n', 0o600)})
        self.assertEqual(os.readlink(home / 'scripts/again.sh'), 'run.sh')
        self.assertFalse((home / 'config.yaml.sanitized').exists(), 'the settings summary is no file of the home')
        self.assertEqual((result['rebuild']['exact'], result['rebuild']['newer']), (2, ['skills/b/SKILL.md']))

    def test_an_older_copy_treats_the_name_of_the_list_of_links_like_any_other(self):
        payload = self.copy('named', {'supporting': [('.ce-links.json', b'old', False)]})
        self.file(self.base / 'restored-named', '.ce-links.json', 'edited')
        home, _ = self.bring_back(payload)
        self.assertEqual((home / '.ce-links.json').read_text(), 'old')
        self.assertEqual((self.base / 'rollback-named/.ce-links.json').read_text(), 'edited', 'the edit is not lost')

    def test_an_older_copy_keeps_edits_and_deletions_and_names_what_is_no_longer_shipped(self):
        self.file(self.sources['hermes'], 'a/SKILL.md', 'v2\n')
        self.file(self.sources['hermes'], 'edited/SKILL.md', 'shipped\n')
        self.file(self.sources['hermes'], 'media/gif/SKILL.md', 'deleted by the owner\n')
        home = self.base / 'restored-edits'
        self.file(home, 'skills/media/gif/SKILL.md', 'deleted by the owner\n')
        self.file(home, 'skills/edited/SKILL.md', 'shipped\n')
        payload = self.copy('edits', {}, readable=[('skills/edited/SKILL.md', 'mine\n', False)], reconstructible=[
            {'path': 'skills/a/SKILL.md', 'sha256': sha('v1\n'), 'source': 'hermes'},
            {'path': 'skills/gone/SKILL.md', 'sha256': sha('x\n'), 'source': 'hermes'}])
        home, result = self.bring_back(payload)
        self.assertEqual((home / 'skills/edited/SKILL.md').read_text(), 'mine\n')
        self.assertFalse((home / 'skills/media').exists(), 'an empty folder reads to Hermes as a present skill')
        self.assertEqual(result['rebuild'], {'exact': 0, 'newer': ['skills/a/SKILL.md'], 'newer_skills': ['skills/a'],
                                             'ce_newer': 0, 'missing': ['skills/gone/SKILL.md']})
        lines = '\n'.join(pr.rebuild_lines(result['rebuild']))
        self.assertIn('skills reset', lines)
        self.assertIn('no longer shipped', lines)
        self.assertEqual(pr.rebuild_lines({'exact': 5, 'newer': [], 'newer_skills': [], 'ce_newer': 2, 'missing': []}), [],
                         'CE records its own newer seed; nothing to tell')


class SmallBackupTests(CopyCase):
    """os#263, step 1: a few encrypted parts with fixed names, no name of anything outside them, and a restore
    only into a new, empty folder. Every value is invented."""

    PARTS = ('databases', 'personal', 'sessions', 'supporting')
    MARK = 'ZZMARK'

    def setUp(self):
        super().setUp()
        self.tamper = lambda staging, result: None
        e = self.stack.enter_context
        e(patch.object(st, 'seal', side_effect=self.keep))
        e(patch.object(st, 'RESTORE_TMP', self.base / 'restore-tmp'))

    def keep(self, plain, recipient, out):
        fake_seal(plain, recipient, out)
        self.sealed[out.read_bytes()] = plain

    def unit(self, argv, **kw):
        rc, out, err = super().unit(argv, **kw)
        if argv[3] == 'capture' and rc == 0:
            result = json.loads(out)
            self.tamper(pathlib.Path(argv[4]), result)
            out = json.dumps(result)
        return rc, out, err

    def database(self, rel, text):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        con.execute('create table if not exists notes(body text)')
        con.execute('delete from notes')
        con.execute('insert into notes values(?)', (text,))
        con.commit()
        con.close()

    def rows(self, path):
        con = sqlite3.connect(path)
        try:
            return con.execute('select body from notes').fetchall()
        finally:
            con.close()

    def object(self, name):
        pointer = self.remote('show', 'main:payload/' + name + '.tar.zst.age')
        self.assertIn('oid sha256:', pointer, 'there is no part ' + name)
        return pointer.split('sha256:')[1].split()[0]

    def fetched(self):
        """main as a restore gets it, each pointer replaced by its object."""
        payload = self.payload()
        for path in (payload / 'payload').iterdir():
            oid = path.read_text().split('sha256:')[1].split()[0]
            shutil.copyfile(self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid, path)
        return payload

    def payload(self):
        out = self.base / ('payload-' + os.urandom(3).hex())
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(out)], check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1'))
        return out

    def restore(self, payload, home=None):
        """(exit code, answer) of the state program reading a copy, into `home` when it is given."""
        out = io.StringIO()
        with patch.object(st, '_decrypt', side_effect=lambda blob, identity, name: self.sealed[blob.read_bytes()]), \
             patch.object(sys, 'stdin', io.StringIO('AGE-SECRET-KEY-1X\n')), contextlib.redirect_stdout(out):
            rc = st.main(['restore-copy', str(payload), *([str(home)] if home else [])])
        return rc, json.loads(out.getvalue().splitlines()[-1])

    def forge(self, payload, name, members):
        """Another plain part in a fetched copy, with a manifest entry that fits it."""
        plain, sealed = self.archive(members), b'age-encryption.org/v1\n-> X25519 FAKE\n' + os.urandom(32)
        manifest = json.loads((payload / 'manifest.json').read_text())
        entry = manifest['components'][name]
        entry.update(digest='tar:' + hashlib.sha256(plain).hexdigest(), files=len(members), bytes=len(sealed),
                     sha256=hashlib.sha256(sealed).hexdigest())
        self.sealed[sealed] = plain
        (payload / entry['file']).write_bytes(sealed)
        (payload / 'manifest.json').write_text(json.dumps(manifest))

    def tree(self, root):
        return sorted((str(p.relative_to(root)), p.lstat().st_mode, p.lstat().st_size) for p in root.rglob('*'))

    def refused(self, reason=''):
        """What a backup says that must publish nothing and leave nothing behind."""
        head, stored, out = self.head(), self.stored(), io.StringIO()

        def stuck(*_):
            raise AssertionError('the backup waits for a file that is no file')
        before = signal.signal(signal.SIGALRM, stuck)
        signal.alarm(20)
        try:
            with contextlib.redirect_stdout(out), self.assertRaisesRegex(ValueError, reason) as caught:
                self.apply()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, before)
        self.assertEqual((self.head(), self.stored()), (head, stored), 'nothing was published or uploaded')
        self.assertEqual(pr.git('r', pr.REPO_DIR, 'status', '--porcelain').stdout, '')
        self.assertEqual([p for p in pr.STAGING.rglob('*')], [], 'nothing stays in the staging folder')
        self.assertFalse(st.CAPTURE_TMP.exists(), 'no plain copy of a database stays')
        return str(caught.exception) + out.getvalue()

    def test_a_backup_is_four_fixed_parts_that_hold_every_file(self):
        self.file(self.sources['hermes'], 'a/SKILL.md', 'shipped\n')
        self.file(self.home, 'skills/a/SKILL.md', 'shipped\n')
        self.file(self.home, 'memories/flagged.md', 'the token is ghp_' + 'A' * 36 + '\n')
        self.file(self.home, 'config.yaml', 'model: x\n')
        self.assertEqual(self.apply(), 0)
        self.assertEqual(set(self.remote('ls-tree', '-r', '--name-only', 'main').split()),
                         {'README.md', 'RESTORE.md', '.gitattributes', 'manifest.json',
                          *('payload/' + name + '.tar.zst.age' for name in self.PARTS)})
        manifest = json.loads(self.remote('show', 'main:manifest.json'))
        self.assertEqual(set(manifest), {'schema_version', 'layout', 'recipient_sha256', 'components'})
        self.assertEqual(set(manifest['components']), set(self.PARTS))
        for entry in manifest['components'].values():
            self.assertEqual(set(entry), {'file', 'digest', 'bytes', 'files', 'sha256'})
        self.assertNotIn(sha('You are OM Hermes.\n'), json.dumps(manifest), 'no digest of one plain file')
        home = self.base / 'back'
        rc, result = self.restore(self.fetched(), home)
        self.assertEqual(rc, 0, result)
        for rel in ('SOUL.md', 'memories/MEMORY.md', 'memories/flagged.md', 'skills/a/SKILL.md', 'config.yaml',
                    'skills/om-example/SKILL.md', 'sessions/saved/a.json'):
            with self.subTest(rel):
                self.assertEqual((home / rel).read_bytes(), (self.home / rel).read_bytes())
        self.assertFalse((home / 'auth.json').exists(), 'a login is never in a backup')

    def test_no_login_cache_or_log_is_in_any_part_and_nothing_plain_stays_on_the_server(self):
        secret = 'OM-SENTINEL-LEFT-OUT'
        for rule in st.EXCLUDED:
            self.file(self.home, rule + 'x' if rule.endswith('/') else rule, secret)
        self.assertEqual(self.apply(), 0)
        held = set()
        for plain in self.sealed.values():
            self.assertNotIn(secret.encode(), plain)
            with tarfile.open(fileobj=io.BytesIO(plain)) as tar:
                held |= set(tar.getnames())
        self.assertEqual({rel for rel in held if st.classify(rel)[0] == 'excluded'}, set())
        self.assertLessEqual({'SOUL.md', 'state.db', 'sessions/saved/a.json'}, held)
        for root in (hp.PRESERVE, hp.STATE, self.base / 'capture-tmp'):
            for path in root.rglob('*'):
                if path.is_file():
                    self.assertNotIn(b'OM-SENTINEL', path.read_bytes(), str(path))

    def test_a_backup_on_top_of_a_broken_manifest_trusts_nothing(self):
        self.assertEqual(self.apply(), 0)
        good = json.loads(self.remote('show', 'main:manifest.json'))
        for broken in ({}, dict(good, components=[]), dict(good, components={name: None for name in self.PARTS}),
                       dict(good, recipient_sha256=None)):
            with self.subTest(list(broken)), patch.object(pr, 'previous_manifest', return_value=broken):
                before = {name: self.object(name) for name in self.PARTS}
                self.assertEqual(self.apply(), 0)
                self.assertEqual([name for name in self.PARTS if self.object(name) == before[name]], [], 'all sealed again')

    def test_a_script_stays_runnable_and_a_link_a_link(self):
        self.file(self.home, 'scripts/run.sh', '#!/bin/sh\n', 0o700)
        (self.home / 'scripts/again.sh').symlink_to('run.sh')
        self.assertEqual(self.apply(), 0)
        home = self.base / 'back'
        rc, result = self.restore(self.fetched(), home)
        self.assertEqual((rc, result.get('links')), (0, 1), result)
        self.assertEqual(stat.S_IMODE((home / 'scripts/run.sh').stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((home / 'SOUL.md').stat().st_mode), 0o600)
        self.assertEqual(os.readlink(home / 'scripts/again.sh'), 'run.sh')

    def test_a_change_after_a_zero_character_is_in_the_next_backup(self):
        self.database('notes.db', 'ab\0one')
        self.assertEqual(self.apply(), 0)
        self.database('notes.db', 'ab\0two')
        self.assertEqual(self.apply(), 0)
        rc, result = self.restore(self.fetched(), self.base / 'back')
        self.assertEqual(rc, 0, result)
        self.assertEqual(self.rows(self.base / 'back/notes.db'), [('ab\0two',)])

    def test_a_database_comes_back_whatever_its_name(self):
        names = ['a_/b.db', 'a/_b.db', 'my notes.db', 'what?mode=100%#1.db', '\U0001f600.db', 'Case.db', 'case.db']
        for name in names:
            self.database(name, 'row of ' + name)
        self.assertEqual(self.apply(), 0)
        rc, result = self.restore(self.fetched(), self.base / 'back')
        self.assertEqual(rc, 0, result)
        for name in names:
            with self.subTest(name):
                self.assertEqual(self.rows(self.base / 'back' / name), [('row of ' + name,)])

    def test_only_a_changed_part_is_new(self):
        self.file(self.home, 'config.yaml', 'model: x\n')
        self.assertEqual(self.apply(), 0)
        head = self.head()
        for rel in ('SOUL.md', 'config.yaml', 'sessions/saved/a.json', 'state.db'):
            os.utime(self.home / rel, (1, 1))
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.head(), head, 'the same content makes the same parts')
        changes = {'databases': lambda: self.change('one more row'),
                   'personal': lambda: self.file(self.home, 'SOUL.md', 'You are OM Hermes!\n'),
                   'sessions': lambda: self.file(self.home, 'sessions/saved/a.json', '{"title": "y"}'),
                   'supporting': lambda: self.file(self.home, 'config.yaml', 'model: y\n')}
        for part, change in changes.items():
            with self.subTest(part):
                before = {name: self.object(name) for name in self.PARTS}
                change()
                self.assertEqual(self.apply(), 0)
                self.assertEqual({name for name in self.PARTS if self.object(name) != before[name]}, {part})

    def test_a_copy_is_restored_only_into_a_new_empty_folder(self):
        self.assertEqual(self.apply(), 0)
        payload, empty, full, link = self.fetched(), self.base / 'empty', self.base / 'full', self.base / 'link'
        empty.mkdir()
        self.file(full, 'SOUL.md', 'live')
        link.symlink_to(empty)
        for home in (full, link, full / 'SOUL.md'):
            with self.subTest(home.name):
                before = self.tree(self.base / 'full')
                rc, result = self.restore(payload, home)
                self.assertEqual((rc, self.tree(full), list(empty.iterdir())), (1, before, []))
                self.assertIn('not new and empty', result['error'])
        for command in ('restore-check', 'restore-apply'):
            with self.subTest(command), patch.object(st, 'HERMES_HOME', full), contextlib.redirect_stdout(io.StringIO()) as out, \
                 patch.object(sys, 'stdin', io.StringIO('AGE-SECRET-KEY-1X\n')):
                self.assertEqual(st.main([command, str(payload), str(self.base / 'rollback')]), 1)
                self.assertIn('only into a new folder', out.getvalue())
                self.assertEqual(self.tree(full), before, 'the old way never sees a version 3 copy')
        self.assertEqual(self.restore(payload, empty)[0], 0)
        self.assertEqual(self.restore(payload)[0], 0)
        self.assertFalse(st.RESTORE_TMP.exists(), 'a preview keeps nothing')

    def test_every_field_of_a_version_3_manifest_is_checked(self):
        self.assertEqual(self.apply(), 0)
        good = json.loads((self.fetched() / 'manifest.json').read_text())
        self.assertIsNone(pr.manifest_problem(good))

        def part(**change):
            return dict(good, components=dict(good['components'], databases=dict(good['components']['databases'], **change)))
        for what, bad in {'an old digest': part(digest='rows:' + 'a' * 64), 'another file': part(file='payload/x.tar.zst.age'),
                          'no object': part(sha256=None), 'a list of names': part(paths=['ZZMARK.db']),
                          'readable files': dict(good, readable=[]), 'shipped files': dict(good, reconstructible=[]),
                          'links': dict(good, links=[]), 'a part too few': dict(good, components={
                              k: v for k, v in good['components'].items() if k != 'sessions'})}.items():
            with self.subTest(what):
                self.assertIsNotNone(pr.manifest_problem(bad))
                payload = self.fetched()
                (payload / 'manifest.json').write_text(json.dumps(bad))
                rc, result = self.restore(payload, self.base / ('home-' + what.replace(' ', '-')))
                self.assertEqual(rc, 1)
                self.assertNotIn(self.MARK, json.dumps(result))

    def test_a_backup_that_could_not_be_restored_is_refused(self):
        def cron_link():
            (self.base / 'elsewhere').mkdir()
            (self.home / 'cron').symlink_to(self.base / 'elsewhere')
        for what, make, undo in (
                ('cron is a link', cron_link, lambda: (self.home / 'cron').unlink()),
                ('the name of the list of links', lambda: self.file(self.home, '.ce-links.json', '[]'),
                 lambda: (self.home / '.ce-links.json').unlink()),
                ('a folder of that name', lambda: self.file(self.home, '.ce-links.json/x', 'x'),
                 lambda: shutil.rmtree(self.home / '.ce-links.json')),
                *((what, lambda rel=rel: self.file(self.home, rel, '[]'), lambda rel=rel: shutil.rmtree(self.home / rel.split('/')[0]))
                  for what, rel in (('a folder in place of the jobs store', 'cron/jobs.json/ZZMARK'),
                                    ('a file among the old jobs', 'cron/restored-inert/1'),
                                    ('a folder number too long', 'cron/restored-inert/1000000000/jobs.json'),
                                    ('another file among the old jobs', 'cron/restored-inert/1/ZZMARK'),
                                    ('a path too long to restore', '/'.join(['d' * 199] * 19) + '/x'))),
                ('a link among the old jobs', lambda: ((self.home / 'cron/restored-inert').mkdir(parents=True),
                                                       (self.home / 'cron/restored-inert/1').symlink_to('/ZZMARK')),
                 lambda: shutil.rmtree(self.home / 'cron'))):
            with self.subTest(what):
                make()
                said = self.refused()
                self.assertNotIn(self.MARK, said)
                self.assertRegex(said, r'\b1 file')
                undo()
        self.assertEqual(self.apply(), 0)

    def test_only_the_side_files_of_a_captured_database_are_left_out(self):
        self.file(self.home, 'memories/research.db-journal', 'a note of that name')
        (self.home / 'skills').mkdir(exist_ok=True)
        (self.home / 'skills/x.db-wal').symlink_to('elsewhere')
        self.file(self.home, 'state.db-shm', 'rebuilt by SQLite')
        self.assertEqual(self.apply(), 0)
        home = self.base / 'back'
        self.assertEqual(self.restore(self.fetched(), home)[0], 0)
        self.assertEqual((home / 'memories/research.db-journal').read_text(), 'a note of that name')
        self.assertEqual(os.readlink(home / 'skills/x.db-wal'), 'elsewhere')
        self.assertFalse((home / 'state.db-shm').exists())

    def test_plan_counts_and_checks_orphan_side_files_like_the_backup(self):
        self.file(self.home, 'memories/research.db-journal', 'a note of that name')
        (self.home / 'skills').mkdir(exist_ok=True)
        (self.home / 'skills/x.db-wal').symlink_to('elsewhere')
        self.file(self.home, 'state.db-shm', 'rebuilt by SQLite')
        inv = st.inventory(self.home)
        by_path = {row['path']: row for row in inv['rows']}
        self.assertEqual(by_path['memories/research.db-journal']['class'], 'supporting')
        self.assertEqual(by_path['skills/x.db-wal']['class'], 'supporting')
        self.assertEqual(by_path['state.db-shm']['class'], 'excluded')
        self.assertEqual(inv['errors'], [])
        real_access = os.access
        with patch.object(os, 'access', side_effect=lambda p, m: False if str(p).endswith('research.db-journal') else real_access(p, m)):
            unreadable_inv = st.inventory(self.home)
        self.assertIn('memories/research.db-journal: unreadable', unreadable_inv['errors'])
        self.assertNotIn('memories/research.db-journal', {row['path'] for row in unreadable_inv['rows']})

    def test_restore_picks_a_free_inert_folder_number_when_999999999_is_taken(self):
        self.file(self.home, 'cron/restored-inert/999999999/jobs.json', '{"jobs":[{"id":"old"}]}\n')
        self.file(self.home, 'cron/jobs.json', '{"jobs":[{"id":"current"}]}\n')
        self.assertEqual(self.apply(), 0)
        home = self.base / 'back'
        rc, result = self.restore(self.fetched(), home)
        self.assertEqual(rc, 0, result)
        self.assertTrue((home / 'cron/restored-inert/1/jobs.json').is_file())
        self.assertFalse((home / 'cron/restored-inert/1000000000').exists())
        # The restored home must be accepted by the next backup.
        with patch.object(st, 'HERMES_HOME', home):
            self.assertEqual(self.apply(), 0)

    def test_backup_rewrites_old_readme_with_current_commands(self):
        self.assertEqual(self.apply(), 0)
        readme = self.remote('show', 'main:README.md')
        self.assertEqual(readme, pr.README_TEXT)
        self.assertIn('omctl host hermes preserve apply', readme)
        self.assertNotIn('# om-assist-state', readme)

    def test_a_file_that_goes_while_the_backup_runs_is_named_for_root_only(self):
        self.file(self.home, 'memories/ZZMARK.md', 'x')
        real = st.check_shape

        def then_gone(*args):
            real(*args)
            (self.home / 'memories/ZZMARK.md').unlink()
        with patch.object(st, 'check_shape', side_effect=then_gone):
            self.assertNotIn(self.MARK, self.refused())
        self.assertIn('memories/ZZMARK.md', (hp.STATE / 'preserve-unreadable.txt').read_text())

    def test_the_list_of_links_is_never_read_from_the_disk(self):
        self.assertEqual(self.apply(), 0)

        def watched(path, *args, **kw):
            self.assertNotEqual(pathlib.Path(path).name, '.ce-links.json', 'the disk could change it')
            return open(path, *args, **kw)
        with patch.object(st, 'open', watched, create=True):
            rc, result = self.restore(self.fetched(), self.base / 'back')
        self.assertEqual(rc, 0, result)

    def test_a_part_of_an_unknown_name_is_refused_without_that_name(self):
        self.assertEqual(self.apply(), 0)

        def rename(staging, result):
            result['components']['ZZMARK'] = result['components'].pop('personal')
        self.tamper = rename
        self.assertNotIn(self.MARK, self.refused('malformed answer'))

    def test_a_file_that_only_lies_in_the_work_folder_is_never_published(self):
        self.assertEqual(self.apply(), 0)
        for rel in ('ZZMARK.txt', 'notes/ZZMARK.txt'):
            self.file(pr.REPO_DIR, rel, 'a note from looking for a fault')
        self.change()
        head = self.head()
        self.assertEqual(self.apply(), 0)
        self.assertNotEqual(self.head(), head)
        self.assertNotIn(self.MARK, self.remote('ls-tree', '-r', '--name-only', 'main'))

    def test_a_loose_file_an_interrupted_first_backup_staged_is_never_published(self):
        self.settings = dict(self.settings, branch='first-backup')
        real = pr.git

        def killed(repo, cwd, *args, **kw):
            if args[:1] == ('add',):
                raise KeyboardInterrupt
            return real(repo, cwd, *args, **kw)
        with patch.object(pr, 'reset_checkout'), patch.object(pr, 'git', side_effect=killed), self.assertRaises(KeyboardInterrupt):
            pr.apply(self.settings, {'remote_head': None})
        self.file(pr.REPO_DIR, 'ZZMARK.txt', 'a note from looking for a fault')
        pr.git('r', pr.REPO_DIR, 'add', '-A')           # as the program before version 3 did
        with self.assertRaisesRegex(pr.Refused, '1 file.*nothing was published') as caught:
            pr.apply(self.settings, {'remote_head': None})
        self.assertNotIn(self.MARK, str(caught.exception))
        self.assertIsNone(pr.remote_head('r', 'first-backup'))
        pr.git('r', pr.REPO_DIR, 'rm', '-q', '--cached', '--ignore-unmatch', 'ZZMARK.txt')
        self.assertEqual(pr.apply(self.settings, {'remote_head': None}), 0, 'without it the first backup goes on')
        self.assertNotIn(self.MARK, self.remote('ls-tree', '-r', '--name-only', 'first-backup'))

    def test_an_unpublished_backup_of_the_old_form_is_never_pushed(self):
        self.assertEqual(self.apply(), 0)
        head, path = self.head(), pr.REPO_DIR / 'manifest.json'
        path.write_text(json.dumps(dict(json.loads(path.read_text()), schema_version=2)))
        for number, manifest in enumerate((path.read_text(), self.remote('show', 'main:manifest.json'))):
            path.write_text(manifest)
            pr.git('r', pr.REPO_DIR, '-c', 'user.name=o', '-c', 'user.email=o@x', 'commit', '-qam', 'left behind')
            with self.subTest(number), self.assertRaisesRegex(pr.Refused, 'old form.*Nothing was pushed'):
                self.apply()
            self.assertEqual(self.head(), head)

    def test_sessions_that_cannot_be_searched_are_kept_and_it_is_said(self):
        def backup():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.apply(), 0)
            return out.getvalue()
        self.assertNotIn(pr.NO_SEARCH, backup())
        for number, (what, sql) in enumerate({
                'the index lost its rows': 'delete from messages_fts',
                'a parent session is gone': "insert into sessions values('ZZMARK', 'gone')"}.items()):
            with self.subTest(what):
                con = sqlite3.connect(self.home / 'state.db')
                con.execute(sql)
                con.commit()
                con.close()
                head, said, home = self.head(), backup(), self.base / ('back-' + str(number))
                self.assertNotEqual(self.head(), head, 'the backup is published')
                self.assertIn(pr.NO_SEARCH, said)
                rc, result = self.restore(self.fetched(), home)
                self.assertEqual((rc, result.get('probe')), (0, False), result)
                self.assertIn(pr.NO_SEARCH, '\n'.join(pr.copy_lines(result)))
                self.assertNotIn(self.MARK, said + json.dumps(result))
                self.assertEqual(st.db_digest(home / 'state.db'), st.db_digest(self.home / 'state.db'), 'every row is kept')

    def test_a_reused_part_is_the_object_its_manifest_names(self):
        self.assertEqual(self.apply(), 0)
        first = self.remote('show', 'main:payload/personal.tar.zst.age')
        self.file(self.home, 'SOUL.md', 'You are OM Hermes!\n')
        self.assertEqual(self.apply(), 0)
        # Straight into the test's own remote: a clone with Git LFS would make a new pointer, or refuse an object it lacks.
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_INDEX_FILE=str(self.base / 'planted-index'),
                   **{'GIT_' + who + '_' + what: 'o@x' for who in ('AUTHOR', 'COMMITTER') for what in ('NAME', 'EMAIL')})

        def bare(*args, text=None):
            return subprocess.run(['git', '--git-dir', str(self.bare), *args], input=text, text=True, check=True, env=env,
                                  capture_output=True).stdout.strip()
        blob = bare('hash-object', '-w', '--stdin', text=first)
        bare('read-tree', 'main')
        bare('update-index', '--cacheinfo', '100644,' + blob + ',payload/personal.tar.zst.age')
        bare('update-ref', 'refs/heads/main', bare('commit-tree', bare('write-tree'), '-p', 'main', '-m', 'an older part'))
        self.assertEqual(self.remote('show', 'main:payload/personal.tar.zst.age'), first)
        self.change()
        self.assertEqual(self.apply(), 0)
        rc, result = self.restore(self.fetched(), self.base / 'back')
        self.assertEqual(rc, 0, result)
        self.assertEqual((self.base / 'back/SOUL.md').read_text(), 'You are OM Hermes!\n')

    def test_an_answer_that_lost_a_reused_part_is_refused(self):
        self.assertEqual(self.apply(), 0)
        for name in self.PARTS:
            with self.subTest(name):
                seen = []
                self.tamper = lambda staging, result: seen.append(result['components'].pop(name))
                self.refused('malformed')
                self.assertTrue(seen[0].get('reused'))

    def test_an_ignore_rule_never_drops_a_file_of_the_backup(self):
        note, env = self.base / 'note', dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null')
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(note)], check=True, env=env)
        (note / '.gitignore').write_text('manifest.json\n.gitattributes\npayload/\n*.age\n')
        for args in (['add', '-A'], ['-c', 'user.name=o', '-c', 'user.email=o@x', 'commit', '-qm', 'ignore'],
                     ['push', '-q', 'origin', 'main']):
            subprocess.run(['git', '-C', str(note), *args], check=True, env=env)
        self.assertEqual(self.apply(), 0)
        self.assertLessEqual({'manifest.json', '.gitattributes', *('payload/' + n + '.tar.zst.age' for n in self.PARTS)},
                             set(self.remote('ls-tree', '-r', '--name-only', 'main').split()))
        self.assertEqual(self.restore(self.fetched(), self.base / 'back')[0], 0)
        real = pr.git

        def other(repo, cwd, *args, **kw):
            p = real(repo, cwd, *args, **kw)
            return subprocess.CompletedProcess(p.args, 0, '{}\n', '') if args == ('show', ':manifest.json') else p
        self.change()
        with patch.object(pr, 'git', side_effect=other):
            self.refused('not what was checked')

    def test_the_order_of_links_depends_on_their_names_only(self):
        outside = self.base / 'outside'
        for name in ('a', 'b'):
            (self.home / 'skills' / name).symlink_to(outside / name)
        self.assertEqual(self.apply(), 0)
        head = self.head()
        (outside / 'a').mkdir(parents=True)
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.head(), head)

    def test_a_part_that_is_not_encrypted_is_refused(self):
        def forgot(plain, recipient, out):
            out.write_bytes(plain)
        with patch.object(st, 'seal', side_effect=forgot):
            self.refused('not encrypted')

    def test_no_name_leaves_the_encrypted_parts(self):
        for rel in ('memories/ZZMARK.md', 'skills/ZZMARK/SKILL.md', 'sessions/ZZMARK.json', 'kanban/ZZMARK', 'logs/ZZMARK.log'):
            self.file(self.home, rel, 'x\n')
        self.database('ZZMARK/ZZMARK.db', 'x')
        (self.home / 'skills/om-example/ZZMARK').symlink_to('/ZZMARK/elsewhere')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.apply(), 0)
        said = (out.getvalue() + self.remote('log', '-p', '--stat', '--all') + self.remote('ls-tree', '-r', 'main')
                + hp.PRESERVATIONS.read_text())
        self.assertNotIn(self.MARK, said)
        rc, result = self.restore(self.fetched(), self.base / 'back')
        self.assertEqual(rc, 0, result)
        self.assertNotIn(self.MARK, json.dumps(result))
        self.assertEqual(os.readlink(self.base / 'back/skills/om-example/ZZMARK'), '/ZZMARK/elsewhere')

    def named(self):
        """The files of the state folder that name the marked file."""
        return [p for p in hp.STATE.rglob('*') if p.is_file() and self.MARK in p.read_text()]

    def test_what_cannot_be_read_stops_the_backup_and_is_named_only_for_root(self):
        self.assertEqual(self.apply(), 0)
        (self.home / 'kanban').mkdir()

        def folder():
            self.file(self.home, 'kanban/ZZMARK/x', 'x')
            os.chmod(self.home / 'kanban/ZZMARK', 0)

        def busy():
            self.database('ZZMARK.db', 'x')
            con = sqlite3.connect(self.home / 'ZZMARK.db', check_same_thread=False, isolation_level=None)
            con.execute('begin exclusive')
            timer = threading.Timer(8, con.close)
            timer.start()
            return lambda: (timer.cancel(), timer.join(), con.close())

        def side_file_name():
            self.file(self.home, 'memories/ZZMARK.db-journal/note', 'x')
            os.chmod(self.home / 'memories/ZZMARK.db-journal', 0o300)

        def late():
            self.file(self.home, 'kanban/ZZMARK', 'x', 0)
            access = patch.object(os, 'access', return_value=True)
            access.start()
            return access.stop
        cases = {'a file': lambda: self.file(self.home, 'kanban/ZZMARK', 'x', 0), 'a folder': folder,
                 'a folder named like a side file': side_file_name, 'a file that fails while it is read': late,
                 'a damaged database': lambda: self.file(self.home, 'ZZMARK.db', 'no database at all\n' * 99),
                 'a busy database': busy}
        for what, make in cases.items():
            with self.subTest(what), patch.object(st, 'BUSY_SECONDS', 0.2, create=True):
                undo = make() or (lambda: None)
                try:
                    said = self.refused()
                finally:
                    undo()
                self.assertNotIn(self.MARK, said)
                self.assertRegex(said, r'\b1 file')
                named = self.named()
                self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in named], [0o600])
                self.assertIn(str(named[0]), said, 'the message says where the names are')
            for path in (self.home / 'kanban/ZZMARK', self.home / 'ZZMARK.db', self.home / 'memories/ZZMARK.db-journal'):
                if path.exists():
                    os.chmod(path, 0o700)
                    shutil.rmtree(path) if path.is_dir() else path.unlink()
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.named(), [], 'the names of an earlier run are gone')

    def test_the_plan_counts_and_never_names(self):
        self.file(self.home, 'memories/ZZMARK.md', 'x', 0)
        pre = {'problems': [], 'remote_head': None, 'private': True}
        out = io.StringIO()
        with patch.object(pr, 'preserve_state_settings', return_value=self.settings), \
             patch.object(pr, 'preflight', return_value=pre), contextlib.redirect_stdout(out):
            self.assertEqual(pr.preserve_main(False), 1)
        self.assertNotIn(self.MARK, out.getvalue())
        self.assertRegex(out.getvalue(), r'\b1 file')

    def test_an_archive_the_restore_would_refuse_is_never_sealed(self):
        with patch.object(st, 'tar_bytes', return_value=self.archive([('../x', b'x', False)])):
            self.refused()
        self.assertEqual(self.sealed, {})

    def test_root_takes_only_the_four_plain_files(self):
        outside = self.base / 'outside'
        outside.write_bytes(b'age-encryption.org/v1\n-> X25519 FAKE\noutside')

        def first(staging):
            return sorted((staging / 'payload').iterdir())[0]

        def link(staging, result):
            path = first(staging)
            path.unlink()
            path.symlink_to(outside)

        def pipe(staging, result):
            path = first(staging)
            path.unlink()
            os.mkfifo(path)

        def linked_folder(staging, result):
            (staging / 'payload').rename(self.base / 'moved')
            (staging / 'payload').symlink_to(self.base / 'moved')
            self.addCleanup(shutil.rmtree, self.base / 'moved', True)

        def another_part(staging, result):
            name = sorted(result['components'])[0]
            result['components']['more'] = dict(result['components'][name], file='payload/more.tar.zst.age')
            shutil.copyfile(first(staging), staging / 'payload/more.tar.zst.age')

        def wrong_reuse(staging, result):
            result['components'][sorted(result['components'])[0]]['reused'] = True
        cases = {'a link': link, 'a pipe': pipe,
                 'a second name': lambda staging, result: os.link(first(staging), self.base / 'second'),
                 'a linked folder': linked_folder, 'a file too many': lambda staging, result: shutil.copyfile(
                     outside, staging / 'payload/more.tar.zst.age'),
                 'a file cut short': lambda staging, result: os.truncate(first(staging), 45),
                 'a missing file': lambda staging, result: first(staging).unlink(),
                 'another part': another_part, 'a wrong reuse': wrong_reuse,
                 'no digest': lambda staging, result: result['components'][sorted(result['components'])[0]].pop('digest')}
        for what, change in cases.items():
            with self.subTest(what):
                self.tamper = change
                self.refused()

    def test_a_restored_file_that_differs_from_the_backup_fails(self):
        self.file(self.home, 'config.yaml', 'model: x\n')
        self.file(self.home, 'cron/jobs.json', '{"jobs": [{"id": "ZZMARK"}]}')
        self.assertEqual(self.apply(), 0)
        real = st.search_probe
        for number, rel in enumerate(('config.yaml', 'cron/restored-inert/1/jobs.json', 'cron/jobs.json')):
            home = self.base / ('back-' + str(number))

            def cut(rows, sessions=home, rel=rel):
                if rel == 'config.yaml':
                    (sessions / rel).write_text('cut')
                return real(rows)

            def rename(old, new, sessions=home, rel=rel):
                os.replace(old, new)
                if rel != 'config.yaml':
                    pathlib.Path(new if 'inert' in rel else old).write_text('cut')
            with self.subTest(rel), patch.object(st, 'search_probe', side_effect=cut), patch.object(os, 'rename', side_effect=rename):
                rc, result = self.restore(self.fetched(), home)
                if rel == 'cron/jobs.json':
                    self.assertEqual((rc, (home / rel).read_text()), (0, hp.INERT_JOBS_TEXT), 'the empty store is written last')
                    continue
                self.assertEqual(rc, 1, 'a file that differs is no restore')
                self.assertIn('1 restored file', result['error'])
                self.assertNotIn(self.MARK, json.dumps(result))

    def test_a_link_list_is_checked_before_anything_is_replaced(self):
        self.assertEqual(self.apply(), 0)
        good = [{'path': 'scripts/again.sh', 'target': 'run.sh'}, {'path': 'scripts/out', 'target': '/ZZMARK/x'}]
        cases = {'good': good, 'no list': {}, 'no target': [{'path': 'a'}], 'an absolute path': [{'path': '/a', 'target': 'b'}],
                 'a path out of the home': [{'path': '../a', 'target': 'b'}], 'twice': good + good[:1],
                 'below a link': good + [{'path': 'scripts/out/x', 'target': 'b'}],
                 'a login': [{'path': 'auth.json', 'target': 'b'}], 'in place of a file': [{'path': 'config.yaml', 'target': 'b'}],
                 'below a file': [{'path': 'config.yaml/ZZMARK', 'target': 'b'}], 'cron': [{'path': 'cron', 'target': 'vault'}],
                 'the jobs store': [{'path': 'cron/jobs.json', 'target': 'b'}]}
        for what, links in cases.items():
            with self.subTest(what):
                payload, home = self.fetched(), self.base / ('home-' + what.replace(' ', '-'))
                self.forge(payload, 'supporting', [('.ce-links.json', json.dumps(links).encode(), False),
                                                   ('config.yaml', b'model: x\n', False)])
                rc, result = self.restore(payload, home)
                self.assertNotIn(self.MARK, json.dumps(dict(result, names=[])))
                if what == 'good':
                    self.assertEqual(rc, 0, result)
                    self.assertEqual(os.readlink(home / 'scripts/out'), '/ZZMARK/x')
                    self.assertFalse((home / '.ce-links.json').exists())
                else:
                    self.assertEqual((rc, [p for p in home.rglob('*') if p.is_symlink()]), (1, []), 'no link was made')

    def test_no_failure_of_a_restore_shows_a_name(self):
        self.assertEqual(self.apply(), 0)
        links = ('.ce-links.json', b'[]', False)
        cases = {'a login': ('sessions', [('auth/ZZMARK', b'x', False)]), 'a path out of the home': ('sessions', [('../ZZMARK', b'x', False)]),
                 'a link in a part': ('sessions', [('ZZMARK', 'x')]), 'a path held twice': ('sessions', [('SOUL.md', b'ZZMARK', False)]),
                 'below a file': ('sessions', [('SOUL.md/ZZMARK', b'x', False)]), 'no list of links': ('supporting', [('ZZMARK', b'x', False)]),
                 'a broken list': ('supporting', [('.ce-links.json', b'{ZZMARK', False)]),
                 'a broken database': ('databases', [('ZZMARK.db', b'no database ' * 99, False)]),
                 'a long name': ('sessions', [('ZZMARK' * 60, b'x', False)])}
        for what, (part, members) in cases.items():
            with self.subTest(what):
                payload = self.fetched()
                self.forge(payload, part, members)
                rc, result = self.restore(payload, self.base / ('home-' + what.replace(' ', '-')))
                self.assertEqual(rc, 1, result)
                self.assertNotIn(self.MARK, result['error'])
        for number, rel in enumerate(('cron/restored-inert/\u00b2/ZZMARK', 'cron/restored-inert/1000000000/jobs.json',
                                      'cron/restored-inert/1', 'cron/jobs.json/ZZMARK')):
            with self.subTest(rel):
                payload = self.fetched()
                self.forge(payload, 'supporting', [links, (rel, b'x', False)])
                rc, result = self.restore(payload, self.base / ('odd-' + str(number)))
                self.assertEqual(rc, 1, 'no old job is replaced or lost')
                self.assertNotIn(self.MARK, result['error'])


class DestinationTests(ApplyCase):
    def test_an_unchanged_legacy_checkout_can_be_bound_without_republishing(self):
        self.assertEqual(self.apply(), 0)
        old = self.head()
        pr.git('r', pr.REPO_DIR, 'config', '--unset', 'preserve.destination')
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.head(), old)
        self.assertEqual(pr.git('r', pr.REPO_DIR, 'config', '--get', 'preserve.destination').stdout.strip(),
                         self.bare.as_uri())

    def test_retargeted_legacy_cache_never_seeds_an_empty_destination(self):
        self.assertEqual(self.apply(), 0)
        old = self.head()
        pr.git('r', pr.REPO_DIR, 'config', '--unset', 'preserve.destination')
        target = self.base / 'empty.git'
        pr.git('r', self.base, 'init', '--bare', '-b', 'main', str(target))
        pr.git('r', pr.REPO_DIR, 'remote', 'set-url', 'origin', target.as_uri())
        self.settings['state_repo'] = 'j3w1/new-destination'
        with patch.object(pr, 'remote_url', return_value=target.as_uri()), patch.object(pr, 'capture') as capture:
            with self.assertRaisesRegex(pr.Refused, 'inspect'):
                self.apply()
            self.assertIsNone(pr.remote_head('r', 'main'))
        capture.assert_not_called()
        self.assertEqual(pr.git('r', pr.REPO_DIR, 'rev-parse', 'HEAD').stdout.strip(), old)
        self.assertEqual(pr.git('r', pr.REPO_DIR, 'config', '--get', 'preserve.destination', check=False).returncode, 1)

    def test_preservation_identifies_the_configured_host(self):
        keys = self.base / 'keys'
        key = keys / 'deploy_key'
        with patch.object(hp, 'KEYS', keys), patch.object(hp, 'DEPLOY_KEY', key), \
                patch.object(pr, 'DEV_HOST', 'lab-host'), patch.object(pr, 'echo') as echo, \
                patch.object(pr, 'run', side_effect=lambda *a, **kw: key.touch()) as keygen:
            pr.create_deploy_key(self.settings)
            self.assertIn('om-hermes-preserve@lab-host', keygen.call_args.args[0])
            self.assertIn('om-hermes@lab-host-', echo.call_args.args[0])
            self.assertIn('user.email=om-hermes@lab-host.invalid', pr.lfs_config(self.settings['state_repo']))

    def test_an_unknown_pending_destination_is_kept_for_inspection(self):
        for marker in ({'commit': 'a' * 40}, {'repo': self.settings['state_repo'], 'branch': 'other', 'commit': 'b' * 40}):
            pr.pending_path().write_text(json.dumps(marker))
            with self.assertRaisesRegex(pr.Refused, 'inspect'):
                self.apply()
            self.assertEqual(json.loads(pr.pending_path().read_text()), marker)
            self.assertFalse(pr.REPO_DIR.exists())

    def test_a_different_push_url_stops_before_capture(self):
        self.assertEqual(self.apply(), 0)
        before = self.head()
        pr.git('r', pr.REPO_DIR, 'remote', 'set-url', '--push', 'origin', (self.base / 'other.git').as_uri())
        with patch.object(pr, 'capture') as capture, self.assertRaisesRegex(pr.Refused, 'inspect'):
            self.apply()
        capture.assert_not_called()
        self.assertEqual(self.head(), before)

    def test_missing_destination_stops_before_keys_or_capture(self):
        with patch.object(hp, 'SETTINGS', self.base / 'absent.json'), patch.object(pr, 'create_deploy_key') as create, \
                patch.object(pr, 'inventory_as_hermes') as inventory, patch.object(pr, 'destroy_transport') as destroy:
            for action in (pr.preserve_main, pr.recover_main, lambda _: pr.import_prepare()):
                with self.subTest(action=action), self.assertRaisesRegex(pr.Refused, 'state_repo'):
                    action(True)
        create.assert_not_called()
        inventory.assert_not_called()
        destroy.assert_not_called()


class DiskFullTests(ApplyCase):
    """D6 (#62 PoD#22): a full disk at every preservation phase stops by name, leaves a named and
    resumable state, and never a half-published revision: main never names an object the remote
    lacks, and a commit main holds is always read back in the end."""

    def stops_at(self, name, left, failing):
        self.assertEqual(self.apply(), 0)
        before = self.head()
        self.change()
        with failing, self.assertRaises(pr.Stopped) as caught:
            self.apply()
        e = caught.exception
        self.assertEqual((e.phase, e.left), (name, left))
        self.assertIn('disk is full', str(e))
        self.assertIn(pr.LEFT[left], str(e))
        self.assertEqual(self.records()[-1]['result'], 'stopped')
        self.assertTrue(all(self.main_objects().values()), 'main never names an object the remote lacks')
        self.assertEqual(list(pr.STAGING.iterdir()), [], 'no capture is left behind')
        if left == 'unverified':
            self.assertNotEqual(self.head(), before)
            self.assertTrue(pr.pending_path().is_file(), 'the read-back still owed is remembered')
        else:
            self.assertEqual(self.head(), before, 'nothing new on main')
        if left == 'unchanged':
            self.assertEqual(pr.git('r', pr.REPO_DIR, 'status', '--porcelain').stdout, '', 'the checkout is as published')
            self.assertEqual(pr.git('r', pr.REPO_DIR, 'rev-parse', 'HEAD').stdout.strip(), before)
        # Resumable: the next preserve apply, with room again, finishes the job.
        self.assertEqual(self.apply(), 0)
        self.assertFalse(pr.pending_path().exists())
        self.assertNotEqual(self.head(), before, 'the change is published in the end')
        self.assertTrue(all(self.main_objects().values()))
        published = [r for r in self.records() if r['result'] == 'published']
        self.assertEqual(published[-1]['commit'], self.head(), 'what main holds is read back and recorded')
        return e

    def test_checkout(self):
        self.stops_at('checkout', 'unchanged', self.git_fails(lambda a: a[0] == 'fetch',
                                                              'error: unable to write file: No space left on device'))

    def test_capture(self):
        self.stops_at('capture', 'unchanged', patch.object(st, 'seal', side_effect=disk_full()))

    def test_the_tree_write(self):
        real = pr.atomic
        self.stops_at('write', 'unchanged', patch.object(pr, 'atomic', side_effect=lambda path, *a: (
            (_ for _ in ()).throw(disk_full(path)) if path.name == 'manifest.json' else real(path, *a))))

    def test_git_add_and_its_lfs_clean(self):
        self.stops_at('write', 'unchanged', self.git_fails(lambda a: a[0] == 'add',
                                                           'error: ... .git/lfs/tmp: No space left on device'))

    def test_the_commit(self):
        self.stops_at('write', 'unchanged', self.git_fails(lambda a: a[0] == 'commit',
                                                           'fatal: unable to write new index file: No space left on device'))

    def test_the_upload_ledger(self):
        self.stops_at('lfs-push', 'committed', patch.object(pr, 'note_uploads', side_effect=disk_full()))

    def test_the_lfs_upload(self):
        self.stops_at('lfs-push', 'committed', self.git_fails(lambda a: a[:2] == ('lfs', 'push'),
                                                              'LFS: write /tmp/lfs: No space left on device', rc=2))

    def test_the_publishing_marker(self):
        real = pr.atomic
        self.stops_at('push', 'committed', patch.object(pr, 'atomic', side_effect=lambda path, *a: (
            (_ for _ in ()).throw(disk_full(path)) if path == pr.pending_path() else real(path, *a))))

    def test_the_push(self):
        self.stops_at('push', 'committed', self.git_fails(lambda a: a[0] == 'push',
                                                          'remote: fatal: write error: No space left on device', rc=1))

    def test_the_read_back(self):
        e = self.stops_at('readback', 'unverified', self.git_fails(lambda a: a[0] == 'clone',
                                                                   'fatal: could not create work tree dir: No space left on device'))
        self.assertIn('resumed', json.dumps(self.records()), 'the next run read it back first')

    def test_the_record(self):
        real = pr.record
        state = {'failed': False}

        def record(row):
            if row.get('result') == 'published' and not state['failed']:
                state['failed'] = True
                raise disk_full(hp.PRESERVATIONS)
            return real(row)
        self.stops_at('record', 'unverified', patch.object(pr, 'record', side_effect=record))

    def test_any_read_back_failure_is_resumed_too(self):
        # Not only a full disk: a read-back that fails for any reason leaves main unverified, and the
        # next run reads it back before anything else (before 3.0.0 it was never read back again).
        self.assertEqual(self.apply(), 0)
        self.change()
        with self.git_fails(lambda a: a[0] == 'clone', 'fatal: unable to access: Connection reset'), \
             self.assertRaises(pr.Stopped) as caught:
            self.apply()
        self.assertEqual((caught.exception.phase, caught.exception.left), ('readback', 'unverified'))
        pending = self.head()
        later = pr.iso_now() + dt.timedelta(days=5)
        with patch.object(pr, 'iso_now', return_value=later):
            self.assertEqual(self.apply(), 0)
        self.assert_delayed_copy('resumed', later)
        self.assertEqual([r for r in self.records() if r.get('resumed')][-1]['commit'], pending)


class LfsQuotaTests(ApplyCase):
    """D6: GitHub refusing an upload for the account's LFS quota is named, nothing lands on main,
    nothing is bought or cleaned up, and what arrived is counted."""

    QUOTA = ('batch response: This repository is over its data quota. Account responsible for LFS bandwidth '
             'should purchase more data packs to restore access.')

    def quota_after_some_upload(self):
        """The stub: the real upload runs (objects arrive), then GitHub's quota answer comes back."""
        real = pr.git

        def fake(repo, cwd, *args, **kw):
            p = real(repo, cwd, *args, **kw)
            if args[:2] == ('lfs', 'push'):
                return subprocess.CompletedProcess(p.args, 2, '', self.QUOTA)
            return p
        return patch.object(pr, 'git', side_effect=fake)

    def test_a_quota_refusal_is_named_and_main_is_unchanged(self):
        self.assertEqual(self.apply(), 0)
        before = self.head()
        self.change()
        with self.quota_after_some_upload(), self.assertRaises(pr.Stopped) as caught:
            self.apply()
        e = caught.exception
        self.assertEqual((e.phase, e.left), ('lfs-push', 'committed'))
        self.assertIn('lfs-quota', str(e))
        self.assertIn('nothing is bought or cleaned up', str(e))
        self.assertEqual(self.head(), before)
        self.assertEqual(self.records()[-1]['phase'], 'lfs-push')
        # Everything that arrived is accounted, referenced or not.
        self.assertEqual(pr.lfs_usage('r')['total'], self.stored())
        later = pr.iso_now() + dt.timedelta(days=5)
        with patch.object(pr, 'iso_now', return_value=later):
            self.assertEqual(self.apply(), 0, 'once the quota allows it, the kept commit is published first')
        self.assert_delayed_copy('reconciled', later)


class LfsAccountingTests(ApplyCase):
    """#62 §0.7: a local cap is no proof of no overage, so uploads are accounted conservatively.
    Before 3.0.0 only objects some commit references were counted; an upload whose push the remote
    then refused was missed, though GitHub keeps and bills it."""

    def rejected_after_upload(self):
        self.assertEqual(self.apply(), 0)
        other = self.base / 'other'
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1')
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(other)], check=True, env=env)
        (other / 'NOTE.md').write_text('owner edit\n')
        for args in (['add', 'NOTE.md'], ['-c', 'user.name=o', '-c', 'user.email=o@x', 'commit', '-qm', 'owner'],
                     ['push', '-q', 'origin', 'main']):
            subprocess.run(['git', '-C', str(other), *args], check=True, env=env)
        self.change('uploaded, then refused')
        # The plan read main before the owner's push landed.
        stale = {'remote_head': pr.git('r', pr.REPO_DIR, 'rev-parse', 'HEAD').stdout.strip()}
        with self.assertRaisesRegex(pr.Refused, 'moved'):
            pr.apply(self.settings, stale)

    def test_the_accounting_equals_what_the_remote_stores(self):
        self.rejected_after_upload()
        usage = pr.lfs_usage('r')
        self.assertGreater(usage['unreferenced'], 0, 'the refused upload is still on the remote')
        self.assertEqual(usage['total'], self.stored())
        self.assertLess(sum(pr.pointer_sizes('r').values()), self.stored(), 'history alone misses it')

    def test_the_cap_counts_uploads_no_commit_names(self):
        self.rejected_after_upload()
        usage = pr.lfs_usage('r')
        self.change('one more')
        # The new object is as large as the refused one, so counting only what commits name would
        # have fitted exactly; counting what GitHub stores does not.
        self.settings = dict(self.settings, lfs_cap_bytes=usage['total'])
        before = self.head()
        with self.assertRaisesRegex(pr.Refused, 'in uploads no commit names'):
            self.apply()
        self.assertEqual(self.head(), before)

    def test_an_unreadable_ledger_refuses_rather_than_undercounts(self):
        self.assertEqual(self.apply(), 0)
        pr.uploads_path().write_text('{not json')
        self.change()
        with self.assertRaisesRegex(pr.Refused, 'cannot be accounted'):
            self.apply()

    def test_the_plan_shows_uploads_no_commit_names(self):
        self.rejected_after_upload()
        lines = []
        with patch.object(hp, 'read_settings', return_value=self.settings), \
             patch.object(pr, 'preflight', return_value={'problems': [], 'private': True, 'remote_head': self.head()}), \
             patch.object(pr, 'inventory_as_hermes', return_value={'rows': [], 'errors': []}), \
             patch.object(pr, 'echo', side_effect=lines.append):
            self.assertEqual(pr.preserve_main(False), 0)
        self.assertEqual(len([line for line in lines if 'LFS not referenced' in line]), 1, lines)

    def test_an_owner_commit_on_top_of_main_does_not_read_as_divergence(self):
        # Found while testing D6: after an owner's README edit on main, every preserve apply refused
        # "diverged", because reconcile took a local main behind the remote for an unpublished commit.
        self.assertEqual(self.apply(), 0)
        other = self.base / 'note'
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1')
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(other)], check=True, env=env)
        (other / 'NOTE.md').write_text('owner note\n')
        for args in (['add', 'NOTE.md'], ['-c', 'user.name=o', '-c', 'user.email=o@x', 'commit', '-qm', 'note'],
                     ['push', '-q', 'origin', 'main']):
            subprocess.run(['git', '-C', str(other), *args], check=True, env=env)
        note = self.head()
        self.change()
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.remote('rev-parse', 'main~1').strip(), note, 'published on top of the owner\'s commit')
        self.assertIn('NOTE.md', self.remote('ls-tree', '--name-only', 'main'))


TMPFS_CHILD = r'''
import contextlib, io, json, os, pathlib, sqlite3, subprocess, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
base, small, scenario = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), sys.argv[4]
import om_hermes_paths as hp, om_hermes_preserve as pr, om_hermes_state as st, om_hermes_update as upd
env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
bare, seed, home = base / 'remote.git', base / 'seed', base / 'hermes'
subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(bare)], check=True, env=env)
subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True, env=env)
(seed / 'README.md').write_text('# om-assist-state\n')
for args in (['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@x', 'commit', '-qm', 'init'], ['push', '-q', str(bare), 'main']):
    subprocess.run(['git', '-C', str(seed), *args], check=True, env=env, capture_output=True)
(home / 'memories').mkdir(parents=True)
(home / 'SOUL.md').write_text('You are OM Hermes.\n')
(home / 'memories/MEMORY.md').write_text('Casey prefers short answers.\n')
(home / 'sessions').mkdir()
(home / 'sessions/a.json').write_text('{}')
con = sqlite3.connect(home / 'state.db'); con.executescript(sys.argv[5]); con.commit(); con.close()
key = subprocess.run(hp.classic_age_keygen(), capture_output=True, text=True, check=True).stdout
recipient = subprocess.run(['age-keygen', '-y'], input=key, capture_output=True, text=True, check=True).stdout.strip()
preserve = (small if scenario == 'write' else base) / 'preserve'
staging = (small if scenario == 'capture' else base) / 'staging'
preserve.mkdir(mode=0o700)
url = 'file://' + str(bare)
real_lfs = pr.lfs_config
for name, value in (('PRESERVE', preserve), ('STATE', base / 'state'), ('PRESERVATIONS', base / 'state/p.jsonl')):
    setattr(hp, name, value)
pr.REPO_DIR, pr.STAGING, pr.KNOWN_HOSTS = preserve / 'repo', staging, preserve / 'known_hosts'
pr.remote_url = lambda repo: url
pr.lfs_config = lambda repo: [w if not w.startswith('lfs.url=') else 'lfs.url=' + url for w in real_lfs(repo)]
st.HERMES_HOME = home
st.CAPTURE_TMP = base / 'capture-tmp'
for source in ('hermes', 'ce'):
    (base / ('src-' + source)).mkdir()
st.SKILL_SOURCES.clear(); st.SKILL_SOURCES.update({'hermes': base / 'src-hermes', 'ce': base / 'src-ce'})
pr.skill_sources = lambda: dict(st.SKILL_SOURCES)
settings = hp.validate_settings({'state_repo': 'j3w1/private-state', 'age_recipient': recipient, 'lfs_cap_bytes': 64 * 1024**2})

def unit(argv, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), patch('os.geteuid', return_value=1000):
        rc = st.main([str(a) for a in argv[3:]])
    return rc, out.getvalue(), ''

def apply():
    return pr.apply(settings, {'remote_head': pr.remote_head('r', 'main')})

head = lambda: subprocess.run(['git', '--git-dir', str(bare), 'rev-parse', 'main'], capture_output=True, text=True, env=env).stdout.strip()
used = lambda: os.statvfs(small).f_bfree
report = {}
with patch.object(upd, 'management', return_value=contextlib.nullcontext()), patch.object(upd, 'chats', return_value=[]), \
     patch.object(upd, 'running', return_value={'state': 'inactive'}), patch.object(upd, 'account', return_value=(0, 0)), \
     patch.object(upd, 'as_hermes', side_effect=unit), patch.object(pr, 'update_readable_copy', return_value=None), \
     contextlib.redirect_stdout(io.StringIO()):
    report['baseline'] = apply()
    before, free = head(), used()
    (home / 'sessions/big.bin').write_bytes(os.urandom(3 * 1024**2))
    try:
        apply()
        report['stopped'] = None
    except pr.Stopped as e:
        report['stopped'] = {'phase': e.phase, 'left': e.left, 'message': str(e)}
    report['main_unchanged'] = head() == before
    report['free_again'] = used() >= free - 8
    report['status'] = pr.git('r', pr.REPO_DIR, 'status', '--porcelain').stdout if (pr.REPO_DIR / '.git').is_dir() else ''
    report['staging_left'] = sorted(os.listdir(staging)) if staging.exists() else []
    (home / 'sessions/big.bin').write_text('small again\n')
    report['resumed'] = apply()
    report['published'] = head() != before
print(json.dumps(report))
'''


@unittest.skipUnless(shutil.which('git-lfs') and shutil.which('age') and shutil.which('zstd') and shutil.which('unshare'),
                     'git-lfs, age, zstd and unshare are needed for the real disk-full tests')
class RealDiskFullTests(unittest.TestCase):
    """D6 on a real filesystem: a 1 MiB tmpfs that really fills, in a user namespace, so no root is
    needed and nothing of this machine is mounted or touched. The capture, commit and push are the
    real code; only systemd is replaced. Skips, naming why, where unprivileged user namespaces or
    tmpfs mounts in them are not available."""

    def setUp(self):
        probe = subprocess.run(['unshare', '-Urm', 'sh', '-c', 'mount -t tmpfs -o size=64k tmpfs "$1"', 'sh',
                                tempfile.gettempdir()], capture_output=True, text=True)
        if probe.returncode:
            self.skipTest('unprivileged user namespaces with a tmpfs mount are unavailable here: '
                          + (probe.stderr.strip() or 'unshare -Urm failed')[:160])

    def run_child(self, scenario):
        with tempfile.TemporaryDirectory() as t:
            base = pathlib.Path(t)
            small = base / 'small'
            small.mkdir()
            child = base / 'child.py'
            child.write_text(TMPFS_CHILD)
            lib = str(pathlib.Path(__file__).resolve().parents[1] / 'kit/lib')
            p = subprocess.run(['unshare', '-Urm', 'sh', '-c', 'mount -t tmpfs -o size=1m tmpfs "$1" && shift && exec "$@"',
                                'sh', str(small), sys.executable, str(child), lib, str(base), str(small), scenario, SESSION_SCHEMA],
                               capture_output=True, text=True, timeout=300)
            self.assertEqual(p.returncode, 0, p.stderr[-2000:])
            return json.loads(p.stdout.strip().splitlines()[-1])

    def check(self, report, name):
        self.assertEqual(report['baseline'], 0)
        self.assertEqual((report['stopped']['phase'], report['stopped']['left']), (name, 'unchanged'), report)
        self.assertIn('No space left on device', report['stopped']['message'])
        self.assertTrue(report['main_unchanged'])
        self.assertEqual((report['status'], report['staging_left']), ('', []), 'nothing half-written is left')
        self.assertEqual(report['resumed'], 0)
        self.assertTrue(report['published'], 'with room again the next preserve publishes')

    def test_a_full_disk_under_the_checkout(self):
        report = self.run_child('write')
        self.check(report, 'write')
        self.assertTrue(report['free_again'], 'the failed write gave its space back')

    def test_a_full_disk_under_the_capture(self):
        self.check(self.run_child('capture'), 'capture')


class PreflightTests(unittest.TestCase):
    def test_unknown_capacity_missing_recipient_and_key_are_named(self):
        with patch.object(hp, 'DEPLOY_KEY', pathlib.Path('/nonexistent/key')):
            pre = pr.preflight(hp.validate_settings({}), network=False)
        text = ' '.join(pre['problems'])
        for word in ('age_recipient', 'lfs_cap_bytes', 'deploy key'):
            self.assertIn(word, text)

    def test_a_public_state_repository_is_refused(self):
        with tempfile.NamedTemporaryFile() as key, patch.object(hp, 'DEPLOY_KEY', pathlib.Path(key.name)), \
             patch.object(pr, 'private', return_value=False), patch.object(pr, 'remote_head', return_value='a' * 40):
            pre = pr.preflight(hp.validate_settings({'state_repo': 'j3w1/private-state', 'age_recipient': RECIPIENT, 'lfs_cap_bytes': 1}))
        self.assertIn('must be private', ' '.join(pre['problems']))

    def test_restore_needs_an_exact_revision(self):
        with self.assertRaisesRegex(ValueError, '40-character'):
            pr.restore_main('main', False)


class RecoverTests(unittest.TestCase):
    """2.25.0: restore refused on a fresh machine (no deploy key), and the key came only from preserve apply."""

    SETTINGS = {'state_repo': 'j3w1/private-state', 'branch': 'main'}
    FOUND = ('a' * 40, '2026-09-29T00:00:00+00:00', [])

    def recover(self, key, apply, found=FOUND, account=(965, 965)):
        import om_hermes_update as upd
        made, restored = [], []
        with tempfile.TemporaryDirectory() as d:
            deploy = pathlib.Path(d) / 'deploy'
            if key:
                deploy.write_text('key')
            with patch.object(hp, 'DEPLOY_KEY', deploy), patch.object(hp, 'read_settings', return_value=self.SETTINGS), \
                 patch.object(upd, 'account', return_value=account), \
                 patch.object(pr, 'latest_preservation', return_value=found), \
                 patch.object(pr, 'create_deploy_key', side_effect=lambda s, rerun: made.append(rerun)), \
                 patch.object(pr, 'import_prepare', side_effect=lambda rev, *, repo=None: restored.append(rev) or 0), \
                 patch.object(pr, 'restore_main', side_effect=AssertionError('recover never decrypts on this machine')), \
                 patch('getpass.getpass', side_effect=AssertionError('nothing asks for the identity on this machine')), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                code = pr.recover_main(apply)
        return code, made, restored, out.getvalue()

    def test_without_a_key_the_plan_changes_nothing_and_apply_makes_one_and_stops(self):
        code, made, restored, out = self.recover(key=False, apply=False)
        self.assertEqual((code, made, restored), (1, [], []))
        self.assertIn('gh repo deploy-key delete KEY_ID --repo j3w1/private-state', out)
        code, made, restored, out = self.recover(key=False, apply=True)
        self.assertEqual((code, made, restored), (1, ['sudo omctl host hermes recover apply'], []))
        self.assertIn('old machine', out)

    def test_the_plan_names_the_revision_and_only_apply_prepares_the_import(self):
        # 2.27.0: the plan went through restore's preview, which asked for the age identity. #62 §0.7:
        # the identity never comes here at all; apply prepares the transport key for the laptop-1 export.
        code, made, restored, out = self.recover(key=True, apply=False)
        self.assertEqual((code, made, restored), (0, [], []))
        self.assertIn('Latest preserved revision', out)
        self.assertIn('recover apply', out)
        self.assertIn('Export-HermesRestore.ps1 -Revision ' + 'a' * 40, out)
        code, made, restored, out = self.recover(key=True, apply=True)
        self.assertEqual((code, restored), (0, ['a' * 40]))

    def test_a_repository_that_was_never_preserved_changes_nothing(self):
        # 2.25.0 live: the state repository's own initial commit was passed to restore, which crashed.
        for apply in (False, True):
            code, made, restored, out = self.recover(key=True, apply=apply, found=None)
            self.assertEqual((code, restored), (1, []))
            self.assertIn('No preserved OM Hermes state exists yet.', out)

    def test_newer_commits_that_are_not_preservations_are_named(self):
        found = ('b' * 40, '2026-09-29T00:00:00+00:00', [('c' * 40, 'it has no manifest.json')])
        _, _, _, out = self.recover(key=True, apply=False, found=found)
        self.assertIn('Skipping the newer commit cccccccccccc', out)

    def test_a_missing_account_is_refused(self):
        with self.assertRaisesRegex(pr.Refused, 'om-hermes account does not exist'):
            self.recover(key=True, apply=True, account=None)


class KnownHostsTests(unittest.TestCase):
    """2.27.0: the first preserve on a fresh machine failed strict host checking: known_hosts was
    written only by checkout, after the preflight's ls-remote had already been refused."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.preserve = base / 'preserve'
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(hp, 'PRESERVE', self.preserve))
        self.stack.enter_context(patch.object(pr, 'KNOWN_HOSTS', self.preserve / 'known_hosts'))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def tearDown(self):
        self.stack.close()
        self.t.cleanup()

    def test_from_nothing_it_writes_exactly_the_reviewed_key_and_then_changes_nothing(self):
        self.assertTrue(pr.ensure_known_hosts())
        kh = self.preserve / 'known_hosts'
        self.assertEqual(kh.read_text(), hp.GITHUB_HOST_KEY + '\n')
        st_ = os.lstat(kh)
        self.assertEqual((stat.S_IMODE(st_.st_mode), st_.st_uid), (0o600, os.geteuid()))
        self.assertEqual(stat.S_IMODE(os.lstat(self.preserve).st_mode), 0o700)
        self.assertFalse(pr.ensure_known_hosts(), 'a second run changes nothing')

    def test_a_link_or_a_folder_in_its_place_is_refused(self):
        self.preserve.mkdir(mode=0o700)
        outside = pathlib.Path(self.t.name) / 'outside'
        outside.write_text('github.com ssh-ed25519 AAAAnotreviewed\n')
        (self.preserve / 'known_hosts').symlink_to(outside)
        with self.assertRaisesRegex(pr.Refused, 'is a link, not a regular file'):
            pr.ensure_known_hosts()
        self.assertEqual(outside.read_text(), 'github.com ssh-ed25519 AAAAnotreviewed\n', 'never written through')
        (self.preserve / 'known_hosts').unlink()
        (self.preserve / 'known_hosts').mkdir()
        with self.assertRaises(pr.Refused):
            pr.ensure_known_hosts()

    def test_a_linked_preservation_folder_is_refused(self):
        real = pathlib.Path(self.t.name) / 'elsewhere'
        real.mkdir()
        self.preserve.symlink_to(real)
        with self.assertRaisesRegex(pr.Refused, 'not a folder owned by this account'):
            pr.ensure_known_hosts()
        self.assertFalse((real / 'known_hosts').exists())

    def test_another_key_is_replaced_by_the_reviewed_one_and_said_so(self):
        self.preserve.mkdir(mode=0o700)
        (self.preserve / 'known_hosts').write_text('github.com ssh-ed25519 AAAAsomeoneelse\n')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(pr.ensure_known_hosts())
        self.assertEqual((self.preserve / 'known_hosts').read_text(), hp.GITHUB_HOST_KEY + '\n')
        self.assertIn('Resetting', out.getvalue())

    def test_every_remote_git_command_prepares_it_and_the_ssh_policy_is_unchanged(self):
        with patch.object(pr, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            for args in (('ls-remote', 'x'), ('clone', 'x'), ('fetch', 'x'), ('push', 'x'), ('lfs', 'push', 'x'),
                         ('lfs', 'fetch', 'x')):
                with self.subTest(args):
                    kh = self.preserve / 'known_hosts'
                    if kh.exists():
                        kh.unlink()
                    pr.git('j3w1/private-state', None, *args)
                    self.assertTrue(kh.is_file())
            (self.preserve / 'known_hosts').unlink()
            pr.git('j3w1/private-state', None, 'log')
            self.assertFalse((self.preserve / 'known_hosts').exists(), 'a local command contacts nothing')
        ssh = pr.git_env()['GIT_SSH_COMMAND']
        for word in ('-F /dev/null', 'IdentitiesOnly=yes', 'StrictHostKeyChecking=yes', 'BatchMode=yes', 'GlobalKnownHostsFile=/dev/null',
                     'UserKnownHostsFile=' + str(self.preserve / 'known_hosts')):
            self.assertIn(word, ssh)
        self.assertNotIn('/home/j3w1', json.dumps(pr.git_env()), 'nothing of the owner is read')
        self.assertNotIn('.ssh', json.dumps(pr.git_env()))


STUB_SSH = """#!/usr/bin/env python3
import os, shlex, sys
args, opts, i = sys.argv[1:], {}, 0
while i < len(args) and args[i].startswith('-'):
    if args[i] in ('-o', '-i', '-F', '-p'):
        if args[i] == '-o':
            k, _, v = args[i + 1].partition('=')
            opts[k] = v
        i += 2
    else:
        i += 1
host, command = args[i], args[i + 1:]
known = opts.get('UserKnownHostsFile', '')
ok = opts.get('StrictHostKeyChecking') == 'yes' and os.path.isfile(known) and open(known).read() == REVIEWED
if not ok:
    sys.stderr.write('No ED25519 host key is known for github.com and you have requested strict checking.\\n'
                     'Host key verification failed.\\n')
    sys.exit(255)
os.execvp('git-upload-pack', ['git-upload-pack', BARE])
"""


class FirstUsePreflightTests(unittest.TestCase):
    """The fresh-state path end to end: no preservation folder, a deploy key, a recipient and a cap;
    the preflight creates known_hosts and a strict ls-remote succeeds (against a stub ssh that
    enforces strict checking on the reviewed key and serves a local bare repository)."""

    def test_a_fresh_preflight_reaches_the_remote_with_strict_checking(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
            bare, seed = base / 'remote.git', base / 'seed'
            subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(bare)], check=True, env=env)
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True, env=env)
            (seed / 'README.md').write_text('x\n')
            for args in (['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@x', 'commit', '-qm', 'init'],
                         ['push', '-q', str(bare), 'main']):
                subprocess.run(['git', '-C', str(seed), *args], check=True, env=env)
            stub = base / 'bin/ssh'
            stub.parent.mkdir()
            stub.write_text('REVIEWED = ' + repr(hp.GITHUB_HOST_KEY + '\n') + '\nBARE = ' + repr(str(bare)) + '\n'
                            + STUB_SSH.split('\n', 1)[1])
            stub.write_text('#!/usr/bin/env python3\n' + stub.read_text())
            stub.chmod(0o755)
            key = base / 'deploy_key'
            key.write_text('not used by the stub')
            real_env = pr.git_env
            preserve = base / 'preserve'
            with patch.object(hp, 'PRESERVE', preserve), patch.object(pr, 'KNOWN_HOSTS', preserve / 'known_hosts'), \
                 patch.object(hp, 'DEPLOY_KEY', key), patch.object(pr, 'private', return_value=True), \
                 patch.object(pr, 'git_env', side_effect=lambda: dict(real_env(), PATH=str(stub.parent) + ':/usr/bin')), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(preserve.exists())
                settings = hp.validate_settings({'state_repo': 'j3w1/private-state', 'age_recipient': RECIPIENT, 'lfs_cap_bytes': 10 * 1024**2})
                result = pr.preflight(settings)
                self.assertEqual(result['problems'], [])
                self.assertRegex(result['remote_head'], r'[0-9a-f]{40}')
                self.assertEqual((preserve / 'known_hosts').read_text(), hp.GITHUB_HOST_KEY + '\n')
                # Without the file the same stub refuses, as ssh does: the preflight is what made it work.
                (preserve / 'known_hosts').write_text('github.com ssh-ed25519 AAAAother\n')
                os.chmod(preserve / 'known_hosts', 0o600)
                p = subprocess.run(['git', 'ls-remote', 'git@github.com:j3w1/private-state.git'], capture_output=True,
                                   text=True, env=pr.git_env())
                self.assertIn('Host key verification failed', p.stderr)


@unittest.skipUnless(shutil.which('git'), 'git is needed')
class LatestPreservationTests(unittest.TestCase):
    """Which revision recover restores: the newest valid preservation along the branch."""

    MANIFEST = {'schema_version': 2, 'layout': 'readable/ + payload/*.tar.zst.age (Git LFS)', 'readable': [],
                'components': {'history': {'file': 'payload/history.tar.zst.age', 'digest': 'tar:' + '0' * 64,
                                           'paths': ['state.db'], 'bytes': 1}}}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._repositories = pathlib.Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(cls._repositories / 'remote.git')],
                       check=True, env=env)
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(cls._repositories / 'seed')], check=True, env=env)

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.t.name)
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
        self.bare, self.seed = base / 'remote.git', base / 'seed'
        shutil.copytree(self._repositories / 'remote.git', self.bare)
        shutil.copytree(self._repositories / 'seed', self.seed)
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        e(patch.object(hp, 'PRESERVE', base / 'preserve'))
        e(patch.object(pr, 'KNOWN_HOSTS', base / 'preserve/known_hosts'))
        e(patch.object(pr, 'remote_url', return_value='file://' + str(self.bare)))

    def tearDown(self):
        self.stack.close()
        self.t.cleanup()

    def commit(self, files, message):
        for name, text in files.items():
            (self.seed / name).parent.mkdir(parents=True, exist_ok=True)
            (self.seed / name).write_text(text)
        for args in (['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@x', 'commit', '-qm', message],
                     ['push', '-q', str(self.bare), 'main']):
            subprocess.run(['git', '-C', str(self.seed), *args], check=True, env=self.env, capture_output=True)
        return subprocess.run(['git', '-C', str(self.seed), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                              env=self.env).stdout.strip()

    def preservation(self, message='Preserve OM Hermes state'):
        return self.commit({'manifest.json': json.dumps(self.MANIFEST), '.gitattributes': pr.LFS_PATTERN,
                            'payload/history.tar.zst.age': 'pointer\n'}, message)

    def latest(self):
        return pr.latest_preservation('j3w1/private-state', 'main')

    def test_an_empty_repository_and_a_readme_only_one_have_no_preservation(self):
        self.assertIsNone(self.latest())
        self.commit({'README.md': '# om-assist-state\n'}, 'Initialize the OM Hermes state repository')
        self.assertIsNone(self.latest())

    def test_the_newest_valid_preservation_is_found_and_owner_notes_on_top_keep_it_valid(self):
        self.commit({'README.md': 'x\n'}, 'Initialize')
        first = self.preservation()
        commit, when, skipped = self.latest()
        self.assertEqual((commit, skipped), (first, []))
        note = self.commit({'NOTE.md': 'owner note\n'}, 'A note')
        self.assertEqual(self.latest()[0], note, 'the note keeps the preserved tree, so it is the same state')

    def test_a_malformed_newer_commit_is_skipped_and_named_never_restored(self):
        good = self.preservation()
        bad = self.commit({'manifest.json': '{not json'}, 'broken')
        commit, _, skipped = self.latest()
        self.assertEqual(commit, good)
        self.assertEqual(skipped, [(bad, 'manifest.json is not JSON')])

    def test_a_failed_read_refuses_and_never_skips_to_an_older_preservation(self):
        # Review of 2.27.0: a blob-less clone fetches each manifest on demand; a network failure
        # there read as "no manifest.json" and recover offered the older preservation.
        self.preservation()
        self.commit({'NOTE.md': 'owner note\n'}, 'A note on top')
        real = pr.git

        def flaky(repo, cwd, *args, **kw):
            if args[:1] == ('show',):
                return subprocess.CompletedProcess(args, 128, '', 'fatal: unable to access: Connection reset')
            return real(repo, cwd, *args, **kw)
        with patch.object(pr, 'git', side_effect=flaky), self.assertRaisesRegex(pr.Refused, 'nothing was skipped'):
            self.latest()

    def test_recover_stops_at_a_preservation_a_newer_om_wrote(self):
        # Review F5: skipping it would have restored older state in its place.
        self.preservation()
        self.commit({'manifest.json': json.dumps(dict(self.MANIFEST, schema_version=4))}, 'a newer CE')
        with self.assertRaisesRegex(pr.Refused, 'newer OS release'):
            self.latest()

    def test_a_manifest_that_is_not_a_regular_file_is_not_a_preservation(self):
        good = self.preservation()
        (self.seed / 'manifest.json').unlink()
        (self.seed / 'manifest.json').symlink_to('payload/history.tar.zst.age')
        bad = self.commit({}, 'a link')
        commit, _, skipped = self.latest()
        self.assertEqual((commit, skipped), (good, [(bad, 'manifest.json is not a regular file')]))

    def test_restore_checks_the_shape_before_fetching_any_lfs_object(self):
        readme = self.commit({'README.md': 'x\n'}, 'Initialize')
        seen = []
        real = pr.git

        def record(repo, cwd, *args, **kw):
            seen.append(args[:2])
            if args[:1] == ('lfs',):
                raise AssertionError('LFS fetched before the shape check')
            return real(repo, cwd, *args, **kw)
        settings = dict(hp.SETTINGS_DEFAULT, state_repo='j3w1/private-state')
        with patch.object(pr, 'git', side_effect=record), patch.object(hp, 'read_settings',
                                                                      return_value=settings), \
             patch.object(hp, 'DEPLOY_KEY', pathlib.Path(self.t.name) / 'seed/README.md'), \
             patch('getpass.getpass', side_effect=AssertionError('prompted')), \
             self.assertRaisesRegex(pr.Refused, 'not an OM Hermes preservation'):
            pr.restore_main(readme, False)
        self.assertNotIn(('lfs', 'fetch'), seen)

    def test_what_a_valid_manifest_must_hold(self):
        self.assertIsNone(pr.manifest_problem(self.MANIFEST))
        self.assertIsNone(pr.manifest_problem(dict(self.MANIFEST, schema_version=2, reconstructible=[
            {'path': 'skills/a/SKILL.md', 'sha256': 'a' * 64, 'source': 'hermes'}])))
        self.assertEqual(pr.manifest_problem(dict(self.MANIFEST, schema_version=1)), 'older schema_version 1')
        parts = {name: {'file': 'payload/' + name + '.tar.zst.age', 'digest': 'tar:' + '0' * 64, 'bytes': 1, 'files': 1,
                        'sha256': '0' * 64} for name in st.PARTS}
        newer = {'schema_version': 3, 'layout': 'x', 'recipient_sha256': '0' * 64, 'components': parts}
        self.assertIsNone(pr.manifest_problem(newer))
        for broken in ({}, dict(self.MANIFEST, schema_version=3), dict(self.MANIFEST, schema_version=4),
                       dict(newer, components=dict(parts, more=parts['personal'])),
                       dict(newer, components={'personal': parts['personal']}),
                       dict(self.MANIFEST, components={}),
                       dict(self.MANIFEST, schema_version=2, reconstructible={}),
                       dict(self.MANIFEST, schema_version=2, reconstructible=[{'path': 'SOUL.md', 'sha256': 'a' * 64,
                                                                                'source': 'hermes'}]),
                       dict(self.MANIFEST, schema_version=2, reconstructible=[{'path': 'skills/a', 'sha256': 'x',
                                                                                'source': 'hermes'}]),
                       dict(self.MANIFEST, components={'x': {'file': 'readable/x', 'digest': 'd'}}),
                       dict(self.MANIFEST, readable=None), []):
            self.assertIsNotNone(pr.manifest_problem(broken))



class GuideMountTests(unittest.TestCase):
    """4.1.0: CE's guide is mounted read-only over skills/ce-operator; preservation never takes it, a restore
    never moves it, and helper units never get the mount (review B1: a restore failed half-way on EROFS)."""

    def test_the_guide_is_excluded_and_helper_units_run_without_its_mount(self):
        import om_hermes_state as state
        import om_hermes_paths as hp
        import om_hermes_update as upd
        self.assertEqual(state.classify('skills/ce-operator/SKILL.md')[0], 'excluded')
        self.assertEqual(state.classify('skills/ce-operator-notes/SKILL.md')[0], 'personal')
        seen = {}
        with patch.object(upd, 'unit_argv', side_effect=lambda kind, user, props, env, argv, **kw: (seen.update(props=props),
                                                                                                    ('u', ['true']))[1]), \
                patch.object(upd, 'capture', return_value=(0, '')), patch.object(upd, 'run', create=True):
            try:
                upd.as_hermes(['/usr/bin/true'])
            except Exception:
                pass
        self.assertTrue(seen, 'as_hermes built a unit')
        self.assertFalse([p for p in seen['props'] if hp.GUIDE_TARGET.as_posix() in p])



class PersonaSeedTests(unittest.TestCase):
    """#217: an unedited earlier CE persona follows the current seed; an owner-edited one is kept."""
    OLDEST = ('You are OM Hermes, Casey\u2019s persistent assistant for CE Network and development. Learn useful facts and '
              'workflows naturally. Check current project sources and live tools when freshness matters. Use CE\u2019s existing '
              'interfaces, scoped editing for direct changes, and Pod for coordinated software objectives.')

    def setUp(self):
        import om_hermes_state as state
        self.state = state
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.templates = support.ROOT / 'kit/templates/hermes-seed'
        python = self.root / 'release/venv/bin/python'
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\nprintf "Upstream default soul."\n')
        python.chmod(0o755)
        (self.root / 'AGENTS.md').write_text('fixture authority')
        for name, value in (('HERMES_HOME', self.root / 'home'), ('WORKSPACE', self.root / 'workspace'),
                            ('AUTHORITY', self.root / 'AGENTS.md')):
            guard = patch.object(state, name, value)
            guard.start()
            self.addCleanup(guard.stop)
        for name in ('retire_historical_jobs', 'seed_skins'):
            guard = patch.object(state, name, return_value=None)
            guard.start()
            self.addCleanup(guard.stop)

    def persona(self, text=None):
        soul = self.root / 'home/SOUL.md'
        if text is not None:
            soul.parent.mkdir(parents=True, exist_ok=True)
            soul.write_text(text)
        result = self.state.seed(self.templates, self.root / 'release')
        return soul.read_text(), 'SOUL.md' in result['seeded']

    def test_an_unedited_earlier_seed_follows_the_current_seed_and_an_edit_is_kept(self):
        import hashlib

        current = (self.templates / 'SOUL.md').read_text()
        # Public fixtures have different bytes from the historical installed personas.
        digest = hashlib.sha256(self.OLDEST.strip().encode()).hexdigest()
        with patch.object(self.state, 'PRIOR_SEEDS', self.state.PRIOR_SEEDS | {digest}):
            for text in (None, self.OLDEST, self.OLDEST + '\n\n', 'Upstream default soul.'):
                with self.subTest(text=text and text[:24]):
                    if text is None and (self.root / 'home/SOUL.md').exists():
                        (self.root / 'home/SOUL.md').unlink()
                    soul, seeded = self.persona(text)
                    self.assertEqual((soul, seeded), (current, True))
            edited = self.OLDEST + ' Also: the owner wrote this line.'
            soul, seeded = self.persona(edited)
            self.assertEqual((soul, seeded), (edited, False))
            self.assertEqual(self.persona(current), (current, False))  # the current seed is never rewritten

    def test_a_link_in_the_personas_place_is_never_followed_or_replaced(self):
        target = self.root / 'elsewhere.md'
        soul = self.root / 'home/SOUL.md'
        soul.parent.mkdir(parents=True, exist_ok=True)
        soul.symlink_to(target)  # dangling: absent to exists(), but never written through
        self.assertFalse('SOUL.md' in self.state.seed(self.templates, self.root / 'release')['seeded'])
        self.assertTrue(soul.is_symlink())
        self.assertFalse(target.exists())
        target.write_text(self.OLDEST)  # a link to an earlier CE seed is not replaced either
        self.assertFalse('SOUL.md' in self.state.seed(self.templates, self.root / 'release')['seeded'])
        self.assertEqual((soul.is_symlink(), target.read_text()), (True, self.OLDEST))

    def test_an_owner_save_after_the_check_is_never_overwritten(self):
        # R19-05: an editor that saves by renaming a new file in, after CE read an old seed, keeps the owner's text.
        soul = self.root / 'home/SOUL.md'
        soul.parent.mkdir(parents=True, exist_ok=True)
        soul.write_text(self.OLDEST)
        real, saved = self.state.hashlib.sha256, []
        def owner_saves(data):
            if not saved:
                saved.append(True)
                fresh = soul.with_name('.SOUL.md.new')
                fresh.write_text('My own persona.')
                os.replace(fresh, soul)
            return real(data)
        with patch.object(self.state.hashlib, 'sha256', side_effect=owner_saves):
            self.state.seed(self.templates, self.root / 'release')
        self.assertEqual((saved, soul.read_text()), ([True], 'My own persona.'))

    def test_prior_seeds_are_digests_and_exclude_the_current_seed(self):
        import hashlib
        current = hashlib.sha256((self.templates / 'SOUL.md').read_text().strip().encode()).hexdigest()
        self.assertNotIn(current, self.state.PRIOR_SEEDS)
        self.assertEqual(self.state.PRIOR_SEEDS, {
            'd01e5384696c51d4d069f28adc801ea04cfa29bb1aa84a10f00f178fbd30c132',
            '098a52fe6f05e95f44e25e918f95f13c1291062dd99902bcc2d649722fbc36a9',
            'bcb6b5c2ef05fbf099d2415a0b769dff4c6d101bef4d2d0495bd3e70aa804bae',
            'eb6a9f12782f05b03020eb76bf8159b08c268bb006b07677e9828eb2ab380aac',
            '96de0347b2e716354ab831a367074f774912cfc863511bf9bec008035d6029ad',
            'adf5545a1c590f93827affa649861b240285aa42ded84086916c6493ad57aa31',
            'cf682e89d8eddf1747c7c1ced1826efc619931e53c06a55b09e24e5ade0bb0c3',
        })
        self.assertTrue(all(len(d) == 64 and int(d, 16) >= 0 for d in self.state.PRIOR_SEEDS))


class ReadableCopyTests(PreserveRepoCase):
    """Issue #321: reading copy on branch `readable`, separate from encrypted backup and restore."""

    def setUp(self):
        super().setUp()
        self.default_work_root = pr.READABLE_WORK_ROOT
        self.work_root = self.base / 'run-readable'
        self.work_root.mkdir(mode=0o700)
        self.stack.enter_context(patch.object(pr, 'READABLE_WORK_ROOT', self.work_root))
        self.stack.enter_context(patch.object(pr, 'private', return_value=True))

    def _in_process_export(self, export_dir, _deadline):
        export_dir.mkdir(mode=0o700, parents=True)
        return st.readable_export(export_dir, self.home)

    def publish_notes(self, *, backup_branch='main', timeout=pr.READABLE_TOTAL_TIMEOUT):
        return pr.publish_readable('j3w1/private-state', backup_branch,
                                   exporter=self._in_process_export, timeout=timeout)

    def readable_files(self):
        out = self.remote('ls-tree', '-r', 'readable')
        return {line.split('\t', 1)[1]: line.split()[0] for line in out.splitlines() if '\t' in line}

    def test_readable_notes_published_to_readable_branch_with_sanitized_config(self):
        main_before = self.remote('rev-parse', 'main').strip()
        (self.home / 'memories/chinese.md').write_text('Invented note: 笔记内容正常可读。\n', encoding='utf-8')
        (self.home / 'hooks').mkdir()
        (self.home / 'hooks/note.md').write_text('Invented hook note.\n')
        (self.home / 'scripts').mkdir()
        script = self.home / 'scripts/helper.sh'
        script.write_text('#!/bin/sh\necho invented\n')
        script.chmod(0o700)
        (self.home / 'cron').mkdir()
        (self.home / 'cron/jobs.json').write_text('{"jobs": []}\n')
        (self.home / 'user.env').write_text('MY_API_KEY=OM-INVENTED-USERENV\n')
        (self.home / 'skills/x/.git').mkdir(parents=True)
        (self.home / 'skills/x/.git/config').write_text('[core]\n')
        (self.home / 'skills/x/uv.lock').write_text('lockdata\n')
        (self.home / 'memories/link.md').symlink_to('../SOUL.md')
        (self.home / 'config.yaml').write_text(
            'display:\n  skin: dark\nproviders:\n  api_' + 'key: ' + 'sk-' + 'K' * 24 + '\n  base_url: https://example.invalid\n'
        )
        res = self.publish_notes()
        self.assertEqual(res['result'], 'published')
        self.assertEqual(self.remote('rev-parse', 'main').strip(), main_before, 'main is never touched')
        files = self.readable_files()
        for expected in ('README.md', 'SOUL.md', 'memories/MEMORY.md', 'memories/chinese.md',
                         'skills/om-example/SKILL.md', 'hooks/note.md', 'scripts/helper.sh',
                         'cron/jobs.json', 'config.yaml.sanitized'):
            self.assertIn(expected, files)
        self.assertEqual(files['scripts/helper.sh'], '100755')
        self.assertEqual(files['SOUL.md'], '100644')
        for forbidden in ('.env', 'user.env', 'auth.json', 'state.db', 'sessions/saved/a.json',
                          'skills/x/.git/config', 'skills/x/uv.lock', 'memories/link.md',
                          'config.yaml', 'manifest.json', '.gitattributes'):
            self.assertNotIn(forbidden, files)
        readme = self.remote('show', 'readable:README.md')
        self.assertIn('Git history', readme)
        sanitized = self.remote('show', 'readable:config.yaml.sanitized')
        self.assertIn('skin: dark', sanitized)
        self.assertIn('base_url: https://example.invalid', sanitized)
        self.assertNotIn('sk-' + 'K' * 24, sanitized)
        history = self.remote('log', '-p', 'readable')
        for sentinel in (*SENTINELS, 'OM-INVENTED-USERENV', 'sk-' + 'K' * 24):
            self.assertNotIn(sentinel, history)
        self.assertEqual(list(self.work_root.iterdir()), [], 'working folder removed after publish')
        tip = self.remote('rev-parse', 'readable').strip()
        again = self.publish_notes()
        self.assertEqual((again['result'], again['commit']), ('no-change', tip))
        self.assertEqual(self.remote('rev-parse', 'readable').strip(), tip)
        self.assertEqual(list(self.work_root.iterdir()), [], 'working folder removed after no-change')

    def test_password_check_holds_back_flagged_content_paths_errors_non_utf8_and_oversized(self):
        import om_redact
        fake_tok = 'ghp_' + 'A' * 36
        fake_pw = 'pass' + 'word=InventedPass99!'
        file_tok = 'ghp_' + 'B' * 36
        dir_tok = 'ghp_' + 'D' * 36
        (self.home / 'memories/clean.md').write_text('Invented clean reminder.\n')
        (self.home / 'memories/with-token.md').write_text('leaked ' + fake_tok + '\n')
        (self.home / 'memories/with-pw.md').write_text(fake_pw + '\n')
        (self.home / 'memories/with-err.md').write_text('TRIGGER-CHECK-ERROR-321\n')
        (self.home / 'memories/binary.md').write_bytes(b'\xff\xfe\x00invented-secret')
        (self.home / ('memories/' + file_tok + '.md')).write_text('clean body but secret file name\n')
        (self.home / 'memories' / dir_tok).mkdir()
        (self.home / 'memories' / dir_tok / 'note.md').write_text('clean body inside secret folder name\n')
        (self.home / 'memories/too-large.md').write_text('x' * 2048 + '\n')
        real_sanitize = om_redact.sanitize

        def flaky_sanitize(text):
            if 'TRIGGER-CHECK-ERROR-321' in text:
                raise RuntimeError('invented check fault')
            return real_sanitize(text)

        with patch.object(st, 'READABLE_FILE_LIMIT', 1024), \
                patch.object(om_redact, 'sanitize', side_effect=flaky_sanitize):
            res = self.publish_notes()
        self.assertEqual((res['result'], res['not_shown_check']), ('published', 7))
        files = self.readable_files()
        self.assertIn('memories/clean.md', files)
        for held in ('memories/with-token.md', 'memories/with-pw.md', 'memories/with-err.md',
                     'memories/binary.md', 'memories/' + file_tok + '.md',
                     'memories/' + dir_tok + '/note.md', 'memories/too-large.md'):
            self.assertNotIn(held, files)
        readme = self.remote('show', 'readable:README.md')
        self.assertIn('Not shown by the check: 7 file(s)', readme)
        for hidden_name in ('with-token.md', 'with-err.md', 'too-large.md', file_tok, dir_tok):
            self.assertNotIn(hidden_name, readme)
        history = self.remote('log', '-p', 'readable')
        for secret in (fake_tok, fake_pw, file_tok, dir_tok, 'TRIGGER-CHECK-ERROR-321'):
            self.assertNotIn(secret, history)
        # When a previously shown note later gains a secret or is deleted, it disappears from the tip.
        (self.home / 'memories/clean.md').write_text('now has ' + fake_tok + '\n')
        (self.home / 'SOUL.md').unlink()
        res2 = self.publish_notes()
        self.assertEqual(res2['result'], 'published')
        files2 = self.readable_files()
        self.assertNotIn('memories/clean.md', files2)
        self.assertNotIn('SOUL.md', files2)
        self.assertNotIn(fake_tok, self.remote('log', '-p', 'readable'))
        # A global failure of the check refuses to publish anything unchecked.
        tip_before = self.remote('rev-parse', 'readable').strip()
        with patch.object(om_redact, 'sanitize', side_effect=RuntimeError('total failure')):
            with self.assertRaisesRegex(pr.Refused, 'password check'):
                self.publish_notes()
        self.assertEqual(self.remote('rev-parse', 'readable').strip(), tip_before)
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_password_check_runs_on_exact_staged_git_content(self):
        real_git = pr._readable_git
        tampered = ('tampered ' + 'ghp_' + 'Z' * 36 + '\n').encode('utf-8')

        def alter_blob(repo, cwd, *args, **kw):
            p = real_git(repo, cwd, *args, **kw)
            if args[:2] == ('cat-file', 'blob') and kw.get('binary'):
                return subprocess.CompletedProcess(p.args, 0, tampered, b'')
            return p

        with patch.object(pr, '_readable_git', side_effect=alter_blob):
            with self.assertRaisesRegex(pr.Refused, 'checked bytes'):
                self.publish_notes()
        self.assertEqual(self.remote('rev-parse', '--verify', '-q', 'refs/heads/readable').strip(), '')
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_not_published_unless_github_confirms_private_directly_before_push(self):
        for behavior in (lambda _r: False, lambda _r: (_ for _ in ()).throw(pr.Refused('api down'))):
            with self.subTest(phase='initial'), patch.object(pr, 'private', side_effect=behavior):
                with self.assertRaises(pr.Refused):
                    self.publish_notes()
            self.assertEqual(self.remote('rev-parse', '--verify', '-q', 'refs/heads/readable').strip(), '')
            self.assertEqual(list(self.work_root.iterdir()), [])
        for second in (False, RuntimeError('network drop')):
            calls = iter([True, second])

            def flip(_repo):
                v = next(calls)
                if isinstance(v, BaseException):
                    raise v
                return v

            with self.subTest(phase='before-push', second=type(second).__name__), \
                    patch.object(pr, 'private', side_effect=flip):
                with self.assertRaises(pr.Refused):
                    self.publish_notes()
            self.assertEqual(self.remote('rev-parse', '--verify', '-q', 'refs/heads/readable').strip(), '')
            self.assertEqual(list(self.work_root.iterdir()), [])
        # Exact call order: private() runs after commit and directly before push.
        events = []
        real_git = pr._readable_git

        def trace_git(repo, cwd, *args, **kw):
            if args and args[0] in ('commit', 'push'):
                events.append('git:' + args[0])
            return real_git(repo, cwd, *args, **kw)

        def trace_private(_repo):
            events.append('private')
            return True

        with patch.object(pr, '_readable_git', side_effect=trace_git), \
                patch.object(pr, 'private', side_effect=trace_private):
            self.assertEqual(self.publish_notes()['result'], 'published')
        self.assertEqual(events, ['private', 'git:commit', 'private', 'git:push'])

    def test_shipped_skill_files_are_not_shown_and_count_is_reported(self):
        for src, rel, text in (
            ('hermes', 'stock-a/SKILL.md', 'Invented shipped skill A\n'),
            ('hermes', 'stock-a/helper.md', 'Invented shipped helper\n'),
            ('ce', 'stock-ce/SKILL.md', 'Invented shipped CE skill\n'),
            ('hermes', 'edited-a/SKILL.md', 'Original shipped text\n'),
        ):
            p = self.sources[src] / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            dest = self.home / 'skills' / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        (self.home / 'skills/edited-a/SKILL.md').write_text('Owner edited this skill.\n')
        (self.home / 'skills/custom-one').mkdir(parents=True)
        (self.home / 'skills/custom-one/SKILL.md').write_text('Owner wrote this skill.\n')
        (self.home / 'memories/flagged.md').write_text('secret ' + 'ghp_' + 'C' * 36 + '\n')
        lines = []
        with patch.object(pr, 'echo', side_effect=lines.append):
            res = pr.update_readable_copy(self.settings, exporter=self._in_process_export)
        self.assertIsNotNone(res)
        self.assertEqual((res['shipped'], res['not_shown_check'], res['not_shown']), (3, 1, 4))
        self.assertEqual(len(lines), 1)
        self.assertIn('3 shipped not shown', lines[0])
        self.assertIn('1 not shown by the check', lines[0])
        for name in ('stock-a', 'flagged.md', 'custom-one'):
            self.assertNotIn(name, lines[0])
        files = self.readable_files()
        for shipped in ('skills/stock-a/SKILL.md', 'skills/stock-a/helper.md', 'skills/stock-ce/SKILL.md'):
            self.assertNotIn(shipped, files)
        self.assertIn('skills/edited-a/SKILL.md', files)
        self.assertIn('skills/custom-one/SKILL.md', files)
        readme = self.remote('show', 'readable:README.md')
        self.assertIn('Shipped files not shown: 3 file(s)', readme)
        self.assertIn('Not shown: 4 file(s) total', readme)
        # Root defense-in-depth: even if exporter puts a shipped file in export_dir, root omits and counts it.
        fake_exp = self.base / 'smuggle-export'
        (fake_exp / 'files/skills/stock-a').mkdir(parents=True)
        (fake_exp / 'files/skills/stock-a/SKILL.md').write_text('Invented shipped skill A\n')
        prepared, counts = pr.prepare_readable_files(
            fake_exp, {'files': [{'path': 'skills/stock-a/SKILL.md', 'executable': False}], 'shipped': 0, 'skipped': 0}, 'main'
        )
        self.assertNotIn('skills/stock-a/SKILL.md', prepared)
        self.assertEqual(counts['shipped'], 1)

    def test_configured_backup_branch_readable_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'must not be "readable"'):
            hp.validate_settings({'state_repo': 'j3w1/private-state', 'branch': 'readable'})
        bad = dict(self.settings, branch='readable')
        pre = pr.preflight(bad, network=False)
        self.assertTrue(any('must not be "readable"' in p for p in pre['problems']))
        with self.assertRaisesRegex(pr.Refused, 'must not be "readable"'):
            pr.apply(bad, {'remote_head': None})
        with self.assertRaisesRegex(pr.Refused, 'must not be "readable"'):
            self.publish_notes(backup_branch='readable')
        lines = []
        with patch.object(pr, 'echo', side_effect=lines.append):
            self.assertIsNone(pr.update_readable_copy(bad, exporter=self._in_process_export))
        self.assertTrue(any('must not be "readable"' in line for line in lines))

    def test_reading_copy_fault_and_timeout_never_stop_change_or_delay_backup_or_restore(self):
        import om_hermes_update as upd
        events = []
        held = [False]

        @contextlib.contextmanager
        def track_lock():
            held[0] = True
            try:
                yield
            finally:
                held[0] = False

        def record_echo(msg=''):
            if 'Preserved to' in str(msg) or 'No change since' in str(msg):
                events.append('backup-reported')

        def broken_readable(settings):
            events.append('readable-start:lock=' + str(held[0]))
            raise RuntimeError('invented reading copy fault')

        def in_process_unit(argv_u, **kw):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = st.main([str(a) for a in argv_u[3:]])
            return rc, out.getvalue(), ''

        with patch.object(upd, 'management', side_effect=track_lock), \
                patch.object(upd, 'chats', return_value=[]), \
                patch.object(upd, 'running', return_value={'state': 'inactive'}), \
                patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
                patch.object(upd, 'as_hermes', side_effect=in_process_unit), \
                patch.object(pr, 'echo', side_effect=record_echo), \
                patch.object(pr, 'update_readable_copy', side_effect=broken_readable):
            rc = pr.apply(self.settings, {'remote_head': pr.remote_head('j3w1/private-state', 'main')})
        self.assertEqual(rc, 0)
        self.assertEqual(events, ['backup-reported', 'readable-start:lock=False'])
        main_commit = self.remote('rev-parse', 'main').strip()
        records_before = hp.PRESERVATIONS.read_text()
        # Timeout inside reading copy warns cleanly and never fails.
        warn_lines = []
        with patch.object(pr, 'echo', side_effect=warn_lines.append):
            self.assertIsNone(pr.update_readable_copy(self.settings, exporter=self._in_process_export, timeout=-1))
        self.assertTrue(any('time limit' in line for line in warn_lines))
        self.assertEqual(self.remote('rev-parse', '--verify', '-q', 'refs/heads/readable').strip(), '')
        # Failed backup never runs the reading copy.
        with patch.object(upd, 'management', side_effect=track_lock), \
                patch.object(upd, 'chats', return_value=['active-chat']), \
                patch.object(pr, 'update_readable_copy') as copy_mock:
            with self.assertRaisesRegex(pr.Refused, 'chat is open'):
                pr.apply(self.settings, {'remote_head': main_commit})
        copy_mock.assert_not_called()
        # Publishing the reading copy never changes main, preservations.jsonl, or restore/recover.
        self.assertEqual(self.publish_notes()['result'], 'published')
        readable_commit = self.remote('rev-parse', 'readable').strip()
        self.assertEqual(self.remote('rev-parse', 'main').strip(), main_commit)
        self.assertEqual(hp.PRESERVATIONS.read_text(), records_before)
        found = pr.latest_preservation('j3w1/private-state', 'main')
        self.assertIsNotNone(found)
        self.assertEqual(found[0], main_commit)
        self.assertIsNotNone(pr.preservation_problem('j3w1/private-state', self.bare, readable_commit))

    def test_exception_leaves_no_readable_text_or_git_data(self):
        marker = 'OM-INVENTED-EXCEPTION-321'
        (self.home / 'memories/exc.md').write_text(marker + '\n')
        real_git = pr._readable_git

        def fail_push(repo, cwd, *args, **kw):
            if args and args[0] == 'push':
                raise pr.Refused('invented push failure')
            return real_git(repo, cwd, *args, **kw)

        with patch.object(pr, '_readable_git', side_effect=fail_push):
            with self.assertRaisesRegex(pr.Refused, 'invented push failure'):
                self.publish_notes()
        self.assertEqual(list(self.work_root.iterdir()), [])
        for root in (self.work_root, hp.PRESERVE):
            for p in root.rglob('*'):
                if p.is_file():
                    self.assertNotIn(marker.encode(), p.read_bytes())

    def test_kill_leaves_no_readable_text_or_git_data(self):
        # Default working folder lives under /run (memory-only tmpfs, so SIGKILL / power cut leaves nothing on disk).
        self.assertEqual(self.default_work_root.parts[:2], ('/', 'run'))
        marker = 'OM-INVENTED-KILL-321'
        (self.home / 'memories/killed.md').write_text(marker + '\n')
        script = (
            'import pathlib, sys, time\n'
            'from unittest.mock import patch\n'
            f'sys.path.insert(0, {str(pathlib.Path(pr.__file__).resolve().parent)!r})\n'
            'import om_hermes_paths as hp, om_hermes_preserve as pr, om_hermes_state as st\n'
            f'hp.PRESERVE = pathlib.Path({str(hp.PRESERVE)!r})\n'
            f'pr.KNOWN_HOSTS = pathlib.Path({str(pr.KNOWN_HOSTS)!r})\n'
            f'pr.READABLE_WORK_ROOT = pathlib.Path({str(self.work_root)!r})\n'
            f'home = pathlib.Path({str(self.home)!r})\n'
            'st.SKILL_SOURCES.clear()\n'
            'real_git = pr._readable_git\n'
            'def pause_before_push(repo, cwd, *args, **kw):\n'
            '    if args and args[0] == "push":\n'
            '        print("READY", flush=True)\n'
            '        time.sleep(30)\n'
            '    return real_git(repo, cwd, *args, **kw)\n'
            'def exp(d, _dl):\n'
            '    d.mkdir(mode=0o700, parents=True)\n'
            '    return st.readable_export(d, home)\n'
            f'url = {("file://" + str(self.bare))!r}\n'
            'with patch.object(pr, "remote_url", return_value=url), '
            'patch.object(pr, "private", return_value=True), '
            'patch.object(pr, "_readable_git", side_effect=pause_before_push):\n'
            '    res = pr.update_readable_copy({"state_repo": "j3w1/private-state", "branch": "main"}, exporter=exp)\n'
            '    assert res is None\n'
        )
        proc = subprocess.Popen([sys.executable, '-I', '-c', script],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            ready = proc.stdout.readline().strip()
            if ready != 'READY':
                self.fail(f'expected READY, got {ready!r}: {proc.stderr.read()}')
            self.assertTrue(list(self.work_root.iterdir()), 'working folder exists while run is active')
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=15)
            rest_out = proc.stdout.read()
            rest_err = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual(proc.returncode, 0, rest_err)
        self.assertEqual(rest_err, '', 'SIGTERM must not produce a traceback')
        self.assertIn('Reading copy stopped by signal; the encrypted backup is complete.', rest_out)
        self.assertEqual(self.remote('rev-parse', '--verify', '-q', 'refs/heads/readable').strip(), '')
        self.assertEqual(list(self.work_root.iterdir()), [], 'SIGTERM left working folder or .git behind')
        for root in (self.work_root, hp.PRESERVE):
            for p in root.rglob('*'):
                if p.is_file():
                    self.assertNotIn(marker.encode(), p.read_bytes())

    def test_leftover_from_previous_run_is_cleared_before_next_run(self):
        leftover = self.work_root / 'abandoned-run'
        (leftover / 'work/.git/objects').mkdir(parents=True)
        (leftover / 'work/SOUL.md').write_text('OM-INVENTED-LEFTOVER-321\n')
        (leftover / 'work/.git/objects/fake').write_text('OM-INVENTED-LEFTOVER-GIT-321\n')
        # Even when the next run refuses (repo public), the leftover is cleared before starting.
        with patch.object(pr, 'private', return_value=False):
            with self.assertRaises(pr.Refused):
                self.publish_notes()
        self.assertFalse(leftover.exists())
        self.assertEqual(list(self.work_root.iterdir()), [])
        # Also cleared before a succeeding run.
        (leftover / 'work/.git').mkdir(parents=True)
        (leftover / 'work/note.md').write_text('OM-INVENTED-LEFTOVER-2\n')
        self.assertEqual(self.publish_notes()['result'], 'published')
        self.assertFalse(leftover.exists())
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_export_readable_as_hermes_binds_to_reachable_unit_tmp_target(self):
        import om_hermes_update as upd
        import time
        export_dir = self.work_root / 'run1/export'
        seen = {}

        def fake_as_hermes(argv, **kw):
            seen['argv'] = argv
            seen['kw'] = kw
            return 0, json.dumps({'files': [], 'shipped': 0, 'skipped': 0}), ''

        with patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
                patch.object(upd, 'as_hermes', side_effect=fake_as_hermes):
            res = pr.export_readable_as_hermes(export_dir, time.monotonic() + 60)
        self.assertEqual(res['files'], [])
        self.assertTrue(pr.READABLE_UNIT_EXPORT.startswith('/tmp/'))
        self.assertEqual(seen['argv'][-2:], ['readable-export', pr.READABLE_UNIT_EXPORT])
        extra = seen['kw']['extra']
        self.assertIn('BindPaths=' + str(export_dir) + ':' + pr.READABLE_UNIT_EXPORT, extra)
        self.assertIn('PrivateNetwork=yes', extra)
        self.assertNotIn('BindPaths=' + str(export_dir), extra)

    def test_backup_checkouts_readback_and_restore_never_fetch_readable_branch(self):
        marker = 'OM-INVENTED-READABLE-ONLY-321'
        self.assertEqual(self.preserve(), 0)
        only = self.home / 'memories/only-on-readable.md'
        only.write_text(marker + '\n')
        self.assertEqual(self.publish_notes()['result'], 'published')
        only.unlink()
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_LFS_SKIP_SMUDGE='1')

        def all_objects(repo_dir):
            return subprocess.run(['git', '-C', str(repo_dir), 'cat-file', '--batch-all-objects', '--batch'],
                                  check=True, capture_output=True, env=env).stdout

        def refs(repo_dir):
            return subprocess.run(['git', '-C', str(repo_dir), 'for-each-ref', '--format=%(refname)'],
                                  check=True, capture_output=True, text=True, env=env).stdout.splitlines()

        # 1. Real legacy wildcard clone actually fetches readable objects onto disk; migration
        # refuses while pending, stashed, unpublished local commits, or local-only LFS objects exist,
        # then rebuilds a fresh single-branch checkout once clean and disposable.
        self.assertEqual(self.default_mem_root.parts[:2], ('/', 'run'))
        shutil.rmtree(pr.REPO_DIR)
        subprocess.run(['git', 'clone', '-q', 'file://' + str(self.bare), str(pr.REPO_DIR)], check=True, env=env)
        subprocess.run(['git', '-C', str(pr.REPO_DIR), 'fetch', '-q', 'origin', '+refs/heads/*:refs/remotes/origin/*'],
                       check=True, env=env)
        self.assertIn('refs/remotes/origin/readable', refs(pr.REPO_DIR))
        self.assertIn(marker.encode(), all_objects(pr.REPO_DIR), 'legacy wildcard fetch put marker in .git/objects')
        # Pending backup marker blocks automatic rebuild so pending work is preserved.
        pr.pending_path().write_text(json.dumps({'repo': 'j3w1/private-state', 'branch': 'main',
                                                 'commit': self.remote('rev-parse', 'main').strip()}) + '\n')
        with self.assertRaisesRegex(pr.Refused, 'pending'):
            pr.checkout('j3w1/private-state', 'main')
        self.assertTrue(pr.pending_path().exists())
        pr.pending_path().unlink()
        # Stashed changes block automatic rebuild.
        (pr.REPO_DIR / 'RESTORE.md').write_text('stashed edit\n')
        subprocess.run(['git', '-C', str(pr.REPO_DIR), '-c', 'user.name=t', '-c', 'user.email=t@x',
                        'stash', 'push', '-q'], check=True, env=env)
        with self.assertRaisesRegex(pr.Refused, 'stashed'):
            pr.checkout('j3w1/private-state', 'main')
        subprocess.run(['git', '-C', str(pr.REPO_DIR), 'stash', 'drop', '-q'], check=True, env=env)
        # Unpublished local commit on main blocks automatic rebuild.
        (pr.REPO_DIR / 'unpushed.txt').write_text('keep me\n')
        subprocess.run(['git', '-C', str(pr.REPO_DIR), 'add', 'unpushed.txt'], check=True, env=env)
        subprocess.run(['git', '-C', str(pr.REPO_DIR), '-c', 'user.name=t', '-c', 'user.email=t@x',
                        'commit', '-qm', 'unpushed'], check=True, env=env)
        with self.assertRaisesRegex(pr.Refused, 'unpublished'):
            pr.checkout('j3w1/private-state', 'main')
        subprocess.run(['git', '-C', str(pr.REPO_DIR), 'reset', '-q', '--hard', 'origin/main'], check=True, env=env)
        # Local-only LFS object blocks automatic rebuild (and staging dir is cleaned up).
        stray_oid = 'b' * 64
        stray_lfs = pr.REPO_DIR / '.git/lfs/objects' / stray_oid[:2] / stray_oid[2:4] / stray_oid
        stray_lfs.parent.mkdir(parents=True, exist_ok=True)
        stray_lfs.write_bytes(b'unpublished-lfs-bytes')
        with self.assertRaisesRegex(pr.Refused, 'local-only LFS'):
            pr.checkout('j3w1/private-state', 'main')
        self.assertTrue(stray_lfs.is_file(), 'refused rebuild must keep old checkout intact')
        self.assertEqual([p for p in pr.REPO_DIR.parent.iterdir() if '.rebuild-' in p.name], [])
        stray_lfs.unlink()
        # Once clean and disposable, migration rebuilds a fresh single-branch checkout with zero readable blobs.
        pr.checkout('j3w1/private-state', 'main')
        self.assertEqual(refs(pr.REPO_DIR), ['refs/remotes/origin/main'])
        self.assertNotIn(marker.encode(), all_objects(pr.REPO_DIR), 'rebuilt cache must drop legacy readable blobs')
        self.assertEqual(pr.git('j3w1/private-state', pr.REPO_DIR, 'config', '--local', '--get',
                                'preserve.filteredBranches').stdout.strip(), 'true')

        # 2. Symbolic origin/HEAD pruning must use --no-deref so origin/main stays intact.
        subprocess.run(['git', '-C', str(pr.REPO_DIR), 'symbolic-ref', 'refs/remotes/origin/HEAD',
                        'refs/remotes/origin/main'], check=True, env=env)
        pr.checkout('j3w1/private-state', 'main')
        self.assertEqual(refs(pr.REPO_DIR), ['refs/remotes/origin/main'])

        # 3. On-disk checkout holds ONLY the single requested branch (never readable, alias, descendant,
        # or even another lane like om-browser); multi-lane LFS accounting reads other lanes in memory
        # and removes its temporary memory folder afterwards.
        readable_sha = self.remote('rev-parse', 'readable').strip()
        subprocess.run(['git', '--git-dir', str(self.bare), 'update-ref', 'refs/heads/readable-alias', readable_sha],
                       check=True, env=env)
        scratch = self.base / 'descendant-work'
        subprocess.run(['git', 'clone', '-q', '--single-branch', '--branch', 'readable',
                        'file://' + str(self.bare), str(scratch)], check=True, env=env)
        (scratch / 'README.md').write_text('edited readme on descendant\n')
        subprocess.run(['git', '-C', str(scratch), 'add', 'README.md'], check=True, env=env)
        subprocess.run(['git', '-C', str(scratch), '-c', 'user.name=t', '-c', 'user.email=t@x',
                        'commit', '-qm', 'descendant edit'], check=True, env=env)
        subprocess.run(['git', '-C', str(scratch), 'push', '-q', 'origin', 'HEAD:refs/heads/readable-descendant'],
                       check=True, env=env)
        descendant_sha = self.remote('rev-parse', 'readable-descendant').strip()
        shutil.rmtree(scratch)
        browser_work = self.base / 'browser-lane'
        browser_work.mkdir()
        subprocess.run(['git', '-C', str(browser_work), 'init', '-q', '-b', 'om-browser'], check=True, env=env)
        (browser_work / 'om-browser/payload').mkdir(parents=True)
        (browser_work / 'om-browser/payload/profile.tar.zst.age').write_text(
            'version https://git-lfs.github.com/spec/v1\noid sha256:' + ('a' * 64) + '\nsize 4096\n')
        subprocess.run(['git', '-C', str(browser_work), 'add', '-A'], check=True, env=env)
        subprocess.run(['git', '-C', str(browser_work), '-c', 'user.name=t', '-c', 'user.email=t@x',
                        'commit', '-qm', 'browser backup'], check=True, env=env)
        subprocess.run(['git', '-C', str(browser_work), 'push', '-q', 'file://' + str(self.bare),
                        'HEAD:refs/heads/om-browser'], check=True, env=env)
        shutil.rmtree(browser_work)

        pr.checkout('j3w1/private-state', 'main')
        self.assertEqual(refs(pr.REPO_DIR), ['refs/remotes/origin/main'])
        self.assertNotIn(marker.encode(), all_objects(pr.REPO_DIR))
        # Requesting a branch that shares history with readable is refused before touching disk.
        for bad_branch in ('readable', 'readable-alias', 'readable-descendant'):
            with self.assertRaises(pr.Refused):
                pr.checkout('j3w1/private-state', bad_branch)
        # Multi-lane LFS accounting counts om-browser in memory without adding it to REPO_DIR.
        self.assertIn('a' * 64, pr.pointer_sizes('j3w1/private-state', pr.REPO_DIR))
        self.assertEqual(refs(pr.REPO_DIR), ['refs/remotes/origin/main'])
        self.assertEqual(list(self.mem_root.iterdir()), [], 'memory scratch must be empty after LFS accounting')

        # Subsequent backup (checkout + publish + readback) keeps both kept and temporary readback stores clean.
        earlier_main = self.remote('rev-parse', 'main').strip()
        say(self.home, 'another invented turn')
        clone_calls, readback_checked = [], []
        real_git, real_rmtree = pr.git, shutil.rmtree

        def spy_git(repo, cwd, *args, **kw):
            if args and args[0] == 'clone':
                clone_calls.append(args)
            return real_git(repo, cwd, *args, **kw)

        def spy_rmtree(path, *a, **kw):
            p = pathlib.Path(path)
            if p.name.startswith('readback-') and (p / 'c/.git').is_dir():
                readback_checked.append((refs(p / 'c'), all_objects(p / 'c')))
            return real_rmtree(path, *a, **kw)

        with patch.object(pr, 'git', side_effect=spy_git), patch.object(shutil, 'rmtree', side_effect=spy_rmtree):
            self.assertEqual(self.preserve(), 0)
        self.assertEqual(set(refs(pr.REPO_DIR)), {'refs/heads/main', 'refs/remotes/origin/main'})
        self.assertNotIn(marker.encode(), all_objects(pr.REPO_DIR))
        self.assertTrue(clone_calls and all('--no-tags' in c and '--single-branch' in c for c in clone_calls))
        self.assertTrue(readback_checked, 'readback temporary clone must be inspected before cleanup')
        for rb_refs, rb_objs in readback_checked:
            self.assertNotIn('refs/remotes/origin/readable', rb_refs)
            self.assertNotIn(marker.encode(), rb_objs)

        # fetch_revision refuses readable, alias, and descendant commits, and keeps tip + non-tip clones clean.
        for bad_rev in (readable_sha, descendant_sha):
            with self.assertRaisesRegex(pr.Refused, 'verified backup branch'):
                pr.fetch_revision('j3w1/private-state', bad_rev, lfs=False)
        for rev in (self.remote('rev-parse', 'main').strip(), earlier_main):
            clone = pr.fetch_revision('j3w1/private-state', rev, lfs=False)
            try:
                self.assertNotIn(marker.encode(), all_objects(clone))
            finally:
                shutil.rmtree(clone.parent, ignore_errors=True)

        # Even if refs/heads/readable is deleted on remote, readable-descendant is still refused.
        subprocess.run(['git', '--git-dir', str(self.bare), 'update-ref', '-d', 'refs/heads/readable'],
                       check=True, env=env)
        with self.assertRaisesRegex(pr.Refused, 'shares history'):
            pr.checkout('j3w1/private-state', 'readable-descendant')
        pr.checkout('j3w1/private-state', 'main')
        self.assertNotIn(marker.encode(), all_objects(pr.REPO_DIR))
        self.assertEqual(list(self.mem_root.iterdir()), [], 'memory scratch must be empty after all operations')

    def test_case_insensitive_git_names_and_root_total_limit(self):
        self.assertFalse(st.is_readable_path('skills/x/.GIT/config'))
        self.assertFalse(st.is_readable_path('skills/x/.GitAttributes'))
        self.assertFalse(st.is_readable_path('skills/x/.LFSCONFIG'))
        fake_exp = self.base / 'total-limit-export'
        (fake_exp / 'files/memories').mkdir(parents=True)
        (fake_exp / 'files/memories/a.md').write_text('a' * 70)
        (fake_exp / 'files/memories/b.md').write_text('b' * 70)
        with patch.object(st, 'READABLE_TOTAL_LIMIT', 100):
            prepared, counts = pr.prepare_readable_files(
                fake_exp,
                {'files': [{'path': 'memories/a.md', 'executable': False},
                           {'path': 'memories/b.md', 'executable': False}], 'shipped': 0, 'skipped': 0},
                'main',
            )
        self.assertIn('memories/a.md', prepared)
        self.assertNotIn('memories/b.md', prepared)
        self.assertEqual((counts['shown'], counts['not_shown_check']), (1, 1))

    def test_deadline_enforced_in_privacy_lookup_and_file_preparation(self):
        seen_timeouts = []

        def fake_private(repo, timeout=20):
            seen_timeouts.append(timeout)
            return True

        now = [100.0]
        with patch.object(pr.time, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(pr, 'private', side_effect=fake_private):
            pr._require_private_for_readable('j3w1/private-state', 104.2)
        self.assertEqual(len(seen_timeouts), 1)
        self.assertAlmostEqual(seen_timeouts[0], 4.2, places=3)

        fake_exp = self.base / 'deadline-export'
        (fake_exp / 'files/memories').mkdir(parents=True)
        (fake_exp / 'files/memories/a.md').write_text('first\n')
        (fake_exp / 'files/memories/b.md').write_text('second\n')
        ticks = iter([100.0, 106.0, 106.0])
        with patch.object(pr.time, 'monotonic', side_effect=lambda: next(ticks)):
            with self.assertRaisesRegex(pr.Refused, 'time limit'):
                pr.prepare_readable_files(
                    fake_exp,
                    {'files': [{'path': 'memories/a.md', 'executable': False},
                               {'path': 'memories/b.md', 'executable': False}], 'shipped': 0, 'skipped': 0},
                    'main',
                    deadline=105.0,
                )


if __name__ == '__main__':
    unittest.main()
