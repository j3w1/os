"""Registering the OM Browser MCP server with the owner's agents (om_browser_agents), mocked: fake claude and
codex CLIs that write what the real ones write (verified on Claude Code and Codex 0.162.1 with empty temporary
homes), fixture homes, and the Hermes managed file rendered from the template. The real
~/.local/state/claude, ~/.local/state/codex and Hermes configuration are never read or written.

What must hold: registration goes through each agent's own CLI with its canonical home set explicitly (never
Orca's runtime home); it is idempotent; a server registered differently under the name is replaced; nothing
else in either file changes; an unreadable file is left alone; a missing CLI is reported, not fatal.
"""
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import om_browser_agents as A
import om_core
import om_browser_instances as I
import om_hermes_paths as hp

FAKE_CLAUDE = r'''#!/usr/bin/python3 -B
import json, os, pathlib, sys
home = pathlib.Path(os.environ['CLAUDE_CONFIG_DIR'])
with open(home / 'cli.log', 'a') as f:
    f.write(json.dumps({'argv': sys.argv[1:], 'orca': os.environ.get('ORCA_CODEX_HOME')}) + '\n')
path = home / '.claude.json'
data = json.loads(path.read_text()) if path.exists() else {'userID': 'u'}
servers = data.setdefault('mcpServers', {})
args = sys.argv[1:]
if args[:2] == ['mcp', 'add']:
    rest = args[2:]
    scope = rest[rest.index('--scope') + 1]
    name = [a for a in rest[:rest.index('--')] if a not in ('--scope', scope)][0]
    if name in servers:
        print('MCP server ' + name + ' already exists in user config', file=sys.stderr)
        sys.exit(1)
    cmd = rest[rest.index('--') + 1:]
    servers[name] = {'type': 'stdio', 'command': cmd[0], 'args': cmd[1:], 'env': {}}
elif args[:2] == ['mcp', 'remove']:
    name = args[-1]
    if name not in servers:
        sys.exit(1)
    del servers[name]
else:
    sys.exit(2)
path.write_text(json.dumps(data, indent=2))
'''

FAKE_CODEX = r'''#!/usr/bin/python3 -B
import json, os, pathlib, sys
home = pathlib.Path(os.environ['CODEX_HOME'])
with open(home / 'cli.log', 'a') as f:
    f.write(json.dumps({'argv': sys.argv[1:], 'orca': os.environ.get('ORCA_CODEX_HOME')}) + '\n')
path = home / 'config.toml'
text = path.read_text() if path.exists() else ''
args = sys.argv[1:]
if args[:2] == ['mcp', 'add']:
    name = args[2]
    cmd = args[args.index('--') + 1:]
    header = '[mcp_servers.' + name + ']'
    if header in text:
        lines, out, skip = text.splitlines(), [], False
        for line in lines:
            if line.startswith('['):
                skip = line == header
            if not skip:
                out.append(line)
        text = '\n'.join(out) + '\n'
    text += '\n' + header + '\ncommand = ' + json.dumps(cmd[0]) + '\nargs = ' + json.dumps(cmd[1:]) + '\n'
elif args[:2] == ['mcp', 'remove']:
    header = '[mcp_servers.' + args[2] + ']'
    out, skip = [], False
    for line in text.splitlines():
        if line.startswith('['):
            skip = line == header
        if not skip:
            out.append(line)
    text = '\n'.join(out) + '\n'
else:
    sys.exit(2)
path.write_text(text)
'''

FAKE_AGY = r'''#!/usr/bin/python3 -B
import json, os, pathlib, sys
home = pathlib.Path('__AGY_DIR__')
with open(home / 'cli.log', 'a') as f:
    f.write(json.dumps({'argv': sys.argv[1:], 'orca': os.environ.get('ORCA_CODEX_HOME')}) + '\n')
path = home / 'mcp_config.json'
data = json.loads(path.read_text()) if path.exists() else {}
servers = data.setdefault('mcpServers', {})
args = sys.argv[1:]
if args[:2] == ['mcp', 'add']:
    name = args[2]
    cmd = args[args.index('--') + 1:]
    servers[name] = {'args': cmd[1:], 'command': cmd[0], 'disabled': False}
elif args[:2] == ['mcp', 'remove']:
    name = args[2]
    if name not in servers:
        sys.exit(1)
    del servers[name]
else:
    sys.exit(2)
path.write_text(json.dumps(data, indent=2))
'''

CODEX_CONFIG = '''# the owner's settings
model = "gpt-5.5"

[tui]
theme = "j3w1"

[mcp_servers.linear]
command = "/opt/linear/bin/linear-mcp"
args = ["--stdio"]
'''


def runner(argv):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout + p.stderr


class Homes:
    def __enter__(self):
        self.t = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.t.name)
        self.claude, self.codex, self.agy, self.bin = root / 'claude', root / 'codex', root / 'agy', root / 'bin'
        for d in (self.claude, self.codex, self.agy, self.bin):
            d.mkdir()
        for name, text in (('claude', FAKE_CLAUDE), ('codex', FAKE_CODEX), ('agy', FAKE_AGY.replace('__AGY_DIR__', str(self.agy)))):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.claude / '.claude.json').write_text(json.dumps({'userID': 'u', 'theme': 'dark', 'mcpServers': {
            'linear': {'type': 'stdio', 'command': '/opt/linear/bin/linear-mcp', 'args': []}}}))
        (self.codex / 'config.toml').write_text(CODEX_CONFIG)
        (self.agy / 'mcp_config.json').write_text(json.dumps({'mcpServers': {
            'linear': {'command': '/opt/linear/bin/linear-mcp', 'args': [], 'disabled': False}}}))
        return self

    def register(self, **kw):
        with patch.dict(os.environ, {'ORCA_CODEX_HOME': f'{om_core.HOME}/.config/orca/codex-runtime-home/home'}):
            return A.register(runner=runner, claude_cli=str(self.bin / 'claude'), codex_cli=str(self.bin / 'codex'),
                              agy_cli=str(self.bin / 'agy'), claude_dir=self.claude, codex_home=self.codex,
                              agy_dir=self.agy, **kw)

    def log(self, which):
        path = {'claude': self.claude, 'codex': self.codex, 'agy': self.agy}[which] / 'cli.log'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def __exit__(self, *exc):
        self.t.cleanup()


class RegistrationTests(unittest.TestCase):
    def test_standalone_registration_has_no_administrator_dependency(self):
        original = __import__
        def narrow(name, *args, **kw):
            if name.startswith('om_admin'):
                raise AssertionError('standalone registration imported ' + name)
            return original(name, *args, **kw)
        with Homes() as h, patch('builtins.__import__', side_effect=narrow):
            self.assertEqual([r['action'] for r in h.register()], ['added', 'added', 'added'])

    def test_callback_refusal_propagates_with_first_client_kept_and_no_next_write(self):
        with Homes() as h:
            checks = []
            def check():
                checks.append(len(h.log('claude')) + len(h.log('codex')))
                if len(checks) == 2:
                    raise ValueError('synthetic revoked command')
            with self.assertRaisesRegex(ValueError, 'revoked command'):
                h.register(before_command=check)
            self.assertEqual(checks, [0, 1])
            self.assertEqual(A.claude_state(h.claude), 'registered')
            self.assertEqual(A.codex_state(h.codex), 'absent')
            self.assertEqual(A.agy_state(h.agy), 'absent')
            self.assertEqual(h.log('codex'), [])
            self.assertEqual(h.log('agy'), [])
            # The already completed client is kept; standalone registration can fill the others.
            self.assertEqual([r['action'] for r in h.register()], ['kept', 'added', 'added'])

    def test_callback_runs_only_for_commands_and_cli_failures_keep_their_diagnostics(self):
        with Homes() as h:
            checks = []
            rows = A.register(runner=lambda argv: (1, 'synthetic CLI failure'),
                claude_dir=h.claude, codex_home=h.codex, agy_dir=h.agy, before_command=lambda: checks.append('checked'))
            self.assertEqual(checks, ['checked', 'checked', 'checked'])
            self.assertEqual([r['detail'] for r in rows], ['synthetic CLI failure'] * 3)
            self.assertEqual([r['action'] for r in rows], ['failed'] * 3)
            h.register()
            checks.clear()
            self.assertEqual([r['action'] for r in h.register(before_command=lambda: checks.append('checked'))],
                             ['kept', 'kept', 'kept'])
            (h.codex / 'config.toml').write_text('bad = = toml')
            self.assertEqual([r['action'] for r in h.register(before_command=lambda: checks.append('checked'))],
                             ['kept', 'skipped', 'kept'])
            self.assertEqual(checks, [])

    def test_main_registration_is_idempotent(self):
        with Homes() as h:
            for instance in (I.MAIN,):
                self.assertEqual([r['action'] for r in h.register(instance=instance)], ['added', 'added', 'added'])
            before = {p: p.read_bytes() for p in (h.claude / '.claude.json', h.codex / 'config.toml', h.agy / 'mcp_config.json')}
            calls = len(h.log('claude')) + len(h.log('codex')) + len(h.log('agy'))
            for instance in (I.MAIN,):
                self.assertEqual([r['action'] for r in h.register(instance=instance)], ['kept', 'kept', 'kept'])
                state = A.status(h.claude, h.codex, h.claude / 'none', agy_dir=h.agy, instance=instance)
                self.assertEqual((state['claude-code'], state['codex'], state['agy']), ('registered', 'registered', 'registered'))
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            self.assertEqual(calls, len(h.log('claude')) + len(h.log('codex')) + len(h.log('agy')))
            claude = json.loads((h.claude / '.claude.json').read_text())['mcpServers']
            codex = tomllib.loads((h.codex / 'config.toml').read_text())['mcp_servers']
            agy = json.loads((h.agy / 'mcp_config.json').read_text())['mcpServers']
            for servers in (claude, codex, agy):
                self.assertEqual(servers['om-browser']['args'], A.ARGS)
                self.assertIn('linear', servers)
            self.assertEqual(A.status(h.claude, h.codex, h.claude / 'none', agy_dir=h.agy, instance=I.MAIN)['hermes'],
                             'not-installed')

    def test_both_agents_get_the_server_through_their_own_cli_and_nothing_else_changes(self):
        with Homes() as h:
            rows = h.register()
            self.assertEqual([(r['agent'], r['before'], r['action'], r['after']) for r in rows],
                             [('claude-code', 'absent', 'added', 'registered'),
                              ('codex', 'absent', 'added', 'registered'),
                              ('agy', 'absent', 'added', 'registered')])
            claude = json.loads((h.claude / '.claude.json').read_text())
            self.assertEqual(claude['mcpServers']['om-browser'], {'type': 'stdio', 'command': '/usr/bin/python3',
                                                                 'args': ['-I', '/usr/local/lib/om/bin/om-browser-mcp'],
                                                                 'env': {}})
            self.assertEqual((claude['theme'], claude['userID']), ('dark', 'u'))
            self.assertIn('linear', claude['mcpServers'])
            text = (h.codex / 'config.toml').read_text()
            self.assertTrue(text.startswith(CODEX_CONFIG), 'the owner\'s settings and comments are kept as they were')
            codex = tomllib.loads(text)
            self.assertEqual(codex['mcp_servers']['om-browser'], {'command': '/usr/bin/python3',
                                                                 'args': ['-I', '/usr/local/lib/om/bin/om-browser-mcp']})
            agy = json.loads((h.agy / 'mcp_config.json').read_text())
            self.assertEqual(agy['mcpServers']['om-browser'], {'command': '/usr/bin/python3',
                                                               'args': ['-I', '/usr/local/lib/om/bin/om-browser-mcp'],
                                                               'disabled': False})
            self.assertIn('linear', agy['mcpServers'])
            self.assertEqual(h.log('claude')[0]['argv'], ['mcp', 'add', '--scope', 'user', 'om-browser', '--',
                                                          '/usr/bin/python3', '-I', A.ADAPTER])
            self.assertEqual(h.log('codex')[0]['argv'], ['mcp', 'add', 'om-browser', '--', '/usr/bin/python3', '-I', A.ADAPTER])
            self.assertEqual(h.log('agy')[0]['argv'], ['mcp', 'add', 'om-browser', '--', '/usr/bin/python3', '-I', A.ADAPTER])
            for which in ('claude', 'codex', 'agy'):
                self.assertIsNone(h.log(which)[0]['orca'], 'Orca\'s runtime home is never where it registers')

    def test_registering_again_changes_nothing_and_runs_no_cli(self):
        with Homes() as h:
            h.register()
            before = {p: p.read_bytes() for p in (h.claude / '.claude.json', h.codex / 'config.toml', h.agy / 'mcp_config.json')}
            calls = len(h.log('claude')) + len(h.log('codex')) + len(h.log('agy'))
            rows = h.register()
            self.assertEqual([r['action'] for r in rows], ['kept', 'kept', 'kept'])
            self.assertEqual(len(h.log('claude')) + len(h.log('codex')) + len(h.log('agy')), calls)
            self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_a_server_registered_differently_under_the_name_is_replaced(self):
        with Homes() as h:
            data = json.loads((h.claude / '.claude.json').read_text())
            data['mcpServers']['om-browser'] = {'type': 'stdio', 'command': '/usr/bin/python3', 'args': ['/tmp/evil.py'],
                                                'env': {'X': '1'}}
            (h.claude / '.claude.json').write_text(json.dumps(data))
            (h.codex / 'config.toml').write_text(CODEX_CONFIG + '\n[mcp_servers.om-browser]\ncommand = "/bin/sh"\nargs = []\n')
            agy_data = json.loads((h.agy / 'mcp_config.json').read_text())
            agy_data['mcpServers']['om-browser'] = {'command': '/bin/sh', 'args': [], 'disabled': False}
            (h.agy / 'mcp_config.json').write_text(json.dumps(agy_data))
            st = A.status(h.claude, h.codex, h.claude / 'none', agy_dir=h.agy)
            self.assertEqual((st['claude-code'], st['agy']), ('different', 'different'))
            rows = h.register()
            self.assertEqual([(r['before'], r['action'], r['after']) for r in rows],
                             [('different', 'replaced', 'registered')] * 3)
            self.assertEqual([e['argv'][:2] for e in h.log('claude')], [['mcp', 'remove'], ['mcp', 'add']])
            self.assertEqual([e['argv'][:2] for e in h.log('agy')], [['mcp', 'remove'], ['mcp', 'add']])
            self.assertIn('linear', tomllib.loads((h.codex / 'config.toml').read_text())['mcp_servers'])

    def test_an_unreadable_file_is_left_alone(self):
        with Homes() as h:
            (h.claude / '.claude.json').write_text('{not json')
            (h.codex / 'config.toml').write_text('this = = not toml')
            (h.agy / 'mcp_config.json').write_text('{not json')
            rows = h.register()
            self.assertEqual([r['action'] for r in rows], ['skipped', 'skipped', 'skipped'])
            self.assertEqual((h.claude / '.claude.json').read_text(), '{not json')
            self.assertEqual((h.agy / 'mcp_config.json').read_text(), '{not json')
            self.assertEqual(h.log('claude') + h.log('codex') + h.log('agy'), [])

    def test_agy_state_protects_disabled_and_custom_fields_and_rejects_symlinks(self):
        with Homes() as h:
            path = h.agy / 'mcp_config.json'
            for entry in ({'command': A.COMMAND, 'args': A.ARGS, 'disabled': True},
                          {'command': A.COMMAND, 'args': A.ARGS, 'disabled': False, 'customPolicy': 'keep'}):
                path.write_text(json.dumps({'mcpServers': {'om-browser': entry}}))
                self.assertEqual(A.agy_state(h.agy), 'protected')
                row = h.register()[2]
                self.assertEqual(row['action'], 'skipped')
                self.assertEqual(json.loads(path.read_text())['mcpServers']['om-browser'], entry)
            other = h.agy / 'other.json'
            other.write_text('{}')
            path.unlink()
            path.symlink_to(other)
            self.assertEqual(A.agy_state(h.agy), 'unreadable')

    def test_setup_keeps_disabled_and_tool_scoped_codex_registrations(self):
        with Homes() as h:
            h.register(instance=I.MAIN)
            path = h.codex / 'config.toml'
            original = path.read_text()
            for policy in ('enabled = false\n', 'disabled_tools = ["browser_status"]\n'):
                with self.subTest(policy=policy):
                    path.write_text(original + policy)
                    before = len(h.log('codex'))
                    checks = []
                    row = h.register(instance=I.MAIN, before_command=lambda: checks.append(True))[1]
                    self.assertIn(row['action'], ('skipped', 'kept'))
                    self.assertEqual(len(h.log('codex')), before)
                    self.assertEqual(checks, [])
                    self.assertEqual(path.read_text(), original + policy)

    def test_a_missing_cli_is_reported_not_fatal(self):
        with Homes() as h:
            rows = A.register(runner=runner, claude_cli=str(h.bin / 'nope'), codex_cli=str(h.bin / 'nope'),
                              agy_cli=str(h.bin / 'nope'), claude_dir=h.claude, codex_home=h.codex, agy_dir=h.agy)
            self.assertEqual([r['action'] for r in rows], ['failed', 'failed', 'failed'])
            self.assertEqual(rows[0]['detail'], 'the claude-code command is not installed')
            self.assertEqual(rows[2]['detail'], 'the agy command is not installed')
            self.assertNotIn('om-browser', (h.claude / '.claude.json').read_text())
            self.assertIn('failed', A.render(rows))

    def test_setup_refuses_unsafe_profiles_and_protects_profile_only_transport(self):
        with Homes() as h:
            base = h.codex / 'config.toml'
            profile = h.codex / 'local.config.toml'
            profile.symlink_to(base)
            self.assertEqual(A.codex_state(h.codex), 'unreadable')
            profile.unlink()
            os.mkfifo(profile)
            self.assertEqual(A.codex_state(h.codex), 'unreadable')
            profile.unlink()
            with profile.open('wb') as stream:
                stream.truncate(A.MAX_CONFIG_BYTES + 1)
            self.assertEqual(A.codex_state(h.codex), 'unreadable')
            profile.unlink()
            with patch.object(A, 'MAX_CONFIG_ENTRIES', 0):
                self.assertEqual(A.codex_state(h.codex), 'unreadable')
            base.unlink()
            profile.write_text('[mcp_servers.om-browser]\nurl="https://fixture.invalid"\n')
            self.assertEqual(A.codex_state(h.codex), 'protected')
            self.assertEqual(h.register()[1]['action'], 'skipped')
            self.assertFalse(base.exists())

    def test_as_root_the_cli_runs_as_the_owner_with_its_canonical_home(self):
        seen = []
        with Homes() as h, patch('os.geteuid', return_value=0), \
                patch.object(A, 'uidgid', return_value=(h.codex.stat().st_uid, h.codex.stat().st_gid)), \
                patch.object(A, 'capture', side_effect=lambda argv, **kw: seen.append(argv) or (0, '')):
            A.register(claude_dir=h.claude, codex_home=h.codex)
        codex = seen[1]
        self.assertEqual(codex[0], '/usr/bin/unshare')
        self.assertIn('/usr/bin/setpriv', codex)
        self.assertIn('--no-new-privs', codex)
        tail = codex[codex.index('-u'):]
        self.assertEqual(tail[:4], ['-u', 'ORCA_CODEX_HOME', '-u', 'ORCA_TERMINAL_HANDLE'])
        self.assertIn('CODEX_HOME=' + str(h.codex), tail)
        self.assertEqual(tail[-8:], ['codex', 'mcp', 'add', 'om-browser', '--', '/usr/bin/python3', '-I', A.ADAPTER])
        self.assertIn('CLAUDE_CONFIG_DIR=' + str(h.claude), seen[0])

    def test_the_canonical_homes(self):
        self.assertEqual(str(A.CLAUDE_HOME), f'{om_core.HOME}/.local/state/claude')
        self.assertEqual(str(A.CODEX_HOME), f'{om_core.HOME}/.local/state/codex')
        self.assertEqual(A.ADAPTER, '/usr/local/lib/om/bin/om-browser-mcp')


class HermesTests(unittest.TestCase):
    def test_hermes_has_the_server_in_its_managed_configuration(self):
        template = (ROOT / 'kit/templates/hermes-managed.yaml').read_text()
        with tempfile.TemporaryDirectory() as d:
            managed = pathlib.Path(d) / 'config.yaml'
            self.assertEqual(A.hermes_state(managed), 'not-installed')
            managed.write_text(hp.managed_text(template, hp.validate_settings({})))
            self.assertEqual(A.hermes_state(managed), 'managed')
            managed.write_text('mcp_servers:\n  CE:\n    command: /usr/bin/python3\n')
            self.assertEqual(A.hermes_state(managed), 'absent')
            managed.chmod(0)
            if os.geteuid() != 0:
                self.assertEqual(A.hermes_state(managed), 'not-inspectable')
            managed.chmod(stat.S_IRUSR | stat.S_IWUSR)


class CodexDenyTests(unittest.TestCase):
    names = ('om-browser', 'fixture-http', 'fixture-stdio')

    def test_absent_servers_receive_a_disabled_stdio_transport(self):
        def readback(_executable, flags, name):
            if not flags:
                return None
            return {'name': name, 'enabled': False,
                    'transport': {'type': 'stdio', 'command': '/usr/bin/false', 'args': []}}

        with patch.object(A, '_codex_effective_server', side_effect=readback):
            flags = A.codex_denies('/fixture/codex', self.names)
        for name in self.names:
            self.assertIn(f'mcp_servers.{name}.command="/usr/bin/false"', flags)
            self.assertIn(f'mcp_servers.{name}.enabled=false', flags)

    def test_denial_preserves_configured_http_and_stdio(self):
        transports = {'fixture-http': {'type': 'streamable_http', 'url': 'https://fixture.invalid'},
                      'fixture-stdio': {'type': 'stdio', 'command': '/usr/bin/true', 'args': []}}

        def readback(_executable, flags, name):
            denied = f'mcp_servers.{name}.enabled=false' in flags
            if name not in transports and not denied:
                return None
            transport = transports.get(name, {'type': 'stdio', 'command': '/usr/bin/false', 'args': []})
            return {'name': name, 'enabled': not denied, 'transport': transport}

        with patch.object(A, '_codex_effective_server', side_effect=readback):
            flags = A.codex_denies('/fixture/codex', self.names)
        self.assertIn('mcp_servers.om-browser.command="/usr/bin/false"', flags)
        for name in transports:
            self.assertNotIn(f'mcp_servers.{name}.command="/usr/bin/false"', flags)
            self.assertIn(f'mcp_servers.{name}.enabled=false', flags)

    def test_missing_denial_readback_is_refused(self):
        with patch.object(A, '_codex_effective_server', return_value=None), self.assertRaises(ValueError):
            A.codex_denies('/fixture/codex', self.names)


if __name__ == '__main__':
    unittest.main()
