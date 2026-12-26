"""The OM Browser MCP server in the owner's agents: registered through each agent's own tool, read back
from each agent's own file. `omctl host browser setup apply` registers; `status` reports.

- Claude Code, user scope: `claude mcp add --scope user ce-browser -- /usr/bin/python3 -I <adapter>` with
  CLAUDE_CONFIG_DIR=~/.local/state/claude. It is stored in $CLAUDE_CONFIG_DIR/.claude.json (mcpServers), which
  status reads directly: `claude mcp get` would start the server to health-check it.
- Codex: `codex mcp add ce-browser -- ...` with CODEX_HOME=~/.local/state/codex, which writes
  [mcp_servers.ce-browser] into its config.toml. Orca keeps a managed Codex home of its own and rebuilds its
  config.toml from ~/.codex (a link to the same folder) at every Codex launch, MCP servers included: Codex in
  Orca sees the server from its next start. Inside an Orca terminal CODEX_HOME names Orca's runtime home, so
  the command sets it (and drops ORCA_CODEX_HOME) explicitly; a server added there would never be copied back.
- OM Hermes: hermes-managed.yaml declares the server (CE-Browser) beside CE's own, and every Hermes start
  renders and checks it (ce_hermes_paths); nothing is registered here.

Idempotent: a server registered exactly so is kept; one registered differently under the same name is
replaced (remove, then add, through the CLI); a file that cannot be read is left alone; nothing else in
either file is touched. A missing CLI or a failed registration is reported, never a setup failure.
"""
from __future__ import annotations

import json
import os
import pathlib
import selectors
import signal
import stat
import subprocess
import time
import tomllib
from contextlib import contextmanager

import ce_browser_instances as instances

from ce_core import HOME, INSTALLED, as_owner, capture, env_values, uidgid

NAME = instances.MAIN.mcp_name
COMMAND = '/usr/bin/python3'
ADAPTER = str(INSTALLED / 'bin/ce-browser-mcp')
ARGS = ['-I', ADAPTER]
CLAUDE_HOME = HOME / '.local/state/claude'
CODEX_HOME = HOME / '.local/state/codex'
AGY_HOME = HOME / '.gemini/config'
HERMES_NAME = 'CE-Browser'
MAX_CONFIG_BYTES = 2 * 1024 * 1024
MAX_CONFIG_ENTRIES = 4096
MAX_CONFIG_PROFILES = 8


@contextmanager
def config_directory(path, owner, *, inspect=False):
    """Pin every ancestor and reject links and untrusted writable directories."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Unsafe configuration path')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, owner) or (info.st_mode & 0o022 and not sticky_root):
                raise ValueError('Unsafe configuration ancestor')
        if not inspect and os.fstat(fd).st_mode & 0o022:
            raise ValueError('Unsafe configuration directory')
        yield fd
    finally:
        os.close(fd)


def read_config_at(directory, name, owner, *, strict_metadata=False):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != owner
                or info.st_mode & 0o022 or info.st_size > MAX_CONFIG_BYTES
                or strict_metadata and os.listxattr(fd)):
            raise ValueError('Unsafe configuration file')
        raw = stream.read(MAX_CONFIG_BYTES + 1)
        end = os.fstat(fd)
        if (len(raw) > MAX_CONFIG_BYTES
                or (end.st_size, end.st_mtime_ns, end.st_ctime_ns) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns)):
            raise ValueError('Configuration exceeded its limit or changed during read')
        return raw.decode('utf-8')


def profile_names(directory):
    profiles = []
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_CONFIG_ENTRIES:
                raise ValueError('Configuration directory exceeds its enumeration limit')
            if entry.name.endswith('.config.toml'):
                profiles.append(entry.name)
                if len(profiles) > MAX_CONFIG_PROFILES:
                    raise ValueError('Too many Codex profile files')
    return sorted(profiles)


def bounded_output(argv, *, limit=65536, timeout=15):
    """Read a local config query without retaining an unbounded response or printing diagnostics."""
    out, err = bytearray(), bytearray()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            with selectors.DefaultSelector() as select:
                select.register(process.stdout, selectors.EVENT_READ, out)
                select.register(process.stderr, selectors.EVENT_READ, err)
                while select.get_map():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise ValueError('Configuration query timed out')
                    for key, _ in select.select(left):
                        chunk = os.read(key.fd, min(65536, limit - len(out) - len(err) + 1))
                        if not chunk:
                            select.unregister(key.fileobj)
                            continue
                        key.data.extend(chunk)
                        if len(out) + len(err) > limit:
                            raise ValueError('Configuration query exceeded its output limit')
            return process.wait(timeout=max(0, deadline - time.monotonic())), bytes(out), bytes(err)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise


def _codex_effective_server(executable, flags, name):
    # Native config load includes project and managed layers. `get` does not probe the server.
    status, raw, error = bounded_output([executable, *flags, 'mcp', 'get', name, '--json'])
    missing = f"Error: No MCP server named '{name}' found.".encode()
    if status == 1 and not raw and error.rstrip().splitlines()[-1:] == [missing]:
        return None
    if status:
        raise ValueError('Codex effective MCP configuration could not be read')
    entry = json.loads(raw)
    if not isinstance(entry, dict) or entry.get('name') != name or type(entry.get('enabled')) is not bool:
        raise ValueError('Codex effective MCP server could not be identified')
    return entry


def _codex_transport(entry):
    transport = entry.get('transport')
    if isinstance(transport, dict):
        kind = transport.get('type')
        key, conflict = ('command', 'url') if kind == 'stdio' else ('url', 'command')
        if kind in ('stdio', 'streamable_http') and isinstance(transport.get(key), str) and transport[key] \
                and conflict not in transport:
            return transport
    raise ValueError('Codex effective MCP transport is ambiguous')


def codex_denies(executable, names):
    """Construct and read back disabled flags without replacing configured transports."""
    previous = {name: _codex_effective_server(executable, (), name) for name in names}
    flags = []
    for name, entry in previous.items():
        if entry is None:
            flags += ['--config', f'mcp_servers.{name}.command="/usr/bin/false"']
        else:
            _codex_transport(entry)
    for name in names:
        flags += ['--config', f'mcp_servers.{name}.enabled=false']
    for name, before in previous.items():
        after = _codex_effective_server(executable, flags, name)
        if after is None or after.get('enabled') is not False:
            raise ValueError('Codex MCP deny could not be verified')
        transport = _codex_transport(after)
        if before is None:
            matches = transport['type'] == 'stdio' and transport['command'] == '/usr/bin/false'
        else:
            matches = all(before.get(key) == after.get(key)
                          for key in ('transport', 'enabled_tools', 'disabled_tools'))
        if not matches:
            raise ValueError('Codex MCP transport or tool scope changed')
    return flags


def adapter_args(instance=instances.MAIN) -> list:
    return [*ARGS, *instances.resolve(instance).argv.split()]


def config_owner():
    return uidgid()[0] if os.geteuid() == 0 else os.geteuid()


def claude_state(config_dir=None, *, instance=instances.MAIN) -> str:
    """'registered', 'absent', 'different' or 'unreadable', from $CLAUDE_CONFIG_DIR/.claude.json."""
    home = pathlib.Path(config_dir or CLAUDE_HOME).absolute()
    try:
        owner = config_owner()
        with config_directory(home, owner) as directory:
            raw = read_config_at(directory, '.claude.json', owner)
        if raw is None:
            return 'absent'
        from ce_agent_questions import unique
        data = json.loads(raw, object_pairs_hook=unique)
    except FileNotFoundError:
        return 'absent'
    except (OSError, ValueError, RecursionError, KeyError):
        return 'unreadable'
    servers = data.get('mcpServers') if isinstance(data, dict) else None
    name = instances.resolve(instance).mcp_name
    entry = servers.get(name) if isinstance(servers, dict) else None
    if entry is None:
        return 'absent'
    exact = (isinstance(entry, dict) and entry.get('type', 'stdio') == 'stdio' and entry.get('command') == COMMAND
             and entry.get('args') == adapter_args(instance) and not entry.get('env') and set(entry) <= {'type', 'command', 'args', 'env'})
    if not exact:
        projects = data.get('projects', {})
        if not isinstance(projects, dict):
            return 'unreadable'
        for scope in (data, *projects.values()):
            if not isinstance(scope, dict):
                return 'unreadable'
            for field in ('disabledMcpServers', 'enabledMcpjsonServers', 'disabledMcpjsonServers'):
                rules = scope.get(field, [])
                if not isinstance(rules, list):
                    return 'unreadable'
                if name in rules:
                    return 'protected'
    return 'registered' if exact else 'different'


def codex_state(codex_home=None, *, instance=instances.MAIN) -> str:
    """Report registration, absence, difference, protected policy or unreadable configuration."""
    home = pathlib.Path(codex_home or CODEX_HOME).absolute()
    instance = instances.resolve(instance)
    try:
        owner = config_owner()
        with config_directory(home, owner) as directory:
            return _codex_state(directory, owner, instance)
    except FileNotFoundError:
        return 'absent'
    except (OSError, ValueError, RecursionError, KeyError):
        return 'unreadable'


def _codex_state(directory, owner, instance):
    data = tomllib.loads(read_config_at(directory, 'config.toml', owner) or '')
    name = instance.mcp_name
    servers = data.get('mcp_servers', {})
    if not isinstance(servers, dict) or name in servers and not isinstance(servers[name], dict):
        return 'unreadable'
    entry = servers.get(name, {})
    if set(entry) - {'command', 'args', 'enabled'} or entry.get('enabled', True) is not True:
        return 'protected'
    if entry.get('command') == COMMAND and entry.get('args') == adapter_args(instance):
        return 'registered'
    profiles = data.get('profiles', {})
    if not isinstance(profiles, dict):
        return 'unreadable'
    for profile in profiles.values():
        if not isinstance(profile, dict) or not isinstance(profile.get('mcp_servers', {}), dict):
            return 'unreadable'
        if name in profile.get('mcp_servers', {}):
            return 'protected'
    for overlay in profile_names(directory):
        raw = read_config_at(directory, overlay, owner)
        if raw is None:
            return 'unreadable'
        scoped = tomllib.loads(raw).get('mcp_servers', {})
        if not isinstance(scoped, dict):
            return 'unreadable'
        if name in scoped:
            return 'protected'
    return 'different' if name in servers else 'absent'


def agy_state(agy_dir=None, *, instance=instances.MAIN) -> str:
    """'registered', 'absent', 'different', 'protected' or 'unreadable', from ~/.gemini/config/mcp_config.json."""
    home = pathlib.Path(agy_dir or AGY_HOME).absolute()
    try:
        owner = config_owner()
        with config_directory(home, owner) as directory:
            raw = read_config_at(directory, 'mcp_config.json', owner)
        if raw is None:
            return 'absent'
        from ce_agent_questions import unique
        data = json.loads(raw, object_pairs_hook=unique)
    except FileNotFoundError:
        return 'absent'
    except (OSError, ValueError, RecursionError, KeyError):
        return 'unreadable'
    if not isinstance(data, dict):
        return 'unreadable'
    servers = data.get('mcpServers')
    if servers is None:
        return 'absent'
    if not isinstance(servers, dict):
        return 'unreadable'
    name = instances.resolve(instance).mcp_name
    entry = servers.get(name)
    if entry is None:
        return 'absent'
    if not isinstance(entry, dict):
        return 'different'
    if entry.get('disabled') is True or (set(entry) - {'command', 'args', 'disabled', 'env'}):
        return 'protected'
    exact = (entry.get('command') == COMMAND and entry.get('args') == adapter_args(instance)
             and entry.get('disabled', False) is False and not entry.get('env')
             and set(entry) <= {'command', 'args', 'disabled', 'env'})
    return 'registered' if exact else 'different'


def hermes_state(managed=None, *, instance=instances.MAIN) -> str:
    """Whether the rendered Hermes managed configuration carries the server: 'managed', 'absent' (Hermes was not
    started with this release yet), 'not-installed' or 'not-inspectable' (root-only)."""
    import ce_hermes_paths as hp
    path = pathlib.Path(managed or hp.MANAGED)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return 'not-installed'
    except OSError:
        return 'not-inspectable'
    try:
        import yaml
    except ImportError:
        return 'unreadable'
    try:
        doc = yaml.safe_load(text)
        servers = doc.get('mcp_servers', {}) if isinstance(doc, dict) else {}
        if not isinstance(servers, dict):
            return 'unreadable'
        name = instances.resolve(instance).hermes_name
        entry = servers.get(name)
    except (ValueError, UnicodeError, yaml.YAMLError):
        return 'unreadable'
    if entry is None:
        return 'absent'
    expected = {key: hp.REQUIRED_MANAGED[('mcp_servers', name, key)] for key in ('command', 'args', 'env')}
    return 'managed' if entry == dict(expected, timeout=300) else 'different'


def owner_env(**extra) -> list:
    """`env` arguments for an agent CLI: the owner's CE environment, the agent's canonical home, nothing of Orca's."""
    values = {**env_values(), 'DISABLE_AUTOUPDATER': '1', 'NO_COLOR': '1', 'CI': '1', **extra}
    return ['/usr/bin/env', '-u', 'ORCA_CODEX_HOME', '-u', 'ORCA_TERMINAL_HANDLE',
            *[k + '=' + str(v) for k, v in values.items()]]


def _registration_actions(agent, cli, name, args) -> dict:
    scope = ['--scope', 'user'] if agent == 'claude-code' else []
    return {'add': [cli, 'mcp', 'add', *scope, name, '--', COMMAND, *args],
            'remove': [cli, 'mcp', 'remove', *scope, name]}


def _commands(claude_cli, codex_cli, claude_dir, codex_home, instance=instances.MAIN, *, agy_cli='agy', agy_dir=None) -> dict:
    instance = instances.resolve(instance)
    agy_home = str(agy_dir or AGY_HOME)
    commands = {}
    for agent, cli, env, state, path in (
        ('claude-code', claude_cli, owner_env(CLAUDE_CONFIG_DIR=claude_dir),
         lambda: claude_state(claude_dir, instance=instance), pathlib.Path(claude_dir) / '.claude.json'),
        ('codex', codex_cli, owner_env(CODEX_HOME=codex_home),
         lambda: codex_state(codex_home, instance=instance), pathlib.Path(codex_home) / 'config.toml'),
        ('agy', agy_cli, owner_env(),
         lambda: agy_state(agy_home, instance=instance), pathlib.Path(agy_home) / 'mcp_config.json'),
    ):
        actions = _registration_actions(agent, cli, instance.mcp_name, adapter_args(instance))
        commands[agent] = {**{action: [*env, *argv] for action, argv in actions.items()},
                           'state': state, 'where': str(path)}
    return commands


def register(*, runner=None, claude_cli='claude', codex_cli='codex', agy_cli='agy', claude_dir=None, codex_home=None,
             agy_dir=None, instance=instances.MAIN, before_command=None) -> list:
    """Register the server: [{agent, before, action, after, detail, where}].

    A managed caller may supply a current-authority check before each independent CLI command.
    Its refusal propagates, preserving partial configuration rather than starting another write.
    Standalone consumers need no activation or administrator dependency.
    """
    runner = runner or (lambda argv: capture(as_owner(argv), timeout=120, stdin=subprocess.DEVNULL))
    out = []
    for agent, c in _commands(claude_cli, codex_cli, str(claude_dir or CLAUDE_HOME), str(codex_home or CODEX_HOME),
                              instance, agy_cli=agy_cli, agy_dir=agy_dir).items():
        before = c['state']()
        row = {'agent': agent, 'before': before, 'where': c['where'], 'detail': ''}
        if before == 'registered':
            row.update(action='kept', after=before)
        elif before == 'unreadable':
            row.update(action='skipped', after=before, detail='the file could not be read; nothing was changed')
        elif before == 'protected':
            row.update(action='skipped', after=before, detail='the existing MCP configuration and policy were preserved')
        else:
            steps = ([c['remove']] if before == 'different' else []) + [c['add']]
            for argv in steps:
                if before_command is not None:
                    before_command()
                rc, text = runner(argv)
                if rc != 0:
                    missing = rc == 127 or 'FileNotFoundError' in text or 'No such file' in text
                    row['detail'] = ('the ' + agent + ' command is not installed' if missing else
                                     (text.strip().splitlines() or ['exit ' + str(rc)])[-1][:200])
                    break
            after = c['state']()
            row.update(after=after, action=('added' if before == 'absent' else 'replaced') if after == 'registered'
                       else 'failed')
        out.append(row)
    return out


def status(claude_dir=None, codex_home=None, managed=None, *, agy_dir=None, instance=instances.MAIN) -> dict:
    return {'claude-code': claude_state(claude_dir, instance=instance), 'codex': codex_state(codex_home, instance=instance),
            'agy': agy_state(agy_dir, instance=instance), 'hermes': hermes_state(managed, instance=instance),
            'server': instances.resolve(instance).mcp_name, 'command': [COMMAND, *adapter_args(instance)]}


def render(rows: list) -> str:
    return '\n'.join('  ' + r['agent'].ljust(12) + ' ' + r['action'] + (' (' + r['detail'] + ')' if r['detail'] else '')
                     for r in rows)
