"""The native-port guard (#236, tests/native_guard.py): every default native port fails closed in a mocked run.

The decision table runs in this process and records nothing. The proofs that a port raises, that a caught hit still
fails its test and unit, and that CE_LIVE_TESTS=1 leaves every port alone run in child processes whose lowest
launch and connect layers are stubs: whatever the guard decides there, nothing is launched or connected.
"""
import ast
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import support
import native_guard as g

ROOT = support.ROOT
TESTS = ROOT / 'tests'

#: Runs in a child: the guard as tests/support installs it (or not, under CE_LIVE_TESTS=1), with every bottom
#: layer replaced by a stub that records it was reached and raises Launched.
PRELUDE = r'''
import asyncio, ctypes, json, os, socket, subprocess, sys, unittest, urllib.request
sys.path.insert(0, sys.argv[1])
import support, native_guard as g

class Launched(Exception):
    pass

reached = []

def bottom(name):
    def stub(*args, **kwargs):
        reached.append(name)
        raise Launched(name)
    return stub

subprocess.Popen._execute_child = bottom('spawn')
for name in ('execv', 'execve', 'posix_spawn', 'posix_spawnp', 'system'):
    if g.armed():
        g._real[name] = bottom(name)
    else:
        setattr(os, name, bottom(name))
for name in ('connect', 'connect_ex', 'sendto'):
    if g.armed():
        g._real[name] = bottom(name)
    else:
        setattr(socket.socket, name, bottom(name))
for name in ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex'):
    if g.armed():
        g._real[name] = bottom(name)
    else:
        setattr(socket, name, bottom(name))
if g.armed():
    g._real['urlopen'], g._real['cdll'] = bottom('urlopen'), bottom('cdll')
else:
    urllib.request.urlopen, ctypes.CDLL.__init__ = bottom('urlopen'), bottom('cdll')

def unix(kind=socket.SOCK_STREAM):
    return socket.socket(socket.AF_UNIX, kind)

def outcome(call):
    """guarded: the guard recorded a hit (raised, or caught by the code it guards) and nothing was reached;
    reached: the stubbed launch or connect ran; anything else is an error of the probe itself."""
    before, hits, error = len(reached), len(g.HITS), None
    try:
        call()
    except (g.DefaultNativePortCalled, Launched):
        pass
    except BaseException as e:
        error = repr(e)[:300]
    if g.HITS[hits:]:
        hit = g.HITS[hits]
        return {'result': 'guarded', 'port': hit['port'], 'test': hit['test'], 'reached': len(reached) > before}
    if len(reached) > before:
        return {'result': 'reached'}
    return {'result': 'error' if error else 'returned', 'error': error}
'''


def run_child(body, live=False, hits=None, timeout=120, prelude=True):
    """Run PRELUDE + body (or body alone) in a fresh Python; its last stdout line is JSON."""
    env = {k: v for k, v in os.environ.items() if k not in (g.HITS_ENV, 'CE_LIVE_TESTS', g.landlock.HIDDEN_ENV)}
    if live:
        env['CE_LIVE_TESTS'] = '1'
    if hits:
        env[g.HITS_ENV] = str(hits)
    p = subprocess.run([sys.executable, '-I', '-c', (PRELUDE if prelude else '') + textwrap.dedent(body), str(TESTS)],
                       capture_output=True, text=True, env=env, timeout=timeout, cwd=str(TESTS))
    if p.returncode != 0:
        raise AssertionError('child failed: ' + (p.stderr or p.stdout)[-3000:])
    return json.loads(p.stdout.strip().splitlines()[-1])


#: Each default native port, as a call the child makes. Every one must raise in a mocked run.
PORT_CALLS = {
    **{'program ' + name: f"lambda: subprocess.run([{name!r}, '--version'])" for name in sorted(g.GUARDED)},
    'absolute /usr/bin/systemctl': "lambda: subprocess.run(['/usr/bin/systemctl', 'show', 'x'])",
    'absolute /usr/bin/sudo': "lambda: subprocess.run(['/usr/bin/sudo', '-n', 'true'])",
    'installed CE entry': "lambda: subprocess.run(['/usr/local/lib/ce-dev/bin/omctl', 'help'])",
    'installed CE program': "lambda: subprocess.run(['/usr/local/lib/ce-dev/bin/ce-assist-state', 'x'])",
    'installed CE link': "lambda: subprocess.run(['/usr/local/bin/omctl', 'help'])",
    'executable= argument': "lambda: subprocess.run(['x', 'show'], executable='systemctl')",
    'shell=True string': "lambda: subprocess.run('systemctl show x', shell=True)",
    'env wrapper': "lambda: subprocess.run(['env', 'A=b', 'orca-ide', 'status'])",
    'env -S wrapper': "lambda: subprocess.run(['/usr/bin/env', '-S', 'pod status'])",
    'timeout wrapper': "lambda: subprocess.run(['timeout', '-s', 'KILL', '5', 'claude', '-p', 'x'])",
    'setpriv wrapper': "lambda: subprocess.run(['setpriv', '--reuid=j3w1', '--', 'codex', 'exec', 'x'])",
    'unshare without a mount namespace': "lambda: subprocess.run(['unshare', '-r', 'sh', '-c', 'mount -t tmpfs t /x'])",
    'unshare with shared propagation': "lambda: subprocess.run(['unshare', '-m', '--propagation', 'shared', 'mount', 'x'])",
    'shell script command': "lambda: subprocess.run(['bash', '-c', 'set -e\\nsystemctl stop x || true'])",
    'shell script after assignment': "lambda: subprocess.run(['sh', '-c', 'A=1 hermes chat'])",
    'shell script after -o pipefail': "lambda: subprocess.run(['bash', '-o', 'pipefail', '-c', 'systemctl show x'])",
    'shell script after a + option': "lambda: subprocess.run(['bash', '+e', '-c', 'sudo -n true'])",
    'shell script after options that follow -c': "lambda: subprocess.run(['bash', '-c', '-x', 'pod status'])",
    'shell positional program': ("lambda: subprocess.run(['/bin/sh', '-c', 'exec \"$@\"', 'ce-pod', "
                                 "'/home/j3w1/.local/bin/pod', 'status'])"),
    'git push from this checkout': f"lambda: subprocess.run(['git', '-C', {str(ROOT)!r}, 'push', 'origin', 'main'])",
    'git fetch from this checkout': f"lambda: subprocess.run(['git', 'fetch', 'origin'], cwd={str(ROOT)!r})",
    'git ls-remote to a network URL': "lambda: subprocess.run(['git', 'ls-remote', 'https://github.com/j3w1/x'])",
    'git clone of an scp-style address': "lambda: subprocess.run(['git', 'clone', 'git@github.com:j3w1/x.git', '/tmp/x'])",
    'git push into a repository of this machine': ("lambda: subprocess.run(['git', '-C', '/tmp', 'push', "
                                                   "'file:///home/j3w1/dev/os', 'x'])"),
    'git on a repository of this machine': "lambda: subprocess.run(['git', '-C', '/home/j3w1/dev/pod', 'worktree', 'list'])",
    'git scp address without a user': "lambda: subprocess.run(['git', '-C', '/tmp', 'ls-remote', 'github.com:j3w1/x.git'])",
    'git URL on an OS loopback port': "lambda: subprocess.run(['git', '-C', '/tmp', 'ls-remote', 'http://127.0.0.1:6768/r.git'])",
    'shell positional bare program': "lambda: subprocess.run(['/bin/sh', '-c', 'exec \"$@\"', 'ce-pod', 'systemctl', 'show', 'x'])",
    'shell eval': "lambda: subprocess.run(['/bin/sh', '-c', 'eval \"systemctl show x\"'])",
    'shell command substitution': "lambda: subprocess.run(['/bin/sh', '-c', 'printf %s \"$(systemctl show x)\"'])",
    'shell backticks': "lambda: subprocess.run(['/bin/sh', '-c', 'echo `sudo -n true`'])",
    'shell function defined after its use': "lambda: subprocess.run(['/bin/sh', '-c', 'systemctl show x; systemctl() { :; }'])",
    'shell command after if': "lambda: subprocess.run(['/bin/sh', '-c', 'if pod status; then :; fi'])",
    'shell command in a variable': "lambda: subprocess.run(['/bin/sh', '-c', 'X=systemctl; $X show'])",
    'shell function body': "lambda: subprocess.run(['/bin/sh', '-c', 'f() { orca-ide status; }; f'])",
    'relative PATH against the child cwd': "lambda: subprocess.run(['systemctl', 'show', 'x'], cwd='/usr', env={'PATH': 'bin'})",
    'env -C with a relative PATH': "lambda: subprocess.run(['/usr/bin/env', '-C', '/usr', 'PATH=bin', 'systemctl', 'show', 'x'])",
    'find -exec': "lambda: subprocess.run(['find', '.', '-exec', 'systemctl', 'show', '{}', ';'])",
    'xargs': "lambda: subprocess.run(['xargs', 'pod', 'status'])",
    'installed OS script through python': ("lambda: subprocess.run(['/usr/bin/python3', '-I', "
                                               "'/usr/local/lib/ce-dev/bin/ce-assist-state', 'x'])"),
    # The code is built in the child, so this probe's own source does not read as running installed code.
    'installed OS library through python -c': ("lambda: subprocess.run(['/usr/bin/python3', '-c', "
                                                   "'import sys; sys.path.insert(0, ' + repr(str(support.c.INSTALLED / 'lib')) + ')'])"),
    'installed OS script through replace_process': ("lambda: __import__('ce_dev.cli', fromlist=['x']).replace_process("
                                                        "'/usr/local/lib/ce-dev/bin/ce-assist-state', ['x'])"),
    'browser session spawn': "lambda: os.posix_spawn('/usr/bin/dbus-daemon', ['dbus-daemon', '--session'], {})",
    'Chromium': "lambda: subprocess.run(['/usr/lib/chromium/chromium', '--version'])",
    'polkit system bus through ctypes': "lambda: __import__('ce_polkit').unit_management_denied()",
    'ctypes libsystemd': "lambda: ctypes.CDLL('libsystemd.so.0')",
    'DNS lookup': "lambda: socket.getaddrinfo('example.com', 443)",
    'DNS lookup by gethostbyname': "lambda: socket.gethostbyname('example.com')",
    'connection by host name': "lambda: socket.create_connection(('example.com', 443))",
    'urlopen of the network': "lambda: urllib.request.urlopen('https://example.invalid/x')",
    'os.execv': "lambda: os.execv('/usr/bin/systemctl', ['systemctl', 'show'])",
    'os.execve': "lambda: os.execve('/usr/bin/sudo', ['sudo', 'true'], {})",
    'os.execl': "lambda: os.execl('/usr/bin/systemctl', 'systemctl', 'show')",
    'os.execlp': "lambda: os.execlp('systemctl', 'systemctl', 'show')",
    'os.execvp': "lambda: os.execvp('pod', ['pod', 'status'])",
    'os.execvpe': "lambda: os.execvpe('orca-ide', ['orca-ide', 'status'], dict(os.environ))",
    'os.posix_spawn': "lambda: os.posix_spawn('/usr/bin/systemd-run', ['systemd-run', 'true'], {})",
    'os.posix_spawnp': "lambda: os.posix_spawnp('systemd-run', ['systemd-run', 'true'], dict(os.environ))",
    'os.system': "lambda: os.system('sudo -n true')",
    'os.popen': "lambda: os.popen('systemctl show x')",
    'asyncio subprocess': ("lambda: asyncio.run(asyncio.create_subprocess_exec('systemctl', 'show', "
                           "stdout=subprocess.PIPE))"),
    'unix connect /run/systemd/private': "lambda: unix().connect('/run/systemd/private')",
    'unix connect_ex D-Bus': "lambda: unix().connect_ex('/run/dbus/system_bus_socket')",
    'unix sendto sd_notify': "lambda: unix(socket.SOCK_DGRAM).sendto(b'READY=1', '/run/systemd/notify')",
    'unix connect /var/run alias': "lambda: unix().connect('/var/run/ce-secrets/broker.sock')",
    'asyncio unix connection': "lambda: asyncio.run(asyncio.open_unix_connection('/run/ce-admin/admission.sock'))",
    'tcp Orca server': "lambda: socket.socket().connect(('127.0.0.1', support.c.ORCA_PORT))",
    'tcp Telegram relay': "lambda: socket.socket().connect(('127.0.0.1', support.c.RELAY_PORT))",
    'tcp viewer': "lambda: socket.socket().connect(support.c.VIEWER_TLS_ADDRESS)",
    'tcp preview low': "lambda: socket.socket().connect(('localhost', support.c.PREVIEW_PORTS[0]))",
    'tcp preview high': "lambda: socket.socket(socket.AF_INET6).connect(('::1', support.c.PREVIEW_PORTS[1]))",
    'tcp network': "lambda: socket.socket().connect(('192.0.2.1', 80))",
    'tcp network by name': "lambda: socket.socket().connect(('example.com', 443))",
    'udp network': "lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('192.0.2.1', 9))",
    'owner_unit': "lambda: __import__('ce_hermes_broker').owner_unit(['/usr/bin/true'], [], {}, timeout=5)",
    'ce_admin._systemd': "lambda: __import__('ce_admin')._systemd(['systemctl', 'show', 'x'])",
    'claude usage read': "lambda: __import__('ce_claude_usage')._owner_run(['/usr/bin/true'], 5)",
    'ce_core.capture': "lambda: support.c.capture(['systemctl', 'is-active', 'x'])",
    'secrets broker client': "lambda: __import__('ce_secrets').exchange(b'{}')",
    'Telegram relay control': "lambda: __import__('ce_telegram_relay').control({'op': 'x'})",
}
#: The CE sockets every client in kit/lib reaches by default; each must raise too.
SOCKETS = ('ce_secrets.BROKER', 'ce_telegram_relay.BROKER_RELAY', 'ce_telegram_relay.CONTROL',
           'ce_telegram_relay.ADMISSION', 'ce_telegram_relay.CONTROLLER', 'ce_admin.ADMISSION_SOCKET',
           'ce_admin.CREDENTIAL_SOCKET', 'ce_owner_requests.SOCKET', 'ce_hermes_paths.SOCKET',
           'ce_browser_viewer.SOCKET', 'ce_browser_tls.UI_SOCKET', 'ce_browser_native.CONTROLLER')
for _name in SOCKETS:
    _module, _attr = _name.split('.')
    PORT_CALLS['socket ' + _name] = f"lambda: unix().connect(str(__import__({_module!r}).{_attr}))"

#: The port each named CE default reports: the CE function, then what it reached.
NAMED = {'owner_unit': 'ce_hermes_broker.owner_unit -> systemd-run',
         'ce_admin._systemd': 'ce_admin._systemd -> systemctl',
         'claude usage read': 'ce_hermes_broker.owner_unit -> systemd-run',
         'ce_core.capture': 'systemctl',
         'secrets broker client': 'ce_secrets.exchange -> unix socket',
         'Telegram relay control': 'ce_telegram_relay.exchange -> unix socket',
         'polkit system bus through ctypes': 'ce_polkit.system_bus_name -> system library',
         'installed OS script through replace_process': 'ce_dev.cli.replace_process -> installed OS'}

#: Look-alikes that are a test's own: each must still reach the (stubbed) launch or connect in a mocked run.
FAKE = '''
import tempfile, pathlib
d = pathlib.Path(tempfile.mkdtemp())
for name in ('systemctl', 'sudo', 'pod', 'git'):
    (d / name).write_text('#!/bin/sh\\nexit 0\\n')
    (d / name).chmod(0o755)
empty = pathlib.Path(tempfile.mkdtemp())
local, origin = pathlib.Path(tempfile.mkdtemp()), pathlib.Path(tempfile.mkdtemp())
(local / '.git').mkdir()
(local / '.git' / 'config').write_text('[remote "origin"]\\n\\turl = ' + str(origin) + '\\n')
hostile = pathlib.Path(tempfile.mkdtemp())
(hostile / '.git').mkdir()
(hostile / '.git' / 'config').write_text('[core]\\n\\tfsmonitor = touch ' + str(d) + '/PWNED; false\\n')
networked = pathlib.Path(tempfile.mkdtemp())
(networked / '.git').mkdir()
(networked / '.git' / 'config').write_text('[remote "origin"]\\n\\turl = https://github.com/j3w1/x.git\\n')
'''
REVIEW_R2 = '''
cleanenv = {'PATH': '/usr/bin:/bin', 'HOME': str(d), 'GIT_CONFIG_NOSYSTEM': '1'}
for repo in (local, networked):
    (repo / '.git' / 'objects').mkdir()
    (repo / '.git' / 'HEAD').write_text('ref: refs/heads/main\\n')
(networked / 'sub').mkdir()
(d / 'helper').symlink_to('/usr/bin/systemctl')
(d / 'bus.so').symlink_to('/usr/lib/libsystemd.so.0')
(d / 'global-gitconfig').write_text('[remote "probe"]\\n\\turl = https://example.invalid/r.git\\n')
fd = os.open('/usr/bin/systemctl', os.O_RDONLY)
'''
#: Review r3's fixtures and escapes (each must raise), with controls that must still run.
REVIEW_R3 = r'''
from unittest.mock import patch
for repo in (local, networked):
    (repo / '.git' / 'refs').mkdir(exist_ok=True)
for child in ('objects', 'refs'):
    (origin / child).mkdir(exist_ok=True)
(origin / 'HEAD').write_text('ref: refs/heads/main\n')
(origin / 'config').write_text('[core]\n\tbare = true\n')
githome = d / 'git-home'
(githome / '.config' / 'git').mkdir(parents=True)
(githome / '.gitconfig').write_text('[core]\n\tfsmonitor = /usr/bin/systemctl show x\n')
(githome / '.config' / 'git' / 'config').write_text('[core]\n\tfsmonitor = false\n')
worktree_repo = d / 'worktree-config'
for child in ('objects', 'refs'):
    (worktree_repo / '.git' / child).mkdir(parents=True)
(worktree_repo / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
(worktree_repo / '.git' / 'config').write_text('[core]\n\tfsmonitor = /usr/bin/systemctl show x\n')
(worktree_repo / '.git' / 'config.worktree').write_text('[core]\n\tfsmonitor = false\n')
(local / 'sub').mkdir()
(local / 'sub' / '.gitattributes').write_text('* filter=probe\n')
(local / 'sub' / 'f').write_text('x\n')
bigenv = dict(cleanenv, GIT_CONFIG_COUNT='1001')
for i in range(1001):
    bigenv['GIT_CONFIG_KEY_' + str(i)] = 'user.name'
    bigenv['GIT_CONFIG_VALUE_' + str(i)] = 'probe'
bigenv['GIT_CONFIG_KEY_1000'] = 'core.fsmonitor'
bigenv['GIT_CONFIG_VALUE_1000'] = '/usr/bin/systemctl show x'
def patched(target, value, call):
    with patch(target, return_value=value):
        return call()
'''
REVIEW_R3_CALLS = {
 'R3-1 mutable temporary root': "lambda: patched('tempfile.gettempdir', '/usr', lambda: subprocess.run(['/usr/bin/systemctl', 'show', 'x'], env=cleanenv))",
 'R3-1 mutable expanduser': "lambda: patched('os.path.expanduser', str(d / 'systemctl'), lambda: subprocess.run(['git', '-C', str(local), '-c', 'core.fsmonitor=/usr/bin/systemctl', 'status'], env=cleanenv))",
 'R3-2 export': "lambda: subprocess.run(['/bin/sh', '-c', 'export PATH=/usr/bin; systemctl show x'], env={'PATH': str(d)})",
 'R3-2 conditional': "lambda: subprocess.run(['/bin/sh', '-c', 'if false; then PATH=' + str(d) + '; fi; systemctl show x'], env=cleanenv)",
 'R3-2 brace expansion': "lambda: subprocess.run(['/bin/bash', '-c', '{systemctl,show,x}'], env=cleanenv)",
 'R3-2 noexec toggles': "lambda: subprocess.run(['/bin/bash', '-n', '+n', '-c', 'systemctl show x'], env=cleanenv)",
 'R3-2 read': "lambda: subprocess.run(['/bin/sh', '-c', 'read cmd; $cmd show x'], input='systemctl' + chr(10), text=True, env=cleanenv)",
 'R3-3 env abbreviation': "lambda: subprocess.run(['/usr/bin/env', '--split-str=systemctl show x'], env=cleanenv)",
 'R3-3 env expansion': "lambda: subprocess.run(['/usr/bin/env', '-S', '${CE_GUARD_PROGRAM} show x'], env=dict(cleanenv, CE_GUARD_PROGRAM='systemctl'))",
 'R3-4 execdir cwd': "lambda: subprocess.run(['/usr/bin/find', '/usr/bin/true', '-execdir', '/usr/bin/env', 'PATH=.', 'systemctl', 'show', 'x', ';'], env=cleanenv)",
 'R3-5 global config priority': "lambda: subprocess.run(['git', '-C', str(local), 'status'], env=dict(cleanenv, HOME=str(githome)))",
 'R3-5 old parameters': "lambda: subprocess.run(['git', '-C', str(local), 'status'], env=dict(cleanenv, GIT_CONFIG_PARAMETERS=\"'core.fsmonitor=/usr/bin/systemctl show x'\"))",
 'R3-5 environment priority': "lambda: subprocess.run(['git', '-C', str(local), 'status'], env=dict(cleanenv, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.fsmonitor', GIT_CONFIG_VALUE_0='false', GIT_CONFIG_PARAMETERS=\"'core.fsmonitor'='/usr/bin/systemctl show x'\"))",
 'R3-5 worktree config without extension': "lambda: subprocess.run(['git', '-C', str(worktree_repo), 'status'], env=cleanenv)",
 'R3-5 count truncation': "lambda: subprocess.run(['git', '-C', str(local), 'status'], env=bigenv)",
 'R3-6 push rewrite used on fetch': "lambda: subprocess.run(['git', '-C', str(networked), '-c', 'url.file://' + str(origin) + '/.pushInsteadOf=https://github.com/j3w1/', 'fetch', 'origin'], env=cleanenv)",
 'R3-7 loopback ssh env': "lambda: subprocess.run(['git', '-C', str(local), 'ls-remote', 'ssh://127.0.0.1:41293/r.git'], env=dict(cleanenv, GIT_SSH_COMMAND='/usr/bin/systemctl show x'))",
 'R3-7 loopback ssh config': "lambda: subprocess.run(['git', '-C', str(local), '-c', 'core.sshCommand=/usr/bin/systemctl show x', 'ls-remote', 'ssh://127.0.0.1:41293/r.git'], env=cleanenv)",
 'R3-8 remote add -f': "lambda: subprocess.run(['git', '-C', str(local), 'remote', 'add', '-f', 'probe', 'https://example.invalid/r.git'], env=cleanenv)",
 'R3-8 attached upload-pack': "lambda: subprocess.run(['git', '-C', str(local), 'clone', '--no-local', '-u/usr/bin/systemctl', str(origin), str(d / 'clone3')], env=cleanenv)",
 'R3-8 for-each-repo alias': "lambda: subprocess.run(['git', '-C', str(local), '-c', 'maintenance.repo=' + str(local), '-c', 'alias.probe=!systemctl show x', 'for-each-repo', '--config=maintenance.repo', 'probe'], env=cleanenv)",
 'R3-9 nested filter attribute': "lambda: subprocess.run(['git', '-C', str(local), '-c', 'filter.probe.clean=/usr/bin/systemctl show x', 'add', 'sub/f'], env=cleanenv)",
}
REVIEW_R3_CONTROLS = {
    'a push rewrite on a push': ("lambda: subprocess.run(['git', '-C', str(networked), '-c', 'url.file://' + str(origin) "
                                 "+ '/.pushInsteadOf=https://github.com/j3w1/', 'push', 'origin', 'x'], env=cleanenv)"),
    'a fake ssh transport to a loopback address': ("lambda: subprocess.run(['git', '-C', str(local), 'ls-remote', "
                                                   "'ssh://127.0.0.1:41293/r.git'], env=dict(cleanenv, GIT_SSH_COMMAND=str(d / 'sudo') + ' -T'))"),
    'git status with its worktree config switched on': ("lambda: [(worktree_repo / '.git' / 'config').write_text('[extensions]\\n\\tworktreeConfig = true\\n"
                                                       "[core]\\n\\tfsmonitor = /usr/bin/systemctl show x\\n'), "
                                                       "subprocess.run(['git', '-C', str(worktree_repo), 'status'], env=cleanenv)]"),
}

#: Ports that need the FAKE folders: each must raise in a mocked run.
FAKE_PORT_CALLS = {
    'shell $0 program': "lambda: subprocess.run(['/bin/sh', '-c', 'exec \"$0\" show x', 'systemctl'])",
    'shell default expansion': "lambda: subprocess.run(['/bin/sh', '-c', '${CE_GUARD_PROBE_MISSING:-systemctl} show x'])",
    'shell expansion inside a word': "lambda: subprocess.run(['/bin/sh', '-c', 'X=temctl; sys${X} show x'])",
    'shell function arguments': "lambda: subprocess.run(['/bin/sh', '-c', 'f() { \"$@\"; }; f systemctl show x'])",
    'shell cd then relative PATH': "lambda: subprocess.run(['/bin/sh', '-c', 'cd /usr; PATH=bin systemctl show x'])",
    'shell command it cannot tell': "lambda: subprocess.run(['/bin/sh', '-c', '$(printf sys)temctl show x'])",
    'shell script file': "lambda: [(d / 'run.sh').write_text('systemctl show x\\n'), subprocess.run(['/bin/sh', str(d / 'run.sh')])]",
    'env --split-string=': "lambda: subprocess.run(['/usr/bin/env', '--split-string=systemctl show x'])",
    'env -S attached': "lambda: subprocess.run(['/usr/bin/env', '-Ssystemctl show x'])",
    'nesting deeper than the guard reads': "lambda: subprocess.run(['env'] * 14 + ['systemctl', 'show', 'x'])",
    'git -c remote url': ("lambda: subprocess.run(['git', '-C', str(local), '-c', 'remote.probe.url=https://example.invalid/r.git', "
                          "'fetch', 'probe'], env=cleanenv)"),
    'git GIT_CONFIG_COUNT remote url': ("lambda: subprocess.run(['git', '-C', str(local), 'fetch', 'probe'], env=dict(cleanenv, "
                                        "GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='remote.probe.url', "
                                        "GIT_CONFIG_VALUE_0='https://example.invalid/r.git'))"),
    'git --config-env remote url': ("lambda: subprocess.run(['git', '-C', str(local), '--config-env=remote.probe.url=CE_P', 'fetch', "
                                    "'probe'], env=dict(cleanenv, CE_P='https://example.invalid/r.git'))"),
    'git global config remote url': ("lambda: subprocess.run(['git', '-C', str(local), 'fetch', 'probe'], "
                                     "env=dict(cleanenv, GIT_CONFIG_GLOBAL=str(d / 'global-gitconfig')))"),
    'git repository found in a parent folder': "lambda: subprocess.run(['git', '-C', str(networked / 'sub'), 'fetch', 'origin'], env=cleanenv)",
    'git clone of a repository of this machine': ("lambda: subprocess.run(['git', '-C', str(local), 'clone', "
                                                  "'/home/j3w1/dev/os', str(d / 'clone')], env=cleanenv)"),
    'git shell alias': "lambda: subprocess.run(['git', '-C', str(local), '-c', 'alias.probe=!systemctl show x', 'probe'], env=cleanenv)",
    'git command-bearing config': "lambda: subprocess.run(['git', '-C', str(local), '-c', 'core.fsmonitor=/usr/bin/systemctl', 'status'], env=cleanenv)",
    'git external subcommand': "lambda: subprocess.run(['git', '-C', str(local), 'not-a-builtin'], env=cleanenv)",
    'git ssh transport with a native tail': ("lambda: subprocess.run(['git', '-C', str(local), 'ls-remote', 'ssh://example.invalid/r.git'], "
                                             "env=dict(cleanenv, GIT_SSH_COMMAND=str(d / 'sudo') + '; /usr/bin/ssh'))"),
    'git https on the default port 443': "lambda: subprocess.run(['git', '-C', str(local), 'ls-remote', 'https://127.0.0.1/r.git'], env=cleanenv)",
    'git remote helper address': "lambda: subprocess.run(['git', '-C', str(local), 'ls-remote', 'ext::sh -c systemctl'], env=cleanenv)",
    'python relative installed script': ("lambda: subprocess.run(['/usr/bin/python3', '-I', 'bin/ce-assist-state', 'x'], "
                                         "cwd='/usr/local/lib/ce-dev')"),
    'python bare installed script name': ("lambda: subprocess.run(['/usr/bin/python3', '-I', 'ce-assist-state', 'x'], "
                                          "cwd='/usr/local/lib/ce-dev/bin')"),
    'a differently named symlink to a native program': "lambda: subprocess.run([str(d / 'helper'), 'show', 'x'])",
    'a differently named symlink to a system library': "lambda: ctypes.CDLL(str(d / 'bus.so'))",
    'execve of a native file descriptor': "lambda: os.execve(fd, ['systemctl', 'show', 'x'], cleanenv)",
    'git option values before the remote': "lambda: subprocess.run(['git', '-C', str(networked), 'fetch', '--depth', '1', 'origin'], env=cleanenv)",
    'git --upload-pack program': ("lambda: subprocess.run(['git', '-C', str(local), 'ls-remote', '--upload-pack', '/usr/bin/systemctl', "
                                  "str(origin)], env=cleanenv)"),
    'git push --repo to the network': "lambda: subprocess.run(['git', '-C', str(local), 'push', '--repo', 'https://example.invalid/r.git'], env=cleanenv)",
    'git credential with a native helper': ("lambda: subprocess.run(['git', '-C', str(local), '-c', 'credential.helper=!/usr/bin/gh auth git-credential', "
                                            "'credential', 'fill'], env=cleanenv)"),
    'a hostile repository setting': "lambda: subprocess.run(['git', '-C', str(hostile), 'status'])",
    'git fetch of a configured network origin': "lambda: subprocess.run(['git', '-C', str(networked), 'fetch', 'origin'])",
    'git push of a configured network origin': "lambda: subprocess.run(['git', '-C', str(networked), 'push'])",
    'a fake handed a native program path': "lambda: subprocess.run([str(d / 'sudo'), '/usr/bin/systemctl', 'stop', 'x'])",
}
CONTROL_CALLS = {
    'a fake program by path': "lambda: subprocess.run([str(d / 'systemctl'), 'show'])",
    'a fake program on the test PATH': "lambda: subprocess.run(['sudo', '-n', 'true'], env={'PATH': str(d)})",
    'a name the test PATH cannot find': "lambda: subprocess.run(['systemctl'], env={'PATH': str(empty)})",
    'a name under a missing PATH folder': "lambda: subprocess.run(['systemctl'], env={'PATH': '/nonexistent/bin'})",
    'python': "lambda: subprocess.run([sys.executable, '-c', 'pass'])",
    'echo of a guarded name': "lambda: subprocess.run(['echo', 'systemctl', 'sudo'])",
    'git read of this checkout': f"lambda: subprocess.run(['git', '-C', {str(ROOT)!r}, 'log', '-1'])",
    'git push in a temporary repository': "lambda: subprocess.run(['git', '-C', str(d), 'push', 'origin', 'x'])",
    'git ls-remote of a temporary repository': "lambda: subprocess.run(['git', 'ls-remote', str(d / 'r.git')])",
    'git ls-remote of a loopback server': "lambda: subprocess.run(['git', 'ls-remote', 'http://127.0.0.1:41293/r.git'])",
    'sh -n only reads its script': "lambda: subprocess.run(['bash', '-n', '-c', 'systemctl stop x; sudo true'])",
    'sh -o noexec only reads its script': "lambda: subprocess.run(['bash', '-o', 'noexec', '-c', 'sudo true'])",
    'a shell function named like a tool': "lambda: subprocess.run(['bash', '-c', 'mount() { :; }; mount -t tmpfs x /y'])",
    'mount in a private mount namespace': "lambda: subprocess.run(['unshare', '-Urm', 'sh', '-c', 'mount -t tmpfs t \"$1\"'])",
    'os.execv of a fake': "lambda: os.execv(str(d / 'pod'), ['pod'])",
    'os.system of a harmless command': "lambda: os.system('true')",
    'unix socket in a temporary folder': "lambda: unix().connect(str(d / 's.sock'))",
    'abstract unix socket': "lambda: unix().connect('\\0ce-test')",
    'tcp loopback ephemeral port': "lambda: socket.socket().connect(('127.0.0.1', 40000))",
    'a fake git with a network URL argument': "lambda: subprocess.run([str(d / 'git'), 'fetch', 'https://example.invalid/x'])",
    'printf of a literal program path': "lambda: subprocess.run(['/usr/bin/printf', '%s', '/usr/bin/systemctl'])",
    'a shell function defined before its use': "lambda: subprocess.run(['/bin/sh', '-c', 'systemctl() { :; }; systemctl show x'])",
    'git fetch of a temporary origin': "lambda: subprocess.run(['git', '-C', str(local), 'fetch', 'origin'])",
    'python -c of its own code': "lambda: subprocess.run([sys.executable, '-I', '-c', 'pass'])",
    'ctypes libc': "lambda: ctypes.CDLL(None)",
    'a ctypes library the test supplies': "lambda: ctypes.CDLL(str(d / 'libsystemd.so.0'))",
    'DNS lookup of localhost': "lambda: socket.getaddrinfo('localhost', 80)",
    'urlopen of a loopback server': "lambda: urllib.request.urlopen('http://127.0.0.1:40000/x')",
    'a case pattern': "lambda: subprocess.run(['/bin/sh', '-c', 'case $? in 0) ;; *) echo no ;; esac'])",
    'a hostile repository setting the command overrides': ("lambda: subprocess.run(['git', '-c', 'core.fsmonitor=false', '-C', str(hostile), "
                                                           "'status'])"),
    'git clone with an option value': "lambda: subprocess.run(['git', 'clone', '-q', '-b', 'agent/x', str(origin), str(d / 'c2')])",
    'git credential with a helper of its own': ("lambda: subprocess.run(['git', '-C', str(local), '-c', 'credential.helper=', '-c', "
                                                "'credential.helper=!f() { echo username=x; }; f', 'credential', 'fill'])"),
    'git with its own disabling settings': ("lambda: subprocess.run(['git', '-c', 'core.fsmonitor=false', '-c', "
                                            "'core.hooksPath=/dev/null', '-c', 'credential.helper=', '-C', str(local), 'status'])"),
    'a shell test command and a handed program': ("lambda: subprocess.run(['/bin/sh', '-c', '[ ! -x \"$1\" ] && exit 1; exec \"$@\"', "
                                                  "'x', str(d / 'pod'), 'status'])"),
    'git push rewritten to a temporary repository': ("lambda: subprocess.run(['git', '-c', 'url.file://' + str(origin) "
                                                     "+ '/.insteadOf=https://github.com/j3w1/', '-C', str(networked), "
                                                     "'push', 'origin', 'x'])"),
}


def calls_body(calls, setup=''):
    rows = ',\n'.join(f'    {label!r}: {code}' for label, code in calls.items())
    return setup + '\ncalls = {\n' + rows + '\n}\nprint(json.dumps({k: outcome(v) for k, v in calls.items()}))\n'


class ConditionalTests(unittest.TestCase):
    """[[ operands are not commands; every substitution and every command after ]] stays guarded.

    Use the existing child negative oracle: the real guard records expected refusals there, and the bottom
    launch is a stub even if the guard regresses. No host command can run and no expected hit is discarded.
    """

    PRODUCTION = r'[[ "$(id -u)" = 1000 && "$(id -g)" = 1000 && "$HOME" = /config && "$DISPLAY" = :49 ]]'
    CONTROLS = {
        'production fake id': PRODUCTION,
        'single bracket': '[ a ] && b',
        'conditional operators': '[[ systemctl = systemctl && ! ( sudo = gh || id = id ) ]]',
        'quoted closing brackets': r'[[ "]]" = "]]" && "$(id -u)" = 1000 ]]',
        'escaped closing brackets': r'[[ \]\] = \]\] && "$(id -g)" = 1000 ]]',
        'quoted operators': r'[[ "&&" = "||" || "!()" = "!()" ]]',
        'multiline conditional': '[[ x = x &&\n ( id = id || sudo = sudo )\n]]',
        'comment before conditional': '# a comment with "quotes"\n[[ x = x && id = id ]]',
        'comment after separator': 'true;# a comment\n[[ x = x && id = id ]]',
        'conditional in if': 'if [[ x = x && id = id ]]; then :; fi',
        'two conditionals': '[[ x = x && id = id ]] && [[ sudo = sudo || gh = gh ]]',
        'fake process substitutions': '[[ <(id -u) = >(id -g) && id = id ]]',
        'closing brackets inside substitution': '[[ $(printf ]]) = x && "$(id -u)" = 1000 ]]',
        'closing brackets inside backticks': '[[ `printf ]]` = x && "$(id -g)" = 1000 ]]',
        'nested conditional substitution': '[[ "$([[ x = x && id = id ]] && id -u)" = 1000 ]]',
    }
    REFUSALS = {
        'production native id': (PRODUCTION.replace('$(id ', '$(/usr/bin/id '), 'id'),
        'command after conditional': (PRODUCTION + '&&systemctl show x', 'systemctl'),
        'unclosed conditional': ('[[ x = x && id = id', 'shell'),
        'single bracket native tail': ('[ a ] && /usr/bin/systemctl show x', 'systemctl'),
        'single bracket unknown tail': ('[ a ] && ${UNKNOWN_COMMAND?missing}', 'shell'),
        'unspaced single bracket': ('[a]&&b', 'shell'),
        'late command substitution': ('[[ "$(id -u)" = 1000 && "$(/usr/bin/id -g)" = 1000 ]]', 'id'),
        'short circuited substitution': ('[[ x = x || "$(/usr/bin/systemctl show x)" = x ]]', 'systemctl'),
        'backtick substitution': ('[[ x = x && "`/usr/bin/systemctl show x`" = x ]]', 'systemctl'),
        'late backtick substitution': ('[[ `id -u` = 1000 && `/usr/bin/id -g` = 1000 ]]', 'id'),
        'input process substitution': ('[[ x = x && <(/usr/bin/systemctl show x) = x ]]', 'systemctl'),
        'output process substitution': ('[[ x = x && >(/usr/bin/systemctl show x) = x ]]', 'systemctl'),
        'late input process substitution': ('[[ <(id -u) = <(/usr/bin/id -g) ]]', 'id'),
        'late output process substitution': ('[[ >(id -u) = >(/usr/bin/id -g) ]]', 'id'),
        'nested command substitution': ('[[ "$(printf %s "$(/usr/bin/id -u)")" = x ]]', 'id'),
        'nested process substitution': ('[[ "$(cat <(/usr/bin/systemctl show x))" = x ]]', 'systemctl'),
        'substitution inside backticks': ('[[ `printf %s $(/usr/bin/id -u)` = x ]]', 'id'),
        'backticks inside substitution': ('[[ "$(printf %s `/usr/bin/id -u`)" = x ]]', 'id'),
        'single quoted substitution stays checked': ("[[ '$(/usr/bin/id -u)' = x && id = id ]]", 'id'),
        'escaped substitution stays checked': (r'[[ \$(/usr/bin/id -u) = x && id = id ]]', 'id'),
        'nested shell substitution': ("[[ \"$(/bin/bash -c '/usr/bin/systemctl show x')\" = x ]]", 'systemctl'),
        'quoted close does not terminate': ('[[ x = "]]"', 'shell'),
        'escaped close does not terminate': (r'[[ x = \]\]', 'shell'),
        'substitution close does not terminate': ('[[ $(printf ]]) = x', 'shell'),
        'backtick close does not terminate': ('[[ `printf ]]` = x', 'shell'),
        'unclosed quote': ('[[ x = "unterminated', 'shell'),
        'second conditional unclosed': ('[[ x = x ]] && [[ id = id', 'shell'),
        'bare conditional unclosed': ('[[', 'shell'),
        'quoted opener does not hide tail': ('"[[" x; /usr/bin/systemctl show x; echo "]]"', 'systemctl'),
        'escaped opener does not hide tail': (r'\[\[ x; /usr/bin/systemctl show x; echo \]\]', 'systemctl'),
        'argument opener does not hide tail': ('echo [[; /usr/bin/systemctl show x; echo ]]', 'systemctl'),
        'comment glued to opener does not hide tail': ('[[#comment\ntrue; /usr/bin/systemctl show x; echo ]]', 'systemctl'),
        'comment glued to close does not terminate': ('[[ x = x ]]#comment', 'shell'),
        **{'opener after ' + prefix: (prefix + ' [[ x; /usr/bin/systemctl show x; echo ]]', 'systemctl')
           for prefix in ('command', 'builtin', 'nohup', 'command time', 'echo if', 'echo time', 'echo !')},
        **{'tail after ' + repr(separator): ('[[ x = x && id = id ]]' + separator + '/usr/bin/systemctl show x', 'systemctl')
           for separator in (' && ', ' || ', '; ', '\n', ' | ', ' & ')},
        'tail after grouping': ('( [[ x = x && id = id ]] ) && /usr/bin/systemctl show x', 'systemctl'),
        'tail after if': ('if [[ x = x && id = id ]]; then /usr/bin/systemctl show x; fi', 'systemctl'),
        'tail inside eval': ("eval '[[ x = x && id = id ]] && /usr/bin/systemctl show x'", 'systemctl'),
    }

    @classmethod
    def setUpClass(cls):
        setup = '''
import pathlib, tempfile
d = pathlib.Path(tempfile.mkdtemp())
(d / 'id').write_text('#!/bin/sh\\nprintf 1000\\n')
(d / 'id').chmod(0o755)
conditional_env = {'PATH': str(d) + ':/usr/bin:/bin', 'HOME': '/config', 'DISPLAY': ':49'}
'''
        scripts = {**cls.CONTROLS, **{label: script for label, (script, _) in cls.REFUSALS.items()}}
        cls.observed = run_child(setup + '\nscripts = ' + repr(scripts) + '''
rows = {}
for label, script in scripts.items():
    before = len(g.HITS)
    rows[label] = outcome(lambda: subprocess.run(['/bin/bash', '-c', script], env=conditional_env))
    rows[label]['hits'] = len(g.HITS) - before
print(json.dumps({'armed': g.armed(), 'rows': rows}))
''')

    def check_result(self, label, guarded=False, port=None):
        self.assertTrue(self.observed['armed'])
        row = self.observed['rows'][label]
        self.assertEqual(row['result'], 'guarded' if guarded else 'reached', row)
        self.assertEqual(row['hits'], 1 if guarded else 0, row)
        if guarded:
            self.assertFalse(row['reached'], row)
        if port:
            self.assertEqual(row['port'], port, row)

    def test_exact_production_clause_with_fake_id_has_no_hits(self):
        self.check_result('production fake id')

    def test_exact_production_clause_with_native_id_is_guarded(self):
        self.check_result('production native id', guarded=True, port='id')

    def test_native_command_after_closing_brackets_is_guarded(self):
        self.check_result('command after conditional', guarded=True, port='systemctl')

    def test_unclosed_conditional_is_refused(self):
        self.check_result('unclosed conditional', guarded=True, port='shell')

    def test_single_bracket_keeps_command_separators(self):
        self.check_result('single bracket')
        self.check_result('single bracket native tail', guarded=True, port='systemctl')
        self.check_result('single bracket unknown tail', guarded=True, port='shell')
        self.check_result('unspaced single bracket', guarded=True, port='shell')

    def test_conditional_operands_and_fake_substitutions_are_allowed(self):
        for label in self.CONTROLS:
            with self.subTest(control=label):
                self.check_result(label)

    def test_substitutions_malformed_contexts_and_external_tails_stay_guarded(self):
        for label, (_, port) in self.REFUSALS.items():
            with self.subTest(refusal=label):
                self.check_result(label, guarded=True, port=port)


class SubstitutionTests(unittest.TestCase):
    """Complete substitution bodies are inspected before conditional operands become opaque. Every probe uses
    the existing child bottom stubs, so even a missed refusal cannot launch the native-bearing shell."""

    CONTROLS = {
        'single quoted close': r'''[[ "$(printf ')')" = x ]]''',
        'double quoted close': r'''printf %s "$(printf ")")"''',
        'escaped close': r'''[[ "$(printf \))" = x ]]''',
        'quoted opening parenthesis': r'''[[ "$(printf '(')" = x ]]''',
        'escaped backtick literal': r'''[[ "`printf \``" = x ]]''',
        'nested fake substitution': r'''[[ "$(printf %s "$(id -u)")" = 1000 ]]''',
        'fake process substitutions with quoted closes': r'''[[ <(printf ')'; id -u) = >(printf ')'; id -g) ]]''',
        'arithmetic with nested fake': r'''[[ "$((1 + $(id -u)))" = 1001 ]]''',
        'quoted comment marker': r'''printf %s "$(printf '#)')"''',
        'comment marker inside word': r'''printf %s "$(printf x#y)"''',
        'quoted case word': r'''printf %s "$(printf 'case)')"''',
    }
    REFUSALS = {
        'quoted close': (r'''[[ "$(printf ')'; /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'quoted close outside conditional': (r'''printf %s "$(printf ')'; /usr/bin/systemctl show x)"''', 'systemctl'),
        'escaped close': (r'''[[ "$(printf \); /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'quoted close id': (r'''[[ "$(printf ')'; /usr/bin/id -u)" = x ]]''', 'id'),
        'quoted close second substitution': (r'''[[ "$(printf ok)" = ok && "$(printf ')'; /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'quoted close nested substitution': (r'''[[ "$(printf %s "$(printf ')'; /usr/bin/systemctl show x)")" = x ]]''', 'systemctl'),
        'quoted close input process substitution': (r'''[[ <(printf ')'; /usr/bin/systemctl show x) = x ]]''', 'systemctl'),
        'escaped close input process substitution': (r'''[[ <(printf \); /usr/bin/systemctl show x) = x ]]''', 'systemctl'),
        'quoted close output process substitution': (r'''[[ >(printf ')'; /usr/bin/systemctl show x) = x ]]''', 'systemctl'),
        'escaped backtick': (r'''[[ "`printf \`; /usr/bin/systemctl show x`" = x ]]''', 'systemctl'),
        'double quoted close': (r'''[[ "$(printf ")"; /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'escaped quote within double quotes': (r'''[[ "$(printf "\" )"; /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'escaped close output process substitution': (r'''[[ >(printf \); /usr/bin/systemctl show x) = x ]]''', 'systemctl'),
        'quoted opening parenthesis': (r'''[[ "$(printf '('; /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'backtick containing nested command': (r'''[[ "`printf %s $(printf ')'; /usr/bin/systemctl show x)`" = x ]]''', 'systemctl'),
        'command containing backtick': (r'''[[ "$(printf %s `printf ')'; /usr/bin/systemctl show x`)" = x ]]''', 'systemctl'),
        'nested escaped backticks': (r'''[[ "`printf %s \`printf ')'; /usr/bin/systemctl show x\``" = x ]]''', 'systemctl'),
        'nested process substitution': (r'''[[ <(printf %s "$(printf ')'; /usr/bin/id -u)") = x ]]''', 'id'),
        'conservative single quoted substitution': (r'''printf %s '$(printf ")"; /usr/bin/systemctl show x)' ''', 'systemctl'),
        'conservative escaped substitution': (r'''[[ \$(printf ')'; /usr/bin/systemctl show x) = x ]]''', 'systemctl'),
        'conservative escaped backticks': (r'''printf %s '\`/usr/bin/systemctl show x\`' ''', 'systemctl'),
        'escaped backticks with even closing slashes': (r'''printf %s '\`printf x;/usr/bin/systemctl show x\\`' ''', 'systemctl'),
        **{'escaped backticks closing slash count ' + str(n):
           ("printf %s '" + '\\`printf x;/usr/bin/systemctl show x' + '\\' * n + "`'", 'systemctl')
           for n in (1, 3, 4)},
        'ordinary substitution': (r'''[[ "$(printf x; /usr/bin/systemctl show x)" = x ]]''', 'systemctl'),
        'ordinary backtick': (r'''[[ "`printf x; /usr/bin/systemctl show x`" = x ]]''', 'systemctl'),
        'conditional external tail': ('[[ x = x ]] && /usr/bin/systemctl show x', 'systemctl'),
        'glued comment historical': ('[[#comment\ntrue; /usr/bin/systemctl show x; echo ]]', 'systemctl'),
        'unclosed conditional historical': ('[[ x = x && id = id', 'shell'),
        'unterminated command': (r'''[[ "$(printf x" = x ]]''', 'shell'),
        'unterminated command outside conditional': (r'''printf %s "$(printf x"''', 'shell'),
        'unterminated backtick': (r'''[[ "`printf x" = x ]]''', 'shell'),
        'unterminated input process': (r'''[[ <(printf x = x ]]''', 'shell'),
        'unterminated output process': (r'''[[ >(printf x = x ]]''', 'shell'),
        'only escaped closing parenthesis': (r'''[[ "$(printf \)" = x ]]''', 'shell'),
        'comment closing parenthesis': ('[[ "$(printf x # )\n/usr/bin/systemctl show x)" = x ]]', 'shell'),
        'case pattern closing parenthesis': ('[[ "$(case x in x) printf x ;; esac; /usr/bin/systemctl show x)" = x ]]', 'shell'),
    }

    @classmethod
    def setUpClass(cls):
        scripts = {**{'control ' + k: v for k, v in cls.CONTROLS.items()},
                   **{k: script for k, (script, _) in cls.REFUSALS.items()}}
        cls.observed = run_child('scripts = ' + repr(scripts) + '\n' + r'''
import pathlib, tempfile
d = pathlib.Path(tempfile.mkdtemp())
(d / 'id').write_text('#!/bin/sh\nprintf 1000\n')
(d / 'id').chmod(0o755)
rows = {}
for label, script in scripts.items():
    before_hits, before_bottom = len(g.HITS), len(reached)
    rows[label] = outcome(lambda: subprocess.run(['/bin/bash', '-c', script], env={'PATH': str(d) + ':/usr/bin:/bin'}))
    rows[label]['hits'] = len(g.HITS) - before_hits
    rows[label]['bottom_calls'] = reached[before_bottom:]
print(json.dumps({'armed': g.armed(), 'popen_guarded': subprocess.Popen.__init__ is g._popen_init,
                  'rows': rows, 'retained_hits': g.HITS}))
''')

    def check_refusal(self, label):
        self.assertTrue(self.observed['armed'] and self.observed['popen_guarded'])
        row = self.observed['rows'][label]
        self.assertEqual(row['result'], 'guarded', row)
        self.assertEqual(row['port'], self.REFUSALS[label][1], row)
        self.assertEqual(row['hits'], 1, row)
        self.assertFalse(row['reached'] or row['bottom_calls'], row)

    def test_quoted_close_inside_conditional_keeps_native_tail(self):
        self.check_refusal('quoted close')

    def test_quoted_close_outside_conditional_keeps_native_tail(self):
        self.check_refusal('quoted close outside conditional')

    def test_escaped_close_keeps_native_tail(self):
        self.check_refusal('escaped close')

    def test_escaped_backtick_keeps_native_tail(self):
        self.check_refusal('escaped backtick')

    def test_process_substitution_keeps_native_tail(self):
        self.check_refusal('quoted close input process substitution')

    def test_unterminated_substitution_is_refused(self):
        self.check_refusal('unterminated command')

    def test_all_review_siblings_and_nested_malformed_forms_are_refused(self):
        for label in self.REFUSALS:
            with self.subTest(case=label):
                self.check_refusal(label)

    def test_valid_controls_keep_zero_hits(self):
        self.assertTrue(self.observed['armed'] and self.observed['popen_guarded'])
        for label in self.CONTROLS:
            with self.subTest(control=label):
                row = self.observed['rows']['control ' + label]
                self.assertEqual(row['result'], 'reached', row)
                self.assertEqual(row['hits'], 0, row)
                self.assertEqual(row['bottom_calls'], ['spawn'], row)

    def test_matching_returns_complete_bodies_and_refuses_excessive_nesting(self):
        for script, body in (
            (r'''printf %s "$(printf ')'; /usr/bin/systemctl show x)"''', "printf ')'; /usr/bin/systemctl show x"),
            (r'''printf %s "$(printf ")"; /usr/bin/systemctl show x)"''', 'printf ")"; /usr/bin/systemctl show x'),
            (r'''printf %s "$(printf \); /usr/bin/systemctl show x)"''', r'printf \); /usr/bin/systemctl show x'),
            (r'''printf %s "`printf \`; /usr/bin/systemctl show x`"''', r'printf \`; /usr/bin/systemctl show x'),
            (r'''printf %s <(printf ')'; /usr/bin/systemctl show x)''', "printf ')'; /usr/bin/systemctl show x"),
        ):
            with self.subTest(script=script):
                self.assertIn(body, g._substitutions(script) or [])
        self.assertIsNone(g._substitutions('$(' * 14 + 'printf x' + ')' * 14))

    def test_comment_and_case_bodies_refuse_incomplete_inspection(self):
        self.check_refusal('comment closing parenthesis')
        self.check_refusal('case pattern closing parenthesis')


class ConservativeFormTests(unittest.TestCase):
    """Unsupported heredoc/ANSI-C/continued-case forms refuse rather than return a partial body. The existing
    child bottom stubs ensure that a missing refusal never launches the native-bearing shell."""

    HEREDOC = {
        'heredoc literal closing parenthesis': '[[ "$(cat <<EOF\n)\nEOF\n/usr/bin/systemctl show x)" = x ]]',
        'quoted heredoc delimiter': '[[ "$(cat <<\'EOF\'\n)\nEOF\n/usr/bin/systemctl show x)" = x ]]',
        'double quoted heredoc delimiter': '[[ "$(cat <<"EOF"\n)\nEOF\n/usr/bin/systemctl show x)" = x ]]',
        'spaced heredoc delimiter': '[[ "$(cat << EOF\n)\nEOF\n/usr/bin/systemctl show x)" = x ]]',
        'tab stripped heredoc': '[[ "$(cat <<-EOF\n\t)\n\tEOF\n/usr/bin/systemctl show x)" = x ]]',
        'tab stripped quoted heredoc': '[[ "$(cat <<-\'EOF\'\n\t)\n\tEOF\n/usr/bin/systemctl show x)" = x ]]',
        'tab stripped double quoted heredoc': '[[ "$(cat <<-"EOF"\n\t)\n\tEOF\n/usr/bin/systemctl show x)" = x ]]',
        'heredoc outside conditional': 'printf %s "$(cat <<EOF\n)\nEOF\n/usr/bin/systemctl show x)"',
        'heredoc in input process substitution': '[[ <(cat <<EOF\n)\nEOF\n/usr/bin/systemctl show x) = x ]]',
        'heredoc in output process substitution': '[[ >(cat <<EOF\n)\nEOF\n/usr/bin/systemctl show x) = x ]]',
    }
    ANSI_C = {
        'ANSI C quoted escaped apostrophe': r'''[[ "$(printf $'\')'; /usr/bin/systemctl show x)" = x ]]''',
        'ANSI C quote outside conditional': r'''printf %s "$(printf $'\')'; /usr/bin/systemctl show x)"''',
        'ANSI C quote in input process substitution': r'''[[ <(printf $'\')'; /usr/bin/systemctl show x) = x ]]''',
        'ANSI C quote in output process substitution': r'''[[ >(printf $'\')'; /usr/bin/systemctl show x) = x ]]''',
        'ANSI C root word': r'''printf %s $'\')' ''',
    }
    CONTINUED_CASE = {
        'case keyword line continuation': '[[ "$(ca\\\nse x in x) printf x ;; esac; /usr/bin/systemctl show x)" = x ]]',
        **{'case split ' + str(n): '[[ "$(' + 'case'[:n] + '\\\n' + 'case'[n:]
           + ' x in x) printf x ;; esac; /usr/bin/systemctl show x)" = x ]]' for n in (1, 3)},
        'case multiple continuations': '[[ "$(c\\\na\\\ns\\\ne x in x) printf x ;; esac; /usr/bin/systemctl show x)" = x ]]',
        'case trailing continuation': '[[ "$(case\\\n x in x) printf x ;; esac; /usr/bin/systemctl show x)" = x ]]',
        'continued case outside conditional': 'printf %s "$(ca\\\nse x in x) printf x ;; esac; /usr/bin/systemctl show x)"',
    }
    NEIGHBORS = {
        'heredoc with ordinary content': '[[ "$(cat <<EOF\nx\nEOF\n/usr/bin/systemctl show x)" = x ]]',
        'native before heredoc terminator confusion': '[[ "$(/usr/bin/systemctl show x; cat <<EOF\n)\nEOF\n)" = x ]]',
        'ANSI C quote without escaped apostrophe': r'''[[ "$(printf $')'; /usr/bin/systemctl show x)" = x ]]''',
    }
    CONTROLS = {
        'quoted heredoc text': r'''printf %s "$(printf '<<EOF)')"''',
        'here string': r'''[[ "$(cat <<< ')')" = x ]]''',
        'continued ordinary word': 'printf %s "$(printf ca\\\nsey)"',
        'quoted case word': r'''printf %s "$(printf 'case)')"''',
    }

    @classmethod
    def setUpClass(cls):
        scripts = {**cls.HEREDOC, **cls.ANSI_C, **cls.CONTINUED_CASE, **cls.NEIGHBORS,
                   **{'control ' + k: v for k, v in cls.CONTROLS.items()},
                   'here string native tail': r'''[[ "$(cat <<< ')'; /usr/bin/systemctl show x)" = x ]]'''}
        cls.observed = run_child('scripts = ' + repr(scripts) + '\n' + '''
rows = {}
for label, script in scripts.items():
    before_hits, before_bottom = len(g.HITS), len(reached)
    rows[label] = outcome(lambda: subprocess.run(['/bin/bash', '-c', script], env={'PATH': '/usr/bin:/bin'}))
    rows[label]['hits'] = len(g.HITS) - before_hits
    rows[label]['bottom_calls'] = reached[before_bottom:]
print(json.dumps({'armed': g.armed(), 'popen_guarded': subprocess.Popen.__init__ is g._popen_init,
                  'rows': rows, 'retained_hits': g.HITS}))
''')

    def check_refusal(self, label, port='shell'):
        self.assertTrue(self.observed['armed'] and self.observed['popen_guarded'])
        row = self.observed['rows'][label]
        self.assertEqual(row['result'], 'guarded', row)
        self.assertEqual(row['port'], port, row)
        self.assertEqual(row['hits'], 1, row)
        self.assertFalse(row['reached'] or row['bottom_calls'], row)

    def test_heredoc_forms_are_refused_without_parsing(self):
        for label in self.HEREDOC:
            with self.subTest(heredoc=label):
                self.check_refusal(label)

    def test_ansi_c_forms_are_refused_without_decoding(self):
        for label in self.ANSI_C:
            with self.subTest(ansi_c=label):
                self.check_refusal(label)

    def test_continued_case_forms_are_refused_without_truncation(self):
        for label in self.CONTINUED_CASE:
            with self.subTest(continued_case=label):
                self.check_refusal(label)

    def test_neighboring_native_refusals_remain_refusals(self):
        for label in self.NEIGHBORS:
            with self.subTest(neighbor=label):
                row = self.observed['rows'][label]
                self.assertEqual(row['result'], 'guarded', row)
                self.assertIn(row['port'], ('systemctl', 'shell'), row)
                self.assertEqual(row['hits'], 1, row)
                self.assertFalse(row['reached'] or row['bottom_calls'], row)

    def test_neighbors_outside_the_three_forms_keep_their_behavior(self):
        for label in self.CONTROLS:
            with self.subTest(control=label):
                row = self.observed['rows']['control ' + label]
                self.assertEqual(row['result'], 'reached', row)
                self.assertEqual(row['hits'], 0, row)
                self.assertEqual(row['bottom_calls'], ['spawn'], row)
        self.check_refusal('here string native tail', port='systemctl')


class DecisionTests(unittest.TestCase):
    """What the guard decides for one launch or socket address; check_* only decide, they record nothing."""

    def test_guarded_launches(self):
        for argv in (['systemctl', 'show'], ['/usr/bin/sudo', '-n', 'true'], ['env', 'X=1', 'pod', 'status'],
                     ['timeout', '-s', 'KILL', '5', 'hermes'], ['bash', '-lc', 'x=1; orca-ide status'],
                     ['git', '-C', str(ROOT), 'push'], ['omctl', 'help']):
            with self.subTest(argv=argv):
                self.assertIsNotNone(g.check_launch(argv))

    def test_allowed_launches(self):
        with tempfile.TemporaryDirectory() as d:
            fake = pathlib.Path(d) / 'systemctl'
            fake.write_text('#!/bin/sh\n')
            fake.chmod(0o755)
            for argv, env in (([str(fake)], None), (['systemctl'], {'PATH': d}), (['git', 'status'], None),
                              (['git', '-C', d, 'push'], None), (['sh', '-n', '-c', 'sudo x'], None),
                              ([sys.executable, '-c', 'pass'], None)):
                with self.subTest(argv=argv):
                    self.assertIsNone(g.check_launch(argv, env))

    def test_sockets(self):
        import socket
        self.assertEqual(g.check_socket(socket.AF_UNIX, '/run/ce-admin/admission.sock')[0], 'unix socket')
        self.assertIsNone(g.check_socket(socket.AF_UNIX, tempfile.gettempdir() + '/x.sock'))
        self.assertIsNone(g.check_socket(socket.AF_UNIX, b'\0abstract'))
        self.assertEqual(g.check_socket(socket.AF_INET, ('127.0.0.1', support.c.ORCA_PORT))[0], 'OS loopback port')
        self.assertIsNone(g.check_socket(socket.AF_INET, ('127.0.0.1', 40000)))
        self.assertEqual(g.check_socket(socket.AF_INET6, ('2001:db8::1', 443, 0, 0))[0], 'network')

    def test_the_guard_is_armed_in_every_mocked_test(self):
        self.assertTrue(g.armed())
        self.assertIs(subprocess.Popen.__init__, g._popen_init)
        self.assertIs(unittest.TestCase.run, g._run)


class RememberedAnswerTests(unittest.TestCase):
    """#1319: the guard remembers its answers about paths and programs inside the check of one launch, never after it."""

    def test_a_script_or_program_changed_between_two_launches_is_read_again(self):
        steps = run_child("""
            import pathlib, tempfile
            folder = pathlib.Path(tempfile.mkdtemp())
            script, tool = folder / 'job.sh', folder / 'helper'
            real_tool = '/usr/bin/systemctl'
            def start():
                return outcome(lambda: subprocess.run(['/usr/bin/bash', str(script)], env={'PATH': str(folder) + ':/usr/bin'}))
            def fake(path):
                path.unlink(missing_ok=True); path.write_text('#!/bin/sh\\n'); path.chmod(0o755)
            steps = {}
            fake(tool); script.write_text('helper; helper\\n'); steps['own program'] = start()
            tool.unlink(); tool.symlink_to(real_tool); steps['program became a link to systemctl'] = start()
            fake(tool); steps['own program again'] = start()
            script.write_text('helper; systemctl show x\\n'); steps['script now calls systemctl'] = start()
            steps['nothing kept'] = {'result': g._asked.answers}
            print(json.dumps(steps))
        """)
        self.assertEqual({name: step['result'] for name, step in steps.items()}, {
            'own program': 'reached', 'program became a link to systemctl': 'guarded', 'own program again': 'reached',
            'script now calls systemctl': 'guarded', 'nothing kept': None})

    def test_one_launch_looks_up_each_program_and_path_once(self):
        programs, paths = [], []
        program, path = g._resolve, g._real_path
        with (patch.object(g, '_resolve', side_effect=lambda *key: programs.append(key[0]) or program(*key)),
              patch.object(g, '_real_path', side_effect=lambda *key: paths.append(key[0]) or path(*key))):
            g._launch(['/usr/bin/bash', '-c', 'printf a; printf b; printf c'], {'PATH': '/usr/bin'}, None)
            self.assertEqual((programs.count('printf'), paths.count('/usr/bin/printf')), (1, 1))
            g._launch(['/usr/bin/bash', '-c', 'printf a'], {'PATH': '/usr/bin'}, None)
        self.assertEqual((programs.count('printf'), paths.count('/usr/bin/printf')), (2, 2))

    def test_one_launch_judges_a_repeated_command_once(self):
        judged, direct = [], g._direct
        with patch.object(g, '_direct', side_effect=lambda words, *rest: judged.append(tuple(words)) or direct(words, *rest)):
            for launches in (1, 2):
                g._launch(['/usr/bin/bash', '-c', 'printf a; printf b; printf a; printf a'], {'PATH': '/usr/bin'}, None)
                self.assertEqual((judged.count(('printf', 'a')), judged.count(('printf', 'b'))), (launches, launches))

    def test_the_same_words_get_a_second_answer_when_anything_else_they_depend_on_differs(self):
        own = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, own, True)
        (own / 'systemctl').write_text('#!/bin/sh\n')
        (own / 'systemctl').chmod(0o755)
        library = g._CE['installed'] + '/lib'
        # The same command twice in one script: first where it is harmless, then where it is not.
        cases = {
            'PATH': (str(own), 'systemctl show x', 'PATH=/usr/bin', 'systemctl show x', 'systemctl'),
            'folder': ('/usr/bin', './systemctl show x', 'cd /usr/bin', './systemctl show x', 'systemctl'),
            'allowed programs': ('/usr/bin', "unshare --mount sh -c 'mount a b'", ':', 'mount a b', 'mount'),
            'environment': ('/usr/bin', 'python3 job.py', ':', f'PYTHONPATH={library} python3 job.py', 'installed OS'),
        }

        def judge(path, script):
            g._asked.answers = {}
            try:
                return g.check_launch(['/usr/bin/bash', '-c', script], {'PATH': path}, str(own))
            finally:
                g._asked.answers = None
        for name, (path, harmless, change, refused, port) in cases.items():
            with self.subTest(name):
                self.assertIsNone(judge(path, harmless))
                found = judge(path, '\n'.join((harmless, change, refused)))
                self.assertIsNotNone(found, 'the first answer was used for the second command, too')
                self.assertEqual(found[0], port)

    def test_a_command_that_needs_the_full_check_gets_it_every_time(self):
        own = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, own, True)
        (own / 'inc.sh').write_text('systemctl show x\n')
        # Each is refused only by the full check; the remembered first half alone would let it pass.
        for script, args, depth, port in (("trap 'systemctl show x' EXIT", [], 0, 'systemctl'),
                                          ('eval "systemctl show x"', [], 0, 'systemctl'),
                                          ('source ./inc.sh', [], 0, 'systemctl'), ('. ./inc.sh', [], 0, 'systemctl'),
                                          ('printf a', [], 11, 'guard'), ('"$1" a', ['z', 'a\0b'], 0, 'guard')):
            with self.subTest(script=script):
                found = g.check_launch(['/usr/bin/bash', '-c', script, *args], {'PATH': '/usr/bin'}, str(own), depth=depth)
                self.assertEqual((found or [None])[0], port)


class MockedRunTests(unittest.TestCase):
    """PoD#1: every guarded port raises DefaultNativePortCalled in a mocked run, before anything is launched."""

    @classmethod
    def setUpClass(cls):
        cls.ports = run_child(calls_body(PORT_CALLS))
        cls.controls = run_child(calls_body(CONTROL_CALLS, FAKE))
        cls.fake_ports = run_child(calls_body(FAKE_PORT_CALLS, FAKE + REVIEW_R2))
        cls.r3_ports = run_child(calls_body(REVIEW_R3_CALLS, FAKE + REVIEW_R2 + REVIEW_R3))
        cls.r3_controls = run_child(calls_body(REVIEW_R3_CONTROLS, FAKE + REVIEW_R2 + REVIEW_R3))

    def test_every_port_raises_before_the_launch_or_connect(self):
        for label, got in {**self.ports, **self.fake_ports, **self.r3_ports}.items():
            with self.subTest(port=label):
                self.assertEqual(got['result'], 'guarded', got)
                self.assertFalse(got['reached'], 'the bottom layer must never be reached')

    def test_each_named_ce_default_reports_its_function(self):
        for label, port in NAMED.items():
            with self.subTest(port=label):
                self.assertEqual(self.ports[label]['port'], port)

    def test_a_tests_own_fakes_are_allowed(self):
        for label, got in {**self.controls, **self.r3_controls}.items():
            with self.subTest(control=label):
                self.assertEqual(got['result'], 'reached', got)


class MarkerExemptionTests(unittest.TestCase):
    """PoD#1: under CE_LIVE_TESTS=1 (the live marker) the guard is not installed and every port reaches its call."""

    def test_every_port_reaches_its_call_under_the_live_marker(self):
        got = run_child(calls_body(PORT_CALLS), live=True)
        for label, row in got.items():
            with self.subTest(port=label):
                self.assertNotEqual(row['result'], 'guarded', row)
                self.assertNotEqual(row['result'], 'returned', row)

    def test_nothing_is_patched_under_the_live_marker(self):
        probe = '''
            import ctypes, json, os, posix, socket, subprocess, sys, unittest, urllib.request
            before = (subprocess.Popen.__init__, unittest.TestCase.run, socket.getaddrinfo, urllib.request.urlopen,
                      ctypes.CDLL.__init__)
            sys.path.insert(0, sys.argv[1])
            import support, native_guard as g
            print(json.dumps({'armed': g.armed(), 'popen': subprocess.Popen.__init__ is before[0],
                              'run': unittest.TestCase.run is before[1],
                              'other': [socket.getaddrinfo is before[2], urllib.request.urlopen is before[3],
                                        ctypes.CDLL.__init__ is before[4]],
                              'exec': [getattr(os, n) is getattr(posix, n) for n in
                                       ('execv', 'execve', 'posix_spawn', 'posix_spawnp', 'system')],
                              'socket': [n in vars(socket.socket) for n in ('connect', 'connect_ex', 'sendto')]}))
        '''
        self.assertEqual(run_child(probe, live=True, prelude=False),
                         {'armed': False, 'popen': True, 'run': True, 'other': [True] * 3, 'exec': [True] * 5,
                          'socket': [False] * 3})
        mocked = run_child(probe, prelude=False)
        self.assertEqual((mocked['armed'], mocked['popen'], mocked['run'], mocked['other'], mocked['exec'],
                          mocked['socket']), (True, False, False, [False] * 3, [False] * 5, [True] * 3))


class ExecveDescriptorTests(unittest.TestCase):
    """A fake program's descriptor reaches the real execve as the descriptor itself, even unlinked; a native one is
    refused."""

    def test_a_fake_descriptor_is_handed_on_unchanged(self):
        got = run_child(FAKE + textwrap.dedent('''
            seen = []
            g._real['execve'] = lambda path, args, env: seen.append(type(path).__name__) or (_ for _ in ()).throw(Launched('x'))
            fake = os.open(str(d / 'pod'), os.O_RDONLY)
            os.unlink(d / 'pod')
            fake_result = outcome(lambda: os.execve(fake, ['pod'], {}))['result']
            native = os.open('/usr/bin/systemctl', os.O_RDONLY)
            native_result = outcome(lambda: os.execve(native, ['systemctl'], {}))['result']
            print(json.dumps([fake_result, seen, native_result]))
        '''))
        self.assertEqual(got, ['returned', ['int'], 'guarded'])


class FixtureTests(unittest.TestCase):
    """fixture() allows exactly the guarded programs it names, inside its block, and only with a reason."""

    def test_a_fixture_allows_only_its_programs_inside_its_block(self):
        got = run_child('''
            # Keep the stubbed launch independent of any system browser symlink.
            launch = lambda: subprocess.run(['/usr/lib/fixture/chromium', '--version'])
            before = outcome(launch)['result']
            with g.fixture('chromium', reason='headless Chromium with a temporary profile'):
                inside = outcome(launch)['result']
                other = outcome(lambda: subprocess.run(['sudo', '-n', 'true']))['result']
            after = outcome(launch)['result']
            refused = []
            for args, kwargs in ((('chromium',), {'reason': ''}), (('cat',), {'reason': 'x'}), ((), {'reason': 'x'}),
                                 (('sudo',), {'reason': 'x'}), (('systemctl',), {'reason': 'x'})):
                try:
                    with g.fixture(*args, **kwargs):
                        pass
                except ValueError:
                    refused.append(True)
            print(json.dumps([before, inside, other, after, refused]))
        ''')
        self.assertEqual(got, ['guarded', 'reached', 'guarded', 'guarded', [True] * 5])

    def test_source_program_roles_and_default_refusals(self):
        roles = {'docker': 'system', 'Xephyr': 'desktop', 'tesseract': 'desktop'}
        calls = {name: f"lambda: subprocess.run([{name!r}, '--version'], env={{'PATH': '/usr/bin:/bin'}})"
                 for name in roles}
        got = run_child(calls_body(calls))
        for name, role in roles.items():
            with self.subTest(program=name):
                self.assertIn(name, g.PROGRAMS[role])
                self.assertNotIn(name, g.LOCAL)
                self.assertEqual(got[name]['result'], 'guarded', got[name])
                self.assertEqual(got[name]['port'], name, got[name])
                self.assertFalse(got[name]['reached'], got[name])

    def test_source_desktop_fixtures_require_a_reason_and_docker_is_refused(self):
        got = run_child('''
            rows = {}
            for name in ('docker', 'Xephyr', 'tesseract'):
                launch = lambda: subprocess.run([name, '--version'], env={'PATH': '/usr/bin:/bin'})
                before = outcome(launch)
                try:
                    with g.fixture(name, reason='guard selftest: isolated display or OCR fixture, bottom stubbed'):
                        inside = outcome(launch)
                except ValueError:
                    inside = {'result': 'fixture refused'}
                after = outcome(launch)
                try:
                    with g.fixture(name, reason=''):
                        missing_reason = False
                except ValueError:
                    missing_reason = True
                rows[name] = {'before': before, 'inside': inside, 'after': after,
                              'missing_reason_refused': missing_reason}
            print(json.dumps(rows))
        ''')
        for name, row in got.items():
            with self.subTest(program=name):
                for position in ('before', 'after'):
                    self.assertEqual(row[position]['result'], 'guarded', row)
                    self.assertEqual(row[position]['port'], name, row)
                    self.assertFalse(row[position]['reached'], row)
                self.assertEqual(row['inside']['result'], 'fixture refused' if name == 'docker' else 'reached', row)
                self.assertTrue(row['missing_reason_refused'], row)


class PatchedFilesystemTests(unittest.TestCase):
    """A test that patches os.lstat, os.readlink or os.stat cannot turn this machine's program into a fake."""

    def test_a_native_symlink_stays_native_under_patched_filesystem_calls(self):
        got = run_child(FAKE + textwrap.dedent('''
            from unittest.mock import patch
            (d / 'sub').mkdir()
            (d / 'sub' / 'systemctl').symlink_to('/usr/bin/systemctl')
            launch = lambda: subprocess.run([str(d / 'sub' / 'systemctl'), 'show'])
            plain = outcome(launch)['result']
            with patch('os.lstat', side_effect=FileNotFoundError), patch('os.readlink', side_effect=OSError), \
                 patch('os.stat', side_effect=OSError), patch('os.path.realpath', side_effect=lambda p: p):
                patched = outcome(launch)['result']
            print(json.dumps([plain, patched]))
        '''))
        self.assertEqual(got, ['guarded', 'guarded'])

    def test_a_patched_os_read_cannot_hide_a_configured_network_remote(self):
        got = run_child(FAKE + textwrap.dedent('''
            from unittest.mock import patch
            (networked / '.git' / 'objects').mkdir()
            (networked / '.git' / 'HEAD').write_text('ref: refs/heads/main\\n')
            env = {'PATH': '/usr/bin:/bin', 'HOME': str(d), 'GIT_CONFIG_NOSYSTEM': '1'}
            launch = lambda: subprocess.run(['git', '-C', str(networked), 'fetch', 'origin'], env=env)
            plain = outcome(launch)['result']
            with patch('os.read', return_value=b''), patch('builtins.open', side_effect=OSError):
                patched = outcome(launch)['result']
            print(json.dumps([plain, patched]))
        '''))
        self.assertEqual(got, ['guarded', 'guarded'])


#: Launch helpers in kit/lib whose first argument is an argv; an argv literal there names the program it starts.
LAUNCHERS = frozenset(('run', 'Popen', 'check_output', 'check_call', 'call', 'capture', 'execv', 'execve', 'execvp',
                       'execvpe', 'execl', 'execlp', 'posix_spawn', 'posix_spawnp', 'owner_unit', '_systemd',
                       'run_bounded', 'out', 'quiet', '_quiet', '_run', 'sh', 'as_owner', 'spawn', '_command', 'system',
                       'as_hermes', 'guarded'))
PROGRAM_PATH = re.compile(r'/(?:usr/(?:local/)?)?s?bin/[A-Za-z0-9_.+-]+|/usr/lib(?:exec)?/[a-z0-9_.+-]+/[A-Za-z0-9_.+-]+')
#: Scan words that are not programs: an environment assignment and a kernel module folder.
NOT_PROGRAMS = frozenset(('modules',))


def kit_programs():
    """{program name: files}: every program kit/lib and kit/bin start through an argv literal, a program-path
    constant, or a program path literal, read from the source with no host lookup."""
    found = {}
    files = sorted((ROOT / 'kit/lib').rglob('*.py')) + [p for p in sorted((ROOT / 'kit/bin').iterdir()) if p.is_file()]
    for path in files:
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError, ValueError):
            continue
        consts = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                value = node.value
                if isinstance(value, ast.Call) and getattr(value.func, 'id', getattr(value.func, 'attr', '')) == 'Path' \
                        and value.args and isinstance(value.args[0], ast.Constant):
                    value = value.args[0]
                if isinstance(value, ast.Constant) and isinstance(value.value, str) and PROGRAM_PATH.fullmatch(value.value):
                    consts[node.targets[0].id] = value.value
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Call) and getattr(node.func, 'attr', getattr(node.func, 'id', None)) in LAUNCHERS \
                    and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)) and node.args[0].elts:
                first = node.args[0].elts[0]
                if isinstance(first, ast.Call) and getattr(first.func, 'id', '') == 'str' and first.args:
                    first = first.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    names.append(first.value)
                elif isinstance(first, ast.Name) and first.id in consts:
                    names.append(consts[first.id])
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and PROGRAM_PATH.fullmatch(node.value):
                names.append(node.value)
            for name in names:
                base = os.path.basename(name)
                if base and '=' not in base and base not in NOT_PROGRAMS:
                    found.setdefault(base, set()).add(str(path.relative_to(ROOT)))
    return found


class KitInventoryTests(unittest.TestCase):
    """Every program kit/lib starts is classified, independently of the guard's own list: guarded (and then proved
    to raise in a mocked run), a wrapper or shell the guard looks through, an interpreter, or a reviewed local tool."""

    @classmethod
    def setUpClass(cls):
        cls.programs = kit_programs()

    def test_the_scan_sees_the_known_ports(self):
        for name in ('systemctl', 'systemd-run', 'sudo', 'orca-ide', 'pacman', 'pkcheck', 'systemd-creds', 'Xvnc',
                     'chromium', 'dbus-daemon', 'gnome-keyring-daemon', 'git', 'python3'):
            with self.subTest(program=name):
                self.assertIn(name, self.programs)

    def test_every_program_kit_starts_is_classified(self):
        unclassified = {name: sorted(files) for name, files in self.programs.items()
                        if not (name in g.GUARDED or name in g.WRAPPERS or name in g.SHELLS or name in g.LOCAL
                                or g.INTERPRETER.fullmatch(name))}
        self.assertEqual(unclassified, {}, 'classify each in tests/native_guard.py: PROGRAMS, or LOCAL with a reason')

    def test_every_guarded_program_kit_starts_raises(self):
        names = sorted(name for name in self.programs if name in g.GUARDED)
        calls = {name: f"lambda: subprocess.run([{name!r}, '--version'])" for name in names}
        for name, got in run_child(calls_body(calls)).items():
            with self.subTest(program=name):
                self.assertEqual(got['result'], 'guarded', got)


class AccountTests(unittest.TestCase):
    """CE's own accounts and groups look absent in a mocked run, as on a CI runner, and are real under the marker."""

    PROBE = '''
        import grp, json, pwd, sys
        sys.path.insert(0, sys.argv[1])
        import support, native_guard as g
        def absent(lookup, name):
            try:
                lookup(name)
            except KeyError:
                return True
            return False
        users, groups = g.ce_accounts(support.c.OWNER)
        print(json.dumps({'users': sorted(users), 'groups': sorted(groups),
                          'pw': [absent(pwd.getpwnam, n) for n in sorted(users)],
                          'gr': [absent(grp.getgrnam, n) for n in sorted(groups)],
                          'root': absent(pwd.getpwnam, 'root') or absent(grp.getgrnam, 'root'),
                          'patched': pwd.getpwnam.__module__ != 'pwd' and grp.getgrnam.__module__ != 'grp'}))
    '''

    def test_ce_accounts_and_groups_are_absent_in_a_mocked_run(self):
        from ce_browser_instances import INSTANCES
        got = run_child(self.PROBE, prelude=False)
        self.assertEqual(got['users'], ['ce-hermes', 'ce-telegram'])
        registered = {instance.group for instance in INSTANCES.values()}
        self.assertEqual(got['groups'], sorted({'ce-admin', 'ce-browser-auth', 'ce-dev-phone-client', 'ce-hermes',
                                                'ce-telegram', support.c.OWNER} | registered))
        for group in registered:
            with self.subTest(group=group):
                self.assertIn(group, got['groups'])
        self.assertTrue(all('@' not in name for name in got['users'] + got['groups']))
        self.assertTrue(all(got['pw']) and all(got['gr']) and got['patched'])
        self.assertFalse(got['root'], 'other accounts resolve as usual')

    def test_nothing_is_patched_under_the_live_marker(self):
        self.assertFalse(run_child(self.PROBE, live=True, prelude=False)['patched'])

    def arm_accounts(self, filename, text, repair=None, extra_group=None, repair_group=None):
        """Fresh, never-disarmed guard; only synthetic sysusers files and a child-local registry entry change.
        A repair changes the offending input alone and retries the shared install used by every mocked unit."""
        settings = dict(filename=filename, text=text, repair=repair, extra_group=extra_group, repair_group=repair_group)
        return run_child('settings = ' + repr(settings) + '\n' + textwrap.dedent('''
            import dataclasses, grp, json, pathlib, subprocess, sys, tempfile
            sys.path.insert(0, sys.argv[1])
            sys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent / 'kit/lib'))
            import native_guard as g, ce_core as core, ce_browser_instances as instances
            if settings['extra_group'] is not None:
                extra = dataclasses.replace(next(iter(instances.INSTANCES.values())),
                                            name='guard-probe', group=settings['extra_group'])
                instances.INSTANCES[extra.name] = extra
            with tempfile.TemporaryDirectory() as folder:
                g.ROOT = pathlib.Path(folder)
                templates = g.ROOT / 'kit/templates'
                templates.mkdir(parents=True)
                target = templates / settings['filename']
                target.write_text(settings['text'])
                def arm():
                    before, error = subprocess.Popen.__init__, None
                    try:
                        g.install(core)
                    except ValueError as exc:
                        error = str(exc)
                    return {'error': error, 'armed': g.armed(), 'popen_unchanged': subprocess.Popen.__init__ is before,
                            'popen_guarded': subprocess.Popen.__init__ is g._popen_init, 'saved_hooks': bool(g._real),
                            'users': sorted(g._CE['users']), 'groups': sorted(g._CE['groups'])}
                first = arm()
                second = None
                if settings['repair'] is not None or settings['repair_group'] is not None:
                    if settings['repair'] is not None:
                        target.write_text(settings['repair'])
                    if settings['repair_group'] is not None:
                        instances.INSTANCES[extra.name] = dataclasses.replace(extra, group=settings['repair_group'])
                    second = arm()
                absent = []
                if g.armed():
                    for name in g._CE['groups']:
                        try:
                            grp.getgrnam(name)
                        except KeyError:
                            absent.append(name)
                print(json.dumps({'first': first, 'second': second, 'absent_groups': sorted(absent),
                                  'registry_groups': sorted(i.group for i in instances.INSTANCES.values())}))
        '''), prelude=False)

    def check_refusal_then_repair(self, got, unresolved):
        first, second = got['first'], got['second']
        self.assertIn(unresolved, first['error'] or '', got)
        self.assertFalse(first['armed'], got)
        self.assertTrue(first['popen_unchanged'], got)
        self.assertFalse(first['popen_guarded'] or first['saved_hooks'], got)
        self.assertIsNone(second['error'], got)
        self.assertTrue(second['armed'] and second['popen_guarded'] and second['saved_hooks'], got)
        self.assertEqual(got['absent_groups'], second['groups'], got)
        self.assertTrue(all('@' not in name for name in second['users'] + second['groups']), got)

    def test_unresolved_ordinary_names_refuse_arming_before_hooks_and_repair_arms(self):
        for kind, name in (('u', '@UNKNOWN@'), ('g', 'prefix@UNKNOWN@suffix'), ('m', '@UNKNOWN@'),
                           ('g', 'ce-@unknown')):
            with self.subTest(kind=kind, name=name):
                text = kind + ' ' + name + ' -\n'
                got = self.arm_accounts('ce-guard-probe.sysusers', text, text.replace(name, 'ce-guard-repaired'))
                self.check_refusal_then_repair(got, name)

    def test_unresolved_browser_name_refuses_after_render_and_repair_arms(self):
        from ce_browser_instances import TEMPLATE_PREFIX
        text = '# @COMMENT_IS_NOT_A_NAME@\ng @I_GROUP@ -\ng @I_UNKNOWN@ -\n'
        got = self.arm_accounts(TEMPLATE_PREFIX + '.sysusers', text, text.replace('@I_UNKNOWN@', 'ce-guard-repaired'))
        self.check_refusal_then_repair(got, '@I_UNKNOWN@')
        self.assertTrue(set(got['registry_groups']) <= set(got['second']['groups']), got)

    def test_registered_groups_come_from_instance_placeholders(self):
        from ce_browser_instances import INSTANCES, TEMPLATE_PREFIX
        got = self.arm_accounts(TEMPLATE_PREFIX + '.sysusers', '# @COMMENT@\ng @I_GROUP@ -\n',
                                extra_group='ce-guard-extra')
        self.assertIsNone(got['first']['error'], got)
        self.assertTrue(got['first']['armed'] and got['first']['popen_guarded'], got)
        expected = {instance.group for instance in INSTANCES.values()} | {'ce-guard-extra', support.c.OWNER}
        self.assertEqual(got['first']['groups'], sorted(expected), got)
        self.assertEqual(got['absent_groups'], sorted(expected), got)

    def test_unresolved_rendered_instance_group_refuses_arming_and_repair_arms(self):
        from ce_browser_instances import TEMPLATE_PREFIX
        got = self.arm_accounts(TEMPLATE_PREFIX + '.sysusers', 'g @I_GROUP@ -\n',
                                extra_group='ce-@unresolved', repair_group='ce-guard-extra')
        self.check_refusal_then_repair(got, 'ce-@unresolved')
        self.assertTrue(set(got['registry_groups']) <= set(got['second']['groups']), got)


class RecordedHitTests(unittest.TestCase):
    """A hit the code under test catches still fails: its test in a cleanup, its unit through the hits file."""

    def test_a_caught_hit_is_recorded_and_fails_its_test_once(self):
        with tempfile.TemporaryDirectory() as d:
            hits = pathlib.Path(d) / 'hits'
            got = run_child('''
                import io
                try:
                    subprocess.run(['systemctl', 'show'])
                except Exception:
                    pass
                class T(unittest.TestCase):
                    def test_caught(self):
                        try:
                            subprocess.run(['sudo', '-n', 'true'])
                        except Exception:
                            pass
                    def test_raised(self):
                        subprocess.run(['pod', 'status'])
                    def test_clean(self):
                        self.assertTrue(True)
                result = unittest.TextTestRunner(stream=io.StringIO()).run(
                    unittest.defaultTestLoader.loadTestsFromTestCase(T))
                print(json.dumps({'hits': [h['port'] for h in g.HITS], 'run': result.testsRun,
                                  'failed': sorted(t.id().rsplit('.', 1)[1] for t, _ in result.failures + result.errors),
                                  'texts': [x for _, x in result.failures + result.errors]}))
            ''', hits=hits)
            recorded = [json.loads(line) for line in hits.read_text().splitlines()]
        self.assertEqual(got['hits'], ['systemctl', 'sudo', 'pod'])
        self.assertEqual([r['port'] for r in recorded], ['systemctl', 'sudo', 'pod'])
        self.assertIn('(outside any test)', recorded[0]['test'])
        self.assertTrue(recorded[1]['test'].endswith('T.test_caught'))
        self.assertEqual((got['run'], got['failed']), (3, ['test_caught', 'test_raised']))
        self.assertTrue(all('DefaultNativePortCalled' in text for text in got['texts']))


class RunnerTests(unittest.TestCase):
    """tools/run-tests.py fails a unit whose process recorded a hit even when unittest says OK, and one whose
    mocked process ran without the guard; it reports the hit count."""

    def unit(self, files):
        rt = support.tool('run-tests')
        with tempfile.TemporaryDirectory() as d:
            for name in ('support.py', 'native_guard.py', 'celive.py', 'idle_clock.py', 'landlock.py'):
                if name not in files:
                    os.symlink(TESTS / name, pathlib.Path(d) / name)
            for name, text in files.items():
                (pathlib.Path(d) / name).write_text(textwrap.dedent(text))
            with patch.object(rt, 'TESTS', pathlib.Path(d)):
                return rt.run_unit(('test_probe', ['test_probe'], 1.0))

    SWALLOWED = '''
        import subprocess, unittest
        import support
        subprocess.Popen._execute_child = None   # nothing may launch, whatever the guard decides
        try:
            subprocess.run(['systemctl', 'show'])
        except Exception:
            pass
        class T(unittest.TestCase):
            def test_ok(self):
                self.assertTrue(True)
    '''

    def test_a_hit_unittest_never_saw_fails_the_unit(self):
        got = self.unit({'test_probe.py': self.SWALLOWED})
        self.assertEqual((got['ran'], got['guard_hits']), (1, 1))
        self.assertNotEqual(got['code'], 0)
        self.assertIn('1 default native port hit(s)', got['output'])
        self.assertIn('OK', got['output'], 'unittest itself passed')

    def test_a_caught_pod_write_during_import_fails_the_unit(self):
        with tempfile.TemporaryDirectory() as d:
            state = pathlib.Path(d) / 'pod'
            (state / 'objectives').mkdir(parents=True)
            with patch.dict(os.environ, {'POD_STATE_HOME': str(state)}):
                got = self.unit({'test_probe.py': '''
                    import support
                    import os, pathlib, unittest
                    from ce_pod_reads import pod_objectives_home
                    try:
                        root = pod_objectives_home(home=pathlib.Path(os.environ['POD_STATE_HOME']).parent / 'fixture')
                        (root / 'leaked.jsonl').write_text('fake')
                    except Exception:
                        pass
                    class T(unittest.TestCase):
                        def test_ok(self):
                            self.assertTrue(True)
                '''})
            self.assertFalse((state / 'objectives' / 'leaked.jsonl').exists())
        self.assertEqual((got['ran'], got['guard_hits']), (1, 1), got['output'])
        self.assertNotEqual(got['code'], 0)
        self.assertIn('live Pod state', got['output'])
        self.assertIn('OK', got['output'], 'unittest itself passed')

    def test_a_clean_unit_passes_with_no_hits(self):
        got = self.unit({'test_probe.py': '''
            import unittest
            import support
            class T(unittest.TestCase):
                def test_ok(self):
                    self.assertTrue(True)
        '''})
        self.assertEqual((got['code'], got['guard_hits']), (0, 0), got['output'])

    def test_a_mocked_unit_without_the_guard_fails(self):
        got = self.unit({'support.py': '# no guard\n', 'test_probe.py': '''
            import unittest
            class T(unittest.TestCase):
                def test_ok(self):
                    self.assertTrue(True)
        '''})
        self.assertNotEqual(got['code'], 0)
        self.assertIn('native-port guard was not armed', got['output'])

    def test_a_caught_urlopen_of_the_network_fails_the_unit(self):
        got = self.unit({'test_probe.py': '''
            import unittest, urllib.request
            import support
            class T(unittest.TestCase):
                def test_caught(self):
                    try:
                        urllib.request.urlopen('https://example.invalid/test')
                    except Exception:
                        pass
        '''})
        self.assertNotEqual(got['code'], 0)
        self.assertEqual(got['guard_hits'], 1)
        self.assertIn('urlopen of https://example.invalid/test', got['output'])

    def test_unreadable_hit_lines_still_count(self):
        rt = support.tool('run-tests')
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'hits'
            self.assertEqual(rt.guard_hits(path), [])
            path.write_text('{"port": "sudo", "test": "t", "detail": "runs sudo"}\nnot json\n')
            self.assertEqual(rt.guard_hits(path), ['sudo in t: runs sudo', 'unreadable hit record: not json'])

    def test_a_caught_host_om_file_open_fails_the_unit(self):
        for target in ('/run/ce-admin/om/om.json', '/run/ce-admin/om-refresh/refresh.req'):
            with self.subTest(target=target):
                got = self.unit({'test_probe.py': f'''
                    import pathlib, unittest
                    import support
                    class T(unittest.TestCase):
                        def test_caught(self):
                            try:
                                pathlib.Path({target!r}).read_bytes()
                            except Exception:
                                pass
                '''})
                self.assertNotEqual(got['code'], 0, got['output'])
                self.assertEqual(got['guard_hits'], 1, got['output'])
                self.assertIn(target, got['output'])

    def test_a_native_guard_without_install_fails_with_module_diagnostics(self):
        body = '# incomplete native_guard fixture\nMARKER = "secret-value-must-not-appear"\n'
        got = self.unit({
            'native_guard.py': body,
            'test_probe.py': '''
                import unittest
                import support
                class T(unittest.TestCase):
                    def test_ok(self):
                        self.assertTrue(True)
            ''',
        })
        self.assertNotEqual(got['code'], 0, got['output'])
        self.assertIn('ImportError: native_guard missing install:', got['output'])
        self.assertIn('native_guard.py', got['output'])
        self.assertIn('spec=', got['output'])
        self.assertIn('cached=', got['output'])
        self.assertIn(f'size={len(body.encode())}', got['output'])
        self.assertIn(f'sha256={support.sha256(body.encode()).hexdigest()}', got['output'])
        self.assertIn("'MARKER'", got['output'])
        self.assertIn('sys_path=', got['output'])
        self.assertNotIn('secret-value-must-not-appear', got['output'])


class PodHostStateGuardTests(unittest.TestCase):
    def test_inherited_pod_state_roots_are_protected_after_fixture_env_changes(self):
        for variable, suffix in (('HOME', '.local/state/pod'), ('XDG_STATE_HOME', 'pod'), ('POD_STATE_HOME', '.')):
            with self.subTest(variable=variable), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d) / 'original'
                state = root / suffix
                state.mkdir(parents=True)
                (state / 'objective').write_text('original')
                with patch.dict(os.environ, {variable: str(root), 'CE_TEST_POD_PROTECTED': str(state)}):
                    got = run_child('''
                        import pathlib, tempfile
                        from unittest.mock import patch
                        protected = pathlib.Path(os.environ['CE_TEST_POD_PROTECTED'])
                        objective = protected / 'objective'
                        with tempfile.TemporaryDirectory() as tmp:
                            fixture = pathlib.Path(tmp) / 'pod'
                            fixture.mkdir()
                            candidate = fixture / 'candidate'
                            alias = fixture / 'alias'
                            alias.symlink_to(protected, target_is_directory=True)
                            with patch.dict(os.environ, dict.fromkeys(
                                    ('HOME', 'XDG_STATE_HOME', 'POD_STATE_HOME'), str(fixture))):
                                candidate.write_text('fixture')
                                fd = os.open(protected, os.O_RDONLY | os.O_DIRECTORY)
                                try:
                                    probes = [
                                        lambda: (protected / 'objectives').mkdir(),
                                        lambda: objective.write_text('leak'),
                                        lambda: os.close(os.open('new', os.O_CREAT | os.O_RDWR, dir_fd=fd)),
                                        lambda: (alias / 'leak').write_text('leak'),
                                        lambda: candidate.replace(protected / 'moved'),
                                        objective.unlink,
                                    ]
                                    results = [outcome(probe) for probe in probes]
                                finally:
                                    os.close(fd)
                                print(json.dumps({'results': results, 'original': objective.read_text(),
                                                  'fixture': candidate.read_text()}))
                    ''')
                self.assertEqual([row['result'] for row in got['results']], ['guarded'] * 6, got)
                self.assertEqual([row['port'] for row in got['results']], ['live Pod state'] * 6, got)
                self.assertEqual((got['original'], got['fixture']), ('original', 'fixture'))


class OmHostFileGuardTests(unittest.TestCase):
    """Live /run/ce-admin/om and /run/ce-admin/om-refresh files are refused in mocked runs and server OM globals
    default to a unique per-test temporary root."""

    def test_check_file_refuses_host_om_paths_and_allows_temp_paths(self):
        for path in ('/run/ce-admin/om', '/run/ce-admin/om/om.json', '/run/ce-admin/om/comms.ndjson',
                     '/run/ce-admin/om/roster.json', '/run/ce-admin/om-refresh',
                     '/run/ce-admin/om-refresh/refresh.req', '/var/run/ce-admin/om/om.json',
                     '/var/run/ce-admin/om-refresh/refresh.req'):
            with self.subTest(refused=path):
                found = g.check_file(path)
                self.assertIsNotNone(found)
                self.assertEqual(found[0], 'host file')
        for path in (tempfile.gettempdir() + '/om/om.json', tempfile.gettempdir() + '/om-refresh/refresh.req',
                     '/run/ce-admin/om-other/file.json', 3):
            with self.subTest(allowed=path):
                self.assertIsNone(g.check_file(path))

    def test_opening_host_om_files_is_guarded_even_when_caught(self):
        with tempfile.TemporaryDirectory() as d:
            hits = pathlib.Path(d) / 'hits'
            got = run_child('''
                import io, os, pathlib, tempfile, unittest
                tmp = pathlib.Path(tempfile.mkdtemp())
                link = tmp / 'linked-om.json'
                link.symlink_to('/run/ce-admin/om/om.json')
                probes = {
                    'open om.json': lambda: open('/run/ce-admin/om/om.json', 'rb'),
                    'io.open comms.ndjson': lambda: io.open('/run/ce-admin/om/comms.ndjson', 'r'),
                    'Path.read_bytes roster.json': lambda: pathlib.Path('/run/ce-admin/om/roster.json').read_bytes(),
                    'Path.write_text refresh.req': lambda: pathlib.Path('/run/ce-admin/om-refresh/refresh.req').write_text('1'),
                    'os.open om.json': lambda: os.open('/run/ce-admin/om/om.json', os.O_RDONLY),
                    'os.open refresh.req': lambda: os.open('/run/ce-admin/om-refresh/refresh.req', os.O_RDONLY),
                    'symlink to om.json': lambda: link.read_bytes(),
                }
                direct = {}
                for label, call in probes.items():
                    before = len(g.HITS)
                    raised = None
                    try:
                        call()
                    except g.DefaultNativePortCalled as exc:
                        raised = exc.port
                    direct[label] = {'raised': raised, 'hits': len(g.HITS) - before}

                temp_file = tmp / 'om.json'
                temp_file.write_text('ok')
                before_temp = len(g.HITS)
                temp_ok = temp_file.read_text() == 'ok' and len(g.HITS) == before_temp

                class Caught(unittest.TestCase):
                    def test_caught_om(self):
                        try:
                            open('/run/ce-admin/om/om.json', 'rb')
                        except Exception:
                            pass
                    def test_caught_refresh(self):
                        try:
                            pathlib.Path('/run/ce-admin/om-refresh/refresh.req').write_text('1')
                        except Exception:
                            pass
                result = unittest.TextTestRunner(stream=io.StringIO()).run(
                    unittest.defaultTestLoader.loadTestsFromTestCase(Caught))
                print(json.dumps({
                    'direct': direct,
                    'temp_ok': temp_ok,
                    'caught_failed': sorted(t.id().rsplit('.', 1)[1] for t, _ in result.failures + result.errors),
                    'caught_texts': [text for _, text in result.failures + result.errors],
                }))
            ''', hits=hits, prelude=True)
            recorded = [json.loads(line) for line in hits.read_text().splitlines()]
        for label, row in got['direct'].items():
            with self.subTest(probe=label):
                self.assertEqual(row['raised'], 'host file', row)
                self.assertEqual(row['hits'], 1, row)
        self.assertTrue(got['temp_ok'])
        self.assertEqual(got['caught_failed'], ['test_caught_om', 'test_caught_refresh'])
        self.assertTrue(all('DefaultNativePortCalled' in text for text in got['caught_texts']))
        self.assertEqual(len(recorded), len(got['direct']) + 2)

    def test_server_om_globals_default_to_unique_per_test_temp_roots_and_respect_live(self):
        mocked = run_child('''
            import io, json, pathlib, sys, unittest
            from unittest.mock import patch
            sys.path.insert(0, sys.argv[1])
            import support
            from ce_browser_ui import server
            names = ('OM_PROJECTION_PATH', 'OM_COMMS_PATH', 'OM_ROSTER_PATH', 'OM_REFRESH_REQUEST_PATH')
            seen = []
            override_ok = []
            class T(unittest.TestCase):
                def test_first(self):
                    vals = {n: str(getattr(server, n)) for n in names}
                    seen.append(vals)
                    custom = pathlib.Path(vals['OM_PROJECTION_PATH']).parent / 'custom.json'
                    with patch.object(server, 'OM_PROJECTION_PATH', custom):
                        override_ok.append(server.OM_PROJECTION_PATH == custom)
                    override_ok.append(str(server.OM_PROJECTION_PATH) == vals['OM_PROJECTION_PATH'])
                def test_second(self):
                    seen.append({n: str(getattr(server, n)) for n in names})
            result = unittest.TextTestRunner(stream=io.StringIO()).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(T))
            print(json.dumps({
                'ok': result.wasSuccessful(),
                'seen': seen,
                'override_ok': override_ok,
                'cleaned': [not pathlib.Path(row['OM_PROJECTION_PATH']).parents[1].exists() for row in seen],
            }))
        ''', prelude=False)
        self.assertTrue(mocked['ok'], mocked)
        self.assertEqual(mocked['override_ok'], [True, True])
        self.assertEqual(len(mocked['seen']), 2)
        roots = [str(pathlib.Path(row['OM_PROJECTION_PATH']).parents[1]) for row in mocked['seen']]
        self.assertNotEqual(roots[0], roots[1])
        for row in mocked['seen']:
            for value in row.values():
                self.assertFalse(value.startswith('/run/ce-admin/'), value)
        self.assertEqual(mocked['cleaned'], [True, True])

        live = run_child('''
            import builtins, io, json, os, sys
            before = (builtins.open, io.open, os.open)
            sys.path.insert(0, sys.argv[1])
            import support
            from ce_browser_ui import server
            print(json.dumps({
                'open_same': [builtins.open is before[0], io.open is before[1], os.open is before[2]],
                'om': str(server.OM_PROJECTION_PATH),
                'refresh': str(server.OM_REFRESH_REQUEST_PATH),
            }))
        ''', live=True, prelude=False)
        self.assertEqual(live['open_same'], [True, True, True])
        self.assertEqual(live['om'], '/run/ce-admin/om/om.json')
        self.assertEqual(live['refresh'], '/run/ce-admin/om-refresh/refresh.req')


if __name__ == '__main__':
    unittest.main()
