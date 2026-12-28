"""phone's private ADB server and one phone-bound tailnet connection."""
from __future__ import annotations

import asyncio
import errno
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile

from om_phone_cards import PHONE_ID

from .control import Refused
from .phone import OUTPUT_CAP, SHELL_STDERR_CAP, Adb, annotate_adb_failure, request
from .tailnet import TailnetDialTimeout, TailnetTargetRefused, ping_tailnet


ADB = '/usr/bin/adb'
WIRELESS_PORT = 5555
DISCOVERY_PORTS = range(32768, 61000)
DISCOVERY_WORKERS = 64
DISCOVERY_TIMEOUT = 20
CERTIFICATE_REJECTION = re.compile(
    rb'(?:Handshake failed in SSL_accept/SSL_connect|Post-handshake SSL_peek failed) \['
    rb'(?:SSLV3_ALERT_(?:BAD_CERTIFICATE|UNSUPPORTED_CERTIFICATE|CERTIFICATE_REVOKED|CERTIFICATE_EXPIRED|'
    rb'CERTIFICATE_UNKNOWN|NO_CERTIFICATE)|TLSV1_ALERT_(?:ACCESS_DENIED|UNKNOWN_CA)|TLSV1_(?:ALERT_)?CERTIFICATE_REQUIRED)\]$'
)
TRANSPORT_TERMINATION = re.compile(
    rb'adb [IWEF] [0-9]{2}-[0-9]{2} [0-9:.]+ +[0-9]+ +[0-9]+ transport\.cpp:[0-9]+\] '
    rb'(127\.0\.0\.1:[0-9]+): connection terminated: (read failed|write failed)'
)


def valid_debugging_port(port, vnc_port):
    return type(port) is int and 1024 <= port <= 65535 and port not in (WIRELESS_PORT, vnc_port)


def owned_private_file(info):
    return (info.st_uid, info.st_mode, info.st_nlink) == (os.geteuid(), stat.S_IFREG | 0o600, 1)


def pairing_error(stage, reason, message):
    return Refused('phone_pairing', message, stage=stage, reason=reason)


class FoldAdb(Adb):
    name = 'phone'

    async def shell(self, command, *, cap=OUTPUT_CAP, stderr=None, **options):
        # Dump and display callers that supply a buffer add their own stage details.
        if stderr is not None:
            return await super().shell(command, cap=cap, stderr=stderr, **options)
        stderr = bytearray()
        try:
            data = await super().shell(command, cap=cap + SHELL_STDERR_CAP, stderr=stderr, **options)
            if len(data) > cap:
                raise Refused('phone_adb', 'The phone returned more output than this call can carry.')
            return data
        except Refused as error:
            annotate_adb_failure(error, stderr)
            raise

    def __init__(self, config, address, *, dial, ping=ping_tailnet, adb=ADB, popen=subprocess.Popen):
        super().__init__()
        self.address, self.dial, self.ping_peer = address, dial, ping
        self.adb, self.popen = adb, popen
        self.runtime = config.instance.runtime
        self.home = config.state / f'{PHONE_ID}-adb'
        self.port_file = self.home / 'debugging-port.json'
        fold = getattr(config, 'fold', None)
        self.vnc_port = fold.port if fold is not None else 5900
        self.process = None
        self.server_ready = False
        self.files = None
        self.listener = None
        self.remote = None
        self.local = None
        self.token = None
        self.ready_token = None
        self.connect_failure = None
        self.auth_fd = None
        self.auth_tail = b''
        self.discard_trace_line = False
        self.auth_denied = False
        self.daemon_stderr = None
        self.transport_reason = None
        self.pairing_at_start = None

    def close_auth_trace(self):
        if self.auth_fd is not None:
            asyncio.get_running_loop().remove_reader(self.auth_fd)
            os.close(self.auth_fd)
            self.auth_fd = None
        self.auth_tail = b''
        self.discard_trace_line = False

    def read_auth_trace(self):
        if self.auth_fd is None:
            return
        try:
            data = os.read(self.auth_fd, 4096)
        except BlockingIOError:
            return
        if not data:
            self.close_auth_trace()
            return
        # Keep a bounded partial line and the pinned daemon's known, value-free diagnostics.
        if self.discard_trace_line:
            _, newline, data = data.partition(b'\n')
            if not newline:
                return
        lines = (self.auth_tail + data).split(b'\n')
        tail = lines.pop()
        self.discard_trace_line = len(tail) > 512
        self.auth_tail = b'' if self.discard_trace_line else tail
        for row in lines:
            if len(row) > 512:
                continue
            if b'tls_connection.cpp:' in row and CERTIFICATE_REJECTION.search(row):
                self.auth_denied = True
                self.daemon_stderr = 'ADB TLS certificate rejected'
            fault = TRANSPORT_TERMINATION.fullmatch(row)
            if not self.auth_denied and fault and fault[1] == self.serial.encode():
                self.daemon_stderr = 'ADB connection terminated: ' + fault[2].decode('ascii')

    def generation(self):
        if self.process is not None and self.process.poll() is None and self.ready_token is self.token:
            return self.ready_token
        return None

    def paired(self):
        return (self.home / 'paired').is_file() and (self.home / '.android/adbkey').is_file()

    def forget_pairing(self):
        (self.home / 'paired').unlink(missing_ok=True)
        self.port_file.unlink(missing_ok=True)

    async def reachable(self, *, before_dispatch=lambda: None, timeout=2.5) -> bool:
        for _ in range(2):
            if await self.ping_peer(self.address, before_dispatch=before_dispatch, timeout=timeout) is not None:
                return True
        return False

    def pairing_identity(self):
        try:
            marker, key = ((self.home / name).lstat() for name in ('paired', '.android/adbkey'))
        except OSError:
            return None
        if not all(owned_private_file(info) for info in (marker, key)):
            return None
        return [self.address, *[[info.st_dev, info.st_ino, info.st_ctime_ns] for info in (marker, key)]]

    def remembered_debugging_port(self):
        try:
            fd = os.open(self.port_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not owned_private_file(info) or info.st_size > 512:
                    return None
                raw = stream.read(513)
                if len(raw) > 512:
                    return None
                record = json.loads(raw)
        except (OSError, ValueError):
            return None
        identity = self.pairing_identity()
        if (identity is not None and isinstance(record, dict) and record.get('identity') == identity
                and valid_debugging_port(record.get('port'), self.vnc_port)):
            return record['port']
        return None

    async def remember_debugging_port(self, connected_port=None, *, before_dispatch=lambda: None):
        identity = self.pairing_identity()
        daemon, generation = self.process, self.generation()

        def current():
            return (self.process is daemon and self.generation() is generation and self.pairing_identity() == identity
                    and (daemon is None or self.pairing_at_start == identity))

        value = (await self.shell('getprop service.adb.tls.port', timeout=3, cap=32,
                                  before_dispatch=before_dispatch)).strip()
        before_dispatch()
        port = int(value) if re.fullmatch(rb'[0-9]{1,5}', value) else None
        if not valid_debugging_port(port, self.vnc_port):
            port = connected_port
        if not valid_debugging_port(port, self.vnc_port):
            return
        changed = Refused('phone_adb', 'The phone pairing or ADB connection changed before the port could be saved.',
                          phase='remember_port', reason='pairing_identity_changed')
        if identity is None or not current():
            if connected_port is not None:
                raise changed
            return
        if port == self.remembered_debugging_port():
            return
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', prefix='.debugging-port-', dir=self.home,
                                             encoding='utf-8', delete=False) as stream:
                temp = pathlib.Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                json.dump({'identity': identity, 'port': port}, stream)
            before_dispatch()
            if not current():
                raise changed
            os.replace(temp, self.port_file)
            temp = None
        except OSError:
            raise Refused('phone_adb', 'The phone debugging port could not be saved.',
                          phase='remember_port', reason='debugging_port_store_failed') from None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def close_device(self):
        if self.listener is not None:
            self.listener.close()
            self.listener = None
        for writer in (self.local, self.remote):
            if writer is not None:
                writer.transport.abort()
        self.local = self.remote = self.token = self.ready_token = None

    def stop(self):
        self.interrupt()
        self.close_device()
        self.server_ready = False
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
        self.close_auth_trace()

    async def reset(self):
        self.stop()
        if self.process is not None:
            await asyncio.to_thread(self.process.wait)
            self.process = None
        if self.files is not None:
            self.files.cleanup()
            self.files = None

    def prepare_home(self):
        for directory in (self.home, self.home / '.android'):
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if info.st_uid != os.geteuid() or info.st_mode != (stat.S_IFDIR | 0o700):
                raise Refused('phone_adb', 'The phone key directory needs private permissions.')
        # A new key generated by adb cannot inherit the old key's pairing.
        if not (self.home / '.android/adbkey').is_file():
            (self.home / 'paired').unlink(missing_ok=True)
            self.port_file.unlink(missing_ok=True)

    async def start_server(self, *, observe_auth=False):
        if self.server_ready and self.process is not None and self.process.poll() is None:
            return
        await self.reset()
        self.prepare_home()
        try:
            info = (self.home / '.android/adbkey').lstat()
        except FileNotFoundError:
            pass
        else:
            if not owned_private_file(info):
                raise Refused('phone_adb', 'The phone key must be its own private file.')
        self.pairing_at_start = self.pairing_identity()
        self.files = tempfile.TemporaryDirectory(prefix='fold-adb-', dir=self.runtime)
        self.path = pathlib.Path(self.files.name) / 'adb.sock'
        read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
        auth_write = None
        with os.fdopen(read_fd, 'rb') as reply:
            try:
                self.auth_denied = False
                self.daemon_stderr = None
                if observe_auth:
                    self.auth_fd, auth_write = os.pipe2(os.O_CLOEXEC)
                    os.set_blocking(self.auth_fd, False)
                    asyncio.get_running_loop().add_reader(self.auth_fd, self.read_auth_trace)
                # Only this exact server may serve the phone socket. Disable ambient transport discovery.
                self.process = self.popen(
                    [self.adb, '-L', 'localfilesystem:' + str(self.path), 'server', 'nodaemon',
                     '--reply-fd', str(write_fd)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=auth_write if auth_write is not None else subprocess.DEVNULL,
                    close_fds=True, pass_fds=(write_fd,), cwd='/',
                    env={'PATH': '/usr/bin', 'LANG': 'C.UTF-8', 'HOME': str(self.home),
                         'ADB_USB': '0', 'ADB_EMU': '0', 'ADB_MDNS': '0'})
            finally:
                os.close(write_fd)
                if auth_write is not None:
                    os.close(auth_write)
            reader = asyncio.StreamReader()
            loop = asyncio.get_running_loop()
            transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), reply)
            try:
                if await reader.readexactly(3) != b'OK\n':
                    raise Refused('phone_adb', 'The phone ADB server did not start.')
            finally:
                transport.close()
        await self.version()
        self.server_ready = True

    @staticmethod
    async def pump(reader, writer, *, require_tls=False):
        if require_tls:
            header = await reader.readexactly(24)
            # ADB Wireless debugging answers the first host packet with an empty STLS packet.
            if header[:4] != b'STLS' or header[12:16] != b'\0' * 4 or header[20:] != b'\xac\xab\xb3\xac':
                raise ConnectionAbortedError('The discovered port did not offer ADB TLS.')
            writer.write(header)
            await writer.drain()
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    async def bridge(self, port, *, on_stage=None, require_tls=False):
        self.close_device()
        remote_reader, remote_writer = await self.dial(self.address, port)
        self.remote = remote_writer
        if on_stage is not None:
            on_stage('local_bridge')
        token = self.token = object()

        async def relay(reader, writer):
            if self.token is not token or self.local is not None:
                writer.transport.abort()
                return
            self.local = writer
            self.listener.close()
            try:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(self.pump(reader, remote_writer))
                    tasks.create_task(self.pump(remote_reader, writer, require_tls=require_tls))
            except* (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.transport.abort()
                remote_writer.transport.abort()
                if self.token is token:
                    self.close_device()

        self.listener = await asyncio.start_server(relay, host='127.0.0.1', port=0)
        address = self.listener.sockets[0].getsockname()
        return f'{address[0]}:{address[1]}'

    async def host_reply(self, command):
        async with self.channel() as (reader, writer):
            await request(reader, writer, command)
            size = await reader.readexactly(4)
            if not re.fullmatch(rb'[0-9a-fA-F]{4}', size) or int(size, 16) > 4096:
                raise Refused('phone_adb', 'The phone ADB server returned an invalid reply.')
            return await reader.readexactly(int(size, 16))

    async def select_device(self, port, *, on_stage=None, require_tls=False):
        self.serial = await self.bridge(port, on_stage=on_stage, require_tls=require_tls)
        if on_stage is not None:
            on_stage('adb_transport')
        import om_settings
        auth_error = Refused(
            'phone_adb',
            f"The phone rejected the stored ADB key. A pairing code from {om_settings.core_snapshot()['owner_name']} is needed to pair again. Tell the Director.",
            reason='authentication_failed',
        )
        reply = await self.host_reply('host:connect:' + self.serial)
        if reply not in (b'connected to ' + self.serial.encode(), b'already connected to ' + self.serial.encode()):
            self.read_auth_trace()
            if (require_tls and self.auth_denied) or reply == b'failed to authenticate to ' + self.serial.encode():
                raise auth_error
            return False
        async with self.channel() as (reader, writer):
            try:
                await request(reader, writer, 'host:transport:' + self.serial, on_fail=self.refused_transport)
            except (Refused, asyncio.IncompleteReadError):
                self.read_auth_trace()
                if (require_tls and self.auth_denied) or self.transport_reason == 'authentication_failed':
                    raise auth_error from None
                self.transport_reason = self.transport_reason or 'transport_refused'
                return False
        return True

    async def refused_transport(self, reader):
        # ADB's FAIL payload is length-prefixed. Retain only a known device state.
        try:
            async with asyncio.timeout(0.5):
                size = await reader.readexactly(4)
                if not re.fullmatch(rb'[0-9a-fA-F]{4}', size) or int(size, 16) > 128:
                    return None
                message = await reader.readexactly(int(size, 16))
        except (OSError, asyncio.IncompleteReadError):
            return None
        if message == b'device offline':
            self.transport_reason = 'transport_offline'
        elif message == b"device '" + self.serial.encode() + b"' not found":
            self.transport_reason = 'transport_closed'
        elif message.startswith(b'device unauthorized'):
            self.transport_reason = 'authentication_failed'

    async def discover_port(self):
        """Return the sole TCP listener found on this phone after a completed, payload-free scan."""
        ports = iter(DISCOVERY_PORTS)
        opened = []

        async def probe():
            for port in ports:
                if len(opened) > 1:
                    return
                if port == 5900:
                    continue
                try:
                    async with asyncio.timeout(0.75):
                        _, writer = await self.dial(self.address, port)
                except (OSError, asyncio.IncompleteReadError):
                    continue
                writer.transport.abort()
                opened.append(port)

        try:
            async with asyncio.timeout(DISCOVERY_TIMEOUT):
                async with asyncio.TaskGroup() as tasks:
                    for _ in range(DISCOVERY_WORKERS):
                        tasks.create_task(probe())
        except TimeoutError:
            return None
        return opened[0] if len(opened) == 1 else None

    async def connect(self, *, port=WIRELESS_PORT):
        self.connect_failure = None
        self.transport_reason = None
        self.daemon_stderr = None
        phase = 'adb_server'

        def on_stage(value):
            nonlocal phase
            phase = value

        try:
            async with asyncio.timeout(12):
                if self.process is not None:
                    self.stop()
                await self.start_server(observe_auth=True)
                phase = 'connect_port'
                selected = await self.select_device(port, on_stage=on_stage, require_tls=port != WIRELESS_PORT)
                if selected and self.token is not None:
                    self.ready_token = self.token
                    return True
                self.read_auth_trace()
                if port != WIRELESS_PORT and self.auth_denied:
                    import om_settings
                    raise Refused(
                        'phone_adb',
                        f"The phone rejected the stored ADB key. A pairing code from {om_settings.core_snapshot()['owner_name']} is needed to pair again. Tell the Director.",
                        reason='authentication_failed',
                    )
                closed = selected or (self.daemon_stderr is not None and not self.auth_denied)
                reason = self.transport_reason or ('transport_closed' if closed else 'transport_refused')
                self.connect_failure = Refused('phone_adb', 'phone wireless ADB did not connect.',
                                               phase=phase, reason=reason)
        except Refused as error:
            diagnostic = Refused(error.code, str(error), **error.details)
            diagnostic.details.setdefault('phase', phase)
            annotate_adb_failure(diagnostic, b'')
            diagnostic.details.setdefault('reason', 'adb_refused')
            self.connect_failure = diagnostic
            raise
        except (OSError, asyncio.IncompleteReadError) as error:
            reasons = ((TailnetDialTimeout, 'target_timeout'), (TailnetTargetRefused, 'connection_refused'),
                       (ConnectionRefusedError, 'local_connection_refused'),
                       (TimeoutError, 'deadline'), (asyncio.IncompleteReadError, 'connection_closed'))
            reason = next((name for kind, name in reasons if isinstance(error, kind)), 'os_error')
            code = errno.errorcode.get(getattr(error, 'errno', None))
            self.connect_failure = Refused('phone_adb', 'phone wireless ADB did not connect.',
                                           phase=phase, reason=reason, **({'errno': code} if code else {}))
        finally:
            if self.generation() is None:
                self.read_auth_trace()
                if self.connect_failure is not None and self.daemon_stderr:
                    self.connect_failure.details['stderr'] = self.daemon_stderr
                self.stop()
        return False

    async def switch_to_5555(self, *, before_dispatch=lambda: None):
        async with self.channel() as (reader, writer):
            await request(reader, writer, 'host:transport:' + self.serial)
            before_dispatch()
            await request(reader, writer, 'tcpip:5555')
            return await reader.readline() == b'restarting in TCP mode port: 5555\n'

    async def arm(self, connect_port, *, pair_port=None, code=None):
        """Pair and rearm 5555. Return False if a paired phone still needs its connection port."""
        stage = 'adb_server'

        def set_stage(value):
            nonlocal stage
            stage = value

        try:
            async with asyncio.timeout(40):
                if pair_port is None:
                    await self.start_server(observe_auth=True)
                else:
                    await self.start_server()
                if pair_port is not None:
                    if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
                        raise pairing_error('protected_reply', 'invalid_format', 'The phone pairing code must be six digits.')
                    stage = 'pairing_port'
                    endpoint = await self.bridge(pair_port, on_stage=set_stage)
                    stage = 'pairing_exchange'
                    result = await self.host_reply(f'host:pair:{code}:{endpoint}')
                    if result == b'Failed: Wrong password or connection was dropped.':
                        raise pairing_error(stage, 'code_rejected_or_disconnected',
                                            'Pairing did not finish. The code may be wrong or expired, or the connection closed.')
                    if not result.startswith(b'Successfully paired to ' + endpoint.encode()):
                        raise pairing_error(stage, 'adb_refused', 'ADB could not complete the code exchange with the phone.')
                    stage = 'pairing_record'
                    (self.home / 'paired').touch(mode=0o600)
                    self.close_device()
                if connect_port is None:
                    stage = 'discovery'
                    connect_port = await self.discover_port()
                    if connect_port is None:
                        return False
                    try:
                        async with asyncio.timeout(7):
                            if not await self.select_device(connect_port, require_tls=True):
                                return False
                    except (OSError, asyncio.IncompleteReadError, Refused):
                        return False
                else:
                    stage = 'debugging_port'
                    selected = (await self.select_device(connect_port, on_stage=set_stage, require_tls=True)
                                if pair_port is None
                                else await self.select_device(connect_port, on_stage=set_stage))
                    if not selected:
                        raise pairing_error(stage, 'adb_refused', 'ADB could not select the phone on its wireless debugging port.')
                stage = 'switch_to_5555'
                if not await self.switch_to_5555():
                    raise pairing_error(stage, 'adb_refused', 'The phone did not switch to ADB port 5555.')
                return True
        except ConnectionRefusedError:
            raise pairing_error(stage, 'connection_refused', 'The connection was refused during phone setup.') from None
        except TailnetDialTimeout:
            raise pairing_error(stage, 'target_timeout', 'The phone port did not answer over Tailscale.') from None
        except TimeoutError:
            if stage == 'discovery':
                return False
            raise pairing_error(stage, 'timeout', 'This setup step timed out without a confirmed phone port failure.') from None
        except asyncio.IncompleteReadError:
            raise pairing_error(stage, 'connection_closed', 'The connection closed during phone setup.') from None
        except OSError:
            raise pairing_error(stage, 'io_error', 'An I/O error stopped this step of phone setup.') from None
        except Refused as error:
            if error.code == 'phone_adb':
                if error.details.get('reason') == 'authentication_failed':
                    self.forget_pairing()
                    raise pairing_error(stage, 'authentication_failed', str(error)) from None
                raise pairing_error(stage, 'adb_refused', str(error)) from None
            raise
        finally:
            self.stop()
