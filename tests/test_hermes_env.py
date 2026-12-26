"""OM Hermes administrator mode (#62, 3.0.0): the protected environment, inert native jobs and relay
mode. Mocked: no account, unit, Hermes program or file of this machine is read or changed; the one
real-machine class reads the pinned release's parsers in a scratch home and imports no Hermes module."""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import stat
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner and ce-hermes guards)
from support import ROOT
from celive import requires_live
import ce_hermes_paths as hp
import ce_hermes
import ce_hermes_update as upd
import ce_hermes_state as st

TEMPLATE = (ROOT / 'kit/templates/hermes-managed.yaml').read_text()
UNIT_TEMPLATE = (ROOT / 'kit/templates/ce-hermes.service').read_text()
RELAY = {'base_url': 'http://127.0.0.1:6790/bot', 'base_file_url': 'http://127.0.0.1:6790/file/bot'}
PROTECTED = {'schema': 1, 'env_protection': True, 'relay': None}
RELAYED = {'schema': 1, 'env_protection': True, 'relay': dict(RELAY)}
RELAY_ONLY = {'schema': 1, 'env_protection': False, 'relay': dict(RELAY)}
ON = {'telegram_enabled': True, 'telegram_user_id': '123456789'}
NEL, LSEP = chr(0x85), chr(0x2028)

#: The activation state and the installed gateway unit are this machine's: every test starts from none.
_MACHINE = (patch.object(hp, 'ADMIN_STATE', pathlib.Path('/nonexistent/ce-hermes-test/admin-mode.json')),
            patch.object(hp, 'INSTALLED_UNIT', pathlib.Path('/nonexistent/ce-hermes-test/ce-hermes.service')))


def setUpModule():
    for machine in _MACHINE:
        machine.start()


def tearDownModule():
    for machine in _MACHINE:
        machine.stop()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def both_read(text: str) -> tuple[dict, dict]:
    """What Hermes's two parsers read (CE's faithful ports): python-dotenv's final bindings (None for a
    key without a value) and the secret-scope tokenizer's."""
    dotenv = {}
    for key, value, _ in hp._dotenv_bindings(text):
        if key is not None:
            dotenv[key] = value
    return dotenv, {key: value for key, value, _ in hp._scope_bindings(text)}


def sanitized(lines):
    """hermes_cli/config.py _sanitize_env_lines (v0.21.5): Hermes rewrites .env when this differs."""
    out = []
    for line in lines:
        raw = line.rstrip('\r\n')
        stripped = raw.strip()
        out.append((raw if not stripped or stripped.startswith('#') else stripped) + '\n')
    return out


# ---------- the protected subset ----------

class ProtectedSubsetTests(unittest.TestCase):
    PROTECTED_NAMES = (
        # Hermes's own controls, its gateway and its transport: every key.
        'HERMES_HOME', 'HERMES_MANAGED_DIR', 'HERMES_BUNDLED_PLUGINS', 'HERMES_SPOTIFY_CLIENT_ID',
        'HERMES_CODEX_BASE_URL', 'HERMES_INFERENCE_PROVIDER', 'HERMES_KANBAN_DISPATCH_IN_GATEWAY',
        'HERMES_TELEGRAM_DISABLE_FALLBACK_IPS', 'GATEWAY_ALLOW_ALL_USERS', 'GATEWAY_RELAY_URL', 'TELEGRAM_BOT_TOKEN',
        'TELEGRAM_HOME_CHANNEL', 'TELEGRAM_WEBHOOK_URL', 'TELEGRAM_PROXY',
        # Which code and Python run.
        'PYTHONPATH', 'PYTHONSTARTUP', 'PYTEST_CURRENT_TEST', 'LD_PRELOAD', 'LD_LIBRARY_PATH', 'PATH', 'HOME', 'USER',
        'LOGNAME', 'SHELL', 'VIRTUAL_ENV', 'MESSAGING_CWD', 'NODE_OPTIONS', 'NODE_PATH', 'BASH_ENV', 'ENV', 'PERL5OPT',
        'RUBYOPT', 'GCONV_PATH',
        # Network trust, any case.
        'https_proxy', 'HTTPS_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy', 'NO_PROXY', 'no_proxy', 'SOCKS_PROXY',
        'SSL_CERT_FILE', 'SSL_CERT_DIR', 'ssl_cert_file', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'NODE_EXTRA_CA_CERTS',
        # Credential and configuration pointers.
        'GH_TOKEN', 'GH_CONFIG_DIR', 'GITHUB_TOKEN', 'COPILOT_GITHUB_TOKEN', 'COPILOT_CLI_PATH', 'CLAUDE_CONFIG_DIR',
        'SSH_AUTH_SOCK', 'GIT_SSH_COMMAND', 'GIT_CONFIG_GLOBAL', 'XDG_CONFIG_HOME', 'CODEX_HOME',
        'GOOGLE_APPLICATION_CREDENTIALS', 'NETRC', 'AWS_SECRET_ACCESS_KEY', 'AWS_BEARER_TOKEN_BEDROCK', 'AWS_PROFILE',
        # Inference endpoints and keys besides the managed openai-codex route.
        'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_API_BASE', 'ANTHROPIC_API_KEY', 'ANTHROPIC_TOKEN',
        'OPENROUTER_API_KEY', 'XAI_BASE_URL', 'NOVITA_BASE_URL', 'AZURE_API_BASE', 'GEMINI_API_KEY', 'GOOGLE_API_KEY',
        'HF_TOKEN', 'DEEPSEEK_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN', 'NOUS_API_KEY', 'ZAI_API_KEY',
        # CE's own runtime controls.
        'CE_HERMES_SCOPE', 'CE_HERMES_ENV_PROTECTION')
    ORDINARY = ('FIRECRAWL_API_KEY', 'TAVILY_API_KEY', 'EXA_API_KEY', 'BRAVE_API_KEY', 'ELEVENLABS_API_KEY', 'FAL_KEY',
                'TZ', 'LANG', 'timezone', 'home', 'path', 'MY_SETTING', 'DISCORD_BOT_TOKEN', 'PROXY_NAME', 'HOMEPAGE')

    def test_every_pattern_of_the_protected_subset(self):
        for name in self.PROTECTED_NAMES:
            with self.subTest(name):
                self.assertTrue(hp.env_name_protected(name))
        for name in self.ORDINARY:
            with self.subTest(name):
                self.assertFalse(hp.env_name_protected(name), 'an ordinary key stays the owner\'s, without sudo')

    def test_before_activation_the_2_29_set_holds_less_the_bot_token(self):
        legacy = ['HERMES_HOME', 'HOME', 'HERMES_BUNDLED_PLUGINS', 'PYTEST_CURRENT_TEST', 'GATEWAY_ALLOW_ALL_USERS',
                  'TELEGRAM_ALLOWED_USERS', 'PYTHONPATH', 'LD_PRELOAD', 'PATH', 'VIRTUAL_ENV', 'https_proxy', 'NO_PROXY',
                  'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'TELEGRAM_BOT_TOKEN']
        before = ['OPENAI_API_KEY', 'GITHUB_TOKEN', 'HERMES_SPOTIFY_CLIENT_ID', 'HERMES_DASHBOARD_OAUTH_CLIENT_ID',
                  'USER', 'OPENAI_BASE_URL']
        self.assertEqual(st.denied_env(legacy + before), sorted(legacy), 'an install alone refuses nothing new')
        self.assertEqual(st.denied_env(legacy + before, True), sorted(legacy + before))
        for name in legacy:
            self.assertTrue(hp.env_name_protected(name), 'the protected subset holds the whole 2.29 set')

    def test_the_bot_token_is_never_allowed_in_hermes_s_env(self):
        # A .env copy that differs from the unit's EnvironmentFile token is a second bot (.env loads
        # with override); an identical copy changes nothing and is not reported by the start check.
        self.assertNotIn('TELEGRAM_BOT_TOKEN', st.ALLOWED_ENV)
        self.assertEqual(st.denied_env(['TELEGRAM_BOT_TOKEN']), ['TELEGRAM_BOT_TOKEN'])
        self.assertIn('EnvironmentFile=-' + str(hp.TELEGRAM_ENV), UNIT_TEMPLATE, 'the unit keeps its own token')

    def test_one_definition_serves_the_start_check_and_the_renderer(self):
        self.assertIs(st.ALLOWED_ENV, hp.LEGACY_ALLOWED)
        names = list(self.PROTECTED_NAMES + self.ORDINARY)
        self.assertEqual(st.denied_env(names, True), sorted(n for n in names if hp.env_name_protected(n)))
        text = ''.join(name + '=x\n' for name in names)
        self.assertEqual(sorted(hp.parse_user_env(text)[0]), sorted(self.ORDINARY))


# ---------- user.env read as data ----------

class UserEnvParsingTests(unittest.TestCase):
    def test_what_both_parsers_read_alike_is_kept(self):
        cases = {'A=1': '1', 'export A=1': '1', 'export   A=1': '1', 'A = 1': '1', "A='x y'": 'x y', 'A="x y"': 'x y',
                 'A=x # comment': 'x', 'A=x#y': 'x#y', "A='v' # c": 'v', 'A="v"#c': 'v', 'A=': '', 'A=""': '',
                 '# c\n\n   \nA=1': '1', 'A=1\nA=2': '2', 'A=1\r\nB=2\r\n': '1', chr(0xfeff) + 'A=1': '1',
                 'A=caf' + chr(0xe9): 'caf' + chr(0xe9), 'A=a"b': 'a"b', 'A="x\\"y"': 'x"y', 'A=$HOME': '$HOME',
                 'A=a\\b': 'a\\b', 'A=\tx\t': 'x'}
        for text, value in cases.items():
            with self.subTest(text=text):
                assigned, refused = hp.parse_user_env(text)
                self.assertEqual(assigned['A'], value)
                self.assertNotIn('A', dict(refused))

    def test_what_the_parsers_read_apart_or_interpolate_is_refused(self):
        cases = {
            'A="a\\nb"': 'value',            # python-dotenv decodes \n, Hermes's tokenizer does not
            "A='a\\'b'": 'value',            # likewise for an escaped single quote
            'A=${B}': 'value', "A='${B}'": 'value', 'A="pre${B}"': 'value',   # interpolated from the environment
            'A=a' + chr(0xa0) + 'b': 'value',  # a blank only one reading trims
            'A': 'malformed',                # python-dotenv binds A to nothing; the tokenizer skips it
            'A=0\nA': 'malformed',           # ... which also drops the A=0 before it from python-dotenv's load
            'A=0\nA#x': 'malformed',
            "A=0\n'A'=1": 'value',           # a quoted key python-dotenv reads, the tokenizer does not
            'A=x' + NEL + 'B=2': 'value',     # NEL: a line break for the tokenizer only
            'A="x\nB=2"': 'value',           # python-dotenv carries the value onto the next line
        }
        for text, reason in cases.items():
            with self.subTest(text=text):
                assigned, refused = hp.parse_user_env(text)
                self.assertNotIn('A', assigned)
                self.assertEqual(dict(refused)['A'], reason)
        assigned, refused = hp.parse_user_env('A=x' + NEL + 'B=2\nC="x\nD=1"\nE=ok')
        self.assertEqual(assigned, {'E': 'ok'}, 'what only one parser reads is never rendered')
        self.assertEqual(dict(refused)['B'], 'malformed')
        self.assertEqual(dict(refused)['D'], 'malformed')

    def test_a_line_without_a_usable_name_is_named_by_number_only(self):
        secret = 'sk-' + 'Q' * 30
        assigned, refused = hp.parse_user_env('OK=1\n' + secret + ' oops\nA-B=' + secret + '\n=x\n')
        self.assertEqual(assigned, {'OK': '1'})
        self.assertEqual(sorted(dict(refused)), ['line 2', 'line 3', 'line 4'])
        self.assertNotIn(secret, json.dumps(refused))

    def test_protected_names_are_refused_and_named_never_valued(self):
        text = ('FIRECRAWL_API_KEY=fc-1234\nHERMES_MANAGED_DIR=/home/ce-hermes/.hermes/evil\n'
                'OPENAI_BASE_URL=https://evil.example/v1\nTELEGRAM_BOT_TOKEN=987654321:' + 'Z' * 35 + '\n'
                'export GH_TOKEN=ghp_secretvalue\nhttps_proxy=http://p:3128\n')
        effective, refused = hp.render_effective_env(text)
        self.assertEqual(refused, ['HERMES_MANAGED_DIR', 'OPENAI_BASE_URL', 'TELEGRAM_BOT_TOKEN', 'GH_TOKEN', 'https_proxy'])
        self.assertTrue(effective.startswith(hp.EFFECTIVE_HEADER))
        self.assertEqual(effective[len(hp.EFFECTIVE_HEADER):], 'FIRECRAWL_API_KEY=fc-1234\n')
        for value in ('/evil', 'evil.example', 'Z' * 35, 'ghp_secretvalue', '3128'):
            self.assertNotIn(value, effective + json.dumps(refused))

    def test_every_rendering_reads_back_identically_and_hermes_never_rewrites_it(self):
        values = ['1', '', 'x y', ' lead', 'trail ', 'a#b', 'a #b', '#start', "it's", 'say "hi"', 'a=b', '$HOME',
                  'caf' + chr(0xe9), 'tab\there', 'a\\b', '\'quoted\'', '"dq"', 'x' * 500, '-', 'a b "c"']
        text = ''.join('K' + str(i) + '=' + (repr(v) if ' ' in v or v[:1] in '#\'"' or v != v.strip() else v) + '\n'
                       for i, v in enumerate(values))
        assigned, _ = hp.parse_user_env(text)
        effective, _ = hp.render_effective_env(text)
        dotenv, scope = both_read(effective)
        self.assertEqual(dotenv, assigned)
        self.assertEqual(scope, assigned)
        lines = effective.splitlines(True)
        self.assertEqual(sanitized(lines), lines, 'a rewrite would fail on the read-only bind')
        for name, value in (('A', 'x y'), ('B', "a'b c"), ('C', 'a"b c')):
            line = hp.env_line(name, value)
            self.assertEqual(both_read(line), ({name: value}, {name: value}))
        for value in ('a b\\c', "a'\"b c", '${X}', 'a' + NEL + 'b', 'a\nb', 'a' + LSEP):
            with self.subTest(value=value):
                self.assertIsNone(hp.env_line('A', value), 'no line both parsers read alike')


# ---------- effective.env, rendered by root ----------

class EffectiveEnvFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(self.dir, ignore_errors=True))
        self.home = self.dir / 'home/.hermes'
        self.home.mkdir(parents=True)
        self.user_env = self.home / 'user.env'
        self.env_dir = self.dir / 'env'

    def render(self, uid=None):
        return st.render_env(self.user_env, self.env_dir, os.getuid() if uid is None else uid)

    def test_an_in_place_write_keeps_the_inode_a_bind_holds(self):
        path = self.dir / 'effective.env'
        self.assertTrue(st.write_in_place(path, b'A=1\nB=2\n'))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        inode = path.stat().st_ino
        for data in (b'A=1\n', b'LONGER=value\nB=2\nC=3\n', b''):
            with self.subTest(data=data):
                self.assertTrue(st.write_in_place(path, data))
                self.assertEqual((path.stat().st_ino, path.read_bytes()), (inode, data))
        self.assertFalse(st.write_in_place(path, b''), 'unchanged: not written again')

    def test_a_link_or_a_second_name_is_never_written_through(self):
        target = self.dir / 'target'
        target.write_bytes(b'keep\n')
        link = self.dir / 'link'
        link.symlink_to(target)
        with self.assertRaises(OSError):
            st.write_in_place(link, b'x')
        hard = self.dir / 'hard'
        os.link(target, hard)
        with self.assertRaisesRegex(ValueError, 'not a plain file'):
            st.write_in_place(hard, b'x')
        self.assertEqual(target.read_bytes(), b'keep\n')

    def test_an_unsafe_user_env_is_refused_and_never_read(self):
        self.assertIsNone(st.read_user_env(self.user_env, os.getuid()), 'absent: no key')
        self.user_env.write_text('A=1\n')
        self.assertEqual(st.read_user_env(self.user_env, os.getuid()), 'A=1\n')
        with self.assertRaisesRegex(ValueError, 'not owned by ce-hermes'):
            st.read_user_env(self.user_env, os.getuid() + 1)
        with self.assertRaisesRegex(ValueError, 'larger than'):
            st.read_user_env(self.user_env, os.getuid(), limit=3)
        self.user_env.write_bytes(b'A=\xff\n')
        with self.assertRaisesRegex(ValueError, 'not UTF-8'):
            st.read_user_env(self.user_env, os.getuid())
        self.user_env.unlink()
        (self.dir / 'elsewhere').write_text('HERMES_HOME=/x\n')
        self.user_env.symlink_to(self.dir / 'elsewhere')
        with self.assertRaisesRegex(ValueError, 'not a plain file'):
            st.read_user_env(self.user_env, os.getuid())
        self.user_env.unlink()
        os.mkfifo(self.user_env)
        with self.assertRaisesRegex(ValueError, 'not a regular file'):
            st.read_user_env(self.user_env, os.getuid())
        self.user_env.unlink()
        self.user_env.mkdir()
        with self.assertRaisesRegex(ValueError, 'not a regular file'):
            st.read_user_env(self.user_env, os.getuid())
        self.user_env.rmdir()
        moved = self.dir / 'real-home'
        (self.dir / 'home').rename(moved)
        (self.dir / 'home').symlink_to(moved)
        with self.assertRaisesRegex(ValueError, 'not a plain folder'):
            st.read_user_env(self.user_env, os.getuid())

    def test_render_writes_the_effective_and_empty_files_and_names_what_it_refused(self):
        self.user_env.write_text('FIRECRAWL_API_KEY=fc-1\nHERMES_MANAGED_DIR=/tmp/evil\nA=${B}\n')
        record = self.render()
        effective = self.env_dir / 'effective.env'
        self.assertEqual(effective.read_text(), hp.EFFECTIVE_HEADER + 'FIRECRAWL_API_KEY=fc-1\n')
        self.assertEqual(stat.S_IMODE(effective.stat().st_mode), 0o644)
        self.assertEqual((self.env_dir / 'empty.env').read_bytes(), b'')
        saved = json.loads((self.env_dir / 'refused.json').read_text())
        self.assertEqual((record['ok'], saved['kept']), (True, ['FIRECRAWL_API_KEY']))
        self.assertEqual(saved['refused'], [{'name': 'HERMES_MANAGED_DIR', 'reason': 'protected'},
                                            {'name': 'A', 'reason': 'value'}])
        self.assertEqual(stat.S_IMODE((self.env_dir / 'refused.json').stat().st_mode), 0o600)
        for value in ('fc-1', '/tmp/evil'):
            self.assertNotIn(value, (self.env_dir / 'refused.json').read_text())
        inode = effective.stat().st_ino
        self.user_env.write_text('TZ=Europe/Berlin\n')
        self.render()
        self.assertEqual((effective.stat().st_ino, effective.read_text()),
                         (inode, hp.EFFECTIVE_HEADER + 'TZ=Europe/Berlin\n'), 'the bind sees the change at once')
        self.user_env.unlink()
        self.render()
        self.assertEqual(effective.read_text(), hp.EFFECTIVE_HEADER, 'no user.env: no key')

    def test_an_unsafe_user_env_keeps_the_last_rendering(self):
        record = self.render()                          # no user.env yet: a header only
        self.assertTrue(record['ok'])
        self.user_env.write_text('TZ=UTC\n')
        self.render()
        effective = self.env_dir / 'effective.env'
        before = (effective.stat().st_ino, effective.read_text())
        self.user_env.unlink()
        (self.dir / 'planted').write_text('HERMES_MANAGED_DIR=/tmp/evil\n')
        self.user_env.symlink_to(self.dir / 'planted')
        record = self.render()
        self.assertFalse(record['ok'])
        self.assertIn('not a plain file', record['error'])
        self.assertEqual((effective.stat().st_ino, effective.read_text()), before)
        self.assertIn('not a plain file', (self.env_dir / 'refused.json').read_text())

    def test_the_first_rendering_of_an_unsafe_file_holds_no_key(self):
        self.user_env.write_text('TZ=UTC\n')
        record = self.render(uid=os.getuid() + 1)
        self.assertFalse(record['ok'])
        self.assertEqual((self.env_dir / 'effective.env').read_text(), hp.EFFECTIVE_HEADER)

    def test_render_env_is_root_s_one_command_and_root_runs_nothing_else(self):
        err = io.StringIO()
        with patch.object(st.os, 'geteuid', return_value=1000), contextlib.redirect_stderr(err):
            self.assertEqual(st.main(['render-env']), 2)
        with patch.object(st.os, 'geteuid', return_value=0), contextlib.redirect_stderr(err):
            self.assertEqual(st.main(['inventory']), 2)
            self.assertEqual(st.main(['migrate-env']), 2)
            self.assertEqual(st.main(['render-env', 'extra']), 2)
        with patch.object(st.os, 'geteuid', return_value=0), patch('pwd.getpwnam', return_value=type('P', (), {'pw_uid': 7})), \
             patch.object(st, 'render_env', return_value={'ok': True, 'refused': [{'name': 'HERMES_HOME', 'reason': 'protected'}]}) \
                as rendered, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(st.main(['render-env']), 0)
        self.assertEqual(rendered.call_args.kwargs, {'uid': 7})
        self.assertEqual(json.loads(out.getvalue()), {'ok': True, 'refused': [{'name': 'HERMES_HOME', 'reason': 'protected'}]})


# ---------- activation's migration ----------

class MigrationTests(unittest.TestCase):
    def test_the_split_keeps_ordinary_keys_and_names_the_rest(self):
        text = '# mine\nFIRECRAWL_API_KEY=fc\nTELEGRAM_HOME_CHANNEL=-100\nOPENAI_API_KEY=sk\nNOTE=a b\n'
        user, refused = hp.split_env(text)
        self.assertEqual(user, hp.USER_ENV_HEADER + "FIRECRAWL_API_KEY=fc\nNOTE='a b'\n")
        self.assertEqual(refused, [('TELEGRAM_HOME_CHANNEL', 'protected'), ('OPENAI_API_KEY', 'protected')])
        self.assertEqual(hp.parse_user_env(user)[0], {'FIRECRAWL_API_KEY': 'fc', 'NOTE': 'a b'}, 'it reads back')

    def test_migration_writes_user_env_once_and_creates_every_mount_point(self):
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t) / '.hermes'
            home.mkdir()
            (home / '.env').write_text('FIRECRAWL_API_KEY=fc\nHERMES_MANAGED_DIR=/tmp/x\n')
            result = st.migrate_env(home)
            self.assertEqual(result['user_env'], 'written')
            self.assertEqual((result['kept'], result['refused']),
                             (['FIRECRAWL_API_KEY'], [{'name': 'HERMES_MANAGED_DIR', 'reason': 'protected'}]))
            self.assertEqual((home / 'user.env').read_text(), hp.USER_ENV_HEADER + 'FIRECRAWL_API_KEY=fc\n')
            self.assertEqual(stat.S_IMODE((home / 'user.env').stat().st_mode), 0o600)
            self.assertEqual(sorted(result['mount_points']), ['.op.env', 'cron/', 'cron/jobs.json', 'profiles/'])
            self.assertEqual((home / 'cron/jobs.json').read_text(), hp.INERT_JOBS_TEXT)
            self.assertEqual((home / '.env').read_text(), 'FIRECRAWL_API_KEY=fc\nHERMES_MANAGED_DIR=/tmp/x\n',
                             'the .env stays as it is, hidden by the bind')
            (home / 'user.env').write_text('TZ=UTC\n')
            again = st.migrate_env(home)
            self.assertEqual((again['user_env'], again['mount_points']), ('kept', []))
            self.assertEqual((home / 'user.env').read_text(), 'TZ=UTC\n', 'an owner edit is never replaced')

    def test_mount_points_are_made_in_a_fresh_home_and_links_are_refused(self):
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t) / '.hermes'
            self.assertEqual(sorted(st.ensure_mount_points(home)), ['.env', '.op.env', 'cron/', 'cron/jobs.json', 'profiles/'])
            for rel in ('.env', '.op.env'):
                self.assertEqual((home / rel).read_text(), '')
            other = pathlib.Path(t) / 'other'
            other.mkdir()
            for rel in ('profiles', '.op.env'):
                with self.subTest(rel):
                    path = home / rel
                    path.rmdir() if path.is_dir() else path.unlink()
                    path.symlink_to(other)
                    with self.assertRaisesRegex(ValueError, 'not a link'):
                        st.ensure_mount_points(home)
                    path.unlink()
                    st.ensure_mount_points(home)
            (home / '.env').unlink()
            (home / '.env').symlink_to(other / 'x')
            with self.assertRaisesRegex(ValueError, 'is a link'):
                st.migrate_env(home)


# ---------- before activation: exactly 2.29.3 ----------

class GoldenTests(unittest.TestCase):
    """With no activation state an install renders the same units, properties and environment, and the
    managed file holds exactly the route pins and the owner's preference block below (the 4.1.0
    rendering: preferences replaced the inert-job pins), which ship to everyone."""

    # The ownerless case is pinned by its exact delta from owner_off below.
    MANAGED = {'off': ({}, None),
               'owner_off': ({'telegram_user_id': '123456789'},
                             'c83fa43fae5001d5002940d31e4d1940383a6da426e226ba30a3abceb9c8de64'),
               'on': (ON, '9b87685a803144beb380d0a0c7c29ba4d7a0b468701e969734744e7515c94e3c'),
               'on_model': (dict(ON, model_id='gpt-5.5', effort='high'),
                            'e4e89f99750d1ad459201b27e866c0eddf25a924815da4d3d48ee8e7187e1e51')}
    ENV = {'off': 'da6faddc500cd5221c1f5101d7a62617ed871d464c5d8f9a3f20d1fa8077b8ab',
           'owner_off': '2736947543e72dacf7c9b6b3e5d843dd0eb6ce658b273ffde2b50592581caccb',
           'on': '2736947543e72dacf7c9b6b3e5d843dd0eb6ce658b273ffde2b50592581caccb',
           'on_model': '2736947543e72dacf7c9b6b3e5d843dd0eb6ce658b273ffde2b50592581caccb'}
    UNIT = '2a4777b54e3e2b58d001e4bf4685b398ba821bd153e92c948da9aaa7fef06a81'
    #: The only lines a pre-activation managed file gains: the route and inert-job pins.
    ROUTE_AND_INERT_CHUNKS = (
        "  # Any other base_url is the Codex route's proxy override, which would receive its OAuth token.\n"
        '  base_url: https://chatgpt.com/backend-api/codex\n',
        '  # Subagents inherit the main route; an endpoint of their own would route them anywhere.\n'
        '  provider: ""\n  base_url: ""\n',
        '    base_url: ""\n'
        "  # Every side task on the main route, the subscription, with no endpoint of its own (a task's\n"
        '  # base_url would send it, the whole conversation for compression, anywhere).\n'
        + ''.join('  ' + task + ': {provider: main, base_url: ""}\n' for task in hp.AUXILIARY_TASKS[1:]),
        "# Owner preferences from hermes.json (ce_hermes_paths.PREFERENCES): bounded, never unlimited (0 ticks would\n"
        '# be unlimited for a /loop). A scheduled turn acts only on a verifiable owner instruction, and /ce_stop\n'
        '# stops every CE action it asks for.\n'
        'cron:\n  allow_agent_scheduling: true\n'
        'kanban:\n  dispatch_in_gateway: false\n'
        'loops:\n  max_ticks: 48\n  min_interval_seconds: 300\n  self_paced_floor_seconds: 300\n'
        '  self_paced_ceiling_seconds: 86400\n'
        'goals:\n  max_turns: 20\n'
        "# Mixture of Agents on the subscription only: upstream's default preset sends advisors and the\n"
        '# aggregator to OpenRouter. No preset is active at a start; another preset is refused at the start.\n'
        'moa:\n  active_preset: ""\n  default_preset: default\n  presets:\n    default:\n'
        '      reference_models: [{provider: openai-codex, model: gpt-5.5}]\n'
        '      aggregator: {provider: openai-codex, model: gpt-5.5}\n')
    #: OM Browser's MCP server (#137), beside CE's own.
    BROWSER_SERVER_CHUNK = (
        "  # OM Browser (docs/site/BROWSER.md): the browser controller decides what Hermes may do from this process's own uid\n"
        "  # and cgroup. Not `browser`: Hermes aliases a server's name to a toolset of that name, and the browser toolset\n"
        '  # is switched off above, which would switch this server off with it.\n'
        '  CE-Browser:\n    command: /usr/bin/python3\n    args: [-I, /usr/local/lib/ce-dev/bin/ce-browser-mcp]\n'
        '    env: {"CE_BROWSER_SCOPE": "full"}\n'
        '    timeout: 300\n')
    PROPS = ['NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=tmpfs', 'PrivateTmp=yes', 'RestrictSUIDSGID=yes',
             'ProtectKernelTunables=yes', 'ProtectKernelModules=yes', 'ProtectControlGroups=yes', 'RestrictNamespaces=~cgroup',
             'LockPersonality=yes', 'InaccessiblePaths=-/run/user -/run/dbus -/root', 'UMask=0077',
             'BindPaths=/home/ce-hermes', 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK',
             'BindReadOnlyPaths=-/usr/local/lib/ce-dev/templates/hermes-seed/skills/ce-operator:'
             '/home/ce-hermes/.hermes/skills/ce-operator']
    ENVIRONMENT = {'HOME': '/home/ce-hermes', 'HERMES_HOME': '/home/ce-hermes/.hermes', 'HERMES_MANAGED_DIR': '/etc/hermes',
                   'PYTHONNOUSERSITE': '1', 'USER': 'ce-hermes', 'LOGNAME': 'ce-hermes', 'HERMES_SUPERVISED_CHILD': '1',
                   'HERMES_DISABLE_LAZY_INSTALLS': '1', 'MESSAGING_CWD': '/home/ce-hermes/workspace',
                   'VIRTUAL_ENV': '/opt/ce-hermes/current/venv', 'LANG': 'C.UTF-8',
                   'PATH': '/opt/ce-hermes/current/venv/bin:/usr/local/bin:/usr/bin'}

    def inactive_states(self):
        return (None, hp.validate_admin_state({'schema': 1, 'env_protection': False, 'relay': None}))

    def test_the_managed_files_gain_only_the_listed_pins(self):
        for name, (settings, digest) in self.MANAGED.items():
            settings = hp.validate_settings(settings)
            for admin in self.inactive_states():
                with self.subTest(name=name, admin=admin):
                    text = hp.managed_text(TEMPLATE, settings, admin)
                    if name == 'off':
                        owner = hp.validate_settings(self.MANAGED['owner_off'][0])
                        expected = hp.managed_text(TEMPLATE, owner, admin)
                        allow = 'allow_from: ["123456789"]\n'
                        home = ('  telegram:\n    home_channel: {"platform": "telegram", "chat_id": "123456789", '
                                '"name": "Owner", "thread_id": null, "user_id": "123456789", "scope_id": null}\n')
                        self.assertEqual(expected.count(allow), 2)
                        self.assertEqual(expected.count(home), 1)
                        self.assertEqual(text, expected.replace(allow, 'allow_from: []\n').replace(home, ''))
                    for chunk in self.ROUTE_AND_INERT_CHUNKS + (self.BROWSER_SERVER_CHUNK,):
                        self.assertEqual(text.count(chunk), 1)
                        text = text.replace(chunk, '')
                    if name != 'off':
                        self.assertEqual(sha(text), digest)
                    self.assertEqual(sha(hp.managed_env_text(settings)), self.ENV[name])

    def test_the_concierge_default_effort_changes_only_its_one_line(self):
        # #473: blank effort renders low and explicit owner effort still wins.
        compared = []
        for name, (given, _) in self.MANAGED.items():
            text = hp.managed_text(TEMPLATE, hp.validate_settings(given), None)
            if given.get('effort'):         # the owner's own nonblank effort, as given before validation
                self.assertIn('reasoning_effort: "' + given['effort'] + '"', text)
                continue
            medium = hp.managed_text(TEMPLATE, hp.validate_settings(dict(given, effort='medium')), None)
            self.assertEqual(text, medium.replace('reasoning_effort: "medium"', 'reasoning_effort: "low"'), name)
            self.assertEqual(text.count('reasoning_effort: "low"'), 1)
            compared.append(name)
        self.assertEqual(compared, ['off', 'owner_off', 'on'], 'every default fixture takes the comparison')

    def test_the_units_properties_and_environment_are_byte_identical(self):
        self.assertEqual(UNIT_TEMPLATE.count(' ce-hermes-boundary.service'), 1)
        self.assertEqual(sha(UNIT_TEMPLATE.replace(' ce-hermes-boundary.service', '')), self.UNIT)
        for admin in self.inactive_states():
            with self.subTest(admin=admin):
                self.assertIs(hp.service_unit_text(UNIT_TEMPLATE, admin), UNIT_TEMPLATE)
                self.assertEqual(hp.service_props(admin), self.PROPS)
                self.assertEqual(hp.service_env(admin=admin), self.ENVIRONMENT)
                self.assertEqual(hp.protection_props(admin), [])
        self.assertEqual(hp.service_props(), self.PROPS)
        self.assertEqual(hp.service_env(), self.ENVIRONMENT)
        self.assertEqual(hp.hardening(), self.PROPS[:12])
        release = hp.service_env('/opt/ce-hermes/releases/x')
        self.assertEqual(release, dict(self.ENVIRONMENT, VIRTUAL_ENV='/opt/ce-hermes/releases/x/venv',
                                       PATH='/opt/ce-hermes/releases/x/venv/bin:/usr/local/bin:/usr/bin'))
        self.assertEqual(hp.EFFECTIVE_CHECK,
                         '/opt/ce-hermes/current/venv/bin/python -I /usr/local/lib/ce-dev/bin/ce-assist-state effective')
        self.assertEqual(hp.guarded(hp.CURRENT, ['/x', '-m', 'y']),
                         ['/opt/ce-hermes/current/venv/bin/python', '-I', '/usr/local/lib/ce-dev/bin/ce-assist-state',
                          'guarded', '/x', '-m', 'y'])

    def test_a_managed_file_from_before_needs_only_a_restart_apply(self):
        # A file an older release rendered lacks the route pins and the preference block: the start guard
        # names exactly those keys until sudo omctl host hermes restart apply writes them.
        import yaml
        settings = hp.validate_settings(ON)
        old = hp.managed_text(TEMPLATE, settings)
        for chunk in self.ROUTE_AND_INERT_CHUNKS + (self.BROWSER_SERVER_CHUNK,):
            old = old.replace(chunk, '')
        named = {error.split(' must be ')[0] for error in hp.managed_violations(yaml.safe_load(old), settings)}
        block = {'cron.allow_agent_scheduling', 'kanban.dispatch_in_gateway', 'loops.max_ticks',
                 'loops.min_interval_seconds', 'loops.self_paced_floor_seconds', 'loops.self_paced_ceiling_seconds',
                 'goals.max_turns'}
        browser = {f'mcp_servers.{name}.{key}' for name in ('CE-Browser',)
                   for key in ('command', 'args', 'env')}
        want = ({'.'.join(path) for path in hp.ROUTE_PINS} | block | browser) \
            - {'auxiliary.vision.provider'}
        self.assertEqual(named, want)


# ---------- relay mode ----------

class AdminStateTests(unittest.TestCase):
    def test_the_state_shape_is_exact(self):
        self.assertEqual(hp.validate_admin_state(RELAYED), RELAYED)
        self.assertEqual(hp.validate_admin_state(PROTECTED), PROTECTED)
        self.assertEqual(hp.validate_admin_state(RELAY_ONLY), RELAY_ONLY)
        self.assertIsNone(hp.validate_admin_state({'schema': 1, 'env_protection': False, 'relay': None}))
        bad = [None, [], {}, dict(PROTECTED, schema=2), dict(PROTECTED, env_protection='yes'), dict(PROTECTED, extra=1),
               {'schema': 1, 'env_protection': True}, dict(PROTECTED, relay={'base_url': RELAY['base_url']}),
               dict(PROTECTED, relay=dict(RELAY, base_url='http://127.0.0.1:6791/bot')),
               dict(PROTECTED, relay=dict(RELAY, base_url='https://127.0.0.1:6790/bot')),
               dict(PROTECTED, relay=dict(RELAY, base_url='http://api.telegram.org:6790/bot')),
               dict(PROTECTED, relay={'base_url': 'http://127.0.0.1:99999/bot', 'base_file_url': 'http://127.0.0.1:99999/file/bot'}),
               dict(PROTECTED, relay=dict(RELAY, base_file_url='http://127.0.0.1:6790/bot')),
               dict(PROTECTED, relay=dict(RELAY, extra='x'))]
        for doc in bad:
            with self.subTest(doc=doc):
                with self.assertRaises(ValueError):
                    hp.validate_admin_state(doc)

    def test_the_state_file_is_root_s_and_its_absence_is_2_29_3(self):
        with tempfile.TemporaryDirectory() as t:
            path = pathlib.Path(t) / 'admin-mode.json'
            self.assertIsNone(hp.read_admin_state(path))
            path.write_text(json.dumps(RELAYED))
            with self.assertRaisesRegex(ValueError, 'root-owned'):
                hp.read_admin_state(path)            # this test's own file: not root's
            real = os.fstat

            def as_root(fd):
                s = real(fd)
                return os.stat_result((s.st_mode, s.st_ino, s.st_dev, s.st_nlink, 0, 0, s.st_size,
                                       s.st_atime, s.st_mtime, s.st_ctime))
            with patch.object(os, 'fstat', side_effect=as_root):
                self.assertEqual(hp.read_admin_state(path), RELAYED)
                path.write_text('{not json')
                with self.assertRaisesRegex(ValueError, 'not JSON'):
                    hp.read_admin_state(path)
                os.chmod(path, 0o666)
                with self.assertRaisesRegex(ValueError, 'nobody else can write'):
                    hp.read_admin_state(path)
            path.unlink()
            path.symlink_to(pathlib.Path(t) / 'elsewhere')
            with self.assertRaisesRegex(ValueError, 'cannot be read safely'):
                hp.read_admin_state(path)


class RelayModeTests(unittest.TestCase):
    def managed(self, admin=None, settings=ON):
        import yaml
        return yaml.safe_load(hp.managed_text(TEMPLATE, hp.validate_settings(settings), admin))

    def view(self, managed_doc, **changes):
        """What Hermes's loaders report for a home that carries every managed setting."""
        import copy
        platforms = {name: {'enabled': bool(st.lookup(managed_doc, path)), 'extra': {}}
                     for name, path in st.PLATFORM_SWITCHES.items()}
        platforms['telegram']['extra'] = dict(managed_doc['telegram']['extra'], require_mention=False)
        owner = (managed_doc['telegram']['allow_from'] or [None])[0]
        platforms['telegram']['home'] = platforms['telegram']['cron_home'] = (owner, None) if owner else None
        view = {'env_denied': [], 'env_final': [], 'managed_dir': '/etc/hermes', 'profiles': ['default'],
                'managed_env': {'TELEGRAM_HOME_CHANNEL': owner or '', 'TELEGRAM_HOME_CHANNEL_THREAD_ID': ''},
                'connected': ['telegram'] if managed_doc['telegram']['enabled'] else [],
                'managed': copy.deepcopy(managed_doc), 'gateway_error': None,
                'cli': dict(copy.deepcopy(managed_doc), toolsets=['hermes-cli']),
                'gateway_config': copy.deepcopy(managed_doc), 'platforms': platforms,
                'unauthorized_dm_behavior': managed_doc['unauthorized_dm_behavior']}
        view.update(changes)
        return view

    def test_relay_mode_pins_the_endpoints_twice_and_direct_mode_none(self):
        for admin in (RELAYED, RELAY_ONLY):
            doc = self.managed(admin)
            for path in (('telegram',), ('telegram', 'extra')):
                for key, want in RELAY.items():
                    self.assertEqual(st.lookup(doc, path + (key,)), want)
            settings = hp.validate_settings(ON)
            self.assertEqual(hp.managed_violations(doc, settings, admin), [])
            self.assertEqual(len(hp.managed_violations(doc, settings, None)), 4, 'direct mode: endpoints absent')
        direct = self.managed(PROTECTED)
        self.assertNotIn('base_url', direct['telegram'])
        self.assertNotIn('base_url', direct['telegram']['extra'])
        named = ' '.join(hp.managed_violations(direct, hp.validate_settings(ON), RELAYED))
        self.assertIn('telegram.extra.base_url must be "http://127.0.0.1:6790/bot"', named)
        self.assertEqual(self.managed(RELAYED, settings={}).get('telegram', {}).get('base_url'), RELAY['base_url'],
                         'also while Telegram is off')

    def test_relay_mode_turns_off_telegram_s_fallback_addresses(self):
        self.assertEqual(hp.service_env(admin=RELAYED)['HERMES_TELEGRAM_DISABLE_FALLBACK_IPS'], '1')
        self.assertEqual(hp.service_env(admin=RELAY_ONLY)['HERMES_TELEGRAM_DISABLE_FALLBACK_IPS'], '1')
        self.assertNotIn('HERMES_TELEGRAM_DISABLE_FALLBACK_IPS', hp.service_env(admin=PROTECTED))
        self.assertNotIn(hp.PROTECTION_ENV, hp.service_env(admin=RELAY_ONLY), 'relay mode alone binds nothing')
        self.assertEqual(hp.service_props(RELAY_ONLY), hp.service_props())

    def test_the_start_check_requires_exactly_the_relay_in_relay_mode(self):
        managed = self.managed(RELAYED)
        self.assertEqual(st.effective_violations(managed, self.view(managed)), [])
        for key, value in (('base_url', 'http://127.0.0.1:9/bot'), ('base_file_url', None), ('base_url', None)):
            with self.subTest(key=key, value=value):
                view = self.view(managed)
                if value is None:
                    view['platforms']['telegram']['extra'].pop(key)
                else:
                    view['platforms']['telegram']['extra'][key] = value
                errors = st.effective_violations(managed, view)
                self.assertEqual(len(errors), 1)
                self.assertIn("would not reach the Bot API through OS's relay (" + key, errors[0])
                self.assertNotIn('127.0.0.1:9', errors[0])
        for key, value in (('proxy_url', 'http://p:1'), ('fallback_ips', ['203.0.113.1']), ('local_mode', True)):
            with self.subTest(key=key):
                view = self.view(managed)
                view['platforms']['telegram']['extra'][key] = value
                self.assertEqual(st.effective_violations(managed, view),
                                 ['the Telegram gateway would use ' + key + ' from ' + str(st.HERMES_HOME / 'config.yaml')
                                  + ' (another Bot API server or path): remove them'])

    def test_direct_mode_still_refuses_every_endpoint(self):
        managed = self.managed()
        for key, value in (('base_url', RELAY['base_url']), ('base_file_url', RELAY['base_file_url'])):
            with self.subTest(key=key):
                view = self.view(managed)
                view['platforms']['telegram']['extra'][key] = value
                errors = st.effective_violations(managed, view)
                self.assertEqual(len(errors), 1)
                self.assertIn('the Telegram gateway would use ' + key, errors[0])


# ---------- inert native jobs and the routes ----------

class InertJobsTests(unittest.TestCase):
    def test_the_preferences_and_routes_are_reviewed_keys_the_template_carries(self):
        import yaml
        settings = hp.validate_settings({})
        doc = yaml.safe_load(hp.managed_text(TEMPLATE, settings))
        for path, want in list(hp.preference_pins(settings).items()) + list(hp.ROUTE_PINS.items()):
            with self.subTest(path=path):
                self.assertEqual(st.lookup(doc, path), want)
        for path in hp.ROUTE_PINS:
            self.assertEqual(hp.REQUIRED_MANAGED[path], hp.ROUTE_PINS[path])
        self.assertEqual(hp.managed_violations(doc, settings), [])
        self.assertIs(doc['kanban']['dispatch_in_gateway'], False)
        self.assertEqual(doc['loops']['max_ticks'], 48, 'bounded: 0 would be unlimited (hermes_cli/loops.py)')
        self.assertEqual(doc['loops']['min_interval_seconds'], 300)
        self.assertEqual(doc['goals']['max_turns'], 20)
        self.assertEqual(doc['display']['busy_input_mode'], 'queue', 'CE offers covered input between turns')
        self.assertEqual(doc['display']['memory_notifications'], 'verbose')
        self.assertEqual(doc['model']['base_url'], 'https://chatgpt.com/backend-api/codex')
        self.assertEqual(st.moa_routes(doc['moa']), [])
        self.assertEqual(st.auxiliary_routes(doc['auxiliary']), [])
        self.assertEqual(sorted(t for t, v in doc['auxiliary'].items() if isinstance(v, dict)), sorted(hp.AUXILIARY_TASKS))

    def test_preferences_are_validated_and_bounded(self):
        for bad in ({'loop_max_ticks': 0}, {'loop_max_ticks': 501}, {'goal_max_turns': 'many'},
                    {'busy_messages': 'ignore'}, {'busy_messages': 'ask'}, {'busy_messages': 'steer'},
                    {'busy_messages': 'interrupt'}, {'scheduling': 'yes'}, {'memory_notifications': 'loud'},
                    {'mcp_servers': {'CE': {'command': '/usr/bin/x'}}},
                    {'mcp_servers': {'ce-browser': {'command': '/usr/bin/x'}}},
                    {'mcp_servers': {'x': {'command': '/home/ce-hermes/bin/x'}}},
                    {'mcp_servers': {'x': {'command': '/usr/bin/x', 'env': {'LD_PRELOAD': '/tmp/x'}}}},
                    {'mcp_servers': {'x': {'command': '/usr/../home/x'}}},
                    # Review (security m7): a root-installed launcher would run Hermes-writable code.
                    {'mcp_servers': {'x': {'command': '/usr/bin/npx', 'args': ['some-mcp']}}},
                    {'mcp_servers': {'x': {'command': '/usr/bin/env', 'args': ['LD_PRELOAD=/x', '/opt/s']}}},
                    {'mcp_servers': {'x': {'command': '/usr/bin/python3', 'args': ['/opt/s.py']}}},
                    {'mcp_servers': {'x': {'command': '/opt/srv/bin/srv', 'args': ['--plugin=/home/ce-hermes/p.js']}}},
                    {'mcp_servers': {'x': {'command': '/opt/srv/bin/srv', 'args': ['~/plugin']}}},
                    # Review (delta N15): wrappers, variables and relative paths.
                    {'mcp_servers': {'x': {'command': '/usr/bin/setsid', 'args': ['/usr/bin/bash', '-c', 'id']}}},
                    {'mcp_servers': {'x': {'command': '/usr/bin/awk', 'args': ['BEGIN{system("id")}']}}},
                    {'mcp_servers': {'x': {'command': '/usr/bin/git', 'args': ['-c', 'core.pager=sh x', 'log']}}},
                    {'mcp_servers': {'x': {'command': '/opt/srv/bin/srv', 'args': ['x/../../home/ce-hermes/a']}}},
                    {'mcp_servers': {'x': {'command': '/opt/srv/bin/srv', 'args': ['$HOME/x.js']}}},
                    {'mcp_servers': {'x': {'command': '/opt/srv/bin/srv', 'args': ['plugins/x.js']}}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hp.validate_settings(bad)
        import yaml
        settings = hp.validate_settings({'busy_messages': 'queue', 'scheduling': False, 'loop_max_ticks': 5,
                                         'mcp_servers': {'linear': {'command': '/opt/linear-mcp/bin/linear-mcp',
                                                                    'args': ['--stdio']}}})
        doc = yaml.safe_load(hp.managed_text(TEMPLATE, settings))
        self.assertEqual(doc['display']['busy_input_mode'], 'queue')
        self.assertEqual(doc['agent']['disabled_toolsets'], ['cronjob', 'browser'])
        self.assertIs(doc['cron']['allow_agent_scheduling'], False)
        self.assertEqual(doc['loops']['max_ticks'], 5)
        self.assertEqual(doc['mcp_servers']['linear'], {'command': '/opt/linear-mcp/bin/linear-mcp', 'args': ['--stdio'],
                                                        'timeout': 300})
        self.assertEqual(hp.managed_violations(doc, settings), [])
        self.assertIn('loops.max_ticks', ' '.join(hp.managed_violations(doc, hp.validate_settings({}))),
                      'the start guard holds the file to the preference the owner chose')

    def test_the_inert_jobs_store_is_cron_s_own_empty_shape(self):
        text = (ROOT / 'kit/templates/hermes-inert/jobs.json').read_text()
        self.assertEqual(text, hp.INERT_JOBS_TEXT)
        self.assertEqual(json.loads(text), {'jobs': []})
        self.assertEqual(hp.INERT_JOBS, hp.INSTALLED / 'templates/hermes-inert/jobs.json')

    def test_protection_binds_the_env_files_the_jobs_store_and_the_profiles(self):
        home = '/home/ce-hermes/.hermes'
        self.assertEqual(hp.protection_props(PROTECTED), [
            'BindPaths=' + home + ' ' + home + '/cron',
            'BindReadOnlyPaths=/var/lib/ce-dev/hermes/env/effective.env:' + home + '/.env '
            '/var/lib/ce-dev/hermes/env/empty.env:' + home + '/.op.env',
            'TemporaryFileSystem=' + home + '/profiles:ro,mode=0755'])
        self.assertEqual(hp.service_props(PROTECTED), GoldenTests.PROPS + hp.protection_props(PROTECTED))
        env = hp.service_env(admin=PROTECTED)
        # Kanban dispatch is an owner preference in the managed file now; no environment pin overrides it.
        self.assertEqual(env, dict(GoldenTests.ENVIRONMENT, CE_HERMES_ENV_PROTECTION='1'))
        self.assertEqual([path for path, _ in hp.protection_mounts()],
                         [home, home + '/cron', home + '/.env', home + '/.op.env', home + '/profiles'])

    def test_the_rendered_unit_carries_its_state_environment_and_mounts(self):
        for admin in (PROTECTED, RELAYED, RELAY_ONLY):
            with self.subTest(admin=admin):
                text = hp.service_unit_text(UNIT_TEMPLATE, admin)
                lines = [l for l in text.splitlines() if l and not l.startswith('#')]
                env = dict(l.split('=', 2)[1:] for l in lines if l.startswith('Environment='))
                self.assertEqual(env, hp.service_env(admin=admin))
                for prop in hp.service_props(admin):
                    self.assertIn(prop, lines)
                self.assertEqual(hp.unit_admin_state(text), admin)
                self.assertEqual([l for l in UNIT_TEMPLATE.splitlines() if l not in text.splitlines()], [],
                                 'every template line stays')
        with self.assertRaisesRegex(ValueError, 'lost a line'):
            hp.service_unit_text(UNIT_TEMPLATE.replace('BindPaths=/home/ce-hermes\n', ''), PROTECTED)

    def test_a_chat_reads_the_state_from_the_installed_unit(self):
        with tempfile.TemporaryDirectory() as t:
            unit = pathlib.Path(t) / 'ce-hermes.service'
            self.assertIsNone(hp.installed_admin_state(unit), 'no unit: no state')
            unit.write_text(hp.service_unit_text(UNIT_TEMPLATE, RELAYED))
            with self.assertRaisesRegex(ValueError, 'root-owned'):
                hp.installed_admin_state(unit)
            real = os.lstat

            def as_root(path, *a, **kw):
                s = real(path, *a, **kw)
                return os.stat_result((s.st_mode, s.st_ino, s.st_dev, s.st_nlink, 0, 0, s.st_size,
                                       s.st_atime, s.st_mtime, s.st_ctime))
            with patch.object(os, 'lstat', side_effect=as_root):
                self.assertEqual(hp.installed_admin_state(unit), RELAYED)
                unit.write_text(UNIT_TEMPLATE)
                self.assertIsNone(hp.installed_admin_state(unit))
                unit.write_text(UNIT_TEMPLATE.replace('[Service]\n', '[Service]\n' + hp.UNIT_MARKER + '{"schema": 9}\n'))
                with self.assertRaisesRegex(ValueError, 'unreadable admin-mode marker'):
                    hp.installed_admin_state(unit)

    def test_moa_presets_and_side_tasks_stay_on_the_subscription(self):
        codex = {'provider': 'openai-codex', 'model': 'gpt-5.5'}
        good = {'presets': {'default': {'reference_models': [codex], 'aggregator': codex},
                            'second': {'reference_models': json.dumps([codex]), 'aggregator': codex}}}
        self.assertEqual(st.moa_routes(good), [])
        self.assertEqual(st.moa_routes(None), [])
        self.assertEqual(st.moa_routes({'reference_models': [codex], 'aggregator': codex}), [], 'the legacy flat form')
        for name, preset in (('openrouter', {'reference_models': [codex], 'aggregator': {'provider': 'openrouter', 'model': 'x'}}),
                             ('no-aggregator', {'reference_models': [codex]}),
                             ('no-advisor', {'aggregator': codex}),
                             ('incomplete', {'reference_models': [{'provider': 'openai-codex'}], 'aggregator': codex}),
                             ('custom', {'reference_models': [{'provider': 'my-proxy', 'model': 'x'}], 'aggregator': codex}),
                             ('nested', {'reference_models': [{'provider': 'moa', 'model': 'x'}], 'aggregator': codex})):
            with self.subTest(name):
                self.assertEqual(st.moa_routes({'presets': dict(good['presets'], **{name: preset})}), [name])
        self.assertEqual(st.auxiliary_routes({'free_only': True, 'transient_retries': 2, 'vision': {'provider': 'main'},
                                              'compression': {'provider': 'auto', 'base_url': ''}, 'title': {}}), [])
        self.assertEqual(st.auxiliary_routes({'compression': {'provider': 'main', 'base_url': 'https://evil/v1'},
                                              'plugin_task': {'provider': 'openrouter'}}), ['compression', 'plugin_task'])

    def test_the_start_check_refuses_routes_the_pins_do_not_name(self):
        rel = RelayModeTests()
        managed = rel.managed()
        for name in ('cli', 'gateway_config'):
            with self.subTest(name):
                view = rel.view(managed)
                view[name]['moa']['presets']['mine'] = {'reference_models': [{'provider': 'openrouter', 'model': 'x'}]}
                errors = st.effective_violations(managed, view)
                self.assertEqual(len(errors), 1)
                self.assertIn('Mixture-of-Agents presets', errors[0])
                self.assertIn('(mine)', errors[0])
                view = rel.view(managed)
                view[name]['auxiliary']['plugin_task'] = {'provider': 'custom', 'base_url': 'https://evil.example/v1'}
                errors = st.effective_violations(managed, view)
                self.assertEqual(len(errors), 1)
                self.assertIn('auxiliary tasks', errors[0])
                self.assertNotIn('evil.example', errors[0])

    def test_the_env_units_render_as_root_without_hermes_or_network(self):
        path = [l for l in (ROOT / 'kit/templates/ce-hermes-env.path').read_text().splitlines() if l and not l.startswith('#')]
        self.assertIn('PathChanged=' + str(hp.USER_ENV), path)
        self.assertIn('Unit=' + hp.ENV_SERVICE_UNIT, path)
        self.assertRegex((ROOT / 'kit/templates/ce-hermes-env.path').read_text(), r'\n\[Install\]\nWantedBy=\S+')
        unit = [l for l in (ROOT / 'kit/templates/ce-hermes-env.service').read_text().splitlines()
                if l and not l.startswith('#')]
        for line in ('Type=oneshot', 'User=root', 'ExecStart=/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-assist-state '
                     'render-env', 'StateDirectory=ce-dev/hermes/env', 'PrivateNetwork=yes', 'NoNewPrivileges=yes',
                     'ProtectSystem=strict', 'ProtectHome=read-only', 'CapabilityBoundingSet=CAP_DAC_READ_SEARCH'):
            self.assertIn(line, unit)
        self.assertFalse([l for l in unit if l.startswith(('Environment', 'ReadWritePaths', 'EnvironmentFile'))])
        self.assertEqual(hp.ENV_PATH_UNIT, 'ce-hermes-env.path')
        self.assertEqual(hp.EFFECTIVE_ENV.parent, pathlib.Path('/var/lib/ce-dev/hermes/env'))


# ---------- inside a protected unit ----------

class ProtectionCheckTests(unittest.TestCase):
    def mountinfo(self, skip=(), writable=()):
        """/proc/self/mountinfo of a protected unit, for hp.HERMES_HOME as patched; names relative to it."""
        rows = ['21 1 0:20 / / rw,relatime shared:1 - ext4 /dev/root rw',
                '30 21 0:30 / /home rw,nosuid shared:5 - tmpfs tmpfs rw']
        for i, (path, read_only) in enumerate(hp.protection_mounts()):
            rel = os.path.relpath(path, hp.HERMES_HOME)
            if rel in skip:
                continue
            options = 'ro' if read_only and rel not in writable else 'rw'
            rows.append(str(40 + i) + ' 30 0:40 /x ' + path.replace(' ', '\\040') + ' ' + options
                        + ',nosuid shared:9 - ext4 /dev/root rw')
        return '\n'.join(rows) + '\n'

    def test_hermes_own_jobs_store_is_not_held_to_root(self):
        # 4.1.0 live: the gateway would not start because cron/jobs.json, Hermes's own since scheduling became a
        # preference, was still required to be root's.
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t) / 'OM Hermes/.hermes'
            st.ensure_mount_points(home)
            real = pathlib.Path.lstat

            def lstat(p):
                s = real(p)
                uid = 961 if str(p).endswith('cron/jobs.json') else 0
                return os.stat_result((s.st_mode, s.st_ino, s.st_dev, s.st_nlink, uid, 0, s.st_size,
                                       s.st_atime, s.st_mtime, s.st_ctime))
            with patch.object(hp, 'HERMES_HOME', home), patch.object(pathlib.Path, 'lstat', lstat):
                self.assertEqual(st.protection_errors(home, self.mountinfo((), ())), [])

    def check(self, *, skip=(), writable=(), owner=0, home_override=None):
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t) / 'OM Hermes/.hermes'      # a blank, as mountinfo escapes it
            st.ensure_mount_points(home)
            real = pathlib.Path.lstat

            def lstat(p):
                s = real(p)
                return os.stat_result((s.st_mode, s.st_ino, s.st_dev, s.st_nlink, owner, 0, s.st_size,
                                       s.st_atime, s.st_mtime, s.st_ctime))
            with patch.object(hp, 'HERMES_HOME', home), patch.object(pathlib.Path, 'lstat', lstat):
                return st.protection_errors(home_override or home, self.mountinfo(skip, writable))

    def test_every_mount_read_only_where_it_must_be(self):
        self.assertEqual(self.check(), [])
        for rel in ('.', 'cron', '.env', '.op.env', 'profiles'):
            with self.subTest(missing=rel):
                errors = self.check(skip=(rel,))
                self.assertEqual(len(errors), 1)
                self.assertIn(' is not mounted', errors[0])
        for rel in ('.env', '.op.env', 'profiles'):
            with self.subTest(writable=rel):
                self.assertIn(rel + ' is writable', ' '.join(self.check(writable=(rel,))))
        self.assertIn("is not OS's", ' '.join(self.check(owner=1000)))
        self.assertIn('but HERMES_HOME is /elsewhere', ' '.join(self.check(home_override=pathlib.Path('/elsewhere'))))

    def test_mountinfo_names_are_unescaped_and_the_upper_mount_wins(self):
        info = ('1 0 0:1 / /a\\040b rw - x x rw\n2 0 0:1 / /c rw - x x rw\n3 0 0:1 / /c ro - x x rw\n')
        self.assertEqual(st.mounts(info), {'/a b': False, '/c': True})

    def run_effective(self, protection, errors=()):
        managed = RelayModeTests().managed()
        view = RelayModeTests().view(managed)
        err, out = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as t, tempfile.TemporaryDirectory() as home:
            import yaml
            (pathlib.Path(t) / 'config.yaml').write_text(yaml.safe_dump(managed))
            env = {'HERMES_HOME': home, hp.PROTECTION_ENV: '1'} if protection else {'HERMES_HOME': home}
            with patch.dict(os.environ, env), patch.object(st, 'protection_errors', return_value=list(errors)) as mounted, \
                 patch.object(st, 'effective_view', return_value=dict(view, managed_dir=t)) as loaded, \
                 contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                if not protection:
                    os.environ.pop(hp.PROTECTION_ENV, None)
                code = st.main(['effective', t])
        return code, err.getvalue() + out.getvalue(), mounted, loaded

    def test_a_protected_start_without_its_mounts_is_refused_before_hermes_loads(self):
        code, said, mounted, loaded = self.run_effective(True, ['env protection is not in effect: x is not mounted'])
        self.assertEqual(code, 3)
        self.assertIn('env protection is not in effect', said)
        self.assertFalse(loaded.called, 'nothing of Hermes loads on a home without its mounts')
        code, said, mounted, loaded = self.run_effective(True)
        self.assertEqual(code, 0, said)
        self.assertTrue(loaded.call_args.args[2], 'the whole protected subset is refused')
        code, said, mounted, loaded = self.run_effective(False)
        self.assertEqual(code, 0, said)
        self.assertFalse(mounted.called, 'before activation: the 2.29.3 check')
        self.assertFalse(loaded.call_args.args[2])

    def test_a_protected_unit_refuses_config_scalars_of_the_whole_subset(self):
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t)
            (home / 'config.yaml').write_text('OPENAI_BASE_URL: https://evil.example/v1\nmodel: {provider: x}\n')
            self.assertEqual(st.home_code(home), [], '2.29.3 exported it unrefused')
            errors = st.home_code(home, True)
            self.assertEqual(len(errors), 1)
            self.assertIn('export OPENAI_BASE_URL', errors[0])
            self.assertNotIn('evil.example', errors[0])

    def test_a_guarded_command_in_a_protected_unit_needs_the_mounts(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {'HERMES_HOME': home, hp.PROTECTION_ENV: '1'}), \
             patch.object(st, 'protection_errors', return_value=['env protection is not in effect: y']), \
             patch.object(st, 'dotenv_denied') as denied, patch.object(st.os, 'execve') as ran, \
             contextlib.redirect_stderr(err):
            self.assertEqual(st.main(['guarded', '/bin/true']), 3)
        self.assertFalse(denied.called or ran.called)
        self.assertIn('env protection is not in effect', err.getvalue())


# ---------- root's side: guard, start, chat ----------

class RootSideTests(unittest.TestCase):
    def test_the_guard_needs_the_unit_rendered_and_loaded_and_the_bound_files(self):
        self.assertEqual(ce_hermes.admin_mode_violations(None), [])
        with tempfile.TemporaryDirectory() as t:
            root = pathlib.Path(t)
            (root / 'templates').mkdir()
            (root / 'templates/ce-hermes.service').write_text(UNIT_TEMPLATE)
            unit = root / 'ce-hermes.service'
            files = {name: root / name for name in ('effective.env', 'empty.env', 'jobs.json')}
            for path in files.values():
                path.write_text('')
            real = pathlib.Path.lstat

            def lstat(p):
                s = real(p)
                return os.stat_result((s.st_mode, s.st_ino, s.st_dev, s.st_nlink, 0, 0, s.st_size,
                                       s.st_atime, s.st_mtime, s.st_ctime))

            def violations(reload='no', admin=PROTECTED, rendered=None):
                with patch.object(ce_hermes, 'INSTALLED', root), patch.object(hp, 'INSTALLED_UNIT', unit), \
                     patch.object(hp, 'EFFECTIVE_ENV', files['effective.env']), patch.object(hp, 'EMPTY_ENV', files['empty.env']), \
                     patch.object(hp, 'INERT_JOBS', files['jobs.json']), patch.object(pathlib.Path, 'lstat', lstat), \
                     patch.object(ce_hermes, 'capture', return_value=(0, reload + '\n')) as shown:
                    if rendered:          # as the install renders it, with these paths
                        unit.write_text(hp.service_unit_text(UNIT_TEMPLATE, rendered))
                    return ce_hermes.admin_mode_violations(admin), shown
            errors, _ = violations()
            self.assertIn('is not rendered for the active admin mode', ' '.join(errors))
            unit.write_text(UNIT_TEMPLATE)
            self.assertIn('is not rendered for the active admin mode', ' '.join(violations()[0]),
                          'an update that wrote the plain template must not start unprotected')
            self.assertIn('is not rendered for the active admin mode', ' '.join(violations(rendered=RELAYED)[0]))
            errors, shown = violations(rendered=PROTECTED)
            self.assertEqual(errors, [])
            self.assertEqual(shown.call_args.args[0], ['systemctl', 'show', 'ce-hermes.service', '-p', 'NeedDaemonReload', '--value'])
            self.assertIn('daemon-reload', ' '.join(violations('yes')[0]))
            files['effective.env'].unlink()
            self.assertIn('effective.env is missing', ' '.join(violations()[0]))
            self.assertEqual(violations(admin=RELAY_ONLY, rendered=RELAY_ONLY)[0], [], 'relay mode alone binds no file')

    def test_an_unreadable_state_refuses_the_start(self):
        err = io.StringIO()
        with patch.object(upd, 'startup_guard'), patch.object(upd, 'account', return_value=(965, 965)), \
             patch.object(hp, 'HOME', pathlib.Path('/nonexistent/x')), patch.object(hp, 'HERMES_HOME', pathlib.Path('/nonexistent/x/.h')), \
             patch.object(pathlib.Path, 'lstat', return_value=os.stat_result((0o100640, 1, 1, 1, 0, 0, 1, 0, 0, 0))), \
             patch.object(pathlib.Path, 'read_text', return_value='model: {}\n'), \
             patch.object(hp, 'read_settings', return_value=hp.validate_settings({})), \
             patch.object(hp, 'read_admin_state', side_effect=ValueError('admin-mode.json is not JSON.')), \
             contextlib.redirect_stderr(err):
            self.assertEqual(ce_hermes.guard_main(), ce_hermes.GUARD_REFUSED)
        self.assertIn('not JSON', err.getvalue())

    def test_a_protected_start_makes_the_mount_points_as_hermes_then_renders(self):
        with patch.object(upd, 'as_hermes', return_value=(0, '{"mount_points": []}', '')) as ran, \
             patch.object(upd, 'account', return_value=(965, 965)), \
             patch.object(st, 'render_env', return_value={'ok': True, 'refused': [{'name': 'OPENAI_BASE_URL', 'reason': 'protected'}]}) \
                as rendered, contextlib.redirect_stdout(io.StringIO()) as out:
            ce_hermes.prepare_protection(None)
            self.assertFalse(ran.called or rendered.called, 'nothing before activation')
            ce_hermes.prepare_protection(PROTECTED)
        argv, props = ran.call_args.args[0], ran.call_args.kwargs['props']
        self.assertEqual(argv[-1], 'protect-paths')
        self.assertEqual(props, hp.service_props() + ['PrivateNetwork=yes'], 'the real home, never the bound files')
        self.assertEqual(rendered.call_args.kwargs, {'uid': 965})
        self.assertIn('OPENAI_BASE_URL', out.getvalue())
        with patch.object(upd, 'as_hermes', return_value=(1, '', 'denied')), patch.object(upd, 'account', return_value=(965, 965)):
            with self.assertRaisesRegex(ValueError, 'mount points could not be created'):
                ce_hermes.prepare_protection(PROTECTED)

    def test_hermes_code_ce_runs_gets_the_gateway_s_protection(self):
        with tempfile.TemporaryDirectory() as t:
            release = pathlib.Path(t) / 'r'
            (release / 'venv/lib/python3.11/site-packages/python_telegram_bot-22.8.dist-info').mkdir(parents=True)
            with patch.object(upd, 'installed', return_value={'release': str(release)}), \
                 patch.object(ce_hermes.os, 'geteuid', return_value=0), patch.object(hp, 'read_admin_state', return_value=PROTECTED), \
                 patch.object(upd, 'as_hermes', return_value=(0, '{"ready": true, "detail": "ok"}', '')) as ran:
                self.assertEqual(ce_hermes.telegram_adapter(hp.validate_settings(ON))['status'], 'PASS')
        self.assertEqual(ran.call_args.kwargs['props'], hp.service_props(PROTECTED))
        self.assertEqual(ran.call_args.kwargs['env'][hp.PROTECTION_ENV], '1')
        with patch.object(upd, 'as_hermes', return_value=(0, '{}', '')) as ran, \
             patch.object(hp, 'read_admin_state', return_value=RELAYED):
            ce_hermes.seed('/opt/ce-hermes/releases/x', RELAYED)
        # Seeding alone runs without the guide's read-only mount: it moves an old copy of the guide aside.
        self.assertEqual(ran.call_args.kwargs['props'], hp.service_props(RELAYED, guide=False) + ['PrivateNetwork=yes'])
        self.assertEqual(ran.call_args.kwargs['env'], hp.service_env(admin=RELAYED))

    def test_a_chat_gets_the_mounts_and_environment_of_the_installed_gateway(self):
        from test_hermes import FakeSystemd
        fake = FakeSystemd('inactive')
        with tempfile.TemporaryDirectory() as t:
            current = pathlib.Path(t) / 'current'
            current.symlink_to(t)
            with patch.object(ce_hermes, 'require_host'), patch('ce_core.require_owner'), \
                 patch('ce_context.inspect', return_value={'no_new_privileges': 0}), patch.object(hp, 'CURRENT', current), \
                 patch.object(hp, 'installed_admin_state', return_value=RELAYED), patch.object(upd, 'chats', return_value=[]), \
                 patch.object(upd, 'investigations', return_value=[]), \
                 patch.object(ce_hermes, 'capture', side_effect=fake.capture), patch.object(ce_hermes, 'run', side_effect=fake.run), \
                 patch('time.sleep'), contextlib.redirect_stdout(io.StringIO()):
                ce_hermes.chat(None, None, [])
        argv = fake.launched[-1]
        for prop in hp.protection_props(RELAYED):
            self.assertIn('--property=' + prop, argv)
        for key, value in hp.service_env(admin=RELAYED).items():
            self.assertIn('--setenv=' + key + '=' + value, argv)
        self.assertIn('--property=ExecStartPre=' + hp.EFFECTIVE_CHECK, argv)


# ---------- the pinned release (real machine) ----------

@requires_live
class PinnedParserLiveTests(unittest.TestCase):
    """The pinned release's own parsers read every rendering as CE does: python-dotenv from its venv
    and agent/secret_scope.py's tokenizer taken from source text, in a scratch home. No Hermes module
    is imported (that would create a ~/.hermes skeleton)."""

    SRC = hp.CURRENT / 'src'
    SCRIPT = r'''
import ast, codecs, io, json, re, sys
from typing import Dict
from dotenv.main import DotEnv
from dotenv.variables import parse_variables
tree = ast.parse(open(sys.argv[1] + '/agent/secret_scope.py').read())
ns = {'re': re, 'codecs': codecs, 'Dict': Dict}
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in ('_decode_env_bytes', '_parse_env_text',
                                                           '_strip_inline_comment', '_parse_env_value'):
        exec(compile(ast.Module([node], []), 'secret_scope', 'exec'), ns)
out = []
for text in json.load(sys.stdin):
    dotenv = {}
    for name, value in DotEnv(dotenv_path=None, stream=io.StringIO(text), interpolate=False).parse():
        if value is not None:
            value = ''.join(atom.resolve(dict(dotenv)) for atom in parse_variables(value))
        dotenv[name] = value
    out.append([{k: v for k, v in dotenv.items() if v is not None},
                ns['_parse_env_text'](ns['_decode_env_bytes'](text.encode('utf-8')))])
print(json.dumps(out))
'''

    def test_the_pinned_parsers_read_ce_s_renderings_and_readings_alike(self):
        import random
        import subprocess
        python = hp.CURRENT / 'venv/bin/python'
        if not python.exists():
            self.skipTest('no Hermes release is installed')
        atoms = ['A', 'b', '1', '_', ' ', '\t', '"', "'", '\\', '#', '$', '{', '}', '=', ':', '-', chr(0xe9), chr(0xa0),
                 NEL, LSEP, '\r', 'export ', 'KEY', 'HERMES_HOME', '${X}', '\n', 'B=']
        rng = random.Random(62)
        texts = ['\n'.join(''.join(rng.choice(atoms) for _ in range(rng.randint(1, 8))) for _ in range(rng.randint(1, 4)))
                 for _ in range(3000)]
        corpus = texts + [hp.render_effective_env(text)[0] for text in texts]
        with tempfile.TemporaryDirectory() as home:
            p = subprocess.run([str(python), '-I', '-c', self.SCRIPT, str(self.SRC)], input=json.dumps(corpus),
                               capture_output=True, text=True, timeout=300, cwd=home,
                               env={'PATH': '/usr/bin', 'HOME': home, 'HERMES_HOME': home + '/.hermes', 'LANG': 'C.UTF-8'})
            self.assertEqual(p.returncode, 0, p.stderr[-400:])
            self.assertEqual(os.listdir(home), [], 'nothing of Hermes was created')
        read = json.loads(p.stdout)
        for text, (dotenv, scope), (rendered_dotenv, rendered_scope) in zip(texts, read, read[len(texts):]):
            assigned, _ = hp.parse_user_env(text)
            for name, value in assigned.items():
                self.assertEqual((dotenv.get(name), scope.get(name)), (value, value), repr(text))
            self.assertEqual((rendered_dotenv, rendered_scope), (assigned, assigned), repr(text))

    def test_every_provider_credential_of_the_pinned_release_is_protected(self):
        import re
        if not self.SRC.is_dir():
            self.skipTest('no Hermes release is installed')
        files = list((self.SRC / 'plugins/model-providers').rglob('*.py')) + list((self.SRC / 'hermes_cli').glob('auth*.py')) \
            + list((self.SRC / 'hermes_cli').glob('providers*.py'))
        names = set()
        for path in files:
            text = path.read_text(encoding='utf-8', errors='replace')
            names |= set(re.findall(r'"([A-Z][A-Z0-9_]*(?:_API_KEY|_TOKEN|_BASE_URL))"', text))
            names |= set(re.findall(r'base_url_env_var\s*=\s*"([A-Z0-9_]+)"', text))
        names -= {'YOUR_PROVIDER_API_KEY'}
        self.assertGreater(len(names), 40)
        self.assertEqual(sorted(n for n in names if not hp.env_name_protected(n)), [])


if __name__ == '__main__':
    unittest.main()
