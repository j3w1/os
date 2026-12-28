"""OM Hermes preservation and restore, against a real local bare repository with Git LFS over
file://. Encryption is replaced by a stand-in that, like age, never repeats its output and
carries no plaintext; everything else is the real capture, commit, push and read-back."""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import re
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
import ce_hermes_paths as hp
import ce_hermes_preserve as pr
import ce_hermes_state as st

SENTINELS = ('CE-SENTINEL-ENV', 'CE-SENTINEL-AUTH', 'CE-SENTINEL-PAIR', 'CE-SENTINEL-TRANSCRIPT', 'CE-SENTINEL-TITLE')
RECIPIENT = 'age1' + 'q' * 58


def fake_seal(plain, recipient, out):
    import hashlib
    out.write_bytes(b'FAKE-AGE\n' + hashlib.sha256(plain).digest() + os.urandom(32))


class ClassifyTests(unittest.TestCase):
    def test_credentials_are_excluded_history_encrypted_and_knowledge_readable(self):
        cases = {'.env': 'excluded', 'auth.json': 'excluded', 'platforms/whatsapp/session/creds.json': 'excluded',
                 'platforms/pairing/x.json': 'excluded', 'state-snapshots/a/.env': 'excluded', 'logs/agent.log': 'excluded',
                 'state.db-wal': 'excluded', 'state.db': 'db', 'cron/executions.db': 'db', 'sessions/saved/a.json': 'sessions',
                 'SOUL.md': 'readable', 'memories/MEMORY.md': 'readable', 'skills/x/SKILL.md': 'readable',
                 'skills/x/.git/config': 'supporting', 'skills/x/.lfsconfig': 'supporting', 'kanban/board.json': 'supporting',
                 'config.yaml': 'supporting',
                 # 2.28.1: the running gateway's bookkeeping is runtime; its durable neighbours are not.
                 'gateway-starts.log': 'excluded', 'spawn-ledger.json': 'excluded', 'state/gateway.heartbeat': 'excluded',
                 'state/gateway.lifecycle.json': 'excluded', 'cron/ticker_heartbeat': 'excluded',
                 'cron/ticker_last_success': 'excluded', 'channel_directory.json': 'excluded',
                 'runtime/active_sessions.json': 'excluded', 'channel_aliases.json': 'supporting',
                 'state/other.json': 'supporting', 'cron/jobs.json': 'readable', '.hermes_history': 'supporting',
                 'models_dev_cache.json': 'supporting'}
        for rel, want in cases.items():
            with self.subTest(rel):
                self.assertEqual(st.classify(rel)[0], want)

    def test_config_keeps_preferences_and_drops_anything_credential_shaped(self):
        text = st.sanitize_config('display:\n  skin: dark\nmcp_servers:\n  x:\n    env:\n      TOKEN: abc\n'
                                  'providers:\n  api_key: sk-123\n  base_url: https://x\n')
        self.assertIn('skin: dark', text)
        self.assertNotIn('abc', text); self.assertNotIn('sk-123', text)
        self.assertIn('base_url', text)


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
        (seed / 'README.md').write_text('# ce-assist-state\n')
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
        e(patch.object(pr, 'remote_url', return_value=url))
        e(patch.object(pr, 'lfs_config', side_effect=lambda repo: [w if not w.startswith('lfs.url=') else 'lfs.url=' + url
                                                                   for w in real_lfs(repo)]))
        e(patch.object(st, 'HERMES_HOME', self.home))
        e(patch.object(st, 'CAPTURE_TMP', base / 'capture-tmp'))
        self.plain = {}
        e(patch.object(st, 'seal', side_effect=self.seal))
        self.sources = {'hermes': base / 'release/src/skills', 'ce': base / 'kit/templates/hermes-seed/skills'}
        for root in self.sources.values():
            root.mkdir(parents=True)
        e(patch.dict(st.SKILL_SOURCES, self.sources, clear=True))
        e(patch.object(pr, 'skill_sources', return_value=dict(self.sources)))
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
        (h / 'skills/ce-example').mkdir(parents=True)
        (h / 'skills/ce-example/SKILL.md').write_text('---\nname: ce-example\n---\n')
        (h / '.env').write_text('OPENAI_API_KEY=CE-SENTINEL-ENV-1\n')
        (h / 'auth.json').write_text('{"t": "CE-SENTINEL-AUTH-2"}')
        (h / 'platforms/pairing').mkdir(parents=True)
        (h / 'platforms/pairing/p.json').write_text('CE-SENTINEL-PAIR-3')
        (h / 'sessions/saved').mkdir(parents=True)
        (h / 'sessions/saved/a.json').write_text('{"title": "CE-SENTINEL-TITLE-5"}')
        con = sqlite3.connect(h / 'state.db')
        con.execute('create table messages(body text)')
        con.execute("insert into messages values('CE-SENTINEL-TRANSCRIPT-4')")
        con.commit(); con.close()

    def preserve(self):
        """One preserve apply, with the ce-hermes unit replaced by the same code in-process."""
        head = pr.remote_head('j3w1/private-state', 'main')
        pr.checkout('j3w1/private-state', 'main')
        pr.git('r', pr.REPO_DIR, 'checkout', '-q', '-B', 'main', head)
        pr.git('r', pr.REPO_DIR, 'reset', '-q', '--hard', head)
        staging = pr.STAGING / os.urandom(4).hex()
        staging.parent.mkdir(parents=True, exist_ok=True)
        result = self.captured(staging, self.settings['age_recipient'], pr.capture_previous('j3w1/private-state', head))
        try:
            return pr.publish('j3w1/private-state', 'main', head, staging, result, self.settings)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def captured(staging, recipient, previous):
        """The list and the capture as pr.capture hands them to publish; ApplyCase runs pr.capture itself."""
        listed = st.snapshot(previous)
        return dict(st.capture(staging, recipient, previous), snapshot=listed)

    def seal(self, plain, recipient, out):
        """The stand-in for age, remembering what each object holds as only the identity could tell."""
        fake_seal(plain, recipient, out)
        self.plain[out.read_bytes()] = plain

    def fetched(self):
        """The published revision with its encrypted objects, as a restore receives it."""
        out = self.base / ('fetched-' + os.urandom(3).hex())
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(out)], check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1'))
        for path in (out / 'payload').iterdir():
            oid = path.read_text().split('sha256:')[1].split()[0]
            shutil.copyfile(self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid, path)
        return out

    def bring_back(self, payload=None):
        """The real check and restore into an empty home; only age and the search probe are replaced."""
        fresh = self.base / ('fresh-' + os.urandom(3).hex())
        fresh.mkdir()
        with patch.object(st, 'HERMES_HOME', fresh), patch.object(st, 'RESTORE_TMP', self.base / 'restore-tmp'), \
             patch.object(st, 'search_probe', return_value={'messages': 1}), \
             patch.object(st, '_decrypt', side_effect=lambda blob, identity, name: self.plain[blob.read_bytes()]):
            result = st.restore_apply(payload or self.fetched(), 'AGE-SECRET-KEY-1X',
                                      self.base / ('rollback-' + os.urandom(3).hex()))
        return fresh, result

    def assert_moved(self, rel, *secrets):
        """`rel` is in the encrypted part and equal after a restore. Its name is in neither the readable part, the
        manifest nor the record of this copy (an earlier, clean version may be in the history); its flagged text is
        nowhere in the history either. assert_never_published covers names that were never clean."""
        payload = self.fetched()
        plain = self.plain[(payload / 'payload/flagged.tar.zst.age').read_bytes()]
        with tarfile.open(fileobj=io.BytesIO(plain)) as tar:
            self.assertEqual(tar.extractfile(rel).read(), (self.home / rel).read_bytes())
        self.assertFalse((payload / 'readable' / rel).exists())
        for text in (rel, *secrets):
            self.assertNotIn(text, self.remote('show', 'main:manifest.json'))
            self.assertNotIn(text, hp.PRESERVATIONS.read_text())
        for text in secrets:
            self.assertNotIn(text, self.remote('log', '-p', '--all'))
        fresh, _ = self.bring_back(payload)
        self.assertEqual((fresh / rel).read_bytes(), (self.home / rel).read_bytes())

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
        self.assertIn('readable/SOUL.md', files); self.assertIn('readable/memories/MEMORY.md', files)
        self.assertIn('payload/db-state.db.tar.zst.age', files); self.assertIn('manifest.json', files)
        pointer = self.remote('show', 'main:payload/db-state.db.tar.zst.age')
        self.assertTrue(pointer.startswith('version https://git-lfs.github.com/spec/v1'))
        oid = pointer.split('sha256:')[1].split()[0]
        self.assertTrue((self.bare / 'lfs/objects' / oid[:2] / oid[2:4] / oid).is_file(), 'the real object was uploaded')
        self.assertEqual(self.records()[-1]['result'], 'published')
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head, 'no commit from timestamps or re-encryption')
        self.assertEqual(self.records()[-1]['result'], 'no-change')

    def test_no_sentinel_reaches_git_history_or_the_readable_tree(self):
        self.preserve()
        con = sqlite3.connect(self.home / 'state.db'); con.execute("insert into messages values('more')"); con.commit(); con.close()
        self.preserve()
        history = self.remote('log', '-p', '--all') + self.remote('show', 'main:manifest.json')
        for sentinel in SENTINELS:
            self.assertNotIn(sentinel, history, sentinel)
        for p in (self.bare / 'lfs/objects').rglob('*'):
            if p.is_file():
                self.assertNotIn(b'CE-SENTINEL', p.read_bytes())
        manifest = json.loads(self.remote('show', 'main:manifest.json'))
        self.assertIn({'rule': '.env', 'files': 1}, manifest['excluded'])
        self.assertNotIn('created_at', json.dumps(manifest))

    def test_a_changed_store_replaces_only_its_component(self):
        self.preserve()
        before = json.loads(self.remote('show', 'main:manifest.json'))['components']
        con = sqlite3.connect(self.home / 'state.db'); con.execute("insert into messages values('new turn')"); con.commit(); con.close()
        self.preserve()
        after = json.loads(self.remote('show', 'main:manifest.json'))['components']
        self.assertNotEqual(before['db-state.db']['digest'], after['db-state.db']['digest'])
        self.assertEqual(before['sessions']['digest'], after['sessions']['digest'])
        self.assertEqual(len(pr.pointer_sizes('r')), 3, 'sizes come from distinct pointers across history')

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
        con = sqlite3.connect(self.home / 'state.db'); con.execute("insert into messages values('x')"); con.commit(); con.close()
        staging = pr.STAGING / 'moved'
        staging.parent.mkdir(parents=True, exist_ok=True)
        stale = pr.git('r', pr.REPO_DIR, 'rev-parse', 'HEAD').stdout.strip()
        result = self.captured(staging, RECIPIENT, pr.capture_previous('r', stale))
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

    def test_symlinks_are_recorded_and_never_archived(self):
        (self.home / 'skills/ce-example/latest').symlink_to('/etc/hostname')
        self.preserve()
        manifest = json.loads(self.remote('show', 'main:manifest.json'))
        self.assertIn({'path': 'skills/ce-example/latest', 'target': '/etc/hostname'}, manifest['links'])
        self.assertFalse([c for c in manifest['components'].values() if 'skills/ce-example/latest' in c.get('paths', [])])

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

    def test_credential_shaped_readable_text_moves_to_the_encrypted_part(self):
        (self.home / 'memories/MEMORY.md').write_text('the token is ghp_' + 'A' * 36 + '\n')
        self.assertEqual(self.preserve(), 0)
        self.assert_moved('memories/MEMORY.md', 'ghp_')

    def test_an_incomplete_capture_never_reaches_publication(self):
        with patch.object(st, 'inventory', return_value={'rows': [], 'errors': ['kanban/x: unreadable']}):
            self.assertFalse(st.capture(self.base / 'st-x', RECIPIENT, {})['complete'])
        import ce_hermes_update as upd
        with patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
             patch.object(upd, 'running', return_value={'state': 'inactive'}):
            good, bad = (0, json.dumps(st.snapshot({})), ''), (0, json.dumps({'complete': False, 'errors': ['x']}), '')
            for name, answers in (('capture', [good, bad]), ('list', [(0, json.dumps({'rows': [], 'errors': ['x']}), '')])):
                with self.subTest(name), patch.object(upd, 'as_hermes', side_effect=answers) as unit:
                    with self.assertRaisesRegex(pr.Refused, 'incomplete'):
                        pr.capture(self.base / ('st-' + name), RECIPIENT, {})
                    self.assertEqual([c.args[0][3] for c in unit.call_args_list], ['snapshot', 'capture'][:len(answers)])
            whole = {'complete': True, 'errors': [], 'readable': []}
            with patch.object(upd, 'as_hermes', side_effect=[good, (0, json.dumps(whole), '')]):
                self.assertEqual(pr.capture(self.base / 'st-z', RECIPIENT, {}), dict(whole, snapshot=st.snapshot({})),
                                 'the list of the first run is kept, not one the capture sends')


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
        result = self.captured(staging, RECIPIENT, pr.capture_previous('r', self.remote('rev-parse', 'main').strip()))
        self.assertTrue(result['components'])
        self.assertEqual({n for n, c in result['components'].items() if not c.get('reused')}, set())
        rules = {e['rule'] for e in result['excluded']}
        self.assertLessEqual(set(st.RUNTIME), rules)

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

    def test_the_manifest_names_the_runtime_rules_only(self):
        self.durable()
        self.gateway_cycle(1)
        self.preserve()
        manifest = json.loads(self.remote('show', 'main:manifest.json'))
        for rule in st.RUNTIME:
            self.assertIn({'rule': rule, 'files': 1}, manifest['excluded'])

    def test_restore_leaves_the_runtime_files_for_hermes_to_rebuild(self):
        # Review L2: restore alone moves every non-credential file aside, so what proves the fix is
        # that no capture carries these files: nothing restorable holds them.
        self.durable()
        self.gateway_cycle(1)
        staging = pr.STAGING / 'no-runtime'
        staging.parent.mkdir(parents=True, exist_ok=True)
        result = st.capture(staging, RECIPIENT, pr.capture_previous('r', None))
        carried = {p for c in result['components'].values() for p in c['paths']} | {r['path'] for r in result['readable']}
        self.assertEqual(carried & set(st.RUNTIME), set())
        self.assertIn('channel_aliases.json', result['components']['supporting']['paths'])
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


class SkillCase(PreserveRepoCase):
    """Helpers for the skill provenance tests; no tests of its own."""

    EXAMPLE = ('# Airtable\n\nExport the key first:\n\nAIRTABLE_API_KEY=your_api_key_here\n'
               'curl -H "Authorization: Bearer $AIRTABLE_API_KEY" https://api.airtable.com/v0/meta\n')
    TOKEN = 'the token is ghp_' + 'A' * 36 + '\n'

    def ship(self, source, rel, text, executable=False):
        """A file a release ships, and the unmodified copy Hermes or CE put in the home."""
        for root in (self.sources[source], self.home / 'skills'):
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            os.chmod(path, 0o755 if executable else 0o644)

    def manifest(self):
        return json.loads(self.remote('show', 'main:manifest.json'))

    def tree(self):
        return self.remote('ls-tree', '-r', '--name-only', 'main').split()

    def lfs_objects(self):
        return sorted(p.name for p in (self.bare / 'lfs/objects').rglob('*') if p.is_file())

    def payload(self):
        """The published revision as a restore on a new machine fetches it."""
        out = self.base / ('payload-' + os.urandom(3).hex())
        subprocess.run(['git', 'clone', '-q', str(self.bare), str(out)], check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_LFS_SKIP_SMUDGE='1'))
        return out

    def publish_with(self, edit):
        """One capture, changed by `edit` as a compromised capture could, then publish."""
        self.assertEqual(self.preserve(), 0)
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        pr.git('r', pr.REPO_DIR, 'reset', '-q', '--hard', head)
        staging = pr.STAGING / os.urandom(4).hex()
        staging.parent.mkdir(parents=True, exist_ok=True)
        result = self.captured(staging, RECIPIENT, pr.capture_previous('r', head))
        edit(result)
        with self.assertRaises(pr.Refused):
            pr.publish('j3w1/private-state', 'main', head, staging, result, self.settings)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head)
        self.assertEqual(self.lfs_objects(), objects)
        status = pr.git('r', pr.REPO_DIR, 'status', '--porcelain').stdout
        self.assertEqual(status, '', 'a refusal leaves the repository as it was')

    def restore(self, payload, home):
        empty = self.base / ('decrypted-' + os.urandom(3).hex())
        empty.mkdir()
        manifest = json.loads((payload / 'manifest.json').read_text())
        with patch.object(st, 'HERMES_HOME', home), \
             patch.object(st, 'restore_check', return_value={'at': str(empty), 'decrypted': [],
                                                             'rebuild': st.rebuild_plan(manifest)}):
            return st.restore_apply(payload, 'AGE-SECRET-KEY-1X', self.base / ('rollback-' + os.urandom(3).hex()))


class SkillProvenanceTests(SkillCase):
    """2.28.0: the first real preserve refused publication. 22 skill files Hermes ships unmodified
    hold documentation examples (`AIRTABLE_API_KEY=...`, `Authorization: Bearer $KEY`) that the
    credential scanner rightly flags. An unmodified stock or CE file is not personal state: it is
    recorded by digest and rebuilt from the installed release. Everything personal or edited is
    still readable, and still scanned."""

    def test_the_example_text_is_what_the_scanner_refuses(self):
        from ce_redact import sanitize
        self.assertTrue(sanitize(self.EXAMPLE)[1], 'the fixture must be credential-shaped to prove anything')

    def test_an_unchanged_stock_skill_with_example_secrets_is_rebuilt_not_copied(self):
        self.ship('hermes', 'productivity/airtable/SKILL.md', self.EXAMPLE)
        self.assertEqual(self.preserve(), 0)
        manifest = self.manifest()
        self.assertEqual(manifest['schema_version'], 2)
        self.assertIn({'path': 'skills/productivity/airtable/SKILL.md', 'sha256': sha(self.EXAMPLE), 'source': 'hermes'},
                      manifest['reconstructible'])
        self.assertNotIn('readable/skills/productivity/airtable/SKILL.md', self.tree())
        self.assertNotIn('AIRTABLE_API_KEY', self.remote('log', '-p', '--all'))
        self.assertIn('readable/SOUL.md', self.tree(), 'personal state is still preserved')

    def test_an_edited_stock_skill_is_personal_readable_and_scanned(self):
        self.ship('hermes', 'productivity/airtable/SKILL.md', self.EXAMPLE)
        (self.home / 'skills/productivity/airtable/SKILL.md').write_text('# Airtable\n\nOur base is the CRM one.\n')
        self.assertEqual(self.preserve(), 0)
        self.assertIn('readable/skills/productivity/airtable/SKILL.md', self.tree())
        self.assertEqual(self.manifest()['reconstructible'], [])
        # An edited copy that keeps the example is scanned like any personal file, and moved.
        (self.home / 'skills/productivity/airtable/SKILL.md').write_text(self.EXAMPLE + '\nOur base is the CRM one.\n')
        self.assertEqual(self.preserve(), 0)
        self.assert_moved('skills/productivity/airtable/SKILL.md', 'AIRTABLE_API_KEY')

    def test_an_unchanged_ce_seed_is_rebuilt_and_an_edited_one_preserved(self):
        guide = '---\nname: ce-example\n---\nThe CE guide.\n'
        self.ship('ce', 'ce-example/SKILL.md', guide)
        (self.home / 'skills/ce-example/.ce-seed.json').write_text(json.dumps({'SKILL.md': sha(guide)}))
        self.assertEqual(self.preserve(), 0)
        self.assertIn({'path': 'skills/ce-example/SKILL.md', 'sha256': sha(guide), 'source': 'ce'},
                      self.manifest()['reconstructible'])
        self.assertNotIn('readable/skills/ce-example/SKILL.md', self.tree())
        self.assertIn('readable/skills/ce-example/.ce-seed.json', self.tree(), "CE's own record stays preserved")
        (self.home / 'skills/ce-example/SKILL.md').write_text(guide + 'Owner note: prefer short answers.\n')
        self.assertEqual(self.preserve(), 0)
        self.assertIn('readable/skills/ce-example/SKILL.md', self.tree())
        self.assertEqual(self.manifest()['reconstructible'], [])

    def test_a_new_personal_skill_is_preserved_and_a_real_token_in_it_moves_it(self):
        (self.home / 'skills/mine').mkdir(parents=True)
        (self.home / 'skills/mine/SKILL.md').write_text('---\nname: mine\n---\nMy own routine.\n')
        self.assertEqual(self.preserve(), 0)
        self.assertIn('readable/skills/mine/SKILL.md', self.tree())
        (self.home / 'skills/mine/SKILL.md').write_text(self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        self.assert_moved('skills/mine/SKILL.md', 'ghp_')

    def test_a_real_token_in_an_edited_stock_skill_moves_it(self):
        self.ship('hermes', 'software-development/github/SKILL.md', '# GitHub\n')
        (self.home / 'skills/software-development/github/SKILL.md').write_text('# GitHub\n' + self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        self.assert_moved('skills/software-development/github/SKILL.md', 'ghp_')

    def test_an_unchanged_second_preserve_makes_no_commit_and_no_new_lfs_object(self):
        self.ship('hermes', 'productivity/airtable/SKILL.md', self.EXAMPLE)
        self.ship('ce', 'ce-example/SKILL.md', '---\nname: ce-example\n---\n')
        self.assertEqual(self.preserve(), 0)
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head)
        self.assertEqual(self.lfs_objects(), objects)
        self.assertEqual(self.records()[-1]['result'], 'no-change')

    def test_root_refuses_a_claim_the_installed_release_does_not_hold(self):
        self.ship('hermes', 'a/SKILL.md', 'stock\n')
        good = {'path': 'skills/a/SKILL.md', 'sha256': sha('stock\n'), 'source': 'hermes'}
        self.assertEqual(pr.verify_reconstructible([good], set()), [good])
        outside = self.base / 'outside.md'
        outside.write_text('stock\n')
        (self.sources['hermes'] / 'b').mkdir()
        (self.sources['hermes'] / 'b/SKILL.md').symlink_to(outside)
        for bad in (dict(good, sha256='0' * 64), dict(good, source='other'), dict(good, path='SOUL.md'),
                    dict(good, path='skills/../SOUL.md'), dict(good, path='skills/b/SKILL.md')):
            with self.subTest(bad), self.assertRaises(pr.Refused):
                pr.verify_reconstructible([bad], set())
        with self.assertRaises(pr.Refused):
            pr.verify_reconstructible([good], {'skills/a/SKILL.md'})
        with self.assertRaises(pr.Refused):
            pr.verify_reconstructible([good, good], set())

    def test_a_link_in_the_home_or_the_source_is_never_stock(self):
        outside = self.base / 'outside.md'
        outside.write_text('same\n')
        (self.sources['hermes'] / 'b').mkdir()
        (self.sources['hermes'] / 'b/SKILL.md').symlink_to(outside)
        (self.home / 'skills/b').mkdir()
        (self.home / 'skills/b/SKILL.md').write_text('same\n')
        rows = {r['path']: r['class'] for r in st.inventory(self.home)['rows']}
        self.assertEqual(rows['skills/b/SKILL.md'], 'readable', 'a linked source file proves nothing')
        self.ship('hermes', 'c/SKILL.md', 'stock\n')
        (self.home / 'skills/c/SKILL.md').unlink()
        (self.home / 'skills/c/SKILL.md').symlink_to(self.sources['hermes'] / 'c/SKILL.md')
        rows = {r['path']: r['class'] for r in st.inventory(self.home)['rows']}
        self.assertEqual(rows['skills/c/SKILL.md'], 'supporting', 'a link in the home is recorded, never rebuilt')

    def test_restore_rebuilds_stock_and_ce_files_then_lays_personal_edits_over_them(self):
        self.ship('hermes', 'software-development/github/SKILL.md', self.EXAMPLE)
        self.ship('hermes', 'software-development/github/scripts/gh-env.sh', '#!/bin/sh\necho gh\n', executable=True)
        self.ship('hermes', 'productivity/airtable/SKILL.md', self.EXAMPLE)
        (self.home / 'skills/productivity/airtable/SKILL.md').write_text('# Airtable\n\nEdited by the owner.\n')
        self.ship('hermes', 'media/gif-search/SKILL.md', '# GIF search\n')
        (self.home / 'skills/media/gif-search/SKILL.md').unlink()            # deleted by the owner
        guide = '---\nname: ce-example\n---\nThe CE guide.\n'
        self.ship('ce', 'ce-example/SKILL.md', guide)
        (self.home / 'skills/.bundled_manifest').write_text('github:1\nairtable:2\ngif-search:3\n')
        (self.home / 'skills/mine').mkdir()
        (self.home / 'skills/mine/SKILL.md').write_text('My own routine.\n')
        (self.home / 'scripts').mkdir()
        (self.home / 'scripts/run.sh').write_text('#!/bin/sh\n')
        os.chmod(self.home / 'scripts/run.sh', 0o700)
        self.assertEqual(self.preserve(), 0)
        # A rebuilt machine: Hermes has seeded every stock skill again, the deleted one included.
        fresh = self.base / 'fresh'
        for rel, text in (('skills/media/gif-search/SKILL.md', '# GIF search\n'),
                          ('skills/productivity/airtable/SKILL.md', self.EXAMPLE),
                          ('skills/software-development/github/SKILL.md', 'stale\n')):
            (fresh / rel).parent.mkdir(parents=True, exist_ok=True)
            (fresh / rel).write_text(text)
        result = self.restore(self.payload(), fresh)
        skills = fresh / 'skills'
        self.assertEqual((skills / 'software-development/github/SKILL.md').read_text(), self.EXAMPLE)
        self.assertEqual(stat.S_IMODE((skills / 'software-development/github/SKILL.md').stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((skills / 'software-development/github/scripts/gh-env.sh').stat().st_mode), 0o755)
        self.assertEqual((skills / 'productivity/airtable/SKILL.md').read_text(), '# Airtable\n\nEdited by the owner.\n',
                         'the personal edit is laid over the rebuilt stock file')
        self.assertFalse((skills / 'media/gif-search/SKILL.md').exists(), 'a deleted stock skill stays deleted')
        self.assertEqual((skills / 'ce-example/SKILL.md').read_text(), guide)
        self.assertEqual((skills / '.bundled_manifest').read_text(), 'github:1\nairtable:2\ngif-search:3\n')
        self.assertEqual((skills / 'mine/SKILL.md').read_text(), 'My own routine.\n')
        self.assertEqual(stat.S_IMODE((fresh / 'scripts/run.sh').stat().st_mode), 0o700, 'an executable keeps its bit')
        self.assertEqual(result['rebuild'], {'exact': 3, 'newer': [], 'newer_skills': [], 'ce_newer': 0, 'missing': []})

    def test_restore_names_what_the_installed_release_rebuilds_differently_or_no_longer_ships(self):
        self.ship('hermes', 'a/SKILL.md', 'v1\n')
        self.ship('hermes', 'b/SKILL.md', 'gone soon\n')
        self.assertEqual(self.preserve(), 0)
        (self.sources['hermes'] / 'a/SKILL.md').write_text('v2\n')          # a newer Hermes release
        (self.sources['hermes'] / 'b/SKILL.md').unlink()
        fresh = self.base / 'fresh2'
        fresh.mkdir()
        result = self.restore(self.payload(), fresh)
        self.assertEqual(result['rebuild'], {'exact': 0, 'newer': ['skills/a/SKILL.md'], 'newer_skills': ['skills/a'],
                                             'ce_newer': 0, 'missing': ['skills/b/SKILL.md']})
        self.assertEqual((fresh / 'skills/a/SKILL.md').read_text(), 'v2\n')
        self.assertFalse((fresh / 'skills/b/SKILL.md').exists())
        lines = '\n'.join(pr.rebuild_lines(result['rebuild']))
        self.assertIn('skills reset', lines)
        self.assertIn('no longer shipped', lines)
        self.assertIn('skills/a', lines)
        self.assertEqual(pr.rebuild_lines({'exact': 5, 'newer': [], 'newer_skills': [], 'ce_newer': 2, 'missing': []}), [],
                         'CE records its own newer seed; nothing to tell')

    def test_the_plan_counts_rebuilt_files_apart_from_readable_ones(self):
        self.ship('hermes', 'productivity/airtable/SKILL.md', self.EXAMPLE)
        text = '\n'.join(pr.render_inventory(st.inventory(self.home)))
        self.assertIn('rebuilt, not copied', text)
        self.assertIn('readable Git files', text)


class ProvenanceReviewTests(SkillCase):
    """The corrections from the 2.28.0 review, on the same repository fixture."""

    def test_an_untouched_file_of_an_edited_skill_stays_stock_after_the_release_moves_on(self):
        # F1: an edited skill is never updated by Hermes, so a newer release's copy of its other
        # files no longer matches. The published preservation proved them stock; they stay so.
        self.ship('hermes', 'productivity/airtable/SKILL.md', '# Airtable\n')
        self.ship('hermes', 'productivity/airtable/references/api.md', self.EXAMPLE)
        (self.home / 'skills/productivity/airtable/SKILL.md').write_text('# Airtable\n\nOur CRM base.\n')
        self.assertEqual(self.preserve(), 0)
        (self.sources['hermes'] / 'productivity/airtable/references/api.md').write_text(self.EXAMPLE + 'v2\n')
        self.assertEqual(self.preserve(), 0)
        manifest = self.manifest()
        self.assertEqual(manifest['stock_earlier'], [{'path': 'skills/productivity/airtable/references/api.md',
                                                      'sha256': sha(self.EXAMPLE), 'source': 'hermes'}])
        self.assertEqual(manifest['components']['skills-earlier']['files'], 1)
        self.assertNotIn('readable/skills/productivity/airtable/references/api.md', self.tree())
        self.assertIn('readable/skills/productivity/airtable/SKILL.md', self.tree(), 'the edit is still readable')
        self.assertNotIn('AIRTABLE_API_KEY', self.remote('log', '-p', '--all'))
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        self.assertEqual(self.preserve(), 0, 'and it keeps that standing: nothing changes')
        self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))

    def test_a_skill_upstream_dropped_stays_stock(self):
        # F1: Hermes leaves a skill upstream removed on disk and only forgets it.
        self.ship('hermes', 'media/gif-search/SKILL.md', self.EXAMPLE)
        self.assertEqual(self.preserve(), 0)
        shutil.rmtree(self.sources['hermes'] / 'media')
        self.assertEqual(self.preserve(), 0)
        self.assertEqual([e['path'] for e in self.manifest()['stock_earlier']], ['skills/media/gif-search/SKILL.md'])

    def test_an_earlier_stock_file_that_changes_is_personal_again_and_scanned(self):
        self.ship('hermes', 'media/gif-search/SKILL.md', '# GIF\n')
        self.assertEqual(self.preserve(), 0)
        shutil.rmtree(self.sources['hermes'] / 'media')
        (self.home / 'skills/media/gif-search/SKILL.md').write_text('# GIF\n' + self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.manifest()['stock_earlier'], [])
        self.assert_moved('skills/media/gif-search/SKILL.md', 'ghp_')

    def test_publish_refuses_a_false_reconstructible_claim_end_to_end(self):
        # F3: the claim check is proven where it matters, not only as a unit.
        self.ship('hermes', 'a/SKILL.md', 'stock\n')
        for bad in ({'path': 'skills/a/SKILL.md', 'sha256': '0' * 64, 'source': 'hermes'},
                    {'path': 'SOUL.md', 'sha256': sha('You are OM Hermes.\n'), 'source': 'hermes'},
                    {'path': 'skills/./a/SKILL.md', 'sha256': sha('stock\n'), 'source': 'hermes'}):
            with self.subTest(bad):
                self.publish_with(lambda result: result['reconstructible'].append(bad))

    def test_publish_refuses_a_false_earlier_stock_claim(self):
        (self.home / 'skills/mine').mkdir(parents=True)
        (self.home / 'skills/mine/SKILL.md').write_text('mine\n')

        def claim(result):
            result['stock_earlier'].append({'path': 'skills/mine/SKILL.md', 'sha256': sha('mine\n'), 'source': 'hermes'})
        self.publish_with(claim)

    def test_malformed_lists_refuse_cleanly(self):
        # N4: a refusal, never a TypeError.
        for bad in ({}, [None], [{'path': 3, 'sha256': 'x', 'source': 'hermes'}]):
            with self.subTest(bad), self.assertRaises(pr.Refused):
                pr.verify_reconstructible(bad, set())

    def test_an_unchanged_optional_skill_is_rebuilt_from_the_optional_tree(self):
        # F2: official optional skills install at the same relative path they ship at.
        self.sources['hermes-optional'] = self.base / 'release/src/optional-skills'
        self.sources['hermes-optional'].mkdir(parents=True)
        with patch.dict(st.SKILL_SOURCES, self.sources, clear=True), \
             patch.object(pr, 'skill_sources', return_value=dict(self.sources)):
            self.ship('hermes-optional', 'finance/ledger/SKILL.md', self.EXAMPLE)
            self.assertEqual(self.preserve(), 0)
        self.assertIn({'path': 'skills/finance/ledger/SKILL.md', 'sha256': sha(self.EXAMPLE), 'source': 'hermes-optional'},
                      self.manifest()['reconstructible'])

    def test_the_manifest_names_no_file_in_an_excluded_folder_or_an_encrypted_archive(self):
        # F6: WhatsApp session files are named after contacts.
        session = self.home / 'platforms/whatsapp/session'
        session.mkdir(parents=True)
        (session / 'session-12025550123.0.json').write_text('{}')
        (self.home / 'sessions/saved/chat-with-12025550123.json').write_text('{}')
        self.assertEqual(self.preserve(), 0)
        text = self.remote('show', 'main:manifest.json')
        self.assertNotIn('12025550123', text)
        manifest = json.loads(text)
        self.assertIn({'rule': 'platforms/whatsapp/session/', 'files': 1}, manifest['excluded'])
        self.assertEqual(manifest['components']['sessions']['files'], 2)
        self.assertEqual(manifest['components']['db-state.db']['paths'], ['state.db'], 'restore checks this one')

    def test_a_credential_shaped_link_target_stops_publication(self):
        (self.home / 'skills/mine').mkdir(parents=True)
        (self.home / 'skills/mine/note').symlink_to('ghp_' + 'B' * 36)
        with self.assertRaisesRegex(pr.Refused, 'manifest.json would carry'):
            self.preserve()

    def test_an_executable_personal_file_is_stable_across_preserves(self):
        (self.home / 'scripts').mkdir()
        (self.home / 'scripts/run.sh').write_text('#!/bin/sh\n')
        os.chmod(self.home / 'scripts/run.sh', 0o700)
        self.assertEqual(self.preserve(), 0)
        head = self.remote('rev-parse', 'main').strip()
        self.assertIn({'path': 'scripts/run.sh', 'sha256': sha('#!/bin/sh\n'), 'bytes': 10, 'executable': True},
                      self.manifest()['readable'])
        self.assertIn({'path': 'SOUL.md', 'sha256': sha('You are OM Hermes.\n'), 'bytes': 19}, self.manifest()['readable'])
        self.assertEqual(self.preserve(), 0)
        self.assertEqual(self.remote('rev-parse', 'main').strip(), head)

    def test_restore_leaves_no_emptied_skill_folder(self):
        # N6: an empty folder reads to Hermes as a present, customized skill.
        self.ship('hermes', 'media/gif-search/SKILL.md', '# GIF\n')
        (self.home / 'skills/media/gif-search/SKILL.md').unlink()
        self.assertEqual(self.preserve(), 0)
        fresh = self.base / 'fresh3'
        (fresh / 'skills/media/gif-search').mkdir(parents=True)
        (fresh / 'skills/media/gif-search/SKILL.md').write_text('# GIF\n')
        self.restore(self.payload(), fresh)
        self.assertFalse((fresh / 'skills/media').exists())


class FlaggedCase(SkillCase):
    """os#263: one flagged file no longer stops the whole copy. Invented values only."""

    BRIDGE = 'scripts/whatsapp-bridge/'

    def setUp(self):
        super().setUp()
        self.sources['hermes-scripts'] = self.base / 'release/src/scripts'
        self.sources['hermes-scripts'].mkdir(parents=True)
        e = self.stack.enter_context
        e(patch.dict(st.SKILL_SOURCES, self.sources, clear=True))
        e(patch.object(pr, 'skill_sources', return_value=dict(self.sources)))

    def put(self, rel, text, mode=0o600):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.chmod(path, mode)

    def ship_bridge(self, name, text):
        """A bridge file the release ships and the unchanged copy Hermes keeps in its home."""
        path = self.sources['hermes-scripts'] / 'whatsapp-bridge' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.put(self.BRIDGE + name, text, 0o644)

    def said(self):
        """One preserve, and what it told the person."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.preserve(), 0)
        return out.getvalue()

    def assert_never_published(self, *texts):
        everything = self.remote('log', '-p', '--all')
        for text in texts:
            self.assertNotIn(text, everything)


class ShippedFilesTests(FlaggedCase):
    def test_an_unchanged_bridge_file_is_left_out_and_a_changed_one_is_never_taken_for_stock(self):
        self.ship_bridge('bridge.js', self.EXAMPLE)
        self.ship_bridge('allowlist.js', 'export const a = 1;\n')
        self.put(self.BRIDGE + 'allowlist.js', 'export const a = 2;\n')
        self.put('scripts/mine.sh', 'echo mine\n')
        self.assertEqual(self.preserve(), 0)
        manifest, tree = self.manifest(), self.tree()
        self.assertIn({'path': self.BRIDGE + 'bridge.js', 'sha256': sha(self.EXAMPLE), 'source': 'hermes-scripts'},
                      manifest['reconstructible'])
        self.assertNotIn('readable/' + self.BRIDGE + 'bridge.js', tree)
        self.assertIn('readable/' + self.BRIDGE + 'allowlist.js', tree, 'a changed file is personal')
        self.assertIn('readable/scripts/mine.sh', tree)
        self.assert_never_published('AIRTABLE_API_KEY')

    def test_a_file_counts_as_shipped_only_in_the_place_its_source_fills(self):
        self.ship_bridge('bridge.js', 'shipped\n')
        self.put('skills/whatsapp-bridge/bridge.js', 'shipped\n')
        self.put('memories/bridge.js', 'shipped\n')
        rows = {r['path']: r['class'] for r in st.inventory(self.home)['rows']}
        self.assertEqual(rows[self.BRIDGE + 'bridge.js'], 'reconstructible')
        self.assertEqual(rows['skills/whatsapp-bridge/bridge.js'], 'readable')
        self.assertEqual(rows['memories/bridge.js'], 'readable')
        good = {'path': self.BRIDGE + 'bridge.js', 'sha256': sha('shipped\n'), 'source': 'hermes-scripts'}
        self.assertEqual(pr.verify_reconstructible([good], set()), [good])
        for bad in (dict(good, source='hermes'), dict(good, path='skills/whatsapp-bridge/bridge.js'),
                    dict(good, path='scripts/../scripts/whatsapp-bridge/bridge.js'), dict(good, sha256='0' * 64)):
            with self.subTest(bad), self.assertRaises(pr.Refused):
                pr.verify_reconstructible([bad], set())

    def test_an_unchanged_bridge_file_stays_stock_after_the_release_moves_on(self):
        self.ship_bridge('bridge.js', self.EXAMPLE)
        self.assertEqual(self.preserve(), 0)
        (self.sources['hermes-scripts'] / 'whatsapp-bridge/bridge.js').write_text('v2\n')
        self.assertEqual(self.preserve(), 0)
        manifest = self.manifest()
        self.assertEqual(manifest['stock_earlier'], [{'path': self.BRIDGE + 'bridge.js', 'sha256': sha(self.EXAMPLE),
                                                      'source': 'hermes-scripts'}])
        self.assertIsNone(pr.manifest_problem(manifest))
        self.assert_never_published('AIRTABLE_API_KEY')

    def test_a_manifest_names_shipped_files_only_in_the_place_of_their_source(self):
        manifest = dict(LatestPreservationTests.MANIFEST)
        entry = {'path': self.BRIDGE + 'bridge.js', 'sha256': 'a' * 64, 'source': 'hermes-scripts'}
        self.assertIsNone(pr.manifest_problem(dict(manifest, reconstructible=[entry])))
        for bad in (dict(entry, source='hermes'), dict(entry, path='skills/a/SKILL.md'), dict(entry, path='SOUL.md')):
            with self.subTest(bad):
                self.assertIsNotNone(pr.manifest_problem(dict(manifest, reconstructible=[bad])))
                with self.assertRaises(ValueError):
                    st.rebuild_entries({'reconstructible': [bad]})


class FlaggedFilesTests(FlaggedCase):
    def test_a_flagged_file_is_encrypted_and_the_rest_is_copied(self):
        self.ship('hermes', 'productivity/airtable/SKILL.md', '# Airtable\n')
        self.put('skills/productivity/airtable/SKILL.md', self.EXAMPLE + 'Our base is the CRM one.\n')
        self.put('memories/ACCESS.md', self.TOKEN)
        text = self.said()
        tree, manifest = self.tree(), self.manifest()
        self.assertIn('readable/SOUL.md', tree)
        self.assertIn('readable/memories/MEMORY.md', tree)
        self.assertIn('payload/flagged.tar.zst.age', tree)
        self.assertEqual(manifest['components']['flagged']['files'], 2)
        self.assertNotIn('paths', manifest['components']['flagged'])
        self.assert_never_published('ghp_', 'AIRTABLE_API_KEY', 'ACCESS.md', 'productivity/airtable')
        for name in ('memories/ACCESS.md', 'skills/productivity/airtable/SKILL.md'):
            self.assertIn(name, text)
        self.assertNotIn('ghp_', text)
        self.assertNotIn('AIRTABLE_API_KEY', text)
        self.assertEqual(self.records()[-1]['flagged_files'], 2)
        self.assertNotIn('ACCESS.md', json.dumps(self.records()))

    def test_every_flagged_file_is_named(self):
        names = ['memories/note-' + str(n) + '.md' for n in range(8)]
        for name in names:
            self.put(name, self.TOKEN)
        text = self.said()
        for name in names:
            self.assertIn(name, text)

    def test_an_unchanged_flagged_file_publishes_nothing_again_and_is_still_named(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.said()
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        self.assertIn('memories/ACCESS.md', self.said())
        self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))
        self.assertEqual(self.records()[-1]['result'], 'no-change')

    def test_a_file_that_is_clean_again_becomes_readable_again(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.said()
        self.put('memories/ACCESS.md', 'nothing special\n')
        self.assertNotIn('ACCESS.md', self.said())
        self.assertIn('readable/memories/ACCESS.md', self.tree())
        self.assertNotIn('flagged', self.manifest()['components'])

    def test_a_flagged_file_name_stops_everything_and_is_never_shown(self):
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        path = 'memories/ghp_' + 'C' * 36 + '.md'
        for text in ('harmless text\n', self.TOKEN):
            with self.subTest(text[:8]):
                self.put(path, text)
                with self.assertRaisesRegex(pr.Refused, 'file name') as caught:
                    self.preserve()
                self.assertNotIn('ghp_', str(caught.exception))
                self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))

    def test_without_encryption_nothing_is_published_and_no_flagged_file_is_lost(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        for error in (FileNotFoundError(2, 'No such file or directory', 'age'),
                      subprocess.CalledProcessError(1, ['age'], b'', b'failed')):
            with self.subTest(type(error).__name__), patch.object(st, 'seal', side_effect=error), \
                 self.assertRaises(type(error)):
                self.preserve()
            self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))

    def test_a_failure_while_sealing_the_flagged_files_publishes_nothing(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        sealed = []

        def seal(plain, recipient, out):
            if out.name.startswith('flagged'):
                raise subprocess.CalledProcessError(1, ['age'], b'', b'failed')
            sealed.append(out.name)
            self.seal(plain, recipient, out)
        with patch.object(st, 'seal', side_effect=seal), self.assertRaises(subprocess.CalledProcessError):
            self.preserve()
        self.assertTrue(sealed, 'other parts were already encrypted')
        self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))

    def test_a_capture_that_drops_or_hides_a_moved_file_is_refused(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.put('memories/SECOND.md', self.TOKEN)
        for name, edit in (
                ('unsafe', lambda r: r['components']['flagged'].update(paths=['../x'])),
                ('twice', lambda r: r['components']['flagged'].update(paths=['SOUL.md'])),
                ('one member dropped', lambda r: r['components']['flagged']['paths'].pop()),
                ('the whole part dropped', lambda r: r['components'].pop('flagged')),
                ('a readable file dropped', lambda r: r['readable'].pop(0)),
                ('settings dropped', lambda r: r['components']['supporting']['paths'].remove('config.yaml')),
                ('a file called a link', lambda r: (r['readable'].remove(next(
                    x for x in r['readable'] if x['path'] == 'memories/MEMORY.md')),
                    r['links'].append({'path': 'memories/MEMORY.md', 'target': 'x'}))),
                ('a file more than the home holds', lambda r: r['components']['flagged']['paths'].append('memories/x.md')),
        ):
            with self.subTest(name):
                self.put('config.yaml', 'model: x\n')
                self.publish_with(edit)

    def test_an_edited_file_is_never_taken_for_a_shipped_one_even_when_the_capture_says_so(self):
        # The claim names the release's own digest, so only the separate list of the home can tell.
        self.ship_bridge('bridge.js', 'shipped\n')
        path = self.BRIDGE + 'bridge.js'

        def edited(result):
            self.assertIn(path, [r['path'] for r in result['reconstructible']])
            for row in result['snapshot']['rows']:
                if row['path'] == path:
                    row.update({'class': 'readable', 'component': path, 'sha256': sha('edited\n')})
        self.publish_with(edited)

    def one_capture(self, edit):
        """A capture of the home as it is now, changed by `edit(result, staging)`, is refused; main stays."""
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        pr.git('r', pr.REPO_DIR, 'reset', '-q', '--hard', head)
        staging = pr.STAGING / os.urandom(4).hex()
        staging.parent.mkdir(parents=True, exist_ok=True)
        result = self.captured(staging, RECIPIENT, pr.capture_previous('r', head))
        edit(result, staging)
        with self.assertRaises(pr.Refused) as caught:
            pr.publish('j3w1/private-state', 'main', head, staging, result, self.settings)
        self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))
        return str(caught.exception)

    def test_an_earlier_part_never_stands_in_for_changed_contents(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        old = self.manifest()['components']['flagged']['digest']
        self.put('memories/ACCESS.md', 'another line\n' + self.TOKEN)
        self.assertIn('an encrypted part', self.one_capture(
            lambda result, staging: result['components']['flagged'].update(reused=True, digest=old)))
        self.put('memories/ACCESS.md', self.TOKEN, 0o700)
        self.assertIn('an encrypted part', self.one_capture(
            lambda result, staging: result['components']['flagged'].update(reused=True, digest=old)))

    def test_only_the_file_the_encryption_finished_is_published(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        part = 'payload/flagged.tar.zst.age'
        for name, change in (('stale', lambda data: b'FAKE-AGE\n' + b'x' * 64), ('shortened', lambda data: data[:-1])):
            with self.subTest(name):
                self.put('memories/ACCESS.md', name + ' ' + self.TOKEN)
                self.assertIn('not the file the encryption finished', self.one_capture(
                    lambda result, staging: (staging / part).write_bytes(change((staging / part).read_bytes()))))
        real = pr.git

        def swapped(repo, cwd, *args, **kw):
            done = real(repo, cwd, *args, **kw)
            if args == ('show', ':' + part):
                done.stdout = done.stdout.replace(done.stdout.split('sha256:')[1][:64], 'a' * 64)
            return done
        with patch.object(pr, 'git', side_effect=swapped):
            self.assertIn('not stored as it was encrypted', self.one_capture(lambda result, staging: None))

    def test_the_length_of_an_encrypted_file_shows_whether_it_is_whole(self):
        header = b'age-encryption.org/v1\n-> X25519 ' + b'A' * 43 + b'\n' + b'B' * 43 + b'\n--- ' + b'C' * 43 + b'\n'
        out = self.base / 'part.age'
        for size, tags in ((0, 1), (1, 1), (65536, 1), (65537, 2)):
            whole = header + b'n' * 16 + b'x' * (size + 16 * tags)
            for data, want in ((whole, True), (whole[:-1], False), (whole + b'x', False), (whole[30:], False)):
                with self.subTest(size=size, length=len(data)):
                    out.write_bytes(data)
                    self.assertEqual(st.sealed_whole(out, size), want)

    def test_a_reused_part_must_hold_as_many_files_as_before(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        previous = pr.previous_manifest('r', self.remote('rev-parse', 'main').strip())
        previous['components']['flagged']['files'] = 2
        with patch.object(pr, 'previous_manifest', return_value=previous), \
             self.assertRaisesRegex(pr.Refused, 'another number of files'):
            self.preserve()

    def test_a_link_to_a_flagged_file_never_shows_its_name(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.put('scripts/x', 'x\n')
        (self.home / 'scripts/note.md').symlink_to('../memories/ACCESS.md')
        (self.home / 'scripts/plain').symlink_to('x')
        (self.home / 'scripts/again.md').symlink_to('note.md')
        self.assertEqual(self.preserve(), 0)
        self.assert_never_published('ACCESS.md', 'note.md', 'ghp_')
        self.assertEqual(self.manifest()['links'], [{'path': 'scripts/plain', 'target': 'x'}])
        fresh, _ = self.bring_back()
        self.assertEqual(os.readlink(fresh / 'scripts/note.md'), '../memories/ACCESS.md')
        self.assertEqual((fresh / 'scripts/again.md').read_text(), self.TOKEN)

    def test_a_link_through_a_linked_folder_never_shows_a_flagged_name(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        self.put('scripts/x', 'x\n')
        (self.home / 'scripts/folder').symlink_to('../memories')
        (self.home / 'scripts/note.md').symlink_to('folder/ACCESS.md')
        self.assertEqual(self.preserve(), 0)
        self.assert_never_published('ACCESS.md', 'note.md', 'ghp_')
        self.assertEqual(self.manifest()['links'], [{'path': 'scripts/folder', 'target': '../memories'}])
        fresh, _ = self.bring_back()
        self.assertEqual(os.readlink(fresh / 'scripts/note.md'), 'folder/ACCESS.md')
        self.assertEqual((fresh / 'scripts/note.md').read_text(), self.TOKEN)

    def test_a_link_that_leaves_the_home_to_reach_a_flagged_file_stops_before_publication(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        link = self.home / 'memories/link.md'
        for target in (self.home / 'memories/ACCESS.md', '../../' + self.home.name + '/memories/ACCESS.md'):
            with self.subTest(str(target)):
                link.unlink(missing_ok=True)
                link.symlink_to(target)
                for result in (st.capture(self.base / ('st-' + os.urandom(3).hex()), RECIPIENT, {}), st.snapshot({})):
                    self.assertFalse(result.get('complete'))
                    self.assertIn('memories/link.md', result['errors'][0])
                    self.assertNotIn('ACCESS.md', json.dumps(result['errors']))

    def test_root_refuses_a_link_that_names_a_flagged_file(self):
        self.put('memories/ACCESS.md', self.TOKEN)
        (self.home / 'memories/link.md').symlink_to('elsewhere')
        for target in ('ACCESS.md', '../memories/ACCESS.md', str(hp.HERMES_HOME / 'memories/ACCESS.md')):
            with self.subTest(target):
                self.publish_with(lambda result: result['links'][0].update(target=target))

                def both(result):            # the list has the same target and says where it leads
                    result['links'][0].update(target=target)
                    result['snapshot']['links'][0].update(target=target)
                    for row in result['snapshot']['rows']:
                        if row['path'] == 'memories/link.md':
                            row.update(target=target, resolves='memories/ACCESS.md')
                self.publish_with(both)

    def test_an_error_never_shows_a_flagged_file_name(self):
        import ce_hermes_update as upd
        name = 'memories/ghp_' + 'C' * 36 + '.md'
        answers = ({'rows': [], 'errors': [name + ': unreadable']}, {'error': "PermissionError: '" + name + "'"})
        for answer in answers:
            with self.subTest(sorted(answer)), patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
                 patch.object(upd, 'running', return_value={'state': 'inactive'}), \
                 patch.object(upd, 'as_hermes', return_value=(1, json.dumps(answer), '')), \
                 self.assertRaises(pr.Refused) as caught:
                pr.capture(self.base / ('st-' + os.urandom(3).hex()), RECIPIENT, {})
            self.assertIn('incomplete', str(caught.exception))
            self.assertNotIn('ghp_', str(caught.exception))
        out = io.StringIO()
        settings = dict(self.settings)
        with contextlib.redirect_stdout(out), patch.object(upd, 'account', return_value=(1, 1)), \
             patch.object(pr, 'preserve_state_settings', return_value=settings), \
             patch.object(pr, 'preflight', return_value={'problems': [], 'private': True, 'remote_head': None}), \
             patch.object(pr, 'inventory_as_hermes', return_value=answers[0]):
            pr.preserve_main(False)
        self.assertIn('cannot capture', out.getvalue())
        self.assertNotIn('ghp_', out.getvalue())

    def test_a_name_in_a_file_that_is_never_copied_neither_stops_the_copy_nor_shows(self):
        name = 'ghp_' + 'C' * 36
        self.put('platforms/pairing/' + name + '.json', '{}')
        text = self.said()
        self.assertNotIn(name, text)
        listed = st.snapshot({})
        self.assertGreater(listed['excluded'], 0)
        self.assertIn('Never copied: ' + str(listed['excluded']) + ' file(s)', text)
        captured = st.capture(self.base / 'st-names', RECIPIENT, {})
        self.assertNotIn(name, json.dumps([listed, captured]))
        self.assert_never_published(name)
        self.assertNotIn(name, hp.PRESERVATIONS.read_text())

    # 7: a folder nobody can read
    @unittest.skipIf(os.geteuid() == 0, 'root reads every folder')
    def test_an_unreadable_folder_stops_the_copy_unless_it_is_never_copied(self):
        self.put('kanban/deep/board.json', '{}')
        for rel, stops in (('kanban/deep', True), ('platforms/pairing', False)):
            folder = self.home / rel
            os.chmod(folder, 0)
            try:
                with self.subTest(rel):
                    listed = st.snapshot({})
                    result = st.capture(self.base / ('st-' + os.urandom(3).hex()), RECIPIENT, {})
                    want = [rel + ': unreadable folder'] if stops else []
                    self.assertEqual((listed['errors'], result['errors'], result['complete']), (want, want, not stops))
            finally:
                os.chmod(folder, 0o700)

    def test_a_real_file_or_link_with_the_name_of_the_settings_summary_is_kept(self):
        self.put('config.yaml', 'model: x\n')
        for link in (False, True):
            with self.subTest(link=link):
                path = self.home / 'config.yaml.sanitized'
                if link:
                    path.unlink()
                    path.symlink_to('config.yaml')
                else:
                    self.put('config.yaml.sanitized', 'my own notes\n')
                self.assertEqual(self.preserve(), 0)
                self.assertNotIn('readable/config.yaml.sanitized', self.tree())
                fresh, _ = self.bring_back()
                self.assertEqual((fresh / 'config.yaml.sanitized').read_text(), 'model: x\n' if link else 'my own notes\n')
                self.assertEqual((fresh / 'config.yaml.sanitized').is_symlink(), link)

    def test_a_flagged_settings_summary_is_left_out_and_its_original_stays_encrypted(self):
        self.put('config.yaml', 'model: x\n')
        with patch.object(st, 'sanitize_config', return_value=self.TOKEN):
            text = self.said()
        self.assertNotIn('readable/config.yaml.sanitized', self.tree())
        self.assertIn('config.yaml.sanitized', text)
        self.assertIn('left out', text)
        self.assertEqual(self.records()[-1]['flagged_files'], 0)
        fresh, _ = self.bring_back()
        self.assertEqual((fresh / 'config.yaml').read_text(), 'model: x\n')
        self.assert_never_published('ghp_')

    def test_the_last_check_runs_on_the_published_bytes_and_names_every_file(self):
        # A capture that misses flagged files must not get them published.
        names = ['memories/note-' + str(n) + '.md' for n in range(8)]
        for name in names:
            self.put(name, self.TOKEN)
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        with patch.object(st, 'flagged', return_value=False), \
             self.assertRaisesRegex(pr.Refused, 'credential-shaped text in 8 file') as caught:
            self.preserve()
        for name in names:
            self.assertIn(name, str(caught.exception))
        self.assertNotIn('ghp_', str(caught.exception))
        self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))

    def test_the_last_check_reads_the_finished_files(self):
        # Text that only appears while the tree is written is seen, although every earlier check passed.
        head, objects = self.remote('rev-parse', 'main').strip(), self.lfs_objects()
        real = pr.atomic

        def late(path, text, mode):
            real(path, text, mode)
            if path.name == 'manifest.json':
                (path.parent / 'readable/memories/late.md').write_text(self.TOKEN)
        with patch.object(pr, 'atomic', side_effect=late), self.assertRaises(pr.Refused) as caught:
            self.preserve()
        self.assertIn('memories/late.md', str(caught.exception))
        self.assertEqual((self.remote('rev-parse', 'main').strip(), self.lfs_objects()), (head, objects))
        self.assertEqual(pr.git('r', pr.REPO_DIR, 'status', '--porcelain').stdout, '')

    def test_the_last_check_reads_the_finished_names_and_allows_no_extra_file(self):
        head = self.remote('rev-parse', 'main').strip()
        real = pr.atomic
        for name, wanted in (('memories/ghp_' + 'C' * 36 + '.md', 'file name'), ('memories/late.md', 'not what was checked'),
                             ('manifest.json', 'not what was checked'), ('../late.txt', 'file that was not checked')):
            def late(path, text, mode, name=name):
                real(path, text, mode)
                if path.name == 'manifest.json':
                    (path.parent / 'readable' / name).write_text('harmless\n')
            with self.subTest(wanted), patch.object(pr, 'atomic', side_effect=late), \
                 self.assertRaisesRegex(pr.Refused, wanted) as caught:
                self.preserve()
            self.assertNotIn('ghp_', str(caught.exception))
            self.assertEqual(self.remote('rev-parse', 'main').strip(), head)

    def test_the_capture_and_the_last_check_use_the_same_rules(self):
        from ce_redact import sanitize
        for text in (self.EXAMPLE, self.TOKEN, 'plain words\n', 'password: hunter2\n', '\x00\xff binary'):
            data = text.encode('utf-8', 'surrogateescape')
            with self.subTest(text[:20]):
                wanted = bool(sanitize(data.decode(errors='replace'))[1])
                self.assertEqual(st.flagged(data), wanted)
                self.assertEqual(bool(pr.secret_findings({'memories/a.md': data})), wanted)


class FlaggedRestoreTests(FlaggedCase):
    """The real check and restore of a published copy; only age itself is replaced."""

    def test_stock_readable_and_moved_files_return_to_their_places(self):
        self.ship_bridge('bridge.js', self.EXAMPLE)
        self.ship('hermes', 'a/SKILL.md', 'stock\n')
        self.ship('hermes', 'b/SKILL.md', '# b\n')
        self.put('skills/b/SKILL.md', '# b\n' + self.TOKEN)
        self.put('scripts/run.sh', '#!/bin/sh\n# ' + self.TOKEN, 0o700)
        self.put(self.BRIDGE + 'old.js', self.EXAMPLE + 'v1\n')
        self.assertEqual(self.preserve(), 0)
        fresh, result = self.bring_back()
        for rel in ('SOUL.md', 'memories/MEMORY.md', 'skills/a/SKILL.md', 'skills/b/SKILL.md', 'scripts/run.sh',
                    self.BRIDGE + 'bridge.js', self.BRIDGE + 'old.js'):
            self.assertEqual((fresh / rel).read_text(), (self.home / rel).read_text(), rel)
        self.assertEqual(stat.S_IMODE((fresh / 'scripts/run.sh').stat().st_mode), 0o700)
        self.assertEqual(result['rebuild']['exact'], 2)

    def test_a_changed_execute_bit_of_a_shipped_script_comes_back(self):
        for name, shipped, kept in (('made-runnable.sh', 0o644, 0o700), ('made-plain.sh', 0o755, 0o600)):
            source = self.sources['hermes-scripts'] / name
            source.write_text('#!/bin/sh\n')
            os.chmod(source, shipped)
            self.put('scripts/' + name, '#!/bin/sh\n', kept)
        self.assertEqual(self.preserve(), 0)
        fresh, _ = self.bring_back()
        for name, kept in (('made-runnable.sh', 0o700), ('made-plain.sh', 0o600)):
            self.assertEqual(stat.S_IMODE((fresh / 'scripts' / name).stat().st_mode), kept, name)

    def test_a_script_only_made_runnable_later_is_the_owners_and_is_scanned(self):
        for name, text in (('plain.sh', '#!/bin/sh\n'), ('example.sh', self.EXAMPLE)):
            (self.sources['hermes-scripts'] / name).write_text(text)
            os.chmod(self.sources['hermes-scripts'] / name, 0o644)
            self.put('scripts/' + name, text)
        self.assertEqual(self.preserve(), 0)
        self.assertEqual({r['path'] for r in self.manifest()['reconstructible']}, {'scripts/plain.sh', 'scripts/example.sh'})
        for name in ('plain.sh', 'example.sh'):
            os.chmod(self.home / 'scripts' / name, 0o700)
        text = self.said()
        manifest = self.manifest()
        self.assertEqual((manifest['reconstructible'], manifest['stock_earlier']), ([], []))
        self.assertIn('readable/scripts/plain.sh', self.tree())
        self.assertIn('scripts/example.sh', text)
        self.assert_moved('scripts/example.sh', 'AIRTABLE_API_KEY')
        fresh, _ = self.bring_back()
        for name in ('plain.sh', 'example.sh'):
            self.assertEqual(stat.S_IMODE((fresh / 'scripts' / name).stat().st_mode), 0o700, name)

    def test_a_newer_release_supplies_its_own_bridge_and_names_no_skill_for_it(self):
        self.ship_bridge('bridge.js', 'v1\n')
        self.assertEqual(self.preserve(), 0)
        (self.sources['hermes-scripts'] / 'whatsapp-bridge/bridge.js').write_text('v2\n')
        fresh, result = self.bring_back()
        self.assertEqual((fresh / self.BRIDGE / 'bridge.js').read_text(), 'v2\n')
        self.assertEqual(result['rebuild']['newer'], [])
        self.assertEqual(result['rebuild']['newer_skills'], [])

    def test_the_way_back_takes_the_new_copy_and_says_which_files_are_rebuilt(self):
        self.ship_bridge('bridge.js', self.EXAMPLE)
        self.put('memories/ACCESS.md', self.TOKEN)
        self.assertEqual(self.preserve(), 0)
        payload = self.fetched()
        manifest = json.loads((payload / 'manifest.json').read_text())
        # The workstation script cannot run here (no Windows): what it accepts is read from its text.
        script = (pathlib.Path(__file__).resolve().parents[1] / 'machines/windows/Export-HermesRestore.ps1').read_text()
        versions = re.search(r"\['schema_version'\] -notin @\(([\d,]+)\)", script)[1].split(',')
        self.assertIn(str(manifest['schema_version']), versions)
        files = re.search(r"-cnotmatch '(\^payload/[^']+)'", script)[1]
        for component in manifest['components'].values():
            self.assertRegex(component['file'], files)
        self.assertNotIn('reconstructible', script, 'it judges no list of rebuilt files')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pr.describe('r', payload, self.remote('rev-parse', 'main').strip(), 'Copy')
        self.assertIn(self.BRIDGE + 'bridge.js', out.getvalue())

    def test_a_copy_from_before_this_change_still_restores(self):
        # Written by hand as 0.6.634 published it: scripts readable, no `flagged` part.
        self.ship('hermes', 'a/SKILL.md', 'stock\n')
        payload = self.base / 'older'
        files = {'SOUL.md': 'You are OM Hermes.\n', 'scripts/whatsapp-bridge/allowlist.js': 'export const a = 1;\n',
                 'scripts/run.sh': '#!/bin/sh\n'}
        for rel, text in files.items():
            (payload / 'readable' / rel).parent.mkdir(parents=True, exist_ok=True)
            (payload / 'readable' / rel).write_text(text)
        (self.base / 'config.yaml').write_text('model: x\n')
        plain = st.tar_bytes([('config.yaml', self.base / 'config.yaml')])
        (payload / 'payload').mkdir()
        self.seal(plain, RECIPIENT, payload / 'payload/supporting.tar.zst.age')
        rows = [dict({'path': rel, 'sha256': sha(text), 'bytes': len(text)},
                     **({'executable': True} if rel.endswith('.sh') else {})) for rel, text in sorted(files.items())]
        (payload / 'manifest.json').write_text(json.dumps({
            'schema_version': 2, 'layout': 'readable/ + payload/*.tar.zst.age (Git LFS)', 'readable': rows,
            'reconstructible': [{'path': 'skills/a/SKILL.md', 'sha256': sha('stock\n'), 'source': 'hermes'}],
            'stock_earlier': [], 'excluded': [], 'links': [], 'missing_media_files': 0,
            'components': {'supporting': {'file': 'payload/supporting.tar.zst.age', 'files': 1, 'bytes': 73,
                                          'digest': 'tar:' + hashlib.sha256(plain).hexdigest()}}}))
        self.assertIsNone(pr.manifest_problem(json.loads((payload / 'manifest.json').read_text())))
        fresh, _ = self.bring_back(payload)
        for rel, text in dict(files, **{'skills/a/SKILL.md': 'stock\n', 'config.yaml': 'model: x\n'}).items():
            self.assertEqual((fresh / rel).read_text(), text, rel)
        self.assertEqual(stat.S_IMODE((fresh / 'scripts/run.sh').stat().st_mode), 0o700)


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

    def test_a_malformed_previous_manifest_gives_no_standing_and_no_error(self):
        # R3: it fails safe: nothing is proven, so every skill file is judged afresh.
        for prev in ({'reconstructible': {}, 'components': []}, {'stock_earlier': [{'path': 'skills/a'}]},
                     {'reconstructible': [None, 'x']}):
            with self.subTest(prev), patch.object(pr, 'previous_manifest', return_value=prev):
                out = pr.capture_previous('r', None)
                self.assertIsInstance(out['components'], dict)
                self.assertEqual(out['proven'], {}, 'a malformed entry proves nothing')
        with patch.object(pr, 'previous_manifest', return_value={'stock_earlier': [{'path': 'skills/a'}]}), \
             self.assertRaises(pr.Refused):
            pr.verify_stock_earlier([{'path': 'skills/a', 'sha256': None, 'source': None}],
                                    {'skills-earlier': {'paths': ['skills/a']}}, set(),
                                    pr.capture_previous('r', None)['proven'])


class ProvenanceWiringTests(unittest.TestCase):
    def test_both_sides_name_the_same_installed_trees(self):
        # N2: ce-hermes classifies against one map and root verifies against the other.
        self.assertEqual({k: str(v) for k, v in st.SKILL_SOURCES.items()}, {k: str(v) for k, v in pr.skill_sources().items()})
        self.assertEqual(st.STOCK_EARLIER, pr.STOCK_EARLIER)
        self.assertEqual(set(st.SKILL_SOURCES), set(pr.SKILL_SOURCE_NAMES))

    def test_the_state_program_runs_isolated_from_the_hermes_account_s_python_paths(self):
        # F6: a .pth in ce-hermes's user site must not run inside capture or restore.
        import ce_hermes_update as upd
        seen = []
        with patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
             patch.object(upd, 'running', return_value={'state': 'inactive'}), \
             patch.object(upd, 'as_hermes', side_effect=lambda argv, **kw: seen.append(argv) or (
                 (0, json.dumps({'rows': [], 'excluded': 0, 'parts': {}, 'links': [], 'errors': []}), '') if argv[3] == 'snapshot'
                 else (1, '', 'x'))), \
             tempfile.TemporaryDirectory() as t, self.assertRaises(pr.Refused):
            pr.capture(pathlib.Path(t) / 's', RECIPIENT, {})
        self.assertEqual([argv[3] for argv in seen], ['snapshot', 'capture'])
        for argv in seen:
            self.assertEqual(argv[:2], ['/usr/bin/python3', '-I'])
        for path in ('kit/lib/ce_hermes.py', 'kit/lib/ce_hermes_update.py', 'kit/lib/ce_hermes_preserve.py'):
            text = (pathlib.Path(__file__).resolve().parents[1] / path).read_text()
            self.assertNotRegex(text, r"python3?'\)?, str\((?:hp\.)?INSTALLED / 'bin/ce-assist-state'")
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
        import ce_admin_store
        with tempfile.TemporaryDirectory() as d:
            store = ce_admin_store.Store(pathlib.Path(d) / 'admin', pathlib.Path(d) / 'anchor/instance')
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
        import ce_hermes_update as upd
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
                self.assertIn(['systemctl', 'disable', 'ce-hermes.service'], calls)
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
        stack, patches = self.lifecycle(chats=['ce-hermes-chat-0123456789ab.service'])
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
    """pr.apply itself, with the ce-hermes unit replaced by the same state program in-process."""

    def setUp(self):
        super().setUp()
        import ce_hermes_update as upd
        e = self.stack.enter_context
        e(patch.object(upd, 'management', return_value=contextlib.nullcontext()))
        e(patch.object(upd, 'chats', return_value=[]))
        e(patch.object(upd, 'running', return_value={'state': 'inactive'}))
        e(patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())))
        e(patch.object(upd, 'as_hermes', side_effect=self.unit))

    def unit(self, argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = st.main([str(a) for a in argv[3:]])
        return rc, out.getvalue(), ''

    def apply(self):
        return pr.apply(self.settings, {'remote_head': pr.remote_head('j3w1/private-state', 'main')})

    def change(self, text='a new turn'):
        con = sqlite3.connect(self.home / 'state.db')
        con.execute('insert into messages values(?)', (text,))
        con.commit()
        con.close()

    def head(self):
        return self.remote('rev-parse', 'main').strip()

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
            self.assertIn('ce-hermes-preserve@lab-host', keygen.call_args.args[0])
            self.assertIn('ce-hermes@lab-host-', echo.call_args.args[0])
            self.assertIn('user.email=ce-hermes@lab-host.invalid', pr.lfs_config(self.settings['state_repo']))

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


class QuietErrorTests(ApplyCase):
    """An error of the operating system can hold a file name; a credential-shaped one is never repeated."""

    NAME = 'ghp_' + 'C' * 36

    def refused(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(pr.Refused) as caught:
            self.apply()
        for text in (str(caught.exception), out.getvalue(), json.dumps(self.records())):
            self.assertNotIn('ghp_', text)
        return str(caught.exception)

    def test_a_name_in_an_operating_system_error_is_removed_before_the_text_is_cut(self):
        self.assertEqual(self.apply(), 0)
        for step in ('snapshot', 'capture'):
            for padding in (0, 350):         # with 350, a cut at 400 would leave half the name
                error = PermissionError(13, 'Permission denied', '/' + 'x' * padding + '/' + self.NAME)
                with self.subTest(step, padding=padding), patch.object(st, step, side_effect=error):
                    self.assertIn('Permission denied', self.refused())

    def test_an_answer_that_cannot_be_read_is_not_repeated(self):
        import ce_hermes_update as upd
        self.assertEqual(self.apply(), 0)
        for text, wanted in (('Traceback: ' + self.NAME[:20], 'exit status 1'),
                             (self.NAME[:20] + ' No space left on device', 'disk is full')):
            with self.subTest(wanted), patch.object(upd, 'as_hermes', return_value=(1, '', text)):
                self.assertIn(wanted, self.refused())


class InterruptedFlaggedTests(ApplyCase):
    """The names of the encrypted files are said before the upload, and the count survives an interruption."""

    def test_an_interrupted_upload_or_read_back_keeps_the_names_and_the_count(self):
        self.assertEqual(self.apply(), 0)
        for command, phase in (('push', 'push'), ('clone', 'readback')):
            with self.subTest(phase):
                (self.home / 'memories/ACCESS.md').write_text('the token is ghp_' + 'A' * 36 + ' ' + phase + '\n')
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(pr.Stopped) as caught, \
                     self.git_fails(lambda a: a[0] == command, 'No space left on device'):
                    self.apply()
                self.assertEqual(caught.exception.phase, phase)
                self.assertIn('memories/ACCESS.md', out.getvalue())
                self.assertNotIn('ghp_', out.getvalue())
                commit = pr.git('r', pr.REPO_DIR, 'rev-parse', 'HEAD').stdout.strip()
                (self.home / 'memories/ACCESS.md').unlink()
                self.assertEqual(self.apply(), 0)
                row = [r for r in self.records() if r.get('commit') == commit and r['result'] == 'published'][0]
                self.assertEqual((row['flagged_files'], row['branch']), (1, 'main'))
                self.assertEqual(row['copied_at'], pr.git('r', pr.REPO_DIR, 'log', '-1', '--format=%cI', commit).stdout.strip())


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
        self.assertEqual(self.apply(), 0)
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
        self.assertEqual(self.apply(), 0, 'once the quota allows it, the kept commit is published first')
        self.assertTrue(any(r.get('reconciled') for r in self.records()))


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
import ce_hermes_paths as hp, ce_hermes_preserve as pr, ce_hermes_state as st, ce_hermes_update as upd
env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
bare, seed, home = base / 'remote.git', base / 'seed', base / 'hermes'
subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(bare)], check=True, env=env)
subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True, env=env)
(seed / 'README.md').write_text('# ce-assist-state\n')
for args in (['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@x', 'commit', '-qm', 'init'], ['push', '-q', str(bare), 'main']):
    subprocess.run(['git', '-C', str(seed), *args], check=True, env=env, capture_output=True)
(home / 'memories').mkdir(parents=True)
(home / 'SOUL.md').write_text('You are OM Hermes.\n')
(home / 'memories/MEMORY.md').write_text('Casey prefers short answers.\n')
(home / 'sessions').mkdir()
(home / 'sessions/a.json').write_text('{}')
con = sqlite3.connect(home / 'state.db'); con.execute('create table messages(body text)'); con.commit(); con.close()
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
     patch.object(upd, 'as_hermes', side_effect=unit), contextlib.redirect_stdout(io.StringIO()):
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
                                'sh', str(small), sys.executable, str(child), lib, str(base), str(small), scenario],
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
        import ce_hermes_update as upd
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
        with self.assertRaisesRegex(pr.Refused, 'ce-hermes account does not exist'):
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
        self.commit({'README.md': '# ce-assist-state\n'}, 'Initialize the OM Hermes state repository')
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

    def test_recover_stops_at_a_preservation_a_newer_ce_wrote(self):
        # Review F5: skipping it would have restored older state in its place.
        self.preservation()
        self.commit({'manifest.json': json.dumps(dict(self.MANIFEST, schema_version=3))}, 'a newer CE')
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
        for broken in ({}, dict(self.MANIFEST, schema_version=3), dict(self.MANIFEST, components={}),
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
        import ce_hermes_state as state
        import ce_hermes_paths as hp
        import ce_hermes_update as upd
        self.assertEqual(state.classify('skills/ce-operator/SKILL.md')[0], 'excluded')
        self.assertEqual(state.classify('skills/ce-operator-notes/SKILL.md')[0], 'readable')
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
        import ce_hermes_state as state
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

if __name__ == '__main__':
    unittest.main()
