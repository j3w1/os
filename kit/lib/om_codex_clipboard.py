#!/usr/bin/env python3
# CE Codex terminal clipboard v1
"""Codex clipboard adapter: headless TUI copies use the terminal clipboard.

The virtual display belongs to Orca's server, not its viewer. Hiding that display
from the interactive CLI makes Codex use its bounded OSC 52 fallback. API and
batch commands retain their environment; no authentication or configuration is
changed. The installed adapter delegates dynamically; it never copies an owner tool.
"""
import os
import pathlib
import sys

SOURCE_MARKER=b'#!/usr/bin/env python3\n# CE Codex terminal clipboard v1\n'

NON_INTERACTIVE = frozenset(('exec', 'e', 'review', 'app-server', 'exec-server',
                            'mcp-server', 'mcp', 'plugin', 'login', 'logout',
                            'remote-control', 'completion', 'update', 'doctor',
                            'sandbox', 'debug', 'apply', 'a', 'queue', 'archive',
                            'delete', 'migrate-rollouts', 'unarchive', 'cloud',
                            'features', 'help'))
VALUE_OPTIONS = frozenset(('-c', '--config', '-m', '--model', '-p', '--profile',
                          '-s', '--sandbox', '-a', '--ask-for-approval', '-C', '--cd',
                          '-i', '--image', '--add-dir', '--remote',
                          '--remote-auth-token-env', '--enable', '--disable',
                          '--local-provider'))


def interactive(arguments):
    """Find the subcommand after global options; positional prose remains TUI input."""
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in ('--help', '-h', '--version', '-V'):
            return False
        if argument == '--':
            return True
        if argument in ('-i','--image'):
            # Clap's global image option consumes positional values, including a
            # subcommand-looking filename, until the next option. `exec -i ...`
            # is already classified by the earlier exec token.
            index += 1
            while index < len(arguments) and not arguments[index].startswith('-'):
                index += 1
        elif argument in VALUE_OPTIONS:
            index += 2
        elif argument.startswith('-'):
            index += 1
        else:
            return argument not in NON_INTERACTIVE
    return True


def launch_environment(environment, arguments, cgroup):
    result = dict(environment)
    headless_orca = any('orca-serve.service' in line.split('/') for line in cgroup.splitlines())
    if headless_orca and environment.get('ORCA_TERMINAL_HANDLE') and interactive(arguments):
        for key in ('DISPLAY','WAYLAND_DISPLAY'):
            if key in environment:result['OM_CODEX_SERVER_'+key]=environment[key]
        result.pop('DISPLAY', None)
        result.pop('WAYLAND_DISPLAY', None)
    return result


def delegate(launcher, environment):
    """Find the owner's current Codex beyond the installed clipboard adapter."""
    for directory in environment.get('PATH', '').split(os.pathsep):
        candidate = pathlib.Path(directory or '.') / 'codex'
        if usable_delegate(candidate,launcher):
            return candidate
    raise FileNotFoundError('Codex is unavailable beyond the Orca clipboard launcher')


def usable_delegate(candidate,launcher):
    if not candidate.is_file() or not os.access(candidate,os.X_OK) or candidate.samefile(launcher):
        return False
    with candidate.open('rb') as stream:
        return stream.read(len(SOURCE_MARKER))!=SOURCE_MARKER


def main():
    launcher = pathlib.Path(sys.argv[0]).resolve()
    try:
        original = delegate(launcher, os.environ)
        try:
            cgroup = pathlib.Path('/proc/self/cgroup').read_text()
        except OSError:
            cgroup = ''
        environment = launch_environment(os.environ, sys.argv[1:], cgroup)
        os.execve(original, [str(original), *sys.argv[1:]], environment)
    except OSError as error:
        print('codex: clipboard launcher could not start Codex: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
