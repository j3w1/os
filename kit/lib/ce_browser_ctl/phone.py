"""The dev phone's keyed ADB route and independent input lease."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
import pathlib
import re
import shlex
import stat
import struct

from . import files, policy
from .control import Control, Refused, Session
from .fold_rfb import QUALITY
from .mcp import text_result

NAME = 'dev phone'
FOLD = 'phone'
ADB_SOCKET = pathlib.Path('/run/ce-dev-phone-api/adb.sock')
READY = pathlib.Path('/run/ce-dev-phone/ready')
SERIAL = '127.0.0.1:5555'
PACKAGE = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+\Z')
KEY = re.compile(r'(?:KEYCODE_[A-Z0-9_]+|[0-9]{1,3})\Z')
PIXELS = {'tap': {'x', 'y'}, 'swipe': {'x', 'y', 'end_x', 'end_y'}}
FIELDS = {'connect': set(), 'screenshot': set(), 'ui_text': set(), **PIXELS, 'type': {'text'},
          'key': {'key'}, 'shell': {'argv'}, 'install': {'path'}, 'launch': {'package'}, 'uninstall': {'package'}}
FULL_SCREEN_ACTIONS = frozenset({'tap', 'swipe', 'type', 'key'})
OUTPUT_CAP = 2 * 1024 * 1024
SHELL_STDERR_CAP = 512
IMAGE_CAP = 12 * 1024 * 1024
ADB_VERSION = b'0029'
START_WAIT = 8
# Earlier controllers issued only nonnegative versions. Keep migrated overrides in a separate range.
LEGACY_ROUTE_VERSION = -(2 ** 52)


@dataclass(frozen=True)
class AppPhoneSelection:
    package: str
    phone: str | None = None
    route: str | None = None


class PhoneRoutes:
    """Exact Android package routes and the owner's private device preferences."""

    targets = {NAME: ('adb',), FOLD: ('adb', 'vnc')}
    defaults = {'com.example.metaapp': (NAME, 'adb'), 'com.whatsapp': (FOLD, 'adb')}

    def __init__(self, path):
        self.path = path
        data = files.read_json(path)
        data = data if isinstance(data, dict) else {}
        self.overrides = {package: target for package, target in data.items()
                          if PACKAGE.fullmatch(package) and isinstance(target, list) and len(target) == 2
                          and isinstance(target[0], str) and target[1] in self.targets.get(target[0], ())}
        versions = data.get('_versions')
        versions = versions if isinstance(versions, dict) else {}
        self.versions = {}
        for package in self.overrides:
            version = versions.get(package)
            self.versions[package] = version if type(version) is int and version else LEGACY_ROUTE_VERSION
        self.selection_versions = {}
        qualities = data.get('_vnc_quality')
        qualities = qualities if isinstance(qualities, dict) else {}
        self.qualities = {phone: quality for phone, quality in qualities.items()
                          if 'vnc' in self.targets.get(phone, ()) and isinstance(quality, str) and quality in QUALITY}
        quality_versions = data.get('_vnc_quality_versions')
        quality_versions = quality_versions if isinstance(quality_versions, dict) else {}
        self.quality_versions = {}
        for phone in set(self.qualities) | set(quality_versions):
            if 'vnc' not in self.targets.get(phone, ()):
                continue
            version = quality_versions.get(phone)
            if type(version) is int and version and -(2 ** 53) < version < 2 ** 53:
                self.quality_versions[phone] = version
            elif phone in self.qualities:
                self.quality_versions[phone] = LEGACY_ROUTE_VERSION

    def write(self, overrides, versions, qualities, quality_versions):
        data = {**overrides, '_versions': versions}
        if qualities:
            data['_vnc_quality'] = qualities
        if quality_versions:
            data['_vnc_quality_versions'] = quality_versions
        files.atomic_json(self.path, data)

    def vnc_quality(self, phone):
        return self.qualities.get(phone, 'lq') if 'vnc' in self.targets.get(phone, ()) else None

    def vnc_quality_version(self, phone):
        return self.quality_versions.get(phone, 0) if 'vnc' in self.targets.get(phone, ()) else None

    def save_vnc_quality(self, phone, quality, *, expected_version):
        previous = self.vnc_quality(phone)
        if previous is None or not isinstance(quality, str) or quality not in QUALITY:
            raise Refused('invalid', 'Choose LQ, MQ or HQ for phone.', reason='invalid_quality')
        if type(expected_version) is not int or not -(2 ** 53) < expected_version < 2 ** 53:
            raise Refused('invalid', 'Use the current phone picture quality version.', reason='invalid_quality_version')
        current_version = self.vnc_quality_version(phone)
        if expected_version != current_version:
            raise Refused('stale_quality', 'phone picture quality changed. Reload and try again.',
                          reason='quality_version_mismatch')
        next_version = 1 if current_version == -1 else current_version + 1
        if not next_version or not -(2 ** 53) < next_version < 2 ** 53:
            raise Refused('phone_quality_save', 'phone picture quality version reached its limit.',
                          reason='quality_version_limit')
        qualities = {**self.qualities, phone: quality}
        quality_versions = {**self.quality_versions, phone: next_version}
        try:
            self.write(self.overrides, self.versions, qualities, quality_versions)
        except OSError:
            raise Refused('phone_quality_save', 'The controller could not save the picture quality.') from None
        self.qualities = qualities
        self.quality_versions = quality_versions
        return quality, next_version

    @staticmethod
    def effective_target(preferred, transport, phone, route):
        if phone is None:
            phone = FOLD if route == 'vnc' else preferred
        if route is None:
            route = transport if phone == preferred else 'adb'
        return phone, route

    def resolve(self, package, *, phone=None, route=None):
        if not isinstance(package, str) or not PACKAGE.fullmatch(package):
            raise Refused('invalid', 'Enter the exact Android package name.')
        saved = self.overrides.get(package, self.defaults.get(package, (FOLD, 'vnc')))
        phone, route = self.effective_target(*saved, phone, route)
        if not isinstance(phone, str) or route not in self.targets.get(phone, ()):
            raise Refused('invalid', 'Choose a phone and an available route.')
        return phone, route

    @staticmethod
    def selection(package, phone, route):
        if phone is None and route is None:
            return package
        # Explicit dev always uses ADB and explicit VNC always uses phone.
        if (phone == FOLD and route is None) or (phone is None and route == 'adb'):
            return AppPhoneSelection(package, phone, route)
        return None

    def version(self, package):
        if isinstance(package, AppPhoneSelection):
            return self.selection_versions.get(package, 0)
        return self.versions.get(package, 0)

    def check(self, package, version):
        if self.version(package) != version:
            raise Refused('stale_route', 'The app route changed. Select it again before sending input.')

    def save(self, package, phone, route):
        previous = self.resolve(package)
        if previous == (phone, route):
            return None
        overrides = {**self.overrides, package: [phone, route]}
        version = self.version(package) + 1
        versions = {**self.versions, package: version}
        try:
            self.write(overrides, versions, self.qualities, self.quality_versions)
        except OSError:
            raise Refused('phone_route_save', 'The controller could not save the app route.') from None
        self.overrides, self.versions = overrides, versions
        affected = {package}
        for choice in (AppPhoneSelection(package, phone=FOLD), AppPhoneSelection(package, route='adb')):
            before = self.effective_target(*previous, choice.phone, choice.route)
            after = self.effective_target(phone, route, choice.phone, choice.route)
            if before != after:
                self.selection_versions[choice] = version
                affected.add(choice)
        return previous[0], affected


class ShellExit(Refused):
    def __init__(self, status, phone=NAME):
        super().__init__('phone_adb', f'The {phone} ADB operation exited with status {status}.')
        self.status = status


def screenshot_size(data, phone):
    if len(data) < 24 or data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        raise Refused('phone_adb', f'The {phone} did not return a PNG screenshot.')
    width, height = struct.unpack_from('>II', data, 16)
    if not 0 < width <= 16384 or not 0 < height <= 16384:
        raise Refused('phone_adb', f'The {phone} returned an invalid screen size.')
    return width, height


def phone_adb_detail(error, phase):
    # Only fixed phases, bounded statuses and scrubbed details supplied by the phone code.
    failure = getattr(error, 'connect_failure', None) or error
    detail = {'phase': phase, **failure.details}
    if hasattr(error, 'launch_receipt'):
        detail['receipt'] = error.launch_receipt
    return ' '.join(f'{key}={detail[key]}' for key in
                    ('phase', 'dump_status', 'exit_status', 'stderr', 'reason', 'cause', 'errno', 'receipt', 'display_listing')
                    if key in detail)


ADB_CHOOSER = re.compile(rb'\b(?:ResolverActivity|ChooserActivity)\b')


def adb_diagnostics(stderr, exit_status=None):
    details = {} if exit_status is None else {'exit_status': exit_status}
    if stderr:
        if ADB_CHOOSER.search(stderr):
            details['stderr'] = 'Android reported an app chooser.'
        elif b'permission denied' in stderr.lower() or b'permission denial' in stderr.lower():
            details['stderr'] = 'Permission denied.'
        else:
            details['stderr'] = 'other stderr omitted'
    return details


def annotate_adb_failure(error, stderr):
    if error.code != 'phone_adb':
        return
    status = error.status if isinstance(error, ShellExit) else None
    error.details.update(adb_diagnostics(stderr, status))
    reasons = {
        'ADB server refused the request.': 'adb_server_refused',
        'ADB connection ended during the operation.': 'adb_connection_ended',
        'ADB socket is unavailable.': 'adb_socket_unavailable',
        'did not finish the ADB operation in time.': 'adb_timeout',
        'returned more output than this call can carry.': 'adb_output_limit',
        'returned an invalid shell response.': 'adb_invalid_reply',
    }
    reason = next((name for ending, name in reasons.items() if str(error).endswith(ending)), None)
    if reason:
        error.details.setdefault('reason', reason)


async def request(reader, writer, command, *, on_fail=None):
    payload = command.encode()
    if len(payload) > 65535:
        raise Refused('phone_adb', 'The dev phone command is too large.')
    writer.write(f'{len(payload):04x}'.encode() + payload)
    await writer.drain()
    status = await reader.readexactly(4)
    if status != b'OKAY':
        if status == b'FAIL' and on_fail is not None:
            await on_fail(reader)
        raise Refused('phone_adb', 'The dev phone ADB server refused the request.')


class Adb:
    """The private ADB socket, with no client process or automatic server management."""

    name = NAME

    def __init__(self, path=ADB_SOCKET, *, serial=SERIAL):
        self.path = path
        self.serial = serial
        self.writers = []

    @property
    def writer(self):
        return self.writers[-1] if self.writers else None

    def interrupt(self):
        for writer in self.writers:
            writer.transport.abort()

    @asynccontextmanager
    async def channel(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.writers.append(writer)
        try:
            yield reader, writer
        finally:
            # Closing the admitted connection is synchronous, even under repeated cancellation.
            writer.transport.abort()
            self.writers.remove(writer)

    async def version(self):
        async with self.channel() as (reader, writer):
            await request(reader, writer, 'host:version')
            if await reader.readexactly(8) != b'0004' + ADB_VERSION:
                raise Refused('phone_adb', f'The {self.name} ADB server uses an unsupported protocol version.')

    async def connect(self, timeout=START_WAIT):
        try:
            async with asyncio.timeout(timeout):
                await self.version()
                async with self.channel() as (reader, writer):
                    await request(reader, writer, 'host:transport:' + self.serial)
            return True
        except TimeoutError:
            return False
        except (OSError, asyncio.IncompleteReadError):
            raise Refused('phone_adb', f'The {self.name} ADB socket is unavailable.') from None

    async def shell(self, command, *, timeout=30, cap=OUTPUT_CAP, apk=None, size=0, stderr=None,
                    before_dispatch=lambda: None, before_write=None):
        try:
            async with asyncio.timeout(timeout):
                await self.version()
                async with self.channel() as (reader, writer):
                    await request(reader, writer, 'host:transport:' + self.serial)
                    if before_write is not None:
                        # Keep this transport admitted while phone verifies the display on its read socket.
                        await before_write()
                    before_dispatch()
                    await request(reader, writer, 'shell,v2,raw:' + command)
                    if apk is not None:
                        await self.send_apk(writer, apk, size)
                    writer.write(struct.pack('<BI', 4, 0))
                    await writer.drain()
                    return await self.shell_output(reader, cap, stderr=stderr, phone=self.name)
        except TimeoutError:
            raise Refused('phone_adb', f'The {self.name} did not finish the ADB operation in time.') from None
        except (OSError, asyncio.IncompleteReadError):
            raise Refused('phone_adb', f'The {self.name} ADB connection ended during the operation.') from None

    @staticmethod
    async def send_apk(writer, apk, remaining):
        while remaining:
            data = apk.read(min(remaining, 65536))
            if not data:
                raise Refused('upload_path', 'The APK changed during transfer.')
            writer.write(struct.pack('<BI', 0, len(data)) + data)
            await writer.drain()
            remaining -= len(data)

    @staticmethod
    async def shell_output(reader, cap, *, stderr=None, phone=NAME):
        output = bytearray()
        remaining = cap
        while True:
            kind, size = struct.unpack('<BI', await reader.readexactly(5))
            if size > remaining:
                raise Refused('phone_adb', 'The dev phone returned more output than this call can carry.')
            data = await reader.readexactly(size)
            remaining -= size
            if kind == 1:
                output.extend(data)
            elif kind == 3 and size == 1:
                if data[0]:
                    raise ShellExit(data[0], phone)
                return bytes(output)
            elif kind == 2:
                if stderr is not None and len(stderr) < SHELL_STDERR_CAP:
                    stderr.extend(data[:SHELL_STDERR_CAP - len(stderr)])
            else:
                raise Refused('phone_adb', 'The dev phone returned an invalid shell response.')


class Phone:
    name = NAME
    state_file = 'phone-dev.json'
    optional_fields = {}

    def __init__(self, config, *, adb=None, ready=READY):
        self.config, self.adb, self.ready = config, adb or Adb(), ready
        self.control = Control(config.state / self.state_file)
        self.control.listeners.append(self.interrupt)
        self.control.absence_started = lambda absence: absence.update(password=False)
        self.views = {}
        self.bounds = {}
        self.connected = None
        self.connected_app = self.connecting_app = None
        self.active = None
        self._browser_owner = False

    def interrupt(self, reason):
        self.connected = None
        self.connected_app = None
        self.bounds.clear()
        for view in self.views.values():
            view.desktop_epoch = None
        self.adb.interrupt()
        if self.active is not None and self.active is not asyncio.current_task():
            self.active.cancel(reason)

    def app_route_changed(self, affected):
        lease = self.control.lease
        connected = self.connected_app in affected and self.connected is not None and self.connected[0] is lease
        if connected or self.connecting_app in affected:
            self.control.advance('phone_route_changed')
            if lease is not None:
                self.control.release(lease.session)

    def session_closed(self, session):
        view = self.views.pop(session, None)
        if view is not None:
            self.bounds.pop(view, None)
            if self.control.lease is not None and self.control.lease.session is view:
                self.interrupt('session closed')
            self.control.session_closed(view)

    @property
    def browser_owns_control(self):
        return self._browser_owner and self.control.mode == 'owner'

    def owner_change(self, reason, *, by='owner', release_reason='button', from_browser=False):
        if reason == 'takeover':
            if self.control.mode == 'agents':
                self._browser_owner = from_browser
            self.control.takeover('owner')
        elif reason == 'stop':
            self._browser_owner = False
            self.control.stop_agents('owner')
        elif reason == 'resume':
            self._browser_owner = False
            self.control.resume(by, release_reason)

    def check_presence(self):
        reason = self.control.release_due()
        if not self.browser_owns_control and reason is not None and reason != 'idle':
            self.owner_change('resume', by='owner_presence', release_reason=reason)
            return reason
        return None

    def generation(self):
        try:
            mark = self.ready.stat()
        except OSError:
            return None
        if stat.S_ISREG(mark.st_mode):
            return mark.st_dev, mark.st_ino, mark.st_mtime_ns
        return None

    def has_connection(self, lease):
        return self.connected is not None and self.connected[0] is lease and self.connected[1] == self.generation()

    def status(self):
        if self.generation() is not None:
            return 'adb'
        return 'starting' if self.ready.parent.is_dir() else 'stopped'

    def describe(self):
        return {'phone': self.name, 'route': self.route_name(), 'status': self.status()}

    def route_name(self):
        return 'adb'

    def routes(self):
        return PhoneRoutes.targets[self.name]

    async def connect_route(self, session, args, *, before_dispatch=lambda: None):
        before_dispatch()
        return await self.adb.connect()

    def view_for(self, session):
        if session not in self.views:
            self.views[session] = Session(id=session.id, principal=session.principal, label=session.label)
        return self.views[session]

    def unavailable(self, session, args):
        if self.status() == 'starting':
            return text_result({'phone': self.name, 'status': 'starting', 'connected': False})
        raise Refused('phone_adb', f'The {self.name} did not start in the time allowed for this call.')

    async def tool(self, session, args, *, package=None, routes=None, route_scope=None, check_target=None):
        action = args.get('action')
        if action in ('list', 'status') and set(args) == {'action'}:
            return text_result({'phones': [self.describe()]})
        if (not isinstance(action, str) or action not in FIELDS
                or set(args) - {'route'} - self.optional_fields.get(action, set())
                != FIELDS[action] | {'action', 'phone'}):
            raise Refused('invalid', 'Use the fields for the requested phone action.')
        if args['phone'] != self.name or args.get('route', 'adb') not in self.routes():
            raise Refused('invalid', f'Choose {self.name} and an available route.')
        view = self.view_for(session)
        control = self.control
        control.tick()
        epoch = control.epoch

        async def admitted():
            self.active = asyncio.current_task()
            lease = control.lease

            def check():
                if view.closed or control.epoch != epoch or control.lease is not lease:
                    raise Refused('phone_interrupted', 'Phone control changed during the operation.')
                if route_scope is not None:
                    routes.check(*route_scope)

            def check_connection():
                check()
                if not self.has_connection(lease):
                    raise Refused('phone_disconnected', f'Connect again and take a fresh screenshot of {self.name}.')
                if check_target is not None:
                    check_target()

            try:
                if action == 'connect':
                    check()
                    self.connected = None
                    self.connected_app = None
                    self.connecting_app = route_scope[0] if route_scope is not None else None
                    connected = await self.connect_route(session, args, before_dispatch=check)
                    check()
                    if not connected:
                        return self.unavailable(session, args)
                    generation = self.generation()
                    if generation is None:
                        raise Refused('phone_disconnected', f'The {self.name} stopped while connecting.')
                    if package is not None and self.route_name() == 'adb':
                        def check_launch():
                            check()
                            if self.generation() != generation:
                                raise Refused('phone_disconnected', f'The {self.name} changed before app launch.')

                        await self.action(view, 'launch', {'package': package}, epoch, check_launch)
                        check_launch()
                    connected_epoch = control.advance('phone_connected')
                    self.connected = lease, generation
                    self.connected_app = self.connecting_app
                    return text_result({'phone': self.name, 'route': self.route_name(), 'connected': True,
                                        'epoch': connected_epoch, **({'package': package} if package else {})})
                check_connection()
                if 'route' in args and args['route'] != self.route_name():
                    raise Refused('phone_disconnected', 'Connect on the chosen phone route first.')
                result = await self.action(view, action, args, epoch, check_connection)
                check_connection()
                return result
            except asyncio.CancelledError:
                if view.closed or control.epoch != epoch:
                    raise Refused('phone_interrupted', 'Phone control changed during the operation.') from None
                raise
            finally:
                self.active = None
                self.connecting_app = None
                if action == 'connect' and control.lease is lease and not self.has_connection(lease):
                    control.release(view)

        try:
            if action != 'connect' and (control.lease is None or not self.has_connection(control.lease)
                                        or control.lease.session is not view):
                control.check(view, mutating=True)
                raise Refused('phone_disconnected', f'Connect and take a fresh screenshot of {self.name} first.')
            return await control.run_input(view, self.name, admitted, arrival=epoch,
                                           view='desktop' if action in FULL_SCREEN_ACTIONS else None)
        except Refused as error:
            if error.code == 'stale_view' and error.details.get('reason') != 'display_changed':
                raise Refused('stale_view', f'Take a browser_phone screenshot of {self.name} first.',
                              **error.details) from None
            if error.code == 'lease_held':
                raise Refused('lease_held', f'Another agent holds {self.name}. Wait for that turn to finish.') from None
            raise

    async def capture(self, before_dispatch):
        data = await self.adb.shell('screencap -p', cap=IMAGE_CAP, before_dispatch=before_dispatch)
        return data, screenshot_size(data, self.name)

    async def action(self, view, action, args, epoch, before_dispatch):
        if action == 'screenshot':
            data, size = await self.capture(before_dispatch)
            return self.observed_screenshot(view, data, *size, epoch)

        if action == 'install':
            fd = files.open_upload(self.config, view.principal.kind, args['path'])
            with os.fdopen(fd, 'rb') as apk:
                size = os.fstat(apk.fileno()).st_size
                if not 0 < size <= policy.MAX_UPLOAD_BYTES:
                    raise Refused('upload_path', 'The APK must be a nonempty file within the upload limit.')
                result = await self.adb.shell(f'cmd package install -r -S {size}', apk=apk, size=size,
                                              timeout=120, before_dispatch=before_dispatch)
        else:
            result = await self.adb.shell(self.command(view, action, args), before_dispatch=before_dispatch)
        return text_result({'done': action, 'output': result.decode('utf-8', 'replace'), 'epoch': epoch})

    def arm_picture(self, view, width, height, epoch):
        self.bounds[view] = width, height
        self.control.observed(view, 'desktop', epoch)

    def observed_screenshot(self, view, data, width, height, epoch, *, mime='image/png', arm=True):
        if arm:
            self.arm_picture(view, width, height, epoch)
        return {'content': [{'type': 'image', 'mimeType': mime, 'data': base64.b64encode(data).decode()},
                            {'type': 'text', 'text': f'{width} x {height}, epoch {epoch}'}], 'isError': False}

    def coordinates(self, view, action, args):
        width, height = self.bounds[view]
        for field in PIXELS[action]:
            value = args[field]
            if type(value) is not int or not 0 <= value < (width if field.endswith('x') else height):
                raise Refused('invalid', 'Use pixel coordinates from the phone screenshot.')
        coords = ('x', 'y') if action == 'tap' else ('x', 'y', 'end_x', 'end_y')
        return tuple(args[field] for field in coords)

    def command(self, view, action, args):
        if action in PIXELS:
            return 'input ' + action + ' ' + ' '.join(map(str, self.coordinates(view, action, args)))
        if action == 'type':
            value = args['text']
            if not isinstance(value, str) or not value or len(value) > 4000 or '\x00' in value:
                raise Refused('invalid', 'Enter 1 to 4000 characters.')
            return 'input text ' + shlex.quote(value.replace(' ', '%s'))
        if action == 'key':
            key = args['key']
            if not isinstance(key, str) or not KEY.fullmatch(key):
                raise Refused('invalid', 'Use an Android key code.')
            return 'input keyevent ' + key
        if action == 'ui_text':
            path = '/data/local/tmp/ce-dev-phone-ui.xml'
            return f'uiautomator dump {path} >/dev/null && cat {path} && rm {path}'
        if action == 'shell':
            argv = args['argv']
            if (not isinstance(argv, list) or not 1 <= len(argv) <= 32
                    or not all(isinstance(word, str) and len(word) <= 4096 and '\x00' not in word for word in argv)):
                raise Refused('invalid', 'Enter 1 to 32 Android shell arguments.')
            return shlex.join(argv)
        package = args['package']
        if not isinstance(package, str) or not PACKAGE.fullmatch(package):
            raise Refused('invalid', 'Enter the Android package name.')
        if action == 'launch':
            return shlex.join(('monkey', '-p', package, '-c', 'android.intent.category.LAUNCHER', '1'))
        return 'pm uninstall ' + shlex.quote(package)
