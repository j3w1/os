"""The phone's settings, control lease and one-time wireless-debugging setup."""
from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import re
import secrets
import shlex
import uuid
from xml.etree import ElementTree

from om_phone_cards import FOLD_PORT_HINT_TTL_S, FOLD_REPLY_NUMBERS, FOLD_SETUP_EXPIRY_S, PHONE_ID, phone_record

from .auth import AuthRefused
from .control import Refused, Session
from .fold_adb import FoldAdb, pairing_error, valid_debugging_port
from .mcp import FoldReadResult, text_result
from .phone import (ADB_CHOOSER, FOLD, IMAGE_CAP, OUTPUT_CAP, PACKAGE, PIXELS, SHELL_STDERR_CAP, Phone, ShellExit,
                    adb_diagnostics, annotate_adb_failure, screenshot_size)
from .tailnet import open_tailnet

UI_TEXT_FORMATS = ('raw', 'compact')
HIERARCHY_CAP = 512 * 1024
NODE_LIMIT = 160
LABEL_LIMIT = 160
DISPLAY_CAP = 32 * 1024
DISPLAY_QUERY = 'cmd display get-displays android.hardware.display.category.ALL_INCLUDING_DISABLED'
DISPLAY_ROW = re.compile(r'\s*Display id (\d{1,10}): DisplayInfo\{"[^"\r\n]*", (.+)\}, .*(isValid=(?:true|false))')
LAUNCH_INTENT = '-a android.intent.action.MAIN -c android.intent.category.LAUNCHER'
BOUNDS = re.compile(r'\[(-?[0-9]{1,5}),(-?[0-9]{1,5})\]\[(-?[0-9]{1,5}),(-?[0-9]{1,5})\]')
NODE_STATES = ('clickable', 'long-clickable', 'scrollable', 'checkable', 'checked', 'focusable', 'focused', 'selected')
# The wrapper exit codes identify its failure phase. The uiautomator status travels separately.
DUMP_PREPARE_FAILED = 73
CLEANUP_FAILED = 74
DUMP_FAILED = 75
DUMP_READ_FAILED = 76
DUMP_STDERR_CAP = SHELL_STDERR_CAP - 32  # leave room for the exit status receipt
DUMP_STATUS = re.compile(rb'uiautomator_status=([0-9]{1,3})')
DUMP_IDLE_STDERR = b'ERROR: could not get idle state.'
DUMP_IDLE_MESSAGE = (
    'Android could not get idle long enough for the phone UI dump. '
    'Let the current screen settle before retrying.'
)
SAFE_DUMP_STDERR = (
    DUMP_IDLE_STDERR,
    b'ERROR: null root node returned by UiTestAutomationBridge.',
)
XML_ENCODING = re.compile(r'''^\ufeff?<\?xml\s+[^?]*?\bencoding\s*=\s*(['"])([^'"]+)\1''')
REMOTE_ADB_FAILURES = {
    'connect_port': ('connection_refused', 'target_timeout'),
    'adb_transport': ('transport_refused', 'transport_offline', 'transport_closed', 'connection_closed'),
}
TAILSCALE_UNREACHABLE_MESSAGE = (
    "The phone's Tailscale does not answer. Open Tailscale on phone and check that it is connected."
)


@dataclasses.dataclass(frozen=True)
class FoldDisplay:
    logical: int
    physical: str
    width: int
    height: int
    rotation: int

    @property
    def panel(self):
        return self.logical, self.physical


def display_field(text, name, pattern):
    values = re.findall(r'(?:^|, )' + name + r'(?: ("[^"]*"|[^,]*))?(?=,|$)', text)
    return values[0] if len(values) == 1 and re.fullmatch(pattern, values[0]) else None


def full_component(component):
    package, _, activity = component.partition('/')
    return f'{package}/{package + activity if activity.startswith(".") else activity}'


def scrub_launch_receipt(receipt, component):
    # Intent extras and exception text may carry device data. Keep only receipt fields with fixed shapes.
    full = full_component(component)
    package, _, activity = full.partition('/')
    short = f'{package}/{activity[len(package):]}' if activity.startswith(package + '.') else full
    components = '|'.join(map(re.escape, (full, short)))
    fields = r'Status|LaunchState|Activity|Display(?: ?Id)?'
    safe = re.compile(
        rf'[ \t]*(?:Status:[ \t]*(?:ok|timeout|error)|LaunchState:[ \t]*(?:COLD|WARM|HOT|UNKNOWN)'
        rf'|Activity:[ \t]*(?-i:{components})'
        rf'|Display(?: ?Id)?:[ \t]*[0-9]{{1,10}})[ \t]*', re.I,
    )
    rows = []
    for line in receipt.splitlines(keepends=True):
        text = line.rstrip('\r\n')
        field = re.match(rf'^[ \t]*({fields}):', text, re.I)
        if field is None:
            continue
        ending = line[len(text):].replace('\r', '\\r').replace('\n', '\\n')
        rows.append((text if len(text) <= 96 and safe.fullmatch(text) else field[1] + ': [scrubbed]') + ending)
    summary = ''.join(rows) or '[no recognized receipt fields]'
    return summary if len(summary) <= 112 else summary[:109] + '...'


def active_fold_display(data, phase):
    lines = data.decode('utf-8', 'replace').strip().splitlines() if len(data) <= DISPLAY_CAP else []
    if not lines or lines[0] != 'Displays:':
        raise Refused('phone_adb', 'phone did not return a complete display listing.', phase=phase,
                      reason='display_listing_invalid')
    candidates, listing = [], []
    logical_ids, physical_ids = set(), set()

    def invalid():
        return Refused('phone_adb', 'phone returned an incomplete or conflicting display row.', phase=phase,
                       reason='display_listing_invalid', display_listing=' | '.join(listing)[:128])

    for line in lines[1:]:
        match = DISPLAY_ROW.fullmatch(line)
        if match is None:
            raise invalid()
        logical, info, valid = match.groups()
        logical_id = int(logical)
        kind = display_field(info, 'type', r'INTERNAL|EXTERNAL|WIFI|OVERLAY|VIRTUAL') or '?'
        states = r'UNKNOWN|OFF|ON|DOZE|DOZE_SUSPEND|VR|ON_SUSPEND'
        state = display_field(info, 'state', states) or '?'
        committed = display_field(info, 'committedState', states) or '?'
        size = display_field(info, 'real', r'[0-9]{1,5} x [0-9]{1,5}') or '?'
        listing.append(f'{logical} {kind} {state}/{committed} {size.replace(" x ", "x")}')
        if (kind == '?' or logical_id > 2 ** 31 - 1 or logical_id in logical_ids
                or display_field(info, 'displayId', r'[0-9]{1,10}') != logical):
            raise invalid()
        logical_ids.add(logical_id)
        unique = display_field(info, 'uniqueId', r'"[^"]*"')
        if unique is None:
            raise invalid()
        physical = None
        if unique.startswith('"local:'):
            digits = unique[7:-1]
            if not re.fullmatch(r'[0-9]{1,20}', digits):
                raise invalid()
            physical = int(digits)
            if not 0 < physical < 2 ** 64 or physical in physical_ids:
                raise invalid()
            physical_ids.add(physical)
        if kind != 'INTERNAL':
            continue
        if '?' in (state, committed) or physical is None:
            raise invalid()
        if (state, committed) == ('ON', 'ON'):
            rotation = display_field(info, 'rotation', r'[0-3]')
            if valid != 'isValid=true' or size == '?' or rotation is None:
                raise invalid()
            width, height = map(int, size.split(' x '))
            if not (0 < width <= 16384 and 0 < height <= 16384):
                raise invalid()
            candidates.append(FoldDisplay(logical_id, str(physical), width, height, int(rotation)))
    listing = ' | '.join(listing)[:128]
    if len(candidates) != 1:
        reason = 'display_missing' if not candidates else 'display_ambiguous'
        message = ('phone has no active internal display.' if not candidates
                   else 'phone has more than one active internal display.')
        raise Refused('phone_adb', message, phase=phase, reason=reason, display_listing=listing)
    return candidates[0]


@dataclasses.dataclass(frozen=True)
class FoldObservation:
    view: Session
    epoch: int
    transport: object
    display: FoldDisplay | None = None


def dump_diagnostics(stderr):
    diagnostics = {}
    header, _, body = stderr.partition(b'\n')
    match = DUMP_STATUS.fullmatch(header)
    if match and (status := int(match[1])) <= 255:
        diagnostics['dump_status'] = status
    else:
        body = stderr
    truncated = len(body) > DUMP_STDERR_CAP
    if truncated:
        body = body[:DUMP_STDERR_CAP].rpartition(b'\n')[0]
    lines = body.splitlines()
    known = ' / '.join(line.decode('ascii') for line in SAFE_DUMP_STDERR if line in lines)
    if truncated or any(line not in SAFE_DUMP_STDERR for line in lines):
        known = f'{known} (other stderr omitted)' if known else 'other stderr omitted'
    if known:
        diagnostics['stderr'] = known
    return diagnostics


def dump_has_idle_error(diagnostics):
    stderr = diagnostics.get('stderr', '')
    known = stderr.removesuffix(' (other stderr omitted)')
    return DUMP_IDLE_STDERR.decode('ascii') in known.split(' / ')


def dump_failure(compact, diagnostics):
    if compact and dump_has_idle_error(diagnostics):
        diagnostics['reason'] = 'ui_dump_not_idle'
        return DUMP_IDLE_MESSAGE
    status = diagnostics.get('dump_status')
    if status == 0:
        return 'phone uiautomator exited with status 0 without writing Android UI XML.'
    if status is not None:
        return f'phone uiautomator exited with status {status}.'
    return 'phone could not run the Android UI dump.'


def compact_nodes(data, width, height, display=0):
    try:
        xml = data.decode('utf-8')
        encoding = XML_ENCODING.match(xml)
        if '\x00' in xml or '<!DOCTYPE' in xml or (encoding and encoding[2].lower() != 'utf-8'):
            raise ValueError
        displays = ElementTree.fromstring(xml)
    except (UnicodeError, ElementTree.ParseError, ValueError):
        raise Refused('phone_adb', 'phone returned an invalid Android UI hierarchy.') from None

    selected = displays.findall(f'./display[@id="{display}"]') if displays.tag == 'displays' else []
    windows = selected[0].findall('.//window[@active="true"]') if len(selected) == 1 else []
    hierarchies = windows[0].findall('hierarchy') if len(windows) == 1 else []
    if len(hierarchies) != 1 or hierarchies[0].get('rotation') not in ('0', '1', '2', '3'):
        raise Refused('phone_adb', f'phone could not prove the active Android UI hierarchy was on display {display}.')
    hierarchy = hierarchies[0]

    nodes, truncated = [], False
    pending = list(reversed(hierarchy))
    while pending:
        node = pending.pop()
        if node.tag != 'node' or node.get('visible-to-user') == 'false':
            continue
        fields = {state: True for state in NODE_STATES if node.get(state) == 'true'}
        if fields.get('checkable'):
            fields.setdefault('checked', False)
        if node.get('password') != 'true':
            pending.extend(reversed(node))
            for source, name in (('text', 'text'), ('content-desc', 'description')):
                value = node.get(source, '').strip()
                if value:
                    fields[name] = value
        if not fields:
            continue
        match = BOUNDS.fullmatch(node.get('bounds', ''))
        if match is None:
            raise Refused('phone_adb', 'phone returned invalid Android UI bounds.')
        left, top, right, bottom = map(int, match.groups())
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            continue
        if len(nodes) == NODE_LIMIT:
            truncated = True
            break
        for name in ('text', 'description'):
            if len(fields.get(name, '')) > LABEL_LIMIT:
                fields[name] = fields[name][:LABEL_LIMIT]
                truncated = True
        nodes.append({**fields, 'enabled': node.get('enabled') == 'true', 'bounds': [left, top, right, bottom]})
    return int(hierarchy.get('rotation')), nodes, truncated


def _setup_reply(numbers, *, paired):
    code = None
    port_numbers = numbers
    if not paired:
        codes = [number for number in numbers if len(number) == 6 and number.isdigit()]
        if not codes:
            raise pairing_error('protected_reply', 'invalid_format', 'No 6-digit code.')
        if len(codes) != 1:
            raise pairing_error('protected_reply', 'invalid_format', f'Found {len(codes)} six-digit numbers, need 1 code.')
        code = codes[0]
        port_numbers = [number for number in numbers if number != code]
    maximum = 1 if paired else 2
    if not 1 <= len(port_numbers) <= maximum:
        noun = 'port' if len(port_numbers) == 1 else 'ports'
        expected = maximum if port_numbers else 1
        raise pairing_error('protected_reply', 'invalid_format', f'Found {len(port_numbers)} {noun}, need {expected}.')
    ports = []
    for number in port_numbers:
        digits = number.removeprefix('+').lstrip('0')
        if not digits.isdigit() or len(digits) > 5 or int(digits) > 65535:
            raise pairing_error('protected_reply', 'invalid_port', 'A port is outside 1–65535.')
        ports.append(int(digits))
    return ports, code


@dataclasses.dataclass(frozen=True)
class FoldSpec:
    address: str
    port: int
    password_id: str

    @property
    def origin(self):
        return f'https://{self.address}:{self.port}'

    @classmethod
    def from_settings(cls, rows):
        row = phone_record(rows)
        if row is None:
            return None
        if set(row) != {'id', 'address', 'port', 'password_id'} or row['id'] != PHONE_ID:
            raise ValueError('The phone settings require the configured id, address, port and password_id.')
        address, port, password_id = row['address'], row['port'], row['password_id']
        try:
            if (not isinstance(address, str) or ipaddress.IPv4Address(address) not in ipaddress.IPv4Network('100.64.0.0/10')
                    or type(port) is not int or not 1 <= port <= 65535 or port == 443
                    or not isinstance(password_id, str) or str(uuid.UUID(password_id)) != password_id):
                raise ValueError
        except ValueError:
            raise ValueError('The phone needs a tailnet address, VNC port and exact Password Manager account id.') from None
        return cls(address, port, password_id)


class FoldPhone(Phone):
    name = FOLD
    state_file = f'phone-{PHONE_ID}.json'
    optional_fields = {'ui_text': {'format'}, 'connect': {'debugging_port', 'rearm_5555'}}

    def __init__(self, config, auth, *, adb=None, vnc=None):
        self.spec, self.auth = config.fold, auth
        self.vnc = vnc
        self.route = 'adb'
        self.text_display = None
        self.picture_displays = {}
        self._port_hint: int | None = None
        self._port_hint_expires: float = 0.0
        self._port_hint_update_id: int | None = None
        self._setup_in_progress = False
        super().__init__(config, adb=adb or FoldAdb(config, self.spec.address, dial=open_tailnet))

    def _forget_pairing(self) -> None:
        forget = getattr(self.adb, 'forget_pairing', None)
        if forget is not None:
            forget()

    def _has_open_setup(self) -> bool:
        return self._setup_in_progress or (
            self.auth is not None and getattr(self.auth, 'has_pending_fold_setup', lambda: False)()
        )

    async def _tailscale_reachable(self, before_dispatch) -> bool:
        check = getattr(self.adb, 'reachable', None)
        if check is None:
            return True
        return await check(before_dispatch=before_dispatch)

    def accept_port_hint(self, port: int, *, update_id: int) -> bool:
        if not valid_debugging_port(port, self.spec.port):
            return False
        self._port_hint = port
        self._port_hint_expires = self.auth.wall() + FOLD_PORT_HINT_TTL_S
        self._port_hint_update_id = update_id
        return True

    def take_port_hint(self) -> int | None:
        if self._port_hint is None:
            return None
        if self.auth.wall() >= self._port_hint_expires:
            self.clear_port_hint()
            return None
        return self._port_hint

    def clear_port_hint(self) -> None:
        self._port_hint = None
        self._port_hint_expires = 0.0
        self._port_hint_update_id = None

    def generation(self):
        if self.route == 'vnc':
            return self.vnc.generation()
        return self.adb.generation()

    def status(self):
        return self.route if self.generation() is not None else 'disconnected'

    def describe(self):
        return {**super().describe(), 'routes': list(self.routes()), 'network': 'Wi-Fi only'}

    def route_name(self):
        return self.route

    def routes(self):
        return super().routes() if self.vnc is not None else ('adb',)

    @staticmethod
    def pairing_required():
        import om_settings
        return Refused('phone_adb', f"A pairing code from {om_settings.core_snapshot()['owner_name']} is needed to pair the phone. Tell the Director.",
                       phase='connect_port', reason='pairing_required')

    async def connect_adb(self, session, args, before_dispatch):
        ready = False
        agent_requested_adb = args.get('route') == 'adb' and session.kind != 'ui'

        def reached_fold(error):
            return error is not None and error.details.get('reason') in REMOTE_ADB_FAILURES.get(
                error.details.get('phase'), ())

        try:
            before_dispatch()
            try:
                connected = await self.adb.connect()
            except Refused as error:
                before_dispatch()
                if error.code == 'phone_adb' and error.details.get('reason') == 'authentication_failed':
                    self._forget_pairing()
                raise
            before_dispatch()
            if connected:
                await self.adb.remember_debugging_port(before_dispatch=before_dispatch)
                before_dispatch()
                ready = True
                return True
            failure = getattr(self.adb, 'connect_failure', None)
            if (failure is not None and failure.details.get('reason') in ('target_timeout', 'deadline')
                    and session.kind != 'ui' and not await self._tailscale_reachable(before_dispatch)):
                before_dispatch()
                self.adb.connect_failure = Refused(
                    'phone_adb', TAILSCALE_UNREACHABLE_MESSAGE,
                    phase='tailscale_ping', reason='tailscale_unreachable',
                )
                raise self.adb.connect_failure
            if not reached_fold(failure):
                if agent_requested_adb and failure is not None:
                    raise failure
                return False
            if not self.adb.paired():
                if agent_requested_adb:
                    raise self.pairing_required()
                return False
            remembered, supplied = self.adb.remembered_debugging_port(), args.get('debugging_port')
            hinted = self.take_port_hint()
            ports = list(dict.fromkeys(port for port in (hinted, remembered, supplied) if port is not None))
            auth_error = None
            for index, port in enumerate(ports):
                before_dispatch()
                try:
                    connected = await self.adb.connect(port=port)
                except Refused as error:
                    before_dispatch()
                    if port == hinted:
                        self.clear_port_hint()
                    if (port in (hinted, remembered) and index + 1 < len(ports)
                            and error.code == 'phone_adb' and error.details.get('reason') == 'authentication_failed'):
                        auth_error = error
                        continue
                    if error.code == 'phone_adb' and error.details.get('reason') == 'authentication_failed':
                        self._forget_pairing()
                    raise
                before_dispatch()
                if connected:
                    if port == hinted:
                        self.clear_port_hint()
                    await self.adb.remember_debugging_port(port, before_dispatch=before_dispatch)
                    before_dispatch()
                    await self.rearm_adb(before_dispatch)
                    before_dispatch()
                    ready = True
                    return True
                if port == hinted:
                    self.clear_port_hint()
                failure = getattr(self.adb, 'connect_failure', None)
                if not reached_fold(failure):
                    break
            if auth_error is not None:
                self._forget_pairing()
                self.adb.connect_failure = auth_error
                raise auth_error
            if agent_requested_adb:
                if not ports or (hinted is not None and ports == [hinted] and reached_fold(failure)):
                    raise Refused('phone_adb', 'Supply the port from the main Wireless debugging screen.',
                                  phase='connect_port', reason='debugging_port_needed')
                raise failure or Refused('phone_adb', 'The phone debugging ports did not connect.',
                                         phase='connect_port', reason='debugging_ports_unavailable')
            return False
        except Exception:
            before_dispatch()
            raise
        finally:
            if not ready:
                self.adb.stop()

    async def rearm_adb(self, before_dispatch):
        confirmed = verifying = False
        cause = 'switch_refused'
        try:
            async with asyncio.timeout(8):
                verifying = await self.adb.switch_to_5555(before_dispatch=before_dispatch)
            before_dispatch()
            if verifying:
                cause = 'verification_refused'
                confirmed = await self.adb.connect()
        except TimeoutError:
            cause = 'deadline'
        except Refused as error:
            if error.code != 'phone_adb':
                raise
            cause = error.details.get('reason', 'adb_refused')
        except asyncio.IncompleteReadError:
            cause = 'connection_closed'
        except OSError:
            cause = 'os_error'
        before_dispatch()
        if not confirmed:
            failure = getattr(self.adb, 'connect_failure', None) if verifying else None
            detail = {}
            if failure is not None:
                cause = failure.details.get('reason', cause)
                if failure.details.get('stderr'):
                    detail['stderr'] = failure.details['stderr']
            raise Refused('phone_adb', 'The phone did not confirm ADB on port 5555.',
                          phase='switch_to_5555', reason='rearm_failed', cause=cause, **detail)
        await self.adb.remember_debugging_port(before_dispatch=before_dispatch)

    async def connect_route(self, session, args, *, before_dispatch=lambda: None):
        before_dispatch()
        preferred = args.get('route')
        if (preferred == 'vnc' and 'profile' not in args and self.route == 'vnc'
                and getattr(self.vnc, 'watchers', 0) and not self.vnc.input_started
                and self.vnc.generation() is not None):
            return True
        self.adb.stop()
        if self.vnc is not None:
            await self.vnc.reset()
        auth_failure = None
        try:
            if preferred != 'vnc':
                try:
                    if await self.connect_adb(session, args, before_dispatch):
                        self.route = 'adb'
                        return True
                except Refused as error:
                    if (preferred == 'adb' or self.vnc is None or error.code != 'phone_adb'
                            or error.details.get('reason') == 'tailscale_unreachable'):
                        raise
                    if error.details.get('reason') == 'authentication_failed':
                        auth_failure = error
                        self.adb.connect_failure = error
                    if error.details.get('phase') == 'switch_to_5555':
                        self.adb.connect_failure = error
            if preferred != 'adb' and self.vnc is not None:
                before_dispatch()
                if preferred == 'vnc':
                    # The chosen viewport may keep retrying this route while its endpoint is offline.
                    self.route = 'vnc'
                options = {'profile': args['profile']} if 'profile' in args else {}
                if await self.vnc.connect(session, before_dispatch=before_dispatch, **options):
                    self.route = 'vnc'
                    return True
            if auth_failure is not None:
                raise auth_failure
            if session.kind != 'ui' and not await self._tailscale_reachable(before_dispatch):
                before_dispatch()
                raise Refused(
                    'phone_display' if preferred == 'vnc' else 'phone_adb',
                    TAILSCALE_UNREACHABLE_MESSAGE,
                    phase='tailscale_ping', reason='tailscale_unreachable',
                )
        except Exception as error:
            rearming = isinstance(error, Refused) and error.details.get('phase') == 'switch_to_5555'
            tailscale_down = isinstance(error, Refused) and error.details.get('reason') == 'tailscale_unreachable'
            if preferred != 'vnc' and not rearming and not tailscale_down:
                failure = getattr(self.adb, 'connect_failure', None)
                if failure is not error:
                    error.connect_failure = failure
            raise
        return False

    def interrupt(self, reason):
        self.text_display = None
        self.picture_displays.clear()
        watching = reason == 'resume' and getattr(self.vnc, 'watchers', 0) > 0
        if watching:
            self.vnc.cancel_pointer()
        keep_display = ((reason == 'takeover' or watching) and self.route == 'vnc'
                        and self.vnc is not None and not self.vnc.input_started
                        and self.vnc.generation() is not None)
        super().interrupt(reason)
        if reason != 'phone_connected':
            self.adb.stop()
            if self.vnc is not None and not keep_display:
                self.vnc.stop()

    async def shutdown(self):
        self.owner_change('stop')
        async with self.control.lock:
            await self.adb.reset()
            if self.vnc is not None:
                await self.vnc.reset()

    def unavailable(self, session, args):
        from om_phone_cards import FOLD_ADB_PAIR_PROMPT, FOLD_ADB_START_PROMPT, FOLD_START_REFERENCE, FOLD_VNC_START_PROMPT

        reply = text_result({'phone': FOLD, 'status': 'disconnected', 'network': 'Wi-Fi only'}, error=True)
        if session.principal.kind == 'orca_agent' and not self._has_open_setup():
            prompt = (FOLD_VNC_START_PROMPT if args.get('route') == 'vnc' else
                      FOLD_ADB_START_PROMPT if self.adb.paired() else FOLD_ADB_PAIR_PROMPT)
            reply['_meta'] = {'ce/phone-start': {'reference': FOLD_START_REFERENCE, 'revision': secrets.token_hex(16),
                                               'prompt': prompt}}
        return reply

    def observed_screenshot(self, view, data, width, height, epoch, **picture_options):
        if self.text_display is not None and self.text_display.view is view:
            self.text_display = None
        return super().observed_screenshot(view, data, width, height, epoch, **picture_options)

    def forget_observation(self, view):
        if self.text_display is not None and self.text_display.view is view:
            self.text_display = None
        self.picture_displays.pop(view, None)
        self.bounds.pop(view, None)
        view.desktop_epoch = None

    def session_closed(self, session):
        view = self.views.get(session)
        if view is not None:
            self.forget_observation(view)
        super().session_closed(session)

    def picture_display(self, view):
        observation = self.picture_displays.get(view)
        return observation.display if observation is not None else None

    def publish_observation(self, observation):
        if observation.display is not None and self.observation_current(observation):
            self.arm_picture(observation.view, observation.display.width, observation.display.height, observation.epoch)

    def observation_current(self, observation):
        lease = self.control.lease
        current = self.text_display if observation.display is None else self.picture_displays.get(observation.view)
        return (current is observation and self.route == 'adb' and not observation.view.closed
                and observation.epoch == self.control.epoch
                and lease is not None and lease.session is observation.view
                and self.has_connection(lease) and observation.transport == self.connected[1])

    async def adb_operation(self, command, phase, before_dispatch, *, cap=OUTPUT_CAP, timeout=30, stderr=None,
                            before_write=None):
        stderr = bytearray() if stderr is None else stderr
        options = {'before_write': before_write} if before_write is not None else {}
        try:
            data = await self.adb.shell(command, cap=cap + SHELL_STDERR_CAP, timeout=timeout,
                                        before_dispatch=before_dispatch, stderr=stderr, **options)
            if len(data) > cap:
                raise Refused('phone_adb', 'The phone returned more output than this call can carry.')
            return data
        except Refused as error:
            if error.code == 'phone_adb':
                error.details.setdefault('phase', phase)
                annotate_adb_failure(error, stderr)
            raise

    async def display_geometry(self, before_dispatch, phase='display_before'):
        stderr = bytearray()
        data = await self.adb_operation(DISPLAY_QUERY, phase, before_dispatch, cap=DISPLAY_CAP, timeout=5, stderr=stderr)
        try:
            return active_fold_display(data, phase)
        except Refused as error:
            error.details.update(adb_diagnostics(stderr, 0))
            raise

    async def capture_display_picture(self, before_dispatch):
        display = await self.display_geometry(before_dispatch)
        stderr = bytearray()
        data = await self.adb_operation(f'screencap -p -d {display.physical}', 'screencap', before_dispatch,
                                        cap=IMAGE_CAP, stderr=stderr)
        current = await self.display_geometry(before_dispatch, 'display_after')
        before_dispatch()
        try:
            width, height = screenshot_size(data, self.name)
        except Refused as error:
            error.details.update(phase='frame', **adb_diagnostics(stderr, 0))
            raise
        if current != display:
            raise Refused(
                'stale_view',
                f'The phone screen changed during the picture ({display.width}x{display.height} to {current.width}x{current.height}). Refresh the phone screen.',
                phase='screencap', reason='display_changed',
            )
        if (width, height) != (display.width, display.height):
            raise Refused(
                'stale_view',
                f'The phone screen screenshot was {width}x{height}, expected {display.width}x{display.height}. Refresh the phone screen.',
                phase='screencap', reason='display_changed',
            )
        return data, display

    def observe_picture(self, view, data, display, epoch, *, arm=None, generation=None):
        if arm is None:
            arm = view.kind == 'ui'
        result = self.observed_screenshot(view, data, display.width, display.height, epoch, arm=arm)
        observation = FoldObservation(view, epoch, self.generation() if generation is None else generation, display)
        self.picture_displays[view] = observation
        return FoldReadResult(result, observation)

    async def capture_picture(self, view, epoch, before_dispatch):
        self.forget_observation(view)
        data, display = await self.capture_display_picture(before_dispatch)
        # The MCP writer arms agent coordinates only after admitting this exact image reply.
        return self.observe_picture(view, data, display, epoch)

    async def check_display(self, expected, phase, before_dispatch):
        current = await self.display_geometry(before_dispatch, phase)
        before_dispatch()
        if expected != current:
            raise Refused('stale_view', 'phone display changed. Take a fresh screenshot.',
                          phase=phase, reason='display_changed')

    async def check_picture_display(self, view, phase, before_dispatch):
        try:
            await self.check_display(self.picture_display(view), phase, before_dispatch)
        except Refused:
            self.forget_observation(view)
            raise

    async def launch_app(self, package, check, before_launch):
        if not isinstance(package, str) or not PACKAGE.fullmatch(package):
            raise Refused('invalid', 'Enter the Android package name.')
        intent = f'{LAUNCH_INTENT} -p {shlex.quote(package)}'
        stderr = bytearray()
        listing = await self.adb_operation(f'cmd package query-activities --components {intent}', 'launch', check,
                                           cap=4096, timeout=5, stderr=stderr)
        components = set()
        for line in listing.decode('utf-8', 'replace').splitlines():
            line = line.strip()
            if not line or re.fullmatch(r'(?:[0-9]+ activities? found:|Activity #[0-9]+:|No activities found)', line):
                continue
            if not re.fullmatch(re.escape(package) + r'/[A-Za-z0-9_.$]{1,256}', line):
                raise Refused('phone_adb', 'phone could not verify the launcher activity.', phase='launch',
                              reason='launcher_listing_invalid', **adb_diagnostics(stderr, 0))
            components.add(line)
        if len(components) != 1:
            message = ('phone found no launcher activity for this app.' if not components
                       else 'The app has more than one launcher activity on the phone.')
            raise Refused('phone_adb', message, phase='launch',
                          reason='launcher_ambiguous' if components else 'launcher_missing', **adb_diagnostics(stderr, 0))
        component = components.pop()
        display = await self.display_geometry(check, 'launch')
        stderr = bytearray()
        try:
            command = f'am start -W --display {display.logical} {LAUNCH_INTENT} -n {shlex.quote(component)}'
            output = await self.adb_operation(command, 'launch', before_launch, cap=4096, stderr=stderr,
                                              before_write=lambda: self.check_display(display, 'launch', check))
        except Refused as error:
            if error.details.get('stderr') == 'Android reported an app chooser.':
                raise Refused('phone_adb', 'Android reported an app chooser for this launch.', **error.details) from None
            raise
        if ADB_CHOOSER.search(output) or ADB_CHOOSER.search(stderr):
            raise Refused('phone_adb', 'Android reported an app chooser for this launch.', phase='launch',
                          reason='launcher_chooser', **adb_diagnostics(stderr, 0))
        receipt = output.decode('utf-8', 'replace')
        statuses = re.findall(r'^Status: *(.*)$', receipt, re.M)
        activities = re.findall(r'^Activity: *(.*)$', receipt, re.M)
        displays = re.findall(r'^Display(?: ?id)?: *(.*)$', receipt, re.M | re.I)
        if (statuses != ['ok'] or 'Complete' not in receipt.splitlines() or len(activities) != 1
                or re.fullmatch(re.escape(package) + r'/[A-Za-z0-9_.$]{1,256}', activities[0]) is None
                or any(value != str(display.logical) for value in displays)):
            error = Refused('phone_adb', 'Android did not confirm the selected launcher and display.', phase='launch',
                            reason='launcher_receipt_invalid', **adb_diagnostics(stderr, 0))
            error.launch_receipt = scrub_launch_receipt(receipt, component)
            raise error
        return output

    async def dump_ui_xml(self, fmt, before_dispatch):
        compact = fmt == 'compact'
        cap = HIERARCHY_CAP if compact else OUTPUT_CAP
        flags = ' --compressed --windows' if compact else ''
        # Defer abort through mkdir so the EXIT trap knows whether this shell owns the exact path.
        directory = '/data/local/tmp/om-fold-ui.' + secrets.token_hex(16)
        # Keep the dump's status separate from the wrapper and drain stderr after taking a bounded prefix.
        command = (
            f'umask 077; dir={directory}; owned=; interrupted=; '
            'cleanup() { status=$?; trap "" HUP INT TERM; '
            'if [ "$owned" = yes ]; then '
            f'(rm -f "$dir/ui.xml" "$dir/status" "$dir/stderr" && rmdir "$dir") 2>/dev/null || status={CLEANUP_FAILED}; '
            'fi; exit "$status"; }; '
            'trap cleanup EXIT; trap \'interrupted=yes\' HUP INT TERM; '
            f'mkdir "$dir" 2>/dev/null || exit {DUMP_PREPARE_FAILED}; owned=yes; '
            f'trap \'exit 1\' HUP INT TERM; [ -z "$interrupted" ] || exit {DUMP_PREPARE_FAILED}; '
            f'{{ uiautomator dump{flags} "$dir/ui.xml" 2>&1 >/dev/null; printf "%s\\n" "$?" > "$dir/status"; }} | '
            f'{{ head -c {DUMP_STDERR_CAP + 1}; cat >/dev/null; }} > "$dir/stderr"; '
            'IFS= read -r status < "$dir/status" || exit 1; '
            'printf "uiautomator_status=%s\\n" "$status" >&2; cat "$dir/stderr" >&2; '
            f'[ "$status" -eq 0 ] && [ -s "$dir/ui.xml" ] || exit {DUMP_FAILED}; '
            f'head -c {cap + 1} "$dir/ui.xml" 2>/dev/null || exit {DUMP_READ_FAILED}'
        )
        stderr = bytearray()
        try:
            # Keep the XML limit and reserve the separate stderr allowance on the wire.
            data = await self.adb.shell(command, cap=cap + SHELL_STDERR_CAP + 2, stderr=stderr,
                                        before_dispatch=before_dispatch)
        except Refused as error:
            diagnostics = dump_diagnostics(bytes(stderr))
            phase = 'dump'
            if isinstance(error, ShellExit):
                if 'dump_status' not in diagnostics:
                    diagnostics['exit_status'] = error.status
                message = 'phone could not run the Android UI dump.'
                if error.status == DUMP_PREPARE_FAILED:
                    phase, message = 'prepare_dump', 'phone could not prepare the temporary Android UI dump.'
                elif error.status == CLEANUP_FAILED:
                    phase, message = 'cleanup_dump', 'phone could not clean up the temporary Android UI dump.'
                elif error.status == DUMP_READ_FAILED:
                    phase, message = 'validate_xml', 'phone could not read the Android UI dump.'
                elif error.status == DUMP_FAILED:
                    message = dump_failure(compact, diagnostics)
                raise Refused('phone_adb', message, phase=phase, **diagnostics) from None
            error.details.update(phase=phase, **diagnostics)
            raise
        diagnostics = {'dump_status': 0, **dump_diagnostics(bytes(stderr))}
        if not data:
            raise Refused('phone_adb', dump_failure(compact, diagnostics), phase='dump', **diagnostics)
        if len(data) > cap:
            raise Refused('phone_adb', 'phone returned more Android UI data than this call can carry.',
                          phase='validate_xml', **diagnostics)
        return data, diagnostics

    async def read_ui_text(self, view, fmt, epoch, before_dispatch):
        if fmt == 'raw':
            data, _ = await self.dump_ui_xml(fmt, before_dispatch)
            return text_result({'done': 'ui_text', 'output': data.decode('utf-8', 'replace'), 'epoch': epoch})

        self.forget_observation(view)
        transport = self.connected[1]
        phase, diagnostics = 'display_before', {}
        try:
            display = await self.display_geometry(before_dispatch)
            data, diagnostics = await self.dump_ui_xml(fmt, before_dispatch)
            phase = 'display_after'
            current = await self.display_geometry(before_dispatch, phase)
            before_dispatch()
            if current != display:
                raise Refused('stale_view', 'phone display changed during the Android UI read.')
            phase = 'validate_xml'
            hierarchy_rotation, nodes, truncated = compact_nodes(data, display.width, display.height, display.logical)
            if hierarchy_rotation != display.rotation:
                raise Refused('stale_view', 'phone display turned during the Android UI read.')
        except Refused as error:
            error.details.setdefault('phase', phase)
            if phase != 'display_after':
                error.details.update(diagnostics)
            raise
        observation = FoldObservation(view, epoch, transport)
        self.text_display = observation
        return FoldReadResult(text_result({'done': 'ui_text', 'format': fmt, 'epoch': epoch,
                                         'width': display.width, 'height': display.height, 'rotation': display.rotation,
                                         'nodes': nodes, 'truncated': truncated}), observation)

    async def action(self, view, action, args, epoch, before_dispatch):
        if self.route == 'adb':
            if action == 'ui_text':
                return await self.read_ui_text(view, args.get('format', 'raw'), epoch, before_dispatch)
            if action == 'screenshot':
                return await self.capture_picture(view, epoch, before_dispatch)
            if action in PIXELS or action in ('shell', 'launch'):
                if action == 'launch':
                    result = await self.launch_app(args['package'], before_dispatch, before_dispatch)
                else:
                    command = self.command(view, action, args)
                    if action in PIXELS:
                        display = self.picture_display(view)
                        if display is not None and display.logical:
                            command = f'input -d {display.logical} ' + command.removeprefix('input ')
                        result = await self.adb_operation(command, action, before_dispatch,
                                                          before_write=lambda: self.check_picture_display(
                                                              view, action, before_dispatch))
                    else:
                        result = await self.adb_operation(command, action, before_dispatch)
                return text_result({'done': action, 'output': result.decode('utf-8', 'replace'), 'epoch': epoch})
            return await super().action(view, action, args, epoch, before_dispatch)
        before_dispatch()
        desktop = self.vnc.desktop
        if action == 'screenshot':
            data, width, height = await self.vnc.screenshot()
            before_dispatch()
            return self.observed_screenshot(view, data, width, height, epoch)
        if action == 'tap':
            await desktop.click(*self.vnc.display_points(self.coordinates(view, action, args)))
        elif action == 'swipe':
            await desktop.swipe(*self.vnc.display_points(self.coordinates(view, action, args)))
        elif action == 'type':
            await desktop.type(args['text'], check=before_dispatch)
        elif action == 'key':
            key = args['key']
            aliases = {'KEYCODE_BACK': 'Escape', 'KEYCODE_HOME': 'Home', 'KEYCODE_APP_SWITCH': 'ctrl+shift+Escape',
                       'KEYCODE_ENTER': 'Return', 'KEYCODE_DEL': 'BackSpace'}
            await desktop.key(aliases.get(key, key) if isinstance(key, str) else key)
        else:
            raise Refused('phone_adb', 'Connect to phone wireless ADB for this action.')
        return text_result({'done': action, 'route': 'vnc', 'epoch': epoch})

    async def tool(self, session, args, **selection):
        action = args.get('action')
        if action == 'connect' and {'debugging_port', 'rearm_5555'} & args.keys():
            port = args.get('debugging_port')
            if (args.get('route') != 'adb' or not valid_debugging_port(port, self.spec.port)
                    or type(args.get('rearm_5555', False)) is not bool):
                raise Refused('invalid', 'Use the phone ADB route and the connection port from Wireless debugging.')
        if isinstance(action, str) and action in PIXELS and self.route == 'adb':
            view = self.view_for(session)
            picture = self.picture_displays.get(view) if view in self.bounds else None

            def check_target():
                if picture is None or self.picture_displays.get(view) is not picture:
                    raise Refused('stale_view', 'phone picture changed. Take a fresh screenshot.',
                                  phase=action, reason='picture_changed')

            selection['check_target'] = check_target
        if action == 'ui_text':
            try:
                if args.get('format', 'raw') not in UI_TEXT_FORMATS:
                    raise Refused('invalid', 'Choose raw or compact for phone Android UI text.')
                return await super().tool(session, args, **selection)
            except Refused as error:
                error.details.setdefault('phase', 'before_dump')
                raise
        if action != 'setup_adb':
            return await super().tool(session, args, **selection)
        if (set(args) - {'re_pair'} != {'action', 'phone'} or args['phone'] != FOLD
                or type(args.get('re_pair', False)) is not bool):
            raise Refused('invalid', 'Choose phone for wireless debugging setup.')
        if self._has_open_setup():
            import om_settings
            raise pairing_error(
                'protected_reply', 'setup_in_progress',
                f"A phone setup request for {om_settings.core_snapshot()['owner_name']} is already open. Wait for it to finish before trying again.",
            )
        view = self.view_for(session)
        control = self.control
        control.tick()
        epoch = control.epoch

        async def setup():
            self.active = asyncio.current_task()
            self.connected = None
            self.connected_app = None
            self.adb.stop()
            if self.vnc is not None:
                self.vnc.stop()
            lease = control.lease
            wait = None
            paired = self.adb.paired() and not args.get('re_pair', False)

            def still_admitted():
                return (not view.closed and control.epoch == epoch and control.lease is lease
                        and self.active is not None)

            def check_admitted():
                if not still_admitted():
                    raise Refused('phone_interrupted', 'phone control changed during setup.')

            async def require_tailscale():
                check_admitted()
                if not await self._tailscale_reachable(check_admitted):
                    check_admitted()
                    raise pairing_error('tailscale_ping', 'tailscale_unreachable', TAILSCALE_UNREACHABLE_MESSAGE)
                check_admitted()

            async def receive(port_only):
                nonlocal wait
                await require_tailscale()
                task = ('Send the connection port on the main Wireless debugging screen.' if port_only else
                        'Pair phone using the port and code shown in its pairing dialog.')
                wait = await self.auth.register(kind='code', session=session, target_id=PHONE_ID, loader_id=str(epoch),
                                                task_label=task, account_label='OS on the phone',
                                                service_label='phone wireless debugging', origin=self.spec.origin,
                                                expires_in_s=FOLD_SETUP_EXPIRY_S, phone_guard=still_admitted,
                                                fold_setup='port' if port_only else True)
                async with asyncio.timeout(FOLD_SETUP_EXPIRY_S):
                    await asyncio.shield(wait.future)
                delivery = wait.take()
                if not still_admitted() or delivery.value is None:
                    raise pairing_error('protected_reply', 'ended', 'The phone wireless debugging setup ended.')
                numbers = [number for number in FOLD_REPLY_NUMBERS.findall(delivery.value) if number]
                try:
                    return _setup_reply(numbers, paired=port_only)
                except Refused:
                    lengths = ','.join(str(len(number.lstrip('+-−'))) for number in numbers)
                    self.auth.journal(op='phone.setup_reply', outcome='refused',
                                      detail=f'numbers={len(numbers)} digit_lengths={lengths}')
                    raise

            try:
                if paired:
                    hinted = self.take_port_hint()
                    if hinted is not None:
                        await require_tailscale()
                        self.clear_port_hint()
                        try:
                            await self.adb.arm(hinted)
                        except Refused as error:
                            if not still_admitted():
                                raise Refused('phone_interrupted', 'phone control changed during setup.') from None
                            if error.details.get('reason') == 'authentication_failed':
                                self._forget_pairing()
                                raise
                            if error.code != 'phone_pairing':
                                raise
                            self.auth.journal(op='phone.setup_hint', outcome='fallback')
                        else:
                            if not still_admitted():
                                raise Refused('phone_interrupted', 'phone control changed during setup.')
                            self.auth.journal(op='phone.setup_hint', outcome='connected')
                            return text_result({'phone': FOLD, 'route': 'adb', 'port': 5555, 'network': 'Wi-Fi only'})
                ports, code = await receive(paired)
                if paired:
                    try:
                        await self.adb.arm(ports[0])
                    except Refused as error:
                        if error.details.get('reason') == 'authentication_failed':
                            self._forget_pairing()
                        raise
                elif len(ports) == 2:
                    self.auth.journal(op='phone.setup_ports', outcome='accepted',
                                      detail=f'phone pairing port {ports[0]}, debugging port {ports[1]}')
                    await self.adb.arm(ports[1], pair_port=ports[0], code=code)
                else:
                    connected = await self.adb.arm(None, pair_port=ports[0], code=code)
                    code = None
                    if not still_admitted():
                        raise Refused('phone_interrupted', 'phone control changed during setup.')
                    self.auth.journal(op='phone.setup_discovery', outcome='connected' if connected else 'ask_port')
                    if not connected:
                        paired = True
                        ports, _ = await receive(True)
                        await self.adb.arm(ports[0])
                if not still_admitted():
                    raise Refused('phone_interrupted', 'phone control changed during setup.')
                return text_result({'phone': FOLD, 'route': 'adb', 'port': 5555, 'network': 'Wi-Fi only'})
            except asyncio.CancelledError:
                if not still_admitted():
                    raise Refused('phone_interrupted', 'phone control changed during setup.') from None
                raise
            except Refused as error:
                if (wait is not None and not paired and still_admitted() and error.code == 'phone_pairing'
                        and error.details.get('reason') == 'target_timeout'
                        and error.details.get('stage') in ('pairing_port', 'debugging_port')):
                    self.auth.report_fold_port_timeout(wait)
                raise
            except AuthRefused as error:
                if error.code == 'expired':
                    raise pairing_error('protected_reply', 'expired', 'The phone setup card expired before it was answered.') from None
                if error.code == 'cancelled':
                    raise pairing_error('protected_reply', 'cancelled', 'The phone setup card was cancelled.') from None
                if error.code in ('fold_setup_open', 'relay_exists'):
                    import om_settings
                    raise pairing_error(
                        'protected_reply', 'setup_in_progress',
                        f"A phone setup request for {om_settings.core_snapshot()['owner_name']} is already open. Wait for it to finish before trying again.",
                    ) from None
                raise pairing_error('protected_reply', 'relay_unavailable', 'The relay could not complete the protected reply.') from None
            except TimeoutError:
                raise pairing_error('protected_reply', 'expired', 'The phone setup card expired before it was answered.') from None
            finally:
                if wait is not None:
                    self.auth.cancel(wait.request_id, 'the phone pairing call ended')
                    wait.discard()
                self.active = None
                control.release(view)

        self._setup_in_progress = True
        try:
            return await control.run_input(view, FOLD, setup, arrival=epoch)
        finally:
            self._setup_in_progress = False
