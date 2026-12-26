"""OM Browser configuration for the owner's workstation.

The unit arguments and activated sockets bind the browser. Client requests cannot
select a different instance. Templates use the values from Instance.placeholders().
"""
from __future__ import annotations

import dataclasses
import json
import contextlib
import contextvars
import os
import stat
import pathlib
import re

from ce_core import VIEWER_NAME as UNIFIED_VIEWER_NAME

OWNER = 'j3w1'
HOME = pathlib.Path('/home') / OWNER
#: The prefix every OM Browser template name starts with; an instance's file names swap it for its own prefix.
TEMPLATE_PREFIX = 'ce-browser'


@dataclasses.dataclass(frozen=True)
class Instance:
    name: str
    title: str                      # what the owner reads
    unit_prefix: str                # PREFIX.service, PREFIX-display.service, PREFIX-controller.socket, ...
    group: str                      # the private runtime folder's group (sysusers)
    runtime: pathlib.Path           # sockets only this instance's units can open: CDP, RFB, X, session bus, X cookie
    api: pathlib.Path               # root's folder for the controller's activated sockets
    display: str                    # the X display number
    data: pathlib.Path              # the profile and the session's keyring
    state: pathlib.Path             # the controller's state
    downloads: pathlib.Path         # the browser's download folder
    mcp_name: str                   # the agents' MCP server name
    hermes_name: str | None         # the Hermes-managed MCP server name, or None: Hermes does not get this instance
    settings: pathlib.Path          # the launcher's root-owned settings
    ui_settings: pathlib.Path       # the private UI's settings
    policies: pathlib.Path          # the managed Chromium policy folder bound into this browser only
    credential: pathlib.Path        # the keyring credential (systemd-creds, root only)
    context: str                    # ce_context label stem: '<stem>' (browser) and '<stem> CONTROLLER'
    viewer_port: int                # the default tailnet HTTPS port of its private UI
    tls_port: int                   # the loopback port of the viewer's TLS terminator socket for this instance
    cookie_suffix: str              # appended to the UI's session cookie name (cookies are not per port)
    cert_window: bool               # the vault broker's one-host certificate window applies to this browser

    @property
    def argv(self) -> str:
        """What its units append to every CE command line: nothing for main, so main's units stay as they were."""
        return '' if self.name == 'main' else ' --instance ' + self.name

    @property
    def slice(self) -> str:
        return self.unit_prefix + '.slice'

    @property
    def control_socket(self) -> pathlib.Path:
        return self.api / 'control.sock'

    @property
    def private_name(self) -> str:
        return UNIFIED_VIEWER_NAME

    @property
    def controller_context(self) -> str:
        return self.context + ' CONTROLLER'

    @property
    def profile(self) -> pathlib.Path:
        return self.data / 'profiles' / OWNER

    @property
    def session(self) -> pathlib.Path:
        return self.data / 'session'

    @property
    def backup_state(self) -> pathlib.Path:
        return pathlib.Path('/var/lib/ce-dev') / self.settings.stem

    @property
    def template_title(self) -> str:
        # Existing main template bytes are release policy; PES #183 owns its name changes.
        return 'OM Browser' if self.name == 'main' else self.title

    @property
    def geometry(self) -> str:
        return '1600x1000'

    def command(self, action: str) -> str:
        return 'sudo omctl host browser' + self.argv + ' ' + action + ' apply'

    def launcher_paths(self) -> dict:
        """Bindings for one invocation of the shared launcher; executable and kit paths are shared."""
        return dict(RUNTIME=self.runtime, DISPLAY=self.display, XAUTH=self.runtime / 'xauth',
                    X11_DIR=self.runtime / 'X11', VNC_SOCKET=self.runtime / 'vnc.sock',
                    CDP_SOCKET=self.runtime / 'cdp.sock', BUS_SOCKET=self.runtime / 'bus',
                    XDG_RUNTIME=self.runtime / 'runtime', DATA=self.data, PROFILE=self.profile,
                    SESSION=self.session, STATE=self.state, DOWNLOADS=self.downloads, SETTINGS=self.settings,
                    GEOMETRY=self.geometry)

    def unit(self, suffix: str = '') -> str:
        """unit('') -> 'ce-browser.service'; unit('-display') -> 'ce-browser-display.service'."""
        return self.unit_prefix + suffix + '.service'

    def file_name(self, template_name: str) -> str:
        if not template_name.startswith(TEMPLATE_PREFIX):
            raise ValueError('not an OM Browser template: ' + template_name)
        return self.unit_prefix + template_name[len(TEMPLATE_PREFIX):]

    def placeholders(self) -> dict:
        return {'@I_NAME@': self.name, '@I_TITLE@': self.title, '@I_PREFIX@': self.unit_prefix,
                '@I_SLICE@': self.slice, '@I_GROUP@': self.group, '@I_RUNTIME@': str(self.runtime),
                '@I_API@': str(self.api), '@I_DISPLAY@': self.display, '@I_DATA@': str(self.data),
                '@I_STATE@': str(self.state), '@I_DOWNLOADS@': str(self.downloads), '@I_POLICIES@': str(self.policies),
                '@I_CREDENTIAL@': str(self.credential), '@I_ARGV@': self.argv, '@I_TLS_PORT@': str(self.tls_port),
                '@I_CREDENTIAL_DIR@': str(self.credential.parent), '@I_UI_SETTINGS@': str(self.ui_settings),
                '@I_X_SOCKET@': str(self.runtime / 'X11' / ('X' + self.display.lstrip(':'))),
                '@I_TEMPLATE_TITLE@': self.template_title, '@I_CPU_WEIGHT@': '100',
                '@I_RESERVATION@': '', '@I_STAGE_D_CONDITION@': '',
                '@I_DOWNLOAD_MOUNT_CHECK@': (
                    'ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-launch '
                    'download-mount-check\n'),
                '@I_DOWNLOADS_BIND@': str(self.downloads),
                '@I_CHROMIUM_LAYOUT@': '<maximized>yes</maximized>'}


MAIN = Instance(
    name='main', title='OM Browser', unit_prefix='ce-browser', group='ce-browser',
    runtime=pathlib.Path('/run/ce-browser'), api=pathlib.Path('/run/ce-browser-api'), display=':47',
    data=HOME / '.local/share/ce-browser', state=HOME / '.local/state/ce-browser', downloads=HOME / 'Downloads/ce-browser',
    mcp_name='ce-browser', hermes_name='CE-Browser',
    settings=pathlib.Path('/etc/ce-dev/browser.json'), ui_settings=pathlib.Path('/etc/ce-dev/browser-ui.json'),
    policies=pathlib.Path('/etc/ce-dev/browser-policies'),
    credential=pathlib.Path('/etc/ce-dev/browser/keyring.cred'), context='CE BROWSER',
    viewer_port=443, tls_port=443, cookie_suffix='', cert_window=True)
INSTANCES = {MAIN.name: MAIN}
NAMES = tuple(INSTANCES)


def browser_policy(template: str, instance=None) -> str:
    """Only checked session staging copies are natively readable, even with no engine attached."""
    instance = resolve(instance)
    policy = json.loads(template)
    if 'URLBlocklist' in policy:
        # Installers may already have expanded the placeholder to a bare dot.
        policy['URLBlocklist'] = [
            '.' + UNIFIED_VIEWER_NAME if entry == '.@WEB_ADDRESS@' else entry
            for entry in policy['URLBlocklist']
            if UNIFIED_VIEWER_NAME or entry not in ('.@WEB_ADDRESS@', '.')
        ]
    policy['URLAllowlist'] = [instance.downloads.as_uri() + '/.ce-uploads/session-']
    return json.dumps(policy, indent=2) + '\n'

# Only command entry points set this scope, from their argv. Controller connections use an explicit
# Config.for_instance instead; neither a tool argument nor a request field changes this binding.
_CURRENT = contextvars.ContextVar('ce_dev_browser_instance', default=MAIN)


def current() -> Instance:
    return _CURRENT.get()


def prose(text: str) -> str:
    """Bind static human messages to this invocation; callers never pass account data or file contents here.

    Main retains its existing messages. Installed identifiers in paths remain literal.
    """
    instance = current()
    if instance.name == 'main':
        return text
    text = text.replace('OM Browser', instance.title).replace('OM Browser', instance.title).replace('CE BROWSER', instance.title)
    text = text.replace("CE's", "OS's").replace('CE marker', 'OS marker').replace('CE set up', 'OS set up')
    text = text.replace('ce-browser-session.service', instance.unit('-session'))
    text = text.replace('ce-browser.service', instance.unit())
    return re.sub(r'omctl host browser (?!\-\-instance[ =])',
                  'omctl host browser' + instance.argv + ' ', text)


def resolve(instance=None) -> Instance:
    if isinstance(instance, Instance):
        get(instance.name)
        return instance
    return current() if instance is None else get(instance)


@contextlib.contextmanager
def selected(instance):
    """Select a host/launcher invocation, restoring its caller even on a refusal (also across asyncio tasks)."""
    token = _CURRENT.set(resolve(instance))
    try:
        yield current()
    finally:
        _CURRENT.reset(token)


MAIN_ONLY = frozenset({'ce-browser-tls.socket', 'ce-browser-tls.service', 'ce-browser-tls-renew.service',
                       'ce-browser-tls-renew.timer', 'ce-browser-cert-window.service'})


def templates(folder, instance=None):
    """Yield the source path and installed name of each browser template."""
    instance = resolve(instance)
    for path in sorted(pathlib.Path(folder).iterdir()):
        if not path.is_file():
            continue
        if path.name.startswith(TEMPLATE_PREFIX) and (instance.cert_window or path.name not in MAIN_ONLY):
            yield path, instance.file_name(path.name)


def from_cgroup(cgroup: str, role: str = '') -> Instance | None:
    """An anchored browser unit (or its descendants), never a name nested under some other unit."""
    for instance in INSTANCES.values():
        pattern = r'^(?:0::)?/ce\.slice/' + re.escape(instance.slice) + '/' + re.escape(instance.unit(role)) + r'(?:/|$)'
        if re.search(pattern, cgroup):
            return instance
    return None


class UnknownInstance(ValueError):
    pass


def get(name: str | None) -> Instance:
    """The instance called `name` (None: main); anything else is refused, never guessed."""
    if name is None:
        return MAIN
    try:
        return INSTANCES[name]
    except (KeyError, TypeError):
        raise UnknownInstance('Unknown OM Browser instance ' + repr(name)[:40] + '; known: '
                              + ', '.join(NAMES) + '.') from None


def from_argv(argv: list) -> tuple:
    """(instance, the remaining arguments) from a command line that may carry `--instance NAME` once."""
    rest, name, seen = [], None, False
    args = list(argv)
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--instance' or arg.startswith('--instance='):
            if seen:
                raise UnknownInstance('--instance is given more than once.')
            seen = True
            if arg == '--instance':
                if i + 1 >= len(args):
                    raise UnknownInstance('--instance needs a name: ' + ', '.join(NAMES) + '.')
                name = args[i + 1]
                i += 2
                continue
            name = arg.split('=', 1)[1]
        else:
            rest.append(arg)
        i += 1
    return get(name), rest


def render(text: str, instance: Instance) -> str:
    """A template's text with the instance's values in its `@I_*@` placeholders. An unknown placeholder is an
    error, so a typo never installs a literal `@I_...@`."""
    for key, value in instance.placeholders().items():
        text = text.replace(key, value)
    if '@I_' in text:
        start = text.index('@I_')
        raise ValueError('unknown instance placeholder ' + text[start:start + 24].split('\n', 1)[0])
    return text


def of_context(label: str) -> Instance | None:
    """The instance a ce_context label belongs to, or None."""
    if not isinstance(label, str):
        return None
    for instance in INSTANCES.values():
        if label in (instance.context, instance.controller_context):
            return instance
    return None


def protected_json_file(path, *, private, refusal, unique):
    """Pin each directory and read a bounded, root-owned regular file without following links."""
    path = pathlib.Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise refusal('Unsafe configuration path.')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            s = os.fstat(fd)
            if s.st_uid != 0 or s.st_mode & 0o022:
                raise refusal('Configuration directory is not protected.')
        child = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(child, 'rb') as f:
            s = os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022 or s.st_nlink != 1:
                raise refusal('Configuration file is not protected.')
            if private and (stat.S_IMODE(s.st_mode) != 0o600 or s.st_gid != 0):
                raise refusal('Bootstrap permissions are unsafe.')
            raw = f.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise refusal('Configuration exceeds size bound.')
            return json.loads(raw, object_pairs_hook=unique)
    finally:
        os.close(fd)
