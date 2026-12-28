#!/usr/bin/env python3
# CE send guard v1
"""Guard git push targets against empty `orca/` branches (#1179) and keep orca-terminal adapters on seat PATH."""
from __future__ import annotations

import os
import pathlib
import re
import shlex
import subprocess
import sys

SOURCE_MARKER = b'#!/usr/bin/env python3\n# CE send guard v1\n'
OPT_OUT = 'OM_OWNER_SESSION'
REAL_ORCA_ENV = 'OM_SEND_GUARD_REAL_ORCA'
ORIG_BASH_ENV = 'OM_SEND_GUARD_ORIG_BASH_ENV'
WRAPPER_DIR = pathlib.Path('/usr/local/lib/om/orca-terminal')
BASH_ENV_SCRIPT = pathlib.Path('/usr/local/lib/om/templates/orca-bash-env.sh')

GIT_GLOBAL_VALUE_OPTS = frozenset((
    '-C', '-c', '--git-dir', '--work-tree', '--namespace', '--config-env', '--exec-path', '--super-prefix',
))
GIT_PUSH_VALUE_OPTS = frozenset((
    '--repo', '--receive-pack', '--exec', '-o', '--push-option',
))


def managed(env: dict[str, str] | os._Environ[str]) -> bool:
    return env.get(OPT_OUT) != '1' and bool(
        env.get('ORCA_TERMINAL_HANDLE')
        or env.get('ORCA_AGENT_SESSION_ID')
        or env.get('ORCA_STRUCTURED_SESSION')
        or env.get('OM_CONTEXT') == 'coding'
        or env.get('CE_CONTEXT') == 'coding'
        or env.get('OM_AGENT_UNIT')
        or env.get('CE_AGENT_UNIT')
    )


def seat_env(
    env: dict[str, str] | os._Environ[str],
    *,
    wrapper_dir: pathlib.Path | str | None = None,
    bash_env: pathlib.Path | str | None = None,
) -> dict[str, str]:
    """Return a copy of env with orca-terminal first on PATH and BASH_ENV set."""
    updated = dict(env)
    wdir = str(WRAPPER_DIR if wrapper_dir is None else wrapper_dir)
    orca_wrapper = str(pathlib.Path(wdir) / 'orca')
    parts = [part for part in updated.get('PATH', '').split(os.pathsep) if part and part != wdir]
    updated['PATH'] = os.pathsep.join([wdir, *parts])
    real_orca = updated.pop(REAL_ORCA_ENV, None)
    if updated.get('ORCA_CLI_COMMAND') == orca_wrapper:
        if real_orca and real_orca != orca_wrapper:
            updated['ORCA_CLI_COMMAND'] = real_orca
        else:
            updated.pop('ORCA_CLI_COMMAND', None)
    bash_env_path = str(BASH_ENV_SCRIPT if bash_env is None else bash_env)
    existing_bash_env = updated.get('BASH_ENV')
    if existing_bash_env and existing_bash_env != bash_env_path:
        updated[ORIG_BASH_ENV] = existing_bash_env
    updated['BASH_ENV'] = bash_env_path
    # Bash skips BASH_ENV when its input is a socket and SHLVL is below 1: it assumes a remote login (#1294).
    if not updated.get('SHLVL', '').isdecimal() or int(updated['SHLVL']) < 1:
        updated['SHLVL'] = '1'
    return updated


def private_lfs(global_args, remote, env):
    """Only allow LFS to send bytes to one proved private GitHub repository."""
    from om_privacy_gh import private, URL, Refused
    def git(*args):
        return subprocess.run(['/usr/bin/git', *global_args, *args], env=env, capture_output=True, text=True)
    try:
        if not remote:
            remote, = git('remote').stdout.splitlines()
        resolved = git('remote', 'get-url', '--push', '--all', '--', remote)
        url, = resolved.stdout.splitlines() if not resolved.returncode else [remote]
        target = re.fullmatch(URL + '/?', url)
        if not target:
            return False
        repo = target[1].removesuffix('.git')
        config = git('config', '--get-regexp', r'^(remote\..+\.lfs(push)?url|lfs\.(push)?url)$')
        if config.returncode not in (0, 1) or any(
                not (m := re.fullmatch(URL + '/?', line.split(' ', 1)[-1])) or m[1].removesuffix('.git') != repo
                for line in config.stdout.splitlines()):
            return False
        # LFS can fall back to the index or HEAD, even without a working tree.
        for source in (git('ls-files', '--cached', '--', ':(top,literal).lfsconfig'),
                       git('ls-tree', '--full-tree', 'HEAD', '--', '.lfsconfig')):
            if source.returncode or source.stdout:
                return False
        bare = git('rev-parse', '--is-bare-repository')
        bare.check_returncode()
        if bare.stdout.strip() != 'true':
            root = git('rev-parse', '--show-toplevel')
            if root.returncode or not root.stdout:
                return False
            try:
                os.lstat(pathlib.Path(root.stdout.removesuffix('\n')) / '.lfsconfig')
                return False
            except FileNotFoundError:
                pass
        return private(delegate(pathlib.Path(__file__), 'gh', env), repo)
    except (ValueError, OSError, subprocess.CalledProcessError, Refused):
        return False


def check_git_args(args: list[str], env=None) -> str | None:
    """Check managed push destinations and arrange inspection before transfer."""
    indexed = iter(enumerate(args, 1))
    for i, subcmd in indexed:
        if subcmd in ('--help', '-h'):
            return None
        if subcmd in GIT_GLOBAL_VALUE_OPTS:
            next(indexed, None)
        elif not subcmd.startswith('-'):
            break
    else:
        return None
    if subcmd != 'push' and env is None:
        return None
    push_args = args[i:]
    if subcmd != 'push':
        builtins = subprocess.run(['/usr/bin/git', '--list-cmds=builtins'], capture_output=True)
        if os.fsencode(subcmd) in builtins.stdout.splitlines():
            return None
        alias = subprocess.run(['/usr/bin/git', *args[:i - 1], 'config', '--get', 'alias.' + subcmd],
                               env=env, capture_output=True)
        if alias.returncode == 0:
            try:
                words = shlex.split(alias.stdout.decode())
            except ValueError:
                words = []
            if not words or os.fsencode(words[0]) not in builtins.stdout.splitlines():
                return 'Cannot verify this Git alias. Write the full git command.'
            subcmd, *fixed = words
            push_args = fixed + push_args
        elif alias.returncode != 1:
            return 'Cannot resolve the Git command. Write the full git command.'
        if subcmd == 'lfs' and push_args and push_args[0] in ('push', 'pre-push'):
            operands = [arg for arg in push_args[1:] if arg != '--all']
            if (not operands or any(arg.startswith('-') for arg in operands)
                    or not private_lfs(args[:i - 1], operands[0], env)):
                return 'Git LFS upload refused because the remote was not proved private.'
        if subcmd != 'push':
            push_args = []

    remote, refspecs = None, []
    items = iter(push_args)
    for arg in items:
        if arg == '--':
            refspecs.extend(items)
            break
        if arg in ('--help', '-h'):
            return None
        if arg == '--repo' or arg.startswith('--repo='):
            remote = next(items, '') if arg == '--repo' else arg.partition('=')[2]
        elif arg in GIT_PUSH_VALUE_OPTS:
            next(items, None)
        elif not arg.startswith('-'):
            refspecs.append(arg)
    if remote is None and refspecs:
        remote = refspecs.pop(0)
    for refspec in refspecs:
        target = refspec.removeprefix('+').split(':', 1)[-1]
        if target == 'om/' or target.endswith('/om/'):
            return 'Refusing git push to an empty om/ branch. Check the branch variable before pushing.'
        if target == 'orca/' or target.endswith('/orca/'):
            return 'Refusing git push to an empty orca/ branch. Check the branch variable before pushing.'
    if env is not None:
        if any(arg.startswith('--no-v') for arg in push_args):
            return 'Managed pushes require the privacy hook. Omit --no-verify.'
        # Add a Git-configured hook alongside the repository hooks. Preserve the original argv.
        hook = shlex.quote(str(pathlib.Path(__file__).with_name('om_privacy_gh.py')))
        settings = {'event': 'pre-push', 'command': '/usr/bin/python3 -I ' + hook, 'enabled': 'true'}
        for key, value in settings.items():
            index = int(env.get('GIT_CONFIG_COUNT', '0'))
            env[f'GIT_CONFIG_KEY_{index}'] = 'hook.om-privacy.' + key
            env[f'GIT_CONFIG_VALUE_{index}'] = value
            env['GIT_CONFIG_COUNT'] = str(index + 1)
        if subcmd != 'push':
            return None
        # Older Git and disabled hook events silently skip configured hooks.
        active = subprocess.run(['/usr/bin/git', *args[:i - 1], 'hook', 'list', 'pre-push'],
                                env=env, capture_output=True, stdin=subprocess.DEVNULL)
        if active.returncode or b'om-privacy' not in active.stdout.splitlines():
            return 'Managed pushes require an enabled Git privacy hook. Check Git version and hook settings.'
        # Git runs sibling hooks even after a refusal. Stop LFS before any of them starts.
        if len(active.stdout.splitlines()) > 1 and not private_lfs(args[:i - 1], remote, env):
            env['GIT_LFS_SKIP_PUSH'] = '1'
    return None


def _is_wrapper_file(path: pathlib.Path) -> bool:
    try:
        if not path.is_file():
            return False
        with path.open('rb') as stream:
            return stream.read(len(SOURCE_MARKER)) == SOURCE_MARKER
    except OSError:
        return False


def usable_delegate(candidate: pathlib.Path, launcher: pathlib.Path) -> bool:
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return False
    try:
        if candidate.samefile(launcher):
            return False
        with candidate.open('rb') as stream:
            return stream.read(len(SOURCE_MARKER)) != SOURCE_MARKER
    except OSError:
        return False


def delegate(launcher: pathlib.Path, name: str, environment: dict[str, str] | os._Environ[str]) -> pathlib.Path:
    if name in ('orca', 'orca-ide'):
        real_orca = environment.get(REAL_ORCA_ENV)
        if real_orca:
            candidate = pathlib.Path(real_orca)
            if usable_delegate(candidate, launcher):
                return candidate
    for directory in environment.get('PATH', '').split(os.pathsep):
        candidate = pathlib.Path(directory or '.') / name
        if usable_delegate(candidate, launcher):
            return candidate
    if name in ('orca', 'orca-ide'):
        cli_cmd = environment.get('ORCA_CLI_COMMAND')
        if cli_cmd:
            candidate = pathlib.Path(cli_cmd)
            if usable_delegate(candidate, launcher):
                return candidate
    raise FileNotFoundError(f'{name} is unavailable beyond the CE send guard wrapper')


def main(tool_name: str | None = None) -> int:
    launcher = pathlib.Path(sys.argv[0]).resolve()
    name = tool_name or pathlib.Path(sys.argv[0]).name
    args = sys.argv[1:]
    try:
        original = delegate(launcher, name, os.environ)
    except OSError as error:
        print(f'{name}: send guard could not locate real {name}: {error}', file=sys.stderr)
        return 127
    exec_env = dict(os.environ)
    if managed(os.environ) and name == 'git':
        reason = check_git_args(args, exec_env)
        if reason:
            print(reason, file=sys.stderr)
            return 2
    if managed(os.environ) and name == 'gh':
        from om_privacy_gh import gh_args, Refused, guarded
        try:
            args = guarded(lambda: gh_args(original, args, exec_env))
        except Refused as error:
            print(error, file=sys.stderr)
            return 2
    if name in ('orca', 'orca-ide'):
        current_cli = exec_env.get('ORCA_CLI_COMMAND')
        if current_cli and _is_wrapper_file(pathlib.Path(current_cli)):
            # Avoid native launcher handoff re-entering this wrapper a second time.
            exec_env['ORCA_CLI_COMMAND'] = str(original)
    try:
        os.execve(str(original), [str(original), *args], exec_env)
    except OSError as error:
        print(f'{name}: send guard could not start {original}: {error}', file=sys.stderr)
        return 126
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
